"""Plan 12.22 v2, CP2: whole turns through the product as it ships, and what the provider was really sent. Evaluation only.

The attachment is the one a launch makes from the shipped registry, and the runner, its client and the Gateway are production's. Only the
provider is a stand-in on this machine, so what is compared here is what left, not what was prepared."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

from context_engine.dependency_evidence import OperationResult
from optimus.acp.context_attachment import implementer_role, ordinary_attachment
from optimus.acp.conversation import ConversationSanitizer, build_conversation_sanitizer_inputs
from optimus.agent.models import AgentRunRequest
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.context.assembly import AttachedTurn, ContextAttachment
from optimus.context.context_budget import BudgetPolicy
from optimus.context.dependency_turn import DependencyTurn
from optimus.context.memory_session import MemorySession, MemoryTurn
from optimus.gateway.route_binding import RoutePolicy
from optimus.runtime.modes import ExecutionMode
from optimus_model_policy import RegistrySnapshot
from optimus_model_policy.binding import disclosure_key, trusted_snapshot
from tools.plan12_memory.m2b_launch import D3_MODEL, StubProvider, loopback_gateway
from tools.plan12_memory.m2b_paid import OUTPUT_CAP, NoSummaries
from tools.plan12_memory.m2b_paid import _sha as digest_of
from tools.plan12_memory.m7_search import Held, OneAnswer, Prepared, Profile, chat_request, dropped, prepare, shown_in

KINDS: Final = ("named", "dependencies", "agent", "first retry", "later retry")
NOTE: Final = "org.example:library-0 1.0.0"


@dataclass(frozen=True)
class Sent:
    requests: tuple[str, ...]  # whole, and the provider received exactly these
    prepared: Prepared  # as `prepare` gives it, but from the turn that was sent: its text is the whole first request
    retry: str | None  # the smaller pack the product says it sent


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
        AgentRunner(gateway_client=client, model=D3_MODEL, state_store=InMemoryAgentStateStore()).run(
            AgentRunRequest(run_id="m7", task=task, execution_mode=mode, workspace_root=root),
            context_packer=attached,
            route_binder=route.capture(session_id="m7", turn_seq=1, deliver_notice=lambda _text: True),
            stage_receipts=lambda _receipt: None,
        )
        requests = tuple(client.texts)
        if [call["input_sha256"] for call in self._provider.calls[before:]] != [digest_of(text) for text in requests]:
            raise RuntimeError("the provider did not receive what the runner sent")
        manifest, retry = turn.manifest if requests else {}, turn.manifest.get("fit_retry")
        return Sent(
            requests,
            Prepared(
                requests[0] if requests else "",
                shown_in(manifest),
                manifest.get("budget", {}).get("tokens", 0),
                None,
                turn.manifest.get("retrieval", {}).get("generation"),
                search.last.ranked,
                retry is not None,
                not requests,
                0.0,
            ),
            retry,
        )


@contextmanager
def opened() -> Iterator[Product]:
    snapshot, secret = trusted_snapshot(), secrets.token_urlsafe(32)
    assert snapshot is not None
    with loopback_gateway(snapshot, secret) as (gateway, provider):
        yield Product(snapshot, secret, gateway, provider)


def differences(measured: Prepared, sent: Prepared) -> list[str]:
    """What is not the same, by name: the whole request, the rows with their file hashes, the size, the index, the ranking or a retry."""
    return [each.name for each in fields(Prepared) if each.name != "total_ms" and getattr(measured, each.name) != getattr(sent, each.name)]


def notes(count: int = 400) -> DependencyTurn:
    """A turn's dependency notes, by default more than fit. Only the answer in them is made up."""
    rows = tuple(f"org.example:library-{n} 1.{n}.0" for n in range(count))
    session = SimpleNamespace(
        inventory=lambda **_how: OperationResult("inventory", "ok", rows=rows), estimate=lambda *_parts, **_how: None, run=SimpleNamespace()
    )
    turn = DependencyTurn(start=lambda _stopped: session, policy_digest="0" * 64)
    turn.prepare("which dependencies does this project use")
    return turn


def other_turns(
    product: Product, session: MemorySession, root: Path, prompts: Sequence[str], frozen: BudgetPolicy
) -> dict[str, dict[str, Any]]:
    """The turns the known questions do not cover, each sent as shipped, with the frozen setting written out, and with today's: a file and
    symbol named, dependency notes beside the pack, an Agent turn, and a request too large at first or only after a search."""
    found: dict[str, dict[str, Any]] = {kind: {"sent": 0, "stopped": 0, "wrong": []} for kind in KINDS}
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
            found[kind]["sent"] += len(sent.requests)
            found[kind]["stopped"] += not sent.requests
            return sent

        def three(kind: str, task: str, **how: Any) -> Sent:
            held: Held = {}
            shipped, written_out, before = (
                send(kind, task, each, held, **how) for each in (None, replace(product.shipped, pack_budget=frozen), today)
            )
            if shipped != written_out:
                wrong(kind, "not the frozen turn")
            for row in dropped(before.prepared, shipped.prepared):
                wrong(kind, f"dropped {row}")
            return shipped

        held: Held = {}
        packs = {name: prepare(session.turn(), prompt, profile, extra, held) for name, profile, extra in (
            ("larger", larger, frozen.extra_signatures), ("without-added", larger, 0), ("legacy", legacy, 0)
        )}  # fmt: skip
        whole = {name: chat_request(session.turn(), prompt, pack.text) for name, pack in packs.items()}

        nameable: dict[str, str] = {}
        for row in packs["larger"].shown:
            if row.symbol:
                nameable.setdefault(row.path, row.symbol)
        for path, symbol in nameable.items():
            sent = three("named", f"{prompt}\nLook at `{symbol.split('.')[-1]}` in {path}")
            if sent.requests:
                if not any(row.path == path and row.disclosure == "required" for row in sent.prepared.shown):
                    wrong("named", "the named file is not shown whole")
                break  # a file too large to show whole stops the turn before it is paid for, today's too or `three` says so
        else:
            wrong("named", "nothing to name")
        if NOTE not in "".join(three("dependencies", prompt).requests[:1]):
            wrong("dependencies", "the notes are not in the request")
        three("agent", prompt, mode=ExecutionMode.AGENT)

        smaller = max(estimate(whole["without-added"]), estimate(whole["legacy"]))
        tight = replace(product.shipped, usable_input_tokens=(smaller + estimate(whole["larger"])) // 2)
        first = send("first retry", prompt, tight, held)
        if first.retry not in ("legacy", "without-added"):
            wrong("first retry", "no smaller pack was sent")
        elif (first.requests, first.prepared.shown, first.prepared.tokens) != (
            (whole[first.retry],), packs[first.retry].shown, packs[first.retry].tokens
        ):  # fmt: skip
            wrong("first retry", "the smaller pack is not the one it is called")

        search = {"replies": ("SEARCH total",)}
        second = send("later retry", prompt, None, held, **search).requests[-1]  # with the larger pack; one token less and it is too large
        later = send("later retry", prompt, replace(product.shipped, usable_input_tokens=estimate(second) - 1), held, **search)
        name = (later.retry or "").removesuffix("-later")
        if name == later.retry or name not in ("legacy", "without-added") or len(later.requests) != 2:
            wrong("later retry", "no smaller pack was sent after the search")
        elif later.requests[0] != whole["larger"] or later.prepared.shown != packs["larger"].shown:
            wrong("later retry", "the first request or its rows are not the larger pack's")
        elif packs[name].text not in later.requests[1] or packs["larger"].text in later.requests[1]:
            wrong("later retry", "the smaller pack is not the one it is called")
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
