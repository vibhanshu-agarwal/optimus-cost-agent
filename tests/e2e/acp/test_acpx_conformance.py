"""Windows protocol baseline for the #748 suite, using acpx's upstream conformance runner."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from optimus.acp.subprocess_env import system_environ_view
from tests.e2e.acp.test_acpx_runtime_scenarios import REPO, _gateway_requests, _ndjson, _port_is_free, _require_slots, _wait_for_stub
from tests.support.acp_scenarios import FIXTURE
from tests.support.acp_suite_slot import GATEWAY_REQUEST_ID, SESSION_ID, Slot
from tests.support.acpx_conformance import (
    PROFILE,
    PROFILE_PATH,
    RUNNER_PATH,
    TSX_PATH,
    file_digest,
    installed_inputs,
    optimus_source,
    startup_observations,
    stub_request_count,
    upstream_source,
    validate_report,
)
from tools.process_tree import kill_tree, popen, wait_for_empty

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.requires_acpx,
    pytest.mark.requires_os_keyring,
    pytest.mark.requires_redis,
    pytest.mark.skipif(sys.platform != "win32", reason="the approved conformance patch and slot launcher target Windows"),
]

UPSTREAM_ENV = "TEST_ACPX_CONFORMANCE_CHECKOUT"
RUNNER_SECONDS = 1800
CLEANUP_SECONDS = 30
PATCH = FIXTURE / "acpx-v0.23.0-windows-budgets.patch"


def _stop_job(process: subprocess.Popen[bytes]) -> bool:
    deadline = time.monotonic() + CLEANUP_SECONDS
    try:
        kill_tree(process)
    finally:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    return wait_for_empty(process, deadline=deadline)


def _ports_released(slot: Slot) -> bool:
    deadline = time.monotonic() + CLEANUP_SECONDS
    while True:
        if _port_is_free(slot.gateway_port) and _port_is_free(slot.stub_port):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _redis_cleanup(slot: Slot, trace: Path) -> dict[str, int]:
    """Only use valid IDs from the run's own trace and touch only this slot's database."""
    sessions: set[str] = set()
    rows: list[dict[str, Any]] = []
    partial = 0
    if trace.exists():
        for raw in trace.read_bytes().splitlines():
            try:
                row = json.loads(raw)
            except ValueError:
                partial += 1
                continue
            if not isinstance(row, dict):
                partial += 1
                continue
            rows.append(row)
            data = row.get("data")
            if isinstance(data, dict) and isinstance(session := data.get("session_id"), str) and SESSION_ID.fullmatch(session):
                sessions.add(session)
    requests = {request for request in _gateway_requests(rows) if GATEWAY_REQUEST_ID.fullmatch(request)}
    slot.verify_redis()
    deleted = sum(slot.delete_run_state(session, requests) for session in sorted(sessions))
    return {
        "after": slot.redis_keys("*"),
        "keys_and_claims_deleted": deleted,
        "sessions": len(sessions),
        "gateway_requests": len(requests),
        "malformed_trace_rows": partial,
    }


def _runner_command(node: str, checkout: Path, agent: Path, workspace: Path, out: Path) -> list[str]:
    trace = out / "debug-acp.ndjson"
    if any("'" in str(path) for path in (agent, workspace, trace)):
        raise ValueError("agent, workspace and trace paths must be representable in the upstream command splitter")
    command = f"'{agent}' --workspace-root '{workspace}' --debug-trace --debug-log '{trace}'"
    return [
        node,
        str(checkout / TSX_PATH),
        str(checkout / RUNNER_PATH),
        "--profile",
        str(checkout / PROFILE_PATH),
        "--cases-dir",
        str(checkout / "conformance/cases"),
        "--agent-command",
        command,
        "--cwd",
        str(workspace),
        "--format",
        "json",
        "--report",
        str(out / "report.json"),
    ]


def _report_facts(out: Path, summary: dict[str, Any]) -> dict[str, Any]:
    path = out / "report.json"
    raw = path.read_bytes()
    summary["report_sha256"] = hashlib.sha256(raw).hexdigest()
    report = json.loads(raw)
    cases = validate_report(report)
    summary["cases"] = [{"id": case["id"], "duration_ms": case["durationMs"]} for case in cases]
    return report


def _run(slot: Slot, checkout: Path, node: str, agent: Path, out: Path) -> list[str]:
    """Run exactly once and finalize every evidence check while the slot lease is held."""
    failures: list[str] = []
    summary: dict[str, Any] = {"profile": PROFILE, "slot_database": slot.redis_db, "verdict": "fail", "failures": failures}
    trace = out / "debug-acp.ndjson"
    stub_log = out / "stub-requests.ndjson"
    runner: subprocess.Popen[bytes] | None = None
    stub: subprocess.Popen[bytes] | None = None
    owns_empty_database = False
    started = time.monotonic()

    def record_error(check: str, exc: Exception) -> None:
        failures.append(check)
        with (out / "errors.txt").open("a", encoding="utf-8") as log:
            log.write(f"{check}: {type(exc).__name__}: {exc}\n")

    def observe(check: str, action: Callable[[], Any]) -> Any:
        try:
            value = action()
        except Exception as exc:
            record_error(check, exc)
            return None
        summary[check] = value
        return value

    try:
        summary["upstream_before"] = upstream_source(checkout)
        summary["install_before"] = installed_inputs(checkout)
        source = optimus_source(REPO)
        summary["optimus_before"] = source
        if source["dirty"]:
            raise ValueError("Optimus source checkout must be clean")
        summary["patch_sha256"] = file_digest(PATCH)
        summary["agent_sha256"] = file_digest(agent)
        system = system_environ_view(os.environ)
        env = system | slot.launch_env()
        summary["node_version"] = subprocess.run(
            [node, "--version"], check=True, capture_output=True, text=True, env=system, timeout=10
        ).stdout.strip()
        argv = _runner_command(node, checkout, agent, slot.workspace, out)
        if not (_port_is_free(slot.gateway_port) and _port_is_free(slot.stub_port)):
            raise RuntimeError("a slot port is busy")
        slot.verify_redis()
        summary["redis_before"] = slot.redis_keys("*")
        if summary["redis_before"] != 0:
            raise RuntimeError("the slot Redis database is not empty")
        owns_empty_database = True
        slot.reset_workspace()

        with (
            (out / "stub-output.txt").open("wb") as stub_log_file,
            (out / "runner-stdout.txt").open("wb") as stdout,
            (out / "runner-stderr.txt").open("wb") as stderr,
        ):
            summary["stub_job_empty"] = False
            stub = popen(
                [
                    sys.executable,
                    "-I",
                    str(FIXTURE / "stub_provider.py"),
                    str(out),
                    "--reject-all",
                    str(slot.stub_port),
                    str(RUNNER_SECONDS + 30),
                ],
                env=system,
                stdin=subprocess.DEVNULL,
                stdout=stub_log_file,
                stderr=subprocess.STDOUT,
                cwd=slot.workspace,
            )
            _wait_for_stub(stub, stub_log, slot.stub_port)
            summary["runner_job_empty"] = False
            runner = popen(argv, cwd=slot.workspace, env=env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
            try:
                summary["runner_exit"] = runner.wait(timeout=RUNNER_SECONDS)
            except subprocess.TimeoutExpired:
                summary["runner_exit"] = "timeout"
                failures.append("runner timeout")
            if summary["runner_exit"] != 0:
                failures.append("runner exit")
    except Exception as exc:
        record_error("setup or execution", exc)
    finally:
        try:
            if runner is not None and observe("runner_job_empty", lambda: _stop_job(runner)) is not True:
                failures.append("runner containment")
            if stub is not None and observe("stub_job_empty", lambda: _stop_job(stub)) is not True:
                failures.append("stub containment")
            if observe("ports_released", lambda: _ports_released(slot)) is not True:
                failures.append("ports still in use")
            if owns_empty_database and summary.get("runner_job_empty") is not False:
                custody = observe("redis_cleanup", lambda: _redis_cleanup(slot, trace))
                if not custody or custody["after"] != 0 or custody["malformed_trace_rows"]:
                    failures.append("Redis cleanup or trace incomplete")
            if summary.get("redis_cleanup", {}).get("after") != 0:
                failures.append("unconfirmed Redis cleanup")
            if observe("upstream_after", lambda: upstream_source(checkout)) != summary.get("upstream_before"):
                failures.append("upstream source changed")
            if observe("install_after", lambda: installed_inputs(checkout)) != summary.get("install_before"):
                failures.append("upstream install changed")
            if observe("optimus_after", lambda: optimus_source(REPO)) != summary.get("optimus_before"):
                failures.append("Optimus source changed")
            report = observe("report", lambda: _report_facts(out, summary))
            summary.pop("report", None)  # the upstream JSON contains workstation paths
            if report is not None:
                observe("startup", lambda: startup_observations(report, _ndjson(trace)))
            traffic = observe("stub_500_requests", lambda: stub_request_count(_ndjson(stub_log), slot.stub_port))
            if traffic and not summary.get("redis_cleanup", {}).get("sessions"):
                failures.append("stub traffic without a validated session")
        finally:
            summary["elapsed_seconds"] = round(time.monotonic() - started, 2)
            if not failures and summary.get("runner_exit") == 0:
                summary["verdict"] = "pass"
            (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return failures


def test_acp_core_v1_on_approved_plain_slot(request: pytest.FixtureRequest) -> None:
    raw = os.environ.get(UPSTREAM_ENV)
    if not raw:
        pytest.fail(f"set {UPSTREAM_ENV} to the dedicated patched upstream checkout")
    checkout = Path(raw).resolve(strict=True)
    slots = _require_slots(request.node)
    if len(slots) != 1 or slots[0].features:
        pytest.fail("select exactly one approved plain slot with TEST_ACP_SUITE_SLOT")
    slot = slots[0]
    if checkout.is_relative_to(slot.root) or slot.root.is_relative_to(checkout):
        pytest.fail("keep the dedicated upstream checkout and slot in separate directories")
    node = shutil.which("node.exe")
    agent = Path(sys.executable).parent / "optimus-agent.exe"
    if not node or not agent.is_file() or agent.parent.resolve() != (REPO / ".venv/Scripts").resolve():
        pytest.fail("use a trusted native Node executable and this worktree's .venv Python and Optimus launcher")

    with slot.lease():
        runs = slot.root / "runs"
        runs.mkdir(exist_ok=True)
        out = Path(tempfile.mkdtemp(prefix="conformance-", dir=runs))
        print(f"Raw conformance artifacts: {out}")
        failures = _run(slot, checkout, str(Path(node).resolve(strict=True)), agent, out)
        assert not failures, f"conformance gate failed ({', '.join(failures)}). See {out / 'summary.json'} and raw artifacts."
