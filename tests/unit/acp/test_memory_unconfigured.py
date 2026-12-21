"""Memory commands must not reach admission when no store is configured (#762)."""

import asyncio
from pathlib import Path

import pytest

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_context_engine_admission import Runner, make_attachment, new_session, prompt_request, rpc
from tests.unit.acp.test_memory_commands import _texts, _updates


@pytest.mark.parametrize("text", ["/remember Use tabs.", "/memory", "/forget m-0123456789abcdef@1", "/welcome", "/remember"])
def test_unconfigured_memory_command_is_local(tmp_path: Path, text: str) -> None:
    async def scenario() -> None:
        runner = Runner()
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(runner),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            context_attachment=make_attachment(),
        )
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await adapter.after_response("session/new", {"result": {"sessionId": session_id}})
        advertised = [u for u in _updates(outbound) if u["sessionUpdate"] == "available_commands_update"]
        assert {c["name"] for c in advertised[-1]["availableCommands"]} == {"why"}
        response = await rpc(adapter, prompt_request(session_id, text, "p-1"))
        assert response["result"]["stopReason"] == "end_turn"
        assert "not set up" in _texts(outbound)[-1].lower()
        assert "or unavailable" in _texts(outbound)[-1].lower()
        assert "optimus-trust memory-setup --store" in _texts(outbound)[-1]
        assert runner.requests == []
        assert not outbound.requests

    asyncio.run(scenario())


def test_a_memory_command_gives_the_launchs_own_reason_when_it_has_one(tmp_path: Path) -> None:
    async def scenario() -> None:
        runner = Runner()
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(runner),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            context_attachment=make_attachment(),
            memory_store_notice="Memory: unavailable (the container is stopped).",
        )
        session_id = await new_session(adapter, tmp_path, mode="chat")
        response = await rpc(adapter, prompt_request(session_id, "/memory", "p-1"))
        assert response["result"]["stopReason"] == "end_turn" and runner.requests == []
        assert [text.strip() for text in _texts(outbound)] == ["Memory: unavailable (the container is stopped)."]

    asyncio.run(scenario())


def test_memory_factory_without_context_does_not_claim_store_is_unconfigured(tmp_path: Path) -> None:
    async def scenario() -> None:
        runner = Runner()
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(runner),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            memory_extractor_factory=lambda *_args, **_kwargs: None,
        )
        session_id = await new_session(adapter, tmp_path, mode="chat")
        response = await rpc(adapter, prompt_request(session_id, "/memory", "p-1"))
        assert response["result"]["stopReason"] == "end_turn"
        assert "unavailable" in _texts(outbound)[-1].lower()
        assert "not set up" not in _texts(outbound)[-1].lower()
        assert runner.requests == []

    asyncio.run(scenario())


def test_unconfigured_attached_command_is_local_but_near_miss_is_not(tmp_path: Path) -> None:
    async def scenario() -> None:
        runner = Runner()
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(runner),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            context_attachment=make_attachment(),
        )
        session_id = await new_session(adapter, tmp_path, mode="chat")
        attached = prompt_request(session_id, "/remember Use tabs.", "p-1")
        attached["params"]["prompt"].append({"type": "resource_link", "uri": "file:///notes.md", "name": "notes.md"})
        assert (await rpc(adapter, attached))["result"]["stopReason"] == "end_turn"
        assert "not set up" in _texts(outbound)[-1].lower()
        assert "or unavailable" in _texts(outbound)[-1].lower()
        assert runner.requests == []
        assert (await rpc(adapter, prompt_request(session_id, "Please /remember Use tabs.", "p-2")))["result"]["stopReason"] == "end_turn"
        assert len(runner.requests) == 1
        assert (await rpc(adapter, prompt_request(session_id, "/remembering x", "p-3")))["result"]["stopReason"] == "end_turn"
        assert len(runner.requests) == 2

    asyncio.run(scenario())
