"""Plan 12.11 Task 1: the closed shapes of `POST /v1/context/memory`. The store behind them is proven on the real dedicated Redis
in tests/integration/memory/test_store.py."""

from __future__ import annotations

import json
from typing import Any

import pytest

from context_engine import memory_contracts as engine
from optimus_gateway import memory_store
from optimus_security import memory_store_contract as msc

_KEY = "a" * 64


def event(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "event_id": "e-1",
        "item": "m-0123456789abcdef",
        "version": 1,
        "action": "admit",
        "trust": "user-authored",
        "status": "active",
        "kind": "preference",
        "scope": "s-1",
        "title": "pytest asserts",
        "statement": "Use plain pytest asserts.",
        "anchors": ["b-1"],
        "lineage": [],
        "valid_from_ms": 0,
        "valid_until_ms": 0,
    }
    return {**base, **changes}


def append(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"op": "append", "project": "p-1", "token": 1, "expected_version": 0, "idempotency_key": _KEY, "event": event()}
    return {**body, **changes}


_POINT = {
    "session": "sess-1",
    "sequence": 1,
    "branch": "main",
    "worktree": "wt-1",
    "baseline": "b" * 40,
    "settled_at_ms": 5,
    "outcome": "settled",
    "objective": "obj-1",
    "provenance": "turn-1",
    "plan_hash": "",
    "pending": [],
    "amendments": [],
    "completion": [],
    "verification": [],
    "remaining": [],
}

_ENTRY = {
    "entry": {
        "event_id": "e-1",
        "item": "m-0123456789abcdef",
        "version": 1,
        "action": "admit",
        "trust": "user-authored",
        "status": "active",
        "kind": "fact",
        "scope": "s-1",
        "title": "t",
        "statement": "s",
        "anchors": [],
        "lineage": [],
        "valid_from_ms": 0,
        "valid_until_ms": 0,
        "stream_id": "1-1",
    },
    "mac": "c" * 64,
}

VALID = [
    {"op": "capabilities"},
    {"op": "lease", "project": "p-1", "owner": "host-1", "action": "acquire", "ttl_ms": 30_000},
    {"op": "lease", "project": "p-1", "owner": "host-1", "action": "renew", "ttl_ms": 30_000, "token": 3},
    {"op": "lease", "project": "p-1", "owner": "host-1", "action": "release", "token": 3},
    append(),
    append(expected_version=1, event=event(version=2, action="update", statement="Use plain asserts everywhere.")),
    append(expected_version=2, event=event(version=3, action="withdraw", status="withdrawn", title="", statement="")),
    append(event=event(action="off", trust="off", statement="", title="withheld")),
    # an off record withdrawn (D10: `/forget`, or retired by switch-on), payload-free
    append(expected_version=1, event=event(version=2, action="withdraw", trust="off", status="withdrawn", title="", statement="")),
    {"op": "read", "project": "p-1", "item": "m-0123456789abcdef"},
    {"op": "list", "project": "p-1", "scope": "s-1", "limit": 100},
    {"op": "list", "project": "p-1", "scope": "s-1", "limit": 1, "cursor": "bS0x." + "0" * 64},
    {"op": "history", "project": "p-1", "item": "m-0123456789abcdef", "limit": 20},
    {"op": "history", "project": "p-1", "item": "m-0123456789abcdef", "limit": 1, "before": 2},
    {"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": _POINT},
    {"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": {**_POINT, "baseline": ""}},
    {"op": "checkpoints", "project": "p-1", "limit": 20},
    {"op": "purge", "project": "p-1", "token": 1, "item": "m-0123456789abcdef", "idempotency_key": _KEY},
    {"op": "purge_status", "project": "p-1", "item": "m-0123456789abcdef"},
    {"op": "export", "project": "p-1", "limit": 100, "bind": _KEY},
    {"op": "export", "project": "p-1", "limit": 1, "bind": _KEY, "cursor": "bS0x." + "0" * 64},
    {"op": "export", "project": "p-1", "limit": 1, "bind": _KEY, "pin": "1795260786670-0"},
    {"op": "verify_bind", "project": "p-1", "bind": _KEY, "mac": _KEY},
    {"op": "checkpoints", "project": "p-1", "limit": 20, "branch": "main"},
    {"op": "checkpoints", "project": "p-1", "limit": 20, "branch": "main", "worktree": "wt-1"},
    {"op": "restore", "project": "p-1", "token": 1, "generation": _KEY, "batch": 0, "final": False, "entries": [_ENTRY]},
    {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 1,
        "final": True,
        "entries": [],
        "head": "1-9",
        "frontier": {"deletions": 0, "last": ""},
        "withdrawn": ["m-0123456789abcdef"],
        "bind": _KEY,
        "journal": 0,
        "purged": [],
    },
    {"op": "restore_status", "project": "p-1", "generation": _KEY},
    {
        "op": "record_outcome",
        "project": "p-1",
        "token": 1,
        "item": "m-0123456789abcdef",
        "version": 1,
        "run_id": "s-1:2",
        "verdict": "passed",
        "settled_at_ms": 1_790_000_000_000,
        "stream_id": "1790000000000-0",
        "credit": True,
        "epoch": "",
    },
    {"op": "outcomes", "project": "p-1", "items": ["m-0123456789abcdef"]},
    {"op": "episode_status", "project": "p-1"},
    {"op": "episodes", "project": "p-1"},
    {"op": "episode", "project": "p-1", "episode_id": "ep-0123456789abcdef"},
    {
        "op": "episode_purge",
        "project": "p-1",
        "episode_id": "ep-0123456789abcdef",
        "digest": "a" * 64,
        "ledger": "b" * 32,
        "action": "c" * 64,
    },
]

# Plan 12.16: the checked episode a checkpoint may carry to the plaintext archive
_EPISODE = {
    "branch": "main",
    "head": "b" * 40,
    "outcome": "completed",
    "paths": ["src/a.py"],
    "tests": [{"label": "tests/unit/test_a.py", "result": "passed"}, {"label": "TEST 2", "result": "not run"}],
    "subject": "Validate archive pages",
}
VALID.append({"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": _POINT, "episode": _EPISODE})
VALID.append(
    {
        "op": "checkpoint",
        "project": "p-1",
        "token": 1,
        "checkpoint": _POINT,
        "episode": {**{k: v for k, v in _EPISODE.items() if k != "subject"}, "head": "", "paths": [], "tests": []},
    }
)


@pytest.mark.parametrize("body", VALID, ids=lambda body: f"{body['op']}-{body.get('action') or body.get('event', {}).get('action', '')}")
def test_every_operation_has_one_valid_shape(body: dict[str, Any]) -> None:
    assert msc.parse_request(json.dumps(body).encode()) == body


def test_the_operation_set_is_closed_and_complete() -> None:
    assert {body["op"] for body in VALID} == msc.OPERATIONS


_RETIRE = {
    "version": 2,
    "action": "supersede_duplicate",
    "status": "superseded",
    "trust": "agent-derived",
    "kind": "lesson",
    "title": "",
    "statement": "",
    "anchors": [],
    "lineage": ["duplicate-of:m-1111111111111111@1"],
}
VALID.append(append(expected_version=1, event=event(**_RETIRE)))  # Plan 12.16: the payload-free supersession

_OUTCOME = {
    "op": "record_outcome",
    "project": "p-1",
    "token": 1,
    "item": "m-0123456789abcdef",
    "version": 1,
    "run_id": "s-1:2",
    "verdict": "passed",
    "settled_at_ms": 1_790_000_000_000,
    "stream_id": "1790000000000-0",
    "credit": True,
    "epoch": "",
}


def _checkpoint_with(**changes: Any) -> dict[str, Any]:
    return {"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": _POINT, "episode": {**_EPISODE, **changes}}


INVALID = {
    "unknown-op": {"op": "eval"},
    "episode-extra-field": _checkpoint_with(prompt="fix the bug"),
    "episode-missing-field": {
        "op": "checkpoint",
        "project": "p-1",
        "token": 1,
        "checkpoint": _POINT,
        "episode": {k: v for k, v in _EPISODE.items() if k != "tests"},
    },
    "episode-not-object": {"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": _POINT, "episode": []},
    "episode-branch-space": _checkpoint_with(branch="main branch"),
    "episode-branch-item-id": _checkpoint_with(branch="m-0123456789abcdef"),
    "episode-outcome-item-id": _checkpoint_with(outcome="m-0123456789abcdef"),  # CP2 review 1, finding 8
    "episode-head-shape": _checkpoint_with(head="abc"),
    "episode-subject-without-head": _checkpoint_with(head=""),
    "episode-subject-item-id": _checkpoint_with(subject="Recall m-0123456789abcdef"),
    "episode-subject-citation": _checkpoint_with(subject="as [memory: m-01] says"),
    "episode-subject-control": _checkpoint_with(subject="line one" + chr(10) + "line two"),
    "episode-subject-too-long": _checkpoint_with(subject="x" * 121),
    "episode-path-absolute": _checkpoint_with(paths=["/etc/passwd"]),
    "episode-path-drive": _checkpoint_with(paths=["C:/x.py"]),
    "episode-path-backslash": _checkpoint_with(paths=["src" + chr(92) + "a.py"]),
    "episode-path-parent": _checkpoint_with(paths=["src/../../a.py"]),
    "episode-path-duplicate": _checkpoint_with(paths=["src/a.py", "src/a.py"]),
    "episode-path-too-many": _checkpoint_with(paths=[f"src/{n}.py" for n in range(21)]),
    "episode-path-not-str": _checkpoint_with(paths=[1]),
    "episode-test-result": _checkpoint_with(tests=[{"label": "TEST 1", "result": "green"}]),
    "episode-test-extra": _checkpoint_with(tests=[{"label": "TEST 1", "result": "passed", "output": "ok"}]),
    "episode-test-label-parent": _checkpoint_with(tests=[{"label": "../x.py", "result": "passed"}]),
    "episode-tests-too-many": _checkpoint_with(tests=[{"label": "TEST 1", "result": "passed"}] * 21),
    "episode-status-extra": {"op": "episode_status", "project": "p-1", "limit": 20},
    "supersede-payload": append(expected_version=1, event=event(**{**_RETIRE, "statement": "Use plain pytest asserts."})),
    "supersede-anchors": append(expected_version=1, event=event(**{**_RETIRE, "anchors": ["b-1"]})),
    "supersede-status": append(expected_version=1, event=event(**{**_RETIRE, "status": "withdrawn"})),
    "supersede-user": append(expected_version=1, event=event(**{**_RETIRE, "trust": "user-authored", "kind": "fact"})),
    "supersede-no-keeper": append(expected_version=1, event=event(**{**_RETIRE, "lineage": []})),
    "supersede-two-refs": append(
        expected_version=1, event=event(**{**_RETIRE, "lineage": ["duplicate-of:m-1111111111111111@1", "r:tool:0"]})
    ),
    "supersede-bad-ref": append(expected_version=1, event=event(**{**_RETIRE, "lineage": ["duplicate-of:m-1111111111111111@0"]})),
    "outcome-verdict": {**_OUTCOME, "verdict": "unknown"},
    "outcome-version-0": {**_OUTCOME, "version": 0},
    "outcome-negative-time": {**_OUTCOME, "settled_at_ms": -1},
    "outcome-run-shape": {**_OUTCOME, "run_id": "a b"},
    "outcome-extra": {**_OUTCOME, "command": "pytest"},
    "outcome-credit-on-failure": {**_OUTCOME, "verdict": "failed"},
    "outcome-credit-not-bool": {**_OUTCOME, "credit": 1},
    "outcome-stream-shape": {**_OUTCOME, "stream_id": "x"},
    "outcome-epoch-shape": {**_OUTCOME, "epoch": "x"},
    "outcome-epoch-int": {**_OUTCOME, "epoch": 0},
    "outcomes-empty": {"op": "outcomes", "project": "p-1", "items": []},
    "outcomes-too-many": {"op": "outcomes", "project": "p-1", "items": [f"m-{n:016x}" for n in range(101)]},
    "outcomes-item-shape": {"op": "outcomes", "project": "p-1", "items": ["omem:x"]},
    "outcomes-duplicate": {"op": "outcomes", "project": "p-1", "items": ["m-0123456789abcdef", "m-0123456789abcdef"]},
    "extra-field": {"op": "capabilities", "key": "omem:x"},
    "missing-field": {"op": "read", "project": "p-1"},
    "project-with-space": {"op": "read", "project": "p 1", "item": "m-0123456789abcdef"},
    "item-shape": {"op": "read", "project": "p-1", "item": "omem:p:x"},
    "bool-is-not-int": {"op": "checkpoints", "project": "p-1", "limit": True},
    "list-limit-0": {"op": "list", "project": "p-1", "scope": "s-1", "limit": 0},
    "list-limit-101": {"op": "list", "project": "p-1", "scope": "s-1", "limit": 101},
    "cursor-shape": {"op": "list", "project": "p-1", "scope": "s-1", "limit": 1, "cursor": "no-tag"},
    "lease-unknown-action": {"op": "lease", "project": "p-1", "owner": "h", "action": "steal", "ttl_ms": 30_000},
    "lease-acquire-with-token": {"op": "lease", "project": "p-1", "owner": "h", "action": "acquire", "ttl_ms": 30_000, "token": 1},
    "lease-release-without-token": {"op": "lease", "project": "p-1", "owner": "h", "action": "release"},
    "lease-ttl-too-long": {"op": "lease", "project": "p-1", "owner": "h", "action": "acquire", "ttl_ms": 300_001},
    "event-extra-field": append(event={**event(), "key": "omem:x"}),
    "admit-not-first": append(expected_version=1, event=event(version=2)),
    "update-first": append(event=event(action="update")),
    "version-skips": append(expected_version=0, event=event(version=2, action="update")),
    "tombstone-by-append": append(event=event(action="tombstone", status="purged", title="", statement="")),
    "purged-by-append": append(event=event(status="purged")),
    "off-with-payload": append(event=event(action="off", trust="off")),
    "off-action-wrong-trust": append(event=event(action="off", statement="")),
    "off-trust-updated": append(expected_version=1, event=event(version=2, action="update", trust="off", statement="")),
    "history-before-first": {"op": "history", "project": "p-1", "item": "m-0123456789abcdef", "limit": 1, "before": 1},
    "history-page-too-long": {"op": "history", "project": "p-1", "item": "m-0123456789abcdef", "limit": 21},
    "withdraw-with-payload": append(expected_version=1, event=event(version=2, action="withdraw", status="withdrawn")),
    "withdrawn-without-withdraw": append(expected_version=1, event=event(version=2, action="update", status="withdrawn")),
    "statement-too-long": append(event=event(statement="x" * (msc.MAX_STATEMENT_CHARS + 1))),
    "statement-two-lines": append(event=event(statement="one\ntwo")),
    "validity-backwards": append(event=event(valid_from_ms=10, valid_until_ms=10)),
    "too-many-anchors": append(event=event(anchors=[f"b-{n}" for n in range(msc.MAX_REFERENCES + 1)])),
    "idempotency-not-digest": append(idempotency_key="retry-1"),
    "checkpoint-with-text": {"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": {**_POINT, "objective": "fix the bug"}},
    "checkpoint-bad-baseline": {"op": "checkpoint", "project": "p-1", "token": 1, "checkpoint": {**_POINT, "baseline": "main"}},
    "restore-empty-batch": {"op": "restore", "project": "p-1", "token": 1, "generation": _KEY, "batch": 0, "final": False, "entries": []},
    "restore-final-without-head": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": True,
        "entries": [],
    },
    "restore-entry-with-off-title": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": False,
        "entries": [{"entry": {**event(action="off", trust="off", statement="", title="t"), "stream_id": "1-1"}, "mac": _KEY}],
    },
    "restore-withdrawn-entry-with-text": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": False,
        "entries": [
            {
                "entry": {**event(version=2, action="withdraw", status="withdrawn", title="", statement="kept"), "stream_id": "1-1"},
                "mac": _KEY,
            }
        ],
    },
    "restore-entries-not-a-list": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": True,
        "entries": {},
        "head": "1-9",
        "frontier": {"deletions": 0, "last": ""},
        "withdrawn": [],
        "bind": _KEY,
        "journal": 0,
        "purged": [],
    },
    "export-without-bind": {"op": "export", "project": "p-1", "limit": 100},
    "checkpoints-worktree-without-branch": {"op": "checkpoints", "project": "p-1", "limit": 20, "worktree": "wt-1"},
    "restore-final-without-purged": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": True,
        "entries": [],
        "head": "1-9",
        "frontier": {"deletions": 0, "last": ""},
        "withdrawn": [],
        "bind": _KEY,
        "journal": 0,
    },
    "restore-too-many": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": False,
        "events": [event()] * (msc.MAX_RESTORE_BATCH + 1),
    },
    "restore-bad-event": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": True,
        "events": [event(status="purged")],
    },
    "restore-final-not-bool": {
        "op": "restore",
        "project": "p-1",
        "token": 1,
        "generation": _KEY,
        "batch": 0,
        "final": 1,
        "events": [event()],
    },
    "export-path": {"op": "export", "project": "p-1", "limit": 1, "path": "C:/x"},
    "export-pin-not-a-head": {"op": "export", "project": "p-1", "limit": 1, "bind": _KEY, "pin": "latest"},
    "withdraw-first": append(event=event(action="withdraw", status="withdrawn", title="", statement="")),
    "statement-c1-control": append(event=event(statement="a" + chr(0x85) + "b")),
    "statement-delete": append(event=event(statement="a" + chr(0x7F))),
    "title-bidi-override": append(event=event(title=chr(0x202E) + "evil")),
    "title-bidi-isolate": append(event=event(title=chr(0x2066) + "x" + chr(0x2069))),
}


def test_an_event_crosses_from_the_route_to_the_engine_and_back_unchanged() -> None:
    wire = event(anchors=["b-1:0-25"], lineage=["ev-1", "ev-2"], valid_from_ms=7, valid_until_ms=9)
    assert msc.event(wire) == wire
    assert engine.MemoryEvent.from_record("p-1", wire).to_record() == wire
    assert set(engine.MemoryEvent.RECORD_FIELDS) == set(wire)


def test_a_checkpoint_crosses_from_the_route_to_the_engine_and_back_unchanged() -> None:
    wire = {
        **_POINT,
        "plan_hash": "c" * 64,
        "amendments": ["am-1"],
        "completion": ["done-1"],
        "verification": ["ver-1"],
        "remaining": ["todo-1"],
    }
    assert msc.checkpoint(wire) == wire
    assert engine.ContinuationCheckpoint.from_record("p-1", wire).to_record() == wire


def test_a_record_with_a_missing_or_extra_field_is_not_an_engine_contract() -> None:
    with pytest.raises(engine.ContractError):
        engine.MemoryEvent.from_record("p-1", {**event(), "extra": 1})
    with pytest.raises(engine.ContractError):
        engine.ContinuationCheckpoint.from_record("p-1", {k: v for k, v in _POINT.items() if k != "provenance"})


def test_emoji_joined_by_zero_width_joiners_are_text() -> None:
    family = chr(0x1F468) + chr(0x200D) + chr(0x1F469) + chr(0x200D) + chr(0x1F467)
    body = append(event=event(statement=f"Our team emoji is {family}"))
    assert msc.parse_request(json.dumps(body).encode()) == body


@pytest.mark.parametrize("body", INVALID.values(), ids=INVALID.keys())
def test_anything_else_is_refused_before_the_store(body: dict[str, Any]) -> None:
    with pytest.raises(msc.MemoryRequestError) as refused:
        msc.parse_request(json.dumps(body).encode())
    assert (refused.value.code, refused.value.status) == ("REQUEST_INVALID", 400)


@pytest.mark.parametrize("raw", [b"", b"[]", b"\xff", b"[" * 100_000], ids=["empty", "array", "not-utf8", "deep-nesting"])
def test_malformed_bytes_are_refused(raw: bytes) -> None:
    with pytest.raises(msc.MemoryRequestError):
        msc.parse_request(raw)


def test_the_route_speaks_the_engines_vocabulary() -> None:
    assert msc.TRUST == engine.TRUST and msc.STATUS == engine.STATUS and msc.KINDS == engine.KINDS
    assert set(msc.APPEND_ACTIONS) == set(engine.ACTIONS) - {"tombstone"}
    assert (msc.MAX_STATEMENT_CHARS, msc.MAX_TITLE_CHARS) == (engine.MAX_STATEMENT_CHARS, engine.MAX_TITLE_CHARS)


class _Untouchable:
    def __getattr__(self, name: str) -> Any:
        if name == "optimus_link":  # bookkeeping read at construction, not Redis
            raise AttributeError(name)
        raise AssertionError(f"the store must not be reached: {name}")


@pytest.mark.parametrize("op", ["export", "restore"])
def test_a_store_without_its_recovery_key_refuses_recovery_without_touching_redis(op: str) -> None:
    """The recovery key comes from the store's credential: without it nothing can be signed or verified, so nothing is read."""
    body = next(body for body in VALID if body["op"] == op)
    store = memory_store.MemoryStore(_Untouchable(), _Untouchable(), admission_ceiling_mb=384, cursor_key=b"k")  # type: ignore[arg-type]
    with pytest.raises(msc.MemoryRequestError) as refused:
        store.dispatch(body)
    assert refused.value.code == "MEMORY_RECOVERY_UNAVAILABLE"
