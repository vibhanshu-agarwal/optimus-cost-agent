"""Plan 12.17 Task 5: the `/deps` command through the real ACP adapter, the real dependency service and the loopback Gateway
(controls A1: catalogue, help, operations, ambiguity, cancellation, no index, no model send, `/why` preserved; L1: an attachment
that fails sends nothing; D1: only the strict text-only lookup confers direct origin)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from context_engine.dependency_evidence import failed
from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.context import deps_command as dc
from optimus.context.dependency_client import DependencyRun
from optimus.context.dependency_service import DependencySession
from optimus.runtime.modes import ExecutionMode
from tests.unit.acp.test_context_engine_admission import new_session, prompt_request, rpc, session_of
from tests.unit.acp.test_dependency_acp import APP, PLAN, _Run, _twins
from tests.unit.context import test_memory_tools_and_turns as mt
from tests.unit.context.test_dependency_service import World, controls, world
from tests.unit.context.test_dependency_turn import service

NAMED = b"<metadata><groupId>org.y</groupId><artifactId>named</artifactId><versioning><versions><version>1</version><version>2</version></versions></versioning></metadata>"
NAMED_URL = "https://repo1.maven.org/maven2/org/y/named/maven-metadata.xml"


@pytest.fixture
def online() -> Iterator[World]:
    yield from world([*controls(), ("GET", NAMED_URL, None, 200, NAMED)])


@pytest.fixture
def root(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "pom.xml").write_bytes(APP)
    return workspace


class _Bare:
    """The adapter with a runner, a model upstream and the dependency service, and no index, memory or context engine."""

    def __init__(self, online: World, root: Path, *, enabled: bool = True) -> None:
        self.online, self.root = online, root
        self.gateway = mt._Gateway([])
        self.outbound = RecordingOutboundChannel()
        self.adapter = AcpDuplexAdapter(
            runner=AgentRunner(gateway_client=self.gateway, model="m", state_store=InMemoryAgentStateStore()),
            workspace_root=root,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=self.outbound,
            dependency_service=service(online, root) if enabled else None,
        )
        self.posts: list[str | None] = []  # every request the host made to the Gateway, whatever its path
        real = online.client._post_factory  # noqa: SLF001
        online.client._post_factory = lambda settings, **kw: (self.posts.append(kw.get("path")), real(settings, **kw))[1]  # noqa: SLF001

    async def session(self, mode: str = "agent") -> str:
        return await new_session(self.adapter, self.root, mode=mode)

    async def say(self, session_id: str, text: str, request_id: str = "c1") -> dict[str, Any]:
        self.outbound.notifications.clear()
        return await asyncio.wait_for(rpc(self.adapter, prompt_request(session_id, text, request_id)), 20)

    def texts(self) -> str:
        return _texts(self.outbound)

    def silent(self) -> bool:
        """Nothing went to the Gateway or to a public source, and no model was asked."""
        return self.posts == [] and self.online.sent() == [] and self.gateway.inputs == []


def _texts(outbound: RecordingOutboundChannel) -> str:
    updates = [n["params"]["update"] for n in outbound.notifications if n["method"] == "session/update"]
    return "\n".join(u["content"]["text"] for u in updates if u.get("sessionUpdate") == "agent_message_chunk").strip()


def allow_direct(online: World) -> None:
    binding = online.client._binding  # noqa: SLF001
    online.client._binding = replace(binding, policy=replace(binding.policy, allow_direct_coordinate=True))  # noqa: SLF001


def _grants(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    issued: list[tuple[str, dict[str, Any]]] = []
    real = DependencyRun.grant_direct
    monkeypatch.setattr(
        DependencyRun, "grant_direct", lambda self, action, fields: (issued.append((action, dict(fields))), real(self, action, fields))[1]
    )
    return issued


# --- A1: the catalogue, help and the answer -------------------------------------------------------------------------------


async def _advertised(bare: _Bare) -> list[str]:
    response = await rpc(
        bare.adapter, {"jsonrpc": "2.0", "id": "n", "method": "session/new", "params": {"cwd": str(bare.root), "mcpServers": []}}
    )
    await bare.adapter.after_response("session/new", response)
    [update] = [
        n["params"]["update"] for n in bare.outbound.notifications if n["params"]["update"]["sessionUpdate"] == "available_commands_update"
    ]
    return [command["name"] for command in update["availableCommands"]]


async def test_the_catalogue_lists_deps_only_with_the_service(online: World, root: Path) -> None:
    on = await _advertised(_Bare(online, root))
    off = await _advertised(_Bare(online, root, enabled=False))
    assert "deps" in on and "why" in on
    assert "deps" not in off and "why" in off


async def test_help_and_a_grammar_refusal_send_nothing(online: World, root: Path) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    for text in ("/deps", "/deps help"):
        assert (await bare.say(session_id, text))["result"]["stopReason"] == "end_turn"
        assert bare.texts() == dc.HELP
    await bare.say(session_id, "/deps frobnicate")
    assert "`/deps` refused: unknown dependency operation" in bare.texts()
    allow_direct(online)  # a malformed coordinate is refused before any send, even with the opt-in
    await bare.say(session_id, "/deps lookup org.y:na/me")
    assert "outside the group:artifact grammar" in bare.texts()
    assert bare.silent()


async def test_a_valid_operation_answers_locally_with_no_index_and_no_model(online: World, root: Path) -> None:
    bare = _Bare(online, root)  # no context attachment, memory or index
    session_id = await bare.session("chat")
    response = await bare.say(session_id, "/deps inventory")
    assert response["result"]["stopReason"] == "end_turn"
    assert "deps.inventory: ok" in bare.texts() and "dep org.x:a:1" in bare.texts()
    assert bare.gateway.inputs == []  # the model upstream was never called
    assert bare.posts and "repo1.maven.org" in " ".join(online.sent())  # the run and its public reads were the command's own


async def test_a_failed_operation_says_why(online: World, root: Path) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory module=nope")
    assert "deps.inventory: failed" in bare.texts()
    assert bare.gateway.inputs == []


async def test_an_aggregator_without_a_module_lists_the_options(online: World, root: Path) -> None:
    _twins(root)
    bare = _Bare(online, root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory")
    assert "deps.inventory: ambiguous" in bare.texts() and "choose one of: a, b" in bare.texts()
    await bare.say(session_id, "/deps inventory module=a")
    assert "deps.inventory: ok" in bare.texts()


async def test_without_the_service_the_command_is_answered_as_off_and_never_reaches_a_model(online: World, root: Path) -> None:
    bare = _Bare(online, root, enabled=False)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory")
    assert bare.texts() == dc.DISABLED and bare.silent()


# --- A1: cancellation ------------------------------------------------------------------------------------------------------


async def test_a_session_cancel_during_the_command_cancels_the_run_and_ends_it_like_the_other_local_commands(
    online: World, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    entered, gate, cancelled = threading.Event(), threading.Event(), threading.Event()
    real_cancel, runs = DependencyRun.cancel, []

    def held(self: DependencySession, selector: str | None = None, *, phase: Any) -> Any:
        entered.set()
        gate.wait(10)
        return failed("inventory", "released")

    def cancel(self: DependencyRun) -> None:
        real_cancel(self)
        runs.append(self)
        cancelled.set()

    monkeypatch.setattr(DependencySession, "inventory", held)
    monkeypatch.setattr(DependencyRun, "cancel", cancel)
    bare.outbound.notifications.clear()
    task = asyncio.create_task(asyncio.wait_for(rpc(bare.adapter, prompt_request(session_id, "/deps inventory", "c2")), 15))
    for _ in range(500):
        if entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert entered.is_set()
    await bare.adapter.handle_client_notification({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
    assert (await asyncio.wait_for(task, 5))["result"]["stopReason"] == "cancelled"
    assert await asyncio.to_thread(cancelled.wait, 5), "the run itself was cancelled"
    assert [run.cancelled for run in runs] == [True]
    gate.set()
    await asyncio.sleep(0.2)  # the abandoned operation finishes in its thread; nothing late is sent
    assert bare.texts() == "" and bare.gateway.inputs == []
    monkeypatch.undo()
    await bare.say(session_id, "/deps inventory", "c3")  # the session's prompt slot is free again
    assert "deps.inventory: ok" in bare.texts()


async def test_a_cancel_before_the_command_starts_starts_no_run(online: World, root: Path) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    task = asyncio.create_task(rpc(bare.adapter, prompt_request(session_id, "/deps inventory", "c4")))
    await bare.adapter.handle_client_notification({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": session_id}})
    response = await asyncio.wait_for(task, 10)
    assert response["result"]["stopReason"] in {"cancelled", "end_turn"}
    if response["result"]["stopReason"] == "cancelled":
        assert bare.texts() == ""


# --- A1: the previous /why is preserved -------------------------------------------------------------------------------------


def test_the_previous_why_answer_is_unchanged_after_deps(online: World, root: Path) -> None:
    (root / "pkg").mkdir()
    (root / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    run = _Run(online, root, ["DEPS: why org.x:a", PLAN])

    async def scenario() -> tuple[str, str, Any, Any]:
        await run.turn("Bump org.x:a and set VALUE", then="/why")
        before = run.texts()
        snapshot, session_id = run.session.why, run.session.session_id
        run.outbound.notifications.clear()
        await rpc(run.adapter, prompt_request(session_id, "/deps inventory", "p3"))
        assert "deps.inventory: ok" in run.texts()
        run.outbound.notifications.clear()
        await rpc(run.adapter, prompt_request(session_id, "/why", "p4"))
        return before, run.texts(), snapshot, run.session.why

    before, after, snapshot, current = asyncio.run(scenario())
    assert "**Dependency evidence**" in before and after == before  # the same explanation, byte for byte
    assert current is snapshot
    assert len(run.gateway.inputs) == 2  # the turn's two model requests; `/deps` made none


# --- L1: the attachment ---------------------------------------------------------------------------------------------------


def _unserved(online: World) -> None:
    online.client._binding = "dependency.launch_identity_unavailable"  # type: ignore[assignment]  # noqa: SLF001


def _other_identity(online: World) -> None:
    online.client._settings = online.client._settings.model_copy(update={"gateway_identity": "e" * 64})  # noqa: SLF001


@pytest.mark.parametrize(
    ("break_it", "reason"),
    [
        (_unserved, "dependency.launch_identity_unavailable"),  # no served identity or proof
        (_other_identity, "dependency.launch_identity_unavailable"),  # the launch's identity is not the one expected
    ],
)
async def test_an_attachment_that_fails_gives_its_typed_reason_and_sends_nothing(
    online: World, root: Path, break_it: Any, reason: str
) -> None:
    bare = _Bare(online, root)
    break_it(online)
    session_id = await bare.session()
    await bare.say(session_id, "/deps inventory")
    assert reason in bare.texts() and "Nothing was sent" in bare.texts()
    allow_direct(online) if not isinstance(online.client._binding, str) else None  # noqa: SLF001
    await bare.say(session_id, "/deps lookup org.y:named")
    assert reason in bare.texts()
    assert bare.silent()


async def test_a_plan_mode_session_is_refused_before_any_request(online: World, root: Path) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    session_of(bare.adapter, session_id).execution_mode = ExecutionMode.PLAN  # not selectable over ACP, so set where the host holds it
    await bare.say(session_id, "/deps inventory")
    assert "mode.plan.no_public_metadata" in bare.texts()
    assert online.sent() == [] and bare.gateway.inputs == []  # the guard denies the open: no dependency request leaves
    assert all(p and p.endswith("/identity") for p in bare.posts), bare.posts  # only the attestation reached the local Gateway


async def test_each_command_attests_its_own_gateway_incarnation(online: World, root: Path) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps conflicts", "a1")
    await bare.say(session_id, "/deps conflicts", "a2")
    identity_posts = [p for p in bare.posts if p and p.endswith("/identity")]
    assert len(identity_posts) == 2, bare.posts


# --- D1: the direct origin --------------------------------------------------------------------------------------------------


async def test_the_strict_text_command_confers_direct_origin_for_its_one_lookup_and_it_goes_out_once(
    online: World, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_direct(online)
    issued = _grants(monkeypatch)
    bare = _Bare(online, root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps lookup org.y:named")  # org.y is not a public group
    assert "deps.lookup: ok" in bare.texts() and "version 2" in bare.texts()
    assert online.sent().count(NAMED_URL) == 1
    assert issued == [("publication", {"group": "org.y", "artifact": "named"})]


async def test_without_the_opt_in_the_same_lookup_of_a_group_that_is_not_public_is_not_looked_up(online: World, root: Path) -> None:
    bare = _Bare(online, root)
    session_id = await bare.session()
    await bare.say(session_id, "/deps lookup org.y:named")
    assert "deps.lookup: failed" in bare.texts() and NAMED_URL not in online.sent()


async def test_the_same_text_with_an_attachment_gets_no_run_and_no_grant(
    online: World, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_direct(online)
    issued = _grants(monkeypatch)
    bare = _Bare(online, root)
    session_id = await bare.session()
    blocks = [
        {"type": "text", "text": "/deps lookup org.y:named"},
        {"type": "resource_link", "uri": "file:///notes.txt", "name": "notes.txt"},
    ]
    split = [{"type": "text", "text": "/deps lookup org.y:named"}, {"type": "text", "text": ""}]
    for prompt in (blocks, split):
        bare.outbound.notifications.clear()
        request = {"jsonrpc": "2.0", "id": "x", "method": "session/prompt", "params": {"sessionId": session_id, "prompt": prompt}}
        assert (await asyncio.wait_for(rpc(bare.adapter, request), 10))["result"]["stopReason"] == "end_turn"
        assert bare.texts() == dc.ATTACHED
    assert issued == [] and bare.silent()


async def test_a_quoted_or_embedded_deps_is_an_ordinary_prompt_and_gets_no_grant(
    online: World, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_direct(online)
    issued = _grants(monkeypatch)
    for text in ("> /deps lookup org.y:named", "Please run `/deps lookup org.y:named` for me", "Thanks.\n/deps lookup org.y:named"):
        bare = _Bare(online, root)
        bare.gateway.replies.append("Understood.")
        session_id = await bare.session("chat")
        await bare.say(session_id, text)
        assert bare.gateway.inputs and text.split("\n")[-1] in bare.gateway.inputs[0]  # it went to the model as plain prompt text
    assert issued == [] and NAMED_URL not in online.sent()


def test_a_model_written_lookup_is_never_direct(online: World, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (root / "pkg").mkdir()
    (root / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    allow_direct(online)
    issued = _grants(monkeypatch)
    run = _Run(online, root, ["DEPS: lookup org.y:named", PLAN])
    asyncio.run(run.turn("Set VALUE in pkg/a.py"))
    assert "deps.lookup: failed" in run.gateway.inputs[1]  # not looked up: its group is not public and a model cannot grant
    assert issued == [] and NAMED_URL not in online.sent()


async def test_no_other_operation_gets_a_grant(online: World, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_direct(online)
    issued = _grants(monkeypatch)
    bare = _Bare(online, root)
    session_id = await bare.session()
    for text in ("/deps inventory", "/deps why org.x:a", "/deps conflicts", "/deps diff org.x:a 2", "/deps advice", "/deps advisories"):
        await bare.say(session_id, text)
    assert issued == []
