"""Plan 12.2 Task 2: runner producers report real starts and terminals to the turn lifecycle.

Each approved READ, WRITE and TEST takes a lease immediately before its producer runs and publishes
one terminal. The known WRITE and TEST operations are registered before anything executes, so a
cancellation suppresses whatever has not started and the settled effect stays exact. Cancellation
never interrupts an operation that is already running.
"""

from __future__ import annotations

import hashlib
from decimal import Decimal
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest

from optimus.acp.lifecycle import DirectiveKind, StartLease, TurnControl
from optimus.acp.settlement import EffectState
from optimus.agent import tools as agent_tools
from optimus.agent.directives import bind_write_base
from optimus.agent.models import AgentApproval, AgentRunRequest, AgentRunStatus
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.guardrails.permissions import ToolSurface
from optimus.guardrails.pre_tool import PreToolRequest, PreToolResult, PreToolVerdict
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.state import AgentState, RuntimeContext
from tests.unit.agent.test_runner import directory_alias as directory_alias

WRITE_THEN_TEST = "WRITE example.py\nnew\nTEST pytest -q"


class _PlanGateway:
    def __init__(self, plan_text: str) -> None:
        self._plan_text = plan_text

    def create_response(self, *, model: str, input_text: str, metadata: dict[str, Any] | None = None) -> GatewayResponse:
        del model, input_text, metadata
        return GatewayResponse(
            response_id="resp-1",
            output_text=self._plan_text,
            gateway_usage=GatewayUsage(
                gateway_request_id="gw-1",
                provider="test",
                billing_units=1,
                cost_usd=Decimal("0.001"),
            ),
            raw={"id": "resp-1"},
        )


class _RecordingControl(TurnControl):
    """The real TurnControl, plus an ordered log of its calls and of producer runs.

    ``cancel_after_write`` cancels the turn right after the WRITE's terminal is published, before
    the TEST's lease: the window in which cancellation leaves a stale COMPLETE behind.
    """

    def __init__(self, *, cancel_after_write: bool = False) -> None:
        super().__init__(session_id="sess-1", turn_seq=1)
        self.events: list[tuple[str, ...]] = []
        self._cancel_after_write = cancel_after_write

    def register_operations(self, directives: Any) -> None:
        for kind, operation_id in directives:
            self.events.append(("register", kind.value, operation_id))
        super().register_operations(directives)

    def try_start(self, operation_kind: Any, operation_id: str) -> StartLease:
        lease = super().try_start(operation_kind, operation_id)
        if isinstance(operation_kind, DirectiveKind):
            self.events.append(("start", operation_kind.value, operation_id, str(lease.granted)))
        return lease

    def complete_directive(self, kind: DirectiveKind, operation_id: str, terminal: str) -> None:
        self.events.append(("complete", kind.value, operation_id, terminal))
        super().complete_directive(kind, operation_id, terminal)
        if self._cancel_after_write and kind is DirectiveKind.WRITE:
            self.request_session_cancel()

    def ids(self, action: str, kind: DirectiveKind) -> list[str]:
        return [event[2] for event in self.events if event[0] == action and event[1] == kind.value]

    def terminal(self, kind: DirectiveKind, operation_id: str) -> str | None:
        return self.directive_state(kind, operation_id)


class _Shell:
    def __init__(self, control: _RecordingControl | None = None, *, returncode: int = 0) -> None:
        self.commands: list[list[str]] = []
        self._control = control
        self._returncode = returncode

    def __call__(self, command: list[str]) -> CompletedProcess[str]:
        self.commands.append(command)
        if self._control is not None:
            self._control.events.append(("produce", "test"))
        return CompletedProcess(command, self._returncode, "out", "")


class _BlockWrites:
    """A real pre-tool guard verdict: file writes are blocked, everything else is allowed."""

    def check(self, request: PreToolRequest) -> PreToolResult:
        if request.tool_surface is ToolSurface.FILE_WRITE and request.approval_granted:
            return PreToolResult(verdict=PreToolVerdict.BLOCK, rule_id="test.block-writes", reason="writes are blocked")
        return PreToolResult(verdict=PreToolVerdict.ALLOW, rule_id="test.allow", reason="allowed")


def _approved(tmp_path: Path, plan_text: str, shell: _Shell, *, guard: Any = None) -> tuple[AgentRunner, AgentRunRequest]:
    runner = AgentRunner(
        gateway_client=_PlanGateway(plan_text),
        model="test-model",
        guard=guard,
        state_store=InMemoryAgentStateStore(),
        shell_runner=shell,
    )
    base: dict[str, Any] = {
        "run_id": "run-1",
        "session_id": "sess-1",
        "task": "Change example.py",
        "execution_mode": ExecutionMode.AGENT,
        "workspace_root": tmp_path,
    }
    plan = runner.run(AgentRunRequest(**base))
    assert plan.status is AgentRunStatus.AWAITING_APPROVAL
    approval = AgentApproval(approved=True, approval_id="approval-1", plan_hash=plan.plan_hash)
    return runner, AgentRunRequest(**base, approval=approval)


def _record_writes(monkeypatch: pytest.MonkeyPatch, control: _RecordingControl) -> None:
    """Log the real write producer's run, so the lease order around it can be asserted."""
    original = agent_tools.guarded_write_file

    def recording_write(*args: Any, **kwargs: Any) -> None:
        control.events.append(("produce", "write"))
        original(*args, **kwargs)

    monkeypatch.setattr(agent_tools, "guarded_write_file", recording_write)


def _single(control: _RecordingControl, kind: DirectiveKind) -> str:
    (operation_id,) = control.ids("register", kind)
    return operation_id


def test_approved_write_and_test_publish_real_terminals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    shell = _Shell(control)
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, shell)
    _record_writes(monkeypatch, control)

    result = runner.run(request, operation_control=control)

    assert result.status is AgentRunStatus.COMPLETED
    write_id, test_id = _single(control, DirectiveKind.WRITE), _single(control, DirectiveKind.TEST)
    assert control.terminal(DirectiveKind.WRITE, write_id) == "succeeded"
    assert control.terminal(DirectiveKind.TEST, test_id) == "succeeded"
    assert control.refresh_effect_state() is EffectState.COMPLETE
    events = control.events
    # Both effectful operations are registered before anything starts.
    first_start = next(index for index, event in enumerate(events) if event[0] == "start")
    registered_before = {event[2] for event in events[:first_start] if event[0] == "register"}
    assert {write_id, test_id} <= registered_before
    # Each lease is taken immediately before its producer, and its terminal immediately after.
    write_start = events.index(("start", "write", write_id, "True"))
    assert events[write_start + 1] == ("produce", "write")
    assert events[write_start + 2] == ("complete", "write", write_id, "succeeded")
    test_start = events.index(("start", "test", test_id, "True"))
    assert events[test_start + 1] == ("produce", "test")
    assert events[test_start + 2] == ("complete", "test", test_id, "succeeded")


def test_implicit_pre_write_read_has_its_own_lease(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    runner, request = _approved(tmp_path, "READ example.py\n" + WRITE_THEN_TEST, _Shell(control))

    runner.run(request, operation_control=control)

    read_ids = control.ids("start", DirectiveKind.READ)
    assert len(read_ids) == 2
    assert len(set(read_ids)) == 2
    assert all(control.terminal(DirectiveKind.READ, operation_id) == "succeeded" for operation_id in read_ids)


def test_cancel_before_approved_execution_starts_no_producer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    shell = _Shell(control)
    runner, request = _approved(tmp_path, "READ example.py\n" + WRITE_THEN_TEST, shell)
    _record_writes(monkeypatch, control)
    control.request_session_cancel()

    result = runner.run(request, operation_control=control)

    assert result.status is AgentRunStatus.TERMINATED
    assert result.stop_reason == "cancelled"
    assert result.mutation_count == 0
    assert not any(event[0] == "produce" for event in control.events)
    assert shell.commands == []
    assert (tmp_path / "example.py").read_text(encoding="utf-8") == "old\n"
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "suppressed"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.refresh_effect_state() is EffectState.NONE


def test_cancel_between_write_and_test_keeps_the_write_and_suppresses_the_test(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    # The cancel lands after the WRITE's terminal and before the TEST's lease, so no later
    # complete_directive recomputes the effect: only refresh_effect_state() can settle PARTIAL.
    control = _RecordingControl(cancel_after_write=True)
    shell = _Shell(control)
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, shell)

    result = runner.run(request, operation_control=control)

    assert result.status is AgentRunStatus.TERMINATED
    assert result.stop_reason == "cancelled"
    assert result.mutation_count == 1
    assert (tmp_path / "example.py").read_text(encoding="utf-8") == "new\n"  # #410: the existing final newline is kept
    assert shell.commands == []
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "succeeded"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.refresh_effect_state() is EffectState.PARTIAL


def test_non_zero_test_exit_counts_as_executed(tmp_path: Path) -> None:
    control = _RecordingControl()
    shell = _Shell(control, returncode=1)
    runner, request = _approved(tmp_path, "TEST pytest -q", shell)

    result = runner.run(request, operation_control=control)

    assert shell.commands == [["pytest", "-q"]]
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "succeeded"
    assert [call.summary for call in result.tool_calls] == ["ran pytest -q exit=1"]
    assert control.refresh_effect_state() is EffectState.COMPLETE


def test_typed_guard_denial_before_the_write_is_no_effect(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    shell = _Shell(control)
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, shell, guard=_BlockWrites())

    result = runner.run(request, operation_control=control)

    assert (result.status, result.stop_reason) == (AgentRunStatus.FAILED, "WRITE_GUARD_REFUSED")  # #589: the turn ends
    assert (tmp_path / "example.py").read_text(encoding="utf-8") == "old\n"
    assert shell.commands == []
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "failed_no_effect"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.refresh_effect_state() is EffectState.NONE


def test_a_guard_refused_test_is_no_effect_and_suppresses_the_later_tests(tmp_path: Path) -> None:
    """#589: the shell guard refuses the first TEST (a confusable); it never ran, and the second never starts."""
    control = _RecordingControl()
    shell = _Shell(control)
    lookalike = "p" + chr(0x0443) + "test"  # Cyrillic u for y; a plain CJK name passes since #596
    runner, request = _approved(tmp_path, f"TEST pytest tests/{lookalike}.py\nTEST pytest -q", shell)

    result = runner.run(request, operation_control=control)

    assert (result.status, result.stop_reason) == (AgentRunStatus.FAILED, "TEST_GUARD_REFUSED")
    assert shell.commands == []
    first, second = control.ids("register", DirectiveKind.TEST)
    assert control.terminal(DirectiveKind.TEST, first) == "failed_no_effect"
    assert control.terminal(DirectiveKind.TEST, second) == "suppressed"
    assert control.refresh_effect_state() is EffectState.NONE


def test_a_guard_refused_test_after_an_applied_write_counts_the_write(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    lookalike = "p" + chr(0x0443) + "test"  # Cyrillic u for y
    runner, request = _approved(tmp_path, f"WRITE example.py\nnew\nTEST pytest tests/{lookalike}.py", _Shell(control))

    result = runner.run(request, operation_control=control)

    assert (result.stop_reason, result.mutation_count) == ("TEST_GUARD_REFUSED", 1)
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "succeeded"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "failed_no_effect"
    assert control.refresh_effect_state() is EffectState.PARTIAL


def test_a_guard_refused_read_before_write_suppresses_the_write_and_tests(tmp_path: Path, directory_alias) -> None:
    (tmp_path / "secrets").mkdir()
    credential = tmp_path / "secrets" / "example.py"
    credential.write_text("KEY=value\n", encoding="utf-8")
    (tmp_path / "alias").mkdir()
    (tmp_path / "alias" / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    shell = _Shell(control)
    runner, request = _approved(tmp_path, "WRITE alias/example.py\nnew\nTEST pytest -q", shell)
    (tmp_path / "alias" / "example.py").unlink()
    (tmp_path / "alias").rmdir()
    directory_alias(tmp_path / "alias", tmp_path / "secrets")

    result = runner.run(request, operation_control=control)

    assert (result.status, result.stop_reason) == (AgentRunStatus.FAILED, "WRITE_GUARD_REFUSED")
    assert credential.read_text(encoding="utf-8") == "KEY=value\n"
    assert shell.commands == []
    [read_id] = control.ids("start", DirectiveKind.READ)
    assert control.terminal(DirectiveKind.READ, read_id) == "failed_no_effect"
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "suppressed"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.refresh_effect_state() is EffectState.NONE


def test_a_refused_start_without_cancellation_fails_loudly(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    control = _RecordingControl()
    shell = _Shell(control)
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, shell)
    # The same identity already settled on this control, and nothing cancelled the turn: a refused
    # start is then a duplicate, which must not be reported as a cancellation.
    write_id = "run-1:approved:write:0"
    assert control.try_start(DirectiveKind.WRITE, write_id).granted is True
    control.complete_directive(DirectiveKind.WRITE, write_id, "succeeded")

    with pytest.raises(RuntimeError, match="refused a start"):
        runner.run(request, operation_control=control)

    assert control.halt_requested() is False
    assert shell.commands == []
    assert (tmp_path / "example.py").read_text(encoding="utf-8") == "old\n"


@pytest.mark.parametrize(
    "error",
    [OSError("disk full"), PermissionError("denied by the operating system")],
    ids=["os-error", "untyped-permission-error"],
)
def test_failure_after_a_write_may_have_started_is_indeterminate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    control = _RecordingControl()
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, _Shell(control))

    def failing(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(agent_tools, "guarded_write_file", failing)

    result = runner.run(request, operation_control=control)  # #689: a stated stop, not an exception out of the run

    assert result.stop_reason == "WRITE_DIRECTIVE_NOT_EXECUTED" and result.mutation_count == 0
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "failed_effect_unknown"
    assert control.refresh_effect_state() is EffectState.INDETERMINATE


def test_test_runner_failure_after_start_is_indeterminate(tmp_path: Path) -> None:
    control = _RecordingControl()

    def broken_shell(command: list[str]) -> CompletedProcess[str]:
        raise OSError("runner crashed")

    runner = AgentRunner(
        gateway_client=_PlanGateway("TEST pytest -q"),
        model="test-model",
        state_store=InMemoryAgentStateStore(),
        shell_runner=broken_shell,
    )
    base: dict[str, Any] = {
        "run_id": "run-1",
        "session_id": "sess-1",
        "task": "Run tests",
        "execution_mode": ExecutionMode.AGENT,
        "workspace_root": tmp_path,
    }
    plan = runner.run(AgentRunRequest(**base))
    approval = AgentApproval(approved=True, approval_id="approval-1", plan_hash=plan.plan_hash)

    result = runner.run(AgentRunRequest(**base, approval=approval), operation_control=control)

    assert result.stop_reason == "TEST_STOP_UNCONFIRMED"  # #700: a typed stop, no longer an exception out of the turn

    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "failed_effect_unknown"
    assert control.refresh_effect_state() is EffectState.INDETERMINATE


def test_operation_ids_are_per_call_deterministic_and_distinct(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("a\n", encoding="utf-8")
    plan_text = "READ a.py\nREAD a.py\nWRITE a.py\nnew\nTEST pytest -q\nTEST pytest -q"
    first, second = _RecordingControl(), _RecordingControl()
    runner, request = _approved(tmp_path, plan_text, _Shell())

    runner.run(request, operation_control=first)
    (tmp_path / "a.py").write_text("a\n", encoding="utf-8")
    runner.run(request, operation_control=second)

    started = [(event[1], event[2]) for event in first.events if event[0] == "start"]
    assert len(started) == len(set(started)) == 6  # two plan reads, one pre-write read, a write, two tests
    assert started == [(event[1], event[2]) for event in second.events if event[0] == "start"]
    assert all(operation_id.startswith("run-1:") for _kind, operation_id in started)


def test_runs_without_a_control_keep_their_behavior(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_text("old\n", encoding="utf-8")
    shell = _Shell()
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, shell)

    result = runner.run(request)

    assert result.status is AgentRunStatus.COMPLETED
    assert result.mutation_count == 1
    assert (tmp_path / "example.py").read_text(encoding="utf-8") == "new\n"  # #410: the existing final newline is kept
    assert shell.commands == [["pytest", "-q"]]


def test_unreachable_pre_approved_branch_threads_the_control(tmp_path: Path) -> None:
    """``_finish_agent_planning``'s approved branch is unreachable through ``run()``: every approved
    Agent request takes the stored-plan path. Its wiring is still pinned so a future caller is exact."""
    (tmp_path / "example.py").write_bytes(b"old\n")
    source = hashlib.sha256(b"old\n").hexdigest()
    control = _RecordingControl()
    shell = _Shell(control)
    runner = AgentRunner(
        gateway_client=_PlanGateway(WRITE_THEN_TEST),
        model="test-model",
        state_store=InMemoryAgentStateStore(),
        shell_runner=shell,
    )
    plan_hash = hashlib.sha256(bind_write_base(WRITE_THEN_TEST, base=source).encode("utf-8")).hexdigest()
    request = AgentRunRequest(
        run_id="run-1",
        session_id="sess-1",
        task="Change example.py",
        execution_mode=ExecutionMode.AGENT,
        workspace_root=tmp_path,
        approval=AgentApproval(approved=True, approval_id="approval-1", plan_hash=plan_hash),
    )
    context = RuntimeContext(execution_mode=ExecutionMode.AGENT, state=AgentState.PLANNING)
    toolbox = agent_tools.AgentToolbox.for_workspace(workspace_root=tmp_path, context=context, run_id="run-1")

    result = runner._finish_agent_planning(  # noqa: SLF001
        request=request,
        context=context,
        toolbox=toolbox,
        tool_calls=[],
        output_text=WRITE_THEN_TEST,
        total_cost_usd=Decimal("0"),
        gateway_request_id="gw-1",
        gateway_request_ids=("gw-1",),
        planning_turns=1,
        provider="test",
        operation_control=control,
        bound_plan_text=bind_write_base(WRITE_THEN_TEST, base=source),
        planned_destination=tmp_path.resolve() / "example.py",
    )

    assert result.status is AgentRunStatus.COMPLETED
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "succeeded"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "succeeded"
    assert control.refresh_effect_state() is EffectState.COMPLETE


# --- #410: byte-faithful WRITE, and the typed refusal of a mixed-ending target (design v3, R4 and R7) ---------------

_REFUSAL_TEXT = (
    "example.py has mixed line endings, which Optimus does not rewrite. This WRITE did not change the file. "
    "No subsequent TEST directives from this plan ran."
)


def test_the_387_task_writes_the_crlf_seed_byte_for_byte(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_bytes(b"# greeting\r\nprint('hello world')\r\n")
    runner, request = _approved(tmp_path, "READ example.py\nWRITE example.py\n# hello optimus\nprint('hello world')", _Shell())

    result = runner.run(request)

    assert result.status is AgentRunStatus.COMPLETED
    assert (tmp_path / "example.py").read_bytes() == b"# hello optimus\r\nprint('hello world')\r\n"


def test_a_mixed_target_is_a_typed_refusal_before_any_test(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_bytes(b"a\r\nb\n")
    control = _RecordingControl()
    shell = _Shell(control)
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, shell)

    result = runner.run(request, operation_control=control)

    assert (result.status, result.stop_reason, result.output_text) == (AgentRunStatus.FAILED, "WRITE_LINE_ENDINGS_MIXED", _REFUSAL_TEXT)
    assert (result.mutation_count, result.total_cost_usd, result.cost_complete) == (0, Decimal("0.001"), True)
    assert shell.commands == []
    assert (tmp_path / "example.py").read_bytes() == b"a\r\nb\n"
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "failed_no_effect"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.refresh_effect_state() is EffectState.NONE


def test_the_unreachable_pre_approved_branch_refuses_the_same_way(tmp_path: Path) -> None:
    (tmp_path / "example.py").write_bytes(b"a\r\nb\n")
    source = hashlib.sha256(b"a\r\nb\n").hexdigest()
    control = _RecordingControl()
    shell = _Shell(control)
    runner = AgentRunner(
        gateway_client=_PlanGateway(WRITE_THEN_TEST), model="test-model", state_store=InMemoryAgentStateStore(), shell_runner=shell
    )
    plan_hash = hashlib.sha256(bind_write_base(WRITE_THEN_TEST, base=source).encode("utf-8")).hexdigest()
    request = AgentRunRequest(
        run_id="run-1",
        session_id="sess-1",
        task="Change example.py",
        execution_mode=ExecutionMode.AGENT,
        workspace_root=tmp_path,
        approval=AgentApproval(approved=True, approval_id="approval-1", plan_hash=plan_hash),
    )
    context = RuntimeContext(execution_mode=ExecutionMode.AGENT, state=AgentState.PLANNING)
    toolbox = agent_tools.AgentToolbox.for_workspace(workspace_root=tmp_path, context=context, run_id="run-1")

    result = runner._finish_agent_planning(  # noqa: SLF001
        request=request,
        context=context,
        toolbox=toolbox,
        tool_calls=[],
        output_text=WRITE_THEN_TEST,
        total_cost_usd=Decimal("0.002"),
        gateway_request_id="gw-1",
        gateway_request_ids=("gw-1",),
        planning_turns=1,
        provider="test",
        operation_control=control,
        bound_plan_text=bind_write_base(WRITE_THEN_TEST, base=source),
        planned_destination=tmp_path.resolve() / "example.py",
    )

    assert (result.status, result.stop_reason, result.output_text) == (AgentRunStatus.FAILED, "WRITE_LINE_ENDINGS_MIXED", _REFUSAL_TEXT)
    assert (result.mutation_count, result.total_cost_usd) == (0, Decimal("0.002"))
    assert shell.commands == []
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "failed_no_effect"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"


class _ScriptedPlans:
    def __init__(self, *texts: str) -> None:
        self._texts = list(texts)

    def create_response(self, *, model: str, input_text: str, metadata: dict[str, Any] | None = None) -> GatewayResponse:
        del model, input_text, metadata
        text = self._texts.pop(0)
        return GatewayResponse(
            response_id=f"resp-{len(self._texts)}",
            output_text=text,
            gateway_usage=GatewayUsage(
                gateway_request_id=f"gw-{len(self._texts)}", provider="test", billing_units=1, cost_usd=Decimal("0.001")
            ),
            raw={"id": "resp"},
        )


class _ApprovingMcp:
    """A write-classified client MCP tool whose one call is approved and dispatched (as in the #400 control)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def requires_write_approval(self, server: str, tool: str) -> bool:
        return True

    def call_tool(self, server: str, tool: str, arguments: dict, *, one_call_approval: str | None = None):
        from optimus.agent.models import AgentMcpToolOutput, AgentToolCall

        self.calls.append((server, tool))
        return (
            AgentMcpToolOutput(server_name=server, tool_name=tool, text='{"ok":true}'),
            AgentToolCall(tool_name="mcp_call", summary="called", authorization_outcome="ALLOW"),
        )


class _Broker:
    def request_write(self, request: Any) -> Any:
        return type("Approval", (), {"token": "one-call-token"})()


def test_the_refusal_never_denies_an_earlier_mcp_effect(tmp_path: Path) -> None:
    """Round 49, correction 4: an approved, dispatched MCP write on a planning turn stays reported; the refusal
    speaks only for this WRITE and the TESTs after it."""
    (tmp_path / "example.py").write_bytes(b"a\r\nb\n")
    service = _ApprovingMcp()
    runner = AgentRunner(
        gateway_client=_ScriptedPlans("MCP_CALL tools write {}", "OBSERVE: the file\nREAD: example.py#bytes=0:5\n", WRITE_THEN_TEST),
        model="test-model",
        state_store=InMemoryAgentStateStore(),
        shell_runner=_Shell(),
    )
    base: dict[str, Any] = {
        "run_id": "run-1",
        "session_id": "sess-1",
        "task": "Change example.py",
        "execution_mode": ExecutionMode.AGENT,
        "workspace_root": tmp_path,
    }
    plan = runner.run(AgentRunRequest(**base), client_mcp_service=service, mcp_permission_broker=_Broker())
    assert plan.status is AgentRunStatus.AWAITING_APPROVAL and service.calls == [("tools", "write")]

    result = runner.run(AgentRunRequest(**base, approval=AgentApproval(approved=True, approval_id="approval-1", plan_hash=plan.plan_hash)))

    assert result.output_text == _REFUSAL_TEXT
    assert "Nothing" not in result.output_text and "no change" not in result.output_text.lower()


@pytest.mark.parametrize("failure", ["not-utf8", "removed"])
def test_a_failed_read_before_a_write_settles_every_operation_with_no_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """#689: the read before a WRITE fails, so nothing is written: READ failed_no_effect, WRITE and TEST suppressed."""
    control = _RecordingControl()
    (tmp_path / "example.py").write_text("old\n")
    runner, request = _approved(tmp_path, WRITE_THEN_TEST, _Shell(control))
    if failure == "not-utf8":
        (tmp_path / "example.py").write_bytes(bytes([0x63, 0x61, 0x66, 0xE9, 0x0A]))
    else:
        real = agent_tools.AgentToolbox.read_file

        def removed_first(self: Any, path: Any, **kwargs: Any) -> Any:
            Path(path).unlink()
            return real(self, path, **kwargs)

        monkeypatch.setattr(agent_tools.AgentToolbox, "read_file", removed_first)

    result = runner.run(request, operation_control=control)

    assert result.stop_reason == "WRITE_DIRECTIVE_NOT_EXECUTED" and result.mutation_count == 0
    assert control.terminal(DirectiveKind.READ, _single(control, DirectiveKind.READ)) == "failed_no_effect"
    assert control.terminal(DirectiveKind.WRITE, _single(control, DirectiveKind.WRITE)) == "suppressed"
    assert control.terminal(DirectiveKind.TEST, _single(control, DirectiveKind.TEST)) == "suppressed"
    assert control.refresh_effect_state() is EffectState.NONE
