"""Plan 12.10 Task 4: how the ACP host wires one session's context index. The session and the client channel are test doubles; the adapter, its
turn handling and its retention are real. What the index itself does is proved in tests/unit/context and tests/integration/context."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from optimus.acp import spec
from optimus.acp.server import NdjsonOutboundChannel
from optimus.acp.session_retention import RetirementReason, RetirementStatus, SessionCloseResult
from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
from optimus.context.memory_session import GroundingReport
from optimus.mcp.client_disposition import ClientMcpSessionState
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_context_engine_admission import Runner, make_attachment, new_session, prompt_request, rpc
from tests.unit.acp.test_debug_trace_call_sites import _Writer


class FakeTurn:
    def __init__(self, session: FakeSession, cancelled: Any) -> None:
        self.session = session
        self.cancelled = cancelled
        self.on_tool: Any = None
        self.read_buffer: Any = None

    def status(self) -> str:
        return self.session.state

    def ground(self, text: str, *, plan: bool = False) -> GroundingReport:
        self.session.grounded.append(text)
        return self.session.report


class FakeSession:
    def __init__(self) -> None:
        self.state = "Context index: building, 1 of 9 eligible files. Credential-like path exclusions: not measured."
        self.report = GroundingReport()
        self.started = 0
        self.stopped = 0
        self.turns: list[FakeTurn] = []
        self.grounded: list[str] = []

    def start(self) -> None:
        self.started += 1

    def stop(self) -> None:
        self.stopped += 1

    def turn(self, *, cancelled: Any) -> FakeTurn:
        self.turns.append(FakeTurn(self, cancelled))
        return self.turns[-1]


class MemoryRunner(Runner):
    """Does, on the same worker thread the real runner uses, whatever the test gives it."""

    def __init__(self, during: Any = None) -> None:
        super().__init__()
        self.during = during
        self.packers: list[Any] = []

    def run(self, request: Any, **kwargs: Any) -> Any:
        self.packers.append(kwargs.get("context_packer"))
        if self.during is not None:
            self.during(kwargs["context_packer"].memory)
        return super().run(request, **kwargs)


def _adapter(
    tmp_path: Path, factory: Any, *, runner: MemoryRunner | None = None, attached: bool = True
) -> tuple[AcpDuplexAdapter, RecordingOutboundChannel]:
    outbound = RecordingOutboundChannel()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner or MemoryRunner()),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
        context_attachment=make_attachment() if attached else None,
        memory_factory=factory,
    )
    return adapter, outbound


async def _initialize(adapter: AcpDuplexAdapter, capabilities: Any) -> None:
    params = {"protocolVersion": 1, **({} if capabilities is None else {"clientCapabilities": capabilities})}
    assert "result" in await rpc(adapter, {"jsonrpc": "2.0", "id": "i", "method": "initialize", "params": params})


async def _chat(adapter: AcpDuplexAdapter, session_id: str, request_id: str, text: str = "hello") -> dict[str, Any]:
    return await rpc(adapter, prompt_request(session_id, text, request_id))


def _updates(outbound: RecordingOutboundChannel) -> list[dict[str, Any]]:
    return [note["params"]["update"] for note in outbound.notifications if note["method"] == "session/update"]


def _texts(outbound: RecordingOutboundChannel) -> list[str]:
    return [update["content"]["text"] for update in _updates(outbound) if update.get("sessionUpdate") == "agent_message_chunk"]


def test_a_new_session_starts_its_index_for_its_own_workspace(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        opened: list[Path] = []

        def factory(workspace: Path) -> FakeSession:
            opened.append(workspace)
            return session

        adapter, _outbound = _adapter(tmp_path, factory)
        await new_session(adapter, tmp_path, mode="chat")
        assert opened == [tmp_path] and session.started == 1

    asyncio.run(scenario())


def test_without_the_attached_context_no_index_is_opened(tmp_path: Path) -> None:
    """The index needs the attached path's budget and estimator, so the factory is never even called without them."""

    async def scenario() -> None:
        def factory(workspace: Path) -> None:
            raise AssertionError("opened without an attachment")

        adapter, _outbound = _adapter(tmp_path, factory, attached=False)
        await new_session(adapter, tmp_path, mode="chat")

    asyncio.run(scenario())


def test_a_turn_reaches_the_runner_with_its_index_and_cancel(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        runner = MemoryRunner()
        adapter, _outbound = _adapter(tmp_path, lambda workspace: session, runner=runner)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        assert runner.packers[0].memory is session.turns[0]
        assert session.turns[0].cancelled() is False

    asyncio.run(scenario())


def test_the_status_line_shows_only_when_the_state_changes(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        session.state = (
            "Context index: building, nothing published yet. This turn uses today's context. Credential-like path exclusions: not measured."
        )
        adapter, outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        session.state = "Context index: building, 1 of 9 eligible files. Credential-like path exclusions: not measured."  # found in real Zed: the first line kept saying today's context was in use
        await _chat(adapter, session_id, "p2")
        session.state = "Context index: building, 5 of 9 eligible files. Credential-like path exclusions: not measured."
        await _chat(adapter, session_id, "p3")  # the same state with newer counts
        session.state = "Context index: ready, 9 of 9 eligible files. Excluded by file policy: 0 paths contain a credential-like name."
        await _chat(adapter, session_id, "p4")
        shown = [text for text in _texts(outbound) if text.startswith("Context index")]
        assert shown == [
            "Context index: building, nothing published yet. This turn uses today's context. Credential-like path exclusions: not measured.\n\n",
            "Context index: building, 1 of 9 eligible files. Credential-like path exclusions: not measured.\n\n",
            "Context index: ready, 9 of 9 eligible files. Excluded by file policy: 0 paths contain a credential-like name.\n\n",
        ]

    asyncio.run(scenario())


class _Blocked(FakeSession):
    """Its turn, or that turn's status, does not return until released."""

    def __init__(self, where: str) -> None:
        super().__init__()
        self.where = where
        self.release = threading.Event()
        self.calls = 0

    def turn(self, *, cancelled: Any) -> FakeTurn:
        self.calls += 1
        if self.where == "turn":
            assert self.release.wait(30)
        made = super().turn(cancelled=cancelled)
        if self.where == "status":
            made.status = lambda: (self.release.wait(30), self.state)[1]  # type: ignore[method-assign]
        return made


@pytest.mark.parametrize("where", ["turn", "status"])
def test_a_blocked_index_never_holds_a_turn_and_its_late_answer_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Two real prompts hung for 150 s with no line at all, and nothing bounded this wait."""
    monkeypatch.setattr(spec, "MEMORY_PREPARE_SECONDS", 0.05)

    async def scenario() -> None:
        session = _Blocked(where)
        runner = MemoryRunner()
        adapter, outbound = _adapter(tmp_path, lambda workspace: session, runner=runner)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        try:
            assert (await asyncio.wait_for(_chat(adapter, session_id, "p1"), 10))["result"]["stopReason"] == "end_turn"
            assert runner.packers[0].memory is None  # today's context
            assert (await asyncio.wait_for(_chat(adapter, session_id, "p2"), 10))["result"]["stopReason"] == "end_turn"
            assert session.calls == 1 and runner.packers[1].memory is None  # no second call while the first is out
        finally:
            session.release.set()
        await adapter._sessions.get(session_id).memory_probe
        session.where = ""
        await _chat(adapter, session_id, "p3")
        assert session.calls == 2 and runner.packers[2].memory is session.turns[-1]
        assert [text for text in _texts(outbound) if text.startswith("Context index")] == [
            spec.INDEX_NOT_ANSWERING_NOTICE + "\n\n",
            "Context index: building, 1 of 9 eligible files. Credential-like path exclusions: not measured.\n\n",
        ]

    asyncio.run(scenario())


def test_an_index_that_fails_while_preparing_never_fails_a_turn(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    class Failing(FakeSession):
        def turn(self, *, cancelled: Any) -> FakeTurn:
            raise RuntimeError("a native model has no error contract")

    async def scenario() -> None:
        runner = MemoryRunner()
        adapter, outbound = _adapter(tmp_path, lambda workspace: Failing(), runner=runner)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        assert (await _chat(adapter, session_id, "p1"))["result"]["stopReason"] == "end_turn"
        assert runner.packers[0].memory is None
        assert spec.INDEX_NOT_ANSWERING_NOTICE + "\n\n" in _texts(outbound)
        assert "RuntimeError" in caplog.text

    asyncio.run(scenario())


def test_a_cancel_while_waiting_on_the_index_still_closes_the_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The wait is inside the turn's cleanup: a turn cancelled here still finalizes its settlement, which closes its coverage epoch."""
    monkeypatch.setattr(spec, "MEMORY_PREPARE_SECONDS", 30)

    async def scenario() -> None:
        session = _Blocked("turn")
        adapter, _outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        settlement = adapter._sessions.get(session_id).cost_settlement
        finalized: list[str] = []
        finalize = settlement.finalize_turn
        monkeypatch.setattr(settlement, "finalize_turn", lambda run_id: (finalized.append(run_id), finalize(run_id))[1])
        waiting = asyncio.create_task(_chat(adapter, session_id, "p1"))
        try:
            while session.calls == 0:
                await asyncio.sleep(0.01)
            waiting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await waiting
            assert session_id not in adapter._active_turns and len(finalized) == 1
        finally:
            session.release.set()

    asyncio.run(scenario())


def test_a_tool_gets_a_started_card_and_its_ending_on_one_id(tmp_path: Path) -> None:
    def during(memory: Any) -> None:
        memory.on_tool("tool-one", "started", "SEARCH", "first_function", "")
        memory.on_tool("tool-one", "completed", "SEARCH", "first_function", "3 lines in 4 ms")

    async def scenario() -> None:
        adapter, outbound = _adapter(tmp_path, lambda workspace: FakeSession(), runner=MemoryRunner(during))
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        await asyncio.sleep(0)
        updates = _updates(outbound)
        started = next(update for update in updates if update.get("sessionUpdate") == "tool_call" and update["title"].startswith("SEARCH"))
        ended = next(
            update
            for update in updates
            if update.get("sessionUpdate") == "tool_call_update" and update["toolCallId"] == started["toolCallId"]
        )
        assert started["toolCallId"] == "tool-one"  # the id its telemetry carries
        assert started["title"] == "SEARCH first\\_function" and started["status"] == "in_progress" and started["kind"] == "search"
        assert ended["status"] == "completed" and "3 lines in 4 ms" in str(ended["content"])

    asyncio.run(scenario())


@pytest.mark.parametrize(("tool", "kind"), [("SEARCH", "search"), ("OUTLINE", "read"), ("SYMBOLS", "search"), ("LIST", "read")])
def test_every_tool_has_a_kind_the_client_knows(tmp_path: Path, tool: str, kind: str) -> None:
    def during(memory: Any) -> None:
        memory.on_tool("tool-one", "started", tool, "x", "")
        memory.on_tool("tool-one", "completed", tool, "x", "1 line")

    async def scenario() -> None:
        adapter, outbound = _adapter(tmp_path, lambda workspace: FakeSession(), runner=MemoryRunner(during))
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        await asyncio.sleep(0)
        assert next(update for update in _updates(outbound) if update.get("title", "").startswith(tool))["kind"] == kind

    asyncio.run(scenario())


def test_a_reply_citing_what_is_not_there_gets_a_card(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        session.report = GroundingReport(unresolved=("gone.py", "www.evil.example/x.md"))
        adapter, outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        card = next(update for update in _updates(outbound) if update.get("title") == "grounding_check")
        text = card["content"][0]["content"]["text"]
        # The names come from the model's answer, so they are escaped where shown (#591): no address a client auto-links.
        assert "gone\\.py" in text and "www." not in text
        assert session.grounded == ["Answer 1."]

    asyncio.run(scenario())


def test_a_reply_with_nothing_to_report_gets_no_card(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        adapter, outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        assert session.grounded == ["Answer 1."]
        assert not any(update.get("title") == "grounding_check" for update in _updates(outbound))

    asyncio.run(scenario())


def test_grounding_that_fails_never_fails_the_turn(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()

        def broken(text: str) -> GroundingReport:
            raise RuntimeError("the check broke")

        real_turn = session.turn

        def turn(*, cancelled: Any) -> FakeTurn:
            made = real_turn(cancelled=cancelled)
            made.ground = broken  # type: ignore[method-assign]
            return made

        session.turn = turn  # type: ignore[method-assign]
        adapter, outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        assert (await _chat(adapter, session_id, "p1"))["result"]["stopReason"] == "end_turn"
        assert "Answer 1." in "".join(_texts(outbound))

    asyncio.run(scenario())


def test_removing_a_session_pauses_its_index(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        adapter, _outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        assert session.stopped == 0
        adapter.retention.request_retire(session_id, reason=RetirementReason.EXPLICIT_REMOVE)
        await adapter.retention.wait_retired(session_id)
        assert session.stopped >= 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "capabilities", [None, {}, {"fs": {}}, {"fs": {"readTextFile": False}}, {"fs": {"readTextFile": "true"}}, {"fs": True}, "fs"]
)
def test_a_client_that_did_not_advertise_reading_is_never_asked(tmp_path: Path, capabilities: Any) -> None:
    async def scenario() -> None:
        session = FakeSession()
        adapter, outbound = _adapter(tmp_path, lambda workspace: session)
        await _initialize(adapter, capabilities)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        assert session.turns[0].read_buffer is None
        assert not any(request["method"] == "fs/read_text_file" for request in outbound.requests)

    asyncio.run(scenario())


def _reader_scenario(tmp_path: Path, answer: Any, *, seconds: float = 5.0) -> tuple[list[Any], list[dict[str, Any]]]:
    results: list[Any] = []
    seen: list[dict[str, Any]] = []

    def during(memory: Any) -> None:
        results.append(memory.read_buffer(str(tmp_path / "a.py")))

    async def scenario() -> None:
        adapter, outbound = _adapter(tmp_path, lambda workspace: FakeSession(), runner=MemoryRunner(during))
        await _initialize(adapter, {"fs": {"readTextFile": True}})
        session_id = await new_session(adapter, tmp_path, mode="chat")
        prompt = asyncio.create_task(_chat(adapter, session_id, "p1"))
        request = await asyncio.wait_for(outbound.wait_for_request("fs/read_text_file"), timeout=5)
        seen.append(request)
        answer(outbound, request)
        assert (await asyncio.wait_for(prompt, timeout=5))["result"]["stopReason"] == "end_turn"

    original = spec.BUFFER_READ_SECONDS
    spec.BUFFER_READ_SECONDS = seconds
    try:
        asyncio.run(scenario())
    finally:
        spec.BUFFER_READ_SECONDS = original
    return results, seen


def test_a_client_that_advertised_it_is_asked_for_that_file_in_that_session(tmp_path: Path) -> None:
    results, seen = _reader_scenario(tmp_path, lambda outbound, request: outbound.respond(request["id"], {"content": "unsaved text"}))
    assert results == ["unsaved text"]
    assert seen[0]["params"]["path"] == str(tmp_path / "a.py") and isinstance(seen[0]["params"]["sessionId"], str)


@pytest.mark.parametrize("reply", [{}, {"content": 3}, {"content": None}, "text"])
def test_a_malformed_reply_means_disk(tmp_path: Path, reply: Any) -> None:
    results, _seen = _reader_scenario(tmp_path, lambda outbound, request: outbound.respond(request["id"], reply))
    assert results == [None]


def test_a_refusal_means_disk_and_the_turn_goes_on(tmp_path: Path) -> None:
    results, _seen = _reader_scenario(
        tmp_path, lambda outbound, request: outbound._futures[request["id"]].set_exception(RuntimeError("refused"))
    )
    assert results == [None]


def test_an_editor_that_never_answers_costs_one_wait_and_means_disk(tmp_path: Path) -> None:
    results, _seen = _reader_scenario(tmp_path, lambda outbound, request: None, seconds=0.05)
    assert results == [None]


def test_a_session_whose_cleanup_fails_still_stops_indexing(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        adapter, _outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        spec_session = adapter._sessions.get(session_id)

        async def fails(*_args: Any, **_kwargs: Any) -> Any:
            return SessionCloseResult(("CONTROLLED",), True)

        adapter.retention._close_session = fails
        adapter.retention.request_retire(session_id, reason=RetirementReason.EXPLICIT_REMOVE)
        result = await adapter.retention.wait_retired(session_id)
        assert result.status is RetirementStatus.QUARANTINED and spec_session is not None
        assert session.stopped == 1, "a quarantined session kept indexing"
        adapter.retention._entries.clear()

    asyncio.run(scenario())


def test_a_cancel_ends_the_wait_for_the_editor_at_once_and_takes_back_the_request(tmp_path: Path) -> None:
    results: list[Any] = []
    waited: list[float] = []

    def during(memory: Any) -> None:
        started = time.monotonic()
        results.append(memory.read_buffer(str(tmp_path / "a.py")))
        waited.append(time.monotonic() - started)

    async def scenario() -> None:
        adapter, outbound = _adapter(tmp_path, lambda workspace: FakeSession(), runner=MemoryRunner(during))
        await _initialize(adapter, {"fs": {"readTextFile": True}})
        session_id = await new_session(adapter, tmp_path, mode="chat")
        prompt = asyncio.create_task(_chat(adapter, session_id, "p1"))
        request = await asyncio.wait_for(outbound.wait_for_request("fs/read_text_file"), timeout=5)
        await adapter.handle_client_notification({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
        await asyncio.wait_for(prompt, timeout=5)
        await asyncio.sleep(0)
        assert outbound._futures[request["id"]].cancelled(), "the request is still waiting for a reply nobody wants"

    asyncio.run(scenario())
    assert results == [None] and waited[0] < 1.5


def test_a_session_removed_synchronously_with_failing_cleanup_still_stops_indexing(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = FakeSession()
        adapter, _outbound = _adapter(tmp_path, lambda workspace: session)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        spec_session = adapter._sessions.get(session_id)
        assert spec_session is not None
        spec_session.client_mcp_state = ClientMcpSessionState(session_id)
        spec_session.client_mcp_state.register_close_hook(lambda: (_ for _ in ()).throw(OSError("controlled")))
        with contextlib.suppress(OSError):
            adapter.retention.remove_sync(session_id)
        assert session.stopped == 1, "a quarantined session kept indexing"
        adapter.retention._entries.clear()

    asyncio.run(scenario())


def _on_the_real_channel(tmp_path: Path, step: Any) -> None:
    async def scenario() -> None:
        channel = NdjsonOutboundChannel(_Writer())
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(MemoryRunner()),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=channel,
            context_attachment=make_attachment(),
        )
        halted = [False]
        read = adapter._buffer_reader("session-1", asyncio.get_running_loop(), lambda: halted[0])
        task = asyncio.create_task(asyncio.to_thread(read, "C:/x/a.py"))
        while not channel._futures:
            await asyncio.sleep(0.001)
        request_id = next(iter(channel._futures))
        await step(channel, request_id, halted, task)

    asyncio.run(scenario())


def test_the_real_channel_answers_the_reader(tmp_path: Path) -> None:
    async def step(channel: Any, request_id: Any, _halted: Any, task: Any) -> None:
        channel.deliver_client_response({"id": request_id, "result": {"content": "unsaved"}})
        assert await task == "unsaved" and channel._futures == {}

    _on_the_real_channel(tmp_path, step)


def test_the_real_channels_error_means_disk(tmp_path: Path) -> None:
    async def step(channel: Any, request_id: Any, _halted: Any, task: Any) -> None:
        channel.deliver_client_response({"id": request_id, "error": {"code": -32000, "message": "no such file"}})
        assert await task is None and channel._futures == {}

    _on_the_real_channel(tmp_path, step)


def test_on_the_real_channel_a_cancel_clears_the_request_and_a_late_reply_finds_nothing(tmp_path: Path) -> None:
    async def step(channel: Any, request_id: Any, halted: Any, task: Any) -> None:
        halted[0] = True
        assert await task is None
        for _ in range(100):
            if not channel._futures:
                break
            await asyncio.sleep(0.001)
        assert channel._futures == {}
        channel.deliver_client_response({"id": request_id, "result": {"content": "late"}})

    _on_the_real_channel(tmp_path, step)


def test_a_launch_that_could_not_use_its_index_says_why_once_a_session(tmp_path: Path) -> None:
    async def scenario() -> None:
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(MemoryRunner()),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            context_attachment=make_attachment(),
            memory_notice="Context index: set up, but not approved.",
        )
        session_id = await new_session(adapter, tmp_path, mode="chat")
        assert (await _chat(adapter, session_id, "p1"))["result"]["stopReason"] == "end_turn"
        await _chat(adapter, session_id, "p2")
        assert [text for text in _texts(outbound) if text.startswith("Context index")] == ["Context index: set up, but not approved.\n\n"]
        second = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, second, "p3")
        assert len([text for text in _texts(outbound) if text.startswith("Context index")]) == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("indexed", [False, True])
def test_a_launch_that_could_not_use_its_memory_store_says_why_once_a_session(tmp_path: Path, indexed: bool) -> None:
    """#726 site 7: whether or not the index is in use, and without hiding the index's own line."""

    async def scenario() -> None:
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(MemoryRunner()),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            context_attachment=make_attachment(),
            memory_factory=(lambda workspace: None) if indexed else None,
            memory_notice=None if indexed else "Context index: off.",
            memory_store_notice="Memory: off.",
        )
        for count in (1, 2):
            session_id = await new_session(adapter, tmp_path, mode="chat")
            for request in ("a", "b"):
                assert (await _chat(adapter, session_id, f"p{count}{request}"))["result"]["stopReason"] == "end_turn"
            texts = _texts(outbound)
            assert len([text for text in texts if text == "Memory: off.\n\n"]) == count
            assert len([text for text in texts if text.startswith("Context index")]) == count

    asyncio.run(scenario())


def test_a_workspace_that_could_not_be_registered_says_so(tmp_path: Path) -> None:
    async def scenario() -> None:
        adapter, outbound = _adapter(tmp_path, lambda workspace: None)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        assert (await _chat(adapter, session_id, "p1"))["result"]["stopReason"] == "end_turn"
        assert any("could not be registered" in text for text in _texts(outbound))

    asyncio.run(scenario())


def test_a_machine_that_never_opted_in_sees_nothing(tmp_path: Path) -> None:
    async def scenario() -> None:
        adapter, outbound = _adapter(tmp_path, None)
        session_id = await new_session(adapter, tmp_path, mode="chat")
        await _chat(adapter, session_id, "p1")
        assert not any("Context index" in text for text in _texts(outbound))

    asyncio.run(scenario())
