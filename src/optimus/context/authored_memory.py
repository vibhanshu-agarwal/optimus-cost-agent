"""The host's side of the memory store route (Plan 12.11; ADR-042): `POST /v1/context/memory` through the host's own Gateway URL
and key, so the attach identity binds this traffic too. Engine contracts in and out; the Gateway owns Redis and its secret.

Only the Gate's drafts are appended. A change's idempotency key is derived from the candidate and the version it was decided
against, so a retry of the same decision replays the first result and a decision taken on a moved head is a new change.
"""

from __future__ import annotations

import contextlib
import json
import threading
import weakref
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any, Final

from context_engine.memory_contracts import (
    CheckpointResult,
    ContinuationCheckpoint,
    MemoryCandidate,
    MemoryCommitResult,
    StoredCheckpoint,
    StoredEvent,
)
from context_engine.memory_gate import EventDraft
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.memory_extraction import ExistingItem, digest
from optimus.usage.savings_report import ReportTransportError, gateway_post
from optimus_security import memory_store_contract as msc

LEASE_TTL_MS = 30_000  # one job's writes; released when the job ends


class MemoryStoreUnavailable(Exception):
    """The store cannot answer now (outage, timeout, verification). Whatever was sent is uncertain until a retry reconciles it."""


class MemoryStoreRefused(Exception):
    """The store answered no; `code` is its stable reason (LEASE_HELD, VERSION_CONFLICT, MEMORY_NOT_ADMITTING, ...)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# Plan 12.16 (Codex CP2 resume #2, major 1): the Gateway hands the same owner a new token on every acquire, which fences out that
# owner's earlier holder. A session's writers (checkpoints, admissions, outcomes, commands) share the owner from different
# threads, so their lease scopes are serialized here, per project and owner; a nested scope on the same thread is unchanged.
LEASE_WAIT_SECONDS: Final = 10.0
# weak values (Codex CP2 resume #3): a lock lives while a writer holds or waits on it, so ended sessions leave nothing behind
_LEASE_LOCKS: weakref.WeakValueDictionary[tuple[str, str], Any] = weakref.WeakValueDictionary()
_LEASE_LOCKS_GUARD = threading.Lock()


def _lease_lock(project: str, owner: str) -> Any:
    with _LEASE_LOCKS_GUARD:
        lock = _LEASE_LOCKS.get((project, owner))
        if lock is None:
            lock = _LEASE_LOCKS[(project, owner)] = threading.RLock()
        return lock


class GatewayMemoryStore:
    def __init__(
        self,
        settings: OptimusGatewaySettings,
        *,
        project: str,
        owner: str,
        post: Callable[..., Callable[[bytes], tuple[int, Any]]] = gateway_post,
    ) -> None:
        self.project = project
        self._owner = owner
        self._post = post(settings, timeout=msc.DEADLINE_SECONDS + 2.0, path=msc.PATH)
        # Plan 12.11 recovery: `guard` says the project needs recovery (no write may land first); `written` hears of each
        # confirmed change, so the recovery copy knows it is dirty and what a withdrawal retires.
        self.guard: Callable[..., bool] | None = None
        self.written: Callable[[str, str], None] | None = None
        self.duplicate_retired: Callable[[str, int, str], None] | None = None

    def call(self, op: str, **fields: Any) -> dict[str, Any]:
        body = json.dumps({"op": op, **fields}, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        try:
            status, reply = self._post(body)
        except (ReportTransportError, OSError) as exc:
            raise MemoryStoreUnavailable("the memory route cannot be reached") from exc
        if status == 200 and isinstance(reply, Mapping):
            return dict(reply)
        code = reply.get("error") if isinstance(reply, Mapping) else None
        if status in {502, 503, 504} or code is None:
            raise MemoryStoreUnavailable(str(code or f"status {status}"))
        raise MemoryStoreRefused(str(code))

    @contextlib.contextmanager
    def lease(self, *, guarded: bool = True) -> Iterator[int]:
        """The project's write lease for one job, released afterwards. Another session's lease is a refusal, not a wait. A
        project that needs recovery takes no write but the restore (`guarded=False`)."""
        if guarded and self.guard is not None and self.guard():
            raise MemoryStoreRefused("RECOVERY_REQUIRED")
        scope = _lease_lock(self.project, self._owner)
        if not scope.acquire(timeout=LEASE_WAIT_SECONDS):  # this host's other writer still holds the lease: a refusal, as for another
            raise MemoryStoreRefused("LEASE_HELD")
        try:
            token = int(self.call("lease", project=self.project, owner=self._owner, action="acquire", ttl_ms=LEASE_TTL_MS)["token"])
        except BaseException:
            scope.release()
            raise
        try:
            # asked again now, under the lease: a store emptied since the cached answer takes no write (Codex CP3 review 1, finding 4)
            if guarded and self.guard is not None and self.guard(fresh=True):
                raise MemoryStoreRefused("RECOVERY_REQUIRED")
            yield token
        finally:
            try:
                with contextlib.suppress(MemoryStoreUnavailable, MemoryStoreRefused):  # an expired lease ends by itself
                    self.call("lease", project=self.project, owner=self._owner, action="release", token=token)
            finally:
                scope.release()

    def renew(self, token: int) -> None:
        """Keep this job's lease for another `LEASE_TTL_MS` (a long import); a lost lease is refused, never retaken."""
        self.call("lease", project=self.project, owner=self._owner, action="renew", ttl_ms=LEASE_TTL_MS, token=token)

    def append(self, token: int, candidate: MemoryCandidate, draft: EventDraft) -> MemoryCommitResult:
        key = digest(f"{candidate.idempotency_key}\0{draft.item}\0{draft.expected_version}")
        event = {
            "event_id": f"e-{key[:24]}",
            "item": draft.item,
            "version": draft.expected_version + 1,
            "action": draft.action,
            "trust": draft.trust,
            "status": draft.status,
            "kind": draft.kind,
            "scope": draft.scope,
            "title": draft.title,
            "statement": draft.statement,
            "anchors": list(draft.anchors),
            "lineage": list(draft.lineage),
            "valid_from_ms": 0,
            "valid_until_ms": 0,
        }
        reply = self.call(
            "append", project=self.project, token=token, expected_version=draft.expected_version, idempotency_key=key, event=event
        )
        result = MemoryCommitResult(reply["event_id"], reply["item"], reply["version"], reply["durable_state"], reply["projection_state"])
        self._heard(draft.action, result.item, result.durable_state)
        return result

    def supersede(self, token: int, draft: EventDraft) -> MemoryCommitResult:
        """Plan 12.16: the Gate's supersede_duplicate draft. Its key binds the loser's version and the keeper reference, so a
        replay can only repeat this exact decision; the store checks both items again under its fence."""
        key = digest(f"plan12-memory-supersede/v1\0{draft.item}\0{draft.expected_version}\0{draft.lineage[0]}")
        event = {
            "event_id": f"e-{key[:24]}",
            "item": draft.item,
            "version": draft.expected_version + 1,
            "action": draft.action,
            "trust": draft.trust,
            "status": draft.status,
            "kind": draft.kind,
            "scope": draft.scope,
            "title": "",
            "statement": "",
            "anchors": [],
            "lineage": list(draft.lineage),
            "valid_from_ms": 0,
            "valid_until_ms": 0,
        }
        reply = self.call(
            "append", project=self.project, token=token, expected_version=draft.expected_version, idempotency_key=key, event=event
        )
        result = MemoryCommitResult(reply["event_id"], reply["item"], reply["version"], reply["durable_state"], reply["projection_state"])
        self._heard(draft.action, result.item, result.durable_state, supersession=draft)
        return result

    def _heard(self, action: str, item: str, durable_state: str, *, supersession: EventDraft | None = None) -> None:
        if durable_state != "confirmed":
            return
        with contextlib.suppress(Exception):  # the copy's bookkeeping never fails a confirmed change
            if supersession is not None and self.duplicate_retired is not None:
                self.duplicate_retired(item, supersession.expected_version, supersession.lineage[0])
            elif self.written is not None:
                self.written(action, item)

    def read(self, item: str) -> StoredEvent | None:
        record = self.call("read", project=self.project, item=item)["item"]
        return None if record is None else StoredEvent.from_record(self.project, record)

    def items(self, scope: str, *, limit: int, cursor: str | None = None) -> tuple[list[StoredEvent], str | None]:
        """One page of every confirmed item in a scope (live, off, withdrawn and purged), for `/memory`."""
        rows, after, _watermark = self.page(scope, limit=limit, cursor=cursor)
        return rows, after

    def page(self, scope: str, *, limit: int, cursor: str | None = None) -> tuple[list[StoredEvent], str | None, str]:
        """`items`, with the confirmed stream position the Gateway answered from (#514)."""
        reply = self.call("list", project=self.project, scope=scope, limit=limit, **({"cursor": cursor} if cursor else {}))
        return [StoredEvent.from_record(self.project, record) for record in reply["items"]], reply["cursor"], str(reply["watermark"])

    def page_at(self, scope: str, *, limit: int, cursor: str | None = None) -> tuple[list[StoredEvent], str | None, str, str | None]:
        """`page`, plus the stream's restore epoch the page was answered from (Plan 12.16, Codex CP1 finding 1)."""
        reply = self.call("list", project=self.project, scope=scope, limit=limit, **({"cursor": cursor} if cursor else {}))
        return (
            [StoredEvent.from_record(self.project, record) for record in reply["items"]],
            reply["cursor"],
            str(reply["watermark"]),
            None if "epoch" not in reply else str(reply["epoch"]),
        )

    def history(self, item: str, *, limit: int, before: int | None = None) -> tuple[list[dict[str, Any]], bool]:
        """One page of an item's versions, newest first, and whether older ones remain (Q4)."""
        reply = self.call("history", project=self.project, item=item, limit=limit, **({"before": before} if before else {}))
        return list(reply["versions"]), bool(reply["more"])

    def checkpoint(self, token: int, point: ContinuationCheckpoint, *, episode: dict[str, Any] | None = None) -> CheckpointResult:
        """One settled turn's continuation checkpoint, under the project's lease; a retry of the same one replays it. `episode`
        (Plan 12.16) is the turn's checked summary for the plaintext task archive; the Gateway keeps it out of Redis."""
        reply = self.call(
            "checkpoint",
            project=self.project,
            token=token,
            checkpoint=point.to_record(),
            **({"episode": episode} if episode is not None else {}),
        )
        return CheckpointResult(
            reply["session"],
            reply["sequence"],
            reply["stream_id"],
            reply["durable_state"],
            reply["projection_state"],
            bool(reply.get("replayed", False)),
        )

    def checkpoints(self, *, limit: int, branch: str | None = None, worktree: str | None = None) -> list[StoredCheckpoint]:
        """The project's newest confirmed checkpoints, newest first: all of them, or one branch's, or one branch and worktree's."""
        scope = {**({"branch": branch} if branch is not None else {}), **({"worktree": worktree} if worktree is not None else {})}
        reply = self.call("checkpoints", project=self.project, limit=limit, **scope)
        return [StoredCheckpoint.from_record(self.project, record) for record in reply["checkpoints"]]

    def purge(self, token: int, item: str, key: str) -> dict[str, Any]:
        reply = self.call("purge", project=self.project, token=token, item=item, idempotency_key=key)
        self._heard("tombstone", item, str(reply.get("durable_state")))
        return reply

    def purge_status(self, item: str) -> dict[str, Any]:
        return self.call("purge_status", project=self.project, item=item)

    def episode_status(self) -> dict[str, Any]:
        """Plan 12.16: the plaintext archive's recent coverage (`unavailable`, `unknown`, `partial` or `recent`)."""
        return self.call("episode_status", project=self.project)

    def episodes(self, cursor: str | None = None) -> dict[str, Any]:
        """Plan 12.16 `/memory episodes`: one page of this project's live archived episodes, newest first."""
        return self.call("episodes", project=self.project, **({"cursor": cursor} if cursor else {}))

    def episode(self, episode_id: str) -> dict[str, Any]:
        """Plan 12.16: one episode of this project with the live row digest and ledger instance a purge binds."""
        return self.call("episode", project=self.project, episode_id=episode_id)

    def purge_episode(self, episode_id: str, digest: str, ledger: str, action: str) -> dict[str, Any]:
        """Plan 12.16: the user's confirmed purge of one episode of this project."""
        return self.call("episode_purge", project=self.project, episode_id=episode_id, digest=digest, ledger=ledger, action=action)

    def capabilities(self) -> dict[str, Any]:
        return self.call("capabilities")

    def record_outcome(self, token: int, outcome: Any) -> bool:
        """Plan 12.16: one verified outcome (`memory_learning.Outcome`) under the project's lease. True only once the store
        confirmed it on disk; a stale version raises MemoryStoreRefused("OUTCOME_STALE")."""
        reply = self.call(
            "record_outcome",
            project=self.project,
            token=token,
            item=outcome.item,
            version=outcome.version,
            run_id=outcome.run_id,
            verdict=outcome.verdict,
            settled_at_ms=outcome.settled_at_ms,
            stream_id=outcome.stream_id,
            credit=outcome.credit,
            epoch=outcome.epoch,
        )
        return reply.get("durable_state") == "confirmed"

    def outcomes(self, items: Sequence[str]) -> dict[str, Any]:
        """Plan 12.16: the outcome evidence of up to one page of items at their current versions, proven on disk by the store.
        Raises MemoryStoreUnavailable without that proof: the caller keeps the baseline order."""
        return dict(self.call("outcomes", project=self.project, items=list(items))["outcomes"])

    def outcomes_at(self, items: Sequence[str]) -> tuple[dict[str, Any], dict[str, tuple[int, str]], str, bool]:
        """The same proven read, plus each requested active agent item's current (version, stream position), the stream's
        restore epoch (Codex CP1 finding 4) and whether this Gateway ranks by strength now (Codex CP3 review, new 3)."""
        reply = self.call("outcomes", project=self.project, items=list(items))
        return (
            dict(reply["outcomes"]),
            {item: (int(at[0]), str(at[1])) for item, at in reply["current"].items()},
            str(reply["epoch"]),
            reply.get("strength_ranking") is True,
        )

    def user_items(self, scope: str, *, limit: int) -> list[ExistingItem]:
        """Live user-authored items in one scope, for a retraction to name; at most `limit`, never the payloads."""
        found: list[ExistingItem] = []
        cursor: str | None = None
        while len(found) < limit:
            reply = self.call("list", project=self.project, scope=scope, limit=msc.MAX_LIST, **({"cursor": cursor} if cursor else {}))
            found += [
                ExistingItem(record["item"], record["title"])
                for record in reply["items"]
                if record["trust"] == "user-authored" and record["status"] in ("active", "reverify")
            ]
            cursor = reply["cursor"]
            if cursor is None:
                break
        return found[:limit]
