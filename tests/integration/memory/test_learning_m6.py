"""Plan 12.16 Task 3 on a real, released, disposable Postgres (`requires_plan12_m6_stores`): migration 003 upgrading a real 002
ledger in place, the shared migration lock under an archive-first and ingest race, archive-only startup, DDL refusal and schema
conflict as stable readiness errors with nothing half applied and the outbox cursor untouched, report unavailability without
every pin, the guard trigger (no delete, truncate, revival or identity change), insert-never-replaces, the one-snapshot status
read, and Redis progressing while SQL refuses.

The resource comes only from the file named by P1216_M6_STORES_CONFIG (host, port, container, image_id, volume, user, database)
and the password from P1216_M6_STORES_PASSWORD; it is admitted by inspecting the container (loopback port, its own volume, the
released image) before any connection. Every case runs in its own database created inside that container and dropped afterwards.
Without the resource every case skips as UNRUN. The role and grants are recorded before 003 is applied anywhere."""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from optimus_gateway import usage_store
from optimus_gateway.memory_episode_archive import EpisodeArchive, canonical, episode_id
from optimus_gateway.usage_store import StoreError, UsageStore

pytestmark = [pytest.mark.requires_plan12_m6_stores]

CONFIG_ENV = "P1216_M6_STORES_CONFIG"
PASSWORD_ENV = "P1216_M6_STORES_PASSWORD"  # pragma: allowlist secret - an environment variable name, not a credential
EPISODE = {
    "branch": "main",
    "head": "a" * 40,
    "outcome": "completed",
    "paths": ["src/a.py"],
    "tests": [{"label": "tests/unit/test_a.py", "result": "passed"}],
    "subject": "Validate archive pages",
}


@pytest.fixture(scope="module")
def released() -> dict[str, Any]:
    path, password = os.environ.get(CONFIG_ENV, ""), os.environ.get(PASSWORD_ENV, "")
    if not path or not password:
        pytest.skip(f"UNRUN: {CONFIG_ENV} or {PASSWORD_ENV} names no released M6 store; no connection was made")
    from tools.plan12_memory import probes

    section = json.loads(Path(path).read_text(encoding="utf-8"))
    identity = probes.admit_postgres_resource(section, probes.docker_inspect)
    conninfo = f"host={section['host']} port={section['port']} dbname={section['database']} user={section['user']} password={password}"
    return {"section": section, "identity": identity, "conninfo": conninfo, "password": password}


def _info(released: dict[str, Any], database: str, user: str | None = None, password: str | None = None) -> str:
    section = released["section"]
    return (
        f"host={section['host']} port={section['port']} dbname={database} user={user or section['user']} "
        f"password={password or released['password']}"
    )


@pytest.fixture
def database(released: dict[str, Any]) -> Iterator[str]:
    """A run-specific database inside the released container, dropped afterwards."""
    name = f"p1216_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(released["conninfo"], autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
    try:
        yield name
    finally:
        with psycopg.connect(released["conninfo"], autocommit=True) as admin:
            admin.execute(f"DROP DATABASE {name} WITH (FORCE)")


def _at_002(info: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """A ledger at real migration 002, as every deployed ledger is before this plan."""
    with monkeypatch.context() as only_002:
        only_002.setattr(usage_store, "_PINNED", usage_store._PINNED[:2])
        return UsageStore(info).migrate()


def _applied(info: str) -> list[str]:
    with psycopg.connect(info) as conn:
        return [row[0] for row in conn.execute("SELECT filename FROM optimus_usage_schema_migrations ORDER BY filename")]


def _record(store: UsageStore, sequence: int = 1, episode: dict[str, Any] | None = None, project: str = "p-1") -> str:
    summary = canonical(episode or EPISODE)
    import hashlib

    return store.record_episode(
        project, "sess-1", sequence, episode_id(project, "sess-1", sequence), summary, hashlib.sha256(summary.encode()).hexdigest()
    )


def test_the_role_and_its_grants_are_recorded_before_003(released: dict[str, Any], database: str) -> None:
    with psycopg.connect(_info(released, database)) as conn:
        role = conn.execute("SELECT rolname, rolsuper, rolcreatedb, rolcreaterole FROM pg_roles WHERE rolname = current_user").fetchone()
        can_create = conn.execute("SELECT has_database_privilege(current_user, current_database(), 'CREATE')").fetchone()
        commit = conn.execute("SHOW synchronous_commit").fetchone()
    assert role is not None and can_create == (True,)  # the ledger role must be able to create the archive schema objects
    print(
        json.dumps(
            {
                "role": role[0],
                "superuser": role[1],
                "createdb": role[2],
                "createrole": role[3],
                "database_create": can_create[0],
                "synchronous_commit": commit[0] if commit else None,
            }
        )
    )


def test_003_upgrades_a_002_ledger_in_place_and_reports_need_every_pin(
    released: dict[str, Any], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _info(released, database)
    old = _at_002(info, monkeypatch)
    with pytest.raises(StoreError) as before:
        UsageStore(info).report_facts("s-1", None, frontier=None, deadline=time.monotonic() + 5, max_attempts=10, max_turns=10)
    with pytest.raises(StoreError) as keys_before:
        UsageStore(info).episode_keys("p-1", [("sess-1", 1)])
    assert before.value.code == keys_before.value.code == "unavailable"  # a reader never migrates
    assert UsageStore(info).migrate() == old
    assert _applied(info) == ["001_durable_capture.sql", "002_savings_report.sql", "003_memory_episodes.sql"]


@pytest.mark.parametrize("round_", range(3))
def test_archive_first_use_and_ingest_race_on_a_002_ledger(
    released: dict[str, Any], database: str, monkeypatch: pytest.MonkeyPatch, round_: int
) -> None:
    info = _info(released, database)
    instance = _at_002(info, monkeypatch)
    start, outcomes = threading.Barrier(2), {}

    def archive() -> None:
        start.wait()
        outcomes["archive"] = _record(UsageStore(info))

    def ingest() -> None:
        start.wait()
        outcomes["ingest"] = UsageStore(info).migrate()

    threads = [threading.Thread(target=archive), threading.Thread(target=ingest)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert outcomes == {"archive": "inserted", "ingest": instance}
    assert _applied(info) == ["001_durable_capture.sql", "002_savings_report.sql", "003_memory_episodes.sql"]


def test_archive_only_startup_creates_the_whole_ledger(released: dict[str, Any], database: str) -> None:
    info = _info(released, database)
    lane = EpisodeArchive(UsageStore(info))
    assert lane.submit("p-1", "sess-1", 1, EPISODE) == "queued" and lane.wait_idle(30)
    assert lane.results == {"inserted": 1}
    assert len(_applied(info)) == 3
    with psycopg.connect(info) as conn:
        assert conn.execute("SELECT count(*) FROM optimus_usage.ledger_instance").fetchone() == (1,)


@pytest.fixture
def limited(released: dict[str, Any], database: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, str]]:
    """A 002 ledger, and a login role that may use it but may not create anything: the DDL refusal."""
    info = _info(released, database)
    _at_002(info, monkeypatch)
    role, password = f"p1216_ro_{uuid.uuid4().hex[:8]}", secrets.token_hex(16)
    with psycopg.connect(info, autocommit=True) as admin:
        admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'")
        admin.execute(f"REVOKE CREATE ON DATABASE {database} FROM PUBLIC")
        admin.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        admin.execute(f"GRANT CONNECT ON DATABASE {database} TO {role}")
        admin.execute(f"GRANT USAGE ON SCHEMA optimus_usage TO {role}")
        admin.execute(f"GRANT SELECT, INSERT ON optimus_usage_schema_migrations TO {role}")
        admin.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA optimus_usage TO {role}")
    try:
        yield info, _info(released, database, role, password)
    finally:
        with psycopg.connect(info, autocommit=True) as admin:
            admin.execute(f"DROP OWNED BY {role}")
        with psycopg.connect(released["conninfo"], autocommit=True) as admin:
            admin.execute(f"REVOKE ALL ON DATABASE {database} FROM {role}")
            admin.execute(f"DROP ROLE {role}")


def test_ddl_refusal_is_migration_denied_with_nothing_applied_and_the_cursor_untouched(limited: tuple[str, str]) -> None:
    owner, restricted = limited
    with psycopg.connect(owner) as conn:
        cursors = conn.execute("SELECT * FROM optimus_usage.drain_cursor ORDER BY 1").fetchall()
    for attempt in (UsageStore(restricted).migrate, lambda: _record(UsageStore(restricted))):  # ingest's and the archive's first use
        with pytest.raises(StoreError) as refused:
            attempt()
        assert refused.value.code == "migration_denied"
    assert _applied(owner) == ["001_durable_capture.sql", "002_savings_report.sql"]
    with psycopg.connect(owner) as conn:
        assert conn.execute("SELECT * FROM optimus_usage.drain_cursor ORDER BY 1").fetchall() == cursors
        assert conn.execute("SELECT to_regclass('optimus_usage.memory_episode')").fetchone() == (None,)


def test_redis_progresses_while_sql_refuses(limited: tuple[str, str]) -> None:
    from tests.unit.optimus_gateway.test_memory_episode_archive import checkpoint, status
    from tests.unit.optimus_gateway.test_memory_store_commit import call, lease, store

    _owner, restricted = limited
    service, _server, _ = store()
    lane = EpisodeArchive(UsageStore(restricted))
    service._store._archive = lane
    token = lease(service)
    for sequence in (1, 2):
        code, reply = checkpoint(service, token, sequence, EPISODE)
        assert code == 200 and reply["durable_state"] == "confirmed" and reply["episode"] == "queued"
    assert lane.wait_idle(30) and lane.results == {"failed": 2}
    assert len(call(service, {"op": "checkpoints", "project": "p-1", "limit": 20})[1]["checkpoints"]) == 2
    assert status(service)["coverage"] == "unknown"


def test_a_schema_conflict_is_reported_and_nothing_is_half_applied(
    released: dict[str, Any], database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    info = _info(released, database)
    _at_002(info, monkeypatch)
    with psycopg.connect(info, autocommit=True) as conn:
        conn.execute("CREATE TABLE optimus_usage.memory_episode (squatter TEXT)")  # an unrecorded object 003 would create
    with pytest.raises(StoreError) as conflict:
        UsageStore(info).migrate()
    assert conflict.value.code == "schema_conflict"
    assert _applied(info) == ["001_durable_capture.sql", "002_savings_report.sql"]
    with psycopg.connect(info) as conn:
        assert conn.execute("SELECT to_regproc('optimus_usage.memory_episode_guard')").fetchone() == (None,)  # rolled back whole
        assert [
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'optimus_usage' AND table_name = 'memory_episode'"
            )
        ] == ["squatter"]


@pytest.fixture
def archive(released: dict[str, Any], database: str) -> tuple[str, UsageStore]:
    info = _info(released, database)
    store = UsageStore(info)
    store.migrate()
    return info, store


def _purge(info: str, sequence: int = 1) -> None:
    with psycopg.connect(info) as conn:
        conn.execute(
            "UPDATE optimus_usage.memory_episode SET summary = NULL, summary_sha256 = NULL, purged_at = now(), "
            "purge_action = %s WHERE project_id = 'p-1' AND session = 'sess-1' AND sequence = %s",
            ("f" * 64, sequence),
        )


@pytest.mark.parametrize(
    "statement",
    [
        "DELETE FROM optimus_usage.memory_episode",
        "TRUNCATE optimus_usage.memory_episode",
        "UPDATE optimus_usage.memory_episode SET session = 'other'",
        "UPDATE optimus_usage.memory_episode SET summary = 'x', summary_sha256 = summary_sha256",
    ],
)
def test_the_guard_refuses_delete_truncate_and_changes_other_than_one_purge(archive: tuple[str, UsageStore], statement: str) -> None:
    info, store = archive
    assert _record(store) == "inserted"
    with psycopg.connect(info) as conn, pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
        conn.execute(statement)
    with psycopg.connect(info) as conn:
        assert conn.execute("SELECT count(*) FROM optimus_usage.memory_episode WHERE summary IS NOT NULL").fetchone() == (1,)


def test_a_purge_marker_is_final_and_a_replay_cannot_revive_it(archive: tuple[str, UsageStore]) -> None:
    info, store = archive
    assert _record(store) == "inserted"
    _purge(info)
    assert _record(store) == "purged"
    with psycopg.connect(info) as conn, pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState):
        conn.execute(
            "UPDATE optimus_usage.memory_episode SET summary = 'x', summary_sha256 = %s, purged_at = NULL, purge_action = NULL", ("a" * 64,)
        )
    with psycopg.connect(info) as conn:
        assert conn.execute("SELECT summary, summary_sha256 FROM optimus_usage.memory_episode").fetchone() == (None, None)
    with psycopg.connect(info) as conn, pytest.raises(psycopg.errors.CheckViolation):  # neither shape: refused by the table
        conn.execute(
            "INSERT INTO optimus_usage.memory_episode (project_id, session, sequence, episode_id, ledger_instance_id) "
            "VALUES ('p-1', 's', 9, %s, 'x')",
            (episode_id("p-1", "s", 9),),
        )


def test_an_insert_never_replaces_and_the_status_snapshot_counts_markers(archive: tuple[str, UsageStore]) -> None:
    info, store = archive
    assert [_record(store, n) for n in (1, 2, 3)] == ["inserted"] * 3
    assert _record(store, 1) == "replayed"
    assert _record(store, 1, {**EPISODE, "subject": "Something else"}) == "conflict"
    _purge(info, 2)
    found, visible = store.episode_keys("p-1", [("sess-1", 1), ("sess-1", 2), ("sess-1", 4)])
    assert found == {("sess-1", 1), ("sess-1", 2)} and visible is True
    assert store.episode_keys("p-2", [("sess-1", 1)]) == (frozenset(), False)  # another project's rows are never counted
    with psycopg.connect(info) as conn:
        assert json.loads(conn.execute("SELECT summary FROM optimus_usage.memory_episode WHERE sequence = 1").fetchone()[0]) == EPISODE


def test_more_than_twenty_episodes_are_kept(archive: tuple[str, UsageStore]) -> None:
    info, store = archive
    assert [_record(store, n) for n in range(1, 26)] == ["inserted"] * 25
    with psycopg.connect(info) as conn:
        assert conn.execute("SELECT count(*) FROM optimus_usage.memory_episode WHERE project_id = 'p-1'").fetchone() == (25,)


def test_runbook_preflight_tracks_restricted_role_migration(limited: tuple[str, str]) -> None:
    """The published query predicts the missing grants and the already-applied path on real Postgres."""
    import re

    from psycopg import sql

    owner, restricted = limited
    runbook = (Path(__file__).resolve().parents[3] / "docs/runbooks/memory-episode-archive.md").read_text(encoding="utf-8")
    match = re.search(r"<!-- runbook-sql: migration-preflight -->\s*```sql\s*(.*?)\s*```", runbook, re.DOTALL)
    assert match is not None
    query = match.group(1)
    status_match = re.search(r"<!-- runbook-sql: migration-status -->\s*```sql\s*(.*?)\s*```", runbook, re.DOTALL)
    assert status_match is not None
    status_query = status_match.group(1).split(";")[0]
    assert dict(re.findall(r"\('(\d{3}_[^']+)', '([0-9a-f]{64})'\)", status_query)) == dict(usage_store._PINNED)

    def migration_status() -> dict[str, str]:
        with psycopg.connect(restricted) as conn:
            return dict(conn.execute(status_query).fetchall())

    def grants() -> dict[str, bool]:
        with psycopg.connect(restricted) as conn:
            cursor = conn.execute(query)
            assert cursor.description is not None
            row = cursor.fetchone()
            assert row is not None
            return dict(zip((column.name for column in cursor.description), row, strict=True))

    assert list(migration_status().values()) == ["matched", "matched", "missing"]
    conflict_match = re.search(r"<!-- runbook-sql: migration-conflicts -->\s*```sql\s*(.*?)\s*```", runbook, re.DOTALL)
    assert conflict_match is not None
    with psycopg.connect(restricted) as conn:
        assert conn.execute(conflict_match.group(1)).fetchone() == (None, None, None, None)
    before = grants()
    assert not before["inventory_schema_create"] and not before["usage_schema_create"]
    with pytest.raises(StoreError, match="migration_denied"):
        UsageStore(restricted).migrate()
    with psycopg.connect(restricted) as conn:
        role = conn.execute("SELECT current_user").fetchone()[0]
    with psycopg.connect(owner, autocommit=True) as conn:
        for schema in ("public", "optimus_usage"):
            conn.execute(sql.SQL("GRANT CREATE ON SCHEMA {} TO {}").format(sql.Identifier(schema), sql.Identifier(role)))
    ready = grants()
    assert all(
        ready[name]
        for name in (
            "inventory_schema_create",
            "inventory_select",
            "inventory_insert",
            "usage_schema_usage",
            "usage_schema_create",
            "plpgsql_usage",
            "ledger_select",
        )
    )
    UsageStore(restricted).migrate()
    assert _applied(owner)[-1] == "003_memory_episodes.sql"
    assert list(migration_status().values()) == ["matched", "matched", "matched"]
    with psycopg.connect(owner, autocommit=True) as conn:
        conn.execute(sql.SQL("REVOKE CREATE ON SCHEMA optimus_usage FROM {}").format(sql.Identifier(role)))
        conn.execute(sql.SQL("REVOKE INSERT ON optimus_usage_schema_migrations FROM {}").format(sql.Identifier(role)))
    applied = grants()
    assert not applied["usage_schema_create"] and not applied["inventory_insert"]
    assert applied["inventory_schema_create"] and applied["inventory_select"]
    UsageStore(restricted).migrate()


def test_runbook_checks_archive_grants_when_another_role_applied_003(limited: tuple[str, str]) -> None:
    import re

    from psycopg import sql

    owner, restricted = limited
    UsageStore(owner).migrate()
    runbook = (Path(__file__).resolve().parents[3] / "docs/runbooks/memory-episode-archive.md").read_text(encoding="utf-8")
    match = re.search(r"<!-- runbook-sql: archive-permissions -->\s*```sql\s*(.*?)\s*```", runbook, re.DOTALL)
    assert match is not None
    with psycopg.connect(restricted) as conn:
        role = conn.execute("SELECT current_user").fetchone()[0]
        assert conn.execute(match.group(1)).fetchone() == (False, False, False)
    with psycopg.connect(owner, autocommit=True) as conn:
        conn.execute(sql.SQL("GRANT CREATE ON SCHEMA public TO {}").format(sql.Identifier(role)))
        with pytest.raises(StoreError, match="unavailable"):
            _record(UsageStore(restricted))
        conn.execute(sql.SQL("GRANT SELECT, INSERT, UPDATE ON optimus_usage.memory_episode TO {}").format(sql.Identifier(role)))
    with psycopg.connect(restricted) as conn:
        assert conn.execute(match.group(1)).fetchone() == (True, True, True)
    assert _record(UsageStore(restricted)) == "inserted"
