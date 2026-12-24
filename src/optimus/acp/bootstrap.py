from __future__ import annotations

import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

from optimus.acp.auto_composition import auto_router
from optimus.acp.context_attachment import ordinary_attachment, ordinary_route_policy
from optimus.acp.debug_trace import log_planning_replan_event, log_provider_attempts, log_workspace_context_result
from optimus.acp.dispatcher import JsonRpcDispatcher
from optimus.acp.failure_notes import attach_failure_note
from optimus.acp.harness_runtime import AgentHarnessRuntime
from optimus.acp.launch_policy import resolve_acp_mcp_idle_seconds
from optimus.acp.server import AcpStreamServer
from optimus.acp.spec import resolve_interactive_recovery, resolve_max_planning_turns
from optimus.acp.subprocess_env import system_environ_view
from optimus.agent.defaults import resolve_agent_model
from optimus.agent.runner import AgentRunner
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.dependency_client import DependencyClient
from optimus.context.dependency_native import NativeChecks
from optimus.context.dependency_service import DependencyService, packaged_support
from optimus.gateway.client import GatewayClient
from optimus.guardrails.file_policy import FilePolicy
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.redis.runtime import RedisRuntime
from optimus.runtime.frozen_exception import frozen_exception
from optimus.telemetry.fanout import TelemetryFanout
from optimus.telemetry.jsonl import JsonlTelemetryWriter
from optimus.telemetry.observability import GatewayObservabilityExporter
from optimus.telemetry.redis_sink import RedisTelemetryEventSink
from optimus_model_policy.binding import trusted_snapshot
from optimus_security.dependency_attestation import LaunchBinding

if TYPE_CHECKING:
    from optimus.acp.auto_composition import AutoComposition
    from optimus.acp.stage_c import StageCLaunch
    from optimus.acp.test_composition import TestComposition
    from optimus.usage.durable_capture import DurableCapture
    from optimus_security.memory_index_config import MemoryIndexConfig
    from optimus_security.memory_store_config import MemoryStoreConfig


@frozen_exception
@dataclass(frozen=True)
class StartupConfigurationError(Exception):
    exit_code: int
    user_message: str
    missing_names: tuple[str, ...] = ()


def _missing_env_names(environ: Mapping[str, str], names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(name for name in names if not environ.get(name, "").strip())


_EPHEMERAL_HMAC_FLAG = "OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC"


def resolve_ephemeral_hmac_flag(environ: Mapping[str, str]) -> bool:
    """Interpret the ephemeral-HMAC request from a CAPTURED mapping, never os.environ.

    Seam 3 binds the choice to captured input; the interpretation itself is
    preserved from the former ambient ``os.environ.get(...)`` truthiness: any
    non-empty value (whitespace included) requests an ephemeral key, while unset
    or empty means the keyring-backed approval store. The launch gate rejects
    any inherited value whose stripped form is non-empty
    (``INTERNAL_ONLY_INHERITED``), so through the optimus-agent entry point only
    unset, empty or whitespace values can reach this helper.
    """
    return bool(environ.get(_EPHEMERAL_HMAC_FLAG, ""))


def _usage_reports(settings: OptimusGatewaySettings, durable_capture: DurableCapture | None) -> Any:
    """Plan 12.9 (ADR-034, D1): `/savings`, offered only with durable capture, whose scope makes a report complete."""
    if durable_capture is None:
        return None
    from optimus.usage.savings_report import SavingsReports, gateway_post

    return SavingsReports(gateway_post(settings), durable_capture.report_scope)


def _build_gateway_client(*, settings, timeout_seconds, durable_capture=None):
    kwargs = {} if durable_capture is None else {"capture": durable_capture.hook}  # Plan 12.8: pre-dispatch intents
    if timeout_seconds is None:
        return GatewayClient(settings=settings, **kwargs)
    return GatewayClient(settings=settings, timeout_seconds=timeout_seconds, **kwargs)


def _rollback_redis_runtime(redis_runtime: RedisRuntime, failure: BaseException) -> None:
    """Close a runtime whose composition failed after it was built; never mask the failure.

    Round 2, R4: the note is attached through the frozen-safe helper. ``add_note`` on a
    frozen-dataclass failure (``SubprocessEnvConfigurationError`` arises on this very path)
    raised ``FrozenInstanceError`` and replaced the startup failure with it.
    """
    try:
        redis_runtime.close()
    except Exception as exc:  # noqa: BLE001 - attached to the real failure, never substituted for it
        attach_failure_note(failure, f"redis runtime startup rollback also failed: {exc!r}")


def build_agent_harness_runtime(
    *,
    environ: Mapping[str, str],
    workspace_root: Path,
    model: str | None = None,
    gateway_timeout_seconds: float | None = None,
    test_composition: TestComposition | None = None,
    auto_composition: AutoComposition | None = None,
    durable_capture: DurableCapture | None = None,
    dependency_binding: LaunchBinding | str = "dependency.disabled",
    native_environ: Mapping[str, str] | None = None,
) -> AgentHarnessRuntime:
    """
    Builds an AgentRunner and the Redis runtime it runs on, as ONE owned lifetime.

    This function sets up the necessary runtime environment by performing preflight
    checks, initializing required runtime components such as Redis, and resolving
    the provided workspace settings and model. It ensures that all dependencies
    and configurations are in place before returning the configured harness runtime.

    Seam 2, checkpoint B: the Redis runtime is retained in the returned
    :class:`AgentHarnessRuntime` rather than dropped, its store and sink submit
    through its own owner, and any failure after the runtime exists rolls it back
    through the runtime's single close path while preserving the original error.

    :param environ: A mapping of environment variables as key-value pairs used for
        configuration and runtime behavior.
    :type environ: Mapping[str, str]
    :param workspace_root: The root directory path where the workspace resides. It
        is used for resolving workspace configurations and state.
    :type workspace_root: Path
    :param model: Optional argument to specify the model to be used by the AgentRunner.
        Defaults to None, which means the model will be resolved from the environment.
    :type model: str | None
    :param native_environ: ``native_environ_view`` of the captured launch environment, where Plan 12.18's native checks
        look for the installed build tools; ``None`` means the session offers none.
    :return: The configured runner and the Redis runtime that owns its persistence.
    :rtype: AgentHarnessRuntime
    :raises StartupConfigurationError: Raised when a preflight failure occurs, such
        as missing or misconfigured runtime dependencies.
    """
    from optimus.acp.preflight import PreflightFailure, run_preflight

    try:
        redis_url = run_preflight(environ, workspace_root=workspace_root, require_timeseries=True)
    except PreflightFailure as exc:
        raise StartupConfigurationError(exit_code=exc.exit_code, user_message=exc.user_message) from exc
    redis_runtime = RedisRuntime.from_url(redis_url)
    try:
        settings = OptimusGatewaySettings.from_env(environ)
        resolved_workspace = workspace_root.resolve()
        # Plan 12.17 Task 2 (P1): public metadata is enabled only by this launch's own binding, never by a request.
        guard = PreToolGuard.for_workspace(
            workspace_root=resolved_workspace,
            allowed_network_hosts=(),
            public_metadata_enabled=isinstance(dependency_binding, LaunchBinding),
        )
        dependency_client = DependencyClient(binding=dependency_binding, settings=settings, guard=guard)
        native_checks = (
            None
            if native_environ is None
            else NativeChecks(workspace_root=resolved_workspace, environ=native_environ, store=redis_runtime.native_report_store())
        )
        # Plan 12.17 Task 4: one service per launch, beside the authenticated client and this workspace's file policy
        dependency_service = (
            DependencyService(
                client=dependency_client,
                policy=FilePolicy(resolved_workspace),
                support=packaged_support(),
                today=date.today,
                native=native_checks,
            )
            if isinstance(dependency_binding, LaunchBinding)
            else None
        )
        gateway_client = _build_gateway_client(settings=settings, timeout_seconds=gateway_timeout_seconds, durable_capture=durable_capture)
        state_store = redis_runtime.sync_state_store()
        # Plan 11.5, Task 5: one fanout writes every telemetry event to the local
        # append-only JSONL log and the existing Redis sink unconditionally, and
        # batches redacted events to the Gateway trace-ingress exporter. No
        # Phoenix/OTLP endpoint or LangSmith credential is read or forwarded here --
        # `GatewayObservabilityExporter` only ever talks to the one-key Gateway.
        # Plan 11.25 Task 9: the same fanout is the non-debug ACP_TURN_SETTLEMENT sink
        # (threaded via AgentRunner.event_sink → AcpDuplexAdapter.settlement_sink).
        # Seam 2, checkpoint B: the Redis sink submits through THIS runtime's owner.
        telemetry_writer = JsonlTelemetryWriter.for_workspace(resolved_workspace)
        telemetry_sink = TelemetryFanout(
            jsonl_writer=telemetry_writer,
            redis_sink=RedisTelemetryEventSink(redis_runtime.telemetry_adapter(), submit=redis_runtime.run_sync),
            gateway_exporter=GatewayObservabilityExporter(settings=settings),
        )
        # Correction plan v4, C4: the attempt observer is bound to THIS harness's workspace writer, never configured
        # globally, so its always-on failure records go to this workspace whatever a later composition does. Only the
        # JSONL writer: the Redis stream and the Gateway export see no new events.
        attempt_observer = functools.partial(log_provider_attempts, telemetry=telemetry_writer)

        # A reviewed test composition (release supplement V2) fixes the exact eligible model; without
        # one, today's resolution against the installed trusted snapshot, or the Auto composition when there is
        # one; an Auto launch's runner holds the default planner for non-Auto paths only, since each Auto turn sends
        # its own selected model (Plan 12.4 Task 4).
        if test_composition is not None:
            agent_model = test_composition.agent_model(environ, cli_model=model)
        elif auto_composition is not None:
            agent_model = auto_composition.default_model()
        else:
            agent_model = resolve_agent_model(environ, cli_model=model)
        agent_runner = AgentRunner(
            gateway_client=gateway_client,
            model=agent_model,
            guard=guard,
            state_store=state_store,
            event_sink=telemetry_sink,
            workspace_context_observer=log_workspace_context_result,
            planning_progress_observer=log_planning_replan_event,
            provider_attempt_observer=attempt_observer,
            dependency_verifier=None if dependency_service is None else dependency_service.verify,
            native_checks=native_checks,
        )
    except BaseException as exc:
        _rollback_redis_runtime(redis_runtime, exc)
        raise
    return AgentHarnessRuntime(
        agent_runner=agent_runner,
        redis_runtime=redis_runtime,
        telemetry_writer=telemetry_writer,
        attempt_observer=attempt_observer,
        dependency_client=dependency_client,
        dependency_service=dependency_service,
    )


def build_configured_server(
    *,
    environ: Mapping[str, str],
    system_environ: Mapping[str, str] | None = None,
    ephemeral_hmac: bool = False,
    workspace_root: Path | None = None,
    model: str | None = None,
    gateway_timeout_seconds: float | None = None,
    test_composition: TestComposition | None = None,
    stage_c: StageCLaunch | None = None,
    auto_composition: AutoComposition | None = None,
    durable_capture: DurableCapture | None = None,
    memory_index: tuple[Path, Path, MemoryIndexConfig] | None = None,
    memory_store: tuple[Path, MemoryStoreConfig] | None = None,
    memory_notice: str | None = None,
    memory_store_notice: str | None = None,
    borrowed_gateway_check: Callable[[], bool] | None = None,
    dependency_binding: LaunchBinding | str = "dependency.disabled",
    native_environ: Mapping[str, str] | None = None,
) -> AcpStreamServer:
    """
    Builds and configures an `AcpStreamServer` instance with the specified environment
    settings, workspace, and model. This function sets up the necessary components such as
    the agent runner, gateway client, and dispatcher required for the server.

    :param environ: A mapping of environment variables to be used for configuration.
        This is the agent child's authorized projection; it legitimately carries the
        Gateway credential and is never handed to MCP construction.
    :type environ: Mapping[str, str]

    :param system_environ: The captured launch environment (or its system-only
        view) from which the MCP subprocess boundary reads PATH, PATHEXT and
        SystemRoot. It is reduced to the allowlisted system names here; ``None``
        or an empty mapping means an empty view -- never a fallback to
        ``os.environ``.
    :type system_environ: Mapping[str, str] | None

    :param ephemeral_hmac: Explicit request for a process-lifetime approval-store
        HMAC key, bound by the caller to captured input (see
        ``resolve_ephemeral_hmac_flag``). Defaults to the keyring-backed store.
    :type ephemeral_hmac: bool

    :param workspace_root: The root path of the workspace. If not provided, defaults
        to the current directory.
    :type workspace_root: Path | None

    :param model: The name of the model to be used in the configuration. If not
        specified, defaults to None.
    :type model: str | None

    :return: A fully configured instance of `AcpStreamServer`.
    :rtype: AcpStreamServer
    """
    mcp_idle_seconds = resolve_acp_mcp_idle_seconds(environ)
    harness = build_agent_harness_runtime(
        environ=environ,
        workspace_root=Path(workspace_root or "."),
        model=model,
        gateway_timeout_seconds=gateway_timeout_seconds,
        test_composition=test_composition,
        auto_composition=auto_composition,
        durable_capture=durable_capture,
        dependency_binding=dependency_binding,
        native_environ=native_environ,
    )
    client_mcp_runtime = None
    try:
        resolved_workspace = Path(workspace_root or ".").resolve()
        settings = OptimusGatewaySettings.from_env(environ)
        gateway_client = _build_gateway_client(settings=settings, timeout_seconds=gateway_timeout_seconds, durable_capture=durable_capture)
        guard = PreToolGuard.for_workspace(workspace_root=resolved_workspace, allowed_network_hosts=())
        dispatcher = JsonRpcDispatcher(
            gateway_client=gateway_client,
            agent_runner=harness.agent_runner,
            pre_tool_guard=guard,
            workspace_root=resolved_workspace,
            durable_capture=durable_capture,
        )
        # Plan 9.96, Task 5 Step 2: resolved once here from the (already
        # authorized/sanitized) agent environ passed into this function, rather
        # than read from os.environ per-request deep inside AcpDuplexAdapter.
        max_planning_turns = resolve_max_planning_turns(environ)
        # Plan 12.3, Design 6: an ordinary launch's prompts default to interactive loop recovery; a reviewed
        # test composition (Stage C, qualification) has no one to ask and defaults to headless.
        interactive_recovery = resolve_interactive_recovery(environ, caller_default=test_composition is None)
        # Seam 3: the same rule as resolve_max_planning_turns above, and the invariant
        # __main__ documents -- every downstream helper reads captured input, never
        # os.environ. The MCP path was the one that still escaped it. The system view
        # is re-derived here so that only allowlisted system names can reach MCP
        # construction even if a caller misroutes a wider mapping.
        client_mcp_runtime = build_client_mcp_runtime(
            workspace_root=resolved_workspace,
            system_environ=system_environ_view({} if system_environ is None else system_environ),
            ephemeral_hmac=ephemeral_hmac,
        )
        from optimus.acp.conversation import build_conversation_sanitizer_inputs

        conversation_sanitizer_inputs = build_conversation_sanitizer_inputs(
            environ,
            workspace_root=resolved_workspace,
        )
        # Release supplement V2: a reviewed test composition supplies the trusted route policy every
        # session binds its requests with, for the same exact model the runner uses. Closure plan v3: an
        # ordinary launch binds through the enforced shipped registry the same way, for the resolved model.
        route_policy = None
        ordinary_snapshot = None
        auto = None
        if test_composition is not None:
            route_policy = test_composition.route_policy(
                model_id=test_composition.agent_model(environ, cli_model=model),
                shared_secret=settings.optimus_api_key.get_secret_value(),
            )
        elif auto_composition is not None:
            # Plan 12.4 Task 4: the approved Auto composition binds each turn's route and attachment itself.
            auto = auto_router(
                auto_composition,
                gateway_client=gateway_client,
                shared_secret=settings.optimus_api_key.get_secret_value(),
                attempt_observer=harness.attempt_observer,
            )
        else:
            ordinary_snapshot = trusted_snapshot()
            if ordinary_snapshot is not None:
                route_policy = ordinary_route_policy(
                    snapshot=ordinary_snapshot,
                    model_id=resolve_agent_model(environ, cli_model=model),
                    shared_secret=settings.optimus_api_key.get_secret_value(),
                )
        # Plan 12.2 Task 13 (Stage C): of the test compositions, only the approved attached one attaches the
        # engine, on the Stage C path; the qualification composition and a profile without Stage C stay
        # absent-engine. An ordinary launch attaches the shipped one below (closure plan v3). A launch without
        # Stage C never builds or consults the Stage C attachment (the Plan 11.26 S1 executed-closure audit
        # binds what the serving composition executes). The entrypoint and the launch gate still import the
        # Stage C modules for their flags; this is not a claim about the whole process's imports.
        context_attachment = session_seeder = None
        if stage_c is not None:
            from optimus.acp.stage_c import stage_c_attachment

            context_attachment, session_seeder = stage_c_attachment(
                composition=test_composition,
                launch=stage_c,
                gateway_client=gateway_client,
                shared_secret=settings.optimus_api_key.get_secret_value(),
                attempt_observer=harness.attempt_observer,
            )
        elif ordinary_snapshot is not None:
            # Closure plan v3: the ordinary launch attaches the plain engine (no Stage C control) on the shipped
            # registry; without an eligible summarizer it stays absent-engine.
            context_attachment = ordinary_attachment(
                snapshot=ordinary_snapshot,
                model_id=resolve_agent_model(environ, cli_model=model),
                gateway_client=gateway_client,
                shared_secret=settings.optimus_api_key.get_secret_value(),
                attempt_observer=harness.attempt_observer,
            )
        # Plan 12.11: the config root of a launch whose approved memory store is ready; automatic extraction per session.
        memory_extractor_factory = None
        if memory_store is not None and stage_c is None:
            from optimus.context.memory_extraction import extractor_factory

            config_root, store_config = memory_store
            memory_extractor_factory = extractor_factory(
                config_root=config_root, settings=settings, strength_ranking=store_config.strength_ranking_enabled
            )
        # Plan 12.10: (index root, config root) when this launch's approved index and its Redis are ready; otherwise today's context.
        memory_factory = None
        if memory_index is not None and stage_c is None:
            from optimus.acp.memory_setup import shipped_defaults
            from optimus.context.memory_session import session_factory

            index_root, config_root, memory_config = memory_index
            memory_factory = session_factory(
                memory_root=index_root,
                config_root=config_root,
                settings=settings,
                config=memory_config,
                artifact_directory=shipped_defaults()["embedding"]["artifact_directory"],
            )
        # Seam 2, checkpoint B: the server takes custody of the Redis runtime and closes
        # it as the last stage of its own teardown.
        return AcpStreamServer(
            dispatcher=dispatcher,
            max_planning_turns=max_planning_turns,
            interactive_recovery=interactive_recovery,
            client_mcp_runtime=client_mcp_runtime,
            mcp_idle_seconds=mcp_idle_seconds,
            conversation_sanitizer_inputs=conversation_sanitizer_inputs,
            redis_runtime=harness.redis_runtime,
            route_policy=route_policy,
            context_attachment=context_attachment,
            session_seeder=session_seeder,
            memory_factory=None if stage_c is not None else memory_factory,
            memory_extractor_factory=memory_extractor_factory,
            memory_notice=None if stage_c is not None else memory_notice,
            memory_store_notice=None if stage_c is not None else memory_store_notice,
            failure_telemetry=harness.telemetry_writer,
            auto_router=auto,
            durable_capture=durable_capture,
            usage_reports=_usage_reports(settings, durable_capture),
            borrowed_gateway_check=borrowed_gateway_check,
            dependency_service=harness.dependency_service,
            dependency_off_reason=getattr(getattr(harness, "dependency_client", None), "off_reason", None),
        )
    except BaseException as exc:
        # Composition failed after the harness (and possibly the client-MCP runtime)
        # existed: roll both back through their own close paths, keep the original error.
        if client_mcp_runtime is not None:
            try:
                client_mcp_runtime.close()
            except Exception as mcp_exc:  # noqa: BLE001 - attached, never substituted
                attach_failure_note(exc, f"client MCP runtime startup rollback also failed: {mcp_exc!r}")
        _rollback_redis_runtime(harness.redis_runtime, exc)
        raise


def build_client_mcp_runtime(
    *,
    workspace_root: Path,
    system_environ: Mapping[str, str],
    ephemeral_hmac: bool = False,
) -> Any:
    """Build one process-lifetime client-MCP runtime (supervisor + disposition seam).

    HTTP/SSE capability flags stay false until adapters and verification exist.
    Runtime capabilities are never inserted into Pydantic dumps or dispatcher payloads.

    ``system_environ`` is the captured system-only view (PATH, PATHEXT,
    SystemRoot, ...); it is copied once here and never reread from ``os.environ``.
    ``ephemeral_hmac`` is the explicit, already-interpreted request for a
    process-lifetime approval-store key.
    """
    import secrets
    import sys

    import httpx2
    import keyring

    from optimus.acp.launch_approvals import KeyringApprovalStore
    from optimus.acp.trusted_paths import resolve_trusted_operator_roots, resolve_workspace_identity
    from optimus.mcp.client_config import ClientMcpConfigNormalizer
    from optimus.mcp.client_disposition import ClientMcpDisposition, ClientMcpRuntime
    from optimus.mcp.client_sdk import (
        ClientMcpSdkAdapter,
        build_sdk_session_context_factory,
        build_sdk_transport_context_factory,
    )
    from optimus.mcp.client_supervisor import MCPAsyncSupervisor
    from optimus.mcp.client_trust import ClientMcpDurableStore, ClientMcpLeaseAuthority, derive_ipc_auth_key
    from optimus.mcp.local_ipc import PendingClientMcpCandidateEndpoint

    class _ProcessControl:
        def terminate_tree(self, *, seam: str) -> None:
            del seam

    def _hardened_http_client() -> Any:
        return httpx2.AsyncClient(
            follow_redirects=False,
            trust_env=False,
            timeout=httpx2.Timeout(30.0, read=60.0),
        )

    captured_system = dict(system_environ)
    roots = resolve_trusted_operator_roots(platform_name=sys.platform)
    approval_store = KeyringApprovalStore(
        keyring_backend=keyring,
        runtime_root=roots.approval_runtime_root,
        hmac_key=secrets.token_bytes(32) if ephemeral_hmac else None,
    )
    hmac_key = approval_store.hmac_key
    workspace_identity = resolve_workspace_identity(workspace_root)
    durable = ClientMcpDurableStore(
        keyring_backend=approval_store._keyring,
        hmac_key=hmac_key,
        locked_key=None if ephemeral_hmac else approval_store.locked_key,  # the ephemeral key has nothing to reread
    )
    supervisor = MCPAsyncSupervisor()
    supervisor.start()
    sdk_adapter = ClientMcpSdkAdapter(
        supervisor=supervisor,
        session_factory=lambda _capability: None,
        http_client_factory=_hardened_http_client,
        stdio_transport_factory=lambda _capability: None,
        process_control=_ProcessControl(),
        transport_context_factory=build_sdk_transport_context_factory(
            http_client_factory=_hardened_http_client,
        ),
        session_context_factory=build_sdk_session_context_factory(),
    )
    candidate_endpoint = PendingClientMcpCandidateEndpoint(authkey=derive_ipc_auth_key(hmac_key))
    disposition = ClientMcpDisposition(
        normalizer=ClientMcpConfigNormalizer(system_environ=captured_system),
        lease_authority=ClientMcpLeaseAuthority(store=durable),
        hmac_key=hmac_key,
        controlled_path=captured_system.get("PATH", ""),
        workspace_digest=workspace_identity.digest,
        candidate_endpoint=candidate_endpoint,
    )
    return ClientMcpRuntime(
        disposition=disposition,
        supervisor=supervisor,
        sdk_adapter=sdk_adapter,
        mcp_http_enabled=False,
        mcp_sse_enabled=False,
        candidate_endpoint=candidate_endpoint,
    )
