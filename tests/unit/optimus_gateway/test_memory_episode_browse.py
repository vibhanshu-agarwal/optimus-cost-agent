"""Plan 12.16 Task 4: `/memory episodes` browse and the confirmed episode purge at the Gateway, without Postgres. The page's SQL
transaction and row locks last until the HTTP reply is written; cursors are bound to the supplied project and ledger; a purge
reports each outcome distinctly. The SQL itself (FOR SHARE against the purge update, synchronous commit, crash and restart) is
proven on a released Postgres in tests/integration/memory/test_learning_m6.py."""

from __future__ import annotations

import contextlib
import hashlib
import http.client
import json
import threading
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from optimus_gateway.memory_episode_archive import EpisodeArchive, canonical
from optimus_gateway.usage_store import StoreError
from optimus_security import memory_store_contract as msc
from tests.unit.optimus_gateway.test_memory_episode_archive import EPISODE, Ledger
from tests.unit.optimus_gateway.test_memory_store_commit import call, store
from tests.unit.optimus_gateway.test_server import _config, _start_server

LEDGER = "1" * 32
ACTION = "a" * 64
START = datetime(2026, 11, 30, 12, tzinfo=UTC)


class PagedLedger(Ledger):
    """The archive's browse and purge calls with migration 003's rules, recording when each page's locks are released."""

    def __init__(self, ledger: str = LEDGER) -> None:
        super().__init__()
        self.ledger = ledger
        self.open_pages = 0
        self.page_calls: list[tuple[str, Any]] = []
        self.deadlines: list[float | None] = []  # every archive call's request deadline (CP2 review 1, finding 3)
        self.busy = False

    def add(self, project: str, n: int) -> str:
        summary = canonical({**EPISODE, "subject": f"Change {n}"})
        ident = f"ep-{n:016x}"
        self.rows[(project, "sess-1", n)] = {
            "id": ident,
            "summary": summary,
            "digest": hashlib.sha256(summary.encode()).hexdigest(),
            "at": START + timedelta(seconds=n),
            "action": None,
        }
        return ident

    @contextlib.contextmanager
    def episode_page(
        self, project: str, after: Any, limit: int, *, deadline: float | None = None
    ) -> Iterator[tuple[str, list[tuple[Any, ...]]]]:
        self.deadlines.append(deadline)
        if self.down:
            raise StoreError("unavailable")
        if self.busy:
            raise StoreError("busy")
        self.page_calls.append((project, after))
        live = sorted(
            (
                (r["at"], r["id"], r["summary"], r["digest"])
                for (p, _s, _n), r in self.rows.items()
                if p == project and r["summary"] is not None
            ),
            key=lambda row: (row[0], row[1]),
            reverse=True,
        )
        if after is not None:
            live = [row for row in live if (row[0], row[1]) < after]
        self.open_pages += 1
        try:
            yield self.ledger, live[:limit]
        finally:
            self.open_pages -= 1

    def episode_row(self, project: str, ident: str, *, deadline: float | None = None) -> tuple[str, tuple[Any, ...] | None]:
        self.deadlines.append(deadline)
        if self.down:
            raise StoreError("unavailable")
        for (p, _s, _n), r in self.rows.items():
            if p == project and r["id"] == ident:
                return self.ledger, (r["at"], r["summary"], r["digest"])
        return self.ledger, None

    @contextlib.contextmanager
    def episode_row_held(self, project: str, ident: str, *, deadline: float | None = None) -> Iterator[tuple[str, tuple[Any, ...] | None]]:
        answer = self.episode_row(project, ident, deadline=deadline)
        self.open_pages += 1  # its row lock, held while the reply is written
        try:
            yield answer
        finally:
            self.open_pages -= 1

    def purge_episode(
        self, project: str, ident: str, digest: str, ledger: str, action: str, *, deadline: float | None = None
    ) -> dict[str, str]:
        self.deadlines.append(deadline)
        if self.down:
            raise StoreError("unavailable")
        setting = {"synchronous_commit": "local", "fsync": "on"}
        if ledger != self.ledger:
            return {"result": "wrong_ledger", **setting}
        for (p, _s, _n), r in self.rows.items():
            if p == project and r["id"] == ident:
                if r["summary"] is None:
                    return {"result": "purged" if r["action"] == action else "already_purged", **setting}
                if r["digest"] != digest:
                    return {"result": "changed", **setting}
                r.update(summary=None, digest=None, action=action)
                return {"result": "purged", **setting}
        return {"result": "not_found", **setting}


@pytest.fixture
def rig() -> tuple[Any, PagedLedger]:
    service, _server, _ = store()
    ledger = PagedLedger()
    service._store._archive = EpisodeArchive(ledger)
    return service, ledger


def test_stalled_archive_sql_never_holds_a_redis_worker(rig: Any) -> None:
    """Codex CP2 review, new 2: archive lookups, purges and the status read's SQL half take archive slots, not the two Redis
    serving workers, so a stalled Postgres leaves retrieval answering; a third archive request is MEMORY_BUSY before any SQL."""
    from tests.unit.optimus_gateway.test_memory_store_commit import lease

    service, ledger = rig
    ident = ledger.add("p-1", 1)
    stall, entered = threading.Event(), threading.Semaphore(0)
    row = ledger.episode_row

    def stalled(*args: Any, **kwargs: Any) -> Any:
        entered.release()
        assert stall.wait(10)
        return row(*args, **kwargs)

    ledger.episode_row = stalled  # type: ignore[method-assign]
    lookups = [threading.Thread(target=call, args=(service, {"op": "episode", "project": "p-1", "episode_id": ident})) for _ in range(2)]
    for thread in lookups:
        thread.start()
    assert entered.acquire(timeout=5) and entered.acquire(timeout=5)  # both archive slots are stalled in SQL
    try:
        assert lease(service) > 0  # a Redis operation is still served
        assert call(service, {"op": "episode", "project": "p-1", "episode_id": ident}) == (503, msc.error_body("MEMORY_BUSY"))
    finally:
        stall.set()
        for thread in lookups:
            thread.join(10)


@pytest.mark.parametrize("op", [["episode"], {"episodes": 1}, 7])
def test_a_non_string_operation_is_request_invalid_through_the_http_route(rig: Any, op: Any) -> None:
    """Codex CP2 resume #1, minor: an array, object or number in `op` is REQUEST_INVALID on the real route, never a dropped reply."""
    service, _ledger = rig
    config = replace(_config(), memory_store=service)
    server, thread, host, port = _start_server(config=config)
    try:
        assert _post(host, port, {"op": op, "project": "p-1"}, config.shared_secret) == (400, msc.error_body("REQUEST_INVALID"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_a_deeply_nested_body_on_the_held_path_is_a_stable_refusal(rig: Any) -> None:
    """CP2 review 1, finding 4: the held path reads the operation name first; a body too deep to parse is REQUEST_INVALID,
    never a dropped connection."""
    import time

    service, _ledger = rig
    with service.held(b"[" * 100_000, deadline=time.monotonic() + 5) as (code, body):
        assert body == msc.error_body("REQUEST_INVALID") and code == 400


def page(service: Any, project: str = "p-1", cursor: str | None = None) -> tuple[int, dict[str, Any]]:
    return call(service, {"op": "episodes", "project": project, **({"cursor": cursor} if cursor else {})})


# --- the contract ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"op": "episodes", "project": "p-1"},
        {"op": "episodes", "project": "p-1", "cursor": "YWJj." + "0" * 64},
        {"op": "episode", "project": "p-1", "episode_id": "ep-" + "0" * 16},
        {
            "op": "episode_purge",
            "project": "p-1",
            "episode_id": "ep-" + "0" * 16,
            "digest": "0" * 64,
            "ledger": "0" * 32,
            "action": "f" * 64,
        },
    ],
)
def test_the_closed_shapes_accept(body: dict[str, Any]) -> None:
    assert msc.parse_request(json.dumps(body).encode()) == body


@pytest.mark.parametrize(
    "body",
    [
        {"op": "episodes"},
        {"op": "episodes", "project": "p-1", "limit": 50},
        {"op": "episodes", "project": "p-1", "cursor": "not a cursor"},
        {"op": "episodes", "project": ""},
        {"op": "episode", "project": "p-1", "episode_id": "m-" + "0" * 16},
        {"op": "episode", "project": "p-1", "episode_id": "ep-" + "0" * 16, "session": "s"},
        {
            "op": "episode_purge",
            "project": "p-1",
            "episode_id": "ep-" + "0" * 16,
            "digest": "0" * 63,
            "ledger": "0" * 32,
            "action": "f" * 64,
        },
        {
            "op": "episode_purge",
            "project": "p-1",
            "episode_id": "ep-" + "0" * 16,
            "digest": "0" * 64,
            "ledger": "0" * 31,
            "action": "f" * 64,
        },
        {"op": "episode_purge", "project": "p-1", "episode_id": "ep-" + "0" * 16, "digest": "0" * 64, "ledger": "0" * 32},
        {
            "op": "episode_purge",
            "project": "p-1",
            "episode_id": "ep-" + "0" * 16,
            "digest": "0" * 64,
            "ledger": "0" * 32,
            "action": "F" * 64,
        },
    ],
)
def test_the_closed_shapes_refuse(body: dict[str, Any]) -> None:
    with pytest.raises(msc.MemoryRequestError):
        msc.parse_request(json.dumps(body).encode())


# --- browse ---------------------------------------------------------------------------------------------------------------


def test_pages_are_newest_first_and_a_cursor_continues(rig: Any) -> None:
    service, ledger = rig
    for n in range(1, 13):
        ledger.add("p-1", n)
    ledger.add("p-2", 99)
    code, first = page(service)
    assert code == 200 and first["available"] is True and first["ledger"] == LEDGER
    assert [e["summary"]["subject"] for e in first["episodes"]] == [f"Change {n}" for n in range(12, 2, -1)]
    assert first["next"] is not None
    code, second = page(service, cursor=first["next"])
    assert code == 200 and [e["summary"]["subject"] for e in second["episodes"]] == ["Change 2", "Change 1"]
    assert second["next"] is None
    assert all(project == "p-1" for project, _after in ledger.page_calls)  # never another project's rows
    assert ledger.open_pages == 0


def test_a_purged_row_is_never_listed(rig: Any) -> None:
    service, ledger = rig
    ledger.add("p-1", 1)
    ledger.add("p-1", 2)
    ledger.rows[("p-1", "sess-1", 1)].update(summary=None, digest=None, action=ACTION)
    assert [e["episode_id"] for e in page(service)[1]["episodes"]] == ["ep-0000000000000002"]


def test_a_cursor_from_another_project_or_ledger_is_refused(rig: Any) -> None:
    service, ledger = rig
    for n in range(1, 13):
        ledger.add("p-1", n)
        ledger.add("p-2", n)
    cursor = page(service)[1]["next"]
    assert page(service, project="p-2", cursor=cursor) == (400, msc.error_body("CURSOR_INVALID"))
    ledger.ledger = "2" * 32  # the Gateway now writes to another ledger
    assert page(service, cursor=cursor) == (400, msc.error_body("CURSOR_INVALID"))
    assert ledger.open_pages == 0


def test_without_a_ledger_the_archive_is_unavailable_and_sql_failures_are_stable_codes(rig: Any) -> None:
    bare, _server, _ = store()
    assert page(bare) == (200, {"status": "ok", "available": False, "episodes": [], "next": None})
    assert call(
        bare,
        {"op": "episode_purge", "project": "p-1", "episode_id": "ep-" + "0" * 16, "digest": "0" * 64, "ledger": LEDGER, "action": ACTION},
    ) == (503, msc.error_body("ARCHIVE_UNAVAILABLE"))
    service, ledger = rig
    ledger.busy = True
    assert page(service) == (503, msc.error_body("ARCHIVE_BUSY"))
    ledger.busy, ledger.down = False, True
    assert page(service) == (503, msc.error_body("ARCHIVE_UNAVAILABLE"))


def test_the_page_holds_its_locks_and_slot_until_the_caller_leaves(rig: Any) -> None:
    service, ledger = rig
    ledger.add("p-1", 1)
    raw = json.dumps({"op": "episodes", "project": "p-1"}).encode()
    with service.held(raw, deadline=float("inf")) as (code, _body):
        assert code == 200 and ledger.open_pages == 1
        with service.held(raw, deadline=float("inf")) as (code2, _):
            assert code2 == 200 and ledger.open_pages == 2
            with service.held(raw, deadline=float("inf")) as third:
                assert third == (503, msc.error_body("MEMORY_BUSY"))  # bounded: no third connection is opened
            assert ledger.open_pages == 2
    assert ledger.open_pages == 0
    with pytest.raises(RuntimeError), service.held(raw, deadline=float("inf")):
        raise RuntimeError("the send failed")
    assert ledger.open_pages == 0
    with service.held(raw, deadline=float("inf")) as (code, _):  # every slot came back
        assert code == 200


# --- lookup and purge -----------------------------------------------------------------------------------------------------


def purge(service: Any, ident: str, digest: str, *, ledger: str = LEDGER, action: str = ACTION, project: str = "p-1") -> dict[str, Any]:
    code, reply = call(
        service, {"op": "episode_purge", "project": project, "episode_id": ident, "digest": digest, "ledger": ledger, "action": action}
    )
    assert code == 200, reply
    return reply


def test_a_lookup_gives_the_row_digest_and_ledger_a_purge_binds(rig: Any) -> None:
    service, ledger = rig
    ident = ledger.add("p-1", 1)
    code, reply = call(service, {"op": "episode", "project": "p-1", "episode_id": ident})
    assert code == 200 and reply["ledger"] == LEDGER and reply["episode"]["digest"] == ledger.rows[("p-1", "sess-1", 1)]["digest"]
    assert call(service, {"op": "episode", "project": "p-2", "episode_id": ident})[1]["episode"] is None  # scoped to the project


def test_each_purge_outcome_is_distinct_and_replay_reconciles(rig: Any) -> None:
    service, ledger = rig
    ident = ledger.add("p-1", 1)
    digest = ledger.rows[("p-1", "sess-1", 1)]["digest"]
    assert purge(service, ident, "0" * 64)["result"] == "changed"
    assert purge(service, ident, digest, ledger="2" * 32)["result"] == "wrong_ledger"
    assert purge(service, ident, digest, project="p-2")["result"] == "not_found"  # another project's key is never reached
    assert ledger.rows[("p-1", "sess-1", 1)]["summary"] is not None
    done = purge(service, ident, digest)
    assert done == {"status": "ok", "result": "purged", "synchronous_commit": "local", "fsync": "on"}
    assert purge(service, ident, digest)["result"] == "purged"  # the same action reconciles a lost reply
    assert purge(service, ident, digest, action="b" * 64)["result"] == "already_purged"


# --- the HTTP send boundary -----------------------------------------------------------------------------------------------


def _post(host: str, port: int, body: dict[str, Any], token: str) -> tuple[int, dict[str, Any]]:
    connection = http.client.HTTPConnection(host, port, timeout=10)
    connection.request(
        "POST", msc.PATH, json.dumps(body).encode(), {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    )
    response = connection.getresponse()
    payload = json.loads(response.read() or b"{}")
    connection.close()
    return response.status, payload


def test_the_route_writes_the_page_while_its_locks_are_held_and_releases_them_after(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus_gateway import server as server_module

    service, ledger = rig
    ledger.add("p-1", 1)
    seen: list[int] = []
    handler_class = next(c for c in vars(server_module).values() if isinstance(c, type) and hasattr(c, "_handle_memory"))
    send = handler_class._send_json

    def watched(self: Any, status: Any, body: Any, **kwargs: Any) -> None:
        seen.append(ledger.open_pages)  # the page's locks while its bytes are written
        send(self, status, body, **kwargs)

    monkeypatch.setattr(handler_class, "_send_json", watched)
    config = replace(_config(), memory_store=service)
    server, thread, host, port = _start_server(config=config)
    try:
        assert _post(host, port, {"op": "episodes", "project": "p-1"}, "wrong")[0] == 401
        code, body = _post(host, port, {"op": "episodes", "project": "p-1"}, config.shared_secret)
        assert code == 200 and body["episodes"][0]["episode_id"] == "ep-0000000000000001"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert seen == [0, 1] and ledger.open_pages == 0  # unauthenticated: no page opened; served: held through the send


def test_a_failed_send_releases_the_page_and_is_logged_once(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus_gateway import request_diagnostics
    from optimus_gateway import server as server_module

    service, ledger = rig
    ledger.add("p-1", 1)
    handler_class = next(c for c in vars(server_module).values() if isinstance(c, type) and hasattr(c, "_handle_memory"))
    logged: list[str] = []
    monkeypatch.setattr(request_diagnostics, "write_log_line", logged.append)
    arrived = threading.Event()

    def interrupted(self: Any, status: Any, body: Any, **kwargs: Any) -> None:
        arrived.set()
        raise TimeoutError("response write deadline expired")  # the send began and could not finish

    monkeypatch.setattr(handler_class, "_send_json", interrupted)
    config = replace(_config(), memory_store=service)
    server, thread, host, port = _start_server(config=config)
    try:
        with contextlib.suppress(Exception):
            _post(host, port, {"op": "episodes", "project": "p-1"}, config.shared_secret)
        assert arrived.wait(5)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert ledger.open_pages == 0
    events = [json.loads(line) for line in logged if "reply_undeliverable" in line]
    assert events == [{"event": "reply_undeliverable", "path": msc.PATH, "status": 200}]


def test_archive_sql_is_cancelled_when_the_request_budget_ends() -> None:
    """Codex CP2 review, F3: per-statement timeouts alone let a sequence of statements outlast the request, so the running
    statement is cancelled when the budget (less the margin) ends; a block that finishes in time cancels nothing."""
    import time

    from optimus_gateway import usage_store

    class _Conn:
        def __init__(self) -> None:
            self.cancelled = threading.Event()

        def cancel_safe(self) -> None:
            self.cancelled.set()

    slow, quick = _Conn(), _Conn()
    with usage_store._cancel_at(slow, time.monotonic() + usage_store.ARCHIVE_MARGIN_S + 0.2):  # type: ignore[arg-type]
        assert slow.cancelled.wait(5)  # the block is still running when its budget ends
    with usage_store._cancel_at(quick, time.monotonic() + usage_store.ARCHIVE_MARGIN_S + 0.2):  # type: ignore[arg-type]
        pass
    time.sleep(0.5)
    assert not quick.cancelled.is_set()


def test_no_archive_statement_starts_after_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP2 resume #2, F3: a statement that ran into the budget leaves the next one refused before it starts (the timer
    may have fired between them), and the call answers StoreError("timeout"), never a wait with an older timeout."""
    import time

    from optimus_gateway import usage_store

    executed: list[str] = []

    class _Conn:
        isolation_level, read_only = None, False

        def __enter__(self) -> _Conn:
            return self

        def __exit__(self, *exc: Any) -> None:
            return None

        def cancel_safe(self) -> None:
            return None

        def execute(self, query: Any, params: Any = None) -> Any:
            executed.append(str(query))
            if len(executed) == 1:
                time.sleep(2.4)  # the first statement runs past the 2.3 s statement budget
            return type("Result", (), {"fetchall": lambda _s: [], "fetchone": lambda _s: None})()

    monkeypatch.setattr(usage_store.psycopg, "connect", lambda *a, **k: _Conn())
    store = usage_store.UsageStore("host=unused")
    deadline = time.monotonic() + usage_store.ARCHIVE_MARGIN_S + 2.3  # room for libpq's two-second connect floor, then 0.3 s
    with pytest.raises(StoreError) as refused:
        store.episode_row("p-1", "ep-0000000000000001", deadline=deadline)
    assert refused.value.code == "timeout" and len(executed) == 1  # the second statement never started


def test_the_route_writes_a_purge_confirmation_while_its_row_lock_is_held(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 review, new 2: the single-episode lookup a purge confirmation shows holds its row lock through the HTTP send,
    as a browse page does, so a purge committing meanwhile waits and the text sent is never text already removed."""
    from optimus_gateway import server as server_module

    service, ledger = rig
    ident = ledger.add("p-1", 1)
    seen: list[int] = []
    handler_class = next(c for c in vars(server_module).values() if isinstance(c, type) and hasattr(c, "_handle_memory"))
    send = handler_class._send_json

    def watched(self: Any, status: Any, body: Any, **kwargs: Any) -> None:
        seen.append(ledger.open_pages)
        send(self, status, body, **kwargs)

    monkeypatch.setattr(handler_class, "_send_json", watched)
    config = replace(_config(), memory_store=service)
    server, thread, host, port = _start_server(config=config)
    try:
        code, body = _post(host, port, {"op": "episode", "project": "p-1", "episode_id": ident}, config.shared_secret)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert code == 200 and body["episode"]["episode_id"] == ident
    assert seen == [1] and ledger.open_pages == 0  # held while its bytes were written, released after
