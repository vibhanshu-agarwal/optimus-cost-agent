from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from optimus.runtime.modes import ExecutionMode

# #512: planning ended on the model's answer to a request for information; the run settles with no plan.
PLANNING_ANSWERED = "PLANNING_ANSWERED"
PLAN_STORE_UNAVAILABLE = "PLAN_STORE_UNAVAILABLE"
# Plan 12.18: the plan asks for a native dependency check that this machine or workspace cannot run; no plan is offered.
NATIVE_CHECK_UNAVAILABLE = "NATIVE_CHECK_UNAVAILABLE"


class AgentRunStatus(StrEnum):
    PLAN_READY = "plan_ready"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    TERMINATED = "terminated"
    FAILED = "failed"


class AgentApproval(BaseModel):
    model_config = ConfigDict(frozen=True)

    approved: bool = False
    approval_id: str | None = None
    plan_hash: str | None = None
    # Plan 12.17 Task 4: the binding the host held for the permission call: the stored record's era and, when dependency
    # evidence was bound, the receipt id. The client's response never chooses these.
    record_version: int | None = None
    dependency_receipt_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    destination_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")  # #906: held for permission, like the receipt id

    @model_validator(mode="after")
    def require_bound_approval(self) -> "AgentApproval":
        if self.approved and (not self.approval_id or not self.plan_hash):
            raise ValueError("approved requests require approval_id and plan_hash")
        return self


class AgentToolCall(BaseModel):
    model_config = ConfigDict(frozen=True)

    tool_name: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    cost_usd: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    authorization_outcome: str = "ALLOW"
    # The ACP card status it ends with; a closed set inside the schema's ToolCallStatus. Only a stopped TEST is failed (#707).
    status: Literal["completed", "failed"] = "completed"
    # Plan 12.16: a finished TEST's process exit, read by outcome credit; None for every other call and a TEST that did not
    # finish. In RAM only: excluded from every dump, so no record or card shape changes.
    exit_code: int | None = Field(default=None, exclude=True)
    # Plan 12.16 (Codex CP1 finding 3): which of the approved plan's TESTs this call ran; set by the runner, in RAM only.
    directive_ordinal: int | None = Field(default=None, exclude=True)
    # The branch the workspace was on before and after this TEST ran (equal samples), or "" when they differed; None outside Git.
    execution_branch: str | None = Field(default=None, exclude=True)
    # Plan 12.16 checked episodes: the repository-relative path a guarded WRITE or EDIT wrote; None for every other call.
    written_path: str | None = Field(default=None, exclude=True)


class AgentMcpToolOutput:
    """Bounded, safe, untrusted in-memory MCP observation for the next planning turn.

    Distinct from audit-only ``AgentToolCall``. Never a field on ``AgentRunRequest``,
    persisted plans, telemetry events, or ``AgentRunResult``.
    """

    __slots__ = ("server_name", "tool_name", "text", "untrusted")

    server_name: str
    tool_name: str
    text: str
    untrusted: bool

    def __init__(
        self,
        *,
        server_name: str,
        tool_name: str,
        text: str,
        untrusted: bool = True,
    ) -> None:
        object.__setattr__(self, "server_name", server_name)
        object.__setattr__(self, "tool_name", tool_name)
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "untrusted", bool(untrusted))

    def __setattr__(self, name: str, value: object) -> None:
        raise TypeError("AgentMcpToolOutput is immutable")

    def __delattr__(self, name: str) -> None:
        raise TypeError("AgentMcpToolOutput is immutable")

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, AgentMcpToolOutput):
            return NotImplemented
        return (
            self.server_name == other.server_name
            and self.tool_name == other.tool_name
            and self.text == other.text
            and self.untrusted == other.untrusted
        )

    def __repr__(self) -> str:
        return f"AgentMcpToolOutput(server_name={self.server_name!r}, tool_name={self.tool_name!r}, untrusted={self.untrusted})"


GOAL_LOOP_RETIRED = "completion_condition is not supported: goal loops were retired (Plan 12.3); send a one-shot request without it"


class WorkspaceSelection(BaseModel):
    model_config = ConfigDict(frozen=True)

    prompt: str = Field(min_length=1)
    text: str = Field(min_length=1)  # the prompt first, then the earlier turns' text


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str = Field(min_length=1)
    session_id: str | None = None
    task: str = Field(min_length=1)
    execution_mode: ExecutionMode
    workspace_root: Path
    approval: AgentApproval = Field(default_factory=AgentApproval)
    # Plan 12.2 Task 11 (ADR-005, ADR-015): no product request has a dollar stop. None, the default, is
    # the absence of any cap; ACP never sets one. A finite value is only an independently authorized
    # evaluation caller's own cap (golden, test or evaluation runs), never a product default or sentinel.
    max_cost_usd: Decimal | None = Field(default=None, ge=Decimal("0"))
    max_planning_turns: int = Field(default=3, ge=1)
    planning_wall_clock_minutes: int = Field(default=30, ge=1)
    skill_paths: tuple[Path, ...] = ()
    # Plan 12.1 / P11.25-FU-1: prior conversation for the Chat path, rendered
    # separately from ``task`` (which then holds only the current prompt).
    conversation_envelope: str = ""
    # Plan 12.2 Task 9: an attached Context Engine turn. ``task`` holds only the current prompt,
    # ``conversation_envelope`` the rendered view (model history, both modes), ``selection_text``
    # the exact text that selects workspace files and skills (current prompt, exact turns, protected
    # facts; never a summary), and ``context_digest`` the admitted context a stored plan is bound to.
    # None for every engine-absent and non-ACP caller, which keep their existing behavior.
    selection_text: str | None = Field(default=None, min_length=1)
    context_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Plan 12.11 Task 4: the project memory served this turn, rendered by the host (`memory_serving.render`) and already bound
    # into ``context_digest``. Empty for every turn without a memory store; the prompt is then byte-identical to before.
    memory_context: str = ""
    # #555, engine-absent ACP turns only: what selects workspace files, read by workspace assembly alone. The sanitized prompt and
    # the earlier turns decoded from the canonical records (the attached rule's fields), never the JSON envelope. None keeps today's
    # selection; `task`, the envelope, `selection_text` and skills never read it.
    workspace_selection: WorkspaceSelection | None = None

    @model_validator(mode="before")
    @classmethod
    def refuse_goal_loop_requests(cls, data: Any) -> Any:
        # Plan 12.3 (D3): never run a goal-loop request once, silently.
        if isinstance(data, dict) and "completion_condition" in data:
            raise ValueError(GOAL_LOOP_RETIRED)
        return data

    @field_validator("execution_mode", mode="before")
    @classmethod
    def normalize_execution_mode(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.upper()
        return value

    @field_validator("workspace_root")
    @classmethod
    def require_absolute_workspace(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("workspace_root must be absolute")
        return value.resolve()


# Plan 12.3, Design 8: an approved TEST that did not finish ends its plan with one of these stop reasons.
TEST_STOP_REASONS = {
    "timed_out": "TEST_TIMED_OUT",
    "containment_failed": "TEST_CONTAINMENT_FAILED",
    "stop_unconfirmed": "TEST_STOP_UNCONFIRMED",
    "not_started": "TEST_NOT_STARTED",  # #700: the launch failed (pytest missing): nothing ran
    "output_limit": "TEST_OUTPUT_LIMIT",
    "files_left": "TEST_FILES_LEFT",  # a native check finished, and its copy of the workspace could not be removed
}

# Fixed text for guard refusals before approval (#759) or during execution (#589), without the path or command (#583).
PLANNING_WRITE_GUARD_BLOCKED = "PLANNING_WRITE_GUARD_BLOCKED"
WRITE_GUARD_REFUSED = "WRITE_GUARD_REFUSED"
TEST_GUARD_REFUSED = "TEST_GUARD_REFUSED"
GUARD_REFUSAL_TEXTS = {
    PLANNING_WRITE_GUARD_BLOCKED: "Planning stopped because a safety check refused the proposed file change. No approval was requested.",
    WRITE_GUARD_REFUSED: "A safety check refused the file change in the approved plan. The file was not changed, and no tests "
    "from this plan ran.",
    TEST_GUARD_REFUSED: "A safety check refused a test command in the approved plan. It did not run, and no later tests from "
    "this plan ran. Any file change before it was kept.",
}


class AgentRunResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str = Field(min_length=1)
    session_id: str | None
    execution_mode: ExecutionMode
    status: AgentRunStatus
    final_state: str = Field(min_length=1)
    output_text: str = Field(min_length=1)
    tool_calls: tuple[AgentToolCall, ...] = ()
    total_cost_usd: Decimal = Field(default=Decimal("0"), ge=Decimal("0"))
    cost_complete: bool = True
    unknown_cost_attempt_count: int = Field(default=0, ge=0)
    mutation_count: int = Field(default=0, ge=0)
    provider_keys_resolvable: tuple[str, ...] = ()
    plan_hash: str | None = None
    # Plan 12.16 (Codex CP1): the approval an approved run applied; in RAM only, excluded from every dump.
    approval_id: str | None = Field(default=None, exclude=True)
    stop_reason: str | None = None
    plan_store_operation: str | None = Field(default=None, exclude=True)
    plan_store_error_type: str | None = Field(default=None, exclude=True)
    edit_failure_code: str | None = None  # the closed reason for a refused change, even if planning then ran out of turns
    candidate_plan_text: str | None = None
    # Plan 12.17 Task 4: the plan's final context digest, record era and receipt id, for the host's permission binding; RAM only
    context_digest: str | None = Field(default=None, exclude=True)
    record_version: int | None = Field(default=None, exclude=True)
    dependency_receipt_id: str | None = Field(default=None, exclude=True)
    destination_id: str | None = Field(default=None, exclude=True)
    history_dropped: int = 0  # #555: how many references only earlier messages made this turn left out (session/prompt's notice)


class ContextPacker(Protocol):
    """Fits one complete model request to its route's usable input (Plan 12.2 Task 9).

    ``build`` renders the complete request around a history envelope. The packer returns the text to
    send: with the admitted view when it fits, otherwise with a smaller view of the same captured
    history within a finite allowance; ``None`` when nothing fits, and then nothing is sent. With ``smaller_next`` the
    caller has a smaller pack to try after a ``None``, which the packer may prefer to a smaller history (Plan 12.22).

    A packer may also offer ``record_preparation(planning_round, *, fitted)``, which the planning loop calls after each fit, sent
    or not, for `/why` (Plan 12.13); packers without it (test doubles) are left alone."""

    def fit(self, build: Callable[[str], str], *, smaller_next: bool = False) -> str | None: ...

    def record_dispatch(self, text: str, *, planning_round: int | None = None, attempt: int | None = None) -> None:
        """Called as `text` is actually sent, once per attempt: the meter reads only real dispatches. The planning loop names the
        round and the attempt within it."""
        ...
