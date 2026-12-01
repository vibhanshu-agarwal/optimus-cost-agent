"""RED/GREEN unit tests for the redaction-gate live evidence runner."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNNER_PATH = REPO_ROOT / "tools" / "run_redaction_gate_live_evidence.py"


def _load_runner():
    if not RUNNER_PATH.is_file():
        raise ImportError("run_redaction_gate_live_evidence missing")
    # Clear docs-test PIL stubs (test_validate_publication) so the runner can
    # import the real Pillow package when needed without "unknown location".
    for name in list(sys.modules):
        if name == "PIL" or name.startswith("PIL."):
            mod = sys.modules.get(name)
            origin = getattr(mod, "__file__", None) if mod is not None else None
            if origin is None:
                sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location("run_redaction_gate_live_evidence", RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_runner_module_exists() -> None:
    assert RUNNER_PATH.is_file()


def test_requires_explicit_absolute_roots(tmp_path: Path) -> None:
    runner = _load_runner()
    capture = (tmp_path / "cap").resolve()
    staging = (tmp_path / "stg").resolve()
    quarantine = (tmp_path / "q").resolve()
    output = (tmp_path / "out").resolve()
    for path in (capture, staging, quarantine, output):
        path.mkdir()
    roots = runner.validate_evidence_roots(
        capture_root=capture,
        staging_root=staging,
        quarantine_root=quarantine,
        output_root=output,
        forbidden_persistence_roots=(),
    )
    assert roots.capture_root == capture
    with pytest.raises(runner.LiveEvidenceError, match="relative_root_rejected"):
        runner.validate_evidence_roots(
            capture_root=Path("relative-cap"),
            staging_root=staging,
            quarantine_root=quarantine,
            output_root=output,
            forbidden_persistence_roots=(),
        )


def test_rejects_overlapping_roots(tmp_path: Path) -> None:
    runner = _load_runner()
    base = (tmp_path / "base").resolve()
    base.mkdir()
    nested = (base / "nested").resolve()
    nested.mkdir()
    other = (tmp_path / "other").resolve()
    other.mkdir()
    out = (tmp_path / "out").resolve()
    out.mkdir()
    with pytest.raises(runner.LiveEvidenceError, match="root_overlap"):
        runner.validate_evidence_roots(
            capture_root=base,
            staging_root=nested,
            quarantine_root=other,
            output_root=out,
            forbidden_persistence_roots=(),
        )


def test_rejects_cloud_sync_path_segment(tmp_path: Path) -> None:
    runner = _load_runner()
    capture = (tmp_path / "OneDrive" / "cap").resolve()
    staging = (tmp_path / "stg").resolve()
    quarantine = (tmp_path / "q").resolve()
    output = (tmp_path / "out").resolve()
    capture.mkdir(parents=True)
    for path in (staging, quarantine, output):
        path.mkdir()
    with pytest.raises(runner.LiveEvidenceError, match="cloud_sync_path_segment"):
        runner.validate_evidence_roots(
            capture_root=capture,
            staging_root=staging,
            quarantine_root=quarantine,
            output_root=output,
            forbidden_persistence_roots=(),
        )


def test_rejects_forbidden_persistence_containment(tmp_path: Path) -> None:
    runner = _load_runner()
    forbidden = (tmp_path / "cloud-sync").resolve()
    capture = (forbidden / "cap").resolve()
    staging = (tmp_path / "stg").resolve()
    quarantine = (tmp_path / "q").resolve()
    output = (tmp_path / "out").resolve()
    capture.mkdir(parents=True)
    for path in (staging, quarantine, output):
        path.mkdir()
    with pytest.raises(runner.LiveEvidenceError, match="path_under_forbidden_root"):
        runner.validate_evidence_roots(
            capture_root=capture,
            staging_root=staging,
            quarantine_root=quarantine,
            output_root=output,
            forbidden_persistence_roots=(forbidden,),
        )


def test_no_default_output_path_in_cli() -> None:
    runner = _load_runner()
    parser = runner.build_arg_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["verify"])
    # All four roots required for verify.
    with pytest.raises(SystemExit):
        parser.parse_args(
            [
                "verify",
                "--capture-root",
                "C:/a",
                "--staging-root",
                "C:/b",
                "--quarantine-root",
                "C:/c",
            ]
        )


def test_acpx_resolution_records_version(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _load_runner()

    def _never_which(name: str) -> str | None:
        raise AssertionError(f"the runner must use the pinned acpx, not PATH lookup of {name}")

    monkeypatch.setattr(runner.shutil, "which", _never_which)
    monkeypatch.setattr(runner, "resolve_pinned_acpx", lambda: (["node", "C:/x/cli.js"], "0.23.0"))
    acpx, version = runner.resolve_acpx()
    assert acpx == ["node", "C:/x/cli.js"]
    assert version == "0.23.0"


def test_acpx_resolution_maps_pinned_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = _load_runner()

    def _unavailable() -> tuple[list[str], str]:
        raise runner.AcpxClientError("acpx 0.23.0 is not installed")

    monkeypatch.setattr(runner, "resolve_pinned_acpx", _unavailable)
    with pytest.raises(runner.LiveEvidenceError) as exc_info:
        runner.resolve_acpx()
    assert exc_info.value.code == "acpx_pinned_unavailable"


def _stub_drive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runner, *, exit_code: int) -> dict[str, object]:
    """Stub the launch gate around _drive_acpx_into_gate; record what is spawned and what is promoted."""
    import json
    from types import SimpleNamespace

    seen: dict[str, object] = {"promoted": []}

    class _Proc:
        returncode = exit_code

        def wait(self, timeout: float | None = None) -> int:
            return exit_code

        def poll(self) -> int:
            return exit_code

    def _spawn(*, command: list[str], cwd: Path, env: dict[str, str]) -> _Proc:
        seen["command"] = list(command)
        seen["config"] = json.loads((cwd / ".acpxrc.json").read_text(encoding="utf-8"))
        return _Proc()

    def _stream(process, *, stdout_path: Path, stderr_path: Path) -> None:
        stdout_path.write_text('{"jsonrpc":"2.0","id":1,"error":{"code":-32603}}\n', encoding="utf-8")
        stderr_path.write_text("", encoding="utf-8")

    def _promote(**kwargs: object) -> str:
        seen["promoted"].append(kwargs["artifact_role"])  # type: ignore[union-attr]
        return "record"

    monkeypatch.setattr(runner.shutil, "which", lambda name: r"C:\bin\optimus-agent.exe" if name == "optimus-agent" else None)
    monkeypatch.setattr(runner.LaunchEnvironmentSnapshot, "capture", lambda env: SimpleNamespace(values={}))
    monkeypatch.setattr(runner, "resolve_authorized_operator_paths", lambda **kwargs: object())
    monkeypatch.setattr(runner, "resolve_trusted_operator_roots", lambda **kwargs: SimpleNamespace(approval_runtime_root=tmp_path))
    monkeypatch.setattr(runner.KeyringApprovalStore, "open_existing", lambda **kwargs: SimpleNamespace(hmac_key=b"k"))
    monkeypatch.setattr(runner, "resolve_workspace_identity", lambda path: object())
    monkeypatch.setattr(runner, "resolve_launch_candidate", lambda **kwargs: SimpleNamespace(display_rows=()))
    monkeypatch.setattr(runner, "authorize_launch", lambda **kwargs: None)
    monkeypatch.setattr(runner, "spawn_agent_process", _spawn)
    monkeypatch.setattr(runner, "_stream_process_to_capture", _stream)
    monkeypatch.setattr(runner, "_promote_and_record", _promote)
    return seen


def _drive(runner, tmp_path: Path):
    from types import SimpleNamespace

    workspace = (tmp_path / "ws").resolve()
    workspace.mkdir()
    capture = (tmp_path / "cap").resolve()
    capture.mkdir()
    return workspace, lambda: runner._drive_acpx_into_gate(
        acpx=["node", "C:/x/cli.js"],
        workspace=workspace,
        roots=SimpleNamespace(capture_root=capture, output_root=capture),
        runtime=object(),
    )


def test_drive_acpx_names_the_agent_in_a_run_scoped_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _load_runner()
    seen = _stub_drive(monkeypatch, tmp_path, runner, exit_code=0)
    workspace, drive = _drive(runner, tmp_path)

    assert drive() == "record"
    command = seen["command"]
    assert isinstance(command, list)
    assert command[:2] == ["node", "C:/x/cli.js"]
    assert "--agent" not in command
    assert command[command.index("exec") - 1] == "optimus-redaction-gate"
    agent_argv = seen["config"]["agents"]["optimus-redaction-gate"]["argv"]
    assert agent_argv[0] == "C:/bin/optimus-agent.exe"
    assert "--launch-approval-id" not in agent_argv
    assert seen["promoted"] == ["acpx_session_stream"]
    assert not (workspace / ".acpxrc.json").exists()


def test_a_failed_acpx_run_is_kept_as_failure_output_not_session_evidence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _load_runner()
    seen = _stub_drive(monkeypatch, tmp_path, runner, exit_code=2)
    workspace, drive = _drive(runner, tmp_path)

    with pytest.raises(runner.LiveEvidenceError, match="acpx_exit_nonzero"):
        drive()
    assert seen["promoted"] == ["acpx_failure_output"]
    assert not (workspace / ".acpxrc.json").exists()


@pytest.mark.parametrize("entry", ["run_verify", "run_drive_acp_only"])
def test_a_one_shot_launch_handle_is_refused_before_anything_is_written(tmp_path: Path, entry: str) -> None:
    runner = _load_runner()
    roots = {name: tmp_path / name for name in ("capture_root", "staging_root", "quarantine_root", "output_root")}
    with pytest.raises(runner.LiveEvidenceError, match="launch_approval_handle_unsupported"):
        getattr(runner, entry)(**roots, workspace_root=tmp_path, launch_approval_id="approval-1")
    assert not any(path.exists() for path in roots.values())


def test_spawn_uses_shell_false(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runner = _load_runner()
    seen: dict[str, object] = {}

    class _Proc:
        def __init__(self) -> None:
            self.stdout = None
            self.stderr = None
            self.pid = 4242

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _popen(cmd: list[str], **kwargs: object):  # noqa: ANN001
        seen["cmd"] = cmd
        seen["shell"] = kwargs.get("shell")
        seen["env"] = kwargs.get("env")
        return _Proc()

    monkeypatch.setattr(runner.subprocess, "Popen", _popen)
    proc = runner.spawn_agent_process(
        command=[sys.executable, "-c", "print('ok')"],
        cwd=tmp_path,
        env={"PATH": "x"},
    )
    assert seen["shell"] is False
    assert "evidence_capture_root" not in (seen["env"] or {})
    assert proc.pid == 4242


def test_screenshot_approval_file_required(tmp_path: Path) -> None:
    runner = _load_runner()
    with pytest.raises(runner.LiveEvidenceError, match="screenshot_approval_required"):
        runner.load_screenshot_approval(tmp_path / "missing-approval.json")
