"""Agent-run ACP scenario suite (#748): real Optimus driven by the independent acpx runtime, against the suite's stub provider.

acpx (pinned in tests/fixtures/acp_scenarios/package.json) owns the protocol; the runner only scripts answers and records.
Each scenario file scripts the stub's replies and states what every step must leave behind (format and its check:
tests/support/acp_scenarios.py); this module runs each scenario once and checks every step as its own test. The launch
needs a slot the operator approved once (tests/support/acp_suite_slot.py): set TEST_ACP_SUITE_SLOT to its folder, or to
several separated by os.pathsep (a pool: each run takes a free one, with its own Redis database). Zero paid: the Gateway's
upstream is the stub, which never forwards and fails any request nobody scripted.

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
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import keyring
import pytest

from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore
from optimus.acp.operator_paths import WorkspaceRuntimeRootError, require_workspace_runtime_root
from optimus.acp.trusted_paths import resolve_trusted_operator_roots, resolve_workspace_identity
from optimus.runtime.process_tree import kill_tree, popen, wait_for_empty
from tests.support.acp_memory_slot import ledger_down, ledger_up
from tests.support.acp_prune_workspace import archive_leftover_projects, archive_project, create_project
from tests.support.acp_refusal import assert_wire_refusal
from tests.support.acp_scenarios import (
    ADDED_ENTRIES,
    ANSWER,
    FIXTURE,
    NAMED_MODELS,
    SCENARIO_DIR,
    SCENARIOS,
    calls_of,
    expected_files,
    fill,
    model_calls_of,
    named_model,
    scenario_problems,
    unexplained,
)
from tests.support.acp_suite_slot import SESSION_ID, Slot, SlotError, git, lease_any, load_pool, serving
from tests.support.keyring_isolation import keyring_for_test

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.requires_acpx,
    pytest.mark.requires_os_keyring,  # reads the slot's durable approval; never writes
    pytest.mark.requires_redis,  # Optimus's own session state
    pytest.mark.skipif(sys.platform != "win32", reason="the slot launcher is a Windows .cmd; CI launch path is #752"),
]

REPO = FIXTURE.parents[2]
SLOT_ENV = "TEST_ACP_SUITE_SLOT"
CALL_COST = Decimal("0.00001")  # the stub's synthetic cost per delivered 200 reply, chat and System One alike
RUNNER_SECONDS = 600
CLEANUP_SECONDS = 15
INPUTS = ("runner.mjs", "late_release.mjs", "stub_provider.py", "capture_agent_stderr.py", "package.json", "package-lock.json")
FIXTURE_RECORD = "fixture-gateway.ndjson"  # the fixture Gateway's own record (tests/support/gateway_dependency_fixture.py)
FIXTURE_READY_SECONDS = 60
CANCEL_RECEIVED = "session/cancel notification received"  # Optimus's own debug-trace row
WIRE_TICK = timedelta(milliseconds=1)


def _scenario_steps() -> list[tuple[str, str]]:
    """(scenario, step id) for every step, read at collection so each step is its own test. An unreadable file is one
    placeholder step, so it fails its own tests instead of breaking collection for the whole suite."""
    steps = []
    for name in SCENARIOS:
        try:
            steps += [(name, step["id"]) for step in json.loads((SCENARIO_DIR / f"{name}.json").read_text(encoding="utf-8"))["steps"]]
        except OSError, ValueError, KeyError, TypeError:
            steps.append((name, "<unreadable>"))
    return steps


STEPS = _scenario_steps()


def _port_is_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        return probe.connect_ex(("127.0.0.1", port)) != 0


def _ndjson(path: Path) -> list[dict[str, Any]]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines() if path.exists() else [], start=1):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError as exc:
            raise AssertionError(f"{path} line {number} is not one JSON row ({exc}): {line[:120]!r}") from exc
    return rows


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def _wire_span(message: dict[str, Any]) -> tuple[datetime, datetime]:
    """A wire stamp has millisecond precision (JavaScript Date) while the stub logs microseconds: the event happened
    somewhere in [stamp, stamp + 1 ms), so every comparison with stub times uses that interval."""
    start = _when(message["_at"])
    return start, start + WIRE_TICK


def _source_state(scenario: Path) -> dict[str, Any]:
    """What is under test: the repository head, its uncommitted changes and the suite's own inputs."""
    head = git(["rev-parse", "HEAD"], REPO)
    assert len(head) == 40, f"no repository head: {head!r}"
    hashes = {name: hashlib.sha256((FIXTURE / name).read_bytes()).hexdigest() for name in INPUTS}
    hashes[scenario.name] = hashlib.sha256(scenario.read_bytes()).hexdigest()
    hashes["acp_refusal.py"] = hashlib.sha256((REPO / "tests/support/acp_refusal.py").read_bytes()).hexdigest()
    hashes["acp_refusal_lock.py"] = hashlib.sha256((REPO / "tests/support/acp_refusal_lock.py").read_bytes()).hexdigest()
    hashes["acp_prune_workspace.py"] = hashlib.sha256((REPO / "tests/support/acp_prune_workspace.py").read_bytes()).hexdigest()
    hashes["acp_suite_slot.py"] = hashlib.sha256((REPO / "tests/support/acp_suite_slot.py").read_bytes()).hexdigest()
    return {"head": head, "status": git(["status", "--porcelain", "--untracked-files=no"], REPO), "sha256": hashes}


def _require_slots(node: pytest.Item | pytest.Module) -> list[Slot]:
    """Every slot of the pool, each approved: an unapproved one fails the run instead of being passed over."""
    raw = os.environ.get(SLOT_ENV, "").strip()
    if not raw:
        pytest.fail(f"set {SLOT_ENV} to an approved slot folder (python -m tests.support.acp_suite_slot prepare <dir>)")
    try:
        slots = load_pool(raw)
    except (OSError, KeyError, ValueError, SlotError) as exc:
        pytest.fail(f"{SLOT_ENV}={raw} is not a usable slot pool: {exc}")
    roots = resolve_trusted_operator_roots(platform_name=sys.platform)
    for slot in slots:
        approve = f"slot not approved: the operator runs {slot.root / 'approve.cmd'} in an interactive terminal"
        try:
            require_workspace_runtime_root(slot.runtime_root)  # the production check, before any keyring access
        except WorkspaceRuntimeRootError:
            pytest.fail(approve)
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
    return slots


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
            raise RuntimeError(f"the stub provider exited ({stub.returncode}) before it was ready")
        if any(row.get("event") == "start" and row.get("port") == port for row in _ndjson(log)):
            return
        time.sleep(0.1)
    raise RuntimeError("the stub provider did not report ready")


def _drive(
    node: str,
    workspace: Path,
    scenario: Path,
    launcher: Path,
    out: Path,
    manifest: dict[str, Any],
    seconds: float,
    *,
    refusal: bool = False,
) -> None:
    """Start the runner as one job, wait, then end the whole job and confirm it is empty."""
    with (out / "runner-stdout.txt").open("wb") as stdout, (out / "runner-stderr.txt").open("wb") as stderr:
        manifest["cleanup"] = "runner start unconfirmed"
        runner = popen(
            [node, str(FIXTURE / "runner.mjs"), str(scenario), str(workspace), str(launcher), str(out)]
            + (
                [
                    sys.executable,
                    str(
                        resolve_trusted_operator_roots(platform_name=sys.platform).approval_runtime_root / "locks" / "approval-service.lock"
                    ),
                    str(REPO / "tests/support/acp_refusal_lock.py"),
                ]
                if refusal
                else []
            ),
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
        )
        try:
            manifest["runner_exit"] = runner.wait(timeout=seconds)
        except subprocess.TimeoutExpired:
            manifest["runner_exit"] = f"timed out after {seconds} s"
        finally:
            kill_tree(runner)  # node, the agent and its Gateway are one job: nothing outlives the run
            deadline = time.monotonic() + CLEANUP_SECONDS
            try:
                runner.wait(timeout=CLEANUP_SECONDS)
                manifest["cleanup"] = "job empty" if wait_for_empty(runner, deadline=deadline) else "job still has processes"
            except subprocess.TimeoutExpired:
                manifest["cleanup"] = "runner not reaped"


def _fixture_inputs(slot: Slot, scenario: dict[str, Any]) -> list[str]:
    """Plan 12.17 Task 6: the fixture Gateway's corpus and controls, each by the digest the slot's record binds, so a run never
    serves inputs the operator did not prepare."""
    record = json.loads((slot.root / "slot.json").read_text(encoding="utf-8")).get("dependency_fixture")
    if not isinstance(record, dict):
        raise RuntimeError("the slot records no dependency_fixture inputs: python -m tests.support.acp_memory_slot add-dependency")

    def checked(entry: dict[str, str]) -> str:
        path = Path(entry["path"])
        if "hex:" + hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise RuntimeError(f"{path.name} is not the input the slot recorded")
        return str(path)

    fixture = scenario["fixture"]
    argv = ["--corpus", checked(record["corpus"]), "--bodies", str(record["bodies"])]
    for name in fixture["controls"]:
        if name not in record["controls"]:
            raise RuntimeError(f"the slot records no control {name}")
        argv += ["--control", checked(record["controls"][name])]
    if "hold" in fixture:
        argv += ["--hold", fixture["hold"], "--hold-seconds", str(fixture["hold_seconds"])]
    if "hold_open_seconds" in fixture:
        argv += ["--hold-open-seconds", str(fixture["hold_open_seconds"])]
    return argv


def _start_fixture(slot: Slot, scenario: dict[str, Any], out: Path) -> subprocess.Popen[bytes]:
    """The Gateway the agent borrows (#465): ready once its record says it serves the identity the agent expects."""
    argv = [
        sys.executable,
        "-m",
        "tests.support.gateway_dependency_fixture",
        "--slot",
        str(slot.root),
        "--record",
        str(out / FIXTURE_RECORD),
    ]
    with (out / "fixture-gateway.log").open("wb") as log:
        process = popen([*argv, *_fixture_inputs(slot, scenario)], cwd=REPO, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    deadline = time.monotonic() + FIXTURE_READY_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"the fixture Gateway exited ({process.returncode}) before it was ready; see fixture-gateway.log")
        if any(row.get("event") == "ready" for row in _ndjson(out / FIXTURE_RECORD)):
            return process
        time.sleep(0.2)
    _stop_fixture(process)
    raise RuntimeError("the fixture Gateway did not report ready")


def _stop_fixture(process: subprocess.Popen[bytes]) -> str:
    kill_tree(process)
    try:
        process.wait(timeout=CLEANUP_SECONDS)
    except subprocess.TimeoutExpired:
        return "fixture Gateway not reaped"
    return "stopped"


def _session_reply(out: Path) -> str:
    """The sessionId of the reply to the run's one session/new (matched by its JSON-RPC id): an Optimus session id, or
    the "refused-" id a launch its own gate refused answers with."""
    wire = _ndjson(out / "wire.ndjson")
    asked = [row["message"]["id"] for row in wire if row["direction"] == "outbound" and row["message"].get("method") == "session/new"]
    replies = [
        row["message"].get("result")
        for row in wire
        if row["direction"] == "inbound" and "method" not in row["message"] and row["message"].get("id") in asked
    ]
    sessions = [reply.get("sessionId") for reply in replies if isinstance(reply, dict)]
    assert len(asked) == 1 and len(sessions) == 1 and isinstance(sessions[0], str), (
        f"expected one session/new and one sessionId in its reply, got {asked} / {sessions}"
    )
    return sessions[0]


def _gateway_requests(rows: list[dict[str, Any]]) -> list[str]:
    """Gateway request ids from the run's own debug trace, read only from the fields Optimus records them in."""
    found: set[str] = set()

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "gateway_request_id" and isinstance(item, str):
                    found.add(item)
                elif key == "gateway_request_ids" and isinstance(item, list):
                    found.update(entry for entry in item if isinstance(entry, str))
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(rows)
    return sorted(found)


# What the isolation test requires of every run, by run id <session>:<turn> (optimus.telemetry.redis_adapter).
REDIS_REQUIRED = {"metadata": "run:{sid}:*:metadata", "cost": "telemetry:run:{sid}:*:metrics:cost_usd"}


def _redis_custody(slot: Slot, out: Path, sid: str) -> dict[str, Any]:
    """Where this run left Redis state (#748 step 4), on the server the product check proved is optimus-redis, then delete
    it. Every key Optimus writes per run is named after the run id `<session>:<turn>`, so `*<session>:*` finds this run's
    keys and nothing of anyone else's; a settled usage claim is a field named by one of the run's Gateway request ids.
    The slot's database is read by family; every other database, 0 included, must hold none of it. (The pre-flight's
    TimeSeries probe key is created and deleted inside pre-flight, so no run leaves it behind to find.)"""
    assert SESSION_ID.fullmatch(sid), f"{sid!r} is not an Optimus session id"
    requests = _gateway_requests(_ndjson(out / "debug-acp.ndjson"))
    slot.verify_redis()
    others = [db for db in range(16) if db != slot.redis_db]
    elsewhere = {db: slot.redis_keys(f"*{sid}:*", database=db) for db in others}
    claims = {db: slot.claimed(requests, database=db) for db in others}
    custody = {
        "database": slot.redis_db,
        "session": sid,
        "gateway_requests": len(requests),
        "required": {name: slot.redis_keys(pattern.format(sid=sid)) for name, pattern in REDIS_REQUIRED.items()},
        "run_keys": slot.run_keys(sid),
        "any_keys": slot.redis_keys(f"*{sid}:*"),
        "slot_claims": slot.claimed(requests, database=slot.redis_db),
        "elsewhere": {db: n for db, n in elsewhere.items() if n},
        "claims_elsewhere": {db: n for db, n in claims.items() if n},
    }
    custody["deleted"] = slot.delete_run_state(sid, requests)
    return custody


def _run_scenario(slots: list[Slot], name: str) -> dict[str, Any]:
    scenario_path = FIXTURE / "refusal.json" if name == "refusal" else SCENARIO_DIR / f"{name}.json"
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    problems = scenario_problems(name, scenario)
    assert not problems, f"{scenario_path.name}: " + "; ".join(problems)
    refusal = scenario.get("setup_refusal") == "lock_contention"
    if refusal and os.environ.get("TEST_ACP_REFUSAL_LOCK") != "1":
        pytest.skip("set TEST_ACP_REFUSAL_LOCK=1 only in an authorized exclusive approvals-lock window")
    pool = serving(slots, scenario.get("needs", []))  # Plan 12.16 Task 5: a slot whose features equal the scenario's needs
    if not pool:
        pytest.skip(f"no slot of {SLOT_ENV} serves needs {scenario.get('needs', [])} (tests/support/acp_memory_slot.py)")
    node = _require_acpx()
    scripts_dir = Path(sys.executable).parent
    prune_test_tools = name == "memory_prune"
    if prune_test_tools and (scripts_dir.resolve() != (REPO / ".venv" / "Scripts").resolve() or not (scripts_dir / "pytest.exe").is_file()):
        pytest.fail("memory_prune needs the locked worktree's .venv/Scripts/python.exe and pytest.exe")
    manifest: dict[str, Any] = {"runner_exit": "not started", "cleanup": "not started", "before": _source_state(scenario_path)}
    runner_seconds = max(RUNNER_SECONDS, scenario.get("timeoutMs", 0) / 1000 + 120)  # A2 waits out a run deadline (Plan 12.17)
    with lease_any(pool) as slot:
        out = slot.root / "runs" / f"{name}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}"
        manifest["slot"] = str(slot.root)
        seed = slot.seed_files  # Plan 12.17 Task 7: a dependency slot's seed also holds its reader's files
        workspace = slot.workspace
        fresh_workspace: Path | None = None
        try:
            for port in (slot.gateway_port, slot.stub_port):
                if not _port_is_free(port):
                    raise RuntimeError(f"port {port} is already in use; a stale Gateway or another process holds it")
            if "memory_store" in slot.features:
                manifest["recovered_project_workspaces"] = archive_leftover_projects(slot)
            if "usage_ledger" in slot.features:
                ledger_up(slot, keyring_backend=keyring)  # the slot's own Postgres, its volume kept across runs
                manifest["ledger"] = "up"
            slot.reset_workspace()
            out.mkdir(parents=True)
            if scenario.get("fresh_project"):
                # session/new accepts a child of the approved root. An independent Git common directory gives
                # its lesson and episodes a separate project, so the existing memory_m6 project stays clean.
                workspace = fresh_workspace = create_project(slot, out)
                manifest["project_workspace"] = str(workspace)
                seed = {}
            launcher = slot.write_launcher(
                out / "run-agent.cmd",
                scripts_dir,
                out / "debug-acp.ndjson",
                stderr_capture=out / "agent-stderr.txt" if prune_test_tools else None,
                prune_test_tools=prune_test_tools,
            )
            stub = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    str(FIXTURE / "stub_provider.py"),
                    str(out),
                    str(scenario_path),
                    str(slot.stub_port),
                    str(int(max(900, runner_seconds + 60))),
                ]  # fmt: skip
            )
            try:
                _wait_for_stub(stub, out / "stub-requests.ndjson", slot.stub_port)
                fixture = _start_fixture(slot, scenario, out) if "dependency_fixture" in slot.features else None
                try:
                    _drive(node, workspace, scenario_path, launcher, out, manifest, runner_seconds, refusal=refusal)
                finally:
                    if fixture is not None:
                        manifest["fixture"] = _stop_fixture(fixture)
            finally:
                stub.terminate()
                stub.wait(timeout=10)
            released = time.monotonic() + CLEANUP_SECONDS
            while not (_port_is_free(slot.gateway_port) and _port_is_free(slot.stub_port)) and time.monotonic() < released:
                time.sleep(0.2)
            manifest["ports_released"] = _port_is_free(slot.gateway_port) and _port_is_free(slot.stub_port)
            session = None if refusal else _session_reply(out)
            if refusal:
                manifest["setup_refusal"] = True
            elif session.startswith("refused-"):
                manifest["refused"] = session  # nothing to read back: the refusal is reported below, in Optimus's words
            else:
                manifest["redis"] = _redis_custody(slot, out, session)
        except Exception as exc:
            manifest["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            if fresh_workspace is not None and manifest["cleanup"] in ("not started", "job empty"):
                try:
                    manifest["project_workspace_archive"] = archive_project(slot, out, manifest)
                except (OSError, SlotError, subprocess.CalledProcessError) as exc:
                    manifest["project_workspace_archive_error"] = str(exc)
                    manifest.setdefault("error", "the fresh project checkout could not be archived")
            if manifest.get("ledger") == "up":
                try:
                    ledger_down(slot)
                    manifest["ledger"] = "stopped"
                except SlotError as exc:  # a ledger left running fails the run (Codex CP3 resume #2, finding 1)
                    manifest["ledger"] = f"not stopped: {exc}"
                    manifest.setdefault("error", f"SlotError: the ledger was not stopped: {exc}")
            manifest["after"] = _source_state(scenario_path)
            manifest["artifacts"] = {
                n: (out / n).exists()
                for n in ("results.json", "wire.ndjson", "stub-requests.ndjson", "debug-acp.ndjson", "agent-stderr.txt")
            }
            out.mkdir(parents=True, exist_ok=True)
            (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    assert "error" not in manifest, f"{manifest['error']}; evidence {out}"
    assert manifest["cleanup"] == "job empty" and manifest["ports_released"], f"teardown incomplete ({manifest['cleanup']}); evidence {out}"
    assert manifest["after"] == manifest["before"], f"the code under test changed during the run; evidence {out}"
    results = (
        json.loads((out / "results.json").read_text(encoding="utf-8"))
        if manifest["artifacts"]["results.json"]
        else {"error": "no results.json"}
    )
    if refusal:
        assert results.get("lockError") is None, f"lock helper failed: {results}; evidence {out}"
        assert results.get("lockExit") == 0, f"lock helper did not exit cleanly: {results}; evidence {out}"
        assert manifest["runner_exit"] == 2 and results.get("error"), f"expected session/new error; evidence {out}"
        assert results.get("lockAcquired") is True and results.get("lockHeldAtReply") is True and results.get("lockError") is None, (
            f"lock was not held: {results}; evidence {out}"
        )
        assert_wire_refusal(_ndjson(out / "wire.ndjson"))
        return _evidence(scenario, out) | {"seed": seed}
    # A launch the agent refused (its own gate, e.g. REDIS_IDENTITY_UNCONFIRMED) answers session/new with a "refused-"
    # session, explains itself in its first prompt reply and answers mode or config changes with an error: say that
    # once, before any runner error a refused session causes, instead of every step failing on its own.
    if "refused" in manifest:
        first_text = next((step["text"] for step in results.get("steps", []) if step.get("text")), "")
        why = (
            " ".join(line for line in first_text.splitlines() if line.strip())[:600]
            or f"no reply text (the first step was not a prompt); runner: {results['error']}"
        )
        pytest.fail(f"the agent refused to start: {why}; evidence {out}")
    assert manifest["runner_exit"] == 0 and results["error"] is None, (
        f"runner failed ({manifest['runner_exit']}): {results['error']}; evidence {out}"
    )
    assert manifest.get("fixture", "stopped") == "stopped", f"{manifest['fixture']}; evidence {out}"
    return _evidence(scenario, out) | {"redis": manifest["redis"], "seed": seed}


def _evidence(scenario: dict[str, Any], out: Path) -> dict[str, Any]:
    """One run's recorded facts, as the checks read them."""
    results = json.loads((out / "results.json").read_text(encoding="utf-8"))
    stub_rows = _ndjson(out / "stub-requests.ndjson")
    return {
        "scenario": scenario,
        "results": results,
        "steps": {step["id"]: step for step in results["steps"]},
        "stub": [row for row in stub_rows if row.get("path")],  # admissions, in script order
        "fixture": _ndjson(out / FIXTURE_RECORD),  # the fixture Gateway's record; empty off the fixture
        "settled": {(row["kind"], row["case"], row["index"]): row for row in stub_rows if row.get("event") in ("sent", "client_gone")},
        "wire": [row["message"] | {"_direction": row["direction"], "_at": row["at"]} for row in _ndjson(out / "wire.ndjson")],
        "trace": _ndjson(out / "debug-acp.ndjson"),
        "out": out,
    }


@pytest.fixture(scope="module")
def runs(request: pytest.FixtureRequest):
    """Each scenario runs once per module; a scenario that fails to run fails every test that needs it."""
    slots = _require_slots(request.node)
    cache: dict[str, Any] = {}

    def run(name: str) -> dict[str, Any]:
        if name not in cache:
            try:
                cache[name] = _run_scenario(slots, name)
            except (Exception, pytest.fail.Exception) as exc:  # any failure, once: never a second run of the scenario
                cache[name] = exc
                raise
        if isinstance(cache[name], BaseException):
            pytest.fail(f"scenario {name} did not run: {cache[name]}")
        return cache[name]

    return run


def _key(row: dict[str, Any]) -> tuple[str, str, int]:
    return row["kind"], row["case"], row["index"]


def _call_names(rows: list[dict[str, Any]]) -> list[str]:
    return [f"{row.get('kind')} {row.get('case')}" for row in rows]


def _prompt_steps(scenario: dict[str, Any]) -> list[dict[str, Any]]:
    return [step for step in scenario["steps"] if "prompt" in step]


def _turn(run: dict[str, Any], step: dict[str, Any], observation: int = -1) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """This prompt step's session/prompt, its reply, and the wire messages between them."""
    prompts = [m for m in run["wire"] if m["_direction"] == "outbound" and m.get("method") == "session/prompt"]
    prior = 0
    for candidate in _prompt_steps(run["scenario"]):
        count = 1 + len(run["steps"][candidate["id"]].get("observations", []))
        if candidate["id"] == step["id"]:
            prompt = prompts[prior : prior + count][observation]
            break
        prior += count
    else:
        raise AssertionError(f"prompt for {step['id']} was not recorded")
    wire = run["wire"]
    start = next(i for i, m in enumerate(wire) if m is prompt)
    end = next(
        (i for i, m in enumerate(wire) if i > start and m["_direction"] == "inbound" and "method" not in m and m.get("id") == prompt["id"]),
        None,
    )
    assert end is not None, "the prompt reply must be on the wire"
    return prompt, wire[end], wire[start + 1 : end]


def _turn_calls(run: dict[str, Any], step: dict[str, Any], observation: int = -1) -> list[dict[str, Any]]:
    """The stub admissions made while this turn was open: after its prompt's whole send millisecond, before its reply's
    receive millisecond began. An admission inside either boundary millisecond cannot be placed in or out of the turn,
    so it fails as inconclusive rather than be counted in a turn (or in two)."""
    prompt, reply, _ = _turn(run, step, observation)
    (sent_from, sent_to), (reply_from, reply_to) = _wire_span(prompt), _wire_span(reply)
    foreground = [row for row in run["stub"] if row.get("kind") != "extract_agent"]
    boundary = [row for row in foreground if sent_from <= _when(row["at"]) < sent_to or reply_from <= _when(row["at"]) < reply_to]
    assert boundary == [], (
        f"inconclusive: an upstream call was admitted in the same millisecond as step {step['id']}'s prompt or reply ({boundary})"
    )
    return [row for row in foreground if sent_to <= _when(row["at"]) < reply_from]


def _turn_sequence(run: dict[str, Any], step: dict[str, Any]) -> list[str]:
    """This turn's upstream calls and the client's permission answers ("answer"), in the order they happened. An
    admission inside an answer's wire millisecond cannot be ordered against it, so it fails as inconclusive."""
    _, _, turn = _turn(run, step)
    asked = {m["id"] for m in turn if m["_direction"] == "inbound" and m.get("method") == "session/request_permission"}
    answers = [m for m in turn if m["_direction"] == "outbound" and "method" not in m and m.get("id") in asked]
    rows = _turn_calls(run, step)
    events = [(_when(row["at"]), f"{row['kind']} {row['case']}") for row in rows]
    for answer in answers:
        start, end = _wire_span(answer)
        same_ms = [row for row in rows if start <= _when(row["at"]) < end]
        assert same_ms == [], f"inconclusive: an upstream call was admitted in the same millisecond as a permission answer ({same_ms})"
        events.append((start, ANSWER))
    return [label for _, label in sorted(events, key=lambda event: event[0])]


def _trace_rows(run: dict[str, Any], step: dict[str, Any], expected: dict[str, Any]) -> list[dict[str, Any]]:
    """Debug-trace rows logged strictly inside this turn that hold `expected`'s message and data values. A matching row
    in the prompt's or the reply's millisecond cannot be placed in the turn, so it fails as inconclusive."""
    prompt, reply, _ = _turn(run, step)
    (prompt_from, opened), (closed, reply_to) = _wire_span(prompt), _wire_span(reply)

    def holds(row: dict[str, Any]) -> bool:
        data = row.get("data") or {}
        return row.get("message") == expected["message"] and all(data.get(key) == value for key, value in expected["data"].items())

    stamped = [(datetime.fromtimestamp(row["timestamp"] / 1000, UTC), row) for row in run["trace"] if holds(row)]
    inside = [row for at, row in stamped if opened <= at and at + WIRE_TICK <= closed]
    if not inside:
        boundary = [row for at, row in stamped if prompt_from <= at < reply_to]
        assert boundary == [], f"inconclusive: the trace row {expected} was logged in the prompt's or the reply's millisecond"
    return inside


def _outcome(step: dict[str, Any]) -> tuple[str | None, str | None]:
    result = step["result"]
    return result.get("stopReason"), (result.get("_meta") or {}).get("outcome")


def _usage_moment(run: dict[str, Any], step: dict[str, Any]) -> tuple[datetime, datetime]:
    """When this turn's usage_update reached the client, from the ACP wire (acpx stamps it on receipt), as an interval."""
    _, _, turn = _turn(run, step)
    updates = [
        m
        for m in turn
        if m["_direction"] == "inbound"
        and m.get("method") == "session/update"
        and (m.get("params") or {}).get("update", {}).get("sessionUpdate") == "usage_update"
    ]
    assert len(updates) == 1, f"expected one usage_update on the wire, got {len(updates)}"
    return _wire_span(updates[0])


def _session_cost(run: dict[str, Any], moment: tuple[datetime, datetime]) -> Decimal:
    """The session cost Optimus should report in a usage_update received within `moment`: every 200 reply whose write
    ended before the moment began (an error reply carries no usage; a reply never delivered, or abandoned, was not
    answered). A write that neither ended before the moment nor began after it leaves the total undecidable, so the
    check fails rather than guess either way."""
    sent = [row for row in run["settled"].values() if row["event"] == "sent" and row["status"] == 200]
    before = [row for row in sent if _when(row["at"]) < moment[0]]
    after = [row for row in sent if _when(row["writing_at"]) >= moment[1]]
    undecided = [row for row in sent if row not in before and row not in after]
    assert undecided == [], f"inconclusive: a reply's write overlaps the usage_update ({undecided})"
    return CALL_COST * len(before)


def _duration(run: dict[str, Any], step: dict[str, Any], got: dict[str, Any]) -> float:
    """A cancelled turn's duration runs from the cancel to the reply; any other turn's, from the prompt to the reply."""
    if "cancel" not in step:
        return float(got["seconds"])
    _, reply, turn = _turn(run, step)
    cancel = next(m for m in turn if m["_direction"] == "outbound" and m.get("method") == "session/cancel")
    return (_when(reply["_at"]) - _when(cancel["_at"])).total_seconds()


def _assert_cancel_on_wire(run: dict[str, Any], step: dict[str, Any]) -> None:
    """The cancel went out inside this turn, Optimus answered the prompt cancelled, and its own trace saw every cancel.
    Cancelled while a permission was pending: the pending question was answered cancelled, after the cancel. Cancelled in a
    model call: no question was asked, and the held reply was still undelivered when the cancel went out."""
    prompt, reply, turn = _turn(run, step)
    cancels = [i for i, m in enumerate(turn) if m["_direction"] == "outbound" and m.get("method") == "session/cancel"]
    asked = [i for i, m in enumerate(turn) if m["_direction"] == "inbound" and m.get("method") == "session/request_permission"]
    assert len(cancels) == 1, "exactly one session/cancel inside the turn"
    if step["cancel"] == "on_permission":
        assert len(asked) == 1
        answers = [
            i for i, m in enumerate(turn) if m["_direction"] == "outbound" and "method" not in m and m.get("id") == turn[asked[0]]["id"]
        ]
        assert answers and asked[0] < cancels[0] < answers[0], (
            "the cancel goes out while the question is pending, then the question is answered"
        )
        assert turn[answers[0]]["result"]["outcome"] == {"outcome": "cancelled"}
    elif step["cancel"] == "in_dependency_read":
        assert asked == [], "cancelled in a dependency read: no permission was asked"
        cancel_from, _ = _wire_span(turn[cancels[0]])
        opened, closed = _wire_span(prompt)[0], _wire_span(reply)[1]
        at = {id(row): datetime.fromtimestamp(row["at_ms"] / 1000, UTC) for row in run["fixture"]}
        held = [row for row in run["fixture"] if row.get("event") == "held" and opened <= at[id(row)] < closed]
        assert len(held) == 1 and at[id(held[0])] < cancel_from, "the fixture Gateway held the request before the cancel went out"
        if held[0].get("action") == "open":  # Plan 12.18 Task 11 (#859): the turn did not wait, and the late run was called off
            mine = {row["event"]: at[id(row)] for row in run["fixture"] if row.get("run_id") == held[0]["run_id"]}
            assert closed <= mine["released"], "the turn ended while its open was still in flight"
            assert "run_cancelled" in mine, "the run that opened after the cancel was not withdrawn at the Gateway"
    else:
        assert asked == [], "cancelled in the model call: no permission was asked"
        held = [row for row in _turn_calls(run, step) if row.get("held")]
        assert len(held) == 1, "exactly one held reply in the turn"
        settled = run["settled"].get(_key(held[0]))
        cancel_from, cancel_to = _wire_span(turn[cancels[0]])
        assert _when(held[0]["at"]) < cancel_from, "the reply was held before the cancel"
        # undelivered at the cancel only if its write began after the cancel's whole millisecond (overlap fails)
        assert settled is None or _when(settled["writing_at"]) >= cancel_to, "the held reply was still undelivered at the cancel"
    assert reply["result"]["stopReason"] == "cancelled"
    cancelled = [s for s in run["scenario"]["steps"] if "cancel" in s]
    received = [row["data"]["session_id"] for row in run["trace"] if row.get("message") == CANCEL_RECEIVED]
    assert received == [prompt["params"]["sessionId"]] * len(cancelled), "Optimus's own trace records each cancel once"


@pytest.mark.parametrize("name", SCENARIOS)
def test_the_run_is_identified_and_ran_this_code(runs, name: str) -> None:
    run = runs(name)
    pinned = json.loads((FIXTURE / "package.json").read_text(encoding="utf-8"))["dependencies"]["acpx"]
    assert run["results"]["acpxVersion"] == pinned
    provenance = [row for row in run["trace"] if row.get("message") == "debug trace session provenance"]
    assert len(provenance) == 1, "the agent records its provenance once"
    loaded = Path(provenance[0]["data"]["optimus_acp_file"]).resolve()
    assert loaded.is_relative_to((REPO / "src").resolve()), f"the agent loaded {loaded}, not this worktree's code"
    assert [step["id"] for step in run["results"]["steps"]] == [step["id"] for step in run["scenario"]["steps"]]


@pytest.mark.parametrize("name", SCENARIOS)
def test_zero_paid_every_model_call_was_scripted_in_order_inside_its_turn(runs, name: str) -> None:
    run = runs(name)
    rows = run["stub"]
    assert all(row["outcome"] == "served" for row in rows), [row for row in rows if row["outcome"] != "served"]
    prompt_steps = _prompt_steps(run["scenario"])
    expected = []
    for step in prompt_steps:
        expected.extend(model_calls_of(step))
        if "background" in step["expect"]:
            expected.append(step["expect"]["background"])
    assert _call_names(rows) == expected
    for kind, case in {(row["kind"], row["case"]) for row in rows}:
        assert [row["index"] for row in rows if (row["kind"], row["case"]) == (kind, case)] == list(
            range(len([r for r in rows if (r["kind"], r["case"]) == (kind, case)]))
        ), f"{kind} {case} replies out of script order"
    in_turns = [row for step in prompt_steps for row in _turn_calls(run, step)]
    assert in_turns == [row for row in rows if row["kind"] != "extract_agent"], "every foreground call happened inside its prompt"
    for index, step in enumerate(prompt_steps):
        if "background" not in step["expect"]:
            continue
        background = next(row for row in rows if row["kind"] == "extract_agent")
        settlement = run["settled"][_key(background)]
        _, reply, turn = _turn(run, step)
        last_answer = next(row for row in reversed(turn) if row["_direction"] == "outbound" and row.get("result", {}).get("outcome"))
        assert _when(background["at"]) >= _wire_span(last_answer)[1], "extraction followed approval"
        assert _when(settlement["writing_at"]) >= _wire_span(reply)[1], "the extraction reply followed the originating prompt reply"
        assert settlement["status"] == 200
        if index + 1 < len(prompt_steps):
            next_prompt, _, _ = _turn(run, prompt_steps[index + 1], 0)
            assert _when(settlement["at"]) < _wire_span(next_prompt)[0], "the extraction reply was delivered before the next prompt"
    in_flight = {
        _key(row)
        for step in run["scenario"]["steps"]
        if step.get("cancel") == "in_model_call"
        for row in _turn_calls(run, step)
        if row.get("held")
    }
    undelivered = [row for row in rows if _key(row) not in in_flight and run["settled"].get(_key(row), {}).get("event") != "sent"]
    assert undelivered == [], "every reply except one held across a cancel was delivered"


@pytest.mark.parametrize(
    ("name", "step_id", "held_kind"),
    [
        ("cancel_classification_first_turn", "cancel-classification-first-turn", "systemone"),
        ("cancel_after_dispatch_first_turn", "cancel-after-dispatch-first-turn", "chat"),
    ],
    ids=["before-planning-dispatch", "after-planning-dispatch"],
)
def test_first_turn_cancel_waits_for_the_scripted_zero_paid_reply(runs, name: str, step_id: str, held_kind: str) -> None:
    """Cancellation settles its already charged classification/dispatch call before reporting terminal usage."""
    run = runs(name)
    step = next(step for step in run["scenario"]["steps"] if step["id"] == step_id)
    calls = _turn_calls(run, step)
    expected_calls = model_calls_of(step)
    assert _call_names(calls) == expected_calls
    assert all(row["outcome"] == "served" for row in calls)
    held = [row for row in calls if row.get("held")]
    assert len(held) == 1 and held[0]["kind"] == held_kind
    for row in calls:
        settled = run["settled"].get(_key(row))
        assert settled is not None and settled.get("event") == "sent" and settled.get("status") == 200, (
            f"the scripted zero-paid {row['kind']} reply did not settle: {settled}"
        )
    if name == "cancel_classification_first_turn":
        assert expected_calls == ["systemone C1-a"], "classification cancellation must occur before any planning/answer dispatch"
        assert run["steps"][step_id]["text"].count("Session cost so far: $0.00001 USD (complete).") == 1
    else:
        assert expected_calls == ["systemone D1-a", "chat D1-a"], "the first planning/answer dispatch is the cancelled call"


def test_memory_prune_reuses_the_same_approved_check_with_a_real_failing_exit(runs) -> None:
    run = runs("memory_prune")
    passed = "approved-test-passes"
    failed = "cited-test-fails"
    commands = []
    for name, exit_code in ((passed, 0), (failed, 1)):
        step = next(step for step in _prompt_steps(run["scenario"]) if step["id"] == name)
        _, _, wire = _turn(run, step)
        updates = [row["params"]["update"] for row in wire if row.get("method") == "session/update"]
        [card] = [update for update in updates if update.get("title") == "test_runner"]
        assert card["status"] == "completed"
        [output] = card["content"]
        summary = output["content"]["text"]
        command, _, observed_exit = summary.rpartition(" exit=")
        assert observed_exit == str(exit_code)
        commands.append(command)
    assert commands[0] == commands[1]


@pytest.mark.parametrize("name", SCENARIOS)
def test_the_fixture_gateway_refused_only_what_the_scenario_expects_and_nothing_left_the_machine(runs, name: str) -> None:
    """Plan 12.17 Task 6 (K1, C2): vendor sends are observed by the fixture Gateway's socket guard, not assumed."""
    run = runs(name)
    fixture = run["scenario"].get("fixture")
    if fixture is None:
        assert run["fixture"] == [], "only a fixture scenario runs the fixture Gateway"
        return
    rows = run["fixture"]
    assert [row["event"] for row in rows[:3]] == ["start", "inputs", "ready"], "the record starts with its inputs and identity"
    assert [row for row in rows if row.get("event") in ("guard", "identity_mismatch")] == [], "nothing left the machine"
    unmatched = [row for row in rows if row.get("event") == "exchange" and not row["matched"]]
    assert len(unmatched) == fixture["unmatched"], f"unmatched dependency requests: {unmatched}"
    assert sorted(rows[1]["controls"]) == sorted(fixture["controls"]), "the controls the scenario names, and only those"


@pytest.mark.parametrize("name", SCENARIOS)
def test_every_turn_ran_on_one_acp_session(runs, name: str) -> None:
    run = runs(name)
    prompts = [m for m in run["wire"] if m["_direction"] == "outbound" and m.get("method") == "session/prompt"]
    observed = sum(1 + len(run["steps"][step["id"]].get("observations", [])) for step in _prompt_steps(run["scenario"]))
    assert len(prompts) == observed
    assert len({prompt["params"]["sessionId"] for prompt in prompts}) == 1


@pytest.mark.parametrize("name", SCENARIOS)
def test_optimus_kept_its_state_in_the_slot_redis_database(runs, name: str) -> None:
    """Optimus wrote the session's run metadata and cost series into the slot's database, and none of its keys or usage
    claims into any other, so no run adds to database 0; the run then deleted exactly what it found there."""
    run = runs(name)
    redis = run["redis"]
    if name == "cancel_classification_first_turn":
        # This deliberately ends before any Gateway planning/answer dispatch. The scripted classifier reply is still
        # settled and its receipt is checked on the stub/wire, but it has no Gateway request id for Redis telemetry.
        step = run["scenario"]["steps"][0]
        calls = _turn_calls(run, step)
        assert _call_names(calls) == ["systemone C1-a"]
        assert len(calls) == 1 and run["settled"].get(_key(calls[0]), {}).get("event") == "sent"
        assert run["steps"][step["id"]]["text"].count("Session cost so far: $0.00001 USD (complete).") == 1
        assert redis["gateway_requests"] == 0 and redis["run_keys"] == 0 and redis["required"] == {"metadata": 0, "cost": 0}, redis
    else:
        assert redis["gateway_requests"] > 0, redis
        assert redis["required"]["metadata"] > 0 and redis["required"]["cost"] > 0, redis
    assert redis["any_keys"] == redis["run_keys"], f"a key of the run outside the known families: {redis}"
    assert redis["elsewhere"] == {} and redis["claims_elsewhere"] == {}, redis
    assert redis["deleted"] == redis["run_keys"] + redis["slot_claims"], redis


def _step_checks(run: dict[str, Any], index: int, step: dict[str, Any], got: dict[str, Any]) -> dict[str, Callable[[], None]]:
    """The checks for one step, by name, in the order they run."""
    expect = step.get("expect", {})

    def files() -> None:
        assert got["files"] == expected_files(run["scenario"], run["seed"], index), f"workspace after {step['id']}"

    def calls() -> None:
        assert _turn_sequence(run, step) == calls_of(step), "the upstream calls and permission answers of this turn, in order"
        assert [row for row in _turn_calls(run, step) if row["outcome"] != "served"] == [], "a request that does not hold what it should"

    def chat_models() -> None:
        models = [row["model"] for row in _turn_calls(run, step) if row["kind"] == "chat"]
        labels = expect["chat_models"]
        assert len(models) == len(labels), f"{len(models)} chat calls, {len(labels)} labels"
        for i, label in enumerate(labels):
            if label in (*NAMED_MODELS, ADDED_ENTRIES):
                named = named_model(got["text"], label)
                assert named is not None, f"label {label!r}, but the agent's text has no line naming that model"
                assert models[i] == named, f"chat call {i + 1} went to {models[i]}, but the agent named {named} as the {label} model"
        for i, j in ((i, j) for i in range(len(labels)) for j in range(len(labels))):
            assert (models[i] == models[j]) == (labels[i] == labels[j]), (
                f"chat calls {i + 1} and {j + 1}: models {models[i]} and {models[j]}, labels {labels[i]} and {labels[j]}"
            )

    def trace() -> None:
        for expected in expect["trace"]:
            assert _trace_rows(run, step, expected), f"no debug-trace row in this turn holds {expected}"

    def no_trace() -> None:
        for message in expect["no_trace"]:
            assert not _trace_rows(run, step, {"message": message, "data": {}}), f"a debug-trace row in this turn is {message!r}"

    def wrote() -> None:
        assert got.get("wrote") == sorted(step["write_before_answer"]), "the files written before the answer"

    def permissions() -> None:
        answered = [p["answered"] for p in got["permissions"]]
        assert answered == (["cancel-turn"] if step.get("cancel") == "on_permission" else step.get("answers", [])), (
            "the turn's permission requests"
        )

    def options() -> None:
        assert [[f"{o['optionId']}:{o['kind']}" for o in p["options"]] for p in got["permissions"]] == expect["options"]

    def stop() -> None:
        assert got["cancelError"] is None, got["cancelError"]
        assert _outcome(got) == tuple(expect["stop"]), f"stop {_outcome(got)}"

    def text() -> None:
        for part in [expect["text"]] if isinstance(expect["text"], str) else expect["text"]:
            part = fill(part, got.get("captured") or {})  # {{name}}: a value an earlier step captured (Plan 12.16 Task 5)
            assert part in got["text"], f"{part!r} not in the agent's text"

    def observed_memory() -> None:
        matched = fill(step["until_text"], got.get("captured") or {})
        assert matched in got["text"], f"{matched!r} never appeared in /memory"
        for index, observation in enumerate(got["observations"]):
            _, _, wire = _turn(run, step, index)
            assert not _turn_calls(run, step, index)
            assert all(message.get("method") != "session/request_permission" for message in wire)
            assert observation["usage"] == [] and _outcome(observation) == ("end_turn", None)
            assert matched not in observation["text"], "the runner continued after seeing the expected text"

    def explained() -> None:
        missing = unexplained(run["scenario"]["steps"], run["steps"], index)
        assert not missing, f"no /why page just read matches {missing}"

    def cancel() -> None:
        assert got["result"]["status"] == "cancelled"
        _assert_cancel_on_wire(run, step)

    def late() -> None:  # Plan 12.17 A2: approved after the run deadline, inside both lifetimes, with no Gateway request between
        facts = got.get("late") or {"error": "the step recorded no late answer"}
        assert "error" not in facts, facts["error"]
        until = facts["evidence_valid_until"]
        evidence_ms = float("inf") if until is None else datetime.fromisoformat(until.replace("Z", "+00:00")).timestamp() * 1000
        assert facts["deadline_ms"] < facts["release_ms"] <= facts["answered_at_ms"] < min(facts["plan_expires_at_ms"], evidence_ms)
        between = [
            row
            for row in run["fixture"]
            if row.get("event") == "exchange" and facts["deadline_ms"] <= row["at_ms"] <= facts["answered_at_ms"]
        ]
        assert between == [], f"dependency requests reached the Gateway while the approval waited: {between}"

    def max_seconds() -> None:
        took = _duration(run, step, got)
        assert took <= expect["max_seconds"], f"the turn took {took:.2f} s, more than {expect['max_seconds']} s"

    def usage() -> None:
        if expect["usage"] == "none":
            assert got["usage"] == [], f"expected no usage_update, got {got['usage']}"
            return
        assert len(got["usage"]) == 1, f"expected one usage_update, got {got['usage']}"
        cost = got["usage"][0]["cost"]
        if expect["usage"] == "unknown":
            assert cost is None, "an incomplete session cost must not be reported"
            return
        if expect["usage"] == "settling" and cost is None:
            return  # The verified outcome worker need not finish before the turn's usage update.
        assert isinstance(cost, dict) and cost.get("currency") == "USD", f"usage_update cost is not USD: {cost}"
        amount = cost.get("amount")
        assert isinstance(amount, (int, float)) and not isinstance(amount, bool), f"usage_update amount is not a number: {amount!r}"
        assert Decimal(str(amount)) == _session_cost(run, _usage_moment(run, step)), f"session cost {amount}"

    if "prompt" not in step:
        return {"files": files}

    def capture() -> None:  # Codex CP3 review, new 6: a declared capture must match this turn's text
        missing = [name for name in step.get("capture", {}) if name not in (got.get("captured") or {})]
        assert not missing, f"capture {missing} did not match the agent's text"

    named = {
        "files": files,
        "calls": calls,
        "chat_models": chat_models,
        "permissions": permissions,
        "options": options,
        "stop": stop,
        "text": text,
        "explained": explained,
        "trace": trace,
        "no_trace": no_trace,
        "wrote": wrote,
        "cancel": cancel,
        "late": late,
        "max_seconds": max_seconds,
        "usage": usage,
        "capture": capture,
        "observed_memory": observed_memory,
    }
    present = {
        "options": "options" in expect,
        "text": "text" in expect,
        "explained": "explained" in expect,
        "cancel": "cancel" in step,
        "late": "answer_after_run_deadline" in step,
        "max_seconds": "max_seconds" in expect,
        "chat_models": "chat_models" in expect,
        "trace": "trace" in expect,
        "no_trace": "no_trace" in expect,
        "wrote": "write_before_answer" in step,
        "capture": "capture" in step,
        "observed_memory": "until_text" in step,
    }
    assert set(present) <= set(named), "a declared check that never runs"
    return {name: check for name, check in named.items() if present.get(name, True)}


def _gap_reproduces(run: dict[str, Any], step: dict[str, Any], got: dict[str, Any], check: str) -> bool:
    """Each gap's one exact failure: "usage", no usage_update at all; "max_seconds", a turn slower than the limit."""
    if check == "usage":
        return got["usage"] == []
    return _duration(run, step, got) > step["expect"]["max_seconds"]


@pytest.mark.parametrize(("name", "step_id"), STEPS, ids=[f"{name}/{step_id}" for name, step_id in STEPS])
def test_step(runs, name: str, step_id: str) -> None:
    run = runs(name)
    index = [step["id"] for step in run["scenario"]["steps"]].index(step_id)
    step = run["scenario"]["steps"][index]
    got = run["steps"].get(step_id)
    assert got is not None, f"step {step_id} never ran: {run['results']['error']}"
    gaps = step.get("expect", {}).get("gaps", {})
    known = []
    for check_name, check in _step_checks(run, index, step, got).items():
        if check_name in gaps and _gap_reproduces(run, step, got, check_name):
            known.append(f"{gaps[check_name]} ({check_name})")
            continue
        check()  # a gapped check whose known failure is absent must pass outright
        if check_name in gaps:
            pytest.fail(f"{gaps[check_name]} no longer reproduces ({check_name} passes): remove it from this step's gaps")
    if known:
        pytest.xfail("; ".join(known))


def test_reset_keeps_a_case_variant_runtime_root_even_when_git_is_case_sensitive(tmp_path: Path) -> None:
    """Round-3 review: Windows resolves .OPTIMUS to the runtime root, so the reset's clean must spare it whatever
    core.ignorecase says, while still removing everything else that is untracked."""
    workspace = tmp_path / "slot" / "workspace"
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("seed\n", encoding="utf-8")
    git(["init", "-q", "-b", "main"], workspace)
    git(["config", "core.ignorecase", "false"], workspace)
    git(["add", "-A"], workspace)
    git(["-c", "user.name=t", "-c", "user.email=t@invalid", "commit", "-q", "-m", "seed"], workspace)
    slot = Slot(root=tmp_path / "slot", gateway_port=18871, stub_port=18879, seed_commit=git(["rev-parse", "HEAD"], workspace), redis_db=10)
    (workspace / ".OPTIMUS").mkdir()
    (workspace / ".OPTIMUS" / "launch-audit.ndjson").write_text("{}\n", encoding="utf-8")
    (workspace / "stray.txt").write_text("x\n", encoding="utf-8")
    slot.reset_workspace()
    assert (workspace / ".OPTIMUS" / "launch-audit.ndjson").is_file()
    assert not (workspace / "stray.txt").exists()


@pytest.mark.skipif(os.environ.get("TEST_ACP_REFUSAL_LOCK") != "1", reason="exclusive approvals-lock window not selected")
def test_refused_client_mcp_setup_over_acpx(runs) -> None:
    """Opt-in: acquire the shared lock only in a separately authorized exclusive window."""
    run = runs("refusal")
    assert run["results"]["acpxVersion"] == json.loads((FIXTURE / "package.json").read_text(encoding="utf-8"))["dependencies"]["acpx"]
    provenance = [row for row in run["trace"] if row.get("message") == "debug trace session provenance"]
    assert len(provenance) == 1
    assert Path(provenance[0]["data"]["optimus_acp_file"]).resolve().is_relative_to((REPO / "src").resolve())
    assert run["stub"] == []
