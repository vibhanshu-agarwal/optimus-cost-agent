"""#726 site 3: an approved plan that cannot be read from Redis ends the turn with a stated stop, never a raw RPC error.

#717 covered a store that is down. These are the rest: any other Redis error, and a stored record that no longer decodes.
Driven through ``session/prompt`` with the real adapter, AgentRunner, RedisAgentStateStore and Redis owner loop; only the
Redis client, the gateway and the TEST shell are doubles."""

from __future__ import annotations

import asyncio
import json

import pytest
from redis import exceptions as redis_errors

from optimus.acp.debug_trace import DiagnosticLevel, configure_debug_trace, reset_debug_trace_context
from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore
from optimus.redis.async_bridge import RedisLoopOwner
from optimus.redis.runtime import RedisRuntime
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_spec_protocol import _recording_outbound, _rpc
from tests.unit.agent import test_directive_path_characters as drive_module
from tests.unit.agent.test_directive_path_characters import _RealRunner, _SamePlan
from tests.unit.agent.test_state_store import FakeAsyncRedis, _Pool

MARK = "PRIVATEMARK"  # stands for a Redis URL, key or stored value: it may reach neither the client nor the trace
UNAVAILABLE = (
    "The plan store is unavailable. No file changes or tests from the approved plan were attempted. "
    "When the store is available, run planning again and approve the new plan."
)
MISSING = "Plan approval expired or was not found. Re-run planning and approve the new plan."


class _Redis(FakeAsyncRedis):
    """Fails or damages the approved plan's read, or fails its save before (``write``) or after (``reply``) it landed."""

    def __init__(
        self,
        *,
        read: Exception | None = None,
        damage: dict[str, str] | None = None,
        write: Exception | None = None,
        reply: Exception | None = None,
    ) -> None:
        super().__init__()
        self.read, self.damage, self.write, self.reply = read, damage, write, reply

    async def hset(self, key, mapping):
        if self.write is not None:
            raise self.write
        stored = await super().hset(key, mapping)
        if self.reply is not None:
            raise self.reply
        return stored

    async def hgetall(self, key):
        if self.read is not None:
            raise self.read
        row = await super().hgetall(key)
        return {**row, **(self.damage or {})} if row else row


async def _prompt(adapter, outbound, session_id, request_id):
    """One approved Agent turn: its response and the updates it sent."""
    sent, asked = len(outbound.notifications), len(outbound.requests)
    params = {"sessionId": session_id, "prompt": [{"type": "text", "text": "Change small.py"}]}
    turn = asyncio.create_task(_rpc(adapter, {"jsonrpc": "2.0", "id": request_id, "method": "session/prompt", "params": params}))
    async with asyncio.timeout(10):
        while len(outbound.requests) == asked and not turn.done():
            await asyncio.sleep(0.01)
        if len(outbound.requests) > asked:
            outbound.respond(outbound.requests[-1]["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})
        response = await turn
    return response, [n["params"]["update"] for n in outbound.notifications[sent:] if n["method"] == "session/update"]


async def _drive(tmp_path, monkeypatch, client, *, applied=False):
    """An approved turn with ``client``'s fault; unless it still ``applied``, then one with the store healthy again."""
    runtime = RedisRuntime(pool=_Pool().checked, client=client.checked, owner=RedisLoopOwner(name="p726-owner"))
    monkeypatch.setattr(drive_module, "InMemoryAgentStateStore", runtime.sync_state_store)
    workspace, trace = tmp_path / "workspace", tmp_path / "trace.ndjson"
    workspace.mkdir()
    runner, outbound = _RealRunner(_SamePlan("WRITE small.py\nX = 1\nTEST pytest -q\n")), _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=workspace, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    try:
        configure_debug_trace(enabled=True, log_path=trace, minimum_level=DiagnosticLevel.WARNING)
        new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(workspace), "mcpServers": []}}
        session_id = (await _rpc(adapter, new))["result"]["sessionId"]
        response, updates = await _prompt(adapter, outbound, session_id, 2)
        # a stop applied nothing, staged nothing and ran no TEST
        assert [file.name for file in workspace.iterdir()] == ["small.py"] * applied and runner.commands == [["pytest", "-q"]] * applied
        traced = trace.read_text(encoding="utf-8")
        client.read = client.damage = client.write = client.reply = None
        if not applied:
            again, _ = await _prompt(adapter, outbound, session_id, 3)
            assert again["result"]["_meta"] == {"runStopReason": None, "outcome": "completed"}  # the session plans and applies again
    finally:
        reset_debug_trace_context()
        runtime.close(timeout=5.0)
    assert (workspace / "small.py").read_text(encoding="utf-8").strip() == "X = 1"
    assert MARK not in json.dumps([response, updates]) and MARK not in traced
    return response, updates, [json.loads(line)["data"] for line in traced.splitlines()]


def _assert_stopped(response, updates, code, text):
    assert response["result"] == {"stopReason": "end_turn", "_meta": {"runStopReason": code, "outcome": "failed"}}
    assert [len(u["entries"]) for u in updates if u["sessionUpdate"] == "plan"][-1] == 0  # the pending plan is cleared
    assert [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"][-1].strip() == text


@pytest.mark.parametrize(
    "error",
    [
        redis_errors.ResponseError,  # WRONGTYPE
        redis_errors.NoPermissionError,
        redis_errors.MasterDownError,
        redis_errors.ReadOnlyError,
        redis_errors.InvalidResponse,
    ],
)
async def test_any_other_redis_error_is_the_unavailable_store_stop(error, tmp_path, monkeypatch):
    response, updates, traced = await _drive(tmp_path, monkeypatch, _Redis(read=error(MARK)))

    _assert_stopped(response, updates, "PLAN_STORE_UNAVAILABLE", UNAVAILABLE)
    assert {"error_type": error.__name__} in traced


@pytest.mark.parametrize(
    ("damage", "error_type"),
    [
        ({"created_at_ms": MARK}, "ValueError"),
        ({"execution_mode": MARK}, "ValueError"),
        ({"cost_usd": MARK}, "InvalidOperation"),
        ({"gateway_request_ids": MARK}, "JSONDecodeError"),
        ({"gateway_request_ids": "5"}, "TypeError"),
        ({"gateway_request_ids": "[" * 200_000}, "RecursionError"),
        ({"context_digest": MARK}, "ValidationError"),
        ({"workspace_root": MARK + chr(0)}, "ValidationError"),  # on POSIX, resolving it raises after the load
    ],
    ids=["number", "mode", "cost", "json", "json-type", "json-depth", "digest", "workspace-nul"],
)
async def test_a_damaged_stored_plan_is_the_missing_plan_stop(damage, error_type, tmp_path, monkeypatch):
    response, updates, traced = await _drive(tmp_path, monkeypatch, _Redis(damage=damage))

    _assert_stopped(response, updates, "PLAN_NOT_FOUND_OR_EXPIRED", MISSING)
    assert {"operation": "decode", "error_type": error_type} in traced


async def test_a_reply_that_is_not_utf_8_is_the_missing_plan_stop(tmp_path, monkeypatch):
    """The production client decodes replies itself, so the damage surfaces from the read, not from the record."""
    error = UnicodeDecodeError("utf-8", MARK.encode() + b"\xff", len(MARK), len(MARK) + 1, "invalid start byte")

    response, updates, traced = await _drive(tmp_path, monkeypatch, _Redis(read=error))

    _assert_stopped(response, updates, "PLAN_NOT_FOUND_OR_EXPIRED", MISSING)
    assert {"operation": "decode", "error_type": "UnicodeDecodeError"} in traced


async def test_a_plan_that_could_not_be_saved_records_why(tmp_path, monkeypatch):
    """The turn still asks (the save may have landed); the stop's cause is in the trace, not only "not found"."""
    response, updates, traced = await _drive(tmp_path, monkeypatch, _Redis(write=redis_errors.ConnectionError(MARK)))

    _assert_stopped(response, updates, "PLAN_NOT_FOUND_OR_EXPIRED", MISSING)
    assert {"operation": "save", "error_type": "ConnectionError", "outcome": "persistence_partial"} in traced


async def test_a_saved_plan_whose_reply_was_lost_still_applies(tmp_path, monkeypatch):
    """Why the uncertain save still asks: main completes this turn, and so must this."""
    client = _Redis(reply=redis_errors.ConnectionError(MARK))

    response, _, traced = await _drive(tmp_path, monkeypatch, client, applied=True)

    assert response["result"]["_meta"] == {"runStopReason": None, "outcome": "completed"}
    assert len(client.hsets) == 1  # the one uncertain write, never sent again
    assert {"operation": "save", "error_type": "ConnectionError", "outcome": "persistence_partial"} in traced
