from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

from optimus.guardrails.audit import InMemoryAuditSink, ToolInvocationAuditEvent
from optimus.guardrails.command_safety import CommandSafetyValidator
from optimus.guardrails.mcp_trust import MCPServerManifest, MCPTrustRegistry
from optimus.guardrails.native_recipe import Invocation
from optimus.guardrails.network_safety import NetworkSafetyValidator
from optimus.guardrails.path_safety import PathSafetyValidator
from optimus.guardrails.permissions import PermissionPolicy, PermissionRequest, PermissionVerdict, ToolSurface
from optimus.guardrails.validation import ValidationVerdict
from optimus.runtime.modes import ExecutionMode, GenerationScope
from optimus.telemetry.subjects import sanitize_workspace_text
from optimus_security.dependency_policy import is_closed_route

McpAuthority = Literal["legacy_manifest", "client_session"]


class PreToolVerdict(StrEnum):
    ALLOW = "ALLOW"
    BLOCK = "BLOCK"
    HOLD = "HOLD"


@dataclass(frozen=True)
class PreToolRequest:
    run_id: str
    session_id: str | None
    execution_mode: ExecutionMode
    tool_surface: ToolSurface
    action: str
    command: tuple[str, ...] = ()
    target_path: str | None = None
    generation_scope: GenerationScope = GenerationScope.INLINE_SNIPPET
    approval_granted: bool = False
    first_time_tool: bool = False
    approver: str | None = None
    mcp_server_id: str | None = None
    mcp_tool_name: str | None = None
    mcp_manifest: MCPServerManifest | None = None
    environment: Mapping[str, str] = field(default_factory=dict)
    mcp_authority: McpAuthority = "legacy_manifest"
    mcp_arguments: Mapping[str, Any] | None = None
    mcp_one_call_approval: str | None = None
    # Plan 12.2 READ + W, file surfaces only: the model's requested workspace-relative path, exactly as given, beside the
    # resolved ``target_path``; and whether the caller could not resolve the target (it is then never read or written).
    requested_relative_path: str | None = None
    target_unresolved: bool = False
    # Plan 12.17: (route, operation) for PUBLIC_METADATA. The Gateway owns the destination; a caller never names one.
    public_metadata_route: tuple[str, str] | None = None
    # Plan 12.18: the typed native recipe ``command`` was built from; the validator admits nothing else for it.
    recipe: Invocation | None = None


@dataclass(frozen=True)
class PreToolResult:
    verdict: PreToolVerdict
    rule_id: str
    reason: str
    requires_human_approval: bool = False

    @property
    def allowed(self) -> bool:
        return self.verdict is PreToolVerdict.ALLOW


class ClientMcpAuthorizerProtocol(Protocol):
    def authorize(self, request: PreToolRequest) -> Any: ...


class PreToolGuard:
    """
    Represents a guard that performs safety and permission checks for tool invocation.

    The PreToolGuard enforces security, permission, and safety policies for running
    tools in different surfaces (e.g., shell commands, file operations, web requests,
    or MCP calls). It utilizes validators for various safety checks and employs
    a permission policy to make decision verdicts. Additionally, the guard records
    audit events for transparency and reporting purposes.

    :ivar permission_policy: The policy governing permissions for tool invocation.
    :type permission_policy: PermissionPolicy
    :ivar command_validator: Validator to ensure safety of shell commands.
    :type command_validator: CommandSafetyValidator
    :ivar path_validator: Validator to ensure safety of file read/write paths.
    :type path_validator: PathSafetyValidator
    :ivar network_validator: Validator to ensure safety of URLs for web tool surfaces.
    :type network_validator: NetworkSafetyValidator
    :ivar workspace_root: The absolute path indicating the workspace root, if set.
    :type workspace_root: Path | None
    :ivar audit_sink: Sink for logging audit events during tool invocations.
    :type audit_sink: InMemoryAuditSink
    :ivar mcp_trust_registry: Trust registry for validating MCP tool calls, if applicable.
    :type mcp_trust_registry: MCPTrustRegistry | None
    """

    def __init__(
        self,
        *,
        permission_policy: PermissionPolicy,
        command_validator: CommandSafetyValidator,
        path_validator: PathSafetyValidator,
        network_validator: NetworkSafetyValidator,
        workspace_root: str | Path | None = None,
        audit_sink: InMemoryAuditSink | None = None,
        mcp_trust_registry: MCPTrustRegistry | None = None,
        client_mcp_authorizer: ClientMcpAuthorizerProtocol | None = None,
    ) -> None:
        self._permission_policy = permission_policy
        self._command_validator = command_validator
        self._path_validator = path_validator
        self._network_validator = network_validator
        self._workspace_root = Path(workspace_root).resolve() if workspace_root is not None else None
        self._audit_sink = audit_sink or InMemoryAuditSink()
        self._mcp_trust_registry = mcp_trust_registry
        self._client_mcp_authorizer = client_mcp_authorizer

    @classmethod
    def for_workspace(
        cls,
        *,
        workspace_root: str | Path,
        allowed_network_hosts: tuple[str, ...],
        mcp_trust_registry: MCPTrustRegistry | None = None,
        client_mcp_authorizer: ClientMcpAuthorizerProtocol | None = None,
        public_metadata_enabled: bool = False,
    ) -> "PreToolGuard":
        return cls(
            permission_policy=PermissionPolicy(public_metadata_enabled=public_metadata_enabled),
            command_validator=CommandSafetyValidator(workspace_root=workspace_root, allowed_network_hosts=allowed_network_hosts),
            path_validator=PathSafetyValidator(workspace_root=workspace_root),
            network_validator=NetworkSafetyValidator(allowed_hosts=allowed_network_hosts),
            workspace_root=workspace_root,
            mcp_trust_registry=mcp_trust_registry,
            client_mcp_authorizer=client_mcp_authorizer,
        )

    def check(self, request: PreToolRequest) -> PreToolResult:
        if request.tool_surface is ToolSurface.MCP and request.mcp_authority == "client_session":
            return self._check_client_mcp(request)

        permission = self._permission_policy.decide(
            PermissionRequest(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                tool_surface=request.tool_surface,
                action=request.action,
                command=request.command,
                target_path=request.target_path,
                generation_scope=request.generation_scope,
                approval_granted=request.approval_granted,
                first_time_tool=request.first_time_tool,
                public_metadata_route=request.public_metadata_route,
                file_workspace_root=None if request.target_unresolved else self._workspace_root,
            )
        )
        if permission.verdict is PermissionVerdict.DENY:
            result = PreToolResult(PreToolVerdict.BLOCK, permission.rule_id, permission.reason)
            self._audit(request, result, permission.layer.value, (permission.rule_id,))
            return result
        # Approval cannot override a write-path denial, so check that surface even before approval.
        if permission.verdict is not PermissionVerdict.HOLD or request.tool_surface is ToolSurface.FILE_WRITE:
            validation_result = self._validate_surface(request)
            if validation_result is not None and (
                permission.verdict is not PermissionVerdict.HOLD or validation_result.verdict is PreToolVerdict.BLOCK
            ):
                failed_checks = () if validation_result.verdict is PreToolVerdict.ALLOW else (validation_result.rule_id,)
                self._audit(request, validation_result, "pre_tool", failed_checks)
                return validation_result

        if permission.verdict is PermissionVerdict.HOLD:
            result = PreToolResult(PreToolVerdict.HOLD, permission.rule_id, permission.reason, True)
            self._audit(request, result, permission.layer.value, (permission.rule_id,))
            return result

        result = PreToolResult(PreToolVerdict.ALLOW, permission.rule_id, permission.reason)
        self._audit(request, result, permission.layer.value, ())
        return result

    def audit_events(self) -> tuple[ToolInvocationAuditEvent, ...]:
        return self._audit_sink.events()

    @property
    def audit_event_limit(self) -> int:
        return self._audit_sink.max_events

    @property
    def audit_events_dropped(self) -> int:
        return self._audit_sink.dropped_count

    def _check_client_mcp(self, request: PreToolRequest) -> PreToolResult:
        if self._client_mcp_authorizer is None:
            result = PreToolResult(
                PreToolVerdict.HOLD,
                "mcp.client.authorizer_required",
                "client_session MCP calls require a ClientMcpCallAuthorizer",
                True,
            )
            self._audit(request, result, "pre_tool", (result.rule_id,))
            return result

        # Mode gate first (Plan/Chat must still deny side effects).
        mode_permission = self._permission_policy.decide(
            PermissionRequest(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                tool_surface=request.tool_surface,
                action=request.action,
                command=request.command,
                target_path=request.target_path,
                generation_scope=request.generation_scope,
                approval_granted=request.approval_granted,
                first_time_tool=request.first_time_tool,
                metadata={"mcp_authority": "client_session", "mcp_effect": "read"},
            )
        )
        if mode_permission.verdict is PermissionVerdict.DENY:
            result = PreToolResult(PreToolVerdict.BLOCK, mode_permission.rule_id, mode_permission.reason)
            self._audit(request, result, mode_permission.layer.value, (mode_permission.rule_id,))
            return result

        decision = self._client_mcp_authorizer.authorize(request)
        effect = getattr(decision, "effective_effect", "write")
        # Pass effective effect through PermissionPolicy for project-allow / write HOLD handoff.
        permission = self._permission_policy.decide(
            PermissionRequest(
                run_id=request.run_id,
                session_id=request.session_id,
                execution_mode=request.execution_mode,
                tool_surface=request.tool_surface,
                action=request.action,
                command=request.command,
                target_path=request.target_path,
                generation_scope=request.generation_scope,
                approval_granted=bool(getattr(decision, "allowed", False)),
                first_time_tool=request.first_time_tool,
                metadata={"mcp_authority": "client_session", "mcp_effect": str(effect)},
            )
        )
        if permission.verdict is PermissionVerdict.DENY:
            result = PreToolResult(PreToolVerdict.BLOCK, permission.rule_id, permission.reason)
            self._audit(request, result, permission.layer.value, (permission.rule_id,))
            return result

        verdict_name = str(getattr(decision, "verdict", "BLOCK"))
        if verdict_name == "ALLOW" and getattr(decision, "allowed", False):
            result = PreToolResult(PreToolVerdict.ALLOW, decision.rule_id, decision.reason)
            self._audit(request, result, "pre_tool", ())
            return result
        if verdict_name == "HOLD" or getattr(decision, "requires_human_approval", False):
            result = PreToolResult(
                PreToolVerdict.HOLD,
                decision.rule_id,
                decision.reason,
                True,
            )
            self._audit(request, result, "pre_tool", (decision.rule_id,))
            return result
        result = PreToolResult(PreToolVerdict.BLOCK, decision.rule_id, decision.reason)
        self._audit(request, result, "pre_tool", (decision.rule_id,))
        return result

    def _validate_surface(self, request: PreToolRequest) -> PreToolResult | None:
        if request.tool_surface is ToolSurface.SHELL:
            if request.recipe is not None:
                validation = self._command_validator.validate_recipe(request.command, request.recipe, approved=request.approval_granted)
            else:
                validation = self._command_validator.validate(request.command, env=request.environment)
            return _pre_tool_result(validation.verdict, validation.rule_id, validation.reason)
        if request.tool_surface is ToolSurface.FILE_WRITE and request.target_path:
            validation = self._path_validator.validate_write(
                request.target_path,
                requested_relative_path=request.requested_relative_path,
                target_unresolved=request.target_unresolved,
                allow_java_token=True,
            )
            return _pre_tool_result(validation.verdict, validation.rule_id, validation.reason)
        if request.tool_surface is ToolSurface.FILE_READ and request.target_path:
            validation = self._path_validator.validate_read(
                request.target_path,
                requested_relative_path=request.requested_relative_path,
                target_unresolved=request.target_unresolved,
                allow_java_token=True,
            )
            return _pre_tool_result(validation.verdict, validation.rule_id, validation.reason)
        # #603: a target that was given is judged even when it is empty; only a request with no target is not.
        if request.tool_surface is ToolSurface.WEB and request.target_path is not None:
            validation = self._network_validator.validate_url(request.target_path)
            return _pre_tool_result(validation.verdict, validation.rule_id, validation.reason)
        if request.tool_surface is ToolSurface.PUBLIC_METADATA:
            return _public_metadata_validation(request)
        if request.tool_surface is ToolSurface.MCP:
            if self._mcp_trust_registry is None:
                return PreToolResult(
                    PreToolVerdict.HOLD,
                    "mcp.requires_plan6_trust_registry",
                    "MCP calls require the Plan 6 trust registry",
                    True,
                )
            if request.mcp_server_id is None or request.mcp_tool_name is None or request.mcp_manifest is None:
                return PreToolResult(
                    PreToolVerdict.HOLD,
                    "mcp.missing_trust_metadata",
                    "MCP calls require server id, tool name, and manifest metadata",
                    True,
                )
            decision = self._mcp_trust_registry.validate_tool_call(
                server_id=request.mcp_server_id,
                manifest=request.mcp_manifest,
                tool_name=request.mcp_tool_name,
            )
            if decision.allowed:
                return PreToolResult(PreToolVerdict.ALLOW, decision.rule_id, decision.reason)
            return PreToolResult(
                PreToolVerdict.HOLD if decision.requires_human_approval else PreToolVerdict.BLOCK,
                decision.rule_id,
                decision.reason,
                decision.requires_human_approval,
            )
        return None

    def _audit(self, request: PreToolRequest, result: PreToolResult, layer: str, failed_checks: tuple[str, ...]) -> None:
        self._audit_sink.append(
            ToolInvocationAuditEvent(
                run_id=request.run_id,
                session_id=request.session_id,
                tool_surface=request.tool_surface.value,
                verdict=result.verdict.value,
                layer=layer,
                rule_id=result.rule_id,
                reason=result.reason,
                failed_checks=failed_checks,
                sanitized_subject=_sanitize_subject(request, workspace_root=self._workspace_root),
                requires_human_approval=result.requires_human_approval,
                approver=request.approver,
            )
        )


def _public_metadata_validation(request: PreToolRequest) -> PreToolResult | None:
    """Plan 12.17, independent of the permission policy: a closed (route, operation) pair and no caller-chosen destination."""
    if not is_closed_route(request.public_metadata_route):
        return PreToolResult(PreToolVerdict.BLOCK, "pre_tool.public_metadata.route", "not a fixed dependency metadata route")
    caller_destination = (
        request.target_path is not None
        or request.requested_relative_path is not None
        or bool(request.command)
        or request.mcp_server_id is not None
        or request.mcp_manifest is not None
        or request.mcp_arguments is not None
    )
    if caller_destination:
        return PreToolResult(PreToolVerdict.BLOCK, "pre_tool.public_metadata.caller_destination", "the caller cannot choose a destination")
    return None


def _pre_tool_result(verdict: ValidationVerdict, rule_id: str, reason: str) -> PreToolResult | None:
    if verdict is ValidationVerdict.ALLOW:
        return None
    if verdict is ValidationVerdict.BLOCK:
        return PreToolResult(PreToolVerdict.BLOCK, rule_id, reason)
    return PreToolResult(PreToolVerdict.HOLD, rule_id, reason, True)


def _sanitize_subject(request: PreToolRequest, *, workspace_root: Path | None) -> str:
    # mcp_arguments must never appear in sanitized audit subjects.
    if request.recipe is not None:
        subject: str | None = " ".join(request.recipe.recipe.command)  # its arguments hold this machine's own paths
    else:
        subject = " ".join(request.command) if request.command else request.target_path or request.action
    if subject is None:
        return ""
    return sanitize_workspace_text(subject, workspace_root=workspace_root)
