"""Plan 12.17 Task 2, S6: the host dependency client against the real Gateway handler over loopback HTTP (L1 host side,
P1, R1 host side), and the stricter `gateway_post` framing it relies on."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from dataclasses import replace

import pytest
from pydantic import SecretStr

from optimus.config.gateway import OptimusGatewaySettings
from optimus.context import dependency_client as dc
from optimus.guardrails.permissions import ExecutionMode
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.usage import savings_report
from optimus.usage.savings_report import ReportTransportError, gateway_post
from optimus_security import dependency_attestation as da
from optimus_security.dependency_policy import ADVISORY_ROUTE, MAVEN_ROUTE, parse_policy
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
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot",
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
                    connection.sendall(reply)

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
    offset = [0.0]
    nested = [False]
    holder: dict[str, dc.DependencyRun] = {}

    def factory(settings, **kwargs):
        post = gateway_post(settings, **kwargs)

        def slow(raw: bytes, **call):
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


def test_an_identity_needs_its_origin_before_any_request(rig: Rig) -> None:
    run = _open(_client(rig))
    jackson = {"group": "com.fasterxml.jackson.core", "artifact": "jackson-core", "version": "2.20.0", "cache_only": False}
    boot = ("org.springframework.boot", "spring-boot", "4.1.3")
    for fields, origin, via in (
        (jackson, None, None),
        (jackson, "listed", None),  # not a publicly listed group
        (jackson, "direct", None),  # this policy does not allow a direct coordinate
        (jackson, "verified_central", boot),  # nothing verified it yet in this run
        ({**BOOT, "group": "com.acme.billing"}, "direct", None),  # a private group is never looked up
    ):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(MAVEN_ROUTE, "model", fields, phase="explicit", origin=origin, via=via)
    for identities in ([{"group": "com.fasterxml.jackson.core", "artifact": "jackson-core", "version": "2.20.0"}], "x", [3]):
        with pytest.raises(dc.DependencyStop, match="dependency.origin_unknown"):
            run.call(ADVISORY_ROUTE, "osv_batch", {"identities": identities}, phase="explicit")
    assert rig.transport.calls == [] and _run(rig, run.run_id)["ops"] == "0"
    assert run.call(MAVEN_ROUTE, "model", BOOT, phase="explicit", origin="listed")["status"] == "verified"
    reply = run.call(MAVEN_ROUTE, "model", jackson, phase="explicit", origin="verified_central", via=boot)
    assert reply["status"] == "verified"
    run._admit(
        "osv_batch", {"identities": [{"group": "com.fasterxml.jackson.core", "artifact": "jackson-core", "version": "2.20.0"}]}, None, None
    )


def test_a_direct_coordinate_is_looked_up_only_when_the_policy_allows_it(rig: Rig) -> None:
    run = _open(_client(rig))
    jackson = {"group": "com.fasterxml.jackson.core", "artifact": "jackson-core", "version": "2.20.0", "cache_only": False}
    run._binding = replace(run._binding, policy=replace(POLICY, allow_direct_coordinate=True))  # the signed literal is unchanged
    assert run.call(MAVEN_ROUTE, "model", jackson, phase="explicit", origin="direct")["status"] == "verified"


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
