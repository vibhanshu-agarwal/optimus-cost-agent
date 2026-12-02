from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from optimus.config.gateway import LOCAL_PROVIDER_KEY_NAMES
from optimus.gateway.client import GatewayRequest
from optimus.telemetry.events import TELEMETRY_EVENT_SCHEMA_VERSION, TelemetryEvent
from optimus.telemetry.observability import GatewayObservabilityExporter, TraceBatch
from tests.support.gateway_settings import LOOPBACK_GATEWAY_URL, gateway_settings


class FakeTransport:
    def __init__(self) -> None:
        self.requests: list[GatewayRequest] = []

    def post_json(self, request: GatewayRequest):
        self.requests.append(request)
        return {"accepted": True, "trace_batch_id": "trace-batch-1"}


def test_observability_export_posts_to_gateway_trace_endpoint(monkeypatch):
    for key in LOCAL_PROVIDER_KEY_NAMES:
        monkeypatch.delenv(key, raising=False)
    transport = FakeTransport()
    settings = gateway_settings()
    exporter = GatewayObservabilityExporter(settings=settings, transport=transport)
    event = TelemetryEvent.model_call(
        run_id="run-1",
        session_id="session-1",
        request_id="req-1",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        model="glm-5.2",
        model_version="2026-06-01",
        provider="glm",
        cache_hit=False,
        billing_units=10,
        cost_usd=Decimal("0.001"),
        latency_ms=20,
        prompt="hello",
        response="done",
        input_tokens=3,
        output_tokens=2,
    )

    response = exporter.export((event,))

    assert response == {"accepted": True, "trace_batch_id": "trace-batch-1"}
    assert transport.requests[0].url == f"{LOOPBACK_GATEWAY_URL}/v1/observability/traces"
    assert transport.requests[0].payload["events"][0]["run_id"] == "run-1"


def test_observability_export_does_not_require_local_provider_keys(monkeypatch):
    for key in LOCAL_PROVIDER_KEY_NAMES:
        monkeypatch.delenv(key, raising=False)
    transport = FakeTransport()
    settings = gateway_settings()
    exporter = GatewayObservabilityExporter(settings=settings, transport=transport)

    response = exporter.export(())

    assert response == {"accepted": True, "trace_batch_id": "trace-batch-1"}


def test_observability_export_sends_typed_batch_envelope_fields(monkeypatch):
    """Plan 11.5, Task 4: the Gateway's typed `GatewayTraceBatch` requires a
    non-empty `schema_version`/`batch_id` at the top level of the wire
    envelope; the agent-side exporter must always supply both, even for a
    zero-event flush."""
    for key in LOCAL_PROVIDER_KEY_NAMES:
        monkeypatch.delenv(key, raising=False)
    transport = FakeTransport()
    settings = gateway_settings()
    exporter = GatewayObservabilityExporter(settings=settings, transport=transport)

    exporter.export(())
    exporter.export(())

    first_payload = transport.requests[0].payload
    second_payload = transport.requests[1].payload
    assert first_payload["schema_version"] == TELEMETRY_EVENT_SCHEMA_VERSION
    assert isinstance(first_payload["batch_id"], str) and first_payload["batch_id"]
    assert first_payload["batch_id"] != second_payload["batch_id"]


def _event_payload(*, event_id: str, trace_id: str) -> dict[str, object]:
    return {
        "schema_version": "1.0",
        "event_id": event_id,
        "trace_id": trace_id,
        "parent_span_id": None,
        "kind": "model_call",
        "run_id": "run-1",
        "session_id": "session-1",
        "request_id": "req-1",
        "occurred_at": "2026-07-28T00:00:00+00:00",
        "gateway_request_id": "gw-1",
        "provider": "openrouter",
        "model": "glm-5.2",
        "billing_units": 3,
        "cost_usd": "0.001",
    }


def test_trace_batch_rejects_missing_identity_and_accepts_unknown_top_level():
    event = _event_payload(event_id="event-1", trace_id="trace-1")
    batch = TraceBatch.model_validate(
        {
            "schema_version": "1.0",
            "batch_id": "batch-1",
            "events": [event],
            "future_hint": {"enabled": True},
        }
    )
    assert batch.batch_id == "batch-1"
    with pytest.raises(ValidationError, match="event_id"):
        TraceBatch.model_validate({"schema_version": "1.0", "batch_id": "batch-1", "events": [{"kind": "model_call"}]})


def test_levelled_local_record_does_not_enter_gateway_export(tmp_path, capsys):
    from optimus.acp.debug_trace import DiagnosticLevel, acp_debug_log, configure_debug_trace
    from optimus.telemetry.fanout import TelemetryFanout
    from optimus.telemetry.jsonl import JsonlTelemetryWriter

    transport = FakeTransport()
    exporter = GatewayObservabilityExporter(settings=gateway_settings(), transport=transport)
    domain_path = tmp_path / "domain.jsonl"
    domain_sink = TelemetryFanout(
        jsonl_writer=JsonlTelemetryWriter(domain_path),
        redis_sink=lambda event: None,
        gateway_exporter=exporter,
        batch_size=1,
    )
    log_path = tmp_path / "local.ndjson"
    configure_debug_trace(enabled=True, log_path=log_path, minimum_level=DiagnosticLevel.INFO)

    acp_debug_log(
        location="test:local-only",
        message="local diagnostic marker",
        data={"token": "fixture-only-token"},  # pragma: allowlist secret
        level=DiagnosticLevel.INFO,
    )

    assert transport.requests == []
    raw = log_path.read_text(encoding="utf-8")
    assert "local diagnostic marker" in raw
    assert "fixture-only-token" not in raw
    assert capsys.readouterr().out == ""
    event = TelemetryEvent.error(
        run_id="run-control",
        session_id=None,
        request_id="req-control",
        occurred_at=datetime(2026, 7, 4, tzinfo=UTC),
        error_type="test_control",
        message="domain event control",
        disposition="recorded",
    )
    domain_sink(event)
    (request,) = transport.requests
    assert "domain event control" in domain_path.read_text(encoding="utf-8")
    assert "local diagnostic marker" not in domain_path.read_text(encoding="utf-8")
    assert request.url == f"{LOOPBACK_GATEWAY_URL}/v1/observability/traces"
    assert request.payload["events"] == [event.to_json_dict()]
    assert "local diagnostic marker" not in str(request.payload)
