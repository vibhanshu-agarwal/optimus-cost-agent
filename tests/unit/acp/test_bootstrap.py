import inspect

import pytest

pytestmark = pytest.mark.usefixtures("isolated_windows_known_folders")

from context_engine.engine import ContextEngine
from optimus.acp import bootstrap as bootstrap_module
from optimus.acp.bootstrap import (
    StartupConfigurationError,
    build_agent_harness_runtime,
    build_client_mcp_runtime,
    build_configured_server,
)
from optimus.acp.preflight import PreflightFailure
from optimus.agent.runner import AgentRunner
from optimus.mcp.client_disposition import ClientMcpRuntime
from optimus.mcp.client_sdk import ClientMcpSdkAdapter
from optimus_model_policy.binding import HOST_GATEWAY_TIMEOUT_SECONDS
from optimus_model_policy.experimental import SHIPPED_DEFAULTS_HASH

HAIKU = "anthropic/claude-haiku-5.5"  # the shipped default agent model (closure plan v3)


def test_invalid_idle_setting_is_rejected_before_harness_or_redis(monkeypatch, tmp_path):
    def forbidden(**_kwargs):
        raise AssertionError("harness must not be constructed")

    monkeypatch.setattr(bootstrap_module, "build_agent_harness_runtime", forbidden)
    with pytest.raises(ValueError, match="OPTIMUS_ACP_MCP_IDLE_SECONDS"):
        build_configured_server(environ={"OPTIMUS_ACP_MCP_IDLE_SECONDS": "off"}, workspace_root=tmp_path)


def _test_sdk_adapter(supervisor) -> ClientMcpSdkAdapter:
    class _NoopProcessControl:
        def terminate_tree(self, *, seam: str) -> None:
            del seam

    return ClientMcpSdkAdapter(
        supervisor=supervisor,
        session_factory=lambda _capability: None,
        http_client_factory=object,
        stdio_transport_factory=lambda _capability: None,
        process_control=_NoopProcessControl(),
    )


def test_bootstrap_has_no_divergent_dead_redis_default_constant():
    """Plan 11.6 Task 1 fold-in: remove the unused localhost Redis hint that disagreed
    with local_infra's live 127.0.0.1 default.
    """
    assert not hasattr(bootstrap_module, "_DEFAULT_REDIS_URL_HINT")
    source = inspect.getsource(bootstrap_module)
    assert "_DEFAULT_REDIS_URL_HINT" not in source
    assert "redis://localhost:6379/0" not in source


def test_client_mcp_runtime_requires_an_sdk_adapter() -> None:
    """A runtime without an owned adapter would silently skip connection teardown."""
    with pytest.raises(TypeError, match="sdk_adapter"):
        ClientMcpRuntime(disposition=object(), supervisor=object())  # type: ignore[arg-type]


def test_client_mcp_runtime_rejects_an_explicitly_missing_sdk_adapter() -> None:
    """An explicit None must fail at construction, before the later close path."""
    with pytest.raises(ValueError, match="sdk_adapter"):
        ClientMcpRuntime(  # type: ignore[arg-type]
            disposition=object(),
            supervisor=object(),
            sdk_adapter=None,
        )


def test_bootstrap_reports_missing_optimus_credentials(tmp_path):
    with pytest.raises(StartupConfigurationError) as exc_info:
        build_configured_server(environ={"OPTIMUS_REDIS_URL": "redis://localhost:6379/0"}, workspace_root=tmp_path)

    assert exc_info.value.exit_code == 2
    assert "Set OPTIMUS_GATEWAY_URL and OPTIMUS_API_KEY" in exc_info.value.user_message


def test_bootstrap_reports_missing_redis_url(tmp_path):
    env = {"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765", "OPTIMUS_API_KEY": "opt-test"}  # pragma: allowlist secret

    with pytest.raises(StartupConfigurationError) as exc_info:
        build_configured_server(environ=env, workspace_root=tmp_path)

    assert exc_info.value.exit_code == 2
    assert "Set OPTIMUS_REDIS_URL" in exc_info.value.user_message


def test_bootstrap_builds_agent_configured_server(tmp_path, monkeypatch):
    class FakeStore:
        def ping(self):
            return None

    class FakeRuntime:
        def ping(self):
            return None

        def sync_state_store(self):
            return FakeStore()

        def telemetry_adapter(self):
            return object()

        def run_sync(self, operation, *, timeout=None):
            import asyncio

            return asyncio.run(operation())

        def close(self, *, timeout=None):
            return None

    class FakeClientRuntime:
        disposition = object()
        supervisor = object()
        mcp_http_enabled = False
        mcp_sse_enabled = False

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: FakeRuntime())
    monkeypatch.setattr(
        "optimus.acp.bootstrap.build_client_mcp_runtime",
        lambda **kwargs: FakeClientRuntime(),
    )
    server = build_configured_server(
        environ={
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret
            "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
        },
        workspace_root=tmp_path,
        model=HAIKU,
        gateway_timeout_seconds=90.0,
    )

    assert server is not None
    assert server._dispatcher._gateway_client._timeout_seconds == 90.0
    assert server._dispatcher._agent_runner._gateway_client._timeout_seconds == 90.0
    assert server.conversation_sanitizer_inputs is not None
    assert "opt-test" in server.conversation_sanitizer_inputs.known_secrets
    assert server.conversation_sanitizer_inputs.known_pii == ()


def test_bootstrap_gateway_timeout_defaults_to_the_shared_host_wait(tmp_path, monkeypatch):
    class FakeStore:
        def ping(self):
            return None

    class FakeRuntime:
        def ping(self):
            return None

        def sync_state_store(self):
            return FakeStore()

        def telemetry_adapter(self):
            return object()

        def run_sync(self, operation, *, timeout=None):
            import asyncio

            return asyncio.run(operation())

        def close(self, *, timeout=None):
            return None

    class FakeClientRuntime:
        disposition = object()
        supervisor = object()
        mcp_http_enabled = False
        mcp_sse_enabled = False

        def close(self) -> None:
            return None

    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: FakeRuntime())
    monkeypatch.setattr(
        "optimus.acp.bootstrap.build_client_mcp_runtime",
        lambda **kwargs: FakeClientRuntime(),
    )
    server = build_configured_server(
        environ={
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret
            "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
        },
        workspace_root=tmp_path,
        model=HAIKU,
    )

    # The shared contract's host wait, longer than any work the Gateway does for one request (#397 live Z2).
    assert server._dispatcher._gateway_client._timeout_seconds == HOST_GATEWAY_TIMEOUT_SECONDS
    assert server._dispatcher._agent_runner._gateway_client._timeout_seconds == HOST_GATEWAY_TIMEOUT_SECONDS


def test_bootstrap_reports_unreachable_redis(tmp_path, monkeypatch):
    def _raise_unreachable(*args, **kwargs):
        raise PreflightFailure(exit_code=2, user_message="Redis is not reachable.")

    monkeypatch.setattr("optimus.acp.preflight.run_preflight", _raise_unreachable)

    with pytest.raises(StartupConfigurationError) as exc_info:
        build_configured_server(
            environ={
                "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
                "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret
                "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
            },
            workspace_root=tmp_path,
        )

    assert exc_info.value.exit_code == 2
    assert "Redis is not reachable" in exc_info.value.user_message


def test_bootstrap_wires_workspace_context_observer(monkeypatch, tmp_path):
    from optimus.acp.debug_trace import log_planning_replan_event, log_provider_attempts, log_workspace_context_result

    captured_kwargs: dict = {}
    kept_reports = object()

    class CapturingAgentRunner(AgentRunner):
        def __init__(self, **kwargs) -> None:
            captured_kwargs.update(kwargs)
            super().__init__(**kwargs)

    class FakeStore:
        def ping(self):
            return None

    class FakeRuntime:
        def ping(self):
            return None

        def sync_state_store(self):
            return FakeStore()

        def telemetry_adapter(self):
            return object()

        def native_report_store(self):
            return kept_reports

        def run_sync(self, operation, *, timeout=None):
            import asyncio

            return asyncio.run(operation())

        def close(self, *, timeout=None):
            return None

    monkeypatch.setattr("optimus.acp.bootstrap.AgentRunner", CapturingAgentRunner)
    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: FakeRuntime())

    build_agent_harness_runtime(
        environ={
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret
            "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
        },
        workspace_root=tmp_path,
        model=HAIKU,
        native_environ={},
    )

    assert captured_kwargs["native_checks"]._store is kept_reports  # Plan 12.18: the reports live on this launch's own Redis
    assert captured_kwargs["workspace_context_observer"] is log_workspace_context_result
    assert captured_kwargs["planning_progress_observer"] is log_planning_replan_event
    # Plan 12.2 r4 stop diagnosis; correction plan v4 C4: bound to this harness's workspace telemetry writer.
    observer = captured_kwargs["provider_attempt_observer"]
    assert observer.func is log_provider_attempts
    assert observer.keywords["telemetry"] is captured_kwargs["event_sink"].jsonl_writer


def test_bootstrap_wires_one_telemetry_fanout_with_jsonl_redis_and_gateway_exporter(monkeypatch, tmp_path):
    from optimus.telemetry.fanout import TelemetryFanout
    from optimus.telemetry.jsonl import JsonlTelemetryWriter
    from optimus.telemetry.observability import GatewayObservabilityExporter
    from optimus.telemetry.redis_sink import RedisTelemetryEventSink

    captured_kwargs: dict = {}

    class CapturingAgentRunner(AgentRunner):
        def __init__(self, **kwargs) -> None:
            captured_kwargs.update(kwargs)
            super().__init__(**kwargs)

    class FakeStore:
        def ping(self):
            return None

    class FakeRuntime:
        def ping(self):
            return None

        def sync_state_store(self):
            return FakeStore()

        def telemetry_adapter(self):
            return object()

        def run_sync(self, operation, *, timeout=None):
            import asyncio

            return asyncio.run(operation())

        def close(self, *, timeout=None):
            return None

    monkeypatch.setattr("optimus.acp.bootstrap.AgentRunner", CapturingAgentRunner)
    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: FakeRuntime())

    build_agent_harness_runtime(
        environ={
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret
            "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
        },
        workspace_root=tmp_path,
        model=HAIKU,
    )

    fanout = captured_kwargs["event_sink"]
    assert isinstance(fanout, TelemetryFanout)
    assert isinstance(fanout.jsonl_writer, JsonlTelemetryWriter)
    assert fanout.jsonl_writer.path == tmp_path.resolve() / ".optimus" / "telemetry.jsonl"
    assert isinstance(fanout.redis_sink, RedisTelemetryEventSink)
    assert isinstance(fanout.gateway_exporter, GatewayObservabilityExporter)


def test_bootstrap_builds_process_lifetime_client_mcp_runtime(tmp_path, monkeypatch):
    class FakeStore:
        def ping(self):
            return None

    class FakeRuntime:
        def ping(self):
            return None

        def sync_state_store(self):
            return FakeStore()

        def telemetry_adapter(self):
            return object()

        def run_sync(self, operation, *, timeout=None):
            import asyncio

            return asyncio.run(operation())

        def close(self, *, timeout=None):
            return None

    from optimus.mcp.client_config import ClientMcpConfigNormalizer
    from optimus.mcp.client_disposition import ClientMcpDisposition, ClientMcpRuntime
    from optimus.mcp.client_supervisor import MCPAsyncSupervisor
    from optimus.mcp.client_trust import ClientMcpDurableStore, ClientMcpLeaseAuthority

    class _MemKeyring:
        def __init__(self) -> None:
            self._store = {}

        def get_password(self, service, key):
            return self._store.get((service, key))

        def set_password(self, service, key, value):
            self._store[(service, key)] = value

        def delete_password(self, service, key):
            self._store.pop((service, key), None)

    mem = _MemKeyring()
    hmac_key = b"0" * 32
    durable = ClientMcpDurableStore(keyring_backend=mem, hmac_key=hmac_key)
    supervisor = MCPAsyncSupervisor()
    supervisor.start()
    runtime = ClientMcpRuntime(
        disposition=ClientMcpDisposition(
            normalizer=ClientMcpConfigNormalizer(),
            lease_authority=ClientMcpLeaseAuthority(store=durable),
            hmac_key=hmac_key,
            controlled_path="",
            workspace_digest="c" * 64,
        ),
        supervisor=supervisor,
        sdk_adapter=_test_sdk_adapter(supervisor),
        mcp_http_enabled=False,
        mcp_sse_enabled=False,
    )

    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: FakeRuntime())
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", lambda **kwargs: runtime)

    server = build_configured_server(
        environ={
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret
            "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
        },
        workspace_root=tmp_path,
        model=HAIKU,
    )
    assert server.client_mcp_runtime is runtime
    assert runtime.disposition is not None
    assert runtime.supervisor is not None
    assert runtime.mcp_http_enabled is False
    assert runtime.mcp_sse_enabled is False
    assert not hasattr(server._dispatcher, "client_mcp_capability")
    runtime.close()


def test_bootstrap_retains_one_real_sdk_adapter_without_opening_a_capability(tmp_path, monkeypatch):
    """Bootstrap must construct capability wiring without manufacturing a session/new connection."""
    import keyring as keyring_module

    def _no_backend(*_a, **_k):
        raise AssertionError("this test must never reach the real keyring backend")

    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring_module, name, _no_backend)

    # Seam 3: the ephemeral flag crosses as an explicit boolean bound to captured
    # input; it is no longer read from the ambient environment. Setting the env
    # var here would silently select a real keyring-backed key, which the guard
    # above now makes impossible to miss.
    runtime = build_client_mcp_runtime(
        workspace_root=tmp_path,
        system_environ={"PATH": "/probe/bin"},
        ephemeral_hmac=True,
    )
    try:
        assert isinstance(runtime.sdk_adapter, ClientMcpSdkAdapter)
        assert runtime.sdk_adapter._connections == {}
        assert runtime.supervisor.state.value == "RUNNING"
        assert runtime.disposition._controlled_path == "/probe/bin"
        with pytest.raises(TypeError, match="not serializable"):
            runtime.sdk_adapter.__getstate__()
    finally:
        runtime.close()


# --- seam 3: captured system values reach MCP construction; ambient never does ---


class _RecordingKeyring:
    """In-memory keyring that records every call. Never touches the OS keychain."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, key: str) -> str | None:
        self.calls.append(("get", service, key))
        return self._store.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self.calls.append(("set", service, key))
        self._store[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        self.calls.append(("delete", service, key))
        self._store.pop((service, key), None)


def _install_recording_keyring(monkeypatch) -> _RecordingKeyring:
    """bootstrap passes the `keyring` module itself as the backend, so guard its functions."""
    import keyring as keyring_module

    recorder = _RecordingKeyring()
    for name in ("get_password", "set_password", "delete_password"):
        monkeypatch.setattr(keyring_module, name, getattr(recorder, name))
    return recorder


def _patch_preflighted_runtime(monkeypatch) -> None:
    class FakeStore:
        def ping(self):
            return None

    class FakeRuntime:
        def ping(self):
            return None

        def sync_state_store(self):
            return FakeStore()

        def telemetry_adapter(self):
            return object()

        def run_sync(self, operation, *, timeout=None):
            import asyncio

            return asyncio.run(operation())

        def close(self, *, timeout=None):
            return None

    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: FakeRuntime())


def _fake_client_runtime():
    class FakeClientRuntime:
        disposition = object()
        supervisor = object()
        mcp_http_enabled = False
        mcp_sse_enabled = False

        def close(self) -> None:
            return None

    return FakeClientRuntime()


def _server_environ() -> dict[str, str]:
    return {
        "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
        "OPTIMUS_API_KEY": "opt-test-gateway-credential",  # pragma: allowlist secret
        "OPTIMUS_REDIS_URL": "redis://localhost:6379/0",
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("", False), ("1", True), ("true", True), (" ", True)],
    ids=["unset", "empty", "one", "true", "whitespace-only-preserved-truthiness"],
)
def test_resolve_ephemeral_hmac_flag_preserves_the_pre_seam_3_interpretation(value, expected):
    """Any non-empty value requests an ephemeral key, exactly as the former
    `os.environ.get(...)` truthiness did. Whitespace-only is preserved rather
    than silently re-interpreted (the work record raises it as an open question).
    The launch gate rejects any inherited value whose stripped form is non-empty,
    so through optimus-agent's real entry point only unset, empty or whitespace
    values can reach this helper."""
    environ = {} if value is None else {"OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC": value}

    assert bootstrap_module.resolve_ephemeral_hmac_flag(environ) is expected


def test_resolve_ephemeral_hmac_flag_reads_the_captured_mapping_not_ambient(monkeypatch):
    monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", "1")
    assert bootstrap_module.resolve_ephemeral_hmac_flag({}) is False

    monkeypatch.delenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC")
    assert bootstrap_module.resolve_ephemeral_hmac_flag({"OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC": "1"}) is True


def test_build_client_mcp_runtime_binds_path_and_hmac_choice_to_captured_input_not_ambient(tmp_path, monkeypatch):
    """The two ambient rereads bootstrap used to make: PATH and the ephemeral flag."""
    recorder = _install_recording_keyring(monkeypatch)
    monkeypatch.setenv("PATH", "/ambient/changed/after/capture")
    monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", "1")
    system_view = {"PATH": "/captured/bin", "PATHEXT": ".EXE", "SYSTEMROOT": r"C:\Windows"}

    runtime = build_client_mcp_runtime(workspace_root=tmp_path, system_environ=system_view, ephemeral_hmac=False)
    try:
        system_view["PATH"] = "/mutated/after/construction"
        system_view["PATHEXT"] = ".CMD"
        assert runtime.disposition._controlled_path == "/captured/bin"
        assert runtime.disposition._normalizer._pathext == ".EXE"
        assert runtime.disposition._normalizer._system_root == r"C:\Windows"
        assert recorder.calls, "ephemeral_hmac=False selects the keyring-backed store even when the ambient flag is set"
    finally:
        runtime.close()


def test_build_client_mcp_runtime_explicit_ephemeral_request_never_touches_the_keyring(tmp_path, monkeypatch):
    recorder = _install_recording_keyring(monkeypatch)
    monkeypatch.delenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", raising=False)

    runtime = build_client_mcp_runtime(workspace_root=tmp_path, system_environ={}, ephemeral_hmac=True)
    try:
        assert recorder.calls == []
        assert runtime.disposition._controlled_path == ""
    finally:
        runtime.close()


def test_build_configured_server_defaults_to_an_empty_system_view_never_ambient(tmp_path, monkeypatch):
    """Missing or explicitly empty injected context is empty; it never reopens os.environ."""
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _fake_client_runtime()

    _patch_preflighted_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", _capture)
    monkeypatch.setenv("PATH", "/ambient/bin")
    monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", "1")

    build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    assert set(captured) == {"workspace_root", "system_environ", "ephemeral_hmac"}
    assert captured["system_environ"] == {}
    assert captured["ephemeral_hmac"] is False

    captured.clear()
    build_configured_server(environ=_server_environ(), system_environ={}, workspace_root=tmp_path, model=HAIKU)
    assert captured["system_environ"] == {}
    assert captured["ephemeral_hmac"] is False


def test_bootstrap_never_hands_the_gateway_credential_to_the_mcp_child(tmp_path):
    """Only a bootstrap-side test proves what bootstrap *passes*, so start from a
    real captured snapshot that contains the credential and assert the handoff
    drops it. This pins the exact mistake an earlier design proposal would have
    made: routing MCP through the agent-child projection, which legitimately
    carries OPTIMUS_API_KEY because the agent child needs it. MCP servers are a
    different trust boundary.

    Scope note: this forbids *inherited* propagation. A client that explicitly
    supplies a variable of that name is a separate, still-permitted case; do not
    widen this into a blanket ban without changing that contract deliberately.
    """
    from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
    from optimus.acp.subprocess_env import system_environ_view

    snapshot = LaunchEnvironmentSnapshot.capture(
        {
            "OPTIMUS_API_KEY": "gateway-credential-must-not-cross",  # pragma: allowlist secret
            "PATH": "/captured/bin",
            "SYSTEMROOT": r"C:\Windows",
        }
    )
    handoff = system_environ_view(snapshot.values)

    assert "OPTIMUS_API_KEY" not in handoff
    assert "gateway-credential-must-not-cross" not in repr(handoff)
    assert handoff == {"PATH": "/captured/bin", "SYSTEMROOT": r"C:\Windows"}


def test_real_startup_wiring_hands_captured_system_values_to_mcp(monkeypatch, tmp_path):
    """The decisive seam-3 regression at the bootstrap boundary: it drives the REAL
    build_configured_server → build_client_mcp_runtime call path and asserts the
    actual kwargs. A helper-only projection test cannot prove bootstrap forwards it.

    Requires: captured system values survive a later ambient change and a later
    mutation of the caller's mapping, the inherited Gateway credential does not
    cross, the system view is not the agent environ, and the explicit ephemeral
    request passes through unchanged.
    """
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _fake_client_runtime()

    _patch_preflighted_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", _capture)
    monkeypatch.setenv("PATH", "/ambient/changed/after/capture")
    agent_environ = _server_environ()
    system_view = {"PATH": "/captured/bin", "PATHEXT": ".EXE", "SYSTEMROOT": r"C:\Windows"}

    build_configured_server(
        environ=agent_environ,
        system_environ=system_view,
        ephemeral_hmac=True,
        workspace_root=tmp_path,
        model=HAIKU,
    )
    system_view["PATH"] = "/mutated/after/call"

    assert set(captured) == {"workspace_root", "system_environ", "ephemeral_hmac"}
    view = captured["system_environ"]
    assert view == {"PATH": "/captured/bin", "PATHEXT": ".EXE", "SYSTEMROOT": r"C:\Windows"}
    assert view is not system_view, "bootstrap must hand over a fresh copy, not the caller's mapping"
    assert "OPTIMUS_API_KEY" not in view, "the inherited Gateway credential must not cross to MCP"
    assert "opt-test-gateway-credential" not in repr(view)
    assert view is not agent_environ
    assert captured["ephemeral_hmac"] is True


def test_real_startup_wiring_strips_a_misrouted_agent_environ_down_to_system_names(monkeypatch, tmp_path):
    """Defense in depth at the bootstrap boundary: even if a caller hands the
    credential-bearing agent environ as the system view, only allowlisted system
    names reach MCP construction."""
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _fake_client_runtime()

    _patch_preflighted_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", _capture)
    misrouted = {**_server_environ(), "PATH": "/captured/bin"}

    build_configured_server(environ=_server_environ(), system_environ=misrouted, workspace_root=tmp_path, model=HAIKU)

    assert captured["system_environ"] == {"PATH": "/captured/bin"}


# --- seam 3 R1: an explicitly empty PATHEXT survives the bootstrap boundary ---


def test_build_configured_server_preserves_explicitly_empty_pathext_and_keeps_absent_absent(tmp_path, monkeypatch):
    """Dropping the empty value upstream would silently re-enable the default
    executable extensions that the caller explicitly switched off."""
    captured: dict[str, object] = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _fake_client_runtime()

    _patch_preflighted_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", _capture)
    monkeypatch.setenv("PATHEXT", ".CMD")  # ambient must not fill the gap either way

    build_configured_server(
        environ=_server_environ(),
        system_environ={"PATH": "/captured/bin", "PATHEXT": ""},
        workspace_root=tmp_path,
        model=HAIKU,
    )
    assert captured["system_environ"] == {"PATH": "/captured/bin", "PATHEXT": ""}

    captured.clear()
    build_configured_server(
        environ=_server_environ(),
        system_environ={"PATH": "/captured/bin"},
        workspace_root=tmp_path,
        model=HAIKU,
    )
    assert captured["system_environ"] == {"PATH": "/captured/bin"}


def test_build_client_mcp_runtime_binds_explicit_empty_versus_missing_pathext(tmp_path, monkeypatch):
    recorder = _install_recording_keyring(monkeypatch)
    monkeypatch.setenv("PATHEXT", ".CMD")

    empty = build_client_mcp_runtime(workspace_root=tmp_path, system_environ={"PATHEXT": ""}, ephemeral_hmac=True)
    try:
        assert empty.disposition._normalizer._pathext == ""
    finally:
        empty.close()

    missing = build_client_mcp_runtime(workspace_root=tmp_path, system_environ={}, ephemeral_hmac=True)
    try:
        assert missing.disposition._normalizer._pathext == ".COM;.EXE;.BAT;.CMD"
    finally:
        missing.close()
    assert recorder.calls == []


# --- Seam 2, checkpoint B: the serving lifetime retains and closes the Redis runtime ---


class _LifetimeRuntime:
    """A fake runtime with real lifecycle state, for custody assertions."""

    def __init__(self) -> None:
        self.closed = 0
        self.timeouts: list[object] = []

    def ping(self):
        return None

    def sync_state_store(self):
        class _Store:
            def ping(self):
                return None

        return _Store()

    def telemetry_adapter(self):
        return object()

    def native_report_store(self):
        return object()

    def run_sync(self, operation, *, timeout=None):
        import asyncio

        return asyncio.run(operation())

    def close(self, *, timeout=None):
        self.closed += 1
        self.timeouts.append(timeout)
        return "record"


def _lifetime_runtime(monkeypatch) -> _LifetimeRuntime:
    runtime = _LifetimeRuntime()
    monkeypatch.setattr(
        "optimus.acp.preflight.run_preflight",
        lambda environ, **kwargs: "redis://localhost:6379/0",
    )
    monkeypatch.setattr("optimus.acp.bootstrap.RedisRuntime.from_url", lambda url: runtime)
    return runtime


def test_the_harness_runtime_retains_the_redis_runtime_and_closes_it_once(monkeypatch, tmp_path):
    """MUTATION: the retained close handle is dropped (S1 serving custody)."""
    runtime = _lifetime_runtime(monkeypatch)

    harness = build_agent_harness_runtime(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)

    assert isinstance(harness.agent_runner, AgentRunner)
    assert harness.redis_runtime is runtime
    assert runtime.closed == 0, "construction must not close the runtime it hands over"
    assert harness.close(timeout=1.5) == "record"
    assert runtime.closed == 1 and runtime.timeouts == [1.5]


def test_the_configured_server_holds_the_same_redis_runtime_the_harness_built(monkeypatch, tmp_path):
    runtime = _lifetime_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", lambda **kwargs: _fake_client_runtime())

    server = build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)

    assert server.redis_runtime is runtime
    assert runtime.closed == 0


def test_the_ordinary_launch_binds_and_attaches_on_the_shipped_registry(monkeypatch, tmp_path):
    """Closure plan v3. MUTATION: the ordinary build sends unbound requests (the enforced Gateway refuses them with
    BINDING_REQUIRED) or stays absent-engine on the shipped registry."""
    _lifetime_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", lambda **kwargs: _fake_client_runtime())

    server = build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)

    policy = server._route_policy  # noqa: SLF001
    assert policy is not None and policy.identity.registry_hash == SHIPPED_DEFAULTS_HASH
    assert (policy.identity.model_id, policy.identity.role, policy.output_cap) == (HAIKU, "easy", 32_768)
    attachment = server.context_attachment
    assert attachment is not None and attachment.registry_hash == SHIPPED_DEFAULTS_HASH and attachment.model_id == HAIKU
    assert attachment.summarizer_route is not None and attachment.summarizer_route.model_id == HAIKU


def test_only_a_stage_c_launch_consults_the_stage_c_attachment(monkeypatch, tmp_path):
    """Plan 12.2 Task 13 (Stage C). MUTATION: the Stage C composition is consulted for every launch (the
    ordinary host would load test-only code), or its attachment and seeder never reach the server."""
    _lifetime_runtime(monkeypatch)
    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", lambda **kwargs: _fake_client_runtime())
    calls, attachment, seeder = [], object(), object()

    def stage_c_attachment(**kwargs):
        calls.append(kwargs)
        return attachment, seeder

    monkeypatch.setattr("optimus.acp.stage_c.stage_c_attachment", stage_c_attachment)

    ordinary = build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    # Closure plan v3: the ordinary launch attaches the plain engine on the shipped registry, never Stage C's.
    assert ordinary.context_attachment is not None and type(ordinary.context_attachment.engine) is ContextEngine
    assert ordinary._session_seeder is None and calls == []  # noqa: SLF001

    launch = object()
    staged = build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU, stage_c=launch)
    assert staged.context_attachment is attachment and staged._session_seeder is seeder  # noqa: SLF001
    [call] = calls
    assert call["launch"] is launch and call["composition"] is None


def test_the_telemetry_sink_submits_through_the_retained_runtime(monkeypatch, tmp_path):
    """The sink must be bound to THIS runtime's owner, never to the shared tool loop."""
    from optimus.telemetry.redis_sink import RedisTelemetryEventSink

    runtime = _lifetime_runtime(monkeypatch)
    captured: dict = {}

    class CapturingAgentRunner(AgentRunner):
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr("optimus.acp.bootstrap.AgentRunner", CapturingAgentRunner)
    build_agent_harness_runtime(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    sink = captured["event_sink"].redis_sink
    assert isinstance(sink, RedisTelemetryEventSink)
    assert sink.submit == runtime.run_sync


def test_a_failure_after_the_runtime_exists_rolls_it_back_and_preserves_the_error(monkeypatch, tmp_path):
    """MUTATION: startup rollback leak at the composition layer."""
    runtime = _lifetime_runtime(monkeypatch)

    def _boom(**kwargs):
        raise RuntimeError("guard construction failed")

    monkeypatch.setattr("optimus.acp.bootstrap.PreToolGuard.for_workspace", _boom)

    with pytest.raises(RuntimeError, match="guard construction failed"):
        build_agent_harness_runtime(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    assert runtime.closed == 1


def test_a_rollback_failure_is_attached_to_the_original_error_not_substituted(monkeypatch, tmp_path):
    runtime = _lifetime_runtime(monkeypatch)

    def _close_fails(*, timeout=None):
        runtime.closed += 1
        raise TimeoutError("teardown incomplete")

    runtime.close = _close_fails  # type: ignore[method-assign]
    monkeypatch.setattr(
        "optimus.acp.bootstrap.PreToolGuard.for_workspace",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("guard construction failed")),
    )

    with pytest.raises(RuntimeError, match="guard construction failed") as exc_info:
        build_agent_harness_runtime(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    assert runtime.closed == 1
    assert any("rollback" in note and "teardown incomplete" in note for note in getattr(exc_info.value, "__notes__", []))


def test_a_server_composition_failure_closes_the_harness_and_the_mcp_runtime(monkeypatch, tmp_path):
    runtime = _lifetime_runtime(monkeypatch)
    mcp_closes: list[int] = []

    class _McpRuntime:
        disposition = object()
        supervisor = object()
        mcp_http_enabled = False
        mcp_sse_enabled = False

        def close(self):
            mcp_closes.append(1)
            return None

    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", lambda **kwargs: _McpRuntime())

    def _boom(*args, **kwargs):
        raise RuntimeError("sanitizer inputs failed")

    monkeypatch.setattr("optimus.acp.conversation.build_conversation_sanitizer_inputs", _boom)

    with pytest.raises(RuntimeError, match="sanitizer inputs failed"):
        build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    assert runtime.closed == 1
    assert mcp_closes == [1]


# --- R4: secondary-failure notes are safe for frozen exception types ---------------


def test_a_rollback_failure_behind_a_frozen_startup_error_keeps_that_error(monkeypatch, tmp_path):
    """R4 MUTATION: add_note on a frozen dataclass exception replaced the startup failure."""
    from optimus.acp.subprocess_env import SubprocessEnvConfigurationError

    runtime = _lifetime_runtime(monkeypatch)

    def _close_fails(*, timeout=None):
        runtime.closed += 1
        raise OSError("offline cleanup fault")

    runtime.close = _close_fails  # type: ignore[method-assign]
    original = SubprocessEnvConfigurationError("conflicting Windows PATH spellings")
    monkeypatch.setattr(
        "optimus.acp.bootstrap.PreToolGuard.for_workspace",
        lambda **kwargs: (_ for _ in ()).throw(original),
    )
    with pytest.raises(SubprocessEnvConfigurationError) as exc_info:
        build_agent_harness_runtime(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    assert exc_info.value is original
    assert runtime.closed == 1
    assert any("offline cleanup fault" in note for note in getattr(exc_info.value, "__notes__", []))


def test_a_frozen_composition_error_with_failing_mcp_and_redis_cleanup_keeps_its_identity(monkeypatch, tmp_path):
    from optimus.acp.subprocess_env import SubprocessEnvConfigurationError

    runtime = _lifetime_runtime(monkeypatch)

    def _close_fails(*, timeout=None):
        runtime.closed += 1
        raise OSError("redis cleanup fault")

    runtime.close = _close_fails  # type: ignore[method-assign]
    mcp_closes: list[int] = []

    class _McpRuntime:
        disposition = object()
        supervisor = object()
        mcp_http_enabled = False
        mcp_sse_enabled = False

        def close(self):
            mcp_closes.append(1)
            raise OSError("mcp cleanup fault")

    monkeypatch.setattr("optimus.acp.bootstrap.build_client_mcp_runtime", lambda **kwargs: _McpRuntime())
    original = SubprocessEnvConfigurationError("frozen composition failure")
    monkeypatch.setattr(
        "optimus.acp.conversation.build_conversation_sanitizer_inputs",
        lambda *args, **kwargs: (_ for _ in ()).throw(original),
    )
    with pytest.raises(SubprocessEnvConfigurationError) as exc_info:
        build_configured_server(environ=_server_environ(), workspace_root=tmp_path, model=HAIKU)
    assert exc_info.value is original
    assert mcp_closes == [1] and runtime.closed == 1, "a failing note must not skip the remaining cleanup"
    notes = getattr(exc_info.value, "__notes__", [])
    assert any("mcp cleanup fault" in note for note in notes) and any("redis cleanup fault" in note for note in notes)
