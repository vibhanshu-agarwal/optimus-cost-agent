"""Plan 12.11: the host adapter for the memory store route, against the Gateway's real handler on the in-memory stand-in."""

from __future__ import annotations

import time
from typing import Any

import pytest

from context_engine import memory_gate
from context_engine.memory_contracts import HostVerdict, MemoryCandidate, Span
from optimus.context import authored_memory as am
from optimus.usage.savings_report import ReportTransportError
from tests.unit.optimus_gateway.test_memory_store_commit import store

_TRUSTED = HostVerdict(workspace_trusted=True, scope_valid=True, spans_verified=True, lineage_complete=True, scans_passed=True)


def _adapter(service: Any, owner: str = "host-1") -> am.GatewayMemoryStore:
    def post(_settings: Any, *, timeout: float, path: str) -> Any:
        assert path == "/v1/context/memory" and timeout > 5
        return lambda body: service.handle(body, deadline=time.monotonic() + 5)

    return am.GatewayMemoryStore(object(), project="p-1", owner=owner, post=post)  # type: ignore[arg-type]


def _candidate(statement: str = "New tests use plain pytest asserts.", **changes: Any) -> MemoryCandidate:
    fields = {
        "project": "p-1",
        "scope": "s-1",
        "trust": "user-authored",
        "kind": "preference",
        "speech_act": "preference",
        "statement": statement,
        "title": "test style",
        "spans": (Span("b-1", 0, 40),),
        "idempotency_key": "a" * 64,
    }
    return MemoryCandidate(**{**fields, **changes})


def test_a_gate_draft_is_appended_once_and_read_back_as_the_engine_s_event() -> None:
    service, server, _ = store()
    adapter = _adapter(service)
    candidate = _candidate()
    draft = memory_gate.admit(candidate, _TRUSTED).draft
    assert draft is not None
    with adapter.lease() as token:
        first = adapter.append(token, candidate, draft)
        again = adapter.append(token, candidate, draft)  # the same decision retried: the first result, nothing appended twice
    assert first.durable_state == "confirmed" and (again.event_id, again.version) == (first.event_id, first.version)
    stored = adapter.read(draft.item)
    assert stored is not None and (stored.event.statement, stored.event.trust, stored.event.anchors) == (
        "New tests use plain pytest asserts.",
        "user-authored",
        ("b-1:0-40",),
    )
    assert sum(len(entries) for entries in server.streams.values()) == 1
    assert [item.item for item in adapter.user_items("s-1", limit=20)] == [draft.item]


def test_supersession_without_recovery_still_reports_a_confirmed_write() -> None:
    from optimus.context.memory_extraction import _state
    from tests.unit.optimus_gateway.test_memory_store_commit import append
    from tests.unit.optimus_gateway.test_memory_store_supersession import KEEPER, LOSER, lesson

    service, _server, _journal = store()
    adapter = _adapter(service)
    written = []
    adapter.written = lambda action, item: written.append((action, item))
    with adapter.lease() as token:
        assert append(service, token, lesson(KEEPER))[0] == 200
        assert append(service, token, lesson(LOSER))[0] == 200
        draft = memory_gate.supersede_duplicate(_state(adapter.read(LOSER)), _state(adapter.read(KEEPER)), user_items_in_scope=False).draft
        assert draft is not None
        assert adapter.supersede(token, draft).durable_state == "confirmed"
    assert written == [("supersede_duplicate", LOSER)]


def test_the_lease_is_released_after_the_job_and_another_holder_is_a_refusal() -> None:
    service, _server, _ = store()
    first, second = _adapter(service, "host-1"), _adapter(service, "host-2")
    with first.lease():
        with pytest.raises(am.MemoryStoreRefused) as refused, second.lease():
            pass
        assert refused.value.code == "LEASE_HELD"
    with second.lease() as token:
        assert token > 0


def test_an_unreachable_store_is_unavailable_never_a_refusal() -> None:
    def post(_settings: Any, **_kwargs: Any) -> Any:
        def send(_body: bytes) -> Any:
            raise ReportTransportError("down")

        return send

    adapter = am.GatewayMemoryStore(object(), project="p-1", owner="h", post=post)  # type: ignore[arg-type]
    with pytest.raises(am.MemoryStoreUnavailable):
        adapter.read("m-0123456789abcdef")


def test_one_owner_s_lease_scopes_are_serialized_on_the_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP2 resume #2, major 1: the Gateway hands the same owner a new token on every acquire, which would fence out the
    owner's earlier holder. Two writers of one session (two client objects, two threads) take turns: the first keeps a valid
    token for its whole scope, the second enters only after it, and a writer that waits too long is refused LEASE_HELD."""
    import threading
    import time

    from optimus.context import authored_memory as am
    from tests.unit.optimus_gateway.test_memory_store_commit import store as memory_service

    service, _server, _ = memory_service()

    def client() -> am.GatewayMemoryStore:
        return am.GatewayMemoryStore(
            object(),
            project="p-1",
            owner="host-1",  # type: ignore[arg-type]
            post=lambda *_a, **_k: lambda body: service.handle(body, deadline=time.monotonic() + 5),
        )

    first, second = client(), client()
    entered, order = threading.Event(), []

    def hold() -> None:
        with first.lease() as token:
            order.append("first in")
            entered.set()
            time.sleep(0.5)
            first.renew(token)  # refused LEASE_LOST if another acquire had replaced this token
            order.append("first out")

    holder = threading.Thread(target=hold)
    holder.start()
    assert entered.wait(5)
    with second.lease():
        order.append("second in")
    holder.join(5)
    assert order == ["first in", "first out", "second in"]

    monkeypatch.setattr(am, "LEASE_WAIT_SECONDS", 0.2)
    entered.clear()
    holder = threading.Thread(target=hold)
    holder.start()
    assert entered.wait(5)
    with pytest.raises(am.MemoryStoreRefused) as refused:
        with second.lease():
            pass
    holder.join(5)
    assert refused.value.code == "LEASE_HELD"


def test_an_ended_session_leaves_no_lease_lock_behind() -> None:
    """Codex CP2 resume #3: the per-owner lease locks are held weakly, so an owner nobody holds or waits on is forgotten."""
    import gc

    from optimus.context import authored_memory as am

    lock = am._lease_lock("p-gc", "owner-gc")
    assert am._lease_lock("p-gc", "owner-gc") is lock  # one lock per project and owner while it is held
    del lock
    gc.collect()
    assert ("p-gc", "owner-gc") not in am._LEASE_LOCKS
