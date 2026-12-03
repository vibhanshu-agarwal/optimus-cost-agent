"""Plan 12.16 Task 3: a checkpoint's checked episode reaches the archive lane only after Redis confirmed it, never enters Redis,
and the bounded status read reports recent coverage honestly. The SQL itself (migration 003, the guard trigger, the shared
migration lock) is proven on a real Postgres in tests/integration/memory/test_learning_m6.py; here the ledger is a stand-in with
the same insert-never-replaces rules."""

from __future__ import annotations

import json
import threading
from typing import Any

import pytest

from optimus_gateway import memory_episode_archive as archive_module
from optimus_gateway.memory_episode_archive import EpisodeArchive, episode_id
from optimus_gateway.usage_store import StoreError
from tests.unit.optimus_gateway.test_memory_store_commit import call, lease, store

EPISODE = {
    "branch": "main",
    "head": "a" * 40,
    "outcome": "completed",
    "paths": ["src/a.py"],
    "tests": [{"label": "tests/unit/test_a.py", "result": "passed"}],
    "subject": "Validate archive pages",
}


class Ledger:
    """The usage ledger's two archive calls, with migration 003's rules: one row per key, an insert never replaces a row, and a
    purge marker keeps its key."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, int], dict[str, Any]] = {}
        self.down = False
        self.hold: threading.Event | None = None  # set: each write waits for it (a lane that is still writing)

    def record_episode(self, project: str, session: str, sequence: int, ident: str, summary: str, digest: str) -> str:
        if self.hold is not None:
            assert self.hold.wait(10)
        if self.down:
            raise StoreError("unavailable")
        key = (project, session, sequence)
        row = self.rows.get(key)
        if row is None:
            self.rows[key] = {"id": ident, "summary": summary, "digest": digest}
            return "inserted"
        return "purged" if row["summary"] is None else "replayed" if row["digest"] == digest else "conflict"

    def purge(self, project: str, session: str, sequence: int) -> None:
        self.rows[(project, session, sequence)].update(summary=None, digest=None)

    def episode_keys(
        self, project: str, keys: list[tuple[str, int]], *, deadline: float | None = None
    ) -> tuple[frozenset[tuple[str, int]], bool]:
        assert deadline is not None  # the status read runs under the request's deadline (CP2 review 1, finding 3)
        if self.down:
            raise StoreError("unavailable")
        found = frozenset((s, n) for (p, s, n) in self.rows if p == project and (s, n) in keys)
        return found, any(p == project and row["summary"] is not None for (p, _s, _n), row in self.rows.items())


def point(sequence: int = 1, session: str = "sess-1") -> dict[str, Any]:
    return {
        "session": session,
        "sequence": sequence,
        "branch": "main",
        "worktree": "wt-1",
        "baseline": "a" * 40,
        "settled_at_ms": 5 + sequence,
        "outcome": "completed",
        "objective": "obj-1",
        "provenance": f"{session}:{sequence}",
        "plan_hash": "",
        "pending": [],
        "amendments": [],
        "completion": [],
        "verification": [],
        "remaining": [],
    }


def checkpoint(service: Any, token: int, sequence: int = 1, episode: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {"op": "checkpoint", "project": "p-1", "token": token, "checkpoint": point(sequence)}
    if episode is not None:
        body["episode"] = episode
    return call(service, body)


def status(service: Any) -> dict[str, Any]:
    code, reply = call(service, {"op": "episode_status", "project": "p-1"})
    assert code == 200, reply
    return reply


@pytest.fixture
def rig() -> tuple[Any, Any, int, Ledger, EpisodeArchive]:
    service, server, _ = store()
    ledger = Ledger()
    lane = EpisodeArchive(ledger)
    service._store._archive = lane
    return service, server, lease(service), ledger, lane


def redis_bytes(server: Any) -> str:
    stored = repr(server.strings) + repr(server.streams)
    assert "sess-1" in stored and "archived" in stored  # the scan sees the checkpoint record itself, flag included
    return stored


def test_a_confirmed_checkpoint_queues_its_episode_and_keeps_the_summary_out_of_redis(rig: Any) -> None:
    service, server, token, ledger, lane = rig
    code, reply = checkpoint(service, token, episode=EPISODE)
    assert code == 200 and reply["durable_state"] == "confirmed" and reply["episode"] == "queued"
    assert lane.wait_idle(5) and lane.results == {"inserted": 1}
    row = ledger.rows[("p-1", "sess-1", 1)]
    assert row["id"] == episode_id("p-1", "sess-1", 1) and json.loads(row["summary"]) == EPISODE
    stored = redis_bytes(server)
    assert "Validate archive pages" not in stored and "src/a.py" not in stored and "tests/unit/test_a.py" not in stored
    # the ordinary checkpoint read is unchanged by the flag
    listed = call(service, {"op": "checkpoints", "project": "p-1", "limit": 20})[1]["checkpoints"]
    assert listed and "archived" not in listed[0]


def test_an_unconfirmed_checkpoint_queues_nothing(rig: Any) -> None:
    service, server, token, ledger, lane = rig
    server.fsync = 0
    code, reply = checkpoint(service, token, episode=EPISODE)
    assert code == 200 and reply["durable_state"] == "unconfirmed" and "episode" not in reply
    assert lane.wait_idle(5) and ledger.rows == {}


def test_a_same_byte_replay_is_idempotent_and_different_bytes_are_refused(rig: Any) -> None:
    service, _, token, ledger, lane = rig
    assert checkpoint(service, token, episode=EPISODE)[1]["episode"] == "queued"
    again = checkpoint(service, token, episode=EPISODE)[1]
    assert again["replayed"] is True and again["episode"] == "queued"
    assert lane.wait_idle(5)
    before = dict(ledger.rows[("p-1", "sess-1", 1)])
    assert lane.write("p-1", "sess-1", 1, {**EPISODE, "subject": "Something else"}) == "conflict"
    assert ledger.rows[("p-1", "sess-1", 1)] == before and lane.results == {"inserted": 1, "replayed": 1}


def test_a_purge_marker_is_never_revived_by_a_delayed_replay(rig: Any) -> None:
    service, _, token, ledger, lane = rig
    checkpoint(service, token, episode=EPISODE)
    assert lane.wait_idle(5)
    ledger.purge("p-1", "sess-1", 1)
    assert checkpoint(service, token, episode=EPISODE)[1]["replayed"] is True
    assert lane.wait_idle(5) and lane.results["purged"] == 1 and ledger.rows[("p-1", "sess-1", 1)]["summary"] is None


def test_without_a_database_the_checkpoint_settles_and_the_archive_is_unavailable() -> None:
    service, server, _ = store()
    token = lease(service)
    code, reply = checkpoint(service, token, episode=EPISODE)
    assert code == 200 and reply["durable_state"] == "confirmed" and reply["episode"] == "unavailable"
    assert "Validate archive pages" not in redis_bytes(server)
    assert status(service)["coverage"] == "unavailable"


def test_sql_failure_never_costs_the_checkpoint_and_redis_keeps_progressing(rig: Any) -> None:
    service, _, token, ledger, lane = rig
    ledger.down = True
    for sequence in (1, 2):
        code, reply = checkpoint(service, token, sequence, EPISODE)
        assert code == 200 and reply["durable_state"] == "confirmed"
    assert lane.wait_idle(5) and lane.results == {"failed": 2} and ledger.rows == {}
    assert len(call(service, {"op": "checkpoints", "project": "p-1", "limit": 20})[1]["checkpoints"]) == 2
    assert status(service)["coverage"] == "unknown"  # SQL cannot answer: never a coverage claim either way


def test_later_turns_keep_their_history_beyond_the_twenty_redis_returns(rig: Any) -> None:
    service, _, token, ledger, lane = rig
    for sequence in range(1, 26):
        assert checkpoint(service, token, sequence, {**EPISODE, "subject": f"Turn {sequence}"})[1]["episode"] == "queued"
    assert lane.wait_idle(10)
    assert sorted(n for (_p, _s, n) in ledger.rows) == list(range(1, 26))
    assert len(call(service, {"op": "checkpoints", "project": "p-1", "limit": 20})[1]["checkpoints"]) == 20
    reply = status(service)
    assert reply == {"status": "ok", "coverage": "recent", "checked": 20, "missing": 0, "empty": False}


def test_a_full_lane_drops_the_episode_and_status_shows_it_missing(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    service, _, token, ledger, _lane = rig
    lane = EpisodeArchive(ledger, capacity=0)
    service._store._archive = lane
    assert checkpoint(service, token, episode=EPISODE)[1]["episode"] == "busy"
    assert lane.results == {"dropped": 1}
    assert status(service) == {"status": "ok", "coverage": "partial", "checked": 1, "missing": 1, "empty": False}


def test_status_counts_live_rows_and_purge_markers_as_accounted_for(rig: Any) -> None:
    service, _, token, ledger, lane = rig
    checkpoint(service, token, 1, EPISODE)
    checkpoint(service, token, 2, EPISODE)
    checkpoint(service, token, 3)  # no episode (declined by the host): not expected in the archive
    assert lane.wait_idle(5)
    ledger.purge("p-1", "sess-1", 2)
    assert status(service) == {"status": "ok", "coverage": "recent", "checked": 2, "missing": 0, "empty": False}
    ledger.purge("p-1", "sess-1", 1)
    # every key accounted for by a marker and no live row in the same snapshot: the only healthy-empty claim
    assert status(service) == {"status": "ok", "coverage": "recent", "checked": 2, "missing": 0, "empty": True}


def test_an_empty_project_with_no_episodes_is_healthy_empty(rig: Any) -> None:
    service, _, _token, _ledger, _lane = rig
    assert status(service) == {"status": "ok", "coverage": "recent", "checked": 0, "missing": 0, "empty": True}


def test_a_crash_between_redis_confirmation_and_sql_enqueue_leaves_partial_coverage_without_backfill(rig: Any) -> None:
    service, _, token, ledger, lane = rig
    checkpoint(service, token, 1, EPISODE)
    assert lane.wait_idle(5)
    service._store._archive = None  # the Gateway stops after Redis confirmed checkpoint 2, before its episode was queued
    assert checkpoint(service, token, 2, EPISODE)[1]["durable_state"] == "confirmed"
    restarted = EpisodeArchive(ledger)  # a new process: nothing in its lane, nothing invented
    service._store._archive = restarted
    reply = status(service)
    assert reply == {"status": "ok", "coverage": "partial", "checked": 2, "missing": 1, "empty": False}
    assert restarted.wait_idle(5) and ("p-1", "sess-1", 2) not in ledger.rows


def test_a_key_still_in_the_lane_is_unknown_not_missing(rig: Any) -> None:
    """CP2 review 1, finding 9: while the lane is still writing, a confirmed key without its row is not yet missing."""
    service, _, token, ledger, lane = rig
    ledger.hold = threading.Event()
    checkpoint(service, token, 1, EPISODE)
    assert not lane.idle()
    assert status(service)["coverage"] == "unknown"
    ledger.hold.set()
    assert lane.wait_idle(5)
    assert status(service) == {"status": "ok", "coverage": "recent", "checked": 1, "missing": 0, "empty": False}


def test_an_unproved_frontier_is_unknown(rig: Any) -> None:
    service, server, token, _ledger, lane = rig
    checkpoint(service, token, 1, EPISODE)
    assert lane.wait_idle(5)
    server.fsync = 0  # the next checkpoint is not proven on disk, and the read cannot reconcile it
    checkpoint(service, token, 2, EPISODE)
    assert status(service)["coverage"] == "unknown"


def test_a_lane_write_fault_is_counted_and_logged_never_raised(caplog: pytest.LogCaptureFixture) -> None:
    class Broken:
        def record_episode(self, *args: Any) -> str:
            raise RuntimeError("boom")

    lane = EpisodeArchive(Broken())
    with caplog.at_level("WARNING", logger=archive_module.__name__):
        assert lane.write("p-1", "s", 1, EPISODE) == "failed"
    assert "RuntimeError" in caplog.text and "Validate" not in caplog.text


def test_the_episode_id_is_stable_and_scoped_to_the_project() -> None:
    assert episode_id("p-1", "s", 1) == episode_id("p-1", "s", 1)
    assert len({episode_id("p-1", "s", 1), episode_id("p-2", "s", 1), episode_id("p-1", "s", 2), episode_id("p-1", "t", 1)}) == 4
    assert episode_id("p-1", "s", 1).startswith("ep-") and len(episode_id("p-1", "s", 1)) == 19


def test_memory_labels_the_archive_plaintext_and_shows_its_coverage(tmp_path: Any) -> None:
    from optimus.acp import memory_commands as mc
    from tests.unit.acp.test_memory_commands import SCOPE, _run
    from tests.unit.context.test_authored_memory import _adapter
    from tests.unit.optimus_gateway.test_memory_store_purge import store as purge_store

    service = purge_store(tmp_path)[0]
    commands = mc.MemoryCommands(_adapter(service), trusted=True, sanitize=lambda value: value, scope=SCOPE)
    assert "Task history archive (plaintext): not available" in _run(commands, "/memory").text
    ledger = Ledger()
    lane = EpisodeArchive(ledger)
    service._store._archive = lane
    assert (
        "(plaintext, not encrypted): empty, and no recent checkpoint that carried an episode is missing" in _run(commands, "/memory").text
    )
    token = lease(service)
    checkpoint(service, token, 1, EPISODE)
    assert lane.wait_idle(5)
    service._store._archive = None
    checkpoint(service, token, 2, EPISODE)  # confirmed in Redis, never queued
    service._store._archive = lane
    assert (
        "1 of the last 2 checkpoints with an episode are not in it; one another Gateway is still writing can appear later, "
        "and a lost one is never backfilled"
    ) in _run(commands, "/memory").text
    ledger.down = True
    assert "(plaintext, not encrypted): coverage unknown right now" in _run(commands, "/memory").text


class _Conn:
    """A recording connection: `fail` raises on the first statement containing its text."""

    def __init__(self, fail: tuple[str, Exception] | None = None, applied: tuple[str, ...] = ()) -> None:
        self.statements: list[str] = []
        self.fail, self.applied, self.committed = fail, applied, False

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def execute(self, sql: Any, params: Any = None) -> Any:
        text = str(sql)
        self.statements.append(text)
        if self.fail is not None and self.fail[0] in text:
            raise self.fail[1]
        row: Any = None
        if text.startswith("SELECT sha256 FROM optimus_usage_schema_migrations"):
            from optimus_gateway.usage_store import _PINNED

            row = next(((pin,) for name, pin in _PINNED if name == params[0] and name in self.applied), None)
        elif text.startswith("SELECT ledger_instance_id"):
            row = ("instance-1",)
        return type("R", (), {"fetchone": lambda _self: row})()

    def commit(self) -> None:
        self.committed = True


@pytest.mark.parametrize(
    ("error", "code"),
    [
        ("InsufficientPrivilege", "migration_denied"),
        ("DuplicateTable", "schema_conflict"),
        ("DuplicateFunction", "schema_conflict"),
        ("DuplicateObject", "schema_conflict"),
    ],
)
def test_migrate_takes_the_shared_lock_first_and_maps_ddl_failures_to_stable_codes(
    monkeypatch: pytest.MonkeyPatch, error: str, code: str
) -> None:
    import psycopg

    from optimus_gateway.usage_store import UsageStore

    conn = _Conn(
        fail=("CREATE TABLE optimus_usage.memory_episode", getattr(psycopg.errors, error)()),
        applied=("001_durable_capture.sql", "002_savings_report.sql"),
    )
    ledger = UsageStore("host=unused")
    monkeypatch.setattr(ledger, "_connect", lambda: conn)
    with pytest.raises(StoreError) as refused:
        ledger.migrate()
    assert refused.value.code == code and conn.committed is False and ledger.ledger_instance is None
    work = [s for s in conn.statements if not s.startswith("SET LOCAL")]
    assert work[0].startswith("SELECT pg_advisory_xact_lock") and "CREATE TABLE IF NOT EXISTS optimus_usage_schema_migrations" in work[1]


def test_a_readiness_error_stops_the_drain_without_acknowledging(monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus_gateway import usage_capture
    from optimus_security.outbox_drain import DrainStop

    class Refusing:
        def ingest(self, _batch: Any) -> Any:
            raise StoreError("migration_denied")

    monkeypatch.setattr(usage_capture.uc, "parse_batch", lambda raw: raw)
    monkeypatch.setattr(usage_capture.uc, "build_batch", lambda *args: args)
    with pytest.raises(DrainStop) as stopped:
        usage_capture._direct_send(Refusing())("s", None, (0, "g"), [])  # type: ignore[arg-type]
    assert stopped.value.reason == "migration_denied" and stopped.value.transient is False
