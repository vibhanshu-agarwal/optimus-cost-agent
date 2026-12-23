"""Codex CP3 ruling R3: one source-pinned classifier for every host call path (Task 1 contracts 6).

A proven Gateway preflight refusal - a known refusal code, not retryable, no route attempts, no usage -
is a rejection that cost exactly 0, through planning, Chat and summarization alike. Anything short of
that proof stays what it was: an unknown code, a retryable or ambiguous refusal, a failure after an
actual route attempt, FINISH_STATUS_UNVERIFIED and any failure with reported usage. An empty attempt
list alone proves nothing, and nothing is retried to resolve an uncertain cost.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest

from optimus.agent.models import AgentRunRequest
from optimus.agent.runner import AgentRunner
from optimus.context.maintenance import GatewaySummarizerCall
from optimus.gateway.attempts import GATEWAY_REGISTRY_MISMATCH_CODES, PREFLIGHT_REFUSAL_CODES, attempts_from_failure, is_preflight_refusal
from optimus.gateway.errors import GatewayHttpError, GatewayResponseError
from optimus.gateway.models import GatewayRouteAttempt, GatewayUsage
from optimus.runtime.modes import ExecutionMode
from optimus.usage.turn_settlement import StageReceipt

SRC = Path(__file__).resolve().parents[3] / "src"


def _usage(cost: str = "0.0003") -> GatewayUsage:
    return GatewayUsage(gateway_request_id="gw-used", provider="p", billing_units=3, cost_usd=Decimal(cost))


def _refusal(code: str) -> GatewayHttpError:
    return GatewayHttpError(400, "refused", gateway_code=code, retryable=False, route_attempts=())


# Each negative control and what every stage must settle it as: (outcome, cost) per attempt.
NEGATIVE_CONTROLS = {
    "unknown-code": (GatewayHttpError(400, "x", gateway_code="SOMETHING_NEW", retryable=False), [("uncertain", None)]),
    "retryable-refusal": (GatewayHttpError(400, "x", gateway_code="CAPACITY_REFUSED", retryable=True), [("uncertain", None)]),
    "ambiguous-refusal": (GatewayHttpError(400, "x", gateway_code="CAPACITY_REFUSED", retryable=None), [("uncertain", None)]),
    "no-code-no-usage": (GatewayHttpError(502, "x"), [("uncertain", None)]),
    "actual-route-attempt": (
        GatewayHttpError(
            502, "x", gateway_code="CAPACITY_REFUSED", retryable=False,
            route_attempts=(GatewayRouteAttempt(attempt=1, gateway_request_id="gw-1", outcome="uncertain"),),
        ),
        [("uncertain", None)],
    ),
    "finish-status-unverified": (
        GatewayHttpError(
            422, "x", gateway_code="FINISH_STATUS_UNVERIFIED", retryable=False, gateway_usage=_usage(),
            route_attempts=(GatewayRouteAttempt(attempt=1, gateway_request_id="gw-used", outcome="completed"),),
        ),
        [("completed", Decimal("0.0003"))],
    ),
    "failure-with-usage": (GatewayHttpError(502, "x", gateway_usage=_usage()), [("completed", Decimal("0.0003"))]),
    "response-error-without-usage": (GatewayResponseError("malformed"), [("uncertain", None)]),
    "transport-loss": (ConnectionResetError("reset"), [("uncertain", None)]),
}  # fmt: skip


class RaisingGateway:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.calls = 0

    def create_response(self, **kwargs):
        self.calls += 1
        raise self.error


def _run(tmp_path: Path, mode: ExecutionMode, error: BaseException):
    receipts: list[StageReceipt] = []
    gateway = RaisingGateway(error)
    request = AgentRunRequest(run_id="s:1", session_id="s", task="Change the greeting.", workspace_root=tmp_path, execution_mode=mode)
    result = AgentRunner(gateway_client=gateway, model="fake/model").run(request, stage_receipts=receipts.append)
    return result, receipts, gateway


def _summarize(error: BaseException):
    call = GatewaySummarizerCall(
        gateway_client=RaisingGateway(error), model_id="fake/summarizer", session_id="s", request_ids=lambda: "req"
    )
    return call(prompt="P", max_output_tokens=9)


# --- The classifier --------------------------------------------------------------------------------


@pytest.mark.parametrize("code", sorted(PREFLIGHT_REFUSAL_CODES))
def test_every_preflight_code_is_a_zero_cost_rejection(code) -> None:
    error = _refusal(code)

    assert is_preflight_refusal(error)
    [attempt] = attempts_from_failure(error)
    assert (attempt.outcome, attempt.cost_usd, attempt.http_status) == ("rejected", Decimal("0"), 400)


@pytest.mark.parametrize("control", sorted(NEGATIVE_CONTROLS))
def test_nothing_short_of_proof_is_a_preflight_refusal(control) -> None:
    error, expected = NEGATIVE_CONTROLS[control]

    assert not is_preflight_refusal(error)
    assert [(a.outcome, a.cost_usd) for a in attempts_from_failure(error)] == expected


def test_the_preflight_codes_are_exactly_the_gateways_refusals_before_any_attempt() -> None:
    from optimus.context import maintenance

    sources = [
        SRC / "optimus_gateway" / "model_policy.py",
        SRC / "optimus_gateway" / "responses.py",
        SRC / "optimus_gateway" / "chat_completions.py",
        SRC / "optimus_gateway" / "decisions.py",
        SRC / "optimus_model_policy" / "capacity.py",
        SRC / "optimus_model_policy" / "binding.py",
        # Plan 12.2 Task 13 (Stage C): the guard's refusals, which the Gateway returns by their own code
        # before any attempt is dispatched (Codex completion review R1).
        SRC / "optimus_model_policy" / "stage_c.py",
    ]
    pattern = re.compile(r'(?:ModelPolicyRefusal|_refuse|BindingError|StageCRefusal)\(\s*"([A-Z_]+)"|reason or "([A-Z_]+)"')
    codes = {match for path in sources for pair in pattern.findall(path.read_text(encoding="utf-8")) for match in pair if match}
    # Raised after a completed, billed attempt (with its usage), or only at launch: never a preflight refusal.
    assert PREFLIGHT_REFUSAL_CODES == codes - {
        "DECISION_MODEL_MISMATCH",
        "FINISH_STATUS_UNVERIFIED",
        "EMPIRICAL_ESTIMATE_EXCEEDED",
        "EMPIRICAL_PROVIDER_MISMATCH",
        "EMPIRICAL_PROVIDER_MISSING",
        "EMPIRICAL_ROUTER_FALLBACK",
        "EMPIRICAL_ROUTER_METADATA_MALFORMED",
        "EMPIRICAL_ROUTER_METADATA_MISSING",
        "EMPIRICAL_ROUTER_PIPELINE",
        "REPLY_CONTENT_MALFORMED",
        "FIXTURE_POLICY",
        "STAGE_C_LEDGER_NOT_ABSOLUTE",
        "STAGE_C_PROFILE_MIGRATED",
        "OPERATOR_OVERRIDE_UNSAFE",
        "PACKAGED_REGISTRY_READ_FAILED",  # startup uses this code before any HTTP server exists
    }
    assert maintenance.PREFLIGHT_REFUSAL_CODES is PREFLIGHT_REFUSAL_CODES  # one classifier, not a copy


def test_the_reply_refusal_codes_are_exactly_the_gateways_refusals_after_a_charged_attempt() -> None:
    """r8 offline correction: the codes the Gateway returns, with the attempt's usage, after a completed and
    billed attempt (status 422), as its own source raises them."""
    from optimus.gateway.attempts import REPLY_REFUSAL_CODES

    text = (SRC / "optimus_gateway" / "model_policy.py").read_text(encoding="utf-8")
    pattern = re.compile(r'ModelPolicyRefusal\(\s*"([A-Z_]+)",(?:(?!ModelPolicyRefusal\().)*?status=422,?\s*\)', re.DOTALL)
    assert REPLY_REFUSAL_CODES == set(pattern.findall(text))
    assert REPLY_REFUSAL_CODES.isdisjoint(PREFLIGHT_REFUSAL_CODES)


def test_the_gateway_failure_codes_are_every_code_the_gateway_returns() -> None:
    """The diagnostic allowlist: the preflight refusals, the reply refusals and the attempt contract's failures
    (`UPSTREAM_ATTEMPT_<outcome>` for every outcome but completed); anything else is logged as UNRECOGNIZED."""
    from optimus.gateway.attempts import GATEWAY_FAILURE_CODES, REPLY_REFUSAL_CODES, UPSTREAM_ATTEMPT_CODES
    from optimus_model_policy.binding import ATTEMPT_COMPLETED, ATTEMPT_OUTCOMES

    responses = (SRC / "optimus_gateway" / "responses.py").read_text(encoding="utf-8")
    assert 'code = f"UPSTREAM_ATTEMPT_{failure.outcome.upper()}"' in responses
    assert set(re.findall(r'"(UPSTREAM_ATTEMPT_[A-Z_]+)"', responses)) <= UPSTREAM_ATTEMPT_CODES
    assert UPSTREAM_ATTEMPT_CODES == {f"UPSTREAM_ATTEMPT_{outcome.upper()}" for outcome in ATTEMPT_OUTCOMES - {ATTEMPT_COMPLETED}}
    assert GATEWAY_FAILURE_CODES == PREFLIGHT_REFUSAL_CODES | REPLY_REFUSAL_CODES | UPSTREAM_ATTEMPT_CODES


def test_the_route_stop_codes_are_exactly_where_the_gateway_stops_an_experimental_route() -> None:
    """The Gateway trips the experimental route stop at three places: an uncertain attempt, unverifiable usage
    (both UPSTREAM_ATTEMPT_UNCERTAIN) and a refused reply (its own code); then it refuses with
    EMPIRICAL_ROUTE_STOPPED. A new stop site must be classified before it ships."""
    from optimus.gateway.attempts import REPLY_REFUSAL_CODES, ROUTE_STOP_CODES

    responses = (SRC / "optimus_gateway" / "responses.py").read_text(encoding="utf-8")
    calls = re.findall(r"_stop_experimental_route\(policy, admitted, ([^)]+)\)", responses)
    assert calls == ["code", '"UPSTREAM_ATTEMPT_UNCERTAIN"', "exc.code"]
    assert re.search(r"if failure\.outcome == ATTEMPT_UNCERTAIN:\s+_stop_experimental_route\(policy, admitted, code\)", responses)
    assert ROUTE_STOP_CODES == REPLY_REFUSAL_CODES | {"UPSTREAM_ATTEMPT_UNCERTAIN", "EMPIRICAL_ROUTE_STOPPED"}


def test_no_host_call_path_keeps_its_own_refusal_classifier() -> None:
    """Every stage imports the one classifier; none re-declares the code set or the predicate."""
    paths = [
        SRC / "optimus" / "agent" / "runner.py",
        SRC / "optimus" / "agent" / "planning_loop.py",
        SRC / "optimus" / "context" / "maintenance.py",
    ]
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "from optimus.gateway.attempts import" in text, path.name
        assert '"CAPACITY_REFUSED"' not in text and "gateway_code in" not in text, path.name


# --- Through planning, Chat and summarization -------------------------------------------------------


@pytest.mark.parametrize("code", sorted(PREFLIGHT_REFUSAL_CODES))
def test_a_preflight_refusal_through_planning_is_complete_at_zero(tmp_path, code) -> None:
    result, receipts, gateway = _run(tmp_path, ExecutionMode.AGENT, _refusal(code))

    # Only a stated input-capacity refusal is shown as one (release supplement V1), and a Gateway that enforces
    # no registry or another one gets restart guidance (Plan 12.2 closure); every other preflight code, the
    # reasonless CAPACITY_REFUSED included, keeps the generic refusal.
    expected = {
        "INPUT_EXCEEDS_CAPACITY": "PLANNING_INPUT_CAPACITY_EXCEEDED",
        **dict.fromkeys(GATEWAY_REGISTRY_MISMATCH_CODES, "PLANNING_GATEWAY_REGISTRY_MISMATCH"),
    }.get(code, "PLANNING_GATEWAY_REFUSED")
    assert [(r.stage, r.outcome, r.reported_cost_usd) for r in receipts] == [("planning", "rejected", Decimal("0"))]
    assert (result.stop_reason, result.cost_complete, result.total_cost_usd) == (expected, True, Decimal("0"))
    assert gateway.calls == 1  # not retried


@pytest.mark.parametrize("code", sorted(PREFLIGHT_REFUSAL_CODES))
def test_a_preflight_refusal_through_chat_is_complete_at_zero(tmp_path, code) -> None:
    result, receipts, gateway = _run(tmp_path, ExecutionMode.CHAT, _refusal(code))

    expected = {
        "INPUT_EXCEEDS_CAPACITY": "CHAT_INPUT_CAPACITY_EXCEEDED",
        **dict.fromkeys(GATEWAY_REGISTRY_MISMATCH_CODES, "CHAT_GATEWAY_REGISTRY_MISMATCH"),
    }.get(code, "CHAT_GATEWAY_REFUSED")
    assert [(r.stage, r.outcome, r.reported_cost_usd) for r in receipts] == [("answer", "rejected", Decimal("0"))]
    assert (result.stop_reason, result.cost_complete, result.total_cost_usd) == (expected, True, Decimal("0"))
    assert gateway.calls == 1


@pytest.mark.parametrize("code", sorted(PREFLIGHT_REFUSAL_CODES))
def test_a_preflight_refusal_through_summarization_is_complete_at_zero(code) -> None:
    [attempt] = _summarize(_refusal(code)).attempts

    assert (attempt.outcome, attempt.cost_usd) == ("rejected", Decimal("0"))


@pytest.mark.parametrize("mode", [ExecutionMode.AGENT, ExecutionMode.CHAT], ids=["planning", "chat"])
@pytest.mark.parametrize("control", sorted(NEGATIVE_CONTROLS))
def test_every_stage_settles_a_negative_control_the_same_way(tmp_path, mode, control) -> None:
    error, expected = NEGATIVE_CONTROLS[control]

    result, receipts, gateway = _run(tmp_path, mode, error)

    # A legacy failure with reported usage may be re-sent by the existing status-based retry; each
    # host attempt is then its own receipt, settled the same way.
    assert [(r.outcome, r.reported_cost_usd) for r in receipts] == expected * gateway.calls
    assert [(a.outcome, a.cost_usd) for a in _summarize(error).attempts] == expected
    unknown = any(cost is None for _, cost in expected)
    assert result.cost_complete is not unknown
    assert result.stop_reason not in {"PLANNING_GATEWAY_REFUSED", "CHAT_GATEWAY_REFUSED"}
    if unknown:
        # An uncertain cost is never resolved by sending again.
        assert gateway.calls == 1


# --- Attempt and receipt invariants ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields",
    [
        {"number": 0, "outcome": "completed", "cost_usd": Decimal("0.1")},
        {"number": 1, "outcome": "billed", "cost_usd": Decimal("0.1")},
        {"number": 1, "outcome": "not_sent", "cost_usd": Decimal("0.1")},
        {"number": 1, "outcome": "rejected", "cost_usd": None},
        {"number": 1, "outcome": "uncertain", "cost_usd": Decimal("0")},
        {"number": 1, "outcome": "uncertain", "cost_usd": None, "gateway_usage": _usage()},
        {"number": 1, "outcome": "completed", "cost_usd": Decimal("0.9"), "gateway_usage": _usage()},
    ],
    ids=["number", "outcome", "unsent-cost", "refused-unknown", "uncertain-zero", "uncertain-usage", "usage-cost-mismatch"],
)
def test_a_provider_attempt_refuses_an_impossible_combination(fields) -> None:
    from optimus.gateway.attempts import ProviderAttempt

    with pytest.raises(ValueError):
        ProviderAttempt(**fields)


@pytest.mark.parametrize(
    "changes",
    [{"outcome": "uncertain", "reported_cost_usd": None}, {"reported_cost_usd": Decimal("0.9")}, {"gateway_request_id": "gw-other"}],
    ids=["not-completed", "cost-mismatch", "request-mismatch"],
)
def test_a_receipt_carries_usage_only_for_the_attempt_it_settled(changes) -> None:
    from datetime import UTC, datetime

    fields = dict(
        session_id="s", turn_id="s:1", stage="planning", attempt_id="a", gateway_request_id="gw-used", outcome="completed",
        reported_cost_usd=Decimal("0.0003"), recorded_at=datetime(2026, 10, 3, tzinfo=UTC), gateway_usage=_usage(),
    )  # fmt: skip

    with pytest.raises(ValueError):
        StageReceipt(**{**fields, **changes})


# --- Fable CP3 correction review: integrity errors are loud; proof stays strict ---------------------------


def _misattributed():
    """A routed report whose settled usage names no completed attempt: a Gateway contract violation."""
    from optimus.gateway.models import GatewayResponse

    attempts = (GatewayRouteAttempt(attempt=1, gateway_request_id="gw-other", outcome="completed"),)
    return GatewayResponse(output_text="WRITE a.py\nx", gateway_usage=_usage(), raw={}, finish_reason="stop", route_attempts=attempts)


class ReturningGateway:
    def __init__(self, response) -> None:
        self.response = response
        self.calls = 0

    def create_response(self, **kwargs):
        self.calls += 1
        return self.response


@pytest.mark.parametrize("mode", [ExecutionMode.AGENT, ExecutionMode.CHAT, ExecutionMode.PLAN], ids=["planning", "chat", "plan"])
def test_an_unattributable_report_fails_the_run_loudly_and_its_usage_still_reaches_the_ledger(tmp_path, mode) -> None:
    from optimus.gateway.attempts import AttemptIntegrityError
    from optimus.usage.accounting import UsageAccountingService

    service = UsageAccountingService()
    gateway = ReturningGateway(_misattributed())
    request = AgentRunRequest(run_id="s:1", session_id="s", task="Change it.", workspace_root=tmp_path, execution_mode=mode)

    with pytest.raises(AttemptIntegrityError):
        AgentRunner(gateway_client=gateway, model="fake/model", usage_accounting=service).run(request, stage_receipts=[].append)

    assert gateway.calls == 1  # never retried as an ordinary failure
    assert [entry.gateway_request_id for entry in service.provider_ledger.entries] == ["gw-used"]


@pytest.mark.parametrize("mode", [ExecutionMode.AGENT, ExecutionMode.CHAT], ids=["planning", "chat"])
def test_a_conflicting_receipt_fails_the_run_loudly_and_is_never_a_gateway_failure(tmp_path, mode) -> None:
    from optimus.gateway.models import GatewayResponse
    from optimus.usage.accounting import UsageAccountingService
    from optimus.usage.turn_settlement import ReceiptConflictError

    def conflicting(receipt) -> None:
        raise ReceiptConflictError("attempt already recorded differently")

    service = UsageAccountingService()
    gateway = ReturningGateway(GatewayResponse(output_text="WRITE a.py\nx", gateway_usage=_usage(), raw={}, finish_reason="stop"))
    request = AgentRunRequest(run_id="s:1", session_id="s", task="Change it.", workspace_root=tmp_path, execution_mode=mode)

    with pytest.raises(ReceiptConflictError):
        AgentRunner(gateway_client=gateway, model="fake/model", usage_accounting=service).run(request, stage_receipts=conflicting)

    assert gateway.calls == 1
    assert len(service.provider_ledger.entries) == 1


def test_an_unattributable_summary_report_comes_back_as_its_recordable_facts_and_its_error() -> None:
    """The summarizer call never raises: it returns the reported usage (unattributed), the route attempt
    as reported (unsettled) and the integrity error, and no text; the host records, then raises
    (Codex CP3 correction ruling C2)."""
    from optimus.gateway.attempts import AttemptIntegrityError

    call = GatewaySummarizerCall(gateway_client=ReturningGateway(_misattributed()), model_id="m", session_id="s", request_ids=lambda: "r")

    response = call(prompt="P", max_output_tokens=9)

    assert isinstance(response.integrity_error, AttemptIntegrityError) and response.text is None
    assert [(a.attempt_id, a.outcome, a.cost_usd, a.gateway_request_id) for a in response.attempts] == [
        ("r:usage", "unattributed", Decimal("0.0003"), "gw-used"),
        ("r:1", "uncertain", None, "gw-other"),
    ]
    assert response.attempts[0].gateway_usage == _usage()


def test_an_attached_turn_surfaces_a_summary_integrity_error_instead_of_falling_back() -> None:
    import dataclasses

    from optimus.acp.conversation import ConversationOutcome, ConversationSanitizer, ConversationSanitizerInputs, ConversationTurn
    from optimus.acp.settlement import EffectState
    from optimus.context.assembly import AttachedTurn
    from optimus.gateway.attempts import AttemptIntegrityError
    from tests.unit.acp.test_context_engine_admission import make_attachment

    call = GatewaySummarizerCall(gateway_client=ReturningGateway(_misattributed()), model_id="m", session_id="s", request_ids=lambda: "r")
    attachment = dataclasses.replace(make_attachment(tail=10), summarizer=lambda identity, deliver: call)
    records = {
        seq: ConversationTurn(f"q{seq} " + "w " * 200, "", "a " * 200, ConversationOutcome.COMPLETED, EffectState.NONE) for seq in (1, 2, 3)
    }
    turn = AttachedTurn.capture(
        attachment=attachment, session_key="s", records=records, approvals={}, generation=3,
        sanitizer=ConversationSanitizer(ConversationSanitizerInputs((), ())), strategy="compaction", mode=ExecutionMode.CHAT,
        checkpoint=None, current_prompt="now", turn_seq=4, cancelled=lambda: False,
    )  # fmt: skip

    with pytest.raises(AttemptIntegrityError):
        turn.prepare()


def test_a_routed_attempt_reported_completed_without_settled_usage_is_uncertain() -> None:
    error = GatewayHttpError(
        502, "x", gateway_code="UPSTREAM_ATTEMPT_UNCERTAIN", retryable=False,
        route_attempts=(GatewayRouteAttempt(attempt=1, gateway_request_id="gw-1", outcome="completed"),),
    )  # fmt: skip

    assert [(a.outcome, a.cost_usd) for a in attempts_from_failure(error)] == [("uncertain", None)]


def test_a_dropped_malformed_attempt_list_is_never_proof_of_a_refusal() -> None:
    from optimus.gateway.client import _route_attempts_dropped

    error = GatewayHttpError(400, "x", gateway_code="CAPACITY_REFUSED", retryable=False, route_attempts=(), route_attempts_malformed=True)

    assert not is_preflight_refusal(error)
    assert [(a.outcome, a.cost_usd) for a in attempts_from_failure(error)] == [("uncertain", None)]
    assert _route_attempts_dropped('{"code": "CAPACITY_REFUSED", "route_attempts": [{"attempt": 3}]}', ()) is True
    assert _route_attempts_dropped('{"code": "CAPACITY_REFUSED", "route_attempts": "junk"}', ()) is True
    assert _route_attempts_dropped('{"code": "CAPACITY_REFUSED", "route_attempts": []}', ()) is False
    assert _route_attempts_dropped('{"code": "CAPACITY_REFUSED"}', ()) is False
    assert _route_attempts_dropped("not json", ()) is False


# --- #400 (Codex round 40, finding 2): a summary failure records whether it proved the shared route stopped ------


def _pipeline_refusal() -> GatewayHttpError:
    return GatewayHttpError(422, "refused", gateway_code="EMPIRICAL_ROUTER_PIPELINE", retryable=False, gateway_usage=_usage())


@pytest.mark.parametrize(
    ("error", "experimental", "stopped"),
    [
        (_pipeline_refusal(), True, True),
        (_pipeline_refusal(), False, False),
        (_refusal("EMPIRICAL_ROUTE_STOPPED"), False, True),
        (ConnectionResetError("reset"), True, False),
    ],
    ids=["reply-refusal-experimental", "reply-refusal-ordinary", "later-stopped-refusal", "transport-loss"],
)
def test_a_summary_failure_records_whether_it_proved_the_route_stopped(error, experimental, stopped) -> None:
    call = GatewaySummarizerCall(
        gateway_client=RaisingGateway(error),
        model_id="fake/summarizer",
        session_id="s",
        request_ids=lambda: "req",
        experimental=experimental,
    )
    response = call(prompt="P", max_output_tokens=9)
    assert (response.text, response.route_stopped) == (None, stopped)


def test_the_shipped_summarizer_knows_its_route_is_experimental() -> None:
    from optimus.context.maintenance import MaintenanceIdentity, SummarizerRoute, gateway_summarizer_factory
    from optimus.gateway.route_binding import registry_route_identity
    from optimus_model_policy import load_registry
    from optimus_model_policy.binding import disclosure_key, packaged_defaults

    snapshot = load_registry(packaged_defaults(), None)
    trusted = registry_route_identity(snapshot, model_id="anthropic/claude-haiku-5.5", role="summarizer")
    route = SummarizerRoute(
        model_id=trusted.model_id, role=trusted.role, route=trusted.route, reasoning=trusted.reasoning, quantizations=trusted.quantizations
    )
    factory = gateway_summarizer_factory(
        gateway_client=RaisingGateway(_pipeline_refusal()), route=route, snapshot=snapshot, disclosure_key=disclosure_key("k")
    )
    identity = MaintenanceIdentity(
        session_id="s", turn_seq=1, model_id=route.model_id, role=route.role, route=route.route, reasoning=route.reasoning,
        quantizations=route.quantizations, strategy="compaction", revision_digest="d" * 64, registry_hash=snapshot.effective_hash,
    )  # fmt: skip

    response = factory(identity, lambda _text: True)(prompt="P", max_output_tokens=300)

    assert response.route_stopped is True
