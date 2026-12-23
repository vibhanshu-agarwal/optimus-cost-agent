"""The fresh corpus of Plan 12.18 (Task 10) and the warm walk of its graph (Task 11).

`capture` reads what the held-out questions need from start.spring.io and Maven Central, once, under one released set of caps, with
M5a-1's guard and verified reader. `timing` walks the graph workspace over that corpus through the Gateway routes, cold and warm.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from context_engine.dependency import ModelUnavailable, walk_maven_closure
from context_engine.maven_model import Coordinate, PomModel, parse_coordinate, project_pom
from tools.plan12_memory import m5a2_evaluate as ev2
from tools.plan12_memory import m5a2_qualify as qualify
from tools.plan12_memory import m5a_probe as probe
from tools.plan12_memory.m5a_evaluate import Refused, write_canonical
from tools.plan12_memory.m5a_probe import INITIALIZR_JSON, Guard, Stop

CAPTURE_SCHEMA: Final = "plan12-memory-m5a2.capture.v1"
HOSTS: Final = ("repo1.maven.org", "start.spring.io")
MAX_SENDS: Final = 800
MAX_SECONDS: Final = 1200.0
MIN_INTERVAL: Final = 0.25
PAUSES: Final = (2.0, 10.0)  # before a second and a third try
CAPTURED: Final = "live/probe-1"  # below the kit: where the evaluator looks for a workspace's own descriptor
BOOT: Final = "org.springframework.boot"
CLOUD_BOM: Final = "org.springframework.cloud:spring-cloud-dependencies"
TRAIN: Final = b"mapped-train"  # in the cloud workspace, where the capture writes the version


def _workspaces(poms: Sequence[Path]) -> tuple[dict[Coordinate, bytes], str]:
    """Our own workspace descriptors by identity, and the one Boot version their parents name."""
    found, boots = {}, set()
    for path in poms:
        data = path.read_bytes()
        model = project_pom(data)
        if model.parent is None or (model.parent.group, model.parent.artifact) != (BOOT, "spring-boot-starter-parent"):
            raise Refused(f"{path.name}: its parent is not Boot's")
        found[parse_coordinate(f"{model.group}:{model.artifact}:{model.version}")] = data
        boots.add(str(model.parent.version))
    if len(found) != len(poms) or len(boots) != 1 or b"".join(found.values()).count(TRAIN) != 1:
        raise Refused("the workspaces are not distinct projects on one Boot version, one of them on the mapped train")
    return found, boots.pop()


def _page(guard: Guard, url: str, accept: str) -> bytes:
    reply = guard.send("GET", url, accept=accept, purpose="page")
    if reply.status != 200:
        raise Stop(f"status_{reply.status} {url}")
    return reply.body


def _mapped(workspaces: Mapping[Coordinate, bytes], boot: str, guard: Guard) -> dict[Coordinate, bytes]:
    """The pages an advice asks for, first: what they do not give costs three requests and no crawl. Then the workspaces, with the
    train that Initializr maps to this Boot version written in: an advice on another train would ask for that one's files too."""
    _page(guard, "https://start.spring.io/", INITIALIZR_JSON)
    mapping = json.loads(_page(guard, f"https://start.spring.io/dependencies?bootVersion={boot}", INITIALIZR_JSON))
    group, artifact = CLOUD_BOM.split(":")
    _page(guard, f"{probe.CENTRAL}/{group.replace('.', '/')}/{artifact}/maven-metadata.xml", "application/xml")
    train = parse_coordinate(f"{CLOUD_BOM}:{mapping['boms']['spring-cloud']['version']}").version
    return {root: data.replace(TRAIN, train.encode()) for root, data in workspaces.items()}


def crawl(workspaces: Mapping[Coordinate, bytes], boot: str, guard: Guard) -> dict[str, dict[str, Any]]:
    """The starter that Boot 4 renamed the web one to; then the runtime closure of each workspace. No file is asked for twice."""
    reader = probe.CentralReader(guard, workspaces)
    kept: dict[Coordinate, PomModel] = {}

    def read(identity: Coordinate) -> PomModel:
        if identity not in kept:
            kept[identity] = reader(identity)
        return kept[identity]

    read(parse_coordinate(f"{BOOT}:spring-boot-starter-webmvc:{boot}"))
    walks = {}
    for root in workspaces:
        walk = walk_maven_closure((root,), read)
        walks[str(root)] = {
            "nodes": len(walk.nodes),
            "frontier": [{"reason": stop.reason, "subject": stop.subject} for stop in walk.frontier],
        }
        if reader.stopped or not walk.nodes:
            raise Stop(f"{root}: {reader.stopped or 'not read'}")
    return walks


def _patient(transport: probe.Transport, tried: list[str], sleep: Callable[[float], None]) -> probe.Transport:
    """``transport`` with up to three tries of one request that the network or a server error cut off, each named in ``tried``: the
    collection is released once, and one lost connection in hundreds would end it."""

    def send(method: str, url: str, headers: Mapping[str, str], body: bytes | None, deadline: float, limit: int) -> probe.Reply:
        for pause in PAUSES:
            try:
                reply = transport(method, url, headers, body, deadline, limit)
                if reply.status < 500:
                    return reply
                fault = f"status_{reply.status}"
            except Stop as stop:
                if not stop.reason.startswith("transport_"):
                    raise
                fault = stop.reason
            tried.append(f"{fault} {url}")
            sleep(pause)
        return transport(method, url, headers, body, deadline, limit)

    return send


def capture(poms: Sequence[Path], kit: Path, transport: probe.Transport, release: str, **guarded: Any) -> dict[str, Any]:
    """One released collection into a fresh kit. The record is written whatever cuts the run short; the index only when nothing did.
    ``complete`` says that no walk stopped short either: a workspace that does can lose a starter without another collection."""
    if not release:
        raise Refused("the capture names no release")
    workspaces, boot = _workspaces(poms)
    output = probe.fresh(kit / CAPTURED)
    tried: list[str] = []
    transport = _patient(transport, tried, guarded.get("sleep", time.sleep))
    guard = Guard(transport, HOSTS, MAX_SENDS, MAX_SECONDS, MIN_INTERVAL, output / "bodies", **guarded)
    record: dict[str, Any] = {"schema": CAPTURE_SCHEMA, "release": release, "boot": boot, "stopped": "cut short", "complete": False}
    try:
        workspaces = _mapped(workspaces, boot, guard)
        digests = record["workspace_roots"] = probe.workspace_digests(workspaces)
        for root, data in workspaces.items():
            (output / "bodies" / digests[str(root)].removeprefix("hex:")).write_bytes(data)
        record["walks"] = crawl(workspaces, boot, guard)
        record["stopped"] = None
        record["complete"] = not any(walk["frontier"] for walk in record["walks"].values())
    except (Stop, ModelUnavailable, ValueError, KeyError, TypeError) as error:  # a refused send, or a page that is not what it should be
        record["stopped"] = f"{type(error).__name__}: {error}"
    finally:
        record |= {"sends": guard.sends, "exchanges": guard.exchanges, "tried_again": tried}
        write_canonical(output / "capture.json", record)
    if record["stopped"] is None:
        rows = [
            {
                "body_path": f"{CAPTURED}/bodies/{row['body_sha256'].removeprefix('hex:')}",
                "location": row.get("location"),
                "phase": "capture",
                **{key: row[key] for key in ("body_sha256", "content_type", "method", "n", "started_utc", "status", "url")},
            }
            for row in guard.exchanges
        ]
        write_canonical(kit / "corpus-index.json", {"schema": ev2.INDEX_SCHEMA, "workspace_roots": digests, "exchanges": rows})
    return record


def timing(loaded: ev2.Verified) -> dict[str, Any]:
    """The graph question's workspace walked through the Gateway's own routes over the verified corpus: once cold, then again over
    the cache that walk filled, in a new run. The second one is the warm time."""
    from optimus_gateway.dependency_cache import InMemoryCacheClient
    from optimus_gateway.dependency_fixture import FixtureTransport
    from optimus_security.dependency_policy import parse_policy
    from tools.plan12_memory import m5a_capacity as capacity
    from tools.plan12_memory import m5a_evaluate as m5a1

    root = qualify.graph_question(loaded)["inputs"]["corpus_root"]
    transport = FixtureTransport(exchanges=ev2.corpus_exchanges(loaded), label="m5a2 timing")
    replay = capacity._Replay(transport, parse_policy(dict(m5a1._APPROVED_POLICY)))
    cache = InMemoryCacheClient()
    workspace = {parse_coordinate(root): loaded.roots[root]}
    cold, warm = (replay.warm(parse_coordinate(root), workspace, cache) for _run in range(2))
    whole = not warm["stops"] and not warm["model_sends"] and (warm["nodes"], warm["frontier"]) == (cold["nodes"], cold["frontier"])
    return {
        "schema": qualify.TIMING_SCHEMA,
        "candidate": qualify.candidate(loaded.repository),
        "corpus_index_sha256": loaded.contract["corpus_index_sha256"],
        "root": root,
        "nodes": warm["nodes"],
        "frontier": warm["frontier"],
        "warm_seconds": warm["seconds"],
        "cold": cold,
        "warm": warm,
        "passed": whole and not warm["frontier"] and 0 < warm["seconds"] <= qualify.WARM_SECONDS,
    }


def main(argv: Sequence[str] | None = None, transport: Callable[[], probe.Transport] = probe.http_transport) -> int:
    parser = argparse.ArgumentParser(prog="m5a2_fresh", description=__doc__.splitlines()[0] if __doc__ else None)
    phases = parser.add_subparsers(dest="phase", required=True)
    live = phases.add_parser("capture")
    live.add_argument("--workspace", type=Path, action="append", required=True)
    live.add_argument("--kit", type=Path, required=True)
    live.add_argument("--release", required=True, help="the operator's words and their date")
    walk = phases.add_parser("timing")
    for name in ("manifest", "contract", "kit", "output"):
        walk.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.phase == "timing":
        if args.output.exists():
            raise Refused(f"{args.output} exists: every run writes a fresh record")
        report = timing(ev2.load(args.manifest, args.contract, args.kit, Path.cwd()))
        write_canonical(args.output, report)
        print(json.dumps({key: report[key] for key in ("nodes", "frontier", "warm_seconds", "passed")}))
        return 0 if report["passed"] else 1
    if changed := ev2._changed_files(Path.cwd()):
        raise Refused(f"the capture runs committed code only: {changed}")
    head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    record = capture(args.workspace, args.kit, transport(), f"{args.release} (code at {head})")
    print(json.dumps({key: record.get(key) for key in ("sends", "stopped", "complete", "walks", "tried_again")}))
    return 0 if record["complete"] else 1


if __name__ == "__main__":
    sys.exit(main())
