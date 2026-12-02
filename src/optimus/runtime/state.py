from __future__ import annotations

from dataclasses import dataclass, replace
from enum import StrEnum

from optimus.runtime.modes import ExecutionMode
from optimus.runtime.mutation import MutationForbidden


class AgentState(StrEnum):
    IDLE = "IDLE"
    PLANNING = "PLANNING"
    PLAN_READY = "PLAN_READY"
    CHAT_ONLY = "CHAT_ONLY"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    EXECUTING = "EXECUTING"
    TOOL_CALLING = "TOOL_CALLING"
    VALIDATING = "VALIDATING"
    FAILED = "FAILED"
    COMPLETED = "COMPLETED"
    TERMINATED = "TERMINATED"


@dataclass(frozen=True)
class RuntimeContext:
    execution_mode: ExecutionMode
    state: AgentState = AgentState.IDLE
    approval_granted: bool = False
    user_approval_id: str | None = None
    retry_count: int = 0
    max_retries: int = 3
    failure_context: str | None = None
    user_escalation: bool = False


@dataclass(frozen=True)
class StateTransition:
    target: AgentState
    reason: str


@dataclass(frozen=True)
class AwaitingApproval:
    approval_id: str
    requested_at_ms: int
    timeout_ms: int

    def grant(self, context: RuntimeContext) -> RuntimeContext:
        self._require_awaiting(context)
        return replace(
            context,
            approval_granted=True,
            user_approval_id=self.approval_id,
        )

    def deny(self, context: RuntimeContext) -> RuntimeContext:
        self._require_awaiting(context)
        # Denial and timeout are the sanctioned Agent-mode fallback to advisory output.
        return replace(
            context,
            state=AgentState.CHAT_ONLY,
            approval_granted=False,
            user_approval_id=self.approval_id,
        )

    def timeout_if_expired(self, context: RuntimeContext, *, now_ms: int) -> RuntimeContext:
        self._require_awaiting(context)
        if now_ms - self.requested_at_ms <= self.timeout_ms:
            return context
        # Timeout follows the same sanctioned fallback path as explicit denial.
        return replace(
            context,
            state=AgentState.CHAT_ONLY,
            approval_granted=False,
            user_approval_id=self.approval_id,
        )

    def _require_awaiting(self, context: RuntimeContext) -> None:
        if context.state is not AgentState.AWAITING_APPROVAL:
            raise MutationForbidden("approval record can be used only in AwaitingApproval state")


class TransitionValidator:
    """
    Facilitates and enforces state transitions within an agent's lifecycle.

    This class validates and ensures that state transitions adhere to logical
    rules and constraints defined for the agent's behavior and execution
    environment. Custom exceptions are raised to prevent invalid mutations.
    Modifications to the agent's context are performed as necessary.

    :ivar context: The runtime context of the agent, including current state
        and execution configuration.
    :type context: RuntimeContext
    :ivar transition: The state transition being applied, including target
        state information.
    :type transition: StateTransition
    """

    def transition(
        self,
        context: RuntimeContext,
        transition: StateTransition,
    ) -> RuntimeContext:
        source = context.state
        target = transition.target

        if target is AgentState.EXECUTING and source not in {
            AgentState.AWAITING_APPROVAL,
            AgentState.VALIDATING,
        }:
            if source is AgentState.PLAN_READY:
                raise MutationForbidden("PlanReady -> Executing rejected: must pass through AwaitingApproval")
            raise MutationForbidden("No path bypasses AwaitingApproval")

        if source is AgentState.IDLE and target is AgentState.PLANNING:
            return replace(context, state=target)
        if source is AgentState.PLANNING and target is AgentState.PLAN_READY:
            return replace(context, state=target)
        if source is AgentState.PLAN_READY and target is AgentState.CHAT_ONLY:
            if context.execution_mode is ExecutionMode.AGENT:
                raise MutationForbidden("Agent mode cannot fall through to ChatOnly without denial or timeout")
            return replace(context, state=target)
        if source is AgentState.PLAN_READY and target is AgentState.AWAITING_APPROVAL:
            if context.execution_mode is not ExecutionMode.AGENT:
                raise MutationForbidden("AwaitingApproval is valid only in Agent mode")
            return replace(context, state=target)
        if source is AgentState.AWAITING_APPROVAL and target is AgentState.EXECUTING:
            if not context.approval_granted:
                raise MutationForbidden("approval required before Executing")
            return replace(context, state=target)
        if source is AgentState.AWAITING_APPROVAL and target is AgentState.CHAT_ONLY:
            return replace(context, state=target, approval_granted=False)
        if source is AgentState.EXECUTING and target in {AgentState.TOOL_CALLING, AgentState.COMPLETED}:
            return replace(context, state=target)
        if source is AgentState.TOOL_CALLING and target is AgentState.VALIDATING:
            return replace(context, state=target)
        if source is AgentState.VALIDATING and target in {AgentState.EXECUTING, AgentState.FAILED}:
            if target is AgentState.EXECUTING and not context.approval_granted:
                raise MutationForbidden("approval required before Executing")
            return replace(context, state=target)
        if source is AgentState.FAILED and target is AgentState.PLANNING:
            if context.retry_count >= context.max_retries:
                raise MutationForbidden("retry budget exhausted")
            return replace(context, state=target, retry_count=context.retry_count + 1)
        if source is AgentState.FAILED and target is AgentState.TERMINATED:
            return replace(context, state=target, user_escalation=True)

        raise MutationForbidden(f"invalid transition: {source.value} -> {target.value}")
