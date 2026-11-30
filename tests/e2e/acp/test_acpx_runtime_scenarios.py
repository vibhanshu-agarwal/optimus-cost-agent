"""Agent-run ACP scenario suite (#748): real Optimus driven by the independent acpx runtime, against the suite's stub provider.

acpx (pinned in tests/fixtures/acp_scenarios/package.json) owns the protocol; the runner only scripts answers and records.
The launch needs a slot the operator approved once (tests/support/acp_suite_slot.py): set TEST_ACP_SUITE_SLOT to its
folder. Zero paid: the Gateway's upstream is the stub, which never forwards.

Setup, once per machine:
  npm ci --ignore-scripts --prefix tests/fixtures/acp_scenarios
  .venv\\Scripts\\python -m tests.support.acp_suite_slot prepare <slot-dir>   then the operator runs <slot-dir>\\approve.cmd
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import keyring
import pytest

from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.acp.trusted_paths import resolve_trusted_operator_roots, resolve_workspace_identity
from tests.support.acp_suite_slot import Slot
from tests.support.keyring_isolation import keyring_for_test

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.requires_acpx,
    pytest.mark.requires_os_keyring,  # reads the slot's durable approval; never writes
    pytest.mark.requires_redis,  # Optimus's own session state
    pytest.mark.skipif(sys.platform != "win32", reason="the slot launcher is a Windows .cmd; CI launch path is #752"),
]

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "acp_scenarios"
SLOT_ENV = "TEST_ACP_SUITE_SLOT"
CHAT_PATH = "/api/v1/chat/completions"


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _require_slot(node: pytest.Item | pytest.Module) -> Slot:
    raw = os.environ.get(SLOT_ENV, "").strip()
    if not raw:
        pytest.fail(f"set {SLOT_ENV} to an approved slot folder (python -m tests.support.acp_suite_slot prepare <dir>)")
    slot = Slot.load(Path(raw))
    roots = resolve_trusted_operator_roots(platform_name=sys.platform)
    # a module fixture runs before the per-test keyring fixture, so open the host keyring explicitly (the store's
    # constructor already reads the signing key)
    with keyring_for_test(node):
        store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=roots.approval_runtime_root)
        approval = store.read_durable(resolve_workspace_identity(slot.workspace).digest)
    if approval is None or not slot.runtime_root.is_dir():
        pytest.fail(f"slot not approved: the operator runs {slot.root / 'approve.cmd'} in an interactive terminal")
    for port in (slot.gateway_port, slot.stub_port):
        if not _port_is_free(port):
            pytest.fail(f"port {port} is already in use; another run or a stale Gateway holds it")
    return slot


def _run_scenario(slot: Slot, name: str) -> tuple[dict[str, Any], list[dict[str, Any]], Path]:
    node = shutil.which("node")
    if node is None or not (FIXTURE / "node_modules" / "acpx").is_dir():
        pytest.fail("acpx is not installed: npm ci --ignore-scripts --prefix tests/fixtures/acp_scenarios")
    slot.reset_workspace()
    out = slot.root / "runs" / f"{name}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
    out.mkdir(parents=True)
    launcher = slot.write_launcher(out / "run-agent.cmd", Path(sys.executable).parent)
    stub = subprocess.Popen([sys.executable, "-I", str(FIXTURE / "stub_provider.py"), str(out), str(slot.stub_port), "900"])
    try:
        deadline = time.monotonic() + 10
        while _port_is_free(slot.stub_port):
            if time.monotonic() > deadline or stub.poll() is not None:
                pytest.fail("the stub provider did not start")
            time.sleep(0.1)
        runner = subprocess.run(
            [node, str(FIXTURE / "runner.mjs"), str(FIXTURE / "scenarios" / f"{name}.json"), str(slot.workspace), str(launcher), str(out)],
            check=False,
            timeout=600,
        )
    finally:
        stub.terminate()
        stub.wait(timeout=10)
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert runner.returncode == 0 and results["error"] is None, f"runner failed ({runner.returncode}): {results['error']}; evidence {out}"
    stub_rows = [json.loads(line) for line in (out / "stub-requests.ndjson").read_text(encoding="utf-8").splitlines()]
    return results, stub_rows, out


@pytest.fixture(scope="module")
def core_turns(request: pytest.FixtureRequest) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], Path]:
    results, stub_rows, out = _run_scenario(_require_slot(request.node), "core_turns")
    return {step["id"]: step for step in results["steps"]}, stub_rows, out


def _outcome(step: dict[str, Any]) -> tuple[str | None, str | None]:
    result = step["result"]
    return result.get("stopReason"), (result.get("_meta") or {}).get("outcome")


def test_zero_paid_every_model_call_reached_the_stub(core_turns) -> None:
    _, stub_rows, out = core_turns
    served = [row for row in stub_rows if row.get("path")]
    assert served, f"no request reached the stub; evidence {out}"
    assert all(row["outcome"] == "served" for row in served), served
    assert sum(row["path"] == CHAT_PATH for row in served) == 4, "one chat request per prompt turn"


def test_rejecting_the_plan_writes_nothing(core_turns) -> None:
    steps, _, _ = core_turns
    step = steps["reject"]
    assert [p["answered"] for p in step["permissions"]] == ["cancel"]
    assert step["permissions"][0]["options"] == [{"optionId": "approve", "kind": "allow_once"}, {"optionId": "cancel", "kind": "reject_once"}]
    assert _outcome(step) == ("cancelled", "rejected")
    assert step["files"]["out.py"] is None


def test_approving_the_plan_writes_the_file(core_turns) -> None:
    steps, _, _ = core_turns
    step = steps["approve"]
    assert [p["answered"] for p in step["permissions"]] == ["approve"]
    assert _outcome(step) == ("end_turn", "completed")
    assert step["files"]["out.py"] == "x\n"
    assert step["usage"], "a committed turn sends usage_update"


def test_chat_mode_answers_without_a_permission(core_turns) -> None:
    steps, _, _ = core_turns
    step = steps["chat"]
    assert step["permissions"] == []
    assert _outcome(step) == ("end_turn", "completed")
    assert "Stub answer for S3" in step["text"]
    assert step["files"]["out.py"] == "x\n"


def test_cancel_while_the_permission_is_pending_changes_nothing(core_turns) -> None:
    steps, _, _ = core_turns
    step = steps["cancel-pending"]
    assert len(step["permissions"]) == 1, "back in Agent mode, the plan asks for approval"
    assert step["result"]["status"] == "cancelled"
    assert _outcome(step) == ("cancelled", "cancelled")
    assert step["files"]["out.py"] == "x\n"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="#750: a rejected or cancelled turn sends no usage_update, so its spend is not reported")
def test_uncommitted_turns_report_their_spend(core_turns) -> None:
    steps, _, _ = core_turns
    assert steps["reject"]["usage"] and steps["cancel-pending"]["usage"]
