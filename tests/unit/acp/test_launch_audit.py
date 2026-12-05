"""Tests for the append-only, value-safe launch authorization audit.

Plan 9.96, Task 5 Step 6: Every launch decision appends the complete
value-safe audit schema before child startup, and audit failure is fatal
(no raw fallback).
"""

from __future__ import annotations

import inspect
import json
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

import optimus.acp.launch_audit as launch_audit
from optimus.acp.launch_audit import (
    LaunchAuditError,
    LaunchAuditEvent,
    append_launch_audit_event,
)
from optimus_file_lock import FileLock
from tests.support import child_keyring


def _sample_event(**overrides: object) -> LaunchAuditEvent:
    defaults: dict[str, object] = {
        "timestamp": datetime.now(timezone.utc),
        "workspace_digest": "a" * 64,
        "launch_session_id": "sess_test123",
        "approval_id": "appr_abc123",
        "approval_mode": "durable",
        "registry_version": "P9.96-v1",
        "policy_version": "P9.96-v1",
        "setting_decisions": ({"name": "OPTIMUS_GATEWAY_URL", "tier": "security", "source_class": "inherited", "decision": "approved"},),
        "monotonic_dispositions": ({"name": "OPTIMUS_LIVE_MAX_COST_USD", "disposition": "tightened"},),
        "rejected_names": (),
        "child_propagation_decisions": {"agent_child": ("OPTIMUS_GATEWAY_URL",), "gateway_child": ()},
        "diagnostic_grant_state": "none",
        "sanitizer_rule_counts": {},
        "final_reason_code": "AUTHORIZED",
    }
    defaults.update(overrides)
    return LaunchAuditEvent(**defaults)  # type: ignore[arg-type]


def test_launch_audit_docs_describe_workspace_local_runtime_root() -> None:
    assert "workspace-local runtime root" in (launch_audit.__doc__ or "")
    function_doc = inspect.getdoc(launch_audit.append_launch_audit_event) or ""
    assert "workspace-local runtime root" in function_doc
    assert "trusted external runtime root" not in (launch_audit.__doc__ or "")
    assert "trusted external runtime root" not in function_doc


class TestAuditAppend:
    """Basic append-only behavior."""

    def test_append_creates_file(self, tmp_path: Path) -> None:
        event = _sample_event()
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        assert audit_file.exists()

    def test_append_writes_valid_json_line(self, tmp_path: Path) -> None:
        event = _sample_event()
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        line = audit_file.read_text(encoding="utf-8").strip()
        parsed = json.loads(line)
        assert parsed["workspace_digest"] == "a" * 64
        assert parsed["approval_id"] == "appr_abc123"
        assert parsed["final_reason_code"] == "AUTHORIZED"

    def test_multiple_appends_produce_multiple_lines(self, tmp_path: Path) -> None:
        append_launch_audit_event(_sample_event(launch_session_id="sess_1"), runtime_root=tmp_path)
        append_launch_audit_event(_sample_event(launch_session_id="sess_2"), runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        lines = audit_file.read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["launch_session_id"] == "sess_1"
        assert json.loads(lines[1])["launch_session_id"] == "sess_2"

    def test_missing_runtime_root_fails_without_creating_it(self, tmp_path: Path) -> None:
        runtime_root = tmp_path / "missing-runtime-root"

        with pytest.raises(LaunchAuditError, match="AUDIT_DIR_UNAVAILABLE"):
            append_launch_audit_event(_sample_event(), runtime_root=runtime_root)

        assert not runtime_root.exists()

    def test_symlink_runtime_root_fails_without_writing_target(self, tmp_path: Path) -> None:
        target = tmp_path / "target"
        target.mkdir()
        runtime_root = tmp_path / ".optimus"
        try:
            runtime_root.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("symlink creation unavailable")

        with pytest.raises(LaunchAuditError, match="AUDIT_DIR_UNAVAILABLE"):
            append_launch_audit_event(_sample_event(), runtime_root=runtime_root)

        assert not (target / "launch-audit.ndjson").exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only: file mode check")
    def test_created_file_has_restrictive_permissions(self, tmp_path: Path) -> None:
        event = _sample_event()
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        mode = audit_file.stat().st_mode
        assert not (mode & stat.S_IRWXG), "group must have no access"
        assert not (mode & stat.S_IRWXO), "other must have no access"
        assert mode & stat.S_IRUSR
        assert mode & stat.S_IWUSR


class TestAuditContentFields:
    """The audit event carries every field required by the plan's schema."""

    def test_rejection_event_records_names_only(self, tmp_path: Path) -> None:
        """Rejection audit contains only stable names/codes, never values."""
        event = _sample_event(
            approval_id=None,
            approval_mode=None,
            rejected_names=("OPTIMUS_UNKNOWN_SETTING",),
            final_reason_code="UNCLASSIFIED_VARIABLE",
        )
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        parsed = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert parsed["rejected_names"] == ["OPTIMUS_UNKNOWN_SETTING"]
        assert parsed["final_reason_code"] == "UNCLASSIFIED_VARIABLE"
        assert parsed["approval_id"] is None

    def test_child_propagation_decisions_recorded(self, tmp_path: Path) -> None:
        event = _sample_event(
            child_propagation_decisions={
                "agent_child": ("OPTIMUS_GATEWAY_URL", "OPTIMUS_API_KEY"),
                "gateway_child": ("OPTIMUS_LOCAL_GATEWAY_PROVIDER",),
            },
        )
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        parsed = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert parsed["child_propagation_decisions"]["agent_child"] == ["OPTIMUS_GATEWAY_URL", "OPTIMUS_API_KEY"]
        assert parsed["child_propagation_decisions"]["gateway_child"] == ["OPTIMUS_LOCAL_GATEWAY_PROVIDER"]

    def test_sanitizer_rule_counts_recorded(self, tmp_path: Path) -> None:
        event = _sample_event(sanitizer_rule_counts={"exact_secret_replacement": 2})
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        parsed = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert parsed["sanitizer_rule_counts"] == {"exact_secret_replacement": 2}

    def test_diagnostic_grant_state_recorded(self, tmp_path: Path) -> None:
        event = _sample_event(diagnostic_grant_state="consumed:diag_abc123")
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        parsed = json.loads(audit_file.read_text(encoding="utf-8").strip())
        assert parsed["diagnostic_grant_state"] == "consumed:diag_abc123"


class TestAuditValueSafety:
    """No canary secret ever appears in the persisted audit line, even if a
    caller accidentally passes one through a supposedly value-free field."""

    def test_canary_in_rejected_name_is_sanitized(self, tmp_path: Path) -> None:
        """Even if a caller mistakenly puts a secret-shaped string into a name
        field, the shared sanitizer (applied as a last line of defense)
        catches common secret patterns."""
        event = _sample_event(
            rejected_names=("OPTIMUS_API_KEY=sk-CANARY-CCC-SHOULD-NOT-APPEAR",),
        )
        append_launch_audit_event(event, runtime_root=tmp_path)
        audit_file = tmp_path / "launch-audit.ndjson"
        raw_text = audit_file.read_text(encoding="utf-8")
        assert "sk-CANARY-CCC-SHOULD-NOT-APPEAR" not in raw_text


class TestAuditFailureIsFatal:
    """Audit failure must be fatal — no raw fallback."""

    def test_unwritable_runtime_root_raises(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """If the append itself fails (e.g. os.open raises), the error
        propagates as LaunchAuditError rather than silently degrading."""
        import optimus.acp.launch_audit as audit_module

        def _boom(*args: object, **kwargs: object) -> None:
            raise OSError("simulated disk failure")

        monkeypatch.setattr(audit_module, "_append_with_restrictive_permissions", _boom)

        with pytest.raises(LaunchAuditError) as exc_info:
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
        assert exc_info.value.code == "AUDIT_APPEND_FAILED"

    def test_unserializable_payload_raises(self, tmp_path: Path) -> None:
        """A field that can't be JSON-serialized fails closed rather than
        falling back to a raw/partial write."""

        class Unserializable:
            def __repr__(self) -> str:
                raise RuntimeError("should never be called")

        event = _sample_event(sanitizer_rule_counts={"bad": Unserializable()})  # type: ignore[dict-item]
        # This should either sanitize the unsupported object safely or raise
        # LaunchAuditError — it must NOT crash with an unhandled exception
        # or silently write a raw fallback.
        try:
            append_launch_audit_event(event, runtime_root=tmp_path)
        except LaunchAuditError:
            pass  # Acceptable: fails closed.
        else:
            # If it succeeded, the sanitizer must have produced safe type
            # metadata rather than calling repr() on the object.
            audit_file = tmp_path / "launch-audit.ndjson"
            raw_text = audit_file.read_text(encoding="utf-8")
            assert "should never be called" not in raw_text


class TestMigrationObservability:
    """Plan 11.15 Task 6: migration and revalidation are first-class audit events."""

    def test_migration_event_exposes_legacy_v2_to_v3_and_inherited_trust(self, tmp_path: Path) -> None:
        event = _sample_event(
            event_type="approval_migration",
            approval_migration_disposition="legacy_v2_to_v3",
            inherited_trust="pre_migration_assurance_not_upgraded",
            workspace_identity_disposition="equal",
        )
        append_launch_audit_event(event, runtime_root=tmp_path)
        parsed = json.loads((tmp_path / "launch-audit.ndjson").read_text(encoding="utf-8").strip())
        assert parsed["event_type"] == "approval_migration"
        assert parsed["approval_migration_disposition"] == "legacy_v2_to_v3"
        assert parsed["inherited_trust"] == "pre_migration_assurance_not_upgraded"
        assert parsed["workspace_identity_disposition"] == "equal"

    def test_authorization_event_defaults_emit_no_migration_identity_disposition(self, tmp_path: Path) -> None:
        append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
        parsed = json.loads((tmp_path / "launch-audit.ndjson").read_text(encoding="utf-8").strip())
        assert parsed["event_type"] == "authorization"
        assert parsed["approval_migration_disposition"] == "none"
        assert parsed["workspace_identity_disposition"] == "equal"
        assert parsed["workspace_identity_attempts"] == []
        assert parsed.get("inherited_trust") in (None, "none")

    def test_revalidation_failure_event_carries_typed_identity_disposition(self, tmp_path: Path) -> None:
        event = _sample_event(
            event_type="workspace_revalidation_failure",
            workspace_identity_disposition="unavailable_retry_exhausted",
            workspace_identity_attempts=(
                {
                    "phase": "revalidate_identity",
                    "probe": "rev-parse",
                    "attempt": 3,
                    "classification": "transient",
                    "disposition": "retry_exhausted",
                    "exception_type": "OSError",
                    "errno": None,
                    "winerror": 6,
                    "return_code": None,
                    "duration_ms": 1,
                },
            ),
            final_reason_code="WORKSPACE_IDENTITY_UNAVAILABLE",
        )
        append_launch_audit_event(event, runtime_root=tmp_path)
        parsed = json.loads((tmp_path / "launch-audit.ndjson").read_text(encoding="utf-8").strip())
        assert parsed["event_type"] == "workspace_revalidation_failure"
        assert parsed["workspace_identity_disposition"] == "unavailable_retry_exhausted"
        attempts = parsed["workspace_identity_attempts"]
        assert attempts == [
            {
                "phase": "revalidate_identity",
                "probe": "rev-parse",
                "attempt": 3,
                "classification": "transient",
                "disposition": "retry_exhausted",
                "exception_type": "OSError",
                "errno": None,
                "winerror": 6,
                "return_code": None,
                "duration_ms": 1,
            }
        ]
        assert parsed["final_reason_code"] == "WORKSPACE_IDENTITY_UNAVAILABLE"


class TestIdentityDispositionValueSafety:
    def test_identity_disposition_attempts_drop_raw_git_stderr_paths_and_secrets(self, tmp_path: Path) -> None:
        event = _sample_event(
            event_type="workspace_revalidation_failure",
            workspace_identity_disposition="unavailable_permanent",
            workspace_identity_attempts=(
                {
                    "phase": "revalidate_identity",
                    "probe": "rev-parse",
                    "attempt": 1,
                    "classification": "permanent",
                    "disposition": "unavailable",
                    "exception_type": "OSError",
                    "stderr": "fatal: not a git repository in /secret/path",
                    "path": r"C:\Users\pc\secret-workspace",
                    "OPTIMUS_API_KEY": "sk-CANARY-SHOULD-NOT-APPEAR",
                    "message": "GIT_DIR=/tmp/hostile",
                },
            ),
            final_reason_code="WORKSPACE_IDENTITY_UNAVAILABLE",
        )
        append_launch_audit_event(event, runtime_root=tmp_path)
        raw_text = (tmp_path / "launch-audit.ndjson").read_text(encoding="utf-8")
        parsed = json.loads(raw_text.strip())
        assert "fatal:" not in raw_text
        assert "/secret/path" not in raw_text
        assert r"C:\Users\pc\secret-workspace" not in raw_text
        assert "sk-CANARY-SHOULD-NOT-APPEAR" not in raw_text
        assert "GIT_DIR=" not in raw_text
        attempt = parsed["workspace_identity_attempts"][0]
        assert "stderr" not in attempt
        assert "path" not in attempt
        assert "OPTIMUS_API_KEY" not in attempt
        assert "message" not in attempt
        assert attempt["phase"] == "revalidate_identity"
        assert attempt["probe"] == "rev-parse"


class TestAuditSelfConsistency:
    def test_audit_append_self_consistency_does_not_change_topology(self, tmp_path: Path) -> None:
        """Audit writes under the already-bootstrapped .optimus runtime root
        must not create or replace an included immediate-root entry.

        If this assertion only holds because .optimus was excluded, the frozen
        exclusion set has been widened and this test must fail.
        """
        from optimus.acp.operator_paths import OperatorPaths, bootstrap_workspace_runtime_root
        from optimus.acp.trusted_paths import (
            exclusion_policy_v1_exact_names,
            is_excluded_immediate_basename,
            resolve_workspace_security_state,
        )

        assert ".optimus" not in exclusion_policy_v1_exact_names()
        assert is_excluded_immediate_basename(".optimus") is False

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "src").mkdir()
        resolved = workspace.resolve()
        paths = OperatorPaths(
            workspace_root=resolved,
            config_root=tmp_path / "operator-config",
            runtime_root=resolved / ".optimus",
            debug_log_path=resolved / ".optimus" / "debug-acp.ndjson",
            gateway_log_path=resolved / ".optimus" / "local-gateway.log",
        )
        bootstrap_workspace_runtime_root(paths)
        runtime_root = paths.runtime_root
        assert runtime_root.name == ".optimus"
        assert runtime_root.parent == resolved

        included_before = sorted(child.name for child in workspace.iterdir() if not is_excluded_immediate_basename(child.name))
        assert ".optimus" in included_before
        optimus_stat_before = runtime_root.stat()
        initial = resolve_workspace_security_state(workspace)

        append_launch_audit_event(_sample_event(), runtime_root=runtime_root)

        recaptured = resolve_workspace_security_state(workspace)
        included_after = sorted(child.name for child in workspace.iterdir() if not is_excluded_immediate_basename(child.name))
        optimus_stat_after = runtime_root.stat()

        assert recaptured.change_snapshot.immediate_root_digest == initial.change_snapshot.immediate_root_digest
        assert recaptured.change_snapshot.device == initial.change_snapshot.device
        assert recaptured.change_snapshot.inode == initial.change_snapshot.inode
        assert recaptured.identity.digest == initial.identity.digest
        assert recaptured.identity.device == initial.identity.device
        assert recaptured.identity.inode == initial.identity.inode
        assert included_after == included_before
        assert (optimus_stat_after.st_dev, optimus_stat_after.st_ino) == (
            optimus_stat_before.st_dev,
            optimus_stat_before.st_ino,
        )
        parsed = json.loads((runtime_root / "launch-audit.ndjson").read_text(encoding="utf-8").strip())
        assert parsed["event_type"] == "authorization"
        assert parsed["workspace_identity_disposition"] == "equal"


def test_positive_short_append_writes_the_complete_lf_terminated_event(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    original_write = launch_audit.os.write

    def short_write(fd: int, payload: bytes | memoryview) -> int:
        return original_write(fd, payload[:17])

    with monkeypatch.context() as patch:
        patch.setattr(launch_audit.os, "write", short_write)
        append_launch_audit_event(_sample_event(launch_session_id="short-progress"), runtime_root=tmp_path)

    data = audit.read_bytes()
    assert data.endswith(b"\n")
    assert data.count(b"\n") == 1
    assert json.loads(data)["launch_session_id"] == "short-progress"


@pytest.mark.parametrize("failure", ["zero", "disk", "interrupted"])
def test_failed_write_rolls_back_only_its_partial_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    earlier = b'{"launch_session_id":"earlier"}\r\n'
    audit.write_bytes(earlier)
    original_write = launch_audit.os.write
    calls = 0

    def fail_after_progress(fd: int, payload: bytes | memoryview) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            return original_write(fd, payload[:17])
        if failure == "zero":
            return 0
        if failure == "interrupted":
            raise InterruptedError("synthetic interrupted write")
        raise OSError("synthetic disk failure")

    with monkeypatch.context() as patch:
        patch.setattr(launch_audit.os, "write", fail_after_progress)
        with pytest.raises(LaunchAuditError, match="AUDIT_APPEND_FAILED"):
            append_launch_audit_event(_sample_event(launch_session_id="rejected"), runtime_root=tmp_path)

    assert calls == 2
    assert audit.read_bytes() == earlier
    append_launch_audit_event(_sample_event(launch_session_id="later"), runtime_root=tmp_path)
    assert audit.read_bytes().startswith(earlier)
    assert [json.loads(row)["launch_session_id"] for row in audit.read_bytes().splitlines()] == ["earlier", "later"]


def test_zero_progress_on_empty_audit_allows_later_append(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(launch_audit.os, "write", lambda _fd, _payload: 0)
        with pytest.raises(LaunchAuditError, match="AUDIT_APPEND_FAILED"):
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)

    assert (tmp_path / "launch-audit.ndjson").read_bytes() == b""
    append_launch_audit_event(_sample_event(), runtime_root=tmp_path)


@pytest.mark.parametrize("fragment", [b'{"launch_session_id":"torn"}', b'{"launch_session_id":"torn"}\r', b'{"partial'])
def test_leftover_tail_blocks_later_append_until_offline_move_aside(tmp_path: Path, fragment: bytes) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    earlier = b'{"launch_session_id":"earlier"}\r\n'
    torn = earlier + fragment
    audit.write_bytes(torn)

    with pytest.raises(LaunchAuditError, match="AUDIT_TAIL_INCOMPLETE"):
        append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
    assert audit.read_bytes() == torn

    # This fixture is quiescent. Move the original whole while holding the actual writer lock.
    saved = tmp_path / "launch-audit.ndjson.incomplete-test"
    lock = FileLock(audit.with_suffix(".ndjson.lock"))
    lock.acquire(wait=0)
    try:
        assert not saved.exists()
        audit.rename(saved)
    finally:
        lock.release()
    assert saved.read_bytes() == torn

    append_launch_audit_event(_sample_event(launch_session_id="later"), runtime_root=tmp_path)
    fresh = audit.read_bytes()
    assert fresh.endswith(b"\n")
    assert json.loads(fresh)["launch_session_id"] == "later"
    if sys.platform != "win32":
        assert stat.S_IMODE(audit.stat().st_mode) == 0o600


@pytest.mark.parametrize("failure", ["abort", "truncate", "unproven", "committed"])
def test_unproven_or_unremovable_bytes_are_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    original_write = launch_audit.os.write
    observed: list[bytes] = []

    def partial_failure(fd: int, payload: bytes | memoryview) -> int:
        if not observed:
            cut = bytes(payload) if failure == "committed" else b"foreign" if failure == "unproven" else bytes(payload[:17])
            original_write(fd, cut)
            observed.append(cut)
            if failure != "committed":
                return len(cut)
        if failure == "abort":
            raise KeyboardInterrupt
        raise OSError("synthetic write failure")

    def fail_truncate(_fd: int, _length: int) -> None:
        pytest.fail("truncation attempted for a committed or unproven record")

    def refuse_truncate(_fd: int, _length: int) -> None:
        raise OSError("synthetic truncate failure")

    with monkeypatch.context() as patch:
        patch.setattr(launch_audit.os, "write", partial_failure)
        patch.setattr(launch_audit.os, "ftruncate", refuse_truncate if failure == "truncate" else fail_truncate)
        with pytest.raises(KeyboardInterrupt if failure == "abort" else LaunchAuditError):
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)

    assert audit.read_bytes() == observed[0]
    if failure == "committed":
        append_launch_audit_event(_sample_event(launch_session_id="later"), runtime_root=tmp_path)
        assert audit.read_bytes().startswith(observed[0])
    else:
        with pytest.raises(LaunchAuditError, match="AUDIT_TAIL_INCOMPLETE"):
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
        assert audit.read_bytes() == observed[0]


@pytest.mark.parametrize("filename", ["launch-audit.ndjson", "launch-audit.ndjson.lock"])
@pytest.mark.parametrize("link_kind", ["hardlink", "symlink"])
def test_redirected_audit_or_lock_fails_without_changing_target(tmp_path: Path, filename: str, link_kind: str) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"untouched\n")
    try:
        link = tmp_path / filename
        if link_kind == "hardlink":
            link.hardlink_to(target)
        else:
            link.symlink_to(target)
    except OSError:
        pytest.skip(f"{link_kind} creation unavailable")

    with pytest.raises(LaunchAuditError, match="AUDIT_APPEND_FAILED"):
        append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
    assert target.read_bytes() == b"untouched\n"


def test_close_failure_preserves_a_complete_event_and_releases_the_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_close = launch_audit.os.close

    def close_then_fail(fd: int) -> None:
        original_close(fd)
        raise OSError("synthetic audit close failure")

    with monkeypatch.context() as patch:
        patch.setattr(launch_audit.os, "close", close_then_fail)
        with pytest.raises(LaunchAuditError, match="AUDIT_APPEND_FAILED"):
            append_launch_audit_event(_sample_event(launch_session_id="complete-before-close"), runtime_root=tmp_path)

    audit = tmp_path / "launch-audit.ndjson"
    complete = audit.read_bytes()
    assert complete.endswith(b"\n")
    append_launch_audit_event(_sample_event(launch_session_id="later"), runtime_root=tmp_path)
    assert audit.read_bytes().startswith(complete)
    assert [json.loads(row)["launch_session_id"] for row in audit.read_bytes().splitlines()] == ["complete-before-close", "later"]


def test_audit_and_sidecar_use_restrictive_creation(tmp_path: Path) -> None:
    control = tmp_path / "ordinary-file"
    control.touch()
    append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
    paths = [tmp_path / "launch-audit.ndjson", tmp_path / "launch-audit.ndjson.lock"]

    if sys.platform == "win32":
        import win32security as security

        def dacl(path: Path) -> str:
            info = security.GetNamedSecurityInfo(str(path), security.SE_FILE_OBJECT, security.DACL_SECURITY_INFORMATION)
            return security.ConvertSecurityDescriptorToStringSecurityDescriptor(
                info, security.SDDL_REVISION_1, security.DACL_SECURITY_INFORMATION
            )

        # Both files inherit the same ACL as a control created in this test-owned runtime root.
        assert all(dacl(path) == dacl(control) for path in paths)
    else:
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in paths)


_AUDIT_WRITER = r"""
import json
import sys
import time
from pathlib import Path

from optimus.acp import launch_audit

root = Path(sys.argv[1])
writer = sys.argv[2]
write = launch_audit.os.write
ready = root / f"{writer}.ready"

def wait_for_start():
    end = time.monotonic() + 20
    while not (root / "start").exists():
        if time.monotonic() >= end:
            raise TimeoutError("synthetic writer never released")
        time.sleep(0.02)

def short_write(fd, payload):
    count = write(fd, payload[:17])
    if writer == "holder" and not ready.exists():
        ready.touch()
        wait_for_start()
    return count

launch_audit.os.write = short_write
if writer != "holder":
    ready.touch()
    wait_for_start()
for index in range(5):
    payload = json.dumps({"writer": writer, "index": index}) + "\n"
    launch_audit._append_with_restrictive_permissions(root / "launch-audit.ndjson", payload)
"""


def _start_audit_writer(root: Path, writer: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", _AUDIT_WRITER, str(root), writer],
        cwd=root,
        env=child_keyring.environment(os.environ),
    )


def _wait_for_audit_writer(root: Path, writer: str, child: subprocess.Popen[bytes]) -> None:
    deadline = time.monotonic() + 15
    while not (root / f"{writer}.ready").exists():
        assert child.poll() is None, f"synthetic {writer} exited before reaching the barrier"
        assert time.monotonic() < deadline, f"synthetic {writer} missed the barrier"
        time.sleep(0.02)


def _stop_test_writer(child: subprocess.Popen[bytes]) -> None:
    if child.poll() is None:
        child.kill()
    child.wait(timeout=10)


def test_independent_writers_serialize_short_events(tmp_path: Path) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    earlier = b'{"writer":"earlier","index":0}\r\n'
    audit.write_bytes(earlier)
    workers = []
    try:
        for writer in ("first", "second"):
            child = _start_audit_writer(tmp_path, writer)
            workers.append(child)
            _wait_for_audit_writer(tmp_path, writer, child)
        (tmp_path / "start").touch()
        for child in workers:
            assert child.wait(timeout=20) == 0
    finally:
        for child in workers:
            _stop_test_writer(child)

    data = audit.read_bytes()
    assert data.startswith(earlier)
    rows = data[len(earlier) :].split(b"\n")
    assert rows.pop() == b""
    records = [json.loads(raw) for raw in rows]
    assert len(records) == 10
    assert {(record["writer"], record["index"]) for record in records} == {
        (writer, index) for writer in ("first", "second") for index in range(5)
    }


def test_waiter_times_out_during_short_write_and_refuses_tail_after_holder_death(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    earlier = b'{"writer":"earlier","index":0}\n'
    audit.write_bytes(earlier)
    holder = _start_audit_writer(tmp_path, "holder")

    try:
        _wait_for_audit_writer(tmp_path, "holder", holder)
        torn = audit.read_bytes()
        assert torn.startswith(earlier) and len(torn) > len(earlier)
        assert not torn.endswith(b"\n")
        monkeypatch.setattr(launch_audit, "_LOCK_WAIT_SECONDS", 0.15)
        start = time.monotonic()
        with pytest.raises(LaunchAuditError, match="AUDIT_APPEND_FAILED") as error:
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
        assert time.monotonic() - start >= 0.14
        assert "holds the audit lock" in error.value.operator_hint
        assert audit.read_bytes() == torn
    finally:
        _stop_test_writer(holder)

    with pytest.raises(LaunchAuditError, match="AUDIT_TAIL_INCOMPLETE"):
        append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
    assert audit.read_bytes() == torn


def test_failed_open_identity_check_closes_the_descriptor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    original_close = launch_audit.os.close
    closed: list[int] = []

    def record_close(fd: int) -> None:
        original_close(fd)
        closed.append(fd)

    with monkeypatch.context() as patch:
        patch.setattr(launch_audit.os.path, "samestat", lambda _left, _right: False)
        patch.setattr(launch_audit.os, "close", record_close)
        with pytest.raises(LaunchAuditError, match="AUDIT_APPEND_FAILED"):
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)

    assert len(closed) == 1
    assert not (tmp_path / "launch-audit.ndjson").exists()
    append_launch_audit_event(_sample_event(), runtime_root=tmp_path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows junctions")
def test_junction_runtime_root_does_not_write_target(tmp_path: Path) -> None:
    import _winapi

    target = tmp_path / "target"
    target.mkdir()
    runtime = tmp_path / ".optimus"
    _winapi.CreateJunction(str(target), str(runtime))

    assert runtime.is_junction()
    with pytest.raises(LaunchAuditError, match="AUDIT_DIR_UNAVAILABLE"):
        append_launch_audit_event(_sample_event(), runtime_root=runtime)
    assert not list(target.iterdir())


@pytest.mark.parametrize("resource", ["descriptor", "lock"])
def test_cleanup_failure_preserves_torn_tail_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resource: str) -> None:
    audit = tmp_path / "launch-audit.ndjson"
    torn = b'{"launch_session_id":"incomplete"}'
    audit.write_bytes(torn)
    original_close = launch_audit.os.close
    original_release = FileLock.release

    def close_then_fail(fd: int) -> None:
        original_close(fd)
        raise OSError("synthetic descriptor cleanup failure")

    def release_then_fail(lock: FileLock) -> None:
        original_release(lock)
        raise OSError("synthetic sidecar cleanup failure")

    with monkeypatch.context() as patch:
        if resource == "descriptor":
            patch.setattr(launch_audit.os, "close", close_then_fail)
        else:
            patch.setattr(FileLock, "release", release_then_fail)
        with pytest.raises(LaunchAuditError, match="AUDIT_TAIL_INCOMPLETE"):
            append_launch_audit_event(_sample_event(), runtime_root=tmp_path)
    assert audit.read_bytes() == torn
