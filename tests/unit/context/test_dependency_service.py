"""Plan 12.17 Task 3: the host dependency service through the real client, the real Gateway handler over loopback and
the labelled fixture transport (controls M1, D1 and O1 on actual projected inputs)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import SecretStr

from context_engine.dependency import FrontierStop
from context_engine.dependency_evidence import FALLBACK_LABEL, STATIC_LABEL, OperationResult, load_support, render
from context_engine.dependency_impact import project_files
from context_engine.maven_model import coordinate, parse_coordinate
from context_engine.maven_workspace import WorkspaceUnavailable
from context_engine.uv_dependency import UV_LABEL
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context import dependency_client, dependency_service
from optimus.context.dependency_client import DependencyClient
from optimus.context.dependency_service import (
    NOT_LOOKED_UP,
    REACTOR,
    DependencyService,
    DependencySession,
    UvEstimate,
    _verified_model,
    workspace_reader,
)
from optimus.guardrails.file_policy import FilePolicy, reachable_path
from optimus.guardrails.permissions import ExecutionMode
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.usage import savings_report
from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import DependencyCache, InMemoryCacheClient
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, InMemoryRunScripts, ReplayFence
from optimus_gateway.models import GatewayServiceConfig
from optimus_security import dependency_attestation as da
from optimus_security import gateway_identity as gi
from optimus_security.dependency_policy import DependencyPolicy, parse_policy
from tests.unit.optimus_gateway import test_dependency_routes as routes_test
from tests.unit.optimus_gateway.test_dependency_routes import KEY, NOW_MS, SHARED_SECRET, _Counting

POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,org.springframework.cloud,org.x",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "200",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "400",
    }
)
assert isinstance(POLICY, DependencyPolicy)
TODAY = date(2026, 12, 5)
HEAD = '<?xml version="1.0" encoding="UTF-8"?><project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'


def dep(gav: str, scope: str = "") -> str:
    group, artifact, *version = gav.split(":")
    out = f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
    out += f"<version>{version[0]}</version>" if version and version[0] else ""
    return out + (f"<scope>{scope}</scope>" if scope else "") + "</dependency>"


def pom(gav: str, *, parent: str = "", packaging: str = "", props: str = "", managed: str = "", deps: str = "", modules: str = "") -> bytes:
    group, artifact, version = gav.split(":")
    body = HEAD
    if parent:
        pg, pa, pv = parent.split(":")
        body += f"<parent><groupId>{pg}</groupId><artifactId>{pa}</artifactId><version>{pv}</version></parent>"
    body += (
        (f"<groupId>{group}</groupId>" if group else "")
        + f"<artifactId>{artifact}</artifactId>"
        + (f"<version>{version}</version>" if version else "")
    )
    body += f"<packaging>{packaging}</packaging>" if packaging else ""
    body += f"<properties>{props}</properties>" if props else ""
    body += f"<modules>{modules}</modules>" if modules else ""
    body += f"<dependencyManagement><dependencies>{managed}</dependencies></dependencyManagement>" if managed else ""
    body += f"<dependencies>{deps}</dependencies>" if deps else ""
    return (body + "</project>").encode()


def central(gav: str) -> str:
    group, artifact, version = gav.split(":")
    return f"https://repo1.maven.org/maven2/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"


def sha1(data: bytes) -> bytes:
    return hashlib.sha1(data, usedforsecurity=False).hexdigest().encode() + b"\n"


PUBLIC = {
    "org.springframework.boot:spring-boot-starter-parent:4.1.3": pom(
        "org.springframework.boot:spring-boot-starter-parent:4.1.3",
        parent="org.springframework.boot:spring-boot-dependencies:4.1.3",
        packaging="pom",
        props="<java.version>17</java.version>",
    ),
    "org.springframework.boot:spring-boot-dependencies:4.1.3": pom(
        "org.springframework.boot:spring-boot-dependencies:4.1.3", packaging="pom", managed=dep("org.x:a:1") + dep("org.x:lib:2")
    ),
    "org.x:a:1": pom("org.x:a:1", deps=dep("org.x:lib:2") + dep("org.y:named:1")),  # public bytes name org.y:named:1
    "org.x:b:1": pom("org.x:b:1", deps=dep("org.x:lib:2")),
    "org.x:lib:2": pom("org.x:lib:2"),
    "org.x:lib:3": pom("org.x:lib:3"),
    "org.y:named:1": pom("org.y:named:1"),
    "org.y:unnamed:1": pom("org.y:unnamed:1"),
    "org.x:liar:1": pom("org.x:other:1"),  # served at org.x:liar:1, but its bytes say another identity
    "org.springframework.cloud:spring-cloud-dependencies:2025.1.5": pom(
        "org.springframework.cloud:spring-cloud-dependencies:2025.1.5", packaging="pom"
    ),
}
METADATA = (
    b"<metadata><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-dependencies</artifactId><versioning><versions>"
    b"<version>2025.1.4</version><version>2025.1.5</version><version>2026.0.0-RC1</version></versions></versioning></metadata>"
)
INITIALIZR = json.dumps(
    {
        "bootVersion": "4.1.3",
        "dependencies": {
            "cloud-config-client": {
                "groupId": "org.springframework.cloud",
                "artifactId": "spring-cloud-starter-config",
                "scope": "compile",
                "bom": "spring-cloud",
            }
        },
        "boms": {
            "spring-cloud": {"groupId": "org.springframework.cloud", "artifactId": "spring-cloud-dependencies", "version": "2025.1.5"}
        },
        "repositories": {},
    }
).encode()
CAPABILITIES = json.dumps({"bootVersion": {"values": [{"id": "4.1.3"}]}, "dependencies": {"values": []}}).encode()


def osv_request(*gavs: str) -> bytes:
    return json.dumps({"queries": [dr._osv_package(*gav.split(":")) for gav in gavs]}, sort_keys=True, separators=(",", ":")).encode(
        "ascii"
    )


def controls(*, initializr: bool = True) -> list[tuple[str, str, bytes | None, int, bytes]]:
    rows: list[tuple[str, str, bytes | None, int, bytes]] = []
    for gav, data in PUBLIC.items():
        rows += [("GET", central(gav), None, 200, data), ("GET", central(gav) + ".sha1", None, 200, sha1(data))]
    rows.append(
        (
            "GET",
            "https://repo1.maven.org/maven2/org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml",
            None,
            200,
            METADATA,
        )
    )
    rows.append(("GET", "https://start.spring.io/", None, 200 if initializr else 503, CAPABILITIES))
    rows.append(("GET", "https://start.spring.io/dependencies?bootVersion=4.1.3", None, 200 if initializr else 503, INITIALIZR))
    reply = {
        "results": [{"vulns": [{"id": "GHSA-test-0001", "references": [{"url": "https://evil.test"}]}]}, {}, {"next_page_token": "t"}, {}]
    }
    rows.append(
        (
            "POST",
            "https://api.osv.dev/v1/querybatch",
            osv_request("org.x:a:1", "org.x:b:1", "org.x:lib:2", "org.y:named:1"),
            200,
            json.dumps(reply).encode(),
        )
    )
    return rows


@dataclass
class World:
    transport: _Counting
    client: DependencyClient

    def session(self, workspace: Path) -> DependencySession:
        support = load_support((Path(dr.__file__).parent / "dependency_sources" / "spring_support.json").read_bytes())
        service = DependencyService(client=self.client, policy=FilePolicy(workspace), support=support, today=lambda: TODAY)
        session = service.start(session_id="s", mode=ExecutionMode.AGENT)
        assert isinstance(session, DependencySession), session
        return session

    def sent(self) -> list[str]:
        return list(self.transport.calls)


def world(rows: list[tuple[str, str, bytes | None, int, bytes]], policy: DependencyPolicy = POLICY) -> Iterator[World]:
    clock = [NOW_MS]
    identity = routes_test._identity()
    config = GatewayServiceConfig(
        bind_host="127.0.0.1",
        bind_port=0,
        shared_secret=SHARED_SECRET,
        provider="openrouter",
        provider_api_key="sk-or-test",  # pragma: allowlist secret - synthetic test fixture
        base_url="http://127.0.0.1:9/api/v1",
        dependency_policy=policy,
        local_identity=gi.ServedIdentity(identity, gi.proof_key(KEY)),
        dependency_attestation=da.ServedAttestation.compose(digest=identity.digest, projection=policy.projection(), hmac_key=KEY),
    )
    assert config.dependency_attestation is not None
    transport = _Counting(FixtureTransport.controls(rows, label="service controls"))
    routes = dr.DependencyRoutes(
        policy=policy,
        attestation=config.dependency_attestation,
        state=DependencyRunState(client=InMemoryRunScripts(), wall_ms=lambda: clock[0]),
        cache=DependencyCache(client=InMemoryCacheClient(), wall_ms=lambda: clock[0]),
        transport=transport,
        fence=ReplayFence(),
    )
    server, thread = routes_test._serve(routes, config)
    try:
        client = DependencyClient(
            binding=da.LaunchBinding.compose(identity_digest=routes.attestation.digest, policy=policy, hmac_key=KEY),
            settings=OptimusGatewaySettings(
                gateway_url=f"http://127.0.0.1:{server.server_address[1]}",
                optimus_api_key=SecretStr(SHARED_SECRET),
                gateway_identity=routes.attestation.digest,
            ),
            guard=PreToolGuard.for_workspace(workspace_root=".", allowed_network_hosts=(), public_metadata_enabled=True),
            monotonic=time.monotonic,
            wall_ms=lambda: clock[0],
        )
        yield World(transport, client)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


@pytest.fixture
def online() -> Iterator[World]:
    yield from world(controls())


@pytest.fixture
def initializr_down() -> Iterator[World]:
    yield from world(controls(initializr=False))


APP = pom(
    "com.acme:app:1",
    parent="org.springframework.boot:spring-boot-starter-parent:4.1.3",
    deps=dep("org.x:a")
    + dep("org.x:b:1", "runtime")
    + dep("com.acme:internal:1")
    + dep("org.springframework.bootx:look:1")
    + dep("org.y:unnamed:1")
    + dep("org.x:t:1", "test"),
)


def workspace(tmp_path: Path, files: dict[str, bytes] | None = None) -> Path:
    for name, data in (files or {"pom.xml": APP}).items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return tmp_path


def test_the_estimate_reads_public_models_in_waves_and_never_sends_a_workspace_or_unproven_identity(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path))
    estimate = session.estimate(phase="explicit")
    nodes = {str(node) for node in estimate.closure.nodes}  # type: ignore[union-attr]
    # a requested identity is a node even when its model is not read; its stop says why
    read = {"com.acme:app:1", "org.x:a:1", "org.x:b:1", "org.x:lib:2", "org.y:named:1"}
    assert nodes == read | {"com.acme:internal:1", "org.springframework.bootx:look:1", "org.y:unnamed:1"}
    stops = {(stop.reason, stop.subject) for stop in estimate.closure.frontier}  # type: ignore[union-attr]
    assert stops == {
        (NOT_LOOKED_UP, "com.acme:internal:1"),  # private deny
        (NOT_LOOKED_UP, "org.springframework.bootx:look:1"),  # a lookalike of a public group
        (NOT_LOOKED_UP, "org.y:unnamed:1"),  # declared only by the workspace: no public bytes name it
    }
    sent = " ".join(online.sent())
    for absent in ("com/acme", "bootx", "org/y/unnamed"):
        assert absent not in sent
    assert "org/y/named/1/named-1.pom" in sent  # admitted later, once org.x:a:1's verified bytes named it
    assert estimate.models[estimate.root].startswith("local:")  # type: ignore[union-attr]
    inventory = render(session.inventory(phase="explicit"), 8192)
    assert "dep com.acme:internal:1 [compile] declared" in inventory  # a local fact, shown; never sent
    assert "dep org.x:a:1 [compile] managed by org.springframework.boot:spring-boot-dependencies:4.1.3" in inventory
    assert "dep org.x:t:1 [test] declared" in inventory and STATIC_LABEL in inventory


SKEW = {
    "org.x:p:1": pom("org.x:p:1", deps=dep("org.x:z:1")),
    "org.x:qp:1": pom("org.x:qp:1", packaging="pom"),
    "org.x:q:1": pom("org.x:q:1", parent="org.x:qp:1", deps=dep("org.x:z:2")),
    "org.x:z:1": pom("org.x:z:1"),
    "org.x:z:2": pom("org.x:z:2"),
}


def test_a_wave_reads_nothing_deeper_than_a_model_still_pending(tmp_path: Path) -> None:
    """Plan 12.17 Task 6 Q3: q's parent arrives a wave after p, so z:2 (below q) is unknown when z:1 (below p, the same
    depth) is first dequeued. A wave must not read z:1 then: once both versions are known they conflict, and the stop's own
    subject would have been sent. The final walk, with nothing pending, is unchanged."""
    rows = controls() + [
        r
        for gav, data in SKEW.items()
        for r in (("GET", central(gav), None, 200, data), ("GET", central(gav) + ".sha1", None, 200, sha1(data)))
    ]
    online = world(rows)
    skew = next(online)
    try:
        files = {"pom.xml": pom("com.acme:skew:1", deps=dep("org.x:p:1") + dep("org.x:q:1"))}
        estimate = skew.session(workspace(tmp_path, files)).estimate(phase="explicit")
        stops = {(stop.reason, stop.subject) for stop in estimate.closure.frontier}  # type: ignore[union-attr]
        assert {("unmanaged_conflict", "org.x:z:1"), ("unmanaged_conflict", "org.x:z:2")} <= stops
        sent = " ".join(skew.sent())
        assert "org/x/qp/1/qp-1.pom" in sent
        assert "org/x/z/" not in sent, "a conflicting version was read before its sibling could be known"
    finally:
        online.close()


BOMS = {f"org.x:bom{i}:1": pom(f"org.x:bom{i}:1", packaging="pom", managed=dep(f"org.x:m{i}:1")) for i in range(3)}


def test_a_wave_queues_every_bom_import_a_model_still_needs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan 12.17 Task 6, case 1: a model importing many BOMs (a Spring Cloud project imports dozens) must not learn one per
    wave. Every import still pending is queued in the same wave, so three imports need one wave, not three."""
    import optimus.context.dependency_service as service

    monkeypatch.setattr(service, "MAX_WAVES", 2)
    rows = controls() + [
        r
        for gav, data in BOMS.items()
        for r in (("GET", central(gav), None, 200, data), ("GET", central(gav) + ".sha1", None, 200, sha1(data)))
    ]
    online = world(rows)
    boms = next(online)
    try:
        imports = "".join(
            f"<dependency><groupId>org.x</groupId><artifactId>bom{i}</artifactId><version>1</version><type>pom</type><scope>import</scope></dependency>"
            for i in range(3)
        )
        files = {"pom.xml": pom("com.acme:boms:1", managed=imports, deps=dep("org.x:m2"))}
        estimate = boms.session(workspace(tmp_path, files)).estimate(phase="explicit")
        assert not isinstance(estimate.inventory, FrontierStop), estimate.inventory  # type: ignore[union-attr]
        declared = {(d.artifact, d.version) for d in estimate.inventory.declarations}  # type: ignore[union-attr]
        assert declared == {("m2", "1")}, "the third import's management reached the root"
    finally:
        online.close()


def _import(gav: str) -> str:
    group, artifact, version = gav.split(":")
    return f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version><type>pom</type><scope>import</scope></dependency>"


UNLISTED = {f"org.z:bom{i}:1": pom(f"org.z:bom{i}:1", packaging="pom", managed=dep(f"org.x:n{i}:1")) for i in range(3)}
HUB = {"org.x:hub:1": pom("org.x:hub:1", packaging="pom", managed="".join(_import(gav) for gav in UNLISTED))}


def test_a_wave_admits_every_unlisted_import_that_verified_bytes_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """org.z is not a listed group, so its BOMs are admitted only once the verified hub names them and the closure awaits
    them. All three must be admitted in the wave after the hub, not one per wave."""
    import optimus.context.dependency_service as service

    monkeypatch.setattr(service, "MAX_WAVES", 2)
    served = {**UNLISTED, **HUB}
    rows = controls() + [
        r
        for gav, data in served.items()
        for r in (("GET", central(gav), None, 200, data), ("GET", central(gav) + ".sha1", None, 200, sha1(data)))
    ]
    online = world(rows)
    hub = next(online)
    try:
        files = {"pom.xml": pom("com.acme:hubbed:1", managed=_import("org.x:hub:1"), deps=dep("org.x:n2"))}
        estimate = hub.session(workspace(tmp_path, files)).estimate(phase="explicit")
        assert not isinstance(estimate.inventory, FrontierStop), estimate.inventory  # type: ignore[union-attr]
        assert {(d.artifact, d.version) for d in estimate.inventory.declarations} == {("n2", "1")}  # type: ignore[union-attr]
        assert all(f"org/z/bom{i}/1/bom{i}-1.pom" in " ".join(hub.sent()) for i in range(3))
    finally:
        online.close()


def test_an_unproven_identity_is_asked_again_and_bytes_of_another_identity_are_refused(online: World, tmp_path: Path) -> None:
    files = {"pom.xml": pom("com.acme:app:1", deps=dep("org.y:named:1") + dep("org.x:a:1") + dep("org.x:liar:1"))}
    estimate = online.session(workspace(tmp_path, files)).estimate(phase="explicit")
    # org.y:named:1 is unproven on the first wave; once org.x:a:1's verified bytes name it, the next wave reads it
    assert "org/y/named/1/named-1.pom" in " ".join(online.sent())
    stops = {(stop.reason, stop.subject) for stop in estimate.closure.frontier}  # type: ignore[union-attr]
    assert stops == {("dependency.unknown:wrong_identity", "org.x:liar:1")}  # the gateway refuses another identity's bytes


def test_the_host_refuses_a_verified_reply_for_another_identity_or_digest() -> None:
    # a second guard at the gateway-to-host boundary: the host never trusts a "verified" label alone
    asked = parse_coordinate("org.x:liar:1")
    for data, digest in ((pom("org.x:other:1"), None), (pom("org.x:liar:1"), "0" * 64)):
        reply = {"status": "verified", "body_b64": base64.b64encode(data).decode(), "sha256": digest or hashlib.sha256(data).hexdigest()}
        assert _verified_model(asked, reply) == "dependency.reply_unusable"
    good = pom("org.x:liar:1")
    reply = {"status": "verified", "body_b64": base64.b64encode(good).decode(), "sha256": hashlib.sha256(good).hexdigest(), "source": "s"}
    assert not isinstance(_verified_model(asked, reply), str)


def test_why_and_conflicts_come_from_the_same_estimate(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path))
    why = session.why("org.x", "lib", phase="explicit")
    assert why.rows[:2] == (
        "2 hops: com.acme:app:1 > org.x:a:1 [compile] > org.x:lib:2 [compile] [basis: estimate]",
        "2 hops: com.acme:app:1 > org.x:b:1 [runtime] > org.x:lib:2 [runtime] [basis: estimate]",
    )
    sends = len(online.sent())
    assert session.conflicts(phase="explicit").rows == ("no unmanaged version conflict in the estimate [basis: estimate]",)
    assert len(online.sent()) == sends  # one estimate per run


def test_advice_recommends_the_cloud_bom_with_its_sources(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path))
    result = session.advice(phase="explicit", starters=("cloud-config-client",))
    text = render(result, 8192)
    assert result.status == "ok", text
    assert "advice: recommended org.springframework.cloud:spring-cloud-dependencies:2025.1.5" in text
    assert "baseline: Boot 4.1.3 (from org.springframework.boot:spring-boot-starter-parent:4.1.3), Java 17 (java.version)" in text
    assert "<artifactId>spring-cloud-starter-config</artifactId></dependency>" in text
    assert "source: Initializr: https://start.spring.io/dependencies?bootVersion=4.1.3 (observed 2027-01-15T08:00:00.000Z)" in text
    assert "source: official snapshot: https://api.spring.io/projects/spring-cloud/generations" in text


def test_an_initializr_outage_falls_back_to_the_snapshot_and_central_and_says_so(initializr_down: World, tmp_path: Path) -> None:
    session = initializr_down.session(workspace(tmp_path))
    result = session.advice(phase="explicit", starters=("cloud-config-client",))
    assert (
        FALLBACK_LABEL in result.labels
        and "advice: recommended org.springframework.cloud:spring-cloud-dependencies:2025.1.5 [basis: published]" in result.rows
    )
    assert not any("spring-cloud-starter-config" in row for row in result.rows)  # no Initializr map: nothing invented


def test_advisories_count_matched_no_match_and_incomplete_separately(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path))
    result = session.advisories(phase="explicit")
    # the three components that were not looked up stay visible as not queried (the coverage gap)
    assert (
        result.rows[0]
        == "Advisories (OSV): 1 matched, 2 no match; INCOMPLETE: 4 not covered, 0 with more pages not read. [basis: estimate]"
    )
    assert "com.acme:internal:1: not_queried dependency.not_looked_up [basis: estimate]" in result.rows
    assert (
        "org.x:a:1: matched GHSA-test-0001 [basis: estimate]" in result.rows
        and "org.x:lib:2: failed continuation_only [basis: estimate]" in result.rows
    )
    # the matched advisory, then the batch query itself with its time (CP2: a no-match answer is cited too)
    assert [c.source for c in result.citations] == ["https://osv.dev/vulnerability/GHSA-test-0001", "https://osv.dev (batch query)"]
    assert "evil.test" not in render(result, 8192)  # upstream references never reach the result
    assert result.coverage["failed"] == 1 and result.coverage["matched"] == 1


@pytest.mark.parametrize(
    ("change", "reason"), [({"stale": True}, "stale_answer"), ({"observed_utc": None}, "undated_answer")], ids=["stale", "undated"]
)
def test_a_stale_or_undated_osv_answer_is_never_current_coverage(
    change: dict[str, Any], reason: str, online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 6: the Gateway's stale flag and a missing observation time reach the coverage and the host's notice."""
    session = online.session(workspace(tmp_path))
    real = session.run.call

    def call(route: str, action: str, fields: Any, **kwargs: Any) -> Any:
        reply = real(route, action, fields, **kwargs)
        return {**reply, **change} if action == "osv_batch" else reply

    monkeypatch.setattr(session.run, "call", call)
    result = session.advisories(phase="explicit")
    assert f"org.x:b:1: failed {reason} [basis: estimate]" in result.rows and "INCOMPLETE" in result.rows[0]  # the notice the host appends
    assert result.coverage["no_match"] == 0
    if reason == "stale_answer":
        assert result.rows[0].endswith("1 matched only in a stale answer. [basis: estimate]") and all(c.stale for c in result.citations), (
            result.citations
        )


def test_advisory_batches_are_sent_in_sorted_identity_order_and_each_slot_names_its_own_component(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plan 12.17 Task 6 P2: the admitted components are sorted by (group, artifact, version) before batching, so the OSV
    request is the same for any closure order, and every reply slot stays bound to the identity it was sent for."""
    # closure order b, a-b, a; the joined strings would sort a-b before a ('-' < ':'), the tuple sorts a first (Codex v4.11 4)
    files = {"pom.xml": pom("com.acme:app:1", deps=dep("org.x:b:1") + dep("org.x:a-b:1") + dep("org.x:a:1"))}
    session = online.session(workspace(tmp_path, files))
    sent: list[list[str]] = []

    def call(route: str, action: str, fields: Any, **kwargs: Any) -> Any:
        if action != "osv_batch":
            return real(route, action, fields, **kwargs)
        names = [f"{i['group']}:{i['artifact']}:{i['version']}" for i in fields["identities"]]
        sent.append(names)
        slots = [{"ids": ["ID-" + name.replace(":", ".")]} for name in names]
        return {"status": "observed", "results": slots, "observed_utc": "2026-12-05T00:00:00.000000Z"}

    real = session.run.call
    monkeypatch.setattr(session.run, "call", call)
    monkeypatch.setattr(dependency_service, "OSV_BATCH", 3)  # the batch boundary falls inside the sorted list
    result = session.advisories(phase="explicit")
    assert sent == [["org.x:a:1", "org.x:a-b:1", "org.x:b:1"], ["org.x:lib:2", "org.y:named:1"]], sent
    for name in ("org.x:a:1", "org.x:a-b:1", "org.x:b:1", "org.x:lib:2", "org.y:named:1"):
        assert f"{name}: matched ID-{name.replace(':', '.')} [basis: estimate]" in result.rows, result.rows


def test_a_standalone_lookup_never_sends_a_local_only_artifact_name(online: World, tmp_path: Path) -> None:
    """Codex CP2 2: the first operation of a turn may be a lookup; it registers every local module name first, without
    fetching a graph, so a local module under a listed group is never looked up. An unusable module stops the lookup; a
    declared module with no POM holds no name and does not."""
    files = {
        "pom.xml": pom("com.acme:parent:1", packaging="pom", modules="<module>fork</module>"),
        "fork/pom.xml": pom("org.x:fork:1"),
    }
    session = online.session(workspace(tmp_path, files))
    result = session.lookup("org.x", "fork", phase="explicit")
    assert result.status == "failed" and "dependency.origin_unknown" in (result.reason or "")
    assert not any("org/x/fork" in sent for sent in online.sent())
    unusable = {"pom.xml": pom("com.acme:parent:1", packaging="pom", modules="<module>bad</module>"), "bad/pom.xml": b"<project"}
    other = online.session(workspace(tmp_path / "other", unusable))
    assert "dependency.workspace_names_unknown" in (other.lookup("org.x", "a", phase="explicit").reason or "")
    missing = {"pom.xml": pom("com.acme:parent:1", packaging="pom", modules="<module>gone</module>")}
    gone = online.session(workspace(tmp_path / "gone", missing))
    assert "workspace_names_unknown" not in (gone.lookup("org.x", "a", phase="explicit").reason or "")
    # CP2 Fable 1: an aggregator with two modules selects none, and the modules' shared local parent is still a local name
    aggregator = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>mods/a</module><module>mods/b</module>"),
        "mods/pom.xml": pom("org.x:secret-parent:1", packaging="pom"),
        "mods/a/pom.xml": pom("com.acme:a:1", parent="org.x:secret-parent:1"),
        "mods/b/pom.xml": pom("com.acme:b:1", parent="org.x:secret-parent:1"),
    }
    agg = online.session(workspace(tmp_path / "agg", aggregator))
    found = agg.lookup("org.x", "secret-parent", phase="explicit")
    assert found.status == "failed" and "dependency.origin_unknown" in (found.reason or "")
    assert not any("org/x/secret-parent" in sent for sent in online.sent())
    broken = online.session(workspace(tmp_path / "broken", {**aggregator, "mods/pom.xml": b"<project"}))
    assert "dependency.workspace_names_unknown" in (broken.lookup("org.x", "a", phase="explicit").reason or "")


def _stale(session: Any, monkeypatch: pytest.MonkeyPatch, *, spring: bool, listing: bool, undated: bool = False) -> None:
    """Marks the Gateway's Initializr answer, the Cloud BOM listing, or both, as stale (or the listing as undated)."""
    real = session.run.call

    def call(route: str, action: str, fields: Any, **kwargs: Any) -> Any:
        reply = real(route, action, fields, **kwargs)
        if spring and action == "spring" and isinstance(reply.get("replies"), dict):
            dependencies = reply["replies"].get("dependencies")
            if isinstance(dependencies, dict):
                return {**reply, "replies": {**reply["replies"], "dependencies": {**dependencies, "stale": True}}}
        if listing and action == "publication" and fields.get("artifact") == "spring-cloud-dependencies":
            return {**reply, "observed_utc": None} if undated else {**reply, "stale": True}
        return reply

    monkeypatch.setattr(session.run, "call", call)


@pytest.mark.parametrize(
    ("fixture", "spring", "fetched", "undated"),
    [
        ("online", True, False, False),
        ("initializr_down", False, False, False),
        ("online", False, True, False),
        ("initializr_down", False, False, True),  # CP2 Fable review of 4a3a9bb, 3: an undated list is no current list
    ],
    ids=["stale-initializr", "initializr-down", "current-initializr", "undated-listing"],
)
def test_stale_initializr_or_listing_evidence_never_picks_or_fetches_a_cloud_bom(
    fixture: str,
    spring: bool,
    fetched: bool,
    undated: bool,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CP2 Fable 7: with no current Initializr mapping and no current Central listing, no release POM is chosen or fetched.
    With a stale listing the advice is never `recommended`, even when a current Initializr map picks and verifies the BOM
    (Codex CP2 re-review 5)."""
    used: World = request.getfixturevalue(fixture)
    session = used.session(workspace(tmp_path))
    _stale(session, monkeypatch, spring=spring, listing=True, undated=undated)
    result = session.advice(phase="explicit", starters=("cloud-config-client",))
    assert not any(row.startswith("advice: recommended") for row in result.rows), result.rows
    assert any("spring-cloud-dependencies/2025.1.5" in sent for sent in used.sent()) is fetched, used.sent()


def test_a_module_pom_that_exists_but_cannot_be_read_sends_nothing(online: World, tmp_path: Path) -> None:
    """CP2 Fable review of 4a3a9bb, 1 and 5: a POM that exists but cannot be read may hold a name, so neither path sends
    anything, and the estimate names the file. (A directory stands in for a locked or permission-denied file: the file
    policy says "not found" for both.)"""
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
        "a/pom.xml": pom("com.acme:a:1", deps=dep("org.x:secret:1")),
    }
    root = workspace(tmp_path, files)
    (root / "b" / "pom.xml").mkdir(parents=True)
    session = online.session(root)
    estimate = session.estimate("a", phase="explicit")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.workspace_names_unknown"
    assert "workspace b/pom.xml: unreadable" in estimate.frontier
    assert "dependency.workspace_names_unknown" in (session.lookup("org.x", "secret", phase="explicit").reason or "")
    assert not any("org/x/secret" in sent for sent in online.sent()), online.sent()


def test_the_reader_says_missing_only_for_an_absent_path(tmp_path: Path) -> None:
    """CP2 Fable review of 4a3a9bb, 1: the policy's "not found" for a file that exists (here a refused open) is unreadable."""
    (tmp_path / "pom.xml").write_bytes(b"<project/>")
    refused = SimpleNamespace(root=tmp_path, read=lambda path, purpose: (SimpleNamespace(allowed=False, reason="excluded.not_found"), None))
    read = workspace_reader(refused)  # type: ignore[arg-type]
    with pytest.raises(WorkspaceUnavailable) as present:
        read("pom.xml")
    with pytest.raises(WorkspaceUnavailable) as absent:
        read("gone/pom.xml")
    assert (present.value.reason, absent.value.reason) == ("unreadable", "missing")


def _denied(monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    """The platform refuses to say whether anything is at a path ending in ``suffix`` (a folder that cannot be searched)."""
    real = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if str(path).replace("\\", "/").endswith(suffix):
            raise PermissionError(13, "denied")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)


def test_a_path_the_platform_will_not_describe_is_never_absent(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP2 second re-review 1: `lexists` says False when a folder on the way cannot be searched, so absence needs a
    confirmed not-found. A declared module whose POM cannot be described stops both paths, and nothing is sent."""
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
        "a/pom.xml": pom("com.acme:a:1", deps=dep("org.x:secret:1")),
    }
    session = online.session(workspace(tmp_path, files))
    _denied(monkeypatch, "b/pom.xml")
    estimate = session.estimate("a", phase="explicit")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.workspace_names_unknown"
    assert "dependency.workspace_names_unknown" in (session.lookup("org.x", "secret", phase="explicit").reason or "")
    assert not any("org/x/secret" in sent for sent in online.sent()), online.sent()


def _unusable_module_sends_nothing(online: World, root: Path, module: str) -> None:
    session = online.session(root)
    estimate = session.estimate("a", phase="explicit")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.workspace_names_unknown", estimate
    assert any(module in stop for stop in estimate.frontier), estimate.frontier
    assert "dependency.workspace_names_unknown" in (session.lookup("org.x", "secret", phase="explicit").reason or "")
    assert not any("org/x/secret" in sent for sent in online.sent()), online.sent()


@pytest.mark.skipif(sys.platform != "win32", reason="MAX_PATH and mandatory byte-range locks are Windows behaviour")
def test_a_locked_pom_on_a_long_windows_path_is_never_absent(online: World, tmp_path: Path) -> None:
    """Fable review of 1f45a35, 1: the file policy opens a long path in its `\\\\?\\` form; a plain-path probe says not found
    for a file that exists, so the probe uses the same form. A locked module POM over 260 characters sends nothing."""
    import msvcrt

    deep = "/".join(["d" * 40] * 6)
    modules = f"<module>a</module><module>{deep}</module>"
    root = workspace(
        tmp_path,
        {"pom.xml": pom("com.acme:agg:1", packaging="pom", modules=modules), "a/pom.xml": pom("com.acme:a:1", deps=dep("org.x:secret:1"))},
    )
    target = root / deep / "pom.xml"
    assert len(str(target)) > 260
    os.makedirs(reachable_path(target.parent))
    with open(reachable_path(target), "wb") as out:
        out.write(pom("org.x:secret:1"))
    with open(reachable_path(target), "r+b") as held:
        msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 10)
        try:
            _unusable_module_sends_nothing(online, root, deep)
        finally:
            msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 10)


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0, reason="POSIX search permission; root ignores it")
def test_a_module_folder_that_cannot_be_searched_is_never_absent(online: World, tmp_path: Path) -> None:
    """Fable review of 1f45a35, 3: the real POSIX boundary, not a faked lstat. A module folder without search permission
    makes lstat raise EACCES, so its POM is unreadable and nothing is sent."""
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
        "a/pom.xml": pom("com.acme:a:1", deps=dep("org.x:secret:1")),
        "b/pom.xml": pom("org.x:secret:1"),
    }
    root = workspace(tmp_path, files)
    (root / "b").chmod(0)
    try:
        _unusable_module_sends_nothing(online, root, "b/pom.xml")
    finally:
        (root / "b").chmod(0o755)


def test_a_name_that_becomes_local_during_the_turn_is_never_sent(online: World, tmp_path: Path) -> None:
    """Codex CP2 second re-review 2: the names are checked again before every non-direct egress. A module POM that appears
    after the first lookup makes the workspace changed for the rest of the turn, and its name is never sent."""
    files = {"pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>")}
    root = workspace(tmp_path, files)
    (root / "a").mkdir()
    (root / "a" / "pom.xml").write_bytes(pom("com.acme:a:1"))
    session = online.session(root)
    session.lookup("org.x", "a", phase="explicit")  # names known: b has no POM yet
    (root / "b").mkdir()
    (root / "b" / "pom.xml").write_bytes(pom("org.x:fresh:1"))
    assert "dependency.workspace_changed" in (session.lookup("org.x", "fresh", phase="explicit").reason or "")
    assert session.estimate("a", phase="explicit").reason == "dependency.workspace_changed"  # type: ignore[union-attr]
    assert not any("org/x/fresh" in sent for sent in online.sent()), online.sent()
    binding = session.run._binding  # a direct coordinate allowed on the client side only: the signed literal is unchanged
    session.run._binding = replace(binding, policy=replace(binding.policy, allow_direct_coordinate=True))
    grant = session.run.grant_direct("publication", {"group": "org.x", "artifact": "fresh"})
    direct = session.lookup("org.x", "fresh", phase="explicit", grant=grant)  # the strict /deps command names it itself
    assert "dependency.workspace_changed" not in (direct.reason or "")  # a direct grant is never stopped by the names
    assert any("org/x/fresh" in sent for sent in online.sent()), online.sent()


def test_a_workspace_change_after_the_estimate_stops_every_later_egress(online: World, tmp_path: Path) -> None:
    """Codex CP2 second re-review 2: an estimate made before the workspace changed is cached, but the advisory batch,
    Spring and the Central listing each check the names again first, so nothing more is sent."""
    root = workspace(tmp_path)
    session = online.session(root)
    assert not isinstance(session.estimate(phase="explicit"), OperationResult)
    sent = len(online.sent())
    (root / "pom.xml").write_bytes(APP + b"<!-- edited -->")
    advisories = session.advisories(phase="explicit")
    assert "dependency.workspace_changed" in " ".join(advisories.rows), advisories.rows
    session.advice(phase="explicit", starters=("cloud-config-client",))
    assert online.sent()[sent:] == []


def test_a_workspace_change_during_the_walk_stops_the_next_wave(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP2 second re-review 2: each wave of model reads checks the names again, so an edit during the walk stops it."""
    root = workspace(tmp_path)
    session = online.session(root)
    real = session.run.call
    models: list[str] = []

    def call(route: str, action: str, fields: Any, **kwargs: Any) -> Any:
        if action == "model":
            models.append(fields["artifact"])
            (root / "pom.xml").write_bytes(APP + b"<!-- edited during the walk -->")
        return real(route, action, fields, **kwargs)

    monkeypatch.setattr(session.run, "call", call)
    estimate = session.estimate(phase="explicit")
    assert not isinstance(estimate, OperationResult)
    assert models == ["spring-boot-starter-parent"]  # the first wave only
    assert {stop.reason for stop in estimate.closure.frontier} == {"dependency.workspace_changed"}


def test_a_request_queued_behind_a_full_wave_checks_the_names_when_it_leaves(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 third re-review 1: a wave of nine models runs eight at a time. The ninth starts only after one of the first
    eight returns; a module POM naming it appears before that, so it is never sent on the wave's first scan."""
    deps = "".join(dep(f"org.x:m{i}:1") for i in range(1, 10))
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
        "a/pom.xml": pom("com.acme:a:1", deps=deps),
    }
    root = workspace(tmp_path, files)
    session = online.session(root)
    real = session.run.call
    changed, written = threading.Lock(), threading.Event()

    def call(route: str, action: str, fields: Any, **kwargs: Any) -> Any:
        try:
            return real(route, action, fields, **kwargs)
        finally:
            if action == "model" and changed.acquire(blocking=False):  # the first request to return: before the ninth starts
                (root / "b").mkdir()
                (root / "b" / "pom.xml").write_bytes(pom("org.x:m9:1"))
                written.set()
            else:
                assert written.wait(10)  # no worker frees itself for the ninth before the POM is on disk

    monkeypatch.setattr(session.run, "call", call)
    session.estimate("a", phase="explicit")
    assert changed.locked() and any("org/x/m" in sent for sent in online.sent()), online.sent()
    assert not any("org/x/m9" in sent for sent in online.sent()), online.sent()


def test_a_name_scan_spends_the_phase_allowance_and_stops_when_it_is_spent(online: World, tmp_path: Path) -> None:
    """Codex CP2 third re-review 2: a scan is charged to its phase. Past the automatic deadline it stops reading, caches
    nothing and sends nothing; an explicit scan spends the explicit allowance."""
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
        "a/pom.xml": pom("com.acme:a:1"),
        "b/pom.xml": pom("com.acme:b:1"),
    }
    session = online.session(workspace(tmp_path, files))  # three files: a scan cut short reads only the first
    client, read = session.run._client, session._read_file
    real, offset = client._monotonic, [0.0]
    client._monotonic = lambda: real() + offset[0]  # type: ignore[method-assign]

    def slow(step: float) -> Any:
        def read_slowly(path: str) -> bytes:
            offset[0] += step
            return read(path)

        return read_slowly

    session._read_file = slow(6.0)  # the first file read ends past the five-second automatic deadline
    assert "dependency.deadline" in (session.lookup("org.x", "a", phase="automatic").reason or "")
    assert online.sent() == []
    first, session._read_file = offset[0], read
    assert first == 6.0  # the scan stopped before its second read
    assert session._names is None  # and cached nothing
    left = session.run._explicit_left

    def once(path: str) -> bytes:
        session._read_file = read
        offset[0] += 10.0
        return read(path)

    session._read_file = once  # nothing was cached: the explicit lookup scans again, ten seconds long
    session.lookup("org.x", "a", phase="explicit")
    assert any("org/x/a" in sent for sent in online.sent()), online.sent()
    assert session.run._explicit_left <= left - 10.0


THREE_POMS = {
    "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
    "a/pom.xml": pom("com.acme:a:1"),
    "b/pom.xml": pom("com.acme:b:1"),
}


def _late_clock(session: DependencySession) -> list[float]:
    """The run's clock, pushed forward by the returned offset (seconds)."""
    client, offset = session.run._client, [0.0]
    real = client._monotonic
    client._monotonic = lambda: real() + offset[0]  # type: ignore[method-assign]
    return offset


def test_an_estimate_cut_short_by_the_automatic_deadline_is_charged_and_not_kept(online: World, tmp_path: Path) -> None:
    """Fable review of d7d4e83, 2 and 4: the module selection is charged to its phase, and an estimate refused for time is
    not kept, so the turn's explicit phase gets its own attempt."""
    session = online.session(workspace(tmp_path, THREE_POMS))
    offset, read = _late_clock(session), session._read_file

    def slow(path: str) -> bytes:
        offset[0] += 6.0
        return read(path)

    session._read_file = slow
    estimate = session.estimate("a", phase="automatic")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.deadline"
    assert offset[0] == 6.0  # the selection stopped before its second read
    session._read_file = read
    assert not isinstance(session.estimate("a", phase="explicit"), OperationResult)


def test_the_closure_parse_starts_only_inside_the_allowance(online: World, tmp_path: Path) -> None:
    """Fable review of d7d4e83, 3: a first scan whose last read ends past the deadline does not go on to parse and register
    every descriptor; it caches nothing."""
    session = online.session(workspace(tmp_path, THREE_POMS))
    offset, read = _late_clock(session), session._read_file

    def late_last(path: str) -> bytes:
        if path.endswith("b/pom.xml"):
            offset[0] += 6.0
        return read(path)

    session._read_file = late_last
    assert "dependency.deadline" in (session.lookup("org.x", "a", phase="automatic").reason or "")
    assert session._names is None and online.sent() == []


def test_a_cancel_while_the_names_are_checked_stops_the_request(online: World, tmp_path: Path) -> None:
    """Fable review of d7d4e83, 1: `ready` may scan; a cancel during it is seen before the post, so nothing leaves."""
    session = online.session(workspace(tmp_path))
    session.lookup("org.x", "a", phase="explicit")  # the names are registered; later checks rescan inside `ready`
    read = session._read_file

    def cancelling(path: str) -> bytes:
        session.run.cancel()
        return read(path)

    posted: list[str] = []
    real_post = session.run._post

    def post(route: str) -> Any:
        send = real_post(route)

        def recorded(raw: bytes, *, claim: Any = None, **kwargs: Any) -> Any:
            def claimed() -> None:
                if claim is not None:
                    claim()
                posted.append(json.loads(raw)["action"])  # the request leaves now

            return send(raw, claim=claimed, **kwargs)

        return recorded

    session.run._post = post  # type: ignore[method-assign]
    session._read_file = cancelling
    assert "dependency.cancelled" in (session.lookup("org.x", "b", phase="explicit").reason or "")
    assert posted == ["cancel"], posted  # the lookup never left the host, not even to the Gateway
    assert not any("org/x/b" in sent for sent in online.sent()), online.sent()


def _post_hook(session: DependencySession, hook: Any) -> list[str]:
    """Record the actions the client posts to the Gateway; ``hook`` runs once, when the transport is fetched for a
    non-cancel request (where `_send` may wait for the run's lock)."""
    posted: list[str] = []
    real_post, fired = session.run._post, [False]

    def post(route: str) -> Any:
        send = real_post(route)
        if not fired[0] and not session.run.cancelled:
            fired[0] = True
            hook()

        def recorded(raw: bytes, *, claim: Any = None, **kwargs: Any) -> Any:
            def claimed() -> None:
                if claim is not None:
                    claim()
                posted.append(json.loads(raw)["action"])  # the request leaves now

            return send(raw, claim=claimed, **kwargs)

        return recorded

    session.run._post = post  # type: ignore[method-assign]
    return posted


def test_a_workspace_change_while_the_transport_is_fetched_stops_the_request(online: World, tmp_path: Path) -> None:
    """Codex CP2 fourth re-review 1: fetching the transport may wait for the run's lock, so it happens before the last name
    check; a module that becomes local during that wait is never sent."""
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>a</module><module>b</module>"),
        "a/pom.xml": pom("com.acme:a:1"),
    }
    root = workspace(tmp_path, files)
    session = online.session(root)
    session.lookup("org.x", "a", phase="explicit")  # the names are registered

    def becomes_local() -> None:
        (root / "b").mkdir()
        (root / "b" / "pom.xml").write_bytes(pom("org.x:fresh:1"))

    posted = _post_hook(session, becomes_local)
    assert "dependency.workspace_changed" in (session.lookup("org.x", "fresh", phase="explicit").reason or "")
    assert posted == [] and not any("org/x/fresh" in sent for sent in online.sent()), (posted, online.sent())


def test_a_cancel_while_the_transport_is_fetched_stops_the_request(online: World, tmp_path: Path) -> None:
    """Codex CP2 fourth re-review 1: the cancel check also follows every wait, so only the cancel itself leaves."""
    session = online.session(workspace(tmp_path))
    session.lookup("org.x", "a", phase="explicit")
    posted = _post_hook(session, session.run.cancel)
    assert "dependency.cancelled" in (session.lookup("org.x", "b", phase="explicit").reason or "")
    assert posted == ["cancel"], posted


def test_the_run_setup_fits_the_automatic_five_seconds(online: World, tmp_path: Path) -> None:
    """Codex CP2 fourth re-review 2: attestation and open share one deadline, five seconds from the run's start, even when
    attestation takes 2.5 of them."""
    client = online.client
    factory, deadlines, offset = client._post_factory, [], [0.0]
    real = client._monotonic
    client._monotonic = lambda: real() + offset[0]  # type: ignore[method-assign]

    def recording(settings: Any, **options: Any) -> Any:
        post = factory(settings, **options)

        def recorded(raw: bytes, **kwargs: Any) -> Any:
            deadlines.append(kwargs["deadline"])
            reply = post(raw, **kwargs)
            offset[0] += 2.5 if len(deadlines) == 1 else 0.0  # a slow attestation
            return reply

        return recorded

    client._post_factory = recording  # type: ignore[method-assign]
    start = client._monotonic()
    online.session(workspace(tmp_path))
    assert len(deadlines) == 2 and all(deadline <= start + 5.5 for deadline in deadlines), (start, deadlines)


def test_an_estimate_stops_between_descriptor_parses_when_its_time_is_spent(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 fourth re-review 3: the selected descriptors are parsed again for each estimate; each parse is timed, so a
    clock that runs out during the parses stops the estimate, which is not kept."""
    files = {**THREE_POMS, "a/pom.xml": pom("com.acme:a:1", parent="com.acme:agg:1")}  # a and its local parent: two parses
    session = online.session(workspace(tmp_path, files))
    assert not isinstance(session.estimate("a", phase="explicit"), OperationResult)  # names and root registered
    offset, real = _late_clock(session), dependency_service.project_pom

    def slow(data: bytes) -> Any:
        offset[0] += 6.0
        return real(data)

    monkeypatch.setattr(dependency_service, "project_pom", slow)
    profiles = frozenset({"other"})  # another estimate key: parsed again
    estimate = session.estimate("a", phase="automatic", profiles=profiles)
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.deadline", estimate
    assert offset[0] == 6.0  # one parse, then the time check stopped it
    monkeypatch.setattr(dependency_service, "project_pom", real)
    assert not isinstance(session.estimate("a", phase="explicit", profiles=profiles), OperationResult)


def test_a_first_estimate_stops_between_registration_parses_when_its_time_is_spent(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fable review of 7d00004, 1: the clock runs out between two parses inside the root's registration (not on a read):
    the registration stops after one parse, and the estimate is refused for time."""
    files = {**THREE_POMS, "a/pom.xml": pom("com.acme:a:1", parent="com.acme:agg:1")}  # a and its local parent: two parses
    session = online.session(workspace(tmp_path, files))
    session.lookup("org.x", "x", phase="explicit")  # the names are registered first, outside the slow clock
    offset, real = _late_clock(session), dependency_client.project_pom

    def slow(data: bytes) -> Any:
        offset[0] += 6.0
        return real(data)

    monkeypatch.setattr(dependency_client, "project_pom", slow)
    estimate = session.estimate("a", phase="automatic")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.deadline", estimate
    assert offset[0] == 6.0  # one registration parse, then the time check stopped it


def test_a_direct_request_past_its_deadline_after_the_transport_wait_never_leaves(online: World, tmp_path: Path) -> None:
    """Codex CP2 fourth re-review 1: the deadline is checked after every wait too, for a direct grant (no name check)."""
    session = online.session(workspace(tmp_path))
    binding = session.run._binding
    session.run._binding = replace(binding, policy=replace(binding.policy, allow_direct_coordinate=True))
    grant = session.run.grant_direct("publication", {"group": "org.x", "artifact": "a"})
    offset = _late_clock(session)

    def late() -> None:
        offset[0] += 4000.0  # past the run's one-hour lifetime

    posted = _post_hook(session, late)
    assert "dependency.deadline" in (session.lookup("org.x", "a", phase="explicit", grant=grant).reason or "")
    assert posted == [], posted


def test_a_selection_that_saw_another_workspace_than_the_names_is_refused(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 second re-review 2: the module selection and the name inventory must describe one workspace."""
    real = dependency_service.workspace_names

    def other_bytes(read: Any) -> Any:
        descriptors, stops, root, reads = real(read)
        return descriptors, stops, root, {**reads, "pom.xml": "0" * 64}

    monkeypatch.setattr(dependency_service, "workspace_names", other_bytes)
    session = online.session(workspace(tmp_path))
    estimate = session.estimate(phase="explicit")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.workspace_changed"
    assert "dependency.workspace_changed" in (session.lookup("org.x", "a", phase="explicit").reason or "")  # for the rest of the turn
    assert online.sent() == []


def test_a_graph_walk_never_sends_another_modules_local_parent(online: World, tmp_path: Path) -> None:
    """Codex CP2 re-review 2: module A depends on a listed coordinate that is only module B's local parent, outside the declared
    modules. A's first estimate, before any standalone lookup, sends nothing for it."""
    files = {
        "pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>mods/a</module><module>mods/b</module>"),
        "mods/pom.xml": pom("org.x:secret-parent:1", packaging="pom"),
        "mods/a/pom.xml": pom("com.acme:a:1", deps=dep("org.x:secret-parent:1")),
        "mods/b/pom.xml": pom("com.acme:b:1", parent="org.x:secret-parent:1"),
    }
    session = online.session(workspace(tmp_path, files))
    session.estimate("mods/a", phase="explicit")
    assert not any("org/x/secret-parent" in sent for sent in online.sent()), online.sent()


def test_diff_reads_the_candidate_version_and_keeps_the_current_estimate(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path))
    result = session.diff("org.x", "lib", "3", phase="explicit")
    assert "changed org.x:lib: 2 -> 3 [basis: estimate]" in result.rows
    assert session.diff("org.x", "lib", "../3", phase="explicit").reason == "change_outside_the_coordinate_grammar"


def test_a_diff_on_a_kept_estimate_parses_nothing_and_stops_when_the_allowance_is_spent(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex CP2 fifth re-review 1: `diff` reuses the estimate's parsed descriptors, and its candidate walk is charged, so a
    kept estimate with the explicit allowance spent starts no walk and sends nothing."""
    session = online.session(workspace(tmp_path))
    assert not isinstance(session.estimate(phase="explicit"), OperationResult)  # kept for the turn
    sent = list(online.sent())

    def parsed_again(data: bytes) -> Any:
        raise AssertionError("diff parsed a descriptor again")

    def walked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("diff started its walk with no allowance left")

    monkeypatch.setattr(dependency_service, "project_pom", parsed_again)
    monkeypatch.setattr(session, "_walk", walked)
    session.run._explicit_left = 0.0
    assert session.diff("org.x", "lib", "3", phase="explicit").reason == "dependency.deadline"
    assert online.sent() == sent, online.sent()


def test_a_candidate_read_out_of_time_leaves_a_partial_diff_and_the_next_diff_starts_nothing(online: World, tmp_path: Path) -> None:
    """Fable review of 5f2fae7, 2 and 3: with the real walk and the real clock, a candidate read refused for time leaves a
    partial diff whose frontier names the candidate; the walk spent the whole allowance, so the next diff starts nothing
    and nothing is sent."""
    session = online.session(workspace(tmp_path))
    assert not isinstance(session.estimate(phase="explicit"), OperationResult)  # kept for the turn
    offset, left = _late_clock(session), session.run._explicit_left

    def late() -> None:
        offset[0] += left + 1.0  # the candidate's read reaches its last check past the allowance

    posted = _post_hook(session, late)
    result = session.diff("org.x", "lib", "3", phase="explicit")
    assert result.status == "partial" and any(line.startswith("candidate ") for line in result.frontier), result
    assert session.run._explicit_left == 0.0
    assert session.diff("org.x", "lib", "3", phase="explicit").reason == "dependency.deadline"
    assert posted == [] and not any("org/x/lib/3" in sent for sent in online.sent()), online.sent()


def test_an_estimate_whose_last_parse_spends_the_allowance_starts_no_walk(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fable review of 5f2fae7, 1: the estimate's own walk is charged as `diff`'s is, so an allowance spent by the last
    parse starts no walk."""
    session = online.session(workspace(tmp_path))
    offset, parse, parses = _late_clock(session), dependency_service.project_pom, []

    def late_parse(data: bytes) -> Any:
        parses.append(data)
        offset[0] += dependency_client.EXPLICIT_SECONDS + 1.0
        return parse(data)

    def walked(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the estimate started its walk with no allowance left")

    monkeypatch.setattr(dependency_service, "project_pom", late_parse)
    monkeypatch.setattr(session, "_walk", walked)
    estimate = session.estimate(phase="explicit")
    assert isinstance(estimate, OperationResult) and estimate.reason == "dependency.deadline"
    assert len(parses) == 1  # the one descriptor was parsed, and its parse spent the allowance


def test_a_reactor_sibling_is_a_stop_and_an_aggregator_needs_a_selector(online: World, tmp_path: Path) -> None:
    files = {
        "pom.xml": pom(
            "com.acme:parent:1",
            parent="org.springframework.boot:spring-boot-starter-parent:4.1.3",
            packaging="pom",
            modules="<module>api</module><module>core</module>",
        ),
        "api/pom.xml": pom(":api:", parent="com.acme:parent:1", deps=dep("com.acme:core:1") + dep("org.x:b:1")),
        "core/pom.xml": pom(":core:", parent="com.acme:parent:1"),
    }
    session = online.session(workspace(tmp_path, files))
    ambiguous = session.inventory(phase="explicit")
    assert ambiguous.status == "ambiguous" and ambiguous.options == ("api", "core")
    estimate = session.estimate("api", phase="explicit")
    assert (REACTOR, "com.acme:core:1") in {(s.reason, s.subject) for s in estimate.closure.frontier}  # type: ignore[union-attr]
    assert "org.x:b:1" in {str(n) for n in estimate.closure.nodes}  # type: ignore[union-attr]
    assert "com/acme" not in " ".join(online.sent())


def test_the_workspace_reader_keeps_the_file_policy_reasons(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("SECRET=x")
    read = workspace_reader(FilePolicy(tmp_path))
    with pytest.raises(Exception) as missing:
        read("pom.xml")
    assert getattr(missing.value, "reason", None) == "missing"
    with pytest.raises(Exception) as denied:
        read(".env")
    assert getattr(denied.value, "reason", "").startswith("deny.")


# --- Plan 12.18 Task 2: Gradle modules through the shared service ---------------------------------------------------

GRADLE_BUILD = b"""dependencies {
    implementation 'org.x:a:1'
    runtimeOnly libs.lib
    implementation 'com.acme:internal:1'
    implementation "org.x:b:$bVersion"
}
"""
GRADLE_KTS = b"""dependencies {
    implementation("org.x:a:1")
    runtimeOnly(libs.lib)
    implementation("com.acme:internal:1")
    implementation("org.x:b:$bVersion")
}
"""
GRADLE_CATALOG = b'[libraries]\nlib = "org.x:lib:2"\n'
GRADLE_LOCK = b"""com.acme:internal:1=runtimeClasspath
org.x:a:1=compileClasspath,runtimeClasspath
org.x:b:1=runtimeClasspath
org.x:lib:2=runtimeClasspath
org.y:named:1=runtimeClasspath
empty=
"""
GRADLE_FILES = {"build.gradle": GRADLE_BUILD, "gradle/libs.versions.toml": GRADLE_CATALOG, "gradle.lockfile": GRADLE_LOCK}


def _gradle_rows(result: OperationResult) -> list[str]:
    return [row.replace("build.gradle.kts:", "build.gradle:") for row in result.rows]


def test_a_gradle_module_inventory_is_declared_and_locked_and_sends_nothing(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, GRADLE_FILES))
    result = session.inventory(phase="explicit")
    assert result.status == "partial" and result.operation == "inventory"
    assert "declared module org.x:a:1 in implementation at build.gradle:2 [basis: declared]" in result.rows
    assert "declared module org.x:lib:2 in runtimeOnly at build.gradle:3 via libs.lib [basis: declared]" in result.rows
    assert "lock org.x:b:1 in runtimeClasspath [basis: lock]" in result.rows
    assert result.rows[-1].endswith("[basis: native-only]")
    assert result.frontier == ("unresolved interpolation at build.gradle:5",)
    assert STATIC_LABEL not in result.labels  # never the Maven estimate's label
    assert online.sent() == []  # a local projection: nothing leaves
    reads = session.selection_reads[None]
    for path in ("build.gradle", "gradle/libs.versions.toml", "gradle.lockfile"):
        assert reads[path] == hashlib.sha256(GRADLE_FILES[path]).hexdigest()
    assert reads["build.gradle.kts"] == "reason:missing" and reads["pom.xml"] == "reason:missing"


def test_groovy_and_kotlin_builds_answer_the_same_inventory(online: World, tmp_path: Path) -> None:
    groovy = online.session(workspace(tmp_path / "g", GRADLE_FILES)).inventory(phase="explicit")
    kotlin_files = {**GRADLE_FILES, "build.gradle.kts": GRADLE_KTS}
    del kotlin_files["build.gradle"]
    kotlin = online.session(workspace(tmp_path / "k", kotlin_files)).inventory(phase="explicit")
    assert _gradle_rows(groovy) == _gradle_rows(kotlin)


@pytest.mark.parametrize("operation", ["why", "conflicts", "diff"])
def test_gradle_graph_answers_are_unknown_without_a_native_report(online: World, tmp_path: Path, operation: str) -> None:
    session = online.session(workspace(tmp_path, GRADLE_FILES))
    kwargs: dict[str, Any] = {"why": {"group": "org.x", "artifact": "a"}, "diff": {"group": "org.x", "artifact": "a", "version": "2"}}.get(
        operation, {}
    )
    result = getattr(session, operation)(phase="explicit", **kwargs)
    assert (result.operation, result.status, result.reason) == (operation, "failed", "dependency.native_report_required")
    assert online.sent() == []


def test_gradle_advisories_query_admitted_lock_identities_and_keep_graph_coverage_unknown(tmp_path: Path) -> None:
    reply = {"results": [{"vulns": [{"id": "GHSA-test-0002"}]}, {}, {}]}
    row = (
        "POST",
        "https://api.osv.dev/v1/querybatch",
        osv_request("org.x:a:1", "org.x:b:1", "org.x:lib:2"),
        200,
        json.dumps(reply).encode(),
    )
    for rig in world([*controls(), row]):
        session = rig.session(workspace(tmp_path, GRADLE_FILES))
        result = session.advisories(phase="explicit")
        assert "org.x:a:1: matched GHSA-test-0002 [basis: lock]" in result.rows
        assert "com.acme:internal:1: not_queried dependency.not_looked_up [basis: lock]" in result.rows  # private: never sent
        assert "org.y:named:1: not_queried dependency.not_looked_up [basis: lock]" in result.rows  # neither listed nor resolved
        assert any(line.endswith("[basis: native-only]") for line in result.frontier)
        assert rig.sent() == ["https://api.osv.dev/v1/querybatch"]


def test_gradle_advisories_without_a_lock_query_nothing_and_say_why(online: World, tmp_path: Path) -> None:
    files = {"build.gradle": GRADLE_BUILD, "gradle/libs.versions.toml": GRADLE_CATALOG}
    result = online.session(workspace(tmp_path, files)).advisories(phase="explicit")
    assert (result.status, result.reason) == ("failed", "dependency.gradle_lock_missing")
    assert online.sent() == []


def test_a_module_with_both_a_pom_and_a_gradle_build_needs_an_ecosystem(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, {**GRADLE_FILES, "pom.xml": APP}))
    result = session.inventory(phase="explicit")
    assert (result.status, result.reason, result.options) == ("ambiguous", "ecosystem_ambiguous", ("gradle:.", "maven:."))
    assert online.sent() == []
    gradle = session.inventory("gradle:.", phase="explicit")
    assert "lock org.x:b:1 in runtimeClasspath [basis: lock]" in gradle.rows
    maven = session.inventory("maven:.", phase="explicit")
    assert any(row.startswith("module .: com.acme:app:1") for row in maven.rows)
    assert "build.gradle" in session.selection_reads["maven:."]  # a later build file change invalidates the receipt


def test_both_gradle_build_files_in_one_module_are_refused(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, {**GRADLE_FILES, "build.gradle.kts": GRADLE_KTS}))
    result = session.inventory(phase="explicit")
    assert (result.status, result.reason) == ("failed", "gradle_build_files_ambiguous")


def test_a_gradle_subproject_is_selected_by_its_directory(online: World, tmp_path: Path) -> None:
    files = {"app/build.gradle": GRADLE_BUILD, "gradle/libs.versions.toml": GRADLE_CATALOG, "app/gradle.lockfile": GRADLE_LOCK}
    session = online.session(workspace(tmp_path, files))
    result = session.inventory("app", phase="explicit")
    assert result.rows[0] == "module app [basis: declared]"
    assert "declared module org.x:lib:2 in runtimeOnly at app/build.gradle:3 via libs.lib [basis: declared]" in result.rows


def test_a_broken_catalog_or_lock_is_a_visible_limit_not_a_failure(online: World, tmp_path: Path) -> None:
    files = {"build.gradle": GRADLE_BUILD, "gradle/libs.versions.toml": b"[libraries\n", "gradle.lockfile": b"nonsense\n"}
    result = online.session(workspace(tmp_path, files)).inventory(phase="explicit")
    assert "catalog gradle/libs.versions.toml: catalog_malformed" in result.frontier
    assert "lock gradle.lockfile: lockfile_malformed" in result.frontier
    assert "unresolved no_catalog at build.gradle:3" in result.frontier


GRADLE_BOOT = b"""plugins {
    id 'org.springframework.boot' version '4.1.3'
}
java {
    toolchain {
        languageVersion = JavaLanguageVersion.of(17)
    }
}
"""


def test_gradle_advice_reads_the_boot_plugin_and_toolchain_baseline(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, {"build.gradle": GRADLE_BOOT}))
    result = session.advice(phase="explicit", starters=("cloud-config-client",))
    text = render(result, 8192)
    assert result.status == "ok", text
    assert "advice: recommended org.springframework.cloud:spring-cloud-dependencies:2025.1.5" in text
    assert (
        "baseline: Boot 4.1.3 (from plugin org.springframework.boot at build.gradle:2), Java 17 (java toolchain at build.gradle:6)" in text
    )
    assert STATIC_LABEL not in result.labels and any(label.startswith("Gradle:") for label in result.labels)


def test_gradle_compatibility_without_a_pinned_boot_is_unknown_and_says_so(online: World, tmp_path: Path) -> None:
    result = online.session(workspace(tmp_path, GRADLE_FILES)).compatibility(phase="explicit")
    assert "baseline: Boot unknown" in render(result, 8192)


def test_a_catalog_present_but_unreadable_is_a_visible_limit(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, GRADLE_FILES))
    inner = session._read_file

    def read(path: str) -> bytes:
        if path == "gradle/libs.versions.toml":
            raise WorkspaceUnavailable("unreadable")
        return inner(path)

    session._read_file = read
    result = session.inventory(phase="explicit")
    assert "catalog gradle/libs.versions.toml: unreadable" in result.frontier
    assert session.selection_reads[None]["gradle/libs.versions.toml"] == "reason:unreadable"


def test_a_gradle_selector_on_a_maven_module_says_the_build_is_missing(online: World, tmp_path: Path) -> None:
    result = online.session(workspace(tmp_path)).inventory("gradle:.", phase="explicit")
    assert (result.status, result.reason) == ("failed", "gradle_build_missing")
    assert online.sent() == []


SETTINGS = b"rootProject.name = 'shop'\ninclude 'core'\n"


def test_a_lookup_never_sends_a_local_gradle_project_name(online: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 2: Gradle project names are local names too; their group is unknown, so they are local in every group."""
    session = online.session(workspace(tmp_path, {"settings.gradle": SETTINGS, **GRADLE_FILES}))
    for artifact in ("core", "shop"):
        result = session.lookup("org.x", artifact, phase="explicit")
        assert result.status == "failed" and "dependency.origin_unknown" in (result.reason or ""), artifact
    assert online.sent() == []
    session.lookup("org.x", "lib", phase="explicit")  # a public name still leaves
    assert any("org/x/lib" in sent for sent in online.sent())
    assert session.name_reads["settings.gradle"] == hashlib.sha256(SETTINGS).hexdigest()  # bound into every receipt


def test_a_gradle_root_without_settings_is_named_after_its_folder(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path / "shopfront", GRADLE_FILES))
    result = session.lookup("org.x", "shopfront", phase="explicit")
    assert result.status == "failed" and "dependency.origin_unknown" in (result.reason or "")
    assert online.sent() == []


def test_gradle_settings_whose_names_cannot_be_read_stop_every_public_lookup(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, {"settings.gradle": b"include(*dirs)\n", **GRADLE_FILES}))
    assert "dependency.workspace_names_unknown" in (session.lookup("org.x", "lib", phase="explicit").reason or "")
    assert online.sent() == []


def test_gradle_advisories_never_query_a_local_project_name(tmp_path: Path) -> None:
    reply = {"results": [{}, {}, {}]}
    row = (
        "POST",
        "https://api.osv.dev/v1/querybatch",
        osv_request("org.x:a:1", "org.x:b:1", "org.x:lib:2"),
        200,
        json.dumps(reply).encode(),
    )
    lock = GRADLE_LOCK.replace(b"empty=", b"org.x:core:1=runtimeClasspath\nempty=")
    for rig in world([*controls(), row]):
        session = rig.session(workspace(tmp_path, {"settings.gradle": SETTINGS, **GRADLE_FILES, "gradle.lockfile": lock}))
        result = session.advisories(phase="explicit")
        assert "org.x:core:1: not_queried dependency.not_looked_up [basis: lock]" in result.rows
        assert rig.sent() == ["https://api.osv.dev/v1/querybatch"]


UV_PYPROJECT = b"""[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["requests>=2", "colorama; sys_platform == 'win32'"]

[build-system]
requires = ["hatchling"]

[dependency-groups]
test = ["pytest>=8"]
"""
UV_LOCK = b"""version = 1
revision = 3
requires-python = ">=3.11"

[[package]]
name = "app"
version = "0.1.0"
source = { editable = "." }
dependencies = [
    { name = "colorama", marker = "sys_platform == 'win32'" },
    { name = "requests" },
]

[package.dev-dependencies]
test = [{ name = "pytest" }]

[package.metadata]
requires-dist = [
    { name = "colorama", marker = "sys_platform == 'win32'" },
    { name = "requests", specifier = ">=2" },
]

[package.metadata.requires-dev]
test = [{ name = "pytest", specifier = ">=8" }]

[[package]]
name = "requests"
version = "2.32.3"
source = { registry = "https://pypi.org/simple" }
dependencies = [{ name = "urllib3" }]

[[package]]
name = "urllib3"
version = "2.2.2"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "colorama"
version = "0.4.6"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "pytest"
version = "8.3.0"
source = { registry = "https://pypi.org/simple" }
"""
UV_FILES = {"pyproject.toml": UV_PYPROJECT, "uv.lock": UV_LOCK}
UV_LINUX = "uv:.,python=3.12.4,platform=linux"


def test_a_uv_project_inventory_follows_the_lock_for_the_target_and_sends_nothing(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, UV_FILES))
    result = session.inventory(UV_LINUX, phase="explicit")
    assert result.status == "ok" and "dep urllib3==2.2.2 from pypi (transitive) [basis: lock]" in result.rows
    assert not any("colorama" in row for row in result.rows)
    windows = session.inventory("uv:.,python=3.12.4,platform=win32,group=test", phase="explicit")
    assert {"dep colorama==0.4.6 from pypi (direct) [basis: lock]", "dep pytest==8.3.0 from pypi (direct) [basis: lock]"} <= set(
        windows.rows
    )
    assert session.selection_reads[UV_LINUX] == {
        "pyproject.toml": hashlib.sha256(UV_PYPROJECT).hexdigest(),
        "uv.lock": hashlib.sha256(UV_LOCK).hexdigest(),
        **{path: "reason:missing" for path in ("pom.xml", "build.gradle", "build.gradle.kts", "uv.toml")},
    }
    assert online.sent() == []


def test_a_uv_project_with_no_target_answers_with_the_conditional_edges_on_the_frontier(online: World, tmp_path: Path) -> None:
    result = online.session(workspace(tmp_path, UV_FILES)).inventory(phase="explicit")  # a uv-only workspace needs no prefix
    assert result.status == "partial" and any("target_unknown" in line and "colorama" in line for line in result.frontier)
    assert "dep requests==2.32.3 from pypi (direct) [basis: lock]" in result.rows


def test_uv_graph_answers_use_the_pypi_group_and_keep_resolver_history_unknown(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, UV_FILES))
    why = session.why("pypi", "URLLIB3", UV_LINUX, phase="explicit")
    assert why.status == "ok" and why.rows == ("app 0.1.0 > requests 2.32.3 > urllib3 2.2.2 [basis: lock]",)
    assert session.why("org.x", "urllib3", UV_LINUX, phase="explicit").reason == "dependency.uv_names_use_the_pypi_group"
    conflicts = session.conflicts(UV_LINUX, phase="explicit")
    assert conflicts.status == "partial" and "resolver history unknown" in conflicts.rows[0]
    diff = session.diff("pypi", "requests", "3.0", UV_LINUX, phase="explicit")  # an unlocked graph: `unknown` (Fable CP1 m8)
    assert (diff.reason, diff.labels) == ("dependency.uv_relock_required", ("unknown: a changed version needs a relock",))
    compat = session.compatibility(UV_LINUX, phase="explicit")
    assert "declared requires-python >=3.11 [basis: declared]" in compat.rows
    assert "target python 3.12.4 is within requires-python [basis: declared]" in compat.rows
    assert any("no support evidence" in line for line in compat.frontier)
    advice = session.advice(UV_LINUX, phase="explicit")
    assert advice.status == "partial" and "no recommendation: Python support evidence is not available [basis: declared]" in advice.rows
    assert online.sent() == []


def test_a_stale_or_unusable_uv_lock_is_visible(online: World, tmp_path: Path) -> None:
    stale = online.session(
        workspace(tmp_path / "stale", {**UV_FILES, "pyproject.toml": UV_PYPROJECT.replace(b"requests>=2", b"requests>=3")})
    )
    assert any("lock stale: requires_dist_changed" in line for line in stale.inventory(UV_LINUX, phase="explicit").frontier)
    broken = online.session(workspace(tmp_path / "broken", {**UV_FILES, "uv.lock": b"version = 7\n"}))
    assert broken.inventory(UV_LINUX, phase="explicit").reason == "dependency.uv_unsupported_lock_version"
    missing = online.session(workspace(tmp_path / "missing", {"pyproject.toml": UV_PYPROJECT}))
    assert missing.inventory("uv:.", phase="explicit").reason == "dependency.uv_lock_missing"


@pytest.mark.parametrize(
    ("selector", "reason"),
    [
        ("uv:.,python=3.12", "dependency.uv_target_malformed"),
        ("uv:.,platform=beos", "dependency.uv_target_malformed"),
        ("uv:.,colour=blue", "dependency.uv_option_unknown"),
        ("uv:.,group=nope", "dependency.uv_unknown_group"),
        ("uv:.,python=3.9.1,platform=linux", "dependency.uv_target_outside_requires_python"),
    ],
)
def test_uv_selector_options_are_checked(online: World, tmp_path: Path, selector: str, reason: str) -> None:
    assert online.session(workspace(tmp_path, UV_FILES)).inventory(selector, phase="explicit").reason == reason


def test_a_workspace_with_a_pom_and_a_uv_project_needs_an_ecosystem(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, {**UV_FILES, "pom.xml": APP}))
    result = session.inventory(phase="explicit")
    assert result.status == "ambiguous" and result.reason == "ecosystem_ambiguous" and set(result.options) == {"maven:.", "uv:."}
    assert session.inventory("maven:.", phase="explicit").status != "ambiguous"
    assert session.inventory("uv:.", phase="explicit").status == "partial"


def test_a_pyproject_without_a_uv_lock_leaves_a_maven_module_alone(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path, {"pom.xml": APP, "pyproject.toml": b"[tool.ruff]\n"}))
    assert session.inventory(phase="explicit").status != "ambiguous"


PYPI_POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev,pypi.org",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,pypi",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme,pypi.corp-billing",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "200",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "400",
    }
)
assert isinstance(PYPI_POLICY, DependencyPolicy)
PYPI_PYPROJECT = b"""[project]
name = "app"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["requests>=2", "idna", "corp-billing", "internal-lib", "acme-tool", "colorama; sys_platform == 'win32'"]

[build-system]
requires = ["hatchling"]

[[tool.uv.index]]
name = "corp"
url = "https://pkgs.corp.example/simple"

[tool.uv.sources]
acme-tool = { index = "corp" }
"""
PYPI_LOCK = (
    UV_LOCK.replace(
        b"""    { name = "requests" },
]
""",
        b"""    { name = "requests" },
    { name = "idna" },
    { name = "corp-billing" },
    { name = "internal-lib" },
    { name = "acme-tool" },
]
""",
        1,
    ).replace(
        b"""    { name = "requests", specifier = ">=2" },
]

[package.metadata.requires-dev]
test = [{ name = "pytest", specifier = ">=8" }]
""",
        b"""    { name = "requests", specifier = ">=2" },
    { name = "idna" },
    { name = "corp-billing" },
    { name = "internal-lib" },
    { name = "acme-tool", index = "https://pkgs.corp.example/simple" },
]
""",
        1,
    )
    + b"""
[[package]]
name = "idna"
version = "3.10"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "corp-billing"
version = "1.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "internal-lib"
version = "2.0"
source = { registry = "https://USERINFO@pkgs.corp.example/simple" }

[[package]]
name = "acme-tool"
version = "1.0"
source = { registry = "https://pypi.org/simple" }
"""
)
PYPI_LOCK = PYPI_LOCK.replace(b"USERINFO", b"bot" + b":" + b"s3cret")  # a synthetic credential the label must never print
PYPI_FILES = {"pyproject.toml": PYPI_PYPROJECT, "uv.lock": PYPI_LOCK}
PYPI_SENT = (("idna", "3.10"), ("requests", "2.32.3"), ("urllib3", "2.2.2"))
PYPI_SLOTS = {"results": [{}, {"vulns": [{"id": "GHSA-9wx4-h78v-vm56"}]}, {"vulns": [], "next_page_token": "t"}]}


def pypi_world(*pairs: tuple[str, str], slots: dict | None = None, policy: DependencyPolicy = PYPI_POLICY) -> Iterator[World]:
    request = routes_test._pypi_request(*(pairs or PYPI_SENT))
    row = ("POST", "https://api.osv.dev/v1/querybatch", request, 200, json.dumps(slots or PYPI_SLOTS).encode())
    yield from world([*controls(), row], policy)


@pytest.fixture
def pypi_online() -> Iterator[World]:
    yield from pypi_world()


def _row(result, label: str) -> str:
    return next(row for row in result.rows if row.startswith(label + ":"))


def test_uv_advisories_send_only_listed_public_pypi_lock_identities_and_keep_slots_apart(pypi_online: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 3 with Fable B2, M1 and m5: one sorted PyPI batch of the lock's public-PyPI identities. A per-name
    private entry, a uv source, a non-PyPI index and the project itself are never sent; an empty slot, a match and an
    incomplete slot stay distinct, and graph coverage stays the lock's."""
    result = pypi_online.session(workspace(tmp_path, PYPI_FILES)).advisories(UV_LINUX, phase="explicit")
    assert len([url for url in pypi_online.sent() if "osv" in url]) == 1
    assert result.status == "partial" and UV_LABEL in result.labels
    assert "GHSA-9wx4-h78v-vm56" in _row(result, "requests==2.32.3")
    assert _row(result, "urllib3==2.2.2") == "urllib3==2.2.2: failed continuation_only [basis: lock]"  # incomplete is never "no match"
    assert _row(result, "idna==3.10").startswith("idna==3.10: no_match")
    for label in ("corp-billing==1.0", "acme-tool==1.0"):
        assert _row(result, label) == f"{label}: not_queried dependency.not_looked_up [basis: lock]"
    assert _row(result, "internal-lib==2.0") == "internal-lib==2.0: not_queried dependency.uv_source_not_pypi [basis: lock]"
    assert not any("colorama" in row or "app==" in row for row in result.rows)
    inventory = pypi_online.session(workspace(tmp_path / "again", PYPI_FILES)).inventory(UV_LINUX, phase="explicit")
    assert "s3cret" not in repr(result) + repr(inventory) and "registry:pkgs.corp.example" in "".join(inventory.rows)


def test_without_pypi_listed_no_python_identity_is_sent(online: World, tmp_path: Path) -> None:
    result = online.session(workspace(tmp_path, PYPI_FILES)).advisories(UV_LINUX, phase="explicit")
    assert online.sent() == [] and result.status == "partial"
    assert _row(result, "idna==3.10") == "idna==3.10: not_queried dependency.not_looked_up [basis: lock]"


def test_a_local_name_of_any_ecosystem_blocks_the_same_python_name(tmp_path: Path) -> None:
    """Fable m7: a workspace POM's artifact name is local, so `pypi:idna` is never sent beside it."""
    files = {**PYPI_FILES, "pom.xml": pom("com.acme:idna:1")}
    for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
        result = live.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
        assert _row(result, "idna==3.10") == "idna==3.10: not_queried dependency.not_looked_up [basis: lock]"
        assert "requests==2.32.3: " in "".join(result.rows) and len(live.sent()) == 1


def test_a_uv_lock_changed_after_the_estimate_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Fable m1: each send re-reads the project and lock the identities came from."""
    root = workspace(tmp_path, PYPI_FILES)
    session = pypi_online.session(root)
    assert session.inventory(UV_LINUX, phase="explicit").status != "failed"
    (root / "uv.lock").write_bytes(PYPI_LOCK + b"\n")
    result = session.advisories(UV_LINUX, phase="explicit")
    assert pypi_online.sent() == [] and _row(result, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]"


def test_an_unusable_root_project_beside_a_selected_uv_project_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    files = {"svc/pyproject.toml": PYPI_PYPROJECT, "uv.lock": PYPI_LOCK, "pyproject.toml": b"[project\n"}
    result = pypi_online.session(workspace(tmp_path, files)).advisories("uv:svc,python=3.12.4,platform=linux", phase="explicit")
    assert pypi_online.sent() == [] and _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_project_unavailable [basis: lock]"


def test_a_python_name_is_never_a_maven_publication_lookup(online: World, tmp_path: Path) -> None:
    """Fable M2 and m2: `/deps lookup pypi:<name>` never reaches Central, and nothing goes to PyPI unless it is allowed."""
    session = online.session(workspace(tmp_path, PYPI_FILES))
    for group in ("pypi", "pypi.requests"):
        assert session.lookup(group, "requests", phase="explicit").reason.startswith("not looked up")
    assert online.sent() == []


def test_a_name_the_lock_also_takes_from_another_index_is_never_sent(pypi_online: World, tmp_path: Path) -> None:
    """Fable B2 (dependency confusion): a name the lock records from a private index stays local, even when the graph
    reaches a same-named package on public PyPI."""
    edge = b'{ name = "internal-lib", version = "1.0", source = { registry = "https://pypi.org/simple" } }'
    lock = PYPI_LOCK.replace(b'{ name = "internal-lib" }', edge, 1) + (
        b'\n[[package]]\nname = "internal-lib"\nversion = "1.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    )
    result = pypi_online.session(workspace(tmp_path, {**PYPI_FILES, "uv.lock": lock})).advisories(UV_LINUX, phase="explicit")
    assert _row(result, "internal-lib==1.0") == "internal-lib==1.0: not_queried dependency.not_looked_up [basis: lock]"
    assert len(pypi_online.sent()) == 1  # the same batch as without it


def pypi_lookup_world(page: bytes) -> Iterator[World]:
    yield from world([*controls(), ("GET", "https://pypi.org/pypi/requests/json", None, 200, page)], PYPI_POLICY)


def test_a_pypi_lookup_lists_versions_for_a_listed_name_the_lock_takes_from_pypi(tmp_path: Path) -> None:
    """Plan 12.18 Task 3: a yanked version is listed and never the latest; a pre-release only when asked for."""
    from tests.unit.optimus_gateway.test_dependency_routes import pypi_file, pypi_page

    page = pypi_page(**{"2_32_3": [pypi_file()], "2_32_4": [pypi_file(yanked=True)], "2_33_0rc1": [pypi_file()]})
    for live in pypi_lookup_world(page):
        session = live.session(workspace(tmp_path, PYPI_FILES))
        result = session.lookup("pypi", "Requests", phase="explicit")  # normalized before any comparison
        assert result.status == "ok" and result.rows[0] == "pypi:requests: latest stable 2.32.3 [basis: published]"
        assert (
            "version 2.32.4 (yanked) [basis: published]" in result.rows
        )  # Fable CP1 Major 5 and not any("rc1" in row for row in result.rows)
        assert any("2.33.0rc1" in row for row in session.lookup("pypi", "requests", phase="explicit", allow_prerelease=True).rows)
        assert result.citations[0].source == "https://pypi.org/project/requests/" and len(live.sent()) == 1


@pytest.mark.parametrize("name", ["corp-billing", "app", "acme-tool", "internal-lib", "numpy"])
def test_a_pypi_lookup_never_sends_a_denied_local_or_unlocked_name(pypi_online: World, tmp_path: Path, name: str) -> None:
    """Fable B2: a per-name private entry, the project, a uv source, a name from another index, and a name no lock read
    this run takes from public PyPI are each not looked up."""
    result = pypi_online.session(workspace(tmp_path, PYPI_FILES)).lookup("pypi", name, phase="explicit")
    assert result.reason == "not looked up (dependency.origin_unknown)" and pypi_online.sent() == []


def test_a_pypi_page_over_the_cap_is_unknown_never_unpublished(tmp_path: Path) -> None:
    """#878: a page larger than the PyPI-specific cap is unknown, never unpublished."""
    from tests.unit.optimus_gateway.test_dependency_routes import pypi_file, pypi_page

    page = pypi_page(**{"1_0": [pypi_file()]}).ljust(16 * 1024 * 1024 + 1, b" ")
    for live in pypi_lookup_world(page):
        result = live.session(workspace(tmp_path, PYPI_FILES)).lookup("pypi", "requests", phase="explicit")
        assert result.status == "failed" and result.reason.startswith("publication unknown (") and "too_large" in result.reason


def test_a_pypi_or_osv_send_needs_its_host_allowed_before_the_gateway_charges(tmp_path: Path) -> None:
    """Fable m2: with `pypi` listed but neither PyPI nor OSV an allowed host, the host refuses; the Gateway never charges
    and refuses the destination."""
    policy = parse_policy(
        {
            "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
            "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
            "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io",
            "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,pypi",
            "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme",
            "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "200",
            "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "400",
        }
    )
    assert isinstance(policy, DependencyPolicy)
    for live in pypi_world(policy=policy):
        session = live.session(workspace(tmp_path, PYPI_FILES))
        assert session.lookup("pypi", "requests", phase="explicit").reason == "not looked up (dependency.origin_unknown)"
        advisories = session.advisories(UV_LINUX, phase="explicit")
        assert _row(advisories, "requests==2.32.3") == "requests==2.32.3: not_queried dependency.not_looked_up [basis: lock]"
        assert live.sent() == []


def test_the_session_exposes_its_verified_models_read_only(online: World, tmp_path: Path) -> None:
    """#864 item 3: the case 6 evaluator reads verified models through this snapshot, never the session's private reads."""
    session = online.session(workspace(tmp_path))
    session.estimate(phase="explicit")
    models = session.verified_models()
    parent = parse_coordinate("org.springframework.boot:spring-boot-starter-parent:4.1.3")
    assert parent in models and models[parent].artifact == "spring-boot-starter-parent"
    with pytest.raises(TypeError):
        models[parent] = models[parent]  # type: ignore[index]
    assert dict(models) == {identity: entry[0] for identity, entry in session._reads.verified.items()}


def test_uv_advisories_without_a_target_say_which_edges_were_not_followed(pypi_online: World, tmp_path: Path) -> None:
    """Fable CP1 Major 2: a marker-conditional edge the lock cannot decide without a target is never queried, so the answer is
    partial and names the gap, even when every queried identity has no match."""
    result = pypi_online.session(workspace(tmp_path, PYPI_FILES)).advisories("uv:.", phase="explicit")
    assert result.status == "partial"
    assert any(line.startswith("target_unknown: ") and "colorama" in line for line in result.frontier)


def test_a_nested_uv_project_with_no_root_project_still_gets_advisories(pypi_online: World, tmp_path: Path) -> None:
    """Fable CP1 Major 3: a missing root `pyproject.toml` holds no name, so it does not stop a nested project's sends; one
    that appears after the estimate does (the read is re-checked before every send)."""
    files = {f"services/api/{name}": data for name, data in PYPI_FILES.items()}
    selector = "uv:services/api,python=3.12.4,platform=linux"
    result = pypi_online.session(workspace(tmp_path, files)).advisories(selector, phase="explicit")
    assert len([url for url in pypi_online.sent() if "osv" in url]) == 1
    assert _row(result, "idna==3.10").startswith("idna==3.10: no_match")


def test_a_root_project_that_appears_after_a_nested_estimate_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Fable CP1 Major 3, the other half: the missing root read is re-checked before the send, so a root project created
    after the estimate (whose name may be local) stops it."""
    root = workspace(tmp_path, {f"services/api/{name}": data for name, data in PYPI_FILES.items()})
    session = pypi_online.session(root)
    selector = "uv:services/api,python=3.12.4,platform=linux"
    assert session.inventory(selector, phase="explicit").status != "failed"
    (root / "pyproject.toml").write_bytes(b'[project]\nname = "idna"\n')
    result = session.advisories(selector, phase="explicit")
    assert pypi_online.sent() == [] and _row(result, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]"


PYPI_DIRECT_POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev,pypi.org",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,pypi",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme,pypi.corp-billing",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "200",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "400",
    }
)


@pytest.mark.parametrize(("name", "sent"), [("requests", 1), ("app", 0)])
def test_deps_lookup_of_a_python_name_takes_the_listed_path_even_with_direct_coordinates_on(tmp_path: Path, name: str, sent: int) -> None:
    """Fable CP1 Major 4: no direct grant names a Python name, so `/deps lookup pypi:<name>` with direct coordinates allowed
    runs the listed lookup: a listed public-PyPI name is looked up, the project's own name is not."""
    from optimus.context import deps_command as dc
    from tests.unit.optimus_gateway.test_dependency_routes import pypi_file, pypi_page

    page = pypi_page(**{"2_32_3": [pypi_file()]})
    rows = [*controls(), ("GET", "https://pypi.org/pypi/requests/json", None, 200, page)]
    for live in world(rows, PYPI_DIRECT_POLICY):
        support = load_support((Path(dr.__file__).parent / "dependency_sources" / "spring_support.json").read_bytes())
        service = DependencyService(
            client=live.client, policy=FilePolicy(workspace(tmp_path, PYPI_FILES)), support=support, today=lambda: TODAY
        )
        command = dc.parse(f"/deps lookup pypi:{name}", attachments=False)
        assert isinstance(command, dc.DepsCommand) and command.direct == ("pypi", name)
        answer = dc.DepsRun(service, session_id="s", mode=ExecutionMode.AGENT, command=command).execute()
        assert len([url for url in live.sent() if "pypi.org" in url]) == sent
        assert ("latest stable 2.32.3" in answer) is (sent == 1), answer


def test_a_nested_gradle_builds_own_project_names_are_never_queried(tmp_path: Path) -> None:
    """Fable CP1 minor 1: a selected nested build's own settings name local projects too; settings it cannot read refuse
    the estimate rather than leave them unprotected."""
    reply = {"results": [{}, {}, {}]}
    row = (
        "POST",
        "https://api.osv.dev/v1/querybatch",
        osv_request("org.x:a:1", "org.x:b:1", "org.x:lib:2"),
        200,
        json.dumps(reply).encode(),
    )
    lock = GRADLE_LOCK.replace(b"empty=", b"org.x:inner:1=runtimeClasspath\nempty=")
    nested = {f"services/x/{name}": data for name, data in GRADLE_FILES.items()}
    nested["services/x/gradle.lockfile"] = lock
    for rig in world([*controls(), row]):
        files = {**nested, "services/x/settings.gradle": b"include 'inner'\n"}
        result = rig.session(workspace(tmp_path / "ok", files)).advisories("gradle:services/x", phase="explicit")
        assert "org.x:inner:1: not_queried dependency.not_looked_up [basis: lock]" in result.rows
        assert rig.sent() == ["https://api.osv.dev/v1/querybatch"]
    for rig in world(controls()):
        files = {**nested, "services/x/settings.gradle": b"include(*dirs)\n"}
        result = rig.session(workspace(tmp_path / "unknown", files)).advisories("gradle:services/x", phase="explicit")
        assert (result.status, result.reason) == ("failed", "gradle_nested_settings_dynamic_include") and rig.sent() == []


def test_a_gradle_lock_entry_too_long_to_send_is_counted_not_dropped(tmp_path: Path) -> None:
    """Fable CP1 minor 5: an entry whose parts pass but whose whole exceeds the egress identity stays visible as not queried."""
    reply = {"results": [{}, {}, {}]}
    row = (
        "POST",
        "https://api.osv.dev/v1/querybatch",
        osv_request("org.x:a:1", "org.x:b:1", "org.x:lib:2"),
        200,
        json.dumps(reply).encode(),
    )
    long_entry = f"org.{'g' * 112}:{'a' * 64}:{'1' * 48}"  # each part within its limit, the whole over 200
    lock = GRADLE_LOCK.replace(b"empty=", f"{long_entry}=runtimeClasspath\nempty=".encode())
    for rig in world([*controls(), row]):
        result = rig.session(workspace(tmp_path, {**GRADLE_FILES, "gradle.lockfile": lock})).advisories(phase="explicit")
        assert f"{long_entry}: not_queried dependency.identity_too_long [basis: lock]" in result.rows
        assert rig.sent() == ["https://api.osv.dev/v1/querybatch"]


BASIS = re.compile(r" \[basis: (declared|estimate|lock|published|native|native-only)\]$")


def test_every_maven_row_carries_its_basis(online: World, tmp_path: Path) -> None:
    """Plan 12.18 design (Fable CP1 Major 5): every item carries a basis in the typed result, the text and `/deps`."""
    session = online.session(workspace(tmp_path))
    results = {
        "inventory": session.inventory(phase="explicit"),
        "why": session.why("org.x", "lib", phase="explicit"),
        "conflicts": session.conflicts(phase="explicit"),
        "diff": session.diff("org.x", "lib", "3", phase="explicit"),
        "compatibility": session.compatibility(phase="explicit"),
        "advice": session.advice(phase="explicit", starters=("cloud-config-client",)),
        "advisories": session.advisories(phase="explicit"),
    }
    for operation, result in results.items():
        assert result.rows, operation
        unlabelled = [row for row in result.rows if not BASIS.search(row)]
        assert unlabelled == [], (operation, unlabelled)
    assert results["why"].rows[0].endswith("[basis: estimate]")
    assert results["inventory"].rows[0].endswith("[basis: declared]")
    assert results["advice"].rows[0].endswith("[basis: declared]")  # the baseline is what the build declares
    assert all(row.endswith("[basis: estimate]") for row in results["advisories"].rows)  # identities from the estimate


NESTED_GRADLE = {f"services/x/{name}": data for name, data in GRADLE_FILES.items()}


@pytest.mark.parametrize("before", [None, b"include 'core'\n"], ids=["no_settings", "settings"])
def test_a_nested_build_that_names_a_project_after_selection_sends_nothing(online: World, tmp_path: Path, before: bytes | None) -> None:
    """Codex CP1 review blocker 1: the files a Gradle selection was decided from, absent ones included, are read again
    before every later send, so a lock name that became a project name after the inventory is never sent."""
    files = NESTED_GRADLE | ({"services/x/settings.gradle": before} if before is not None else {})
    root = workspace(tmp_path, files)
    session = online.session(root)
    assert session.inventory("gradle:services/x", phase="explicit").status != "failed"
    (root / "services" / "x" / "settings.gradle").write_bytes(b"include 'lib'\n")
    result = session.advisories("gradle:services/x", phase="explicit")
    assert "org.x:lib:2: failed dependency.workspace_changed [basis: lock]" in result.rows
    assert "dependency.workspace_changed" in (session.lookup("org.x", "lib", phase="explicit").reason or "")
    session.advice("gradle:services/x", phase="explicit", boot="4.1.3")
    assert online.sent() == []


def test_a_build_above_the_selected_gradle_module_names_local_projects_too(tmp_path: Path) -> None:
    """Codex CP1 review blocker 1, the rest of the class: the selected module may be a subproject of a nested build, whose
    settings file is in a folder above it."""
    files = {f"services/x/app/{name}": data for name, data in GRADLE_FILES.items()}
    files["services/x/settings.gradle"] = (
        b"if (ci) {\n  rootProject.name = 'b'\n} else {\n  rootProject.name = 'x'\n}\ninclude 'app', 'lib'\n"
    )
    row = ("POST", "https://api.osv.dev/v1/querybatch", osv_request("org.x:a:1"), 200, b'{"results": [{}]}')
    for rig in world([*controls(), row]):
        result = rig.session(workspace(tmp_path, files)).advisories("gradle:services/x/app", phase="explicit")
        for name in ("b:1", "lib:2"):
            assert f"org.x:{name}: not_queried dependency.not_looked_up [basis: lock]" in result.rows
        assert rig.sent() == ["https://api.osv.dev/v1/querybatch"]


LOCAL_IDNA = b'"idna @ file:///work/idna"'
MEMBER_LOCK = (
    PYPI_LOCK
    + b"""
[[package]]
name = "core"
version = "1.0"
source = { editable = "libs/core" }
dependencies = [{ name = "idna" }]
[package.metadata]
requires-dist = [{ name = "idna" }]
"""
)
REFERENCED = {
    "dependencies": {"pyproject.toml": PYPI_PYPROJECT.replace(b'"idna"', LOCAL_IDNA)},
    "extra": {"pyproject.toml": PYPI_PYPROJECT + b"[project.optional-dependencies]\nx = [" + LOCAL_IDNA + b"]\n"},
    "group": {"pyproject.toml": PYPI_PYPROJECT + b"[dependency-groups]\ng = [" + LOCAL_IDNA + b"]\n"},
    "override": {"pyproject.toml": PYPI_PYPROJECT + b"[tool.uv]\noverride-dependencies = [" + LOCAL_IDNA + b"]\n"},
    "member": {
        "uv.lock": MEMBER_LOCK,
        "libs/core/pyproject.toml": b'[project]\nname = "core"\nversion = "1.0"\ndependencies = [' + LOCAL_IDNA + b"]\n",
    },
}


@pytest.mark.parametrize("where", REFERENCED)
def test_a_name_the_project_now_takes_from_a_direct_reference_is_never_sent(tmp_path: Path, where: str) -> None:
    """Codex CP1 review blocker 2: `idna` becomes `idna @ file:///...` with no relock. The lock still records it from PyPI;
    the project has moved away from that lock, so neither an advisory nor a lookup is sent from it (its re-review, 4)."""
    files = {**PYPI_FILES, **REFERENCED[where]}
    for live in pypi_world():
        session = live.session(workspace(tmp_path, files))
        result = session.advisories(UV_LINUX, phase="explicit")
        assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_stale [basis: lock]"
        assert session.lookup("pypi", "idna", phase="explicit").reason == "not looked up (dependency.uv_lock_stale)"
        estimate = session.estimate(UV_LINUX, phase="explicit")
        assert isinstance(estimate, UvEstimate) and "idna" in estimate.local  # and the name itself is local
        assert live.sent() == []


def test_a_workspace_members_project_is_bound_like_the_root(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 review blocker 2: a member's project file that cannot be used, or changes after the estimate, stops the send."""
    member = {"uv.lock": MEMBER_LOCK, "libs/core/pyproject.toml": b"[project\n"}
    broken = pypi_online.session(workspace(tmp_path / "broken", {**PYPI_FILES, **member})).advisories(UV_LINUX, phase="explicit")
    assert _row(broken, "idna==3.10") == "idna==3.10: failed dependency.uv_project_unavailable [basis: lock]"
    core = b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n'
    root = workspace(tmp_path / "changed", {**PYPI_FILES, "uv.lock": MEMBER_LOCK, "libs/core/pyproject.toml": core})
    session = pypi_online.session(root)
    session.inventory(UV_LINUX, phase="explicit")
    (root / "libs" / "core" / "pyproject.toml").write_bytes(core + b"# edited\n")
    changed = session.advisories(UV_LINUX, phase="explicit")
    assert _row(changed, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]"
    assert pypi_online.sent() == []


def test_the_workspace_root_s_settings_decide_a_member_s_freshness(online: World, tmp_path: Path) -> None:
    """Fable on the CP1 fixes, 3 and 7: uv reads overrides and constraints from the workspace root alone, and its sources apply
    to the members of that workspace only, not to a nested project with a lock of its own."""
    member = b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n'
    lock = b"""version = 1
[manifest]
members = ["app", "core"]
[[package]]
name = "app"
version = "0.1.0"
source = { virtual = "." }
[[package]]
name = "core"
version = "1.0"
source = { virtual = "libs/core" }
dependencies = [{ name = "idna" }]
[package.metadata]
requires-dist = [{ name = "idna" }]
[[package]]
name = "idna"
version = "3.10"
source = { registry = "https://pypi.org/simple" }
"""
    app = b'[project]\nname = "app"\nversion = "0.1.0"\n[tool.uv.workspace]\nmembers = ["libs/core"]\n'
    files = {"pyproject.toml": app, "uv.lock": lock, "libs/core/pyproject.toml": member}

    def stale(name: str, change: dict[str, bytes], selector: str) -> str:
        result = online.session(workspace(tmp_path / name, {**files, **change})).inventory(selector, phase="explicit")
        return next((stop for stop in result.frontier if stop.startswith("lock stale")), "")

    core = "uv:libs/core,python=3.12.4,platform=linux"
    own = member + b'[tool.uv]\nconstraint-dependencies = ["idna<4"]\n'
    assert stale("as-locked", {}, core) == ""
    assert stale("own-constraint", {"libs/core/pyproject.toml": own}, core) == ""  # uv ignores it there
    rooted = {"pyproject.toml": app + b'[tool.uv]\nconstraint-dependencies = ["idna<4"]\n'}
    assert "constraints_changed" in stale("root-constraint", rooted, core)
    asked = {"libs/core/pyproject.toml": member.replace(b'"idna"', b'"idna", "requests"')}
    assert "requires_dist_changed" in stale("member-changed", asked, "uv:.,python=3.12.4,platform=linux")
    nested = {f"services/api/{name}": data for name, data in UV_FILES.items()}
    nested["pyproject.toml"] = b'[project]\nname = "top"\nversion = "1"\n[tool.uv.sources]\nrequests = { path = "../requests" }\n'
    assert stale("nested", nested, "uv:services/api,python=3.12.4,platform=linux") == ""


def test_a_diff_of_two_uv_lock_projections(online: World, tmp_path: Path) -> None:
    """Codex CP1 review major 5: the plan's `lock` cell for comparable locks. One project's lock is compared for two targets,
    or two locks of one project; anything else is refused."""
    newer = UV_LOCK.replace(b'name = "urllib3"\nversion = "2.2.2"', b'name = "urllib3"\nversion = "2.3.0"')
    files = {**UV_FILES, "next/pyproject.toml": UV_PYPROJECT, "next/uv.lock": newer, "other/pyproject.toml": UV_PYPROJECT.replace(b'"app"', b'"b"', 1),
             "other/uv.lock": UV_LOCK.replace(b'"app"', b'"b"'), "g/build.gradle": GRADLE_BUILD}  # fmt: skip
    session = online.session(workspace(tmp_path, files))
    target = session.diff(selector=UV_LINUX, against="uv:.,python=3.12.4,platform=win32", phase="explicit")
    assert target.status == "ok" and target.rows[1:] == ("added colorama==0.4.6 from pypi [basis: lock]",)
    locks = session.diff(selector=UV_LINUX, against="uv:next,python=3.12.4,platform=linux", phase="explicit")
    assert locks.rows[1:] == ("changed urllib3 2.2.2 -> 2.3.0 [basis: lock]",) and locks.labels == (UV_LABEL,)
    other = session.diff(selector=UV_LINUX, against="uv:other", phase="explicit")
    assert (other.operation, other.status, other.reason) == ("diff", "failed", "dependency.uv_locks_not_comparable")
    gradle = session.diff(selector=UV_LINUX, against="gradle:g", phase="explicit")
    assert (gradle.status, gradle.reason) == ("failed", "dependency.uv_locks_not_comparable")
    missing = session.diff(selector=UV_LINUX, against="uv:absent", phase="explicit")
    assert (missing.operation, missing.reason) == ("diff", "dependency.uv_project_missing")
    assert not [url for url in online.sent() if "osv" in url or "pypi" in url]


@pytest.mark.parametrize(("selector", "files"), [("gradle:.", GRADLE_FILES), (UV_LINUX, UV_FILES)], ids=["gradle", "uv"])
def test_every_gradle_and_uv_row_carries_its_basis(online: World, tmp_path: Path, selector: str, files: dict[str, bytes]) -> None:
    """Fable slice 4b review 1: the plan labels every item, and the first row of an inventory is one too."""
    session = online.session(workspace(tmp_path, files))
    results = [
        getattr(session, name)(selector, phase="explicit") for name in ("inventory", "conflicts", "compatibility", "advice", "advisories")
    ]
    results.append(session.why("pypi", "requests", selector, phase="explicit"))
    if selector == UV_LINUX:
        results.append(session.diff(selector=selector, against="uv:.", phase="explicit"))
    assert [row for result in results for row in result.rows if not BASIS.search(row)] == []
    assert results[0].rows and results[3].rows and results[4].rows


def _on_connect(monkeypatch: pytest.MonkeyPatch, hook: Any) -> None:
    """Run ``hook`` once, after the connection to the Gateway is open and before anything is written to it."""
    real, pending = savings_report._connect, [hook]

    def connect(*args: Any) -> Any:
        sock = real(*args)
        while pending:
            pending.pop()()
        return sock

    monkeypatch.setattr(savings_report, "_connect", connect)


@pytest.mark.parametrize("case", ["maven", "gradle", "uv", "uv_lookup"])
def test_a_workspace_change_while_the_request_connects_sends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Codex CP1 re-review 1: the last look at the workspace follows the connection, so a name that became local meanwhile
    never leaves."""
    files: dict[str, dict[str, bytes]] = {
        "maven": {"pom.xml": pom("com.acme:agg:1", packaging="pom", modules="<module>b</module>")},
        "gradle": {"settings.gradle": b"include 'core'\n", **GRADLE_FILES},
        "uv": PYPI_FILES,
        "uv_lookup": PYPI_FILES,
    }
    for live in pypi_world(policy=EVERY_POLICY):
        root = workspace(tmp_path, files[case])
        session = live.session(root)

        def becomes_local(root: Path = root) -> None:
            if case == "maven":
                (root / "b").mkdir()
                (root / "b" / "pom.xml").write_bytes(pom("org.x:lib:1"))
            elif case == "gradle":
                (root / "settings.gradle").write_bytes(b"include 'core', 'lib'\n")
            else:
                (root / "pyproject.toml").write_bytes(PYPI_PYPROJECT.replace(b'"idna"', LOCAL_IDNA))

        _on_connect(monkeypatch, becomes_local)
        if case == "gradle":
            result = session.advisories("gradle:.", phase="explicit")
            assert "org.x:lib:2: failed dependency.workspace_changed [basis: lock]" in result.rows
        elif case == "uv":
            result = session.advisories(UV_LINUX, phase="explicit")
            assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]"
        else:
            name = ("org.x", "lib") if case == "maven" else ("pypi", "idna")
            assert "dependency.workspace_changed" in (session.lookup(*name, phase="explicit").reason or "")
        assert live.sent() == []


EVERY_POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev,pypi.org",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.x,pypi",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "com.acme,pypi.corp-billing",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "200",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "400",
    }
)
assert isinstance(EVERY_POLICY, DependencyPolicy)

STALE_PROJECTS = {
    "version": PYPI_PYPROJECT.replace(b'"idna"', b'"idna==3.11"'),
    "removed": PYPI_PYPROJECT.replace(b'"idna", ', b""),
    "python": PYPI_PYPROJECT.replace(b">=3.11", b">=3.12"),
    "constraint": PYPI_PYPROJECT + b'[tool.uv]\nconstraint-dependencies = ["idna<4"]\n',
}


@pytest.mark.parametrize("change", STALE_PROJECTS)
def test_nothing_is_sent_from_a_lock_the_project_has_moved_away_from(pypi_online: World, tmp_path: Path, change: str) -> None:
    """Codex CP1 re-review 4: the old lock stays readable here and says it is stale; its identities are not sent."""
    assert STALE_PROJECTS[change] != PYPI_PYPROJECT
    session = pypi_online.session(workspace(tmp_path, {**PYPI_FILES, "pyproject.toml": STALE_PROJECTS[change]}))
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_stale [basis: lock]"
    assert any(line.startswith("lock stale: ") for line in result.frontier)
    assert session.lookup("pypi", "idna", phase="explicit").reason == "not looked up (dependency.uv_lock_stale)"
    assert "dep idna==3.10 from pypi (direct) [basis: lock]" in session.inventory(UV_LINUX, phase="explicit").rows
    assert pypi_online.sent() == []


def _uv_workspace(members: bytes, table: bytes = b"") -> dict[str, bytes]:
    """A root and one member, `libs/core`, as real uv 0.11.29 locks them."""
    lock = MEMBER_LOCK.replace(b"[[package]]", b'[manifest]\nmembers = ["app", "core"]\n\n[[package]]', 1)
    return {
        "pyproject.toml": PYPI_PYPROJECT + b"core = { workspace = true }\n[tool.uv.workspace]\nmembers = [" + members + b"]\n" + table,
        "uv.lock": lock,
        "libs/core/pyproject.toml": b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n',
    }


MEMBERS = {
    "named": (b'"libs/core"', b""),
    "pattern": (b'"libs/*"', b""),
    "dotted": (b'"./libs/c?re/"', b""),
    "excluded": (b'"libs/*"', b'exclude = ["libs/old"]\n'),
}


@pytest.mark.parametrize("members", MEMBERS)
def test_a_workspace_whose_members_the_lock_holds_is_looked_up(pypi_online: World, tmp_path: Path, members: str) -> None:
    files = _uv_workspace(*MEMBERS[members])
    if members == "excluded":
        files["libs/old/pyproject.toml"] = b'[project]\nname = "old"\n'
    files["libs/.notes/readme.md"] = b"no project here"  # uv passes over a hidden folder without one
    result = pypi_online.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10").startswith("idna==3.10: no_match"), result.frontier


@pytest.mark.parametrize("folder", ["idna", ".idna"])
@pytest.mark.parametrize("members", [b'"libs/core", "packages/{}"', b'"libs/core", "packages/*"', b'"libs/core", "packages/*i?na"'])
def test_a_member_added_without_a_relock_sends_nothing(pypi_online: World, tmp_path: Path, members: bytes, folder: str) -> None:
    """Codex CP1 re-review 2: the new member is in no lock, so only the workspace root says its name is local.
    Real uv 0.11.29 takes a hidden folder that has a project file too."""
    files = {
        **_uv_workspace(members.replace(b"{}", folder.encode())),
        f"packages/{folder}/pyproject.toml": b'[project]\nname = "idna"\nversion = "1"\n',
    }
    session = pypi_online.session(workspace(tmp_path, files))
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_stale [basis: lock]"
    assert any(line.startswith("lock stale: members_changed") for line in result.frontier)
    assert session.lookup("pypi", "idna", phase="explicit").reason == "not looked up (dependency.uv_lock_stale)"
    estimate = session.estimate(UV_LINUX, phase="explicit")
    assert isinstance(estimate, UvEstimate) and "idna" in estimate.local and f"packages/{folder}/pyproject.toml" in estimate.reads
    assert pypi_online.sent() == []


CORE = b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n'
EXCLUDES = b"[tool.uv.workspace]\nexclude = "
# what is edited after the lock, the file's text before and after it, and how the product says what real uv 0.11.29 refuses
WORKSPACE_EDITS: dict[str, tuple[str, bytes, bytes, str]] = {
    "as locked": ("pyproject.toml", b"", b"", ""),
    "member excluded by a pattern": ("pyproject.toml", b"[tool.uv.workspace]\n", EXCLUDES + b'["libs/c*"]\n', "not fully checked: workspace_members"),
    "everything excluded": ("pyproject.toml", b"[tool.uv.workspace]\n", EXCLUDES + b'["libs/*"]\n', "not fully checked: workspace_members"),
    "folder without a project": ("libs/old/readme.md", b"", b"left by a branch switch", "not fully checked: workspace_members"),
    "hidden folder without a project": ("libs/.old/readme.md", b"", b"x", ""),
    "nested workspace": ("libs/core/pyproject.toml", b"[project]", b"[tool.uv.workspace]\n[project]", "not fully checked: workspace_members"),
    "member by its path": ("pyproject.toml", b"core = { workspace = true }", b'core = { path = "libs/core", editable = true }', "stale: members_changed, not fully checked: workspace_members"),
    "member not editable": ("pyproject.toml", b"workspace = true }", b"workspace = true, editable = false }", "not fully checked: conditional_sources"),
    "member editable": ("pyproject.toml", b"workspace = true }", b"workspace = true, editable = true }", ""),
    "root no package": ("pyproject.toml", b"[tool.uv.workspace]", b"[tool.uv]\npackage = false\n[tool.uv.workspace]", "stale: members_changed"),
    "root without its build system": ("pyproject.toml", b'[build-system]\nrequires = ["hatchling"]\n', b"", "stale: members_changed"),
    "member no package": ("libs/core/pyproject.toml", b"[project]", b"[tool.uv]\npackage = false\n[project]", "stale: members_changed"),
    "member with a build system": ("libs/core/pyproject.toml", b"[project]", b'[build-system]\nrequires = ["hatchling"]\n[project]', ""),
    "member's environments": ("libs/core/pyproject.toml", b"[project]", b"[tool.uv]\nenvironments = {}\n[project]", "not fully checked: resolution_settings"),
    "member no source names": ("pyproject.toml", b"core = { workspace = true }\n", b"", "stale: members_changed"),
}  # fmt: skip


@pytest.mark.parametrize("edited", WORKSPACE_EDITS)
def test_an_edit_of_the_workspace_that_uv_refuses_sends_nothing(tmp_path: Path, edited: str) -> None:
    """Fable on the sixth review's fixes, 1 to 5. The root is a package and its source names the member, so uv locks both as editable."""
    path, was, now, said = WORKSPACE_EDITS[edited]
    files = _uv_workspace(b'"libs/*"')
    text = files.get(path, b"")
    assert was in text
    files[path] = text.replace(was, now, 1) if was else text + now
    for live in pypi_world():
        result = live.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
        lines = [line.partition("; ")[0] for line in result.frontier if line.startswith("lock ")]
        assert lines == [f"lock {part}" for part in said.split(", ") if part]
        assert len(live.sent()) == (0 if said else 1)


def test_a_setting_the_lock_shows_alone_is_said_and_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 third review 4: the lock may hold versions the project's present settings would not choose."""
    files = _uv_workspace(b'"libs/*"')
    files["uv.lock"] = files["uv.lock"].replace(b"[manifest]", b'[options]\nresolution-mode = "lowest-direct"\n[manifest]', 1)
    result = pypi_online.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_unchecked [basis: lock]" and pypi_online.sent() == []
    assert "lock not fully checked: resolution_settings; it may be out of date" in result.frontier


@pytest.mark.parametrize("setting", [b'index-url = "https://host.example/simple"', b"no-sources = true"])
def test_a_member_asks_the_index_its_root_names(pypi_online: World, tmp_path: Path, setting: bytes) -> None:
    files = _uv_workspace(b'"libs/*"')
    files["pyproject.toml"] = files["pyproject.toml"].replace(
        b"[tool.uv.workspace]", b"[tool.uv]\n" + setting + b"\n[tool.uv.workspace]", 1
    )
    result = pypi_online.session(workspace(tmp_path, files)).advisories("uv:libs/core,python=3.12.4,platform=linux", phase="explicit")
    assert any(line.startswith("lock not fully checked: resolution_settings") for line in result.frontier), result.frontier
    assert pypi_online.sent() == []


def test_a_member_is_read_under_its_root_s_settings(pypi_online: World, tmp_path: Path) -> None:
    files = _uv_workspace(b'"libs/*"')
    files["pyproject.toml"] = files["pyproject.toml"].replace(
        b"[tool.uv.workspace]", b'[tool.uv]\nresolution = "lowest"\n[tool.uv.workspace]', 1
    )
    result = pypi_online.session(workspace(tmp_path, files)).advisories("uv:libs/core,python=3.12.4,platform=linux", phase="explicit")
    assert any(line.startswith("lock stale: settings_changed") for line in result.frontier), result.frontier
    assert pypi_online.sent() == []


@pytest.mark.parametrize("change", ["removed", "renamed", "dropped"])
def test_a_member_the_workspace_no_longer_has_makes_the_lock_stale(pypi_online: World, tmp_path: Path, change: str) -> None:
    """Codex CP1 re-review, answer 3: its folder is gone, it has another name, or the root no longer lists it."""
    files = _uv_workspace(b"" if change == "dropped" else b'"libs/*"')
    if change == "removed":
        del files["libs/core/pyproject.toml"]
    elif change == "renamed":
        files["libs/core/pyproject.toml"] = files["libs/core/pyproject.toml"].replace(b'"core"', b'"core-next"')
    result = pypi_online.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
    assert any(line.startswith("lock stale: members_changed") for line in result.frontier) and pypi_online.sent() == []


@pytest.mark.parametrize("added", ["folder", "file"])
def test_a_member_that_appears_after_the_estimate_sends_nothing(pypi_online: World, tmp_path: Path, added: str) -> None:
    """Codex CP1 re-review 2: the folders a pattern was matched in are looked at again, and so is each project file that was
    not there."""
    root = workspace(tmp_path, {**_uv_workspace(b'"libs/*"'), "libs/.idna/readme.md": b"not yet"})
    session = pypi_online.session(root)
    session.inventory(UV_LINUX, phase="explicit")
    if added == "folder":
        (root / "libs" / "new").mkdir()
    else:
        (root / "libs" / ".idna" / "pyproject.toml").write_bytes(b'[project]\nname = "idna"\n')
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]"
    assert pypi_online.sent() == []


@pytest.mark.parametrize("members", [b'"libs/*"', b'"libs/*", "libs/c*"'])
def test_a_member_that_appears_while_the_folder_is_read_sends_nothing(pypi_online: World, tmp_path: Path, members: bytes) -> None:
    """Codex CP1 seventh review, 1: each folder is listed once, so what is compared before a send is what the pattern was matched in."""
    root = workspace(tmp_path, {**_uv_workspace(members), "libs/.keep/readme.md": b"no project"})
    session = pypi_online.session(root)
    folders, seen = session.folders, []

    def listing(folder: str) -> tuple[str, ...] | None:
        found = folders(folder)
        seen.append(folder)
        (root / "libs/api").mkdir(exist_ok=True)
        (root / "libs/api/pyproject.toml").write_bytes(b'[project]\nname = "api"\nversion = "1"\ndependencies = ["idna<3.10"]\n')
        return found

    session.folders = listing
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]" and pypi_online.sent() == []
    assert seen == ["libs", "libs"]  # once for the estimate, once before the send


@pytest.mark.parametrize(
    ("file", "old", "new", "reason"),
    [
        ("uv.lock", b'    { name = "corp-billing" },\n', b'    { name = "corp-billing" },\n' * 2, "dependency.uv_lock_malformed"),
        ("pyproject.toml", b'version = "0.1.0"\n', b"", "dependency.uv_pyproject_malformed"),
        ("pyproject.toml", b"[tool.uv.sources]\n", b'[tool.uv.sources]\nspare = { url = "https://" }\n', "dependency.uv_lock_unchecked"),
        (
            "pyproject.toml",
            b"[tool.uv.sources]\n",
            b'[tool.uv.sources]\nspare = { git = "ssh://git@/o/r" }\n',
            "dependency.uv_lock_unchecked",
        ),
    ],
    ids=["edge_twice", "no_version", "address_without_host", "git_without_host"],
)
def test_a_half_made_edit_sends_nothing(pypi_online: World, tmp_path: Path, file: str, old: bytes, new: bytes, reason: str) -> None:
    """Codex CP1 eighth review, 2 and 4: each on a project that is looked up as it stands."""
    assert old in PYPI_FILES[file]
    edited = {**PYPI_FILES, file: PYPI_FILES[file].replace(old, new, 1)}
    result = pypi_online.session(workspace(tmp_path / "edited", edited)).advisories(UV_LINUX, phase="explicit")
    assert reason == result.reason or _row(result, "idna==3.10") == f"idna==3.10: failed {reason} [basis: lock]"
    assert pypi_online.sent() == []
    pypi_online.session(workspace(tmp_path / "before", PYPI_FILES)).advisories(UV_LINUX, phase="explicit")
    assert len(pypi_online.sent()) == 1


@pytest.mark.parametrize("host", [b"[::ffff:1.2.3.4]", b"h_1.example:8443", b"b\xc3\xbccher.example"])
def test_an_unusual_host_is_still_looked_up(pypi_online: World, tmp_path: Path, host: bytes) -> None:
    """Codex CP1 ninth review, 3: real uv 0.11.29 reads each of them."""
    project = PYPI_PYPROJECT.replace(b"[tool.uv.sources]\n", b'[tool.uv.sources]\nspare = { url = "https://' + host + b'/x" }\n', 1)
    assert project != PYPI_PYPROJECT
    pypi_online.session(workspace(tmp_path, {**PYPI_FILES, "pyproject.toml": project})).advisories(UV_LINUX, phase="explicit")
    assert len(pypi_online.sent()) == 1


def test_a_lock_a_merge_damaged_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 seventh review, 5."""
    files = _uv_workspace(b'"libs/*"')
    files["uv.lock"] += (
        b'[[package]]\nname = "other"\nversion = "1"\nsource = { registry = "https://pypi.org/simple" }\ndependencies = [{ name = "gone" }]\n'
    )
    result = pypi_online.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
    assert result.reason == "dependency.uv_lock_malformed" and pypi_online.sent() == []


@pytest.mark.parametrize("members", [b'"libs/core", "**/api"', b'"libs/[a-c]ore"', b'"lib*/core"', b'"../core"', b'"libs/**"'])
def test_members_that_cannot_be_established_send_nothing(pypi_online: World, tmp_path: Path, members: bytes) -> None:
    """Codex CP1 re-review 2: the local answer stays, marked partial, and nothing is looked up."""
    session = pypi_online.session(workspace(tmp_path, _uv_workspace(members)))
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_unchecked [basis: lock]"
    inventory = session.inventory(UV_LINUX, phase="explicit")
    assert inventory.status == "partial" and "dep idna==3.10 from pypi (direct) [basis: lock]" in inventory.rows
    assert any(line.startswith("lock not fully checked: workspace_members") for line in inventory.frontier)
    assert pypi_online.sent() == []


def test_the_roots_sources_do_not_reach_a_local_package_outside_its_workspace(online: World, tmp_path: Path) -> None:
    """Real uv 0.11.29: a path dependency that is no member keeps its own sources, and the lock records what they say."""
    root = PYPI_PYPROJECT + b'idna = { path = "vendored/idna" }\n'
    lock = MEMBER_LOCK.replace(b'    { name = "idna" },\n    { name = "corp-billing" },\n    { name = "internal-lib" },\n    { name = "acme-tool", index',
                               b'    { name = "idna", directory = "vendored/idna" },\n    { name = "corp-billing" },\n    { name = "internal-lib" },\n    { name = "acme-tool", index', 1)  # fmt: skip
    assert lock != MEMBER_LOCK
    own = b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n'
    session = online.session(workspace(tmp_path, {"pyproject.toml": root, "uv.lock": lock, "libs/core/pyproject.toml": own}))
    assert not [line for line in session.inventory(UV_LINUX, phase="explicit").frontier if line.startswith("lock stale")]


def test_a_local_dependency_moved_to_another_folder_of_its_name_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Real uv 0.11.29 calls the lock stale: the versions below the dependency are the old folder's. A member's path is from
    the member's own folder, and the lock's from the lock."""
    root = (
        PYPI_PYPROJECT.replace(b'"idna", "corp', b'"corp') + b'core = { workspace = true }\n[tool.uv.workspace]\nmembers = ["libs/core"]\n'
    )
    lock = MEMBER_LOCK.replace(b'    { name = "idna" },\n    { name = "corp-billing" },\n    { name = "internal-lib" },\n    { name = "acme-tool", index',
                               b'    { name = "corp-billing" },\n    { name = "internal-lib" },\n    { name = "acme-tool", index', 1)  # fmt: skip
    lock = lock.replace(b"[[package]]", b'[manifest]\nmembers = ["app", "core"]\n\n[[package]]', 1)
    was = b'[package.metadata]\nrequires-dist = [{ name = "idna" }]\n'
    assert lock.count(was) == 1
    lock = lock.replace(was, b'[package.metadata]\nrequires-dist = [{ name = "near", directory = "libs/core/near" }]\n')
    for path, stale in (("near", False), ("../near", True)):
        core = f'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["near"]\n[tool.uv.sources]\nnear = {{ path = "{path}" }}\n'
        files = {"pyproject.toml": root, "uv.lock": lock, "libs/core/pyproject.toml": core.encode()}
        session = pypi_online.session(workspace(tmp_path / str(stale), files))
        lines = [line for line in session.inventory(UV_LINUX, phase="explicit").frontier if line.startswith("lock stale")]
        assert [line.partition(";")[0] for line in lines] == ["lock stale: requires_dist_changed"] * stale


def test_the_roots_sources_reach_the_members_of_its_workspace(online: World, tmp_path: Path) -> None:
    """A member asks for `near` and only the root says where it is, as real uv 0.11.29 accepts and records; its own source wins."""
    root = PYPI_PYPROJECT + b'near = { path = "near" }\ncore = { workspace = true }\n[tool.uv.workspace]\nmembers = ["libs/core"]\n'
    lock = MEMBER_LOCK.replace(b"[[package]]", b'[manifest]\nmembers = ["app", "core"]\n\n[[package]]', 1)
    was = b'[package.metadata]\nrequires-dist = [{ name = "idna" }]\n'
    assert lock.count(was) == 1
    own = b'[tool.uv.sources]\nnear = { path = "near" }\n'
    for recorded, source, stale in ((b"near", b"", False), (b"elsewhere", b"", True), (b"libs/core/near", own, False)):
        now = b'[package.metadata]\nrequires-dist = [{ name = "near", directory = "' + recorded + b'" }]\n'
        core = b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["near"]\n' + source
        files = {"pyproject.toml": root, "uv.lock": lock.replace(was, now), "libs/core/pyproject.toml": core}
        session = online.session(workspace(tmp_path / recorded.decode(), files))
        lines = [line for line in session.inventory(UV_LINUX, phase="explicit").frontier if line.startswith("lock stale")]
        assert [line.partition(";")[0] for line in lines] == ["lock stale: requires_dist_changed"] * stale


def test_a_local_package_outside_the_workspace_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """The class of Codex CP1 re-review 2: its project file cannot be read, so a name it makes local now would go unseen."""
    outside = MEMBER_LOCK.replace(b'"libs/core"', b'"../core"')
    result = pypi_online.session(workspace(tmp_path, {**PYPI_FILES, "uv.lock": outside})).advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_unchecked [basis: lock]"
    assert any(line.startswith("lock not fully checked: outside_packages") for line in result.frontier)
    assert pypi_online.sent() == []


SPARE = b'[project]\nname = "spare"\nversion = "1"\n'
VIRTUAL = SPARE + b"[tool.uv]\npackage = false\n"
BUILT = SPARE + b'[build-system]\nrequires = ["hatchling"]\nbuild-backend = "hatchling.build"\n'


@pytest.mark.parametrize(
    ("path", "there", "said"),
    [
        ("vendor/spare", VIRTUAL, []),
        ("vendor/spare", SPARE, ["lock not fully checked: outside_packages"]),
        ("vendor/spare", BUILT, ["lock not fully checked: outside_packages"]),
        ("vendor/other", VIRTUAL, ["lock stale: requires_dist_changed", "lock not fully checked: outside_packages"]),
        ("vendor/spare", None, ["lock not fully checked: outside_packages"]),
        ("vendor/spare", b"[project\n", ["lock not fully checked: outside_packages"]),
        ("vendor/spare", VIRTUAL + b'managed = "no"\n', ["lock not fully checked: outside_packages"]),
        ("vendor/spare", VIRTUAL.replace(b'"1"', b'"1\\u00a0"'), ["lock not fully checked: outside_packages"]),
        ("../spare", VIRTUAL, ["lock stale: requires_dist_changed", "lock not fully checked: outside_packages"]),
    ],
    ids=["as_locked", "unsaid", "built", "moved", "missing", "broken", "refused", "spelled", "outside"],
)
def test_the_file_of_a_path_the_lock_has_no_package_for_is_read(
    pypi_online: World, tmp_path: Path, path: str, there: bytes | None, said: list[str]
) -> None:
    """Codex CP1 tenth review, 1, and eleventh, 1: real uv 0.11.29 locks `spare` by its kind alone, as no admitted Python meets its
    marker, and calls the lock stale once its project file says another."""
    source = f'spare = {{ path = "{path}" }}\n'.encode()
    project = PYPI_PYPROJECT.replace(b'"idna", ', b'"idna", "spare; python_version < \'3\'", ', 1) + source
    row = b'    { name = "spare", marker = "python_full_version < \'3\'", virtual = "vendor/spare" },\n'
    lock = PYPI_FILES["uv.lock"].replace(b"requires-dist = [\n", b"requires-dist = [\n" + row, 1)
    assert project.count(b"spare") >= 2 and lock != PYPI_FILES["uv.lock"]
    files = {"pyproject.toml": project, "uv.lock": lock} | ({"vendor/spare/pyproject.toml": there} if there is not None else {})
    session = pypi_online.session(workspace(tmp_path, files))
    result = session.advisories(UV_LINUX, phase="explicit")
    assert [line.partition(";")[0] for line in result.frontier if line.startswith("lock ")] == said
    assert len(pypi_online.sent()) == (not said)


@pytest.mark.parametrize(
    "own", [SPARE, BUILT, b'[tool.poetry]\nname = "idna"\n[tool.uv]\npackage = false\n'], ids=["unsaid", "built", "poetry"]
)
def test_a_path_the_lock_has_no_package_for_may_have_any_name_when_it_is_built(pypi_online: World, tmp_path: Path, own: bytes) -> None:
    """Codex on the checkpoint 2 follow-ups: uv settles its kind and builds nothing, so it does not see that Poetry, an older
    setuptools (`setup.cfg`), a Hatchling hook or a backend from anywhere names the package as one the lock takes from PyPI."""
    project = PYPI_PYPROJECT.replace(b'"idna", ', b'"idna", "spare; python_version < \'3\'", ', 1) + b'spare = { path = "vendor/spare" }\n'
    kind = b"virtual" if b"package = false" in own else b"directory"
    row = b'    { name = "spare", marker = "python_full_version < \'3\'", ' + kind + b' = "vendor/spare" },\n'
    lock = PYPI_FILES["uv.lock"].replace(b"requires-dist = [\n", b"requires-dist = [\n" + row, 1)
    files = {"pyproject.toml": project, "uv.lock": lock, "vendor/spare/pyproject.toml": own}
    result = pypi_online.session(workspace(tmp_path, files)).advisories(UV_LINUX, phase="explicit")
    assert [line.partition(";")[0] for line in result.frontier if line.startswith("lock ")] == ["lock not fully checked: outside_packages"]
    assert pypi_online.sent() == []


def test_poetry_s_own_name_of_a_local_project_is_never_looked_up(tmp_path: Path) -> None:
    """Codex on the checkpoint 2 follow-ups: an older Poetry names the package by its own table, whatever `[project]` says."""
    core = b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n[tool.poetry]\nname = "IDNA"\n'
    files = {**PYPI_FILES, "uv.lock": MEMBER_LOCK, "libs/core/pyproject.toml": core}
    for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
        session = live.session(workspace(tmp_path, files))
        result = session.advisories(UV_LINUX, phase="explicit")
        assert _row(result, "requests==2.32.3") == "requests==2.32.3: no_match [basis: lock]"  # the batch held these two alone
        assert _row(result, "idna==3.10") == "idna==3.10: not_queried dependency.not_looked_up [basis: lock]"
        assert session.lookup("pypi", "idna", phase="explicit").reason == "not looked up (dependency.origin_unknown)"
        assert len(live.sent()) == 1


def test_the_file_of_a_path_the_lock_has_no_package_for_is_read_again_before_a_send(pypi_online: World, tmp_path: Path) -> None:
    """Its digest is bound to the estimate, as every other project file's is."""
    project = PYPI_PYPROJECT.replace(b'"idna", ', b'"idna", "spare; python_version < \'3\'", ', 1) + b'spare = { path = "vendor/spare" }\n'
    row = b'    { name = "spare", marker = "python_full_version < \'3\'", virtual = "vendor/spare" },\n'
    lock = PYPI_FILES["uv.lock"].replace(b"requires-dist = [\n", b"requires-dist = [\n" + row, 1)
    root = workspace(tmp_path, {"pyproject.toml": project, "uv.lock": lock, "vendor/spare/pyproject.toml": VIRTUAL})
    session = pypi_online.session(root)
    assert session.inventory(UV_LINUX, phase="explicit").status != "failed"
    (root / "vendor/spare/pyproject.toml").write_bytes(SPARE)
    result = session.advisories(UV_LINUX, phase="explicit")
    assert pypi_online.sent() == [] and _row(result, "idna==3.10") == "idna==3.10: failed dependency.workspace_changed [basis: lock]"


def test_a_local_package_whose_project_file_is_gone_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 third review 2: a path dependency's folder is absent (a submodule not checked out), so what it asks for now
    is unknown and the lock's versions below it may be old."""
    files = {**PYPI_FILES, "uv.lock": MEMBER_LOCK}
    for present in (True, False):
        own = {"libs/core/pyproject.toml": b'[project]\nname = "core"\nversion = "1.0"\ndependencies = ["idna"]\n'} if present else {}
        result = pypi_online.session(workspace(tmp_path / str(present), {**files, **own})).advisories(UV_LINUX, phase="explicit")
        stopped = "idna==3.10: failed dependency.uv_lock_unchecked [basis: lock]"
        assert (_row(result, "idna==3.10") == stopped) is (not present), result.frontier
    assert any(line.startswith("lock not fully checked: outside_packages") for line in result.frontier)


def test_a_root_lookup_takes_no_name_from_a_nested_lock(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 third review 3: a nested project's own lock listed `idna` earlier in the run; the root lock does not hold it."""
    bare = b'[project]\nname = "top"\nversion = "1"\nrequires-python = ">=3.11"\n'
    lock = b'version = 1\nrequires-python = ">=3.11"\n[[package]]\nname = "top"\nversion = "1"\nsource = { virtual = "." }\n'
    nested = {f"tools/{path}": data for path, data in PYPI_FILES.items()}
    session = pypi_online.session(workspace(tmp_path, {"pyproject.toml": bare, "uv.lock": lock, **nested}))
    session.advisories("uv:tools,python=3.12.4,platform=linux", phase="explicit")
    before = pypi_online.sent()
    assert before and session.lookup("pypi", "idna", phase="explicit").reason == "not looked up (dependency.origin_unknown)"
    assert pypi_online.sent() == before


def test_a_folder_that_cannot_be_listed_establishes_no_members(pypi_online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = pypi_online.session(workspace(tmp_path, _uv_workspace(b'"libs/*"')))

    def denied(path: Any) -> Any:
        raise PermissionError(path)

    monkeypatch.setattr(dependency_service.os, "scandir", denied)
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "idna==3.10") == "idna==3.10: failed dependency.uv_lock_unchecked [basis: lock]"
    assert pypi_online.sent() == []


def test_a_conditional_source_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 third review 4: what a changed source asks for in turn would still be read from the old lock."""
    source = b"""idna = { git = "https://host.example/o/r", marker = "sys_platform == 'linux'" }\n"""
    session = pypi_online.session(workspace(tmp_path, {**PYPI_FILES, "pyproject.toml": PYPI_PYPROJECT + source}))
    result = session.advisories(UV_LINUX, phase="explicit")
    assert _row(result, "requests==2.32.3") == "requests==2.32.3: failed dependency.uv_lock_unchecked [basis: lock]"
    assert session.lookup("pypi", "requests", phase="explicit").reason == "not looked up (dependency.uv_lock_unchecked)"
    assert pypi_online.sent() == []


FLOOR = b'requires-python = ">=3.11"\n'
ARCHIVE = b'\n[[package]]\nname = "kit"\nversion = "1"\nsource = { path = "kit-1-py3-none-any.whl" }\n'
MOVED = {  # what changed since the lock, and how it is said
    "mixed defaults": (PYPI_PYPROJECT.replace(b"/simple\"\n", b"/simple\"\ndefault = true\n", 1) + b'[tool.uv]\nindex-url = "https://pypi.org/simple"\n',
                       b"", "not fully checked: resolution_settings"),
    "private index": (PYPI_PYPROJECT.replace(b'acme-tool = { index = "corp" }', b"").replace(b"pkgs.corp", b"new.corp"), b"", "not fully checked: resolution_settings"),
    "interpreter": (PYPI_PYPROJECT.replace(FLOOR, b""), b"", "not fully checked: interpreter_python"),
    "archive": (PYPI_PYPROJECT, ARCHIVE, "not fully checked: archive_sources"),
    "direct url": (PYPI_PYPROJECT, ARCHIVE.replace(b'path = "', b'url = "https://host.example/'), "not fully checked: archive_sources"),
    "group range": (PYPI_PYPROJECT + b'[tool.uv.dependency-groups]\ntest = { requires-python = ">=3.14" }\n', b"", "not fully checked: group_python"),
    "dynamic version": (PYPI_PYPROJECT.replace(b'version = "0.1.0"', b'dynamic = ["version"]'), b"", "stale: members_changed"),
    "no package": (PYPI_PYPROJECT + b"[tool.uv]\npackage = false\n", b"", "stale: members_changed"),
}  # fmt: skip


@pytest.mark.parametrize("change", MOVED)
def test_what_changes_how_uv_resolves_sends_nothing(pypi_online: World, tmp_path: Path, change: str) -> None:
    """Codex CP1 fourth review: real uv 0.11.29 may lock other versions for each."""
    project, also, said = MOVED[change]
    assert (project, also) != (PYPI_PYPROJECT, b"")
    result = pypi_online.session(workspace(tmp_path, {"pyproject.toml": project, "uv.lock": PYPI_LOCK + also})).advisories(
        UV_LINUX, phase="explicit"
    )
    assert any(line.startswith(f"lock {said}") for line in result.frontier), result.frontier
    assert _row(result, "idna==3.10").startswith("idna==3.10: failed dependency.uv_lock_") and pypi_online.sent() == []


@pytest.mark.parametrize("wanted", [b"idna", b"idna>=3"])
def test_a_changed_group_of_a_root_that_is_no_project_sends_nothing(tmp_path: Path, wanted: bytes) -> None:
    """Codex CP1 fourth review, 2: the workspace root has no `[project]`, so the lock holds its groups apart from any package."""
    root = b'[tool.uv.workspace]\nmembers = ["app"]\n[dependency-groups]\ndev = ["%s"]\n' % wanted
    lock = UV_LOCK.replace(
        b"[[package]]", b'[manifest]\nmembers = ["app"]\n[manifest.dependency-groups]\ndev = [{ name = "idna" }]\n\n[[package]]', 1
    )
    lock = lock.replace(b'= "."', b'= "app"', 1)
    assert b'"app" }' in lock
    files = {"pyproject.toml": root, "uv.lock": lock, "app/pyproject.toml": UV_PYPROJECT}
    for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
        result = live.session(workspace(tmp_path, files)).advisories("uv:app,python=3.12.4,platform=linux", phase="explicit")
        stale = [line.partition(";")[0] for line in result.frontier if line.startswith("lock ")]
        assert (stale, len(live.sent())) == (([], 1) if wanted == b"idna" else (["lock stale: requires_dev_changed"], 0))


def test_a_conditional_source_of_the_root_is_said_though_a_member_has_its_own(tmp_path: Path) -> None:
    """Codex CP1 fifth review, 1: real uv 0.11.29 calls this lock stale, and the root's group is compared without the name."""
    index = b'[[tool.uv.index]]\nname = "mine"\nurl = "https://pypi.org/simple"\nexplicit = true\n[tool.uv.sources]\n'
    group = b'[tool.uv.workspace]\nmembers = ["app"]\n[dependency-groups]\ndev = ["idna%s"]\n'
    lock = UV_LOCK.replace(
        b"[[package]]", b'[manifest]\nmembers = ["app"]\n[manifest.dependency-groups]\ndev = [{ name = "idna" }]\n\n[[package]]', 1
    ).replace(b'= "."', b'= "app"', 1)
    member = UV_PYPROJECT + index + b'idna = { index = "mine" }\n'
    moved = group % b">=3" + index + b'idna = [{ index = "mine", marker = "sys_platform == \'linux\'" }]\n'
    for root, said in ((group % b"", []), (moved, ["lock not fully checked: conditional_sources"])):
        files = {"pyproject.toml": root, "uv.lock": lock, "app/pyproject.toml": member}
        for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
            session = live.session(workspace(tmp_path / str(len(said)), files))
            result = session.advisories("uv:app,python=3.12.4,platform=linux", phase="explicit")
            assert [line.partition(";")[0] for line in result.frontier if line.startswith("lock ")] == said
            assert len(live.sent()) == (0 if said else 1)


NAMED_INDEX = b'[[tool.uv.index]]\nname = "%s"\nurl = "%s"\nexplicit = true\n'
PINNED_BY_ROOT = {  # the root is no project, and its source says where the member's `requests` comes from
    "pyproject.toml": b'[tool.uv.workspace]\nmembers = ["app"]\n[tool.uv.sources]\nrequests = { index = "mine" }\n'
    + NAMED_INDEX % (b"mine", b"https://pypi.org/simple"),
    "uv.lock": UV_LOCK.replace(b"[[package]]", b'[manifest]\nmembers = ["app"]\n\n[[package]]', 1)
    .replace(b'= "."', b'= "app"', 1)
    .replace(b'specifier = ">=2" }', b'specifier = ">=2", index = "https://pypi.org/simple" }', 1),
    "app/pyproject.toml": UV_PYPROJECT,
}


@pytest.mark.parametrize("member_source", [False, True], ids=["root-source", "unverified-member-index"])
def test_an_unverified_member_preserves_root_sources_without_new_index_inheritance(tmp_path: Path, member_source: bool) -> None:
    files = PINNED_BY_ROOT.copy()
    files["pyproject.toml"] = files["pyproject.toml"].replace(b'members = ["app"]', b'members = ["**/app"]')
    source = b'[tool.uv.sources]\nrequests = { index = "mine" }\n'
    if member_source:
        files["pyproject.toml"] = files["pyproject.toml"].replace(source, b"")
        files["app/pyproject.toml"] += b"\n" + source
    for live in pypi_world(("urllib3", "2.2.2"), slots={"results": [{}]}):
        session = live.session(workspace(tmp_path, files))
        result = session.advisories("uv:app,python=3.12.4,platform=linux", phase="explicit")
        assert not any(line.startswith("lock stale:") for line in result.frontier), result.frontier
        assert any("workspace_members" in line for line in result.frontier)
        assert any("conditional_sources" in line for line in result.frontier) is member_source
        assert live.sent() == []


@pytest.mark.parametrize(
    ("path", "was", "now"),
    [
        ("pyproject.toml", b"", b""),
        ("pyproject.toml", b"requests =", b"Requests = [{ index = \"mine\", marker = \"sys_platform == 'linux'\" }]\nrequests ="),
        ("app/pyproject.toml", b"[dependency", NAMED_INDEX % (b"mine", b"https://host.example/simple") + NAMED_INDEX % (b"mine", b"https://pypi.org/simple") + b"[dependency"),
        ("pyproject.toml", b"[tool.uv.workspace]", b"[tool.uv]\nenvironments = {}\n[tool.uv.workspace]"),
    ],
    ids=["as locked", "source twice", "index twice", "a table for a list"],
)  # fmt: skip
def test_a_workspace_file_uv_refuses_to_read_sends_nothing(tmp_path: Path, path: str, was: bytes, now: bytes) -> None:
    """Codex CP1 sixth review, 1 and 3: real uv 0.11.29 refuses each changed file."""
    assert was in PINNED_BY_ROOT[path]
    files = PINNED_BY_ROOT | {path: PINNED_BY_ROOT[path].replace(was, now, 1) if was else PINNED_BY_ROOT[path]}
    for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
        result = live.session(workspace(tmp_path, files)).advisories("uv:app,python=3.12.4,platform=linux", phase="explicit")
        assert any(line.startswith("lock ") for line in result.frontier) is bool(was), result.frontier
        assert len(live.sent()) == (0 if was else 1)


@pytest.mark.parametrize(
    ("name", "address", "said"),
    [
        ("mine", b"https://host.example/simple", ["lock not fully checked: resolution_settings"]),
        ("mine", b"https://pypi.org/simple/", ["lock not fully checked: resolution_settings"]),
        ("mine", b"https://pypi.org/simple", []),
        ("other", b"https://host.example/simple", []),
    ],
)
def test_a_member_that_gives_the_roots_index_another_address_sends_nothing(
    tmp_path: Path, name: str, address: bytes, said: list[str]
) -> None:
    """Fable on the fifth review's fixes: real uv 0.11.29 looks up the index of the root's source in the member's table first."""
    files = PINNED_BY_ROOT | {"app/pyproject.toml": UV_PYPROJECT + NAMED_INDEX % (name.encode(), address)}
    for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
        result = live.session(workspace(tmp_path, files)).advisories("uv:app,python=3.12.4,platform=linux", phase="explicit")
        assert [line.partition(";")[0] for line in result.frontier if line.startswith("lock ")] == said
        assert len(live.sent()) == (0 if said else 1)


@pytest.mark.parametrize(
    "variant", ["inherited", "same index", "conflicting index", "undefined", "conditional", "stale address", "not a member"]
)
def test_workspace_member_named_index_fallback_preserves_source_and_advisory_boundaries(tmp_path: Path, variant: str) -> None:
    address = b"https://packages.example.invalid/simple"
    root = b'[tool.uv.workspace]\nmembers = ["app"]\n' + NAMED_INDEX % (b"mine", address)
    source = b'requests = { index = "mine" }'
    member_index = b""
    lock = (
        PINNED_BY_ROOT["uv.lock"]
        .replace(
            b'specifier = ">=2", index = "https://pypi.org/simple"',
            b'specifier = ">=2", index = "' + address + b'"',
        )
        .replace(
            b'name = "requests"\nversion = "2.32.3"\nsource = { registry = "https://pypi.org/simple" }',
            b'name = "requests"\nversion = "2.32.3"\nsource = { registry = "' + address + b'" }',
        )
    )
    if variant == "same index":
        member_index = NAMED_INDEX % (b"mine", address)
    elif variant == "conflicting index":
        member_index = NAMED_INDEX % (b"mine", address + b"/shadow")
    elif variant == "undefined":
        source = source.replace(b"mine", b"missing")
    elif variant == "conditional":
        source = b"""requests = [{ index = "mine", marker = "sys_platform == 'linux'" }]"""
    elif variant == "stale address":
        root = root.replace(address, address + b"/new")
    elif variant == "not a member":
        root = root.replace(b'["app"]', b"[]")
    files = {
        "pyproject.toml": root,
        "app/pyproject.toml": UV_PYPROJECT + b"\n[tool.uv.sources]\n" + source + b"\n" + member_index,
        "uv.lock": lock,
    }
    for live in pypi_world(("urllib3", "2.2.2"), slots={"results": [{}]}):
        session = live.session(workspace(tmp_path, files))
        result = session.advisories("uv:app,python=3.12.4,platform=linux", phase="explicit")
        expected_checked = variant in {"inherited", "same index"}
        assert any(line.startswith("lock ") for line in result.frontier) is not expected_checked, result.frontier
        assert _row(result, "requests==2.32.3") == "requests==2.32.3: not_queried dependency.uv_source_not_pypi [basis: lock]"
        assert live.sent() == (["https://api.osv.dev/v1/querybatch"] if expected_checked else [])


def test_a_lock_for_chosen_platforms_sends_nothing(pypi_online: World, tmp_path: Path) -> None:
    """Codex CP1 fifth review, 2: the project and the lock agree on Linux alone, and the question is about Windows."""
    only = b"[\"sys_platform == 'linux'\"]\n"
    lock = PYPI_LOCK.replace(FLOOR, FLOOR + b"supported-markers = " + only, 1)
    assert lock != PYPI_LOCK
    session = pypi_online.session(
        workspace(tmp_path, {"pyproject.toml": PYPI_PYPROJECT + b"[tool.uv]\nenvironments = " + only, "uv.lock": lock})
    )
    result = session.advisories("uv:.,python=3.12.4,platform=win32", phase="explicit")
    assert any(line.startswith("lock not fully checked: resolution_settings") for line in result.frontier) and result.status != "ok"
    assert session.lookup("pypi", "idna", phase="explicit").reason == "not looked up (dependency.uv_lock_unchecked)"
    assert pypi_online.sent() == []


HOST_INDEX = 'index-url = "https://host.example/simple"\n'
ABOVE = b'[project]\nname = "top"\nversion = "1"\n[tool.uv]\n' + HOST_INDEX.encode()


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize(
    ("configured", "path", "data", "found"),
    [
        (True, "tools/uv.toml", HOST_INDEX.encode(), True),
        (True, "uv.toml", HOST_INDEX.encode(), False),  # its own `[tool.uv]` comes first
        (True, "pyproject.toml", ABOVE, False),
        (False, "tools/uv.toml", HOST_INDEX.encode(), True),
        (False, "uv.toml", HOST_INDEX.encode(), True),
        (False, "pyproject.toml", ABOVE, True),
    ],
)
def test_settings_from_another_file_send_nothing(tmp_path: Path, configured: bool, path: str, data: bytes, found: bool, when: str) -> None:
    """`uv lock --check` of real uv 0.11.29 fails for each one that is found, when it names another index or resolution."""
    files = {f"tools/{name}": text for name, text in UV_FILES.items()}
    if configured:
        files["tools/pyproject.toml"] += b"[tool.uv]\n"
    root = workspace(tmp_path, files | ({path: data} if when == "before" else {}))
    selector = "uv:tools,python=3.12.4,platform=linux"
    for live in pypi_world(("requests", "2.32.3"), ("urllib3", "2.2.2"), slots={"results": [{}, {}]}):
        session = live.session(root)
        inventory = session.inventory(selector, phase="explicit")
        unchecked = any(line.startswith("lock not fully checked: resolution_settings") for line in inventory.frontier)
        assert unchecked is (found and when == "before")
        (root / path).write_bytes(data)
        row = _row(session.advisories(selector, phase="explicit"), "requests==2.32.3")
        reason = "dependency.uv_lock_unchecked" if when == "before" else "dependency.workspace_changed"
        stopped = found or (path == "pyproject.toml" and when == "after")  # its names are local too, so it is always watched
        assert (f": failed {reason} " in row) is stopped and len(live.sent()) == (0 if stopped else 1)


def test_the_typed_result_carries_each_rows_basis(online: World, tmp_path: Path) -> None:
    """Plan 12.18's operation rules: the basis is in the typed result too (Codex CP1 re-review 8)."""
    result = online.session(workspace(tmp_path, UV_FILES)).inventory(UV_LINUX, phase="explicit")
    assert result.bases == ("lock", "declared", *("lock",) * (len(result.rows) - 2))
    assert OperationResult("inventory", "ok", ("x [basis: guess]", "y")).bases == (None, None)


# --- what a change affects in the project (Plan 12.18 Task 5, C1) -------------------------------------------------------


def jar(classes: dict[str, bytes], properties: str | None = None) -> bytes:
    entries = {f"{name.replace('.', '/')}.class": data for name, data in classes.items()}
    if properties is not None:
        entries["META-INF/spring-configuration-metadata.json"] = properties.encode()
    return routes_test._jar(entries)


JARS = {
    "org.x:lib:2": jar({"org.x.lib.Gone": b"1", "org.x.lib.Same": b"1"}, '{"properties":[{"name":"lib.old-name"}]}'),
    "org.x:lib:3": jar({"org.x.lib.Same": b"1"}, '{"properties":[{"name":"lib.new-name"}]}'),
}
PROJECT = {
    "pom.xml": APP,
    "src/main/java/com/acme/Uses.java": b"package com.acme;\nimport org.x.lib.Gone;\nclass Uses {}\n",
    "src/main/java/com/acme/Free.java": b"package com.acme;\nimport org.x.lib.Same;\nclass Free {}\n",
    "src/test/java/com/acme/UsesTest.java": b"package com.acme;\nclass UsesTest {}\n",
    "src/main/resources/application.yml": b"lib:\n  oldName: s3cret-value\n",
}


USED = {f"org.x.lib:used:{v}": pom(f"org.x.lib:used:{v}") for v in ("1", "2")}
USED_JARS = {"org.x.lib:used:1": JARS["org.x:lib:2"], "org.x.lib:used:2": JARS["org.x:lib:3"]}


def impact_world(
    jars: dict[str, bytes] = JARS, extra: dict[str, bytes] | None = None, policy: DependencyPolicy = POLICY
) -> Iterator[World]:
    rows = controls()
    for gav, data in (extra or {}).items():
        rows += [("GET", central(gav), None, 200, data), ("GET", central(gav) + ".sha1", None, 200, sha1(data))]
    for gav, data in jars.items():
        url = central(gav).removesuffix(".pom") + ".jar"
        found = 200 if data else 404  # an empty body: the release has no JAR
        rows += [("GET", url, None, found, data), ("GET", url + ".sha1", None, found, sha1(data))]
    yield from world(rows, policy)


@pytest.fixture
def with_jars() -> Iterator[World]:
    yield from impact_world()


def _advice_on(session: DependencySession, gav: str, **extra: Any) -> OperationResult:
    group, artifact, version = gav.split(":")
    return session.advice(phase="explicit", group=group, artifact=artifact, version=version, **extra)


def test_advice_on_a_change_lists_the_project_files_settings_and_tests_it_affects(with_jars: World, tmp_path: Path) -> None:
    session = with_jars.session(workspace(tmp_path, PROJECT))
    result = _advice_on(session, "org.x:lib:3")
    text = render(result, 8192)
    assert "impact of: manage org.x:lib at 3 in com.acme:app:1 [basis: declared]" in text
    assert "impact org.x.lib.Gone: no longer in org.x:lib 3 (in 2); imported by src/main/java/com/acme/Uses.java [basis: published]" in text
    assert "impact lib.old-name: no longer listed by the compared artifacts; set in src/main/resources/application.yml" in text
    assert "impact test src/test/java/com/acme/UsesTest.java: same package as com.acme.Uses [basis: declared]" in text
    assert "org.x.lib.Same" not in text and "s3cret" not in text and "oldName" not in text
    assert "not runtime reachability" in text and "a listed test was not run" in text
    assert result.coverage == {"impact files read": 4, "impact JARs": 2}
    # the receipt: every project file looked at, as one set, each JAR by its own digest and each POM of the candidate
    read = {name: hashlib.sha256(data).hexdigest() for name, data in PROJECT.items() if name != "pom.xml"}
    assert result.extra_inputs == {"//project-files/4/": project_files(PROJECT, 0, "").digest(read)}
    jars = {f"jar:{gav}": hashlib.sha256(data).hexdigest() for gav, data in JARS.items()}
    assert jars.items() <= result.extra_models.items() and "org.x:lib:3" in result.extra_models
    sent = len(with_jars.sent())
    again = _advice_on(session, "org.x:lib:3")
    assert again == result and len(with_jars.sent()) == sent  # the facts are kept for the run


def test_plain_advice_asks_for_no_jar_unless_it_recommends_another_cloud_bom(tmp_path: Path) -> None:
    cloud = "org.springframework.cloud:spring-cloud-dependencies"
    old, new = (
        pom(f"{cloud}:{v}", packaging="pom", managed=dep(f"org.x.lib:used:{lib}")) for v, lib in (("2025.1.4", "1"), ("2025.1.5", "2"))
    )
    app = pom(
        "com.acme:app:1",
        parent="org.springframework.boot:spring-boot-starter-parent:4.1.3",
        managed=_import(f"{cloud}:2025.1.4"),
        deps=dep("org.x.lib:used"),
    )
    for world_ in impact_world(USED_JARS, {f"{cloud}:2025.1.4": old, f"{cloud}:2025.1.5": new, **USED}):
        plain = world_.session(workspace(tmp_path / "plain", {**PROJECT})).advice(phase="explicit", starters=("cloud-config-client",))
        assert not any("impact" in row for row in plain.rows) and not any(sent.endswith(".jar") for sent in world_.sent())
        session = world_.session(workspace(tmp_path / "cloud", {**PROJECT, "pom.xml": app}))
        result = session.advice(phase="explicit", starters=("cloud-config-client",))
        assert f"impact of: import {cloud}:2025.1.5 in com.acme:app:1 [basis: declared]" in result.rows, result
        assert any(row.startswith("impact org.x.lib.Gone: no longer in org.x.lib:used 2 (in 1)") for row in result.rows), result


def _import(gav: str) -> str:
    return dep(gav).removesuffix("</dependency>") + "<type>pom</type><scope>import</scope></dependency>"


BOOT = "org.springframework.boot"
NEWER = {
    f"{BOOT}:spring-boot-starter-parent:4.2.0": pom(
        f"{BOOT}:spring-boot-starter-parent:4.2.0", parent=f"{BOOT}:spring-boot-dependencies:4.2.0", packaging="pom"
    ),
    "org.x:outer:1": pom("org.x:outer:1", packaging="pom", managed=_import("org.x:inner:1")),
    "org.x:inner:1": pom("org.x:inner:1", packaging="pom", managed=dep("org.x:lib:2")),
    "org.x:inner:2": pom("org.x:inner:2", packaging="pom", managed=dep("org.x:lib:3")),
    f"{BOOT}:spring-boot-dependencies:4.2.0": pom(
        f"{BOOT}:spring-boot-dependencies:4.2.0", packaging="pom", managed=dep("org.x:a:1") + dep("org.x:lib:3")
    ),
}


@pytest.mark.parametrize(
    ("files", "change", "said"),
    [
        (
            {"pom.xml": APP},
            f"{BOOT}:spring-boot-starter-parent:4.2.0",
            f"change: parent {BOOT}:spring-boot-starter-parent:4.2.0 in com.acme:app:1 [basis: declared]",
        ),
        (  # the parent is declared by a local parent, and the module inherits its version from it
            {
                "pom.xml": pom(
                    "com.acme:base:1", parent=f"{BOOT}:spring-boot-starter-parent:4.1.3", packaging="pom", modules="<module>m</module>"
                ),
                "m/pom.xml": pom("com.acme:m:", parent="com.acme:base:1", deps=dep("org.x:a")),
            },
            f"{BOOT}:spring-boot-starter-parent:4.2.0",
            f"change: parent {BOOT}:spring-boot-starter-parent:4.2.0 in com.acme:base:1 [basis: declared]",
        ),
        (
            {"pom.xml": pom("com.acme:app:1", managed=_import(f"{BOOT}:spring-boot-dependencies:4.1.3"), deps=dep("org.x:a"))},
            f"{BOOT}:spring-boot-dependencies:4.2.0",
            f"change: import {BOOT}:spring-boot-dependencies:4.2.0 in com.acme:app:1 [basis: declared]",
        ),
        (  # a version held in a property
            {
                "pom.xml": pom(
                    "com.acme:app:1",
                    props="<boot.version>4.1.3</boot.version>",
                    managed=_import(f"{BOOT}:spring-boot-dependencies:${{boot.version}}"),
                    deps=dep("org.x:a"),
                )
            },
            f"{BOOT}:spring-boot-dependencies:4.2.0",
            f"change: import {BOOT}:spring-boot-dependencies:4.2.0 in com.acme:app:1 [basis: declared]",
        ),
        (  # only a published BOM imports it: the module's own import comes first and wins
            {"pom.xml": pom("com.acme:app:1", managed=_import("org.x:outer:1"), deps=dep("org.x:lib"))},
            "org.x:inner:2",
            "change: import org.x:inner:2 first in com.acme:app:1 [basis: declared]",
        ),
        (  # a version the project states itself: management would not change it
            {"pom.xml": pom("com.acme:app:1", deps=dep("org.x:lib:2"))},
            "org.x:lib:3",
            "change: declare org.x:lib:3 in com.acme:app:1 [basis: declared]",
        ),
    ],
)
def test_a_change_is_made_where_the_version_is_declared(files: dict[str, bytes], change: str, said: str, tmp_path: Path) -> None:
    """Plan 12.18 Task 5: managing a parent, a BOM or a directly versioned dependency as an ordinary artifact changed nothing, and
    `diff` then said so."""
    for world_ in impact_world(extra=NEWER):
        group, artifact, version = change.split(":")
        result = world_.session(workspace(tmp_path, files)).diff(group, artifact, version, phase="explicit")
        assert result.rows[0] == said and "changed org.x:lib: 2 -> 3 [basis: estimate]" in result.rows, result


def test_a_version_only_a_published_parent_declares_is_not_pretended_to_change(online: World, tmp_path: Path) -> None:
    session = online.session(workspace(tmp_path))
    result = session.diff(BOOT, "spring-boot-dependencies", "4.2.0", phase="explicit")
    assert (result.status, result.reason) == ("failed", "change_declared_by_a_published_parent")
    advice = _advice_on(session, f"{BOOT}:spring-boot-dependencies:4.2.0")
    assert advice.status == "partial" and "impact not available (change_declared_by_a_published_parent)" in advice.frontier
    assert any(row.startswith("advice: ") for row in advice.rows)  # the advice itself still stands


def test_an_unread_jar_and_an_artifact_never_published_are_said_and_nothing_is_called_removed(tmp_path: Path) -> None:
    for world_ in impact_world({**JARS, "org.x:lib:3": b""}):
        result = _advice_on(world_.session(workspace(tmp_path, PROJECT)), "org.x:lib:3")
        assert result.status == "partial"
        assert "impact not compared: org.x:lib (dependency.unknown:sidecar_unusable)" in result.frontier, result.frontier
        assert not any("no longer" in row for row in result.rows)
        assert any("1 changed artifact(s) not compared" in row for row in result.rows)
        assert {name for name in result.extra_models if name.startswith("jar:")} == {"jar:org.x:lib:2"}


def test_an_artifact_missing_below_a_new_stop_is_not_called_removed(tmp_path: Path) -> None:
    """The candidate's own model names a parent nobody can read, so what hung below it is unknown, not gone."""
    broken = {"org.x:a:2": pom("org.x:a:2", parent="org.x:absent:9")}
    files = {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=dep("org.x:a:1"))}
    for world_ in impact_world(extra=broken):
        result = _advice_on(world_.session(workspace(tmp_path, files)), "org.x:a:2")
        assert any(line.startswith("impact candidate stop ") for line in result.frontier), result.frontier
        assert any("org.x:lib (below a new stop)" in line for line in result.frontier), result.frontier
        assert not any("no longer" in row for row in result.rows)


def test_the_reads_stop_at_their_file_limit_and_at_their_time_and_say_so(
    with_jars: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = workspace(tmp_path, PROJECT)
    monkeypatch.setattr(dependency_service, "IMPACT_FILES", 1)
    assert "impact project files looked at: 1 of 4" in _advice_on(with_jars.session(root), "org.x:lib:3").frontier
    monkeypatch.setattr(dependency_service, "IMPACT_FILES", 4000)
    monkeypatch.setattr(dependency_service, "IMPACT_READ_SECONDS", 0.0)
    unlisted = _advice_on(with_jars.session(root), "org.x:lib:3")
    assert "impact the project's files could not be listed in 0 s: none was looked at" in unlisted.frontier
    assert unlisted.rows[-1].startswith("impact of: ") and not unlisted.extra_inputs  # nothing is claimed about the project
    monkeypatch.setattr(dependency_service, "IMPACT_READ_SECONDS", 6.0)
    monkeypatch.setattr(dependency_service, "IMPACT_SECONDS", 0.0)
    late = with_jars.session(root)
    sent = sum(call.endswith(".jar") for call in with_jars.sent())
    assert any("org.x:lib (out of time; ask again to compare more)" in line for line in _advice_on(late, "org.x:lib:3").frontier)
    assert sum(call.endswith(".jar") for call in with_jars.sent()) == sent


def test_past_the_artifact_limit_the_ones_the_project_imports_from_are_compared_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dependency_service, "IMPACT_ARTIFACTS", 2)  # org.x:top and org.x.lib:used
    policy = replace(POLICY, public_groups=(*POLICY.public_groups, "org.aaa"))
    models = USED | {f"org.aaa:first:{v}": pom(f"org.aaa:first:{v}") for v in ("1", "2")}

    models |= {f"org.x:top:{v}": pom(f"org.x:top:{v}", deps=dep(f"org.aaa:first:{v}") + dep(f"org.x.lib:used:{v}")) for v in ("1", "2")}

    files = {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=dep("org.x:top:1"))}
    for world_ in impact_world(USED_JARS, models, policy):
        result = _advice_on(world_.session(workspace(tmp_path, files)), "org.x:top:2")
        assert any(row.startswith("impact org.x.lib.Gone: no longer in org.x.lib:used 2") for row in result.rows), result
        assert "org.aaa:first (past the artifact limit)" in " ".join(result.frontier)


def test_a_gradle_or_uv_project_gets_no_impact_and_the_answer_says_so(with_jars: World, tmp_path: Path) -> None:
    session = with_jars.session(workspace(tmp_path / "g", GRADLE_FILES))
    result = _advice_on(session, "org.x:lib:3")
    assert "impact not available: only a Maven module is estimated" in result.frontier and not result.extra_inputs
    session = with_jars.session(workspace(tmp_path / "u", UV_FILES))
    result = _advice_on(session, "org.x:lib:3", selector=UV_LINUX)
    assert "impact not available: only a Maven module is estimated" in result.frontier and not result.extra_inputs


def test_a_reply_that_is_not_this_releases_facts_is_not_used(with_jars: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = with_jars.session(workspace(tmp_path, PROJECT))
    real = session.run.call

    def damaged(route: str, action: str, fields: Any, **extra: Any) -> dict[str, Any]:
        reply = real(route, action, fields, **extra)
        return {**reply, "facts_sha256": "0" * 64} if action == "archive" and fields["version"] == "3" else reply

    monkeypatch.setattr(session.run, "call", damaged)
    result = _advice_on(session, "org.x:lib:3")
    assert "impact not compared: org.x:lib (dependency.reply_unusable)" in result.frontier


# what Fable's review of 9040cba found


def test_what_the_estimate_itself_could_not_follow_is_a_limit_of_the_impact(with_jars: World, tmp_path: Path) -> None:
    """Major 1: `alters no artifact` was said over a graph with a stop, with no word of it."""
    files = {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=dep("org.hidden:h:1"))}
    result = _advice_on(with_jars.session(workspace(tmp_path, files)), "org.x:lib:3")
    assert result.rows[-1] == "impact: no changed artifact was identified [basis: estimate]"
    assert "impact the current estimate has 1 stop(s) and 0 conflict(s): what is below them is not compared" in result.frontier


def test_an_upgrade_that_only_a_profile_would_show_gets_no_all_clear(tmp_path: Path) -> None:
    """Codex's CP2 review, major 2: the walk leaves a profile's dependencies out on both sides, so both estimates agreed."""
    models = {f"org.x:bom:{v}": pom(f"org.x:bom:{v}", packaging="pom", managed=dep(f"org.x:lib:{v}")) for v in ("2", "3")}
    managed = dep("org.x:bom:2").replace("</dependency>", "<type>pom</type><scope>import</scope></dependency>")
    app = pom("com.acme:app:1", managed=managed)
    deploy = f"<profiles><profile><id>deploy</id><dependencies>{dep('org.x:lib')}</dependencies></profile></profiles></project>"
    for name, data in (("plain", app), ("profile", app.replace(b"</project>", deploy.encode()))):
        for world_ in impact_world(extra=models):
            result = _advice_on(world_.session(workspace(tmp_path / name, {"pom.xml": data})), "org.x:bom:3")
            clear = "impact: this change alters no artifact of the runtime path [basis: estimate]"
            assert (clear in result.rows) is (name == "plain"), result
            assert any("the estimates leave out" in stop for stop in result.frontier) is (name == "profile"), result
            assert name == "plain" or (result.status == "partial" and "impact: no changed artifact" in result.rows[-1])


def test_a_conflict_only_the_change_makes_is_a_limit_of_the_impact(tmp_path: Path) -> None:
    models = {
        "org.x:z:1": pom("org.x:z:1", deps=dep("org.x:lib:2")),
        "org.x:y:1": pom("org.x:y:1"),
        "org.x:y:2": pom("org.x:y:2", deps=dep("org.x:lib:3")),
    }
    files = {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=dep("org.x:z:1") + dep("org.x:y:1"))}
    for world_ in impact_world(extra=models):
        result = _advice_on(world_.session(workspace(tmp_path, files)), "org.x:y:2")
        assert "impact the candidate has 1 new conflict(s): what is below them is not compared" in result.frontier, result
        assert not any("the current estimate has" in stop for stop in result.frontier)


def _typed(gav: str, kind: str, classifier: str = "", exclusions: str = "", scope: str = "") -> str:
    extra = f"<type>{kind}</type>" + (f"<classifier>{classifier}</classifier>" if classifier else "")
    extra += f"<scope>{scope}</scope>" if scope else ""
    if exclusions:
        group, artifact = exclusions.split(":")
        extra += f"<exclusions><exclusion><groupId>{group}</groupId><artifactId>{artifact}</artifactId></exclusion></exclusions>"
    return dep(gav).removesuffix("</dependency>") + extra + "</dependency>"


def test_a_jar_beside_a_versioned_test_jar_is_moved_too(tmp_path: Path) -> None:
    """Major 2a: only the test-jar's own version was changed, and the class path's jar stayed."""
    deps = dep("org.x:lib") + _typed("org.x:lib:2", "test-jar", "tests", scope="test")
    app = pom("com.acme:app:1", managed=dep("org.x:lib:2"), deps=deps)
    for world_ in impact_world():
        result = world_.session(workspace(tmp_path, {"pom.xml": app})).diff("org.x", "lib", "3", phase="explicit")
        assert "changed org.x:lib: 2 -> 3 [basis: estimate]" in result.rows, result
        assert result.rows[0] == "change: declare org.x:lib:3 in com.acme:app:1 and manage it there [basis: declared]"


def test_a_managed_entry_keeps_its_exclusions_when_its_version_moves(tmp_path: Path) -> None:
    """Major 2b: a bare entry replaced the project's own, so what it excludes appeared as added."""
    models = {f"org.x:kit:{v}": pom(f"org.x:kit:{v}", deps=dep("org.x:b:1")) for v in ("1", "2")}
    managed = _typed("org.x:kit:1", "jar", exclusions="org.x:b")
    for where in ("app", "base"):  # in the module, then in its local parent
        files = {
            "pom.xml": pom("com.acme:base:1", packaging="pom", modules="<module>m</module>", managed=managed if where == "base" else ""),
            "m/pom.xml": pom("com.acme:app:1", parent="com.acme:base:1", deps=dep("org.x:kit"), managed=managed if where == "app" else ""),
        }
        for world_ in impact_world(extra=models):
            result = world_.session(workspace(tmp_path / where, files)).diff("org.x", "kit", "2", phase="explicit")
            assert result.rows == (
                f"change: manage org.x:kit at 2 in com.acme:{where}:1 [basis: declared]",
                "changed org.x:kit: 1 -> 2 [basis: estimate]",
            ), result


def test_a_repeated_stop_under_a_changed_artifact_is_a_new_one(tmp_path: Path) -> None:
    """Major 5: a stop with the same reason and subject elsewhere hid the one the candidate adds."""
    models = {
        "org.x:z:1": pom("org.x:z:1", deps=dep("org.x:lib")),
        "org.x:y:1": pom("org.x:y:1", deps=dep("org.x:lib:2")),
        "org.x:y:2": pom("org.x:y:2", deps=dep("org.x:lib")),
    }
    files = {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=dep("org.x:z:1") + dep("org.x:y:1"))}
    for world_ in impact_world(extra=models):
        result = _advice_on(world_.session(workspace(tmp_path, files)), "org.x:y:2")
        assert any("org.x:lib (below a new stop)" in line for line in result.frontier), result.frontier
        assert not any("no longer" in row for row in result.rows)


def test_a_hostile_import_name_costs_the_service_nothing(with_jars: World, tmp_path: Path) -> None:
    """Major 4: the prefixes of one long dotted name took memory with the square of its length."""
    files = {**PROJECT, "src/main/java/com/acme/Long.java": b"import a." + b"b." * 200_000 + b"C;"}
    started = time.perf_counter()
    result = _advice_on(with_jars.session(workspace(tmp_path, files)), "org.x:lib:3")
    assert time.perf_counter() - started < 5
    assert "impact 1 import(s) in a form that is not read" in result.frontier


def test_metadata_that_could_not_be_read_is_a_limit(tmp_path: Path) -> None:
    """Major 3: the archive's own coverage states had no reader."""
    for world_ in impact_world({**JARS, "org.x:lib:3": jar({"org.x.lib.Same": b"1"}, "{not json")}):
        result = _advice_on(world_.session(workspace(tmp_path, PROJECT)), "org.x:lib:3")
        assert "impact org.x:lib 3: Spring metadata unreadable" in result.frontier, result.frontier
        assert not any("lib.old-name" in row for row in result.rows)


def test_a_jar_that_failed_once_is_asked_for_again(with_jars: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = with_jars.session(workspace(tmp_path, PROJECT))
    real, failed_once = session.run.call, []

    def flaky(route: str, action: str, fields: Any, **extra: Any) -> dict[str, Any]:
        if action == "archive" and not failed_once:
            failed_once.append(fields)
            return {"status": "unknown", "reason": "http_503"}
        return real(route, action, fields, **extra)

    monkeypatch.setattr(session.run, "call", flaky)
    assert any("http_503" in line for line in _advice_on(session, "org.x:lib:3").frontier)
    again = _advice_on(session, "org.x:lib:3").frontier
    assert not any("org.x:lib" in line for line in again), again


def test_a_jar_request_ends_with_the_impact_share(with_jars: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    session = with_jars.session(workspace(tmp_path, PROJECT))
    real, deadlines = session.run._send, {}

    def seen(route: str, action: str, fields: Any, deadline: float, **extra: Any) -> dict[str, Any]:
        deadlines.setdefault(action, []).append(deadline - session.run.clock())
        return real(route, action, fields, deadline, **extra)

    monkeypatch.setattr(session.run, "_send", seen)
    _advice_on(session, "org.x:lib:3")
    assert len(deadlines["archive"]) == 2 and max(deadlines["archive"]) <= dependency_service.IMPACT_SECONDS


def test_a_changed_artifact_used_with_a_classifier_is_a_limit(with_jars: World, tmp_path: Path) -> None:
    deps = dep("org.x:lib:2") + _typed("org.x:lib:2", "jar", "tests")
    result = _advice_on(with_jars.session(workspace(tmp_path, {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=deps)})), "org.x:lib:3")
    said = "impact 1 changed artifact(s) used with a classifier: only the main JAR is compared"
    assert said in result.frontier, result.frontier


# what Codex's first review of Task 5 found


def test_a_changed_boms_own_pom_is_bound(tmp_path: Path) -> None:
    app = pom("com.acme:app:1", managed=_import("org.x:inner:1"), deps=dep("org.x:lib"))
    for world_ in impact_world(extra=NEWER):
        session = world_.session(workspace(tmp_path, {**PROJECT, "pom.xml": app}))
        for result in (_advice_on(session, "org.x:inner:2"), session.diff("org.x", "inner", "2", phase="explicit")):
            assert result.extra_models["org.x:inner:2"] == hashlib.sha256(NEWER["org.x:inner:2"]).hexdigest(), result


def test_each_type_of_one_artifact_is_moved_where_it_is_declared(tmp_path: Path) -> None:
    """A module versions the test-jar and its parent the JAR: only the test-jar was moved."""
    files = {
        "pom.xml": pom("com.acme:base:1", packaging="pom", modules="<module>m</module>", deps=dep("org.x:lib:2")),
        "m/pom.xml": pom("com.acme:app:1", parent="com.acme:base:1", deps=_typed("org.x:lib:2", "test-jar", "tests", scope="test")),
    }
    for world_ in impact_world():
        result = world_.session(workspace(tmp_path, files)).diff("org.x", "lib", "3", "m", phase="explicit")
        assert result.rows[:2] == (
            "change: declare org.x:lib:3 in com.acme:app:1 and com.acme:base:1 [basis: declared]",
            "changed org.x:lib: 2 -> 3 [basis: estimate]",
        ), result


def test_a_version_an_active_profile_sets_is_no_candidate(with_jars: World, tmp_path: Path) -> None:
    profile = f"<profiles><profile><id>p</id><dependencies>{dep('org.x:lib:2')}</dependencies></profile></profiles></project>"
    app = pom("com.acme:app:1", deps=dep("org.x:lib:2")).replace(b"</project>", profile.encode())
    session = with_jars.session(workspace(tmp_path, {**PROJECT, "pom.xml": app}))
    target = coordinate("org.x", "lib", "3")
    plain, active = (session.estimate(phase="explicit", profiles=frozenset(ids)) for ids in ((), ("p",)))
    assert not isinstance(session._candidate(plain, target, "explicit"), str)  # noqa: SLF001
    assert session._candidate(active, target, "explicit") == "change_not_effective"  # noqa: SLF001


# what Codex's second review of Task 5 found


@pytest.mark.parametrize("managed", [False, True], ids=["declared", "managed"])
def test_a_version_the_nearer_model_overrides_is_left_alone(managed: bool, tmp_path: Path) -> None:
    """Moving the parent's own version too would move the siblings that still inherit it."""

    def versions(version: str) -> dict[str, str]:
        return {"managed": dep(f"org.x:lib:{version}")} if managed else {"deps": dep(f"org.x:lib:{version}")}

    inner = {"managed": dep("org.x:lib:2"), "deps": dep("org.x:lib")} if managed else versions("2")
    files = {
        "pom.xml": pom("com.acme:base:1", packaging="pom", modules="<module>m</module>", **versions("1")),
        "m/pom.xml": pom("com.acme:app:1", parent="com.acme:base:1", **inner),
    }
    said = "manage org.x:lib at 3 in com.acme:app:1" if managed else "declare org.x:lib:3 in com.acme:app:1"
    for world_ in impact_world(extra={"org.x:lib:1": pom("org.x:lib:1")}):
        result = world_.session(workspace(tmp_path, files)).diff("org.x", "lib", "3", "m", phase="explicit")
        assert result.rows[:2] == (f"change: {said} [basis: declared]", "changed org.x:lib: 2 -> 3 [basis: estimate]"), result


# what Codex's third review of Task 5 found


def test_a_parent_upgrade_that_changes_the_projects_own_version_is_declined(tmp_path: Path) -> None:
    """`${project.version}` would move with it, so an estimate that keeps the old one is another project's."""
    extra = {f"org.x:parent:{v}": pom(f"org.x:parent:{v}", packaging="pom") for v in ("1", "2")}
    files = {"pom.xml": pom("com.acme:app:", parent="org.x:parent:1", deps=dep("org.x:lib:${project.version}"))}
    own = {"pom.xml": pom("com.acme:app:1", parent="org.x:parent:1", deps=dep("org.x:lib:2"))}
    for world_ in impact_world(extra=extra | {"org.x:lib:1": pom("org.x:lib:1")}):
        result = world_.session(workspace(tmp_path / "a", files)).diff("org.x", "parent", "2", phase="explicit")
        assert (result.status, result.reason) == ("failed", "change_alters_the_project_version")
        kept = world_.session(workspace(tmp_path / "b", own)).diff("org.x", "parent", "2", phase="explicit")
        assert kept.rows[0] == "change: parent org.x:parent:2 in com.acme:app:1 [basis: declared]"


def test_configuration_that_imports_other_files_is_a_limit(with_jars: World, tmp_path: Path) -> None:
    files = {**PROJECT, "src/main/resources/application-db.yml": b"spring:\n  config:\n    import: file:database.properties\n"}
    result = _advice_on(with_jars.session(workspace(tmp_path, files)), "org.x:lib:3")
    assert "impact 1 configuration file(s) import others, which are not looked at" in result.frontier


# what Codex's fourth review of Task 5 found


@pytest.mark.parametrize("scope", ["test", "provided"])
def test_a_change_outside_the_runtime_path_is_not_said_to_alter_nothing(scope: str, with_jars: World, tmp_path: Path) -> None:
    files = {**PROJECT, "pom.xml": pom("com.acme:app:1", deps=dep("org.x:lib:2", scope))}
    result = _advice_on(with_jars.session(workspace(tmp_path, files)), "org.x:lib:3")
    assert result.rows[-1].startswith("impact: no changed artifact was identified"), result
    assert f"impact org.x:lib is declared with scope {scope}: only the runtime path is compared" in result.frontier


def test_a_parents_own_version_is_no_upgrade_and_not_declined(tmp_path: Path) -> None:
    files = {"pom.xml": pom("com.acme:app:", parent="org.x:parent:1", deps=dep("org.x:lib:2"))}
    for world_ in impact_world(extra={"org.x:parent:1": pom("org.x:parent:1", packaging="pom")}):
        result = world_.session(workspace(tmp_path, files)).diff("org.x", "parent", "1", phase="explicit")
        assert result.rows[0] == "change: parent org.x:parent:1 in com.acme:app:1 [basis: declared]", result


def test_a_local_parents_own_version_is_no_upgrade_either(tmp_path: Path) -> None:
    files = {
        "pom.xml": pom("com.acme:base:1", packaging="pom", modules="<module>m</module>"),
        "m/pom.xml": pom("com.acme:app:1", parent="com.acme:base:1", deps=dep("org.x:lib:2")),
    }
    for world_ in impact_world():
        session = world_.session(workspace(tmp_path, files))
        same, other = (session.diff("com.acme", "base", version, "m", phase="explicit") for version in ("1", "2"))
        assert same.rows[0] == "change: parent com.acme:base:1 in com.acme:app:1 [basis: declared]", same
        assert other.reason == "change_names_a_workspace_parent"
