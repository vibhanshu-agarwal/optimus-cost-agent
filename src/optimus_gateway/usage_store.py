"""The Gateway-owned Postgres ledger for durable usage capture (Plan 12.8; memory design v4 section 7; ADR-032).

Only the Gateway holds the database credential. One transaction per batch: a per-stream advisory lock and the
committed cursor; an idempotent replay of records already committed (each must carry its stored digest); the ordering
check (`durable_outbox.follows`) for each new record; the immutable event; the receipt projection (the original
receipt, an alias for an identical replay of a settled Gateway request, or conflict evidence that is never a charge);
the coverage projection; the cursor advance. Only a committed batch is acknowledged, naming this ledger instance, the
stream, the sequence and the digest. Facts are immutable in the database itself (migration 001's triggers).

A stream this ledger has never seen whose sender believes an earlier prefix was committed (by a replaced ledger, or
before its acknowledged segments were compacted) starts here with an explicit gap: the prefix is recorded as
unavailable to this ledger, never certified. Migrations are digest-pinned like the evidence ledger's, in their own
schema; this module never opens the evidence-handoff store or its database.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import threading
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from psycopg.conninfo import make_conninfo

from optimus_security import usage_capture_contract as uc
from optimus_security.accounting_config import AccountingConfig
from optimus_security.durable_outbox import GAP_KIND, GENESIS, Record, follows

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_ROOT = REPO_ROOT / "migrations" / "optimus_usage"
# Digests are pinned to LF-normalized SQL bytes; changing a migration requires a new file.
_PINNED: tuple[tuple[str, str], ...] = (
    (
        "001_durable_capture.sql",
        "90b54892de149c8e6b73bfbdd5ea6f59cd0523c22e0b7c8f79c446e557cded77",
    ),  # pragma: allowlist secret - SQL migration integrity hash, not a credential
    (
        "002_savings_report.sql",
        "3186ff75eb04a0bef1d00e746ff57f167cb0c3badffbfedf78f081c09ae2ff38",
    ),  # pragma: allowlist secret - SQL migration integrity hash, not a credential
    (
        "003_memory_episodes.sql",
        "1b5f2a3448314c111e6a03212ea4533b3872ba5a600ef6b3fb7bd71eebfa50f1",
    ),  # pragma: allowlist secret - SQL migration integrity hash, not a credential
)
# Plan 12.16: archive first use and ingest share `migrate`; one database-scoped transaction lock orders them before the
# inventory table is created or read. Seeds 0-2 are ingest's per-stream, per-attempt and per-epoch locks.
_MIGRATE_LOCK = "optimus_usage:migrate"
_MIGRATE_SEED = 3
# Plan 12.9 (ADR-034): a report's whole database budget, connection to last statement (agent-selected).
REPORT_BUDGET_MS = 5000


# A lost connection, an expired lock wait or a cancelled statement: retryable, never acknowledged.
_UNAVAILABLE = (psycopg.OperationalError, psycopg.errors.LockNotAvailable, psycopg.errors.QueryCanceled)
# Plan 12.16: a migration's DDL failures as stable readiness codes, by SQLSTATE: insufficient privilege, and an object the
# migration creates (table, index or trigger, function) already existing unrecorded.
_MIGRATION_REFUSALS = {"42501": "migration_denied", "42P07": "schema_conflict", "42710": "schema_conflict", "42723": "schema_conflict"}
# Plan 12.16: an archive page or purge that lost a race or a bounded wait, by SQLSTATE: serialization failure (a purge committed
# after the page's snapshot), lock not available, statement cancelled by its timeout.
_EPISODE_BUSY = frozenset({"40001", "55P03", "57014"})


class StoreError(Exception):
    """``code``: unavailable (retryable), migration_file_missing, migration_digest_mismatch, migration_denied (the role may
    not run the DDL), schema_conflict (an object the migration creates already exists unrecorded), cursor_mismatch, order or
    duplicate_event. Never carries record content."""

    def __init__(self, code: str, *, committed: tuple[int, str] | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.committed = committed


@dataclass(frozen=True)
class IngestResult:
    ack: uc.CaptureAck
    inserted: int
    replayed: int


@dataclass(frozen=True)
class ReportFacts:
    """One report scope as of one snapshot: each canonical receipt's event payload with its late and conflict flags,
    each turn's epoch states (None: an epoch with no coverage row) and its Auto/fixed selections. ``too_large``: a bound
    was exceeded, and nothing else is returned."""

    ledger_instance: str
    as_of: datetime
    receipts: tuple[tuple[dict[str, Any], bool, bool], ...]
    epochs: Mapping[str, tuple[str | None, ...]]
    selections: Mapping[str, tuple[str, ...]]
    too_large: bool = False
    uncommitted_streams: int | None = None  # host frontiers not yet committed here; None: the host supplied none
    uncovered_streams: int = 0  # host streams behind the scope's facts that no supplied frontier covers
    stream_gaps: int = 0
    unallocated_costs: tuple[str | None, ...] = ()  # session-less receipts on the scope's streams; None: unknown cost


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\r", b"\n")).hexdigest()


def verify_migrations() -> None:
    for filename, pinned in _PINNED:
        path = MIGRATIONS_ROOT / filename
        if not path.is_file():
            raise StoreError("migration_file_missing")
        if _digest(path) != pinned:
            raise StoreError("migration_digest_mismatch")


class UsageStore:
    """One ledger instance in one database. Each operation opens its own connection (as the evidence store does)."""

    def __init__(self, conninfo: str, *, connect_timeout: int = 5, lock_timeout_ms: int = 5000, statement_timeout_ms: int = 30000) -> None:
        self._conninfo = conninfo
        self._connect_timeout = connect_timeout
        self.lock_timeout_ms = lock_timeout_ms  # agent-selected
        self.statement_timeout_ms = statement_timeout_ms  # agent-selected
        self.report_budget_ms = REPORT_BUDGET_MS
        self.ledger_instance: str | None = None

    @classmethod
    def from_config(cls, config: AccountingConfig, password: str) -> UsageStore:
        """A store for the approved configuration, with the password the Gateway resolved from its own keyring namespace.
        The password is only ever in this process's connection string, never logged or persisted."""
        conninfo = make_conninfo(host=config.host, port=config.port, dbname=config.database, user=config.user, password=password)
        return cls(conninfo, connect_timeout=config.connect_timeout_seconds)

    def _connect(self, deadline: float | None = None) -> psycopg.Connection[Any]:
        """A connection; with a request ``deadline`` (Plan 12.16 archive calls) the connect wait is clipped to what is left
        (libpq's two-second floor applies) and an expired deadline is ``timeout``."""
        timeout = self._connect_timeout
        if deadline is not None:
            budget = _left(deadline) - ARCHIVE_MARGIN_S
            if budget < 2:  # libpq's connect_timeout floor is two seconds: an attempt that cannot fit is never started
                raise StoreError("timeout")
            timeout = min(timeout, int(budget))
        try:
            return psycopg.connect(self._conninfo, connect_timeout=timeout)
        except psycopg.OperationalError:
            raise StoreError("timeout" if deadline is not None and _left(deadline) <= 0 else "unavailable") from None

    def migrate(self) -> str:
        """Apply the pinned migrations (refusing changed bytes) and return this database's ledger instance ID. Any failure
        rolls the whole transaction back: nothing is half applied, and the caller's outbox and cursor are untouched."""
        verify_migrations()
        try:
            with self._connect() as conn:
                self._bound(conn)
                conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, %s))", (_MIGRATE_LOCK, _MIGRATE_SEED))
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS optimus_usage_schema_migrations ("
                    "filename TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
                )
                for filename, pinned in _PINNED:
                    row = conn.execute("SELECT sha256 FROM optimus_usage_schema_migrations WHERE filename = %s", (filename,)).fetchone()
                    if row is not None:
                        if row[0] != pinned:
                            raise StoreError("migration_digest_mismatch")
                        continue
                    conn.execute((MIGRATIONS_ROOT / filename).read_text(encoding="utf-8"))  # type: ignore[arg-type]
                    conn.execute("INSERT INTO optimus_usage_schema_migrations(filename, sha256) VALUES (%s, %s)", (filename, pinned))
                row = conn.execute("SELECT ledger_instance_id FROM optimus_usage.ledger_instance ORDER BY created_at LIMIT 1").fetchone()
                if row is None:
                    instance = uuid.uuid4().hex
                    conn.execute("INSERT INTO optimus_usage.ledger_instance(ledger_instance_id) VALUES (%s)", (instance,))
                else:
                    instance = row[0]
                conn.commit()
        except _UNAVAILABLE:
            raise StoreError("unavailable") from None
        except psycopg.Error as exc:
            refusal = _MIGRATION_REFUSALS.get(exc.sqlstate or "")
            if refusal is None:
                raise
            raise StoreError(refusal) from None
        self.ledger_instance = instance
        return instance

    def record_episode(self, project: str, session: str, sequence: int, episode_id: str, summary: str, digest: str) -> str:
        """Plan 12.16: archive one checked episode under its unique key. An insert never replaces a row: "inserted", "replayed"
        (the same bytes are already live), "purged" (the key's purge marker stands; the payload is not revived) or "conflict"
        (different bytes for a live key, refused). ``StoreError`` as `migrate`, or ``unavailable``."""
        instance = self.ledger_instance or self.migrate()
        key = (project, session, sequence)
        try:
            with self._connect() as conn:
                self._bound(conn)
                inserted = conn.execute(
                    "INSERT INTO optimus_usage.memory_episode (project_id, session, sequence, episode_id, ledger_instance_id, summary, "
                    "summary_sha256) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1",
                    (*key, episode_id, instance, summary, digest),
                ).fetchone()
                existing = (
                    None
                    if inserted
                    else conn.execute(
                        "SELECT summary_sha256 FROM optimus_usage.memory_episode WHERE project_id = %s AND session = %s AND sequence = %s",
                        key,
                    ).fetchone()
                )
                conn.commit()
        except psycopg.Error:
            raise StoreError("unavailable") from None
        if inserted:
            return "inserted"
        if existing is None:
            return "conflict"  # the episode ID is held by another key
        return "purged" if existing[0] is None else "replayed" if existing[0] == digest else "conflict"

    def episode_keys(
        self, project: str, keys: Sequence[tuple[str, int]], *, deadline: float | None = None
    ) -> tuple[frozenset[tuple[str, int]], bool]:
        """Plan 12.16 archive status, from one read-only repeatable-read snapshot: which of ``keys`` have a row (live, or a purge
        marker, which accounts for its key), and whether the project has any live row. Never migrates: a ledger without every
        pinned migration is ``unavailable``."""
        try:
            with self._connect(deadline) as conn, _cancel_at(conn, deadline):
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                conn.read_only = True
                sql = _budgeted(conn, deadline)
                self._bound(sql, deadline)
                applied = dict(sql.execute("SELECT filename, sha256 FROM optimus_usage_schema_migrations").fetchall())
                if any(applied.get(filename) != pinned for filename, pinned in _PINNED):
                    raise StoreError("unavailable")
                rows = sql.execute(
                    "SELECT session, sequence FROM optimus_usage.memory_episode WHERE project_id = %s AND (session, sequence) IN "
                    "(SELECT * FROM unnest(%s::text[], %s::bigint[]))",
                    (project, [k[0] for k in keys], [k[1] for k in keys]),
                ).fetchall()
                visible = sql.execute(
                    "SELECT EXISTS (SELECT 1 FROM optimus_usage.memory_episode WHERE project_id = %s AND summary IS NOT NULL)", (project,)
                ).fetchone()
        except psycopg.Error:
            raise StoreError("unavailable") from None
        return frozenset((str(s), int(n)) for s, n in rows), bool(visible and visible[0])

    def _require_pins(self, conn: psycopg.Connection[Any]) -> str:
        """A reader never migrates: a ledger without every pinned migration is ``unavailable``. Returns the ledger instance."""
        applied = dict(conn.execute("SELECT filename, sha256 FROM optimus_usage_schema_migrations").fetchall())
        instance = conn.execute("SELECT ledger_instance_id FROM optimus_usage.ledger_instance ORDER BY created_at LIMIT 1").fetchone()
        if any(applied.get(filename) != pinned for filename, pinned in _PINNED) or instance is None:
            raise StoreError("unavailable")
        return str(instance[0])

    @contextlib.contextmanager
    def episode_page(
        self, project: str, after: tuple[datetime, str] | None, limit: int, *, deadline: float | None = None
    ) -> Iterator[tuple[str, list[tuple[Any, ...]]]]:
        """Plan 12.16 `/memory episodes`: up to ``limit`` live rows of ``project``, newest first, read `FOR SHARE` in one
        read-write repeatable-read transaction. The row locks are held while the caller stays inside the block (the Gateway
        writes the whole reply there), so a purge of a row on the page waits for the send; the transaction and connection close
        on every exit. Yields (ledger instance, [(recorded_at, episode_id, summary, summary_sha256)]). ``StoreError``:
        ``busy`` (a purge got there first, or a lock wait expired) or ``unavailable``."""
        conn = self._connect(deadline)
        try:
            with _cancel_at(conn, deadline):  # the query is cancelled at the deadline; the held locks are not (no query runs)
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                sql = _budgeted(conn, deadline)
                self._bound(sql, deadline)
                instance = self._require_pins(sql)
                self._bound(sql, deadline)  # re-clipped to what is left before the statement that can wait on a lock
                where, params = "project_id = %s AND summary IS NOT NULL", list[Any]([project])
                if after is not None:
                    where, params = where + " AND (recorded_at, episode_id) < (%s, %s)", [*params, *after]
                rows = sql.execute(
                    f"SELECT recorded_at, episode_id, summary, summary_sha256 FROM optimus_usage.memory_episode WHERE {where} "  # nosec B608 - fixed fragments; values are bound
                    "ORDER BY recorded_at DESC, episode_id DESC LIMIT %s FOR SHARE",
                    [*params, limit],
                ).fetchall()
        except StoreError:
            _quietly(conn.close)
            raise
        except psycopg.Error as exc:
            _quietly(conn.close)
            raise StoreError("busy" if exc.sqlstate in _EPISODE_BUSY else "unavailable") from None
        try:
            yield instance, rows
        finally:
            _quietly(conn.rollback)
            _quietly(conn.close)

    def episode_row(self, project: str, episode_id: str, *, deadline: float | None = None) -> tuple[str, tuple[Any, ...] | None]:
        """Plan 12.16: one episode of ``project`` as a purge confirmation shows it, and the ledger instance:
        (recorded_at, summary or None when purged, summary_sha256 or None), or None when the project has no such episode."""
        try:
            with self._connect(deadline) as conn, _cancel_at(conn, deadline):
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                conn.read_only = True
                sql = _budgeted(conn, deadline)
                self._bound(sql, deadline)
                instance = self._require_pins(sql)
                row = sql.execute(
                    "SELECT recorded_at, summary, summary_sha256 FROM optimus_usage.memory_episode "
                    "WHERE project_id = %s AND episode_id = %s",
                    (project, episode_id),
                ).fetchone()
        except psycopg.Error:
            raise StoreError("unavailable") from None
        return instance, None if row is None else tuple(row)

    @contextlib.contextmanager
    def episode_row_held(
        self, project: str, episode_id: str, *, deadline: float | None = None
    ) -> Iterator[tuple[str, tuple[Any, ...] | None]]:
        """Plan 12.16 (Codex CP3 review, new 2): `episode_row` for a purge confirmation, read `FOR SHARE` in one read-write
        repeatable-read transaction held while the caller stays inside the block (the Gateway writes the reply there), so a purge
        that commits meanwhile waits for the send, and a confirmation never shows text a purge already removed. ``StoreError``:
        ``busy`` or ``unavailable``."""
        conn = self._connect(deadline)
        try:
            with _cancel_at(conn, deadline):
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                sql = _budgeted(conn, deadline)
                self._bound(sql, deadline)
                instance = self._require_pins(sql)
                self._bound(sql, deadline)  # re-clipped before the statement that can wait on the row lock
                row = sql.execute(
                    "SELECT recorded_at, summary, summary_sha256 FROM optimus_usage.memory_episode "
                    "WHERE project_id = %s AND episode_id = %s FOR SHARE",
                    (project, episode_id),
                ).fetchone()
        except StoreError:
            _quietly(conn.close)
            raise
        except psycopg.Error as exc:
            _quietly(conn.close)
            raise StoreError("busy" if exc.sqlstate in _EPISODE_BUSY else "unavailable") from None
        try:
            yield instance, None if row is None else tuple(row)
        finally:
            _quietly(conn.rollback)
            _quietly(conn.close)

    def purge_episode(
        self, project: str, episode_id: str, digest: str, ledger: str, action: str, *, deadline: float | None = None
    ) -> dict[str, str]:
        """Plan 12.16 direct episode purge, bound to what the user confirmed. Under the row lock, in one transaction with
        `synchronous_commit = local` on a logged table with fsync on, the live row becomes its purge marker (key and receipt
        only). ``result``: "purged" (this action, now or on an earlier lost reply), "already_purged" (another action),
        "changed" (the live row is not the one confirmed), "wrong_ledger", "not_found", "not_durable" (fsync off or an unlogged
        table: refused, nothing written), "timeout" (a lock or statement wait expired: rolled back) or "uncertain" (the commit's
        outcome is unknown: the same action reconciles it); with the effective `synchronous_commit` and `fsync` when they were
        read. A failure before any write is ``StoreError("unavailable")``."""
        conn = self._connect(deadline)
        committing = False
        try:
            with _cancel_at(conn, deadline), conn.transaction():  # a cancel during the commit leaves it uncertain, never done
                sql = _budgeted(conn, deadline)
                self._bound(sql, deadline)
                instance = self._require_pins(sql)
                sql.execute("SET LOCAL synchronous_commit = 'local'")
                setting = {
                    "synchronous_commit": str(sql.execute("SHOW synchronous_commit").fetchone()[0]),  # type: ignore[index]
                    "fsync": str(sql.execute("SHOW fsync").fetchone()[0]),
                }  # type: ignore[index]
                logged = sql.execute("SELECT relpersistence FROM pg_class WHERE oid = 'optimus_usage.memory_episode'::regclass").fetchone()
                if setting["fsync"] != "on" or logged != ("p",):
                    return {"result": "not_durable", **setting}
                if instance != ledger:
                    return {"result": "wrong_ledger", **setting}
                self._bound(sql, deadline)  # re-clipped to what is left before the statement that can wait on the row lock
                row = sql.execute(
                    "SELECT summary_sha256, purge_action FROM optimus_usage.memory_episode WHERE project_id = %s "
                    "AND episode_id = %s FOR UPDATE",
                    (project, episode_id),
                ).fetchone()
                if row is None:
                    return {"result": "not_found", **setting}
                if row[0] is None:
                    return {"result": "purged" if row[1] == action else "already_purged", **setting}
                if row[0] != digest:
                    return {"result": "changed", **setting}
                sql.execute(
                    "UPDATE optimus_usage.memory_episode SET summary = NULL, summary_sha256 = NULL, purged_at = now(), "
                    "purge_action = %s WHERE project_id = %s AND episode_id = %s",
                    (action, project, episode_id),
                )
                if deadline is not None and _left(deadline) <= ARCHIVE_MARGIN_S:
                    raise _Expired  # the commit never starts after the budget: rolled back, so the answer is `timeout`
                committing = True  # leaving the block commits; a failure from here on leaves the outcome unknown
            return {"result": "purged", **setting}
        except StoreError as exc:
            if exc.code == "timeout":  # a statement refused at the budget, inside the transaction: rolled back, nothing written
                return {"result": "timeout"}
            raise
        except _Expired:
            return {"result": "timeout"}
        except psycopg.Error as exc:
            if committing:
                return {"result": "uncertain"}
            if exc.sqlstate in _EPISODE_BUSY:
                return {"result": "timeout"}
            raise StoreError("unavailable") from None
        finally:
            _quietly(conn.close)

    def ingest(self, batch: uc.CaptureBatch) -> IngestResult:
        """Commit one batch atomically and acknowledge exactly what was committed."""
        instance = self.ledger_instance or self.migrate()
        try:
            with self._connect() as conn:
                self._bound(conn)
                result = self._ingest(conn, instance, batch)
                conn.commit()
                return result
        except _UNAVAILABLE:
            raise StoreError("unavailable") from None

    def report_facts(
        self,
        session_id: str,
        turn_id: str | None,
        *,
        frontier: Sequence[tuple[str, int]] | None,
        deadline: float,
        max_attempts: int,
        max_turns: int,
    ) -> ReportFacts:
        """One session's (or one turn's) facts for the usage report, from one read-only repeatable-read transaction that
        ends by ``deadline`` (`time.monotonic`): every statement is capped at the time left, none starts after it, and a
        statement still running at it is cancelled. Writes nothing and never migrates: a ledger without every pinned
        migration is unavailable. ``frontier`` is the host's confirmed records per stream (None: not supplied).
        ``StoreError``: ``timeout`` (the deadline, or a lock or statement wait, expired) or ``unavailable``."""
        deadline = min(deadline, time.monotonic() + self.report_budget_ms / 1000)
        try:
            # libpq's connect_timeout has a two-second floor; an expired connection attempt's result is discarded. It leaves
            # a second of the deadline: on Windows a refused connection surfaces only when this timeout expires, and a
            # report that never connected is an unavailable ledger, however long that took to learn.
            try:
                conn = psycopg.connect(self._conninfo, connect_timeout=max(2, min(self._connect_timeout, math.ceil(_left(deadline)) - 1)))
            except psycopg.Error:
                raise StoreError("unavailable") from None
            with conn:
                conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
                conn.read_only = True
                canceller = threading.Timer(_left(deadline), lambda: _quietly(conn.cancel_safe))
                canceller.daemon = True
                canceller.start()
                try:
                    bounded = _Deadlined(conn, deadline)
                    bounded.execute(f"SET LOCAL lock_timeout = '{_left_ms(deadline)}ms'")
                    bounded.execute(f"SET LOCAL statement_timeout = '{_left_ms(deadline)}ms'")
                    return self._report_facts(bounded, session_id, turn_id, frontier, max_attempts, max_turns)  # type: ignore[arg-type]
                finally:
                    canceller.cancel()
        except psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable:
            raise StoreError("timeout") from None
        except psycopg.Error:
            raise StoreError("timeout" if _left(deadline) <= 0 else "unavailable") from None

    def _report_facts(
        self,
        conn: psycopg.Connection[Any],
        session_id: str,
        turn_id: str | None,
        frontier: Sequence[tuple[str, int]] | None,
        max_attempts: int,
        max_turns: int,
    ) -> ReportFacts:
        applied = dict(conn.execute("SELECT filename, sha256 FROM optimus_usage_schema_migrations").fetchall())
        if any(applied.get(filename) != pinned for filename, pinned in _PINNED):
            raise StoreError("unavailable")
        instance_row = conn.execute("SELECT ledger_instance_id FROM optimus_usage.ledger_instance ORDER BY created_at LIMIT 1").fetchone()
        as_of_row = conn.execute("SELECT now()").fetchone()
        if instance_row is None or as_of_row is None:
            raise StoreError("unavailable")
        scope = (session_id, turn_id, turn_id)
        receipts = conn.execute(
            "SELECT e.payload, r.late, EXISTS (SELECT 1 FROM optimus_usage.receipt_conflict c "
            "WHERE c.attempt_id = r.attempt_id OR c.existing_attempt_id = r.attempt_id), e.stream_id "
            "FROM optimus_usage.capture_event e JOIN optimus_usage.attempt_receipt r ON r.stream_id = e.stream_id AND r.sequence = e.sequence "
            "WHERE e.kind = %s AND e.payload->>'session_id' = %s AND (%s::text IS NULL OR r.turn_id = %s) "
            "ORDER BY r.turn_id, r.attempt_id LIMIT %s",
            (uc.ATTEMPT_RECEIPT, *scope, max_attempts + 1),
        ).fetchall()
        events = conn.execute(
            "SELECT kind, payload->>'turn_id', payload->>'epoch_id', payload->>'selection', stream_id FROM optimus_usage.capture_event "
            "WHERE kind IN (%s, %s) AND payload->>'session_id' = %s AND (%s::text IS NULL OR payload->>'turn_id' = %s) LIMIT %s",
            (uc.EPOCH_BEGIN, uc.TURN_REPORT_CONTEXT, *scope, 4 * max_turns + 1),
        ).fetchall()
        epochs: dict[str, set[str]] = {}
        selections: dict[str, set[str]] = {}
        for _, turn, epoch_id, _, _ in events:
            epochs.setdefault(turn, set()).add(epoch_id)
        for kind, turn, _, selection, _ in events:
            if kind == uc.TURN_REPORT_CONTEXT:
                selections.setdefault(turn, set()).add(selection)
        for payload, _, _, _ in receipts:
            epochs.setdefault(payload["turn_id"], set()).add(payload["epoch_id"])
        instance, as_of = instance_row[0], as_of_row[0].astimezone(UTC)
        if len(receipts) > max_attempts or len(events) > 4 * max_turns or len(epochs) > max_turns:
            return ReportFacts(instance, as_of, (), {}, {}, too_large=True)
        # Delivery: how many of the host's confirmed frontiers this ledger has not committed (a stream it has no cursor for
        # is uncommitted, whatever the sequence), how many host streams behind the scope's facts no frontier covers, and
        # the gaps (retracted spans and spans a replaced ledger never received) in every stream either names.
        fact_streams = {r[3] for r in receipts} | {e[4] for e in events}
        uncommitted = None
        if frontier:  # an empty frontier proves nothing, like an absent one
            committed = dict(
                conn.execute(
                    "SELECT stream_id, sequence FROM optimus_usage.drain_cursor WHERE ledger_instance_id = %s AND stream_id = ANY(%s)",
                    (instance_row[0], [stream for stream, _ in frontier]),
                ).fetchall()
            )
            uncommitted = sum(stream not in committed or committed[stream] < sequence for stream, sequence in frontier)
        uncovered = len(fact_streams - {stream for stream, _ in frontier or ()})
        streams = sorted(fact_streams | {stream for stream, _ in frontier or ()})
        unallocated = conn.execute(  # canonical receipts only, as the session's are: an alias or replay adds nothing
            "SELECT r.reported_cost_usd::text FROM optimus_usage.attempt_receipt r JOIN optimus_usage.capture_event e "
            "ON e.stream_id = r.stream_id AND e.sequence = r.sequence "
            "WHERE r.stream_id = ANY(%s) AND e.kind = %s AND e.payload->>'session_id' IS NULL LIMIT %s",
            (streams, uc.ATTEMPT_RECEIPT, max_attempts + 1),  # the frontier's streams too: overhead before any turn
        ).fetchall()
        if len(unallocated) > max_attempts:
            return ReportFacts(instance, as_of, (), {}, {}, too_large=True)
        gaps_row = conn.execute(
            "SELECT (SELECT count(*) FROM optimus_usage.capture_event WHERE stream_id = ANY(%s) AND kind = %s) + "
            "(SELECT count(*) FROM optimus_usage.coverage_epoch WHERE stream_id = ANY(%s) AND epoch_id LIKE 'unavailable:%%')",
            (streams, GAP_KIND, streams),
        ).fetchone()
        states = dict(
            conn.execute(
                "SELECT epoch_id, state FROM optimus_usage.coverage_epoch WHERE epoch_id = ANY(%s)",
                (sorted({epoch for ids in epochs.values() for epoch in ids}),),
            ).fetchall()
        )
        return ReportFacts(
            instance,
            as_of,
            tuple((dict(payload), late, conflict) for payload, late, conflict, _ in receipts),
            {turn: tuple(sorted((states.get(epoch) for epoch in ids), key=str)) for turn, ids in epochs.items()},
            {turn: tuple(sorted(values)) for turn, values in selections.items()},
            uncommitted_streams=uncommitted,
            uncovered_streams=uncovered,
            stream_gaps=int(gaps_row[0]) if gaps_row else 0,
            unallocated_costs=tuple(row[0] for row in unallocated),
        )

    def _bound(self, conn: psycopg.Connection[Any], deadline: float | None = None) -> None:
        """Bound this transaction's lock waits and statements; expiry rolls it back and is retryable, never acknowledged. With a
        request ``deadline`` (Plan 12.16 archive calls) both end ARCHIVE_MARGIN_S before it, so the answer (a purge's
        `timeout` included) is sent before the Gateway's own deadline replaces it."""
        lock, statement = int(self.lock_timeout_ms), int(self.statement_timeout_ms)
        if deadline is not None:
            left = _left_ms(deadline - ARCHIVE_MARGIN_S)
            lock, statement = min(lock, left), min(statement, left)
        conn.execute(f"SET LOCAL lock_timeout = '{lock}ms'")
        conn.execute(f"SET LOCAL statement_timeout = '{statement}ms'")

    def _ingest(self, conn: psycopg.Connection[Any], instance: str, batch: uc.CaptureBatch) -> IngestResult:
        stream = batch.stream_id
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (stream,))
        row = conn.execute(
            "SELECT writer, sequence, record_digest FROM optimus_usage.drain_cursor WHERE ledger_instance_id = %s AND stream_id = %s",
            (instance, stream),
        ).fetchone()
        if row is not None and row[0] != batch.writer:
            raise StoreError("order")  # a stream never changes owner
        base = (row[1], row[2]) if row is not None else None
        replayed = 0
        records = list(batch.records)
        if base is None or batch.after_sequence > base[0]:
            # The sender's committed prefix is ahead of this ledger (a new or replaced ledger, or one restored from an
            # older backup): the missing span is recorded as unavailable here, never certified.
            if batch.after_sequence > (0 if base is None else base[0]):
                self._project_gap(conn, stream, 1 if base is None else base[0] + 1, batch.after_sequence, batch.ledger_instance)
            base = (batch.after_sequence, batch.after_digest)
        else:
            while records and records[0].sequence <= base[0]:
                stored = conn.execute(
                    "SELECT record_digest FROM optimus_usage.capture_event WHERE stream_id = %s AND sequence = %s",
                    (stream, records[0].sequence),
                ).fetchone()
                if stored is None or stored[0] != records[0].digest:
                    raise StoreError("cursor_mismatch", committed=base)
                records.pop(0)
                replayed += 1
            if records and (batch.after_sequence, batch.after_digest) != base and records[0].sequence != base[0] + 1:
                raise StoreError("cursor_mismatch", committed=base)
        conflicts = 0
        for record in records:
            if follows(record, base[0], base[1]):
                raise StoreError(
                    "cursor_mismatch" if record.sequence > base[0] + 1 and record.payload.get("kind") != GAP_KIND else "order",
                    committed=base,
                )
            inserted = conn.execute(
                "INSERT INTO optimus_usage.capture_event (stream_id, sequence, event_id, writer, kind, prev_digest, record_digest, payload) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING RETURNING sequence",
                (
                    stream,
                    record.sequence,
                    record.event_id,
                    batch.writer,
                    record.payload["kind"],
                    record.prev,
                    record.digest,
                    json.dumps(record.payload),
                ),
            ).fetchone()
            if inserted is None:
                raise StoreError("duplicate_event", committed=base)
            conflicts += self._project(conn, stream, record)
            base = (record.sequence, record.digest)
        if base[0] == 0:
            raise StoreError("order")  # nothing committed and nothing to acknowledge
        if records or row is None:
            conn.execute(
                "INSERT INTO optimus_usage.drain_cursor (ledger_instance_id, stream_id, writer, sequence, record_digest) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (ledger_instance_id, stream_id) DO UPDATE "
                "SET sequence = EXCLUDED.sequence, record_digest = EXCLUDED.record_digest, updated_at = NOW()",
                (instance, stream, batch.writer, base[0], base[1]),
            )
        return IngestResult(uc.CaptureAck(instance, stream, base[0], base[1], conflicts), len(records), replayed)

    def _project_gap(self, conn: psycopg.Connection[Any], stream: str, first: int, last: int, prior_ledger: str | None) -> None:
        conn.execute(
            "INSERT INTO optimus_usage.coverage_epoch (epoch_id, stream_id, state, reasons) VALUES (%s, %s, 'incomplete', %s) "
            "ON CONFLICT (epoch_id) DO NOTHING",
            (
                f"unavailable:{stream}:{first}-{last}",
                stream,
                [f"stream_span_unavailable:{first}-{last}", f"prior_ledger:{prior_ledger or 'unknown'}"],
            ),
        )

    def _project(self, conn: psycopg.Connection[Any], stream: str, record: Record) -> int:
        """Project one new event; returns 1 for a conflicting receipt (recorded as evidence), else 0."""
        payload = record.payload
        kind = payload["kind"]
        if kind == uc.ATTEMPT_RECEIPT:
            conflicts = self._project_receipt(conn, stream, record)
            self._certify(conn, payload["epoch_id"])  # a late or conflicting receipt downgrades a certified epoch
            return conflicts
        if kind == uc.INTEGRITY_FAILURE:
            if payload["epoch_id"]:
                self._certify(conn, payload["epoch_id"])  # also after the close: a certified epoch is downgraded
            return 0
        if kind in uc.SNAPSHOT_VERSIONS:  # the contract verified the content-derived ID; a repeat keeps the first capture
            body = {key: value for key, value in payload.items() if key not in {"kind", "at", "snapshot_id"}}
            conn.execute(
                "INSERT INTO optimus_usage.price_snapshot (snapshot_id, kind, body, captured_at, stream_id, sequence) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (snapshot_id) DO NOTHING",
                (payload["snapshot_id"], kind, json.dumps(body), payload["at"], stream, record.sequence),
            )
            return 0
        if kind in {uc.GATEWAY_ATTEMPT_INTENT, uc.GATEWAY_ATTEMPT_OUTCOME}:
            host_request_id = payload.get("host_request_id") if kind == uc.GATEWAY_ATTEMPT_INTENT else self._host_request_of(conn, payload)
            self._recertify_for(conn, [host_request_id] if host_request_id else [])
            return 0
        if kind == uc.EPOCH_BEGIN:
            conn.execute(
                "INSERT INTO optimus_usage.coverage_epoch (epoch_id, stream_id, turn_id, begin_sequence, state) "
                "VALUES (%s, %s, %s, %s, 'open') ON CONFLICT (epoch_id) DO UPDATE SET begin_sequence = EXCLUDED.begin_sequence, updated_at = NOW()",
                (payload["epoch_id"], stream, payload["turn_id"], record.sequence),
            )
        elif kind == uc.EPOCH_CLOSE:
            self._project_close(conn, stream, record)
        elif kind == GAP_KIND:
            conn.execute(
                "UPDATE optimus_usage.coverage_epoch SET state = 'incomplete', reasons = array_append(reasons, %s), updated_at = NOW() "
                "WHERE stream_id = %s AND state = 'open'",
                (f"stream_gap:{payload['unconfirmed_from']}-{payload['unconfirmed_to']}", stream),
            )
        return 0

    def _host_request_of(self, conn: psycopg.Connection[Any], outcome: Mapping[str, Any]) -> str | None:
        row = conn.execute(
            "SELECT payload->>'host_request_id' FROM optimus_usage.capture_event WHERE writer = 'gateway' AND kind = %s "
            "AND payload->>'gateway_request_id' = %s AND (payload->>'attempt')::int = %s LIMIT 1",
            (uc.GATEWAY_ATTEMPT_INTENT, outcome["gateway_request_id"], outcome["attempt"]),
        ).fetchone()
        return row[0] if row else None

    def _project_receipt(self, conn: psycopg.Connection[Any], stream: str, record: Record) -> int:
        """One identity namespace: an attempt ID is either one canonical receipt or one alias of one, never both, and a
        Gateway request settles at most one canonical receipt. Projections of the same attempt or request from any stream
        are serialized by transaction-scoped advisory locks on both keys, taken in a fixed order."""
        p = record.payload
        keys = sorted({f"attempt:{p['attempt_id']}"} | ({f"request:{p['gateway_request_id']}"} if p["gateway_request_id"] else set()))
        for key in keys:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (key,))
        aliased = conn.execute(
            "SELECT a.canonical_attempt_id, r.gateway_request_id, r.settled_digest FROM optimus_usage.receipt_alias a "
            "JOIN optimus_usage.attempt_receipt r ON r.attempt_id = a.canonical_attempt_id WHERE a.attempt_id = %s",
            (p["attempt_id"],),
        ).fetchone()
        if aliased is not None:
            if (aliased[1], aliased[2]) == (p["gateway_request_id"], p["settled_digest"]):
                return 0  # the alias replayed: nothing new
            return self._conflict(conn, stream, record, aliased[0], "attempt_facts_differ")
        values = (
            p["attempt_id"],
            p["gateway_request_id"],
            p["epoch_id"],
            p["turn_id"],
            p["stage"],
            p["purpose"],
            p["outcome"],
            p["reported_cost_usd"],
            p["facts_digest"],
            p["settled_digest"],
            p["late"],
            stream,
            record.sequence,
        )
        inserted = conn.execute(
            "INSERT INTO optimus_usage.attempt_receipt (attempt_id, gateway_request_id, epoch_id, turn_id, stage, purpose, outcome, "
            "reported_cost_usd, facts_digest, settled_digest, late, stream_id, sequence) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING attempt_id",
            values,
        ).fetchone()
        if inserted is not None:
            return 0
        same_attempt = conn.execute(
            "SELECT facts_digest FROM optimus_usage.attempt_receipt WHERE attempt_id = %s", (p["attempt_id"],)
        ).fetchone()
        if same_attempt is not None:
            if same_attempt[0] == p["facts_digest"]:
                return 0  # an identical replay of the attempt: nothing new
            return self._conflict(conn, stream, record, p["attempt_id"], "attempt_facts_differ")
        owner = conn.execute(
            "SELECT attempt_id, settled_digest FROM optimus_usage.attempt_receipt WHERE gateway_request_id = %s", (p["gateway_request_id"],)
        ).fetchone()
        if owner is None:  # the insert conflicted on neither its attempt nor its Gateway request
            raise StoreError("order")
        if owner[1] == p["settled_digest"]:
            conn.execute(
                "INSERT INTO optimus_usage.receipt_alias (attempt_id, canonical_attempt_id, stream_id, sequence) VALUES (%s, %s, %s, %s)",
                (p["attempt_id"], owner[0], stream, record.sequence),
            )  # no alias exists for it (checked above under the locks), so no mapping is silently ignored
            return 0
        return self._conflict(conn, stream, record, owner[0], "gateway_request_settled_differently")

    def _conflict(self, conn: psycopg.Connection[Any], stream: str, record: Record, existing: str, reason: str) -> int:
        conn.execute(
            "INSERT INTO optimus_usage.receipt_conflict (stream_id, sequence, attempt_id, existing_attempt_id, reason) VALUES (%s, %s, %s, %s, %s)",
            (stream, record.sequence, record.payload["attempt_id"], existing, reason),
        )
        owner = conn.execute("SELECT epoch_id FROM optimus_usage.attempt_receipt WHERE attempt_id = %s", (existing,)).fetchone()
        if owner is not None and owner[0]:
            self._certify(conn, owner[0])  # the original's epoch is downgraded too, whichever stream it came from
        return 1

    def _project_close(self, conn: psycopg.Connection[Any], stream: str, record: Record) -> None:
        p = record.payload
        conn.execute(
            "INSERT INTO optimus_usage.coverage_epoch (epoch_id, stream_id, turn_id, close_sequence, state) VALUES (%s, %s, %s, %s, 'open') "
            "ON CONFLICT (epoch_id) DO UPDATE SET close_sequence = EXCLUDED.close_sequence, updated_at = NOW()",
            (p["epoch_id"], stream, p["turn_id"], record.sequence),
        )
        self._certify(conn, p["epoch_id"])

    def _certify(self, conn: psycopg.Connection[Any], epoch_id: str) -> None:
        """Recompute one epoch's coverage from persisted evidence alone (Checkpoint B finding 1); never from the host's flag
        by itself. Complete requires: a begin and a written close with `host_complete` and no pending invocation; every
        invocation that opened, ended; the close's identity parts bound by its digest; no stream gap inside the epoch; every
        persisted intent answered by a persisted receipt or alias; the settled identities equal to the persisted receipts,
        none of them in conflict and no late receipt; and, for every intent, Gateway physical attempts each with an outcome,
        a confirmed intent and no uncertain outcome. Anything missing keeps it incomplete with its reasons; evidence that
        arrives later re-certifies it. Serialized per epoch from before the first evidence read (a transaction-scoped
        lock; READ COMMITTED reads after it see every certification committed before it), so a stale evaluation never
        overwrites a newer downgrade."""
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 2))", (f"epoch:{epoch_id}",))
        row = conn.execute(
            "SELECT stream_id, begin_sequence, close_sequence FROM optimus_usage.coverage_epoch WHERE epoch_id = %s", (epoch_id,)
        ).fetchone()
        if row is None or row[2] is None:
            return  # not closed: it stays open
        stream, begin, close_seq = row
        reasons: list[str] = []
        close = self._event(conn, stream, close_seq)
        if begin is None:
            reasons.append("begin_missing")
        if not close["host_complete"]:
            reasons.append("host_incomplete")
        if close["pending_invocations"]:
            reasons.append("pending_invocations")
        opened = self._count(conn, stream, uc.INVOCATION_OPEN, epoch_id)
        if opened != self._count(conn, stream, uc.INVOCATION_END, epoch_id):
            reasons.append("invocation_not_ended")
        if self._count(conn, stream, uc.INTEGRITY_FAILURE, epoch_id):
            reasons.append("integrity_failure")
        settled, unknown, parts = self._identities(conn, stream, epoch_id, close_seq, close["identity_parts"])
        if parts != close["identity_parts"] or _identities_digest(epoch_id, settled, unknown) != close["identities_digest"]:
            reasons.append("identity_parts_incomplete")
        if (
            begin is not None
            and conn.execute(
                "SELECT 1 FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s AND sequence > %s AND sequence < %s LIMIT 1",
                (stream, GAP_KIND, begin, close_seq),
            ).fetchone()
        ):
            reasons.append("stream_gap")
        receipts = self._values(conn, stream, uc.ATTEMPT_RECEIPT, epoch_id, "attempt_id", late=False)
        if self._values(conn, stream, uc.ATTEMPT_RECEIPT, epoch_id, "attempt_id", late=True):
            reasons.append("late_receipt")
        if sorted(receipts) != sorted(settled):
            reasons.append("settled_identities_differ")
        persisted = {
            r[0]
            for r in conn.execute(
                "SELECT attempt_id FROM optimus_usage.attempt_receipt WHERE attempt_id = ANY(%s) "
                "UNION SELECT attempt_id FROM optimus_usage.receipt_alias WHERE attempt_id = ANY(%s)",
                (receipts, receipts),
            ).fetchall()
        }
        if set(receipts) - persisted:
            reasons.append("receipt_not_persisted")
        if (
            receipts
            and conn.execute(
                "SELECT 1 FROM optimus_usage.receipt_conflict WHERE attempt_id = ANY(%s) OR existing_attempt_id = ANY(%s) LIMIT 1",
                (receipts, receipts),
            ).fetchone()
        ):
            reasons.append("receipt_conflict")
        intents = self._values(conn, stream, uc.ATTEMPT_INTENT, epoch_id, "host_request_id")
        if any(not any(r == h or r.startswith(h + ":") for r in receipts) for h in intents):
            reasons.append("intent_without_receipt")
        if any(not any(r == h or r.startswith(h + ":") for h in intents) for r in receipts):
            reasons.append("receipt_without_intent")
        answered = {
            gateway_request_id: (outcome, attempt_id)
            for gateway_request_id, outcome, attempt_id in conn.execute(
                "SELECT payload->>'gateway_request_id', payload->>'outcome', payload->>'attempt_id' FROM optimus_usage.capture_event "
                "WHERE stream_id = %s "
                "AND kind = %s AND payload->>'epoch_id' = %s AND NOT (payload->>'late')::boolean",
                (stream, uc.ATTEMPT_RECEIPT, epoch_id),
            ).fetchall()
            if gateway_request_id
        }
        reasons += self._physical(conn, intents, answered)
        conn.execute(
            "UPDATE optimus_usage.coverage_epoch SET state = %s, reasons = %s, updated_at = NOW() WHERE epoch_id = %s",
            ("incomplete" if reasons else "complete", sorted(set(reasons)), epoch_id),
        )

    def _physical(self, conn: psycopg.Connection[Any], intents: list[str], answered: Mapping[str, tuple[str, str]]) -> list[str]:
        """Gateway physical evidence for the epoch's host requests, joined to its receipts pair by pair (`answered`: Gateway
        request ID -> the receipt's outcome and attempt ID): a Gateway request recorded for a host request is answered only
        by a receipt of that same host request. Each Gateway request's attempts must be numbered 1..n in one stream
        with no gap among their records, each with an outcome, a confirmed intent and nothing uncertain. A request that was
        sent needs a receipt; the receipt settles only the request's last attempt (a completed receipt needs a completed
        last attempt), so an earlier sent attempt with no recorded cost (a legacy retry after a 503) stays unresolved.
        Every receipt's Gateway request needs physical evidence."""
        reasons: list[str] = []
        seen: set[str] = set()
        for host_request_id in intents:
            requests: dict[str, list[tuple[str, int, int]]] = {}
            for gateway_request_id, number, stream, sequence in conn.execute(
                "SELECT payload->>'gateway_request_id', (payload->>'attempt')::int, stream_id, sequence FROM optimus_usage.capture_event "
                "WHERE writer = 'gateway' AND kind = %s AND payload->>'host_request_id' = %s ORDER BY 1, 2",
                (uc.GATEWAY_ATTEMPT_INTENT, host_request_id),
            ).fetchall():
                requests.setdefault(gateway_request_id, []).append((stream, number, sequence))
            if not requests:
                reasons.append("physical_evidence_missing")
            for gateway_request_id, attempts in requests.items():
                seen.add(gateway_request_id)
                streams = {stream for stream, _, _ in attempts}
                if [number for _, number, _ in attempts] != list(range(1, len(attempts) + 1)) or len(streams) != 1:
                    reasons.append("physical_attempt_missing")
                    continue
                (stream,) = streams
                outcomes: list[Mapping[str, Any]] = []
                last_sequence = attempts[-1][2]
                for _, number, _ in attempts:
                    outcome = conn.execute(
                        "SELECT payload, sequence FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s "
                        "AND payload->>'gateway_request_id' = %s AND (payload->>'attempt')::int = %s LIMIT 1",
                        (stream, uc.GATEWAY_ATTEMPT_OUTCOME, gateway_request_id, number),
                    ).fetchone()
                    if outcome is None:
                        reasons.append("physical_outcome_missing")
                        continue
                    outcomes.append(outcome[0])
                    last_sequence = max(last_sequence, outcome[1])
                    if outcome[0].get("intent_confirmed") is not True:  # absent (an older writer) is never confirmed
                        reasons.append("physical_intent_unconfirmed")
                    if outcome[0]["outcome"] == "uncertain":
                        reasons.append("physical_attempt_uncertain")
                if conn.execute(
                    "SELECT 1 FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s AND sequence > %s AND sequence < %s LIMIT 1",
                    (stream, GAP_KIND, attempts[0][2], last_sequence),
                ).fetchone():
                    reasons.append("physical_stream_gap")
                if len(outcomes) != len(attempts):
                    continue
                sent = [o for o in outcomes if o["outcome"] != "not_sent"]
                receipt = answered.get(gateway_request_id)
                if receipt is None or not (receipt[1] == host_request_id or receipt[1].startswith(host_request_id + ":")):
                    if sent:
                        reasons.append("physical_receipt_unmatched")  # no receipt, or another host request's receipt
                    continue
                if receipt[0] == "completed" and outcomes[-1]["outcome"] in {"failed", "not_sent"}:
                    reasons.append("physical_attempt_missing")
                if any(o["cost_usd"] is None for o in sent if o is not outcomes[-1]):
                    reasons.append("physical_cost_unresolved")
        if set(answered) - seen:
            reasons.append("receipt_without_physical")
        return reasons

    def _recertify_for(self, conn: psycopg.Connection[Any], host_request_ids: list[str]) -> None:
        """Re-certify closed epochs whose intents these Gateway records answer."""
        if not host_request_ids:
            return
        for (epoch_id,) in conn.execute(
            "SELECT DISTINCT payload->>'epoch_id' FROM optimus_usage.capture_event WHERE writer = 'host' AND kind = %s "
            "AND payload->>'host_request_id' = ANY(%s)",
            (uc.ATTEMPT_INTENT, host_request_ids),
        ).fetchall():
            self._certify(conn, epoch_id)

    def _event(self, conn: psycopg.Connection[Any], stream: str, sequence: int) -> dict[str, Any]:
        row = conn.execute(
            "SELECT payload FROM optimus_usage.capture_event WHERE stream_id = %s AND sequence = %s", (stream, sequence)
        ).fetchone()
        return dict(row[0]) if row else {}

    def _count(self, conn: psycopg.Connection[Any], stream: str, kind: str, epoch_id: str) -> int:
        row = conn.execute(
            "SELECT count(*) FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s AND payload->>'epoch_id' = %s",
            (stream, kind, epoch_id),
        ).fetchone()
        return int(row[0]) if row else 0

    def _values(
        self, conn: psycopg.Connection[Any], stream: str, kind: str, epoch_id: str, field: str, *, late: bool | None = None
    ) -> list[str]:
        if late is None:
            rows = conn.execute(
                "SELECT payload->>%s FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s AND payload->>'epoch_id' = %s",
                (field, stream, kind, epoch_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT payload->>%s FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s AND payload->>'epoch_id' = %s "
                "AND (payload->>'late')::boolean = %s",
                (field, stream, kind, epoch_id, late),
            ).fetchall()
        return [r[0] for r in rows]

    def _identities(
        self, conn: psycopg.Connection[Any], stream: str, epoch_id: str, close_seq: int, expected: int
    ) -> tuple[list[str], list[str], int]:
        """The last full set of identity parts before the close (a re-close after a refused close repeats them)."""
        rows = conn.execute(
            "SELECT payload FROM optimus_usage.capture_event WHERE stream_id = %s AND kind = %s AND payload->>'epoch_id' = %s "
            "AND sequence < %s ORDER BY sequence DESC LIMIT %s",
            (stream, uc.EPOCH_IDENTITIES, epoch_id, close_seq, expected),
        ).fetchall()
        settled: list[str] = []
        unknown: list[str] = []
        for (part,) in sorted(rows, key=lambda r: r[0]["part"]):
            settled += part["settled_attempt_ids"]
            unknown += part["unknown_attempt_ids"]
        return settled, unknown, len(rows)


ARCHIVE_MARGIN_S = 0.5  # Plan 12.16: archive SQL ends this long before the request deadline, leaving time to answer


def _budgeted(conn: psycopg.Connection[Any], deadline: float | None) -> Any:
    """Plan 12.16 archive calls (Codex CP2 resume #2, F3): the connection's statements through a guard that starts none once the
    request's budget, less ARCHIVE_MARGIN_S, has passed (``StoreError("timeout")``). With the cancel timer this bounds the whole
    sequence: a timer that fires between statements leaves the next one refused here, never started with an older timeout."""
    return conn if deadline is None else _Deadlined(conn, deadline - ARCHIVE_MARGIN_S)


class _Expired(Exception):
    """An archive purge reached its budget before its commit; raised inside the transaction so it rolls back."""


@contextlib.contextmanager
def _cancel_at(conn: psycopg.Connection[Any], deadline: float | None) -> Iterator[None]:
    """Plan 12.16 archive calls (Codex CP2 review, F3): cancel whatever statement is running when the request's budget, less
    ARCHIVE_MARGIN_S, ends. Per-statement timeouts alone let a sequence of statements run past the deadline."""
    if deadline is None:
        yield
        return
    timer = threading.Timer(max(0.0, _left(deadline) - ARCHIVE_MARGIN_S), lambda: _quietly(conn.cancel_safe))
    timer.daemon = True
    timer.start()
    try:
        yield
    finally:
        timer.cancel()


def _left(deadline: float) -> float:
    return deadline - time.monotonic()


def _left_ms(deadline: float) -> int:
    return max(1, int(_left(deadline) * 1000))


def _quietly(action: Callable[[], object]) -> None:
    with contextlib.suppress(Exception):  # a failed cancel leaves the statement to its own timeout
        action()


class _Deadlined:
    """A report connection whose statements never start after the report's deadline."""

    def __init__(self, conn: psycopg.Connection[Any], deadline: float) -> None:
        self._conn, self._deadline = conn, deadline

    def execute(self, query: Any, params: Any = None) -> Any:
        if _left(self._deadline) <= 0:
            raise StoreError("timeout")
        return self._conn.execute(query, params)


def _identities_digest(epoch_id: str, settled: list[str], unknown: list[str]) -> str:
    """The host's `capture_events.digest((epoch_id, settled, unknown))`, recomputed here without importing the host."""
    body = json.dumps(["capture-facts-v1", [epoch_id, settled, unknown]], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "hex:" + hashlib.sha256(body.encode("ascii")).hexdigest()


__all__ = ["GENESIS", "IngestResult", "ReportFacts", "StoreError", "UsageStore", "verify_migrations"]
