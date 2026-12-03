"""The Gateway's memory store and handler (Plan 12.11; ADR-042), on its own dedicated Redis.

Unlike the context index (ADR-037), accepted memory cannot be rebuilt from the workspace, so the instance must persist every
acknowledged write: AOF on, `noeviction`, and `WAITAOF` answering on the serving connection. A store that cannot show all
three admits nothing. Its identity is the resource setup provisioned; an unmarked instance is adopted only while it holds no
keys, so a populated unidentified store is never initialized.

Admission is bounded, so memory traffic waits or is refused and never holds a model or capture request.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import hmac
import json
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import redis
from redis.backoff import NoBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import OutOfMemoryError, RedisError, ResponseError, TimeoutError, WatchError
from redis.retry import Retry

from optimus_gateway.memory_files import Inventory, InventoryUnavailable, Residue, docker_inventory, residue
from optimus_gateway.memory_journal import JournalError, PurgeJournal, journal_key
from optimus_security import memory_store_contract as msc
from optimus_security.memory_store_config import KEYRING_SERVICE, MemoryStoreConfig

_PREFIX: Final = "omem"
_RESOURCE_KEY: Final = f"{_PREFIX}:resource"
_WAITAOF_PROBE_MS: Final = 2500  # bounds a slow disk; under appendfsync always the wait is the write's own fsync
_WAITAOF_COMMIT_MS: Final = 2500
_WATCH_ATTEMPTS: Final = 3
_FOLD_PAGE: Final = 500
_LIST_ENVELOPE_BYTES: Final = 1024  # status, cursor and framing around the items
_SOCKET_MARGIN_MS: Final = 100  # WAITAOF answers before the socket's own budget runs out
_MIN_SOCKET_SECONDS: Final = 0.05
_CONNECT_SECONDS: Final = 2.0
_WSAENOTSOCK: Final = 10038
_FENCE_KEY: Final = f"{_PREFIX}:fence"
_PROBE_KEY: Final = f"{_PREFIX}:fsync-probe"
_MIB: Final = 1024 * 1024
_PAYLOAD_FIELDS: Final = ("title", "statement", "anchors", "lineage")
_PURGED_PAYLOAD: Final = {"title": "", "statement": "", "anchors": [], "lineage": []}
_TOMBSTONE_KEEPS: Final = ("item", "trust", "kind", "scope", "valid_from_ms", "valid_until_ms")
PURGE_COMPLETED: Final = "completed-within-declared-boundary"
# (kind, completion counter, flags that mean one is running or queued, last status, the command that starts one)
_PERSISTENCE: Final = (
    ("aof", "aof_rewrites", ("aof_rewrite_in_progress", "aof_rewrite_scheduled"), "aof_last_bgrewrite_status", ("BGREWRITEAOF",)),
    ("rdb", "rdb_saves", ("rdb_bgsave_in_progress",), "rdb_last_bgsave_status", ("BGSAVE", "SCHEDULE")),
)


_RUNBOOK = "docs/runbooks/memory-purge-pending-files.md"


def _held(why: Residue | None) -> dict[str, Any]:
    """What a purge held pending by the data directory tells the operator (Codex CP2 review 4): the reason, the entries that
    hold it (at most 16, non-printable characters shown as "?") and the runbook that says how to check and retire them."""
    if why is None:
        return {}
    shown = ["".join(c if c.isprintable() else "?" for c in entry)[:200] for entry in why.entries[:16]]
    return {"files": why.reason, "blocking": shown, "next": "inspect_data_files", "runbook": _RUNBOOK}


class MemoryStoreStartupError(RuntimeError):
    """The configured Redis is not the approved durable resource. `code` is stable and carries no secret."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MemoryStoreEndpoint:
    host: str
    port: int
    username: str
    password: str
    resource: str  # the nonsecret identity this instance was provisioned as

    def __repr__(self) -> str:
        return f"MemoryStoreEndpoint(host={self.host!r}, port={self.port}, username={self.username!r}, password='<redacted>')"


class Link:
    """One connection's bookkeeping. The connection registers itself when it is created, before any attempt to connect, so a
    budget always reaches it; every attempt to establish it, failed or not, is a new generation. redis-py's pool reconnects
    silently when it finds a closed socket at checkout; the generation is how the store sees that."""

    def __init__(self) -> None:
        self.connection: Any = None
        self.connects = 0
        self.deadline: float | None = None  # the holding request's absolute deadline, on time.monotonic()
        self.request_bound = False
        self.read_budget: float | None = None
        self.cut_socket: socket.socket | None = None
        self.expected: int | None = None  # the verified generation while the store holds this connection; None while verifying

    def established(self, connection: Any) -> None:
        self.connects += 1  # counted before the handshake: a half-finished attempt is still another connection
        connection.on_connect()  # the handshake redis-py runs when no hook is given; refused while held, as a new generation

    def cut(self) -> None:
        """The deadline's hard stop: shut the live socket, so whatever read is blocked (a handshake, a reply arriving in
        fragments, an ordinary command) returns at once, always as a local closed-socket error. The next use reconnects, which
        is a new generation."""
        self.deadline = time.monotonic()  # revoke the budget before releasing the blocked caller
        sock = getattr(self.connection, "_sock", None)  # shortcut: redis-py 8 keeps the live socket here; re-check on upgrade
        if sock is not None:
            self.cut_socket = sock
            descriptor = sock.detach()  # first: on Linux the shutdown wakes the read, which could see end-of-file before the close
            if descriptor != -1:  # -1: already closed
                raw = socket.socket(sock.family, sock.type, sock.proto, fileno=descriptor)
                try:
                    raw.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                raw.close()  # on Windows only closing ends a recv blocked in another thread; shutdown alone waits out its timeout


class DeadlinePassed(RedisConnectionError):
    """Raised instead of connecting or sending once the holding request's deadline has passed. A connection error, so redis-py's
    own cleanup (a pipeline's UNWATCH after a cut, say) treats it as a dead connection rather than reconnecting."""


def _request_wait_expired(error: BaseException | None) -> bool:
    return isinstance(error, DeadlinePassed) or getattr(error, "_optimus_read_budget_expired", False) is True


class Reconnected(RedisConnectionError):
    """Raised instead of sending a command on a connection established since the store last verified the resource, or one that
    would have to be established first. Nothing reaches an unverified Redis; the store verifies again before the next request."""


class _TrackedConnection(redis.Connection):
    """A redis-py connection that hands itself to its `Link` as soon as it exists, and refuses to connect or send after the
    holding request's deadline, so nothing, redis-py's own cleanup included, reconnects or talks past it."""

    def __init__(self, *args: Any, optimus_link: Link, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._optimus_link = optimus_link
        optimus_link.connection = self

    def _within_deadline(self) -> None:
        deadline = self._optimus_link.deadline
        if deadline is not None and time.monotonic() >= deadline:
            raise DeadlinePassed("the memory request's deadline has passed")

    def connect_check_health(self, *args: Any, **kwargs: Any) -> None:
        """Where redis-py really connects (a pool checkout, or a send on a closed connection): only inside the deadline, and with
        what is left of it as the TCP and handshake timeouts."""
        self._within_deadline()
        link = self._optimus_link
        deadline = link.deadline
        if deadline is not None:
            remaining = deadline - time.monotonic()
            self.socket_timeout = max(0.001, remaining)
            self.socket_connect_timeout = min(_CONNECT_SECONDS, self.socket_timeout)
            if self._sock is None:
                link.read_budget = remaining if link.request_bound and remaining >= 0.001 else None
        super().connect_check_health(*args, **kwargs)

    def _connect(self) -> socket.socket:
        self._within_deadline()
        sock = super()._connect()
        if self._optimus_link.read_budget is not None:
            self._optimus_link.read_budget = sock.gettimeout()
        return sock

    def send_packed_command(self, *args: Any, **kwargs: Any) -> None:
        self._within_deadline()
        link = self._optimus_link
        if link.expected is not None and (self._sock is None or link.connects != link.expected):
            raise Reconnected("this connection is not the one the store verified")
        super().send_packed_command(*args, **kwargs)

    def read_response(self, *args: Any, **kwargs: Any) -> Any:
        link = self._optimus_link
        sock = self._sock
        full_wait = link.read_budget is not None and sock is not None and "timeout" not in kwargs and sock.gettimeout() == link.read_budget
        try:
            return super().read_response(*args, **kwargs)
        except (RedisConnectionError, TimeoutError) as error:
            cause = error.__cause__ or error.__context__
            # A coincident peer reset is not proof that this watchdog ended the read.
            cut = (
                link.request_bound
                and sock is not None
                and sock is link.cut_socket
                and isinstance(cause, OSError)
                and (cause.errno in (errno.EBADF, errno.ENOTSOCK) or getattr(cause, "winerror", None) == _WSAENOTSOCK)
            )
            if cut or (full_wait and isinstance(error, TimeoutError)):
                # Preserve redis-py's exception type and cleanup, including for other callers.
                error.__dict__["_optimus_read_budget_expired"] = True
            raise


def connect(endpoint: MemoryStoreEndpoint) -> redis.Redis:
    """One connection with retries off, so a dropped socket is an error, never a retried command that `WAITAOF` would then answer
    for; a reconnect at checkout is counted by its `Link` (on the client as `optimus_link`). The store keeps two, one for writes
    and one for reads, each used under its own lock."""
    link = Link()
    host = "127.0.0.1" if endpoint.host == "localhost" else endpoint.host  # one literal address: no resolver, no address fallback
    pool = redis.BlockingConnectionPool(
        max_connections=1,
        timeout=0,
        retry=Retry(NoBackoff(), 0),
        connection_class=_TrackedConnection,
        optimus_link=link,
        host=host,
        port=endpoint.port,
        username=endpoint.username,
        password=endpoint.password,
        socket_timeout=msc.DEADLINE_SECONDS,
        socket_connect_timeout=_CONNECT_SECONDS,
        protocol=2,
        redis_connect_func=link.established,
    )
    client = redis.Redis(connection_pool=pool)
    client.optimus_link = link  # type: ignore[attr-defined]
    return client


def set_budget(client: Any, seconds: float) -> None:
    """Bound every wait on this client's one connection to `seconds`: connecting and authenticating, each socket read, and the
    timeout redis-py's parser restores after its checkout probe. It touches the recorded connection object, never the pool, so it
    is safe while a watching pipeline holds the connection."""
    link = getattr(client, "optimus_link", None)
    if not isinstance(link, Link):  # an in-memory stand-in
        return
    full_wait = link.request_bound and seconds >= _MIN_SOCKET_SECONDS
    link.read_budget = None
    seconds = max(_MIN_SOCKET_SECONDS, seconds)
    client.connection_pool.connection_kwargs.update(socket_timeout=seconds, socket_connect_timeout=min(_CONNECT_SECONDS, seconds))
    connection = link.connection
    if connection is None:  # not connected yet: the pool's settings above apply to the first connection
        return
    connection.socket_timeout = seconds
    connection.socket_connect_timeout = min(_CONNECT_SECONDS, seconds)
    # shortcut: redis-py 8 keeps the live socket and the parser's cached timeout in private fields; re-check them on upgrade
    sock = getattr(connection, "_sock", None)
    if sock is not None:
        try:
            sock.settimeout(seconds)
            if full_wait:
                # CPython rounds the installed timeout, so compare the exact readback value.
                link.read_budget = sock.gettimeout()
        except OSError:
            pass  # cut at a deadline: the next use reconnects, a new generation that must be verified
    buffer = getattr(getattr(connection, "_parser", None), "_buffer", None)
    if buffer is not None:
        buffer.socket_timeout = seconds


@contextlib.contextmanager
def _pipeline(client: Any) -> Iterator[Any]:
    """A transaction pipeline whose cleanup finishes here, inside the holding request's guards. redis-py's own reset sends
    UNWATCH and catches only connection errors: a timeout while it waits for the reply would leave the WATCH state and the
    checked-out connection for a later finalizer, which would run after the guards are gone. Any cleanup failure disconnects,
    returns the connection to the pool and clears the pipeline, so finalization has nothing left to send."""
    pipe = client.pipeline()
    try:
        yield pipe
    finally:
        try:
            pipe.reset()
        except Exception:  # noqa: BLE001 - whatever stopped the UNWATCH, the connection is no longer trustworthy
            connection = getattr(pipe, "connection", None)
            if connection is not None:
                try:
                    connection.disconnect()
                finally:
                    pipe.connection_pool.release(connection)
            pipe.connection = None
            pipe.watching = False
            pipe.command_stack = []


def _connects(client: Any) -> int:
    link = getattr(client, "optimus_link", None)
    return int(link.connects) if isinstance(link, Link) else 0


def _text(value: Any) -> str:
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value)


def waitaof_local(client: redis.Redis, *, timeout_ms: int) -> int:
    """How many local fsyncs `WAITAOF 1 0` confirms on one connection: 1 once preceding writes are on disk, 0 otherwise."""
    try:
        reply = client.execute_command("WAITAOF", 1, 0, timeout_ms)
    except ResponseError as exc:
        raise MemoryStoreStartupError("MEMORY_STORE_FSYNC_UNCONFIRMED") from exc
    return _local_count(reply)


def _local_count(reply: Any) -> int:
    if not isinstance(reply, list) or len(reply) != 2 or not all(isinstance(count, int) for count in reply):
        raise MemoryStoreStartupError("MEMORY_STORE_WAITAOF_UNEXPECTED")
    return int(reply[0])


def verify_resource(
    client: redis.Redis, resource: str, *, probe_ms: int = _WAITAOF_PROBE_MS, step: Callable[[], None] = lambda: None
) -> None:
    """Before serving: authentication works, persistence and eviction are as provisioned, `WAITAOF` confirms a local fsync, and
    this is the instance setup provisioned rather than whatever now holds the port. `step` runs before each command, so a caller
    can stop on its deadline and shrink the socket's budget between commands."""
    try:
        step()
        persistence = client.info("persistence")
        step()
        memory = client.info("memory")
        step()
        stored = client.get(_RESOURCE_KEY)
    except (RedisError, OSError) as exc:
        raise MemoryStoreStartupError("MEMORY_STORE_UNREACHABLE") from exc
    if not persistence.get("aof_enabled") or memory.get("maxmemory_policy") != "noeviction":
        raise MemoryStoreStartupError("MEMORY_STORE_CONFIGURATION_UNEXPECTED")
    try:
        if stored is None:
            step()
            if client.dbsize() != 0:  # never adopt data nobody can vouch for
                raise MemoryStoreStartupError("MEMORY_STORE_UNIDENTIFIED_DATA")
            step()
            client.set(_RESOURCE_KEY, resource, nx=True)
            step()
            stored = client.get(_RESOURCE_KEY)  # a concurrent Gateway may have marked it first; either way it must be ours
        if stored is None or _text(stored) != resource:
            raise MemoryStoreStartupError("MEMORY_STORE_RESOURCE_MISMATCH")
        step()
        if fsync_probe(client, timeout_ms=probe_ms) < 1:
            raise MemoryStoreStartupError("MEMORY_STORE_FSYNC_UNCONFIRMED")
    except MemoryStoreStartupError:
        raise
    except (RedisError, OSError) as exc:
        raise MemoryStoreStartupError("MEMORY_STORE_UNREACHABLE") from exc


def fsync_probe(client: redis.Redis, *, timeout_ms: int) -> int:
    """Write the probe key and wait for its fsync on one connection: a WAITAOF after no write answers at once and proves nothing."""
    pipe = client.pipeline(transaction=False)
    pipe.incr(_PROBE_KEY)
    pipe.execute_command("WAITAOF", 1, 0, timeout_ms)
    try:
        replies = pipe.execute()
    except ResponseError as exc:
        raise MemoryStoreStartupError("MEMORY_STORE_FSYNC_UNCONFIRMED") from exc
    return _local_count(replies[1])


def _split(event: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """An event's stream entry and its payload. The stream keeps only ids, state and validity: Redis XDEL leaves a stream entry's
    bytes in the snapshot, so anything a purge must destroy lives in the project's payload hash, where HDEL really removes it."""
    return ({name: value for name, value in event.items() if name not in _PAYLOAD_FIELDS}, {name: event[name] for name in _PAYLOAD_FIELDS})


class _Fold:
    """What one project's stream says up to `head`: each item's latest event, the idempotency keys and event ids already used,
    every event id of each item (a purge removes all their payloads) and the checkpoints in stream order. Rebuilt from the
    stream and the payload hash, so it is a cache, never a source of truth. A purged item keeps only its tombstone."""

    def __init__(self) -> None:
        self.head = "0-0"
        self.items: dict[str, dict[str, Any]] = {}
        self.keys: dict[str, tuple[str | None, dict[str, Any]]] = {}
        self.event_ids: set[str] = set()
        self.history: dict[str, list[str]] = {}
        self.versions: dict[str, list[dict[str, Any]]] = {}  # each item's stream entries, oldest first, payload-free (Q4)
        self.checkpoints: list[dict[str, Any]] = []
        self.off: dict[str, int] = {}  # live off records and the bytes each holds: the cap counts these

    def apply(self, stream_id: str, record: dict[str, Any], payload: dict[str, Any] | None = None) -> None:
        digest = record.get("digest")
        if record["type"] == "event":
            event = record["event"]
            item = event["item"]
            if event["action"] == "tombstone":
                self.items[item] = {**event, **_PURGED_PAYLOAD, "stream_id": stream_id}
                for key, (_digest_value, result) in list(self.keys.items()):
                    if result.get("item") == item:
                        self.keys[key] = (None, result)  # nothing derived from the purged text stays, not even its digest
            else:
                digest = payload.pop("digest", None) if payload is not None else None
                self.items[item] = {**event, **(payload or {}), "stream_id": stream_id}  # no payload: refused when served
                self.history.setdefault(item, []).append(event["event_id"])
            self.event_ids.add(event["event_id"])
            self.versions.setdefault(item, []).append({**event, "stream_id": stream_id})
            if event["trust"] == "off" and event["status"] == "active":
                self.off[item] = len(_json(self.items[item]))
            else:
                self.off.pop(item, None)
        else:
            # Plan 12.16: whether the checkpoint carried an episode for the archive (a flag; the summary never enters Redis)
            self.checkpoints.append(
                {**record["checkpoint"], "stream_id": stream_id, **({"archived": True} if record.get("archived") else {})}
            )
        self.keys[record["key"]] = (digest, _result(stream_id, record))
        self.head = stream_id

    def advance(self, reader: Any, stream: str, payloads: str, target: str, on_time: Callable[[], None] = lambda: None) -> None:
        while _order(self.head) < _order(target):
            on_time()
            entries = reader.xrange(stream, min=f"({self.head}", max=target, count=_FOLD_PAGE)
            if not entries:
                raise RedisError("stream shorter than its head")  # never serve a fold that skipped events
            records = [(_text(raw_id), json.loads(fields[b"e"])) for raw_id, fields in entries]
            wanted = [
                record["event"]["event_id"]
                for _, record in records
                if record["type"] == "event" and record["event"]["action"] != "tombstone"
            ]
            on_time()
            found = dict(zip(wanted, reader.hmget(payloads, wanted), strict=True)) if wanted else {}
            for stream_id, record in records:
                raw = found.get(record["event"]["event_id"]) if record["type"] == "event" else None
                self.apply(stream_id, record, json.loads(raw) if raw is not None else None)


_PINNED_SECONDS: Final = 300.0  # how long a generation's pages stay servable at its head
_PINNED_MAX: Final = 8  # generations kept at once, across projects


@dataclass(frozen=True)
class _Pinned:
    """One recovery generation fixed at a head: its shaped entries in id order, deletion frontier, journal count and seal."""

    head: str
    entries: list[dict[str, Any]]
    frontier: dict[str, Any]
    journal: int
    seal: str
    made: float


def _archived(fold: _Fold) -> tuple[dict[str, Any], dict[str, Any]]:
    """The oldest live off record's next version, archived: still off, now `superseded`, so it is unserved and no longer counts
    against the cap, with its scanned title and source locator kept and marked `archived:overflow`. Nothing is deleted; the user
    can still list, forget or re-remember it. Returned as (stream record, payload)."""
    oldest = next(iter(fold.off))
    current = fold.items[oldest]
    lineage = [*current["lineage"], "archived:overflow"][-msc.MAX_REFERENCES :]
    event = {
        "event_id": f"archive-{oldest}-{current['version'] + 1}",
        "item": oldest,
        "version": current["version"] + 1,
        "action": "off",
        "trust": "off",
        "status": "superseded",
        "kind": current["kind"],
        "scope": current["scope"],
        "title": current["title"],
        "statement": "",
        "anchors": list(current["anchors"]),
        "lineage": lineage,
        "valid_from_ms": current["valid_from_ms"],
        "valid_until_ms": current["valid_until_ms"],
    }
    entry, payload = _split(event)
    payload["digest"] = _digest([current["version"], event])
    key = hashlib.sha256(f"omem/archive/v1\0{oldest}\0{current['version']}".encode()).hexdigest()
    return {"type": "event", "key": key, "event": entry}, payload


def recovery_key(password: str) -> bytes:
    """The recovery generations' HMAC key: domain-separated from the journal's, derived from the Gateway's generated ACL password,
    so no new secret exists and a host without the store's credential cannot forge or alter a generation."""
    return hashlib.sha256(b"optimus-memory-recovery-v1\0" + password.encode("utf-8")).digest()


def _exported(record: dict[str, Any]) -> dict[str, Any]:
    """One item as a recovery generation keeps it (D8): an active vouched-for item whole; any other only its payload-free
    lifecycle, with no title, statement, anchors or lineage (an off record's scanned title included)."""
    keep = record["status"] == "active" and record["trust"] != "off"
    entry = {
        name: record[name]
        for name in (
            "event_id",
            "item",
            "version",
            "action",
            "trust",
            "status",
            "kind",
            "scope",
            "valid_from_ms",
            "valid_until_ms",
            "stream_id",
        )
    }
    if keep:
        return {
            **entry,
            "title": record["title"],
            "statement": record["statement"],
            "anchors": list(record["anchors"]),
            "lineage": list(record["lineage"]),
        }
    pointer = list(record["lineage"]) if record["action"] == "supersede_duplicate" else []  # Plan 12.16: only the keeper reference
    return {**entry, "title": "", "statement": "", "anchors": [], "lineage": pointer}


def _frontier(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """How far deletion had gone in a generation: how many items it holds withdrawn or purged, and the newest such entry."""
    gone = [entry for entry in entries if entry["status"] in ("withdrawn", "purged")]
    return {"deletions": len(gone), "last": max((entry["stream_id"] for entry in gone), key=_order, default="")}


def _order(stream_id: str) -> tuple[int, int]:
    ms, _, seq = stream_id.partition("-")
    return int(ms), int(seq)


def _result(stream_id: str, record: dict[str, Any]) -> dict[str, Any]:
    if record["type"] == "event":
        return {
            "item": record["event"]["item"],
            "version": record["event"]["version"],
            "event_id": record["event"]["event_id"],
            "stream_id": stream_id,
        }
    return {"session": record["checkpoint"]["session"], "sequence": record["checkpoint"]["sequence"], "stream_id": stream_id}


_RESOLVED: Final = re.compile(r"[A-Za-z0-9._@/-]+(?::[A-Za-z0-9._@/-]+)*:tool:[0-9]{1,6}|(?:branch|file|check):[A-Za-z0-9._:@/-]+")
_RETAINED: Final = 16  # Plan 12.16: distinct successful runs kept per item version (memory_learning.MAX_RETAINED)


def _outcome_state(raw: bytes | None, current: dict[str, Any]) -> dict[str, Any]:
    """The stored outcome evidence for the exact version and event of current, or a neutral state for anything else."""
    neutral: dict[str, Any] = {
        "version": current["version"],
        "event": current["event_id"],
        "stream": current["stream_id"],
        "latest": None,
        "passed": [],
    }
    if raw is None:
        return neutral
    try:
        state = json.loads(raw)
    except ValueError:
        return neutral
    if (
        not isinstance(state, dict)
        or state.get("version") != current["version"]
        or state.get("event") != current["event_id"]
        or (state.get("stream") != current["stream_id"])
    ):
        return neutral
    return state


def _check_duplicate(fold: Any, loser: dict[str, Any] | None, event: dict[str, Any], lineage: list[str]) -> None:
    """Plan 12.16, under the append's fence: both items are active agent lessons at the named versions, the keeper has the lower
    id, they are equivalent, and no live user item is in the project. Anything else is refused."""
    keeper_id, _, version = lineage[0].removeprefix("duplicate-of:").partition("@")
    keeper = fold.items.get(keeper_id)
    if any(u["trust"] == "user-authored" and u["status"] in ("active", "reverify", "conflicted") for u in fold.items.values()):
        raise msc.MemoryRequestError("DUPLICATE_REFUSED", 409)
    for state in (loser, keeper):
        if state is None or state["trust"] != "agent-derived" or state["status"] != "active":
            raise msc.MemoryRequestError("DUPLICATE_REFUSED", 409)
    assert loser is not None and keeper is not None
    fields = ("statement", "kind", "scope", "valid_from_ms", "valid_until_ms", "anchors", "lineage")
    if any(name not in state for state in (keeper, loser) for name in fields):
        raise msc.MemoryRequestError("DUPLICATE_REFUSED", 409)  # a payload not read back: uncertain, so refused

    def conditions(state: dict[str, Any]) -> list[str]:
        return sorted(ref for ref in state["lineage"] if ref.startswith(("branch:", "file:", "check:")))

    if any(sum(ref.startswith("branch:") for ref in state["lineage"]) > 1 for state in (keeper, loser)):
        raise msc.MemoryRequestError("DUPLICATE_REFUSED", 409)  # ambiguous: serving reads only the first branch condition

    if (
        keeper["version"] != int(version)
        or keeper_id >= event["item"]
        or loser["kind"] != event["kind"]
        or loser["scope"] != event["scope"]
        or not all(_RESOLVED.fullmatch(ref) for s in (keeper, loser) for ref in s["lineage"])
        or any(keeper[f] != loser[f] for f in fields[:5])
        or list(keeper["anchors"]) != list(loser["anchors"])
        or conditions(keeper) != conditions(loser)
    ):
        raise msc.MemoryRequestError("DUPLICATE_REFUSED", 409)


def _merge_outcome(state: dict[str, Any], body: dict[str, Any]) -> dict[str, Any] | None:
    """The state with one more run, unchanged for an exact replay, or None when the run is already recorded with other facts
    (Codex CP1 finding 2). `latest` is the item's own check's verdict; `passed` holds only runs that earned strength credit."""
    run, at, latest, passed = body["run_id"], body["settled_at_ms"], state["latest"], state["passed"]
    retained = [entry for entry in passed if entry[1] == run]
    if retained and (retained[0][0] != at or not body["credit"]):
        return None  # a credited run replayed with another time or without credit
    if latest is not None and latest[1] == run and (list(latest) != [at, run, body["verdict"]] or (body["credit"] and not retained)):
        return None  # the newest run replayed with another time, verdict or credit (a credited newest run is always retained)
    entry = [at, run]
    if latest is None or entry > latest[:2]:
        latest = [*entry, body["verdict"]]
    if body["credit"] and not retained:
        passed = sorted([*passed, entry], reverse=True)[:_RETAINED]
    return {**state, "latest": latest, "passed": passed}


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


ARCHIVE_PAGES: Final = 2  # Plan 12.16: archive SQL requests at once (browse pages hold theirs until sent); never a Redis worker
_ARCHIVE_ONLY: Final = frozenset({"episode_purge"})  # operations that touch only the archive's SQL, never Redis
_HELD: Final = frozenset({"episodes", "episode"})  # replies whose SQL row locks last through the send (Codex CP3 review, new 2)


def _op_of(raw: bytes) -> Any:
    """The request's operation name before validation, to route an `episodes` page to its held path; None if unreadable."""
    try:
        body = json.loads(raw)
    except ValueError, RecursionError:  # a deeply nested body is refused by parse_request, never dropped here
        return None
    op = body.get("op") if isinstance(body, dict) else None
    return op if isinstance(op, str) else None  # an array or object here is left to parse_request, which refuses it


def _archive_code(failure: BaseException) -> str:
    """An archive SQL failure as a stable refusal: a lost race or bounded wait is busy, anything else unavailable."""
    return "ARCHIVE_BUSY" if getattr(failure, "code", None) in ("busy", "timeout") else "ARCHIVE_UNAVAILABLE"


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


class MemoryStore:
    """One Gateway's view of the dedicated instance. Every method raises `msc.MemoryRequestError` for a refusal.

    Writes go through one connection, held under a lock with retries off, so `WAITAOF` answers for the very connection that
    appended; `CLIENT ID` before and after proves no reconnect came between. Reads use a second connection under their own lock
    and see only the confirmed watermark. A lost or replaced connection makes the store suspect: every operation is refused until
    `verify` shows the resource is still the provisioned one."""

    def __init__(
        self,
        client: redis.Redis,
        writer: redis.Redis,
        *,
        admission_ceiling_mb: int,
        cursor_key: bytes,
        journal: PurgeJournal | None = None,
        inventory: Callable[[float], Inventory] | None = None,
        recovery_key: bytes | None = None,
        strength_ranking: bool = False,
        archive: Any = None,
    ) -> None:
        self._archive = archive  # Plan 12.16: the episode archive lane (`EpisodeArchive`); None without a usage ledger
        self._purge_journal = journal
        self._strength_ranking = strength_ranking  # Plan 12.16: from this Gateway's own approved store configuration
        self._recovery_key = recovery_key  # HMAC key for recovery generations, derived from the ACL password; None refuses them
        self._inventory = inventory  # lists the data directory; without one no purge's disk step is ever shown complete
        self._redis = client
        self._writer = writer
        self._write_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._ceiling_bytes = admission_ceiling_mb * _MIB
        self._admission_ceiling_mb = admission_ceiling_mb
        self._cursor_key = cursor_key
        self._fsync_failed = False
        self._suspect = False
        self._verified_connects = (_connects(writer), _connects(client))
        self._local = threading.local()
        self._writer_folds: dict[str, _Fold] = {}
        self._serving_epochs: dict[str, str] = {}  # Plan 12.16: the restore identity each serving fold was built from
        self._writer_epochs: dict[str, str] = {}  # and each writer fold
        self._serving_folds: dict[str, _Fold] = {}
        self._generations: dict[tuple[str, str, str], _Pinned] = {}  # (project, head, bind) -> one generation, briefly
        self._generations_lock = threading.Lock()

    def dispatch(self, body: dict[str, Any], *, deadline: float | None = None, split: bool = False) -> dict[str, Any]:
        """Run one operation inside the request's deadline: no lock wait, fold page or append starts once it has passed. With
        `split`, an `episode_status` read returns its Redis sample (`_compare`) for the caller to compare in SQL after releasing
        its Redis worker (`episode_compare`); otherwise the comparison runs here."""
        if body["op"] in msc.UNAVAILABLE:
            raise msc.MemoryRequestError("MEMORY_OPERATION_UNAVAILABLE", 501)
        self._local.deadline = deadline
        try:
            handler = getattr(self, f"_op_{body['op']}")
            result: dict[str, Any] = handler(body)
            if "_compare" in result and not split:
                result = self.episode_compare(result["_compare"], deadline=deadline)
            return result
        finally:
            self._local.deadline = None

    def _remaining(self) -> float:
        deadline = getattr(self._local, "deadline", None)
        return msc.DEADLINE_SECONDS if deadline is None else deadline - time.monotonic()

    def _on_time(self) -> None:
        """Between blocking steps: stop once the deadline has passed, stop if either connection was re-established since the
        resource was verified, and give the held connection only what is left of the budget."""
        if self._remaining() <= 0:
            raise msc.MemoryRequestError("MEMORY_TIMEOUT", 503)
        self._check_links()
        self._rebudget()

    def _check_links(self) -> None:
        if getattr(self._local, "verifying", False):
            return
        if (_connects(self._writer), _connects(self._redis)) != self._verified_connects:
            self.connection_lost()
            raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)

    def _rebudget(self) -> None:
        """Shrink the held connections' budgets to what is left of the request's."""
        for client in getattr(self._local, "held", ()):
            set_budget(client, self._remaining())

    @contextlib.contextmanager
    def _holding(self, client: Any) -> Iterator[None]:
        """Use one connection inside the request's budget: its timeouts shrink as the budget does, and a watchdog cuts its
        socket at the absolute deadline, so no sequence of reads, however fragmented, outlasts the request."""
        held = getattr(self._local, "held", ())
        self._local.held = (*held, client)
        link = getattr(client, "optimus_link", None)
        watchdog = None
        if isinstance(link, Link):
            request_deadline = getattr(self._local, "deadline", None)
            link.request_bound = request_deadline is not None
            link.deadline = time.monotonic() + msc.DEADLINE_SECONDS if request_deadline is None else request_deadline
            verifying = getattr(self._local, "verifying", False)
            link.expected = None if verifying else self._verified_connects[0 if client is self._writer else 1]
        set_budget(client, self._remaining())
        if isinstance(link, Link):
            watchdog = _DeadlineWatchdog(link)
            watchdog.daemon = True
            watchdog.start()
        try:
            yield
        finally:
            if watchdog is not None and isinstance(link, Link):
                watchdog.cancel()
                watchdog.join()  # a cut already under way finishes on this request's connection, before the lock is released
                link.deadline = None
                link.request_bound = False
                link.cut_socket = None
                link.expected = None
            self._local.held = held
            set_budget(client, msc.DEADLINE_SECONDS)

    @property
    def suspect(self) -> bool:
        """A connection was lost or replaced: nothing runs until `verify` succeeds."""
        return self._suspect

    def verify(self, resource: str, *, deadline: float | None = None) -> None:
        """Prove the resource on both connections, inside the request's budget, and clear suspicion only when it holds.

        Both connections are established first and their generations fixed; the proof is refused if either changes while it is
        collected, so persistence, eviction, the resource marker and the fsync probe all come from the same two connections.
        Those generations are the ones every later operation must still see."""
        self._local.deadline = deadline
        self._local.verifying = True
        try:
            self._prove(resource)
        except (RedisError, OSError, MemoryStoreStartupError) as exc:  # a cut at the deadline included, however it was wrapped
            expired = deadline is not None and (_request_wait_expired(exc) or _request_wait_expired(exc.__cause__))
            if expired or self._remaining() <= 0:
                raise msc.MemoryRequestError("MEMORY_TIMEOUT", 503) from None
            if isinstance(exc, Reconnected) or isinstance(exc.__cause__, Reconnected):  # refused at the send, before writing
                raise MemoryStoreStartupError("MEMORY_STORE_RECONNECTED") from exc
            if isinstance(exc, MemoryStoreStartupError):
                raise
            raise MemoryStoreStartupError("MEMORY_STORE_UNREACHABLE") from exc
        finally:
            self._local.deadline = None
            self._local.verifying = False

    def _prove(self, resource: str) -> None:
        with self._writing(verifying=True), self._reading(verifying=True):
            self._writer.ping()
            self._redis.ping()
            generations = (_connects(self._writer), _connects(self._redis))
            for client, generation in ((self._writer, generations[0]), (self._redis, generations[1])):
                link = getattr(client, "optimus_link", None)
                if isinstance(link, Link):
                    link.expected = generation  # nothing in the proof, the marker write included, reaches a reconnected server

            def step() -> None:
                self._on_time()
                if (_connects(self._writer), _connects(self._redis)) != generations:
                    raise MemoryStoreStartupError("MEMORY_STORE_RECONNECTED")

            probe_ms = min(_WAITAOF_PROBE_MS, int(self._remaining() * 1000) - _SOCKET_MARGIN_MS)
            if probe_ms <= 0:
                raise msc.MemoryRequestError("MEMORY_TIMEOUT", 503)
            verify_resource(self._writer, resource, probe_ms=probe_ms, step=step)
            step()
            if _text(self._redis.get(_RESOURCE_KEY) or b"") != resource:  # the reader reaches the same instance
                raise MemoryStoreStartupError("MEMORY_STORE_RESOURCE_MISMATCH")
            step()
            self.forget()
            self._verified_connects = generations
            self._suspect = False

    def connection_lost(self) -> None:
        """Drop every cache and refuse everything until the resource is verified again."""
        self.forget()
        self._suspect = True

    _connection_lost = connection_lost

    def _after_watch_error(self, connection: int) -> None:
        """A WatchError is either another writer, which is retried, or redis-py reporting a lost connection. A new connection id
        means the latter: nothing cached is trusted and nothing more runs until the resource is verified again. Whether a
        transaction already sent took effect is uncertain; a retry under the same key reconciles it."""
        if self._remaining() <= 0:  # past the deadline nothing reconnects, not even to ask which connection this is
            self._connection_lost()
            raise msc.MemoryRequestError("MEMORY_TIMEOUT", 503)
        try:
            same_connection = int(self._writer.client_id()) == connection
        except (RedisConnectionError, TimeoutError, OSError) as exc:
            self._connection_lost()
            expired = isinstance(exc, DeadlinePassed) or self._remaining() <= 0
            raise msc.MemoryRequestError("MEMORY_TIMEOUT" if expired else "MEMORY_UNAVAILABLE", 503) from None
        if not same_connection:
            self._connection_lost()
            raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)

    @staticmethod
    def _project_hash(project: str) -> str:
        return hashlib.sha256(project.encode()).hexdigest()[:32]

    @classmethod
    def _key(cls, project: str, name: str) -> str:
        return f"{_PREFIX}:p:{cls._project_hash(project)}:{name}"

    def _used(self) -> int:
        with self._reading():
            used = int(self._redis.info("memory").get("used_memory", 0))
            self._check_links()  # a reply from a connection re-established since verification is not reported
            return used

    def _op_capabilities(self, _body: dict[str, Any]) -> dict[str, Any]:
        used = self._used()
        return {
            "status": "ok",
            "schema_version": msc.SCHEMA_VERSION,
            "durable": not self._fsync_failed,
            "admitting": used < self._ceiling_bytes and not self._fsync_failed,
            "used_mb": used // _MIB,
            "admission_ceiling_mb": self._admission_ceiling_mb,
            "strength_ranking": self._strength_ranking,  # Plan 12.16: the host ranks by strength only when both sides say so
        }

    # --- leases --------------------------------------------------------------------------------------------------------

    def _op_lease(self, body: dict[str, Any]) -> dict[str, Any]:
        """One writer per project. A new holder always takes a higher fence, and gets it only once the fence is on disk, so a
        crash cannot hand the same token out twice and a writer that lost its lease cannot append."""
        key, owner = self._key(body["project"], "lease"), body["owner"]
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()
            for _ in range(_WATCH_ATTEMPTS):
                token = 0
                with _pipeline(self._writer) as pipe:
                    try:
                        pipe.watch(key)
                        held = _text(pipe.get(key) or b"")
                        if body["action"] == "acquire":
                            if held and held.split(":", 1)[1] != owner:
                                pipe.unwatch()
                                raise msc.MemoryRequestError("LEASE_HELD", 409)
                            token = int(pipe.incr(_FENCE_KEY))
                            pipe.multi()
                            pipe.set(key, f"{token}:{owner}", px=body["ttl_ms"])
                        else:
                            if held != f"{body['token']}:{owner}":
                                pipe.unwatch()
                                raise msc.MemoryRequestError("LEASE_LOST", 409)
                            pipe.multi()
                            if body["action"] == "renew":
                                pipe.pexpire(key, body["ttl_ms"])
                            else:
                                pipe.delete(key)
                        self._on_time()
                        pipe.execute()
                    except WatchError:
                        self._after_watch_error(connection)
                        continue
                if not token:
                    return {"status": "ok"}
                if not self._durable(connection, lease_confirmation=True):
                    raise msc.MemoryRequestError("LEASE_UNCONFIRMED", 503)
                return {"status": "ok", "token": token}
            raise msc.MemoryRequestError("LEASE_CONTENDED", 409)

    @contextlib.contextmanager
    def _writing(self, *, verifying: bool = False, share: float = 1.0) -> Iterator[None]:
        """The writer, for the rest of the request's budget (`share` of it for the wait). A store under suspicion refuses, so a
        request queued behind the one that lost the connection cannot write to an unverified replacement."""
        self._on_time()
        if not self._write_lock.acquire(timeout=max(0.0, self._remaining() * share)):
            raise msc.MemoryRequestError("MEMORY_BUSY", 503)
        try:
            self._on_time()  # the wait for the lock may have used up the budget
            if self._suspect and not verifying:
                raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)
            self._check_links()
            with self._holding(self._writer):
                yield
        finally:
            self._write_lock.release()

    @contextlib.contextmanager
    def _reading(self, *, verifying: bool = False) -> Iterator[None]:
        self._on_time()
        if not self._read_lock.acquire(timeout=max(0.0, self._remaining())):
            # The native wait can expire before the outer clock reaches the request deadline.
            code = "MEMORY_BUSY" if getattr(self._local, "deadline", None) is None else "MEMORY_TIMEOUT"
            raise msc.MemoryRequestError(code, 503)
        try:
            self._on_time()
            if self._suspect and not verifying:
                raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)
            self._check_links()
            with self._holding(self._redis):
                yield
        finally:
            self._read_lock.release()

    def forget(self) -> None:
        """Drop every cached fold after an outage or an unexpected error; the next use rebuilds from the stream."""
        self._writer_folds = {}
        self._serving_folds = {}
        with self._generations_lock:
            self._generations = {}

    # --- the one append ------------------------------------------------------------------------------------------------

    def _op_append(self, body: dict[str, Any]) -> dict[str, Any]:
        event = body["event"]
        gated = event["action"] in ("admit", "update")  # withdrawals and off records still go through when saves are refused
        if gated and self._fsync_failed:
            self._recheck_fsync()
        entry, payload = _split(event)
        record = {"type": "event", "key": body["idempotency_key"], "event": entry}
        payload["digest"] = _digest([body["expected_version"], event])  # the retry check, purged with the payload
        try:
            return self._append(body["project"], body["token"], record, payload, expected=body["expected_version"], gated=gated)
        finally:
            if event["action"] == "withdraw":
                self._drop_generations(body["project"])

    def _op_checkpoint(self, body: dict[str, Any]) -> dict[str, Any]:
        """The checkpoint stays in the stream. Its optional checked episode (Plan 12.16) never does: the record carries only a flag,
        and the episode is queued for the SQL archive once Redis confirmed the checkpoint. Archive refusal or absence never costs
        the checkpoint; a same-byte replay is idempotent in SQL and different bytes for a live key are refused there."""
        point = body["checkpoint"]  # host references only, never source text
        record = {
            "type": "checkpoint",
            "key": f"checkpoint:{point['session']}:{point['sequence']}",
            "digest": _digest(point),
            "checkpoint": point,
            **({"archived": True} if "episode" in body else {}),
        }
        reply = self._append(body["project"], body["token"], record, None, expected=None)
        if "episode" in body and reply.get("durable_state") == "confirmed":
            reply["episode"] = (
                "unavailable"
                if self._archive is None
                else self._archive.submit(body["project"], point["session"], point["sequence"], body["episode"])
            )
        return reply

    def _writer_fold(self, pipe: Any, project: str, token: int) -> tuple[_Fold, str]:
        """Inside a watching pipeline: the lease still names this holder, and the writer's fold is advanced to the stream's head."""
        stream, lease = self._key(project, "events"), self._key(project, "lease")
        pipe.watch(lease, stream, self._key(project, "epoch"))  # Plan 12.16: a restore by another Gateway aborts this write
        if _text(pipe.get(lease) or b"").split(":", 1)[0] != str(token):
            pipe.unwatch()
            raise msc.MemoryRequestError("LEASE_LOST", 409)
        return self._head_fold(pipe, project)

    def _head_fold(self, pipe: Any, project: str) -> tuple[_Fold, str]:
        """Inside a watching pipeline (which also watches the restore identity): the writer's fold advanced to the stream's head.
        A new restore identity rebuilds the fold, whatever the head (Plan 12.16, Codex CP1)."""
        stream = self._key(project, "events")
        identity = _text(pipe.get(self._key(project, "epoch")) or b"")
        newest = pipe.xrevrange(stream, count=1)
        head = _text(newest[0][0]) if newest else "0-0"
        fold = self._writer_folds.setdefault(project, _Fold())
        if _order(head) < _order(fold.head) or self._writer_epochs.get(project, identity) != identity:
            fold = self._writer_folds[project] = _Fold()  # the stream went back or was restored: rebuild, never trust the cache
        self._writer_epochs[project] = identity
        fold.advance(pipe, stream, self._key(project, "payloads"), head, self._on_time)
        return fold, head

    def _op_record_outcome(self, body: dict[str, Any]) -> dict[str, Any]:
        """Plan 12.16: one verified outcome for an item's exact current version, under the lease and fenced by the item's event:
        any append since the read retries, and an item no longer at that active version is refused. The hash keeps the latest
        eligible verdict by (settled_at_ms, run_id) and the newest _RETAINED successful runs; a replay, or a success older
        than a full window, changes nothing. Confirmed with this connection's WAITAOF."""
        project, item = body["project"], body["item"]
        outcomes = self._key(project, "outcomes")
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()
            for _ in range(_WATCH_ATTEMPTS):
                with _pipeline(self._writer) as pipe:
                    try:
                        fold, _head = self._writer_fold(pipe, project, body["token"])
                        pipe.watch(outcomes, self._key(project, "epoch"))
                        current = fold.items.get(item)
                        if _text(pipe.get(self._key(project, "epoch")) or b"") != body["epoch"]:
                            pipe.unwatch()
                            raise msc.MemoryRequestError("OUTCOME_STALE", 409)  # served before a restore: another stream generation
                        if (
                            current is None
                            or current["version"] != body["version"]
                            or current["status"] != "active"
                            or (current["trust"] != "agent-derived")
                            or current["stream_id"] != body["stream_id"]
                        ):
                            # only agent lessons, at the exact event the turn was served (a restore re-stamps every event)
                            pipe.unwatch()
                            raise msc.MemoryRequestError("OUTCOME_STALE", 409)
                        state = _outcome_state(pipe.hmget(outcomes, [item])[0], current)
                        merged = _merge_outcome(state, body)
                        if merged is None or merged == state:
                            pipe.unwatch()
                        else:
                            self._on_time()
                            pipe.multi()
                            pipe.hset(outcomes, item, _json(merged))
                            self._execute(pipe)
                    except WatchError:
                        self._after_watch_error(connection)
                        continue
                if merged is None:
                    raise msc.MemoryRequestError("OUTCOME_CONFLICT", 409)  # different facts for a run already recorded
                if merged == state:
                    self._writer.incr(self._key(project, "sync"))  # a replay: this connection's WAITAOF must still cover it
                durable = self._durable(connection)
                return {"status": "ok", "recorded": merged != state, "durable_state": "confirmed" if durable else "unconfirmed"}
            raise msc.MemoryRequestError("MEMORY_CONTENDED", 409)

    def _op_outcomes(self, body: dict[str, Any]) -> dict[str, Any]:
        """Plan 12.16: the named items' outcome evidence for their current active versions, captured with the item events in one
        watched transaction that also moves the sync marker, and answered only after this connection's WAITAOF covers it.
        Evidence of another version or event is left out. Without that proof, MEMORY_UNAVAILABLE: the host keeps the baseline."""
        project = body["project"]
        outcomes = self._key(project, "outcomes")
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()
            for _ in range(_WATCH_ATTEMPTS):
                with _pipeline(self._writer) as pipe:
                    try:
                        pipe.watch(outcomes, self._key(project, "events"), self._key(project, "epoch"))
                        fold, _head = self._head_fold(pipe, project)
                        raws = pipe.hmget(outcomes, list(body["items"]))
                        epoch = _text(pipe.get(self._key(project, "epoch")) or b"")
                        self._on_time()
                        pipe.multi()
                        pipe.incr(self._key(project, "sync"))
                        self._execute(pipe)
                    except WatchError:
                        self._after_watch_error(connection)
                        continue
                if not self._durable(connection):
                    raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)
                found: dict[str, Any] = {}
                identities: dict[str, list[Any]] = {}
                for item, raw in zip(body["items"], raws, strict=True):
                    current = fold.items.get(item)
                    if current is None or current["status"] != "active" or current["trust"] != "agent-derived":
                        continue
                    identities[item] = [current["version"], current["stream_id"]]
                    state = _outcome_state(raw, current)
                    if state["latest"] is not None or state["passed"]:
                        found[item] = {"version": state["version"], "latest": state["latest"], "passed": state["passed"]}
                # the capability rides with the evidence (Codex CP3 review, new 3): a Gateway replaced since the session's
                # capability check is judged on this reply, so a dormant one never lets a cached "yes" rank
                return {
                    "status": "ok",
                    "outcomes": found,
                    "current": identities,
                    "epoch": epoch,
                    "strength_ranking": self._strength_ranking,
                }
            raise msc.MemoryRequestError("MEMORY_CONTENDED", 409)

    @staticmethod
    def _execute(pipe: Any) -> list[Any]:
        """EXEC, with a store at its memory limit reported as such rather than as a storage fault."""
        try:
            return list(pipe.execute())
        except OutOfMemoryError:  # noeviction at maxmemory refused the queued XADD; its message quotes the command, never logged
            raise msc.MemoryRequestError("MEMORY_FULL", 507) from None

    def _append(
        self, project: str, token: int, record: dict[str, Any], payload: dict[str, Any] | None, *, expected: int | None, gated: bool = False
    ) -> dict[str, Any]:
        stream, payloads = self._key(project, "events"), self._key(project, "payloads")
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()  # the baseline connection is the verified one, not one the pool re-established just now
            for _ in range(_WATCH_ATTEMPTS):
                replay_at = archive = None
                with _pipeline(self._writer) as pipe:  # a watching pipeline holds the writer's only connection until it closes
                    try:
                        fold, head = self._writer_fold(pipe, project, token)
                        if record["key"] in fold.keys:
                            pipe.unwatch()
                            replay_at = head
                        elif gated and (self._fsync_failed or self._used() >= self._ceiling_bytes):
                            pipe.unwatch()
                            raise msc.MemoryRequestError("MEMORY_NOT_ADMITTING", 503)
                        else:
                            self._check(fold, record, expected, payload)
                            if (
                                record.get("event", {}).get("trust") == "off"
                                and record["event"]["action"] == "off"
                                and (len(fold.off) >= msc.MAX_OFF_RECORDS or sum(fold.off.values()) >= msc.MAX_OFF_BYTES)
                            ):
                                if self._used() >= self._ceiling_bytes:  # the archive grows only below the ceiling (Fable CP2 M5)
                                    pipe.unwatch()
                                    raise msc.MemoryRequestError("OFF_RECORDS_FULL", 507)
                                archive = _archived(fold)  # the oldest live off record moves to the unserved archive first
                            self._on_time()  # past the deadline nothing is appended; once EXEC is sent the outcome may be uncertain
                            pipe.multi()
                            if archive is not None:
                                pipe.xadd(stream, {"e": _json(archive[0])})
                                pipe.hset(payloads, archive[0]["event"]["event_id"], _json(archive[1]))
                            pipe.xadd(stream, {"e": _json(record)})
                            if payload is not None:
                                pipe.hset(payloads, record["event"]["event_id"], _json(payload))
                            if record["type"] == "event" and record["event"]["action"] != "admit":
                                pipe.hdel(self._key(project, "outcomes"), record["event"]["item"])  # Plan 12.16: its version retired
                            replies = self._execute(pipe)
                            stream_id = _text(replies[2 if archive is not None else 0])
                            if archive is not None:
                                fold.apply(_text(replies[0]), archive[0], dict(archive[1]))
                    except WatchError:
                        self._after_watch_error(connection)
                        continue
                if replay_at is not None:
                    return self._replay(project, fold, record, payload, replay_at, connection)
                fold.apply(stream_id, record, None if payload is None else dict(payload))
                archived = {"archived": archive[0]["event"]["item"]} if archive is not None else {}  # growth stays visible
                return {"status": "ok", **_result(stream_id, record), **archived, **self._confirm(project, stream_id, connection)}
            raise msc.MemoryRequestError("MEMORY_CONTENDED", 409)

    @staticmethod
    def _check(fold: _Fold, record: dict[str, Any], expected: int | None, payload: dict[str, Any] | None = None) -> None:
        if record["type"] != "event":
            return
        event = record["event"]
        current = fold.items.get(event["item"])
        if (current["version"] if current else 0) != expected:
            raise msc.MemoryRequestError("VERSION_CONFLICT", 409)
        if current and current["status"] == "purged":
            raise msc.MemoryRequestError("ITEM_PURGED", 409)
        if event["event_id"] in fold.event_ids:
            raise msc.MemoryRequestError("EVENT_ID_REUSED", 409)
        if event["action"] == "supersede_duplicate":
            _check_duplicate(fold, current, event, (payload or {}).get("lineage") or [""])

    def _replay(
        self, project: str, fold: _Fold, record: dict[str, Any], payload: dict[str, Any] | None, head: str, connection: int
    ) -> dict[str, Any]:
        """A retry of the same change returns the first one's result once it is on disk; a different change under that key is a
        conflict, and a change whose item has since been purged is refused. Nothing is appended twice."""
        digest, result = fold.keys[record["key"]]
        if digest is None:
            raise msc.MemoryRequestError("ITEM_PURGED", 409)
        if digest != (payload["digest"] if payload is not None else record["digest"]):
            raise msc.MemoryRequestError("IDEMPOTENCY_CONFLICT", 409)
        self._writer.incr(self._key(project, "sync"))  # puts this connection's offset past the earlier append, wherever it came from
        return {"status": "ok", **result, "replayed": True, **self._confirm(project, head, connection)}

    def _durable(self, connection: int, *, lease_confirmation: bool = False) -> bool:
        """Whether this connection's writes are on disk: `WAITAOF` on the writer, and the same connection before and after.

        Three ways to fail, kept apart. A lost or replaced connection drops every cache and re-verifies the resource, since Redis
        may have lost writes the caches hold. A full-length wait that confirms nothing stops new saves until a probe succeeds. A
        wait cut short by the request's deadline only leaves this write unconfirmed."""
        budget = min(_WAITAOF_COMMIT_MS, int(self._remaining() * 1000) - _SOCKET_MARGIN_MS)
        if budget <= 0:
            return False
        self._rebudget()
        try:
            count = waitaof_local(self._writer, timeout_ms=budget)
            same = int(self._writer.client_id()) == connection and _connects(self._writer) == self._verified_connects[0]
        except (RedisConnectionError, TimeoutError, OSError) as exc:
            self._connection_lost()
            if lease_confirmation and getattr(self._local, "deadline", None) is not None and _request_wait_expired(exc):
                raise msc.MemoryRequestError("MEMORY_TIMEOUT", 503) from None
            return False
        except RedisError, MemoryStoreStartupError:
            count, same = 0, True
        if not same:
            self._connection_lost()
            return False
        if count < 1 and budget == _WAITAOF_COMMIT_MS:
            self._fsync_failed = True
        return count >= 1

    def _confirm(self, project: str, stream_id: str, connection: int) -> dict[str, str]:
        if not self._durable(connection):
            return {"durable_state": "unconfirmed", "projection_state": "pending"}
        current = self._advance_watermark(project, stream_id, connection)
        # confirmed on disk either way; "current" only once the watermark this Gateway serves from includes it
        return {"durable_state": "confirmed", "projection_state": "current" if current else "pending"}

    def _recheck_fsync(self) -> None:
        """A new fsync probe inside the request's budget; only a full-length probe that confirms nothing keeps saves stopped."""
        with self._writing():
            budget = min(_WAITAOF_COMMIT_MS, int(self._remaining() * 1000) - _SOCKET_MARGIN_MS)
            if budget <= 0:
                return
            try:
                confirmed = fsync_probe(self._writer, timeout_ms=budget) >= 1
            except (RedisConnectionError, TimeoutError, OSError) as exc:
                self._connection_lost()
                code = "MEMORY_TIMEOUT" if isinstance(exc, TimeoutError) or _request_wait_expired(exc) else "MEMORY_UNAVAILABLE"
                raise msc.MemoryRequestError(code, 503) from None
            except RedisError, MemoryStoreStartupError:
                confirmed = False
            if confirmed or budget == _WAITAOF_COMMIT_MS:
                self._fsync_failed = not confirmed

    def _advance_watermark(self, project: str, stream_id: str, connection: int) -> bool:
        """AOF is ordered, so a confirmed event confirms every one before it. The watermark only moves forward. True when it now
        covers `stream_id`; false when that could not be established, which leaves the save confirmed but its projection pending."""
        key = self._key(project, "durable")
        try:
            for _ in range(_WATCH_ATTEMPTS):
                with _pipeline(self._writer) as pipe:
                    try:
                        pipe.watch(key)
                        current = pipe.get(key)
                        if current is not None and _order(_text(current)) >= _order(stream_id):
                            pipe.unwatch()
                            return True
                        self._on_time()
                        pipe.multi()
                        pipe.set(key, stream_id)
                        pipe.execute()
                        return True
                    except WatchError:
                        if int(self._writer.client_id()) != connection:
                            self._connection_lost()
                            return False
                        continue
        except msc.MemoryRequestError:
            return False  # the budget ran out after the save was confirmed
        except RedisConnectionError, TimeoutError, OSError:
            self._connection_lost()
            return False
        return False  # shortcut: a contended watermark stays behind until the next confirmed write moves it

    # --- serving -------------------------------------------------------------------------------------------------------

    def _served(self, project: str, answer: Callable[[_Fold], dict[str, Any]], *, epoch_fenced: bool = False) -> dict[str, Any]:
        """Answer from the confirmed fold while holding the read lock: another request may advance the same fold. A watermark
        behind the stream's head (a save confirmed just before a crash, or one whose proof was cut) is reconciled once first.
        `epoch_fenced` (Plan 12.16): the reply carries the stream's restore identity, read before the fold and again after the
        answer; a restore by any Gateway in between refuses the read, and a new identity starts a new fold."""
        self._drop_generations()  # lapsed kept generations go with any read, not only the next export
        for reconciled in (False, True):
            with self._reading():
                # every read compares the stream's real restore identity (CP3 review 1, finding 2): an unfenced read that
                # stored "" made the next fenced read discard the fold and replay the stream from its start
                before = _text(self._redis.get(self._key(project, "epoch")) or b"")
                watermark = _text(self._redis.get(self._key(project, "durable")) or b"0-0")
                newest = self._redis.xrevrange(self._key(project, "events"), count=1)
                head = _text(newest[0][0]) if newest else "0-0"
                if reconciled or _order(watermark) >= _order(head):
                    fold = self._serving_folds.setdefault(project, _Fold())
                    if _order(watermark) < _order(fold.head) or self._serving_epochs.get(project, before) != before:
                        fold = self._serving_folds[project] = _Fold()
                    self._serving_epochs[project] = before
                    fold.advance(self._redis, self._key(project, "events"), self._key(project, "payloads"), watermark, self._on_time)
                    self._check_links()  # nothing read from a connection re-established since verification is served
                    reply = answer(fold)
                    if not epoch_fenced:
                        return reply
                    if _text(self._redis.get(self._key(project, "epoch")) or b"") != before:
                        raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)  # restored while the page was read
                    return {**reply, "epoch": before}
            try:
                self._reconcile(project, head)  # outside the read lock: writers take it while they hold the write lock
            except msc.MemoryRequestError:
                pass  # the writer is busy or out of time: serve what the watermark already proves
        raise AssertionError("unreachable")

    def _reconcile(self, project: str, head: str) -> None:
        """Prove the stream's tail is on disk and move the watermark over it: one write on the writer's own connection after the
        tail, then WAITAOF there. The AOF is ordered, so that fsync covers every entry before it. If it cannot be proven, reads
        stay at the watermark and the tail's projection stays pending. It waits for the writer at most half the budget, so the
        read can still be served."""
        with self._writing(share=0.5):
            connection = int(self._writer.client_id())
            self._check_links()
            self._writer.incr(self._key(project, "sync"))
            if self._durable(connection):
                self._advance_watermark(project, head, connection)

    @staticmethod
    def _whole(record: Any) -> Any:
        """A live item whose payload is missing is damage, never an empty memory."""
        if record is not None and "statement" not in record:
            raise RedisError("an event's payload is missing")
        return record

    def _op_read(self, body: dict[str, Any]) -> dict[str, Any]:
        return self._served(body["project"], lambda fold: {"status": "ok", "item": self._whole(fold.items.get(body["item"]))})

    def _op_list(self, body: dict[str, Any]) -> dict[str, Any]:
        """Confirmed items in one scope, in item-id order, as many as fit the reply bound. A cursor is sealed to its project and scope."""
        after = self._unseal(body["project"], body["scope"], body["cursor"]) if "cursor" in body else ""

        def page(fold: _Fold) -> dict[str, Any]:
            ids = sorted(item for item, record in fold.items.items() if record["scope"] == body["scope"] and item > after)
            items: list[dict[str, Any]] = []
            size = _LIST_ENVELOPE_BYTES
            for item in ids[: body["limit"]]:
                record = self._whole(fold.items[item])
                size += len(json.dumps(record, ensure_ascii=True)) + 1
                if items and size > msc.MAX_RESPONSE_BYTES:
                    break
                items.append(record)
            cursor = self._seal(body["project"], body["scope"], items[-1]["item"]) if len(ids) > len(items) else None
            # #514: the confirmed stream position this page was answered from, so a turn's record can name it
            return {"status": "ok", "items": items, "cursor": cursor, "watermark": fold.head}

        return self._served(body["project"], page, epoch_fenced=True)

    def _op_history(self, body: dict[str, Any]) -> dict[str, Any]:
        """One page of an item's versions, newest first (Q4). Each version's text is read from the payload hash, so a withdrawal
        keeps the earlier versions and a purge, which removes every payload the item had, leaves only payload-free entries."""
        project = body["project"]

        def page(fold: _Fold) -> dict[str, Any]:
            before = body.get("before", msc.MAX_VERSION + 1)
            older = [entry for entry in reversed(fold.versions.get(body["item"], [])) if entry["version"] < before]
            shown = older[: body["limit"]]
            ids = [entry["event_id"] for entry in shown]
            found = dict(zip(ids, self._redis.hmget(self._key(project, "payloads"), ids), strict=True)) if ids else {}
            versions = []
            for entry in shown:
                raw = found.get(entry["event_id"])
                text = json.loads(raw) if raw is not None else None
                versions.append(
                    {name: entry[name] for name in ("event_id", "version", "action", "status", "trust", "kind", "stream_id")}
                    | {
                        "title": text["title"] if text else "",
                        "statement": text["statement"] if text else "",
                        "text": "kept" if text else "none",
                    }
                )
            return {"status": "ok", "versions": versions, "more": len(older) > len(shown)}

        return self._served(project, page)

    def _op_checkpoints(self, body: dict[str, Any]) -> dict[str, Any]:
        def page(fold: _Fold) -> dict[str, Any]:
            chosen = [
                point for point in fold.checkpoints if all(point[name] == body[name] for name in ("branch", "worktree") if name in body)
            ]
            return {
                "status": "ok",
                "checkpoints": [{k: v for k, v in point.items() if k != "archived"} for point in chosen[-body["limit"] :][::-1]],
            }

        return self._served(body["project"], page)

    def _op_episode_status(self, body: dict[str, Any]) -> dict[str, Any]:
        """Plan 12.16: bounded archive coverage. The confirmed fold's newest checkpoints that carried an episode (at most
        MAX_CHECKPOINTS) are compared with the archive's keys in one SQL snapshot, purge markers counting as accounted for.
        `unknown` unless the fold provably covers the stream head sampled under the same read lock and SQL answered; `partial`
        when a verified key is missing (lost between Redis confirmation and SQL); `recent` otherwise. `empty` is claimed only
        with no missing key and no live row in that snapshot. Older history and unconfirmed checkpoints are not assessed."""
        project = body["project"]

        def sample(fold: _Fold) -> dict[str, Any]:
            newest = self._redis.xrevrange(self._key(project, "events"), count=1)
            head = _text(newest[0][0]) if newest else "0-0"
            keys = [(p["session"], p["sequence"]) for p in fold.checkpoints if p.get("archived")][-msc.MAX_CHECKPOINTS :]
            return {"covered": _order(fold.head) >= _order(head), "keys": keys}

        sampled = self._served(project, sample)
        keys = sampled["keys"]
        if self._archive is None:
            return {"status": "ok", "coverage": "unavailable", "checked": len(keys), "missing": 0, "empty": False}
        unknown = {"status": "ok", "coverage": "unknown", "checked": len(keys), "missing": 0, "empty": False}
        if not sampled["covered"] or not self._archive.idle():  # a key still in the lane is not yet missing
            return unknown
        return {"_compare": {"project": project, "keys": keys}}  # the SQL half: `episode_compare`, off the Redis worker

    def episode_compare(self, pending: dict[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
        """The status read's SQL half: the sampled keys against the archive in one snapshot. `partial` reports what that snapshot
        lacks; another Gateway's lane may still be writing one (Codex CP2 review, F9), which the host's wording allows for."""
        project, keys = pending["project"], [tuple(key) for key in pending["keys"]]
        unknown = {"status": "ok", "coverage": "unknown", "checked": len(keys), "missing": 0, "empty": False}
        if self._archive is None:
            return unknown
        try:
            found, visible = self._archive.compare(project, keys, deadline=deadline or self._deadline())
        except Exception:  # noqa: BLE001 - SQL unavailable or refused: coverage cannot be shown either way
            return unknown
        if not self._archive.idle():  # the lane took work while SQL answered: a queued key would read as missing
            return unknown
        missing = sum(1 for key in keys if key not in found)
        return {
            "status": "ok",
            "coverage": "partial" if missing else "recent",
            "checked": len(keys),
            "missing": missing,
            "empty": not missing and not visible,
        }

    def _deadline(self) -> float:
        """This request's deadline on `time.monotonic`, for the archive's SQL (Plan 12.16)."""
        return time.monotonic() + self._remaining()

    @contextlib.contextmanager
    def episodes(self, body: dict[str, Any], *, deadline: float | None = None) -> Iterator[dict[str, Any]]:
        """Plan 12.16 `/memory episodes`: one page of the supplied project's live episodes, newest first. The page's SQL
        transaction and row locks stay open while the caller is inside the block, so the Gateway handler writes the whole reply
        before a purge of a row on it can commit. The cursor is sealed to the project and carries the ledger instance, so a
        cursor from another project or another ledger is refused. Refusals (`CURSOR_INVALID`, `ARCHIVE_BUSY`,
        `ARCHIVE_UNAVAILABLE`) are raised before anything is yielded."""
        from datetime import datetime

        project = body["project"]
        if self._archive is None:
            yield {"status": "ok", "available": False, "episodes": [], "next": None}
            return
        after, bound = None, None
        if "cursor" in body:
            bound, _, position = self._unseal(project, "episodes", body["cursor"]).partition("|")
            stamp, _, episode = position.partition("|")
            try:
                after = (datetime.fromisoformat(stamp), episode)
            except ValueError:
                raise msc.MemoryRequestError("CURSOR_INVALID") from None
        with contextlib.ExitStack() as held:
            try:
                ledger, rows = held.enter_context(
                    self._archive.page(project, after, msc.MAX_EPISODE_PAGE + 1, deadline=deadline or self._deadline())
                )
            except Exception as exc:  # noqa: BLE001 - SQL refused or unavailable: a stable code, nothing sent from it
                raise msc.MemoryRequestError(_archive_code(exc), 503) from None
            if bound is not None and bound != ledger:
                raise msc.MemoryRequestError("CURSOR_INVALID")
            more, rows = len(rows) > msc.MAX_EPISODE_PAGE, rows[: msc.MAX_EPISODE_PAGE]
            last = rows[-1] if rows else None
            yield {
                "status": "ok",
                "available": True,
                "ledger": ledger,
                "episodes": [
                    {"episode_id": e, "recorded_at_ms": int(at.timestamp() * 1000), "summary": json.loads(s), "digest": d}
                    for at, e, s, d in rows
                ],
                "next": self._seal(project, "episodes", f"{ledger}|{last[0].isoformat()}|{last[1]}") if more and last else None,
            }

    def _op_episodes(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.episodes(body) as reply:  # no send to hold for: the locks end with the page
            return reply

    @contextlib.contextmanager
    def episode_held(self, body: dict[str, Any], *, deadline: float | None = None) -> Iterator[dict[str, Any]]:
        """Plan 12.16: one episode of the supplied project, with its live row digest and the ledger instance a purge binds. Its
        row lock lasts while the caller is inside the block (Codex CP3 review, new 2): the Gateway writes the confirmation's
        text before a purge of that row can commit, so a confirmation never publishes text a purge already removed."""
        if self._archive is None:
            yield {"status": "ok", "available": False, "episode": None}
            return
        with contextlib.ExitStack() as held:
            try:
                ledger, row = held.enter_context(
                    self._archive.row_held(body["project"], body["episode_id"], deadline=deadline or self._deadline())
                )
            except Exception as exc:  # noqa: BLE001 - SQL refused or unavailable: a stable code, nothing sent from it
                raise msc.MemoryRequestError(_archive_code(exc), 503) from None
            if row is None:
                yield {"status": "ok", "available": True, "ledger": ledger, "episode": None}
                return
            at, summary, digest = row
            yield {
                "status": "ok",
                "available": True,
                "ledger": ledger,
                "episode": {
                    "episode_id": body["episode_id"],
                    "recorded_at_ms": int(at.timestamp() * 1000),
                    "summary": None if summary is None else json.loads(summary),
                    "digest": digest,
                },
            }

    def _op_episode(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.episode_held(body) as reply:  # no send to hold for: the lock ends with the reply
            return reply

    def _op_episode_purge(self, body: dict[str, Any]) -> dict[str, Any]:
        """Plan 12.16: the user's confirmed purge of one episode, rechecked in SQL under the row lock (`UsageStore.purge_episode`)."""
        if self._archive is None:
            raise msc.MemoryRequestError("ARCHIVE_UNAVAILABLE", 503)
        try:
            outcome = self._archive.purge(
                body["project"], body["episode_id"], body["digest"], body["ledger"], body["action"], deadline=self._deadline()
            )
        except Exception as exc:  # noqa: BLE001 - nothing was written: SQL unavailable before the purge
            raise msc.MemoryRequestError(_archive_code(exc), 503) from None
        return {"status": "ok", **outcome}

    # --- the recovery copy (D5, D8) --------------------------------------------------------------------------------------

    def _need_recovery(self) -> bytes:
        if self._recovery_key is None:
            raise msc.MemoryRequestError("MEMORY_RECOVERY_UNAVAILABLE", 503)
        return self._recovery_key

    def _entry_mac(self, key: bytes, project: str, entry: dict[str, Any]) -> str:
        return hmac.new(key, b"omem/recovery-entry/v1\0" + project.encode() + b"\0" + _json(entry).encode(), hashlib.sha256).hexdigest()

    def _generation_seal(
        self, key: bytes, project: str, head: str, macs: list[tuple[str, str]], frontier: dict[str, Any], bind: str, journal: int
    ) -> str:
        """The seal over a whole generation: its head, every entry's MAC, its deletion frontier, the host's metadata digest (format,
        registry mapping, layout files; Codex CP3 review 1) and how many deletion-journal records the project had."""
        body = _json({"project": project, "head": head, "entries": sorted(macs), "frontier": frontier, "bind": bind, "journal": journal})
        return hmac.new(key, b"omem/recovery-generation/v2\0" + body.encode(), hashlib.sha256).hexdigest()

    def _bind_mac(self, key: bytes, project: str, bind: str) -> str:
        return hmac.new(key, b"omem/recovery-bind/v1\0" + project.encode() + b"\0" + bind.encode(), hashlib.sha256).hexdigest()

    def _journal_count(self, project: str) -> int:
        journal = self._need_journal()
        try:
            return len(journal.project_entries(self._project_hash(project)))
        except JournalError as refusal:
            raise msc.MemoryRequestError(refusal.code, 503) from None

    def _op_verify_bind(self, body: dict[str, Any]) -> dict[str, Any]:
        key = self._need_recovery()
        return {"status": "ok", "valid": hmac.compare_digest(body["mac"], self._bind_mac(key, body["project"], body["bind"]))}

    def _op_export(self, body: dict[str, Any]) -> dict[str, Any]:
        """One page of the project's recovery generation, every item in id order, each with its HMAC. The first page fixes the
        generation at the confirmed head and keeps it briefly (`_Pinned`); every later page, and any read naming that head
        (`pin`), is served from it, so a generation stays one head however many writes land while it is read (Plan 12.12 CP3,
        Codex CP2 review 5). The last page also carries the head, the deletion frontier and the seal over all of it, so a
        restore can tell a whole, unaltered generation this Gateway wrote. A generation is never completed holding text that
        was deleted meanwhile: when an item it holds live has been withdrawn or purged since, or the deletion journal has
        grown, the last page is refused and the host reads again (`RECOVERY_DELETION_RACED`). A pinned head no longer held
        and no longer current is refused too (`RECOVERY_EXPORT_MOVED`)."""
        key = self._need_recovery()
        project, bind, pin = body["project"], body["bind"], body.get("pin")
        after = self._unseal(project, f"recovery:{pin}" if pin else "recovery", body["cursor"]) if "cursor" in body else ""
        journal = self._journal_count(project)  # how many deletion-journal records the seal binds, as of now

        def deleted(held: list[dict[str, Any]], fold: _Fold) -> bool:
            return any(
                shaped["entry"]["statement"] and fold.items.get(shaped["entry"]["item"], {}).get("status") in ("withdrawn", "purged")
                for shaped in held
            )

        def page(fold: _Fold) -> dict[str, Any]:
            pinned = self._pinned(key, project, bind, pin or fold.head, fold, journal)
            start = next((n for n, shaped in enumerate(pinned.entries) if shaped["entry"]["item"] > after), len(pinned.entries))
            entries: list[dict[str, Any]] = []
            size = _LIST_ENVELOPE_BYTES
            for shaped in pinned.entries[start : start + body["limit"]]:
                size += len(_json(shaped)) + 1
                if entries and size > msc.MAX_RESPONSE_BYTES - 4096:
                    break
                entries.append(shaped)
            more = start + len(entries) < len(pinned.entries)
            # every page, not only the last: text withdrawn or purged since the pin (through any Gateway; the fold has caught up)
            # is never served again from it (Fable CP3 review 1, finding 2); the last page checks the whole generation
            if journal != pinned.journal or deleted(pinned.entries if not more else entries, fold):
                with self._generations_lock:
                    self._generations.pop((project, pinned.head, bind), None)
                raise msc.MemoryRequestError("RECOVERY_DELETION_RACED", 409)
            reply: dict[str, Any] = {
                "status": "ok",
                "head": pinned.head,
                "entries": entries,
                "cursor": self._seal(project, f"recovery:{pinned.head}", entries[-1]["entry"]["item"]) if more else None,
            }
            if not more:
                reply |= {
                    "frontier": pinned.frontier,
                    "journal": pinned.journal,
                    "bind_mac": self._bind_mac(key, project, bind),
                    "seal": pinned.seal,
                }
            return reply

        return self._served(project, page)

    def _pinned(self, key: bytes, project: str, bind: str, head: str, fold: _Fold, journal: int) -> _Pinned:
        """The generation of `project` at `head`: kept from an earlier page, or made now from the fold when it is at that head.
        Fold records are replaced, never changed in place, so what is made here cannot move afterwards."""
        self._drop_generations()
        with self._generations_lock:
            found = self._generations.get((project, head, bind))
        if found is not None:
            return found
        if fold.head != head:
            raise msc.MemoryRequestError("RECOVERY_EXPORT_MOVED", 409)
        every = [_exported(self._whole(fold.items[item])) for item in sorted(fold.items)]
        macs = [(entry["item"], self._entry_mac(key, project, entry)) for entry in every]
        shaped: list[dict[str, Any]] = [{"entry": entry, "mac": mac} for entry, (_item, mac) in zip(every, macs, strict=True)]
        frontier = _frontier(every)
        seal = self._generation_seal(key, project, head, macs, frontier, bind, journal)
        made = _Pinned(head, shaped, frontier, journal, seal, time.monotonic())
        with self._generations_lock:
            self._generations[(project, head, bind)] = made
            while len(self._generations) > _PINNED_MAX:
                del self._generations[min(self._generations, key=lambda k: self._generations[k].made)]
        return made

    def _drop_generations(self, project: str | None = None) -> None:
        """Forget kept generations that have lapsed, and every one of `project` (after its withdrawal or purge here), so deleted
        text is not held in this Gateway's memory longer than needed."""
        now = time.monotonic()
        with self._generations_lock:
            for cached_key, cached in list(self._generations.items()):
                if cached_key[0] == project or now - cached.made > _PINNED_SECONDS:
                    del self._generations[cached_key]

    def _restore_keys(self, project: str, generation: str) -> tuple[str, str]:
        return self._key(project, f"restore:{generation}"), self._key(project, f"restore:{generation}:next")

    def _op_restore(self, body: dict[str, Any]) -> dict[str, Any]:
        """Stage one verified batch of a generation, unserved; on the last, verify the whole generation's seal and publish it
        into the empty project in one fenced transaction. Never into a project holding anything (`RESTORE_TARGET_NOT_EMPTY`,
        before any live event or idempotency record is touched); never over an uncertain deletion. The deletion journal and
        the host's own later withdrawals apply whatever the generation's age: they only take payloads away. With `source` (a
        user-confirmed mapping), the generation is authenticated as that project's and published into this one."""
        key = self._need_recovery()
        project, generation, batch = body["project"], body["generation"], body["batch"]
        source = body.get("source", project)
        staged, cursor_key = self._restore_keys(project, generation)
        stream, payloads, lease = self._key(project, "events"), self._key(project, "payloads"), self._key(project, "lease")
        for shaped in body["entries"]:
            if not hmac.compare_digest(shaped["mac"], self._entry_mac(key, source, shaped["entry"])):
                raise msc.MemoryRequestError("RESTORE_ENTRY_INVALID", 422)
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()
            if _text(self._writer.get(lease) or b"").split(":", 1)[0] != str(body["token"]):
                raise msc.MemoryRequestError("LEASE_LOST", 409)
            if int(self._writer.xlen(stream)):
                raise msc.MemoryRequestError("RESTORE_TARGET_NOT_EMPTY", 409)
            expected = int(self._writer.get(cursor_key) or 0)
            if batch > expected:
                raise msc.MemoryRequestError("RESTORE_BATCH_OUT_OF_ORDER", 409)
            if batch == 0 and expected:
                self._writer.delete(staged, cursor_key)  # a new attempt at this generation discards the interrupted one
                expected = 0
            if batch == expected:
                self._on_time()
                with _pipeline(self._writer) as pipe:
                    pipe.multi()
                    for shaped in body["entries"]:
                        pipe.hset(staged, shaped["entry"]["item"], _json(shaped))
                    pipe.set(cursor_key, batch + 1)
                    self._execute(pipe)
            if not body["final"]:
                return {"status": "ok", "state": "staged", "next_batch": max(expected, batch + 1)}
            return self._publish_restore(key, body, staged, cursor_key, stream, payloads, lease, connection)

    def _publish_restore(
        self, key: bytes, body: dict[str, Any], staged: str, cursor_key: str, stream: str, payloads: str, lease: str, connection: int
    ) -> dict[str, Any]:
        project = body["project"]
        source = body.get("source", project)
        raw = self._writer.hgetall(staged)
        entries = [json.loads(value)["entry"] for value in raw.values()]
        macs = [(entry["item"], self._entry_mac(key, source, entry)) for entry in entries]
        seal = self._generation_seal(key, source, body["head"], macs, body["frontier"], body["bind"], body["journal"])
        if not hmac.compare_digest(body["generation"], seal) or body["frontier"] != _frontier(entries):
            raise msc.MemoryRequestError("RESTORE_GENERATION_INVALID", 422)  # a missing, extra or altered entry, or another head
        if source == project:
            purged = self._journalled_purges(project, body["journal"], body["purged"])
        else:  # a mapping: the source's journal as the generation knew it, and every purge since in the project it maps to
            purged = self._journalled_purges(source, body["journal"], []) | self._journalled_purges(project, 0, body["purged"])
        withdrawn = set(body["withdrawn"])
        records: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        for entry in sorted(entries, key=lambda value: _order(value["stream_id"])):
            event = {name: value for name, value in entry.items() if name != "stream_id"}
            # a later deletion is the item's next version, as it was in the lost store, with nothing of its payload
            gone = {
                "version": event["version"] + 1,
                "event_id": f"restored-{event['item']}-{event['version'] + 1}",
                "title": "",
                "statement": "",
                "anchors": [],
                "lineage": [],
            }
            if event["item"] in purged and event["status"] != "purged":
                event = {**event, **gone, "action": "tombstone", "status": "purged"}
            elif event["item"] in withdrawn and event["status"] == "active":
                event = {**event, **gone, "action": "withdraw", "status": "withdrawn"}
            restore_key = hashlib.sha256(f"omem/restored/v1\0{event['event_id']}".encode()).hexdigest()
            if event["action"] == "tombstone":
                records.append(({"type": "event", "key": restore_key, "digest": _digest(["purge", event["item"]]), "event": event}, None))
                continue
            entry_part, payload = _split(event)
            payload["digest"] = _digest([event["version"] - 1, event])
            records.append(({"type": "event", "key": restore_key, "event": entry_part}, payload))
        with _pipeline(self._writer) as pipe:
            try:
                pipe.watch(lease, stream)
                if _text(pipe.get(lease) or b"").split(":", 1)[0] != str(body["token"]):
                    raise msc.MemoryRequestError("LEASE_LOST", 409)
                if int(pipe.xlen(stream)):
                    raise msc.MemoryRequestError("RESTORE_TARGET_NOT_EMPTY", 409)  # a write landed meanwhile: nothing is merged
                self._on_time()
                pipe.multi()
                for record, kept in records:
                    pipe.xadd(stream, {"e": _json(record)})
                    if kept is not None:
                        pipe.hset(payloads, record["event"]["event_id"], _json(kept))
                pipe.delete(staged, cursor_key, self._key(project, "outcomes"))  # Plan 12.16: a restore starts neutral
                pipe.set(self._key(project, "restored"), body["generation"])
                pipe.set(self._key(project, "epoch"), secrets.token_hex(16))  # Plan 12.16: a fresh identity for every restore
                replies = self._execute(pipe)
            except WatchError:
                raise msc.MemoryRequestError("RESTORE_TARGET_NOT_EMPTY", 409) from None
        del replies
        newest = self._writer.xrevrange(stream, count=1)
        head = _text(newest[0][0]) if newest else "0-0"
        self._writer_folds.pop(project, None)
        self._serving_folds.pop(project, None)
        confirmed = self._confirm(project, head, connection) if records else {"durable_state": "confirmed", "projection_state": "current"}
        return {
            "status": "ok",
            "state": "published",
            "restored": len(records),
            "purged": sorted(purged & {r[0]["event"]["item"] for r in records}),
            **confirmed,
        }

    def _journalled_purges(self, project: str, expected: int, known: list[str]) -> set[str]:
        """Items the deletion journal says were purged in this project. An intent with no later step is uncertain: the
        generation may hold text a purge was destroying, so nothing is published until that purge is retried."""
        journal = self._need_journal()
        try:
            records = journal.project_entries(self._project_hash(project))
        except JournalError as refusal:
            raise msc.MemoryRequestError(
                "RESTORE_DELETION_UNKNOWN" if refusal.code == "MEMORY_JOURNAL_DAMAGED" else refusal.code, 409
            ) from None
        if len(records) < expected:  # fewer records than when the generation was written: the journal was lost or cut
            raise msc.MemoryRequestError("RESTORE_DELETION_UNKNOWN", 409)
        phases: dict[str, set[str]] = {}
        for record in records:
            phases.setdefault(record["item"], set()).add(record["phase"])
        if any(found == {"intent"} for found in phases.values()):
            raise msc.MemoryRequestError("RESTORE_DELETION_UNCERTAIN", 409)
        purged = {item for item, found in phases.items() if found & {"tombstoned", "physical", "completed"}}
        if not set(known) <= purged:  # the host saw a purge the journal no longer shows: it was lost (Codex CP3 review 1, finding 1)
            raise msc.MemoryRequestError("RESTORE_DELETION_UNKNOWN", 409)
        return purged

    def _op_restore_status(self, body: dict[str, Any]) -> dict[str, Any]:
        project, generation = body["project"], body["generation"]
        staged, cursor_key = self._restore_keys(project, generation)
        with self._writing():
            self._check_links()
            restored = _text(self._writer.get(self._key(project, "restored")) or b"")
            if restored == generation:
                return {"status": "ok", "state": "published"}
            next_batch = int(self._writer.get(cursor_key) or 0)
            empty = not int(self._writer.xlen(self._key(project, "events")))
        if next_batch:
            return {"status": "ok", "state": "staged", "next_batch": next_batch, "target_empty": empty}
        return {"status": "ok", "state": "none", "target_empty": empty}

    # --- purge ---------------------------------------------------------------------------------------------------------

    def _op_purge(self, body: dict[str, Any]) -> dict[str, Any]:
        try:
            return self._purge(body)
        finally:
            self._drop_generations(body["project"])

    def _purge(self, body: dict[str, Any]) -> dict[str, Any]:
        """Destroy one item's text. The intent is journalled (fsynced, payload-free) before anything is sent; the tombstone and
        the HDEL of every payload the item ever had go in one transaction, so the text is never gone without its tombstone and
        never outlives it; once WAITAOF confirms that, the AOF rewrite and the snapshot that drop the text from disk are started.
        A retry under the same key finishes whatever an interruption left."""
        journal = self._need_journal()
        project, item, key = body["project"], body["item"], body["idempotency_key"]
        name, digest = self._project_hash(project), _digest(["purge", item])
        stream, payloads = self._key(project, "events"), self._key(project, "payloads")
        outcome: dict[str, Any]
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()
            for _ in range(_WATCH_ATTEMPTS):
                replay_at = already = None
                with _pipeline(self._writer) as pipe:
                    try:
                        fold, head = self._writer_fold(pipe, project, body["token"])
                        current = fold.items.get(item)
                        if key in fold.keys:
                            pipe.unwatch()
                            replay_at = head
                        elif current is None:
                            pipe.unwatch()
                            raise msc.MemoryRequestError("ITEM_UNKNOWN", 404)
                        elif current["status"] == "purged":
                            pipe.unwatch()
                            already = current  # purged under another key: finish what it left, never refuse it
                        else:
                            tombstone = {
                                **{field: current[field] for field in _TOMBSTONE_KEEPS},
                                "event_id": f"purge-{key}",
                                "version": current["version"] + 1,
                                "action": "tombstone",
                                "status": "purged",
                            }
                            record = {"type": "event", "key": key, "digest": digest, "event": tombstone}
                            self._journal(journal, name, item, "intent", version=tombstone["version"], key=key)
                            self._on_time()
                            pipe.multi()
                            pipe.xadd(stream, {"e": _json(record)})
                            if fold.history.get(item):
                                pipe.hdel(payloads, *fold.history[item])
                            pipe.hdel(self._key(project, "outcomes"), item)  # Plan 12.16: purge ends eligibility
                            stream_id = _text(self._execute(pipe)[0])
                    except WatchError:
                        self._after_watch_error(connection)
                        continue
                if already is not None:
                    self._writer.incr(self._key(project, "sync"))
                    result = {
                        "item": item,
                        "version": already["version"],
                        "event_id": already["event_id"],
                        "stream_id": already["stream_id"],
                    }
                    outcome = {"already_purged": True, **self._confirm(project, head, connection)}
                elif replay_at is not None:
                    seen, result = fold.keys[key]
                    if seen != digest:
                        raise msc.MemoryRequestError("IDEMPOTENCY_CONFLICT", 409)
                    self._writer.incr(self._key(project, "sync"))  # this connection's offset past the tombstone, wherever it came from
                    outcome = {"replayed": True, **self._confirm(project, replay_at, connection)}
                else:
                    fold.apply(stream_id, record)
                    result = _result(stream_id, record)
                    outcome = self._confirm(project, stream_id, connection)
                state, why = "pending", None
                if outcome["durable_state"] == "confirmed":
                    state, why = self._settle(journal, name, item, result["stream_id"])
                return {"status": "ok", **result, **outcome, "purge_state": state, **_held(why)}
            raise msc.MemoryRequestError("MEMORY_CONTENDED", 409)

    def _op_purge_status(self, body: dict[str, Any]) -> dict[str, Any]:
        """Where a purge stands, moving it on when it can. Redis is the record of whether the tombstone landed, so a journal
        missing a step never makes a purge read "none": a tombstone in the stream is proven on disk (a write and WAITAOF on
        the writer's connection) and its disk step driven. "none": no tombstone and nothing journalled. "pending": a journalled
        intent whose tombstone never landed (the host retries the purge), a tombstone not yet proven, or a rewrite and
        snapshot not both completed after the deletion. The declared boundary is this store's live data and its AOF and RDB
        files."""
        journal = self._need_journal()
        project, item = body["project"], body["item"]
        name = self._project_hash(project)
        with self._writing():
            connection = int(self._writer.client_id())
            self._check_links()
            current = self._fold_at_head(project).items.get(item)
            if current is None or current["status"] != "purged":
                if self._entries(journal, name, item):
                    return {"status": "ok", "item": item, "purge_state": "pending", "next": "retry_purge"}
                return {"status": "ok", "item": item, "purge_state": "none"}
            self._writer.incr(self._key(project, "sync"))
            if not self._durable(connection):
                return {"status": "ok", "item": item, "purge_state": "pending"}
            self._advance_watermark(project, current["stream_id"], connection)
            state, why = self._settle(journal, name, item, current["stream_id"])
            return {"status": "ok", "item": item, "purge_state": state, **_held(why)}

    def _fold_at_head(self, project: str) -> _Fold:
        """The writer's fold advanced to the stream's head, read only (no lease, no WATCH), while the write lock is held."""
        stream = self._key(project, "events")
        newest = self._writer.xrevrange(stream, count=1)
        head = _text(newest[0][0]) if newest else "0-0"
        fold = self._writer_folds.setdefault(project, _Fold())
        if _order(head) < _order(fold.head):
            fold = self._writer_folds[project] = _Fold()
        fold.advance(self._writer, stream, self._key(project, "payloads"), head, self._on_time)
        return fold

    def _settle(self, journal: PurgeJournal, name: str, item: str, tombstone: str) -> tuple[str, Residue | None]:
        """Drive the disk step of a confirmed purge. Each of the AOF rewrite and the RDB snapshot is complete only when one that
        started after the deletion has finished well: so nothing is counted while one is already running (it may predate the
        deletion); an idle store gets a fresh one, whose target is the counter read while idle plus one. A restarted Redis
        (another run id) starts over, since it may have loaded files that still hold the text. Then the data directory must
        hold nothing but the current files. Returns the state and, while pending after both ran, why."""
        entries = self._entries(journal, name, item)
        if any(entry["phase"] == "completed" for entry in entries):
            return PURGE_COMPLETED, None
        if not any(entry["phase"] == "tombstoned" for entry in entries):
            self._journal(journal, name, item, "tombstoned", stream_id=tombstone)
        self._on_time()
        run_id = _text(self._writer.info("server")["run_id"])
        last = next((entry for entry in reversed(entries) if entry["phase"] == "physical" and entry["run_id"] == run_id), {})
        targets: dict[str, int | None] = {kind: last.get(f"{kind}_target") for kind, *_ in _PERSISTENCE}
        before, done = dict(targets), []
        for kind, counter, busy, status, command in _PERSISTENCE:
            self._on_time()
            info = self._writer.info("persistence")
            target = targets[kind]
            if any(info.get(flag) for flag in busy):
                done.append(False)
                continue
            if target is not None and int(info[counter]) >= target and info.get(status) == "ok":
                done.append(True)
                continue
            targets[kind] = int(info[counter]) + 1
            self._on_time()
            try:
                self._writer.execute_command(*command)
            except ResponseError as exc:
                if "in progress" not in str(exc):  # another Gateway started one just now, after this deletion: it counts
                    raise
            done.append(False)
        if targets != before:
            self._journal(journal, name, item, "physical", run_id=run_id, **{f"{kind}_target": value for kind, value in targets.items()})
        if not all(done):
            return "pending", None
        why = self._residue()
        if why is not None:
            return "pending", why  # both ran, but a file outside the current set may still hold the text
        self._journal(journal, name, item, "completed", run_id=run_id)
        return PURGE_COMPLETED, None

    def _residue(self) -> Residue | None:
        """Why the data directory may still hold deleted text, read after the rewrite and the snapshot have both finished;
        None only when it holds the current snapshot and AOF set alone (Codex CP2 review 1, finding 2)."""
        if self._inventory is None:
            return Residue("file_inventory_unavailable", ())
        self._on_time()
        try:
            return residue(self._inventory(max(1.0, min(10.0, self._remaining()))))
        except InventoryUnavailable:
            return Residue("file_inventory_unavailable", ())

    def _need_journal(self) -> PurgeJournal:
        if self._purge_journal is None:
            raise msc.MemoryRequestError("MEMORY_JOURNAL_UNAVAILABLE", 503)
        return self._purge_journal

    @staticmethod
    def _journal(journal: PurgeJournal, name: str, item: str, phase: str, **facts: Any) -> None:
        try:
            journal.record(name, item, phase, **facts)
        except JournalError as refusal:
            raise msc.MemoryRequestError(refusal.code, 503) from None

    @staticmethod
    def _entries(journal: PurgeJournal, name: str, item: str) -> list[dict[str, Any]]:
        try:
            return journal.entries(name, item)
        except JournalError as refusal:
            raise msc.MemoryRequestError(refusal.code, 503) from None

    def _seal(self, project: str, scope: str, after: str) -> str:
        data = base64.urlsafe_b64encode(after.encode()).decode()
        tag = hmac.new(self._cursor_key, f"{project}\n{scope}\n{data}".encode(), hashlib.sha256).hexdigest()
        return f"{data}.{tag}"

    def _unseal(self, project: str, scope: str, cursor: str) -> str:
        data, _, tag = cursor.partition(".")
        expected = hmac.new(self._cursor_key, f"{project}\n{scope}\n{data}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(tag, expected):
            raise msc.MemoryRequestError("CURSOR_INVALID")
        return base64.urlsafe_b64decode(data.encode()).decode()


class MemoryStoreService:
    """Bounded admission in front of the store: two serving workers and a short queue. A full queue is refused at once.

    The store is checked before it first serves and again after an outage, because the Gateway may start before the container
    is up and must keep serving models meanwhile."""

    @staticmethod
    def _late(deadline: float) -> tuple[int, dict[str, str]] | None:
        """After the deadline every outcome is a timeout, whatever the operation made of the failure: the caller must treat
        anything it sent as uncertain."""
        return (503, msc.error_body("MEMORY_TIMEOUT")) if time.monotonic() >= deadline else None

    def __init__(self, store: MemoryStore, *, verify: Callable[[float], None] | None = None) -> None:
        self._store = store
        self._verify = verify
        self._verified = verify is None
        self._workers = threading.BoundedSemaphore(msc.SERVING_WORKERS)
        self._waiting = threading.BoundedSemaphore(msc.QUEUE_DEPTH)
        self._pages = threading.BoundedSemaphore(ARCHIVE_PAGES)  # Plan 12.16: browse pages holding SQL row locks

    @contextlib.contextmanager
    def held(self, raw_body: bytes, *, deadline: float) -> Iterator[tuple[int, dict[str, Any]]]:
        """The HTTP handler's path. Plan 12.16: an `episodes` page keeps its SQL transaction, row locks and page slot until the
        handler leaves the block, after writing the whole reply or failing to; a refusal before sending is a bounded error
        body. Every other operation is `handle`, whose body is complete before the send."""
        operation = _op_of(raw_body)
        if operation not in _HELD:
            yield self.handle(raw_body, deadline=deadline)
            return
        opener = self._store.episodes if operation == "episodes" else self._store.episode_held
        with contextlib.ExitStack() as held:
            if not self._pages.acquire(blocking=False):
                status, body = 503, msc.error_body("MEMORY_BUSY")
            else:
                held.callback(self._pages.release)
                try:
                    reply = held.enter_context(opener(msc.parse_request(raw_body), deadline=deadline))
                except msc.MemoryRequestError as refusal:
                    status, body = refusal.status, msc.error_body(refusal.code)
                except Exception:  # noqa: BLE001 - any other fault before the send is a stable code
                    status, body = 503, msc.error_body("ARCHIVE_UNAVAILABLE")
                else:
                    status, body = 200, reply
            yield status, body  # the caller writes the reply here; leaving the block rolls back, closes and frees the slot

    def handle(self, raw_body: bytes, *, deadline: float) -> tuple[int, dict[str, Any]]:
        operation = _op_of(raw_body)
        if operation in _HELD:
            with self.held(raw_body, deadline=deadline) as reply:  # no send here: the locks end with the reply
                return reply
        if operation in _ARCHIVE_ONLY:
            return self._archive_only(raw_body, deadline=deadline)
        status, body = self._serve(raw_body, deadline=deadline, split=operation == "episode_status")
        if status == 200 and "_compare" in body:
            return self._archive_compare(body["_compare"], deadline=deadline)
        return status, body

    def _archive_only(self, raw_body: bytes, *, deadline: float) -> tuple[int, dict[str, Any]]:
        """Plan 12.16 (Codex CP2 review, new 2): an operation on the archive's SQL alone takes an archive slot, never one of the
        Redis serving workers, so a stalled Postgres cannot starve retrieval. No slot free is MEMORY_BUSY before any SQL."""
        if not self._pages.acquire(blocking=False):
            return 503, msc.error_body("MEMORY_BUSY")
        try:
            if time.monotonic() >= deadline:
                return 503, msc.error_body("MEMORY_TIMEOUT")
            result = self._store.dispatch(msc.parse_request(raw_body), deadline=deadline)
            return self._late(deadline) or (200, result)
        except msc.MemoryRequestError as refusal:
            return self._late(deadline) or (refusal.status, msc.error_body(refusal.code))
        except Exception:  # noqa: BLE001 - any other fault is a stable code, never a dropped connection
            return self._late(deadline) or (503, msc.error_body("ARCHIVE_UNAVAILABLE"))
        finally:
            self._pages.release()

    def _archive_compare(self, pending: dict[str, Any], *, deadline: float) -> tuple[int, dict[str, Any]]:
        """The status read's SQL half, after its Redis worker was released, under an archive slot; none free is coverage
        unknown (Codex CP2 review, new 2)."""
        if not self._pages.acquire(blocking=False):
            return 200, {"status": "ok", "coverage": "unknown", "checked": len(pending["keys"]), "missing": 0, "empty": False}
        try:
            reply = self._store.episode_compare(pending, deadline=deadline)
        finally:
            self._pages.release()
        return self._late(deadline) or (200, reply)

    def _serve(self, raw_body: bytes, *, deadline: float, split: bool = False) -> tuple[int, dict[str, Any]]:
        if not self._waiting.acquire(blocking=False):
            return 503, msc.error_body("MEMORY_BUSY")
        try:
            if not self._workers.acquire(timeout=max(0.0, deadline - time.monotonic())):
                return 503, msc.error_body("MEMORY_BUSY")
        finally:
            self._waiting.release()
        operation = None
        try:
            if time.monotonic() >= deadline:
                return 503, msc.error_body("MEMORY_TIMEOUT")
            request = msc.parse_request(raw_body)
            operation = request["op"]
            if operation in msc.UNAVAILABLE:  # answered before verification, which would connect and write
                return self._late(deadline) or (501, msc.error_body("MEMORY_OPERATION_UNAVAILABLE"))
            if not self._verified or self._store.suspect:
                if self._verify is None:
                    raise msc.MemoryRequestError("MEMORY_UNAVAILABLE", 503)
                try:
                    self._verify(deadline)
                except MemoryStoreStartupError as refusal:
                    return self._late(deadline) or (503, msc.error_body(refusal.code))
                self._verified = True
            result = self._store.dispatch(request, deadline=deadline, **({"split": True} if split else {}))  # only the status read splits
            if time.monotonic() >= deadline:  # a late answer is not a success
                return 503, msc.error_body("MEMORY_TIMEOUT")
            return 200, result
        except msc.MemoryRequestError as refusal:
            return self._late(deadline) or (refusal.status, msc.error_body(refusal.code))
        except (RedisConnectionError, TimeoutError, OSError) as exc:
            self._verified = self._verify is None  # whatever comes back on this port has to prove itself again
            self._store.connection_lost()  # and nothing cached from before the outage is trusted: it may hold writes Redis lost
            code = "MEMORY_TIMEOUT" if operation == "capabilities" and _request_wait_expired(exc) else "MEMORY_UNAVAILABLE"
            return self._late(deadline) or (503, msc.error_body(code))
        except Exception:  # noqa: BLE001 - a malformed entry or any other fault is a stable code, never a dropped connection
            self._store.forget()
            return self._late(deadline) or (503, msc.error_body("MEMORY_STORAGE_ERROR"))
        finally:
            self._workers.release()


def build_memory_store_service(
    config: MemoryStoreConfig,
    *,
    keyring_backend: Any,
    hmac_key: bytes,
    journal_root: Path | None = None,
    inventory: Callable[[float], Inventory] | None = None,
    archive: Any = None,
) -> MemoryStoreService:
    """The service for the approved configuration. Nothing connects until the first request. A missing password serves a
    stable refusal, so the Agent Panel can say setup is incomplete while models keep working. The purge journal lives under
    `journal_root`, outside the Redis volume; without one (or without a password) purge is refused. A purge's disk step ends
    only once `inventory` (by default, the provisioned container's data directory read through Docker) shows no old file.
    `archive` is the Plan 12.16 episode archive lane over the usage ledger; without one, checkpoints settle with no episode."""
    try:
        password = keyring_backend.get_password(KEYRING_SERVICE, config.credential_name)
    except Exception:  # noqa: BLE001 - any backend failure means the same thing here: no usable credential
        password = None
    endpoint = MemoryStoreEndpoint(config.host, config.port, config.user, password or "", config.resource)
    cursor_key = hashlib.sha256(b"optimus-memory-store-cursor-v1\0" + hmac_key).digest()
    journal = PurgeJournal(journal_root, journal_key(password)) if journal_root is not None and password else None
    store = MemoryStore(
        connect(endpoint),
        connect(endpoint),
        admission_ceiling_mb=config.admission_ceiling_mb,
        cursor_key=cursor_key,
        journal=journal,
        inventory=inventory or docker_inventory(config),
        recovery_key=recovery_key(password) if password else None,
        strength_ranking=config.strength_ranking_enabled,
        archive=archive,
    )

    def verify(deadline: float) -> None:
        if not password:
            raise MemoryStoreStartupError("MEMORY_STORE_CREDENTIAL_MISSING")
        try:
            store.verify(config.resource, deadline=deadline)
        except msc.MemoryRequestError as refusal:
            raise MemoryStoreStartupError(refusal.code) from None

    return MemoryStoreService(store, verify=verify)


class _DeadlineWatchdog(threading.Thread):
    def __init__(self, link: Link) -> None:
        super().__init__()
        deadline = link.deadline
        assert deadline is not None
        self._deadline = deadline
        self._link = link
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        # A timed wait can end early when the platform's wall clock jumps forward.
        while not self._cancelled.wait(max(0.0, self._deadline - time.monotonic())):
            if time.monotonic() >= self._deadline:
                self._link.cut()
                return
