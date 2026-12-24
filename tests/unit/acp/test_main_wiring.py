from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.usefixtures("isolated_windows_known_folders")

from optimus.acp import __main__ as acp_main
from tests.unit.acp.conftest import FakeKeyring, authorize_workspace_for_test


def _owned_serving():
    function = getattr(acp_main, "_run_serving_process", None)
    assert function is not None, "the CLI must keep serving, cleanup and observation on one retained loop"
    return function


@pytest.mark.asyncio
@pytest.mark.parametrize("framed", [False, True])
async def test_owned_cli_clean_eof_joins_real_stdio_owners(tmp_path, framed):
    from optimus.acp.process_lifecycle import ProcessLifecycle
    from optimus.acp.server import StdioByteReader, StdioByteWriter, StdioNdjsonLineReader, StdioNdjsonLineWriter
    from tests.integration.acp.test_server_stream import configured_test_agent_server

    function = _owned_serving()
    configured = configured_test_agent_server(tmp_path, output_text="unused")
    lifecycle = ProcessLifecycle()
    reader = StdioByteReader(io.BytesIO(b"")) if framed else StdioNdjsonLineReader(io.BytesIO(b""))
    writer = StdioByteWriter(io.BytesIO()) if framed else StdioNdjsonLineWriter(io.BytesIO())
    assert await function(configured.server, lifecycle=lifecycle, reader=reader, writer=writer, framed=framed) == 0
    assert reader.observe_closed(2)
    assert lifecycle.state == "COMPLETE"


@pytest.mark.asyncio
async def test_owned_cli_signal_returns_incomplete_for_only_borrowed_input(tmp_path):
    from optimus.acp.process_lifecycle import ProcessLifecycle, StopReason
    from optimus.acp.server import StdioNdjsonLineReader, StdioNdjsonLineWriter
    from tests.integration.acp.test_server_stream import configured_test_agent_server

    function = _owned_serving()
    entered = threading.Event()
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "rb", buffering=0)

    class Input:
        def readline(self):
            entered.set()
            return stream.readline()

    reader = StdioNdjsonLineReader(Input())
    lifecycle = ProcessLifecycle()
    configured = configured_test_agent_server(tmp_path, output_text="unused")
    call = asyncio.create_task(
        function(
            configured.server, lifecycle=lifecycle, reader=reader, writer=StdioNdjsonLineWriter(io.BytesIO()), observation_seconds=0.03
        )
    )
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        lifecycle.request_stop(StopReason.SIGTERM)
        assert await asyncio.wait_for(call, 2) == 75
        assert not reader.pending_read.done()
        assert reader.read_thread.daemon
        assert lifecycle.state != "COMPLETE"
    finally:
        os.close(write_fd)
        reader.request_close()
        await asyncio.to_thread(reader.observe_closed, 2)
        if not call.done():
            lifecycle.request_stop(StopReason.SIGTERM)
        await asyncio.gather(call, return_exceptions=True)
        stream.close()


@pytest.mark.asyncio
async def test_owned_cli_reports_failed_actual_redis_teardown_as_nonzero(tmp_path):
    from optimus.acp.process_lifecycle import ProcessLifecycle
    from optimus.acp.server import StdioNdjsonLineReader, StdioNdjsonLineWriter
    from tests.integration.acp.test_server_stream import configured_test_agent_server
    from tests.unit.acp.test_server_redis_shutdown import _CountingResource, _runtime

    function = _owned_serving()
    client, pool = _CountingResource(error=RuntimeError("close failed")), _CountingResource()
    runtime = _runtime(client=client, pool=pool)
    configured = configured_test_agent_server(tmp_path, output_text="unused")
    configured.server._redis_runtime = runtime
    lifecycle = ProcessLifecycle()
    code = await function(
        configured.server, lifecycle=lifecycle, reader=StdioNdjsonLineReader(io.BytesIO(b"")), writer=StdioNdjsonLineWriter(io.BytesIO())
    )
    assert code == 74
    assert runtime.teardown_record.owner_terminated
    assert not runtime.teardown_record.is_clean
    assert client.count == pool.count == 1


@pytest.mark.asyncio
async def test_startup_stop_cleanup_never_starts_a_later_read_or_serving_phase(tmp_path):
    import inspect

    from optimus.acp.process_lifecycle import ProcessLifecycle, StopReason
    from optimus.acp.server import StdioNdjsonLineReader, StdioNdjsonLineWriter
    from tests.integration.acp.test_server_stream import configured_test_agent_server

    function = _owned_serving()
    assert "start_serving" in inspect.signature(function).parameters, "pre-bind startup interruption needs cleanup without serving"

    class Input:
        def readline(self):
            raise AssertionError("a latched startup stop cannot start input")

    configured = configured_test_agent_server(tmp_path, output_text="unused")
    reader = StdioNdjsonLineReader(Input())
    lifecycle = ProcessLifecycle()
    lifecycle.request_stop(StopReason.SIGINT)
    code = await function(
        configured.server, lifecycle=lifecycle, reader=reader, writer=StdioNdjsonLineWriter(io.BytesIO()), start_serving=False
    )
    assert code == 130
    assert reader.read_thread is None
    assert configured.fake_gateway_call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["adapter", "writer"])
async def test_completed_owned_cleanup_failure_uses_failed_exit_not_clean_signal(tmp_path, monkeypatch, stage):
    from optimus.acp import server as server_module
    from optimus.acp.outbound_writer import DedicatedOutboundWriter
    from optimus.acp.process_lifecycle import ProcessLifecycle
    from optimus.acp.server import StdioNdjsonLineReader, StdioNdjsonLineWriter
    from tests.integration.acp.test_server_stream import configured_test_agent_server

    function = _owned_serving()
    configured = configured_test_agent_server(tmp_path, output_text="unused")
    if stage == "adapter":
        original = server_module.AcpDuplexAdapter.aclose

        async def close(adapter):
            await original(adapter)
            raise ValueError("completed cleanup failure")

        monkeypatch.setattr(server_module.AcpDuplexAdapter, "aclose", close)
    else:
        original = DedicatedOutboundWriter.close_and_join

        def close(writer):
            original(writer)
            raise ValueError("completed cleanup failure")

        monkeypatch.setattr(DedicatedOutboundWriter, "close_and_join", close)
    code = await function(
        configured.server,
        lifecycle=ProcessLifecycle(),
        reader=StdioNdjsonLineReader(io.BytesIO(b"")),
        writer=StdioNdjsonLineWriter(io.BytesIO()),
    )
    assert code == 74


@pytest.mark.asyncio
async def test_signal_does_not_absorb_an_independent_cleanup_control(tmp_path, monkeypatch):
    from optimus.acp import server as server_module
    from optimus.acp.process_lifecycle import ProcessLifecycle, StopReason
    from optimus.acp.server import StdioNdjsonLineWriter
    from tests.integration.acp.test_server_stream import configured_test_agent_server

    class CleanupControl(BaseException):
        pass

    entered = asyncio.Event()
    expected = CleanupControl()

    class Reader:
        async def readline(self):
            entered.set()
            await asyncio.Event().wait()

    original = server_module.AcpDuplexAdapter.aclose

    async def close(adapter):
        await original(adapter)
        raise expected

    monkeypatch.setattr(server_module.AcpDuplexAdapter, "aclose", close)
    configured = configured_test_agent_server(tmp_path, output_text="unused")
    lifecycle = ProcessLifecycle()
    task = asyncio.create_task(
        _owned_serving()(configured.server, lifecycle=lifecycle, reader=Reader(), writer=StdioNdjsonLineWriter(io.BytesIO()))
    )
    await entered.wait()
    lifecycle.request_stop(StopReason.SIGINT)
    with pytest.raises(CleanupControl) as raised:
        await task
    assert raised.value is expected


_HOST_STARTERS = ("ensure_local_redis", "ensure_local_phoenix", "ensure_local_gateway")
# #480: read-only, but it probes the real loopback Redis and runs `docker exec`; every test gets a no-op unless it sets its own.
_HOST_CHECKS = ("confirm_local_redis",)


@pytest.fixture(autouse=True)
def _no_host_infrastructure(monkeypatch):
    """main() auto-starts local Redis, Phoenix and the Gateway with real TCP probes and `docker` commands on this machine
    (measured 22.8 s while local Redis was down). A test that reaches one must stub it; reaching the real one fails here,
    after the test, even when main() swallowed the error."""
    reached: list[str] = []
    for name in _HOST_STARTERS:
        monkeypatch.setattr(acp_main, name, lambda *_a, _name=name, **_k: reached.append(_name))
    for name in _HOST_CHECKS:
        monkeypatch.setattr(acp_main, name, lambda *_a, **_k: None)
    yield reached
    assert reached == [], f"the test reached the real {reached}; stub it like its siblings"


def test_the_host_starter_tripwire_records_every_starter_main_reaches(_no_host_infrastructure: list[str]) -> None:
    assert sorted(_HOST_STARTERS + _HOST_CHECKS) == sorted(
        name for name in vars(acp_main) if name.startswith(("ensure_local_", "confirm_local_"))
    )
    for name in _HOST_STARTERS:
        assert getattr(acp_main, name)("redis://127.0.0.1:6379/0") is None  # recorded, not run
    assert _no_host_infrastructure == list(_HOST_STARTERS)
    _no_host_infrastructure.clear()  # reached on purpose here; any other test that reaches one fails at teardown


def _base_env(*, gateway_url: str = "http://127.0.0.1:8765") -> dict[str, str]:
    return {
        "OPTIMUS_GATEWAY_URL": gateway_url,
        "OPTIMUS_API_KEY": "test-key",  # pragma: allowlist secret
        "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
    }


def _authorize(monkeypatch, tmp_path, env):
    """Author a durable approval matching `env`, set the env vars, and patch
    acp_main.keyring to the same fake backend used for authoring — matching
    main()'s own KeyringApprovalStore construction."""
    fake_keyring = FakeKeyring()
    authorize_workspace_for_test(env=env, workspace_root=tmp_path, fake_keyring=fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


class _NoDelivery:
    """Stands in for CaptureDelivery: the real one posts to 127.0.0.1:8765 and stalls ~4 s on ECONNREFUSED retries."""

    def __init__(self, *_a, **_k):
        pass

    def start(self):
        pass

    def negotiate(self):
        pass

    def stop(self):
        pass


def _patch_common(monkeypatch, *, server_factory=None, stub_delivery=True):
    if stub_delivery:
        monkeypatch.setattr("optimus.usage.capture_delivery.CaptureDelivery", _NoDelivery)
    if server_factory is None:

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        def server_factory(**_k):
            return FakeServer()

    monkeypatch.setattr(acp_main, "build_configured_server", server_factory)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())


@pytest.mark.parametrize("check_config,fail_stop", [(False, False), (True, False), (False, True)])
def test_main_startup_interrupt_maps_exit_and_restores_signal_handler(monkeypatch, tmp_path, capsys, check_config, fail_stop):
    _authorize(monkeypatch, tmp_path, _base_env())
    stops = []

    class Gateway:
        def stop(self):
            stops.append("stop")
            if fail_stop:
                raise RuntimeError("private failure detail")

    def interrupt(**_kwargs):
        handler = signal.getsignal(signal.SIGINT)
        assert callable(handler)
        handler(signal.SIGINT, None)

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: Gateway())
    if check_config:
        monkeypatch.setattr(acp_main, "run_preflight", lambda *a, **k: interrupt())
    else:
        monkeypatch.setattr(acp_main, "build_configured_server", interrupt)
    previous = signal.getsignal(signal.SIGINT)
    args = ["--workspace-root", str(tmp_path)]
    if check_config:
        args += ["--check-config", "--strict"]
    assert acp_main.main(args) == (74 if fail_stop else 130)
    assert stops == ["stop"]
    assert signal.getsignal(signal.SIGINT) is previous
    if fail_stop:
        stderr = capsys.readouterr().err
        assert "optimus-agent: SHUTDOWN_FAILED stage=gateway" in stderr
        assert "private failure detail" not in stderr


def test_a_launch_settles_the_report_feature_after_its_gateway_is_up_and_before_serving(monkeypatch, tmp_path):
    """Plan 12.9 Task 5, found in the first real run: delivery's first pass precedes the Gateway and its next is 15 s
    away, so every turn of a quick session stayed unattributed for good."""
    _authorize(monkeypatch, tmp_path, _base_env())
    order: list[str] = []

    class Delivery:
        def __init__(self, *_a, **_k):
            pass

        def start(self):
            order.append("delivery")

        def negotiate(self):
            order.append("negotiate")

        def stop(self):
            pass

    class Gateway:
        def stop(self):
            pass

    def gateway(**_k):
        order.append("gateway")
        return Gateway()

    class FakeServer:
        def serve_ndjson(self, *_a, **_k):
            async def _noop():
                return None

            return _noop()

    def server(**_k):
        order.append("server")
        return FakeServer()

    monkeypatch.setattr("optimus.usage.capture_delivery.CaptureDelivery", Delivery)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", gateway)
    _patch_common(monkeypatch, server_factory=server, stub_delivery=False)  # this test installs its own Delivery

    acp_main.main(["--workspace-root", str(tmp_path)])

    # #465: nothing is delivered until this launch's Gateway is confirmed.
    assert order[:4] == ["gateway", "negotiate", "delivery", "server"]


def test_shutdown_report_contains_only_bounded_fields(capsys):
    from optimus.acp.process_lifecycle import ShutdownObservation

    acp_main._report_shutdown(ShutdownObservation(False, "writer", 1, ()))
    assert capsys.readouterr().err == "optimus-agent: SHUTDOWN_INCOMPLETE stage=writer pending=1\n"


def test_setup_flag_calls_wizard_and_short_circuits(monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(acp_main, "run_setup_wizard", lambda **kwargs: calls.append(kwargs) or 0)

    def _must_not_run(*_a, **_k):
        raise AssertionError("must not run during --setup short-circuit")

    monkeypatch.setattr(acp_main, "build_configured_server", _must_not_run)

    exit_code = acp_main.main(["--setup"])

    assert exit_code == 0
    assert len(calls) == 1


def test_setup_uses_operator_config_root_not_workspace(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    config = tmp_path / "operator-config"
    captured = {}

    def fake_setup(*, config_root):
        captured["root"] = config_root
        return 0

    monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(config))
    monkeypatch.setattr(acp_main, "run_setup_wizard", fake_setup)
    assert acp_main.main(["--workspace-root", str(workspace), "--setup"]) == 0
    assert captured["root"] == config.resolve()


def test_workspace_contained_config_root_exits_before_setup_or_infra(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(workspace / "config"))
    setup = Mock()
    redis = Mock()
    monkeypatch.setattr(acp_main, "run_setup_wizard", setup)
    monkeypatch.setattr(acp_main, "ensure_local_redis", redis)
    assert acp_main.main(["--workspace-root", str(workspace), "--setup"]) == 2
    setup.assert_not_called()
    redis.assert_not_called()


def test_setup_workspace_contained_config_root_error_has_agent_prefix(monkeypatch, tmp_path, capsys) -> None:
    """Plan 9.96 review finding: __main__.py's --setup branch prints
    OperatorPathConfigurationError.user_message raw, unlike its sibling
    TrustedPathError/LaunchGateError handlers which all prepend
    'optimus-agent: '. operator_verify.py's gate-rejection detector keys on
    that exact prefix, so every __main__.py error print must carry it."""
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(workspace / "config"))
    setup = Mock()
    monkeypatch.setattr(acp_main, "run_setup_wizard", setup)

    exit_code = acp_main.main(["--workspace-root", str(workspace), "--setup"])

    assert exit_code == 2
    setup.assert_not_called()
    err = capsys.readouterr().err
    assert err.startswith("optimus-agent: "), err


def test_authorize_workspace_contained_config_root_error_has_agent_prefix(monkeypatch, tmp_path, capsys) -> None:
    """Same regression as above, but for the non-setup gated launch path
    (_authorize_or_exit), which has its own separate
    OperatorPathConfigurationError handler.

    The workspace directory must actually exist here: otherwise
    resolve_workspace_identity() raises WORKSPACE_NOT_FOUND (a
    TrustedPathError, already prefixed) before the operator-paths check is
    ever reached, which would make this test pass vacuously without
    exercising the OperatorPathConfigurationError handler at all."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(workspace / "config"))
    redis = Mock()
    monkeypatch.setattr(acp_main, "ensure_local_redis", redis)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])

    assert exit_code == 2
    redis.assert_not_called()
    err = capsys.readouterr().err
    assert "Refusing to load local gateway configuration" in err, err
    assert err.startswith("optimus-agent: "), err


def test_unapproved_workspace_fails_closed_before_any_side_effect(monkeypatch, tmp_path) -> None:
    """Plan 9.96, Task 5 Step 1 (fail-before-side-effect matrix, serve path):
    an unapproved workspace must be rejected by authorize_launch() before
    ensure_local_redis/ensure_local_gateway/build_configured_server are ever
    called."""
    env = _base_env()
    fake_keyring = FakeKeyring()
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    redis_calls: list[object] = []
    gateway_calls: list[object] = []
    server_calls: list[object] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **k: server_calls.append(k) or None)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 2
    assert redis_calls == []
    assert gateway_calls == []
    assert server_calls == []
    assert not (tmp_path / ".optimus").exists()


def test_approved_fresh_workspace_audits_and_revalidates_after_approval_ceremony(monkeypatch, tmp_path) -> None:
    """A completed TTY approval creates the root before identity capture.

    This deliberately drives the real approval preparation boundary rather
    than the direct-record helper used by older unit tests.
    """
    from optimus.acp import launch_approval_cli as cli_module
    from optimus.acp.launch_approvals import KeyringApprovalStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    approval_runtime = tmp_path / "approval-runtime"
    store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=approval_runtime)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
    monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: (store, approval_runtime))
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **_kwargs: None)
    _patch_common(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")

    assert cli_module._cmd_approve(workspace, mode="durable", target_argv=[]) == 0
    assert (workspace / ".optimus").is_dir()
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)]) == 0

    audit_lines = (workspace / ".optimus" / "launch-audit.ndjson").read_text(encoding="utf-8").splitlines()
    assert len(audit_lines) == 1


def test_legacy_approved_workspace_missing_root_fails_without_recreating_it(monkeypatch, tmp_path, capsys) -> None:
    """A launch consumes a completed approval but never repairs its root."""
    from optimus.acp import launch_approval_cli as cli_module
    from optimus.acp.launch_approvals import KeyringApprovalStore

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    approval_runtime = tmp_path / "approval-runtime"
    store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=approval_runtime)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
    monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: (store, approval_runtime))
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    assert cli_module._cmd_approve(workspace, mode="durable", target_argv=[]) == 0
    (workspace / ".optimus").rmdir()

    redis = Mock()
    gateway = Mock()
    server = Mock()
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    monkeypatch.setattr(acp_main, "ensure_local_redis", redis)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", gateway)
    monkeypatch.setattr(acp_main, "build_configured_server", server)

    assert acp_main.main(["--workspace-root", str(workspace)]) == 2
    stderr = capsys.readouterr().err
    assert "AUDIT_DIR_UNAVAILABLE" in stderr
    assert not (workspace / ".optimus").exists()
    redis.assert_not_called()
    gateway.assert_not_called()
    server.assert_not_called()


def test_unclassified_variable_fails_closed_before_any_side_effect(monkeypatch, tmp_path) -> None:
    """An unknown OPTIMUS_* name in the inherited environment is rejected by
    resolve_launch_candidate() itself — even before authorize_launch() is
    reached — and must still leave every side-effect probe untouched."""
    env = _base_env()
    env["OPTIMUS_TOTALLY_UNKNOWN_SETTING"] = "1"
    fake_keyring = FakeKeyring()
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    redis_calls: list[object] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **k: (_ for _ in ()).throw(AssertionError()))

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 2
    assert redis_calls == []


def test_retired_production_mode_fails_closed_before_side_effects(monkeypatch, tmp_path, capsys) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    monkeypatch.setenv("OPTIMUS_PRODUCTION_MODE", "true")

    redis_calls: list[object] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **k: (_ for _ in ()).throw(AssertionError()))

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 2
    assert redis_calls == []
    err = capsys.readouterr().err
    assert "UNCLASSIFIED_VARIABLE" in err
    assert "OPTIMUS_PRODUCTION_MODE" in err


def test_startup_configuration_error_has_agent_prefix(monkeypatch, tmp_path, capsys):
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)

    def fail_build(**_kwargs):
        raise acp_main.StartupConfigurationError(exit_code=2, user_message="startup configuration failed")

    monkeypatch.setattr(acp_main, "build_configured_server", fail_build)

    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 2
    assert capsys.readouterr().err == "optimus-agent: startup configuration failed\n"


def test_no_auto_start_skips_redis_and_gateway_in_real_serve_path(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    redis_calls: list[tuple[object, object]] = []
    gateway_calls: list[dict[str, object]] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert redis_calls == []
    assert gateway_calls == []


def test_check_config_never_calls_ensure_local_gateway(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    gateway_calls: list[dict[str, object]] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)
    monkeypatch.setattr(acp_main, "run_preflight", lambda environ, **k: None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--check-config", "--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert gateway_calls == []


def test_no_auto_start_skips_redis_in_check_config_branch(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    redis_calls: list[tuple[object, object]] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "run_preflight", lambda environ, **k: None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--check-config", "--no-auto-start", "--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert redis_calls == []


@pytest.mark.parametrize(
    ("argv", "start"),
    [(["--no-auto-start"], False), (["--check-config", "--no-auto-start"], False), (["--check-config"], True)],
    ids=["serve-no-auto-start", "check-no-auto-start", "check-auto-start"],
)
def test_an_approved_index_is_checked_or_started_and_never_stops_a_launch(monkeypatch, tmp_path, capsys, argv, start) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    calls: list[bool] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "run_preflight", lambda environ, **k: None)
    monkeypatch.setattr(acp_main, "gateway_memory_index", lambda *a, **k: (tmp_path, "literal"))

    def ensure(_root, *, approved_literal, start, log):
        calls.append(start)
        return SimpleNamespace(state="unavailable", detail="the container is stopped")

    monkeypatch.setattr(acp_main, "ensure_memory_redis", ensure)
    _patch_common(monkeypatch)

    assert acp_main.main([*argv, "--workspace-root", str(tmp_path)]) == 0
    assert calls == [start]
    assert "the context index is unavailable: the container is stopped" in capsys.readouterr().err


def _served_kwargs(monkeypatch) -> list[dict]:
    served: list[dict] = []

    class FakeServer:
        def serve_ndjson(self, *_a, **_k):
            async def _noop():
                return None

            return _noop()

    def factory(**kwargs):
        served.append(kwargs)
        return FakeServer()

    _patch_common(monkeypatch, server_factory=factory)
    return served


def test_a_person_in_the_editor_is_told_why_the_index_is_not_in_use(monkeypatch, tmp_path) -> None:
    _authorize(monkeypatch, tmp_path, _base_env())
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "gateway_memory_index", lambda *a, **k: (tmp_path, "literal"))
    monkeypatch.setattr(
        acp_main, "ensure_memory_redis", lambda *a, **k: SimpleNamespace(state="unavailable", detail="the container is stopped")
    )
    served = _served_kwargs(monkeypatch)
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0
    assert served[0]["memory_notice"] == "Context index: unavailable (the container is stopped). This session uses today's context."
    assert "memory_index" not in served[0]


def test_an_index_that_changed_during_the_launch_says_how_to_approve_it(monkeypatch, tmp_path) -> None:
    _authorize(monkeypatch, tmp_path, _base_env())
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)

    def not_approved(_root, _approved, *, log):
        log("optimus-agent: the context index configuration is not the approved one; the Gateway serves no index.")
        return None, None

    monkeypatch.setattr(acp_main, "gateway_memory_index", not_approved)
    served = _served_kwargs(monkeypatch)
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0
    assert served[0]["memory_notice"] == acp_main.MEMORY_CHANGED_NOTICE and "optimus-trust approve" in acp_main.MEMORY_CHANGED_NOTICE


def test_a_machine_that_never_set_it_up_is_told_setup_is_required_and_gets_no_index(monkeypatch, tmp_path) -> None:
    _authorize(monkeypatch, tmp_path, _base_env())
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "gateway_memory_index", lambda *a, **k: (None, None))
    served = _served_kwargs(monkeypatch)
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0
    assert served[0]["memory_notice"] == acp_main.MEMORY_SETUP_REQUIRED_NOTICE and "memory_index" not in served[0]
    assert "optimus-trust memory-setup" in acp_main.MEMORY_SETUP_REQUIRED_NOTICE


def test_check_config_passes_sanitized_environ_to_preflight(monkeypatch, tmp_path) -> None:
    env = _base_env()
    env["ANTHROPIC_API_KEY"] = "sk-ant-real"  # pragma: allowlist secret
    _authorize(monkeypatch, tmp_path, env)
    preflight_environ_seen: dict[str, str] = {}

    def fake_preflight(environ, **kwargs):
        preflight_environ_seen.update(environ)

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "run_preflight", fake_preflight)

    exit_code = acp_main.main(["--check-config", "--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert preflight_environ_seen["OPTIMUS_API_KEY"] == "test-key"  # pragma: allowlist secret
    assert "ANTHROPIC_API_KEY" not in preflight_environ_seen


def test_gateway_process_stopped_only_if_it_was_started(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    stop_calls: list[str] = []

    class FakeGatewayProcess:
        def stop(self) -> None:
            stop_calls.append("stopped")

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: FakeGatewayProcess())
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert stop_calls == ["stopped"]


def test_gateway_process_not_stopped_when_none_was_started(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0


def test_gateway_process_stopped_when_serve_raises(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    stop_calls: list[str] = []

    class FakeGatewayProcess:
        def stop(self) -> None:
            stop_calls.append("stopped")

    class FailingServer:
        def serve_ndjson(self, *_a, **_k):
            async def _raise():
                raise RuntimeError("boom")

            return _raise()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: FakeGatewayProcess())
    _patch_common(monkeypatch, server_factory=lambda **k: FailingServer())

    with pytest.raises(RuntimeError):
        acp_main.main(["--workspace-root", str(tmp_path)])

    assert stop_calls == ["stopped"]


def test_gateway_process_stopped_when_build_configured_server_raises_unexpectedly(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    stop_calls: list[str] = []

    class FakeGatewayProcess:
        def stop(self) -> None:
            stop_calls.append("stopped")

    def raising_build_configured_server(**_k):
        raise ValueError("unexpected settings construction failure")

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: FakeGatewayProcess())
    _patch_common(monkeypatch, server_factory=raising_build_configured_server)

    with pytest.raises(ValueError):
        acp_main.main(["--workspace-root", str(tmp_path)])

    assert stop_calls == ["stopped"]


def test_real_serve_path_calls_helpers_in_expected_order(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    call_order: list[str] = []

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: call_order.append("ensure_local_redis"))
    monkeypatch.setattr(
        acp_main,
        "ensure_local_gateway",
        lambda **k: call_order.append("ensure_local_gateway") or None,
    )

    class FakeServer:
        def serve_ndjson(self, *_a, **_k):
            async def _noop():
                return None

            return _noop()

    def fake_build_configured_server(**_k):
        call_order.append("build_configured_server")
        return FakeServer()

    monkeypatch.setattr(acp_main, "build_configured_server", fake_build_configured_server)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert call_order == [
        "ensure_local_redis",
        "ensure_local_gateway",
        "build_configured_server",
    ]


def test_anthropic_provider_selection_fails_before_agent_or_gateway_start(monkeypatch, tmp_path, capsys) -> None:
    env = _base_env()
    env["OPTIMUS_LOCAL_GATEWAY_PROVIDER"] = "anthropic"
    env["ANTHROPIC_API_KEY"] = "sk-ant-real"  # pragma: allowlist secret
    # Isolate KeyringApprovalStore from the host OS keyring (Linux CI has none).
    monkeypatch.setattr(acp_main, "keyring", FakeKeyring())
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    gateway_call_seen: dict[str, object] = {}
    agent_environ_seen: dict[str, str] = {}

    def fake_ensure_local_gateway(*, provider_credentials, **_k):
        gateway_call_seen["provider_credentials"] = provider_credentials
        return None

    def fake_build_configured_server(
        *,
        environ,
        workspace_root,
        model,
        system_environ,
        ephemeral_hmac,
        durable_capture=None,
        memory_notice=None,
        dependency_binding=None,
        native_environ=None,
    ):
        agent_environ_seen.update(environ)

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", fake_ensure_local_gateway)
    monkeypatch.setattr(acp_main, "build_configured_server", fake_build_configured_server)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 2
    assert gateway_call_seen == {}
    assert agent_environ_seen == {}
    assert "OpenRouter" in capsys.readouterr().err


def test_openrouter_provider_key_reaches_gateway_child_but_not_agent_settings(monkeypatch, tmp_path) -> None:
    env = _base_env()
    env["OPTIMUS_LOCAL_GATEWAY_PROVIDER"] = "openrouter"
    env["OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY"] = "sk-or-real"  # pragma: allowlist secret
    env["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"] = "shared-secret"  # pragma: allowlist secret
    _authorize(monkeypatch, tmp_path, env)

    gateway_call_seen: dict[str, object] = {}
    agent_environ_seen: dict[str, str] = {}

    def fake_ensure_local_gateway(*, provider_credentials, shared_secret, **_k):
        gateway_call_seen["provider_credentials"] = provider_credentials
        gateway_call_seen["shared_secret"] = shared_secret
        return None

    def fake_build_configured_server(
        *,
        environ,
        workspace_root,
        model,
        system_environ,
        ephemeral_hmac,
        durable_capture=None,
        memory_notice=None,
        dependency_binding=None,
        native_environ=None,
    ):
        agent_environ_seen.update(environ)

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", fake_ensure_local_gateway)
    monkeypatch.setattr(acp_main, "build_configured_server", fake_build_configured_server)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert gateway_call_seen["provider_credentials"].secrets.model_provider_api_key == "sk-or-real"  # pragma: allowlist secret
    assert "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY" not in agent_environ_seen
    assert "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET" not in agent_environ_seen


@pytest.mark.parametrize(
    "case,reason",
    [
        ("id", "APPROVAL_ID_MISMATCH"),
        ("digest", "APPROVAL_RECORD_MISMATCH"),
        ("snapshot", "effective configuration changed"),
        ("workspace", "no launch approval"),
        ("no-key", "HMAC_KEY_MISSING"),
        ("legacy", "LEGACY_APPROVAL_PRESENT"),
    ],
)
def test_scoped_child_refuses_before_audit_or_startup(monkeypatch, tmp_path, capsys, case, reason):
    from optimus.acp.launch_approvals import KeyringApprovalStore, serialize_approval_record
    from optimus.acp.trusted_paths import resolve_workspace_security_state
    from tools.evidence_gather_support.plan117_current_client_contract import sha256_hex

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _authorize(monkeypatch, workspace, _base_env())
    ring = acp_main.keyring
    # Creating an approval lock inside the workspace changes the ctime used by the legacy digest on Linux.
    store = KeyringApprovalStore(keyring_backend=ring, runtime_root=tmp_path / "approval-runtime")
    state = resolve_workspace_security_state(workspace)
    record = store.read_durable(state.identity.digest)
    approval_id = record.approval_id
    digest = sha256_hex(serialize_approval_record(record).encode())
    if case == "id":
        approval_id = "appr_" + "b" * 24
    elif case == "digest":
        digest = "b" * 64
    elif case == "snapshot":
        monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:8766")
    elif case == "workspace":
        workspace = tmp_path / "other"
        (workspace / ".optimus").mkdir(parents=True)
    elif case == "no-key":
        monkeypatch.setattr(acp_main, "keyring", FakeKeyring())
    elif case == "legacy":
        ring.set_password(store._service_name, f"durable:{state.legacy_v2_digest}", serialize_approval_record(record))
        assert resolve_workspace_security_state(workspace).legacy_v2_digest == state.legacy_v2_digest
    sinks = _side_effect_sinks(monkeypatch)
    events = []
    monkeypatch.setattr(acp_main, "append_launch_audit_event", lambda *args, **kwargs: events.append(args))
    before = acp_main.keyring._store.copy()
    result = acp_main.main(
        ["--workspace-root", str(workspace), "--expected-durable-approval", f"{approval_id}:{digest}", "--no-auto-start"]
    )
    assert result == 2
    assert reason.lower() in capsys.readouterr().err.lower()
    assert not events and not any(sinks.values())
    assert acp_main.keyring._store == before


def test_audit_event_appended_before_redis_or_gateway_startup(monkeypatch, tmp_path) -> None:
    """Plan 9.96, Task 5 Step 6: the LaunchAuditEvent must be appended
    BEFORE any Redis/Gateway/agent startup side effect."""
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    call_order: list[str] = []

    original_append = acp_main.append_launch_audit_event

    def recording_append(*a, **k):
        call_order.append("append_launch_audit_event")
        return original_append(*a, **k)

    monkeypatch.setattr(acp_main, "append_launch_audit_event", recording_append)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: call_order.append("ensure_local_redis"))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: call_order.append("ensure_local_gateway") or None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert call_order.index("append_launch_audit_event") < call_order.index("ensure_local_redis")
    assert call_order.index("append_launch_audit_event") < call_order.index("ensure_local_gateway")


def test_audit_append_failure_stops_startup_before_any_side_effect(monkeypatch, tmp_path) -> None:
    """Step 6: audit append failure is fatal — there is no raw fallback, and
    no Redis/Gateway/agent startup may occur if the audit cannot be written."""
    from optimus.acp.launch_audit import LaunchAuditError

    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)

    def failing_append(*_a, **_k):
        raise LaunchAuditError(code="AUDIT_APPEND_FAILED", detail="disk full")

    monkeypatch.setattr(acp_main, "append_launch_audit_event", failing_append)
    redis_calls: list[object] = []
    gateway_calls: list[object] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 2
    assert redis_calls == []
    assert gateway_calls == []


def test_diagnostic_grant_id_consumed_and_attached_to_authorized_launch(monkeypatch, tmp_path) -> None:
    """Plan 9.96, Task 6 Batch 2: --diagnostic-grant-id is the internal-only
    argument optimus-trust's `run --elevated-debug` substitutes into the
    argv it spawns (same slot pattern as --launch-approval-id/
    --launch-session-id). When present and valid, _authorize_or_exit must
    consume the grant (delete-on-consume, via
    KeyringApprovalStore.consume_diagnostic_grant) and thread a real
    DiagnosticGrant onto AuthorizedLaunch.diagnostic_grant -- not leave it
    permanently None as Task 5 left it."""
    from dataclasses import replace as dc_replace
    from datetime import datetime, timedelta, timezone

    from optimus.acp.launch_approvals import DIAGNOSTIC_TTL_SECONDS, DiagnosticGrant, compute_grant_hmac

    env = _base_env()
    fake_keyring = FakeKeyring()
    authorize_workspace_for_test(env=env, workspace_root=tmp_path, fake_keyring=fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    # Author a diagnostic grant matching the launch-session-id this test
    # will pass via --launch-session-id, signed with the SAME store's
    # hmac_key so it verifies for real (not a placeholder).
    from optimus.acp.launch_approvals import KeyringApprovalStore

    store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=tmp_path / ".optimus-runtime")
    unsigned = DiagnosticGrant(
        grant_id="diag_test_wiring",
        workspace_digest="placeholder",  # overwritten below once workspace identity is known
        approval_id="appr_placeholder",
        launch_session_id="sess_fixed_for_test",
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=DIAGNOSTIC_TTL_SECONDS),
        record_hmac="",
    )
    from optimus.acp.trusted_paths import resolve_workspace_identity

    ws_identity = resolve_workspace_identity(tmp_path)
    unsigned = dc_replace(unsigned, workspace_digest=ws_identity.digest)
    signed = dc_replace(unsigned, record_hmac=compute_grant_hmac(unsigned, hmac_key=store.hmac_key))
    store.write_diagnostic_grant(signed)

    captured_server_kwargs: dict[str, object] = {}

    def fake_build_configured_server(**kwargs):
        captured_server_kwargs.update(kwargs)

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: None)
    monkeypatch.setattr(acp_main, "build_configured_server", fake_build_configured_server)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(
        [
            "--workspace-root",
            str(tmp_path),
            "--launch-session-id",
            "sess_fixed_for_test",
            "--diagnostic-grant-id",
            "diag_test_wiring",
            "--debug-trace",
        ]
    )

    assert exit_code == 0
    log_entries = [json.loads(line) for line in (tmp_path / ".optimus" / "debug-acp.ndjson").read_text(encoding="utf-8").splitlines()]
    comparison_entries = [entry for entry in log_entries if entry["location"] == "launch_authorization_comparison"]
    assert len(comparison_entries) == 1
    tags = comparison_entries[0]["data"]["correlation_tags"]
    assert tags == [{"field_name": "OPTIMUS_API_KEY", "tag": tags[0]["tag"]}]
    assert len(tags[0]["tag"]) == 32
    assert "test-key" not in json.dumps(comparison_entries)
    # Grant is consumed exactly once: the entry must no longer exist in the
    # keyring after the launch (delete-before-use semantics), proving
    # consume_diagnostic_grant (not just a read) was actually called.
    assert fake_keyring.get_password("optimus-cost-agent-approvals", "grant:diag_test_wiring") is None


def test_invalid_diagnostic_grant_id_downgrades_to_ordinary_not_launch_failure(monkeypatch, tmp_path) -> None:
    """Plan 9.96, Task 6 Batch 2: expiry/mismatch/not-found for a diagnostic
    grant must SILENTLY DOWNGRADE the launch to ordinary mode (no tags), not
    fail the launch closed -- the opposite of the launch gate's own
    fail-closed default. Ordinary mode is the SAFE mode here; failing the
    whole launch over an invalid diagnostic grant would be a
    denial-of-service on an otherwise fully-authorized launch, for a
    diagnostics feature that isn't security-critical to have.

    This test passes a --diagnostic-grant-id that was never written to the
    keyring at all -- the simplest invalid-grant case -- and asserts the
    launch proceeds to completion (exit_code == 0) exactly as it would with
    no --diagnostic-grant-id at all.
    """
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(
        [
            "--workspace-root",
            str(tmp_path),
            "--diagnostic-grant-id",
            "diag_never_written",
        ]
    )

    assert exit_code == 0


def test_workspace_relocated_after_authorization_fails_closed_before_side_effect(monkeypatch, tmp_path) -> None:
    """Plan 9.96, Task 5 Step 7 (TOCTOU matrix): unlike os.environ/config
    bytes/the keyring HMAC key -- all captured ONCE into an immutable value
    that downstream code never rereads -- workspace identity is a filesystem
    BINDING that gets consumed again at spawn time (the child cwd's into
    workspace_root and operates on whatever it resolves to THEN). Capture-
    once cannot defend this: retargeting the workspace directory (e.g. by
    deleting and recreating it, simulating a symlink retarget or relocation)
    between authorization and the first side effect must be caught by an
    explicit revalidate_workspace_identity() call, not silently ignored.

    This retargets the REAL filesystem binding (delete + recreate the actual
    workspace directory, changing its inode) rather than mutating a digest
    string in memory, so it proves the guard catches a real-world TOCTOU
    rather than an artificial in-memory-only signal.

    The mutation happens INSIDE the append_launch_audit_event call -- the
    earliest hookable point strictly AFTER authorize_launch() has already
    succeeded against the ORIGINAL workspace identity/digest, and strictly
    BEFORE the first side effect (ensure_local_redis). A mutation performed
    before calling main() (i.e. before authorization even runs) would just
    trip the pre-existing NO_APPROVAL check trivially, proving nothing about
    a genuine post-authorization TOCTOU window -- this is the mistake the
    first draft of this test made, caught by re-reading what NO_APPROVAL vs.
    a real TOCTOU revalidation gap actually requires.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    _authorize(monkeypatch, workspace, env)

    original_append_audit = acp_main.append_launch_audit_event

    def relocating_append_audit(*a, **k):
        result = original_append_audit(*a, **k)
        # Retarget the real filesystem binding strictly AFTER authorization
        # succeeded: delete and recreate the directory, allocating a new
        # inode on platforms where that changes identity, while the path
        # string stays the same.
        shutil.rmtree(workspace)
        workspace.mkdir()
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", relocating_append_audit)

    redis_calls: list[object] = []
    gateway_calls: list[object] = []
    server_calls: list[object] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: redis_calls.append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **k: server_calls.append(k) or None)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])

    assert exit_code == 2
    assert redis_calls == []
    assert gateway_calls == []
    assert server_calls == []


def test_gateway_child_construction_ignores_os_environ_mutated_after_capture(monkeypatch, tmp_path) -> None:
    """Plan 9.96, Task 5 Step 7 (TOCTOU matrix): the sibling test below
    (test_no_gated_helper_reads_os_environ_after_capture) only proves the
    AGENT side of Constraint 6 -- it observes environ via
    build_configured_server, never exercising ensure_local_gateway at all.
    The Gateway child is constructed from a SEPARATE candidate field
    (candidate.provider_credentials/candidate.shared_secret, plus
    snapshot.values passed through as system_env for a small allowlist of
    OS keys like PATH) -- a completely different code path that could,
    independently, reread os.environ without this test ever catching it.
    This asserts a mutation to OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY made
    strictly AFTER capture has no effect on what ensure_local_gateway
    receives: this is the REQUIRED reading per Constraint 6 ("performs no
    later os.environ reads") -- a test that expected the launch to instead
    FAIL on this mutation would require an os.environ reread, which the
    constraint forbids. No-effect is the only constraint-consistent
    assertion, and it is also the stronger proof: a passing "it failed"
    test here would actually indicate a Constraint 6 violation.
    """
    env = _base_env()
    env["OPTIMUS_LOCAL_GATEWAY_PROVIDER"] = "openrouter"
    env["OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY"] = "sk-or-original"  # pragma: allowlist secret
    env["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"] = "shared-secret-original"  # pragma: allowlist secret
    _authorize(monkeypatch, tmp_path, env)

    gateway_call_seen: dict[str, object] = {}

    original_append_audit = acp_main.append_launch_audit_event

    def mutating_append_audit(*a, **k):
        result = original_append_audit(*a, **k)
        # Mutate os.environ strictly AFTER capture/authorization -- the
        # earliest hookable point -- before ensure_local_gateway ever runs.
        import os as os_module

        os_module.environ["OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY"] = "sk-or-ATTACKER-INJECTED"  # pragma: allowlist secret
        os_module.environ["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"] = "shared-secret-ATTACKER-INJECTED"  # pragma: allowlist secret
        return result

    def fake_ensure_local_gateway(*, provider_credentials, shared_secret, **_k):
        gateway_call_seen["provider_credentials"] = provider_credentials
        gateway_call_seen["shared_secret"] = shared_secret
        return None

    monkeypatch.setattr(acp_main, "append_launch_audit_event", mutating_append_audit)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *_a, **_k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", fake_ensure_local_gateway)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert gateway_call_seen["provider_credentials"].secrets.model_provider_api_key == "sk-or-original"  # pragma: allowlist secret
    assert gateway_call_seen["shared_secret"] == "shared-secret-original"  # pragma: allowlist secret


def test_no_gated_helper_reads_os_environ_after_capture(monkeypatch, tmp_path) -> None:
    """Global Constraint 6: after LaunchEnvironmentSnapshot.capture(os.environ)
    is called once at the top of main(), no subsequent os.environ mutation
    should change the outcome of authorization or child construction — proof
    that every downstream decision reads from the snapshot/candidate, not a
    second live os.environ read."""
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)

    import os as os_module

    agent_environ_seen: dict[str, str] = {}

    original_append_audit = acp_main.append_launch_audit_event

    def mutating_append_audit(*a, **k):
        # Mutate os.environ immediately after authorization/audit — the
        # earliest point after capture that a test can hook — simulating a
        # TOCTOU window between capture and the agent_environ construction
        # that happens next inside main(). If apply_local_defaults() (or
        # anything else downstream) re-reads os.environ instead of using
        # candidate.agent_environ, this mutation would be observed in the
        # environ build_configured_server receives.
        result = original_append_audit(*a, **k)
        os_module.environ["OPTIMUS_API_KEY"] = "attacker-injected-key"  # pragma: allowlist secret
        return result

    def fake_build_configured_server(
        *,
        environ,
        workspace_root,
        model,
        system_environ,
        ephemeral_hmac,
        durable_capture=None,
        memory_notice=None,
        dependency_binding=None,
        native_environ=None,
    ):
        agent_environ_seen.update(environ)

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    monkeypatch.setattr(acp_main, "append_launch_audit_event", mutating_append_audit)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: None)
    monkeypatch.setattr(acp_main, "build_configured_server", fake_build_configured_server)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert agent_environ_seen["OPTIMUS_API_KEY"] == "test-key"  # pragma: allowlist secret


def test_main_refuses_in_the_panel_on_a_redis_refusal_before_gateway(monkeypatch, tmp_path, capsys) -> None:
    """Plan 11.6 Task 2, then #480: a typed Redis refusal prints its reason and serves only the refusal host, before Gateway."""
    from optimus.acp.gateway_refusal import GatewayRefusalServer
    from optimus.acp.local_infra import LocalInfrastructureError

    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    gateway_calls: list[object] = []
    server_calls: list[object] = []

    def raise_conflict(*_a, **_k):
        raise LocalInfrastructureError(
            code="REDIS_PORT_CONFLICT",
            user_message="Default Redis port 6379 is owned by container optimus-plan112-redis.",
        )

    monkeypatch.setattr(acp_main, "ensure_local_redis", raise_conflict)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **k: server_calls.append(k) or None)
    served: list[object] = []

    async def serving(server, **_kwargs):
        served.append(server)
        return 0

    monkeypatch.setattr(acp_main, "_run_serving_process", serving)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert [type(server) for server in served] == [GatewayRefusalServer]
    assert "optimus-agent: REDIS_PORT_CONFLICT:" in captured.err
    assert "optimus-plan112-redis" in captured.err
    assert gateway_calls == []
    assert server_calls == []


def test_check_config_exits_2_on_redis_port_conflict(monkeypatch, tmp_path, capsys) -> None:
    from optimus.acp.local_infra import LocalInfrastructureError

    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    gateway_calls: list[object] = []

    def raise_conflict(*_a, **_k):
        raise LocalInfrastructureError(
            code="REDIS_PORT_CONFLICT",
            user_message="Default Redis port 6379 is owned by container optimus-plan112-redis.",
        )

    monkeypatch.setattr(acp_main, "ensure_local_redis", raise_conflict)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: gateway_calls.append(k) or None)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path), "--check-config"])

    captured = capsys.readouterr()
    assert exit_code == 2
    assert "optimus-agent:" in captured.err
    assert "optimus-plan112-redis" in captured.err
    assert gateway_calls == []


# --- Plan 11.6 Task 3: optional local Phoenix ---


def test_parse_args_accepts_gateway_timeout_seconds() -> None:
    args = acp_main.parse_args(["--gateway-timeout-seconds", "90"])

    assert args.gateway_timeout_seconds == 90.0


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "not-a-number"])
def test_parse_args_rejects_invalid_gateway_timeout_seconds(value) -> None:
    with pytest.raises(SystemExit):
        acp_main.parse_args(["--gateway-timeout-seconds", value])


def test_parse_args_help_includes_gateway_timeout_seconds(capsys) -> None:
    with pytest.raises(SystemExit) as exc_info:
        acp_main.parse_args(["--help"])

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert "--gateway-timeout-seconds" in captured.out
    assert "SECONDS" in captured.out


def test_main_forwards_gateway_timeout_seconds_to_build_configured_server(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    captured_kwargs: dict[str, object] = {}

    def capturing_build(**kwargs):
        captured_kwargs.update(kwargs)

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    _patch_common(monkeypatch, server_factory=capturing_build)

    exit_code = acp_main.main(
        [
            "--no-auto-start",
            "--workspace-root",
            str(tmp_path),
            "--gateway-timeout-seconds",
            "90",
        ]
    )

    assert exit_code == 0
    assert captured_kwargs.get("gateway_timeout_seconds") == 90.0


@pytest.mark.parametrize(("seconds", "warned"), [("30", True), ("135", False), ("200", False)])
def test_main_warns_once_when_the_gateway_timeout_override_is_below_the_shared_host_wait(
    monkeypatch, tmp_path, capsys, seconds, warned
) -> None:
    """Codex round 1 on #397 Z2: a lower override is allowed, but can abandon a reply the provider has billed."""
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)

    def capturing_build(**_kwargs):
        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    _patch_common(monkeypatch, server_factory=capturing_build)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path), "--gateway-timeout-seconds", seconds])

    assert exit_code == 0
    warnings = [line for line in capsys.readouterr().err.splitlines() if "--gateway-timeout-seconds" in line]
    assert len(warnings) == (1 if warned else 0)
    if warned:
        assert "below the default 135" in warnings[0] and "PLANNING_GATEWAY_COST_UNKNOWN" in warnings[0]


def test_main_omits_gateway_timeout_override_when_flag_absent(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    captured_kwargs: dict[str, object] = {}

    def capturing_build(
        *,
        environ,
        workspace_root,
        model,
        system_environ,
        ephemeral_hmac,
        durable_capture=None,
        memory_notice=None,
        dependency_binding=None,
        native_environ=None,
    ):
        captured_kwargs.update({"environ": environ, "workspace_root": workspace_root, "model": model})

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    monkeypatch.setattr(acp_main, "build_configured_server", capturing_build)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert "gateway_timeout_seconds" not in captured_kwargs


def test_parse_args_rejects_with_local_phoenix_and_no_auto_start() -> None:
    with pytest.raises(SystemExit):
        acp_main.parse_args(["--with-local-phoenix", "--no-auto-start"])


def test_parse_args_rejects_check_config_phoenix_without_strict() -> None:
    with pytest.raises(SystemExit):
        acp_main.parse_args(["--check-config", "--with-local-phoenix"])


def test_parse_args_accepts_check_config_strict_with_local_phoenix() -> None:
    args = acp_main.parse_args(["--check-config", "--strict", "--with-local-phoenix"])
    assert args.with_local_phoenix is True
    assert args.strict is True
    assert args.check_config is True


def test_phoenix_not_started_before_authorization_audit_revalidation(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    call_order: list[str] = []

    real_append = acp_main.append_launch_audit_event

    def tracking_append(*a, **k):
        call_order.append("append_launch_audit_event")
        return real_append(*a, **k)

    real_revalidate = acp_main.revalidate_workspace_security_state

    def tracking_revalidate(*a, **k):
        call_order.append("revalidate_workspace_security_state")
        return real_revalidate(*a, **k)

    monkeypatch.setattr(acp_main, "append_launch_audit_event", tracking_append)
    monkeypatch.setattr(acp_main, "revalidate_workspace_security_state", tracking_revalidate)
    monkeypatch.setattr(
        acp_main,
        "ensure_local_redis",
        lambda *a, **k: call_order.append("ensure_local_redis"),
    )
    monkeypatch.setattr(
        acp_main,
        "ensure_local_phoenix",
        lambda **k: call_order.append("ensure_local_phoenix") or "http://127.0.0.1:6006/v1/traces",
    )
    monkeypatch.setattr(
        acp_main,
        "ensure_local_gateway",
        lambda **k: call_order.append("ensure_local_gateway") or None,
    )
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path), "--with-local-phoenix"])

    assert exit_code == 0
    assert call_order.index("append_launch_audit_event") < call_order.index("ensure_local_phoenix")
    assert call_order.index("revalidate_workspace_security_state") < call_order.index("ensure_local_phoenix")
    assert call_order.index("ensure_local_redis") < call_order.index("ensure_local_phoenix")
    assert call_order.index("ensure_local_phoenix") < call_order.index("ensure_local_gateway")


def test_serve_with_phoenix_passes_otlp_endpoint_only_to_gateway(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    gateway_kwargs: dict[str, object] = {}
    agent_environ_seen: dict[str, str] = {}

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(
        acp_main,
        "ensure_local_phoenix",
        lambda **k: "http://127.0.0.1:6006/v1/traces",
    )

    def fake_gateway(**kwargs):
        gateway_kwargs.update(kwargs)
        return None

    def fake_server(
        *,
        environ,
        workspace_root,
        model,
        system_environ,
        ephemeral_hmac,
        durable_capture=None,
        memory_notice=None,
        dependency_binding=None,
        native_environ=None,
    ):
        agent_environ_seen.update(environ)

        class FakeServer:
            def serve_ndjson(self, *_a, **_k):
                async def _noop():
                    return None

                return _noop()

        return FakeServer()

    monkeypatch.setattr(acp_main, "ensure_local_gateway", fake_gateway)
    monkeypatch.setattr(acp_main, "build_configured_server", fake_server)
    monkeypatch.setattr(acp_main, "StdioNdjsonLineReader", lambda *_a, **_k: object())
    monkeypatch.setattr(acp_main, "StdioNdjsonLineWriter", lambda *_a, **_k: object())

    exit_code = acp_main.main(["--workspace-root", str(tmp_path), "--with-local-phoenix"])

    assert exit_code == 0
    assert gateway_kwargs.get("otlp_endpoint") == "http://127.0.0.1:6006/v1/traces"
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in agent_environ_seen


def test_strict_check_config_with_phoenix_starts_gateway_and_stops_it(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    call_order: list[str] = []
    stop_calls: list[str] = []

    class FakeGatewayProcess:
        def stop(self):
            stop_calls.append("stopped")

    monkeypatch.setattr(
        acp_main,
        "ensure_local_redis",
        lambda *a, **k: call_order.append("ensure_local_redis"),
    )
    monkeypatch.setattr(
        acp_main,
        "ensure_local_phoenix",
        lambda **k: call_order.append("ensure_local_phoenix") or "http://127.0.0.1:6006/v1/traces",
    )
    monkeypatch.setattr(
        acp_main,
        "ensure_local_gateway",
        lambda **k: call_order.append("ensure_local_gateway") or FakeGatewayProcess(),
    )
    monkeypatch.setattr(
        acp_main,
        "run_preflight",
        lambda environ, **k: call_order.append("run_preflight"),
    )
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path), "--check-config", "--strict", "--with-local-phoenix"])

    assert exit_code == 0
    assert call_order == [
        "ensure_local_redis",
        "ensure_local_phoenix",
        "ensure_local_gateway",
        "run_preflight",
    ]
    assert stop_calls == ["stopped"]


def test_strict_check_config_starts_and_stops_gateway_without_phoenix(monkeypatch, tmp_path) -> None:
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    call_order: list[str] = []
    stop_calls: list[str] = []
    phoenix_calls: list[object] = []

    class FakeGatewayProcess:
        def stop(self):
            stop_calls.append("stopped")

    monkeypatch.setattr(
        acp_main,
        "ensure_local_redis",
        lambda *a, **k: call_order.append("ensure_local_redis"),
    )
    monkeypatch.setattr(
        acp_main,
        "ensure_local_phoenix",
        lambda **k: phoenix_calls.append(k) or "http://127.0.0.1:6006/v1/traces",
    )
    monkeypatch.setattr(
        acp_main,
        "ensure_local_gateway",
        lambda **k: call_order.append("ensure_local_gateway") or FakeGatewayProcess(),
    )
    monkeypatch.setattr(
        acp_main,
        "run_preflight",
        lambda environ, **k: call_order.append("run_preflight"),
    )
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path), "--check-config", "--strict"])

    assert exit_code == 0
    assert phoenix_calls == []
    assert call_order == ["ensure_local_redis", "ensure_local_gateway", "run_preflight"]
    assert stop_calls == ["stopped"]


_APPROVAL_SERVICE = "optimus-cost-agent-approvals"


def _oserror_win6() -> OSError:
    exc = OSError(6, "injected probe failure")
    exc.winerror = 6
    return exc


def _git_probe_stdout(workspace: Path) -> str:
    return f"{workspace.resolve()}\n{(workspace / '.git').resolve()}\n"


def _wrap_git_context_run(
    monkeypatch,
    workspace: Path,
    *,
    failures: list[BaseException],
) -> list[int]:
    """Drive the real Git retry loop with an injected subprocess runner."""
    from optimus.acp import trusted_paths

    (workspace / ".git").mkdir(exist_ok=True)
    monkeypatch.setattr(trusted_paths.shutil, "which", lambda _name: "git")
    attempts: list[int] = []
    pending = list(failures)
    real_resolve = trusted_paths.resolve_git_context

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        attempts.append(len(attempts) + 1)
        if pending:
            raise pending.pop(0)
        return subprocess.CompletedProcess(argv, 0, stdout=_git_probe_stdout(workspace), stderr="")

    def wrapped(workspace_root, **kwargs):
        kwargs.setdefault("run", run)
        kwargs.setdefault("sleeper", lambda _seconds: None)
        return real_resolve(workspace_root, **kwargs)

    monkeypatch.setattr(trusted_paths, "resolve_git_context", wrapped)
    return attempts


def _side_effect_sinks(monkeypatch) -> dict[str, list[object]]:
    sinks = {"redis": [], "gateway": [], "server": []}
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: sinks["redis"].append((a, k)))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: sinks["gateway"].append(k) or None)
    monkeypatch.setattr(acp_main, "build_configured_server", lambda **k: sinks["server"].append(k) or None)
    return sinks


def test_preserve_approval_when_identity_unavailable_at_final_revalidation(monkeypatch, tmp_path, capsys) -> None:
    """P11-FU-29: uncertainty at final revalidation stops launch but must not
    invalidate the durable record or surface as NO_APPROVAL."""
    from optimus.acp import trusted_paths
    from optimus.acp.trusted_paths import GitContextDisposition, GitContextResult, ProbeDiagnostic

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    assert original_record_bytes is not None

    original_append_audit = acp_main.append_launch_audit_event

    def unavailable_after_audit(*args, **kwargs):
        result = original_append_audit(*args, **kwargs)

        def unavailable(_workspace, **_kwargs):
            return GitContextResult(
                disposition=GitContextDisposition.UNAVAILABLE,
                repository_root=None,
                git_common_dir=None,
                diagnostics=(
                    ProbeDiagnostic(
                        phase="revalidate_identity",
                        probe="rev-parse",
                        attempt=3,
                        classification="transient",
                        disposition="retry_exhausted",
                        exception_type="OSError",
                        errno=None,
                        winerror=6,
                        return_code=None,
                        duration_ms=1,
                    ),
                ),
            )

        monkeypatch.setattr(trusted_paths, "resolve_git_context", unavailable)
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", unavailable_after_audit)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    assert "WORKSPACE_IDENTITY_UNAVAILABLE" in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert "no launch approval found" not in captured.err
    assert "re-approve" not in captured.err
    assert "retry" in captured.err.lower()
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_identity_unavailable_at_initial_resolution_never_constructs_store(monkeypatch, tmp_path, capsys) -> None:
    """Initial unavailability must not consult the store or create audit/debug files."""
    from optimus.acp import trusted_paths
    from optimus.acp.trusted_paths import GitContextDisposition, GitContextResult

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".git").mkdir()
    env = _base_env()
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def unavailable(_workspace, **_kwargs):
        return GitContextResult(
            disposition=GitContextDisposition.UNAVAILABLE,
            repository_root=None,
            git_common_dir=None,
            diagnostics=(),
        )

    monkeypatch.setattr(trusted_paths, "resolve_git_context", unavailable)
    monkeypatch.setattr(trusted_paths.shutil, "which", lambda _name: "git")

    constructed: list[str] = []
    original_store = acp_main.KeyringApprovalStore

    class TrackingStore(original_store):
        def __init__(self, *args, **kwargs):
            constructed.append("constructed")
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(acp_main, "KeyringApprovalStore", TrackingStore)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert constructed == []
    assert "WORKSPACE_IDENTITY_UNAVAILABLE" in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert "re-approve" not in captured.err
    assert list(workspace.rglob("launch-audit.ndjson")) == []
    assert list(workspace.rglob("debug-acp.ndjson")) == []
    assert not (workspace / ".optimus").exists()
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_fu29_transient_git_fault_preserves_digest_and_authorization(monkeypatch, tmp_path) -> None:
    """One WinError 6 then success must match the no-fault digest and authorize."""
    from optimus.acp.trusted_paths import resolve_workspace_identity

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    _wrap_git_context_run(monkeypatch, workspace, failures=[])
    no_fault_digest = resolve_workspace_identity(workspace).digest

    attempts = _wrap_git_context_run(monkeypatch, workspace, failures=[_oserror_win6()])
    one_fault_digest = resolve_workspace_identity(workspace).digest
    assert one_fault_digest == no_fault_digest
    assert attempts == [1, 2]

    fake_keyring = FakeKeyring()
    authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _wrap_git_context_run(monkeypatch, workspace, failures=[_oserror_win6()])
    _patch_common(monkeypatch)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: None)

    assert acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)]) == 0


def test_fu29_exhausted_git_fault_is_unavailable_without_no_approval(monkeypatch, tmp_path, capsys) -> None:
    """Three WinError 6 failures must not look up a fallback digest or print NO_APPROVAL.

    Rerunning the unrelated P11-FU-5 DuplicateHandle hygiene flake is not
    evidence for this property.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    _wrap_git_context_run(monkeypatch, workspace, failures=[])
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    assert original_record_bytes is not None

    lookups: list[str] = []
    original_get = fake_keyring.get_password

    def tracking_get(service: str, key: str) -> str | None:
        lookups.append(key)
        return original_get(service, key)

    fake_keyring.get_password = tracking_get  # type: ignore[method-assign]
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    attempts = _wrap_git_context_run(
        monkeypatch,
        workspace,
        failures=[_oserror_win6(), _oserror_win6(), _oserror_win6()],
    )
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])
    captured = capsys.readouterr()
    launch_lookups = list(lookups)

    assert exit_code == 2
    assert attempts == [1, 2, 3]
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    assert not any(key.startswith("durable:") for key in launch_lookups)
    assert "WORKSPACE_IDENTITY_UNAVAILABLE" in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert "no launch approval found" not in captured.err
    assert "re-approve" not in captured.err
    assert "retry" in captured.err.lower()
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_remediation_matrix_workspace_not_found_does_not_recommend_reapproval(monkeypatch, tmp_path, capsys) -> None:
    missing = tmp_path / "missing-workspace"
    monkeypatch.setattr(acp_main, "keyring", FakeKeyring())
    for name, value in _base_env().items():
        monkeypatch.setenv(name, value)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(missing)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "WORKSPACE_NOT_FOUND" in captured.err
    assert "re-approve" not in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert "raw git stderr" not in captured.err
    assert sinks["redis"] == []


def test_remediation_matrix_stable_identity_mismatch_recommends_reapproval(monkeypatch, tmp_path, capsys) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    _authorize(monkeypatch, workspace, env)
    original_append_audit = acp_main.append_launch_audit_event

    def relocating_append_audit(*args, **kwargs):
        result = original_append_audit(*args, **kwargs)
        # rmdir+mkdir at the same path can reuse the inode on some filesystems
        # (observed on WSL /tmp). Rename a sibling directory so device/inode
        # in the v3 digest actually change.
        replacement = workspace.parent / "replacement-inode"
        replacement.mkdir()
        shutil.rmtree(workspace)
        replacement.rename(workspace)
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", relocating_append_audit)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "WORKSPACE_IDENTITY_CHANGED" in captured.err
    assert "stable_identity_mismatch" in captured.err
    assert "re-approve" in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_remediation_matrix_topology_mismatch_recommends_reapproval(monkeypatch, tmp_path, capsys) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    _authorize(monkeypatch, workspace, env)
    original_append_audit = acp_main.append_launch_audit_event

    def add_included_entry(*args, **kwargs):
        result = original_append_audit(*args, **kwargs)
        (workspace / "added-after-authorization").write_text("x", encoding="utf-8")
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", add_included_entry)
    sinks = _side_effect_sinks(monkeypatch)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "WORKSPACE_IDENTITY_CHANGED" in captured.err
    assert "root_topology_mismatch" in captured.err
    assert "re-approve" in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_remediation_matrix_permanent_unavailable_recommends_repair(monkeypatch, tmp_path, capsys) -> None:
    from optimus.acp import trusted_paths
    from optimus.acp.trusted_paths import GitContextDisposition, GitContextResult, ProbeDiagnostic

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def permanent(_workspace, **_kwargs):
        return GitContextResult(
            disposition=GitContextDisposition.UNAVAILABLE,
            repository_root=None,
            git_common_dir=None,
            diagnostics=(
                ProbeDiagnostic(
                    phase="initial_identity",
                    probe="rev-parse",
                    attempt=1,
                    classification="permanent",
                    disposition="unavailable",
                    exception_type="OSError",
                    errno=13,
                    winerror=None,
                    return_code=None,
                    duration_ms=1,
                ),
            ),
        )

    monkeypatch.setattr(trusted_paths, "resolve_git_context", permanent)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    assert "WORKSPACE_IDENTITY_UNAVAILABLE" in captured.err
    assert "repair" in captured.err.lower()
    assert "re-approve" not in captured.err
    assert "NO_APPROVAL" not in captured.err
    assert "fatal:" not in captured.err
    assert sinks["redis"] == []


def test_remediation_matrix_genuine_missing_approval_recommends_reapproval(monkeypatch, tmp_path, capsys) -> None:
    env = _base_env()
    monkeypatch.setattr(acp_main, "keyring", FakeKeyring())
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert "NO_APPROVAL" in captured.err or "no launch approval found" in captured.err
    assert "approve" in captured.err.lower()
    assert "WORKSPACE_IDENTITY_UNAVAILABLE" not in captured.err
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def _seed_legacy_v1_approval(workspace: Path, env: dict[str, str], fake_keyring: FakeKeyring):
    """Author only a schema-v1 durable record (legacy promotion is retired, #433 R1: launch refuses it)."""
    from dataclasses import replace
    from datetime import datetime, timezone

    from optimus.acp.launch_approvals import (
        LAUNCH_POLICY_COMPATIBILITY,
        ApprovalRecord,
        KeyringApprovalStore,
        compute_record_hmac,
        compute_security_snapshot_digest,
        serialize_approval_record,
    )
    from optimus.acp.launch_gate import resolve_launch_candidate
    from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
    from optimus.acp.operator_paths import bootstrap_workspace_runtime_root, resolve_authorized_operator_paths
    from optimus.acp.trusted_paths import resolve_workspace_security_state

    snapshot = LaunchEnvironmentSnapshot.capture(env)
    paths = resolve_authorized_operator_paths(
        workspace_root=workspace,
        snapshot_values=snapshot.values,
        platform_name=sys.platform,
    )
    bootstrap_workspace_runtime_root(paths)
    state = resolve_workspace_security_state(workspace)
    store = KeyringApprovalStore(
        keyring_backend=fake_keyring,
        # Outside the workspace, like production's approval runtime root: the store's lock directory created inside
        # it would change the workspace root's ctime, which the legacy v2 digest hashes (#433, Linux CI).
        runtime_root=workspace.parent / "approval-runtime",
    )
    candidate = resolve_launch_candidate(
        snapshot=snapshot,
        workspace_state=state,
        operator_paths=paths,
        hmac_key=store.hmac_key,
    )
    legacy_snapshot = compute_security_snapshot_digest(
        security_literals=candidate.security_literals,
        secret_fingerprints=candidate.secret_fingerprints,
        workspace_digest=state.legacy_v2_digest,
        registry_version=candidate.registry_version,
    )
    unsigned = ApprovalRecord(
        schema_version=1,
        policy_compatibility=LAUNCH_POLICY_COMPATIBILITY,
        approval_id="appr_legacy_audit",
        mode="durable",
        identity_format_version=2,
        workspace_digest=state.legacy_v2_digest,
        created_at=datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc),
        expires_at=None,
        creator_identity="audit@test",
        ceremony_cli_version="test",
        security_literals=dict(candidate.security_literals),
        secret_fingerprints=dict(candidate.secret_fingerprints),
        monotonic_grants=dict(candidate.monotonic_grants),
        model_observation=candidate.model_observation,
        registry_version=candidate.registry_version,
        security_snapshot_digest=legacy_snapshot,
        consumed=False,
        record_hmac="",
    )
    legacy = replace(unsigned, record_hmac=compute_record_hmac(unsigned, hmac_key=store.hmac_key))
    fake_keyring.set_password(
        _APPROVAL_SERVICE,
        f"durable:{state.legacy_v2_digest}",
        serialize_approval_record(legacy),
    )
    assert resolve_workspace_security_state(workspace).legacy_v2_digest == state.legacy_v2_digest, (
        "seeding changed the workspace's legacy v2 digest (its root ctime), so launch cannot find the record"
    )
    return candidate, store


def _seed_migrated_approval(workspace: Path, env: dict[str, str], fake_keyring: FakeKeyring) -> None:
    """Beside the legacy record, the v3 record an earlier build's promotion wrote: it carries provenance."""
    from dataclasses import replace

    from optimus.acp.launch_approvals import ApprovalMigrationProvenance, build_approval_record, compute_record_hmac
    from optimus.acp.trusted_paths import resolve_workspace_security_state

    candidate, store = _seed_legacy_v1_approval(workspace, env, fake_keyring)
    state = resolve_workspace_security_state(workspace)
    record = build_approval_record(
        mode="durable",
        workspace_identity=candidate.workspace_identity,
        security_literals=candidate.security_literals,
        secret_fingerprints=candidate.secret_fingerprints,
        monotonic_grants=candidate.monotonic_grants,
        model_observation=candidate.model_observation,
        hmac_key=store.hmac_key,
    )
    record = replace(
        record,
        migration_provenance=ApprovalMigrationProvenance(
            disposition="legacy_v2_to_v3",
            source_identity_format_version=2,
            source_workspace_digest=state.legacy_v2_digest,
            inherited_trust="pre_migration_assurance_not_upgraded",
        ),
    )
    store.write_durable(replace(record, record_hmac=compute_record_hmac(record, hmac_key=store.hmac_key)))


def _read_audit_events(workspace: Path) -> list[dict[str, object]]:
    audit_path = workspace / ".optimus" / "launch-audit.ndjson"
    if not audit_path.is_file():
        return []
    return [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_migrated_authorization_appends_migration_event_before_authorization(monkeypatch, tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    _seed_migrated_approval(workspace, env, fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    call_order: list[str] = []
    original_append = acp_main.append_launch_audit_event
    original_revalidate = acp_main.revalidate_workspace_security_state

    def tracking_append(*args, **kwargs):
        call_order.append("append_launch_audit_event")
        return original_append(*args, **kwargs)

    def tracking_revalidate(*args, **kwargs):
        call_order.append("revalidate_workspace_security_state")
        return original_revalidate(*args, **kwargs)

    monkeypatch.setattr(acp_main, "append_launch_audit_event", tracking_append)
    monkeypatch.setattr(acp_main, "revalidate_workspace_security_state", tracking_revalidate)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: call_order.append("ensure_local_redis"))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: call_order.append("ensure_local_gateway") or None)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--workspace-root", str(workspace)])

    assert exit_code == 0
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["approval_migration", "authorization"]
    assert events[0]["approval_migration_disposition"] == "legacy_v2_to_v3"
    assert events[0]["inherited_trust"] == "pre_migration_assurance_not_upgraded"
    assert events[1]["event_type"] == "authorization"
    assert events[1]["approval_migration_disposition"] == "none"
    assert call_order.count("append_launch_audit_event") == 2
    assert call_order.index("append_launch_audit_event") < call_order.index("revalidate_workspace_security_state")
    assert call_order.index("revalidate_workspace_security_state") < call_order.index("ensure_local_redis")
    assert call_order.index("ensure_local_redis") < call_order.index("ensure_local_gateway")


def test_a_legacy_only_approval_is_refused_before_audit_and_startup(monkeypatch, tmp_path, capsys) -> None:
    """#433 R1: legacy promotion is retired; a legacy-only workspace is refused with NO_APPROVAL."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    _seed_legacy_v1_approval(workspace, env, fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    started: list[str] = []
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: started.append("redis"))
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: started.append("gateway") or None)
    _patch_common(monkeypatch)

    assert acp_main.main(["--workspace-root", str(workspace)]) != 0
    captured = capsys.readouterr()
    assert "no launch approval found" in captured.err and "approve --mode durable" in captured.err
    assert _read_audit_events(workspace) == []  # neither a migration nor an authorization event
    assert started == []


def test_fresh_v3_authorization_emits_no_migration_event(monkeypatch, tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    _authorize(monkeypatch, workspace, env)
    _patch_common(monkeypatch)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **k: None)

    assert acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)]) == 0
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["authorization"]
    assert events[0]["approval_migration_disposition"] == "none"
    assert "legacy_v2_to_v3" not in json.dumps(events)


def test_revalidation_failure_appends_identity_disposition_event_without_mutating_approval(monkeypatch, tmp_path, capsys) -> None:
    from optimus.acp import trusted_paths
    from optimus.acp.trusted_paths import GitContextDisposition, GitContextResult, ProbeDiagnostic

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    original_append = acp_main.append_launch_audit_event

    def unavailable_after_audit(*args, **kwargs):
        result = original_append(*args, **kwargs)

        def unavailable(_workspace, **_kwargs):
            return GitContextResult(
                disposition=GitContextDisposition.UNAVAILABLE,
                repository_root=None,
                git_common_dir=None,
                diagnostics=(
                    ProbeDiagnostic(
                        phase="revalidate_identity",
                        probe="rev-parse",
                        attempt=3,
                        classification="transient",
                        disposition="retry_exhausted",
                        exception_type="OSError",
                        errno=None,
                        winerror=6,
                        return_code=None,
                        duration_ms=1,
                    ),
                ),
            )

        monkeypatch.setattr(trusted_paths, "resolve_git_context", unavailable)
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", unavailable_after_audit)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["authorization", "workspace_revalidation_failure"]
    failure = events[1]
    assert failure["workspace_identity_disposition"] == "unavailable_retry_exhausted"
    assert failure["final_reason_code"] == "WORKSPACE_IDENTITY_UNAVAILABLE"
    assert failure["workspace_identity_attempts"][0]["winerror"] == 6
    assert failure["workspace_identity_attempts"][0]["disposition"] == "retry_exhausted"
    assert "NO_APPROVAL" not in captured.err
    assert "re-approve" not in captured.err
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_revalidation_stable_identity_mismatch_records_typed_identity_disposition(monkeypatch, tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    original_append = acp_main.append_launch_audit_event

    def add_git_after_audit(*args, **kwargs):
        result = original_append(*args, **kwargs)
        subprocess.run(
            ["git", "init"],
            cwd=workspace,
            check=True,
            capture_output=True,
            text=True,
        )
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", add_git_after_audit)
    sinks = _side_effect_sinks(monkeypatch)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])

    assert exit_code == 2
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["authorization", "workspace_revalidation_failure"]
    assert events[1]["workspace_identity_disposition"] == "stable_identity_mismatch"
    assert events[1]["final_reason_code"] == "WORKSPACE_IDENTITY_CHANGED"
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_revalidation_root_topology_mismatch_records_typed_identity_disposition(monkeypatch, tmp_path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    original_append = acp_main.append_launch_audit_event

    def add_included_entry(*args, **kwargs):
        result = original_append(*args, **kwargs)
        (workspace / "added-after-authorization").write_text("x", encoding="utf-8")
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", add_included_entry)
    sinks = _side_effect_sinks(monkeypatch)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])

    assert exit_code == 2
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["authorization", "workspace_revalidation_failure"]
    assert events[1]["workspace_identity_disposition"] == "root_topology_mismatch"
    assert events[1]["final_reason_code"] == "WORKSPACE_IDENTITY_CHANGED"
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


def test_revalidation_permanent_unavailable_records_typed_identity_disposition(monkeypatch, tmp_path) -> None:
    from optimus.acp import trusted_paths
    from optimus.acp.trusted_paths import GitContextDisposition, GitContextResult, ProbeDiagnostic

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    original_append = acp_main.append_launch_audit_event

    def unavailable_after_audit(*args, **kwargs):
        result = original_append(*args, **kwargs)

        def permanent(_workspace, **_kwargs):
            return GitContextResult(
                disposition=GitContextDisposition.UNAVAILABLE,
                repository_root=None,
                git_common_dir=None,
                diagnostics=(
                    ProbeDiagnostic(
                        phase="revalidate_identity",
                        probe="rev-parse",
                        attempt=1,
                        classification="permanent",
                        disposition="unavailable",
                        exception_type="OSError",
                        errno=13,
                        winerror=None,
                        return_code=None,
                        duration_ms=1,
                    ),
                ),
            )

        monkeypatch.setattr(trusted_paths, "resolve_git_context", permanent)
        return result

    monkeypatch.setattr(acp_main, "append_launch_audit_event", unavailable_after_audit)
    sinks = _side_effect_sinks(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])

    assert exit_code == 2
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["authorization", "workspace_revalidation_failure"]
    assert events[1]["workspace_identity_disposition"] == "unavailable_permanent"
    assert events[1]["final_reason_code"] == "WORKSPACE_IDENTITY_UNAVAILABLE"
    assert sinks["redis"] == []


def test_revalidation_failure_audit_append_unavailable_still_stops_startup(monkeypatch, tmp_path, capsys) -> None:
    from optimus.acp.launch_audit import LaunchAuditError

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    candidate = authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    durable_key = f"durable:{candidate.workspace_identity.digest}"
    original_record_bytes = fake_keyring.get_password(_APPROVAL_SERVICE, durable_key)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    original_append = acp_main.append_launch_audit_event
    append_calls = {"count": 0}

    def fail_on_second(*args, **kwargs):
        append_calls["count"] += 1
        if append_calls["count"] == 1:
            result = original_append(*args, **kwargs)
            (workspace / "added-after-authorization").write_text("x", encoding="utf-8")
            return result
        raise LaunchAuditError(code="AUDIT_APPEND_FAILED", detail="disk full")

    monkeypatch.setattr(acp_main, "append_launch_audit_event", fail_on_second)
    sinks = _side_effect_sinks(monkeypatch)
    _patch_common(monkeypatch)

    exit_code = acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert append_calls["count"] == 2
    assert "AUDIT_APPEND_FAILED" in captured.err
    assert fake_keyring.get_password(_APPROVAL_SERVICE, durable_key) == original_record_bytes
    events = _read_audit_events(workspace)
    assert [event["event_type"] for event in events] == ["authorization"]
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


# --- seam 3: the entrypoint supplies a captured system view, never the agent environ ---


class _SeamThreeServer:
    def serve_ndjson(self, *_a, **_k):
        async def _noop() -> None:
            return None

        return _noop()


class _SeamThreeGatewayProcess:
    def stop(self) -> None:
        return None


def test_main_supplies_a_captured_system_view_and_not_the_agent_environ(monkeypatch, tmp_path):
    """Link 1 of the seam-3 wiring: does STARTUP supply the right view?

    The bootstrap-level test proves bootstrap honours the argument it is given. It
    cannot prove main() gives it the right one -- and that was exactly the defect:
    a view derived from `agent_environ`, the registry projection, has already lost
    PATH/PATHEXT/SystemRoot and carries only the Gateway credential.

    This fails if the entrypoint omits the argument, if it derives the view from
    `agent_environ` (an empty view, so the PATH assertion goes red), and if the
    view were a live read of os.environ: ambient PATH is changed after capture in
    the gateway callback, before the factory's arguments are constructed.
    """
    env = _base_env()
    env["PATH"] = "/captured/bin"
    env["PATHEXT"] = ".EXE"
    env["SYSTEMROOT"] = r"C:\Windows"
    _authorize(monkeypatch, tmp_path, env)
    monkeypatch.delenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", raising=False)

    captured: dict[str, object] = {}

    def _factory(**kwargs):
        captured.update(kwargs)
        return _SeamThreeServer()

    def _gateway(**_k):
        # Runs after the snapshot is captured and BEFORE build_configured_server's
        # arguments are constructed. Mutating ambient inside the receiving factory
        # would be too late to catch a live os.environ read.
        monkeypatch.setenv("PATH", "/ambient/changed/after/capture")
        monkeypatch.setenv("PATHEXT", ".CMD")
        # A live read of the flag after capture would flip this to True; the
        # captured snapshot has it unset, so the bound value must stay False.
        monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", "1")
        return _SeamThreeGatewayProcess()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", _gateway)
    _patch_common(monkeypatch, server_factory=_factory)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert set(captured) == {
        "environ",
        "workspace_root",
        "model",
        "system_environ",
        "ephemeral_hmac",
        "durable_capture",
        "memory_notice",
        "dependency_binding",
        "native_environ",
    }, sorted(captured)
    assert captured["dependency_binding"] == "dependency.disabled"  # no dependency policy in this environment
    view = captured["system_environ"]
    assert view.get("PATH") == "/captured/bin", "must derive from the snapshot, not from agent_environ or os.environ"
    assert view.get("PATHEXT") == ".EXE"
    assert view.get("SYSTEMROOT") == r"C:\Windows"
    assert "OPTIMUS_API_KEY" not in view, "the Gateway credential must not cross in the system view"
    assert "test-key" not in repr(view)
    native = captured["native_environ"]  # what a build tool is found by (Plan 12.18 Task 7)
    assert native.get("PATH") == "/captured/bin" and "OPTIMUS_API_KEY" not in native and "test-key" not in repr(native)
    assert captured["environ"] is not view, "agent environ and system view must remain separate objects"
    assert captured["environ"]["OPTIMUS_API_KEY"] == "test-key", "the agent child keeps its own credential"  # pragma: allowlist secret
    assert captured["ephemeral_hmac"] is False


def test_main_cannot_inherit_the_ephemeral_hmac_flag_through_the_launch_gate(monkeypatch, tmp_path, capsys):
    """Existing launch policy, pinned so seam 3's explicit boolean is understood
    correctly: OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC is INTERNAL_ONLY / reject_inherited,
    so a real launch that carries a value whose STRIPPED form is non-empty stops at
    the gate before any side effect. The gate does not reject a whitespace-only
    value, and the preserved truthiness rule treats any non-empty string as True,
    so through optimus-agent the flag arrives as False for unset/empty input and
    as True for whitespace-only input (see the parametrized test below)."""
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", "1")
    sinks = _side_effect_sinks(monkeypatch)
    _patch_common(monkeypatch, server_factory=lambda **k: sinks["server"].append(k) or _SeamThreeServer())

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 2
    assert "INTERNAL_ONLY_INHERITED" in capsys.readouterr().err
    assert sinks["redis"] == []
    assert sinks["gateway"] == []
    assert sinks["server"] == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("", False), ("   ", True)],
    ids=["unset", "empty", "whitespace-only-passes-the-gate-and-binds-True"],
)
def test_main_binds_the_ephemeral_hmac_flag_from_the_snapshot_through_the_real_entrypoint(monkeypatch, tmp_path, value, expected):
    """Seam 3 R2 (reporting correction): the real entry point with the existing
    authorization fixtures. Unset and empty bind False; whitespace-only passes the
    launch gate and binds True under the preserved truthiness rule. In every case
    a LATER ambient mutation to "1" (after capture, before the factory's arguments
    are built) must not change the bound value. Keyring access stays on the fake
    backend installed by _authorize; the fake factory never builds the MCP runtime."""
    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    if value is None:
        monkeypatch.delenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", raising=False)
    else:
        monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", value)

    captured: dict[str, object] = {}

    def _factory(**kwargs):
        captured.update(kwargs)
        return _SeamThreeServer()

    def _gateway(**_k):
        monkeypatch.setenv("OPTIMUS_CLIENT_MCP_EPHEMERAL_HMAC", "1")
        return _SeamThreeGatewayProcess()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", _gateway)
    _patch_common(monkeypatch, server_factory=_factory)

    exit_code = acp_main.main(["--workspace-root", str(tmp_path)])

    assert exit_code == 0
    assert captured, "the server factory must have been reached"
    assert captured["ephemeral_hmac"] is expected


def test_main_preserves_an_explicitly_empty_pathext_and_keeps_an_absent_one_absent(monkeypatch, tmp_path):
    """Seam 3 R1 at the entry boundary: an explicitly empty PATHEXT in the launch
    snapshot must reach bootstrap as "" (bare-name-only resolution), a missing one
    must stay missing, and ambient PATHEXT set after capture must fill neither."""
    env = _base_env()
    env["PATH"] = "/captured/bin"
    _authorize(monkeypatch, tmp_path, env)

    captured: dict[str, object] = {}

    def _factory(**kwargs):
        captured.update(kwargs)
        return _SeamThreeServer()

    def _gateway(**_k):
        monkeypatch.setenv("PATHEXT", ".CMD")
        return _SeamThreeGatewayProcess()

    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *a, **k: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", _gateway)
    _patch_common(monkeypatch, server_factory=_factory)

    # The real snapshot also carries the host's own system names (SystemRoot,
    # COMSPEC, ... on Windows), so assert the two keys under test, not the whole view.
    monkeypatch.setenv("PATHEXT", "")
    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0
    assert captured["system_environ"]["PATH"] == "/captured/bin"
    assert captured["system_environ"]["PATHEXT"] == ""

    captured.clear()
    monkeypatch.delenv("PATHEXT", raising=False)
    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0
    assert captured["system_environ"]["PATH"] == "/captured/bin"
    assert "PATHEXT" not in captured["system_environ"]


# --- #433: approval-store keyring failures at the launch entry point are typed refusals ---------------------------


class _UnreadableKeyring(FakeKeyring):
    def get_password(self, service: str, key: str) -> str | None:
        raise RuntimeError("backend message quoting a stored value")


def test_a_keyring_failure_building_the_approval_store_is_a_typed_refusal(monkeypatch, tmp_path, capsys) -> None:
    monkeypatch.setattr(acp_main, "keyring", _UnreadableKeyring())
    for name, value in _base_env().items():
        monkeypatch.setenv(name, value)

    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 2

    err = capsys.readouterr().err
    assert "optimus-agent: APPROVAL_STORE_READ_FAILED: keyring backend RuntimeError" in err
    assert "backend message" not in err and "Traceback" not in err
    assert not (tmp_path / ".optimus").exists()


def test_a_keyring_failure_building_the_server_store_is_a_typed_refusal(monkeypatch, tmp_path, capsys) -> None:
    from optimus.acp.launch_approvals import ApprovalError

    env = _base_env()
    _authorize(monkeypatch, tmp_path, env)
    monkeypatch.setattr(acp_main, "ensure_local_redis", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(acp_main, "ensure_local_gateway", lambda **_kwargs: None)

    def _store_fails(**_kwargs):
        raise ApprovalError(code="APPROVAL_STORE_READ_FAILED", detail="keyring backend RuntimeError")

    _patch_common(monkeypatch, server_factory=_store_fails)

    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "optimus-agent: APPROVAL_STORE_READ_FAILED: keyring backend RuntimeError" in err and "Traceback" not in err


def test_existing_torn_audit_reports_offline_recovery_and_blocks_startup(monkeypatch, tmp_path, capsys) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = _base_env()
    fake_keyring = FakeKeyring()
    authorize_workspace_for_test(env=env, workspace_root=workspace, fake_keyring=fake_keyring)
    monkeypatch.setattr(acp_main, "keyring", fake_keyring)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    audit = workspace / ".optimus" / "launch-audit.ndjson"
    torn = b'{"launch_session_id":"synthetic-private-value"}'
    audit.write_bytes(torn)
    sinks = _side_effect_sinks(monkeypatch)
    _patch_common(monkeypatch)

    assert acp_main.main(["--no-auto-start", "--workspace-root", str(workspace)]) == 2
    stderr = capsys.readouterr().err
    assert "AUDIT_TAIL_INCOMPLETE" in stderr
    assert "operator authorize offline launch-audit recovery" in stderr
    assert "synthetic-private-value" not in stderr
    assert audit.read_bytes() == torn
    assert not sinks["redis"] and not sinks["gateway"] and not sinks["server"]
