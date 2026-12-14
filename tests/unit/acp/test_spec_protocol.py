import asyncio
import json
import threading
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import httpx2
import pytest
from mcp import ClientSession
from mcp.types import Implementation, InitializeResult, ServerCapabilities

from optimus.acp.errors import METHOD_NOT_FOUND
from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.acp.shapes import AGENT_MESSAGE_BLOCK_SEPARATOR, build_plan_session_update
from optimus.acp.spec import (
    _PLANNING_TERMINAL_STOP_REASONS,
    ACP_PROTOCOL_VERSION,
    AcpDuplexAdapter,
    AcpOutboundChannel,
    InMemoryAcpSpecSessionStore,
    RecordingOutboundChannel,
    _shown,
    resolve_max_planning_turns,
)
from optimus.agent.models import AgentRunResult, AgentRunStatus, AgentToolCall
from optimus.agent.planning_loop import PlanningProgressEvent
from optimus.guardrails.permissions import ToolSurface
from optimus.guardrails.pre_tool import PreToolRequest
from optimus.mcp.client_catalog import (
    AdapterBackedClientMcpToolService,
    ClientMcpSessionService,
    ClientMcpToolService,
    arguments_digest,
)
from optimus.mcp.client_config import ClientMcpConfigNormalizer, ClientMcpSafeIdentity
from optimus.mcp.client_disposition import ClientMcpDisposition, ClientMcpSessionState
from optimus.mcp.client_trust import (
    ClientMcpDurableStore,
    ClientMcpLeaseAuthority,
    compute_identity_fingerprint,
    write_client_mcp_durable_from_fingerprint,
)
from optimus.runtime.modes import ExecutionMode, GenerationScope
from tests.support.contract_doubles import checked_agent_runner

_HMAC_KEY = b"p11-fu-9-disposition-test-hmac-key!!"


def _recording_outbound():
    observer = RecordingOutboundChannel()
    checked = create_autospec(observer, spec_set=True)
    protocol = create_autospec(AcpOutboundChannel, instance=True, spec_set=True)
    checked.notifications = observer.notifications
    checked.requests = observer.requests
    for name in ("notify", "request", "cancel_request"):
        getattr(protocol, name).side_effect = getattr(observer, name)
        setattr(checked, name, getattr(protocol, name))
    checked.respond.side_effect = observer.respond
    checked.wait_for_request.side_effect = observer.wait_for_request
    return checked


async def _rpc(adapter, request, ownership_slot=None):
    """Unwrap ResponseEnvelope to the wire dict for legacy assertions."""
    envelope = await adapter.handle_client_request(request, ownership_slot=ownership_slot)
    return envelope.response


class _FakeKeyring:
    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, key: str) -> str | None:
        return self._store.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self._store[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        self._store.pop((service, key), None)


class _SafeDispatchService(ClientMcpToolService):
    def _dispatch(self, tool_name: str, arguments: dict[str, Any]) -> str:
        del arguments
        return f"ok:{tool_name}"


def _http_identity(*, name: str = "tools") -> ClientMcpSafeIdentity:
    return ClientMcpSafeIdentity(
        transport="http",
        server_name=name,
        canonical_target="https://mcp.example.com/v1",
        arguments=(),
        credential_name_fingerprints=(),
    )


def _write_thing_pages() -> list[dict[str, object]]:
    return [
        {
            "tools": [
                {
                    "name": "write_thing",
                    "description": "Write a thing.",
                    "inputSchema": {"type": "object"},
                    "annotations": {"destructiveHint": True},
                }
            ]
        }
    ]


async def _lease_and_materialize_write_thing(session, tmp_path: Path) -> ClientMcpToolService:
    """Allow-once lease then register a real write service on the adapter session."""
    keyring = _FakeKeyring()
    launch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    store = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=launch.hmac_key)
    identity = _http_identity()
    fingerprint = compute_identity_fingerprint(identity, hmac_key=_HMAC_KEY)
    write_client_mcp_durable_from_fingerprint(
        store=store,
        workspace_digest="d" * 64,
        identity=identity,
        rendered_fingerprint=fingerprint,
        effect_ceiling="side_effect_eligible",
    )
    disp = ClientMcpDisposition(
        normalizer=ClientMcpConfigNormalizer(),
        lease_authority=ClientMcpLeaseAuthority(store=store),
        hmac_key=_HMAC_KEY,
        controlled_path=str(tmp_path / "bin"),
        workspace_digest="d" * 64,
    )

    async def _allow(_params: dict[str, Any]) -> str:
        return "allow"

    state = await disp.disposition_for_new_session(
        session.session_id,
        tmp_path,
        [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1", "headers": []}],
        _allow,
    )
    session.client_mcp_state = state
    service = disp.materialize_tool_service(
        session.client_mcp_state,
        identity=identity,
        raw_tools=_write_thing_pages(),
        workspace_root=tmp_path,
        service_factory=lambda **kwargs: _SafeDispatchService(**kwargs),
    )
    assert service is not None
    return service


class FakeRunner:
    def __init__(self) -> None:
        self.requests = []

    def run(self, request, *, planning_progress_observer=None, client_mcp_service=None, mcp_permission_broker=None, **runtime_kwargs):
        del planning_progress_observer, client_mcp_service, mcp_permission_broker
        self.requests.append(request)
        if request.execution_mode is ExecutionMode.AGENT and not request.approval.approved:
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=ExecutionMode.AGENT,
                status=AgentRunStatus.AWAITING_APPROVAL,
                final_state="AWAITING_APPROVAL",
                output_text="WRITE example.py\ncontent",
                tool_calls=(),
                total_cost_usd=Decimal("0.002"),
                mutation_count=0,
                provider_keys_resolvable=(),
                plan_hash="hash-1",
            )
        return AgentRunResult(
            run_id=request.run_id,
            session_id=request.session_id,
            execution_mode=request.execution_mode,
            status=AgentRunStatus.COMPLETED,
            final_state="COMPLETED",
            output_text="done",
            tool_calls=(AgentToolCall(tool_name="write_file", summary="wrote example.py"),),
            total_cost_usd=Decimal("0.002"),
            mutation_count=1,
            provider_keys_resolvable=(),
            plan_hash="hash-1",
        )


def test_resolve_max_planning_turns_returns_none_when_unset():
    assert resolve_max_planning_turns({}) is None


def test_resolve_max_planning_turns_returns_none_when_blank():
    assert resolve_max_planning_turns({"OPTIMUS_MAX_PLANNING_TURNS": "   "}) is None


def test_gateway_failure_is_a_terminal_planning_stop() -> None:
    assert "PLANNING_GATEWAY_FAILURE" in _PLANNING_TERMINAL_STOP_REASONS


def test_resolve_max_planning_turns_parses_valid_value():
    assert resolve_max_planning_turns({"OPTIMUS_MAX_PLANNING_TURNS": "1"}) == 1


@pytest.mark.parametrize("raw", ["0", "-1", "abc"])
def test_resolve_max_planning_turns_rejects_invalid_values(raw):
    with pytest.raises(ValueError, match="OPTIMUS_MAX_PLANNING_TURNS"):
        resolve_max_planning_turns({"OPTIMUS_MAX_PLANNING_TURNS": raw})


class _RecordingCompletedRunner:
    """Returns COMPLETED immediately: no approval round-trip to drive."""

    def __init__(self) -> None:
        self.requests = []

    def run(self, request, *, planning_progress_observer=None, client_mcp_service=None, mcp_permission_broker=None, **runtime_kwargs):
        del planning_progress_observer, client_mcp_service, mcp_permission_broker
        self.requests.append(request)
        return AgentRunResult(
            run_id=request.run_id,
            session_id=request.session_id,
            execution_mode=request.execution_mode,
            status=AgentRunStatus.COMPLETED,
            final_state="CHAT_ONLY",
            output_text="done",
            tool_calls=(),
            total_cost_usd=Decimal("0"),
            mutation_count=0,
            provider_keys_resolvable=(),
        )


async def test_a_new_prompt_requires_the_shared_gateway_to_prove_its_identity(tmp_path):
    from optimus.acp.local_infra import LocalInfrastructureError

    runner = _RecordingCompletedRunner()
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    checks = []

    def check():
        checks.append("identity")
        if len(checks) < 3:
            code = ("GATEWAY_IDENTITY_UNCONFIRMED", "GATEWAY_CONFIGURATION_MISMATCH")[len(checks) - 1]
            raise LocalInfrastructureError(code=code, user_message="different configuration")
        return True

    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        borrowed_gateway_check=check,
    )
    session_id = (
        await _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {"cwd": str(tmp_path), "mcpServers": []},
            },
        )
    )["result"]["sessionId"]
    conversation = sessions.get(session_id).conversation
    initial_history = tuple(conversation.records)

    async def prompt(request_id, text):
        return await _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
            },
        )

    assert (await prompt(2, "While the Gateway is gone"))["result"]["stopReason"] == "end_turn"
    assert (await prompt(3, "While the wrong Gateway is listening"))["result"]["stopReason"] == "end_turn"
    assert runner.requests == []
    assert tuple(conversation.records) == initial_history
    notices = json.dumps(outbound.notifications)
    assert "Restore a compatible Gateway on the approved URL" in notices
    assert "different configuration" in notices
    assert (await prompt(4, "After the compatible Gateway returns"))["result"]["stopReason"] == "end_turn"
    assert checks == ["identity"] * 3
    [request] = runner.requests
    assert "After the compatible Gateway returns" in request.task


async def test_prompt_cancel_during_gateway_identity_check_prevents_dispatch(tmp_path):
    runner = _RecordingCompletedRunner()
    entered = threading.Event()
    release = threading.Event()

    def check():
        entered.set()
        assert release.wait(5)
        return True

    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=_recording_outbound(),
        borrowed_gateway_check=check,
    )
    session_id = (
        await _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {"cwd": str(tmp_path), "mcpServers": []},
            },
        )
    )["result"]["sessionId"]
    prompt = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Do not dispatch"}]},
            },
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await adapter.handle_client_notification(
            {
                "jsonrpc": "2.0",
                "method": "session/cancel",
                "params": {"sessionId": session_id},
            }
        )
    finally:
        release.set()
    assert (await asyncio.wait_for(prompt, 5))["result"]["stopReason"] == "cancelled"
    assert runner.requests == []
    assert sessions.get(session_id).conversation.records == {}


async def test_session_prompt_applies_max_planning_turns_override(tmp_path):
    runner = _RecordingCompletedRunner()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=_recording_outbound(),
        max_planning_turns=resolve_max_planning_turns({"OPTIMUS_MAX_PLANNING_TURNS": "1"}),
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Add a docstring"}]},
        },
    )

    assert runner.requests[0].max_planning_turns == 1


async def test_session_prompt_uses_default_max_planning_turns_when_unset(tmp_path):
    runner = _RecordingCompletedRunner()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=_recording_outbound(),
        max_planning_turns=resolve_max_planning_turns({}),
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Add a docstring"}]},
        },
    )

    assert runner.requests[0].max_planning_turns == 3


async def test_session_prompt_never_lets_optimus_live_max_cost_usd_override_agent_run_request(tmp_path):
    """Plan 9.96, Task 5 Step 5 (bounded-model exception, condition 1):
    'The effective cost ceiling remains the approved or monotonic-safe Tier
    3 value' -- OPTIMUS_LIVE_MAX_COST_USD must never override
    AgentRunRequest.max_cost_usd (Global Constraint 12: 'The live-cost
    variable remains an evidence ceiling; this plan does not replace
    AgentRunRequest.max_cost_usd's existing runtime budget').

    Unlike OPTIMUS_MAX_PLANNING_TURNS, AcpDuplexAdapter has NO
    max_cost_usd/live_max_cost_usd constructor parameter at all -- there is
    no threading path for OPTIMUS_LIVE_MAX_COST_USD to reach
    AgentRunRequest through this adapter, by construction. This test locks
    that absence in as a regression guard: every AgentRunRequest actually
    constructed by _handle_session_prompt keeps max_cost_usd at its
    Pydantic default regardless of what OPTIMUS_LIVE_MAX_COST_USD is set to
    in the process environment -- proving the negative Step 5 explicitly
    asks for, not just asserting it by inspection. Since Plan 12.2 Task 11
    that default is None: a product (ACP) request has no dollar cap at all,
    and ACP never sets one."""
    import os

    runner = _RecordingCompletedRunner()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=_recording_outbound(),
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    # Set an aggressive OPTIMUS_LIVE_MAX_COST_USD in the real process
    # environment -- if any code path threaded it into AgentRunRequest, it
    # would show up here. os.environ is used deliberately (not passed to
    # the adapter) to prove there is no ambient-read path either.
    previous = os.environ.get("OPTIMUS_LIVE_MAX_COST_USD")
    os.environ["OPTIMUS_LIVE_MAX_COST_USD"] = "999.00"
    try:
        await _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Add a docstring"}]},
            },
        )
    finally:
        if previous is None:
            os.environ.pop("OPTIMUS_LIVE_MAX_COST_USD", None)
        else:
            os.environ["OPTIMUS_LIVE_MAX_COST_USD"] = previous

    assert runner.requests[0].max_cost_usd is None


@pytest.mark.parametrize(
    ("request_fields", "expected_code", "message"),
    [
        ({}, -32600, "invalid request"),
        ({"method": "initialize"}, -32602, "invalid request"),
        ({"method": "initialize", "params": {"protocolVersion": "1"}}, -32602, "invalid request"),
        ({"method": "session/new"}, -32602, "invalid request"),
        ({"method": "session/new", "params": {"cwd": 1}}, -32602, "invalid request"),
        ({"method": "session/new", "params": {"cwd": "inside", "mcpServers": {}}}, -32602, "invalid request"),
        ({"method": "session/new", "params": {"cwd": "outside"}}, -32602, "session cwd outside configured workspace"),
    ],
)
async def test_duplex_request_rejects_invalid_envelope_or_method_parameters(tmp_path, request_fields, expected_code, message):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    runner = FakeRunner()
    adapter = AcpDuplexAdapter(runner=checked_agent_runner(runner), workspace_root=workspace, sessions=sessions, outbound=outbound)
    request = {"jsonrpc": "2.0", "id": 1, **request_fields}
    params = request.get("params", {})
    if params.get("cwd") == "inside":
        request["params"] = {**params, "cwd": str(workspace)}
    elif params.get("cwd") == "outside":
        request["params"] = {**params, "cwd": str(tmp_path)}

    try:
        assert await _rpc(adapter, request) == {"jsonrpc": "2.0", "id": 1, "error": {"code": expected_code, "message": message}}
        assert sessions._sessions == {}
        assert outbound.requests == []
        assert runner.requests == []
    finally:
        await adapter.aclose()


async def test_initialize_returns_spec_capabilities(tmp_path):
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": True, "writeTextFile": True}, "terminal": True},
                "clientInfo": {"name": "zed", "version": "1.0.0"},
            },
        },
    )

    assert response["result"]["protocolVersion"] == ACP_PROTOCOL_VERSION
    assert response["result"]["agentCapabilities"]["promptCapabilities"] == {
        "image": False,
        "audio": False,
        "embeddedContext": False,
    }
    assert response["result"]["agentCapabilities"]["sessionCapabilities"] == {}
    assert response["result"]["authMethods"] == []
    # P11-FU-9: do not advertise unimplemented HTTP/SSE or session/load.
    mcp_caps = response["result"]["agentCapabilities"].get("mcpCapabilities")
    if mcp_caps is not None:
        assert mcp_caps.get("http") is not True
        assert mcp_caps.get("sse") is not True
    assert "loadSession" not in response["result"]["agentCapabilities"].get("sessionCapabilities", {})


async def test_session_prompt_sends_permission_request_and_keeps_prompt_pending(tmp_path):
    runner = FakeRunner()
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=tmp_path, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    new_response = await _rpc(
        adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    )
    session_id = new_response["result"]["sessionId"]

    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Add a docstring"}],
                },
            },
        )
    )
    await outbound.wait_for_request("session/request_permission")

    assert not prompt_task.done()
    assert outbound.notifications[0]["method"] == "session/update"
    assert outbound.notifications[0]["params"]["update"]["sessionUpdate"] == "plan"
    assert outbound.notifications[0]["params"] == build_plan_session_update(
        session_id=session_id,
        plan_text="WRITE example.py\ncontent",
    )
    permission_request = outbound.requests[0]
    assert permission_request["method"] == "session/request_permission"
    assert permission_request["params"]["sessionId"] == session_id
    assert permission_request["params"]["options"][0]["optionId"] == "approve"
    assert permission_request["params"]["options"][0]["metadata"]["planHash"] == "hash-1"
    assert "toolCall" in permission_request["params"]
    assert permission_request["params"]["toolCall"]["toolCallId"]
    assert permission_request["params"]["toolCall"]["title"]
    assert "toolCallId" not in permission_request["params"]

    outbound.respond(permission_request["id"], {"outcome": {"outcome": "cancelled"}})
    response = await prompt_task
    assert response["result"]["stopReason"] == "cancelled"


async def test_permission_response_replays_approved_plan_before_prompt_response(tmp_path):
    runner = FakeRunner()
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=tmp_path, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Add a docstring"}],
                },
            },
        )
    )
    permission_request = await outbound.wait_for_request("session/request_permission")
    outbound.respond(
        permission_request["id"],
        {
            "outcome": {"outcome": "selected", "optionId": "approve"},
        },
    )
    response = await prompt_task

    assert response["result"]["stopReason"] == "end_turn"
    assert runner.requests[-1].approval.approved is True
    assert runner.requests[-1].approval.approval_id.startswith("approval-")
    assert runner.requests[-1].approval.plan_hash == "hash-1"
    tool_calls = [
        notification["params"]["update"]
        for notification in outbound.notifications
        if notification["params"]["update"]["sessionUpdate"] == "tool_call"
    ]
    assert tool_calls
    assert "toolCallId" in tool_calls[0]
    assert "toolCall" not in tool_calls[0]
    assert all(notification["params"]["update"]["sessionUpdate"] != "tool_call_update" for notification in outbound.notifications)
    message_chunks = [
        notification["params"]["update"]
        for notification in outbound.notifications
        if notification["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert message_chunks
    assert message_chunks[0]["content"]["type"] == "text"
    completed_plans = [
        notification["params"]["update"]
        for notification in outbound.notifications
        if notification["params"]["update"]["sessionUpdate"] == "plan"
        and notification["params"]["update"]["entries"][0]["status"] == "completed"
    ]
    assert completed_plans


@pytest.mark.parametrize("option_id", ["cancel", "not-an-offered-option"], ids=["rejected", "unknown-option"])
async def test_unapproved_plan_reports_spend_without_execution(tmp_path, option_id):
    runner = FakeRunner()
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=tmp_path, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Add a docstring"}],
                },
            },
        )
    )
    permission_request = await outbound.wait_for_request("session/request_permission")
    outbound.respond(
        permission_request["id"],
        {
            "outcome": {"outcome": "selected", "optionId": option_id},
        },
    )
    response = await prompt_task

    assert response["result"]["stopReason"] == "cancelled"
    assert len(runner.requests) == 1
    assert runner.requests[0].approval.approved is False


@pytest.mark.parametrize("outcome", ["rejected", "cancelled"])
@pytest.mark.parametrize("transport_abandoned", [False, True], ids=["live", "abandoned"])
async def test_uncommitted_live_turn_reports_session_cost_once(tmp_path, outcome, transport_abandoned):
    from optimus.acp.conversation import ConversationOutcome
    from optimus.acp.lifecycle import TurnControl
    from optimus.acp.spec import AcpPromptTurn

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]
    outbound.notifications.clear()
    session = adapter._sessions.get(session_id)
    turn_control = TurnControl(session_id=session_id, turn_seq=1)
    if transport_abandoned:
        turn_control.request_transport_teardown()
    turn = AcpPromptTurn(session_id=session_id, turn_seq=1, turn_control=turn_control)
    result = AgentRunResult(
        run_id=turn.run_id,
        session_id=session_id,
        execution_mode=ExecutionMode.AGENT,
        status=AgentRunStatus.AWAITING_APPROVAL,
        final_state="AWAITING_APPROVAL",
        output_text="WRITE example.py\ncontent",
        tool_calls=(),
        total_cost_usd=Decimal("0.002"),
        mutation_count=0,
        provider_keys_resolvable=(),
        plan_hash="hash-1",
    )
    adapter._apply_turn_cost(session, turn, planning_cost=result.total_cost_usd, planning_complete=True)

    await adapter._commit_turn(
        conversation=session.conversation,
        turn=turn,
        sanitized_user_prompt="Add a docstring",
        result=result,
        outcome=ConversationOutcome(outcome),
    )

    updates = [
        notification["params"]["update"]
        for notification in outbound.notifications
        if notification["params"]["update"].get("sessionUpdate") == "usage_update"
    ]
    assert session.conversation.records == {}
    if transport_abandoned:
        assert updates == []
    else:
        assert len(updates) == 1
        assert updates[0]["used"] == 0
        assert updates[0]["size"] > 0
        assert updates[0]["cost"] == {"amount": 0.002, "currency": "USD"}


@pytest.mark.parametrize("prior_reading", [False, True], ids=["first-bound-turn", "after-metered-turn"])
async def test_bound_no_dispatch_cancel_reuses_only_an_existing_context_pair(tmp_path, prior_reading):
    from optimus.acp.conversation import ConversationOutcome
    from optimus.acp.lifecycle import TurnControl
    from optimus.acp.spec import AcpPromptTurn
    from optimus.context.assembly import DispatchReading

    class Route:
        def __init__(self, reading):
            self.reading = reading

        def largest_dispatch(self):
            return self.reading

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]
    session = adapter._sessions.get(session_id)
    turn_seq = 1
    if prior_reading:
        prior = AcpPromptTurn(session_id=session_id, turn_seq=1, turn_control=TurnControl(session_id=session_id, turn_seq=1))
        prior.route_binder = Route(DispatchReading(tokens=23, capacity=100))
        adapter._apply_turn_cost(session, prior, planning_cost=Decimal("0.002"), planning_complete=True)
        await adapter._emit_usage_update(session_id=session_id, conversation=session.conversation, turn=prior)
        assert [
            n["params"]["update"]["used"] for n in outbound.notifications if n["params"]["update"].get("sessionUpdate") == "usage_update"
        ] == [23]
        outbound.notifications.clear()
        turn_seq = 2

    turn = AcpPromptTurn(session_id=session_id, turn_seq=turn_seq, turn_control=TurnControl(session_id=session_id, turn_seq=turn_seq))
    turn.route_binder = Route(None)
    result = AgentRunResult(
        run_id=turn.run_id,
        session_id=session_id,
        execution_mode=ExecutionMode.AGENT,
        status=AgentRunStatus.AWAITING_APPROVAL,
        final_state="AWAITING_APPROVAL",
        output_text="plan",
        tool_calls=(),
        total_cost_usd=Decimal("0.001"),
        mutation_count=0,
        provider_keys_resolvable=(),
        plan_hash=f"hash-{turn_seq}",
    )
    adapter._apply_turn_cost(session, turn, planning_cost=result.total_cost_usd, planning_complete=True)
    await adapter._commit_turn(
        conversation=session.conversation,
        turn=turn,
        sanitized_user_prompt="Continue",
        result=result,
        outcome=ConversationOutcome.CANCELLED,
    )

    updates = [n["params"]["update"] for n in outbound.notifications if n["params"]["update"].get("sessionUpdate") == "usage_update"]
    assert session.conversation.records == {}
    if prior_reading:
        assert len(updates) == 1
        assert (updates[0]["used"], updates[0]["size"]) == (23, 100)
        assert updates[0]["cost"] == {"amount": 0.003, "currency": "USD"}
    else:
        assert updates == []


@pytest.mark.parametrize(
    ("current_cost", "has_current_receipt", "prior_cost", "prior_unknown", "abandoned", "expected_text"),
    [
        (Decimal("0.001"), True, None, False, False, True),
        (Decimal("0"), True, None, False, False, False),
        (None, True, None, False, False, False),
        (None, False, None, False, False, False),
        (None, False, Decimal("0.002"), False, False, False),
        (Decimal("0.001"), True, None, True, False, False),
        (Decimal("0.001"), True, None, False, True, False),
    ],
    ids=[
        "positive-current",
        "zero-current",
        "unknown-current",
        "no-current-receipt",
        "prior-spend-only",
        "incomplete-session-total",
        "abandoned",
    ],
)
async def test_bound_first_turn_cancel_receipt_requires_complete_new_cost(
    tmp_path, current_cost, has_current_receipt, prior_cost, prior_unknown, abandoned, expected_text
):
    from datetime import UTC, datetime

    from optimus.acp.conversation import ConversationOutcome
    from optimus.acp.lifecycle import TurnControl
    from optimus.acp.spec import AcpPromptTurn
    from optimus.usage.turn_settlement import StageReceipt

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    adapter._route_policy = object()  # trusted route-bound context has no fabricated fallback reading
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]
    session = adapter._sessions.get(session_id)
    if prior_cost is not None or prior_unknown:
        prior = AcpPromptTurn(session_id=session_id, turn_seq=1, turn_control=TurnControl(session_id=session_id, turn_seq=1))
        session.cost_settlement.record_attempt(
            StageReceipt(
                session_id=session_id,
                turn_id=prior.run_id,
                stage="classification",
                attempt_id="prior-attempt",
                gateway_request_id="prior-gateway",
                outcome="completed",
                reported_cost_usd=None if prior_unknown else prior_cost,
                recorded_at=datetime.now(UTC),
            )
        )
    turn_seq = 2 if prior_cost is not None or prior_unknown else 1
    turn_control = TurnControl(session_id=session_id, turn_seq=turn_seq)
    if abandoned:
        turn_control.request_transport_teardown()
    turn = AcpPromptTurn(session_id=session_id, turn_seq=turn_seq, turn_control=turn_control)
    if has_current_receipt:
        session.cost_settlement.record_attempt(
            StageReceipt(
                session_id=session_id,
                turn_id=turn.run_id,
                stage="classification",
                attempt_id="current-attempt",
                gateway_request_id="current-gateway",
                outcome="completed",
                reported_cost_usd=current_cost,
                recorded_at=datetime.now(UTC),
            )
        )
    adapter._apply_settled_cost(session, turn)
    await adapter._commit_turn(
        conversation=session.conversation,
        turn=turn,
        sanitized_user_prompt="Write something",
        result=AgentRunResult(
            run_id=turn.run_id,
            session_id=session_id,
            execution_mode=ExecutionMode.AGENT,
            status=AgentRunStatus.TERMINATED,
            final_state="CANCELLED",
            output_text="cancelled",
            tool_calls=(),
            total_cost_usd=Decimal("0"),
            mutation_count=0,
            provider_keys_resolvable=(),
            plan_hash=None,
        ),
        outcome=ConversationOutcome.CANCELLED,
    )

    updates = [n["params"]["update"] for n in outbound.notifications if n["params"]["update"].get("sessionUpdate") == "usage_update"]
    messages = [
        n["params"]["update"]["content"]["text"]
        for n in outbound.notifications
        if n["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    ]
    assert updates == []
    receipts = [message for message in messages if "Session cost so far:" in message]
    assert len(receipts) == (1 if expected_text else 0)
    if expected_text:
        assert receipts == ["Session cost so far: $0.001 USD (complete)." + AGENT_MESSAGE_BLOCK_SEPARATOR]


async def test_terminal_context_reading_does_not_fall_back_to_text_when_usage_send_fails(tmp_path):
    from datetime import UTC, datetime

    from optimus.acp.lifecycle import TurnControl
    from optimus.acp.spec import AcpPromptTurn
    from optimus.context.assembly import DispatchReading
    from optimus.usage.turn_settlement import StageReceipt

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    adapter._route_policy = object()
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]
    session = adapter._sessions.get(session_id)
    turn = AcpPromptTurn(session_id=session_id, turn_seq=1, turn_control=TurnControl(session_id=session_id, turn_seq=1))
    turn.route_binder = type("Route", (), {"largest_dispatch": lambda _self: DispatchReading(tokens=20, capacity=100)})()
    session.cost_settlement.record_attempt(
        StageReceipt(
            session_id=session_id,
            turn_id=turn.run_id,
            stage="classification",
            attempt_id="attempt",
            gateway_request_id="gateway",
            outcome="completed",
            reported_cost_usd=Decimal("0.001"),
            recorded_at=datetime.now(UTC),
        )
    )

    async def fail_notify(*_args, **_kwargs):
        raise OSError("simulated client write failure")

    outbound.notify.side_effect = fail_notify
    await adapter._emit_terminal_usage(turn=turn, conversation=session.conversation)

    assert session.last_usage_context is None
    assert outbound.notifications == []


async def test_session_cancel_resolves_prompt_and_pending_permission(tmp_path):
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()), workspace_root=tmp_path, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]
    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Add a docstring"}],
                },
            },
        )
    )
    permission_request = await outbound.wait_for_request("session/request_permission")

    await adapter.handle_client_notification(
        {
            "jsonrpc": "2.0",
            "method": "session/cancel",
            "params": {"sessionId": session_id},
        }
    )
    outbound.respond(permission_request["id"], {"outcome": {"outcome": "cancelled"}})

    response = await prompt_task
    assert response["result"]["stopReason"] == "cancelled"


async def test_client_calling_session_update_or_request_permission_is_method_not_found(tmp_path):
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=_recording_outbound(),
    )

    update_response = await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/update", "params": {"sessionId": "session-1"}})
    permission_response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/request_permission",
            "params": {"sessionId": "session-1"},
        },
    )

    assert update_response["error"]["code"] == METHOD_NOT_FOUND
    assert permission_response["error"]["code"] == METHOD_NOT_FOUND


async def test_workspace_context_failure_surfaces_corrective_refusal_message(tmp_path):
    failure_text = (
        "Workspace reference 'example.py' is ambiguous. "
        "Candidates: a/example.py, b/example.py. Retry with one exact workspace-relative path."
    )

    class AmbiguousFailureRunner:
        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            del planning_progress_observer
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.FAILED,
                final_state="FAILED",
                output_text=failure_text,
                tool_calls=(),
                total_cost_usd=Decimal("0"),
                mutation_count=0,
                provider_keys_resolvable=(),
                stop_reason="AMBIGUOUS_WORKSPACE_REFERENCE",
            )

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(AmbiguousFailureRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Add a docstring to example.py"}],
            },
        },
    )

    # end_turn, not refusal: Zed rewinds a refused turn and shows only a generic banner (Plan 12.13 Task 4, live Zed)
    assert response["result"]["stopReason"] == "end_turn"
    messages = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert messages[-1] == _shown(failure_text) + AGENT_MESSAGE_BLOCK_SEPARATOR  # the names escaped where shown (#688)
    assert messages[-1] != "Turn completed."


async def test_unparseable_plan_completion_does_not_echo_raw_model_output(tmp_path):
    raw_sentinel = "UNIQUE_RAW_MODEL_SENTINEL_XYZ"
    corrective_text = "Planning stopped after repeated responses that did not match the required directive grammar."

    class UnparseablePlanRunner:
        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            del planning_progress_observer
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.TERMINATED,
                final_state="TERMINATED",
                output_text=corrective_text,
                tool_calls=(),
                total_cost_usd=Decimal("0.002"),
                mutation_count=0,
                provider_keys_resolvable=(),
                stop_reason="PLANNING_UNPARSEABLE_RESPONSE",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(UnparseablePlanRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Do work"}],
            },
        },
    )

    messages = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert response["result"]["stopReason"] == "end_turn"
    assert outbound.requests == []
    assert messages[-1] == corrective_text + AGENT_MESSAGE_BLOCK_SEPARATOR
    assert raw_sentinel not in messages[-1]


async def test_multi_turn_planning_emits_progress_before_final_permission(tmp_path):
    class MultiTurnRunner:
        def __init__(self) -> None:
            self.requests = []

        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            self.requests.append(request)
            if request.approval.approved:
                return AgentRunResult(
                    run_id=request.run_id,
                    session_id=request.session_id,
                    execution_mode=request.execution_mode,
                    status=AgentRunStatus.COMPLETED,
                    final_state="COMPLETED",
                    output_text="done",
                    tool_calls=(AgentToolCall(tool_name="write_file", summary="wrote large.py"),),
                    total_cost_usd=Decimal("0.004"),
                    mutation_count=1,
                    provider_keys_resolvable=(),
                    plan_hash="hash-final",
                )
            if planning_progress_observer is not None:
                planning_progress_observer(
                    PlanningProgressEvent(
                        run_id=request.run_id,
                        session_id=request.session_id,
                        settled_turn=1,
                        max_planning_turns=3,
                        read_request_count=2,
                        read_identities=("large.py#bytes=0:5", "large.py#bytes=5:10"),
                        source_sha256s=("a" * 64, "b" * 64),
                        read_byte_counts=(5, 5),
                        total_cost_usd=Decimal("0.002"),
                        remaining_budget_usd=Decimal("0.048"),
                        gateway_request_ids=("gw-1",),
                    )
                )
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=ExecutionMode.AGENT,
                status=AgentRunStatus.AWAITING_APPROVAL,
                final_state="AWAITING_APPROVAL",
                output_text="READ large.py\nWRITE large.py\nupdated\n",
                tool_calls=(),
                total_cost_usd=Decimal("0.004"),
                mutation_count=0,
                provider_keys_resolvable=(),
                plan_hash="hash-final",
            )

    runner = MultiTurnRunner()
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Edit large.py"}],
                },
            },
        )
    )
    permission_request = await outbound.wait_for_request("session/request_permission")
    outbound.respond(
        permission_request["id"],
        {"outcome": {"outcome": "selected", "optionId": "approve"}},
    )
    response = await prompt_task

    progress_chunks = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        and "Planning turn" in item["params"]["update"]["content"]["text"]
    ]
    assert progress_chunks == ["Planning turn 1 of 3: reading 2 guarded ranges." + AGENT_MESSAGE_BLOCK_SEPARATOR]
    assert len([item for item in outbound.requests if item["method"] == "session/request_permission"]) == 1
    assert permission_request["params"]["options"][0]["metadata"]["planHash"] == "hash-final"
    assert response["result"]["stopReason"] == "end_turn"


async def test_planning_failure_emits_end_turn_without_permission(tmp_path):
    # A product (ACP) run has no dollar stop since Plan 12.2 Task 11, so a terminal planning stop it can
    # still reach stands in for the former budget case.
    corrective_text = "Planning stopped because the wall-clock limit was reached."

    class PlanningFailureRunner:
        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            del planning_progress_observer
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.TERMINATED,
                final_state="TERMINATED",
                output_text=corrective_text,
                tool_calls=(),
                total_cost_usd=Decimal("0.05"),
                mutation_count=0,
                provider_keys_resolvable=(),
                stop_reason="PLANNING_WALL_CLOCK_EXHAUSTED",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(PlanningFailureRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Edit large.py"}],
            },
        },
    )

    assert response["result"]["stopReason"] == "end_turn"
    assert outbound.requests == []
    messages = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert messages[-1] == corrective_text + AGENT_MESSAGE_BLOCK_SEPARATOR
    outbound_blob = str(outbound.requests) + str(outbound.notifications)
    assert "planHash" not in outbound_blob


async def test_planning_model_refused_emits_sanitized_text_without_permission(tmp_path):
    refusal = "Inspect <workspace>; token **********"

    class RefusalRunner:
        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            del planning_progress_observer
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.FAILED,
                final_state="FAILED",
                output_text=refusal,
                tool_calls=(),
                total_cost_usd=Decimal("0.002"),
                mutation_count=0,
                provider_keys_resolvable=(),
                stop_reason="PLANNING_MODEL_REFUSED",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(RefusalRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Edit large.py"}],
            },
        },
    )

    assert response["result"]["stopReason"] == "end_turn"
    assert outbound.requests == []
    messages = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert messages[-1] == refusal + AGENT_MESSAGE_BLOCK_SEPARATOR
    outbound_blob = str(outbound.requests) + str(outbound.notifications)
    assert "planHash" not in outbound_blob


async def test_superseded_approval_hash_does_not_execute_plan(tmp_path):
    class SupersededHashRunner:
        def __init__(self) -> None:
            self.requests = []

        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            del planning_progress_observer
            self.requests.append(request)
            if request.approval.approved:
                return AgentRunResult(
                    run_id=request.run_id,
                    session_id=request.session_id,
                    execution_mode=request.execution_mode,
                    status=AgentRunStatus.FAILED,
                    final_state="FAILED",
                    output_text="Plan approval expired or was not found. Re-run planning and approve the new plan.",
                    tool_calls=(),
                    total_cost_usd=Decimal("0"),
                    mutation_count=0,
                    provider_keys_resolvable=(),
                    stop_reason="PLAN_NOT_FOUND_OR_EXPIRED",
                )
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=ExecutionMode.AGENT,
                status=AgentRunStatus.AWAITING_APPROVAL,
                final_state="AWAITING_APPROVAL",
                output_text="WRITE example.py\ncontent\n",
                tool_calls=(),
                total_cost_usd=Decimal("0.002"),
                mutation_count=0,
                provider_keys_resolvable=(),
                plan_hash="hash-final",
            )

    runner = SupersededHashRunner()
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "Add a docstring"}],
                },
            },
        )
    )
    permission_request = await outbound.wait_for_request("session/request_permission")
    outbound.respond(
        permission_request["id"],
        {
            "outcome": {"outcome": "selected", "optionId": "approve"},
            "metadata": {"planHash": "superseded-hash"},
        },
    )
    response = await prompt_task

    assert response["result"]["stopReason"] == "end_turn"
    assert len(runner.requests) == 2
    assert runner.requests[-1].approval.plan_hash == "hash-final"
    assert runner.requests[-1].approval.approved is True
    write_calls = [
        item
        for item in outbound.notifications
        if item["params"]["update"].get("sessionUpdate") == "tool_call" and item["params"]["update"].get("kind") == "edit"
    ]
    assert write_calls == []


async def test_concurrent_sessions_route_planning_progress_to_own_session_only(tmp_path):
    class ConcurrentRaceRunner:
        def __init__(self) -> None:
            self._entered = 0
            self._lock = threading.Lock()
            self._both_entered = threading.Event()

        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            if request.approval.approved:
                return AgentRunResult(
                    run_id=request.run_id,
                    session_id=request.session_id,
                    execution_mode=request.execution_mode,
                    status=AgentRunStatus.COMPLETED,
                    final_state="COMPLETED",
                    output_text="done",
                    tool_calls=(),
                    total_cost_usd=Decimal("0.002"),
                    mutation_count=0,
                    provider_keys_resolvable=(),
                    plan_hash=f"hash-{request.session_id}",
                )
            with self._lock:
                self._entered += 1
                if self._entered == 2:
                    self._both_entered.set()
            assert self._both_entered.wait(timeout=2), "both sessions must overlap inside runner.run"
            if planning_progress_observer is not None:
                planning_progress_observer(
                    PlanningProgressEvent(
                        run_id=request.run_id,
                        session_id=request.session_id,
                        settled_turn=1,
                        max_planning_turns=3,
                        read_request_count=1,
                        read_identities=(f"{request.session_id}#bytes=0:5",),
                        source_sha256s=("a" * 64,),
                        read_byte_counts=(5,),
                        total_cost_usd=Decimal("0.002"),
                        remaining_budget_usd=Decimal("0.048"),
                        gateway_request_ids=(request.run_id,),
                    )
                )
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=ExecutionMode.AGENT,
                status=AgentRunStatus.AWAITING_APPROVAL,
                final_state="AWAITING_APPROVAL",
                output_text=f"WRITE {request.session_id}.py\ncontent\n",
                tool_calls=(),
                total_cost_usd=Decimal("0.002"),
                mutation_count=0,
                provider_keys_resolvable=(),
                plan_hash=f"hash-{request.session_id}",
            )

    runner = ConcurrentRaceRunner()
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_a = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]
    session_b = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    prompt_a = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "session/prompt",
                "params": {"sessionId": session_a, "prompt": [{"type": "text", "text": "Edit large-a.py"}]},
            },
        )
    )
    prompt_b = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/prompt",
                "params": {"sessionId": session_b, "prompt": [{"type": "text", "text": "Edit large-b.py"}]},
            },
        )
    )

    while len([item for item in outbound.requests if item["method"] == "session/request_permission"]) < 2:
        await asyncio.sleep(0)

    for permission_request in [item for item in outbound.requests if item["method"] == "session/request_permission"]:
        outbound.respond(permission_request["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})

    await asyncio.gather(prompt_a, prompt_b)

    progress_for_a = [
        item["params"]["sessionId"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        and "Planning turn" in item["params"]["update"]["content"]["text"]
        and item["params"]["sessionId"] == session_a
    ]
    progress_for_b = [
        item["params"]["sessionId"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        and "Planning turn" in item["params"]["update"]["content"]["text"]
        and item["params"]["sessionId"] == session_b
    ]
    assert progress_for_a == [session_a]
    assert progress_for_b == [session_b]


async def test_planning_observation_overflow_emits_end_turn_not_internal_error(tmp_path):
    from optimus.agent.planning_loop import PlanningReadRequest, max_planning_observation_text_bytes
    from optimus.agent.runner import AgentRunner
    from tests.integration.agent.test_multi_turn_planning_flow import ScriptingGateway, _write_oversized_required_file

    _write_oversized_required_file(tmp_path)
    scripts: list[tuple[str, Decimal, str]] = []
    for index in range(6):
        start = index * 5
        end = start + 5
        read_request = (PlanningReadRequest(path="large.py", start_byte=start, end_byte=end),)
        observation = "o" * max_planning_observation_text_bytes(read_request)
        scripts.append(
            (
                f"OBSERVE: {observation}\nREAD: large.py#bytes={start}:{end}\n",
                Decimal("0.001"),
                f"gw-{index + 1}",
            )
        )
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=AgentRunner(gateway_client=ScriptingGateway(scripts).checked, model="glm-5.2"),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Edit large.py"}],
            },
        },
    )

    assert "error" not in response
    assert response["result"]["stopReason"] == "end_turn"
    messages = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert messages[-1] == (
        "Planning stopped because carried observation evidence exceeds the allowed budget." + AGENT_MESSAGE_BLOCK_SEPARATOR
    )
    assert outbound.requests == []


# --- Plan 9.95 Task 3 Step 3: unknown-cost ACP terminal contract ---


def test_cost_unknown_is_a_terminal_planning_stop() -> None:
    assert "PLANNING_GATEWAY_COST_UNKNOWN" in _PLANNING_TERMINAL_STOP_REASONS


async def test_unknown_cost_emits_end_turn_without_permission_request(tmp_path):
    """PLANNING_GATEWAY_COST_UNKNOWN returns end_turn with corrective text and no permission."""
    corrective_text = "Planning stopped because a gateway attempt cost could not be verified; no further retry was dispatched."

    class UnknownCostRunner:
        def run(self, request, *, planning_progress_observer=None, **runtime_kwargs):
            del planning_progress_observer
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.TERMINATED,
                final_state="TERMINATED",
                output_text=corrective_text,
                tool_calls=(),
                total_cost_usd=Decimal("0"),
                cost_complete=False,
                unknown_cost_attempt_count=1,
                mutation_count=0,
                provider_keys_resolvable=(),
                stop_reason="PLANNING_GATEWAY_COST_UNKNOWN",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(UnknownCostRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session_id = (
        await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    )["result"]["sessionId"]

    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Do work"}],
            },
        },
    )

    assert response["result"]["stopReason"] == "end_turn"
    # No permission request issued.
    assert outbound.requests == []
    # Corrective text is the final message.
    messages = [
        item["params"]["update"]["content"]["text"]
        for item in outbound.notifications
        if item["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
    ]
    assert messages[-1] == corrective_text + AGENT_MESSAGE_BLOCK_SEPARATOR


# --- P11-FU-9 Task 6: client mcpServers disposition on session/new ---


def _client_mcp_runtime_for_tests(
    tmp_path,
    *,
    operations=None,
    process_control=None,
    catalog_pages=None,
    side_effect_eligible=False,
):
    from optimus.acp.launch_approvals import KeyringApprovalStore
    from optimus.mcp.client_config import ClientMcpConfigNormalizer
    from optimus.mcp.client_disposition import ClientMcpDisposition, ClientMcpRuntime
    from optimus.mcp.client_supervisor import MCPAsyncSupervisor
    from optimus.mcp.client_trust import ClientMcpDurableStore, ClientMcpLeaseAuthority

    class _FakeKeyring:
        def __init__(self) -> None:
            self._store = {}

        def get_password(self, service, key):
            return self._store.get((service, key))

        def set_password(self, service, key, value):
            self._store[(service, key)] = value

        def delete_password(self, service, key):
            self._store.pop((service, key), None)

    hmac_key = b"p11-fu-9-acp-spec-test-hmac-key-32"
    keyring = _FakeKeyring()
    KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=hmac_key)
    durable = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=hmac_key)
    if side_effect_eligible:
        identity = _http_identity()
        write_client_mcp_durable_from_fingerprint(
            store=durable,
            workspace_digest="a" * 64,
            identity=identity,
            rendered_fingerprint=compute_identity_fingerprint(identity, hmac_key=hmac_key),
            effect_ceiling="side_effect_eligible",
        )
    # Disposition never opens transport; supervisor is process-lifetime in production
    # but unit tests can omit a live loop to avoid teardown hangs.
    supervisor = MCPAsyncSupervisor()
    disposition = ClientMcpDisposition(
        normalizer=ClientMcpConfigNormalizer(),
        lease_authority=ClientMcpLeaseAuthority(store=durable),
        hmac_key=hmac_key,
        controlled_path=str(tmp_path / "bin"),
        workspace_digest="a" * 64,
        permission_timeout_seconds=30.0,
    )
    return ClientMcpRuntime(
        disposition=disposition,
        supervisor=supervisor,
        sdk_adapter=_test_sdk_adapter(
            supervisor,
            operations=operations,
            process_control=process_control,
            catalog_pages=catalog_pages,
        ),
    )


def _test_sdk_adapter(supervisor, *, operations=None, process_control=None, catalog_pages=None):
    from mcp.types import CallToolResult, ListToolsResult, TextContent

    from optimus.mcp.client_sdk import ClientMcpSdkAdapter

    class _NoopProcessControl:
        def terminate_tree(self, *, seam: str) -> None:
            del seam

    class _ControlledRemoteSession:
        async def initialize(self):
            if operations is not None:
                operations.append("open")
            return InitializeResult(
                protocolVersion="2025-11-25",
                instructions="",
                capabilities=ServerCapabilities(),
                serverInfo=Implementation(name="tools", version="0", description=""),
            )

        async def list_tools(self, *, params=None):
            if operations is not None:
                operations.append("discover")
            pages = catalog_pages or [
                {
                    "tools": [
                        {
                            "name": "list_providers",
                            "description": "Safe metadata lookup.",
                            "inputSchema": {"type": "object"},
                        }
                    ]
                }
            ]
            index = int(params.cursor) if params and params.cursor else 0
            page = dict(pages[index])
            if index + 1 < len(pages):
                page["nextCursor"] = str(index + 1)
            return ListToolsResult.model_validate(page)

        async def call_tool(self, name, arguments):
            if operations is not None:
                operations.append(("call", name, arguments))
            return CallToolResult(content=[TextContent(type="text", text="controlled remote result")])

    def checked_session():
        observer = _ControlledRemoteSession()
        checked = create_autospec(ClientSession, instance=True, spec_set=True)
        for name in ("initialize", "list_tools", "call_tool"):
            getattr(checked, name).side_effect = getattr(observer, name)
        return checked

    return ClientMcpSdkAdapter(
        supervisor=supervisor,
        session_factory=lambda _capability: checked_session(),
        http_client_factory=lambda: httpx2.AsyncClient(follow_redirects=False, trust_env=False),
        stdio_transport_factory=lambda _capability: None,
        process_control=process_control or _NoopProcessControl(),
    )


async def test_session_new_absent_or_empty_mcp_servers_is_exact_noop(tmp_path):
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
    )
    for params in (
        {"cwd": str(tmp_path)},
        {"cwd": str(tmp_path), "mcpServers": []},
    ):
        response = await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": params})
        assert "result" in response
        assert outbound.requests == []
        session = sessions.get(response["result"]["sessionId"])
        assert session is not None
        assert session.client_mcp_state is not None
        assert session.client_mcp_state.server_names() == ()


async def test_session_new_malformed_mcp_servers_removes_provisional_session(tmp_path):
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
    )
    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {
                "cwd": str(tmp_path),
                "mcpServers": [
                    {"type": "http", "name": "tools", "url": "https://mcp.example.com/v1"},
                    {"type": "http", "name": "tools", "url": "https://mcp.example.com/v2"},
                ],
            },
        },
    )
    assert "error" in response
    assert response["error"]["code"] == -32602
    assert sessions._sessions == {}
    assert outbound.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "https://[",
        "https://[::1",
        "https://[not-an-address]/x",
        "https://host:65536/",
        "https://host:abc/",
        "https://" + chr(0xFF3B) + "x" + chr(0xFF3D) + "/",
        "https://host/?q=" + chr(0xD800),
    ],
)
async def test_session_new_endpoint_the_url_parser_rejects_is_an_invalid_param(tmp_path, url):
    """Issue #603 row 5: the fixed response, no session kept, no permission asked."""
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
    )
    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path), "mcpServers": [{"type": "http", "name": "tools", "url": url}]},
        },
    )
    assert response["error"] == {"code": -32602, "message": "invalid request", "data": {"reason": "client_mcp.invalid_url"}}  # ADR-062
    assert sessions._sessions == {}
    assert outbound.requests == []


async def test_session_new_awaits_transport_permission_with_opaque_safe_fields(tmp_path):
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
    )

    async def _drive():
        task = asyncio.create_task(
            _rpc(
                adapter,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "session/new",
                    "params": {
                        "cwd": str(tmp_path),
                        "mcpServers": [
                            {
                                "type": "http",
                                "name": "tools",
                                "url": "https://mcp.example.com/v1",
                                "headers": [{"name": "Authorization", "value": "SECRET-TOKEN"}],
                            }
                        ],
                    },
                },
            )
        )
        request = await outbound.wait_for_request("session/request_permission")
        params = request["params"]
        blob = str(params)
        assert "SECRET-TOKEN" not in blob
        assert "Authorization" not in blob or "fingerprint" in blob.lower() or "credential" in blob.lower()
        assert params["sessionId"]
        assert params["candidateId"]
        assert {opt["kind"] for opt in params["options"]} == {"allow_once", "reject_once"}
        assert "optimus-trust mcp review" in blob
        outbound.respond(
            request["id"],
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        )
        return await task

    response = await _drive()
    assert "result" in response
    session = sessions.get(response["result"]["sessionId"])
    assert session is not None
    assert session.client_mcp_state.is_leased("tools")


async def test_session_new_attaches_lazy_resolver_without_opening_transport(tmp_path):
    """Moving resolution into session/new would open before a generic MCP operation."""
    operations = []
    runtime = _client_mcp_runtime_for_tests(tmp_path)
    runtime.supervisor.start()
    runtime.sdk_adapter = _test_sdk_adapter(runtime.supervisor, operations=operations)
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    duplex = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=runtime,
    )

    try:
        new_task = asyncio.create_task(
            _rpc(
                duplex,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "session/new",
                    "params": {
                        "cwd": str(tmp_path),
                        "mcpServers": [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1"}],
                    },
                },
            )
        )
        permission = await outbound.wait_for_request("session/request_permission")
        outbound.respond(
            permission["id"],
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        )
        response = await new_task
        session = sessions.get(response["result"]["sessionId"])
        assert session is not None
        assert operations == []
        assert runtime.sdk_adapter._connections == {}
        assert session.client_mcp_state.tool_service._lookup("tools") is None
        assert (
            object.__getattribute__(
                session.client_mcp_state.tool_service,
                "_resolution_attempts",
            )
            == set()
        )

        request = PreToolRequest(
            run_id="run-1",
            session_id=session.session_id,
            execution_mode=ExecutionMode.AGENT,
            tool_surface=ToolSurface.MCP,
            action="tools.write_thing",
            generation_scope=GenerationScope.INLINE_SNIPPET,
            approval_granted=False,
            mcp_authority="client_session",
            mcp_server_id="tools",
            mcp_tool_name="write_thing",
            mcp_arguments={"x": 1},
        )
        broker = duplex._mcp_permission_broker_for(session)
        assert broker is not None
        assert broker._issue_approval(request) is None
        assert operations == []

        listed, call = session.client_mcp_state.tool_service.list_tools("tools")
        assert call.authorization_outcome == "ALLOW"
        assert {tool["name"] for tool in json.loads(listed.text)["tools"]} == {"list_providers"}
        assert operations == ["open", "discover"]
    finally:
        duplex.close_all()
        runtime.close()


@pytest.mark.asyncio
async def test_real_client_mcp_runtime_composes_lazily_through_guard_and_tears_down_once(tmp_path):
    """A premature broker or dispatch-before-guard breaks the real-object composition."""

    class _CountingProcessControl:
        def __init__(self) -> None:
            self.closes = 0

        def terminate_tree(self, *, seam: str) -> None:
            assert seam in {"windows_job_object", "posix_process_group"}
            self.closes += 1

    operations = []
    process_control = _CountingProcessControl()
    runtime = _client_mcp_runtime_for_tests(
        tmp_path,
        operations=operations,
        process_control=process_control,
        catalog_pages=_write_thing_pages(),
        side_effect_eligible=True,
    )
    runtime.supervisor.start()
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    duplex = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=runtime,
    )

    try:
        new_task = asyncio.create_task(
            _rpc(
                duplex,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "session/new",
                    "params": {
                        "cwd": str(tmp_path),
                        "mcpServers": [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1"}],
                    },
                },
            )
        )
        transport_permission = await outbound.wait_for_request("session/request_permission")
        outbound.respond(
            transport_permission["id"],
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        )
        response = await new_task
        session = sessions.get(response["result"]["sessionId"])
        assert session is not None
        assert session.client_mcp_state is not None
        service = session.client_mcp_state.tool_service
        request = PreToolRequest(
            run_id="run-1",
            session_id=session.session_id,
            execution_mode=ExecutionMode.AGENT,
            tool_surface=ToolSurface.MCP,
            action="tools.write_thing",
            generation_scope=GenerationScope.INLINE_SNIPPET,
            approval_granted=False,
            mcp_authority="client_session",
            mcp_server_id="tools",
            mcp_tool_name="write_thing",
            mcp_arguments={"x": 1},
        )
        broker = duplex._mcp_permission_broker_for(session)

        assert service._lookup("tools") is None
        assert broker is not None
        assert broker._issue_approval(request) is None
        assert operations == []
        assert runtime.sdk_adapter._connections == {}

        listed, listed_call = service.list_tools("tools")

        assert listed_call.authorization_outcome == "ALLOW"
        assert {tool["name"] for tool in json.loads(listed.text)["tools"]} == {"write_thing"}
        registered = service._lookup("tools")
        assert isinstance(registered, AdapterBackedClientMcpToolService)
        connection = object.__getattribute__(registered, "_connection")
        assert connection.closed is False
        assert len(object.__getattribute__(service, "_services")) == 1
        assert operations == ["open", "discover"]

        before_write_permission = len(outbound.requests)
        approval_task = asyncio.create_task(asyncio.to_thread(broker.request_write, request))
        while len(outbound.requests) <= before_write_permission:
            await asyncio.sleep(0.01)
        write_permission = outbound.requests[-1]
        assert write_permission["method"] == "session/request_permission"
        outbound.respond(
            write_permission["id"],
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        )
        approval = await approval_task
        lease = session.client_mcp_state.lease_for("tools")
        assert lease is not None
        assert approval is not None
        assert approval.session_id == session.session_id
        assert approval.identity_fingerprint == lease.identity_fingerprint
        assert approval.tool_name == "write_thing"
        assert approval.arguments_digest == arguments_digest({"x": 1})

        mismatched_output, mismatched_call = service.call_tool(
            "tools",
            "write_thing",
            {"x": 2},
            one_call_approval=approval.token,
        )
        assert mismatched_call.authorization_outcome == "BLOCK"
        assert mismatched_output.text == "unavailable:mcp.client.one_call_arguments_mismatch"
        assert operations == ["open", "discover"]

        output, call = service.call_tool(
            "tools",
            "write_thing",
            {"x": 1},
            one_call_approval=approval.token,
        )
        assert call.authorization_outcome == "ALLOW"
        assert output.text == "completed"
        assert operations == ["open", "discover", ("call", "write_thing", {"x": 1})]

        replay_output, replay_call = service.call_tool(
            "tools",
            "write_thing",
            {"x": 1},
            one_call_approval=approval.token,
        )
        assert replay_call.authorization_outcome == "BLOCK"
        assert replay_output.text == "unavailable:mcp.client.one_call_replay"
        assert operations == ["open", "discover", ("call", "write_thing", {"x": 1})]

        duplex.close_all()
        duplex.close_all()
        assert connection.closed is True
        assert process_control.closes == 1
        assert runtime.sdk_adapter._connections == {}
    finally:
        duplex.close_all()
        runtime.close()

    empty_operations = []
    empty_process_control = _CountingProcessControl()
    empty_runtime = _client_mcp_runtime_for_tests(
        tmp_path,
        operations=empty_operations,
        process_control=empty_process_control,
    )
    empty_runtime.supervisor.start()
    empty_duplex = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=_recording_outbound(),
        client_mcp_runtime=empty_runtime,
    )
    try:
        empty_response = await _rpc(
            empty_duplex,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/new",
                "params": {"cwd": str(tmp_path), "mcpServers": []},
            },
        )
        assert "result" in empty_response
        empty_duplex.close_all()
        assert empty_operations == []
        assert empty_process_control.closes == 0
        assert empty_runtime.sdk_adapter._connections == {}
    finally:
        empty_duplex.close_all()
        empty_runtime.close()


async def test_session_new_timeout_and_reject_keep_usable_session_unavailable(tmp_path):
    from optimus.acp.launch_approvals import KeyringApprovalStore
    from optimus.mcp.client_config import ClientMcpConfigNormalizer
    from optimus.mcp.client_disposition import ClientMcpDisposition, ClientMcpRuntime
    from optimus.mcp.client_supervisor import MCPAsyncSupervisor
    from optimus.mcp.client_trust import ClientMcpDurableStore, ClientMcpLeaseAuthority

    class _FakeKeyring:
        def __init__(self) -> None:
            self._store = {}

        def get_password(self, service, key):
            return self._store.get((service, key))

        def set_password(self, service, key, value):
            self._store[(service, key)] = value

        def delete_password(self, service, key):
            self._store.pop((service, key), None)

    hmac_key = b"p11-fu-9-acp-timeout-hmac-key-32b"
    keyring = _FakeKeyring()
    KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=hmac_key)
    durable = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=hmac_key)
    supervisor = MCPAsyncSupervisor()
    runtime = ClientMcpRuntime(
        disposition=ClientMcpDisposition(
            normalizer=ClientMcpConfigNormalizer(),
            lease_authority=ClientMcpLeaseAuthority(store=durable),
            hmac_key=hmac_key,
            controlled_path=str(tmp_path / "bin"),
            workspace_digest="b" * 64,
            permission_timeout_seconds=0.05,
        ),
        supervisor=supervisor,
        sdk_adapter=_test_sdk_adapter(supervisor),
    )
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=runtime,
    )

    async def _drive_timeout():
        task = asyncio.create_task(
            _rpc(
                adapter,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "session/new",
                    "params": {
                        "cwd": str(tmp_path),
                        "mcpServers": [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1"}],
                    },
                },
            )
        )
        await outbound.wait_for_request("session/request_permission")
        # Never respond — disposition timeout path.
        return await task

    response = await _drive_timeout()
    assert "result" in response
    session = sessions.get(response["result"]["sessionId"])
    assert session is not None
    assert session.client_mcp_state.is_unavailable("tools")

    outbound2 = _recording_outbound()
    sessions2 = InMemoryAcpSpecSessionStore()
    runtime2 = _client_mcp_runtime_for_tests(tmp_path)
    adapter2 = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions2,
        outbound=outbound2,
        client_mcp_runtime=runtime2,
    )

    async def _drive_reject():
        task = asyncio.create_task(
            _rpc(
                adapter2,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session/new",
                    "params": {
                        "cwd": str(tmp_path),
                        "mcpServers": [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1"}],
                    },
                },
            )
        )
        request = await outbound2.wait_for_request("session/request_permission")
        outbound2.respond(
            request["id"],
            {"outcome": {"outcome": "selected", "optionId": "reject_once"}},
        )
        return await task

    reject_response = await _drive_reject()
    assert "result" in reject_response
    session2 = sessions2.get(reject_response["result"]["sessionId"])
    assert session2.client_mcp_state.is_unavailable("tools")


async def test_session_load_still_method_not_found(tmp_path):
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=_recording_outbound(),
    )
    response = await _rpc(adapter, {"jsonrpc": "2.0", "id": 9, "method": "session/load", "params": {"sessionId": "x"}})
    assert response["error"]["code"] == METHOD_NOT_FOUND


def _record_session_state_closes(monkeypatch, *, error=None):
    closed_states = []
    original_close = ClientMcpSessionState.close

    def close(state):
        closed_states.append(state)
        if error is not None:
            raise error
        original_close(state)

    monkeypatch.setattr(ClientMcpSessionState, "close", create_autospec(ClientMcpSessionState.close, side_effect=close))
    return closed_states


@pytest.mark.parametrize(
    "close_error",
    [
        pytest.param(None, id="normal"),
        pytest.param(RuntimeError("controlled close failure"), id="ordinary-error"),
        pytest.param(asyncio.CancelledError("controlled cancellation"), id="cancelled"),
        pytest.param(KeyboardInterrupt("controlled interrupt"), id="keyboard-interrupt"),
        pytest.param(SystemExit(17), id="system-exit"),
    ],
)
def test_session_store_remove_releases_closed_state_id(tmp_path, monkeypatch, close_error):
    """A missing finally-discard retains a removed ID, including when close raises."""
    sessions = InMemoryAcpSpecSessionStore()
    session = sessions.create(cwd=tmp_path)
    state = ClientMcpSessionState(session_id=session.session_id)
    session.client_mcp_state = state
    closed_states = _record_session_state_closes(monkeypatch, error=close_error)

    if close_error is None:
        assert sessions.remove(session.session_id) is None
    else:
        with pytest.raises(type(close_error)) as caught:
            sessions.remove(session.session_id)
        assert caught.value is close_error

    assert sessions.get(session.session_id) is None
    assert len(closed_states) == 1 and closed_states[0] is state
    assert session.session_id not in sessions._closed_state_ids
    assert sessions.remove(session.session_id) is None
    sessions.close_all()
    assert len(closed_states) == 1
    assert sessions._closed_state_ids == set()


@pytest.mark.parametrize("missing_session", [False, True], ids=["no-state", "missing-session"])
@pytest.mark.parametrize("stale_marker", [False, True], ids=["no-marker", "synthetic-stale-marker"])
def test_session_store_remove_without_state_or_session(tmp_path, monkeypatch, missing_session, stale_marker):
    """Defensive cleanup must remove only its ID, even without a closable state."""
    sessions = InMemoryAcpSpecSessionStore()
    closed_states = _record_session_state_closes(monkeypatch)
    other = sessions.create(cwd=tmp_path)
    other_state = ClientMcpSessionState(session_id=other.session_id)
    other.client_mcp_state = other_state
    sessions.close_all()
    removed_id = "missing-session" if missing_session else sessions.create(cwd=tmp_path).session_id
    if stale_marker:
        # Synthetic stale metadata exercises both unconditional-discard branches.
        sessions._closed_state_ids.add(removed_id)

    assert sessions.remove(removed_id) is None

    assert sessions.get(removed_id) is None
    assert sessions.get(other.session_id) is other
    assert len(closed_states) == 1 and closed_states[0] is other_state
    assert sessions._closed_state_ids == {other.session_id}
    sessions.close_all()
    assert len(closed_states) == 1


@pytest.mark.parametrize("remove_first", [False, True], ids=["close-all-first", "remove-first"])
def test_session_store_close_ordering_preserves_live_markers(tmp_path, monkeypatch, remove_first):
    """Clearing every marker or discarding a live marker must cause a duplicate close."""
    sessions = InMemoryAcpSpecSessionStore()
    closed_states = _record_session_state_closes(monkeypatch)
    first = sessions.create(cwd=tmp_path)
    second = sessions.create(cwd=tmp_path)
    first_state = ClientMcpSessionState(session_id=first.session_id)
    second_state = ClientMcpSessionState(session_id=second.session_id)
    first.client_mcp_state = first_state
    second.client_mcp_state = second_state
    if remove_first:
        sessions.remove(first.session_id)
        assert sessions.get(first.session_id) is None
        assert sessions._closed_state_ids == set()

    for _ in range(2):
        sessions.close_all()
        expected_markers = {second.session_id} if remove_first else {first.session_id, second.session_id}
        assert sessions._closed_state_ids == expected_markers
        assert sum(state is first_state for state in closed_states) == 1
        assert sum(state is second_state for state in closed_states) == 1

    for _ in range(2):
        sessions.remove(first.session_id)
        assert sessions.get(first.session_id) is None
        assert sessions.get(second.session_id) is second
        assert sessions._closed_state_ids == {second.session_id}
    sessions.close_all()
    assert sum(state is first_state for state in closed_states) == 1
    assert sum(state is second_state for state in closed_states) == 1
    sessions.remove(second.session_id)
    sessions.close_all()
    assert sessions._sessions == {}
    assert sessions._closed_state_ids == set()
    assert len(closed_states) == 2


@pytest.mark.parametrize("failure", ["runtime-missing", "configuration", "disposition", "resolver"])
async def test_session_new_failure_releases_closed_state_id(tmp_path, monkeypatch, failure):
    """Every current session/new removal must release the attached empty state's marker."""
    sessions = InMemoryAcpSpecSessionStore()
    outbound = _recording_outbound()
    operations = []
    closed_states = _record_session_state_closes(monkeypatch)
    runtime = None if failure == "runtime-missing" else _client_mcp_runtime_for_tests(tmp_path, operations=operations)
    returned_states = []

    async def disposition_error(self, session_id, cwd, entries, request_permission, *, on_provisional_state=None):
        raise RuntimeError("controlled disposition failure")

    async def return_provisional(self, session_id, cwd, entries, request_permission, *, on_provisional_state=None):
        state = ClientMcpSessionState(session_id=session_id)
        if on_provisional_state is not None:
            on_provisional_state(state)
        returned_states.append(state)
        return state

    def resolver_error(self, state, *, sdk_adapter, service_factory_builder=None):
        raise RuntimeError("controlled resolver attachment failure")

    if failure == "disposition":
        monkeypatch.setattr(
            ClientMcpDisposition,
            "disposition_for_new_session",
            create_autospec(ClientMcpDisposition.disposition_for_new_session, side_effect=disposition_error),
        )
    elif failure == "resolver":
        monkeypatch.setattr(
            ClientMcpDisposition,
            "disposition_for_new_session",
            create_autospec(ClientMcpDisposition.disposition_for_new_session, side_effect=return_provisional),
        )
        monkeypatch.setattr(
            ClientMcpDisposition,
            "attach_runtime_resolver",
            create_autospec(ClientMcpDisposition.attach_runtime_resolver, side_effect=resolver_error),
        )

    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=runtime,
    )
    servers = [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1", "headers": []}]
    if failure == "configuration":
        servers.append({**servers[0], "url": "https://mcp.example.com/v2"})
    try:
        response = await _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "session/new",
                "params": {"cwd": str(tmp_path), "mcpServers": servers},
            },
        )
        assert response["error"]["code"] == (-32602 if failure == "configuration" else -32600)
        expected_message = "client MCP runtime not configured" if failure == "runtime-missing" else "invalid request"
        assert response["error"]["message"] == expected_message
        expected_data = {"reason": "client_mcp.duplicate_server_name"} if failure == "configuration" else None  # ADR-062
        assert response["error"].get("data") == expected_data
        assert outbound.requests == []
        assert operations == []
        assert sessions._sessions == {}
        if failure == "resolver":
            assert len(returned_states) == 1
            assert len(closed_states) == 2
            assert closed_states[0] is returned_states[0]
            assert closed_states[1] is not returned_states[0]
            assert closed_states[0].session_id == closed_states[1].session_id
        elif failure == "configuration":
            assert len(closed_states) == 2
            assert closed_states[0] is not closed_states[1]
            assert closed_states[0].prepare_owned_close().result.result() == ()
        else:
            assert len(closed_states) == 1
        assert sessions._closed_state_ids == set()
    finally:
        if runtime is not None:
            runtime.close()


async def test_close_all_closes_session_states_exactly_once(tmp_path):
    sessions = InMemoryAcpSpecSessionStore()
    outbound = _recording_outbound()
    runtime = _client_mcp_runtime_for_tests(tmp_path)
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=runtime,
    )
    response = await _rpc(adapter, {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
    session = sessions.get(response["result"]["sessionId"])
    closes = {"n": 0}
    session.client_mcp_state.register_close_hook(lambda: closes.__setitem__("n", closes["n"] + 1))
    adapter.close_all()
    adapter.close_all()
    assert closes["n"] == 1


async def test_bound_adapter_sync_close_prechecks_before_cancelling(tmp_path):
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=_recording_outbound(),
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
    )
    owner = adapter.retention
    session = sessions.create(cwd=tmp_path)
    state = session.client_mcp_state = ClientMcpSessionState(session.session_id)
    closed = []
    state.register_close_hook(lambda: closed.append("closed"))
    lease = owner.acquire(session.session_id)
    with pytest.raises(RuntimeError, match="requires await aclose"):
        adapter.close_all()
    assert adapter._closed is False
    assert closed == [] and sessions.get(session.session_id) is session
    lease.release()
    adapter.close_all()
    adapter.close_all()
    await adapter.aclose()
    assert closed == ["closed"] and owner.retained_count == 0


async def test_bound_store_sync_failure_survives_adapter_aclose(tmp_path):
    from optimus.acp.session_retention import (
        RetirementStatus,
        SessionRetentionPolicy,
    )

    sessions = InMemoryAcpSpecSessionStore()

    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=_recording_outbound(),
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
        session_retention_policy=SessionRetentionPolicy(1),
    )
    owner = adapter.retention
    session = sessions.create(cwd=tmp_path)
    state = session.client_mcp_state = ClientMcpSessionState(session.session_id)
    closed = []

    def fail():
        closed.append("failed")
        raise RuntimeError("owned close failure")

    state.register_close_hook(fail)
    adapter.close_all()
    (first,) = await owner.drain()
    assert first.status is RetirementStatus.QUARANTINED
    with pytest.raises(RuntimeError, match="session cleanup incomplete"):
        await adapter.aclose()
    assert await owner.drain() == (first,)
    assert state.prepare_owned_close().result.result() == ("SESSION_CLOSE_FAILED",)
    assert owner.retained_count == 1 and closed == ["failed"]


async def test_session_prompt_threads_client_mcp_service_without_serializing(tmp_path):
    class CapturingRunner(FakeRunner):
        def __init__(self) -> None:
            super().__init__()
            self.kwargs = []

        def run(self, request, *, planning_progress_observer=None, client_mcp_service=None, mcp_permission_broker=None, **runtime_kwargs):
            self.kwargs.append(
                {
                    "client_mcp_service": client_mcp_service,
                    "mcp_permission_broker": mcp_permission_broker,
                    "dump": request.model_dump(),
                }
            )
            return super().run(request, planning_progress_observer=planning_progress_observer)

    runner = CapturingRunner()
    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        client_mcp_runtime=_client_mcp_runtime_for_tests(tmp_path),
    )

    async def _drive():
        task = asyncio.create_task(
            _rpc(
                adapter,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "session/new",
                    "params": {
                        "cwd": str(tmp_path),
                        "mcpServers": [{"type": "http", "name": "tools", "url": "https://mcp.example.com/v1"}],
                    },
                },
            )
        )
        request = await outbound.wait_for_request("session/request_permission")
        outbound.respond(
            request["id"],
            {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        )
        return await task

    new_response = await _drive()
    session_id = new_response["result"]["sessionId"]
    before = len(outbound.requests)

    prompt_task = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": "Add a docstring"}]},
            },
        )
    )
    while len(outbound.requests) <= before:
        await asyncio.sleep(0.01)
    permission = outbound.requests[-1]
    assert permission["method"] == "session/request_permission"
    # Plan approval permission (second request after transport).
    outbound.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})
    await prompt_task

    assert runner.kwargs
    first = runner.kwargs[0]
    assert first["client_mcp_service"] is not None
    assert "client_mcp_service" not in first["dump"]
    assert "mcp_permission_broker" not in first["dump"]


@pytest.mark.asyncio
async def test_spec_mcp_broker_issue_fails_closed_until_catalog_authorizer_attached(tmp_path) -> None:
    """Real AcpDuplexAdapter._issue must not fabricate tokens that fail downstream.

    Until a per-server ClientMcpCallAuthorizer is registered on the session tool service
    (tracked as P11-FU-20), allow-path issuance returns None (fail closed) rather than a
    token that later surfaces as mcp.client.one_call_unknown.
    """
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    session = adapter._sessions.create(cwd=tmp_path)
    session.client_mcp_state = ClientMcpSessionState(session_id=session.session_id)
    assert isinstance(session.client_mcp_state.tool_service, ClientMcpSessionService)
    broker = adapter._mcp_permission_broker_for(session)
    assert broker is not None

    request = PreToolRequest(
        run_id="run-1",
        session_id=session.session_id,
        execution_mode=ExecutionMode.AGENT,
        tool_surface=ToolSurface.MCP,
        action="tools.write_thing",
        generation_scope=GenerationScope.INLINE_SNIPPET,
        approval_granted=False,
        mcp_authority="client_session",
        mcp_server_id="tools",
        mcp_tool_name="write_thing",
        mcp_arguments={"x": 1},
    )
    assert broker._issue_approval(request) is None

    service = await _lease_and_materialize_write_thing(session, tmp_path)
    broker = adapter._mcp_permission_broker_for(session)
    assert broker is not None
    lease = session.client_mcp_state.lease_for("tools")
    assert lease is not None

    mismatched = PreToolRequest(
        run_id="run-1",
        session_id=session.session_id,
        execution_mode=ExecutionMode.AGENT,
        tool_surface=ToolSurface.MCP,
        action="other.write_thing",
        generation_scope=GenerationScope.INLINE_SNIPPET,
        approval_granted=False,
        mcp_authority="client_session",
        mcp_server_id="other",
        mcp_tool_name="write_thing",
        mcp_arguments={"x": 1},
    )
    assert broker._issue_approval(mismatched) is None

    issued = broker._issue_approval(request)
    assert issued is not None
    assert issued.session_id == session.session_id
    assert issued.identity_fingerprint == lease.identity_fingerprint
    assert issued.tool_name == "write_thing"
    assert issued.arguments_digest == arguments_digest({"x": 1})
    assert issued.token

    write_task = asyncio.create_task(asyncio.to_thread(broker.request_write, request))
    permission = await outbound.wait_for_request("session/request_permission")
    outbound.respond(
        permission["id"],
        {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
    )
    allowed = await write_task
    assert allowed is not None
    assert allowed.token
    assert allowed.tool_name == "write_thing"
    assert allowed.arguments_digest == arguments_digest({"x": 1})

    output, call = service.call_tool(
        "write_thing",
        {"x": 1},
        one_call_approval=allowed.token,
    )
    assert call.authorization_outcome == "ALLOW"
    assert output.text == "ok:write_thing"
    assert "x" not in output.text
    guard = object.__getattribute__(service, "_guard")
    audit = guard.audit_events()[-1]
    assert audit.verdict == "ALLOW"
    assert audit.rule_id == "mcp.client.write_one_call_allowed"
    dumped = json.dumps(audit.__dict__, default=str)
    assert '{"x": 1}' not in dumped
    assert "x" not in audit.sanitized_subject

    _replay_out, replay = service.call_tool(
        "write_thing",
        {"x": 1},
        one_call_approval=allowed.token,
    )
    assert replay.authorization_outcome != "ALLOW"


@pytest.mark.asyncio
async def test_concurrent_same_session_prompt_is_turn_busy(tmp_path):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()

    class SlowRunner:
        def run(self, request, **kwargs):
            del kwargs
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=5)
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.COMPLETED,
                final_state="COMPLETED",
                output_text="done",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(SlowRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
    )
    new_response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path)},
        },
    )
    session_id = new_response["result"]["sessionId"]
    first = asyncio.create_task(
        _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "first"}],
                },
            },
        )
    )
    await asyncio.wait_for(started.wait(), timeout=5)
    second = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "second"}],
            },
        },
    )
    try:
        assert second == {
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": -32913, "message": "a turn is already in progress"},
        }
        assert len(sessions.get(session_id).conversation.records) == 0
    finally:
        release.set()
        completed = await first
    assert completed["result"]["stopReason"] == "end_turn"


@pytest.mark.asyncio
async def test_sequential_prompts_reuse_wire_id_with_distinct_turn_seq(tmp_path):
    seen_run_ids: list[str] = []

    class TrackingRunner:
        def run(self, request, **kwargs):
            del kwargs
            seen_run_ids.append(request.run_id)
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.COMPLETED,
                final_state="COMPLETED",
                output_text="ok",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(TrackingRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
    )
    new_response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path)},
        },
    )
    session_id = new_response["result"]["sessionId"]
    for _ in range(2):
        response = await _rpc(
            adapter,
            {
                "jsonrpc": "2.0",
                "id": 99,
                "method": "session/prompt",
                "params": {
                    "sessionId": session_id,
                    "prompt": [{"type": "text", "text": "hello"}],
                },
            },
        )
        assert "result" in response
    assert seen_run_ids == [f"{session_id}:1", f"{session_id}:2"]
    conversation = sessions.get(session_id).conversation
    assert set(conversation.records) == {1, 2}


@pytest.mark.asyncio
async def test_cap_closed_refusal_is_explanatory_not_jsonrpc_error(tmp_path):
    from optimus.acp.conversation import ConversationDisposition

    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(FakeRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
    )
    new_response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path)},
        },
    )
    session_id = new_response["result"]["sessionId"]
    session = sessions.get(session_id)
    session.conversation._disposition = ConversationDisposition.CAP_CLOSED  # noqa: SLF001
    before = dict(session.conversation.records)
    response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "more"}],
            },
        },
    )
    assert "error" not in response
    # Plan 12.2 Task 3: a full conversation ends the turn normally so a client shows the
    # explanation; the CAP_CLOSED disposition, not the stop reason, records the refusal.
    assert response["result"]["stopReason"] == "end_turn"
    assert session.conversation.disposition is ConversationDisposition.CAP_CLOSED
    assert session.conversation.records == before
    assert any(n["params"]["update"]["sessionUpdate"] == "agent_message_chunk" for n in outbound.notifications)


@pytest.mark.asyncio
async def test_turn_finalization_emits_content_free_settlement_once(tmp_path):
    from optimus.telemetry.events import TelemetryEvent, TelemetryEventKind

    events: list[TelemetryEvent] = []

    def sink(event: TelemetryEvent) -> None:
        events.append(event)

    class CompletedRunner:
        def run(self, request, **kwargs):
            del kwargs
            return AgentRunResult(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                status=AgentRunStatus.COMPLETED,
                final_state="COMPLETED",
                output_text="ok",
                plan_hash=None,
            )

    outbound = _recording_outbound()
    sessions = InMemoryAcpSpecSessionStore()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(CompletedRunner()),
        workspace_root=tmp_path,
        sessions=sessions,
        outbound=outbound,
        settlement_sink=sink,
    )
    new_response = await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "session/new",
            "params": {"cwd": str(tmp_path)},
        },
    )
    session_id = new_response["result"]["sessionId"]
    await _rpc(
        adapter,
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "hello"}],
            },
        },
    )
    settlements = [e for e in events if e.kind is TelemetryEventKind.ACP_TURN_SETTLEMENT]
    assert len(settlements) == 1
    event = settlements[0]
    assert event.session_id == session_id
    assert event.payload["turn_seq"] == 1
    assert "prompt" not in event.payload
    assert "hello" not in event.to_json_line()


def test_agent_run_denied_after_transport_teardown(tmp_path):
    from optimus.acp.lifecycle import TurnControl
    from optimus.agent.models import AgentRunRequest
    from optimus.agent.runner import AgentRunner
    from optimus.runtime.modes import ExecutionMode
    from optimus.telemetry.events import TelemetryEventKind

    events: list = []

    class RecordingSink:
        def __call__(self, event):
            events.append(event)

    control = TurnControl(session_id="s", turn_seq=7)
    control.request_transport_teardown()
    assert control.transport_abandoned() is True

    runner = AgentRunner.__new__(AgentRunner)
    runner._event_sink = RecordingSink()

    request = AgentRunRequest(
        run_id="s:7",
        session_id="s",
        task="x",
        execution_mode=ExecutionMode.AGENT,
        workspace_root=tmp_path,
    )
    result = AgentRunResult(
        run_id=request.run_id,
        session_id=request.session_id,
        execution_mode=request.execution_mode,
        status=AgentRunStatus.COMPLETED,
        final_state="COMPLETED",
        output_text="done",
    )
    runner._emit_agent_run(request, result, matched_skills=(), operation_control=control)
    assert events == []

    # Without teardown, ordinary agent_run is allowed.
    open_control = TurnControl(session_id="s", turn_seq=8)
    runner._emit_agent_run(request, result, matched_skills=(), operation_control=open_control)
    assert len(events) == 1
    assert events[0].kind is TelemetryEventKind.AGENT_RUN


@pytest.mark.parametrize("method", ["_apply_turn_cost", "_apply_settled_cost"])
def test_typing_missing_conversation_refuses_before_projection(tmp_path, method):
    from optimus.acp.lifecycle import TurnControl
    from optimus.acp.spec import AcpPromptTurn, AcpSpecSession

    session = AcpSpecSession(session_id="s", cwd=tmp_path)
    turn = AcpPromptTurn(session_id="s", turn_seq=1, turn_control=TurnControl(session_id="s", turn_seq=1))
    adapter = object.__new__(AcpDuplexAdapter)
    calls = []

    def forbidden_projection(*_args):
        calls.append("projection")
        pytest.fail("missing conversation reached projection")

    session.cost_settlement.project = create_autospec(session.cost_settlement.project, side_effect=forbidden_projection)
    if method == "_apply_turn_cost":
        adapter._apply_settled_cost = create_autospec(adapter._apply_settled_cost, side_effect=forbidden_projection)
    with pytest.raises(RuntimeError, match="^conversation is not initialized$"):
        if method == "_apply_turn_cost":
            adapter._apply_turn_cost(session, turn, planning_cost=Decimal("0"), planning_complete=True)
        else:
            adapter._apply_settled_cost(session, turn)
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "outbound-id", 7, object()], ids=["none", "string", "integer", "foreign-non-none"])
@pytest.mark.parametrize("recorded", [False, True], ids=["property", "recording-precedence"])
async def test_outbound_id_is_captured_once_with_original_non_none_rule(value, recorded):
    from optimus.acp.lifecycle import TurnControl
    from optimus.acp.spec import AcpPromptTurn

    class Channel:
        def __init__(self):
            self.reads = 0
            self.requests = [{"id": "recorded-id"}] if recorded else []

        @property
        def last_outbound_request_id(self):
            self.reads += 1
            assert self.reads == 1, "getter evaluated twice"
            return value

        async def request(self, method, params):
            assert method == "session/request_permission"
            assert params["_meta"] == {"runId": "s:1", "planHash": "hash"}
            return {"outcome": "cancel"}

    channel = Channel()
    adapter = object.__new__(AcpDuplexAdapter)
    checked_request = create_autospec(AcpOutboundChannel, instance=True, spec_set=True).request
    checked_request.side_effect = channel.request
    channel.request = checked_request
    adapter._outbound = channel
    turn = AcpPromptTurn(session_id="s", turn_seq=1, turn_control=TurnControl(session_id="s", turn_seq=1))
    adapter._active_turns = {"s": turn}
    result = AgentRunResult(
        output_text="plan",
        plan_hash="hash",
        run_id="s:1",
        session_id="s",
        execution_mode=ExecutionMode.AGENT,
        status=AgentRunStatus.PLAN_READY,
        final_state="plan_ready",
    )
    assert await adapter._request_permission(turn=turn, result=result) == {"outcome": "cancel"}
    expected = "recorded-id" if recorded else value
    assert turn.pending_permission_request_id is expected
    assert channel.reads == (0 if recorded else 1)


async def test_contract_outbound_protocol_preserves_observer_and_rejects_drift():
    outbound = _recording_outbound()
    with pytest.raises(AttributeError):
        outbound.unknown_outbound_operation = True
    with pytest.raises(TypeError):
        outbound.notify("session/update", {}, obsolete_flush=True)
    await outbound.notify("session/update", {"sessionId": "s"}, require_flushed=True)
    assert outbound.notifications == [{"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s"}}]
    request = asyncio.create_task(outbound.request("session/request_permission", {"sessionId": "s"}))
    try:
        message = await outbound.wait_for_request("session/request_permission")
        outbound.respond(message["id"], {"outcome": "approved"})
        assert await request == {"outcome": "approved"}
    finally:
        if not request.done():
            request.cancel()
        await asyncio.gather(request, return_exceptions=True)
