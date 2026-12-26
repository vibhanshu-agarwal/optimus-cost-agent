"""Static Maven effective model and runtime-closure walk (Plan 12.17 Task 1; reused by Task 3).

`walk_maven_closure` reads exact models through an injected reader, so the same walk drives the Task 1 crawl (a reader that
fetches and checksum-verifies Central bytes), replay (a corpus reader) and the product (cache and Gateway adapters). Every
identity the walk asks for comes from a verified parent reference, a BOM import or a runtime-classpath edge, and passes the
positive grammar first.

Optimus keeps an incoming edge from a transitive test or provided request when a matching direct dependency puts the
key on the root's runtime classpath. For other transitive requests, Maven filters test and provided before applying the root's
management of version, scope and exclusions. Each identity expands once at its nearest path, with that path's exclusions.
The walk keeps every justified incoming path for unmanaged version conflicts, stops below the conflict and records it.
Unresolved interpolation, ranges, dynamic versions, relocations, cycles, system scope and limits stop only the affected
frontier, with a stable reason. Implicit profile activation, declared repositories and unreadable management mark the
result incomplete, naming the model.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from context_engine.maven_model import (
    Coordinate,
    CoordinateRejected,
    Dependency,
    Exclusion,
    PomModel,
    PomRejected,
    coordinate,
    parse_coordinate,
)

MAX_NODES, MAX_EDGES, MAX_DEPTH = 512, 1024, 24
MAX_PARENT_DEPTH = 24
_EXPRESSION = re.compile(r"\$\{([^${}]+)\}")
_RUNTIME_SCOPES = ("compile", "runtime")
_DYNAMIC = ("LATEST", "RELEASE")
# A note names how an unselected profile would turn on (`Profile.activation`); every kind still marks the walk incomplete
_ACTIVATION_KIND = {"none": "inactive", "default": "default", "conditional": "conditional"}

Key = tuple[str, str, str, str]  # group, artifact, type, classifier


class ModelUnavailable(Exception):
    """The reader could not supply verified model bytes. `reason` is a stable code (fetch, checksum, cap, cancelled...)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Stop(Exception):
    def __init__(self, reason: str, subject: str, also: tuple[str, ...] = ()) -> None:
        super().__init__(reason)
        self.reason = reason
        self.subject = subject
        self.also = also  # sibling imports waiting for the same retried reason: asked in the same wave

    @property
    def subjects(self) -> tuple[str, ...]:
        return (self.subject, *self.also)


ModelReader = Callable[[Coordinate], PomModel]


@dataclass(frozen=True)
class FrontierStop:
    reason: str
    subject: str  # the identity or raw declaration that stopped
    path: tuple[str, ...]  # root-first identities leading to it


@dataclass(frozen=True)
class Managed:
    version: str | None
    scope: str | None
    exclusions: tuple[Exclusion, ...]
    source: str  # the model (or imported BOM) that declared it


@dataclass(frozen=True)
class EffectiveModel:
    identity: Coordinate
    properties: Mapping[str, str]
    management: Mapping[Key, Managed]
    dependencies: tuple[Dependency, ...]
    models: tuple[Coordinate, ...]  # this model, its parents and imported BOMs, in read order
    notes: tuple[str, ...]  # "<marker>:<model>[:<profile>]" for implicit profiles, repositories, unreadable management


@dataclass(frozen=True)
class Edge:
    source: Coordinate
    target: Coordinate
    scope: str
    type: str
    classifier: str
    declared_version: str | None  # the interpolated version the declaring model asked for, before governance
    # root management, else the declaration's own scope, else its model's management, else compile; a root direct declaration
    # changes only `scope` (Plan 12.17 Task 6 P1)
    declared_scope: str


@dataclass(frozen=True)
class Conflict:
    key: tuple[str, str]
    versions: tuple[str, ...]
    paths: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class ClosureResult:
    roots: tuple[Coordinate, ...]
    nodes: tuple[Coordinate, ...]
    edges: tuple[Edge, ...]
    conflicts: tuple[Conflict, ...]
    frontier: tuple[FrontierStop, ...]
    models_read: tuple[Coordinate, ...]
    notes: tuple[str, ...]
    pruned: tuple[Coordinate, ...] = ()  # identities walked below a conflict and removed from the result

    @property
    def complete(self) -> bool:
        return not self.frontier and not self.conflicts and not self.notes


@dataclass(frozen=True)
class Declaration:
    """One effective direct declaration of the selected module, in any scope (Plan 12.17 Task 3, C3 inventory)."""

    group: str
    artifact: str
    type: str
    classifier: str
    scope: str
    optional: bool
    version: str | None  # what governs the build: the declared version, else the managed one
    declared_version: str | None  # as the module (or an ancestor) wrote it, interpolated
    managed_version: str | None
    managed_by: str | None  # the model or imported BOM whose management names this key
    stop: str | None = None  # the stable reason this declaration could not be read; its other fields are raw

    @property
    def override(self) -> bool:
        """A deliberate override: the declaration states a version that differs from the managed one."""
        return self.declared_version is not None and self.managed_version is not None and self.declared_version != self.managed_version

    @property
    def omits_managed_version(self) -> bool:
        return self.declared_version is None and self.managed_version is not None


@dataclass(frozen=True)
class Inventory:
    """The selected module's effective build inputs: parents, imported BOMs, declarations and its baseline properties."""

    root: Coordinate
    parents: tuple[Coordinate, ...]  # nearest first
    boms: tuple[Coordinate, ...]  # imported BOMs, in read order
    declarations: tuple[Declaration, ...]
    managed_count: int
    properties: Mapping[str, str]
    notes: tuple[str, ...]


def interpolate(value: str, properties: Mapping[str, str]) -> str:
    """Resolve `${name}` from known properties only; raise `_Stop` on anything unresolved or cyclic."""
    current = value
    for _ in range(16):
        if "${" not in current:
            return current
        replaced = _EXPRESSION.sub(lambda match: properties.get(match.group(1), match.group(0)), current)
        if replaced == current:
            break
        current = replaced
    raise _Stop("unresolved_interpolation", value)


def candidate_change(
    chain: Sequence[tuple[Coordinate, PomModel]], inventory: Inventory | FrontierStop, target: Coordinate
) -> tuple[dict[Coordinate, PomModel], str] | str:
    """The workspace descriptors to replace so the module builds with ``target``'s version, and what that changes; or why a
    workspace change cannot do it. ``chain`` is the module and its local parents, nearest first: the version is changed where it is
    declared, as a person would edit it. A parent and a BOM are found by the resolved inventory; what no descriptor versions is
    managed in the module (Plan 12.18 Task 5)."""
    key, version = target.key, target.version
    known = inventory if isinstance(inventory, Inventory) else None
    properties = known.properties if known else {}

    def names_target(entry: Dependency) -> bool:
        try:
            return (interpolate(entry.group, properties), interpolate(entry.artifact, properties)) == key
        except _Stop:
            return False

    def kind(entry: Dependency) -> tuple[str, str]:
        try:
            return interpolate(entry.type, properties), interpolate(entry.classifier or "", properties)
        except _Stop:
            return entry.type, entry.classifier or ""

    def bom(entry: Dependency) -> bool:
        return entry.scope == "import" and entry.type == "pom" and names_target(entry)

    for identity, model in chain:
        if model.parent is not None and (model.parent.group, model.parent.artifact) == key:
            if model.parent.version != version and any(name.key == key for name, _ in chain):
                return "change_names_a_workspace_parent"
            if model.version is None and model.parent.version != version:
                return "change_alters_the_project_version"  # and with it whatever names ${project.version}: another project's estimate
            changed = replace(model, parent=replace(model.parent, version=version))
            return {identity: changed}, f"parent {target} in {identity}"
    if known and any(parent.key == key for parent in known.parents):
        return "change_declared_by_a_published_parent"
    for identity, model in chain:
        if any(bom(entry) for entry in model.dependency_management):
            management = tuple(replace(entry, version=version) if bom(entry) else entry for entry in model.dependency_management)
            return {identity: replace(model, dependency_management=management)}, f"import {target} in {identity}"
    root, own_model = chain[0]
    if known and any(imported.key == key for imported in known.boms):  # imported by a published parent or BOM: the first import wins
        change = Dependency(*key, version, "pom", None, "import", None, (), False)
        return {
            root: replace(own_model, dependency_management=(change, *own_model.dependency_management))
        }, f"import {target} first in {root}"
    direct = [d for d in known.declarations if (d.group, d.artifact) == key] if known else []
    versioned = {(d.type, d.classifier) for d in direct if d.declared_version is not None}
    changed_models: dict[Coordinate, PomModel] = {}
    declared_in: list[Coordinate] = []
    left = set(versioned)
    for identity, model in chain if versioned else ():  # the module and a parent may each version a type of it; the nearest wins
        own = [entry for entry in model.dependencies if names_target(entry) and entry.version is not None and kind(entry) in left]
        if own:
            entries = tuple(replace(entry, version=version) if entry in own else entry for entry in model.dependencies)
            changed_models[identity] = replace(model, dependencies=entries)
            declared_in.append(identity)
            left -= {kind(entry) for entry in own}
    if left:
        return "change_declared_by_a_published_parent"
    # what management still has to move: each declaration without a version, and the JAR unless the module versions that itself
    unmanaged = ({(d.type, d.classifier) for d in direct} | {("jar", "")}) - versioned
    managed_in: list[Coordinate] = []
    if unmanaged:
        seen = set(versioned)
        for identity, model in chain:  # an entry the project already has keeps its exclusions and scope; the nearest one wins
            if mine := {kind(entry) for entry in model.dependency_management if names_target(entry)} - seen:
                management = tuple(
                    replace(entry, version=version) if names_target(entry) and kind(entry) in mine else entry
                    for entry in model.dependency_management
                )
                changed_models[identity] = replace(changed_models.get(identity, model), dependency_management=management)
                managed_in.append(identity)
                seen |= mine
        unmanaged -= seen
    if unmanaged:  # last entry wins in a model
        added = tuple(
            Dependency(*key, version, type_, classifier or None, None, None, (), False) for type_, classifier in sorted(unmanaged)
        )
        module = changed_models.get(root, own_model)
        changed_models[root] = replace(module, dependency_management=(*module.dependency_management, *added))
        managed_in = [root, *(identity for identity in managed_in if identity != root)]
    places = " and ".join(map(str, managed_in))
    if not declared_in:
        return changed_models, f"manage {target.group}:{target.artifact} at {version} in {places}"
    also = f" and manage it {'there' if managed_in == declared_in else f'in {places}'}" if managed_in else ""
    return changed_models, f"declare {target} in {' and '.join(map(str, declared_in))}{also}"


def _last_wins(entries: list[Dependency]) -> dict[Key, Dependency]:
    """Within one model a repeated key keeps its last declaration, as Maven does."""
    found: dict[Key, Dependency] = {}
    for entry in entries:
        found.pop(entry.management_key, None)
        found[entry.management_key] = entry
    return found


@dataclass
class _Walker:
    read: ModelReader
    retry: frozenset[str] = frozenset()  # stops a later walk retries: sibling imports are still asked in the same wave
    cache: dict[Coordinate, PomModel] = field(default_factory=dict)
    effective_cache: dict[tuple[Coordinate, frozenset[str]], EffectiveModel] = field(default_factory=dict)
    order: list[Coordinate] = field(default_factory=list)

    def model(self, identity: Coordinate) -> PomModel:
        if identity not in self.cache:
            try:
                self.cache[identity] = self.read(identity)
            except ModelUnavailable as error:
                raise _Stop(error.reason, str(identity)) from None
            except PomRejected as error:
                raise _Stop(f"pom_{error.reason}", str(identity)) from None
            self.order.append(identity)
        return self.cache[identity]

    def effective(
        self, identity: Coordinate, profiles: frozenset[str] = frozenset(), importing: tuple[Coordinate, ...] = ()
    ) -> EffectiveModel:
        """`profiles` are explicitly active only for a root's own build (its model and parents), never for dependencies."""
        if identity in importing:
            raise _Stop("import_cycle", str(identity))
        if (identity, profiles) in self.effective_cache:
            return self.effective_cache[(identity, profiles)]
        chain = self._chain(identity)
        if chain[0][1].relocated:
            raise _Stop("relocated", str(identity))
        notes: list[str] = []
        properties: dict[str, str] = {}
        for model_identity, model in reversed(chain):  # ancestors first; the child overrides
            properties.update(model.properties)
            for profile in model.profiles:
                if profile.id in profiles:
                    properties.update(profile.properties)
                    continue
                # the contract's note rule: every profile outside the explicitly selected build, even one that changes no edge
                place = f"{model_identity}:{profile.id}"
                notes.append(f"profile_{_ACTIVATION_KIND[profile.activation]}:{place}")
                if profile.properties or profile.dependencies or profile.dependency_management:
                    notes.append(f"profile_inputs:{place}")
                if profile.declares_repositories:
                    notes.append(f"profile_repositories:{place}")
            if model.declares_repositories:
                notes.append(f"repositories:{model_identity}")
        child = chain[0][1]
        properties.update(
            {
                "project.groupId": identity.group,
                "project.artifactId": identity.artifact,
                "project.version": identity.version,
                "pom.groupId": identity.group,
                "pom.artifactId": identity.artifact,
                "pom.version": identity.version,
                "version": identity.version,
                "project.packaging": child.packaging,
            }
        )
        if child.parent is not None:
            parent_identity = chain[1][0]
            properties.update(
                {
                    "project.parent.groupId": parent_identity.group,
                    "project.parent.artifactId": parent_identity.artifact,
                    "project.parent.version": parent_identity.version,
                }
            )
        # Inheritance: the child's entries first, then each ancestor's for keys not yet declared.
        declared: dict[Key, tuple[Dependency, str]] = {}
        dependencies: dict[Key, Dependency] = {}
        for model_identity, model in chain:
            entries = list(model.dependency_management)
            extra = list(model.dependencies)
            for profile in model.profiles:
                if profile.id in profiles:
                    entries += profile.dependency_management
                    extra += profile.dependencies
            for key, entry in _last_wins(entries).items():
                declared.setdefault(key, (entry, str(model_identity)))
            for key, dependency in _last_wins(extra).items():
                dependencies.setdefault(key, dependency)
        models = [ident for ident, _ in chain]
        management: dict[Key, Managed] = {}
        imports: list[Dependency] = []
        for key, (entry, source) in declared.items():
            if entry.scope == "import" and entry.type == "pom":
                imports.append(entry)
                continue
            try:
                managed_key = self._interpolated_key(key, properties)
                managed = Managed(self._value(entry.version, properties), self._value(entry.scope, properties), entry.exclusions, source)
            except _Stop:
                notes.append(f"unresolved_management:{source}")  # an unreadable entry may govern a version: never silently complete
                continue
            management[managed_key] = managed
        waiting: _Stop | None = None  # the first import a later walk retries: this view stops on it once every import is asked
        for entry in imports:  # explicit entries win; then imports in declaration order, first one wins
            bom = self._import_identity(entry, properties)
            try:
                imported = self.effective(bom, frozenset(), (*importing, identity))
            except _Stop as stop:
                if stop.reason not in self.retry:
                    raise (waiting or stop) from None  # a pending import still comes first, as when it stopped the loop
                if waiting is None:
                    waiting = stop
                elif stop.reason == waiting.reason:
                    named = dict.fromkeys((*waiting.subjects, *stop.subjects))
                    waiting = _Stop(waiting.reason, waiting.subject, tuple(named)[1:])
                continue
            models += [model for model in imported.models if model not in models]
            notes += imported.notes
            for key, managed in imported.management.items():
                management.setdefault(key, managed)
        if waiting is not None:
            raise waiting
        result = EffectiveModel(
            identity=identity,
            properties=properties,
            management=management,
            dependencies=tuple(dependencies.values()),
            models=tuple(models),
            notes=tuple(dict.fromkeys(notes)),
        )
        self.effective_cache[(identity, profiles)] = result
        return result

    def _chain(self, identity: Coordinate) -> list[tuple[Coordinate, PomModel]]:
        chain: list[tuple[Coordinate, PomModel]] = []
        current = identity
        while True:
            if any(seen == current for seen, _ in chain):
                raise _Stop("parent_cycle", str(current))
            if len(chain) >= MAX_PARENT_DEPTH:
                raise _Stop("parent_depth", str(current))
            model = self.model(current)
            self._check_identity(current, model)
            chain.append((current, model))
            if model.parent is None:
                return chain
            parent = model.parent
            if "${" in parent.group + parent.artifact + parent.version:
                raise _Stop("unresolved_interpolation", f"parent of {current}")
            current = self.coordinate(parent.group, parent.artifact, parent.version)

    @staticmethod
    def _check_identity(requested: Coordinate, model: PomModel) -> None:
        group = model.group or (model.parent.group if model.parent else None)
        version = model.version or (model.parent.version if model.parent else None)
        if (group, model.artifact, version) != (requested.group, requested.artifact, requested.version):
            raise _Stop("identity_mismatch", str(requested))

    @staticmethod
    def coordinate(group: str, artifact: str, version: str) -> Coordinate:
        """An identity the walk may ask the reader for: no range, no dynamic version, inside the grammar."""
        subject = f"{group}:{artifact}:{version}"
        if any(ch in version for ch in "[](),"):
            raise _Stop("version_range", subject)
        if version in _DYNAMIC or version.endswith("-SNAPSHOT"):
            raise _Stop("dynamic_version", subject)
        try:
            return coordinate(group, artifact, version)
        except CoordinateRejected:
            raise _Stop("invalid_identity", subject) from None

    def _import_identity(self, entry: Dependency, properties: Mapping[str, str]) -> Coordinate:
        group = interpolate(entry.group, properties)
        artifact = interpolate(entry.artifact, properties)
        if entry.version is None:
            raise _Stop("missing_version", f"{group}:{artifact}")
        return self.coordinate(group, artifact, interpolate(entry.version, properties))

    @staticmethod
    def _value(value: str | None, properties: Mapping[str, str]) -> str | None:
        return None if value is None else interpolate(value, properties)

    @staticmethod
    def _interpolated_key(key: Key, properties: Mapping[str, str]) -> Key:
        return (
            interpolate(key[0], properties),
            interpolate(key[1], properties),
            interpolate(key[2], properties),
            interpolate(key[3], properties),
        )


def _transitive_scope(parent_scope: str, declared: str) -> str | None:
    """Maven's scope table restricted to the runtime classpath: compile and runtime survive, the rest drop."""
    if declared not in _RUNTIME_SCOPES:
        return None
    return "runtime" if "runtime" in (parent_scope, declared) else "compile"


@dataclass(frozen=True)
class _Governor:
    """What the root says about a key: its direct declaration, else its management."""

    version: str | None
    scope: str | None
    exclusions: tuple[Exclusion, ...]
    managed_scope: str | None  # the root's management alone, without its direct declaration (P1)
    direct: bool = False


def _governors(walker: _Walker, root: EffectiveModel) -> dict[Key, _Governor]:
    governing = {
        key: _Governor(managed.version, managed.scope, managed.exclusions, managed.scope) for key, managed in root.management.items()
    }
    for dependency in root.dependencies:  # a direct declaration is nearest: it governs version and scope for the whole walk
        try:
            key = walker._interpolated_key(dependency.management_key, root.properties)
            managed = root.management.get(key)
            version = interpolate(dependency.version, root.properties) if dependency.version else (managed.version if managed else None)
            scope = (
                (interpolate(dependency.scope, root.properties) if dependency.scope else None)
                or (managed.scope if managed else None)
                or "compile"
            )
        except _Stop:
            continue  # the root's own edge stops with its reason when it is walked
        governing[key] = _Governor(version, scope, managed.exclusions if managed else (), managed.scope if managed else None, direct=True)
    return governing


def walk_maven_closure(
    roots: tuple[Coordinate, ...],
    read_model: ModelReader,
    *,
    active_profiles: frozenset[str] = frozenset(),
) -> ClosureResult:
    """Walk each root's runtime classpath (compile and runtime scope) breadth-first through `read_model`.

    Roots are independent projects that share only the reader's verified models: conflicts are judged per root.
    """
    return ClosureSession(read_model).walk(roots, active_profiles=active_profiles)


class ClosureSession:
    """Repeated walks over a growing set of verified models. Each walk reuses the models and effective views already
    computed: only successes are kept, and a verified model never changes, so a later walk sees exactly what a fresh
    one would. A read the reader cannot serve yet stops that branch, as in a single walk.

    `retry` names the reasons a later walk retries (a read queued for the next wave). Once one stops a model at some
    depth, the walk reads nothing deeper: a version below the pending model may conflict with one below a sibling, and
    reading it first would send the conflict's own subject. A walk with nothing pending is unchanged."""

    def __init__(self, read_model: ModelReader, *, retry: frozenset[str] = frozenset()) -> None:
        self._walker = _Walker(read_model, retry)
        self._retry = retry

    def named(self, identity: Coordinate) -> tuple[frozenset[Coordinate], bool]:
        """The exact identities ``identity``'s own effective view names: its parents and imported BOMs, its managed
        versions and its declared dependency versions, each interpolated with that view's properties. The flag is False
        while a model the view needs cannot be read yet; the result then names that model, which the view's own bytes
        asked for. With a reader that serves only verified public models, nothing local can be named here."""
        try:
            effective = self._walker.effective(identity)
        except _Stop as stop:
            waiting: set[Coordinate] = set()
            for subject in stop.subjects:  # every import the view asked for and is still waiting on
                try:
                    waiting.add(parse_coordinate(subject))
                except CoordinateRejected:
                    continue
            return frozenset(waiting), False
        found: set[Coordinate] = set(effective.models)
        candidates = [(key[0], key[1], managed.version) for key, managed in effective.management.items()]
        for dependency in effective.dependencies:
            try:
                candidates.append(
                    (
                        interpolate(dependency.group, effective.properties),
                        interpolate(dependency.artifact, effective.properties),
                        _Walker._value(dependency.version, effective.properties),
                    )
                )
            except _Stop:
                continue
        for group, artifact, version in candidates:
            if version is None:
                continue
            try:
                found.add(_Walker.coordinate(group, artifact, version))
            except _Stop, CoordinateRejected:
                continue
        return frozenset(found), True

    def inventory(self, root: Coordinate, *, active_profiles: frozenset[str] = frozenset()) -> Inventory | FrontierStop:
        """``root``'s effective direct declarations in every scope, under the same inheritance, management and BOM rules
        as the walk, or the stop that prevents reading its effective model."""
        try:
            effective = self._walker.effective(root, active_profiles)
            parents = tuple(identity for identity, _ in self._walker._chain(root))[1:]
        except _Stop as stop:
            return FrontierStop(stop.reason, stop.subject, (str(root),))
        declarations = []
        for dependency in effective.dependencies:
            try:
                key = self._walker._interpolated_key(dependency.management_key, effective.properties)
                managed = effective.management.get(key)
                declared = _Walker._value(dependency.version, effective.properties)
                scope = _Walker._value(dependency.scope, effective.properties) or (managed.scope if managed else None) or "compile"
                optional = (_Walker._value(dependency.optional, effective.properties) or "false") == "true"
            except _Stop as stop:
                declarations.append(
                    Declaration(
                        dependency.group,
                        dependency.artifact,
                        dependency.type,
                        dependency.classifier or "",
                        dependency.scope or "",
                        False,
                        None,
                        dependency.version,
                        None,
                        None,
                        stop.reason,
                    )
                )
                continue
            declarations.append(
                Declaration(
                    group=key[0],
                    artifact=key[1],
                    type=key[2],
                    classifier=key[3],
                    scope=scope,
                    optional=optional,
                    version=declared if declared is not None else (managed.version if managed else None),
                    declared_version=declared,
                    managed_version=managed.version if managed else None,
                    managed_by=managed.source if managed else None,
                )
            )
        return Inventory(
            root=root,
            parents=parents,
            boms=tuple(identity for identity in effective.models if identity != root and identity not in parents),
            declarations=tuple(declarations),
            managed_count=len(effective.management),
            properties=dict(effective.properties),
            notes=effective.notes,
        )

    def walk(self, roots: tuple[Coordinate, ...], *, active_profiles: frozenset[str] = frozenset()) -> ClosureResult:
        walker = self._walker
        nodes: dict[Coordinate, None] = {}
        edges: dict[Edge, None] = {}
        conflicts: list[Conflict] = []
        frontier: list[FrontierStop] = []
        notes: list[str] = []
        pruned: dict[Coordinate, None] = {}
        for root in roots:
            part = _walk_root(walker, root, active_profiles, self._retry)
            nodes.update(dict.fromkeys(part.nodes))
            edges.update(dict.fromkeys(part.edges))
            conflicts += part.conflicts
            frontier += part.frontier
            notes += part.notes
            pruned.update(dict.fromkeys(part.pruned))
        return ClosureResult(
            roots=roots,
            nodes=tuple(nodes),
            edges=tuple(edges),
            conflicts=tuple(conflicts),
            frontier=tuple(dict.fromkeys(frontier)),
            models_read=tuple(walker.order),
            notes=tuple(dict.fromkeys(notes)),
            pruned=tuple(identity for identity in pruned if identity not in nodes),
        )


def _walk_root(walker: _Walker, root: Coordinate, active_profiles: frozenset[str], retry: frozenset[str] = frozenset()) -> ClosureResult:
    frontier: list[FrontierStop] = []
    notes: list[str] = []
    try:
        root_effective = walker.effective(root, active_profiles)
    except _Stop as stop:
        stops = tuple(FrontierStop(stop.reason, subject, (str(root),)) for subject in stop.subjects)
        return ClosureResult((root,), (), (), (), stops, (), ())
    governors = _governors(walker, root_effective)
    edges: dict[tuple[Coordinate, Coordinate], Edge] = {}
    nodes: dict[Coordinate, None] = {root: None}
    wanted: dict[tuple[str, str], dict[str, list[tuple[Coordinate, ...]]]] = {}
    skipped: dict[Coordinate, tuple[Coordinate, ...]] = {}
    queue: deque[tuple[Coordinate, str, frozenset[Exclusion], tuple[Coordinate, ...]]] = deque([(root, "compile", frozenset(), (root,))])
    expanded: set[Coordinate] = set()
    horizon: tuple[int, str] | None = None  # (depth, reason) of the first retried stop: nothing deeper is read now
    while queue:
        identity, scope, excluded, path = queue.popleft()
        if identity in expanded:
            continue  # nearest path first: a later path changes neither its children nor its exclusions
        if horizon is not None and len(path) > horizon[0]:
            frontier.append(FrontierStop(horizon[1], str(identity), _names(path)))  # breadth first: all deeper
            continue
        expanded.add(identity)
        is_root = len(path) == 1
        if not is_root and len(wanted.get(identity.key, {})) > 1:
            skipped[identity] = path  # already conflicted when dequeued: nothing below it can count, so it costs no reads
            continue
        try:
            effective = root_effective if is_root else walker.effective(identity)
        except _Stop as stop:
            frontier += [FrontierStop(stop.reason, subject, _names(path)) for subject in stop.subjects]
            if stop.reason in retry and horizon is None:
                horizon = (len(path), stop.reason)
            continue
        notes += effective.notes
        for dependency in effective.dependencies:
            try:
                resolved_edge = _resolve_edge(walker, effective, dependency, governors, scope, is_root=is_root)
            except _Stop as stop:
                frontier.append(FrontierStop(stop.reason, stop.subject, _names(path)))
                if stop.reason in retry and horizon is None:
                    horizon = (len(path), stop.reason)
                continue
            if resolved_edge is None:
                continue
            edge, exclusions = resolved_edge
            target = edge.target
            if any(rule.matches(target.key) for rule in excluded):
                continue
            if len(path) > MAX_DEPTH:
                frontier.append(FrontierStop("depth_limit", str(target), _names(path)))
                notes.append("limit")
                continue
            if (identity, target) not in edges and (len(edges) >= MAX_EDGES or (target not in nodes and len(nodes) >= MAX_NODES)):
                frontier.append(FrontierStop("size_limit", str(target), _names(path)))
                notes.append("limit")
                continue
            edges.setdefault((identity, target), edge)
            nodes.setdefault(target, None)
            target_path = (*path, target)
            governor = None if is_root else governors.get((target.group, target.artifact, edge.type, edge.classifier))
            if not (governor and governor.version):
                wanted.setdefault(target.key, {}).setdefault(target.version, []).append(target_path)
            queue.append((target, edge.scope, excluded | frozenset(exclusions), target_path))
    conflicts = _conflicts(wanted, root, list(edges))
    stopped = {conflict.key for conflict in conflicts}
    kept_nodes, kept_edges = _prune_below(root, nodes, list(edges.values()), stopped)
    # skipped online, yet not a reported conflict: its precedence is unknown. Every disagreement left in the kept graph is
    # stated here, since its version dequeued last saw both requests and was skipped.
    for identity, path in skipped.items():
        if identity in kept_nodes and identity.key not in stopped:
            frontier.append(FrontierStop("uncertain_precedence", str(identity), _names(path)))
    for conflict in conflicts:
        frontier += [
            FrontierStop("unmanaged_conflict", f"{conflict.key[0]}:{conflict.key[1]}:{version}", ()) for version in conflict.versions
        ]
    pruned = tuple(identity for identity in nodes if identity not in kept_nodes)
    return ClosureResult((root,), kept_nodes, kept_edges, conflicts, tuple(frontier), (), tuple(notes), pruned)


def _names(path: tuple[Coordinate, ...]) -> tuple[str, ...]:
    return tuple(str(identity) for identity in path)


# shortcut: each round settles one key of a suppressing group at the cost of several passes over the graph; keys past the bound
# are stated as uncertain_precedence, not reported. Raise it if a real project shows such groups.
_MAX_CONFLICT_ROUNDS = 16
_Requests = dict[str, list[tuple[Coordinate, ...]]]  # a requested version -> the paths of its requests


def _conflicts(
    wanted: Mapping[tuple[str, str], Mapping[str, list[tuple[Coordinate, ...]]]],
    root: Coordinate,
    edges: list[tuple[Coordinate, Coordinate]],
) -> tuple[Conflict, ...]:
    """Unmanaged version disagreements. A request counts when its requester is reachable from the root over the walk's edges
    without crossing a reported conflict's key, whatever path first reached it (#866). A conflict is reported only if it still holds once every reported conflict's subtree is cut, its
    own key included (Fable CP1 Major 1), and one that a cut suppressed counts again when that cut goes (Codex CP1 major 2).

    Cutting more keys only ever removes requests, so the set is found between two bounds: ``low``, the keys that hold
    whatever else is cut, and ``high``, the keys some cut allows. Where they differ, keys suppress each other, and the
    shallowest is taken first. Each requester is listed with its shortest path over the kept edges, ties broken by the walk's
    own order."""
    candidates = sorted(
        (key for key, versions in wanted.items() if len(versions) > 1),
        key=lambda key: (min(len(path) for paths in wanted[key].values() for path in paths), key),
    )
    outgoing: dict[Coordinate, list[Coordinate]] = {}
    for source, target in edges:
        outgoing.setdefault(source, []).append(target)

    def disagreeing(cut: set[tuple[str, str]], *, own: bool) -> dict[tuple[str, str], _Requests]:
        """Each key still requested at two versions with ``cut`` cut and, with ``own``, the key itself cut too."""
        witness = _witnesses(root, outgoing, cut)
        found = {}
        for key in candidates:
            live = _live(wanted[key], root, witness, cut)
            if own and len(live) > 1 and key not in cut:
                live = _live(wanted[key], root, _witnesses(root, outgoing, cut | {key}), cut | {key})
            if len(live) > 1:
                found[key] = live
        return found

    taken: set[tuple[str, str]] = set()
    low: set[tuple[str, str]] = set()
    for _ in range(_MAX_CONFLICT_ROUNDS):
        low = set(taken)
        while True:
            high = taken | set(disagreeing(low, own=True))
            raised = taken | set(disagreeing(high, own=True))
            if raised == low:
                break
            low = raised  # only ever grows, within the candidates
        between = [key for key in candidates if key in high and key not in low]
        if not between:
            break
        taken.add(between[0])
    reported = low & set(disagreeing(low, own=True))  # a taken key that the other cuts emptied is not a conflict
    final = disagreeing(reported, own=False)
    return tuple(
        Conflict(key, versions, tuple(_names(path) for version in versions for path in final[key][version]))
        for key in sorted(reported)
        for versions in [tuple(sorted(final[key]))]
    )


def _live(
    requests: Mapping[str, list[tuple[Coordinate, ...]]],
    root: Coordinate,
    witness: Mapping[Coordinate, tuple[Coordinate, ...]],
    blocked: set[tuple[str, str]],
) -> _Requests:
    """Each requested version whose requester is reached and not blocked, with its sorted shortest paths."""
    live: _Requests = {}
    for version, paths in requests.items():
        requesters = dict.fromkeys(path[-2] for path in paths)
        found = {(*witness[r], paths[0][-1]) for r in requesters if r in witness and (r == root or r.key not in blocked)}
        if found:
            live[version] = sorted(found, key=lambda path: (len(path), _names(path)))
    return live


def _witnesses(
    root: Coordinate, outgoing: Mapping[Coordinate, list[Coordinate]], blocked: set[tuple[str, str]]
) -> dict[Coordinate, tuple[Coordinate, ...]]:
    """The shortest path from the root to each node, breadth first in edge order, never expanding a node of a blocked key."""
    found: dict[Coordinate, tuple[Coordinate, ...]] = {root: (root,)}
    pending = deque([root])
    while pending:
        node = pending.popleft()
        if node != root and node.key in blocked:
            continue
        for target in outgoing.get(node, []):
            if target not in found:
                found[target] = (*found[node], target)
                pending.append(target)
    return found


def _resolve_edge(
    walker: _Walker,
    effective: EffectiveModel,
    dependency: Dependency,
    governors: Mapping[Key, _Governor],
    parent_scope: str,
    *,
    is_root: bool,
) -> tuple[Edge, tuple[Exclusion, ...]] | None:
    """The edge a declaration contributes to the runtime classpath and its exclusions, `None` when it contributes none, or `_Stop`."""
    properties = effective.properties
    group = interpolate(dependency.group, properties)
    artifact = interpolate(dependency.artifact, properties)
    optional = interpolate(dependency.optional, properties) if dependency.optional else "false"
    if optional == "true" and not is_root:
        return None  # whatever its classifier: a published POM can hold a build machine's placeholder there
    if optional not in ("true", "false"):
        raise _Stop("unresolved_optional", f"{group}:{artifact}")
    kind = interpolate(dependency.type, properties)
    declared_scope = interpolate(dependency.scope, properties) if dependency.scope else None
    try:
        classifier = interpolate(dependency.classifier, properties) if dependency.classifier else ""
    except _Stop:
        if declared_scope in ("test", "provided") and not dependency.has_system_path:
            return None  # nothing the root says can match an unresolved classifier: the scope it declares stands
        raise
    key = (group, artifact, kind, classifier)
    local = effective.management.get(key)
    governor = None if is_root else governors.get(key)
    requested_scope = declared_scope or (local.scope if local else None) or "compile"
    # Maven selects using the dependency's own scope before applying the root's management.
    # A matching root declaration follows Optimus's recorded edge convention.
    if not is_root and requested_scope in ("test", "provided") and not dependency.has_system_path and not (governor and governor.direct):
        return None
    scope = (governor.scope if governor else None) or requested_scope
    root_managed = (local.scope if local else None) if is_root else (governor.managed_scope if governor else None)
    as_declared = root_managed or requested_scope
    if scope == "system" or dependency.has_system_path:
        raise _Stop("system_scope", f"{group}:{artifact}")
    if scope not in ("compile", "runtime", "test", "provided"):
        raise _Stop("unknown_scope", f"{group}:{artifact}:{scope}")
    edge_scope = (scope if scope in _RUNTIME_SCOPES else None) if is_root else _transitive_scope(parent_scope, scope)
    if edge_scope is None:
        return None
    if kind not in ("jar", "pom", "bundle"):
        raise _Stop("unsupported_type", f"{group}:{artifact}:{kind}")
    declared = interpolate(dependency.version, properties) if dependency.version else (local.version if local else None)
    version = governor.version if governor and governor.version else declared
    if version is None:
        raise _Stop("missing_version", f"{group}:{artifact}")
    exclusions = dependency.exclusions + (local.exclusions if local and not dependency.exclusions else ())
    exclusions += governor.exclusions if governor else ()
    target = walker.coordinate(group, artifact, version)
    return Edge(effective.identity, target, edge_scope, kind, classifier, declared, as_declared), exclusions


def _prune_below(
    root: Coordinate, nodes: Mapping[Coordinate, None], edges: list[Edge], stopped: set[tuple[str, str]]
) -> tuple[tuple[Coordinate, ...], tuple[Edge, ...]]:
    """Keep what is reachable without expanding a conflicted identity: its incoming paths stay, its subtree goes."""
    outgoing: dict[Coordinate, list[Edge]] = {}
    for edge in edges:
        outgoing.setdefault(edge.source, []).append(edge)
    reached: dict[Coordinate, None] = {root: None}
    kept: dict[Edge, None] = {}
    pending = deque([root])
    while pending:
        node = pending.popleft()
        if node.key in stopped and node != root:
            continue
        for edge in outgoing.get(node, []):
            kept[edge] = None
            if edge.target not in reached:
                reached[edge.target] = None
                pending.append(edge.target)
    return tuple(identity for identity in nodes if identity in reached), tuple(kept)
