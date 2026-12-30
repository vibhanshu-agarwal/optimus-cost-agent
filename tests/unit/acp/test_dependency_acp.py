"""Plan 12.17 Task 4 (CP2, Fable 5): dependency evidence through ordinary ACP with the real adapter, runner, plan store, memory
turn and dependency service over the loopback Gateway. The adapter attaches the turn, the plan is bound at dispatch, the host holds
the binding for the permission call, and the approved run verifies the receipt offline: a change while permission is pending
refuses, an unchanged workspace applies, and a record stripped of its version and dependency fields refuses."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from tests.unit.acp.test_context_engine_admission import make_attachment, new_session, prompt_request, rpc, session_of
from tests.unit.context import test_memory_tools_and_turns as mt
from tests.unit.context.test_dependency_service import APP, World, controls, dep, pom, world
from tests.unit.context.test_dependency_turn import service

PLAN = "WRITE pkg/b.py\nVALUE = 2\n"  # a new file: an overwrite after a DEPS turn needs the file read again (#258)


@pytest.fixture
def online() -> Iterator[World]:
    yield from world(controls())


@pytest.fixture
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    (workspace / "pkg").mkdir(parents=True)
    (workspace / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    (workspace / "pom.xml").write_bytes(APP)
    return workspace


class _Run:
    def __init__(self, online: World, root: Path, replies: list[str]) -> None:
        self.online, self.root = online, root
        self.gateway = mt._Gateway(replies)
        self.store = InMemoryAgentStateStore()
        self.service = service(online, root)
        self.runner = AgentRunner(gateway_client=self.gateway, model="m", state_store=self.store, dependency_verifier=self.service.verify)
        self.outbound = RecordingOutboundChannel()
        self.adapter = AcpDuplexAdapter(
            runner=self.runner,
            workspace_root=root,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=self.outbound,
            context_attachment=make_attachment(),
            memory_factory=lambda workspace: mt._session(workspace, mt._Storage()),
            dependency_service=self.service,
        )

    async def turn(self, text: str, *, while_pending: Any = None, then: str | None = None) -> dict[str, Any]:
        session_id = await new_session(self.adapter, self.root)
        task = asyncio.create_task(rpc(self.adapter, prompt_request(session_id, text, "p1")))
        permission = await asyncio.wait_for(self.outbound.wait_for_request("session/request_permission"), timeout=10)
        if while_pending is not None:
            while_pending(self)
        self.outbound.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})
        self.response = await asyncio.wait_for(task, timeout=10)
        self.session = session_of(self.adapter, session_id)
        if then is not None:  # a command in the same session, after the turn
            self.outbound.notifications.clear()
            await rpc(self.adapter, prompt_request(session_id, then, "p2"))
        return self.response

    def texts(self) -> str:
        updates = [n["params"]["update"] for n in self.outbound.notifications if n["method"] == "session/update"]
        return "\n".join(u["content"]["text"] for u in updates if u.get("sessionUpdate") == "agent_message_chunk")

    def records(self) -> list[Any]:
        return list(self.store._plans.values())  # noqa: SLF001

    def written(self) -> bool:
        new = self.root / "pkg" / "b.py"
        return new.is_file() and new.read_text(encoding="utf-8") == "VALUE = 2\n"


def test_an_unchanged_workspace_applies_the_bound_plan_through_ordinary_acp(online: World, root: Path) -> None:
    run = _Run(online, root, ["DEPS: why org.x:a", PLAN])
    asyncio.run(run.turn("Bump org.x:a and set VALUE", then="/why"))
    assert "**Dependency evidence**" in run.texts() and "sent in 1 model request(s): why " in run.texts()  # /why, body-free
    [record] = run.records()
    assert record.record_version == 6 and record.dependency_bound is True  # bound at dispatch through the adapter's own turn
    assert record.resolved_destination == "pkg/b.py"
    assert "DEPS: " in run.gateway.inputs[0] and "org.x:a:1" in run.gateway.inputs[1]
    assert run.written(), run.texts()
    assert len(run.gateway.inputs) == 2  # application made no model call


def test_the_host_notice_follows_the_plan_and_a_dependency_question_gets_the_automatic_section(online: World, root: Path) -> None:
    run = _Run(online, root, [PLAN])
    asyncio.run(run.turn("Which dependencies does the app have? Then set VALUE"))
    assert "deps.inventory: ok" in run.gateway.inputs[0] and "dep org.x:a:1 [compile]" in run.gateway.inputs[0]
    assert "Dependency evidence: static estimate from declared POMs" in run.texts() and run.written()
    [record] = run.records()
    assert record.dependency_bound is True


def test_a_build_file_change_while_permission_is_pending_refuses(online: World, root: Path) -> None:
    run = _Run(online, root, ["DEPS: why org.x:a", PLAN])
    changed = lambda r: (r.root / "pom.xml").write_bytes(pom("com.acme:app:1", deps=dep("org.x:a:2")))  # noqa: E731
    asyncio.run(run.turn("Bump org.x:a and set VALUE", while_pending=changed))
    assert not run.written() and "dependency.input_changed" in run.texts()
    assert run.response["result"]["stopReason"] == "end_turn"  # shown, never a hidden refusal


def test_a_stored_record_stripped_of_its_version_and_dependency_fields_refuses(online: World, root: Path) -> None:
    def strip(r: _Run) -> None:
        for key, record in list(r.store._plans.items()):  # noqa: SLF001 - a damaged store entry, as a reader would load it
            r.store._plans[key] = record.model_copy(update={"record_version": 1, "dependency_bound": None, "dependency_receipt": None})  # noqa: SLF001

    run = _Run(online, root, ["DEPS: why org.x:a", PLAN])
    asyncio.run(run.turn("Bump org.x:a and set VALUE", while_pending=strip))
    assert not run.written()


def _parented(gav: str, parent: str) -> bytes:
    return pom(gav, parent=parent).replace(b"</version></parent>", b"</version><relativePath>parent/pom.xml</relativePath></parent>", 1)


def _twins(root: Path) -> None:
    """Two modules whose `why` for an absent dependency renders identically, each computed from its own local parent."""
    (root / "pom.xml").write_bytes(pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"))
    for name in ("a", "b"):
        (root / name / "parent").mkdir(parents=True)
        (root / name / "pom.xml").write_bytes(_parented(f"com.acme:{name}:1", f"com.acme:p{name}:1"))
        (root / name / "parent" / "pom.xml").write_bytes(pom(f"com.acme:p{name}:1", packaging="pom"))


def test_identical_results_from_two_modules_bind_both_modules_inputs(online: World, root: Path) -> None:
    """Codex CP2 1: both results reach the model with their own selectors; a change to the second module's parent while
    permission is pending refuses, although its result rendered exactly like the first."""
    _twins(root)
    run = _Run(online, root, ["DEPS: why org.zzz:none module=a\nDEPS: why org.zzz:none module=b", PLAN])
    changed = lambda r: (r.root / "b" / "parent" / "pom.xml").write_bytes(pom("com.acme:pb:1", packaging="pom", props="<x>2</x>"))  # noqa: E731
    asyncio.run(run.turn("Bump org.x:a and set VALUE", while_pending=changed))
    assert run.gateway.inputs[1].count("deps.why: failed (not_in_estimate)") == 2  # the same text, sent twice
    assert not run.written() and "dependency.input_changed" in run.texts()


def test_a_lookup_as_the_first_tool_request_never_sends_a_local_only_name(online: World, root: Path) -> None:
    """Codex CP2 2: in a turn without dependency intent, the first `DEPS:` line is a lookup of a local module under a listed
    group; the workspace names are registered first and the name never reaches Central."""
    (root / "pom.xml").write_bytes(pom("com.acme:agg:1", packaging="pom", modules="<module>fork</module>"))
    (root / "fork").mkdir()
    (root / "fork" / "pom.xml").write_bytes(pom("org.x:fork:1"))
    run = _Run(online, root, ["DEPS: lookup org.x:fork", PLAN])
    asyncio.run(run.turn("Set VALUE in pkg/a.py"))
    assert "deps.lookup: failed" in run.gateway.inputs[1]
    assert not any("org/x/fork" in sent for sent in online.sent())


def _cancelled_while_held(run: _Run, prompt: str, entered: threading.Event, release: threading.Event, *, closing: bool = False) -> float:
    """Send the prompt, cancel the turn once something is held, and let go only when the turn has answered. Returns how long it took."""

    async def go() -> float:
        session_id = await new_session(run.adapter, run.root)
        task = asyncio.create_task(rpc(run.adapter, prompt_request(session_id, prompt, "p1")))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            began = time.monotonic()
            if closing:
                run.adapter._cancel_loop_work()  # noqa: SLF001 - what the server's teardown runs first
            else:
                await run.adapter.handle_client_notification({"method": "session/cancel", "params": {"sessionId": session_id}})
            run.response = await asyncio.wait_for(asyncio.shield(task), timeout=3)
            return time.monotonic() - began
        finally:
            release.set()
            task.cancel()  # nothing to a finished turn; one that never answered must not hold the test
            await asyncio.wait({task}, timeout=3)

    try:
        return asyncio.run(go())
    finally:
        for thread in threading.enumerate():  # the word to the Gateway goes out on its own thread: none outlives the test
            if thread.name == "dependency-cancel":
                thread.join(5)


OPENING = "Which dependencies does the app have? Then set VALUE"


def _hold_open(online: World) -> tuple[threading.Event, threading.Event, threading.Event]:
    """Keep back the Gateway's answer to an open: (the run is open there, let the answer go, the run was withdrawn there)."""
    entered, release, withdrawn = threading.Event(), threading.Event(), threading.Event()
    factory = online.client._post_factory  # noqa: SLF001

    def holding(settings: Any, **options: Any) -> Any:
        post = factory(settings, **options)

        def sent(raw: bytes, **kwargs: Any) -> Any:
            reply = post(raw, **kwargs)
            if b'"action":"open"' in raw:  # the Gateway has opened it; its answer is late
                entered.set()
                assert release.wait(5)
            if b'"action":"cancel"' in raw and reply[0] == 200:
                withdrawn.set()
            return reply

        return sent

    online.client._post_factory = holding  # type: ignore[method-assign]  # noqa: SLF001
    return entered, release, withdrawn


def test_a_cancel_during_the_automatic_open_ends_the_turn_at_once_and_asks_for_nothing(online: World, root: Path) -> None:
    """#859 through ACP: the turn does not wait for the open, no lookup follows it, and the late run is withdrawn at the Gateway."""
    run, (entered, release, withdrawn) = _Run(online, root, [PLAN]), _hold_open(online)
    assert _cancelled_while_held(run, OPENING, entered, release) < 3  # the open alone may take five
    assert run.response["result"]["stopReason"] == "cancelled" and run.gateway.inputs == [] and not run.written()
    assert withdrawn.wait(5) and online.sent() == []


def test_a_request_cancelled_on_its_own_during_the_open_still_withdraws_the_run(online: World, root: Path) -> None:
    """A host that cancels the request's task sends no session/cancel, and the turn never reaches planning's own clean-up."""
    run, (entered, release, withdrawn) = _Run(online, root, [PLAN]), _hold_open(online)

    async def go() -> None:
        session_id = await new_session(run.adapter, run.root)
        task = asyncio.create_task(rpc(run.adapter, prompt_request(session_id, OPENING, "p1")))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.wait({task}, timeout=3)
            assert task.done()
        finally:
            release.set()

    asyncio.run(go())
    assert withdrawn.wait(5) and online.sent() == [] and run.gateway.inputs == []


@pytest.mark.parametrize("closing", [False, True], ids=["session/cancel", "the server closes"])
def test_a_cancel_during_a_requested_lookup_lets_no_further_request_leave(online: World, root: Path, closing: bool) -> None:
    """The cancel reaches the turn's run itself: the read in flight is discarded and the walk it belongs to stops there."""
    run, entered, release = _Run(online, root, ["DEPS: why org.x:lib", PLAN]), threading.Event(), threading.Event()
    exchange = online.transport.exchange

    def held(destination: Any, *, deadline: float) -> Any:
        if not entered.is_set():
            entered.set()
            threading.Timer(0.5, release.set).start()  # the read ends on its own, after the cancel
            assert release.wait(5)
        return exchange(destination, deadline=deadline)

    online.transport.exchange = held  # type: ignore[method-assign]
    _cancelled_while_held(run, "Bump org.x:a and set VALUE", entered, release, closing=closing)
    assert run.response["result"]["stopReason"] == "cancelled" and len(run.gateway.inputs) == 1 and not run.written()
    assert len({url.removesuffix(".sha1") for url in online.sent()}) == 1, online.sent()  # the POM in flight, and at most its checksum
