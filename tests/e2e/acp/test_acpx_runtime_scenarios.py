"""Agent-run ACP scenario suite (#748): real Optimus driven by the independent acpx runtime, against the suite's stub provider.

acpx (pinned in tests/fixtures/acp_scenarios/package.json) owns the protocol; the runner only scripts answers and records.
The launch needs a slot the operator approved once (tests/support/acp_suite_slot.py): set TEST_ACP_SUITE_SLOT to its
folder. Zero paid: the Gateway's upstream is the stub, which never forwards and fails any request nobody scripted.

Setup, once per machine:
  npm ci --ignore-scripts --prefix tests/fixtures/acp_scenarios
  .venv\\Scripts\\python -m tests.support.acp_suite_slot prepare <slot-dir>   then the operator runs <slot-dir>\\approve.cmd
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import keyring
import pytest

from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore
from optimus.acp.operator_paths import WorkspaceRuntimeRootError, require_workspace_runtime_root
from optimus.acp.trusted_paths import resolve_trusted_operator_roots, resolve_workspace_identity
from optimus.runtime.process_tree import kill_tree, popen
from tests.support.acp_suite_slot import SEED_FILES, Slot, SlotError
from tests.support.keyring_isolation import keyring_for_test

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.requires_acpx,
    pytest.mark.requires_os_keyring,  # reads the slot's durable approval; never writes
    pytest.mark.requires_redis,  # Optimus's own session state
    pytest.mark.skipif(sys.platform != "win32", reason="the slot launcher is a Windows .cmd; CI launch path is #752"),
]

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "acp_scenarios"
REPO = FIXTURE.parents[2]
SLOT_ENV = "TEST_ACP_SUITE_SLOT"
CHAT_PATH = "/api/v1/chat/completions"
SYSTEMONE_PATH = "/api/v1/systemone"
CALL_COST = Decimal("0.00001")  # the stub's synthetic cost per call, chat and System One alike
RUNNER_SECONDS = 600


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _ndjson(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []


def _require_slot(node: pytest.Item | pytest.Module) -> Slot:
    raw = os.environ.get(SLOT_ENV, "").strip()
    if not raw:
        pytest.fail(f"set {SLOT_ENV} to an approved slot folder (python -m tests.support.acp_suite_slot prepare <dir>)")
    try:
        slot = Slot.load(Path(raw))
    except (OSError, KeyError, ValueError, SlotError) as exc:
        pytest.fail(f"{SLOT_ENV}={raw} is not a usable slot: {exc}")
    approve = f"slot not approved: the operator runs {slot.root / 'approve.cmd'} in an interactive terminal"
    try:
        require_workspace_runtime_root(slot.runtime_root)  # the production check, before any keyring access
    except WorkspaceRuntimeRootError:
        pytest.fail(approve)
    roots = resolve_trusted_operator_roots(platform_name=sys.platform)
    # a module fixture runs before the per-test keyring fixture, so open the host keyring for these reads explicitly;
    # open_existing never creates the signing key
    with keyring_for_test(node):
        try:
            store = KeyringApprovalStore.open_existing(keyring_backend=keyring, runtime_root=roots.approval_runtime_root)
            approval = store.read_durable(resolve_workspace_identity(slot.workspace).digest)
        except ApprovalError as exc:
            pytest.fail(f"{approve} ({exc.code})")
    if approval is None:
        pytest.fail(approve)
    return slot


def _require_acpx() -> str:
    node = shutil.which("node")
    installed = FIXTURE / "node_modules" / "acpx" / "package.json"
    if node is None or not installed.is_file():
        pytest.fail("acpx is not installed: npm ci --ignore-scripts --prefix tests/fixtures/acp_scenarios")
    pinned = json.loads((FIXTURE / "package.json").read_text(encoding="utf-8"))["dependencies"]["acpx"]
    version = json.loads(installed.read_text(encoding="utf-8"))["version"]
    if version != pinned:
        pytest.fail(f"installed acpx {version} is not the pinned {pinned}: npm ci --ignore-scripts --prefix tests/fixtures/acp_scenarios")
    return node


def _wait_for_stub(stub: subprocess.Popen[bytes], log: Path, port: int) -> None:
    """Ready only when this run's stub logged its start row (written after the bind) and is still alive."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if stub.poll() is not None:
            pytest.fail(f"the stub provider exited ({stub.returncode}) before it was ready")
        if any(row.get("event") == "start" and row.get("port") == port for row in _ndjson(log)):
            return
        time.sleep(0.1)
    pytest.fail("the stub provider did not report ready")


def _run_scenario(slot: Slot, name: str) -> dict[str, Any]:
    node = _require_acpx()
    scenario = FIXTURE / "scenarios" / f"{name}.json"
    trace = slot.runtime_root / "debug-acp.ndjson"
    with slot.lease():
        for port in (slot.gateway_port, slot.stub_port):
            if not _port_is_free(port):
                pytest.fail(f"port {port} is already in use; a stale Gateway or another process holds it")
        slot.reset_workspace()
        trace_offset = trace.stat().st_size if trace.exists() else 0
        out = slot.root / "runs" / f"{name}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}"
        out.mkdir(parents=True)
        launcher = slot.write_launcher(out / "run-agent.cmd", Path(sys.executable).parent)
        stub = subprocess.Popen([sys.executable, "-I", str(FIXTURE / "stub_provider.py"), str(out), str(slot.stub_port), "900"])
        runner_exit: int | str = "not started"
        try:
            _wait_for_stub(stub, out / "stub-requests.ndjson", slot.stub_port)
            with (out / "runner-stdout.txt").open("wb") as stdout, (out / "runner-stderr.txt").open("wb") as stderr:
                runner = popen([node, str(FIXTURE / "runner.mjs"), str(scenario), str(slot.workspace), str(launcher), str(out)], stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
                try:
                    runner_exit = runner.wait(timeout=RUNNER_SECONDS)
                except subprocess.TimeoutExpired:
                    runner_exit = f"timed out after {RUNNER_SECONDS} s"
                finally:
                    kill_tree(runner)  # node, the agent and its Gateway are one job: nothing outlives the run
        finally:
            stub.terminate()
            stub.wait(timeout=10)
        released = time.monotonic() + 15
        while not (_port_is_free(slot.gateway_port) and _port_is_free(slot.stub_port)):
            if time.monotonic() > released:
                pytest.fail(f"a slot port is still held after teardown; evidence {out}")
            time.sleep(0.2)
    with trace.open("rb") as handle:
        handle.seek(trace_offset)
        (out / "debug-acp.ndjson").write_bytes(handle.read())
    manifest = {
        "repository_head": subprocess.run(["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True, check=False).stdout.strip(),
        "runner_exit": runner_exit,
        "sha256": {p.name: _sha256(p) for p in (FIXTURE / "runner.mjs", FIXTURE / "stub_provider.py", FIXTURE / "package-lock.json", scenario, launcher)},
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    results = json.loads((out / "results.json").read_text(encoding="utf-8")) if (out / "results.json").exists() else {"error": "no results.json"}
    assert runner_exit == 0 and results["error"] is None, f"runner failed ({runner_exit}): {results['error']}; evidence {out}"
    return {
        "scenario": json.loads(scenario.read_text(encoding="utf-8")),
        "results": results,
        "steps": {step["id"]: step for step in results["steps"]},
        "stub": [row for row in _ndjson(out / "stub-requests.ndjson") if row.get("path")],
        "wire": [row["message"] | {"_direction": row["direction"]} for row in _ndjson(out / "wire.ndjson")],
        "trace": _ndjson(out / "debug-acp.ndjson"),
        "out": out,
    }


@pytest.fixture(scope="module")
def core_turns(request: pytest.FixtureRequest) -> dict[str, Any]:
    return _run_scenario(_require_slot(request.node), "core_turns")


def _outcome(step: dict[str, Any]) -> tuple[str | None, str | None]:
    result = step["result"]
    return result.get("stopReason"), (result.get("_meta") or {}).get("outcome")


def _cumulative_cost(run: dict[str, Any], chat_case: str) -> Decimal:
    """The session cost Optimus should report after the turn whose chat call is `chat_case`: every stub call so far."""
    calls = [row["case"] for row in run["stub"]]
    return CALL_COST * (calls.index(chat_case) + 1)


def _reported_cost(step: dict[str, Any]) -> Decimal:
    costs = [usage["cost"] for usage in step["usage"]]
    assert costs and all(cost is not None for cost in costs), f"usage_update without a cost: {step['usage']}"
    return Decimal(str(costs[-1]["amount"]))


def _session_prompts(run: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in run["wire"] if m["_direction"] == "outbound" and m.get("method") == "session/prompt"]


def test_the_run_is_identified(core_turns) -> None:
    pinned = json.loads((FIXTURE / "package.json").read_text(encoding="utf-8"))["dependencies"]["acpx"]
    assert core_turns["results"]["acpxVersion"] == pinned
    assert [step["id"] for step in core_turns["results"]["steps"]] == [step["id"] for step in core_turns["scenario"]["steps"]]
    assert (core_turns["out"] / "manifest.json").is_file()


def test_zero_paid_every_model_call_was_scripted(core_turns) -> None:
    rows = core_turns["stub"]
    assert all(row["outcome"] == "served" for row in rows), [row for row in rows if row["outcome"] != "served"]
    assert [row["case"] for row in rows if row["path"] == CHAT_PATH] == ["S1-a", "S2-a", "S3-c", "S4-a"]
    assert sum(row["path"] == SYSTEMONE_PATH for row in rows) == 4, "one Auto classification per prompt turn"


def test_every_turn_ran_on_one_acp_session(core_turns) -> None:
    prompts = _session_prompts(core_turns)
    assert len(prompts) == 4
    assert len({prompt["params"]["sessionId"] for prompt in prompts}) == 1


def test_rejecting_the_plan_writes_nothing(core_turns) -> None:
    step = core_turns["steps"]["reject"]
    assert [p["answered"] for p in step["permissions"]] == ["cancel"]
    assert step["permissions"][0]["options"] == [{"optionId": "approve", "kind": "allow_once"}, {"optionId": "cancel", "kind": "reject_once"}]
    assert _outcome(step) == ("cancelled", "rejected")
    assert step["files"] == SEED_FILES


def test_approving_the_plan_writes_exactly_its_file(core_turns) -> None:
    step = core_turns["steps"]["approve"]
    assert [p["answered"] for p in step["permissions"]] == ["approve"]
    assert _outcome(step) == ("end_turn", "completed")
    assert step["files"] == SEED_FILES | {"out.py": "x\n"}
    assert _reported_cost(step) == _cumulative_cost(core_turns, "S2-a")


def test_chat_mode_answers_without_a_permission(core_turns) -> None:
    step = core_turns["steps"]["chat"]
    assert step["permissions"] == []
    assert _outcome(step) == ("end_turn", "completed")
    assert "Stub answer for S3" in step["text"]
    assert step["files"] == SEED_FILES | {"out.py": "x\n"}
    assert _reported_cost(step) == _cumulative_cost(core_turns, "S3-c")


def test_cancel_while_the_permission_is_pending_changes_nothing(core_turns) -> None:
    step = core_turns["steps"]["cancel-pending"]
    assert [p["answered"] for p in step["permissions"]] == ["cancel-turn"], "back in Agent mode, the plan asks for approval"
    assert step["cancelError"] is None
    assert step["result"]["status"] == "cancelled"
    assert _outcome(step) == ("cancelled", "cancelled")
    assert step["files"] == SEED_FILES | {"out.py": "x\n"}

    wire = core_turns["wire"]
    prompt = _session_prompts(core_turns)[-1]
    session_id = prompt["params"]["sessionId"]
    position = {id(message): index for index, message in enumerate(wire)}
    asked = [m for m in wire if m["_direction"] == "inbound" and m.get("method") == "session/request_permission" and position[id(m)] > position[id(prompt)]]
    assert len(asked) == 1
    cancel = [m for m in wire if m["_direction"] == "outbound" and m.get("method") == "session/cancel" and position[id(m)] > position[id(asked[0])]]
    answer = [m for m in wire if m["_direction"] == "outbound" and "method" not in m and m.get("id") == asked[0]["id"]]
    reply = [m for m in wire if m["_direction"] == "inbound" and "method" not in m and m.get("id") == prompt["id"]]
    assert cancel and answer and reply, "session/cancel, the permission answer and the prompt reply must all be on the wire"
    assert position[id(cancel[0])] < position[id(answer[0])] < position[id(reply[0])]
    assert answer[0]["result"]["outcome"] == {"outcome": "cancelled"}
    assert reply[0]["result"]["stopReason"] == "cancelled"
    received = [row for row in core_turns["trace"] if row.get("message") == "session/cancel notification received"]
    assert [row["data"]["session_id"] for row in received] == [session_id], "Optimus's own trace records the cancel once"


def _spend_or_xfail(run: dict[str, Any], step_id: str, chat_case: str) -> None:
    step = run["steps"][step_id]
    if not step["usage"]:
        pytest.xfail("#750: a rejected or cancelled turn sends no usage_update, so its spend is not reported")
    assert _reported_cost(step) == _cumulative_cost(run, chat_case)


def test_a_rejected_turn_reports_its_spend(core_turns) -> None:
    _spend_or_xfail(core_turns, "reject", "S1-a")


def test_a_cancelled_turn_reports_its_spend(core_turns) -> None:
    _spend_or_xfail(core_turns, "cancel-pending", "S4-a")
