"""Plan 12.18 Task 7: what a native Maven or Gradle report says, projected onto coordinates and edges only.

Pure: bytes in, a bounded projection out. A report that is filtered, malformed or rests on something that can change under the same name
is refused whole; a part of one is never kept."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Final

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
_BELOW: Final = {  # the module's folder, and those Maven derives from it
    "basedir": ".",
    "project.basedir": ".",
    "project.build.directory": "target",
    "project.build.outputDirectory": "target/classes",
    "project.build.testOutputDirectory": "target/test-classes",
}
_BOUND: Final = {"java.home", "maven.multiModuleProjectDirectory"}
_MAX_SPELLINGS: Final = 1_000
_NO_PATH: Final = re.compile(
    r"project\.(?:groupId|artifactId|version|name|packaging)|(?:java|os|maven)\.(?:specification\.)?(?:version|name|arch)"
)


def reject_outside(pom: str, files: Mapping[str, bytes], released: Callable[[str, str, str], bytes | None], *, compiles: bool) -> None:
    """Refuses a module of which Maven itself would read or write a path outside the workspace copy: a system dependency, the file that
    switches a profile on, and for `compile` the folders of the build. Its parents count, from its own folder. What another plugin does
    with its settings is the project's own build code."""
    chain, values = [], dict[str, set[str]]()
    waiting, seen = [(pom, files.get(pom))], set[object]()
    while waiting:
        source, data = waiting.pop()
        if data is None or source in seen:
            continue
        seen.add(source)
        document = _xml(data)
        chain.append(document)
        for element in document.iter():
            if _tag(element) == "properties":
                for item in element:
                    values.setdefault(_tag(item), set()).add((item.text or "").strip())
            if _tag(element) == "parent":
                named = {_tag(item): (item.text or "").strip() for item in element}
                beside = _parent_path(source, named.get("relativePath")) if isinstance(source, str) else None
                if beside is not None:
                    waiting.append((beside, files.get(beside)))
                gav = (named.get("groupId", ""), named.get("artifactId", ""), named.get("version", ""))
                with suppress(CoordinateRejected):
                    waiting.append((gav, released(*gav)))  # type: ignore[arg-type]
    depth = pom.count("/")
    if any(_leaves(text, depth, values) for document in chain for text in _maven_paths(document, compiles=compiles)):
        raise ReportRefused("outside_maven")


def switches_on_a_file(data: bytes) -> bool:
    """Whether a settings file has a profile that a file switches on. Raises `ReportRefused`."""
    return any(True for _ in _maven_paths(_xml(data), compiles=False))


def _maven_paths(document: Any, *, compiles: bool) -> Iterator[str]:
    above = {child: element for element in document.iter() for child in element}
    for element in document.iter():
        tag, parent = _tag(element), above.get(element)
        holder = "" if parent is None else _tag(parent)
        text = (element.text or "").strip()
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
            yield text
        elif compiles and tag == "plugin" and any(_tag(i) == "artifactId" and (i.text or "").strip() in _LIFECYCLE for i in element):
            for item in element.iter():
                if _tag(item) == "configuration":
                    # an argument can hold a path, or several
                    yield from (word for value in item.iter() for word in re.split(r"[\s=,;:]+", value.text or "") if word.strip("\\/"))


def _leaves(text: str, depth: int, values: Mapping[str, set[str]]) -> bool:
    """Whether a path from a folder that lies `depth` below the workspace leads out of it, or its text does not settle where it leads.
    A property can have a value in each profile: every one counts."""
    waiting, seen = [(text, depth)], set[tuple[str, int]]()
    while waiting:
        text, depth = one = waiting.pop()
        if one in seen:
            continue
        seen.add(one)
        found = _EXPRESSION.search(text)
        if found is None:
            if re.match(r"[\\/~]|[A-Za-z]:|file:", text):
                return True
            for part in re.split(r"[\\/]", text):
                depth += -1 if part == ".." else part not in ("", ".")
                if depth < 0:
                    return True
            continue
        name, before, after = found.group(1), text[: found.start()], text[found.end() :]
        if name in _BOUND and not before:  # looked at in full for the approval; the build's root lies no deeper than the module
            waiting.append((after.lstrip("\\/"), 0))
        elif name in _BELOW and not before:
            waiting.append((_BELOW[name] + after, depth))
        elif _NO_PATH.fullmatch(name):
            waiting.append((f"{before}x{after}", depth))
        elif name in values and len(seen) < _MAX_SPELLINGS:
            waiting += [(before + value + after, depth) for value in values[name]]
        else:
            return True
    return False


def compiler_risk(
    root_pom: str, files: Mapping[str, bytes], released: Callable[[str, str, str], bytes | None], exists: Callable[[str], bool]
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
        reject_outside(module, files, released, compiles=True)
    return outside


def _xml(data: bytes) -> Any:
    try:
        return ElementTree.fromstring(data, forbid_dtd=True)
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
