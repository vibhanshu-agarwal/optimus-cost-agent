"""#707: after an approved plan stops, what the client is sent settles. Zed kept the plan strip pending after a stop and drew a
TEST that never started as a completed card. The ACP schema has no failed or not-run plan-entry status, so a stop after approval
clears the plan (an empty plan update: the client replaces the whole plan), and a stopped TEST's card ends ``failed``. A TEST
that ran, whatever its exit code, stays ``completed``; a guard-refused TEST still gets no card; a stop before any plan was sent
sends no plan update at all. The stop prose stays out of plan and tool-call updates and ``_meta`` holds only the stop code and
outcome (#565, #570).

Driven through the real AcpDuplexAdapter and the real AgentRunner; only the gateway, the shell or ``Popen`` are doubles."""

from __future__ import annotations

import asyncio
import json
import subprocess
from concurrent.futures import CancelledError
from pathlib import Path

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from optimus.acp.debug_trace import DiagnosticLevel, configure_debug_trace, reset_debug_trace_context
from optimus.acp.errors import INTERNAL_ERROR
from optimus.agent.models import AgentToolCall
from optimus.agent.tools import AgentToolbox
from optimus.redis.async_bridge import RedisLoopOwnerClosed
from optimus.runtime import process_tree
from tests.integration.acp.test_server_stream import InteractiveLineReader, MemoryLineWriter, configured_test_agent_server
from tests.unit.acp.test_workspace_name_markdown import _prompt
from tests.unit.agent import test_directive_path_characters as drive_module
from tests.unit.agent.test_directive_failures import _LaunchingRunner
from tests.unit.agent.test_directive_path_characters import _drive, _RealRunner, _SamePlan, _strings

_SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "acp" / "acp-v1-schema.json").read_text(encoding="utf-8"))
TOOL_CALL_STATUSES = {choice["const"] for choice in _SCHEMA["$defs"]["ToolCallStatus"]["oneOf"]}
LOOKALIKE = "p" + chr(0x0443) + "test"  # Cyrillic u for y: the guard refuses it
WRITE_THEN_TWO_TESTS = "WRITE a.py\nA = 1\nTEST pytest -q\nTEST pytest -q tests\n"


def _updates(outbound) -> list[dict]:
    return [n["params"]["update"] for n in outbound.notifications if n["method"] == "session/update"]


def _plans(updates) -> list[list[str]]:
    return [[entry["status"] for entry in u["entries"]] for u in updates if u["sessionUpdate"] == "plan"]


def _cards(updates) -> list[tuple[str, str]]:
    return [(u["title"], u["status"]) for u in updates if u["sessionUpdate"] in ("tool_call", "tool_call_update")]


def _final_text(updates) -> str:
    return [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"][-1]


def _assert_pins(result, updates, code) -> None:
    assert result == {"stopReason": "end_turn", "_meta": {"runStopReason": code, "outcome": "failed" if code else "completed"}}
    assert {status for _, status in _cards(updates)} <= TOOL_CALL_STATUSES
    stop_text = _final_text(updates).strip()
    shown = [text for u in updates if u["sessionUpdate"] in ("plan", "tool_call", "tool_call_update") for text in _strings(u)]
    assert not [text for text in shown if stop_text in text]  # decoded text: the final message never enters a plan or card


def _not_started(monkeypatch):
    def missing(args, *pargs, **kwargs):
        raise FileNotFoundError(2, "No such file or directory")  # pytest is not on PATH

    monkeypatch.setattr(drive_module, "_RealRunner", _LaunchingRunner)
    monkeypatch.setattr(subprocess, "Popen", missing)


def _stop_unconfirmed(monkeypatch):
    def broken_pipe(self, command):
        raise BrokenPipeError(32, "Broken pipe")  # the process started; its pipes failed

    monkeypatch.setattr(_RealRunner, "_shell", broken_pipe)


def _stopped_as(outcome):
    def stopped(self, command):
        raise process_tree.CommandStopped(outcome, "compiled; its copy of the workspace could not be removed")

    return lambda monkeypatch: monkeypatch.setattr(_RealRunner, "_shell", stopped)


def _containment_failed(monkeypatch):
    def refuse(args, **kwargs):
        raise process_tree.ContainmentError("injected: the job refused the process")

    monkeypatch.setattr(drive_module, "_RealRunner", _LaunchingRunner)
    monkeypatch.setattr(process_tree, "popen", refuse)


# (stop code, how the TEST fails) -> the plan's four lines are cleared; the WRITE ran, the stopped TEST's card failed.
TEST_STOPS = {
    "TEST_NOT_STARTED": _not_started,
    "TEST_STOP_UNCONFIRMED": _stop_unconfirmed,
    "TEST_CONTAINMENT_FAILED": _containment_failed,
    "TEST_FILES_LEFT": _stopped_as("files_left"),
    "TEST_OUTPUT_LIMIT": _stopped_as("output_limit"),
}


@pytest.mark.parametrize("code", TEST_STOPS)
async def test_a_stopped_test_ends_failed_and_the_plan_is_cleared(code, tmp_path, monkeypatch):
    TEST_STOPS[code](monkeypatch)

    result, outbound, _runner, _records = await _drive(tmp_path, _SamePlan(WRITE_THEN_TWO_TESTS))

    updates = _updates(outbound)
    _assert_pins(result, updates, code)
    assert _plans(updates) == [["pending"] * 4, []]
    assert _cards(updates) == [("write_file", "completed"), ("test_runner", "failed")]


async def test_a_test_that_ran_and_exited_non_zero_stays_completed(tmp_path):
    """#707 ruling (c): the tool ran and its summary carries the exit code; only a stopped TEST is failed."""
    result, outbound, runner, _records = await _drive(tmp_path, _SamePlan("WRITE a.py\nA = 1\nTEST pytest -q\n"))

    updates = _updates(outbound)
    _assert_pins(result, updates, None)
    assert runner.commands == [["pytest", "-q"]]
    assert [u for u in updates if u.get("title") == "test_runner"][0]["content"][0]["content"]["text"].endswith("exit=1")
    assert _cards(updates) == [("write_file", "completed"), ("test_runner", "completed")]
    assert _plans(updates) == [["pending"] * 3, ["completed"] * 3]  # the control: a completed plan still says so


async def test_a_write_that_was_not_executed_clears_the_plan(tmp_path, monkeypatch):
    (tmp_path / "legacy.txt").write_text("old\n")
    real = AgentToolbox.read_file

    def damaged_first(self, path, **kwargs):
        path.write_bytes(bytes([0x63, 0xE9, 0xFF, 0x00]))  # not UTF-8 by the time of the WRITE's read, which stops it
        return real(self, path, **kwargs)

    monkeypatch.setattr(AgentToolbox, "read_file", damaged_first)
    result, outbound, _runner, _records = await _drive(tmp_path, _SamePlan("WRITE legacy.txt\nnew\nTEST pytest -q\n"))

    updates = _updates(outbound)
    _assert_pins(result, updates, "WRITE_DIRECTIVE_NOT_EXECUTED")
    assert _plans(updates) == [["pending"] * 3, []]
    assert [status for _, status in _cards(updates)] == ["completed"] * len(_cards(updates))  # only the WRITE's own read ran


async def test_a_guard_refused_write_sends_no_plan_or_permission_request(tmp_path):
    result, outbound, _runner, _records = await _drive(tmp_path, _SamePlan("WRITE .optimus/state.txt\nnew\nTEST pytest -q\n"))

    updates = _updates(outbound)
    _assert_pins(result, updates, "PLANNING_WRITE_GUARD_BLOCKED")
    assert _plans(updates) == []
    assert not outbound.requests
    assert _cards(updates) == []


async def test_a_guard_refused_test_gets_no_card_and_the_plan_is_cleared(tmp_path):
    plan = f"WRITE a.py\nA = 1\nTEST pytest tests/{LOOKALIKE}.py\nTEST pytest -q\n"

    result, outbound, runner, _records = await _drive(tmp_path, _SamePlan(plan))

    updates = _updates(outbound)
    _assert_pins(result, updates, "TEST_GUARD_REFUSED")
    assert runner.commands == []
    assert _plans(updates) == [["pending"] * 4, []]
    assert _cards(updates) == [("write_file", "completed")]


@pytest.mark.parametrize(
    ("code", "files"),
    [
        ("AMBIGUOUS_WORKSPACE_REFERENCE", {"a.py": b"one\n", "sub/a.py": b"two\n"}),
        ("WORKSPACE_REFERENCE_NOT_READABLE", {"a.py": bytes([0xE9, 0xFF, 0x00])}),
    ],
)
async def test_a_stop_before_any_plan_sends_no_plan_update(code, files, tmp_path):
    for name, data in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(data)

    result, outbound, _records = await _prompt(tmp_path, "Update a.py", "agent")

    updates = _updates(outbound)
    _assert_pins(result, updates, code)
    assert _plans(updates) == [] and _cards(updates) == []


def test_a_tool_call_status_is_a_closed_set_inside_the_schema():
    """#707 ruling (a): the status is checked where the call is built; every value it may take is one the schema allows."""
    allowed = set(AgentToolCall.model_json_schema()["properties"]["status"]["enum"])
    assert allowed == {"completed", "failed"} and allowed <= TOOL_CALL_STATUSES
    assert AgentToolCall(tool_name="write_file", summary="wrote a.py").status == "completed"  # every other producer unchanged
    with pytest.raises(ValueError):
        AgentToolCall(tool_name="test_runner", summary="ran", status="did_not_run")


@pytest.mark.parametrize(
    "error",
    [RedisConnectionError, RedisTimeoutError, ConnectionError, TimeoutError, RedisLoopOwnerClosed, CancelledError],
    ids=["redis-connection", "redis-timeout", "connection", "timeout", "owner-closed", "owner-cancelled"],
)
async def test_an_unavailable_approved_plan_store_stops_and_clears_the_plan(error, tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise error("injected plan store connection detail")

    monkeypatch.setattr(drive_module.InMemoryAgentStateStore, "load_plan", unavailable)
    gateway = _SamePlan("WRITE small.py\nX = 1\nTEST pytest -q\n")
    result, outbound, runner, _records = await _drive(tmp_path, gateway)

    updates = _updates(outbound)
    _assert_pins(result, updates, "PLAN_STORE_UNAVAILABLE")
    assert _plans(updates) == [["pending"] * 3, []]
    assert _cards(updates) == []
    assert _final_text(updates).strip() == (
        "The plan store is unavailable. No file changes or tests from the approved plan were attempted. "
        "When the store is available, run planning again and approve the new plan."
    )
    assert not (tmp_path / "small.py").exists()
    assert runner.commands == []
    assert len(gateway.calls) == 1


async def test_an_unexpected_error_loading_an_approved_plan_is_an_rpc_error_with_a_trace(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        raise ValueError("injected invalid stored plan field")

    monkeypatch.setattr(drive_module.InMemoryAgentStateStore, "load_plan", unexpected)
    trace = tmp_path / "approved-error.ndjson"
    configure_debug_trace(enabled=True, log_path=trace, minimum_level=DiagnosticLevel.DEBUG)
    configured = configured_test_agent_server(tmp_path, output_text="WRITE small.py\nX = 1\n")
    reader, writer = InteractiveLineReader(), MemoryLineWriter()
    server_task = asyncio.create_task(configured.server.serve_ndjson(reader, writer))
    try:
        await reader.send({"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
        session_id = (await asyncio.wait_for(writer.wait_for_response(1), timeout=10))["result"]["sessionId"]
        await reader.send(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Change small.py"}]},
            }
        )
        permission = await asyncio.wait_for(writer.wait_for_request("session/request_permission"), timeout=10)
        await reader.send({"jsonrpc": "2.0", "id": permission["id"], "result": {"outcome": {"outcome": "selected", "optionId": "approve"}}})
        response = await asyncio.wait_for(writer.wait_for_response(2), timeout=10)
    finally:
        reader.close()
        try:
            await asyncio.wait_for(server_task, timeout=10)
        finally:
            reset_debug_trace_context()

    assert response["error"]["code"] == INTERNAL_ERROR
    assert not (tmp_path / "small.py").exists()
    records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    (failure,) = [row for row in records if row["location"] == "server.py:process_request:exception"]
    assert failure["data"]["exception_type"] == "ValueError"
    assert failure["data"]["exception_message"] == "injected invalid stored plan field"
