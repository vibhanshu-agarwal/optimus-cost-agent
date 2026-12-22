"""Gradle dependency facts from admitted build files (Plan 12.18 Task 2; memory design v4 §8).

A bounded literal scanner reads Groovy (`build.gradle`) and Kotlin (`build.gradle.kts`) dependency blocks, the
standard version catalog (`gradle/libs.versions.toml`) and the dependency lock (`gradle.lockfile`). It never runs a
build and never evaluates code: literal modules, platforms/BOMs, constraints and catalog aliases become declarations,
and everything dynamic (interpolation, dynamic or rich versions, conditional or convention logic, project and file
dependencies, build tooling, unknown syntax) is a named coverage limit.

Every Gradle answer carries its basis. Declarations are `declared`, lock lines are `lock` by configuration, and the
dependency graph (why, conflicts, diff, graph coverage) is `native-only`: unknown until a matching approved Gradle
resolution report exists. The Maven walker never runs on Gradle.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal

from context_engine.dependency_evidence import (
    BOOT_BOM,
    BOOT_GROUP,
    CLOUD_BOM,
    CLOUD_GROUP,
    Baseline,
    Operation,
    OperationResult,
    failed,
    java_release,
)
from context_engine.maven_model import CoordinateRejected, check_artifact, check_group, check_version

MAX_BUILD_BYTES = 1024 * 1024
MAX_CATALOG_BYTES = 1024 * 1024
MAX_LOCK_BYTES = 4 * 1024 * 1024
MAX_DECLARATIONS = 4096
MAX_LOCK_ENTRIES = 20_000
MAX_NESTING = 64
MAX_UNRESOLVED = 1024  # then one `unresolved_limit` row and the scan stops (Fable CP1 minor 6)

GRADLE_LABEL = "Gradle: declared and locked versions only; the dependency graph is unknown"
NATIVE_ONLY_LABEL = "unknown: needs a matching approved Gradle resolution report"
NATIVE_REQUIRED = "dependency.native_report_required"

Kind = Literal["module", "platform", "enforced_platform", "constraint"]

# Configurations whose classpath scope is standard; any other name is reported with its scope unknown.
KNOWN_CONFIGURATIONS = frozenset(
    {
        "api",
        "implementation",
        "compileOnly",
        "compileOnlyApi",
        "runtimeOnly",
        "annotationProcessor",
        "developmentOnly",
        "testImplementation",
        "testCompileOnly",
        "testRuntimeOnly",
        "testAnnotationProcessor",
        "testFixturesApi",
        "testFixturesImplementation",
    }
)
_TEST = ("testCompileClasspath", "testRuntimeClasspath")
_ALL = ("compileClasspath", "runtimeClasspath", *_TEST)
# the resolvable configurations a declaration reaches, whose lock rows speak for it; any other name's reach is unknown
RESOLVED_IN: Mapping[str, tuple[str, ...]] = {
    "api": _ALL,
    "implementation": _ALL,
    "compileOnly": ("compileClasspath",),
    "compileOnlyApi": ("compileClasspath",),
    "runtimeOnly": ("runtimeClasspath", "testRuntimeClasspath"),
    "testImplementation": _TEST,
    "testCompileOnly": ("testCompileClasspath",),
    "testRuntimeOnly": ("testRuntimeClasspath",),
}
_CONTROL_WORDS = frozenset({"if", "else", "for", "when", "while", "try", "catch", "finally", "switch", "do"})
_CONVENTION_BLOCKS = frozenset({"allprojects", "subprojects", "configure", "project", "configurations"})
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_STATEMENT = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*(.*)", re.S)
_PLATFORM = re.compile(r"(platform|enforcedPlatform)\s*\((.*)\)", re.S)
_STRING = re.compile(r"""(['"])(.*)\1""", re.S)
_ALIAS = re.compile(r"libs\.([A-Za-z0-9_.]+)")
_MAP_PAIR = re.compile(r"""(group|name|version)\s*[:=]\s*(['"])([^'"]*)\2""")
# baseline facts, read only from the module's own `plugins` and `java` blocks and top-level assignments
_BOOT_PLUGIN = re.compile(r"""id\s*\(?\s*(['"])org\.springframework\.boot\1\s*\)?\s*(.*)""", re.S)
_PLUGIN_ALIAS = re.compile(r"alias\s*\(\s*libs\.plugins\.([A-Za-z0-9_.]+)\s*\)\s*(.*)", re.S)
_PLUGIN_VERSION = re.compile(r"""version\s*\(?\s*(['"])([^'"]*)\1\s*\)?\s*(.*)""", re.S)
_TOOLCHAIN = re.compile(
    r"""(?:java\.toolchain\.)?languageVersion\s*(?:=\s*|\.set\s*\(\s*)JavaLanguageVersion\.of\s*\(\s*['"]?(\d{1,2})['"]?\s*\)\s*\)?"""
)
_SOURCE_COMPATIBILITY = re.compile(
    r"""(?:java\.)?sourceCompatibility\s*=\s*(?:JavaVersion\.VERSION_(\d{1,2}(?:_\d{1,2})?)|(['"]?)(\d{1,2}(?:\.\d{1,2})?)\2)"""
)
BOOT_PLUGIN = "org.springframework.boot"
# rules this scanner does not interpret that can set another version than the one a declaration states
_VERSION_RULE = re.compile(
    r"\b(?:resolutionStrategy|dependencySubstitution|dependencyManagement|eachDependency|force|useVersion|useTarget|strictly)\b"
    r"|\bapply\s*\(?\s*from\b"
)
_VERSION_PROPERTY = "spring-boot.version"
# extending a configuration only adds to it; these can take away what the standard ones reach
_INHERITANCE_RULE = re.compile(r"\b(?:setExtendsFrom|getExtendsFrom)\b|\bextendsFrom\s*(?:=|-=|\.)")
_LITERAL_TEXT = re.compile(r"""'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*\"""", re.S)


class GradleRejected(ValueError):
    """An input file cannot be read as the supported subset at all; its reason is fixed and safe to show."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class GradleDeclaration:
    configuration: str
    group: str
    artifact: str
    version: str | None
    kind: Kind
    source: str  # "relative/path:line"
    via: str | None = None  # the catalog accessor, when the declaration came through one


@dataclass(frozen=True)
class Unresolved:
    source: str
    reason: str


@dataclass(frozen=True)
class BaselineFact:
    kind: Literal["boot_plugin", "java_toolchain", "source_compatibility"]
    value: str
    source: str  # "relative/path:line"
    via: str | None = None  # the catalog plugin accessor, when the plugin came through one


@dataclass(frozen=True)
class GradleScan:
    declarations: tuple[GradleDeclaration, ...]
    unresolved: tuple[Unresolved, ...]
    truncated: bool = False
    facts: tuple[BaselineFact, ...] = ()
    version_rules: bool = False  # the file holds a rule that can set another version than a declaration states
    inheritance_rules: bool = False  # the file changes what a configuration inherits, so RESOLVED_IN may not hold


@dataclass(frozen=True)
class CatalogLibrary:
    group: str
    artifact: str
    version: str | None
    rich: bool  # a rich or unknown version: never projected as a literal


@dataclass(frozen=True)
class Catalog:
    libraries: dict[str, CatalogLibrary] = field(default_factory=dict)  # accessor path ("spring.core") -> library
    bundles: dict[str, tuple[str, ...]] = field(default_factory=dict)  # accessor path -> library accessor paths
    plugins: dict[str, tuple[str, str | None]] = field(default_factory=dict)  # accessor path -> (plugin id, literal version)


@dataclass(frozen=True)
class LockEntry:
    group: str
    artifact: str
    version: str
    configurations: tuple[str, ...]


@dataclass(frozen=True)
class GradleLock:
    entries: tuple[LockEntry, ...]
    empty: tuple[str, ...]


# --- the version catalog --------------------------------------------------------------------------------------------


def _accessor(alias: str) -> str:
    """Gradle treats `-`, `_` and `.` in an alias as the same separator: `spring-core` is `libs.spring.core`."""
    return ".".join(part for part in re.split(r"[-_.]", alias) if part)


def _checked(group: str, artifact: str) -> tuple[str, str]:
    try:
        return check_group(group), check_artifact(artifact)
    except CoordinateRejected as error:
        raise GradleRejected("catalog_coordinate") from error


def parse_catalog(data: bytes) -> Catalog:
    if len(data) > MAX_CATALOG_BYTES:
        raise GradleRejected("catalog_too_large")
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise GradleRejected("catalog_malformed") from error
    versions: dict[str, str | None] = {}
    for name, value in _table(raw, "versions").items():
        versions[name] = value if isinstance(value, str) else None  # a table is a rich version: strictly, require, prefer
    libraries: dict[str, CatalogLibrary] = {}
    for alias, value in _table(raw, "libraries").items():
        libraries[_accessor(alias)] = _library(value, versions)
    bundles: dict[str, tuple[str, ...]] = {}
    for alias, value in _table(raw, "bundles").items():
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise GradleRejected("catalog_malformed")
        bundles[_accessor(alias)] = tuple(_accessor(item) for item in value)
    plugins: dict[str, tuple[str, str | None]] = {}
    for alias, value in _table(raw, "plugins").items():
        plugins[_accessor(alias)] = _plugin(value, versions)
    return Catalog(libraries, bundles, plugins)


def _plugin(value: object, versions: dict[str, str | None]) -> tuple[str, str | None]:
    """A catalog plugin: its id and its literal version, or None for a missing, rich or dynamic one."""
    if isinstance(value, str):
        plugin, _, version = value.partition(":")
        return plugin, _literal(version or None)
    if not isinstance(value, dict) or not isinstance(value.get("id"), str):
        raise GradleRejected("catalog_malformed")
    plugin_version = value.get("version")
    if isinstance(plugin_version, dict) and set(plugin_version) == {"ref"} and isinstance(plugin_version["ref"], str):
        return value["id"], _literal(versions.get(plugin_version["ref"]))
    return value["id"], _literal(plugin_version) if isinstance(plugin_version, str) else None


def _literal(version: str | None) -> str | None:
    if version is None or _dynamic(version):
        return None
    try:
        return check_version(version)
    except CoordinateRejected:
        return None


def _table(raw: dict[str, object], name: str) -> dict[str, object]:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise GradleRejected("catalog_malformed")
    return value


def _library(value: object, versions: dict[str, str | None]) -> CatalogLibrary:
    if isinstance(value, str):
        parts = value.split(":")
        if len(parts) not in (2, 3):
            raise GradleRejected("catalog_coordinate")
        group, artifact = _checked(parts[0], parts[1])
        return _versioned(group, artifact, parts[2] if len(parts) == 3 else None)
    if not isinstance(value, dict):
        raise GradleRejected("catalog_malformed")
    if isinstance(value.get("module"), str):
        parts = value["module"].split(":")
        if len(parts) != 2:
            raise GradleRejected("catalog_coordinate")
        group, artifact = _checked(parts[0], parts[1])
    elif isinstance(value.get("group"), str) and isinstance(value.get("name"), str):
        group, artifact = _checked(value["group"], value["name"])
    else:
        raise GradleRejected("catalog_malformed")
    version = value.get("version")
    if version is None:
        return CatalogLibrary(group, artifact, None, rich=False)
    if isinstance(version, str):
        return _versioned(group, artifact, version)
    if isinstance(version, dict) and set(version) == {"ref"} and isinstance(version["ref"], str):
        resolved = versions.get(version["ref"])
        return _versioned(group, artifact, resolved) if resolved is not None else CatalogLibrary(group, artifact, None, rich=True)
    return CatalogLibrary(group, artifact, None, rich=True)


def _versioned(group: str, artifact: str, version: str | None) -> CatalogLibrary:
    if version is None:
        return CatalogLibrary(group, artifact, None, rich=False)
    if _dynamic(version):
        return CatalogLibrary(group, artifact, None, rich=True)
    try:
        return CatalogLibrary(group, artifact, check_version(version), rich=False)
    except CoordinateRejected:
        return CatalogLibrary(group, artifact, None, rich=True)


# --- the settings: local project names -----------------------------------------------------------------------------

_INCLUDE = re.compile(r"(include|includeFlat)\b\s*\(?(.*?)\)?\s*$", re.S)
_ROOT_NAME = re.compile(r"rootProject\s*\.\s*name\s*=\s*(.+)$", re.S)
_QUOTED = re.compile(r"""(['"])([^'"$\\]*)\1""")
# Only the statements below are read. Any other one could add or rename a project, so it makes the names unknown (Codex CP1
# re-review, 3: `apply([from: 'names.gradle'])` runs a script that may name anything).
_PLACING = re.compile(r"project\s*\([^(){]*\)\s*\.\s*(?:projectDir|buildFileName)\s*=\s*(.+)$", re.S)  # moves a project, names nothing
_VARIABLE = re.compile(r"(?:def|val|var|final|String|boolean|Boolean)\s+\w+(?:\s*:\s*\w+)?\s*=\s*(.+)$", re.S)
_BRANCH = re.compile(r"(?:else\s+)?if\s*\((.*)\)$|else$", re.S)
# an import is read only from packages that cannot hold a project's own code under a known call's name
_HARMLESS = re.compile(
    r"""import\s(?:static\s)?(?:com\.gradle|org\.gradle|java|javax|kotlin)\.[\w.*]+$|@(?:file\s*:\s*)?Suppress\s*\([^()]*\)$|enableFeaturePreview\s*\(?\s*(['"])\w+\1\s*\)?$"""
)
# Blocks about plugins, repositories and caches: what is in them names no project while every call in it is a known one.
_NEUTRAL = {
    "pluginManagement", "dependencyResolutionManagement", "buildscript", "buildCache", "develocity", "gradleEnterprise", "toolchainManagement",
}  # fmt: skip
_TEXT = re.compile(r"""(['"])(?:\\.|(?!\1).)*\1""", re.S)
# An expression inside a string. A quote within one of its own strings is not read: this reader would lose its place.
_TEMPLATE = re.compile(r"""\$\{((?:[^{}'"]|'[^'"{}]*'|"[^'"{}]*")*)\}""")
# These read a value and nothing else; `getProperty` and `get` on anything else may fetch the settings by a name in a string.
_READS = re.compile(r"(?<![\w.])System\s*\.\s*get(?:env|Property)\b(?=\s*\()|\.\s*get\s*\(\s*\)|\bapply\s+false\b")
# Words that lead to the settings, and forms that may hide one: `/` and `$/` open a string, `[` and `.'x'` read by name.
_REACHING = re.compile(
    r"(?i:rootProject)|\binclude(?:Flat|Build)?\b|\b(?:get)?[sS]ettings\b|\bproject\s*[('\"]|['\"]\s*\(|\.\s*['\"]|[$/\[]"
    r"|\b(?:findProject|(?<!org\.)gradle|apply|evaluate|this|thisObject|owner|delegate|metaClass|properties|binding|scriptTarget"
    r"|startParameter)\b"
)
# `f(x)` and `f<T>(x)`, then Groovy's `f x`, where neither word is one of the language's own
_CALL = re.compile(
    r"(\w+)\s*(?:<[^<>()]*>\s*)?\("
    r"|\b(?!(?:return|new|in|as|is|to|instanceof|def|val|var|final|else|String|boolean|Boolean)\b)(\w+)\s+"
    r"(?=['\"]|(?!(?:in|as|is|to|instanceof|else)\b)\w)"
)
_PLAIN_CALLS = {
    "if", "when", "file", "files", "File", "exists", "uri", "url", "hasProperty", "gradleProperty", "systemProperty", "environmentVariable", "orElse", "getOrElse", "getOrNull",
    "isPresent", "toBoolean", "toString", "trim", "equals", "startsWith", "endsWith", "contains", "isEmpty", "isNotEmpty", "isNullOrEmpty",
    "mavenCentral", "mavenLocal", "google", "gradlePluginPortal", "maven", "ivy", "flatDir", "dirs", "credentials", "create", "artifactUrls", "classpath",
    "includeGroup", "includeGroupByRegex", "includeGroupAndSubgroups", "includeModule", "includeModuleByRegex", "includeVersion", "includeVersionByRegex",
    "excludeGroup", "excludeGroupByRegex", "excludeGroupAndSubgroups", "excludeModule", "excludeModuleByRegex", "excludeVersion", "excludeVersionByRegex",
    "set", "from", "version", "library", "bundle", "plugin", "alias", "id", "versionRef", "withoutVersion", "strictly", "require", "prefer", "reject", "useModule", "useVersion",
    "repository", "local", "remote", "server", "tag", "value", "link", "termsOfUseUrl", "termsOfUseAgree", "termsOfServiceUrl", "termsOfServiceAgree",
}  # fmt: skip
# A settings plugin is code that can include projects; these are known not to.
_SETTINGS_PLUGIN = re.compile(
    r"""id\s*\(?\s*(['"])([\w.-]+)\1\s*\)?(?:\s*version\s*\(?\s*(['"])[^'"$]*\3\s*\)?)?(?:\s*apply\s*\(?\s*(?:true|false)\s*\)?)?$"""
)
_KNOWN_SETTINGS_PLUGINS = {
    "org.gradle.toolchains.foojay-resolver",
    "org.gradle.toolchains.foojay-resolver-convention",
    "com.gradle.develocity",
    "com.gradle.enterprise",
    "com.gradle.common-custom-user-data-gradle-plugin",
}


_REMAPPING = re.compile(r"\b(?:useModule|classpath)\b")


def _plain(code: str) -> bool:
    """Code that cannot add or rename a project: every call in it, and in its strings' expressions, is a known one, and
    nothing leads to the settings. A triple-quoted string is refused, since this reader would lose its place in it."""
    inside = _TEMPLATE.findall(code)
    if "'''" in code or '"""' in code or code.count("${") != len(inside) or not all(map(_plain, inside)):
        return False
    bare = _READS.sub("", _TEXT.sub("''", code))
    return _REACHING.search(bare) is None and {name for pair in _CALL.findall(bare) for name in pair if name} <= _PLAIN_CALLS


def _continued(segments: Iterable[tuple[str, str, int]]) -> Iterator[tuple[str, str]]:
    """The segments, with a statement that ends in a comma joined to the one after it (``include 'a',`` over two lines)."""
    held = ""
    for kind, segment, _line in segments:
        if held and kind == "close":
            yield "statement", held
        segment, held = f"{held} {segment}".strip() if kind != "close" else segment, ""
        if kind == "statement" and segment.endswith(","):
            held = segment
        else:
            yield kind, segment
    if held:
        yield "statement", held


def _known_plugin(statement: str) -> bool:
    found = _SETTINGS_PLUGIN.match(statement)
    return found is not None and found.group(2) in _KNOWN_SETTINGS_PLUGINS


@dataclass(frozen=True)
class GradleSettings:
    """The project names a settings file declares: every name it may give the root, and every included project path.
    ``unknown`` is set when a name cannot be read from literals (then no name is certain and nothing may be looked up
    publicly)."""

    roots: tuple[str, ...]
    projects: tuple[str, ...]
    unknown: str | None

    def names(self, folder: str) -> tuple[str, ...]:
        """Every local project name: the folder's name (the root's when no assignment runs), every name an assignment may
        give the root (Codex CP1 blocker 1), and each segment of each project path, since ``include 'web:api'`` also creates
        ``web``."""
        segments = (part for path in self.projects for part in path.split(":") if part)
        return tuple(dict.fromkeys((folder, *self.roots, *segments)))


def parse_settings(data: bytes) -> GradleSettings:
    """Literal ``rootProject.name`` and ``include`` statements, at the top level or in an ``if`` (a conditional include still
    names a project: counting it only widens protection). The file is read from a closed list of statements: one that is not on
    it could add or rename a project, so it makes every name ``unknown``."""
    if len(data) > MAX_BUILD_BYTES:
        return GradleSettings((), (), "settings_too_large")
    try:
        text = data.decode("utf-8-sig")  # a Kotlin file may start with a byte-order mark
    except UnicodeDecodeError:
        return GradleSettings((), (), "settings_malformed")
    roots: list[str] = []
    projects: list[str] = []
    unknown = GradleSettings((), (), "unrecognized_settings_form")
    if "\\u" in text:
        return unknown  # older Groovy reads these before anything else, so one can end a string or a comment
    blocks: list[str] = []  # the open blocks: "if", "plugins" or "neutral"
    remapped = applied = False  # a module rule or a script dependency can put other code behind a known plugin's id
    for kind, segment in _continued(_segments(text)):
        if kind == "close":
            if not blocks:
                return unknown
            blocks.pop()
        elif segment.startswith("includeBuild"):
            return GradleSettings((), (), "included_build")  # a composite build brings projects named elsewhere
        elif (inside := next((block for block in blocks if block != "if"), None)) is not None:
            if not _plain(segment) if inside == "neutral" else kind == "open" or not _known_plugin(segment):
                return unknown
            applied |= inside == "plugins"
            remapped |= _REMAPPING.search(segment) is not None
            if kind == "open":
                blocks.append(inside)
        elif kind == "open":
            branch = _BRANCH.match(segment)
            if branch is not None and _plain(branch.group(1) or ""):
                blocks.append("if")
            elif segment == "plugins" or segment in _NEUTRAL:
                blocks.append("plugins" if segment == "plugins" else "neutral")
            else:
                return unknown
        elif re.match(r"project\s*\(.*\)\s*\.\s*name\s*=", segment):
            return GradleSettings((), (), "renamed_project")
        elif found := _ROOT_NAME.match(segment):
            literal = _QUOTED.fullmatch(found.group(1).strip())
            if literal is None:
                return GradleSettings((), (), "dynamic_root_name")
            roots.append(literal.group(2))
        elif found := _INCLUDE.match(segment):
            listed = found.group(2).strip()
            arguments = [
                argument.strip() for argument in (listed[:-1] if segment.endswith(")") and listed.endswith(",") else listed).split(",")
            ]
            literals = [_QUOTED.fullmatch(argument) for argument in arguments]
            if not all(literals):
                return GradleSettings((), (), "dynamic_include")
            projects += [literal.group(2).lstrip(":") for literal in literals if literal is not None]
        elif found := _PLACING.match(segment) or _VARIABLE.match(segment):
            if not _plain(found.group(1)):
                return unknown
        elif not _HARMLESS.match(segment):
            return unknown
    if blocks or applied and remapped:
        return unknown  # the file ends inside a block, or a plugin may not be the one its id names
    return GradleSettings(tuple(dict.fromkeys(roots)), tuple(dict.fromkeys(projects)), None)


# --- the dependency lock --------------------------------------------------------------------------------------------


def parse_lockfile(data: bytes) -> GradleLock:
    if len(data) > MAX_LOCK_BYTES:
        raise GradleRejected("lockfile_too_large")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise GradleRejected("lockfile_malformed") from error
    entries: list[LockEntry] = []
    empty: tuple[str, ...] = ()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        left, sep, right = line.partition("=")
        configurations = tuple(right.split(",")) if right else ()
        if not sep or not all(_IDENTIFIER.fullmatch(name) for name in configurations):
            raise GradleRejected("lockfile_malformed")
        if left == "empty":  # Gradle writes a bare `empty=` when no configuration is empty
            empty = configurations
            continue
        if not configurations:
            raise GradleRejected("lockfile_malformed")
        parts = left.split(":")
        if len(parts) != 3:
            raise GradleRejected("lockfile_malformed")
        try:
            entries.append(LockEntry(check_group(parts[0]), check_artifact(parts[1]), check_version(parts[2]), configurations))
        except CoordinateRejected as error:
            raise GradleRejected("lockfile_malformed") from error
        if len(entries) > MAX_LOCK_ENTRIES:
            raise GradleRejected("lockfile_too_large")
    return GradleLock(tuple(entries), empty)


# --- the build-file scanner -----------------------------------------------------------------------------------------


@dataclass
class _Scanner:
    path: str
    catalog: Catalog | None
    declarations: list[GradleDeclaration] = field(default_factory=list)
    unresolved: list[Unresolved] = field(default_factory=list)
    stack: list[str] = field(default_factory=list)
    truncated: bool = False
    facts: list[BaselineFact] = field(default_factory=list)

    def limit(self, line: int, reason: str) -> None:
        if self.truncated:
            return
        if len(self.unresolved) >= MAX_UNRESOLVED - 1:
            reason, self.truncated = "unresolved_limit", True
        self.unresolved.append(Unresolved(f"{self.path}:{line}", reason))

    def context(self) -> str:
        if "suppressed" in self.stack:
            return "suppressed"
        if not self.stack or self.stack[-1] not in ("dependencies", "constraints"):
            return "other"
        if self.stack[0] == "buildscript":
            return "tooling"
        if self.stack == ["dependencies"]:
            return "dependencies"
        if self.stack == ["dependencies", "constraints"]:
            return "constraints"
        return "convention"

    def enter(self, header: str, line: int) -> None:
        if len(self.stack) >= MAX_NESTING:
            self.limit(line, "nesting_limit")
            self.truncated = True
            return
        context = self.context()
        if context in ("dependencies", "constraints"):
            word = _STATEMENT.match(header)
            if header == "constraints" and context == "dependencies":
                self.stack.append("constraints")
                return
            if word is not None and word.group(1) in _CONTROL_WORDS:
                self.limit(line, "conditional_logic")
            elif word is not None and self.statement(header, line, context):
                self.limit(line, "declaration_closure")  # excludes and other closure content are not modeled
            self.stack.append("suppressed")
            return
        if context in ("tooling", "convention", "suppressed"):
            self.stack.append("suppressed")
            return
        word = _STATEMENT.match(header)
        name = word.group(1) if word is not None else ""
        if self.stack and name == "dependencies" and self.stack[-1] in _CONVENTION_BLOCKS | {"sourceSets", "kotlin"}:
            self.stack.append("dependencies")  # convention: its statements are reported, never projected
            return
        self.stack.append(name)

    def leave(self) -> None:
        if self.stack:
            self.stack.pop()

    def statement(self, text: str, line: int, context: str | None = None) -> bool:
        """Project one statement; True when it held a declaration. Outside a dependency block it is ignored."""
        context = context or self.context()
        if context == "tooling":
            self.limit(line, "build_tooling")
            return False
        if context == "convention":
            self.limit(line, "convention_logic")
            return False
        if context not in ("dependencies", "constraints"):
            if context == "other":
                self._baseline(text, line)
            return False
        match = _STATEMENT.match(text)
        if match is None:
            self.limit(line, "unsupported_syntax")
            return False
        configuration, rest = match.group(1), match.group(2).strip()
        if configuration in _CONTROL_WORDS:
            self.limit(line, "conditional_logic")
            return False
        found = self._declarations(configuration, _unwrap(rest), line, "constraint" if context == "constraints" else "module")
        if isinstance(found, str):
            self.limit(line, found)
            return False
        if len(self.declarations) + len(found) > MAX_DECLARATIONS:
            self.limit(line, "declaration_limit")
            self.truncated = True
            return False
        self.declarations.extend(found)
        return True

    def _baseline(self, text: str, line: int) -> None:
        """Boot plugin and Java facts from the module's own blocks; convention and tooling blocks never reach here."""
        source = f"{self.path}:{line}"
        if self.stack == ["plugins"]:
            if (match := _BOOT_PLUGIN.fullmatch(text)) is not None:
                self._plugin_version(match.group(2), source, None)
            elif (alias := _PLUGIN_ALIAS.fullmatch(text)) is not None and self.catalog is not None:
                plugin = self.catalog.plugins.get(alias.group(1))
                if plugin is not None and plugin[0] == BOOT_PLUGIN:
                    if alias.group(2).strip():
                        self.limit(line, "plugin_not_applied" if "apply" in alias.group(2) else "unsupported_syntax")
                    elif plugin[1] is None:
                        self.limit(line, "plugin_version_elsewhere")
                    else:
                        self.facts.append(BaselineFact("boot_plugin", plugin[1], source, f"libs.plugins.{alias.group(1)}"))
        elif self.stack in (["java", "toolchain"], []) and (match := _TOOLCHAIN.fullmatch(text)) is not None:
            if self.stack or text.startswith("java.toolchain."):
                self.facts.append(BaselineFact("java_toolchain", match.group(1), source))
        elif self.stack in ([], ["java"]) and (match := _SOURCE_COMPATIBILITY.fullmatch(text)) is not None:
            value = match.group(1).replace("_", ".") if match.group(1) else match.group(3)
            self.facts.append(BaselineFact("source_compatibility", value, source))

    def _plugin_version(self, rest: str, source: str, via: str | None) -> None:
        line = int(source.rsplit(":", 1)[1])
        if not rest:
            self.limit(line, "plugin_version_elsewhere")  # pinned by settings or a parent build: not this file's fact
            return
        version = _PLUGIN_VERSION.fullmatch(rest)
        if version is None or "$" in version.group(2):
            self.limit(line, "interpolation" if "$" in rest else "unsupported_syntax")
        elif version.group(3).strip():
            self.limit(line, "plugin_not_applied" if "apply" in version.group(3) else "unsupported_syntax")
        elif (literal := _literal(version.group(2))) is None:
            self.limit(line, "dynamic_version")
        else:
            self.facts.append(BaselineFact("boot_plugin", literal, source, via))

    def _declarations(self, configuration: str, rest: str, line: int, kind: Kind) -> list[GradleDeclaration] | str:
        platform = _PLATFORM.fullmatch(rest)
        if platform is not None:
            kind = "platform" if platform.group(1) == "platform" else "enforced_platform"
            rest = platform.group(2).strip()
        source = f"{self.path}:{line}"
        if rest.startswith("project(") or rest.startswith("project ("):
            return "project_dependency"
        string = _STRING.fullmatch(rest)
        if string is not None:
            notation = _notation(string.group(2))
            if isinstance(notation, str):
                return notation
            group, artifact, version = notation
            return [GradleDeclaration(configuration, group, artifact, version, kind, source)]
        alias = _ALIAS.fullmatch(rest)
        if alias is not None:
            return self._alias(configuration, alias.group(1), kind, source)
        if "group" in rest and "name" in rest:
            return _map_notation(configuration, rest, kind, source)
        return "unsupported_syntax"

    def _alias(self, configuration: str, path: str, kind: Kind, source: str) -> list[GradleDeclaration] | str:
        if self.catalog is None:
            return "no_catalog"
        if path.startswith("bundles."):
            members = self.catalog.bundles.get(path.removeprefix("bundles."))
            if members is None:
                return "unknown_catalog_alias"
            paths = list(members)
        else:
            paths = [path]
        found: list[GradleDeclaration] = []
        for member in paths:
            library = self.catalog.libraries.get(member)
            if library is None:
                return "unknown_catalog_alias"
            if library.rich:
                return "rich_version"
            found.append(GradleDeclaration(configuration, library.group, library.artifact, library.version, kind, source, f"libs.{path}"))
        return found


def _unwrap(text: str) -> str:
    """Strip one pair of call parentheses that encloses the whole text: `(platform("g:a:v"))` -> `platform("g:a:v")`."""
    if not (text.startswith("(") and text.endswith(")")):
        return text
    depth, quote = 0, ""
    for index, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0 and index != len(text) - 1:
                return text
    return text[1:-1].strip()


def _dynamic(version: str) -> bool:
    return "+" in version or version.startswith("latest.") or any(char in version for char in "[](),")


def _notation(value: str) -> tuple[str, str, str | None] | str:
    if "$" in value:
        return "interpolation"
    if "@" in value:
        return "unsupported_notation"
    parts = value.split(":")
    if len(parts) not in (2, 3):
        return "unsupported_notation"
    try:
        group, artifact = check_group(parts[0]), check_artifact(parts[1])
    except CoordinateRejected:
        return "unsupported_notation"
    if len(parts) == 2:
        return group, artifact, None
    if _dynamic(parts[2]):
        return "dynamic_version"
    try:
        return group, artifact, check_version(parts[2])
    except CoordinateRejected:
        return "unsupported_notation"


def _map_notation(configuration: str, text: str, kind: Kind, source: str) -> list[GradleDeclaration] | str:
    if "$" in text:
        return "interpolation"
    pairs = {name: value for name, _, value in _MAP_PAIR.findall(text)}
    if _MAP_PAIR.sub("", text).replace(",", "").strip() or "group" not in pairs or "name" not in pairs:
        return "unsupported_syntax"
    version = pairs.get("version")
    notation = _notation(f"{pairs['group']}:{pairs['name']}" + (f":{version}" if version is not None else ""))
    if isinstance(notation, str):
        return notation
    group, artifact, checked = notation
    return [GradleDeclaration(configuration, group, artifact, checked, kind, source)]


def scan_build(path: str, data: bytes, catalog: Catalog | None = None) -> GradleScan:
    """Scan one admitted Groovy or Kotlin build file; `path` is workspace-relative and names every source line."""
    if len(data) > MAX_BUILD_BYTES:
        raise GradleRejected("build_file_too_large")
    try:
        text = data.decode("utf-8-sig")  # else the mark hides the first statement
    except UnicodeDecodeError as error:
        raise GradleRejected("build_file_not_utf8") from error
    scanner, segments = _Scanner(path, catalog), _segments(text)
    for kind, segment, line in segments:
        if scanner.truncated:
            break
        if kind == "open":
            scanner.enter(segment, line)
        elif kind == "close":
            scanner.leave()
        elif segment:
            scanner.statement(segment, line)
    code = [_LITERAL_TEXT.sub("''", segment) for _kind, segment, _line in segments]  # a rule is code, never prose in a string
    return GradleScan(
        tuple(scanner.declarations),
        tuple(scanner.unresolved),
        scanner.truncated,
        tuple(scanner.facts),
        version_rules=any(map(_VERSION_RULE.search, code))
        or any(text[1:-1] == _VERSION_PROPERTY for _kind, segment, _line in segments for text in _LITERAL_TEXT.findall(segment)),
        inheritance_rules=any(map(_INHERITANCE_RULE.search, code)),
    )


# --- what a build script takes in ----------------------------------------------------------------------------------------

_SETTINGS_FILES = ("settings.gradle", "settings.gradle.kts")
_BUILD_FILES = ("build.gradle", "build.gradle.kts", *_SETTINGS_FILES)
_FOLDER = r"(?:(?:rootProject|project|settings)\s*\.\s*)?(?:rootDir|projectDir|settingsDir)"
_OWNER = r"rootProject|project|settings|layout"
_TAKES = re.compile(r"(?:\bapply\b.*?\bfrom\b\s*[:=]?|\bincludeBuild\b|\bprojectDir\s*=(?!=)|\bsetProjectDir\b)\s*", re.S)
_APPLY_BLOCKS = ("apply", "project.apply", "rootProject.apply")
_BLOCK_FROM = re.compile(r"from\b\s*[=:]?\s*(.*)$", re.S)
_TAKEN = re.compile(
    rf"""\(*\s*(?:(?:(?P<owner>{_OWNER})\s*\.\s*)?(?:file|uri)\s*\(\s*"""
    rf"""|(?:new\s+)?File\s*\(\s*(?P<folder>{_FOLDER})\s*,\s*|(?P<resolved>{_FOLDER})\s*\.\s*resolve\s*\(\s*)?"""
    rf"""(?P<quote>['"])(?:\$(?:(?P<start>{_FOLDER})|\{{\s*(?P<braced>{_FOLDER})\s*\}})/)?(?P<path>[^'"$\\:]*)(?P=quote)\s*\)*""",
    re.S,
)
_FLAT = re.compile(r"\bincludeFlat\b\s*\(?(.*?)\)?\s*$", re.S)
# the name alone, which may hold a project's own name; with a folder in it, the script's paths would start elsewhere than it lies
_BUILD_FILE_NAME = re.compile(
    r"\b(?:buildFileName\s*=(?!=)|setBuildFileName\b)\s*(?P<plain>\(?\s*(['\"])(?:[^'\"$\\/]|\$\{\s*[\w.]*\bname\s*\})*\2)?"
)
_ELSEWHERE = re.compile(
    r"\b(?:rootProject|rootDir|settingsDirectory|parent|allprojects|subprojects|childProjects)\b|\bproject\s*\("
)  # than this script's folder
_ABOVE_ROOT = re.compile(r"\b(?:rootDir|settingsDir)(?:ectory\s*\.\s*asFile)?\s*\.\s*(?:parent|getParent)|\bgitRepository\b")
_PROCESS_FOLDER = re.compile(r"""\bFile\s*\(\s*['"]|\bPaths?\s*(?:\.\s*(?:of|get)\s*)?\(""")  # where Java itself starts a path
_GETTER = re.compile(r"\bget([A-Z])(\w*)\s*\(\s*\)")  # Java's spelling of a property: getProjectDir()
_UP = re.compile(r"\.\s*(?:parent(?:File)?\b|resolveSibling\b)")  # however the steps between two of them are spelled
_FILE_BASE = re.compile(r"\b(?:file|File)\s*\(|\b(?:build|settings|source)File\b")
_CATALOG = re.compile(r"\bfrom\b(?!\s*[:=])\s*\(?(?!\s*[('])\s*(?:(?:layout|settings|rootProject)\s*\.\s*)?(?:files\s*\(\s*)?")
_BASE = re.compile(r"\b(?:project|settings|root)Dir(?:ectory)?\b")
_OTHER_OWNER = re.compile(r"(?:(?<!\w)(?!(?:project|layout|this)\b)\w+|[)\]])\s*\??\.\s*$")  # of a folder: not this script's project
_ASSIGNED = re.compile(r"projectDir\s*=(?!=)")
_CHAINED = re.compile(r"\)\s*\.\s*(?:dir|file|resolve)\s*\(")
# what a path from a file system's root, or from a drive's own folder, starts with, whatever takes it
_ROOTED = re.compile(r"/+[^/]|\\\\(?:\\\\)*[^\\]|[A-Za-z]:[\\/]|(?i:(?:[a-z][a-z0-9+.-]*:)*file:)")
_ROOTED_TEXT = re.compile(r"""['"](?:[\\/]|[A-Za-z]:[\\/]|(?i:file:))""")
_ROOTED_INSIDE = re.compile(r"""\$\{[^}]{0,200}['"](?:/+[^/'"]|[A-Za-z]:[\\/]|(?i:file:))""")  # a text within a text
_BARE = re.compile(r"/+|(?:\\\\)+|[A-Za-z]:[^:]*")  # a root or a drive alone: a path, unless a text is put together with it
_TEXT_WORDS = (
    r"(?:\.\s*(?:join\w*|split|tokenize|replace\w*|starts\w*|ends\w*|contains|equals|matches|find\w*|(?:last)?[iI]ndexOf|substring\w*"
    r"|remove\w*|trim\w*)|\bRegex|\bPattern\s*\.\s*compile)\s*\("
)
_TEXT_CALL = re.compile(rf"{_TEXT_WORDS}[^()]*$|~\s*$")
_NO_INPUT = re.compile(r"(?:\w+\.)*(?:excludes?|into|contextPath|description)\s*[(=]?\s*'_*'(?:\s*,\s*'_*')*\s*\)?")  # as `code` has it
# Groovy's text between slashes, where one can start; used as a pattern it is no path, and any other is not read here
_SLASHY = r"/(?![/*])(?:\\.|[^/\\\n])*/"
_PATTERN = re.compile(rf"(~\s*|{_TEXT_WORDS}\s*){_SLASHY}")
_SLASHY_START = re.compile(r"(?:^|[(\[{,=:?~&|!+*<>;%-]|\b(?:return|in|case|assert)\b)\s*/(?![/*])")
_QUOTE_IN_SLASHY = re.compile(rf"""{_SLASHY_START.pattern}[^/\n]*['"]""", re.M)
# a character of a path that is written as a number: \u002F, or \57 in Groovy
_ESCAPE = re.compile(r"\\(?:u+([0-9A-Fa-f]{4})|([0-3]?[0-7]{1,2})|.)", re.S)


def reaches_outside(path: str, data: bytes, *, copied: bool = True) -> bool:
    """Whether this build script names a file, a script or a build that is not in the workspace, or one whose place its text does not
    settle. ``copied`` is False for a person's own Gradle script, whose neighbours are not in the workspace either. A path that code
    puts together is not seen here: such code is the project's own."""
    if len(data) > MAX_BUILD_BYTES:
        return True
    text = data.decode("utf-8-sig", "replace")
    if any(" " < chr(int(found[1] or found[2], 16 if found[1] else 8)) <= "~" for found in _ESCAPE.finditer(text) if found[1] or found[2]):
        return True
    text = _PATTERN.sub(r"\1''", text)
    text = _GETTER.sub(lambda found: found[1].lower() + found[2], text)
    if "$/" in text:  # Groovy's text between $/ and /$, which is not read here
        return True
    folder, _, name = path.rpartition("/")
    settings = name in _SETTINGS_FILES
    # where a string may not end where this reader thinks, its text is read as code too
    exact = (
        "'''" not in text
        and '"""' not in text
        and _QUOTE_IN_SLASHY.search(text) is None
        and not any("\n" in literal for literal in _LITERAL_TEXT.findall(text))
    )

    def leaves(written: str) -> bool:
        """Whether a path that starts from this script's own folder ends outside the workspace, or passes through there."""
        depth = len(folder.split("/")) if folder and copied and name in _BUILD_FILES else 0  # another script's paths start elsewhere
        for part in re.split(r"[\\/:]", written):  # a project path has colons
            depth += -1 if part == ".." else part not in ("", ".")
            if depth < 0:
                return True
        return False

    def rooted(found: re.Match[str], code: str) -> bool:
        near = max(0, found.start() - 200)  # a longer way back to the call refuses
        before, after, written = code[near : found.start()].rstrip(), code[found.end() : found.end() + 20].lstrip(), found[0][1:-1]
        if _TEXT_CALL.search(before) or after.startswith(".toRegex"):
            return False
        joined = before.endswith(("+", "==", "!=")) or after.startswith(("+", "==", "!="))
        return (
            _ROOTED.match(written) is not None
            or _ROOTED_INSIDE.search(written) is not None
            or not joined
            and _BARE.fullmatch(written) is not None
        )

    def taken(argument: str, script: bool) -> bool:
        found = _TAKEN.match(argument)
        if found is None or argument[found.end() :].strip()[:1] not in ("", ",", ")", "]", "{", "}"):
            return False
        written, owner = found["path"], found["owner"]
        base = re.sub(r"\s", "", found["folder"] or found["resolved"] or found["start"] or found["braced"] or "")
        if written.startswith("/") or script and written.rpartition("/")[2] in _BUILD_FILES:
            return False  # a script of that name would be read as if its paths started from its own folder
        if ".." not in written.split("/"):
            return copied or bool(base or owner)
        own = owner in (None, "settings") and base.removeprefix("settings.") in ("", "rootDir", "settingsDir")
        return not leaves(written) and (own or not settings)  # a build script's own base is judged below, with its literals

    blocks = [("", False)]  # each open one, and whether it or one around it is about another folder
    for kind, segment in _continued(_segments(text)):
        if kind == "close":
            del blocks[max(1, len(blocks) - 1) :]
            continue
        code = _LITERAL_TEXT.sub(lambda found: f"'{'_' * (len(found[0]) - 2)}'", segment) if exact else segment
        elsewhere = blocks[-1][1] or _ELSEWHERE.search(segment) is not None
        if blocks[-1][0] in _APPLY_BLOCKS and (found := _BLOCK_FROM.match(segment)) and not taken(found[1], True):
            return True
        if not all(taken(segment[found.end() :], found[0].startswith("apply")) for found in _TAKES.finditer(code)):
            return True
        if _ABOVE_ROOT.search(code):
            return True
        found = _CATALOG.search(code) if settings and blocks[-1][0] not in _APPLY_BLOCKS else None
        if found is not None and not taken(segment[found.end() :], False):
            return True  # a version catalog, from a place not named plainly
        named = [_BUILD_FILE_NAME.match(segment, found.start()) for found in _BUILD_FILE_NAME.finditer(code)]
        if any(found is None or found["plain"] is None for found in named):
            return True
        if (flat := _FLAT.search(code)) is not None:
            names = [_QUOTED.fullmatch(item.strip()) for item in segment[flat.start(1) : flat.end(1)].split(",")]
            if not settings or any(item is None or leaves(f"../{item[2]}") for item in names):  # beside the root's folder
                return True
        if _SLASHY_START.search(code):
            return True
        if not _NO_INPUT.fullmatch(code) and (
            any(rooted(found, code) for found in _LITERAL_TEXT.finditer(segment)) or not exact and _ROOTED_TEXT.search(segment)
        ):
            return True
        starts = [0, *(found.start() for found in _BASE.finditer(code)), len(code)]
        for start, end in pairwise(starts):  # one path each, which may climb in several steps
            climbs = [text[1:-1] for text in _LITERAL_TEXT.findall(segment[start:end]) if ".." in re.split(r"[\\/:]", text[1:-1])]
            ups = len(_UP.findall(code, start, end))
            based = _BASE.match(code, start) is not None
            if ups and not based and _FILE_BASE.search(code, start, end):
                named_here = [text[1:-1] for text in _LITERAL_TEXT.findall(segment[start:end])] or ["_"]
                climbs.extend(f"{text}{'/..' * ups}" for text in named_here)
            above = "../" * ups if based else ""
            if above or _CHAINED.search(code[start:end]):
                climbs.append(above + "/".join(climbs))
            placed = climbs and code.startswith("projectDir", start) and not _ASSIGNED.match(code, start)
            if placed and (settings or _OTHER_OWNER.search(code[max(0, start - 200) : start])):
                return True  # that project may lie elsewhere than this script
            if any(map(leaves, climbs)) or any(climbs) and (elsewhere and not settings or _PROCESS_FOLDER.search(code)):
                return True
        if kind == "open":
            blocks.append((segment, elsewhere))
    return False


def _segments(text: str) -> list[tuple[Literal["open", "close", "statement"], str, int]]:
    """Split source into statements, block openings and closings, skipping comments and keeping strings whole.

    A newline or `;` ends a statement only outside parentheses; braces count only outside strings and parentheses.
    Each segment carries the line of its first non-blank character.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")  # Kotlin and Groovy end a comment at either
    out: list[tuple[Literal["open", "close", "statement"], str, int]] = []
    buffer: list[str] = []
    start = 0
    line, depth, index, size = 1, 0, 0, len(text)

    def flush(kind: Literal["open", "statement"]) -> None:
        nonlocal start
        segment = " ".join("".join(buffer).split())
        if segment or kind == "open":
            out.append((kind, segment, start or line))
        buffer.clear()
        start = 0

    def put(chunk: str) -> None:
        nonlocal start
        if not start and chunk.strip():
            start = line
        buffer.append(chunk)

    while index < size:
        char = text[index]
        pair = text[index : index + 2]
        if pair == "//":
            while index < size and text[index] != "\n":
                index += 1
            continue
        if pair == "/*":
            end = text.find("*/", index + 2)
            end = size if end < 0 else end + 2
            line += text.count("\n", index, end)
            index = end
            put(" ")
            continue
        if char in "'\"":
            quote = text[index : index + 3] if text[index : index + 3] in ("'''", '"""') else char
            end = index + len(quote)
            while end < size and text[end : end + len(quote)] != quote:
                end += 2 if text[end] == "\\" else 1
            end = min(size, end + len(quote))
            literal = text[index:end]
            put(literal)
            line += literal.count("\n")
            index = end
            continue
        if char == "\n":
            if depth == 0:
                flush("statement")
            else:
                put(" ")
            line += 1
        elif char == ";" and depth == 0:
            flush("statement")
        elif char == "(":
            depth += 1
            put(char)
        elif char == ")":
            depth = max(0, depth - 1)
            put(char)
        elif char == "{" and depth == 0:
            flush("open")
        elif char == "}" and depth == 0:
            flush("statement")
            out.append(("close", "", line))
        else:
            put(char)
        index += 1
    flush("statement")
    return out


# --- operation results ----------------------------------------------------------------------------------------------


def _row(declaration: GradleDeclaration) -> str:
    identity = f"{declaration.group}:{declaration.artifact}"
    identity = f"{identity}:{declaration.version}" if declaration.version is not None else f"{identity} (no version)"
    scope = "" if declaration.configuration in KNOWN_CONFIGURATIONS else " (scope unknown)"
    kind = declaration.kind.replace("_", " ")
    via = f" via {declaration.via}" if declaration.via else ""
    return f"declared {kind} {identity} in {declaration.configuration}{scope} at {declaration.source}{via} [basis: declared]"


def gradle_inventory_result(module: str, scan: GradleScan | None, lock: GradleLock | None) -> OperationResult:
    """One module's Gradle inventory: its declarations and its lock by configuration. Never a resolved graph."""
    if scan is None and lock is None:
        return failed("inventory", "gradle_inputs_missing")
    rows = [f"module {module or '.'} [basis: declared]"]
    frontier: list[str] = []
    if scan is not None:
        rows += [_row(declaration) for declaration in scan.declarations]
        frontier += [f"unresolved {item.reason} at {item.source}" for item in scan.unresolved]
    if lock is not None:
        rows += [
            f"lock {entry.group}:{entry.artifact}:{entry.version} in {', '.join(entry.configurations)} [basis: lock]"
            for entry in sorted(lock.entries, key=lambda entry: (entry.group, entry.artifact, entry.version))
        ]
        if lock.empty:
            rows.append(f"lock empty in {', '.join(lock.empty)} [basis: lock]")
    rows.append("graph unknown: needs a matching approved Gradle resolution report [basis: native-only]")
    coverage = {
        "declarations": len(scan.declarations) if scan is not None else 0,
        "unresolved": len(scan.unresolved) if scan is not None else 0,
        "lock_entries": len(lock.entries) if lock is not None else 0,
    }
    return OperationResult("inventory", "partial", tuple(rows), frontier=tuple(frontier), labels=(GRADLE_LABEL,), coverage=coverage)


def gradle_baseline(scan: GradleScan) -> Baseline:
    """The module's Spring baseline as its own build file states it: the Boot plugin, else a Boot platform; the Java
    toolchain, else `sourceCompatibility`; a Cloud platform. Anything else stays unknown."""
    facts = {kind: [fact for fact in scan.facts if fact.kind == kind] for kind in ("boot_plugin", "java_toolchain", "source_compatibility")}
    boot, boot_source = None, None
    if facts["boot_plugin"]:
        fact = facts["boot_plugin"][0]
        via = f" via {fact.via}" if fact.via else ""
        boot, boot_source = fact.value, f"plugin {BOOT_PLUGIN}{via} at {fact.source}"
    else:
        for declaration in scan.declarations:
            boot_platform = (declaration.group, declaration.artifact) == (BOOT_GROUP, BOOT_BOM) and declaration.kind.endswith("platform")
            if boot_platform and declaration.version is not None:
                identity = f"{declaration.group}:{declaration.artifact}:{declaration.version}"
                boot, boot_source = declaration.version, f"platform {identity} at {declaration.source}"
                break
    java, java_property = None, None
    for kind, label in (("java_toolchain", "java toolchain"), ("source_compatibility", "sourceCompatibility")):
        if facts[kind] and (found := java_release(facts[kind][0].value)) is not None:
            java, java_property = found, f"{label} at {facts[kind][0].source}"
            break
    cloud = next(
        (
            d.version
            for d in scan.declarations
            if (d.group, d.artifact) == (CLOUD_GROUP, CLOUD_BOM) and d.kind.endswith("platform") and d.version is not None
        ),
        None,
    )
    return Baseline(java, java_property, boot, boot_source, cloud)


def native_only_result(operation: Operation) -> OperationResult:
    """A Gradle graph answer without a matching approved native report: `unknown`, whatever else is shown beside it."""
    return OperationResult(operation, "failed", reason=NATIVE_REQUIRED, labels=(NATIVE_ONLY_LABEL,))
