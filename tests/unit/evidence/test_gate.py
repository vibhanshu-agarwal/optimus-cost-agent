"""RED/GREEN unit tests for redaction gate state machine."""

from __future__ import annotations

import hashlib
import io
import json
import os
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from evidence_handoff.redaction import images, structured, text
from evidence_handoff.redaction.models import (
    ArtifactKind,
    Disposition,
    RedactionRequest,
    RedactionRuntimeInputs,
    ScreenshotApproval,
)
from evidence_handoff.redaction.private_files import PrivateFileError, PrivateFileHandle
from optimus_security.sanitization import PathAliasRule
from optimus_security.sensitive_values import SensitiveValueInventory, SensitiveValueSourceClass


def _gate():
    from evidence_handoff.redaction import gate as gate_mod

    return gate_mod


def _runtime(tmp_path: Path) -> tuple[RedactionRuntimeInputs, Path]:
    capture = (tmp_path / "cap").resolve()
    staging = (tmp_path / "staging").resolve()
    quarantine = (tmp_path / "quarantine").resolve()
    dest = (tmp_path / "dest").resolve()
    for path in (capture, staging, quarantine, dest):
        path.mkdir(parents=True, exist_ok=True)
    inventory = SensitiveValueInventory()
    inventory.add_secret(
        "Q7mV2xN9pR4tY8kL3cD6wF1hJ5sB0zUa",
        source_class=SensitiveValueSourceClass.ENVIRONMENT,
    )
    return RedactionRuntimeInputs(
        sensitive_values=inventory,
        path_aliases=(
            PathAliasRule(source_root=str(dest), alias="<destination>"),
            PathAliasRule(source_root=str(staging), alias="<staging>"),
            PathAliasRule(source_root=str(quarantine), alias="<quarantine>"),
            PathAliasRule(source_root=str(capture), alias="<temp>"),
        ),
        temporary_capture_root=capture,
        staging_root=staging,
        quarantine_root=quarantine,
        forbidden_persistence_roots=(),
    ), dest


def test_reject_invalid_request_before_open(tmp_path: Path) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    with pytest.raises(ValueError, match="relative_path_rejected"):
        RedactionRequest(
            source_path=Path("relative.txt"),
            destination_root=dest,
            artifact_kind=ArtifactKind.TEXT,
            artifact_role="session_note",
            runtime=runtime,
        )
    # Gate wrapper should map construction failures to REJECTED when given bad paths via run.
    result = gate.run_redaction_gate(
        source_path=runtime.temporary_capture_root / "missing.txt",
        destination_root=dest,
        artifact_kind=ArtifactKind.TEXT,
        artifact_role="session_note",
        runtime=runtime,
    )
    assert result.disposition is Disposition.REJECTED
    assert result.reason_code == "source_missing"
    assert result.manifest_locator is None
    assert result.artifact_locator is None


@pytest.mark.parametrize("payload", ["hello safe text\n", ""])
def test_promoted_text_writes_bundle_atomically(tmp_path: Path, payload: str) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "note.txt"
    source.write_bytes(payload.encode())
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.TEXT,
        artifact_role="session_note",
        runtime=runtime,
    )
    assert result.disposition is Disposition.PROMOTED
    assert result.artifact_locator is not None
    assert result.manifest_locator is not None
    assert "<destination>" in result.artifact_locator
    # Destination exposes both files after rename.
    bundles = [p for p in dest.iterdir() if p.is_dir()]
    assert len(bundles) == 1
    assert (bundles[0] / "artifact").read_bytes() == payload.encode()
    assert (bundles[0] / "manifest.json").exists()
    manifest = json.loads((bundles[0] / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["disposition"] == "promoted"
    assert manifest["final_scan_passed"] is True
    assert str(source.resolve()) not in (bundles[0] / "manifest.json").read_text(encoding="utf-8")


def test_type_mismatch_no_text_fallback(tmp_path: Path) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "not-text.bin"
    source.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.TEXT,
        artifact_role="session_note",
        runtime=runtime,
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == "artifact_kind_mismatch"
    assert list(dest.iterdir()) == []


def test_screenshot_awaits_approval_without_promoting(tmp_path: Path) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "shot.png"
    Image.new("RGB", (6, 6), color=(1, 2, 3)).save(source)
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.SCREENSHOT,
        artifact_role="screenshot_v1",
        runtime=runtime,
    )
    assert result.disposition is Disposition.AWAITING_HUMAN_APPROVAL
    assert list(dest.iterdir()) == []
    assert result.artifact_locator is not None
    assert "<staging>" in (result.artifact_locator or "")


def test_screenshot_with_matching_approval_promotes(tmp_path: Path) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "shot.png"
    Image.new("RGB", (6, 6), color=(4, 5, 6)).save(source)
    pending = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.SCREENSHOT,
        artifact_role="screenshot_v1",
        runtime=runtime,
    )
    assert pending.disposition is Disposition.AWAITING_HUMAN_APPROVAL
    # Recover staged digest from staging tree.
    staged = next(runtime.staging_root.rglob("*.partial"))
    digest = __import__("hashlib").sha256(staged.read_bytes()).hexdigest()
    # Move staged path aside is already there; promote with approval via second call helper.
    approval = ScreenshotApproval(
        staged_sha256=digest,
        approver_id="operator-a",
        collector_id="collector-b",
        approved_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        rationale="clear",
    )
    # Source already quarantined; approve from staged file still under staging.
    result = gate.promote_approved_screenshot(
        staging_path=staged,
        destination_root=dest,
        artifact_role="screenshot_v1",
        runtime=runtime,
        approval=approval,
    )
    assert result.disposition is Disposition.PROMOTED
    assert any(dest.iterdir())


def test_dump_quarantines_without_destination_artifact(tmp_path: Path) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "crash.dmp"
    source.write_bytes(b"MDMP" + b"\x00" * 64)
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.PROCESS_DUMP,
        artifact_role="process_dump",
        runtime=runtime,
    )
    assert result.disposition is Disposition.QUARANTINED
    assert list(dest.iterdir()) == []
    assert result.manifest_locator is None or "<destination>" not in (result.manifest_locator or "")


def test_atomic_rename_failure_leaves_destination_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "note.txt"
    source.write_text("ok\n", encoding="utf-8")

    def _boom(*_args: object, **_kwargs: object) -> None:
        from evidence_handoff.redaction.private_files import PrivateFileError

        raise PrivateFileError("atomic_replace_failed")

    monkeypatch.setattr(gate, "_promote_bundle", _boom)
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.TEXT,
        artifact_role="session_note",
        runtime=runtime,
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == "atomic_replace_failed"
    assert list(dest.iterdir()) == []


def test_manifest_write_failure_does_not_claim_promotion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "note.txt"
    source.write_text("ok\n", encoding="utf-8")

    def _fail_scan(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(gate, "manifest_canary_scan", _fail_scan)
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.TEXT,
        artifact_role="session_note",
        runtime=runtime,
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == "manifest_canary_failed"
    assert list(dest.iterdir()) == []


def test_quarantine_unavailable_stops_without_extra_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = runtime.temporary_capture_root / "shot.png"
    Image.new("RGB", (4, 4), color=(0, 0, 0)).save(source)

    def _q_fail(*_args: object, **_kwargs: object):
        from evidence_handoff.redaction.images import ImageSanitizeResult

        return ImageSanitizeResult(
            disposition=Disposition.QUARANTINED,
            staging_path=None,
            quarantine_path=None,
            staged_sha256=None,
            reason_code="raw_source_quarantine_failed",
            byte_size=None,
        )

    monkeypatch.setattr(
        "evidence_handoff.redaction.images.sanitize_screenshot_artifact",
        _q_fail,
    )
    result = gate.run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.SCREENSHOT,
        artifact_role="screenshot_v1",
        runtime=runtime,
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == "raw_source_quarantine_failed"
    assert source.exists()  # no silent second copy/promotion
    assert list(dest.iterdir()) == []


def _staging_test_source(runtime: RedactionRuntimeInputs, kind: ArtifactKind) -> Path:
    source = runtime.temporary_capture_root / "input"
    if kind is ArtifactKind.SCREENSHOT:
        Image.new("RGB", (6, 6), color=(1, 2, 3)).save(source, format="PNG")
    else:
        source.write_bytes(b'{"message": "sample"}\n')
    return source


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (ArtifactKind.TEXT, "text_io_failed"),
        (ArtifactKind.JSON, "gate_io_failed"),
        (ArtifactKind.SCREENSHOT, "image_io_failed"),
    ],
)
@pytest.mark.parametrize("operation", ["write", "fsync", "close", "cleanup"])
def test_staging_io_failure_preserves_primary_result_and_owned_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: ArtifactKind, reason: str, operation: str
) -> None:
    runtime, dest = _runtime(tmp_path)
    owner = {ArtifactKind.TEXT: text, ArtifactKind.JSON: structured, ArtifactKind.SCREENSHOT: images}[kind]
    source = _staging_test_source(runtime, kind)
    existing_output = dest / "existing"
    existing_output.write_bytes(b"retain")
    handle: PrivateFileHandle | None = None
    create = owner.create_private_staging_file

    def track_stage(*, staging_root: Path, artifact_role: str) -> PrivateFileHandle:
        nonlocal handle
        handle = create(staging_root=staging_root, artifact_role=artifact_role)
        return handle

    faulted = False
    fd_operation = "write" if operation == "cleanup" else operation
    os_call = getattr(os, fd_operation)
    close_attempts = 0
    real_close = os.close
    attempted_cleanup = False
    real_unlink = Path.unlink

    def fail_stage_operation(fd: int, *args: object) -> object:
        nonlocal faulted, close_attempts
        if handle is not None and fd == handle.fileno():
            if operation == "close":
                close_attempts += 1
            if not faulted:
                faulted = True
                raise OSError("injected staging failure")
        return os_call(fd, *args)

    def fail_cleanup(path: Path, *args: object, **kwargs: object) -> None:
        nonlocal attempted_cleanup
        if handle is not None and path == handle.path:
            attempted_cleanup = True
            assert handle.fileno() == -1
            raise PermissionError("injected cleanup failure")
        real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(owner, "create_private_staging_file", track_stage)
    monkeypatch.setattr(os, fd_operation, fail_stage_operation)
    if operation == "cleanup":
        monkeypatch.setattr(Path, "unlink", fail_cleanup)
    try:
        result = _gate().run_redaction_gate(
            source_path=source,
            destination_root=dest,
            artifact_kind=kind,
            artifact_role="fixture",
            runtime=runtime,
        )
        assert handle is not None
        assert faulted
        assert result.disposition is Disposition.QUARANTINED
        assert result.reason_code == reason
        assert result.artifact_locator is None
        assert result.manifest_locator is None
        assert existing_output.read_bytes() == b"retain"
        assert list(dest.iterdir()) == [existing_output]
        assert handle.fileno() == -1
        assert handle.path.exists() is (operation == "cleanup")
        if operation == "close":
            assert close_attempts == 2
        if operation == "cleanup":
            assert attempted_cleanup
    finally:
        if handle is not None and handle.fileno() >= 0:
            real_close(handle.fileno())


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (ArtifactKind.TEXT, "text_io_failed"),
        (ArtifactKind.JSON, "gate_io_failed"),
        (ArtifactKind.NDJSON, "gate_io_failed"),
        (ArtifactKind.ACP_DEBUG_TRACE, "gate_io_failed"),
        (ArtifactKind.SCREENSHOT, "image_io_failed"),
    ],
)
@pytest.mark.parametrize("remaining_write", ["complete", "zero", InterruptedError, OSError])
def test_gate_requires_complete_staging_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: ArtifactKind,
    reason: str,
    remaining_write: str | type[OSError],
) -> None:
    runtime, dest = _runtime(tmp_path)
    source = _staging_test_source(runtime, kind)
    if kind is not ArtifactKind.SCREENSHOT:
        source.write_bytes('{"message": "caf\u00e9"}\n'.encode())
    original = source.read_bytes()
    expected = original if kind is ArtifactKind.TEXT else '{"message":"caf\u00e9"}'.encode()
    if kind in {ArtifactKind.NDJSON, ArtifactKind.ACP_DEBUG_TRACE}:
        expected += b"\n"
    existing = dest / "existing"
    existing.write_bytes(b"retain")

    handle: PrivateFileHandle | None = None
    owner = {ArtifactKind.TEXT: text, ArtifactKind.SCREENSHOT: images}.get(kind, structured)
    create = owner.create_private_staging_file
    real_write = os.write
    calls = 0

    def track_stage(*, staging_root: Path, artifact_role: str) -> PrivateFileHandle:
        nonlocal handle
        handle = create(staging_root=staging_root, artifact_role=artifact_role)
        return handle

    def write_stage(fd: int, payload: memoryview) -> int:
        nonlocal calls
        if handle is None or fd != handle.fileno():
            return real_write(fd, payload)
        calls += 1
        if calls == 1:
            assert len(payload) > 4
            return real_write(fd, payload[:4])
        assert calls == 2, "staging retried without progress"
        if remaining_write == "complete":
            return real_write(fd, payload)
        if isinstance(remaining_write, str):
            return 0
        raise remaining_write("injected staging error after partial progress")

    monkeypatch.setattr(owner, "create_private_staging_file", track_stage)
    monkeypatch.setattr(os, "write", write_stage)
    try:
        result = _gate().run_redaction_gate(
            source_path=source,
            destination_root=dest,
            artifact_kind=kind,
            artifact_role="fixture",
            runtime=runtime,
        )
        assert handle is not None
        assert handle.fileno() == -1
        assert existing.read_bytes() == b"retain"
        if remaining_write != "complete":
            assert result.disposition is Disposition.QUARANTINED
            assert result.reason_code == reason
            assert result.artifact_locator is None
            assert result.manifest_locator is None
            assert source.read_bytes() == original
            assert list(runtime.quarantine_root.iterdir()) == []
            assert list(runtime.staging_root.iterdir()) == []
            assert list(dest.iterdir()) == [existing]
        else:
            if kind is ArtifactKind.SCREENSHOT:
                assert result.disposition is Disposition.AWAITING_HUMAN_APPROVAL
                assert result.manifest_locator is None
                assert not source.exists()
                assert [path.read_bytes() for path in runtime.quarantine_root.iterdir()] == [original]
                assert list(dest.iterdir()) == [existing]

                png = io.BytesIO()
                Image.new("RGB", (6, 6), color=(1, 2, 3)).save(png, format="PNG", optimize=False, compress_level=9)
                expected = png.getvalue()
                assert handle.path.read_bytes() == expected
                result = _gate().promote_approved_screenshot(
                    staging_path=handle.path,
                    destination_root=dest,
                    artifact_role="fixture",
                    runtime=runtime,
                    approval=ScreenshotApproval(
                        staged_sha256=hashlib.sha256(expected).hexdigest(),
                        approver_id="operator-a",
                        collector_id="collector-b",
                        approved_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
                        rationale="clear",
                    ),
                )
            assert result.disposition is Disposition.PROMOTED
            bundle = next(path for path in dest.iterdir() if path.is_dir())
            assert (bundle / "artifact").read_bytes() == expected
            manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
            assert manifest["artifact_byte_size"] == len(expected)
            assert manifest["artifact_sha256"] == hashlib.sha256(expected).hexdigest()
        assert calls == 2
    finally:
        if handle is not None and handle.fileno() >= 0:
            handle.close()


def _fail_staging_hash_read(monkeypatch: pytest.MonkeyPatch, staging_root: Path) -> list:
    opened = []
    real_open = Path.open

    class BrokenReader:
        def read(self, _size: int) -> bytes:
            raise OSError("injected hash read failure")

    @contextmanager
    def broken_read(path: Path, *args: object, **kwargs: object):
        with real_open(path, *args, **kwargs) as handle:
            opened.append(handle)
            yield BrokenReader()

    def open_file(path: Path, mode: str = "r", *args: object, **kwargs: object):
        if mode == "rb" and path.suffix == ".partial" and path.is_relative_to(staging_root):
            return broken_read(path, mode, *args, **kwargs)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    return opened


@pytest.mark.parametrize(
    ("kind", "reason", "retains_stage"),
    [
        (ArtifactKind.TEXT, "gate_io_failed", True),
        (ArtifactKind.JSON, "gate_io_failed", True),
        (ArtifactKind.SCREENSHOT, "image_io_failed", False),
    ],
)
def test_hash_read_failure_keeps_the_callers_staging_disposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: ArtifactKind, reason: str, retains_stage: bool
) -> None:
    runtime, dest = _runtime(tmp_path)
    source = _staging_test_source(runtime, kind)
    opened = _fail_staging_hash_read(monkeypatch, runtime.staging_root)
    result = _gate().run_redaction_gate(
        source_path=source, destination_root=dest, artifact_kind=kind, artifact_role="fixture", runtime=runtime
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == reason
    assert len(opened) == 1 and opened[0].closed
    assert Path(opened[0].name).is_file() is retains_stage
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("unreadable", [False, True], ids=["digest-mismatch", "read-error"])
def test_screenshot_approval_failure_keeps_stage_and_refuses_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: bool
) -> None:
    gate = _gate()
    runtime, dest = _runtime(tmp_path)
    source = _staging_test_source(runtime, ArtifactKind.SCREENSHOT)
    pending = gate.run_redaction_gate(
        source_path=source, destination_root=dest, artifact_kind=ArtifactKind.SCREENSHOT, artifact_role="fixture", runtime=runtime
    )
    assert pending.disposition is Disposition.AWAITING_HUMAN_APPROVAL
    assert pending.artifact_locator is not None
    assert pending.artifact_locator.startswith("<staging>/")
    stage = runtime.staging_root / pending.artifact_locator.removeprefix("<staging>/")
    approval = ScreenshotApproval(
        staged_sha256="0" * 64,
        approver_id="operator-a",
        collector_id="collector-b",
        approved_at=datetime(2026, 7, 31, 12, 0, tzinfo=UTC),
        rationale="reviewed",
    )
    if unreadable:
        opened = _fail_staging_hash_read(monkeypatch, runtime.staging_root)
    result = gate.promote_approved_screenshot(
        staging_path=stage, destination_root=dest, artifact_role="fixture", runtime=runtime, approval=approval
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == ("staged_image_unreadable" if unreadable else "approval_digest_mismatch")
    if unreadable:
        assert len(opened) == 1 and opened[0].closed
    assert stage.is_file()
    assert list(dest.iterdir()) == []


@pytest.mark.parametrize("after_move", [False, True], ids=["before-move", "after-move"])
def test_raw_quarantine_failure_aborts_only_the_owned_stage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_move: bool) -> None:
    runtime, dest = _runtime(tmp_path)
    source = _staging_test_source(runtime, ArtifactKind.SCREENSHOT)
    original = source.read_bytes()
    existing = runtime.staging_root / "existing.partial"
    existing.write_bytes(b"retain")

    real_replace = os.replace
    real_verify = images.verify_restrictive_permissions

    def fail_move(src: Path, dst: Path) -> None:
        if src == source and dst.parent == runtime.quarantine_root:
            raise OSError("injected quarantine move failure")
        real_replace(src, dst)

    def fail_quarantine_verification(path: Path) -> None:
        if path.parent == runtime.quarantine_root:
            raise PrivateFileError("injected_quarantine_permission_failure")
        real_verify(path)

    if after_move:
        monkeypatch.setattr(images, "verify_restrictive_permissions", fail_quarantine_verification)
    else:
        monkeypatch.setattr(os, "replace", fail_move)
    result = _gate().run_redaction_gate(
        source_path=source,
        destination_root=dest,
        artifact_kind=ArtifactKind.SCREENSHOT,
        artifact_role="fixture",
        runtime=runtime,
    )
    assert result.disposition is Disposition.QUARANTINED
    assert result.reason_code == "raw_source_quarantine_failed"
    assert result.artifact_locator is None
    assert list(runtime.staging_root.iterdir()) == [existing]
    assert existing.read_bytes() == b"retain"
    assert list(dest.iterdir()) == []
    if after_move:
        assert not source.exists()
        (quarantined,) = runtime.quarantine_root.iterdir()
        assert quarantined.read_bytes() == original
    else:
        assert source.read_bytes() == original
        assert list(runtime.quarantine_root.iterdir()) == []
