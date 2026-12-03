"""Plan 12.16 Task 1: the worked credit trace through the normal ACP prompt and approval path.

A lesson admitted with a validation link (its passing approved check) is served to a later Agent turn. That turn's planning
artifact cites the exact version and asks for the same check; the user approves; the approved run's typed exit decides the
outcome. The adapter, approval, settlement and store are real; the runner and the extractor's model call are doubles.
"""

from __future__ import annotations

import asyncio
import hashlib
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
from optimus.agent.models import AgentRunResult, AgentRunStatus, AgentToolCall
from optimus.context import memory_extraction as mx
from optimus.context import memory_learning as ml
from optimus.runtime.modes import ExecutionMode
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_context_engine_admission import make_attachment, new_session, prompt_request, rpc
from tests.unit.acp.test_memory_commands import _PurgeSource
from tests.unit.context.test_authored_memory import _adapter
from tests.unit.optimus_gateway.test_memory_store_commit import append, call, event, lease
from tests.unit.optimus_gateway.test_memory_store_purge import store as purge_store

ITEM = "m-0123456789abcdef"
LENS = ("pytest", "tests/test_lens.py")


class _Recording(_PurgeSource):
    def __init__(self, store: Any) -> None:
        super().__init__(store)
        self.submitted: list[mx.TurnInput] = []
        self.full_submissions = 0

    def submit(self, turn: Any) -> tuple[mx.Decision, mx.Decision]:
        self.submitted.append(turn)
        self.full_submissions += 1  # a full submission drains pending compaction blocks
        return mx.Decision(False, "test"), mx.Decision(False, "test")

    def submit_outcomes(self, turn: Any) -> None:  # Plan 12.16: a turn without a summarizer
        self.submitted.append(turn)


class _PlanningRunner:
    """Plans `plan` (its hash is the real artifact hash), then applies `applied` (the stored bytes) with one TEST exit."""

    def __init__(
        self,
        plan: str,
        *,
        code: int | None,
        applied: str | None = None,
        answer: str = "done",
        status: AgentRunStatus = AgentRunStatus.COMPLETED,
    ) -> None:
        self.plan, self.applied, self.code, self.answer, self.status = plan, plan if applied is None else applied, code, answer, status

    def run(self, request: Any, **_kwargs: Any) -> AgentRunResult:
        common = dict(
            run_id=request.run_id,
            session_id=request.session_id,
            mutation_count=0,
            provider_keys_resolvable=(),
            execution_mode=ExecutionMode.AGENT,
            total_cost_usd=Decimal("0.001"),
        )
        plan_hash = hashlib.sha256(self.plan.encode("utf-8")).hexdigest()
        if not request.approval.approved:
            return AgentRunResult(
                status=AgentRunStatus.AWAITING_APPROVAL,
                final_state="AWAITING_APPROVAL",
                output_text=self.plan,
                plan_hash=plan_hash,
                candidate_plan_text=self.plan,
                tool_calls=(),
                **common,
            )  # type: ignore[arg-type]
        calls = (AgentToolCall(tool_name="test_runner", summary="ran pytest tests/test_lens.py", exit_code=self.code, directive_ordinal=0),)
        return AgentRunResult(
            status=self.status,
            final_state=self.status.name,
            output_text=self.answer,
            plan_hash=plan_hash,
            candidate_plan_text=self.applied,
            tool_calls=calls,
            approval_id=request.approval.approval_id,
            **common,
        )  # type: ignore[arg-type]


def _seeded(tmp_path: Path, *, linked: bool = True) -> Any:
    service = purge_store(tmp_path)[0]
    token = lease(service, owner="seed")
    lineage = ["s0:1:tool:0", *([ml.check_link(mx.digest, "p-1", LENS)] if linked else [])]
    assert (
        append(
            service,
            token,
            event(trust="agent-derived", kind="lesson", scope="project", statement="A felt ring stops the rattle.", lineage=lineage),
        )[0]
        == 200
    )
    call(service, {"op": "lease", "project": "p-1", "owner": "seed", "action": "release", "token": token})
    return _adapter(service)


def _turn(tmp_path: Path, runner: _PlanningRunner, *, answer: str = "approve", linked: bool = True) -> tuple[_Recording, Any]:
    extractor = _Recording(_seeded(tmp_path, linked=linked))

    async def scenario() -> Any:
        outbound = RecordingOutboundChannel()
        adapter = AcpDuplexAdapter(
            runner=checked_agent_runner(runner),
            workspace_root=tmp_path,
            sessions=InMemoryAcpSpecSessionStore(),
            outbound=outbound,
            context_attachment=make_attachment(),
            memory_extractor_factory=lambda _workspace, **_kwargs: extractor,
        )
        session_id = await new_session(adapter, tmp_path)
        task = asyncio.create_task(rpc(adapter, prompt_request(session_id, "Fix the rattle.", "p-1")))
        permission = await asyncio.wait_for(outbound.wait_for_request("session/request_permission"), timeout=5)
        outbound.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": answer}})
        return await asyncio.wait_for(task, timeout=5)

    return extractor, asyncio.run(scenario())


def _outcomes(extractor: _Recording) -> list[ml.Outcome]:
    return [outcome for turn in extractor.submitted for outcome in turn.outcomes]


CITED = f"The lesson [memory:{ITEM}@1] applies.\nTEST pytest tests/test_lens.py\n"


@pytest.mark.parametrize(("code", "verdict"), [(0, "passed"), (1, "failed")])
def test_the_cited_lesson_earns_its_outcome_from_the_approved_check(tmp_path: Path, code: int, verdict: str) -> None:
    extractor, _ = _turn(tmp_path, _PlanningRunner(CITED, code=code))
    (outcome,) = _outcomes(extractor)
    assert (outcome.item, outcome.version, outcome.verdict) == (ITEM, 1, verdict) and outcome.run_id.endswith(":1")
    assert extractor.full_submissions == 0  # CP1 (Fable finding 5): no summarizer, so only the outcomes are queued


@pytest.mark.parametrize("code", [2, 3, 4, 5, None])
def test_an_ineligible_exit_earns_nothing(tmp_path: Path, code: int | None) -> None:
    extractor, _ = _turn(tmp_path, _PlanningRunner(CITED, code=code))
    assert _outcomes(extractor) == []


@pytest.mark.parametrize(
    ("plan", "kwargs"),
    [
        (f"The lesson [memory:{ITEM}@2] applies.\nTEST pytest tests/test_lens.py\n", {}),  # a stale citation
        (f"The lesson [memory:{ITEM}@1] applies.\nTEST pytest tests/test_rim.py\n", {}),  # an unrelated check
        ("TEST pytest tests/test_lens.py\n", {"answer": f"done [memory:{ITEM}@1]"}),  # cited only in the completion copy
        (CITED, {"applied": CITED + "TEST pytest tests/test_jig.py\n"}),  # the applied bytes are not the approved artifact
        (CITED, {"applied": CITED + "Also tidy the notes.\n"}),  # the same TESTs, but not the approved bytes
    ],
    ids=["stale", "unrelated", "completion-only", "replaced", "replaced-same-tests"],
)
def test_no_outcome_without_the_exact_join(tmp_path: Path, plan: str, kwargs: dict[str, Any]) -> None:
    extractor, _ = _turn(tmp_path, _PlanningRunner(plan, code=0, **kwargs))
    assert _outcomes(extractor) == []


def test_a_rejected_plan_earns_nothing(tmp_path: Path) -> None:
    extractor, _ = _turn(tmp_path, _PlanningRunner(CITED, code=0), answer="reject")
    assert _outcomes(extractor) == []


def test_a_lesson_without_a_validation_link_earns_nothing(tmp_path: Path) -> None:
    extractor, _ = _turn(tmp_path, _PlanningRunner(CITED, code=0), linked=False)
    assert _outcomes(extractor) == []


@pytest.mark.parametrize("status", [AgentRunStatus.TERMINATED, AgentRunStatus.FAILED])
def test_a_run_that_did_not_complete_earns_nothing(tmp_path: Path, status: AgentRunStatus) -> None:
    extractor, _ = _turn(tmp_path, _PlanningRunner(CITED, code=0, status=status))
    assert _outcomes(extractor) == []


def test_a_fresh_turn_s_passing_approved_check_reaches_admission_as_its_validation_link() -> None:
    """Worked trace step 1: the approved TEST that passed is the evidence a lesson cites, and it carries the link."""
    from types import SimpleNamespace

    from tests.unit.acp.test_memory_extraction_wiring import RecordingExtractor, _summarizer

    plan = "TEST pytest tests/test_lens.py\n"
    extractor = RecordingExtractor()
    extractor.keyed = mx.digest
    attached = SimpleNamespace(
        memory_hooks=lambda: (_summarizer, lambda *args: None), memory_sources=lambda: (), memory_lineage=lambda run_id: ()
    )
    turn = SimpleNamespace(
        session_id="s",
        run_id="s:1",
        execution_mode=ExecutionMode.AGENT,
        attached=attached,
        served_memory=None,
        plan_citations=None,
        approved_plan=(hashlib.sha256(plan.encode()).hexdigest(), "approval-1"),
    )
    result = SimpleNamespace(
        run_id="s:1",
        plan_hash=hashlib.sha256(plan.encode()).hexdigest(),
        approval_id="approval-1",
        candidate_plan_text=plan,
        tool_calls=(AgentToolCall(tool_name="test_runner", summary="ran", exit_code=0, directive_ordinal=0),),
    )
    host = SimpleNamespace(_sessions={"s": SimpleNamespace(memory_extractor=extractor)})
    AcpDuplexAdapter._submit_memory(host, turn, "Fix the rattle.", result, "Done.")  # type: ignore[arg-type]
    (submitted,) = extractor.submitted
    assert submitted.work is not None and [e.check for e in submitted.work.evidence] == [ml.check_link(mx.digest, "p-1", LENS)]
    failing = SimpleNamespace(
        run_id="s:1",
        plan_hash=hashlib.sha256(plan.encode()).hexdigest(),
        approval_id="approval-1",
        candidate_plan_text=plan,
        tool_calls=(AgentToolCall(tool_name="test_runner", summary="ran", exit_code=1, directive_ordinal=0),),
    )
    AcpDuplexAdapter._submit_memory(host, turn, "Fix the rattle.", failing, "Done.")  # type: ignore[arg-type]
    assert extractor.submitted[-1].work is not None and [e.check for e in extractor.submitted[-1].work.evidence] == [None]
    unapproved = SimpleNamespace(**{**vars(turn), "approved_plan": None})
    AcpDuplexAdapter._submit_memory(host, unapproved, "Fix the rattle.", result, "Done.")  # type: ignore[arg-type]
    assert extractor.submitted[-1].work is not None and [e.check for e in extractor.submitted[-1].work.evidence] == [None]


def test_a_fault_in_the_join_never_costs_the_turn_its_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """CP1 (Fable finding 4): the join's own fault is logged and the turn's extraction still goes to the worker."""
    from types import SimpleNamespace

    from optimus.acp import spec
    from tests.unit.acp.test_memory_extraction_wiring import RecordingExtractor, _summarizer

    def broken(*_args: Any) -> Any:
        raise RuntimeError("join broke")

    monkeypatch.setattr(spec, "_learning", broken)
    extractor = RecordingExtractor()
    attached = SimpleNamespace(
        memory_hooks=lambda: (_summarizer, lambda *args: None), memory_sources=lambda: (), memory_lineage=lambda run_id: ()
    )
    turn = SimpleNamespace(session_id="s", run_id="s:1", execution_mode=ExecutionMode.AGENT, attached=attached)
    result = SimpleNamespace(candidate_plan_text="", tool_calls=(AgentToolCall(tool_name="test_runner", summary="ran", exit_code=0),))
    host = SimpleNamespace(_sessions={"s": SimpleNamespace(memory_extractor=extractor)})
    AcpDuplexAdapter._submit_memory(host, turn, "Fix the rattle.", result, "Done.")  # type: ignore[arg-type]
    (submitted,) = extractor.submitted
    assert submitted.work is not None and submitted.outcomes == ()


def test_one_approval_through_stored_plan_execution_into_settlement(tmp_path: Path) -> None:
    """Codex CP1 (on Fable finding 10): the real runner plans, the approval replays the stored plan, its TEST runs through the
    real toolbox, and the settled result (not a double's fabricated calls) earns the cited lesson's outcome."""
    from subprocess import CompletedProcess
    from types import SimpleNamespace

    from optimus.acp import spec
    from optimus.agent.models import AgentApproval, AgentRunRequest
    from optimus.agent.runner import AgentRunner
    from optimus.agent.state_store import InMemoryAgentStateStore
    from optimus.context import memory_serving
    from tests.unit.agent.test_runner import FakeGatewayClient

    plan = CITED
    runner = AgentRunner(
        gateway_client=FakeGatewayClient(plan),
        model="glm-5.2",
        state_store=InMemoryAgentStateStore(),
        shell_runner=lambda command: CompletedProcess(command, 0, "1 passed", ""),
    )
    request = AgentRunRequest(run_id="s:2", task="Fix the rattle.", execution_mode=ExecutionMode.AGENT, workspace_root=tmp_path)
    planned = runner.run(request)
    applied = runner.run(
        request.model_copy(update={"approval": AgentApproval(approved=True, approval_id="approval-1", plan_hash=planned.plan_hash)})
    )
    assert applied.status is AgentRunStatus.COMPLETED and [c.directive_ordinal for c in applied.tool_calls] == [0]
    link = ml.check_link(mx.digest, "p-1", LENS)
    lesson = memory_serving.ServedMemory("p-1", ITEM, 1, "agent-derived", "lesson", "project", "t", "A felt ring.", ())
    served = memory_serving.ServedSet((), (lesson,), checks=((ITEM, 1, (link,), "7-0"),), epoch="")
    turn = SimpleNamespace(
        run_id="s:2",
        execution_mode=ExecutionMode.AGENT,
        approved_plan=(planned.plan_hash, "approval-1"),
        plan_citations=(planned.plan_hash, ((ITEM, 1),)),
        served_memory=served,
    )
    extractor = SimpleNamespace(store=SimpleNamespace(project="p-1"), keyed=mx.digest)
    checks, (outcome,) = spec._learning(turn, applied, extractor)
    assert spec._learning(SimpleNamespace(**{**vars(turn), "run_id": "s:9"}), applied, extractor) == ({}, ())  # another run's result
    other_approval = SimpleNamespace(**{**vars(turn), "approved_plan": (planned.plan_hash, "approval-2")})
    assert spec._learning(other_approval, applied, extractor) == ({}, ())  # the result applied another approval
    assert applied.approval_id == "approval-1" and "approval_id" not in applied.model_dump()
    assert (outcome.item, outcome.verdict, outcome.credit, outcome.stream_id) == (ITEM, "passed", True, "7-0") and list(checks) == [0]
