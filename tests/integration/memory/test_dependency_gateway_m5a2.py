"""Plan 12.18 Task 11: the public metadata routes through a real Gateway process and its real transport to the public hosts.

The Gateway is an ordinary ``python -m optimus_gateway`` child, started with an agent-run slot's own launch inputs (so no fixture
transport is in it) and asked by the product's `DependencyClient`. No model is called. Every case skips unless
``P1218_GATEWAY_SLOT`` names that slot folder, which is the release switch.

The slot: `python -m tests.support.acp_memory_slot add-dependency` with a policy that allows repo1.maven.org, pypi.org and
api.osv.dev and lists the groups ``org.springframework.boot`` and ``pypi``; the optimus-redis container running; the slot's
Gateway port free. The module first drops its own cached facts from the slot's tool Redis, so its first reads really go out.
Assertions are on immutable releases and on relations, never on what is newest.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import keyring
import pytest
import redis
from pydantic import SecretStr

from context_engine.archive_facts import load_facts
from context_engine.maven_model import Coordinate, coordinate, project_pom
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.dependency_client import DependencyClient, DependencyRun, DependencyStop, launch_binding
from optimus.context.dependency_release_notes import NoteRead, release_notes
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.process_tree import kill_tree, popen
from optimus.usage.savings_report import Post, gateway_post
from optimus_gateway.dependency_cache import PREFIX
from optimus_gateway.dependency_fetch import MAX_DOCUMENT_BYTES, HttpsTransport, destination, fetch
from optimus_security.dependency_attestation import LaunchBinding
from optimus_security.dependency_policy import ADVISORY_ROUTE, MAVEN_ROUTE, PYPI_ROUTE
from optimus_security.launch_manifest import read_manifest_hmac_key
from tests.support.acp_suite_slot import Slot
from tests.support.gateway_dependency_fixture import launch_inputs
from tests.support.keyring_isolation import keyring_for_test

pytestmark = [pytest.mark.requires_gateway, pytest.mark.requires_os_keyring, pytest.mark.requires_redis]
SLOT_NAME = "P1218_GATEWAY_SLOT"
REPO = Path(__file__).resolve().parents[3]
READY_SECONDS = 60
STOP_SECONDS = 15
MAX_PUBLIC_SENDS = 25
BOOT = "org.springframework.boot"
LIB = (BOOT, "spring-boot-test", "4.0.0")
STARTER = (BOOT, "spring-boot-starter-web", "4.0.0")
SUCCESSOR = (BOOT, "spring-boot-starter-webmvc", "4.0.0")
PUBLISHED = ("zope-event", "5.0")  # displayed as zope.event; its page is well under the route's 1 MiB cap
# (display name, normalized name, version): the second pair has old advisories, so the comparison cannot pass on two empty answers
ADVISED = (("zope.interface", "zope-interface", "5.0.0"), ("Products.PluggableAuthService", "products-pluggableauthservice", "2.4"))


@dataclass
class Live:
    client: DependencyClient
    hosts: frozenset[str]
    replies: list[dict[str, Any]]  # every Gateway reply, and one `sends` row for each request this process sends itself

    def open_run(self) -> DependencyRun:
        return self.client.open_run(session_id="p1218-live", mode=ExecutionMode.AGENT)

    def sends(self) -> int:
        return sum(reply.get("sends", 0) for reply in self.replies)


def _recording(replies: list[dict[str, Any]]) -> Callable[..., Post]:
    def factory(settings: OptimusGatewaySettings, **options: Any) -> Post:
        post = gateway_post(settings, **options)

        def recorded(body: bytes, **more: Any) -> tuple[int, Any]:
            status, reply = post(body, **more)
            replies.append(reply)
            return status, reply

        return recorded

    return factory


def _forget(url: str) -> None:
    """Drop this module's facts from the slot's tool Redis: immutable ones never expire, so a second run would fetch nothing."""
    with redis.Redis.from_url(url, socket_timeout=5, decode_responses=True) as client:
        for identity in (LIB, STARTER, SUCCESSOR):
            client.delete(f"{PREFIX}ptr:central:{':'.join(identity)}", f"{PREFIX}jarptr:central:{':'.join(identity)}")
        for kind in ("pypi", "osv"):
            for key in client.scan_iter(match=f"{PREFIX}obs:{kind}:*"):
                client.delete(key)


def _listening(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        return probe.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="module")
def live(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Live]:
    named = os.environ.get(SLOT_NAME, "").strip()
    if not named:
        pytest.skip(f"{SLOT_NAME} is not set: the real Gateway and the public hosts are not released")
    slot = Slot.load(Path(named))
    folder = tmp_path_factory.mktemp("gateway")
    with slot.lease():
        with keyring_for_test(request.node):
            inputs = launch_inputs(slot)
            binding = launch_binding(
                expected_identity=inputs.expected_identity,
                tool_environ=inputs.env,
                hmac_key=read_manifest_hmac_key(keyring),
                ephemeral_hmac=False,
            )
        assert isinstance(binding, LaunchBinding), binding  # otherwise a fixed reason code
        policy = binding.policy
        if not (
            {"repo1.maven.org", "pypi.org", "api.osv.dev"} <= policy.hosts
            and policy.publicly_listed(BOOT)
            and policy.publicly_listed("pypi")
        ):
            pytest.fail("the slot's dependency policy does not allow the three hosts and the two groups this module needs")
        _forget(inputs.env["OPTIMUS_GATEWAY_TOOL_REDIS_URL"])
        env = slot.launch_env()
        settings = OptimusGatewaySettings(
            gateway_url=env["OPTIMUS_GATEWAY_URL"],
            optimus_api_key=SecretStr(env["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"]),
            gateway_identity=inputs.expected_identity,
        )
        replies: list[dict[str, Any]] = []
        guard = PreToolGuard.for_workspace(workspace_root=folder, allowed_network_hosts=(), public_metadata_enabled=True)
        client = DependencyClient(binding=binding, settings=settings, guard=guard, post_factory=_recording(replies))
        if _listening(slot.gateway_port):
            pytest.fail(f"something already listens on the slot's Gateway port {slot.gateway_port}")
        log = folder / "gateway.log"
        with log.open("wb") as output:
            process = popen(
                [sys.executable, "-m", "optimus_gateway", *inputs.argv],
                cwd=REPO,
                env=inputs.env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + READY_SECONDS
            while not _listening(slot.gateway_port):
                if process.poll() is not None or time.monotonic() >= deadline:  # no assert: it would print the argv
                    pytest.fail(f"the Gateway did not become ready; see {log}")
                time.sleep(0.2)
            served = Live(client, policy.hosts, replies)
            yield served
            assert served.sends() < MAX_PUBLIC_SENDS
        finally:
            kill_tree(process)
            try:
                process.wait(timeout=STOP_SECONDS)
            except subprocess.TimeoutExpired:
                raise AssertionError("the Gateway child was not reaped") from None  # the timeout's text holds the argv


def _fields(identity: tuple[str, str, str]) -> dict[str, str]:
    return dict(zip(("group", "artifact", "version"), identity, strict=True))


def _model(run: DependencyRun, identity: tuple[str, str, str]) -> tuple[dict[str, Any], bytes]:
    reply = run.call(MAVEN_ROUTE, "model", {**_fields(identity), "cache_only": False}, phase="explicit", origin="listed")
    assert reply["status"] == "verified", reply.get("reason")
    return reply, base64.b64decode(reply["body_b64"])


def test_a_releases_jar_gives_verified_facts_and_a_second_read_is_served_from_the_cache(live: Live) -> None:
    run = live.open_run()
    assert _model(run, LIB)[0]["sends"] == 2  # a JAR is asked for only once the run holds the release's verified POM
    first = run.call(MAVEN_ROUTE, "archive", _fields(LIB), phase="explicit")
    assert (first["status"], first.get("source"), first["sends"]) == ("verified", "central", 2), first.get("reason")
    data = base64.b64decode(first["body_b64"])
    assert hashlib.sha256(data).hexdigest() == first["facts_sha256"]
    assert "org.springframework.boot.test.context" in load_facts(data).classes
    second = run.call(MAVEN_ROUTE, "archive", _fields(LIB), phase="explicit")
    assert (second["source"], second["sends"], second["sha256"], second["body_b64"]) == ("cache", 0, first["sha256"], first["body_b64"])


@pytest.mark.parametrize(("version", "rule"), [("4.0.0-SNAPSHOT", "release_required"), ("[4.0,4.1)", "coordinate_rejected")])
def test_a_version_that_is_no_fixed_release_is_refused_with_no_send(live: Live, version: str, rule: str) -> None:
    run = live.open_run()
    fields = _fields((BOOT, LIB[1], version))
    asked = len(live.replies)
    with pytest.raises(DependencyStop) as host:
        run.call(MAVEN_ROUTE, "archive", fields, phase="explicit")
    assert (host.value.reason, len(live.replies)) == ("dependency.origin_unknown", asked)  # the host never asks
    with pytest.raises(DependencyStop) as gateway:  # and the Gateway refuses a signed request that skipped the host's check
        run._send(MAVEN_ROUTE, "archive", fields, run.clock() + 5)  # noqa: SLF001 - the client cannot express this case
    assert (gateway.value.reason, live.replies[-1]["sends"]) == (f"dependency.gateway:{rule}", 0)


def test_a_renamed_starters_published_description_names_its_replacement(live: Live) -> None:
    run = live.open_run()

    def read(wanted: list[Coordinate]) -> dict[Coordinate, NoteRead | str]:
        out: dict[Coordinate, NoteRead | str] = {}
        for identity in wanted:
            reply, data = _model(run, (identity.group, identity.artifact, identity.version))
            model = project_pom(data)
            out[identity] = NoteRead(model.description, model.description_unusable, reply["sha256"], run.now_ms())
        return out

    before = live.sends()
    (note,) = release_notes([coordinate(*STARTER)], read, run.now_ms())
    assert not note.unknown, note.row
    assert f"deprecated in favor of {SUCCESSOR[1]} " in note.row
    assert [name for name, _ in note.models] == [str(coordinate(*STARTER)), str(coordinate(*SUCCESSOR))]
    assert live.sends() - before == 4  # each POM and its sidecar


def test_a_publication_is_read_for_a_package_whose_display_name_is_not_its_normalized_name(live: Live) -> None:
    name, version = PUBLISHED
    run = live.open_run()
    run.register_pypi((), [PUBLISHED])  # as the host registers what a lock records from public PyPI
    reply = run.call(PYPI_ROUTE, "pypi_publication", {"name": name}, phase="explicit")
    assert (reply["status"], reply.get("source"), reply["sends"]) == ("observed", "upstream", 1), reply.get("reason")
    summary = json.loads(base64.b64decode(reply["body_b64"]))
    assert summary["name"] == name and version in summary["versions"]


def test_the_normalized_name_the_product_asks_osv_with_loses_no_advisory_of_the_display_name(live: Live) -> None:
    run = live.open_run()
    run.register_pypi((), [(name, version) for _, name, version in ADVISED])
    identities = [{"name": name, "version": version} for _, name, version in ADVISED]
    reply = run.call(ADVISORY_ROUTE, "osv_batch_pypi", {"identities": identities}, phase="explicit")
    assert (reply["status"], reply.get("source"), reply["sends"]) == ("observed", "upstream", 1), reply.get("reason")
    # The product refuses a display name on both sides, so this one batch goes through the Gateway's own guarded transport.
    queries = [{"package": {"ecosystem": "PyPI", "name": display}, "version": version} for display, _, version in ADVISED]
    target = destination(
        method="POST",
        host="api.osv.dev",
        path="/v1/querybatch",
        allowed_hosts=live.hosts,
        accept="application/json",
        limit=MAX_DOCUMENT_BYTES,
        body=json.dumps({"queries": queries}).encode("ascii"),
    )
    answer = fetch(HttpsTransport(), target, deadline=time.monotonic() + 10, reserve=lambda: live.replies.append({"sends": 1}))
    assert answer.status == 200
    displayed = [{found["id"] for found in slot.get("vulns", [])} for slot in json.loads(answer.body)["results"]]
    for (display, name, version), slot, ids in zip(ADVISED, reply["results"], displayed, strict=True):
        assert not slot.get("invalid") and not slot["continuation"], (name, slot)
        assert ids <= set(slot["ids"]), f"false no match: {name} {version} lacks {sorted(ids - set(slot['ids']))} found as {display}"
    assert reply["results"][1]["ids"], "no advisory under either name: the comparison proves nothing"
