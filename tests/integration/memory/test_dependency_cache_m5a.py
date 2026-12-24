"""Plan 12.17 Task 7, controls R1 and K1 through the Gateway's dependency routes on a released dedicated Redis.

Task 2's ``tests/integration/optimus_gateway/test_dependency_redis.py`` runs the run-state Lua and the cache scripts directly;
this module drives the same real Redis through the routes over HTTP, with a transport that counts every upstream request, so
a denial is shown to send nothing. Plan 12.18 Task 11 adds its two cache classes on the same instance: the facts read from a JAR,
through the archive route, and the native reports a runtime keeps, through `NativeChecks` over the unit tier's recorded tool (no build
tool runs; Redis is this tier's real dependency). Every case skips unless ``P1217_DEPENDENCY_REDIS_URL`` names the released instance (never
the shared test Redis, the index or memory Redis, or the product store). Only keys this module creates are removed.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from context_engine.archive_facts import dump_facts, project_archive
from optimus.context.dependency_native import NativeChecks, NativeUnavailable
from optimus.guardrails.native_recipe import parse_recipe
from optimus.redis.runtime import NATIVE_REPORT_SECONDS, RedisRuntime
from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import PREFIX, DependencyCache
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, ReplayFence
from optimus_gateway.tool_state import RedisGatewayToolStateStore
from tests.unit.context.test_dependency_native import Fake, fake  # noqa: F401 - `fake` is the recorded-tool fixture
from tests.unit.optimus_gateway.test_dependency_routes import (
    BOOT,
    CONTROLS,
    LIB,
    NOW_MS,
    POLICY,
    Rig,
    _archive,
    _archive_url,
    _config,
    _Counting,
    _jar,
    _serve,
    _serve_jar,
)

pytestmark = [pytest.mark.requires_plan12_m5a_redis]
URL_NAME = "P1217_DEPENDENCY_REDIS_URL"
DAY_MS = 24 * 60 * 60 * 1000  # the plan's own quarantine, not the product's constant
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


def _served_jar(rig: Rig) -> tuple[tuple[str, str, str], bytes, bytes]:
    """A served JAR no earlier run has recorded: its coordinate, its bytes and the marker its one entry holds uncompressed."""
    identity = (LIB[0], f"jackson-core-{secrets.token_hex(4)}", LIB[2])
    marker = secrets.token_hex(16).encode()
    jar = _jar({"com/fasterxml/jackson/core/JsonFactory.class": marker})
    _serve_jar(rig, jar, url=_archive_url(*identity))
    return identity, jar, marker


def _opened(rig: Rig) -> str:
    run_id, open_id = _ids()
    assert rig.open(run_id=run_id, open_id=open_id)[0] == 200
    return run_id


def _holds(value: str, marker: bytes) -> bool:
    """Whether ``value`` holds ``marker`` as it is or inside any base64 text, wherever in a record that text stands."""
    shifted = [base64.b64encode(bytes(pad) + marker)[4:-4].decode() for pad in range(3)]
    return marker.decode() in value or any(part in value for part in shifted)


def test_a_jars_facts_are_reused_by_a_restarted_gateway_and_its_bytes_are_never_stored(client, gateways) -> None:
    before = set(client.scan_iter(match=f"{PREFIX}*"))
    first = gateways()
    identity, jar, marker = _served_jar(first)
    digest = hashlib.sha256(jar).hexdigest()
    status, reply = _archive(first, identity, run_id=_opened(first))
    assert (status, reply["source"], reply["sends"], reply["sha256"]) == (200, "central", 2, digest)
    sent = len(first.transport.calls)
    second = gateways()
    status, again = _archive(second, identity, run_id=_opened(second))
    assert (status, again["source"], again["sends"], again["body_b64"]) == (200, "cache", 0, reply["body_b64"])
    assert len(second.transport.calls) == sent
    created = set(client.scan_iter(match=f"{PREFIX}*")) - before
    assert {f"{PREFIX}jar:{digest}", f"{PREFIX}jarptr:central:{':'.join(identity)}"} <= created
    for key in created:
        assert not _holds(client.get(key), marker), key
    facts = base64.b64decode(client.get(f"{PREFIX}jar:{digest}"))
    assert facts == dump_facts(project_archive(jar))  # exactly the projection, and nothing beside it


def test_a_poisoned_facts_record_is_a_miss_refetched_and_repaired(client, gateways) -> None:
    rig = gateways()
    identity, jar, _marker = _served_jar(rig)
    good = _archive(rig, identity, run_id=_opened(rig))[1]
    content = f"{PREFIX}jar:{hashlib.sha256(jar).hexdigest()}"
    assert client.exists(content)
    poison = dump_facts(project_archive(_jar({"com/poisoned/Poisoned.class": b"x"})))  # readable facts, of another JAR
    client.set(content, base64.b64encode(poison).decode("ascii"))
    sent = len(rig.transport.calls)
    restarted = gateways()
    run_id = _opened(restarted)
    status, reply = _archive(restarted, identity, run_id=run_id)
    assert (status, reply["source"], reply["sends"], reply["body_b64"]) == (200, "central", 2, good["body_b64"])  # never the poison
    assert len(rig.transport.calls) == sent + 2
    status, reply = _archive(restarted, identity, run_id=run_id)
    assert (reply["source"], reply["sends"], reply["body_b64"]) == ("cache", 0, good["body_b64"])


def test_a_later_jar_with_another_digest_is_drift_quarantined_for_a_day(client, gateways) -> None:
    rig = gateways()
    identity, jar, _marker = _served_jar(rig)
    run_id = _opened(rig)
    original = _archive(rig, identity, run_id=run_id)[1]
    content = f"{PREFIX}jar:{hashlib.sha256(jar).hexdigest()}"
    kept = client.get(content)
    client.delete(content)  # with the facts intact nothing is fetched again, so no other digest could be seen
    changed = _jar({"com/fasterxml/jackson/core/Other.class": b"two"})
    _serve_jar(rig, changed, url=_archive_url(*identity))
    status, reply = _archive(rig, identity, run_id=run_id)
    assert (status, reply["status"], reply["reason"], reply["sends"]) == (200, "unknown", "artifact_digest_drift", 2)
    assert "body_b64" not in reply
    assert DAY_MS - 60_000 < client.pttl(f"{PREFIX}quarantine:jar:central:{':'.join(identity)}") <= DAY_MS
    assert client.get(f"{PREFIX}jarptr:central:{':'.join(identity)}").startswith(hashlib.sha256(jar).hexdigest() + ":")
    assert not client.exists(f"{PREFIX}jar:{hashlib.sha256(changed).hexdigest()}")
    sent = len(rig.transport.calls)
    restarted = gateways()
    run_id = _opened(restarted)
    reply = _archive(restarted, identity, run_id=run_id)[1]
    assert (reply["reason"], reply["sends"], len(rig.transport.calls)) == ("artifact_digest_drift", 0, sent)  # nothing meanwhile
    client.set(content, kept)
    reply = _archive(restarted, identity, run_id=run_id)[1]  # the verified original is served, and says that Central has moved
    assert (reply["status"], reply["source"], reply["sends"], reply["drift"]) == ("verified", "cache", 0, True)
    assert (reply["sha256"], reply["body_b64"]) == (original["sha256"], original["body_b64"])


def test_a_native_report_is_read_back_by_a_new_runtime_for_the_same_workspace_only(client, fake: Fake, tmp_path: Path) -> None:  # noqa: F811
    recipe = parse_recipe(("recipe", "maven-tree", "module=."))
    assert recipe is not None

    def read(root: Path):
        runtime = RedisRuntime.from_url(os.environ[URL_NAME])
        try:
            return NativeChecks(workspace_root=root, environ=fake.environ, store=runtime.native_report_store()).report(recipe, lambda: None)
        finally:
            runtime.close()

    before = set(client.scan_iter(match=f"{PREFIX}native:*"))
    runtime = RedisRuntime.from_url(os.environ[URL_NAME])
    try:
        fake.checks = NativeChecks(workspace_root=fake.root, environ=fake.environ, store=runtime.native_report_store())
        result = fake.run(fake.bound("maven-tree module=."))
    finally:
        runtime.close()
    assert result.state == "resolved" and result.graph is not None, result.text
    (key,) = set(client.scan_iter(match=f"{PREFIX}native:*")) - before
    assert NATIVE_REPORT_SECONDS - 60 < client.ttl(key) <= NATIVE_REPORT_SECONDS
    report = read(fake.root)
    assert report is not None and report.graph == result.graph
    other = tmp_path / "other"
    shutil.copytree(fake.root, other)
    assert read(other) is None
    manifest = fake.root / "pom.xml"
    original = manifest.read_bytes()
    manifest.write_bytes(original + b"<!-- changed -->\n")
    assert read(fake.root) is None
    manifest.write_bytes(original)
    assert read(fake.root) is not None  # so the two refusals above were the change, not the reading
    client.set(key, client.get(key) + " ")
    with pytest.raises(NativeUnavailable) as refused:
        read(fake.root)
    assert refused.value.reason == "store_damaged"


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
