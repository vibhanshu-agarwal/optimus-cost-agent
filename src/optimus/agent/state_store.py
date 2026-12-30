from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_serializer
from redis.exceptions import ResponseError

from optimus.runtime.modes import ExecutionMode

if TYPE_CHECKING:
    from redis.typing import EncodableT, FieldT

    from optimus.redis.runtime import TeardownRecord


class SyncStateClient(Protocol):
    def hset(self, name: str, /, *, mapping: Mapping[FieldT, EncodableT]) -> int: ...
    def hgetall(self, name: str, /) -> Mapping[bytes | str, bytes | str]: ...
    def expire(self, name: str, seconds: int, /) -> bool: ...
    def ping(self) -> object: ...


class AsyncStateClient(Protocol):
    def hset(self, name: str, /, *, mapping: Mapping[FieldT, EncodableT]) -> Awaitable[int]: ...
    def hgetall(self, name: str, /) -> Awaitable[Mapping[bytes | str, bytes | str]]: ...
    def expire(self, name: str, seconds: int, /) -> Awaitable[bool]: ...
    def ping(self) -> Awaitable[object]: ...
    def scan_iter(self, *, match: str) -> AsyncIterator[bytes | str]: ...
    def delete(self, *keys: bytes | str) -> Awaitable[int]: ...


class OwnerSubmit(Protocol):
    def __call__[T](self, operation: Callable[[], Awaitable[T]], /) -> T: ...


class OwnedRuntime(Protocol):
    def close(self, *, timeout: float | None = None) -> TeardownRecord: ...


def _sync_hset(
    client: SyncStateClient,
    name: str,
    mapping: Mapping[FieldT, EncodableT],
    operation: Callable[[SyncStateClient, str, Mapping[FieldT, EncodableT]], int],
) -> None:
    try:
        operation(client, name, mapping)
    except TypeError:
        # Preserve the existing exceptional legacy retry; native SDK positional
        # argument two is a field, so this shape is deliberately not its contract.
        legacy = cast("Callable[[str, Mapping[FieldT, EncodableT]], int]", client.hset)
        legacy(name, mapping)


async def _async_hset(
    client: AsyncStateClient,
    name: str,
    mapping: Mapping[FieldT, EncodableT],
    operation: Callable[[AsyncStateClient, str, Mapping[FieldT, EncodableT]], Awaitable[int]],
) -> None:
    try:
        await operation(client, name, mapping)
    except TypeError:
        legacy = cast("Callable[[str, Mapping[FieldT, EncodableT]], Awaitable[int]]", client.hset)
        await legacy(name, mapping)


DEFAULT_PLAN_TTL_SECONDS = 3600


class PlanPersistenceOutcome(StrEnum):
    PERSISTED = "persisted"
    PERSISTENCE_FAILED = "persistence_failed"
    PERSISTENCE_PARTIAL = "persistence_partial"


@dataclass(frozen=True, slots=True)
class PlanPersistenceResult:
    outcome: PlanPersistenceOutcome
    completed_substeps: tuple[str, ...] = ()
    error_type: str | None = None

    @property
    def authorizing(self) -> bool:
        return self.outcome is PlanPersistenceOutcome.PERSISTED


class _ExpiryNotApplied(RuntimeError):
    """EXPIRE answered false: the key it was meant to bound no longer exists."""


class PlanRecordUnreadable(KeyError):
    """A stored plan that no longer decodes (#726). A ``KeyError``: every reader treats it as a plan that is not there."""

    error_type: str = "unrecognized"


class LatestPlanPointerUnreadable(ValueError):
    """The verifier cannot trust the latest-plan pointer for a completed run."""

    def __init__(self, error_type: str) -> None:
        super().__init__("PLAN_POINTER_UNREADABLE: The latest-plan pointer could not verify a stored plan for this run.")
        self.error_type = error_type


def store_error_class(exc: BaseException) -> str:
    """Project a bounded exception class without inspecting exception properties."""
    from optimus_security.failure_facts import bounded_failure

    return (bounded_failure({"class": type(exc).__name__}) or {}).get("class", "unrecognized")


def _unreadable(run_id: str, exc: Exception) -> PlanRecordUnreadable:
    """The decoder's own text can quote the stored value, so only its type is kept."""
    _log_store_failure(run_id, "decode", exc)
    error = PlanRecordUnreadable("stored plan could not be decoded")
    error.error_type = store_error_class(exc)
    return error


def _log_store_failure(run_id: str, operation: str, exc: Exception, **facts: str) -> None:
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    acp_debug_log(
        location="state_store.py:store_failure",
        message="stored plan operation failed",
        data={"operation": operation, "error_type": type(exc).__name__, **facts},
        hypothesis_id="P726-PLAN-STORE",
        run_id=run_id,
        level=DiagnosticLevel.WARNING,
    )


def _attempt_result(completed: tuple[str, ...], *, uncertain: bool) -> PlanPersistenceResult:
    """Failed only when nothing was sent; otherwise partial with the substeps known to have landed.

    A write that failed after it was sent may still have applied: a lost reply, or a client retry
    whose refusal hides a first send that landed.
    """
    if completed or uncertain:
        return PlanPersistenceResult(outcome=PlanPersistenceOutcome.PERSISTENCE_PARTIAL, completed_substeps=completed)
    return PlanPersistenceResult(outcome=PlanPersistenceOutcome.PERSISTENCE_FAILED)


# #711: a version 3 record was stored with quoted directive paths; an older one is replayed only where main's grammar
# reads its text the same way.
QUOTED_PATHS_RECORD_VERSION = 3
# Plan 12.17 Task 4: a record from version 4 on always says whether dependency evidence was bound and carries its receipt, or the explicit
# no-dependency value. Version 0 is what the reader gives a record that names dependency fields with a missing or malformed version
# or flag: it never falls back to a legacy default, and application refuses it. Version 5 binds a WRITE to its file's digest or absence
# (#258): a runtime before it would read that header as prose, so each side refuses the other's record and the person plans again.
DEPENDENCY_RECEIPT_RECORD_VERSION = 5
RESOLVED_DESTINATION_RECORD_VERSION = 6  # #906: a file mutation binds the resolved workspace-relative destination
NO_DEPENDENCY_RECEIPT = "none"
_DEPENDENCY_FIELDS = ("dependency_bound", "dependency_receipt")


class AgentPlanRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str = Field(min_length=1)
    session_id: str | None = None
    task: str = Field(min_length=1)
    execution_mode: ExecutionMode
    workspace_root: str = Field(min_length=1, pattern=r"^[^\x00]*$")  # no path holds a NUL; on POSIX, resolving one raises
    plan_hash: str = Field(min_length=1)
    plan_text: str = Field(min_length=1)
    gateway_request_id: str = Field(min_length=1)
    gateway_request_ids: tuple[str, ...] = ()
    planning_turns: int = Field(default=1, ge=1)
    model: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    cost_usd: Decimal = Field(ge=Decimal("0"))
    created_at_ms: int = Field(ge=0)
    expires_at_ms: int = Field(ge=0)
    # Plan 12.2 Task 9: the admitted context the plan was made on. Application requires the same
    # digest; None (engine absent, or a record stored before this field) matches only None.
    context_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Plan 12.2 Task 11: version 2 records keep whether the planning cost is complete; with
    # `gateway_request_ids` they are the plan's attempt references. A version 1 (legacy) record has
    # no completeness: None means unverified, never complete.
    record_version: int = Field(default=2, ge=0)
    cost_complete: bool | None = None
    dependency_bound: bool | None = None
    dependency_receipt: str | None = None
    resolved_destination: str | None = Field(default=None, min_length=1, pattern=r"^[^\x00]*$")

    @field_serializer("cost_usd")
    def serialize_cost_usd(self, value: Decimal) -> str:
        return str(value)


class AgentRunRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str = Field(min_length=1)
    session_id: str | None = None
    status: str = Field(min_length=1)
    created_at_ms: int = Field(ge=0)


class AgentStateStore(Protocol):
    def persist_plan(self, record: AgentPlanRecord) -> PlanPersistenceResult: ...

    def save_plan(self, record: AgentPlanRecord) -> None: ...

    def load_plan(self, *, run_id: str, plan_hash: str) -> AgentPlanRecord: ...

    def latest_plan_for_run(self, *, run_id: str) -> AgentPlanRecord | None: ...

    def ping(self) -> None: ...


class InMemoryAgentStateStore:
    def __init__(self, *, clock_ms: Callable[[], int] | None = None) -> None:
        self._clock_ms = clock_ms or _epoch_ms
        self._plans: dict[tuple[str, str], AgentPlanRecord] = {}
        self._lock = threading.Lock()

    def save_plan(self, record: AgentPlanRecord) -> None:
        self._save_unexpired(record)

    def persist_plan(self, record: AgentPlanRecord) -> PlanPersistenceResult:
        if not self._save_unexpired(record):
            return PlanPersistenceResult(outcome=PlanPersistenceOutcome.PERSISTENCE_FAILED)
        return PlanPersistenceResult(
            outcome=PlanPersistenceOutcome.PERSISTED,
            completed_substeps=("primary", "expiry", "pointer"),
        )

    def load_plan(self, *, run_id: str, plan_hash: str) -> AgentPlanRecord:
        with self._lock:
            expired = self._retire_expired(self._clock_ms())
            record = self._plans.get((run_id, plan_hash))
            retained = len(self._plans)
        self._report_retirement(expired, retained)
        if record is None:
            raise KeyError("stored plan not found")
        return record

    def latest_plan_for_run(self, *, run_id: str) -> AgentPlanRecord | None:
        with self._lock:
            expired = self._retire_expired(self._clock_ms())
            record = max(
                (record for (stored_run_id, _), record in self._plans.items() if stored_run_id == run_id),
                key=lambda record: record.created_at_ms,
                default=None,
            )
            retained = len(self._plans)
        self._report_retirement(expired, retained)
        return record

    def _save_unexpired(self, record: AgentPlanRecord) -> bool:
        with self._lock:
            now = self._clock_ms()
            expired = self._retire_expired(now)
            persisted = record.expires_at_ms > now
            if persisted:
                self._plans[(record.run_id, record.plan_hash)] = record
            retained = len(self._plans)
        self._report_retirement(expired, retained)
        return persisted

    def _retire_expired(self, now: int) -> int:
        # Callers hold the store lock across expiry and the associated read/write.
        expired = [key for key, record in self._plans.items() if record.expires_at_ms <= now]
        for key in expired:
            del self._plans[key]
        return len(expired)

    @staticmethod
    def _report_retirement(expired: int, retained: int) -> None:
        if not expired:
            return
        try:
            logger = logging.getLogger(__name__)
            logger.info(
                "in-memory plan records expired",
                extra={"expired_count": expired, "retained_count": retained},
            )
        except Exception:
            return

    def ping(self) -> None:
        return None


class RedisAgentStateStore:
    """
    Provides an interface for storing and retrieving agent plans using Redis.

    This class is used to manage the storage and retrieval of agent plan records within a
    Redis datastore. It supports both synchronous and asynchronous Redis clients and ensures
    records are stored with a specified time-to-live (TTL).

    :ivar client: The synchronous Redis client used for connecting to the datastore if
        specified.
    :type client: object | None
    :ivar async_store: The asynchronous Redis state store used if specified instead of the synchronous client.
    :type async_store: AsyncRedisAgentStateStore | None
    :ivar ttl_seconds: The time-to-live (TTL) in seconds for the stored plans.
    :type ttl_seconds: int
    """

    def __init__(
        self,
        *,
        client: SyncStateClient | None = None,
        async_store: "AsyncRedisAgentStateStore | None" = None,
        ttl_seconds: int = DEFAULT_PLAN_TTL_SECONDS,
        submit: OwnerSubmit | None = None,
        owned_runtime: OwnedRuntime | None = None,
    ) -> None:
        """
        ``submit`` is the owner submission seam an async-backed store runs on (Seam 2,
        checkpoint B). It takes a zero-argument operation factory and runs it on the ONE
        loop that owns the client -- ``RedisRuntime.run_sync`` in production. It is
        required whenever ``async_store`` is given: a store that fell back to the
        process-wide shared tool loop would drive the runtime's client from a second
        owner, which is the lifetime defect this seam removes. The synchronous
        ``client`` path needs no owner and is unchanged.

        ``owned_runtime`` is set only by :meth:`from_url`, whose convenience lifetime this
        store then carries and closes; a store handed a runtime's seam by that runtime
        owns nothing and cannot close it.
        """
        if async_store is not None and client is not None:
            raise ValueError("Specify either async_store or client, not both")
        if async_store is not None and submit is None:
            raise TypeError(
                "an async-backed RedisAgentStateStore requires the owner submission seam "
                "(submit=runtime.run_sync); it never falls back to the shared tool loop"
            )
        self._async_store = async_store
        self._client = client
        self._ttl_seconds = ttl_seconds
        self._submit = submit
        self._owned_runtime = owned_runtime

    @classmethod
    def from_url(cls, url: str, ttl_seconds: int = DEFAULT_PLAN_TTL_SECONDS) -> "RedisAgentStateStore":
        """Build a runtime AND keep custody of it.

        Before Seam 2 this discarded the runtime it built, leaving a live loop owner with
        no close handle. The returned store now retains that runtime as
        :attr:`owned_runtime`, submits through its owner, and closes it in :meth:`close`.
        """
        from optimus.redis.runtime import RedisRuntime

        runtime = RedisRuntime.from_url(url, ttl_seconds=ttl_seconds)
        async_store = AsyncRedisAgentStateStore(client=runtime.required_client, ttl_seconds=ttl_seconds)
        return cls(async_store=async_store, ttl_seconds=ttl_seconds, submit=runtime.run_sync, owned_runtime=runtime)

    @property
    def owned_runtime(self) -> OwnedRuntime | None:
        return self._owned_runtime

    def submit[T](self, operation: Callable[[], Awaitable[T]]) -> T:
        """Run an operation factory on the owner that drives this store's client.

        Tools that need raw client access (key scans, cleanup) use this instead of a
        loop of their own, so the client is never driven from a second owner.
        """
        if self._submit is None:
            raise RuntimeError("this store has no owner submission seam; it wraps a synchronous client")
        return self._submit(operation)

    def close(self, *, timeout: float | None = None) -> TeardownRecord:
        """Close the runtime this store owns. Only a :meth:`from_url` store owns one."""
        if self._owned_runtime is None:
            raise RuntimeError("this store owns no runtime; close the runtime that built it instead")
        return self._owned_runtime.close(timeout=timeout)

    @property
    def redis_client(self) -> SyncStateClient | AsyncStateClient:
        if self._async_store is not None:
            return self._async_store._client
        return self._required_sync_client

    @property
    def _required_sync_client(self) -> SyncStateClient:
        if self._client is None:
            raise RuntimeError("redis client is not configured")
        return self._client

    @property
    def async_redis_client(self) -> AsyncStateClient:
        if self._async_store is None:
            raise RuntimeError("this store has no owner submission seam; it wraps a synchronous client")
        return self._async_store._client

    def save_plan(self, record: AgentPlanRecord) -> None:
        async_store = self._async_store
        if async_store is not None:
            self.submit(lambda: async_store.save_plan(record))
            return
        key = _plan_key(run_id=record.run_id, plan_hash=record.plan_hash)
        mapping = _record_to_mapping(record)
        client = self._required_sync_client
        _sync_hset(client, key, mapping, lambda native, name, values: native.hset(name, mapping=values))
        client.expire(key, self._ttl_seconds)
        latest_key = _latest_plan_key(run_id=record.run_id)
        _sync_hset(client, latest_key, {"plan_hash": record.plan_hash}, lambda native, name, values: native.hset(name, mapping=values))
        client.expire(latest_key, self._ttl_seconds)

    def persist_plan(self, record: AgentPlanRecord) -> PlanPersistenceResult:
        completed: list[str] = []
        async_store = self._async_store
        if async_store is not None:
            lock = threading.Lock()
            attempt = {"abandoned": False, "started": False}

            async def steps() -> None:
                with lock:
                    if attempt["abandoned"]:  # the submitter already reported it; it must not write now
                        return
                    attempt["started"] = True
                await async_store.save_plan(record, progress=completed)

            try:
                self.submit(steps)
            except Exception as exc:
                with lock:
                    attempt["abandoned"] = True
                    done, started = tuple(completed), attempt["started"]
                result = _attempt_result(done, uncertain=started)
                _log_store_failure(record.run_id, "save", exc, outcome=result.outcome.value)
                return PlanPersistenceResult(
                    result.outcome,
                    result.completed_substeps,
                    store_error_class(exc),
                )
            return PlanPersistenceResult(outcome=PlanPersistenceOutcome.PERSISTED, completed_substeps=tuple(completed))
        key = _plan_key(run_id=record.run_id, plan_hash=record.plan_hash)
        mapping = _record_to_mapping(record)
        sent = False
        try:
            client = self._required_sync_client
            sent = True
            _sync_hset(client, key, mapping, lambda native, name, values: native.hset(name, mapping=values))
            completed.append("primary")
            if not client.expire(key, self._ttl_seconds):
                raise _ExpiryNotApplied(key)
            completed.append("expiry")
            latest_key = _latest_plan_key(run_id=record.run_id)
            _sync_hset(client, latest_key, {"plan_hash": record.plan_hash}, lambda native, name, values: native.hset(name, mapping=values))
            completed.append("pointer")
            if not client.expire(latest_key, self._ttl_seconds):
                raise _ExpiryNotApplied(latest_key)
        except Exception as exc:
            result = _attempt_result(tuple(completed), uncertain=sent)
            _log_store_failure(record.run_id, "save", exc, outcome=result.outcome.value)
            return PlanPersistenceResult(
                result.outcome,
                result.completed_substeps,
                store_error_class(exc),
            )
        return PlanPersistenceResult(
            outcome=PlanPersistenceOutcome.PERSISTED,
            completed_substeps=tuple(completed),
        )

    def load_plan(self, *, run_id: str, plan_hash: str) -> AgentPlanRecord:
        async_store = self._async_store
        if async_store is not None:
            return self.submit(lambda: async_store.load_plan(run_id=run_id, plan_hash=plan_hash))
        key = _plan_key(run_id=run_id, plan_hash=plan_hash)
        try:
            stored = _decode_mapping(self._required_sync_client.hgetall(key))
        except UnicodeDecodeError as exc:  # a decoding client fails inside the read
            raise _unreadable(run_id, exc) from None
        return _stored_record(stored, run_id=run_id)

    def latest_plan_for_run(self, *, run_id: str) -> AgentPlanRecord | None:
        async_store = self._async_store
        if async_store is not None:
            return self.submit(lambda: async_store.latest_plan_for_run(run_id=run_id))
        failure = None
        plan_hash = None
        try:
            plan_hash = _decode_latest_pointer(self._required_sync_client.hgetall(_latest_plan_key(run_id=run_id)), run_id=run_id)
        except (UnicodeDecodeError, ResponseError) as exc:
            _log_store_failure(run_id, "latest_pointer", exc)
            failure = LatestPlanPointerUnreadable(store_error_class(exc))
        if failure is not None:
            raise failure
        if plan_hash is None:
            return None
        try:
            return self.load_plan(run_id=run_id, plan_hash=plan_hash)
        except KeyError:
            return None

    def ping(self) -> None:
        async_store = self._async_store
        if async_store is not None:
            self.submit(lambda: async_store.ping())
            return
        with normalize_redis_ping_errors():
            self._required_sync_client.ping()


class AsyncRedisAgentStateStore:
    """
    AsyncRedisAgentStateStore is responsible for managing agent state storage using
    Redis. It handles saving, loading, and retrieving the latest agent plans, and
    providing a mechanism to check the connection with the Redis client.

    This class is designed to work asynchronously and relies on an external Redis
    client for operations. It provides TTL-based expiration for stored plans and
    ensures efficient data management in a Redis datastore.

    :ivar client: Redis client used for the storage and retrieval of data.
    :type client: object
    :ivar ttl_seconds: Time-to-Live (TTL) duration in seconds for stored plans.
    :type ttl_seconds: int
    """

    def __init__(self, *, client: AsyncStateClient, ttl_seconds: int = DEFAULT_PLAN_TTL_SECONDS) -> None:
        self._client = client
        self._ttl_seconds = ttl_seconds

    async def save_plan(self, record: AgentPlanRecord, *, progress: list[str] | None = None) -> None:
        """``progress`` receives each substep as it lands, the names ``persist_plan`` reports."""
        done = progress if progress is not None else []
        key = _plan_key(run_id=record.run_id, plan_hash=record.plan_hash)
        mapping = _record_to_mapping(record)
        await _async_hset(self._client, key, mapping, lambda native, name, values: native.hset(name, mapping=values))
        done.append("primary")
        if not await self._client.expire(key, self._ttl_seconds):
            raise _ExpiryNotApplied(key)
        done.append("expiry")
        latest_key = _latest_plan_key(run_id=record.run_id)
        await _async_hset(
            self._client, latest_key, {"plan_hash": record.plan_hash}, lambda native, name, values: native.hset(name, mapping=values)
        )
        done.append("pointer")
        if not await self._client.expire(latest_key, self._ttl_seconds):
            raise _ExpiryNotApplied(latest_key)

    async def load_plan(self, *, run_id: str, plan_hash: str) -> AgentPlanRecord:
        key = _plan_key(run_id=run_id, plan_hash=plan_hash)
        try:
            stored = _decode_mapping(await self._client.hgetall(key))
        except UnicodeDecodeError as exc:  # a decoding client fails inside the read
            raise _unreadable(run_id, exc) from None
        return _stored_record(stored, run_id=run_id)

    async def latest_plan_for_run(self, *, run_id: str) -> AgentPlanRecord | None:
        failure = None
        plan_hash = None
        try:
            plan_hash = _decode_latest_pointer(await self._client.hgetall(_latest_plan_key(run_id=run_id)), run_id=run_id)
        except (UnicodeDecodeError, ResponseError) as exc:
            _log_store_failure(run_id, "latest_pointer", exc)
            failure = LatestPlanPointerUnreadable(store_error_class(exc))
        if failure is not None:
            raise failure
        if plan_hash is None:
            return None
        try:
            return await self.load_plan(run_id=run_id, plan_hash=plan_hash)
        except KeyError:
            return None

    async def ping(self) -> None:
        with normalize_redis_ping_errors():
            await self._client.ping()


@contextmanager
def normalize_redis_ping_errors() -> Iterator[None]:
    """Turn a Redis client's connection or timeout failure into builtin ``ConnectionError``.

    The one health-check contract for the state stores and ``RedisRuntime``; any other
    failure propagates unchanged.
    """
    try:
        yield
    except ConnectionError:
        raise
    except OSError as exc:
        raise ConnectionError(str(exc)) from exc
    except Exception as exc:
        if type(exc).__module__.startswith("redis") and type(exc).__name__ in {
            "ConnectionError",
            "TimeoutError",
        }:
            raise ConnectionError(str(exc)) from exc
        raise


def validate_redis_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"redis", "rediss"}:
        raise ValueError("OPTIMUS_REDIS_URL must use redis:// or rediss://")
    if parsed.username or parsed.password:
        raise ValueError("OPTIMUS_REDIS_URL must not contain username or password")
    return url


def _epoch_ms() -> int:
    return int(time.time() * 1000)


def _plan_key(*, run_id: str, plan_hash: str) -> str:
    return f"agent:plan:{run_id}:{plan_hash}"


def _latest_plan_key(*, run_id: str) -> str:
    return f"agent:plan:{run_id}:latest"


def _record_to_mapping(record: AgentPlanRecord) -> dict[FieldT, EncodableT]:
    mapping: dict[FieldT, EncodableT] = {}
    for key, value in record.model_dump(mode="json").items():
        if value is None:
            continue
        if key == "gateway_request_ids":
            mapping[key] = json.dumps(value)
        else:
            mapping[key] = str(value)
    return mapping


def _decode_latest_pointer(raw: Mapping[bytes | str, bytes | str], *, run_id: str) -> str | None:
    if not raw:
        return None
    plan_hash = _decode_mapping(raw).get("plan_hash")
    if not plan_hash:
        del raw
        failure = LatestPlanPointerUnreadable("missing_plan_hash")
        _log_store_failure(run_id, "latest_pointer", failure)
        raise failure
    return plan_hash


def _decode_mapping(raw: Mapping[bytes | str, bytes | str]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for key, value in raw.items():
        key_text = key.decode("utf-8") if isinstance(key, bytes) else str(key)
        value_text = value.decode("utf-8") if isinstance(value, bytes) else str(value)
        decoded[key_text] = value_text
    return decoded


def _stored_record(stored: dict[str, str], *, run_id: str) -> AgentPlanRecord:
    if not stored:
        raise KeyError("stored plan not found")
    try:
        return _record_from_mapping(stored)
    except (KeyError, ValueError, TypeError, ArithmeticError, RecursionError) as exc:
        raise _unreadable(run_id, exc) from None


def _record_from_mapping(mapping: dict[str, str]) -> AgentPlanRecord:
    raw_gateway_request_ids = mapping.get("gateway_request_ids")
    gateway_request_ids = tuple(json.loads(raw_gateway_request_ids)) if raw_gateway_request_ids else ()
    return AgentPlanRecord(
        run_id=mapping["run_id"],
        session_id=mapping.get("session_id"),
        task=mapping["task"],
        execution_mode=ExecutionMode(mapping["execution_mode"]),
        workspace_root=mapping["workspace_root"],
        plan_hash=mapping["plan_hash"],
        plan_text=mapping["plan_text"],
        gateway_request_id=mapping["gateway_request_id"],
        gateway_request_ids=gateway_request_ids,
        planning_turns=int(mapping.get("planning_turns", "1")),
        model=mapping["model"],
        provider=mapping["provider"],
        cost_usd=Decimal(mapping["cost_usd"]),
        created_at_ms=int(mapping["created_at_ms"]),
        expires_at_ms=int(mapping["expires_at_ms"]),
        context_digest=mapping.get("context_digest"),
        record_version=_record_version(mapping),
        cost_complete=_optional_bool(mapping.get("cost_complete")),
        dependency_bound=_dependency_flag(mapping),
        dependency_receipt=mapping.get("dependency_receipt"),
        resolved_destination=mapping.get("resolved_destination"),
    )


def _record_version(mapping: dict[str, str]) -> int:
    """The stored version as written. A record that names dependency fields keeps that era: a missing or malformed version or flag
    reads as 0, never as the legacy default."""
    raw = mapping.get("record_version")
    if "resolved_destination" in mapping or any(name in mapping for name in _DEPENDENCY_FIELDS):
        flag = mapping.get("dependency_bound")
        if raw is None or not (raw.isascii() and raw.isdigit() and len(raw) <= 9) or str(int(raw)) != raw or flag not in {"True", "False"}:
            return 0
        return int(raw)
    return int(raw if raw is not None else "1")


def _dependency_flag(mapping: dict[str, str]) -> bool | None:
    value = mapping.get("dependency_bound")
    return None if value not in {"True", "False"} else value == "True"


def _optional_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    if value not in {"True", "False"}:
        raise ValueError(f"unreadable stored boolean {value!r}")
    return value == "True"
