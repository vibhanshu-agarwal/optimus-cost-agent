"""Plan 12.22 CP1: can factual links be followed safely and kept current? A probe over small made-up projects, never a product path.

G0 is shipped fusion and packing over fixed channel results. G1' adds what a bounded walk over factual links reaches, with the same inputs
and budget. A fact is a file's module, an explicit import with exactly one possible file, or a workspace path written out in a document. An
import proves a reference and nothing more. No model is called, and no source text is kept in a fact or in the report.

A snapshot that ran out of room or time, or whose tree, policy or bytes have since changed, gives no facts at all: a new file can change
what any import means, so nothing gathered before it can be vouched for one edge at a time.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import re
import socket
import sys
import tempfile
import time
from collections import defaultdict, deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final
from unittest.mock import patch

from context_engine.code_index import parse_file, split_terms
from context_engine.context_pack import Pack, assemble_pack
from context_engine.retrieval import WEIGHTS, Hit, Ranked, fuse, lexical_terms
from optimus.guardrails.file_policy import FilePolicy, FilePurpose

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures" / "plan12_memory_m7"
LANGUAGES = ("java", "python")
INPUTS = ("tools/plan12_memory/m7_probe.py", *(f"src/context_engine/{name}.py" for name in ("code_index", "context_pack", "retrieval")))

MAX_FILES: Final = 64
MAX_BYTES: Final = 512 * 1024
SNAPSHOT_SECONDS: Final = 1.0
MAX_HOPS: Final = 2
MAX_NODES: Final = 32
MAX_EDGES: Final = 96
WALK_SECONDS: Final = 0.05
REPEATS = 30
SEEDS: Final = 4  # the first distinct files of the fused order, and what each reached file may add: the plan's settings for links
MATCHES: Final = 3
GRAPH_WEIGHT = 0.5
SWEEP = tuple(range(200, 3001, 100))  # each case again at other budgets: no loss at any, and a report of where links found room

KINDS: Final = ("import", "doc-path", "member")
_PATH = re.compile(r"(?<![\w./\\:-])[\w.-]++(?:/[\w.-]++)*+(?![\\/])")
_JAVA_TYPES: Final = frozenset(f"{kind}_declaration" for kind in ("class", "interface", "enum", "record", "annotation_type"))


class Exhausted(Exception):
    """A limit was reached; the message says which."""


def deadline(seconds: float, clock: Callable[[], float] = time.monotonic) -> Callable[[], None]:
    end = clock() + seconds

    def check() -> None:
        if clock() > end:
            raise Exhausted("time")

    return check


@dataclass(frozen=True, order=True)
class Edge:
    kind: str
    source: str
    target: str
    path: str  # where the fact is written
    line: int
    source_sha256: str
    target_sha256: str
    snapshot: str


@dataclass(frozen=True)
class Snapshot:
    id: str
    files: Mapping[str, str]
    edges: tuple[Edge, ...]
    gaps: tuple[str, ...]  # files that do not parse: they have no facts, and what they would have said is unknown
    exhausted: str | None = None


@dataclass(frozen=True)
class Facts:
    edges: tuple[Edge, ...]
    reason: str | None  # why they are incomplete or withheld


@dataclass(frozen=True)
class Walk:
    reached: tuple[tuple[str, int], ...]
    inspected: int
    stopped: str | None


# --- one snapshot -------------------------------------------------------------------------------------------------------


def _sha(value: Any) -> str:
    return hashlib.sha256(value if isinstance(value, bytes) else json.dumps(value).encode()).hexdigest()


def _read(root: Path, check: Callable[[], None]) -> tuple[str, frozenset[str], dict[str, bytes]]:
    """The tree's identity, every admitted name, and the text of those that have any. A policy keeps its ignore files, so each read has its own."""
    policy = FilePolicy(root)
    listed, unlisted = policy.names(check)
    if unlisted:
        raise Exhausted("unlisted folder")
    present: dict[str, str] = {}
    sources: dict[str, bytes] = {}
    room = MAX_BYTES
    for name in listed:
        check()
        if (policy.root / name).resolve() != policy.root / name:
            continue  # an alias: the file itself is listed under its own name
        if len(present) == MAX_FILES:
            raise Exhausted("files")
        decision, data = policy.read(name, purpose=FilePurpose.INDEX, max_bytes=room)
        if decision.reason == "excluded.too_large":
            raise Exhausted("bytes")
        if decision.reason == "excluded.empty":
            data = b""  # its name still counts: an empty __init__.py makes a package
        present[name] = decision.reason if data is None else _sha(data)
        if data is not None:
            room -= len(data)
            sources[name] = data
    return _sha([policy.revision(), sorted(present.items())]), frozenset(present), sources


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def _module_file(base: str, parts: Sequence[str], present: frozenset[str]) -> str | None:
    stem = "/".join(filter(None, (base, *parts)))
    found = [path for path in (f"{stem}.py", f"{stem}/__init__.py") if path in present]
    return found[0] if len(found) == 1 else None


def _may_bind(tree: ast.AST | None, name: str) -> bool:
    """Whether a package's own code may give this name another meaning than its submodule. Code that does not parse may do anything."""
    if tree is None:
        return True
    for node in ast.walk(tree):
        if isinstance(node, ast.alias):
            bound = node.asname or node.name.partition(".")[0]
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound = node.id
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            bound = node.name
        else:
            continue
        if bound in (name, "*"):
            return True
    return False


def _python_links(path: str, trees: Mapping[str, ast.Module], present: frozenset[str]) -> Iterator[tuple[str, int]]:
    packages = {_folder(name) for name in present if PurePosixPath(name).name == "__init__.py"}
    here = _folder(path)

    def absolute(parts: Sequence[str]) -> str | None:
        bases = {_folder(folder) for folder in packages if folder.rpartition("/")[2] == parts[0] and _folder(folder) not in packages}
        if here not in packages and "/".join(filter(None, (here, f"{parts[0]}.py"))) in present:
            bases.add(here)  # a script finds the modules beside it
        return _module_file(bases.pop(), parts, present) if len(bases) == 1 else None

    def relative(level: int, parts: Sequence[str]) -> str | None:
        base = here
        for _ in range(level - 1):
            if base not in packages:
                return None
            base = _folder(base)
        return _module_file(base, parts, present) if base in packages else None

    for node in ast.walk(trees[path]):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (found := absolute(alias.name.split("."))) is not None:
                    yield found, node.lineno
        elif isinstance(node, ast.ImportFrom):
            parts = node.module.split(".") if node.module else []
            target = relative(node.level, parts) if node.level else absolute(parts)
            if target is None:
                continue
            yield target, node.lineno
            if PurePosixPath(target).name != "__init__.py":
                continue
            for alias in node.names:
                submodule = _module_file(_folder(target), [alias.name], present)
                if submodule is not None and not _may_bind(trees.get(target), alias.name):
                    yield submodule, node.lineno


@dataclass(frozen=True)
class _Java:
    package: str | None
    package_line: int
    types: tuple[str, ...]
    imports: tuple[tuple[str, int], ...]  # the type each import names, or a type nested in it


def _java(data: bytes) -> _Java | None:
    import tree_sitter  # noqa: PLC0415 - the optional memory packages, needed only for a Java file
    import tree_sitter_java  # noqa: PLC0415

    root = tree_sitter.Parser(tree_sitter.Language(tree_sitter_java.language())).parse(data).root_node
    if root.has_error:
        return None
    package, package_line, types, imports = None, 0, [], []
    for node in root.children:
        line = node.start_point[0] + 1
        if node.type in _JAVA_TYPES:
            named = node.child_by_field_name("name")
            if named is not None:
                types.append(data[named.start_byte : named.end_byte].decode())
        elif node.type in {"package_declaration", "import_declaration"}:
            spelled = next(child for child in node.named_children if child.type in {"scoped_identifier", "identifier"})
            name = "".join(data[spelled.start_byte : spelled.end_byte].decode().split())
            inside = {child.type for child in node.children}
            if node.type == "package_declaration":
                package, package_line = name, line
            elif "static" in inside:  # a static import names a type's member, or with .* the type itself
                imports.append((name if "asterisk" in inside else name.rpartition(".")[0], line))
            elif "asterisk" not in inside:
                imports.append((name, line))
    return _Java(package, package_line, tuple(types), tuple(imports))


def _java_owner(name: str, owners: Mapping[str, set[str]], unreadable: set[str]) -> str | None:
    while name:
        if name.rpartition(".")[2] in unreadable:
            return None  # that file may declare this type too
        if name in owners:
            return next(iter(owners[name])) if len(owners[name]) == 1 else None
        name = name.rpartition(".")[0]  # a nested type belongs to its enclosing type's file
    return None


def _links(
    present: frozenset[str], sources: Mapping[str, bytes], check: Callable[[], None]
) -> tuple[dict[tuple[str, str, str], tuple[str, int]], tuple[str, ...]]:
    """Every fact as (kind, source, target) and where it is first written, and the files that do not parse."""
    found: list[tuple[str, str, str, str, int]] = []
    trees: dict[str, ast.Module] = {}
    java: dict[str, _Java] = {}
    gaps: list[str] = []
    for path, data in sources.items():
        check()
        if path.endswith(".py"):
            try:
                trees[path] = ast.parse(data)
            except SyntaxError, ValueError, RecursionError, MemoryError:
                gaps.append(path)
        elif path.endswith(".java"):
            parsed = _java(data)
            if parsed is None:
                gaps.append(path)
            else:
                java[path] = parsed
        elif path.endswith(".md"):
            for number, text in enumerate(data.decode().splitlines(), start=1):
                names = (match.group().rstrip(".") for match in _PATH.finditer(text))
                found.extend(("doc-path", path, name, path, number) for name in names if name in present)
    for path in trees:
        check()
        found.extend(("import", path, target, path, line) for target, line in _python_links(path, trees, present))
        marker = f"{_folder(path)}/__init__.py".lstrip("/")
        if marker in present:
            found.append(("member", f"module:{_folder(path)}", path, marker, 1))
    owners: defaultdict[str, set[str]] = defaultdict(set)
    for path, unit in java.items():
        if unit.package is not None:
            found.append(("member", f"module:{unit.package}", path, path, unit.package_line))
            for name in unit.types:
                owners[f"{unit.package}.{name}"].add(path)
    unreadable = {PurePosixPath(path).stem for path in gaps if path.endswith(".java")}
    for path, unit in java.items():
        for name, line in unit.imports:
            if (target := _java_owner(name, owners, unreadable)) is not None:
                found.append(("import", path, target, path, line))
    usable = {path for path, data in sources.items() if data} - set(gaps)
    links: dict[tuple[str, str, str], tuple[str, int]] = {}
    for kind, source, target, path, line in sorted(found, key=lambda link: link[4]):
        if source != target and target in usable:
            links.setdefault((kind, source, target), (path, line))
    return links, tuple(sorted(gaps))


def collect(root: Path, check: Callable[[], None] | None = None) -> Snapshot:
    check = check or deadline(SNAPSHOT_SECONDS)
    try:
        identity, present, sources = _read(root, check)
        links, gaps = _links(present, sources, check)
        check()
    except Exhausted as stop:
        return Snapshot("", {}, (), (), str(stop))
    files = {path: _sha(data) for path, data in sources.items()}
    members: defaultdict[str, list[tuple[str, str]]] = defaultdict(list)
    for kind, source, target in links:
        if kind == "member":
            members[source].append((target, files[target]))
    hashes = {**files, **{module: _sha(sorted(held)) for module, held in members.items()}}
    edges = sorted(
        Edge(kind, source, target, path, line, hashes[source], hashes[target], identity)
        for (kind, source, target), (path, line) in links.items()
    )
    return Snapshot(identity, files, tuple(edges), gaps)


def verified(root: Path, snapshot: Snapshot, check: Callable[[], None] | None = None) -> Facts:
    """The snapshot's facts, if the files, the policy and every byte are still what it saw. Hashed again, because a size or a time can lie."""
    check = check or deadline(SNAPSHOT_SECONDS)
    if snapshot.exhausted:
        return Facts((), snapshot.exhausted)
    try:
        identity, _present, _sources = _read(root, check)
        check()
    except Exhausted as stop:
        return Facts((), str(stop))
    if identity != snapshot.id:
        return Facts((), "changed")
    return Facts(snapshot.edges, "malformed file" if snapshot.gaps else None)


# --- the walk -----------------------------------------------------------------------------------------------------------


def follow(edges: Sequence[Edge], seeds: Sequence[str], clock: Callable[[], float] = time.monotonic) -> Walk:
    """Breadth first, both ways along each edge, always in the same order. Stopping early keeps what was reached and says why."""
    check = deadline(WALK_SECONDS, clock)
    beside: defaultdict[str, list[tuple[int, bool, str]]] = defaultdict(list)
    for edge in edges:
        beside[edge.source].append((KINDS.index(edge.kind), False, edge.target))
        beside[edge.target].append((KINDS.index(edge.kind), True, edge.source))
    hops = dict.fromkeys(seeds, 0)
    waiting = deque(hops)
    inspected = 0

    def done(stopped: str | None) -> Walk:
        return Walk(tuple((name, hop) for name, hop in hops.items() if hop), inspected, stopped)

    while waiting:
        node = waiting.popleft()
        if hops[node] == MAX_HOPS:
            continue
        for _kind, _incoming, other in sorted(beside[node]):
            if inspected == MAX_EDGES:
                return done("edges")
            try:
                check()
            except Exhausted as stop:
                return done(str(stop))
            inspected += 1
            if other in hops:
                continue
            if len(hops) == MAX_NODES:
                return done("nodes")
            hops[other] = hops[node] + 1
            waiting.append(other)
    return done(None)


# --- G0 against G1' -----------------------------------------------------------------------------------------------------


def _reader(root: Path) -> Callable[[str], bytes | None]:
    policy = FilePolicy(root)
    return lambda path: policy.read(path, purpose=FilePurpose.AUTOMATIC)[1]


def _records(root: Path, snapshot: Snapshot) -> dict[str, list[Hit]]:
    """What the shipped index would hold for each file."""
    read = _reader(root)
    return {path: [Hit.from_wire(item.wire()) for item in parse_file(path, read(path) or b"").records] for path in snapshot.files}


def matching(hits: Sequence[Hit], terms: set[str], limit: int = MATCHES) -> list[Hit]:
    """A file's own best rows for a task: most distinct task words in the name and signature, then line, then id. A row with none is left out."""
    scored = [(len(terms & set(split_terms([hit.symbol or "", hit.signature or ""]).split())), hit) for hit in hits if hit.kind == "symbol"]
    scored.sort(key=lambda item: (-item[0], item[1].start_line or 0, item[1].id))
    return [hit for score, hit in scored if score][:limit]


def _named(records: Mapping[str, Sequence[Hit]], path: str, symbol: str) -> Hit:
    return next(hit for hit in records[path] if hit.symbol == symbol)


def _shown(pack: Pack) -> list[list[str | None]]:
    return sorted([row.path, row.symbol] for row in pack.selected if row.disclosure in {"signature", "body"})


def compare(root: Path, edges: Sequence[Edge], case: Mapping[str, Any], records: Mapping[str, Sequence[Hit]]) -> dict[str, Any]:
    channels = {name: [_named(records, *row) for row in case[name]] for name in ("lexical", "dense")}

    def pack(ranked: Sequence[Ranked]) -> Pack:
        return assemble_pack(
            required=(), ranked=ranked, read=_reader(root), estimate=lambda text: len(text.encode()), budget_tokens=case["budget"]
        )

    base = fuse(channels)
    walked = follow(edges, list(dict.fromkeys(item.hit.path for item in base))[:SEEDS])
    known = {item.hit.id for item in base}
    terms = set(lexical_terms(case["task"]))
    linked = [hit for name, _hop in walked.reached for hit in matching(records.get(name, ()), terms) if hit.id not in known]
    before, after = pack(base), pack(fuse({**channels, "graph": linked}, weights={**WEIGHTS, "graph": GRAPH_WEIGHT}))
    shown_before, shown_after = _shown(before), _shown(after)
    through_links = [[hit.path, hit.symbol] for hit in linked]
    return {
        "id": case["id"],
        "stopped": walked.stopped,
        "g0": {
            "shown": shown_before,
            "over_budget": sum(row.reason == "over the budget" for row in before.selected),
            "tokens": before.tokens,
        },
        "g1": {
            "shown": shown_after,
            "linked": [row for row in case["linked"] if row in through_links and row in shown_after and row not in shown_before],
            "displaced": [row for row in shown_before if row not in shown_after],
            "tokens": after.tokens,
        },
    }


def _sweep(root: Path, edges: Sequence[Edge], case: Mapping[str, Any], records: Mapping[str, Sequence[Hit]]) -> dict[str, list[int]]:
    results = {budget: compare(root, edges, {**case, "budget": budget}, records) for budget in SWEEP}
    return {
        "g0_over_budget_at": [budget for budget, result in results.items() if result["g0"]["over_budget"]],
        "displaced_at": [budget for budget, result in results.items() if result["g1"]["displaced"]],
        "required_lost_at": [b for b, result in results.items() if any(row in case["required"] for row in result["g1"]["displaced"])],
        "linked_at": [budget for budget, result in results.items() if case["linked"] and result["g1"]["linked"] == case["linked"]],
    }


def _judge(case: Mapping[str, Any], result: Mapping[str, Any]) -> list[str]:
    before, after = result["g0"]["shown"], result["g1"]["shown"]
    said = []
    if result["stopped"]:
        said.append(f"the walk stopped at its limit: {result['stopped']}")
    if missing := [row for row in case["required"] if row not in case["linked"] and row not in before]:
        said.append(f"G0 did not show {missing}")
    if case["over_budget"] and not result["g0"]["over_budget"]:
        said.append("nothing was over the budget, so losing nothing proves nothing")
    if lost := [row for row in case["required"] if row in before and row not in after]:
        said.append(f"G1' lost {lost}")
    if swept := result["sweep"]["required_lost_at"]:
        said.append(f"G1' lost required evidence at budgets {swept}")
    if (
        result["g1"]["linked"] != case["linked"] and not case["over_budget"]
    ):  # links rank below direct hits, so a full pack may leave them out
        said.append(f"linked evidence: expected {case['linked']}, found {result['g1']['linked']}")
    return [f"{case['id']}: {text}" for text in said]


# --- one language's fixture ---------------------------------------------------------------------------------------------


def _lay_out(root: Path, files: Mapping[str, Sequence[str]], *, backwards: bool = False) -> Path:
    for path, lines in sorted(files.items(), reverse=backwards):
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        times = target.stat() if target.exists() else None
        target.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8", newline="\n")
        if times is not None:  # an edit keeps the old time, so only the bytes can give it away
            os.utime(target, ns=(times.st_atime_ns, times.st_mtime_ns))
    return root


def _link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        import _winapi  # noqa: PLC0415

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _rows(edges: Sequence[Edge]) -> list[list[Any]]:
    return sorted([edge.kind, edge.source, edge.target, edge.path, edge.line] for edge in edges)


def _difference(expected: Sequence[Any], found: Sequence[Any]) -> str:
    return f"missing {[row for row in expected if row not in found]}, extra {[row for row in found if row not in expected]}"


def _control(root: Path, fixture: Mapping[str, Any], control: Mapping[str, Any]) -> dict[str, Any]:
    """One change to a fresh copy: what earlier facts do, and what a new snapshot says."""
    _lay_out(root, fixture["files"])
    before = collect(root)
    for path in control.get("delete", ()):
        (root / path).unlink()
    _lay_out(root, control.get("write", {}))
    links = [root / path for path in control.get("link", {})]
    for link, target in zip(links, control.get("link", {}).values(), strict=True):
        _link(link, root / target)
    old, after = verified(root, before), collect(root)
    for link in links:  # so that clearing the copy cannot follow it
        os.rmdir(link) if sys.platform == "win32" else link.unlink()
    said = []
    expected_old = Facts((), "changed") if control["stale"] else Facts(before.edges, None)
    if before.exhausted or old != expected_old:
        said.append(f"facts gathered before the change: {len(old.edges)} given, reason {old.reason}")
    rows = _rows(after.edges)
    expected = sorted([*(row for row in fixture["edges"] if row not in control["removed"]), *control["added"]])
    if after.exhausted or rows != expected:
        said.append(f"edges after the change: {after.exhausted or _difference(expected, rows)}")
    if list(after.gaps) != control.get("gaps", []):
        said.append(f"gaps: {list(after.gaps)}")
    if target := control.get("target"):
        importers = [
            {edge.source for edge in snapshot.edges if edge.kind == "import" and edge.target == target} for snapshot in (before, after)
        ]
        if before.files[target] != after.files[target] or not importers[0] < importers[1]:
            said.append(f"no new importer of {target} while its own bytes stayed the same")
    return {"name": control["name"], "earlier_facts": old.reason or "given", "edges": len(rows), "failures": said}


def probe(fixture: Mapping[str, Any], *, repeats: int | None = None) -> dict[str, Any]:
    failures: list[str] = []
    snapshot_ms: list[float] = []
    walk_ms: list[float] = []
    seen: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="m7-probe-") as scratch:
        copies = [_lay_out(Path(scratch) / name, fixture["files"], backwards=name == "b") for name in ("a", "b")]
        for turn in range(REPEATS if repeats is None else repeats):
            root = copies[turn % 2]  # the second copy was written in the opposite order
            check, started = deadline(SNAPSHOT_SECONDS), time.perf_counter()
            snapshot = collect(root, check)
            facts = verified(root, snapshot, check)
            snapshot_ms.append((time.perf_counter() - started) * 1000)
            if facts.reason:
                failures.append(f"repeat {turn}: facts withheld: {facts.reason}")
                continue
            walks = []
            for expected in fixture["walks"]:
                started = time.perf_counter()
                walked = follow(facts.edges, [expected["seed"]])
                walk_ms.append((time.perf_counter() - started) * 1000)
                walks.append({"seed": expected["seed"], "reached": [list(row) for row in walked.reached], "inspected": walked.inspected})
                if walked.stopped:
                    failures.append(f"repeat {turn}: walk {expected['seed']} stopped: {walked.stopped}")
            records = _records(root, snapshot)
            cases = [compare(root, facts.edges, case, records) for case in fixture["cases"]]
            rows = _rows(facts.edges)
            seen.add(_sha([snapshot.id, rows, walks, cases]))
        if len(seen) == 1:
            if rows != sorted(fixture["edges"]):
                failures.append(f"edges: {_difference(fixture['edges'], rows)}")
            failures += [f"walk {want['seed']}: {got}" for want, got in zip(fixture["walks"], walks, strict=True) if want != got]
            for case, result in zip(fixture["cases"], cases, strict=True):
                result["sweep"] = _sweep(root, facts.edges, case, records)
                failures += _judge(case, result)
            if not any(result["g1"]["linked"] for result in cases):
                failures.append("no linked evidence was found in any case")
        else:
            failures.append(f"{len(seen)} different results from the same files")
            rows, walks, cases = [], [], []
        controls = [_control(Path(scratch) / f"control-{n}", fixture, control) for n, control in enumerate(fixture["controls"])]
        failures += [f"{control['name']}: {text}" for control in controls for text in control["failures"]]
    return {
        "edges": rows,
        "walks": walks,
        "cases": cases,
        "controls": controls,
        "repeats": len(snapshot_ms),
        "snapshot_ms_max": round(max(snapshot_ms), 3),
        "walk_ms_max": round(max(walk_ms, default=0.0), 3),
        "failures": failures,
    }


# --- forced limits, the network guard and the report --------------------------------------------------------------------


def forced_limits() -> dict[str, dict[str, Any]]:
    """Each limit driven to its end: what stopped, and how many facts or files came out anyway."""

    def over(files: Mapping[str, Sequence[str]], check: Callable[[], None] | None = None) -> dict[str, Any]:
        with tempfile.TemporaryDirectory(prefix="m7-limit-") as scratch:
            root = _lay_out(Path(scratch), files)
            snapshot = collect(root, check)
            return {"stopped": snapshot.exhausted, "given": len(verified(root, snapshot).edges)}

    def link(source: str, target: str) -> Edge:
        return Edge("import", source, target, source, 1, "", "", "")

    def ticking(step: float) -> Callable[[], float]:
        ticks = iter(range(1_000_000))
        return lambda: next(ticks) * step

    names = [f"n{number:02}" for number in range(40)]
    walks = {
        "walk nodes": follow([link(name, "seed") for name in names], ["seed"]),
        "walk edges": follow([link(a, b) for a in names[:12] for b in names[:12] if a != b], ["n00"]),
        "walk time": follow([link(name, "seed") for name in names], ["seed"], ticking(WALK_SECONDS / 4)),
    }
    pair = {"p/__init__.py": [], "p/a.py": ["x = 1"], "p/b.py": ["import p.a"]}
    return {
        "snapshot files": over({**pair, **{f"f{number}.py": ["x = 1"] for number in range(MAX_FILES)}}),
        "snapshot bytes": over({**pair, "big.md": ["a" * MAX_BYTES]}),
        "snapshot time": over(pair, deadline(SNAPSHOT_SECONDS, ticking(SNAPSHOT_SECONDS / 4))),
        **{name: {"stopped": walked.stopped, "given": len(walked.reached)} for name, walked in walks.items()},
    }


FORCED = {
    "snapshot files": {"stopped": "files", "given": 0},
    "snapshot bytes": {"stopped": "bytes", "given": 0},
    "snapshot time": {"stopped": "time", "given": 0},
    "walk nodes": {"stopped": "nodes", "given": MAX_NODES - 1},
    "walk edges": {"stopped": "edges", "given": 11},
    "walk time": {"stopped": "time", "given": 4},
}


@contextmanager
def no_network() -> Iterator[list[str]]:
    calls: list[str] = []

    def refused(name: str) -> Callable[..., Any]:
        def refuse(*_args: Any, **_kwargs: Any) -> Any:
            calls.append(name)
            raise PermissionError(f"the probe makes no network call, and this was one: {name}")

        return refuse

    with (
        patch.object(socket.socket, "connect", refused("connect")),
        patch.object(socket.socket, "connect_ex", refused("connect_ex")),
        patch.object(socket, "getaddrinfo", refused("getaddrinfo")),
    ):
        yield calls


def digest(path: Path) -> str:
    """The prefix keeps a secret scan from reading a digest as a key, and a checkout may have changed the line endings."""
    return digest_of(path.read_bytes())


def digest_of(data: bytes) -> str:
    return "hex:" + _sha(data.replace(b"\r\n", b"\n"))


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").partition("\n")[0])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path, default=FIXTURES)
    options = parser.parse_args(arguments)
    checked = json.loads((options.fixtures / "checked.json").read_text(encoding="utf-8"))
    fixtures = {f"{name}.json": digest(options.fixtures / f"{name}.json") for name in LANGUAGES}
    started = datetime.now(UTC).isoformat(timespec="seconds")
    with no_network() as calls:
        languages = {name: probe(json.loads((options.fixtures / f"{name}.json").read_text(encoding="utf-8"))) for name in LANGUAGES}
        limits = forced_limits()
    failures = [f"{name}: {text}" for name, result in languages.items() for text in result["failures"]]
    failures += [f"limit {name}: {limits[name]}" for name, expected in FORCED.items() if limits[name] != expected]
    unsound = [
        reason
        for reason, holds in (
            ("a fixture was not checked against its source", checked["files"] != fixtures),
            ("not native Windows", sys.platform != "win32"),
            ("a network call was attempted", bool(calls)),
        )
        if holds
    ]
    attempt = {
        "started_at": started,
        "verdict": "FAIL" if failures else "INCONCLUSIVE" if unsound else "PASS",
        "failures": failures,
        "unsound": unsound,
        "fixtures": fixtures,
        "fixtures_checked_by": checked["by"],
        "code": {name: digest(ROOT / name) for name in INPUTS},
        "python": platform.python_version(),
        "platform": platform.platform(),
        "network_calls": len(calls),
        "limits": limits,
        "languages": languages,
    }
    report: dict[str, Any] = {"plan": "12.22", "task": 2, "attempts": []}
    if options.output.exists():
        report = json.loads(options.output.read_text(encoding="utf-8"))
    report["attempts"].append(attempt)
    report["verdict"] = attempt["verdict"]
    options.output.parent.mkdir(parents=True, exist_ok=True)
    options.output.write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(f"{attempt['verdict']}: attempt {len(report['attempts'])}, {len(failures)} failures", *failures, *unsound, sep="\n  ")
    return 0 if attempt["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
