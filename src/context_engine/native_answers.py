"""Plan 12.18 Task 7: dependency answers that rest on a matching native report.

Pure. A report upgrades only what it says itself: the selected components, their scopes and who requests them. Everything else in an
answer keeps its own basis, so a `native` row is never a guess beside a fact."""

from __future__ import annotations

import hashlib
import json
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Final

from context_engine.dependency import ClosureResult, Inventory
from context_engine.dependency_evidence import MAX_PATHS, OperationResult, based, conflicts_result, declaration_how, declaration_name
from context_engine.gradle_dependency import GRADLE_LABEL
from context_engine.native_reports import NativeEdge, NativeGraph, NativeNode

NATIVE_LABEL: Final = "offline by tool flag, not an OS network block"
# a receipt input that is no path: `//native/<the recipe's words>`, bound to `NativeReport.receipt`
NATIVE_INPUT: Final = "//native/"


@dataclass(frozen=True)
class NativeReport:
    """One stored report that matches the workspace, its settings and its tools as they are now."""

    source: str  # the recipe's words
    binding: str
    observed_utc: str
    graph: NativeGraph
    configuration: str = ""  # Gradle

    @property
    def receipt(self) -> str:
        """What an approval binds: what the report was made on and with, and what it says."""
        said = json.dumps(self.graph.as_json(), sort_keys=True).encode()
        return f"{self.binding}:{hashlib.sha256(said).hexdigest()}"

    @property
    def label(self) -> str:
        where = f" for {self.configuration}" if self.configuration else ""
        return f"native report{where} of {self.observed_utc}: {NATIVE_LABEL}"


def resting(result: OperationResult, reports: Sequence[NativeReport], labels: tuple[str, ...]) -> OperationResult:
    """The answer, saying which reports it rests on and binding them for the approval receipt."""
    inputs = {**result.extra_inputs, **{f"{NATIVE_INPUT}{report.source}": report.receipt for report in reports}}
    return replace(result, labels=(*(report.label for report in reports), *labels), extra_inputs=inputs)


def _marks(node: NativeNode) -> str:
    return f" [{node.scope}{', optional' if node.optional else ''}]" if node.scope else ""


def _named(node: NativeNode) -> str:
    if node.project:
        return f"project {node.id}"
    group, artifact = node.key
    return ":".join(part for part in (group, artifact, *node.variant, node.version) if part)


# --- Maven ----------------------------------------------------------------------------------------------------------------------------


def maven_inventory(result: OperationResult, inventory: Inventory, report: NativeReport) -> OperationResult:
    """Each declaration Maven selected with Maven's own version and scope, then what they bring. One it did not select stays an estimate,
    and so does what the estimate adds about one it did: where its version is managed."""
    graph = report.graph
    nodes = {node.id: node for node in graph.nodes}
    direct = {_slot(nodes[edge.target]): nodes[edge.target] for edge in graph.edges if edge.source == graph.root}
    first = len(result.rows) - len(inventory.declarations)
    rows, left = list(result.rows[:first]), False
    for estimated, item in zip(result.rows[first:], inventory.declarations, strict=True):
        kind = "" if item.type == "jar" else item.type
        node = None if item.stop else direct.pop((item.group, item.artifact, kind, item.classifier or ""), None)
        if node is None:
            left = True
            rows.append(estimated)
            continue
        rows.append(based(f"dep {declaration_name(item)}:{node.version}{_marks(node)} resolved, declared", "native"))
        same, how = (node.version, node.scope) == (item.version, item.scope), declaration_how(item)
        if not same:
            rows.append(based(f"  the estimate had {item.version or '?'} [{item.scope}] {how}", "estimate"))
        elif how != "declared":
            rows.append(based(f"  {how}", "estimate"))
    top = {edge.target for edge in graph.edges if edge.source == graph.root}
    rows += [based(f"dep {_named(node)}{_marks(node)} resolved, declared", "native") for node in direct.values()]
    rows += [
        based(f"resolved {_named(node)}{_marks(node)}", "native")
        for node in sorted(graph.nodes)
        if node.id != graph.root and node.id not in top
    ]
    coverage = {**result.coverage, "resolved": len(graph.nodes) - 1}
    if left:
        return resting(replace(result, rows=tuple(rows), coverage=coverage), [report], result.labels)
    return resting(replace(result, status="ok", rows=tuple(rows), frontier=(), coverage=coverage), [report], ())


def _slot(node: NativeNode) -> tuple[str, str, str, str]:
    return (*node.key, *node.variant)


def maven_conflicts(closure: ClosureResult, report: NativeReport) -> OperationResult:
    """The competing requests are the estimate's; the winner is Maven's, each variant it selected with its own version."""
    selected: dict[tuple[str, str], set[str]] = {}
    for node in report.graph.nodes:
        if node.id != report.graph.root:
            variant = ":".join(part for part in node.variant if part)
            selected.setdefault(node.key, set()).add(f"{node.version}{f' ({variant})' if variant else ''}")
    result = conflicts_result(closure, {key: ", ".join(sorted(versions)) for key, versions in selected.items()})
    return resting(result, [report], result.labels)


def maven_why(result: OperationResult, report: NativeReport, group: str, artifact: str) -> OperationResult:
    """Maven's own path, then every path the estimate sees under its own label."""
    rows = _why_rows(report, group, artifact)
    if not result.rows:  # the estimate found nothing: its reason would speak for an answer that now has one
        return resting(OperationResult("why", "ok", rows, frontier=result.frontier, coverage=result.coverage), [report], ())
    return resting(replace(result, rows=(*rows, *result.rows)), [report], result.labels)


# --- Gradle, one report for each configuration ----------------------------------------------------------------------------------------


def gradle_inventory(result: OperationResult, reports: Sequence[NativeReport]) -> OperationResult:
    found: dict[NativeNode, list[str]] = {}
    for report in reports:
        for node in report.graph.nodes:
            if node.id != report.graph.root:
                found.setdefault(replace(node, causes=()), []).append(report.configuration)
    rows = [based(f"resolved {_named(node)} in {', '.join(names)}", "native") for node, names in sorted(found.items())]
    rest = based(f"graph unknown outside {_configurations(reports)}: {_NEEDS}", "native-only")
    coverage = {**result.coverage, "resolved": len(found)}
    return resting(replace(result, rows=(*result.rows[:-1], *rows, rest), coverage=coverage), reports, result.labels)


_NEEDS: Final = "another configuration needs its own approved Gradle resolution report"


def _configurations(reports: Sequence[NativeReport]) -> str:
    return ", ".join(report.configuration for report in reports)


def graph_coverage(reports: Sequence[NativeReport]) -> str:
    return f"graph coverage native for {_configurations(reports)}; unknown elsewhere: {_NEEDS}"


def gradle_why(reports: Sequence[NativeReport], group: str, artifact: str) -> OperationResult:
    rows = tuple(row for report in reports for row in _why_rows(report, group, artifact))
    return resting(OperationResult("why", "partial", rows, frontier=(graph_coverage(reports),)), reports, (GRADLE_LABEL,))


def gradle_conflicts(reports: Sequence[NativeReport]) -> OperationResult:
    """What was requested at another version than the one Gradle selected, or as another module, with Gradle's own causes."""
    rows: list[str] = []
    for report in reports:
        before = len(rows)
        asked: dict[str, set[str]] = {}
        for edge in report.graph.edges:
            if edge.requested:
                asked.setdefault(edge.target, set()).add(edge.requested)
        for node in report.graph.nodes:
            if node.project or (len(asked.get(node.id, set()) | {node.version}) == 1 and "CONFLICT_RESOLUTION" not in node.causes):
                continue
            requested = ", ".join(sorted(asked.get(node.id, set()))) or "no version"
            causes = ", ".join(cause.lower().replace("_", " ") for cause in node.causes)
            name = ":".join(node.key)
            kind = "substitution" if ":" in requested else "conflict"  # another module was asked for, and named whole
            rows.append(
                based(f"{kind} {name} in {report.configuration}: requested {requested}; winner {node.version} ({causes})", "native")
            )
        if len(rows) == before:
            rows.append(based(f"no version conflict in {report.configuration}", "native"))
    return resting(OperationResult("conflicts", "partial", tuple(rows), frontier=(graph_coverage(reports),)), reports, (GRADLE_LABEL,))


# --- the graph ------------------------------------------------------------------------------------------------------------------------


def _why_rows(report: NativeReport, group: str, artifact: str) -> tuple[str, ...]:
    """One row for each component that requests the artifact, by the shortest way to it, or that the build does not select it."""
    graph = report.graph
    nodes: Mapping[str, NativeNode] = {node.id: node for node in graph.nodes}
    where = f" in {report.configuration}" if report.configuration else ""
    targets = sorted(node.id for node in graph.nodes if not node.project and node.id != graph.root and node.key == (group, artifact))
    if not targets:
        return (based(f"{group}:{artifact} is not in the resolved graph{where}", "native"),)
    # a constraint limits a version and brings nothing in
    edges = [edge for edge in graph.edges if not edge.constraint]
    before = _reached_from(graph.root, edges)
    paths: list[list[str]] = []
    for target in targets:
        for source in sorted({edge.source for edge in edges if edge.target == target and edge.source in before}):
            path = [target, source]
            while path[-1] != graph.root:
                path.append(before[path[-1]])
            if target not in path[1:]:  # what the artifact itself brings does not bring it in
                paths.append(path[::-1])
    paths.sort(key=lambda path: (len(path), path))
    rows = []
    for path in paths[:MAX_PATHS]:
        hops = " > ".join(f"{_named(nodes[step])}{_marks(nodes[step])}" for step in path[1:])
        length = "direct" if len(path) == 2 else f"{len(path) - 1} hops"
        rows.append(based(f"{length}{where}: {_named(nodes[path[0]])} > {hops}", "native"))
    if len(paths) > MAX_PATHS:
        rows.append(based(f"{len(paths) - MAX_PATHS} more components request it{where}", "native"))
    return tuple(rows)


def _reached_from(root: str, edges: Sequence[NativeEdge]) -> dict[str, str]:
    """Each component with the one before it on a shortest way from the root."""
    outgoing: dict[str, list[str]] = {}
    for edge in sorted(edges):
        outgoing.setdefault(edge.source, []).append(edge.target)
    before = {root: root}
    waiting = deque([root])
    while waiting:
        node = waiting.popleft()
        for target in outgoing.get(node, []):
            if target not in before:
                before[target] = node
                waiting.append(target)
    return before
