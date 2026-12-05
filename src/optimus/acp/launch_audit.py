"""Append-only, value-safe launch authorization audit.

Plan 9.96, Task 5 Step 6: Before any child/network startup, append one
LaunchAuditEvent under the workspace-local runtime root with timestamp,
workspace digest, launch/session/approval metadata, registry/policy
versions, setting names/tiers/source classes, display-safe non-secret
decisions, monotonic dispositions, unknown/internal rejection names,
child-propagation decisions, diagnostic-grant state, sanitizer rule counts,
and final value-free reason code. Audit path, permission, serialization,
sanitization, or append failure stops startup; there is no raw fallback.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Literal, Mapping

from optimus.acp.operator_paths import WorkspaceRuntimeRootError, require_workspace_runtime_root
from optimus_file_lock import FileLock, LockBusy
from optimus_security.sanitization import sanitize_for_persistence

_AUDIT_FILENAME = "launch-audit.ndjson"
_LOCK_WAIT_SECONDS = 2.0
_LOCK_BUSY_DETAIL = "another launch holds the audit lock"
_ATTEMPT_SUMMARY_KEYS = (
    "phase",
    "probe",
    "attempt",
    "classification",
    "disposition",
    "exception_type",
    "errno",
    "winerror",
    "return_code",
    "duration_ms",
)


class LaunchAuditError(ValueError):
    """Raised when the audit append fails. Startup must stop; no raw fallback."""

    def __init__(self, *, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    @property
    def operator_hint(self) -> str:
        if self.code == "AUDIT_TAIL_INCOMPLETE":
            return " Have the operator authorize offline launch-audit recovery."
        if self.code == "AUDIT_APPEND_FAILED" and self.detail == _LOCK_BUSY_DETAIL:
            return " Another launch holds the audit lock."
        return ""


@dataclass(frozen=True)
class LaunchAuditEvent:
    """One value-safe record of a launch authorization decision."""

    timestamp: datetime
    workspace_digest: str
    launch_session_id: str
    approval_id: str | None
    approval_mode: str | None
    registry_version: str
    policy_version: str
    setting_decisions: tuple[dict[str, str], ...]
    monotonic_dispositions: tuple[dict[str, str], ...]
    rejected_names: tuple[str, ...]
    child_propagation_decisions: dict[str, tuple[str, ...]]
    diagnostic_grant_state: str
    sanitizer_rule_counts: dict[str, int] = field(default_factory=dict)
    final_reason_code: str = "AUTHORIZED"
    event_type: Literal["authorization", "approval_migration", "workspace_revalidation_failure"] = "authorization"
    workspace_identity_disposition: str = "equal"
    workspace_identity_attempts: tuple[dict[str, object], ...] = ()
    approval_migration_disposition: str = "none"
    inherited_trust: str | None = None


def _audit_path(runtime_root: Path) -> Path:
    return runtime_root / _AUDIT_FILENAME


def append_launch_audit_event(event: LaunchAuditEvent, *, runtime_root: Path) -> None:
    """Append one audit event under the workspace-local runtime root.

    Opens with append semantics and restrictive current-user permissions.
    Sanitizes the payload through the shared sanitizer before writing (a
    defense-in-depth last line, matching debug_trace.acp_debug_log's
    unconditional-redaction pattern) even though every field here is
    value-free by construction. Any path, permission, serialization, or
    append failure raises LaunchAuditError — callers MUST treat this as
    fatal and stop startup; there is no raw fallback write.
    """
    try:
        require_workspace_runtime_root(runtime_root)
        if runtime_root.is_junction():
            raise WorkspaceRuntimeRootError(code="RUNTIME_ROOT_UNSAFE")
    except WorkspaceRuntimeRootError as exc:
        raise LaunchAuditError(code="AUDIT_DIR_UNAVAILABLE", detail="runtime root is unavailable") from exc

    path = _audit_path(runtime_root)

    try:
        payload = _serialize_event(event)
    except (TypeError, ValueError) as exc:
        raise LaunchAuditError(code="AUDIT_SERIALIZATION_FAILED") from exc

    # Sanitize only the fields that carry free-text risk (names supplied by
    # the launch-classification loop) as a last line of defense — matching
    # debug_trace.acp_debug_log's pattern of unconditionally redacting
    # free-form content. Structured metadata fields (rule-count dict KEYS
    # like "exact_secret_replacement" are rule identifiers, not secrets) are
    # left untouched so the blanket dict-key heuristic doesn't misfire on
    # this module's own vocabulary and corrupt otherwise value-free counts.
    payload["rejected_names"] = sanitize_for_persistence(payload["rejected_names"], known_secrets=()).value
    payload["setting_decisions"] = sanitize_for_persistence(payload["setting_decisions"], known_secrets=()).value
    # Sanitize rule-count VALUES (not keys — rule identifiers like
    # "exact_secret_replacement" are the plan's own vocabulary, not
    # secrets). Any non-int value routes through the sanitizer's
    # unsupported-object type-metadata path instead of json.dumps failing
    # the whole audit event over one malformed count.
    payload["sanitizer_rule_counts"] = {
        key: value if isinstance(value, int) else sanitize_for_persistence(value, known_secrets=()).value
        for key, value in payload["sanitizer_rule_counts"].items()
    }
    payload["workspace_identity_attempts"] = [
        sanitize_for_persistence(attempt, known_secrets=()).value for attempt in payload["workspace_identity_attempts"]
    ]

    try:
        line = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    except Exception as exc:
        # json.dumps has no `default=` fallback here deliberately: `default=str`
        # would call str()/repr() on an unsupported object, and a hostile or
        # buggy __repr__ can raise an arbitrary exception (proven empirically —
        # a __repr__ that raises RuntimeError propagates straight through
        # json's C encoder). Catching Exception broadly (not just TypeError/
        # ValueError) ensures ANY such failure fails closed as
        # AUDIT_SERIALIZATION_FAILED rather than crashing the caller with an
        # unrelated exception type or silently falling back to a raw write.
        raise LaunchAuditError(code="AUDIT_SERIALIZATION_FAILED") from exc

    try:
        _append_with_restrictive_permissions(path, line + "\n")
    except OSError as exc:
        raise LaunchAuditError(code="AUDIT_APPEND_FAILED", detail="cannot write audit event") from exc


def _bounded_attempt_summary(attempt: Mapping[str, object]) -> dict[str, object]:
    bounded: dict[str, object] = {}
    for key in _ATTEMPT_SUMMARY_KEYS:
        if key not in attempt:
            continue
        value = attempt[key]
        if value is None or isinstance(value, (str, int)):
            bounded[key] = value
    return bounded


def _serialize_event(event: LaunchAuditEvent) -> dict[str, Any]:
    return {
        "timestamp": event.timestamp.isoformat(),
        "workspace_digest": event.workspace_digest,
        "launch_session_id": event.launch_session_id,
        "approval_id": event.approval_id,
        "approval_mode": event.approval_mode,
        "registry_version": event.registry_version,
        "policy_version": event.policy_version,
        "setting_decisions": list(event.setting_decisions),
        "monotonic_dispositions": list(event.monotonic_dispositions),
        "rejected_names": list(event.rejected_names),
        "child_propagation_decisions": {k: list(v) for k, v in event.child_propagation_decisions.items()},
        "diagnostic_grant_state": event.diagnostic_grant_state,
        "sanitizer_rule_counts": dict(event.sanitizer_rule_counts),
        "final_reason_code": event.final_reason_code,
        "event_type": event.event_type,
        "workspace_identity_disposition": event.workspace_identity_disposition,
        "workspace_identity_attempts": [_bounded_attempt_summary(attempt) for attempt in event.workspace_identity_attempts],
        "approval_migration_disposition": event.approval_migration_disposition,
        "inherited_trust": event.inherited_trust,
    }


def _open_private_append(path: str | Path, flags: int) -> int:
    path = Path(path)
    try:
        existing = path.lstat()
    except FileNotFoundError:
        pass
    else:
        _require_regular_file(existing)

    # Windows inherits the workspace ACL. The mode applies to new POSIX files.
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, stat.S_IRUSR | stat.S_IWUSR)
    try:
        opened = os.fstat(fd)
        _require_regular_file(opened)
        if not os.path.samestat(opened, path.lstat()):
            raise OSError("audit path changed during open")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _require_regular_file(metadata: os.stat_result) -> None:
    reparse_point = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISREG(metadata.st_mode) or reparse_point or metadata.st_nlink != 1:
        raise OSError("audit path is not a regular, unredirected file")


def _rollback_incomplete_event(fd: int, start: int, event: bytes) -> None:
    # The sidecar lock covers the original EOF, the write and the read-back proof.
    end = os.lseek(fd, 0, os.SEEK_END)
    appended_size = end - start
    if 0 < appended_size < len(event):
        os.lseek(fd, start, os.SEEK_SET)
        if os.read(fd, appended_size) == event[:appended_size]:
            os.ftruncate(fd, start)


@contextmanager
def _release_after_use(release: Callable[[], None]) -> Iterator[None]:
    """Preserve a primary failure while still reporting cleanup failures on success."""
    try:
        yield
    except BaseException:
        with suppress(OSError):
            release()
        raise
    else:
        release()


def _append_with_restrictive_permissions(path: Path, text: str) -> None:
    """Append one complete event under the persistent per-workspace sidecar lock."""
    event = text.encode("utf-8")
    lock = FileLock(path.with_name(f"{path.name}.lock"), create_parent=False, opener=_open_private_append)
    try:
        lock.acquire(wait=_LOCK_WAIT_SECONDS)
    except LockBusy as exc:
        raise LaunchAuditError(code="AUDIT_APPEND_FAILED", detail=_LOCK_BUSY_DETAIL) from exc

    with _release_after_use(lock.release):
        fd = _open_private_append(path, os.O_RDWR | os.O_APPEND | os.O_CREAT)
        with _release_after_use(lambda: os.close(fd)):
            start = os.lseek(fd, 0, os.SEEK_END)
            if start:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    raise LaunchAuditError(code="AUDIT_TAIL_INCOMPLETE")
            remaining = memoryview(event)
            try:
                while remaining:
                    written = os.write(fd, remaining)
                    if not 0 < written <= len(remaining):
                        raise OSError("invalid audit write progress")
                    remaining = remaining[written:]
            except OSError:
                # An unproven tail or a failed repair must survive for offline recovery.
                with suppress(OSError):
                    _rollback_incomplete_event(fd, start, event)
                raise


def seek_to_audit_record_boundary(stream: BinaryIO, *, offset: int) -> None:
    """Position an open audit stream at a valid capture boundary."""
    end = stream.seek(0, os.SEEK_END)
    if not 0 <= offset <= end:
        raise ValueError("launch audit offset outside the file")
    if offset == 0:
        stream.seek(0)
        return
    stream.seek(offset - 1)
    if stream.read(1) != b"\n":
        raise ValueError("launch audit offset is not at a record boundary")
