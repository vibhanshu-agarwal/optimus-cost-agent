"""Hardened Maven POM projection and the positive coordinate grammar (Plan 12.17 Task 1; control M1).

The host, the Gateway and the Task 1 crawl share this one projection, so a POM means the same thing at every boundary. It
imports only the standard library and `defusedxml`. It accepts UTF-8 XML in the Maven 4.0.0 namespace (or none), refuses
DTDs, entities and external references, and bounds size and counts. It projects only what the static dependency estimate
reads: identity, parent, properties, dependency management, dependencies, modules, profiles and whether repositories are
declared. Raw values keep their `${...}` expressions; `dependency.py` interpolates them and then applies the grammar.
Anything outside the subset is a `PomRejected` with a stable reason code, never a partial model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

MAX_POM_BYTES = 1024 * 1024
MAX_TEXT_CHARS = 4096
MAX_ENTRIES = 4096  # per list: properties, dependencies, managed dependencies, modules, profiles, exclusions
MAX_XML_DEPTH = 64
POM_NAMESPACE = "http://maven.apache.org/POM/4.0.0"

# The positive grammar (plan, Disclosure): dot-delimited group of identifier components; artifact and version share a token form.
_GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_TIMESTAMPED = re.compile(r"-[0-9]{8}\.[0-9]{6}-[0-9]+\Z")
MAX_GROUP_BYTES, MAX_ARTIFACT_BYTES, MAX_VERSION_BYTES, MAX_COORDINATE_BYTES = 120, 64, 48, 200
# A raw identity field may still hold `${...}` expressions; it may not hold whitespace, controls, paths or ranges.
_RAW_IDENTITY = re.compile(r"[A-Za-z0-9._${}-]+")
_RAW_VERSION = re.compile(r"[A-Za-z0-9._${}\[\](), +-]+")  # ranges (spaced too) survive projection; the walker stops on them
_ASCII_ENCODINGS = (b"utf-8", b"utf8", b"iso-8859-1", b"latin1", b"latin-1", b"us-ascii", b"ascii")
_DECLARATION = re.compile(rb"\A<\?xml\s[^>]*?\?>")
_ENCODING = re.compile(rb"""encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")


class PomRejected(ValueError):
    """The bytes are outside the supported POM subset. `reason` is a stable code for evidence."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


class CoordinateRejected(ValueError):
    """A final identity fails the positive grammar; it must never reach egress."""


@dataclass(frozen=True, order=True)
class Coordinate:
    """An exact, grammar-checked Maven identity. Construct it only through `coordinate()`."""

    group: str
    artifact: str
    version: str

    def __str__(self) -> str:
        return f"{self.group}:{self.artifact}:{self.version}"

    @property
    def key(self) -> tuple[str, str]:
        return (self.group, self.artifact)


def check_group(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > MAX_GROUP_BYTES or not _GROUP.fullmatch(value):
        raise CoordinateRejected("group outside the coordinate grammar")
    return value


def check_artifact(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > MAX_ARTIFACT_BYTES or not _TOKEN.fullmatch(value) or ".." in value:
        raise CoordinateRejected("artifact outside the coordinate grammar")
    return value


def check_version(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > MAX_VERSION_BYTES or not _TOKEN.fullmatch(value):
        raise CoordinateRejected("version outside the coordinate grammar")
    if ".." in value:
        raise CoordinateRejected("version outside the coordinate grammar")
    return value


def is_release(version: str) -> bool:
    """Whether a version names one fixed published artifact: not a snapshot (plain or timestamped) and not a moving name."""
    upper = version.upper()
    return not upper.endswith("SNAPSHOT") and upper not in ("LATEST", "RELEASE") and not _TIMESTAMPED.search(version)


def coordinate(group: str, artifact: str, version: str) -> Coordinate:
    """The only constructor of an egress-eligible identity: each part and the whole are checked."""
    result = Coordinate(check_group(group), check_artifact(artifact), check_version(version))
    if len(str(result)) > MAX_COORDINATE_BYTES:
        raise CoordinateRejected("coordinate outside the coordinate grammar")
    return result


def parse_coordinate(text: str) -> Coordinate:
    """`group:artifact:version`, exactly three parts."""
    parts = text.split(":") if isinstance(text, str) else []
    if len(parts) != 3:
        raise CoordinateRejected("coordinate must be group:artifact:version")
    return coordinate(*parts)


@dataclass(frozen=True)
class Exclusion:
    group: str  # may be "*"
    artifact: str  # may be "*"

    def matches(self, key: tuple[str, str]) -> bool:
        return self.group in ("*", key[0]) and self.artifact in ("*", key[1])


@dataclass(frozen=True)
class Dependency:
    """One `<dependency>` as declared: raw strings, interpolated later."""

    group: str
    artifact: str
    version: str | None
    type: str
    classifier: str | None
    scope: str | None
    optional: str | None
    exclusions: tuple[Exclusion, ...]
    has_system_path: bool

    @property
    def management_key(self) -> tuple[str, str, str, str]:
        return (self.group, self.artifact, self.type, self.classifier or "")


@dataclass(frozen=True)
class Parent:
    group: str
    artifact: str
    version: str
    relative_path: str | None  # None when absent; "" when explicitly empty


@dataclass(frozen=True)
class Profile:
    id: str
    activation: str  # "none", "default" (activeByDefault) or "conditional" (jdk, os, property, file, packaging)
    properties: tuple[tuple[str, str], ...]
    dependency_management: tuple[Dependency, ...]
    dependencies: tuple[Dependency, ...]
    modules: tuple[str, ...]
    declares_repositories: bool = False  # the profile's own <repositories>; pluginRepositories resolve plugins only


@dataclass(frozen=True)
class PomModel:
    group: str | None
    artifact: str
    version: str | None
    packaging: str
    parent: Parent | None
    properties: tuple[tuple[str, str], ...]
    dependency_management: tuple[Dependency, ...]
    dependencies: tuple[Dependency, ...]
    modules: tuple[str, ...]
    profiles: tuple[Profile, ...]
    declares_repositories: bool  # top-level <repositories>; pluginRepositories resolve plugins, never project dependencies
    relocated: bool  # distributionManagement/relocation: the artifact moved, so it is no complete leaf
    description: str | None = None  # untrusted prose; only the release-note reader matches it (Plan 12.18 Task 8)
    description_unusable: bool = False  # there is one, but it cannot be read as plain text: never the same as none


def _decode_check(data: bytes) -> bytes:
    if not isinstance(data, bytes):
        raise PomRejected("not_bytes")
    if len(data) > MAX_POM_BYTES:
        raise PomRejected("too_large", f"{len(data)} bytes")
    body = data.removeprefix(b"\xef\xbb\xbf")
    declaration = _DECLARATION.match(body)
    if declaration:
        encoding = _ENCODING.search(declaration.group(0))
        declared = encoding.group(1).lower() if encoding else b"utf-8"
        # Another declared single-byte encoding is admitted only when every byte is ASCII, so the decoding cannot differ.
        if declared not in _ASCII_ENCODINGS or (declared not in (b"utf-8", b"utf8") and not body.isascii()):
            raise PomRejected("unsupported_encoding", declared.decode("ascii", "replace"))
    try:
        body.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise PomRejected("unsupported_encoding", "not valid UTF-8") from None
    return body


def _local(tag: object, namespace: str) -> str:
    if not isinstance(tag, str):  # comments and processing instructions
        return ""
    if tag.startswith("{"):
        uri, _, name = tag[1:].partition("}")
        if uri != namespace:
            raise PomRejected("unsupported_namespace", uri)
        return name
    if namespace:
        raise PomRejected("unsupported_namespace", "mixed namespaces")
    return tag


class _Reader:
    def __init__(self, namespace: str) -> None:
        self.namespace = namespace

    def children(self, element: object) -> list[tuple[str, object]]:
        found = [(self._name(child), child) for child in element]  # type: ignore[attr-defined]
        found = [(name, child) for name, child in found if name]
        if len(found) > MAX_ENTRIES:
            raise PomRejected("too_many_entries")
        return found

    def _name(self, element: object) -> str:
        return _local(getattr(element, "tag", None), self.namespace)

    def single(self, element: object, name: str) -> object | None:
        matches = [child for found, child in self.children(element) if found == name]
        if len(matches) > 1:
            raise PomRejected("duplicate_element", name)
        return matches[0] if matches else None

    def text(self, element: object, name: str) -> str | None:
        child = self.single(element, name)
        if child is None:
            return None
        if self.children(child):
            raise PomRejected("unexpected_structure", name)
        value = (getattr(child, "text", None) or "").strip()
        if len(value) > MAX_TEXT_CHARS or any(ord(ch) < 32 and ch not in "\t\n\r" for ch in value):
            raise PomRejected("invalid_text", name)
        return value

    def identity(self, element: object, name: str, *, required: bool) -> str | None:
        value = self.text(element, name)
        if value is None or value == "":
            if required:
                raise PomRejected("missing_identity", name)
            return None
        if not (_RAW_VERSION if name == "version" else _RAW_IDENTITY).fullmatch(value):
            raise PomRejected("invalid_identity", name)
        return value

    def items(self, element: object, container: str, item: str) -> list[object]:
        holder = self.single(element, container)
        if holder is None:
            return []
        entries = self.children(holder)
        if any(name != item for name, _ in entries):
            raise PomRejected("unexpected_structure", container)
        return [child for _, child in entries]


def _exclusion(reader: _Reader, element: object) -> Exclusion:
    group = reader.text(element, "groupId")
    artifact = reader.text(element, "artifactId")
    for value in (group, artifact):
        if not value or not (value == "*" or _RAW_IDENTITY.fullmatch(value)):
            raise PomRejected("invalid_identity", "exclusion")
    return Exclusion(group, artifact)  # type: ignore[arg-type]


def _dependency(reader: _Reader, element: object) -> Dependency:
    return Dependency(
        group=reader.identity(element, "groupId", required=True),  # type: ignore[arg-type]
        artifact=reader.identity(element, "artifactId", required=True),  # type: ignore[arg-type]
        version=reader.identity(element, "version", required=False),
        type=reader.identity(element, "type", required=False) or "jar",
        classifier=reader.identity(element, "classifier", required=False),
        scope=reader.identity(element, "scope", required=False),
        optional=reader.identity(element, "optional", required=False),
        exclusions=tuple(_exclusion(reader, item) for item in reader.items(element, "exclusions", "exclusion")),
        has_system_path=reader.single(element, "systemPath") is not None,
    )


def _dependencies(reader: _Reader, element: object) -> tuple[Dependency, ...]:
    return tuple(_dependency(reader, item) for item in reader.items(element, "dependencies", "dependency"))


def _managed(reader: _Reader, element: object) -> tuple[Dependency, ...]:
    holder = reader.single(element, "dependencyManagement")
    return _dependencies(reader, holder) if holder is not None else ()


def _properties(reader: _Reader, element: object) -> tuple[tuple[str, str], ...]:
    holder = reader.single(element, "properties")
    if holder is None:
        return ()
    found: dict[str, str] = {}
    for name, child in reader.children(holder):
        if reader.children(child):
            raise PomRejected("unexpected_structure", "properties")
        value = (getattr(child, "text", None) or "").strip()
        if len(value) > MAX_TEXT_CHARS:
            raise PomRejected("invalid_text", "properties")
        found.pop(name, None)  # Maven keeps the last declaration of a repeated property
        found[name] = value
    return tuple(found.items())


def _modules(reader: _Reader, element: object) -> tuple[str, ...]:
    modules = []
    for item in reader.items(element, "modules", "module"):
        value = (getattr(item, "text", None) or "").strip()
        if not value or len(value) > MAX_TEXT_CHARS:
            raise PomRejected("invalid_text", "module")
        modules.append(value)
    return tuple(modules)


def _profile(reader: _Reader, element: object) -> Profile:
    activation = reader.single(element, "activation")
    kind = "none"
    if activation is not None:
        names = {name for name, _ in reader.children(activation)}
        if names - {"activeByDefault"}:
            kind = "conditional"
        elif reader.text(activation, "activeByDefault") == "true":
            kind = "default"
    return Profile(
        id=reader.text(element, "id") or "",
        activation=kind,
        properties=_properties(reader, element),
        dependency_management=_managed(reader, element),
        dependencies=_dependencies(reader, element),
        modules=_modules(reader, element),
        declares_repositories=reader.single(element, "repositories") is not None,
    )


def project_pom(data: bytes) -> PomModel:
    """Project POM bytes onto the static subset, or raise `PomRejected`."""
    body = _decode_check(data)
    try:
        root = ElementTree.fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as error:
        raise PomRejected("forbidden_xml", type(error).__name__) from None
    except ElementTree.ParseError:
        raise PomRejected("malformed_xml") from None
    _check_depth(root)
    namespace = POM_NAMESPACE if root.tag.startswith("{") else ""
    if _local(root.tag, namespace) != "project":
        raise PomRejected("not_a_project")
    reader = _Reader(namespace)
    model_version = reader.text(root, "modelVersion")
    if model_version not in (None, "4.0.0"):
        raise PomRejected("unsupported_model_version", model_version or "")
    parent_element = reader.single(root, "parent")
    parent = None
    if parent_element is not None:
        parent = Parent(
            group=reader.identity(parent_element, "groupId", required=True),  # type: ignore[arg-type]
            artifact=reader.identity(parent_element, "artifactId", required=True),  # type: ignore[arg-type]
            version=reader.identity(parent_element, "version", required=True),  # type: ignore[arg-type]
            relative_path=reader.text(parent_element, "relativePath"),
        )
    repositories = reader.single(root, "repositories") is not None
    description, unusable = _description(reader, root)
    return PomModel(
        group=reader.identity(root, "groupId", required=False),
        artifact=reader.identity(root, "artifactId", required=True),  # type: ignore[arg-type]
        version=reader.identity(root, "version", required=False),
        packaging=reader.identity(root, "packaging", required=False) or "jar",
        parent=parent,
        properties=_properties(reader, root),
        dependency_management=_managed(reader, root),
        dependencies=_dependencies(reader, root),
        modules=_modules(reader, root),
        profiles=tuple(_profile(reader, item) for item in reader.items(root, "profiles", "profile")),
        declares_repositories=repositories,
        relocated=_relocated(reader, root),
        description=description,
        description_unusable=unusable,
    )


def _description(reader: _Reader, root: object) -> tuple[str | None, bool]:
    """The one plain `<description>`, and whether there is one that cannot be read: it never rejects a POM that otherwise reads."""
    found = [child for name, child in reader.children(root) if name == "description"]
    if not found:
        return None, False
    value = (getattr(found[0], "text", None) or "").strip()
    if len(found) > 1 or len(found[0]) or len(value) > MAX_TEXT_CHARS:  # type: ignore[arg-type]
        return None, True
    return value or None, False


def _relocated(reader: _Reader, root: object) -> bool:
    distribution = reader.single(root, "distributionManagement")
    return distribution is not None and reader.single(distribution, "relocation") is not None


def _check_depth(root: object) -> None:
    pending = [(root, 1)]
    while pending:
        element, depth = pending.pop()
        if depth > MAX_XML_DEPTH:
            raise PomRejected("too_deep")
        pending.extend((child, depth + 1) for child in element)  # type: ignore[attr-defined]
