from __future__ import annotations

import asyncio
import bisect
import collections
import concurrent.futures
import contextlib
import inspect
import itertools
import logging
import re
import sys
import threading
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar, copy_context
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from time import monotonic, time_ns
from typing import TYPE_CHECKING, Any, Final, Literal, NotRequired, Protocol, TypedDict

from context_engine import SummaryCheckpoint
from optimus.acp import memory_commands, memory_notices
from optimus.acp.admission import AdmissionClass
from optimus.acp.conversation import (
    CONVERSATION_MAX_BYTES,
    AttachedConversationState,
    ConversationDisposition,
    ConversationOutcome,
    ConversationSanitizer,
    ConversationSanitizerInputs,
    ConversationState,
)
from optimus.acp.debug_trace import (
    PRE_RUN_REFUSAL_REASONS,
    PROMPT_REFUSAL_REASONS,
    DiagnosticLevel,
    acp_debug_log,
    debug_trace_enabled,
    log_auto_route,
    log_context_fault,
    log_late_worker_failure,
    log_memory_served,
    log_pre_run_refusal,
    log_prompt_refusal,
    observe_operation,
)
from optimus.acp.errors import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    MCP_REOPEN_REFUSED,
    METHOD_NOT_FOUND,
    REQUEST_CANCELLED,
    AcpErrorOutcome,
    AcpOutboundError,
    AcpPeerResponseError,
    JsonRpcError,
    client_mcp_definition_refusal,
    client_mcp_setup_refusal,
    error_response,
    outbound_error_response,
    select_acp_error,
    success_response,
)
from optimus.acp.lifecycle import (
    NonTurnResponseEnvelope,
    NoticeControl,
    ResponseEnvelope,
    ResponseOwnershipSlot,
    SendCompletion,
    SendKind,
    TurnControl,
    TurnResponseEnvelope,
    TurnSendKey,
)
from optimus.acp.local_infra import LocalInfrastructureError
from optimus.acp.memory_commands import DESCRIPTIONS as MEMORY_COMMAND_DESCRIPTIONS
from optimus.acp.memory_commands import PURGE_CANCEL, Confirmation, MemoryAnswer, MemoryCommand, MemoryCommands, PurgeRequest
from optimus.acp.memory_commands import READ_ONLY as MEMORY_READ_ONLY
from optimus.acp.memory_commands import parse_command as parse_memory_command
from optimus.acp.request_correlation import add_trusted_request_identity, detached_request_context
from optimus.acp.session_config import (
    SLIDING_ACTIVE_TEXT,
    STRATEGY_CONFIG_ID,
    STRATEGY_IDS,
    ConfigPublication,
    SessionConfigSnapshot,
    build_session_config_options,
)
from optimus.acp.session_retention import (
    DEFAULT_SESSION_RETENTION_POLICY,
    RetirementReason,
    SessionCapacityError,
    SessionCloseResult,
    SessionRetentionOwner,
    SessionRetentionPolicy,
    SessionUseLease,
)
from optimus.acp.settlement import (
    EffectState,
    RpcResponseDelivery,
    SendOutcome,
    SendState,
    Settlement,
    TurnSettlementSnapshot,
)
from optimus.acp.shapes import (
    AGENT_MODE_ID,
    CHAT_MODE_ID,
    LOOP_CONTINUE_OPTION_ID,
    LOOP_STOP_OPTION_ID,
    MODE_CONFIG_ID,
    build_agent_message_chunk_notification,
    build_config_option_update_notification,
    build_current_mode_update_notification,
    build_loop_checkin_params,
    build_plan_session_update,
    build_planning_progress_notification,
    build_request_permission_params,
    build_session_mode_state,
    build_tool_call_notification,
    build_tool_call_update_notification,
    build_usage_update,
    new_approval_id,
    new_tool_call_id,
    tool_kind_for_name,
)
from optimus.agent.edits import EDIT_FAILURE_HEAD, edit_failure_path
from optimus.agent.models import (
    GUARD_REFUSAL_TEXTS,
    NATIVE_CHECK_UNAVAILABLE,
    PLAN_STORE_UNAVAILABLE,
    PLANNING_ANSWERED,
    TEST_STOP_REASONS,
    AgentApproval,
    AgentRunRequest,
    AgentRunResult,
    AgentRunStatus,
    AgentToolCall,
    WorkspaceSelection,
)
from optimus.agent.planning_loop import (
    CHECKIN_ENDING_TEXTS,
    LAST_REPEATED_STEP,
    PLANNING_NEW_READ_MAX_BYTES,
    PLANNING_OBSERVATION_MAX_BYTES,
    RECOVERY_STOP_REASON_CODES,
    CheckInDecision,
    EscalationGrant,
    EscalationRefusal,
    PlanningCheckIn,
    PlanningCheckInCallback,
    PlanningEscalation,
    PlanningEscalationCallback,
    PlanningProgressEvent,
)
from optimus.agent.workspace_context import _spellings, _stands_alone, _unspellable, literal_search_skipped
from optimus.context import context_why, deps_command, memory_serving
from optimus.context.adapter import ApprovalFact, approval_fact_from_permission
from optimus.context.assembly import AttachedTurn, ContextAttachment, records_selection_text
from optimus.context.memory_backups import Scheduler as BackupScheduler
from optimus.context.memory_continuity import Continuity, Settled
from optimus.context.memory_extraction import CompletedWork, TurnInput, UserBlock, evidence_from
from optimus.context.memory_recovery import Scheduler as RecoveryScheduler
from optimus.gateway.attempts import ROUTE_STOPPED_NO_RETRY, AttemptIntegrityError
from optimus.gateway.errors import GatewayError, GatewayFailureFacts
from optimus.guardrails.file_policy import FilePolicy
from optimus.mcp.client_catalog import ClientMcpOneCallApproval
from optimus.mcp.client_config import ClientMcpConfigError
from optimus.mcp.client_disposition import (
    AcpMcpPermissionBroker,
    ClientMcpDisposition,
    ClientMcpRuntime,
    ClientMcpSessionState,
    run_close_hooks,
)
from optimus.runtime.modes import ExecutionMode
from optimus.tools.line_endings import WRITE_LINE_ENDINGS_MIXED, WRITE_LINE_ENDINGS_MIXED_LEAD
from optimus.usage.cost_alerts import AlertPolicy, AlertTracker, CostScopeSummary
from optimus.usage.savings_report import COMMAND as SAVINGS_COMMAND
from optimus.usage.savings_report import COMMAND_DESCRIPTION as SAVINGS_DESCRIPTION
from optimus.usage.savings_report import COMMAND_HINT as SAVINGS_HINT
from optimus.usage.savings_report import SavingsAnswer, SavingsCommand, SavingsReports
from optimus.usage.savings_report import parse_command as parse_savings_command
from optimus.usage.turn_settlement import TurnCostSummary, TurnSettlement, receipt_from_maintenance
from optimus_security.failure_facts import host_route_id, host_session_id

if TYPE_CHECKING:
    from optimus.acp.auto_composition import AutoDecision, AutoRouter
    from optimus.context.assembly import DispatchReading
    from optimus.gateway.route_binding import RequestReading, RoutePolicy, TurnRouteBinder
    from optimus.telemetry.jsonl import JsonlTelemetryWriter
    from optimus.usage.durable_capture import DurableCapture


def _operator_line(line: str) -> None:
    """One content-free operator line on stderr. A failed write never suppresses the trace or telemetry record
    beside it (correction plan v4, C7)."""
    with contextlib.suppress(Exception):
        print(line, file=sys.stderr)


class _PlanningRequestFields(TypedDict):
    run_id: str
    session_id: str
    task: str
    execution_mode: ExecutionMode
    workspace_root: Path
    conversation_envelope: str
    selection_text: NotRequired[str]
    context_digest: NotRequired[str]
    max_planning_turns: NotRequired[int]
    memory_context: NotRequired[str]
    workspace_selection: NotRequired[WorkspaceSelection]


ACP_PROTOCOL_VERSION = 1

# Plan 12.1: ACP mode IDs <-> the canonical per-session ExecutionMode. Internal
_LIVE_TOOL_NAMES = frozenset({"index_search", "index_outline", "index_symbols", "index_list"})
MEMORY_PREPARE_SECONDS: Final = 2.0  # agent-selected: how long a person's turn waits for the index before going on without it
INDEX_NOT_ANSWERING_NOTICE = "Context index: did not answer in time. This turn uses today's context."
INDEX_NOT_REGISTERED_NOTICE = "Context index: this workspace could not be registered. This session uses today's context."
BUFFER_READ_SECONDS = 2.0  # an editor answers from memory; a turn's context must not hang on one that does not
_BUFFER_POLL_SECONDS = 0.05
# ExecutionMode.PLAN is deliberately not selectable from ACP.
_MODE_BY_ID: dict[str, ExecutionMode] = {AGENT_MODE_ID: ExecutionMode.AGENT, CHAT_MODE_ID: ExecutionMode.CHAT}
_ID_BY_MODE: dict[ExecutionMode, str] = {mode: mode_id for mode_id, mode in _MODE_BY_ID.items()}
_CONFIG_SETTER_METHODS = frozenset({"session/set_mode", "session/set_config_option"})
_CHAT_CANCELLED_TEXT = "Chat answer cancelled before it was shown."
_CHAT_FAILURE_FALLBACK_TEXT = "Chat could not answer this prompt. Please try again."

CAPACITY_WARNING_TEXT = (
    "Heads-up: this conversation has used about 80% of its context budget. "
    "Please start a new thread soon; once it is full, new prompts in this thread will be refused."
)
"""Sent once, when an admitted prompt or a committed reply first projects the conversation
past 80% of `CONVERSATION_MAX_BYTES` (operator ruling 2026-08-20; Plan 12.2 Task 3)."""

CAPACITY_REFUSAL_TEXT = (
    "This conversation has reached its context limit, so this prompt was refused. Please start a new thread to continue."
)

CAPACITY_REACHED_TEXT = (
    "This conversation has now reached its context limit. "
    "Please start a new thread to continue; new prompts in this thread will be refused."
)
"""Sent when a committed reply itself fills the conversation, so the user learns of it
before their next prompt is refused."""

# Plan 12.2 Task 9: attached Context Engine notices. Each names its limiting condition and whether the
# thread can continue; none is a content-policy refusal (design spec 8.2, 10).
CONTEXT_FALLBACK_TEXT = (
    "The {strategy} context strategy is unavailable for this prompt. The full conversation history will be "
    "used if it fits the model's request limit."
)
# One fixed message per known engine reason, naming the limit and the recovery that can actually help;
# an unknown reason is never shown verbatim (Codex's final corrections C1, 2026-10-04). The common ending
# speaks only of answer/planning dispatch: summarization attempts may already have run and been charged.
CONTEXT_UNAVAILABLE_ENDING = "This thread stays open. No answer or plan was requested for this prompt."
CONTEXT_UNAVAILABLE_TEXTS: dict[str, str] = {
    "turn exceeds maintenance input": (
        "An earlier turn is too large for {strategy} to summarize with the current limits. Choose Sliding window "
        "to continue with less ordinary conversation history, or start a new thread. Sliding window may omit all "
        "ordinary history if even the newest turn does not fit."
    ),
    "exact authority exceeds history capacity": (
        "The recorded execution outcomes and approval facts exceed this thread's context allowance. Start a new "
        "thread; changing context strategy will not make those required facts smaller."
    ),
    "history capacity too small for a summary": (
        "The {strategy} summary and required history do not fit this thread's context allowance. Choose Sliding "
        "window to continue with less ordinary conversation history, or start a new thread."
    ),
    "maintenance input exceeded": (
        "The {strategy} strategy cannot summarize this history within its input or call limits. Choose Sliding "
        "window to continue with less ordinary conversation history, or start a new thread."
    ),
    "maintenance allowance exceeded": (
        "The {strategy} strategy cannot summarize this history within its input or call limits. Choose Sliding "
        "window to continue with less ordinary conversation history, or start a new thread."
    ),
    "maintenance failed": (
        "The {strategy} summary could not be completed or accepted. Retrying may help and may incur another "
        "summarization charge. You can also choose Sliding window to continue with less ordinary conversation "
        "history."
    ),
    "summary malformed": (
        "The {strategy} summary could not be completed or accepted. Retrying may help and may incur another "
        "summarization charge. You can also choose Sliding window to continue with less ordinary conversation "
        "history."
    ),
    "summary exceeds bound": (
        "The {strategy} summary could not be completed or accepted. Retrying may help and may incur another "
        "summarization charge. You can also choose Sliding window to continue with less ordinary conversation "
        "history."
    ),
    "maintenance unavailable": (
        "Summarization is unavailable with this thread's current model and settings. Choose Sliding window to "
        "continue with less ordinary conversation history, or retry after summarization becomes available."
    ),
    "source exceeds limit": "The stored conversation exceeds the context engine's source limit. Start a new thread.",
}
CONTEXT_UNAVAILABLE_UNKNOWN_TEXT = (
    "The {strategy} context strategy could not prepare this conversation. You can try Sliding window with less "
    "ordinary conversation history, or start a new thread."
)
CONTEXT_RESERVATION_TEXT = (
    "This prompt would not leave enough room in this conversation's storage for a reply, so nothing was "
    "sent to the model. This thread stays open: a shorter prompt may fit."
)
CONTEXT_PLAN_TOO_LARGE_TEXT = (
    "The plan is too large to keep in this conversation's history, so it was not offered for approval "
    "and nothing was changed. Ask for a smaller change."
)
_CONTEXT_CANCELLED_TEXT = "Cancelled before the model was asked."
# Plan 12.4 Task 4: an Auto turn refused before any answer call; the thread stays open.
SAVINGS_WAIT_SECONDS = 17.0  # Plan 12.9: a `/savings` report's wait; the host transport's own deadline is 15 s
SAVINGS_TIMEOUT_TEXT = "The usage report took too long and was stopped. Try again, or ask for one turn with `/savings turn <run-id>`."
MEMORY_COMMAND_WAIT_SECONDS = 30.0  # Plan 12.11: a memory command's wait; each store call has its own 5 s deadline
MEMORY_COMMAND_TIMEOUT_TEXT = (
    "The memory store took too long, so the wait was stopped. The change may still have been made: "
    "`/memory` shows what is stored. Running the same command again never makes a second change."
)
PURGE_CONFIRM_SECONDS = 120.0  # a purge question expires; a later answer deletes nothing
MEMORY_SERVE_SECONDS = 4.0  # a turn waits at most this long for its memory; then it is served none
MEMORY_RECOVERY_WAIT_SECONDS = 120.0  # an export or restore of a large project pages through the store
_LocalWait = Callable[[asyncio.Task[Any], float | None], Awaitable[bool]]
_LocalAnswer = tuple[list[dict[str, Any]], Callable[[], None]]


class _SavingsSendOwner:
    """The send owner (`outbound_writer.SendOwner`) of one `/savings` report's single chunk: queued until its write
    begins, suppressible until then, and it remembers whether the write began. The writer claims it immediately before
    the physical write; the claim asks ``wanted`` then, so a report whose request was cancelled, whose server is closing
    or whose session began retiring is never written, however long it waited in the queue."""

    def __init__(self, wanted: Callable[[], bool]) -> None:
        self.key = ("savings", uuid.uuid4().hex)
        self.started = False
        self._wanted = wanted
        self._state = SendState.QUEUED
        self._lock = threading.Lock()

    def suppress(self, send_key: Any) -> None:
        with self._lock:
            if self._state is SendState.QUEUED:
                self._state = SendState.SUPPRESSED

    def claim_write_started(self, send_key: Any) -> SendState:
        with self._lock:
            if self._state is SendState.QUEUED:
                if self._wanted():
                    self._state, self.started = SendState.WRITE_STARTED, True
                else:
                    self._state = SendState.SUPPRESSED
            return self._state

    def publish_authoritative(self, send_key: Any, outcome: Any) -> None:
        with self._lock:
            if self._state is SendState.WRITE_STARTED:
                self._state = SendState(outcome.value)

    def publish_diagnostic(self, send_key: Any, outcome: Any) -> None:
        return


_AUTO_REFUSAL_TEXT = {
    "BORROWED_GATEWAY_COST_UNKNOWN": (
        "Auto stopped after losing the connection to the shared local Gateway. The classification call's cost is unknown. "
        "Restore a compatible Gateway on the approved URL, then send a new prompt."
    ),
    "AUTO_NO_ROUTABLE_MODEL": (
        "Auto has no model left to route this turn to: every eligible model has stopped for this launch. Nothing was "
        "sent. Restart Optimus, or choose a model with OPTIMUS_AGENT_MODEL."
    ),
    "ACCOUNTING_INTEGRITY": "Auto could not account for this turn's classification cost, so no answer was requested.",
}
# An attached session's storage limit is not the model's context, so its notices name storage
# (design spec 8.4, 10). Engine-absent sessions keep the texts above.
ATTACHED_STORAGE_WARNING_TEXT = (
    "Heads-up: this conversation has used about 80% of its storage limit. "
    "Please start a new thread soon; once its storage is full, new prompts in this thread will be refused."
)
ATTACHED_STORAGE_REFUSAL_TEXT = "This conversation's storage is full, so this prompt was refused. Please start a new thread to continue."
ATTACHED_STORAGE_REACHED_TEXT = (
    "This conversation's storage is now full. Please start a new thread to continue; new prompts in this thread will be refused."
)
# Release supplement V1 (D7 request-capacity exception): with a trusted route policy and no engine, the
# 80% storage notice names storage and says a model request can be refused sooner; the request meter and
# its separate 80% warning read the complete request the Gateway's final guard admits. Neither promises a
# number of future turns. Without a route policy (today's inactive enforcement) the texts above are kept.
ABSENT_STORAGE_WARNING_TEXT = (
    "Heads-up: this conversation has used about 80% of its storage limit. Please start a new thread soon; "
    "once its storage is full, new prompts in this thread will be refused. A model request can be refused "
    "sooner, when it exceeds the model's input capacity."
)
REQUEST_CAPACITY_WARNING_TEXT = (
    "Heads-up: this prompt's model request used 80% or more of the model's input capacity. A later request "
    "that exceeds that capacity will be refused. A shorter prompt or a narrower request involving fewer "
    "workspace files may help; if earlier conversation history is the cause, start a new thread."
)
REQUEST_WARNING_FRACTION = 0.8
_NOTICE_FLUSH_TIMEOUT_SECONDS = 30.0
_STRATEGY_LABELS = {"compaction": "compaction", "hybrid": "hybrid", "sliding_window": "sliding window"}


# #400 (Codex round 40, finding 2): the summarizer shares the planner's experimental route, so after a summary
# failure that proved it stopped, neither a retry nor Sliding window can help; the engine reason is kept unshown.
CONTEXT_ROUTE_STOPPED_TEXT = (
    f"The {{strategy}} summary could not be completed, and the model gateway has stopped this experimental route. {ROUTE_STOPPED_NO_RETRY}"
)


def context_unavailable_text(reason: str | None, strategy: str, *, route_stopped: bool = False) -> str:
    """The refusal for an attached view that could not be built and a full history over the floor:
    the fixed message for a known engine reason, the generic one otherwise, then the common ending.
    `route_stopped`: a summary call's failure proved the shared experimental route stopped (#400)."""
    if route_stopped:
        return f"{CONTEXT_ROUTE_STOPPED_TEXT.format(strategy=strategy)} {CONTEXT_UNAVAILABLE_ENDING}"
    message = CONTEXT_UNAVAILABLE_TEXTS.get(reason or "", CONTEXT_UNAVAILABLE_UNKNOWN_TEXT)
    return f"{message.format(strategy=strategy)} {CONTEXT_UNAVAILABLE_ENDING}"


def resolve_max_planning_turns(environ: Mapping[str, str]) -> int | None:
    """Operator-only testing override for AgentRunRequest.max_planning_turns.

    Not part of the ACP wire contract: session/prompt has no client-facing field
    for this, so live evidence gathering (Plan 9.85 Task 8) sets this env var on
    the agent process itself to force turn-limit scenarios.

    Plan 9.96, Task 5 Step 2: takes an explicit ``environ`` mapping rather than
    reading ``os.environ`` implicitly. Callers resolve this exactly once
    (typically alongside launch authorization, before the ACP server starts
    serving requests) and thread the typed result through
    AcpDuplexAdapter/JsonRpcDispatcher/AcpStreamServer — no per-request or
    per-call-site ambient environment read.
    """
    raw = environ.get("OPTIMUS_MAX_PLANNING_TURNS")
    if raw is None or raw.strip() == "":
        return None
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("OPTIMUS_MAX_PLANNING_TURNS must be an integer >= 1") from exc
    if value < 1:
        raise ValueError("OPTIMUS_MAX_PLANNING_TURNS must be an integer >= 1")
    return value


def resolve_interactive_recovery(environ: Mapping[str, str], *, caller_default: bool) -> bool:
    """Plan 12.3, Design 6: `OPTIMUS_LOOP_RECOVERY` (`interactive` or `headless`), else the caller's default.
    An ACP prompt defaults to interactive; a test composition, like every non-ACP caller, to headless.
    A client that answers every permission request on its own (acpx `--approve-all`) sets headless.
    Resolved once, like resolve_max_planning_turns."""
    raw = environ.get("OPTIMUS_LOOP_RECOVERY")
    if raw is None or raw.strip() == "":
        return caller_default
    value = raw.strip().lower()
    if value not in {"interactive", "headless"}:
        raise ValueError("OPTIMUS_LOOP_RECOVERY must be interactive or headless")
    return value == "interactive"


class AcpOutboundChannel(Protocol):
    async def notify(self, method: str, params: dict[str, Any], *, require_flushed: bool = False) -> None:
        """Send a notification. With ``require_flushed``, anything short of a confirmed flush raises."""
        ...

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]: ...

    def cancel_request(self, request_id: str | int, result: dict[str, Any]) -> None: ...


@dataclass
class _IdleMcpState:
    phase: str = "ACTIVE"
    idle_epoch: int = 0
    deadline: float | None = None
    turn_seq: int | None = None
    turn_epoch: int = 0
    marker_seen: bool = False
    committed: bool | None = None


@dataclass
class AcpSpecSession:
    session_id: str
    cwd: Path
    execution_mode: ExecutionMode = ExecutionMode.AGENT
    client_mcp_state: ClientMcpSessionState | None = None
    conversation: ConversationState | None = None
    # Plan 12.1 / 12.2 Task 10: serializes every config setter for this session; prompts never take it.
    config_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    # The one publication state every setter shares: what is committed but not yet confirmed.
    config_publication: ConfigPublication = field(default_factory=ConfigPublication, repr=False, compare=False)
    # Plan 12.2 Task 10: set by a committed switch to sliding, cleared by its confirmed notice or a switch away.
    sliding_notice_pending: bool = False
    # Release supplement V1: set once the 80% request-capacity warning is confirmed delivered.
    request_warning_sent: bool = False
    # Plan 12.2 Task 9, attached sessions only: the strategy the next turn captures, the published
    # summary checkpoint and the host's exact approval facts per turn. None/empty when absent.
    context_strategy: str | None = None
    context_checkpoint: SummaryCheckpoint | None = None
    context_approvals: dict[int, tuple[ApprovalFact, ...]] = field(default_factory=dict, repr=False, compare=False)
    # Plan 12.2 Task 11: every model attempt of this session, settled exactly once, and the cost
    # alert crossings already reported.
    cost_settlement: TurnSettlement = field(default_factory=TurnSettlement, repr=False, compare=False)
    # ACP requires used/size; this RAM-only pair lets a terminal cost update reuse a truthful prior reading.
    last_usage_context: tuple[int, int] | None = None
    # Plan 12.10: this session's context index, when the launch has one, and the last state a person was told.
    memory: Any = field(default=None, repr=False, compare=False)
    # Plan 12.11 Task 3: the session's automatic memory extraction, after each answer, and its recent outcomes for notices.
    memory_extractor: Any = field(default=None, repr=False, compare=False)
    memory_outcomes: collections.deque[Any] = field(default_factory=lambda: collections.deque(maxlen=64), repr=False, compare=False)
    memory_commands: Any = field(default=None, repr=False, compare=False)  # Plan 12.11 Task 4: None leaves memory read-only
    continuity: Any = field(default=None, repr=False, compare=False)  # Plan 12.11 Task 4: checkpoints, predecessor and brief
    recovery_scheduler: Any = field(default=None, repr=False, compare=False)  # Plan 12.11 Task 4: the recovery copy's exports
    backup_scheduler: Any = field(default=None, repr=False, compare=False)  # Plan 12.12 Task 1: the configured backups
    # Plan 12.11 Task 4: extraction's changes not yet shown, as host cards at the next turn (never an off record's)
    memory_pending: collections.deque[Any] = field(default_factory=lambda: collections.deque(maxlen=64), repr=False, compare=False)
    memory_backlog: Any = field(default=None, repr=False, compare=False)  # the project's durable notice backlog (NoticeBacklog)
    memory_state_shown: dict[str, str] = field(default_factory=dict, repr=False, compare=False)  # "index" or "store" -> its last line
    memory_probe: asyncio.Future[Any] | None = field(default=None, repr=False, compare=False)
    alert_tracker: AlertTracker = field(default_factory=AlertTracker, repr=False, compare=False)
    # Plan 12.4 Task 4, Auto launches only: each committed turn's routing, keyed by its turn sequence and published only
    # when that turn commits as completed or rejected. Kept apart from the canonical five-field turn records.
    auto_routes: dict[int, AutoDecision] = field(default_factory=dict, repr=False, compare=False)
    # Plan 12.13: the last terminal turn's explanation for `/why`, and whether a prompt was refused before preparation since.
    why: context_why.Snapshot | None = field(default=None, repr=False, compare=False)
    why_refused_after: bool = False
    # #555: whether the person was told this session that earlier messages' files were left out. RAM only: a loaded session tells once more.
    history_told: bool = field(default=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        # The conversation's cost is one projection over this session's receipts, updated whenever a
        # receipt arrives - including after a turn's terminal finalization (Codex CP3 ruling R2).
        self.cost_settlement.subscribe(self._project_turn_cost)

    def _project_turn_cost(self, turn_id: str, summary: TurnCostSummary) -> None:
        if self.conversation is not None:
            self.conversation.project_turn_cost(turn_id, known_usd=summary.known_subtotal_usd, complete=summary.complete)


@dataclass
class AcpPromptTurn:
    session_id: str
    turn_seq: int
    turn_control: TurnControl
    # Captured at admission; the turn never re-reads the session's mode (Plan 12.1).
    execution_mode: ExecutionMode = ExecutionMode.AGENT
    pending_permission_request_id: str | int | None = None
    permission_tool_call_id: str | None = None
    permission_handle: Any | None = None
    # Plan 12.2: an attached turn's captured context, its packer and its dispatch readings.
    attached: AttachedTurn | None = None
    served_memory: Any = None  # Plan 12.11 Task 4: the memory this turn was served (`memory_serving.ServedSet`)
    brief: str | None = None  # the welcome-back brief this turn showed; its every planning and answer request carries it
    # Plan 12.17 Task 4: an indexed Chat or Agent turn's dependency evidence, and the binding the host holds for its permission call:
    # (final context digest, receipt id, plan hash, record version, run id, session id). The client's response never chooses it.
    dependencies: Any = None
    permission_binding: tuple[str | None, str | None, str | None, int | None, str, str | None, str | None] | None = None
    # Codex CP3 ruling R4: the turn's request binder for the trusted planning/answer route, captured
    # before any await. None while no route policy is configured (registry enforcement inactive).
    route_binder: TurnRouteBinder | None = None
    # Plan 12.4 Task 4: an Auto turn's routing, bound once after classification; its model is the turn's for every
    # call (planning, the approved application and the answer). None on every other launch.
    auto_decision: AutoDecision | None = None
    # Plan 12.4 Task 5: set once the turn's one routing record is written, so a later cancel cannot add a second.
    auto_recorded: bool = False
    # #397: the model a recovery escalation moved the turn to, once; `auto_decision` stays the classifier's routing.
    escalated_model: str | None = None
    # Plan 12.13 `/why`: how the memory read ended, the runs' stop reasons and the planning rounds and read sizes it reported.
    memory_read: str | None = None
    result_stop: str | None = None
    planning_rounds: int | None = None
    planning_reads: list[int] = field(default_factory=list)
    # Plan 12.16: the valid citations of the plan artifact that awaited approval, bound to its hash, and the accepted approval
    # (plan hash, approval ID). Outcome credit reads only these, never an intermediate reply or the completion copy.
    plan_citations: tuple[str, tuple[tuple[str, int], ...]] | None = None
    approved_plan: tuple[str, str] | None = None

    @property
    def run_id(self) -> str:
        return f"{self.session_id}:{self.turn_seq}"

    @property
    def turn_model(self) -> str | None:
        """The model the turn's calls send now: the escalation's once moved, else the routed one; None off Auto."""
        return self.escalated_model or (None if self.auto_decision is None else self.auto_decision.model_id)


class InMemoryAcpSpecSessionStore:
    def __init__(self, *, capture: DurableCapture | None = None) -> None:
        self._capture = capture  # Plan 12.8: shared by every session's settlement; None captures nothing
        self._sessions: dict[str, AcpSpecSession] = {}
        self._closed_state_ids: set[str] = set()
        self._retention: SessionRetentionOwner | None = None

    def bind_retention(self, owner: SessionRetentionOwner) -> None:
        if self._retention is not None:
            raise RuntimeError("session store already bound")
        owner.adopt(tuple(self._sessions.values()))
        self._retention = owner

    def create(self, *, cwd: Path, conversation: ConversationState | None = None, provisional: bool = False) -> AcpSpecSession:
        if self._retention is not None:
            return self._retention.create(lambda: self._create_unchecked(cwd=cwd, conversation=conversation), provisional=provisional)
        return self._create_unchecked(cwd=cwd, conversation=conversation)

    def _create_unchecked(self, *, cwd: Path, conversation: ConversationState | None = None) -> AcpSpecSession:
        session_id = f"session-{uuid.uuid4().hex}"
        session = AcpSpecSession(
            session_id=session_id,
            cwd=cwd.resolve(),
            conversation=conversation,
            cost_settlement=TurnSettlement(capture=self._capture, session_id=session_id),
        )
        self._sessions[session.session_id] = session
        return session

    def _detach_session(self, session: AcpSpecSession) -> bool:
        if self._sessions.get(session.session_id) is not session:
            return False
        del self._sessions[session.session_id]
        self._closed_state_ids.discard(session.session_id)
        if session.memory is not None:
            session.memory.stop()  # closing the session pauses its indexing
        if session.memory_extractor is not None:
            # Off the event loop: queued jobs release their turns at once; a running one finishes on its own.
            threading.Thread(
                target=session.memory_extractor.close, kwargs={"timeout": 5.0}, name="memory-extract-close", daemon=True
            ).start()
        if session.backup_scheduler is not None:
            session.backup_scheduler.close()  # stops the checks; a backup already running finishes on its own thread
        if session.recovery_scheduler is not None:  # a last export at clean shutdown, best effort, off the loop
            threading.Thread(target=session.recovery_scheduler.close, name="memory-recovery-close", daemon=True).start()
        return True

    def get(self, session_id: str) -> AcpSpecSession | None:
        return self._sessions.get(session_id)

    def remove(self, session_id: str) -> None:
        if self._retention is not None:
            self._retention.remove_sync(session_id)
            return
        session = self._sessions.get(session_id)
        already_closed = session_id in self._closed_state_ids
        if session is not None:
            self._detach_session(session)
        try:
            if session is not None and session.client_mcp_state is not None and not already_closed:
                self._close_state_once(session)
        finally:
            self._closed_state_ids.discard(session_id)

    def close_all(self) -> None:
        if self._retention is not None:
            self._retention.close_all_sync()
            return
        for session in list(self._sessions.values()):
            self._close_state_once(session)

    def _close_state_once(self, session: AcpSpecSession) -> None:
        state = session.client_mcp_state
        if state is None:
            return
        if session.session_id in self._closed_state_ids:
            return
        self._closed_state_ids.add(session.session_id)
        state.close()


class ProgressAdmission(asyncio.Event):
    """FIFO admission and physical completion are independent ownership facts."""

    def __init__(self) -> None:
        super().__init__()
        self.physical_future: concurrent.futures.Future[SendCompletion] | None = None


@dataclass(frozen=True)
class ProgressSubmission:
    control: TurnControl
    send_key: TurnSendKey
    admission: ProgressAdmission
    admission_class: AdmissionClass = AdmissionClass.ORDINARY


progress_submission: ContextVar[ProgressSubmission | None] = ContextVar("progress_submission", default=None)
request_worker_custody: ContextVar[set[asyncio.Task[Any]] | None] = ContextVar("request_worker_custody", default=None)
request_session_custody: ContextVar[list[SessionUseLease] | None] = ContextVar("request_session_custody", default=None)


def fork_request_session_use(session_id: str | None = None) -> SessionUseLease | None:
    for use in reversed(request_session_custody.get() or ()):
        if use.session_id is not None and (session_id is None or use.session_id == session_id):
            return use.fork()
    return None


class ProgressLane:
    """One active send and one replaceable event, with a final FIFO admission barrier."""

    def __init__(self, send: Callable[[Any, ProgressAdmission], Awaitable[None]]) -> None:
        self._send = send
        self._loop = asyncio.get_running_loop()
        self._lock = threading.Lock()
        self._pending: tuple[Any] | None = None
        self._wakeup = False
        self._closed = False
        self._cancelled = False
        self._active: asyncio.Task[None] | None = None
        self._sends: dict[asyncio.Task[None], ProgressAdmission] = {}
        self.late_offers = 0

    def offer(self, event: Any) -> None:
        with self._lock:
            if self._closed:
                self.late_offers = min(self.late_offers + 1, 2**31 - 1)
                return
            self._pending = (event,)
            if self._wakeup:
                return
            self._wakeup = True
            try:
                self._loop.call_soon_threadsafe(self._wake)
            except RuntimeError:
                self._wakeup = False
                self._pending = None
                self._closed = True
                self.late_offers = min(self.late_offers + 1, 2**31 - 1)

    def _wake(self) -> None:
        with self._lock:
            self._wakeup = False
            if self._closed or (self._active is not None and not self._active.done()):
                return
            pending, self._pending = self._pending, None
        if pending is not None:
            self._start(pending[0])

    def _start(self, event: Any) -> None:
        admission = ProgressAdmission()

        async def send() -> None:
            try:
                await self._send(event, admission)
            finally:
                admission.set()  # failure/suppression also ends admission observation

        task = asyncio.create_task(send(), name="optimus-planning-progress")
        self._sends[task] = admission
        self._active = task
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()  # best-effort progress failures never escape a callback
        admission = self._sends.get(task)
        if admission is not None:
            admission.set()
        if admission is not None and (admission.physical_future is None or admission.physical_future.done()):
            self._sends.pop(task, None)
        if self._active is task:
            self._active = None
            self._wake()

    async def settle(self) -> None:
        with self._lock:
            self._closed = True
            pending, self._pending = self._pending, None
        if pending is not None:
            admission = self._sends.get(self._active) if self._active is not None else None
            if admission is not None:
                await admission.wait()
            self._start(pending[0])
        for admission in tuple(self._sends.values()):
            await admission.wait()

    def cancel(self) -> None:
        with self._lock:
            self._closed = True
            self._pending = None
        if self._cancelled:
            return
        self._cancelled = True
        for task, admission in tuple(self._sends.items()):
            if not admission.is_set() or admission.physical_future is not None:
                task.cancel()

    async def drain(self) -> None:
        cancelled = False
        for task, admission in tuple(self._sends.items()):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    if not task.done():
                        cancelled = True
                except Exception:
                    break
            future = admission.physical_future
            if future is not None:
                completion = asyncio.wrap_future(future)
                while not completion.done():
                    try:
                        await asyncio.shield(completion)
                    except asyncio.CancelledError:
                        cancelled = True
                    except Exception:
                        break
                if not completion.cancelled():
                    completion.exception()
            self._sends.pop(task, None)
        if cancelled:
            raise asyncio.CancelledError


class RecordingOutboundChannel:
    """
    Represents an outbound channel used for recording JSON-RPC notifications and
    requests, as well as handling responses and cancellations.

    This class facilitates the sending and recording of JSON-RPC notifications and
    requests, the retrieval of specific requests based on their method, and the
    management of responses and cancellations for active requests. Its purpose is
    to provide a structured mechanism to log, retrieve, and handle JSON-RPC
    communications in an asynchronous context.

    :ivar notifications: List of recorded JSON-RPC notification messages.
    :type notifications: list[dict[str, Any]]
    :ivar requests: List of recorded JSON-RPC request messages.
    :type requests: list[dict[str, Any]]
    """

    def __init__(self) -> None:
        self.notifications: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self._request_ids = itertools.count(1)
        self._request_event = asyncio.Event()
        self._futures: dict[str | int, asyncio.Future[dict[str, Any]]] = {}

    async def notify(self, method: str, params: dict[str, Any], *, require_flushed: bool = False) -> None:
        del require_flushed  # Recording is this channel's explicit simulated delivery boundary.
        submission = progress_submission.get()
        if submission is not None and submission.control.claim_write_started(submission.send_key) is SendState.SUPPRESSED:
            submission.admission.set()
            return
        self.notifications.append({"jsonrpc": "2.0", "method": method, "params": params})
        if submission is not None:
            submission.control.publish_authoritative(submission.send_key, SendOutcome.FLUSHED)
            submission.admission.set()

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = f"agent-{next(self._request_ids)}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._futures[request_id] = future
        self.requests.append({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        self._request_event.set()
        return await future

    async def wait_for_request(self, method: str) -> dict[str, Any]:
        while True:
            for request in self.requests:
                if request["method"] == method:
                    return request
            self._request_event.clear()
            await self._request_event.wait()

    def respond(self, request_id: str | int, result: dict[str, Any]) -> None:
        future = self._futures.get(request_id)
        if future is not None and not future.done():
            future.set_result(result)

    def cancel_request(self, request_id: str | int, result: dict[str, Any]) -> None:
        self.respond(request_id, result)


_LOG = logging.getLogger(__name__)


def _in_own_thread(call: Callable[[], Any]) -> asyncio.Future[Any]:
    """A daemon thread, so a call that never returns holds neither the shared executor nor the process's exit."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()
    future.add_done_callback(lambda done: done.cancelled() or done.exception())  # a late failure is expected and already reported

    def deliver(result: Any, error: BaseException | None) -> None:
        if not future.done():
            future.set_result(result) if error is None else future.set_exception(error)

    def run() -> None:
        result, error = None, None
        try:
            result = call()
        except Exception as exc:  # noqa: BLE001 - delivered to the waiter
            error = exc
        with contextlib.suppress(RuntimeError):  # the loop has closed, so nobody is waiting
            loop.call_soon_threadsafe(deliver, result, error)

    threading.Thread(target=detached_request_context().run, args=(run,), name="context-index-prepare", daemon=True).start()
    return future


class AcpDuplexAdapter:
    """
    Handles duplex communication and request-response mechanism for the ACP framework.

    The AcpDuplexAdapter class is responsible for managing requests and notifications
    from clients and coordinating sessions within the ACP framework. It provides
    mechanisms for handling various JSON-RPC 2.0 methods such as initializing the
    agent, creating new sessions, and managing session prompts. Additionally, it
    supports asynchronous processing and error handling for robust communication.

    :ivar runner: Executes tasks and runs planning processes.
    :type runner: Any
    :ivar workspace_root: Path to the root directory for workspace-related operations.
    :type workspace_root: str or Path
    :ivar sessions: In-memory storage for session specifications.
    :type sessions: InMemoryAcpSpecSessionStore
    :ivar outbound: Channel for managing outbound requests and notifications.
    :type outbound: AcpOutboundChannel
    """

    def __init__(
        self,
        *,
        runner: Any,
        workspace_root: str | Path,
        sessions: InMemoryAcpSpecSessionStore,
        outbound: AcpOutboundChannel,
        max_planning_turns: int | None = None,
        client_mcp_runtime: ClientMcpRuntime | None = None,
        sanitizer_inputs: ConversationSanitizerInputs | None = None,
        notice_control: NoticeControl | None = None,
        settlement_sink: Any | None = None,
        context_attachment: ContextAttachment | None = None,
        alert_policies: tuple[AlertPolicy, ...] = (),
        route_policy: RoutePolicy | None = None,
        session_seeder: Callable[[Any], str | None] | None = None,
        memory_factory: Callable[[Path], Any] | None = None,
        memory_extractor_factory: Callable[..., Any] | None = None,
        memory_notice: str | None = None,
        memory_store_notice: str | None = None,
        failure_telemetry: JsonlTelemetryWriter | None = None,
        interactive_recovery: bool = True,
        auto_router: AutoRouter | None = None,
        mcp_idle_seconds: int | None = None,
        monotonic_clock: Callable[[], float] = monotonic,
        session_retention_policy: SessionRetentionPolicy = DEFAULT_SESSION_RETENTION_POLICY,
        usage_reports: SavingsReports | None = None,
        borrowed_gateway_check: Callable[[], bool] | None = None,
        dependency_service: Any | None = None,
        dependency_off_reason: str | None = None,
    ) -> None:
        self._borrowed_gateway_check = borrowed_gateway_check
        # Plan 12.17 Task 4: the launch's DependencyService; None (surface off) gives no dependency section, DEPS: grammar or receipt
        self._dependency_service = dependency_service
        # Plan 12.17 Task 5: why the launch left it off (`/deps` answers with it); None when bound or never configured
        self._dependency_off_reason = dependency_off_reason
        # Plan 12.9 (ADR-034, D1): the `/savings` source; None leaves the command unadvertised and `/savings` an ordinary prompt.
        self._usage_reports = usage_reports
        self._report_cancels: dict[str, asyncio.Event] = {}  # a report in progress, by session: it holds the prompt slot
        self._report_sends: set[asyncio.Task[Any]] = set()  # torn-down reports' sends, held until they complete
        # #530: prompts still finding their workspace file names, by session; a cancel meanwhile is kept for each (Codex 116).
        self._finding_names: dict[str, set[asyncio.Event]] = {}
        if mcp_idle_seconds is not None and (type(mcp_idle_seconds) is not int or not 1 <= mcp_idle_seconds <= 2592000):
            raise ValueError("invalid MCP idle seconds")
        self._mcp_idle_seconds = mcp_idle_seconds
        self._monotonic_clock = monotonic_clock
        self._idle_mcp: dict[str, _IdleMcpState] = {}
        self._idle_sweeper: asyncio.Task[None] | None = None
        self._idle_sweep_lock = asyncio.Lock()
        self._mcp_close_tasks: set[asyncio.Task[Any]] = set()
        self._worker_tasks: set[asyncio.Task[Any]] = set()
        self._progress_lanes: set[ProgressLane] = set()
        self._reopen_reservations: dict[str, asyncio.Task[Any]] = {}
        self._reopen_cancelled: set[str] = set()
        # Plan 12.4 Task 4: an Auto launch binds each turn's route and attachment from its router; new sessions take the
        # router's base attachment (the default planner's) for their storage class and initial strategy.
        if auto_router is not None:
            if route_policy is not None or context_attachment is not None:
                raise ValueError("an Auto launch binds each turn's route and attachment itself")
            context_attachment = auto_router.base_attachment
        self._auto_router = auto_router
        # The launch's stop set, told of each model a planning or answer call proves stopped (Plan 12.4 Task 4).
        self._model_stops = None if auto_router is None else auto_router.stops.add
        self._runner = runner
        # Plan 12.3: resolved once by the caller (resolve_interactive_recovery); headless passes no check-in.
        self._interactive_recovery = interactive_recovery
        # Correction plan v4, C4: this harness's workspace writer for the always-on refusal and fault records. Bound
        # here, never configured globally, so a later composition can neither redirect nor clear it.
        self._failure_telemetry = failure_telemetry
        self._workspace_root = Path(workspace_root).resolve()
        self._sessions = sessions
        self._outbound = outbound
        self._active_turns: dict[str, AcpPromptTurn] = {}
        # Plan 9.96, Task 5 Step 2: resolved once by the caller (typically via
        # resolve_max_planning_turns(authorized_launch.candidate.agent_environ))
        # and threaded in here, rather than read from os.environ per prompt.
        self._max_planning_turns = max_planning_turns
        self._client_mcp_runtime = client_mcp_runtime
        self._sanitizer_inputs = sanitizer_inputs or ConversationSanitizerInputs(
            known_secrets=(),
            path_aliases=(),
            known_pii=(),
        )
        self._notice_control = notice_control
        self._settlement_sink = settlement_sink
        # Plan 12.2 Task 9: fixes every new session's storage class. None keeps the engine-absent floor.
        self._context_attachment = context_attachment
        # Plan 12.2 Task 11: operator-configured cost alerts (turn and session scopes); none by default,
        # and no amount is invented. A daily scope needs a reconciled durable ledger, which this host
        # does not have: such a policy is refused here, never counted per process or silently dropped.
        if any(policy.scope == "day" for policy in alert_policies):
            raise ValueError("daily cost alerts need a reconciled durable ledger (P9.85-FU-3); this host has none")
        self._alert_policies = tuple(alert_policies)
        # Codex CP3 ruling R4: the injected trusted planning/answer route policy (an ordinary launch's from the
        # shipped registry, Plan 12.2 closure). None sends unbound requests (registry enforcement inactive).
        self._route_policy = route_policy
        # Plan 12.2 Task 13 (Stage C): the approved scenario's one-time seeding of the launch's first new
        # attached session; a returned reason refuses the session instead. None (every other composition)
        # seeds nothing.
        self._session_seeder = session_seeder if context_attachment is not None else None
        # Plan 12.10: only an attached launch can use it, because the pack is sized by the attachment's route.
        self._memory_factory = memory_factory if context_attachment is not None else None
        self._memory_store_configured = memory_extractor_factory is not None
        self._memory_extractor_factory = memory_extractor_factory if context_attachment is not None else None
        self._memory_notice = memory_notice
        self._memory_store_notice = memory_store_notice
        self._client_reads_files = False
        self._closed = False
        self._session_retention_policy = session_retention_policy
        self._retention: SessionRetentionOwner | None = None
        self._shutdown_task: asyncio.Task[None] | None = None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # Standalone synchronous construction binds on its first serving-loop use.
        else:
            self._ensure_retention()

    def _ensure_retention(self) -> SessionRetentionOwner:
        if self._retention is None:
            owner = SessionRetentionOwner(
                policy=self._session_retention_policy,
                clock=self._monotonic_clock,
                close_session=self._close_retained_session,
                detach_session=self._detach_retained_session,
            )
            self._sessions.bind_retention(owner)
            self._retention = owner
        return self._retention

    @property
    def retention(self) -> SessionRetentionOwner:
        return self._ensure_retention()

    def _detach_retained_session(self, session: AcpSpecSession) -> bool:
        if not self._sessions._detach_session(session):
            return False
        self._idle_mcp.pop(session.session_id, None)
        self._reopen_reservations.pop(session.session_id, None)
        self._reopen_cancelled.discard(session.session_id)
        self._active_turns.pop(session.session_id, None)
        return True

    async def _close_retained_session(self, session: AcpSpecSession, states: tuple[ClientMcpSessionState, ...]) -> SessionCloseResult:
        runtime = self._client_mcp_runtime
        disposition = runtime.disposition if isinstance(runtime, ClientMcpRuntime) else None
        lane = disposition if isinstance(disposition, ClientMcpDisposition) else None
        primary: BaseException | None = None
        failures: list[str] = []
        pending = False
        idle = self._idle_mcp.get(session.session_id)
        if idle is not None and idle.phase == "QUARANTINED":
            failures.append("CLEANUP_UNCERTAIN")
        for state in reversed(states):
            operation = state.prepare_owned_close()
            try:
                if not operation.result.done():
                    if lane is not None:
                        await lane.run_blocking(state.close)
                    else:
                        await asyncio.to_thread(state.close)
                state_failures = await asyncio.shield(asyncio.wrap_future(operation.result))
                failures.extend(state_failures)
            except BaseException as exc:
                if primary is None:
                    primary = exc
                if operation.result.done():
                    failures.extend(operation.result.result())
                else:
                    failures.append("SESSION_CLOSE_UNKNOWN")
            pending = pending or operation.pending
        if primary is not None:
            self.retention.retain_close_result(session, SessionCloseResult(tuple(failures), pending))
            raise primary
        return SessionCloseResult(tuple(failures), pending)

    def record_turn_commit(self, session_id: str, turn_seq: int, *, committed: bool | None) -> None:
        idle = self._idle_mcp.get(session_id)
        if idle is not None and idle.turn_seq == turn_seq:
            idle.marker_seen = True
            idle.committed = committed

    def note_turn_delivered(self, control: TurnControl, *, cancelled: bool = False) -> None:
        idle = self._idle_mcp.get(control.session_id)
        session = self._sessions.get(control.session_id)
        if idle is None or idle.turn_seq != control.turn_seq:
            return
        known = idle.marker_seen and idle.committed is not None
        idle.marker_seen = False
        state = session.client_mcp_state if session is not None else None
        if (
            self._closed
            or cancelled
            or control.halt_requested()
            or not known
            or idle.turn_epoch != idle.idle_epoch
            or control.rpc_response_delivery is not RpcResponseDelivery.FLUSHED
            or state is None
            or state._closed
            or state.suspended
            or not state.has_open_peer()
            or idle.phase not in {"ACTIVE", "IDLE_CANDIDATE"}
        ):
            return
        assert self._mcp_idle_seconds is not None
        idle.phase = "IDLE_CANDIDATE"
        idle.deadline = self._monotonic_clock() + self._mcp_idle_seconds

    @observe_operation
    def start_idle_mcp_sweeper(self) -> None:
        if self._mcp_idle_seconds is None or self._closed or self._idle_sweeper is not None:
            return

        async def sweep() -> None:
            assert self._mcp_idle_seconds is not None
            while True:
                await asyncio.sleep(min(60, self._mcp_idle_seconds))
                await self.sweep_idle_mcp_once()

        self._idle_sweeper = asyncio.create_task(sweep(), name="optimus-idle-mcp-sweeper", context=detached_request_context())

    @observe_operation
    async def stop_idle_mcp_sweeper(self) -> None:
        task = self._idle_sweeper
        if task is not None:
            task.cancel()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
            with contextlib.suppress(asyncio.CancelledError):
                task.result()
            self._idle_sweeper = None

    def _quarantine_idle_mcp(self, session_id: str, idle: _IdleMcpState, failures: tuple[str, ...] = ("CLEANUP_UNCERTAIN",)) -> None:
        if idle.phase != "QUARANTINED":
            session = self._sessions.get(session_id)
            if session is not None:
                self.retention.retain_close_result(session, SessionCloseResult(failures, False))
        idle.phase = "QUARANTINED"

    async def sweep_idle_mcp_once(self) -> None:
        runtime = self._client_mcp_runtime
        if self._mcp_idle_seconds is None or runtime is None or self._closed:
            return
        async with self._idle_sweep_lock:
            for session_id, idle in tuple(self._idle_mcp.items()):
                session = self._sessions.get(session_id)
                if session is None:
                    self._idle_mcp.pop(session_id, None)
                    continue
                if (
                    idle.phase != "IDLE_CANDIDATE"
                    or idle.deadline is None
                    or self._monotonic_clock() < idle.deadline
                    or session_id in self._active_turns
                    or session_id in self._reopen_reservations
                ):
                    continue
                state = session.client_mcp_state
                if state is None:
                    continue
                idle.deadline = None
                if state.has_leased_stdio_server() and not runtime.sdk_adapter.stdio_warning_channel_observable():
                    runtime.sdk_adapter.record_diagnostic("WARNING_UNOBSERVABLE")
                    idle.phase = "ACTIVE"
                    continue
                use = self.retention.acquire(session_id)
                if use is None:
                    continue
                hooks = state.prepare_suspend()
                if hooks is None:
                    use.release()
                    idle.phase = "ACTIVE"
                    continue
                idle.phase = "MCP_CLOSING"

                async def close_peer(
                    state: ClientMcpSessionState = state,
                    hooks: tuple[Callable[[], None], ...] = hooks,
                    idle: _IdleMcpState = idle,
                    session_id: str = session_id,
                    use: SessionUseLease = use,
                ) -> None:
                    try:

                        def work() -> tuple[str, ...]:
                            failures = run_close_hooks(hooks)
                            if runtime.sdk_adapter.has_pending_connections_for_session(session_id):
                                failures += ("CLEANUP_UNCERTAIN",)
                            return failures

                        failures = await runtime.disposition.run_blocking(work)
                    except BaseException:
                        state.complete_suspend(("CLEANUP_UNCERTAIN",))
                        self._quarantine_idle_mcp(session_id, idle)
                        raise
                    finally:
                        use.release()
                    if idle.phase == "QUARANTINED":
                        failures += ("CLEANUP_UNCERTAIN",)
                    clean = state.complete_suspend(failures)
                    if clean:
                        idle.phase = "MCP_SUSPENDED"
                    else:
                        self._quarantine_idle_mcp(session_id, idle, failures)

                job = asyncio.create_task(close_peer(), name="optimus-idle-mcp-close", context=detached_request_context())
                self._mcp_close_tasks.add(job)
                budget = max(1, len(state.server_names())) * runtime.sdk_adapter._operation_timeout_seconds
                try:
                    await asyncio.wait_for(asyncio.shield(job), timeout=budget)
                except TimeoutError:
                    self._quarantine_idle_mcp(session_id, idle)
                    runtime.disposition.record_session_close_failure()
                except Exception:
                    self._quarantine_idle_mcp(session_id, idle)
                finally:
                    if job.done():
                        self._mcp_close_tasks.discard(job)

    def _cancel_loop_work(self) -> None:
        self._closed = True
        for lane in tuple(self._progress_lanes):
            lane.cancel()
        for reservation in self._reopen_reservations.values():
            reservation.cancel()
        for turn in list(self._active_turns.values()):
            turn.turn_control.request_session_cancel()
            if turn.dependencies is not None:
                turn.dependencies.cancel()
            if turn.permission_handle is not None:
                turn.permission_handle.cancel()
            elif turn.pending_permission_request_id is not None:
                self._outbound.cancel_request(turn.pending_permission_request_id, {"outcome": {"outcome": "cancelled"}})
                turn.pending_permission_request_id = None

    @observe_operation
    async def aclose(self) -> None:
        if self._shutdown_task is None:
            self._shutdown_task = asyncio.create_task(
                self._shutdown_retained_sessions(),
                name="optimus-session-shutdown",
                context=detached_request_context(),
            )
            self._mcp_close_tasks.add(self._shutdown_task)
        job = self._shutdown_task
        cancelled = False
        try:
            while not job.done():
                try:
                    await asyncio.shield(job)
                except asyncio.CancelledError:
                    cancelled = True
                except BaseException:
                    break
            job.result()
        finally:
            if job.done():
                self._mcp_close_tasks.discard(job)
        if cancelled:
            raise asyncio.CancelledError

    async def _shutdown_retained_sessions(self) -> None:
        owner = self.retention
        owner.close_admission()
        barriers = []
        for session_id in owner.session_ids:
            use = owner.acquire(session_id)
            if use is not None:
                barriers.append(use)
            owner.request_retire(session_id, reason=RetirementReason.SHUTDOWN)
        self._cancel_loop_work()
        prior_failure: BaseException | None = None
        try:
            await self.stop_idle_mcp_sweeper()
        except BaseException as exc:
            prior_failure = exc
        for task in tuple(self._worker_tasks):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
        for lane in tuple(self._progress_lanes):
            try:
                await lane.drain()
            except BaseException as exc:
                if prior_failure is None:
                    prior_failure = exc
            self._progress_lanes.discard(lane)
        current = asyncio.current_task()
        cancelled = current is not None and current.cancelling() > 0
        reservations = tuple(self._reopen_reservations.values())
        for task in reservations + tuple(task for task in self._mcp_close_tasks if task is not asyncio.current_task()):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        cancelled = True
                except BaseException:
                    break
            try:
                task.result()
            except BaseException as exc:
                expected_cancel = task in reservations and isinstance(exc, asyncio.CancelledError)
                if not expected_cancel and prior_failure is None:
                    prior_failure = exc
        self._mcp_close_tasks.intersection_update({asyncio.current_task()})
        runtime = self._client_mcp_runtime
        disposition = runtime.disposition if isinstance(runtime, ClientMcpRuntime) else None
        cleanup_lane = disposition if isinstance(disposition, ClientMcpDisposition) else None
        if prior_failure is not None and cleanup_lane is not None:
            cleanup_lane.record_session_close_failure()
        for use in barriers:
            use.release()
        barriers.clear()
        try:
            results = await owner.drain()
            if any(result.close.failures or result.close.pending for result in results):
                raise RuntimeError("session cleanup incomplete")
        except BaseException as exc:
            if prior_failure is None:
                prior_failure = exc
        if cleanup_lane is not None:
            await cleanup_lane.drain()
        if prior_failure is not None:
            raise prior_failure
        if cancelled:
            raise asyncio.CancelledError

    def _remove_active_turn(self, session_id: str, turn_seq: int, control: TurnControl) -> bool:
        current = self._active_turns.get(session_id)
        if current is None:
            return False
        if current.turn_seq != turn_seq or current.turn_control is not control:
            return False
        del self._active_turns[session_id]
        return True

    def _non_turn(
        self,
        response: dict[str, Any],
        ownership_slot: ResponseOwnershipSlot | None = None,
    ) -> NonTurnResponseEnvelope:
        return NonTurnResponseEnvelope(response=response, ownership_slot=ownership_slot)

    def _turn(
        self,
        response: dict[str, Any],
        turn_control: TurnControl,
        ownership_slot: ResponseOwnershipSlot | None = None,
    ) -> TurnResponseEnvelope:
        return TurnResponseEnvelope(
            response=response,
            turn_control=turn_control,
            ownership_slot=ownership_slot,
        )

    def _new_conversation(self, workspace: Path | None = None) -> ConversationState:
        sanitizer = ConversationSanitizer(self._sanitizer_inputs, workspace=workspace)  # keeps the workspace's file names (#530)
        attachment = self._context_attachment
        if attachment is None:
            return ConversationState(sanitizer)
        return AttachedConversationState(
            sanitizer,
            source_max_bytes=attachment.source_max_bytes,
            record_reservation_bytes=attachment.record_reservation_bytes,
        )

    def _planner_inputs(
        self,
        conversation: ConversationState,
        sanitized_prompt: str,
        mode: ExecutionMode,
    ) -> tuple[str, str]:
        """The single history source for both ACP modes: returns ``(task, conversation_envelope)``.

        Agent keeps receiving the envelope inside ``task``. Chat (Plan 12.1 /
        P11.25-FU-1) receives the same envelope separately, with ``task`` holding
        only the current prompt.
        """
        envelope = conversation.planner_envelope() if conversation.records else ""
        if mode is ExecutionMode.CHAT:
            return sanitized_prompt, envelope
        return (f"{envelope}\n{sanitized_prompt}" if envelope else sanitized_prompt), ""

    def _settlement_evidence_callback(self, turn: AcpPromptTurn):
        def _callback(outcome: TurnSettlementSnapshot) -> None:
            from datetime import UTC, datetime

            from optimus.telemetry.events import TelemetryEvent
            from optimus.telemetry.fanout import emit_acp_turn_settlement_contained

            fields = turn.turn_control.current_settlement_fields()
            phase = "transport_abandoned" if fields["post_teardown"] else "completed"
            event = TelemetryEvent.acp_turn_settlement(
                run_id=turn.run_id,
                session_id=turn.session_id,
                request_id=f"{turn.run_id}:settlement",
                occurred_at=datetime.now(tz=UTC),
                turn_seq=turn.turn_seq,
                interruption_phase=phase,
                settlement=outcome.settlement.value,
                final_delivery=outcome.final_delivery.value,
                rpc_response_delivery=outcome.rpc_response_delivery.value,
                conversation_commit=outcome.conversation_commit.value,
                effect_state=outcome.effect_state.value,
                provider_attempt_started=bool(fields["provider_attempt_started"]),
                cost_complete=outcome.cost_complete,
                prior_history_flush=bool(fields["prior_history_flush"]),
                post_teardown=bool(fields["post_teardown"]),
            )
            emit_acp_turn_settlement_contained(self._settlement_sink, event)

        return _callback

    async def handle_client_request(
        self,
        request: dict[str, Any],
        ownership_slot: ResponseOwnershipSlot | None = None,
    ) -> ResponseEnvelope:
        owner = self.retention
        custody = request_session_custody.get()
        own_custody = custody is None
        token = None
        if custody is None:
            custody = []
            token = request_session_custody.set(custody)
        try:
            params = request.get("params")
            session_id = params.get("sessionId") if isinstance(params, dict) else None
            if isinstance(session_id, str) and not any(use.session_id == session_id for use in custody):
                use = owner.acquire(session_id) if owner.is_active(session_id) else None
                if use is not None:
                    custody.append(use)
            return await self._handle_client_request(request, ownership_slot)
        finally:
            if own_custody:
                assert token is not None
                request_session_custody.reset(token)
                for use in custody:
                    use.release()
                custody.clear()

    def _session_for_request(self, session_id: str) -> AcpSpecSession | None:
        # A retained session is visible to a request only while that request holds a use.
        if any(use.session_id == session_id for use in request_session_custody.get() or ()):
            return self._sessions.get(session_id)
        return None

    async def _handle_client_request(
        self,
        request: dict[str, Any],
        ownership_slot: ResponseOwnershipSlot | None = None,
    ) -> ResponseEnvelope:
        """Handle a request; no supplied slot is the in-process completion boundary.

        Direct callers finalize here with RPC NOT_ATTEMPTED. Transport drivers supply
        a slot and finalize its exact owner in their response-exit finally.
        """
        if ownership_slot is None:
            direct_slot = ResponseOwnershipSlot()
            try:
                return await self.handle_client_request(request, ownership_slot=direct_slot)
            except asyncio.CancelledError:
                if direct_slot.turn_control is not None:
                    direct_slot.turn_control.request_transport_teardown()
                raise
            finally:
                if direct_slot.turn_control is not None:
                    direct_slot.turn_control.finalize_once()
        request_id = request.get("id")
        if request.get("jsonrpc") != "2.0" or "method" not in request:
            return self._non_turn(
                error_response(request_id, JsonRpcError(code=INVALID_REQUEST, message="invalid request")),
                ownership_slot,
            )

        method = request["method"]
        if method == "initialize":
            return self._non_turn(self._handle_initialize(request), ownership_slot)
        if method == "session/new":
            return self._non_turn(await self._handle_session_new(request), ownership_slot)
        if method == "session/prompt":
            return await self._handle_session_prompt(request, ownership_slot=ownership_slot)
        if method in _CONFIG_SETTER_METHODS:
            return self._non_turn(await self._handle_config_change(request, method=method), ownership_slot)
        if method in {"session/update", "session/request_permission"}:
            return self._non_turn(
                error_response(request_id, JsonRpcError(code=METHOD_NOT_FOUND, message=f"method not found: {method}")),
                ownership_slot,
            )
        return self._non_turn(
            error_response(request_id, JsonRpcError(code=METHOD_NOT_FOUND, message=f"method not found: {method}")),
            ownership_slot,
        )

    @observe_operation
    async def _handle_savings(
        self,
        request: dict[str, Any],
        session_id: str,
        command: SavingsCommand | str,
        ownership_slot: ResponseOwnershipSlot | None,
        *,
        cancelled: bool = False,
    ) -> ResponseEnvelope:
        """Plan 12.9 `/savings`: answered locally, before admission or classification. It enters no conversation,
        creates no accounting epoch, calls no model or tool and changes no mode or strategy (`_answer_locally`)."""
        reports = self._usage_reports
        assert reports is not None

        async def compute(wait: _LocalWait) -> _LocalAnswer | None:
            if isinstance(command, str):
                answer = SavingsAnswer(command)
            else:
                # The transport ends by its own deadline (`savings_report.READ_SECONDS`), so its thread exits by then.
                fetch = asyncio.create_task(asyncio.to_thread(reports.answer, session_id, command))
                if not await wait(fetch, SAVINGS_WAIT_SECONDS):
                    return None
                answer = fetch.result() if fetch.done() else SavingsAnswer(SAVINGS_TIMEOUT_TEXT)
            text = build_agent_message_chunk_notification(session_id=session_id, text=answer.text)
            return [text], lambda: reports.delivered(session_id, answer)

        return await self._answer_locally(
            request, session_id, compute, ownership_slot, "the usage report could not be delivered", cancelled=cancelled
        )

    @observe_operation
    async def _handle_memory_command(
        self,
        request: dict[str, Any],
        session_id: str,
        command: MemoryCommand | str,
        ownership_slot: ResponseOwnershipSlot | None,
        *,
        cancelled: bool = False,
    ) -> ResponseEnvelope:
        """Plan 12.11 v4 D10: a memory command, answered locally like `/savings` and calling no model. A change's notice is a
        host card (`memory/<event_id>`) followed by the answer text; a purge first asks the user's one-shot confirmation."""
        session = self._sessions.get(session_id)
        commands = None if session is None else session.memory_commands
        block = f"command:{uuid.uuid4().hex}"  # the host's id for the command's raw text, its span's block

        async def compute(wait: _LocalWait) -> _LocalAnswer | None:
            if isinstance(command, str):
                answer = MemoryAnswer(command)
            elif commands is None:
                answer = MemoryAnswer(MEMORY_READ_ONLY)
            else:
                work = asyncio.create_task(asyncio.to_thread(commands.run, command, block=block))
                if not await wait(work, MEMORY_COMMAND_WAIT_SECONDS):
                    return None
                answer = work.result() if work.done() else MemoryAnswer(MEMORY_COMMAND_TIMEOUT_TEXT)
                if answer.purge is not None:
                    confirmed = await self._confirm_purge(session_id, commands, answer.purge, wait)
                    if confirmed is None:
                        return None
                    answer = confirmed
                elif answer.confirm is not None:
                    confirmed = await self._confirm_recovery(session_id, commands, answer.confirm, wait)
                    if confirmed is None:
                        return None
                    answer = confirmed
            updates = [memory_notices.card(session_id, notice, label, imported=answer.imported) for notice, label in answer.notices]
            updates.append(build_agent_message_chunk_notification(session_id=session_id, text=answer.text))
            backlog = None if session is None else session.memory_backlog
            shown = [_notice_record(notice, imported=answer.imported) for notice, _label in answer.notices]
            if backlog is not None and shown:  # kept until its card is confirmed sent; else a later turn or session shows it
                with contextlib.suppress(Exception):  # a refused write stays held by the backlog, which logs why (#643)
                    await asyncio.to_thread(backlog.add, shown)

            def delivered() -> None:
                if backlog is not None and shown:
                    with contextlib.suppress(Exception):
                        backlog.remove([record["event_id"] for record in shown])

            return updates, delivered

        return await self._answer_locally(
            request, session_id, compute, ownership_slot, "the memory answer could not be delivered", cancelled=cancelled
        )

    @observe_operation
    async def _handle_why(
        self,
        request: dict[str, Any],
        session_id: str,
        page: int | str,
        ownership_slot: ResponseOwnershipSlot | None,
        *,
        cancelled: bool = False,
    ) -> ResponseEnvelope:
        """Plan 12.13 `/why`: the session's last turn's recorded explanation, answered locally like `/savings`. It reads the
        snapshot already in RAM, asks the file policy only whether each path may be shown now, and calls no model, index, store
        or extractor. A rejected prompt or a command never replaces the snapshot."""
        session = self._sessions.get(session_id)

        async def compute(wait: _LocalWait) -> _LocalAnswer | None:
            if isinstance(page, str) or session is None:
                text = page if isinstance(page, str) else context_why.NO_SNAPSHOT
            else:
                sanitize = ConversationSanitizer(self._sanitizer_inputs, workspace=Path(session.cwd)).sanitize_in_workspace
                snapshot, refused = session.why, session.why_refused_after

                def render() -> str:
                    policy = FilePolicy(Path(session.cwd))
                    return context_why.answer(
                        snapshot,
                        page,
                        sanitize=sanitize,
                        admits=policy.admitter(),
                        admits_name=policy.name_admitter(),
                        refused_after=refused,
                        manifests_on_disk=session.memory is not None,
                    )

                work = asyncio.create_task(asyncio.to_thread(render))
                if not await wait(work, context_why.WAIT_SECONDS):
                    return None
                try:
                    text = work.result() if work.done() else context_why.UNPREPARED_TEXT
                except Exception:  # noqa: BLE001 - an explanation that cannot be rendered says so and changes nothing
                    text = context_why.UNPREPARED_TEXT
            return [build_agent_message_chunk_notification(session_id=session_id, text=text)], lambda: None

        return await self._answer_locally(
            request, session_id, compute, ownership_slot, "the explanation could not be delivered", cancelled=cancelled
        )

    @observe_operation
    async def _handle_deps(
        self,
        request: dict[str, Any],
        session_id: str,
        command: deps_command.DepsCommand | str,
        mode: ExecutionMode,
        ownership_slot: ResponseOwnershipSlot | None,
        *,
        cancelled: bool = False,
    ) -> ResponseEnvelope:
        """Plan 12.17 `/deps`: one dependency operation on its own host-issued run, answered locally like `/savings`. It enters no
        conversation, uses no index or model, and leaves the session's `/why` snapshot as it was. A cancel cancels the run."""

        async def compute(wait: _LocalWait) -> _LocalAnswer | None:
            if isinstance(command, str):
                text = command
            else:
                run = deps_command.DepsRun(self._dependency_service, session_id=session_id, mode=mode, command=command)
                work = asyncio.create_task(asyncio.to_thread(run.execute))
                try:
                    if not await wait(work, deps_command.WAIT_SECONDS):
                        return None
                    text = work.result() if work.done() else "`/deps` took too long and was stopped."
                finally:
                    if not (work.done() and not work.cancelled()):  # cancelled, timed out or torn down: stop the run itself
                        run.cancel()
            return [build_agent_message_chunk_notification(session_id=session_id, text=text)], lambda: None

        return await self._answer_locally(
            request, session_id, compute, ownership_slot, "the dependency answer could not be delivered", cancelled=cancelled
        )

    async def _ask_once(self, params: dict[str, Any], option: str, wait: _LocalWait) -> bool | None:
        """One host-generated `session/request_permission`: True only for its own response choosing `option`; False for cancel,
        another option, an error or expiry; None when the command itself was cancelled."""
        ask = asyncio.create_task(self._outbound.request("session/request_permission", params))
        await asyncio.sleep(0)
        pending = None
        if hasattr(self._outbound, "requests") and self._outbound.requests:
            pending = self._outbound.requests[-1]["id"]
        else:
            pending = getattr(self._outbound, "last_outbound_request_id", None)
        answered = await wait(ask, PURGE_CONFIRM_SECONDS)
        if not ask.done():
            if pending is not None:
                self._outbound.cancel_request(pending, {"outcome": {"outcome": "cancelled"}})
            ask.cancel()
            return None if not answered else False
        try:
            response = ask.result()
        except Exception:  # noqa: BLE001 - a client that cannot answer agrees to nothing
            return False
        outcome = response.get("outcome") if isinstance(response, dict) else None
        return isinstance(outcome, dict) and outcome.get("outcome") == "selected" and outcome.get("optionId") == option

    async def _confirm_recovery(
        self, session_id: str, commands: MemoryCommands, confirmation: Confirmation, wait: _LocalWait
    ) -> MemoryAnswer | None:
        """Plan 12.11 recovery: setting the copy's location (with sync consent when it is synced) or restoring one generation
        needs the user's fresh one-shot confirmation, bound to exactly what they were shown."""
        params = memory_notices.confirm_permission_params(
            session_id,
            kind=confirmation.kind,
            title=confirmation.title,
            text=confirmation.text,
            meta=confirmation.meta,
            nonce=confirmation.nonce,
            option=confirmation.option,
            cancel_option=f"memory-{confirmation.kind}-cancel",
        )
        agreed = await self._ask_once(params, confirmation.option, wait)
        if agreed is None:
            return None
        if not agreed:
            return MemoryAnswer("Not confirmed, so nothing was changed.")
        work = asyncio.create_task(asyncio.to_thread(commands.confirmed, confirmation))
        if not await wait(work, MEMORY_RECOVERY_WAIT_SECONDS):
            return None
        return work.result() if work.done() else MemoryAnswer(MEMORY_COMMAND_TIMEOUT_TEXT)

    async def _confirm_purge(self, session_id: str, commands: MemoryCommands, purge: PurgeRequest, wait: _LocalWait) -> MemoryAnswer | None:
        """The purge's one-shot confirmation (plan v4, Commands): a host-generated request and tool-call id bound to the
        project, item, version and deletion boundary. Only this request's own response can answer it, and only its Purge
        option with this nonce counts; cancel, expiry, an error or anything else deletes nothing. None: the command was
        cancelled."""
        params = memory_notices.purge_permission_params(
            session_id,
            project=commands.project,
            item=purge.item,
            version=purge.version,
            title=purge.title,
            nonce=purge.nonce,
            option=purge.option,
            cancel_option=PURGE_CANCEL,
            note=purge.note,
        )
        agreed = await self._ask_once(params, purge.option, wait)
        if agreed is None:
            return None
        if not agreed:
            return MemoryAnswer(f"Not deleted: `{purge.item}` stays as it was.")
        work = asyncio.create_task(asyncio.to_thread(commands.purge, purge))
        if not await wait(work, MEMORY_COMMAND_WAIT_SECONDS):
            return None
        return work.result() if work.done() else MemoryAnswer(MEMORY_COMMAND_TIMEOUT_TEXT)

    async def _answer_locally(
        self,
        request: dict[str, Any],
        session_id: str,
        compute: Callable[[_LocalWait], Awaitable[_LocalAnswer | None]],
        ownership_slot: ResponseOwnershipSlot | None,
        undelivered: str,
        *,
        cancelled: bool = False,
    ) -> ResponseEnvelope:
        """A command answered by the host itself, before admission or classification: `/savings` and the memory commands. It
        enters no conversation, creates no accounting epoch and calls no model or tool. It holds the session's prompt slot
        while it runs; a cancel, a retired session or the server's close ends the wait and nothing late is sent. The request's
        own session lease (`handle_client_request`) keeps the session while it runs. `compute` returns the updates to send and
        what to record once they are delivered, or None when cancelled. `cancelled`: a cancel came while the prompt was still
        finding its names, so nothing is computed."""
        cancel = self._report_cancels[session_id] = asyncio.Event()

        abandoned = False  # the request task itself was cancelled (server teardown)

        def gone() -> bool:
            # Retirement begins while this request's own lease still holds the entry, so presence is not enough.
            return (
                abandoned
                or cancel.is_set()
                or self._closed
                or self._sessions.get(session_id) is None
                or not self.retention.is_active(session_id)
            )

        async def wait(work: asyncio.Task[Any], limit: float | None) -> bool:
            return await self._until_cancelled(work, cancel, limit)

        try:
            computed = None if cancelled else await compute(wait)
            if computed is None:
                return self._non_turn(success_response(request.get("id"), {"stopReason": "cancelled"}), ownership_slot)
            updates, delivered = computed
            for update in updates:
                # One send of its own each, decided where the writer claims it: a cancel, a retiring session, a closing
                # server or a torn-down request before its write begins suppresses it (`_SavingsSendOwner`); a write
                # already begun is authoritative. Success needs a confirmed flush (a suppressed or ambiguous send raises).
                owner = _SavingsSendOwner(lambda: not gone())
                submission = ProgressSubmission(
                    control=owner,  # type: ignore[arg-type]
                    send_key=owner.key,  # type: ignore[arg-type]
                    admission=ProgressAdmission(),
                    admission_class=AdmissionClass.REQUIRED,
                )
                token = progress_submission.set(submission)
                try:
                    send = asyncio.create_task(self._outbound.notify("session/update", update, require_flushed=True))
                finally:
                    progress_submission.reset(token)
                try:
                    await asyncio.shield(send)
                except asyncio.CancelledError:
                    # The request itself is torn down: an unwritten answer never starts, and the send stays in custody
                    # until it physically completes, so its outcome is still observed.
                    abandoned = True
                    owner.suppress(owner.key)
                    self._report_sends.add(send)
                    send.add_done_callback(self._report_send_done)
                    raise
                except Exception:  # noqa: BLE001 - an undelivered answer is this request's outcome only
                    if not owner.started and gone():
                        return self._non_turn(success_response(request.get("id"), {"stopReason": "cancelled"}), ownership_slot)
                    return self._non_turn(
                        error_response(request.get("id"), JsonRpcError(code=INTERNAL_ERROR, message=undelivered)), ownership_slot
                    )
                if not owner.started:  # a channel that dropped the suppressed send without raising
                    return self._non_turn(success_response(request.get("id"), {"stopReason": "cancelled"}), ownership_slot)
            delivered()
            return self._non_turn(success_response(request.get("id"), {"stopReason": "end_turn"}), ownership_slot)
        finally:
            if self._report_cancels.get(session_id) is cancel:
                del self._report_cancels[session_id]

    def _report_send_done(self, send: asyncio.Task[Any]) -> None:
        self._report_sends.discard(send)
        if not send.cancelled():
            send.exception()  # observed: a torn-down report's send outcome is never an unretrieved task error

    @staticmethod
    async def _until_cancelled(work: asyncio.Task[Any], cancel: asyncio.Event, limit: float | None) -> bool:
        """Wait for ``work`` until ``cancel`` or ``limit`` seconds; False if cancelled first. ``work`` keeps running."""
        stopped = asyncio.create_task(cancel.wait())
        try:
            await asyncio.wait({work, stopped}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
        return not (cancel.is_set() and not work.done())

    async def after_response(self, method: str, response: dict[str, Any]) -> None:
        """Called by the transport once a response is written. After a successful `session/new`, advertise `/savings`:
        Zed drops commands sent before the session's own response (zed-industries/zed#60199). The memory commands join it."""
        if method != "session/new":
            return
        result = response.get("result")
        session_id = result.get("sessionId") if isinstance(result, dict) else None
        if not isinstance(session_id, str) or self._sessions.get(session_id) is None:
            return
        with contextlib.suppress(Exception):  # an unadvertised command still works when typed
            await self._outbound.notify(
                "session/update",
                {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "available_commands_update",
                        "availableCommands": self._available_commands(),
                    },
                },
            )

    def _available_commands(self) -> list[dict[str, Any]]:
        """The host's own commands: `/why` always (Plan 12.13), `/deps` with the dependency service (Plan 12.17), `/savings` with
        durable capture (Plan 12.9), the memory commands with a memory store (Plan 12.11), each independently of the others."""
        commands: list[dict[str, Any]] = [
            {"name": context_why.COMMAND, "description": context_why.DESCRIPTION, "input": {"hint": context_why.HINT}}
        ]
        if self._dependency_service is not None:
            commands.append({"name": deps_command.COMMAND, "description": deps_command.DESCRIPTION, "input": {"hint": deps_command.HINT}})
        if self._usage_reports is not None:
            commands.append({"name": SAVINGS_COMMAND, "description": SAVINGS_DESCRIPTION, "input": {"hint": SAVINGS_HINT}})
        if self._memory_extractor_factory is not None:
            commands += [
                {"name": name, "description": description, **({"input": {"hint": hint}} if hint else {})}
                for name, (description, hint) in MEMORY_COMMAND_DESCRIPTIONS.items()
            ]
        return commands

    @observe_operation
    def close_all(self) -> None:
        """Cancel outstanding ACP permission work, then close session states exactly once."""
        if self._sessions._retention is not None:
            self._sessions._retention.precheck_sync()
        if self._closed:
            return
        self._cancel_loop_work()
        self._sessions.close_all()

    @observe_operation
    async def handle_client_notification(self, notification: dict[str, Any]) -> None:
        if notification.get("method") != "session/cancel":
            return
        # region agent log
        acp_debug_log(
            location="spec.py:handle_client_notification:session_cancel",
            message="session/cancel notification received",
            data=lambda: {
                "session_id": notification.get("params", {}).get("sessionId") if isinstance(notification.get("params"), dict) else None
            },
            hypothesis_id="H1",
        )
        # endregion
        params = notification.get("params")
        if not isinstance(params, dict):
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str):
            return
        reservation = self._reopen_reservations.get(session_id)
        if reservation is not None:
            self._reopen_cancelled.add(session_id)
            reservation.cancel()
        report = self._report_cancels.get(session_id)
        if report is not None:
            report.set()
        for heard in self._finding_names.get(session_id, ()):
            heard.set()
        turn = self._active_turns.get(session_id)
        if turn is None:
            return
        turn.turn_control.request_session_cancel()
        if turn.dependencies is not None:
            turn.dependencies.cancel()  # no lookup starts after the person's cancel, and an open still in flight is withdrawn (#859)
        if turn.permission_handle is not None:
            turn.permission_handle.cancel()
        elif turn.pending_permission_request_id is not None:
            self._outbound.cancel_request(turn.pending_permission_request_id, {"outcome": {"outcome": "cancelled"}})

    @observe_operation
    def _handle_initialize(self, request: dict[str, Any]) -> dict[str, Any]:
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("protocolVersion"), int):
            return error_response(request.get("id"), JsonRpcError(code=INVALID_PARAMS, message="invalid request"))
        client_capabilities = params.get("clientCapabilities")
        client_fs = client_capabilities.get("fs") if isinstance(client_capabilities, dict) else None
        self._client_reads_files = isinstance(client_fs, dict) and client_fs.get("readTextFile") is True
        agent_capabilities: dict[str, Any] = {
            "promptCapabilities": {
                "image": False,
                "audio": False,
                "embeddedContext": False,
            },
            # session/load remains P11-FEAT-ZED-RESUME; do not advertise loadSession.
            "sessionCapabilities": {},
        }
        # Advertise HTTP/SSE only after adapters + gates are proven (Task 8).
        http_enabled = bool(self._client_mcp_runtime and self._client_mcp_runtime.mcp_http_enabled)
        sse_enabled = bool(self._client_mcp_runtime and self._client_mcp_runtime.mcp_sse_enabled)
        agent_capabilities["mcpCapabilities"] = {"http": http_enabled, "sse": sse_enabled}
        return success_response(
            request_id=request.get("id"),
            result={
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "agentCapabilities": agent_capabilities,
                "agentInfo": {"name": "optimus", "version": "0.1.0"},
                "authMethods": [],
            },
        )

    def _session_new_result(self, session: AcpSpecSession) -> dict[str, Any]:
        mode_id = _ID_BY_MODE[session.execution_mode]
        return {
            "sessionId": session.session_id,
            "modes": build_session_mode_state(current_mode_id=mode_id),
            "configOptions": build_session_config_options(self._config_snapshot(session)),
        }

    @staticmethod
    def _config_snapshot(session: AcpSpecSession) -> SessionConfigSnapshot:
        """Every advertised selector's current value (Plan 12.2 Task 10)."""
        return SessionConfigSnapshot(mode_id=_ID_BY_MODE[session.execution_mode], strategy=session.context_strategy)

    @observe_operation
    async def _handle_config_change(self, request: dict[str, Any], *, method: str) -> dict[str, Any]:
        """One validation-and-update path for ``session/set_mode`` and ``session/set_config_option``.

        Answered without waiting for an in-flight turn: an admitted turn keeps the settings it
        captured, so a change only affects the next prompt. The context strategy is settable only on
        an attached session; elsewhere it is an unknown option and can never attach the engine.
        Invalid requests leave every value and every projection untouched.
        """
        request_id = request.get("id")

        def invalid(message: str) -> dict[str, Any]:
            return error_response(request_id, JsonRpcError(code=INVALID_PARAMS, message=message))

        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("sessionId"), str):
            return invalid("invalid request")
        mode: ExecutionMode | None = None
        strategy: str | None = None
        if method == "session/set_mode":
            mode_id = params.get("modeId")
            if not isinstance(mode_id, str) or mode_id not in _MODE_BY_ID:
                return invalid("unsupported mode")
            mode = _MODE_BY_ID[mode_id]
        else:
            config_id = params.get("configId")
            if not isinstance(config_id, str):
                return invalid("invalid request")
            if config_id == MODE_CONFIG_ID:
                if params.get("type") == "boolean":
                    return invalid("config option value type mismatch")
                mode_id = params.get("value")
                if not isinstance(mode_id, str) or mode_id not in _MODE_BY_ID:
                    return invalid("unsupported mode")
                mode = _MODE_BY_ID[mode_id]
            elif config_id == STRATEGY_CONFIG_ID and self._context_attachment is not None:
                if params.get("type") == "boolean":
                    return invalid("config option value type mismatch")
                strategy = params.get("value")
                if not isinstance(strategy, str) or strategy not in STRATEGY_IDS:
                    return invalid("unsupported context strategy")
            else:
                return invalid("unknown config option")
        session = self._session_for_request(params["sessionId"])
        if session is None:
            return error_response(request_id, select_acp_error(AcpErrorOutcome.SESSION_UNAVAILABLE))

        # Serialized per session: the state change, its updates and the response value belong to
        # this request alone. The prompt path never takes this lock, so no turn is held up, and no
        # setter ever waits for a model call or a permission answer.
        async with session.config_lock:
            await self._apply_session_config(session, mode=mode, strategy=strategy)
            if method == "session/set_mode":
                return success_response(request_id=request_id, result={})
            return success_response(
                request_id=request_id,
                result={"configOptions": build_session_config_options(self._config_snapshot(session))},
            )

    async def _apply_session_config(self, session: AcpSpecSession, *, mode: ExecutionMode | None, strategy: str | None) -> None:
        """Commit any change once, then publish what is pending. Caller holds ``session.config_lock``.

        A mode change pends ``current_mode_update`` and the full set; a strategy-only change pends only
        the full set, so it never announces a mode change. Each update must be confirmed as flushed.
        If one fails, is ambiguous or is suppressed, the change stays committed and pending, and the
        next setter republishes the whole current set even when it repeats a value.
        """
        publication = session.config_publication
        mode_changed = mode is not None and session.execution_mode is not mode
        strategy_changed = strategy is not None and session.context_strategy != strategy
        if mode_changed:
            assert mode is not None
            session.execution_mode = mode
        if strategy_changed:
            session.context_strategy = strategy
            # A switch to sliding owes the next admitted turn its notice; switching away cancels it.
            session.sliding_notice_pending = strategy == "sliding_window"
        if mode_changed or strategy_changed:
            publication.commit(mode_changed=mode_changed)
        pending = publication.pending_updates()
        if not pending:
            return
        revision = publication.revision
        snapshot = self._config_snapshot(session)
        if "current_mode_update" in pending:
            await self._outbound.notify(
                "session/update",
                build_current_mode_update_notification(session_id=session.session_id, current_mode_id=snapshot.mode_id),
                require_flushed=True,
            )
        await self._outbound.notify(
            "session/update",
            build_config_option_update_notification(session_id=session.session_id, config_options=build_session_config_options(snapshot)),
            require_flushed=True,
        )
        publication.confirmed(revision)

    @observe_operation
    async def _handle_session_new(self, request: dict[str, Any]) -> dict[str, Any]:
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("cwd"), str):
            return error_response(request.get("id"), JsonRpcError(code=INVALID_PARAMS, message="invalid request"))
        # The store also resolves paths synchronously; offloading needs a broader worker/cancellation/shutdown contract.
        cwd = Path(params["cwd"]).resolve()  # noqa: ASYNC240
        if not cwd.is_relative_to(self._workspace_root):
            return error_response(
                request.get("id"),
                JsonRpcError(code=INVALID_PARAMS, message="session cwd outside configured workspace"),
            )
        mcp_servers = params.get("mcpServers", [])
        if mcp_servers is None:
            mcp_servers = []
        if not isinstance(mcp_servers, list):
            return error_response(request.get("id"), JsonRpcError(code=INVALID_PARAMS, message="invalid request"))

        try:
            session = self._sessions.create(cwd=cwd, provisional=True)
        except SessionCapacityError:
            return error_response(
                request.get("id"), JsonRpcError(code=REQUEST_CANCELLED, message="Server busy", data={"reason": "SESSION_CAPACITY"})
            )
        use = self.retention.acquire(session.session_id)
        assert use is not None
        custody = request_session_custody.get()
        assert custody is not None
        custody.append(use)
        empty_state = ClientMcpSessionState(session_id=session.session_id)
        session.client_mcp_state = empty_state
        self.retention.retain_setup_state(session.session_id, empty_state)
        completed = False
        handled_by_caller = sys.exc_info()[1]  # a caller's exception already being handled is not this setup's failure (#642)
        try:
            session.conversation = self._new_conversation(Path(session.cwd))
            if self._context_attachment is not None:
                session.context_strategy = self._context_attachment.initial_strategy
                session.sliding_notice_pending = session.context_strategy == "sliding_window"
                refusal = self._session_seeder(session) if self._session_seeder is not None else None
                if refusal is not None:
                    return error_response(request.get("id"), JsonRpcError(code=INVALID_REQUEST, message=refusal))
            if mcp_servers:
                runtime = self._client_mcp_runtime
                if runtime is None:
                    return error_response(
                        request.get("id"), JsonRpcError(code=INVALID_REQUEST, message="client MCP runtime not configured")
                    )

                async def request_permission(permission_params: dict[str, Any]) -> dict[str, Any]:
                    return await self._outbound.request("session/request_permission", permission_params)

                try:
                    state = await runtime.disposition.disposition_for_new_session(
                        session.session_id,
                        cwd,
                        mcp_servers,
                        request_permission,
                        on_provisional_state=lambda state: self.retention.retain_setup_state(session.session_id, state),
                    )
                    session.client_mcp_state = state
                    runtime.disposition.attach_runtime_resolver(state, sdk_adapter=runtime.sdk_adapter)
                except ClientMcpConfigError as exc:
                    refusal_error, rule = client_mcp_definition_refusal(exc.rule_id)
                    _LOG.warning("client MCP definition refused session/new (%s)", rule)
                    return error_response(request.get("id"), refusal_error)
                except Exception as exc:
                    refusal_error, cause = client_mcp_setup_refusal(exc)
                    _LOG.warning("client MCP setup refused session/new (%s)", cause)
                    return error_response(request.get("id"), refusal_error)
            if self._memory_factory is not None:
                # A session without an index keeps today's context; nothing about opening one refuses a session.
                session.memory = await asyncio.to_thread(self._memory_factory, Path(cwd))
                if session.memory is not None:
                    session.memory.start()
            if self._memory_extractor_factory is not None:
                # Without a registered, trusted workspace there is none: memory stays read-only and the session is unchanged.
                session.memory_extractor = await asyncio.to_thread(
                    self._memory_extractor_factory,
                    Path(cwd),
                    settlement=session.cost_settlement,
                    sanitize=ConversationSanitizer(self._sanitizer_inputs, workspace=Path(cwd)).sanitize_in_workspace,
                    session_id=session.session_id,
                    report=_memory_report(session),
                )
                repair = getattr(session.memory_extractor, "registry_recovery", None)
                if repair is not None:  # the project registry is lost: only its repair is offered
                    session.memory_commands = MemoryCommands(
                        None, trusted=True, registry_recovery=repair, sanitize=ConversationSanitizer(self._sanitizer_inputs).sanitize
                    )
                elif session.memory_extractor is not None:
                    extractor = session.memory_extractor
                    session.memory_backlog = getattr(extractor, "notices", None)
                    session.continuity = Continuity(
                        extractor.store,
                        workspace=Path(cwd),
                        worktree=extractor.worktree,
                        session=session.session_id,
                        sanitize=ConversationSanitizer(self._sanitizer_inputs, workspace=Path(cwd)).sanitize_in_workspace,
                    )
                    recovery = getattr(extractor, "recovery", None)
                    session.memory_commands = MemoryCommands(
                        extractor.store,
                        trusted=True,
                        keyed=extractor.keyed,
                        source=extractor.source,
                        source_digest=extractor.source_digest,
                        sanitize=ConversationSanitizer(self._sanitizer_inputs, workspace=Path(cwd)).sanitize_in_workspace,
                        brief=session.continuity.welcome,
                        recovery=recovery,
                        workspace=Path(cwd),
                        backups=getattr(extractor, "backups", None),
                        imports=getattr(extractor, "imports", None),
                        backlog=session.memory_backlog,
                        strength=getattr(extractor, "strength_ranking", False) is True,
                    )
                    if recovery is not None:
                        session.recovery_scheduler = RecoveryScheduler(recovery)
                        detached_request_context().run(session.recovery_scheduler.start)
                    if getattr(extractor, "backups", None) is not None:
                        session.backup_scheduler = BackupScheduler(extractor.backups)
                        detached_request_context().run(session.backup_scheduler.start)
            result = self._session_new_result(session)
            self.retention.activate(session.session_id)
            add_trusted_request_identity(session_id=session.session_id)
            completed = True
            return success_response(request_id=request.get("id"), result=result)
        finally:
            if not completed:
                custody.remove(use)
                use.release()
                self.retention.request_retire(session.session_id, reason=RetirementReason.CREATE_FAILED)
                # The owned retirement reaches its terminal outcome first; a caller's cancel delivered meanwhile then goes on (#642).
                # The job's own outcome stays with retention (drain), so its failure never replaces the refusal or the original failure.
                cancel = await self.retention.wait_retirement_ended(session.session_id)
                # A setup cancel, KeyboardInterrupt or SystemExit unwinds as itself; only a refusal or ordinary failure yields.
                unwinding = sys.exc_info()[1]
                if cancel is not None and (unwinding is handled_by_caller or isinstance(unwinding, Exception)):
                    raise cancel

    def _masked_workspace_reference(self, text: str, root: Path, cancelled: Callable[[], bool]) -> bool:
        # Only email masking triggers this exceptional inventory walk. It reads the same admitted
        # names and uses the same literal matching bound as workspace selection; no file is read.
        from optimus_security.sanitization import _email_matches

        matches = tuple(_email_matches(text))
        if not matches:
            return False
        starts = [match.start() for match in matches]
        try:
            admitted, _ = FilePolicy(root).names()
            listed = []
            for name in admitted:
                if cancelled():
                    return False
                if "@" not in name or name.rsplit("/", 1)[-1] not in text:
                    continue
                listed.append(name)
        except OSError:
            _LOG.warning("masked workspace reference inventory unavailable (OSError)")
            return True  # the inventory could not be obtained
        if literal_search_skipped(listed):
            return True  # too many matching candidates to check safely within #701's bound
        # Find the first whole #701 spelling intersecting an email-rule match. Unlike collecting
        # and sorting all literal hits, this stops immediately and stays linear in occurrences.
        for spelling in _spellings(_unspellable(listed)):
            if cancelled():
                return False
            at = text.find(spelling)
            while at >= 0:
                if cancelled():
                    return False
                end = at + len(spelling)
                index = bisect.bisect_left(starts, end) - 1
                if index >= 0 and matches[index].end() > at and _stands_alone(text, at, end):
                    return True
                at = text.find(spelling, at + 1)
        return False

    @observe_operation
    async def _handle_session_prompt(
        self,
        request: dict[str, Any],
        *,
        ownership_slot: ResponseOwnershipSlot | None = None,
    ) -> ResponseEnvelope:
        progress: ProgressLane | None = None
        params = request.get("params")
        if not isinstance(params, dict):
            self._pre_run_refused(request, None, "invalid_params")
            return self._non_turn(
                error_response(request.get("id"), JsonRpcError(code=INVALID_PARAMS, message="invalid request")),
                ownership_slot,
            )
        session_id = params.get("sessionId")
        prompt = params.get("prompt")
        if not isinstance(session_id, str) or not isinstance(prompt, list):
            self._pre_run_refused(request, session_id, "invalid_prompt_shape")
            return self._non_turn(
                error_response(request.get("id"), JsonRpcError(code=INVALID_PARAMS, message="invalid request")),
                ownership_slot,
            )
        # The prompt's workspace file names, found on a thread because the gate may read ignore files (#530, Codex round 115).
        # It is the handler's only wait, and it comes before every check below, so they judge the session as it is after it.
        # No turn, report or renewal holds a cancel during the wait, so one sent meanwhile is kept and honoured below where it
        # would have landed had it come just after (Codex round 116).
        known = self._session_for_request(session_id)
        names: frozenset[str] = frozenset()
        masked_reference = False
        heard = asyncio.Event()
        if known is not None:
            finder = ConversationSanitizer(self._sanitizer_inputs, workspace=Path(known.cwd))
            waiting = self._finding_names.setdefault(session_id, set())
            waiting.add(heard)
            try:
                text = _text_from_content_blocks(prompt)

                def workspace_names() -> tuple[frozenset[str], bool]:
                    found = finder.workspace_names(text)
                    limit = (
                        known.conversation.source_max_bytes
                        if known.conversation is not None
                        else self._context_attachment.source_max_bytes
                        if self._context_attachment is not None
                        else CONVERSATION_MAX_BYTES
                    )
                    # Admission cannot accept a rendered prompt larger than its source limit.
                    # Check its sanitized bytes, since masking may substantially shrink raw input.
                    if len(text) > limit and len(finder.sanitize(text, entropy_exempt=found).encode("utf-8")) > limit:
                        return found, False
                    return found, self._masked_workspace_reference(text, Path(known.cwd), heard.is_set)

                names, masked_reference = await asyncio.to_thread(workspace_names)
            finally:
                waiting.discard(heard)
                if not waiting and self._finding_names.get(session_id) is waiting:
                    del self._finding_names[session_id]
        cancelled = heard.is_set()
        session = self._session_for_request(session_id)
        if session is None:
            self._pre_run_refused(request, session_id, "unknown_session")
            return self._non_turn(
                error_response(request.get("id"), select_acp_error(AcpErrorOutcome.SESSION_UNAVAILABLE)),
                ownership_slot,
            )
        task = _text_from_content_blocks(prompt)
        if not task:
            self._pre_run_refused(request, session_id, "empty_prompt")
            return self._non_turn(
                error_response(request.get("id"), JsonRpcError(code=INVALID_PARAMS, message="empty prompt")),
                ownership_slot,
            )

        if session_id in self._active_turns or session_id in self._report_cancels:
            self._pre_run_refused(request, session_id, "turn_in_progress")
            return self._non_turn(
                error_response(
                    request.get("id"),
                    select_acp_error(AcpErrorOutcome.TURN_BUSY),
                ),
                ownership_slot,
            )

        why = context_why.parse(task, attachments=any(not (isinstance(block, dict) and block.get("type") == "text") for block in prompt))
        if why is not None:  # Plan 12.13: answered from RAM, before admission, classification or any model call
            return await self._handle_why(request, session_id, why, ownership_slot, cancelled=cancelled)
        deps = deps_command.parse(task, attachments=len(prompt) != 1 or not _is_text_block(prompt[0]))
        if deps is not None:  # Plan 12.17: the strict `/deps` command, also before admission; it uses no model, index or plan
            if self._dependency_service is None:
                deps = deps_command.unavailable(self._dependency_off_reason)
            return await self._handle_deps(request, session_id, deps, session.execution_mode, ownership_slot, cancelled=cancelled)
        if self._usage_reports is not None:
            command = parse_savings_command(
                task, attachments=any(not (isinstance(block, dict) and block.get("type") == "text") for block in prompt)
            )
            if command is not None:
                return await self._handle_savings(request, session_id, command, ownership_slot, cancelled=cancelled)
        memory_command = parse_memory_command(
            task, attachments=any(not (isinstance(block, dict) and block.get("type") == "text") for block in prompt)
        )
        if memory_command is not None:
            if self._memory_extractor_factory is None:
                unconfigured = self._memory_store_notice or memory_commands.NOT_SET_UP
                memory_command = "Memory is unavailable in this session." if self._memory_store_configured else unconfigured
            return await self._handle_memory_command(request, session_id, memory_command, ownership_slot, cancelled=cancelled)

        idle = self._idle_mcp.get(session_id)
        if self._closed or (idle is not None and idle.phase == "MCP_CLOSING"):
            return self._mcp_refusal(request, session_id, "mcp_closing", ownership_slot)
        if idle is not None and idle.phase == "QUARANTINED":
            return self._mcp_refusal(request, session_id, "mcp_cleanup_uncertain", ownership_slot)
        if session_id in self._reopen_reservations:
            return self._mcp_refusal(request, session_id, "mcp_reopen_in_progress", ownership_slot)

        conversation = session.conversation
        if conversation is None:
            conversation = self._new_conversation(Path(session.cwd))
            session.conversation = conversation

        admission = conversation.prepare_admission(task, entropy_exempt=names)
        if not admission.admitted or (masked_reference and not cancelled):
            return await self._refuse_prompt(
                request_id=request.get("id"),
                session_id=session_id,
                conversation=conversation,
                reason=(admission.refuse_reason or "refused") if not admission.admitted else "masked_workspace_reference",
                ownership_slot=ownership_slot,
            )

        captured_mode = session.execution_mode
        captured_strategy = session.context_strategy
        captured_checkpoint = session.context_checkpoint
        captured_approvals = dict(session.context_approvals)
        captured_notice = session.sliding_notice_pending
        captured_revision = session.config_publication.revision
        if self._mcp_idle_seconds is not None:
            idle = self._idle_mcp.setdefault(session_id, _IdleMcpState())
            idle.idle_epoch += 1
            idle.deadline = None
            idle.marker_seen = False
            if idle.phase == "IDLE_CANDIDATE":
                idle.phase = "ACTIVE"
        state = session.client_mcp_state
        if state is not None and state.suspended and captured_mode is not ExecutionMode.CHAT:
            runtime = self._client_mcp_runtime
            if runtime is None:
                return self._mcp_refusal(request, session_id, "mcp_reopen_refused", ownership_slot)

            async def request_permission(params):
                return await self._outbound.request("session/request_permission", params)

            reservation = asyncio.create_task(runtime.disposition.reopen_suspended(state, request_permission), name="optimus-mcp-renewal")
            self._reopen_reservations[session_id] = reservation
            if cancelled:  # as the cancel handler does; the renewal never asks
                self._reopen_cancelled.add(session_id)
                reservation.cancel()
            named: JsonRpcError | None = None
            try:
                try:
                    outcome = await reservation
                except asyncio.CancelledError:
                    state.restore_suspended()
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                    return self._non_turn(success_response(request.get("id"), {"stopReason": "cancelled"}), ownership_slot)
                except Exception as exc:
                    outcome = "outbound_failure"
                    if session_id not in self._reopen_cancelled:  # an accepted cancel is the answer, not this failure
                        named, cause = client_mcp_setup_refusal(exc, again="send the prompt again")
                        _LOG.warning("client MCP renewal refused session/prompt (%s)", cause)
                if session_id in self._reopen_cancelled:
                    state.restore_suspended()
                    return self._non_turn(success_response(request.get("id"), {"stopReason": "cancelled"}), ownership_slot)
                if outcome != "allow":
                    return self._mcp_refusal(request, session_id, "mcp_reopen_refused", ownership_slot, named=named)
            finally:
                self._reopen_reservations.pop(session_id, None)
                self._reopen_cancelled.discard(session_id)
            admission = conversation.prepare_admission(task, entropy_exempt=names)
            if self._closed or state._closed or not admission.admitted:
                state.restore_suspended()
                if not admission.admitted:
                    return await self._refuse_prompt(
                        request_id=request.get("id"),
                        session_id=session_id,
                        conversation=conversation,
                        reason=admission.refuse_reason or "refused",
                        ownership_slot=ownership_slot,
                    )
                return self._mcp_refusal(request, session_id, "mcp_closing", ownership_slot)
            if idle is not None:
                idle.phase = "ACTIVE"

        assert admission.turn_seq is not None
        turn_seq = conversation.allocate_turn_seq()
        if turn_seq != admission.turn_seq:
            # allocate must match the admission probe; invariant otherwise.
            turn_seq = admission.turn_seq
            conversation._next_turn_seq = turn_seq + 1  # noqa: SLF001

        if idle is not None:
            idle.turn_seq = turn_seq
            idle.turn_epoch = idle.idle_epoch

        turn_control = TurnControl(session_id=session_id, turn_seq=turn_seq)
        turn = AcpPromptTurn(
            session_id=session_id,
            turn_seq=turn_seq,
            turn_control=turn_control,
            execution_mode=captured_mode,
        )
        turn_control.set_finalization_hooks(
            active_map_remover=self._remove_active_turn,
            settlement_callback=self._settlement_evidence_callback(turn),
        )
        if ownership_slot is not None:
            ownership_slot.bind_turn(turn_control)
        self._active_turns[session_id] = turn
        if cancelled:  # as the cancel handler does: the gate closes before any model call
            turn_control.request_session_cancel()
        run_id = turn.run_id
        add_trusted_request_identity(session_id=session.session_id, run_id=run_id)
        # region agent log
        acp_debug_log(
            location="spec.py:_handle_session_prompt:entry",
            message="session/prompt started",
            data=lambda: {"session_id": session_id, "request_id": request.get("id"), "run_id": run_id, "turn_seq": turn_seq},
            hypothesis_id="H1",
        )
        # endregion
        # Plan 12.2 Task 9: an attached turn captures its history, strategy and checkpoint now,
        # before any await a setter could interleave with.
        attached_turn = (
            AttachedTurn.capture(
                attachment=self._context_attachment,
                session_key=session_id,
                records=conversation.records,
                approvals=captured_approvals,
                generation=conversation.generation,
                sanitizer=conversation.sanitizer,
                strategy=captured_strategy or self._context_attachment.initial_strategy,
                mode=turn.execution_mode,
                checkpoint=captured_checkpoint,
                current_prompt=admission.sanitized_user_prompt,
                turn_seq=turn_seq,
                cancelled=turn.turn_control.halt_requested,
                deliver_notice=self._blocking_notice(session_id, asyncio.get_running_loop()),
                record_receipt=lambda receipt: session.cost_settlement.record_attempt(receipt_from_maintenance(receipt)),
                record_integrity_failure=lambda receipt: session.cost_settlement.record_integrity_failure(
                    receipt_from_maintenance(receipt).turn_id
                ),
            )
            if self._context_attachment is not None
            else None
        )
        turn.attached = attached_turn
        if self._route_policy is not None:
            turn.route_binder = self._route_policy.capture(
                session_id=session_id, turn_seq=turn_seq, deliver_notice=self._blocking_notice(session_id, asyncio.get_running_loop())
            )
        # Plan 12.9 (ADR-034): the admitted turn's explicit Auto/fixed selection, before classification, so the usage
        # report attributes its every receipt (classification, retries, escalation, maintenance) by turn, never by model.
        session.cost_settlement.report_context(
            run_id,
            selection="auto" if self._auto_router is not None else "fixed",
            registry_hash=(
                self._auto_router.snapshot.effective_hash
                if self._auto_router is not None
                else None
                if self._route_policy is None
                else self._route_policy.registry_hash
            ),
            strategy=attached_turn.strategy if attached_turn is not None else None,
        )
        try:
            borrowed_gateway = False
            if self._borrowed_gateway_check is not None:
                refusal: LocalInfrastructureError | None = None
                if not turn_control.halt_requested():
                    try:
                        borrowed_gateway = await self._in_worker(session, turn, self._borrowed_gateway_check)
                    except LocalInfrastructureError as exc:
                        refusal = exc
                    except asyncio.CancelledError:
                        if self._auto_router is not None:
                            self._record_auto_turn(
                                session,
                                turn,
                                "abandoned" if turn_control.transport_abandoned() else "cancelled",
                                outcome=None,
                            )
                        raise
                if turn_control.halt_requested():
                    if self._auto_router is not None:
                        self._record_auto_turn(
                            session,
                            turn,
                            "abandoned" if turn_control.transport_abandoned() else "cancelled",
                            outcome=None,
                        )
                    turn_control.record_outcome(Settlement.CANCELLED)
                    return self._turn(
                        success_response(request.get("id"), {"stopReason": "cancelled"}),
                        turn_control,
                        ownership_slot,
                    )
                if refusal is not None:
                    if self._auto_router is not None:
                        self._record_auto_turn(session, turn, "refused", outcome=None, reason=refusal.code)
                    turn_control.record_outcome(Settlement.REJECTED)
                    text = refusal.user_message
                    if refusal.code == "GATEWAY_IDENTITY_UNCONFIRMED":
                        text = (
                            "The shared local Gateway could not be verified. Restore a compatible Gateway on the approved URL. "
                            "If a different program is using that port, free it or approve another Gateway URL, then send a new prompt. "
                            "No model request was sent for this prompt."
                        )
                    await self._emit_final_text(session_id=session_id, text=text, turn=turn)
                    return self._turn(
                        success_response(request.get("id"), {"stopReason": "end_turn"}),
                        turn_control,
                        ownership_slot,
                    )
            if attached_turn is not None and session.memory is not None:
                await self._prepare_memory(session, turn, attached_turn)
            elif session.memory is None and (self._memory_notice is not None or self._memory_factory is not None):
                await self._emit_index_line(session, turn, self._memory_notice or INDEX_NOT_REGISTERED_NOTICE)
            if self._memory_store_notice is not None:
                await self._emit_index_line(session, turn, self._memory_store_notice, about="store")
            if session.memory_pending or session.memory_backlog is not None:
                await self._emit_memory_notices(session, turn)
            if session.continuity is not None:
                await self._emit_brief(session, turn)
            if self._auto_router is not None:
                try:
                    routed = await self._route_auto_turn(
                        request_id=request.get("id"),
                        session=session,
                        conversation=conversation,
                        turn=turn,
                        prompt_blocks=prompt,
                        sanitized_user_prompt=admission.sanitized_user_prompt,
                        ownership_slot=ownership_slot,
                        borrowed_gateway=borrowed_gateway,
                    )
                except asyncio.CancelledError:
                    # Codex round 68: the server's teardown cancels this task mid-routing; the turn keeps its one record.
                    self._record_auto_turn(
                        session,
                        turn,
                        "abandoned" if turn.turn_control.transport_abandoned() else "cancelled",
                        outcome=None,
                        decision=turn.auto_decision,
                    )
                    raise
                if routed is not None:
                    return routed
            if admission.crosses_warning and conversation.note_warning_threshold_for_attempt(admission.projected_bytes):
                await self._emit_capacity_notice(
                    session_id=session_id, conversation=conversation, text=self._warning_text(), is_warning=True
                )
            if attached_turn is not None and attached_turn.strategy == "sliding_window" and captured_notice:
                await self._emit_sliding_notice(session, expected_revision=captured_revision)

            if attached_turn is None:
                planner_task, conversation_envelope = self._planner_inputs(
                    conversation, admission.sanitized_user_prompt, turn.execution_mode
                )
                planning_fields: _PlanningRequestFields = {
                    "run_id": run_id,
                    "session_id": session_id,
                    "task": planner_task,
                    "execution_mode": turn.execution_mode,
                    "workspace_root": session.cwd,
                    "conversation_envelope": conversation_envelope,
                    # #555: workspace files select from the decoded records, never the JSON envelope; only workspace assembly reads it
                    "workspace_selection": WorkspaceSelection(
                        prompt=admission.sanitized_user_prompt,
                        text=records_selection_text(admission.sanitized_user_prompt, conversation.records),
                    ),
                }
            else:
                stopped = await self._prepare_attached_context(
                    request_id=request.get("id"),
                    session=session,
                    conversation=conversation,
                    turn=turn,
                    attached_turn=attached_turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    ownership_slot=ownership_slot,
                    borrowed_gateway=borrowed_gateway,
                )
                if stopped is not None:
                    return stopped
                admitted = attached_turn.admitted
                assert admitted is not None
                planning_fields = {
                    "run_id": run_id,
                    "session_id": session_id,
                    "task": admitted.current_prompt,
                    "execution_mode": turn.execution_mode,
                    "workspace_root": session.cwd,
                    "conversation_envelope": admitted.conversation_envelope,
                    "selection_text": admitted.selection_text,
                    "context_digest": admitted.digest,
                }
                if session.memory_commands is not None:
                    # Plan 12.11 Task 4: served memory, then the brief this turn showed, go after the cache prefix and bind the
                    # plan's context digest. The brief's turn reuses the served set the brief listed, read once.
                    if turn.served_memory is None:
                        turn.served_memory, block = await self._serve_memory(session, turn)
                    else:
                        block = await self._render_served(session, turn.served_memory)
                    block = memory_serving.with_brief(block, turn.brief, sanitize=ConversationSanitizer(self._sanitizer_inputs).sanitize)
                    if block:
                        planning_fields["memory_context"] = block
                        planning_fields["context_digest"] = memory_serving.bind_digest(admitted.digest, block)
                if turn.dependencies is not None:
                    # Plan 12.17 Task 4: the automatic phase, for an explicit dependency question only (bounded by its own deadline)
                    preparing = asyncio.create_task(asyncio.to_thread(turn.dependencies.prepare, admitted.current_prompt))
                    while not preparing.done() and not turn.turn_control.halt_requested():  # a cancelled turn does not wait for it (#859)
                        await asyncio.wait({preparing}, timeout=0.1)
            if self._max_planning_turns is not None:
                planning_fields["max_planning_turns"] = self._max_planning_turns
            planning_request = AgentRunRequest(**planning_fields)
            loop = asyncio.get_running_loop()
            default_observer = self._runner._planning_progress_observer if hasattr(self._runner, "_planning_progress_observer") else None

            async def send_progress(event: PlanningProgressEvent, admitted: ProgressAdmission) -> None:
                await self._emit_planning_progress(session_id=session_id, event=event, turn=turn, admission=admitted)

            lane = ProgressLane(send_progress)
            progress = lane
            self._progress_lanes.add(lane)

            def _session_progress_observer(event: PlanningProgressEvent) -> None:
                if default_observer is not None:
                    default_observer(event)
                turn.planning_rounds = max(turn.planning_rounds or 0, event.settled_turn)
                turn.planning_reads.extend(event.read_byte_counts)
                lane.offer(event)

            gateway_failure_facts = GatewayFailureFacts() if ownership_slot is not None else None
            if ownership_slot is not None:
                ownership_slot.gateway_failure_facts = gateway_failure_facts
            try:
                planning_result = await self._in_worker(
                    session,
                    turn,
                    self._runner.run,
                    planning_request,
                    gateway_failure_owner=gateway_failure_facts,
                    **self._runner_runtime_kwargs(
                        gateway_failure_facts=gateway_failure_facts,
                        execution_mode=turn.execution_mode,
                        planning_progress_observer=_session_progress_observer,
                        session=session,
                        halt_requested=turn.turn_control.halt_requested,
                        operation_control=turn.turn_control,
                        context_packer=attached_turn,
                        stage_receipts=session.cost_settlement.record_attempt,
                        route_binder=turn.route_binder,
                        integrity_failure=session.cost_settlement.record_integrity_failure,
                        recovery_checkin=self._recovery_checkin_for(turn, loop) if self._interactive_recovery else None,
                        turn_model=turn.turn_model,
                        model_stops=self._model_stops,
                        recovery_escalation=(
                            self._recovery_escalation_for(turn, loop)
                            if self._interactive_recovery and turn.auto_decision is not None
                            else None
                        ),
                    ),
                )
            except asyncio.CancelledError:
                if gateway_failure_facts is not None:
                    gateway_failure_facts.discard()
                progress.cancel()
                raise
            finally:
                if turn.dependencies is not None:
                    turn.dependencies.cancel()  # planning is over: no dependency operation starts after this
                await progress.settle()
            turn.result_stop = planning_result.stop_reason
            await self._emit_history_notice(session, turn, planning_result)
            await self._emit_dependency_notice(turn, planning_result)
            self._apply_turn_cost(
                session,
                turn,
                planning_cost=planning_result.total_cost_usd,
                planning_complete=planning_result.cost_complete,
            )
            # region agent log
            acp_debug_log(
                location="spec.py:_handle_session_prompt:planning_done",
                message="planning completed",
                data=lambda: {
                    "run_id": run_id,
                    "status": planning_result.status.value,
                    "plan_hash": planning_result.plan_hash,
                    "read_tool_calls": sum(1 for call in planning_result.tool_calls if call.tool_name == "file_reader"),
                },
                hypothesis_id="H3",
            )
            # endregion
            if planning_result.status is not AgentRunStatus.AWAITING_APPROVAL:
                turn_control.record_outcome(Settlement(_conversation_outcome(planning_result).value))
            if attached_turn is not None and attached_turn.memory is not None:
                awaits = planning_result.status is AgentRunStatus.AWAITING_APPROVAL
                await self._emit_grounding(turn, attached_turn.memory, planning_result.output_text, plan=awaits)
            if turn.served_memory is not None:
                await self._emit_citation_check(turn, planning_result.output_text)
                if planning_result.status is AgentRunStatus.AWAITING_APPROVAL and planning_result.plan_hash:
                    turn.plan_citations = (
                        planning_result.plan_hash,
                        memory_serving.check_citations(planning_result.output_text or "", turn.served_memory).cited,
                    )
            if turn.execution_mode is ExecutionMode.CHAT:
                return await self._finish_chat_turn(
                    request_id=request.get("id"),
                    session_id=session_id,
                    conversation=conversation,
                    turn=turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    result=planning_result,
                    ownership_slot=ownership_slot,
                )
            if (
                attached_turn is not None
                and planning_result.status is AgentRunStatus.AWAITING_APPROVAL
                and not self._plan_record_fits(
                    conversation, turn_seq, admission.sanitized_user_prompt, planning_result.candidate_plan_text or ""
                )
            ):
                # Design spec 4.2: a plan the attached record cannot keep fails before approval or any
                # effect, and its exact failed outcome is kept instead of the plan.
                turn_control.record_outcome(Settlement.FAILED)
                await self._emit_final_text(session_id=session_id, text=CONTEXT_PLAN_TOO_LARGE_TEXT, turn=turn)
                await self._commit_turn(
                    conversation=conversation,
                    turn=turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    result=planning_result.model_copy(update={"candidate_plan_text": None}),
                    outcome=ConversationOutcome.FAILED,
                    completion_text=CONTEXT_PLAN_TOO_LARGE_TEXT,
                )
                return self._turn(
                    success_response(request_id=request.get("id"), result=_prompt_result("end_turn", planning_result, turn_control)),
                    turn_control,
                    ownership_slot,
                )
            await self._emit_result_updates(session_id=session_id, result=planning_result, planning=True, turn=turn)
            if turn.turn_control.halt_requested():
                await self._commit_turn(
                    conversation=conversation,
                    turn=turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    result=planning_result,
                    outcome=ConversationOutcome.CANCELLED,
                )
                return self._turn(
                    success_response(request_id=request.get("id"), result=_prompt_result("cancelled", planning_result, turn_control)),
                    turn_control,
                    ownership_slot,
                )
            if planning_result.status is not AgentRunStatus.AWAITING_APPROVAL:
                await self._emit_completion_message(session_id=session_id, result=planning_result, turn=turn)
                await self._commit_turn(
                    conversation=conversation,
                    turn=turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    result=planning_result,
                    outcome=_conversation_outcome(planning_result),
                )
                return self._turn(
                    success_response(
                        request_id=request.get("id"), result=_prompt_result(_stop_reason(planning_result), planning_result, turn_control)
                    ),
                    turn_control,
                    ownership_slot,
                )

            if not planning_result.plan_hash:
                await self._emit_completion_message(session_id=session_id, result=planning_result, turn=turn)
                await self._commit_turn(
                    conversation=conversation,
                    turn=turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    result=planning_result,
                    outcome=_conversation_outcome(planning_result),
                )
                return self._turn(
                    success_response(
                        request_id=request.get("id"), result=_prompt_result(_stop_reason(planning_result), planning_result, turn_control)
                    ),
                    turn_control,
                    ownership_slot,
                )

            permission_result = await self._request_permission(turn=turn, result=planning_result)
            # region agent log
            acp_debug_log(
                location="spec.py:_handle_session_prompt:permission_done",
                message="permission response received",
                data=lambda: {
                    "run_id": run_id,
                    "outcome": permission_result.get("outcome"),
                    "has_metadata": isinstance(permission_result.get("metadata"), dict),
                    "metadata_keys": sorted(permission_result["metadata"].keys())
                    if isinstance(permission_result.get("metadata"), dict)
                    else [],
                    "top_level_keys": sorted(permission_result.keys()),
                },
                hypothesis_id="GAP1",
            )
            # endregion
            binding = turn.permission_binding
            # Plan 12.17 (Codex CP2 4): a binding held for another run or session approves nothing; the plan is rejected unapplied
            foreign = (
                binding is not None
                and binding[3] is not None
                and (binding[4], binding[5]) != (planning_request.run_id, planning_request.session_id)
            )
            if attached_turn is not None:
                # The host's exact decision for this artifact, decided as the application below is (a foreign binding cancels).
                session.context_approvals[turn_seq] = (
                    approval_fact_from_permission(
                        turn_seq=turn_seq,
                        artifact_hash=planning_result.plan_hash,
                        permission_result=permission_result,
                        halted=turn.turn_control.halt_requested() or foreign,
                    ),
                )
            if turn.turn_control.halt_requested() or not _permission_approved(permission_result) or foreign:
                await self._commit_turn(
                    conversation=conversation,
                    turn=turn,
                    sanitized_user_prompt=admission.sanitized_user_prompt,
                    result=planning_result,
                    outcome=ConversationOutcome.CANCELLED if turn.turn_control.halt_requested() else ConversationOutcome.REJECTED,
                )
                return self._turn(
                    success_response(request_id=request.get("id"), result=_prompt_result("cancelled", planning_result, turn_control)),
                    turn_control,
                    ownership_slot,
                )

            if binding is not None and binding[3] is not None:
                # Plan 12.17 Task 4: the binding the host held for the permission call, never the pre-planning digest, with its own
                # plan hash (Codex CP2 4)
                approved_request = planning_request.model_copy(
                    update={
                        "context_digest": binding[0],
                        "approval": AgentApproval(
                            approved=True,
                            approval_id=new_approval_id(),
                            plan_hash=binding[2] or "",
                            record_version=binding[3],
                            dependency_receipt_id=binding[1],
                            destination_id=binding[6],
                        ),
                    }
                )
            else:
                approved_request = planning_request.model_copy(
                    update={
                        "approval": AgentApproval(
                            approved=True,
                            approval_id=new_approval_id(),
                            plan_hash=planning_result.plan_hash or "",
                        )
                    }
                )
            turn.approved_plan = (
                planning_result.plan_hash,
                approved_request.approval.approval_id or "",
            )  # Plan 12.16: the accepted approval
            approved_result = await self._in_worker(
                session,
                turn,
                self._runner.run,
                approved_request,
                **self._runner_runtime_kwargs(
                    execution_mode=turn.execution_mode,
                    session=session,
                    operation_control=turn.turn_control,
                    stage_receipts=session.cost_settlement.record_attempt,
                    route_binder=turn.route_binder,
                    integrity_failure=session.cost_settlement.record_integrity_failure,
                    # An escalated turn's application runs on the model and binder it moved to (#397).
                    turn_model=turn.turn_model,
                    model_stops=self._model_stops,
                ),
            )
            # region agent log
            acp_debug_log(
                location="spec.py:_handle_session_prompt:approved_done",
                message="approved execution completed",
                data=lambda: {
                    "run_id": run_id,
                    "status": approved_result.status.value,
                    "mutation_count": approved_result.mutation_count,
                    "tool_call_count": len(approved_result.tool_calls),
                    "tool_names": [call.tool_name for call in approved_result.tool_calls],
                },
                hypothesis_id="H7",
                run_id="post-fix",
            )
            # endregion
            turn.result_stop = approved_result.stop_reason
            turn_control.record_outcome(Settlement(_conversation_outcome(approved_result).value))
            await self._emit_result_updates(session_id=session_id, result=approved_result, planning=False, turn=turn)
            await self._emit_completion_message(session_id=session_id, result=approved_result, turn=turn, approved_run=True)
            await self._commit_turn(
                conversation=conversation,
                turn=turn,
                sanitized_user_prompt=admission.sanitized_user_prompt,
                result=approved_result,
                outcome=_conversation_outcome(approved_result),
            )
            return self._turn(
                success_response(
                    request_id=request.get("id"), result=_prompt_result(_stop_reason(approved_result), approved_result, turn_control)
                ),
                turn_control,
                ownership_slot,
            )
        except AcpOutboundError as exc:
            # region agent log
            acp_debug_log(
                location="spec.py:_handle_session_prompt:outbound_error",
                message="client rejected outbound ACP request",
                data=_outbound_error_payload(run_id, exc),
                hypothesis_id="H1",
                level=DiagnosticLevel.ERROR,
            )
            # endregion
            # A live exit still reports any threshold this turn crossed (Codex CP3 ruling R2).
            await self._emit_exit_cost_alerts(turn)
            return self._turn(
                outbound_error_response(request.get("id"), exc),
                turn_control,
                ownership_slot,
            )
        except Exception:
            # An exception after a paid attempt is still a live exit: its crossings are reported
            # once, in this turn, before the failure propagates as it always has (Codex CP3 ruling R2).
            await self._emit_exit_cost_alerts(turn)
            raise
        finally:
            try:
                if progress is not None:
                    await progress.drain()
            finally:
                if progress is not None:
                    self._progress_lanes.discard(progress)
                if idle is not None and not idle.marker_seen:
                    self.record_turn_commit(session_id, turn_seq, committed=False)
                # Every exit projects what this turn's receipts settled; the projection is idempotent and
                # later receipts keep updating it (Plan 12.2 Task 11; Codex CP3 ruling R2).
                self._apply_settled_cost(session, turn)
                # Plan 12.8: the turn's terminal state closes its coverage epoch once every worker has settled.
                session.cost_settlement.finalize_turn(turn.run_id)
                self._report_context_faults(turn)
                if turn.dependencies is not None:
                    turn.dependencies.cancel()  # a request task cancelled before planning skips planning's own (#859)
                self._capture_why(session, turn)
                # Recompute after any cancellation so settlement telemetry is exact even for a turn that
                # ends without a commit (Plan 12.2 Task 2). After transport teardown this is a no-op.
                turn.turn_control.refresh_effect_state()

    def _capture_why(self, session: AcpSpecSession, turn: AcpPromptTurn) -> None:
        """Plan 12.13: this terminal attempt's explanation replaces the last, whatever its outcome, from what it recorded."""
        attached = turn.attached
        memory = None if attached is None else attached.memory
        try:
            session.why = context_why.capture(
                run_id=turn.run_id,
                turn_seq=turn.turn_seq,
                outcome=turn.turn_control.settlement.value,
                stop=turn.result_stop,
                index="not configured" if session.memory is None else "not answering" if memory is None else "used",
                contexts=None if attached is None else attached.contexts(),
                dispatches=None
                if attached is None
                else [(item.tokens, item.capacity, item.planning_round, item.attempt) for item in attached.dispatch_readings()],
                preparations=None if attached is None else attached.preparations(),
                rounds=turn.planning_rounds,
                reads=turn.planning_reads if turn.planning_rounds is not None else None,
                limits=(PLANNING_OBSERVATION_MAX_BYTES, PLANNING_NEW_READ_MAX_BYTES),
                manifest=getattr(memory, "manifest", None),
                served=turn.served_memory or memory_serving.EMPTY,
                memory_read=turn.memory_read or ("not read" if session.memory_commands is not None else None),
                dependencies=None if turn.dependencies is None else turn.dependencies.why_facts(),
            )
        except Exception:  # noqa: BLE001 - an explanation never changes how a turn ends; a stale one must not stand in for it
            _LOG.warning("context explanation not recorded for this turn")
            session.why = None
        session.why_refused_after = False

    def _mcp_refusal(
        self,
        request: dict[str, Any],
        session_id: str,
        reason: str,
        ownership_slot: ResponseOwnershipSlot | None,
        *,
        named: JsonRpcError | None = None,
    ) -> ResponseEnvelope:
        """`named` is `client_mcp_setup_refusal`'s answer; only an allowlisted cause (one with data) is shown (#881)."""
        self._pre_run_refused(request, session_id, reason)
        code = MCP_REOPEN_REFUSED if reason == "mcp_reopen_refused" else REQUEST_CANCELLED
        message = "client MCP unavailable" if code == MCP_REOPEN_REFUSED else "session unavailable"
        data = {"reason": reason}
        if named is not None and named.data is not None:
            message = named.message
            data["cause"] = named.data["reason"]
        return self._non_turn(
            error_response(
                request.get("id"),
                JsonRpcError(code=code, message=message, data=data),
            ),
            ownership_slot,
        )

    async def _refuse_prompt(
        self,
        *,
        request_id: str | int | None,
        session_id: str,
        conversation: ConversationState,
        reason: str,
        ownership_slot: ResponseOwnershipSlot | None,
    ) -> NonTurnResponseEnvelope:
        del conversation
        refused = self._sessions.get(session_id)
        if refused is not None:  # Plan 12.13: `/why` then says its snapshot is still the earlier turn's
            refused.why_refused_after = True
        # The fixed refusal reason persists (Codex round 13 finding 2): the operator line, the trace and the always-on
        # telemetry record, each contained on its own (correction plan v4, C7); never the prompt.
        known = reason if reason in PROMPT_REFUSAL_REASONS else "unrecognized"
        _operator_line(f"optimus.acp: prompt refused session_id={host_session_id(session_id) or 'none'} reason={known}")
        log_prompt_refusal(session_id=session_id, request_id=request_id, reason=reason, telemetry=self._failure_telemetry)
        full = reason in {"cap", "cap_closed", "reservation"}
        message = (
            CONTEXT_RESERVATION_TEXT
            if reason == "reservation"
            else ATTACHED_STORAGE_REFUSAL_TEXT
            if full and self._storage_labelled
            else CAPACITY_REFUSAL_TEXT
            if full
            else "A workspace reference may be masked like an email address, or the workspace could not be checked. Check the workspace and retry."
            if reason == "masked_workspace_reference"
            else "Conversation delivery is indeterminate; this prompt was refused."
            if reason == "delivery_indeterminate"
            else "This prompt was refused."
        )
        # Best-effort explanatory notice; refusal RPC response still returns on notify failure.
        with contextlib.suppress(Exception):
            await self._outbound.notify(
                "session/update",
                build_agent_message_chunk_notification(session_id=session_id, text=message),
            )
        # A full conversation ends the turn normally rather than as a "refusal": Zed hides a refused
        # turn's text behind a generic content-policy banner, and the user must see "start a new
        # thread" (sandbox Zed live check, 2026-09-29). The conversation disposition, not the stop
        # reason, records that capacity refused it.
        return self._non_turn(
            success_response(
                request_id=request_id, result={"stopReason": "end_turn" if full or reason == "masked_workspace_reference" else "refusal"}
            ),
            ownership_slot,
        )

    async def _route_auto_turn(
        self,
        *,
        request_id: str | int | None,
        session: AcpSpecSession,
        conversation: ConversationState,
        turn: AcpPromptTurn,
        prompt_blocks: list[Any],
        sanitized_user_prompt: str,
        ownership_slot: ResponseOwnershipSlot | None,
        borrowed_gateway: bool,
    ) -> TurnResponseEnvelope | None:
        """Plan 12.4 Tasks 4-5: classify this Auto turn with H in its worker, resolve its model, bind that model's route
        and context limits for the whole turn, then show its notice. Every admitted Auto turn leaves exactly one routing
        record. Returns the turn's response when it stops here, or None to dispatch."""
        from optimus.acp.auto_composition import (
            AutoTurnRefused,
            ClassificationAccountingError,
            ClassifierCall,
            ClassifierHalted,
            ClassifierOutcome,
        )
        from optimus.agent.auto_contract import build_classifier_input

        router = self._auto_router
        assert router is not None
        # Frozen before the first await: the prompt, the turn's captured mode, the last committed routed tier, and the
        # turn's own receipt sink and control for the classifier's call.
        contract = build_classifier_input(
            sanitized_user_prompt,
            mode=turn.execution_mode.value,
            attachments=_attachments_from_content_blocks(prompt_blocks),
            previous_tier=session.auto_routes[max(session.auto_routes)].tier if session.auto_routes else None,
        )
        call = ClassifierCall(
            session_id=turn.session_id,
            turn_seq=turn.turn_seq,
            run_id=turn.run_id,
            record_receipt=session.cost_settlement.record_attempt,
            integrity_failure=session.cost_settlement.record_integrity_failure,
            operation_control=turn.turn_control,
        )
        outcome: ClassifierOutcome | None
        try:
            outcome = await self._in_worker(session, turn, router.classify, contract, call)
        except ClassifierHalted:
            outcome = None  # the dispatch lease was refused: a cancel or teardown, handled below
        except ClassificationAccountingError, AttemptIntegrityError:
            # Accounting failures never enter the classifier-failure rule (Codex round 67).
            return await self._refuse_auto_turn(
                request_id=request_id,
                session=session,
                turn=turn,
                reason="ACCOUNTING_INTEGRITY",
                outcome=None,
                ownership_slot=ownership_slot,
            )
        except AutoTurnRefused as exc:
            return await self._refuse_auto_turn(
                request_id=request_id, session=session, turn=turn, reason=exc.code, outcome=None, ownership_slot=ownership_slot
            )
        except Exception:  # noqa: BLE001 - a failure the backend did not map takes the failure rule (v9 Design 4)
            outcome = ClassifierOutcome(tier=None, confidence_band="none", failure_kind="error")
        if turn.turn_control.transport_abandoned():
            # Finalization and late-cost handling run as for any turn; no answer call and no new notice start.
            self._record_auto_turn(session, turn, "abandoned", outcome=outcome)
            return self._turn(
                success_response(request_id=request_id, result={"stopReason": "cancelled"}), turn.turn_control, ownership_slot
            )
        if outcome is None or turn.turn_control.halt_requested():
            self._record_auto_turn(session, turn, "cancelled", outcome=outcome)
            await self._commit_turn(
                conversation=conversation,
                turn=turn,
                sanitized_user_prompt=sanitized_user_prompt,
                result=_context_stop_result(turn, _CONTEXT_CANCELLED_TEXT),
                outcome=ConversationOutcome.CANCELLED,
                completion_text=_CONTEXT_CANCELLED_TEXT,
            )
            return self._turn(
                success_response(request_id=request_id, result={"stopReason": "cancelled"}), turn.turn_control, ownership_slot
            )
        if (
            borrowed_gateway
            and outcome.failure_kind == "timeout"
            and any(
                receipt.stage == "classification" and receipt.reported_cost_usd is None
                for receipt in session.cost_settlement.receipts(turn.run_id)
            )
        ):
            # A lost reply may already have incurred a charge. An Auto fallback must not send another request.
            return await self._refuse_auto_turn(
                request_id=request_id,
                session=session,
                turn=turn,
                reason="BORROWED_GATEWAY_COST_UNKNOWN",
                outcome=outcome,
                ownership_slot=ownership_slot,
            )
        try:
            decision = router.resolve(outcome)
        except AutoTurnRefused as exc:
            return await self._refuse_auto_turn(
                request_id=request_id, session=session, turn=turn, reason=exc.code, outcome=outcome, ownership_slot=ownership_slot
            )
        if decision.failure_kind is not None:
            log_auto_route(run_id=turn.run_id, outcome="failure_rule", reason=decision.failure_kind, telemetry=self._failure_telemetry)
        turn.route_binder = router.route_policy(decision).capture(
            session_id=turn.session_id,
            turn_seq=turn.turn_seq,
            deliver_notice=self._blocking_notice(turn.session_id, asyncio.get_running_loop()),
        )
        if turn.attached is not None:
            turn.attached.bind_attachment(router.attachments[decision.model_id])
        turn.auto_decision = decision
        delivered = await self._emit_auto_notice(turn, decision)
        self._record_auto_turn(session, turn, "routed", outcome=outcome, decision=decision, notice_delivered=delivered)
        return None

    async def _refuse_auto_turn(
        self,
        *,
        request_id: str | int | None,
        session: AcpSpecSession,
        turn: AcpPromptTurn,
        reason: str,
        outcome: Any,
        ownership_slot: ResponseOwnershipSlot | None,
    ) -> TurnResponseEnvelope:
        """An Auto turn refused recoverably before any answer call. Nothing is committed, so the thread stays open; any
        classifier cost already recorded still counts."""
        log_auto_route(run_id=turn.run_id, outcome="refused", reason=reason, telemetry=self._failure_telemetry)
        self._record_auto_turn(session, turn, "refused", outcome=outcome, reason=reason)
        _operator_line(
            f"optimus.acp: auto turn refused session_id={host_session_id(turn.session_id) or 'none'} turn_seq={turn.turn_seq} reason={reason}"
        )
        if not turn.turn_control.transport_abandoned():
            await self._emit_final_text(session_id=turn.session_id, text=_AUTO_REFUSAL_TEXT[reason], turn=turn)
            await self._emit_cost_alerts(turn)
        return self._turn(success_response(request_id=request_id, result={"stopReason": "end_turn"}), turn.turn_control, ownership_slot)

    def _index_tool_cards(self, session_id: str, loop: asyncio.AbstractEventLoop) -> Callable[[str, str, str, str, str], None]:
        """Live ACP cards for index tools, sent from the worker thread as each one starts and ends, under the id its telemetry carries.
        Cards are informational, so an undelivered one never stops the tool."""

        def card(call_id: str, phase: str, tool: str, argument: str, summary: str) -> None:
            title = _shown(f"{tool} {argument[:80]}")  # the argument is the model's (#591)
            if phase == "started":
                payload = build_tool_call_notification(
                    session_id=session_id,
                    tool_call_id=call_id,
                    title=title,
                    summary="running",
                    kind=tool_kind_for_name(f"index_{tool.lower()}"),
                    status="in_progress",
                )
            else:
                payload = build_tool_call_update_notification(
                    session_id=session_id, tool_call_id=call_id, title=title, summary=_shown(summary), status=phase
                )
            future = asyncio.run_coroutine_threadsafe(self._outbound.notify("session/update", payload), loop)
            future.add_done_callback(lambda done: None if done.cancelled() else done.exception())

        return card

    def _buffer_reader(self, session_id: str, loop: asyncio.AbstractEventLoop, halted: Callable[[], bool]) -> Callable[[str], str | None]:
        """The editor's current text of one file, asked from the turn's worker thread. Whatever goes wrong, the turn sees the file on disk,
        and a cancel ends the wait at once. Cancelling the request removes it, so a late reply finds nothing."""

        def read(path: str) -> str | None:
            future = asyncio.run_coroutine_threadsafe(
                self._outbound.request("fs/read_text_file", {"sessionId": session_id, "path": path}), loop
            )
            deadline = monotonic() + BUFFER_READ_SECONDS
            while True:
                try:
                    reply = future.result(_BUFFER_POLL_SECONDS)
                    break
                except TimeoutError:
                    if halted() or monotonic() >= deadline:
                        future.cancel()
                        return None
                except Exception:  # noqa: BLE001 - a refusal or an absent file means disk
                    future.cancel()
                    return None
            content = reply.get("content") if isinstance(reply, dict) else None
            return content if isinstance(content, str) else None

        return read

    async def _prepare_memory(self, session: AcpSpecSession, turn: AcpPromptTurn, attached_turn: AttachedTurn) -> None:
        """What a person's turn waits for from the index, and where it stands, bounded. Past the limit the turn goes on with today's context. A
        blocked call cannot be interrupted, so it keeps its own thread, its late result is dropped, and its session starts no other until it ends."""
        probe = None
        if session.memory_probe is None or session.memory_probe.done():
            memory, cancelled = session.memory, turn.turn_control.halt_requested

            def prepare() -> tuple[Any, str]:
                prepared = memory.turn(cancelled=cancelled)
                return prepared, prepared.status()

            probe = session.memory_probe = _in_own_thread(prepare)
            await asyncio.wait({probe}, timeout=MEMORY_PREPARE_SECONDS)
        if probe is None or not probe.done() or probe.exception() is not None:
            cause = "a call is still out" if probe is None else "past the limit" if not probe.done() else type(probe.exception()).__name__
            _LOG.warning("context index: this turn goes on without it: %s", cause)
            await self._emit_index_line(session, turn, INDEX_NOT_ANSWERING_NOTICE)
            return
        prepared, status = probe.result()
        attached_turn.memory = prepared
        if self._dependency_service is not None and turn.execution_mode in (ExecutionMode.CHAT, ExecutionMode.AGENT):
            # Plan 12.17 Task 4: indexed Chat and Agent only; Plan mode denies the surface, an unindexed turn never gets here
            turn.dependencies = prepared.dependencies = self._dependency_service.turn(session_id=turn.session_id, mode=turn.execution_mode)
        prepared.on_tool = self._index_tool_cards(turn.session_id, asyncio.get_running_loop())
        if self._client_reads_files:
            prepared.read_buffer = self._buffer_reader(turn.session_id, asyncio.get_running_loop(), turn.turn_control.halt_requested)
        await self._emit_index_line(session, turn, status)

    async def _emit_index_line(self, session: AcpSpecSession, turn: AcpPromptTurn, status: str, *, about: str = "index") -> None:
        state = re.sub(r"\d+", "", status)  # newer counts are the same state; "nothing published" and "N of M" are not
        if state == session.memory_state_shown.get(about) or turn.turn_control.transport_abandoned():
            return
        session.memory_state_shown[about] = state
        try:
            await self._outbound.notify(
                "session/update", build_agent_message_chunk_notification(session_id=turn.session_id, text=status), require_flushed=True
            )
        except Exception:  # noqa: BLE001 - informational, like the Auto line
            return

    async def _serve_memory(self, session: AcpSpecSession, turn: AcpPromptTurn) -> tuple[Any, str]:
        """The project's servable memory for this turn, read now from the store's confirmed view and rendered as untrusted data.
        An outage or a slow store serves none: memory degrades on its own and never stops the turn. The trace records which (#514)."""
        commands = session.memory_commands

        def read() -> tuple[Any, str]:  # rendering looks at workspace files (#525), so it runs here, under the same bound
            served = commands.served()
            return served, memory_serving.render(served, sanitize=commands.sanitize)

        try:
            served, block = await asyncio.wait_for(asyncio.to_thread(read), timeout=MEMORY_SERVE_SECONDS)
        except TimeoutError:
            log_memory_served(run_id=turn.run_id, source="turn", outcome="timeout")
            turn.memory_read = "timeout"
            return memory_serving.EMPTY, ""
        except Exception:  # noqa: BLE001 - no memory this turn; the turn goes on as it would without a store
            log_memory_served(run_id=turn.run_id, source="turn", outcome="error")
            turn.memory_read = "error"
            return memory_serving.EMPTY, ""
        log_memory_served(run_id=turn.run_id, source="turn", outcome="served", served=served)
        turn.memory_read = "served"
        return served, block

    async def _render_served(self, session: AcpSpecSession, served: Any) -> str:
        """The served set a brief listed, rendered as `_serve_memory` renders one: on a thread, under the same bound. Past the
        bound, or on a failure, it is rendered by the session sanitizer alone, which looks at no file, so a long file name is
        then masked as it was before #525."""
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(memory_serving.render, served, sanitize=session.memory_commands.sanitize), timeout=MEMORY_SERVE_SECONDS
            )
        except Exception:  # noqa: BLE001 - the items are still served, without the workspace's file names
            return memory_serving.render(served, sanitize=ConversationSanitizer(self._sanitizer_inputs).sanitize)

    async def _emit_citation_check(self, turn: AcpPromptTurn, text: str) -> None:
        """A host card when the answer cites memory it was not served, or an old version: such citations are unsupported. It
        reports; it changes nothing, and nothing the answer adds can extend what was served."""
        note = memory_serving.citation_note(memory_serving.check_citations(text or "", turn.served_memory))
        if note is None or turn.turn_control.transport_abandoned():
            return
        with contextlib.suppress(Exception):  # informational
            await self._outbound.notify(
                "session/update",
                build_tool_call_notification(
                    session_id=turn.session_id,
                    tool_call_id=f"{memory_notices.CARD_PREFIX}citations-{turn.run_id}",
                    title="Unsupported memory citations",
                    summary=note,
                    kind="other",
                    status="failed",
                ),
            )

    async def _emit_brief(self, session: AcpSpecSession, turn: AcpPromptTurn) -> None:
        """Plan 12.11 Task 4 (P5-b): the welcome-back brief at this session's first response, when the project was left at least
        seven days ago. Once per session; an unreadable store shows none (`/welcome` asks again). The brief lists the turn's
        checked served set, and the turn's planning and answer requests carry both (plan v5: the brief is assembled after the
        cache prefix)."""
        served: list[Any] = []

        def serve() -> Any:
            served.append(session.memory_commands.served())
            return served[0]

        try:
            text = await asyncio.wait_for(asyncio.to_thread(session.continuity.first_response_brief, serve), timeout=MEMORY_SERVE_SECONDS)
        except Exception:  # noqa: BLE001 - informational
            return
        if text is None or turn.turn_control.transport_abandoned():
            return
        turn.served_memory, turn.brief, turn.memory_read = served[0], text, "served"
        log_memory_served(run_id=turn.run_id, source="brief", outcome="served", served=served[0])
        with contextlib.suppress(Exception):
            await self._outbound.notify(
                "session/update", build_agent_message_chunk_notification(session_id=turn.session_id, text=text), require_flushed=True
            )

    def _checkpoint_turn(
        self, turn: AcpPromptTurn, sanitized_user_prompt: str, result: AgentRunResult, outcome: ConversationOutcome
    ) -> None:
        """Plan 12.11 Task 4: the settled turn's continuation checkpoint, written on a thread of its own so the turn never
        waits on the store. References only; the prompt only decides whether the turn sets the objective."""
        session = self._sessions.get(turn.session_id)
        if session is None or session.continuity is None:
            return
        continuity = session.continuity
        plan_hash = result.plan_hash or ""
        settled = Settled(
            sequence=max(1, int(turn.turn_seq)),
            run_id=turn.run_id,
            outcome=str(outcome.value).lower(),
            prompt=sanitized_user_prompt,
            plan_hash=plan_hash if re.fullmatch(r"[0-9a-f]{64}", plan_hash) else "",
            verification=tuple(item.ref for item in evidence_from(turn.run_id, result.tool_calls) if item.kind == "verification"),
            # #598: never pending. A turn commits only after its final text, and no turn with an open approval request has one.
            responded=result.stop_reason in ("PLANNING_MODEL_REFUSED", PLANNING_ANSWERED),
            episode=_episode_facts(turn, result, str(outcome.value).lower(), Path(session.cwd)),
        )
        continuity.submit(settled)  # one ordered writer per session, off the turn's path

    async def _emit_memory_notices(self, session: AcpSpecSession, turn: AcpPromptTurn) -> None:
        """Plan 12.11 Task 4: a host card for each change extraction confirmed or left uncertain since the last turn, with the
        store's own words (an agent lesson's title). D9 keeps every automatic user change off, and an off record never gets
        a card: nothing here asks the user to approve anything. Informational: a card that cannot be sent waits for the next
        turn; `/memory` always lists what the store holds. The card's id is the event's, so a resend replaces, never repeats."""
        commands, backlog = session.memory_commands, session.memory_backlog
        due: list[Any] = list(session.memory_pending)
        imported: set[str] = set()  # event ids of an import's commits: their replayed cards say "Imported"
        if backlog is not None:  # what any session of the project left undelivered, durably (Codex CP3 review 1, finding 6)
            with contextlib.suppress(Exception):
                records, acked = await asyncio.to_thread(
                    lambda: (backlog.pending(), backlog.acknowledged([notice.event_id for notice in due]))
                )
                for notice in [notice for notice in due if notice.event_id in acked]:  # another session delivered it (#643)
                    due.remove(notice)
                    with contextlib.suppress(ValueError):
                        session.memory_pending.remove(notice)
                known = {notice.event_id for notice in due}
                for record in records:  # one by one: a malformed record is skipped alone
                    notice = _notice_of(record)
                    if notice is None or notice.event_id in known:
                        continue
                    known.add(notice.event_id)
                    due.append(notice)
                    if record.get("imported") is True:
                        imported.add(notice.event_id)
        for notice in due:
            if turn.turn_control.transport_abandoned():
                return
            label = "" if commands is None else await asyncio.to_thread(commands.label, notice.item)
            try:
                await self._outbound.notify(
                    "session/update",
                    memory_notices.card(turn.session_id, notice, label, imported=notice.event_id in imported),
                    require_flushed=True,
                )
            except Exception:  # noqa: BLE001 - informational; it stays pending for the next turn
                return
            with contextlib.suppress(ValueError):
                session.memory_pending.remove(notice)
            if backlog is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(backlog.remove, [notice.event_id])

    async def _emit_grounding(self, turn: AcpPromptTurn, memory: Any, text: str, *, plan: bool = False) -> None:
        """A card naming what the reply cited that the inspected scope does not hold. It reports; it decides nothing, and it never fails a turn."""
        try:
            note = (await asyncio.to_thread(memory.ground, text, plan=plan)).note()
            if note is None or turn.turn_control.transport_abandoned():
                return
            await self._outbound.notify(
                "session/update",
                build_tool_call_notification(
                    session_id=turn.session_id,
                    tool_call_id=new_tool_call_id(),
                    title="grounding_check",
                    summary=_shown(note),
                    kind=tool_kind_for_name("grounding_check"),
                ),
            )
        except Exception:  # noqa: BLE001 - see above
            return

    async def _emit_history_notice(self, session: AcpSpecSession, turn: AcpPromptTurn, result: AgentRunResult) -> None:
        """#555: the person's one sentence that files earlier messages named were left out, once per session and never for a run
        that failed or was stopped. Never stored in the conversation, so it never selects anything; it names no file."""
        if (
            not result.history_dropped
            or session.history_told
            or result.status in (AgentRunStatus.FAILED, AgentRunStatus.TERMINATED)
            or turn.turn_control.transport_abandoned()
        ):
            return
        try:
            await self._outbound.notify(
                "session/update",
                build_agent_message_chunk_notification(
                    session_id=turn.session_id, text=history_notice_text(result.history_dropped, why=turn.attached is not None)
                ),
                require_flushed=True,
            )
        except Exception:  # noqa: BLE001 - informational: an undelivered sentence is told on a later turn
            return
        session.history_told = True

    async def _emit_dependency_notice(self, turn: AcpPromptTurn, result: AgentRunResult) -> None:
        """Plan 12.17 Task 4: an Agent plan made on dependency evidence is followed by the host's fixed labels, observation dates and
        advisory coverage, whatever its prose says. Chat carries the same lines in its answer."""
        if (
            turn.dependencies is None
            or turn.execution_mode is not ExecutionMode.AGENT
            or result.status not in (AgentRunStatus.AWAITING_APPROVAL, AgentRunStatus.COMPLETED)
            or turn.turn_control.transport_abandoned()
        ):
            return
        lines = turn.dependencies.notices()
        if not lines:
            return
        try:
            await self._outbound.notify(
                "session/update",
                build_agent_message_chunk_notification(session_id=turn.session_id, text="\n".join(lines)),
                require_flushed=True,
            )
        except Exception:  # noqa: BLE001 - informational: /why keeps what was sent
            return

    async def _emit_auto_notice(self, turn: AcpPromptTurn, decision: AutoDecision) -> bool:
        """The turn's one Auto line (Plan 12.4 Task 5): live-only, never stored in the canonical history. True only once
        its send is confirmed flushed. It is informational, so an unconfirmed notice never stops the turn."""
        from optimus.acp.auto_composition import notice_text

        if turn.turn_control.transport_abandoned():
            return False
        payload = build_agent_message_chunk_notification(session_id=turn.session_id, text=notice_text(decision))
        try:
            await self._outbound.notify("session/update", payload, require_flushed=True)
        except Exception:  # noqa: BLE001 - recorded as undelivered; never fails the turn
            return False
        return True

    def _record_auto_turn(
        self,
        session: AcpSpecSession,
        turn: AcpPromptTurn,
        disposition: Literal["routed", "refused", "cancelled", "abandoned"],
        *,
        outcome: Any,
        decision: AutoDecision | None = None,
        reason: str | None = None,
        notice_delivered: bool = False,
    ) -> None:
        """The admitted Auto turn's one routing record (Plan 12.4 Task 5), through the harness's event sink. Contained: a
        telemetry failure never fails the turn. The classifier attempt's outcome is read from the turn's own receipts."""
        from datetime import UTC, datetime

        from optimus.acp.auto_composition import routing_record
        from optimus.telemetry.events import TelemetryEvent

        if turn.auto_recorded:
            return
        turn.auto_recorded = True
        sink = self._settlement_sink
        if sink is None:
            return
        attempts = [r.outcome for r in session.cost_settlement.receipts(turn.run_id) if r.stage == "classification"]
        record = routing_record(
            disposition,
            outcome=outcome,
            decision=decision,
            reason=reason,
            classifier_attempt=attempts[-1] if attempts else None,
            notice_delivered=notice_delivered,
        )
        with contextlib.suppress(Exception):
            sink(
                TelemetryEvent.auto_routing(
                    run_id=turn.run_id,
                    session_id=turn.session_id,
                    request_id=f"{turn.run_id}:auto-routing",
                    occurred_at=datetime.now(tz=UTC),
                    record=record,
                )
            )

    async def _prepare_attached_context(
        self,
        *,
        request_id: str | int | None,
        session: AcpSpecSession,
        conversation: ConversationState,
        turn: AcpPromptTurn,
        attached_turn: AttachedTurn,
        sanitized_user_prompt: str,
        ownership_slot: ResponseOwnershipSlot | None,
        borrowed_gateway: bool,
    ) -> TurnResponseEnvelope | None:
        """Prepare an attached turn's view off the event loop (Plan 12.2 Task 9; design spec 8).

        Returns the turn's response when it stops here, or None to dispatch. A cancelled turn sends
        and publishes nothing and is committed as cancelled. An unavailable engine whose full history
        is over the floor is refused with zero planning/answer calls and no commit: the thread stays
        OPEN and the next turn tries again. Every maintenance attempt was already recorded.
        """
        outcome = await self._in_worker(session, turn, attached_turn.prepare)
        self._report_context_faults(turn, outcome=outcome.kind)
        halted = turn.turn_control.halt_requested()
        if outcome.kind in {"cancelled", "unavailable"} or halted:
            # No planning or answer call follows; any summaries already paid for still count.
            self._apply_settled_cost(session, turn)
        strategy = _STRATEGY_LABELS[attached_turn.strategy]  # captured; a setter during maintenance never changes it
        if outcome.kind == "cancelled" or halted:
            await self._commit_turn(
                conversation=conversation,
                turn=turn,
                sanitized_user_prompt=sanitized_user_prompt,
                result=_context_stop_result(turn, _CONTEXT_CANCELLED_TEXT),
                outcome=ConversationOutcome.CANCELLED,
                completion_text=_CONTEXT_CANCELLED_TEXT,
            )
            return self._turn(
                success_response(request_id=request_id, result={"stopReason": "cancelled"}), turn.turn_control, ownership_slot
            )
        if outcome.kind == "unavailable":
            await self._emit_final_text(
                session_id=turn.session_id,
                text=context_unavailable_text(outcome.reason, strategy, route_stopped=outcome.route_stopped),
                turn=turn,
            )
            await self._emit_cost_alerts(turn)
            return self._turn(success_response(request_id=request_id, result={"stopReason": "end_turn"}), turn.turn_control, ownership_slot)
        if (
            borrowed_gateway
            and outcome.kind == "fallback"
            and any(
                receipt.stage == "summarization" and receipt.outcome == "uncertain" and receipt.http_status in {None, 0}
                for receipt in session.cost_settlement.receipts(turn.run_id)
            )
        ):
            self._apply_settled_cost(session, turn)
            await self._emit_final_text(
                session_id=turn.session_id,
                text=(
                    "The turn ended before an answer request because the summary request's cost is unknown. "
                    "Restore a compatible Gateway on the approved URL, then send a new prompt."
                ),
                turn=turn,
            )
            await self._emit_cost_alerts(turn)
            return self._turn(success_response(request_id=request_id, result={"stopReason": "end_turn"}), turn.turn_control, ownership_slot)
        checkpoint = attached_turn.checkpoint_to_publish(current_generation=conversation.generation, cancelled=halted)
        if checkpoint is not None:
            session.context_checkpoint = checkpoint
            if session.memory_extractor is not None:
                # Plan 12.11 compaction: the covered turns' raw user text is extracted at this turn's user slot, never the summary.
                with contextlib.suppress(Exception):
                    session.memory_extractor.covered(attached_turn.covered_user_blocks(checkpoint), "project")
        if outcome.kind == "fallback":
            # Live-only and best-effort, before any dispatch; never stored in the canonical history.
            with contextlib.suppress(Exception):
                await self._outbound.notify(
                    "session/update",
                    build_agent_message_chunk_notification(
                        session_id=turn.session_id, text=CONTEXT_FALLBACK_TEXT.format(strategy=strategy)
                    ),
                )
        return None

    @property
    def _storage_labelled(self) -> bool:
        """Whether this adapter's conversation limit is storage, not the model's context: attached, or
        absent under a trusted route policy whose requests the Gateway guards (release supplement V1)."""
        return self._context_attachment is not None or self._bound_routes

    @property
    def _bound_routes(self) -> bool:
        """Whether every planning/answer request is bound to a trusted route: one policy, or Auto's per-turn ones."""
        return self._route_policy is not None or self._auto_router is not None

    def _warning_text(self) -> str:
        if self._context_attachment is not None:
            return ATTACHED_STORAGE_WARNING_TEXT
        return ABSENT_STORAGE_WARNING_TEXT if self._bound_routes else CAPACITY_WARNING_TEXT

    async def _emit_sliding_notice(self, session: AcpSpecSession, *, expected_revision: int | None = None) -> None:
        """The first admitted turn after a switch to sliding says so, once (design spec 10).

        Live-only and best-effort: only a confirmed flush clears the obligation, so a failed or
        ambiguous send is tried again on the next admitted sliding turn; it never fails this turn."""
        revision = session.config_publication.revision if expected_revision is None else expected_revision
        payload = build_agent_message_chunk_notification(session_id=session.session_id, text=SLIDING_ACTIVE_TEXT)
        try:
            await self._outbound.notify("session/update", payload, require_flushed=True)
        except Exception:  # noqa: BLE001 - a notice failure never fails the turn
            return
        if session.config_publication.revision == revision:
            session.sliding_notice_pending = False

    def _blocking_notice(self, session_id: str, loop: asyncio.AbstractEventLoop) -> Any:
        """A notice channel for work off the event loop: delivers `text` to this session and returns
        True only once the send is confirmed as flushed, within a finite wait."""

        def deliver(text: str) -> bool:
            payload = build_agent_message_chunk_notification(session_id=session_id, text=text)
            future = asyncio.run_coroutine_threadsafe(self._outbound.notify("session/update", payload, require_flushed=True), loop)
            try:
                future.result(timeout=_NOTICE_FLUSH_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001 - unconfirmed: nothing that needs the notice is sent
                future.cancel()
                return False
            return True

        return deliver

    @staticmethod
    def _plan_record_fits(conversation: ConversationState, turn_seq: int, sanitized_user_prompt: str, plan_text: str) -> bool:
        """Whether this turn's record can keep its plan and still commit a result within the attached
        source limit: the reply is bounded at commit, the plan and facts never are."""
        assert isinstance(conversation, AttachedConversationState)
        return conversation.plan_fits(
            turn_seq,
            sanitized_user_prompt=sanitized_user_prompt,
            sanitized_plan_text=conversation.sanitize_text(plan_text) if plan_text else "",
        )

    async def _finish_chat_turn(
        self,
        *,
        request_id: str | int | None,
        session_id: str,
        conversation: ConversationState,
        turn: AcpPromptTurn,
        sanitized_user_prompt: str,
        result: AgentRunResult,
        ownership_slot: ResponseOwnershipSlot | None,
    ) -> TurnResponseEnvelope:
        """Plan 12.1: settle a Chat turn. It never sends a plan card or asks for permission.

        A nonblank completed answer is the turn's final text. Any terminal
        failure shows the runner's corrective text, records a non-success
        outcome and ends the turn normally (``end_turn``) rather than with
        ``refusal``; a cancelled turn returns ``cancelled``.
        """
        if turn.turn_control.halt_requested():
            await self._commit_turn(
                conversation=conversation,
                turn=turn,
                sanitized_user_prompt=sanitized_user_prompt,
                result=result,
                outcome=ConversationOutcome.CANCELLED,
                completion_text=_CHAT_CANCELLED_TEXT,
            )
            return self._turn(
                success_response(request_id=request_id, result=_prompt_result("cancelled", result, turn.turn_control)),
                turn.turn_control,
                ownership_slot,
            )
        answer = _chat_answer_text(result)
        if answer:
            text, outcome = answer, ConversationOutcome.COMPLETED
        else:
            text = result.output_text.strip() or _CHAT_FAILURE_FALLBACK_TEXT
            outcome = _conversation_outcome(result)
            if outcome is ConversationOutcome.COMPLETED:
                outcome = ConversationOutcome.FAILED
        turn.turn_control.record_outcome(Settlement(outcome.value))
        shown = _shown(text) if not answer and result.stop_reason in _VISIBLE_WORKSPACE_CONTEXT_FAILURES else text  # #688
        await self._emit_final_text(session_id=session_id, text=shown, turn=turn)
        await self._commit_turn(
            conversation=conversation,
            turn=turn,
            sanitized_user_prompt=sanitized_user_prompt,
            result=result,
            outcome=outcome,
            completion_text=text,
        )
        return self._turn(
            success_response(request_id=request_id, result=_prompt_result("end_turn", result, turn.turn_control)),
            turn.turn_control,
            ownership_slot,
        )

    async def _send_terminal(self, turn: AcpPromptTurn, message_id: str, payload: dict[str, Any]) -> None:
        lease = turn.turn_control.start_terminal_message(message_id)
        if not lease.granted:
            return
        assert lease.send_key is not None
        submission = ProgressSubmission(turn.turn_control, lease.send_key, ProgressAdmission(), AdmissionClass.REQUIRED)
        token = progress_submission.set(submission)
        try:
            await self._outbound.notify("session/update", payload, require_flushed=True)
        finally:
            progress_submission.reset(token)

    async def _emit_final_text(self, *, session_id: str, text: str, turn: AcpPromptTurn) -> None:
        turn.turn_control.seal_final_delivery()
        turn.turn_control.declare_terminal_messages(("final_text",))
        await self._send_terminal(turn, "final_text", build_agent_message_chunk_notification(session_id=session_id, text=text))

    def _submit_memory(self, turn: AcpPromptTurn, sanitized_user_prompt: str, result: AgentRunResult, completion: str) -> None:
        """Plan 12.11 Task 3: hand a delivered, committed turn to the session's extractor. Deterministic prefilters only run
        here; any call runs on the extractor's own threads, under an invocation opened now, before the turn's settlement is
        finalized, so the turn's accounting closes once those jobs settle. Nothing here can fail the turn."""
        session = self._sessions.get(turn.session_id)
        extractor = None if session is None else session.memory_extractor
        hooks = None if extractor is None or turn.attached is None else turn.attached.memory_hooks()
        if extractor is None or turn.attached is None:
            return
        with contextlib.suppress(Exception):  # nothing here, Plan 12.16's join included, can fail the turn
            try:
                checks, outcomes = _learning(turn, result, extractor)
            except Exception as exc:  # noqa: BLE001 - a fault in the join never costs the turn its extraction
                _LOG.warning("Memory outcome join failed (%s); this turn records no outcome", type(exc).__name__)
                checks, outcomes = {}, ()
            if hooks is None:  # no summarizer: nothing to extract, but a verified outcome needs no call (Plan 12.16)
                if outcomes:
                    extractor.submit_outcomes(TurnInput(turn.run_id, "project", (), None, (), True, outcomes=outcomes))
                return
            call, record = hooks
            evidence = evidence_from(turn.run_id, result.tool_calls, checks=checks) if turn.execution_mode is ExecutionMode.AGENT else ()
            if evidence:  # earlier turns, attached documents and unreported context taint what the work learned
                evidence = (*evidence, *turn.attached.memory_lineage(turn.run_id))
            work = CompletedWork(completion, evidence) if evidence else None
            extractor.submit(
                TurnInput(
                    turn.run_id,
                    "project",
                    (UserBlock(f"{turn.run_id}:user", sanitized_user_prompt),),
                    work,
                    turn.attached.memory_sources(),
                    True,
                    call,
                    record,
                    outcomes,
                )
            )

    async def _commit_turn(
        self,
        *,
        conversation: ConversationState,
        turn: AcpPromptTurn,
        sanitized_user_prompt: str,
        result: AgentRunResult,
        outcome: ConversationOutcome,
        completion_text: str | None = None,
    ) -> None:
        turn.turn_control.record_outcome(Settlement(outcome.value))
        run_outcome = outcome
        if turn.turn_control.settlement is Settlement.CANCELLED:
            # #558: an accepted cancel settles the turn cancelled whatever the handler passed; the record, memory and
            # Auto routing below follow the settlement. The checkpoint keeps what the run did, so a finished run is
            # not briefed as unfinished.
            outcome = ConversationOutcome.CANCELLED
        raw_plan = result.candidate_plan_text or ""
        plan_text = conversation.sanitize_text(raw_plan) if raw_plan else ""
        completion = conversation.sanitize_text(
            completion_text if completion_text is not None else _completion_message(result, effect=turn.turn_control.refresh_effect_state())
        )
        self.record_turn_commit(turn.session_id, turn.turn_seq, committed=None)
        decision = conversation.prepare_commit(
            turn.turn_seq,
            sanitized_user_prompt=sanitized_user_prompt,
            sanitized_plan_text=plan_text,
            sanitized_completion_text=completion,
            outcome=outcome,
            # The effect the turn's operations actually settled, recomputed after any cancellation
            # (Plan 12.2 Task 2). A turn that started no WRITE or TEST, including every Chat turn,
            # settles NONE.
            effect_state=turn.turn_control.refresh_effect_state(),
        )
        committed = decision.commit and turn.turn_control.commit_conversation(lambda: conversation.commit_after_final_flush(decision))
        self.record_turn_commit(turn.session_id, turn.turn_seq, committed=committed)
        if not committed:
            await self._emit_exit_cost_alerts(turn)
            if outcome in {ConversationOutcome.REJECTED, ConversationOutcome.CANCELLED} and not turn.turn_control.transport_abandoned():
                await self._emit_terminal_usage(turn=turn, conversation=conversation)
            return
        with contextlib.suppress(Exception):  # a checkpoint never fails the turn
            self._checkpoint_turn(turn, sanitized_user_prompt, result, run_outcome)
        if outcome is ConversationOutcome.COMPLETED:
            self._submit_memory(turn, sanitized_user_prompt, result, completion)
        if turn.auto_decision is not None and outcome in (ConversationOutcome.COMPLETED, ConversationOutcome.REJECTED):
            # Plan 12.4 Task 4: only a committed, uncancelled, unfailed turn sets the next turn's previous tier.
            session = self._sessions.get(turn.session_id)
            if session is not None:
                session.auto_routes[turn.turn_seq] = turn.auto_decision
        # A long reply can cross 80% (or fill the conversation outright) after an admission that
        # was well below it; tell the user now, not at the refusal. A reply past the cap never
        # gets the "soon" warning, even when an earlier disposition kept it from closing.
        if decision.closes_cap and conversation.disposition is ConversationDisposition.CAP_CLOSED:
            await self._emit_capacity_notice(
                session_id=turn.session_id,
                conversation=conversation,
                text=ATTACHED_STORAGE_REACHED_TEXT if self._storage_labelled else CAPACITY_REACHED_TEXT,
                is_warning=False,
            )
        elif (
            not decision.closes_cap
            and decision.crosses_warning
            and conversation.note_warning_threshold_for_attempt(decision.projected_bytes)
        ):
            await self._emit_capacity_notice(
                session_id=turn.session_id, conversation=conversation, text=self._warning_text(), is_warning=True
            )
        if outcome in {ConversationOutcome.REJECTED, ConversationOutcome.CANCELLED}:
            await self._emit_terminal_usage(turn=turn, conversation=conversation)
        else:
            await self._emit_usage_update(session_id=turn.session_id, conversation=conversation, turn=turn)
        await self._emit_request_capacity_warning(turn)
        await self._emit_cost_alerts(turn)

    def _apply_turn_cost(self, session: AcpSpecSession, turn: AcpPromptTurn, *, planning_cost: Decimal, planning_complete: bool) -> None:
        """A runner's own reported total, kept only for a runner that reports no planning or answer
        receipt for the turn (one that does not report its attempts). Receipts, when present, are the
        turn's cost and its projection never adds this claim: no second debit (Codex CP3 ruling R2)."""
        conversation = session.conversation
        if conversation is None:
            raise RuntimeError("conversation is not initialized")
        self._apply_settled_cost(session, turn)
        if any(r.stage in {"planning", "answer"} for r in session.cost_settlement.receipts(turn.run_id)):
            return
        conversation.apply_planning_cost_once(turn.turn_seq, cost_usd=planning_cost, cost_complete=planning_complete)

    @staticmethod
    def _apply_settled_cost(session: AcpSpecSession, turn: AcpPromptTurn) -> None:
        """Project the turn's settled receipts (every stage) into the conversation, ordered with every
        other projection of this session. Idempotent: the turn's entry is replaced, never added to."""
        conversation = session.conversation
        if conversation is None:
            raise RuntimeError("conversation is not initialized")
        session.cost_settlement.project(
            turn.run_id,
            lambda turn_id, summary: conversation.project_turn_cost(
                turn_id, known_usd=summary.known_subtotal_usd, complete=summary.complete
            ),
        )

    async def _in_worker(
        self,
        session: AcpSpecSession,
        turn: AcpPromptTurn,
        function: Any,
        *args: Any,
        gateway_failure_owner: GatewayFailureFacts | None = None,
        **kwargs: Any,
    ) -> Any:
        """Run `function` off the event loop as one invocation of this turn: the turn's cost stays
        incomplete while the worker runs, even after this coroutine stops waiting for it (transport
        teardown), and a worker that never started can never start later (Codex CP3 ruling R2)."""
        use = fork_request_session_use(session.session_id) or self.retention.acquire(session.session_id)
        if use is None and self._sessions.get(session.session_id) is not None:
            raise RuntimeError("unknown session")
        invocation = session.cost_settlement.open_invocation(turn.run_id)

        def call() -> tuple[bool, Any]:
            if not invocation.start():
                return True, None  # its turn already stopped waiting; nothing may run now
            try:
                return True, function(*args, **kwargs)
            except BaseException as exc:
                return False, exc
            finally:
                invocation.end()

        context = copy_context()
        loop = asyncio.get_running_loop()

        async def observe_worker() -> tuple[bool, Any]:
            # The executor future survives even direct cancellation of its supervisor task.
            physical = loop.run_in_executor(None, context.run, call)
            while True:
                try:
                    return await asyncio.shield(physical)
                except asyncio.CancelledError:
                    invocation.abandon_unstarted()

        task = asyncio.create_task(observe_worker(), name="optimus-owned-turn-worker")
        self._worker_tasks.add(task)
        request_workers = request_worker_custody.get()
        if request_workers is not None:
            request_workers.add(task)

        waiter_attached = True
        outcome_observed = False

        def observe_detached(owned: asyncio.Task[Any]) -> None:
            nonlocal outcome_observed
            if outcome_observed or not owned.done():
                return
            outcome_observed = True
            if owned.cancelled():
                return
            failed = owned.exception() is not None
            if not failed:
                succeeded, _ = owned.result()
                failed = not succeeded
            if failed:
                with contextlib.suppress(Exception):
                    _operator_line(f"optimus.acp: worker failed after waiter detached run_id={host_route_id(turn.run_id)}")
                with contextlib.suppress(Exception):
                    log_late_worker_failure(run_id=turn.run_id, telemetry=self._failure_telemetry)

        def finished(owned: asyncio.Task[Any]) -> None:
            if use is not None:
                use.release()
            self._worker_tasks.discard(owned)
            if request_workers is not None:
                request_workers.discard(owned)
            if not waiter_attached:
                observe_detached(owned)

        task.add_done_callback(finished)
        try:
            try:
                succeeded, result = await asyncio.shield(task)
            except asyncio.CancelledError:
                raise
            except BaseException:
                outcome_observed = True
                raise
            outcome_observed = True
            if not succeeded:
                if (
                    gateway_failure_owner is not None
                    and not turn.turn_control.transport_abandoned()
                    and isinstance(result, (GatewayError, AttemptIntegrityError))
                ):
                    gateway_failure_owner.supply_uncertainty(result)
                raise result
            return result
        finally:
            waiter_attached = False
            invocation.abandon_unstarted()
            # Completion may beat cancellation before the waiter's continuation runs.
            observe_detached(task)

    async def _emit_exit_cost_alerts(self, turn: AcpPromptTurn) -> None:
        """Alerts for a live exit that did not commit. Never after transport teardown: the facts stay
        in the settlement, and no live send is attempted (Codex CP3 ruling R2)."""
        if turn.turn_control.transport_abandoned():
            return
        with contextlib.suppress(Exception):
            await self._emit_cost_alerts(turn)

    def _report_context_faults(self, turn: AcpPromptTurn, *, outcome: str | None = None) -> None:
        """One content-free operator line per attached-view fault (Codex CP3 ruling M2): the turn's
        run id, the phase and a bounded category, never exception text, history, summary, credential or
        engine reason; the same facts in the trace and the always-on telemetry record (correction plan v4, C4).
        Best-effort: it never fails the turn, and each record is contained on its own (C7)."""
        attached = turn.attached
        if attached is None:
            return
        try:
            faults = attached.take_faults()
        except Exception:  # noqa: BLE001 - a diagnostic never fails the turn
            return
        for fault in faults:
            ended = outcome or "repack_refused"
            _operator_line(
                f"optimus.acp: context fault run_id={turn.run_id} phase={fault.phase} "
                f"category={fault.category} detail={fault.detail or 'none'} outcome={ended}"
            )
            log_context_fault(
                run_id=turn.run_id,
                phase=fault.phase,
                category=fault.category,
                detail=fault.detail,
                outcome=ended,
                telemetry=self._failure_telemetry,
            )

    def _pre_run_refused(self, request: dict[str, Any], session_id: object, reason: str) -> None:
        """A prompt request refused before any turn (correction plan v4, C5): its fixed reason, with the session and the
        client's request id each in its own shape, in the operator line, the trace and the always-on telemetry
        record. Never the prompt or the invalid values; each record is contained on its own."""
        refused = self._session_for_request(session_id) if isinstance(session_id, str) else None
        if refused is not None:  # Plan 12.13: `/why` then says its snapshot is still the earlier turn's
            refused.why_refused_after = True
        known = reason if reason in PRE_RUN_REFUSAL_REASONS else "unrecognized"
        _operator_line(f"optimus.acp: prompt refused session_id={host_session_id(session_id) or 'none'} reason={known}")
        log_pre_run_refusal(session_id=session_id, request_id=request.get("id"), reason=reason, telemetry=self._failure_telemetry)

    async def _emit_cost_alerts(self, turn: AcpPromptTurn) -> None:
        """Report each configured cost threshold this turn or session has newly reached, once, as a
        live notice. Alerts never refuse, stop or delay anything; a failed send is dropped."""
        session = self._sessions.get(turn.session_id)
        if session is None or not self._alert_policies:
            return
        settlement = session.cost_settlement
        turn_summary = settlement.settle_turn(turn.run_id)
        session_summary = settlement.settle_all()
        summaries = {
            "turn": CostScopeSummary(
                scope="turn", scope_id=turn.run_id, known_subtotal_usd=turn_summary.known_subtotal_usd, complete=turn_summary.complete
            ),
            "session": CostScopeSummary(
                scope="session",
                scope_id=turn.session_id,
                known_subtotal_usd=session_summary.known_subtotal_usd,
                complete=session_summary.complete,
            ),
        }
        for policy in self._alert_policies:
            for notice in session.alert_tracker.new_notices(summaries[policy.scope], policy):
                with contextlib.suppress(Exception):
                    await self._outbound.notify(
                        "session/update", build_agent_message_chunk_notification(session_id=turn.session_id, text=notice.text)
                    )

    async def _emit_capacity_notice(
        self,
        *,
        session_id: str,
        conversation: ConversationState,
        text: str,
        is_warning: bool,
    ) -> None:
        """Deliver a capacity notice: the one-time 80% warning or the "limit reached" notice.

        Best-effort: a failed send never fails the turn. The send demands a confirmed flush, and
        the warning is confirmed only then. A failed or ambiguous write re-arms it, so the next
        opportunity (this turn's commit, or the next admission) sends it again: a possible
        duplicate warning is preferred to a lost one. The `NoticeControl` warning sequence, when
        present, is bookkeeping retired as soon as the attempt settles. Main has no
        `session/load`, so the notice is live-only: nothing stores or replays it.
        """
        handle = self._notice_control.allocate_warning_sequence() if is_warning and self._notice_control is not None else None
        payload = build_agent_message_chunk_notification(session_id=session_id, text=text)
        try:
            await self._outbound.notify("session/update", payload, require_flushed=True)
        except Exception:
            if is_warning:
                conversation.rearm_warning_attempt()
        else:
            if is_warning:
                conversation.confirm_warning_flushed()
        finally:
            if handle is not None and self._notice_control is not None:
                self._notice_control.abort_warning_sequence(handle)

    async def _emit_usage_update(
        self,
        *,
        session_id: str,
        conversation: ConversationState,
        turn: AcpPromptTurn | None = None,
        reuse_last_context: bool = False,
    ) -> None:
        """Send a live ACP usage_update with the session cost when that total is complete.

        Without a route policy, used/size estimate context from stored conversation bytes. Attached
        sessions and trusted route-bound turns use the largest complete planning/answer input actually
        dispatched; summarizer calls are excluded. A committed turn with no such dispatch keeps the
        existing no-reading behavior.

        A live rejected/cancelled no-commit turn may reuse its actual dispatch reading or the last
        context pair this session successfully reported. A first bound turn with no dispatch and no
        prior pair has no truthful ACP usage_update shape because used and size are required.

        Sending is best-effort and live-only. The last context pair is RAM-only; usage is never persisted
        or replayed, and a failed send never fails the turn.
        """
        session = self._sessions.get(session_id)
        gauge = conversation.usage_gauge()
        used, size = gauge.used, gauge.size
        if turn is not None and (turn.attached is not None or turn.route_binder is not None or (reuse_last_context and self._bound_routes)):
            reading: DispatchReading | RequestReading | None = (
                turn.attached.largest_dispatch()
                if turn.attached is not None
                else turn.route_binder.largest_dispatch()
                if turn.route_binder is not None
                else None
            )
            if reading is None:
                if not reuse_last_context or session is None or session.last_usage_context is None:
                    return
                used, size = session.last_usage_context
            else:
                used, size = reading.tokens, reading.capacity
        payload = build_usage_update(session_id=session_id, used=used, size=size, cost=gauge.cost)
        with contextlib.suppress(Exception):
            await self._outbound.notify("session/update", payload)
            if session is not None:
                session.last_usage_context = (used, size)

    async def _emit_terminal_usage(self, *, turn: AcpPromptTurn, conversation: ConversationState) -> None:
        """Report a terminal turn without inventing the ACP-required context pair.

        A bound route with no planning/answer dispatch can reuse a context pair that was already
        reported in this live session. On its first such turn, a short text receipt reports only
        newly incurred, fully settled positive spend and its complete session total.
        """
        if turn.turn_control.transport_abandoned():
            return
        session = self._sessions.get(turn.session_id)
        reading = (
            turn.attached.largest_dispatch()
            if turn.attached is not None
            else turn.route_binder.largest_dispatch()
            if turn.route_binder is not None
            else None
        )
        if reading is not None:
            await self._emit_usage_update(session_id=turn.session_id, conversation=conversation, turn=turn)
            return
        if session is not None and session.last_usage_context is not None:
            await self._emit_usage_update(
                session_id=turn.session_id,
                conversation=conversation,
                turn=turn,
                reuse_last_context=True,
            )
            return
        if not self._bound_routes and turn.attached is None and turn.route_binder is None:
            await self._emit_usage_update(session_id=turn.session_id, conversation=conversation, turn=turn)
            return
        if session is None:
            return
        current = session.cost_settlement.settle_turn(turn.run_id)
        cumulative = session.cost_settlement.settle_all()
        if not current.complete or not cumulative.complete or current.known_subtotal_usd <= 0:
            return
        amount = format(cumulative.known_subtotal_usd, "f")
        text = f"Session cost so far: ${amount} USD (complete)."
        with contextlib.suppress(Exception):
            await self._outbound.notify(
                "session/update",
                build_agent_message_chunk_notification(session_id=turn.session_id, text=text),
            )

    async def _emit_request_capacity_warning(self, turn: AcpPromptTurn) -> None:
        """Release supplement V1: once a session's engine-absent request reaches 80% of its usable input
        capacity under a trusted route policy, say so, once. It reads the same reading as the meter, so a
        refused request (no reading) gets its capacity refusal instead. Separate from the storage notice;
        live-only and best-effort: only a confirmed flush retires it, and a failed send never fails the
        turn."""
        session = self._sessions.get(turn.session_id)
        if session is None or session.request_warning_sent or turn.attached is not None or turn.route_binder is None:
            return
        reading = turn.route_binder.largest_dispatch()
        if reading is None or reading.tokens < REQUEST_WARNING_FRACTION * reading.capacity:
            return
        payload = build_agent_message_chunk_notification(session_id=turn.session_id, text=REQUEST_CAPACITY_WARNING_TEXT)
        try:
            await self._outbound.notify("session/update", payload, require_flushed=True)
        except Exception:  # noqa: BLE001 - a notice failure never fails the turn
            return
        session.request_warning_sent = True

    async def _request_permission(self, *, turn: AcpPromptTurn, result: AgentRunResult) -> dict[str, Any]:
        tool_call_id = new_tool_call_id()
        turn.permission_tool_call_id = tool_call_id
        # Plan 12.17 Task 4: held before the request goes out, from the plan's own result
        turn.permission_binding = (
            result.context_digest,
            result.dependency_receipt_id,
            result.plan_hash,
            result.record_version,
            result.run_id,
            result.session_id,
            result.destination_id,
        )
        params = build_request_permission_params(
            session_id=turn.session_id,
            tool_call_id=tool_call_id,
            plan_text=result.output_text,
            plan_hash=result.plan_hash or "",
            run_id=result.run_id,
        )
        # region agent log
        acp_debug_log(
            location="spec.py:_request_permission:pre_send",
            message="sending session/request_permission",
            data=lambda: {
                "session_id": turn.session_id,
                "run_id": result.run_id,
                "param_keys": sorted(params.keys()),
                "has_toolCall": "toolCall" in params,
            },
            hypothesis_id="H2",
        )
        # endregion
        return await self._send_permission_request(turn, params)

    async def _send_permission_request(self, turn: AcpPromptTurn, params: dict[str, Any]) -> dict[str, Any]:
        """Send one session/request_permission, tracked so that session/cancel can end it."""
        request_task = asyncio.create_task(self._outbound.request("session/request_permission", params))
        await asyncio.sleep(0)
        if self._active_turns.get(turn.session_id) is turn:
            if hasattr(self._outbound, "requests") and self._outbound.requests:
                turn.pending_permission_request_id = self._outbound.requests[-1]["id"]
            else:
                last_outbound_request_id = getattr(self._outbound, "last_outbound_request_id", None)
                if last_outbound_request_id is not None:
                    turn.pending_permission_request_id = last_outbound_request_id
            if turn.turn_control.halt_requested() and turn.pending_permission_request_id is not None:
                # A session/cancel that ran before the id was recorded could not end this request.
                self._outbound.cancel_request(turn.pending_permission_request_id, {"outcome": {"outcome": "cancelled"}})
        return await request_task

    def _recovery_checkin_for(self, turn: AcpPromptTurn, loop: asyncio.AbstractEventLoop) -> PlanningCheckInCallback:
        """The planning worker's thread-safe bridge to a recovery check-in (Plan 12.3, Design 5). It blocks
        that worker, not the event loop; session/cancel and teardown end the pending request."""

        async def ask(checkin: PlanningCheckIn) -> CheckInDecision:
            params = build_loop_checkin_params(
                # host text quoting the repeated step and any refusal reason: those parts escaped (#591)
                session_id=turn.session_id,
                tool_call_id=new_tool_call_id(),
                text=_shown_quoting(checkin.text, checkin.quoted),
                run_id=turn.run_id,
            )
            try:
                response = await self._send_permission_request(turn, params)
            except Exception:  # noqa: BLE001 - a client that cannot answer ends the turn recoverably
                return CheckInDecision.UNAVAILABLE
            finally:
                turn.pending_permission_request_id = None
            return checkin_decision(response)

        def recovery_checkin(checkin: PlanningCheckIn) -> CheckInDecision:
            control = turn.turn_control
            if control.halt_requested():
                return CheckInDecision.STOP
            pending = asyncio.run_coroutine_threadsafe(ask(checkin), loop)
            # Transport teardown cancels the turn's permission handle; by session close the turn may have
            # left the active map, so only this releases a pending check-in (Codex Checkpoint A, 1).
            control.set_permission_handle(pending)
            try:
                if control.halt_requested():
                    pending.cancel()  # teardown ran before the handle was registered
                return pending.result()
            except concurrent.futures.CancelledError:
                return CheckInDecision.STOP
            finally:
                control.set_permission_handle(None)

        return recovery_checkin

    def _recovery_escalation_for(self, turn: AcpPromptTurn, loop: asyncio.AbstractEventLoop) -> PlanningEscalationCallback:
        """The planning worker's bridge to an Auto turn's one escalation (#397, ADR-009 rung 2): the target from
        configuration, a best-effort notice, then the switch of the turn's binder, meter and context limits. It blocks
        that worker, never the event loop, and a halt wins before the target, after the notice and before the switch."""
        from optimus.acp.auto_composition import escalation_notice_text

        router = self._auto_router
        assert router is not None
        control = turn.turn_control

        def notify(text: str) -> bool:
            # Informational (ADR-005): bounded by the notice flush timeout and cancelled by teardown like a pending
            # check-in; a timeout, failure or cancel is only recorded as undelivered.
            payload = build_agent_message_chunk_notification(session_id=turn.session_id, text=text)
            pending = asyncio.run_coroutine_threadsafe(self._outbound.notify("session/update", payload, require_flushed=True), loop)
            # Teardown cancels the control's handle and session/cancel the turn's, as for a pending check-in.
            control.set_permission_handle(pending)
            turn.permission_handle = pending
            try:
                if control.halt_requested():
                    pending.cancel()
                pending.result(timeout=_NOTICE_FLUSH_TIMEOUT_SECONDS)
            except Exception, concurrent.futures.CancelledError:  # noqa: BLE001
                pending.cancel()
                return False
            finally:
                control.set_permission_handle(None)
                turn.permission_handle = None
            return True

        def recovery_escalation(move: PlanningEscalation) -> EscalationGrant | EscalationRefusal:
            current = turn.turn_model
            if control.halt_requested():
                return EscalationRefusal.HALTED
            # Every fallible part is prepared before anything is published, so a failure leaves the turn as it was and
            # goes to the check-in with its cause recorded.
            try:
                target = None if current is None else router.escalation_target(current)
                if current is None or target is None:
                    return EscalationRefusal.NO_TARGET
                binder = router.escalation_route(target).capture(
                    session_id=turn.session_id, turn_seq=turn.turn_seq, deliver_notice=self._blocking_notice(turn.session_id, loop)
                )
                attachment = None if turn.attached is None else router.attachments[target]
                text = escalation_notice_text(
                    router.snapshot, from_model=current, to_model=target, what=_shown_quoting(move.what, move.quoted)
                )  # #591
            except Exception as exc:  # noqa: BLE001 - recorded with its class facts, never its text
                log_auto_route(
                    run_id=turn.run_id, outcome="escalation_failed", reason="error", telemetry=self._failure_telemetry, failure=exc
                )
                _operator_line(
                    f"optimus.acp: auto escalation failed session_id={host_session_id(turn.session_id) or 'none'} "
                    f"turn_seq={turn.turn_seq} error={type(exc).__name__}"
                )
                return EscalationRefusal.FAILED
            delivered = not control.transport_abandoned() and notify(text)
            if control.halt_requested():
                return EscalationRefusal.HALTED
            if turn.route_binder is not None:
                binder.adopt_readings(turn.route_binder)
            if turn.attached is not None and attachment is not None:
                turn.attached.escalate_attachment(attachment)
            turn.route_binder, turn.escalated_model = binder, target
            return EscalationGrant(model_id=target, route_binder=binder, notice_delivered=delivered)

        return recovery_escalation

    def _runner_runtime_kwargs(
        self,
        *,
        session: AcpSpecSession,
        execution_mode: ExecutionMode | None = None,
        planning_progress_observer: Any | None = None,
        halt_requested: Any | None = None,
        operation_control: Any | None = None,
        context_packer: Any | None = None,
        stage_receipts: Any | None = None,
        route_binder: Any | None = None,
        integrity_failure: Any | None = None,
        recovery_checkin: Any | None = None,
        turn_model: str | None = None,
        model_stops: Any | None = None,
        recovery_escalation: Any | None = None,
        gateway_failure_facts: GatewayFailureFacts | None = None,
    ) -> dict[str, Any]:
        """Pass client-MCP runtime kwargs only when the runner accepts them."""
        kwargs: dict[str, Any] = {}
        try:
            parameters: Mapping[str, inspect.Parameter] = inspect.signature(self._runner.run).parameters
        except TypeError, ValueError:
            parameters = {}
        accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())

        def _maybe(name: str, value: object) -> None:
            if accepts_var_kw or name in parameters:
                kwargs[name] = value

        if planning_progress_observer is not None:
            _maybe("planning_progress_observer", planning_progress_observer)
        if halt_requested is not None:
            _maybe("halt_requested", halt_requested)
        if operation_control is not None:
            _maybe("operation_control", operation_control)
        if context_packer is not None:
            _maybe("context_packer", context_packer)
        if stage_receipts is not None:
            _maybe("stage_receipts", stage_receipts)
        if route_binder is not None:
            _maybe("route_binder", route_binder)
        if integrity_failure is not None:
            _maybe("integrity_failure", integrity_failure)
        if recovery_checkin is not None:
            _maybe("recovery_checkin", recovery_checkin)
        if turn_model is not None:
            # A runner that cannot take it still sends its launch model, which its bound-route check then refuses.
            _maybe("turn_model", turn_model)
        if model_stops is not None:
            _maybe("model_stops", model_stops)
        if recovery_escalation is not None:
            _maybe("recovery_escalation", recovery_escalation)
        if gateway_failure_facts is not None:
            _maybe("gateway_failure_facts", gateway_failure_facts)
        chat = (execution_mode or session.execution_mode) is ExecutionMode.CHAT
        _maybe("client_mcp_service", None if chat else _client_mcp_service(session))
        _maybe("mcp_permission_broker", None if chat else self._mcp_permission_broker_for(session))
        return kwargs

    def _mcp_permission_broker_for(self, session: AcpSpecSession) -> AcpMcpPermissionBroker | None:
        if session.client_mcp_state is None:
            return None
        loop = asyncio.get_running_loop()

        async def _request(params: dict[str, Any]) -> dict[str, Any]:
            use = fork_request_session_use(session.session_id) or self.retention.acquire(session.session_id)
            if use is None:
                raise RuntimeError("unknown session")
            try:
                return await self._outbound.request("session/request_permission", params)
            finally:
                use.release()

        def _issue(request: Any) -> ClientMcpOneCallApproval | None:
            state = session.client_mcp_state
            if state is None:
                return None
            return state.tool_service.issue_one_call_approval(request)

        return AcpMcpPermissionBroker(
            session_id=session.session_id,
            request_permission=_request,
            issue_approval=_issue,
            timeout_seconds=30.0,
            loop=loop,
        )

    async def _emit_result_updates(
        self,
        *,
        session_id: str,
        result: AgentRunResult,
        planning: bool,
        turn: AcpPromptTurn | None = None,
    ) -> None:
        if planning:
            if result.status not in (AgentRunStatus.AWAITING_APPROVAL, AgentRunStatus.COMPLETED) or result.stop_reason == PLANNING_ANSWERED:
                return  # a stopped run's text is why it stopped, and an answer's is the answer: neither is a plan (#570, #512)
            if turn is not None:
                lease = turn.turn_control.try_start(SendKind.PROVISIONAL_PLAN, "plan")
                if not lease.granted:
                    return
            update_payload = build_plan_session_update(session_id=session_id, plan_text=result.output_text)
            # region agent log
            acp_debug_log(
                location="spec.py:_emit_result_updates:plan",
                message="emitting plan session/update",
                data=lambda: {
                    "session_id": session_id,
                    "update_keys": sorted(update_payload["update"].keys()),
                    "has_entries": "entries" in update_payload["update"],
                },
                hypothesis_id="GAP2",
            )
            # endregion
            await self._outbound.notify("session/update", update_payload)
            return
        for tool_call in result.tool_calls:
            if tool_call.tool_name in _LIVE_TOOL_NAMES:
                continue  # its card was sent as it ran
            tool_call_id = new_tool_call_id()
            payload = build_tool_call_notification(
                session_id=session_id,
                tool_call_id=tool_call_id,
                title=tool_call.tool_name,
                summary=_shown(tool_call.summary),  # "read <path>", "ran <command>": the model's token, escaped (#591)
                kind=tool_kind_for_name(tool_call.tool_name),
                status=tool_call.status,  # a stopped TEST ends failed (#707)
            )
            # region agent log
            if debug_trace_enabled():
                acp_debug_log(
                    location="spec.py:_emit_result_updates:tool_call",
                    message="emitting tool_call session/update",
                    data=_tool_call_payload(session_id, tool_call, tool_call_id, payload),
                    hypothesis_id="H5",
                    run_id="post-fix",
                )
            # endregion
            await self._outbound.notify("session/update", payload)

    async def _emit_completion_message(
        self,
        *,
        session_id: str,
        result: AgentRunResult,
        turn: AcpPromptTurn | None = None,
        approved_run: bool = False,
    ) -> None:
        settling_plan = _settling_plan(session_id, result, approved_run=approved_run)
        send_plan = settling_plan is not None
        if turn is not None:
            turn.turn_control.seal_final_delivery()
            turn.turn_control.declare_terminal_messages(("completed_plan", "final_text") if send_plan else ("final_text",))
        completed_plan: dict[str, Any] = settling_plan or {"update": {"entries": []}}  # unsent; the diagnostic counts no entries
        if send_plan and turn is None:
            await self._outbound.notify("session/update", completed_plan)
        elif send_plan and turn is not None:
            await self._send_terminal(turn, "completed_plan", completed_plan)
        effect = turn.turn_control.refresh_effect_state() if turn is not None else EffectState.NONE
        message = _completion_message(result, _shown, effect=effect)
        message_payload = build_agent_message_chunk_notification(session_id=session_id, text=message)
        # region agent log
        acp_debug_log(
            location="spec.py:_emit_completion_message",
            message="emitting completion updates",
            data=lambda: {
                "session_id": session_id,
                "plan_entry_count": len(completed_plan["update"]["entries"]),
                "message_preview": message[:120],
                "has_agent_message_chunk": message_payload["update"]["sessionUpdate"] == "agent_message_chunk",
            },
            hypothesis_id="H7",
            run_id="post-fix",
        )
        # endregion
        if turn is None:
            await self._outbound.notify("session/update", message_payload)
        else:
            await self._send_terminal(turn, "final_text", message_payload)

    async def _emit_planning_progress(
        self,
        *,
        session_id: str,
        event: PlanningProgressEvent,
        turn: AcpPromptTurn | None = None,
        admission: ProgressAdmission | None = None,
    ) -> None:
        admission = admission or ProgressAdmission()
        submission = None
        if turn is not None:
            lease = turn.turn_control.try_start(
                SendKind.PROGRESS,
                f"progress-{event.settled_turn}-{uuid.uuid4().hex}",
            )
            if not lease.granted:
                admission.set()
                return
            assert lease.send_key is not None
            submission = ProgressSubmission(turn.turn_control, lease.send_key, admission)
        payload = build_planning_progress_notification(
            session_id=session_id,
            settled_turn=event.settled_turn,
            max_planning_turns=event.max_planning_turns,
            read_request_count=event.read_request_count,
        )
        token = progress_submission.set(submission)
        try:
            await self._outbound.notify("session/update", payload)
        finally:
            progress_submission.reset(token)
            admission.set()


def _settling_plan(session_id: str, result: AgentRunResult, *, approved_run: bool) -> dict[str, Any] | None:
    """The plan update that settles the client's plan at the end of a turn, or None to send none.

    A completed run marks its plan done. On any other outcome a completed plan would claim undone work (#570), and an answer
    had no plan (#512). After an approved run that did not complete, the pending plan it was shown is cleared (#707): the
    schema has no failed or not-run entry status, and an entry is a plan line, not a directive. The client replaces the
    whole plan with each update, so an empty one claims neither done nor still to do. A stop before approval sent no plan.
    """
    if result.status is AgentRunStatus.COMPLETED and result.stop_reason != PLANNING_ANSWERED:
        return build_plan_session_update(session_id=session_id, plan_text=result.output_text, entry_status="completed")
    if approved_run:
        return {"sessionId": session_id, "update": {"sessionUpdate": "plan", "entries": []}}
    return None


_VISIBLE_WORKSPACE_CONTEXT_FAILURES = frozenset(
    {
        "AMBIGUOUS_WORKSPACE_REFERENCE",
        "REQUIRED_WORKSPACE_FILE_TOO_LARGE",
        "WORKSPACE_REFERENCE_NOT_READABLE",
    }
)

_PLANNING_TERMINAL_STOP_REASONS = frozenset(
    {
        "PLANNING_BUDGET_EXHAUSTED",
        "PLANNING_GATEWAY_FAILURE",
        "PLANNING_GATEWAY_COST_UNKNOWN",
        "PLANNING_GATEWAY_REFUSED",
        "PLANNING_GATEWAY_REGISTRY_MISMATCH",
        "PLANNING_INPUT_CAPACITY_EXCEEDED",
        "PLANNING_NOTICE_UNDELIVERED",
        "PLANNING_REPEATED_READ_REQUEST",
        "PLANNING_REPEATED_MCP_REQUEST",
        "PLANNING_ACTION_CYCLE",
        "PLANNING_NO_PROGRESS",
        "PLANNING_UNPARSEABLE_RESPONSE",
        "PLANNING_OUTPUT_TRUNCATED",
        "PLANNING_OUTPUT_UNFINISHED",
        "PLANNING_WALL_CLOCK_EXHAUSTED",
        "PLANNING_TURN_LIMIT_EXHAUSTED",
        "PLANNING_HALTED",
        "PLANNING_MODEL_REFUSED",
        "CONTEXT_CAPACITY_EXCEEDED",
        "PLANNING_OBSERVATION_BUDGET_EXHAUSTED",
        "PLANNING_READ_BUDGET_EXHAUSTED",
        "PLANNING_READ_INVALID_RANGE",
        "PLANNING_READ_INVALID_PATH",
        "PLANNING_READ_FILE_NOT_FOUND",
        "PLANNING_READ_NOT_UTF8_ALIGNED",
        "PLANNING_READ_SOURCE_CHANGED",
        "PLANNING_READ_GUARD_BLOCKED",
    }
)


# The run's output_text is the plan for this stop, so the person's text is fixed here (#565). TESTs run before the check.
# #691: the same stop when the write's own outcome could not be confirmed (a replace that reported an error may still have
# happened, or a staging file or folder was left). Which one is shown follows the turn's recorded effect, nothing else.
_WRITE_UNCONFIRMED_MESSAGE = (
    "Optimus could not confirm whether the file change in the approved plan was applied. "
    "Any tests in the plan may still have run. Check the file, then send your request again to get a new plan."
)
_WRITE_NOT_EXECUTED_MESSAGE = (
    "The file change in the approved plan was not applied. "
    "Any tests in the plan may still have run. Send your request again to get a new plan."
)

# Stops whose plan's work was not done: they end as end_turn, not refusal (#559, #565).
_UNAPPLIED_PLAN_STOP_REASONS = frozenset(
    {"EDIT_NOT_APPLICABLE", NATIVE_CHECK_UNAVAILABLE, "UNSAFE_TEST_DIRECTIVE", "WRITE_DIRECTIVE_NOT_EXECUTED", *GUARD_REFUSAL_TEXTS}
)


def history_notice_text(count: int, *, why: bool) -> str:
    """#555: the person's one sentence; it names no file. With `why`, where the names are (an engine-absent turn records none)."""
    files = "1 file" if count == 1 else f"{count} files"
    sentence = f"{files} named in earlier messages may be missing from this message's context. Name one again to make sure it is included."
    return f"{sentence} `/why` shows which." if why else sentence


def _shown(text: str) -> str:
    """A model-authored token, or a one-line text that quotes one, as the person sees it (#591): escaped with `escape_text`,
    so a path or TEST argument written as Markdown renders as itself. Not shortened: these surfaces had no cap, and a cut
    could drop a TEST's exit code. Only what is shown: the run result, the committed history and memory extraction (which
    parses "read <path>") keep the raw text. #711: each run of spaces is kept, so `Team  Notes/a.md` is not shown as
    another file's name; the text between them is escaped as before."""
    return " ".join(memory_notices.escape_text(part, sys.maxsize) for part in text.split(" "))


def _shown_edit_failure(text: str, shown: Callable[[str], str]) -> str:
    """`edit_failure_text` with `shown` applied to its path only, found by the fixed text around it (#711: a path may hold
    a space). The fixed sentence and its closed code stay as they are; any other text is escaped whole."""
    path = edit_failure_path(text)
    if path is None:
        return shown(text)
    at = len(EDIT_FAILURE_HEAD)
    return f"{text[:at]}{shown(path)}{text[at + len(path) :]}"


def _shown_quoting(text: str, quoted: tuple[str, ...]) -> str:
    """A host line with each model-authored part it quotes escaped (#591). If a part is not found as written (the line was
    sanitized), the whole line is escaped instead, so nothing the model wrote is left live."""
    parts = [part for part in quoted if part]
    if not all(part in text for part in parts):
        return _shown(text)
    # Every occurrence of every part is marked, and each run of marked characters is escaped as one span, so parts that
    # overlap (a refusal reason that is the start of the quoted step) cannot leave either one live.
    marked = [False] * len(text)
    for part in parts:
        for found in re.finditer(f"(?={re.escape(part)})", text):
            marked[found.start() : found.start() + len(part)] = [True] * len(part)
    shown, start = [], 0
    for hit, run in itertools.groupby(marked):
        end = start + len(list(run))
        shown.append(_shown(text[start:end]) if hit else text[start:end])
        start = end
    return "".join(shown)


def _shown_repeated_step(step: str, shown: Callable[[str], str]) -> str:
    """What follows `LAST_REPEATED_STEP` in a recovery stop: the step and its full stop, then any fixed check-in ending."""
    ending = next((text for text in CHECKIN_ENDING_TEXTS if step.endswith(text)), "")
    return f"{shown(step[: len(step) - len(ending)])}{ending}"


def _completion_message(result: AgentRunResult, shown: Callable[[str], str] = str, *, effect: EffectState = EffectState.NONE) -> str:
    """The turn's final text. `shown` is applied to each model-authored token an agent-authored sentence quotes: `_shown` for
    the message sent, the identity (which rebuilds the text unchanged) for the committed history. `effect` is the turn's
    recorded effect; the sent message and the history pass the same one, so they cannot disagree with the record (#691)."""
    if result.stop_reason == PLANNING_ANSWERED:
        return result.output_text  # the answer itself (#512)
    if result.stop_reason in TEST_STOP_REASONS.values():
        # it names the stopped TEST and any change already applied (Plan 12.3). The "Applied:" items are rebuilt from the
        # write calls the runner listed, so a summary holding a line break cannot leave part of itself unescaped.
        head, applied, _ = result.output_text.partition(" Applied:")
        items = "".join(f"\n- {shown(call.summary)}" for call in result.tool_calls if call.tool_name == "write_file")
        return f"{head}{applied}{items}" if applied else result.output_text
    if result.stop_reason == "EDIT_NOT_APPLICABLE":
        # why the change was not made, that the plan made no changes, the next step and the code (#574)
        return _shown_edit_failure(result.output_text, shown)
    if result.stop_reason in ("UNSAFE_TEST_DIRECTIVE", NATIVE_CHECK_UNAVAILABLE) or result.stop_reason in GUARD_REFUSAL_TEXTS:
        return result.output_text  # what was rejected and that nothing ran (#565); a guard refusal's fixed text (#589)
    if result.stop_reason == "WRITE_DIRECTIVE_NOT_EXECUTED":
        # its TESTs are always suppressed, so an indeterminate effect is the WRITE's own
        return _WRITE_UNCONFIRMED_MESSAGE if effect is EffectState.INDETERMINATE else _WRITE_NOT_EXECUTED_MESSAGE
    if result.stop_reason == WRITE_LINE_ENDINGS_MIXED:
        # the refused WRITE's path comes first (#410), up to the last fixed lead (#711: a path may hold a space)
        text = result.output_text
        at = text.rfind(WRITE_LINE_ENDINGS_MIXED_LEAD)
        return f"{shown(text[:at])}{text[at:]}" if at > 0 else shown(text)
    if result.stop_reason in ("PLAN_NOT_FOUND_OR_EXPIRED", "DEPENDENCY_EVIDENCE_CHANGED", PLAN_STORE_UNAVAILABLE):
        # the replan instruction; it no longer reaches the person as a plan entry (#570). Plan 12.17 Task 4: with the reason the
        # dependency evidence no longer holds.
        return result.output_text
    if result.stop_reason in _VISIBLE_WORKSPACE_CONTEXT_FAILURES:
        # The reference and the workspace file names it lists can be Markdown (#688); the rest of the line is fixed text,
        # which escaping leaves rendering as before.
        return shown(result.output_text)
    if result.stop_reason in _PLANNING_TERMINAL_STOP_REASONS:
        if result.edit_failure_code is not None:
            limit, separator, refusal = result.output_text.partition("\n\n")
            return f"{limit}{separator}{_shown_edit_failure(refusal, shown)}" if separator else shown(result.output_text)
        # A recovery stop names the repeated step, which can quote a model-authored path; the rest is fixed text. Only a
        # recovery stop: a model's refusal may hold the same words.
        head, repeated, step = result.output_text.partition(LAST_REPEATED_STEP)
        if repeated and result.stop_reason in RECOVERY_STOP_REASON_CODES:
            return f"{head}{repeated}{_shown_repeated_step(step, shown)}"
        return result.output_text
    if result.status is AgentRunStatus.TERMINATED and result.stop_reason == "cancelled":
        return result.output_text
    if result.mutation_count > 0:
        writes = [call.summary for call in result.tool_calls if call.tool_name == "write_file"]
        if writes:
            return "Completed:\n" + "\n".join(f"- {shown(summary)}" for summary in writes)
        return f"Completed {result.mutation_count} file change(s)."
    if result.tool_calls:
        return "Tool activity:\n" + "\n".join(f"- {shown(call.summary)}" for call in result.tool_calls)
    return "Turn completed."


def _chat_answer_text(result: AgentRunResult) -> str:
    """The answer a Chat turn may show: a completed, nonblank model response."""
    if result.status is not AgentRunStatus.COMPLETED:
        return ""
    return result.output_text.strip()


def _client_mcp_service(session: AcpSpecSession) -> object | None:
    state = session.client_mcp_state
    if state is None:
        return None
    return state.tool_service


def _learning(turn: Any, result: Any, extractor: Any) -> tuple[dict[int, str], tuple[Any, ...]]:
    """Plan 12.16: for a committed, completed Agent run of the exact approved artifact, the validation links of its passing TESTs
    (stamped at admission) and the verified outcomes of the served versions its artifact cited. Nothing for any other turn."""
    from optimus.context import memory_learning

    approved = getattr(turn, "approved_plan", None)
    project = getattr(getattr(extractor, "store", None), "project", None)
    tests = _approved_run_tests(turn, result)
    if approved is None or not isinstance(project, str) or not tests:
        return {}, ()
    keyed = extractor.keyed
    checks = memory_learning.links_for_passing(keyed, project, tests, result.tool_calls)
    citations, served = getattr(turn, "plan_citations", None), getattr(turn, "served_memory", None)
    if citations is None or citations[0] != approved[0] or served is None:
        return checks, ()
    facts = {item: (refs, stream) for item, _version, refs, stream in served.checks}
    outcomes = memory_learning.settle(
        run_id=turn.run_id,
        settled_at_ms=time_ns() // 1_000_000,
        plan_tests=tests,
        tool_calls=result.tool_calls,
        cited=citations[1],
        served={i.item: (i.version, *facts[i.item]) for i in served.items if i.item in facts},
        keyed=keyed,
        project=project,
        epoch=served.epoch,
    )
    return checks, outcomes


def _approved_run_tests(turn: Any, result: Any) -> tuple[tuple[str, ...], ...] | None:
    """The TESTs of a committed Agent run of this turn's exact approved artifact, or None for any other turn: the result must be
    this turn's run of this approval (Codex CP1 finding 3) and its plan the bytes that were hashed."""
    from optimus.agent.directives import approved_tests

    approved = getattr(turn, "approved_plan", None)
    if turn.execution_mode is not ExecutionMode.AGENT or approved is None:
        return None
    if (getattr(result, "run_id", None), getattr(result, "plan_hash", None), getattr(result, "approval_id", None)) != (
        turn.run_id,
        approved[0],
        approved[1],
    ):
        return None
    return approved_tests(getattr(result, "candidate_plan_text", None), approved[0]) or None


def _episode_facts(turn: Any, result: Any, outcome: str, workspace: Path) -> Any:
    """Plan 12.16: the settled turn's host facts for the plaintext task archive, captured now at the settlement handoff by file
    reads only (screening and the commit subject run on the checkpoint writer). The scan material stays in RAM: what the turn
    sent besides the user's words, the approved plan's text and the statements it was served. None when it cannot be captured."""
    from optimus.context import memory_episode

    try:
        sources = None if turn.attached is None else turn.attached.memory_sources()
        served = getattr(turn, "served_memory", None)
        return memory_episode.capture(
            workspace=workspace,
            outcome=outcome,
            tool_calls=result.tool_calls,
            plan_tests=_approved_run_tests(turn, result),
            sources=sources,
            served=() if served is None else tuple(item.statement for item in served.items),
            plan=getattr(result, "candidate_plan_text", None) or None,
        )
    except Exception as exc:  # noqa: BLE001 - a capture fault costs the turn its episode, never its checkpoint
        _LOG.warning("Memory episode capture failed (%s); this checkpoint has no episode", type(exc).__name__)
        return None


def _memory_report(session: AcpSpecSession) -> Callable[[Any], None]:
    """Where a session's extraction outcomes go (worker threads): kept for measurement, and every change that is not an off
    record queued for its card at the next turn."""

    def report(outcome: Any) -> None:
        session.memory_outcomes.append(outcome)
        shown = [notice for notice in outcome.notices if notice.action != "off"]
        if session.memory_backlog is not None:  # durable first, so a restart before the next turn loses no notice it wrote
            with contextlib.suppress(Exception):  # a refused write stays held by the backlog, which logs why (#643)
                session.memory_backlog.add([_notice_record(notice) for notice in shown])
        session.memory_pending.extend(shown)

    return report


def _notice_record(notice: Any, *, imported: bool = False) -> dict[str, Any]:
    """A notice backlog record; `imported` keeps an import's card wording when it is replayed (Codex CP3 review 1, finding 3)."""
    return {
        "event_id": notice.event_id,
        "item": notice.item,
        "version": notice.version,
        "action": notice.action,
        "durable_state": notice.durable_state,
        "projection_state": notice.projection_state,
    } | ({"imported": True} if imported else {})


def _notice_of(record: dict[str, Any]) -> Any:
    from context_engine.memory_contracts import MemoryNotice

    try:
        return MemoryNotice(
            record["event_id"], record["item"], record["version"], record["action"], record["durable_state"], record["projection_state"]
        )
    except Exception:  # noqa: BLE001 - a record that no longer parses is skipped, never delivered wrongly
        return None


def checkin_decision(response: Any) -> CheckInDecision:
    """A check-in answer: only its own options count. A cancelled request is Stop (the turn's halt then
    wins); anything else is unrecognised and ends the turn recoverably (Plan 12.3, Design 5)."""
    outcome = response.get("outcome") if isinstance(response, dict) else None
    if isinstance(outcome, dict) and outcome.get("outcome") == "cancelled":
        return CheckInDecision.STOP
    if isinstance(outcome, dict) and outcome.get("outcome") == "selected":
        option = outcome.get("optionId")
        if option == LOOP_CONTINUE_OPTION_ID:
            return CheckInDecision.CONTINUE
        if option == LOOP_STOP_OPTION_ID:
            return CheckInDecision.STOP
    return CheckInDecision.INVALID


def _permission_approved(permission_result: dict[str, Any]) -> bool:
    outcome = permission_result.get("outcome")
    if not isinstance(outcome, dict):
        return False
    if outcome.get("outcome") != "selected":
        return False
    return outcome.get("optionId") == "approve"


def _is_text_block(block: Any) -> bool:
    return isinstance(block, dict) and block.get("type") == "text"


def _text_from_content_blocks(blocks: list[Any]) -> str:
    texts = [
        block["text"] for block in blocks if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ]
    return "\n".join(texts).strip()


def _attachments_from_content_blocks(blocks: list[Any]) -> list[tuple[str, int]]:
    """The Auto classifier contract's attachment summary (Plan 12.4 Design 3): each resource or resource link's URI and
    size in bytes. Only sizes are taken, never contents; a link without a stated size counts as zero."""
    items: list[tuple[str, int]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "resource_link" and isinstance(block.get("uri"), str):
            size = block.get("size")
            items.append((block["uri"], size if type(size) is int and size >= 0 else 0))
        elif block.get("type") == "resource" and isinstance(block.get("resource"), dict):
            resource = block["resource"]
            if isinstance(resource.get("uri"), str):
                text, blob = resource.get("text"), resource.get("blob")
                size = len(text.encode("utf-8")) if isinstance(text, str) else len(blob) * 3 // 4 if isinstance(blob, str) else 0
                items.append((resource["uri"], size))
    return items


def _context_stop_result(turn: AcpPromptTurn, text: str) -> AgentRunResult:
    """The result a turn records when it stopped before any planning or answer call."""
    return AgentRunResult(
        run_id=turn.run_id,
        session_id=turn.session_id,
        execution_mode=turn.execution_mode,
        status=AgentRunStatus.TERMINATED,
        final_state="TERMINATED",
        output_text=text,
        tool_calls=(),
        total_cost_usd=Decimal("0"),
        mutation_count=0,
        provider_keys_resolvable=(),
        stop_reason="cancelled",
    )


def _conversation_outcome(result: AgentRunResult) -> ConversationOutcome:
    if result.status is AgentRunStatus.COMPLETED:
        return ConversationOutcome.COMPLETED
    if result.status is AgentRunStatus.TERMINATED and result.stop_reason == "cancelled":
        return ConversationOutcome.CANCELLED
    if result.status is AgentRunStatus.AWAITING_APPROVAL:
        return ConversationOutcome.REJECTED
    return ConversationOutcome.FAILED


def _stop_reason(result: AgentRunResult) -> str:
    if result.status is AgentRunStatus.COMPLETED:
        return "end_turn"
    if result.status is AgentRunStatus.TERMINATED and result.stop_reason == "cancelled":
        return "cancelled"
    if result.stop_reason in _PLANNING_TERMINAL_STOP_REASONS or result.stop_reason in TEST_STOP_REASONS.values():
        return "end_turn"
    if (
        result.stop_reason in ("PLAN_NOT_FOUND_OR_EXPIRED", "DEPENDENCY_EVIDENCE_CHANGED", PLAN_STORE_UNAVAILABLE, WRITE_LINE_ENDINGS_MIXED)
        or result.stop_reason in _UNAPPLIED_PLAN_STOP_REASONS
    ):
        return "end_turn"
    if result.stop_reason in _VISIBLE_WORKSPACE_CONTEXT_FAILURES:
        return "end_turn"  # Zed hides a refused turn's text, and the person must read these candidates (Plan 12.13 Task 4)
    return "refusal"


def _prompt_result(stop_reason: str, result: AgentRunResult, control: TurnControl) -> dict[str, object]:
    """A prompt response for a turn that holds a run result (#268, MT-FU-2). ``_meta`` carries the run's own stop code
    and the turn's semantic settlement as finalization would report it when the response is built, so a check can tell
    a no-work turn from a completed one without reading prose. It is not a claim of canonical commit or delivery, and a
    response cannot vouch for its own later transport settlement: a teardown after this point still settles the turn
    as abandoned, and a turn whose final delivery was not sealed can still accept a cancel until finalization."""
    return {"stopReason": stop_reason, "_meta": {"runStopReason": result.stop_reason, "outcome": control.settlement.value}}


def _outbound_error_payload(run_id: str, exc: AcpOutboundError) -> Callable[[], dict[str, object]]:
    def payload() -> dict[str, object]:
        if isinstance(exc, AcpPeerResponseError):
            return {"run_id": run_id, "provenance": "peer", "reason": AcpErrorOutcome.CLIENT_REJECTED_OUTBOUND.value}
        return {"run_id": run_id, "code": exc.code, "message": exc.message}

    return payload


def _tool_call_payload(
    session_id: str, tool_call: AgentToolCall, tool_call_id: str, payload: Mapping[str, Mapping[str, object]]
) -> Callable[[], dict[str, object]]:
    def supply() -> dict[str, object]:
        return {
            "session_id": session_id,
            "tool_call_id": tool_call_id,
            "session_update": payload["update"]["sessionUpdate"],
            "tool_name": tool_call.tool_name,
            "status": payload["update"]["status"],
        }

    return supply
