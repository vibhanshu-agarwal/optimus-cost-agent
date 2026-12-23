"""Plan 12.18 Task 7: what a native Maven or Gradle report says, projected onto coordinates and edges only.

Pure: bytes in, a bounded projection out. A report that is filtered, malformed or rests on something that can change under the same name
is refused whole; a part of one is never kept."""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from html.entities import name2codepoint
from typing import Any, Final, Protocol

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from context_engine.maven_model import CoordinateRejected, Parent, PomModel, PomRejected, coordinate, is_release, project_pom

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
        if beside is not None and found is not None and _is_parent(found, parent) and len(chain) <= len(models):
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


def _is_parent(beside: PomModel, parent: Parent) -> bool:
    """Maven takes the POM beside it only when all three match, and the repository's when they do not."""
    group, version = (beside.parent.group, beside.parent.version) if beside.parent else (None, None)
    return (beside.group or group or "", beside.artifact, beside.version or version) == (parent.group, parent.artifact, parent.version)


_CHOSEN: Final = re.compile(r"[\[(]\s*[^\s,()\[\]]*\s*[,)\]]|(?:LATEST|RELEASE)$")


def names_a_list(data: bytes) -> bool:
    """Whether a settings file has a value that would choose a version from a list. Raises `ReportRefused`."""
    return any(_CHOSEN.match((element.text or "").strip()) for element in _xml(data).iter())


def pom_sources(data: bytes) -> tuple[tuple[str, str, str], ...]:
    """The imported BOMs a POM's model is made from, any profile's too, and last its parent. A part that needs a property of another POM
    still holds its `${`. Raises `PomRejected`, also for a dependency whose version is chosen from a list that can grow."""
    model = project_pom(data)
    parts = [model.dependencies, model.dependency_management]
    named = list(model.properties)
    for profile in model.profiles:
        named += profile.properties
        parts += [profile.dependencies, profile.dependency_management]
    asked = [item.version or "" for part in parts for item in part]
    # a property may be for a dependency of another POM
    if any(_CHOSEN.match(text.strip()) for text in (*asked, *(value for _, value in named))):
        raise PomRejected("version_from_a_list")
    group = model.group or (model.parent.group if model.parent else "")
    version = model.version or (model.parent.version if model.parent else "")
    properties = {**dict(model.properties), "project.groupId": group, "project.version": version}
    if model.parent:
        properties |= {"project.parent.groupId": model.parent.group, "project.parent.version": model.parent.version}
    managed = (*model.dependency_management, *(item for profile in model.profiles for item in profile.dependency_management))
    sources = [(item.group, item.artifact, item.version or "${") for item in managed if item.scope == "import"]
    if model.parent:
        sources.append((model.parent.group, model.parent.artifact, model.parent.version))
    return tuple((_filled(g, properties), _filled(a, properties), _filled(v, properties)) for g, a, v in sources)


def module_sources(module_pom: str, files: Mapping[str, bytes]) -> list[tuple[str, str, str]]:
    """The same for a module of the workspace with each parent beside it, those parents left out. Raises `PomRejected`."""
    sources: list[tuple[str, str, str]] = []
    path, seen = module_pom, set[str]()
    while path not in seen:
        seen.add(path)
        parent = project_pom(files[path]).parent
        sources += pom_sources(files[path])
        beside = _parent_path(path, parent.relative_path) if parent else None
        if parent is None or beside is None or beside not in files or not _is_parent(project_pom(files[beside]), parent):
            break
        sources.pop()
        path = beside
    return sources


def names_compiler(data: bytes) -> bool:
    """Whether a POM or a settings file names a compiler program, or a JDK to compile with. Raises `ReportRefused`."""
    return any(_chooses_jdk(element) for element in _xml(data).iter())


_BUILD_PATHS: Final = {
    "sourceDirectory",
    "scriptSourceDirectory",
    "testSourceDirectory",
    "directory",
    "outputDirectory",
    "testOutputDirectory",
}
_LIFECYCLE: Final = {"maven-compiler-plugin", "maven-resources-plugin"}  # what Maven itself runs up to `compile`
# Characters no POM can hold stand for the build's root, the module's folder, and a text that is no path.
_ROOT, _MODULE, _NO_PLACE = "\0", "\1", "\2"
_HOME: Final = "\3"  # before the person's home: the run has another
_DEFAULTS: Final = {
    "basedir": _MODULE,
    "project.basedir": _MODULE,
    "project.build.directory": f"{_MODULE}/target",
    "project.build.outputDirectory": "${project.build.directory}/classes",
    "project.build.testOutputDirectory": "${project.build.directory}/test-classes",
    "project.build.sourceDirectory": f"{_MODULE}/src/main/java",
    "project.build.testSourceDirectory": f"{_MODULE}/src/test/java",
    "project.build.finalName": "${project.artifactId}-${project.version}",
    "project.packaging": "jar",
    "maven.multiModuleProjectDirectory": _ROOT,
    "*": _NO_PLACE,  # in a delimiter of the resources plugin
}
# what a lifecycle plugin's setting of this name says is written, not read
_KINDS: Final = {
    "outputDirectory": "output",
    "generatedSourcesDirectory": "output",
    "generatedTestSourcesDirectory": "output",
}
_MAX_SPELLINGS: Final = 1_000
_MAX_PARENTS: Final = 32
_NO_PATH: Final = re.compile(r"(?:java|os|maven)\.(?:specification\.)?(?:version|name|arch)")
# no variable of this name reaches the tool, so Maven leaves it as it is and finds nothing there
_UNSET: Final = re.compile(r"\$\{env\.(?!SYSTEM|WINDIR|TE?MP|PATH|PROCESSOR|LC_|JAVA_HOME|HOME|USERPROFILE)", re.I)
# What the host's own command line, the JVM or the environment says, over or under a property of the same name
_SUPPLIED: Final = re.compile(
    r"maven\.(?:home|conf|repo\.local|build\.version)|settings\.security|output(?:Type|File)|classworlds\.conf|library\.jansi\.path|"
    r"java\.(?:home|io\.tmpdir|class\.path|library\.path|vendor(?:\..+)?)|user\..+|(?:file|path|line)\.(?:separator|encoding)|"
    r"sun\..+|env\..+|revision|sha1|changelist"  # the last three from the project's own .mvn/maven.config
)
_SHAPES: Final = {"dependencies", "dependencyManagement", "properties", "distributionManagement", "repositories"}
Released = Callable[[str, str, str], bytes | None]


class Copied(Protocol):
    def __call__(self, path: str, below: str | None = None, besides: tuple[str, ...] = ()) -> bool:
        """Whether the copy has what the workspace has at a path; with `below`, each file under it whose name ends so and is not one of
        `besides`."""


def reject_outside(
    pom: str,
    files: Mapping[str, bytes],
    released: Released,
    settings: Iterable[bytes] = (),
    *,
    compiles: bool,
    copied: Copied,
) -> None:
    """Refuses a module of which Maven itself would read or write a path outside the workspace copy: a system dependency, the file that
    switches a profile on, and for `compile` the folders of the build. Its parents count, from its own folder, and so do the properties
    of `settings`. What another plugin does with its settings is the project's own build code. Refuses too when `copied` says that the
    copy lacks what is there: for a profile or a system dependency, and for `compile` its sources, its resources and what the compiler is told of."""
    named = _with_parents(pom, files.get(pom), files, released)
    chain = [document for _, document in named]
    values = _values([*chain, *map(_xml, settings)])
    # looked at in full for the approval, so it may be read, but nothing may be written there
    reads = {**values, "java.home": {_ROOT, *values.get("java.home", ())}}
    depth = pom.count("/")
    for document in chain:
        for kind, text, several in _maven_paths(document, compiles=compiles):
            for one in _spelled(text, reads if kind in ("systemPath", "exists", "missing", "filter") else values):
                # an argument can hold a path, or several; one that starts with a drive leads there
                parts = [word for word in re.split(r"[\s=,;:\"']+", one) if word.strip("\\/")] if several else [one]
                if (several and re.search(r"(?:^|[\s=,;:\"'])[A-Za-z]:", one)) or any(_leaves(part, depth) for part in parts):
                    raise ReportRefused("outside_maven")
    own = pom.rpartition("/")[0]
    values["java.home"] = {_NO_PLACE}  # none of the workspace's

    def lies(one: str, folders: set[str]) -> set[str]:
        # the build's root is the module's folder or one above it
        above = {"/".join(own.split("/")[:length]) for length in range(own.count("/") + 2)} if one.startswith(_ROOT) else folders
        return set() if one.startswith(_NO_PLACE) else {posixpath.normpath(f"./{folder}/{one.lstrip(_ROOT + _MODULE)}") for folder in above}

    for source, document in named:
        beside = source if isinstance(source, str) else None
        for field in _file_fields(document, (lambda _: True) if compiles else _shows):
            switch = _tag(field) != "systemPath"  # it counts from the POM that has it
            for one in _spelled((field.text or "").strip(), values):
                if switch and beside is not None and _leaves(one, beside.count("/")):
                    raise ReportRefused("outside_maven")
                if not all(map(copied, lies(one, {own, beside.rpartition("/")[0]} if switch and beside is not None else {own}))):
                    raise ReportRefused("hidden_marker")
    if not compiles:
        return
    # which Maven leaves out by itself, unless it is told not to
    besides = () if any(_tag(element) == "addDefaultExcludes" for document in chain for element in document.iter()) else (".ds_store",)
    asked = [("source", "${project.build.sourceDirectory}", False), ("resource", "src/main/resources", False)]  # by default too
    for kind, text, several in (*asked, *(path for document in chain for path in _maven_paths(document, compiles=True))):
        if kind not in ("source", "resource", "filter", "configuration"):
            continue
        for one in _spelled(text, values):
            words = [word for word in re.split(r"[\s=,;:\"']+", one) if word.strip("\\/")] if several else [one]
            for path in {path for word in words for path in lies(word, {own})}:
                there = kind in ("source", "resource") or copied(path)  # an empty folder is as good as none
                if not there or not copied(path, "" if kind == "resource" else ".java", besides):
                    raise ReportRefused("hidden_marker")


def pom_note(data: bytes) -> tuple[str, bool, bool]:
    """The artifact of a POM's parent, whether the POM names a file as `paths_elsewhere` counts them, and whether a property, which a
    child can change, is part of such a path."""
    try:
        document = _xml(data)
    except ReportRefused:
        with suppress(UnicodeDecodeError):  # Maven knows more encodings than this reader
            text = data.decode("utf-8")
            if "project" not in text and "\0" not in text:
                return "", False, False  # plain text that is no POM: a server's error page, say
        raise
    named = [re.sub(r"\$\{(?:(?:project|pom)\.)?basedir\}", "", field.text or "") for field in _file_fields(document)]
    parent = document.find("{*}parent/{*}artifactId")
    return "" if parent is None else (parent.text or "").strip(), bool(named), any("${" in text for text in named)


def _brings(profile: Any) -> bool:
    """Whether a profile can change what its POM brings."""
    return not _SHAPES.isdisjoint(map(_tag, profile))


def _shows(profile: Any) -> bool:
    """The same, or what the tree plugin says of it."""
    return _brings(profile) or any(
        _tag(element) in ("extension", "extensions") or (element.text or "").strip() == "maven-dependency-plugin"
        for element in profile.iter()
    )


def _file_fields(document: Any, wanted: Callable[[Any], bool] = _brings) -> list[Any]:
    """Where a POM names a file that Maven looks at: a system dependency, or the switch of a `wanted` profile."""
    profiles = document.findall("{*}profiles/{*}profile")
    plugins = "{*}build/{*}plugins/{*}plugin/", "{*}build/{*}pluginManagement/{*}plugins/{*}plugin/"
    fields = [
        field
        for part in (document, *profiles)
        for place in ("", "{*}dependencyManagement/", *plugins)
        for field in part.findall(f"{place}{{*}}dependencies/{{*}}dependency/{{*}}systemPath")
    ]
    for profile in profiles:
        if wanted(profile):
            fields += [field for file in profile.findall("{*}activation/{*}file") for field in file if _tag(field) in ("exists", "missing")]
    if len(fields) > _MAX_SPELLINGS:
        raise ReportRefused("outside_maven")
    return fields


def paths_elsewhere(data: bytes, released: Released, known: Mapping[str, str], bound: Callable[[str], bool]) -> set[str]:
    """The paths outside the workspace copy that Maven looks at because the POM of a dependency, a BOM or a plugin says so. `known` holds
    the folders of this computer that a POM can name, and `bound` says whether a path is in a tool that is compared in full. Refuses a
    path that climbs out of the build's root, or whose text does not settle where it leads."""
    chain = [document for _, document in _with_parents(None, data, {}, released)]
    # a path that only a child's property leads out is one among several: refused, since `without_paths` would not see it
    return {path for document in chain for paths in _named_elsewhere(chain, document, known, bound).values() for path in paths}


def without_paths(data: bytes, released: Released, known: Mapping[str, str], bound: Callable[[str], bool], nowhere: str) -> bytes:
    """The same POM, byte for byte, but with `nowhere`, a path where nothing ever is, for each path of `paths_elsewhere` that it names
    itself. Refuses one where that would change anything else."""
    chain = [document for _, document in _with_parents(None, data, {}, released)]
    named = _named_elsewhere(chain, chain[0], known, bound)
    if not named:
        return data
    parts, rest = list[bytes](), 0
    for element, (start, end) in zip(chain[0].iter(), _spans(data), strict=True):
        if element in named:
            coding, width = next(
                ((one, 2) for one in ("utf-16-le", "utf-16-be") if data.startswith("<".encode(one), start)), ("latin-1", 1)
            )
            opening = re.match(rf"<{_tag(element)}\s*>", data[start:end].decode(coding))
            if len(element) or opening is None:  # a prefix or an attribute, say
                raise ReportRefused("outside_maven")
            parts += data[rest : start + opening.end() * width], _in_xml(nowhere).encode(coding)
            element.text, rest = nowhere, end
    new = b"".join([*parts, data[rest:]])
    if _all_of(_xml(new)) != _all_of(chain[0]):
        raise ReportRefused("outside_maven")
    return new


def _in_xml(text: str) -> str:
    return escape(text, quote=False).encode("ascii", "xmlcharrefreplace").decode()


def _all_of(document: Any) -> list[tuple[Any, ...]]:
    return [(element.tag, element.attrib, element.text, element.tail, len(element)) for element in document.iter()]


def _spans(data: bytes) -> list[tuple[int, int]]:
    """Where each element starts and where its end tag does, in document order."""
    spans: list[tuple[int, int]] = []
    inside: list[int] = []

    class Places:
        def start(self, _tag: str, _attributes: object) -> None:
            inside.append(len(spans))
            spans.append((parser.parser.CurrentByteIndex, 0))

        def end(self, _tag: str) -> None:
            place = inside.pop()
            spans[place] = spans[place][0], parser.parser.CurrentByteIndex

    parser = ElementTree.DefusedXMLParser(target=Places(), forbid_dtd=True)
    parser.feed(_HTML_NAME.sub(lambda found: b"x" * len(found[0]) if found[1] else found[0], data))  # of the same length
    parser.close()
    return spans


def _named_elsewhere(chain: list[Any], document: Any, known: Mapping[str, str], bound: Callable[[str], bool]) -> dict[Any, set[str]]:
    """The elements of one POM of a chain that name such a path, with every path each can stand for."""
    values = _values(chain)
    for name, folder in known.items():
        values.setdefault(name, set()).add(_HOME + folder if name in ("user.home", "env.HOME", "env.USERPROFILE") else folder)
    named: dict[Any, set[str]] = {}
    for field in _file_fields(document):
        paths, others = set[str](), False
        for one in _spelled((field.text or "").strip(), values):
            if one.startswith(_MODULE) or _UNSET.search(one):  # such a POM has no folder: Maven looks nowhere
                others = True
                continue
            one, at_home = one[1:].lstrip("\\/") if one.startswith(_ROOT) else one.replace(_HOME, ""), _HOME in one
            if re.match(r"[\\/]|[A-Za-z]:[\\/]", one) and not any(sign in one for sign in ("${", _ROOT, _MODULE, _NO_PLACE)):
                if not at_home and bound(one):  # a JDK that lies in the home is not in the run's
                    others = True
                else:
                    paths.add(one)
            elif _NO_PLACE in one or _leaves(one, 0):
                raise ReportRefused("outside_maven")
            else:
                others = True
        if paths and others:
            raise ReportRefused("outside_maven")
        if paths:
            named[field] = paths
    return named


def _with_parents(pom: str | None, data: bytes | None, files: Mapping[str, bytes], released: Released) -> list[tuple[object, Any]]:
    """A POM and its parents, wherever Maven may take each from, each with its path in the workspace or its name."""
    chain, seen = list[tuple[object, Any]](), set[object]()
    waiting: list[tuple[object, bytes | None]] = [(pom, data)]
    while waiting:
        source, data = waiting.pop()
        if data is None or source in seen:
            continue
        seen.add(source)
        if len(seen) > _MAX_PARENTS:
            raise ReportRefused("pom_unread")
        document = _xml(data)
        chain.append((source, document))
        for element in document:
            if _tag(element) == "parent":
                named = {_tag(item): (item.text or "").strip() for item in element}
                beside = _parent_path(source, named.get("relativePath")) if isinstance(source, str) else None
                if beside is not None:
                    waiting.append((beside, files.get(beside)))
                gav = (named.get("groupId", ""), named.get("artifactId", ""), named.get("version", ""))
                with suppress(CoordinateRejected):
                    waiting.append((gav, released(*gav)))
    return chain


def _values(documents: Iterable[Any]) -> dict[str, set[str]]:
    """Every value a property can have in these files, in any profile; Maven's own names among them."""
    values = {name: {text} for name, text in _DEFAULTS.items()}

    def add(name: str, element: Any) -> None:
        if not len(element):
            values.setdefault(name, set()).add((element.text or "").strip())

    for document in documents:
        for element in document:
            add(f"project.{_tag(element)}", element)
            if _tag(element) == "artifactId":
                add("project.name", element)  # when it has none
            if _tag(element) == "parent":
                for item in element:
                    add(f"project.parent.{_tag(item)}", item)
                    if _tag(item) in ("groupId", "version"):
                        add(f"project.{_tag(item)}", item)
        for element in document.iter():
            if _tag(element) in ("properties", "build"):
                for item in element:
                    add(_tag(item) if _tag(element) == "properties" else f"project.build.{_tag(item)}", item)
    for name in filter(_SUPPLIED.fullmatch, values):
        values[name].add("${")  # not settled here which one counts
    return values


def switches_on_a_file(data: bytes) -> bool:
    """Whether a settings file has a profile that a file switches on. Raises `ReportRefused`."""
    return any(True for _ in _maven_paths(_xml(data), compiles=False))


def _maven_paths(document: Any, *, compiles: bool) -> Iterator[tuple[str, str, bool]]:
    """The kind of each path Maven itself takes from a POM, its text, and whether the text may hold several among other words."""
    above = {child: element for element in document.iter() for child in element}
    for element in document.iter():
        tag, parent = _tag(element), above.get(element)
        holder = "" if parent is None else _tag(parent)
        if (
            tag == "systemPath"
            or (tag in ("exists", "missing") and holder == "file")
            or compiles
            and (
                (tag in _BUILD_PATHS and holder == "build")
                or (tag in ("directory", "targetPath") and holder in ("resource", "testResource"))
                or (tag == "filter" and holder == "filters")
            )
        ):
            yield holder if holder in ("resource", "testResource") and tag == "directory" else tag, (element.text or "").strip(), False
        elif compiles and tag == "plugin" and any(_tag(i) == "artifactId" and (i.text or "").strip() in _LIFECYCLE for i in element):
            for item in element.iter():
                if _tag(item) == "configuration":
                    yield from ((_KINDS.get(_tag(value), "configuration"), value.text or "", True) for value in item.iter())


def _spelled(text: str, values: Mapping[str, set[str]]) -> Iterator[str]:
    """Every text that one with properties can stand for. A property nobody sets stays in it, as Maven leaves it."""
    waiting, seen = [text], set[str]()
    while waiting:
        text = waiting.pop()
        if text in seen:
            continue
        seen.add(text)
        named = (found for found in _EXPRESSION.finditer(text) if found.group(1) in values or _NO_PATH.fullmatch(found.group(1)))
        found = next(named, None)
        if found is None:
            yield text
            continue
        if len(seen) > _MAX_SPELLINGS or len(text) > 10_000:  # one that names itself has no end
            raise ReportRefused("outside_maven")
        said = values.get(found.group(1), set()) | ({_NO_PLACE} if _NO_PATH.fullmatch(found.group(1)) else set())
        waiting += [text[: found.start()] + value + text[found.end() :] for value in said]


def _leaves(text: str, depth: int) -> bool:
    """Whether a path from a folder that lies `depth` below the workspace leads out of it, or its text does not settle where it leads. A
    file of further arguments counts as one: what it says is not looked at."""
    if text.startswith((_ROOT, _MODULE)):
        depth = 0 if text.startswith(_ROOT) else depth  # the build's root lies no deeper than the module
        text = text[1:].lstrip("\\/")
    if any(sign in text for sign in ("${", _ROOT, _MODULE)) or re.match(r"[\\/~]|[A-Za-z]:|file:|@[^@*]|(?:Flags|VMOptionsFile)$", text):
        return True
    for part in re.split(r"[\\/]", text):
        depth += -1 if part == ".." else part not in ("", ".")
        if depth < 0:
            return True
    return False


def compiler_risk(
    root_pom: str,
    files: Mapping[str, bytes],
    released: Released,
    exists: Callable[[str], bool],
    settings: Iterable[bytes] = (),
    *,
    copied: Copied,
) -> dict[str, bytes]:
    """Refuses a reactor of which any POM names a compiler of its own, a parent from the local repository included: `released` reads one.
    Returns those parents. `exists` is `maven_project_risk`'s."""
    outside: dict[str, bytes] = {}
    paths, parents, seen, built = [root_pom], list[tuple[str, str, str]](), set[object](), {root_pom}
    while paths or parents:
        source = paths.pop() if paths else parents.pop()
        if source in seen:
            continue
        seen.add(source)
        data = files.get(source) if isinstance(source, str) else released(*source)
        if data is None:  # Maven stops there itself
            continue
        if names_compiler(data):
            raise ReportRefused("other_jdk")
        if not isinstance(source, str):
            outside[":".join(source)] = data
            if len(outside) > _MAX_PARENTS:
                raise ReportRefused("pom_unread")
        document = _xml(data)
        beside = []
        for element in document:
            if _tag(element) == "parent":
                named = {_tag(item): (item.text or "").strip() for item in element}
                beside.append(named.get("relativePath"))
                parents.append((named.get("groupId", ""), named.get("artifactId", ""), named.get("version", "")))
        if isinstance(source, str):
            modules = [_parent_path(source, (element.text or "").strip()) for element in document.iter() if _tag(element) == "module"]
            built.update(path for path in modules if path is not None)
            for path in (*(_parent_path(source, relative) for relative in beside), *modules):
                if path is None:
                    continue
                if "${" in path or path.rpartition("/")[2] != "pom.xml":  # no other name is kept to be read here
                    raise ReportRefused("pom_unread")
                if path not in files and (path.startswith("../../") or exists(path)):
                    raise ReportRefused("parent_unread")  # Maven itself would read it; the copy does not hold it
                paths.append(path)
    for module in built:
        reject_outside(module, files, released, settings, compiles=True, copied=copied)
    return outside


# a name of HTML's for a character; what only looks like one is matched whole, and left
_HTML_NAME: Final = re.compile(rb"<!--.*?-->|<!\[CDATA\[.*?\]\]>|<\?.*?\?>|&(?!(?:lt|gt|amp|quot|apos);)([A-Za-z0-9]+);", re.S)


def _xml(data: bytes) -> Any:
    def character(found: re.Match[bytes]) -> bytes:  # Maven reads HTML's names too, and old POMs have them
        code = name2codepoint.get(found[1].decode()) if found[1] else None
        return found[0] if code is None else b"&#%d;" % code

    try:
        return ElementTree.fromstring(_HTML_NAME.sub(character, data), forbid_dtd=True)
    except ElementTree.ParseError, DefusedXmlException, ValueError, LookupError:
        raise ReportRefused("pom_unread") from None


def _tag(element: Any) -> str:
    return str(element.tag).rpartition("}")[2]


def _chooses_jdk(element: Any) -> bool:
    tag = _tag(element)
    if tag == "plugin":
        name = next(((item.text or "").strip() for item in element if _tag(item) == "artifactId"), "")
        return name == "maven-toolchains-plugin" or (
            name == "maven-compiler-plugin" and any(_tag(item) == "executable" for item in element.iter())
        )
    return tag in ("jdkToolchain", "maven.compiler.executable") or tag.lower().endswith("jdkhome")  # the last is Kotlin's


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
