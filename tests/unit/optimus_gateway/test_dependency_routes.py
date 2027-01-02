"""Plan 12.17 Task 2, over real HTTP: the Gateway's dependency routes (L1 Gateway side, E1, R1 unit, K1, D1 Gateway repeat)."""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import socket
import threading
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field, replace

import pytest
from redis.exceptions import RedisError

from context_engine import archive_facts
from context_engine.archive_facts import load_facts
from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import DependencyCache, InMemoryCacheClient
from optimus_gateway.dependency_fetch import Destination, FetchStop, Reply
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, InMemoryRunScripts, ReplayFence, RunDenied
from optimus_gateway.models import GatewayServiceConfig
from optimus_gateway.server import serve_gateway
from optimus_security import dependency_attestation as da
from optimus_security import gateway_identity as gi
from optimus_security.dependency_policy import ADVISORY_ROUTE, MAVEN_ROUTE, PYPI_ROUTE, DependencyPolicy, parse_policy

SHARED_SECRET = "dep-route-secret"  # pragma: allowlist secret - synthetic test fixture
KEY = b"k" * 32
NOW_MS = 1_800_000_000_000
POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev,pypi.org",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,pypi",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "10",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "20",
    }
)
assert isinstance(POLICY, DependencyPolicy)


def _pom(group: str, artifact: str, version: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        f"<groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version></project>"
    ).encode()


def _central(group: str, artifact: str, version: str) -> str:
    return f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"


BOOT = _pom("org.springframework.boot", "spring-boot", "4.1.3")
BOM = (
    '<?xml version="1.0" encoding="UTF-8"?><project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
    "<groupId>org.springframework.boot</groupId><artifactId>spring-boot-dependencies</artifactId><version>4.1.3</version>"
    "<packaging>pom</packaging><dependencyManagement><dependencies><dependency><groupId>com.fasterxml.jackson.core</groupId>"
    "<artifactId>jackson-core</artifactId><version>2.20.0</version></dependency></dependencies></dependencyManagement></project>"
).encode()
JACKSON = _pom("com.fasterxml.jackson.core", "jackson-core", "2.20.0")
WRONG = _pom("org.springframework.boot", "spring-boot", "4.1.3")  # served under another artifact's path


def _sha1(data: bytes) -> bytes:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest().encode() + b"\n"


def _metadata(group: str, artifact: str) -> bytes:
    return f"<metadata><groupId>{group}</groupId><artifactId>{artifact}</artifactId></metadata>".encode()


def _listing(artifact: str) -> str:
    return f"https://repo1.maven.org/maven2/org/springframework/boot/{artifact}/maven-metadata.xml"


CONTROLS = [
    ("GET", _central("org.springframework.boot", "spring-boot", "4.1.3"), None, 200, BOOT),
    ("GET", _central("org.springframework.boot", "spring-boot", "4.1.3") + ".sha1", None, 200, _sha1(BOOT)),
    ("GET", _central("com.fasterxml.jackson.core", "jackson-core", "2.20.0"), None, 200, JACKSON),
    ("GET", _central("org.springframework.boot", "spring-boot-dependencies", "4.1.3"), None, 200, BOM),
    ("GET", _central("org.springframework.boot", "spring-boot-dependencies", "4.1.3") + ".sha1", None, 200, _sha1(BOM)),
    ("GET", _central("com.fasterxml.jackson.core", "jackson-core", "2.20.0") + ".sha1", None, 200, _sha1(JACKSON)),
    ("GET", _central("org.springframework.boot", "bad-sum", "1.0"), None, 200, _pom("org.springframework.boot", "bad-sum", "1.0")),
    ("GET", _central("org.springframework.boot", "bad-sum", "1.0") + ".sha1", None, 200, b"0" * 40),
    ("GET", _central("org.springframework.boot", "spring-boot-other", "4.1.3"), None, 200, WRONG),
    ("GET", _central("org.springframework.boot", "spring-boot-other", "4.1.3") + ".sha1", None, 200, _sha1(WRONG)),
    ("GET", _central("org.springframework.boot", "moved", "1.0"), None, 302, b""),
    ("GET", _listing("spring-boot"), None, 200, _metadata("org.springframework.boot", "spring-boot")),
    ("GET", _listing("bad-sum"), None, 200, b"<html>not found</html>"),
    ("GET", _listing("spring-boot-other"), None, 200, _metadata("org.springframework.boot", "spring-boot")),
]


@dataclass
class _Counting:
    inner: FixtureTransport
    calls: list[str] = field(default_factory=list)

    def exchange(self, destination: Destination, *, deadline: float) -> Reply:
        self.calls.append(destination.url)
        return self.inner.exchange(destination, deadline=deadline)


@dataclass
class Rig:
    port: int
    routes: dr.DependencyRoutes
    transport: _Counting
    scripts: InMemoryRunScripts
    clock: list[int]

    def post(self, path: str, body: dict[str, object], *, tamper: bytes | None = None, headers: dict[str, str] | None = None):
        raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        attestation = self.routes.attestation
        proof = da.sign_request(
            key=da.request_key(KEY),
            policy=attestation.dependency_policy,
            digest=attestation.digest,
            incarnation=attestation.incarnation,
            route=path,
            raw_body=raw,
        )
        sent = {
            "Authorization": f"Bearer {SHARED_SECRET}",
            "Content-Type": "application/json",
            gi.HEADER: attestation.digest,
            da.INCARNATION_HEADER: attestation.incarnation,
            da.PROOF_HEADER: proof,
            **(headers or {}),
        }
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            connection.request(
                "POST", path, body=raw if tamper is None else tamper, headers={k: v for k, v in sent.items() if v is not None}
            )
            reply = connection.getresponse()
            return reply.status, json.loads(reply.read())
        finally:
            connection.close()

    def open(self, run_id: str = "a" * 32, open_id: str = "b" * 32, **extra: object):
        body = {
            "action": "open",
            "run_id": run_id,
            "open_id": open_id,
            "deadline_utc": dr.format_utc(self.clock[0] + 5_000),
            "run_deadline_utc": dr.format_utc(self.clock[0] + 600_000),
            **extra,
        }
        return self.post(MAVEN_ROUTE, body)

    def model(self, group: str, artifact: str, version: str, *, run_id: str = "a" * 32, cache_only: bool = False, **extra: object):
        body = {
            "action": "model",
            "run_id": run_id,
            "deadline_utc": dr.format_utc(self.clock[0] + 5_000),
            "group": group,
            "artifact": artifact,
            "version": version,
            "cache_only": cache_only,
            **extra,
        }
        return self.post(MAVEN_ROUTE, body)


def _identity() -> gi.GatewayIdentity:
    return gi.compose_identity(
        provider="openrouter",
        base_url="http://127.0.0.1:9/api/v1",
        provider_api_key="sk-or-test",  # pragma: allowlist secret - synthetic test fixture
        shared_secret=SHARED_SECRET,
        composition=gi.COMPOSITION_STANDARD,
        model_registry=None,
        stage_c_envelope=None,
        accounting=None,
        tool_environ={},
        hmac_key=KEY,
    )


def _serve(routes: dr.DependencyRoutes | None, config: GatewayServiceConfig):
    server = serve_gateway(config=config, upstream_client=object(), dependency_routes=routes)  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    return server, thread


def _config() -> GatewayServiceConfig:
    identity = _identity()
    return GatewayServiceConfig(
        bind_host="127.0.0.1",
        bind_port=0,
        shared_secret=SHARED_SECRET,
        provider="openrouter",
        provider_api_key="sk-or-test",  # pragma: allowlist secret - synthetic test fixture
        base_url="http://127.0.0.1:9/api/v1",
        dependency_policy=POLICY,
        local_identity=gi.ServedIdentity(identity, gi.proof_key(KEY)),
        dependency_attestation=da.ServedAttestation.compose(digest=identity.digest, projection=POLICY.projection(), hmac_key=KEY),
    )


@pytest.fixture
def rig() -> Iterator[Rig]:
    clock = [NOW_MS]
    config = _config()
    assert config.dependency_attestation is not None
    scripts = InMemoryRunScripts()
    transport = _Counting(FixtureTransport.controls(CONTROLS, label="test controls"))
    routes = dr.DependencyRoutes(
        policy=POLICY,
        attestation=config.dependency_attestation,
        state=DependencyRunState(client=scripts, wall_ms=lambda: clock[0]),
        cache=DependencyCache(client=InMemoryCacheClient(), wall_ms=lambda: clock[0]),
        transport=transport,
        fence=ReplayFence(),
    )
    server, thread = _serve(routes, config)
    try:
        yield Rig(server.server_address[1], routes, transport, scripts, clock)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _run(rig: Rig, run_id: str = "a" * 32) -> dict[str, str]:
    return rig.scripts.hashes[f"gateway:dependency:run:{run_id}"]


def test_a_verified_model_is_fetched_once_then_served_from_cache_uncharged(rig: Rig) -> None:
    assert rig.open()[0] == 200
    status, reply = rig.model("org.springframework.boot", "spring-boot", "4.1.3")
    assert (status, reply["status"], reply["source"], reply["sends"]) == (200, "verified", "central", 2)
    assert reply["sha256"] == hashlib.sha256(BOOT).hexdigest()
    assert (_run(rig)["ops"], _run(rig)["sends"]) == ("1", "2")
    status, again = rig.model("org.springframework.boot", "spring-boot", "4.1.3")
    assert (again["source"], again["sends"]) == ("cache", 0)
    assert (_run(rig)["ops"], _run(rig)["sends"]) == ("1", "2")  # an immutable hit charges neither cap
    assert len(rig.transport.calls) == 2


def test_the_gateway_does_not_require_a_listed_group_but_repeats_the_private_deny(rig: Rig) -> None:
    rig.open()
    assert rig.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0")[1]["status"] == "verified"
    status, reply = rig.model("com.acme.billing", "core", "1.0")
    assert (status, reply["rule_id"]) == (403, "private_group")
    status, reply = rig.model("org.springframework.boot", "a/../b", "1.0")
    assert (status, reply["rule_id"]) == (400, "coordinate_rejected")
    assert all("acme" not in url for url in rig.transport.calls)


def test_a_body_changed_after_signing_is_refused_before_dispatch(rig: Rig) -> None:
    rig.open()
    calls = len(rig.transport.calls)
    body = {
        "action": "model",
        "run_id": "a" * 32,
        "deadline_utc": dr.format_utc(NOW_MS + 5_000),
        "group": "org.springframework.boot",
        "artifact": "spring-boot",
        "version": "4.1.3",
        "cache_only": False,
    }
    tampered = json.dumps({**body, "version": "4.1.2"}, sort_keys=True, separators=(",", ":")).encode()
    status, reply = rig.post(MAVEN_ROUTE, body, tamper=tampered)
    assert (status, reply) == (401, {"error": "dependency_proof_invalid"})
    assert len(rig.transport.calls) == calls and _run(rig)["ops"] == "0"


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({gi.HEADER: None}, 409),
        ({da.INCARNATION_HEADER: None}, 409),
        ({da.INCARNATION_HEADER: "c" * 32}, 409),  # a replacement with the same configuration has another incarnation
        ({da.PROOF_HEADER: None}, 401),
        ({"Authorization": "Bearer wrong"}, 401),
    ],
)
def test_a_request_without_the_pinned_identity_incarnation_proof_or_key_sends_nothing(rig: Rig, headers, expected: int) -> None:
    rig.open()
    status, _ = rig.post(
        MAVEN_ROUTE,
        {
            "action": "model",
            "run_id": "a" * 32,
            "deadline_utc": dr.format_utc(NOW_MS + 5_000),
            "group": "org.springframework.boot",
            "artifact": "spring-boot",
            "version": "4.1.3",
            "cache_only": True,
        },
        headers=headers,
    )
    assert status == expected
    assert rig.transport.calls == []


def test_a_replacement_gateway_cannot_serve_a_request_pinned_to_the_old_process(rig: Rig) -> None:
    config = _config()  # identical configuration, fresh incarnation
    assert config.dependency_attestation is not None
    assert config.dependency_attestation.incarnation != rig.routes.attestation.incarnation
    routes = replace(rig.routes, attestation=config.dependency_attestation)
    server, thread = _serve(routes, config)
    try:
        replacement = Rig(server.server_address[1], rig.routes, rig.transport, rig.scripts, rig.clock)  # signs for the old one
        status, reply = replacement.open()
        assert (status, reply) == (409, {"error": "dependency_attestation_mismatch"})
        later = Rig(server.server_address[1], routes, rig.transport, rig.scripts, rig.clock)  # a later invocation re-attests
        assert later.open(run_id="c" * 32, open_id="d" * 32)[0] == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert rig.transport.calls == []


def test_cache_only_needs_a_valid_run_and_never_sends(rig: Rig) -> None:
    status, reply = rig.model("org.springframework.boot", "spring-boot", "4.1.3", cache_only=True)
    assert (status, reply["rule_id"]) == (403, "absent")
    rig.open()
    status, reply = rig.model("org.springframework.boot", "spring-boot", "4.1.3", cache_only=True)
    assert (status, reply["status"], reply["sends"]) == (200, "not_cached", 0)
    assert rig.transport.calls == [] and _run(rig)["ops"] == "0"


@pytest.mark.parametrize("deadline", ["", "2027-01-15T08:00:00Z", "2027-01-15 08:00:00.000Z", 1_800_000_000_000, None])
def test_a_missing_or_malformed_deadline_is_refused_before_any_reservation(rig: Rig, deadline) -> None:
    status, reply = rig.open(deadline_utc=deadline)
    assert (status, reply["rule_id"]) == (400, "deadline_malformed")
    assert rig.open()[0] == 200  # nothing was reserved by the refused open


def test_a_past_deadline_is_refused_before_any_reservation(rig: Rig) -> None:
    status, reply = rig.open(deadline_utc=dr.format_utc(NOW_MS - 1))
    assert (status, reply["rule_id"]) == (403, "deadline")
    assert rig.open()[0] == 200


def test_a_request_deadline_beyond_the_run_deadline_is_refused_before_any_send(rig: Rig) -> None:
    assert rig.open()[0] == 200  # the run ends at clock + 600 s
    late = dr.format_utc(rig.clock[0] + 600_001)
    status, reply = rig.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0", deadline_utc=late)
    assert (status, reply["rule_id"]) == (403, "deadline_beyond_run")
    assert rig.transport.calls == [] and _run(rig)["ops"] == "0"
    on_time = dr.format_utc(rig.clock[0] + 600_000)
    assert rig.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0", deadline_utc=on_time)[1]["status"] == "verified"


def test_an_open_is_never_replayed_and_a_fresh_open_id_cannot_renew_a_run(rig: Rig) -> None:
    assert rig.open()[0] == 200
    assert rig.open()[1]["rule_id"] == "replayed"
    assert rig.open(open_id="d" * 32)[1]["rule_id"] == "replayed"
    assert rig.open(run_id="e" * 32)[1]["rule_id"] == "replayed"  # the open id is fenced too


def test_an_open_that_fails_in_redis_keeps_its_reservation_and_fails_the_run(rig: Rig) -> None:
    rig.scripts.unavailable = True
    status, reply = rig.open()
    assert (status, reply["rule_id"]) == (503, "STATE_UNAVAILABLE")
    rig.scripts.unavailable = False
    assert rig.open(open_id="d" * 32)[1]["rule_id"] == "replayed"  # no fresh open recreates the run
    assert rig.model("org.springframework.boot", "spring-boot", "4.1.3")[1]["rule_id"] == "absent"


def test_a_deleted_counter_denies_and_is_never_recreated(rig: Rig) -> None:
    rig.open()
    del _run(rig)["sends"]
    status, reply = rig.model("org.springframework.boot", "spring-boot", "4.1.3")
    assert (status, reply["rule_id"]) == (403, "malformed")
    assert "sends" not in _run(rig) and rig.transport.calls == []


@pytest.mark.parametrize("value", ["-1", "01", "1.0", "x", "9" * 16])
def test_a_noncanonical_counter_denies(rig: Rig, value: str) -> None:
    rig.open()
    _run(rig)["ops"] = value
    assert rig.model("org.springframework.boot", "spring-boot", "4.1.3")[1]["rule_id"] == "malformed"
    assert rig.transport.calls == []


def test_the_send_cap_spans_actions_and_stops_before_the_socket(rig: Rig) -> None:
    rig.routes = replace(rig.routes, policy=replace(POLICY, max_sends_per_run=3))
    server_routes = rig.routes
    config = replace(_config(), dependency_attestation=server_routes.attestation)
    server, thread = _serve(server_routes, config)
    try:
        capped = Rig(server.server_address[1], server_routes, rig.transport, rig.scripts, rig.clock)
        capped.open()
        assert capped.model("org.springframework.boot", "spring-boot", "4.1.3")[1]["sends"] == 2
        status, reply = capped.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0")
        assert (status, reply["rule_id"]) == (429, "sends_cap")
        assert len(rig.transport.calls) == 3  # the POM was sent, its sidecar was not
        assert _run(rig)["sends"] == "3"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_after_cancel_nothing_more_starts(rig: Rig) -> None:
    rig.open()
    cancel = {"action": "cancel", "run_id": "a" * 32, "deadline_utc": dr.format_utc(NOW_MS + 5_000)}
    assert rig.post(MAVEN_ROUTE, cancel)[1]["status"] == "cancelled"
    status, reply = rig.model("org.springframework.boot", "spring-boot", "4.1.3")
    assert (status, reply["rule_id"]) == (403, "cancelled")
    assert rig.transport.calls == []


def test_the_run_deadline_and_the_one_hour_lifetime_bound_the_run(rig: Rig) -> None:
    status, reply = rig.open(run_deadline_utc=dr.format_utc(NOW_MS + 3_600_001))
    assert (status, reply["rule_id"]) == (403, "run_deadline")
    rig.open(run_id="f" * 32, open_id="9" * 32)
    rig.clock[0] = NOW_MS + 600_000
    assert rig.model("org.springframework.boot", "spring-boot", "4.1.3", run_id="f" * 32)[1]["rule_id"] == "run_deadline"


@pytest.mark.parametrize(
    ("artifact", "reason"),
    [("bad-sum", "sidecar_mismatch"), ("spring-boot-other", "wrong_identity"), ("moved", "http_302"), ("absent", "fixture_unmatched")],
)
def test_unverified_bodies_are_unknown_and_never_cached(rig: Rig, artifact: str, reason: str) -> None:
    rig.open()
    version = "4.1.3" if artifact == "spring-boot-other" else "1.0"
    group = "org.springframework.boot"
    status, reply = rig.model(group, artifact if artifact != "spring-boot-other" else "spring-boot-other", version)
    if reason == "fixture_unmatched":
        assert (status, reply["rule_id"]) == (502, "fixture_unmatched")  # no network fallback
    else:
        assert (status, reply["status"], reply["reason"]) == (200, "unknown", reason)
    assert rig.routes.cache.immutable_pom(group, artifact, version) is None
    if artifact == "moved":
        assert len(rig.transport.calls) == 1  # the redirect was not followed


def test_a_request_with_an_unknown_field_or_action_is_refused(rig: Rig) -> None:
    rig.open()
    assert rig.model("org.springframework.boot", "spring-boot", "4.1.3", url="https://evil.test/")[1]["rule_id"] == "action_malformed"
    body = {"action": "osv_batch", "run_id": "a" * 32, "deadline_utc": dr.format_utc(NOW_MS + 5_000), "identities": []}
    assert rig.post(MAVEN_ROUTE, body)[1]["rule_id"] == "action_malformed"  # osv_batch is not a Maven-route action
    assert rig.post(ADVISORY_ROUTE, body)[1]["rule_id"] == "batch_malformed"


def test_osv_replies_keep_only_validated_ids_and_continuations() -> None:
    assert dr._osv_slot({"vulns": [{"id": "GHSA-abcd-1234-wxyz", "references": [{"url": "https://evil.test"}]}]}) == {
        "ids": ["GHSA-abcd-1234-wxyz"],
        "vulns_present": True,
        "continuation": False,
    }
    assert dr._osv_slot({}) == {"ids": [], "vulns_present": False, "continuation": False}
    assert dr._osv_slot({"vulns": [], "next_page_token": "t"})["continuation"] is True
    bad_tokens = ({"next_page_token": ""}, {"next_page_token": None}, {"vulns": [], "next_page_token": ""})
    for bad in ([], {"vulns": [{"id": "../x"}]}, {"vulns": "x"}, {"vulns": [{"id": 3}]}, {"next_page_token": 5}, *bad_tokens):
        assert dr._osv_slot(bad) == {"invalid": True}


def test_no_action_names_a_probe_only_host() -> None:
    assert {dr.CENTRAL, dr.INITIALIZR, dr.OSV}.isdisjoint({"spring.io", "docs.spring.io"})
    assert set(dr._ACTIONS) == {
        "open",
        "cancel",
        "publication",
        "model",
        "archive",
        "spring",
        "osv_batch",
        "osv_query",
        "osv_batch_pypi",
        "pypi_publication",
    }


def test_composition_is_independent_of_the_legacy_allowlist() -> None:
    config = replace(_config(), tool_redis_url="redis://127.0.0.1:1/0")
    assert config.tool_allowed_domains == ()
    assert dr.build_dependency_routes(config) is not None  # no legacy domain needed
    assert dr.build_dependency_routes(replace(config, tool_redis_url=None)) is None
    assert dr.build_dependency_routes(replace(config, dependency_attestation=None)) is None
    off = parse_policy({})
    assert dr.build_dependency_routes(replace(config, dependency_policy=off)) is None


def test_uncomposed_dependency_routes_are_the_bounded_404_and_legacy_routes_stay_off() -> None:
    config = _config()
    server, thread = _serve(None, config)
    try:
        port = server.server_address[1]
        for path in (MAVEN_ROUTE, "/v1/tools/package/lookup"):
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            connection.request("POST", path, body=b"{}", headers={"Content-Type": "application/json"})
            assert connection.getresponse().status == 404
            connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_an_ordinary_entrypoint_never_selects_the_fixture_transport() -> None:
    import inspect

    from optimus_gateway import __main__ as entry

    source = inspect.getsource(entry)
    assert "dependency_transport" not in source and "FixtureTransport" not in source
    assert isinstance(dr.build_dependency_routes(replace(_config(), tool_redis_url="redis://127.0.0.1:1/0")).transport, dr.HttpsTransport)  # type: ignore[union-attr]


def test_the_fixture_refuses_unmatched_requests_without_any_network() -> None:
    fixture = FixtureTransport.controls([], label="empty")
    with pytest.raises(FetchStop, match="fixture_unmatched"):
        fixture.exchange(Destination(method="GET", host="repo1.maven.org", path="/x", body=None, accept="*/*", limit=10), deadline=0.0)


def _identity_post(port: int, raw: bytes) -> tuple[int, dict[str, object]]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request(
            "POST", gi.PATH, body=raw, headers={"Authorization": f"Bearer {SHARED_SECRET}", "Content-Type": "application/json"}
        )
        reply = connection.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        connection.close()


def test_the_identity_route_answers_both_forms_and_the_legacy_reply_is_unchanged(rig: Rig) -> None:
    nonce = gi.new_nonce()
    status, legacy = _identity_post(rig.port, gi.build_request(nonce))
    assert status == 200 and set(legacy) == {"schema", "fields", "digest", "nonce", "proof"}
    assert gi.read_reply(legacy, nonce=nonce, hmac_key=KEY).digest == rig.routes.attestation.digest
    status, versioned = _identity_post(rig.port, da.build_request(nonce))
    attested = da.read_reply(versioned, nonce=nonce, hmac_key=KEY)
    assert (status, attested.incarnation, attested.dependency_policy) == (
        200,
        rig.routes.attestation.incarnation,
        da.policy_fingerprint(POLICY.projection(), KEY),
    )


def test_a_gateway_without_the_attestation_refuses_the_versioned_challenge_like_an_old_one() -> None:
    config = replace(_config(), dependency_attestation=None)
    server, thread = _serve(None, config)
    try:
        status, reply = _identity_post(server.server_address[1], da.build_request(gi.new_nonce()))
        assert (status, reply) == (400, {"error": "invalid identity request"})
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _publication(rig: Rig, group: str, artifact: str):
    return rig.post(
        MAVEN_ROUTE,
        {
            "action": "publication",
            "run_id": "a" * 32,
            "deadline_utc": dr.format_utc(rig.clock[0] + 5_000),
            "group": group,
            "artifact": artifact,
        },
    )


def test_a_publication_list_is_recorded_only_when_it_is_metadata_for_that_artifact(rig: Rig) -> None:
    rig.open()
    status, reply = _publication(rig, "org.springframework.boot", "spring-boot")
    assert (status, reply["status"], reply["source"]) == (200, "observed", "upstream")
    for artifact in ("bad-sum", "spring-boot-other"):  # an error page, and metadata naming another artifact
        status, reply = _publication(rig, "org.springframework.boot", artifact)
        assert (status, reply["status"], reply["reason"]) == (200, "unknown", "invalid_reply")
    assert _publication(rig, "org.springframework.boot", "bad-sum")[1]["status"] == "unknown"  # never cached


def test_a_redis_error_is_the_fixed_503_and_a_refusal_reports_the_sends_it_reserved(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    rig.open()
    status, reply = rig.model("com.acme.billing", "core", "1.0")
    assert (status, reply["rule_id"], reply["sends"]) == (403, "private_group", 0)

    def broken(*args: object, **kwargs: object) -> None:
        raise RedisError("connection reset")

    monkeypatch.setattr(rig.routes.cache, "observation", broken)
    status, reply = _publication(rig, "org.springframework.boot", "spring-boot")
    assert (status, reply["rule_id"]) == (503, "STATE_UNAVAILABLE") and "sends" in reply
    rig.post(MAVEN_ROUTE, {"action": "cancel", "run_id": "a" * 32, "deadline_utc": dr.format_utc(NOW_MS + 5_000)})
    status, reply = rig.model("org.springframework.boot", "spring-boot", "4.1.3")
    assert (status, reply["rule_id"], reply["sends"]) == (403, "cancelled", 0)  # a run denial reports them too


def test_a_full_fence_refuses_a_new_run_until_a_window_ends() -> None:
    now = [0.0]
    fence = ReplayFence(capacity=2, clock=lambda: now[0])
    fence.reserve(run_id="a" * 32, open_id="b" * 32, lifetime_seconds=10)
    with pytest.raises(RunDenied) as denied:
        fence.reserve(run_id="c" * 32, open_id="d" * 32, lifetime_seconds=10)
    assert denied.value.reason == "fence_full"
    now[0] = 10.0
    fence.reserve(run_id="c" * 32, open_id="d" * 32, lifetime_seconds=10)  # the first window ended


@pytest.mark.parametrize(
    ("framing", "status"),
    [
        ("Content-Length: 2\r\nContent-Length: 2", 400),
        ("Content-Length: 2\r\nContent-Length: 3", 400),
        ("Content-Length: 0", 400),
        ("Content-Length: 99999999", 413),
        ("Transfer-Encoding: chunked", 501),
        ("Content-Length: 2\r\nTransfer-Encoding: chunked", 400),
    ],
)
def test_a_composed_route_refuses_any_request_framing_but_one_bounded_length(rig: Rig, framing: str, status: int) -> None:
    rig.open()
    attestation = rig.routes.attestation
    head = (
        f"POST {MAVEN_ROUTE} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {SHARED_SECRET}\r\n"
        f"{gi.HEADER}: {attestation.digest}\r\n{da.INCARNATION_HEADER}: {attestation.incarnation}\r\n{framing}\r\n\r\n{{}}"
    )
    with socket.create_connection(("127.0.0.1", rig.port), timeout=5) as connection:
        connection.sendall(head.encode())
        assert int(connection.recv(65536).split(b" ", 2)[1]) == status
    assert rig.transport.calls == [] and _run(rig)["ops"] == "0"


def test_a_stored_body_that_no_longer_hashes_to_its_key_is_replaced_on_the_next_fill() -> None:
    client = InMemoryCacheClient()
    cache = DependencyCache(client=client, wall_ms=lambda: NOW_MS)
    digest = hashlib.sha256(BOOT).hexdigest()
    client.set(f"odeps:v1:pom:{digest}", "not base64!")  # damaged before the first fill
    assert cache.fill_pom("org.springframework.boot", "spring-boot", "4.1.3", BOOT) == "filled"
    assert cache.immutable_pom("org.springframework.boot", "spring-boot", "4.1.3") == BOOT


CAPABILITIES = json.dumps({"bootVersion": {"values": [{"id": "4.1.3"}]}, "dependencies": {"values": []}}).encode()
DEPENDENCIES = json.dumps({"bootVersion": "4.1.3", "dependencies": {}}).encode()
SPRING_ROOT, SPRING_DEPS = "https://start.spring.io/", "https://start.spring.io/dependencies?bootVersion=4.1.3"


def _spring(rig: Rig) -> dict:
    body = {"action": "spring", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "boot_version": "4.1.3"}
    status, reply = rig.post(MAVEN_ROUTE, body)
    assert status == 200
    return reply["replies"]


@pytest.mark.parametrize(
    ("capabilities", "dependencies"),
    [
        (b'{"error": "maintenance"}', DEPENDENCIES),  # a JSON object, but not the metadata
        (CAPABILITIES, json.dumps({"bootVersion": "3.5.0", "dependencies": {}}).encode()),  # another Boot version
        (CAPABILITIES, b'{"bootVersion": "4.1.3", "dependencies": []}'),
    ],
)
def test_a_spring_reply_of_the_wrong_shape_is_unknown_and_never_cached(rig: Rig, capabilities: bytes, dependencies: bytes) -> None:
    rig.transport.inner = FixtureTransport.controls(
        [("GET", SPRING_ROOT, None, 200, capabilities), ("GET", SPRING_DEPS, None, 200, dependencies)], label="spring shapes"
    )
    assert rig.open()[0] == 200
    replies = _spring(rig)
    assert {name: reply["status"] for name, reply in replies.items()} != {"capabilities": "observed", "dependencies": "observed"}
    assert all(reply.get("reason") == "invalid_reply" for reply in replies.values() if reply["status"] == "unknown")
    _spring(rig)
    assert len(rig.transport.calls) == 3  # the valid one came from the cache; the invalid one was sent again


def test_an_osv_batch_with_an_invalid_slot_is_answered_but_never_cached(rig: Rig) -> None:
    request = json.dumps(
        {"queries": [dr._osv_package("org.springframework.boot", "spring-boot", "4.1.3")]}, sort_keys=True, separators=(",", ":")
    ).encode("ascii")
    reply = json.dumps({"results": [{"vulns": [{"id": "bad id with spaces"}]}]}).encode()
    rig.transport.inner = FixtureTransport.controls([("POST", "https://api.osv.dev/v1/querybatch", request, 200, reply)], label="osv")
    assert rig.open()[0] == 200
    body = {
        "action": "osv_batch",
        "run_id": "a" * 32,
        "deadline_utc": dr.format_utc(rig.clock[0] + 5_000),
        "identities": [{"group": "org.springframework.boot", "artifact": "spring-boot", "version": "4.1.3"}],
    }
    for _ in range(2):
        status, answer = rig.post(ADVISORY_ROUTE, body)
        assert (status, answer["status"], answer["results"]) == (200, "observed", [{"invalid": True}])
    assert len(rig.transport.calls) == 2


@pytest.mark.parametrize(("age_ms", "cached"), [(25 * 3_600_000, False), (1_000, True)])
def test_a_replayed_fact_keeps_its_capture_time_and_expires_from_it(rig: Rig, tmp_path, age_ms: int, cached: bool) -> None:
    captured = dr.format_utc(rig.clock[0] - age_ms)
    rows = []
    for n, (url, data) in enumerate(((SPRING_ROOT, CAPABILITIES), (SPRING_DEPS, DEPENDENCIES)), start=1):
        digest = hashlib.sha256(data).hexdigest()
        (tmp_path / digest).write_bytes(data)
        rows.append(
            {
                "method": "GET",
                "url": url,
                "status": 200,
                "body_path": digest,
                "body_sha256": "hex:" + digest,
                "n": n,
                "started_utc": captured[:-1] + "000Z",
            }
        )
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"schema": "plan12-memory-m5a.corpus-index.v1", "exchanges": rows}), encoding="utf-8")
    rig.transport.inner = FixtureTransport.from_corpus(index, tmp_path)
    assert rig.open()[0] == 200
    replies = _spring(rig)
    assert {reply["observed_utc"] for reply in replies.values()} == {captured}  # the capture's time, not the replay's
    assert {reply.get("stale", False) for reply in replies.values()} == {not cached}  # past its ceiling, it says so
    _spring(rig)
    assert len(rig.transport.calls) == (2 if cached else 4)  # a fact older than its 24 h ceiling is never recorded


def test_an_open_lost_after_its_commit_keeps_its_reservation_and_no_fresh_open_renews_it(rig: Rig) -> None:
    rig.scripts.fail_after_commit = True
    status, reply = rig.open()
    assert (status, reply["rule_id"]) == (503, "STATE_UNAVAILABLE")
    rig.scripts.fail_after_commit = False
    assert rig.open()[1]["rule_id"] == "replayed"
    assert rig.open(open_id="d" * 32)[1]["rule_id"] == "replayed"
    assert rig.transport.calls == []


def test_a_cancel_during_a_started_request_stops_every_later_send(rig: Rig) -> None:
    assert rig.open()[0] == 200
    inner = rig.transport.inner

    class Cancelling:
        def exchange(self, destination: Destination, *, deadline: float) -> Reply:
            _run(rig)["cancelled"] = "1"  # the cancel commits while the POM request is on the wire
            return inner.exchange(destination, deadline=deadline)

    rig.transport.inner = Cancelling()  # type: ignore[assignment]
    status, reply = rig.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0")
    assert (status, reply["rule_id"], reply["sends"]) == (403, "cancelled", 1)  # the admitted attempt settles once
    assert len(rig.transport.calls) == 1  # the sidecar, a later send, never starts
    assert rig.routes.cache.immutable_pom("com.fasterxml.jackson.core", "jackson-core", "2.20.0") is None


def test_at_the_last_operation_eight_concurrent_reads_charge_it_once(rig: Rig) -> None:
    assert rig.open()[0] == 200
    cap = POLICY.max_calls_per_run
    _run(rig)["ops"] = str(cap - 1)
    results: list[tuple[int, dict]] = []
    start = threading.Barrier(8)

    def read() -> None:
        start.wait()
        results.append(rig.model("com.fasterxml.jackson.core", "jackson-core", "2.20.0"))

    threads = [threading.Thread(target=read) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert len(results) == 8 and _run(rig)["ops"] == str(cap)
    assert sum(status == 200 and reply["source"] == "central" for status, reply in results) == 1
    assert {reply.get("rule_id") for status, reply in results if status != 200} <= {"ops_cap"}
    assert len(rig.transport.calls) == 2  # one POM and its sidecar


def test_the_gateway_repeats_the_boot_private_deny_for_initializr(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP1 re-review 9: Initializr's Boot version is refused when the Boot group is private, before any send."""
    monkeypatch.setattr(DependencyPolicy, "private_denies", lambda self, group: group == "org.springframework.boot")
    assert rig.open()[0] == 200
    body = {"action": "spring", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "boot_version": "4.1.3"}
    status, reply = rig.post(MAVEN_ROUTE, body)
    assert (status, reply["rule_id"]) == (403, "private_group") and rig.transport.calls == []


@pytest.mark.parametrize("slot", [{"error": "temporary"}, {"next_page_token": ""}, {"next_page_token": None}])
@pytest.mark.parametrize("kind", ["batch", "single"])
def test_an_osv_error_object_is_not_the_empty_slot_and_is_never_cached(rig: Rig, kind: str, slot: dict[str, object]) -> None:
    """Codex CP1 re-reviews 3 and 12: only `{}`, a valid `vulns` list or a nonempty continuation token is a result; an
    error object, an empty token and a null token are invalid."""
    package = dr._osv_package("org.springframework.boot", "spring-boot", "4.1.3")
    identity = {"group": "org.springframework.boot", "artifact": "spring-boot", "version": "4.1.3"}
    if kind == "batch":
        path, payload, upstream = "/v1/querybatch", {"queries": [package]}, {"results": [slot]}
        body: dict[str, object] = {"action": "osv_batch", "identities": [identity]}
    else:
        path, payload, upstream = "/v1/query", package, slot
        body = {"action": "osv_query", "identity": identity}
    request = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    controls = [("POST", "https://api.osv.dev" + path, request, 200, json.dumps(upstream).encode())]
    rig.transport.inner = FixtureTransport.controls(controls, label="osv error")
    assert rig.open()[0] == 200
    body |= {"run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000)}
    for _ in range(2):
        status, answer = rig.post(ADVISORY_ROUTE, body)
        assert (status, answer["status"], answer["results"]) == (200, "observed", [{"invalid": True}])
    assert len(rig.transport.calls) == 2  # sent again: never cached


def test_a_corpus_post_replays_only_under_the_request_bytes_its_caller_names(rig: Rig, tmp_path) -> None:
    """K1, Plan 12.17 Task 6: a captured OSV reply answers exactly the request the caller proved it answers, at its capture
    time; an unnamed POST row is not replayed, and any other request bytes stop unmatched with no network fallback."""
    package = dr._osv_package("org.springframework.boot", "spring-boot", "4.1.3")
    request = json.dumps({"queries": [package]}, sort_keys=True, separators=(",", ":")).encode("ascii")
    reply = json.dumps({"results": [{"vulns": [{"id": "GHSA-abcd-efgh-ijkl"}]}]}).encode()
    digest = hashlib.sha256(reply).hexdigest()
    (tmp_path / digest).write_bytes(reply)
    captured = dr.format_utc(rig.clock[0] - 1_000)
    row = {"method": "POST", "url": "https://api.osv.dev/v1/querybatch", "status": 200, "body_path": digest,
           "body_sha256": "hex:" + digest, "n": 1, "started_utc": captured[:-1] + "000Z"}  # fmt: skip
    index = tmp_path / "index.json"
    index.write_text(json.dumps({"schema": "plan12-memory-m5a.corpus-index.v1", "exchanges": [row]}), encoding="utf-8")
    assert FixtureTransport.from_corpus(index, tmp_path).exchanges == {}, "a POST nobody names is not replayed"
    rig.transport.inner = FixtureTransport.from_corpus(index, tmp_path, posts={"hex:" + digest: request})
    assert rig.open()[0] == 200
    identity = {"group": "org.springframework.boot", "artifact": "spring-boot", "version": "4.1.3"}
    body = {"action": "osv_batch", "identities": [identity], "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000)}
    status, answer = rig.post(ADVISORY_ROUTE, body)
    assert (status, answer["status"], answer["observed_utc"]) == (200, "observed", captured)
    assert answer["results"] == [{"ids": ["GHSA-abcd-efgh-ijkl"], "vulns_present": True, "continuation": False}]
    other = {**body, "identities": [{**identity, "version": "4.1.2"}]}
    assert rig.post(ADVISORY_ROUTE, other) == (502, {"error": "upstream_failed", "rule_id": "fixture_unmatched", "sends": 1})


def test_a_refusal_leaves_one_gateway_log_line_with_fixed_codes_only(rig: Rig, caplog: pytest.LogCaptureFixture) -> None:
    """CP1 P6: the Gateway logs each refusal by its rule id, status and send count; nothing the caller wrote reaches the log."""
    marker = "com.acme.private-thing"
    body = {"action": "model", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "group": marker,
            "artifact": marker, "version": "1", "cache_only": False, "extra": marker}  # fmt: skip
    with caplog.at_level("INFO", logger="optimus_gateway.dependency_routes"):
        status, reply = rig.post(MAVEN_ROUTE, body)
    assert (status, reply["rule_id"]) == (400, "action_malformed")
    lines = [r.getMessage() for r in caplog.records if r.name == "optimus_gateway.dependency_routes"]
    assert lines == ["Dependency request refused: action_malformed (status 400, sends 0)"]
    assert marker not in caplog.text


def _pypi_batch(rig: Rig, identities: list[dict[str, object]]):
    body = {"action": "osv_batch_pypi", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "identities": identities}
    return rig.post(ADVISORY_ROUTE, body)


def _pypi_request(*pairs: tuple[str, str]) -> bytes:
    queries = [{"package": {"ecosystem": "PyPI", "name": name}, "version": version} for name, version in pairs]
    return json.dumps({"queries": queries}, sort_keys=True, separators=(",", ":")).encode("ascii")


def test_an_osv_pypi_batch_asks_for_the_pypi_ecosystem_and_keeps_empty_and_incomplete_slots_apart(rig: Rig) -> None:
    """Plan 12.18 Task 3: the same OSV seam, ecosystem `PyPI`; an empty slot, a match and a continuation stay distinct."""
    upstream = {"results": [{}, {"vulns": [{"id": "GHSA-abcd-1234-wxyz"}]}, {"vulns": [], "next_page_token": "t"}]}
    request = _pypi_request(("idna", "3.10"), ("requests", "2.32.3"), ("urllib3", "2.2.2"))
    rig.transport.inner = FixtureTransport.controls(
        [("POST", "https://api.osv.dev/v1/querybatch", request, 200, json.dumps(upstream).encode())], label="pypi"
    )
    assert rig.open()[0] == 200
    identities: list[dict[str, object]] = [
        {"name": "idna", "version": "3.10"},
        {"name": "requests", "version": "2.32.3"},
        {"name": "urllib3", "version": "2.2.2"},
    ]
    for _ in range(2):  # the second answer is the cache: the Maven batch's key never answers it, the ecosystem is in the bytes
        status, answer = _pypi_batch(rig, identities)
        assert (status, answer["status"]) == (200, "observed")
        assert [slot["ids"] for slot in answer["results"]] == [[], ["GHSA-abcd-1234-wxyz"], []]
        assert [slot["continuation"] for slot in answer["results"]] == [False, False, True]
    assert len(rig.transport.calls) == 1


@pytest.mark.parametrize(
    ("identity", "rule"),
    [
        ({"name": "Requests", "version": "2.32.3"}, "coordinate_rejected"),  # refused, never normalized
        ({"name": "requests_oauthlib", "version": "1.0"}, "coordinate_rejected"),
        ({"name": "requests", "version": "2.32.3+local"}, "coordinate_rejected"),
        ({"name": "requests", "version": "02.1"}, "coordinate_rejected"),
        ({"name": "requests", "version": "1." + "1" * 48}, "coordinate_rejected"),
        ({"name": "requests", "version": "2.32.3", "group": "x"}, "identity_malformed"),
    ],
)
def test_an_osv_pypi_identity_outside_the_grammar_is_refused_before_any_send(rig: Rig, identity: dict[str, object], rule: str) -> None:
    assert rig.open()[0] == 200
    status, reply = _pypi_batch(rig, [identity])
    assert (status, reply["rule_id"]) == (400, rule) and rig.transport.calls == []


def test_the_gateway_repeats_the_per_name_pypi_deny_and_never_takes_the_pypi_subtree_as_a_maven_group(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fable M1 and M2: `pypi.<name>` denies one Python name; `pypi` and `pypi.*` are never Maven groups."""
    monkeypatch.setattr(DependencyPolicy, "private_denies", lambda self, group: group == "pypi.corp-billing")
    assert rig.open()[0] == 200
    status, reply = _pypi_batch(rig, [{"name": "idna", "version": "3.10"}, {"name": "corp-billing", "version": "1.0"}])
    assert (status, reply["rule_id"]) == (403, "private_group")
    for group in ("pypi", "pypi.requests"):
        status, reply = rig.model(group, "requests", "2.32.3")
        assert (status, reply["rule_id"]) == (403, "reserved_group")
    assert rig.transport.calls == []


def test_an_osv_pypi_batch_is_bounded_and_an_osv_pypi_action_is_not_a_maven_route_action(rig: Rig) -> None:
    assert rig.open()[0] == 200
    assert _pypi_batch(rig, [])[1]["rule_id"] == "batch_malformed"
    assert _pypi_batch(rig, [{"name": "idna", "version": "3.10"}] * (dr.MAX_OSV_BATCH + 1))[1]["rule_id"] == "batch_malformed"
    body = {"action": "osv_batch_pypi", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "identities": []}
    assert rig.post(MAVEN_ROUTE, body)[1]["rule_id"] == "action_malformed"
    assert rig.transport.calls == []


def pypi_page(name: str = "requests", **releases: list[dict[str, object]]) -> bytes:
    """A PyPI JSON page in the legacy shape the plan's seam reads; each file carries what PyPI's does, URL included."""
    files = {version.replace("_", "."): entries for version, entries in releases.items()}
    return json.dumps({"info": {"name": name, "version": "x"}, "releases": files, "urls": [], "vulnerabilities": []}).encode()


def pypi_file(*, yanked: bool = False) -> dict[str, object]:
    return {"filename": "x.whl", "url": "https://files.pythonhosted.org/x.whl", "yanked": yanked, "yanked_reason": "secret why"}


def test_a_pypi_publication_returns_only_versions_and_their_state(rig: Rig) -> None:
    """Fable M4: a version is yanked only when it has files and all are; no file, URL or yank reason leaves the Gateway;
    a version outside the canonical grammar is counted, never shown."""
    page = pypi_page(
        **{
            "2_32_3": [pypi_file(), pypi_file(yanked=True)],
            "2_32_0": [pypi_file(yanked=True)],
            "2_0_0": [],
            "1.0-beta": [pypi_file()],
        }
    )
    rig.transport.inner = FixtureTransport.controls([("GET", "https://pypi.org/pypi/requests/json", None, 200, page)], label="pypi")
    assert rig.open()[0] == 200
    body = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "name": "requests"}
    for _ in range(2):
        status, answer = rig.post(PYPI_ROUTE, body)
        summary = json.loads(base64.b64decode(answer["body_b64"]))
        assert status == 200 and summary == {
            "name": "requests",
            "versions": {"2.32.3": "available", "2.32.0": "yanked", "2.0.0": "no_files"},
            "dropped": 1,
        }
        assert "pythonhosted" not in json.dumps(answer) and "secret why" not in json.dumps(answer)
    assert len(rig.transport.calls) == 1  # the second is the `pypi-summary` cache kind


def test_pypi_caches_only_the_validated_summary_and_keeps_its_observation_time(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    raw = pypi_page(**{"2_32_3": [pypi_file()]})
    page = raw.ljust(16 * 1024 * 1024, b" ")
    query = b"/pypi/requests/json"
    cache = rig.routes.cache
    cache.record_observation("pypi", query, pypi_page(**{"0_1": [pypi_file()]}), rig.clock[0])
    rig.transport.inner = FixtureTransport.controls([("GET", "https://pypi.org/pypi/requests/json", None, 200, page)], label="pypi")
    assert rig.open()[0] == 200
    observed_ms = rig.clock[0]
    parsed_pages = []
    parse = dr._json_object

    def count_pages(data: bytes):
        if data == page:
            parsed_pages.append(len(data))
        return parse(data)

    monkeypatch.setattr(dr, "_json_object", count_pages)
    body = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(observed_ms + 5_000), "name": "requests"}
    summary = {"name": "requests", "versions": {"2.32.3": "available"}, "dropped": 0}
    cold_status, cold = rig.post(PYPI_ROUTE, body)
    assert cold_status == 200 and cold["source"] == "upstream" and cold["sends"] == 1
    assert json.loads(base64.b64decode(cold["body_b64"])) == summary
    stored = cache.observation("pypi-summary", query)
    assert stored is not None and stored[0] == observed_ms and json.loads(stored[1]) == summary
    rig.clock[0] += 1_000
    warm_status, warm = rig.post(PYPI_ROUTE, body)
    assert warm_status == 200 and warm["source"] == "cache" and warm["sends"] == 0
    assert warm["observed_utc"] == cold["observed_utc"] == dr.format_utc(observed_ms)
    assert warm["body_b64"] == cold["body_b64"]
    assert parsed_pages == [len(page)]


@pytest.mark.parametrize(
    "poisoned",
    [
        b'{"name":"another-project","versions":{"1.0":"available"},"dropped":0}',
        b'{"name":"requests","versions":{"1.0":"https://untrusted.invalid/"},"dropped":0}',
        b'{"name":"requests","versions":{"not-a-version":"available"},"dropped":0}',
        b'{"name":"requests","versions":{"1.0":[]},"dropped":0}',
        b'{"name":"requests","versions":{"1.0":' + b"[" * 50000 + b"]" * 50000 + b'},"dropped":0}',
        b'{"name":"requests","versions":{},"dropped":true}',
        b'{"name":"requests","versions":{},"dropped":5001}',
        b'{"name":"requests","versions":{},"dropped":0,"extra":"unexpected"}',
        b'{"name":"requests","versions":{},"dropped":0}'.ljust(512 * 1024, b" "),
    ],
    ids=["wrong-name", "bad-state", "bad-version", "unhashable-state", "nested", "bool-count", "too-many", "extra-key", "too-large"],
)
def test_pypi_does_not_serve_an_invalid_cached_summary(rig: Rig, poisoned: bytes) -> None:
    query = b"/pypi/requests/json"
    rig.routes.cache.record_observation("pypi-summary", query, poisoned, rig.clock[0])
    raw = pypi_page(**{"2_32_3": [pypi_file()]})
    rig.transport.inner = FixtureTransport.controls([("GET", "https://pypi.org/pypi/requests/json", None, 200, raw)], label="pypi")
    assert rig.open()[0] == 200
    body = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "name": "requests"}
    status, answer = rig.post(PYPI_ROUTE, body)
    assert status == 200 and answer["source"] == "upstream" and answer["sends"] == 1
    assert json.loads(base64.b64decode(answer["body_b64"]))["versions"] == {"2.32.3": "available"}


@pytest.mark.parametrize(
    "page",
    [
        pypi_page("urllib3", **{"1_0": [pypi_file()]}),  # another project's page
        b'{"info": {"name": "requests"}, "releases": []}',
        b"<html>not json</html>",
        b'{"info":{"name":"requests"},"releases":' + b"[" * 50000 + b"]" * 50000 + b"}",
    ],
    ids=["wrong-name", "wrong-shape", "not-json", "nested"],
)
def test_a_pypi_page_that_is_not_this_projects_is_unknown_and_never_cached(rig: Rig, page: bytes) -> None:
    rig.transport.inner = FixtureTransport.controls([("GET", "https://pypi.org/pypi/requests/json", None, 200, page)] * 2, label="pypi")
    assert rig.open()[0] == 200
    body = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "name": "requests"}
    for _ in range(2):
        status, answer = rig.post(PYPI_ROUTE, body)
        assert (status, answer["status"], answer["reason"]) == (200, "unknown", "invalid_reply")
    assert len(rig.transport.calls) == 2


@pytest.mark.parametrize("mode", ["expired", "future", "out-of-range"])
def test_pypi_ignores_a_summary_with_an_expired_or_invalid_observation_time(rig: Rig, mode: str) -> None:
    query = b"/pypi/requests/json"
    old = b'{"dropped":0,"name":"requests","versions":{"0.1":"available"}}'
    now = rig.clock[0]
    observed_time = {"expired": now, "future": now + 1, "out-of-range": 10**40}[mode]
    rig.routes.cache.record_observation("pypi-summary", query, old, observed_time)
    if mode == "expired":
        rig.clock[0] += 24 * 3_600_000
    page = pypi_page(**{"2_32_3": [pypi_file()]})
    rig.transport.inner = FixtureTransport.controls([("GET", "https://pypi.org/pypi/requests/json", None, 200, page)], label="pypi")
    assert rig.open()[0] == 200
    body = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "name": "requests"}
    status, answer = rig.post(PYPI_ROUTE, body)
    assert status == 200 and answer["source"] == "upstream" and answer["sends"] == 1
    assert json.loads(base64.b64decode(answer["body_b64"]))["versions"] == {"2.32.3": "available"}


def test_a_pypi_decoder_recursion_failure_is_unknown_and_uncached(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    page = b'{"info":{"name":"requests"},"releases":{}}'
    loads = dr.json.loads

    def decode(data: str | bytes):
        if data == page:
            raise RecursionError("decoder reached its nesting limit")
        return loads(data)

    monkeypatch.setattr(dr.json, "loads", decode)
    rig.transport.inner = FixtureTransport.controls([("GET", "https://pypi.org/pypi/requests/json", None, 200, page)] * 2, label="pypi")
    assert rig.open()[0] == 200
    body = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000), "name": "requests"}
    for _ in range(2):
        status, answer = rig.post(PYPI_ROUTE, body)
        assert (status, answer["status"], answer["reason"], answer["sends"]) == (200, "unknown", "invalid_reply", 1)


def test_a_pypi_publication_repeats_the_name_grammar_and_the_per_name_deny(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(DependencyPolicy, "private_denies", lambda self, group: group == "pypi.corp-billing")
    assert rig.open()[0] == 200
    common = {"action": "pypi_publication", "run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000)}
    assert rig.post(PYPI_ROUTE, {**common, "name": "corp-billing"})[1]["rule_id"] == "private_group"
    assert rig.post(PYPI_ROUTE, {**common, "name": "Requests"})[1]["rule_id"] == "coordinate_rejected"
    assert rig.post(MAVEN_ROUTE, {**common, "name": "requests"})[1]["rule_id"] == "action_malformed"
    assert rig.transport.calls == []


def test_a_python_name_the_policy_does_not_list_is_refused_by_the_gateway_itself(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP1 review minor 1: Python has no direct or verified-Central origin, so a signed request for an unlisted name is
    refused at both handlers before anything is reserved."""
    monkeypatch.setattr(DependencyPolicy, "publicly_listed", lambda self, group: group == "pypi.idna")
    assert rig.open()[0] == 200
    common = {"run_id": "a" * 32, "deadline_utc": dr.format_utc(rig.clock[0] + 5_000)}
    lookup = rig.post(PYPI_ROUTE, {**common, "action": "pypi_publication", "name": "requests"})
    batch = _pypi_batch(rig, [{"name": "idna", "version": "3.10"}, {"name": "requests", "version": "2.32.3"}])
    for status, reply in (lookup, batch):
        assert (status, reply["rule_id"], reply["sends"]) == (403, "unlisted_name", 0)
    assert rig.transport.calls == []


# Plan 12.18 Task 5: the archive (JAR) action


def _jar(entries: dict[str, bytes], *, pad: int = 0) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for name, data in {**entries, **({"pad.bin": b"\0" * pad} if pad else {})}.items():
            archive.writestr(zipfile.ZipInfo(name), data)
    return out.getvalue()


LIB = ("com.fasterxml.jackson.core", "jackson-core", "2.20.0")
SMALL_JAR = _jar({"com/fasterxml/jackson/core/JsonFactory.class": b"one"})


def _archive_url(group: str = LIB[0], artifact: str = LIB[1], version: str = LIB[2]) -> str:
    return _central(group, artifact, version).removesuffix(".pom") + ".jar"


def _serve_jar(rig: Rig, jar: bytes, *, sidecar: bytes | None = None, url: str = "", status: int = 200, sidecar_status: int = 200) -> str:
    url = url or _archive_url()
    controls = [
        *CONTROLS,
        ("GET", url, None, status, jar),
        ("GET", url + ".sha1", None, sidecar_status, _sha1(jar) if sidecar is None else sidecar),
    ]
    rig.transport.inner = FixtureTransport.controls(controls, label="test controls")
    return url


def _archive(rig: Rig, identity: tuple[str, str, str] = LIB, **extra: object):
    body = {
        "action": "archive",
        "run_id": "a" * 32,
        "deadline_utc": dr.format_utc(rig.clock[0] + 5_000),
        "group": identity[0],
        "artifact": identity[1],
        "version": identity[2],
        **extra,
    }
    return rig.post(MAVEN_ROUTE, body)


def _entries(rig: Rig) -> dict[str, str]:
    client = rig.routes.cache._client
    assert isinstance(client, InMemoryCacheClient)
    return client.values


def test_a_jar_over_one_mebibyte_is_reduced_to_facts_and_its_bytes_are_never_kept(rig: Rig) -> None:
    jar = _jar({"com/fasterxml/jackson/core/JsonFactory.class": b"one"}, pad=1024 * 1024 + 1)
    url = _serve_jar(rig, jar)
    rig.open()
    status, reply = _archive(rig)
    assert (status, reply["status"], reply["source"], reply["sends"]) == (200, "verified", "central", 2)
    assert reply["sha256"] == hashlib.sha256(jar).hexdigest()
    facts = base64.b64decode(reply["body_b64"])
    assert reply["facts_sha256"] == hashlib.sha256(facts).hexdigest()
    assert set(load_facts(facts).classes) == {"com.fasterxml.jackson.core"}
    assert rig.transport.calls == [url + ".sha1", url]  # the sidecar first: an unusable one costs no JAR
    assert (_run(rig)["ops"], _run(rig)["sends"]) == ("1", "2")
    assert all(len(value) < 10_000 for value in _entries(rig).values())
    status, again = _archive(rig)
    assert (again["status"], again["source"], again["sends"], again["body_b64"]) == ("verified", "cache", 0, reply["body_b64"])
    assert (_run(rig)["ops"], _run(rig)["sends"]) == ("1", "2") and len(rig.transport.calls) == 2


def test_a_restarted_gateway_serves_the_stored_facts_without_a_send(rig: Rig) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    first = _archive(rig)[1]
    calls = len(rig.transport.calls)
    later = replace(rig.routes, cache=DependencyCache(client=rig.routes.cache._client, wall_ms=lambda: rig.clock[0] + 90 * 86_400_000))
    server, thread = _serve(later, replace(_config(), dependency_attestation=later.attestation))
    try:
        restarted = Rig(server.server_address[1], later, rig.transport, rig.scripts, rig.clock)
        reply = _archive(restarted)[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert (reply["source"], reply["sha256"], reply["body_b64"]) == ("cache", first["sha256"], first["body_b64"])
    assert len(rig.transport.calls) == calls


@pytest.mark.parametrize("version", ["1.0-SNAPSHOT", "1.0-snapshot", "LATEST", "RELEASE", "1.0-20261221.101500-3", "SNAPSHOT"])
def test_a_version_that_names_no_fixed_release_is_refused_before_a_charge(rig: Rig, version: str) -> None:
    rig.open()
    status, reply = _archive(rig, (LIB[0], LIB[1], version))
    assert (status, reply["rule_id"]) == (400, "release_required")
    assert rig.transport.calls == [] and _run(rig)["ops"] == "0"


@pytest.mark.parametrize("version", ["[1.0,2.0)", "1.0,2.0", "(,1.0]", "../1.0", "${v}"])
def test_a_version_range_or_expression_is_refused_before_a_charge(rig: Rig, version: str) -> None:
    rig.open()
    status, reply = _archive(rig, (LIB[0], LIB[1], version))
    assert (status, reply["rule_id"]) == (400, "coordinate_rejected")
    assert rig.transport.calls == [] and _run(rig)["ops"] == "0"


@pytest.mark.parametrize(
    "extra", [{"url": "https://evil.test/a.jar"}, {"filename": "a-sources.jar"}, {"classifier": "sources"}, {"cache_only": True}]
)
def test_the_caller_supplies_a_coordinate_and_nothing_else(rig: Rig, extra: dict[str, object]) -> None:
    rig.open()
    assert _archive(rig, **extra)[1]["rule_id"] == "action_malformed"
    assert rig.transport.calls == []


def test_a_private_or_python_group_never_reaches_the_archive_host(rig: Rig) -> None:
    rig.open()
    assert _archive(rig, ("com.acme.billing", "core", "1.0"))[1]["rule_id"] == "private_group"
    assert _archive(rig, ("pypi.requests", "core", "1.0"))[1]["rule_id"] == "reserved_group"
    assert rig.transport.calls == [] and _run(rig)["ops"] == "0"


@pytest.mark.parametrize(
    ("served", "reason", "calls"),
    [
        ({"sidecar_status": 404}, "sidecar_unusable", 1),
        ({"sidecar": b"not a digest"}, "sidecar_unusable", 1),
        ({"sidecar": b"0" * 40}, "sidecar_mismatch", 2),
        ({"status": 404}, "http_404", 2),
        ({"status": 302}, "http_302", 2),
        ({"jar": b"<html>gone</html>"}, "archive_malformed", 2),
        ({"jar": SMALL_JAR[:-1]}, "archive_malformed", 2),
    ],
)
def test_an_unusable_jar_is_unknown_and_leaves_no_entry(rig: Rig, served: dict[str, object], reason: str, calls: int) -> None:
    _serve_jar(rig, served.pop("jar", SMALL_JAR), **served)  # type: ignore[arg-type]
    rig.open()
    before = dict(_entries(rig))
    status, reply = _archive(rig)
    assert (status, reply["status"], reply["reason"]) == (200, "unknown", reason)
    assert len(rig.transport.calls) == calls and _entries(rig) == before
    assert "body_b64" not in reply


@pytest.mark.parametrize(
    ("name", "value", "reason"), [("MAX_ENTRIES", 0, "archive_too_many_entries"), ("MAX_FACTS_BYTES", 10, "facts_too_large")]
)
def test_an_archive_past_a_cap_is_unknown_and_leaves_no_entry(rig: Rig, monkeypatch, name: str, value: int, reason: str) -> None:
    monkeypatch.setattr(archive_facts, name, value)
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    assert _archive(rig)[1]["reason"] == reason
    assert _entries(rig) == {}


def test_cancellation_between_the_sidecar_and_the_jar_stops_before_the_jar(rig: Rig) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    exchange = rig.transport.exchange

    def cancelling(destination: Destination, *, deadline: float) -> Reply:
        reply = exchange(destination, deadline=deadline)
        rig.routes.state.cancel(run_id="a" * 32, incarnation=rig.routes.attestation.incarnation, deadline_ms=rig.clock[0] + 5_000)
        return reply

    rig.transport.exchange = cancelling  # type: ignore[method-assign]
    status, reply = _archive(rig)
    assert (status, reply["rule_id"]) == (403, "cancelled")
    assert len(rig.transport.calls) == 1 and _entries(rig) == {}


def test_the_send_cap_stops_before_the_jar(rig: Rig) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    _run(rig)["sends"] = str(POLICY.max_sends_per_run - 1)
    status, reply = _archive(rig)
    assert (status, reply["rule_id"], len(rig.transport.calls)) == (429, "sends_cap", 1)


def _keys(rig: Rig, part: str) -> list[str]:
    return [key for key in _entries(rig) if part in key]


@pytest.mark.parametrize("damage", ["", "not base64!", base64.b64encode(b'{"schema":"x"}').decode()])
def test_damaged_facts_are_a_miss_and_are_replaced_from_the_same_jar(rig: Rig, damage: str) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    good = _archive(rig)[1]
    (content,) = _keys(rig, ":jar:")
    _entries(rig)[content] = damage
    again = _archive(rig)[1]
    assert (again["source"], again["body_b64"]) == ("central", good["body_b64"])
    assert _archive(rig)[1]["source"] == "cache"


@pytest.mark.parametrize("damage", ["", "x", "0" * 64, ":".join(["0" * 64] * 2)])
def test_a_damaged_pointer_never_serves_another_jars_facts(rig: Rig, damage: str) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    good = _archive(rig)[1]
    (pointer,) = _keys(rig, "jarptr:")
    _entries(rig)[pointer] = damage
    reply = _archive(rig)[1]
    if damage.count(":") == 1:  # a well-formed pointer to another digest: this JAR differs from the recorded original
        assert (reply["status"], reply["reason"]) == ("unknown", "artifact_digest_drift")
    else:
        assert (reply["status"], reply["body_b64"]) == ("verified", good["body_b64"])


def test_a_changed_jar_is_reported_as_drift_and_its_coordinate_is_left_alone_for_a_day(rig: Rig) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    original = _archive(rig)[1]
    (content,) = _keys(rig, ":jar:")
    kept = _entries(rig).pop(content)
    _serve_jar(rig, _jar({"com/fasterxml/jackson/core/Other.class": b"two"}))
    drifted = _archive(rig)[1]
    assert (drifted["status"], drifted["reason"], "body_b64" in drifted) == ("unknown", "artifact_digest_drift", False)
    (quarantine,) = _keys(rig, "quarantine:jar:")
    assert rig.routes.cache._client.expiry_ms[quarantine] == 24 * 3_600_000  # type: ignore[attr-defined]
    calls = len(rig.transport.calls)
    assert _archive(rig)[1]["reason"] == "artifact_digest_drift" and len(rig.transport.calls) == calls  # nothing is sent meanwhile
    _entries(rig)[content] = kept
    served = _archive(rig)[1]
    assert (served["status"], served["sha256"], served["drift"]) == ("verified", original["sha256"], True)
    del _entries(rig)[quarantine]
    assert "drift" not in _archive(rig)[1]


def test_other_bytes_are_drift_even_when_they_are_no_archive(rig: Rig) -> None:
    """The projection error was returned first, so nothing was quarantined and the release was fetched again (Codex on Task 5)."""
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    original = _archive(rig)[1]
    (content,) = _keys(rig, ":jar:")
    kept = _entries(rig).pop(content)
    _serve_jar(rig, b"no archive at all")
    reply = _archive(rig)[1]
    assert (reply["status"], reply["reason"]) == ("unknown", "artifact_digest_drift")
    assert len(_keys(rig, "quarantine:jar:")) == 1
    calls = len(rig.transport.calls)
    assert _archive(rig)[1]["reason"] == "artifact_digest_drift" and len(rig.transport.calls) == calls
    _entries(rig)[content] = kept
    assert (_archive(rig)[1]["sha256"], _archive(rig)[1]["drift"]) == (original["sha256"], True)


def test_a_race_that_stored_another_jar_first_serves_that_original_and_says_so(rig: Rig) -> None:
    _serve_jar(rig, SMALL_JAR)
    rig.open()
    exchange = rig.transport.exchange
    other = _jar({"com/fasterxml/jackson/core/Other.class": b"two"})
    first = archive_facts.dump_facts(archive_facts.project_archive(other))

    def racing(destination: Destination, *, deadline: float) -> Reply:
        if destination.path.endswith(".jar"):
            assert rig.routes.cache.fill_archive(*LIB, hashlib.sha256(other).hexdigest(), first) == "filled"
        return exchange(destination, deadline=deadline)

    rig.transport.exchange = racing  # type: ignore[method-assign]
    reply = _archive(rig)[1]
    assert (reply["status"], reply["sha256"], reply["drift"]) == ("verified", hashlib.sha256(other).hexdigest(), True)
    assert base64.b64decode(reply["body_b64"]) == first
