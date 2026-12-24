"""Plan 12.17 Task 2, S6: the host dependency client against the real Gateway handler over loopback HTTP (L1 host side,
P1, R1 host side), and the stricter `gateway_post` framing it relies on."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone

import pytest
from pydantic import SecretStr

from context_engine.maven_model import coordinate, project_pom
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context import dependency_client as dc
from optimus.guardrails.permissions import ExecutionMode
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.usage import savings_report
from optimus.usage.savings_report import ReportTransportError, gateway_post
from optimus_security import dependency_attestation as da
from optimus_security.dependency_policy import ADVISORY_ROUTE, MAVEN_ROUTE, PYPI_ROUTE, PolicyOff, parse_policy
from tests.unit.optimus_gateway import test_dependency_routes as routes_test
from tests.unit.optimus_gateway.test_dependency_routes import KEY, POLICY, SHARED_SECRET, Rig, _run

rig = pytest.fixture(name="rig")(routes_test.rig.__wrapped__)

BOOT = {"group": "org.springframework.boot", "artifact": "spring-boot", "version": "4.1.3", "cache_only": False}


def _settings(rig: Rig, identity: str | None = None) -> OptimusGatewaySettings:
    return OptimusGatewaySettings(
        gateway_url=f"http://127.0.0.1:{rig.port}",
        optimus_api_key=SecretStr(SHARED_SECRET),
        gateway_identity=identity or rig.routes.attestation.digest,
    )


def _client(rig: Rig, *, binding=None, guard="enabled", offset: list[float] | None = None, **kwargs) -> dc.DependencyClient:
    if binding is None:
        binding = da.LaunchBinding.compose(identity_digest=rig.routes.attestation.digest, policy=POLICY, hmac_key=KEY)
    if guard == "enabled":
        guard = PreToolGuard.for_workspace(workspace_root=".", allowed_network_hosts=(), public_metadata_enabled=True)
    shift = offset if offset is not None else [0.0]
    return dc.DependencyClient(
        binding=binding,
        settings=_settings(rig),
        guard=guard,
        monotonic=lambda: time.monotonic() + shift[0],
        wall_ms=lambda: rig.clock[0] + int(shift[0] * 1000),
        **kwargs,
    )


def _open(client: dc.DependencyClient, mode: ExecutionMode = ExecutionMode.AGENT) -> dc.DependencyRun:
    return client.open_run(session_id="s", mode=mode)


def test_a_run_attests_pins_signs_and_reads_through_the_gateway(rig: Rig) -> None:
    run = _open(_client(rig))
    assert len(run.run_id) == 32 and _run(rig, run.run_id)["incarnation"] == rig.routes.attestation.incarnation
    reply = run.call(MAVEN_ROUTE, "model", BOOT, phase="automatic", origin="listed")
    assert (reply["status"], reply["source"], reply["sends"]) == ("verified", "central", 2)
    assert run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")["source"] == "cache"


def test_after_cancel_nothing_starts_and_the_gateway_run_is_cancelled(rig: Rig) -> None:
    run = _open(_client(rig))
    run.cancel()
    assert _run(rig, run.run_id)["cancelled"] == "1"
    with pytest.raises(dc.DependencyStop, match="dependency.cancelled"):
        run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")
    assert rig.transport.calls == []


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"expected_identity": "d" * 64, "tool_environ": {}, "hmac_key": KEY, "ephemeral_hmac": False}, "dependency.disabled"),
        (
            {
                "expected_identity": "d" * 64,
                "tool_environ": {"OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true"},
                "hmac_key": KEY,
                "ephemeral_hmac": False,
            },
            "dependency.policy_malformed",
        ),
        ({"expected_identity": None, "hmac_key": KEY, "ephemeral_hmac": False}, "dependency.launch_identity_unavailable"),
        ({"expected_identity": "d" * 64, "hmac_key": None, "ephemeral_hmac": False}, "dependency.launch_identity_unavailable"),
        ({"expected_identity": "d" * 64, "hmac_key": KEY, "ephemeral_hmac": True}, "dependency.launch_identity_unavailable"),
    ],
)
def test_a_launch_that_did_not_compose_its_gateway_keeps_the_surface_off(kwargs: dict, reason: str) -> None:
    environ = {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "none",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "10",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "20",
    }
    assert dc.launch_binding(**{"tool_environ": environ, **kwargs}) == reason
    bound = dc.launch_binding(expected_identity="d" * 64, tool_environ=environ, hmac_key=KEY, ephemeral_hmac=False)
    assert isinstance(bound, da.LaunchBinding) and bound.policy == parse_policy(environ)
    assert KEY.hex() not in repr(bound) and bound.request_key.hex() not in repr(bound)


class _NoPost:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        raise AssertionError("no request may be sent")


@pytest.mark.parametrize(
    ("binding", "guard", "reason"),
    [
        ("dependency.launch_identity_unavailable", "enabled", "dependency.launch_identity_unavailable"),
        (None, None, "dependency.guard_missing"),
    ],
)
def test_without_a_binding_or_a_guard_nothing_is_sent(rig: Rig, binding, guard, reason: str) -> None:
    factory = _NoPost()
    with pytest.raises(dc.DependencyStop, match=reason):
        _open(_client(rig, binding=binding, guard=guard, post_factory=factory))
    assert factory.calls == 0


def test_a_guard_denial_stops_before_any_dependency_request(rig: Rig) -> None:
    with pytest.raises(dc.DependencyStop, match="dependency.denied:mode.plan.no_public_metadata"):
        _open(_client(rig), ExecutionMode.PLAN)
    disabled = PreToolGuard.for_workspace(workspace_root=".", allowed_network_hosts=())
    with pytest.raises(dc.DependencyStop, match="dependency.denied:deny.public_metadata.disabled"):
        _open(_client(rig, guard=disabled))
    assert rig.scripts.hashes == {} and rig.transport.calls == []


def test_another_policy_another_key_or_an_old_gateway_is_refused_at_attestation(rig: Rig) -> None:
    other = parse_policy({**_policy_env(), "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "9"})
    for binding, reason in (
        (da.LaunchBinding.compose(identity_digest=rig.routes.attestation.digest, policy=other, hmac_key=KEY), "policy_mismatch"),
        (da.LaunchBinding.compose(identity_digest=rig.routes.attestation.digest, policy=POLICY, hmac_key=b"o" * 32), "attestation"),
    ):
        with pytest.raises(dc.DependencyStop, match=reason):
            _open(_client(rig, binding=binding))
    assert rig.scripts.hashes == {}


def _policy_env() -> dict[str, str]:
    return {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev,pypi.org",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,pypi",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "10",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "20",
    }


def test_the_policy_env_matches_the_rig() -> None:
    assert parse_policy(_policy_env()) == POLICY


def test_a_gateway_without_the_versioned_identity_is_unsupported(rig: Rig) -> None:
    config = replace(routes_test._config(), dependency_attestation=None)
    server, thread = routes_test._serve(None, config)
    try:
        old = replace(rig, port=server.server_address[1])
        with pytest.raises(dc.DependencyStop, match="dependency.attestation_unsupported"):
            _open(_client(old))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_the_automatic_phase_ends_five_seconds_after_the_run_starts_and_sends_nothing_after(rig: Rig) -> None:
    offset = [0.0]
    run = _open(_client(rig, offset=offset))
    offset[0] = dc.AUTOMATIC_SECONDS + 0.01
    with pytest.raises(dc.DependencyStop, match="dependency.deadline"):
        run.call(MAVEN_ROUTE, "model", BOOT, phase="automatic", origin="listed")
    assert rig.transport.calls == [] and _run(rig, run.run_id)["ops"] == "0"
    rig.clock[0] += int(offset[0] * 1000)
    assert run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")["status"] == "verified"  # the explicit allowance remains


def test_the_explicit_allowance_is_spent_across_reads(rig: Rig) -> None:
    offset = [0.0]
    client = _client(rig, offset=offset)
    run = _open(client)
    run._explicit_left = 0.0  # as if 30 s of explicit reads had already run
    with pytest.raises(dc.DependencyStop, match="dependency.deadline"):
        run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")
    assert rig.transport.calls == []


def test_a_gateway_refusal_is_a_fixed_code_and_never_echoes_the_key(rig: Rig) -> None:
    run = _open(_client(rig))
    run._admit = lambda *args: None  # the host refuses a private group first; this shows the Gateway repeats it (D1)
    with pytest.raises(dc.DependencyStop) as stopped:
        run.call(MAVEN_ROUTE, "model", {**BOOT, "group": "com.acme.billing"}, phase="explicit")
    assert stopped.value.reason == "dependency.gateway:private_group"
    assert SHARED_SECRET not in str(stopped.value)


# gateway_post framing (F5) -------------------------------------------------------------------------------------------


@pytest.fixture
def raw_server() -> Iterator:
    """``serve(*replies)`` answers one connection per reply, in order, with exactly those bytes; returns the port."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve(*replies: bytes) -> int:
        def run() -> None:
            for reply in replies:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                with connection:
                    connection.recv(65536)
                    try:
                        connection.sendall(reply)
                    except OSError:
                        continue  # PR #872 Linux CI: a client that stops at its bound resets this one; serve the next

        threading.Thread(target=run, daemon=True).start()
        return listener.getsockname()[1]

    yield serve
    listener.close()


def _reply(*headers: str, body: bytes = b"{}") -> bytes:
    return ("HTTP/1.1 200 OK\r\n" + "".join(f"{h}\r\n" for h in headers) + "\r\n").encode() + body


@pytest.mark.parametrize(
    "reply",
    [
        _reply(),  # no Content-Length
        _reply("Content-Length: 2", "Content-Length: 2"),
        _reply("Content-Length: 2", "Content-Length: 3"),
        _reply("Content-Length: 2", "Transfer-Encoding: identity"),
        _reply("Content-Length: +2"),
    ],
)
def test_gateway_post_refuses_any_reply_framing_but_one_content_length(raw_server, reply: bytes) -> None:
    port = raw_server(reply)
    settings = OptimusGatewaySettings(gateway_url=f"http://127.0.0.1:{port}", optimus_api_key=SecretStr("k"))
    with pytest.raises(ReportTransportError, match="malformed"):
        gateway_post(settings, timeout=3)(b"{}")


def test_gateway_post_reads_one_length_and_honours_a_larger_reply_bound(raw_server) -> None:
    big = b'"' + b"x" * savings_report.urc.MAX_RESPONSE_BYTES + b'"'
    port = raw_server(_reply(f"Content-Length: {len(big)}", body=big), _reply(f"Content-Length: {len(big)}", body=big))
    settings = OptimusGatewaySettings(gateway_url=f"http://127.0.0.1:{port}", optimus_api_key=SecretStr("k"))
    with pytest.raises(ReportTransportError, match="too_large"):
        gateway_post(settings, timeout=3)(b"{}")
    assert gateway_post(settings, timeout=3, max_reply_bytes=dc.MAX_REPLY_BYTES)(b"{}")[0] == 200


@pytest.mark.parametrize("headers", [{"Authorization": "x"}, {"content-length": "1"}, {"X-A": "a\r\nX-B: b"}, {"X A": "a"}])
def test_gateway_post_refuses_extra_headers_that_replace_or_inject(headers: dict[str, str]) -> None:
    settings = OptimusGatewaySettings(gateway_url="http://127.0.0.1:9", optimus_api_key=SecretStr("k"))
    with pytest.raises(ValueError, match="extra headers"):
        gateway_post(settings, timeout=1)(b"{}", headers=headers)


def test_a_cancel_never_waits_behind_the_fetch_slots(rig: Rig) -> None:
    run = _open(_client(rig))
    for _ in range(dc.CONCURRENT_REQUESTS):
        assert run._slots.acquire(timeout=0)
    started = time.monotonic()
    run.cancel()
    assert time.monotonic() - started < dc.OPEN_SECONDS and _run(rig, run.run_id)["cancelled"] == "1"


def test_a_result_that_arrives_after_cancel_is_discarded(rig: Rig) -> None:
    holder: dict[str, dc.DependencyRun] = {}

    def factory(settings, **kwargs):
        post = gateway_post(settings, **kwargs)

        def cancelling(raw: bytes, **call):
            reply = post(raw, **call)
            if b'"action":"model"' in raw:
                holder["run"].cancel()  # the cancel lands while the model reply is in flight
            return reply

        return cancelling

    holder["run"] = run = _open(_client(rig, post_factory=factory))
    with pytest.raises(dc.DependencyStop, match="dependency.cancelled"):
        run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")
    assert _run(rig, run.run_id)["cancelled"] == "1"


def test_overlapping_explicit_reads_spend_the_allowance_once(rig: Rig) -> None:
    signed: list[bytes] = []
    offset = [0.0]
    nested = [False]
    holder: dict[str, dc.DependencyRun] = {}

    def factory(settings, **kwargs):
        post = gateway_post(settings, **kwargs)

        def slow(raw: bytes, **call):
            signed.append(raw)
            if b'"action":"model"' in raw:
                offset[0] += 10.0  # each read takes ten seconds
                if not nested[0]:
                    nested[0] = True
                    holder["run"].call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")  # overlaps the first
            return post(raw, **call)

        return slow

    holder["run"] = run = _open(_client(rig, offset=offset, post_factory=factory))
    run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")
    assert run._explicit_left == pytest.approx(dc.EXPLICIT_SECONDS - 20.0, abs=1.0)  # 20 s of union, not 30 s of sums
    first, second = (json.loads(raw)["deadline_utc"] for raw in signed if b'"action":"model"' in raw)
    assert first == second  # the overlapping read, started 10 s later, signs the same end: t0 + 30 s, not t0 + 40 s
    assert abs(_epoch_ms(first) - (rig.clock[0] + 30_000)) < 1_000


JACKSON = {"group": "com.fasterxml.jackson.core", "artifact": "jackson-core", "version": "2.20.0", "cache_only": False}
APP = coordinate("com.example.app", "app", "1.0.0")
_HEAD = '<?xml version="1.0" encoding="UTF-8"?><project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'


def _app(parent: tuple[str, str, str], body: str = "") -> bytes:
    group, artifact, version = parent
    return (
        f"{_HEAD}<parent><groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version></parent>"
        f"<groupId>com.example.app</groupId><artifactId>app</artifactId><version>1.0.0</version>{body}</project>"
    ).encode()


BOM_PARENT = ("org.springframework.boot", "spring-boot-dependencies", "4.1.3")
BOM_FIELDS = {"group": BOM_PARENT[0], "artifact": BOM_PARENT[1], "version": BOM_PARENT[2], "cache_only": False}
JACKSON_UNVERSIONED = (
    "<dependencies><dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-core</artifactId>"
    "</dependency></dependencies>"
)
APP_POM = _app(BOM_PARENT, JACKSON_UNVERSIONED)  # the version comes from the verified BOM's management
OSV_JACKSON = {"identities": [{"group": "com.fasterxml.jackson.core", "artifact": "jackson-core", "version": "2.20.0"}]}


def test_an_identity_needs_its_origin_before_any_request(rig: Rig) -> None:
    run = _open(_client(rig))
    for fields, origin in (
        (JACKSON, None),
        (JACKSON, "listed"),  # not a publicly listed group
        (JACKSON, "direct"),  # no grant: the policy does not allow a direct coordinate
        (JACKSON, "verified_central"),  # no registered closure needs it
        ({**BOOT, "group": "com.acme.billing"}, "listed"),  # a private group is never looked up
        ({**BOOT, "version": "[4.0,)"}, "listed"),  # the host checks the whole selector, not only the group
        ({**BOOT, "artifact": "../x"}, "listed"),
    ):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "model", fields, phase="explicit", origin=origin)
    for identities in (OSV_JACKSON["identities"], "x", [3], []):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(ADVISORY_ROUTE, "osv_batch", {"identities": identities}, phase="explicit")
    assert rig.transport.calls == [] and _run(rig, run.run_id)["ops"] == "0"
    assert run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")["status"] == "verified"


def test_verified_central_is_exactly_what_the_registered_closure_needs_next(rig: Rig) -> None:
    run = _open(_client(rig))
    run.register_closure((APP,), {APP: APP_POM})
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # named only by the local parent reference
        run.call(
            MAVEN_ROUTE,
            "model",
            BOM_FIELDS,
            phase="explicit",
            origin="verified_central",
        )
    assert run.model_origin(BOM_FIELDS) == "listed" and run.model_origin(JACKSON) is None  # jackson: not needed yet
    assert run.call(MAVEN_ROUTE, "model", BOM_FIELDS, phase="explicit", origin="listed")["status"] == "verified"
    assert run.model_origin(JACKSON) == "verified_central"  # the verified BOM's management names exactly 2.20.0
    assert run.osv_admissible([{"group": "com.example.app", "artifact": "app", "version": "1.0.0"}]) == []  # a root never
    for fields in (
        {**JACKSON, "version": "2.19.0"},  # a changed version is not what the closure needs
        {**BOOT, "cache_only": False},  # an unrelated model: verified here, but nothing in the closure needs it
        {"group": "com.acme.app", "artifact": "app", "version": "1.0.0", "cache_only": False},  # the root is never fetched
    ):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "model", fields, phase="explicit", origin="verified_central")
    assert len(rig.transport.calls) == 2  # only the listed BOM and its sidecar
    assert run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="verified_central")["status"] == "verified"
    assert (
        run.osv_admissible([*OSV_JACKSON["identities"], {"group": "com.acme.billing", "artifact": "x", "version": "1"}])
        == (OSV_JACKSON["identities"])
    )
    run._admit("osv_batch", OSV_JACKSON, None, None)  # a node of this run's closure, declared by bytes the host holds


def test_a_jar_is_asked_for_only_when_this_run_holds_its_verified_pom(rig: Rig) -> None:
    run = _open(_client(rig))
    run._binding = replace(run._binding, policy=replace(POLICY, allow_direct_coordinate=True))
    jar = {name: JACKSON[name] for name in ("group", "artifact", "version")}
    listed = {name: BOOT[name] for name in ("group", "artifact", "version")}
    grant = run.grant_direct("archive", jar)
    for fields, more in ((jar, {}), (listed, {}), (jar, {"origin": "listed"}), (jar, {"origin": "direct", "grant": grant})):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # a listed group or a grant is not enough
            run.call(MAVEN_ROUTE, "archive", fields, phase="explicit", **more)
    assert rig.transport.calls == [] and _run(rig, run.run_id)["ops"] == "0"
    run.register_closure((APP,), {APP: APP_POM})
    run.call(MAVEN_ROUTE, "model", BOM_FIELDS, phase="explicit", origin="listed")
    assert not run.archive_admissible(jar)  # named by the verified BOM, but its own POM is not here yet
    run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="verified_central")
    routes_test._serve_jar(rig, routes_test.SMALL_JAR)
    assert run.archive_admissible(jar)
    assert run.call(MAVEN_ROUTE, "archive", jar, phase="explicit")["status"] == "verified"
    for fields in ({**jar, "version": "2.19.0"}, {**jar, "classifier": "sources"}, {**jar, "artifact": 3}, {"group": jar["group"]}):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "archive", fields, phase="explicit")
    assert rig.transport.calls[-1].endswith("jackson-core-2.20.0.jar")


def test_a_local_modules_jar_is_never_asked_for() -> None:
    descriptor = f"{_HEAD}<groupId>org.x</groupId><artifactId>lib</artifactId><version>1.0.0</version></project>".encode()
    local = coordinate("org.x", "lib", "1.0.0")
    provenance = dc._Provenance()
    provenance.add(local, project_pom(descriptor))
    assert provenance.published(local) and not provenance.published(coordinate("org.x", "lib", "2.0.0"))
    provenance.register((local,), {local: project_pom(descriptor)})  # Central has one too, but this build uses the module
    assert not provenance.published(local)


def test_a_direct_grant_is_one_use_for_exactly_its_action_and_selector(rig: Rig) -> None:
    run = _open(_client(rig))
    with pytest.raises(dc.DependencyStop, match="dependency.direct_disabled"):
        run.grant_direct("model", JACKSON)
    run._binding = replace(run._binding, policy=replace(POLICY, allow_direct_coordinate=True))  # the signed literal is unchanged
    for action, fields in (("model", {**JACKSON, "version": "2.19.0"}), ("publication", JACKSON)):
        grant = run.grant_direct("model", JACKSON)
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, action, fields, phase="explicit", origin="direct", grant=grant)
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # a mismatch spends it
            run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="direct", grant=grant)
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
        run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="direct")
    peek = run.grant_direct("model", {**JACKSON, "cache_only": True})
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # a grant for a cache peek never fetches
        run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="direct", grant=peek)
    grant = run.grant_direct("model", JACKSON)
    assert run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="direct", grant=grant)["status"] == "verified"
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # spent
        run.call(MAVEN_ROUTE, "model", JACKSON, phase="explicit", origin="direct", grant=grant)
    private = {**BOOT, "group": "com.acme.billing"}
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # a grant never reaches a private group
        run.call(MAVEN_ROUTE, "model", private, phase="explicit", origin="direct", grant=run.grant_direct("model", private))


def test_gateway_post_ends_at_the_callers_deadline_against_a_stalling_server() -> None:
    listener = socket.create_server(("127.0.0.1", 0))
    held: list[socket.socket] = []
    threading.Thread(target=lambda: held.append(listener.accept()[0]), daemon=True).start()
    settings = OptimusGatewaySettings(gateway_url=f"http://127.0.0.1:{listener.getsockname()[1]}", optimus_api_key=SecretStr("k"))
    started = time.monotonic()
    try:
        with pytest.raises(ReportTransportError, match="timeout"):
            gateway_post(settings, timeout=30)(b"{}", deadline=time.monotonic() + 0.5)
        assert time.monotonic() - started < 5
    finally:
        for connection in held:
            connection.close()
        listener.close()


def _epoch_ms(value: str) -> int:
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp() * 1000)


def test_an_open_lost_after_its_commit_stops_the_run_before_any_read(rig: Rig) -> None:
    rig.scripts.fail_after_commit = True
    with pytest.raises(dc.DependencyStop):
        _open(_client(rig))
    assert rig.transport.calls == []


def test_gateway_post_follows_no_redirect_ignores_proxies_and_keeps_secrets_out_of_errors(raw_server, monkeypatch, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9" if name != "NO_PROXY" else "")
    redirect = b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:9/elsewhere\r\nContent-Length: 2\r\n\r\n{}"
    port = raw_server(redirect)  # one connection is served; a followed redirect or a proxy would never reach it
    key = "sk-p1217-never-echoed"  # pragma: allowlist secret - a test value
    settings = OptimusGatewaySettings(gateway_url=f"http://127.0.0.1:{port}", optimus_api_key=SecretStr(key))
    status, _ = gateway_post(settings, timeout=5)(b"{}")
    assert status == 302
    closed = socket.create_server(("127.0.0.1", 0))
    dead = closed.getsockname()[1]
    closed.close()
    settings = OptimusGatewaySettings(gateway_url=f"http://127.0.0.1:{dead}", optimus_api_key=SecretStr(key))
    proof = "proof-p1217-never-echoed"
    with pytest.raises(ReportTransportError) as failed:
        gateway_post(settings, timeout=1)(b"{}", headers={da.PROOF_HEADER: proof})
    assert key not in caplog.text and proof not in caplog.text  # no diagnostic output carries the bearer or the proof
    assert proof not in repr(failed.value) and proof not in str(failed.value.__context__ or "")
    assert (
        key not in repr(failed.value) and str(dead) not in str(failed.value) and str(failed.value) in {"unreachable", "timeout"}
    )  # a fixed code only


def _provenance(local: bytes, *verified: bytes) -> dc._Provenance:
    provenance = dc._Provenance()
    provenance.register((APP,), {APP: project_pom(local)})
    for data in verified:
        model = project_pom(data)
        provenance.add(coordinate(model.group or "", model.artifact, model.version or ""), model)
    return provenance


def test_a_workspace_declaration_never_confers_public_provenance() -> None:
    """Fable CP1-fixes 1 / plan D1: a local parent, a local dependency and a local version stay out of the request."""
    corp = _provenance(_app(("com.example.build", "corp-parent", "9")))
    assert not corp.awaited(coordinate("com.example.build", "corp-parent", "9"))  # named only by the local parent
    secret = _provenance(
        _app(
            BOM_PARENT,
            "<dependencies><dependency><groupId>com.example.internal</groupId><artifactId>secret-sdk</artifactId>"
            "<version>3.1</version></dependency></dependencies>",
        ),
        routes_test.BOM,
    )
    assert not secret.awaited(coordinate("com.example.internal", "secret-sdk", "3.1"))  # named only by the local POM
    override = _provenance(
        _app(
            BOM_PARENT,
            "<dependencyManagement><dependencies><dependency><groupId>com.fasterxml.jackson.core</groupId>"
            "<artifactId>jackson-core</artifactId><version>2.20.0-acme7</version></dependency></dependencies>"
            "</dependencyManagement>" + JACKSON_UNVERSIONED,
        ),
        routes_test.BOM,
    )
    assert not override.awaited(coordinate("com.fasterxml.jackson.core", "jackson-core", "2.20.0-acme7"))  # a local version
    assert not override.awaited(coordinate("com.fasterxml.jackson.core", "jackson-core", "2.20.0"))  # and not what it replaced
    managed = _provenance(APP_POM, routes_test.BOM)
    assert managed.awaited(coordinate("com.fasterxml.jackson.core", "jackson-core", "2.20.0"))  # a verified BOM's version
    for provenance in (corp, secret, override, managed):
        assert not provenance.resolved(APP)  # the workspace's own identity is never an OSV identity
    assert not secret.resolved(coordinate("com.example.internal", "secret-sdk", "3.1"))  # a closure node only local bytes name
    assert not override.resolved(coordinate("com.fasterxml.jackson.core", "jackson-core", "2.20.0-acme7"))
    jackson = coordinate("com.fasterxml.jackson.core", "jackson-core", "2.20.0")
    assert managed.resolved(jackson)  # a node a verified BOM names is an OSV identity
    shadow = dc._Provenance()  # the workspace builds its own copy of that exact identity as a module
    shadow.register(
        (APP,),
        {
            APP: project_pom(APP_POM),
            jackson: project_pom(
                f"{_HEAD}<groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-core</artifactId>"
                "<version>2.20.0</version></project>".encode()
            ),
        },
    )
    shadow.add(coordinate(*BOM_PARENT), project_pom(routes_test.BOM))
    assert not shadow.resolved(jackson) and not shadow.awaited(jackson)  # a workspace identity never counts
    explicit = _provenance(
        _app(
            BOM_PARENT,
            "<dependencies><dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-core</artifactId>"
            "<version>2.20.0</version></dependency></dependencies>",
        ),
        routes_test.BOM,
    )
    assert explicit.awaited(jackson)  # an explicit workspace version counts only because verified bytes name the same identity


def test_a_workspace_module_under_a_public_group_is_never_looked_up_or_batched(rig: Rig) -> None:
    """Codex CP1 re-review 1: a listed group does not make a registered root or workspace module an automatic lookup."""
    run = _open(_client(rig))
    module = coordinate("org.springframework.boot", "boot-fork", "1.0.0")
    descriptor = f"{_HEAD}<groupId>org.springframework.boot</groupId><artifactId>boot-fork</artifactId><version>1.0.0</version></project>"
    acme_boot = coordinate("org.springframework.boot", "spring-boot", "4.1.3-acme1")
    acme_descriptor = (
        f"{_HEAD}<groupId>org.springframework.boot</groupId><artifactId>spring-boot</artifactId><version>4.1.3-acme1</version></project>"
    )
    run.register_closure((APP,), {APP: APP_POM, module: descriptor.encode(), acme_boot: acme_descriptor.encode()})
    fork = {"group": "org.springframework.boot", "artifact": "boot-fork", "version": "1.0.0"}
    root = {"group": "com.example.app", "artifact": "app", "version": "1.0.0"}
    assert run.osv_admissible([fork, root]) == []
    assert run.model_origin({**fork, "cache_only": False}) is None
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
        run.call(MAVEN_ROUTE, "model", {**fork, "cache_only": False}, phase="explicit", origin="listed")
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
        run.call(ADVISORY_ROUTE, "osv_batch", {"identities": [fork]}, phase="explicit")
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # its artifact name is private too
        run.call(MAVEN_ROUTE, "publication", {"group": fork["group"], "artifact": fork["artifact"]}, phase="explicit", origin="listed")
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # a local Boot module's version never reaches Initializr
        run.call(MAVEN_ROUTE, "spring", {"boot_version": "4.1.3-acme1"}, phase="explicit", origin="listed")
    assert rig.transport.calls == []
    assert run.call(MAVEN_ROUTE, "model", BOM_FIELDS, phase="explicit", origin="listed")["status"] == "verified"  # a public one is
    shadow = (
        f"{_HEAD}<groupId>{BOM_PARENT[0]}</groupId><artifactId>{BOM_PARENT[1]}</artifactId><version>{BOM_PARENT[2]}</version></project>"
    )
    run.register_closure((), {coordinate(*BOM_PARENT): shadow.encode()})  # public bytes name it, and the workspace builds it
    assert run.model_origin(BOM_FIELDS) is None
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # the exact local module is still never looked up
        run.call(MAVEN_ROUTE, "model", BOM_FIELDS, phase="explicit", origin="listed")
    pinned = _open(_client(rig))  # a pinned public root is no workspace module: its own lookup stays listed
    boot = coordinate("org.springframework.boot", "spring-boot", "4.1.3")
    pinned.register_closure((boot,))
    assert pinned.model_origin(BOOT) == "listed"
    assert pinned.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")["status"] == "verified"
    assert pinned.osv_admissible([{"group": boot.group, "artifact": boot.artifact, "version": boot.version}]) == []


def test_a_selector_changed_while_its_request_waits_is_not_what_is_sent(rig: Rig) -> None:
    """Codex CP1 re-review 8: admission, signing and the wire all see one private snapshot of the fields."""
    run = _open(_client(rig))
    for _ in range(dc.CONCURRENT_REQUESTS):
        assert run._slots.acquire(timeout=0)
    fields = dict(BOOT)
    result: dict[str, object] = {}
    worker = threading.Thread(target=lambda: result.update(reply=run.call(MAVEN_ROUTE, "model", fields, phase="explicit", origin="listed")))
    worker.start()
    time.sleep(0.3)  # admitted, and waiting for a fetch slot
    fields.update(group="com.acme.billing", version="9.9.9")
    for _ in range(dc.CONCURRENT_REQUESTS):
        run._slots.release()
    worker.join(10)
    assert result["reply"]["status"] == "verified"  # type: ignore[index]
    assert rig.transport.calls and all("acme" not in url and "9.9.9" not in url for url in rig.transport.calls)


def test_initializr_needs_an_origin_for_its_boot_version(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP1 re-review 9: the Boot version is a Boot identity, with the private deny first and zero sends on refusal."""
    initializr = [
        ("GET", routes_test.SPRING_ROOT, None, 200, routes_test.CAPABILITIES),
        ("GET", routes_test.SPRING_DEPS, None, 200, routes_test.DEPENDENCIES),
    ]
    rig.transport.inner = routes_test.FixtureTransport.controls([*routes_test.CONTROLS, *initializr], label="initializr")
    run = _open(_client(rig))
    for fields, origin in (({"boot_version": "4.1.3"}, None), ({"boot_version": "4.1.3-acme1"}, "verified_central")):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "spring", fields, phase="explicit", origin=origin)
    assert rig.transport.calls == []
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):  # no verified Boot model at 4.1.3 yet
        run.call(MAVEN_ROUTE, "spring", {"boot_version": "4.1.3"}, phase="explicit", origin="verified_central")
    assert run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")["status"] == "verified"
    assert run.call(MAVEN_ROUTE, "spring", {"boot_version": "4.1.3"}, phase="explicit", origin="verified_central")["status"] == "observed"
    run._binding = replace(run._binding, policy=replace(POLICY, allow_direct_coordinate=True))  # the signed literal is unchanged
    grant = run.grant_direct("spring", {"boot_version": "4.1.3"})
    for version in ("4.1.4", "4.1.3"):  # another version is refused, and the mismatch spent the grant
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "spring", {"boot_version": version}, phase="explicit", origin="direct", grant=grant)
    grant = run.grant_direct("spring", {"boot_version": "4.1.3"})
    assert (
        run.call(MAVEN_ROUTE, "spring", {"boot_version": "4.1.3"}, phase="explicit", origin="direct", grant=grant)["status"] == "observed"
    )
    monkeypatch.setattr(type(POLICY), "private_denies", lambda self, group: group == dc.BOOT_GROUP)
    sent = len(rig.transport.calls)
    with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
        run.call(MAVEN_ROUTE, "spring", {"boot_version": "4.1.3"}, phase="explicit", origin="listed")
    assert len(rig.transport.calls) == sent


def test_a_selector_that_is_not_json_is_refused_before_any_send(rig: Rig) -> None:
    """Fable: NaN, a non-JSON value and a value nested past the recursion limit all stop with the fixed code."""
    run = _open(_client(rig))
    deep: list[object] = []
    for _ in range(100_000):
        deep = [deep]
    for value in (float("nan"), object(), deep):
        with pytest.raises(dc.DependencyStop, match="dependency.selector_malformed"):
            run.call(MAVEN_ROUTE, "model", {**BOOT, "extra": value}, phase="explicit", origin="listed")
    assert rig.transport.calls == []


def test_a_selector_nested_past_the_depth_bound_is_refused_before_any_send(rig: Rig) -> None:
    """PR #872 Linux CI: the JSON encoder's recursion check depends on the C stack, so the 100,000-deep value above was
    encoded on Linux and reached the Gateway (413). An explicit depth bound refuses a deep selector on every platform."""
    run = _open(_client(rig))
    nested: list[object] = []
    for _ in range(dc.MAX_SELECTOR_DEPTH):
        nested = [nested]
    with pytest.raises(dc.DependencyStop, match="dependency.selector_malformed"):
        run.call(MAVEN_ROUTE, "model", {**BOOT, "extra": nested}, phase="explicit", origin="listed")
    assert rig.transport.calls == []


def test_the_selector_depth_bound_counts_every_container_level() -> None:
    """The selector itself is level 1; an OSV batch (mapping, list, mapping) is level 3, well inside the bound."""
    batch = {"identities": [{"group": "g", "artifact": "a", "version": "1"}]}
    assert dc._within_depth(batch, 3) and not dc._within_depth(batch, 2)
    at_bound: object = {}
    for _ in range(dc.MAX_SELECTOR_DEPTH - 1):
        at_bound = [at_bound]
    assert dc._within_depth(at_bound, dc.MAX_SELECTOR_DEPTH)
    assert not dc._within_depth([at_bound], dc.MAX_SELECTOR_DEPTH)
    cycle: list[object] = []
    cycle.append(cycle)
    assert not dc._within_depth(cycle, dc.MAX_SELECTOR_DEPTH)  # a cycle ends at the bound, never loops


def test_a_nested_selector_changed_while_queued_is_not_what_is_sent(rig: Rig) -> None:
    """Fable: the snapshot is deep; changing an OSV identity inside a queued batch changes nothing on the wire."""
    sent: list[bytes] = []

    def factory(settings, **kwargs):
        post = gateway_post(settings, **kwargs)

        def capture(raw: bytes, **call):
            sent.append(raw)
            return post(raw, **call)

        return capture

    run = _open(_client(rig, post_factory=factory))
    for _ in range(dc.CONCURRENT_REQUESTS):
        assert run._slots.acquire(timeout=0)
    identities = [{"group": "org.springframework.boot", "artifact": "spring-boot", "version": "4.1.3"}]

    def batch() -> None:
        try:
            run.call(ADVISORY_ROUTE, "osv_batch", {"identities": identities}, phase="explicit")
        except dc.DependencyStop:
            pass  # the rig has no OSV control; only what was sent matters here

    worker = threading.Thread(target=batch)
    worker.start()
    time.sleep(0.3)  # admitted, and waiting for a fetch slot
    identities[0]["group"] = "com.acme.billing"
    for _ in range(dc.CONCURRENT_REQUESTS):
        run._slots.release()
    worker.join(10)
    assert any(b'"osv_batch"' in raw for raw in sent) and all(b"acme" not in raw for raw in sent)


def test_another_version_of_a_local_only_artifact_is_never_sent(rig: Rig) -> None:
    """Codex CP1 re-review 10: a local module's artifact name is private at every version, unless verified bytes name it."""
    run = _open(_client(rig))
    module = coordinate("org.springframework.boot", "boot-fork", "1.0.0")
    descriptor = f"{_HEAD}<groupId>org.springframework.boot</groupId><artifactId>boot-fork</artifactId><version>1.0.0</version></project>"
    run.register_closure((APP,), {APP: APP_POM, module: descriptor.encode()})
    other = {"group": "org.springframework.boot", "artifact": "boot-fork", "version": "2.0.0"}
    assert run.osv_admissible([other]) == [] and run.model_origin({**other, "cache_only": False}) is None
    for route, action, fields, origin in (
        (MAVEN_ROUTE, "model", {**other, "cache_only": False}, "listed"),
        (MAVEN_ROUTE, "model", {**other, "cache_only": False}, "verified_central"),
        (ADVISORY_ROUTE, "osv_batch", {"identities": [other]}, None),
        (ADVISORY_ROUTE, "osv_query", {"identity": other}, None),
    ):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(route, action, fields, phase="explicit", origin=origin)
    assert rig.transport.calls == []
    fork = coordinate("com.fasterxml.jackson.core", "jackson-core", "2.19.0-acme1")
    public = dc._Provenance()
    public.register(
        (APP,),
        {
            APP: project_pom(APP_POM),
            fork: project_pom(
                f"{_HEAD}<groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-core</artifactId>"
                "<version>2.19.0-acme1</version></project>".encode()
            ),
        },
    )
    assert public.private_artifact(fork.group, fork.artifact)
    public.add(coordinate(*BOM_PARENT), project_pom(routes_test.BOM))
    assert not public.private_artifact(fork.group, fork.artifact)  # a verified BOM names jackson-core: the name is public


def test_a_local_boot_version_is_refused_under_either_origin(rig: Rig) -> None:
    """Codex CP1 re-review 11: a verified public Boot model at a local Boot module's version is no origin for it."""
    run = _open(_client(rig))
    local = coordinate("org.springframework.boot", "boot-fork", "4.1.3")
    descriptor = f"{_HEAD}<groupId>org.springframework.boot</groupId><artifactId>boot-fork</artifactId><version>4.1.3</version></project>"
    run.register_closure((APP,), {APP: APP_POM, local: descriptor.encode()})
    assert run.call(MAVEN_ROUTE, "model", BOM_FIELDS, phase="explicit", origin="listed")["status"] == "verified"
    sent = len(rig.transport.calls)
    for origin in ("listed", "verified_central"):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "spring", {"boot_version": "4.1.3"}, phase="explicit", origin=origin)
    assert len(rig.transport.calls) == sent


def test_every_routed_action_has_one_host_admission_rule_and_one_gateway_handler() -> None:
    """Fable B1: both sides dispatch by action, so an action name is unique across routes, and an action with no host
    admission rule is refused rather than sent unchecked."""
    from optimus_gateway import dependency_routes as dr
    from optimus_security.dependency_policy import ROUTE_OPERATIONS

    actions = [action for operations in ROUTE_OPERATIONS.values() for action in operations]
    assert len(actions) == len(set(actions))
    identity = set(actions) - {"open", "cancel"}
    assert identity == dc._IDENTITY_ACTIONS | dc._PYPI_ACTIONS | {"spring", "archive"}
    assert identity <= set(dr._ACTIONS) and identity <= set(dr._FIELDS)


def test_an_unclassified_or_misrouted_action_is_never_sent(rig: Rig) -> None:
    run = _open(_client(rig))
    sent = len(rig.transport.calls)
    with pytest.raises(dc.DependencyStop, match="route_mismatch"):
        run.call(MAVEN_ROUTE, "osv_batch_pypi", {"identities": [{"name": "idna", "version": "3.10"}]}, phase="explicit")
    with pytest.raises(dc.DependencyStop, match="route_mismatch"):
        run.call(ADVISORY_ROUTE, "publication", {"group": "org.springframework.boot", "artifact": "x"}, phase="explicit")
    assert len(rig.transport.calls) == sent


@pytest.mark.parametrize("entry", ["pypi.Requests", "pypi.requests_x", "pypi.a.b"])
def test_a_pypi_policy_entry_must_name_exactly_one_normalized_python_name(entry: str) -> None:
    environ = {**_policy_env(), "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": entry}
    assert isinstance(parse_policy(environ), PolicyOff)
    assert not isinstance(parse_policy({**environ, "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "pypi.requests-x"}), PolicyOff)


def test_a_python_identity_needs_public_pypi_lock_provenance_and_no_local_name() -> None:
    """Fable B2: provenance is positive (this exact pair from public PyPI in a lock read this run), and any local name wins."""
    provenance = _provenance(_app(("org.springframework.boot", "spring-boot-starter-parent", "4.1.3")))
    provenance.register_pypi((), {("idna", "3.10"), ("app", "1.0")})
    assert provenance.pypi_public("idna", "3.10")
    assert not provenance.pypi_public("idna", "3.11") and not provenance.pypi_public("requests", "2.32.3")
    assert not provenance.pypi_public("app", "1.0")  # the workspace POM's own artifact name
    provenance.register_pypi({"idna"}, ())
    assert not provenance.pypi_public("idna", "3.10")


def test_a_python_identity_packaging_cannot_read_is_refused_without_a_send(rig: Rig) -> None:
    """#334 site: a name outside the grammar or an unreadable version is simply not admissible; nothing raises or leaves."""
    run = _open(_client(rig))
    sent = len(rig.transport.calls)
    bad = [{"name": "Bad_Name", "version": "1.0"}, {"name": "idna", "version": "not a version"}, {"name": "idna", "version": 3}]
    assert run.pypi_admissible(bad) == []
    assert len(rig.transport.calls) == sent


def test_host_admission_for_python_and_direct_osv_matches_the_gateway(rig: Rig) -> None:
    """Fable CP1 minor 4: a PyPI action is admitted by its own rule whatever fields it carries, and a direct OSV grant never
    names the reserved `pypi` subtree; both are refused before anything is sent."""
    run = _open(_client(rig))
    sent = len(rig.transport.calls)
    hosts = POLICY.hosts | {dc.OSV_HOST, dc.PYPI_HOST}
    run._binding = replace(run._binding, policy=replace(POLICY, hosts=hosts, public_groups=(*POLICY.public_groups, "pypi.idna")))
    run._provenance.register_pypi((), {("idna", "3.10")})  # `idna` is a known public Python name in this run
    assert run.pypi_name_admissible("idna") and run.pypi_admissible([{"name": "idna", "version": "3.10"}])
    for action, fields in (
        ("pypi_publication", {"identities": [{"name": "idna", "version": "3.10"}]}),  # another action's fields
        ("osv_batch_pypi", {"name": "idna"}),
        ("pypi_publication", {"name": "idna", "version": "3.10"}),
    ):
        with pytest.raises(dc.DependencyStop, match="origin_unknown"):
            run.call(PYPI_ROUTE if action == "pypi_publication" else ADVISORY_ROUTE, action, fields, phase="explicit")
    run._binding = replace(
        run._binding, policy=replace(run._binding.policy, allow_direct_coordinate=True)
    )  # the signed literal is unchanged
    fields = {"identities": [{"group": "pypi.idna", "artifact": "idna", "version": "3.10"}]}
    grant = run.grant_direct("osv_batch", fields)
    with pytest.raises(dc.DependencyStop, match="origin_unknown"):
        run.call(ADVISORY_ROUTE, "osv_batch", fields, phase="explicit", origin="direct", grant=grant)
    assert len(rig.transport.calls) == sent


PYPI_VERSION_CORPUS = [
    "1.0",
    "1.0.0",
    "01.0",
    "1.00",
    "0",
    "2026.12.11",
    "1!2.0",
    "1.0a1",
    "1.0.a1",
    "1.0rc1",
    "1.0c1",
    "1.0A1",
    "1.0-1",
    "1.0.post1",
    "1.0post1",
    "1.0.dev0",
    "1.0-dev",
    "1.0a1.post2.dev3",
    "1.0+local",
    "v1.0",
    "1.0.0-rc.1",
    " 1.0",
    "1.0 ",
    "1.0.0.0.0",
    "1.0b2.post0",
    "1.0alpha1",
    "",
    "1..0",
    "1.0.",
]


@pytest.mark.parametrize("version", PYPI_VERSION_CORPUS)
def test_the_hosts_canonical_python_version_is_the_gateways(version: str) -> None:
    """Fable CP1 minor 10: what the host sends and what the Gateway admits are one grammar."""
    from optimus_gateway.dependency_routes import _PYPI_VERSION

    assert dc.canonical_pypi_version(version) == bool(_PYPI_VERSION.fullmatch(version))


@pytest.mark.parametrize("scheme", ["http", "https"], ids=["connect", "tls"])
@pytest.mark.parametrize("request_number", [1, 2], ids=["attestation", "open"])
def test_a_cancel_while_the_connection_is_set_up_writes_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, scheme: str, request_number: int
) -> None:
    """Codex CP1 review major 4: the last cancel check is made after the connection and TLS are set up and before the first
    byte, so a cancel that returned during either never sees the request leave."""
    stopped, opened, connections, written = threading.Event(), [], [], []

    class Socket(socket.socket):
        def connect(self, address) -> None:
            super().connect(address)
            connections.append(self)
            if scheme == "http" and len(connections) == request_number:
                stopped.set()

        def sendall(self, data) -> None:  # type: ignore[override]
            written.append(connections.index(self) + 1)
            super().sendall(data)

    class Tls:
        def wrap_socket(self, sock, *, server_hostname):  # the fixture Gateway speaks plain HTTP: only the timing is TLS's
            if len(connections) == request_number:
                stopped.set()
            return sock

    monkeypatch.setattr(savings_report, "_new_socket", Socket)
    monkeypatch.setattr(savings_report.ssl, "create_default_context", Tls)
    monkeypatch.setitem(routes_test.dr._ACTIONS, "open", lambda run, body: opened.append(body) or {"status": "open"})
    client = _client(rig)
    client._settings = client._settings.model_copy(update={"gateway_url": f"{scheme}://127.0.0.1:{rig.port}"})
    with pytest.raises(dc.DependencyStop, match="dependency.cancelled"):
        client.open_run(session_id="s", mode=ExecutionMode.AGENT, stop_requested=stopped.is_set)
    assert len(connections) == request_number and request_number not in written and opened == []


def test_a_cancel_while_a_read_connects_writes_nothing(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same for a run already open: `stop` returns while a read is connecting, and the read never leaves."""
    run = _open(_client(rig))
    real = savings_report._connect

    def connect(*args):
        sock = real(*args)
        run.stop()
        return sock

    monkeypatch.setattr(savings_report, "_connect", connect)
    with pytest.raises(dc.DependencyStop, match="dependency.cancelled"):
        run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")
    assert rig.transport.calls == []
