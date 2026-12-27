"""Plan 12.15 Task 2: the staged budget on production's own paths.

Preparation binds the route's policy from the trusted registry (ordinary and Auto). On the real attached turn, memory turn, runner,
Guard, binder and in-process Gateway: a grown pack over the destination's fit limit (an escalation to a smaller window) is retried
once with the legacy pack and one request is sent; history, cancellation, an index outage, a missing index or engine and an approved
stored plan behave as under legacy; and a budget-only change leaves the request's stable prefix and cache breakpoint unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from context_engine.context_pack import SECTION_BODIES
from context_engine.engine import ContextEngine
from optimus.acp.auto_composition import AutoComposition, auto_router
from optimus.acp.context_attachment import ordinary_attachment
from optimus.agent.models import AgentApproval, AgentRunRequest, AgentRunStatus
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.context.assembly import AttachedTurn, ContextAttachment, SummarizerRoute
from optimus.context.context_budget import BudgetPolicy
from optimus.context.shipped_policy import attachment_limits
from optimus.runtime.modes import ExecutionMode
from optimus_model_policy.binding import auto_snapshot, trusted_snapshot, use_operator_override
from tests.unit.agent.test_context_selection import SANITIZER, _SummarizerCall, limits, parameters, turn
from tests.unit.agent.test_route_binding import STANDARD, InProcessGateway, ScriptedUpstream, _client
from tests.unit.context.test_memory_tools_and_turns import _record, _session, _sha, _Storage, workspace  # noqa: F401 - fixture
from tests.unit.tools.test_plan12_memory_m2b_paid import _approved, _binder, _ceiling, no_sleep, snapshot  # noqa: F401 - fixtures
from tests.unit.tools.test_plan12_memory_m2b_production_bytes import LOADER, TASK, _records, _SymbolsOnly, packs  # noqa: F401 - fixture
from tools.plan12_memory import m2b_paid as paid

HAIKU = "anthropic/claude-haiku-5.5"
STAGED = BudgetPolicy("model-aware", 32_768, 19_660, 16_384, 8_192)  # what the one entry with a budget ships
SMALL = BudgetPolicy("model-aware", 1_500, 1_200, 150)  # the same shape, scaled so a 600-token legacy pack holds only the required file
FITS_ONLY_LEGACY = 1_950  # measured: the legacy request is 1,879 characters and the grown one 2,053 under the estimator len


def _turn(
    root: Path,
    policy: BudgetPolicy | None,
    *,
    usable: int = 50_000,
    mode: ExecutionMode = ExecutionMode.CHAT,
    history: int = 0,
    cancelled=lambda: False,
    storage: _Storage | None = None,
    memory: bool = True,
    prompt: str = TASK,
    said: str = "",
    attachment: Mapping[str, Any] | None = None,
) -> AttachedTurn:
    """A launch's attached turn with its memory turn joined, captured as the adapter captures it (prepared by the caller)."""
    (root / "pkg" / "b.py").write_text(LOADER, encoding="utf-8", newline="\n")
    whole = ContextAttachment(
        engine=ContextEngine(),
        parameters=parameters(),
        limits=limits(),
        source_max_bytes=1_000_000,
        record_reservation_bytes=0,
        usable_input_tokens=usable,
        estimate_request=len,
        pack_budget=policy,
        registry_hash="e" * 64,
        model_id=STANDARD,
        summarizer=lambda identity, deliver_notice: _SummarizerCall(),
        summarizer_route=SummarizerRoute(
            model_id="test/summarizer", role="summarizer", route=("p",), reasoning=None, quantizations=("fp8",)
        ),
        record_receipt=[].append,
        max_repacks=2,
    )
    chosen = replace(whole, **(attachment or {}))
    records = {seq: turn(f"Turn {seq} about pkg/a.py{said}") for seq in range(1, history + 1)}
    attached = AttachedTurn.capture(
        attachment=chosen,
        session_key="q",
        records=records,
        approvals={},
        generation=history,
        sanitizer=SANITIZER,
        strategy="compaction",
        mode=mode,
        checkpoint=None,
        current_prompt=prompt,
        turn_seq=history + 1,
        cancelled=cancelled,
    )
    if memory:
        attached.memory = _session(root, storage or _SymbolsOnly(_records())).turn()
    return attached


def _prepared(root: Path, policy: BudgetPolicy | None, **kwargs: Any) -> AttachedTurn:
    attached = _turn(root, policy, **kwargs)
    assert attached.prepare().kind == "view"
    return attached


def _send(root: Path, packer: AttachedTurn, snapshot, *, arm: str = "F") -> tuple[dict[str, Any], InProcessGateway]:  # noqa: F811
    gateway = InProcessGateway(snapshot, ScriptedUpstream(replies=["An answer."]))
    row = paid.run_one(
        {"case_id": "QX", "task": TASK},
        arm,
        position=1,
        gateway=_client(gateway),
        approved=_approved(snapshot),
        model=STANDARD,
        packer=packer,
        binder=_binder(snapshot),
        workspace=root,
        ceiling=_ceiling(),
        allowance=1,
    )
    return row, gateway


def _bodies(text: str) -> list[str]:
    section = text.split(SECTION_BODIES, 1)[1] if SECTION_BODIES in text else ""
    return ["--- " + part.rstrip("\n") for part in section.split("\n--- ")[1:]]


# --- preparation binds the route's policy ----------------------------------------------------------------------------------------


def test_ordinary_and_auto_preparation_bind_the_staged_policy_and_other_routes_stay_legacy():
    use_operator_override(None)
    shipped = trusted_snapshot()
    assert attachment_limits(shipped, HAIKU).pack_budget == STAGED
    ordinary = ordinary_attachment(snapshot=shipped, model_id=HAIKU, gateway_client=object(), shared_secret="s" * 64, attempt_observer=None)
    assert ordinary is not None and ordinary.pack_budget == STAGED and ordinary.registry_hash == shipped.effective_hash

    router = auto_router(
        AutoComposition(auto_snapshot()), gateway_client=object(), shared_secret="s" * 64, attempt_observer=None, classifier=object()
    )
    budgets = {model_id: attachment.pack_budget for model_id, attachment in router.attachments.items()}
    assert budgets, "Auto prepares an attachment per selectable model"
    for model_id, budget in budgets.items():
        expected = attachment_limits(auto_snapshot(), model_id).pack_budget
        assert budget == expected
        assert (budget.name == "model-aware") is (model_id == HAIKU), (model_id, budget)  # only the staged entry names a target


# --- the fit retry on the real path ----------------------------------------------------------------------------------------------


def test_a_grown_pack_over_the_destinations_fit_limit_sends_the_legacy_pack_once(tmp_path, workspace, snapshot, packs):  # noqa: F811
    """An escalation keeps its preparation and applies the destination's fit limit; here that limit admits the legacy request and not
    the grown one. One request is sent, it carries the legacy pack byte for byte, nothing else is disclosed and the manifest says so."""
    packer = _prepared(workspace, SMALL, usable=FITS_ONLY_LEGACY)
    row, gateway = _send(workspace, packer, snapshot)

    assert row["logical_requests"] == 1 and row["reconciliation"]["problems"] == []
    [payload] = gateway.payloads
    [pack] = packs
    assert pack.legacy_text is not None and pack.text != pack.legacy_text, "the pack grew"
    assert pack.legacy_text in payload["input"] and pack.text not in payload["input"]
    assert "class Loader" not in payload["input"], "the grown pack's extra evidence is not disclosed"
    assert packer.memory.manifest["fit_retry"] == "legacy"


def test_a_fit_retry_records_the_legacy_pack_it_sent_in_why_and_lineage(tmp_path, workspace, snapshot, packs):  # noqa: F811
    """Codex CP3: when the legacy pack is the one sent, the manifest /why reads and the context lineage reads describe that pack, never the
    grown pack's extra evidence the request did not carry."""
    packer = _prepared(workspace, SMALL, usable=FITS_ONLY_LEGACY)
    row, gateway = _send(workspace, packer, snapshot)

    assert row["logical_requests"] == 1
    [payload] = gateway.payloads
    [pack] = packs
    assert pack.legacy_text is not None and pack.legacy_text in payload["input"] and "class Loader" not in payload["input"]
    grown_only = (
        {item.path for item in pack.selected if item.disclosure in {"body", "signature"}}
        - set(pack.legacy_file_sha256s or {})
        - {item.path for item in pack.legacy_selected or () if item.disclosure in {"body", "signature"}}
    )
    assert grown_only, "the grown pack carried evidence the legacy pack did not"
    manifest = packer.memory.manifest
    assert manifest["fit_retry"] == "legacy" and manifest["budget"]["tokens"] == len(pack.legacy_text)
    assert all(row["disclosure"] == "omitted" for row in manifest["selected"] if row["path"] in grown_only), "/why lists only what was sent"
    context = packer._contexts[-1]  # noqa: SLF001 - what /why and lineage read
    assert context.text in payload["input"] and not grown_only & {*context.shown_paths, *context.file_sha256s}
    assert not grown_only & set(packer._context_paths or ()), "lineage records only the files the request carried"  # noqa: SLF001


def test_a_grown_pack_that_fits_is_sent_whole_with_every_legacy_block(tmp_path, workspace, snapshot, packs):  # noqa: F811
    packer = _prepared(workspace, SMALL, history=4)
    row, gateway = _send(workspace, packer, snapshot)

    assert row["logical_requests"] == 1
    [payload] = gateway.payloads
    [pack] = packs
    assert pack.text in payload["input"] and "class Loader" in payload["input"] and "Turn 4 about pkg/a.py" in payload["input"], (
        "pack and history"
    )
    assert all(block in pack.text for block in _bodies(pack.legacy_text or "")), "every legacy body block stays"
    assert "fit_retry" not in packer.memory.manifest
    assert packer.memory.manifest["config"]["budget_policy"] == {"name": "model-aware", "ceiling": 1_500, "target": 1_200, "legacy": 150}

    # Fable review of the Codex nits: a later Chat request's retry marks the manifest and keeps the grown rows and tokens it sent
    before = packer.memory.manifest
    packer.memory.record_later_fit_retry()
    after = packer.memory.manifest
    assert after["fit_retry"] == "legacy-later"
    assert (after["selected"], after["budget"]) == (before["selected"], before["budget"]), "the rows are what the turn sent"


# --- the turn's other outcomes are legacy's ----------------------------------------------------------------------------------------


def test_a_turn_cancelled_before_preparation_builds_no_pack(workspace, packs):  # noqa: F811
    attached = _turn(workspace, STAGED, cancelled=lambda: True)
    assert attached.prepare().kind != "view"
    assert packs == []


def test_an_index_outage_builds_no_pack_and_records_the_staged_policy(workspace, packs):  # noqa: F811
    memory = _session(workspace, _Storage(current=False)).turn()
    memory.assemble(run_id="r", task=TASK, selection_text=TASK, model_id="m", estimate=len, usable_input_tokens=229_376, pack_budget=STAGED)
    assert packs == [] and "budget" not in memory.manifest
    assert memory.manifest["config"]["budget_policy"] == STAGED.record()


def test_without_a_memory_turn_the_staged_route_sends_no_pack(tmp_path, workspace, snapshot, packs):  # noqa: F811
    row, gateway = _send(workspace, _prepared(workspace, STAGED, memory=False), snapshot, arm="N")
    assert row["logical_requests"] == 1 and packs == []
    [payload] = gateway.payloads
    assert SECTION_BODIES not in payload["input"]


def test_without_a_summarizer_the_staged_registry_attaches_no_engine(monkeypatch):
    """The absent-engine launch: with no eligible summarizer no attachment is prepared, whatever the implementer's budget."""
    from optimus.acp import context_attachment

    use_operator_override(None)
    monkeypatch.setattr(context_attachment, "select_eligible_models", lambda *_args: [])
    assert (
        ordinary_attachment(
            snapshot=trusted_snapshot(), model_id=HAIKU, gateway_client=object(), shared_secret="s" * 64, attempt_observer=None
        )
        is None
    )


# --- a budget-only change keeps the stable prefix ----------------------------------------------------------------------------------


def test_a_budget_only_change_keeps_the_requests_prefix_and_cache_breakpoint(tmp_path, workspace, snapshot):  # noqa: F811
    """The binder's cache breakpoint is the length of the builder's stable prefix when the request begins with it
    (route_binding.bind): the prefix, the text before the pack and the route fields are the same under legacy and the grown pack."""
    from optimus.agent.prompts import indexed_chat_prefix

    sent, prefixes = [], []
    for policy in (None, SMALL):
        packer = _prepared(workspace, policy, history=3)
        _row, gateway = _send(workspace, packer, snapshot)
        [payload] = gateway.payloads
        sent.append(payload)
        prefixes.append(indexed_chat_prefix(repo_map=packer.memory.repo_map(), tools_enabled=False))
    legacy, grown = sent
    assert prefixes[0] == prefixes[1] and prefixes[0], "one stable prefix, so one breakpoint"
    assert legacy["input"].startswith(prefixes[0]) and grown["input"].startswith(prefixes[0])
    cut = legacy["input"].index("--- required files ---")
    assert len(prefixes[0]) <= cut and legacy["input"][:cut] == grown["input"][:cut], "everything before the pack is byte-identical"
    route = [{k: v for k, v in payload["route_binding"].items() if k != "request_id"} for payload in sent]
    assert route[0] == route[1] and legacy["model"] == grown["model"]


# --- an approved stored plan needs no pack ------------------------------------------------------------------------------------------

PLAN = 'WRITE pkg/c.py\ndef f():\n    """Return one."""\n    return 1\n'


class _Gateway:
    def __init__(self, reply: str) -> None:
        self.reply, self.calls = reply, []

    def create_response(self, *, model, input_text, metadata=None):
        from decimal import Decimal

        from optimus.gateway.models import GatewayResponse, GatewayUsage

        self.calls.append(input_text)
        usage = GatewayUsage(gateway_request_id=f"gw-{len(self.calls)}", provider="openrouter", billing_units=10, cost_usd=Decimal("0.002"))
        return GatewayResponse(response_id=f"r{len(self.calls)}", output_text=self.reply, gateway_usage=usage, raw={})


def test_an_approved_stored_plan_applies_without_a_new_pack_or_request(workspace, packs):  # noqa: F811
    store, gateway = InMemoryAgentStateStore(), _Gateway(PLAN)
    runner = AgentRunner(gateway_client=gateway, model="m", state_store=store)
    fields = dict(
        run_id="s:1",
        session_id="s",
        task=TASK,
        execution_mode=ExecutionMode.AGENT,
        workspace_root=workspace,
        selection_text=TASK,
        conversation_envelope="HISTORY-VIEW",
        context_digest="a" * 64,
    )
    planned = runner.run(AgentRunRequest(**fields), context_packer=_prepared(workspace, SMALL, mode=ExecutionMode.AGENT, prompt=TASK))
    assert planned.status is AgentRunStatus.AWAITING_APPROVAL and len(gateway.calls) == 1 and len(packs) == 1

    approval = AgentApproval(approved=True, approval_id="approval-1", plan_hash=planned.plan_hash)
    applied = runner.run(
        AgentRunRequest(**fields, approval=approval), context_packer=_prepared(workspace, SMALL, mode=ExecutionMode.AGENT, prompt=TASK)
    )
    assert applied.status is not AgentRunStatus.AWAITING_APPROVAL
    assert len(gateway.calls) == 1 and len(packs) == 1, "application sends nothing and packs nothing"
    assert (workspace / "pkg" / "c.py").is_file()


# --- the evaluator packs F as production does -------------------------------------------------------------------------------------


def test_the_budget_pass_packs_f_exactly_as_productions_memory_turn_with_the_legacy_floor(workspace, packs):  # noqa: F811
    """Plan 12.15 Task 2's growth check measures with m2b_evaluate.budget_case; under m2c-v1 its F arm must be production's own pack:
    the same C, T and legacy floor L, so the digest it records is the digest of the pack the memory turn builds."""
    import hashlib

    from context_engine.retrieval import Retriever
    from tools.plan12_memory import m2b_evaluate as ev

    (workspace / "pkg" / "b.py").write_text(LOADER, encoding="utf-8", newline="\n")
    case = {"case_id": "QX", "kind": "ordinary-fit", "task": TASK, "required_files": [{"path": "pkg/a.py"}]}
    retrieval = ev.production_retrieve(Retriever(_SymbolsOnly(_records()), None), TASK, named=["pkg/a.py"])
    row = ev.budget_case(
        case,
        retrieval,
        ev.policy_reader(workspace),
        policy="baseline",
        model_aware=SMALL,
        legacy=SMALL.legacy,
        full_input=len,
        pack_estimate=len,
    )
    _session(workspace, _SymbolsOnly(_records())).turn().assemble(
        run_id="r", task=TASK, selection_text=TASK, model_id="m", estimate=len, usable_input_tokens=600, pack_budget=SMALL
    )
    [pack] = packs
    assert pack.legacy_text is not None, "the pack grew past the legacy one"
    assert row["arms"]["F"]["pack_sha256"] == "hex:" + hashlib.sha256(pack.text.encode("utf-8")).hexdigest()
    assert row["arms"]["BU"]["pack_sha256"] == "hex:" + hashlib.sha256(pack.legacy_text.encode("utf-8")).hexdigest(), "U is the legacy pack"


def test_the_budget_pass_keeps_a_legacy_block_an_unanchored_f_would_evict(tmp_path):
    """The eviction arrangement of test_additive_pack: a large hit ranks first, fits C but not L; the small one fits L. U keeps the small
    one, and so must F: budget_case's F is production's anchored pack (C, T and L), never the unanchored pass that would evict it."""
    from context_engine.context_pack import assemble_pack
    from context_engine.retrieval import Hit, Ranked, Retrieval
    from tests.unit.context_engine.test_additive_pack import DIGEST, LINES, SOURCE
    from tools.plan12_memory import m2b_evaluate as ev

    (tmp_path / "a.py").write_bytes(SOURCE)
    big = Ranked(
        Hit(id="big", kind="symbol", path="a.py", file_hash=DIGEST, symbol=None, signature=None, start_line=1, end_line=60),
        1.0,
        {"lexical": 1},
    )
    small = Ranked(
        Hit(id="small", kind="symbol", path="a.py", file_hash=DIGEST, symbol=None, signature=None, start_line=100, end_line=104),
        0.5,
        {"lexical": 2},
    )
    size = lambda h: len(f"--- a.py:{h.hit.start_line}-{h.hit.end_line} ---\n" + "\n".join(LINES[h.hit.start_line - 1 : h.hit.end_line]))  # noqa: E731
    header = len(SECTION_BODIES) + 1
    floor, ceiling = header + size(small) + 10, header + size(big) + 10
    policy = BudgetPolicy("model-aware", ceiling, ceiling, floor)
    case = {"case_id": "QE", "kind": "ordinary-fit", "task": "t", "required_files": []}
    retrieval = Retrieval(state="ok", ranked=(big, small))
    read = ev.policy_reader(tmp_path)
    row = ev.budget_case(case, retrieval, read, policy="baseline", model_aware=policy, legacy=floor, full_input=len, pack_estimate=len)
    production = assemble_pack(
        required=(),
        ranked=retrieval.ranked,
        read=read,
        estimate=len,
        budget_tokens=ceiling,
        policy="baseline",
        task="t",
        protected=(),
        target_tokens=ceiling,
        legacy_tokens=floor,
    )
    assert "a.py:100-104" in production.text
    assert row["arms"]["F"]["pack_sha256"] == "hex:" + __import__("hashlib").sha256(production.text.encode("utf-8")).hexdigest()


# --- Plan 12.22 v2: more one-line entries on the real path, off unless the policy names them -----------------------------------------

PARTS = "".join(f"def part_{i}(value_{i}):\n    return value_{i} + {i}\n" for i in range(40))
LEAN = BudgetPolicy("legacy", 900, None)  # the required file, a few entries and a few excerpts of PARTS
GROWN = BudgetPolicy("model-aware", 3_000, 1_400, 900)


def _more(policy: BudgetPolicy, extra: int = 600) -> BudgetPolicy:
    return replace(policy, extra_signatures=extra)


@pytest.fixture
def parts(workspace) -> _Storage:  # noqa: F811
    (workspace / "pkg" / "parts.py").write_text(PARTS, encoding="utf-8", newline="\n")
    signature = "def part_{0}(value_{0}):".format
    return _Storage(
        [
            _record(f"p{i}", "pkg/parts.py", f"part_{i}", _sha(PARTS), lines=(2 * i + 1, 2 * i + 2), signature=signature(i))
            for i in range(40)
        ]
    )


def _assembled(root: Path, storage: _Storage, policy: BudgetPolicy, dependencies: Any = None) -> dict[str, Any]:
    memory = _session(root, storage).turn()
    memory.dependencies = dependencies
    memory.assemble(run_id="r", task=TASK, selection_text=TASK, model_id="m", estimate=len, usable_input_tokens=50_000, pack_budget=policy)
    return memory.manifest


@pytest.mark.parametrize("policy", [LEAN, GROWN], ids=["legacy", "model-aware"])
def test_added_entries_reach_the_request_and_the_manifest_and_nothing_else_changes(tmp_path, workspace, snapshot, packs, parts, policy):  # noqa: F811
    sent = []
    for chosen in (policy, _more(policy, 0), _more(policy)):
        packer = _prepared(workspace, chosen, storage=parts)
        _row, gateway = _send(workspace, packer, snapshot)
        [payload] = gateway.payloads
        sent.append((payload["input"], packer.memory.manifest))
    today, zero, more = sent
    assert zero == today and packs[1] == packs[0]  # at 0 every byte and record is the shipped one
    assert packs[0].tokens < packs[2].tokens <= packs[0].tokens + 600 and packs[2].text in more[0]
    assert more[1]["config"]["budget_policy"] == {**today[1]["config"]["budget_policy"], "extra_signatures": 600}
    assert more[1]["budget"]["added_tokens"] == packs[2].tokens - packs[0].tokens and "added_tokens" not in today[1]["budget"]
    assert {**more[1], "budget": 0, "selected": 0, "config": 0} == {**today[1], "budget": 0, "selected": 0, "config": 0}


@pytest.mark.parametrize("policy", [LEAN, GROWN], ids=["legacy", "model-aware"])
def test_a_larger_request_that_does_not_fit_is_sent_once_with_the_smaller_pack(tmp_path, workspace, snapshot, packs, parts, policy):  # noqa: F811
    """The retry is today's own: its legacy pack, or today's whole pack where it has none."""
    fits = len(_send(workspace, _prepared(workspace, policy, storage=parts), snapshot)[1].payloads[0]["input"])
    packer = _prepared(workspace, _more(policy), storage=parts, usable=fits + 80)
    row, gateway = _send(workspace, packer, snapshot)
    [payload] = gateway.payloads
    today, more = packs
    smaller = today.legacy_text or today.text
    assert row["logical_requests"] == 1 and more.legacy_text == smaller != more.text
    assert smaller in payload["input"] and more.text not in payload["input"]
    sent = "legacy" if today.legacy_text else "without-added"
    budget = packer.memory.manifest["budget"]
    assert packer.memory.manifest["fit_retry"] == sent and (budget["tokens"], budget["added_tokens"]) == (len(smaller), 0)


def test_a_retry_over_a_large_named_file_is_not_called_legacy(tmp_path, workspace, snapshot, packs, parts):  # noqa: F811
    """Codex CP1 finding 5: the named file alone is over the legacy budget, so what is sent instead is today's own larger pack."""
    policy = BudgetPolicy("model-aware", 3_000, 700, 100)
    fits = len(_send(workspace, _prepared(workspace, policy, storage=parts), snapshot)[1].payloads[0]["input"])
    packer = _prepared(workspace, _more(policy), storage=parts, usable=fits + 80)
    [payload] = _send(workspace, packer, snapshot)[1].payloads
    today, more = packs
    assert today.legacy_text is None and today.tokens > 100 and today.text in payload["input"] and more.text not in payload["input"]
    assert packer.memory.manifest["fit_retry"] == "without-added"


def _long(root: Path, policy: BudgetPolicy, storage: _Storage, **how: Any) -> tuple[AttachedTurn, list[str]]:
    """Eight earlier turns, whole under the shipped history sizes, and every summary call the turn makes."""
    shipped, summaries, answer = attachment_limits(trusted_snapshot(), HAIKU), [], _SummarizerCall()

    def summarize(**request: Any) -> Any:
        summaries.append(request["prompt"])
        return answer(**request)

    sizes = {"parameters": shipped.parameters, "limits": shipped.limits, "summarizer": lambda identity, deliver_notice: summarize}
    packer = _turn(root, policy, storage=storage, history=8, said=" " + "x" * 3_000, attachment=sizes, **how)
    assert packer.prepare().kind == "view" and summaries == []
    return packer, summaries


def _requested(root: Path, packer: AttachedTurn, snapshot, mode: ExecutionMode) -> list[str]:  # noqa: F811
    if mode is ExecutionMode.CHAT:
        return [payload["input"] for payload in _send(root, packer, snapshot)[1].payloads]
    gateway = _Gateway("ANSWER: done\n")
    AgentRunner(gateway_client=gateway, model="m").run(
        AgentRunRequest(run_id="s:9", session_id="s", task=TASK, execution_mode=mode, workspace_root=root), context_packer=packer
    )
    return gateway.calls


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_the_added_entries_never_cost_a_long_conversation_a_summary(workspace, snapshot, packs, parts, mode):  # noqa: F811
    """Codex CP2 finding 1: beside eight earlier turns today's request fits and the larger one does not. The smaller pack is next, so no
    summary is paid for, nothing can stop the route before the turn is sent, and every earlier turn stays whole."""
    [today] = _requested(workspace, _long(workspace, GROWN, parts, mode=mode)[0], snapshot, mode)
    packer, summaries = _long(workspace, _more(GROWN), parts, mode=mode, usable=len(today) + 80)
    [sent] = _requested(workspace, packer, snapshot, mode)
    grown, more = packs
    assert summaries == [] and sent.count(" about pkg/a.py x") == today.count(" about pkg/a.py x") == 8
    assert more.added_tokens > 0 and grown.legacy_text in sent and more.text not in sent
    assert packer.memory.manifest["fit_retry"] == "legacy"


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_a_smaller_pack_that_does_not_fit_either_still_shortens_the_history(workspace, snapshot, packs, parts, mode):  # noqa: F811
    [today] = _requested(workspace, _long(workspace, GROWN, parts, mode=mode)[0], snapshot, mode)
    smaller = len(today) - len(packs[0].text) + len(packs[0].legacy_text)
    packer, summaries = _long(workspace, _more(GROWN), parts, mode=mode, usable=smaller - 80)
    [sent] = _requested(workspace, packer, snapshot, mode)
    assert len(summaries) == 1 and packs[1].legacy_text in sent and packer.memory.manifest["fit_retry"] == "legacy"


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_a_grown_pack_without_added_entries_keeps_its_order(workspace, snapshot, packs, parts, mode):  # noqa: F811
    """Plan 12.15's own growth is not this change's: there the history is shortened first, as before."""
    [today] = _requested(workspace, _long(workspace, GROWN, parts, mode=mode)[0], snapshot, mode)
    packer, summaries = _long(workspace, GROWN, parts, mode=mode, usable=len(today) - 80)
    [sent] = _requested(workspace, packer, snapshot, mode)
    assert len(summaries) == 1 and packs[1].text in sent and "fit_retry" not in packer.memory.manifest


def test_a_later_requests_retry_keeps_the_rows_and_names_the_smaller_pack(tmp_path, workspace, snapshot, packs, parts):  # noqa: F811
    for policy, name in ((LEAN, "without-added-later"), (GROWN, "legacy-later")):
        packer = _prepared(workspace, _more(policy), storage=parts)
        _send(workspace, packer, snapshot)
        memory, before = packer.memory, packer.memory.manifest
        assert before["budget"]["added_tokens"] > 0 and "fit_retry" not in before
        memory.record_later_fit_retry()
        assert memory.manifest == {**before, "fit_retry": name}


@pytest.mark.parametrize("policy", [LEAN, GROWN], ids=["legacy", "model-aware"])
def test_the_dependency_section_is_charged_before_the_added_entries(workspace, packs, parts, policy):  # noqa: F811
    """The section comes off the ceiling once, so the pack and the section stay within the ceiling and what may be added to it."""

    class Section:
        def fit_section(self, _estimate, _allowance):
            return 120

    for section in (None, Section()):
        _assembled(workspace, parts, _more(policy, 2_000), section)
    alone, charged = packs
    most = 3_000 if policy is GROWN else 2_900
    assert (alone.budget_tokens, charged.budget_tokens) == (most, most - 120) and 0 < charged.tokens <= most - 120


def test_a_file_edited_or_hidden_after_indexing_gives_no_added_entry(workspace, packs, parts):  # noqa: F811
    """Through the real reader and policy: every added entry comes from a file that still holds the bytes the index saw."""
    source = workspace / "pkg" / "parts.py"
    _assembled(workspace, parts, _more(LEAN, 5_000))
    source.write_text(PARTS + "# edited\n", encoding="utf-8", newline="\n")
    _assembled(workspace, parts, _more(LEAN, 5_000))
    source.write_text(PARTS, encoding="utf-8", newline="\n")
    (workspace / ".gitignore").write_text("/pkg/parts.py\n", encoding="utf-8")
    _assembled(workspace, parts, _more(LEAN, 5_000))
    asked, edited, hidden = packs[0], packs[-2], packs[-1]
    assert "part_39" in asked.text and edited.stale_paths == ("pkg/parts.py",)
    assert "part_" not in edited.text and "part_" not in hidden.text
