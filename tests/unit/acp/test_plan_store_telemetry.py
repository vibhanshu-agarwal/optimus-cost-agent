"""Normal session/prompt persists safe plan-store failure facts."""

import json
from concurrent.futures import CancelledError

import pytest
from redis import exceptions as redis_errors

from optimus.acp.debug_trace import configure_debug_trace, reset_debug_trace_context
from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore
from optimus.redis.async_bridge import RedisLoopOwner, RedisLoopOwnerClosed
from optimus.redis.runtime import RedisRuntime
from optimus.telemetry.jsonl import JsonlTelemetryWriter
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_approved_plan_store_failures import MARK, _prompt, _Redis
from tests.unit.acp.test_spec_protocol import _recording_outbound, _rpc
from tests.unit.agent import test_directive_path_characters as drive_module
from tests.unit.agent.test_directive_path_characters import _RealRunner, _SamePlan
from tests.unit.agent.test_state_store import _Pool


@pytest.mark.parametrize(
    ("fault", "operation", "error_type"),
    [
        ("read", "load", "NoPermissionError"),
        ("down", "load", "ConnectionError"),
        ("timeout", "load", "TimeoutError"),
        ("closing", "load", "RedisLoopOwnerClosed"),
        ("cancelled", "load", "CancelledError"),
        ("damage", "decode", "ValueError"),
        ("write", "save", "ConnectionError"),
        ("unusual", "save", "unrecognized"),
    ],
)
async def test_session_prompt_records_store_failure_without_debug(tmp_path, monkeypatch, fault, operation, error_type):
    load_errors = {
        "down": redis_errors.ConnectionError,
        "timeout": redis_errors.TimeoutError,
        "closing": RedisLoopOwnerClosed,
        "cancelled": CancelledError,
    }
    unusual = type("unsafe/class", (Exception,), {})(MARK)
    cancelled = fault == "cancelled"
    if fault in load_errors:
        error = load_errors[fault](MARK)
        fault = "read"
    elif fault == "unusual":
        fault = "write"
        error = unusual
    else:
        error = redis_errors.NoPermissionError(MARK) if fault == "read" else redis_errors.ConnectionError(MARK)
    client = _Redis(**{fault: {"created_at_ms": MARK} if fault == "damage" else error})
    if cancelled:
        client.read = None
    runtime = RedisRuntime(pool=_Pool().checked, client=client.checked, owner=RedisLoopOwner(name="issue895"))
    store = runtime.sync_state_store()
    if cancelled:

        def cancelled_load(**kwargs):
            raise CancelledError(MARK)

        monkeypatch.setattr(store, "load_plan", cancelled_load)
    monkeypatch.setattr(drive_module, "InMemoryAgentStateStore", lambda: store)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    writer = JsonlTelemetryWriter.for_workspace(workspace)
    runner = _RealRunner(_SamePlan("WRITE small.py\nX = 1\nTEST pytest -q\n"))
    runner._runner._event_sink = writer.append
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=workspace, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    try:
        configure_debug_trace(enabled=False)
        new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(workspace), "mcpServers": []}}
        session_id = (await _rpc(adapter, new))["result"]["sessionId"]
        await _prompt(adapter, outbound, session_id, 2)
    finally:
        reset_debug_trace_context()
        runtime.close(timeout=5.0)
    text = writer.path.read_text(encoding="utf-8")
    events = [json.loads(line) for line in text.splitlines()]
    rows = [e for e in events if e["kind"] == "agent_run"]
    assert len(rows) == 2
    expected_stop = "PLAN_STORE_UNAVAILABLE" if operation == "load" else "PLAN_NOT_FOUND_OR_EXPIRED"
    assert [(r["status"], r["stop_reason"], r["plan_store_operation"], r["plan_store_error_type"]) for r in rows] == [
        ("awaiting_approval", None, "save" if operation == "save" else None, error_type if operation == "save" else None),
        ("failed", expected_stop, operation if operation != "save" else None, error_type if operation != "save" else None),
    ]
    assert all(r["session_id"] == session_id for r in rows)
    assert rows[0]["run_id"] == rows[1]["run_id"]
    assert MARK not in text
    assert not (workspace / ".optimus" / "debug-acp.ndjson").exists()


def test_store_facts_are_bounded_at_event_and_not_in_agent_result():
    from datetime import UTC, datetime
    from decimal import Decimal

    from optimus.agent.models import AgentRunResult, AgentRunStatus
    from optimus.runtime.modes import ExecutionMode
    from optimus.telemetry.events import TelemetryEvent

    event = TelemetryEvent.agent_run(
        run_id="run",
        session_id="session",
        request_id="request",
        occurred_at=datetime.now(UTC),
        status="failed",
        final_state="FAILED",
        tool_names=(),
        total_cost_usd=Decimal(0),
        mutation_count=0,
        stop_reason=None,
        plan_store_operation="secret/operation",
        plan_store_error_type="secret/class",
    )
    assert event.payload["plan_store_operation"] == "unrecognized"
    assert event.payload["plan_store_error_type"] == "unrecognized"
    result = AgentRunResult(
        run_id="run",
        session_id="session",
        execution_mode=ExecutionMode.AGENT,
        status=AgentRunStatus.FAILED,
        final_state="FAILED",
        output_text="failed",
        plan_store_operation="load",
        plan_store_error_type="TimeoutError",
    )
    assert "plan_store_operation" not in result.model_dump()
    assert "plan_store_error_type" not in result.model_dump()
