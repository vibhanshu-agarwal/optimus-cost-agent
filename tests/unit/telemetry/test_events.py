from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from optimus.telemetry.events import TelemetryEvent, TelemetryEventKind
from optimus.telemetry.redaction import redact_for_telemetry


def test_model_call_event_contains_required_audit_fields():
    event = TelemetryEvent.model_call(
        run_id="run-1",
        session_id="session-1",
        request_id="req-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        model="glm-5.2",
        model_version="2026-06-01",
        provider="glm",
        cache_hit=True,
        billing_units=123,
        cost_usd=Decimal("0.0123"),
        latency_ms=250,
        prompt="hello",
        response="done with full model output",
        input_tokens=10,
        output_tokens=5,
    )

    payload = event.to_json_dict()

    assert payload["kind"] == TelemetryEventKind.MODEL_CALL.value
    assert payload["run_id"] == "run-1"
    assert payload["session_id"] == "session-1"
    assert payload["model"] == "glm-5.2"
    assert payload["model_version"] == "2026-06-01"
    assert payload["provider"] == "glm"
    assert payload["cache_hit"] is True
    assert payload["billing_units"] == 123
    assert payload["cost_usd"] == "0.0123"
    assert payload["latency_ms"] == 250
    assert payload["prompt"] == "hello"
    assert payload["response"] == "done with full model output"
    assert payload["input_tokens"] == 10
    assert payload["output_tokens"] == 5
    assert "response_summary" not in payload


def test_event_serialization_has_schema_and_correlation_ids():
    event = TelemetryEvent.model_call(
        run_id="run-1",
        session_id="session-1",
        request_id="req-1",
        occurred_at=datetime(2026, 7, 28, tzinfo=UTC),
        model="glm-5.2",
        model_version="v1",
        provider="openrouter",
        cache_hit=False,
        billing_units=3,
        cost_usd=Decimal("0.001"),
        latency_ms=10,
        prompt="hello",
        response="done",
        input_tokens=1,
        output_tokens=2,
    )
    payload = event.to_json_dict()
    assert payload["schema_version"] == "1.0"
    assert payload["event_id"]
    assert payload["trace_id"] == "run-1"
    assert payload["parent_span_id"] is None
    assert payload["gateway_request_id"] is None


def test_gateway_reconciliation_and_pricing_fallback_events_have_json_payloads():
    gateway_event = TelemetryEvent.gateway_usage(
        run_id="run-1",
        session_id="session-1",
        request_id="req-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        gateway_request_id="gw-1",
        provider="glm",
        provider_request_id="provider-req-1",
        cache_hit=False,
        billing_units=123,
        cost_usd=Decimal("0.0123"),
        service="responses",
        native_unit="tokens",
        model="glm-5.2",
        model_version="2026-06-01",
        price_snapshot_id="prices-2026-07-04",
    )
    reconciliation_event = TelemetryEvent.reconciliation(
        run_id="run-1",
        session_id="session-1",
        request_id="req-2",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        matched_gateway_request_ids=frozenset({"gw-1"}),
        missing_provider_usage_ids=frozenset(),
        missing_evidence_ids=frozenset(),
        evidence_cost_usd=Decimal("0.0123"),
        provider_cost_usd=Decimal("0.0123"),
        cost_delta_usd=Decimal("0"),
        reconciled=True,
    )
    fallback_event = TelemetryEvent.pricing_fallback(
        run_id="run-1",
        session_id="session-1",
        request_id="req-3",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        provider="glm",
        service="responses",
        native_unit="tokens",
        price_snapshot_id="prices-local-2026-07-04",
        reason="gateway_price_snapshot_unavailable",
    )

    assert gateway_event.to_json_dict()["kind"] == TelemetryEventKind.GATEWAY_USAGE.value
    assert gateway_event.to_json_dict()["cost_usd"] == "0.0123"
    assert gateway_event.to_json_dict()["provider_request_id"] == "provider-req-1"
    assert reconciliation_event.to_json_dict()["matched_gateway_request_ids"] == ["gw-1"]
    assert reconciliation_event.to_json_dict()["reconciled"] is True
    assert fallback_event.to_json_dict()["kind"] == TelemetryEventKind.PRICING_FALLBACK.value
    assert "cost_usd" not in fallback_event.to_json_dict()


def test_secret_values_are_redacted_from_event_payload():
    event = TelemetryEvent.tool_call(
        run_id="run-1",
        session_id=None,
        request_id="req-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        tool_name="web.search",
        parameters={
            "query": "pytest",
            "api_key": "secret-token",  # pragma: allowlist secret - deliberate redaction-test sentinel
            "nested": {"Authorization": "Bearer nested-token"},
        },
        result_summary="Authorization: Bearer result-token",
        latency_ms=10,
        policy_reason="USER_REQUESTED",
        authorization_outcome="ALLOW",
    )

    assert "secret-token" not in event.to_json_line()
    assert "nested-token" not in event.to_json_line()
    assert "result-token" not in event.to_json_line()
    assert "**********" in event.to_json_line()
    assert event.to_json_dict()["authorization_outcome"] == "ALLOW"


def test_error_event_redacts_secrets_embedded_in_message_text():
    event = TelemetryEvent.error(
        run_id="run-1",
        session_id=None,
        request_id="req-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        error_type="GatewayHttpError",
        message="OPTIMUS_API_KEY=opt-secret OPENAI_API_KEY=sk-secret api-key: abc123",
        disposition="fail_closed",
    )

    line = event.to_json_line()

    assert "opt-secret" not in line
    assert "sk-secret" not in line
    assert "abc123" not in line
    assert "OPTIMUS_API_KEY=**********" in line
    assert "OPENAI_API_KEY=**********" in line
    assert "api-key: **********" in line


def test_structured_provider_env_key_names_are_redacted_from_payload():
    event = TelemetryEvent.tool_call(
        run_id="run-1",
        session_id=None,
        request_id="req-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        tool_name="web.search",
        parameters={
            "OPENAI_API_KEY": "sk-structured",  # pragma: allowlist secret - deliberate redaction-test sentinel
            "OPTIMUS_API_KEY": "opt-structured",  # pragma: allowlist secret - deliberate redaction-test sentinel
            "api_key": "plain-secret",  # pragma: allowlist secret - deliberate redaction-test sentinel
            "input_tokens": 12,
        },
        result_summary="ok",
        latency_ms=10,
        policy_reason="USER_REQUESTED",
        authorization_outcome="ALLOW",
    )

    parameters = event.to_json_dict()["parameters"]

    assert parameters["OPENAI_API_KEY"] == "**********"
    assert parameters["OPTIMUS_API_KEY"] == "**********"
    assert parameters["api_key"] == "**********"
    assert parameters["input_tokens"] == 12
    assert "sk-structured" not in event.to_json_line()
    assert "opt-structured" not in event.to_json_line()
    assert "plain-secret" not in event.to_json_line()


def test_retry_decision_event_serializes_failure_classification():
    event = TelemetryEvent.retry_decision(
        run_id="run-1",
        session_id="session-1",
        request_id="req-1",
        occurred_at=datetime(2026, 7, 5, tzinfo=UTC),
        attempt=2,
        retry_count=1,
        failure_kind="transient",
        action="retry",
        delay_ms=1000,
        disposition="retrying",
    )

    payload = event.to_json_dict()

    assert event.kind is TelemetryEventKind.RETRY_DECISION
    assert payload["attempt"] == 2
    assert payload["failure_kind"] == "transient"
    assert payload["action"] == "retry"


def test_fitness_gate_event_serializes_gate_names_and_cost():
    event = TelemetryEvent.fitness_gate(
        run_id="run-1",
        session_id=None,
        request_id="req-1",
        occurred_at=datetime(2026, 7, 5, tzinfo=UTC),
        passed=False,
        required_gate_names=("tests", "coverage"),
        failed_gate_names=("coverage",),
        duration_ms=125,
        cost_usd=Decimal("0.000"),
    )

    payload = event.to_json_dict()

    assert event.kind is TelemetryEventKind.FITNESS_GATE
    assert payload["passed"] is False
    assert payload["failed_gate_names"] == ["coverage"]
    assert payload["cost_usd"] == "0.000"


def test_golden_task_event_serializes_expected_and_actual_outcome():
    event = TelemetryEvent.golden_task(
        run_id="run-1",
        session_id=None,
        request_id="golden-docstring",
        occurred_at=datetime(2026, 7, 5, tzinfo=UTC),
        task_id="docstring-single-function",
        passed=True,
        expected_mode="agent",
        actual_mode="agent",
        expected_tools=("file_reader", "write_file"),
        actual_tools=("file_reader", "write_file"),
        max_cost_usd=Decimal("0.012"),
        actual_cost_usd=Decimal("0.009"),
        expected_final_state="completed",
        actual_final_state="completed",
    )

    payload = event.to_json_dict()

    assert event.kind is TelemetryEventKind.GOLDEN_TASK
    assert payload["task_id"] == "docstring-single-function"
    assert payload["passed"] is True


def test_release_gate_event_redacts_secret_environment_details():
    event = TelemetryEvent.release_gate(
        run_id="run-1",
        session_id=None,
        request_id="release",
        occurred_at=datetime(2026, 7, 5, tzinfo=UTC),
        gate_name="one-key",
        passed=False,
        duration_ms=10,
        output_summary="OPENAI_API_KEY=sk-live leaked",
    )

    payload = event.to_json_dict()

    assert event.kind is TelemetryEventKind.RELEASE_GATE
    assert payload["gate_name"] == "one-key"
    assert "sk-live" not in payload["output_summary"]
    assert "**********" in payload["output_summary"]


def test_public_redaction_helper_masks_provider_key_assignments():
    payload = redact_for_telemetry({"stdout": "OPENAI_API_KEY=sk-live"})

    assert payload == {"stdout": "OPENAI_API_KEY=**********"}


def test_goal_loop_event_serializes_stop_reason_and_budget():
    event = TelemetryEvent.goal_loop(
        run_id="run-1",
        session_id="session-1",
        request_id="loop-1",
        occurred_at=datetime(2026, 7, 6, tzinfo=UTC),
        iteration=3,
        stop_reason="REPEATED_FAILURE",
        cost_usd_spent=Decimal("0.25"),
        max_budget_usd=Decimal("1.00"),
        summary="same failure repeated",
    )

    encoded = event.to_json_dict()

    assert encoded["kind"] == "goal_loop"
    assert encoded["stop_reason"] == "REPEATED_FAILURE"
    assert encoded["cost_usd_spent"] == "0.25"


def test_skill_invocation_event_serializes_manifest_hash_without_body():
    event = TelemetryEvent.skill_invocation(
        run_id="run-1",
        session_id=None,
        request_id="skill-1",
        occurred_at=datetime(2026, 7, 6, tzinfo=UTC),
        skill_name="pytest-debugging",
        manifest_hash="a" * 64,
        verdict="ALLOW",
        rule_id="skill.declared_tool_allowed",
        requested_tool="shell",
    )

    encoded = event.to_json_dict()

    assert encoded["kind"] == "skill_invocation"
    assert encoded["manifest_hash"] == "a" * 64
    assert "Run the narrow failing test" not in str(encoded)


def test_skill_selection_event_serializes_match_reasons():
    event = TelemetryEvent.skill_selection(
        run_id="run-1",
        session_id=None,
        request_id="run-1:skill-selection:pytest-debugging",
        occurred_at=datetime(2026, 7, 6, tzinfo=UTC),
        skill_name="pytest-debugging",
        manifest_hash="a" * 64,
        matched_reasons=("description", "glob:tests/**/*.py"),
    )

    encoded = event.to_json_dict()

    assert encoded["kind"] == "skill_selection"
    assert encoded["matched_reasons"] == ["description", "glob:tests/**/*.py"]


def test_agent_run_event_serializes_status_and_tool_trajectory():
    event = TelemetryEvent.agent_run(
        run_id="run-1",
        session_id=None,
        request_id="run-1:agent-run",
        occurred_at=datetime(2026, 7, 7, tzinfo=UTC),
        status="completed",
        final_state="COMPLETED",
        tool_names=("file_reader", "write_file"),
        total_cost_usd=Decimal("0.012"),
        mutation_count=1,
        stop_reason=None,
    )

    encoded = event.to_json_dict()

    assert encoded["kind"] == "agent_run"
    assert encoded["tool_names"] == ["file_reader", "write_file"]
    assert encoded["total_cost_usd"] == "0.012"


_ACP_SETTLEMENT_ALLOWED = frozenset(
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


def test_acp_turn_settlement_event_is_content_free_and_exact_fields():
    event = TelemetryEvent.acp_turn_settlement(
        run_id="session-1:3",
        session_id="session-1",
        request_id="session-1:3:settlement",
        occurred_at=datetime(2026, 8, 22, tzinfo=UTC),
        turn_seq=3,
        interruption_phase="transport_abandoned",
        settlement="transport_abandoned",
        final_delivery="partial",
        rpc_response_delivery="not_attempted",
        conversation_commit="not_committed",
        effect_state="none",
        provider_attempt_started=True,
        cost_complete=False,
        prior_history_flush=True,
        post_teardown=True,
    )
    assert event.kind is TelemetryEventKind.ACP_TURN_SETTLEMENT
    encoded = event.to_json_dict()
    assert encoded["kind"] == "acp_turn_settlement"
    assert encoded["session_id"] == "session-1"
    assert encoded["turn_seq"] == 3
    assert encoded["post_teardown"] is True
    payload_keys = set(event.payload)
    assert payload_keys == _ACP_SETTLEMENT_ALLOWED
    forbidden = (
        "prompt",
        "plan",
        "plan_text",
        "completion_text",
        "output_text",
        "tool_arguments",
        "tool_result",
        "credentials",
        "exception",
        "message",
        "stack",
        "OPTIMUS_API_KEY",
        "metadata",
    )
    blob = event.to_json_line()
    for name in forbidden:
        assert name not in event.payload
    assert "secret user text" not in blob
    assert "prompt" not in event.payload


def test_acp_turn_settlement_rejects_forbidden_payload_keys():
    import pytest
    from pydantic import ValidationError

    with pytest.raises((ValidationError, ValueError)):
        TelemetryEvent(
            kind=TelemetryEventKind.ACP_TURN_SETTLEMENT,
            run_id="r",
            session_id="s",
            request_id="req",
            occurred_at=datetime(2026, 8, 22, tzinfo=UTC),
            payload={
                "turn_seq": 1,
                "interruption_phase": "completed",
                "settlement": "completed",
                "final_delivery": "flushed",
                "rpc_response_delivery": "flushed",
                "conversation_commit": "committed",
                "effect_state": "none",
                "provider_attempt_started": False,
                "cost_complete": True,
                "prior_history_flush": False,
                "post_teardown": False,
                "prompt": "secret user text",
            },
        )


@pytest.mark.parametrize(
    ("factory", "details"),
    [
        (
            TelemetryEvent.model_call,
            dict(
                model="glm-5.2",
                model_version="v1",
                provider="glm",
                cache_hit=False,
                billing_units=3,
                cost_usd=Decimal("0.001"),
                latency_ms=10,
                prompt="hello",
                response="done",
                input_tokens=1,
                output_tokens=2,
            ),
        ),
        (
            TelemetryEvent.gateway_usage,
            dict(
                gateway_request_id="gw-1",
                provider="glm",
                cache_hit=False,
                billing_units=3,
                cost_usd=Decimal("0.001"),
                service="responses",
                native_unit="tokens",
                model="glm-5.2",
                model_version="v1",
            ),
        ),
        (
            TelemetryEvent.reconciliation,
            dict(
                matched_gateway_request_ids=frozenset({"gw-1"}),
                missing_provider_usage_ids=frozenset(),
                missing_evidence_ids=frozenset(),
                evidence_cost_usd=Decimal("0"),
                provider_cost_usd=Decimal("0"),
                cost_delta_usd=Decimal("0"),
                reconciled=True,
            ),
        ),
        (
            TelemetryEvent.pricing_fallback,
            dict(
                provider="glm",
                service="responses",
                native_unit="tokens",
                price_snapshot_id="prices-1",
                reason="gateway_price_snapshot_unavailable",
            ),
        ),
        (
            TelemetryEvent.tool_call,
            dict(
                tool_name="web.search",
                parameters={"query": "pytest"},
                result_summary="done",
                latency_ms=10,
                policy_reason="USER_REQUESTED",
                authorization_outcome="ALLOW",
            ),
        ),
        (
            TelemetryEvent.guardrail_audit,
            dict(tool_surface="shell", verdict="ALLOW", rule_id="tool.allowed", failed_checks=(), requires_human_approval=False),
        ),
        (TelemetryEvent.error, dict(error_type="GatewayHttpError", message="offline failure", disposition="fail_closed")),
        (
            TelemetryEvent.retry_decision,
            dict(attempt=2, retry_count=1, failure_kind="transient", action="retry", delay_ms=1000, disposition="retrying"),
        ),
        (
            TelemetryEvent.fitness_gate,
            dict(passed=True, required_gate_names=("tests",), failed_gate_names=(), duration_ms=10, cost_usd=Decimal("0")),
        ),
        (
            TelemetryEvent.golden_task,
            dict(
                task_id="docstring-single-function",
                passed=True,
                expected_mode="agent",
                actual_mode="agent",
                expected_tools=("file_reader",),
                actual_tools=("file_reader",),
                max_cost_usd=Decimal("0.012"),
                actual_cost_usd=Decimal("0.009"),
                expected_final_state="completed",
                actual_final_state="completed",
            ),
        ),
        (TelemetryEvent.release_gate, dict(gate_name="one-key", passed=True, duration_ms=10, output_summary="clean")),
        (TelemetryEvent.goal_loop, dict(iteration=3, stop_reason="COMPLETED", cost_usd_spent=Decimal("0.25"), summary="done")),
        (
            TelemetryEvent.agent_run,
            dict(
                status="completed",
                final_state="COMPLETED",
                tool_names=("file_reader",),
                total_cost_usd=Decimal("0.012"),
                mutation_count=0,
                stop_reason=None,
            ),
        ),
        (
            TelemetryEvent.skill_invocation,
            dict(
                skill_name="pytest-debugging",
                manifest_hash="a" * 64,
                verdict="ALLOW",
                rule_id="skill.declared_tool_allowed",
                requested_tool="shell",
            ),
        ),
        (
            TelemetryEvent.skill_selection,
            dict(skill_name="pytest-debugging", manifest_hash="a" * 64, matched_reasons=("description", "glob:tests/**/*.py")),
        ),
        (
            TelemetryEvent.acp_turn_settlement,
            dict(
                turn_seq=3,
                interruption_phase="transport_abandoned",
                settlement="transport_abandoned",
                final_delivery="partial",
                rpc_response_delivery="not_attempted",
                conversation_commit="not_committed",
                effect_state="none",
                provider_attempt_started=True,
                cost_complete=False,
                prior_history_flush=True,
                post_teardown=True,
            ),
        ),
    ],
)
def test_all_factory_trace_ids_match_run_id(factory, details):
    event = factory(
        run_id="correlation-run", session_id="session-1", request_id="request-1", occurred_at=datetime(2026, 7, 4, tzinfo=UTC), **details
    )
    assert event.trace_id == "correlation-run"
    assert event.to_json_dict()["trace_id"] == "correlation-run"
    assert event.run_id == "correlation-run"


def test_direct_trace_id_is_preserved_and_missing_trace_defaults():
    data = dict(
        kind=TelemetryEventKind.ERROR,
        run_id="run-1",
        session_id="session-1",
        request_id="request-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        payload={},
    )
    for supplied, expected in (({"trace_id": "direct-trace"}, "direct-trace"), ({}, "run-1"), ({"trace_id": ""}, "run-1")):
        event = TelemetryEvent.model_validate({**data, **supplied})
        assert event.trace_id == expected
        assert event.to_json_dict()["trace_id"] == expected
    with pytest.raises(ValidationError):
        TelemetryEvent.model_validate({key: value for key, value in data.items() if key != "run_id"})
    with pytest.raises(ValidationError):
        TelemetryEvent.model_validate({**data, "run_id": "", "trace_id": "explicit-trace"})
