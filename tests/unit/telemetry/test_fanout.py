from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from optimus.telemetry.events import TelemetryEvent
from optimus.telemetry.fanout import TelemetryFanout
from optimus.telemetry.jsonl import JsonlTelemetryWriter
from optimus.telemetry.observability import TraceDeliveryState
from optimus.telemetry.redis_adapter import RedisTelemetryAdapter
from optimus.telemetry.redis_sink import RedisTelemetryEventSink


class FakeRedisTelemetryClient:
    """Minimal async double satisfying `RedisTelemetryClient` for wiring tests."""

    def __init__(self) -> None:
        self.commands: list[tuple[object, ...]] = []

    async def execute_command(self, *args: object):
        self.commands.append(args)
        return "OK"

    async def hset(self, key: str, mapping: dict[str, str]):
        self.commands.append(("HSET", key, mapping))
        return len(mapping)

    async def hsetnx(self, key: str, field: str, value: str):
        return 1

    async def hget(self, key: str, field: str):
        return None

    async def hdel(self, key: str, *fields: str):
        return 0

    async def expire(self, key: str, ttl_seconds: int):
        return True


class RecordingExporter:
    """Test double for the Gateway export seam: records every batch it is given."""

    def __init__(self) -> None:
        self.batches: list[tuple[TelemetryEvent, ...]] = []

    def export(self, events: tuple[TelemetryEvent, ...]) -> dict[str, object]:
        self.batches.append(events)
        return {
            "trace_batch_id": f"batch-{len(self.batches)}",
            "trace_ids": [],
            "delivery_state": "delivered",
            "retry_count": 0,
            "final_disposition": "delivered",
        }


class RecordingRedisSinkSpy:
    """Wraps a real event sink, recording every event forwarded to it exactly once.

    Delegates to the wrapped sink so the spy also exercises the real
    ``RedisTelemetryEventSink`` dispatch/no-op behavior per event kind -- it only
    adds an independent, order-preserving record of what ``TelemetryFanout``
    actually forwarded to the Redis-sink slot.
    """

    def __init__(self, wrapped: Callable[[TelemetryEvent], None]) -> None:
        self._wrapped = wrapped
        self.events: list[TelemetryEvent] = []

    def __call__(self, event: TelemetryEvent) -> None:
        self.events.append(event)
        self._wrapped(event)


class RaisingExporter:
    """Test double simulating a Gateway export transport/timeout failure."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.batches: list[tuple[TelemetryEvent, ...]] = []

    def export(self, events: tuple[TelemetryEvent, ...]) -> dict[str, object]:
        self.batches.append(events)
        raise self._exc


def _submit(operation):
    """Seam 2 B: the sink requires an owner submission seam; tests run the factory inline."""
    import asyncio

    return asyncio.run(operation())


def _model_call_event(*, run_id: str = "run-1", request_id: str = "req-1") -> TelemetryEvent:
    return TelemetryEvent.model_call(
        run_id=run_id,
        session_id="session-1",
        request_id=request_id,
        occurred_at=datetime(2026, 7, 29, tzinfo=UTC),
        model="glm-5.2",
        model_version=None,
        provider="glm",
        cache_hit=False,
        billing_units=1,
        cost_usd=Decimal("0.001"),
        latency_ms=10,
        prompt="hi",
        response="there",
        input_tokens=1,
        output_tokens=1,
    )


def _tool_call_event(*, run_id: str = "run-1") -> TelemetryEvent:
    return TelemetryEvent.tool_call(
        run_id=run_id,
        session_id="session-1",
        request_id="req-tool",
        occurred_at=datetime(2026, 7, 29, tzinfo=UTC),
        tool_name="write_file",
        parameters={"path": "a.py"},
        result_summary="wrote 1 file",
        latency_ms=5,
        policy_reason="allowed",
        authorization_outcome="ALLOW",
    )


def _error_event(*, run_id: str = "run-1") -> TelemetryEvent:
    return TelemetryEvent.error(
        run_id=run_id,
        session_id="session-1",
        request_id="req-error",
        occurred_at=datetime(2026, 7, 29, tzinfo=UTC),
        error_type="GatewayHttpError",
        message="temporary outage",
        disposition="retried",
    )


def _retry_decision_event(*, run_id: str = "run-1") -> TelemetryEvent:
    return TelemetryEvent.retry_decision(
        run_id=run_id,
        session_id="session-1",
        request_id="req-retry",
        occurred_at=datetime(2026, 7, 29, tzinfo=UTC),
        attempt=2,
        retry_count=1,
        failure_kind="transient",
        action="retry",
        delay_ms=100,
        disposition="retrying",
    )


def _guardrail_audit_event(*, run_id: str = "run-1") -> TelemetryEvent:
    return TelemetryEvent.guardrail_audit(
        run_id=run_id,
        session_id="session-1",
        request_id="req-policy",
        occurred_at=datetime(2026, 7, 29, tzinfo=UTC),
        tool_surface="write_file",
        verdict="ALLOW",
        rule_id="rule-1",
        failed_checks=(),
        requires_human_approval=False,
    )


def _agent_run_event(*, run_id: str = "run-1") -> TelemetryEvent:
    return TelemetryEvent.agent_run(
        run_id=run_id,
        session_id="session-1",
        request_id="req-final",
        occurred_at=datetime(2026, 7, 29, tzinfo=UTC),
        status="completed",
        final_state="COMPLETED",
        tool_names=("write_file",),
        total_cost_usd=Decimal("0.003"),
        mutation_count=1,
        stop_reason=None,
    )


def _fanout(tmp_path, exporter, *, batch_size: int = 10) -> tuple[TelemetryFanout, JsonlTelemetryWriter, RedisTelemetryEventSink]:
    writer = JsonlTelemetryWriter(tmp_path / "telemetry.jsonl")
    redis_sink = RedisTelemetryEventSink(RedisTelemetryAdapter(client=FakeRedisTelemetryClient()), submit=_submit)
    fanout = TelemetryFanout(
        jsonl_writer=writer,
        redis_sink=redis_sink,
        gateway_exporter=exporter,
        batch_size=batch_size,
    )
    return fanout, writer, redis_sink


def test_fanout_batches_gateway_export_at_configured_size(tmp_path):
    writer = JsonlTelemetryWriter(tmp_path / "telemetry.jsonl")
    redis_sink = RedisTelemetryEventSink(RedisTelemetryAdapter(client=FakeRedisTelemetryClient()), submit=_submit)
    recording_exporter = RecordingExporter()
    event_one = _model_call_event(request_id="req-1")
    event_two = _model_call_event(request_id="req-2")

    fanout = TelemetryFanout(
        jsonl_writer=writer,
        redis_sink=redis_sink,
        gateway_exporter=recording_exporter,
        batch_size=2,
    )
    fanout(event_one)
    assert recording_exporter.batches == []
    fanout(event_two)
    assert len(recording_exporter.batches) == 1
    fanout.flush()
    assert all(event.run_id == "run-1" for event in recording_exporter.batches[0])
    # flush() is a no-op once the buffer has already been drained by the auto-flush above.
    assert len(recording_exporter.batches) == 1


def test_fanout_flush_is_a_noop_when_no_events_are_buffered(tmp_path):
    fanout, _writer, _redis_sink = _fanout(tmp_path, RecordingExporter())

    fanout.flush()

    assert fanout.delivery_results == []


def test_fanout_writes_every_event_kind_to_local_sinks_exactly_once(tmp_path):
    writer = JsonlTelemetryWriter(tmp_path / "telemetry.jsonl")
    real_redis_sink = RedisTelemetryEventSink(RedisTelemetryAdapter(client=FakeRedisTelemetryClient()), submit=_submit)
    redis_spy = RecordingRedisSinkSpy(real_redis_sink)
    fanout = TelemetryFanout(
        jsonl_writer=writer,
        redis_sink=redis_spy,
        gateway_exporter=RecordingExporter(),
        batch_size=10,
    )

    events = (
        _model_call_event(),
        _tool_call_event(),
        _error_event(),
        _retry_decision_event(),
        _guardrail_audit_event(),
        _agent_run_event(),
    )
    for event in events:
        fanout(event)

    jsonl_lines = writer.path.read_text(encoding="utf-8").splitlines()
    assert len(jsonl_lines) == len(events)
    written_kinds = [event.kind.value for event in events]
    assert [f'"kind":"{kind}"' in line for kind, line in zip(written_kinds, jsonl_lines, strict=True)] == [True] * len(events)

    # Step-1 binding constraint: the Redis sink receives every model/tool/error/
    # retry/policy/final event exactly once, matching the same set and order as
    # the JSONL writer above -- not just the subset (MODEL_CALL/AGENT_RUN/
    # GATEWAY_USAGE) that RedisTelemetryEventSink itself acts on internally.
    assert redis_spy.events == list(events)
    assert [event.kind for event in redis_spy.events] == [event.kind for event in events]


def test_fanout_isolates_gateway_export_failure_and_records_failed_delivery_result(tmp_path):
    exporter = RaisingExporter(TimeoutError("gateway unreachable"))
    fanout, writer, _redis_sink = _fanout(tmp_path, exporter, batch_size=10)
    event_one = _model_call_event()

    fanout(event_one)
    assert fanout.delivery_results == []
    fanout.flush()

    assert len(fanout.delivery_results) == 1
    assert fanout.delivery_results[0].delivery_state is TraceDeliveryState.FAILED
    # Local sinks already have the event; the export failure never unwinds that.
    assert writer.path.read_text(encoding="utf-8").count("\n") == 1


def test_fanout_export_failure_never_raises_out_of_call_or_flush(tmp_path):
    exporter = RaisingExporter(TimeoutError("gateway unreachable"))
    fanout, _writer, _redis_sink = _fanout(tmp_path, exporter, batch_size=1)

    # batch_size=1 triggers the auto-flush synchronously inside __call__; it must not raise.
    fanout(_model_call_event())

    assert len(fanout.delivery_results) == 1
    assert fanout.delivery_results[0].delivery_state is TraceDeliveryState.FAILED


class MalformedResponseExporter:
    """Test double simulating a Gateway response that does not parse as a `TraceExportResult`."""

    def export(self, events: tuple[TelemetryEvent, ...]) -> dict[str, object]:
        return {"accepted": True}


def test_fanout_treats_a_malformed_gateway_response_as_a_failed_delivery(tmp_path):
    fanout, _writer, _redis_sink = _fanout(tmp_path, MalformedResponseExporter(), batch_size=1)

    fanout(_model_call_event())

    assert len(fanout.delivery_results) == 1
    assert fanout.delivery_results[0].delivery_state is TraceDeliveryState.FAILED
    assert "gateway_export_response_invalid" in fanout.delivery_results[0].final_disposition


def test_fanout_rejects_non_positive_batch_size(tmp_path):
    writer = JsonlTelemetryWriter(tmp_path / "telemetry.jsonl")
    redis_sink = RedisTelemetryEventSink(RedisTelemetryAdapter(client=FakeRedisTelemetryClient()), submit=_submit)

    with pytest.raises(ValueError):
        TelemetryFanout(
            jsonl_writer=writer,
            redis_sink=redis_sink,
            gateway_exporter=RecordingExporter(),
            batch_size=0,
        )


def test_emit_acp_turn_settlement_contains_jsonl_redis_and_gateway_failures(tmp_path):
    from optimus.telemetry.events import TelemetryEventKind
    from optimus.telemetry.fanout import emit_acp_turn_settlement_contained

    class RaisingJsonl:
        def append(self, event):
            raise OSError("jsonl disk full")

    class RaisingRedis:
        def __call__(self, event):
            raise RuntimeError("redis down")

    calls = {"n": 0}

    class CountingFanout(TelemetryFanout):
        def __call__(self, event):
            calls["n"] += 1
            super().__call__(event)

    fanout = CountingFanout(
        jsonl_writer=RaisingJsonl(),
        redis_sink=RaisingRedis(),
        gateway_exporter=RaisingExporter(TimeoutError("gw")),
        batch_size=1,
    )
    event = TelemetryEvent.acp_turn_settlement(
        run_id="s:1",
        session_id="s",
        request_id="s:1:settlement",
        occurred_at=datetime(2026, 8, 22, tzinfo=UTC),
        turn_seq=1,
        interruption_phase="completed",
        settlement="completed",
        final_delivery="flushed",
        rpc_response_delivery="flushed",
        conversation_commit="committed",
        effect_state="none",
        provider_attempt_started=False,
        cost_complete=True,
        prior_history_flush=False,
        post_teardown=False,
    )
    # Must not raise even when every sink fails.
    emit_acp_turn_settlement_contained(fanout, event)
    assert calls["n"] == 1
    assert event.kind is TelemetryEventKind.ACP_TURN_SETTLEMENT


def test_emit_acp_turn_settlement_does_not_swallow_baseexception_subclass():
    """CancelledError must escape the containment wrapper (inherits BaseException)."""
    import asyncio

    from optimus.telemetry.fanout import emit_acp_turn_settlement_contained

    class CancelSink:
        def __call__(self, event):
            raise asyncio.CancelledError()

    event = TelemetryEvent.acp_turn_settlement(
        run_id="s:1",
        session_id="s",
        request_id="s:1:settlement",
        occurred_at=datetime(2026, 8, 22, tzinfo=UTC),
        turn_seq=1,
        interruption_phase="transport_abandoned",
        settlement="transport_abandoned",
        final_delivery="not_attempted",
        rpc_response_delivery="not_attempted",
        conversation_commit="not_committed",
        effect_state="none",
        provider_attempt_started=False,
        cost_complete=True,
        prior_history_flush=False,
        post_teardown=True,
    )
    with pytest.raises(asyncio.CancelledError):
        emit_acp_turn_settlement_contained(CancelSink(), event)


@pytest.mark.parametrize("failed_sinks", [("jsonl",), ("redis",), ("jsonl", "redis")])
def test_fanout_contains_local_errors_independently_and_warns_without_private_text(failed_sinks, monkeypatch, caplog, capsys):
    import logging
    from dataclasses import asdict

    from optimus.acp import debug_trace

    monkeypatch.setattr(debug_trace, "_ACTIVE_CONTEXT", None)
    assert not debug_trace.debug_trace_enabled()
    attempts = []

    def deliver(sink, event):
        attempts.append((sink, event))
        if sink in failed_sinks:
            raise OSError("synthetic-private-sink-message redis://credential@host/private prompt-response")

    class Writer:
        def append(self, event):
            deliver("jsonl", event)

    exporter = RecordingExporter()
    fanout = TelemetryFanout(
        jsonl_writer=Writer(), redis_sink=lambda event: deliver("redis", event), gateway_exporter=exporter, batch_size=1
    )
    event = _agent_run_event()
    with caplog.at_level(logging.WARNING, logger="optimus.telemetry.fanout"):
        fanout(event)
    fanout.flush()
    assert attempts == [("jsonl", event), ("redis", event)]
    assert exporter.batches == [(event,)]
    assert fanout.delivery_results[0].delivery_state is TraceDeliveryState.DELIVERED
    assert [asdict(failure) for failure in fanout.local_sink_failures] == [
        {"sink": sink, "event_kind": "agent_run", "reason_code": "telemetry_sink_raised", "exception_type": "OSError"}
        for sink in failed_sinks
    ]
    warnings = [record for record in caplog.records if record.name == "optimus.telemetry.fanout"]
    assert len(warnings) == len(failed_sinks)
    for record, sink in zip(warnings, failed_sinks, strict=True):
        assert record.levelno == logging.WARNING
        assert record.exc_info is None
        assert record.args == (sink, "agent_run", "telemetry_sink_raised", "OSError")
    for sentinel in ("synthetic-private-sink-message", "credential", "/private", "prompt-response", "Traceback"):
        assert sentinel not in caplog.text + repr(fanout.local_sink_failures)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("failed_sink", ["jsonl", "redis", "gateway"])
@pytest.mark.parametrize("exception_type", ["CancelledError", "KeyboardInterrupt", "SystemExit"])
def test_fanout_preserves_control_flow_exceptions(failed_sink, exception_type, caplog):
    import asyncio

    exception = {"CancelledError": asyncio.CancelledError, "KeyboardInterrupt": KeyboardInterrupt, "SystemExit": SystemExit}[exception_type]
    attempts = []

    def deliver(sink):
        attempts.append(sink)
        if sink == failed_sink:
            raise exception()

    class Writer:
        def append(self, event):
            deliver("jsonl")

    class Exporter:
        def export(self, events):
            deliver("gateway")
            return {
                "trace_batch_id": "batch-1",
                "trace_ids": [],
                "delivery_state": "delivered",
                "retry_count": 0,
                "final_disposition": "delivered",
            }

    fanout = TelemetryFanout(jsonl_writer=Writer(), redis_sink=lambda event: deliver("redis"), gateway_exporter=Exporter(), batch_size=1)
    with pytest.raises(exception):
        fanout(_agent_run_event())
    assert attempts == {"jsonl": ["jsonl"], "redis": ["jsonl", "redis"], "gateway": ["jsonl", "redis", "gateway"]}[failed_sink]
    assert fanout.delivery_results == []
    assert not [record for record in caplog.records if record.name == "optimus.telemetry.fanout"]


def test_fanout_warning_reaches_stderr_with_debug_disabled(monkeypatch, capsys, caplog):
    import logging
    import sys

    from optimus.acp import debug_trace

    monkeypatch.setattr(debug_trace, "_ACTIVE_CONTEXT", None)
    assert not debug_trace.debug_trace_enabled()

    class Writer:
        def append(self, event):
            raise OSError("synthetic-private-sink-message")

    logger = logging.getLogger("optimus.telemetry.fanout")
    handler = logging.StreamHandler(sys.stderr)
    monkeypatch.setattr(logger, "disabled", False)
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    with caplog.at_level(logging.WARNING, logger=logger.name):
        assert logger.isEnabledFor(logging.WARNING), (
            f"fanout logger disabled={logger.disabled} level={logger.level} "
            f"effective={logger.getEffectiveLevel()} manager.disable={logger.manager.disable}"
        )
        fanout = TelemetryFanout(jsonl_writer=Writer(), redis_sink=lambda event: None, gateway_exporter=RecordingExporter(), batch_size=1)
        fanout(_agent_run_event())
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.count("telemetry_sink_raised") == 1
    assert "synthetic-private-sink-message" not in captured.err
    assert "Traceback" not in captured.err
