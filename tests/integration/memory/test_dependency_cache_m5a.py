"""Plan 12.17 Task 7, controls R1 and K1 through the Gateway's dependency routes on a released dedicated Redis.

Task 2's ``tests/integration/optimus_gateway/test_dependency_redis.py`` runs the run-state Lua and the cache scripts directly;
this module drives the same real Redis through the routes over HTTP, with a transport that counts every upstream request, so
a denial is shown to send nothing. Every case skips unless ``P1217_DEPENDENCY_REDIS_URL`` names the released instance (never
the shared test Redis, the index or memory Redis, or the product store). Only keys this module creates are removed.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from collections.abc import Iterator

import pytest

from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import PREFIX, DependencyCache
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, ReplayFence
from optimus_gateway.tool_state import RedisGatewayToolStateStore
from tests.unit.optimus_gateway.test_dependency_routes import BOOT, CONTROLS, NOW_MS, POLICY, Rig, _config, _Counting, _serve

pytestmark = [pytest.mark.requires_plan12_m5a_redis]
URL_NAME = "P1217_DEPENDENCY_REDIS_URL"
BOOT_ARGS = ("org.springframework.boot", "spring-boot", "4.1.3")


@pytest.fixture
def client() -> Iterator:
    url = os.environ.get(URL_NAME, "")
    if not url:
        pytest.skip(f"{URL_NAME} is not set: the dedicated Redis is not released")
    import redis

    connection = redis.Redis.from_url(url, socket_timeout=5, decode_responses=True)  # as the Gateway's tool-state client
    patterns = ("gateway:dependency:run:*", f"{PREFIX}*")
    before = {key for pattern in patterns for key in connection.scan_iter(match=pattern)}
    try:
        yield connection
    finally:
        for pattern in patterns:  # only the keys this test created
            for key in connection.scan_iter(match=pattern):
                if key not in before:
                    connection.delete(key)
        connection.close()


@pytest.fixture
def gateways(client) -> Iterator:
    clock = [NOW_MS]
    transport = _Counting(FixtureTransport.controls(CONTROLS, label="test controls"))
    started: list[tuple[object, object]] = []

    def start() -> Rig:
        config = _config()
        assert config.dependency_attestation is not None
        routes = dr.DependencyRoutes(
            policy=POLICY,
            attestation=config.dependency_attestation,
            state=DependencyRunState(client=client, wall_ms=lambda: clock[0]),
            cache=DependencyCache(client=client, wall_ms=lambda: clock[0]),
            transport=transport,
            fence=ReplayFence(),
        )
        server, thread = _serve(routes, config)
        started.append((server, thread))
        return Rig(server.server_address[1], routes, transport, None, clock)  # type: ignore[arg-type]

    try:
        yield start
    finally:
        for server, thread in started:
            server.shutdown()  # type: ignore[attr-defined]
            server.server_close()  # type: ignore[attr-defined]
            thread.join(5)  # type: ignore[attr-defined]


def _ids() -> tuple[str, str]:
    return secrets.token_hex(16), secrets.token_hex(16)


def test_a_counter_deleted_mid_run_denies_with_no_send_and_is_never_recreated(client, gateways) -> None:
    rig = gateways()
    run_id, open_id = _ids()
    assert rig.open(run_id=run_id, open_id=open_id)[0] == 200
    status, reply = rig.model(*BOOT_ARGS, run_id=run_id)
    assert (status, reply["sends"]) == (200, 2)
    key = f"gateway:dependency:run:{run_id}"
    before = client.hgetall(key)
    assert client.hdel(key, "sends") == 1  # mid-run, in real Redis
    sent = len(rig.transport.calls)
    status, reply = rig.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0", run_id=run_id)
    assert (status, reply["rule_id"]) == (403, "malformed")
    assert len(rig.transport.calls) == sent  # no new upstream send
    after = client.hgetall(key)
    assert "sends" not in after and {k: v for k, v in before.items() if k != "sends"} == after  # nothing recreated or charged


def test_a_cached_pom_is_reused_uncharged_by_a_restarted_gateway(gateways) -> None:
    first = gateways()
    run_id, open_id = _ids()
    first.open(run_id=run_id, open_id=open_id)
    assert first.model(*BOOT_ARGS, run_id=run_id)[1]["source"] == "central"
    sent = len(first.transport.calls)
    second = gateways()  # a new process: its own fence, state and cache objects, the same Redis
    run_id, open_id = _ids()
    assert second.open(run_id=run_id, open_id=open_id)[0] == 200
    status, reply = second.model(*BOOT_ARGS, run_id=run_id)
    assert (status, reply["source"], reply["sends"]) == (200, "cache", 0)
    assert reply["sha256"] == hashlib.sha256(BOOT).hexdigest()
    assert len(second.transport.calls) == sent


def test_a_poisoned_cached_pom_is_a_miss_refetched_and_repaired(client, gateways) -> None:
    rig = gateways()
    run_id, open_id = _ids()
    rig.open(run_id=run_id, open_id=open_id)
    rig.model(*BOOT_ARGS, run_id=run_id)
    content = f"{PREFIX}pom:{hashlib.sha256(BOOT).hexdigest()}"
    assert client.exists(content)
    client.set(content, "<project>poisoned</project>")
    sent = len(rig.transport.calls)
    restarted = gateways()
    run_id, open_id = _ids()
    restarted.open(run_id=run_id, open_id=open_id)
    status, reply = restarted.model(*BOOT_ARGS, run_id=run_id)
    assert (status, reply["source"], reply["sha256"]) == (200, "central", hashlib.sha256(BOOT).hexdigest())  # never the poison
    assert len(rig.transport.calls) > sent
    status, reply = restarted.model(*BOOT_ARGS, run_id=run_id)
    assert (reply["source"], reply["sends"]) == ("cache", 0)  # the verified fill repaired the content


def test_an_unreachable_tool_state_redis_fails_closed_with_no_send() -> None:
    clock = [NOW_MS]
    dead = RedisGatewayToolStateStore.from_url("redis://127.0.0.1:1/0").redis_client  # as the Gateway builds it
    config = _config()
    assert config.dependency_attestation is not None
    transport = _Counting(FixtureTransport.controls(CONTROLS, label="test controls"))
    routes = dr.DependencyRoutes(
        policy=POLICY,
        attestation=config.dependency_attestation,
        state=DependencyRunState(client=dead, wall_ms=lambda: clock[0]),
        cache=DependencyCache(client=dead, wall_ms=lambda: clock[0]),
        transport=transport,
        fence=ReplayFence(),
    )
    server, thread = _serve(routes, config)
    try:
        rig = Rig(server.server_address[1], routes, transport, None, clock)  # type: ignore[arg-type]
        status, reply = rig.open()
        assert (status, reply["rule_id"]) == (503, "STATE_UNAVAILABLE")
        assert rig.model(*BOOT_ARGS)[0] >= 400
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
