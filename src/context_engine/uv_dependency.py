"""uv projects: a bounded, offline projection of a universal ``uv.lock`` for one workspace member and target (Plan 12.18
Task 3).

Never runs uv and never resolves: the lock's chosen versions are followed from the selected member for an explicit marker
environment, its selected extras and dependency groups. Marker and version semantics are ``packaging``'s. Anything the
lock alone cannot decide stays on a visible frontier: an unknown target, an unsupported source, or a lock that no longer
matches the project (stale). Only a package whose source is public PyPI is marked public; workspace members and other indexes
never are.
"""

from __future__ import annotations

import math
import posixpath
import re
import tomllib
from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache
from ipaddress import IPv4Address, IPv6Address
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
    "exclude-dependencies": "excludes",
}
_SETTINGS = {  # what the lock was resolved under: the project's word -> the lock's table and word, and uv's own default
    "resolution": ("options", "resolution-mode", "highest"),
    "prerelease": ("options", "prerelease-mode", "if-necessary-or-explicit"),
    "fork-strategy": ("options", "fork-strategy", "requires-python"),
    "exclude-newer": ("options", "exclude-newer", None),
    "exclude-newer-package": ("options", "exclude-newer-package", None),
    "environments": ("", "supported-markers", None),
    "required-environments": ("", "required-markers", None),
    "conflicts": ("", "conflicts", None),
    "dependency-metadata": ("manifest", "dependency-metadata", None),
}
# Codex CP1 fourth review: what uv 0.11.29 reads is bounded here. A key of `[tool.uv]`, of an index or of the lock that is not
# in these lists, or has another shape, leaves the lock unchecked: a new form is said and stops every send, never passed over.
_TOOL_COMPARED = frozenset(
    {*_CONSTRAINTS, *_SETTINGS, "sources", "workspace", "dev-dependencies", "index", "index-url", "extra-index-url", "no-index"}
)
_TOOL_WITHOUT_EFFECT = frozenset(  # on what a lock holds: how uv runs, installs and publishes
    """required-version default-groups package managed pip cache-keys build-backend system-certs native-tls offline no-cache cache-dir
    preview preview-features python-preference python-downloads concurrent-downloads concurrent-builds concurrent-installs
    keyring-provider link-mode compile-bytecode reinstall reinstall-package publish-url trusted-publishing check-url add-bounds
    audit""".split()  # noqa: SIM905
)
_INDEX_KEYS = frozenset({"name", "url", "explicit", "default", "authenticate", "publish-url", "format"})
_SOURCE_KEYS = {  # by the key that names the source: what may stand beside it
    "workspace": {"editable"},
    "git": {"rev", "tag", "branch", "subdirectory"},
    "url": {"subdirectory"},
    "path": {"editable", "package"},
    "index": set[str](),
}
_FLAGS = frozenset({"workspace", "editable", "package"})  # true or false; every other value of a source is text
_ADDRESS = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
_AUTHORITY = r"(?:[^/?#\\]*@)?(?:\[([0-9A-Fa-f:.]+)\]|([^\s\x00-\x1f\x7f/?#\\@:%<>\[\]^|]+))(?::([0-9]{0,5}))?"  # an IPv6 address or a host, and a port
_NUMBER = re.compile(r"[0-9]+|0[xX][0-9A-Fa-f]*")
_WEB_SCHEMES = ("http", "https")
_GIT_SCHEMES = (*_WEB_SCHEMES, "ssh", "git", "git+http", "git+https", "git+ssh")
_LIMIT = r"(?:==|!=|<=|>=|~=|<|>) *[0-9A-Za-z.!*+-]{1,18}"  # a longer number may be one that uv does not hold
_ARCHIVE = r"[0-9A-Za-z._-]+\.(?:whl|zip|tgz|tbz|txz|tlz|tar(?:\.[0-9a-z]+)?)(?![0-9A-Za-z._-])"  # uv takes such a name for a file
_PLAIN = re.compile(rf"(?!(?i:{_ARCHIVE}))[0-9A-Za-z._-]+(?:\[[^\]]+\])? *(?:{_LIMIT}(?: *, *{_LIMIT})*)?")
# the closed form of a bare file: the keys, and the one spelling of each text that uv reads there. uv does not read the rest
_BARE_KEYS = frozenset(
    """name version requires-python dependencies description readme license authors maintainers keywords classifiers urls""".split()  # noqa: SIM905
)
_BARE_NAME, _BARE_VERSION = r"[0-9A-Za-z]+(?:[._-][0-9A-Za-z]+)*", r"[0-9]{1,18}(?:\.[0-9]{1,18})*"
_BARE_LIMITS = rf" *(?:==|!=|<=|>=|<|>) *{_BARE_VERSION}(?: *, *(?:==|!=|<=|>=|<|>) *{_BARE_VERSION})*"
_BARE_REQUIREMENT = re.compile(rf"(?!(?i:{_ARCHIVE})){_BARE_NAME}(?:{_BARE_LIMITS})?")
_EMPTY = re.compile(r"\s*[0-9A-Za-z._-]+\s*(?:\[[^\]]*\]\s*)?\(\s*\)")
_LONG = re.compile(r"[0-9]{19}")
_WINDOWS = default_environment()["os_name"] == "nt"
_INDEX_NAME = re.compile(r"[A-Za-z0-9._-]+")
_LOCK_KEYS = frozenset({"version", "revision", "requires-python", "resolution-markers", "options", "manifest", "package"})
_LOCK_REVISIONS = range(4)  # uv counts one up when a lock of the same version gains a form
_PACKAGE_KEYS = frozenset(
    "name version source resolution-markers dependencies optional-dependencies dev-dependencies metadata sdist wheels".split()  # noqa: SIM905
)
_LOCAL_REFERENCES = ("directory", "path", "editable", "virtual")  # a lock requirement's own words for a local reference
_COMMIT = re.compile(r"[^#]+#[0-9A-Fa-f]{40}")
_REVISION = re.compile(r"[?&]((?:rev|tag|branch)=[^&#]+)")  # with its kind: a tag and a branch of one name differ
_SUBDIRECTORY = re.compile(r"[?&#]subdirectory=([^&#]+)")
_UNSAID = "local unsaid "  # a path source that leaves `directory` or `virtual` to the file it names
# Sources with no one reference to compare: a conditional one or an index this file does not define, whose name is left out
# and reported as unchecked, and a workspace member, which matches any local reference: its folder need not carry its name.
_CONDITIONAL, _WORKSPACE = "conditional", "workspace"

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
    workspace_excluded: tuple[str, ...] = ()
    dynamic: bool = False  # its requirements are not in this file: a build backend or another tool's table holds them
    version: str = ""  # normalized, or empty when a build backend holds it
    settings: Mapping[str, object] = field(default_factory=dict)  # those in `_SETTINGS` that are written out
    indexes: frozenset[str] = frozenset()  # where uv looks for a plain name, spelled as a lock's reference
    unread: tuple[str, ...] = ()  # why what this file says of the resolution cannot be compared
    configured: bool = False  # it has a `[tool.uv]` table, so uv looks for its settings no further up
    addresses: Mapping[str, str] = field(default_factory=dict)  # an index's name -> its address, spelled as a lock's reference
    installed: bool | None = None  # whether uv installs the project itself; None when this file does not say
    heads: bool = False  # it has a workspace table, which uv refuses in a member
    others: frozenset[tuple[str, str]] = frozenset()  # what its own `[tool.uv.sources]` says of other projects
    loose: bool = False  # uv may stop at a setting that is compared in the workspace root alone
    aliases: frozenset[str] = frozenset()  # its name in Poetry's own table, which an older Poetry builds it under
    bare: bool = False  # it holds nothing that uv might not read: only then is it known to say its folder is no package
    unresolved_indexes: Mapping[str, str] = field(default_factory=dict)  # unconditional source name -> index name missing here

    def under(self, root: UvProject, *, inherit_indexes: bool = False) -> UvProject:
        """Apply the workspace root's sources to the lock's member. Verified members can also inherit named indexes.
        A member's own source and index definition come first. Differing addresses for one index name are still unchecked."""
        moved = any(root.addresses.get(name, address) != address for name, address in self.addresses.items())
        indexes = root.addresses if inherit_indexes else {}
        inherited = {name: indexes[index] for name, index in self.unresolved_indexes.items() if index in indexes}
        own_sources = {**self.sources, **inherited}
        unread = tuple(reason for reason in self.unread if reason != "conditional_sources" or _CONDITIONAL in own_sources.values())
        unread = (*unread, *["resolution_settings"] * moved, *["workspace_members"] * (self.heads and self is not root))
        return replace(
            self,
            sources={**root.sources, **own_sources},
            others=frozenset((name, source) for name, source in own_sources.items() if name != self.name),
            unread=unread,
        )

    @property
    def local_names(self) -> frozenset[str]:
        """Names this project says are not plain index names: its own, in Poetry's table too, each uv source, and each requirement
        with a direct reference (``name @ file:///...``), wherever it is declared (Codex CP1 blocker 2)."""
        declared = (self.dependencies, *self.optional.values(), *self.groups.values(), *self.constraints.values())
        references = {_canon(item.name) for items in declared for item in items if item.url}
        return frozenset({self.name, *self.aliases, *self.sources, *references} - {""})

    @property
    def extras(self) -> tuple[str, ...]:
        return tuple(sorted(self.optional))


def _toml(data: bytes, limit: int, prefix: str) -> dict[str, Any]:
    if len(data) > limit:
        raise UvRejected(f"{prefix}_too_large")
    try:
        return tomllib.loads(data.decode("utf-8-sig"))  # a Windows editor's byte-order mark, which uv skips too
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise UvRejected(f"{prefix}_malformed") from error


def _specifiers(value: object) -> SpecifierSet:
    if not isinstance(value, str) or value and not all(map(str.strip, value.split(","))):
        raise InvalidSpecifier("not a list of limits")  # `packaging` also takes a list, and passes over an empty limit
    return SpecifierSet(value)


def _requirements(values: object) -> tuple[Requirement, ...]:
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise UvRejected("pyproject_malformed")
    if any(_EMPTY.match(value) for value in values):  # `packaging` passes over an empty list of limits
        raise UvRejected("pyproject_malformed")
    try:
        return tuple(Requirement(value) for value in values)
    except InvalidRequirement as error:
        raise UvRejected("pyproject_malformed") from error


def _table(raw: object) -> dict[str, Any]:
    """A table by its normalized names: uv refuses a key that is no name, or one given twice (Codex CP1 sixth review, 1)."""
    if not isinstance(raw, dict):
        raise UvRejected("pyproject_malformed")
    try:
        named = {str(canonicalize_name(name, validate=True)): value for name, value in raw.items()}
    except InvalidName as error:
        raise UvRejected("pyproject_malformed") from error
    if len(named) != len(raw):
        raise UvRejected("pyproject_malformed")
    return named


def _groups(raw: object) -> dict[str, tuple[Requirement, ...]]:
    """PEP 735 groups with ``include-group`` expanded; a cycle or an unknown include is malformed."""
    groups = _table(raw)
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


def parse_pyproject(data: bytes, *, names_only: bool = False, folder: str = "") -> UvProject:
    """``names_only``: the file is read for its local names alone, so a workspace root with no ``[project]`` table has no
    name of its own rather than being malformed. ``folder`` is the file's, from the lock's."""
    try:
        return _parse_pyproject(data, names_only, folder)
    except RecursionError as error:  # an include-group chain or a marker nested past packaging's recursive parser (Fable CP1 m2)
        raise UvRejected("pyproject_malformed") from error


def _parse_pyproject(data: bytes, names_only: bool, folder: str) -> UvProject:
    document = _toml(data, MAX_PYPROJECT_BYTES, "pyproject")
    unnamed = names_only and "project" not in document
    project = {} if unnamed else document.get("project")
    if not isinstance(project, dict) or not (unnamed or isinstance(project.get("name"), str)):
        raise UvRejected("pyproject_malformed")
    try:
        name = "" if unnamed else str(canonicalize_name(project["name"], validate=True))
        requires_python = _specifiers(project["requires-python"]) if "requires-python" in project else None
        for limit in requires_python or ():
            Version(limit.version if limit.operator == "===" else "0")  # `packaging` takes any text there
        version = str(Version(project["version"])) if "version" in project else ""
        if _LONG.search(f"{version} {requires_python}"):
            raise InvalidVersion("a number uv cannot hold")
    except (InvalidName, InvalidSpecifier, InvalidVersion, TypeError) as error:
        raise UvRejected("pyproject_malformed") from error
    optional = {extra: _requirements(values) for extra, values in _table(project.get("optional-dependencies", {})).items()}
    groups = _groups(document.get("dependency-groups", {}))
    tables = document.get("tool", {})
    configured = isinstance(tables, dict) and "uv" in tables
    shaped = isinstance(tables, dict) and isinstance(tables.get("uv", {}), dict)
    tool = tables.get("uv", {}) if shaped else {}
    poetry = tables.get("poetry", {}) if isinstance(tables, dict) else {}
    if not isinstance(poetry, dict) or not isinstance(poetry.get("name", ""), str):
        raise UvRejected("pyproject_malformed")
    aliases = frozenset(_table({poetry["name"]: None} if "name" in poetry else {}))  # uv reads this one as a project's name too
    legacy = tool.get("dev-dependencies")
    if legacy is not None:  # uv's older spelling of the `dev` group
        groups["dev"] = (*groups.get("dev", ()), *_requirements(legacy))
    workspace = tool.get("workspace", {})
    if not isinstance(workspace, dict):
        raise UvRejected("pyproject_malformed")
    members, excluded = workspace.get("members", []), workspace.get("exclude", [])
    if any(not isinstance(folders, list) or not all(isinstance(folder, str) for folder in folders) for folders in (members, excluded)):
        raise UvRejected("pyproject_malformed")
    late = project.get("dynamic", [])
    if not isinstance(late, list) or not all(isinstance(key, str) for key in late) or not (unnamed or ("version" in late) != bool(version)):
        raise UvRejected("pyproject_malformed")  # a version is here or with the build backend: one of them, never both
    dynamic = unnamed or any(key in late for key in ("dependencies", "optional-dependencies"))
    dynamic = dynamic or (shaped and "poetry" in tables and "dependencies" not in project)  # uv then asks the build backend for them
    addresses, indexes, plain = _indexes(tool)
    source_entries = _table(tool.get("sources", {}))
    named = {key: _source_reference(entry, addresses, folder) for key, entry in source_entries.items()}
    unresolved_indexes = {
        key: index
        for key, entry in source_entries.items()
        if named[key] == _CONDITIONAL
        and isinstance(entry, dict)
        and entry.keys() == {"index"}
        and isinstance(index := entry["index"], str)
        and _INDEX_NAME.fullmatch(index)
        and index not in addresses
    }
    dependencies = _requirements(project.get("dependencies", []))
    constraints = {word: _requirements(tool.get(key, [])) for key, word in _CONSTRAINTS.items()}
    if [item.name for item in constraints["excludes"]] != tool.get("exclude-dependencies", []):  # uv takes bare names there
        raise UvRejected("pyproject_malformed")
    settings = {word: tool[word] for word in _SETTINGS if tool.get(word) not in (None, [])}
    if settings.get("exclude-newer-package") == {}:  # the one setting uv reads as a table, so an empty one says nothing
        del settings["exclude-newer-package"]
    other = tool.keys() - _TOOL_COMPARED - _TOOL_WITHOUT_EFFECT - {"dependency-groups"}
    known = shaped and plain and not other and not workspace.keys() - {"members", "exclude"} and _typed(tool) and _ordinary(document)
    # shortcut: uv reads these in every project file and stops at some values that `packaging` takes, and only the workspace root's
    # are compared. So in any other file only the plainest limits pass; read more of them when such a project needs a lookup.
    texts = (*(legacy or []), *(text for key in _CONSTRAINTS for text in tool.get(key, [])))
    loose = any(_PLAIN.fullmatch(text) is None for text in texts) or not settings.keys().isdisjoint(
        ("conflicts", "environments", "required-environments")
    )
    unread = ["resolution_settings"] if not known or tool.get("managed") is False else []
    if not all(map(_is_pattern, (*members, *excluded))):
        unread.append("workspace_members")
    if _CONDITIONAL in named.values():  # said by the file that holds it: a member's own source may hide the root's (fifth review, 1)
        unread.append("conditional_sources")
    if tool.get("dependency-groups"):  # a group's own Python range, which uv adds to each of its requirements
        unread.append("group_python")
    return UvProject(
        name,
        requires_python,
        dependencies,
        optional,
        groups,
        tuple(members),
        named,
        constraints,
        tuple(excluded),
        dynamic,
        version,
        settings,
        indexes,
        tuple(unread),
        configured,
        {name: _index_reference(url) for name, url in addresses.items()},
        tool["package"] if isinstance(tool.get("package"), bool) else True if "build-system" in document else None,
        "workspace" in tool,
        frozenset(item for item in named.items() if item[0] != name),
        loose,
        aliases,
        not unread and not tool.keys() - {"package"} and "poetry" not in tables and _is_bare(document),
        unresolved_indexes,
    )


def _is_bare(document: Mapping[str, Any]) -> bool:
    """Whether what uv reads outside `[tool]` is there in its plainest spelling: `packaging` takes many that uv refuses. The
    two agree on a name, which every `[project]` has."""
    project = document.get("project", {})
    return (
        not document.keys() - {"project", "tool"}
        and not project.keys() - _BARE_KEYS
        and re.fullmatch(_BARE_VERSION, project.get("version", "")) is not None
        and ("requires-python" not in project or re.fullmatch(_BARE_LIMITS, project["requires-python"]) is not None)
        and all(map(_BARE_REQUIREMENT.fullmatch, project.get("dependencies", [])))
    )


def _ordinary(value: object, depth: int = 0) -> bool:
    """Whether uv's TOML reader takes it too: Python's also holds longer numbers and deeper tables."""
    if isinstance(value, dict | list):
        return depth < 32 and all(_ordinary(item, depth + 1) for item in (value.values() if isinstance(value, dict) else value))
    return -(2**63) <= value < 2**63 if isinstance(value, int) else not isinstance(value, float) or math.isfinite(value)


def _is_pattern(text: str) -> bool:
    """Whether it is a folder pattern uv 0.11.29 reads. One with a `[` may be, and is said."""
    return text.strip("/") != "" and "[" not in text and all("**" not in part or part == "**" for part in text.split("/"))


def _typed(tool: Mapping[str, Any]) -> bool:
    """Whether what uv 0.11.29 reads in every project file, and this reader does not compare there, is a value it accepts: at any
    other one uv stops (Codex CP1 seventh review, 4)."""
    chosen = tool.get("default-groups", [])
    limits = [tool.get(key, []) for key in ("environments", "required-environments")]
    try:
        for marker in (item for limit in limits for item in ([limit] if isinstance(limit, str) else limit)):
            Marker(marker)
        for group in [] if chosen == "all" else chosen:
            canonicalize_name(group, validate=True)
    except InvalidMarker, InvalidName, TypeError:
        return False
    listed = all(isinstance(value, (list, str)) for value in (chosen, *limits)) and (not isinstance(chosen, str) or chosen == "all")
    flags = all(isinstance(tool.get(key, False), bool) for key in ("package", "managed"))
    return listed and flags and isinstance(tool.get("dependency-groups", {}), dict)


def _indexes(tool: Mapping[str, Any]) -> tuple[dict[str, str], frozenset[str], bool]:
    """Each named index's address, where a plain name is looked for, and whether this reader knows every form used: PyPI is
    asked unless another default replaces it, and an explicit index answers only for the names its sources give it (Codex CP1
    third review, answer 2, and fourth review, 1)."""
    raw, extra = tool.get("index", []), tool.get("extra-index-url", [])
    raw, extra = (raw if isinstance(raw, list) else [None]), (extra if isinstance(extra, list) else [None])
    entries = [item for item in raw if isinstance(item, dict) and isinstance(item.get("url"), str)]
    addresses = {str(item["name"]): item["url"] for item in entries if "name" in item}
    defaults = [item for item in entries if item.get("default") is True]
    asked = [*([tool["index-url"]] if "index-url" in tool else []), *extra, *(i["url"] for i in entries if i.get("explicit") is not True)]
    replaced = "index-url" in tool or defaults
    known = len(entries) == len(raw) and all(isinstance(url, str) for url in asked)
    known = known and len(addresses) == sum("name" in item for item in entries)  # uv refuses a name given twice
    known = known and all(map(_known_index, entries))
    # uv's order among several defaults is not read, and neither is a default that answers for no plain name
    known = known and len(defaults) + ("index-url" in tool) < 2 and all(item.get("explicit") is not True for item in defaults)
    urls = [] if tool.get("no-index") is True else [*(url for url in asked if isinstance(url, str)), *([] if replaced else [PUBLIC_PYPI])]
    return addresses, frozenset(map(_index_reference, urls)), known


def _is_address(text: str, schemes: Iterable[str] = _WEB_SCHEMES) -> bool:
    """Whether it is an ordinary address, in a form that real uv 0.11.29 reads: uv stops at one it cannot read, so any other form
    is said (Codex CP1 ninth review, 2 and 3)."""
    found = re.fullmatch(rf"([a-z+]+)://{_AUTHORITY}(?:[/?#](?!.*:.*@).*)?", text, re.DOTALL)  # uv takes `:...@` for misplaced userinfo
    if found is None or found[1] not in schemes:
        return re.fullmatch(r"file://(localhost)?/.*|[A-Za-z]:(\\|/(?!/)).*", text, re.DOTALL) is not None
    scheme, literal, host, port = found.groups()
    web = "http" in scheme  # any other host is only a name, such as an alias in the user's SSH settings (Codex CP1 tenth review, 2)
    try:
        if literal is not None:
            IPv6Address(literal)
        elif web and _NUMBER.fullmatch(host.removesuffix(".").rpartition(".")[2]):  # a host that ends in a number is an address, or nothing
            IPv4Address(host.removesuffix("."))
        elif web and not all(letter.isascii() or letter.isalpha() for letter in host + host.encode("idna").decode("idna")):
            return False  # such as a joiner, which Python passes over and uv does not
    except ValueError:
        return False
    return int(port or 0) < 2**16


def _known_index(item: Mapping[str, Any]) -> bool:
    name, publish = item.get("name"), item.get("publish-url", "file:///")
    return (
        item.keys() <= _INDEX_KEYS
        and item["url"] != ""
        and (_ADDRESS.match(item["url"]) is None or _is_address(item["url"]))  # else it is a folder
        and (item.get("explicit") is not True if name is None else isinstance(name, str) and _INDEX_NAME.fullmatch(name) is not None)
        and all(isinstance(item.get(key, False), bool) for key in ("explicit", "default"))
        and item.get("format", "simple") == "simple"
        and item.get("authenticate", "auto") in ("auto", "always", "never")
        and isinstance(publish, str)
        and _is_address(publish)
    )


def _source_reference(entry: object, addresses: Mapping[str, str], base: str) -> str:
    # shortcut: uv writes one requirement per condition, and one for the rest; they are not compared but reported as
    # unchecked. Expand them when a project with conditional sources needs a verdict.
    if not isinstance(entry, dict) or not any(key in entry and entry.keys() - {key} <= beside for key, beside in _SOURCE_KEYS.items()):
        return _CONDITIONAL  # a condition, or a form that is not read, such as an archive inside a Git repository
    if not all(isinstance(value, bool if key in _FLAGS else str) for key, value in entry.items()):
        return _CONDITIONAL  # uv refuses this one, and the next
    if (
        not _is_address(entry.get("git", "file:///"), _GIT_SCHEMES)
        or not _is_address(entry.get("url", "file:///"))
        or len(entry.keys() & {"rev", "tag", "branch"}) > 1
        or (entry.get("editable") is True and entry.get("package") is False)
    ):
        return _CONDITIONAL
    if entry.get("workspace") is True:
        return _WORKSPACE if entry.get("editable") is not False else _CONDITIONAL  # uv locks such a member as another kind
    text = {key: value for key, value in entry.items() if isinstance(value, str)}
    folder = text.get("subdirectory", "")
    if "git" in text:
        revision = next((f"{key}={text[key]}" for key in ("rev", "tag", "branch") if key in text), "")
        return _git_reference(text["git"].removeprefix("git+"), revision, folder)  # uv locks it without
    if "url" in text:
        return f"url {text['url']} {folder}"
    if "path" in text:
        if "\\" in text["path"] and not _WINDOWS:  # a letter of the folder's name there
            return _CONDITIONAL
        kind = "editable" if entry.get("editable") is True else {None: "unsaid", True: "directory", False: "virtual"}[entry.get("package")]
        return _local_reference(kind, posixpath.join(base, text["path"].replace("\\", "/")))
    return _index_reference(addresses[text["index"]]) if text.get("index") in addresses else _CONDITIONAL


def _index_reference(url: str) -> str:
    """As uv compares it: every character counts, a last slash too, but never the userinfo, which the lock does not hold."""
    return "index " + re.sub(r"^([^/]*//)[^/@?#]*@", r"\1", url)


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
    dependencies: tuple[LockEdge, ...]
    optional: Mapping[str, tuple[LockEdge, ...]]
    groups: Mapping[str, tuple[LockEdge, ...]]
    requires_dist: tuple[tuple[str, ...], ...] | None
    requires_dev: Mapping[str, tuple[tuple[str, ...], ...]] | None
    extras: tuple[str, ...] = ()  # those it offers, an empty one included

    @property
    def public(self) -> bool:
        return self.source == "pypi"

    @property
    def indexed(self) -> bool:
        return self.source == "pypi" or self.source.startswith("registry:")

    @property
    def key(self) -> tuple[str, str | None, str]:
        return self.name, self.version, self.source_key

    @property
    def at_root(self) -> bool:
        return self.source == "workspace" and self.source_key.partition("=")[2] == "."

    @property
    def label(self) -> str:
        return f"{self.name}=={self.version}" if self.version else f"{self.name} (dynamic)"


@dataclass(frozen=True)
class UvLock:
    requires_python: SpecifierSet | None
    members: tuple[str, ...]
    packages: tuple[LockPackage, ...]
    constraints: Mapping[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict)  # by the manifest's word
    settings: Mapping[str, object] = field(default_factory=dict)  # by the project's word
    root_groups: Mapping[str, tuple[tuple[str, ...], ...]] = field(default_factory=dict)  # of a root that is no project
    unread: tuple[str, ...] = ()  # why this lock cannot be compared in full

    @cached_property
    def rows(self) -> Mapping[str, Mapping[tuple[str | None, str], LockPackage]]:
        rows: dict[str, dict[tuple[str | None, str], LockPackage]] = {}
        for package in self.packages:
            rows.setdefault(package.name, {})[package.version, package.source_key] = package
        return rows

    @cached_property
    def inside(self) -> frozenset[str]:
        """The workspace's projects: a lock names its members only when there are others than the root."""
        return frozenset({*self.members, *(package.name for package in self.packages if package.at_root)})

    def package(self, edge: LockEdge) -> LockPackage:
        """The one package an edge names, as uv 0.11.29 reads it: what the edge leaves out is the name's only row's."""
        rows = self.rows.get(edge.name, {})
        version, source = next(iter(rows)) if len(rows) == 1 else (None, None)
        found = rows.get((edge.version or version, edge.source or source or ""))
        if found is None:
            raise UvRejected("lock_malformed")
        return found


def _source(raw: object) -> tuple[str, str]:
    if isinstance(raw, dict) and raw.keys() == {"url", "subdirectory"} and all(isinstance(value, str) for value in raw.values()):
        return "url", f"url={raw['url']}#subdirectory={raw['subdirectory']}"
    if not isinstance(raw, dict) or len(raw) != 1:
        raise UvRejected("lock_malformed")
    kind, value = next(iter(raw.items()))
    if not isinstance(value, str) or kind not in _LOCAL_SOURCES | _OTHER_SOURCES:
        raise UvRejected("lock_malformed")
    if kind == "git" and _COMMIT.fullmatch(value) is None:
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


def _list(value: object) -> list[Any]:
    if not isinstance(value, list):
        raise UvRejected("lock_malformed")
    return value


def _names(values: object) -> tuple[str, ...]:
    if values is None:
        return ()
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise UvRejected("lock_malformed")
    return tuple(sorted({str(canonicalize_name(value, validate=True)) for value in values}))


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
        if version is not None and not (isinstance(version, str) and version):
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


def _specifier(specifiers: SpecifierSet) -> str:
    """The version range as uv writes it: each version in its normal form (``>=v1.0-rc1`` is ``>=1.0rc1``)."""
    found = set()
    for item in specifiers:
        release, star = item.version.removesuffix(".*"), ".*" if item.version.endswith(".*") else ""
        found.add(f"{item.operator}{item.version if item.operator == '===' else str(Version(release)) + star}")
    return ",".join(sorted(found))


def _requirement_key(item: object) -> tuple[str, ...]:
    """A comparable requirement: name, extras, specifier, the marker without its ``extra`` clause, that extra, and the
    direct reference uv locked it from ("" for a plain index name)."""
    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
        raise UvRejected("lock_malformed")
    try:
        specifier = _specifier(_specifiers(item.get("specifier", "")))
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
    kind = next((kind for kind in _LOCAL_REFERENCES if isinstance(item.get(kind), str)), None)
    if kind is not None:
        return _local_reference("directory" if kind == "path" else kind, item[kind])  # `path` is an archive
    return _index_reference(str(item["index"])) if "index" in item else ""


def _declared_reference(url: str | None) -> str:
    """The same spelling for a requirement's own ``name @ url``."""
    if not url:
        return ""
    plain, folder = url.partition("#")[0], _parameter(_SUBDIRECTORY, url)
    if plain.startswith("git+"):
        scheme, _, rest = plain.removeprefix("git+").partition("://")
        host, slash, path = rest.partition("/")
        base, at, revision = path.rpartition("@")  # as uv splits it: the last `@` of the path, so a revision may hold a `/`
        return _git_reference(f"{scheme}://{host}{slash}{base if at else path}", f"rev={unquote(revision)}" if at else "", folder)
    if not plain.startswith("file:"):
        return f"url {plain} {folder}"
    path = unquote(plain).removeprefix("file:").removeprefix("//").removeprefix("localhost")
    return _local_reference("directory", path[1:] if re.match(r"/[A-Za-z]:", path) else path)


def _parameter(pattern: re.Pattern[str], url: str) -> str:
    found = pattern.search(url)
    return unquote(found.group(1)) if found else ""


def _git_reference(base: str, revision: str, folder: str) -> str:
    return f"git {base} {revision} {folder}"


def _local_reference(kind: str, path: str) -> str:
    """As uv 0.11.29 locks it: from the lock's folder, or in full when it is declared in full. Another folder of the same name
    is another package, whose requirements the lock does not hold."""
    return f"local {kind} {posixpath.normpath(path)}"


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


def _group_keys(raw: object) -> dict[str, tuple[tuple[str, ...], ...]]:
    if not isinstance(raw, dict):
        raise UvRejected("lock_malformed")
    return {_canon(name): _requirement_keys(values) for name, values in raw.items()}


def _metadata(
    raw: object,
    named: bool,
) -> tuple[tuple[tuple[str, ...], ...] | None, dict[str, tuple[tuple[str, ...], ...]] | None, tuple[str, ...]]:
    if raw is None:
        return None, None, ()
    if not isinstance(raw, dict):
        raise UvRejected("lock_malformed")
    dist = _requirement_keys(raw["requires-dist"]) if "requires-dist" in raw else None
    extras = {*_names(raw.get("provides-extras")), *(key[4] for key in dist or () if key[4] and not named)}
    return dist, _group_keys(raw["requires-dev"]) if "requires-dev" in raw else None, tuple(sorted(extras))


def _unread_source(raw: object) -> str | None:
    """Why a package's own source cannot be compared: an archive at a path or an address may hold other requirements than it
    did, and so may another archive of one Git repository (Codex CP1 fourth review, 4, and fifth, 3)."""
    kind, value = next(iter(raw.items())) if isinstance(raw, dict) else ("", "")
    if kind in ("path", "url", "subdirectory"):
        return "archive_sources"
    words = {item.partition("=")[0] for item in value.partition("#")[0].partition("?")[2].split("&")} if kind == "git" else set()
    return "archive_sources" if "path" in words else "lock_forms" if words - {"", "rev", "tag", "branch", "subdirectory"} else None


def _check_files(package: Mapping[str, Any], version: str | None) -> None:
    """uv 0.11.29 reads no lock where a package's wheels are another version's, as a merge can leave them."""
    if not isinstance(package.get("sdist", {}), dict):
        raise UvRejected("lock_malformed")
    for wheel in _list(package.get("wheels", [])):
        place = next((wheel[key] for key in ("url", "path", "filename") if key in wheel), None) if isinstance(wheel, dict) else None
        if isinstance(place, str) and "url" in wheel:
            place = unquote(re.split("[?#]", place)[0])
        name = place.rpartition("/")[2].split("-") if isinstance(place, str) else []
        if len(name) < 5 or not name[-1].endswith(".whl"):
            raise UvRejected("lock_malformed")
        if version is not None and name[1] != version:
            built = Version(name[1])
            if Version(version) not in (built, Version(built.public)):
                raise UvRejected("lock_malformed")


def _unread_lock(document: Mapping[str, Any], tables: Mapping[str, Mapping[str, Any]], packages: list[Any]) -> tuple[str, ...]:
    """Why a lock cannot be compared in full: an archive, or a key or a revision this reader does not know."""
    known = {"": {*_LOCK_KEYS}, "manifest": {"members", "dependency-groups", *_CONSTRAINTS.values()}, "options": set[str]()}
    for table, key, _ in _SETTINGS.values():
        known[table] = {*known[table], key}
    found = [_unread_source(package["source"]) for package in packages]
    revision = document.get("revision", 0)
    other = (
        type(revision) is not int or revision not in _LOCK_REVISIONS or any(tables[table].keys() - keys for table, keys in known.items())
    )
    other = other or any(package.keys() - _PACKAGE_KEYS for package in packages)
    other = other or any(package.get("metadata", {}).keys() - {"requires-dist", "requires-dev", "provides-extras"} for package in packages)
    return tuple(dict.fromkeys([reason for reason in found if reason is not None] + ["lock_forms"] * other))


def parse_uv_lock(data: bytes) -> UvLock:
    try:
        return _parse_uv_lock(data)
    except RecursionError as error:  # a marker nested past packaging's recursive parser (Fable CP1 minor 2)
        raise UvRejected("lock_malformed") from error


def _parse_uv_lock(data: bytes) -> UvLock:
    document = _toml(data, MAX_LOCK_BYTES, "lock")
    if type(document.get("version")) is not int or document["version"] != 1:
        raise UvRejected("unsupported_lock_version")
    raw_packages = document.get("package", [])
    if not isinstance(raw_packages, list):
        raise UvRejected("lock_malformed")
    if len(raw_packages) > MAX_PACKAGES:
        raise UvRejected("lock_too_large")
    try:
        requires_python = _specifiers(document["requires-python"]) if "requires-python" in document else None
        manifest = document.get("manifest", {})
        if not isinstance(manifest, dict):
            raise UvRejected("lock_malformed")
        members = _names(manifest.get("members"))
        excludes = [{"name": name} for name in _names(manifest.get("excludes"))]  # the one list that holds bare names
        constraints = {word: _requirement_keys({**manifest, "excludes": excludes}.get(word, [])) for word in _CONSTRAINTS.values()}
        tables = {"": document, "manifest": manifest, "options": document.get("options", {})}
        if not isinstance(tables["options"], dict):
            raise UvRejected("lock_malformed")
        root_groups = _group_keys(manifest.get("dependency-groups", {}))
        settings = {word: tables[table][key] for word, (table, key, _) in _SETTINGS.items() if key in tables[table]}
        if not all(_marker(marker) for marker in _list(document.get("resolution-markers", []))):
            raise UvRejected("lock_malformed")
        named = document.get("revision", 0) != 0  # from the first revision on, uv names a project's extras on their own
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
            if not all(_marker(marker) for marker in _list(raw.get("resolution-markers", []))):  # each edge repeats the choice
                raise UvRejected("lock_malformed")
            _check_files(raw, version)
            dependencies = _edges(raw.get("dependencies"))
            optional = _edge_table(raw.get("optional-dependencies"))
            groups = _edge_table(raw.get("dev-dependencies"))
            edges += len(dependencies) + sum(map(len, optional.values())) + sum(map(len, groups.values()))
            if edges > MAX_EDGES:
                raise UvRejected("lock_too_large")
            requires_dist, requires_dev, extras = _metadata(raw.get("metadata"), named)
            packages.append(
                LockPackage(
                    str(canonicalize_name(raw["name"], validate=True)),
                    version,
                    source,
                    key,
                    dependencies,
                    optional,
                    groups,
                    requires_dist,
                    requires_dev,
                    extras,
                )
            )
    except (InvalidName, InvalidVersion, InvalidSpecifier) as error:
        raise UvRejected("lock_malformed") from error
    unread = _unread_lock(document, tables, raw_packages)
    lock = UvLock(requires_python, members, tuple(packages), constraints, settings, root_groups, unread)
    if sum(map(len, lock.rows.values())) != len(packages):
        raise UvRejected("lock_malformed")
    # shortcut: an edge twice whose markers mean the same in two spellings is not seen; uv always writes one spelling
    for package in packages:  # every edge, followed or not: uv reads no lock with one that names no package (seventh review, 5)
        for edges_ in (package.dependencies, *package.optional.values(), *package.groups.values()):
            if len({(id(lock.package(edge)), edge.extras, str(edge.marker)) for edge in edges_}) != len(edges_):
                raise UvRejected("lock_malformed")  # and none that holds one twice (eighth review, 2)
    return lock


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
    stale: tuple[str, ...]  # where a project file and the lock disagree
    requires_python: str | None  # the project's own declaration
    target: str
    selection: str = ""
    direct: frozenset[tuple[str, str | None, str]] = field(default_factory=frozenset)  # the packages the project itself asks for
    notes: tuple[str, ...] = ()  # coverage notes that hide no edge, e.g. a package from an unsupported source
    forks: tuple[str, ...] = ()  # reached names the lock holds at several versions, for different targets
    unchecked: tuple[str, ...] = ()  # what the project files say that cannot be compared with the lock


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


_Projects = tuple[tuple[LockPackage, UvProject], ...]


def _ranges(projects: _Projects, lock: UvLock) -> list[SpecifierSet]:
    """The Python ranges the workspace's members declare."""
    members = (project for package, project in projects if package.name in (lock.members or lock.inside))
    return [project.requires_python for project in members if project.requires_python is not None]


def _same_groups(
    groups: Mapping[str, tuple[Requirement, ...]], locked: Mapping[str, tuple[tuple[str, ...], ...]], project: UvProject, lock: UvLock
) -> bool:
    if "group_python" in project.unread:  # the lock's markers hold the range too, so they are unchecked, not changed
        return True
    dev = {name: [_declared_key(item, "", project.sources) for item in values] for name, values in groups.items()}
    return set(dev) == set(locked) and all(
        _same(*_comparable(dev[name], locked[name], project, lock), lock.requires_python) for name in dev
    )


def _stale(projects: _Projects, lock: UvLock, root: UvProject, read: Mapping[str, UvProject]) -> tuple[str, ...]:
    """Where the project files and the lock disagree. A lock answers for its whole workspace, and uv records the requirements of
    every local package in it, so each one read counts; constraints and settings are the workspace root's. ``read``: the project
    in each folder that was read, one the lock has no package for included."""
    root, projects = _settled(root, read), tuple((package, _settled(project, read)) for package, project in projects)
    reasons = []
    python = lock.requires_python
    if not _same_python(_ranges(projects, lock), python):
        reasons.append("requires_python_changed")
    for word in _CONSTRAINTS.values():
        sources = root.sources if word != "excludes" else {}  # an excluded name is only a name
        declared = [_declared_key(requirement, "", sources) for requirement in root.constraints.get(word, ())]
        if not _same(*_comparable(declared, lock.constraints.get(word, ()), root, lock), python):
            reasons.append("constraints_changed")
    # a root with no `[project]` is no package, so uv keeps its groups with the workspace (Codex CP1 fourth review, 2)
    if not _same_groups({} if root.name else {name: items for name, items in root.groups.items() if items}, lock.root_groups, root, lock):
        reasons.append("requires_dev_changed")
    for word, value in root.settings.items():  # uv's own default, written out, is a choice too (Codex CP1 third review 4)
        usual = _SETTINGS[word][2]
        locked_as = lock.settings.get(word, usual)
        if locked_as is None or usual is not None and locked_as != value:
            reasons.append("settings_changed")
    named = root.others.union(*(project.others for _, project in projects))
    for package, project in projects:
        if _kind_changed(package, project, lock, named):
            reasons.append("members_changed")
        # a version left to the build backend now is not the one the lock holds (Codex CP1 fourth review, 6)
        if project.name and (project.name != package.name or project.version != (package.version or "")):
            reasons.append("members_changed")
        dist = [_declared_key(item, "", project.sources) for item in project.dependencies]
        dist += [_declared_key(item, extra, project.sources) for extra, values in project.optional.items() for item in values]
        # uv omits the metadata of a project with no dependencies
        same = project.extras == package.extras and _same(*_comparable(dist, package.requires_dist or (), project, lock), python)
        if not project.dynamic and not same:
            reasons.append("requires_dist_changed")
        if not _same_groups(project.groups, package.requires_dev or {}, project, lock):
            reasons.append("requires_dev_changed")
    return tuple(dict.fromkeys(reasons))


def open_paths(root: UvProject, projects: Iterable[UvProject]) -> set[str]:
    """The folders, from the lock's, of the path sources in use that leave their kind to the project file there: those of every
    requirement, and of the root's limits. The lock has no package for one that nothing requires, or whose marker no admitted Python
    meets, and uv compares its kind all the same (Codex CP1 tenth review, 1)."""
    asked = {root.sources.get(_canon(item.name), "") for word, items in root.constraints.items() if word != "excludes" for item in items}
    for project in (root, *projects):
        wanted = (project.dependencies, *project.optional.values(), *project.groups.values())
        asked |= {project.sources.get(_canon(item.name), "") for items in wanted for item in items}
    return {source.removeprefix(_UNSAID) for source in asked if source.startswith(_UNSAID)}


def _settled(project: UvProject, read: Mapping[str, UvProject]) -> UvProject:
    """The project with every path source that leaves the kind open given the one its target's own file says. ``read``: the
    project in each folder that was read; the kind of any other stays open."""
    asked = {name: source.removeprefix(_UNSAID) for name, source in project.sources.items() if source.startswith(_UNSAID)}
    known = {
        name: _local_reference("virtual" if read[path].installed is False else "directory", path)
        for name, path in asked.items()
        if path in read
    }
    return replace(project, sources={**project.sources, **known})


def _kind_changed(package: LockPackage, project: UvProject, lock: UvLock, sources: frozenset[tuple[str, str]]) -> bool:
    """Whether uv 0.11.29 would lock this local package as another kind now: `virtual` when it is not installed, else `editable`.
    A member that does not say is installed once another project's source names it; a conditional source, `editable = false`
    among them, is said as unchecked."""
    if package.name not in lock.inside:  # a path dependency: the source that asks for it is compared
        return False
    if project.installed is not False and (project.name, _CONDITIONAL) in sources:
        return False
    installed = (project.name, _WORKSPACE) in sources if project.installed is None else project.installed
    return package.source_key.partition("=")[0] != ("editable" if installed else "virtual")


def _unchecked(projects: _Projects, lock: UvLock, root: UvProject, read: Mapping[str, UvProject]) -> tuple[str, ...]:
    found = [*lock.unread]
    # shortcut: a date, a marker, a conflict or metadata (a setting with no default here) is never compared, however it is
    # spelled, and what it limits the lock to is not read, so a project that sets one gets no public lookup; read it when such a
    # project needs one. A setting the project does not hold may come from the user's own settings or the command line, and so
    # may an index the project does not ask for a package the lock took from it.
    taken = {(package.name, _index_reference(package.source_key.partition("=")[2])) for package in lock.packages if package.indexed}
    named = {item for _, project in (*projects, (None, root)) for item in project.sources.items()}
    moved = any(index not in root.indexes for _, index in taken - named)
    if moved or any(_SETTINGS[word][2] is None or root.settings.get(word) != value for word, value in lock.settings.items()):
        found.append("resolution_settings")
    if not _ranges(projects, lock):  # uv takes the range from the interpreter it finds (Codex CP1 fourth review, 3)
        found.append("interpreter_python")
    found += root.unread
    for package, project in projects:
        found += project.unread
        # the one setting uv reads in every member (Fable on these fixes, 1), and those that nothing compares there
        if "conflicts" in project.settings or (project.loose and not package.at_root):
            found.append("resolution_settings")
        # outside the workspace uv takes a folder whose file it cannot read for a package (Codex on the checkpoint 2 follow-ups)
        if project.installed is False and not (project.bare or package.at_root or package.name in lock.members):
            found.append("resolution_settings")
        if project.dynamic:
            found.append("dynamic_requirements")
    if any(name in lock.members and source.startswith("local ") for name, source in named):  # uv wants `workspace = true` there
        found.append("workspace_members")
    if open_paths(root, (project for _, project in projects)) - read.keys():  # a file uv reads and this did not
        found.append("outside_packages")
    return tuple(dict.fromkeys(found))


def _same_python(stated: list[SpecifierSet], locked: SpecifierSet | None) -> bool:
    """uv locks the versions every member admits; a workspace that declares none is not compared."""
    if not stated or locked is None:
        return not stated
    versions = _versions(map(str, (*stated, locked)))
    return all(
        all(item.contains(version, prereleases=True) for item in stated) == locked.contains(version, prereleases=True)
        for version in versions
    )


def _comparable(
    declared: list[tuple[str, ...]], locked: Iterable[tuple[str, ...]], project: UvProject, lock: UvLock
) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    """Both sides without the conditional sources' names, and with a local reference read as the source that asks for it: a
    member's, or one whose target was not read, so that only its folder counts."""
    ours, theirs = ([key for key in side if project.sources.get(key[0]) != _CONDITIONAL] for side in (declared, locked))
    members = {name for name, source in project.sources.items() if source == _WORKSPACE} & lock.inside  # uv takes no other from it
    unsaid = {name for name, source in project.sources.items() if source.startswith(_UNSAID)}
    theirs = [(*key[:5], re.sub("^local (directory|virtual) ", _UNSAID, key[5])) if key[0] in unsaid else key for key in theirs]
    return ours, [(*key[:5], _WORKSPACE) if key[0] in members and key[5].startswith("local ") else key for key in theirs]


def _same(declared: Iterable[tuple[str, ...]], locked: Iterable[tuple[str, ...]], python: SpecifierSet | None) -> bool:
    """The same requirements, where a marker counts by what it decides, not how it is spelled (Fable CP1 minor 3): uv
    rewrites ``python_version`` forms and simplifies markers against requires-python when it writes the lock."""
    left, right = Counter(declared), Counter(locked)
    left, right = left - right, right - left  # only the requirements that are spelled differently need deciding
    admitted = str(python) if python is not None else ""
    for identity in {(*key[:3], *key[4:]) for key in (*left, *right)}:
        sides = [[key[3] for key in side.elements() if (*key[:3], *key[4:]) == identity] for side in (left, right)]
        samples = _samples(admitted, (*sides[0], *sides[1]))
        if math.prod(map(len, samples)) > _MAX_TARGETS:
            return False  # too many to compare: stale, the safe side
        one, other = (Counter(_decisions(marker, admitted, samples) for marker in side) for side in sides)
        if one != other:
            return False
    return True


_MAX_TARGETS = 12_000
# Every value an equality names is sampled, and one no marker names for all the rest: all an equality can tell apart.
_NAMED = {"sys_platform": ("linux", "win32", "darwin"), "platform_machine": (), "implementation_name": ("cpython", "pypy")}
# A target's platform and implementation decide these, so only the values they can take are read.
_TIED = {
    "os_name": ("posix", "nt"), "platform_system": ("Linux", "Windows", "Darwin"), "platform_python_implementation": ("CPython", "PyPy"),
}  # fmt: skip
_Samples = tuple[tuple[str, ...], ...]  # versions, platforms, machines and implementations
_OPERATOR = r"(==|!=|<=|>=|<|>|~=|===|not in|in)"
_CLAUSE = re.compile(rf"""(\w+) {_OPERATOR} (['"])(.*?)\3|(['"])(.*?)\5 {_OPERATOR} (\w+)""")
_RELEASE = re.compile(r"(\d{1,9})(?:\.(\d{1,9}))?(?:\.(\d{1,9}))?(?:\.\*)?")


def _versions(texts: Iterable[str]) -> tuple[str, ...]:
    """Python versions that tell apart any two markers built from these texts' release numbers: each number with the patch
    releases and the minor beside it, where alone a comparison can change (Codex CP1 major 3), and the usual minors."""
    found = {(2, 7, 0), (2, 7, 18), *((3, minor, patch) for minor in range(21) for patch in (0, 1))}
    for match in (match for text in texts for match in _RELEASE.finditer(text)):
        major, minor, patch = (int(part or 0) for part in match.groups())
        found |= {(major, minor, level) for level in (0, 1, patch, patch + 1, max(patch - 1, 0))}
        found |= {(major, minor + 1, 0), (major + 1, 0, 0)}
    return tuple(".".join(map(str, release)) for release in sorted(found))


def _clauses(marker: str) -> list[tuple[str, str, str]]:
    """Each (variable, operator, value) a marker compares, with the value's side not kept."""
    return [(name or other, way or back, value or text) for name, way, _, value, _, text, back, other in _CLAUSE.findall(marker)]


def _samples(admitted: str, markers: tuple[str, ...]) -> _Samples:
    """What to compare these markers on: their Python versions, and every platform, machine and implementation they name."""
    named: dict[str, set[str]] = {name: set(usual) for name, usual in _NAMED.items()}
    for name, _, value in (clause for marker in markers for clause in _clauses(marker)):
        if name in named:
            named[name].add(value)
    rest = "other"
    while any(rest in values for values in named.values()):  # `== 'other'` would hold for every unnamed value (Codex CP1 third review 6)
        rest += "_"
    return _versions((admitted, *markers)), *(tuple(sorted(values | {rest})) for values in named.values())


@lru_cache(maxsize=16)  # each holds thousands of environments, and the server is long-lived
def _grid(samples: _Samples) -> tuple[Environment, ...]:
    """The targets to compare markers on: every combination of the samples."""
    versions, platforms, machines, implementations = samples
    return tuple(
        target_environment(python=version, platform=platform, machine=machine, implementation=implementation)
        for version in versions
        for platform in platforms
        for machine in machines
        for implementation in implementations
    )


def _provable(marker: str) -> bool:
    """Whether the grid settles this marker: Python versions compared in any order, and everything else by equality (Codex CP1
    re-review, 5: `platform_machine in "x86_64"` also holds for `x86`). No target decides any other variable."""

    def settled(name: str, operator: str, value: str) -> bool:
        if name in ("python_version", "python_full_version"):
            return operator not in ("in", "not in", "===") and _RELEASE.fullmatch(value) is not None
        return operator in ("==", "!=") and (name in _NAMED or value in _TIED.get(name, ()))

    return all(settled(*clause) for clause in _clauses(marker))


@lru_cache(maxsize=256)
def _decisions(marker: str, python: str, samples: _Samples) -> tuple[bool, ...] | str:
    """What a marker decides on every grid target the lock's requires-python admits; the text itself when the grid cannot
    settle it (so it matches only an identical marker, and any other spelling reads as stale)."""
    if not marker:
        return ()
    if not _provable(marker):
        return marker
    allowed = SpecifierSet(python) if python else None
    try:
        parsed = Marker(marker)
        decided = tuple(
            parsed.evaluate({**target, "extra": ""})
            for target in _grid(samples)
            if allowed is None or allowed.contains(target["python_full_version"], prereleases=True)
        )
        return () if all(decided) else decided  # a marker that always holds is no marker
    except InvalidMarker, UndefinedComparison, UndefinedEnvironmentName:
        return marker


def _declared_key(requirement: Requirement, extra: str, sources: Mapping[str, str]) -> tuple[str, ...]:
    marker = str(requirement.marker) if requirement.marker is not None else ""
    source = sources.get(_canon(requirement.name)) or _declared_reference(requirement.url)
    return (
        _canon(requirement.name),
        ",".join(sorted(set(map(canonicalize_name, requirement.extras)))),
        _specifier(requirement.specifier) if not source or source.startswith("index ") else "",  # uv keeps a range for an index only
        marker,
        extra,
        source,
    )


def _may_be(package: LockPackage, specifier: str, reference: str) -> bool:
    """Whether a locked package can be what a requirement asks for, by its range and its source."""
    kind, _, value = package.source_key.partition("=")
    if reference and not reference.startswith("index "):
        plain, _, folder = value.partition("#subdirectory=")
        source = {"git": value.partition("#")[0]} if kind == "git" else {kind: plain, "subdirectory": folder}
        return not package.indexed and _locked_reference(source) == reference
    index = _index_reference(value)
    return package.indexed and reference in ("", index) and _specifiers(specifier).contains(package.version or "", prereleases=True)


def versions_for(lock: UvLock, target: Environment) -> dict[str, list[str]]:
    """The registry packages the lock surely puts in an environment of its projects on ``target``, with any of their extras and
    groups, each with every version it may put there: more than one where a marker cannot be decided, or where the lock does not say
    which package a workspace's own group takes, and what that would bring disagrees. One that may come from elsewhere than a
    registry is left out: its version does not say what it is."""
    supported = [_decide(_marker(text), target) for text in _list(lock.settings.get("environments", []))]
    python = lock.requires_python
    if supported and not any(supported) or python is not None and not python.contains(target["python_full_version"], prereleases=True):
        return {}
    projects = [package for package in lock.packages if package.source == "workspace" and package.name in lock.inside]
    asked = [key for keys in lock.root_groups.values() for key in keys]

    def reached(*, sure: bool) -> dict[str, list[str]]:
        def applies(marker: Marker | None) -> bool:
            decided = _decide(marker, target)
            return decided is True or decided is None and not sure

        found: dict[str, list[str]] = {}
        done: set[tuple[int, str]] = set()
        queue = [(package, extra) for package in projects for extra in ("", *package.optional)]
        grouped = [edge for package in projects for edges in package.groups.values() for edge in edges]
        for name, extras, specifier, marker, _extra, reference in asked:
            if applies(_marker(marker) if marker else None):
                named = [*lock.rows.get(name, {}).values()]
                rows = [package for package in named if _may_be(package, specifier, reference)]
                rows = rows if len(rows) == 1 else [] if sure else rows or named
                queue += [(package, extra) for package in rows for extra in ("", *filter(None, extras.split(",")))]
        while queue or grouped:
            edges: Iterable[LockEdge] = grouped
            if not grouped:
                package, extra = queue.pop()
                if (id(package), extra) in done:
                    continue
                done.add((id(package), extra))
                if not extra:
                    found.setdefault(package.name, []).append(package.version or "" if package.indexed else "")
                edges = package.optional.get(extra, ()) if extra else package.dependencies
            queue += [(lock.package(edge), extra) for edge in edges if applies(edge.marker) for extra in ("", *edge.extras)]
            grouped = []
        return found

    may = reached(sure=False)
    return {name: may[name] for name in reached(sure=True) if "" not in may[name]}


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
    workspace: _Projects = (),
    settled: UvProject | None = None,
    beside: Mapping[str, UvProject] | None = None,
) -> UvGraph:
    """Follow the lock from ``member`` for ``target`` (None: unknown) with the selected extras and groups. ``workspace`` holds
    the lock's other local packages whose project files were read: a change in one also makes the lock stale. ``settled`` is the
    workspace root's own file, whose settings the lock was made under; ``project`` when there is no other. ``beside`` holds the
    project files that were read for `open_paths`, by their folder from the lock's."""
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
            child = lock.package(edge)
            if package is root:
                direct.add(child.key)
            edges.append(UvEdge(package, child, context))
            if child.source != "workspace" and not child.indexed:
                notes.append(f"unsupported_source {child.source}: {child.label}; never looked up publicly")
            fresh = id(child) not in nodes
            nodes.setdefault(id(child), child)
            unseen = tuple(extra for extra in edge.extras if (id(child), extra) not in done)
            if fresh or unseen:
                queue.append((child, unseen))
    nodes.pop(id(root), None)
    projects, base = ((root, project), *workspace), settled or project
    # only a bare file that says its folder is no package settles it, and it has a name: uv takes one whose file it cannot read for a package, and what
    # builds a package may give it any name, which uv does not compare when nothing is built (the same review)
    read = {folder: item for folder, item in (beside or {}).items() if item.bare and item.installed is False}
    read |= {posixpath.normpath(package.source_key.partition("=")[2]): item for package, item in projects}
    selection = ", ".join([*(f"extra {extra}" for extra in extras), *(f"group {group}" for group in groups)])
    return UvGraph(
        root,
        tuple(sorted(nodes.values(), key=lambda node: (node.name, node.version or ""))),
        tuple(edges),
        tuple(dict.fromkeys(frontier)),
        _stale(projects, lock, base, read),
        str(project.requires_python) if project.requires_python is not None and root.name == project.name else None,
        "unknown" if target is None else f"python {target['python_full_version']} on {target['sys_platform']}",
        selection,
        frozenset(direct),
        tuple(dict.fromkeys(notes)),
        tuple(sorted({node.name for node in nodes.values() if len({version for version, _ in lock.rows[node.name]}) > 1})),
        _unchecked(projects, lock, base, read),
    )


# --- results --------------------------------------------------------------------------------------------------------


def uv_frontier(graph: UvGraph) -> tuple[str, ...]:
    """What the graph could not decide or follow, its coverage notes and its stale readings: every uv answer carries them."""
    stale = (f"lock stale: {reason}; answers follow the lock, not the project" for reason in graph.stale)
    unchecked = (f"lock not fully checked: {reason}; it may be out of date" for reason in graph.unchecked)
    return (*graph.frontier, *graph.notes, *stale, *unchecked)


def uv_status(graph: UvGraph) -> Literal["ok", "partial"]:
    return "partial" if graph.frontier or graph.stale or graph.unchecked else "ok"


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
    return OperationResult("inventory", uv_status(graph), tuple(rows), frontier=uv_frontier(graph), labels=(UV_LABEL,), coverage=coverage)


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
    status: Literal["ok", "partial"] = "ok" if rows and uv_status(graph) == "ok" else "partial"
    if not rows:
        rows.append(f"{target} is not reached for {graph.target} [basis: lock]")
    return OperationResult("why", status, tuple(rows), frontier=uv_frontier(graph), labels=(UV_LABEL,))


def uv_conflicts_result(graph: UvGraph) -> OperationResult:
    """uv.lock keeps only the chosen versions, so competing requests are unknown; forks are listed."""
    rows = ["resolver history unknown: uv.lock records only the chosen versions [basis: lock]"]
    rows += [f"fork {name}: several versions in the lock for different targets [basis: lock]" for name in graph.forks]
    return OperationResult("conflicts", "partial", tuple(rows), frontier=uv_frontier(graph), labels=(UV_LABEL,))


def _by_name(graph: UvGraph) -> dict[str, list[tuple[str, str, str]]]:
    """Every (version, source, address) the projection reaches for each name, in version order. PyPI has one address, however
    the lock spells it."""
    found: dict[str, list[tuple[str, str, str]]] = {}
    for node in sorted(graph.nodes, key=lambda node: (Version(node.version or "0"), node.source, node.source_key)):
        found.setdefault(node.name, []).append((node.version or "dynamic", node.source, "" if node.public else node.source_key))
    return found


def uv_diff_result(base: UvGraph, candidate: UvGraph) -> OperationResult:
    """Two projections compared by name: added, removed and changed packages, each by every version and source it has."""
    before, after = _by_name(base), _by_name(candidate)
    rows = [f"compare {_heading(base)} with {_heading(candidate)} [basis: lock]"]
    for word, side, other in (("added", after, before), ("removed", before, after)):
        rows += [
            f"{word} {name}=={version} from {source} [basis: lock]"
            for name in sorted(side.keys() - other.keys())
            for version, source, _ in side[name]
        ]
    for name in sorted(before.keys() & after.keys()):
        if before[name] != after[name]:
            left, arrived = (
                {item[:2] for item in set(side[name]) - set(other[name])} for side, other in ((before, after), (after, before))
            )
            moved = left & arrived  # only the address differs
            named = {source for _, source, _ in before[name]} != {source for _, source, _ in after[name]}
            old, new = (
                ", ".join(f"{version} from {source}" if named else version for version, source, _ in side[name]) for side in (before, after)
            )
            # the address is not shown: it can carry a credential
            rows.append(f"changed {name} {old} -> {new}{' (another address or revision of its source)' if moved else ''} [basis: lock]")
    frontier = tuple(dict.fromkeys((*uv_frontier(base), *uv_frontier(candidate))))
    status: Literal["ok", "partial"] = "ok" if uv_status(base) == uv_status(candidate) == "ok" else "partial"
    return OperationResult("diff", status, tuple(rows), frontier=frontier, labels=(UV_LABEL,))


def uv_failed(operation: str, error: UvRejected) -> OperationResult:
    return failed(operation, f"dependency.uv_{error.reason}")  # type: ignore[arg-type]
