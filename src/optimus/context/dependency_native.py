"""Plan 12.18 Task 7: native dependency checks. A closed set of host-owned recipes runs the project's real build tool, offline, on a
copy of the workspace, and only from an approved plan.

`bind` reads what a recipe would run on and with, and starts nothing; its digest and one line of facts go into the plan the person
approves. `run` makes the copy, computes the same digest from the bytes it copied, and starts the tool only when the two are equal."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import cache
from importlib import resources
from io import BufferedReader, BufferedWriter
from pathlib import Path
from typing import IO, Any, Final, Protocol, cast

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from context_engine.gradle_dependency import reaches_outside
from context_engine.maven_model import MAX_POM_BYTES, CoordinateRejected, PomRejected, coordinate
from context_engine.native_answers import NATIVE_INPUT, NATIVE_LABEL, NativeReport
from context_engine.native_reports import (
    MAX_REPORT_BYTES,
    Copied,
    NativeGraph,
    ReportRefused,
    check_maven_log,
    compiler_risk,
    gradle_graph,
    graph_from_json,
    maven_graph,
    maven_project_risk,
    module_sources,
    names_a_list,
    names_compiler,
    paths_elsewhere,
    pom_note,
    pom_sources,
    reject_outside,
    switches_on_a_file,
    without_paths,
)
from context_engine.uv_dependency import UvRejected, parse_uv_lock, target_environment, versions_for
from optimus.guardrails.file_policy import POLICY_VERSION, FilePolicy, reachable_path
from optimus.guardrails.native_recipe import (
    COMPILE,
    GRADLE_RESOLUTION,
    MAVEN_TREE,
    TREE_PLUGIN,
    UV_IMPORT,
    Invocation,
    Recipe,
    parse_recipe,
)
from optimus.runtime.process_tree import MAX_OUTPUT_FILE_BYTES, CommandStopped

_log = logging.getLogger(__name__)

REVIEWED_MAVEN: Final = "3.9.6"
MAX_FILES: Final = 20_000
MAX_BYTES: Final = 256 * 1024 * 1024
_MAX_OUTSIDE: Final = 64 * 1024 * 1024  # one file read whole from outside the workspace
_MAX_CACHED: Final = 1_000_000  # files and folders of a tool's caches
_ORIGINS: Final = "_remote.repositories"
_BOOKKEEPING: Final = (
    "resolver-status.properties",
    ".lastUpdated",
    ".sha1",
    ".md5",
    ".lock",
    ".part",
    "gc.properties",
)  # says nothing of an artifact
_CHANGING: Final = re.compile(rb"\b(?:is|set)?[cC]hanging\b")  # a Gradle rule can say that of a released version
_MAX_VERSION_FILES: Final = 1_000  # of one version in the local repository
_SCRATCH: Final = "{scratch}"  # stands for the run's folder in what the binding covers
_CLEANUP_SECONDS: Final = 5.0
_BIND_SECONDS: Final = 120.0  # the run looks through everything again, in its own time
_PREFIX: Final = "optimus-native-"
_STALE_SECONDS: Final = 24 * 60 * 60
_KEY: Final = "odeps:v1:native:"
_UTC: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")

_MAVEN_SETTINGS: Final = ("settings.xml", "toolchains.xml")
_EMPTY: Final = {"settings.xml": b"<settings/>", "toolchains.xml": b"<toolchains/>"}
_GRADLES_MAVEN: Final = "Maven settings.xml"  # looked at for Gradle, which is told where the repository lies instead
_GRADLE_BUILD: Final = ("build.gradle", "build.gradle.kts")
_GRADLE_ROOT: Final = ("settings.gradle", "settings.gradle.kts")
_GRADLE_READING: Final = ("docs", "samples", "src")  # for people: an `-all` distribution has them, and no build loads them
# Files that decide a build and that an ignore rule or the file policy could hide from the copy: the run would then not be this build.
_BUILD_INPUTS: Final = {
    MAVEN_TREE: ("pom.xml", ".mvn/maven.config", ".mvn/jvm.config", ".mvn/extensions.xml"),
    COMPILE: ("pom.xml", ".mvn/maven.config", ".mvn/jvm.config", ".mvn/extensions.xml"),
    GRADLE_RESOLUTION: (
        *_GRADLE_BUILD,
        *_GRADLE_ROOT,
        "gradle.properties",
        "gradle.lockfile",
        "gradle/libs.versions.toml",
        "gradle/gradle-daemon-jvm.properties",
        "gradle/wrapper/gradle-wrapper.properties",
        "gradle/verification-metadata.xml",
        "gradle/verification-keyring.gpg",
        "gradle/verification-keyring.keys",
    ),
    UV_IMPORT: ("uv.lock",),
}
_MAVEN_OPTION: Final = re.compile(
    r"-P[A-Za-z0-9_.,!?+-]+|-T[0-9.]+C?|-B|--batch-mode|-ntp|--no-transfer-progress|-D(?:revision|sha1|changelist)=[A-Za-z0-9_.-]*"
)
_WRAPPER_VERSION: Final = re.compile(r"^distributionUrl\s*=.*?/gradle-([0-9][A-Za-z0-9.-]*?)-(?:bin|all)\.zip\s*$", re.M)
# what else a Gradle properties file could move: the JDK, and where mavenLocal() lies
_MOVED: Final = {
    "org.gradle.java.home": "gradle_jdk",
    "systemProp.maven.repo.local": "local_repository",
    "systemProp.user.home": "local_repository",
}
_PROPERTY_KEY: Final = re.compile(r"[ \t\f]*((?:\\.|[^\\ \t\f=:])*)", re.S)
_GRADLE_SCRIPT: Final = re.compile(r"\.gradle(?:\.[a-z]+)?$")
_VERSION: Final = re.compile(r"[0-9][A-Za-z0-9.+_-]{0,40}")

REASONS: Final = {
    "unavailable": "native checks are not available in this session",
    "module_missing": "the module has no build file this recipe can use",
    "unlistable": "a workspace folder cannot be listed",
    "too_large": f"the workspace is over {MAX_FILES:,} files or {MAX_BYTES // 1024 // 1024} MiB",
    "file_unreadable": "a workspace file changed or could not be read",
    "hidden_input": "a build file is hidden by an ignore rule or the file policy",
    "maven_config": "the project's .mvn folder sets an option this recipe has not reviewed",
    "maven_above": "Maven would take a .mvn folder from above the workspace",
    "other_jdk": "the project, or your Maven settings, can choose another compiler or JDK to compile with",
    "local_repository": "your Maven settings, or a gradle.properties, name a local repository this recipe cannot read",
    "gradle_jdk": "the Gradle build, or your own gradle.properties, names a JDK",
    "no_jdk": "no JDK was found; set JAVA_HOME to one",
    "no_settings": "the Gradle build has no settings file; Gradle would look for one above the workspace",
    "no_maven": "no Maven 3 was found on PATH",
    "no_gradle": "no installed Gradle matches the project's wrapper",
    "no_uv": "uv was not found on PATH",
    "no_environment": "the project has no .venv, or the Python it was made from is gone",
    "system_packages": "the project's .venv takes packages from the Python it was made from, or does not say that it takes none",
    "tool_unreadable": "an installed tool could not be read in full",
    "plugin_missing": f"the reviewed Maven dependency plugin is not in the local repository; `mvn {TREE_PLUGIN}:tree`, run once online, fetches it",
    "plugin_changed": "the project changes what the Maven dependency plugin loads",
    "maven_version": f"only Maven {REVIEWED_MAVEN} was reviewed, and this one loads the dependency plugin in another way",
    "changing_build": "a plugin or version catalog of the Gradle build comes from a folder that was not looked at",
    "outside_build": "the Gradle build, or a Gradle script of your own, takes in a file or folder outside the workspace, or one it does not name plainly",
    "hidden_marker": "the project uses a file that an ignore rule or the file policy keeps out of the copy",
    "outside_maven": "the Maven build, or your Maven settings, use a file or folder outside the workspace, or one they do not name plainly",
    "repository_pom": "a POM in Maven's local repository, perhaps another project's, names a file outside the workspace, or cannot be read",
    "local_ivy": "the Gradle build takes modules from an Ivy repository on this computer, which this check does not follow",
    "bind_late": "looking through the tool and its caches took too long",
    "late": "there was no time left to check what the answer rests on",
    "other_tasks": "the Gradle build adds tasks of its own to this check",
    "filtered": "the project's own plugin settings filter the report",
    "parent_unread": "a POM the project names is hidden, above the workspace, or not named pom.xml",
    "pom_unread": "a POM the module needs cannot be read",
    "workspace_module": "another module of this workspace would come from the local repository",
    "snapshot": "a version involved can change under the same name",
    "dynamic": "a requested version is not one exact version",
    "unresolved": "an artifact is not available offline, or the build failed",
    "malformed": "the tool's report could not be read",
    "report_too_large": "the tool's report or log is too large to read",
    "lock_unread": "uv.lock cannot be read",
    "not_installed": "nothing installed provides that name",
    "ambiguous": "more than one installed package provides that name",
    "not_locked": "the package that provides it is not a registry package of uv.lock",
    "version": "the installed version is not the locked one",
    "lock_branch": "uv.lock does not say that exactly one version of it applies to this environment",
    "other_source": "the installed package came from a folder or an address, not from the registry that uv.lock names",
    "other_module": "that name leads to another module, such as one of Python's own, and not to the locked package",
    "import_failed": "the package is installed at its locked version, but importing it failed",
    "environment_changed": "the tool, its settings or its caches changed while it ran",
    "copy_failed": "the workspace copy could not be made",
    "store_unread": "the store could not be read",
    "store_damaged": "it is damaged",
}
CHANGED: Final = "what was approved has changed since; plan again"


class NativeUnavailable(Exception):
    """A recipe that cannot be prepared or whose result cannot be used. `reason` is a key of `REASONS`; no path or tool output."""

    def __init__(self, reason: str) -> None:
        super().__init__(REASONS[reason])
        self.reason = reason


@dataclass(frozen=True)
class _Tool:
    name: str
    version: str
    program: str
    home: str
    entry: str
    root: str
    digests: Mapping[str, str]
    reads: str
    settings: Mapping[str, str]
    changing: bool = False  # a Gradle script speaks of changing modules, or Maven's settings of a range
    repository: str = ""  # Maven's local one; empty when a Gradle check cannot tell where it is


@dataclass(frozen=True)
class Prepared:
    """What one recipe runs on and with. `inputs` names the workspace side alone, so another person's run of the same files compares."""

    recipe: Recipe
    inputs: str
    environment: str
    invocation: Invocation
    env: Mapping[str, str]
    facts: str
    tool: _Tool
    build_files: Mapping[str, bytes]
    files: Mapping[str, str]
    caches: str = ""

    @property
    def binding(self) -> str:
        """What a kept report rests on."""
        return _sha(f"plan12-native/v2\0{self.inputs}\0{self.environment}".encode())

    @property
    def approval(self) -> str:
        """The same and the caches as they lie now: what the tool loads from there, a snapshot plugin say, is what was approved."""
        return _sha(f"{self.binding}\0{self.caches}".encode())


@dataclass(frozen=True)
class NativeResult:
    """`state` is `resolved`, `compiled`, `imported` or `unresolved`; `reason` says why for the last, `note` what was found."""

    state: str
    reason: str = ""
    note: str = ""
    graph: NativeGraph | None = None

    @property
    def text(self) -> str:
        return f"{self.state}{f' ({REASONS[self.reason]})' if self.reason else ''}{self.note}"


class ReportStore(Protocol):
    """The host's own Redis, never the Gateway's: a report describes this private project."""

    def read(self, key: str) -> str | None: ...

    def write(self, key: str, value: str) -> None: ...


Execute = Callable[[Invocation, Mapping[str, str], IO[bytes]], subprocess.CompletedProcess[str]]


class _Late(Exception):
    """The time for a check ran out after its tool had ended."""


class NativeChecks:
    def __init__(self, *, workspace_root: Path, environ: Mapping[str, str], store: ReportStore | None = None) -> None:
        self._root = workspace_root.resolve()
        self._environ = {key.upper(): value for key, value in environ.items()} if sys.platform == "win32" else dict(environ)
        self._store = store
        self._pom_notes: dict[str, tuple[int, int, tuple[str, bool, bool]]] = {}  # the same, for `pom_note`
        self._seen: dict[str, tuple[int, int, str]] = {}  # an answer's check only: (size, mtime) for a file already read in full

    @property
    def _home(self) -> Path:
        named = self._environ.get("USERPROFILE" if sys.platform == "win32" else "HOME")
        if not named:
            raise NativeUnavailable("unavailable")
        return Path(named)

    # what a recipe rests on -------------------------------------------------------------------------------------------------------

    def bind(
        self, recipe: Recipe, *, planned: Mapping[str, bytes] | None = None, check: Callable[[], None] = lambda: None
    ) -> tuple[str, str]:
        """The binding and the line of facts for the plan. `planned` is what the same plan's WRITE or EDIT will leave, by path."""
        until = time.monotonic() + _BIND_SECONDS

        def in_time() -> None:
            check()
            if time.monotonic() >= until:
                raise NativeUnavailable("bind_late")

        prepared = self._with_caches(self._prepare(replace(recipe, binding=None), planned=planned or {}, check=in_time), in_time)
        return prepared.approval, prepared.facts

    def current(self, recipe: Recipe, check: Callable[[], None] = lambda: None) -> Prepared:
        """What the recipe would rest on now, for an answer: a tool file already read is taken as unchanged by its size and time."""
        return self._prepare(replace(recipe, binding=None), planned={}, check=check, trust_times=True)

    def forget_times(self) -> None:
        """Read every tool file again the next time, whatever its size and time say: an approval is about to rest on it."""
        self._seen.clear()
        self._pom_notes.clear()

    # the reports kept ---------------------------------------------------------------------------------------------------------------

    def _key(self, recipe: Recipe) -> str:
        """This workspace's own entry for one target: another project never reads it."""
        target = "\0".join((os.path.normcase(self._root), *replace(recipe, binding=None).command))
        return f"{_KEY}{_sha(target.encode())}"

    def _publish(self, prepared: Prepared, graph: NativeGraph, taken: list[tuple[str, str]]) -> bool:
        """One value in one write, so a reader finds a whole report or none. The last look at a cancellation comes before it: a report of
        an approved check that is cancelled while it is written may still be kept, and is as good as any other."""
        assert self._store is not None
        observed = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = json.dumps({"binding": prepared.binding, "graph": graph.as_json(), "observed_utc": observed, "taken": taken}, sort_keys=True)
        recipe = prepared.recipe
        try:
            self._store.write(self._key(recipe), f"{_sha(body.encode())}:{body}")
            if recipe.name == GRADLE_RESOLUTION:
                # shortcut: two checks that end together can lose one name here; running that check again restores it
                names = dict.fromkeys((recipe["configuration"], *self.configurations(recipe["module"])))
                self._store.write(self._names_key(recipe["module"]), json.dumps(list(names)))
        except Exception as error:  # noqa: BLE001 - the check itself succeeded; only its report is not kept, and its result says so
            _log.warning("a native report could not be kept: %s", type(error).__name__)
            return False
        return True

    def _names_key(self, module: str) -> str:
        return self._key(Recipe(GRADLE_RESOLUTION, (("module", module),)))

    def configurations(self, module: str) -> tuple[str, ...]:
        """The Gradle configurations a report was kept for, the latest first. Names only: each report is still read and checked by its own key."""
        try:
            names = json.loads((self._store.read(self._names_key(module)) if self._store else None) or "[]")
        except ValueError:
            return ()
        except Exception as error:
            _log.warning("the native reports could not be read: %s", type(error).__name__)
            raise NativeUnavailable("store_unread") from error
        return tuple(name for name in names if isinstance(name, str)) if isinstance(names, list) else ()

    def report(self, recipe: Recipe, check: Callable[[], None]) -> NativeReport | None:
        """The kept report for this target, only when everything it was made on and with is the same now. `check` may raise to stop.
        Raises `store_unread` or `store_damaged` when one may be there and cannot be used."""
        if self._store is None:
            return None
        check()  # a read of the store can wait too
        try:
            value = self._store.read(self._key(recipe))
        except Exception as error:
            _log.warning("the native reports could not be read: %s", type(error).__name__)
            raise NativeUnavailable("store_unread") from error
        if value is None:
            return None
        digest, _, body = value.partition(":")
        try:
            if _sha(body.encode()) != digest:
                raise ReportRefused("malformed")
            kept = json.loads(body)
            graph, observed = graph_from_json(kept["graph"]), kept["observed_utc"]
            if not (_UTC.fullmatch(observed) and isinstance(kept["binding"], str)):
                raise ReportRefused("malformed")
        except (ReportRefused, ValueError, KeyError, TypeError) as error:
            _log.warning("a kept native report is damaged: %s", type(error).__name__)
            raise NativeUnavailable("store_damaged") from error
        try:
            now = self.current(recipe, check)
            if kept["binding"] != now.binding or self._made_here(now, graph, check):
                return None
            self._reject_left_out(kept.get("taken"), now.files, check)  # what the copy would lack is not in the binding
        except NativeUnavailable:  # what it rested on is no longer there, so it is not this module's report now
            return None
        chosen = dict(recipe.selectors).get("configuration", "")
        return NativeReport(" ".join(replace(recipe, binding=None).command), kept["binding"], observed, graph, chosen)

    def verified(self, key: str, check: Callable[[], None]) -> str:
        """What a receipt's `NATIVE_INPUT` stands for now: the kept report itself, if it still matches."""
        recipe = parse_recipe(tuple(key.removeprefix(NATIVE_INPUT).split(" ")))
        if recipe is None:
            return "reason:malformed"
        try:
            report = self.report(recipe, check)
            return "reason:absent" if report is None else report.receipt
        except NativeUnavailable as refused:
            return f"reason:{refused.reason}"

    def inputs(self, recipe: Recipe) -> str:
        """The digest of the workspace side alone, which needs no tool here."""
        _, files, _ = self._admitted(recipe, planned={})
        return input_manifest(recipe, files)

    def _admitted(
        self,
        recipe: Recipe,
        *,
        planned: Mapping[str, bytes],
        sink: Callable[[str, bytes], None] | None = None,
        check: Callable[[], None] = lambda: None,
    ) -> tuple[str, dict[str, str], dict[str, bytes]]:
        """The build's root, every admitted file's digest, and the build files' own bytes."""
        policy = FilePolicy(self._root)
        names, unlistable = policy.names(check)
        if unlistable:
            raise NativeUnavailable("unlistable")
        admits = policy.name_admitter()
        listed = sorted({*names, *(path for path in planned if admits(path))})
        root = self._build_root(recipe, frozenset(listed))
        self._reject_hidden(recipe, frozenset(listed))
        if recipe.name == UV_IMPORT:  # an installed package is imported: only the lock is this project's say in it
            listed = [_under(root, "uv.lock")]
        if len(listed) > MAX_FILES:
            raise NativeUnavailable("too_large")
        files: dict[str, str] = {}
        kept: dict[str, bytes] = {}
        total = 0
        for path in listed:
            check()
            data = planned[path] if path in planned else policy.read_any(path, max_bytes=MAX_BYTES - total)
            if data is None:
                raise NativeUnavailable("too_large" if _size(self._root / path) > MAX_BYTES - total else "file_unreadable")
            total += len(data)
            files[path] = _sha(data)
            if path.rsplit("/", 1)[-1] in _KEPT or recipe.name == GRADLE_RESOLUTION and _GRADLE_SCRIPT.search(path):
                kept[path] = data
            if sink is not None:
                sink(path, data)
        return root, files, kept

    def _prepare(
        self,
        recipe: Recipe,
        *,
        planned: Mapping[str, bytes],
        sink: Callable[[str, bytes], None] | None = None,
        check: Callable[[], None] = lambda: None,
        trust_times: bool = False,
    ) -> Prepared:
        root, files, kept = self._admitted(recipe, planned=planned, sink=sink, check=check)
        tool = self._tool(recipe, root, kept, files, check=check, trust_times=trust_times)
        if recipe.name == MAVEN_TREE:
            try:
                self._maven_risk(recipe, kept)
            except ReportRefused as refused:
                raise NativeUnavailable(refused.reason) from None
        invocation = Invocation(
            recipe=recipe,
            program=tool.program,
            tool=tool.home,
            entry=tool.entry,
            home=self._home.as_posix(),
            root=tool.root,
            scratch=_SCRATCH,
            repository=bool(tool.repository),
        )
        env = self._child_environment(recipe, tool, _SCRATCH)
        environment = {
            "arch": platform.machine(),
            "argv": invocation.argv,
            "env": env,
            "host": {name: _sha(text.encode()) for name, text in _HOST_FILES.items()},
            "os": platform.system(),
            "os_version": platform.release(),  # a Maven profile can be active for one version only
            "policy": POLICY_VERSION,
            "settings": tool.settings,
            "tool": {"digests": tool.digests, "name": tool.name, "version": tool.version},
        }
        return Prepared(
            recipe,
            input_manifest(recipe, files),
            _canonical(environment),
            invocation,
            env,
            _facts(recipe, tool, len(files)),
            tool,
            kept,
            files,
        )

    def _with_caches(self, prepared: Prepared, check: Callable[[], None], into: Path | None = None) -> Prepared:
        """`into` gets caches of its own for the tool, made of the very files that are compared here."""
        if prepared.recipe.name == UV_IMPORT:
            return prepared
        listed = []
        if prepared.tool.repository:
            listed.append(_listing(Path(prepared.tool.repository), check, _changeable, into / "repo" if into else None))
        if prepared.recipe.name == GRADLE_RESOLUTION:  # its own records say, among the rest, which version a moving request selects
            modules = self._gradle_user_home() / "caches" / "modules-2"
            listed.append(_listing(modules, check, _is_record, into / "home" / "caches" / "modules-2" if into else None))
        return replace(prepared, caches=_canonical(listed))

    def _own_files(self, prepared: Prepared, scratch: Path) -> None:
        """The person's settings and scripts for this run, as they were approved: the tool does not look at theirs."""
        maven = prepared.recipe.name in (MAVEN_TREE, COMPILE)
        theirs, own = (self._home / ".m2", scratch / "host") if maven else (self._gradle_user_home(), scratch / "home")
        for name, digest in prepared.tool.settings.items():
            if name == _GRADLES_MAVEN:
                continue
            if digest != "absent":
                data = _contents(theirs / name)
                if _sha(data) != digest:
                    raise NativeUnavailable("environment_changed")
            elif name in _EMPTY:  # Maven refuses a path that leads nowhere
                data = _EMPTY[name]
            else:
                continue
            with _new(own / name) as copy:
                copy.write(data)

    def _build_root(self, recipe: Recipe, files: frozenset[str]) -> str:
        module = recipe["module"]
        if recipe.name in (MAVEN_TREE, COMPILE):
            if _under(module, "pom.xml") not in files:
                raise NativeUnavailable("module_missing")
            above = [folder for folder in _ancestors(module) if any(name.startswith(_under(folder, ".mvn/")) for name in files)]
            if recipe.name == MAVEN_TREE:
                return above[0] if above else module
            chain = [folder for folder in _ancestors(module) if _under(folder, "pom.xml") in files]
            return above[0] if above and above[0] in chain else chain[-1]
        if recipe.name == GRADLE_RESOLUTION:
            if not any(_under(module, name) in files for name in (*_GRADLE_BUILD, *_GRADLE_ROOT)):
                raise NativeUnavailable("module_missing")
            roots = [folder for folder in _ancestors(module) if any(_under(folder, name) in files for name in _GRADLE_ROOT)]
            if not roots:
                raise NativeUnavailable("no_settings")
            return roots[0]
        roots = [folder for folder in _ancestors(module) if _under(folder, "uv.lock") in files]
        if not roots:
            raise NativeUnavailable("module_missing")
        return roots[0]

    def _reject_hidden(self, recipe: Recipe, files: frozenset[str]) -> None:
        folders = set(_ancestors(recipe["module"]))
        if recipe.name == GRADLE_RESOLUTION:  # and each build that takes part in it
            folders |= {path.rpartition("/")[0] or "." for path in files if path.rsplit("/", 1)[-1] in _GRADLE_ROOT}
            folders |= {f"{before}buildSrc" for before, found, _ in (path.partition("buildSrc/") for path in files) if found}
        for folder in sorted(folders):
            for name in _BUILD_INPUTS[recipe.name]:
                path = _under(folder, name)
                if path not in files and os.path.lexists(self._root / path):
                    raise NativeUnavailable("hidden_input")

    def _maven_risk(self, recipe: Recipe, kept: Mapping[str, bytes]) -> Callable[[NativeGraph], None]:
        poms = {path: data for path, data in kept.items() if path.rsplit("/", 1)[-1] == "pom.xml"}
        return maven_project_risk(_under(recipe["module"], "pom.xml"), poms, lambda path: os.path.lexists(self._root / path))

    # the installed tools ----------------------------------------------------------------------------------------------------------

    def _tool(
        self,
        recipe: Recipe,
        root: str,
        kept: Mapping[str, bytes],
        files: Mapping[str, str] | None,
        *,
        check: Callable[[], None],
        trust_times: bool,
    ) -> _Tool:
        def tree(folder: Path, without: tuple[str, ...] = ()) -> str:
            return self._tree_digest(folder, check=check, trust_times=trust_times, without=without)

        if recipe.name == UV_IMPORT:
            return self._uv(root, trust_times=trust_times)
        java, jdk, java_version = self._jdk()
        if recipe.name == GRADLE_RESOLUTION:
            changing = any(_GRADLE_SCRIPT.search(path) and _CHANGING.search(data) for path, data in kept.items())
            for path, data in kept.items():
                check()
                if _GRADLE_SCRIPT.search(path) and reaches_outside(path, data):
                    raise NativeUnavailable("outside_build")
                if path.endswith("gradle-daemon-jvm.properties"):
                    raise NativeUnavailable("gradle_jdk")
                if path.endswith("gradle.properties"):
                    _reject_moved(data)
            home, version, entry = self._gradle(kept.get(_under(root, "gradle/wrapper/gradle-wrapper.properties")))
            user = self._gradle_user_home()
            scripts = _user_scripts(user)
            if any(
                file.is_file() and reaches_outside(file.name, _bytes(file), copied=False)
                for file in (*scripts, *_scripts_in(home / "init.d"))
            ):
                raise NativeUnavailable("outside_build")
            changing = changing or any(
                file.is_file() and _CHANGING.search(_bytes(file)) for file in (*scripts, *_scripts_in(home / "init.d"))
            )
            outside = [user / "gradle.properties", *scripts]
            settings = {file.relative_to(user).as_posix(): self._outside(file) for file in outside}
            # says where a build's mavenLocal() lies; Maven's global one is found by a variable that is not passed on
            settings[_GRADLES_MAVEN] = self._outside(self._home / ".m2" / "settings.xml")
            if (user / "gradle.properties").is_file():
                _reject_moved(_bytes(user / "gradle.properties"))
            try:
                repository = self._local_repository()
                places = _places(repository, user)
            except NativeUnavailable:  # a build that uses Maven Central alone never looks there; no report is kept
                repository, places = None, _places(user)
            name, reads = "Gradle", " and ".join(map(self._shown, filter(None, (user, repository))))
            digests = {"tool": tree(home, _GRADLE_READING), "jdk": tree(jdk), "places": places}
        else:
            home, version, entry = self._maven()
            self._check_mvn_folder(root, kept)
            repository = self._local_repository(home)
            settings = {name: self._outside(self._home / ".m2" / name) for name in _MAVEN_SETTINGS}
            try:
                named = [file for file in (self._home / ".m2" / "settings.xml", home / "conf" / "settings.xml") if file.is_file()]
                changing = any(names_a_list(_contents(file)) for file in named)  # a profile's property can be a dependency's version
                said = [_contents(file) for file in named]
                if any(map(switches_on_a_file, said)):
                    raise NativeUnavailable("outside_maven")
            except OSError, ReportRefused:
                raise NativeUnavailable("local_repository") from None
            name, reads = "Maven", self._shown(repository)
            copied = self._copied(files, check) if files is not None else lambda *_: True  # looked at before the run
            digests = {"tool": tree(home), "jdk": tree(jdk), "places": _places(repository)}
            digests["elsewhere"] = self._elsewhere(repository, jdk.resolve(), home.resolve(), check, trust_times=trust_times)
            if recipe.name == COMPILE:
                digests["parents"] = self._outside_parents(root, kept, repository, said, check, copied)
            if recipe.name == MAVEN_TREE:
                digests["plugin"] = self._plugin(repository)
                try:
                    reject_outside(
                        _under(recipe["module"], "pom.xml"), kept, _released(repository, check), said, compiles=False, copied=copied
                    )
                except ReportRefused as refused:
                    raise NativeUnavailable(refused.reason) from None
                except OSError:
                    raise NativeUnavailable("pom_unread") from None
        return _Tool(
            f"{name} {version} on JDK {java_version}",
            version,
            java.as_posix(),
            home.as_posix(),
            entry.as_posix(),
            root,
            digests,
            reads,
            settings,
            changing=changing,
            repository=repository.as_posix() if repository else "",
        )

    def _installed(self, place: Path) -> bool:
        """Not a file of the workspace, which is nobody's installed tool."""
        return not any(one.is_relative_to(self._root) for one in (Path(os.path.abspath(place)), place.resolve()))

    def _which(self, name: str) -> str | None:
        """As `shutil.which`, which on Windows looks into this process's own folder first, often the workspace."""
        for folder in self._environ.get("PATH", "").split(os.pathsep):
            found = shutil.which(os.path.join(folder, name)) if os.path.isabs(folder) else None
            if found and self._installed(Path(found)):
                return found
        return None

    def _jdk(self) -> tuple[Path, Path, str]:
        name = "java.exe" if sys.platform == "win32" else "java"
        candidates = [Path(self._environ["JAVA_HOME"]).resolve()] if self._environ.get("JAVA_HOME") else []  # a link can be led elsewhere
        if not candidates and (found := self._which("java")):
            candidates = [Path(found).resolve().parent.parent]
        for home in candidates:
            release = home / "release"
            if (home / "bin" / name).is_file() and release.is_file() and self._installed(home):
                version = re.search(r'^JAVA_VERSION="([^"]+)"', _text(release), re.M)
                if version and _VERSION.fullmatch(version.group(1)):
                    return home / "bin" / name, home, version.group(1)
        raise NativeUnavailable("no_jdk")

    def _maven(self) -> tuple[Path, str, Path]:
        found = self._which("mvn")
        if found:
            home = Path(found).resolve().parent.parent
            boot, core = sorted((home / "boot").glob("plexus-classworlds-*.jar")), sorted((home / "lib").glob("maven-core-*.jar"))
            version = core[0].stem.removeprefix("maven-core-") if len(core) == 1 else ""
            # Maven 4 reads settings and extension files this check does not bind
            if len(boot) == 1 and version.startswith("3.") and _VERSION.fullmatch(version) and (home / "bin" / "m2.conf").is_file():
                return home, version, boot[0]
        raise NativeUnavailable("no_maven")

    def _gradle(self, wrapper: bytes | None) -> tuple[Path, str, Path]:
        """The installed distribution of the wrapper's own version; the wrapper itself is never run. Without a wrapper, GRADLE_HOME or PATH."""
        wanted = None
        candidates: list[Path] = []
        if wrapper is not None:
            stated = _WRAPPER_VERSION.search(wrapper.decode("utf-8", "replace").replace("\\", ""))
            if stated is None:
                raise NativeUnavailable("no_gradle")
            wanted = stated.group(1)
            for kind in ("bin", "all"):
                candidates.extend(
                    sorted((self._gradle_user_home() / "wrapper" / "dists").glob(f"gradle-{wanted}-{kind}/*/gradle-{wanted}"))
                )
        if self._environ.get("GRADLE_HOME"):
            candidates.append(Path(self._environ["GRADLE_HOME"]))
        if found := self._which("gradle"):
            candidates.append(Path(found).resolve().parent.parent)
        for home in candidates:
            for pattern, prefix in (
                ("gradle-gradle-cli-main-*.jar", "gradle-gradle-cli-main-"),
                ("gradle-launcher-*.jar", "gradle-launcher-"),
            ):
                jars = sorted((home / "lib").glob(pattern))
                version = jars[0].stem.removeprefix(prefix) if len(jars) == 1 else ""
                if _VERSION.fullmatch(version) and wanted in (None, version) and self._installed(home):
                    return home, version, jars[0]
        raise NativeUnavailable("no_gradle")

    def _gradle_user_home(self) -> Path:
        named = self._environ.get("GRADLE_USER_HOME")
        return Path(named) if named else self._home / ".gradle"

    def _uv(self, root: str, *, trust_times: bool) -> _Tool:
        found = self._which("uv")
        if not found:
            raise NativeUnavailable("no_uv")
        venv = self._root / root / ".venv"
        python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        config = venv / "pyvenv.cfg"
        if not python.is_file() or not config.is_file():
            raise NativeUnavailable("no_environment")
        written = _text(config)
        # as Python itself reads it; without a word on it, Python takes them
        stated = {
            key.strip().lower(): value.strip()
            for key, found, value in (line.partition("=") for line in re.split(r"\r\n?|\n", written))
            if found
        }
        if stated.get("include-system-site-packages", "").lower() != "false":
            raise NativeUnavailable("system_packages")
        packages = [venv / "Lib" / "site-packages"] if sys.platform == "win32" else sorted((venv / "lib").glob("python*/site-packages"))
        base = Path(stated.get("home", ""))
        # what that Python itself runs when uv asks it for its version
        own = [base / "Lib"] if sys.platform == "win32" else sorted(base.parent.glob("lib/python*"))
        names = (
            [
                f"{entry.name}:{self._outside(entry) if entry.suffix in ('.pth', '.py') else ''}"
                for folder in packages
                for entry in _entries(folder)
            ]
            + [  # they say which package a module is of, and its version
                f"{file.parent.name}/{file.name}:{self._file_digest(file, trust_times=trust_times)}"
                for folder in packages
                for entry in _entries(folder)
                for file in (entry / "METADATA", entry / "RECORD", entry / "top_level.txt", entry / "direct_url.json")
                if file.is_file()
            ]
            + [self._outside(folder / "sitecustomize.py") for folder in own]
        )
        digests = {
            "uv": self._file_digest(Path(found).resolve(), trust_times=trust_times),
            "python": self._file_digest(python, trust_times=trust_times),
            "base": _sha(
                "".join(self._file_digest(file, trust_times=trust_times) for file in _base_python(python, stated.get("home", ""))).encode()
            ),
            "config": self._outside(config),
            "packages": _sha("\n".join(names).encode()),
        }
        version = re.search(r"^version(?:_info)?\s*=\s*([0-9]+\.[0-9]+\.[0-9]+)", written, re.M)
        exact = version.group(1) if version else ""
        label = f"uv with the project's Python {exact}" if exact else "uv with the project's Python"
        return _Tool(label, exact, Path(found).resolve().as_posix(), python.as_posix(), "", root, digests, "", {})

    def _check_mvn_folder(self, root: str, kept: Mapping[str, bytes]) -> None:
        start = self._root / root
        nearest = next((folder for folder in (start, *start.parents) if (folder / ".mvn").is_dir()), start)
        if not nearest.is_relative_to(self._root):
            raise NativeUnavailable("maven_above")
        if _under(root, ".mvn/jvm.config") in kept or _under(root, ".mvn/extensions.xml") in kept:
            raise NativeUnavailable("maven_config")
        text = kept.get(_under(root, ".mvn/maven.config"), b"").decode("utf-8", "replace")
        if any(line.strip() and not _MAVEN_OPTION.fullmatch(line.strip()) for line in text.splitlines()):
            raise NativeUnavailable("maven_config")

    def _local_repository(self, maven: Path | None = None) -> Path:
        for settings in (self._home / ".m2" / "settings.xml", *([maven / "conf" / "settings.xml"] if maven else [])):
            if not settings.is_file():
                continue
            try:
                document = ElementTree.fromstring(_contents(settings), forbid_dtd=True)
            except OSError, ElementTree.ParseError, DefusedXmlException:
                raise NativeUnavailable("local_repository") from None
            named = [(item.text or "").strip() for item in document if str(item.tag).rpartition("}")[2] == "localRepository"]
            if named and named[0]:
                path = named[0].replace("${user.home}", self._home.as_posix())
                if "${" in path or not Path(path).is_absolute():
                    raise NativeUnavailable("local_repository")
                return Path(path)
        return self._home / ".m2" / "repository"

    def _made_here(self, prepared: Prepared, graph: NativeGraph, check: Callable[[], None]) -> bool:
        """Whether anything the graph was made from may have been put in the local repository on this computer, by `mvn install`, say:
        that can change under the same version, so no kept report may rest on it. Where a file came from is Maven's own record."""
        if not prepared.tool.repository or prepared.tool.changing:
            return True
        repository = Path(prepared.tool.repository)
        waiting = [tuple(node.coordinate.split(":", 2)) for node in graph.nodes if node.id != graph.root and not node.project]
        try:
            if prepared.recipe.name == MAVEN_TREE:
                waiting += module_sources(_under(prepared.recipe["module"], "pom.xml"), prepared.build_files)
            seen: set[tuple[str, ...]] = set()
            while waiting:
                check()
                group, artifact, version = source = waiting.pop()
                if source in seen:
                    continue
                seen.add(source)
                if "${" in group + artifact:
                    return True
                folder = repository.joinpath(*group.split("."), artifact)
                if "${" in version:  # whichever it is
                    for each in folder.iterdir() if folder.is_dir() else ():
                        check()
                        if each.is_dir():
                            waiting.append((group, artifact, each.name))
                elif _put_here(folder, version, check):
                    return True
                elif (pom := folder / version / f"{artifact}-{version}.pom").is_file():
                    waiting += pom_sources(_contents(pom))
        except OSError, PomRejected:
            return True
        return False

    def _copied(self, files: Mapping[str, str], check: Callable[[], None]) -> Copied:
        """What the copy has: it lacks what the file policy leaves out, and empty folders."""
        there = {
            os.path.normcase(os.path.join(*(path.split("/")[:length] or ["."]))) for path in files for length in range(path.count("/") + 2)
        }

        def copied(path: str, below: str | None = None, besides: tuple[str, ...] = ()) -> bool:
            path = os.path.normpath(path.lstrip("/\\"))
            if below is None:
                return os.path.normcase(path) in there or not os.path.lexists(self._root / path)
            for folder, folders, names in os.walk(self._root / path, followlinks=True):
                check()
                real = os.path.realpath(folder)
                if f"{os.path.realpath(os.path.dirname(folder))}{os.sep}".startswith(f"{real}{os.sep}"):  # a link back up
                    folders.clear()
                    continue
                inner = os.path.relpath(folder, self._root)
                if any(
                    name.lower().endswith(below)
                    and name.lower() not in besides
                    and os.path.normcase(os.path.normpath(os.path.join(inner, name))) not in there
                    for name in names
                ):
                    return False
            return True

        return copied

    def _reject_left_out(self, taken: Any, files: Mapping[str, str], check: Callable[[], None]) -> list[tuple[str, str]]:
        """Refuses what Gradle answered when a project that took part has a build file, or a repository a file, that the copy lacks.
        Returns each of them once."""
        copied = self._copied(files, check)
        try:
            named = sorted({(str(kind), str(path)) for kind, path in taken})
        except ValueError, TypeError:
            raise NativeUnavailable("malformed") from None
        for kind, path in named:
            check()
            if kind == "build file":
                if not copied(path):
                    raise NativeUnavailable("hidden_input")
                continue
            if kind == "repository":
                if not copied(path) or not copied(path, "", (".ds_store", "thumbs.db", "desktop.ini")):
                    raise NativeUnavailable("hidden_marker")
                continue
            for folder in (path or ".", _under(path or ".", "buildSrc")):
                here = self._root / folder
                try:
                    scripts = [name for name in os.listdir(here) if _GRADLE_SCRIPT.search(name)] if here.is_dir() else []
                except OSError:
                    raise NativeUnavailable("unlistable") from None
                if not all(copied(_under(folder, name)) for name in (*scripts, *_BUILD_INPUTS[GRADLE_RESOLUTION])):
                    raise NativeUnavailable("hidden_input")
        return named

    def _outside_parents(
        self,
        root: str,
        kept: Mapping[str, bytes],
        repository: Path,
        settings: list[bytes],
        check: Callable[[], None],
        copied: Copied,
    ) -> str:
        """The parents `compile` takes from the local repository, by content. It answers for one JDK, so nothing it is made from may name
        another, or a compiler program."""
        try:
            if any(map(names_compiler, settings)):
                raise NativeUnavailable("other_jdk")
            found = compiler_risk(
                _under(root, "pom.xml"),
                kept,
                _released(repository, check),
                lambda path: os.path.lexists(self._root / path),
                settings,
                copied=copied,
            )
            return _canonical({name: _sha(data) for name, data in found.items()})
        except ReportRefused as refused:
            raise NativeUnavailable(refused.reason) from None
        except OSError, CoordinateRejected:
            raise NativeUnavailable("pom_unread") from None

    def _elsewhere(self, repository: Path, jdk: Path, maven: Path, check: Callable[[], None], *, trust_times: bool) -> str:
        """The files outside the copy that Maven would look for because a POM of its repository names them. Each must be absent, which
        counts for the approval; `_keep_absent` holds the run to it."""
        if not trust_times:
            self._pom_notes.clear()
        known, bound = self._folders(jdk, maven, check)
        return self._absent(self._poms(repository, check, self._pom_notes), repository, known, bound, check)

    def _absent(
        self, poms: list[str], repository: Path, known: Mapping[str, str], bound: Callable[[str], bool], check: Callable[[], None]
    ) -> str:
        found: set[str] = set()
        for file in poms:
            check()
            with _poms_read():
                found |= paths_elsewhere(_contents(Path(file), MAX_POM_BYTES), _released(repository, check), known, bound)
        absent = [_full(path) for path in sorted(found)]
        if any(map(os.path.lexists, absent)):
            raise NativeUnavailable("repository_pom")
        return _canonical(absent)

    def _keep_absent(self, tool: _Tool, scratch: Path, check: Callable[[], None]) -> None:
        """In the run's own repository those POMs name a path in its scratch folder instead: whatever appears meanwhile where they
        looked, Maven goes on as approved."""
        known, bound = self._folders(Path(tool.program).parent.parent.resolve(), Path(tool.home).resolve(), check)
        repository = Path(reachable_path(scratch / "repo", room=0))
        poms = self._poms(repository, check, {})
        if self._absent(poms, repository, known, bound, check) != tool.digests["elsewhere"]:
            raise NativeUnavailable("environment_changed")
        nowhere, changed, size = (scratch / "none").as_posix(), dict[str, bytes](), 0
        for file in poms:
            check()
            with _poms_read():
                data = _contents(Path(file), MAX_POM_BYTES)
                new = without_paths(data, _released(repository, check), known, bound, nowhere)
            if new != data:
                changed[file], size = new, size + len(new)
                if size > _MAX_OUTSIDE:
                    raise NativeUnavailable("tool_unreadable")
        for file, new in changed.items():  # once all are read: a parent counts for its children as it was
            os.unlink(file)  # a link to the person's own file
            with _new(Path(file)) as own:
                own.write(new)

    def _folders(self, jdk: Path, maven: Path, check: Callable[[], None]) -> tuple[dict[str, str], Callable[[str], bool]]:
        """What a POM can name of this computer's folders, and whether a path is in one of those looked at in full."""
        java = jdk / "jre" if (jdk / "jre" / "lib" / "rt.jar").is_file() else jdk  # so Java 8 names its own folder
        known = {"java.home": java.as_posix(), "env.JAVA_HOME": jdk.as_posix(), "maven.home": maven.as_posix()}
        home = self._home.as_posix()  # the run has an empty one, but a file there would change the person's own build
        known |= {"user.home": home, "env.USERPROFILE" if sys.platform == "win32" else "env.HOME": home}

        def bound(path: str) -> bool:  # as it is spelled too: a link to the tool from elsewhere can come to lead elsewhere
            check()
            places = Path(os.path.normpath(_full(path))), Path(os.path.realpath(_full(path)))
            # one that is not there is kept absent, as anywhere else
            return os.path.exists(_full(path)) and any(all(place.is_relative_to(tool) for place in places) for tool in (jdk, maven))

        return known, cache(bound)  # the same answer for the whole of a run

    def _poms(self, repository: Path, check: Callable[[], None], notes: dict[str, tuple[int, int, tuple[str, bool, bool]]]) -> list[str]:
        """Every POM of a repository that names a file, itself or through a parent whose path it can change by a property. `notes` holds,
        and gets, what each says."""

        def note(file: str) -> tuple[str, bool, bool]:
            check()
            facts, known = os.stat(file), notes.get(file)
            if known is None or known[:2] != (facts.st_size, facts.st_mtime_ns):
                with _poms_read():
                    known = facts.st_size, facts.st_mtime_ns, pom_note(_contents(Path(file), MAX_POM_BYTES))
                notes[file] = known
            return known[2]

        def refuse(_error: OSError) -> None:
            raise NativeUnavailable("tool_unreadable")

        def artifact(file: str) -> str:
            return Path(file).parent.parent.name.casefold()

        files: list[str] = []
        with _poms_read():
            # the links that `_listing` follows too
            for parent, _folders, names in os.walk(reachable_path(repository), onerror=refuse, followlinks=True):
                check()
                files += [os.path.join(parent, name) for name in names if name.endswith(".pom")]
                if len(files) > _MAX_CACHED:
                    raise NativeUnavailable("tool_unreadable")
            with ThreadPoolExecutor(8) as pool:
                said = dict(zip(files, pool.map(note, files), strict=True))
        children: dict[str, list[str]] = {}
        for file, (above, _names, _opens) in said.items():
            if above:
                children.setdefault(above.casefold(), []).append(file)
        found = {file for file, (_above, names_one, _opens) in said.items() if names_one}
        waiting = [artifact(file) for file, (_above, _names, opens) in said.items() if opens]
        while waiting:
            for file in children.pop(waiting.pop(), ()):
                found.add(file)
                waiting.append(artifact(file))
        return sorted(found)

    def _bare(self, tool: _Tool, folder: Path) -> None:
        """The project's environment without a package in it, for uv: it starts the Python it is given to learn its version."""
        python = Path(tool.home)
        own = folder / python.parent.name / python.name
        own.parent.mkdir(parents=True)
        config = _contents(python.parent.parent / "pyvenv.cfg")
        (folder / "pyvenv.cfg").write_bytes(config)
        if python.is_symlink():
            own.symlink_to(python.resolve())
        else:
            shutil.copy(python, own)
        if (_sha(config), self._file_digest(own, trust_times=False)) != (tool.digests["config"], tool.digests["python"]):
            raise NativeUnavailable("environment_changed")

    def _plugin(self, repository: Path) -> str:
        """Every JAR the reviewed plugin loads, by content; read in full each time."""
        for name, digest in _pins().items():
            group, artifact, _, version = name.split(":")
            jar = repository.joinpath(*group.split("."), artifact, version, f"{artifact}-{version}.jar")
            if self._outside(jar) != digest:
                raise NativeUnavailable("plugin_missing")
        return _canonical(_pins())

    def _outside(self, file: Path) -> str:
        """A file outside the workspace by its content, or "absent"."""
        try:
            return _sha(_contents(file))
        except FileNotFoundError, NotADirectoryError:
            return "absent"
        except OSError:
            raise NativeUnavailable("tool_unreadable") from None

    def _file_digest(self, file: Path, *, trust_times: bool) -> str:
        try:
            facts = file.stat()
            known = self._seen.get(str(file))
            if trust_times and known is not None and known[:2] == (facts.st_size, facts.st_mtime_ns):
                return known[2]
            with _plain(file) as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
        except OSError:
            raise NativeUnavailable("tool_unreadable") from None
        self._seen[str(file)] = (facts.st_size, facts.st_mtime_ns, digest)
        return digest

    def _tree_digest(self, folder: Path, *, check: Callable[[], None], trust_times: bool, without: tuple[str, ...] = ()) -> str:
        def refuse(_error: OSError) -> None:
            raise NativeUnavailable("tool_unreadable")

        files: list[Path] = []
        whole = hashlib.sha256()
        for parent, folders, names in os.walk(folder, onerror=refuse, followlinks=True):
            check()
            folders[:] = sorted(name for name in folders if parent != str(folder) or name not in without)
            files.extend(Path(parent, name) for name in names)
            if len(files) > MAX_FILES:
                raise NativeUnavailable("tool_unreadable")
            whole.update(f"{Path(parent).relative_to(folder).as_posix()}/\n".encode())  # an empty one can switch a profile too
        for file in sorted(files):
            check()
            whole.update(f"{file.relative_to(folder).as_posix()}\0{self._file_digest(file, trust_times=trust_times)}\n".encode())
        return whole.hexdigest()

    def _child_environment(self, recipe: Recipe, tool: _Tool, scratch: str) -> dict[str, str]:
        """Built from nothing: no variable of this process reaches the tool unless it is named here."""
        temporary = f"{scratch}/temp"
        if sys.platform == "win32":
            system = self._environ.get("SYSTEMROOT", "C:\\Windows")
            env = {"SYSTEMROOT": system, "WINDIR": system, "SYSTEMDRIVE": self._environ.get("SYSTEMDRIVE", "C:")}
            env |= {"USERPROFILE": str(self._home), "TEMP": temporary, "TMP": temporary}
            # Python asks Windows for the machine and reads this when the answer is late; the import script compares it
            env["PROCESSOR_ARCHITECTURE"] = self._environ.get("PROCESSOR_ARCHITECTURE") or platform.machine()
            path = [f"{system}\\System32"]
        else:
            env = {"HOME": str(self._home), "TMPDIR": temporary, "LC_ALL": "C.UTF-8"}
            path = ["/usr/bin", "/bin"]
        if recipe.name == UV_IMPORT:
            env |= {"UV_CACHE_DIR": f"{scratch}/cache", "UV_PYTHON_DOWNLOADS": "never"}
            env |= {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": f"{scratch}/cache/bytecode"}
        else:
            java = Path(tool.program).parent
            env["JAVA_HOME"] = str(java.parent)
            path.insert(0, str(java))
        if recipe.name == GRADLE_RESOLUTION:
            env["GRADLE_USER_HOME"] = f"{scratch}/home"
        elif recipe.name != UV_IMPORT:
            env["USERPROFILE" if sys.platform == "win32" else "HOME"] = f"{scratch}/home"
        return {**env, "PATH": os.pathsep.join(path)}

    def _shown(self, path: Path) -> str:
        """A tool's own folder for the person, without the account's name."""
        try:
            return f"~/{path.relative_to(self._home).as_posix()}"
        except ValueError:
            return path.as_posix()

    # running one ------------------------------------------------------------------------------------------------------------------

    def run(self, recipe: Recipe, execute: Execute, *, deadline: float, cancelled: Callable[[], bool]) -> NativeResult:
        """Copy, check, then run. Raises `CommandStopped` when nothing may start, or when the run was stopped."""

        def check() -> None:
            if cancelled():
                raise CommandStopped("cancelled", "cancelled")
            if time.monotonic() >= deadline:
                raise CommandStopped("timed_out", "timed out while the workspace was being copied, so nothing ran")

        if recipe.binding is None:
            raise CommandStopped("not_started", "it was not bound to what it runs on; plan again")
        _sweep()
        try:
            scratch = Path(tempfile.mkdtemp(prefix=_PREFIX)).resolve()
        except OSError as error:
            raise CommandStopped("not_started", REASONS["copy_failed"]) from error
        left = ""
        try:
            try:
                result = self._run_in(scratch, recipe, execute, check=check, cancelled=cancelled, deadline=deadline)
            finally:
                if not _remove(scratch):
                    left = f"; its copy of the workspace could not be removed from the temporary folder: {scratch.name}"
        except CommandStopped as stopped:
            if left:
                raise CommandStopped(stopped.outcome, f"{stopped}{left}", left_files=True) from stopped
            raise
        if left:  # what it found is said, and what it left is an effect
            raise CommandStopped("files_left", f"{result.text}{left}", left_files=True)
        return result

    def _run_in(
        self, scratch: Path, recipe: Recipe, execute: Execute, *, check: Callable[[], None], cancelled: Callable[[], bool], deadline: float
    ) -> NativeResult:
        work = scratch / "work"

        def copy(path: str, data: bytes) -> None:
            target = reachable_path(work.joinpath(*path.split("/")))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "xb") as handle:
                handle.write(data)

        try:
            for name in ("work", "repo", "home", "host", "out", "temp", "cache"):
                (scratch / name).mkdir()
            prepared = self._with_caches(self._prepare(recipe, planned={}, sink=copy, check=check), check, scratch)
            if recipe.name != UV_IMPORT:
                self._own_files(prepared, scratch)
            if recipe.name in (MAVEN_TREE, COMPILE):
                self._keep_absent(prepared.tool, scratch, check)
            for name, text in _HOST_FILES.items():
                (scratch / "host" / name).write_text(text, encoding="utf-8", newline="\n")
            if recipe.name == UV_IMPORT:
                locked = _locked(work / _under(prepared.invocation.root, "uv.lock"), prepared.tool.version)
                (scratch / "host" / "lock.json").write_text(json.dumps(locked), encoding="utf-8")
                self._bare(prepared.tool, scratch / "host" / "venv")
            log = open(scratch / "out" / "log", "xb")  # noqa: SIM115 - closed below, once the tool has ended
        except NativeUnavailable as refused:
            raise CommandStopped("not_started", str(refused)) from refused
        except OSError as error:
            raise CommandStopped("not_started", REASONS["copy_failed"]) from error
        with log:
            if prepared.approval != recipe.binding:
                raise CommandStopped("not_started", CHANGED)
            check()
            here = scratch.as_posix()
            invocation = replace(prepared.invocation, scratch=here)
            env = {name: value.replace(_SCRATCH, str(scratch) if name != "PATH" else here) for name, value in prepared.env.items()}
            finished = execute(invocation, env, log)

        def unless_cancelled() -> None:  # it has run: `check` would say that nothing did
            if cancelled():
                raise CommandStopped("cancelled", "cancelled")

        def in_time() -> None:
            unless_cancelled()
            if time.monotonic() >= deadline:
                raise NativeUnavailable("late")

        taken: list[tuple[str, str]] = []
        try:
            result = self._result(recipe, finished, scratch, prepared.build_files)
            if recipe.name == GRADLE_RESOLUTION:
                lines = _read_whole(scratch / "out" / "taken", MAX_REPORT_BYTES).splitlines()
                taken = self._reject_left_out(map(json.loads, lines), prepared.files, in_time)
            after = self._tool(recipe, invocation.root, prepared.build_files, None, check=unless_cancelled, trust_times=True)
            if after != prepared.tool:
                raise NativeUnavailable("environment_changed")
        except (NativeUnavailable, ReportRefused) as refused:
            other = refused.reason == "plugin_changed" and prepared.tool.version != REVIEWED_MAVEN
            return NativeResult("unresolved", "maven_version" if other else refused.reason)

        def still() -> None:  # its result stands by now; only keeping it can still be given up
            unless_cancelled()
            if time.monotonic() >= deadline:
                raise _Late

        with suppress(_Late):
            still()
        if result.graph is not None and self._store is not None:
            why = "something it rests on, or a plugin or catalog of its build, can change under the same version"
            try:
                made_here = (scratch / "out" / "moving_inputs").exists() or self._made_here(prepared, result.graph, still)
                still()
            except _Late:
                made_here, why = True, "there was no time left to check what it rests on"
            if made_here:
                return replace(result, note=f"{result.note}; not kept for later answers: {why}")
            if not self._publish(prepared, result.graph, taken):
                return replace(result, note=f"{result.note}; the report may not have been kept for later answers")
        return result

    def _result(self, recipe: Recipe, finished: subprocess.CompletedProcess[str], scratch: Path, kept: Mapping[str, bytes]) -> NativeResult:
        report = scratch / "out" / "report.json"
        if finished.returncode != 0:
            for reason in ("changing_build", "outside_build", "other_tasks", "local_ivy"):  # the host's own init script stopped the build
                if recipe.name == GRADLE_RESOLUTION and (scratch / "out" / reason).exists():
                    raise NativeUnavailable(reason)
            raise NativeUnavailable("unresolved")
        if recipe.name == COMPILE:
            return NativeResult("compiled")
        data = _read_whole(report, MAX_REPORT_BYTES)
        if recipe.name == UV_IMPORT:
            return _import_result(data)
        if recipe.name == MAVEN_TREE:
            judge = self._maven_risk(recipe, kept)
            log = _read_whole(scratch / "out" / "log", MAX_OUTPUT_FILE_BYTES).decode("utf-8", "replace")
            check_maven_log(log, realm=frozenset(_pins()), output=report.as_posix())
            graph = maven_graph(data)
            judge(graph)
        else:
            graph = gradle_graph(data)
        return NativeResult("resolved", note=f": {len(graph.nodes) - 1} selected components", graph=graph)


def _read_whole(path: Path, limit: int) -> bytes:
    """A file the tool wrote: a plain file of at most `limit` bytes in the scratch folder itself, so nothing it left there can hold or
    fill this process, or stand for a file elsewhere."""
    try:
        with _plain(path) as handle:
            named, opened = os.lstat(path), os.fstat(handle.fileno())  # the open file is what is looked at
            if not os.path.samestat(named, opened) or path.resolve() != path:
                raise NativeUnavailable("malformed")
            data = handle.read(limit + 1)
    except OSError:
        raise NativeUnavailable("malformed") from None
    if len(data) > limit:
        raise NativeUnavailable("report_too_large")
    return data


def _plain(path: Path) -> BufferedReader:
    """A plain file, open: a pipe in its place neither holds this process nor is read."""
    handle = open(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)), "rb")  # noqa: SIM115
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OSError("not a plain file")
    return handle


def _contents(file: Path, most: int | None = None) -> bytes:
    most = _MAX_OUTSIDE if most is None else most
    with _plain(file) as handle:
        size = os.fstat(handle.fileno()).st_size
        data = b"" if size > most else handle.read(size + 1)  # Python sets aside all it is asked for, thousands of times over
    if size > most or len(data) > size:
        raise OSError("too large, or still being written")
    return data


def _new(file: Path) -> BufferedWriter:
    os.makedirs(reachable_path(file.parent), exist_ok=True)
    return open(reachable_path(file), "xb")


def _read_through(file: str, own: Path | None, check: Callable[[], None]) -> str:
    """The hash of a file, and a copy of the same bytes."""
    digest = hashlib.sha256()
    with _plain(Path(reachable_path(file))) as handle, _new(own) if own else nullcontext() as copy:
        while data := handle.read(1 << 20):  # in parts: one may be gigabytes
            check()
            digest.update(data)
            if copy is not None:
                copy.write(data)
    return digest.hexdigest()


def _changeable(folder: Path, files: list[str], check: Callable[[], None]) -> bool:
    """Whether what lies in this folder of Maven's repository can change under its name. Only a release that was fetched cannot; Maven's
    lists of the versions there are, say, can."""
    release = any(os.path.basename(file).startswith(f"{folder.parent.name}-{folder.name}") for file in files)
    return not release or folder.name.upper().endswith("SNAPSHOT") or _put_here(folder.parent, folder.name, check)


def _is_record(folder: Path, _files: list[str], _check: Callable[[], None]) -> bool:
    """Of Gradle's module cache, all but the artifacts: the path of one of those holds its hash."""
    return "files-2.1" not in folder.parts


def _listing(
    folder: Path, check: Callable[[], None], read: Callable[[Path, list[str], Callable[[], None]], bool], into: Path | None = None
) -> str:
    """Every file of a cache by its path, size and time: whatever is fetched or installed there again changes it. Those of the folders
    that `read` names go by content too. `into` gets the same files: a copy of those, and a link to each of the others."""
    found: list[str] = []
    links: list[tuple[str, os.stat_result]] = []
    waiting, seen = [str(folder)] if folder.is_dir() else [], 0

    def link(entry: tuple[str, os.stat_result]) -> None:
        check()  # of those that wait, none starts once the run is given up
        (file, facts), target = entry, reachable_path(cast(Path, into) / Path(entry[0]).relative_to(folder))
        os.makedirs(os.path.dirname(target), exist_ok=True)
        try:
            if not facts.st_mode & stat.S_IWRITE:  # Windows would not let the link be removed
                raise OSError
            os.link(reachable_path(file), target)
        except OSError:  # another drive, say
            _read_through(file, cast(Path, into) / Path(file).relative_to(folder), check)
        now = os.stat(reachable_path(file))
        if (now.st_size, now.st_mtime_ns) != (facts.st_size, facts.st_mtime_ns):
            raise OSError("replaced")

    try:
        while waiting:
            here, files, noted = Path(waiting.pop()), dict[str, os.stat_result](), None
            with os.scandir(reachable_path(here)) as entries:
                for entry in entries:
                    check()
                    seen += 1
                    if seen > _MAX_CACHED:
                        raise NativeUnavailable("tool_unreadable")
                    path = str(here / entry.name)
                    if entry.is_dir():
                        waiting.append(path)
                    elif entry.name == _ORIGINS:  # says to which repositories a file is available, and when it was written
                        noted = _origins(here)
                        found.append("\0".join([path, *sorted(noted)]))
                    elif not entry.name.endswith(_BOOKKEEPING):
                        files[path] = facts = entry.stat()
                        found.append(f"{path}\0{facts.st_size}\0{facts.st_mtime_ns}")
            if noted is not None and into is not None:
                with _new(into / here.relative_to(folder) / _ORIGINS) as copy:  # Maven writes to it in place
                    copy.write("".join(f"{line}\n" for line in noted).encode())
            whole = bool(files) and read(here, list(files), check)
            for file, facts in files.items():
                if not whole and not os.path.basename(file).startswith("maven-metadata"):  # Maven's list of versions, wherever it lies
                    links.append((file, facts))
                    continue
                own = into / Path(file).relative_to(folder) if into else None
                found.append(f"{file}\0{_read_through(file, own, check)}")
        if into is not None:
            with ThreadPoolExecutor(8) as pool:  # there are thousands, and each waits for the disk
                for _ in pool.map(link, links):
                    check()
    except OSError:
        raise NativeUnavailable("tool_unreadable" if into is None else "copy_failed") from None
    return _sha("\n".join(sorted(found)).encode("utf-8", "surrogatepass"))


@contextmanager
def _poms_read() -> Iterator[None]:
    try:
        yield
    except ReportRefused:
        raise NativeUnavailable("repository_pom") from None
    except OSError:
        raise NativeUnavailable("tool_unreadable") from None


def _full(path: str) -> str:
    """One without a drive is on that of the copy, where Maven runs."""
    return os.path.join(tempfile.gettempdir(), path)


def _released(repository: Path, check: Callable[[], None]) -> Callable[[str, str, str], bytes | None]:
    def read(group: str, artifact: str, version: str) -> bytes | None:
        check()
        coordinate(group, artifact, version)
        pom = repository.joinpath(*group.split("."), artifact, version, f"{artifact}-{version}.pom")
        return _contents(pom, MAX_POM_BYTES) if pom.is_file() else None

    return read


def _user_scripts(user: Path) -> list[Path]:
    return [user / "init.gradle", user / "init.gradle.kts", *_scripts_in(user / "init.d")]


def _places(*folders: Path) -> str:
    """Where these folders really lie: one that leads elsewhere now holds other artifacts."""
    return _canonical([os.path.realpath(folder) for folder in folders])


def _origins(folder: Path) -> list[str]:
    """What Maven notes of the files of a version: `<file>><repository>=` a line."""
    record = folder / _ORIGINS
    lines = _contents(record).decode("utf-8", "replace").splitlines() if record.is_file() else []
    return [line for line in lines if not line.startswith("#")]


def _put_here(artifact: Path, version: str, check: Callable[[], None]) -> bool:
    """Whether a version in the local repository was installed there, or does not say which remote repository it came from."""
    local = artifact / "maven-metadata-local.xml"  # Maven's and Gradle's own list of what they installed
    if local.is_file() and f"<version>{version}</version>".encode() in _contents(local):
        return True
    folder = artifact / version
    files = []
    if folder.is_dir():
        with os.scandir(folder) as entries:  # one at a time, however many there are
            for count, file in enumerate(entries):
                check()
                if count >= _MAX_VERSION_FILES:
                    return True
                if file.name.endswith((".pom", ".jar", ".module")):
                    files.append(file.name)
    if not files:
        return False
    origins = [line.removesuffix("=").rpartition(">") for line in _origins(folder)]
    return any(not origin for name, _, origin in origins if name) or not set(files) <= {name for name, _, _ in origins}


def _base_python(python: Path, home: str) -> list[Path]:
    """The interpreter an environment was made from: its programs and its library, which change with any update of it. The one in the
    environment may lead there or be a copy; `home` is where it was taken from."""
    base = Path(home)
    if not home or not base.is_dir():
        raise NativeUnavailable("no_environment")
    if sys.platform == "win32":
        files = [file for kind in ("exe", "dll") for file in base.glob(f"python*.{kind}")]
    else:
        program = [file for file in base.glob("python*") if re.fullmatch(r"python[0-9.]*t?", file.name) and file.is_file()]
        libraries = [
            folder / name
            for folder in dict.fromkeys((base.parent, *(file.resolve().parent.parent for file in program)))
            for name in ("lib", "lib64")
        ]
        files = [*program, *(file for folder in libraries for file in (*folder.glob("libpython*"), *folder.glob("*/libpython*")))]
        files = [file for file in files if file.is_file()]
    if not files:
        raise NativeUnavailable("no_environment")
    return sorted({python.resolve(), *files})


def _reject_moved(properties: bytes) -> None:
    """Refuses a Gradle properties file that names one of `_MOVED`, in any spelling Java's own reader takes."""
    text = re.sub(r"\r\n?", "\n", properties.decode("latin-1"))
    text = re.sub(r"^[ \t\f]*[#!].*$", "", text, flags=re.M)  # a comment does not go on past its line, even after a backslash
    text = re.sub(r"(?<!\\)((?:\\\\)*)\\\n[ \t\f]*", r"\1", text)
    for line in text.split("\n"):
        found = _PROPERTY_KEY.match(line)
        assert found is not None
        key = re.sub(r"\\u([0-9A-Fa-f]{4})", lambda code: chr(int(code.group(1), 16)), found.group(1))
        if (reason := _MOVED.get(key.replace("\\", ""))) is not None:
            raise NativeUnavailable(reason)


def _scripts_in(folder: Path) -> list[Path]:
    """The init scripts Gradle takes from an `init.d` folder: those with a script's extension."""
    return sorted(file for file in folder.glob("*") if _GRADLE_SCRIPT.search(file.name)) if folder.is_dir() else []


_KEPT: Final = frozenset(path.rsplit("/", 1)[-1] for paths in _BUILD_INPUTS.values() for path in paths)


def _under(folder: str, name: str) -> str:
    return name if folder == "." else f"{folder}/{name}"


def _ancestors(module: str) -> list[str]:
    """The module's folder and each one above it, up to the workspace."""
    parts = [] if module == "." else module.split("/")
    return ["/".join(parts[:end]) or "." for end in range(len(parts), -1, -1)]


def _size(file: Path) -> int:
    try:
        return os.stat(reachable_path(file)).st_size
    except OSError:
        return 0


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> str:
    return _sha(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode())


def input_manifest(recipe: Recipe, files: Mapping[str, str]) -> str:
    """One recipe on these files, each by its sha256."""
    return _canonical({"files": dict(files), "recipe": recipe.name, "selectors": dict(recipe.selectors)})


def _text(file: Path) -> str:
    try:
        return _contents(file).decode("utf-8", "replace")
    except OSError:
        raise NativeUnavailable("tool_unreadable") from None


def _bytes(file: Path) -> bytes:
    try:
        return _contents(file)
    except OSError:
        raise NativeUnavailable("tool_unreadable") from None


def _entries(folder: Path) -> list[Path]:
    try:
        return sorted(
            entry
            for entry in folder.iterdir()
            if entry.suffix in (".dist-info", ".pth", ".egg-link") or entry.name in ("sitecustomize.py", "usercustomize.py")
        )
    except OSError:
        raise NativeUnavailable("no_environment") from None


@cache
def _pins() -> dict[str, str]:
    """Each JAR the reviewed tree plugin loads, as Maven names it, with its SHA-256."""
    data = json.loads(resources.files("optimus.context").joinpath("native_recipes.json").read_text(encoding="utf-8"))
    assert data["plugin"] == TREE_PLUGIN
    return {name: digest.removeprefix("sha256:") for name, digest in data["jars"].items()}


def _facts(recipe: Recipe, tool: _Tool, count: int) -> str:
    parts = [f"{tool.name}, {NATIVE_LABEL}", "Your environment variables are not passed to it"]
    if recipe.name == UV_IMPORT:
        parts.append("It imports the installed package, which runs that package's own code")
        return ". ".join(parts) + "."
    parts.append(f"It runs on a copy of {count:,} workspace files, without those your ignore rules or the file policy hide")
    if recipe.name in (GRADLE_RESOLUTION, COMPILE):
        parts.append("It runs this project's own build code and plugins, which can read and write files outside the copy")
    else:
        parts.append("It loads any build extension this project declares")
    if used := [name for name, digest in tool.settings.items() if digest != "absent" and "/" not in name]:
        parts.append(f"It uses your own {', '.join(used)}")
    if scripts := sum("/" in name for name in tool.settings):
        parts.append(f"It runs your own {scripts} script{'s' if scripts > 1 else ''} in init.d")
    parts.append(f"It uses the caches in {tool.reads} through copies and links, and takes the released artifacts there as unchanged")
    return ". ".join(parts) + "."


def _locked(lock: Path, python: str) -> dict[str, Any]:
    """Every registry version the lock holds, and those that apply to the environment this host takes the project's to be; the import
    script compares that with the Python it runs in."""
    everywhere: dict[str, list[str]] = {}
    try:
        parsed = parse_uv_lock(lock.read_bytes())
        for package in parsed.packages:
            if package.indexed and package.version:
                everywhere.setdefault(package.name, []).append(package.version)
        target = target_environment(python=python, platform=sys.platform, machine=platform.machine()) if python else None
        taken_for = ["cpython", python, sys.platform, platform.machine()]
        return {"locked": everywhere, "here": versions_for(parsed, target) if target else {}, "taken_for": taken_for}
    except UvRejected:
        raise NativeUnavailable("lock_unread") from None


_IMPORT_REASONS: Final = (
    "not_installed",
    "ambiguous",
    "not_locked",
    "other_source",
    "version",
    "other_module",
    "lock_branch",
    "import_failed",
)


def _import_result(data: bytes) -> NativeResult:
    try:
        report = json.loads(data)
        state, name, version = report["state"], report["distribution"], report["version"]
    except ValueError, KeyError, TypeError:
        raise NativeUnavailable("malformed") from None
    if state != "imported":
        raise NativeUnavailable(state if state in _IMPORT_REASONS else "malformed")
    if not (isinstance(name, str) and isinstance(version, str) and re.fullmatch(r"[a-z0-9-]+", name) and _VERSION.fullmatch(version)):
        raise NativeUnavailable("malformed")
    return NativeResult("imported", note=f" from {name}=={version}, its locked version")


def _remove(scratch: Path) -> bool:
    """The copy holds the person's source: it goes in every case, and one that would not go is logged and said."""
    until = time.monotonic() + _CLEANUP_SECONDS
    errors: list[BaseException] = []
    while True:
        errors.clear()
        # what lies deep in it may be past the length limit; one file that will not go keeps none of the others
        shutil.rmtree(reachable_path(scratch, room=0), onexc=lambda _call, _path, error: errors.append(error))
        kept = next((error for error in errors if not isinstance(error, FileNotFoundError)), None)
        if kept is None:
            return True
        if time.monotonic() >= until:  # a file can still be open for a moment after its process ended
            _log.warning(
                "a native check's copy could not be removed: %s errno=%s folder=%s",
                type(kept).__name__,
                getattr(kept, "errno", None),
                scratch.name,
            )
            return False
        time.sleep(0.2)


def _sweep() -> None:
    """Removes the copies of checks that ended with their process: a closed IDE, say. None that runs is this old."""
    with suppress(OSError):
        for folder in Path(tempfile.gettempdir()).glob(f"{_PREFIX}*"):
            facts = folder.lstat()
            if stat.S_ISDIR(facts.st_mode) and time.time() - facts.st_mtime > _STALE_SECONDS:
                shutil.rmtree(reachable_path(folder, room=0), ignore_errors=True)


_HOST_FILES: Final = {
    "report.init.gradle": """\
import groovy.json.JsonOutput
import org.gradle.api.artifacts.DependencyResolutionListener
import org.gradle.api.artifacts.ExternalModuleDependency
import org.gradle.api.artifacts.ResolvableDependencies
import org.gradle.api.artifacts.component.ModuleComponentIdentifier
import org.gradle.api.artifacts.component.ModuleComponentSelector
import org.gradle.api.artifacts.component.ProjectComponentIdentifier
import org.gradle.api.artifacts.repositories.IvyArtifactRepository
import org.gradle.api.artifacts.result.ResolvedDependencyResult

def wanted = new File(System.getProperty('optimus.module')).canonicalFile
def named = System.getProperty('optimus.configuration')
def output = new File(System.getProperty('optimus.report'))
def work = new File(output.parentFile.parentFile, 'work').canonicalFile.toPath()
def refuse = { reason ->
    new File(output.parentFile, reason).text = ''
    throw new GradleException(reason)
}
// what decides the build itself, a plugin or a version catalog, is not in the report's graph: say when it can change under its name,
// as a moving version, or as anything from a folder elsewhere. A file that is not from this run's own folders was not looked at: it is
// refused before its code is loaded
def fixed = [work.parent, gradle.gradleHomeDir.canonicalFile.toPath()]
def reporting = []
def moving = { new File(output.parentFile, 'moving_inputs').text = '' }
def moves = { version -> version.toUpperCase().endsWith('SNAPSHOT') || version.startsWith('latest.') || version.any { '[](),+'.contains(it) } }
gradle.addListener(new DependencyResolutionListener() {
    void beforeResolve(ResolvableDependencies dependencies) {}
    void afterResolve(ResolvableDependencies dependencies) {
        def result = dependencies.resolutionResult
        if (result.allComponents.any { it.id instanceof ModuleComponentIdentifier && moves(it.id.version) } ||
            result.allDependencies.any { it.requested instanceof ModuleComponentSelector && moves(it.requested.version) } ||
            dependencies.dependencies.any { it instanceof ExternalModuleDependency && it.changing }) moving()
        if (reporting) return
        def files = dependencies.artifactView { view -> view.lenient(true) }.files
        if (files.any { file -> !fixed.any { file.canonicalFile.toPath().startsWith(it) } }) refuse('changing_build')
    }
})
def buildInputs = { repositories ->
    def elsewhere = { folder -> !folder.canonicalFile.toPath().startsWith(work) }
    if (repositories.any { (it.hasProperty('url') && it.url?.scheme == 'file' && elsewhere(new File(it.url))) ||
            (it.hasProperty('dirs') && it.dirs.any(elsewhere)) }) moving()
}
// the host compares each project and repository that took part with what the workspace has there
def taken = { kind, folders ->
    folders.collect { it.canonicalFile.toPath() }.findAll { it.startsWith(work) }.each {
        def path = work.relativize(it).toString().replace(File.separator, '/')
        new File(output.parentFile, 'taken').append(JsonOutput.toJson([kind, path]) + '\\n', 'UTF-8')
    }
}
def takenFrom = { repositories ->
    // an Ivy repository's patterns can each lead to a folder of their own
    repositories.findAll { it instanceof IvyArtifactRepository }.each {
        if (!it.respondsTo('additionalIvyPatterns')) refuse('local_ivy')
        def places = [it.url] + it.additionalIvyPatterns() + it.additionalArtifactPatterns()
        if (!places.every { place -> place == null || place.toString() ==~ /(?i)https?:.*/ }) refuse('local_ivy')
    }
    taken('repository', repositories.collectMany {
        def urls = [it.hasProperty('url') ? it.url : null] + (it.hasProperty('artifactUrls') ? it.artifactUrls : [])
        urls.findAll { url -> url?.scheme == 'file' }.collect { url -> new File(url) } + (it.hasProperty('dirs') ? it.dirs : [])
    })
}
def inside = { folders -> if (!folders.every { it.canonicalFile.toPath().startsWith(work) }) refuse('outside_build') }

// the host has read every script for what it names; these catch what code put together, a project's place before it is evaluated
def own = []
def shares = []
def allTaken = {
    shares.each { takenFrom(it) }
    gradle.rootProject.allprojects.each {
        takenFrom(it.buildscript.repositories)
        takenFrom(it.repositories)
    }
}
gradle.settingsEvaluated { settings ->
    if (settings.hasProperty('includedBuilds')) inside(settings.includedBuilds*.rootDir)
    buildInputs(settings.pluginManagement.repositories)
    buildInputs(settings.buildscript.repositories)
    def shared = settings.hasProperty('dependencyResolutionManagement') ? settings.dependencyResolutionManagement : null
    shares.addAll([settings.pluginManagement.repositories, settings.buildscript.repositories])
    if (shared) shares << shared.repositories
    shares.each { takenFrom(it) }
    if (shared && (gradle.parent != null || shared.hasProperty('versionCatalogs') && shared.versionCatalogs.size() > 0)) {
        buildInputs(shared.repositories)
    }
}
gradle.projectsEvaluated {
    gradle.rootProject.allprojects.each {
        buildInputs(it.buildscript.repositories)
        if (gradle.parent != null) buildInputs(it.repositories)  // buildSrc, or an included build
        takenFrom(it.buildscript.repositories)  // now too: an included build may never have a task graph
        takenFrom(it.repositories)
    }
}
gradle.projectsLoaded {
    taken('project', gradle.rootProject.allprojects*.projectDir)
    taken('build file', gradle.rootProject.allprojects*.buildFile)
    inside(gradle.rootProject.allprojects.collectMany { [it.projectDir, it.buildFile] })
}
gradle.taskGraph.whenReady { graph ->
    allTaken()
    inside(gradle.includedBuilds*.projectDir)
    if (gradle.parent == null) {
        def tasks = graph.allTasks
        if (own.size() != 1 || tasks.size() != 1 || !tasks[0].is(own[0].get())) refuse('other_tasks')
        reporting << true
    }
}

gradle.allprojects { project ->
    if (project.projectDir.canonicalFile == wanted) {
        own << project.tasks.register('optimusResolution') {
            doLast {
                def label = { id ->
                    if (id instanceof ModuleComponentIdentifier) return "${id.group}:${id.module}:${id.version}".toString()
                    if (id instanceof ProjectComponentIdentifier) return id.hasProperty('buildTreePath') ? id.buildTreePath : id.projectPath
                    return '?'
                }
                def configuration = project.configurations.getByName(named)
                def result = configuration.incoming.resolutionResult
                def edges = result.allDependencies
                allTaken()  // as they are by now: a build can add one at any time
                def resolved = edges.findAll { it instanceof ResolvedDependencyResult }
                output.text = JsonOutput.toJson([
                    root: label(result.root.id),
                    unresolved: edges.size() - resolved.size(),
                    changing: configuration.allDependencies.any { it instanceof ExternalModuleDependency && it.changing },
                    nodes: result.allComponents.collect { [
                        id: label(it.id),
                        project: it.id instanceof ProjectComponentIdentifier,
                        causes: it.selectionReason.descriptions.collect { reason -> reason.cause.name() },
                    ] },
                    edges: resolved.collect { [
                        from: label(it.from.id),
                        to: label(it.selected.id),
                        module: it.requested instanceof ModuleComponentSelector ? "${it.requested.group}:${it.requested.module}".toString() : '',
                        requested: it.requested instanceof ModuleComponentSelector ? it.requested.version : '',
                        constraint: it.constraint,
                    ] },
                ])
            }
        }
    }
}
""",
    "import_check.py": """\
import importlib
import importlib.machinery
import importlib.metadata as metadata
import importlib.util
import json
import os
import platform
import re
import sys

# Python was started without its `site`: what an environment runs at the start can be code of a checkout, which changes under one
# version. Its packages are added here instead, with the folders among them that its path files name.
top = os.path.dirname(os.path.dirname(sys.executable))
kind = "python{}.{}{}".format(*sys.version_info[:2], "t" if "t" in getattr(sys, "abiflags", "") else "")
packages = os.path.join(top, "Lib", "site-packages") if os.name == "nt" else os.path.join(top, "lib", kind, "site-packages")


def plain(path):
    return os.path.normcase(os.path.normpath(path))


def within(path):
    root = plain(os.path.realpath(packages)) + os.sep
    # the folder itself can be a link to one that several projects share
    return root.startswith(plain(os.path.realpath(top)) + os.sep) and plain(os.path.realpath(path)).startswith(root)


elsewhere = []


class Installed(importlib.machinery.PathFinder):
    @classmethod
    def find_spec(cls, name, path=None, target=None):
        spec = super().find_spec(name, path, target)
        if spec is not None and spec.has_location and plain(spec.origin).startswith(plain(packages) + os.sep) and not within(spec.origin):
            elsewhere.append(name)  # a link, to a checkout perhaps
            raise ImportError(name)
        return spec


sys.meta_path[:] = [Installed if finder is importlib.machinery.PathFinder else finder for finder in sys.meta_path]
sys.path.append(packages)
for entry in sorted(os.listdir(packages)):
    if entry.endswith(".pth"):
        with open(os.path.join(packages, entry), encoding="utf-8-sig", errors="replace") as handle:
            lines = [line.rstrip() for line in handle if line.strip() and not line.startswith(("#", "import ", "import\t"))]
        named = [os.path.normpath(os.path.join(packages, line)) for line in lines]
        sys.path += [path for path in named if os.path.isdir(path) and within(path)]


def check(name, locked, here, taken_for):
    found = sorted({re.sub(r"[-_.]+", "-", d).lower() for d in metadata.packages_distributions().get(name.split(".")[0], [])})
    if len(found) != 1:
        return ("ambiguous" if found else "not_installed"), "", ""
    own = str(getattr(metadata.distribution(found[0]), "_path", ""))
    said = [os.path.join(own, name) for name in ("METADATA", "RECORD", "top_level.txt", "direct_url.json")]
    # an older form, or a missing or empty file, would have Python read other files, which were not looked at
    if not own.endswith(".dist-info") or not all(map(within, [own, *said])) or not all(map(os.path.isfile, said[:2])):
        return "other_source", found[0], ""
    if not all(map(os.path.getsize, said[:2])):
        return "other_source", found[0], ""
    version = metadata.version(found[0])
    if found[0] not in locked:
        return "not_locked", found[0], version
    if metadata.distribution(found[0]).read_text("direct_url.json") is not None:
        return "other_source", found[0], version
    if not within(os.path.join(packages, found[0])):
        return "other_source", found[0], version
    if version not in locked[found[0]]:
        return "version", found[0], version
    actual = [sys.implementation.name, platform.python_version(), sys.platform, platform.machine()]
    applies = here.get(found[0], [])
    if len(applies) != 1 or actual != taken_for:
        return "lock_branch", found[0], version
    if version != applies[0]:
        return "version", found[0], version
    files = {plain(os.path.join(packages, str(file))) for file in metadata.distribution(found[0]).files or ()}
    parts = name.split(".")
    try:
        for end in range(1, len(parts) + 1):
            part = ".".join(parts[:end])
            spec = importlib.util.find_spec(part)
            if spec is None:
                return "import_failed", found[0], version
            if spec.has_location:
                own = plain(spec.origin) in files
            else:  # a folder that several packages share, or a module built into Python
                own = all(within(folder) for folder in spec.submodule_search_locations or ["/"])
            if not own:
                return "other_module", found[0], version
            importlib.import_module(part)
    except BaseException:
        return ("other_source" if elsewhere else "import_failed"), found[0], version
    return ("other_source" if elsewhere else "imported"), found[0], version


with open(sys.argv[2], encoding="utf-8") as handle:
    state, distribution, version = check(sys.argv[1], **json.load(handle))
with open(sys.argv[3], "w", encoding="utf-8") as handle:
    json.dump({"state": state, "distribution": distribution, "version": version}, handle)
""",
}
