"""Plan 12.18 Task 11: the public metadata routes through a real Gateway process and its real transport to the public hosts.

The Gateway is an ordinary ``python -m optimus_gateway`` child, started with an agent-run slot's own launch inputs (so no fixture
transport is in it) and asked by the product's `DependencyClient`. No model is called. Every case skips unless
``P1218_GATEWAY_SLOT`` names that slot folder, which is the release switch.

The slot: `python -m tests.support.acp_memory_slot add-dependency` with a policy that allows exactly repo1.maven.org, pypi.org and
api.osv.dev and lists the groups ``org.springframework.boot`` and ``pypi``; the optimus-redis container running; the slot's
Gateway port free. The slot's tool Redis database must hold no dependency key, so the first reads really go out; what the run
leaves there is removed. No more than MAX_PUBLIC_SENDS requests leave: each call must have room for its retries before it is made.
Assertions are on immutable releases and on relations, never on what is newest. A public fact that no longer holds makes its case
inconclusive (skipped, with the reason), never passed. That a JAR is compared with its sidecar is the unit tier's proof.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import keyring
import pytest
import redis
from pydantic import SecretStr

from context_engine.archive_facts import load_facts
from context_engine.dependency_evidence import load_support
from context_engine.maven_model import Coordinate, coordinate, project_pom
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.dependency_client import DependencyClient, DependencyRun, DependencyStop, launch_binding
from optimus.context.dependency_release_notes import NoteRead, release_notes
from optimus.context.dependency_service import DependencyService, DependencySession
from optimus.guardrails.file_policy import FilePolicy
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.process_tree import kill_tree, popen
from optimus.usage.savings_report import Post, gateway_post
from optimus_gateway.dependency_cache import PREFIX
from optimus_gateway.dependency_fetch import MAX_ATTEMPTS, MAX_DOCUMENT_BYTES, HttpsTransport, destination, fetch
from optimus_security import gateway_identity
from optimus_security.dependency_attestation import LaunchBinding
from optimus_security.dependency_policy import MAVEN_ROUTE, PYPI_ROUTE
from optimus_security.launch_manifest import read_manifest_hmac_key
from tests.support.acp_suite_slot import Slot
from tests.support.gateway_dependency_fixture import launch_inputs
from tests.support.keyring_isolation import keyring_for_test

pytestmark = [pytest.mark.requires_gateway, pytest.mark.requires_os_keyring, pytest.mark.requires_redis]
SLOT_NAME = "P1218_GATEWAY_SLOT"
REPO = Path(__file__).resolve().parents[3]
READY_SECONDS = 60
STOP_SECONDS = 15
HOSTS = frozenset({"repo1.maven.org", "pypi.org", "api.osv.dev"})
MAX_PUBLIC_SENDS = 24
CALL_SENDS = 2 * MAX_ATTEMPTS  # the most one call can send: a document and its sidecar, each retried
BOOT = "org.springframework.boot"
LIB = (BOOT, "spring-boot-test", "4.0.0")
STARTER = (BOOT, "spring-boot-starter-web", "4.0.0")
SUCCESSOR = (BOOT, "spring-boot-starter-webmvc", "4.0.0")
PUBLISHED = ("zope-event", "5.0")  # displayed as zope.event; its page is well under the PyPI project's 16 MiB response cap
# (display name, normalized name, version): the second pair has old advisories, so the comparison cannot pass on two empty answers
ADVISED = (("zope.interface", "zope-interface", "5.0.0"), ("Products.PluggableAuthService", "products-pluggableauthservice", "2.4"))


@dataclass
class Live:
    client: DependencyClient
    replies: list[dict[str, Any]]  # one `sends` row for each Gateway call, and one for each request this process sends itself

    def open_run(self) -> DependencyRun:
        return self.client.open_run(session_id="p1218-live", mode=ExecutionMode.AGENT)

    def sends(self) -> int:
        return _sent(self.replies)

    def direct(self, method: str, host: str, path: str, body: bytes | None = None) -> Any:
        """One JSON document through the Gateway's own guarded transport, for what the product refuses to ask or does not return."""
        target = destination(
            method=method, host=host, path=path, allowed_hosts=HOSTS, accept="application/json", limit=MAX_DOCUMENT_BYTES, body=body
        )  # fmt: skip

        def reserve() -> None:
            _room(self.replies, 1)
            self.replies.append({"sends": 1})

        answer = fetch(HttpsTransport(), target, deadline=time.monotonic() + 10, reserve=reserve)
        assert answer.status == 200
        return json.loads(answer.body)


def _sent(replies: list[dict[str, Any]]) -> int:
    return sum(reply.get("sends", 0) for reply in replies)


def _room(replies: list[dict[str, Any]], needed: int) -> None:
    if _sent(replies) + needed > MAX_PUBLIC_SENDS:
        pytest.fail(f"stopped before a request: {_sent(replies)} of {MAX_PUBLIC_SENDS} public sends are used and {needed} may be needed")


def _recording(replies: list[dict[str, Any]]) -> Callable[..., Post]:
    def factory(settings: OptimusGatewaySettings, **options: Any) -> Post:
        post = gateway_post(settings, **options)
        if options.get("path") == gateway_identity.PATH:
            return post  # the local attestation: it sends nothing out

        def recorded(body: bytes, **more: Any) -> tuple[int, Any]:
            _room(replies, CALL_SENDS)
            kept: dict[str, Any] = {"sends": CALL_SENDS}  # stands unless the reply says how many it really took
            replies.append(kept)
            status, reply = post(body, **more)
            sends = reply.get("sends") if isinstance(reply, dict) else None
            if type(sends) is int and 0 <= sends <= CALL_SENDS:
                kept["sends"] = sends
            return status, reply

        return recorded

    return factory


def _stored(url: str, *, remove: bool = False) -> int:
    """How many dependency keys the slot's tool Redis holds; with ``remove``, they are this run's own (it began with none)."""
    with redis.Redis.from_url(url, socket_timeout=5, decode_responses=True) as client:
        keys = list(client.scan_iter(match=f"{PREFIX}*"))
        if remove:
            for key in keys:
                client.delete(key)
        return len(keys)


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
        if not (frozenset(policy.hosts) == HOSTS and policy.publicly_listed(BOOT) and policy.publicly_listed("pypi")):
            pytest.fail("the slot's dependency policy must allow exactly the three hosts and list the two groups this module needs")
        settings = OptimusGatewaySettings(
            gateway_url=slot.launch_env()["OPTIMUS_GATEWAY_URL"],
            optimus_api_key=SecretStr(slot.launch_env()["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"]),
            gateway_identity=inputs.expected_identity,
        )
        replies: list[dict[str, Any]] = []
        guard = PreToolGuard.for_workspace(workspace_root=folder, allowed_network_hosts=(), public_metadata_enabled=True)
        client = DependencyClient(binding=binding, settings=settings, guard=guard, post_factory=_recording(replies))
        if _listening(slot.gateway_port):
            pytest.fail(f"something already listens on the slot's Gateway port {slot.gateway_port}")
        if inputs.env["OPTIMUS_GATEWAY_TOOL_REDIS_URL"] != slot.launch_env()["OPTIMUS_REDIS_URL"]:  # not shown: it could hold a credential
            pytest.fail("the slot's tool Redis URL is not exactly the slot's own local database")
        if _stored(inputs.env["OPTIMUS_GATEWAY_TOOL_REDIS_URL"]):
            pytest.fail(
                "the slot's tool Redis database already holds dependency keys; this module needs one of its own, and removes nothing"
            )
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
            yield Live(client, replies)
        finally:
            kill_tree(process)
            try:
                process.wait(timeout=STOP_SECONDS)
            except subprocess.TimeoutExpired:
                raise AssertionError("the Gateway child was not reaped") from None  # the timeout's text holds the argv
            _stored(inputs.env["OPTIMUS_GATEWAY_TOOL_REDIS_URL"], remove=True)


def _fields(identity: tuple[str, str, str]) -> dict[str, str]:
    return dict(zip(("group", "artifact", "version"), identity, strict=True))


def _model(run: DependencyRun, identity: tuple[str, str, str]) -> tuple[dict[str, Any], bytes]:
    reply = run.call(MAVEN_ROUTE, "model", {**_fields(identity), "cache_only": False}, phase="explicit", origin="listed")
    assert reply["status"] == "verified", reply.get("reason")
    return reply, base64.b64decode(reply["body_b64"])


def test_a_releases_jar_gives_verified_facts_and_a_second_read_is_served_from_the_cache(live: Live) -> None:
    run = live.open_run()
    assert (
        2 <= _model(run, LIB)[0]["sends"] <= CALL_SENDS
    )  # more than two are the product's own retries. A JAR is asked for only once the run holds the release's verified POM
    first = run.call(MAVEN_ROUTE, "archive", _fields(LIB), phase="explicit")
    assert (first["status"], first.get("source")) == ("verified", "central"), first.get("reason")
    assert 2 <= first["sends"] <= CALL_SENDS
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
    assert (host.value.reason, len(live.replies)) == (
        "dependency.origin_unknown",
        asked,
    )  # no verified model names it, so the host never asks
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
    assert 4 <= live.sends() - before <= 2 * CALL_SENDS  # each POM and its sidecar


def test_a_publication_is_read_for_a_package_whose_display_name_is_not_its_normalized_name(live: Live) -> None:
    name, version = PUBLISHED
    run = live.open_run()
    run.register_pypi((), [PUBLISHED])  # as the host registers what a lock records from public PyPI
    reply = run.call(PYPI_ROUTE, "pypi_publication", {"name": name}, phase="explicit")
    assert (reply["status"], reply.get("source")) == ("observed", "upstream"), reply.get("reason")
    summary = json.loads(base64.b64decode(reply["body_b64"]))
    assert summary["name"] == name and version in summary["versions"]
    shown = live.direct("GET", "pypi.org", f"/pypi/{name}/json")["info"]["name"]
    assert isinstance(shown, str) and re.sub(r"[-_.]+", "-", shown).lower() == name, f"PyPI shows another project: {shown!r}"
    if shown == name:
        pytest.skip(f"inconclusive: PyPI now shows {name} under its normalized name, so no differing display name was read")


def _advisory_ids(slot: dict[str, Any]) -> set[str]:
    """The IDs of one raw OSV result, which must be a complete one."""
    assert set(slot) <= {"vulns"}, f"not one complete result: {sorted(slot)}"
    return {found["id"] for found in slot.get("vulns", [])}


def test_a_python_advisory_answer_loses_nothing_that_osv_holds_under_the_display_name(live: Live, tmp_path: Path) -> None:
    """The product's own answer for a uv project whose lock names both packages, against OSV asked with their display names."""
    names = [name for _, name, _ in ADVISED]
    quoted = ", ".join(f'"{name}"' for name in names)
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.11"\ndependencies = [{quoted}]\n', encoding="utf-8"
    )
    wanted = ", ".join(f'{{ name = "{name}" }}' for name in names)
    lock = (
        'version = 1\nrevision = 3\nrequires-python = ">=3.11"\n\n[[package]]\nname = "app"\nversion = "0.1.0"\n'
        f'source = {{ virtual = "." }}\ndependencies = [{wanted}]\n\n[package.metadata]\nrequires-dist = [{wanted}]\n'
    )
    for _, name, version in ADVISED:
        lock += f'\n[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
    (tmp_path / "uv.lock").write_text(lock, encoding="utf-8")
    support = load_support((REPO / "src" / "optimus_gateway" / "dependency_sources" / "spring_support.json").read_bytes())
    session = DependencyService(client=live.client, policy=FilePolicy(tmp_path), support=support, today=date.today).start(
        session_id="p1218-live", mode=ExecutionMode.AGENT
    )
    assert isinstance(session, DependencySession), session
    result = session.advisories("uv:.,python=3.12.4,platform=linux", phase="explicit")
    assert result.status == "ok", result.rows
    queries = [{"package": {"ecosystem": "PyPI", "name": display}, "version": version} for display, _, version in ADVISED]
    raw = live.direct("POST", "api.osv.dev", "/v1/querybatch", json.dumps({"queries": queries}).encode("ascii"))["results"]
    displayed = [_advisory_ids(slot) for slot in raw]
    answers = [next(row for row in result.rows if row.startswith(f"{name}=={version}:")) for _, name, version in ADVISED]
    for (display, _, _), answer, ids in zip(ADVISED, answers, displayed, strict=True):
        said = re.fullmatch(r"\S+: (?:matched (?P<ids>\S+(?:, \S+)*)|no_match) \[basis: lock\]", answer)
        assert said, f"not one complete answer: {answer}"  # "more pages not read" is not
        assert ids <= set((said["ids"] or "").split(", ")), f"found as {display} but missing here: {sorted(ids)} not all in {answer}"
    if not displayed[1]:
        pytest.skip(f"inconclusive: OSV holds no advisory for {ADVISED[1][0]} {ADVISED[1][2]}, so two empty answers were compared")
