"""Plan 12.17 Task 2, control P1: the PUBLIC_METADATA surface in the permission policy and the pre-tool guard."""

from __future__ import annotations

import pytest

from optimus.guardrails.permissions import ImpactClass, PermissionPolicy, PermissionRequest, PermissionVerdict, ToolSurface
from optimus.guardrails.pre_tool import PreToolGuard, PreToolRequest, PreToolVerdict
from optimus.runtime.modes import ExecutionMode
from optimus_security.dependency_policy import ADVISORY_ROUTE, MAVEN_ROUTE

ROUTE = (MAVEN_ROUTE, "model")


def _request(mode: ExecutionMode, route: object = ROUTE, **extra: object) -> PermissionRequest:
    return PermissionRequest(
        run_id="run-1",
        session_id="s-1",
        execution_mode=mode,
        tool_surface=ToolSurface.PUBLIC_METADATA,
        action="dependency model",
        public_metadata_route=route,  # type: ignore[arg-type]
        **extra,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_a_fixed_route_is_allowed_in_chat_and_agent_at_medium_impact_without_a_first_use_hold(mode: ExecutionMode) -> None:
    decision = PermissionPolicy(public_metadata_enabled=True).decide(_request(mode, first_time_tool=True))
    assert decision.verdict is PermissionVerdict.ALLOW
    assert decision.rule_id == "allow.public_metadata.fixed_route"
    assert decision.impact_class is ImpactClass.MEDIUM
    assert not decision.requires_human_approval


def test_plan_mode_is_denied_even_when_enabled() -> None:
    decision = PermissionPolicy(public_metadata_enabled=True).decide(_request(ExecutionMode.PLAN))
    assert (decision.verdict, decision.rule_id) == (PermissionVerdict.DENY, "mode.plan.no_public_metadata")


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_an_unenabled_policy_denies(mode: ExecutionMode) -> None:
    for policy in (PermissionPolicy(), PermissionPolicy(public_metadata_enabled=False)):
        decision = policy.decide(_request(mode))
        assert (decision.verdict, decision.rule_id) == (PermissionVerdict.DENY, "deny.public_metadata.disabled")


@pytest.mark.parametrize(
    "route",
    [
        None,
        (MAVEN_ROUTE,),
        (MAVEN_ROUTE, "osv_batch"),
        (ADVISORY_ROUTE, "model"),
        ("/v1/tools/web/search", "model"),
        [MAVEN_ROUTE, "model"],
    ],
)
@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_a_missing_or_malformed_route_is_denied_before_any_fallback(mode: ExecutionMode, route: object) -> None:
    decision = PermissionPolicy(public_metadata_enabled=True).decide(_request(mode, route))
    assert (decision.verdict, decision.rule_id) == (PermissionVerdict.DENY, "deny.public_metadata.malformed_route")


@pytest.mark.parametrize(
    ("surface", "rule_id"),
    [
        (ToolSurface.WEB, "mode.plan_chat.no_side_effects"),
        (ToolSurface.SHELL, "mode.plan_chat.no_shell"),
        (ToolSurface.MCP, "mode.plan_chat.no_side_effects"),
        (ToolSurface.FILE_WRITE, "mode.plan_chat.no_side_effects"),
        (ToolSurface.SHADOW_APPLY, "mode.plan_chat.no_side_effects"),
    ],
)
def test_enabling_the_surface_leaves_chat_denying_everything_else(surface: ToolSurface, rule_id: str) -> None:
    request = PermissionRequest(
        run_id="run-1",
        session_id="s-1",
        execution_mode=ExecutionMode.CHAT,
        tool_surface=surface,
        action="x",
        approval_granted=True,
        public_metadata_route=ROUTE,
    )
    decision = PermissionPolicy(public_metadata_enabled=True).decide(request)
    assert (decision.verdict, decision.rule_id) == (PermissionVerdict.DENY, rule_id)


def _guard(tmp_path, *, enabled: bool) -> PreToolGuard:
    return PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=(), public_metadata_enabled=enabled)


def _pre(mode: ExecutionMode = ExecutionMode.CHAT, route: object = ROUTE, **extra: object) -> PreToolRequest:
    return PreToolRequest(
        run_id="run-1",
        session_id="s-1",
        execution_mode=mode,
        tool_surface=ToolSurface.PUBLIC_METADATA,
        action="dependency model",
        public_metadata_route=route,  # type: ignore[arg-type]
        **extra,  # type: ignore[arg-type]
    )


def test_the_guard_forwards_the_route_and_allows_a_fixed_route(tmp_path) -> None:
    guard = _guard(tmp_path, enabled=True)
    result = guard.check(_pre())
    assert (result.verdict, result.rule_id) == (PreToolVerdict.ALLOW, "allow.public_metadata.fixed_route")
    assert guard.audit_events()[-1].tool_surface == "public_metadata"


def test_the_guard_built_for_a_workspace_is_off_by_default(tmp_path) -> None:
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=())
    result = guard.check(_pre())
    assert (result.verdict, result.rule_id) == (PreToolVerdict.BLOCK, "deny.public_metadata.disabled")


def test_the_request_has_no_way_to_carry_enablement() -> None:
    assert "public_metadata_enabled" not in PreToolRequest.__dataclass_fields__
    assert "public_metadata_enabled" not in PermissionRequest.__dataclass_fields__


@pytest.mark.parametrize(
    "extra",
    [
        {"target_path": "https://evil.test/x.pom"},
        {"target_path": ""},
        {"requested_relative_path": "pom.xml"},
        {"command": ("curl", "https://evil.test")},
        {"mcp_server_id": "srv"},
        {"mcp_arguments": {"url": "https://evil.test"}},
    ],
)
def test_validation_refuses_a_caller_destination_even_when_permission_allows(tmp_path, extra: dict[str, object]) -> None:
    result = _guard(tmp_path, enabled=True).check(_pre(**extra))
    assert (result.verdict, result.rule_id) == (PreToolVerdict.BLOCK, "pre_tool.public_metadata.caller_destination")


def test_validation_rechecks_the_route_independently_of_the_policy(tmp_path) -> None:
    class _AllowAll(PermissionPolicy):
        def decide(self, request):  # type: ignore[override]
            return PermissionPolicy(public_metadata_enabled=True).decide(
                PermissionRequest(**{**request.__dict__, "public_metadata_route": ROUTE})
            )

    guard = _guard(tmp_path, enabled=True)
    guard._permission_policy = _AllowAll()  # noqa: SLF001 - a policy that wrongly allows must still meet validation
    result = guard.check(_pre(route=(MAVEN_ROUTE, "nope")))
    assert (result.verdict, result.rule_id) == (PreToolVerdict.BLOCK, "pre_tool.public_metadata.route")


def test_plan_mode_is_blocked_by_the_guard(tmp_path) -> None:
    result = _guard(tmp_path, enabled=True).check(_pre(ExecutionMode.PLAN))
    assert (result.verdict, result.rule_id) == (PreToolVerdict.BLOCK, "mode.plan.no_public_metadata")
