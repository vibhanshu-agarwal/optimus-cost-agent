"""Workspace module selection for the static Maven estimate (Plan 12.17 Task 3; controls M1, D1).

Pure: the host reads each POM through its own file policy and hands the bytes over through `WorkspaceReader`, which
raises `WorkspaceUnavailable` with a stable reason (denied, missing, too large...). Paths are POSIX and relative to the
workspace root; nothing outside it is read, so a parent outside the workspace is a repository parent, as Maven treats a
missing local one.

Rules: an ordinary root (`packaging` other than `pom`) is selected by default. Within an aggregator the eligible modules
are the declared, readable, non-`pom` ones; one is selected when it is the only one, otherwise the caller must name one
by its exact relative directory. A module whose identity needs interpolation is unusable here, as in the walk. Every
other workspace module stays a local descriptor (never looked up publicly) that the estimate does not expand: a reactor
relationship is a frontier stop with its own reason.
"""

from __future__ import annotations

import hashlib
import posixpath
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Literal

from context_engine.maven_model import Coordinate, CoordinateRejected, PomModel, PomRejected, coordinate, project_pom

MAX_MODULES = 256
ROOT_POM = "pom.xml"

WorkspaceReader = Callable[[str], bytes]


class WorkspaceUnavailable(Exception):
    """The host could not supply a workspace file. ``reason`` is a stable code, never a path or a value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Module:
    selector: str  # relative directory, "" for the workspace root
    path: str  # relative POM path
    identity: Coordinate
    packaging: str


@dataclass(frozen=True)
class WorkspaceSelection:
    status: Literal["selected", "ambiguous", "unavailable"]
    reason: str | None  # why nothing is selected
    module: Module | None
    parents: tuple[Coordinate, ...]  # the selected module's local parents, nearest first
    descriptors: Mapping[Coordinate, bytes]  # every readable workspace module and local parent: never looked up publicly
    options: tuple[str, ...]  # eligible selectors, when the caller must choose or chose one that is not admitted
    stops: tuple[tuple[str, str], ...]  # (relative path, reason) for each workspace file that could not be used
    # every workspace file the selection read: its content sha256, or "reason:<code>" (missing, denied...). The same bytes give the
    # same selection, so an approval receipt binds these and nothing else (Plan 12.17 Task 4, A2)
    reads: Mapping[str, str] = field(default_factory=dict)
    reactor_directories: tuple[str, ...] = ()  # discovered directories, including the root, aggregators and stopped descriptors

    @property
    def reactor(self) -> frozenset[Coordinate]:
        """Workspace descriptors other than the selected module and its local parents."""
        own = {*self.parents, *((self.module.identity,) if self.module else ())}
        return frozenset(identity for identity in self.descriptors if identity not in own)


def _identity(model: PomModel) -> Coordinate:
    group = model.group or (model.parent.group if model.parent else None)
    version = model.version or (model.parent.version if model.parent else None)
    if group is None or version is None:
        raise CoordinateRejected("unresolved_identity")
    return coordinate(group, model.artifact, version)  # rejects a ${...} placeholder by grammar


def _inside(path: str) -> str | None:
    """``path`` normalized inside the workspace, or None when it leaves it or is absolute."""
    if path.startswith("/") or "\\" in path or ":" in path:
        return None
    normal = posixpath.normpath(path)
    if normal == ".." or normal.startswith("../"):
        return None
    return "" if normal == "." else normal


def _pom_path(directory: str, entry: str) -> str | None:
    joined = _inside(posixpath.join(directory, entry))
    if joined is None:
        return None
    return joined if joined.endswith(".xml") else posixpath.join(joined, ROOT_POM) if joined else ROOT_POM


def normalize_selector(selector: str) -> str | None:
    """A caller's module selector as an exact relative directory, or None when it is not one."""
    if not isinstance(selector, str) or len(selector) > 512 or any(ord(ch) < 32 for ch in selector):
        return None
    normal = _inside(selector.strip().rstrip("/") or ".")
    return None if normal is None or normal.endswith(".xml") else normal


class _Scan:
    def __init__(self, read: WorkspaceReader) -> None:
        self.read = read
        self.files: dict[str, tuple[bytes, PomModel] | str] = {}  # path -> (bytes, model) or reason
        self.read_digests: dict[str, str] = {}  # path -> sha256 of the bytes read, parsed or not

    def digests(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for path, entry in self.files.items():
            out[path] = (
                (self.read_digests.get(path) or f"reason:{entry}") if isinstance(entry, str) else hashlib.sha256(entry[0]).hexdigest()
            )
        return out

    def load(self, path: str) -> tuple[bytes, PomModel] | str:
        if path not in self.files:
            try:
                data = self.read(path)
                self.read_digests[path] = hashlib.sha256(data).hexdigest()
                self.files[path] = (data, project_pom(data))
            except WorkspaceUnavailable as error:
                self.files[path] = error.reason
            except PomRejected as error:
                self.files[path] = f"pom_{error.reason}"
        return self.files[path]

    def local_parents(self, path: str, model: PomModel) -> tuple[list[tuple[Coordinate, bytes]], str | None]:
        """The chain of local parents whose identity matches the reference, nearest first, and any stop."""
        chain: list[tuple[Coordinate, bytes]] = []
        seen = {path}
        while model.parent is not None:
            parent = model.parent
            if parent.relative_path == "":
                break  # explicitly a repository parent
            relative = parent.relative_path if parent.relative_path is not None else "../pom.xml"
            target = _pom_path(posixpath.dirname(path), relative)
            if target is None or target in seen:
                break  # outside the workspace (or a loop): Maven would look in the repository
            loaded = self.load(target)
            if isinstance(loaded, str):
                if loaded != "missing":
                    return chain, f"parent_{loaded}"  # a present but unusable local parent is not silently replaced
                break
            data, candidate = loaded
            try:
                identity = _identity(candidate)
            except CoordinateRejected:
                return chain, "parent_unresolved_identity"
            if (identity.group, identity.artifact, identity.version) != (parent.group, parent.artifact, parent.version):
                break  # another project's POM: the reference names a repository parent
            chain.append((identity, data))
            seen.add(target)
            path, model = target, candidate
        return chain, None


def select_module(read: WorkspaceReader, selector: str | None = None) -> WorkspaceSelection:
    """Read the workspace's root POM and declared modules and select one module, or say why none is selected."""
    scan = _Scan(read)
    root = scan.load(ROOT_POM)
    if isinstance(root, str):
        return WorkspaceSelection("unavailable", f"root_{root}", None, (), {}, (), ((ROOT_POM, root),), reads=scan.digests())
    modules, descriptors, stops, directories = _scan_modules(scan)
    selection = _select(scan, selector, modules, descriptors, stops)
    return replace(selection, reads=scan.digests(), reactor_directories=tuple(sorted(directories)))


def workspace_names(
    read: WorkspaceReader,
) -> tuple[dict[Coordinate, bytes], tuple[tuple[str, str], ...], str | None, dict[str, str]]:
    """Every workspace module and every module's local parents, with no module selected: the names a public lookup must
    never send. Returns (descriptors, stops, root reason, reads); the root reason is set when the root POM could not be read,
    and reads are every file read, as in ``WorkspaceSelection.reads``."""
    scan = _Scan(read)
    root = scan.load(ROOT_POM)
    if isinstance(root, str):
        return {}, ((ROOT_POM, root),), f"root_{root}", scan.digests()
    modules, descriptors, stops, _ = _scan_modules(scan)
    for module in modules.values():
        loaded = scan.load(module.path)
        assert not isinstance(loaded, str)  # the module was readable when it was listed
        chain, stop = scan.local_parents(module.path, loaded[1])
        for identity, data in chain:
            descriptors.setdefault(identity, data)
        if stop is not None:
            stops.append((module.path, stop))
    return descriptors, tuple(stops), None, scan.digests()


def _scan_modules(scan: _Scan) -> tuple[dict[str, Module], dict[Coordinate, bytes], list[tuple[str, str]], set[str]]:
    """Scan the reactor breadth first, retaining normalized declarations even if a descriptor cannot be used."""
    stops: list[tuple[str, str]] = []
    modules: dict[str, Module] = {}
    descriptors: dict[Coordinate, bytes] = {}
    directories = {""}
    pending: deque[tuple[str, str]] = deque([("", ROOT_POM)])
    visited: set[str] = set()
    while pending:
        directory, path = pending.popleft()
        if path in visited:
            continue
        visited.add(path)
        if len(visited) > MAX_MODULES:
            stops.append((path, "module_limit"))
            break
        loaded = scan.load(path)
        if isinstance(loaded, str):
            stops.append((path, loaded))
            continue
        data, model = loaded
        try:
            identity = _identity(model)
        except CoordinateRejected:
            stops.append((path, "unresolved_identity"))
            continue
        if identity in descriptors:
            stops.append((path, "duplicate_identity"))
            continue
        descriptors[identity] = data
        modules[path] = Module(directory, path, identity, model.packaging)
        for entry in model.modules:
            child = _pom_path(directory, entry)
            if child is None:
                stops.append((f"{directory}/{entry}".lstrip("/"), "denied_path"))
                continue
            child_directory = posixpath.dirname(child)
            directories.add(child_directory)
            pending.append((child_directory, child))
    return modules, descriptors, stops, directories


def _select(
    scan: _Scan,
    selector: str | None,
    modules: Mapping[str, Module],
    descriptors: dict[Coordinate, bytes],
    stops: list[tuple[str, str]],
) -> WorkspaceSelection:
    eligible = {module.selector: module for module in modules.values() if module.packaging != "pom"}
    options = tuple(sorted(eligible))
    chosen: Module | None = None
    if selector is not None:
        normal = normalize_selector(selector)
        chosen = eligible.get(normal) if normal is not None else None
        if chosen is None:
            return WorkspaceSelection("unavailable", "selector_not_admitted", None, (), descriptors, options, tuple(stops))
    elif ROOT_POM in modules and modules[ROOT_POM].packaging != "pom":
        chosen = modules[ROOT_POM]
    elif len(eligible) == 1:
        chosen = next(iter(eligible.values()))
    elif not eligible:
        return WorkspaceSelection("unavailable", "no_eligible_module", None, (), descriptors, (), tuple(stops))
    else:
        return WorkspaceSelection("ambiguous", "module_ambiguous", None, (), descriptors, options, tuple(stops))
    loaded = scan.load(chosen.path)
    assert not isinstance(loaded, str)  # the module was readable when it was listed
    chain, stop = scan.local_parents(chosen.path, loaded[1])
    if stop is not None:
        return WorkspaceSelection("unavailable", stop, None, (), descriptors, options, (*stops, (chosen.path, stop)))
    for identity, data in chain:
        descriptors.setdefault(identity, data)
    parents = tuple(identity for identity, _ in chain)
    return WorkspaceSelection("selected", None, chosen, parents, descriptors, options, tuple(stops))


__all__ = [
    "Module",
    "WorkspaceReader",
    "WorkspaceSelection",
    "WorkspaceUnavailable",
    "normalize_selector",
    "select_module",
    "workspace_names",
]
