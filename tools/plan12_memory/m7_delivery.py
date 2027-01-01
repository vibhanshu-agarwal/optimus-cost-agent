"""Plan 12.22 v2, CP2: whole turns through the product as it ships, and what the provider was really sent. Evaluation only.

The attachment is the one a launch makes from the shipped registry, and the runner, its client and the Gateway are production's. Only the
provider is a stand-in on this machine, so what is compared here is what left, not what was prepared."""

from __future__ import annotations

import builtins
import json
import os
import secrets
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final
from unittest.mock import patch

from context_engine.dependency_evidence import OperationResult
from optimus.acp.context_attachment import implementer_role, ordinary_attachment
from optimus.acp.conversation import ConversationSanitizer, build_conversation_sanitizer_inputs
from optimus.agent.models import AgentRunRequest
from optimus.agent.prompts import WORKSPACE_FILES_FOOTER, WORKSPACE_FILES_HEADER
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.context.assembly import AttachedTurn, ContextAttachment
from optimus.context.context_budget import BudgetPolicy
from optimus.context.dependency_turn import DependencyTurn
from optimus.context.memory_session import MemorySession, MemoryTurn
from optimus.context.memory_workspace import GatewayIndexStorage
from optimus.context.project_registry import ProjectRegistration
from optimus.gateway.route_binding import RoutePolicy
from optimus.guardrails.file_policy import FilePolicy
from optimus.runtime.modes import ExecutionMode
from optimus_model_policy import RegistrySnapshot
from optimus_model_policy.binding import disclosure_key, trusted_snapshot
from tools.plan12_memory.m2b_launch import D3_MODEL, StubProvider, loopback_gateway
from tools.plan12_memory.m2b_paid import OUTPUT_CAP, NoSummaries
from tools.plan12_memory.m2b_paid import _sha as digest_of
from tools.plan12_memory.m7_search import Build, Held, OneAnswer, Prepared, Profile, chat_request, dropped, prepare, shown_in

SESSION_PARTS: Final = (MemorySession, FilePolicy, GatewayIndexStorage, ProjectRegistration)
KINDS: Final = ("named", "dependencies", "agent", "first retry", "later retry")
NOTE: Final = "org.example:library-0 1.0.0"
TOO_LARGE: Final = "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
ANSWERED: Final = ("completed", "PLANNING_ANSWERED")  # Chat, Agent
_NO_ROOM: Final = ("CHAT_CONTEXT_CAPACITY_EXCEEDED", "CONTEXT_CAPACITY_EXCEEDED")


@dataclass(frozen=True)
class Sent:
    requests: tuple[str, ...]  # whole, and the provider received exactly these
    prepared: Prepared  # as `prepare` gives it, but from the turn that was sent: its text is the whole first request
    retry: str | None  # the smaller pack the product says it sent
    ended: str  # the run's stop code, or its status when it has none


class _Kept:
    """Production's client, keeping what it was given to send."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.texts: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def create_response(self, **request: Any) -> Any:
        self.texts.append(request["input_text"])
        return self._inner.create_response(**request)


class Product:
    def __init__(self, snapshot: RegistrySnapshot, secret: str, gateway: Any, provider: StubProvider) -> None:
        shipped = ordinary_attachment(snapshot=snapshot, model_id=D3_MODEL, gateway_client=NoSummaries(), shared_secret=secret)
        assert shipped is not None
        self.shipped = shipped
        self._snapshot, self._secret, self._gateway, self._provider = snapshot, secret, gateway, provider
        self._replies: list[str] = []
        plain = provider.answer

        def scripted(body: Mapping[str, Any]) -> dict[str, Any]:
            reply = plain(body)
            if self._replies:
                reply["choices"][0]["message"]["content"] = self._replies.pop(0)
            return reply

        provider.answer = scripted  # type: ignore[method-assign]

    def send(
        self,
        turn: MemoryTurn,
        root: Path,
        task: str,
        *,
        held: Held,
        attachment: ContextAttachment | None = None,
        mode: ExecutionMode = ExecutionMode.CHAT,
        replies: Sequence[str] = (),
    ) -> Sent:
        """One turn of a new conversation, start to finish. The provider gives `replies` first, then a plain answer."""
        chosen = attachment or self.shipped
        turn._retriever = search = OneAnswer(turn._retriever, held)  # type: ignore[assignment,arg-type]
        attached = AttachedTurn.capture(
            attachment=chosen,
            session_key="m7",
            records={},
            approvals={},
            generation=0,
            sanitizer=ConversationSanitizer(
                build_conversation_sanitizer_inputs({"OPTIMUS_API_KEY": self._secret}, workspace_root=root), workspace=root
            ),
            strategy=chosen.initial_strategy,
            mode=mode,
            checkpoint=None,
            current_prompt=task,
            turn_seq=1,
            cancelled=lambda: False,
        )
        attached.memory = turn
        if (outcome := attached.prepare()).kind != "view":
            raise RuntimeError(f"the turn prepared {outcome.kind!r}, not its view")
        route = RoutePolicy(
            snapshot=self._snapshot,
            disclosure_key=disclosure_key(self._secret),
            model_id=D3_MODEL,
            role=implementer_role(self._snapshot, D3_MODEL).value,
            output_cap=OUTPUT_CAP,
        )
        client, before = _Kept(self._gateway), len(self._provider.calls)
        self._replies = list(replies)
        ran = AgentRunner(gateway_client=client, model=D3_MODEL, state_store=InMemoryAgentStateStore()).run(
            AgentRunRequest(run_id="m7", task=task, execution_mode=mode, workspace_root=root),
            context_packer=attached,
            route_binder=route.capture(session_id="m7", turn_seq=1, deliver_notice=lambda _text: True),
            stage_receipts=lambda _receipt: None,
        )
        requests = tuple(client.texts)
        if [call["input_sha256"] for call in self._provider.calls[before:]] != [digest_of(text) for text in requests]:
            raise RuntimeError("the provider did not receive what the runner sent")
        manifest, retry = turn.manifest if requests else {}, turn.manifest.get("fit_retry")
        shown = attached._contexts[-1] if requests else None  # what the runner took from the turn: Agent checks an edit against it
        refused = not requests and ran.stop_reason in _NO_ROOM
        return Sent(
            requests,
            Prepared(
                requests[0] if requests else "",
                shown_in(manifest),
                manifest.get("budget", {}).get("tokens", 0),
                None if requests or refused else ran.stop_reason or ran.status.value,
                turn.manifest.get("retrieval", {}).get("generation"),
                search.last.ranked,
                retry is not None,
                refused,
                0.0,
                {} if shown is None else dict(shown.file_sha256s),
                frozenset() if shown is None else shown.whole_paths,
            ),
            retry,
            ran.stop_reason or ran.status.value,
        )


@contextmanager
def opened() -> Iterator[Product]:
    snapshot, secret = trusted_snapshot(), secrets.token_urlsafe(32)
    assert snapshot is not None
    with loopback_gateway(snapshot, secret) as (gateway, provider):
        yield Product(snapshot, secret, gateway, provider)


@dataclass(frozen=True)
class Measured:
    """The product as it was measured, from its own source tree and beside today's. What it prepares is what delivery has to send."""

    source: Path
    packages: frozenset[str]
    classes: SimpleNamespace  # what a session is made of
    build: Build

    def prepare(self, turn: Any, task: str, profile: Profile, extra: int = 0, held: Held | None = None) -> Prepared:
        plain = builtins.__import__

        def guarded(name: str, at: Any = None, *how: Any, **more: Any) -> Any:
            if name.partition(".")[0] in self.packages and str((at or {}).get("__file__")).startswith(str(self.source)):
                raise RuntimeError(f"the measured code would have used today's {name}")
            return plain(name, at, *how, **more)

        with patch.object(builtins, "__import__", guarded):
            return prepare(turn, task, profile, extra, held, build=self.build)

    def request(self, turn: Any, task: str, pack: Prepared, *, results: str = "") -> Prepared:
        """The same, with the whole request in place of the pack."""
        nothing = pack.refused or pack.blocked is not None
        return replace(pack, text="" if nothing else chat_request(turn, task, pack.text, results=results, build=self.build))

    def smaller(self, turn: Any, pack: Prepared) -> Prepared | None:
        """`pack` with the text the measured product goes back to from what `turn` just prepared, or None where it has nothing smaller."""
        context = turn.record_fit_retry()
        return None if context is None else replace(pack, text=context.text)


def measured_product(source: Path) -> Measured:
    """Loads the product in `source`. Its modules leave `sys.modules` again, so each version only ever meets its own."""
    packages = frozenset(each.stem for each in source.iterdir())

    def loaded() -> dict[str, Any]:
        return {name: module for name, module in sys.modules.items() if name.partition(".")[0] in packages}

    todays = loaded()
    for name in todays:
        del sys.modules[name]
    sys.path.insert(0, str(source))
    try:
        classes = {each.__name__: getattr(import_module(each.__module__), each.__name__) for each in SESSION_PARTS}
        build = import_module("optimus.agent.prompts").build_indexed_chat_input
    finally:
        sys.path.remove(str(source))
        its = loaded()
        for name in its:
            del sys.modules[name]
        sys.modules.update(todays)
    if strange := [name for name, module in its.items() if not str(getattr(module, "__file__", None) or source).startswith(str(source))]:
        raise RuntimeError(f"not from the measured source: {strange}")
    return Measured(source, packages, SimpleNamespace(**classes), build)


def differences(measured: Prepared, sent: Prepared) -> list[str]:
    """What is not the same, by name: the whole request, the rows with their file hashes, the size, the index, the ranking, a retry, or what
    an edit is checked against. The store's whole answer is left out: its index and its ranking are looked at by themselves."""
    names = [each.name for each in fields(Prepared) if each.name not in ("total_ms", "search")]
    return [name for name in names if getattr(measured, name) != getattr(sent, name)]


def notes(count: int = 400) -> DependencyTurn:
    """A turn's dependency notes, by default more than fit. Only the answer in them is made up."""
    rows = tuple(f"org.example:library-{n} 1.{n}.0" for n in range(count))
    session = SimpleNamespace(
        inventory=lambda **_how: OperationResult("inventory", "ok", rows=rows), estimate=lambda *_parts, **_how: None, run=SimpleNamespace()
    )
    turn = DependencyTurn(start=lambda _stopped: session, policy_digest="0" * 64)
    turn.prepare("which dependencies does this project use")
    return turn


def unlike(expected: Prepared, sent: Sent) -> list[str]:
    """What the shipped turn did that the measured product does not: the names in `differences`, more requests than one, or no answer to
    what it sent."""
    several = ["requests"] if len(sent.requests) > 1 else []
    return differences(expected, sent.prepared) + several + (["ended"] if sent.requests and sent.ended not in ANSWERED else [])


def other_turns(
    product: Product, session: MemorySession, measured: Measured, past: Any, root: Path, prompts: Sequence[str], frozen: BudgetPolicy
) -> dict[str, dict[str, Any]]:
    """The turns the known questions do not cover, each sent as shipped, prepared by the measured product (its session is `past`), and sent
    with today's pack: a file and symbol named, dependency notes beside the pack, an Agent turn, and a request too large at first or only
    after a search."""
    found: dict[str, dict[str, Any]] = {kind: {"sent": 0, "stopped": 0, "ended": {}, "wrong": []} for kind in KINDS}
    estimate, usable = product.shipped.estimate_request, product.shipped.usable_input_tokens
    today = replace(product.shipped, pack_budget=replace(frozen, extra_signatures=0))
    larger = Profile("larger", frozen, usable, estimate)
    legacy = Profile("legacy", BudgetPolicy("legacy", frozen.legacy or 0, None), usable, estimate)

    for number, prompt in enumerate(prompts):

        def wrong(kind: str, what: str, number: int = number) -> None:
            found[kind]["wrong"].append(f"{number}: {what}")

        def send(kind: str, task: str, attachment: ContextAttachment | None = None, held: Held | None = None, **how: Any) -> Sent:
            turn = session.turn()
            if kind == "dependencies":
                turn.dependencies = notes()
            sent = product.send(turn, root, task, held={} if held is None else held, attachment=attachment, **how)
            row = found[kind]
            row["sent"] += len(sent.requests)
            row["stopped"] += not sent.requests
            row["ended"][sent.ended] = row["ended"].get(sent.ended, 0) + 1
            return sent

        def compared(kind: str, task: str, **how: Any) -> Sent:
            held: Held = {}
            shipped, before = (send(kind, task, each, held, **how) for each in (None, today))
            turn = past.turn()
            if kind == "dependencies":
                turn.dependencies = notes()
            pack = measured.prepare(turn, task, larger, frozen.extra_signatures, held)
            expected = measured.request(turn, task, pack)
            if (
                kind == "agent"
            ):  # the planner's own words changed on main after the measurement (#409, #903), so there it is the pack's section
                same = shipped.prepared.text.count(f"{WORKSPACE_FILES_HEADER}\n{pack.text}\n{WORKSPACE_FILES_FOOTER}\n") == 1
                expected = replace(expected, text=shipped.prepared.text if same else "")
            for what in unlike(expected, shipped):
                wrong(kind, f"not as measured: {what}")
            if before.ended != shipped.ended:
                wrong(kind, f"today's ended {before.ended}, the shipped one {shipped.ended}")
            for row in dropped(before.prepared, shipped.prepared):
                wrong(kind, f"dropped {row}")
            return shipped

        held: Held = {}
        packs = {name: measured.prepare(past.turn(), prompt, profile, extra, held) for name, profile, extra in (
            ("larger", larger, frozen.extra_signatures), ("without-added", larger, 0), ("legacy", legacy, 0)
        )}  # fmt: skip
        whole = {name: measured.request(past.turn(), prompt, pack) for name, pack in packs.items()}
        # The measured product called every smaller pack "legacy". It is today's own smaller one, or today's pack itself where that has none.
        turn = past.turn()
        smaller = measured.smaller(turn, measured.prepare(turn, prompt, larger, 0, held))
        name = "without-added" if smaller is None else "legacy"

        nameable: dict[str, str] = {}
        for row in packs["larger"].shown:
            if row.symbol:
                nameable.setdefault(row.path, row.symbol)
        for path, symbol in nameable.items():
            sent = compared("named", f"{prompt}\nLook at `{symbol.split('.')[-1]}` in {path}")
            if sent.ended == TOO_LARGE:  # stopped before it is paid for, as today's and the measured one are or `compared` says so
                continue
            if not any(row.path == path and row.disclosure == "required" for row in sent.prepared.shown):
                wrong("named", "the named file is not shown whole")
            break
        else:
            wrong("named", "nothing to name")
        if NOTE not in "".join(compared("dependencies", prompt).requests[:1]):
            wrong("dependencies", "the notes are not in the request")
        compared("agent", prompt, mode=ExecutionMode.AGENT, replies=("ANSWER: done\n",))

        room = (max(estimate(whole["without-added"].text), estimate(whole["legacy"].text)) + estimate(whole["larger"].text)) // 2
        first = send("first retry", prompt, replace(product.shipped, usable_input_tokens=room), held)
        turn = past.turn()
        retried = measured.prepare(turn, prompt, replace(larger, usable_input=room), frozen.extra_signatures, held)
        for what in unlike(measured.request(turn, prompt, retried), first):
            wrong("first retry", f"not as measured: {what}")
        if first.retry != name:
            wrong("first retry", f"sent {first.retry}, the measured one {name}")

        def around(pack: Prepared, prompt: str = prompt) -> list[str]:
            """What the measured product puts before and after a search's results."""
            return measured.request(past.turn(), prompt, pack, results="<results>").text.split("<results>")

        start, end = around(packs["larger"])
        search = {"replies": ("SEARCH total",)}
        large = send("later retry", prompt, None, held, **search)
        second = large.requests[-1]  # with the larger pack; one token less and it is too large
        room = estimate(second) - 1
        later = send("later retry", prompt, replace(product.shipped, usable_input_tokens=room), held, **search)
        turn = past.turn()
        pack = measured.prepare(turn, prompt, replace(larger, usable_input=room), frozen.extra_signatures, held)
        smaller = measured.smaller(turn, pack)
        if len(large.requests) != 2 or unlike(whole["larger"], large) != ["requests"]:
            wrong("later retry", "not as measured: the search and its one more request")
        elif not (second.startswith(start) and second.endswith(end)):
            wrong("later retry", "not as measured: the request after a search")
        if later.retry != f"{name}-later":
            wrong("later retry", f"sent {later.retry}, the measured one {name}-later")
        elif len(later.requests) != 2 or unlike(whole["larger"], later) != ["retried", "requests"]:  # the larger pack went out first
            wrong("later retry", "the first request or its rows are not the larger pack's")
        elif smaller is None or later.requests[1] != second[len(start) : len(second) - len(end)].join(around(smaller)):
            wrong("later retry", "not as measured: the smaller pack after the search")
    return found


# --- an index from before the change ----------------------------------------------------------------------------------------

_SIDE: Final = """
import hashlib, json, os, sys
from pathlib import Path
from subprocess import PIPE, Popen
import optimus
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.memory_workspace import FastembedEmbedder
from optimus.acp.memory_setup import shipped_defaults
from optimus_security.memory_index_config import read
from tools.plan12_memory import m1_scale, m7_evaluate
from tools.plan12_memory.m1_evaluate import CachedEmbedder
from optimus.agent.prompts import build_indexed_chat_input
from tools.plan12_memory.m7_search import prepare

options = json.loads(sys.stdin.readline())
assert Path(optimus.__file__).is_relative_to(options["source"]), "this side runs another version's code"
gateway = Popen([sys.executable, "-c", m1_scale._GATEWAY_SCRIPT], stdin=PIPE, stdout=PIPE, text=True)
try:
    gateway.stdin.write(json.dumps({**options["store"], "gateway_port": 0}) + "\\n")
    gateway.stdin.flush()
    url = f"http://127.0.0.1:{int(gateway.stdout.readline())}"
    stack = object.__new__(m7_evaluate.Stack)
    stack._manifest, stack._repository, stack._work = options["manifest"], Path(options["repository"]), Path(options["work"])
    stack._settings = OptimusGatewaySettings.from_env({"OPTIMUS_GATEWAY_URL": url, "OPTIMUS_API_KEY": options["store"]["secret"]})
    _literal, memory, _refusal = read(Path(options["config"]))
    directory = shipped_defaults()["embedding"]["artifact_directory"]
    raw = FastembedEmbedder(Path(options["config"]), memory.embedding, directory=directory, threads=2)
    stack._raw, stack._cached = raw, CachedEmbedder(raw, stack._work / "embedding-cache.sqlite")
    stack._at, stack.trees, stack.profiles = {}, [], m7_evaluate.shipped_profiles()
    with m7_evaluate.loopback_only() as outside:
        tree, haiku = stack.tree(options["repo"], options["snapshot"]), stack.profiles["haiku"]
        session, sent = m7_evaluate._ready(tree, haiku), {"today": [], "shipped": []}
        for prompt in options["prompts"]:
            held = {}
            for name, extra in (("today", 0), ("shipped", getattr(haiku.budget, "extra_signatures", 0))):
                pack = prepare(session.turn(), prompt, haiku, extra, held)
                request = build_indexed_chat_input(  # the version's own, so a change in this harness cannot look like one in the product
                    prompt, workspace_context=pack.text, conversation_envelope="", repo_map=session.turn().repo_map(),
                    index_results="", tools_enabled=True,
                )
                passed = f"index generation {pack.epoch}, "  # it counts every pass, also one of the same version that writes nothing
                assert request.count(passed) == 1, "the index did not answer"
                request = request.replace(passed, "")
                sent[name].append("hex:" + hashlib.sha256(repr((request, pack.shown)).encode()).hexdigest())
    assert outside == []
    print("SIDE " + json.dumps({"records": stack.trees[-1]["records"], "epoch": tree.epoch, **sent}), flush=True)
finally:
    m1_scale._stop_process(gateway)
"""


def side(source: Path, options: Mapping[str, Any]) -> dict[str, Any]:
    """One version of the product, from its own source and with its own Gateway: it brings the index up to date and prepares the prompts."""
    ran = subprocess.run(
        [sys.executable, "-c", _SIDE],
        input=json.dumps({**options, "source": str(source)}) + "\n",
        cwd=source,
        env={**os.environ, "PYTHONPATH": os.pathsep.join((str(source / "src"), str(source)))},
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    said = [line for line in ran.stdout.splitlines() if line.startswith("SIDE ")]
    if ran.returncode or len(said) != 1:
        raise RuntimeError(f"the product at {source.name} failed: {ran.stderr[-600:]}")
    return json.loads(said[0].removeprefix("SIDE "))


def moved_by_upgrade(before: Mapping[str, Any], after: Mapping[str, Any], back: Mapping[str, Any]) -> list[str]:
    """The index stands as the earlier code left it, the new code only adds to what is sent, and going back sends what was sent before."""
    checks: tuple[tuple[str, Callable[[], bool]], ...] = (
        ("the earlier code published nothing", lambda: before["records"] == 0),
        ("the upgrade wrote to the index", lambda: after["records"] != 0),
        ("the upgrade changed what was sent without the added entries", lambda: after["today"] != before["shipped"]),
        ("the upgrade added nothing", lambda: after["shipped"] == after["today"]),
        ("the way back wrote to the index", lambda: back["records"] != 0),
        ("the way back does not send what was sent before", lambda: back["shipped"] != before["shipped"]),
    )
    return [what for what, is_wrong in checks if is_wrong()]
