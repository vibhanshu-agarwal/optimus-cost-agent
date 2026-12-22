"""Plan 12.18 Task 7: what a native Maven or Gradle report says, projected onto coordinates and edges only.

Pure: bytes in, a bounded projection out. A report that is filtered, malformed or rests on something that can change under the same name
is refused whole; a part of one is never kept."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from context_engine.maven_model import CoordinateRejected, PomModel, PomRejected, coordinate, is_release, project_pom

MAX_REPORT_BYTES: Final = 4 * 1024 * 1024
MAX_NODES: Final = 5_000
MAX_EDGES: Final = 20_000
_SCOPES: Final = frozenset({"compile", "runtime", "provided", "test", "system", "import"})
_WORD: Final = re.compile(r"[A-Za-z0-9_.-]{1,64}")
_PROJECT_PATH: Final = re.compile(r":[A-Za-z0-9_.:-]{0,200}")
_CAUSES: Final = frozenset(
    {"ROOT", "REQUESTED", "SELECTED_BY_RULE", "FORCED", "CONFLICT_RESOLUTION", "COMPOSITE_BUILD", "REJECTION", "CONSTRAINT", "BY_ANCESTOR"}
)
_EXPRESSION: Final = re.compile(r"\$\{([^{}]+)\}")
_POM_ARTIFACT: Final = re.compile(rb"<artifactId>\s*([^<\s]+)")
_REALM: Final = "Populating class realm plugin>"
_MOJO_VALUE: Final = re.compile(r"\[DEBUG\]\s+\([fs]\) (\w+) = (.*)")


# offline, the tree of an artifact whose POM is not here ends at it: Maven warns, lists it without what it brings, and exits 0
_POM_ABSENT: Final = re.compile(r"The POM for \S+ is (?:missing|invalid)")


class ReportRefused(ValueError):
    """`reason` is a fixed code; the host has the sentence for it."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, order=True)
class NativeNode:
    """One selected component. `id` is `group:artifact:version`, with `|type|classifier` after it when it is not the plain JAR, or a
    project's path in this build."""

    id: str
    project: bool = False
    scope: str = ""  # Maven
    optional: bool = False
    causes: tuple[str, ...] = ()  # Gradle

    @property
    def coordinate(self) -> str:
        return self.id.partition("|")[0]

    @property
    def key(self) -> tuple[str, str]:
        group, artifact, _ = self.coordinate.split(":", 2)
        return group, artifact

    @property
    def version(self) -> str:
        return "" if self.project else self.coordinate.rsplit(":", 1)[1]

    @property
    def variant(self) -> tuple[str, str]:
        """Its type and classifier, both empty for the plain JAR."""
        kind, _, classifier = self.id.partition("|")[2].partition("|")
        return kind, classifier


@dataclass(frozen=True, order=True)
class NativeEdge:
    source: str
    target: str
    requested: str = ""  # Gradle: the version this edge asked for, or what it named when that was another module
    constraint: bool = False


@dataclass(frozen=True)
class NativeGraph:
    root: str
    nodes: tuple[NativeNode, ...]
    edges: tuple[NativeEdge, ...]

    def as_json(self) -> dict[str, Any]:
        return {
            "root": self.root,
            "nodes": [[n.id, n.project, n.scope, n.optional, list(n.causes)] for n in self.nodes],
            "edges": [[e.source, e.target, e.requested, e.constraint] for e in self.edges],
        }


def graph_from_json(value: Any) -> NativeGraph:
    """A stored projection, read back under the same grammar it was written with."""
    try:
        nodes = tuple(NativeNode(i, bool(p), s, bool(o), tuple(causes)) for i, p, s, o, causes in value["nodes"])
        edges = tuple(NativeEdge(a, b, r, bool(k)) for a, b, r, k in value["edges"])
        graph = NativeGraph(value["root"], nodes, edges)
        for node in nodes:
            _check_node(node)
        for edge in edges:
            if edge.requested and not _is_request(edge.requested):
                raise ReportRefused("malformed")
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ReportRefused("malformed") from error
    return _closed(graph)


def _is_request(text: str) -> bool:
    """`version`, or for another module `group:artifact` with or without its version."""
    parts = text.split(":")
    try:
        coordinate(*{1: ("g", "a", text), 2: (parts[0], parts[-1], "1")}.get(len(parts), parts))
    except CoordinateRejected, TypeError:
        return False
    return True


def _check_node(node: NativeNode) -> None:
    if node.project:
        if not _PROJECT_PATH.fullmatch(node.id):
            raise ReportRefused("malformed")
    else:
        try:
            coordinate(*node.coordinate.split(":", 2))
        except CoordinateRejected, TypeError:
            raise ReportRefused("malformed") from None
    if (
        (node.scope and node.scope not in _SCOPES)
        or not set(node.causes) <= _CAUSES
        or any(word and not _WORD.fullmatch(word) for word in node.variant)
    ):
        raise ReportRefused("malformed")


def _closed(graph: NativeGraph) -> NativeGraph:
    """Bounded, and every edge joins two listed nodes."""
    ids = {node.id for node in graph.nodes}
    if len(graph.nodes) > MAX_NODES or len(graph.edges) > MAX_EDGES:
        raise ReportRefused("report_too_large")
    if graph.root not in ids or any(edge.source not in ids or edge.target not in ids for edge in graph.edges):
        raise ReportRefused("malformed")
    return graph


def _load(data: bytes) -> Any:
    if len(data) > MAX_REPORT_BYTES:
        raise ReportRefused("report_too_large")
    try:
        return json.loads(data.decode("utf-8"))
    except ValueError, RecursionError:
        raise ReportRefused("malformed") from None


def maven_graph(data: bytes) -> NativeGraph:
    """`dependency:tree -DoutputType=json`, not verbose: each selected artifact once, below the dependency that brought it."""
    root = _load(data)
    nodes: list[NativeNode] = []
    edges: list[NativeEdge] = []
    top = ""
    waiting: list[tuple[str, Any]] = [("", root)]
    while waiting:
        parent, item = waiting.pop()
        try:
            identity = f"{item['groupId']}:{item['artifactId']}:{item['version']}"
            children = item.get("children") or []
            kind, classifier = "" if item.get("type") in (None, "", "jar") else item["type"], item.get("classifier") or ""
            if parent and (kind or classifier):
                identity += f"|{kind}|{classifier}"
            node = NativeNode(
                identity,
                scope=(item.get("scope") or "") if parent else "",
                optional=str(item.get("optional")).lower() == "true",
            )
            _check_node(node)
            waiting.extend((identity, child) for child in reversed(children))
        except KeyError, TypeError, AttributeError:
            raise ReportRefused("malformed") from None
        nodes.append(node)
        if parent:
            if not is_release(node.version):
                raise ReportRefused("snapshot")
            edges.append(NativeEdge(parent, identity))
        else:
            top = identity
        if len(nodes) > MAX_NODES:
            raise ReportRefused("report_too_large")
    return _closed(NativeGraph(top, tuple(nodes), tuple(edges)))


def gradle_graph(data: bytes) -> NativeGraph:
    """The host's own init script's report of one configuration's `ResolutionResult`."""
    report = _load(data)
    try:
        if report["unresolved"] or report["changing"]:
            raise ReportRefused("unresolved" if report["unresolved"] else "snapshot")
        nodes = tuple(NativeNode(n["id"], project=n["project"] is True, causes=tuple(sorted(set(n["causes"])))) for n in report["nodes"])
        edges = tuple(sorted({NativeEdge(e["from"], e["to"], _asked(e), e["constraint"] is True) for e in report["edges"]}))
        for node in nodes:
            _check_node(node)
            if not node.project and not is_release(node.version):
                raise ReportRefused("snapshot")
        for edge in edges:
            # a range or a moving name: the same request may select another version from a later listing
            version = edge.requested.rpartition(":")[2]
            if edge.requested and (not _is_request(edge.requested) or "+" in version or version.startswith("latest.")):
                raise ReportRefused("dynamic")
        root = report["root"]
        if not isinstance(root, str):
            raise ReportRefused("malformed")
    except KeyError, TypeError, AttributeError, CoordinateRejected:
        raise ReportRefused("malformed") from None
    return _closed(NativeGraph(root, tuple(sorted(nodes)), edges))


def _asked(edge: Mapping[str, Any]) -> str:
    """What an edge asked for: the version alone when it got the module it named, else the whole coordinate."""
    module, version, target = edge["module"], edge["requested"], edge["to"]
    if not module or target.startswith(":") or target.rpartition(":")[0] == module:
        return version
    return f"{module}:{version}" if version else module


def check_maven_log(text: str, *, realm: frozenset[str], output: str) -> None:
    """The tree is whole only if the plugin ran as the host asked: a project's own POM can filter it (`includes`, `scope`) or add code to
    the plugin's class path, and the report then looks complete. `--debug` prints both.
    A dependency's missing POM leaves its part of the tree out the same way."""
    loaded: set[str] = set()
    inside = False
    values: dict[str, str] = {}
    for line in text.splitlines():
        if _REALM in line:
            inside = "maven-dependency-plugin:" in line
        elif inside and "  Included: " in line:
            loaded.add(line.split("  Included: ", 1)[1].strip())
        elif inside and loaded:
            inside = False
        if (found := _MOJO_VALUE.fullmatch(line.rstrip())) is not None:
            values[found.group(1)] = found.group(2).strip()
    if _POM_ABSENT.search(text):
        raise ReportRefused("unresolved")
    if loaded != realm:
        raise ReportRefused("plugin_changed")
    expected = {"includes": "[]", "excludes": "[]", "verbose": "false", "skip": "false", "outputType": "json", "appendOutput": "false"}
    if any(values.get(name) != value for name, value in expected.items()) or "scope" in values:
        raise ReportRefused("filtered")
    if values.get("outputFile", "").replace("\\", "/") != output.replace("\\", "/"):
        raise ReportRefused("filtered")


def maven_project_risk(module_pom: str, files: Mapping[str, bytes], exists: Callable[[str], bool]) -> Callable[[NativeGraph], None]:
    """What of a module's own POM chain may come from the local repository instead of this workspace, or change under one name. Raises
    for the chain at once; the result judges a finished tree. `files` holds every POM of the workspace copy; `exists` says whether a path
    is on disk in the real workspace, or just above it as `../<name>`."""
    models: dict[str, PomModel] = {}
    unread: set[str] = set()
    for path, data in files.items():
        try:
            models[path] = project_pom(data)
        except PomRejected:  # another tool's fixture, perhaps: any artifact it names may be a module here
            unread.update(name.decode("utf-8", "replace") for name in _POM_ARTIFACT.findall(data))
    if module_pom not in models:
        raise ReportRefused("pom_unread")

    def key_of(model: PomModel) -> tuple[str, str]:
        return model.group or (model.parent.group if model.parent else ""), model.artifact

    here, own = {key_of(model) for model in models.values()}, key_of(models[module_pom])

    def of_workspace(key: tuple[str, str]) -> bool:
        return key in here or key[1] in unread

    chain, path = [models[module_pom]], module_pom
    while (parent := chain[-1].parent) is not None:
        beside = _parent_path(path, parent.relative_path)
        if beside is not None and beside not in files and (beside.startswith("../../") or exists(beside)):
            raise ReportRefused("parent_unread")  # the project's own Maven would read it; in the copy the repository's would stand in
        found = models.get(beside) if beside is not None else None
        # Maven takes the POM beside it only when all three match, and the repository's when they do not
        named = found is not None and (*key_of(found), found.version or (found.parent.version if found.parent else None))
        if (
            beside is not None
            and found is not None
            and named == (parent.group, parent.artifact, parent.version)
            and len(chain) <= len(models)
        ):
            chain.append(found)
            path = beside
            continue
        if of_workspace((parent.group, parent.artifact)):
            raise ReportRefused("workspace_module")
        if not is_release(parent.version) or "${" in parent.version:
            raise ReportRefused("snapshot")
        break
    properties = {name: value for model in reversed(chain) for name, value in model.properties}
    for model in chain:
        for managed in (*model.dependency_management, *(item for profile in model.profiles for item in profile.dependency_management)):
            if managed.scope != "import":
                continue
            version = _filled(managed.version or "", properties)
            if of_workspace((_filled(managed.group, properties), managed.artifact)):
                raise ReportRefused("workspace_module")
            if not version or "${" in version or not is_release(version):
                raise ReportRefused("snapshot")

    def judge(graph: NativeGraph) -> None:
        if any(node.id != graph.root and node.key != own and of_workspace(node.key) for node in graph.nodes):
            raise ReportRefused("workspace_module")

    return judge


def pom_sources(data: bytes) -> tuple[tuple[str, str], tuple[tuple[str, str, str], ...]]:
    """A POM's own group and artifact, and the parent and imported BOMs its model is made from, any profile's too. A part that needs a
    property of another POM still holds its `${`. Raises `PomRejected`."""
    model = project_pom(data)
    group = model.group or (model.parent.group if model.parent else "")
    version = model.version or (model.parent.version if model.parent else "")
    properties = {**dict(model.properties), "project.groupId": group, "project.version": version}
    if model.parent:
        properties |= {"project.parent.groupId": model.parent.group, "project.parent.version": model.parent.version}
    managed = (*model.dependency_management, *(item for profile in model.profiles for item in profile.dependency_management))
    sources = [(item.group, item.artifact, item.version or "${") for item in managed if item.scope == "import"]
    if model.parent:
        sources.append((model.parent.group, model.parent.artifact, model.parent.version))
    return (group, model.artifact), tuple((_filled(g, properties), _filled(a, properties), _filled(v, properties)) for g, a, v in sources)


def _filled(text: str, properties: Mapping[str, str]) -> str:
    for _ in range(8):
        text = _EXPRESSION.sub(lambda found: properties.get(found.group(1), found.group(0)), text)
    return text


def _parent_path(path: str, relative: str | None) -> str | None:
    """The path of the POM a `<relativePath>` names, from the workspace's root, or None when the project says to use the repository."""
    if relative == "":
        return None
    parts = path.split("/")[:-1]
    for part in (relative or "../pom.xml").replace("\\", "/").split("/"):
        if part == "..":
            if parts and parts[-1] != "..":
                parts.pop()
            else:
                parts.append(part)
        elif part not in ("", "."):
            parts.append(part)
    found = "/".join(parts)
    return found if found.endswith(".xml") else f"{found}/pom.xml".lstrip("/")
