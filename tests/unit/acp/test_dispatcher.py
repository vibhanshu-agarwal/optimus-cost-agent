from decimal import Decimal

import pytest

from optimus.acp.dispatcher import JsonRpcDispatcher
from optimus.acp.errors import DUPLICATE_REQUEST_ID, INTERNAL_ERROR, METHOD_NOT_FOUND, MUTATION_FORBIDDEN
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.state import AgentState, RuntimeContext


def test_dispatcher_routes_agent_run_to_runner(tmp_path):
    agent_runner = FakeAgentRunner()
    dispatcher = JsonRpcDispatcher(agent_runner=checked_agent_runner(agent_runner), workspace_root=tmp_path)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "agent-run-1",
            "method": "optimus.agent.run",
            "params": {
                "run_id": "run-1",
                "task": "Explain code",
                "execution_mode": "plan",
                "workspace_root": str(tmp_path),
            },
        }
    )

    assert response["result"]["status"] == "completed"
    assert response["result"]["output_text"] == "Plan text"
    assert agent_runner.requests[0].run_id == "run-1"
    assert agent_runner.requests[0].execution_mode is ExecutionMode.PLAN


def test_dispatcher_rejects_agent_run_outside_configured_workspace(tmp_path):
    agent_runner = FakeAgentRunner()
    dispatcher = JsonRpcDispatcher(agent_runner=checked_agent_runner(agent_runner), workspace_root=tmp_path)
    outside = tmp_path.parent / "outside"
    outside.mkdir(exist_ok=True)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "agent-run-1",
            "method": "optimus.agent.run",
            "params": {
                "run_id": "run-1",
                "task": "Explain code",
                "execution_mode": "plan",
                "workspace_root": str(outside),
            },
        }
    )

    assert response["error"] == {"code": -32602, "message": "workspace_root outside configured workspace"}
    assert agent_runner.requests == []


def test_dispatcher_rejects_a_goal_loop_request_instead_of_running_it_once(tmp_path):
    """Plan 12.3 (D3) retired the goal loop; a completion condition is refused clearly, never dropped."""
    agent_runner = FakeAgentRunner()
    dispatcher = JsonRpcDispatcher(agent_runner=checked_agent_runner(agent_runner), workspace_root=tmp_path)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "agent-run-1",
            "method": "optimus.agent.run",
            "params": {
                "run_id": "run-1",
                "task": "Fix the tests",
                "execution_mode": "agent",
                "workspace_root": str(tmp_path),
                "completion_condition": "pytest passes",
            },
        }
    )

    assert response["error"]["code"] == -32602
    assert "goal loops were retired" in response["error"]["message"]
    assert agent_runner.requests == []


class FakeAgentRunner:
    def __init__(self):
        self.requests = []

    def run(self, request, **runtime_kwargs):
        from optimus.agent.models import AgentRunResult, AgentRunStatus

        self.requests.append(request)
        return AgentRunResult(
            run_id=request.run_id,
            session_id=request.session_id,
            execution_mode=request.execution_mode,
            status=AgentRunStatus.COMPLETED,
            final_state="CHAT_ONLY",
            output_text="Plan text",
            total_cost_usd=Decimal("0.002"),
        )


def test_dispatcher_handles_ping():
    dispatcher = JsonRpcDispatcher()

    response = dispatcher.dispatch({"jsonrpc": "2.0", "id": 1, "method": "optimus.ping"})

    assert response == {"jsonrpc": "2.0", "id": 1, "result": {"message": "pong"}}


@pytest.mark.parametrize("envelope", [{"method": "optimus.ping"}, {"jsonrpc": "2.0"}])
def test_dispatcher_reserves_invalid_request_for_malformed_envelopes(envelope):
    response = JsonRpcDispatcher().dispatch({"id": 1, **envelope})
    assert response["error"] == {"code": -32600, "message": "invalid request"}


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("optimus.agent.run", []),
        ("optimus.agent.run", {"workspace_selection": {}}),
        ("optimus.mutation.writeFile", {"path": 42}),
        ("optimus.evidence.extract", {"run_id": "run-1", "urls": 42}),
        ("optimus.gateway.responses", {"model": "glm-5.2", "input": "hello", "metadata": []}),
    ],
    ids=["agent-shape", "agent-workspace-selection", "write-path", "extract-shape", "gateway-metadata"],
)
def test_dispatcher_rejects_invalid_method_parameters_before_effects(tmp_path, method, params, inactive_registry):
    runner = FakeAgentRunner()
    evidence = FakeEvidenceService()
    gateway = FakeGatewayClient()
    dispatcher = JsonRpcDispatcher(
        agent_runner=checked_agent_runner(runner), workspace_root=tmp_path, evidence_service=evidence, gateway_client=gateway
    )
    response = dispatcher.dispatch({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert response["error"] == {"code": -32602, "message": "invalid request"}
    assert runner.requests == []
    assert evidence.extract_calls == []
    assert gateway.calls == []
    assert list(tmp_path.iterdir()) == []


def test_dispatcher_rejects_unknown_method():
    dispatcher = JsonRpcDispatcher()

    response = dispatcher.dispatch({"jsonrpc": "2.0", "id": 2, "method": "unknown"})

    assert response["id"] == 2
    assert response["error"]["code"] == METHOD_NOT_FOUND


def test_dispatcher_rejects_duplicate_id():
    dispatcher = JsonRpcDispatcher()
    dispatcher.dispatch({"jsonrpc": "2.0", "id": "x", "method": "optimus.ping"})

    response = dispatcher.dispatch({"jsonrpc": "2.0", "id": "x", "method": "optimus.ping"})

    assert response["id"] == "x"
    assert response["error"]["code"] == DUPLICATE_REQUEST_ID == -32911


def test_dispatcher_maps_forbidden_runtime_mutation_to_32002():
    dispatcher = JsonRpcDispatcher(
        runtime_context=RuntimeContext(
            execution_mode=ExecutionMode.PLAN,
            state=AgentState.CHAT_ONLY,
        )
    )

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "write-1",
            "method": "optimus.mutation.writeFile",
            "params": {"path": "blocked.txt", "content": "blocked"},
        }
    )

    assert response["id"] == "write-1"
    assert response["error"]["code"] == MUTATION_FORBIDDEN == -32910
    assert response["error"]["message"] == "mutation forbidden in Plan/Chat mode"


def approved_agent_context() -> RuntimeContext:
    return RuntimeContext(
        execution_mode=ExecutionMode.AGENT,
        state=AgentState.EXECUTING,
        approval_granted=True,
        user_approval_id="approval-dispatcher",
    )


def test_dispatcher_shares_one_pre_tool_guard_and_accumulates_audit_events_across_writes(tmp_path):
    dispatcher = JsonRpcDispatcher(
        runtime_context=approved_agent_context(),
        workspace_root=tmp_path,
    )

    first = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "write-a",
            "method": "optimus.mutation.writeFile",
            "params": {"path": str(tmp_path / "a.txt"), "content": "a"},
        }
    )
    second = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "write-b",
            "method": "optimus.mutation.writeFile",
            "params": {"path": str(tmp_path / "b.txt"), "content": "b"},
        }
    )

    assert first["result"] == {"written": str(tmp_path / "a.txt")}
    assert second["result"] == {"written": str(tmp_path / "b.txt")}
    # Both calls went through the same guard instance, so their audit events
    # accumulate on one dispatcher rather than being built and discarded per call.
    events = dispatcher.audit_events()
    assert len(events) == 2
    assert [event.verdict for event in events] == ["ALLOW", "ALLOW"]


def test_dispatcher_maps_pre_tool_guard_block_to_mutation_forbidden_and_records_audit(tmp_path):
    dispatcher = JsonRpcDispatcher(
        runtime_context=approved_agent_context(),
        workspace_root=tmp_path,
    )
    secret_path = tmp_path / ".env"

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "write-secret",
            "method": "optimus.mutation.writeFile",
            "params": {"path": str(secret_path), "content": "OPTIMUS_API_KEY=secret"},
        }
    )

    assert response["error"]["code"] == MUTATION_FORBIDDEN == -32910
    assert not secret_path.exists()
    assert dispatcher.audit_events()[-1].verdict == "BLOCK"
    assert dispatcher.audit_events()[-1].rule_id == "deny.path.secret"


class FakeGatewayClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def create_response(self, *, model: str, input_text: str, metadata: dict[str, object] | None = None) -> GatewayResponse:
        self.calls.append({"model": model, "input_text": input_text, "metadata": metadata})
        return GatewayResponse(
            response_id="resp-1",
            output_text="planned",
            gateway_usage=GatewayUsage(
                gateway_request_id="gw-1",
                provider="glm",
                cache_hit=False,
                billing_units=12,
                cost_usd=Decimal("0.0012"),
            ),
            raw={"id": "resp-1"},
        )


@pytest.fixture
def inactive_registry(monkeypatch):
    """The passthrough exists only while registry enforcement is inactive (Fable review 1, F3)."""
    from optimus_model_policy import binding

    monkeypatch.setattr(binding, "ENFORCEMENT_ACTIVE", False)


@pytest.mark.parametrize("configured", [True, False], ids=["configured", "missing-client"])
def test_the_gateway_passthrough_refuses_while_the_registry_is_enforced(configured):
    gateway_client = FakeGatewayClient()
    response = JsonRpcDispatcher(gateway_client=gateway_client if configured else None).dispatch(
        {"jsonrpc": "2.0", "id": "gw-enforced", "method": "optimus.gateway.responses", "params": {"model": "glm-5.2", "input": "x"}}
    )
    assert response["error"]["code"] == -32601 and "enforced" in response["error"]["message"]
    assert gateway_client.calls == [], "refused before any Gateway call"


@pytest.mark.parametrize(
    ("method", "params"),
    [
        ("optimus.gateway.responses", {"model": "glm-5.2", "input": "x"}),
        ("optimus.agent.run", {"run_id": "r1", "task": "Explain", "execution_mode": "plan"}),
    ],
)
def test_dispatcher_reports_missing_gateway_or_agent_dependency(inactive_registry, method, params):
    response = JsonRpcDispatcher().dispatch({"jsonrpc": "2.0", "id": 19, "method": method, "params": params})

    assert response["id"] == 19
    assert response["error"] == {
        "code": INTERNAL_ERROR,
        "message": "dependency unavailable",
        "data": {"reason": "DEPENDENCY_UNAVAILABLE"},
    }


def test_dispatcher_routes_gateway_responses_method_to_gateway_client(inactive_registry):
    gateway_client = FakeGatewayClient()
    dispatcher = JsonRpcDispatcher(gateway_client=gateway_client)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "gw-call-1",
            "method": "optimus.gateway.responses",
            "params": {
                "model": "glm-5.2",
                "input": "Write a plan.",
                "metadata": {"run_id": "run-1"},
            },
        }
    )

    assert response["id"] == "gw-call-1"
    assert response["result"] == {
        "response_id": "resp-1",
        "output_text": "planned",
        "gateway_usage": {
            "gateway_request_id": "gw-1",
            "provider": "glm",
            "provider_request_id": None,
            "cache_hit": False,
            "billing_units": 12,
            "cost_usd": "0.0012",
        },
    }
    assert gateway_client.calls == [{"model": "glm-5.2", "input_text": "Write a plan.", "metadata": {"run_id": "run-1"}}]


def test_gateway_responses_are_allowed_in_plan_chat_mode_by_design(inactive_registry):
    gateway_client = FakeGatewayClient()
    dispatcher = JsonRpcDispatcher(
        gateway_client=gateway_client,
        runtime_context=RuntimeContext(
            execution_mode=ExecutionMode.PLAN,
            state=AgentState.CHAT_ONLY,
        ),
    )

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "gw-plan-chat-1",
            "method": "optimus.gateway.responses",
            "params": {"model": "glm-5.2", "input": "Draft an advisory answer."},
        }
    )

    assert "error" not in response
    assert response["result"]["output_text"] == "planned"
    assert gateway_client.calls == [{"model": "glm-5.2", "input_text": "Draft an advisory answer.", "metadata": None}]


def test_dispatcher_rejects_gateway_responses_messages_shape(inactive_registry):
    dispatcher = JsonRpcDispatcher(gateway_client=FakeGatewayClient())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "gw-call-2",
            "method": "optimus.gateway.responses",
            "params": {"model": "glm-5.2", "messages": [{"role": "user", "content": "wrong"}]},
        }
    )

    assert response["error"]["code"] == -32602
    assert response["error"]["message"] == "invalid request"


from optimus.evidence.domain_policy import EvidenceDomainRejected
from optimus.evidence.ledger import EvidenceLedger
from optimus.evidence.models import (
    EvidenceExtractResponse,
    EvidenceSearchResponse,
    EvidenceSearchResult,
)
from optimus.tools.policy import EvidenceReasonCode, ToolClass, ToolPolicySignal
from optimus.tools.registry import ToolCallRejected


class FakeEvidenceService:
    def __init__(self) -> None:
        self.search_calls: list[dict[str, object]] = []
        self.extract_calls: list[dict[str, object]] = []

    def search(self, request, *, execution_mode):
        self.search_calls.append({"request": request, "execution_mode": execution_mode})
        response = EvidenceSearchResponse(
            results=(
                EvidenceSearchResult(
                    title="Docs",
                    url="https://docs.example.com/a",
                    snippet="A",
                ),
            ),
            gateway_usage=GatewayUsage(
                gateway_request_id="gw-search-1",
                provider="tavily",
                cache_hit=False,
                billing_units=2,
                cost_usd=Decimal("0.002"),
            ),
        )
        ledger = EvidenceLedger().record(
            _fake_ledger_entry(
                run_id="run-1",
                tool_class=ToolClass.WEB_SEARCH,
                gateway_request_id="gw-search-ledger-1",
                provider="tavily",
                reason=EvidenceReasonCode.USER_REQUESTED,
                policy_signal=ToolPolicySignal.USER_REQUESTED_EXTERNAL_FACT.value,
            )
        )
        return response, ledger

    def extract(self, request, *, execution_mode):
        self.extract_calls.append({"request": request, "execution_mode": execution_mode})
        response = EvidenceExtractResponse(
            url="https://docs.example.com/a",
            title="Docs",
            content="Evidence text",
            gateway_usage=GatewayUsage(
                gateway_request_id="gw-extract-1",
                provider="tavily",
                cache_hit=True,
                billing_units=1,
                cost_usd=Decimal("0.001"),
            ),
        )
        ledger = EvidenceLedger().record(
            _fake_ledger_entry(
                run_id="run-1",
                tool_class=ToolClass.WEB_EXTRACT,
                gateway_request_id="gw-extract-ledger-1",
                provider="tavily",
                reason=EvidenceReasonCode.USER_REQUESTED,
                policy_signal=ToolPolicySignal.APPROVED_SEARCH_RESULT_PROVENANCE.value,
            )
        )
        return response, ledger


def test_dispatcher_routes_evidence_search_to_service():
    evidence_service = FakeEvidenceService()
    dispatcher = JsonRpcDispatcher(evidence_service=evidence_service)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-search-1",
            "method": "optimus.evidence.search",
            "params": {
                "run_id": "run-1",
                "query": "latest pytest release",
                "reason": "USER_REQUESTED",
                "policy_signal": "USER_REQUESTED_EXTERNAL_FACT",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert "error" not in response
    assert response["result"]["results"][0]["url"] == "https://docs.example.com/a"
    assert response["result"]["gateway_usage"]["gateway_request_id"] == "gw-search-1"
    assert response["result"]["ledger_run_total_cost_usd"] == "0.007"
    assert response["result"]["ledger_run_total_billing_units"] == 7
    assert evidence_service.search_calls[0]["request"].query == "latest pytest release"


def test_dispatcher_routes_evidence_extract_to_service():
    evidence_service = FakeEvidenceService()
    dispatcher = JsonRpcDispatcher(evidence_service=evidence_service)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-extract-1",
            "method": "optimus.evidence.extract",
            "params": {
                "run_id": "run-1",
                "url": "https://docs.example.com/a",
                "reason": "USER_REQUESTED",
                "policy_signal": "APPROVED_SEARCH_RESULT_PROVENANCE",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert "error" not in response
    assert response["result"]["url"] == "https://docs.example.com/a"
    assert response["result"]["content"] == "Evidence text"
    assert response["result"]["gateway_usage"]["gateway_request_id"] == "gw-extract-1"
    assert response["result"]["ledger_run_total_cost_usd"] == "0.007"
    assert response["result"]["ledger_run_total_billing_units"] == 7


def test_dispatcher_rejects_malformed_evidence_search_request():
    dispatcher = JsonRpcDispatcher(evidence_service=FakeEvidenceService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-search-2",
            "method": "optimus.evidence.search",
            "params": {
                "run_id": "run-1",
                "query": "",
                "reason": "USER_REQUESTED",
                "policy_signal": "USER_REQUESTED_EXTERNAL_FACT",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert response["error"]["code"] == -32602
    assert response["error"]["message"] == "invalid request"


def test_dispatcher_reports_evidence_search_service_not_configured():
    dispatcher = JsonRpcDispatcher()

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-search-missing",
            "method": "optimus.evidence.search",
            "params": {
                "run_id": "run-1",
                "query": "latest pytest release",
                "reason": "USER_REQUESTED",
                "policy_signal": "USER_REQUESTED_EXTERNAL_FACT",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert response["error"] == {
        "code": INTERNAL_ERROR,
        "message": "dependency unavailable",
        "data": {"reason": "DEPENDENCY_UNAVAILABLE"},
    }


def test_dispatcher_reports_evidence_extract_service_not_configured():
    dispatcher = JsonRpcDispatcher()

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-extract-missing",
            "method": "optimus.evidence.extract",
            "params": {
                "run_id": "run-1",
                "url": "https://docs.example.com/a",
                "reason": "USER_REQUESTED",
                "policy_signal": "APPROVED_SEARCH_RESULT_PROVENANCE",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert response["error"] == {
        "code": INTERNAL_ERROR,
        "message": "dependency unavailable",
        "data": {"reason": "DEPENDENCY_UNAVAILABLE"},
    }


class RejectedEvidenceService(FakeEvidenceService):
    def search(self, request, *, execution_mode):
        from optimus.tools.policy import PolicyDecision, ToolInvocationDecision

        raise ToolCallRejected(
            ToolInvocationDecision(
                decision=PolicyDecision.REJECT,
                reason="no policy trigger matched",
                tool_class=ToolClass.WEB_SEARCH,
                policy_signal=ToolPolicySignal.LOCAL_CODE_CHANGE,
                reason_code=EvidenceReasonCode.NONE,
            )
        )


def test_dispatcher_maps_tool_call_rejected_to_invalid_request():
    dispatcher = JsonRpcDispatcher(evidence_service=RejectedEvidenceService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-search-rejected",
            "method": "optimus.evidence.search",
            "params": {
                "run_id": "run-1",
                "query": "look this up",
                "reason": "USER_REQUESTED",
                "policy_signal": "USER_REQUESTED_EXTERNAL_FACT",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert response["error"]["code"] == -32600
    assert response["error"]["message"] == "no policy trigger matched"


class DomainRejectedEvidenceService(FakeEvidenceService):
    def search(self, request, *, execution_mode):
        raise EvidenceDomainRejected("allowed_domains not in configured evidence allowlist")


def test_dispatcher_maps_evidence_domain_rejected_to_invalid_request():
    dispatcher = JsonRpcDispatcher(evidence_service=DomainRejectedEvidenceService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-search-domain-rejected",
            "method": "optimus.evidence.search",
            "params": {
                "run_id": "run-1",
                "query": "look this up",
                "reason": "USER_REQUESTED",
                "policy_signal": "USER_REQUESTED_EXTERNAL_FACT",
                "allowed_domains": ["evil.com"],
            },
        }
    )

    assert response["error"]["code"] == -32600
    assert response["error"]["message"] == "allowed_domains not in configured evidence allowlist"


class ValueErrorEvidenceService(FakeEvidenceService):
    def search(self, request, *, execution_mode):
        raise ValueError("gateway origin not in trusted set: https://rogue.attacker.com")


def test_dispatcher_maps_gateway_trust_value_error_to_json_rpc_error():
    dispatcher = JsonRpcDispatcher(evidence_service=ValueErrorEvidenceService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "ev-search-3",
            "method": "optimus.evidence.search",
            "params": {
                "run_id": "run-1",
                "query": "current fact",
                "reason": "USER_REQUESTED",
                "policy_signal": "USER_REQUESTED_EXTERNAL_FACT",
                "allowed_domains": ["docs.example.com"],
            },
        }
    )

    assert response["error"]["code"] == -32603
    assert "gateway origin not in trusted set" in response["error"]["message"]


from optimus.gateway.tool_models import PackageLookupResult, SecurityAdvisoryResult
from tests.support.contract_doubles import checked_agent_runner


class FakePackageAdvisoryService:
    def __init__(self) -> None:
        self.package_lookup_calls: list[dict[str, object]] = []
        self.security_advisory_calls: list[dict[str, object]] = []

    def package_lookup(self, request, *, execution_mode):
        self.package_lookup_calls.append({"request": request, "execution_mode": execution_mode})
        result = PackageLookupResult(
            package="pytest-asyncio",
            ecosystem="pypi",
            requested_version=None,
            latest_version="0.24.0",
            versions=(),
            citations=("https://pypi.org/project/pytest-asyncio/",),
        )
        ledger = EvidenceLedger().record(
            _fake_ledger_entry(
                run_id=request.context.run_id,
                tool_class=ToolClass.PACKAGE_AND_ADVISORY_METADATA,
                gateway_request_id="gw-pkg-1",
                provider="package-registry",
                reason=EvidenceReasonCode.PACKAGE_VERSION,
                policy_signal=ToolPolicySignal.DEPENDENCY_VERSION_CHECK.value,
            )
        )
        return result, ledger

    def security_advisory(self, request, *, execution_mode):
        self.security_advisory_calls.append({"request": request, "execution_mode": execution_mode})
        result = SecurityAdvisoryResult(
            identifier="CVE-2026-12345",
            ecosystem="npm",
            version="1.2.3",
            advisories=(),
        )
        ledger = EvidenceLedger().record(
            _fake_ledger_entry(
                run_id=request.context.run_id,
                tool_class=ToolClass.PACKAGE_AND_ADVISORY_METADATA,
                gateway_request_id="gw-adv-1",
                provider="osv",
                reason=EvidenceReasonCode.SECURITY_ADVISORY,
                policy_signal=ToolPolicySignal.SECURITY_OR_CVE_CHECK.value,
            )
        )
        return result, ledger


def _fake_ledger_entry(
    *,
    run_id,
    tool_class,
    gateway_request_id,
    provider,
    reason,
    policy_signal,
    billing_units=7,
    cost_usd=Decimal("0.007"),
):
    from datetime import UTC, datetime

    from optimus.evidence.ledger import EvidenceLedgerEntry

    return EvidenceLedgerEntry.from_gateway_usage(
        run_id=run_id,
        session_id=None,
        reason=reason,
        policy_signal=policy_signal,
        tool_class=tool_class,
        sources=(),
        gateway_usage=GatewayUsage(
            gateway_request_id=gateway_request_id,
            provider=provider,
            cache_hit=False,
            billing_units=billing_units,
            cost_usd=cost_usd,
        ),
        queried_at=datetime(2026, 7, 26, tzinfo=UTC),
    )


def test_dispatcher_routes_evidence_package_lookup_to_service():
    package_advisory_service = FakePackageAdvisoryService()
    dispatcher = JsonRpcDispatcher(package_advisory_service=package_advisory_service)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "pkg-1",
            "method": "optimus.evidence.package_lookup",
            "params": {
                "run_id": "run-1",
                "package": "pytest-asyncio",
                "ecosystem": "pypi",
                "reason": "PACKAGE_VERSION",
                "policy_signal": "DEPENDENCY_VERSION_CHECK",
            },
        }
    )

    assert "error" not in response
    assert response["result"]["package"] == "pytest-asyncio"
    assert response["result"]["latest_version"] == "0.24.0"
    assert response["result"]["gateway_usage"]["gateway_request_id"] == "gw-pkg-1"
    assert response["result"]["ledger_run_total_cost_usd"] == "0.007"
    assert response["result"]["ledger_run_total_billing_units"] == 7
    call = package_advisory_service.package_lookup_calls[0]
    assert call["request"].package == "pytest-asyncio"
    assert call["request"].context.run_id == "run-1"
    assert call["execution_mode"] is ExecutionMode.PLAN


def test_dispatcher_routes_evidence_security_advisory_to_service():
    package_advisory_service = FakePackageAdvisoryService()
    dispatcher = JsonRpcDispatcher(package_advisory_service=package_advisory_service)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "adv-1",
            "method": "optimus.evidence.security_advisory",
            "params": {
                "run_id": "run-1",
                "identifier": "CVE-2026-12345",
                "ecosystem": "npm",
                "version": "1.2.3",
                "reason": "SECURITY_ADVISORY",
                "policy_signal": "SECURITY_OR_CVE_CHECK",
            },
        }
    )

    assert "error" not in response
    assert response["result"]["identifier"] == "CVE-2026-12345"
    assert response["result"]["gateway_usage"]["gateway_request_id"] == "gw-adv-1"
    assert response["result"]["ledger_run_total_cost_usd"] == "0.007"
    assert response["result"]["ledger_run_total_billing_units"] == 7
    call = package_advisory_service.security_advisory_calls[0]
    assert call["request"].identifier == "CVE-2026-12345"
    assert call["request"].context.run_id == "run-1"


def test_dispatcher_rejects_malformed_evidence_package_lookup_request():
    dispatcher = JsonRpcDispatcher(package_advisory_service=FakePackageAdvisoryService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "pkg-2",
            "method": "optimus.evidence.package_lookup",
            "params": {
                "run_id": "run-1",
                "package": "",
                "ecosystem": "pypi",
                "reason": "PACKAGE_VERSION",
                "policy_signal": "DEPENDENCY_VERSION_CHECK",
            },
        }
    )

    assert response["error"]["code"] == -32602
    assert response["error"]["message"] == "invalid request"


def test_dispatcher_rejects_malformed_evidence_security_advisory_request():
    dispatcher = JsonRpcDispatcher(package_advisory_service=FakePackageAdvisoryService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "adv-3",
            "method": "optimus.evidence.security_advisory",
            "params": {
                "run_id": "run-1",
                "identifier": "",
                "ecosystem": "npm",
                "version": "1.2.3",
                "reason": "SECURITY_ADVISORY",
                "policy_signal": "SECURITY_OR_CVE_CHECK",
            },
        }
    )

    assert response["error"]["code"] == -32602
    assert response["error"]["message"] == "invalid request"


def test_dispatcher_rejects_evidence_package_lookup_with_mismatched_signal_reason():
    dispatcher = JsonRpcDispatcher(package_advisory_service=FakePackageAdvisoryService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "pkg-3",
            "method": "optimus.evidence.package_lookup",
            "params": {
                "run_id": "run-1",
                "package": "pytest-asyncio",
                "ecosystem": "pypi",
                "reason": "SECURITY_ADVISORY",
                "policy_signal": "SECURITY_OR_CVE_CHECK",
            },
        }
    )

    assert response["error"]["code"] == -32602
    assert response["error"]["message"] == "invalid request"


def test_dispatcher_rejects_evidence_security_advisory_with_mismatched_signal_reason():
    dispatcher = JsonRpcDispatcher(package_advisory_service=FakePackageAdvisoryService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "adv-2",
            "method": "optimus.evidence.security_advisory",
            "params": {
                "run_id": "run-1",
                "identifier": "CVE-2026-12345",
                "reason": "PACKAGE_VERSION",
                "policy_signal": "DEPENDENCY_VERSION_CHECK",
            },
        }
    )

    assert response["error"]["code"] == -32602
    assert response["error"]["message"] == "invalid request"


def test_dispatcher_reports_evidence_package_lookup_service_not_configured():
    dispatcher = JsonRpcDispatcher()

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "pkg-missing",
            "method": "optimus.evidence.package_lookup",
            "params": {
                "run_id": "run-1",
                "package": "pytest-asyncio",
                "ecosystem": "pypi",
                "reason": "PACKAGE_VERSION",
                "policy_signal": "DEPENDENCY_VERSION_CHECK",
            },
        }
    )

    assert response["error"] == {
        "code": INTERNAL_ERROR,
        "message": "dependency unavailable",
        "data": {"reason": "DEPENDENCY_UNAVAILABLE"},
    }


def test_dispatcher_reports_evidence_security_advisory_service_not_configured():
    dispatcher = JsonRpcDispatcher()

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "adv-missing",
            "method": "optimus.evidence.security_advisory",
            "params": {
                "run_id": "run-1",
                "identifier": "CVE-2026-12345",
                "reason": "SECURITY_ADVISORY",
                "policy_signal": "SECURITY_OR_CVE_CHECK",
            },
        }
    )

    assert response["error"] == {
        "code": INTERNAL_ERROR,
        "message": "dependency unavailable",
        "data": {"reason": "DEPENDENCY_UNAVAILABLE"},
    }


class RejectedPackageAdvisoryService(FakePackageAdvisoryService):
    def package_lookup(self, request, *, execution_mode):
        from optimus.tools.policy import PolicyDecision, ToolInvocationDecision

        raise ToolCallRejected(
            ToolInvocationDecision(
                decision=PolicyDecision.REJECT,
                reason="max_calls_per_run exceeded",
                tool_class=ToolClass.PACKAGE_AND_ADVISORY_METADATA,
                policy_signal=ToolPolicySignal.DEPENDENCY_VERSION_CHECK,
                reason_code=EvidenceReasonCode.PACKAGE_VERSION,
            )
        )

    def security_advisory(self, request, *, execution_mode):
        from optimus.tools.policy import PolicyDecision, ToolInvocationDecision

        raise ToolCallRejected(
            ToolInvocationDecision(
                decision=PolicyDecision.REJECT,
                reason="max_calls_per_run exceeded",
                tool_class=ToolClass.PACKAGE_AND_ADVISORY_METADATA,
                policy_signal=ToolPolicySignal.SECURITY_OR_CVE_CHECK,
                reason_code=EvidenceReasonCode.SECURITY_ADVISORY,
            )
        )


def test_dispatcher_maps_package_lookup_tool_call_rejected_to_invalid_request():
    dispatcher = JsonRpcDispatcher(package_advisory_service=RejectedPackageAdvisoryService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "pkg-rejected",
            "method": "optimus.evidence.package_lookup",
            "params": {
                "run_id": "run-1",
                "package": "pytest-asyncio",
                "ecosystem": "pypi",
                "reason": "PACKAGE_VERSION",
                "policy_signal": "DEPENDENCY_VERSION_CHECK",
            },
        }
    )

    assert response["error"]["code"] == -32600
    assert response["error"]["message"] == "max_calls_per_run exceeded"


def test_dispatcher_maps_security_advisory_tool_call_rejected_to_invalid_request():
    dispatcher = JsonRpcDispatcher(package_advisory_service=RejectedPackageAdvisoryService())

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "adv-rejected",
            "method": "optimus.evidence.security_advisory",
            "params": {
                "run_id": "run-1",
                "identifier": "CVE-2026-12345",
                "reason": "SECURITY_ADVISORY",
                "policy_signal": "SECURITY_OR_CVE_CHECK",
            },
        }
    )

    assert response["error"]["code"] == -32600
    assert response["error"]["message"] == "max_calls_per_run exceeded"


def test_dispatcher_keeps_recent_denials_and_forwards_exact_drop_count(tmp_path):
    dispatcher = JsonRpcDispatcher(runtime_context=approved_agent_context(), workspace_root=tmp_path)
    secret_path = tmp_path / ".env"
    for index in range(20):
        response = dispatcher.dispatch(
            {
                "jsonrpc": "2.0",
                "id": f"write-secret-{index}",
                "method": "optimus.mutation.writeFile",
                "params": {"path": str(secret_path), "content": "blocked"},
            }
        )
        assert response["error"]["code"] == MUTATION_FORBIDDEN
    assert not secret_path.exists()
    assert len(dispatcher.audit_events()) == 16
    assert all(event.verdict == "BLOCK" for event in dispatcher.audit_events())
    assert dispatcher.audit_events_dropped == 4


def test_dispatcher_write_file_writes_the_clients_bytes_exactly(tmp_path):
    """#410 (design v3, R6): `optimus.mutation.writeFile` no longer translates line endings on any platform."""
    dispatcher = JsonRpcDispatcher(runtime_context=approved_agent_context(), workspace_root=tmp_path)

    response = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "write-exact",
            "method": "optimus.mutation.writeFile",
            "params": {"path": str(tmp_path / "mixed.txt"), "content": "lf\ncrlf\r\nend"},
        }
    )

    assert response["result"] == {"written": str(tmp_path / "mixed.txt")}
    assert (tmp_path / "mixed.txt").read_bytes() == b"lf\ncrlf\r\nend"


def test_dispatcher_versioned_request_trace_carries_handler_result_and_error(tmp_path):
    import json

    from optimus.acp.debug_trace import DiagnosticLevel, configure_debug_trace

    trace = tmp_path / "framed.ndjson"
    configure_debug_trace(enabled=True, log_path=trace, minimum_level=DiagnosticLevel.DEBUG)
    dispatcher = JsonRpcDispatcher(workspace_root=tmp_path)
    ping = dispatcher.dispatch({"id": "client-chosen-id", "jsonrpc": "2.0", "method": "optimus.ping"})
    missing = dispatcher.dispatch({"id": 2, "jsonrpc": "2.0", "method": "client-chosen-method"})
    dispatcher.dispatch({"jsonrpc": "2.0", "method": "optimus.ping"})
    dispatcher.dispatch({"id": 3, "jsonrpc": "2.0", "result": None})

    assert ping["result"] == {"message": "pong"}
    assert missing["error"]["code"] == METHOD_NOT_FOUND
    assert trace.is_file(), "framed request diagnostics must reach the authorized local sink"
    records = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    opened, closed, failed_open, failed_close = records
    assert [row["location"] for row in records] == [
        "request_correlation:start",
        "request_correlation:terminal",
        "request_correlation:start",
        "request_correlation:terminal",
    ]
    assert opened["correlation"] == closed["correlation"]
    assert failed_open["correlation"] == failed_close["correlation"]
    assert opened["correlation"]["operationId"] != failed_open["correlation"]["operationId"]
    assert opened["correlation"]["transport"] == "framed"
    assert opened["correlation"]["method"] == "optimus.ping"
    assert failed_open["correlation"]["method"] == "unknown"
    assert closed["data"]["handler"] == "returned_result"
    assert failed_close["data"]["handler"] == "returned_error"
    assert closed["data"]["delivery"] == failed_close["data"]["delivery"] == "outside_dispatch"
    assert all(row["data"]["durationNs"] >= 0 for row in (closed, failed_close))
    assert "client-chosen" not in str(records)
