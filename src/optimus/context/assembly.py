"""Host prompt assembly for an attached Context Engine (Plan 12.2 Task 9).

Design spec 4.2, 7 and 8; Task 1 contracts 5. An attached turn has three separate inputs:

- the current prompt, which is the task;
- the selection text: the current prompt, the exact head and tail turns and every protected record.
  It alone selects workspace files and skills. A summary or an omitted turn never selects anything,
  so a follow-up that refers only to dropped context gets no file hint (a disclosed limitation);
- the conversation envelope: the rendered view, model history only, with every protected record
  exact, plans inert and any summary inside its host wrapper.

`AttachedTurn` captures the turn's history, strategy and checkpoint synchronously, before any await a
setter could interleave with. It then prepares the view off the event loop. A view the engine cannot
build is checked by `probe_floor`, a pure measure of the full committed history plus the provisional
current prompt. At most `CONVERSATION_MAX_BYTES` falls back to the full history; anything larger is
refused with nothing dispatched, and the caller keeps the thread OPEN. As the runner's `ContextPacker`,
the turn fits every complete request to the route's usable input, repacking the view of the same
captured history within finite repack and maintenance allowances.

The admitted context and its digest never change after admission. A stored plan is bound to that
digest, so applying it reuses the admitted request, never a newly summarized view.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from context_engine import (
    STRATEGIES,
    HistoryRevision,
    HistorySnapshot,
    MaintenanceRequest,
    MaintenanceResult,
    OrdinaryTurn,
    PreparedView,
    StrategyParameters,
    SummaryCheckpoint,
    ViewLimits,
    publish_checkpoint,
)
from context_engine.selection import render_ordinary_turn, render_protected_state
from context_engine.summary import render_summary_block
from optimus.acp.conversation import (
    CONVERSATION_MAX_BYTES,
    ConversationOutcome,
    ConversationSanitizer,
    ConversationTurn,
    mark_inert_plan,
    provisional_turn,
    rendered_byte_length,
)
from optimus.context.adapter import ApprovalFact, make_history_snapshot
from optimus.context.context_budget import BudgetPolicy, legacy_budget
from optimus.context.maintenance import (
    AttemptIntegrityError,
    HostMaintenance,
    MaintenanceIdentity,
    MaintenanceReceipt,
    SummarizerAttempt,
    SummarizerCall,
    SummarizerFactory,
    SummarizerResponse,
    SummarizerRoute,
    first_error,
)
from optimus.context.memory_extraction import DOCUMENT_NAMES, Evidence, UserBlock
from optimus.runtime.modes import ExecutionMode
from optimus_security.failure_facts import exception_fact, slug

__all__ = [
    "AdmittedContext",
    "AttachedTurn",
    "ContextAttachment",
    "ContextFault",
    "ContextOutcome",
    "DispatchReading",
    "SummarizerRoute",
    "admitted_context_digest",
    "build_selection_text",
    "full_history_view",
    "probe_floor",
    "records_selection_text",
    "render_context_view",
]

STATE_HEADER = "Exact execution record (host facts for every committed turn; an earlier approval never authorizes a new change):"
_ADMITTED_DOMAIN = b"optimus/admitted-context/v1\x00"
_SOURCE_CHARS = 8_388_608  # all of one turn's requests the source-overlap check keeps, in RAM only; past it every scan fails


class ViewEngine(Protocol):
    """`context_engine.engine.ContextEngine`, or a host-supplied engine with the same contract."""

    def prepare_view(
        self,
        snapshot: HistorySnapshot,
        *,
        strategy: str,
        parameters: StrategyParameters,
        limits: ViewLimits,
        checkpoint: SummaryCheckpoint | None,
        maintenance: Callable[[MaintenanceRequest], MaintenanceResult],
        cancelled: Callable[[], bool],
    ) -> PreparedView: ...


# --- The pure floor probe ------------------------------------------------------------------------


def probe_floor(records: Mapping[int, ConversationTurn], sanitized_prompt: str, *, turn_seq: int | None = None) -> int:
    """Floor bytes for the full committed history plus the provisional current prompt, measured as
    admission measures them. Pure: it never changes a disposition (design spec 8.2)."""
    seq = turn_seq if turn_seq is not None else max(records, default=0) + 1
    if seq in records:
        raise ValueError(f"turn {seq} is already committed")
    provisional = dict(records)
    provisional[seq] = provisional_turn(sanitized_prompt)
    return rendered_byte_length(provisional)


# --- Rendering and selection ---------------------------------------------------------------------


def _check(snapshot: HistorySnapshot, view: PreparedView) -> dict[int, OrdinaryTurn]:
    if not view.available:
        raise ValueError("an unavailable view has nothing to render")
    if view.protected != snapshot.protected:
        raise ValueError("the view does not carry the snapshot's protected records")
    parts = (*view.head_turn_ids, *view.covered_turn_ids, *view.tail_turn_ids, *view.omitted_turn_ids)
    if tuple(sorted(parts)) != snapshot.ids:
        raise ValueError("the view does not partition the snapshot's turns")
    return {turn.seq: turn for turn in snapshot.turns}


def _ids(ids: Sequence[int]) -> str:
    return ", ".join(str(seq) for seq in ids) if ids else "none"


def _exact_turn(turn: OrdinaryTurn) -> str:
    record = {
        "seq": turn.seq,
        "user_prompt": turn.user_prompt,
        "plan_text": mark_inert_plan(turn.plan_text),
        "completion_text": turn.completion_text,
    }
    return json.dumps(record, ensure_ascii=False, separators=(",", ":"))


def render_context_view(snapshot: HistorySnapshot, view: PreparedView) -> str:
    """The model-facing history for a view: every protected record exact, a manifest of which turns
    are exact, summarized or omitted, then the exact head, the wrapped summary and the exact tail."""
    by_seq = _check(snapshot, view)
    lines = [STATE_HEADER, *(render_protected_state(state) for state in view.protected)]
    exact = (*view.head_turn_ids, *view.tail_turn_ids)
    lines.append(
        f"View: exact turns: {_ids(exact)}; summarized turns: {_ids(view.covered_turn_ids)}; omitted turns: {_ids(view.omitted_turn_ids)}."
    )
    lines.extend(_exact_turn(by_seq[seq]) for seq in view.head_turn_ids)
    if view.checkpoint is not None:
        lines.append(render_summary_block(view.checkpoint))
    lines.extend(_exact_turn(by_seq[seq]) for seq in view.tail_turn_ids)
    return "\n".join(lines)


def build_selection_text(prompt: str, snapshot: HistorySnapshot, view: PreparedView) -> str:
    """What selects workspace files and skills: the current prompt first, then the exact turns'
    ordinary text, then every protected record. Never summary text, never an omitted turn.

    A turn that did not complete selects with its prompt and plan only: its completion text is the host's own stop, refusal, failure
    or cancellation notice, never content the person or a completed answer settled (Plan 12.13 Task 4, Codex round 120: an
    ambiguity stop listed every candidate, and the retry then required them all). Selection only: the records and the model's view
    of the history are unchanged."""
    by_seq = _check(snapshot, view)
    outcome = {state.seq: state.outcome for state in snapshot.protected}
    parts = [prompt]
    for seq in (*view.head_turn_ids, *view.tail_turn_ids):
        turn = by_seq[seq]
        completion = turn.completion_text if outcome[seq] == ConversationOutcome.COMPLETED.value else ""
        parts.extend(text for text in (turn.user_prompt, turn.plan_text, completion) if text)
    parts.extend(render_protected_state(state) for state in view.protected)
    return "\n".join(parts)


def records_selection_text(prompt: str, records: Mapping[int, ConversationTurn]) -> str:
    """#555: what selects workspace files on an engine-absent turn: each committed turn's prompt and plan, and its completion only
    when it completed (the attached rule, Codex round 120), then the prompt, in the order main's envelope gives them. The canonical
    values, never the JSON envelope, where a newline is written as a backslash and an n and reads like a path separator (#701 F4)."""
    parts: list[str] = []
    for seq in sorted(records):
        turn = records[seq]
        completion = turn.completion_text if turn.outcome is ConversationOutcome.COMPLETED else ""
        parts.extend(text for text in (turn.user_prompt, turn.plan_text, completion) if text)
    return "\n".join((*parts, prompt))


def full_history_view(snapshot: HistorySnapshot) -> PreparedView:
    """Every committed turn exact: the stated fallback when the engine cannot build a view."""
    return PreparedView((), snapshot.ids, None, snapshot.protected, (), (), True, None)


# --- The admitted context ------------------------------------------------------------------------


def _frame(*parts: bytes) -> bytes:
    return b"".join(len(part).to_bytes(8, "big") + part for part in parts)


def admitted_context_digest(
    *,
    mode: ExecutionMode,
    strategy: str,
    applied: str,
    revision: HistoryRevision,
    parameters_digest: str,
    registry_hash: str,
    model_id: str,
    estimator_id: str,
    current_prompt: str,
    selection_text: str,
    conversation_envelope: str,
) -> str:
    """The identity a stored plan is bound to: host-rendered sanitized bytes and the policy and
    revision identities they came from, never a summarizer's claim."""
    fields = (
        mode.value,
        strategy,
        applied,
        revision.session_key,
        str(revision.generation),
        str(revision.last_committed_seq),
        revision.digest,
        parameters_digest,
        registry_hash,
        model_id,
        estimator_id,
        current_prompt,
        selection_text,
        conversation_envelope,
    )
    return hashlib.sha256(_ADMITTED_DOMAIN + _frame(*(field.encode("utf-8") for field in fields))).hexdigest()


@dataclass(frozen=True, slots=True)
class AdmittedContext:
    """What one attached turn was admitted with. `applied` is `view` or `full_history` (fallback)."""

    mode: ExecutionMode
    strategy: str
    applied: str
    revision: HistoryRevision
    view: PreparedView
    current_prompt: str
    selection_text: str
    conversation_envelope: str
    digest: str


@dataclass(frozen=True, slots=True)
class DispatchReading:
    """One planning/answer input actually sent: its estimated size and that request's usable input
    capacity (design spec 8.4)."""

    tokens: int
    capacity: int
    planning_round: int | None = None  # the planning loop's round and attempt, for /why (Plan 12.13, frozen case E09)
    attempt: int | None = None

    @staticmethod
    def largest(readings: Sequence[DispatchReading]) -> DispatchReading | None:
        """The meter reading for a turn: the largest input sent, the smaller capacity on a tie; None
        when nothing was sent, so no reading is fabricated."""
        if not readings:
            return None
        return max(readings, key=lambda reading: (reading.tokens, -reading.capacity))


# The engine's fixed unavailable reasons, mapped to a bounded diagnostic vocabulary. A reason not
# listed here is reported as "other", never verbatim (Codex CP3 ruling M2).
_REASON_CATEGORIES = {
    "source exceeds limit": "capacity",
    "exact authority exceeds history capacity": "capacity",
    "history capacity too small for a summary": "capacity",
    "maintenance input exceeded": "capacity",
    "turn exceeds maintenance input": "capacity",
    "maintenance unavailable": "maintenance_unavailable",
    "maintenance allowance exceeded": "maintenance_unavailable",
    "maintenance failed": "maintenance_failed",
    "summary exceeds bound": "summary_rejected",
    "summary malformed": "summary_rejected",
}
FAULT_CATEGORIES = frozenset({*_REASON_CATEGORIES.values(), "config_error", "engine_error", "maintenance_error", "other"})
# A fault's bounded subtype beside its broad category (Codex round 13 finding 2): the engine reason's slug, the
# summarizer's maintenance status or finish status, or an exception's class. Never text.
_FAULT_DETAIL = re.compile(r"[A-Za-z0-9_]{1,80}")
_MAINTENANCE_STATUSES = frozenset({"completed", "failed", "cancelled", "unsupported", "unavailable", "allowance_exhausted"})
_FINISH_STATUSES = frozenset({"stop", "length", "content_filter", "tool_calls", "error"})


@dataclass(frozen=True, slots=True)
class ContextFault:
    """Why an attached view was not built, content-free (Codex CP3 ruling M2): the phase (`prepare`
    for the admitted view, `repack` for a smaller one) and a bounded category. It never carries
    exception text, history, a summary, a credential or the engine's reason string."""

    phase: Literal["prepare", "repack"]
    category: str
    detail: str | None = None

    def __post_init__(self) -> None:
        if self.phase not in {"prepare", "repack"} or self.category not in FAULT_CATEGORIES:
            raise ValueError("a context fault needs a known phase and category")
        if self.detail is not None and not _FAULT_DETAIL.fullmatch(self.detail):
            raise ValueError("a context fault's detail is a bounded subtype, never text")


@dataclass(frozen=True, slots=True)
class ContextOutcome:
    """How preparing a turn's context ended. `unavailable` and `cancelled` dispatch nothing."""

    kind: Literal["view", "fallback", "unavailable", "cancelled"]
    reason: str | None = None
    floor_bytes: int | None = None
    route_stopped: bool = False
    """A summary call's failure proved the shared experimental route stopped (#400); selects user text only."""


# --- Attachment configuration --------------------------------------------------------------------


@dataclass(frozen=True)
class ContextAttachment:
    """A configured attached Context Engine for new sessions.

    Every bound is explicit: the attached source class and per-turn record reservation (D2, measured
    before activation), the policy history allocation and maintenance bounds in `limits`, the
    planning/answer route's usable input and its verified estimator, and a finite repack allowance.
    Every ordinary launch constructs one from the shipped registry and the shared numeric policy
    (``optimus.acp.context_attachment.ordinary_attachment``, Plan 12.2 closure); Stage C builds its own.
    """

    engine: ViewEngine
    parameters: StrategyParameters
    limits: ViewLimits
    source_max_bytes: int
    record_reservation_bytes: int
    usable_input_tokens: int
    estimate_request: Callable[[str], int]
    registry_hash: str
    model_id: str
    summarizer: SummarizerFactory | None
    summarizer_route: SummarizerRoute | None
    record_receipt: Callable[[MaintenanceReceipt], None]
    max_repacks: int
    initial_strategy: str = "compaction"
    pack_budget: BudgetPolicy | None = None  # Plan 12.14: None keeps the legacy pack budget on usable_input_tokens

    def __post_init__(self) -> None:
        if not isinstance(self.parameters, StrategyParameters) or not isinstance(self.limits, ViewLimits):
            raise ValueError("an attachment needs StrategyParameters and ViewLimits")
        if self.source_max_bytes <= 0:
            raise ValueError("the attached source limit must be positive")
        if not 0 <= self.record_reservation_bytes < self.source_max_bytes:
            raise ValueError("the record reservation must be below the source limit")
        if self.usable_input_tokens <= 0 or self.max_repacks < 0:
            raise ValueError("usable input must be positive and the repack allowance finite")
        if self.initial_strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy {self.initial_strategy!r}")
        if self.summarizer is not None and self.summarizer_route is None:
            raise ValueError("a summarizer needs its exact route identity")


# --- One attached turn ---------------------------------------------------------------------------


class _TurnMaintenance:
    """The engine's maintenance callback for one turn, with a finite turn-wide call allowance shared
    by the admitted view and every repack. Without a summarizer, nothing is ever called."""

    def __init__(self, host: HostMaintenance | None, allowance: int) -> None:
        self._host = host
        self._allowance = allowance
        self.calls = 0
        self.raised = False
        self.last_status: str | None = None
        self.last_finish: str | None = None

    @property
    def route_stopped(self) -> bool:
        """Whether a call this turn proved the shared experimental route stopped (#400)."""
        return self._host is not None and self._host.route_stopped

    @property
    def remaining(self) -> int:
        """Calls this turn may still make, for the engine's whole-plan preflight."""
        return max(0, self._allowance - self.calls)

    def __call__(self, request: MaintenanceRequest) -> MaintenanceResult:
        if self._host is None:
            return MaintenanceResult(summary_text=None, attempt_ids=(), status="unavailable", finish_status=None)
        if self.calls >= self._allowance:
            return MaintenanceResult(summary_text=None, attempt_ids=(), status="allowance_exhausted", finish_status=None)
        self.calls += 1
        try:
            result = self._host(request)
        except BaseException:
            # Lets the engine boundary tell a host maintenance failure from an engine fault.
            self.raised = True
            raise
        self.last_status, self.last_finish = result.status, result.finish_status
        return result

    def failure_detail(self) -> str:
        """Why the engine's last maintenance call failed, bounded: its status, or for a completed call its finish
        status (a length-capped summary is ``finish_length``), or ``empty_summary``."""
        status = self.last_status
        if status is None:
            return "no_call"
        if status != "completed":
            return "status_" + (status if status in _MAINTENANCE_STATUSES else "other")
        finish = self.last_finish
        if finish == "stop":
            return "empty_summary"
        return "finish_" + ("none" if finish is None else finish if finish in _FINISH_STATUSES else "other")


class AttachedTurn:
    """One attached turn: captured settings and history, its view, and the runner's `ContextPacker`."""

    def __init__(
        self,
        *,
        attachment: ContextAttachment,
        session_key: str,
        records: Mapping[int, ConversationTurn],
        approvals: Mapping[int, tuple[ApprovalFact, ...]],
        generation: int,
        sanitizer: ConversationSanitizer,
        strategy: str,
        mode: ExecutionMode,
        checkpoint: SummaryCheckpoint | None,
        current_prompt: str,
        turn_seq: int,
        cancelled: Callable[[], bool],
        deliver_notice: Callable[[str], bool] | None = None,
        record_receipt: Callable[[MaintenanceReceipt], None] | None = None,
        record_integrity_failure: Callable[[MaintenanceReceipt], None] | None = None,
    ) -> None:
        if strategy not in STRATEGIES:
            raise ValueError(f"unknown strategy {strategy!r}")
        self._attachment = attachment
        self._session_key = session_key
        self._records = records
        self._approvals = approvals
        self._generation = generation
        self._sanitizer = sanitizer
        self._strategy = strategy
        self._mode = mode
        self._checkpoint = checkpoint
        self._current_prompt = current_prompt
        self._turn_seq = turn_seq
        self._cancelled = cancelled
        # A turn without a notice channel can deliver no required notice, so it sends nothing that needs one.
        self._deliver_notice = deliver_notice if deliver_notice is not None else (lambda text: False)
        self._dispatches: list[DispatchReading] = []
        self._preparations: list[tuple[int, bool]] = []  # (planning round, whether it fitted), each request prepared, for `/why`
        self._contexts: list[Any] = []  # every automatic context the runner reported, for `/why` (Plan 12.13)
        # Plan 12.11: what this turn sent, kept in RAM for the memory source-overlap check only, and its bound summarizer.
        self._dispatched: list[str] = []
        self._source_chars = 0  # everything the turn sent, kept or not
        self._memory_call: SummarizerCall | None = None
        self._memory_identity: MaintenanceIdentity | None = None
        self._context_paths: tuple[str, ...] | None = None  # every file the automatic context delivered, once the runner reports it
        self._context_unattributed = False  # the runner reported context text with no file behind it
        # The turn's own receipt sink (its session's settlement), alongside the attachment's.
        self._record_receipt = record_receipt
        # Told of a receipt the attachment's ledger refused, so the turn's settlement never reads complete.
        self._record_integrity_failure = record_integrity_failure
        self._sink_error: BaseException | None = None
        self._snapshot: HistorySnapshot | None = None
        self._maintenance: _TurnMaintenance | None = None
        self._view: PreparedView | None = None
        self._envelope = ""
        self._fallback = False
        self._faults: list[ContextFault] = []
        self._faults_lock = threading.Lock()
        self.admitted: AdmittedContext | None = None
        self.candidate: SummaryCheckpoint | None = None
        self.repacks = 0
        self.memory: Any = None  # Plan 12.10: this turn's context index, set by the host when the session has one

    @classmethod
    def capture(
        cls,
        *,
        attachment: ContextAttachment,
        session_key: str,
        records: Mapping[int, ConversationTurn],
        approvals: Mapping[int, Sequence[ApprovalFact]],
        generation: int,
        sanitizer: ConversationSanitizer,
        strategy: str,
        mode: ExecutionMode,
        checkpoint: SummaryCheckpoint | None,
        current_prompt: str,
        turn_seq: int,
        cancelled: Callable[[], bool],
        deliver_notice: Callable[[str], bool] | None = None,
        record_receipt: Callable[[MaintenanceReceipt], None] | None = None,
        record_integrity_failure: Callable[[MaintenanceReceipt], None] | None = None,
    ) -> AttachedTurn:
        """Copy everything the turn depends on now, before any await: later commits and setters
        cannot reach it. Approval facts of a turn that never committed are left out."""
        committed = dict(records)
        return cls(
            attachment=attachment,
            session_key=session_key,
            records=committed,
            approvals={seq: tuple(facts) for seq, facts in approvals.items() if seq in committed},
            generation=generation,
            sanitizer=sanitizer,
            strategy=strategy,
            mode=mode,
            checkpoint=checkpoint,
            current_prompt=current_prompt,
            turn_seq=turn_seq,
            cancelled=cancelled,
            deliver_notice=deliver_notice,
            record_receipt=record_receipt,
            record_integrity_failure=record_integrity_failure,
        )

    def bind_attachment(self, attachment: ContextAttachment) -> None:
        """An Auto turn's own attachment: the selected model's limits on the launch's base (Plan 12.4 Task 4). Bound
        once classification has chosen the model, before preparation; the captured history and settings are kept."""
        if self._snapshot is not None:
            raise RuntimeError("an attached turn's attachment is bound before the turn is prepared")
        self._attachment = attachment

    def escalate_attachment(self, target: ContextAttachment) -> None:
        """A prepared turn moves to its escalation model mid-turn (#397). What is measured in the target's tokens is
        taken from it: the request estimator and capacity, and the history limits, which come from the same estimator
        ratio, so `fit()`'s overflow and a repack's view cost share one unit. The turn keeps its own parameters (whose
        digest keys its checkpoint), summarizer, captured history and admission (its digest stays the turn's historical
        identity), maintenance allowance, repacks and dispatch readings."""
        self._attachment = dataclasses.replace(
            self._attachment,
            model_id=target.model_id,
            estimate_request=target.estimate_request,
            usable_input_tokens=target.usable_input_tokens,
            limits=target.limits,
        )

    @property
    def model_id(self) -> str:
        return self._attachment.model_id

    @property
    def estimate_request(self) -> Callable[[str], int]:
        return self._attachment.estimate_request

    @property
    def usable_input_tokens(self) -> int:
        return self._attachment.usable_input_tokens

    @property
    def pack_budget(self) -> BudgetPolicy:
        """The pack's budget, computed for the route bound before preparation. Escalation keeps it: the pack is not rebuilt."""
        budget = self._attachment.pack_budget
        return budget if budget is not None else BudgetPolicy("legacy", legacy_budget(self._attachment.usable_input_tokens), None)

    @property
    def strategy(self) -> str:
        """The strategy captured at admission; a later setter never changes it."""
        return self._strategy

    @property
    def maintenance_calls(self) -> int:
        return self._maintenance.calls if self._maintenance is not None else 0

    @property
    def route_stopped(self) -> bool:
        """Whether a summary call this turn, in preparation or in any repack, proved the shared experimental route
        stopped (#400; Codex round 41). The context-fit exits read it to choose their text; nothing else does."""
        return self._maintenance is not None and self._maintenance.route_stopped

    @property
    def fallback(self) -> bool:
        return self._fallback

    def take_faults(self) -> tuple[ContextFault, ...]:
        """The faults recorded since the last call, for the host's content-free diagnostic."""
        with self._faults_lock:
            faults, self._faults = tuple(self._faults), []
        return faults

    def _fault(self, phase: Literal["prepare", "repack"], category: str, detail: str | None = None) -> None:
        with self._faults_lock:
            self._faults.append(ContextFault(phase, category, detail))

    def prepare(self) -> ContextOutcome:
        """Build the snapshot and the turn's view. Synchronous: call it off the event loop."""
        snapshot = make_history_snapshot(
            session_key=self._session_key,
            generation=self._generation,
            records=self._records,
            approvals=self._approvals,
            sanitizer=self._sanitizer,
        )
        self._snapshot = snapshot
        attachment = self._attachment
        host = None
        if attachment.summarizer is not None and attachment.summarizer_route is not None:
            route = attachment.summarizer_route
            identity = MaintenanceIdentity(
                session_id=self._session_key,
                turn_seq=self._turn_seq,
                model_id=route.model_id,
                role=route.role,
                route=route.route,
                reasoning=route.reasoning,
                quantizations=route.quantizations,
                strategy=self._strategy,
                revision_digest=snapshot.revision.digest,
                registry_hash=attachment.registry_hash,
            )
            try:
                call = attachment.summarizer(identity, self._deliver_notice)
            except Exception as exc:  # noqa: BLE001 - a summarizer that cannot bind this identity makes no call
                # Nothing was sent, so nothing is owed; the turn proceeds without summaries and the
                # operator sees a content-free config fault (Codex CP3 ruling R5 and M2).
                self._fault("prepare", "config_error", exception_fact(exc)["class"])
            else:
                self._memory_call, self._memory_identity = call, identity
                host = HostMaintenance(
                    call=call,
                    sanitizer=self._sanitizer,
                    identity=identity,
                    record_receipt=self._receipt_sink,
                    cancelled=self._cancelled,
                )
        self._maintenance = _TurnMaintenance(host, attachment.parameters.max_maintenance_calls)
        if self._cancelled():
            return ContextOutcome("cancelled")
        view = self._prepare_view(attachment.limits.history_input_tokens, self._checkpoint, phase="prepare")
        if self._cancelled():
            return ContextOutcome("cancelled")
        if view.available:
            self.candidate = view.checkpoint
            self._admit("view", view)
            return ContextOutcome("view")
        floor = probe_floor(self._records, self._current_prompt, turn_seq=self._turn_seq)
        stopped = self._maintenance.route_stopped
        if floor > CONVERSATION_MAX_BYTES:
            return ContextOutcome("unavailable", reason=view.reason, floor_bytes=floor, route_stopped=stopped)
        self._fallback = True
        self._admit("full_history", full_history_view(snapshot))
        return ContextOutcome("fallback", reason=view.reason, floor_bytes=floor, route_stopped=stopped)

    def _prepare_view(
        self, history_tokens: int, checkpoint: SummaryCheckpoint | None, *, phase: Literal["prepare", "repack"]
    ) -> PreparedView:
        assert self._snapshot is not None and self._maintenance is not None
        # The remaining turn-wide allowance travels in the limits, never the parameters, so a repack
        # keeps the parameters digest and can reuse this turn's summary (release supplement V3).
        limits = dataclasses.replace(
            self._attachment.limits, history_input_tokens=history_tokens, maintenance_calls_remaining=self._maintenance.remaining
        )
        self._maintenance.raised = False
        try:
            view = self._attachment.engine.prepare_view(
                self._snapshot,
                strategy=self._strategy,
                parameters=self._attachment.parameters,
                limits=limits,
                checkpoint=checkpoint,
                maintenance=self._maintenance,
                cancelled=self._cancelled,
            )
        except Exception as exc:  # noqa: BLE001 - an engine fault is an unavailable view, never a closed thread
            if self._sink_error is not None:
                # Recording a paid attempt failed (for example a conflicting receipt): an accounting
                # integrity error, surfaced rather than hidden as a fallback (Fable CP3 review MAJOR-3).
                raise self._sink_error from exc
            if isinstance(exc, AttemptIntegrityError):
                # A summarizer attempt the Gateway's report cannot attribute: an integrity error,
                # surfaced like a receipt conflict, never hidden as a fallback (Fable CP3 correction
                # review MINOR-1).
                raise
            self._fault(phase, "maintenance_error" if self._maintenance.raised else "engine_error", exception_fact(exc)["class"])
            return PreparedView((), (), None, self._snapshot.protected, (), (), False, "engine fault")
        if self._sink_error is not None:
            raise self._sink_error  # an engine that swallowed the failure still cannot hide it
        if not view.available and view.reason != "cancelled":  # a cancelled turn is not a fault
            self._fault(phase, _REASON_CATEGORIES.get(view.reason or "", "other"), self._reason_detail(view.reason))
        return view

    def _reason_detail(self, reason: str | None) -> str:
        """The engine reason's own bounded subtype: for a failed maintenance call, why it failed; otherwise the
        listed reason's slug, so a malformed and an oversized summary, or each capacity cause, stay apart."""
        if reason == "maintenance failed" and self._maintenance is not None:
            return self._maintenance.failure_detail()
        return slug(reason) if reason in _REASON_CATEGORIES else "other"

    def _admit(self, applied: str, view: PreparedView) -> None:
        assert self._snapshot is not None
        envelope = render_context_view(self._snapshot, view)
        selection = build_selection_text(self._current_prompt, self._snapshot, view)
        attachment = self._attachment
        digest = admitted_context_digest(
            mode=self._mode,
            strategy=self._strategy,
            applied=applied,
            revision=self._snapshot.revision,
            parameters_digest=attachment.parameters.digest,
            registry_hash=attachment.registry_hash,
            model_id=attachment.model_id,
            estimator_id=attachment.limits.estimator_id,
            current_prompt=self._current_prompt,
            selection_text=selection,
            conversation_envelope=envelope,
        )
        self.admitted = AdmittedContext(
            mode=self._mode,
            strategy=self._strategy,
            applied=applied,
            revision=self._snapshot.revision,
            view=view,
            current_prompt=self._current_prompt,
            selection_text=selection,
            conversation_envelope=envelope,
            digest=digest,
        )
        self._view, self._envelope = view, envelope

    def checkpoint_to_publish(self, *, current_generation: int, cancelled: bool) -> SummaryCheckpoint | None:
        """The admitted view's checkpoint, if it may be published now: same committed revision and
        parameters, not cancelled. A repack's checkpoint is never published."""
        if self.candidate is None or self._snapshot is None or current_generation != self._generation:
            return None
        published = publish_checkpoint(
            self.candidate,
            current_revision=self._snapshot.revision,
            current_parameters_digest=self._attachment.parameters.digest,
            cancelled=cancelled,
        )
        return self.candidate if published else None

    # --- ContextPacker ---------------------------------------------------------------------------

    def fit(self, build: Callable[[str], str], *, smaller_next: bool = False) -> str | None:
        """The complete request to send, fitted to the route's usable input, or None.

        A full-history fallback is only checked. A view is repacked from the same captured snapshot
        to a smaller history budget, at most `max_repacks` times and within the turn's maintenance
        allowance; the admitted context is unchanged.

        `smaller_next`: the caller has a smaller pack to try next. For a pack with added one-line entries that comes before a shorter
        history, whose summary is paid for and can stop the route (Plan 12.22 v2, Codex CP2)."""
        if self.admitted is None or self._view is None:
            raise RuntimeError("fit() before an admitted view")
        estimate, usable = self._attachment.estimate_request, self._attachment.usable_input_tokens
        text = build(self._envelope)
        over = estimate(text) - usable
        if over <= 0:
            return text
        if self._fallback or (smaller_next and self.memory is not None and self.memory.added_entries()):
            return None
        view = self._view
        for _ in range(self._attachment.max_repacks):
            if self._cancelled():
                return None
            budget = self._view_cost(view) - over
            if budget < 0:
                return None
            self.repacks += 1
            view = self._prepare_view(budget, view.checkpoint or self._checkpoint, phase="repack")
            if not view.available:
                return None
            assert self._snapshot is not None
            envelope = render_context_view(self._snapshot, view)
            text = build(envelope)
            over = estimate(text) - usable
            if over <= 0:
                self._view, self._envelope = view, envelope
                return text
        return None

    def _receipt_sink(self, receipt: MaintenanceReceipt) -> None:
        # Both sinks are offered the receipt even if the first refuses it, so neither the ledger nor the
        # settlement loses a charge because the other failed; the first failure is then raised as the
        # integrity error it is (Codex CP3 correction ruling C2). A ledger refusal is also reported to the
        # settlement, which would otherwise never learn of it and read complete (Fable CP3 correction-2
        # review MINOR-1).
        errors: list[Exception] = []
        ledger_refused = False
        for sink, is_ledger in ((self._attachment.record_receipt, True), (self._record_receipt, False)):
            if sink is None:
                continue
            try:
                sink(receipt)
            except Exception as exc:  # noqa: BLE001 - offered to both sinks first
                errors.append(exc)
                ledger_refused = ledger_refused or is_ledger
        if ledger_refused and self._record_integrity_failure is not None:
            self._record_integrity_failure(receipt)
        if errors:
            error = first_error(errors)
            if self._sink_error is None:
                self._sink_error = error
            raise error

    def record_dispatch(self, text: str, *, planning_round: int | None = None, attempt: int | None = None) -> None:
        """The runner is sending `text` as a complete planning/answer request now."""
        self._dispatches.append(
            DispatchReading(
                tokens=self._attachment.estimate_request(text),
                capacity=self._attachment.usable_input_tokens,
                planning_round=planning_round,
                attempt=attempt,
            )
        )
        # Every request of the turn is kept, whole: a file shown only in the first planning round is still source text at the
        # end (Codex CP2 review 2, finding 7). Past the bound none is dropped silently: the sources are marked lost.
        self._source_chars += len(text)
        if self._source_chars <= _SOURCE_CHARS:
            self._dispatched.append(text)

    def memory_sources(self) -> tuple[str, ...] | None:
        """What this turn sent besides the user's own words (files, tool results, index passages, earlier answers): the text a
        memory must never copy. RAM only, for the source-overlap check (Plan 12.11). Only the user's own slot is taken out,
        once: a file or tool result that holds the same words keeps them (Codex CP2 review 1, finding 3). None when the turn
        sent more than could be kept: then nothing can be shown not to copy it, and every candidate's scans fail."""
        if self._source_chars > _SOURCE_CHARS:
            return None
        prompt = self._current_prompt
        return tuple(text if not prompt else "".join(text.rpartition(prompt)[::2]) for text in self._dispatched)

    def covered_user_blocks(self, checkpoint: SummaryCheckpoint) -> tuple[UserBlock, ...]:
        """The raw user text of the turns a published summary covers, from this turn's committed snapshot (Plan 12.11
        compaction): extraction reads these, never the summary. A turn missing from the snapshot gives nothing."""
        if self._snapshot is None:
            return ()
        turns = {turn.seq: turn for turn in self._snapshot.turns}
        session = self._snapshot.revision.session_key
        return tuple(
            UserBlock(f"turn:{hashlib.sha256(session.encode()).hexdigest()[:16]}:{seq}:user", turns[seq].user_prompt)
            for seq in checkpoint.covered_turn_ids
            if seq in turns and turns[seq].user_prompt.strip()
        )

    def record_context(self, context: Any) -> None:
        """The runner reports each automatic workspace or index context it attached (Plan 12.11): every file it delivered, the
        ones the task named and the ones retrieval chose alike (Codex CP2 review 2, finding 5), a file shown only by its signature
        or description too (review 3, finding 3). Context text with no file behind it cannot be attributed, and counts as never
        reported."""
        self._contexts.append(context)
        self._attribute(context)

    def _attribute(self, context: Any) -> None:
        delivered = (*context.prioritized_paths, *getattr(context, "file_sha256s", {}), *getattr(context, "shown_paths", ()))
        if context.text and not delivered:
            self._context_unattributed = True
        self._context_paths = (*(self._context_paths or ()), *delivered)

    def record_fit_retry(self) -> Any:
        """Plan 12.15: the grown pack did not fit the route, so the legacy pack from the same preparation was used. The index records it
        (its manifest becomes that pack's), and its context replaces the grown pack's here, so lineage and `/why` describe the files the
        request actually carried, never the grown pack's (Codex CP3). Returns that context (None without one): its hashes are the files
        the request showed, which Agent's edit guard reads (Fable review of the CP3 fix)."""
        legacy = self.memory.record_fit_retry() if self.memory is not None else None
        if legacy is None or not self._contexts:
            return legacy
        self._contexts[-1] = legacy  # the retry replaces the context this turn's one preparation reported
        self._context_paths, self._context_unattributed = None, False
        for context in self._contexts:
            self._attribute(context)
        return legacy

    def memory_lineage(self, run_id: str) -> tuple[Evidence, ...]:
        """What this turn carried that the host cannot trace to the turn's own tool calls (Codex CP2 review 1, finding 4):
        earlier turns, which may pass on a directive; automatically attached documents; or context never reported, whose lineage
        is unknown. Each taints an agent lesson."""
        found = []
        if self._context_paths is None or self._context_unattributed:
            found.append(Evidence(f"{run_id}:context:unreported", "inherited"))
        elif any(DOCUMENT_NAMES.search(path.replace("\\", "/")) for path in self._context_paths):
            found.append(Evidence(f"{run_id}:context:documents", "inherited"))
        if self._records or self._checkpoint is not None:
            found.append(Evidence(f"{run_id}:context:history", "inherited"))
        return tuple(found)

    def memory_hooks(self) -> tuple[Callable[..., SummarizerResponse], Callable[[str, str, SummarizerAttempt, str | None], None]] | None:
        """The turn's bound summarizer and a receipt sink for a memory call's attempts (Plan 12.11 Task 3): the same route,
        identity and settlement as the turn's summaries, with the memory purpose on every receipt. None without a summarizer."""
        call, identity = self._memory_call, self._memory_identity
        if call is None or identity is None:
            return None

        def record(_turn_id: str, purpose: str, attempt: SummarizerAttempt, finish_status: str | None) -> None:
            self._receipt_sink(
                MaintenanceReceipt(
                    identity=identity,
                    stage="summarization",
                    attempt_id=attempt.attempt_id,
                    gateway_request_id=attempt.gateway_request_id,
                    outcome=attempt.outcome,
                    cost_usd=attempt.cost_usd,
                    finish_status=finish_status,
                    covered_turn_ids=(),
                    recorded_at=datetime.now(UTC),
                    provider_request_id=attempt.provider_request_id,
                    http_status=attempt.http_status,
                    provider=attempt.provider,
                    resolved_provider=attempt.resolved_provider,
                    resolved_model=attempt.resolved_model,
                    gateway_usage=attempt.gateway_usage,
                    purpose=purpose,
                    reasoning=attempt.reasoning,
                )
            )

        return call, record

    def contexts(self) -> tuple[Any, ...]:
        return tuple(self._contexts)

    def dispatch_readings(self) -> tuple[DispatchReading, ...]:
        return tuple(self._dispatches)

    def record_preparation(self, planning_round: int, *, fitted: bool) -> None:
        """The planning loop prepared one request for `planning_round`, whether or not it fitted or was then sent."""
        self._preparations.append((planning_round, fitted))

    def preparations(self) -> tuple[tuple[int, bool], ...]:
        return tuple(self._preparations)

    def largest_dispatch(self) -> DispatchReading | None:
        return DispatchReading.largest(self._dispatches)

    def _view_cost(self, view: PreparedView) -> int:
        """A view's history cost as the engine allocates it: authority, exact turns and the summary
        reserve, under the view estimator."""
        assert self._snapshot is not None
        estimate = self._attachment.limits.estimate_history
        by_seq = {turn.seq: turn for turn in self._snapshot.turns}
        cost = sum(estimate(render_protected_state(state)) for state in view.protected)
        cost += sum(estimate(render_ordinary_turn(by_seq[seq])) for seq in (*view.head_turn_ids, *view.tail_turn_ids))
        if view.checkpoint is not None:
            cost += min(self._attachment.parameters.summary_output_tokens, self._attachment.limits.maintenance_output_tokens)
        return cost
