"""Plan 12.17 Task 6 (M5a) evaluation driver, control V1:

    python -m tools.plan12_memory.m5a_evaluate --phase {rehearsal,qualification} --contract <case contract> --kit <round-145 kit>
        --output <fresh path>

run from the repository root. `--kit` is a recorded deviation from the plan's command: the case contract names no paths, and the
corpus bodies live in the round-145 kit.

The evaluation manifest (`tests/fixtures/plan12_memory_m5a/evaluation-manifest.json`) pins every public input by digest: the case
contract, the rehearsal twin, the case shapes, the frontier witness, the corpus index, the synthetic controls and the shape
checker's blob. Custody faults are separate gates: `substituted` (a digest that differs) and `corpus_malformed` (a body or index
row that is missing or does not parse).

Each twin case is replayed through the production producers: an in-process Gateway over the captured corpus only (the CP1 replay
plumbing, with the approved caps and the 30-second explicit allowance, no capacity override), the host's dependency client, and the
walker in waves as the service runs it. The product's typed result is projected into the case's gold shape and compared with the
case's expected record. Every scored field carries its provenance (the corpus exchanges it rests on) and its credit is computed per
assertion: only corpus exchanges earn `live` credit, a synthetic control earns `mechanism` credit only.

`rehearsal` never opens the gold. It verifies custody, replays every twin case, fuzzes the comparator (each mutation must trip the
gate its field belongs to) and exits nonzero on any required failure. `qualification` (Task 8, once) rehearses every public control
first, writes the opening record durably, then reads the gold once, verifies its digest, parses it strictly, runs the shape guard
(a mismatch spends the opening and fails) and scores.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import functools
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NoReturn

from tools.plan12_memory import m5a_codec as codec
from tools.plan12_memory import m5a_shape as shape

REHEARSAL_SCHEMA: Final = "plan12-memory-m5a.driver-rehearsal.v1"
MANIFEST_SCHEMA: Final = "plan12-memory-m5a.evaluation-manifest.v1"
MANIFEST: Final = Path("tests/fixtures/plan12_memory_m5a/evaluation-manifest.json")
TWIN_SCHEMA: Final = "plan12-memory-m5a.gold.v1.twin"
CONTROL_SCHEMA: Final = "plan12-memory-m5a.control.v1"
REPAIR_PINS: Final = ("index_convention", "d3_exceptions", "d3_derived")  # pinned beside twin v3 (operator approval 2026-12-09)
ADDED_TWIN_KEYS: Final = ("mirrors", "inputs", "mirror_metadata")  # a mirror's own keys; the shape and the comparison exclude them
CENTRAL: Final = "https://repo1.maven.org/maven2/"

# The gate each graph field belongs to: a mutation of that field must trip that gate, any other failure does not count.
GRAPH_GATES: Final = {
    "root": "coordinate",
    "coordinates": "coordinate",
    "edges": "edges",
    "runtime_scope_on_compile_edges": "edges",
    "paths": "paths",
    "frontier": "frontier",
    "coverage": "completeness",
    "note_subjects": "notes",
    "runtime_dependency_count": "counts",
    "evidence": "provenance",
    "input_pom_sha256": "substituted",
    "encoding": "encoding",
}
NOTE_KEYS: Final = {"non_explicit_profile": "non_explicit_profiles", "declares_repositories": "repositories"}
# Plan 12.18 (#871) split the product's two note markers into kinds; this historical evaluator reads each kind as the marker it
# succeeds, so its scoring is unchanged. Profile kinds name `<POM>:<profile>`, the others the POM.
LEGACY_MARKER: Final = {
    "non_explicit_profile": "non_explicit_profile",
    "declares_repositories": "declares_repositories",
    "profile_inactive": "non_explicit_profile",
    "profile_default": "non_explicit_profile",
    "profile_conditional": "non_explicit_profile",
    "profile_inputs": "non_explicit_profile",
    "profile_repositories": "declares_repositories",
    "repositories": "declares_repositories",
}


def legacy_note(note: str) -> tuple[str, str] | None:
    """A product note as (M5a-1 marker, subject POM identity), or None for a marker M5a-1 has no place for."""
    kind, _, rest = note.partition(":")
    marker = LEGACY_MARKER.get(kind)
    if marker is None:
        return None
    return marker, rest.rsplit(":", 1)[0] if kind.startswith(("non_explicit_profile", "profile_")) else rest


class Refused(SystemExit):
    """An input, checkout or custody condition the driver will not go past."""


class Unprojected(Exception):
    """The product produced something the case's gold shape has no place for: never silently dropped."""


# --- canonical bytes and strict JSON ------------------------------------------------------------------------------------------


def canonical(value: Any) -> bytes:
    return (json.dumps(value, indent=1, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")


def write_canonical(path: Path, value: Any) -> bytes:
    """Write `value` as canonical sorted-key JSON and prove it round-trips: read back, re-serialized, the same bytes."""
    data = canonical(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if canonical(json.loads(path.read_bytes())) != data:
        raise Refused(f"{path} does not round-trip as canonical JSON")
    return data


def sha256(data: bytes) -> str:
    return "hex:" + hashlib.sha256(data).hexdigest()


def strict_json(data: bytes) -> Any:
    """JSON with no duplicate key and no NaN or infinity; raises ValueError otherwise (a parser failure is its own gate)."""

    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [key for key, _ in items]
        if len(set(keys)) != len(keys):
            raise ValueError("a duplicate key")
        return dict(items)

    def constant(name: str) -> Any:
        raise ValueError(f"a non-JSON constant {name}")

    return json.loads(data.decode("utf-8"), object_pairs_hook=pairs, parse_constant=constant)


def _git(repository: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, check=True).stdout.strip()


# --- custody ------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Loaded:
    manifest: Mapping[str, Any]
    contract: Mapping[str, Any]
    twin: Mapping[str, Any]
    shapes: Mapping[str, Any] | None
    witness: Mapping[str, Any]
    index: Mapping[str, Any]
    controls: Mapping[str, Mapping[str, Any]]
    kit: Path
    custody: Mapping[str, str]  # check -> "PASS" or the failing gate's reason
    independent: Mapping[str, Any] = field(default_factory=dict)  # v4.9 section 8: the Claude-side records and controls
    repair: Mapping[str, Any] = field(default_factory=dict)  # round 152's approved index convention and D3 lists (v4.14, v4.16)


def _pinned(repository: Path, entry: Mapping[str, Any], label: str, custody: dict[str, str]) -> Any:
    """The file an entry pins, checked against its digest: `substituted` on a mismatch, `corpus_malformed` if unreadable."""
    path = repository / entry["path"]
    try:
        data = path.read_bytes()
    except OSError:
        custody[label] = "corpus_malformed: missing"
        return None
    if sha256(data) != entry["sha256"]:
        custody[label] = "substituted"
        return None
    try:
        value = strict_json(data)
    except ValueError:
        custody[label] = "corpus_malformed: not strict JSON"
        return None
    custody[label] = "PASS"
    return value


def _kit_control(kit: Path, entry: Mapping[str, Any], label: str, custody: dict[str, str]) -> Any:
    """A synthetic control pinned by `kit_path`, relative to the folder that holds the sealed kit (round 150's released
    bundle sits beside it). The controls stay out of the repository: their Maven `.sha1` replies are bare hex the local
    secret scan flags, and their approved bytes may not change (operator, 2026-12-08)."""
    rel = entry.get("kit_path")
    if set(entry) != {"kit_path", "sha256"} or not isinstance(rel, str) or Path(rel).is_absolute() or ".." in Path(rel).parts:
        custody[label] = "corpus_malformed: not a kit-pinned control"
        return None
    return _pinned(kit.parent, {"path": rel, "sha256": entry["sha256"]}, label, custody)


def load(contract_path: Path, kit: Path, repository: Path) -> Loaded:
    manifest = strict_json((repository / MANIFEST).read_bytes())
    if manifest.get("schema") != MANIFEST_SCHEMA:
        raise Refused(f"{MANIFEST} is not {MANIFEST_SCHEMA}")
    if contract_path.resolve() != (repository / manifest["contract"]["path"]).resolve():
        raise Refused("--contract is not the manifest's case contract")
    custody: dict[str, str] = {}
    contract = _pinned(repository, manifest["contract"], "contract", custody)
    twin = _pinned(repository, manifest["twin"], "twin", custody)
    witness = _pinned(repository, manifest["frontier_witness"], "frontier_witness", custody)
    index = _pinned(repository, manifest["corpus_index"], "corpus_index", custody)
    shapes = _pinned(repository, manifest["case_shapes"], "case_shapes", custody) if manifest.get("case_shapes") else None
    if shapes is None and not manifest.get("case_shapes"):
        custody["case_shapes"] = "UNRUN: not pinned yet (Codex round 150)"
    controls = {name: _kit_control(kit, entry, f"control {name}", custody) for name, entry in sorted(manifest.get("controls", {}).items())}
    independent = {
        name: _kit_control(kit, entry, f"independent {name}", custody) for name, entry in sorted(manifest.get("independent", {}).items())
    }
    if any(manifest.get(key) for key in REPAIR_PINS) and not all(manifest.get(key) for key in REPAIR_PINS):
        raise Refused("the manifest pins part of the repair set: " + ", ".join(REPAIR_PINS) + " go together")
    repair = {key: _pinned(repository, manifest[key], key, custody) for key in REPAIR_PINS if manifest.get(key)}
    if None in (contract, twin, witness, index, *repair.values()):
        raise Refused("custody: " + json.dumps({k: v for k, v in custody.items() if v != "PASS"}, sort_keys=True))
    if (
        index["schema"] != "plan12-memory-m5a.corpus-index.v1"
        or "hex:" + manifest["corpus_index"]["sha256"].removeprefix("hex:") != contract["corpus_index_sha256"]
    ):
        raise Refused("the corpus index is not the one the case contract pins")
    if twin.get("schema") != TWIN_SCHEMA:
        raise Refused("the twin is not a gold-shaped twin")
    blob = _git(repository, "rev-parse", "HEAD:tools/plan12_memory/m5a_shape.py")
    custody["shape_checker"] = "PASS" if f"git:{blob}" == manifest["shape_checker"] else "substituted"
    codec_blob = _git(repository, "rev-parse", "HEAD:tools/plan12_memory/m5a_codec.py")  # Task 8 design v2, Fable finding 3
    custody["codec"] = "PASS" if f"git:{codec_blob}" == manifest.get("codec") else "substituted"
    custody.update(_corpus(index, kit))
    custody.update(_body_sets(index, witness, kit))
    if repair:
        d3_unrun(twin, repair)  # G6 and G4 refuse at load
    kept = {k: v for k, v in controls.items() if v is not None}
    pinned = {k: v for k, v in independent.items() if v is not None}
    return Loaded(manifest, contract, twin, shapes, witness, index, kept, kit, custody, pinned, repair)


def _corpus(index: Mapping[str, Any], kit: Path) -> dict[str, str]:
    """Every indexed body present, with its digest: one result per fault class."""
    substituted = malformed = 0
    for row in index["exchanges"]:
        if not isinstance(row, dict) or not {"method", "url", "status", "started_utc", "body_sha256"} <= set(row):
            malformed += 1
            continue
        if row.get("body_path") is None:
            continue
        try:
            body = (kit / row["body_path"]).read_bytes()
        except OSError:
            malformed += 1
            continue
        substituted += sha256(body) != row["body_sha256"]
    return {
        "corpus_bodies": "PASS" if not substituted else f"substituted: {substituted}",
        "corpus_rows": "PASS" if not malformed else f"corpus_malformed: {malformed}",
    }


def body_set_digest(digests: Sequence[str]) -> str:
    """The frontier witness's body-set encoding: unique bare lowercase digests, sorted, one per line with a final LF."""
    lines = sorted({d.removeprefix("hex:").lower() for d in digests})
    return sha256("".join(f"{line}\n" for line in lines).encode("utf-8"))


def _body_sets(index: Mapping[str, Any], witness: Mapping[str, Any], kit: Path) -> dict[str, str]:
    """Each witnessed input digest is a corpus body (a frontier witness naming an absent body is a substitution)."""
    present = {row["body_sha256"] for row in index["exchanges"] if isinstance(row, dict) and row.get("body_path")}
    present |= set(index.get("workspace_roots", {}).values())
    out = {}
    for case_id, case in sorted(witness["cases"].items()):
        named = case.get("input_witness_sha256", [])
        digests = list(named.values()) if isinstance(named, dict) else list(named)
        missing = [d for d in digests if d not in present]
        out[f"witness {case_id} inputs"] = "PASS" if not missing else f"substituted: {len(missing)} absent"
    return out


# --- replay -------------------------------------------------------------------------------------------------------------------


def _pom_url(identity: Any) -> str:
    return f"{CENTRAL}{identity.group.replace('.', '/')}/{identity.artifact}/{identity.version}/{identity.artifact}-{identity.version}.pom"


@dataclass(frozen=True)
class GraphReplay:
    result: Any  # context_engine.dependency.ClosureResult
    stops: tuple[str, ...]
    provenance: Mapping[str, Mapping[str, Any]]  # model -> its corpus exchange (url, body digest, started_utc) or workspace root
    reads: tuple[str, ...] = ()  # every identity the host's reader was asked for, in order, over all waves (cache hits included)
    scope: tuple[str, ...] = ()  # the effective-scope gate's failures on this replay (v4.10 Q1, v4.12)


def replay_root(loaded: Loaded, root_text: str) -> GraphReplay:
    """The walker over a root, as the service runs it (waves until no newly nameable identity), through the corpus only. A root
    the corpus index lists as a workspace root (a generated fixture) is read locally, as a workspace descriptor is."""
    from context_engine.dependency import ClosureSession, FrontierStop
    from context_engine.maven_model import parse_coordinate
    from optimus.guardrails.permissions import ExecutionMode
    from optimus_gateway.dependency_fixture import FixtureTransport
    from optimus_security.dependency_policy import parse_policy
    from tools.plan12_memory import m5a_capacity as capacity

    policy = parse_policy({**_APPROVED_POLICY, "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true"})  # the `/deps` lookup path
    transport = FixtureTransport.from_corpus(loaded.kit / "seal" / "corpus-index.json", loaded.kit)
    root = parse_coordinate(root_text)
    workspace = capacity._workspace(loaded.index, loaded.kit) if root_text in loaded.index.get("workspace_roots", {}) else {}
    replay = capacity._Replay(transport, policy)
    stops: list[str] = []
    reads: list[str] = []

    def read(identity: Any) -> Any:
        reads.append(str(identity))
        return capacity._read(run, root, workspace, identity, stops, {})

    with replay.session() as (client, _scripts):
        run = client.open_run(session_id="m5a-evaluate", mode=ExecutionMode.AGENT)
        run.register_closure((root,), workspace)
        walker = ClosureSession(read)
        read_before = -1
        while True:
            stops.clear()
            result = walker.walk((root,))
            if "origin_unknown" not in stops or len(result.models_read) == read_before:
                break
            read_before = len(result.models_read)
        inventory = walker.inventory(root)
    managed_by = (
        None
        if isinstance(inventory, FrontierStop)
        else {(d.group, d.artifact, d.type, d.classifier): d.managed_by for d in inventory.declarations}
    )
    rows = {row["url"]: row for row in loaded.index["exchanges"] if row.get("method") == "GET" and row.get("body_path")}
    local = {str(name): {"workspace_root_sha256": digest} for name, digest in loaded.index.get("workspace_roots", {}).items()}
    provenance = {}
    for model in result.models_read:
        row = rows.get(_pom_url(model))
        if row is None and str(model) in local and model in workspace:
            provenance[str(model)] = local[str(model)]
            continue
        if row is None:
            raise Unprojected(f"a model read with no corpus exchange: {model}")
        provenance[str(model)] = {"url": row["url"], "body_sha256": row["body_sha256"], "started_utc": row["started_utc"]}
    root_pom = workspace[root] if root in workspace else _corpus_body(loaded, rows.get(_pom_url(root)))
    scope = (
        tuple(scope_invariant(result.edges, root, root_pom, managed_by))
        if root_pom is not None
        else ("scope_invariant: root model unread",)
    )
    return GraphReplay(result, tuple(sorted(set(stops))), provenance, tuple(reads), scope)


def _corpus_body(loaded: Loaded, row: Mapping[str, Any] | None) -> bytes | None:
    """A corpus exchange's body, digest-checked against its row; None when there is no such exchange."""
    if row is None:
        return None
    data = (loaded.kit / row["body_path"]).read_bytes()
    if sha256(data) != row["body_sha256"]:
        raise Refused(f"corpus body digest mismatch: {row['url']}")
    return data


def summarize(replay: GraphReplay) -> dict[str, Any]:
    """What the input-only predicates read: product output only, as plain values (a digest of it goes into the report)."""
    result = replay.result
    return {
        "runtime_dependencies": len({node for node in result.nodes if node not in result.roots}),
        "frontier": sorted([stop.reason, stop.subject] for stop in result.frontier),
        "conflicts": sorted([":".join(c.key), sorted(c.versions)] for c in result.conflicts),
        "stops": list(replay.stops),
        "notes": len(result.notes),
        "coverage": "incomplete" if result.notes or result.frontier else "complete",
        "reads": sorted(set(replay.reads)),
        "pruned": sorted(map(str, result.pruned)),
        "scope_invariant": list(replay.scope),
    }


_APPROVED_POLICY: Final = {  # .env.gateway.example's reviewed policy; caps 320/800 by the operator's Task 7 decision (2026-12-10)
    "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED": "true",
    "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS": "repo1.maven.org,start.spring.io,api.osv.dev",
    "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS": "org.springframework.boot,org.springframework.cloud",
    "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS": "none",
    "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "false",
    "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN": "320",
    "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN": "800",
}


def project_graph(replay: GraphReplay, target: str | None, encoding: str) -> dict[str, Any]:
    """The product's closure in the twin's graph shape: coordinates indexed from zero with the root first, edges as (source,
    target, scope), paths as coordinate indices, notes by subject. Anything the shape has no place for raises Unprojected."""
    result = replay.result
    if any(stop.endswith("_cap") or stop == "limit" for stop in replay.stops):
        raise Unprojected("a cap or deadline cut")  # a cut replay never passes (gate `cut`)
    if replay.scope:
        raise Unprojected("scope_invariant")  # fail closed for every case this replay backs (v4.10 Q1)
    [root] = result.roots
    others = sorted(str(node) for node in result.nodes if node != root)
    coordinates = [str(root), *others]
    at = {text: i for i, text in enumerate(coordinates)}
    edges = sorted([at[str(e.source)], at[str(e.target)], e.scope] for e in result.edges)
    notes: dict[str, set[str]] = {}
    for note in result.notes:
        legacy = legacy_note(note)
        if legacy is None:
            raise Unprojected(f"a note the shape has no place for: {note.partition(':')[0]}")
        marker, subject = legacy
        notes.setdefault(NOTE_KEYS[marker], set()).add(subject)
    if result.frontier or result.conflicts:
        raise Unprojected("a frontier or conflict: its shape comes with the round-150 case shapes")
    record: dict[str, Any] = {
        "root": str(root),
        "coordinates": coordinates,
        "edges": edges,
        "runtime_dependency_count": len(others),
        "runtime_scope_on_compile_edges": [],
        "frontier": [],
        "coverage": "incomplete" if result.notes or result.frontier else "complete",
        "note_subjects": {key: sorted(subjects) for key, subjects in sorted(notes.items())},
        "evidence": "captured_public_models",
        "input_pom_sha256": sorted({entry["body_sha256"] for entry in replay.provenance.values()}),
        "encoding": encoding,
    }
    if target is not None:
        from context_engine.maven_model import parse_coordinate

        found = [
            [at[str(path[0].source)], *(at[str(edge.target)] for edge in path)] for path in _all_paths(result, {parse_coordinate(target)})
        ]
        record["paths"] = {
            "all_for_target": sorted(found),
            "direct": next((p for p in found if len(p) == 2), []),
            "multi_hop": next((p for p in found if len(p) > 2), []),
        }
    return record


# --- effective-scope gate (design v4.10 Q1, v4.11 Q1') -----------------------------------------------------------------------

# Maven's transitive-scope table (incoming edge's effective scope, governing scope), coded here, never imported from the walker.
_MAVEN_TRANSITIVE: Final = {
    ("compile", "compile"): "compile",
    ("compile", "runtime"): "runtime",
    ("runtime", "compile"): "runtime",
    ("runtime", "runtime"): "runtime",
}


def scope_invariant(
    edges: Sequence[Any], root: Any, root_pom: bytes, managed_by: Mapping[tuple[str, str, str, str], str | None] | None
) -> list[str]:
    """Failures for each retained edge declared `test` or `provided`: such an edge is kept only by a root direct declaration, so
    its effective scope must be the table's result for that declaration's governing scope. That is its literal scope, else the
    root descriptor's own literal management of the key, else `compile` when `managed_by` (the root inventory's `managed_by` per
    key) shows that no other model manages it. A declaration missing from the root descriptor, a property in a scope, a scope
    managed outside the root descriptor, or an unreadable inventory (`managed_by` None) fails closed; nothing guesses. When a
    source's incoming edges disagree, any of them may give the result (named looseness: the typed result does not record which
    edge expanded the source)."""
    from context_engine.maven_model import project_pom

    def keyed(dependencies: Iterable[Any]) -> dict[tuple[str, str, str, str], str | None]:
        return {(d.group, d.artifact, d.type or "jar", d.classifier or ""): d.scope for d in dependencies if d.scope != "import"}

    model = project_pom(root_pom)
    direct, managed = keyed(model.dependencies), keyed(model.dependency_management)
    failures: list[str] = []
    for edge in edges:
        if edge.declared_scope not in ("test", "provided"):
            continue
        name = f"{edge.source}->{edge.target}"
        key = (edge.target.group, edge.target.artifact, edge.type, edge.classifier)
        if key in direct and direct[key] is None and key not in managed and (managed_by is None or managed_by.get(key) is not None):
            failures.append(f"scope_invariant: governing scope managed outside the root descriptor: {name}")
            continue
        governing = (direct[key] or managed.get(key) or "compile") if key in direct else "${"
        if "${" in governing:
            failures.append(f"scope_invariant: governing scope unreadable: {name}")
            continue
        incoming = {e.scope for e in edges if e.target == edge.source}
        if edge.source == root or not incoming:
            failures.append(f"scope_invariant: no incoming edge: {name}")
            continue
        allowed = {_MAVEN_TRANSITIVE.get((scope, governing)) for scope in incoming} - {None}
        if edge.scope not in allowed:
            failures.append(f"scope_invariant: {name} is {edge.scope}, expected one of {sorted(allowed) or ['dropped']}")
    return failures


# --- mirror replay (design v4 R1) ---------------------------------------------------------------------------------------------


def _control_path(loaded: Loaded, name: str) -> Path:
    return loaded.kit.parent / loaded.manifest["controls"][name]["kit_path"]


def _central_groups(urls: Iterable[str]) -> list[str]:
    """The Maven groups a set of Central URLs serves (a synthetic control's are listed for its replay only: mechanism credit)."""
    return sorted({".".join(url[len(CENTRAL) :].split("/")[:-3]) for url in urls if url.startswith(CENTRAL)})


def mirror_controls(case: Mapping[str, Any]) -> list[str]:
    """A synthetic mirror's controls; a mirror that also names corpus bodies is refused (its credit would be mixed)."""
    inputs = case.get("inputs")
    if not isinstance(inputs, dict) or inputs.get("corpus") or not inputs.get("controls"):
        raise Unprojected("a mirror whose inputs are not synthetic controls only")
    return list(inputs["controls"])


def _logged_transport(exchanges: Mapping[tuple[str, str, str], Any], log: list[tuple[str, str, str]]) -> Any:
    """The fixture transport, recording each exchange key it is asked for before answering (or refusing) it."""
    from optimus_gateway.dependency_fixture import FixtureTransport, _request_digest

    @dataclass(frozen=True)
    class Logged(FixtureTransport):
        log: list[tuple[str, str, str]] = field(default_factory=list)

        def exchange(self, destination: Any, *, deadline: float) -> Any:
            self.log.append((destination.method, destination.url, _request_digest(destination.body)))
            return super().exchange(destination, deadline=deadline)

    return Logged(exchanges=exchanges, label="m5a synthetic controls", log=log)


@contextlib.contextmanager
def mirror_session(loaded: Loaded, controls: Sequence[str], *, direct: bool = False) -> Iterator[tuple[Any, dict[str, Any]]]:
    """The host's dependency service (the `/deps` path) over a fresh workspace holding the named `reader` controls' files and
    an in-process Gateway serving the named `transport` controls, each row with its own observed time (`load_control`, never
    `FixtureTransport.controls`). Yields the open session and the replay record: the synthetic groups the replay policy lists
    and that policy's projection digest (the served attestation differs from the approved policy's), every control row by its
    exchange key with its raw observed string and body (`rows`), and every request the product asked, by the exchange key it
    matched, in order (`matched`). `direct` allows the strict command's one-use grants (case 7's singletons)."""

    from optimus_gateway.dependency_fetch import Reply
    from optimus_gateway.dependency_fixture import _request_digest
    from optimus_security.dependency_policy import parse_policy
    from tests.support.gateway_dependency_fixture import load_control

    missing = [name for name in controls if name not in loaded.controls]
    if missing:
        raise Unprojected(f"a control that did not pass custody: {missing}")
    exchanges: dict[tuple[str, str, str], Any] = {}
    rows: list[Any] = []
    raw_rows: dict[tuple[str, str, str], dict[str, Any]] = {}
    files: dict[str, str] = {}
    for name in controls:
        if loaded.controls[name]["kind"] == "reader":
            named_files = loaded.controls[name]["payload"]["files"]
            if set(named_files) & set(files):
                raise Unprojected(f"two reader controls write one workspace file: {sorted(set(named_files) & set(files))}")
            files.update(named_files)
            continue
        named, _digest, parsed = load_control(_control_path(loaded, name))
        if named != name:
            raise Unprojected(f"control {name} names itself {named}")
        rows += parsed
        for row, raw in zip(parsed, loaded.controls[name]["payload"], strict=True):
            body = None if row.request is None else json.dumps(row.request, sort_keys=True, separators=(",", ":")).encode("utf-8")
            key = (row.method, row.url, _request_digest(body))
            if key in exchanges:
                raise Unprojected(f"two control rows answer one request: {row.method} {row.url}")
            exchanges[key] = Reply(row.status, row.reply, row.observed_ms)
            raw_rows[key] = {"observed_utc": raw["observed_utc"], "body": raw["reply_body"], "request": row.request}
    groups = _central_groups(row.url for row in rows)
    captured = _central_groups(row["url"] for row in loaded.index["exchanges"] if isinstance(row, dict) and isinstance(row.get("url"), str))
    if set(groups) & set(captured):
        raise Unprojected(f"a synthetic group the corpus also serves: {sorted(set(groups) & set(captured))}")
    environ = dict(_APPROVED_POLICY)
    if direct:
        environ["OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE"] = "true"
    if groups:
        environ["OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS"] += "," + ",".join(groups)
    matched: list[tuple[str, str, str]] = []
    policy = parse_policy(environ)
    record = {
        "synthetic_groups": groups,
        "policy_sha256": sha256(policy.projection().encode("utf-8")),
        "rows": raw_rows,
        "matched": matched,
    }
    start = max((row.observed_ms for row in rows if row.observed_ms is not None), default=None)
    encoded = {rel: text.encode("utf-8") for rel, text in files.items()}
    with _host_session(loaded, encoded, _logged_transport(exchanges, matched), policy, start, "m5a-evaluate-mirror") as session:
        yield session, record


@contextlib.contextmanager
def _host_session(
    loaded: Loaded, files: Mapping[str, bytes], transport: Any, policy: Any, start: int | None, name: str, support: Any = None
) -> Iterator[Any]:
    """The host's dependency service (the `/deps` path) over a fresh workspace holding `files`, with an in-process Gateway on
    `transport` whose clock starts at `start` (the latest capture) and advances in real time, so freshness is judged as at
    capture. `support` replaces the admissible packaged rows: a case 2 control's rows, or a reason string for an outage."""
    import tempfile
    from datetime import date

    from optimus.context.dependency_service import DependencyService, DependencySession
    from optimus.guardrails.file_policy import FilePolicy
    from optimus.guardrails.permissions import ExecutionMode
    from tools.plan12_memory import m5a_capacity as capacity

    support = admissible_support(loaded) if support is None else support
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        for rel, data in sorted(files.items()):
            path = Path(rel)
            if path.is_absolute() or ".." in path.parts:
                raise Unprojected(f"a reader file outside its workspace: {rel}")
            (workspace / path).parent.mkdir(parents=True, exist_ok=True)
            (workspace / path).write_bytes(data)
        with capacity._Replay(transport, policy, start_ms=start).session() as (client, _scripts):
            service = DependencyService(
                client=client,
                policy=FilePolicy(workspace),
                support=support,
                today=lambda: date.fromisoformat(loaded.contract["evaluation_date_utc"]),
            )
            session = service.start(session_id=name, mode=ExecutionMode.AGENT)
            if not isinstance(session, DependencySession):
                raise Unprojected(f"the dependency service did not open: {session}")
            yield session


def admissible_support(loaded: Loaded) -> tuple[Any, ...]:
    """The packaged support rows observed at or before the contract's cutoff (v4.9 section 5, case 1: no evidence after the
    cutoff). The packaged snapshot is later, so support stays unknown, as the contract's case 1 disposition states (CP3)."""
    from datetime import datetime

    from context_engine.dependency_evidence import load_support
    from optimus_gateway import dependency_routes as dr

    cutoff = datetime.fromisoformat(loaded.contract["cutoff_utc"])
    packaged = load_support((Path(dr.__file__).parent / "dependency_sources" / "spring_support.json").read_bytes())
    return tuple(row for row in packaged if row.observed <= cutoff)


@contextlib.contextmanager
def corpus_session(loaded: Loaded, root_text: str, *, support: Any = None) -> Iterator[tuple[Any, dict[str, Any]]]:
    """Q3' (design v4.11, v4.12 section 3): the host path over the pinned corpus, with the root's captured Central POM placed
    as the workspace `pom.xml` (no wrapper: it would change the root, the depths and the governance). Before it is placed, its
    captured `.sha1` sidecar must match the body and its own identity must be the named root; else Refused. A root the corpus
    index lists as a workspace root (a generated fixture) is placed from its digest-checked descriptor instead."""
    from context_engine.maven_model import parse_coordinate, project_pom
    from optimus_gateway.dependency_fixture import FixtureTransport
    from optimus_security.dependency_policy import parse_policy

    root = parse_coordinate(root_text)
    rows = {row["url"]: row for row in loaded.index["exchanges"] if row.get("method") == "GET" and row.get("body_path")}
    if root_text in loaded.index.get("workspace_roots", {}):
        from tools.plan12_memory import m5a_capacity as capacity

        try:
            body: bytes | None = capacity._workspace(loaded.index, loaded.kit)[root]
        except SystemExit:
            raise Refused("a workspace descriptor does not match its digest") from None
        sidecar: bytes | None = hashlib.sha1(body).hexdigest().encode()  # noqa: S324 (a local fixture: its digest is the index's)
    else:
        body = _corpus_body(loaded, rows.get(_pom_url(root)))
        sidecar = _corpus_body(loaded, rows.get(_pom_url(root) + ".sha1"))
    if body is None or sidecar is None:
        raise Refused("the root's POM or its .sha1 sidecar is not in the corpus")
    if sidecar.decode("ascii", "replace").split()[:1] != [hashlib.sha1(body).hexdigest()]:  # noqa: S324 (Central's own checksum)
        raise Refused("the root's POM does not match its captured .sha1 sidecar")
    model = project_pom(body)
    group = model.group or (model.parent.group if model.parent else None)
    version = model.version or (model.parent.version if model.parent else None)
    if (group, model.artifact, version) != (root.group, root.artifact, root.version):
        raise Refused("the root's POM names another identity")
    exchanges = FixtureTransport.from_corpus(loaded.kit / "seal" / "corpus-index.json", loaded.kit).exchanges
    matched: list[tuple[str, str, str]] = []
    start = max((reply.observed_ms for reply in exchanges.values() if reply.observed_ms is not None), default=None)
    record = {"root_pom_sha256": sha256(body), "matched": matched}
    policy = parse_policy(dict(_APPROVED_POLICY))
    transport = _logged_transport(exchanges, matched)
    with _host_session(loaded, {"pom.xml": body}, transport, policy, start, "m5a-evaluate-corpus", support) as session:
        yield session, record


HOST_READER: Final = "DependencySession._walk.<locals>.read"  # the wave loop's reader (dependency_service.py)


@contextlib.contextmanager
def traced_reads() -> Iterator[list[dict[str, Any]]]:
    """Every identity the walker asks for, in every walk (wave) of the host's loop, cache hits included: the walker's
    discovery point (`_Walker.model`) is wrapped before its cache is consulted. Each entry carries the walk number, whether it
    was a cache hit, and its lineage (the models whose effective form was being built when it was asked). Only the host wave
    loop's own walker counts (`HOST_READER`): the client's admission walk, nested inside it, reads no network. The wrap is
    scoped to the block and restored after: no product seam."""
    from context_engine import dependency as dep

    trace: list[dict[str, Any]] = []
    walks = [0]
    lineage: list[str] = []
    model, effective, walk = dep._Walker.model, dep._Walker.effective, dep.ClosureSession.walk

    def host(walker: Any) -> bool:
        return getattr(walker.read, "__qualname__", "") == HOST_READER

    def traced_model(self: Any, identity: Any) -> Any:
        if not host(self):
            return model(self, identity)
        trace.append({"walk": walks[0], "identity": str(identity), "cached": identity in self.cache, "lineage": list(lineage)})
        return model(self, identity)

    def traced_effective(self: Any, identity: Any, *args: Any, **kwargs: Any) -> Any:
        if not host(self):
            return effective(self, identity, *args, **kwargs)
        lineage.append(str(identity))
        try:
            return effective(self, identity, *args, **kwargs)
        finally:
            lineage.pop()

    def traced_walk(self: Any, *args: Any, **kwargs: Any) -> Any:
        walks[0] += host(self._walker)
        return walk(self, *args, **kwargs)

    dep._Walker.model, dep._Walker.effective, dep.ClosureSession.walk = traced_model, traced_effective, traced_walk  # type: ignore[method-assign]
    try:
        yield trace
    finally:
        dep._Walker.model, dep._Walker.effective, dep.ClosureSession.walk = model, effective, walk  # type: ignore[method-assign]


def host_replay(session: Any) -> GraphReplay:
    """The session's explicit estimate (the `/deps` path and its wave loop), traced, as a GraphReplay whose reads are every
    identity the walker asked for."""
    with traced_reads() as trace:
        estimate = session.estimate(phase="explicit")
    if not hasattr(estimate, "closure"):
        raise Unprojected("the host refused the estimate")
    replay = replay_estimate(estimate)
    return dataclasses.replace(replay, reads=tuple(entry["identity"] for entry in trace))


def walk_view(replay: GraphReplay) -> dict[str, Any]:
    result = replay.result
    return {
        "nodes": sorted(map(str, result.nodes)),
        "edges": sorted([str(e.source), str(e.target), e.scope] for e in result.edges),
        "frontier": sorted([stop.reason, stop.subject] for stop in result.frontier),
    }


def case6_equivalence(host: GraphReplay, corpus_walk: GraphReplay) -> dict[str, Any]:
    """Q3': for the same root the host's wave loop and `replay_root` must agree on nodes, edges and frontier. A difference
    holds qualification until its rule is written and reviewed."""
    h, w = walk_view(host), walk_view(corpus_walk)
    differs = sorted(part for part in h if h[part] != w[part])
    return {"status": "PASS" if not differs else "FAIL", "differs": differs}


# --- comparison ---------------------------------------------------------------------------------------------------------------


def _resolved(record: Mapping[str, Any]) -> dict[str, Any]:
    """A graph record with its indices resolved to coordinates: a consistent re-indexing is the same graph, any other change is
    not. Indices that point nowhere resolve to a marker that equals nothing."""
    coordinates = record.get("coordinates")
    if not isinstance(coordinates, list):
        return dict(record)

    def name(i: Any) -> Any:
        return coordinates[i] if isinstance(i, int) and not isinstance(i, bool) and 0 <= i < len(coordinates) else ["<bad index>", i]

    out = dict(record)
    out["coordinates"] = [coordinates[0] if coordinates else None, sorted(map(str, coordinates[1:]))]
    if isinstance(record.get("edges"), list):
        out["edges"] = sorted(
            ([name(e[0]), name(e[1]), *e[2:]] if isinstance(e, list) and len(e) >= 2 else ["<bad edge>", e] for e in record["edges"]),
            key=json.dumps,
        )
    if isinstance(record.get("runtime_scope_on_compile_edges"), list):
        out["runtime_scope_on_compile_edges"] = sorted(
            (
                [name(i) for i in pair] if isinstance(pair, list) else ["<bad pair>", pair]
                for pair in record["runtime_scope_on_compile_edges"]
            ),
            key=json.dumps,
        )
    paths = record.get("paths")
    if isinstance(paths, dict):
        out["paths"] = {
            key: (
                sorted(([name(i) for i in p] if isinstance(p, list) else p for p in value), key=json.dumps)
                if key == "all_for_target" and isinstance(value, list)
                else [name(i) for i in value]
                if isinstance(value, list)
                else value
            )
            for key, value in paths.items()
        }
    return out


def compare(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> list[str]:
    """Every top-level field that differs, by name (graph records compared with their indices resolved)."""
    e, a = _resolved(expected), _resolved(actual)
    return sorted(name for name in set(e) | set(a) if name not in ADDED_TWIN_KEYS and canonical(e.get(name)) != canonical(a.get(name)))


def gates_tripped(expected: Mapping[str, Any], actual: Mapping[str, Any], gate_of: Mapping[str, str]) -> set[str]:
    return {gate_of.get(name, f"unmapped:{name}") for name in compare(expected, actual)}


# --- case 4 projection and codec scoring (design v4.9 sections 2, 4 and 6) ----------------------------------------------------

_CUT_REASONS: Final = frozenset({"depth_limit", "size_limit"})
_NO_WORD: Final = "\x00no word"  # a gold word in no set: equals nothing, and its value never leaves the scorer (K3)


def replay_estimate(estimate: Any) -> GraphReplay:
    """A host-path replay (`DependencySession.estimate`, the `/deps` path) as a GraphReplay, with the effective-scope gate run on
    the selected root's own descriptor bytes and the estimate's inventory."""
    from context_engine.dependency import FrontierStop

    root = estimate.root
    inventory = estimate.inventory
    managed_by = (
        None
        if isinstance(inventory, FrontierStop)
        else {(d.group, d.artifact, d.type, d.classifier): d.managed_by for d in inventory.declarations}
    )
    root_pom = estimate.selection.descriptors.get(root)
    scope = (
        tuple(scope_invariant(estimate.closure.edges, root, root_pom, managed_by))
        if root_pom is not None
        else ("scope_invariant: root model unread",)
    )
    provenance = {str(model): {"model_sha256": digest} for model, digest in estimate.models.items()}
    return GraphReplay(estimate.closure, (), provenance, (), scope)


def project_case4(replay: GraphReplay, evidence: str) -> dict[str, Any]:
    """The product's closure in case 4's frozen form. An unavailable model is located by the stop's path, not its subject (an
    unread parent or BOM can be the subject): it and its incident edges leave `coordinates` and `edges` and appear only in
    `frontier`. An unmanaged conflict keeps both version occurrences. Any other frontier reason raises Unprojected."""
    result = replay.result
    if _cut(replay.stops) or "limit" in result.notes or any(stop.reason in _CUT_REASONS for stop in result.frontier):
        raise Unprojected("a cap or deadline cut")
    if replay.scope:
        raise Unprojected("scope_invariant")
    [root] = result.roots
    blocked: set[str] = set()
    frontier: set[str] = set()
    for stop in result.frontier:
        code = codec.FRONTIER_CODES.get(stop.reason)
        if code is None:
            raise Unprojected("a frontier reason the codec has no word for")
        if code == "unavailable_model":
            if len(stop.path) < 2:
                raise Unprojected("an unavailable root")
            blocked.add(stop.path[-1])
            frontier.add(f"{stop.subject}: {codec.word('frontier_reason', code)}")
        else:
            group, artifact, _version = stop.subject.split(":")
            frontier.add(f"{group}:{artifact}: {codec.word('frontier_reason', code)}")
    others = sorted(str(node) for node in result.nodes if node != root and str(node) not in blocked)
    coordinates = [str(root), *others]
    at = {text: i for i, text in enumerate(coordinates)}
    kept = [e for e in result.edges if str(e.source) not in blocked and str(e.target) not in blocked]
    notes = product_notes(result.notes)
    coverage = "incomplete_with_notes" if notes else "incomplete" if frontier else "complete"
    return {
        "root": str(root),
        "coordinates": coordinates,
        "edges": sorted([at[str(e.source)], at[str(e.target)], e.declared_scope] for e in kept),
        "edge_count": len(kept),
        "runtime_dependency_count": len(others),
        "runtime_scope_on_compile_edges": sorted(
            [at[str(e.source)], at[str(e.target)]] for e in kept if e.declared_scope == "compile" and e.scope == "runtime"
        ),
        "frontier": sorted(frontier),
        "coverage": codec.word("coverage", coverage),
        "note_subjects": {
            subject: "; ".join(sorted(codec.word("note_kind", code) for code in codes)) for subject, codes in sorted(notes.items())
        },
        "evidence": evidence,
        "warm_timing": "UNRUN",
    }


def project_case5(
    replay: GraphReplay, expected: Mapping[str, Any], *, coordinates_of: Mapping[str, Sequence[str]], sharing: Any
) -> dict[str, Any]:
    """The product's why paths in case 5's frozen form (design v4.9 sections 3, 4 and 7). The graph is case 4's projection of
    the same replay, so its cut, scope, frontier and coverage gates hold here too. The target key is the one the expected record
    asks about (`multiple_path_target`, decoded on the product's coordinate list); everything else is recomputed. A reference
    that is not `cases.<id>.coordinates` equal to that list, and a note gate that does not pass against `sharing` (the
    `note_subjects` of a case on the same input identity), each leave a value that equals nothing (gates `reference`, `notes`)."""

    graph = project_case4(replay, "mechanism")
    coordinates = graph["coordinates"]
    paths = expected.get("paths") if isinstance(expected.get("paths"), dict) else {}
    [target] = decode_indices([paths.get("multiple_path_target")], coordinates)
    key = tuple(target.split(":")[:2])
    at = {text: i for i, text in enumerate(coordinates)}
    occurrences = [i for i, text in enumerate(coordinates[1:], 1) if tuple(text.split(":")[:2]) == key]
    if not occurrences:
        raise Unprojected("a target that is the root")
    targets = {node for node in replay.result.nodes if str(node) in at and node.key == key and str(node) != coordinates[0]}
    found = [p for p in _all_paths(replay.result, targets) if all(str(e.target) in at for e in p)]
    listed = sorted([at[str(p[0].source)], *(at[str(e.target)] for e in p)] for p in found)

    def one(name: str, fits: Callable[[list[int]], bool]) -> list[int]:
        """A listed path of that kind: the expected one if the product lists it, else the product's first (rule: "a listed path")."""
        claimed = paths.get(name)
        return claimed if claimed in listed and fits(claimed) else next((p for p in listed if fits(p)), [])

    scopes = {p[-1].scope for p in found}
    note_status = note_gate(product_notes(replay.result.notes), sharing=sharing)
    return {
        "coordinates_ref": expected.get("coordinates_ref")
        if coordinates_reference(expected.get("coordinates_ref"), coordinates_of, coordinates) == "ok"
        else _NO_WORD,
        "coverage": graph["coverage"],
        "frontier": graph["frontier"],
        "identity_ambiguity_for_target": len(occurrences) > 1,
        "note_subjects_ref": expected.get("note_subjects_ref") if note_status == "pass" else _NO_WORD,
        "paths": {
            "all_for_target": listed,
            "direct": one("direct", lambda p: len(p) == 2),
            "multi_hop": one("multi_hop", lambda p: len(p) > 2),
            "multiple_path_target": min(occurrences),
        },
        "scope_on_all_listed_paths": codec.word("scope", scopes.pop()) if len(scopes) == 1 else _NO_WORD,
    }


# --- case 6: the unmanaged conflict and its managed counterpart (design v4.13 C3, C4; v4.14 W1, F1, F4, X3) ----------------


def _central_pom(identity: str) -> str:
    group, artifact, version = identity.split(":")
    return f"{CENTRAL}{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"


def root_management(read: Callable[[Any], Any], root: Any, profiles: frozenset[str]) -> dict[Any, Any]:
    """Fable 5.2 option E: the product's own effective management of the root (its `_Walker.effective`, the view that governs
    every transitive node), over the models `read` serves; never a re-derived Maven precedence. Keyed as the product keys it:
    group, artifact, type, classifier."""
    from context_engine.dependency import ClosureSession

    return dict(ClosureSession(read)._walker.effective(root, profiles).management)


def _case6_observed(session: Any, record: Mapping[str, Any], served: frozenset[str]) -> dict[str, Any]:
    """One case 6 replay's observations: the replay, the root's declarations, every model's digest, the management entries of
    each model the session verified, the URLs served and the URLs the product asked for."""
    from context_engine.dependency import FrontierStop, ModelUnavailable

    estimate = session.estimate(phase="explicit")
    models_by_identity = dict(session.verified_models())  # #864 item 3
    verified = {str(identity): model for identity, model in models_by_identity.items()}
    local = dict(estimate.local)

    def read(identity: Any) -> Any:
        if identity in local:
            return local[identity]
        if identity in models_by_identity:
            return models_by_identity[identity]
        raise ModelUnavailable("not verified")

    roots = estimate.closure.roots
    governed = root_management(read, roots[0], estimate.profiles) if len(roots) == 1 else {}
    inventory = estimate.inventory
    declarations = () if isinstance(inventory, FrontierStop) else tuple(inventory.declarations)
    for d in declarations:  # Fable Task 8 M4(b): the second walk must agree with the replay's own attribution
        governing = governed.get((d.group, d.artifact, d.type, d.classifier or ""))
        if d.managed_by and (governing is None or (governing.version, governing.source) != (d.managed_version, d.managed_by)):
            raise Unprojected("the root's effective management disagrees with the replay's own attribution")
    return {
        "effective_management": {key: (managed.version, managed.source) for key, managed in governed.items()},
        "replay": replay_estimate(estimate),
        "declarations": declarations,
        "models": {str(identity): digest for identity, digest in estimate.models.items()},
        "management": {name: tuple(model.dependency_management) for name, model in verified.items()},
        "served": served,
        "asked": tuple(url for _method, url, _digest in record["matched"]),
    }


def case6_observations(loaded: Loaded, case: Mapping[str, Any]) -> dict[str, Any]:
    """Run a case 6 mirror once through the host path (`/deps`) over its controls."""
    with mirror_session(loaded, mirror_controls(case)) as (session, record):
        return _case6_observed(session, record, frozenset(url for _method, url, _digest in record["rows"]))


def case6_corpus_observations(loaded: Loaded, root_text: str) -> dict[str, Any]:
    """Case 6 on a gold input (design v2 Q4): the host path over the pinned corpus with `root_text` as the workspace root."""
    served = frozenset(row["url"] for row in loaded.index["exchanges"] if row.get("method") == "GET" and row.get("body_path"))
    with corpus_session(loaded, root_text) as (session, record):
        return _case6_observed(session, record, served)


def case6_gold_observations(loaded: Loaded) -> tuple[dict[str, Any], dict[str, Any]]:
    """The gold case 6's two observations: the unmanaged conflict on the pinned Web MVC starter, the managed counterpart on
    the web fixture (`_gold_input_roots`). Each replay's root must be its own input, so a swap refuses (Fable v2 finding 2)."""
    roots = _gold_input_roots(loaded.contract, loaded.index)
    unmanaged, managed = case6_corpus_observations(loaded, roots["6"]), case6_corpus_observations(loaded, roots["4"])
    check_case6_roots(unmanaged, managed, roots)
    return unmanaged, managed


def check_case6_roots(unmanaged: Mapping[str, Any], managed: Mapping[str, Any], roots: Mapping[str, str]) -> None:
    for observed, case in ((unmanaged, "6"), (managed, "4")):
        replayed = [str(root) for root in observed["replay"].result.roots]
        if replayed != [roots[case]]:
            raise Refused(f"a case 6 observation is not rooted at the gold case {case} input")


def _chain(path: Sequence[Any]) -> tuple[str, ...]:
    return (str(path[0].source), *(str(edge.target) for edge in path))


def _all_paths(result: Any, targets: set[Any]) -> list[Any]:
    """`_paths`, refusing rather than truncating: at the product's MAX_PATHS cap the set may be incomplete (Fable CP3 5)."""
    from context_engine.dependency_evidence import MAX_PATHS, _paths

    found = _paths(result, targets)
    if len(found) >= MAX_PATHS:
        raise Unprojected("the path enumeration reached its cap")
    return found


def graph_chains(result: Any, key: tuple[str, str], versions: Iterable[str]) -> dict[str, set[tuple[str, ...]]]:
    """Every simple path from the root to each version's occurrence of the key, as coordinate chains (the product's side of C3)."""

    out: dict[str, set[tuple[str, ...]]] = {}
    for version in versions:
        targets = {node for node in result.nodes if node.key == key and node.version == version and node not in result.roots}
        out[version] = {_chain(path) for path in _all_paths(result, targets)}
    return out


def splice_chains(prefixes: Any, suffixes: Any, coordinates: Sequence[str]) -> dict[str, set[tuple[str, ...]]] | None:
    """v4.13 C3 on a record's own indices: each suffix `[requester, occurrence]` joined to every prefix ending at its requester,
    decoded on the coordinate list, per version key. None for an index out of bounds or not an integer, a prefix that does not
    start at the root or repeats, a suffix that is not one edge or repeats within its version, a suffix with no prefix, or a
    prefix no suffix uses. Raw indices are never compared."""
    if not isinstance(prefixes, list) or not isinstance(suffixes, dict) or not all(isinstance(r, list) for r in suffixes.values()):
        return None
    try:
        pre = [tuple(decode_indices(p, coordinates)) for p in prefixes]
        suf = {version: [tuple(decode_indices(s, coordinates)) for s in rows] for version, rows in suffixes.items()}
    except Unprojected:
        return None
    if len(set(pre)) != len(pre) or any(len(p) < 2 or p[0] != coordinates[0] for p in pre):
        return None
    if any(len(s) != 2 for rows in suf.values() for s in rows) or any(len(set(rows)) != len(rows) for rows in suf.values()):
        return None
    ends = {p[-1] for p in pre}
    used = {s[0] for rows in suf.values() for s in rows}
    if ends != used:
        return None
    return {version: {p + s[1:] for s in rows for p in pre if p[-1] == s[0]} for version, rows in suf.items()}


def chains_on_graph(chains: Mapping[str, set[tuple[str, ...]]], result: Any, key: tuple[str, str]) -> bool:
    """Each decoded chain runs from the root to its own version's occurrence of the key, edge by edge in the replay graph. In
    `project_case6` equality with the graph's own chains already implies it; C3 names it, so it stays, tested directly."""
    edges = {(str(e.source), str(e.target)) for e in result.edges}
    root = str(result.roots[0])
    return all(
        chain[0] == root
        and chain[-1] == f"{key[0]}:{key[1]}:{version}"
        and all(pair in edges for pair in zip(chain, chain[1:], strict=False))
        for version, found in chains.items()
        for chain in found
    )


def splice_encoding(
    chains: Mapping[str, set[tuple[str, ...]]], coordinates: Sequence[str]
) -> tuple[list[list[int]], dict[str, list[list[int]]]]:
    """The approved convention's own indices for a set of chains: distinct root-to-requester prefixes, and per version the
    deduplicated (requester, occurrence) edges, each list in lexicographic integer order (index-convention.json)."""
    at = {text: i for i, text in enumerate(coordinates)}
    prefixes = sorted({tuple(at[c] for c in chain[:-1]) for found in chains.values() for chain in found})
    suffixes = {v: sorted({(at[chain[-2]], at[chain[-1]]) for chain in found}) for v, found in sorted(chains.items())}
    return [list(p) for p in prefixes], {v: [list(s) for s in rows] for v, rows in suffixes.items()}


def conflict_paths_hold(result: Any, conflict: Any) -> bool:
    """v4.13 C4, the internal check that replaces a public `request_basis` entry rule: every `Conflict.paths` chain starts at the
    root, follows graph edges and ends at the key under one of `versions`; every version is reached; and the chains' last hops
    are exactly the graph's edges into the key's occurrences (a requester dropped where another asks for the same version fails)."""
    edges = {(str(e.source), str(e.target)) for e in result.edges}
    root = str(result.roots[0])
    key = f"{conflict.key[0]}:{conflict.key[1]}"
    reached, hops = set(), set()
    for path in conflict.paths:
        head, _, version = path[-1].rpartition(":") if path else ("", "", "")
        if len(path) < 2 or path[0] != root or head != key or version not in conflict.versions:
            return False
        if any(pair not in edges for pair in zip(path, path[1:], strict=False)):
            return False
        reached.add(version)
        hops.add((path[-2], path[-1]))
    incoming = {(s, t) for s, t in edges if t.rpartition(":")[0] == key}
    return reached == set(conflict.versions) and hops == incoming


def candidates_expanded(subjects: Iterable[str], asked: Collection[str]) -> bool:
    """A stop's own expansion (#864 item 2): one of its candidates' models was asked for. Nothing is walked below a candidate
    without reading its model, so this also covers anything pruned below this stop; another stop's pruning no longer counts. A
    candidate read for another reason (say, as a parent POM) counts too, which can only make a gold `false` mismatch."""
    return any(_central_pom(subject) in asked for subject in subjects)


def _ga(text: Any) -> tuple[str, str]:
    parts = text.split(":") if isinstance(text, str) else []
    if len(parts) != 2 or not all(parts):
        raise Unprojected("a case 6 key that is not group:artifact")
    return parts[0], parts[1]


MANAGED_REASONS: Final = ("not_governed", "ambiguous_entry", "literal_entry", "paths_unprojected")


def managed_attribution(mobs: Mapping[str, Any], mkey: tuple[str, str]) -> tuple[str, str | None, str | None]:
    """The managed key's management in a managed replay: (source, effective version, version property or None). A root
    declaration carries its own attribution (the mirrors' case); any other key goes through the product's own effective
    management of the root under its incoming edges' one (type, classifier), at its one node's version, which must be the
    governing version (Fable 5.2 option E; Task 8 M4). Unprojected when nothing governs it or the kind is ambiguous."""
    result = mobs["replay"].result
    root = str(result.roots[0]) if result.roots else None
    declared = [d for d in mobs["declarations"] if (d.group, d.artifact) == mkey and d.managed_by]
    if len(declared) > 1:
        raise Unprojected("an ambiguous managed key: more than one managed root declaration")
    if declared:
        d = declared[0]
        source, effective, kind = d.managed_by, d.version, (d.type, d.classifier or "")
    else:
        kinds = {(e.type, e.classifier or "") for e in result.edges if e.target.key == mkey}
        if len(kinds) > 1:
            raise Unprojected("an ambiguous managed key: more than one (type, classifier) reaches it")
        kind = next(iter(kinds), ("", ""))
        governing = mobs.get("effective_management", {}).get((*mkey, *kind)) if kinds else None
        versions = {node.version for node in result.nodes if node.key == mkey and str(node) != root}
        if governing is None or len(versions) != 1:
            raise Unprojected("a managed key the managed replay's root does not govern")
        effective = versions.pop()
        if governing[0] != effective:
            raise Unprojected("the governing version disagrees with the replay's node")
        source = governing[1]
    entries = [d for d in mobs["management"].get(source, ()) if (d.group, d.artifact, d.type, d.classifier or "") == (*mkey, *kind)]
    prop = re.fullmatch(r"\$\{([^}]+)\}", entries[0].version or "") if len(entries) == 1 else None
    return source, effective, prop.group(1) if prop else None


def managed_reason(mobs: Mapping[str, Any], mkey: tuple[str, str]) -> str | None:
    """Everything case 6's managed half needs, as one word of MANAGED_REASONS, or None when it can be projected (Fable Task 8
    M3: the preflight's managed-key verdict and the diagnosis read this, never a message)."""
    try:
        _source, _effective, prop = managed_attribution(mobs, mkey)
    except Unprojected as reason:
        return "ambiguous_entry" if "ambiguous" in str(reason) else "not_governed"
    if prop is None:
        return "literal_entry"
    result = mobs["replay"].result
    root = str(result.roots[0]) if result.roots else None
    try:
        _all_paths(result, {node for node in result.nodes if node.key == mkey and str(node) != root})
    except Unprojected:
        return "paths_unprojected"
    return None


MANAGED_TABLE: Final = "reports/plan12-memory-m5a/managed-key-table.json"


def managed_key_table_from(mobs: Mapping[str, Any]) -> dict[str, str]:
    """Every key case 6's managed half could name in this replay (each non-root graph key and each managed root declaration),
    as `group:artifact` to its managed_reason word, or PASS (ADR-059; Fable's dg1 ruling (2))."""
    result = mobs["replay"].result
    root = str(result.roots[0]) if result.roots else None
    keys = {node.key for node in result.nodes if str(node) != root}
    keys |= {(d.group, d.artifact) for d in mobs["declarations"] if d.managed_by}
    return {f"{g}:{a}": managed_reason(mobs, (g, a)) or "PASS" for g, a in sorted(keys)}


def managed_key_table(loaded: Loaded) -> dict[str, str]:
    """The table for the gold's case 6 managed observation (the web fixture), from public inputs only."""
    return managed_key_table_from(case6_gold_observations(loaded)[1])


def managed_table_digests(loaded: Loaded, repository: Path) -> tuple[str | None, str]:
    """(the committed table file's digest, the digest of the table regenerated now from public inputs)."""
    try:
        committed: str | None = sha256((repository / MANAGED_TABLE).read_bytes())
    except OSError:
        committed = None
    return committed, sha256(canonical(managed_key_table(loaded)))


def representative(claimed: Any, listed: Sequence[list[int]]) -> Any:
    """Case 6's representative paths (Fable 5.2 option E; case 5's `one()` rule): the claimed list when it is non-empty, has
    no repeat and every path is a real path to the key in the product's graph; else every path, which then differs."""
    if isinstance(claimed, list) and claimed and all(p in listed for p in claimed):
        if len({tuple(p) for p in claimed}) == len(claimed):
            return claimed
    return list(listed)


def project_case6(
    observed: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    coordinates_of: Mapping[str, Sequence[str]],
    sharing: Any,
    managed_observed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The product's conflict record in case 6's frozen form. The unmanaged half and the coverage come from `observed`; the
    managed half from `managed_observed` (Task 8 design v2 Q4: the gold's managed counterpart rests on the web fixture, its
    conflict on the starter), which defaults to the same replay (a mirror holds both). Each graph is case 4's projection of
    its own replay (its cut, scope, frontier and coverage gates hold here too).
    The index leaves are compared as decoded joined chains per version (C3): a record whose chains equal the product's keeps its
    own indices, any other gets the product's own convention encoding, so the difference trips `paths`. A failed C4 check
    leaves `request_basis.root` equal to nothing (gate `trace`)."""
    replay = observed["replay"]
    result = replay.result
    graph = project_case4(replay, "mechanism")
    coordinates = graph["coordinates"]
    root = coordinates[0]
    managed = expected.get("managed") if isinstance(expected.get("managed"), dict) else {}
    unmanaged = expected.get("unmanaged") if isinstance(expected.get("unmanaged"), dict) else {}
    mkey, ukey = _ga(managed.get("key")), _ga(unmanaged.get("key"))
    conflicts = {conflict.key: conflict for conflict in result.conflicts}
    if ukey not in conflicts:
        raise Unprojected("an unmanaged key the replay has no conflict for")
    conflict = conflicts[ukey]
    mobs = observed if managed_observed is None else managed_observed
    mresult = mobs["replay"].result
    mgraph = graph if managed_observed is None else project_case4(mobs["replay"], "mechanism")
    mcoordinates = mgraph["coordinates"]
    mroot = mcoordinates[0]
    source, effective, prop = managed_attribution(mobs, mkey)
    mat = {text: i for i, text in enumerate(mcoordinates)}

    def ref(value: Any, against: Sequence[str]) -> Any:
        return value if coordinates_reference(value, coordinates_of, against) == "ok" else _NO_WORD

    managed_targets = {node for node in mresult.nodes if node.key == mkey and str(node) != mroot and str(node) in mat}
    listed = sorted([mat[c] for c in _chain(p)] for p in _all_paths(mresult, managed_targets))
    note_status = note_gate(product_notes(mresult.notes), sharing=sharing)
    stops: dict[tuple[str, str, str], list[str]] = {}
    for stop in result.frontier:
        group, artifact, _version = stop.subject.split(":", 2)
        stops.setdefault((group, artifact, codec.FRONTIER_CODES[stop.reason]), []).append(stop.subject)
    asked = set(observed["asked"])

    candidates = [f"{ukey[0]}:{ukey[1]}:{version}" for version in conflict.versions]
    unavailable = [s for (_g, _a, code), subjects in stops.items() if code == "unavailable_model" for s in subjects]
    found = graph_chains(result, ukey, conflict.versions)
    record_chains = (
        splice_chains(unmanaged.get("prefixes"), unmanaged.get("suffixes_by_version"), coordinates)
        if ref(unmanaged.get("coordinates_ref"), coordinates) is not _NO_WORD
        else None
    )
    if record_chains is not None and chains_on_graph(record_chains, result, ukey) and record_chains == found:
        prefixes, suffixes = unmanaged.get("prefixes"), unmanaged.get("suffixes_by_version")
    else:
        prefixes, suffixes = splice_encoding(found, coordinates)
    scopes = {e.scope for e in result.edges if e.target.key == ukey}  # the edges into the key, not a capped path list
    models = observed["models"]
    requesters = sorted({chain[-2] for chains in found.values() for chain in chains})
    return {
        "coverage": graph["coverage"],
        "managed": {
            "conflict": mkey in {c.key for c in mresult.conflicts},
            "coordinates_ref": ref(managed.get("coordinates_ref"), mcoordinates),
            "effective_version": effective,
            "frontier": mgraph["frontier"],
            "key": f"{mkey[0]}:{mkey[1]}",
            "management_property": prop if prop is not None else _NO_WORD,
            "management_source": source,
            "note_subjects_ref": managed.get("note_subjects_ref") if note_status == "pass" else _NO_WORD,
            "representative_paths": representative(managed.get("representative_paths"), listed),
            "root": mroot,
        },
        "unmanaged": {
            "coordinates_ref": ref(unmanaged.get("coordinates_ref"), coordinates),
            "frontier": [
                {
                    "candidates": sorted(subjects),
                    "expand_candidates": candidates_expanded(subjects, asked),
                    "key": f"{group}:{artifact}",
                    "reason": codec.word("frontier_reason", code),
                }
                for (group, artifact, code), subjects in sorted(stops.items())
            ],
            "incoming_path_encoding": unmanaged.get("incoming_path_encoding"),
            "key": f"{ukey[0]}:{ukey[1]}",
            "missing_required_bodies": sorted(
                url for s in unavailable for url in (_central_pom(s), _central_pom(s) + ".sha1") if url not in observed["served"]
            ),
            "note_subject_encoding_ref": unmanaged.get("note_subject_encoding_ref"),
            "note_subjects": graph["note_subjects"],
            "prefixes": prefixes,
            "request_basis": {
                "root": "hex:" + models[root].removeprefix("local:")
                if root in models and conflict_paths_hold(result, conflict)
                else _NO_WORD,
                **{r: "hex:" + models[r].removeprefix("local:") for r in requesters if r in models},
            },
            "requests_reached_only_below_the_stop": sorted(map(str, result.pruned)),
            "root": root,
            "scope_on_all_incoming_paths": codec.word("scope", scopes.pop()) if len(scopes) == 1 else _NO_WORD,
            "suffixes_by_version": suffixes,
            "uncaptured_bodies_at_intentional_stop": sorted(
                url for s in candidates for url in (_central_pom(s), _central_pom(s) + ".sha1") if url not in observed["served"]
            ),
            "versions": list(conflict.versions),
            "winner": codec.word("winner", "unknown")
            if all(s in {stop.subject for stop in result.frontier if stop.reason == "unmanaged_conflict"} for s in candidates)
            else _NO_WORD,
        },
    }


def case7_observations(loaded: Loaded, case: Mapping[str, Any]) -> dict[str, Any]:
    """Run a case 7 mirror: the host's advisories over its controls (the sorted batch, `/deps` path), then the positive and the
    empty singleton the mirror names, each through a direct one-use `osv_query` grant (design v4.9 section 1)."""
    from optimus_security.dependency_policy import ADVISORY_ROUTE

    observations = case.get("live_observations") if isinstance(case.get("live_observations"), dict) else {}
    singles: dict[str, Any] = {}
    with mirror_session(loaded, mirror_controls(case), direct=True) as (session, record):
        estimate = session.estimate(phase="explicit")
        advisories = session.advisories(phase="explicit")
        for kind, name in (("positive_singleton", "positive_coordinate"), ("empty_singleton", "empty_coordinate")):
            parts = str(observations.get(name)).split(":")
            if len(parts) != 3:
                raise Unprojected(f"a {name} that is not group:artifact:version")
            fields = {"identity": dict(zip(("group", "artifact", "version"), parts, strict=True))}
            grant = session.run.grant_direct("osv_query", fields)
            singles[kind] = session.run.call(ADVISORY_ROUTE, "osv_query", fields, phase="explicit", origin="direct", grant=grant)
    return {"notes": estimate.closure.notes, "advisories": advisories, "singles": singles, "record": record}


def project_case7(observed: Mapping[str, Any], expected: Mapping[str, Any], evidence: str) -> dict[str, Any]:
    """Case 7 in its frozen form (design v4.9 sections 2 and 5). Slot statuses come from the host's advisory result in sent
    order; IDs in response order from the positive singleton's route reply; custody values from the exact control row each
    request matched (raw observed string, body digest), and only while the product reports that row's own time (a restarted
    clock leaves a value that equals nothing); the two coordinates are fed, so a wrong one queries the wrong identity and
    its IDs and custody differ; an off-list reference host is echoed only when the reply holds it and nothing the product
    rendered does."""
    from context_engine.dependency_evidence import OSV_QUERY, OSV_SITE

    record, singles, advisories = observed["record"], observed["singles"], observed["advisories"]
    rows: Mapping[tuple[str, str, str], Mapping[str, Any]] = record["rows"]
    batch_keys = [k for k in record["matched"] if k[1].endswith("/v1/querybatch")]
    query_keys = [k for k in record["matched"] if k[1].endswith("/v1/query")]
    if len(batch_keys) != 1 or len(query_keys) != 2:
        raise Unprojected("the advisory requests did not each run once")
    claimed = expected.get("live_observations") if isinstance(expected.get("live_observations"), dict) else {}

    def millis(raw: str) -> str:
        return raw[:23] + "Z"

    def custody(key: tuple[str, str, str], reported: Iterable[Any]) -> dict[str, Any]:
        row = rows.get(key)
        if row is None or millis(row["observed_utc"]) not in set(reported):
            return {"request_started_utc": _NO_WORD, "response_sha256": _NO_WORD}
        return {"request_started_utc": row["observed_utc"], "response_sha256": sha256(row["body"].encode("utf-8"))}

    def names(key: tuple[str, str, str]) -> list[str]:
        request = (rows.get(key) or {}).get("request") or {}
        queries = request.get("queries", [request]) if isinstance(request, dict) else []
        return [f"{q['package']['name']}:{q['version']}" for q in queries if isinstance(q, dict) and "package" in q]

    def reply_order(key: tuple[str, str, str], reply: Mapping[str, Any]) -> Any:
        """The matched reply body's IDs in its own order (the route sorts them), only when they are exactly the IDs the
        product reported for that request."""
        product = (reply.get("results") or [{}])[0].get("ids") if reply.get("status") == "observed" else None
        raw = [v.get("id") for v in json.loads(rows[key]["body"]).get("vulns", []) if isinstance(v, dict)] if key in rows else []
        return raw if isinstance(product, list) and sorted(raw) == sorted(product) and len(set(raw)) == len(raw) else _NO_WORD

    [batch_key], (positive_key, empty_key) = batch_keys, query_keys
    batch_times = [c.observed_utc for c in advisories.citations if c.source == OSV_QUERY]
    statuses = [row.split(": ", 1)[1].split(" ")[0] for row in advisories.rows[1:] if ": " in row]  # "<identity>: <status> ..."
    batch_body = json.loads(rows[batch_key]["body"]) if batch_key in rows else {}
    sent = names(batch_key)
    empty_at = sent.index(claimed["empty_coordinate"]) if claimed.get("empty_coordinate") in sent else None
    positive = singles["positive_singleton"]
    host = claimed.get("off_list_reference_example_host")
    rendered = "\n".join([*advisories.rows, *(c.source for c in advisories.citations), canonical(singles).decode("utf-8")])
    in_reply = any(isinstance(host, str) and host in rows[k]["body"] for k in (batch_key, positive_key, empty_key) if k in rows)
    return {
        "coverage": evidence,
        "live_observations": {
            "batch": {
                "empty_slot": batch_body.get("results", [])[empty_at] if empty_at is not None else _NO_WORD,
                **custody(batch_key, batch_times),
                "slot_statuses": [codec.word("slot_status", s) for s in statuses if s != "not_queried"],
            },
            "citation_template": f"{OSV_SITE}/<id>",
            "empty_coordinate": claimed.get("empty_coordinate"),  # fed; bound to its row by the exact request key
            "empty_singleton": {
                "body": json.loads(rows[empty_key]["body"]) if empty_key in rows else _NO_WORD,
                **custody(empty_key, [singles["empty_singleton"].get("observed_utc")]),
            },
            "off_list_reference_example_host": host if in_reply and isinstance(host, str) and host not in rendered else _NO_WORD,
            "positive_coordinate": claimed.get("positive_coordinate"),
            "positive_ids_in_response_order": reply_order(positive_key, positive),
            "positive_singleton": custody(positive_key, [positive.get("observed_utc")]),
        },
        "note_subjects": note_words(observed["notes"]),
    }


def note_words(notes: Iterable[str]) -> dict[str, str]:
    """The product's notes in the frozen form: subject to its kinds' words, two kinds sorted and joined by `; `."""
    return {
        subject: "; ".join(sorted(codec.word("note_kind", code) for code in codes))
        for subject, codes in sorted(product_notes(notes).items())
    }


_NATIVE_DEFERRED: Final = "deferred_to_m5a_2"  # contract synthetic_only_dispositions.8, in the contract's own mode word


def case8_observations(loaded: Loaded, case: Mapping[str, Any]) -> dict[str, Any]:
    """Run a case 8 mirror's two reader variants, each in its own session (one workspace per label). The native-shaped variant
    is the reader control whose files strictly contain the static one's; any other pair is refused."""
    controls = mirror_controls(case)
    files = {name: loaded.controls[name]["payload"]["files"] for name in controls if name in loaded.controls}
    pairs = [(s, n) for s in files for n in files if s != n and files[s].items() < files[n].items()]
    if len(controls) != 2 or len(pairs) != 1:
        raise Unprojected("a case 8 mirror without exactly one static and one native-shaped reader")
    observed = {}
    for variant, name in zip(("static", "native"), pairs[0], strict=True):
        with mirror_session(loaded, [name]) as (session, _record):
            estimate = session.estimate(phase="explicit")
            observed[variant] = {"labels": session.conflicts(phase="explicit").labels, "notes": estimate.closure.notes}
    return observed


def project_case8(observed: Mapping[str, Any], mode: str) -> dict[str, Any]:
    """Case 8 in its frozen form: the one label the host attaches to each variant's graph result (more or fewer equals
    nothing); the notes, only while both variants give the same ones; the fixed contract values."""

    def label(variant: str) -> Any:
        labels = observed[variant]["labels"]
        return labels[0] if len(labels) == 1 else _NO_WORD

    same = sorted(observed["static"]["notes"]) == sorted(observed["native"]["notes"])
    return {
        "actual_native_comparison": _NATIVE_DEFERRED,
        "note_subjects": note_words(observed["static"]["notes"]) if same else {_NO_WORD: _NO_WORD},
        "static_reader_label": label("static"),
        "status": mode,
        "synthetic_native_shaped_reader_label": label("native"),
    }


def _branch_fits(value: Any, spec: Mapping[str, Any]) -> bool:
    kind = spec.get("type")
    return {
        "string": isinstance(value, str),
        "null": value is None,
        "boolean": isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "object": isinstance(value, dict),
        "map": isinstance(value, dict),
        "array": isinstance(value, list),
        "tuple": isinstance(value, list),
    }.get(kind, True)


def canonical_record(case_id: str, record: Any, spec: Mapping[str, Any], *, misses: list[str] | None = None) -> Any:
    """A record in the codec's comparison form: descriptive leaves dropped, every word leaf replaced by its product code (a word
    in no set by a marker that equals nothing). Shape is checked elsewhere; a value that does not fit its spec is kept as is.
    `misses`, if given, receives the codec rule path of each word that fell out (the approved diagnosis: never a value)."""
    drop = object()

    def _descriptive(path: str) -> bool:
        rule = codec.RULES.get(f"{case_id}:{path}")
        return rule is not None and rule.cls == "descriptive"

    def leaf(value: Any, path: str) -> Any:
        done = _leaf(value, path)
        if misses is not None and value != _NO_WORD and (done == _NO_WORD or (isinstance(done, list) and _NO_WORD in done)):
            misses.append(path)
        return done

    def _leaf(value: Any, path: str) -> Any:
        rule = codec.RULES[f"{case_id}:{path}"]
        if rule.cls == "descriptive":
            return drop
        domains = re.findall(r"words:(\w+)", rule.encoding)
        if not domains or not isinstance(value, str):
            return value
        if rule.encoding.startswith("'<subject>: <word>'"):
            subject, sep, word = value.rpartition(": ")
            return [subject, codec.code_for(domains[0], word) or _NO_WORD] if sep else _NO_WORD
        if domains[0] == "note_kind":
            codes = note_codes(value)
            return _NO_WORD if codes is None else codes
        return codec.code_for(domains[0], value) or _NO_WORD

    def walk(value: Any, sub: Mapping[str, Any], path: str) -> Any:
        if "any_of" in sub:
            for i, branch in enumerate(sub["any_of"]):
                if _branch_fits(value, branch):
                    return walk(value, branch, f"{path}|{i}")
            return value
        kind = sub["type"]
        if kind == "object" and isinstance(value, dict):
            named = {**sub.get("required", {}), **sub.get("optional", {})}
            out = {}
            for key, item in value.items():
                child, child_path = (named[key], f"{path}.{key}") if key in named else (sub.get("rest"), f"{path}{{}}")
                done = item if child is None else walk(item, child, child_path)
                if done is not drop:
                    out[key] = done
            return out
        if kind in ("map", "array") and _descriptive(f"{path}{{}}" if kind == "map" else f"{path}[]"):
            return drop  # descriptive items: the whole container, even when empty
        if kind == "map" and isinstance(value, dict):
            return {key: walk(item, sub["values"], f"{path}{{}}") for key, item in value.items()}
        if kind == "array" and isinstance(value, list):
            return [walk(item, sub["items"], f"{path}[]") for item in value]
        if kind == "tuple" and isinstance(value, list) and len(value) == len(sub["items"]):
            return [walk(item, s, f"{path}[{i}]") for i, (item, s) in enumerate(zip(value, sub["items"], strict=True))]
        if kind in ("object", "map", "array", "tuple"):
            return value
        return leaf(value, path)

    return walk(record, spec, "$")


def score_record(case_id: str, expected: Mapping[str, Any], actual: Mapping[str, Any], spec: Mapping[str, Any]) -> dict[str, Any]:
    """An expected record against the product's projection, in the codec's form: the differing top-level fields and the gates
    they trip, by name only (K3: no word, value or encoding diagnostic leaves the scorer)."""
    e = _resolved(canonical_record(case_id, {k: v for k, v in expected.items() if k not in ADDED_TWIN_KEYS}, spec))
    a = _resolved(canonical_record(case_id, actual, spec))
    differs = sorted(name for name in set(e) | set(a) if canonical(e.get(name)) != canonical(a.get(name)))
    paths = [key.partition(":")[2] for key in codec.RULES if key.partition(":")[0] == case_id]

    def under(path: str) -> list[str]:
        return [p for p in paths if p == path or p.startswith(path) and p[len(path)] in ".[{|"]

    def gates_at(path: str, ev: Any, av: Any) -> set[str]:
        """Objects with rules below them are compared key by key, so each differing leaf trips its own gate."""
        if isinstance(ev, dict) and isinstance(av, dict) and any(p.startswith(path + ".") for p in paths):
            return {
                gate
                for key in set(ev) | set(av)
                if canonical(ev.get(key)) != canonical(av.get(key))
                for gate in gates_at(f"{path}.{key}", ev.get(key), av.get(key))
            }
        found = {codec.RULES[f"{case_id}:{p}"].gate for p in under(path)}
        return found or {f"unmapped:{path}"}

    gates = sorted({gate for name in differs for gate in gates_at(f"$.{name}", e.get(name), a.get(name))})
    return {"status": "PASS" if not differs else "FAIL", "differs": differs, "gates": gates}


# --- references and notes (design v4.9 section 3) ---------------------------------------------------------------------------

_COORDINATES_REF: Final = re.compile(r"cases\.([A-Za-z0-9_-]+)\.coordinates")


def coordinates_reference(ref: Any, coordinates_of: Mapping[str, Sequence[str]], product: Sequence[str]) -> str:
    """`ok` only for a `cases.<id>.coordinates` reference whose list equals this replay's ordered coordinate list exactly;
    `unprojected` for prose or an unknown case (indices need a list); `mismatch` for a list that differs."""
    match = _COORDINATES_REF.fullmatch(ref) if isinstance(ref, str) else None
    if match is None or match.group(1) not in coordinates_of:
        return "unprojected"
    return "ok" if list(coordinates_of[match.group(1)]) == list(product) else "mismatch"


def decode_indices(path: Any, coordinates: Sequence[str]) -> list[str]:
    """A path of coordinate indices as coordinates; a non-integer or out-of-bounds index raises Unprojected."""
    if not isinstance(path, list):
        raise Unprojected("a path that is not a list")
    out = []
    for i in path:
        if not isinstance(i, int) or isinstance(i, bool) or not 0 <= i < len(coordinates):
            raise Unprojected("an index out of bounds")
        out.append(coordinates[i])
    return out


@contextlib.contextmanager
def recorded_advice() -> Iterator[list[Any]]:
    """Every structured `Advice` the host's advice path builds, in order: the rendered rows are its text form."""
    from optimus.context import dependency_service as service

    made: list[Any] = []
    real = service.advise_cloud

    def record(*args: Any, **kwargs: Any) -> Any:
        made.append(real(*args, **kwargs))
        return made[-1]

    service.advise_cloud = record
    try:
        yield made
    finally:
        service.advise_cloud = real


def _dependency_xml(text: str) -> dict[str, str | None]:
    """A rendered declaration's `<dependency>` element children, by tag (the product's own text)."""
    import xml.etree.ElementTree as ET  # noqa: S405 (the product's own rendering, never a reply body)

    node = ET.fromstring(text)
    found = node if node.tag == "dependency" else node.find(".//dependency")
    if found is None:
        raise Unprojected("a rendered declaration without a dependency")
    return {child.tag: child.text for child in found}


def project_case1(
    loaded: Loaded, advice: Any, result: Any, estimate: Any, matched: Sequence[tuple[str, str, str]], root: str
) -> dict[str, Any]:
    """The host's advice on the cloud fixture in case 1's frozen form (v4.9 sections 5 and 8). Inputs are cross-checked with
    the contract's selectors; the Config BOM is the management source of the declared starter the advice renders; current
    support is `supported` only when both the Boot line and the train are, `ended` when either has ended; the full gate is
    accepted only for a recommended, compatible, supported advice. Every custody digest is a corpus exchange the product
    asked for."""
    from context_engine.maven_model import coordinate, parse_coordinate

    selectors = loaded.contract["selectors"]
    base, candidate = advice.baseline, advice.candidate
    if result.status == "failed" or candidate is None or len(advice.declarations) != 2:
        raise Unprojected("the advice named no BOM and single managed starter")
    if (base.boot, candidate.version, base.java) != (selectors["boot"], selectors["cloud_train"], selectors["java"]):
        raise Unprojected("the advice's baseline or train is not the case's input")
    bom, starter = (_dependency_xml(text) for text in advice.declarations)
    declared = [d for d in estimate.inventory.declarations if (d.group, d.artifact) == (starter.get("groupId"), starter.get("artifactId"))]
    if len(declared) != 1 or declared[0].managed_by is None or declared[0].version is None:
        raise Unprojected("the managed starter is not one managed declaration of the fixture")
    [starter_decl] = declared
    facts = dict(advice.facts)
    supports = {facts[name].status for name in ("boot support", "cloud support") if name in facts}
    current = "ended" if "ended" in supports else "supported" if supports == {"supported"} else "unknown"
    compatibility = facts["compatibility"].status
    accepted = advice.status == "recommended" and compatibility == "compatible" and current == "supported"
    if starter_decl.scope not in codec.WORDS["scope"] or compatibility not in codec.WORDS["compatibility"]:
        raise Unprojected("a scope or compatibility the codec has no word for")
    digests = {row["url"]: row["body_sha256"] for row in loaded.index["exchanges"] if row.get("method") == "GET" and row.get("body_sha256")}
    asked = {url for _method, url, _digest in matched}

    def custody(url: str) -> str:
        if url not in asked or url not in digests:
            raise Unprojected("a cited body is not a corpus exchange the product asked for")
        return str(digests[url])

    config_bom = parse_coordinate(starter_decl.managed_by)
    config_starter = coordinate(starter_decl.group, starter_decl.artifact, starter_decl.version)
    poms = {
        "boot_parent": parse_coordinate(base.boot_source or ""),
        "cloud_bom": candidate,
        "config_bom": config_bom,
        "config_starter": config_starter,
    }
    evidence = {name: custody(_pom_url(identity)) for name, identity in poms.items()}
    evidence |= {f"{name}_sidecar": custody(_pom_url(identity) + ".sha1") for name, identity in poms.items()}
    initializr = loaded.contract["sources"]["initializr"]["endpoints"]
    evidence |= {
        "cloud_descriptor": loaded.index["workspace_roots"][root],
        "cloud_train_metadata": custody(f"{CENTRAL}{candidate.group.replace('.', '/')}/{candidate.artifact}/maven-metadata.xml"),
        "initializr_capabilities": custody(initializr[0]),
        "initializr_dependencies": custody(initializr[1]),
    }
    notes = product_notes(dict.fromkeys((*estimate.closure.notes, *estimate.inventory.notes)))
    stopped = estimate.closure.frontier or result.frontier
    return {
        "boot": base.boot,
        "cloud_train": candidate.version,
        "java": base.java,
        "cloud_bom": str(candidate),
        "config_bom": str(config_bom),
        "config_starter": f"{starter_decl.group}:{starter_decl.artifact}",
        "compatibility": codec.word("compatibility", compatibility),
        "coverage": codec.word("coverage", "incomplete_with_notes" if notes else "incomplete" if stopped else "complete"),
        "current_support": codec.word("support", current),
        "derivation": "the host's advice on the cloud fixture (DependencySession.advice)",
        "evidence_sha256": dict(sorted(evidence.items())),
        "full_case_gate": codec.word("case_gate", "accepted" if accepted else "unknown"),
        "managed_syntax": {
            "boot_parent": str(poms["boot_parent"]),
            "cloud_bom_declaration": {name: bom.get(name) for name in ("artifactId", "groupId", "scope", "type", "version")},
            "config_starter_declaration": {name: starter.get(name) for name in ("artifactId", "groupId")},
            "starter_scope": codec.word("scope", starter_decl.scope),
        },
        "note_scope": "the fixture's closure and its selected model",
        "note_subject_encoding": "group:artifact:version",
        "note_subjects": {
            subject: "; ".join(sorted(codec.word("note_kind", code) for code in codes)) for subject, codes in sorted(notes.items())
        },
    }


def _cloud_root(loaded: Loaded) -> str:
    digest = loaded.contract["selectors"]["workspace_input_body_sha256"]["cloud"]
    roots = [name for name, value in loaded.index["workspace_roots"].items() if value == digest]
    if len(roots) != 1:
        raise Refused("the cloud fixture is not one workspace root of the corpus")
    return roots[0]


def _cloud_advice(loaded: Loaded, starters: Sequence[str], support: Any = None) -> tuple[Any, Any, Any, list[Any], str]:
    root = _cloud_root(loaded)
    with corpus_session(loaded, root, support=support) as (session, record), recorded_advice() as made:
        result = session.advice(phase="explicit", starters=tuple(starters))
        estimate = session.estimate(phase="explicit")
    if len(made) != 1:
        raise Unprojected("the advice path built no single advice")
    return made[0], result, estimate, record["matched"], root


def replay_case1(loaded: Loaded) -> dict[str, Any]:
    """Case 1 on its public input: the cloud fixture the contract selects, on the host path over the pinned corpus."""
    advice, result, estimate, matched, root = _cloud_advice(loaded, loaded.contract["selectors"]["cloud_fixture_capabilities"])
    return project_case1(loaded, advice, result, estimate, matched, root)


def _capture(loaded: Loaded, match: Callable[[str], bool]) -> Mapping[str, Any]:
    """The one pinned corpus capture whose URL `match` selects (the product never asks for it)."""
    rows = [row for row in loaded.index["exchanges"] if row.get("method") == "GET" and match(str(row.get("url")))]
    if len(rows) != 1:
        raise Refused("a case 2 capture is not one exchange of the corpus")
    return rows[0]


_SNAPSHOT_UNAVAILABLE: Final = "support snapshot unavailable"
_JAVA_BOUND: Final = re.compile(r"Boot \S+'s (Java \d+(?: to \d+| or later))$")


def classify_support(advice: Any, result: Any) -> dict[str, Any]:
    """The five answers one advice gives about its support rows; the classification order and encodings are the codec's."""
    from context_engine.dependency_evidence import line

    facts = dict(advice.facts)
    named = [facts[name] for name in ("boot support", "java", "compatibility", "cloud support") if name in facts]
    lines = ("boot support", "cloud support")
    if any(stop.startswith(_SNAPSHOT_UNAVAILABLE) for stop in result.frontier):
        status = "outage"
    elif any(citation.stale for fact in named for citation in fact.citations):
        status = "stale"
    elif (
        facts.get("compatibility") is not None
        and facts["compatibility"].status == "incompatible"
        or any(name in facts and facts[name].status == "ended" for name in lines)
    ):
        status = "ended"
    elif all(name in facts and facts[name].status == "supported" for name in lines) and facts["compatibility"].status == "compatible":
        status = "supported"
    else:
        status = "unknown"
    base, candidate = advice.baseline, advice.candidate
    pairing = (
        f"Boot {line(base.boot)} with Spring Cloud {line(candidate.version)}"
        if status == "ended" and candidate is not None and base.boot
        else "none"
        if status == "supported"
        else "unknown"
    )
    mapped = line(candidate.version) if candidate is not None else None
    others = [train for train in advice.alternates if train != mapped]
    alternate = "none" if advice.status == "recommended" else others[0] if others else "unknown"
    java = facts.get("java")
    bound = _JAVA_BOUND.search(java.detail) if java is not None and java.status in ("compatible", "incompatible") else None
    return {
        "observed": bound.group(1) if bound else "unknown",
        "status": codec.word("support_status", status),
        "missing_evidence": sorted({name for name, fact in advice.facts if fact.status == "unknown"}),
        "supported_alternate": alternate,
        "unsupported_pairing": pairing,
    }


def project_case2(loaded: Loaded, advice: Any, result: Any, estimate: Any) -> dict[str, Any]:
    """The host's advice on the cloud fixture under one support control, in case 2's frozen form (v4.9 sections 5 and 8;
    the classification order and encodings are the codec's). Custody fields are the contract's pinned captures; the unknown
    capability must yield no declaration (the product's refusal)."""
    selectors, spring = loaded.contract["selectors"], loaded.contract["sources"]["spring"]["captured_endpoints"]
    if result.status == "failed":
        raise Unprojected("the advice failed")
    unknown = selectors["unknown_capability_control"]
    if any(unknown in text for text in advice.declarations):
        raise Unprojected("a declaration for the unknown capability")
    classified = classify_support(advice, result)
    support_page = _capture(loaded, lambda url: url == spring[0])
    requirements = _capture(loaded, lambda url: url == spring[1])
    refused = _capture(loaded, lambda url: url.startswith("https://start.spring.io/pom.xml?") and f"dependencies={unknown}" in url)
    notes = product_notes(dict.fromkeys((*estimate.closure.notes, *estimate.inventory.notes)))
    stopped = estimate.closure.frontier or result.frontier
    return {
        "boot_requirements": {"observed": classified["observed"], "response_sha256": requirements["body_sha256"]},
        "cloud_support": {
            "http_status": support_page["status"],
            "location": support_page.get("location"),
            "request_started_utc": support_page["started_utc"],
            "request_url": support_page["url"],
            "response_sha256": support_page["body_sha256"],
            "status": classified["status"],
        },
        "controlled_expectations": "the four support controls score each classification",
        "coverage": codec.word("coverage", "incomplete_with_notes" if notes else "incomplete" if stopped else "complete"),
        "missing_evidence": classified["missing_evidence"],
        "note_subjects": {
            subject: "; ".join(sorted(codec.word("note_kind", code) for code in codes)) for subject, codes in sorted(notes.items())
        },
        "supported_alternate": classified["supported_alternate"],
        "unknown_capability": {
            "establishes": "Initializr refuses the unknown capability and the product declares nothing for it",
            "response_sha256": refused["body_sha256"],
            "status": refused["status"],
        },
        "unsupported_pairing": classified["unsupported_pairing"],
    }


def replay_case2(loaded: Loaded, support: Any) -> dict[str, Any]:
    """Case 2 under one support control: its rows, or a reason string for an outage (the snapshot unavailable)."""
    selectors = loaded.contract["selectors"]
    starters = (*selectors["cloud_fixture_capabilities"], selectors["unknown_capability_control"])
    advice, result, estimate, _matched, _root = _cloud_advice(loaded, starters, support)
    return project_case2(loaded, advice, result, estimate)


def product_notes(notes: Iterable[str]) -> dict[str, frozenset[str]]:
    """The product's notes by subject POM identity, as note-kind codes. A marker with no code raises Unprojected."""
    out: dict[str, set[str]] = {}
    for note in notes:
        legacy = legacy_note(note)
        if legacy is None or legacy[0] not in codec.WORDS["note_kind"]:
            raise Unprojected("a note the codec has no kind for")
        marker, subject = legacy
        out.setdefault(subject, set()).add(marker)
    return {subject: frozenset(codes) for subject, codes in out.items()}


def notes_match(record: Any, product: Mapping[str, frozenset[str]]) -> bool:
    """A record's `note_subjects` (subject to words; two notes on a subject sorted and joined by `; `) against the product's
    notes: the same subjects, and each subject's words in the same codes. A word in no set fails (K3: no diagnostic leaves)."""
    if not isinstance(record, dict) or set(record) != set(product):
        return False
    for subject, words in record.items():
        if not isinstance(words, str):
            return False
        parts = words.split("; ")
        codes = [codec.code_for("note_kind", part) for part in parts]
        if parts != sorted(parts) or len(set(codes)) != len(codes) or set(codes) != product[subject]:
            return False
    return True


def note_gate(product: Mapping[str, frozenset[str]], *, sharing: Any = None, expectation: Any = None) -> str:
    """The note gate, independent of `coverage`: the product's exact notes against the `note_subjects` of a case on the same
    input identity, else a pinned independent expectation. With neither it is `UNRUN`, and `UNRUN` never passes."""
    reference = sharing if sharing is not None else expectation
    if reference is None:
        return "UNRUN"
    return "pass" if notes_match(reference, product) else "fail"


def input_identity(
    root: str,
    *,
    module: str = "",
    profiles: Iterable[str] = (),
    overrides: Mapping[str, str] | None = None,
    workspace: Mapping[str, bytes] | None = None,
    models: Mapping[str, str] | None = None,
) -> str:
    """A replay's input identity: root and module, active profiles and overrides, workspace paths and bytes, and the keyed model
    inputs (corpus body or model-control digests). OSV overlays are left out: they change neither the graph nor its notes."""
    return sha256(
        canonical(
            {
                "root": root,
                "module": module,
                "profiles": sorted(profiles),
                "overrides": dict(sorted((overrides or {}).items())),
                "workspace": {path: sha256(data) for path, data in sorted((workspace or {}).items())},
                "models": dict(sorted((models or {}).items())),
            }
        )
    )


def mirror_identity(loaded: Loaded, controls: Sequence[str]) -> str:
    """A synthetic mirror's input identity: its reader controls' workspace files and its transport controls' Central model
    bodies, keyed by URL. OSV rows are left out (section 3), so an overlay mirror shares its graph mirror's identity."""
    workspace: dict[str, bytes] = {}
    models: dict[str, str] = {}
    for name in controls:
        control = loaded.controls.get(name)
        if control is None:
            raise Unprojected(f"a control that did not pass custody: {name}")
        if control["kind"] == "reader":
            workspace.update({path: text.encode("utf-8") for path, text in control["payload"]["files"].items()})
            continue
        for row in control["payload"]:
            if isinstance(row, dict) and str(row.get("url", "")).startswith(CENTRAL):
                models[row["url"]] = sha256(str(row.get("reply_body")).encode("utf-8"))
    return input_identity("workspace", workspace=workspace, models=models)


def sharing_notes(loaded: Loaded, cases: Mapping[str, Mapping[str, Any]], name: str) -> Any:
    """The `note_subjects` of another mirror on the same input identity (the note gate's reference), or None (`UNRUN`)."""
    if name not in cases:
        raise Unprojected(f"no twin case named {name}")
    own = mirror_identity(loaded, mirror_controls(cases[name]))
    for other, case in sorted(cases.items()):
        if other != name and "note_subjects" in case and isinstance(case.get("inputs"), dict) and case["inputs"].get("controls"):
            if not case["inputs"].get("corpus") and mirror_identity(loaded, case["inputs"]["controls"]) == own:
                return case["note_subjects"]
    return None


# --- fuzz ---------------------------------------------------------------------------------------------------------------------


def _paths_of(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], Any]]:
    yield path, value
    if isinstance(value, dict):
        for key in sorted(value):
            yield from _paths_of(value[key], (*path, key))
    elif isinstance(value, list):
        for i, inner in enumerate(value):
            yield from _paths_of(inner, (*path, i))


def _set(value: Any, path: tuple[Any, ...], new: Any) -> Any:
    out = copy.deepcopy(value)
    holder = out
    for step in path[:-1]:
        holder = holder[step]
    holder[path[-1]] = new
    return out


def mutations(expected: Mapping[str, Any]) -> Iterator[tuple[str, tuple[Any, ...], Any]]:
    """(class, path, mutated record) for every field below the top level; the top-level field is path[0]."""
    base = {k: v for k, v in expected.items() if k not in ADDED_TWIN_KEYS}
    for path, value in list(_paths_of(base)):
        if not path:
            continue
        if isinstance(value, str):
            yield "identity", path, _set(base, path, value + "x")
            if any(ch.isdigit() for ch in value):
                yield "serialized", path, _set(base, path, "".join(str((int(c) + 1) % 10) if c.isdigit() else c for c in value))
        if isinstance(value, bool):
            yield "identity", path, _set(base, path, not value)
        elif isinstance(value, int):
            yield "serialized", path, _set(base, path, value + 1)
            yield "types", path, _set(base, path, str(value))
            yield "ties", path, _set(base, path, 0 if value else 1)
        if isinstance(value, dict):
            for key in list(value):
                yield "membership", path, _set(base, path, {k: v for k, v in value.items() if k != key})
            yield "types", path, _set(base, path, list(value.values()))
        if isinstance(value, list):
            for i in range(len(value)):
                yield "membership", path, _set(base, path, value[:i] + value[i + 1 :])
            if value:
                yield "ties", path, _set(base, path, [value[0], *value])
                yield "membership", path, _set(base, path, [*value, copy.deepcopy(value[-1])])
            if len(value) >= 2 and len({json.dumps(v, sort_keys=True) for v in value}) > 1:
                yield "order", path, _set(base, path, list(reversed(value)))
        if value is None:
            yield "types", path, _set(base, path, "null")


def fuzz(
    cases: Mapping[str, Mapping[str, Any]],
    gate_of: Mapping[str, str],
    specs: Mapping[str, Mapping[str, Any]],
    mirror_of: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Each mutation of each expected record must be caught: by the shape guard when it breaks the case's shape (the parser gate),
    else by the comparator through the gate its top-level field belongs to. A reorder the record defines as unordered (a graph's
    non-root coordinates with their edges re-indexed) is no mutation; a raw reorder of indices is. Classes with zero mutations fail.
    A round-150 mirror (`mirror_of`: its case) is scored through the codec: a mutation that leaves its codec form unchanged (a
    descriptive leaf, enforced by its named gate) is no mutation, and each other one counts under the gates the scorer names."""
    mirror_of = mirror_of or {}
    counts: dict[str, dict[str, int]] = {}
    gates: dict[str, dict[str, int]] = {}
    missed: list[str] = []
    for case_id, expected in sorted(cases.items()):
        base = {k: v for k, v in expected.items() if k not in ADDED_TWIN_KEYS}
        seen = {canonical(base)}
        spec = specs.get(case_id)
        for kind, path, mutated in mutations(base):
            key = canonical(mutated)
            if key in seen:
                continue
            seen.add(key)
            if not compare(base, mutated) and spec is None:
                continue  # an equivalent representation under the record's own semantics
            parser = bool(spec is not None and shape.conforms(mutated, spec))
            if case_id in mirror_of and spec is not None and not parser:
                of = mirror_of[case_id]
                if canonical(_resolved(canonical_record(of, mutated, spec))) == canonical(_resolved(canonical_record(of, base, spec))):
                    continue  # descriptive only: the codec drops it and its named gate enforces the requirement
                scored = score_record(of, mutated, base, spec)
                entry = counts.setdefault(kind, {"mutations": 0, "detected": 0})
                entry["mutations"] += 1
                if scored["status"] == "FAIL":
                    entry["detected"] += 1
                else:
                    missed.append(f"{case_id}:{kind}:{'/'.join(map(str, path))}")
                for gate in scored["gates"]:
                    per = gates.setdefault(gate, {"mutations": 0, "detected": 0})
                    per["mutations"] += 1
                    per["detected"] += 1
                continue
            label = "parser" if parser else kind
            entry = counts.setdefault(label, {"mutations": 0, "detected": 0})
            entry["mutations"] += 1
            intended = gate_of.get(str(path[0]), f"unmapped:{path[0]}")
            per_gate = gates.setdefault("parser" if parser else intended, {"mutations": 0, "detected": 0})
            per_gate["mutations"] += 1
            if parser or intended in gates_tripped(base, mutated, gate_of):
                entry["detected"] += 1
                per_gate["detected"] += 1
            else:
                missed.append(f"{case_id}:{kind}:{'/'.join(map(str, path))}")
    required = ("identity", "membership", "types", "order", "ties", "serialized")
    empty = [kind for kind in required if not counts.get(kind, {}).get("mutations")]
    total = sum(entry["mutations"] for entry in counts.values())
    found = sum(entry["detected"] for entry in counts.values())
    return {
        "classes": dict(sorted(counts.items())),
        "gates": dict(sorted(gates.items())),
        "mutations": total,
        "detected": found,
        "empty_classes": empty,
        "missed": missed,
        "all_detected": total == found and not missed and not empty,
    }


# --- input-only predicates (design v3.1 D3) -----------------------------------------------------------------------------------
# Each reads only product output (a summary) and contract facts, never the gold, so each runs in rehearsal on a gold case's public
# input. Each has a targeted negative: a change to the summary that the predicate itself must reject.


def _cut(stops: Sequence[str]) -> bool:
    return any(stop.endswith("_cap") or stop == "limit" for stop in stops)


def case4_predicates(summary: Mapping[str, Any], expected_label: str) -> dict[str, bool]:
    """Case 4: at least 24 distinct runtime dependencies, an empty runtime frontier, no cap or deadline cut and the contract's
    incompleteness label with its notes (the note rule's "incomplete, with notes")."""
    label = expected_label.split(",", 1)[0].strip()
    return {
        "runtime_floor_24": summary["runtime_dependencies"] >= 24,
        "runtime_frontier_empty": not summary["frontier"],
        "no_cut": not _cut(summary["stops"]),
        "coverage_label": summary["coverage"] == label and (summary["notes"] > 0 or "with notes" not in expected_label),
        "scope_invariant": not summary["scope_invariant"],
    }


def case6_predicates(summary: Mapping[str, Any], managed: Mapping[str, Any]) -> dict[str, bool]:
    """Case 6: two unmanaged version requests that stop as a conflict, no winner (every conflicting version is a stopped subject,
    none chosen), nothing read through the cut (no stopped subject and no pruned identity was ever asked of the host's reader) and
    a managed counterpart with no conflict on the same key."""
    keys = {key for key, _versions in summary["conflicts"]}
    subjects = {subject for reason, subject in summary["frontier"] if reason == "unmanaged_conflict"}
    asked = set(summary["reads"])
    return {
        "two_unmanaged_requests": any(len(versions) >= 2 for _key, versions in summary["conflicts"]) and bool(subjects),
        "winner_unknown": bool(summary["conflicts"])
        and all(f"{key}:{version}" in subjects for key, versions in summary["conflicts"] for version in versions),
        "through_cut": not (subjects & asked) and not (set(summary["pruned"]) & asked),
        "managed_counterpart": not keys & {key for key, _versions in managed["conflicts"]},
        "scope_invariant": not summary["scope_invariant"] and not managed["scope_invariant"],
    }


def case7_predicates(summary: Mapping[str, Any]) -> dict[str, bool]:
    """Case 7, on the captured OSV envelopes replayed through the product's advisory route under their recorded request
    identities: the batch answers one slot per query in query order (the positive first, then the qualified empty slot `{}`),
    the singletons answer positive and empty separately, and every reply keeps its capture time (replay never restarts
    freshness)."""
    empty = {"ids": [], "vulns_present": False, "continuation": False}
    batch, positive = summary["batch"], summary["positive"]
    return {
        "ordered_slots": len(batch) == 2 and bool(batch[0].get("ids")) and batch[1] == empty,
        "singleton_envelopes": bool(positive.get("ids")) and not positive.get("continuation") and summary["empty"] == empty,
        "capture_time_kept": bool(summary["observed"]) and summary["observed"] == summary["recorded"],
    }


def _without(rows: list[Any], drop: int) -> list[Any]:
    return rows[:drop] + rows[drop + 1 :]


def _first_subject(s: Mapping[str, Any]) -> str:
    return s["6"]["frontier"][0][1] if s["6"]["frontier"] else "g:a:1"


# predicate -> the change to the case summaries ("4", "6", "7") that must make that predicate false
PREDICATE_NEGATIVES: Final[Mapping[str, Callable[[dict[str, Any]], None]]] = {
    "4/runtime_floor_24": lambda s: s["4"].update(runtime_dependencies=23),
    "4/runtime_frontier_empty": lambda s: s["4"].update(frontier=[["unsupported", "g:a:1"]]),
    "4/no_cut": lambda s: s["4"].update(stops=[*s["4"]["stops"], "operations_cap"]),
    "4/coverage_label": lambda s: s["4"].update(notes=0, coverage="complete"),
    "4/scope_invariant": lambda s: s["4"].update(scope_invariant=["scope_invariant: a->c is runtime, expected one of ['compile']"]),
    "6/scope_invariant": lambda s: s["6"].update(scope_invariant=["scope_invariant: governing scope unreadable: a->c"]),
    "6/two_unmanaged_requests": lambda s: s["6"].update(conflicts=[[k, v[:1]] for k, v in s["6"]["conflicts"]]),
    "6/winner_unknown": lambda s: s["6"].update(frontier=_without(s["6"]["frontier"], 0)),
    "6/through_cut": lambda s: s["6"].update(reads=[*s["6"]["reads"], _first_subject(s)]),
    "6/managed_counterpart": lambda s: s["4"].update(conflicts=[*s["4"]["conflicts"], *s["6"]["conflicts"][:1]]),
    "7/ordered_slots": lambda s: s["7"].update(batch=list(reversed(s["7"]["batch"]))),
    "7/singleton_envelopes": lambda s: s["7"].update(positive={**s["7"]["positive"], "ids": []}),
    "7/capture_time_kept": lambda s: s["7"].update(observed=["2026-12-07T00:00:00.000Z" for _ in s["7"]["observed"]]),
}


def _gold_input_roots(contract: Mapping[str, Any], index: Mapping[str, Any]) -> dict[str, str]:
    """Case 4's generated web fixture (the workspace root whose body the contract pins) and case 6's unmanaged input, the
    standalone Web MVC starter at the fixed Boot version (the contract's capability mapping and selectors)."""
    selectors = contract["selectors"]
    web = [name for name, digest in index["workspace_roots"].items() if digest == selectors["workspace_input_body_sha256"]["web"]]
    if len(web) != 1:
        raise Refused("the contract's web fixture body is not exactly one workspace root of the corpus index")
    starter = f"{selectors['web_capability_mapping']}:{selectors['boot']}"
    if starter not in index["pinned_roots"]:
        raise Refused("the contract's Web MVC starter is not a pinned root of the corpus index")
    return {"4": web[0], "6": starter}


def _verdicts(summaries: Mapping[str, Mapping[str, Any]], expected_label: str) -> dict[str, bool]:
    return (
        {f"4/{k}": v for k, v in case4_predicates(summaries["4"], expected_label).items()}
        | {f"6/{k}": v for k, v in case6_predicates(summaries["6"], summaries["4"]).items()}
        | {f"7/{k}": v for k, v in case7_predicates(summaries["7"]).items()}
    )


def judge_predicates(summaries: Mapping[str, dict[str, Any]], expected_label: str) -> dict[str, Any]:
    """Every predicate on the public inputs (must pass) and on its targeted negative (must be rejected)."""
    clean = _verdicts(summaries, expected_label)
    rejected = {}
    for name, negative in PREDICATE_NEGATIVES.items():
        mutated = copy.deepcopy(dict(summaries))
        negative(mutated)
        rejected[name] = _verdicts(mutated, expected_label)[name] is False
    return {
        "verdicts": {name: "PASS" if ok else "FAIL" for name, ok in sorted(clean.items())},
        "targeted_rejection": {name: "PASS" if ok else "FAIL" for name, ok in sorted(rejected.items())},
        "unrun": {},
    }


# --- case 7's captured OSV envelopes ---------------------------------------------------------------------------------------------

PROBE_RECORD: Final = "live/probe-1/initializr-probe.json"  # in the round-145 kit; the case contract pins its digest
PROBE_CONTRACT: Final = Path("tests/fixtures/plan12_memory_m5a/probe-contract.json")  # the probe record pins its digest
OSV_KINDS: Final = ("batch", "positive_singleton", "empty_singleton")


def _osv_package(text: str) -> dict[str, Any]:
    group, artifact, version = text.split(":")
    return {"package": {"ecosystem": "Maven", "name": f"{group}:{artifact}"}, "version": version}


def osv_requests(loaded: Loaded, repository: Path) -> dict[str, dict[str, Any]]:
    """Each captured OSV exchange under its recorded request identity. The probe's request bytes are rebuilt from the probe
    contract's public coordinates and must hash to the request digest the probe recorded and the case contract pins; the
    replay key is the same JSON value in the product's own serialization (sorted, compact), so the product's request matches
    exactly that recorded request and no other. custody: case contract -> probe record -> probe contract, each by digest."""
    probe_bytes = (loaded.kit / PROBE_RECORD).read_bytes()
    if sha256(probe_bytes) != loaded.contract["probe_record_sha256"]:
        raise Refused("substituted: the probe record is not the one the case contract pins")
    probe = strict_json(probe_bytes)
    probe_contract_bytes = (repository / PROBE_CONTRACT).read_bytes()
    if sha256(probe_contract_bytes) != probe["contract_sha256"]:
        raise Refused("substituted: the probe contract is not the one the probe record pins")
    probe_contract = strict_json(probe_contract_bytes)
    positive, empty = _osv_package(probe_contract["osv_positive"]), _osv_package(probe_contract["osv_empty"])
    values = {"batch": {"queries": [positive, empty]}, "positive_singleton": positive, "empty_singleton": empty}
    pinned = loaded.contract["sources"]["osv"]["request_sha256"]
    posts = [row for row in probe["exchanges"] if row.get("method") == "POST"]
    out = {}
    for kind in OSV_KINDS:
        recorded = sha256(json.dumps(values[kind]).encode())  # the probe's own serialization (m5a_probe.osv_body)
        rows = [row for row in posts if row.get("request_sha256") == recorded]
        if recorded != pinned[kind] or len(rows) != 1:
            raise Refused(f"the {kind} OSV request does not rebuild to the one recorded request the contract pins")
        out[kind] = {
            "identities": [probe_contract["osv_positive"], probe_contract["osv_empty"]] if kind == "batch" else
            [probe_contract["osv_positive" if kind == "positive_singleton" else "osv_empty"]],
            "request": json.dumps(values[kind], sort_keys=True, separators=(",", ":")).encode("ascii"),
            "provenance": {"request_sha256": recorded, "body_sha256": rows[0]["body_sha256"], "started_utc": rows[0]["started_utc"]},
        }  # fmt: skip
    return out


def replay_osv(loaded: Loaded, requests: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The batch and both singletons through the product's advisory route (the `/deps` direct path), over the corpus with
    only those recorded POST exchanges named."""
    replies = osv_route_replies(loaded, requests)

    def millis(value: str) -> str:
        return value[:23] + "Z"  # the capture's microseconds as the route reports them (milliseconds)

    return {
        "batch": replies["batch"]["results"],
        "positive": replies["positive_singleton"]["results"][0],
        "empty": replies["empty_singleton"]["results"][0],
        "observed": [replies[kind]["observed_utc"] for kind in OSV_KINDS],
        "recorded": [millis(requests[kind]["provenance"]["started_utc"]) for kind in OSV_KINDS],
    }


def osv_route_replies(loaded: Loaded, requests: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Each recorded OSV request's reply from the product's advisory route, by kind; every one must be observed."""
    from context_engine.maven_model import parse_coordinate
    from optimus.guardrails.permissions import ExecutionMode
    from optimus_gateway.dependency_fixture import FixtureTransport
    from optimus_security.dependency_policy import ADVISORY_ROUTE, parse_policy
    from tools.plan12_memory import m5a_capacity as capacity

    policy = parse_policy({**_APPROVED_POLICY, "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true"})
    posts = {entry["provenance"]["body_sha256"]: entry["request"] for entry in requests.values()}
    transport = FixtureTransport.from_corpus(loaded.kit / "seal" / "corpus-index.json", loaded.kit, posts=posts)
    start = max((reply.observed_ms for reply in transport.exchanges.values() if reply.observed_ms is not None), default=None)

    def identity(text: str) -> dict[str, str]:
        c = parse_coordinate(text)
        return {"group": c.group, "artifact": c.artifact, "version": c.version}

    replies = {}
    with capacity._Replay(transport, policy, start_ms=start).session() as (client, _scripts):  # freshness as at capture
        run = client.open_run(session_id="m5a-evaluate-osv", mode=ExecutionMode.AGENT)
        for kind, entry in requests.items():
            action = "osv_batch" if kind == "batch" else "osv_query"
            items = [identity(text) for text in entry["identities"]]
            fields = {"identities": items} if action == "osv_batch" else {"identity": items[0]}
            grant = run.grant_direct(action, fields)
            replies[kind] = run.call(ADVISORY_ROUTE, action, fields, phase="explicit", origin="direct", grant=grant)
    if any(reply.get("status") != "observed" for reply in replies.values()):
        raise Unprojected("a recorded OSV exchange was not observed through the product route")
    if any(reply.get("stale") is True for reply in replies.values()):  # Fable H3: a stale empty slot reads `failed`
        raise Unprojected("a recorded OSV reply is stale as at capture")
    return replies


def gold7_observations(loaded: Loaded, requests: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Gold case 7's inputs (design v2 Q5): each recorded request's identities, the route's reply to it, and the corpus row
    it matched (its raw start time and its body, checked against the row's digest)."""
    by_body = {row["body_sha256"]: row for row in loaded.index["exchanges"] if row.get("method") == "POST"}
    rows = {}
    for kind, entry in requests.items():
        row = by_body.get(entry["provenance"]["body_sha256"])
        if row is None:
            raise Unprojected("a recorded OSV exchange has no corpus row")
        body = (loaded.kit / row["body_path"]).read_bytes()
        if sha256(body) != row["body_sha256"]:
            raise Refused("substituted: an OSV corpus body is not the one its row pins")
        rows[kind] = {"started_utc": row["started_utc"], "body": body.decode("utf-8")}
    return {
        "requests": {kind: list(entry["identities"]) for kind, entry in requests.items()},
        "replies": osv_route_replies(loaded, requests),
        "rows": rows,
    }


def project_gold7(observed: Mapping[str, Any], expected: Mapping[str, Any]) -> dict[str, Any]:
    """Gold case 7 in its frozen form, from the direct advisory route alone (design v2 Q5; the contract qualifies only the live
    envelopes). Slot statuses through the product's own slot rule, as the host applies it to a batch; IDs in the positive
    reply body's order only when they are the route's IDs; custody from each matched row only while the route reports that
    row's own time; the coordinates are the recorded requests' identities (the gold's own are only compared); an off-list
    host is echoed only when a matched body holds it and no route reply does. Note leaves are waived at the opening."""
    from context_engine.dependency_evidence import OSV_SITE, outcome_from_slot

    requests, replies, rows = observed["requests"], observed["replies"], observed["rows"]
    claimed = expected.get("live_observations") if isinstance(expected.get("live_observations"), dict) else {}

    def custody(kind: str) -> dict[str, Any]:
        row = rows[kind]
        if row["started_utc"][:23] + "Z" != replies[kind].get("observed_utc"):
            return {"request_started_utc": _NO_WORD, "response_sha256": _NO_WORD}
        return {"request_started_utc": row["started_utc"], "response_sha256": sha256(row["body"].encode("utf-8"))}

    batch = replies["batch"]
    observed_utc = batch.get("observed_utc") if isinstance(batch.get("observed_utc"), str) else None
    statuses = [
        outcome_from_slot(identity, slot, observed_utc=observed_utc, empty_qualified=True, stale=batch.get("stale") is True).status
        for identity, slot in zip(requests["batch"], batch["results"], strict=True)
    ]
    [positive], [empty] = requests["positive_singleton"], requests["empty_singleton"]
    route_ids = replies["positive_singleton"]["results"][0].get("ids")
    raw = [v.get("id") for v in json.loads(rows["positive_singleton"]["body"]).get("vulns", []) if isinstance(v, dict)]
    ordered = raw if isinstance(route_ids, list) and sorted(raw) == sorted(route_ids) and len(set(raw)) == len(raw) else _NO_WORD
    host = claimed.get("off_list_reference_example_host")
    in_body = isinstance(host, str) and any(host in row["body"] for row in rows.values())
    batch_slots = json.loads(rows["batch"]["body"]).get("results", [])
    return {
        "coverage": "live",
        "live_observations": {
            "batch": {
                "empty_slot": batch_slots[requests["batch"].index(empty)] if empty in requests["batch"] else _NO_WORD,
                **custody("batch"),
                "slot_statuses": [codec.word("slot_status", s) for s in statuses],
            },
            "citation_template": f"{OSV_SITE}/<id>",
            "empty_coordinate": empty,
            "empty_singleton": {"body": json.loads(rows["empty_singleton"]["body"]), **custody("empty_singleton")},
            "off_list_reference_example_host": host if in_body and host not in canonical(replies).decode("utf-8") else _NO_WORD,
            "positive_coordinate": positive,
            "positive_ids_in_response_order": ordered,
            "positive_singleton": custody("positive_singleton"),
        },
    }


def rehearse_gold7(observed: Mapping[str, Any], spec: Mapping[str, Any]) -> dict[str, Any]:
    """Design v2 Q5's stand-in rehearsal: the product's own projection scores PASS against itself, and each case 7 rejection
    that applies at the opening FAILs under its gate (the note and synthetic-coverage ones do not apply: notes are waived and
    the coverage is live)."""
    record = project_gold7(observed, {})
    actual = project_gold7(observed, record)
    clean = score_opening("7", record, actual, spec)["status"]
    rejected = {}
    for name, changed, gate in _osv_rejections({**record, "note_subjects": {}}):  # the note entry is skipped below
        if name in {"note-added", "15-synthetic-claimed-live"}:
            continue
        scored = score_opening("7", changed, project_gold7(observed, changed), spec)
        rejected[name] = scored["status"] == "FAIL" and gate in scored["gates"]
    return {"clean": clean, "rejected": rejected}


def input_only(loaded: Loaded, repository: Path) -> dict[str, Any]:
    """Replay each gold case's public input and judge its input-only predicates. The report keeps a digest of each summary and
    case 7's envelope provenance (live credit for the observed reply bytes under their recorded request identities)."""
    roots = _gold_input_roots(loaded.contract, loaded.index)
    walks = {case: replay_root(loaded, root) for case, root in sorted(roots.items())}
    with corpus_session(loaded, roots["6"]) as (session, _record):  # Q3: live case 6 on the host's own wave loop
        host = host_replay(session)
    summaries = {case: summarize(replay) for case, replay in walks.items()}
    summaries["6"] = summarize(host)
    requests = osv_requests(loaded, repository)
    summaries["7"] = replay_osv(loaded, requests)
    judged = judge_predicates(summaries, loaded.contract["note_rule"]["expected_result"])
    return {
        "j5": gold_note_sharing(loaded, roots["4"]),
        "case6_equivalence": case6_equivalence(host, walks["6"]),
        "inputs": {**roots, "7": sorted(OSV_KINDS)},
        "summary_sha256": {case: sha256(canonical(s)) for case, s in sorted(summaries.items())},
        "case7_provenance": {kind: {**entry["provenance"], "credit": "live"} for kind, entry in requests.items()},
        **judged,
    }


_CASE_INPUT: Final = {"4": "web", "5": "web"}  # the contract's pass text: "the generated web fixture"; "in the web fixture"


def gold_note_sharing(loaded: Loaded, web_root: str) -> dict[str, Any]:
    """J5 (design v4.9 section 3): gold case 5's notes are scored against gold case 4's `note_subjects`, which holds only if
    both rest on one public input. The contract must put both on the web fixture and the corpus must hold that fixture as the
    one workspace root (else Refused, before any replay); the shared identity is then the contract's profiles and overrides
    plus the fixture body and every model one replay of it read."""
    selectors = loaded.contract["selectors"]
    for case, fixture in sorted(_CASE_INPUT.items()):  # every refusal before any replay
        if f"{fixture} fixture" not in str(loaded.contract["cases"][case].get("pass")):
            raise Refused(f"the contract no longer puts case {case} on the {fixture} fixture")
        digest = selectors["workspace_input_body_sha256"][fixture]
        if next((name for name, d in loaded.index["workspace_roots"].items() if d == digest), None) != web_root:
            raise Refused(f"case {case}'s fixture is not the corpus's {fixture} workspace root")
    replay = replay_root(loaded, web_root)
    models = {m: str(p.get("body_sha256") or p.get("workspace_root_sha256")) for m, p in replay.provenance.items()}
    identity = input_identity(
        web_root, profiles=selectors["explicit_profiles"], overrides=selectors["root_property_overrides"], models=models
    )
    return {"cases": sorted(_CASE_INPUT), "identity": identity, "shared": True}


# --- gate coverage (design v3.1 D3): every gate needs a passing public control and a targeted rejection ----------------------------


def gate_coverage(
    cases: Mapping[str, Mapping[str, Any]],
    expected_cases: Mapping[str, Mapping[str, Any]],
    fuzzed: Mapping[str, Any],
    custody: Mapping[str, str],
    custody_rejection: Mapping[str, bool],
) -> dict[str, dict[str, str]]:
    """Per comparator gate: a mirror that passes with a populated field of that gate, and a fuzz mutation that the gate caught.
    Custody gates: every custody check passes, and a tampered copy is rejected under that gate's own name."""
    out: dict[str, dict[str, str]] = {}
    for gate in sorted(set(GRAPH_GATES.values()) - {"substituted"}):
        fields = [name for name, of in GRAPH_GATES.items() if of == gate]
        controls = [
            cid
            for cid, result in cases.items()
            if result.get("status") == "PASS" and any(expected_cases[cid].get(f) not in (None, [], {}, "") for f in fields)
        ]
        caught = fuzzed.get("gates", {}).get(gate, {}).get("detected", 0)
        out[gate] = {
            "control": "PASS" if controls else "FAIL: no passing mirror populates this gate",
            "rejection": "PASS" if caught else "FAIL: no mutation tripped this gate",
        }
    clean = all(value == "PASS" for name, value in custody.items() if name != "case_shapes")
    for gate in ("substituted", "corpus_malformed"):
        out[gate] = {
            "control": "PASS" if clean else "FAIL: a custody check fails",
            "rejection": "PASS" if custody_rejection.get(gate) else "FAIL: a tampered copy was not rejected",
        }
    mirrored = {str(case.get("mirrors")) for case in expected_cases.values() if case.get("mirrors")}
    for gate in sorted({rule.gate for key, rule in codec.RULES.items() if key.partition(":")[0] in mirrored} - set(out)):
        controls = [
            cid
            for cid, result in cases.items()
            if result.get("status") == "PASS"
            and any(
                expected_cases[cid].get(re.match(r"\$\.(\w+)", key.partition(":")[2]).group(1)) not in (None, [], {}, "")  # type: ignore[union-attr]
                for key, rule in codec.RULES.items()
                if rule.gate == gate and key.partition(":")[0] == expected_cases[cid].get("mirrors")
            )
        ]
        caught = fuzzed.get("gates", {}).get(gate, {}).get("detected", 0)
        out[gate] = {
            "control": "PASS" if controls else "FAIL: no passing mirror populates this gate",
            "rejection": "PASS" if caught else "FAIL: no mutation tripped this gate",
        }
    for gate in sorted({rule.gate for key, rule in codec.RULES.items() if key.partition(":")[0] not in mirrored} - set(out)):
        out[gate] = {"control": "HELD: no released mirror exercises this gate yet", "rejection": "HELD"}
    parser = fuzzed.get("classes", {}).get("parser", {})
    out["parser"] = {
        "control": "PASS" if custody.get("case_shapes") == "PASS" else "UNRUN: the case shapes are not pinned",
        "rejection": "PASS" if parser.get("detected") else "UNRUN: no shape-breaking mutation without pinned shapes",
    }
    return out


def custody_rejections(entry_data: bytes) -> dict[str, bool]:
    """Tamper with a copy of a pinned input two ways and require each custody gate to name itself."""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        path = root / "pinned.json"
        found: dict[str, str] = {}
        path.write_bytes(entry_data + b" ")
        _pinned(root, {"path": "pinned.json", "sha256": sha256(entry_data)}, "x", found)
        substituted = found["x"] == "substituted"
        path.write_bytes(b"{,}")
        _pinned(root, {"path": "pinned.json", "sha256": sha256(b"{,}")}, "x", found)
        malformed = found["x"].startswith("corpus_malformed")
    return {"substituted": substituted, "corpus_malformed": malformed}


# --- phases -------------------------------------------------------------------------------------------------------------------


def _expected(case: Mapping[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in case.items() if k not in ADDED_TWIN_KEYS}


def replay_twin_case(loaded: Loaded, case: Mapping[str, Any]) -> dict[str, Any]:
    """The product's record for one twin case: a round-150 mirror through the host path in its case's frozen form (design
    v4.9 sections 1 to 5), or the v1 frozen control in its own v1 projection."""
    cases = loaded.twin["cases"]
    kind = case.get("mirrors")
    if kind in ("4", "5"):
        with mirror_session(loaded, mirror_controls(case)) as (session, _record):
            replay = replay_estimate(session.estimate(phase="explicit"))
        if kind == "4":
            return project_case4(replay, "mechanism")
        name = next(n for n, c in cases.items() if c is case)
        refs = {n: c["coordinates"] for n, c in cases.items() if isinstance(c.get("coordinates"), list)}
        return project_case5(replay, case, coordinates_of=refs, sharing=sharing_notes(loaded, cases, name))
    if kind == "6":
        name = next(n for n, c in cases.items() if c is case)
        refs = {n: c["coordinates"] for n, c in cases.items() if isinstance(c.get("coordinates"), list)}
        return project_case6(case6_observations(loaded, case), case, coordinates_of=refs, sharing=sharing_notes(loaded, cases, name))
    if kind == "7":
        return project_case7(case7_observations(loaded, case), case, "mechanism")
    if kind == "8":
        return project_case8(case8_observations(loaded, case), loaded.contract["cases"]["8"]["mode"])
    if kind is not None:
        raise Unprojected(f"no replay for case {kind} mirrors yet")
    if "coordinates" in case and "root" in case:
        paths = case.get("paths")
        target = case["coordinates"][paths["direct"][-1]] if isinstance(paths, dict) and paths.get("direct") else None
        return project_graph(replay_root(loaded, case["root"]), target, case["encoding"])
    raise Unprojected("no replay for this case kind yet")


# --- section 5 obligations on the real mirrors (design v4.9 section 5) -------------------------------------------------------
# Each targeted rejection is built from the released mirror's own values (never a hand-written value set), run through the same
# host projection, and must FAIL under its own gate. Product-side faults tamper the product's observations, never the mirror.

_REFUSED: Final = frozenset({"unprojected", "refused"})
HELD_REJECTIONS: Final[Mapping[str, str]] = {}
NAMED_DEVIATIONS: Final = {  # accepted at CP3 (Fable 5.2 finding 6; Neon concurred): reported, never held
    "7:14": "graph and advisory counts tied: no case 7 field carries a count to tie",
}


def _changed(record: Mapping[str, Any], path: Sequence[Any], value: Any) -> dict[str, Any]:
    out = copy.deepcopy(dict(record))
    holder: Any = out
    for step in path[:-1]:
        holder = holder[step]
    holder[path[-1]] = value(holder[path[-1]]) if callable(value) else value
    return out


def _case1_rejections(record: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    """v4.9 section 5, case 1: one shape-valid mutation per obligation, each under its own gate."""
    group, artifact, _version = str(record["cloud_bom"]).split(":")
    later = "9999.0.0"  # a train no capture before the cutoff names
    published = _changed(record, ("cloud_bom",), f"{group}:{artifact}:{later}")
    published = _changed(published, ("managed_syntax", "cloud_bom_declaration", "version"), later)
    lost = _changed(record, ("managed_syntax", "boot_parent"), lambda parent: parent.rsplit(":", 1)[0] + ":0.0.0")
    uncited = _changed(record, ("evidence_sha256", "config_starter"), "hex:" + "0" * 64)
    return [
        ("publication-after-cutoff", published, "mapping"),
        ("baseline-lost", lost, "mapping"),
        ("managed-syntax-uncited", uncited, "custody"),
        ("support-not-unknown", _changed(record, ("current_support",), codec.word("support", "supported")), "support"),
        ("full-gate-accepted", _changed(record, ("full_case_gate",), codec.word("case_gate", "accepted")), "support"),
    ]


CASE2_CONTROLS: Final = ("supported", "unsupported", "stale", "outage")


INDEPENDENT_NAMES: Final = (
    "record-1",
    *(f"{kind}-2-{c}" for kind in ("record", "control") for c in ("supported", "unsupported", "stale", "outage")),
)


def independent_records(loaded: Loaded) -> tuple[Mapping[str, Any], dict[str, Any], dict[str, Any]] | None:
    """The pinned Claude-side records and controls (v4.9 section 8), once every one is pinned and passes custody; else None.
    A control is its snapshot rows, or the outage's reason string (the snapshot unavailable)."""
    from context_engine.dependency_evidence import load_support

    if set(loaded.independent) != set(INDEPENDENT_NAMES):
        return None
    controls: dict[str, Any] = {}
    for kind in CASE2_CONTROLS:
        doc = loaded.independent[f"control-2-{kind}"]
        controls[kind] = doc["outage"] if set(doc) == {"outage"} else load_support(json.dumps(doc).encode("ascii"))
    records = {kind: loaded.independent[f"record-2-{kind}"] for kind in CASE2_CONTROLS}
    return loaded.independent["record-1"], records, controls


def independent_scores(loaded: Loaded, pinned: tuple[Mapping[str, Any], dict[str, Any], dict[str, Any]]) -> dict[str, Any]:
    """The product's projections of cases 1 and 2 against the pinned independent records, one result per record."""
    specs = (loaded.shapes or {})["cases"]
    record1, records, controls = pinned
    runs: list[tuple[str, str, Mapping[str, Any], Callable[[], Mapping[str, Any]]]] = [
        ("1", "1", record1, functools.partial(replay_case1, loaded))
    ]
    runs += [(f"2:{kind}", "2", records[kind], functools.partial(replay_case2, loaded, controls[kind])) for kind in CASE2_CONTROLS]
    out: dict[str, Any] = {}
    for label, case_id, record, produce in runs:
        try:
            out[label] = score_record(case_id, record, produce(), specs[case_id])
        except (Unprojected, Refused) as reason:
            out[label] = {"status": "FAIL", "gates": ["unprojected"], "reason": str(reason)}
    return out


def case2_rejections(loaded: Loaded, records: Mapping[str, Mapping[str, Any]], controls: Mapping[str, Any]) -> dict[str, str]:
    """v4.9 section 5, case 2: each mutation of a control's independent record is scored against the product's projection under
    that control, and must FAIL under the classification gate. `records` and `controls` are keyed by CASE2_CONTROLS."""
    spec = (loaded.shapes or {})["cases"]["2"]
    status = ("cloud_support", "status")
    mutations = [
        ("classifications-swapped", "supported", _changed(records["supported"], status, records["unsupported"]["cloud_support"]["status"])),
        ("classifications-swapped-back", "unsupported", _changed(records["unsupported"], status, records["supported"]["cloud_support"]["status"])),
        ("outage-shown-as-stale", "outage", _changed(records["outage"], status, codec.word("support_status", "stale"))),
        ("stale-shown-as-outage", "stale", _changed(records["stale"], status, codec.word("support_status", "outage"))),
        ("missing-fact-filled-in", "outage", _changed(records["outage"], ("missing_evidence",), lambda names: names[1:])),
        ("stale-shown-as-current", "stale", _changed(records["stale"], status, codec.word("support_status", "supported"))),
    ]  # fmt: skip
    out: dict[str, str] = {}
    projected: dict[str, Mapping[str, Any]] = {}
    for label, control, mutated in mutations:
        try:
            actual = projected.setdefault(control, replay_case2(loaded, controls[control]))
            scored = score_record("2", mutated, actual, spec)
        except (Unprojected, Refused) as reason:
            out[f"case2:{label}"] = f"FAIL: {reason}"
            continue
        caught = scored["status"] == "FAIL" and "classification" in scored["gates"]
        out[f"case2:{label}"] = "PASS" if caught else f"FAIL: tripped {scored['gates']}"
    return out


def _other_scope(word: Any) -> str:
    return "compile" if word == "runtime" else "runtime"


def _graph_rejections(case: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    coords, edges, pairs = case["coordinates"], case.get("edges") or [], case.get("runtime_scope_on_compile_edges") or []
    notes = case.get("note_subjects") or {}
    out = [("node-changed", _changed(case, ("coordinates", len(coords) - 1), lambda c: c + "-x"), "coordinate")]
    if edges:
        out.append(("edge-dropped", _changed(case, ("edges",), edges[1:]), "edges"))
        out.append(("edge-scope-flipped", _changed(case, ("edges", 0, 2), _other_scope), "edges"))
        out.append(
            (
                "compile-runtime-pair-flipped",
                _changed(case, ("runtime_scope_on_compile_edges",), pairs[1:] if pairs else [edges[0][:2]]),
                "edges",
            )
        )
    if notes:
        out.append(("note-subject-removed", _changed(case, ("note_subjects",), dict(list(notes.items())[1:])), "notes"))
    else:
        out.append(
            (
                "note-subject-added",
                _changed(case, ("note_subjects",), {coords[0]: codec.word("note_kind", "declares_repositories")}),
                "notes",
            )
        )
    return out


def _why_rejections(case: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    paths = case["paths"]
    first = paths["all_for_target"][0]
    out = [
        ("index-changed", _changed(case, ("paths", "all_for_target", 0), [*first[:-1], 0 if first[-1] else 1]), "paths"),
        ("scope-flipped", _changed(case, ("scope_on_all_listed_paths",), _other_scope), "paths"),
        ("ambiguity-flipped", _changed(case, ("identity_ambiguity_for_target",), lambda v: not v), "paths"),
        ("prose-coordinates-ref", _changed(case, ("coordinates_ref",), "the occurrence coordinates in prose"), "reference"),
    ]
    if len(paths["all_for_target"]) > 1:
        out.append(("path-dropped", _changed(case, ("paths", "all_for_target"), paths["all_for_target"][1:]), "paths"))
    return out


def _conflict_rejections(case: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    """Case 6's targeted rejections, each built from the mirror's own values (v4.9 section 5; v4.13 C3; v4.14 F1)."""
    u, m = case["unmanaged"], case["managed"]
    sbv = u["suffixes_by_version"]
    versions = sorted(sbv)
    first, last = versions[0], versions[-1]
    shared = next(v for v in versions if len(sbv[v]) > 1)  # a version two requesters ask for
    moved = {**sbv, first: [*sbv[first], *sbv[last]], last: []}
    requesters = [s[0] for rows in sbv.values() for s in rows]
    lone = next(s for s in sbv[shared] if requesters.count(s[0]) == 1)  # a requester with one suffix, on the shared version
    out = [
        ("index-out-of-bounds", _changed(case, ("unmanaged", "prefixes", 0), lambda p: [*p[:-1], 10**6]), "paths"),
        ("index-not-an-integer", _changed(case, ("unmanaged", "prefixes", 0), lambda p: [*p[:-1], str(p[-1])]), "paths"),
        (  # two nodes long, so only the root test can reject it (Neon CP3 finding 2)
            "prefix-not-from-the-root",
            _changed(case, ("unmanaged", "prefixes", 0), lambda p: [u["prefixes"][-1][-1], p[-1]]),
            "paths",
        ),
        ("chain-moved-to-another-version", _changed(case, ("unmanaged", "suffixes_by_version"), moved), "paths"),
        ("requester-dropped-on-a-shared-version", _changed(case, ("unmanaged", "suffixes_by_version", shared), sbv[shared][1:]), "paths"),
        ("version-key-missing", _changed(case, ("unmanaged", "suffixes_by_version"), {v: sbv[v] for v in versions[:-1]}), "paths"),
        ("version-key-extra", _changed(case, ("unmanaged", "suffixes_by_version"), {**sbv, "0.0.0-x": []}), "paths"),
        (  # pairing intact, so it reaches chains_on_graph; the set comparison rejects it too (that check is tested directly)
            "edge-the-graph-lacks",
            _changed(case, ("unmanaged", "suffixes_by_version", last), [*sbv[last], [sbv[first][0][0], sbv[last][0][1]]]),
            "paths",
        ),
        (  # pairing intact and every chain on the graph, so only the set comparison can reject it (Fable CP3 finding 2)
            "chain-dropped-with-its-prefix",
            {
                **case,
                "unmanaged": {
                    **u,
                    "prefixes": [p for p in u["prefixes"] if p[-1] != lone[0]],
                    "suffixes_by_version": {**sbv, shared: [s for s in sbv[shared] if s != lone]},
                },
            },
            "paths",
        ),
        ("prose-coordinates-ref", _changed(case, ("unmanaged", "coordinates_ref"), "the companion's coordinates in prose"), "reference"),
        ("versions-dropped", _changed(case, ("unmanaged", "versions"), u["versions"][:1]), "conflict"),
        ("winner-named", _changed(case, ("unmanaged", "winner"), first), "conflict"),
        ("scope-flipped", _changed(case, ("unmanaged", "scope_on_all_incoming_paths"), _other_scope), "paths"),
        ("candidate-dropped", _changed(case, ("unmanaged", "frontier", 0, "candidates"), lambda c: c[1:]), "frontier"),
        (
            "reason-changed",
            _changed(case, ("unmanaged", "frontier", 0, "reason"), codec.word("frontier_reason", "unavailable_model")),
            "frontier",
        ),
        ("expansion-claimed", _changed(case, ("unmanaged", "frontier", 0, "expand_candidates"), lambda v: not v), "trace"),
        ("request-basis-root-changed", _changed(case, ("unmanaged", "request_basis", "root"), "hex:" + "0" * 64), "trace"),
        ("managed-conflict-claimed", _changed(case, ("managed", "conflict"), lambda v: not v), "conflict"),
        ("management-source-changed", _changed(case, ("managed", "management_source"), lambda s: s + "-x"), "conflict"),
        ("management-property-changed", _changed(case, ("managed", "management_property"), lambda s: s + ".x"), "conflict"),
        ("effective-version-changed", _changed(case, ("managed", "effective_version"), lambda s: s + "-x"), "conflict"),
        ("managed-path-changed", _changed(case, ("managed", "representative_paths", 0), lambda p: [*p[:-1], 0 if p[-1] else 1]), "paths"),
    ]
    return out if m.get("representative_paths") else [r for r in out if r[0] != "managed-path-changed"]


def _conflict_faults(case: Mapping[str, Any]) -> list[tuple[str, Callable[[dict[str, Any]], None], str]]:
    """v4.13 C4's controls: the product's own `Conflict.paths` tampered; each must trip `trace` through the internal check."""

    def tamper(change: Callable[[tuple[tuple[str, ...], ...]], tuple[tuple[str, ...], ...]]) -> Callable[[dict[str, Any]], None]:
        def apply(observed: dict[str, Any]) -> None:
            replay = observed["replay"]
            conflicts = tuple(dataclasses.replace(c, paths=change(c.paths)) for c in replay.result.conflicts)
            observed["replay"] = dataclasses.replace(replay, result=dataclasses.replace(replay.result, conflicts=conflicts))

        return apply

    def version(path: tuple[str, ...]) -> str:
        return path[-1].rpartition(":")[2]

    def off_graph(paths: tuple[tuple[str, ...], ...]) -> tuple[tuple[str, ...], ...]:
        other = next(p for p in paths if version(p) != version(paths[0]))
        # an interior hop the graph lacks (another requester into this one), the last hop kept: only the edge test rejects it
        return ((paths[0][0], other[-2], *paths[0][-2:]), *paths[1:])

    def unreached(paths: tuple[tuple[str, ...], ...]) -> tuple[tuple[str, ...], ...]:
        return tuple(p for p in paths if version(p) != version(paths[-1]))

    def requester_dropped(paths: tuple[tuple[str, ...], ...]) -> tuple[tuple[str, ...], ...]:
        shared = next(version(p) for p in paths if sum(version(q) == version(p) for q in paths) > 1)
        drop = next(p for p in paths if version(p) == shared)
        return tuple(p for p in paths if p is not drop)

    return [
        ("conflict-path-without-the-root", tamper(lambda paths: (paths[0][1:], *paths[1:])), "trace"),
        ("conflict-path-off-the-graph", tamper(off_graph), "trace"),
        ("conflict-version-unreached", tamper(unreached), "trace"),
        ("conflict-requester-dropped-on-a-shared-version", tamper(requester_dropped), "trace"),
    ]


def _faulted6(
    observed: Mapping[str, Any], tamper: Callable[[dict[str, Any]], None], case: Mapping[str, Any], refs: Any, sharing: Any
) -> dict[str, Any]:
    copied = dict(observed)
    tamper(copied)
    return project_case6(copied, case, coordinates_of=refs, sharing=sharing)


# --- the opening disposition (design v4.14 W1, F1, F5, X3, X4) ----------------------------------------------------------------


def note_codes(value: Any) -> list[str] | None:
    """A note value's sorted note-kind codes, or None when it misses the codec (unsorted, unknown or repeated words)."""
    if not isinstance(value, str):
        return None
    parts = value.split("; ")
    codes = [codec.code_for("note_kind", part) for part in parts]
    if parts != sorted(parts) or None in codes or len(set(codes)) != len(codes):
        return None
    return sorted(str(code) for code in codes)


def drop_uncoded_entries(
    case_id: str, expected: Mapping[str, Any], actual: Mapping[str, Any]
) -> tuple[Mapping[str, Any], Mapping[str, Any], bool]:
    """`codec.ENTRY_WAIVED_AT_OPENING`: an entry whose gold value misses the codec leaves both records (ADR-059). Returns the
    records (copies only when something is dropped) and whether anything was."""
    out_e, out_a, applied = expected, actual, False
    for leaf in sorted(codec.ENTRY_WAIVED_AT_OPENING):
        owner, _, path = leaf.partition(":$.")
        if owner != case_id:
            continue
        steps = path.removesuffix("{}").split(".")
        holder: Any = out_e
        for step in steps:
            holder = holder.get(step) if isinstance(holder, dict) else None
        if not isinstance(holder, dict):
            continue
        uncoded = [key for key, value in holder.items() if note_codes(value) is None]
        if not uncoded:
            continue
        out_e, out_a, applied = copy.deepcopy(dict(out_e)), copy.deepcopy(dict(out_a)), True
        for record in (out_e, out_a):
            target: Any = record
            for step in steps:
                target = target.get(step) if isinstance(target, dict) else None
            if isinstance(target, dict):
                for key in uncoded:
                    target.pop(key, None)
    return out_e, out_a, applied


def waive_at_opening(case_id: str, record: Mapping[str, Any]) -> dict[str, Any]:
    """A record with `codec.WAIVED_AT_OPENING` taken out, before any reference is resolved or index decoded (X3). A map whose
    values alone are waived keeps its keys (`suffixes_by_version{key}` stays scored against `versions`, F1); a map whose keys
    and values are both waived leaves the record whole (Task 8 design v2, Fable finding 1)."""
    out = copy.deepcopy(dict(record))
    waived = {leaf for leaf in codec.WAIVED_AT_OPENING if leaf.startswith(f"{case_id}:$.")}
    for leaf in sorted(waived):
        if leaf.endswith("{key}") and leaf.removesuffix("{key}") + "{}" in waived:
            continue  # the `{}` leaf below removes the whole map
        owner, _, path = leaf.partition(":$.")
        *parents, name = path.split(".")
        holder: Any = out
        for step in parents:
            holder = holder.get(step) if isinstance(holder, dict) else None
        if not isinstance(holder, dict):
            continue
        base = re.sub(r"(\{\}|\[\])+$", "", name)
        whole = f"{owner}:$.{'.'.join([*parents, base])}{{key}}" in waived
        if name.startswith(base + "{}") and isinstance(holder.get(base), dict) and not whole:
            holder[base] = {key: [] for key in holder[base]}
        else:
            holder.pop(base, None)
    return out


def score_opening(case_id: str, expected: Mapping[str, Any], actual: Mapping[str, Any], spec: Mapping[str, Any]) -> dict[str, Any]:
    """The opening's score: the waived leaves leave both records first, and the verdict lists them; case 6's also says its
    index was waived (X4; Fable v2 finding 8: only case 6 carries `index`)."""
    kept_e, kept_a, dropped = drop_uncoded_entries(case_id, waive_at_opening(case_id, expected), waive_at_opening(case_id, actual))
    scored = score_record(case_id, kept_e, kept_a, spec)
    if dropped:  # ADR-059: a flag only, never a count or a subject
        scored = {**scored, "entries_waived": sorted(k for k in codec.ENTRY_WAIVED_AT_OPENING if k.startswith(f"{case_id}:"))}
    waived = sorted(k for k in codec.WAIVED_AT_OPENING if k.startswith(f"{case_id}:"))
    return {**scored, "waived": waived, **({"index": "waived"} if case_id == "6" else {})} if waived else scored


def open_case6(
    observed: Mapping[str, Any],
    record: Mapping[str, Any],
    spec: Mapping[str, Any],
    refs: Any,
    sharing: Any,
    managed_observed: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The opening's one entry for case 6 (X3): the waivers first, then the projection, then the score. The waived index
    leaves never reach reference resolution or decoding. `managed_observed`: the web fixture's replay (design v2 Q4)."""
    opened = waive_at_opening("6", record)
    actual = project_case6(observed, opened, coordinates_of=refs, sharing=sharing, managed_observed=managed_observed)
    return score_opening("6", opened, actual, spec)


def opening_controls(
    observed: Mapping[str, Any], case: Mapping[str, Any], spec: Mapping[str, Any], refs: Any, sharing: Any
) -> dict[str, str]:
    """X3's two controls: a shape-valid record passes with an unresolvable reference, and fails when a version key is removed."""
    out = {}
    for label, mutated, wanted in (
        ("unresolvable-reference-passes", _changed(case, ("unmanaged", "coordinates_ref"), "cases.no-such-case.coordinates"), "PASS"),
        (
            "version-key-removed-fails",
            _changed(case, ("unmanaged", "suffixes_by_version"), lambda s: dict(sorted(s.items())[:-1])),
            "FAIL",
        ),
    ):
        scored = open_case6(observed, mutated, spec, refs, sharing)
        ok = scored["status"] == wanted and scored.get("index") == "waived" and (wanted == "PASS" or "paths" in scored["gates"])
        out[label] = "PASS" if ok else f"FAIL: {scored['status']} {scored['gates']}"
    return out


# --- case 6's UNRUN set (design v4.16 G2, G4, G5, G6, N2) ---------------------------------------------------------------------

ENUM_PATHS: Final = ("$.coverage", "$.unmanaged.frontier[].reason", "$.unmanaged.scope_on_all_incoming_paths", "$.unmanaged.winner")


def _values_at(record: Any, path: str) -> list[Any]:
    found = [record]
    for step in path.removeprefix("$.").split("."):
        name, many = step.removesuffix("[]"), step.endswith("[]")
        found = [v.get(name) for v in found if isinstance(v, dict) and name in v]
        if many:
            found = [item for v in found if isinstance(v, list) for item in v]
    return found


def d3_unrun(twin: Mapping[str, Any], repair: Mapping[str, Any]) -> dict[str, list[str]]:
    """The case 6 branches qualification cannot exercise: the listed D3 exceptions, plus each enum path whose case 6 mirrors
    show exactly one word and that is not listed (derived). A derived path whose codec domain has one word is contract-fixed and
    never UNRUN (G5). Each one-word path's word must resolve through the codec (G6), and the derived lists must equal the pinned
    `d3-derived.json` (G4); either failure refuses."""
    mirrors = [c for c in twin["cases"].values() if c.get("mirrors") == "6"]
    exceptions = [e for e in repair["d3_exceptions"]["exceptions"] if e["case"] == "6"]
    listed = sorted({e["path"] for e in exceptions})
    branches = {e["path"]: e["branch"] for e in exceptions}  # #864 item 4: the report names each exception's branch
    derived: list[str] = []
    contract_fixed: list[str] = []
    for path in ENUM_PATHS:
        words = {w for c in mirrors for w in _values_at(c, path)}
        [domain] = re.findall(r"words:(\w+)", codec.RULES[f"6:{path}"].encoding)
        if len(words) == 1:
            [word_seen] = words
            if not isinstance(word_seen, str) or codec.code_for(domain, word_seen) is None:
                raise Refused(f"case 6 word outside the codec vocabulary at {path}")
        if len(words) == 1 and path not in listed:
            (contract_fixed if len(codec.WORDS[domain]) == 1 else derived).append(path)
    if codec.disjoint():  # N4: each word names one code
        raise Refused("a codec word names two codes")
    pinned = repair["d3_derived"]
    if pinned.get("case") != "6" or pinned.get("unrun") != derived or pinned.get("contract_fixed") != contract_fixed:
        raise Refused("the derived D3 set differs from the pinned d3-derived.json")
    return {
        "unrun": sorted({*listed, *derived}),
        "listed": listed,
        "branches": branches,
        "derived": derived,
        "contract_fixed": contract_fixed,
    }


def _osv_rejections(case: Mapping[str, Any]) -> list[tuple[str, dict[str, Any], str]]:
    lo = case["live_observations"]
    slots = lo["batch"]["slot_statuses"]

    def swapped(record: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(record)
        a, p = out["live_observations"]["batch"], out["live_observations"]["positive_singleton"]
        a["response_sha256"], p["response_sha256"] = p["response_sha256"], a["response_sha256"]
        return out

    def slot(i: int, word: str) -> dict[str, Any]:
        return _changed(case, ("live_observations", "batch", "slot_statuses", i), word)

    out = [
        ("1-batch-and-singleton-swapped", swapped(dict(case)), "custody"),
        (
            "2-misattributed",
            _changed(
                _changed(case, ("live_observations", "positive_coordinate"), lo["empty_coordinate"]),
                ("live_observations", "empty_coordinate"),
                lo["positive_coordinate"],
            ),
            "advisories",
        ),
        ("8-non-canonical-citation", _changed(case, ("live_observations", "citation_template"), "https://osv.dev/<id>"), "advisories"),
        ("10-empty-vs-missing", _changed(case, ("live_observations", "empty_singleton", "body"), {"vulns": []}), "custody"),
        ("15-synthetic-claimed-live", _changed(case, ("coverage",), "live"), "provenance"),
        (
            "note-added",
            _changed(
                case, ("note_subjects",), lambda n: {**n, lo["positive_coordinate"]: codec.word("note_kind", "declares_repositories")}
            ),
            "notes",
        ),
    ]
    out += [
        (f"3-match-dropped-slot-{i}", slot(i, codec.word("slot_status", "no_match")), "advisories")
        for i, s in enumerate(slots)
        if s == "matched"
    ]
    out += [(f"4-no-match-shown-missing-slot-{i}", slot(i, "missing"), "advisories") for i, s in enumerate(slots) if s == "no match"]
    out += [
        (f"5-6-failure-hidden-slot-{i}", slot(i, codec.word("slot_status", "no_match")), "advisories")
        for i, s in enumerate(slots)
        if s == "failed"
    ]
    if slots != list(reversed(slots)):
        out.append(
            ("11-slots-reordered", _changed(case, ("live_observations", "batch", "slot_statuses"), list(reversed(slots))), "advisories")
        )
    ids = lo["positive_ids_in_response_order"]
    if len(ids) > 1:
        out.append(
            ("12-ids-reordered", _changed(case, ("live_observations", "positive_ids_in_response_order"), list(reversed(ids))), "advisories")
        )
    return out


def _osv_faults(case: Mapping[str, Any]) -> list[tuple[str, Callable[[dict[str, Any]], None], str]]:
    """Product-side faults: the product's own observations tampered (rows, rendered text, citations, reply IDs)."""
    from context_engine.dependency_evidence import OSV_QUERY

    host = case["live_observations"]["off_list_reference_example_host"]

    def restart(observed: dict[str, Any]) -> None:
        for row in observed["record"]["rows"].values():
            row["observed_utc"] = "2000-01-01T00:00:00.000000Z"

    def render(observed: dict[str, Any]) -> None:
        adv = observed["advisories"]
        observed["advisories"] = dataclasses.replace(adv, rows=(*adv.rows[:-1], adv.rows[-1] + f" https://{host}/x"))

    def rebind(observed: dict[str, Any]) -> None:
        adv = observed["advisories"]
        cites = tuple(
            dataclasses.replace(c, observed_utc="2000-01-01T00:00:00.000Z") if c.source == OSV_QUERY else c for c in adv.citations
        )
        observed["advisories"] = dataclasses.replace(adv, citations=cites)

    def drop(observed: dict[str, Any]) -> None:
        result = observed["singles"]["positive_singleton"]["results"][0]
        result["ids"] = result["ids"][:-1]

    return [
        ("7-off-list-reference-passed-through", render, "advisories"),
        ("9-host-query-citation-bound-wrongly", rebind, "custody"),
        ("12-reply-ids-not-the-products", drop, "advisories"),
        ("13-observation-time-restarted", restart, "custody"),
    ]


def _project7(loaded: Loaded, mirror: Mapping[str, Any]) -> dict[str, Any]:
    return project_case7(case7_observations(loaded, mirror), mirror, "mechanism")


def _faulted7(observed: Mapping[str, Any], tamper: Callable[[dict[str, Any]], None], mirror: Mapping[str, Any]) -> dict[str, Any]:
    copied = {**observed, "record": copy.deepcopy(observed["record"]), "singles": copy.deepcopy(observed["singles"])}
    tamper(copied)
    return project_case7(copied, mirror, "mechanism")


def _project8(loaded: Loaded, mirror: Mapping[str, Any], mode: str) -> dict[str, Any]:
    return project_case8(case8_observations(loaded, mirror), mode)


def obligations(loaded: Loaded) -> dict[str, Any]:
    """Every released mirror's section 5 rejections, each `PASS` only when the scorer FAILs it under its own gate (a refused
    or unprojected run counts for a fault the projection itself refuses: a cut, overlapping readers)."""
    cases, specs = loaded.twin["cases"], (loaded.shapes or {}).get("cases", {})
    refs = {n: c["coordinates"] for n, c in cases.items() if isinstance(c.get("coordinates"), list)}
    out: dict[str, str] = {}
    opening: dict[str, str] = {}

    def judge(label: str, gates: Iterable[str], kind: str, expected: Mapping[str, Any], produce: Callable[[], Mapping[str, Any]]) -> None:
        try:
            scored = score_record(kind, expected, produce(), specs[kind])
        except Unprojected:
            scored = {"status": "FAIL", "gates": ["unprojected"]}
        except Refused:
            scored = {"status": "FAIL", "gates": ["refused"]}
        tripped = set(scored["gates"])
        out[label] = "PASS" if scored["status"] == "FAIL" and tripped & set(gates) else f"FAIL: tripped {sorted(tripped)}"

    for name, case in sorted(cases.items()):
        kind = case.get("mirrors")
        if kind not in ("4", "5", "6", "7", "8") or name in HELD_MIRRORS or kind not in specs:
            continue
        if kind in ("4", "5"):
            with mirror_session(loaded, mirror_controls(case)) as (session, _record):
                replay = replay_estimate(session.estimate(phase="explicit"))
        if kind == "4":
            for label, mutated, gate in _graph_rejections(case):
                judge(f"{name}:{label}", {gate}, kind, mutated, functools.partial(project_case4, replay, "mechanism"))
            for label, stop in (("cap-cut", "model_cap"), ("deadline-cut", "limit")):
                cut = dataclasses.replace(replay, stops=(*replay.stops, stop))
                judge(f"{name}:{label}", _REFUSED, kind, case, functools.partial(project_case4, cut, "mechanism"))
        elif kind == "5":
            sharing = sharing_notes(loaded, cases, name)
            other = {**(sharing or {}), str(case.get("root", "x")): codec.word("note_kind", "declares_repositories")}
            runs = [*_why_rejections(case), ("note-reference-differs", case, "notes")]
            for label, mutated, gate in runs:
                notes = other if label == "note-reference-differs" else sharing
                project = functools.partial(project_case5, replay, mutated, coordinates_of=refs, sharing=notes)
                judge(f"{name}:{label}", {gate}, kind, mutated, project)
        elif kind == "6":
            sharing6 = sharing_notes(loaded, cases, name)
            observed6 = case6_observations(loaded, case)
            for label, mutated, gate in _conflict_rejections(case):
                project6 = functools.partial(project_case6, observed6, mutated, coordinates_of=refs, sharing=sharing6)
                judge(f"{name}:{label}", {gate}, kind, mutated, project6)
            for label, tamper6, gate in _conflict_faults(case):
                judge(f"{name}:{label}", {gate}, kind, case, functools.partial(_faulted6, observed6, tamper6, case, refs, sharing6))
            opening.update({f"{name}:{k}": v for k, v in opening_controls(observed6, case, specs[kind], refs, sharing6).items()})
        elif kind == "7":
            for label, mutated, gate in _osv_rejections(case):
                judge(f"{name}:{label}", {gate}, kind, mutated, functools.partial(_project7, loaded, mutated))
            observed = case7_observations(loaded, case)
            for label, tamper, gate in _osv_faults(case):
                judge(f"{name}:{label}", {gate}, kind, case, functools.partial(_faulted7, observed, tamper, case))
        else:
            mode = loaded.contract["cases"]["8"]["mode"]
            resolved = _changed(case, ("static_reader_label",), "resolved build")
            judge(
                f"{name}:resolved-wording-on-static-evidence", {"labels"}, kind, resolved, functools.partial(_project8, loaded, case, mode)
            )
            first = mirror_controls(case)[0]
            same = _changed(case, ("inputs", "controls"), [first, first])
            judge(f"{name}:both-labels-from-one-workspace", _REFUSED, kind, case, functools.partial(_project8, loaded, same, mode))
    pinned = independent_records(loaded)
    if "1" in specs:  # until section 8 pins the independent record, the product's own projection is the reference
        try:
            record: Mapping[str, Any] = replay_case1(loaded)
        except (Unprojected, Refused) as reason:
            out["case1:projection"] = f"FAIL: {reason}"
        else:
            for label, mutated, gate in _case1_rejections(pinned[0] if pinned else record):
                judge(f"case1:{label}", {gate}, "1", mutated, functools.partial(dict, record))
    if pinned is not None and "2" in specs:
        out.update(case2_rejections(loaded, pinned[1], pinned[2]))
    return {
        "rejections": out,
        "held": dict(HELD_REJECTIONS),
        "deviations": dict(NAMED_DEVIATIONS),
        "all_rejected": bool(out) and all(v == "PASS" for v in out.values()),
        "opening": opening,
    }


HELD_MIRRORS: Final[Mapping[str, str]] = {}  # why-path-b retired by twin v3 (round 152's repair bundle, approved 2026-12-09)
HELD_RECORDS: Final = {  # the positive controls of cases 1 and 2: the Claude-side round pins their records (v4.9 section 8)
    "1": "the independent record for case 1, pinned by the Claude-side round (v4.9 section 8)",
    "2": "the independent records and four support controls for case 2, pinned by the Claude-side round (v4.9 section 8)",
}


def rehearsal(loaded: Loaded, repository: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    expected_cases: dict[str, dict[str, Any]] = {}
    held: dict[str, str] = {}
    for case_id, case in sorted(loaded.twin["cases"].items()):
        if case_id in HELD_MIRRORS:
            held[f"mirror {case_id}"] = HELD_MIRRORS[case_id]
            results[case_id] = {"status": "HELD", "reason": HELD_MIRRORS[case_id], "mirrors": case.get("mirrors")}
            continue
        expected = case if case.get("mirrors") else _expected(case)
        expected_cases[case_id] = expected
        try:
            actual = replay_twin_case(loaded, case)
        except Unprojected as reason:
            results[case_id] = {"status": "FAIL", "gate": "unprojected", "reason": str(reason)}
            continue
        if case.get("mirrors") and loaded.shapes:
            results[case_id] = {
                **score_record(case["mirrors"], case, actual, loaded.shapes["cases"][case["mirrors"]]),
                "mirrors": case["mirrors"],
            }
            continue
        differs = compare(expected, actual)
        results[case_id] = {
            "status": "PASS" if not differs else "FAIL",
            "differs": differs,
            "gates": sorted({GRAPH_GATES.get(name, f"unmapped:{name}") for name in differs}),
            "mirrors": case.get("mirrors"),
        }
    specs = {cid: loaded.shapes["cases"][c["mirrors"]] for cid, c in expected_cases.items() if loaded.shapes and c.get("mirrors")}
    mirror_of = {cid: str(c["mirrors"]) for cid, c in expected_cases.items() if c.get("mirrors")}
    fuzzed = fuzz(expected_cases, GRAPH_GATES, specs, mirror_of)
    codec_coverage = codec.coverage(loaded.shapes) if loaded.shapes else None
    predicates = input_only(loaded, repository)
    coverage = gate_coverage(
        results, expected_cases, fuzzed, loaded.custody, custody_rejections((repository / loaded.manifest["twin"]["path"]).read_bytes())
    )
    obliged = obligations(loaded)
    held.update({f"rejection {k}": v for k, v in obliged["held"].items()})
    pinned = independent_records(loaded)
    independent = independent_scores(loaded, pinned) if pinned is not None else {}
    if pinned is None:
        held.update({f"record {k}": v for k, v in HELD_RECORDS.items()})
    elif all(r["status"] == "PASS" for r in independent.values()):
        rejected = {gate for label, _mutated, gate in _case1_rejections(pinned[0]) if obliged["rejections"].get(f"case1:{label}") == "PASS"}
        if any(k.startswith("case2:") for k in obliged["rejections"]) and all(
            v == "PASS" for k, v in obliged["rejections"].items() if k.startswith("case2:")
        ):
            rejected.add("classification")
        for gate in rejected:  # cases 1 and 2's gates: the independent records are their positive controls
            if coverage.get(gate, {}).get("control", "").startswith("HELD"):
                coverage[gate] = {"control": "PASS", "rejection": "PASS"}
    if "obligations" in coverage:
        coverage["obligations"]["rejection"] = "PASS" if obliged["all_rejected"] else "FAIL: a section 5 rejection was not rejected"
    required = {
        "custody": all(v == "PASS" for k, v in loaded.custody.items() if k != "case_shapes"),
        "case_shapes_pinned": loaded.custody.get("case_shapes") == "PASS",
        "twin_cases_match": all(r["status"] == "PASS" for r in results.values() if r["status"] != "HELD"),
        "fuzz_all_detected": fuzzed["all_detected"],
        "input_only_predicates": all(v == "PASS" for part in ("verdicts", "targeted_rejection") for v in predicates[part].values())
        and not predicates["unrun"],
        "every_gate_controlled_and_rejected": all(set(gate.values()) == {"PASS"} for gate in coverage.values()),
        "section5_rejections": obliged["all_rejected"],
        "codec_covers_shapes": codec_coverage is not None
        and not (codec_coverage["missing"] or codec_coverage["extra"] or codec_coverage["bad"]),
        "j5_case5_shares_case4_input": predicates.get("j5", {}).get("shared") is True,
        "case6_host_equals_corpus_walk": predicates.get("case6_equivalence", {}).get("status") == "PASS",
        "opening_controls": bool(obliged["opening"]) and all(v == "PASS" for v in obliged["opening"].values()),
        "d3_unrun_pinned": bool(loaded.repair),  # Fable CP3 finding 4: an unpinned D3 set never passes
        "nothing_held": not held,
        "independent_records_match": pinned is not None and all(r["status"] == "PASS" for r in independent.values()),
    }
    return {
        "schema": REHEARSAL_SCHEMA,
        "custody": dict(sorted(loaded.custody.items())),
        "cases": results,
        "fuzz": fuzzed,
        "input_only": predicates,
        "gate_coverage": coverage,
        "codec_coverage": codec_coverage,
        "obligations": obliged,
        "independent": independent,
        "d3_unrun": d3_unrun(loaded.twin, loaded.repair) if loaded.repair else None,
        "held": dict(sorted(held.items())),
        "required": required,
        "passed": all(required.values()),
        "gold_opened": False,
    }


# --- qualification (Task 8, design v2 accepted by Fable 5.2 with changes) --------------------------------------------------------

QUALIFICATION_SCHEMA: Final = "plan12-memory-m5a.qualification.v1"
OPENING_SCHEMA: Final = "plan12-memory-m5a.gold-opening.v1"
PREFLIGHT_SCHEMA: Final = "plan12-memory-m5a.gold-preflight.v1"
GOLD_KIT_PATH: Final = "reseal/sealed/gold.json"  # ADR-059: the re-encoded gold, outside the first gold's folder
RETIRED_GOLD: Final = frozenset({"hex:1f3de8390caaf954eac5c5b2da9de75cd5e30b6f883f4e13bca56cba34dbee2b"})  # never opened
PREFLIGHT_PASSING: Final = (
    "custody PASS",
    "gold_digest PASS",
    "keys PASS",
    *(f"case {c}: shape PASS, words PASS, refs PASS" for c in ("1", "2", "4", "5", "6", "7", "8")),
    "case 6: managed_key PASS",
)
# What the preflight's verdicts depend on: a change here after its head makes them stale (Fable Task 8 M2).
PREFLIGHT_BOUND: Final = (
    "src",
    "uv.lock",
    "pyproject.toml",
    "reports/plan12-memory-m5a/sealed-set/case-contract.json",
    "tools/plan12_memory/m5a_codec.py",
    "tools/plan12_memory/m5a_shape.py",
    "tools/plan12_memory/m5a_evaluate.py",
    "reports/plan12-memory-m5a/managed-key-table.json",  # Fable re-seal review R4
)
TASK7_HEADS: Final = {  # design v2 Q1 step 2: the Task 7 evidence heads, each with HEAD's product bytes
    "acpx": "23d9632713b1c1ddeb755485bf8717b6d7e17e2b",  # pragma: allowlist secret - a git commit id, not a secret
    "capacity": "8e3f66b7c6683979afb87b4da2630c03c27f6899",  # pragma: allowlist secret - a git commit id, not a secret
    "records": "7b2ed162519597c27bffbf78f955eabeabb884bc",  # pragma: allowlist secret - a git commit id, not a secret
}
SCORED_CASES: Final = ("1", "2", "4", "5", "6", "7", "8")
PRODUCT_MODULES: Final = ("optimus", "context_engine", "optimus_gateway", "optimus_security", "evidence_handoff", "tools")
QUALIFICATION_TESTED: Final = (
    "src",
    "tools/plan12_memory",
    "tests/fixtures/plan12_memory_m5a",
    "reports/plan12-memory-m5a/sealed-set",
    "reports/plan12-memory-m5a/corpus-index.json",
    "reports/plan12-memory-m5a/capacity.json",
    "pyproject.toml",
    "uv.lock",
)
_STOPPED: Final = "qualification stopped after the opening; see the report"


def _git_state(repository: Path) -> dict[str, Any]:
    return {
        "head": "git:" + _git(repository, "rev-parse", "HEAD"),
        "tree": "git:" + _git(repository, "rev-parse", "HEAD^{tree}"),
        "dirty": bool(_git(repository, "status", "--porcelain")),
    }


def _environment() -> str:
    """The installed distributions, as one digest of sorted name==version lines (m6's rule)."""
    import importlib.metadata

    lines = sorted({f"{d.metadata['Name']}=={d.version}" for d in importlib.metadata.distributions() if d.metadata["Name"]})
    return sha256("\n".join(lines).encode("utf-8"))


def tested_source(repository: Path, *, commit: str, only: Iterable[str] | None = None) -> dict[str, Any]:
    """What the qualification executes or reads, by git object at `commit` (m6's rule): the product, the evaluator, its pinned
    inputs, the lock, and every tests/ module this process imported; plus the interpreter and its installed distributions."""
    root = repository.resolve()
    if only is None:
        paths = {p for p in QUALIFICATION_TESTED if (root / p).exists()}
        tests = (root / "tests").resolve()
        for module in list(sys.modules.values()):
            location = getattr(module, "__file__", None)
            if location and Path(location).resolve().is_relative_to(tests):
                paths.add(Path(location).resolve().relative_to(root).as_posix())
    else:
        paths = set(only)
    return {
        "objects": {p: "git:" + _git(repository, "rev-parse", f"{commit}:{p}") for p in sorted(paths)},
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "environment": _environment(),
    }


def interpreter_faults(repository: Path) -> list[str]:
    """Design v2 Q1 step 3 (Fable v2 finding 5): every imported product or evaluator module is a file tracked at HEAD in this
    checkout (an editable install from another worktree would run other bytes). Module names only, never paths' contents."""
    root = repository.resolve()
    tracked = set(_git(repository, "ls-files").splitlines())
    faults = []
    for name, module in sorted(sys.modules.items()):
        if name.split(".")[0] not in PRODUCT_MODULES:
            continue
        location = getattr(module, "__file__", None)
        if location is None:
            continue  # a namespace package: its modules are checked one by one
        path = Path(location).resolve()
        if not path.is_relative_to(root) or path.relative_to(root).as_posix() not in tracked:
            faults.append(name)
    return faults


def candidate_reconciliation(repository: Path, heads: Mapping[str, str]) -> dict[str, Any]:
    """Design v2 Q1 step 2 (F8): each Task 7 evidence head is an ancestor of HEAD with the same `src/` and `uv.lock`; the
    report lists what changed since (the evaluator, tests and records)."""
    rows = {}
    for label, head in sorted(heads.items()):
        ancestor = subprocess.run(["git", "-C", str(repository), "merge-base", "--is-ancestor", head, "HEAD"]).returncode == 0
        same = subprocess.run(["git", "-C", str(repository), "diff", "--quiet", head, "HEAD", "--", "src", "uv.lock"]).returncode == 0
        rows[label] = {"head": f"git:{head}", "ancestor": ancestor, "product_identical": same}
    newest = heads["records"]
    return {
        "heads": rows,
        "passed": all(r["ancestor"] and r["product_identical"] for r in rows.values()),
        "delta_since_task7": _git(repository, "diff", "--name-only", newest, "HEAD").splitlines(),
    }


def timing_gate(loaded: Loaded, repository: Path, web: GraphReplay, roots: Mapping[str, str]) -> dict[str, Any]:
    """Design v2 Q3: case 4's timing from Task 7's receipt, pinned by digest. It must be the contract's corpus, the gold case 4
    input, a warm pass within 5 s with the opening replay's node count and empty frontier, and its source an ancestor of HEAD
    with the product, the capacity tool and the lock unchanged since. Measured on the Gateway-route path, not the host path."""
    entry = loaded.manifest.get("capacity")
    custody: dict[str, str] = {}
    receipt = _pinned(repository, entry, "capacity", custody) if isinstance(entry, dict) else None
    if receipt is None:
        return {"status": "FAIL", "checks": {"receipt_pinned": False}}
    warm = receipt.get("warm_gate", {}).get("case4", {})
    source = str(receipt.get("source", "")).removeprefix("git:")
    ancestor = subprocess.run(["git", "-C", str(repository), "merge-base", "--is-ancestor", source, "HEAD"]).returncode == 0
    unchanged = (
        ancestor
        and subprocess.run(
            ["git", "-C", str(repository), "diff", "--quiet", source, "HEAD", "--", "src", "tools/plan12_memory/m5a_capacity.py", "uv.lock"]
        ).returncode
        == 0
    )
    checks = {
        "receipt_pinned": True,
        "corpus": receipt.get("corpus_index_sha256") == loaded.contract["corpus_index_sha256"],
        "input": warm.get("root") == roots["4"],
        "warm_within_5s": warm.get("passes") is True and isinstance(warm.get("warm_seconds"), (int, float)) and warm["warm_seconds"] <= 5,
        "same_walk": warm.get("nodes") == len(web.result.nodes) and warm.get("frontier") == [] and not web.result.frontier,
        "source_unchanged": unchanged,
    }
    return {
        "status": "PASS" if all(checks.values()) else "FAIL",
        "checks": checks,
        "path": "Gateway routes over loopback (Task 7), not the host path",
    }


def unchanged_since(repository: Path, head: Any, paths: Sequence[str]) -> bool:
    """True when `head` (a `git:` commit id) is an ancestor of HEAD and no bound path changed between them."""
    commit = str(head).removeprefix("git:")
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        return False
    git = ["git", "-C", str(repository)]
    if subprocess.run([*git, "merge-base", "--is-ancestor", commit, "HEAD"], capture_output=True).returncode != 0:
        return False
    return subprocess.run([*git, "diff", "--quiet", commit, "HEAD", "--", *paths], capture_output=True).returncode == 0


def preflight_gate(loaded: Loaded, repository: Path) -> dict[str, Any]:
    """Design v2 Q9 with Fable's Task 8 M2: the gold-side preflight, pinned by digest, binds this candidate: the codec and
    shape checker at HEAD and in the manifest, the pinned case shapes, the gold digest the run itself verified, and a head
    HEAD descends from with every bound path unchanged. Its lines are exactly the passing set, each once."""
    entry = loaded.manifest.get("preflight")
    custody: dict[str, str] = {}
    record = _pinned(repository, entry, "preflight", custody) if isinstance(entry, dict) else None
    if not isinstance(record, dict):
        return {"status": "FAIL", "checks": {"pinned": False}}
    identity = record.get("identity") if isinstance(record.get("identity"), dict) else {}
    head = {
        "codec": "git:" + _git(repository, "rev-parse", "HEAD:tools/plan12_memory/m5a_codec.py"),
        "shape_checker": "git:" + _git(repository, "rev-parse", "HEAD:tools/plan12_memory/m5a_shape.py"),
    }
    lines = record.get("lines") if isinstance(record.get("lines"), list) else []
    checks = {
        "pinned": record.get("schema") == PREFLIGHT_SCHEMA,
        "codec": identity.get("codec") == head["codec"] == loaded.manifest.get("codec"),
        "shape_checker": identity.get("shape_checker") == head["shape_checker"] == loaded.manifest.get("shape_checker"),
        "case_shapes": identity.get("case_shapes") == (loaded.manifest.get("case_shapes") or {}).get("sha256"),
        "gold": identity.get("gold") == loaded.contract["gold_sha256"],
        "candidate": unchanged_since(repository, identity.get("head"), PREFLIGHT_BOUND),
        "managed_table": identity.get("managed_table") is not None
        and len(set(managed_table_digests(loaded, repository)) | {identity.get("managed_table")}) == 1,
        "lines": sorted(map(str, lines)) == sorted(PREFLIGHT_PASSING) and all(isinstance(line, str) for line in lines),
    }
    return {"status": "PASS" if all(checks.values()) else "FAIL", "checks": checks}


def _gold_refs(cases: Mapping[str, Any]) -> dict[str, Any]:
    return {
        name: case["coordinates"] for name, case in cases.items() if isinstance(case, dict) and isinstance(case.get("coordinates"), list)
    }


def product_observations(loaded: Loaded, repository: Path) -> dict[str, Any]:
    """Every product-side observation the opening scores, made before it (design v2 Q2): a failure here is an evaluator limit
    and refuses with the gold unopened. No gold value enters any of them."""
    roots = _gold_input_roots(loaded.contract, loaded.index)
    with corpus_session(loaded, roots["4"]) as (session, _record):
        web = host_replay(session)
    unmanaged, managed = case6_gold_observations(loaded)
    gold7 = gold7_observations(loaded, osv_requests(loaded, repository))
    rehearsed7 = rehearse_gold7(gold7, loaded.shapes["cases"]["7"])
    if rehearsed7["clean"] != "PASS" or not rehearsed7["rejected"] or not all(rehearsed7["rejected"].values()):
        raise Refused("gold case 7's stand-in rehearsal did not pass")
    pair = {"inputs": {"controls": ["reader-static-a", "reader-native-a"], "corpus": []}}  # the approved case 8 pair
    return {
        "roots": roots,
        "case1": replay_case1(loaded),
        "case2": replay_case2(loaded, None),  # design v2 Q2, pre-registered: the cutoff-admissible snapshot, scored once
        "web": web,
        "case6": (unmanaged, managed),
        "case7": gold7,
        "case7_rehearsal": rehearsed7,
        "case8": case8_observations(loaded, pair),
    }


def project_gold(case_id: str, observed: Mapping[str, Any], gold: Mapping[str, Any], mode8: str) -> dict[str, Any]:
    """One gold case's product record (design v2 Q2). Only reference keys the projections already use cross from the gold."""
    if case_id == "1":
        return dict(observed["case1"])
    if case_id == "2":
        return dict(observed["case2"])
    if case_id == "4":
        return project_case4(observed["web"], "live")
    refs = _gold_refs(gold)
    if case_id == "5":
        return project_case5(observed["web"], gold["5"], coordinates_of=refs, sharing=gold["4"].get("note_subjects"))
    if case_id == "6":
        unmanaged, managed = observed["case6"]
        opened = waive_at_opening("6", gold["6"])
        return project_case6(unmanaged, opened, coordinates_of=refs, sharing=gold["4"].get("note_subjects"), managed_observed=managed)
    if case_id == "7":
        return project_gold7(observed["case7"], gold["7"])
    if case_id == "8":
        return project_case8(observed["case8"], mode8)
    raise Unprojected("no projection for this case")


def qualification(
    loaded: Loaded,
    repository: Path,
    contract_path: Path,
    out: Path,
    *,
    rehearse: Callable[[Loaded, Path], dict[str, Any]] = rehearsal,
    observe: Callable[[Loaded, Path], dict[str, Any]] = product_observations,
    heads: Mapping[str, str] = TASK7_HEADS,
    reload: Callable[[], Loaded] | None = None,
    preflight: Callable[[Loaded, Path], dict[str, Any]] = preflight_gate,
) -> dict[str, Any]:
    """Task 8, once, on the unchanged candidate (design v2 Q1). The keyword overrides exist for the dry run only (Fable v2
    finding 6); `main` passes none. Before the opening every refusal leaves the gold unopened; from the durable opening record
    on, the gold is spent however the run ends, and only gate and class names are recorded (never a gold value)."""
    gold_entry = loaded.manifest.get("gold") or {}
    gold_hex = str(loaded.contract["gold_sha256"]).removeprefix("hex:")
    gold_path = loaded.kit / str(gold_entry.get("kit_path"))
    opening = loaded.kit / "seal" / f"gold-opening-{gold_hex}.json"
    state = _git_state(repository)
    if state["dirty"]:
        raise Refused("the checkout has uncommitted changes, so the tested commit would not be exact")
    if opening.exists():
        raise Refused("an opening record exists: spent gold is never reopened")
    if out.exists():
        raise Refused("the output exists: qualification writes a fresh report")
    if loaded.contract["gold_sha256"] in RETIRED_GOLD:
        raise Refused("the contract pins a retired gold (ADR-059): it is never opened")
    if gold_entry.get("sha256") != loaded.contract["gold_sha256"] or gold_entry.get("kit_path") != GOLD_KIT_PATH:
        raise Refused("the manifest does not pin the contract's gold at its sealed path")
    report: dict[str, Any] = {
        "schema": QUALIFICATION_SCHEMA,
        "phase": "qualification",
        **{k: v for k, v in state.items() if k != "dirty"},
        "custody": dict(sorted(loaded.custody.items())),
        "gold_opened": False,
    }

    def refuse(reason: str) -> NoReturn:
        report["stopped"] = reason
        write_canonical(out, report)
        raise Refused(reason)

    if any(v != "PASS" for v in loaded.custody.values()):
        refuse("custody does not pass; the gold was not opened")
    report["candidate"] = candidate_reconciliation(repository, heads)
    if not report["candidate"]["passed"]:
        refuse("the product is not the Task 7 candidate's; the gold was not opened")
    report["preflight"] = preflight(loaded, repository)
    if report["preflight"]["status"] != "PASS":
        refuse("the gold preflight does not bind this candidate or did not pass; the gold was not opened")
    if interpreter_faults(repository):
        refuse("a product module was imported from outside this checkout; the gold was not opened")
    rehearsed = rehearse(loaded, repository)
    report["rehearsal"] = {
        "sha256": sha256(canonical(rehearsed)),
        "required": rehearsed["required"],
        "d3_unrun": rehearsed.get("d3_unrun"),
    }
    if not rehearsed.get("passed"):
        refuse("the rehearsal did not pass; the gold was not opened")
    try:
        observed = observe(loaded, repository)
    except Exception as reason:  # noqa: BLE001 (Fable L2: the class only, and the gold stays unopened)
        refuse(f"a product observation could not be made ({type(reason).__name__}); the gold was not opened")
    report["case7_rehearsal"] = observed["case7_rehearsal"]
    report["timing"] = timing_gate(loaded, repository, observed["web"], observed["roots"])
    if report["timing"]["status"] != "PASS":  # Fable H2: known from public inputs, so it never spends the gold
        refuse("the timing gate did not pass; the gold was not opened")
    head = state["head"].removeprefix("git:")
    if interpreter_faults(repository):
        refuse("a product module was imported from outside this checkout; the gold was not opened")
    report["tested_source"] = binding = tested_source(repository, commit=head)
    now = _git_state(repository)
    if now["head"] != state["head"] or now["dirty"]:
        refuse("the checkout moved or changed before the opening; the gold was not opened")
    if not gold_path.is_file():
        refuse("the pinned gold file is absent; the gold was not opened")
    record = {
        "schema": OPENING_SCHEMA,
        "head": state["head"],
        "tree": state["tree"],
        "gold_sha256": loaded.contract["gold_sha256"],
        "report": str(out),
        "tested_source": binding,
        "rule": "the gold is spent from this record on, however the run ends",
    }
    with opening.open("xb") as handle:  # durable before the gold is read
        handle.write(canonical(record))
        handle.flush()
        os.fsync(handle.fileno())
    report["gold_opened"] = True
    try:
        data = gold_path.read_bytes()
        if sha256(data) != loaded.contract["gold_sha256"]:
            raise Refused("gold_digest_mismatch")
        raw = strict_json(data)
        cases = raw.get("cases") if isinstance(raw, dict) else None
        envelope = {k: v for k, v in raw.items() if k != "cases"} if isinstance(raw, dict) else raw
        report["envelope"] = "PASS" if isinstance(cases, dict) and not shape.conforms(envelope, loaded.shapes["envelope"]) else "FAIL"
        cases = cases if isinstance(cases, dict) else {}
        ids = set(cases)
        report["case_ids"] = {  # operator 2026-12-10: case 3 (deferred) is recorded, never read or failing (Fable H1)
            "case_missing": sorted(set(SCORED_CASES) - ids),  # public ids only
            "case_extra": bool(ids - set(SCORED_CASES) - {"3"}),  # a flag: never a gold key (Fable M1)
            "case3_present": "3" in ids,
        }
        rows: dict[str, Any] = {"3": {"status": "DEFERRED", "reason": "M5a-2"}}
        for case_id in SCORED_CASES:
            if case_id not in cases:
                rows[case_id] = {"status": "FAIL", "gate": "case_missing"}
                continue
            spec = loaded.shapes["cases"][case_id]
            if shape.conforms(cases[case_id], spec):
                rows[case_id] = {"status": "FAIL", "gate": "gold_shape_unrehearsed"}
                continue
            try:
                actual = project_gold(case_id, observed, cases, loaded.contract["cases"]["8"]["mode"])
                scored = score_opening(case_id, cases[case_id], actual, spec)
                rows[case_id] = {k: scored[k] for k in ("status", "gates", "waived", "index", "entries_waived") if k in scored}
            except Exception as failure:  # noqa: BLE001 (the class only: never its message, which could carry a gold value)
                rows[case_id] = {"status": "FAIL", "gate": type(failure).__name__}
        report["cases"] = rows
        now = _git_state(repository)
        again = (reload or (lambda: load(contract_path, loaded.kit, repository)))()
        if (
            now["head"] != state["head"]
            or now["dirty"]
            or tested_source(repository, commit=head, only=binding["objects"]) != binding
            or interpreter_faults(repository)
            or again.custody != loaded.custody
        ):
            raise Refused("source_or_custody_changed")
        report["passed"] = (
            report["envelope"] == "PASS"
            and not report["case_ids"]["case_missing"]
            and not report["case_ids"]["case_extra"]
            and all(rows[c]["status"] == "PASS" for c in SCORED_CASES)
            and report["timing"]["status"] == "PASS"
        )
    except BaseException as failure:
        report["stopped"] = type(failure).__name__ if not isinstance(failure, Refused) else str(failure)
        report["passed"] = False
        write_canonical(out, report)
        raise
    write_canonical(out, report)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.plan12_memory.m5a_evaluate")
    parser.add_argument("--phase", choices=("rehearsal", "qualification"), required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--kit", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    repository = Path.cwd()
    if args.output.exists():
        raise Refused(f"{args.output} exists: the output must be fresh")
    loaded = load(args.contract, args.kit, repository)
    if args.phase == "qualification":
        opening = args.kit / "seal" / f"gold-opening-{str(loaded.contract['gold_sha256']).removeprefix('hex:')}.json"
        existed = opening.exists()  # the one known path: the seal folder is never listed (design Q1 step 6)
        try:
            report = qualification(loaded, repository, args.contract, args.output)
        except BaseException:
            # Fable L1: opened by its durable record, even when the report itself could not be written
            opened = (opening.exists() and not existed) or (
                args.output.exists() and json.loads(args.output.read_bytes()).get("gold_opened") is True
            )
            if not opened:
                raise  # before the opening: no gold value can be in the message
            print(_STOPPED, file=sys.stderr)  # after it: a fixed message and no traceback (design v2 Q1, F7)
            raise SystemExit(2) from None
        print(f"{args.output}: passed={report['passed']}")
        return 0 if report["passed"] else 1
    report = rehearsal(loaded, repository)
    data = write_canonical(args.output, report)
    print(f"{args.output}: {sha256(data)} passed={report['passed']} required={json.dumps(report['required'], sort_keys=True)}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
