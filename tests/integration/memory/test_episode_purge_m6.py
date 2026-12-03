"""Plan 12.16 Task 4 on a real, released, disposable Postgres (`requires_plan12_m6_stores`): the episode purge against delayed
replays in both lock orders and across two OS processes, lost commits and replies reconciled by the same action, refusals
that stay distinct, the browse page holding its row locks through the send, the purge's synchronous commit under a role that
defaults to asynchronous commit across a database crash, and the orphaned-scope runbook's own SQL across a restart.

The resource and every case's own database come from tests/integration/memory/test_learning_m6.py's fixtures. The two
crash and restart cases stop and start the released container itself, so they run last in this module."""

from __future__ import annotations

import contextlib
import hashlib
import json
import multiprocessing
import re
import secrets
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from optimus_gateway.memory_episode_archive import EpisodeArchive, canonical, episode_id
from optimus_gateway.usage_store import UsageStore
from tests.integration.memory import test_learning_m6 as task3
from tests.integration.memory.test_learning_m6 import EPISODE, _info

pytestmark = [pytest.mark.requires_plan12_m6_stores]
released = task3.released  # the same released resource and per-case database fixtures as Task 3's cohort
database = task3.database

RUNBOOK = Path(__file__).resolve().parents[3] / "docs" / "runbooks" / "memory-episode-archive.md"
SUMMARY = canonical(EPISODE)
DIGEST = hashlib.sha256(SUMMARY.encode()).hexdigest()


def _recorded(store: UsageStore, project: str = "p-1", sequence: int = 1) -> str:
    assert store.record_episode(project, "sess-1", sequence, episode_id(project, "sess-1", sequence), SUMMARY, DIGEST) == "inserted"
    return episode_id(project, "sess-1", sequence)


def _row(info: str, project: str = "p-1", sequence: int = 1) -> tuple[Any, ...]:
    with psycopg.connect(info) as conn:
        row = conn.execute(
            "SELECT summary, summary_sha256, purge_action FROM optimus_usage.memory_episode WHERE project_id = %s "
            "AND session = 'sess-1' AND sequence = %s",
            (project, sequence),
        ).fetchone()
    assert row is not None
    return tuple(row)


class _Paused:
    """A store connection that stops at one point until released: after the purge's update and before its commit, or just
    before the archive insert decides on the unique key."""

    def __init__(self, conn: psycopg.Connection[Any], at: str) -> None:
        self._conn, self._at = conn, at
        self.reached, self.go = threading.Event(), threading.Event()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    def __enter__(self) -> _Paused:
        self._conn.__enter__()
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._conn.__exit__(*exc)

    def execute(self, query: Any, *args: Any, **kwargs: Any) -> Any:
        if self._at == "insert" and str(query).startswith("INSERT INTO optimus_usage.memory_episode"):
            self.reached.set()
            assert self.go.wait(30)
        return self._conn.execute(query, *args, **kwargs)

    @contextlib.contextmanager
    def transaction(self) -> Iterator[Any]:
        with self._conn.transaction() as tx:
            yield tx
            if self._at == "commit":
                self.reached.set()
                assert self.go.wait(30)


class _Pausing:
    """Every later connection of ``store`` pauses at ``at``; `wait` returns the one that reached it."""

    def __init__(self, store: UsageStore, at: str) -> None:
        self._held: list[_Paused] = []
        connect = store._connect

        def paused(*args: Any) -> Any:  # the archive calls pass their request deadline
            self._held.append(_Paused(connect(*args), at))
            return self._held[-1]

        store._connect = paused  # type: ignore[method-assign]
        self._at = at

    def wait(self) -> _Paused:
        for _ in range(300):
            if self._held and self._held[-1].reached.is_set():
                return self._held[-1]
            time.sleep(0.1)
        raise AssertionError(f"never reached the {self._at} pause")


def _pausing(store: UsageStore, at: str) -> _Pausing:
    return _Pausing(store, at)


def _child_replay(conninfo: str, pause: bool, started: Any, reached: Any, go: Any, out: Any) -> None:
    """The second Gateway, in its own OS process: its archive lane replays the checkpoint's episode, paused just before the
    insert decides on the unique key when `pause` is set, until the parent says go (Codex CP2 resume #1, N5)."""
    store = UsageStore(conninfo)
    store.migrate()  # before `started`, so the parent's wait measures only the replay itself
    lane = EpisodeArchive(store)
    handle = _pausing(store, "insert") if pause else None
    result: dict[str, str] = {}
    worker = threading.Thread(target=lambda: result.update(replay=lane.write("p-1", "sess-1", 1, EPISODE)))
    started.set()
    worker.start()
    if handle is not None:
        paused = handle.wait()
        reached.set()
        assert go.wait(60)
        paused.go.set()
    worker.join(60)
    out.put(result.get("replay"))


@pytest.mark.parametrize("first", ["replay_paused_before_the_key_decision", "purge_paused_before_its_commit"])
def test_a_delayed_replay_and_a_purge_end_as_the_marker_in_both_lock_orders(released: dict[str, Any], database: str, first: str) -> None:
    """Two Gateways in two OS processes: this process purges, a spawned one replays through its archive lane, each paused at
    the plan's point in turn and released explicitly."""
    import queue

    info = _info(released, database)
    gateway = UsageStore(info)
    ledger = gateway.migrate()
    ident = _recorded(gateway)
    action = secrets.token_hex(32)
    context = multiprocessing.get_context("spawn")
    started, reached, go, out = context.Event(), context.Event(), context.Event(), context.Queue()
    if first == "replay_paused_before_the_key_decision":
        child = context.Process(target=_child_replay, args=(info, True, started, reached, go, out))
        child.start()
        assert reached.wait(60)  # the other process holds its insert just before the key decision
        purge = gateway.purge_episode("p-1", ident, DIGEST, ledger, action)
        go.set()
        replay = out.get(timeout=60)
        assert purge == {"result": "purged", "synchronous_commit": "local", "fsync": "on"} and replay == "purged"
    else:
        handle = _pausing(gateway, "commit")
        results: dict[str, Any] = {}
        purge_thread = threading.Thread(target=lambda: results.update(purge=gateway.purge_episode("p-1", ident, DIGEST, ledger, action)))
        purge_thread.start()
        paused = handle.wait()  # type: ignore[attr-defined]
        child = context.Process(target=_child_replay, args=(info, False, started, reached, go, out))
        child.start()
        assert started.wait(60)
        blocked = 0  # Codex CP2 resume #2: Postgres itself must show the other process's backend waiting on a lock
        for _ in range(300):
            with psycopg.connect(info, autocommit=True) as admin:
                blocked = int(
                    admin.execute(
                        "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()"
                    ).fetchone()[0]
                )  # type: ignore[index]
            if blocked:
                break
            time.sleep(0.1)
        assert blocked == 1
        with pytest.raises(queue.Empty):
            out.get(timeout=0.5)  # and its replay has not finished
        paused.go.set()
        purge_thread.join(30)
        replay = out.get(timeout=60)
        assert results["purge"]["result"] == "purged" and replay == "purged"
    child.join(60)
    assert child.exitcode == 0
    assert _row(info) == (None, None, action)  # the marker stands; the payload was never revived


def _replay_forever(conninfo: str, ident: str, until: float) -> list[str]:
    """A second Gateway process: its own archive lane (the Gateway's write path for a confirmed checkpoint) replays the same
    checkpoint's episode until the deadline. Returns each write's outcome."""
    lane, outcomes = EpisodeArchive(UsageStore(conninfo)), []
    while time.monotonic() < until:
        outcomes.append(lane.write("p-1", "sess-1", 1, EPISODE))
    assert episode_id("p-1", "sess-1", 1) == ident
    return outcomes


def test_a_replay_from_another_os_process_never_revives_a_purge(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    action = secrets.token_hex(32)
    context = multiprocessing.get_context("spawn")
    purge = json.dumps(
        {"op": "episode_purge", "project": "p-1", "episode_id": ident, "digest": DIGEST, "ledger": ledger, "action": action}
    ).encode()
    with context.Pool(1) as pool:
        running = pool.apply_async(_replay_forever, (info, ident, time.monotonic() + 6))
        time.sleep(2)
        # this process's Gateway service purges through its route handler while the other process's lane keeps replaying
        status, reply = _service(info).handle(purge, deadline=time.monotonic() + 5)
        assert (status, reply["result"]) == (200, "purged")
        outcomes = running.get(60)
    assert outcomes and set(outcomes) <= {"replayed", "purged"} and outcomes[-1] == "purged"
    assert _row(info) == (None, None, action)


def test_a_lost_commit_and_a_lost_reply_are_reconciled_by_the_same_action(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    action = secrets.token_hex(32)
    handle = _pausing(store, "commit")
    outcome: dict[str, Any] = {}
    purge = threading.Thread(target=lambda: outcome.update(store.purge_episode("p-1", ident, DIGEST, ledger, action)))
    purge.start()
    paused = handle.wait()  # type: ignore[attr-defined]
    with psycopg.connect(info, autocommit=True) as admin:  # the connection drops before the commit is acknowledged
        admin.execute("SELECT pg_terminate_backend(%s)", (paused.info.backend_pid,))
    paused.go.set()
    purge.join(30)
    assert outcome == {"result": "uncertain"}
    assert _row(info)[0] is not None  # this commit never happened
    attached = UsageStore(info)  # a newly attached client replays the same action
    assert attached.purge_episode("p-1", ident, DIGEST, ledger, action)["result"] == "purged"
    assert attached.purge_episode("p-1", ident, DIGEST, ledger, action)["result"] == "purged"  # a lost reply, reconciled
    assert attached.purge_episode("p-1", ident, DIGEST, ledger, secrets.token_hex(32))["result"] == "already_purged"


def test_stale_digest_wrong_ledger_and_another_project_are_refused(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    mine, theirs = _recorded(store, "p-1"), _recorded(store, "p-2")
    action = secrets.token_hex(32)
    assert store.purge_episode("p-1", mine, "0" * 64, ledger, action)["result"] == "changed"
    assert store.purge_episode("p-1", mine, DIGEST, "f" * 32, action)["result"] == "wrong_ledger"
    assert store.purge_episode("p-1", theirs, DIGEST, ledger, action)["result"] == "not_found"  # p-2's episode, asked as p-1
    assert _row(info, "p-1")[0] is not None and _row(info, "p-2")[0] is not None
    with store.episode_page("p-1", None, 20) as (_ledger, rows):
        assert [r[1] for r in rows] == [mine]  # reads stay within the supplied project
    # a purge confirmation never shows another project's episode (CP2 review 1, finding 11)
    assert store.episode_row("p-1", theirs) == (ledger, None)
    assert store.episode_row("p-2", theirs)[1][1] == SUMMARY  # (recorded_at, summary, digest)


def test_an_unlogged_table_refuses_the_purge_and_the_runbook_changes_nothing(released: dict[str, Any], database: str) -> None:
    """CP2 review 1, findings 10 and 11: on a table whose commit would not be durable the purge is `not_durable` with nothing
    written, and the runbook's block, pasted as it is, updates no row."""
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    with psycopg.connect(info, autocommit=True) as admin:
        admin.execute("ALTER TABLE optimus_usage.memory_episode SET UNLOGGED")
    try:
        result = store.purge_episode("p-1", ident, DIGEST, ledger, secrets.token_hex(32))
        assert result == {"result": "not_durable", "synchronous_commit": "local", "fsync": "on"}
        assert _row(info)[0] is not None
        values = {"project_id": "p-1", "ledger_id": ledger, "action": secrets.token_hex(32)}
        with psycopg.connect(info, autocommit=True) as conn:
            cursor = conn.cursor()
            updated = -1
            for statement in _runbook("purge-scope", values):
                cursor.execute(statement)
                if statement.startswith("UPDATE"):
                    updated = cursor.rowcount
        assert updated == 0 and _row(info)[0] is not None
    finally:
        with psycopg.connect(info, autocommit=True) as admin:
            admin.execute("ALTER TABLE optimus_usage.memory_episode SET LOGGED")


def test_a_purge_waiting_on_a_page_answers_timeout_before_the_request_deadline(released: dict[str, Any], database: str) -> None:
    """CP2 review 1, finding 3: the purge's lock wait ends inside the request's deadline, so its distinct `timeout` reaches the
    host instead of the Gateway's MEMORY_TIMEOUT, and nothing is deleted."""
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    service = _service(info)
    page = json.dumps({"op": "episodes", "project": "p-1"}).encode()
    purge = json.dumps(
        {"op": "episode_purge", "project": "p-1", "episode_id": ident, "digest": DIGEST, "ledger": ledger, "action": "e" * 64}
    ).encode()
    with service.held(page, deadline=time.monotonic() + 30) as (code, _body):
        assert code == 200
        deadline = time.monotonic() + 3.0
        status, reply = service.handle(purge, deadline=deadline)
        answered = time.monotonic()
    assert (status, reply.get("result")) == (200, "timeout") and answered < deadline
    assert _row(info)[0] is not None and _locks(info) == 0


def _service(info: str) -> Any:
    from tests.unit.optimus_gateway.test_memory_store_commit import store as memory_service

    service, _server, _ = memory_service()
    service._store._archive = EpisodeArchive(UsageStore(info))
    return service


def _locks(info: str) -> int:
    with psycopg.connect(info) as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
            "WHERE c.relname = 'memory_episode' AND l.pid <> pg_backend_pid()"
        ).fetchone()
    return int(row[0]) if row else 0


def test_the_page_holds_its_row_locks_through_the_send_and_a_purge_waits(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    service = _service(info)
    raw = json.dumps({"op": "episodes", "project": "p-1"}).encode()
    finished: dict[str, float] = {}
    with service.held(raw, deadline=time.monotonic() + 30) as (code, body):
        assert code == 200 and [e["episode_id"] for e in body["episodes"]] == [ident]
        purge = threading.Thread(
            target=lambda: finished.update(
                purged=time.monotonic()
                if UsageStore(info).purge_episode("p-1", ident, DIGEST, ledger, "c" * 64)["result"] == "purged"
                else -1.0
            )
        )
        purge.start()
        time.sleep(1.5)  # the page's bytes are being written: the purge must still be waiting
        assert purge.is_alive() and _locks(info) > 0
        sent = time.monotonic()
    purge.join(30)
    assert finished["purged"] >= sent  # page first: the purge committed only after the send finished
    assert _locks(info) == 0 and _row(info)[0] is None


def test_the_http_route_writes_the_page_while_its_postgres_row_locks_are_held(
    released: dict[str, Any], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 review, new 5: the Gateway's real HTTP route with real Postgres. While the page's bytes are written its
    FOR SHARE row locks are held and a purge waits; once the reply is written the locks are gone and the purge commits."""
    from dataclasses import replace

    from optimus_gateway import server as server_module
    from tests.unit.optimus_gateway.test_memory_episode_browse import _post
    from tests.unit.optimus_gateway.test_server import _config, _start_server

    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    handler_class = next(c for c in vars(server_module).values() if isinstance(c, type) and hasattr(c, "_handle_memory"))
    send = handler_class._send_json
    during: dict[str, Any] = {}
    purged: dict[str, Any] = {}

    def watched(self: Any, status: Any, body: Any, **kwargs: Any) -> None:
        if isinstance(body, dict) and "episodes" in body:
            during["locks"] = _locks(info)
            purger = threading.Thread(target=lambda: purged.update(UsageStore(info).purge_episode("p-1", ident, DIGEST, ledger, "f" * 64)))
            purger.start()
            time.sleep(1.0)
            during["waiting"], during["purger"] = purger.is_alive(), purger
        send(self, status, body, **kwargs)

    monkeypatch.setattr(handler_class, "_send_json", watched)
    config = replace(_config(), memory_store=_service(info))
    server, thread, host, port = _start_server(config=config)
    try:
        code, body = _post(host, port, {"op": "episodes", "project": "p-1"}, config.shared_secret)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    during["purger"].join(30)
    assert code == 200 and [e["episode_id"] for e in body["episodes"]] == [ident]
    assert during["locks"] > 0 and during["waiting"] is True  # real row locks while the bytes were written; the purge waited
    assert purged["result"] == "purged" and _locks(info) == 0 and _row(info)[0] is None


def test_a_failed_http_send_releases_the_postgres_locks_and_slot(
    released: dict[str, Any], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 resume #1, F11: through the real HTTP route on real Postgres, a send that fails after it began releases the
    page's row locks, connection and slot at once, is logged once, and a purge then commits without waiting."""
    from dataclasses import replace

    from optimus_gateway import request_diagnostics
    from optimus_gateway import server as server_module
    from tests.unit.optimus_gateway.test_memory_episode_browse import _post
    from tests.unit.optimus_gateway.test_server import _config, _start_server

    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    handler_class = next(c for c in vars(server_module).values() if isinstance(c, type) and hasattr(c, "_handle_memory"))
    logged: list[str] = []
    monkeypatch.setattr(request_diagnostics, "write_log_line", logged.append)
    seen: dict[str, int] = {}

    def interrupted(self: Any, status: Any, body: Any, **kwargs: Any) -> None:
        seen["locks"] = _locks(info)
        raise TimeoutError("response write deadline expired")  # the send began and could not finish

    monkeypatch.setattr(handler_class, "_send_json", interrupted)
    service = _service(info)
    config = replace(_config(), memory_store=service)
    server, thread, host, port = _start_server(config=config)
    try:
        with contextlib.suppress(Exception):
            _post(host, port, {"op": "episodes", "project": "p-1"}, config.shared_secret)
        for _ in range(50):
            if any("reply_undeliverable" in line for line in logged):
                break
            time.sleep(0.1)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert seen["locks"] > 0 and _locks(info) == 0  # held while the send began; gone after it failed
    assert service._pages.acquire(blocking=False) and service._pages.acquire(blocking=False)  # both slots free again
    started = time.monotonic()
    assert UsageStore(info).purge_episode("p-1", ident, DIGEST, ledger, "a" * 64)["result"] == "purged"
    assert time.monotonic() - started < 3.0
    events = [json.loads(line) for line in logged if "reply_undeliverable" in line]
    assert len(events) == 1 and events[0]["event"] == "reply_undeliverable" and events[0]["status"] == 200


def test_a_purge_confirmation_holds_its_row_until_written_and_never_shows_purged_text(released: dict[str, Any], database: str) -> None:
    """Codex CP3 review, new 2: confirmation first, a purge of that row waits until its text is written; purge first (paused
    before its commit), the confirmation's read is refused busy or shows the marker, never the removed text."""
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    service = _service(info)
    lookup = json.dumps({"op": "episode", "project": "p-1", "episode_id": ident}).encode()
    finished: dict[str, float] = {}
    with service.held(lookup, deadline=time.monotonic() + 30) as (code, body):
        assert code == 200 and body["episode"]["summary"] is not None
        purge = threading.Thread(
            target=lambda: finished.update(
                purged=time.monotonic()
                if UsageStore(info).purge_episode("p-1", ident, DIGEST, ledger, "b" * 64)["result"] == "purged"
                else -1.0
            )
        )
        purge.start()
        time.sleep(1.5)  # the confirmation's bytes are being written: the purge must still be waiting
        assert purge.is_alive() and _locks(info) > 0
        sent = time.monotonic()
    purge.join(30)
    assert finished["purged"] >= sent and _locks(info) == 0 and _row(info)[0] is None
    second = _recorded(store, sequence=2)
    purger = UsageStore(info)
    handle = _pausing(purger, "commit")
    racing = threading.Thread(target=lambda: purger.purge_episode("p-1", second, DIGEST, ledger, "c" * 64))
    racing.start()
    paused = handle.wait()  # type: ignore[attr-defined]
    reply: dict[str, Any] = {}

    def confirm() -> None:
        raw = json.dumps({"op": "episode", "project": "p-1", "episode_id": second}).encode()
        with service.held(raw, deadline=time.monotonic() + 30) as (code, body):
            reply.update(code=code, body=body)

    confirming = threading.Thread(target=confirm)
    confirming.start()
    time.sleep(1.0)
    paused.go.set()
    racing.join(30)
    confirming.join(30)
    shown = reply["body"].get("episode") if reply["code"] == 200 else None
    assert (reply["code"], reply["body"]) == (503, {"status": "rejected", "error": "ARCHIVE_BUSY"}) or (
        reply["code"] == 200 and shown is not None and shown["summary"] is None
    )  # never the text the purge removed
    assert _locks(info) == 0


def test_a_purge_that_got_there_first_is_never_shown(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    purger = UsageStore(info)
    handle = _pausing(purger, "commit")
    purge = threading.Thread(target=lambda: purger.purge_episode("p-1", ident, DIGEST, ledger, "d" * 64))
    purge.start()
    paused = handle.wait()  # type: ignore[attr-defined]
    service = _service(info)
    reply: dict[str, Any] = {}

    def browse() -> None:
        with service.held(json.dumps({"op": "episodes", "project": "p-1"}).encode(), deadline=time.monotonic() + 30) as (code, body):
            reply.update(code=code, body=body)

    page = threading.Thread(target=browse)
    page.start()
    time.sleep(1.0)
    paused.go.set()
    purge.join(30)
    page.join(30)
    # purge first: either the page is refused before anything is sent, or it is built after the commit without the row
    assert (reply["code"], reply["body"]) == (503, {"status": "rejected", "error": "ARCHIVE_BUSY"}) or (
        reply["code"] == 200 and reply["body"]["episodes"] == []
    )
    assert _locks(info) == 0
    # the race usually ends ARCHIVE_BUSY (repeatable read); a page opened after the commit must not list the marker either
    with service.held(json.dumps({"op": "episodes", "project": "p-1"}).encode(), deadline=time.monotonic() + 30) as (code, body):
        assert (code, body.get("episodes")) == (200, [])
    assert _locks(info) == 0


def test_a_failed_send_releases_every_lock_and_slot(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    ident = _recorded(store)
    service = _service(info)
    raw = json.dumps({"op": "episodes", "project": "p-1"}).encode()
    for _ in range(3):  # more failures than page slots: every exit gave its slot back
        with contextlib.suppress(BrokenPipeError), service.held(raw, deadline=time.monotonic() + 30) as (code, _body):
            assert code == 200 and _locks(info) > 0
            raise BrokenPipeError("the client went away mid-reply")
        assert _locks(info) == 0
    started = time.monotonic()
    assert UsageStore(info).purge_episode("p-1", ident, DIGEST, ledger, "e" * 64)["result"] == "purged"
    assert time.monotonic() - started < 3  # nothing was left holding the row


# --- crash and restart (these stop and start the released container: last in the module) --------------------------------


def _restart(released: dict[str, Any], *, crash: bool) -> None:
    container = released["section"]["container"]
    if crash:
        subprocess.run(["docker", "kill", "--signal=KILL", container], check=True, capture_output=True, timeout=60)
        subprocess.run(["docker", "start", container], check=True, capture_output=True, timeout=60)
    else:
        subprocess.run(["docker", "restart", container], check=True, capture_output=True, timeout=120)
    for _ in range(120):
        with contextlib.suppress(psycopg.OperationalError), psycopg.connect(released["conninfo"], connect_timeout=2):
            return
        time.sleep(0.5)
    raise AssertionError("the database did not come back")


def test_the_purge_is_durable_under_an_asynchronous_commit_role_across_a_crash(released: dict[str, Any], database: str) -> None:
    owner = _info(released, database)
    store = UsageStore(owner)
    ledger = store.migrate()
    ident = _recorded(store)
    role, password = f"p1216_async_{uuid.uuid4().hex[:8]}", secrets.token_hex(16)
    with psycopg.connect(owner, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        admin.execute(f"ALTER ROLE {role} SET synchronous_commit = off")  # the role's own default: asynchronous commit
        admin.execute(f"GRANT CONNECT ON DATABASE {database} TO {role}")
        admin.execute(f"GRANT USAGE ON SCHEMA optimus_usage TO {role}")
        admin.execute(f"GRANT SELECT ON optimus_usage_schema_migrations, optimus_usage.ledger_instance TO {role}")
        admin.execute(f"GRANT SELECT, UPDATE ON optimus_usage.memory_episode TO {role}")
    asynchronous = _info(released, database, role, password)
    with psycopg.connect(asynchronous) as conn:
        assert conn.execute("SHOW synchronous_commit").fetchone() == ("off",)
    action = secrets.token_hex(32)
    result = UsageStore(asynchronous).purge_episode("p-1", ident, DIGEST, ledger, action)
    assert result == {"result": "purged", "synchronous_commit": "local", "fsync": "on"}  # the purge's own setting
    print(json.dumps({"role_default": "off", "purge": result}))
    _restart(released, crash=True)  # SIGKILL: no shutdown checkpoint; only what was flushed survives
    assert _row(owner) == (None, None, action)
    with psycopg.connect(owner, autocommit=True) as admin:
        admin.execute(f"DROP OWNED BY {role}")
    with psycopg.connect(released["conninfo"], autocommit=True) as admin:
        admin.execute(f"REVOKE ALL ON DATABASE {database} FROM {role}")
        admin.execute(f"DROP ROLE {role}")


def _runbook(name: str, values: dict[str, str]) -> list[str]:
    """One `runbook-sql` block of docs/runbooks/memory-episode-archive.md, as the operator runs it: psql meta-commands dropped
    and each `:'name'` variable a quoted literal; one statement per entry."""
    text = RUNBOOK.read_text(encoding="utf-8")
    block = re.search(rf"<!-- runbook-sql: {name} -->\n```sql\n(.*?)\n```", text, re.DOTALL)
    assert block is not None, name
    sql = "\n".join(line for line in block.group(1).splitlines() if not line.startswith("\\"))
    for key, value in values.items():
        sql = sql.replace(f":'{key}'", "'" + value.replace("'", "''") + "'")
    assert ":'" not in sql
    return [statement.strip() for statement in sql.split(";") if statement.strip()]


def test_the_runbook_erases_an_orphaned_scope_and_leaves_its_sibling(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    store = UsageStore(info)
    ledger = store.migrate()
    for sequence in (1, 2, 3):
        _recorded(store, "p-orphan", sequence)
    _recorded(store, "p-sibling", 1)
    action = secrets.token_hex(32)
    values = {"project_id": "p-orphan", "ledger_id": ledger, "action": action}

    def run_block(conn: psycopg.Connection[Any], name: str, chosen: dict[str, str]) -> tuple[list[Any], int]:
        """The block's statements in order; returns the single-value outputs (SHOW, relpersistence) and the UPDATE row count."""
        shown, updated = [], -1
        cursor = conn.cursor()
        for statement in _runbook(name, chosen):
            cursor.execute(statement)
            if statement.startswith(("SHOW", "SELECT relpersistence")):
                shown.append(cursor.fetchone()[0])  # type: ignore[index]
            elif statement.startswith("UPDATE"):
                updated = cursor.rowcount
        return shown, updated

    with psycopg.connect(info, autocommit=True) as conn:
        instance_query, counts_query = _runbook("inventory", values)
        assert conn.execute(instance_query).fetchone() == (ledger,)
        assert [(r[0], r[1], r[2]) for r in conn.execute(counts_query).fetchall()] == [("p-orphan", 3, 0), ("p-sibling", 1, 0)]
        assert run_block(conn, "purge-scope", values) == (["local", "on", "p"], 3)
        # an approval for another ledger changes nothing in this database
        assert run_block(conn, "purge-scope", {**values, "project_id": "p-sibling", "ledger_id": "0" * 32})[1] == 0
    _restart(released, crash=False)
    with psycopg.connect(info) as conn:
        (verify,) = _runbook("verify", values)
        assert conn.execute(verify).fetchone() == (0, 3)
        after = conn.execute(_runbook("inventory", values)[1]).fetchall()
    assert [(r[0], r[1], r[2]) for r in after] == [("p-orphan", 0, 3), ("p-sibling", 1, 0)]
    assert _row(info, "p-sibling")[0] is not None
