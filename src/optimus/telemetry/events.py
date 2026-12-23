from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from optimus.telemetry.redaction import redact_for_telemetry
from optimus.telemetry.serialization import json_safe
from optimus_security.failure_facts import bounded, bounded_failure

TELEMETRY_EVENT_SCHEMA_VERSION = "1.0"


class TelemetryEventKind(StrEnum):
    MODEL_CALL = "model_call"
    TOOL_CALL = "tool_call"
    GATEWAY_USAGE = "gateway_usage"
    GUARDRAIL_AUDIT = "guardrail_audit"
    RECONCILIATION = "reconciliation"
    ERROR = "error"
    PRICING_FALLBACK = "pricing_fallback"
    RETRY_DECISION = "retry_decision"
    FITNESS_GATE = "fitness_gate"
    GOLDEN_TASK = "golden_task"
    RELEASE_GATE = "release_gate"
    GOAL_LOOP = "goal_loop"
    LOOP_RECOVERY = "loop_recovery"
    AUTO_ROUTING = "auto_routing"
    SKILL_SELECTION = "skill_selection"
    SKILL_INVOCATION = "skill_invocation"
    AGENT_RUN = "agent_run"
    ACP_TURN_SETTLEMENT = "acp_turn_settlement"


ACP_TURN_SETTLEMENT_PAYLOAD_KEYS = frozenset(
    {
        "turn_seq",
        "interruption_phase",
        "settlement",
        "final_delivery",
        "rpc_response_delivery",
        "conversation_commit",
        "effect_state",
        "provider_attempt_started",
        "cost_complete",
        "prior_history_flush",
        "post_teardown",
    }
)


class TelemetryEvent(BaseModel):
    """
    Represents a telemetry event capturing various types of system, tool, or service-related
    operations and metrics.

    This class is designed to encapsulate structured data for a range of telemetry event
    types such as model calls, retries, errors, audits, and usage breakdowns. Each event
    type encapsulates specific attributes aligned to the specific operational or diagnostic
    context. This information can be employed for analytics, troubleshooting, billing, or
    pipeline monitoring.

    :ivar model_config: Configuration for the model, ensuring it is immutable.
    :type model_config: ConfigDict
    :ivar kind: The type of telemetry event being captured.
    :type kind: TelemetryEventKind
    :ivar run_id: Globally unique identifier for the runtime or operation that triggered
        this event.
    :type run_id: str
    :ivar session_id: Identifier for the session during which the event occurred, if available.
    :type session_id: str | None
    :ivar request_id: Globally unique identifier for the specific request tied to this event.
    :type request_id: str
    :ivar occurred_at: The exact timestamp of when the event occurred.
    :type occurred_at: datetime
    :ivar payload: A dictionary containing additional event-specific data.
    :type payload: dict[str, Any]
    :ivar schema_version: The wire schema version for this event's correlation contract.
    :type schema_version: str
    :ivar event_id: Globally unique identifier for this specific event instance.
    :type event_id: str
    :ivar trace_id: Identifier correlating this event with other events in the same trace;
        defaults to ``run_id`` when not supplied.
    :type trace_id: str
    :ivar parent_span_id: Identifier of the parent span/event, if any.
    :type parent_span_id: str | None
    :ivar gateway_request_id: Identifier of the Gateway request associated with this event,
        if any, at the top level of the event envelope.
    :type gateway_request_id: str | None
    """

    model_config = ConfigDict(frozen=True)

    schema_version: str = Field(default=TELEMETRY_EVENT_SCHEMA_VERSION, min_length=1)
    event_id: str = Field(default_factory=lambda: uuid4().hex)
    trace_id: str = Field(min_length=1)
    parent_span_id: str | None = None
    kind: TelemetryEventKind
    run_id: str = Field(min_length=1)
    session_id: str | None
    request_id: str = Field(min_length=1)
    occurred_at: datetime
    gateway_request_id: str | None = None
    payload: dict[str, Any]

    @model_validator(mode="before")
    @classmethod
    def _default_trace_id_to_run_id(cls, data: Any) -> Any:
        if isinstance(data, dict) and not data.get("trace_id"):
            run_id = data.get("run_id")
            if run_id:
                data = {**data, "trace_id": run_id}
        return data

    @model_validator(mode="after")
    def _enforce_acp_turn_settlement_payload(self) -> TelemetryEvent:
        if self.kind is not TelemetryEventKind.ACP_TURN_SETTLEMENT:
            return self
        keys = frozenset(self.payload)
        if keys != ACP_TURN_SETTLEMENT_PAYLOAD_KEYS:
            extra = keys - ACP_TURN_SETTLEMENT_PAYLOAD_KEYS
            missing = ACP_TURN_SETTLEMENT_PAYLOAD_KEYS - keys
            raise ValueError(
                "ACP_TURN_SETTLEMENT payload must be exactly the content-free field set; "
                f"extra={sorted(extra)!r} missing={sorted(missing)!r}"
            )
        return self

    @classmethod
    def model_call(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        model: str,
        model_version: str | None,
        provider: str,
        cache_hit: bool,
        billing_units: int,
        cost_usd: Decimal,
        latency_ms: int,
        prompt: str,
        response: str,
        input_tokens: int,
        output_tokens: int,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.MODEL_CALL,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "model": model,
                "model_version": model_version,
                "provider": provider,
                "cache_hit": cache_hit,
                "billing_units": billing_units,
                "cost_usd": cost_usd,
                "latency_ms": latency_ms,
                "prompt": prompt,
                "response": response,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
            },
        )

    @classmethod
    def gateway_usage(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        gateway_request_id: str,
        provider: str,
        provider_request_id: str | None = None,
        cache_hit: bool,
        billing_units: int,
        cost_usd: Decimal,
        service: str,
        native_unit: str,
        model: str | None,
        model_version: str | None,
        price_snapshot_id: str | None = None,
        turn_seq: int | None = None,
        post_teardown: bool = False,
    ) -> TelemetryEvent:
        """Settled Gateway usage for one accounting attempt.

        Carries only provider-reported fields plus caller-supplied attribution
        (``service``/``native_unit``); there is no additional balance estimate
        here -- ``cost_usd`` and ``billing_units`` are the sole settled amounts.
        After transport teardown, callers may tag ``turn_seq`` / ``post_teardown``
        for append-only late usage (Plan 11.25); those flags never revise
        conversation session cost.
        """
        payload: dict[str, Any] = {
            "gateway_request_id": gateway_request_id,
            "provider": provider,
            "provider_request_id": provider_request_id,
            "cache_hit": cache_hit,
            "billing_units": billing_units,
            "cost_usd": cost_usd,
            "service": service,
            "native_unit": native_unit,
            "model": model,
            "model_version": model_version,
            "price_snapshot_id": price_snapshot_id,
        }
        if turn_seq is not None:
            payload["turn_seq"] = turn_seq
        if post_teardown:
            payload["post_teardown"] = True
        return cls(
            kind=TelemetryEventKind.GATEWAY_USAGE,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload=payload,
        )

    @classmethod
    def reconciliation(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        matched_gateway_request_ids: frozenset[str],
        missing_provider_usage_ids: frozenset[str],
        missing_evidence_ids: frozenset[str],
        evidence_cost_usd: Decimal,
        provider_cost_usd: Decimal,
        cost_delta_usd: Decimal,
        reconciled: bool,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.RECONCILIATION,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "matched_gateway_request_ids": sorted(matched_gateway_request_ids),
                "missing_provider_usage_ids": sorted(missing_provider_usage_ids),
                "missing_evidence_ids": sorted(missing_evidence_ids),
                "evidence_cost_usd": evidence_cost_usd,
                "provider_cost_usd": provider_cost_usd,
                "cost_delta_usd": cost_delta_usd,
                "reconciled": reconciled,
            },
        )

    @classmethod
    def pricing_fallback(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        provider: str,
        service: str,
        native_unit: str,
        price_snapshot_id: str,
        reason: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.PRICING_FALLBACK,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "provider": provider,
                "service": service,
                "native_unit": native_unit,
                "price_snapshot_id": price_snapshot_id,
                "reason": reason,
            },
        )

    @classmethod
    def tool_call(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        tool_name: str,
        parameters: dict[str, Any],
        result_summary: str,
        latency_ms: int,
        policy_reason: str,
        authorization_outcome: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.TOOL_CALL,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "tool_name": tool_name,
                "parameters": parameters,
                "result_summary": result_summary,
                "latency_ms": latency_ms,
                "policy_reason": policy_reason,
                "authorization_outcome": authorization_outcome,
            },
        )

    @classmethod
    def guardrail_audit(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        tool_surface: str,
        verdict: str,
        rule_id: str,
        failed_checks: tuple[str, ...],
        requires_human_approval: bool,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.GUARDRAIL_AUDIT,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "tool_surface": tool_surface,
                "verdict": verdict,
                "rule_id": rule_id,
                "failed_checks": failed_checks,
                "requires_human_approval": requires_human_approval,
            },
        )

    @classmethod
    def error(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        error_type: str,
        message: str,
        disposition: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.ERROR,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={"error_type": error_type, "message": message, "disposition": disposition},
        )

    @classmethod
    def retry_decision(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        attempt: int,
        retry_count: int,
        failure_kind: str,
        action: str,
        delay_ms: int,
        disposition: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.RETRY_DECISION,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "attempt": attempt,
                "retry_count": retry_count,
                "failure_kind": failure_kind,
                "action": action,
                "delay_ms": delay_ms,
                "disposition": disposition,
            },
        )

    @classmethod
    def fitness_gate(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        passed: bool,
        required_gate_names: tuple[str, ...],
        failed_gate_names: tuple[str, ...],
        duration_ms: int,
        cost_usd: Decimal,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.FITNESS_GATE,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "passed": passed,
                "required_gate_names": required_gate_names,
                "failed_gate_names": failed_gate_names,
                "duration_ms": duration_ms,
                "cost_usd": cost_usd,
            },
        )

    @classmethod
    def golden_task(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        task_id: str,
        passed: bool,
        expected_mode: str,
        actual_mode: str,
        expected_tools: tuple[str, ...],
        actual_tools: tuple[str, ...],
        max_cost_usd: Decimal,
        actual_cost_usd: Decimal,
        expected_final_state: str,
        actual_final_state: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.GOLDEN_TASK,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "task_id": task_id,
                "passed": passed,
                "expected_mode": expected_mode,
                "actual_mode": actual_mode,
                "expected_tools": expected_tools,
                "actual_tools": actual_tools,
                "max_cost_usd": max_cost_usd,
                "actual_cost_usd": actual_cost_usd,
                "expected_final_state": expected_final_state,
                "actual_final_state": actual_final_state,
            },
        )

    @classmethod
    def release_gate(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        gate_name: str,
        passed: bool,
        duration_ms: int,
        output_summary: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.RELEASE_GATE,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "gate_name": gate_name,
                "passed": passed,
                "duration_ms": duration_ms,
                "output_summary": output_summary,
            },
        )

    @classmethod
    def goal_loop(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        iteration: int,
        stop_reason: str,
        cost_usd_spent: Decimal,
        summary: str,
        max_budget_usd: Decimal | None = None,
    ) -> TelemetryEvent:
        payload: dict[str, Any] = {"iteration": iteration, "stop_reason": stop_reason, "cost_usd_spent": cost_usd_spent}
        # An evaluation caller's explicit cap only; a product loop has no dollar bound, so the key is
        # absent rather than implying one (Plan 12.2 Task 11).
        if max_budget_usd is not None:
            payload["max_budget_usd"] = max_budget_usd
        payload["summary"] = summary
        return cls(
            kind=TelemetryEventKind.GOAL_LOOP,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload=payload,
        )

    @classmethod
    def loop_recovery(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        record: str,
        signal: str,
        planning_step: int,
        decision: str | None = None,
        escalation: tuple[str, str, bool] | None = None,
    ) -> TelemetryEvent:
        """One interactive loop detection, escalation (#397) or check-in decision (Plan 12.3). Content-free: the
        signal is a fixed kind, never a path, tool, argument or reply text. A granted escalation adds its
        ``(from_model, to_model, notice_delivered)``."""
        payload: dict[str, Any] = {"record": record, "signal": signal, "planning_step": planning_step}
        if decision is not None:
            payload["decision"] = decision
        if escalation is not None:
            payload["from_model"], payload["to_model"], payload["notice_delivered"] = escalation
        return cls(
            kind=TelemetryEventKind.LOOP_RECOVERY,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload=payload,
        )

    @classmethod
    def auto_routing(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        record: dict[str, Any],
    ) -> TelemetryEvent:
        """One Auto turn's routing record (Plan 12.4 Task 5). Content-free: fixed kinds, tiers, a confidence band and the
        model ID, never the prompt, the classifier's input or answer text, or a confidence value."""
        return cls(
            kind=TelemetryEventKind.AUTO_ROUTING,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload=dict(record),
        )

    @classmethod
    def agent_run(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        status: str,
        final_state: str,
        tool_names: tuple[str, ...],
        total_cost_usd: Decimal,
        mutation_count: int,
        stop_reason: str | None,
        edit_failure_code: str | None = None,
        plan_store_operation: str | None = None,
        plan_store_error_type: str | None = None,
        matched_skills: tuple[str, ...] = (),
        execution_mode: str = "AGENT",
        generation_scope: str = "FILE_MUTATION",
        rigor_level: str = "MEDIUM",
        user_approval_id: str = "unauthorized_direct_run",
        assumption_count: int = 0,
    ) -> TelemetryEvent:
        failure = bounded_failure({"class": plan_store_error_type}) if plan_store_error_type is not None else None
        return cls(
            kind=TelemetryEventKind.AGENT_RUN,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "status": status,
                "final_state": final_state,
                "tool_names": tool_names,
                "total_cost_usd": total_cost_usd,
                "mutation_count": mutation_count,
                "stop_reason": stop_reason,
                "edit_failure_code": edit_failure_code,
                "plan_store_operation": bounded(plan_store_operation, frozenset({"load", "decode", "save"})),
                "plan_store_error_type": failure["class"] if failure is not None else None,
                "matched_skills": matched_skills,
                "execution_mode": execution_mode,
                "generation_scope": generation_scope,
                "rigor_level": rigor_level,
                "user_approval_id": user_approval_id,
                "assumption_count": assumption_count,
            },
        )

    @classmethod
    def skill_invocation(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        skill_name: str,
        manifest_hash: str,
        verdict: str,
        rule_id: str,
        requested_tool: str,
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.SKILL_INVOCATION,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "skill_name": skill_name,
                "manifest_hash": manifest_hash,
                "verdict": verdict,
                "rule_id": rule_id,
                "requested_tool": requested_tool,
            },
        )

    @classmethod
    def skill_selection(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        skill_name: str,
        manifest_hash: str,
        matched_reasons: tuple[str, ...],
    ) -> TelemetryEvent:
        return cls(
            kind=TelemetryEventKind.SKILL_SELECTION,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "skill_name": skill_name,
                "manifest_hash": manifest_hash,
                "matched_reasons": matched_reasons,
            },
        )

    @classmethod
    def acp_turn_settlement(
        cls,
        *,
        run_id: str,
        session_id: str | None,
        request_id: str,
        occurred_at: datetime,
        turn_seq: int,
        interruption_phase: str,
        settlement: str,
        final_delivery: str,
        rpc_response_delivery: str,
        conversation_commit: str,
        effect_state: str,
        provider_attempt_started: bool,
        cost_complete: bool,
        prior_history_flush: bool,
        post_teardown: bool,
    ) -> TelemetryEvent:
        """Content-free ACP turn settlement evidence (Plan 11.25 Task 9).

        Carries only settlement vocabulary fields — never prompt, plan, completion,
        tool I/O, credentials, or exception text.
        """
        return cls(
            kind=TelemetryEventKind.ACP_TURN_SETTLEMENT,
            run_id=run_id,
            trace_id=run_id,
            session_id=session_id,
            request_id=request_id,
            occurred_at=occurred_at,
            payload={
                "turn_seq": turn_seq,
                "interruption_phase": interruption_phase,
                "settlement": settlement,
                "final_delivery": final_delivery,
                "rpc_response_delivery": rpc_response_delivery,
                "conversation_commit": conversation_commit,
                "effect_state": effect_state,
                "provider_attempt_started": provider_attempt_started,
                "cost_complete": cost_complete,
                "prior_history_flush": prior_history_flush,
                "post_teardown": post_teardown,
            },
        )

    def to_json_dict(self) -> dict[str, Any]:
        encoded = {
            "schema_version": self.schema_version,
            "event_id": self.event_id,
            "trace_id": self.trace_id,
            "parent_span_id": self.parent_span_id,
            "kind": self.kind.value,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "request_id": self.request_id,
            "occurred_at": self.occurred_at.isoformat(),
            "gateway_request_id": self.gateway_request_id,
            **self.payload,
        }
        return json_safe(redact_for_telemetry(encoded))

    def to_json_line(self) -> str:
        return json.dumps(self.to_json_dict(), sort_keys=True, separators=(",", ":"), default=_json_default)


def _json_default(value: object) -> str:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"{type(value).__name__} is not JSON serializable")
