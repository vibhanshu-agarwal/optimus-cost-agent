"""The host's dependency service: one module's static Maven estimate and the eight `deps.*` operations (Plan 12.17
Task 3; controls M1, D1, O1; ADR-056 C3 and C4).

The service owns the I/O the Context Engine leaves out. It reads the workspace's POMs through the file policy (the
INDEX purpose, its 1 MiB bound, ignore, secret and alias checks and the identity recheck), selects one module, and walks
its runtime classpath with Task 1's walker through the production reader: workspace descriptors are read locally and
never looked up; a reactor sibling is a frontier stop; every other model is one ``model`` action on this run, asked with
the origin `DependencyRun.model_origin` gives at that moment. ``None`` is never cached: the walk is repeated in waves, so
an identity public bytes name later is asked again, and each wave's reads go out together under the run's eight
concurrent slots. A refused, failed or cut read stays a frontier stop with its fixed reason.

Results are `OperationResult`s with their sources and observation times; the estimate is never called resolved.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import os
import posixpath
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from fnmatch import fnmatchcase
from importlib import resources
from types import MappingProxyType
from typing import Any, Concatenate, Literal

from packaging.specifiers import SpecifierSet

from context_engine.archive_facts import ArchiveFacts, ArchiveRejected, load_facts
from context_engine.dependency import ClosureResult, ClosureSession, FrontierStop, Inventory, ModelUnavailable, candidate_change
from context_engine.dependency_evidence import (
    BOOT_BOM,
    BOOT_GROUP,
    BOOT_PARENT,
    CLOUD_BOM,
    CLOUD_GROUP,
    PROJECT_FILES,
    STATIC_LABEL,
    AdvisoryCoverage,
    AdvisoryOutcome,
    Baseline,
    Basis,
    Citation,
    EvidenceInvalid,
    Observed,
    OperationResult,
    Publication,
    SupportRow,
    advise_cloud,
    advisories_result,
    based,
    baseline,
    central_citation,
    conflicts_result,
    diff_result,
    facts_result,
    failed,
    fits,
    inventory_result,
    load_support,
    lookup_result,
    merged_citations,
    official_trains,
    outcome_from_slot,
    parse_boot_dependencies,
    parse_publication,
    pypi_lookup_result,
    stability,
    why_result,
)
from context_engine.dependency_impact import (
    IMPACT_LABEL,
    ArtifactChange,
    ConfigFile,
    SourceFile,
    assess,
    gaps,
    impact_rows,
    imported_groups,
    imports_config,
    named_type,
    part_read,
    project_files,
    read_config,
    read_java,
)
from context_engine.gradle_dependency import (
    GRADLE_LABEL,
    RESOLVED_IN,
    GradleLock,
    GradleRejected,
    GradleScan,
    gradle_baseline,
    gradle_inventory_result,
    native_only_result,
    parse_catalog,
    parse_lockfile,
    parse_settings,
    scan_build,
)
from context_engine.maven_model import (
    Coordinate,
    CoordinateRejected,
    PomModel,
    PomRejected,
    check_version,
    coordinate,
    project_pom,
)
from context_engine.maven_workspace import (
    WorkspaceSelection,
    WorkspaceUnavailable,
    normalize_selector,
    select_module,
    workspace_names,
)
from context_engine.native_answers import (
    NATIVE_INPUT,
    NativeReport,
    gradle_conflicts,
    gradle_inventory,
    gradle_why,
    graph_coverage,
    maven_conflicts,
    maven_inventory,
    maven_why,
    resting,
)
from context_engine.native_reports import NativeNode
from context_engine.uv_dependency import (
    UV_LABEL,
    LockPackage,
    UvGraph,
    UvLock,
    UvProject,
    UvRejected,
    open_paths,
    parse_pyproject,
    parse_uv_lock,
    project_lock,
    target_environment,
    uv_conflicts_result,
    uv_diff_result,
    uv_failed,
    uv_frontier,
    uv_inventory_result,
    uv_status,
    uv_why_result,
)
from optimus.context.dependency_client import CONCURRENT_REQUESTS, DependencyClient, DependencyRun, DependencyStop, Phase
from optimus.context.dependency_native import NativeChecks, NativeUnavailable
from optimus.context.dependency_release_notes import MAX_STARTERS, Note, NoteRead, eligible, release_notes
from optimus.context.dependency_turn import PYPI_LOOKUP_SELECTOR, RESULT_MAX_BYTES, DependencyTurn, receipt_id, verify_receipt
from optimus.guardrails.file_policy import FilePolicy, FilePurpose, reachable_path
from optimus.guardrails.native_recipe import GRADLE_RESOLUTION, MAVEN_TREE, parse_recipe
from optimus.guardrails.permissions import ExecutionMode
from optimus_security.dependency_policy import ADVISORY_ROUTE, MAVEN_ROUTE, PYPI_GROUP, PYPI_ROUTE, reserved_for_pypi

MAX_WAVES = 64
# an impact report's share of the run's 30 s explicit allowance, so a turn's later operations keep some; and its file reads' part
IMPACT_SECONDS, IMPACT_READ_SECONDS = 15.0, 6.0
VERIFY_SECONDS = 20.0  # an approval check; it repeats at most what IMPACT_READ_SECONDS allowed, and the bound models
IMPACT_FILES, IMPACT_ARTIFACTS = 4000, 24
_JARS_AT_ONCE = 4  # each may take 32 MiB in the Gateway while it is read
_LISTED = 6  # items named in one limit
_SEVERAL, _HIDDEN = "more than one version", "below a new stop"  # in place of a version; outside the version grammar
OSV_BATCH = 24
NOT_LOOKED_UP = "dependency.not_looked_up"
REACTOR = "reactor_module"
_PENDING = "dependency.pending"
GRADLE_BUILDS = ("build.gradle", "build.gradle.kts")
GRADLE_CATALOG = "gradle/libs.versions.toml"  # the standard catalog, beside the root settings
GRADLE_LOCK = "gradle.lockfile"
GRADLE_SETTINGS = ("settings.gradle", "settings.gradle.kts")
ECOSYSTEMS = ("gradle", "maven", "uv")  # a selector's optional prefix: `gradle:<dir>`, `maven:<dir>` or `uv:<dir>[,options]`
UV_PROJECT = "pyproject.toml"
UV_LOCK = "uv.lock"  # beside the project, else at the workspace root
UV_GROUP = "pypi"  # Python names travel in the shared group:artifact grammar as `pypi:<name>`
_SHA256 = re.compile(r"[0-9a-f]{64}")
_UV_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_UV_PYTHON = re.compile(r"[0-9]{1,2}\.[0-9]{1,3}\.[0-9]{1,3}")
_UV_PLATFORMS = frozenset({"linux", "win32", "darwin"})
_UV_MACHINE = re.compile(r"[A-Za-z0-9_]{1,16}")
CLASSPATHS = ("compileClasspath", "runtimeClasspath", "testCompileClasspath", "testRuntimeClasspath")
MAX_NATIVE_CONFIGURATIONS = 16
NATIVE_ONLY_GRAPH = "graph coverage unknown: needs a matching approved Gradle resolution report [basis: native-only]"


def workspace_reader(policy: FilePolicy) -> Callable[[str], bytes]:
    """The engine's workspace reader over the file policy: allowed bytes, or the policy's own reason."""

    def read(path: str) -> bytes:
        decision, data = policy.read(path, purpose=FilePurpose.INDEX)
        if not decision.allowed or data is None:
            if decision.reason != "excluded.not_found":
                raise WorkspaceUnavailable(decision.reason)
            # the policy also says "not found" when a file that exists could not be opened (a lock, a permission error):
            # only an absent path is "missing", which can hold no name (CP2 Fable review of 4a3a9bb, 1)
            raise WorkspaceUnavailable("missing" if _absent(reachable_path(policy.root / path)) else "unreadable")
        return data

    return read


def workspace_folders(policy: FilePolicy) -> Callable[[str], tuple[str, ...] | None]:
    """The names of the folders directly in a workspace folder, or None when it cannot be listed. Only a file read through the
    policy says what is in them."""

    def names(folder: str) -> tuple[str, ...] | None:
        try:
            with os.scandir(reachable_path(policy.root / folder)) as entries:
                return tuple(sorted(entry.name for entry in entries if entry.is_dir()))
        except FileNotFoundError, NotADirectoryError:
            return ()
        except OSError:
            return None

    return names


def _absent(path: str | os.PathLike[str]) -> bool:
    """True only when the platform confirms nothing is there. `os.path.lexists` also says False when a folder on the way
    cannot be searched, so it cannot prove absence (Codex CP2 second re-review 1)."""
    try:
        os.lstat(path)
    except FileNotFoundError, NotADirectoryError:
        return True
    except OSError:
        return False  # denied or otherwise unknown: something may be there
    return False


def project_reader(policy: FilePolicy, read: Callable[[str], bytes], check: Callable[[], None] = lambda: None) -> Callable[[str], str]:
    """What a `PROJECT_FILES` receipt input stands for now: the project's files listed and read again in the same order."""

    def current(key: str) -> str:
        count, _, selected = key.removeprefix(PROJECT_FILES).partition("/")
        files = project_files(*policy.names(check), selected, check)
        return files.digest({path: _digest(read, path) for path in files.names[: int(count)]}, check)

    return current


class _OutOfTime(Exception):
    """The project's files could not be listed, or a receipt checked, within its time."""


@dataclass(frozen=True)
class Estimate:
    """One module's static estimate and the exact inputs it used, for evidence and the approval receipt."""

    selection: WorkspaceSelection
    inventory: Inventory | FrontierStop
    closure: ClosureResult
    models: Mapping[Coordinate, str]  # every model read: its content sha256, or "local:<sha256>" for a workspace descriptor
    profiles: frozenset[str]
    local: Mapping[Coordinate, PomModel]  # the selected descriptors, parsed once inside the allowance (reused by `diff`)

    @property
    def root(self) -> Coordinate:
        assert self.selection.module is not None
        return self.selection.module.identity


@dataclass(frozen=True)
class GradleEstimate:
    """One Gradle module's declared and locked facts (Plan 12.18 Task 2). The graph is native-only: never estimated."""

    module: str  # the module directory, "" for the root
    scan: GradleScan
    lock: GradleLock | None
    limits: tuple[str, ...]  # catalog and lock files that could not be used, with their reasons


def _unread_lines(scan: GradleScan) -> bool:
    """Whether the build file has lines, other than its own tooling's, that could hold a starter or what sets its version."""
    return scan.truncated or any(line.reason != "build_tooling" for line in scan.unresolved)


# artifact, its versions (None: not established), whether it states none itself, and what a version outside the lock rests on
_Starter = tuple[str, set[str | None], bool, Literal["stated", "assumed"] | None]


def _gradle_starters(estimate: GradleEstimate) -> list[_Starter]:
    """Each declared Boot starter with the versions the module's evidence gives it. The lock says what resolved, for the
    configurations a declaration reaches. Where it does not, everything readable that could set the version must agree; otherwise it
    is None, never a guess. A version only the Boot plugin or a platform elsewhere names is ``assumed``: nothing says it applies."""

    def reach(configuration: str) -> frozenset[str]:
        return frozenset(RESOLVED_IN.get(configuration, (configuration,)))

    scan = estimate.scan
    boms: set[str | None] = set()
    foreign = False
    everywhere: set[frozenset[str]] = set()  # where a Boot BOM sets the version of what states none
    limited: dict[str, set[frozenset[str]]] = {}  # and where a constraint does
    own: dict[str, set[str | None]] = {}  # what the starter's declarations and constraints state
    declared: dict[str, set[tuple[str, bool]]] = {}  # the configurations it is declared in, and whether with a version
    for item in scan.declarations:
        if item.kind.endswith("platform"):
            if (item.group, item.artifact) == (BOOT_GROUP, BOOT_BOM):
                boms.add(item.version)
                everywhere.add(reach(item.configuration))
            elif (item.group, item.artifact) != (CLOUD_GROUP, CLOUD_BOM):  # the Cloud BOM manages no Boot starter; another may
                foreign = True
        elif eligible(item.group, item.artifact):
            own.setdefault(item.artifact, set()).add(item.version)
            if item.kind == "module":
                declared.setdefault(item.artifact, set()).add((item.configuration, item.version is not None))
            else:
                limited.setdefault(item.artifact, set()).add(reach(item.configuration))
    locked: dict[str, dict[str, str]] = {}  # artifact -> resolved configuration -> version
    for entry in estimate.lock.entries if estimate.lock else ():
        if entry.group == BOOT_GROUP and entry.artifact in declared:
            locked.setdefault(entry.artifact, {}).update(dict.fromkeys(entry.configurations, entry.version))
    plugins = {fact.value for fact in scan.facts if fact.kind == "boot_plugin"}
    readable = not (foreign or estimate.limits or scan.version_rules or _unread_lines(scan))
    out: list[_Starter] = []
    for artifact, places in sorted(declared.items()):
        rows, follows = locked.get(artifact, {}), None in own[artifact]
        reached = {name for configuration, _ in places for name in RESOLVED_IN.get(configuration, ())}
        versions: set[str | None] = {rows[name] for name in reached if name in rows}
        standard = not scan.inheritance_rules and all(configuration in RESOLVED_IN for configuration, _ in places)
        basis: Literal["stated", "assumed"] | None = None
        if not (standard and reached <= rows.keys()):
            named = own[artifact] - {None} | boms | (plugins if follows else set())
            found = next(iter(named)) if readable and len(named) == 1 else None
            versions.add(found)
            if found is not None:
                # a changed inheritance may cut a platform off from the starter
                setters = set() if scan.inheritance_rules else everywhere | limited.get(artifact, set())
                applies = all(literal or any(reach(configuration) <= setter for setter in setters) for configuration, literal in places)
                basis = "stated" if applies else "assumed"
        out.append((artifact, versions, follows, basis))
    return out


@dataclass(frozen=True)
class UvEstimate:
    """One uv project's lock projection for an explicit target (Plan 12.18 Task 3). Nothing is resolved or looked up."""

    module: str  # the project directory, "" for the root
    graph: UvGraph
    target: Mapping[str, str] | None
    local: frozenset[str] = frozenset()  # Python names never sent: projects, members, uv sources, non-PyPI lock packages
    public: frozenset[tuple[str, str]] = frozenset()  # (name, version) the lock records from public PyPI
    reads: Mapping[str, str] = field(default_factory=dict)  # the project and lock files this estimate read, by digest
    listed: Mapping[str, tuple[str, ...] | None] = field(default_factory=dict)  # the folders a member pattern was matched in


def _digest(read: Callable[[str], bytes], path: str) -> str:
    """A file's content sha256 now, or ``reason:<code>`` when it cannot be read: the form every bound read is kept in."""
    try:
        return hashlib.sha256(read(path)).hexdigest()
    except WorkspaceUnavailable as error:
        return f"reason:{error.reason}"


def _from_lock(path: str, lock_folder: str) -> str:
    return posixpath.relpath(posixpath.dirname(path) or ".", lock_folder or ".")


def _local_packages(lock: UvLock, lock_folder: str) -> dict[str, LockPackage]:
    """Each local package in the lock by its project file; one outside the workspace cannot be read here."""
    local = ((package.source_key.partition("=")[2], package) for package in lock.packages if package.source == "workspace")
    folders = ((normalize_selector(posixpath.join(lock_folder, folder)), package) for folder, package in local)
    return {posixpath.join(folder, UV_PROJECT): package for folder, package in folders if folder is not None}


@dataclass(frozen=True)
class _UvOptions:
    directory: str
    target: Mapping[str, str] | None
    extras: tuple[str, ...]
    groups: tuple[str, ...]


def _uv_options(text: str) -> _UvOptions | str:
    """`<dir>[,python=X.Y.Z,platform=linux|win32|darwin[,machine=M]][,extra=E][,group=G]`, or the refusal reason."""
    directory, *pairs = text.split(",")
    found: dict[str, str] = {}
    extras: list[str] = []
    groups: list[str] = []
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or key not in {"python", "platform", "machine", "extra", "group"}:
            return "dependency.uv_option_unknown"
        if key in {"extra", "group"}:
            if not _UV_NAME.fullmatch(value):
                return "dependency.uv_option_malformed"
            (extras if key == "extra" else groups).append(value)
        elif key in found:
            return "dependency.uv_option_malformed"
        else:
            found[key] = value
    if not found:
        return _UvOptions(directory, None, tuple(extras), tuple(groups))
    python, platform, machine = found.get("python", ""), found.get("platform", ""), found.get("machine", "x86_64")
    if not _UV_PYTHON.fullmatch(python) or platform not in _UV_PLATFORMS or not _UV_MACHINE.fullmatch(machine):
        return "dependency.uv_target_malformed"  # a target is a full Python version and a platform, or none at all
    return _UvOptions(directory, target_environment(python=python, platform=platform, machine=machine), tuple(extras), tuple(groups))


@dataclass
class _Reads:
    """What this session's reader has learned: verified models and definitive failures. Never an unasked-for None."""

    verified: dict[Coordinate, tuple[PomModel, str, str]] = field(default_factory=dict)  # model, sha256, source
    failed: dict[Coordinate, str] = field(default_factory=dict)
    observed: dict[Coordinate, int] = field(default_factory=dict)  # when each verified model was read, host epoch ms


def packaged_support() -> tuple[SupportRow, ...] | str:
    """The packaged official Spring support snapshot, loaded strictly; a damaged one is its stable reason, and advice says so."""
    try:
        data = resources.files("optimus_gateway").joinpath("dependency_sources/spring_support.json").read_bytes()
        return load_support(data)
    except EvidenceInvalid as error:
        return error.reason
    except OSError:
        return "support_snapshot_missing"


class DependencyService:
    """One launch's service: built beside the authenticated client and the workspace's file policy."""

    def __init__(
        self,
        *,
        client: DependencyClient,
        policy: FilePolicy,
        support: tuple[SupportRow, ...] | str,
        today: Callable[[], date],
        now: Callable[[], datetime] = lambda: datetime.now(tz=UTC),
        native: NativeChecks | None = None,
    ) -> None:
        self._client, self._policy, self._support, self._today, self._now = client, policy, support, today, now
        self._native = native

    def start(
        self,
        *,
        session_id: str | None,
        mode: ExecutionMode,
        outer_deadline: float | None = None,
        stop_requested: Callable[[], bool] | None = None,
    ) -> DependencySession | str:
        """Open one run (a turn or a `/deps` command), or the fixed reason the surface is off; nothing is sent then."""
        try:
            run = self._client.open_run(session_id=session_id, mode=mode, outer_deadline=outer_deadline, stop_requested=stop_requested)
        except DependencyStop as stop:
            return stop.reason
        session = DependencySession(run, workspace_reader(self._policy), self._support, self._today(), self._client)
        session.root_name = self._policy.root.name  # a Gradle root project without a set name is named after its folder
        session.folders = workspace_folders(self._policy)
        session.files = self._policy.names
        session.native = self._native
        return session

    def clock(self) -> float:
        """The monotonic clock run deadlines use: a `/deps` command fixes its deadline on it before it is queued."""
        return self._client.clock()

    @property
    def policy_digest(self) -> str:
        """The launch's normalized dependency policy, as a receipt binds it: a changed policy means fresh planning."""
        policy = self._client.policy
        projection = policy.projection() if policy is not None else "off"
        return hashlib.sha256(projection.encode("utf-8")).hexdigest()

    def turn(self, *, session_id: str | None, mode: ExecutionMode) -> DependencyTurn:
        """One indexed turn's dependency evidence; its run opens only when the turn needs one (Task 4)."""
        return DependencyTurn(
            start=lambda stop: self.start(session_id=session_id, mode=mode, stop_requested=stop),
            policy_digest=self.policy_digest,
            now=self._now,
        )

    def verify(self, receipt: str) -> str | None:
        """The offline approval check of a stored plan's receipt: no Gateway call (Task 4, A2), and one deadline for all of it."""
        if self._native is not None and NATIVE_INPUT in receipt:
            self._native.forget_times()  # the first report checked reads its tool in full, and the others can rest on that
        stop_at = time.monotonic() + VERIFY_SECONDS
        reader = workspace_reader(self._policy)

        def check() -> None:
            if time.monotonic() >= stop_at:
                raise _OutOfTime

        def read(path: str) -> bytes:
            check()
            return reader(path)

        listed = project_reader(self._policy, read, check)

        def project(key: str) -> str:
            if not key.startswith(NATIVE_INPUT):
                return listed(key)
            return "reason:not_checked" if self._native is None else self._native.verified(key, check)

        try:
            reason = verify_receipt(receipt, read=read, policy_digest=self.policy_digest, now=self._now, project=project)
            if reason is None:
                check()  # the last read may have crossed it
        except _OutOfTime:
            reason = "dependency.check_timed_out"
        from optimus.acp.debug_trace import acp_debug_log  # for the agent-run suite's A2 evidence (Plan 12.17 Task 6)

        acp_debug_log(
            location="dependency_service.py:verify",
            message="dependency.receipt_checked",
            hypothesis_id="P1217",
            data=lambda: {"receipt_id": receipt_id(receipt), "reason": reason},
        )
        return reason


def _with_reports[**P](
    operation: Callable[Concatenate[DependencySession, P], OperationResult],
) -> Callable[Concatenate[DependencySession, P], OperationResult]:
    """An operation whose answer says when a kept native report may exist and could not be used, so nobody runs the check again for it."""

    @functools.wraps(operation)
    def answer(self: DependencySession, *args: P.args, **kwargs: P.kwargs) -> OperationResult:
        self._report_unused = ""
        result = operation(self, *args, **kwargs)
        if not self._report_unused:
            return result
        return replace(result, frontier=(*result.frontier, f"a kept native report was not used: {self._report_unused}"))

    return answer


class DependencySession:
    """One run's operations. Estimates are kept per module selector and profile set for the run's lifetime."""

    def __init__(
        self,
        run: DependencyRun,
        read_file: Callable[[str], bytes],
        support: tuple[SupportRow, ...] | str,
        today: date,
        client: DependencyClient | None = None,
    ) -> None:
        self.run, self._read_file, self._support, self._today = run, read_file, support, today
        self._public_groups = client.policy.publicly_listed if client is not None and client.policy is not None else (lambda group: False)
        self._reads = _Reads()
        self._estimates: dict[tuple[str | None, frozenset[str]], Estimate | OperationResult] = {}
        self._registered: set[Coordinate] = set()
        self._names: str | None = None  # whether every local module name is registered: "ok", or why it could not be
        self._name_stops: tuple[tuple[str, str], ...] = ()  # the files the name inventory could not use
        # every workspace file the name inventory read: content sha256 or "reason:<code>", bound into every block (Task 4, A2)
        self.name_reads: Mapping[str, str] = {}
        self.root_name = ""
        # the policy's files, and how many folders it could not list; the argument is called often and may raise to stop
        self.files: Callable[[Callable[[], None]], tuple[tuple[str, ...], int]] = lambda check: ((), 0)
        self.native: NativeChecks | None = None  # the kept native reports (Plan 12.18 Task 7)
        self._reports: dict[tuple[str, str], tuple[tuple[NativeReport, ...], str]] = {}
        self._report_unused = ""  # why the answer being made could not use a kept report
        self._archives: dict[Coordinate, tuple[ArchiveFacts, str, bool] | str] = {}
        self.folders: Callable[[str], tuple[str, ...] | None] = lambda folder: None  # what a uv member pattern matches against
        # name checks run on the wave's worker threads too: one scan at a time, reused by every check asked before it began
        self._scan_lock = threading.Lock()
        self._scans_started = 0
        self._scan_finished = 0
        self._scan_reason: str | None = None
        # every module selection's file reads, by selector, for the approval receipt (Task 4); kept even when nothing is selected
        self.selection_reads: dict[str | None, Mapping[str, str]] = {}
        # each selector's ecosystem decision: the Maven selector and None, or the Gradle estimate or why there is none
        self._routes: dict[str | None, tuple[str | None, GradleEstimate | UvEstimate | OperationResult | None]] = {}
        self._probe_reads: dict[str | None, Mapping[str, str]] = {}  # the build files the decision read, bound like the rest
        # every file a Gradle selection was decided from, absent ones included: each name check reads them again, so a name
        # that became a project's after the selection is never sent (Codex CP1 blocker 1)
        self._gradle_reads: dict[str, str] = {}

    def verified_models(self) -> Mapping[Coordinate, PomModel]:
        """A read-only snapshot of the models this session verified from Central, by identity (#864 item 3)."""
        return MappingProxyType({identity: entry[0] for identity, entry in self._reads.verified.items()})

    # --- the estimate -----------------------------------------------------------------------------------------------

    def estimate(
        self, selector: str | None = None, *, phase: Phase, profiles: frozenset[str] = frozenset()
    ) -> Estimate | GradleEstimate | UvEstimate | OperationResult:
        plain, other = self._route(selector, phase)
        if other is not None:
            return other
        key = (plain, profiles)
        if key in self._estimates:
            estimate = self._estimates[key]
        else:
            estimate = self._estimate(plain, phase, profiles)
            if not (isinstance(estimate, OperationResult) and estimate.reason == "dependency.deadline"):
                self._estimates[key] = estimate  # a phase that ran out of time leaves a later phase its own attempt (Fable 4)
        # the receipt binds the build files that made this a Maven module too: a Gradle build added later changes the answer
        self.selection_reads[selector] = {**self.selection_reads.get(plain, {}), **self._probe_reads.get(selector, {})}
        return estimate

    def _route(self, selector: str | None, phase: Phase) -> tuple[str | None, GradleEstimate | UvEstimate | OperationResult | None]:
        """Which ecosystem answers ``selector``: (the Maven selector, None), or (selector, the Gradle or uv estimate or a failure).

        A module directory is Maven with a POM, Gradle with a Gradle build, uv with a `pyproject.toml` and a `uv.lock` beside
        it or at the root; with more than one it needs an ecosystem prefix. The decision's reads are bound into the receipt,
        and a decision that ran out of time is not kept."""
        if selector in self._routes:
            return self._routes[selector]
        prefix, sep, rest = (selector or "").partition(":")
        forced = prefix if sep and prefix in ECOSYSTEMS else None
        plain = (rest or None) if forced else selector
        options = _uv_options(plain or ".") if forced == "uv" else _UvOptions(plain or ".", None, (), ())
        if isinstance(options, str):
            return selector, failed("inventory", options)
        directory = normalize_selector(options.directory or ".")
        if directory is None:  # an unusable plain selector keeps the Maven selection's own refusal
            return plain, failed("inventory", "module_unavailable") if forced in ("gradle", "uv") else None
        reads: dict[str, str] = {}
        try:
            with self.run.charged(phase) as check:

                def read(path: str) -> bytes | None:
                    check()
                    try:
                        data = self._read_file(path)
                    except WorkspaceUnavailable as error:
                        reads[path] = f"reason:{error.reason}"
                        return None
                    reads[path] = hashlib.sha256(data).hexdigest()
                    return data

                builds = {path: read(path) for path in (posixpath.join(directory, name) for name in GRADLE_BUILDS)}
                pom = posixpath.join(directory, "pom.xml")
                read(pom)
                project = posixpath.join(directory, UV_PROJECT)
                locks = tuple(dict.fromkeys((posixpath.join(directory, UV_LOCK), UV_LOCK)))
                uv_files = {path: read(path) for path in dict.fromkeys((project, UV_PROJECT, *locks))}
                present = {
                    "gradle": any(reads[path] != "reason:missing" for path in builds),
                    "maven": reads[pom] != "reason:missing",
                    "uv": reads[project] != "reason:missing" and any(reads[path] != "reason:missing" for path in locks),
                }
                chosen = forced or next(iter([name for name in ECOSYSTEMS if present[name]] or ["maven"]))
                route: tuple[str | None, GradleEstimate | UvEstimate | OperationResult | None]
                if forced is None and sum(present.values()) > 1:
                    shown = directory or "."
                    route = (
                        selector,
                        failed(
                            "inventory", "ecosystem_ambiguous", options=tuple(f"{name}:{shown}" for name in ECOSYSTEMS if present[name])
                        ),
                    )
                elif chosen == "maven":
                    route = plain, None
                elif chosen == "uv":
                    route = selector, self._uv(directory, project, locks, uv_files, read, check, reads, options)
                else:
                    route = selector, self._gradle(directory, builds, read, check, reads)
        except DependencyStop as stop:
            if stop.reason == "dependency.deadline":
                return selector, failed("inventory", stop.reason)
            route = selector, failed("inventory", stop.reason)
        self._probe_reads[selector] = reads
        if isinstance(route[1], GradleEstimate):
            self._gradle_reads = {**reads, **self._gradle_reads}  # two selections that disagree keep the first: the check stops
        if route[1] is not None:
            self.selection_reads[selector] = reads
        self._routes[selector] = route
        return route

    def _gradle(
        self,
        directory: str,
        builds: Mapping[str, bytes | None],
        read: Callable[[str], bytes | None],
        check: Callable[[], None],
        reads: Mapping[str, str],
    ) -> GradleEstimate | OperationResult:
        """One Gradle module from its build file, the root catalog and its lock; nothing is looked up."""
        usable = {path: data for path, data in builds.items() if data is not None}
        if len(usable) > 1:
            return failed("inventory", "gradle_build_files_ambiguous")
        if not usable:  # none there, or present but the file policy would not read it
            missing = all(reads[path] == "reason:missing" for path in builds)
            return failed("inventory", "gradle_build_missing" if missing else "gradle_build_unavailable")
        ((path, data),) = usable.items()
        if directory and (refused := self._nested_settings(directory, read, reads)) is not None:
            return failed("inventory", refused)
        limits: list[str] = []
        catalog, raw = None, read(GRADLE_CATALOG)
        if raw is not None:
            check()
            try:
                catalog = parse_catalog(raw)
            except GradleRejected as error:
                limits.append(f"catalog {GRADLE_CATALOG}: {error.reason}")
        elif reads[GRADLE_CATALOG] != "reason:missing":  # present but unusable: a visible limit, never silence
            limits.append(f"catalog {GRADLE_CATALOG}: {reads[GRADLE_CATALOG].removeprefix('reason:')}")
        lock, lock_path = None, posixpath.join(directory, GRADLE_LOCK)
        raw = read(lock_path)
        if raw is not None:
            check()
            try:
                lock = parse_lockfile(raw)
            except GradleRejected as error:
                limits.append(f"lock {lock_path}: {error.reason}")
        elif reads[lock_path] != "reason:missing":
            limits.append(f"lock {lock_path}: {reads[lock_path].removeprefix('reason:')}")
        check()
        try:
            scan = scan_build(path, data, catalog)
        except GradleRejected as error:
            return failed("inventory", error.reason)
        return GradleEstimate(directory, scan, lock, tuple(limits))

    def _nested_settings(self, directory: str, read: Callable[[str], bytes | None], reads: Mapping[str, str]) -> str | None:
        """A nested build's own settings name local projects too (Fable CP1 minor 1), in the selected folder or any above it
        (Codex CP1 blocker 1): register them before any send, or the reason the estimate is refused when they cannot be
        read. The root's own settings belong to the name inventory."""
        while directory:
            paths = [posixpath.join(directory, name) for name in GRADLE_SETTINGS]
            data = {settings: read(settings) for settings in paths}
            present = [settings for settings in paths if reads[settings] != "reason:missing"]
            if len(present) > 1 or (present and data[present[0]] is None):
                return "gradle_nested_settings_unavailable"
            if present:
                parsed = parse_settings(data[present[0]] or b"")
                if parsed.unknown is not None:
                    return f"gradle_nested_settings_{parsed.unknown}"
                self.run.register_local_names(parsed.names(posixpath.basename(directory)))
            directory = posixpath.dirname(directory)
        return None

    def _uv(
        self,
        directory: str,
        project_path: str,
        locks: tuple[str, ...],
        files: Mapping[str, bytes | None],
        read: Callable[[str], bytes | None],
        check: Callable[[], None],
        reads: Mapping[str, str],
        options: _UvOptions,
    ) -> UvEstimate | OperationResult:
        """One uv project from its own `pyproject.toml` and the nearest `uv.lock`; nothing is resolved or looked up."""
        project_data = files[project_path]
        if project_data is None:
            return failed(
                "inventory",
                "dependency.uv_project_missing" if reads[project_path] == "reason:missing" else "dependency.uv_project_unavailable",
            )
        lock_path = next((path for path in locks if reads[path] != "reason:missing"), None)
        if lock_path is None:
            return failed("inventory", "dependency.uv_lock_missing")
        lock_data = files[lock_path]
        if lock_data is None:
            return failed("inventory", "dependency.uv_lock_unavailable")
        check()
        try:
            folder = posixpath.dirname(lock_path)
            project = parse_pyproject(project_data, folder=_from_lock(project_path, folder))
            lock = parse_uv_lock(lock_data)
            # the root's and every workspace member's own names are local too, whatever the lock says of them; a project
            # file that is there and cannot be used stops every PyPI send (Codex CP1 blocker 2)
            bound = {project_path: reads[project_path], lock_path: reads[lock_path]}
            local = set(project.local_names)
            projects = {project_path: project}
            workspace_root = posixpath.join(folder, UV_PROJECT)
            packages = _local_packages(lock, folder)

            def take(paths: Iterable[str]) -> None:
                for path in sorted(set(paths) - bound.keys()):
                    check()
                    data = files[path] if path in files else read(path)
                    bound[path] = reads[path]
                    if data is None:
                        continue
                    try:
                        projects[path] = parse_pyproject(data, names_only=True, folder=_from_lock(path, folder))
                    except UvRejected:
                        bound[path] = "reason:unusable"
                        continue
                    local.update(projects[path].local_names)

            take({UV_PROJECT, workspace_root, *packages})
            base = projects.get(workspace_root)
            listed: dict[str, tuple[str, ...] | None] = {}
            declared = self._declared_members(base, folder, listed)
            take(declared or ())
            # uv takes its settings, indexes included, from a `uv.toml` beside the lock, or from the nearest one or `[tool.uv]`
            # above when the project has no such table; what those say is not read
            above, elsewhere = folder, False
            while not elsewhere:
                beside, settings = posixpath.join(above, UV_PROJECT), posixpath.join(above, "uv.toml")
                take({beside})
                read(settings)
                bound[settings] = reads[settings]
                configured = beside in projects and projects[beside].configured
                elsewhere = reads[settings] != "reason:missing" or configured and above != folder
                if configured or not above:
                    break
                above = posixpath.dirname(above)
            check()
            locked = {path for path, package in packages.items() if package.name in lock.members}
            if base is not None:
                # Keep the root sources for comparing the lock's declared members. Only current, verified members can
                # use a workspace index to resolve an otherwise unknown source.
                verified = locked & declared if declared is not None else set()
                projects |= {
                    path: projects[path].under(base, inherit_indexes=path in verified and projects[path].name == packages[path].name)
                    for path in locked & projects.keys()
                }
            asking = [projects[path] for path in {project_path, *packages} & projects.keys()]
            targets = (normalize_selector(posixpath.join(folder, path)) for path in open_paths(base or projects[project_path], asking))
            take(posixpath.join(path, UV_PROJECT) for path in targets if path is not None)
            graph = project_lock(
                lock,
                projects[project_path],
                member=project.name,
                target=options.target,
                extras=options.extras,
                groups=options.groups,
                workspace=tuple(
                    (package, projects[path]) for path, package in packages.items() if path in projects and path != project_path
                ),
                settled=base,
                beside={_from_lock(path, folder): item for path, item in projects.items()},
            )
            local_packages = sum(package.source == "workspace" for package in lock.packages)
            if len(packages) != local_packages or packages.keys() - projects.keys():  # outside the workspace, or not there:
                # what they declare now cannot be read
                graph = replace(graph, unchecked=tuple(dict.fromkeys((*graph.unchecked, "outside_packages"))))
            if elsewhere:
                graph = replace(graph, unchecked=tuple(dict.fromkeys((*graph.unchecked, "resolution_settings"))))
            for path in (declared or set()) - projects.keys():  # uv refuses a member's folder without a usable project file,
                above, name = posixpath.split(posixpath.dirname(path))  # but passes over one that is not there, or hidden
                inside = self._inside(above, listed)
                if inside is None or name in inside and not (name.startswith(".") and reads[path] == "reason:missing"):
                    declared = None
            if declared is None:  # a member that is not in the lock may have a name the lock takes from PyPI
                graph = replace(graph, unchecked=(*graph.unchecked, "workspace_members"))
            elif (declared & projects.keys()) - {workspace_root} != locked - {workspace_root}:
                graph = replace(graph, stale=tuple(dict.fromkeys((*graph.stale, "members_changed"))))
        except UvRejected as error:
            return uv_failed("inventory", error)
        local |= {package.name for package in lock.packages if not package.public}
        public = {(package.name, package.version) for package in lock.packages if package.public and package.version}
        return UvEstimate(directory, graph, options.target, frozenset(local), frozenset(public), bound, listed)

    def _inside(self, folder: str, listed: dict[str, tuple[str, ...] | None]) -> tuple[str, ...] | None:
        """One listing of a folder for the whole estimate: the one compared before a send (Codex CP1 seventh review, 1)."""
        if folder not in listed:
            listed[folder] = self.folders(folder)
        return listed[folder]

    def _declared_members(self, root: UvProject | None, lock_folder: str, listed: dict[str, tuple[str, ...] | None]) -> set[str] | None:
        """The project files the workspace root may take as members now, or None when that cannot be established; each folder
        a pattern is matched in is added to ``listed`` (Codex CP1 re-review, 2)."""
        # shortcut: a pattern is read for its last folder only (`packages/*`); a workspace with any other one gets no public
        # lookup, and neither does one that excludes by a pattern.
        if root is None or any(set(pattern) & set("*?[]{}") for pattern in root.workspace_excluded):
            return None
        found: set[str | None] = set()
        for pattern in root.workspace_members:
            above, _, last = pattern.rstrip("/").rpartition("/")
            folder = normalize_selector(posixpath.join(lock_folder, above))
            if folder is None or set(above) & set("*?[]{}") or set(last) & set("[]{}") or "**" in last:
                return None
            names: Iterable[str] = (last,)
            if set(last) & set("*?"):
                inside = self._inside(folder, listed)
                if inside is None:
                    return None
                names = (name for name in inside if fnmatchcase(name, last))
            found.update(normalize_selector(posixpath.join(folder, name)) for name in names)
        found -= {normalize_selector(posixpath.join(lock_folder, pattern)) for pattern in root.workspace_excluded} - {None}
        return {posixpath.join(folder, UV_PROJECT) for folder in found if folder is not None} if None not in found else None

    def _estimate(self, selector: str | None, phase: Phase, profiles: frozenset[str]) -> Estimate | OperationResult:
        try:
            with self.run.charged(phase) as check:  # the selection reads as many files as a name scan (Fable 2)

                def read(path: str) -> bytes:
                    check()
                    return self._read_file(path)

                selection = select_module(read, selector)
        except DependencyStop as stop:
            return failed("inventory", stop.reason)
        self.selection_reads[selector] = selection.reads
        if (reason := self._names_now(phase)) is None and _conflicting(selection.reads, self.name_reads):
            reason = self._names = "dependency.workspace_changed"  # the selection saw another workspace than the names did
        if selection.status != "selected" or selection.module is None:
            return failed(
                "inventory", selection.reason or "module_unavailable", options=selection.options if selection.status == "ambiguous" else ()
            )
        root = selection.module.identity
        if reason is not None:
            # another module's local parent may hold a local-only name (Codex CP2 re-review 2); the files are named
            return replace(failed("inventory", reason), frontier=tuple(f"workspace {path}: {why}" for path, why in self._name_stops))
        try:
            with self.run.charged(phase) as check:  # the selected descriptors are parsed again: each parse is timed
                if root not in self._registered:
                    self.run.register_closure((root,), dict(selection.descriptors), check=check)
                    self._registered.add(root)
                local = {}
                for identity, data in selection.descriptors.items():
                    check()
                    local[identity] = project_pom(data)
                check()  # the walk is charged as `diff`'s is: none left, none started (Fable review of 5f2fae7, 1)
                session, closure = self._walk(root, local, selection.reactor, phase, profiles)
                inventory = session.inventory(root, active_profiles=profiles)
        except DependencyStop as stop:
            return failed("inventory", stop.reason)
        models = {
            identity: f"local:{hashlib.sha256(selection.descriptors[identity]).hexdigest()}"
            for identity in local
            if identity not in selection.reactor
        }
        models.update({identity: self._reads.verified[identity][1] for identity in closure.models_read if identity in self._reads.verified})
        return Estimate(selection, inventory, closure, models, profiles, local)

    def _walk(
        self,
        root: Coordinate,
        local: Mapping[Coordinate, PomModel],
        reactor: frozenset[Coordinate],
        phase: Phase,
        profiles: frozenset[str],
    ) -> tuple[ClosureSession, ClosureResult]:
        """Walk in waves until no new model can be asked for; each wave's reads go out together."""
        pending: dict[Coordinate, str] = {}

        def read(identity: Coordinate) -> PomModel:
            if identity in reactor:
                raise ModelUnavailable(REACTOR)
            if identity in local:
                return local[identity]
            if identity in self._reads.verified:
                return self._reads.verified[identity][0]
            if identity in self._reads.failed:
                raise ModelUnavailable(self._reads.failed[identity])
            origin = self.run.model_origin(_fields(identity))
            if origin is None:
                raise ModelUnavailable(NOT_LOOKED_UP)  # asked again on the next wave, never cached
            pending[identity] = origin
            raise ModelUnavailable(_PENDING)

        session = ClosureSession(read, retry=frozenset({_PENDING}))
        result = session.walk((root,), active_profiles=profiles)
        for _ in range(MAX_WAVES):
            if not pending:
                break
            wave = dict(pending)
            pending.clear()
            learned = self._fetch_wave(wave, phase)
            session = ClosureSession(read, retry=frozenset({_PENDING}))  # a fresh session keeps the walk exact
            result = session.walk((root,), active_profiles=profiles)
            if not learned and not pending:
                break
        return session, _without_pending(result)

    def _fetch_wave(self, wave: Mapping[Coordinate, str], phase: Phase) -> bool:
        names = self._names_now(phase) if self._names is None else None  # the first scan registers names before admission

        def ready() -> None:
            self._check_names(phase)

        def one(item: tuple[Coordinate, str]) -> tuple[Coordinate, tuple[PomModel, str, str] | str]:
            identity, origin = item
            if names is not None:
                return identity, names
            try:
                # each request checks the names once it holds a slot, so one queued behind the others never uses an old scan
                reply = self.run.call(MAVEN_ROUTE, "model", _fields(identity), phase=phase, origin=origin, ready=ready)  # type: ignore[arg-type]
            except DependencyStop as stop:
                return identity, stop.reason
            return identity, _verified_model(identity, reply)

        learned = False
        with ThreadPoolExecutor(max_workers=CONCURRENT_REQUESTS) as pool:
            for identity, outcome in pool.map(one, sorted(wave.items())):
                if isinstance(outcome, str):
                    self._reads.failed[identity] = outcome
                else:
                    self._reads.verified[identity] = outcome
                    self._reads.observed[identity] = self.run.now_ms()
                    learned = True
        return learned

    def _native_reports(self, estimate: Estimate | GradleEstimate, phase: Phase) -> tuple[NativeReport, ...]:
        """The module's kept native reports that match it as it is now: one for Maven, one for each Gradle configuration. One that could
        not be read or checked leaves its reason in `_report_unused`; one that no longer matches is simply not this module's."""
        if self.native is None:
            return ()
        if isinstance(estimate, Estimate):
            assert estimate.selection.module is not None
            name, module, wanted = MAVEN_TREE, estimate.selection.module.selector, []
        else:
            locked = {name for entry in estimate.lock.entries for name in entry.configurations} if estimate.lock else set()
            wanted = [*CLASSPATHS, *sorted(locked - set(CLASSPATHS))]
            name, module = GRADLE_RESOLUTION, estimate.module
        if (name, module) not in self._reports:
            words: tuple[str, ...] = ("recipe", name, f"module={module or '.'}")
            found, unused = [], ""
            try:
                with self.run.charged(phase) as check:
                    if wanted:  # what was kept comes first, the latest before the others
                        reported = self.native.configurations(module or ".")
                        if len(reported) > MAX_NATIVE_CONFIGURATIONS:
                            unused = f"{len(reported)} configurations have one, and only the latest {MAX_NATIVE_CONFIGURATIONS} are checked"
                        wanted = list(dict.fromkeys((*reported, *wanted)))[:MAX_NATIVE_CONFIGURATIONS]
                    for command in [(*words, f"configuration={item}") for item in wanted] or [words]:
                        if (recipe := parse_recipe(command)) is None:
                            continue  # a folder name no recipe can spell, so none has run there
                        try:
                            if (report := self.native.report(recipe, check)) is not None:
                                found.append(report)
                        except NativeUnavailable as refused:
                            if refused.reason == "store_unread":
                                raise  # each try would wait for it again
                            unused = str(refused)
                    seen = estimate.selection.reads if isinstance(estimate, Estimate) else self._gradle_reads
                    if found and any(_digest(self._read_file, path) != digest for path, digest in seen.items()):
                        found, unused = [], "the workspace has changed since this answer's own files were read"
            except NativeUnavailable as refused:
                unused = str(refused)
            except DependencyStop:
                self._report_unused = "there was no time to check it"  # not remembered: a later phase may look again
                return ()
            found.sort(key=lambda report: report.configuration)  # one order, whenever each was made
            self._reports[name, module] = tuple(found), unused
        reports, self._report_unused = self._reports[name, module]
        return reports

    # --- the eight operations ---------------------------------------------------------------------------------------

    @_with_reports
    def inventory(self, selector: str | None = None, *, phase: Phase) -> OperationResult:
        estimate = self.estimate(selector, phase=phase)
        if isinstance(estimate, OperationResult):
            return estimate
        if isinstance(estimate, GradleEstimate):
            result = gradle_inventory_result(estimate.module, estimate.scan, estimate.lock)
            result = replace(result, frontier=(*result.frontier, *estimate.limits))
            reports = self._native_reports(estimate, phase)
            return gradle_inventory(result, reports) if reports else result
        if isinstance(estimate, UvEstimate):
            return uv_inventory_result(estimate.graph)
        if isinstance(estimate.inventory, FrontierStop):
            return failed("inventory", estimate.inventory.reason)
        assert estimate.selection.module is not None
        result = inventory_result(estimate.inventory, estimate.selection.module.selector)
        for report in self._native_reports(estimate, phase):
            result = maven_inventory(result, estimate.inventory, report)
        return _with_stops(result, estimate.selection)

    @_with_reports
    def why(self, group: str, artifact: str, selector: str | None = None, *, phase: Phase) -> OperationResult:
        estimate = self.estimate(selector, phase=phase)
        if isinstance(estimate, OperationResult):
            return replace(estimate, operation="why")
        if isinstance(estimate, GradleEstimate):
            reports = self._native_reports(estimate, phase)
            return gradle_why(reports, group, artifact) if reports else native_only_result("why")
        if isinstance(estimate, UvEstimate):
            if group != UV_GROUP:
                return failed("why", "dependency.uv_names_use_the_pypi_group")
            return uv_why_result(estimate.graph, artifact)
        result = why_result(estimate.closure, group, artifact)
        for report in self._native_reports(estimate, phase):
            result = maven_why(result, report, group, artifact)
        return result

    @_with_reports
    def conflicts(self, selector: str | None = None, *, phase: Phase) -> OperationResult:
        estimate = self.estimate(selector, phase=phase)
        if isinstance(estimate, OperationResult):
            return replace(estimate, operation="conflicts")
        if isinstance(estimate, GradleEstimate):
            reports = self._native_reports(estimate, phase)
            return gradle_conflicts(reports) if reports else native_only_result("conflicts")
        if isinstance(estimate, UvEstimate):
            return uv_conflicts_result(estimate.graph)
        for report in self._native_reports(estimate, phase):
            return maven_conflicts(estimate.closure, report)
        return conflicts_result(estimate.closure)

    def diff(
        self,
        group: str = "",
        artifact: str = "",
        version: str = "",
        selector: str | None = None,
        *,
        phase: Phase,
        against: str | None = None,
    ) -> OperationResult:
        """The estimate with ``group:artifact`` managed at ``version`` in the selected module, against the current one; or,
        with ``against``, two uv lock projections of one project (the plan's `lock` cell, Codex CP1 major 5)."""
        if against is not None:
            return self._diff_locks(selector, against, phase)
        estimate = self.estimate(selector, phase=phase)
        if isinstance(estimate, OperationResult):
            return replace(estimate, operation="diff")
        if isinstance(estimate, GradleEstimate):
            return native_only_result("diff")
        if isinstance(estimate, UvEstimate):
            # a changed version is an unlocked graph: nothing is resolved here, so the answer is `unknown` (plan operation table)
            return replace(failed("diff", "dependency.uv_relock_required"), labels=("unknown: a changed version needs a relock",))
        try:
            check_version(version)
            coordinate(group, artifact, version)
        except CoordinateRejected:
            return failed("diff", "change_outside_the_coordinate_grammar")
        candidate = self._candidate(estimate, coordinate(group, artifact, version), phase)
        if isinstance(candidate, str):
            return failed("diff", candidate)
        after, change, models = candidate
        return replace(diff_result(estimate.closure, after, change), extra_models=models)

    def _candidate(self, estimate: Estimate, target: Coordinate, phase: Phase) -> tuple[ClosureResult, str, dict[str, str]] | str:
        """The estimate with ``target``'s version changed where the workspace declares it, what was changed, and the digest of every
        published POM that candidate rests on; or the reason there is none. The estimate's parsed descriptors are used: nothing is parsed again here."""
        chain = [(identity, estimate.local[identity]) for identity in (estimate.root, *estimate.selection.parents)]
        found = candidate_change(chain, estimate.inventory, target)
        if isinstance(found, str):
            return found
        changed, change = found
        try:
            with self.run.charged(phase):  # the candidate walk spends the allowance; none left, none started (Codex CP2 5th 1)
                local = {**estimate.local, **changed}
                session, after = self._walk(estimate.root, local, estimate.selection.reactor, phase, estimate.profiles)
        except DependencyStop as stop:
            return stop.reason
        # an active profile may still set another version: then this is no candidate for the change that was asked about
        inventory = session.inventory(estimate.root, active_profiles=estimate.profiles)
        declared = [d for d in inventory.declarations if d.stop is None] if isinstance(inventory, Inventory) else []
        chosen = {node.version for node in after.nodes if node.key == target.key}
        if (chosen and target.version not in chosen) or any(
            d.version not in (None, target.version) for d in declared if (d.group, d.artifact) == target.key
        ):
            return "change_not_effective"
        reads = self._reads.verified
        return after, change, {str(identity): reads[identity][1] for identity in after.models_read if identity in reads}

    def _diff_locks(self, selector: str | None, against: str, phase: Phase) -> OperationResult:
        """Two locks of one project, or one lock for two targets or selections. Nothing is resolved, so nothing else compares."""
        sides = []
        for side in (selector, against):
            estimate = self.estimate(side, phase=phase)
            if isinstance(estimate, OperationResult):
                return replace(estimate, operation="diff")
            if not isinstance(estimate, UvEstimate):
                return failed("diff", "dependency.uv_locks_not_comparable")
            sides.append(estimate.graph)
        if sides[0].root.name != sides[1].root.name:
            return failed("diff", "dependency.uv_locks_not_comparable")
        return uv_diff_result(*sides)

    def compatibility(
        self, selector: str | None = None, *, phase: Phase, boot: str | None = None, starters: tuple[str, ...] = ()
    ) -> OperationResult:
        return self._advice("compatibility", selector, phase, boot, starters, False, False)

    def advice(
        self,
        selector: str | None = None,
        *,
        phase: Phase,
        boot: str | None = None,
        starters: tuple[str, ...] = (),
        allow_prerelease: bool = False,
        allow_unsupported: bool = False,
        group: str = "",
        artifact: str = "",
        version: str = "",
    ) -> OperationResult:
        """The Spring Cloud advice, with what a change would affect in the project: ``group:artifact`` moved to ``version``, or with
        none named, the recommended Cloud BOM when the module imports another version of it."""
        try:
            target = coordinate(group, artifact, version) if group or artifact or version else None
        except CoordinateRejected:
            return failed("advice", "change_outside_the_coordinate_grammar")
        return self._advice("advice", selector, phase, boot, starters, allow_prerelease, allow_unsupported, target)

    def _advice(
        self,
        operation: Any,
        selector: str | None,
        phase: Phase,
        boot: str | None,
        starters: tuple[str, ...],
        prerelease: bool,
        unsupported: bool,
        target: Coordinate | None = None,
    ) -> OperationResult:
        if isinstance(self._support, str):
            support: tuple[SupportRow, ...] = ()
        else:
            support = self._support
        estimate = self.estimate(selector, phase=phase)
        if isinstance(estimate, OperationResult):
            return replace(estimate, operation=operation)
        if isinstance(estimate, UvEstimate):
            uv_answer = _uv_support(operation, estimate)
            return uv_answer if target is None else self._with_impact(uv_answer, estimate, target, phase)
        if isinstance(estimate, GradleEstimate):
            base = gradle_baseline(estimate.scan)  # the build file's own Boot plugin or platform, toolchain and Cloud platform
        elif isinstance(estimate.inventory, FrontierStop):
            return failed(operation, estimate.inventory.reason)
        else:
            base = baseline(estimate.inventory)
        if boot is not None and boot != base.boot:
            try:
                base = Baseline(base.java, base.java_property, check_version(boot), None, base.cloud, alternate=True)
            except CoordinateRejected:
                return failed(operation, "boot_outside_the_coordinate_grammar")
        initializr = self._spring(base.boot, phase) if base.boot else Observed("not_looked_up", reason="no_boot_baseline")
        publication = self._cloud_publication(phase, initializr, base.boot, support)
        result = advise_cloud(
            base,
            starters=starters,
            initializr=initializr,
            publication=publication,
            rows=support,
            today=self._today,
            allow_prerelease=prerelease,
            allow_unsupported=unsupported,
        )
        out = facts_result(operation, result)
        if isinstance(estimate, GradleEstimate):  # never the POM estimate's label on a Gradle answer
            out = replace(out, labels=tuple(GRADLE_LABEL if label == STATIC_LABEL else label for label in out.labels))
        if isinstance(self._support, str):
            out = replace(out, frontier=(*out.frontier, f"support snapshot unavailable ({self._support})"))
        if operation == "advice" and target is None and result.status == "recommended" and isinstance(estimate, Estimate) and base.cloud:
            target = result.candidate if result.candidate and result.candidate.version != base.cloud else None
        if target is not None:
            out = self._with_impact(out, estimate, target, phase)
        # the notes come last: they spend and show only what the advice and its impact left (Codex Task 8 review 1)
        return self._with_release_notes(out, estimate, base, target, phase) if operation == "advice" else out

    # --- release notes (Plan 12.18 Task 8, case 3) -----------------------------------------------------------------

    def _with_release_notes(
        self, out: OperationResult, estimate: Estimate | GradleEstimate, base: Baseline, target: Coordinate | None, phase: Phase
    ) -> OperationResult:
        """``out`` with what the declared Boot starters' own POMs say about their deprecation, as far as there is room."""
        starters, limits = self._note_starters(estimate, base, target)
        notes = release_notes(starters[:MAX_STARTERS], lambda wanted: self._note_reads(wanted, phase), self.run.now_ms())
        if len(starters) > MAX_STARTERS:
            limits.append(f"release notes: only the first {MAX_STARTERS} of {len(starters)} starter POMs were read")
        if isinstance(estimate, GradleEstimate) and (starters or limits or base.boot) and _unread_lines(estimate.scan):
            limits.append("release notes: the build file has lines that could not be read; a starter there has no note")
        if not notes and not limits:
            return replace(out, notes_complete=True)

        def shown(kept: list[Note]) -> OperationResult:
            left = len(notes) - len(kept)
            room = [f"release notes: {left} of {len(notes)} left out: the answer has no room for them"] if left else []
            return replace(
                out,
                status="partial" if out.status == "ok" and (limits or room or any(note.unknown for note in kept)) else out.status,
                rows=(*out.rows, *(note.row for note in kept)),
                citations=merged_citations((*out.citations, *(source for note in kept for source in note.citations))),
                frontier=(*out.frontier, *limits, *room),
                notes_complete=not limits and not room,
                extra_models={**out.extra_models, **{name: sha for note in kept for name, sha in note.models}},
            )

        for count in range(len(notes), -1, -1):
            if fits(found := shown(list(notes[:count])), RESULT_MAX_BYTES):
                return found
        # not even the notice fits: the advice stands as it was, marked partial when that costs none of its rows
        out = replace(out, notes_complete=False)
        marked = replace(out, status="partial" if out.status == "ok" else out.status)
        return marked if fits(marked, RESULT_MAX_BYTES) else out

    def _note_starters(
        self, estimate: Estimate | GradleEstimate, base: Baseline, target: Coordinate | None
    ) -> tuple[list[Coordinate], list[str]]:
        """The declared Boot starters at the version an asked change gives them, then at each version the module's evidence supports;
        and the limits of that evidence. A move of the Boot parent or BOM moves the starters that state no version of their own."""
        declared: list[_Starter]
        if isinstance(estimate, GradleEstimate):
            declared = _gradle_starters(estimate)
        else:
            assert isinstance(estimate.inventory, Inventory)
            declared = [
                (item.artifact, {item.version}, item.stop is None and item.declared_version is None, None)
                for item in estimate.inventory.declarations
                if eligible(item.group, item.artifact)  # one that could not be read has no version, and is counted
            ]
        asked: set[Coordinate] = set()
        used: set[Coordinate] = set()
        unversioned: set[str] = set()
        for artifact, versions, follows, _ in declared:
            moves = {(BOOT_GROUP, artifact)} | ({(BOOT_GROUP, BOOT_PARENT), (BOOT_GROUP, BOOT_BOM)} if follows else set())
            if target is not None and target.key in moves:
                asked.add(Coordinate(BOOT_GROUP, artifact, target.version))
            # another Boot baseline the caller asked about stands in for the module's own
            for version in {base.boot} if follows and base.alternate else versions:
                try:
                    used.add(coordinate(BOOT_GROUP, artifact, version or ""))
                except CoordinateRejected:
                    unversioned.add(artifact)
        limits = [f"release notes: {len(unversioned)} starter(s) without a readable version were not read"] if unversioned else []
        rests = {basis for *_, follows, basis in declared if not (follows and base.alternate)}
        if "stated" in rests:
            limits.append(
                "release notes: without a lock entry, a starter is read at the version the build file states; Gradle may select another"
            )
        if "assumed" in rests:
            limits.append(
                "release notes: the build file gives a starter no version; it is read at the Boot version the file names, "
                "as an example of that release and not as the version in use"
            )
        return [*sorted(asked), *sorted(used - asked)], limits

    def _note_reads(self, wanted: list[Coordinate], phase: Phase) -> dict[Coordinate, NoteRead | str]:
        wave = {}
        for identity in wanted:
            if identity not in self._reads.verified and identity not in self._reads.failed:
                origin = self.run.model_origin(_fields(identity))
                if origin is not None:
                    wave[identity] = origin
        if wave:
            self._fetch_wave(wave, phase)
        out: dict[Coordinate, NoteRead | str] = {}
        for identity in wanted:
            if identity in self._reads.verified:
                model, sha256, _source = self._reads.verified[identity]
                out[identity] = NoteRead(model.description, model.description_unusable, sha256, self._reads.observed[identity])
            else:
                out[identity] = self._reads.failed.get(identity, NOT_LOOKED_UP)
        return out

    # --- impact on the project (Plan 12.18 Task 5, C1) ----------------------------------------------------------------

    def _with_impact(
        self, out: OperationResult, estimate: Estimate | GradleEstimate | UvEstimate, target: Coordinate, phase: Phase
    ) -> OperationResult:
        """``out`` with the impact rows after its own, so a cut answer loses impact first, and every limit in its frontier."""
        limits: list[str] = []
        found = OperationResult(out.operation, "ok")
        try:
            found = self._impact(estimate, target, phase, limits)
        except DependencyStop as stop:
            limits.append(f"not finished ({stop.reason})")
        return replace(
            out,
            status="partial" if limits else out.status,
            rows=(*out.rows, *found.rows),
            frontier=(*out.frontier, *(f"impact {limit}" for limit in limits)),
            labels=(*out.labels, IMPACT_LABEL),
            coverage={**out.coverage, **found.coverage},
            extra_inputs=found.extra_inputs,
            extra_models={**out.extra_models, **found.extra_models},
        )

    def _impact(
        self, estimate: Estimate | GradleEstimate | UvEstimate, target: Coordinate, phase: Phase, limits: list[str]
    ) -> OperationResult:
        empty = OperationResult("advice", "ok")
        if not isinstance(estimate, Estimate):
            limits.append("not available: only a Maven module is estimated")
            return empty
        stop_at = self.run.clock() + IMPACT_SECONDS
        candidate = self._candidate(estimate, target, phase)
        if isinstance(candidate, str):
            limits.append(f"not available ({candidate})")
            return empty
        after, change, models = candidate
        empty = replace(empty, extra_models=models)
        rows = (based(f"impact of: {change}", "declared"),)
        stops, conflicts = len(estimate.closure.frontier), len(estimate.closure.conflicts)
        if stops or conflicts:
            limits.append(f"the current estimate has {stops} stop(s) and {conflicts} conflict(s): what is below them is not compared")
        # what the static walk leaves out on either side, a profile's own dependencies say, may be what the change alters
        if left_out := sorted({*estimate.closure.notes, *after.notes}):
            limits.append(f"the estimates leave out {len(left_out)} thing(s) a real build may use, such as {left_out[0]}")
        if fresh := [found for found in after.conflicts if found not in estimate.closure.conflicts]:
            limits.append(f"the candidate has {len(fresh)} new conflict(s): what is below them is not compared")
        # a stop the candidate adds, wherever it sits, may hide what is below it: an artifact missing there is not known to be removed
        known = set(estimate.closure.frontier)
        added = dict.fromkeys(f"candidate stop {stop.reason}: {stop.subject}" for stop in after.frontier if stop not in known)
        limits += list(added)[:_LISTED]
        declared = estimate.inventory.declarations if isinstance(estimate.inventory, Inventory) else ()
        if scopes := sorted({d.scope for d in declared if (d.group, d.artifact) == target.key and d.scope not in ("compile", "runtime")}):
            limits.append(
                f"{target.group}:{target.artifact} is declared with scope {' and '.join(scopes)}: only the runtime path is compared"
            )
        changed = self._changed(estimate.closure, after, bool(added))
        if not changed:
            said = "no changed artifact was identified" if limits else "this change alters no artifact of the runtime path"
            return replace(empty, rows=(*rows, based(f"impact: {said}", "estimate")))  # two estimates were compared
        assert estimate.selection.module is not None
        folder = posixpath.dirname(estimate.selection.module.path)
        project = self._project_uses(folder, phase, limits)
        if project is None:
            return replace(empty, rows=rows)
        sources, configs, inputs, read = project
        with self.run.charged(phase) as check:
            imported = imported_groups(sources, {group for group, _ in changed}, check)
        classified = {edge.target.key for edge in (*estimate.closure.edges, *after.edges) if edge.classifier}
        # the graph keeps one edge where the module declares the plain JAR too
        classified |= {(entry.group, entry.artifact) for entry in declared if entry.classifier}
        classified &= changed.keys()
        if classified:
            limits.append(f"{len(classified)} changed artifact(s) used with a classifier: only the main JAR is compared")
        # an artifact whose group the project imports from comes first
        ordered = sorted(changed.items(), key=lambda item: (item[0][0] not in imported, item[0]))
        changes, archives = self._compared(ordered, phase, stop_at, limits)
        with self.run.charged(phase) as check:
            impact = assess(changes, sources, configs, folder, check)
        return replace(
            empty,
            rows=(*rows, *impact_rows(impact)),
            coverage={"impact files read": read, "impact JARs": len(archives)},
            extra_inputs=inputs,
            extra_models={**models, **archives},
        )

    def _changed(
        self, before: ClosureResult, after: ClosureResult, uncertain: bool
    ) -> dict[tuple[str, str], tuple[str | None, str | None]]:
        """Each artifact whose estimated version changes: its version on each side, None where it is absent, or a marker outside the
        version grammar where no one version is known. An artifact with no JAR (a `pom`) is left out."""
        old, new = _versions(before), _versions(after)

        def one(versions: set[str], absent: str | None) -> str | None:
            return absent if not versions else next(iter(versions)) if len(versions) == 1 else _SEVERAL

        found: dict[tuple[str, str], tuple[str | None, str | None]] = {}
        for key in sorted({*old, *new}):
            was, now = old.get(key, set()), new.get(key, set())
            models = [self._reads.verified.get(coordinate(*key, version)) for version in was | now]
            if was != now and not all(entry is not None and entry[0].packaging == "pom" for entry in models):
                found[key] = one(was, None), one(now, _HIDDEN if uncertain else None)
        return found

    def _project_uses(
        self, selected: str, phase: Phase, limits: list[str]
    ) -> tuple[list[SourceFile], list[ConfigFile], dict[str, str], int] | None:
        """The project's Java imports and Spring configuration keys, read through the file policy within a file and a time limit; the
        receipt input that stands for them; and how many were read. None when the files could not be listed in time."""
        sources: list[SourceFile] = []
        configs: list[ConfigFile] = []
        seen: dict[str, str] = {}
        unread: Counter[str] = Counter()
        with self.run.charged(phase) as check:
            stop_at = self.run.clock() + IMPACT_READ_SECONDS

            def listing() -> None:
                check()
                if self.run.clock() >= stop_at:
                    raise _OutOfTime

            try:
                files = project_files(*self.files(listing), selected, listing)
            except _OutOfTime:
                limits.append(f"the project's files could not be listed in {IMPACT_READ_SECONDS:g} s: none was looked at")
                return None
            for number, path in enumerate(files.names):
                check()
                if number >= IMPACT_FILES or self.run.clock() >= stop_at:
                    limits.append(f"project files looked at: {number} of {len(files.names)}")
                    break
                try:
                    data = self._read_file(path)
                except WorkspaceUnavailable as error:
                    unread[error.reason] += 1
                    seen[path] = f"reason:{error.reason}"
                    continue
                seen[path] = hashlib.sha256(data).hexdigest()
                text = data.decode("utf-8", "replace")
                if path.endswith(".java"):
                    sources.append(read_java(path, files.module(path), text))
                elif isinstance(found := read_config(path, files.module(path), text), str):
                    unread[f"configuration {found}"] += 1
                else:
                    configs.append(found)
            digest = files.digest(seen, check)
        limits += [f"{count} project file(s) not read ({reason})" for reason, count in sorted(unread.items())]
        if odd := sum(file.unread for file in sources):
            limits.append(f"{odd} import(s) in a form that is not read")
        if long := sum(file.unread for file in configs):
            limits.append(f"{long} configuration key(s) too long to be a property's")
        if elsewhere := sum(map(imports_config, configs)):
            limits.append(f"{elsewhere} configuration file(s) import others, which are not looked at")
        if files.other:
            limits.append(f"{files.other} Kotlin, Groovy or Scala file(s) not looked at")
        if files.unlisted:
            limits.append(f"{files.unlisted} folder(s) could not be listed")
        read = sum(not found.startswith("reason:") for found in seen.values())
        return sources, configs, {f"{PROJECT_FILES}{len(seen)}/{selected}": digest}, read

    def _compared(
        self,
        changed: Sequence[tuple[tuple[str, str], tuple[str | None, str | None]]],
        phase: Phase,
        stop_at: float,
        limits: list[str],
    ) -> tuple[list[ArtifactChange], dict[str, str]]:
        """Each changed artifact with both releases' JAR facts, and the SHA-256 of every JAR used."""
        markers = (None, _SEVERAL, _HIDDEN)
        wanted = [coordinate(*key, v) for key, sides in changed[:IMPACT_ARTIFACTS] for v in sides if v not in markers and v is not None]
        with ThreadPoolExecutor(max_workers=_JARS_AT_ONCE) as pool:
            replies = dict(zip(wanted, pool.map(lambda identity: self._archive(identity, phase, stop_at), wanted), strict=True))

        def side(key: tuple[str, str], version: str | None) -> ArchiveFacts | str | None:
            if version is None or version in markers:
                return version
            found = replies.get(coordinate(*key, version), "past the artifact limit")
            return found if isinstance(found, str) else found[0]

        changes: list[ArtifactChange] = []
        left_out: list[str] = []
        for key, (was, now) in changed:
            old, new = side(key, was), side(key, now)
            changes.append(
                ArtifactChange(
                    ":".join(key), was, now, old if isinstance(old, ArchiveFacts) else None, new if isinstance(new, ArchiveFacts) else None
                )
            )
            if reason := next((found for found in (old, new) if isinstance(found, str)), None):
                left_out.append(f"{':'.join(key)} ({reason})")
        if left_out:
            more = len(left_out) - _LISTED
            limits.append(f"not compared: {', '.join(left_out[:_LISTED])}" + (f" and {more} more" if more > 0 else ""))
        partly = [line for change in changes for line in gaps(change)]
        limits += partly[:_LISTED] + ([f"{len(partly) - _LISTED} more JAR(s) read in part"] if len(partly) > _LISTED else [])
        read = {identity: found for identity, found in replies.items() if not isinstance(found, str)}
        limits += [
            f"{identity}: Central now serves another JAR; the one recorded first was compared" for identity in read if read[identity][2]
        ]
        return changes, {f"jar:{identity}": found[1] for identity, found in read.items()}

    def api_versions(self, path: str, names: Iterable[str]) -> tuple[set[str], dict[str, str]]:
        """What the JARs this run has already read say of the dotted ``names`` a file at ``path`` would import (#258): those in the
        version its module's estimate selects, and those only another version of the same artifact has, each with where. The rest are
        not decided. Top-level types only: the facts hold neither members nor nested types, so a name inside a type is not decided."""
        modules = [
            (posixpath.dirname(estimate.selection.module.path), estimate)
            for estimate in self._estimates.values()
            if isinstance(estimate, Estimate) and estimate.selection.module is not None
        ]
        owner = self._owning_module(path)
        selected: dict[tuple[str, str], set[str]] = {}
        for folder, estimate in modules:
            if owner is not None and folder == owner:  # another module's estimate never stands in for this one's
                for key, versions in _versions(estimate.closure).items():
                    selected.setdefault(key, set()).update(versions)
        read: dict[tuple[str, str], dict[str, ArchiveFacts]] = {}
        for identity, found in self._archives.items():
            if not isinstance(found, str):
                read.setdefault(identity.key, {})[identity.version] = found[0]
        here: set[str] = set()
        elsewhere: dict[str, str] = {}
        for name in names:
            package, _, simple_name = name.rpartition(".")
            exact_type = (package, simple_name)
            for key, by_version in sorted(read.items()):
                used = next(iter(selected.get(key, ()))) if len(selected.get(key, ())) == 1 else None
                facts = by_version.get(used) if used is not None else None
                if facts is None:
                    continue
                if (held := named_type(name, facts.classes)) is not None:
                    if held == exact_type:
                        here.add(name)
                elif not part_read(facts) and (
                    others := sorted(version for version, archive in by_version.items() if named_type(name, archive.classes) == exact_type)
                ):
                    elsewhere[name] = f"{':'.join(key)} {used}, the estimated version, does not have it; {', '.join(others)} does"
        return here, {name: where for name, where in elsewhere.items() if name not in here}

    def _owning_module(self, path: str) -> str | None:
        """The folder of the nearest module above ``path``: one with a ``pom.xml``, or a reactor member a selection found under another
        descriptor name (a parent read elsewhere is no module). None when there is none or a folder on the way cannot be read."""
        described = {
            folder
            for estimate in self._estimates.values()
            if isinstance(estimate, Estimate)
            for folder in estimate.selection.reactor_directories
        }
        folder = posixpath.dirname(path)
        while True:
            if folder in described:
                return folder
            try:
                self._read_file(posixpath.join(folder, "pom.xml"))
                return folder
            except WorkspaceUnavailable as error:
                if error.reason != "missing" or not folder:
                    return None
            folder = posixpath.dirname(folder)

    def _archive(self, identity: Coordinate, phase: Phase, stop_at: float) -> tuple[ArchiveFacts, str, bool] | str:
        """One release's JAR facts, its SHA-256 and whether Central has since served other bytes; or why there are none."""
        if identity in self._archives:
            return self._archives[identity]
        fields = {"group": identity.group, "artifact": identity.artifact, "version": identity.version}
        if not self.run.archive_admissible(fields):
            return "no verified public release"
        if self.run.clock() >= stop_at:
            return "out of time; ask again to compare more"  # the Gateway keeps what it has read
        try:
            reply = self.run.call(MAVEN_ROUTE, "archive", fields, phase=phase, ready=lambda: self._check_names(phase), until=stop_at)
        except DependencyStop as stop:
            return stop.reason  # not kept: a later operation may have the time for it
        found = _verified_archive(fields, reply)
        if reply.get("status") != "unknown":  # a failure that may pass is not kept either
            self._archives[identity] = found
        return found

    @_with_reports
    def advisories(self, selector: str | None = None, *, phase: Phase) -> OperationResult:
        """OSV coverage for the estimate's runtime components: admitted identities, sorted, in batches of 24; every other
        component is counted as not queried, so the coverage gap stays visible."""
        estimate = self.estimate(selector, phase=phase)
        if isinstance(estimate, OperationResult):
            return replace(estimate, operation="advisories")
        if isinstance(estimate, GradleEstimate):
            return self._gradle_advisories(estimate, phase)
        if isinstance(estimate, UvEstimate):
            return self._uv_advisories(estimate, phase)
        for report in self._native_reports(estimate, phase):
            chosen = [node for node in report.graph.nodes if node.id != report.graph.root]
            running = [node for node in chosen if node.scope in ("compile", "runtime")]
            result = self._osv_native(running, [], (), phase, "native")
            left = len(chosen) - len(running)
            frontier = (f"graph coverage native; {left} component(s) of other scopes are not queried",) if left else ()
            return resting(replace(result, frontier=(*result.frontier, *frontier)), [report], ())
        workspace = set(estimate.selection.descriptors)
        return self._osv([node for node in estimate.closure.nodes if node not in workspace], phase)

    def _gradle_advisories(self, estimate: GradleEstimate, phase: Phase) -> OperationResult:
        """OSV coverage for a Gradle module's lock identities and those a matching native report selected; the graph coverage is
        native for those reports' configurations and unknown elsewhere."""
        reports = self._native_reports(estimate, phase)
        if estimate.lock is None and not reports:
            return failed("advisories", "dependency.gradle_lock_missing")
        components, too_long = set(), set()
        for entry in estimate.lock.entries if estimate.lock else ():
            try:
                components.add(coordinate(entry.group, entry.artifact, entry.version))
            except CoordinateRejected:  # each part passed; the whole is longer than any egress identity may be
                too_long.add(f"{entry.group}:{entry.artifact}:{entry.version}")
        unsent = tuple(AdvisoryOutcome(label, "not_queried", reason="dependency.identity_too_long") for label in sorted(too_long))
        chosen = [node for report in reports for node in report.graph.nodes if not node.project and node.id != report.graph.root]
        result = self._osv_native(chosen, sorted(components), unsent, phase)  # counted, never dropped (Fable CP1 minor 5)
        if reports:
            return resting(replace(result, frontier=(*result.frontier, graph_coverage(reports))), reports, (GRADLE_LABEL,))
        return replace(result, frontier=(*result.frontier, NATIVE_ONLY_GRAPH), labels=(GRADLE_LABEL,))

    def _osv_native(
        self,
        chosen: Iterable[NativeNode],
        locked: Iterable[Coordinate],
        unsent: tuple[AdvisoryOutcome, ...],
        phase: Phase,
        basis: Basis = "lock",
    ) -> OperationResult:
        """OSV coverage for what a native report selected, beside a lock's identities when there is one."""
        native = {coordinate(*node.coordinate.split(":", 2)) for node in chosen}
        return self._osv(sorted(native | set(locked)), phase, unsent, basis, frozenset(map(str, native)))

    def _uv_advisories(self, estimate: UvEstimate, phase: Phase) -> OperationResult:
        """OSV coverage for a uv lock's PyPI identities (Plan 12.18 Task 3). A node from any other source is not queried,
        with a fixed reason; graph coverage stays the lock's. Every send re-reads the project and lock files it was built
        from and every workspace name, or nothing is sent (Fable m1)."""
        nodes = [node for node in estimate.graph.nodes if node is not estimate.graph.root]
        outcomes = [
            AdvisoryOutcome(node.label, "not_queried", reason="dependency.uv_source_not_pypi")
            for node in nodes
            if not node.public or node.version is None
        ]
        items: list[Mapping[str, Any]] = [{"name": n.name, "version": n.version} for n in nodes if n.public and n.version is not None]
        if (reason := self._uv_register(estimate, phase)) is not None:
            failed_all = (*outcomes, *(_pypi_outcome(i, "failed", reason) for i in items))
            return _with_graph(advisories_result(AdvisoryCoverage(failed_all), "lock"), estimate)
        admitted = self.run.pypi_admissible(items)
        outcomes += [_pypi_outcome(item, "not_queried", NOT_LOOKED_UP) for item in items if item not in admitted]
        queue = sorted(admitted, key=lambda item: (item["name"], item["version"]))
        ready = self._uv_ready(estimate, phase)
        for start in range(0, len(queue), OSV_BATCH):
            batch = queue[start : start + OSV_BATCH]
            try:
                reply = self.run.call(ADVISORY_ROUTE, "osv_batch_pypi", {"identities": batch}, phase=phase, ready=ready)
            except DependencyStop as stop:
                outcomes += [_pypi_outcome(item, "failed", stop.reason) for item in batch]
                continue
            slots = reply.get("results") if reply.get("status") == "observed" else None
            if not isinstance(slots, list) or len(slots) != len(batch):
                reason = str(reply.get("reason") or "osv_reply_malformed")
                outcomes += [_pypi_outcome(item, "failed", reason) for item in batch]
                continue
            observed = reply.get("observed_utc") if isinstance(reply.get("observed_utc"), str) else None
            stale = reply.get("stale") is True
            outcomes += [
                outcome_from_slot(_pypi_label(item), slot, observed_utc=observed, empty_qualified=True, stale=stale)
                for item, slot in zip(batch, slots, strict=True)
            ]
        return _with_graph(advisories_result(AdvisoryCoverage(tuple(outcomes)), "lock"), estimate)

    def _uv_register(self, estimate: UvEstimate, phase: Phase) -> str | None:
        """Register the workspace's names and the lock's Python names with the run, or the reason nothing may be sent."""
        # A project or lock that could not be used may hold a local name. A missing root or member project holds
        # none (Fable CP1 Major 3); `_uv_ready` stops the send if one appears after the estimate.
        if any(digest.startswith("reason:") and digest != "reason:missing" for digest in estimate.reads.values()):
            return "dependency.uv_project_unavailable"
        # A lock the project has moved away from no longer says where a name comes from or which version it has, and one that
        # cannot be fully compared may be such a lock (Codex CP1 re-review, 2 and 4, and third review, 4).
        if estimate.graph.stale:
            return "dependency.uv_lock_stale"
        if estimate.graph.unchecked:
            return "dependency.uv_lock_unchecked"
        try:
            self._register_first(phase)
        except DependencyStop as stop:
            return stop.reason
        self.run.register_pypi(estimate.local, estimate.public)
        return None

    def _uv_ready(self, estimate: UvEstimate, phase: Phase) -> Callable[[], None]:
        """The last check before a PyPI or OSV send: the workspace names, and the project and lock files the identities came
        from, still read as they did (Fable m1)."""

        def ready() -> None:
            self._check_names(phase)
            if any(_digest(self._read_file, path) != seen for path, seen in estimate.reads.items()) or any(
                self.folders(folder) != seen for folder, seen in estimate.listed.items()
            ):
                raise DependencyStop("dependency.workspace_changed")

        return ready

    def _pypi_lookup(self, group: str, artifact: str, phase: Phase, grant: str | None, allow_prerelease: bool) -> OperationResult:
        """`/deps lookup pypi:<name>`: PyPI's publication list, only for a listed name the root uv lock takes from public
        PyPI. No direct grant names a Python name."""
        name = re.sub(r"[-_.]+", "-", artifact).lower()
        # shortcut: provenance comes from the root `uv.lock` only; a nested lock is not read (Task 3 exclusion)
        estimate = self.estimate(PYPI_LOOKUP_SELECTOR, phase=phase) if group == PYPI_GROUP and grant is None else None
        if not isinstance(estimate, UvEstimate):
            reason = estimate.reason if isinstance(estimate, OperationResult) and estimate.reason else "dependency.origin_unknown"
            return pypi_lookup_result(name, Observed("not_looked_up", reason=reason))
        if (refused := self._uv_register(estimate, phase)) is not None:
            return pypi_lookup_result(name, Observed("not_looked_up", reason=refused))
        if all(name != listed for listed, _ in estimate.public):  # the run may hold another lock's names (Codex CP1 third review 3)
            return pypi_lookup_result(name, Observed("not_looked_up", reason="dependency.origin_unknown"))
        try:
            reply = self.run.call(PYPI_ROUTE, "pypi_publication", {"name": name}, phase=phase, ready=self._uv_ready(estimate, phase))
        except DependencyStop as stop:
            status = "not_looked_up" if stop.reason == "dependency.origin_unknown" else "unknown"
            return pypi_lookup_result(name, Observed(status, reason=stop.reason))  # type: ignore[arg-type]
        return pypi_lookup_result(name, _observed(reply), allow_prerelease=allow_prerelease)

    def _osv(
        self,
        components: list[Coordinate],
        phase: Phase,
        unsent: tuple[AdvisoryOutcome, ...] = (),
        basis: Basis = "estimate",
        native: frozenset[str] = frozenset(),
    ) -> OperationResult:
        """Query OSV for the admitted components, in sorted batches; every other component is counted as not queried."""
        try:
            self._register_first(phase)  # local names are registered before admission (a Gradle lock has no estimate walk)
        except DependencyStop as stop:
            return advisories_result(
                AdvisoryCoverage((*unsent, *(AdvisoryOutcome(str(n), "failed", reason=stop.reason) for n in components))), basis, native
            )
        items: list[Mapping[str, Any]] = [{"group": n.group, "artifact": n.artifact, "version": n.version} for n in components]
        admitted = {(i["group"], i["artifact"], i["version"]) for i in self.run.osv_admissible(items)}
        outcomes: list[AdvisoryOutcome] = list(unsent)
        # sorted, so the batch request is the same for any closure order (Plan 12.17 Task 6 P2)
        queue = sorted(
            (n for n in components if (n.group, n.artifact, n.version) in admitted), key=lambda n: (n.group, n.artifact, n.version)
        )
        outcomes += [
            AdvisoryOutcome(str(n), "not_queried", reason=NOT_LOOKED_UP)
            for n in components
            if (n.group, n.artifact, n.version) not in admitted
        ]
        for start in range(0, len(queue), OSV_BATCH):
            batch = queue[start : start + OSV_BATCH]
            fields = {"identities": [{"group": n.group, "artifact": n.artifact, "version": n.version} for n in batch]}
            try:
                self._register_first(phase)
                reply = self.run.call(ADVISORY_ROUTE, "osv_batch", fields, phase=phase, ready=lambda: self._check_names(phase))
            except DependencyStop as stop:
                outcomes += [AdvisoryOutcome(str(n), "failed", reason=stop.reason) for n in batch]
                continue
            slots = reply.get("results") if reply.get("status") == "observed" else None
            if not isinstance(slots, list) or len(slots) != len(batch):
                reason = str(reply.get("reason") or "osv_reply_malformed")
                outcomes += [AdvisoryOutcome(str(n), "failed", reason=reason) for n in batch]
                continue
            observed = reply.get("observed_utc") if isinstance(reply.get("observed_utc"), str) else None
            stale = reply.get("stale") is True  # a replay past its ceiling: never current coverage (Codex CP2 6)
            outcomes += [
                outcome_from_slot(str(n), slot, observed_utc=observed, empty_qualified=True, stale=stale)
                for n, slot in zip(batch, slots, strict=True)
            ]
        return advisories_result(AdvisoryCoverage(tuple(outcomes)), basis, native)

    def lookup(
        self, group: str, artifact: str, *, phase: Phase, grant: str | None = None, allow_prerelease: bool = False
    ) -> OperationResult:
        """A publication list: ``listed`` for a public group, or a direct grant from the strict `/deps` command. A listed lookup
        first checks every local module name (`_publication`), so a local-only artifact name never reaches Central (Codex CP2 2)."""
        if reserved_for_pypi(group):  # a Python name is never a Maven publication (Fable M2)
            return self._pypi_lookup(group, artifact, phase, grant, allow_prerelease)
        observed = self._publication(group, artifact, phase, grant)
        return lookup_result((group, artifact), observed, allow_prerelease=allow_prerelease)

    def _register_first(self, phase: Phase) -> None:
        """Before admission: the first scan registers every local module name, so the client's own origin rule refuses a
        local one. Later scans run in each request's ``ready``, just before transport."""
        if self._names is None:
            self._check_names(phase)

    def _check_names(self, phase: Phase) -> None:
        """Just before any non-direct egress (the request's ``ready``): the workspace names are still known and unchanged,
        or nothing is sent."""
        if (reason := self._names_now(phase)) is not None:
            raise DependencyStop(reason)

    def _names_now(self, phase: Phase) -> str | None:
        """`_register_names` as of now, safe on the wave's worker threads. A check reuses a scan that began after it was
        asked, so a burst of requests costs at most two scans (Codex CP2 third re-review 1)."""
        asked = self._scans_started
        with self._scan_lock:
            if self._scan_finished <= asked:  # no scan began after this check was asked: run one
                self._scans_started += 1
                number = self._scans_started
                self._scan_reason = self._register_names(phase)
                self._scan_finished = number
            return self._scan_reason

    def _register_names(self, phase: Phase) -> str | None:
        """Register the workspace's local descriptors with the run, without fetching a graph. None while every local module name
        is known and the workspace still reads as it did; otherwise the reason, and nothing is looked up. A changed workspace
        is a stop for the rest of the session: a name that became local would otherwise be sent (Codex CP2 second re-review 2).
        Each scan spends ``phase``'s allowance and stops reading when it is spent (Codex CP2 third re-review 2); a scan cut
        short caches nothing, and its caller sends nothing."""
        if self._names not in (None, "ok"):
            return self._names
        try:
            with self.run.charged(phase) as check:

                def read(path: str) -> bytes:
                    check()
                    return self._read_file(path)

                if any(_digest(read, path) != seen for path, seen in self._gradle_reads.items()):
                    self._names = "dependency.workspace_changed"
                elif self._names == "ok":
                    if self._inventory(read)[4] != self.name_reads:
                        self._names = "dependency.workspace_changed"
                else:
                    descriptors, stops, root, gradle, self.name_reads = self._inventory(read)
                    self._name_stops = tuple(stop for stop in stops if stop[1] != "missing")
                    if gradle is None:
                        self._names = "dependency.workspace_names_unknown"  # a Gradle project name could not be read
                    elif root == "root_missing":
                        self.run.register_local_names(gradle)
                        self._names = "ok"  # no workspace POM: only Gradle names, if any, to protect
                    elif any(reason != "missing" for _, reason in stops):
                        # a file that could not be used may hold a local-only name; a declared module with no POM holds none
                        self._names = "dependency.workspace_names_unknown"
                    else:
                        self.run.register_closure((), descriptors, check=check)  # each parse inside the allowance too
                        self.run.register_local_names(gradle)
                        self._names = "ok"
        except DependencyStop as stop:
            if stop.reason == "dependency.deadline":
                return stop.reason  # the phase's time ran out: nothing is cached, nothing is sent
            self._names = stop.reason
        return None if self._names == "ok" else self._names

    def _inventory(
        self, read: Callable[[str], bytes]
    ) -> tuple[dict[Coordinate, bytes], tuple[tuple[str, str], ...], str | None, tuple[str, ...] | None, dict[str, str]]:
        """`workspace_names` plus the root's Gradle project names (None when they cannot be read), with every file read."""
        descriptors, stops, root, reads = workspace_names(read)
        gradle_reads: dict[str, str] = {}
        data: dict[str, bytes] = {}
        for path in (*GRADLE_SETTINGS, *GRADLE_BUILDS):
            try:
                data[path] = read(path)
                gradle_reads[path] = hashlib.sha256(data[path]).hexdigest()
            except WorkspaceUnavailable as error:
                gradle_reads[path] = f"reason:{error.reason}"
        present = [path for path in (*GRADLE_SETTINGS, *GRADLE_BUILDS) if gradle_reads[path] != "reason:missing"]
        settings = [path for path in GRADLE_SETTINGS if path in present]
        gradle: tuple[str, ...] | None = ()
        if len(settings) > 1 or any(path not in data for path in settings):
            gradle = None  # two settings files, or one that could not be read
        elif settings:
            parsed = parse_settings(data[settings[0]])
            gradle = None if parsed.unknown is not None else parsed.names(self.root_name)
        elif present:
            gradle = (self.root_name,)  # a Gradle build with no settings: one project, named after its folder
        return descriptors, stops, root, gradle, {**reads, **gradle_reads}

    # --- refreshable facts ------------------------------------------------------------------------------------------

    def _publication(self, group: str, artifact: str, phase: Phase, grant: str | None = None) -> Observed:
        fields = {"group": group, "artifact": artifact}
        origin = "direct" if grant is not None else "listed"
        ready = None if grant is not None else (lambda: self._check_names(phase))  # a direct grant names its own coordinate
        try:
            if grant is None:
                self._register_first(phase)
            reply = self.run.call(MAVEN_ROUTE, "publication", fields, phase=phase, origin=origin, grant=grant, ready=ready)  # type: ignore[arg-type]
        except DependencyStop as stop:
            return Observed("not_looked_up" if stop.reason == "dependency.origin_unknown" else "unknown", reason=stop.reason)
        return _observed(reply)

    def _spring(self, boot: str, phase: Phase) -> Observed:
        origin = "listed" if self._public_groups(BOOT_GROUP) else "verified_central"

        def ready() -> None:
            self._check_names(phase)

        try:
            self._register_first(phase)
            reply = self.run.call(MAVEN_ROUTE, "spring", {"boot_version": boot}, phase=phase, origin=origin, ready=ready)  # type: ignore[arg-type]
        except DependencyStop as stop:
            return Observed("not_looked_up" if stop.reason == "dependency.origin_unknown" else "unknown", reason=stop.reason)
        replies = reply.get("replies")
        dependencies = replies.get("dependencies") if isinstance(replies, dict) else None
        return _observed(dependencies if isinstance(dependencies, dict) else {})

    def _cloud_publication(self, phase: Phase, initializr: Observed, boot: str | None, support: tuple[SupportRow, ...]) -> Publication:
        """The Cloud BOM's publication list and whether exact release POMs verify: the version Initializr maps, or, when
        Initializr gives none, the newest stable listed version of each official train for the Boot line (the fallback)."""
        listing = self._publication(CLOUD_GROUP, CLOUD_BOM, phase)
        verified: dict[str, Citation] = {}
        wanted = _mapped_cloud(initializr, boot) or _fallback_versions(listing, support, boot, self._today)
        for version in wanted:
            identity = coordinate(CLOUD_GROUP, CLOUD_BOM, version)
            if identity not in self._reads.verified and identity not in self._reads.failed:
                origin = self.run.model_origin(_fields(identity))
                if origin is not None:
                    self._fetch_wave({identity: origin}, phase)
            if identity in self._reads.verified:
                verified[version] = central_citation(identity, "")
        return Publication(listing, verified)


def _mapped_cloud(initializr: Observed, boot: str | None) -> tuple[str, ...]:
    if boot is None or initializr.status != "observed" or initializr.body is None or not initializr.current:
        return ()
    try:
        mapping = parse_boot_dependencies(initializr.body, boot)
    except EvidenceInvalid:
        return ()
    bom = mapping.boms.get("spring-cloud")
    return (bom.version,) if bom is not None else ()


def _fallback_versions(listing: Observed, support: tuple[SupportRow, ...], boot: str | None, today: date) -> tuple[str, ...]:
    """Without a current Initializr mapping: the newest stable listed version of each still-current official train."""
    if boot is None or listing.status != "observed" or listing.body is None or not listing.current:
        return ()
    try:
        versions = parse_publication(listing.body, CLOUD_GROUP, CLOUD_BOM)
    except EvidenceInvalid:
        return ()
    trains = official_trains(support, boot, today)
    newest = {}
    for version in versions:  # newest first
        train = next((t for t in trains if version.startswith(t + ".")), None)
        if train is not None and train not in newest and stability(version) == "stable":
            newest[train] = version
    return tuple(newest.values())


def _fields(identity: Coordinate) -> dict[str, Any]:
    return {"group": identity.group, "artifact": identity.artifact, "version": identity.version, "cache_only": False}


def _verified_model(identity: Coordinate, reply: Mapping[str, Any]) -> tuple[PomModel, str, str] | str:
    """A verified reply's model, after the host checks that its bytes are exactly the identity asked for."""
    if reply.get("status") != "verified" or not isinstance(reply.get("body_b64"), str):
        reason = reply.get("reason") if isinstance(reply.get("reason"), str) else reply.get("status")
        return f"dependency.{reply.get('status')}" + (f":{reason}" if reason and reason != reply.get("status") else "")
    try:
        data = base64.b64decode(reply["body_b64"], validate=True)
        model = project_pom(data)
    except binascii.Error, PomRejected, ValueError:
        return "dependency.reply_unusable"
    group = model.group or (model.parent.group if model.parent else None)
    version = model.version or (model.parent.version if model.parent else None)
    sha256 = hashlib.sha256(data).hexdigest()
    if (group, model.artifact, version) != (identity.group, identity.artifact, identity.version) or reply.get("sha256") != sha256:
        return "dependency.reply_unusable"
    return model, sha256, str(reply.get("source"))


def _verified_archive(fields: Mapping[str, str], reply: Mapping[str, Any]) -> tuple[ArchiveFacts, str, bool] | str:
    """A verified reply's JAR facts, after the host checks that they answer the identity asked for and arrived whole."""
    if reply.get("status") != "verified":
        return f"dependency.{reply.get('status')}:{reply.get('reason')}"
    sha256, body = reply.get("sha256"), reply.get("body_b64")
    if reply.get("identity") != fields or not isinstance(sha256, str) or not _SHA256.fullmatch(sha256) or not isinstance(body, str):
        return "dependency.reply_unusable"
    try:
        data = base64.b64decode(body, validate=True)
        facts = load_facts(data)
    except binascii.Error, ArchiveRejected, ValueError:
        return "dependency.reply_unusable"
    if hashlib.sha256(data).hexdigest() != reply.get("facts_sha256"):
        return "dependency.reply_unusable"
    return facts, sha256, reply.get("drift") is True


def _versions(closure: ClosureResult) -> dict[tuple[str, str], set[str]]:
    found: dict[tuple[str, str], set[str]] = {}
    for node in closure.nodes:
        found.setdefault(node.key, set()).add(node.version)
    return found


def _with_graph(result: OperationResult, estimate: UvEstimate) -> OperationResult:
    """A uv advisory answer carries what its graph could not follow or found stale (Fable CP1 Major 2): an identity behind
    an undecided edge was never queried, so the answer is partial and says so."""
    graph = estimate.graph
    status = "partial" if uv_status(graph) == "partial" else result.status
    return replace(result, status=status, frontier=(*result.frontier, *uv_frontier(graph)), labels=(*result.labels, UV_LABEL))


def _pypi_label(item: Mapping[str, Any]) -> str:
    return f"{item['name']}=={item['version']}"


def _pypi_outcome(item: Mapping[str, Any], status: str, reason: str) -> AdvisoryOutcome:
    return AdvisoryOutcome(_pypi_label(item), status, reason=reason)  # type: ignore[arg-type]


def _observed(reply: Mapping[str, Any]) -> Observed:
    if reply.get("status") != "observed" or not isinstance(reply.get("body_b64"), str):
        reason = reply.get("reason") if isinstance(reply.get("reason"), str) else "not_observed"
        return Observed("unknown", reason=reason)
    try:
        body = base64.b64decode(reply["body_b64"], validate=True)
    except binascii.Error, ValueError:
        return Observed("unknown", reason="reply_unusable")
    observed = reply.get("observed_utc") if isinstance(reply.get("observed_utc"), str) else None
    return Observed("observed", observed, body, stale=reply.get("stale") is True)


def _without_pending(result: ClosureResult) -> ClosureResult:
    """A wave limit leaves pending reads: they are reported as not looked up, never as a hidden internal state."""
    frontier = tuple(replace(stop, reason=NOT_LOOKED_UP) if stop.reason == _PENDING else stop for stop in result.frontier)
    return replace(result, frontier=tuple(dict.fromkeys(frontier)))


def _uv_support(operation: Any, estimate: UvEstimate) -> OperationResult:
    """`Requires-Python` is a declared constraint. Support and recommendations need their own evidence (C3), which a uv
    project does not have here, so neither is claimed."""
    graph = estimate.graph
    rows = []
    if graph.requires_python is not None:
        rows.append(f"declared requires-python {graph.requires_python} [basis: declared]")
        if estimate.target is not None:
            version = estimate.target["python_full_version"]
            inside = SpecifierSet(graph.requires_python).contains(version, prereleases=True)
            rows.append(f"target python {version} is {'within' if inside else 'outside'} requires-python [basis: declared]")
    if operation == "advice":
        rows.append("no recommendation: Python support evidence is not available [basis: declared]")
    frontier = ("no support evidence for Python packages: no support or end-of-life claim is made",)
    return OperationResult(operation, "partial", tuple(rows), frontier=frontier, labels=(UV_LABEL,))


def _conflicting(first: Mapping[str, str], second: Mapping[str, str]) -> bool:
    """Two reads of the same workspace file that disagree: the two scans saw different workspaces."""
    return any(path in second and second[path] != value for path, value in first.items())


def _with_stops(result: OperationResult, selection: WorkspaceSelection) -> OperationResult:
    stops = tuple(f"workspace {path}: {reason}" for path, reason in selection.stops)
    if not stops:
        return result
    return replace(result, status="partial", frontier=(*result.frontier, *stops))


__all__ = ["DependencyService", "DependencySession", "Estimate", "workspace_reader"]
