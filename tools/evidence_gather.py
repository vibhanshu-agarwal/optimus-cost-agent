"""Sole executable entry point for evidence collection stages."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Sequence
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evidence_handoff.collector.bundles import (
    load_render_observation,
    load_verified_raw_bundle,
    write_provisional_result,
    write_raw_bundle,
    write_run_manifest,
)
from evidence_handoff.collector.classification import classify
from evidence_handoff.collector.models import CapturedArtifact, CollectionBatch, Observation, RunContext
from evidence_handoff.collector.scenarios import load_scenario, resolve_bindings, scenario_sha256

from tools.acpx_runner_cli import (
    AcpxClientError,
    agent_config,
    one_shot_acpx,
    one_shot_runtime_path,
    pinned_acpx_command,
    pinned_acpx_version,
    valid_launch_handle,
)
from tools.evidence_gather_support import acp as acp_mod
from tools.evidence_gather_support import detectors as detectors_mod
from tools.evidence_gather_support import ndjson as ndjson_mod
from tools.evidence_gather_support import plan117_current_client_collector as plan117_mod
from tools.evidence_gather_support import plan117_current_client_contract as plan117_contract
from tools.evidence_gather_support import redaction as redaction_mod
from tools.evidence_gather_support import reports as reports_mod
from tools.evidence_gather_support import windows_capture as dwm_mod
from tools.evidence_gather_support import zed_logs as zed_mod
from tools.evidence_gather_support.common import HostError, require_absolute_path, require_directory, require_existing_file
from tools.evidence_gather_support.fixtures import prepare_fixtures, run_preconditions
from tools.evidence_gather_support.registry import assert_scenario_adapters_registered, build_registry

_DEFAULT_STABILITY_INTERVAL_NS = 1_000_000_000

# Plan 11.7 v5 trust inputs come from this reviewed checkout only; tests substitute these seams.
PLAN117_V5_CHECKOUT_ROOT: Path = _ROOT
PLAN117_V5_HOST_ACTIONS_FACTORY = plan117_mod.real_host_actions
PLAN117_V5_IDENTITY_TOKENS_FACTORY = redaction_mod.resolve_operator_identity_values


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evidence_gather", add_help=True)
    sub = parser.add_subparsers(dest="command", required=True)

    validate = sub.add_parser("validate")
    validate.add_argument("--scenario", type=Path, required=True)
    validate.add_argument("--bind", action="append", default=[])

    prepare = sub.add_parser("prepare")
    prepare.add_argument("--scenario", type=Path, required=True)
    prepare.add_argument("--capture-root", type=Path, required=True)
    prepare.add_argument("--bind", action="append", default=[])

    check = sub.add_parser("check")
    check.add_argument("--scenario", type=Path, required=True)
    check.add_argument("--capture-root", type=Path, required=True)
    check.add_argument("--bind", action="append", default=[])

    collect = sub.add_parser("collect")
    collect.add_argument("--scenario", type=Path, required=True)
    collect.add_argument("--capture-root", type=Path, required=True)
    collect.add_argument("--bind", action="append", default=[])
    collect.add_argument("--workspace-root", type=Path, required=True)
    collect.add_argument("--agent-executable", type=Path, required=True)
    collect.add_argument("--prompt", type=str, required=True)
    collect.add_argument("--timeout-seconds", type=int, required=True)
    collect.add_argument("--ndjson-path", type=Path, required=False)
    collect.add_argument("--correlate-session-id", type=str, required=True)
    collect.add_argument("--correlate-request-id", type=str, required=True)
    collect.add_argument("--correlate-run-id", type=str, required=True)
    collect.add_argument("--debug-session-id", type=str, required=True)
    collect.add_argument("--launch-session-id", type=str, required=False)
    collect.add_argument("--no-auto-start", action="store_true", default=False)
    collect.add_argument("--launch-approval-id", type=str, required=False)
    collect.add_argument("--zed-log-root", type=Path, required=False)
    collect.add_argument("--zed-client-identity", type=str, required=False)
    collect.add_argument("--zed-version", type=str, required=False)
    collect.add_argument("--zed-watch-seconds", type=float, required=False)
    collect.add_argument("--zed-pid", type=int, action="append", default=[])
    collect.add_argument("--dwm-pid", type=int, required=False)

    classify = sub.add_parser("classify")
    classify.add_argument("--scenario", type=Path, required=True)
    classify.add_argument("--capture-root", type=Path, required=True)
    classify.add_argument("--result", type=Path, required=True)
    classify.add_argument("--render-observation", type=Path, required=False)
    classify.add_argument("--bind", action="append", default=[])

    redact = sub.add_parser("redact")
    redact.add_argument("--scenario", type=Path, required=True)
    redact.add_argument("--workspace-root", type=Path, required=True)
    redact.add_argument("--user-data-root", type=Path, action="append", required=True)
    redact.add_argument("--forbidden-root", type=Path, action="append", default=[])
    redact.add_argument("--capture-root", type=Path, required=True)
    redact.add_argument("--result", type=Path, required=True)
    redact.add_argument("--staging-root", type=Path, required=True)
    redact.add_argument("--quarantine-root", type=Path, required=True)
    redact.add_argument("--sanitized-root", type=Path, required=True)
    redact.add_argument("--report", type=Path, required=True)
    redact.add_argument("--screenshot-approval", type=Path, required=False)
    redact.add_argument("--bind", action="append", default=[])

    inspect = sub.add_parser("inspect")
    inspect.add_argument("--report", type=Path, required=True)

    return parser


def build_plan117_v5_collect_parser() -> argparse.ArgumentParser:
    """Separate parser for the v7 gate; the legacy collect subparser is untouched."""
    parser = argparse.ArgumentParser(prog="evidence_gather collect (plan117-v7)")
    parser.add_argument("--scenario", type=Path, required=True)
    parser.add_argument("--capture-root", type=Path, required=True)
    parser.add_argument("--bind", action="append", default=[])
    parser.add_argument("--invocation-record", type=Path, required=True)
    parser.add_argument("--normal-source-root", type=Path, required=True)
    parser.add_argument("--scratch-parent", type=Path, required=True)
    return parser


def build_plan117_v5_redact_parser() -> argparse.ArgumentParser:
    """Separate parser for the v7 two-phase redaction; the legacy redact subparser is untouched."""
    parser = argparse.ArgumentParser(prog="evidence_gather redact (plan117-v7)")
    parser.add_argument("--scenario", type=Path, required=True)
    parser.add_argument("--capture-root", type=Path, required=True)
    parser.add_argument("--bind", action="append", default=[])
    parser.add_argument("--staging-root", type=Path, required=True)
    parser.add_argument("--quarantine-root", type=Path, required=True)
    parser.add_argument("--sanitized-root", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--review-receipt", type=Path, required=False)
    return parser


def build_plan117_v5_recovery_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evidence_gather recover-plan117-v5-approvals")
    parser.add_argument("--control-dir", type=Path, required=True)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument(
        "--confirm-processes-stopped",
        action="store_true",
        required=True,
        help="Attest that the original collector and all its Zed, relay, agent and trust processes have stopped.",
    )
    return parser


def _scenario_flag_values(argv: Sequence[str]) -> list[str]:
    values = []
    for index, token in enumerate(argv):
        if token == "--scenario" and index + 1 < len(argv):
            values.append(argv[index + 1])
        elif token.startswith("--scenario="):
            values.append(token.split("=", 1)[1])
    return values


def _plan117_v5_selected(scenario_path: str | Path) -> bool:
    """Recognize the registered Plan 11.7 path and reserved scenario or collector IDs. Never raises."""
    try:
        resolved = Path(scenario_path).resolve(strict=True)
        if resolved == PLAN117_V5_CHECKOUT_ROOT.joinpath(*plan117_mod.SCENARIO_RELATIVE.split("/")).resolve(strict=True):
            return True
        scenario = load_scenario(resolved)
    except Exception:  # noqa: BLE001 - unreadable input falls through to the ordinary handler's own error
        return False
    reserved_ids = {plan117_contract.SCENARIO_ID, "plan117-current-client-gate-v5", "plan117-current-client-gate-v6"}
    return scenario.scenario_id in reserved_ids or any(item.adapter_id == plan117_mod.COLLECTOR_ID for item in scenario.collection)


def _authorize_plan117_v5(scenario_path: Path) -> bool:
    """Require the reviewed checkout's registered Plan 11.7 scenario for each stage."""
    if not _plan117_v5_selected(scenario_path):
        return False
    plan117_mod.require_registered_scenario(scenario_path, PLAN117_V5_CHECKOUT_ROOT)
    return True


def _plan117_v5_checkout_head(root: Path) -> str:
    import subprocess

    completed = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False, timeout=30)  # noqa: S603, S607
    if completed.returncode != 0:
        raise HostError("checkout_head_unavailable")
    return completed.stdout.strip()


def main(argv: Sequence[str] | None = None) -> int:
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    scenario_values = _scenario_flag_values(argv_list)
    v5_selected = any(_plan117_v5_selected(value) for value in scenario_values)
    if v5_selected and len(scenario_values) > 1:
        print("repeated_scenario_flag", file=sys.stderr)
        return 2
    if v5_selected and argv_list and argv_list[0] in ("collect", "redact"):
        v5_parser = build_plan117_v5_collect_parser() if argv_list[0] == "collect" else build_plan117_v5_redact_parser()
        v5_handler = _handle_collect_plan117_v5 if argv_list[0] == "collect" else _handle_redact_plan117_v5
        v5_args = v5_parser.parse_args(argv_list[1:])
        try:
            return v5_handler(v5_args)
        except HostError as exc:
            print(exc.code, file=sys.stderr)
            return 2
        except plan117_contract.ContractError as exc:
            print(exc.code, file=sys.stderr)
            return 2
    if argv_list[:1] == ["recover-plan117-v5-approvals"]:
        args = build_plan117_v5_recovery_parser().parse_args(argv_list[1:])
        handler = _handle_recover_plan117_v5_approvals
    else:
        args = build_parser().parse_args(argv_list)
        handler = {
            "validate": _handle_validate,
            "prepare": _handle_prepare,
            "check": _handle_check,
            "collect": _handle_collect,
            "classify": _handle_classify,
            "redact": _handle_redact,
            "inspect": _handle_inspect,
        }[args.command]
    try:
        return handler(args)
    except HostError as exc:
        print(exc.code, file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2


def _handle_recover_plan117_v5_approvals(args: argparse.Namespace) -> int:
    from tools.evidence_gather_support.plan117_workspace_approval import NativeWorkspaceApprovals, scoped_process_environment

    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise HostError("plan117_v5_real_actions_forbidden_in_pytest")
    environment = scoped_process_environment(os.environ)
    session = NativeWorkspaceApprovals.resume(
        require_absolute_path(args.control_dir),
        require_absolute_path(args.run_root),
        environment,
    )
    if not session.recover(processes_stopped=args.confirm_processes_stopped):
        raise HostError("scoped_approval_recovery_incomplete")
    print("Scoped approval recovery complete.")
    return 0


def _handle_validate(args: argparse.Namespace) -> int:
    scenario_path = require_existing_file(Path(args.scenario))
    _authorize_plan117_v5(scenario_path)
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    registry = build_registry()
    assert_scenario_adapters_registered(scenario, registry)
    digest = scenario_sha256(scenario, bindings)
    summary = {
        "scenario_id": scenario.scenario_id,
        "scenario_sha256": digest,
        "client_adapter_id": scenario.client.adapter_id,
        "fixture_adapter_id": scenario.fixture.adapter_id,
        "binding_names": [item.name for item in bindings],
        "collection_adapter_ids": [item.adapter_id for item in scenario.collection],
        "detection_adapter_ids": [item.adapter_id for item in scenario.detection],
    }
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
    return 0


def _handle_prepare(args: argparse.Namespace) -> int:
    scenario_path = require_existing_file(Path(args.scenario))
    v5 = _authorize_plan117_v5(scenario_path)
    capture_root = require_directory(Path(args.capture_root), create=True)
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    registry = build_registry()
    assert_scenario_adapters_registered(scenario, registry)
    digest = scenario_sha256(scenario, bindings)
    if v5:
        return _prepare_plan117_v5(capture_root, scenario, bindings, digest)
    existing = _find_run_for_digest(capture_root, digest)
    if existing is not None:
        run_id, origin = existing
        context = write_run_manifest(
            capture_root=capture_root,
            scenario=scenario,
            bindings=bindings,
            run_id=run_id,
            monotonic_origin_ns=origin,
        )
    else:
        context = write_run_manifest(
            capture_root=capture_root,
            scenario=scenario,
            bindings=bindings,
        )
    prepare_fixtures(
        capture_root=capture_root,
        scenario=scenario,
        bindings=bindings,
        run_id=context.run_id,
    )
    return 0


def _prepare_plan117_v5(capture_root: Path, scenario, bindings, digest: str) -> int:
    """One run ID chosen before the run (the reviewed RunSpec names it); its private key is created once."""
    run_id = next((str(item.value) for item in bindings if item.name == "run_id"), "")
    if not plan117_contract._RUN_ID.fullmatch(run_id):
        raise HostError("plan117_v5_run_id_invalid")
    existing = _find_run_for_digest(capture_root, digest)
    if existing is not None and existing[0] != run_id:
        raise HostError("run_id_conflict")
    origin = existing[1] if existing is not None else None
    context = write_run_manifest(capture_root=capture_root, scenario=scenario, bindings=bindings, run_id=run_id, monotonic_origin_ns=origin)
    prepare_fixtures(capture_root=capture_root, scenario=scenario, bindings=bindings, run_id=context.run_id)
    key = plan117_mod.create_run_key(capture_root / run_id)
    summary = {"run_id": run_id, "private_root_commitments": plan117_mod.private_root_commitments(capture_root, key)}
    print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
    return 0


def _handle_check(args: argparse.Namespace) -> int:
    scenario_path = require_existing_file(Path(args.scenario))
    _authorize_plan117_v5(scenario_path)
    capture_root = require_directory(Path(args.capture_root), create=False)
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    registry = build_registry()
    assert_scenario_adapters_registered(scenario, registry)
    digest = scenario_sha256(scenario, bindings)
    existing = _find_run_for_digest(capture_root, digest)
    if existing is None:
        raise HostError("run_dir_missing")
    run_id, _origin = existing
    run_preconditions(capture_root=capture_root, scenario=scenario, run_id=run_id)
    return 0


def _refuse_plan117_v5_on_legacy_route(scenario_path: Path) -> None:
    """main routes v5 on the exact --scenario flag only; an argparse abbreviation (--scen) lands here instead."""
    if _authorize_plan117_v5(scenario_path):
        raise HostError("plan117_v5_legacy_route_refused")


def _handle_collect(args: argparse.Namespace) -> int:
    approval_id = args.launch_approval_id
    if approval_id is not None and not valid_launch_handle("--launch-approval-id", approval_id):
        raise HostError("launch_approval_handle_unsupported")
    scenario_path = require_existing_file(Path(args.scenario))
    _refuse_plan117_v5_on_legacy_route(scenario_path)
    capture_root = require_directory(Path(args.capture_root), create=False)
    workspace_root = require_absolute_path(Path(args.workspace_root)).resolve()
    agent_executable = require_absolute_path(Path(args.agent_executable)).resolve()
    if not workspace_root.is_dir():
        raise HostError("workspace_missing")
    if not agent_executable.is_file():
        raise HostError("agent_missing")
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    registry = build_registry()
    assert_scenario_adapters_registered(scenario, registry)
    digest = scenario_sha256(scenario, bindings)
    existing = _find_run_for_digest(capture_root, digest)
    if existing is None:
        raise HostError("run_dir_missing")
    run_id, origin = existing
    run_preconditions(capture_root=capture_root, scenario=scenario, run_id=run_id)

    zed_enabled = args.zed_log_root is not None
    zed_snapshot = None
    zed_watch_started_ns = 0
    zed_wall_started = "1970-01-01T00:00:00Z"
    zed_pids: tuple[int, ...] = tuple(int(pid) for pid in (args.zed_pid or []))
    observed_pids: tuple[int, ...] = ()
    if zed_enabled:
        if not args.zed_client_identity or not args.zed_version:
            raise HostError("zed_version_mismatch")
        if args.zed_watch_seconds is None:
            raise HostError("zed_watch_timeout")
        if not zed_pids:
            raise HostError("zed_process_lookup_failed")
        zed_mod.require_supported_client_identity(
            str(args.zed_client_identity),
            reported_version=str(args.zed_version),
        )
        zed_root = zed_mod.require_zed_log_root(require_absolute_path(Path(args.zed_log_root)).resolve())
        observed_pids = zed_mod.discover_zed_editor_pids()
        zed_mod.correlate_zed_processes(expected_pids=zed_pids, observed_pids=observed_pids)
        zed_watch_started_ns = time.monotonic_ns()
        zed_wall_started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        zed_snapshot = zed_mod.snapshot_log_root(
            zed_root,
            monotonic_ns=zed_watch_started_ns,
            wall_clock=zed_wall_started,
        )

    ndjson_path = (
        require_absolute_path(Path(args.ndjson_path)).resolve()
        if args.ndjson_path is not None
        else (workspace_root / ".optimus" / "debug-acp.ndjson").resolve()
    )
    ndjson_path.parent.mkdir(parents=True, exist_ok=True)
    if not ndjson_path.exists():
        ndjson_path.write_bytes(b"")
    snapshot = ndjson_mod.snapshot_source(ndjson_path)
    launch_session_id = args.launch_session_id or f"evidence-{uuid.uuid4().hex}"
    agent_argv = acp_mod.build_agent_argv(
        workspace_root=workspace_root,
        agent_executable=agent_executable,
        launch_session_id=launch_session_id,
        no_auto_start=bool(args.no_auto_start),
    )
    client_env = acp_mod.host_process_env()
    timeout_seconds = int(args.timeout_seconds)
    try:
        if approval_id is None:
            acpx, acpx_version = acp_mod.resolve_acpx()
            with agent_config(workspace_root, acp_mod.AGENT_NAME, agent_argv) as agent:
                acp_mod.spawn_acpx(
                    command=acp_mod.build_acpx_command(acpx=acpx, workspace_root=workspace_root, agent=agent, prompt=args.prompt),
                    cwd=workspace_root,
                    env=client_env,
                    timeout_seconds=timeout_seconds,
                )
        else:
            acpx = pinned_acpx_command()
            acpx_version = pinned_acpx_version()
            handoff = one_shot_acpx(
                acpx=acpx,
                workspace=workspace_root,
                agent_argv=agent_argv,
                flag="--launch-approval-id",
                handle=approval_id,
                prompt=args.prompt,
                timeout_seconds=timeout_seconds,
            )
            if (
                acp_mod.spawn_acpx(
                    command=handoff.command, cwd=workspace_root, env=client_env, timeout_seconds=timeout_seconds, handoff=handoff
                )
                != 0
            ):
                raise HostError("acpx_one_shot_exit_nonzero")
    except AcpxClientError:
        raise HostError("acpx_agent_config_refused" if approval_id is None else "acpx_one_shot_launch_refused") from None
    records = ndjson_mod.read_ordered_suffix(ndjson_path, snapshot)
    digest_hex = ndjson_mod.suffix_sha256(ndjson_path, snapshot)
    correlate_session_id = str(args.correlate_session_id)
    correlate_request_id = str(args.correlate_request_id)
    correlate_run_id = str(args.correlate_run_id)
    debug_session_id = str(args.debug_session_id)
    auto_tokens = {
        correlate_session_id,
        correlate_request_id,
        correlate_run_id,
        debug_session_id,
    }
    if auto_tokens == {"auto"}:
        (
            correlate_session_id,
            correlate_request_id,
            correlate_run_id,
            debug_session_id,
        ) = ndjson_mod.discover_unique_completion(records)
        records = tuple(record for record in records if record.get("sessionId") in (None, debug_session_id))
    elif "auto" in auto_tokens:
        raise HostError("completion_correlation_missing")
    claim = ndjson_mod.normalize_completion(
        records,
        correlate_session_id=correlate_session_id,
        correlate_request_id=correlate_request_id,
        correlate_run_id=correlate_run_id,
        expected_debug_session_id=debug_session_id,
        scenario_id=scenario.scenario_id,
        run_id=run_id,
        evidence_sha256=(digest_hex,),
    )
    if claim.claim_kind.value == "render_observed":
        raise HostError("render_claim_forbidden")

    run_dir = capture_root / run_id
    relative = "artifacts/acp-debug-suffix.ndjson"
    artifact_path = run_dir / relative
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    with ndjson_path.open("rb") as handle:
        handle.seek(snapshot.byte_offset)
        payload = handle.read()
    if approval_id is not None and approval_id.encode("ascii") in payload:
        raise HostError("launch_handle_in_evidence")
    artifact_path.write_bytes(payload)
    artifact = CapturedArtifact(
        role="acp_debug_suffix",
        media_type="application/x-ndjson",
        relative_locator=relative,
        sha256=digest_hex,
        size_bytes=len(payload),
    )
    now_offset = time.monotonic_ns() - origin
    observation = Observation(
        schema="evidence-observation-v1",
        scenario_id=scenario.scenario_id,
        run_id=run_id,
        collector_id="acp_stream_collector",
        sequence=0,
        monotonic_offset_ns=max(now_offset, 0),
        observed_at="1970-01-01T00:00:00Z",
        observation_kind="completion_event",
        correlation=(
            ("session_id", correlate_session_id),
            ("request_id", correlate_request_id),
            ("run_id", correlate_run_id),
        ),
        artifact_role=artifact.role,
        artifact_sha256=artifact.sha256,
        reason_code=None,
    )
    batches: list[CollectionBatch] = [
        CollectionBatch(
            collector_id="acp_stream_collector",
            contract_version="v1",
            observations=(observation,),
            artifacts=(artifact,),
        )
    ]

    zed_summary: dict[str, object] | None = None
    if zed_snapshot is not None:
        candidates = zed_mod.list_new_or_changed(zed_snapshot, zed_snapshot.root)
        if not candidates:
            candidates = zed_mod.watch_log_root(
                zed_snapshot,
                watch_seconds=float(args.zed_watch_seconds),
            )
        digests: dict[str, str] = {}
        for candidate in candidates:
            source = zed_snapshot.root / candidate.name
            digests[candidate.name] = zed_mod.digest_stable(source, expected=candidate)
            dest = run_dir / "artifacts" / "zed" / candidate.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(source.read_bytes())
        zed_watch_ended_ns = time.monotonic_ns()
        zed_wall_ended = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        zed_batch = zed_mod.build_collection_batch(
            scenario_id=scenario.scenario_id,
            run_id=run_id,
            monotonic_origin_ns=origin,
            snapshot=zed_snapshot,
            candidates=candidates,
            digests=digests,
            process_pids=zed_pids,
            watch_started_ns=zed_watch_started_ns,
            watch_ended_ns=zed_watch_ended_ns,
            wall_started=zed_wall_started,
            wall_ended=zed_wall_ended,
        )
        batches.append(zed_batch)
        zed_summary = {
            "client_identity": str(args.zed_client_identity),
            "reported_version": str(args.zed_version),
            "log_root": str(zed_snapshot.root),
            "pre_run_count": len(zed_snapshot.records),
            "candidate_names": [item.name for item in candidates],
            "pids": list(zed_pids),
            "observed_pids": list(observed_pids),
            "watch_started_ns": zed_watch_started_ns,
            "watch_ended_ns": zed_watch_ended_ns,
        }

    dwm_summary: dict[str, object] | None = None
    if args.dwm_pid is not None:
        window = dwm_mod.resolve_unique_visible_window(expected_pid=int(args.dwm_pid))
        capture = dwm_mod.capture_window(hwnd=window.hwnd, expected_pid=int(args.dwm_pid))
        relative_shot = "artifacts/dwm/screenshot.png"
        shot_path = run_dir / relative_shot
        shot_path.parent.mkdir(parents=True, exist_ok=True)
        shot_path.write_bytes(capture.png_bytes)
        dwm_batch = dwm_mod.build_collection_batch(
            scenario_id=scenario.scenario_id,
            run_id=run_id,
            monotonic_origin_ns=origin,
            capture=capture,
            artifact_relative=relative_shot,
        )
        # Hard gate: screenshot transport must never invent a render claim.
        if any(obs.observation_kind == "render_observed" for obs in dwm_batch.observations):
            raise HostError("render_claim_forbidden")
        batches.append(dwm_batch)
        dwm_summary = {
            "hwnd": hex(capture.hwnd),
            "pid": capture.pid,
            "bounds": {
                "left": capture.bounds.left,
                "top": capture.bounds.top,
                "right": capture.bounds.right,
                "bottom": capture.bounds.bottom,
            },
            "dpi": {
                "dpi_x": capture.dpi.dpi_x,
                "dpi_y": capture.dpi.dpi_y,
                "awareness": capture.dpi.awareness,
            },
            "width": capture.width,
            "height": capture.height,
            "sha256": capture.sha256,
            "captured_at": capture.captured_at,
        }

    context = RunContext(
        schema="evidence-run-v1",
        scenario_id=scenario.scenario_id,
        run_id=run_id,
        scenario_sha256=digest,
        capture_root=capture_root,
        monotonic_origin_ns=origin,
    )
    write_raw_bundle(context=context, batches=tuple(batches))
    summary = {
        "schema": "evidence-collect-result-v1",
        "complete": True,
        "run_id": run_id,
        "acpx_version": acpx_version,
        "acpx_path_digest": hashlib.sha256(
            (acpx[-1] if approval_id is None else str(one_shot_runtime_path(acpx))).encode("utf-8")
        ).hexdigest(),
        "artifact_sha256": digest_hex,
        "completion_claim": claim.claim_kind.value,
        "completion_reason_code": claim.reason_code,
        "zed": zed_summary,
        "dwm": dwm_summary,
    }
    result_path = run_dir / "collect-result.json"
    from evidence_handoff.collector.bundles import _atomic_write_json

    _atomic_write_json(result_path, summary)
    print(
        json.dumps(
            {
                "run_id": run_id,
                "completion_claim": claim.claim_kind.value,
                "zed_candidates": ([] if zed_summary is None else zed_summary["candidate_names"]),
                "dwm_sha256": None if dwm_summary is None else dwm_summary["sha256"],
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0


def _handle_classify(args: argparse.Namespace) -> int:
    scenario_path = require_existing_file(Path(args.scenario))
    _authorize_plan117_v5(scenario_path)
    capture_root = require_directory(Path(args.capture_root), create=False)
    result_path = require_absolute_path(Path(args.result)).resolve()
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    registry = build_registry()
    assert_scenario_adapters_registered(scenario, registry)
    digest = scenario_sha256(scenario, bindings)
    existing = _find_run_for_digest(capture_root, digest)
    if existing is None:
        raise HostError("run_dir_missing")
    run_id, origin = existing
    context = RunContext(
        schema="evidence-run-v1",
        scenario_id=scenario.scenario_id,
        run_id=run_id,
        scenario_sha256=digest,
        capture_root=capture_root,
        monotonic_origin_ns=origin,
    )
    bundle_path = capture_root / run_id / "raw-bundle.json"
    batches = load_verified_raw_bundle(context=context, bundle_path=bundle_path)
    bundle_digest = json.loads(bundle_path.read_text(encoding="utf-8"))["bundle_sha256"]

    allowed_render_detectors = tuple(item.adapter_id for item in scenario.detection if item.adapter_id == "render_detector") or (
        "render_detector",
    )
    render_claim = None
    if args.render_observation is not None:
        render_claim = load_render_observation(
            context=context,
            path=require_absolute_path(Path(args.render_observation)).resolve(),
            allowed_detector_ids=allowed_render_detectors,
        )

    claims = detectors_mod.detect_claims(
        context=context,
        batches=batches,
        render_claim=render_claim,
    )
    required_collectors = tuple(batch.collector_id for batch in batches)
    stability = _stability_interval_ns(scenario)
    provisional = classify(
        context=context,
        raw_bundle_sha256=str(bundle_digest),
        claims=claims,
        required_collectors=required_collectors,
        stability_interval_ns=stability,
    )
    write_provisional_result(context=context, result=provisional)
    from evidence_handoff.collector.bundles import _atomic_write_json

    summary = {
        "schema": "evidence-classify-result-v1",
        "complete": True,
        "run_id": run_id,
        "outcome": provisional.outcome.value,
        "reason_codes": list(provisional.reason_codes),
        "raw_bundle_sha256": provisional.raw_bundle_sha256,
        "claim_kinds": [claim.claim_kind.value for claim in provisional.claims],
    }
    _atomic_write_json(result_path, summary)
    print(json.dumps({"run_id": run_id, "outcome": provisional.outcome.value}, separators=(",", ":"), sort_keys=True))
    return 0


def _stability_interval_ns(scenario) -> int:
    for adapter in scenario.detection:
        for parameter in adapter.parameters:
            if parameter.name == "stability_interval_ns" and isinstance(parameter.value, int):
                return int(parameter.value)
    return _DEFAULT_STABILITY_INTERVAL_NS


def _handle_redact(args: argparse.Namespace) -> int:
    scenario_path = require_existing_file(Path(args.scenario))
    _refuse_plan117_v5_on_legacy_route(scenario_path)
    workspace_root = require_absolute_path(Path(args.workspace_root)).resolve()
    capture_root = require_directory(Path(args.capture_root), create=False)
    staging_root = require_directory(Path(args.staging_root), create=True)
    quarantine_root = require_directory(Path(args.quarantine_root), create=True)
    sanitized_root = require_directory(Path(args.sanitized_root), create=True)
    report_path = require_absolute_path(Path(args.report)).resolve()
    result_path = require_absolute_path(Path(args.result)).resolve()
    if not workspace_root.is_dir():
        raise HostError("workspace_missing")
    user_data_roots = tuple(require_absolute_path(Path(path)).resolve() for path in args.user_data_root)
    if not user_data_roots:
        raise HostError("user_data_root_required")
    for root in user_data_roots:
        if not root.is_dir():
            raise HostError("user_data_root_missing")
    forbidden_extra = tuple(require_absolute_path(Path(path)).resolve() for path in (args.forbidden_root or []))
    redaction_mod.validate_redaction_custody_roots(
        workspace_root=workspace_root,
        capture_root=capture_root,
        staging_root=staging_root,
        quarantine_root=quarantine_root,
        sanitized_root=sanitized_root,
        user_data_roots=user_data_roots,
        forbidden_roots=forbidden_extra,
    )
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    registry = build_registry()
    assert_scenario_adapters_registered(scenario, registry)
    digest = scenario_sha256(scenario, bindings)
    existing = _find_run_for_digest(capture_root, digest)
    if existing is None:
        raise HostError("run_dir_missing")
    run_id, origin = existing
    context = RunContext(
        schema="evidence-run-v1",
        scenario_id=scenario.scenario_id,
        run_id=run_id,
        scenario_sha256=digest,
        capture_root=capture_root,
        monotonic_origin_ns=origin,
    )

    # Authorization failures are expected stage outcomes: do not mutate provisional/raw.
    authorized = redaction_mod.authorize_redaction_launch(workspace_root=workspace_root)
    host_context = redaction_mod.build_redaction_host_context(
        authorized_launch=authorized,
        workspace_root=workspace_root,
        user_data_roots=user_data_roots,
        temporary_capture_root=capture_root,
        staging_root=staging_root,
        quarantine_root=quarantine_root,
        operator_forbidden_roots=forbidden_extra,
    )
    if workspace_root not in host_context.forbidden_persistence_roots:
        raise HostError("forbidden_roots_missing_workspace")
    runtime = redaction_mod.convert_host_context(host_context)
    # Drop host-only objects immediately after conversion.
    del authorized, host_context

    approval = None
    if args.screenshot_approval is not None:
        approval = redaction_mod.load_screenshot_approval(Path(args.screenshot_approval))

    gate_results, provisional = redaction_mod.redact_raw_bundle(
        context=context,
        destination_root=sanitized_root,
        runtime=runtime,
        screenshot_approval=approval,
    )
    summary = {
        "schema": "evidence-redact-result-v1",
        "complete": True,
        "run_id": run_id,
        "outcome": provisional.outcome.value,
        "dispositions": [result.disposition.value for result in gate_results],
        "reason_codes": [result.reason_code for result in gate_results],
    }
    from evidence_handoff.collector.bundles import _atomic_write_json

    _atomic_write_json(result_path, summary)

    if redaction_mod.report_eligible(gate_results):
        reports_mod.write_evidence_report(
            report_path=report_path,
            scenario_id=scenario.scenario_id,
            run_id=run_id,
            provisional=provisional,
            gate_results=gate_results,
        )
    else:
        # Required rejected/quarantined/awaiting evidence blocks report creation.
        if report_path.exists():
            raise HostError("report_partial_forbidden")
        print(
            json.dumps(
                {"run_id": run_id, "report": None, "outcome": provisional.outcome.value},
                separators=(",", ":"),
                sort_keys=True,
            )
        )
        return 0

    print(
        json.dumps(
            {
                "run_id": run_id,
                "report": str(report_path),
                "outcome": provisional.outcome.value,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0


def _plan117_v5_context(args: argparse.Namespace) -> tuple[RunContext, Path, bytes]:
    """Registered scenario + verified run manifest for a v5 stage; returns context, run dir, scenario bytes."""
    scenario_path = require_existing_file(Path(args.scenario))
    scenario_bytes = plan117_mod.require_registered_scenario(scenario_path, PLAN117_V5_CHECKOUT_ROOT)
    capture_root = require_directory(Path(args.capture_root), create=False)
    scenario = load_scenario(scenario_path)
    bindings = resolve_bindings(scenario, tuple(args.bind))
    assert_scenario_adapters_registered(scenario, build_registry())
    digest = scenario_sha256(scenario, bindings)
    existing = _find_run_for_digest(capture_root, digest)
    if existing is None:
        raise HostError("run_dir_missing")
    run_id, origin = existing
    context = RunContext(
        schema="evidence-run-v1",
        scenario_id=scenario.scenario_id,
        run_id=run_id,
        scenario_sha256=digest,
        capture_root=capture_root,
        monotonic_origin_ns=origin,
    )
    return context, capture_root / run_id, scenario_bytes


def _handle_collect_plan117_v5(args: argparse.Namespace) -> int:
    checkout = PLAN117_V5_CHECKOUT_ROOT
    context, run_dir, scenario_bytes = _plan117_v5_context(args)
    if (run_dir / "raw-bundle.json").exists():
        raise HostError("run_already_collected")  # one run ID owns one immutable bundle; never append or merge
    scenario = load_scenario(Path(args.scenario))
    run_preconditions(capture_root=context.capture_root, scenario=scenario, run_id=context.run_id)
    registry, _payload = plan117_mod.load_trusted_registry(checkout)
    try:
        spec = registry.lookup(context.run_id)
    except plan117_contract.ContractError as exc:
        raise HostError(exc.code) from None
    if spec.scenario_sha256 != context.scenario_sha256 or spec.scenario_source_sha256 != plan117_contract.sha256_hex(scenario_bytes):
        raise HostError("run_spec_mismatch")
    scratch = require_absolute_path(Path(args.scratch_parent)).resolve()
    plan117_mod.verify_invocation_record(
        Path(args.invocation_record),
        checkout_root=checkout,
        checkout_commit=_plan117_v5_checkout_head(checkout),
        forbidden_roots=(context.capture_root, scratch),
        run_id=context.run_id,
    )
    fixture, fixture_sha = plan117_mod.load_descriptor_fixture(checkout)
    normal = require_absolute_path(Path(args.normal_source_root)).resolve()
    control = Path(args.invocation_record).resolve(strict=True).parent / f"workspace-approvals-{context.run_id}"
    if any(control == root or control.is_relative_to(root) for root in (normal, checkout, context.capture_root, scratch)):
        raise HostError("approval_control_root_overlap")
    inputs = plan117_mod.CollectInputs(context, spec, fixture, fixture_sha, normal, scratch, control)
    batch = plan117_mod.collect_current_client_gate(inputs, PLAN117_V5_HOST_ACTIONS_FACTORY(checkout))
    try:
        write_raw_bundle(context=context, batches=(batch,))
    except OSError:
        raise HostError("raw_bundle_write_failed") from None  # a storage error's message can carry private paths
    print(
        json.dumps(
            {"run_id": context.run_id, "observations": len(batch.observations), "artifacts": len(batch.artifacts)},
            separators=(",", ":"),
            sort_keys=True,
        )
    )
    return 0


def _handle_redact_plan117_v5(args: argparse.Namespace) -> int:
    from evidence_handoff.collector.bundles import _atomic_write_json, validate_custody_roots

    context, _run_dir, _scenario_bytes = _plan117_v5_context(args)
    staging = require_directory(Path(args.staging_root), create=True)
    quarantine = require_directory(Path(args.quarantine_root), create=True)
    sanitized = require_directory(Path(args.sanitized_root), create=True)
    result_path = require_absolute_path(Path(args.result)).resolve()
    try:
        validate_custody_roots(capture_root=context.capture_root, other_roots=(staging, quarantine, sanitized), forbidden_roots=())
    except ValueError as exc:
        raise HostError(str(exc.args[0]) if exc.args else "path_overlap") from None
    checkout = PLAN117_V5_CHECKOUT_ROOT.resolve()
    if any(root == checkout or root.is_relative_to(checkout) for root in (context.capture_root, staging, quarantine)):
        raise HostError("private_root_inside_checkout")
    protected_roots = (context.capture_root, staging, quarantine, sanitized)
    # A linked trust file can resolve outside the checkout.
    protected_files = {
        (checkout / path).resolve()
        for path in (plan117_mod.SCENARIO_RELATIVE, plan117_mod.APPROVED_RUNS_RELATIVE, plan117_mod.DESCRIPTOR_FIXTURE_RELATIVE)
    }
    receipt = None if args.review_receipt is None else require_absolute_path(Path(args.review_receipt)).resolve()
    if (
        result_path in protected_files
        or result_path == receipt
        or any(result_path.is_relative_to(root) for root in (*protected_roots, checkout))
    ):
        raise HostError("redact_result_path_overlap")
    redaction_mod.reject_cloud_sync_roots(protected_roots)
    tokens = tuple(PLAN117_V5_IDENTITY_TOKENS_FACTORY())
    if receipt is None:
        staged = plan117_mod.stage_redaction(context, staging_root=staging, quarantine_root=quarantine, identity_tokens=tokens)
        summary = {"status": staged.status, "gate": staged.gate.to_json()}
    else:
        if receipt.is_relative_to(sanitized):
            raise HostError("receipt_inside_promoted_root")
        try:
            plan117_mod.promote_with_receipt(
                context, staging_root=staging, sanitized_root=sanitized, receipt_path=receipt, identity_tokens=tokens
            )
        except plan117_mod.PromotionStop as exc:
            print(
                json.dumps(
                    {"run_id": context.run_id, "status": "refused", "gate": exc.gate.to_json()}, separators=(",", ":"), sort_keys=True
                )
            )
            raise
        summary = {"status": "promoted"}
    _atomic_write_json(result_path, {"schema": "plan117-v5-redact-result-v1", "complete": True, "run_id": context.run_id, **summary})
    print(json.dumps({"run_id": context.run_id, **summary}, separators=(",", ":"), sort_keys=True))
    return 0


def _handle_inspect(args: argparse.Namespace) -> int:
    summary = reports_mod.inspect_report(report_path=Path(args.report))
    print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
    return 0


def _find_run_for_digest(capture_root: Path, digest: str) -> tuple[str, int] | None:
    matches: list[tuple[str, int]] = []
    for path in sorted(capture_root.iterdir()):
        manifest = path / "run-manifest.json"
        if not manifest.is_file():
            continue
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        if payload.get("scenario_sha256") == digest and payload.get("complete") is True:
            matches.append((str(payload["run_id"]), int(payload["monotonic_origin_ns"])))
    if not matches:
        return None
    return matches[-1]


if __name__ == "__main__":
    raise SystemExit(main())
