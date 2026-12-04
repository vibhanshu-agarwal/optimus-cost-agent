"""Plan 12.17 Task 2, CP1 capacity: complete cold replay of the captured corpus through the dependency routes.

Each run is one project's cold preparation: a fresh run state and an empty cache, the walker (`walk_maven_closure`)
reading every model through the real Gateway handler over loopback HTTP (identity check, signed request, run state,
cache, sidecar check), and the captured corpus as the only transport (`FixtureTransport.from_corpus`; anything else is
refused, never fetched). The Gateway's own run record supplies the charged operations and physical sends. Runs use the
plan's hard ceilings, so a run that reaches one is reported as cut and its counts are only lower bounds.

Not replayed, and stated as such in the output: OSV (the corpus holds no POST bodies), publication lists and Initializr
replies (the cases' host does not exist until Tasks 4-5). Their charge is added from the plan's operation shapes.

The proposed caps are ``min(ceiling, ceil(1.25 × the largest complete cold run))`` per counter; the operator approves
them at CP1. No live send and no gold file is involved.

    uv run --no-sync python tools/plan12_memory/m5a_capacity.py --kit <round-145 kit> --out reports/plan12-memory-m5a/cp1-capacity.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from context_engine.dependency import ModelUnavailable, walk_maven_closure
from context_engine.maven_model import Coordinate, PomModel, parse_coordinate, project_pom
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.dependency_client import DependencyClient, DependencyRun, DependencyStop
from optimus.guardrails.permissions import ExecutionMode
from optimus.guardrails.pre_tool import PreToolGuard
from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import DependencyCache, InMemoryCacheClient
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, InMemoryRunScripts, ReplayFence
from optimus_gateway.models import GatewayServiceConfig
from optimus_gateway.server import serve_gateway
from optimus_security import dependency_attestation as da
from optimus_security import gateway_identity as gi
from optimus_security.dependency_policy import MAVEN_ROUTE, MAX_CALLS_CEILING, MAX_SENDS_CEILING, parse_policy

SCHEMA = "plan12-memory-m5a.cp1-capacity.v1"
MARGIN = 1.25
OSV_BATCH = dr.MAX_OSV_BATCH
_SECRET = "p1217-capacity-local"  # pragma: allowlist secret - an in-process loopback key, never a credential
_KEY = hashlib.sha256(b"p1217-capacity-replay").digest()
_POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework,org.springframework.boot,org.springframework.cloud",
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "none",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": str(MAX_CALLS_CEILING),
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": str(MAX_SENDS_CEILING),
    }
)
# Per project, beyond its models (plan §sizing): two publication lists, one Spring operation (two Initializr replies), and
# OSV in batches of at most 24 identities, one operation and one send each.
_PUBLICATION = {"operations": 2, "sends": 2}
_SPRING = {"operations": 1, "sends": 2}


class _Replay:
    """One in-process Gateway over the corpus, fresh state per run."""

    def __init__(self, transport: FixtureTransport) -> None:
        self.transport = transport
        identity = gi.compose_identity(
            provider="openrouter",
            base_url="http://127.0.0.1:9/api/v1",
            provider_api_key="capacity-replay",  # pragma: allowlist secret - no provider is ever called
            shared_secret=_SECRET,
            composition=gi.COMPOSITION_STANDARD,
            model_registry=None,
            stage_c_envelope=None,
            accounting=None,
            tool_environ={},
            hmac_key=_KEY,
        )
        self.config = GatewayServiceConfig(
            bind_host="127.0.0.1",
            bind_port=0,
            shared_secret=_SECRET,
            provider="openrouter",
            provider_api_key="capacity-replay",  # pragma: allowlist secret - no provider is ever called
            base_url="http://127.0.0.1:9/api/v1",
            dependency_policy=_POLICY,
            local_identity=gi.ServedIdentity(identity, gi.proof_key(_KEY)),
            dependency_attestation=da.ServedAttestation.compose(digest=identity.digest, projection=_POLICY.projection(), hmac_key=_KEY),
        )

    def run(self, root: Coordinate, workspace: Mapping[Coordinate, bytes]) -> dict[str, Any]:
        scripts = InMemoryRunScripts()
        assert self.config.dependency_attestation is not None
        routes = dr.DependencyRoutes(
            policy=_POLICY,  # type: ignore[arg-type]
            attestation=self.config.dependency_attestation,
            state=DependencyRunState(client=scripts),
            cache=DependencyCache(client=InMemoryCacheClient()),
            transport=self.transport,
            fence=ReplayFence(),
        )
        server = serve_gateway(config=self.config, upstream_client=object(), dependency_routes=routes)  # type: ignore[arg-type]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            client = DependencyClient(
                binding=da.LaunchBinding.compose(identity_digest=routes.attestation.digest, policy=_POLICY, hmac_key=_KEY),  # type: ignore[arg-type]
                settings=OptimusGatewaySettings(
                    gateway_url=f"http://127.0.0.1:{server.server_address[1]}",
                    optimus_api_key=SecretStr(_SECRET),
                    gateway_identity=routes.attestation.digest,
                ),
                guard=PreToolGuard.for_workspace(workspace_root=".", allowed_network_hosts=(), public_metadata_enabled=True),
            )
            started = time.monotonic()
            run = client.open_run(session_id="capacity", mode=ExecutionMode.AGENT)
            run._explicit_left = math.inf  # measurement only: counts, not the 30 s allowance, decide this run
            stops: list[str] = []
            result = walk_maven_closure((root,), lambda identity: _read(run, workspace, identity, stops))
            seconds = time.monotonic() - started
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)
        [record] = scripts.hashes.values()
        models = int(record["ops"])
        sends = int(record["sends"])
        components = len(result.nodes)
        osv = math.ceil(components / OSV_BATCH)
        cut = any(reason.endswith("_cap") for reason in stops)
        return {
            "root": str(root),
            "replayed": {
                "model_operations": models,
                "model_sends": sends,
                "models_read": len(result.models_read),
                "seconds": round(seconds, 2),
            },
            "nodes": components,
            "frontier": sorted({f.reason for f in result.frontier}),
            "complete_replay": not cut and not stops,
            "stops": sorted(set(stops)),
            "derived": {
                "publication": _PUBLICATION,
                "spring": _SPRING,
                "osv": {"operations": osv, "sends": osv, "identities": components},
            },
            # OSV in batches of 24 (the primary shape), and one query per component (the per-identity fallback).
            "cold_total": _total(models, sends, osv),
            "cold_total_singleton_osv": _total(models, sends, components),
        }


def _total(models: int, sends: int, osv: int) -> dict[str, int]:
    return {
        "operations": models + _PUBLICATION["operations"] + _SPRING["operations"] + osv,
        "sends": sends + _PUBLICATION["sends"] + _SPRING["sends"] + osv,
    }


def _caps(runs: list[dict[str, Any]], shape: str) -> dict[str, dict[str, int]]:
    largest = {counter: max((run[shape][counter] for run in runs), default=0) for counter in ("operations", "sends")}
    return {
        "largest_complete_cold": largest,
        "proposed_caps": {
            "operations": min(MAX_CALLS_CEILING, math.ceil(MARGIN * largest["operations"])),
            "sends": min(MAX_SENDS_CEILING, math.ceil(MARGIN * largest["sends"])),
        },
    }


def _read(run: DependencyRun, workspace: Mapping[Coordinate, bytes], identity: Coordinate, stops: list[str]) -> PomModel:
    if identity in workspace:
        return project_pom(workspace[identity])  # a generated workspace descriptor is local, never fetched
    fields = {"group": identity.group, "artifact": identity.artifact, "version": identity.version, "cache_only": False}
    try:
        origin = "listed" if run._binding.policy.publicly_listed(identity.group) else "direct"
        reply = run.call(MAVEN_ROUTE, "model", fields, phase="explicit", origin=origin)
    except DependencyStop as stop:
        stops.append(stop.reason)
        raise ModelUnavailable(stop.reason) from None
    if reply.get("status") != "verified":
        stops.append(f"model:{reply.get('status')}")
        raise ModelUnavailable(str(reply.get("status")))
    return project_pom(base64.b64decode(reply["body_b64"]))


def _workspace(index: Mapping[str, Any], kit: Path) -> dict[Coordinate, bytes]:
    bodies: dict[str, Path] = {row["body_sha256"]: kit / row["body_path"] for row in index["exchanges"] if row.get("body_path")}
    found = {}
    for name, digest in index["workspace_roots"].items():
        path = bodies.get(digest) or kit / "live" / "probe-1" / "bodies" / digest.removeprefix("hex:")
        data = path.read_bytes()
        if f"hex:{hashlib.sha256(data).hexdigest()}" != digest:
            raise SystemExit(f"workspace descriptor {name}: digest mismatch")
        found[parse_coordinate(name)] = data
    return found


def measure(index_path: Path, kit: Path) -> dict[str, Any]:
    index = json.loads(index_path.read_text(encoding="utf-8"))
    replay = _Replay(FixtureTransport.from_corpus(index_path, kit))
    workspace = _workspace(index, kit)
    roots = [*workspace, *(parse_coordinate(text) for text in index["pinned_roots"])]
    runs = [replay.run(root, workspace) for root in roots]
    complete = [run for run in runs if run["complete_replay"]]
    return {
        "schema": SCHEMA,
        "corpus_index_sha256": "hex:" + hashlib.sha256(index_path.read_bytes()).hexdigest(),
        "mode": "gateway_routes_loopback_unindexed_fixture_replay",
        "modes_not_qualified": ["indexed (Task 4)", "host /deps and DEPS: paths (Tasks 4-5)", "live upstream"],
        "rule": "min(ceiling, ceil(1.25 x largest complete cold run)) per counter",
        "ceilings": {"operations": MAX_CALLS_CEILING, "sends": MAX_SENDS_CEILING},
        "runs": runs,
        "batched_osv": _caps(complete, "cold_total"),
        "singleton_osv": _caps(complete, "cold_total_singleton_osv"),
        "incomplete_runs": [run["root"] for run in runs if not run["complete_replay"]],
        # Counted from the corpus, not sent through the routes in this replay (design N10).
        "not_replayed": {"publication": _PUBLICATION, "spring": _SPRING, "osv": "ceil(components / 24) batched, or one per component"},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kit", type=Path, required=True, help="the round-145 kit holding corpus bodies under live/")
    parser.add_argument("--index", type=Path, default=Path("reports/plan12-memory-m5a/corpus-index.json"))
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    result = measure(args.index, args.kit)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    sys.stdout.write(json.dumps({"batched_osv": result["batched_osv"], "singleton_osv": result["singleton_osv"]}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
