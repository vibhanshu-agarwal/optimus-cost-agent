"""The shared public dependency cache, ``odeps:v1:`` on tool-state Redis (Plan 12.17 Task 2; control K1).

Immutable facts are Central POMs whose bytes matched Central's ``.sha1`` sidecar. They are stored by content
(``odeps:v1:pom:<sha256>``, no expiry) behind an identity pointer (``odeps:v1:ptr:central:<g>:<a>:<v>``) set only if absent,
so a pointer never moves: a different verified body for the same identity is recorded under ``odeps:v1:quarantine:`` and
the original stays served. Content is written before its pointer, and a hit is re-hashed against its key before use, so
a poisoned or damaged value is a miss, never a fact.

A JAR is never stored, only the bounded facts read from bytes that matched its sidecar (Plan 12.18 Task 5):
``odeps:v1:jarptr:central:<g>:<a>:<v>`` holds ``<jar sha256>:<facts sha256>`` and ``odeps:v1:jar:<jar sha256>`` the facts. The JAR
digest in a pointer never changes. Facts that no longer hash to it are a miss and may be rebuilt from the same JAR; a JAR with
another digest quarantines the coordinate for a day, during which nothing is fetched for it.

Refreshable facts (publication lists, Initializr replies, OSV answers) are keyed by kind and the SHA-256 of the exact
query. PyPI stores only validated publication summaries, under a different kind from the old raw pages. Observations keep
the time they were actually observed and expire at their ceiling measured from that time. A hit or a
replay never restarts freshness. Only complete, successful observations are recorded; a failure is never a negative
entry. Indexed and unindexed paths read the same records. The ``oidx:`` and ``omem:`` namespaces are untouched.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from optimus_gateway.tool_state import _fail_closed

PREFIX = "odeps:v1:"
CEILINGS_MS = {
    "publication": 24 * 3_600_000,
    "pypi": 24 * 3_600_000,  # old raw-page records expire under their original lifetime
    "pypi-summary": 24 * 3_600_000,
    "spring": 24 * 3_600_000,
    "osv": 6 * 3_600_000,
}
QUARANTINE_MS = 24 * 3_600_000
_ARCHIVE_POINTER = re.compile(r"([0-9a-f]{64}):([0-9a-f]{64})")


class _CacheClient(Protocol):
    def get(self, name: str, /) -> Any: ...
    def set(self, name: str, value: str, /, *, nx: bool = False, px: int | None = None) -> Any: ...


def _text(value: Any) -> str | None:
    if value is None:
        return None
    return value.decode("ascii") if isinstance(value, bytes) else str(value)


class DependencyCache:
    def __init__(self, *, client: _CacheClient, wall_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
        self._client = client
        self._wall_ms = wall_ms

    @staticmethod
    def _pointer(group: str, artifact: str, version: str) -> str:
        return f"{PREFIX}ptr:central:{group}:{artifact}:{version}"

    def immutable_pom(self, group: str, artifact: str, version: str) -> bytes | None:
        """The verified bytes for this identity, or None. A value that does not hash to its key is a miss."""
        with _fail_closed():
            digest = _text(self._client.get(self._pointer(group, artifact, version)))
            stored = None if digest is None else _text(self._client.get(f"{PREFIX}pom:{digest}"))
        if digest is None or stored is None:
            return None
        try:
            data = base64.b64decode(stored, validate=True)
        except binascii.Error, ValueError:
            return None
        return data if hashlib.sha256(data).hexdigest() == digest else None

    def fill_pom(self, group: str, artifact: str, version: str, data: bytes) -> str:
        """Record checksum-verified bytes. Returns ``filled``, ``present`` (same body) or ``quarantined`` (a different body)."""
        digest = hashlib.sha256(data).hexdigest()
        pointer = self._pointer(group, artifact, version)
        content = f"{PREFIX}pom:{digest}"
        with _fail_closed():
            if not self._client.set(content, base64.b64encode(data).decode("ascii"), nx=True) and not self._intact(content, digest):
                self._client.set(content, base64.b64encode(data).decode("ascii"))
            if self._client.set(pointer, digest, nx=True):
                return "filled"
            current = _text(self._client.get(pointer))
            if current == digest:
                return "present"
            self._client.set(f"{PREFIX}quarantine:central:{group}:{artifact}:{version}:{digest}", "1", px=QUARANTINE_MS)
        return "quarantined"

    def _intact(self, content: str, digest: str) -> bool:
        stored = _text(self._client.get(content))
        try:
            return stored is not None and hashlib.sha256(base64.b64decode(stored, validate=True)).hexdigest() == digest
        except binascii.Error, ValueError:
            return False

    def archive(self, group: str, artifact: str, version: str) -> tuple[str, bytes] | None:
        """``(jar sha256, facts)`` recorded for this identity, or None. Facts that do not hash to the pointer are a miss."""
        with _fail_closed():
            recorded = self._archive_pointer(group, artifact, version)
            stored = None if recorded is None else _text(self._client.get(f"{PREFIX}jar:{recorded[0]}"))
        if recorded is None or stored is None:
            return None
        try:
            facts = base64.b64decode(stored, validate=True)
        except binascii.Error, ValueError:
            return None
        return (recorded[0], facts) if hashlib.sha256(facts).hexdigest() == recorded[1] else None

    def fill_archive(self, group: str, artifact: str, version: str, jar_sha256: str, facts: bytes) -> str:
        """Record facts read from checksum-verified JAR bytes. Returns ``filled``, or ``quarantined`` when the identity already
        names another JAR: the recorded one stays. The same JAR may replace its own facts (damaged, or read by an older reader)."""
        value = f"{jar_sha256}:{hashlib.sha256(facts).hexdigest()}"
        pointer = f"{PREFIX}jarptr:central:{group}:{artifact}:{version}"
        with _fail_closed():
            recorded = self._archive_pointer(group, artifact, version)
            if recorded is None or recorded[0] == jar_sha256:
                self._client.set(f"{PREFIX}jar:{jar_sha256}", base64.b64encode(facts).decode("ascii"))
                if self._client.set(pointer, value, nx=True):
                    return "filled"
                recorded = self._archive_pointer(group, artifact, version)  # one already there: ours, damaged, or a racing writer's
            if recorded is None or recorded[0] == jar_sha256:
                self._client.set(pointer, value)
                return "filled"
            self._client.set(self._archive_quarantine(group, artifact, version), "1", px=QUARANTINE_MS)
        return "quarantined"

    def archive_conflicts(self, group: str, artifact: str, version: str, jar_sha256: str) -> bool:
        """Whether the identity already names another JAR than these verified bytes; it is quarantined then."""
        with _fail_closed():
            recorded = self._archive_pointer(group, artifact, version)
            if recorded is None or recorded[0] == jar_sha256:
                return False
            self._client.set(self._archive_quarantine(group, artifact, version), "1", px=QUARANTINE_MS)
        return True

    def archive_quarantined(self, group: str, artifact: str, version: str) -> bool:
        with _fail_closed():
            return self._client.get(self._archive_quarantine(group, artifact, version)) is not None

    @staticmethod
    def _archive_quarantine(group: str, artifact: str, version: str) -> str:
        return f"{PREFIX}quarantine:jar:central:{group}:{artifact}:{version}"

    def _archive_pointer(self, group: str, artifact: str, version: str) -> tuple[str, str] | None:
        found = _ARCHIVE_POINTER.fullmatch(_text(self._client.get(f"{PREFIX}jarptr:central:{group}:{artifact}:{version}")) or "")
        return None if found is None else (found[1], found[2])

    @staticmethod
    def _observation_key(kind: str, query: bytes) -> str:
        if kind not in CEILINGS_MS:
            raise ValueError("unknown observation kind")
        return f"{PREFIX}obs:{kind}:{hashlib.sha256(query).hexdigest()}"

    def observation(self, kind: str, query: bytes, *, max_body_bytes: int | None = None) -> tuple[int, bytes] | None:
        """``(observed_ms, body)`` while still within its ceiling, or None."""
        with _fail_closed():
            stored = self._client.get(self._observation_key(kind, query))
        if not isinstance(stored, bytes | str):
            return None
        # Check the base64 envelope before decoding and parsing an oversized cache value.
        if max_body_bytes is not None and len(stored) > 4 * ((max_body_bytes + 2) // 3) + 128:
            return None
        try:
            record = json.loads(stored)
            observed, body = record["observed_ms"], base64.b64decode(record["body"], validate=True)
        except ValueError, KeyError, TypeError, RecursionError, binascii.Error:
            return None
        now = self._wall_ms()
        if not isinstance(observed, int) or isinstance(observed, bool) or now - observed >= CEILINGS_MS[kind]:
            return None
        if max_body_bytes is not None and (len(body) > max_body_bytes or observed > now):
            return None
        return observed, body

    def record_observation(self, kind: str, query: bytes, body: bytes, observed_ms: int) -> None:
        """Record a complete observation, expiring at its ceiling from when it was observed (nothing if already stale)."""
        remaining = CEILINGS_MS[kind] - (self._wall_ms() - observed_ms)
        if remaining <= 0:
            return
        value = json.dumps({"observed_ms": observed_ms, "body": base64.b64encode(body).decode("ascii")}, separators=(",", ":"))
        with _fail_closed():
            self._client.set(self._observation_key(kind, query), value, px=remaining)


class InMemoryCacheClient:
    """Unit-test double for the two Redis commands the cache uses. Never a live backend."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expiry_ms: dict[str, int] = {}
        self._lock = threading.Lock()

    def get(self, name: str, /) -> str | None:
        return self.values.get(name)

    def set(self, name: str, value: str, /, *, nx: bool = False, px: int | None = None) -> bool:
        with self._lock:
            if nx and name in self.values:
                return False
            self.values[name] = value
            if px is not None:
                self.expiry_ms[name] = px
            return True
