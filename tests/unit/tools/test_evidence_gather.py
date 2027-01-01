"""CLI ownership, parser surface, and Task-4 stage behavior."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.usefixtures("isolated_windows_known_folders")

from tools.tracked_repository_files import tracked_repository_files

REPO_ROOT = Path(__file__).resolve().parents[3]
ENTRY = REPO_ROOT / "tools" / "evidence_gather.py"
SUPPORT = REPO_ROOT / "tools" / "evidence_gather_support"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "evidence" / "scenarios" / "zed-session.toml"
PROMPT_INJECTION_RE = re.compile(r"prompt[_-]?inject", re.IGNORECASE)


def _tracked_python_files(pathspec: str) -> tuple[Path, ...]:
    return tuple(path for path in tracked_repository_files(REPO_ROOT, pathspecs=(pathspec,)) if path.suffix == ".py")


def _gather():
    import tools.evidence_gather as gather

    return gather


def test_entry_point_module_exists() -> None:
    assert ENTRY.is_file()
    assert not (SUPPORT / "__main__.py").exists()


def test_parser_exposes_exactly_seven_subcommands() -> None:
    gather = _gather()
    parser = gather.build_parser()
    sub = next(action for action in parser._actions if getattr(action, "choices", None))
    assert set(sub.choices) == {
        "validate",
        "prepare",
        "check",
        "collect",
        "classify",
        "redact",
        "inspect",
    }
    assert "all" not in sub.choices
    assert "run" not in sub.choices


def test_forbidden_commands_are_rejected() -> None:
    gather = _gather()
    with pytest.raises(SystemExit):
        gather.build_parser().parse_args(["all"])
    with pytest.raises(SystemExit):
        gather.build_parser().parse_args(["run"])


def test_no_destination_or_model_defaults_on_parser() -> None:
    gather = _gather()
    help_text = gather.build_parser().format_help().lower()
    assert "--model" not in help_text
    assert " all" not in f" {help_text} "
    prepare = gather.build_parser().parse_args(
        [
            "prepare",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str((REPO_ROOT / "tmp-capture").resolve()),
        ]
    )
    assert Path(prepare.capture_root).is_absolute()


def test_no_console_script_registration_for_evidence_gather() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    scripts = text.split("[project.scripts]", 1)[1].split("\n[", 1)[0]
    assert "evidence_gather" not in scripts
    assert "evidence-gather" not in scripts
    assert 'optimus-agent = "optimus.acp.__main__:main"' in scripts


def test_support_package_has_no_main_or_prompt_injection_ids() -> None:
    assert SUPPORT.is_dir()
    assert not (SUPPORT / "__main__.py").exists()
    offenders: list[str] = []
    for path in _tracked_python_files("tools/evidence_gather_support"):
        text = path.read_text(encoding="utf-8")
        if PROMPT_INJECTION_RE.search(text):
            offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert offenders == []


def test_only_entry_point_imports_support_from_outside() -> None:
    # Plan 11.7 v5: the standalone offline verifier reuses the shared contract/collector; it collects nothing.
    allowed = {ENTRY.resolve(), (REPO_ROOT / "tools" / "verify_plan117_v5_current_client_evidence.py").resolve()}
    offenders: list[str] = []
    for path in _tracked_python_files("src"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("tools.evidence_gather_support"):
                offenders.append(path.relative_to(REPO_ROOT).as_posix())
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("tools.evidence_gather_support"):
                        offenders.append(path.relative_to(REPO_ROOT).as_posix())
    for path in _tracked_python_files("tools"):
        if path.resolve() in allowed:
            continue
        if SUPPORT in path.parents or path.parent == SUPPORT:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("tools.evidence_gather_support"):
                offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert offenders == []


def test_validate_without_model_binding_fails_before_side_effects(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gather = _gather()
    code = gather.main(
        [
            "validate",
            "--scenario",
            str(FIXTURE.resolve()),
        ]
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "missing_binding" in err


def test_validate_with_model_binding_emits_content_free_summary(
    capsys: pytest.CaptureFixture[str],
) -> None:
    gather = _gather()
    code = gather.main(
        [
            "validate",
            "--scenario",
            str(FIXTURE.resolve()),
            "--bind",
            "model=operator-supplied",
        ]
    )
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["scenario_id"] == "zed-session"
    assert "scenario_sha256" in payload
    assert payload["client_adapter_id"] == "zed_acp_client"
    assert "operator-supplied" not in out  # content-free: no binding values


def test_prepare_and_check_are_digest_idempotent(tmp_path: Path) -> None:
    gather = _gather()
    capture = (tmp_path / "capture").resolve()
    scenario = str(FIXTURE.resolve())
    bind = ["--bind", "model=operator-supplied"]
    first = gather.main(["prepare", "--scenario", scenario, "--capture-root", str(capture), *bind])
    second = gather.main(["prepare", "--scenario", scenario, "--capture-root", str(capture), *bind])
    assert first == 0
    assert second == 0
    check = gather.main(["check", "--scenario", scenario, "--capture-root", str(capture), *bind])
    assert check == 0


def test_truncated_fixture_marker_fails_prepare_with_stable_code(tmp_path: Path) -> None:
    from evidence_handoff.collector.scenarios import load_scenario, resolve_bindings
    from tools.evidence_gather_support.common import HostError
    from tools.evidence_gather_support.fixtures import prepare_fixtures

    capture = (tmp_path / "capture").resolve()
    run_id = "run-truncated"
    run_dir = capture / run_id
    run_dir.mkdir(parents=True)
    marker = run_dir / "fixture-marker.json"
    # Simulate crash mid-write: on-disk bytes that are not a complete stage document.
    marker.write_text(
        '{"schema":"evidence-fixture-marker-v1","complete":tru',
        encoding="utf-8",
    )
    scenario = load_scenario(FIXTURE)
    bindings = resolve_bindings(scenario, ("model=operator-supplied",))
    with pytest.raises(HostError) as exc_info:
        prepare_fixtures(
            capture_root=capture,
            scenario=scenario,
            bindings=bindings,
            run_id=run_id,
        )
    assert exc_info.value.code in {"invalid_json", "partial_stage"}
    assert "Expecting" not in str(exc_info.value)
    assert "JSONDecode" not in type(exc_info.value).__name__


def test_truncated_fixture_marker_fails_check_without_claiming_ready(
    tmp_path: Path,
) -> None:
    from evidence_handoff.collector.scenarios import load_scenario
    from tools.evidence_gather_support.common import HostError
    from tools.evidence_gather_support.fixtures import run_preconditions

    capture = (tmp_path / "capture").resolve()
    run_id = "run-truncated-check"
    run_dir = capture / run_id
    run_dir.mkdir(parents=True)
    (run_dir / "fixture-marker.json").write_text(
        '{"schema":"evidence-fixture-marker-v1","complete":tru',
        encoding="utf-8",
    )
    scenario = load_scenario(FIXTURE)
    with pytest.raises(HostError) as exc_info:
        run_preconditions(capture_root=capture, scenario=scenario, run_id=run_id)
    assert exc_info.value.code in {"fixture_incomplete", "invalid_json", "partial_stage"}
    result = json.loads((run_dir / "precondition-result.json").read_text(encoding="utf-8"))
    assert result["complete"] is True
    assert "capture_root_ready" not in result["codes"]
    assert any(code in {"fixture_incomplete", "invalid_json", "partial_stage", "fixture_missing"} for code in result["codes"])


def test_fixture_stage_writes_use_atomic_json_helpers() -> None:
    text = (SUPPORT / "fixtures.py").read_text(encoding="utf-8")
    assert "_atomic_write_json" in text
    assert "_read_complete_json" in text
    assert ".write_text(" not in text


def test_unknown_adapter_fails_before_fixture_mutation(tmp_path: Path) -> None:
    gather = _gather()
    scenario_path = tmp_path / "bad.toml"
    text = FIXTURE.read_text(encoding="utf-8").replace(
        'adapter_id = "hermetic_user_data_fixture"',
        'adapter_id = "unknown_fixture"',
    )
    scenario_path.write_text(text, encoding="utf-8")
    capture = (tmp_path / "capture").resolve()
    code = gather.main(
        [
            "prepare",
            "--scenario",
            str(scenario_path.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
        ]
    )
    assert code == 2
    assert not any(capture.rglob("*")) if capture.exists() else True


def test_classify_handler_is_registered_not_stage_unavailable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gather = _gather()
    capture = (tmp_path / "capture").resolve()
    capture.mkdir()
    # Missing run dir fails after dispatch — proves classify is no longer unavailable.
    code = gather.main(
        [
            "classify",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--result",
            str((tmp_path / "result.json").resolve()),
            "--bind",
            "model=operator-supplied",
        ]
    )
    err = capsys.readouterr().err
    assert code == 2
    assert "stage_unavailable" not in err
    assert "run_dir_missing" in err


def _seed_classify_batches(
    context: RunContext,
    run_dir: Path,
    *,
    with_crash: bool = False,
) -> None:
    from evidence_handoff.collector.bundles import write_raw_bundle

    batches: list[CollectionBatch] = []
    acp_rel = "artifacts/acp-debug-suffix.ndjson"
    acp_path = run_dir / acp_rel
    acp_path.parent.mkdir(parents=True, exist_ok=True)
    acp_body = b'{"type":"agent_message_chunk"}\n'
    acp_path.write_bytes(acp_body)
    acp_digest = hashlib.sha256(acp_body).hexdigest()
    batches.append(
        CollectionBatch(
            collector_id="acp_stream_collector",
            contract_version="v1",
            observations=(
                Observation(
                    schema="evidence-observation-v1",
                    scenario_id=context.scenario_id,
                    run_id=context.run_id,
                    collector_id="acp_stream_collector",
                    sequence=0,
                    monotonic_offset_ns=10,
                    observed_at="1970-01-01T00:00:00Z",
                    observation_kind="completion_event",
                    correlation=(("session_id", "s1"), ("request_id", "1"), ("run_id", "s1:1")),
                    artifact_role="acp_debug_suffix",
                    artifact_sha256=acp_digest,
                    reason_code=None,
                ),
            ),
            artifacts=(
                CapturedArtifact(
                    role="acp_debug_suffix",
                    media_type="application/x-ndjson",
                    relative_locator=acp_rel,
                    sha256=acp_digest,
                    size_bytes=len(acp_body),
                ),
            ),
        )
    )
    if with_crash:
        crash_rel = "artifacts/zed/crash.dmp"
        crash_path = run_dir / crash_rel
        crash_path.parent.mkdir(parents=True, exist_ok=True)
        crash_body = b"MDMP" + b"\x00" * 12
        crash_path.write_bytes(crash_body)
        crash_digest = hashlib.sha256(crash_body).hexdigest()
        batches.append(
            CollectionBatch(
                collector_id="zed_crash_collector",
                contract_version="v1",
                observations=(
                    Observation(
                        schema="evidence-observation-v1",
                        scenario_id=context.scenario_id,
                        run_id=context.run_id,
                        collector_id="zed_crash_collector",
                        sequence=0,
                        monotonic_offset_ns=200,
                        observed_at="1970-01-01T00:00:00Z",
                        observation_kind="artifact_captured",
                        correlation=(),
                        artifact_role="zed_process_dump",
                        artifact_sha256=crash_digest,
                        reason_code=None,
                    ),
                ),
                artifacts=(
                    CapturedArtifact(
                        role="zed_process_dump",
                        media_type="application/octet-stream",
                        relative_locator=crash_rel,
                        sha256=crash_digest,
                        size_bytes=len(crash_body),
                    ),
                ),
            )
        )
    write_raw_bundle(context=context, batches=tuple(batches))


def test_classify_without_render_stays_indeterminate(tmp_path: Path) -> None:
    gather = _gather()
    capture, _workspace, run_dir, context, _ = _prepare_run(tmp_path)
    _seed_classify_batches(context, run_dir)
    result = (tmp_path / "classify-result.json").resolve()
    assert (
        gather.main(
            [
                "classify",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--result",
                str(result),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    classified = json.loads(result.read_text(encoding="utf-8"))
    assert classified["schema"] == "evidence-classify-result-v1"
    assert classified["outcome"] == Outcome.INDETERMINATE.value
    provisional = json.loads((run_dir / "provisional-result.json").read_text(encoding="utf-8"))
    assert provisional["outcome"] == Outcome.INDETERMINATE.value


def test_classify_with_crash_batch_yields_client_crashed(tmp_path: Path) -> None:
    gather = _gather()
    capture, _workspace, run_dir, context, _ = _prepare_run(tmp_path)
    _seed_classify_batches(context, run_dir, with_crash=True)
    result = (tmp_path / "classify-result.json").resolve()
    assert (
        gather.main(
            [
                "classify",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--result",
                str(result),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    classified = json.loads(result.read_text(encoding="utf-8"))
    assert classified["outcome"] == Outcome.CLIENT_CRASHED.value


def test_classify_render_then_crash_yields_rendered_then_crashed(tmp_path: Path) -> None:
    gather = _gather()
    capture, _workspace, run_dir, context, _ = _prepare_run(tmp_path)
    _seed_classify_batches(context, run_dir, with_crash=True)
    render_digest = "b" * 64
    render_path = (tmp_path / "render-observation.json").resolve()
    render_path.write_text(
        json.dumps(
            {
                "schema": "evidence-render-observation-v1",
                "complete": True,
                "scenario_id": context.scenario_id,
                "run_id": context.run_id,
                "detector_id": "render_detector",
                "artifact_sha256": render_digest,
                "starts_at_ns": 50,
                "ends_at_ns": 60,
                "assertion_provenance": "scenario-detector",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    result = (tmp_path / "classify-result.json").resolve()
    assert (
        gather.main(
            [
                "classify",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--result",
                str(result),
                "--render-observation",
                str(render_path),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    classified = json.loads(result.read_text(encoding="utf-8"))
    assert classified["outcome"] == Outcome.RENDERED_THEN_CRASHED.value


def test_detectors_refuse_render_observed_in_batch() -> None:
    from tools.evidence_gather_support import detectors as detectors_mod
    from tools.evidence_gather_support.common import HostError

    context = RunContext(
        schema="evidence-run-v1",
        scenario_id="zed-session",
        run_id="run-x",
        scenario_sha256="a" * 64,
        capture_root=Path("/tmp/capture"),
        monotonic_origin_ns=1,
    )
    batch = CollectionBatch(
        collector_id="dwm_capture_collector",
        contract_version="v1",
        observations=(
            Observation(
                schema="evidence-observation-v1",
                scenario_id=context.scenario_id,
                run_id=context.run_id,
                collector_id="dwm_capture_collector",
                sequence=0,
                monotonic_offset_ns=1,
                observed_at="1970-01-01T00:00:00Z",
                observation_kind="render_observed",
                correlation=(),
                artifact_role="screenshot",
                artifact_sha256="c" * 64,
                reason_code=None,
            ),
        ),
        artifacts=(),
    )
    with pytest.raises(HostError) as exc:
        detectors_mod.detect_claims(context=context, batches=(batch,))
    assert exc.value.code == "render_claim_forbidden"


def test_live_markers_are_registered_and_excluded_by_default() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for marker in (
        "requires_acpx",
        "requires_zed",
        "requires_windows_desktop",
        "evidence_investigation",
    ):
        assert marker in text
    addopts = text.split("addopts", 1)[1].split("]", 1)[0]
    for marker in (
        "requires_acpx",
        "requires_zed",
        "requires_windows_desktop",
        "evidence_investigation",
    ):
        assert f"not {marker}" in addopts or marker in addopts
    # Default selection must exclude the new live markers.
    assert "not requires_acpx" in text
    assert "not requires_zed" in text
    assert "not requires_windows_desktop" in text
    assert "not evidence_investigation" in text


# --- Task 5: NDJSON / ACP / completion / collect ---


def _exit_event(
    *,
    request_id: str = "req-1",
    method: str = "session/prompt",
    has_error: bool = False,
    session_id: str = "debug_abc",
    timestamp: int = 1_000,
) -> dict:
    return {
        "sessionId": session_id,
        "timestamp": timestamp,
        "location": "server.py:process_request:exit",
        "message": "client request handled",
        "data": {
            "request_id": request_id,
            "method": method,
            "has_error": has_error,
            "stop_reason": None if has_error else "end_turn",
        },
        "hypothesisId": "H4",
        "runId": "pre-fix",
    }


def _prompt_entry(
    *,
    session_id: str = "session-aaa",
    request_id: str = "req-1",
    run_id: str = "session-aaa:req-1",
    timestamp: int = 900,
    debug_session_id: str = "debug_abc",
) -> dict:
    return {
        "sessionId": debug_session_id,
        "timestamp": timestamp,
        "location": "spec.py:_handle_session_prompt:entry",
        "message": "session prompt",
        "data": {
            "session_id": session_id,
            "request_id": request_id,
            "run_id": run_id,
        },
        "hypothesisId": "H4",
        "runId": "pre-fix",
    }


def test_ndjson_records_pre_run_byte_offset_and_file_identity(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod

    path = tmp_path / "debug-acp.ndjson"
    path.write_text('{"location":"older"}\n', encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    assert snap.byte_offset == path.stat().st_size
    assert snap.identity.size_bytes == path.stat().st_size
    assert snap.identity.path == path.resolve()


def test_ndjson_extracts_ordered_suffix_only(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod

    path = tmp_path / "debug-acp.ndjson"
    older = json.dumps({"location": "older", "timestamp": 1}, separators=(",", ":"))
    newer = json.dumps({"location": "newer", "timestamp": 2}, separators=(",", ":"))
    path.write_text(older + "\n", encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(newer + "\n")
    records = ndjson_mod.read_ordered_suffix(path, snap)
    assert [item["location"] for item in records] == ["newer"]


def test_ndjson_rejects_partial_final_record(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    path = tmp_path / "debug-acp.ndjson"
    path.write_text("", encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    path.write_text('{"location":"partial"', encoding="utf-8")
    with pytest.raises(HostError) as exc_info:
        ndjson_mod.read_ordered_suffix(path, snap)
    assert exc_info.value.code == "partial_ndjson_record"


def test_ndjson_rejects_malformed_interior_record(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    path = tmp_path / "debug-acp.ndjson"
    path.write_text("", encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    path.write_text('{not-json}\n{"location":"ok"}\n', encoding="utf-8")
    with pytest.raises(HostError) as exc_info:
        ndjson_mod.read_ordered_suffix(path, snap)
    assert exc_info.value.code == "malformed_ndjson_record"


def test_ndjson_rejects_rotation_or_replacement(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    path = tmp_path / "debug-acp.ndjson"
    path.write_text('{"a":1}\n{"a":2}\n', encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    path.write_text('{"r":1}\n', encoding="utf-8")
    with pytest.raises(HostError) as exc_info:
        ndjson_mod.read_ordered_suffix(path, snap)
    assert exc_info.value.code in {"ndjson_rotated", "ndjson_identity_changed"}


def test_ndjson_rejects_foreign_suffix_session(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    path = tmp_path / "debug-acp.ndjson"
    path.write_text("", encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    foreign = _exit_event(session_id="debug_foreign")
    path.write_text(json.dumps(foreign, separators=(",", ":")) + "\n", encoding="utf-8")
    records = ndjson_mod.read_ordered_suffix(path, snap)
    with pytest.raises(HostError) as exc_info:
        ndjson_mod.normalize_completion(
            records,
            correlate_session_id="session-aaa",
            correlate_request_id="req-1",
            correlate_run_id="session-aaa:req-1",
            expected_debug_session_id="debug_abc",
        )
    assert exc_info.value.code == "foreign_ndjson_suffix"


def test_ndjson_bounded_reads_do_not_load_prefix(tmp_path: Path) -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod

    path = tmp_path / "debug-acp.ndjson"
    prefix = (("x" * 1024) + "\n") * 8
    path.write_text(prefix, encoding="utf-8")
    snap = ndjson_mod.snapshot_source(path)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"location": "tail"}, separators=(",", ":")) + "\n")
    records = ndjson_mod.read_ordered_suffix(path, snap)
    assert [item["location"] for item in records] == ["tail"]
    # Suffix-only: digest of the full file must differ from suffix digest.
    full = hashlib.sha256(path.read_bytes()).hexdigest()
    assert ndjson_mod.suffix_sha256(path, snap) != full
    assert len(records) == 1


def test_acp_argument_vector_ownership_and_shell_false(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import acp as acp_mod
    from tools.evidence_gather_support.common import HostError

    seen: dict[str, object] = {}

    def fake_popen(command, **kwargs):
        seen["command"] = list(command)
        seen["shell"] = kwargs.get("shell")

        class Proc:
            returncode = 0

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

            def communicate(self, timeout=None):
                return ("", "")

            def kill(self):
                return None

            stdout = None
            stderr = None

        return Proc()

    monkeypatch.setattr(acp_mod.process_tree, "popen", fake_popen)

    acpx = ["node", "C:/x/cli.js"]
    workspace = Path(r"D:\ws").resolve()
    agent = Path(r"D:\bin\optimus-agent.exe").resolve()
    agent_argv = acp_mod.build_agent_argv(
        workspace_root=workspace,
        agent_executable=agent,
        launch_session_id="launch-1",
        launch_approval_id="approval-1",
    )
    assert agent_argv[0] == agent.as_posix()
    assert agent_argv[agent_argv.index("--workspace-root") + 1] == workspace.as_posix()
    assert agent_argv[-2:] == ["--launch-approval-id", "approval-1"]
    assert "--no-auto-start" not in agent_argv

    command = acp_mod.build_acpx_command(acpx=acpx, workspace_root=workspace, agent=[acp_mod.AGENT_NAME], prompt="ping")
    assert command == [*acpx, "--format", "json", "--approve-all", "--cwd", str(workspace), acp_mod.AGENT_NAME, "exec", "ping"]
    # acpx 0.23 takes the agent's argv from .acpxrc.json; the acpx command carries only its name.
    assert "--agent" not in command
    assert "approval-1" not in command and agent.as_posix() not in command
    assert "shell" not in {part.lower() for part in command}
    assert all(not part.startswith("%") for part in command)
    for bad_prompt in ("", "a\nb", "a\rb", "a\x00b"):
        with pytest.raises(HostError) as invalid:
            acp_mod.build_acpx_command(acpx=acpx, workspace_root=workspace, agent=["x"], prompt=bad_prompt)
        assert invalid.value.code == "invalid_prompt"

    acp_mod.spawn_acpx(command=command, cwd=workspace, env={}, timeout_seconds=5)
    assert seen["shell"] is False
    assert seen["command"] == command

    monkeypatch.setattr(acp_mod, "resolve_pinned_acpx", lambda: (acpx, "0.23.0"))
    assert acp_mod.resolve_acpx() == (acpx, "0.23.0")

    def unavailable() -> tuple[list[str], str]:
        raise acp_mod.AcpxClientError("acpx 0.23.0 is not installed")

    monkeypatch.setattr(acp_mod, "resolve_pinned_acpx", unavailable)
    with pytest.raises(HostError) as missing:
        acp_mod.resolve_acpx()
    assert missing.value.code == "acpx_pinned_unavailable"


@pytest.mark.parametrize("kill_fails", [False, True], ids=["cleaned-up", "cleanup-incomplete"])
def test_acp_process_timeout_is_content_free(monkeypatch: pytest.MonkeyPatch, kill_fails: bool) -> None:
    from tools.evidence_gather_support import acp as acp_mod
    from tools.evidence_gather_support.common import HostError

    class Proc:
        returncode = None

        def poll(self):
            return None

        def wait(self, timeout=None):
            if self.returncode is not None:
                return self.returncode
            raise acp_mod.subprocess.TimeoutExpired(cmd=["acpx"], timeout=timeout)

        def kill(self):
            self.returncode = -9
            return None

        stdout = None
        stderr = None

    monkeypatch.setattr(acp_mod.process_tree, "popen", lambda *a, **k: Proc())

    def kill_tree(process):
        if kill_fails:
            raise OSError("unpublished process detail")
        process.kill()

    monkeypatch.setattr(acp_mod.process_tree, "kill_tree", kill_tree)
    with pytest.raises(HostError) as exc_info:
        acp_mod.spawn_acpx(
            command=["acpx", "exec", "x"],
            cwd=Path(".").resolve(),
            env={},
            timeout_seconds=1,
        )
    expected = "acpx_timeout_cleanup_incomplete" if kill_fails else "acpx_timeout"
    assert str(exc_info.value) == expected


@pytest.mark.parametrize("capture", [False, True], ids=["discard", "capture-files"])
def test_spawn_acpx_timeout_stops_descendant_holding_pipes(tmp_path: Path, capture: bool) -> None:
    import sys
    import time

    from tests.support.concurrency import DescendantRecorder, assert_descendants_killed
    from tests.support.fault_injection import descendant_tree
    from tools.evidence_gather_support import acp as acp_mod
    from tools.evidence_gather_support.common import HostError

    script, _ = descendant_tree(tmp_path, "parent-exited", sleep_seconds=13)
    roles = ("grandchild",)
    output = tmp_path / "stdout.txt" if capture else None
    error = tmp_path / "stderr.txt" if capture else None
    with DescendantRecorder(tmp_path, roles) as recorder:
        started = time.monotonic()
        with pytest.raises(HostError) as failure:
            acp_mod.spawn_acpx(
                command=[sys._base_executable, "-c", script],
                cwd=tmp_path,
                env=acp_mod.host_process_env(),
                timeout_seconds=2,
                stdout_path=output,
                stderr_path=error,
            )
        elapsed = time.monotonic() - started
        assert elapsed < 8, f"acpx cleanup took {elapsed:.3f}s"
        assert failure.value.code == "acpx_timeout"
        assert_descendants_killed(recorder, roles, deadline=started + 8, what="acpx timeout")


def test_completion_matches_exact_location_and_correlation() -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod

    records = (_prompt_entry(), _exit_event())
    claim = ndjson_mod.normalize_completion(
        records,
        correlate_session_id="session-aaa",
        correlate_request_id="req-1",
        correlate_run_id="session-aaa:req-1",
        expected_debug_session_id="debug_abc",
        scenario_id="zed-session",
        run_id="collector-run-1",
        evidence_sha256=("a" * 64,),
    )
    assert claim.claim_kind.value == "completion_observed"
    assert claim.reason_code == "ok"


def test_discover_unique_completion_reads_sole_pair() -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod

    session, request, run, debug = ndjson_mod.discover_unique_completion((_prompt_entry(), _exit_event()))
    assert session == "session-aaa"
    assert request == "req-1"
    assert run == "session-aaa:req-1"
    assert debug == "debug_abc"


def test_discover_unique_completion_rejects_later_foreign_session() -> None:
    """Auto mode must not silently attribute a later foreign pair to this collect."""
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    records = (
        _prompt_entry(timestamp=1000),
        _exit_event(timestamp=1010),
        _prompt_entry(
            session_id="foreign-session",
            request_id="foreign-req",
            run_id="foreign-run",
            timestamp=2000,
            debug_session_id="debug-foreign",
        ),
        _exit_event(
            request_id="foreign-req",
            session_id="debug-foreign",
            timestamp=2010,
        ),
    )
    with pytest.raises(HostError) as exc_info:
        result = ndjson_mod.discover_unique_completion(records)
        # If discovery wrongly returns instead of failing, surface the foreign pick.
        raise AssertionError(f"expected fail-closed, got {result!r}")
    assert exc_info.value.code == "completion_ambiguous"


def test_host_process_env_excludes_optimus_secrets() -> None:
    from tools.evidence_gather_support import acp as acp_mod

    env = acp_mod.host_process_env(
        {
            "PATH": "C:\\Windows\\System32",
            "OPTIMUS_API_KEY": "secret-must-not-pass",  # pragma: allowlist secret - Synthetic OPTIMUS key canary verifies the subprocess environment does not receive private values
            "OPENAI_API_KEY": "also-secret",  # pragma: allowlist secret - Synthetic OPENAI key canary verifies the subprocess environment does not receive private values
            "SYSTEMROOT": "C:\\Windows",
        }
    )
    assert env == {"PATH": "C:\\Windows\\System32", "SYSTEMROOT": "C:\\Windows"}
    assert "OPTIMUS_API_KEY" not in env


def test_completion_rejects_error_bearing_and_older_events() -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as err:
        ndjson_mod.normalize_completion(
            (_prompt_entry(), _exit_event(has_error=True)),
            correlate_session_id="session-aaa",
            correlate_request_id="req-1",
            correlate_run_id="session-aaa:req-1",
            expected_debug_session_id="debug_abc",
            scenario_id="zed-session",
            run_id="collector-run-1",
            evidence_sha256=("a" * 64,),
        )
    assert err.value.code == "completion_has_error"

    with pytest.raises(HostError) as older:
        ndjson_mod.normalize_completion(
            (_prompt_entry(timestamp=2_000), _exit_event(timestamp=1_000)),
            correlate_session_id="session-aaa",
            correlate_request_id="req-1",
            correlate_run_id="session-aaa:req-1",
            expected_debug_session_id="debug_abc",
            scenario_id="zed-session",
            run_id="collector-run-1",
            evidence_sha256=("a" * 64,),
        )
    assert older.value.code in {"completion_ordering", "completion_ambiguous", "completion_missing"}


def test_completion_never_creates_render_observed() -> None:
    from evidence_handoff.collector.models import ClaimKind
    from tools.evidence_gather_support import ndjson as ndjson_mod

    records = (_prompt_entry(), _exit_event())
    claim = ndjson_mod.normalize_completion(
        records,
        correlate_session_id="session-aaa",
        correlate_request_id="req-1",
        correlate_run_id="session-aaa:req-1",
        expected_debug_session_id="debug_abc",
        scenario_id="zed-session",
        run_id="collector-run-1",
        evidence_sha256=("a" * 64,),
    )
    assert claim.claim_kind is ClaimKind.COMPLETION_OBSERVED
    assert claim.claim_kind is not ClaimKind.RENDER_OBSERVED


def test_completion_requires_correlating_prompt_not_request_id_alone() -> None:
    from tools.evidence_gather_support import ndjson as ndjson_mod
    from tools.evidence_gather_support.common import HostError

    # Bare exit with matching request_id but foreign run_id and no prompt entry.
    with pytest.raises(HostError) as exc_info:
        ndjson_mod.normalize_completion(
            (_exit_event(request_id="req-1"),),
            correlate_session_id="session-aaa",
            correlate_request_id="req-1",
            correlate_run_id="totally-different-foreign-run-id",
            expected_debug_session_id="debug_abc",
            scenario_id="zed-session",
            run_id="collector-run-1",
            evidence_sha256=("a" * 64,),
        )
    assert exc_info.value.code in {
        "completion_correlation_missing",
        "completion_missing",
        "foreign_completion",
    }

    # Prompt present but run_id does not match correlate_run_id.
    with pytest.raises(HostError) as foreign:
        ndjson_mod.normalize_completion(
            (
                _prompt_entry(run_id="session-aaa:req-1"),
                _exit_event(request_id="req-1"),
            ),
            correlate_session_id="session-aaa",
            correlate_request_id="req-1",
            correlate_run_id="foreign-run",
            expected_debug_session_id="debug_abc",
            scenario_id="zed-session",
            run_id="collector-run-1",
            evidence_sha256=("a" * 64,),
        )
    assert foreign.value.code in {
        "completion_correlation_missing",
        "completion_missing",
        "foreign_completion",
    }


def test_spawn_acpx_drains_pipes_instead_of_deadlocking(tmp_path: Path) -> None:
    """Large stdout must not hang spawn_acpx for the full timeout window.

    The spawn runs on a named thread with a long timeout. A spawn that stopped draining would
    still be blocked at the check, and the report would show the frame it is blocked in.
    """
    import os
    import sys
    import threading

    from tests.support.concurrency import assert_threads_stopped
    from tools.evidence_gather_support import acp as acp_mod

    script = tmp_path / "big_stdout.py"
    script.write_text(
        "import sys\nsys.stdout.write('x' * 300_000)\nsys.stdout.flush()\nsys.stderr.write('y' * 10_000)\nsys.stderr.flush()\n",
        encoding="utf-8",
    )
    # Inherit a minimal host env so the real interpreter can start; this case
    # is about pipe draining, not launch-env cleanliness.
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        in {
            "PATH",
            "SYSTEMROOT",
            "WINDIR",
            "PATHEXT",
            "TEMP",
            "TMP",
            "USERPROFILE",
            "HOME",
            "PYTHONPATH",
            "SYSTEMDRIVE",
            "COMSPEC",
        }
    }
    codes: list[int] = []
    worker = threading.Thread(
        target=lambda: codes.append(
            acp_mod.spawn_acpx(
                command=[sys.executable, str(script.resolve())],
                cwd=tmp_path.resolve(),
                env=env,
                timeout_seconds=60,
            )
        ),
        name="spawn-acpx-chatty-child",
        daemon=True,
    )
    worker.start()
    worker.join(30)
    assert_threads_stopped([worker], "spawn_acpx with a child writing 310 KB to its pipes")
    assert codes == [0]


def test_collect_handler_is_registered_not_stage_unavailable(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = _gather()
    capture = (tmp_path / "capture").resolve()
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    agent = (tmp_path / "optimus-agent").resolve()
    agent.write_text("#!/bin/true\n", encoding="utf-8")
    ndjson_path = workspace / ".optimus" / "debug-acp.ndjson"
    ndjson_path.parent.mkdir(parents=True)
    ndjson_path.write_text("", encoding="utf-8")

    prepare = gather.main(
        [
            "prepare",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
        ]
    )
    assert prepare == 0
    assert (
        gather.main(
            [
                "check",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )

    from tools.evidence_gather_support import acp as acp_mod

    monkeypatch.setattr(acp_mod, "resolve_acpx", lambda: (["node", "C:/x/cli.js"], "0.23.0"))

    def fake_spawn(*, command, cwd, env, timeout_seconds):
        entry = _prompt_entry()
        exit_event = _exit_event()
        with ndjson_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
            handle.write(json.dumps(exit_event, separators=(",", ":")) + "\n")
        return 0

    monkeypatch.setattr(acp_mod, "spawn_acpx", fake_spawn)
    monkeypatch.setattr(
        acp_mod,
        "build_acpx_command",
        lambda **kwargs: ["acpx", "--format", "json", "exec", "ping"],
    )

    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "session-aaa",
            "--correlate-request-id",
            "req-1",
            "--correlate-run-id",
            "session-aaa:req-1",
            "--debug-session-id",
            "debug_abc",
        ]
    )
    err = capsys.readouterr().err
    assert "stage_unavailable" not in err
    assert code == 0


def test_collect_auto_correlation_discovers_unique_pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gather = _gather()
    capture = (tmp_path / "capture").resolve()
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    agent = (tmp_path / "optimus-agent").resolve()
    agent.write_text("#!/bin/true\n", encoding="utf-8")
    ndjson_path = workspace / ".optimus" / "debug-acp.ndjson"
    ndjson_path.parent.mkdir(parents=True)
    ndjson_path.write_text("", encoding="utf-8")
    assert (
        gather.main(
            [
                "prepare",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )

    from tools.evidence_gather_support import acp as acp_mod

    monkeypatch.setattr(acp_mod, "resolve_acpx", lambda: (["node", "C:/x/cli.js"], "0.23.0"))

    seen: dict[str, object] = {}

    def fake_spawn(*, command, cwd, env, timeout_seconds):
        assert "OPTIMUS_API_KEY" not in env
        assert "PATH" in env or env == acp_mod.host_process_env()
        seen["command"] = list(command)
        seen["config"] = json.loads((workspace / ".acpxrc.json").read_text(encoding="utf-8"))
        with ndjson_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(_prompt_entry(), separators=(",", ":")) + "\n")
            handle.write(json.dumps(_exit_event(), separators=(",", ":")) + "\n")
        return 0

    monkeypatch.setattr(acp_mod, "spawn_acpx", fake_spawn)
    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "auto",
            "--correlate-request-id",
            "auto",
            "--correlate-run-id",
            "auto",
            "--debug-session-id",
            "auto",
            "--no-auto-start",
        ]
    )
    assert code == 0
    command = seen["command"]
    assert isinstance(command, list)
    assert command[:2] == ["node", "C:/x/cli.js"]
    assert "--agent" not in command
    assert command[command.index("exec") - 1] == acp_mod.AGENT_NAME
    agent_argv = seen["config"]["agents"][acp_mod.AGENT_NAME]["argv"]
    assert agent_argv[0] == agent.as_posix()
    assert "--no-auto-start" in agent_argv
    assert "--no-auto-start" not in command
    assert not (workspace / ".acpxrc.json").exists()


def test_collect_refuses_to_overwrite_an_existing_acpx_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = _gather()
    capture, workspace, agent, ndjson_path = _prepare_collect_workspace(tmp_path)
    assert (
        gather.main(["prepare", "--scenario", str(FIXTURE.resolve()), "--capture-root", str(capture), "--bind", "model=operator-supplied"])
        == 0
    )
    _stub_acp_for_collect(monkeypatch, ndjson_path)
    from tools.evidence_gather_support import acp as acp_mod

    def must_not_spawn(**_kwargs):
        raise AssertionError("acpx must not start when the run's agent config cannot be written")

    monkeypatch.setattr(acp_mod, "spawn_acpx", must_not_spawn)
    operator_config = workspace / ".acpxrc.json"
    operator_config.write_text('{"agents": {}}\n', encoding="utf-8")

    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "auto",
            "--correlate-request-id",
            "auto",
            "--correlate-run-id",
            "auto",
            "--debug-session-id",
            "auto",
        ]
    )
    assert code == 2
    assert capsys.readouterr().err.strip().splitlines()[-1] == "acpx_agent_config_refused"
    assert operator_config.read_text(encoding="utf-8") == '{"agents": {}}\n'


def test_collect_refuses_a_one_shot_launch_handle_before_anything_is_written(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handle would have to go into the workspace .acpxrc.json; a durable approval is the supported path."""
    gather = _gather()
    capture, workspace, agent, ndjson_path = _prepare_collect_workspace(tmp_path)
    assert (
        gather.main(["prepare", "--scenario", str(FIXTURE.resolve()), "--capture-root", str(capture), "--bind", "model=operator-supplied"])
        == 0
    )
    from tools.evidence_gather_support import acp as acp_mod

    monkeypatch.setattr(acp_mod, "resolve_acpx", pytest.fail)
    monkeypatch.setattr(acp_mod, "spawn_acpx", pytest.fail)
    # The folders a collection would write to: the capture root, the workspace (its .acpxrc.json) and its .optimus.
    folders = (capture, workspace, ndjson_path.parent)

    def listing() -> dict[Path, list[str]]:
        return {folder: sorted(entry.name for entry in folder.iterdir()) for folder in folders}

    before = listing()

    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "auto",
            "--correlate-request-id",
            "auto",
            "--correlate-run-id",
            "auto",
            "--debug-session-id",
            "auto",
            "--launch-approval-id",
            "one-shot-handle",
        ]
    )
    assert code == 2
    assert capsys.readouterr().err.strip().splitlines()[-1] == "launch_approval_handle_unsupported"
    assert listing() == before
    assert ndjson_path.read_text(encoding="utf-8") == ""


@pytest.mark.parametrize("echo_to_trace", [False, True], ids=("success", "handle-in-evidence"))
def test_collect_keeps_a_valid_one_shot_handle_on_the_private_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], echo_to_trace: bool
) -> None:
    import sys

    from tools.acpx_runner_cli import OneShotAcpxLaunch
    from tools.evidence_gather_support import acp as acp_mod

    gather = _gather()
    capture, workspace, agent, trace = _prepare_collect_workspace(tmp_path)
    assert (
        gather.main(["prepare", "--scenario", str(FIXTURE.resolve()), "--capture-root", str(capture), "--bind", "model=operator-supplied"])
        == 0
    )
    config = workspace / ".acpxrc.json"
    config.write_text("operator's client configuration", encoding="utf-8")
    handle = "p996_" + "B" * 43
    seen: list[object] = []
    program = """
import json, sys
from pathlib import Path
value = sys.stdin.read()
assert value == "p996_" + "B" * 43
rows = json.loads(sys.argv[2])
if sys.argv[3] == "echo":
    rows[0]["syntheticUnexpectedField"] = value
with Path(sys.argv[1]).open("a", encoding="utf-8") as trace:
    for row in rows:
        print(json.dumps(row), file=trace)
"""
    handoff = OneShotAcpxLaunch(
        (
            sys.executable,
            "-I",
            "-c",
            program,
            str(trace),
            json.dumps([_prompt_entry(), _exit_event()]),
            "echo" if echo_to_trace else "normal",
        ),
        handle,
    )

    def prepare_handoff(**kwargs):
        seen.append(kwargs["handle"])
        assert handle not in kwargs["agent_argv"]
        return handoff

    monkeypatch.setattr(acp_mod, "resolve_acpx", pytest.fail)
    cli_path = tmp_path / "pinned-client" / "dist" / "cli.js"
    monkeypatch.setattr(gather, "pinned_acpx_command", lambda: ["node", str(cli_path)])
    monkeypatch.setattr(gather, "pinned_acpx_version", lambda: "0.23.0")
    monkeypatch.setattr(gather, "one_shot_acpx", prepare_handoff)
    assert gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(trace),
            "--correlate-session-id",
            "auto",
            "--correlate-request-id",
            "auto",
            "--correlate-run-id",
            "auto",
            "--debug-session-id",
            "auto",
            "--launch-approval-id",
            handle,
        ]
    ) == (2 if echo_to_trace else 0)
    assert seen == [handle]
    if echo_to_trace:
        assert capsys.readouterr().err.strip().splitlines()[-1] == "launch_handle_in_evidence"
        assert not list(capture.rglob("collect-result.json"))
        assert not list(capture.rglob("acp-debug-suffix.ndjson"))
        assert config.read_text(encoding="utf-8") == "operator's client configuration"
        return
    (result_path,) = capture.rglob("collect-result.json")
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result["acpx_path_digest"] == hashlib.sha256(str(cli_path.with_name("runtime.js")).encode("utf-8")).hexdigest()
    assert config.read_text(encoding="utf-8") == "operator's client configuration"
    assert all(handle.encode() not in item.read_bytes() for item in capture.rglob("*") if item.is_file())


# --- Task 6: Zed crash-log collection ---


def _minidump_header() -> bytes:
    return b"MDMP" + (b"\x00" * 28)


def _prepare_collect_workspace(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    capture = (tmp_path / "capture").resolve()
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    agent = (tmp_path / "optimus-agent").resolve()
    agent.write_text("#!/bin/true\n", encoding="utf-8")
    ndjson_path = workspace / ".optimus" / "debug-acp.ndjson"
    ndjson_path.parent.mkdir(parents=True)
    ndjson_path.write_text("", encoding="utf-8")
    return capture, workspace, agent, ndjson_path


def _stub_acp_for_collect(monkeypatch: pytest.MonkeyPatch, ndjson_path: Path) -> None:
    from tools.evidence_gather_support import acp as acp_mod

    monkeypatch.setattr(acp_mod, "resolve_acpx", lambda: (["node", "C:/x/cli.js"], "0.23.0"))

    def fake_spawn(*, command, cwd, env, timeout_seconds):
        del command, cwd, env, timeout_seconds
        entry = _prompt_entry()
        exit_event = _exit_event()
        with ndjson_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
            handle.write(json.dumps(exit_event, separators=(",", ":")) + "\n")
        return 0

    monkeypatch.setattr(acp_mod, "spawn_acpx", fake_spawn)
    monkeypatch.setattr(
        acp_mod,
        "build_acpx_command",
        lambda **kwargs: ["acpx", "--format", "json", "exec", "ping"],
    )


def test_zed_crash_collector_is_registered() -> None:
    from tools.evidence_gather_support.registry import build_registry

    registry = build_registry()
    assert "zed_crash_collector" in registry.collectors


def test_zed_log_root_missing_is_content_free_host_error(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    missing = (tmp_path / "absent-logs").resolve()
    with pytest.raises(HostError) as exc_info:
        zed_mod.require_zed_log_root(missing)
    assert exc_info.value.code == "zed_log_root_missing"


def test_zed_log_root_mismatch_rejects_non_localappdata(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    fake_root = (tmp_path / "Zed" / "logs").resolve()
    fake_root.mkdir(parents=True)
    expected = (tmp_path / "expected" / "Zed" / "logs").resolve()
    expected.mkdir(parents=True)
    with pytest.raises(HostError) as exc_info:
        zed_mod.require_zed_log_root(fake_root, expected_live_root=expected)
    assert exc_info.value.code == "zed_log_root_mismatch"


def test_zed_crash_version_mismatch_rejects_unsupported_client() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.require_supported_client_identity("zed-9.9.9", reported_version="Zed 9.9.9")
    assert exc_info.value.code == "zed_version_mismatch"


def test_zed_crash_version_rejects_prefix_substring_false_friend() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.require_supported_client_identity(
            "zed-1.13.1",
            reported_version="Zed 1.13.10 aabbccdd",
        )
    assert exc_info.value.code == "zed_version_mismatch"
    zed_mod.require_supported_client_identity(
        "zed-1.13.1",
        reported_version="Zed 1.13.1 00bd72e7838f4b875a913cd112b47a0ebe1ca62b",
    )


def test_zed_crash_pre_run_snapshot_excludes_existing_artifacts(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod

    root = (tmp_path / "logs").resolve()
    root.mkdir()
    preexisting = root / "already.dmp"
    preexisting.write_bytes(_minidump_header() + b"old")
    snap = zed_mod.snapshot_log_root(root, monotonic_ns=100, wall_clock="1970-01-01T00:00:01Z")
    candidates = zed_mod.list_new_or_changed(snap, root)
    assert candidates == ()
    assert any(record.name == "already.dmp" for record in snap.records)


def test_zed_crash_new_and_changed_identity_are_candidates(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod

    root = (tmp_path / "logs").resolve()
    root.mkdir()
    rolling = root / "Zed.log"
    rolling.write_text("pre\n", encoding="utf-8")
    snap = zed_mod.snapshot_log_root(root, monotonic_ns=100, wall_clock="1970-01-01T00:00:01Z")
    rolling.write_text("pre\npost\n", encoding="utf-8")
    dump = root / "crash.dmp"
    dump.write_bytes(_minidump_header() + b"new")
    candidates = zed_mod.list_new_or_changed(snap, root)
    names = {item.name for item in candidates}
    assert names == {"Zed.log", "crash.dmp"}


def test_zed_log_versus_dump_roles_are_distinct(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod

    assert zed_mod.classify_artifact_role("Zed.log", b"hello") == "zed_log"
    assert zed_mod.classify_artifact_role("crash.dmp", _minidump_header()) == "zed_process_dump"
    assert zed_mod.classify_artifact_role("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.json", b'{"panic":true}') == "zed_panic_json"


def test_zed_crash_timestamp_bounds_are_recorded(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod

    root = (tmp_path / "logs").resolve()
    root.mkdir()
    snap = zed_mod.snapshot_log_root(root, monotonic_ns=1_000, wall_clock="1970-01-01T00:00:01Z")
    (root / "new.dmp").write_bytes(_minidump_header())
    batch = zed_mod.build_collection_batch(
        scenario_id="zed-session",
        run_id="run-1",
        monotonic_origin_ns=0,
        snapshot=snap,
        candidates=zed_mod.list_new_or_changed(snap, root),
        digests={"new.dmp": "a" * 64},
        process_pids=(4242,),
        watch_started_ns=1_000,
        watch_ended_ns=2_000,
        wall_started="1970-01-01T00:00:01Z",
        wall_ended="1970-01-01T00:00:02Z",
    )
    assert batch.collector_id == "zed_crash_collector"
    assert batch.observations
    obs = batch.observations[0]
    assert obs.monotonic_offset_ns >= 1_000
    corr = dict(obs.correlation)
    assert corr["watch_started_ns"] == "1000"
    assert corr["watch_ended_ns"] == "2000"
    assert corr["wall_started"] == "1970-01-01T00:00:01Z"
    assert corr["wall_ended"] == "1970-01-01T00:00:02Z"


def test_zed_crash_process_identity_is_correlated(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod

    zed_mod.correlate_zed_processes(expected_pids=(100,), observed_pids=(100,))
    batch_corr = zed_mod.process_correlation_fields(expected_pids=(100,), observed_pids=(100,))
    assert ("pid", "100") in batch_corr


def test_zed_crash_collect_discovers_observed_pids_independently(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = _gather()
    capture, workspace, agent, ndjson_path = _prepare_collect_workspace(tmp_path)
    log_root = (tmp_path / "Zed" / "logs").resolve()
    log_root.mkdir(parents=True)

    assert (
        gather.main(
            [
                "prepare",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    _stub_acp_for_collect(monkeypatch, ndjson_path)

    from tools.evidence_gather_support import acp as acp_mod
    from tools.evidence_gather_support import zed_logs as zed_mod

    seen: dict[str, object] = {}

    def fake_spawn(*, command, cwd, env, timeout_seconds):
        del command, cwd, env, timeout_seconds
        entry = _prompt_entry()
        exit_event = _exit_event()
        with ndjson_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
            handle.write(json.dumps(exit_event, separators=(",", ":")) + "\n")
        (log_root / "post-run.dmp").write_bytes(_minidump_header() + b"post")
        return 0

    def fake_discover() -> tuple[int, ...]:
        seen["discover_called"] = True
        return (4242, 9999)

    monkeypatch.setattr(acp_mod, "spawn_acpx", fake_spawn)
    monkeypatch.setattr(zed_mod, "discover_zed_editor_pids", fake_discover)

    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "session-aaa",
            "--correlate-request-id",
            "req-1",
            "--correlate-run-id",
            "session-aaa:req-1",
            "--debug-session-id",
            "debug_abc",
            "--zed-log-root",
            str(log_root),
            "--zed-client-identity",
            "zed-1.13.1",
            "--zed-version",
            "Zed 1.13.1 deadbeef",
            "--zed-watch-seconds",
            "1",
            "--zed-pid",
            "4242",
        ]
    )
    err = capsys.readouterr().err
    assert seen.get("discover_called") is True
    assert "zed_multi_instance_ambiguous" in err
    assert code == 2


def test_zed_crash_multiple_instances_are_ambiguous() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.correlate_zed_processes(expected_pids=(), observed_pids=(1, 2))
    assert exc_info.value.code == "zed_multi_instance_ambiguous"


def test_zed_crash_expected_plus_extra_instance_is_ambiguous() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.correlate_zed_processes(expected_pids=(100,), observed_pids=(100, 200))
    assert exc_info.value.code == "zed_multi_instance_ambiguous"


def test_zed_crash_unrelated_process_is_rejected() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.correlate_zed_processes(expected_pids=(100,), observed_pids=(200,))
    assert exc_info.value.code == "zed_unrelated_process"


def test_zed_crash_process_lookup_failure_is_not_a_crash_claim() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.correlate_zed_processes(expected_pids=(100,), observed_pids=())
    assert exc_info.value.code == "zed_process_lookup_failed"
    assert exc_info.value.code != "client_crash_observed"


def test_zed_crash_clock_ambiguity_is_content_free_failure() -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        zed_mod.require_ordered_watch_window(
            watch_started_ns=2_000,
            watch_ended_ns=1_000,
            wall_started="1970-01-01T00:00:02Z",
            wall_ended="1970-01-01T00:00:01Z",
        )
    assert exc_info.value.code == "zed_clock_ambiguous"


def test_zed_crash_watcher_timeout_is_content_free_failure(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    root = (tmp_path / "logs").resolve()
    root.mkdir()
    snap = zed_mod.snapshot_log_root(root, monotonic_ns=100, wall_clock="1970-01-01T00:00:01Z")
    ticks = {"n": 0}

    def fake_monotonic() -> float:
        ticks["n"] += 1
        return 0.0 if ticks["n"] < 3 else 1.0

    with pytest.raises(HostError) as exc_info:
        zed_mod.watch_log_root(
            snap,
            watch_seconds=0.5,
            poll_interval_seconds=0.001,
            sleep=lambda _seconds: None,
            monotonic=fake_monotonic,
        )
    assert exc_info.value.code == "zed_watch_timeout"


def test_zed_crash_changed_file_during_hash_is_raced(tmp_path: Path) -> None:
    from tools.evidence_gather_support import zed_logs as zed_mod
    from tools.evidence_gather_support.common import HostError

    root = (tmp_path / "logs").resolve()
    root.mkdir()
    path = root / "growing.dmp"
    path.write_bytes(_minidump_header() + b"a")
    record = zed_mod.file_record_for(path)
    path.write_bytes(_minidump_header() + b"ab")
    with pytest.raises(HostError) as exc_info:
        zed_mod.digest_stable(path, expected=record)
    assert exc_info.value.code == "zed_hash_raced"


def test_zed_crash_collect_through_entry_point_excludes_pre_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = _gather()
    capture, workspace, agent, ndjson_path = _prepare_collect_workspace(tmp_path)
    log_root = (tmp_path / "Zed" / "logs").resolve()
    log_root.mkdir(parents=True)
    pre = log_root / "pre-run.dmp"
    pre.write_bytes(_minidump_header() + b"pre")

    assert (
        gather.main(
            [
                "prepare",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    _stub_acp_for_collect(monkeypatch, ndjson_path)

    def after_spawn(*, command, cwd, env, timeout_seconds):
        from tools.evidence_gather_support import acp as acp_mod

        # Re-use stub body then create a post-start dump.
        code = 0
        entry = _prompt_entry()
        exit_event = _exit_event()
        with ndjson_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")
            handle.write(json.dumps(exit_event, separators=(",", ":")) + "\n")
        (log_root / "post-run.dmp").write_bytes(_minidump_header() + b"post")
        del command, cwd, env, timeout_seconds, acp_mod
        return code

    from tools.evidence_gather_support import acp as acp_mod
    from tools.evidence_gather_support import zed_logs as zed_mod

    monkeypatch.setattr(acp_mod, "spawn_acpx", after_spawn)
    monkeypatch.setattr(zed_mod, "discover_zed_editor_pids", lambda: (4242,))

    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "session-aaa",
            "--correlate-request-id",
            "req-1",
            "--correlate-run-id",
            "session-aaa:req-1",
            "--debug-session-id",
            "debug_abc",
            "--zed-log-root",
            str(log_root),
            "--zed-client-identity",
            "zed-1.13.1",
            "--zed-version",
            "Zed 1.13.1 deadbeef",
            "--zed-watch-seconds",
            "1",
            "--zed-pid",
            "4242",
        ]
    )
    err = capsys.readouterr().err
    assert "stage_unavailable" not in err
    assert code == 0

    run_dirs = [path for path in capture.iterdir() if path.is_dir()]
    assert len(run_dirs) == 1
    raw = json.loads((run_dirs[0] / "raw-bundle.json").read_text(encoding="utf-8"))
    zed_batches = [batch for batch in raw["batches"] if batch["collector_id"] == "zed_crash_collector"]
    assert len(zed_batches) == 1
    artifact_roles = {item["role"] for item in zed_batches[0]["artifacts"]}
    assert "zed_process_dump" in artifact_roles
    relative_names = {Path(item["relative_locator"]).name for item in zed_batches[0]["artifacts"]}
    assert "post-run.dmp" in relative_names
    assert "pre-run.dmp" not in relative_names
    # Collector emits observations/artifacts only — never a crash claim.
    assert all(obs.get("observation_kind") != "client_crash_observed" for obs in zed_batches[0]["observations"])


# --- Task 7: DWM physical-bounds capture ---


def test_dwm_capture_collector_is_registered() -> None:
    from tools.evidence_gather_support.registry import build_registry

    assert "dwm_capture_collector" in build_registry().collectors


def test_dwm_top_level_visible_window_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod

    hwnd = 0x1000
    monkeypatch.setattr(
        dwm_mod,
        "enumerate_top_level_windows",
        lambda: (
            dwm_mod.WindowCandidate(hwnd=hwnd, pid=4242, title="Zed", visible=True),
            dwm_mod.WindowCandidate(hwnd=0x1001, pid=4242, title="hidden", visible=False),
        ),
    )
    monkeypatch.setattr(dwm_mod, "window_pid", lambda value: 4242 if value == hwnd else 0)
    chosen = dwm_mod.resolve_unique_visible_window(expected_pid=4242)
    assert chosen.hwnd == hwnd
    assert chosen.pid == 4242


def test_dwm_pid_mismatch_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod
    from tools.evidence_gather_support.common import HostError

    monkeypatch.setattr(
        dwm_mod,
        "enumerate_top_level_windows",
        lambda: (dwm_mod.WindowCandidate(hwnd=0x1000, pid=9999, title="other", visible=True),),
    )
    with pytest.raises(HostError) as exc_info:
        dwm_mod.resolve_unique_visible_window(expected_pid=4242)
    assert exc_info.value.code == "dwm_pid_mismatch"


def test_dwm_multiple_candidates_are_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod
    from tools.evidence_gather_support.common import HostError

    monkeypatch.setattr(
        dwm_mod,
        "enumerate_top_level_windows",
        lambda: (
            dwm_mod.WindowCandidate(hwnd=0x1000, pid=4242, title="A", visible=True),
            dwm_mod.WindowCandidate(hwnd=0x1001, pid=4242, title="B", visible=True),
        ),
    )
    with pytest.raises(HostError) as exc_info:
        dwm_mod.resolve_unique_visible_window(expected_pid=4242)
    assert exc_info.value.code == "dwm_window_ambiguous"


def test_dwm_physical_bounds_via_extended_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod

    bounds = dwm_mod.PhysicalBounds(left=10, top=20, right=310, bottom=220)

    def fake_dwm(hwnd: int) -> dwm_mod.PhysicalBounds:
        assert hwnd == 0xABC
        return bounds

    monkeypatch.setattr(dwm_mod, "query_dwm_extended_frame_bounds", fake_dwm)
    got = dwm_mod.get_physical_bounds(0xABC)
    assert got == bounds
    assert got.width == 300
    assert got.height == 200


def test_dwm_physical_bounds_reject_invalid_rectangle() -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        dwm_mod.validate_physical_bounds(dwm_mod.PhysicalBounds(10, 10, 10, 20))
    assert exc_info.value.code == "dwm_invalid_bounds"


def test_dwm_dpi_context_is_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod

    monkeypatch.setattr(
        dwm_mod,
        "query_dpi_context",
        lambda hwnd: dwm_mod.DpiContext(dpi_x=144, dpi_y=144, awareness="per_monitor_v2"),
    )
    ctx = dwm_mod.get_dpi_context(0xABC)
    assert ctx.dpi_x == 144
    assert ctx.awareness == "per_monitor_v2"


def test_dwm_screenshot_capture_records_timestamp_and_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod

    bounds = dwm_mod.PhysicalBounds(0, 0, 4, 2)
    png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x04\x00\x00\x00\x02\x08\x02\x00\x00\x00\x9d\x81\x8c\xf7"

    monkeypatch.setattr(dwm_mod, "query_dwm_extended_frame_bounds", lambda hwnd: bounds)
    monkeypatch.setattr(
        dwm_mod,
        "query_dpi_context",
        lambda hwnd: dwm_mod.DpiContext(dpi_x=96, dpi_y=96, awareness="system"),
    )
    monkeypatch.setattr(dwm_mod, "bitblt_region_png", lambda region: png)
    monkeypatch.setattr(dwm_mod, "window_pid", lambda hwnd: 4242)

    result = dwm_mod.capture_window(
        hwnd=0xABC,
        expected_pid=4242,
        captured_at="1970-01-01T00:00:01Z",
        monotonic_ns=1_000,
    )
    assert result.sha256 == hashlib.sha256(png).hexdigest()
    assert result.width == 4
    assert result.height == 2
    assert result.captured_at == "1970-01-01T00:00:01Z"
    assert result.bounds == bounds


def test_dwm_bounds_changed_during_capture_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod
    from tools.evidence_gather_support.common import HostError

    first = dwm_mod.PhysicalBounds(0, 0, 100, 50)
    second = dwm_mod.PhysicalBounds(0, 0, 120, 50)
    calls = {"n": 0}

    def flipping(_hwnd: int) -> dwm_mod.PhysicalBounds:
        calls["n"] += 1
        return first if calls["n"] == 1 else second

    monkeypatch.setattr(dwm_mod, "query_dwm_extended_frame_bounds", flipping)
    monkeypatch.setattr(
        dwm_mod,
        "query_dpi_context",
        lambda hwnd: dwm_mod.DpiContext(dpi_x=96, dpi_y=96, awareness="system"),
    )
    monkeypatch.setattr(dwm_mod, "bitblt_region_png", lambda region: b"PNG")
    monkeypatch.setattr(dwm_mod, "window_pid", lambda hwnd: 4242)

    with pytest.raises(HostError) as exc_info:
        dwm_mod.capture_window(hwnd=0xABC, expected_pid=4242)
    assert exc_info.value.code == "dwm_bounds_changed"


def test_dwm_api_failure_is_content_free(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod
    from tools.evidence_gather_support.common import HostError

    def boom(_hwnd: int) -> dwm_mod.PhysicalBounds:
        raise HostError("dwm_api_failure")

    monkeypatch.setattr(dwm_mod, "query_dwm_extended_frame_bounds", boom)
    with pytest.raises(HostError) as exc_info:
        dwm_mod.get_physical_bounds(0xABC)
    assert exc_info.value.code == "dwm_api_failure"


def test_dwm_screenshot_observation_is_not_a_render_claim() -> None:
    from tools.evidence_gather_support import windows_capture as dwm_mod

    batch = dwm_mod.build_collection_batch(
        scenario_id="zed-session",
        run_id="run-1",
        monotonic_origin_ns=0,
        capture=dwm_mod.CaptureResult(
            hwnd=0xABC,
            pid=4242,
            bounds=dwm_mod.PhysicalBounds(0, 0, 10, 10),
            dpi=dwm_mod.DpiContext(96, 96, "system"),
            png_bytes=b"PNG",
            sha256="a" * 64,
            width=10,
            height=10,
            captured_at="1970-01-01T00:00:01Z",
            monotonic_ns=100,
        ),
    )
    assert batch.collector_id == "dwm_capture_collector"
    assert batch.artifacts[0].role == "screenshot"
    assert all(obs.observation_kind == "screenshot_capture" for obs in batch.observations)
    assert all(obs.observation_kind != "render_observed" for obs in batch.observations)


def test_dwm_capture_pid_is_revalidated_not_echoed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Independent GetWindowThreadProcessId must reject HWND/PID spoofing."""
    from tools.evidence_gather_support import windows_capture as dwm_mod
    from tools.evidence_gather_support.common import HostError

    bounds = dwm_mod.PhysicalBounds(0, 0, 10, 10)
    monkeypatch.setattr(dwm_mod, "query_dwm_extended_frame_bounds", lambda hwnd: bounds)
    monkeypatch.setattr(
        dwm_mod,
        "query_dpi_context",
        lambda hwnd: dwm_mod.DpiContext(96, 96, "system"),
    )
    monkeypatch.setattr(dwm_mod, "bitblt_region_png", lambda region: b"PNG")
    monkeypatch.setattr(dwm_mod, "window_pid", lambda hwnd: 9999)

    with pytest.raises(HostError) as exc_info:
        dwm_mod.capture_window(hwnd=0xABC, expected_pid=4242)
    assert exc_info.value.code == "dwm_pid_mismatch"


def test_dwm_screenshot_collect_through_entry_point(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    gather = _gather()
    capture, workspace, agent, ndjson_path = _prepare_collect_workspace(tmp_path)
    assert (
        gather.main(
            [
                "prepare",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    _stub_acp_for_collect(monkeypatch, ndjson_path)

    from tools.evidence_gather_support import windows_capture as dwm_mod

    png = b"\x89PNG\r\n\x1a\nfake"
    monkeypatch.setattr(
        dwm_mod,
        "resolve_unique_visible_window",
        lambda *, expected_pid: dwm_mod.WindowCandidate(hwnd=0xABC, pid=expected_pid, title="Zed", visible=True),
    )
    monkeypatch.setattr(
        dwm_mod,
        "capture_window",
        lambda **kwargs: dwm_mod.CaptureResult(
            hwnd=0xABC,
            pid=kwargs["expected_pid"],
            bounds=dwm_mod.PhysicalBounds(1, 2, 101, 52),
            dpi=dwm_mod.DpiContext(96, 96, "system"),
            png_bytes=png,
            sha256=hashlib.sha256(png).hexdigest(),
            width=100,
            height=50,
            captured_at="1970-01-01T00:00:01Z",
            monotonic_ns=1_000,
        ),
    )

    code = gather.main(
        [
            "collect",
            "--scenario",
            str(FIXTURE.resolve()),
            "--capture-root",
            str(capture),
            "--bind",
            "model=operator-supplied",
            "--workspace-root",
            str(workspace),
            "--agent-executable",
            str(agent),
            "--prompt",
            "ping",
            "--timeout-seconds",
            "30",
            "--ndjson-path",
            str(ndjson_path.resolve()),
            "--correlate-session-id",
            "session-aaa",
            "--correlate-request-id",
            "req-1",
            "--correlate-run-id",
            "session-aaa:req-1",
            "--debug-session-id",
            "debug_abc",
            "--dwm-pid",
            "4242",
        ]
    )
    err = capsys.readouterr().err
    assert "stage_unavailable" not in err
    assert code == 0
    run_dirs = [path for path in capture.iterdir() if path.is_dir()]
    raw = json.loads((run_dirs[0] / "raw-bundle.json").read_text(encoding="utf-8"))
    dwm_batches = [batch for batch in raw["batches"] if batch["collector_id"] == "dwm_capture_collector"]
    assert len(dwm_batches) == 1
    assert dwm_batches[0]["artifacts"][0]["role"] == "screenshot"
    assert all(obs["observation_kind"] == "screenshot_capture" for obs in dwm_batches[0]["observations"])
    assert all(obs["observation_kind"] != "render_observed" for obs in dwm_batches[0]["observations"])


# --- Task 8: redact / report / inspect / contract ---

from collections.abc import Mapping

from evidence_handoff.collector.bundles import write_provisional_result, write_raw_bundle
from evidence_handoff.collector.models import (
    CapturedArtifact,
    ClassificationResult,
    CollectionBatch,
    Observation,
    Outcome,
    RunContext,
)
from evidence_handoff.redaction.models import ArtifactKind, Disposition, RedactionGateResult
from tests.unit.acp.conftest import FakeKeyring


def _launch_env() -> dict[str, str]:
    return {
        "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
        "OPTIMUS_API_KEY": "collector-redact-unit-key-xxxxxxxx",  # pragma: allowlist secret - Synthetic collector key tests redaction of captured evidence
        "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
    }


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _prepare_run(tmp_path: Path) -> tuple[Path, Path, Path, RunContext, Path]:
    gather = _gather()
    capture = (tmp_path / "capture").resolve()
    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    assert (
        gather.main(
            [
                "prepare",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str(capture),
                "--bind",
                "model=operator-supplied",
            ]
        )
        == 0
    )
    run_dirs = [path for path in capture.iterdir() if path.is_dir()]
    assert len(run_dirs) == 1
    run_dir = run_dirs[0]
    manifest = json.loads((run_dir / "run-manifest.json").read_text(encoding="utf-8"))
    context = RunContext(
        schema="evidence-run-v1",
        scenario_id=str(manifest["scenario_id"]),
        run_id=str(manifest["run_id"]),
        scenario_sha256=str(manifest["scenario_sha256"]),
        capture_root=capture,
        monotonic_origin_ns=int(manifest["monotonic_origin_ns"]),
    )
    return capture, workspace, run_dir, context, capture


def _write_text_bundle(context: RunContext, run_dir: Path, *, body: str = "safe note\n") -> str:
    relative = "artifacts/note.txt"
    path = run_dir / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = body.encode("utf-8")
    path.write_bytes(payload)
    digest = _sha256_bytes(payload)
    batch = CollectionBatch(
        collector_id="unit_text_collector",
        contract_version="v1",
        observations=(
            Observation(
                schema="evidence-observation-v1",
                scenario_id=context.scenario_id,
                run_id=context.run_id,
                collector_id="unit_text_collector",
                sequence=0,
                monotonic_offset_ns=1,
                observed_at="1970-01-01T00:00:00+00:00",
                observation_kind="text_capture",
                correlation=(),
                artifact_role="zed_log",
                artifact_sha256=digest,
                reason_code=None,
            ),
        ),
        artifacts=(
            CapturedArtifact(
                role="zed_log",
                media_type="text/plain",
                relative_locator=relative,
                sha256=digest,
                size_bytes=len(payload),
            ),
        ),
    )
    bundle_path = write_raw_bundle(context=context, batches=(batch,))
    bundle_digest = json.loads(bundle_path.read_text(encoding="utf-8"))["bundle_sha256"]
    write_provisional_result(
        context=context,
        result=ClassificationResult(
            schema="evidence-provisional-result-v1",
            scenario_id=context.scenario_id,
            run_id=context.run_id,
            outcome=Outcome.INDETERMINATE,
            claims=(),
            reason_codes=("unit",),
            raw_bundle_sha256=str(bundle_digest),
        ),
    )
    return digest


def _approvals_lock_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from types import SimpleNamespace

    from tools.evidence_gather_support import redaction as redaction_mod

    root = SimpleNamespace(approval_runtime_root=tmp_path / "approval-runtime")
    monkeypatch.setattr(redaction_mod, "resolve_trusted_operator_roots", lambda **_k: root)


def _seed_durable_approval(*, workspace: Path, env: dict[str, str], fake: FakeKeyring) -> None:
    import sys as _sys

    from optimus.acp.launch_approvals import KeyringApprovalStore, build_approval_record
    from optimus.acp.launch_gate import resolve_launch_candidate
    from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
    from optimus.acp.operator_paths import bootstrap_workspace_runtime_root, resolve_authorized_operator_paths
    from optimus.acp.trusted_paths import resolve_workspace_identity

    snapshot = LaunchEnvironmentSnapshot.capture(env)
    paths = resolve_authorized_operator_paths(
        workspace_root=workspace,
        snapshot_values=snapshot.values,
        platform_name=_sys.platform,
    )
    bootstrap_workspace_runtime_root(paths)
    store = KeyringApprovalStore(keyring_backend=fake, runtime_root=paths.runtime_root)
    candidate = resolve_launch_candidate(
        snapshot=snapshot,
        workspace_identity=resolve_workspace_identity(workspace),
        operator_paths=paths,
        hmac_key=store.hmac_key,
        credential_keyring_backend=fake,
    )
    record = build_approval_record(
        mode="durable",
        workspace_identity=candidate.workspace_identity,
        security_literals=candidate.security_literals,
        secret_fingerprints=candidate.secret_fingerprints,
        monotonic_grants=candidate.monotonic_grants,
        model_observation=candidate.model_observation,
        hmac_key=store.hmac_key,
    )
    store.write_durable(record)


def _redact_argv(
    *,
    workspace: Path,
    capture: Path,
    user_data: Path,
    staging: Path,
    quarantine: Path,
    sanitized: Path,
    result: Path,
    report: Path,
    forbidden: Path | None = None,
    screenshot_approval: Path | None = None,
) -> list[str]:
    argv = [
        "redact",
        "--scenario",
        str(FIXTURE.resolve()),
        "--workspace-root",
        str(workspace),
        "--user-data-root",
        str(user_data),
        "--capture-root",
        str(capture),
        "--staging-root",
        str(staging),
        "--quarantine-root",
        str(quarantine),
        "--sanitized-root",
        str(sanitized),
        "--result",
        str(result),
        "--report",
        str(report),
        "--bind",
        "model=operator-supplied",
    ]
    if forbidden is not None:
        argv.extend(["--forbidden-root", str(forbidden)])
    if screenshot_approval is not None:
        argv.extend(["--screenshot-approval", str(screenshot_approval)])
    return argv


def test_only_redact_imports_redaction_orchestration() -> None:
    offenders: list[str] = []
    allowed_reports = REPO_ROOT / "tools" / "evidence_gather_support" / "reports.py"
    for path in _tracked_python_files("tools"):
        if path.name == "redaction.py" and path.parent.name == "evidence_gather_support":
            continue
        if path.resolve() == allowed_reports.resolve():
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module == "evidence_handoff.redaction.gate":
                    offenders.append(path.relative_to(REPO_ROOT).as_posix())
                if isinstance(node, ast.ImportFrom) and node.module and "evidence_redaction_adapter" in node.module:
                    offenders.append(path.relative_to(REPO_ROOT).as_posix())
            continue
        if path.name == "evidence_gather.py":
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            uses = False
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "_handle_redact":
                    uses = True
            assert uses
            continue
        text = path.read_text(encoding="utf-8")
        if "evidence_handoff.redaction" in text or "evidence_redaction_adapter" in text:
            if path.name in {"run_redaction_gate_live_evidence.py", "run_plan115_acpx_cost_obs_evidence.py"}:
                continue
            offenders.append(path.relative_to(REPO_ROOT).as_posix())
    assert offenders == []


def test_exhaustive_artifact_role_to_kind_contract() -> None:
    from tools.evidence_gather_support import redaction as redaction_mod

    pairs = redaction_mod.exhaustive_role_kind_pairs()
    assert pairs == (
        ("acp_debug_suffix", ArtifactKind.ACP_DEBUG_TRACE),
        ("screenshot", ArtifactKind.SCREENSHOT),
        ("zed_log", ArtifactKind.TEXT),
        ("zed_panic_json", ArtifactKind.JSON),
        ("zed_process_dump", ArtifactKind.PROCESS_DUMP),
    )
    for role, kind in pairs:
        assert redaction_mod.map_artifact_role(role) is kind
    from tools.evidence_gather_support.common import HostError

    with pytest.raises(HostError) as exc_info:
        redaction_mod.map_artifact_role("zed_unknown")
    assert exc_info.value.code == "unknown_artifact_role"


def test_redaction_gate_contract_imports_are_public_models_exports() -> None:
    import evidence_handoff.redaction.models as models

    public = set(models.__all__)
    path = SUPPORT / "redaction.py"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "evidence_handoff.redaction.models":
            for alias in node.names:
                imported.add(alias.name)
        if isinstance(node, ast.ImportFrom) and node.module == "evidence_handoff.redaction":
            pytest.fail("collector must import models from evidence_handoff.redaction.models")
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("evidence_handoff.redaction."):
            if node.module not in {"evidence_handoff.redaction.models", "evidence_handoff.redaction.gate"}:
                pytest.fail(f"non-public redaction import: {node.module}")
    assert {
        "ArtifactKind",
        "Disposition",
        "RedactionGateResult",
        "RedactionRequest",
        "RedactionRuntimeInputs",
        "ScreenshotApproval",
    } <= imported
    assert imported <= public | {
        "ArtifactKind",
        "Disposition",
        "RedactionGateResult",
        "RedactionRequest",
        "RedactionRuntimeInputs",
        "ScreenshotApproval",
    }
    text = path.read_text(encoding="utf-8")
    assert "EVIDENCE_REDACTION_POLICY" not in text
    assert "sanitizer_policy_version" not in text


def test_redact_parser_requires_workspace_and_user_data_roots() -> None:
    gather = _gather()
    with pytest.raises(SystemExit):
        gather.build_parser().parse_args(
            [
                "redact",
                "--scenario",
                str(FIXTURE.resolve()),
                "--capture-root",
                str((REPO_ROOT / "tmp-capture").resolve()),
                "--result",
                str((REPO_ROOT / "tmp-result.json").resolve()),
                "--staging-root",
                str((REPO_ROOT / "tmp-staging").resolve()),
                "--quarantine-root",
                str((REPO_ROOT / "tmp-quarantine").resolve()),
                "--sanitized-root",
                str((REPO_ROOT / "tmp-sanitized").resolve()),
                "--report",
                str((REPO_ROOT / "tmp-report.json").resolve()),
            ]
        )
    parsed = gather.build_parser().parse_args(
        [
            "redact",
            "--scenario",
            str(FIXTURE.resolve()),
            "--workspace-root",
            str((REPO_ROOT / "tmp-ws").resolve()),
            "--user-data-root",
            str((REPO_ROOT / "tmp-ud").resolve()),
            "--capture-root",
            str((REPO_ROOT / "tmp-capture").resolve()),
            "--result",
            str((REPO_ROOT / "tmp-result.json").resolve()),
            "--staging-root",
            str((REPO_ROOT / "tmp-staging").resolve()),
            "--quarantine-root",
            str((REPO_ROOT / "tmp-quarantine").resolve()),
            "--sanitized-root",
            str((REPO_ROOT / "tmp-sanitized").resolve()),
            "--report",
            str((REPO_ROOT / "tmp-report.json").resolve()),
        ]
    )
    assert Path(parsed.workspace_root).is_absolute()
    assert Path(parsed.user_data_root[0]).is_absolute()
    assert Path(parsed.report).is_absolute()


def test_redact_forbidden_roots_always_include_workspace(tmp_path: Path) -> None:
    from tools.evidence_gather_support import redaction as redaction_mod
    from tools.evidence_gather_support.common import HostError

    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    user_data = (tmp_path / "user-data").resolve()
    user_data.mkdir()
    capture = (tmp_path / "capture").resolve()
    staging = (tmp_path / "staging").resolve()
    quarantine = (tmp_path / "quarantine").resolve()
    for path in (capture, staging, quarantine):
        path.mkdir()
    extra = (tmp_path / "forbidden-extra").resolve()
    extra.mkdir()

    class _Launch:
        pass

    (tmp_path / "profile").mkdir()
    context = redaction_mod.build_redaction_host_context(
        authorized_launch=_Launch(),  # type: ignore[arg-type]
        workspace_root=workspace,
        user_data_roots=(user_data,),
        temporary_capture_root=capture,
        staging_root=staging,
        quarantine_root=quarantine,
        operator_forbidden_roots=(extra,),
        operator_profile_root=(tmp_path / "profile").resolve(),
        operator_identity_values=("operator", "host"),
    )
    assert workspace in context.forbidden_persistence_roots
    assert extra in context.forbidden_persistence_roots
    with pytest.raises(HostError) as empty_identity:
        redaction_mod.build_redaction_host_context(
            authorized_launch=_Launch(),  # type: ignore[arg-type]
            workspace_root=workspace,
            user_data_roots=(user_data,),
            temporary_capture_root=capture,
            staging_root=staging,
            quarantine_root=quarantine,
            operator_forbidden_roots=(),
            operator_profile_root=(tmp_path / "profile").resolve(),
            operator_identity_values=(),
        )
    assert empty_identity.value.code == "operator_identity_unavailable"


def test_redact_profile_lookup_ignores_inherited_profile_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from tools.evidence_gather_support import redaction as redaction_mod

    fake = (tmp_path / "fake-profile").resolve()
    fake.mkdir()
    monkeypatch.setenv("USERPROFILE", str(fake))
    monkeypatch.setenv("HOME", str(fake))
    monkeypatch.setenv("HOMEPATH", str(fake))
    resolved = redaction_mod.resolve_operator_profile_root()
    assert resolved != fake


def test_redact_launch_environment_captured_exactly_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _approvals_lock_root(monkeypatch, tmp_path)  # #714: the per-user lock root, injected
    from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
    from tools.evidence_gather_support import redaction as redaction_mod
    from tools.evidence_gather_support.common import HostError

    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    env = _launch_env()
    fake = FakeKeyring()
    _seed_durable_approval(workspace=workspace, env=env, fake=fake)
    calls: list[Mapping[str, str] | dict[str, str]] = []
    real = LaunchEnvironmentSnapshot.capture

    def wrapped(values):
        calls.append(dict(values))
        return real(values)

    monkeypatch.setattr(LaunchEnvironmentSnapshot, "capture", staticmethod(wrapped))
    authorized = redaction_mod.authorize_redaction_launch(
        workspace_root=workspace,
        environ=env,
        keyring_backend=fake,
    )
    assert len(calls) == 1
    assert authorized.approval_mode == "durable"
    # Ambient mutation after the explicit environ capture must not be reread.
    mutated = dict(env)
    mutated["OPTIMUS_API_KEY"] = (
        "mutated-after-capture-should-not-apply"  # pragma: allowlist secret - Synthetic mutation marker tests isolation from changes after environment capture
    )
    with pytest.raises(HostError) as mismatch:
        redaction_mod.authorize_redaction_launch(
            workspace_root=workspace,
            environ=mutated,
            keyring_backend=fake,
        )
    assert mismatch.value.code == "REDACTION_AUTHORIZATION_SNAPSHOT_MISMATCH"


def test_redact_authorization_no_approval_leaves_bundle_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _approvals_lock_root(monkeypatch, tmp_path)  # #714: the per-user lock root, injected
    gather = _gather()
    capture, workspace, run_dir, context, _ = _prepare_run(tmp_path)
    _write_text_bundle(context, run_dir)
    raw_before = (run_dir / "raw-bundle.json").read_bytes()
    provisional_before = (run_dir / "provisional-result.json").read_bytes()
    user_data = (tmp_path / "user-data").resolve()
    staging = (tmp_path / "staging").resolve()
    quarantine = (tmp_path / "quarantine").resolve()
    sanitized = (tmp_path / "sanitized").resolve()
    for path in (user_data, staging, quarantine, sanitized):
        path.mkdir()
    report = (tmp_path / "report.json").resolve()
    result = (tmp_path / "result.json").resolve()
    env = _launch_env()
    fake = FakeKeyring()
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    from tools.evidence_gather_support import redaction as redaction_mod

    real_authorize = redaction_mod.authorize_redaction_launch

    def authorize_with_fake(**kwargs):
        return real_authorize(
            workspace_root=kwargs["workspace_root"],
            environ=env,
            keyring_backend=fake,
        )

    monkeypatch.setattr(redaction_mod, "authorize_redaction_launch", authorize_with_fake)
    code = gather.main(
        _redact_argv(
            workspace=workspace,
            capture=capture,
            user_data=user_data,
            staging=staging,
            quarantine=quarantine,
            sanitized=sanitized,
            result=result,
            report=report,
        )
    )
    err = capsys.readouterr().err
    assert code == 2
    assert err.strip() == "REDACTION_AUTHORIZATION_NO_DURABLE_APPROVAL"
    assert "no durable approval" not in err
    assert (run_dir / "raw-bundle.json").read_bytes() == raw_before
    assert (run_dir / "provisional-result.json").read_bytes() == provisional_before
    assert not report.exists()
    assert not result.exists()


def test_redact_authorization_snapshot_mismatch_maps_stable_code(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _approvals_lock_root(monkeypatch, tmp_path)  # #714: the per-user lock root, injected
    gather = _gather()
    capture, workspace, run_dir, context, _ = _prepare_run(tmp_path)
    _write_text_bundle(context, run_dir)
    raw_before = (run_dir / "raw-bundle.json").read_bytes()
    provisional_before = (run_dir / "provisional-result.json").read_bytes()
    user_data = (tmp_path / "user-data").resolve()
    staging = (tmp_path / "staging").resolve()
    quarantine = (tmp_path / "quarantine").resolve()
    sanitized = (tmp_path / "sanitized").resolve()
    for path in (user_data, staging, quarantine, sanitized):
        path.mkdir()
    report = (tmp_path / "report.json").resolve()
    result = (tmp_path / "result.json").resolve()
    env = _launch_env()
    fake = FakeKeyring()
    _seed_durable_approval(workspace=workspace, env=env, fake=fake)
    drifted = dict(env)
    drifted["OPTIMUS_API_KEY"] = (
        "drifted-key-value-should-mismatch"  # pragma: allowlist secret - Synthetic drift marker tests detection of a changed captured environment
    )
    from tools.evidence_gather_support import redaction as redaction_mod

    real_authorize = redaction_mod.authorize_redaction_launch

    def authorize_with_drift(**kwargs):
        return real_authorize(
            workspace_root=kwargs["workspace_root"],
            environ=drifted,
            keyring_backend=fake,
        )

    monkeypatch.setattr(redaction_mod, "authorize_redaction_launch", authorize_with_drift)
    code = gather.main(
        _redact_argv(
            workspace=workspace,
            capture=capture,
            user_data=user_data,
            staging=staging,
            quarantine=quarantine,
            sanitized=sanitized,
            result=result,
            report=report,
        )
    )
    err = capsys.readouterr().err
    assert code == 2
    assert err.strip() == "REDACTION_AUTHORIZATION_SNAPSHOT_MISMATCH"
    assert "effective configuration" not in err
    assert (run_dir / "raw-bundle.json").read_bytes() == raw_before
    assert (run_dir / "provisional-result.json").read_bytes() == provisional_before
    assert not report.exists()


def test_redact_promotes_text_and_writes_report_then_inspect_is_body_free(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _approvals_lock_root(monkeypatch, tmp_path)  # #714: the per-user lock root, injected
    gather = _gather()
    capture, workspace, run_dir, context, _ = _prepare_run(tmp_path)
    secret = "collector-redact-unit-key-xxxxxxxx"  # pragma: allowlist secret - same finding value as S109: Synthetic collector key tests redaction of captured evidence
    _write_text_bundle(context, run_dir, body=f"note with {secret}\n")
    provisional_before = json.loads((run_dir / "provisional-result.json").read_text(encoding="utf-8"))
    user_data = (tmp_path / "user-data").resolve()
    staging = (tmp_path / "staging").resolve()
    quarantine = (tmp_path / "quarantine").resolve()
    sanitized = (tmp_path / "sanitized").resolve()
    profile = (tmp_path / "profile").resolve()
    for path in (user_data, staging, quarantine, sanitized, profile):
        path.mkdir()
    report = (tmp_path / "report.json").resolve()
    result = (tmp_path / "result.json").resolve()
    env = _launch_env()
    fake = FakeKeyring()
    _seed_durable_approval(workspace=workspace, env=env, fake=fake)
    from tools.evidence_gather_support import redaction as redaction_mod

    real_authorize = redaction_mod.authorize_redaction_launch

    def authorize_with_fake(**kwargs):
        return real_authorize(
            workspace_root=kwargs["workspace_root"],
            environ=env,
            keyring_backend=fake,
        )

    monkeypatch.setattr(redaction_mod, "authorize_redaction_launch", authorize_with_fake)
    real_build = redaction_mod.build_redaction_host_context

    def build_with_injected(**kwargs):
        kwargs.setdefault("operator_profile_root", profile)
        kwargs.setdefault("operator_identity_values", ("unit-operator", "unit-host"))
        return real_build(**kwargs)

    monkeypatch.setattr(redaction_mod, "build_redaction_host_context", build_with_injected)
    code = gather.main(
        _redact_argv(
            workspace=workspace,
            capture=capture,
            user_data=user_data,
            staging=staging,
            quarantine=quarantine,
            sanitized=sanitized,
            result=result,
            report=report,
        )
    )
    out = capsys.readouterr().out
    assert code == 0
    assert report.exists()
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["schema"] == "evidence-report-v1"
    assert payload["outcome"] == provisional_before["outcome"]
    assert payload["raw_bundle_sha256"] == provisional_before["raw_bundle_sha256"]
    assert "AuthorizedLaunch" not in report.read_text(encoding="utf-8")
    assert "EvidenceRedactionHostContext" not in report.read_text(encoding="utf-8")
    assert secret not in report.read_text(encoding="utf-8")
    assert all(not Path(item["artifact_locator"]).is_absolute() for item in payload["promoted_artifacts"])
    for artifact in sanitized.rglob("artifact"):
        assert secret.encode() not in artifact.read_bytes()
    inspect_code = gather.main(["inspect", "--report", str(report)])
    inspect_out = capsys.readouterr().out
    assert inspect_code == 0
    summary = json.loads(inspect_out.strip().splitlines()[-1])
    assert summary["report_sha256"]
    assert summary["promoted_count"] == 1
    assert "safe note" not in inspect_out
    assert secret not in inspect_out
    assert str(report) in out or payload["run_id"] in out


def test_report_blocks_when_required_evidence_not_promoted(tmp_path: Path) -> None:
    from tools.evidence_gather_support import reports as reports_mod
    from tools.evidence_gather_support.common import HostError

    provisional = ClassificationResult(
        schema="evidence-provisional-result-v1",
        scenario_id="zed-session",
        run_id="run-1",
        outcome=Outcome.INDETERMINATE,
        claims=(),
        reason_codes=("unit",),
        raw_bundle_sha256="a" * 64,
    )
    waiting = RedactionGateResult(
        disposition=Disposition.AWAITING_HUMAN_APPROVAL,
        artifact_locator="<staging>/screenshot/artifact",
        manifest_locator=None,
        reason_code=None,
    )
    report = (tmp_path / "report.json").resolve()
    with pytest.raises(HostError) as exc_info:
        reports_mod.write_evidence_report(
            report_path=report,
            scenario_id="zed-session",
            run_id="run-1",
            provisional=provisional,
            gate_results=(waiting,),
        )
    assert exc_info.value.code == "report_requires_promoted_artifacts"
    assert not report.exists()


def test_report_rejects_raw_paths_and_policy_constants(tmp_path: Path) -> None:
    from tools.evidence_gather_support import reports as reports_mod
    from tools.evidence_gather_support.common import HostError

    provisional = ClassificationResult(
        schema="evidence-provisional-result-v1",
        scenario_id="zed-session",
        run_id="run-1",
        outcome=Outcome.INDETERMINATE,
        claims=(),
        reason_codes=("unit",),
        raw_bundle_sha256="a" * 64,
    )
    raw = RedactionGateResult(
        disposition=Disposition.PROMOTED,
        artifact_locator=str((tmp_path / "abs").resolve()),
        manifest_locator="<destination>/note/manifest.json",
        reason_code=None,
    )
    with pytest.raises(HostError) as exc_info:
        reports_mod.write_evidence_report(
            report_path=(tmp_path / "report.json").resolve(),
            scenario_id="zed-session",
            run_id="run-1",
            provisional=provisional,
            gate_results=(raw,),
        )
    assert exc_info.value.code == "report_raw_path_rejected"


def test_dump_bytes_never_enter_report_eligibility() -> None:
    from tools.evidence_gather_support import redaction as redaction_mod

    dump = RedactionGateResult(
        disposition=Disposition.QUARANTINED,
        artifact_locator="<quarantine>/dump",
        manifest_locator=None,
        reason_code="process_dump_quarantined",
    )
    assert redaction_mod.report_eligible((dump,)) is False


def test_report_host_types_never_serialized_in_stage_outputs(tmp_path: Path) -> None:
    from tools.evidence_gather_support import reports as reports_mod

    provisional = ClassificationResult(
        schema="evidence-provisional-result-v1",
        scenario_id="zed-session",
        run_id="run-1",
        outcome=Outcome.RENDERED_STABLE,
        claims=(),
        reason_codes=("ok",),
        raw_bundle_sha256="b" * 64,
    )
    promoted = RedactionGateResult(
        disposition=Disposition.PROMOTED,
        artifact_locator="<destination>/zed_log/artifact",
        manifest_locator="<destination>/zed_log/manifest.json",
        reason_code=None,
    )
    report = (tmp_path / "report.json").resolve()
    reports_mod.write_evidence_report(
        report_path=report,
        scenario_id="zed-session",
        run_id="run-1",
        provisional=provisional,
        gate_results=(promoted,),
    )
    text = report.read_text(encoding="utf-8")
    assert "AuthorizedLaunch" not in text
    assert "EvidenceRedactionHostContext" not in text
    assert "EVIDENCE_REDACTION_POLICY" not in text


def test_redact_cloud_sync_roots_are_rejected(tmp_path: Path) -> None:
    from tools.evidence_gather_support import redaction as redaction_mod
    from tools.evidence_gather_support.common import HostError

    workspace = (tmp_path / "workspace").resolve()
    workspace.mkdir()
    capture = (tmp_path / "OneDrive" / "capture").resolve()
    capture.mkdir(parents=True)
    staging = (tmp_path / "staging").resolve()
    quarantine = (tmp_path / "quarantine").resolve()
    sanitized = (tmp_path / "sanitized").resolve()
    user_data = (tmp_path / "user-data").resolve()
    for path in (staging, quarantine, sanitized, user_data):
        path.mkdir()
    with pytest.raises(HostError) as exc_info:
        redaction_mod.validate_redaction_custody_roots(
            workspace_root=workspace,
            capture_root=capture,
            staging_root=staging,
            quarantine_root=quarantine,
            sanitized_root=sanitized,
            user_data_roots=(user_data,),
            forbidden_roots=(),
        )
    assert exc_info.value.code == "cloud_sync_path_segment"


def test_gate_contract_rename_breaks_collector_call_sites() -> None:
    """Same-suite sweep: renaming a public model export must fail this test."""
    import evidence_handoff.redaction.models as models

    required = {
        "ArtifactKind",
        "Disposition",
        "RedactionGateResult",
        "RedactionRequest",
        "RedactionRuntimeInputs",
        "ScreenshotApproval",
    }
    missing = sorted(required - set(models.__all__))
    assert missing == []
    path = SUPPORT / "redaction.py"
    text = path.read_text(encoding="utf-8")
    for name in required:
        assert name in text
