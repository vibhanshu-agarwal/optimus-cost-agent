from __future__ import annotations

from decimal import Decimal
from http.client import RemoteDisconnected
from unittest.mock import create_autospec

import pytest
import redis.asyncio as aioredis

from optimus.acp.preflight import PreflightFailure, collect_preflight_checks, run_preflight
from optimus.gateway.client import GatewayClient
from optimus.gateway.errors import GatewayHttpError, GatewayResponseError
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.redis.runtime import RedisRuntime


class FakeAsyncRedisClient:
    def __init__(self, *, ping_error: Exception | None = None, timeseries: bool = True) -> None:
        self.ping_error = ping_error
        self.timeseries = timeseries
        self.deleted: list[str] = []
        self.checked = create_autospec(aioredis.Redis, instance=True, spec_set=True)
        for name in ("ping", "execute_command", "delete", "aclose"):
            getattr(self.checked, name).side_effect = getattr(self, name)

    async def ping(self):
        if self.ping_error is not None:
            raise self.ping_error
        return True

    async def execute_command(self, command: str, *args):
        if command == "TS.ADD" and not self.timeseries:
            raise RuntimeError("unknown command TS.ADD")
        return 1

    async def delete(self, key: str):
        self.deleted.append(key)
        return 1

    async def aclose(self):
        return None


class FakeRedisRuntime:
    def __init__(self, client: FakeAsyncRedisClient, *, close_error: BaseException | None = None) -> None:
        self.client = client
        self.closed = 0
        self.submissions = 0
        self.close_error = close_error
        self.checked = create_autospec(RedisRuntime, instance=True, spec_set=True)
        self.checked.required_client = client.checked
        for name in ("ping", "run_sync", "close"):
            getattr(self.checked, name).side_effect = getattr(self, name)

    @property
    def required_client(self):
        return self.client

    def ping(self) -> None:
        if self.client.ping_error is not None:
            raise ConnectionError(str(self.client.ping_error))

    def run_sync(self, operation, *, timeout=None):
        import asyncio

        self.submissions += 1
        return asyncio.run(operation())

    def close(self, *, timeout=None):
        self.closed += 1
        if self.close_error is not None:
            raise self.close_error
        return None


def _patch_runtime(monkeypatch, client: FakeAsyncRedisClient, **kwargs) -> FakeRedisRuntime:
    runtime = FakeRedisRuntime(client, **kwargs)
    monkeypatch.setattr("optimus.acp.preflight.RedisRuntime.from_url", create_autospec(RedisRuntime.from_url, return_value=runtime.checked))
    return runtime


def test_preflight_requires_gateway_credentials():
    with pytest.raises(PreflightFailure) as exc_info:
        run_preflight({"OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0"})

    assert exc_info.value.exit_code == 2
    assert "OPTIMUS_GATEWAY_URL" in exc_info.value.user_message


def test_preflight_requires_redis_url(monkeypatch):
    _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    with pytest.raises(PreflightFailure, match="OPTIMUS_REDIS_URL"):
        run_preflight(
            {"OPTIMUS_GATEWAY_URL": "https://gateway.optimus.ai", "OPTIMUS_API_KEY": "opt-test"}
        )  # pragma: allowlist secret - synthetic test fixture, not a real credential


def test_preflight_rejects_password_redis_url():
    with pytest.raises(PreflightFailure, match="must not contain username or password"):
        run_preflight(
            {
                "OPTIMUS_GATEWAY_URL": "https://gateway.optimus.ai",
                "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
                "OPTIMUS_REDIS_URL": "redis://user:secret@127.0.0.1:6379/0",  # pragma: allowlist secret - synthetic test fixture, not a real credential
            }
        )


def test_preflight_reports_unreachable_redis(monkeypatch):
    _patch_runtime(monkeypatch, FakeAsyncRedisClient(ping_error=ConnectionError("down")))
    with pytest.raises(PreflightFailure, match="Redis is not reachable"):
        run_preflight(
            {
                "OPTIMUS_GATEWAY_URL": "https://gateway.optimus.ai",
                "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
                "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
            }
        )


def test_preflight_requires_timeseries_when_requested(monkeypatch):
    _patch_runtime(monkeypatch, FakeAsyncRedisClient(timeseries=False))
    with pytest.raises(PreflightFailure, match="TimeSeries"):
        run_preflight(
            {
                "OPTIMUS_GATEWAY_URL": "https://gateway.optimus.ai",
                "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
                "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
            },
            require_timeseries=True,
        )


def test_preflight_strict_gateway_probe_uses_configured_agent_model(monkeypatch):
    _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    captured: dict[str, str] = {}

    class FakeGatewayClient:
        def __init__(self, *, settings):
            self.settings = settings

        def create_response(self, *, model: str, input_text: str, metadata=None, route_binding=None):
            captured["model"] = model
            return GatewayResponse(
                output_text="preflight ok",
                raw={},
                gateway_usage=GatewayUsage(
                    gateway_request_id="gw-preflight",
                    provider="offline",
                    billing_units=0,
                    cost_usd=Decimal("0"),
                ),
            )

    checked_factory = create_autospec(GatewayClient, spec_set=True)

    def build_client(*args, **kwargs):
        script = FakeGatewayClient(*args, **kwargs)
        checked = create_autospec(GatewayClient, instance=True, spec_set=True)
        checked.create_response.side_effect = script.create_response
        return checked

    checked_factory.side_effect = build_client
    monkeypatch.setattr("optimus.gateway.client.GatewayClient", checked_factory)

    run_preflight(
        {
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
            "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
            "OPTIMUS_PRODUCTION_MODE": "false",
            "OPTIMUS_AGENT_MODEL": "anthropic/claude-haiku-5.5",
        },
        strict=True,
    )

    assert captured["model"] == "anthropic/claude-haiku-5.5"


def test_preflight_strict_gateway_probe_reports_rejected_request_for_http_4xx(monkeypatch):
    _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    from optimus.gateway.errors import GatewayHttpError

    class FakeGatewayClient:
        def __init__(self, *, settings):
            self.settings = settings

        def create_response(self, *, model: str, input_text: str, metadata=None, route_binding=None):
            raise GatewayHttpError(400, "unsupported gateway model: glm-5.2")

    checked_factory = create_autospec(GatewayClient, spec_set=True)

    def build_client(*args, **kwargs):
        script = FakeGatewayClient(*args, **kwargs)
        checked = create_autospec(GatewayClient, instance=True, spec_set=True)
        checked.create_response.side_effect = script.create_response
        return checked

    checked_factory.side_effect = build_client
    monkeypatch.setattr("optimus.gateway.client.GatewayClient", checked_factory)

    with pytest.raises(PreflightFailure, match="rejected the auth probe request") as exc_info:
        run_preflight(
            {
                "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
                "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
                "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
                "OPTIMUS_PRODUCTION_MODE": "false",
                "OPTIMUS_AGENT_MODEL": "anthropic/claude-haiku-5.5",
            },
            strict=True,
        )

    assert "Gateway is not reachable" not in exc_info.value.user_message


def test_preflight_strict_gateway_probe_reports_unreachable_for_network_failure(monkeypatch):
    _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    from optimus.gateway.errors import GatewayHttpError

    class FakeGatewayClient:
        def __init__(self, *, settings):
            self.settings = settings

        def create_response(self, *, model: str, input_text: str, metadata=None, route_binding=None):
            raise GatewayHttpError(0, "Connection refused")

    checked_factory = create_autospec(GatewayClient, spec_set=True)

    def build_client(*args, **kwargs):
        script = FakeGatewayClient(*args, **kwargs)
        checked = create_autospec(GatewayClient, instance=True, spec_set=True)
        checked.create_response.side_effect = script.create_response
        return checked

    checked_factory.side_effect = build_client
    monkeypatch.setattr("optimus.gateway.client.GatewayClient", checked_factory)

    with pytest.raises(PreflightFailure, match="Gateway is not reachable"):
        run_preflight(
            {
                "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
                "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
                "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
                "OPTIMUS_PRODUCTION_MODE": "false",
            },
            strict=True,
        )


# --- Seam 2, checkpoint B: owner-aware probe and close --------------------------------


_ENV = {
    "OPTIMUS_GATEWAY_URL": "https://gateway.optimus.ai",
    "OPTIMUS_API_KEY": "opt-test",  # pragma: allowlist secret - synthetic test fixture, not a real credential
    "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
}


def test_overlapping_timeseries_probes_use_owned_keys():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock

    from optimus.acp.preflight import _probe_redis_timeseries

    barrier = Barrier(2, timeout=5)
    lock = Lock()
    keys = set()
    additions = []
    deletions = []

    class ProbeClient(FakeAsyncRedisClient):
        async def execute_command(self, command, key, timestamp, value):
            assert (command, timestamp, value) == ("TS.ADD", "*", 1)
            with lock:
                self.added = key
                additions.append(key)
                duplicate = key in keys
                keys.add(key)
            barrier.wait()
            if duplicate:
                raise RuntimeError("duplicate sample timestamp")
            return 1

        async def delete(self, key):
            with lock:
                self.removed = key
                deletions.append(key)
                existed = key in keys
                keys.discard(key)
            return int(existed)

    runtimes = [FakeRedisRuntime(ProbeClient()) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(_probe_redis_timeseries, runtime.checked) for runtime in runtimes]
        for future in futures:
            future.result(timeout=10)

    assert len(set(additions)) == 2
    assert sorted(deletions) == sorted(additions)
    assert all(runtime.client.added == runtime.client.removed for runtime in runtimes)
    assert not keys
    assert all(runtime.submissions == 1 for runtime in runtimes)


def test_the_timeseries_probe_runs_through_the_runtime_owner_not_the_shared_loop(monkeypatch):
    """MUTATION: the probe runs a raw client operation on a second owner."""
    from optimus.redis import async_bridge

    client = FakeAsyncRedisClient()
    runtime = _patch_runtime(monkeypatch, client)

    assert run_preflight(_ENV, require_timeseries=True) == _ENV["OPTIMUS_REDIS_URL"]
    assert runtime.submissions == 1
    assert len(client.deleted) == 1
    assert client.deleted[0].startswith("optimus:preflight:timeseries-probe:")
    assert runtime.closed == 1
    assert async_bridge._shared_tool_owner is None


def test_a_probe_runtime_that_cannot_shut_down_fails_preflight_on_the_success_path(monkeypatch):
    from optimus.redis.runtime import RedisRuntimeShutdownIncomplete

    runtime = _patch_runtime(monkeypatch, FakeAsyncRedisClient(), close_error=RedisRuntimeShutdownIncomplete("still closing"))
    with pytest.raises(PreflightFailure, match="did not shut down") as exc_info:
        run_preflight(_ENV)
    assert exc_info.value.exit_code == 2
    assert runtime.closed == 1


def test_a_close_failure_never_replaces_the_preflight_failure_it_follows(monkeypatch):
    runtime = _patch_runtime(
        monkeypatch,
        FakeAsyncRedisClient(timeseries=False),
        close_error=RuntimeError("close exploded"),
    )
    with pytest.raises(PreflightFailure, match="TimeSeries") as exc_info:
        run_preflight(_ENV, require_timeseries=True)
    assert runtime.closed == 1
    assert any("close exploded" in note for note in getattr(exc_info.value, "__notes__", []))


def test_collect_preflight_checks_closes_the_probe_runtime_on_every_path(monkeypatch):
    from optimus.acp.preflight import collect_preflight_checks

    runtime = _patch_runtime(monkeypatch, FakeAsyncRedisClient(ping_error=ConnectionError("down")))
    checks = collect_preflight_checks(_ENV, require_timeseries=True)
    assert [check.name for check in checks if not check.passed] == ["redis connectivity"]
    assert runtime.closed == 1


def test_collect_preflight_checks_reports_a_probe_runtime_that_cannot_shut_down(monkeypatch):
    from optimus.acp.preflight import collect_preflight_checks
    from optimus.redis.runtime import RedisRuntimeShutdownIncomplete

    _patch_runtime(monkeypatch, FakeAsyncRedisClient(), close_error=RedisRuntimeShutdownIncomplete("still closing"))
    checks = collect_preflight_checks(_ENV, require_timeseries=True)
    names = {check.name: check for check in checks}
    assert names["redis connectivity"].passed and names["redis timeseries"].passed
    assert not names["redis probe shutdown"].passed
    assert "did not shut down" in names["redis probe shutdown"].detail


def test_contract_preflight_runtime_rejects_unknown_attributes(monkeypatch):
    script = _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    boundary = getattr(script, "checked", script)
    with pytest.raises(AttributeError):
        boundary.unknown_runtime_operation = True
    with pytest.raises(TypeError):
        boundary.run_sync(lambda: None, obsolete_timeout=1)


@pytest.mark.parametrize("entrypoint", ["startup", "doctor"])
def test_timeseries_cleanup_failure_is_distinct_from_missing_support(monkeypatch, entrypoint):
    class CleanupFails(FakeAsyncRedisClient):
        async def delete(self, key: str):
            raise OSError("synthetic cleanup failure")

    runtime = _patch_runtime(monkeypatch, CleanupFails())
    if entrypoint == "startup":
        with pytest.raises(PreflightFailure) as caught:
            run_preflight(_ENV, require_timeseries=True)
        detail = caught.value.user_message
        assert isinstance(caught.value.__cause__, OSError)
    else:
        checks = collect_preflight_checks(_ENV, require_timeseries=True)
        (check,) = [check for check in checks if check.name == "redis timeseries"]
        assert not check.passed
        detail = check.detail
    assert "TimeSeries probe cleanup failed" in detail
    assert "lacks TimeSeries support" not in detail
    assert runtime.submissions == runtime.closed == 1


@pytest.mark.parametrize(
    "failure, message",
    [
        (GatewayResponseError("malformed reply"), "returned an invalid auth probe response"),
        (GatewayHttpError(0, "invalid JSON", failure={"kind": "gateway_invalid_json"}), "returned an invalid auth probe response"),
        (GatewayHttpError(0, "non-object JSON", failure={"kind": "gateway_non_object_json"}), "returned an invalid auth probe response"),
        (RuntimeError("synthetic local diagnostic reference 401"), "Gateway auth probe could not complete"),
        (GatewayHttpError(401, "unauthorized"), "OPTIMUS_API_KEY was rejected"),
        (GatewayHttpError(0, "connection refused"), "Gateway is not reachable"),
        (TimeoutError("synthetic read timeout"), r"Gateway is not reachable.*TimeoutError"),
        (RemoteDisconnected("synthetic dropped reply"), r"Gateway is not reachable.*RemoteDisconnected"),
        (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"), "returned an invalid auth probe response"),
    ],
    ids=[
        "malformed-response",
        "invalid-json",
        "non-object-json",
        "local-failure",
        "auth",
        "transport",
        "read-timeout",
        "dropped-response",
        "invalid-utf8",
    ],
)
def test_strict_preflight_classifies_gateway_probe_failure(monkeypatch, failure, message):
    runtime = _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    checked = create_autospec(GatewayClient, instance=True, spec_set=True)
    checked.create_response.side_effect = failure
    monkeypatch.setattr("optimus.gateway.client.GatewayClient", create_autospec(GatewayClient, return_value=checked))

    with pytest.raises(PreflightFailure, match=message) as caught:
        run_preflight(_ENV | {"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765", "OPTIMUS_PRODUCTION_MODE": "false"}, strict=True)

    assert caught.value.__cause__ is failure
    assert runtime.closed == 1
    checked.create_response.assert_called_once()


def test_strict_preflight_keeps_capture_failure_separate_from_transport(monkeypatch):
    runtime = _patch_runtime(monkeypatch, FakeAsyncRedisClient())
    checked = create_autospec(GatewayClient, instance=True, spec_set=True)
    monkeypatch.setattr("optimus.gateway.client.GatewayClient", create_autospec(GatewayClient, return_value=checked))
    failure = OSError("synthetic settlement failure")

    def failed_settlement(_capture, *, kind, requested_model, call):
        call()
        raise failure

    monkeypatch.setattr("optimus.usage.operation_capture.captured_operation", failed_settlement)
    with pytest.raises(PreflightFailure, match="Gateway auth probe could not complete") as caught:
        run_preflight(_ENV | {"OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765", "OPTIMUS_PRODUCTION_MODE": "false"}, strict=True)

    assert caught.value.__cause__ is failure
    assert runtime.closed == 1
    checked.create_response.assert_called_once()
