"""Plan 12.16 (M6): the Gateway's lane into the plaintext task-history archive (migration 003, in the usage ledger).

A checkpoint's checked episode is queued here only after Redis confirmed that checkpoint, so archive refusal or SQL loss never
costs the ordinary checkpoint, and Redis keeps progressing while SQL is down. The lane is bounded and runs on its own thread
and connections, apart from ordinary serving. Nothing is backfilled: a checkpoint whose episode was lost between Redis
confirmation and the SQL insert stays missing, and the archive status read reports recent coverage as partial.
"""

from __future__ import annotations

import collections
import hashlib
import json
import logging
import threading
from typing import Any, Final

MAX_QUEUE: Final = 64
_LOG = logging.getLogger(__name__)


def episode_id(project: str, session: str, sequence: int) -> str:
    """The stable opaque ID of one episode key, scoped to its project: a replay names the same row."""
    return "ep-" + hashlib.sha256(f"omem/episode/v1\0{project}\0{session}\0{sequence}".encode()).hexdigest()[:16]


def canonical(episode: dict[str, Any]) -> str:
    return json.dumps(episode, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


class EpisodeArchive:
    """One Gateway's archive lane over its usage store. `submit` never blocks the checkpoint that queued it."""

    def __init__(self, store: Any, *, capacity: int = MAX_QUEUE) -> None:
        self._store = store
        self._capacity = capacity
        self._lock = threading.Lock()
        self._queue: collections.deque[tuple[str, str, int, dict[str, Any]]] = collections.deque()
        self._worker: threading.Thread | None = None
        self._idle = threading.Event()
        self._idle.set()
        self.results: collections.Counter[str] = collections.Counter()  # inserted, replayed, purged, conflict, failed, dropped

    def submit(self, project: str, session: str, sequence: int, episode: dict[str, Any]) -> str:
        """Queue one confirmed checkpoint's episode: "queued", or "busy" when the lane is full (the episode is dropped and the
        status read shows the key missing)."""
        with self._lock:
            if len(self._queue) >= self._capacity:
                self.results["dropped"] += 1
                _LOG.warning("Memory episode archive lane is full; one episode was not archived")
                return "busy"
            self._queue.append((project, session, sequence, episode))
            self._idle.clear()
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._drain, name="memory-episode-archive", daemon=True)
                self._worker.start()
        return "queued"

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._queue:
                    self._worker = None
                    self._idle.set()
                    return
                job = self._queue.popleft()
            self.results[self.write(*job)] += 1

    def write(self, project: str, session: str, sequence: int, episode: dict[str, Any]) -> str:
        """Archive one episode now; the outcome name, "failed" when SQL is unavailable or refused. Never raises."""
        from optimus_gateway.usage_store import StoreError

        summary = canonical(episode)
        try:
            outcome = str(
                self._store.record_episode(
                    project,
                    session,
                    sequence,
                    episode_id(project, session, sequence),
                    summary,
                    hashlib.sha256(summary.encode("ascii")).hexdigest(),
                )
            )
        except StoreError as exc:
            _LOG.warning("Memory episode archive write failed (%s); the checkpoint stands without its episode", exc.code)
            return "failed"
        except Exception as exc:  # noqa: BLE001 - the lane never stops on one bad write
            _LOG.warning("Memory episode archive write failed (%s); the checkpoint stands without its episode", type(exc).__name__)
            return "failed"
        if outcome == "conflict":
            _LOG.warning("Memory episode archive refused different bytes for an archived checkpoint")
        return outcome

    def idle(self) -> bool:
        """Whether nothing is queued or being written: a key still in the lane is not yet missing."""
        return self._idle.is_set()

    def wait_idle(self, timeout: float) -> bool:
        """For tests and shutdown: whether the lane drained within `timeout` seconds."""
        return self._idle.wait(timeout)

    # The serving calls below run on a request's worker, so each is bounded by that request's `deadline` (time.monotonic).

    def compare(
        self, project: str, keys: list[tuple[str, int]], *, deadline: float | None = None
    ) -> tuple[frozenset[tuple[str, int]], bool]:
        """The status read's one SQL snapshot (`UsageStore.episode_keys`). ``StoreError`` when SQL is unavailable."""
        return self._store.episode_keys(project, keys, deadline=deadline)  # type: ignore[no-any-return]

    def page(self, project: str, after: Any, limit: int, *, deadline: float | None = None) -> Any:
        """A context manager over one browse page whose row locks last until the block is left (`UsageStore.episode_page`)."""
        return self._store.episode_page(project, after, limit, deadline=deadline)

    def row(self, project: str, episode: str, *, deadline: float | None = None) -> tuple[str, Any]:
        """One episode for a purge confirmation, and the ledger instance (`UsageStore.episode_row`)."""
        return self._store.episode_row(project, episode, deadline=deadline)  # type: ignore[no-any-return]

    def row_held(self, project: str, episode: str, *, deadline: float | None = None) -> Any:
        """A context manager over one episode's confirmation read, its row lock held until the block is left."""
        return self._store.episode_row_held(project, episode, deadline=deadline)

    def purge(self, project: str, episode: str, digest: str, ledger: str, action: str, *, deadline: float | None = None) -> dict[str, str]:
        """The confirmed direct purge (`UsageStore.purge_episode`); its own connection, apart from the write lane."""
        return self._store.purge_episode(project, episode, digest, ledger, action, deadline=deadline)  # type: ignore[no-any-return]
