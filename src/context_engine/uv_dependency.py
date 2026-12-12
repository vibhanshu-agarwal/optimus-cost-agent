"""uv projects: a bounded, offline projection of a universal ``uv.lock`` for one workspace member and target (Plan 12.18
Task 3).

Never runs uv and never resolves: the lock's chosen versions are followed from the selected member for an explicit marker
environment, its selected extras and dependency groups. Marker and version semantics are ``packaging``'s. Anything the
lock alone cannot decide stays on a visible frontier: an unknown target, a fork the target does not pick, a name with two
sources, an unsupported source, or a lock that no longer matches the project (stale). Only a package whose source is public
PyPI is marked public; workspace members and other indexes never are.
"""

from __future__ import annotations

import re
import tomllib
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Literal
from urllib.parse import unquote

from packaging.markers import InvalidMarker, Marker, UndefinedComparison, UndefinedEnvironmentName, default_environment
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version

from context_engine.dependency_evidence import OperationResult, failed

MAX_LOCK_BYTES = 8 * 1024 * 1024
MAX_PYPROJECT_BYTES = 1024 * 1024
MAX_PACKAGES = 20_000
MAX_EDGES = 200_000

PUBLIC_PYPI = "https://pypi.org/simple"
UV_LABEL = "uv: the lock's versions for the stated target; not checked against an installed environment"
_LOCAL_SOURCES = frozenset({"editable", "virtual", "directory"})
_OTHER_SOURCES = frozenset({"registry", "git", "url", "path"})
_HOST = re.compile(r"https?://(?:[^/@?#]*@)?([^/:?#@]+)")  # never the userinfo: a label is printed (Fable m5)
_EXTRA_CLAUSE = re.compile(r"""(?:^|\s+and\s+)extra\s*==\s*['"]([^'"]+)['"]\s*$""")

_CONSTRAINTS = {  # the project's word -> the lock manifest's
    "override-dependencies": "overrides",
    "constraint-dependencies": "constraints",
    "build-constraint-dependencies": "build-constraints",
}
_LOCAL_REFERENCES = ("directory", "path", "editable", "virtual")  # a lock requirement's own words for a local reference
_REVISION = re.compile(r"[?&](?:rev|tag|branch)=([^&#]+)")
_SUBDIRECTORY = re.compile(r"[?&#]subdirectory=([^&#]+)")
_ANY, _WORKSPACE = "any", "workspace"  # sources whose reference is not compared: any one, or any local one

Environment = Mapping[str, str]


def _canon(name: str) -> str:
    return str(canonicalize_name(name))


class UvRejected(ValueError):
    """The input is outside the supported, bounded shape, or the request cannot be answered from it. ``reason`` is a
    stable code, never a value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def target_environment(*, python: str, platform: str, machine: str = "x86_64", implementation: str = "cpython") -> dict[str, str]:
    """A complete marker environment for an explicit target: a full Python version and a ``sys_platform``."""
    version = Version(python)
    system = {"linux": "Linux", "win32": "Windows", "darwin": "Darwin"}.get(platform, platform)
    environment = {str(key): str(value) for key, value in default_environment().items()}
    environment.update(
        python_version=f"{version.major}.{version.minor}",
        python_full_version=str(version),
        implementation_version=str(version),
        sys_platform=platform,
        platform_system=system,
        os_name="nt" if platform == "win32" else "posix",
        platform_machine=machine,
        implementation_name=implementation,
        platform_python_implementation={"cpython": "CPython", "pypy": "PyPy"}.get(implementation, implementation),
        platform_release="",
        platform_version="",
    )
    return environment


# --- pyproject ------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class UvProject:
    name: str
    requires_python: SpecifierSet | None
    dependencies: tuple[Requirement, ...]
    optional: Mapping[str, tuple[Requirement, ...]]
    groups: Mapping[str, tuple[Requirement, ...]]
    workspace_members: tuple[str, ...]
    # normalized name -> where `[tool.uv.sources]` takes it from, spelled as the lock's reference
    sources: Mapping[str, str] = field(default_factory=dict)
    # uv's override, constraint and build-constraint requirements, by the lock manifest's word; uv reads the workspace root's only
    constraints: Mapping[str, tuple[Requirement, ...]] = field(default_factory=dict)

    @property
    def local_names(self) -> frozenset[str]:
        """Names this project says are not plain index names: its own, each uv source, and each requirement with a direct
        reference (``name @ file:///...``), wherever it is declared (Codex CP1 blocker 2)."""
        declared = (self.dependencies, *self.optional.values(), *self.groups.values(), *self.constraints.values())
        references = {_canon(item.name) for items in declared for item in items if item.url}
        return frozenset({self.name, *self.sources, *references} - {""})

    @property
    def extras(self) -> tuple[str, ...]:
        return tuple(sorted(self.optional))


def _toml(data: bytes, limit: int, prefix: str) -> dict[str, Any]:
    if len(data) > limit:
        raise UvRejected(f"{prefix}_too_large")
    try:
        return tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise UvRejected(f"{prefix}_malformed") from error


def _requirements(values: object) -> tuple[Requirement, ...]:
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise UvRejected("pyproject_malformed")
    try:
        return tuple(Requirement(value) for value in values)
    except InvalidRequirement as error:
        raise UvRejected("pyproject_malformed") from error


def _groups(raw: object) -> dict[str, tuple[Requirement, ...]]:
    """PEP 735 groups with ``include-group`` expanded; a cycle or an unknown include is malformed."""
    if not isinstance(raw, dict):
        raise UvRejected("pyproject_malformed")
    groups = {_canon(name): value for name, value in raw.items() if isinstance(name, str)}
    if len(groups) != len(raw):
        raise UvRejected("pyproject_malformed")
    resolved: dict[str, tuple[Requirement, ...]] = {}

    def expand(name: str, seen: tuple[str, ...]) -> tuple[Requirement, ...]:
        if name in seen or name not in groups or not isinstance(groups[name], list):
            raise UvRejected("pyproject_malformed")
        if name not in resolved:
            out: list[Requirement] = []
            for item in groups[name]:
                if isinstance(item, dict) and set(item) == {"include-group"} and isinstance(item["include-group"], str):
                    out += expand(_canon(item["include-group"]), (*seen, name))
                else:
                    out += _requirements([item])
            resolved[name] = tuple(out)
        return resolved[name]

    return {name: expand(name, ()) for name in groups}


def parse_pyproject(data: bytes, *, names_only: bool = False) -> UvProject:
    """``names_only``: the file is read for its local names alone, so a workspace root with no ``[project]`` table has no
    name of its own rather than being malformed."""
    try:
        return _parse_pyproject(data, names_only)
    except RecursionError as error:  # an include-group chain or a marker nested past packaging's recursive parser (Fable CP1 m2)
        raise UvRejected("pyproject_malformed") from error


def _parse_pyproject(data: bytes, names_only: bool) -> UvProject:
    document = _toml(data, MAX_PYPROJECT_BYTES, "pyproject")
    unnamed = names_only and "project" not in document
    project = {} if unnamed else document.get("project")
    if not isinstance(project, dict) or not (unnamed or isinstance(project.get("name"), str)):
        raise UvRejected("pyproject_malformed")
    try:
        name = "" if unnamed else str(canonicalize_name(project["name"], validate=True))
        requires = project.get("requires-python")
        requires_python = SpecifierSet(requires) if isinstance(requires, str) else None
    except (InvalidName, InvalidSpecifier) as error:
        raise UvRejected("pyproject_malformed") from error
    optional_raw = project.get("optional-dependencies", {})
    if not isinstance(optional_raw, dict):
        raise UvRejected("pyproject_malformed")
    optional = {_canon(extra): _requirements(values) for extra, values in optional_raw.items()}
    groups = _groups(document.get("dependency-groups", {}))
    tool = document.get("tool", {}).get("uv", {}) if isinstance(document.get("tool"), dict) else {}
    legacy = tool.get("dev-dependencies") if isinstance(tool, dict) else None
    if legacy is not None:  # uv's older spelling of the `dev` group
        groups["dev"] = (*groups.get("dev", ()), *_requirements(legacy))
    workspace = tool.get("workspace", {}) if isinstance(tool, dict) else {}
    members = workspace.get("members", []) if isinstance(workspace, dict) else []
    if not isinstance(members, list) or not all(isinstance(member, str) for member in members):
        raise UvRejected("pyproject_malformed")
    sources = tool.get("sources", {}) if isinstance(tool, dict) else {}
    if not isinstance(sources, dict):
        raise UvRejected("pyproject_malformed")
    try:
        named = {str(canonicalize_name(key, validate=True)): _source_reference(entry) for key, entry in sources.items()}
    except InvalidName as error:
        raise UvRejected("pyproject_malformed") from error
    dependencies = _requirements(project.get("dependencies", []))
    constraints = {word: _requirements(tool.get(key, [])) for key, word in _CONSTRAINTS.items()} if isinstance(tool, dict) else {}
    return UvProject(name, requires_python, dependencies, optional, groups, tuple(members), named, constraints)


def _source_reference(entry: object) -> str:
    # shortcut: a list, or an entry with a marker, extra or group, matches any reference, and uv writes one requirement per
    # condition, so a project with conditional sources can read as stale (the safe side).
    if not isinstance(entry, dict) or entry.keys() & {"marker", "extra", "group"}:
        return _ANY
    if entry.get("workspace") is True:
        return _WORKSPACE
    text = {key: value for key, value in entry.items() if isinstance(value, str)}
    folder = text.get("subdirectory", "")
    if "git" in text:
        return _git_reference(text["git"], next((text[key] for key in ("rev", "tag", "branch") if key in text), ""), folder)
    if "url" in text:
        return f"url {text['url']} {folder}"
    return _local_reference(text["path"]) if "path" in text else "index" if "index" in text else _ANY


# --- uv.lock --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LockEdge:
    name: str
    version: str | None
    source: str | None
    marker: Marker | None
    extras: tuple[str, ...]


@dataclass(frozen=True)
class LockPackage:
    name: str
    version: str | None  # a workspace member's version may be dynamic
    source: str  # "pypi", "registry:<host>", "workspace", "git", "url", "path"
    source_key: str  # the lock's own source, as written, to match an edge's `source`
    resolution_markers: tuple[Marker, ...]
    dependencies: tuple[LockEdge, ...]
    optional: Mapping[str, tuple[LockEdge, ...]]
    groups: Mapping[str, tuple[LockEdge, ...]]
    requires_dist: tuple[tuple[str, ...], ...] | None
    requires_dev: Mapping[str, tuple[tuple[str, ...], ...]] | None

    @property
    def public(self) -> bool:
        return self.source == "pypi"

    @property
    def key(self) -> tuple[str, str | None, str]:
        return self.name, self.version, self.source_key

    @property
    def label(self) -> str:
        return f"{self.name}=={self.version}" if self.version else f"{self.name} (dynamic)"


@dataclass(frozen=True)
class UvLock:
    requires_python: SpecifierSet | None
    members: tuple[str, ...]
    packages: tuple[LockPackage, ...]
    constraints: Mapping[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict)  # by the manifest's word


def _source(raw: object) -> tuple[str, str]:
    if not isinstance(raw, dict) or len(raw) != 1:
        raise UvRejected("lock_malformed")
    kind, value = next(iter(raw.items()))
    if not isinstance(value, str) or kind not in _LOCAL_SOURCES | _OTHER_SOURCES:
        raise UvRejected("lock_malformed")
    key = f"{kind}={value}"
    if kind in _LOCAL_SOURCES:
        return "workspace", key
    if kind == "registry":
        if value.rstrip("/") == PUBLIC_PYPI:
            return "pypi", key
        host = _HOST.match(value)
        return f"registry:{host.group(1) if host else 'local'}", key
    return kind, key


def _marker(value: object) -> Marker | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise UvRejected("lock_malformed")
    try:
        return Marker(value)
    except InvalidMarker as error:
        raise UvRejected("lock_malformed") from error


def _names(values: object) -> tuple[str, ...]:
    if values is None:
        return ()
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise UvRejected("lock_malformed")
    return tuple(sorted(_canon(value) for value in values))


def _edges(values: object) -> tuple[LockEdge, ...]:
    if values is None:
        return ()
    if not isinstance(values, list):
        raise UvRejected("lock_malformed")
    edges = []
    for item in values:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            raise UvRejected("lock_malformed")
        version = item.get("version")
        if version is not None and not isinstance(version, str):
            raise UvRejected("lock_malformed")
        source = _source(item["source"])[1] if "source" in item else None
        edges.append(LockEdge(_canon(item["name"]), version, source, _marker(item.get("marker")), _names(item.get("extra"))))
    return tuple(edges)


def _edge_table(raw: object) -> dict[str, tuple[LockEdge, ...]]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise UvRejected("lock_malformed")
    return {_canon(name): _edges(values) for name, values in raw.items()}


def _requirement_key(item: object) -> tuple[str, ...]:
    """A comparable requirement: name, extras, specifier, the marker without its ``extra`` clause, that extra, and the
    direct reference uv locked it from ("" for a plain index name)."""
    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
        raise UvRejected("lock_malformed")
    try:
        specifier = str(SpecifierSet(item.get("specifier", "")))
    except (InvalidSpecifier, TypeError) as error:
        raise UvRejected("lock_malformed") from error
    marker, extra = _split_extra(item.get("marker"))
    return (_canon(item["name"]), ",".join(_names(item.get("extras"))), specifier, marker, extra, _locked_reference(item))


def _locked_reference(item: Mapping[str, Any]) -> str:
    """A ``requires-dist`` item's reference, as uv 0.11.29 spells it (the recorded forms are in the unit tests)."""
    git, url = item.get("git"), item.get("url")
    if isinstance(git, str):
        return _git_reference(git.partition("?")[0], _parameter(_REVISION, git), _parameter(_SUBDIRECTORY, git))
    if isinstance(url, str):
        return f"url {url.partition('#')[0]} {item.get('subdirectory', '')}"
    local = next((item[kind] for kind in _LOCAL_REFERENCES if isinstance(item.get(kind), str)), None)
    return _local_reference(local) if local is not None else "index" if "index" in item else ""


def _declared_reference(url: str | None) -> str:
    """The same spelling for a requirement's own ``name @ url``."""
    if not url:
        return ""
    plain, folder = url.partition("#")[0], _parameter(_SUBDIRECTORY, url)
    if plain.startswith("git+"):
        scheme, _, rest = plain.removeprefix("git+").partition("://")
        host, slash, path = rest.partition("/")
        base, at, revision = path.rpartition("@")  # as uv splits it: the last `@` of the path, so a revision may hold a `/`
        return _git_reference(f"{scheme}://{host}{slash}{base if at else path}", unquote(revision) if at else "", folder)
    return _local_reference(unquote(plain)) if plain.startswith("file:") else f"url {plain} {folder}"


def _parameter(pattern: re.Pattern[str], url: str) -> str:
    found = pattern.search(url)
    return unquote(found.group(1)) if found else ""


def _git_reference(base: str, revision: str, folder: str) -> str:
    return f"git {base} {revision} {folder}"


def _local_reference(path: str) -> str:
    # shortcut: uv writes a local path relative to the lock, so only its last folder is compared; a move to a same-named
    # folder elsewhere reads as fresh. The name is local either way, so nothing is ever sent for it.
    return f"local {path.replace(chr(92), '/').rstrip('/').rpartition('/')[2]}"


def _split_extra(marker: object) -> tuple[str, str]:
    # shortcut: only a trailing `and extra == 'x'` clause is split off, which is how uv and pyproject extras combine;
    # any other marker shape compares as written, so an exotic marker can read as stale (the safe side).
    if marker is None:
        return "", ""
    text = str(_marker(marker))
    found = _EXTRA_CLAUSE.search(text)
    if found is None:
        return text, ""
    rest = text[: found.start()].strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1]
    return (str(Marker(rest)) if rest else ""), _canon(found.group(1))


def _requirement_keys(values: object) -> tuple[tuple[str, ...], ...]:
    if not isinstance(values, list):
        raise UvRejected("lock_malformed")
    return tuple(sorted(map(_requirement_key, values)))


def _metadata(raw: object) -> tuple[tuple[tuple[str, ...], ...] | None, dict[str, tuple[tuple[str, ...], ...]] | None]:
    if raw is None:
        return None, None
    if not isinstance(raw, dict):
        raise UvRejected("lock_malformed")
    dist = raw.get("requires-dist")
    dev = raw.get("requires-dev")
    if dev is not None and not isinstance(dev, dict):
        raise UvRejected("lock_malformed")
    requires_dev = {_canon(name): _requirement_keys(values) for name, values in dev.items()} if dev is not None else None
    return _requirement_keys(dist) if dist is not None else None, requires_dev


def parse_uv_lock(data: bytes) -> UvLock:
    try:
        return _parse_uv_lock(data)
    except RecursionError as error:  # a marker nested past packaging's recursive parser (Fable CP1 minor 2)
        raise UvRejected("lock_malformed") from error


def _parse_uv_lock(data: bytes) -> UvLock:
    document = _toml(data, MAX_LOCK_BYTES, "lock")
    if document.get("version") != 1:
        raise UvRejected("unsupported_lock_version")
    raw_packages = document.get("package", [])
    if not isinstance(raw_packages, list):
        raise UvRejected("lock_malformed")
    if len(raw_packages) > MAX_PACKAGES:
        raise UvRejected("lock_too_large")
    try:
        requires = document.get("requires-python")
        requires_python = SpecifierSet(requires) if isinstance(requires, str) else None
        manifest = document.get("manifest", {})
        if not isinstance(manifest, dict):
            raise UvRejected("lock_malformed")
        members = _names(manifest.get("members"))
        constraints = {word: _requirement_keys(manifest.get(word, [])) for word in _CONSTRAINTS.values()}
        packages: list[LockPackage] = []
        edges = 0
        for raw in raw_packages:
            if not isinstance(raw, dict) or not isinstance(raw.get("name"), str):
                raise UvRejected("lock_malformed")
            source, key = _source(raw.get("source"))
            version = raw.get("version")
            if version is None and source != "workspace":
                raise UvRejected("lock_malformed")
            if version is not None:
                if not isinstance(version, str):
                    raise UvRejected("lock_malformed")
                Version(version)  # a version outside PEP 440 is malformed
            markers = raw.get("resolution-markers", [])
            if not isinstance(markers, list):
                raise UvRejected("lock_malformed")
            dependencies = _edges(raw.get("dependencies"))
            optional = _edge_table(raw.get("optional-dependencies"))
            groups = _edge_table(raw.get("dev-dependencies"))
            edges += len(dependencies) + sum(map(len, optional.values())) + sum(map(len, groups.values()))
            if edges > MAX_EDGES:
                raise UvRejected("lock_too_large")
            requires_dist, requires_dev = _metadata(raw.get("metadata"))
            packages.append(
                LockPackage(
                    str(canonicalize_name(raw["name"], validate=True)),
                    version,
                    source,
                    key,
                    tuple(marker for marker in map(_marker, markers) if marker is not None),
                    dependencies,
                    optional,
                    groups,
                    requires_dist,
                    requires_dev,
                )
            )
    except (InvalidName, InvalidVersion, InvalidSpecifier) as error:
        raise UvRejected("lock_malformed") from error
    return UvLock(requires_python, members, tuple(packages), constraints)


# --- the projection -------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class UvEdge:
    parent: LockPackage
    child: LockPackage
    context: str  # "" for a plain dependency, else "extra x" or "group g"


@dataclass(frozen=True)
class UvGraph:
    root: LockPackage
    nodes: tuple[LockPackage, ...]
    edges: tuple[UvEdge, ...]
    frontier: tuple[str, ...]  # edges the lock alone could not decide for this target: graph answers are partial
    stale: tuple[str, ...]
    requires_python: str | None  # the project's own declaration
    target: str
    selection: str = ""
    direct: frozenset[tuple[str, str | None, str]] = field(default_factory=frozenset)  # the packages the project itself asks for
    notes: tuple[str, ...] = ()  # coverage notes that hide no edge, e.g. a package from an unsupported source
    forks: tuple[str, ...] = ()  # reached names the lock holds at several versions, for different targets


# A target names no kernel release or OS build, so a marker on either is not decided by it (Fable CP1 minor 7).
_UNKNOWN_TO_TARGET = re.compile(r"\bplatform_(?:release|version)\b")
_EXTRA = re.compile(r"\bextra\b")


def _decide(marker: Marker | None, target: Environment | None) -> bool | None:
    """Whether an edge applies to the target: None when there is no target to decide a marker against."""
    if marker is None:
        return True
    if target is None or _UNKNOWN_TO_TARGET.search(str(marker)):
        return None
    try:
        return marker.evaluate({**target, "extra": ""})
    except UndefinedEnvironmentName, UndefinedComparison:
        return None


def _stale(root: LockPackage, project: UvProject, lock: UvLock, workspace: Iterable[UvProject]) -> tuple[str, ...]:
    """Where the project files and the lock disagree. A lock answers for its whole workspace, so any member's changed
    requirements count (Fable on the CP1 fixes, 3)."""
    reasons = []
    declared_python = str(project.requires_python) if project.requires_python is not None else None
    locked_python = str(lock.requires_python) if lock.requires_python is not None else None
    if declared_python is not None and declared_python != locked_python:
        reasons.append("requires_python_changed")
    for word in _CONSTRAINTS.values():
        declared = [_declared_key(requirement, "", project.sources) for requirement in project.constraints.get(word, ())]
        if not _same(declared, _sourced(lock.constraints.get(word, ()), project.sources), lock.requires_python):
            reasons.append("constraints_changed")
    reasons += _requirements_changed(root, project, lock.requires_python)
    members = {package.name: package for package in lock.packages if package.source == "workspace" and package.name in lock.members}
    for member in workspace:
        if member.name in members:
            reasons += _requirements_changed(members[member.name], member, lock.requires_python)
    return tuple(dict.fromkeys(reasons))


def _requirements_changed(root: LockPackage, project: UvProject, python: SpecifierSet | None) -> list[str]:
    reasons = []
    sources = project.sources
    dist = [_declared_key(requirement, "", sources) for requirement in project.dependencies]
    dist += [_declared_key(requirement, extra, sources) for extra, values in project.optional.items() for requirement in values]
    # uv omits the metadata of a project with no dependencies
    if not _same(dist, _sourced(root.requires_dist or (), sources), python):
        reasons.append("requires_dist_changed")
    dev = {name: [_declared_key(requirement, "", sources) for requirement in values] for name, values in project.groups.items()}
    locked_dev = root.requires_dev or {}
    if set(dev) != set(locked_dev) or any(not _same(dev[name], _sourced(locked_dev[name], sources), python) for name in dev):
        reasons.append("requires_dev_changed")
    return reasons


def _sourced(locked: Iterable[tuple[str, ...]], sources: Mapping[str, str]) -> list[tuple[str, ...]]:
    """The locked requirements, where a name whose source is not compared takes that source's word if its reference fits."""
    fits = {_ANY: "", _WORKSPACE: "local "}
    return [
        (*key[:5], source) if (source := sources.get(key[0], "")) in fits and key[5] and key[5].startswith(fits[source]) else key
        for key in locked
    ]


def _same(declared: Iterable[tuple[str, ...]], locked: Iterable[tuple[str, ...]], python: SpecifierSet | None) -> bool:
    """The same requirements, where a marker counts by what it decides, not how it is spelled (Fable CP1 minor 3): uv
    rewrites ``python_version`` forms and simplifies markers against requires-python when it writes the lock."""
    left, right = Counter(declared), Counter(locked)
    left, right = left - right, right - left  # only the requirements that are spelled differently need deciding
    admitted = str(python) if python is not None else ""
    for identity in {(*key[:3], *key[4:]) for key in (*left, *right)}:
        sides = [[key[3] for key in side.elements() if (*key[:3], *key[4:]) == identity] for side in (left, right)]
        versions = _versions((admitted, *sides[0], *sides[1]))
        if len(versions) > _MAX_SAMPLED_VERSIONS:
            return False  # too many to compare: stale, the safe side
        one, other = (Counter(_decisions(marker, admitted, versions) for marker in side) for side in sides)
        if one != other:
            return False
    return True


_MAX_SAMPLED_VERSIONS = 200
_PLATFORMS, _MACHINES = ("linux", "win32", "darwin"), ("x86_64", "AMD64", "aarch64", "arm64")
_IMPLEMENTATIONS = ("cpython", "pypy")
_SAMPLED = {*_PLATFORMS, *_MACHINES, *_IMPLEMENTATIONS, "Linux", "Windows", "Darwin", "posix", "nt", "CPython", "PyPy"}
_RELEASE = re.compile(r"(\d{1,9})(?:\.(\d{1,9}))?(?:\.(\d{1,9}))?(?:\.\*)?")
_QUOTED = re.compile(r"""(['"])(.*?)\1""")


def _versions(texts: Iterable[str]) -> tuple[str, ...]:
    """Python versions that tell apart any two markers built from these texts' release numbers: each number with the patch
    releases and the minor beside it, where alone a comparison can change (Codex CP1 major 3), and the usual minors."""
    found = {(2, 7, 0), (2, 7, 18), *((3, minor, patch) for minor in range(21) for patch in (0, 1))}
    for match in (match for text in texts for match in _RELEASE.finditer(text)):
        major, minor, patch = (int(part or 0) for part in match.groups())
        found |= {(major, minor, level) for level in (0, 1, patch, patch + 1, max(patch - 1, 0))}
        found |= {(major, minor + 1, 0), (major + 1, 0, 0)}
    return tuple(".".join(map(str, release)) for release in sorted(found))


@lru_cache(maxsize=16)  # each holds thousands of environments, and the server is long-lived
def _grid(versions: tuple[str, ...]) -> tuple[Environment, ...]:
    """Targets to compare markers on: these Python versions on three platforms, four machine names, two implementations."""
    return tuple(
        target_environment(python=version, platform=platform, machine=machine, implementation=implementation)
        for version in versions
        for platform in _PLATFORMS
        for machine in _MACHINES
        for implementation in _IMPLEMENTATIONS
    )


@lru_cache(maxsize=256)
def _decisions(marker: str, python: str, versions: tuple[str, ...]) -> tuple[bool, ...] | str:
    """What a marker decides on every grid target the lock's requires-python admits; the text itself when the grid cannot
    show it (so it matches only an identical marker, and any other spelling reads as stale)."""
    if not marker:
        return ()
    if _UNKNOWN_TO_TARGET.search(marker) or _EXTRA.search(marker):
        return marker  # no grid target decides it either
    if any(value not in _SAMPLED and _RELEASE.fullmatch(value) is None for _, value in _QUOTED.findall(marker)):
        return marker  # a platform, machine or version form the grid does not sample
    allowed = SpecifierSet(python) if python else None
    try:
        parsed = Marker(marker)
        return tuple(
            parsed.evaluate({**target, "extra": ""})
            for target in _grid(versions)
            if allowed is None or allowed.contains(target["python_full_version"], prereleases=True)
        )
    except InvalidMarker, UndefinedComparison, UndefinedEnvironmentName:
        return marker


def _declared_key(requirement: Requirement, extra: str, sources: Mapping[str, str]) -> tuple[str, ...]:
    marker = str(requirement.marker) if requirement.marker is not None else ""
    return (
        _canon(requirement.name),
        ",".join(sorted(map(canonicalize_name, requirement.extras))),
        str(requirement.specifier),
        marker,
        extra,
        sources.get(_canon(requirement.name)) or _declared_reference(requirement.url),
    )


def _root(lock: UvLock, member: str) -> LockPackage:
    name = _canon(member)
    roots = [package for package in lock.packages if package.name == name and package.source == "workspace"]
    if len(roots) != 1:
        raise UvRejected("member_not_in_lock")
    return roots[0]


def project_lock(
    lock: UvLock,
    project: UvProject,
    *,
    member: str,
    target: Environment | None,
    extras: tuple[str, ...] = (),
    groups: tuple[str, ...] = (),
    workspace: tuple[UvProject, ...] = (),
) -> UvGraph:
    """Follow the lock from ``member`` for ``target`` (None: unknown) with the selected extras and groups. ``workspace`` holds
    the other projects read beside it, whose changes also make the lock stale."""
    root = _root(lock, member)
    extras, groups = tuple(map(canonicalize_name, extras)), tuple(map(canonicalize_name, groups))
    if any(extra not in root.optional for extra in extras):
        raise UvRejected("unknown_extra")
    if any(group not in root.groups for group in groups):
        raise UvRejected("unknown_group")
    if (
        target is not None
        and lock.requires_python is not None
        and not lock.requires_python.contains(target["python_full_version"], prereleases=True)
    ):
        raise UvRejected("target_outside_requires_python")
    by_name: dict[str, list[LockPackage]] = {}
    for package in lock.packages:
        by_name.setdefault(package.name, []).append(package)
    frontier: list[str] = []
    notes: list[str] = []
    nodes: dict[int, LockPackage] = {}
    edges: list[UvEdge] = []
    done: set[tuple[int, str]] = set()
    queue: deque[tuple[LockPackage, tuple[str, ...]]] = deque([(root, ())])
    root_edges = [(edge, "") for edge in root.dependencies]
    root_edges += [(edge, f"extra {extra}") for extra in extras for edge in root.optional[extra]]
    root_edges += [(edge, f"group {group}") for group in groups for edge in root.groups[group]]
    direct: set[tuple[str, str | None, str]] = set()
    first = True
    while queue:
        package, active = queue.popleft()
        if first:
            pending, first = root_edges, False
        else:
            pending = [] if (id(package), "") in done else [(edge, "") for edge in package.dependencies]
            pending += [
                (edge, f"extra {extra}") for extra in active if (id(package), extra) not in done for edge in package.optional.get(extra, ())
            ]
        done.add((id(package), ""))
        done.update((id(package), extra) for extra in active)
        for edge, context in pending:
            applies = _decide(edge.marker, target)
            if applies is False:
                continue
            if applies is None:
                frontier.append(f"target_unknown: {package.name} > {edge.name} when {edge.marker}")
                continue
            child = _choose(edge, by_name.get(edge.name, []), target, package, frontier)
            if child is None:
                continue
            if package is root:
                direct.add(child.key)
            edges.append(UvEdge(package, child, context))
            if child.source not in ("pypi", "workspace") and not child.source.startswith("registry:"):
                notes.append(f"unsupported_source {child.source}: {child.label}; never looked up publicly")
            fresh = id(child) not in nodes
            nodes.setdefault(id(child), child)
            unseen = tuple(extra for extra in edge.extras if (id(child), extra) not in done)
            if fresh or unseen:
                queue.append((child, unseen))
    nodes.pop(id(root), None)
    selection = ", ".join([*(f"extra {extra}" for extra in extras), *(f"group {group}" for group in groups)])
    return UvGraph(
        root,
        tuple(sorted(nodes.values(), key=lambda node: (node.name, node.version or ""))),
        tuple(edges),
        tuple(dict.fromkeys(frontier)),
        _stale(root, project, lock, workspace) if root.name == project.name else (),
        str(project.requires_python) if project.requires_python is not None and root.name == project.name else None,
        "unknown" if target is None else f"python {target['python_full_version']} on {target['sys_platform']}",
        selection,
        frozenset(direct),
        tuple(dict.fromkeys(notes)),
        tuple(sorted({node.name for node in nodes.values() if len({package.version for package in by_name[node.name]}) > 1})),
    )


def _choose(
    edge: LockEdge, candidates: list[LockPackage], target: Environment | None, parent: LockPackage, frontier: list[str]
) -> LockPackage | None:
    """The one package an edge names: by its version and source when given, else by the forks' resolution markers."""
    found = [package for package in candidates if edge.version in (None, package.version) and edge.source in (None, package.source_key)]
    if len(found) > 1 and edge.version is None:
        decided = [(package, [_decide(marker, target) for marker in package.resolution_markers]) for package in found]
        if any(None in results for _, results in decided):
            frontier.append(f"ambiguous_fork: {parent.name} > {edge.name}: the target does not pick one version")
            return None
        found = [package for package, results in decided if not results or any(results)]
    if len(found) > 1:
        versions = {package.version for package in found}
        reason = "ambiguous_source" if len(versions) == 1 else "ambiguous_fork"
        frontier.append(f"{reason}: {parent.name} > {edge.name}")
        return None
    if not found:
        frontier.append(f"missing_package: {parent.name} > {edge.name}")
        return None
    return found[0]


# --- results --------------------------------------------------------------------------------------------------------


def uv_frontier(graph: UvGraph) -> tuple[str, ...]:
    """What the graph could not decide or follow, its coverage notes and its stale readings: every uv answer carries them."""
    return (*graph.frontier, *graph.notes, *(f"lock stale: {reason}; answers follow the lock, not the project" for reason in graph.stale))


def _status(graph: UvGraph) -> Literal["ok", "partial"]:
    return "partial" if graph.frontier or graph.stale else "ok"


def _heading(graph: UvGraph) -> str:
    return f"{graph.root.label} for {graph.target}" + (f" with {graph.selection}" if graph.selection else "")


def uv_inventory_result(graph: UvGraph) -> OperationResult:
    rows = [f"project {_heading(graph)} [basis: lock]"]
    if graph.requires_python is not None:
        rows.append(f"declared requires-python {graph.requires_python} [basis: declared]")
    for node in graph.nodes:
        reach = "direct" if node.key in graph.direct else "transitive"
        rows.append(f"dep {node.label} from {node.source} ({reach}) [basis: lock]")
    coverage = {"nodes": len(graph.nodes), "edges": len(graph.edges), "frontier": len(graph.frontier), "stale": len(graph.stale)}
    return OperationResult("inventory", _status(graph), tuple(rows), frontier=uv_frontier(graph), labels=(UV_LABEL,), coverage=coverage)


def uv_why_result(graph: UvGraph, name: str) -> OperationResult:
    """The shortest lock path from the member to every version of ``name`` reached for this target."""
    target = _canon(name)
    parents: dict[int, UvEdge] = {}
    for edge in graph.edges:  # edges are recorded breadth first, so the first parent is on a shortest path
        parents.setdefault(id(edge.child), edge)
    rows = []
    for node in graph.nodes:
        if node.name != target:
            continue
        chain = [node]
        while id(chain[-1]) in parents and chain[-1] is not graph.root:
            chain.append(parents[id(chain[-1])].parent)
        steps = " > ".join(f"{package.name} {package.version or 'dynamic'}" for package in reversed(chain))
        rows.append(f"{steps} [basis: lock]")
    status: Literal["ok", "partial"] = "ok" if rows and _status(graph) == "ok" else "partial"
    if not rows:
        rows.append(f"{target} is not reached for {graph.target} [basis: lock]")
    return OperationResult("why", status, tuple(rows), frontier=uv_frontier(graph), labels=(UV_LABEL,))


def uv_conflicts_result(graph: UvGraph) -> OperationResult:
    """uv.lock keeps only the chosen versions, so competing requests are unknown; forks are listed."""
    rows = ["resolver history unknown: uv.lock records only the chosen versions [basis: lock]"]
    rows += [f"fork {name}: several versions in the lock for different targets [basis: lock]" for name in graph.forks]
    return OperationResult("conflicts", "partial", tuple(rows), frontier=uv_frontier(graph), labels=(UV_LABEL,))


def _by_name(graph: UvGraph) -> dict[str, list[tuple[str, str]]]:
    """Every (version, source) the projection reaches for each name, in version order."""
    found: dict[str, list[tuple[str, str]]] = {}
    for node in sorted(graph.nodes, key=lambda node: (Version(node.version or "0"), node.source)):
        found.setdefault(node.name, []).append((node.version or "dynamic", node.source))
    return found


def uv_diff_result(base: UvGraph, candidate: UvGraph) -> OperationResult:
    """Two projections compared by name: added, removed and changed packages, each by every version and source it has."""
    before, after = _by_name(base), _by_name(candidate)
    rows = [f"compare {_heading(base)} with {_heading(candidate)} [basis: lock]"]
    for word, side, other in (("added", after, before), ("removed", before, after)):
        rows += [
            f"{word} {name}=={version} from {source} [basis: lock]"
            for name in sorted(side.keys() - other.keys())
            for version, source in side[name]
        ]
    for name in sorted(before.keys() & after.keys()):
        if before[name] != after[name]:
            moved = {source for _, source in before[name]} != {source for _, source in after[name]}
            old, new = (
                ", ".join(f"{version} from {source}" if moved else version for version, source in side[name]) for side in (before, after)
            )
            rows.append(f"changed {name} {old} -> {new} [basis: lock]")
    frontier = tuple(dict.fromkeys((*uv_frontier(base), *uv_frontier(candidate))))
    status: Literal["ok", "partial"] = "ok" if _status(base) == _status(candidate) == "ok" else "partial"
    return OperationResult("diff", status, tuple(rows), frontier=frontier, labels=(UV_LABEL,))


def uv_failed(operation: str, error: UvRejected) -> OperationResult:
    return failed(operation, f"dependency.uv_{error.reason}")  # type: ignore[arg-type]
