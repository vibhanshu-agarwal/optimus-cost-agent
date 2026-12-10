"""Plan 12.17 Task 2, CP1 capacity: complete cold replay of the captured corpus through the dependency routes.

Each run is one project's cold preparation: a fresh run state and an empty cache, the walker (`walk_maven_closure`)
reading every model through the real Gateway handler over loopback HTTP (identity check, signed request, run state,
cache, sidecar check), and the captured corpus as the only transport (`FixtureTransport.from_corpus`; anything else is
refused, never fetched). The Gateway's own run record supplies the charged operations and physical sends. Runs use the
plan's hard ceilings, so a run that reaches one is reported as cut and its counts are only lower bounds.

Every model read passes the host's real origin decision under the recommended first opt-in policy (Boot and Cloud
public, no private group, direct coordinates allowed for `/deps`): a workspace descriptor is local and never fetched; a
pinned root is ``listed`` when its group is public and otherwise a one-use ``direct`` grant (the `/deps` path); every
other model takes the host's own choice (`DependencyRun.model_origin`): ``verified_central`` when the closure needs it
next and verified public bytes name it, else ``listed``. OSV counts only admissible identities (never a root or workspace
one), plus a public pinned root, which an explicit lookup queries on its own: a direct grant, so the count
assumes direct coordinates are allowed, as in the recommended policy, and is an upper bound otherwise.

Replayed through the routes as well: the Spring operation (both Initializr replies) and the one publication list the
corpus holds (Spring Cloud's). Derived, and stated as such in the output: the second publication list (the corpus has
no second one) and OSV (the corpus holds no POST request bodies, so OSV comes from the admissible component count).
Retries and OSV continuation pages are excluded: a complete cold replay has neither.

The proposed caps are ``min(ceiling, ceil(1.25 × the largest complete cold run))`` per counter; the operator approves
them at CP1. No live send and no gold file is involved.

    uv run --no-sync python tools/plan12_memory/m5a_capacity.py --kit <round-145 kit> --out reports/plan12-memory-m5a/cp1-capacity.json
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import math
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from context_engine.dependency import ClosureSession, ModelUnavailable
from context_engine.maven_model import Coordinate, PomModel, parse_coordinate, project_pom
from optimus.config.gateway import OptimusGatewaySettings
from optimus.context.dependency_client import DependencyClient, DependencyRun, DependencyStop, Origin
from optimus.guardrails.permissions import ExecutionMode
from optimus.guardrails.pre_tool import PreToolGuard
from optimus_gateway import dependency_routes as dr
from optimus_gateway.dependency_cache import PREFIX, DependencyCache, InMemoryCacheClient
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_gateway.dependency_state import DependencyRunState, InMemoryRunScripts, ReplayFence
from optimus_gateway.dependency_state import _key as _run_key
from optimus_gateway.models import GatewayServiceConfig
from optimus_gateway.server import serve_gateway
from optimus_security import dependency_attestation as da
from optimus_security import gateway_identity as gi
from optimus_security.dependency_policy import MAVEN_ROUTE, MAX_CALLS_CEILING, MAX_SENDS_CEILING, parse_policy

SCHEMA = "plan12-memory-m5a.cp1-capacity.v1"
SCHEMA_REDIS = "plan12-memory-m5a.task7-capacity.v1"  # the same replay on the released tool-state Redis, with the warm pass
WARM_SECONDS = 5.0  # case 4: the graph within five seconds warm
MARGIN = 1.25
OSV_BATCH = dr.MAX_OSV_BATCH
_SECRET = "p1217-capacity-local"  # pragma: allowlist secret - an in-process loopback key, never a credential
_KEY = hashlib.sha256(b"p1217-capacity-replay").digest()
_POLICY = parse_policy(
    {
        "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev",
        "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,org.springframework.cloud",  # .env.gateway.example
        "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "none",
        "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true",
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": str(MAX_CALLS_CEILING),
        "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": str(MAX_SENDS_CEILING),
    }
)
# Per project, beyond its models (plan §sizing): two publication lists, one Spring operation (two Initializr replies), and
# OSV in batches of at most 24 identities, one operation and one send each. Spring and the first list are replayed.
_PUBLICATION_REPLAYED = ("org.springframework.cloud", "spring-cloud-dependencies")
_PUBLICATION_DERIVED = {"operations": 1, "sends": 1}
_BOOT = "4.1.3"


class _Replay:
    """One in-process Gateway over the corpus, fresh run state per session."""

    def __init__(self, transport: FixtureTransport, policy: Any = _POLICY, *, start_ms: int | None = None, redis: Any = None) -> None:
        """`start_ms` starts the Gateway's clock at that instant, advancing in real time from the session's start (Task 6: a
        replay judges freshness as at capture, so the evaluation's own delay never makes a reply stale). `redis` is the
        Gateway's own tool-state client (`RedisGatewayToolStateStore.from_url`, as `build_dependency_routes` makes it): run
        state and the cache then live in that Redis instead of in memory."""
        self.transport, self.policy, self.start_ms, self.redis = transport, policy, start_ms, redis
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
            dependency_policy=policy,
            local_identity=gi.ServedIdentity(identity, gi.proof_key(_KEY)),
            dependency_attestation=da.ServedAttestation.compose(digest=identity.digest, projection=policy.projection(), hmac_key=_KEY),
        )

    @contextlib.contextmanager
    def session(self, cache: Any = None) -> Iterator[tuple[DependencyClient, Any]]:
        """The Gateway served on loopback, and a client bound to it (Task 6 reuses this). Without `redis` the run state is
        fresh and in memory; the cache is `cache` when given (a warm pass reuses the cold run's), else an empty one."""
        scripts = self.redis if self.redis is not None else InMemoryRunScripts()
        if cache is None:
            cache = self.redis if self.redis is not None else InMemoryCacheClient()
        assert self.config.dependency_attestation is not None
        offset = 0 if self.start_ms is None else self.start_ms - int(time.time() * 1000)

        def wall_ms() -> int:
            return int(time.time() * 1000) + offset

        routes = dr.DependencyRoutes(
            policy=self.policy,
            attestation=self.config.dependency_attestation,
            state=DependencyRunState(client=scripts, wall_ms=wall_ms),
            cache=DependencyCache(client=cache, wall_ms=wall_ms),
            transport=self.transport,
            fence=ReplayFence(),
        )
        server = serve_gateway(config=self.config, upstream_client=object(), dependency_routes=routes)  # type: ignore[arg-type]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield (
                DependencyClient(
                    binding=da.LaunchBinding.compose(identity_digest=routes.attestation.digest, policy=self.policy, hmac_key=_KEY),
                    settings=OptimusGatewaySettings(
                        gateway_url=f"http://127.0.0.1:{server.server_address[1]}",
                        optimus_api_key=SecretStr(_SECRET),
                        gateway_identity=routes.attestation.digest,
                    ),
                    guard=PreToolGuard.for_workspace(workspace_root=".", allowed_network_hosts=(), public_metadata_enabled=True),
                    wall_ms=wall_ms,  # the client's deadlines on the same clock as the Gateway's
                ),
                scripts,
            )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(5)

    def run(self, root: Coordinate, workspace: Mapping[Coordinate, bytes], cache: Any = None) -> dict[str, Any]:
        with self.session(cache) as (client, scripts):
            started = time.monotonic()
            run = client.open_run(session_id="capacity", mode=ExecutionMode.AGENT)
            run._explicit_left = math.inf  # measurement only: counts, not the 30 s allowance, decide this run
            run.register_closure((root,), workspace)
            stops: list[str] = []
            origins: dict[str, int] = {}
            result = ClosureSession(lambda identity: _read(run, root, workspace, identity, stops, origins)).walk((root,))
            after_models = _record(scripts, run.run_id)
            spring = run.call(MAVEN_ROUTE, "spring", {"boot_version": _BOOT}, phase="explicit", origin="listed")
            group, artifact = _PUBLICATION_REPLAYED
            publication = run.call(MAVEN_ROUTE, "publication", {"group": group, "artifact": artifact}, phase="explicit", origin="listed")
            admissible = run.osv_admissible(
                [{"group": node.group, "artifact": node.artifact, "version": node.version} for node in result.nodes]
            )
            seconds = time.monotonic() - started
        record = _record(scripts, run.run_id)
        operations, sends = int(record["ops"]), int(record["sends"])
        components = len(admissible) + (root not in workspace)  # a public root is queried by its own explicit lookup
        osv = math.ceil(components / OSV_BATCH)
        cut = any(reason.endswith("_cap") for reason in stops)
        observed = all(reply["status"] == "observed" for reply in spring["replies"].values()) and publication["status"] == "observed"
        return {
            "root": str(root),
            "replayed": {
                "model_operations": int(after_models["ops"]),
                "model_sends": int(after_models["sends"]),
                "operations": operations,  # models, the Spring operation and the replayed publication list
                "sends": sends,
                "models_read": len(result.models_read),
                "origins": dict(sorted(origins.items())),
                "spring_and_publication_observed": observed,
                "seconds": round(seconds, 2),
            },
            "nodes": len(result.nodes),
            "frontier": sorted({f.reason for f in result.frontier}),
            "complete_replay": not cut and not stops and observed,
            "stops": sorted(set(stops)),
            "derived": {
                "publication": _PUBLICATION_DERIVED,
                "osv": {"operations": osv, "sends": osv, "admissible_identities": components},
            },
            # OSV in batches of 24 (the primary shape), and one query per admissible component (the per-identity fallback).
            "cold_total": _total(operations, sends, osv),
            "cold_total_singleton_osv": _total(operations, sends, components),
        }

    def warm(self, root: Coordinate, workspace: Mapping[Coordinate, bytes], cache: Any) -> dict[str, Any]:
        """The same root again in a fresh run over the cache its cold run filled: opening the run and walking the closure,
        timed together (case 4's warm gate). Immutable models charge and send nothing warm."""
        with self.session(cache) as (client, scripts):
            started = time.monotonic()
            run = client.open_run(session_id="capacity-warm", mode=ExecutionMode.AGENT)
            run._explicit_left = math.inf
            run.register_closure((root,), workspace)
            stops: list[str] = []
            result = ClosureSession(lambda identity: _read(run, root, workspace, identity, stops, {})).walk((root,))
            seconds = time.monotonic() - started
            record = _record(scripts, run.run_id)
        return {
            "seconds": round(seconds, 3),
            "model_operations": int(record["ops"]),
            "model_sends": int(record["sends"]),
            "nodes": len(result.nodes),
            "frontier": sorted({f.reason for f in result.frontier}),
            "stops": sorted(set(stops)),
        }


def _record(scripts: Any, run_id: str) -> dict[str, str]:
    """A run's hash, from the in-memory scripts or the Redis client the Gateway used."""
    key = _run_key(run_id)
    return dict(scripts.hashes[key]) if isinstance(scripts, InMemoryRunScripts) else dict(scripts.hgetall(key))


def _warm_passes(run: Mapping[str, Any]) -> bool:
    """The warm walk reproduces the cold one (its nodes and frontier) in time, with no stop and no model send. A pinned
    input's own frontier (case 6's unmanaged conflict) is a fact of that input, not a warm failure."""
    warm = run["warm"]
    same = warm["nodes"] == run["nodes"] and warm["frontier"] == run["frontier"]
    return same and warm["seconds"] <= WARM_SECONDS and not warm["stops"] and warm["model_sends"] == 0


def _case4_root(contract: Mapping[str, Any], index: Mapping[str, Any]) -> str:
    """Case 4's web fixture: the workspace root whose body the contract pins (as the evaluator's `_gold_input_roots`)."""
    pinned = contract["selectors"]["workspace_input_body_sha256"]["web"]
    [root] = [name for name, digest in index["workspace_roots"].items() if digest == pinned]
    return root


def _total(operations: int, sends: int, osv: int) -> dict[str, int]:
    return {
        "operations": operations + _PUBLICATION_DERIVED["operations"] + osv,
        "sends": sends + _PUBLICATION_DERIVED["sends"] + osv,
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


def _read(
    run: DependencyRun,
    root: Coordinate,
    workspace: Mapping[Coordinate, bytes],
    identity: Coordinate,
    stops: list[str],
    origins: dict[str, int],
) -> PomModel:
    if identity in workspace:
        origins["local"] = origins.get("local", 0) + 1
        return project_pom(workspace[identity])  # a generated workspace descriptor is local, never fetched
    fields = {"group": identity.group, "artifact": identity.artifact, "version": identity.version, "cache_only": False}
    grant = None
    origin: Origin | None
    if identity != root:
        origin = run.model_origin(fields)  # what Task 4's call sites use
        if origin is None:
            stops.append("origin_unknown")
            raise ModelUnavailable("dependency.origin_unknown")
    elif run._binding.policy.publicly_listed(identity.group):
        origin = "listed"
    else:
        origin, grant = "direct", run.grant_direct("model", fields)  # the strict `/deps` command's one exact lookup
    origins[origin] = origins.get(origin, 0) + 1
    try:
        reply = run.call(MAVEN_ROUTE, "model", fields, phase="explicit", origin=origin, grant=grant)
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


def measure(index_path: Path, kit: Path, source: str, redis: Any = None, contract: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Each root cold then warm. With `redis` (a dedicated instance: its cache keys are cleared before every cold run),
    run state and the cache are the Gateway's own Redis client's. With `contract`, case 4's root must also walk with an
    empty frontier."""
    index = json.loads(index_path.read_text(encoding="utf-8"))
    replay = _Replay(FixtureTransport.from_corpus(index_path, kit), redis=redis)
    workspace = _workspace(index, kit)
    roots = [*workspace, *(parse_coordinate(text) for text in index["pinned_roots"])]
    runs = []
    for root in roots:
        if redis is not None:
            for key in redis.scan_iter(match=f"{PREFIX}*"):
                redis.delete(key)
        cache = redis if redis is not None else InMemoryCacheClient()
        run = replay.run(root, workspace, cache)
        run["warm"] = replay.warm(root, workspace, cache)
        runs.append(run)
    complete = [run for run in runs if run["complete_replay"]]
    warm_ok = bool(complete) and all(_warm_passes(run) for run in complete)
    case4: dict[str, Any] | None = None
    if contract is not None:
        name = _case4_root(contract, index)
        [run4] = [run for run in runs if run["root"] == name]
        case4 = {"root": name, "nodes": run4["nodes"], "frontier": run4["frontier"], "warm_seconds": run4["warm"]["seconds"]}
        case4["passes"] = run4["complete_replay"] and not run4["frontier"] and _warm_passes(run4)
    return {
        "schema": SCHEMA if redis is None else SCHEMA_REDIS,
        "source": f"git:{source}",
        "corpus_index_sha256": "hex:" + hashlib.sha256(index_path.read_bytes()).hexdigest(),
        "mode": "gateway_routes_loopback_unindexed_fixture_replay" + ("" if redis is None else "_tool_state_redis"),
        "modes_not_qualified": ["indexed (Task 4)", "host /deps and DEPS: paths (Tasks 4-5)", "live upstream"],
        "warm_gate": {
            "rule": (
                f"every complete root warm: open and walk within {WARM_SECONDS:g} s, the cold walk's nodes and frontier, no stop,"
                " no model send; case 4's root (the contract's web fixture) also with an empty frontier"
            ),
            "case4": case4,
            "verdict": "PASS" if warm_ok and (case4 is None or case4["passes"]) else "FAIL",
            "slowest_seconds": max((run["warm"]["seconds"] for run in complete), default=None),
        },
        "rule": "min(ceiling, ceil(1.25 x largest complete cold run)) per counter",
        "ceilings": {"operations": MAX_CALLS_CEILING, "sends": MAX_SENDS_CEILING},
        "runs": runs,
        "batched_osv": _caps(complete, "cold_total"),
        "singleton_osv": _caps(complete, "cold_total_singleton_osv"),
        "incomplete_runs": [run["root"] for run in runs if not run["complete_replay"]],
        "policy": {"public_groups": sorted(_POLICY.public_groups), "private_groups": [], "allow_direct_coordinate": True},  # type: ignore[union-attr]
        "replayed_beyond_models": {
            "spring": f"boot {_BOOT}: capabilities and dependencies",
            "publication": ":".join(_PUBLICATION_REPLAYED),
        },
        # Counted, not sent through the routes in this replay: stated so the operator sees which numbers are derived.
        "not_replayed": {
            "publication": {**_PUBLICATION_DERIVED, "why": "the corpus holds one publication list; the plan's shape has two"},
            "osv": {
                "rule": "ceil(admissible components / 24) batched, or one per admissible component",
                "why": "the corpus holds no OSV request bodies, so OSV replies cannot be matched",
            },
            "excluded": ["retries", "OSV continuation pages"],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kit", type=Path, required=True, help="the round-145 kit holding corpus bodies under live/")
    parser.add_argument("--index", type=Path, default=Path("reports/plan12-memory-m5a/corpus-index.json"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--source", required=True, help="the full commit the replay ran on")
    parser.add_argument("--redis-url", help="a dedicated tool-state Redis (released for Task 7): its cache keys are cleared")
    parser.add_argument("--contract", type=Path, help="the case contract, naming case 4's web fixture body")
    args = parser.parse_args(argv)
    redis = None
    if args.redis_url:
        from optimus_gateway.tool_state import RedisGatewayToolStateStore

        redis = RedisGatewayToolStateStore.from_url(args.redis_url).redis_client  # the client build_dependency_routes uses
    contract = json.loads(args.contract.read_text(encoding="utf-8")) if args.contract else None
    result = measure(args.index, args.kit, args.source, redis, contract)
    args.out.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    summary = {key: result[key] for key in ("batched_osv", "singleton_osv", "warm_gate")}
    sys.stdout.write(json.dumps(summary) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
