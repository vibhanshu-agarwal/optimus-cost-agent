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
import hashlib
import json
import re
import subprocess
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from tools.plan12_memory import m5a_codec as codec
from tools.plan12_memory import m5a_shape as shape

REHEARSAL_SCHEMA: Final = "plan12-memory-m5a.driver-rehearsal.v1"
MANIFEST_SCHEMA: Final = "plan12-memory-m5a.evaluation-manifest.v1"
MANIFEST: Final = Path("tests/fixtures/plan12_memory_m5a/evaluation-manifest.json")
TWIN_SCHEMA: Final = "plan12-memory-m5a.gold.v1.twin"
CONTROL_SCHEMA: Final = "plan12-memory-m5a.control.v1"
ADDED_TWIN_KEYS: Final = ("mirrors", "inputs")  # a mirror's own keys; the shape and the comparison exclude them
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
    if None in (contract, twin, witness, index):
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
    custody.update(_corpus(index, kit))
    custody.update(_body_sets(index, witness, kit))
    return Loaded(manifest, contract, twin, shapes, witness, index, {k: v for k, v in controls.items() if v is not None}, kit, custody)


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


_APPROVED_POLICY: Final = {  # .env.gateway.example's reviewed dependency policy, with the caps the operator approved at CP1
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
        marker, _, rest = note.partition(":")
        if marker not in NOTE_KEYS:
            raise Unprojected(f"a note the shape has no place for: {marker}")
        subject = rest.rsplit(":", 1)[0] if marker == "non_explicit_profile" else rest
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
        from context_engine.dependency_evidence import _paths
        from context_engine.maven_model import parse_coordinate

        found = [[at[str(path[0].source)], *(at[str(edge.target)] for edge in path)] for path in _paths(result, {parse_coordinate(target)})]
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
    exchange key with its raw observed string and body (`rows`), and the keys the product's requests matched, in order
    (`matched`). `direct` allows the strict command's one-use grants (case 7's singletons)."""
    import tempfile
    from datetime import date

    from context_engine.dependency_evidence import load_support
    from optimus.context.dependency_service import DependencyService, DependencySession
    from optimus.guardrails.file_policy import FilePolicy
    from optimus.guardrails.permissions import ExecutionMode
    from optimus_gateway import dependency_routes as dr
    from optimus_gateway.dependency_fetch import Reply
    from optimus_gateway.dependency_fixture import _request_digest
    from optimus_security.dependency_policy import parse_policy
    from tests.support.gateway_dependency_fixture import load_control
    from tools.plan12_memory import m5a_capacity as capacity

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
    support = load_support((Path(dr.__file__).parent / "dependency_sources" / "spring_support.json").read_bytes())
    with tempfile.TemporaryDirectory() as tmp:
        workspace = Path(tmp)
        for rel, text in sorted(files.items()):
            path = Path(rel)
            if path.is_absolute() or ".." in path.parts:
                raise Unprojected(f"a reader file outside its workspace: {rel}")
            (workspace / path).parent.mkdir(parents=True, exist_ok=True)
            (workspace / path).write_bytes(text.encode("utf-8"))
        matched: list[tuple[str, str, str]] = []
        transport = _logged_transport(exchanges, matched)
        policy = parse_policy(environ)
        record = {
            "synthetic_groups": groups,
            "policy_sha256": sha256(policy.projection().encode("utf-8")),
            "rows": raw_rows,
            "matched": matched,
        }
        start = max((row.observed_ms for row in rows if row.observed_ms is not None), default=None)
        with capacity._Replay(transport, policy, start_ms=start).session() as (client, _scripts):  # freshness as at capture
            service = DependencyService(
                client=client,
                policy=FilePolicy(workspace),
                support=support,
                today=lambda: date.fromisoformat(loaded.contract["evaluation_date_utc"]),
            )
            session = service.start(session_id="m5a-evaluate-mirror", mode=ExecutionMode.AGENT)
            if not isinstance(session, DependencySession):
                raise Unprojected(f"the dependency service did not open: {session}")
            yield session, record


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
    from context_engine.dependency_evidence import _paths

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
    found = [p for p in _paths(replay.result, targets) if all(str(e.target) in at for e in p)]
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


def canonical_record(case_id: str, record: Any, spec: Mapping[str, Any]) -> Any:
    """A record in the codec's comparison form: descriptive leaves dropped, every word leaf replaced by its product code (a word
    in no set by a marker that equals nothing). Shape is checked elsewhere; a value that does not fit its spec is kept as is."""
    drop = object()

    def _descriptive(path: str) -> bool:
        rule = codec.RULES.get(f"{case_id}:{path}")
        return rule is not None and rule.cls == "descriptive"

    def leaf(value: Any, path: str) -> Any:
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
            parts = value.split("; ")
            codes = [codec.code_for("note_kind", part) for part in parts]
            if parts != sorted(parts) or None in codes or len(set(codes)) != len(codes):
                return _NO_WORD
            return sorted(str(code) for code in codes)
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


def product_notes(notes: Iterable[str]) -> dict[str, frozenset[str]]:
    """The product's notes by subject POM identity, as note-kind codes. A marker with no code raises Unprojected."""
    out: dict[str, set[str]] = {}
    for note in notes:
        marker, _, rest = note.partition(":")
        if marker not in codec.WORDS["note_kind"]:
            raise Unprojected("a note the codec has no kind for")
        subject = rest.rsplit(":", 1)[0] if marker == "non_explicit_profile" else rest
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


def fuzz(cases: Mapping[str, Mapping[str, Any]], gate_of: Mapping[str, str], specs: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Each mutation of each expected record must be caught: by the shape guard when it breaks the case's shape (the parser gate),
    else by the comparator through the gate its top-level field belongs to. A reorder the record defines as unordered (a graph's
    non-root coordinates with their edges re-indexed) is no mutation; a raw reorder of indices is. Classes with zero mutations fail."""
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
    from context_engine.maven_model import parse_coordinate
    from optimus.guardrails.permissions import ExecutionMode
    from optimus_gateway.dependency_fixture import FixtureTransport
    from optimus_security.dependency_policy import ADVISORY_ROUTE, parse_policy
    from tools.plan12_memory import m5a_capacity as capacity

    policy = parse_policy({**_APPROVED_POLICY, "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE": "true"})
    posts = {entry["provenance"]["body_sha256"]: entry["request"] for entry in requests.values()}
    transport = FixtureTransport.from_corpus(loaded.kit / "seal" / "corpus-index.json", loaded.kit, posts=posts)

    def identity(text: str) -> dict[str, str]:
        c = parse_coordinate(text)
        return {"group": c.group, "artifact": c.artifact, "version": c.version}

    replies = {}
    with capacity._Replay(transport, policy).session() as (client, _scripts):
        run = client.open_run(session_id="m5a-evaluate-osv", mode=ExecutionMode.AGENT)
        for kind, entry in requests.items():
            action = "osv_batch" if kind == "batch" else "osv_query"
            items = [identity(text) for text in entry["identities"]]
            fields = {"identities": items} if action == "osv_batch" else {"identity": items[0]}
            grant = run.grant_direct(action, fields)
            replies[kind] = run.call(ADVISORY_ROUTE, action, fields, phase="explicit", origin="direct", grant=grant)
    if any(reply.get("status") != "observed" for reply in replies.values()):
        raise Unprojected("a recorded OSV exchange was not observed through the product route")

    def millis(value: str) -> str:
        return value[:23] + "Z"  # the capture's microseconds as the route reports them (milliseconds)

    return {
        "batch": replies["batch"]["results"],
        "positive": replies["positive_singleton"]["results"][0],
        "empty": replies["empty_singleton"]["results"][0],
        "observed": [replies[kind]["observed_utc"] for kind in OSV_KINDS],
        "recorded": [millis(requests[kind]["provenance"]["started_utc"]) for kind in OSV_KINDS],
    }


def input_only(loaded: Loaded, repository: Path) -> dict[str, Any]:
    """Replay each gold case's public input and judge its input-only predicates. The report keeps a digest of each summary and
    case 7's envelope provenance (live credit for the observed reply bytes under their recorded request identities)."""
    roots = _gold_input_roots(loaded.contract, loaded.index)
    summaries = {case: summarize(replay_root(loaded, root)) for case, root in sorted(roots.items())}
    requests = osv_requests(loaded, repository)
    summaries["7"] = replay_osv(loaded, requests)
    judged = judge_predicates(summaries, loaded.contract["note_rule"]["expected_result"])
    return {
        "inputs": {**roots, "7": sorted(OSV_KINDS)},
        "summary_sha256": {case: sha256(canonical(s)) for case, s in sorted(summaries.items())},
        "case7_provenance": {kind: {**entry["provenance"], "credit": "live"} for kind, entry in requests.items()},
        **judged,
    }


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
    """The product's record for one twin case. Graph controls only until the round-150 shapes bring the other kinds."""
    if "coordinates" in case and "root" in case:
        paths = case.get("paths")
        target = case["coordinates"][paths["direct"][-1]] if isinstance(paths, dict) and paths.get("direct") else None
        return project_graph(replay_root(loaded, case["root"]), target, case["encoding"])
    raise Unprojected("no replay for this case kind yet")


def rehearsal(loaded: Loaded, repository: Path) -> dict[str, Any]:
    results: dict[str, Any] = {}
    expected_cases: dict[str, dict[str, Any]] = {}
    for case_id, case in sorted(loaded.twin["cases"].items()):
        expected = _expected(case)
        expected_cases[case_id] = expected
        try:
            actual = replay_twin_case(loaded, case)
        except Unprojected as reason:
            results[case_id] = {"status": "FAIL", "gate": "unprojected", "reason": str(reason)}
            continue
        differs = compare(expected, actual)
        results[case_id] = {
            "status": "PASS" if not differs else "FAIL",
            "differs": differs,
            "gates": sorted({GRAPH_GATES.get(name, f"unmapped:{name}") for name in differs}),
            "mirrors": case.get("mirrors"),
        }
    specs = {cid: loaded.shapes["cases"][c["mirrors"]] for cid, c in loaded.twin["cases"].items() if loaded.shapes and c.get("mirrors")}
    fuzzed = fuzz(expected_cases, GRAPH_GATES, specs)
    predicates = input_only(loaded, repository)
    coverage = gate_coverage(
        results, expected_cases, fuzzed, loaded.custody, custody_rejections((repository / loaded.manifest["twin"]["path"]).read_bytes())
    )
    required = {
        "custody": all(v == "PASS" for k, v in loaded.custody.items() if k != "case_shapes"),
        "case_shapes_pinned": loaded.custody.get("case_shapes") == "PASS",
        "twin_cases_match": all(r["status"] == "PASS" for r in results.values()),
        "fuzz_all_detected": fuzzed["all_detected"],
        "input_only_predicates": all(v == "PASS" for part in ("verdicts", "targeted_rejection") for v in predicates[part].values())
        and not predicates["unrun"],
        "every_gate_controlled_and_rejected": all(set(gate.values()) == {"PASS"} for gate in coverage.values()),
    }
    return {
        "schema": REHEARSAL_SCHEMA,
        "custody": dict(sorted(loaded.custody.items())),
        "cases": results,
        "fuzz": fuzzed,
        "input_only": predicates,
        "gate_coverage": coverage,
        "required": required,
        "passed": all(required.values()),
        "gold_opened": False,
    }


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
        raise Refused("qualification is built with the round-150 case shapes")
    report = rehearsal(loaded, repository)
    data = write_canonical(args.output, report)
    print(f"{args.output}: {sha256(data)} passed={report['passed']} required={json.dumps(report['required'], sort_keys=True)}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
