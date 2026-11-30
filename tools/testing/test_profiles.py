"""Test profiles: exactly one cost tier per collected test, and the static profiles built on them.

Test tooling only (Plan 11.30). Pure: nothing here reads a file, runs a process or imports a test.
`tests/profiles.toml` is the one manifest; `tests/support/profiles_plugin.py` applies it.

A tier rule names files (`paths`, matched with `PurePosixPath.full_match`) or node IDs (`nodes`, a
node ID or a prefix of one ending where a `::` child or a `[` parameter begins). For each node the
longest matching node rule decides; otherwise the single matching path rule; otherwise `core`. Two
path rules claiming one file are a conflict, never a silent precedence. Tags are additive and
independent of tiers. A rule that decides no node is reported, so a stale rule cannot hide.
"""

from __future__ import annotations

import ast
import hashlib
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import PurePosixPath

SCHEMA = "test-profiles-v1"
TIERS = ("core", "gates", "proc", "audit-current", "audit-sealed", "e2e-local")
DEFAULT_TIER = "core"
DEFAULT_ORIGIN = "default"
TAGS = ("concurrency", "platform")
# Static profiles: a tier set, a tag, or one side of core's reviewed parallel split. `full` is the unchanged
# default selection. `core-parallel` is the only selection xdist workers may run (Plan 11.30 Task 5): core nodes
# the manifest's reviewed [parallel] rule admits; `core-serial` is the rest of core.
STATIC_PROFILES = {
    "full": None,
    "core": ("tier", frozenset({"core"})),
    "core-parallel": ("parallel", True),
    "core-serial": ("parallel", False),
    "proc": ("tier", frozenset({"proc"})),
    "audit": ("tier", frozenset({"audit-current", "audit-sealed"})),
    "platform": ("tag", "platform"),
    "concurrency": ("tag", "concurrency"),
}
_RULE_KEYS = {"tier", "paths", "nodes", "why"}
_TAG_KEYS = {"name", "paths", "nodes", "why"}
_MEASUREMENT_KEYS = {"source", "explicit_seconds", "slow_nodes"}
_SELECTION_KEYS = {"broad_paths", "prose_gates", "platform_paths"}
_INPUT_KEYS = {"paths", "tiers", "files", "why"}
_PARALLEL_KEYS = {"serial", "why"}
_RECORD_KEYS = {"path", "schema", "keys", "files", "why"}
_ISOLATED_KEYS = {"nodes", "why"}
_TOP_KEYS = {"schema", "rules", "tags", "measurement", "selection", "inputs", "parallel", "records", "isolated"}


class ManifestError(ValueError):
    """The manifest text is not a valid test-profiles manifest."""


class ClassificationError(ValueError):
    """The manifest cannot classify these nodes unambiguously, or a profile is not static."""


@dataclass(frozen=True)
class Rule:
    label: str  # `rules[N]` or `tags[N]`, 1-based, for messages
    value: str  # the tier, or the tag name
    kind: str  # "paths" or "nodes"
    patterns: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class InputRule:
    """A declared data/launch input: changed paths matching `patterns` select these tiers or test files."""

    label: str
    patterns: tuple[str, ...]
    tiers: tuple[str, ...]
    files: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class RecordRule:
    """A reviewed documentary record family (issue 735): a JSON object at exactly `path` whose `schema` field and
    top-level keys match select the docs gates in `files`, as prose does; any other content is not recognized."""

    label: str
    path: str
    schema: str
    keys: frozenset[str]
    files: tuple[str, ...]
    why: str


@dataclass(frozen=True)
class ProfileManifest:
    rules: tuple[Rule, ...]
    tags: tuple[Rule, ...]
    measurement_source: str
    explicit_seconds: float
    slow_nodes: tuple[str, ...]
    digest: str
    broad_paths: tuple[str, ...] = ()
    prose_gates: tuple[str, ...] = ()
    platform_paths: tuple[str, ...] = ()
    inputs: tuple[InputRule, ...] = ()
    # The reviewed [parallel] rule's serial patterns, or None when the manifest has no such rule (then no node is
    # admitted to xdist workers).
    parallel_serial: tuple[str, ...] | None = None
    records: tuple[RecordRule, ...] = ()
    # Node patterns that observe state every session in a checkout shares (its run-record folder): a commit runs them
    # alone, after its overlapping sessions end (issue 735).
    isolated: tuple[str, ...] = ()


@dataclass(frozen=True)
class Classification:
    tiers: dict[str, str]
    origins: dict[str, str]
    tags: dict[str, frozenset[str]]
    unmatched: tuple[str, ...]
    # Core nodes admitted to xdist workers by the reviewed [parallel] rule (Plan 11.30 Task 5).
    parallel: frozenset[str] = frozenset()
    # Nodes the manifest's [isolated] rule keeps out of overlapping sessions (issue 735).
    isolated: frozenset[str] = frozenset()


def _strings(value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ManifestError(f"{where}: must be a list of non-empty strings")
    return tuple(value)


def _rule(table: object, label: str, keys: set[str], value_key: str, allowed: tuple[str, ...]) -> Rule:
    if not isinstance(table, dict):
        raise ManifestError(f"{label}: must be a table")
    unknown = sorted(set(table) - keys)
    if unknown:
        raise ManifestError(f"{label}: unknown keys {unknown}")
    value = table.get(value_key)
    if value not in allowed:
        noun = "tier" if value_key == "tier" else "tag"
        raise ManifestError(f"{label}: {noun} {value!r} is not one of {list(allowed)}")
    why = table.get("why")
    if not isinstance(why, str) or not why.strip():
        raise ManifestError(f"{label}: a non-empty why is required")
    kinds = [kind for kind in ("paths", "nodes") if kind in table]
    if len(kinds) != 1:
        raise ManifestError(f"{label}: exactly one of paths or nodes is required")
    patterns = _strings(table[kinds[0]], f"{label}.{kinds[0]}")
    if not patterns:
        raise ManifestError(f"{label}.{kinds[0]}: empty")
    for pattern in patterns:
        if (kinds[0] == "nodes") != ("::" in pattern):
            raise ManifestError(f"{label}: {pattern!r} — a node rule names a `::` node ID, a path rule never does")
    return Rule(label, str(value), kinds[0], patterns, why)


def _input(table: object, label: str) -> InputRule:
    if not isinstance(table, dict):
        raise ManifestError(f"{label}: must be a table")
    unknown = sorted(set(table) - _INPUT_KEYS)
    if unknown:
        raise ManifestError(f"{label}: unknown keys {unknown}")
    why = table.get("why")
    if not isinstance(why, str) or not why.strip():
        raise ManifestError(f"{label}: a non-empty why is required")
    patterns = _strings(table.get("paths"), f"{label}.paths")
    if not patterns:
        raise ManifestError(f"{label}.paths: empty")
    kinds = [kind for kind in ("tiers", "files") if kind in table]
    if len(kinds) != 1:
        raise ManifestError(f"{label}: exactly one of tiers or files is required")
    selected = _strings(table[kinds[0]], f"{label}.{kinds[0]}")
    if not selected:
        raise ManifestError(f"{label}.{kinds[0]}: empty")
    if kinds[0] == "tiers" and set(selected) - set(TIERS):
        raise ManifestError(f"{label}: tier {sorted(set(selected) - set(TIERS))} is not one of {list(TIERS)}")
    return InputRule(label, patterns, selected if kinds[0] == "tiers" else (), selected if kinds[0] == "files" else (), why)


def _record(table: object, label: str) -> RecordRule:
    if not isinstance(table, dict):
        raise ManifestError(f"{label}: must be a table")
    unknown = sorted(set(table) - _RECORD_KEYS)
    if unknown or set(table) != _RECORD_KEYS:
        raise ManifestError(f"{label}: needs exactly the keys {sorted(_RECORD_KEYS)}")
    for key in ("path", "schema", "why"):
        if not isinstance(table[key], str) or not table[key].strip():
            raise ManifestError(f"{label}.{key}: must be non-empty text")
    if any(character in table["path"] for character in "*?[") or table["path"].endswith("/"):
        raise ManifestError(f"{label}.path: names exactly one file, never a pattern or a folder")
    keys, files = _strings(table["keys"], f"{label}.keys"), _strings(table["files"], f"{label}.files")
    if "schema" not in keys or not files:
        raise ManifestError(f"{label}: keys must include schema and files must name at least one gate file")
    return RecordRule(label, table["path"], table["schema"], frozenset(keys), files, table["why"])


def _selection(table: object) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    if not isinstance(table, dict):
        raise ManifestError("selection: must be a table")
    unknown = sorted(set(table) - _SELECTION_KEYS)
    if unknown:
        raise ManifestError(f"selection: unknown keys {unknown}")
    return tuple(_strings(table.get(key, []), f"selection.{key}") for key in ("broad_paths", "prose_gates", "platform_paths"))  # type: ignore[return-value]


def load_manifest(text: str) -> ProfileManifest:
    """Parse and validate the manifest text. Every problem is a ManifestError naming where it is."""
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise ManifestError(f"not valid TOML: {error}") from None
    unknown = sorted(set(data) - _TOP_KEYS)
    if unknown:
        raise ManifestError(f"unknown keys {unknown}")
    if data.get("schema") != SCHEMA:
        raise ManifestError(f"schema must be {SCHEMA!r}")
    rule_tables, tag_tables = data.get("rules", []), data.get("tags", [])
    if not isinstance(rule_tables, list) or not isinstance(tag_tables, list):
        raise ManifestError("rules and tags must be arrays of tables")
    rules = tuple(_rule(table, f"rules[{index}]", _RULE_KEYS, "tier", TIERS) for index, table in enumerate(rule_tables, 1))
    tags = tuple(_rule(table, f"tags[{index}]", _TAG_KEYS, "name", TAGS) for index, table in enumerate(tag_tables, 1))
    for group in (rules, tuple(tag for tag in tags if tag.value == "concurrency"), tuple(tag for tag in tags if tag.value == "platform")):
        seen: set[str] = set()
        for rule in group:
            for pattern in rule.patterns:
                if pattern in seen:
                    raise ManifestError(f"{rule.label}: {pattern!r} appears more than once")
                seen.add(pattern)
    measurement = data.get("measurement", {"source": "", "explicit_seconds": 2.0, "slow_nodes": []})
    if not isinstance(measurement, dict) or sorted(set(measurement) - _MEASUREMENT_KEYS):
        raise ManifestError(f"measurement: unknown keys {sorted(set(measurement) - _MEASUREMENT_KEYS) if isinstance(measurement, dict) else 'not a table'}")
    seconds = measurement.get("explicit_seconds")
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        raise ManifestError("measurement.explicit_seconds must be a positive number")
    source = measurement.get("source")
    if not isinstance(source, str):
        raise ManifestError("measurement.source must be text")
    slow = _strings(measurement.get("slow_nodes"), "measurement.slow_nodes")
    for node in slow:
        if "::" not in node:
            raise ManifestError(f"measurement.slow_nodes: {node!r} is not a `::` node ID")
    broad, prose, platform = _selection(data.get("selection", {}))
    input_tables = data.get("inputs", [])
    if not isinstance(input_tables, list):
        raise ManifestError("inputs must be an array of tables")
    inputs = tuple(_input(table, f"inputs[{index}]") for index, table in enumerate(input_tables, 1))
    parallel = _parallel(data["parallel"]) if "parallel" in data else None
    record_tables = data.get("records", [])
    if not isinstance(record_tables, list):
        raise ManifestError("records must be an array of tables")
    records = tuple(_record(table, f"records[{index}]") for index, table in enumerate(record_tables, 1))
    if len({record.path for record in records}) != len(records):
        raise ManifestError("records: a path is declared more than once")
    isolated = _isolated(data["isolated"]) if "isolated" in data else ()
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return ProfileManifest(rules, tags, source, float(seconds), slow, digest, broad, prose, platform, inputs, parallel, records, isolated)


def _isolated(table: object) -> tuple[str, ...]:
    if not isinstance(table, dict) or set(table) != _ISOLATED_KEYS:
        raise ManifestError(f"isolated: needs exactly the keys {sorted(_ISOLATED_KEYS)}")
    if not isinstance(table["why"], str) or not table["why"].strip():
        raise ManifestError("isolated: a non-empty why is required")
    nodes = _strings(table["nodes"], "isolated.nodes")
    if not nodes or any("::" not in node for node in nodes) or len(set(nodes)) != len(nodes):
        raise ManifestError("isolated.nodes: distinct `::` node IDs or prefixes, at least one")
    return nodes


def _parallel(table: object) -> tuple[str, ...]:
    """The reviewed [parallel] rule: the core patterns that stay serial, and why the rest may run on xdist workers."""
    if not isinstance(table, dict) or sorted(set(table) - _PARALLEL_KEYS):
        raise ManifestError(f"parallel: unknown keys {sorted(set(table) - _PARALLEL_KEYS) if isinstance(table, dict) else 'not a table'}")
    why = table.get("why")
    if not isinstance(why, str) or not why.strip():
        raise ManifestError("parallel: a reviewed rule needs a non-empty why")
    serial = _strings(table.get("serial", []), "parallel.serial")
    if len(set(serial)) != len(serial):
        raise ManifestError("parallel.serial: a pattern appears more than once")
    return serial


def _node_match(nodeid: str, pattern: str) -> bool:
    return nodeid == pattern or nodeid.startswith((pattern + "::", pattern + "["))


def _file(nodeid: str) -> PurePosixPath:
    return PurePosixPath(nodeid.split("::", 1)[0])


class _FilePatterns:
    """Node and path patterns indexed so a node is compared only with the patterns that can match it: a node pattern
    names its own file before `::`, and a path pattern's verdict is the same for every node of one file. The verdicts
    equal comparing every node with every pattern (issue 735: classification took about 25 s for 17,900 nodes)."""

    def __init__(self, patterns: list[tuple[str, Rule]]) -> None:
        self._by_file: dict[str, list[tuple[str, Rule]]] = {}
        self._paths = [(pattern, rule) for pattern, rule in patterns if "::" not in pattern]
        for pattern, rule in patterns:
            if "::" in pattern:
                self._by_file.setdefault(pattern.split("::", 1)[0], []).append((pattern, rule))
        self._claims: dict[str, list[tuple[str, Rule]]] = {}

    def nodes(self, nodeid: str) -> list[tuple[str, Rule]]:
        return [(pattern, rule) for pattern, rule in self._by_file.get(nodeid.split("::", 1)[0], ()) if _node_match(nodeid, pattern)]

    def paths(self, nodeid: str) -> list[tuple[str, Rule]]:
        file = nodeid.split("::", 1)[0]
        if file not in self._claims:
            pure = PurePosixPath(file)
            self._claims[file] = [(pattern, rule) for pattern, rule in self._paths if pure.full_match(pattern)]
        return self._claims[file]


def classify_nodes(nodeids: tuple[str, ...], manifest: ProfileManifest) -> Classification:
    """The tier, deciding rule and tags of every node. A file claimed by two path rules is a conflict."""
    tiers: dict[str, str] = {}
    origins: dict[str, str] = {}
    deciding: set[tuple[str, str]] = set()
    rules = _FilePatterns([(pattern, rule) for rule in manifest.rules for pattern in rule.patterns])
    for nodeid in nodeids:
        matching = rules.nodes(nodeid)
        if matching:
            pattern, rule = max(matching, key=lambda found: len(found[0]))
        else:
            claims = rules.paths(nodeid)
            if len(claims) > 1:
                named = ", ".join(f"{rule.label} {pattern!r}" for pattern, rule in claims)
                raise ClassificationError(f"{_file(nodeid)} is claimed by more than one path rule: {named}")
            if not claims:
                tiers[nodeid], origins[nodeid] = DEFAULT_TIER, DEFAULT_ORIGIN
                continue
            pattern, rule = claims[0]
        tiers[nodeid], origins[nodeid] = rule.value, f"{rule.label}: {pattern}"
        deciding.add((rule.label, pattern))
    tags: dict[str, frozenset[str]] = {}
    tag_patterns = _FilePatterns([(pattern, rule) for rule in manifest.tags for pattern in rule.patterns])
    for nodeid in nodeids:
        found = set()
        for pattern, rule in (*tag_patterns.nodes(nodeid), *tag_patterns.paths(nodeid)):
            found.add(rule.value)
            deciding.add((rule.label, pattern))
        tags[nodeid] = frozenset(found)
    unmatched = tuple(
        f"{rule.label}: {pattern}"
        for rule in (*manifest.rules, *manifest.tags) for pattern in rule.patterns
        if (rule.label, pattern) not in deciding
    )
    parallel, dead = _parallel_members(tiers, tags, manifest.parallel_serial)
    isolated = frozenset(node for node in nodeids if any(_node_match(node, pattern) for pattern in manifest.isolated))
    dead += tuple(f"isolated: {pattern}" for pattern in manifest.isolated if not any(_node_match(node, pattern) for node in isolated))
    return Classification(tiers, origins, tags, unmatched + dead, parallel, isolated)


def _parallel_members(
    tiers: dict[str, str], tags: dict[str, frozenset[str]], serial: tuple[str, ...] | None,
) -> tuple[frozenset[str], tuple[str, ...]]:
    """The core nodes admitted to xdist workers, and the serial patterns that match no core node. Without a reviewed
    rule nothing is admitted. A tagged node (concurrency, platform) always stays serial."""
    if serial is None:
        return frozenset(), ()
    core = [node for node, tier in tiers.items() if tier == "core"]
    marker = Rule("parallel", "serial", "patterns", serial, "serial")
    index = _FilePatterns([(pattern, marker) for pattern in serial])
    kept: dict[str, set[str]] = {node: {pattern for pattern, _ in (*index.nodes(node), *index.paths(node))} for node in core}
    used = set().union(*kept.values()) if kept else set()
    dead = tuple(f"parallel: {pattern}" for pattern in serial if pattern not in used)
    admitted = frozenset(node for node in core if not tags.get(node) and not kept[node])
    return admitted, dead


def profile_members(classification: Classification, profile: str) -> frozenset[str]:
    """The node IDs a static profile selects. Change-selected profiles need the selector."""
    if profile not in STATIC_PROFILES:
        raise ClassificationError(f"profile {profile!r} is not static; static profiles are {sorted(STATIC_PROFILES)}")
    selector = STATIC_PROFILES[profile]
    if selector is None:
        return frozenset(classification.tiers)
    kind, wanted = selector
    if kind == "tier":
        return frozenset(node for node, tier in classification.tiers.items() if tier in wanted)
    if kind == "parallel":
        core = frozenset(node for node, tier in classification.tiers.items() if tier == "core")
        return core & classification.parallel if wanted else core - classification.parallel
    return frozenset(node for node, tags in classification.tags.items() if wanted in tags)


def unexplained_slow_nodes(classification: Classification, manifest: ProfileManifest) -> tuple[str, ...]:
    """Collected nodes measured above the explicit threshold whose tier no rule decided."""
    return tuple(node for node in manifest.slow_nodes if classification.origins.get(node) == DEFAULT_ORIGIN)


def _imports(tree: ast.AST, nodes: list[ast.AST] | None = None) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree) if nodes is None else nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


_CONCURRENCY_MODULES = {"tests.support.concurrency", "tests.support.fault_injection"}
_PLATFORM_ATTRIBUTES = {
    ("sys", "platform"), ("sys", "getwindowsversion"), ("os", "name"),
    ("platform", "system"), ("platform", "platform"), ("platform", "win32_ver"), ("platform", "uname"),
}


def concurrency_signal(source: str) -> bool:
    """Whether a test module imports the shared concurrency or fault-injection helpers."""
    return bool(_imports(ast.parse(source)) & _CONCURRENCY_MODULES)


def platform_signal(source: str) -> bool:
    """Whether a test module reads the running platform (`sys.platform`, `os.name`, `platform.system()`...)."""
    return _reads_platform(list(ast.walk(ast.parse(source))))


def _reads_platform(nodes: list[ast.AST]) -> bool:
    return any(
        isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and (node.value.id, node.attr) in _PLATFORM_ATTRIBUTES
        for node in nodes
    )


# --- Change selection (Plan 11.30 Task 2). Pure: the runner reads Git and the files and passes them in. ---

CHANGE_SELECTED = ("commit", "checkpoint", "quick")
EXPENSIVE_TIERS = ("proc", "audit-sealed", "audit-current", "e2e-local")
WSL_OBLIGATION = "wsl-platform: next checkpoint"
_NATIVE_MODULES = {"ctypes", "msvcrt", "winreg", "keyring", "_winapi"}
_DOTTED = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
_PATH_CALLS = {"Path", "PurePath", "PurePosixPath", "PureWindowsPath", "joinpath"}


class SelectionError(ValueError):
    """The changes or the request cannot be turned into a selection: an ordinary nonzero failure."""


@dataclass(frozen=True)
class Change:
    status: str  # A, M, D, R, C or T (git's first letter)
    path: str  # the new path; for a deletion, the deleted path
    old_path: str | None = None  # renames and copies


@dataclass(frozen=True)
class ChangeSet:
    view: str  # "commit": index against HEAD; "checkpoint": base against the working tree
    changes: tuple[Change, ...]
    provisional: tuple[tuple[str, str | None], ...] = ()  # uncommitted paths and the sha256 of their working bytes
    old_graph: bool = True  # False when the HEAD/base view could not be read
    # (path, its "schema" value, its sorted top-level keys) for each changed path a manifest record declares, as read
    # from the bytes under test; (path, None, ()) when they are absent or not a JSON object (issue 735)
    records: tuple[tuple[str, str | None, tuple[str, ...]], ...] = ()


@dataclass(frozen=True)
class ProfileRequest:
    profile: str


@dataclass(frozen=True)
class DependencyMap:
    module_of: dict[str, str]  # tracked .py path -> importable module name
    importers: dict[str, frozenset[str]]  # module name -> files that import it, as code or as a string
    # (path or folder a file names, that file, "data" | "scan"): data is consumed; a folder of code is scanned or run
    references: tuple[tuple[str, str, str], ...]
    platform_files: frozenset[str]  # sources whose change triggers platform tests
    unparsed: frozenset[str]  # tracked .py files that are not valid Python
    tracked: frozenset[str]
    manifest: ProfileManifest
    # module name -> files that import that module itself or names from it (a submodule import is not one): who uses a
    # package's own, re-exported names (issue 735)
    name_importers: dict[str, frozenset[str]] = field(default_factory=dict)
    # (test module, path or folder it names) -> the test functions or classes that reach the name; absent: the whole file
    owners: dict[tuple[str, str], frozenset[str]] = field(default_factory=dict)
    # (file, one-segment name) pairs where the file joins the name to the checkout root (`ROOT / "README.md"`, a root
    # bound from `__file__`); a bare "README.md" is as often a fixture file name as the root document
    rooted: frozenset[tuple[str, str]] = frozenset()
    # (folder or "*", test module, owning test functions; None = the whole file): tests that read the real checkout
    # through a helper that walks folders, handed the checkout root (issue 735)
    walks: tuple[tuple[str, str, frozenset[str] | None], ...] = ()


@dataclass(frozen=True)
class Selection:
    profile: str
    label: str  # "selected"; "no-commit-input" / "no-change-input" when there is nothing to select from
    nodes: tuple[str, ...]
    reasons: dict[str, str]
    fallback: tuple[str, ...]
    platform_triggers: tuple[str, ...]
    domains: dict[str, str]
    obligations: tuple[str, ...]
    provisional: tuple[tuple[str, str | None], ...]
    concurrency: tuple[str, ...]  # checkpoint: the selected nodes repeated under load
    audit_depth: str  # "full" at a checkpoint; "quick" when a commit selects a current audit (R5 after G); else "none"


def parse_name_status(raw: bytes) -> tuple[Change, ...]:
    """`git diff --name-status -z` output. Paths are opaque text up to NUL, so any name survives."""
    try:
        fields = raw.decode("utf-8").split("\0")
    except UnicodeDecodeError:
        raise SelectionError("name-status output is not UTF-8") from None
    if fields and fields[-1] == "":
        fields.pop()
    changes: list[Change] = []
    index = 0
    while index < len(fields):
        status = fields[index][:1]
        width = 2 if status in {"R", "C"} else 1
        if not status or index + width >= len(fields):
            raise SelectionError(f"malformed name-status output at field {index}")
        if width == 2:
            changes.append(Change(status, fields[index + 2], fields[index + 1]))
        else:
            changes.append(Change(status, fields[index + 1]))
        index += 1 + width
    return tuple(changes)


def module_name(path: str) -> str | None:
    """The module a tracked .py file is imported as: `src/` is a source root; the rest is rooted at the checkout."""
    if not path.endswith(".py"):
        return None
    parts = (path[4:] if path.startswith("src/") else path)[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts or not all(part.isidentifier() for part in parts):
        return None
    return ".".join(parts)


def _prefixes(name: str) -> list[str]:
    parts = name.split(".")
    return [".".join(parts[: index + 1]) for index in range(len(parts))]


def _import_base(node: ast.ImportFrom, module: str | None, package: bool) -> str:
    """The absolute module a `from ... import` names ('' when a relative import has no known package)."""
    if not node.level:
        return node.module or ""
    if module is None:
        return ""
    parts = module.split(".") if package else module.split(".")[:-1]
    if node.level > 1:
        parts = parts[: len(parts) - (node.level - 1)]
    return ".".join([*parts, *([node.module] if node.module else [])])


def _imported_names(tree: ast.AST, module: str | None, package: bool, nodes: list[ast.AST] | None = None) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree) if nodes is None else nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.update(_prefixes(alias.name))
        elif isinstance(node, ast.ImportFrom):
            base = _import_base(node, module, package)
            if not base:
                continue
            names.update(_prefixes(base))
            names.update(f"{base}.{alias.name}" for alias in node.names if alias.name != "*")
    return names


def _name_imports(nodes: list[ast.AST], module: str | None, package: bool, modules: set[str]) -> set[str]:
    """The modules whose own names a file uses: `import a.b` uses a.b; `from a import x` uses a, unless every x is
    itself a module (then it imports those submodules, not a's names)."""
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = _import_base(node, module, package)
            if not base:
                continue
            submodules = {f"{base}.{alias.name}" for alias in node.names} & modules
            names |= submodules
            if len(submodules) < len(node.names):
                names.add(base)
    return names


def _flatten_division(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return [*_flatten_division(node.left), *_flatten_division(node.right)]
    return [node]


_LAUNCH_CALLS = ("pathsep.join", "sys.path.insert", "sys.path.append")


def _launch_constants(nodes: list[ast.AST]) -> set[int]:
    """The string constants that only put a folder on a child's or this interpreter's import path (`PYTHONPATH`,
    `os.pathsep.join`, `sys.path`, an `import_roots=` argument). Such a folder is not read: a launched child imports
    only the modules its program names, and those are import or string-import edges (issue 735)."""
    found: set[int] = set()

    def mark(node: ast.AST) -> None:
        found.update(id(child) for child in ast.walk(node) if isinstance(child, ast.Constant))

    for node in nodes:
        if isinstance(node, ast.Call):
            attribute = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            launch = attribute in ("join", "insert", "append") and ast.unparse(node.func).endswith(_LAUNCH_CALLS)
            if launch or (attribute in ("setenv", "putenv") and node.args and _is_text(node.args[0], "PYTHONPATH")):
                for argument in node.args:
                    mark(argument)
            for keyword in node.keywords:
                if keyword.arg == "import_roots":
                    mark(keyword.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if key is not None and _is_text(key, "PYTHONPATH"):
                    mark(value)
        elif isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Subscript) and _is_text(target.slice, "PYTHONPATH") for target in targets):
                mark(node.value)
    return found


def _unread_constants(tree: ast.AST, nodes: list[ast.AST] | None = None) -> set[int]:
    """String constants that name no checkout path: import-path roots and temporary-folder chains."""
    nodes = list(ast.walk(tree)) if nodes is None else nodes
    return _launch_constants(nodes) | _temporary_constants(nodes)


def _is_text(node: ast.AST, text: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == text


_TEMPORARY = ("tmp_path", "tmpdir", "tempfile", "mkdtemp", "TemporaryDirectory")


def _names_in(node: ast.AST) -> set[str]:
    return {child.id if isinstance(child, ast.Name) else child.attr for child in ast.walk(node) if isinstance(child, (ast.Name, ast.Attribute))}


def _temporary_constants(nodes: list[ast.AST]) -> set[int]:
    """The string constants of `/` chains rooted at a temporary folder: a function's `tmp*` parameter, or a local
    assigned from an expression that names one (`repo = make_repo(tmp_path, "x")`, `root = tmp_path / "r"`). Such a
    chain names a folder the test builds, not the checkout. Any other root (a module constant, another parameter
    name, a helper's argument), or a name also bound to anything else, stays a possible checkout path (issue 735)."""
    markers = set(_TEMPORARY)
    found: set[int] = set()
    for function in nodes:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        arguments = function.args
        temporary = {arg.arg for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs) if arg.arg.startswith("tmp")}
        inside = list(ast.walk(function))
        bound = [
            ({child.id for target in (node.targets if isinstance(node, ast.Assign) else [node.target]) for child in ast.walk(target) if isinstance(child, ast.Name)},
             _names_in(node.value))
            for node in inside if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
        ]
        if not temporary and not any(names & markers for _, names in bound):
            continue
        grew = True
        while grew:
            grew = False
            for targets, names in bound:
                if names & (temporary | markers) and targets - temporary:
                    temporary |= targets
                    grew = True
        for targets, names in bound:
            if not names & (temporary | markers):
                temporary -= {name for name in targets if not name.startswith("tmp")}
        if not temporary:
            continue
        for node in inside:
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                parts = _flatten_division(node)
                if isinstance(parts[0], ast.Name) and parts[0].id in temporary:
                    found.update(id(part) for part in parts if isinstance(part, ast.Constant))
    return found


def _path_texts(tree: ast.AST, skip: set[int] | None = None, nodes: list[ast.AST] | None = None) -> tuple[set[str], set[str]]:
    """Path-like text a module names: (string constants, segments joined by `/` or passed to a Path call).
    Constants in `skip` (import-path roots and temporary folders, `_unread_constants`) name nothing."""
    nodes = list(ast.walk(tree)) if nodes is None else nodes
    skip = _unread_constants(tree, nodes) if skip is None else skip
    loose: set[str] = set()
    joined: set[str] = set()
    # Only a whole `a / b / c` chain names a path; its inner sub-chains are prefixes nobody named.
    inner = {id(child) for node in nodes if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) for child in (node.left, node.right)}
    for node in nodes:
        if id(node) in skip:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) < 300:
            loose.add(node.value)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div) and id(node) not in inner:
            parts = _flatten_division(node)
            if any(id(part) in skip for part in parts):
                continue
            run: list[str] = []
            for part in [*parts, None]:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    run.append(part.value)
                    continue
                if run:
                    joined.add("/".join(run))
                run = []
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name in _PATH_CALLS and node.args and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) and id(arg) not in skip for arg in node.args):
                joined.add("/".join(str(arg.value) for arg in node.args))  # type: ignore[attr-defined]
    return loose, joined


def _root_names(tree: ast.Module) -> set[str]:
    """Module-level names bound (transitively) from an expression mentioning `__file__`: the checkout root."""
    roots: set[str] = set()
    grew = True
    while grew:
        grew = False
        for statement in tree.body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign)) and statement.value is not None:
                if "__file__" in ast.unparse(statement.value) or _names_in(statement.value) & roots:
                    targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
                    new = {child.id for target in targets for child in ast.walk(target) if isinstance(child, ast.Name)} - roots
                    roots |= new
                    grew = grew or bool(new)
    return roots


def _rooted_names(tree: ast.Module, nodes: list[ast.AST], skip: set[int]) -> set[str]:
    """One-segment names a module joins to the checkout root: `/` chains whose first operand is, or is a module-level
    name bound (transitively) from, an expression mentioning `__file__`."""
    roots = _root_names(tree)
    found: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parts = _flatten_division(node)
            first, rest = parts[0], parts[1:]
            if len(rest) != 1 or not isinstance(rest[0], ast.Constant) or not isinstance(rest[0].value, str) or id(rest[0]) in skip:
                continue
            if (isinstance(first, ast.Name) and first.id in roots) or "__file__" in ast.unparse(first):
                found.add(_normal(rest[0].value))
    return found


_WALK_CALLS = frozenset({"tracked_repository_files", "rglob", "walk", "iterdir", "glob", "scandir", "listdir"})
WHOLE_CHECKOUT = "*"


def _helper_walkers(tree: ast.Module, folders: set[str]) -> dict[str, frozenset[str]]:
    """The module's functions that walk folders (they, or a function of this module they call, call a walker such as
    `tracked_repository_files` or `rglob`), each with the tracked folder names it reaches through its body and the
    module constants it uses; an empty set means the folders are not named here (issue 735)."""
    functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    constants = {
        target.id: node.value for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target]) if isinstance(target, ast.Name)
    }

    def called(node: ast.AST) -> set[str]:
        return {
            call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id
            for call in ast.walk(node) if isinstance(call, ast.Call) and isinstance(call.func, (ast.Attribute, ast.Name))
        }

    walkers: dict[str, frozenset[str]] = {}
    for name in functions:
        seen: set[str] = set()
        queue, walks, named = [name], False, set()
        while queue:
            current = queue.pop()
            if current in seen or current not in functions:
                continue
            seen.add(current)
            body = functions[current]
            calls = called(body)
            walks = walks or bool(calls & _WALK_CALLS)
            used = [constants[child.id] for child in ast.walk(body) if isinstance(child, ast.Name) and child.id in constants]
            for part in (body, *used):
                named |= {text for child in ast.walk(part) if isinstance(child, ast.Constant) and isinstance(child.value, str) and (text := _normal(child.value)) in folders}
            queue += sorted(calls & set(functions))
        if walks:
            walkers[name] = frozenset(named)
    return walkers


def _rooted_walk_marks(tree: ast.Module, module: str | None, package: bool, walkers: dict[str, dict[str, frozenset[str]]], folders: set[str]) -> dict[int, set[str]]:
    """For each top-level statement of a test module, `walk:<folder>` marks for every call in it that passes the
    checkout root to an imported helper function that walks folders (`launch_functions(_ROOT)`): the test reads the
    real checkout through that helper. Folders are the helper's, plus folder names in the call itself; none known
    marks the whole checkout (issue 735)."""
    roots = _root_names(tree)
    if not roots:
        return {}
    imported: dict[str, tuple[str, str | None]] = {}  # local name -> (module, function) or (module, None)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            base = _import_base(node, module, package)
            for alias in node.names:
                full = f"{base}.{alias.name}"
                imported[alias.asname or alias.name] = (full, None) if full in walkers else (base, alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imported[alias.asname or alias.name] = (alias.name, None)
    marks: dict[int, set[str]] = {}
    for statement in tree.body:
        for call in ast.walk(statement):
            if not isinstance(call, ast.Call):
                continue
            if not any(isinstance(child, ast.Name) and child.id in roots for argument in (*call.args, *(k.value for k in call.keywords)) for child in ast.walk(argument)):
                continue
            func = call.func
            if isinstance(func, ast.Name) and func.id in imported and imported[func.id][1] is not None:
                target, name = imported[func.id]
            elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and imported.get(func.value.id, ("", ""))[1] is None:
                target, name = imported[func.value.id][0], func.attr
            else:
                continue
            if name not in walkers.get(target, {}):
                continue
            named = walkers[target][name] | {text for child in ast.walk(call) if isinstance(child, ast.Constant) and isinstance(child.value, str) and (text := _normal(child.value)) in folders}
            marks.setdefault(id(statement), set()).update(f"walk:{folder}" for folder in (named or {WHOLE_CHECKOUT}))
    return marks


def _is_test_owner(statement: ast.stmt) -> bool:
    if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return statement.name.startswith("test")
    return isinstance(statement, ast.ClassDef) and any(
        isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test") for child in statement.body
    )


def _names_used(statement: ast.stmt, defined: set[str]) -> set[str]:
    """Module-level names a statement can reach: loaded names, parameter names (fixtures are requested by name) and
    string constants that equal a defined name (`usefixtures("x")`, `getfixturevalue("x")`)."""
    used: set[str] = set()
    for node in ast.walk(statement):
        if isinstance(node, ast.Name):
            used.add(node.id)
        elif isinstance(node, ast.arg):
            used.add(node.arg)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in defined:
            used.add(node.value)
    return used


def _owners(tree: ast.Module, skip: set[int], wanted: set[str], marks: dict[int, set[str]] | None = None) -> dict[str, frozenset[str]]:
    """For each wanted path text a test module names (and each extra mark a top-level statement carries), the test
    functions or classes that reach it through the module's own helpers, constants and fixtures. A text that
    module-level code, an autouse fixture or nothing a test reaches also names is left out: then the whole file counts
    as reading it (issue 735)."""
    defined: dict[str, list[ast.stmt]] = {}
    tests: list[ast.stmt] = []
    everyone: list[ast.stmt] = []  # module-level code and autouse fixtures run for every test in the file
    texts: dict[int, set[str]] = {}
    for statement in tree.body:
        loose, joined = _path_texts(statement, skip)
        texts[id(statement)] = {text for text in map(_normal, loose | joined) if text in wanted} | (marks or {}).get(id(statement), set())
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.setdefault(statement.name, []).append(statement)
            if _is_test_owner(statement):
                tests.append(statement)
            elif any("autouse=True" in ast.unparse(decorator) for decorator in statement.decorator_list):
                everyone.append(statement)
        elif isinstance(statement, (ast.Assign, ast.AnnAssign)):
            targets = statement.targets if isinstance(statement, ast.Assign) else [statement.target]
            for name in {node.id for target in targets for node in ast.walk(target) if isinstance(node, ast.Name)}:
                defined.setdefault(name, []).append(statement)
        else:
            everyone.append(statement)
    names = set(defined)

    def reach(start: ast.stmt) -> set[str]:
        found, done, queue = set(texts[id(start)]), {id(start)}, list(_names_used(start, names))
        while queue:
            for statement in defined.get(queue.pop(), ()):
                if id(statement) not in done:
                    done.add(id(statement))
                    found |= texts[id(statement)]
                    queue += _names_used(statement, names)
        return found

    whole = set().union(*(reach(statement) for statement in everyone)) if everyone else set()
    owned: dict[str, set[str]] = {}
    for statement in tests:
        for text in reach(statement):
            owned.setdefault(text, set()).add(statement.name)  # type: ignore[attr-defined]
    return {text: frozenset(owners) for text, owners in owned.items() if text not in whole}


def _normal(text: str) -> str:
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/")


def build_dependency_map(sources: dict[str, str], tracked: tuple[str, ...] | list[str] | frozenset[str], manifest: ProfileManifest) -> DependencyMap:
    """Import, string-import and path-reference edges of every tracked Python source."""
    tracked_set = frozenset(tracked) | frozenset(sources)
    folders = {str(parent) for path in tracked_set for parent in PurePosixPath(path).parents if str(parent) != "."}
    # A folder holding Python code (outside fixtures) is scanned or run when named, never read as data.
    code_folders = {
        str(parent) for path in tracked_set if path.endswith(".py")
        for parent in PurePosixPath(path).parents if str(parent) != "." and not str(parent).startswith("tests/fixtures")
    }
    module_of = {path: name for path in sources if (name := module_name(path)) is not None}
    modules = set(module_of.values())
    top_packages = {name.split(".", 1)[0] for name in module_of.values()}
    importers: dict[str, set[str]] = {}
    name_importers: dict[str, set[str]] = {}
    references: set[tuple[str, str, str]] = set()
    owners: dict[tuple[str, str], frozenset[str]] = {}
    rooted: set[tuple[str, str]] = set()
    platform: set[str] = set()
    unparsed: set[str] = set()
    trees: dict[str, ast.Module] = {}
    for path, source in sorted(sources.items()):
        try:
            trees[path] = ast.parse(source)
        except SyntaxError:
            unparsed.add(path)
    walkers = {module_of[path]: found for path, tree in trees.items() if path in module_of and not _is_test_module(path) and (found := _helper_walkers(tree, folders))}
    walks: set[tuple[str, str, frozenset[str] | None]] = set()
    for path, tree in trees.items():
        package = path.endswith("__init__.py")
        nodes = list(ast.walk(tree))
        names = _imported_names(tree, module_of.get(path), package, nodes)
        used = _name_imports(nodes, module_of.get(path), package, modules)
        skip = _unread_constants(tree, nodes)
        loose, joined = _path_texts(tree, skip, nodes)
        for text in loose:
            if _DOTTED.fullmatch(text) and text.split(".", 1)[0] in top_packages:
                names.update(_prefixes(text))
                used.add(text)
        for name in names:
            importers.setdefault(name, set()).add(path)
        for name in used:
            name_importers.setdefault(name, set()).add(path)
        named: set[str] = set()
        for text in loose | joined:
            candidate = _normal(text)
            if not candidate or candidate.startswith("/") or ".." in candidate.split("/"):
                continue
            # A one-segment name counts only when built as a path or when it is a dotted file name.
            if "/" not in candidate and text not in joined and "." not in candidate:
                continue
            if candidate in tracked_set:
                references.add((candidate, path, "data"))
                named.add(candidate)
            elif candidate in folders:
                references.add((candidate, path, "scan" if candidate in code_folders else "data"))
                named.add(candidate)
        if named and _is_test_module(path) and isinstance(tree, ast.Module):
            owners.update(((path, text), found) for text, found in _owners(tree, skip, named).items())
            rooted.update((path, name) for name in _rooted_names(tree, nodes, skip) if "/" not in name and name in named)
        if _is_test_module(path) and (marks := _rooted_walk_marks(tree, module_of.get(path), package, walkers, folders)):
            marked = set().union(*marks.values())
            found_owners = _owners(tree, skip, set(), marks)
            walks.update((mark[len("walk:"):], path, found_owners.get(mark)) for mark in marked)
        imported = _imports(tree, nodes)
        if _reads_platform(nodes) or imported & _NATIVE_MODULES or (path.startswith("src/") and "subprocess" in imported):
            platform.add(path)
    return DependencyMap(
        module_of=module_of, importers={name: frozenset(files) for name, files in importers.items()},
        references=tuple(sorted(references)), platform_files=frozenset(platform), unparsed=frozenset(unparsed),
        tracked=tracked_set, manifest=manifest, name_importers={name: frozenset(files) for name, files in name_importers.items()},
        owners=owners, rooted=frozenset(rooted), walks=tuple(sorted(walks, key=lambda row: (row[0], row[1]))),
    )


def _matches(path: str, patterns: tuple[str, ...]) -> bool:
    pure = PurePosixPath(path)
    return any(pure.full_match(pattern) for pattern in patterns)


_MACHINE_SUFFIXES = (".json", ".jsonl", ".yml", ".yaml", ".toml", ".py", ".csv")


def _is_prose(path: str) -> bool:
    """`docs/**` except machine-readable data, root `*.md`, and prose under `reports/` (v4 standing prose rule)."""
    if path.startswith("docs/"):
        return not path.endswith(_MACHINE_SUFFIXES)
    return path.endswith(".md") and ("/" not in path or path.startswith("reports/"))


def _is_test_module(path: str) -> bool:
    name = PurePosixPath(path).name
    return path.startswith("tests/") and name.startswith("test_") and name.endswith(".py")


def _scanners(path: str, dependencies: DependencyMap, *, through_tools: bool = False) -> list[str]:
    """Test files that scan or run a folder of code holding the changed path (`ROOT / "src"`, `"tests/unit"`).
    They are selected, but they consume no particular file, so they never make a change count as mapped.
    With `through_tools` (prose), the tests a scanning tool reaches by import count too: a tool that reads every
    document (`tools/doc_paths.py`) reads a new one as well, while a code change already runs every gate and a
    tool that runs a code folder gives its own tests nothing from each file there."""
    readers = {
        reader for referenced, reader, kind in dependencies.references
        if kind == "scan" and path.startswith(referenced + "/")
    }
    found = {reader for reader in readers if _is_test_module(reader)}
    if through_tools:
        for tool in sorted(readers - found):
            found.update(file for file in _dependents(tool, dependencies) if _is_test_module(file))
    return sorted(found)


def _dependents(path: str, dependencies: DependencyMap) -> list[str]:
    """Files reached from a changed path: its importers (by module name, so a removed module still finds
    them) and the readers of it as data, then transitively whatever imports those. Only the changed
    path's own bytes changed, so data references apply to it alone; imports carry the change. Stable order."""
    reached_order: list[str] = []
    found: set[str] = {path}
    queue = [path]
    while queue:
        current = queue.pop(0)
        name = dependencies.module_of.get(current) or module_name(current)
        reached = set(dependencies.importers.get(name, ())) if name else set()
        if current == path:
            reached |= {
                reader for referenced, reader, kind in dependencies.references
                if kind == "data" and (path == referenced or path.startswith(referenced + "/"))
            }
        for file in sorted(reached - found):
            found.add(file)
            reached_order.append(file)
            queue.append(file)
    return reached_order


# --- The commit's exercise rule (issue 735 checkpoint 2) ---------------------------------------------------------
# A commit runs the tests that exercise its change, not every test its import closure reaches. Import-time breakage of
# any transitive dependent is caught before selection by the runner's full collection (it imports every test module);
# API breakage by the always-run mypy hooks; everything else by the full CI run on every PR and main push.


def _module_importers(path: str, dependencies: DependencyMap) -> set[str]:
    name = dependencies.module_of.get(path) or module_name(path)
    return set(dependencies.importers.get(name, ())) if name else set()


def _see_through(files: set[str], dependencies: DependencyMap, seen: set[str]) -> tuple[set[str], set[str]]:
    """(test modules, other files) reached from `files`, passing through a package `__init__` to the files that use
    the package's own (re-exported) names, and through a non-test helper under `tests/` to its importers."""
    tests: set[str] = set()
    others: set[str] = set()
    queue = sorted(files)
    while queue:
        file = queue.pop()
        if file in seen:
            continue
        seen.add(file)
        if _is_test_module(file):
            tests.add(file)
        elif file.endswith("__init__.py"):
            name = dependencies.module_of.get(file) or module_name(file)
            queue += sorted(set(dependencies.name_importers.get(name or "", ())) - seen)
        elif file.startswith("tests/") and file.endswith(".py"):
            queue += sorted(_module_importers(file, dependencies) - seen)
        else:
            others.add(file)
    return tests, others


def _readers(path: str, dependencies: DependencyMap) -> set[str]:
    return {reader for referenced, reader, kind in dependencies.references if kind == "data" and (path == referenced or path.startswith(referenced + "/"))}


def _consumer_tests(start: set[str], dependencies: DependencyMap, seen: set[str]) -> dict[str, str]:
    """Test modules exercising each production consumer in `start`, per consumer: the tests that import it (through a
    re-exporting package and test helpers); a consumer without tests passes on to its own consumers, on that branch
    only. A test found for one consumer ends nothing on another branch. Maps each test module to the consumer whose
    tests it is (issue 735, Codex's design-stop ruling)."""
    found: dict[str, str] = {}
    queue = sorted(start)
    while queue:
        consumer = queue.pop(0)
        tests, further = _see_through(_module_importers(consumer, dependencies), dependencies, {consumer} | seen)
        if tests:
            for test in sorted(tests):
                found.setdefault(test, consumer)
            continue
        for source in sorted(further - seen):
            seen.add(source)
            queue.append(source)
    return found


def _exercisers(path: str, dependencies: DependencyMap) -> tuple[dict[str, str], set[str], set[str]]:
    """What exercises a changed file: (test module -> the production consumer it exercises the change through, "" for
    a direct test; test modules that read it by name; test modules whose audits read it). A code file's tests import it
    or one of its consumers; a tool that names a code file inspects it, so only that tool's audits (and the gates, global
    anyway) run for it, never its fixture tests; a data file's consumers are its readers."""
    seen = {path}
    direct, consumers = _see_through(_module_importers(path, dependencies), dependencies, seen)
    readers = _readers(path, dependencies)
    reading = {reader for reader in readers if _is_test_module(reader)}
    helper_tests, tools = _see_through({reader for reader in readers - reading if reader.startswith("tests/")}, dependencies, set(seen))
    tools |= {reader for reader in readers if not reader.startswith("tests/")}
    audited: set[str] = set()
    if path.endswith(".py"):
        tool_tests, _ = _see_through(set().union(*(_module_importers(tool, dependencies) for tool in tools)) if tools else set(), dependencies, set(seen))
        audited = tool_tests | helper_tests
    else:
        direct |= helper_tests
        consumers |= tools
    exercising = dict.fromkeys(sorted(direct), "")
    for test, consumer in _consumer_tests(consumers, dependencies, set(seen) | consumers).items():
        exercising.setdefault(test, consumer)
    return exercising, reading, audited


def _owned_nodes(file: str, named: str, by_file: dict[str, list[str]], dependencies: DependencyMap) -> list[str]:
    """The nodes of a test module that reach a path or folder it names: the owning functions and classes, else all."""
    nodes = by_file.get(file, [])
    owners = dependencies.owners.get((file, named))
    if owners is None:
        return nodes
    return [node for node in nodes if any(_node_match(node, f"{file}::{owner}") for owner in owners)]


def _named(path: str, reader: str, dependencies: DependencyMap) -> list[str]:
    """The paths or folders `reader` names that hold `path` (itself, or a folder above it)."""
    return sorted(
        referenced for referenced, file, kind in dependencies.references
        if file == reader and (path == referenced or path.startswith(referenced + "/"))
    )


def _commit_exercise(
    path: str, dependencies: DependencyMap, by_file: dict[str, list[str]], tiers: dict[str, str], *, scanners: bool = True,
) -> list[tuple[list[str], str]]:
    """The commit route's (nodes, reason) groups for one changed file: exercisers, audits that read it, and (unless
    prose, whose folder readers run through their gates) the test functions that scan a folder holding it."""
    exercising, reading, audited = _exercisers(path, dependencies)
    groups: list[tuple[list[str], str]] = [
        (by_file.get(file, []), f"exercises {path} through {consumer}" if consumer else f"exercises {path}") for file, consumer in sorted(exercising.items())
    ]
    for file in sorted(reading):
        groups += [(_owned_nodes(file, named, by_file, dependencies), f"exercises {path}") for named in _named(path, file, dependencies)]
    groups += [([node for node in by_file.get(file, []) if tiers[node] == "audit-current"], f"audit reads {path}") for file in sorted(audited)]
    for file in _scanners(path, dependencies) if scanners else ():
        for folder in _named(path, file, dependencies):
            groups.append((_owned_nodes(file, folder, by_file, dependencies), f"scans the folder of {path}"))
    for folder, file, owners in dependencies.walks if scanners else ():
        if folder == WHOLE_CHECKOUT or path == folder or path.startswith(folder + "/"):
            nodes = by_file.get(file, [])
            owned = nodes if owners is None else [node for node in nodes if any(_node_match(node, f"{file}::{owner}") for owner in owners)]
            groups.append((owned, f"inspects {'the checkout' if folder == WHOLE_CHECKOUT else folder} through a helper, holding {path}"))
    return groups


def _prose_reader_files(path: str, dependencies: DependencyMap) -> tuple[set[str], set[str]]:
    """(test modules that name a changed document -- a root document only through the checkout root --, test modules
    of the tools and helpers that name it)."""
    readers = _readers(path, dependencies)
    reading = {reader for reader in readers if _is_test_module(reader) and ("/" in path or (reader, path) in dependencies.rooted)}
    tools = {reader for reader in readers if not _is_test_module(reader)}
    tool_tests, _ = _see_through(set().union(*(_module_importers(tool, dependencies) for tool in tools)) if tools else set(), dependencies, {path})
    helper_tests, _ = _see_through({tool for tool in tools if tool.startswith("tests/")}, dependencies, {path})
    return reading, tool_tests | helper_tests


def _prose_readers(path: str, dependencies: DependencyMap, by_file: dict[str, list[str]], tiers: dict[str, str]) -> list[str]:
    """The commit route's readers of a changed document (issue 735): the test functions that name it, and the gates
    among the tests of a tool or helper that names it -- as for the folder readers of prose, a tool's own fixture
    tests read no real document."""
    reading, tool_tests = _prose_reader_files(path, dependencies)
    nodes = [node for reader in sorted(reading) for named in _named(path, reader, dependencies) for node in _owned_nodes(reader, named, by_file, dependencies)]
    return nodes + [node for file in sorted(tool_tests) for node in by_file.get(file, []) if tiers[node] == "gates"]


def _recognized(record: RecordRule, facts: dict[str, tuple[str | None, frozenset[str]]]) -> bool:
    schema, keys = facts.get(record.path, (None, frozenset()))
    return schema == record.schema and "schema" in keys and keys <= record.keys


def documentary_candidates(changes: ChangeSet, dependencies: DependencyMap, request: ProfileRequest) -> tuple[str, ...] | None:
    """For a commit whose every changed path is prose or a recognized documentary record, every test file its
    selection can draw on, so the runner collects only those (issue 735); None for any other change set. The
    selection over these files equals the selection over the whole collected suite."""
    if request.profile != "commit" or not changes.changes or not changes.old_graph:
        return None
    manifest = dependencies.manifest
    facts = {path: (schema, frozenset(keys)) for path, schema, keys in changes.records}
    declared = {record.path: record for record in manifest.records}
    tests = sorted(path for path in dependencies.tracked if _is_test_module(path))
    files = {file for file in tests if _matches(file, manifest.prose_gates)}
    for path in sorted({path for change in changes.changes for path in (change.path, change.old_path) if path}):
        if path in declared:
            if not _recognized(declared[path], facts):
                return None
            files |= {file for file in tests if _matches(file, declared[path].files)}
        elif _is_prose(path):
            reading, tool_tests = _prose_reader_files(path, dependencies)
            files |= reading | tool_tests | set(_scanners(path, dependencies, through_tools=True))
        else:
            return None
    return tuple(sorted(files))


def select_tests(changes: ChangeSet, classification: Classification, dependencies: DependencyMap, request: ProfileRequest) -> Selection:
    """The deterministic selection of a change-selected profile, with one reason per node."""
    profile = request.profile
    if profile not in CHANGE_SELECTED:
        raise SelectionError(f"profile {profile!r} is not change-selected; change-selected profiles are {list(CHANGE_SELECTED)}")
    manifest = dependencies.manifest
    tiers = classification.tiers
    by_file: dict[str, list[str]] = {}
    for node in sorted(tiers):
        by_file.setdefault(node.split("::", 1)[0], []).append(node)
    reasons: dict[str, str] = {}

    def add(nodes: list[str], reason: str) -> None:
        for node in sorted(nodes):
            reasons.setdefault(node, reason)

    paths = sorted({path for change in changes.changes for path in (change.path, change.old_path) if path})
    # A rename or copy is one change: it is mapped when either of its paths is.
    partner = {change.path: change.old_path for change in changes.changes if change.old_path}
    partner.update({old: new for new, old in list(partner.items())})
    mapped_paths: set[str] = set()
    unmapped_candidates: list[str] = []
    fallback: list[str] = [] if changes.old_graph else ["old view unavailable"]
    triggers: list[str] = []
    non_prose = False
    facts = {path: (schema, frozenset(keys)) for path, schema, keys in changes.records}
    declared = {record.path: record for record in manifest.records}
    for path in paths:
        record = declared.get(path) if profile == "commit" else None
        if record is not None:
            if _recognized(record, facts):
                add([node for file, nodes in by_file.items() if _matches(file, record.files) for node in nodes],
                    f"record {record.label} ({path}, {record.schema}): {record.why}")
                continue
            # Not the reviewed family: no documentary route, so it is code or data, and unmapped below.
            fallback.append(f"unrecognized record: {path}")
        if _is_prose(path):
            add([node for file, nodes in by_file.items() if _matches(file, manifest.prose_gates) for node in nodes], f"prose: docs gate for {path}")
            if profile == "commit":
                add(_prose_readers(path, dependencies, by_file, tiers), f"reads {path}")
            else:
                for file in _dependents(path, dependencies):
                    add(by_file.get(file, []), f"reads {path}")
            # Whole-folder readers read a new document too; the gates among them are the known gates for it.
            for file in _scanners(path, dependencies, through_tools=True):
                add([node for node in by_file.get(file, []) if tiers[node] == "gates"], f"prose: gate scans the folder of {path}")
            continue
        non_prose = True
        broad_path = _matches(path, manifest.broad_paths)
        if broad_path:
            fallback.append(f"broad: {path}")
        mapped = False
        if _is_test_module(path) and path not in dependencies.unparsed:
            add(by_file.get(path, []), f"changed {path}")
            mapped = True
        for rule in manifest.inputs:
            if _matches(path, rule.patterns):
                chosen = [node for node, tier in tiers.items() if tier in rule.tiers]
                chosen += [node for file, nodes in by_file.items() if _matches(file, rule.files) for node in nodes]
                add(chosen, f"input {rule.label} ({path}): {rule.why}")
                mapped = True
        reached = [] if path in dependencies.unparsed else _dependents(path, dependencies)
        if profile == "commit":
            if path not in dependencies.unparsed:
                for nodes, reason in _commit_exercise(path, dependencies, by_file, tiers):
                    add(nodes, reason)
        else:
            for file in reached:
                add(by_file.get(file, []), f"depends on {path}")
            for file in _scanners(path, dependencies):
                add(by_file.get(file, []), f"scans the folder of {path}")
        # Mapped means the change reaches a test: reaching only other sources leaves it untested here.
        reaches_test = any(_is_test_module(file) or file in by_file for file in reached)
        if mapped or reaches_test or broad_path:
            mapped_paths.add(path)
        else:
            unmapped_candidates.append(path)
        if path in dependencies.platform_files or _matches(path, manifest.platform_paths):
            triggers.append(path)
    fallback += [f"unmapped: {path}" for path in unmapped_candidates if partner.get(path) not in mapped_paths]
    broad = bool(fallback)
    gates = [node for node, tier in tiers.items() if tier == "gates"]
    if profile == "checkpoint":
        add(gates, "checkpoint: every gate")
    elif non_prose:
        add(gates, "commit: global gates for a code or data change")
    if broad:
        add([node for node, tier in tiers.items() if tier in {"core", "gates"}], "fallback:broad (" + "; ".join(fallback) + ")")
        triggers.append("fallback:broad")
    if triggers:
        platform_nodes = [node for node, tier in tiers.items() if tier in {"core", "gates"} and "platform" in classification.tags.get(node, ())]
        add(platform_nodes, f"platform trigger: {', '.join(sorted(triggers))}")
    current_audits = [node for node, tier in tiers.items() if tier == "audit-current"]
    if profile == "checkpoint":
        add(current_audits, "checkpoint: full-depth current audit")
    elif profile != "commit":
        for node in current_audits:
            reasons.pop(node, None)
    # R5 after G (accepted at Plan 11.30 Task 4): a commit keeps the current audits a changed input reached (by
    # dependency or declared input; broad fallback adds only core and gates) and runs them at quick depth.
    if profile == "quick":
        for node in [node for node in reasons if tiers.get(node) != "core"]:
            reasons.pop(node)
        if broad:
            add([node for node, tier in tiers.items() if tier == "core"], "fallback:broad (" + "; ".join(fallback) + ")")
    nodes = tuple(sorted(reasons))
    domains: dict[str, str] = {}
    for tier in EXPENSIVE_TIERS:
        members = [node for node in nodes if tiers[node] == tier]
        if members:
            domains[tier] = f"included: {reasons[members[0]]}"
        elif tier == "audit-current" and profile == "quick":
            domains[tier] = "omitted: the quick profile runs core only"
        else:
            domains[tier] = "omitted: no dependency or declared input of this domain changed"
    label = "selected"
    if not changes.changes and profile != "checkpoint":
        label = "no-commit-input" if profile == "commit" else "no-change-input"
    concurrency = tuple(node for node in nodes if "concurrency" in classification.tags.get(node, ())) if profile == "checkpoint" else ()
    real_triggers = tuple(sorted(set(triggers)))
    return Selection(
        profile=profile, label=label, nodes=nodes, reasons={node: reasons[node] for node in nodes},
        fallback=tuple(fallback), platform_triggers=real_triggers, domains=domains,
        obligations=(WSL_OBLIGATION,) if real_triggers and profile == "commit" else (),
        provisional=tuple(changes.provisional), concurrency=concurrency,
        audit_depth="full" if profile == "checkpoint" else "quick" if any(tiers[node] == "audit-current" for node in nodes) else "none",
    )
