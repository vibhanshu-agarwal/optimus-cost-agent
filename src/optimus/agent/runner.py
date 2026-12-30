from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import subprocess
import time
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import CancelledError
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from redis.exceptions import RedisError

from optimus.agent.directives import (
    AgentDirectiveParseError,
    AgentDirectivePathError,
    AgentEditDirective,
    AgentWriteDirective,
    bind_edit_base,
    bind_recipes,
    bind_write_base,
    parse_agent_plan,
    parse_index_tool_reply,
)
from optimus.agent.edits import EditNotApplicable, apply_edit_blocks, edit_failure_text
from optimus.agent.index_turn import (
    LIMIT_NOTICE,
    LIMIT_OBSERVATION,
    MAX_INDEX_ROUNDS,
    IndexBlock,
    dependency_evidence,
    keep_newest,
    render_blocks,
    run_index_tools,
)
from optimus.agent.models import (
    GUARD_REFUSAL_TEXTS,
    NATIVE_CHECK_UNAVAILABLE,
    PLAN_STORE_UNAVAILABLE,
    PLANNING_ANSWERED,
    PLANNING_WRITE_GUARD_BLOCKED,
    TEST_GUARD_REFUSED,
    TEST_STOP_REASONS,
    WRITE_GUARD_REFUSED,
    AgentApproval,
    AgentRunRequest,
    AgentRunResult,
    AgentRunStatus,
    AgentToolCall,
    ContextPacker,
)
from optimus.agent.operation_control import TurnOperationControl
from optimus.agent.prompts import build_agent_planner_input, build_indexed_chat_input, indexed_chat_prefix
from optimus.agent.state_store import (
    DEPENDENCY_RECEIPT_RECORD_VERSION,
    NO_DEPENDENCY_RECEIPT,
    QUOTED_PATHS_RECORD_VERSION,
    RESOLVED_DESTINATION_RECORD_VERSION,
    AgentPlanRecord,
    AgentStateStore,
    InMemoryAgentStateStore,
    PlanRecordUnreadable,
    store_error_class,
)
from optimus.agent.tools import AgentToolbox, GuardDenied, format_test_command
from optimus.agent.workspace_context import (
    WorkspaceContextResult,
    WorkspaceReferenceStatus,
    assemble_workspace_context_for_prompt,
)
from optimus.context.dependency_native import NativeChecks, NativeUnavailable
from optimus.gateway.attempts import (
    ROUTE_STOPPED_NO_RETRY,
    AttemptIntegrityError,
    ProviderAttempt,
    attempts_from_failure,
    attempts_from_response,
    first_error,
    gateway_registry_mismatch_text,
    is_gateway_registry_mismatch,
    is_input_capacity_refusal,
    is_preflight_refusal,
    stops_experimental_route,
)
from optimus.gateway.client import CaptureIntent, GatewayClient, capturing
from optimus.gateway.errors import GatewayFailureFacts
from optimus.gateway.models import GatewayUsage
from optimus.guardrails.native_recipe import parse_recipe
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.guardrails.runtime_tree import has_runtime_component, resolve_target, target_reserved
from optimus.redis.async_bridge import RedisLoopOwnerClosed
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.mutation import MutationForbidden
from optimus.runtime.process_tree import CommandStopped
from optimus.runtime.state import AgentState, AwaitingApproval, RuntimeContext, StateTransition, TransitionValidator
from optimus.skills.registry import SkillRegistry
from optimus.telemetry.events import TelemetryEvent
from optimus.tools.line_endings import fit_body_to_file, write_line_endings_mixed_text
from optimus.tools.mutation_tools import (
    ABSENT,
    DEFAULT_TEST_DEADLINE_SECONDS,
    WriteDestinationChanged,
    WriteFailed,
    WriteRefused,
    WriteSourceChanged,
    in_state,
)
from optimus.usage.accounting import UsageAccountingService
from optimus.usage.turn_settlement import ReceiptConflictError, StageReceipt, publish_accounting_conflict

if TYPE_CHECKING:
    from optimus.agent.planning_loop import (
        EscalationGrant,
        EscalationRefusal,
        PlanningCheckInCallback,
        PlanningEscalation,
        PlanningEscalationCallback,
        PlanningProgressObserver,
    )
    from optimus.gateway.route_binding import BoundRequest, RouteIdentity, TurnRouteBinder

WorkspaceContextObserver = Callable[[AgentRunRequest, WorkspaceContextResult], None]
# Diagnostic only: receives `stage`, a lazy `correlation` and the classified `attempts` of one host request.
ProviderAttemptObserver = Callable[..., None]
_OVERSIZED_REQUIRED_CONTEXT_TRIGGER = "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


# Plan 12.1: visible corrective text for Chat's single-call terminal failures.
@dataclass(frozen=True)
class _ChatReply:
    answer: str
    cost_usd: Decimal
    unknown: int


def _chat_builder(
    request: AgentRunRequest, files: str, *, memory: Any, repo_map: str, index_results: str, tools_open: bool
) -> Callable[[str], str]:
    """Renders one Chat request around a history view. Without a context index it is the Plan 12.1 prompt, byte for byte."""

    def build(conversation_envelope: str) -> str:
        if memory is None:
            return build_agent_planner_input(
                request.task,
                workspace_context=files,
                conversation_envelope=conversation_envelope,
                advisory=True,
                memory_context=request.memory_context,
            )
        dependencies = getattr(memory, "dependencies", None)  # Plan 12.17 Task 4: the turn's dependency evidence, when it has any
        return build_indexed_chat_input(
            request.task,
            workspace_context=files,
            conversation_envelope=conversation_envelope,
            repo_map=repo_map,
            index_results=index_results,
            tools_enabled=tools_open,
            limit_observation="" if tools_open else LIMIT_OBSERVATION,
            memory_context=request.memory_context,
            dependency_context="" if dependencies is None else dependencies.section_text,
            deps_enabled=dependencies is not None,
        )

    return build


CHAT_FAILURE_MESSAGES: dict[str, str] = {
    "CHAT_EMPTY_ANSWER": "Chat received an empty answer from the model. Please rephrase the question or try again.",
    "CHAT_SEARCH_LIMIT_REACHED": "Chat stopped: the model kept asking to search after its limit of search rounds and gave no answer. Please narrow the question.",
    "CHAT_TOOL_ARGUMENT_REFUSED": (
        "Chat stopped: the model asked to search with control or invisible format characters, so nothing was run "
        "or shown. Please try again."
    ),
    "CHAT_GATEWAY_FAILURE": "Chat could not get an answer: the model gateway reported a failure. Please try again.",
    "CHAT_GATEWAY_COST_UNKNOWN": ("Chat stopped because the model gateway failed without reporting the call's cost. Please try again."),
    "CHAT_GATEWAY_REFUSED": (
        "Chat could not answer: the model gateway refused the request before sending it to any model, so nothing was charged."
    ),
    # Plan 12.2 closure: the adopted Gateway enforces no registry or another one (Codex 6249427656).
    # With the placeholder workspace; a Chat turn shows its own workspace (gateway_registry_mismatch_text).
    "CHAT_GATEWAY_REGISTRY_MISMATCH": gateway_registry_mismatch_text("CHAT_GATEWAY_REGISTRY_MISMATCH", None),
    "CHAT_NOTICE_UNDELIVERED": (
        "Chat could not answer: the required notice for this model could not be shown, so the request was not sent."
    ),
    "BUDGET_EXHAUSTED": ("Chat's answer exceeded this prompt's cost limit, so it is not shown. Try a narrower question."),
    "CHAT_HALTED": "Chat answer cancelled before it was shown.",
    "CHAT_OUTPUT_TRUNCATED": "This answer is incomplete: it reached the model's output limit.",
    "CHAT_OUTPUT_UNFINISHED": ("A content filter or a provider error ended the model's answer before it finished, so it is not shown."),
    "CHAT_CONTEXT_CAPACITY_EXCEEDED": (
        "Chat could not answer: the request would not fit the model's input capacity, even with a smaller view "
        "of the conversation. It was not sent. A shorter prompt or a narrower request that involves fewer "
        "workspace files may help. If earlier conversation history is the cause, start a new thread."
    ),
    # The Gateway's final guard refused the complete request as over the route's input capacity, with no
    # smaller view tried (release supplement V1; Codex's exact text, 2026-10-04).
    "CHAT_INPUT_CAPACITY_EXCEEDED": (
        "Chat could not answer because this request exceeds the model's input capacity. This request was not "
        "sent to a model. A shorter prompt or a narrower request involving fewer workspace files may help. If "
        "earlier conversation history is the cause, start a new thread. This thread stays open."
    ),
}

# r8 offline correction: the same failures when they prove the experimental test route stopped. The Gateway then
# admits no further request on that route while it runs, so these never suggest a retry. Same stop reasons.
_NO_RETRY = ROUTE_STOPPED_NO_RETRY
# How a planning stop that is the model's own reply settles the run; any other planning stop terminates it.
# #512: an answer is a completed run with no plan (the one place to change if it should settle failed instead).
PLANNING_STOP_SETTLEMENT = {
    "PLANNING_MODEL_REFUSED": (AgentRunStatus.FAILED, AgentRunStatus.FAILED.value),
    PLANNING_ANSWERED: (AgentRunStatus.COMPLETED, "COMPLETED"),
}
CHAT_ROUTE_STOPPED_MESSAGES: dict[str, str] = {
    "CHAT_GATEWAY_FAILURE": (
        "Chat could not get an answer: the model gateway refused the model's reply after the call was charged, "
        f"and this experimental route is now stopped. {_NO_RETRY}"
    ),
    "CHAT_GATEWAY_COST_UNKNOWN": (
        "Chat stopped because the model gateway failed without reporting the call's cost, and this experimental "
        f"route is now stopped. {_NO_RETRY}"
    ),
    # A later refusal proves only the stop and this request's free refusal, never the stop's cause (Codex review P2).
    # "experimental route", not "test route": ADR-023 shipped it for ordinary use (Codex round 40).
    "CHAT_GATEWAY_REFUSED": (
        "Chat could not answer: the model gateway has stopped this experimental route, so it refused this "
        f"request before it reached any model and nothing was charged. {_NO_RETRY}"
    ),
    # A summary this turn stopped the route, and the request then did not fit (#400, Codex round 41): no capacity
    # recovery can help while the route is stopped. Same stop reason.
    "CHAT_CONTEXT_CAPACITY_EXCEEDED": (
        "Chat could not answer: the request would not fit the model's input capacity, and the model gateway has "
        f"stopped this experimental route. It was not sent. {_NO_RETRY}"
    ),
}


@dataclass(frozen=True, slots=True)
class _RunScope:
    """What one `run` invocation owns: the sink its attempt receipts go to, the control its receipts
    are classified against (post-teardown) and the binder for its requests (Codex CP3 ruling R1/R4).
    It is passed down explicitly and never stored on the runner, which concurrent sessions share.
    `integrity_failure` is told the turn id whose charge the existing ledger refused, so that turn
    never reads complete (Fable CP3 correction-2 review MINOR-1). `model` is what this run sends: the turn's
    selected model under Auto (Plan 12.4 Task 4), else the runner's launch model; an escalation (#397) replaces
    `model` and `route` for the rest of the run."""

    model: str
    stage_receipts: Callable[[StageReceipt], None] | None = None
    operation_control: TurnOperationControl | None = None
    route: TurnRouteBinder | None = None
    integrity_failure: Callable[[str], None] | None = None
    model_stops: Callable[[str], None] | None = None
    recovery_escalation: PlanningEscalationCallback | None = None
    gateway_failure_facts: GatewayFailureFacts | None = None
    history_dropped: list[int] = field(default_factory=list)  # #555: one count, copied onto the run's result for session/prompt's notice

    def transport_abandoned(self) -> bool:
        return self.operation_control is not None and self.operation_control.transport_abandoned()


def _selection_text(request: AgentRunRequest) -> str:
    """What selects workspace files and skills (Plan 12.2 Task 9): an attached turn's exact selection
    text, never its summarized history; otherwise the task, as before."""
    return request.selection_text if request.selection_text is not None else request.task


class _DirectiveGate:
    """One run's lifecycle reporting for its READ, WRITE and TEST producers (Plan 12.2 Task 2).

    Operation identities come from the host run id, the phase and each operation's ordinal within
    this call, never from model text or shared runner state, so repeated paths and commands stay
    distinct and a repeated run reproduces the same identities. Without a control (non-ACP callers)
    every start is allowed and nothing is reported, which leaves those callers unchanged.
    """

    def __init__(self, control: TurnOperationControl | None, *, run_id: str, phase: str) -> None:
        self._control = control
        self._prefix = f"{run_id}:{phase}"
        self.run_id = run_id
        self.halted = False
        self.stopped: CommandStopped | None = None  # a TEST that timed out, was not contained or would not stop
        self.refused: WriteRefused | None = None  # a WRITE refused before any effect (#410)
        self.edit_failure: str | None = None  # an EDIT that could not be applied: nothing written, TESTs suppressed
        self.guard_refused: str | None = None  # #589: the stop code of an approved WRITE or TEST a guard refused
        self.write_failed = False  # #689: an approved WRITE's folder or file could not be written: TESTs suppressed

    def halt_requested(self) -> bool:
        return self._control is not None and self._control.halt_requested()

    def operation_id(self, label: str, ordinal: int) -> str:
        return f"{self._prefix}:{label}:{ordinal}"

    def register(self, operations: list[tuple[Any, str]]) -> None:
        if self._control is not None and operations:
            self._control.register_operations(operations)

    def start(self, kind: Any, operation_id: str) -> bool:
        if self._control is None:
            return True
        if self._control.try_start(kind, operation_id).granted:
            return True
        if not self._control.halt_requested():
            # The gate refuses new starts only after cancellation or transport loss. A refusal
            # without either means this identity already settled: a duplicate, not a cancellation.
            raise RuntimeError(f"operation {operation_id} was refused a start although the turn has not stopped")
        self.halted = True
        return False

    def complete(self, kind: Any, operation_id: str, terminal: str) -> None:
        if self._control is not None:
            self._control.complete_directive(kind, operation_id, terminal)


def _failure_terminal(exc: BaseException) -> str:
    # Only a typed guard denial proves an effectful producer never ran: MutationForbidden is raised
    # before any write or subprocess (the toolbox re-raises it as PermissionError, keeping it as the
    # cause). Any other failure after the lease may already have had an effect.
    if isinstance(exc, (WriteFailed, WriteSourceChanged)):
        # #691: its own account wins over its cause; a stale EDIT whose staging file could not be removed is an effect
        return "failed_no_effect" if exc.no_effect else "failed_effect_unknown"
    if isinstance(exc, (MutationForbidden, WriteRefused)) or isinstance(exc.__cause__, MutationForbidden):
        return "failed_no_effect"  # WriteRefused is raised before the write (#410)
    if isinstance(exc, CommandStopped) and exc.outcome == "not_started" and not exc.left_files:
        return "failed_no_effect"  # #700: Popen failed, so no process ever existed
    return "failed_effect_unknown"


def _run_gated(
    gate: _DirectiveGate,
    kind: Any,
    operation_id: str,
    producer: Callable[[], Any],
    *,
    effectful: bool,
) -> tuple[bool, Any]:
    """Run ``producer`` under the turn's lease and publish exactly one terminal for it.

    The lease is taken immediately before the producer; a denied lease returns ``(False, None)``
    without running it. A failure is re-raised after its terminal is published. A READ never has
    an effect, so its failures are always ``failed_no_effect``.
    """
    if not gate.start(kind, operation_id):
        return False, None
    try:
        result = producer()
    except BaseException as exc:
        gate.complete(kind, operation_id, _failure_terminal(exc) if effectful else "failed_no_effect")
        raise
    gate.complete(kind, operation_id, "succeeded")
    return True, result


def _guard_refused(gate: _DirectiveGate, code: str, exc: BaseException, *, suppress: Iterable[tuple[Any, str]] = ()) -> None:
    """#589: a guard refused an approved step before any effect. ``_run_gated`` settled it failed_no_effect; the plan
    stops, its unstarted steps in ``suppress`` are suppressed, and the cause is logged by type and the guard's fixed
    reason, never the path or command."""
    gate.guard_refused = code
    for kind, operation_id in suppress:
        gate.complete(kind, operation_id, "suppressed")
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    cause = exc.__cause__
    acp_debug_log(
        location="runner.py:guard_refusal",
        message="guard refused an approved step",
        data=lambda: {
            "directive": "TEST" if code == TEST_GUARD_REFUSED else "WRITE",
            "error_type": type(exc).__name__,
            "cause_type": None if cause is None else type(cause).__name__,
            "reason": str(exc),
        },
        hypothesis_id="P589-GUARD",
        run_id=gate.run_id,
        level=DiagnosticLevel.WARNING,
    )


def _log_planning_write_refusal(run_id: str, reason: str) -> None:
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    acp_debug_log(
        location="runner.py:planning_write_refusal",
        message="guard refused a planned file change",
        data=lambda: {"reason": reason},
        hypothesis_id="P759-PLANNING-WRITE-GUARD",
        run_id=run_id,
        level=DiagnosticLevel.WARNING,
    )


def _log_write_failure(run_id: str, failed: OSError | UnicodeDecodeError) -> None:
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    cause = failed.__cause__ if isinstance(failed, WriteFailed) and failed.__cause__ is not None else failed

    acp_debug_log(
        location="runner.py:write_failure",
        message="an approved WRITE could not be written",
        data=lambda: {
            "step": getattr(failed, "step", None),  # #691: which step of the staged write failed
            "error_type": type(cause).__name__,
            "errno": getattr(cause, "errno", None),
            "winerror": getattr(cause, "winerror", None),
        },
        hypothesis_id="P689-WRITE",
        run_id=run_id,
        level=DiagnosticLevel.WARNING,
    )


def _log_test_failure(run_id: str, failed: BaseException, *, program: str, step: str) -> None:
    """#700: why an approved TEST did not finish: the step, the error's type and numbers and the program's name, never its
    arguments or the environment."""
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    acp_debug_log(
        location="runner.py:test_failure",
        message="an approved TEST did not finish",
        data=lambda: {
            "step": step,
            "program": program,
            "error_type": type(failed).__name__,
            "errno": getattr(failed, "errno", None),
            "winerror": getattr(failed, "winerror", None),
        },
        hypothesis_id="P700-TEST",
        run_id=run_id,
        level=DiagnosticLevel.WARNING,
    )


class AgentRunner:
    """
    Represents an execution framework for running agent tasks.

    The `AgentRunner` class provides the main interface for managing and executing tasks
    within an agent-based framework. It initializes various optional components such as
    state storage, planning observers, shell runners, and evaluators that can be used
    to extend its functionality. The `run` method acts as the entry point for processing
    agent requests, either by executing a single step or iterating through a bounded loop
    until a completion condition is met. This class encapsulates the logic for managing
    goals, evaluating progress, and handling transitions between states.

    :ivar gateway_client: The client interface for communicating with the gateway
        server for task execution.
    :type gateway_client: GatewayClient
    :ivar model: The name of the language model used for generating agent responses.
    :type model: str
    :ivar guard: An optional guard instance for handling pre-tool execution checks.
    :type guard: PreToolGuard | None
    :ivar event_sink: An optional callable used to collect telemetry events.
    :type event_sink: Callable[[TelemetryEvent], None] | None
    :ivar state_store: Storage interface for maintaining the state of the agent during
        execution.
    :type state_store: AgentStateStore
    :ivar clock_ms: Callable that returns the current timestamp in milliseconds. Defaults
        to an internal epoch if not provided.
    :type clock_ms: Callable[[], int] | None
    :ivar shell_runner: Optional callable for running shell commands, used during the
        agent's operations.
    :type shell_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None
    :ivar workspace_context_observer: Observer that inspects workspace-related context
        during execution.
    :type workspace_context_observer: WorkspaceContextObserver | None
    :ivar usage_accounting: Service responsible for tracking and accounting usage
        costs.
    :type usage_accounting: UsageAccountingService | None
    :ivar planning_progress_observer: Observer for tracking planning progress during
        task execution.
    :type planning_progress_observer: PlanningProgressObserver | None
    """

    def __init__(
        self,
        *,
        gateway_client: GatewayClient,
        model: str,
        guard: PreToolGuard | None = None,
        event_sink: Callable[[TelemetryEvent], None] | None = None,
        state_store: AgentStateStore | None = None,
        clock_ms: Callable[[], int] | None = None,
        shell_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        workspace_context_observer: WorkspaceContextObserver | None = None,
        usage_accounting: UsageAccountingService | None = None,
        planning_progress_observer: PlanningProgressObserver | None = None,
        provider_attempt_observer: ProviderAttemptObserver | None = None,
        test_deadline_seconds: float = DEFAULT_TEST_DEADLINE_SECONDS,
        dependency_verifier: Callable[[str], str | None] | None = None,
        native_checks: NativeChecks | None = None,
    ) -> None:
        self._gateway_client = gateway_client
        self._model = model
        self._guard = guard
        self._event_sink = event_sink
        self._clock_ms = clock_ms or _epoch_ms
        self._state_store = state_store if state_store is not None else InMemoryAgentStateStore(clock_ms=self._clock_ms)
        self._shell_runner = shell_runner
        self._workspace_context_observer = workspace_context_observer
        self._usage_accounting = usage_accounting
        self._planning_progress_observer = planning_progress_observer
        self._provider_attempt_observer = provider_attempt_observer
        self._test_deadline_seconds = test_deadline_seconds
        # Plan 12.17 Task 4: the offline check of a stored plan's dependency receipt (no Gateway call); None refuses a bound plan
        self._dependency_verifier = dependency_verifier
        self._native_checks = native_checks
        self._transition_validator = TransitionValidator()

    @property
    def event_sink(self) -> Callable[[TelemetryEvent], None] | None:
        return self._event_sink

    def run(
        self,
        request: AgentRunRequest,
        *,
        planning_progress_observer: PlanningProgressObserver | None = None,
        client_mcp_service: object | None = None,
        mcp_permission_broker: object | None = None,
        halt_requested: Callable[[], bool] | None = None,
        operation_control: TurnOperationControl | None = None,
        context_packer: ContextPacker | None = None,
        stage_receipts: Callable[[StageReceipt], None] | None = None,
        route_binder: TurnRouteBinder | None = None,
        integrity_failure: Callable[[str], None] | None = None,
        recovery_checkin: PlanningCheckInCallback | None = None,
        turn_model: str | None = None,
        model_stops: Callable[[str], None] | None = None,
        recovery_escalation: PlanningEscalationCallback | None = None,
        gateway_failure_facts: GatewayFailureFacts | None = None,
    ) -> AgentRunResult:
        """`stage_receipts` receives every model attempt of this run, known or unknown, once (Plan 12.2
        Task 11). `route_binder` binds each request to the turn's captured trusted route; without it
        no binding is sent (registry enforcement inactive). `integrity_failure` receives this run's
        turn id when the existing ledger refuses one of its charges. `turn_model` is an Auto turn's selected
        model (Plan 12.4 Task 4), sent instead of the launch model; `model_stops` is told each model a failed
        request proved stopped, for the launch. `recovery_escalation` (#397) may move an interactive planning run
        to a stronger model once. All belong to this invocation alone."""
        observer = planning_progress_observer if planning_progress_observer is not None else self._planning_progress_observer
        model = turn_model if turn_model is not None else self._model
        # A bound turn's attached packer states the model its limits were taken for (Plan 12.4 Task 4); it must match too.
        packer_model = getattr(context_packer, "model_id", None)
        if route_binder is not None and (route_binder.identity.model_id != model or (packer_model is not None and packer_model != model)):
            # Imported only when a route is bound: the inactive path loads no route-binding module.
            from optimus.gateway.route_binding import RouteIdentityError

            raise RouteIdentityError("the turn's route or context limits are bound to a different model than this run sends")
        matched_skills = self._match_skills(request)
        scope = _RunScope(
            model=model,
            stage_receipts=stage_receipts,
            operation_control=operation_control,
            route=route_binder,
            integrity_failure=integrity_failure,
            model_stops=model_stops,
            recovery_escalation=recovery_escalation,
            gateway_failure_facts=gateway_failure_facts,
        )
        try:
            result = self._run_once(
                request,
                scope=scope,
                planning_progress_observer=observer,
                client_mcp_service=client_mcp_service,
                mcp_permission_broker=mcp_permission_broker,
                halt_requested=halt_requested,
                operation_control=operation_control,
                context_packer=context_packer,
                recovery_checkin=recovery_checkin,
            )
            if scope.history_dropped and scope.history_dropped[-1]:
                result = result.model_copy(update={"history_dropped": scope.history_dropped[-1]})
            self._emit_agent_run(
                request,
                result,
                matched_skills=matched_skills,
                operation_control=operation_control,
            )
            return result
        finally:
            # Narrow flush() protocol: flush a batching event sink (e.g. TelemetryFanout)
            # after the final agent_run event, and also on a controlled failure that
            # raises out of this method, so buffered telemetry is not silently dropped.
            # A trace-flush outcome must never affect what this method returns or raises.
            self._flush_event_sink()

    def _flush_event_sink(self) -> None:
        flush = getattr(self._event_sink, "flush", None)
        if callable(flush):
            flush()

    def _match_skills(self, request: AgentRunRequest) -> tuple[str, ...]:
        if not request.skill_paths:
            return ()
        registry = SkillRegistry.from_paths(tuple(request.skill_paths), event_sink=self._event_sink)
        matches = registry.match(
            run_id=request.run_id,
            session_id=request.session_id,
            task_text=_selection_text(request),
            changed_paths=(),
            execution_mode=request.execution_mode,
        )
        return tuple(match.manifest.name for match in matches)

    def _run_once(
        self,
        request: AgentRunRequest,
        *,
        scope: _RunScope,
        planning_progress_observer: PlanningProgressObserver | None = None,
        client_mcp_service: object | None = None,
        mcp_permission_broker: object | None = None,
        halt_requested: Callable[[], bool] | None = None,
        operation_control: TurnOperationControl | None = None,
        context_packer: ContextPacker | None = None,
        recovery_checkin: PlanningCheckInCallback | None = None,
    ) -> AgentRunResult:
        context = RuntimeContext(execution_mode=request.execution_mode)
        toolbox = AgentToolbox.for_workspace(
            workspace_root=request.workspace_root,
            context=context,
            run_id=request.run_id,
            session_id=request.session_id,
            guard=self._guard,
            shell_runner=self._shell_runner,
            client_mcp_service=client_mcp_service,
            mcp_permission_broker=mcp_permission_broker,
            native_checks=self._native_checks,
        )
        tool_calls: list[AgentToolCall] = []

        if request.execution_mode is ExecutionMode.AGENT and request.approval.approved:
            return self._run_approved_from_store(
                request=request,
                context=context,
                toolbox=toolbox,
                operation_control=operation_control,
            )

        context = self._transition(context, AgentState.PLANNING)
        if request.execution_mode is ExecutionMode.CHAT:
            return self._run_chat_answer(
                request=request,
                scope=scope,
                context=context,
                toolbox=toolbox,
                halt_requested=halt_requested,
                operation_control=operation_control,
                context_packer=context_packer,
            )
        workspace_context = self._turn_context(request, _selection_text(request), context_packer)
        scope.history_dropped[:] = [len(workspace_context.history_omissions)]
        if self._workspace_context_observer is not None:
            self._workspace_context_observer(request, workspace_context)
        if workspace_context.blocking_stop_reason is not None:
            if (
                request.execution_mode is ExecutionMode.AGENT
                and workspace_context.blocking_stop_reason == _OVERSIZED_REQUIRED_CONTEXT_TRIGGER
            ):
                return self._run_multi_turn_planning(
                    request=request,
                    scope=scope,
                    context=context,
                    toolbox=toolbox,
                    initial_workspace_context="",
                    initial_workspace_file_sizes={},
                    # Nothing is shown, so the model sizes its ranged reads of the task's files from these.
                    required_file_sizes=self._initial_workspace_file_sizes(
                        request.workspace_root,
                        tuple(
                            diagnostic.candidates[0]
                            for diagnostic in workspace_context.diagnostics
                            if diagnostic.status in (WorkspaceReferenceStatus.RESOLVED, WorkspaceReferenceStatus.TOO_LARGE)
                        ),
                    ),
                    progress_observer=planning_progress_observer,
                    client_mcp_service=client_mcp_service,
                    mcp_permission_broker=mcp_permission_broker,
                    halt_requested=halt_requested,
                    operation_control=operation_control,
                    context_packer=context_packer,
                    recovery_checkin=recovery_checkin,
                )
            return self._build_result(
                request=request,
                status=AgentRunStatus.FAILED,
                final_state="FAILED",
                output_text=workspace_context.blocking_message or "Workspace context could not be assembled.",
                tool_calls=(),
                total_cost_usd=Decimal("0"),
                stop_reason=workspace_context.blocking_stop_reason,
            )
        if request.execution_mode is ExecutionMode.AGENT:
            return self._run_multi_turn_planning(
                request=request,
                scope=scope,
                context=context,
                toolbox=toolbox,
                initial_workspace_context=workspace_context.text,
                initial_workspace_fallback=workspace_context.fallback_text,
                initial_workspace_file_sizes=self._initial_workspace_file_sizes(
                    request.workspace_root,
                    workspace_context.prioritized_paths,
                ),
                initial_workspace_sha256s=dict(workspace_context.file_sha256s),
                initial_workspace_whole_paths=workspace_context.whole_paths,
                progress_observer=planning_progress_observer,
                client_mcp_service=client_mcp_service,
                mcp_permission_broker=mcp_permission_broker,
                halt_requested=halt_requested,
                operation_control=operation_control,
                context_packer=context_packer,
                recovery_checkin=recovery_checkin,
            )
        planner_input = build_agent_planner_input(request.task, workspace_context=workspace_context.text)
        bound = None
        if scope.route is not None:
            bound = scope.route.bind(stage="planning", input_text=planner_input)
            if bound is None:
                self._report_attempts(request, scope, settled_turn=1, wire_attempt=1, attempts=(_NOT_SENT,), identity=scope.route.identity)
                from optimus.agent.planning_loop import planning_corrective_text

                return self._build_result(
                    request=request,
                    status=AgentRunStatus.FAILED,
                    final_state="FAILED",
                    output_text=planning_corrective_text("PLANNING_NOTICE_UNDELIVERED"),
                    tool_calls=(),
                    total_cost_usd=Decimal("0"),
                    stop_reason="PLANNING_NOTICE_UNDELIVERED",
                )
            # Release supplement V1: the request meter reads the bound route's capacity.
            scope.route.record_dispatch(planner_input)
        try:
            with capturing(CaptureIntent(request.run_id, f"{request.run_id}:planning:1:1", "planning", requested_model=scope.model)):
                response = self._gateway_client.create_response(
                    model=scope.model,
                    input_text=planner_input,
                    metadata=_with_request_id(
                        {"run_id": request.run_id, "session_id": request.session_id, "purpose": "agent_plan", "task": request.task},
                        bound,
                    ),
                    **_binding_kwargs(bound),
                )
        except Exception as exc:
            # Every attempt is accounted for, known or not, before the failure propagates as it always
            # has (an accounting-integrity error propagates instead).
            self._account(
                request,
                scope,
                usage=getattr(exc, "gateway_usage", None),
                classify=_failure_classifier(exc),
                identity=_identity(bound),
                failure=exc,
            )
            if is_input_capacity_refusal(exc):
                # Release supplement V1: a complete request over the route's input capacity is a readable
                # OPEN refusal that cost nothing, never a raw gateway error.
                from optimus.agent.planning_loop import planning_corrective_text

                return self._build_result(
                    request=request,
                    status=AgentRunStatus.FAILED,
                    final_state="FAILED",
                    output_text=planning_corrective_text("PLANNING_INPUT_CAPACITY_EXCEEDED"),
                    tool_calls=(),
                    total_cost_usd=Decimal("0"),
                    stop_reason="PLANNING_INPUT_CAPACITY_EXCEEDED",
                )
            raise
        attempts = self._account(
            request, scope, usage=response.gateway_usage, classify=lambda: attempts_from_response(response), identity=_identity(bound)
        )
        total_cost_usd = response.gateway_usage.cost_usd
        unknown = sum(1 for attempt in attempts if attempt.cost_usd is None)
        unfinished_reason = None
        if response.length_limited:
            # A plan cut off at the output limit is never a candidate (Plan 12.2 Task 5).
            unfinished_reason = "PLANNING_OUTPUT_TRUNCATED"
        elif response.stopped_unfinished:
            # Nor is one a content filter or provider error ended (operator decision 2026-10-02).
            unfinished_reason = "PLANNING_OUTPUT_UNFINISHED"
        if unfinished_reason is not None:
            from optimus.agent.planning_loop import planning_corrective_text

            return self._build_result(
                request=request,
                status=AgentRunStatus.TERMINATED,
                final_state="TERMINATED",
                output_text=planning_corrective_text(unfinished_reason),
                tool_calls=(),
                total_cost_usd=total_cost_usd,
                stop_reason=unfinished_reason,
                cost_complete=not unknown,
                unknown_cost_attempt_count=unknown,
            )
        output_text = response.output_text
        return self._finish_agent_planning(
            request=request,
            context=context,
            toolbox=toolbox,
            tool_calls=tool_calls,
            output_text=output_text,
            total_cost_usd=total_cost_usd,
            gateway_request_id=response.gateway_usage.gateway_request_id,
            gateway_request_ids=(response.gateway_usage.gateway_request_id,),
            planning_turns=1,
            provider=response.gateway_usage.provider,
            model=scope.model,
            cost_complete=not unknown,
            unknown_cost_attempt_count=unknown,
        )

    def _run_multi_turn_planning(
        self,
        *,
        request: AgentRunRequest,
        scope: _RunScope,
        context: RuntimeContext,
        toolbox: AgentToolbox,
        initial_workspace_context: str = "",
        initial_workspace_fallback: str | None = None,
        initial_workspace_file_sizes: dict[str, int] | None = None,
        required_file_sizes: dict[str, int] | None = None,
        initial_workspace_sha256s: dict[str, str] | None = None,
        initial_workspace_whole_paths: frozenset[str] = frozenset(),
        progress_observer: PlanningProgressObserver | None = None,
        client_mcp_service: object | None = None,
        mcp_permission_broker: object | None = None,
        halt_requested: Callable[[], bool] | None = None,
        operation_control: TurnOperationControl | None = None,
        context_packer: ContextPacker | None = None,
        recovery_checkin: PlanningCheckInCallback | None = None,
    ) -> AgentRunResult:
        from optimus.agent.planning_loop import PlanningBindingRefusal, PlanningLoopPolicy, PlanningLoopRunner

        guard = self._guard or PreToolGuard.for_workspace(
            workspace_root=request.workspace_root,
            allowed_network_hosts=(),
        )
        policy = PlanningLoopPolicy(
            # A search round is a planning turn, so it must not eat the turns planning had before.
            max_planning_turns=request.max_planning_turns
            + (MAX_INDEX_ROUNDS if getattr(context_packer, "memory", None) is not None else 0),
            max_wall_clock_minutes=request.planning_wall_clock_minutes,
        )

        # The scope in effect: an escalation (#397) replaces its model and route before the first escalated request,
        # so each request's report reads the route that sent it; earlier reports keep theirs.
        current = [scope]

        def usage_callback(gateway_usage: GatewayUsage, settled_turn: int, wire_attempt: int) -> None:
            self._record_ledger_entry(request, current[0], gateway_usage, settled_turn=settled_turn, wire_attempt=wire_attempt)

        def attempt_callback(
            settled_turn: int,
            wire_attempt: int,
            attempts: tuple[ProviderAttempt, ...],
            identity: RouteIdentity | None,
            failure: BaseException | None = None,
        ) -> None:
            self._report_attempts(
                request,
                current[0],
                settled_turn=settled_turn,
                wire_attempt=wire_attempt,
                attempts=attempts,
                identity=identity,
                failure=failure,
            )

        def escalate(move: PlanningEscalation) -> EscalationGrant | EscalationRefusal:
            from optimus.agent.planning_loop import EscalationGrant

            assert scope.recovery_escalation is not None
            outcome = scope.recovery_escalation(move)
            if isinstance(outcome, EscalationGrant):
                current[0] = replace(current[0], model=outcome.model_id, route=outcome.route_binder)
            return outcome

        planned_destination: Path | None = None

        def bind_candidate(
            text: str,
            write: AgentWriteDirective | AgentEditDirective,
            edit_evidence: Mapping[str, str],
            whole_files: Mapping[str, str],
        ) -> str | PlanningBindingRefusal:
            nonlocal planned_destination
            target, reason = toolbox.planned_write_target(write.path, may_create_folders=not isinstance(write, AgentEditDirective))
            if target is None:
                _log_planning_write_refusal(request.run_id, reason)
                return PlanningBindingRefusal(PLANNING_WRITE_GUARD_BLOCKED, write.path)
            try:
                if isinstance(write, AgentEditDirective):
                    bound_text = _bind_edit(text, write, request.workspace_root, target, edit_evidence)
                else:
                    bound_text = _bind_whole_file(text, write, target, whole_files)
            except EditNotApplicable as failure:
                _log_edit(request.run_id, write.path, failure.code, base_sha256=None)
                return PlanningBindingRefusal(failure.code, write.path)
            planned_destination = target
            return bound_text

        planner = PlanningLoopRunner(
            gateway_client=self._gateway_client,
            model=scope.model,
            policy=policy,
            workspace_root=request.workspace_root,
            execution_mode=request.execution_mode,
            max_cost_usd=request.max_cost_usd,
            guard=guard,
            usage_callback=usage_callback,
            attempt_callback=attempt_callback,
            gateway_failure_facts=scope.gateway_failure_facts,
            route_binder=scope.route,
            progress_observer=progress_observer,
            client_mcp_service=client_mcp_service,
            mcp_permission_broker=mcp_permission_broker,
            halt_requested=halt_requested,
            operation_control=operation_control,
            context_packer=context_packer,
            recovery_checkin=recovery_checkin,
            loop_event_sink=self._event_sink,
            recovery_escalation=None if scope.recovery_escalation is None else escalate,
        )
        planning_result = planner.run(
            run_id=request.run_id,
            session_id=request.session_id,
            task=request.task,
            initial_workspace_context=initial_workspace_context,
            initial_workspace_fallback=initial_workspace_fallback,
            initial_workspace_file_sizes=initial_workspace_file_sizes,
            required_file_sizes=required_file_sizes,
            initial_workspace_sha256s=initial_workspace_sha256s,
            initial_workspace_whole_paths=initial_workspace_whole_paths,
            # Only an attached turn's planner renders history in its own section; every other
            # caller keeps its existing input (design spec 7; Fable CP3 review MINOR-8).
            conversation_envelope=request.conversation_envelope if request.selection_text is not None else "",
            bind_candidate=bind_candidate,
            # Plan 12.11: only a turn with served memory passes its memory context.
            **({"memory_context": request.memory_context} if request.memory_context else {}),
        )
        scope = current[0]  # the plan's result names the model that produced it
        binding_refusal = planning_result.binding_refusal
        if binding_refusal is not None and planning_result.stop_reason in (PLANNING_WRITE_GUARD_BLOCKED, "EDIT_NOT_APPLICABLE"):
            if binding_refusal.code == PLANNING_WRITE_GUARD_BLOCKED:
                return self._guard_refused_result(
                    request=request,
                    code=binding_refusal.code,
                    tool_calls=list(planning_result.tool_calls),
                    mutation_count=0,
                    total_cost_usd=planning_result.total_cost_usd,
                    plan_hash=None,
                    cost_complete=planning_result.cost_complete,
                    unknown_cost_attempt_count=planning_result.unknown_cost_attempt_count,
                )
            return self._edit_failure_result(
                request=request,
                code=binding_refusal.code,
                path=binding_refusal.path,
                tool_calls=list(planning_result.tool_calls),
                total_cost_usd=planning_result.total_cost_usd,
                plan_hash=None,
                cost_complete=planning_result.cost_complete,
                unknown_cost_attempt_count=planning_result.unknown_cost_attempt_count,
            )
        if planning_result.stop_reason is not None:
            status, final_state = PLANNING_STOP_SETTLEMENT.get(planning_result.stop_reason, (AgentRunStatus.TERMINATED, "TERMINATED"))
            output_text = planning_result.corrective_text or planning_result.refusal_reason or "Planning could not settle a final plan."
            edit_failure_code = None
            if binding_refusal is not None:
                edit_failure_code = binding_refusal.code
                output_text += "\n\n" + edit_failure_text(edit_failure_code, binding_refusal.path)
            return self._build_result(
                request=request,
                status=status,
                final_state=final_state,
                output_text=output_text,
                tool_calls=planning_result.tool_calls,
                total_cost_usd=planning_result.total_cost_usd,
                stop_reason=planning_result.stop_reason,
                edit_failure_code=edit_failure_code,
                cost_complete=planning_result.cost_complete,
                unknown_cost_attempt_count=planning_result.unknown_cost_attempt_count,
            )

        return self._finish_agent_planning(
            request=request,
            context=context,
            toolbox=toolbox,
            tool_calls=list(planning_result.tool_calls),
            output_text=planning_result.plan_text or "",
            total_cost_usd=planning_result.total_cost_usd,
            gateway_request_id=planning_result.gateway_request_ids[-1],
            gateway_request_ids=planning_result.gateway_request_ids,
            planning_turns=planning_result.settled_turns,
            provider=planning_result.provider or "glm",
            model=scope.model,
            cost_complete=planning_result.cost_complete,
            unknown_cost_attempt_count=planning_result.unknown_cost_attempt_count,
            candidate_plan_text=planning_result.plan_text,
            operation_control=operation_control,
            bound_plan_text=planning_result.bound_plan_text,
            planned_destination=planned_destination,
            dependencies=getattr(getattr(context_packer, "memory", None), "dependencies", None),
        )

    def _finish_agent_planning(
        self,
        *,
        request: AgentRunRequest,
        context: RuntimeContext,
        toolbox: AgentToolbox,
        tool_calls: list[AgentToolCall],
        output_text: str,
        total_cost_usd: Decimal,
        gateway_request_id: str,
        gateway_request_ids: tuple[str, ...],
        planning_turns: int,
        provider: str,
        model: str | None = None,
        cost_complete: bool = True,
        unknown_cost_attempt_count: int = 0,
        candidate_plan_text: str | None = None,
        operation_control: TurnOperationControl | None = None,
        bound_plan_text: str | None = None,
        planned_destination: Path | None = None,
        dependencies: Any = None,
    ) -> AgentRunResult:
        resolved_destination = None
        destination_id = None
        approved_destination_id = request.approval.destination_id
        record_version = DEPENDENCY_RECEIPT_RECORD_VERSION
        if request.execution_mode is ExecutionMode.AGENT:
            try:
                directives = parse_agent_plan(output_text, edit_base="forbidden")
            except AgentDirectiveParseError:
                return self._build_result(
                    request=request,
                    status=AgentRunStatus.FAILED,
                    final_state="FAILED",
                    output_text=output_text,
                    tool_calls=tuple(tool_calls),
                    total_cost_usd=total_cost_usd,
                    stop_reason="UNPARSEABLE_PLAN",
                    cost_complete=cost_complete,
                    unknown_cost_attempt_count=unknown_cost_attempt_count,
                    candidate_plan_text=None,
                )
            if directives.write is not None:
                # Binding finishes inside the loop; only its successful candidate is offered for approval.
                assert bound_plan_text is not None and planned_destination is not None
                resolved_destination = planned_destination.relative_to(request.workspace_root).as_posix()
                destination_id = _destination_id(resolved_destination)
                approved_destination_id = approved_destination_id or _destination_id(Path(directives.write.path).as_posix())
                record_version = RESOLVED_DESTINATION_RECORD_VERSION
                output_text = bound_plan_text
                if candidate_plan_text is not None:
                    candidate_plan_text = output_text
            if any(parse_recipe(command) is not None for command in directives.tests):
                # Plan 12.18: what each native check runs on and with is bound the same way, after the WRITE it may follow
                refusal = ""
                try:
                    output_text = self._bind_recipes(output_text, planned_destination, operation_control)
                except CommandStopped:
                    return self._cancelled_execution_result(
                        request=request,
                        plan_text=output_text,
                        tool_calls=tool_calls,
                        mutation_count=0,
                        total_cost_usd=total_cost_usd,
                        plan_hash=None,
                        cost_complete=cost_complete,
                        unknown_cost_attempt_count=unknown_cost_attempt_count,
                    )
                except AgentDirectiveParseError:
                    refusal = "the plan's TEST recipe line could not be bound"
                except NativeUnavailable as unavailable:
                    refusal = str(unavailable)
                if refusal:
                    return self._build_result(
                        request=request,
                        status=AgentRunStatus.FAILED,
                        final_state="FAILED",
                        output_text=f"The plan asks for a native dependency check that cannot run here: {refusal}. Nothing was changed.",
                        tool_calls=tuple(tool_calls),
                        total_cost_usd=total_cost_usd,
                        stop_reason=NATIVE_CHECK_UNAVAILABLE,
                        cost_complete=cost_complete,
                        unknown_cost_attempt_count=unknown_cost_attempt_count,
                    )
                if candidate_plan_text is not None:
                    candidate_plan_text = output_text
        plan_hash = hashlib.sha256(output_text.encode("utf-8")).hexdigest()
        created_at_ms = self._clock_ms()
        if candidate_plan_text is None and request.execution_mode is ExecutionMode.AGENT:
            candidate_plan_text = output_text

        context = self._transition(context, AgentState.PLAN_READY)
        tool_calls.extend(
            self._execute_read_directives(
                output_text,
                workspace_root=request.workspace_root,
                toolbox=toolbox,
                gate=_DirectiveGate(operation_control, run_id=request.run_id, phase="planning"),
                phase="planning_read",
            )
        )

        # Plan 12.2 Task 11: only an evaluation caller's explicit cap can stop here; a product run has none.
        if request.max_cost_usd is not None and total_cost_usd > request.max_cost_usd:
            return self._build_result(
                request=request,
                status=AgentRunStatus.TERMINATED,
                final_state="TERMINATED",
                output_text=output_text,
                tool_calls=tuple(tool_calls),
                total_cost_usd=total_cost_usd,
                stop_reason="BUDGET_EXHAUSTED",
                plan_hash=plan_hash,
                cost_complete=cost_complete,
                unknown_cost_attempt_count=unknown_cost_attempt_count,
            )

        if request.execution_mode in {ExecutionMode.PLAN, ExecutionMode.CHAT}:
            self._transition(context, AgentState.CHAT_ONLY)
            return self._build_result(
                request=request,
                status=AgentRunStatus.COMPLETED,
                final_state="CHAT_ONLY",
                output_text=output_text,
                tool_calls=tuple(tool_calls),
                total_cost_usd=total_cost_usd,
                cost_complete=cost_complete,
                unknown_cost_attempt_count=unknown_cost_attempt_count,
            )

        if not request.approval.approved or request.approval.plan_hash != plan_hash or approved_destination_id != destination_id:
            # Plan 12.17 Task 4: the plan binds the dependency evidence actually sent to the model, by receipt and final digest
            bound, receipt, receipt_id, final_digest = (
                dependencies.seal(request.context_digest) if dependencies is not None else (False, None, None, request.context_digest)
            )
            if request.execution_mode is ExecutionMode.AGENT and bound and receipt is None:
                # CP2 (Fable 3): the plan was made on dependency evidence it cannot show, so it is not offered for approval
                return self._dependency_evidence_result(request, "dependency.receipt_missing", total_cost_usd=total_cost_usd)
            persist = None
            if request.execution_mode is ExecutionMode.AGENT:
                from optimus.acp.lifecycle import DirectiveKind

                record = AgentPlanRecord(
                    run_id=request.run_id,
                    session_id=request.session_id,
                    task=request.task,
                    execution_mode=request.execution_mode,
                    workspace_root=str(request.workspace_root),
                    plan_hash=plan_hash,
                    plan_text=output_text,
                    gateway_request_id=gateway_request_id,
                    gateway_request_ids=gateway_request_ids,
                    planning_turns=planning_turns,
                    model=model if model is not None else self._model,
                    provider=provider,
                    cost_usd=total_cost_usd,
                    created_at_ms=created_at_ms,
                    expires_at_ms=created_at_ms + 3_600_000,
                    context_digest=final_digest,
                    record_version=record_version,
                    resolved_destination=resolved_destination,
                    cost_complete=cost_complete,
                    dependency_bound=bound,
                    dependency_receipt=receipt if bound else NO_DEPENDENCY_RECEIPT,
                )
                if bound and receipt is not None and dependencies is not None:
                    dependencies.trace_plan_bound(plan_hash=plan_hash, receipt=receipt, expires_at_ms=record.expires_at_ms)
                op_id = f"persist:{plan_hash}"
                if operation_control is not None:
                    operation_control.register_operations([(DirectiveKind.PLAN_PERSISTENCE, op_id)])
                    lease = operation_control.try_start(DirectiveKind.PLAN_PERSISTENCE, op_id)
                    if lease.granted:
                        persist = self._state_store.persist_plan(record)
                        operation_control.complete_directive(
                            DirectiveKind.PLAN_PERSISTENCE,
                            op_id,
                            persist.outcome.value,
                        )
                else:
                    persist = self._state_store.persist_plan(record)
            self._transition(context, AgentState.AWAITING_APPROVAL)
            return self._build_result(
                request=request,
                status=AgentRunStatus.AWAITING_APPROVAL,
                final_state="AWAITING_APPROVAL",
                output_text=output_text,
                tool_calls=tuple(tool_calls),
                total_cost_usd=total_cost_usd,
                plan_hash=plan_hash,
                cost_complete=cost_complete,
                unknown_cost_attempt_count=unknown_cost_attempt_count,
                candidate_plan_text=candidate_plan_text,
            ).model_copy(
                update={
                    "plan_store_operation": "save" if persist and persist.error_type else None,
                    "plan_store_error_type": persist.error_type if persist else None,
                    "context_digest": final_digest,
                    "record_version": record_version,
                    "dependency_receipt_id": receipt_id,
                    "destination_id": destination_id,
                }
            )

        context = self._transition(context, AgentState.AWAITING_APPROVAL)
        awaiting = AwaitingApproval(
            approval_id=request.approval.approval_id or "unknown-approval",
            requested_at_ms=0,
            timeout_ms=3_600_000,
        )
        context = awaiting.grant(context)
        context = self._transition(context, AgentState.EXECUTING)
        toolbox = AgentToolbox.for_workspace(
            workspace_root=request.workspace_root,
            context=context,
            run_id=request.run_id,
            session_id=request.session_id,
            guard=self._guard,
            shell_runner=self._shell_runner,
            native_checks=self._native_checks,
        )

        gate = _DirectiveGate(operation_control, run_id=request.run_id, phase="approved")
        self._register_known_effects(output_text, gate)
        write_calls = self._execute_write_directives(
            output_text, workspace_root=request.workspace_root, toolbox=toolbox, gate=gate, expected_destination=planned_destination
        )
        tool_calls.extend(write_calls)
        mutation_count = sum(1 for call in write_calls if call.tool_name == "write_file")
        if gate.refused is not None:
            return self._write_refused_result(
                request=request, refused=gate.refused, tool_calls=tool_calls, total_cost_usd=total_cost_usd, plan_hash=plan_hash,
                cost_complete=cost_complete, unknown_cost_attempt_count=unknown_cost_attempt_count,
            )  # fmt: skip
        if not gate.halted:
            try:
                tool_calls.extend(self._execute_test_directives(output_text, toolbox=toolbox, gate=gate))
            except AgentDirectiveParseError as exc:
                if "unsafe TEST directive" in str(exc):
                    return self._unsafe_test_directive_result(request)
                raise
        if gate.guard_refused is not None:
            return self._guard_refused_result(
                request=request, code=gate.guard_refused, tool_calls=tool_calls, mutation_count=mutation_count, total_cost_usd=total_cost_usd,
                plan_hash=plan_hash, cost_complete=cost_complete, unknown_cost_attempt_count=unknown_cost_attempt_count,
            )  # fmt: skip
        if gate.stopped is not None:
            return self._test_stopped_result(
                request=request,
                stop=gate.stopped,
                tool_calls=tool_calls,
                mutation_count=mutation_count,
                total_cost_usd=total_cost_usd,
                plan_hash=plan_hash,
            )
        if gate.halted:
            return self._cancelled_execution_result(
                request=request,
                plan_text=output_text,
                tool_calls=tool_calls,
                mutation_count=mutation_count,
                total_cost_usd=total_cost_usd,
                plan_hash=plan_hash,
                cost_complete=cost_complete,
                unknown_cost_attempt_count=unknown_cost_attempt_count,
            )
        if gate.edit_failure is not None:
            return self._edit_failure_result(
                request=request,
                code=gate.edit_failure,
                path=_edit_path(output_text),
                tool_calls=tool_calls,
                total_cost_usd=total_cost_usd,
                plan_hash=plan_hash,
                cost_complete=cost_complete,
                unknown_cost_attempt_count=unknown_cost_attempt_count,
            )
        write_failure = self._write_execution_failure_if_needed(
            request=request,
            plan_text=output_text,
            tool_calls=tool_calls,
            total_cost_usd=total_cost_usd,
            plan_hash=plan_hash,
        )
        if write_failure is not None:
            return write_failure
        self._transition(context, AgentState.COMPLETED)

        return self._build_result(
            request=request,
            status=AgentRunStatus.COMPLETED,
            final_state="COMPLETED",
            output_text=output_text,
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            mutation_count=mutation_count,
            plan_hash=plan_hash,
            cost_complete=cost_complete,
            unknown_cost_attempt_count=unknown_cost_attempt_count,
            candidate_plan_text=candidate_plan_text,
        )

    def _account(
        self,
        request: AgentRunRequest,
        scope: _RunScope,
        *,
        usage: GatewayUsage | None,
        classify: Callable[[], tuple[ProviderAttempt, ...]],
        identity: RouteIdentity | None,
        settled_turn: int = 1,
        wire_attempt: int = 1,
        failure: BaseException | None = None,
    ) -> tuple[ProviderAttempt, ...]:
        """Account for one host request in both sinks and return its attempts. `failure`, the request's error if
        it failed, reaches only the diagnostic observer.

        Settled usage goes to the existing ledger first; then every attempt goes to this invocation's
        receipt sink, or, for a report that cannot be attributed, what its integrity error carries: the
        reported usage as one `unattributed` record and the route attempts as reported, unsettled. A
        failure in one sink never stops the other: every record is attempted, then the first integrity
        error is raised, so the paid charge is kept and its turn can never read as complete at zero
        (Fable CP3 correction review MINOR-1; Codex CP3 correction ruling C1)."""
        errors: list[Exception] = []
        if usage is not None:
            try:
                self._record_ledger_entry(request, scope, usage, settled_turn=settled_turn, wire_attempt=wire_attempt)
            except Exception as error:  # noqa: BLE001 - held, then raised once the receipts are recorded
                errors.append(error)
        try:
            attempts = classify()
        except AttemptIntegrityError as error:
            errors.append(error)
            attempts = error.attempts
        try:
            self._report_attempts(
                request, scope, settled_turn=settled_turn, wire_attempt=wire_attempt, attempts=attempts, identity=identity, failure=failure
            )
        except Exception as error:  # noqa: BLE001 - held with the others
            errors.append(error)
        if errors:
            primary = first_error(errors)
            if not scope.transport_abandoned():
                publish_accounting_conflict(scope.gateway_failure_facts, primary, errors)
            raise primary
        return attempts

    def _observe_attempts(
        self,
        request: AgentRunRequest,
        *,
        settled_turn: int,
        wire_attempt: int,
        attempts: tuple[ProviderAttempt, ...],
        failure: BaseException | None = None,
    ) -> None:
        """Offer the classified attempts to the diagnostic observer, if any, after their receipts were offered
        (Plan 12.2 r4 stop diagnosis). Diagnostic only: an ordinary failure never changes the run; cancellation
        and other control flow still propagate."""
        observer = self._provider_attempt_observer
        if observer is None:
            return
        stage = "answer" if request.execution_mode is ExecutionMode.CHAT else "planning"
        with contextlib.suppress(Exception):
            observer(
                stage=stage,
                correlation=lambda: {
                    "run_id": request.run_id,
                    "session_id": request.session_id,
                    "settled_turn": settled_turn,
                    "wire_attempt": wire_attempt,
                },
                attempts=attempts,
                failure=failure,
            )

    def _record_ledger_entry(
        self,
        request: AgentRunRequest,
        scope: _RunScope,
        gateway_usage: GatewayUsage,
        *,
        settled_turn: int,
        wire_attempt: int,
    ) -> None:
        """Record one settled usage in the existing usage ledger, if this runner has one."""
        if self._usage_accounting is None:
            return
        post_teardown = scope.transport_abandoned()
        turn_seq: int | None = None
        if post_teardown:
            try:
                turn_seq = int(str(request.run_id).rsplit(":", 1)[-1])
            except ValueError:
                turn_seq = None
        try:
            self._usage_accounting.record_gateway_usage(
                gateway_usage,
                run_id=request.run_id,
                session_id=request.session_id,
                request_id=f"{request.run_id}:planning:{settled_turn}:{wire_attempt}",
                occurred_at=datetime.now(tz=UTC),
                service="agent.model",
                native_unit="tokens",
                price_snapshot_id=gateway_usage.price_snapshot_id,
                turn_seq=turn_seq,
                post_teardown=post_teardown,
            )
        except Exception:
            # The system of record refused this charge (such as a Gateway request id reused with
            # different facts): the turn's accounting failed, so its settlement must never read
            # complete, whichever path recorded it (Fable CP3 correction-2 review MINOR-1).
            if scope.integrity_failure is not None:
                scope.integrity_failure(request.run_id)
            raise

    def _report_attempts(
        self,
        request: AgentRunRequest,
        scope: _RunScope,
        *,
        settled_turn: int,
        wire_attempt: int,
        attempts: tuple[ProviderAttempt, ...],
        identity: RouteIdentity | None,
        failure: BaseException | None = None,
    ) -> None:
        """Report one host request's provider attempts to the receipt sink, then, whatever that did, offer them
        to the diagnostic observer, with the request's error if it failed: every Chat and planning report (the
        classified attempts and a proven unsent one alike) passes here once."""
        try:
            self._report_receipts(
                request, scope, settled_turn=settled_turn, wire_attempt=wire_attempt, attempts=attempts, identity=identity
            )
        finally:
            # Plan 12.4 Task 4: a proven stop is recorded for the launch even when the receipts or accounting raise.
            experimental = scope.route is not None and scope.route.experimental
            if (
                failure is not None
                and identity is not None
                and scope.model_stops is not None
                and stops_experimental_route(failure, experimental=experimental)
            ):
                scope.model_stops(identity.model_id)
            self._observe_attempts(request, settled_turn=settled_turn, wire_attempt=wire_attempt, attempts=attempts, failure=failure)

    def _report_receipts(
        self,
        request: AgentRunRequest,
        scope: _RunScope,
        *,
        settled_turn: int,
        wire_attempt: int,
        attempts: tuple[ProviderAttempt, ...],
        identity: RouteIdentity | None,
    ) -> None:
        """Report each provider attempt of one host request to this invocation's receipt sink, if any:
        settled usage on the attempt that settled it, an unknown cost (never zero) where the Gateway
        reported none, exactly 0 for a proven unsent or refused attempt (Plan 12.2 Task 11; Codex CP3
        ruling R1, R3 and R4). Receipts settled after transport teardown are flagged so. A receipt the
        sink refuses never stops the others; the first refusal is raised after all were offered."""
        sink = scope.stage_receipts
        if sink is None:
            return
        post_teardown = scope.transport_abandoned()
        stage = "answer" if request.execution_mode is ExecutionMode.CHAT else "planning"
        base = f"{request.run_id}:{stage}:{settled_turn}:{wire_attempt}"
        refused: list[Exception] = []
        for attempt in attempts:
            try:
                self._report_one(sink, request, stage=stage, base=base, attempt=attempt, identity=identity, post_teardown=post_teardown)
            except Exception as error:  # noqa: BLE001 - offered every receipt first
                refused.append(error)
        if refused:
            primary = first_error(refused)
            facts = scope.gateway_failure_facts
            if facts is not None and any(isinstance(error, ReceiptConflictError) for error in refused[1:]):
                facts.remember_receipt_conflict(primary)
            raise primary

    def _report_one(
        self,
        sink: Callable[[StageReceipt], None],
        request: AgentRunRequest,
        *,
        stage: str,
        base: str,
        attempt: ProviderAttempt,
        identity: RouteIdentity | None,
        post_teardown: bool,
    ) -> None:
        sink(
            StageReceipt(
                session_id=request.session_id,
                turn_id=request.run_id,
                stage=stage,
                # A Gateway-routed attempt is numbered within its host request; unattributed
                # reported usage is keyed `usage`, never an attempt number.
                attempt_id=f"{base}:{attempt.key}" if attempt.routed or attempt.outcome == "unattributed" else base,
                gateway_request_id=attempt.gateway_request_id,
                outcome=attempt.outcome,
                reported_cost_usd=attempt.cost_usd,
                recorded_at=datetime.now(tz=UTC),
                requested_model=identity.model_id if identity is not None else self._model,
                role=identity.role if identity is not None else None,
                route=identity.route if identity is not None else (),
                reasoning=identity.reasoning if identity is not None else None,
                quantizations=identity.quantizations if identity is not None else (),
                registry_hash=identity.registry_hash if identity is not None else None,
                provider_request_id=attempt.provider_request_id,
                http_status=attempt.http_status,
                gateway_usage=attempt.gateway_usage,
                post_teardown=post_teardown,
            )
        )

    def _run_approved_from_store(
        self,
        *,
        request: AgentRunRequest,
        context: RuntimeContext,
        toolbox: AgentToolbox,
        operation_control: TurnOperationControl | None = None,
    ) -> AgentRunResult:
        try:
            record = self._state_store.load_plan(run_id=request.run_id, plan_hash=request.approval.plan_hash or "")
        except PlanRecordUnreadable as exc:
            return self._missing_plan_result(request).model_copy(
                update={"plan_store_operation": "decode", "plan_store_error_type": exc.error_type}
            )
        except KeyError:
            return self._missing_plan_result(request)
        except (ConnectionError, TimeoutError, RedisError, RedisLoopOwnerClosed, CancelledError) as exc:
            # A closing Redis owner can cancel its read future. Both this and a failed read precede any directive.
            from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

            acp_debug_log(
                location="runner.py:_run_approved_from_store",
                message="approved plan store unavailable",
                data={"error_type": type(exc).__name__},
                run_id=request.run_id,
                level=DiagnosticLevel.WARNING,
            )
            return self._build_result(
                request=request,
                status=AgentRunStatus.FAILED,
                final_state="FAILED",
                output_text=(
                    "The plan store is unavailable. No file changes or tests from the approved plan were attempted. "
                    "When the store is available, run planning again and approve the new plan."
                ),
                tool_calls=(),
                total_cost_usd=Decimal("0"),
                stop_reason=PLAN_STORE_UNAVAILABLE,
            ).model_copy(
                update={
                    "plan_store_operation": "load",
                    "plan_store_error_type": store_error_class(exc),
                }
            )

        if not _record_matches_request(record, request):
            return self._missing_plan_result(request)
        refused = self._dependency_refusal(record, request.approval)
        if refused is not None:
            return self._dependency_evidence_result(request, refused)
        result = self._apply_stored_plan(
            request=request, record=record, context=context, toolbox=toolbox, operation_control=operation_control
        )
        if record.cost_complete is not True:
            # Application carries the stored planning cost unchanged, including its incompleteness; a
            # legacy record without completeness is unverified, never complete (Plan 12.2 Task 11).
            result = result.model_copy(
                update={"cost_complete": False, "unknown_cost_attempt_count": max(result.unknown_cost_attempt_count, 1)}
            )
        return result

    def _apply_stored_plan(
        self,
        *,
        request: AgentRunRequest,
        record: AgentPlanRecord,
        context: RuntimeContext,
        toolbox: AgentToolbox,
        operation_control: TurnOperationControl | None,
    ) -> AgentRunResult:

        try:
            stored = parse_agent_plan(record.plan_text)
        except AgentDirectiveParseError as exc:
            # #590: a plan stored before a parse rule tightened; nothing of it runs, the person plans again.
            if "unsafe TEST directive" in str(exc):
                return self._unsafe_test_directive_result(request)
            return self._missing_plan_result(request)
        if record.record_version < QUOTED_PATHS_RECORD_VERSION and not _reads_as_main(record.plan_text):
            return self._missing_plan_result(request)  # #711: stored before quoted paths, and they change what it does
        expected_destination = None
        if stored.write is not None:
            name = record.resolved_destination
            # Legacy mutation approvals never bound a destination. Neither rebind them nor accept malformed metadata.
            if record.record_version != RESOLVED_DESTINATION_RECORD_VERSION or name is None:
                _log_destination_binding_refusal(request.run_id, "destination.binding_missing")
                if record.record_version < RESOLVED_DESTINATION_RECORD_VERSION and stored.write.base_sha256 is None:
                    code = "WRITE_SOURCE_UNSEEN" if isinstance(stored.write, AgentWriteDirective) else "EDIT_SOURCE_UNSEEN"
                    return self._edit_failure_result(
                        request=request,
                        code=code,
                        path=stored.write.path,
                        tool_calls=[],
                        total_cost_usd=record.cost_usd,
                        plan_hash=record.plan_hash,
                    )
                return self._missing_plan_result(request)
            relative = Path(name)
            if relative.anchor or not relative.parts or ".." in relative.parts or relative.as_posix() != name:
                _log_destination_binding_refusal(request.run_id, "destination.binding_invalid")
                return self._missing_plan_result(request)
            # A direct approval naming only the plan hash binds the path in its text; an alias needs the separately
            # held destination identity. The client does not choose this identity in the ACP permission response.
            approved_id = request.approval.destination_id or _destination_id(Path(stored.write.path).as_posix())
            if _destination_id(name) != approved_id:
                _log_destination_binding_refusal(request.run_id, "destination.identity_mismatch")
                return self._missing_plan_result(request)
            expected_destination = request.workspace_root / relative
        elif record.record_version == RESOLVED_DESTINATION_RECORD_VERSION or record.resolved_destination is not None:
            _log_destination_binding_refusal(request.run_id, "destination.binding_unexpected")
            return self._missing_plan_result(request)
        context = self._transition(context, AgentState.PLANNING)
        context = self._transition(context, AgentState.PLAN_READY)
        gate = _DirectiveGate(operation_control, run_id=request.run_id, phase="approved")
        self._register_known_effects(record.plan_text, gate)
        tool_calls = self._execute_read_directives(
            record.plan_text,
            workspace_root=request.workspace_root,
            toolbox=toolbox,
            gate=gate,
            write_destination=None if stored.write is None else (Path(stored.write.path), expected_destination),
        )
        if gate.halted:
            return self._cancelled_execution_result(
                request=request,
                plan_text=record.plan_text,
                tool_calls=tool_calls,
                mutation_count=0,
                total_cost_usd=record.cost_usd,
                plan_hash=record.plan_hash,
            )
        context = self._transition(context, AgentState.AWAITING_APPROVAL)
        awaiting = AwaitingApproval(
            approval_id=request.approval.approval_id or "unknown-approval",
            requested_at_ms=0,
            timeout_ms=3_600_000,
        )
        context = awaiting.grant(context)
        context = self._transition(context, AgentState.EXECUTING)
        approved_toolbox = AgentToolbox.for_workspace(
            workspace_root=request.workspace_root,
            context=context,
            run_id=request.run_id,
            session_id=request.session_id,
            guard=self._guard,
            shell_runner=self._shell_runner,
            native_checks=self._native_checks,
        )
        if record.dependency_bound and (refused := self._dependency_refusal(record, request.approval)) is not None:
            # Plan 12.17 Task 4: the bound dependency inputs are checked again at mutation admission
            return self._dependency_evidence_result(request, refused, tool_calls=tuple(tool_calls))
        write_calls = []
        if gate.edit_failure is None:
            write_calls = self._execute_write_directives(
                record.plan_text,
                workspace_root=request.workspace_root,
                toolbox=approved_toolbox,
                gate=gate,
                expected_destination=expected_destination,
            )
        tool_calls.extend(write_calls)
        mutation_count = sum(1 for call in write_calls if call.tool_name == "write_file")
        if gate.refused is not None:
            return self._write_refused_result(
                request=request, refused=gate.refused, tool_calls=tool_calls, total_cost_usd=record.cost_usd, plan_hash=record.plan_hash
            )
        if not gate.halted:
            tool_calls.extend(self._execute_test_directives(record.plan_text, toolbox=approved_toolbox, gate=gate))
        if gate.guard_refused is not None:
            return self._guard_refused_result(
                request=request, code=gate.guard_refused, tool_calls=tool_calls, mutation_count=mutation_count, total_cost_usd=record.cost_usd,
                plan_hash=record.plan_hash,
            )  # fmt: skip
        if gate.stopped is not None:
            return self._test_stopped_result(
                request=request,
                stop=gate.stopped,
                tool_calls=tool_calls,
                mutation_count=mutation_count,
                total_cost_usd=record.cost_usd,
                plan_hash=record.plan_hash,
            )
        if gate.halted:
            return self._cancelled_execution_result(
                request=request,
                plan_text=record.plan_text,
                tool_calls=tool_calls,
                mutation_count=mutation_count,
                total_cost_usd=record.cost_usd,
                plan_hash=record.plan_hash,
            )
        if gate.edit_failure is not None:
            return self._edit_failure_result(
                request=request,
                code=gate.edit_failure,
                path=_edit_path(record.plan_text),
                tool_calls=tool_calls,
                total_cost_usd=record.cost_usd,
                plan_hash=record.plan_hash,
            )
        write_failure = self._write_execution_failure_if_needed(
            request=request,
            plan_text=record.plan_text,
            tool_calls=tool_calls,
            total_cost_usd=record.cost_usd,
            plan_hash=record.plan_hash,
        )
        if write_failure is not None:
            return write_failure
        self._transition(context, AgentState.COMPLETED)
        return self._build_result(
            request=request,
            status=AgentRunStatus.COMPLETED,
            final_state="COMPLETED",
            output_text=record.plan_text,
            tool_calls=tuple(tool_calls),
            total_cost_usd=record.cost_usd,
            mutation_count=mutation_count,
            plan_hash=record.plan_hash,
            candidate_plan_text=record.plan_text,
        )

    def _test_stopped_result(
        self,
        *,
        request: AgentRunRequest,
        stop: CommandStopped,
        tool_calls: list[AgentToolCall],
        mutation_count: int,
        total_cost_usd: Decimal,
        plan_hash: str | None,
    ) -> AgentRunResult:
        """A TEST that timed out, could not be contained or would not stop ends the plan (Plan 12.3, Design 8)."""
        applied = "".join(f"\n- {call.summary}" for call in tool_calls if call.tool_name == "write_file")
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=f"A TEST directive {stop}; the later directives were not run." + (f" Applied:{applied}" if applied else ""),
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            mutation_count=mutation_count,
            plan_hash=plan_hash,
            stop_reason=TEST_STOP_REASONS[stop.outcome],
        )

    def _write_refused_result(
        self,
        *,
        request: AgentRunRequest,
        refused: WriteRefused,
        tool_calls: list[AgentToolCall],
        total_cost_usd: Decimal,
        plan_hash: str | None,
        **cost: Any,
    ) -> AgentRunResult:
        """A WRITE refused before any effect ends the plan before its TESTs (#410, design v3 R7). The text speaks only
        for this WRITE and the TESTs after it: an earlier planning turn's MCP effect stays as it was."""
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=write_line_endings_mixed_text(Path(refused.path).as_posix()),
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            plan_hash=plan_hash,
            stop_reason=refused.code,
            **cost,
        )

    def _guard_refused_result(
        self,
        *,
        request: AgentRunRequest,
        code: str,
        tool_calls: list[AgentToolCall],
        mutation_count: int,
        total_cost_usd: Decimal,
        plan_hash: str | None,
        **cost: Any,
    ) -> AgentRunResult:
        """A refused file change or TEST gets fixed text that never quotes the target."""
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=GUARD_REFUSAL_TEXTS[code],
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            mutation_count=mutation_count,
            plan_hash=plan_hash,
            stop_reason=code,
            **cost,
        )

    def _dependency_refusal(self, record: AgentPlanRecord, approval: AgentApproval) -> str | None:
        """Plan 12.17 Task 4: None when the stored plan may be applied as far as dependency evidence goes, else the stable reason.
        A record or approval of the dependency era must agree on the current version, an explicit flag and its receipt; a bound receipt must be
        the one the host held for the permission call and still verify offline. A genuine legacy record keeps its existing checks."""
        versions = {DEPENDENCY_RECEIPT_RECORD_VERSION, RESOLVED_DESTINATION_RECORD_VERSION}
        record_era = record.record_version in {0, 4, *versions} or any(
            value is not None for value in (record.dependency_bound, record.dependency_receipt)
        )
        approval_era = approval.record_version is not None or approval.dependency_receipt_id is not None
        if not record_era and not approval_era:
            return None
        if record.record_version not in versions or approval.record_version not in {None, record.record_version}:
            return "dependency.record_version"
        if record.dependency_bound is None:
            return "dependency.flag_missing"
        if not record.dependency_bound:
            if record.dependency_receipt != NO_DEPENDENCY_RECEIPT:
                return "dependency.receipt_invalid"
            return None if approval.dependency_receipt_id is None else "dependency.receipt_mismatch"
        if not record.dependency_receipt or record.dependency_receipt == NO_DEPENDENCY_RECEIPT:
            return "dependency.receipt_missing"
        if approval.dependency_receipt_id != hashlib.sha256(record.dependency_receipt.encode("utf-8")).hexdigest():
            return "dependency.receipt_mismatch"
        if self._dependency_verifier is None:
            return "dependency.verifier_unavailable"
        return self._dependency_verifier(record.dependency_receipt)

    def _bind_recipes(self, plan_text: str, planned_destination: Path | None, control: TurnOperationControl | None) -> str:
        def check() -> None:  # it looks through whole caches
            if control is not None and control.halt_requested():
                raise CommandStopped("cancelled", "cancelled")

        if self._native_checks is None:
            raise NativeUnavailable("unavailable")
        write = parse_agent_plan(plan_text).write
        planned = {}
        if write is not None:
            assert planned_destination is not None
            planned[Path(write.path).as_posix()] = _bytes_after(write, planned_destination)
        return bind_recipes(plan_text, partial(self._native_checks.bind, planned=planned, check=check))

    def _dependency_evidence_result(
        self,
        request: AgentRunRequest,
        reason: str,
        *,
        tool_calls: tuple[AgentToolCall, ...] = (),
        total_cost_usd: Decimal = Decimal("0"),
    ) -> AgentRunResult:
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=(
                "The dependency evidence this plan was made on "
                f"{'could not be checked in time' if reason == 'dependency.check_timed_out' else 'no longer holds'} "
                f"({reason}), so nothing was changed. Plan again to use current evidence."
            ),
            tool_calls=tool_calls,
            total_cost_usd=total_cost_usd,
            stop_reason="DEPENDENCY_EVIDENCE_CHANGED",
        )

    def _missing_plan_result(self, request: AgentRunRequest) -> AgentRunResult:
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text="Plan approval expired or was not found. Re-run planning and approve the new plan.",
            tool_calls=(),
            total_cost_usd=Decimal("0"),
            stop_reason="PLAN_NOT_FOUND_OR_EXPIRED",
        )

    def _unsafe_test_directive_result(self, request: AgentRunRequest) -> AgentRunResult:
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=(
                "The plan was rejected because one of its TEST commands is not allowed (only plain pytest commands "
                "are). None of the plan's file changes were applied and none of its tests were run. Ask again, or name "
                "the pytest command to run."
            ),
            tool_calls=(),
            total_cost_usd=Decimal("0"),
            stop_reason="UNSAFE_TEST_DIRECTIVE",
        )

    def _emit_agent_run(
        self,
        request: AgentRunRequest,
        result: AgentRunResult,
        *,
        matched_skills: tuple[str, ...],
        operation_control: TurnOperationControl | None = None,
    ) -> None:
        if self._event_sink is None:
            return
        # Post-teardown policy: ordinary agent_run telemetry is denied after transport abandonment.
        if operation_control is not None and operation_control.transport_abandoned():
            return
        self._event_sink(
            TelemetryEvent.agent_run(
                run_id=request.run_id,
                session_id=request.session_id,
                request_id=f"{request.run_id}:agent-run",
                occurred_at=datetime.now(tz=UTC),
                status=result.status.value,
                final_state=result.final_state,
                tool_names=tuple(call.tool_name for call in result.tool_calls),
                total_cost_usd=result.total_cost_usd,
                mutation_count=result.mutation_count,
                stop_reason=result.stop_reason,
                edit_failure_code=result.edit_failure_code,
                plan_store_operation=result.plan_store_operation,
                plan_store_error_type=result.plan_store_error_type,
                matched_skills=matched_skills,
                execution_mode=request.execution_mode.value,
                user_approval_id=request.approval.approval_id or "unauthorized_direct_run",
            )
        )

    def _transition(self, context: RuntimeContext, target: AgentState, *, reason: str = "") -> RuntimeContext:
        return self._transition_validator.transition(
            context,
            StateTransition(target=target, reason=reason),
        )

    def _register_known_effects(self, plan_text: str, gate: _DirectiveGate) -> None:
        """Register the plan's WRITE and TEST operations before anything runs (Plan 12.2 Task 2).

        A cancellation then suppresses every one that has not started, so the settled effect stays
        exact: a completed WRITE followed by a suppressed TEST is PARTIAL. The conditions mirror the
        executors, which skip a write to an unsafe path and run nothing from an unparseable plan.
        """
        from optimus.acp.lifecycle import DirectiveKind

        try:
            directives = parse_agent_plan(plan_text)
        except AgentDirectiveParseError:
            return
        operations: list[tuple[Any, str]] = []
        if directives.write is not None and self._is_safe_relative_path(directives.write.path):
            operations.append((DirectiveKind.WRITE, gate.operation_id("write", 0)))
        operations.extend((DirectiveKind.TEST, gate.operation_id("test", ordinal)) for ordinal in range(len(directives.tests)))
        gate.register(operations)

    def _execute_read_directives(
        self,
        plan_text: str,
        *,
        workspace_root: Path,
        toolbox: AgentToolbox,
        gate: _DirectiveGate,
        phase: str = "read",
        write_destination: tuple[Path, Path | None] | None = None,
    ) -> list[AgentToolCall]:
        from optimus.acp.lifecycle import DirectiveKind

        kind = DirectiveKind(phase)
        try:
            directives = parse_agent_plan(plan_text)
        except AgentDirectiveParseError:
            return []
        calls: list[AgentToolCall] = []
        for ordinal, relative_path in enumerate(directives.read_paths):
            if not self._is_safe_relative_path(relative_path):
                continue
            target = workspace_root / relative_path
            expected = write_destination[1] if write_destination is not None and Path(relative_path) == write_destination[0] else None
            if not target.is_file() and not self._reaches_guard_when_missing(workspace_root, relative_path, target):
                continue
            operation_id = gate.operation_id(phase, ordinal)
            gate.register([(kind, operation_id)])
            try:
                started, read = _run_gated(
                    gate,
                    kind,
                    operation_id,
                    partial(toolbox.read_file, target, requested=relative_path, expected_destination=expected),
                    effectful=False,
                )
            except WriteDestinationChanged:
                _write_destination_changed(gate, relative_path, suppress_write=True)
                break
            except OSError, UnicodeDecodeError:
                # _run_gated settled the READ failed_no_effect. A READ only informs: the plan's change was fixed at
                # planning time. A WRITE or EDIT of the same file meets the failure in its own read and stops typed (#700).
                continue
            if not started:
                break
            calls.append(read[1])
        return calls

    def _execute_write_directives(
        self,
        plan_text: str,
        *,
        workspace_root: Path,
        toolbox: AgentToolbox,
        gate: _DirectiveGate,
        expected_destination: Path | None,
    ) -> list[AgentToolCall]:
        from optimus.acp.lifecycle import DirectiveKind

        try:
            directives = parse_agent_plan(plan_text)
        except AgentDirectiveParseError:
            return []
        if directives.write is None:
            return []
        relative_path = directives.write.path
        if not self._is_safe_relative_path(relative_path):
            return []
        target = workspace_root / relative_path
        assert expected_destination is not None
        if isinstance(directives.write, AgentEditDirective):
            return self._execute_edit_directive(
                directives.write, target=target, toolbox=toolbox, gate=gate, expected_destination=expected_destination
            )
        content, base = directives.write.content, directives.write.base_sha256
        calls: list[AgentToolCall] = []
        write_id = gate.operation_id("write", 0)
        if base is None:  # as for an EDIT: replay accepts only a bound WRITE and never binds one itself (#258)
            gate.edit_failure = "WRITE_SOURCE_UNSEEN"
            gate.complete(DirectiveKind.WRITE, write_id, "suppressed")
            _log_edit(gate.run_id, relative_path, gate.edit_failure, base_sha256=None)
            return calls
        if base != ABSENT and target.exists():
            read_id = gate.operation_id("read-before-write", 0)
            gate.register([(DirectiveKind.READ, read_id)])
            try:
                started, read = _run_gated(
                    gate,
                    DirectiveKind.READ,
                    read_id,
                    partial(toolbox.read_file, target, requested=relative_path, expected_destination=expected_destination),
                    effectful=False,
                )
            except WriteDestinationChanged:
                _write_destination_changed(gate, relative_path, suppress_write=True)
                return calls
            except GuardDenied as denied:
                _guard_refused(gate, WRITE_GUARD_REFUSED, denied, suppress=[(DirectiveKind.WRITE, write_id)])
                return calls
            except (OSError, UnicodeDecodeError) as failed:
                # #689: the file is not UTF-8, or went away before its read. Nothing is written: no encoding is guessed and
                # the file keeps its bytes. The WRITE and the TESTs are suppressed; the plan ends WRITE_DIRECTIVE_NOT_EXECUTED.
                gate.write_failed = True
                gate.complete(DirectiveKind.WRITE, write_id, "suppressed")
                _log_write_failure(gate.run_id, failed)
                return calls
            if not started:
                return calls
            calls.append(read[1])
        try:
            started, write_call = _run_gated(
                gate,
                DirectiveKind.WRITE,
                write_id,
                partial(
                    toolbox.write_file,
                    target,
                    content,
                    requested=relative_path,
                    expected_state=base,
                    expected_destination=expected_destination,
                ),
                effectful=True,
            )
        except WriteDestinationChanged:
            _write_destination_changed(gate, relative_path)
            return calls
        except WriteSourceChanged:
            # _run_gated settled the WRITE: failed_no_effect, unless folders it made had to stay around a file that arrived.
            gate.edit_failure = "WRITE_TARGET_APPEARED" if base == ABSENT else "EDIT_SOURCE_CHANGED"
            _log_edit(gate.run_id, relative_path, gate.edit_failure, base_sha256=base)
            return calls
        except GuardDenied as denied:
            _guard_refused(gate, WRITE_GUARD_REFUSED, denied)
            return calls
        except WriteRefused as refused:
            # #410 R7: terminal for the plan, before any TEST; the registered TESTs are suppressed.
            gate.refused = refused
            for ordinal in range(len(directives.tests)):
                gate.complete(DirectiveKind.TEST, gate.operation_id("test", ordinal), "suppressed")
            return calls
        except OSError as failed:
            # #689: a folder or the file could not be written. _run_gated settled the WRITE; its TESTs are suppressed and
            # the plan ends WRITE_DIRECTIVE_NOT_EXECUTED. The cause is logged by type and errno, never the path.
            if base == ABSENT and isinstance(failed, WriteFailed) and failed.step == "replace" and os.path.lexists(target):
                gate.edit_failure = "WRITE_TARGET_APPEARED"  # Windows: the rename would not go over a file that arrived (#258)
                _log_edit(gate.run_id, relative_path, gate.edit_failure, base_sha256=base)
                return calls
            gate.write_failed = True
            _log_write_failure(gate.run_id, failed)
            return calls
        if started:
            calls.append(write_call)
        return calls

    def _execute_edit_directive(
        self,
        edit: AgentEditDirective,
        *,
        target: Path,
        toolbox: AgentToolbox,
        gate: _DirectiveGate,
        expected_destination: Path,
    ) -> list[AgentToolCall]:
        """Apply an approved, bound EDIT (#407): a raw gated read, the blocks applied to it, then one raw gated
        write that re-checks the base after the guard. Any applicability failure writes nothing."""
        from optimus.acp.lifecycle import DirectiveKind

        write_id = gate.operation_id("write", 0)
        calls: list[AgentToolCall] = []

        def not_applicable(code: str) -> list[AgentToolCall]:
            gate.edit_failure = code
            gate.complete(DirectiveKind.WRITE, write_id, "suppressed")
            _log_edit(gate.run_id, edit.path, code, base_sha256=edit.base_sha256)
            return calls

        if edit.base_sha256 is None:  # replay accepts only a bound EDIT and never binds one itself
            return not_applicable("EDIT_SOURCE_UNSEEN")
        if not target.is_file():
            return not_applicable("EDIT_TARGET_MISSING")
        read_id = gate.operation_id("read-before-write", 0)
        gate.register([(DirectiveKind.READ, read_id)])
        try:
            started, read = _run_gated(
                gate,
                DirectiveKind.READ,
                read_id,
                partial(toolbox.read_file, target, requested=edit.path, newline="", expected_destination=expected_destination),
                effectful=False,
            )
        except WriteDestinationChanged:
            return not_applicable("WRITE_DESTINATION_CHANGED")
        except UnicodeDecodeError:
            return not_applicable("EDIT_NOT_UTF8")
        except GuardDenied as denied:
            _guard_refused(gate, WRITE_GUARD_REFUSED, denied, suppress=[(DirectiveKind.WRITE, write_id)])
            return calls
        except OSError as failed:
            # #700: the file went away or is locked: as a WRITE's read-before-write (#689), nothing is written, the WRITE
            # and the TESTs are suppressed and the plan ends WRITE_DIRECTIVE_NOT_EXECUTED.
            gate.write_failed = True
            gate.complete(DirectiveKind.WRITE, write_id, "suppressed")
            _log_write_failure(gate.run_id, failed)
            return calls
        if not started:
            return calls
        text, read_call = read
        calls.append(read_call)
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != edit.base_sha256:
            return not_applicable("EDIT_SOURCE_CHANGED")
        try:
            content = apply_edit_blocks(text, edit.blocks)
        except EditNotApplicable as failure:
            return not_applicable(failure.code)
        write = partial(
            toolbox.write_file,
            target,
            content,
            requested=edit.path,
            newline="",
            expected_sha256=edit.base_sha256,
            expected_state=None,
            expected_destination=expected_destination,
        )
        try:
            started, write_call = _run_gated(gate, DirectiveKind.WRITE, write_id, write, effectful=True)
        except WriteDestinationChanged:
            _write_destination_changed(gate, edit.path)
            return calls
        except WriteSourceChanged:
            # _run_gated has settled the WRITE as failed_no_effect: the check precedes the write.
            gate.edit_failure = "EDIT_SOURCE_CHANGED"
            _log_edit(gate.run_id, edit.path, "EDIT_SOURCE_CHANGED", base_sha256=edit.base_sha256)
            return calls
        except GuardDenied as denied:
            _guard_refused(gate, WRITE_GUARD_REFUSED, denied)
            return calls
        except OSError as failed:
            # #700: as a WRITE's (#689): _run_gated settled the WRITE, the TESTs are suppressed, WRITE_DIRECTIVE_NOT_EXECUTED.
            gate.write_failed = True
            _log_write_failure(gate.run_id, failed)
            return calls
        if started:
            calls.append(write_call)
            _log_edit(
                gate.run_id,
                edit.path,
                "EDIT_APPLIED",
                base_sha256=edit.base_sha256,
                result_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
            )
        return calls

    def _execute_test_directives(
        self,
        plan_text: str,
        *,
        toolbox: AgentToolbox,
        gate: _DirectiveGate,
    ) -> list[AgentToolCall]:
        from optimus.acp.lifecycle import DirectiveKind

        directives = parse_agent_plan(plan_text)
        if gate.edit_failure is not None or gate.guard_refused is not None or gate.write_failed:
            # A plan's TESTs check its change; with the EDIT or WRITE not applied, none of them runs.
            for ordinal in range(len(directives.tests)):
                gate.complete(DirectiveKind.TEST, gate.operation_id("test", ordinal), "suppressed")
            return []
        calls: list[AgentToolCall] = []
        from optimus.context.memory_workspace import head_branch as current_branch  # Plan 12.16: sampled here, no subprocess

        workspace = getattr(toolbox, "_workspace_root", None)
        sampled = current_branch(workspace) if workspace is not None and directives.tests else None
        for ordinal, command in enumerate(directives.tests):
            # A test that runs and exits non-zero still executed: its terminal is "succeeded" and its
            # failing verdict stays in the tool call's summary. Each TEST gets one deadline and the
            # turn's cancellation (Plan 12.3, Design 8).
            run = partial(
                toolbox.run_tests,
                command,
                deadline=time.monotonic() + self._test_deadline_seconds,
                cancelled=gate.halt_requested,
            )
            try:
                started, call = _run_gated(gate, DirectiveKind.TEST, gate.operation_id("test", ordinal), run, effectful=True)
            except MutationForbidden as denied:  # the mutation gate or the shell guard, before any process (#589)
                unstarted = [(DirectiveKind.TEST, gate.operation_id("test", n)) for n in range(ordinal + 1, len(directives.tests))]
                _guard_refused(gate, TEST_GUARD_REFUSED, denied, suppress=unstarted)
                break
            except (CommandStopped, OSError) as raised:
                if isinstance(raised, CommandStopped):
                    stop = raised
                    if stop.outcome == "not_started" and stop.__cause__ is not None:
                        _log_test_failure(gate.run_id, stop.__cause__, program=command[0], step="launch")
                else:  # #700: the command failed after it started; nothing confirmed it stopped
                    _log_test_failure(gate.run_id, raised, program=command[0], step="running")
                    stop = CommandStopped("stop_unconfirmed", "failed while running: the command may still be running")
                calls.append(
                    AgentToolCall(
                        tool_name="test_runner" if parse_recipe(command) is None else "native_recipe",
                        summary=f"{'did not start' if stop.outcome == 'not_started' else 'ran'} {format_test_command(command)}: {stop}",
                        authorization_outcome="ALLOW",
                        status="failed",  # it did not run, or did not finish: never a completed card (#707)
                        directive_ordinal=ordinal,
                        execution_branch=sampled,
                    )
                )
                if stop.outcome == "cancelled":
                    gate.halted = True
                    break
                # Terminal for the plan: the later directives are suppressed.
                gate.stopped = stop
                for later in range(ordinal + 1, len(directives.tests)):
                    gate.complete(DirectiveKind.TEST, gate.operation_id("test", later), "suppressed")
                break
            if not started:
                break
            after = current_branch(workspace) if workspace is not None else None
            branch = sampled if after == sampled else ""  # a switch while it ran: no branch can be vouched for
            calls.append(call.model_copy(update={"directive_ordinal": ordinal, "execution_branch": branch}))  # Plan 12.16: typed facts
            sampled = after
        return calls

    def _cancelled_execution_result(
        self,
        *,
        request: AgentRunRequest,
        plan_text: str,
        tool_calls: list[AgentToolCall],
        mutation_count: int,
        total_cost_usd: Decimal,
        plan_hash: str | None,
        cost_complete: bool = True,
        unknown_cost_attempt_count: int = 0,
    ) -> AgentRunResult:
        """The turn stopped before every approved operation started (Plan 12.2 Task 2).

        Work that ran before the cancellation is reported; nothing after it started. ``cancelled``
        maps to a cancelled conversation outcome and ACP stop reason.
        """
        return self._build_result(
            request=request,
            status=AgentRunStatus.TERMINATED,
            final_state="TERMINATED",
            output_text=plan_text,
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            mutation_count=mutation_count,
            plan_hash=plan_hash,
            stop_reason="cancelled",
            cost_complete=cost_complete,
            unknown_cost_attempt_count=unknown_cost_attempt_count,
            candidate_plan_text=plan_text,
        )

    def _edit_failure_result(
        self,
        *,
        request: AgentRunRequest,
        code: str,
        path: str,
        tool_calls: list[AgentToolCall],
        total_cost_usd: Decimal,
        plan_hash: str | None,
        cost_complete: bool = True,
        unknown_cost_attempt_count: int = 0,
    ) -> AgentRunResult:
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=edit_failure_text(code, path),
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            stop_reason="EDIT_NOT_APPLICABLE",
            edit_failure_code=code,
            plan_hash=plan_hash,
            cost_complete=cost_complete,
            unknown_cost_attempt_count=unknown_cost_attempt_count,
        )

    def _write_execution_failure_if_needed(
        self,
        *,
        request: AgentRunRequest,
        plan_text: str,
        tool_calls: list[AgentToolCall],
        total_cost_usd: Decimal,
        plan_hash: str | None,
    ) -> AgentRunResult | None:
        try:
            directives = parse_agent_plan(plan_text)
        except AgentDirectiveParseError:
            return None
        if directives.write is None:
            return None
        if any(call.tool_name == "write_file" for call in tool_calls):
            return None
        return self._build_result(
            request=request,
            status=AgentRunStatus.FAILED,
            final_state="FAILED",
            output_text=plan_text,
            tool_calls=tuple(tool_calls),
            total_cost_usd=total_cost_usd,
            stop_reason="WRITE_DIRECTIVE_NOT_EXECUTED",
            plan_hash=plan_hash,
        )

    @staticmethod
    def _initial_workspace_file_sizes(
        workspace_root: Path,
        relative_paths: tuple[str, ...],
    ) -> dict[str, int]:
        root = workspace_root.resolve()
        sizes: dict[str, int] = {}
        for relative_path in relative_paths:
            candidate = (root / relative_path).resolve()
            try:
                candidate.relative_to(root)
            except ValueError:
                continue
            if candidate.is_file():
                # One that goes between the check and stat has no size, like one gone before the check (#726).
                with contextlib.suppress(FileNotFoundError, NotADirectoryError):
                    sizes[relative_path] = candidate.stat().st_size
        return sizes

    @staticmethod
    def _is_safe_relative_path(path_text: str) -> bool:
        path = Path(path_text)
        if path.is_absolute():
            return False
        return ".." not in path.parts

    @staticmethod
    def _reaches_guard_when_missing(workspace_root: Path, relative_path: str, target: Path) -> bool:
        """Plan 12.2 READ: a READ of a reserved or unresolvable target reaches the audited guard even when it names no
        file, so its refusal is audited and its directive ends failed_no_effect. Only an ordinary missing target is
        skipped, as before. The judgement uses path metadata alone."""
        if has_runtime_component(Path(relative_path).parts):
            return True
        resolved = resolve_target(target)
        if resolved is None:
            return True
        return target_reserved(resolved, resolve_target(workspace_root) or workspace_root)

    def _run_chat_answer(
        self,
        *,
        request: AgentRunRequest,
        scope: _RunScope,
        context: RuntimeContext,
        toolbox: AgentToolbox,
        halt_requested: Callable[[], bool] | None = None,
        operation_control: TurnOperationControl | None = None,
        context_packer: ContextPacker | None = None,
    ) -> AgentRunResult:
        """Plan 12.1 Chat: one Gateway call, a prose answer, no directive execution. With a context index (Plan 12.10) the model
        may first spend up to four read-only search rounds, then gets one more call with tools withdrawn, and nothing else runs.

        Workspace-file selection sees the prior conversation plus the current
        prompt (as Agent's does), while the model input carries the current
        prompt only once. Every terminal failure returns corrective text in
        ``output_text`` and a non-success status; nothing here retries.

        The Gateway call runs under the turn's GATEWAY directive lifecycle, as a
        planning call does: it is not started once the turn is halted, and its
        terminal state feeds the turn settlement's cost completeness. A bound request is bound to the
        complete final input, after its notice where the route needs one; an undelivered notice sends
        nothing. Every provider attempt is reported, classified as every stage classifies it.
        """
        if request.selection_text is not None:
            # Plan 12.2 Task 9: an attached turn selects from its exact text, never from a summary.
            selection_text = request.selection_text
        else:
            selection_text = f"{request.conversation_envelope}\n{request.task}" if request.conversation_envelope else request.task
        memory = getattr(context_packer, "memory", None)  # Plan 12.10: the turn's context index, when it has one
        workspace_context = self._turn_context(request, selection_text, context_packer)
        scope.history_dropped[:] = [len(workspace_context.history_omissions)]
        if self._workspace_context_observer is not None:
            self._workspace_context_observer(request, workspace_context)
        if workspace_context.blocking_stop_reason is not None:
            return self._chat_failure(
                request,
                stop_reason=workspace_context.blocking_stop_reason,
                output_text=workspace_context.blocking_message or "Workspace context could not be assembled.",
            )
        repo_map = "" if memory is None else memory.repo_map()
        calls: list[AgentToolCall] = []
        index_blocks: tuple[IndexBlock, ...] = ()
        index_results = ""
        dependencies = getattr(memory, "dependencies", None)
        rounds = 0
        spent = Decimal("0")
        unknown_so_far = 0

        def fail(
            *,
            stop_reason: str,
            output_text: str | None = None,
            status: AgentRunStatus = AgentRunStatus.FAILED,
            total_cost_usd: Decimal = Decimal("0"),
            cost_complete: bool = True,
            unknown_cost_attempt_count: int | None = None,
        ) -> AgentRunResult:
            # An earlier search round's cost and tool calls stay part of the turn however it ends.
            unknown = unknown_cost_attempt_count if unknown_cost_attempt_count is not None else 0 if cost_complete else 1
            return self._chat_failure(
                request,
                stop_reason=stop_reason,
                output_text=output_text,
                status=status,
                total_cost_usd=spent + total_cost_usd,
                cost_complete=cost_complete and not unknown_so_far,
                unknown_cost_attempt_count=unknown + unknown_so_far,
                tool_calls=tuple(calls),
            )

        context_text = workspace_context.text
        while True:
            tools_open = memory is not None and rounds < MAX_INDEX_ROUNDS
            build = _chat_builder(
                request, context_text, memory=memory, repo_map=repo_map, index_results=index_results, tools_open=tools_open
            )
            if context_packer is None:
                chat_input = build(request.conversation_envelope)
            else:
                fallback = workspace_context.fallback_text if context_text != workspace_context.fallback_text else None
                fitted = context_packer.fit(build, smaller_next=fallback is not None)
                if fitted is None and fallback is not None and not (halt_requested is not None and halt_requested()):
                    # The full Chat request, including history and any search results, exceeds the route's input limit. Try the smaller
                    # pack from the same preparation once. With added entries, this precedes shortening history (ADR-069).
                    context_text = fallback
                    fitted = context_packer.fit(
                        _chat_builder(
                            request, context_text, memory=memory, repo_map=repo_map, index_results=index_results, tools_open=tools_open
                        )
                    )
                    # Record it only once the smaller pack fits (a halt or gateway failure may still follow); the turn's own hook also
                    # records the smaller pack's files in lineage and /why (Codex CP3); a packer without one leaves it to the index
                    record = getattr(context_packer, "record_fit_retry", None) or getattr(memory, "record_fit_retry", None)
                    # After the first send, the grown pack has already carried every block in the smaller pack, so keep the rows of the
                    # files that earlier request carried (Fable review of the CP3 fix).
                    if fitted is not None and rounds == 0 and callable(record):
                        record()
                    elif fitted is not None and rounds > 0 and callable(later := getattr(memory, "record_later_fit_retry", None)):
                        later()  # marks the retry for /why and keeps the rows (Codex review of the CP3 fix)
                if fitted is None:
                    if halt_requested is not None and halt_requested():
                        return fail(stop_reason="CHAT_HALTED", status=AgentRunStatus.TERMINATED)
                    # A summary this turn may have stopped the shared route (#400; Codex round 41). Packers that
                    # predate the fact (test doubles) have none.
                    stopped_text = (
                        CHAT_ROUTE_STOPPED_MESSAGES["CHAT_CONTEXT_CAPACITY_EXCEEDED"]
                        if getattr(context_packer, "route_stopped", False) is True
                        else None
                    )
                    return fail(stop_reason="CHAT_CONTEXT_CAPACITY_EXCEEDED", output_text=stopped_text)
                chat_input = fitted
            if halt_requested is not None and halt_requested():
                return fail(stop_reason="CHAT_HALTED", status=AgentRunStatus.TERMINATED)
            reply = self._chat_call(
                request=request,
                scope=scope,
                chat_input=chat_input,
                stable_prefix=""
                if memory is None
                else indexed_chat_prefix(repo_map=repo_map, tools_enabled=tools_open, deps_enabled=dependencies is not None),
                ordinal=rounds + 1,
                prior_cost=spent,
                operation_control=operation_control,
                context_packer=context_packer,
                fail=fail,
                on_dispatch=None
                if dependencies is None
                else functools.partial(
                    dependencies.dispatched, planning_round=rounds + 1, attempt=1, blocks=dependency_evidence(index_blocks)
                ),
            )
            if isinstance(reply, AgentRunResult):
                return reply
            spent += reply.cost_usd
            unknown_so_far += reply.unknown
            try:
                requests = None if memory is None else parse_index_tool_reply(reply.answer)
            except AgentDirectivePathError:
                # #583: tool syntax is not an answer, and this one holds a refused argument; run and show neither.
                return fail(stop_reason="CHAT_TOOL_ARGUMENT_REFUSED")
            if requests is None:
                break
            if not tools_open:
                # No fifth round, and tool syntax is not an answer.
                return fail(stop_reason="CHAT_SEARCH_LIMIT_REACHED")
            assert memory is not None  # `requests` is only ever parsed with one
            ran = run_index_tools(
                requests,
                memory,
                toolbox,
                halted=halt_requested or (lambda: False),
                event_sink=self._event_sink,
                run_id=request.run_id,
                session_id=request.session_id,
            )
            calls.extend(ran.calls)
            index_blocks = keep_newest(index_blocks + ran.blocks)
            index_results = render_blocks(index_blocks)
            # A reply of only repeats has nothing new to look at, so the next call is the final one.
            rounds = rounds + 1 if ran.novel else MAX_INDEX_ROUNDS
        answer = reply.answer
        if memory is not None and rounds >= MAX_INDEX_ROUNDS:
            answer = f"{answer}\n\n{LIMIT_NOTICE}"
        if dependencies is not None and (notes := dependencies.notices()):
            # Plan 12.17 Task 4 (O1): the host's fixed labels and coverage follow the answer, whatever its prose says
            answer = answer + "\n\n" + "\n".join(notes)
        # Plan 2's validated path for a non-AGENT result: PLANNING -> PLAN_READY -> CHAT_ONLY.
        context = self._transition(context, AgentState.PLAN_READY)
        self._transition(context, AgentState.CHAT_ONLY)
        return self._build_result(
            request=request,
            status=AgentRunStatus.COMPLETED,
            final_state="CHAT_ONLY",
            output_text=answer,
            tool_calls=tuple(calls),
            total_cost_usd=spent,
            cost_complete=not unknown_so_far,
            unknown_cost_attempt_count=unknown_so_far,
        )

    def _turn_context(self, request: AgentRunRequest, selection_text: str, context_packer: ContextPacker | None) -> WorkspaceContextResult:
        """Today's selection, or with a context index its ranked pack, sized by this route's own estimator and usable input."""
        memory = getattr(context_packer, "memory", None)
        result: WorkspaceContextResult
        if memory is None:  # an engine-absent ACP turn selects from its decoded history, never its JSON envelope (#555)
            prompt, text = (
                (request.workspace_selection.prompt, request.workspace_selection.text)
                if request.workspace_selection is not None
                else (request.task, selection_text)
            )
            result = assemble_workspace_context_for_prompt(request.workspace_root, task=text, prompt=prompt)
        else:
            result = memory.assemble(
                run_id=request.run_id,
                task=request.task,
                selection_text=selection_text,
                model_id=context_packer.model_id,  # type: ignore[union-attr]
                estimate=context_packer.estimate_request,  # type: ignore[union-attr]
                usable_input_tokens=context_packer.usable_input_tokens,  # type: ignore[union-attr]
                pack_budget=getattr(context_packer, "pack_budget", None),
                # Plan 12.15: the overflow outline (Plan 12.14, D4) stays dormant; no task, summary wording or history can ask for one.
            )
        report = getattr(context_packer, "record_context", None)
        if report is not None:  # Plan 12.11: what the turn carried, for memory lineage
            report(result)
        return result

    def _chat_call(
        self,
        *,
        request: AgentRunRequest,
        scope: _RunScope,
        chat_input: str,
        stable_prefix: str,
        ordinal: int,
        prior_cost: Decimal,
        operation_control: TurnOperationControl | None,
        context_packer: ContextPacker | None,
        fail: Callable[..., AgentRunResult],
        on_dispatch: Callable[[], None] | None = None,
    ) -> _ChatReply | AgentRunResult:
        """One Gateway call of a Chat turn; `ordinal` is 1 unless the turn has search rounds. A reply that cannot be an answer fails the turn."""
        bound = None
        if scope.route is not None:
            # Bound before the Gateway lease, so a request whose notice was not delivered is never a
            # started provider attempt.
            bound = scope.route.bind(stage="answer", input_text=chat_input, stable_prefix=stable_prefix)
            if bound is None:
                self._report_attempts(
                    request, scope, settled_turn=ordinal, wire_attempt=1, attempts=(_NOT_SENT,), identity=scope.route.identity
                )
                return fail(stop_reason="CHAT_NOTICE_UNDELIVERED")
        from optimus.acp.lifecycle import DirectiveKind

        op_id = f"gateway:{ordinal}:1"
        if operation_control is not None:
            operation_control.register_operations([(DirectiveKind.GATEWAY, op_id)])
            if not operation_control.try_start(DirectiveKind.GATEWAY, op_id).granted:
                return fail(stop_reason="CHAT_HALTED", status=AgentRunStatus.TERMINATED)

        def complete(terminal_state: str) -> None:
            if operation_control is not None:
                operation_control.complete_directive(DirectiveKind.GATEWAY, op_id, terminal_state)

        if context_packer is not None:
            # Plan 12.2 Task 10: the attached meter reads only inputs actually sent.
            context_packer.record_dispatch(chat_input)
        elif scope.route is not None:
            # Release supplement V1: without an engine, the request meter reads the bound route's capacity.
            scope.route.record_dispatch(chat_input)
        if on_dispatch is not None:
            on_dispatch()  # Plan 12.17 Task 4: the dependency evidence in this request is now bound, whatever follows
        identity = _identity(bound)
        try:
            with capturing(CaptureIntent(request.run_id, f"{request.run_id}:answer:{ordinal}:1", "answer", requested_model=scope.model)):
                response = self._gateway_client.create_response(
                    model=scope.model,
                    input_text=chat_input,
                    metadata=_with_request_id(
                        {
                            "run_id": request.run_id,
                            "session_id": request.session_id,
                            "purpose": "advisory_answer",
                            "task": request.task,
                        },
                        bound,
                    ),
                    **_binding_kwargs(bound),
                )
        except Exception as exc:
            # One classifier for every stage (Codex CP3 ruling R3): a proven preflight refusal cost
            # nothing; transport loss or any failure without settled usage stays unknown. An
            # accounting-integrity error propagates out of the turn once everything was recorded.
            try:
                attempts = self._account(
                    request,
                    scope,
                    usage=getattr(exc, "gateway_usage", None),
                    classify=_failure_classifier(exc),
                    identity=identity,
                    settled_turn=ordinal,
                    failure=exc,
                )
            except Exception:
                complete("cost_unknown")
                raise
            unknown = sum(1 for attempt in attempts if attempt.cost_usd is None)
            known = sum((attempt.cost_usd for attempt in attempts if attempt.cost_usd is not None), Decimal("0"))
            complete("cost_unknown" if unknown else "failed")
            # r8 offline correction: a proven stopped experimental route gets its no-retry text; nothing else changes.
            stopped = stops_experimental_route(exc, experimental=scope.route is not None and scope.route.experimental)

            def text(stop_reason: str) -> str | None:
                return CHAT_ROUTE_STOPPED_MESSAGES[stop_reason] if stopped else None

            if unknown:
                return fail(
                    stop_reason="CHAT_GATEWAY_COST_UNKNOWN",
                    output_text=text("CHAT_GATEWAY_COST_UNKNOWN"),
                    total_cost_usd=known,
                    cost_complete=False,
                    unknown_cost_attempt_count=unknown,
                )
            if is_input_capacity_refusal(exc):
                return fail(stop_reason="CHAT_INPUT_CAPACITY_EXCEEDED")
            if is_gateway_registry_mismatch(exc):
                mismatch = gateway_registry_mismatch_text("CHAT_GATEWAY_REGISTRY_MISMATCH", request.workspace_root)
                return fail(stop_reason="CHAT_GATEWAY_REGISTRY_MISMATCH", output_text=mismatch)
            if is_preflight_refusal(exc):
                return fail(stop_reason="CHAT_GATEWAY_REFUSED", output_text=text("CHAT_GATEWAY_REFUSED"))
            return fail(stop_reason="CHAT_GATEWAY_FAILURE", output_text=text("CHAT_GATEWAY_FAILURE"), total_cost_usd=known)

        complete("succeeded")
        attempts = self._account(
            request,
            scope,
            usage=response.gateway_usage,
            classify=lambda: attempts_from_response(response),
            identity=identity,
            settled_turn=ordinal,
        )
        total_cost_usd = response.gateway_usage.cost_usd
        overall_cost = prior_cost + total_cost_usd
        # A routed success can follow an earlier attempt whose cost is unknown; it stays unknown.
        unknown = sum(1 for attempt in attempts if attempt.cost_usd is None)
        # Plan 12.2 Task 11: a product answer above the former $0.05 is delivered; only an evaluation
        # caller's explicit cap withholds it.
        if request.max_cost_usd is not None and overall_cost > request.max_cost_usd:
            return fail(
                stop_reason="BUDGET_EXHAUSTED",
                status=AgentRunStatus.TERMINATED,
                total_cost_usd=total_cost_usd,
                cost_complete=not unknown,
                unknown_cost_attempt_count=unknown,
            )
        answer = response.output_text.strip()
        if response.length_limited:
            # Shown, but never reported as a complete successful answer (Plan 12.2 Task 5).
            notice = CHAT_FAILURE_MESSAGES["CHAT_OUTPUT_TRUNCATED"]
            return fail(
                stop_reason="CHAT_OUTPUT_TRUNCATED",
                output_text=f"{answer}\n\n{notice}" if answer else notice,
                total_cost_usd=total_cost_usd,
                cost_complete=not unknown,
                unknown_cost_attempt_count=unknown,
            )
        if response.stopped_unfinished:
            # Ended by a content filter or provider error: not shown as an answer at all (operator
            # decision 2026-10-02, Claude and Codex concurring). The receipt above is kept.
            return fail(
                stop_reason="CHAT_OUTPUT_UNFINISHED",
                total_cost_usd=total_cost_usd,
                cost_complete=not unknown,
                unknown_cost_attempt_count=unknown,
            )
        if not answer:
            return fail(
                stop_reason="CHAT_EMPTY_ANSWER",
                total_cost_usd=total_cost_usd,
                cost_complete=not unknown,
                unknown_cost_attempt_count=unknown,
            )
        return _ChatReply(answer, total_cost_usd, unknown)

    def _chat_failure(
        self,
        request: AgentRunRequest,
        *,
        stop_reason: str,
        output_text: str | None = None,
        status: AgentRunStatus = AgentRunStatus.FAILED,
        total_cost_usd: Decimal = Decimal("0"),
        cost_complete: bool = True,
        unknown_cost_attempt_count: int | None = None,
        tool_calls: tuple[AgentToolCall, ...] = (),
    ) -> AgentRunResult:
        return self._build_result(
            request=request,
            status=status,
            final_state=status.value.upper(),
            output_text=output_text or CHAT_FAILURE_MESSAGES[stop_reason],
            tool_calls=tool_calls,
            total_cost_usd=total_cost_usd,
            stop_reason=stop_reason,
            cost_complete=cost_complete,
            unknown_cost_attempt_count=(
                unknown_cost_attempt_count if unknown_cost_attempt_count is not None else 0 if cost_complete else 1
            ),
        )

    @staticmethod
    def _build_result(
        *,
        request: AgentRunRequest,
        status: AgentRunStatus,
        final_state: str,
        output_text: str,
        tool_calls: tuple[AgentToolCall, ...],
        total_cost_usd: Decimal,
        mutation_count: int = 0,
        plan_hash: str | None = None,
        stop_reason: str | None = None,
        edit_failure_code: str | None = None,
        cost_complete: bool = True,
        unknown_cost_attempt_count: int = 0,
        candidate_plan_text: str | None = None,
    ) -> AgentRunResult:
        return AgentRunResult(
            approval_id=request.approval.approval_id if request.approval.approved else None,
            run_id=request.run_id,
            session_id=request.session_id,
            execution_mode=request.execution_mode,
            status=status,
            final_state=final_state,
            output_text=output_text,
            tool_calls=tool_calls,
            total_cost_usd=total_cost_usd,
            cost_complete=cost_complete,
            unknown_cost_attempt_count=unknown_cost_attempt_count,
            mutation_count=mutation_count,
            provider_keys_resolvable=(),
            plan_hash=plan_hash,
            stop_reason=stop_reason,
            edit_failure_code=edit_failure_code,
            candidate_plan_text=candidate_plan_text,
        )


def _epoch_ms() -> int:
    return int(datetime.now(tz=UTC).timestamp() * 1000)


# A request whose required notice was not delivered: never sent, so it certainly cost nothing.
_NOT_SENT = ProviderAttempt(number=1, outcome="not_sent", cost_usd=Decimal("0"))


def _identity(bound: BoundRequest | None) -> RouteIdentity | None:
    return bound.identity if bound is not None else None


def _binding_kwargs(bound: BoundRequest | None) -> dict[str, Any]:
    """The binding to send, only when one exists: an unbound request is today's request, unchanged."""
    return {"route_binding": bound.binding} if bound is not None else {}


def _with_request_id(metadata: dict[str, Any], bound: BoundRequest | None) -> dict[str, Any]:
    return {**metadata, "request_id": bound.request_id} if bound is not None else metadata


def _bind_edit(plan_text: str, edit: AgentEditDirective, workspace_root: Path, target: Path, evidence: Mapping[str, str]) -> str:
    """Bind the model's EDIT to the digest of the raw evidence it was shown, once that still matches the file."""
    from optimus.agent.planning_loop import PlanningReadError, verify_planning_source_hash

    evidence_sha256 = evidence.get(Path(edit.path).as_posix())
    if evidence_sha256 is None:
        raise EditNotApplicable("EDIT_SOURCE_UNSEEN")
    try:
        verify_planning_source_hash(
            workspace_root=workspace_root, path=target.relative_to(workspace_root).as_posix(), expected_sha256=evidence_sha256
        )
    except PlanningReadError as exc:
        changed = exc.code == "PLANNING_READ_SOURCE_CHANGED"
        raise EditNotApplicable("EDIT_SOURCE_CHANGED" if changed else "EDIT_TARGET_MISSING") from exc
    return bind_edit_base(plan_text, base_sha256=evidence_sha256)


def _bind_whole_file(plan_text: str, write: AgentWriteDirective, target: Path, whole_files: Mapping[str, str]) -> str:
    """Bind the model's WRITE to what is at its admitted destination: nothing, or bytes the final planning turn showed (#258)."""
    if in_state(target, ABSENT):
        return bind_write_base(plan_text, base=ABSENT)
    evidence_sha256 = whole_files.get(Path(write.path).as_posix())
    if evidence_sha256 is None:
        raise EditNotApplicable("WRITE_SOURCE_UNSEEN")
    try:
        current = in_state(target, evidence_sha256)
    except OSError:
        current = False
    if not current:
        raise EditNotApplicable("EDIT_SOURCE_CHANGED")
    return bind_write_base(plan_text, base=evidence_sha256)


def _bytes_after(write: AgentWriteDirective | AgentEditDirective, target: Path) -> bytes:
    """The bytes a bound WRITE or EDIT will leave, by the functions that write them (Plan 12.18)."""
    try:
        existing = None if write.base_sha256 == ABSENT else target.read_bytes()
        if existing is not None and hashlib.sha256(existing).hexdigest() != write.base_sha256:
            raise NativeUnavailable("file_unreadable")
        if isinstance(write, AgentEditDirective):
            return apply_edit_blocks((existing or b"").decode("utf-8"), write.blocks).encode("utf-8")
        return fit_body_to_file(write.content, existing).encode("utf-8")
    except (OSError, ValueError, EditNotApplicable) as error:  # the WRITE or EDIT itself will be refused with its own reason
        raise NativeUnavailable("file_unreadable") from error


def _reads_as_main(plan_text: str) -> bool:
    """#711: main's grammar (no quoted paths) reads the plan exactly as the current one does, or fails as it does."""

    def outcome(quoted_paths: bool) -> object:
        try:
            return parse_agent_plan(plan_text, quoted_paths=quoted_paths)
        except AgentDirectiveParseError as exc:
            return (type(exc), exc.args)  # compared, never shown or logged

    return outcome(True) == outcome(False)


def _edit_path(plan_text: str) -> str:
    write = parse_agent_plan(plan_text).write
    return write.path if write is not None else ""


def _log_edit(run_id: str, path: str, outcome: str, *, base_sha256: str | None, result_sha256: str | None = None) -> None:
    """Every EDIT outcome keeps its closed code and digests in the debug trace; never file or model content."""
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    acp_debug_log(
        location="runner.py:edit",
        message="edit outcome",
        data=lambda: {"path": path, "outcome": outcome, "base_sha256": base_sha256, "result_sha256": result_sha256},
        hypothesis_id="P407-EDIT",
        run_id=run_id,
        level=DiagnosticLevel.DEBUG if outcome == "EDIT_APPLIED" else DiagnosticLevel.WARNING,
    )


def _log_destination_binding_refusal(
    run_id: str,
    reason: Literal[
        "destination.binding_missing", "destination.binding_invalid", "destination.identity_mismatch", "destination.binding_unexpected"
    ],
) -> None:
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log

    acp_debug_log(
        location="runner.py:destination_binding_refusal",
        message="approved plan destination binding refused",
        data=lambda: {"reason": reason},
        hypothesis_id="P906-DESTINATION-BINDING",
        run_id=run_id,
        level=DiagnosticLevel.WARNING,
    )


def _destination_id(name: str) -> str:
    return hashlib.sha256(name.encode("utf-8")).hexdigest()


def _write_destination_changed(gate: _DirectiveGate, path: str, *, suppress_write: bool = False) -> None:
    from optimus.acp.lifecycle import DirectiveKind

    gate.edit_failure = "WRITE_DESTINATION_CHANGED"
    if suppress_write:
        gate.complete(DirectiveKind.WRITE, gate.operation_id("write", 0), "suppressed")
    _log_edit(gate.run_id, path, gate.edit_failure, base_sha256=None)


def _record_matches_request(record: AgentPlanRecord, request: AgentRunRequest) -> bool:
    return (
        # Codex CP2 4: the approved hash names the text that executes, not only the storage key it was found under
        hashlib.sha256(record.plan_text.encode("utf-8")).hexdigest() == request.approval.plan_hash
        and record.task == request.task
        # Plan 12.2 Task 9: the admitted context the plan was made on (None for engine-absent turns).
        and record.context_digest == request.context_digest
        and record.execution_mode is request.execution_mode
        and Path(record.workspace_root).resolve() == request.workspace_root
    )


def _failure_classifier(exc: BaseException) -> Callable[[], tuple[ProviderAttempt, ...]]:
    def classify() -> tuple[ProviderAttempt, ...]:
        return attempts_from_failure(exc)

    return classify
