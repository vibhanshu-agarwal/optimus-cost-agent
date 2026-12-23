"""Which workspace files statically use what a dependency change alters (Plan 12.18 Task 5, C1). Pure; the host does all I/O.

Inputs are the changed artifacts' JAR facts before and after (`archive_facts`), and the workspace's own Java imports, test
membership and Spring configuration keys. The answer is about text: an import that names a type the artifact no longer has, or
whose class file differs; a configured property the artifacts no longer list, or now deprecate; and the tests one step away. It is
not runtime reachability, and a listed test was not run. A class file may differ without its API changing.

An artifact whose JAR was not read on both sides decides nothing: what it holds is counted as undecided, never as removed or
unchanged. A JAR read in part (nested JARs, classes outside a package folder or stored twice, unusable Spring metadata) loses
nothing either. Class files are compared by the size and checksum their JAR records. A type more than one compared artifact provides is ambiguous. Fully qualified names, reflection and uses with
no import are not seen. Configuration values never leave the reader, and a matched key is shown by its published name only.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace

import yaml

from context_engine.archive_facts import ArchiveFacts
from context_engine.dependency_evidence import based

IMPACT_LABEL = (
    "impact: which artifacts change is a static estimate of the runtime path; a use is an import or a configured key in the project's files, "
    "not runtime reachability; a listed test was not run; of the configuration only application and bootstrap files are looked at; a "
    "class a JAR has for some Java versions only counts as present"
)
MAX_NAMED = 4  # files or types named in one row; the rest are counted
MAX_ROWS = 8  # rows of each kind, so all kinds fit one answer; the rest are counted
MAX_CONFIG_CHARS = 256 * 1024  # PyYAML is slow, and a Spring configuration file is small
MAX_IMPORTS = 1000  # of one file
_MAX_YAML_NODES = 20_000
_MAX_NAME = 512  # characters of one import, package or key; what is longer is counted as unread
_AMBIGUOUS = "ambiguous, provided by "
_MAX_PARTS = 64  # dotted parts looked at in one name
_IMPORT = re.compile(r"import\s+(static\s+)?([\w$.]+)")
_PACKAGE = re.compile(r"(?:^|[ )])package ([\w$.]+)$")
_TOKEN = re.compile(r"//|/\*|\"{3}|[\"'(){]")
_CLOSE = {"//": "\n", "/*": "*/"}
_LITERAL = {quote: re.compile(rf"(?:[^{quote}\\\n]|\\.)*+{quote}") for quote in "\"'"}
_LITERAL['"""'] = re.compile(r'(?:[^"\\]|\\.|"(?!""))*+"""', re.DOTALL)
_UNICODE = re.compile(r"(?<!\\)((?:\\\\)*+)\\u+([0-9a-fA-F]{4})")
_DOTS = re.compile(r"\s*\.\s*")
_TEST = re.compile(r"(?:^|/)src/(?:test[^/]*|[^/]*Test)/")
_CONFIG = re.compile(r"(?:.*/)?(?:application|bootstrap)(?:-[^/]*)?\.(?:properties|ya?ml)")
_LINE = re.compile(r"\r\n?|\n")
_KEY = re.compile(r"((?:[^\\=: \t\f]|\\.)*)", re.DOTALL)
_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|(.))", re.DOTALL)
_ESCAPED = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}


@dataclass(frozen=True)
class SourceFile:
    path: str
    module: str  # the workspace module folder holding it, "" for the root
    package: str
    imports: tuple[tuple[str, bool], ...]  # (dotted name, whether it ends in `.*`)
    unread: int  # import statements outside the supported form, or past its bounds
    members: frozenset[str] = frozenset()  # the names a static import brings in

    @property
    def test(self) -> bool:
        return _TEST.search(self.path) is not None

    @property
    def type_name(self) -> str:
        return ".".join(filter(None, (self.package, self.path.rsplit("/", 1)[-1].removesuffix(".java"))))


@dataclass(frozen=True)
class ConfigFile:
    path: str
    module: str
    keys: tuple[str, ...]  # as written, without values
    unread: int  # keys too long to be a property's


@dataclass(frozen=True)
class ArtifactChange:
    """One artifact's version before and after (None: not there), and each side's facts (None with a version: not read)."""

    key: str  # group:artifact
    before: str | None
    after: str | None
    old: ArchiveFacts | None
    new: ArchiveFacts | None

    @property
    def decided(self) -> bool:
        return (self.before is None or self.old is not None) and (self.after is None or self.new is not None)


@dataclass(frozen=True)
class TypeUse:
    name: str  # a type, or `package.*`
    what: str  # how the compared artifacts change it
    removed: bool  # an artifact no longer has it, or another one now has it too: said type by type, not counted
    files: tuple[str, ...]


@dataclass(frozen=True)
class PropertyUse:
    name: str  # the published name, never the file's own spelling
    below: bool  # the files set a key below it: an entry of it if it is a map, which the facts do not say
    what: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class AffectedTest:
    path: str
    why: str


@dataclass(frozen=True)
class Impact:
    compared: int  # changed artifacts read on both sides
    unread: int  # changed artifacts that were not
    files: int
    selected: str  # the module the change was estimated for
    modules: tuple[tuple[str, int], ...]  # each module with a use, the selected one first, and how many of its files have one
    types: tuple[TypeUse, ...]
    properties: tuple[PropertyUse, ...]
    tests: tuple[AffectedTest, ...]
    unchanged: int  # imported types whose class files keep their size and checksum
    undecided: int  # imported types and configured properties of an artifact with an unread JAR


# --- reading the workspace's own text --------------------------------------------------------------------------------


def _header(text: str) -> tuple[str, bool]:
    """A Java file up to its first type body, without comments and literals, and whether each of those was closed. A brace inside
    parentheses is an annotation's."""
    if "\\u" in text:  # Java reads these before anything else, so one may even close a literal
        text = _UNICODE.sub(lambda found: found[1] + chr(int(found[2], 16)), text)
    text = _LINE.sub("\n", text)
    out: list[str] = []
    closed = True
    at = position = depth = 0
    while (found := _TOKEN.search(text, position)) is not None:
        token, position = found[0], found.end()
        if token in "()":
            depth = max(0, depth + (1 if token == "(" else -1))
            continue
        if token == "{":
            if depth:
                continue
            return "".join((*out, text[at : found.start()])), closed
        out += text[at : found.start()], " "
        if token in _CLOSE:
            end = text.find(_CLOSE[token], position)
            closed = closed and (end >= 0 or token == "//")
            at = position = len(text) if end < 0 else end + len(_CLOSE[token])
        elif (literal := _LITERAL[token].match(text, position)) is not None:
            at = position = literal.end()
        else:  # no Java: the rest of the line, or of the file for a text block, goes with it
            closed = False
            line = -1 if len(token) == 3 else text.find("\n", position)
            at = position = line if line >= 0 else len(text)
    return "".join((*out, text[at:])), closed


def read_java(path: str, module: str, text: str) -> SourceFile:
    """The package and imports of one Java file: everything before its first type body."""
    package = ""
    imports: dict[tuple[str, bool], None] = {}
    members: set[str] = set()
    header, closed = _header(text.lstrip("\ufeff"))
    unread = 0 if closed else 1
    for statement in header.split(";"):
        statement = _DOTS.sub(".", " ".join(statement.split()))  # one space at most, or a long run costs its square
        if (found := _PACKAGE.search(statement)) is not None and len(found[1]) <= _MAX_NAME:  # annotations may come first
            package = found[1]
        elif found is not None:
            unread += 1
        elif statement.startswith("import"):
            named = _IMPORT.fullmatch(statement.removesuffix(".*")) if len(statement) <= _MAX_NAME else None
            entry = (named[2], statement.endswith(".*")) if named is not None else None
            if entry is not None and (entry in imports or len(imports) < MAX_IMPORTS):
                imports[entry] = None
                if named is not None and named[1] and not entry[1]:
                    members.add(entry[0])
            else:
                unread += 1
    return SourceFile(path, module, package, tuple(imports), unread, frozenset(members))


def is_config(path: str) -> bool:
    return _CONFIG.fullmatch(path) is not None


def read_config(path: str, module: str, text: str) -> ConfigFile | str:
    """The keys a Spring configuration file sets, or why it could not be read. Values are dropped here."""
    if len(text) > MAX_CONFIG_CHARS:
        return "too_large"
    keys = _property_keys(text) if path.endswith(".properties") else _yaml_keys(text)
    if isinstance(keys, str):
        return keys
    read = [key for key in dict.fromkeys(keys) if len(key) <= _MAX_NAME]
    return ConfigFile(path, module, tuple(read), len(set(keys)) - len(read))


def _property_keys(text: str) -> list[str]:
    """The keys of a Java properties file, by its own line and escape rules."""
    keys: list[str] = []
    held: list[str] = []  # the logical line so far
    for raw in (*_LINE.split(text), ""):
        line = raw.lstrip(" \t\f")
        if not held and (not line or line[0] in "#!"):
            continue
        continued = (len(line) - len(line.rstrip("\\"))) % 2 == 1
        held.append(line[:-1] if continued else line)
        if not continued:
            found = _KEY.match("".join(held))
            held = []
            if found is not None and found[1]:
                keys.append(_ESCAPE.sub(lambda e: chr(int(e[1], 16)) if e[1] else _ESCAPED.get(e[2], e[2]), found[1]))
    return keys


def imports_config(file: ConfigFile) -> bool:
    """Whether the file names other configuration files, which are not looked at."""
    return any(_relaxed(key)[:3] == ("spring", "config", "import") for key in file.keys)


def _yaml_keys(text: str) -> list[str] | str:
    """The dotted path of every value: a key that only holds other keys sets nothing itself. The node graph is walked, never constructed, within a node budget: an alias shares its
    node, so a file that repeats itself runs out of budget instead of memory."""
    keys: list[str] = []
    budget = _MAX_YAML_NODES
    try:
        for document in yaml.compose_all(text, yaml.SafeLoader):
            pending: list[tuple[yaml.Node, str]] = [(document, "")] if document is not None else []
            while pending:
                node, prefix = pending.pop()
                if not isinstance(node, yaml.ScalarNode):
                    budget -= len(node.value)  # paid before they are queued: an alias may name them again and again
                if budget < 0:
                    return "too_large"
                if isinstance(node, yaml.SequenceNode) and node.value:
                    pending += [(child, prefix) for child in node.value]
                elif isinstance(node, yaml.MappingNode) and node.value:
                    for name, value in node.value:
                        if name.tag == "tag:yaml.org,2002:merge":  # `<<: *base` sets the base's keys here
                            pending.append((value, prefix))
                        elif isinstance(name, yaml.ScalarNode):
                            if len(prefix) + len(name.value) > 1000:  # before it is built: a shared key costs its length each time
                                return "too_large"
                            pending.append((value, f"{prefix}.{name.value}" if prefix else name.value))
                elif prefix:
                    keys.append(prefix)
    except yaml.YAMLError, RecursionError, ValueError:
        return "unreadable"
    return keys


@dataclass(frozen=True)
class ProjectFiles:
    """The project's Java and Spring configuration files in the order they are read: a pure function of the file listing, so an
    approval check can read the same ones again."""

    names: tuple[str, ...]
    folders: frozenset[str]  # those with a pom.xml
    other: int  # files in other JVM languages, which are not looked at
    unlisted: int  # folders that could not be listed

    def module(self, path: str) -> str:
        """The nearest folder above ``path`` that has a pom.xml, "" for the root."""
        folder = path.rpartition("/")[0]
        while folder and folder not in self.folders:
            folder = folder.rpartition("/")[0]
        return folder

    def digest(self, seen: Mapping[str, str], check: Callable[[], None] = lambda: None) -> str:
        """What an answer about these files rests on: which there are, and what each one looked at held (a digest or a reason).
        ``check`` may raise to stop."""
        owned = []
        for name in self.names:
            check()
            owned.append((name, self.module(name)))  # a new pom.xml moves files to another module
        return hashlib.sha256(json.dumps([owned, self.other, self.unlisted, sorted(seen.items())]).encode("utf-8")).hexdigest()


def project_files(names: Iterable[str], unlisted: int, selected: str, check: Callable[[], None] = lambda: None) -> ProjectFiles:
    """Configuration files first (there are few), then the selected module's sources. ``check`` may raise to stop."""
    names = tuple(names)
    folders = frozenset(name.rpartition("/")[0] for name in names if name.rpartition("/")[2] == "pom.xml")
    wanted = [name for name in names if is_config(name) or name.endswith(".java")]
    files = ProjectFiles(tuple(wanted), folders, sum(name.endswith((".kt", ".groovy", ".scala")) for name in names), unlisted)

    def order(name: str) -> tuple[bool, bool, str]:
        check()
        return not is_config(name), files.module(name) != selected, name

    return replace(files, names=tuple(sorted(wanted, key=order)))


# --- the comparison --------------------------------------------------------------------------------------------------


def _relaxed(key: str) -> tuple[str, ...]:
    """Spring's relaxed form: indexes dropped, case and separators ignored, per dotted part."""
    return tuple(re.sub(r"[-_]", "", part).lower() for part in re.sub(r"\[[^\]]*\]", "", key).split(".") if part)


def _prefixes(parts: Sequence[str]) -> Iterable[int]:
    """The lengths of a dotted name's prefixes, longest first."""
    return range(min(len(parts), _MAX_PARTS), 0, -1)


def named_type(name: str, held: Mapping[str, Container[str]]) -> tuple[str, str] | None:
    """The top-level type a dotted name means, by the longest package of ``held`` that has it."""
    parts = name.split(".")
    for end in _prefixes(parts[:-1]):
        package = ".".join(parts[:end])
        if parts[end] in held.get(package, ()):
            return package, parts[end]
    return None


def part_read(facts: ArchiveFacts) -> bool:
    return bool(facts.nested_archives or facts.unread_classes)


def _lists_properties(facts: ArchiveFacts) -> bool:
    return facts.metadata in ("read", "absent")


def gaps(change: ArtifactChange) -> tuple[str, ...]:
    """What was not read of a JAR that was, one line for each release."""
    lines = []
    for version, facts in ((change.before, change.old), (change.after, change.new)):
        if facts is None:
            continue
        said = [f"{facts.nested_archives} nested JAR(s) not read"] if facts.nested_archives else []
        said += [f"{facts.unread_classes} class file(s) outside a package folder or stored twice"] if facts.unread_classes else []
        said += [f"Spring metadata {facts.metadata}"] if not _lists_properties(facts) else []
        said += [f"{facts.unread_properties} unusual property name(s)"] if facts.unread_properties else []
        if said:
            lines.append(f"{change.key} {version}: {', '.join(said)}")
    return tuple(lines)


def imported_groups(sources: Iterable[SourceFile], groups: Iterable[str], check: Callable[[], None] = lambda: None) -> frozenset[str]:
    """Those of ``groups`` that are a dotted prefix of an import."""
    wanted = frozenset(groups)
    found: set[str] = set()
    for file in sources:
        check()
        for name, _ in file.imports:
            parts = name.split(".")
            found.update(group for end in _prefixes(parts) if (group := ".".join(parts[:end])) in wanted)
    return frozenset(found)


def assess(
    changes: Iterable[ArtifactChange],
    sources: Iterable[SourceFile],
    configs: Iterable[ConfigFile],
    selected: str = "",
    check: Callable[[], None] = lambda: None,
) -> Impact:
    """The typed impact of ``changes`` on the files read. The ``selected`` module's files come first in every list: the change was
    estimated for that module, and another module's own dependencies were not. ``check`` runs between files and may raise to stop."""

    def order(file: SourceFile | ConfigFile) -> tuple[bool, str]:
        return file.module != selected, file.path

    changes = sorted(changes, key=lambda change: change.key)
    sources = sorted(sources, key=order)
    configs = sorted(configs, key=order)
    before: dict[str, dict[str, list[ArtifactChange]]] = {}
    known: dict[str, set[str]] = {}  # every type either side has: one may be new here and today come from a JAR that is not compared
    for change in changes:
        for facts in (change.old, change.new):
            for package, held in facts.classes.items() if facts else ():
                known.setdefault(package, set()).update(held)
        for package, held in (change.old.classes if change.old else {}).items():
            for leaf in held:
                before.setdefault(package, {}).setdefault(leaf, []).append(change)

    def resolve(name: str, wildcard: bool) -> tuple[str, str | None] | None:
        """The type an import names, by the longest package that has it: `a.b.Outer.Inner` is `Outer` in `a.b`."""
        return (name, None) if wildcard and name in known else named_type(name, known)

    used: dict[tuple[str, str | None], list[SourceFile]] = {}
    for file in sources:
        check()
        for target in dict.fromkeys(resolve(*item) for item in file.imports):
            if target is not None:
                used.setdefault(target, []).append(file)

    types: list[TypeUse] = []
    affected: dict[str, TypeUse] = {}  # file path -> the first affected type it imports, a removed one before a differing one
    unchanged = undecided = 0
    for (package, name), files in sorted(used.items(), key=lambda item: (item[0][0], item[0][1] or "")):
        check()
        owners = before.get(package, {}).get(name, []) if name is not None else []
        verdict = _type_change(package, name, owners, changes) if name is not None else _package_change(package, changes)
        if verdict is None:
            undecided += 1
        elif not verdict[0]:
            unchanged += name is not None
        else:
            types.append(TypeUse(f"{package}.{name or '*'}", *verdict, tuple(file.path for file in files)))
    types.sort(key=lambda use: (not use.removed, use.name))
    for use in types:
        for path in use.files:
            affected.setdefault(path, use)
    properties, undecided_properties = _property_changes(changes, configs, check)
    tests = _affected_tests(sources, affected, check)
    using = {*affected, *(path for use in properties for path in use.files), *(test.path for test in tests)}
    modules = Counter(file.module for file in sources if file.path in using)
    modules.update(file.module for file in configs if file.path in using)
    return Impact(
        compared=sum(change.decided for change in changes),
        unread=sum(not change.decided for change in changes),
        files=len(sources) + len(configs),
        selected=selected,
        modules=tuple(sorted(modules.items(), key=lambda item: (item[0] != selected, item[0]))),
        types=tuple(types),
        properties=properties,
        tests=tests,
        unchanged=unchanged,
        undecided=undecided + undecided_properties,
    )


def _type_change(package: str, name: str, owners: Sequence[ArtifactChange], changes: Sequence[ArtifactChange]) -> tuple[str, bool] | None:
    """(what changes, whether an artifact no longer has the type), an empty text when nothing changes, or None when a JAR it needs
    was not read, or was read in part and so may still hold it. A type another artifact now has too is said like a removed one: which
    of the two is loaded is not known."""
    if not owners and any(map(_old_unread, changes)):
        return None
    said: list[str] = []
    gone = 0
    for owner in owners:
        if not owner.decided or owner.old is None:
            return None
        now = owner.new.classes.get(package, {}).get(name) if owner.new else None
        if now is None:
            if owner.new and part_read(owner.new):
                return None
            gone += 1
            where = f"{owner.after} (in {owner.before})" if owner.after else f"(gone from the estimate; in {owner.before})"
            said.append(f"no longer in {owner.key} {where}")
        elif now != owner.old.classes[package][name]:
            said.append(f"class file differs in {owner.key} {owner.before} -> {owner.after}")
    moved = [c for c in changes if c not in owners and c.new is not None and name in c.new.classes.get(package, {})]
    if gone and gone == len(owners):
        said[-1] += f", now in {_providers(moved)}" if moved else _may_be_elsewhere(changes)
    elif fresh := [change for change in moved if not _old_unread(change)]:
        said.append(f"now also in {_providers(fresh)}")
    elif gone:
        said[-1] += _may_be_elsewhere(changes)
    elif moved and not said:
        return None  # it may have been there before too
    if said and len(owners) > 1:
        said.insert(0, f"{_AMBIGUOUS}{' and '.join(owner.key for owner in owners)}")
    return "; ".join(said), gone > 0 or any(not _old_unread(change) for change in moved)


def _providers(changes: Sequence[ArtifactChange]) -> str:
    return " and ".join(
        f"{change.key} {change.after}{' (perhaps there before too: that release was not read in full)' if _old_unread(change) else ''}"
        for change in changes
    )


def _old_unread(change: ArtifactChange) -> bool:
    """Whether the release in use was not read, or in part: a type that looks new may have been there."""
    return change.before is not None and (change.old is None or part_read(change.old))


def _may_be_elsewhere(changes: Sequence[ArtifactChange]) -> str:
    unread = sum(change.after is not None and change.new is None for change in changes)
    return f" ({unread} changed artifact(s) not read may hold it)" if unread else ""


def _package_change(package: str, changes: Sequence[ArtifactChange]) -> tuple[str, bool] | None:
    """The same for a wildcard import. Which of the package's types a file uses is not known, so the changes are counted."""
    said = []
    gone = 0
    definite = False
    owners = [change for change in changes if change.old is not None and package in change.old.classes]
    if not owners and any(map(_old_unread, changes)):
        return None
    for owner in owners:
        if not owner.decided or owner.old is None:
            return None
        old, new = owner.old.classes[package], owner.new.classes.get(package, {}) if owner.new else {}
        removed = sum(name not in new for name in old)
        differs = sum(name in new and new[name] != digest for name, digest in old.items())
        added = sum(name not in old for name in new)  # one may share its name with what another wildcard import finds today
        if removed and owner.new and part_read(owner.new):
            return None
        gone += removed
        partly = _old_unread(owner)
        definite = definite or bool(removed or differs or (added and not partly))
        if removed or differs or added:
            where = f"{owner.key} {owner.after or '(gone from the estimate)'}"
            said.append(
                f"{removed} type(s) no longer in {where}, {added} {'perhaps ' if partly else ''}new, {differs} with a differing class file"
            )
    moved = [change for change in changes if change not in owners and change.new is not None and package in change.new.classes]
    if fresh := [change for change in moved if not _old_unread(change)]:
        said.append(f"the package is now also in {_providers(fresh)}")
    elif (moved or said) and not definite:
        return None
    if said and len(owners) > 1:
        said.insert(0, f"{_AMBIGUOUS}{' and '.join(owner.key for owner in owners)}")
    return "; ".join(said) + (_may_be_elsewhere(changes) if gone else ""), gone > 0 or bool(fresh)


def _property_changes(
    changes: Sequence[ArtifactChange], configs: Sequence[ConfigFile], check: Callable[[], None]
) -> tuple[tuple[PropertyUse, ...], int]:

    def listed(sides: Iterable[ArchiveFacts | None]) -> dict[tuple[str, ...], dict[str, set[tuple[str, str | None] | None]]]:
        """Each property in Spring's relaxed form (two spellings of one name are one property) -> its published names' entries."""
        found: dict[tuple[str, ...], dict[str, set[tuple[str, str | None] | None]]] = {}
        for facts in sides:
            for name, entry in facts.properties.items() if facts else ():
                found.setdefault(_relaxed(name), {}).setdefault(name, set()).add(entry)
        return found

    old, new = listed(change.old for change in changes), listed(change.new for change in changes)
    # releases whose properties are not known: one may still list a property, or be where it went
    blind = [change for change in changes if change.after is not None and (change.new is None or not _lists_properties(change.new))]
    owned_by_unread = set(listed(change.old for change in blind))
    used: dict[tuple[tuple[str, ...], bool], dict[str, None]] = {}  # (property, whether the key is below it) -> files
    for file in configs:
        check()
        for key in file.keys:
            parts = _relaxed(key)
            # the longest published name at or above the key: that property may be a map
            end = next((end for end in _prefixes(parts) if parts[:end] in new or parts[:end] in old), None)
            if end is not None:
                used.setdefault((parts[:end], end < len(parts)), {})[file.path] = None
    uses: list[PropertyUse] = []
    undecided: set[tuple[str, ...]] = set()
    for (target, below), paths in sorted(used.items()):
        now, was = new.get(target, {}), old.get(target, {})
        entries = set().union(*(now or was).values())
        entry = next(iter(entries)) if len(entries) == 1 else ("mixed", None)
        if now:
            if entries == {None}:
                continue
            what = f"deprecated ({entry[0]})" if entry and entry[0] != "mixed" else "listed with metadata that disagrees on its deprecation"
            what = "already " + what if entries == set().union(*was.values()) else what
        elif target in owned_by_unread:
            undecided.add(target)
            continue
        else:
            what = "no longer listed by the compared artifacts"
            what += f" ({len(blind)} changed artifact(s) not read may list it)" if blind else ""
        what += f", replaced by {entry[1]}" if entry and entry[1] else ""
        uses.append(PropertyUse(min(now or was), below, what, tuple(paths)))
    return tuple(sorted(uses, key=lambda use: use.what.startswith("already "))), len(undecided)  # what this change alters comes first


def _affected_tests(sources: Sequence[SourceFile], affected: Mapping[str, TypeUse], check: Callable[[], None]) -> tuple[AffectedTest, ...]:
    """Tests that import an affected type, or that import a main class that does or share its package in the same module: one step,
    no further. Those a removed type reaches come first."""
    using = [file for file in sources if not file.test and file.path in affected]
    main = {file.type_name: affected[file.path].removed for file in using}
    packages: dict[str, str] = {}
    beside: dict[tuple[str, str], str] = {}  # another module's class of the same package name may be none of this test's business
    for file in sorted(using, key=lambda file: (not main[file.type_name], file.type_name)):
        packages.setdefault(file.package, file.type_name)
        beside.setdefault((file.module, file.package), file.type_name)

    def why(file: SourceFile) -> tuple[bool, str] | None:
        """(whether a removed type is behind it, the reason), the most direct reason first."""
        check()
        if file.path in affected:
            return affected[file.path].removed, f"imports {affected[file.path].name}"
        for name, wildcard in file.imports:
            parts = name.split(".")
            if (hit := next((n for end in _prefixes(parts) if (n := ".".join(parts[:end])) in main), None)) is not None:
                return main[hit], f"imports {hit}"
            if wildcard and name in packages:
                return main[packages[name]], f"imports {name}.*, which holds {packages[name]}"
        if (near := beside.get((file.module, file.package))) is not None:
            return main[near], f"same package as {near}"
        return None

    found = [(reason, file.path) for file in sources if file.test and (reason := why(file)) is not None]
    return tuple(AffectedTest(path, text) for (removed, text), path in sorted(found, key=lambda item: not item[0][0]))


# --- the rows --------------------------------------------------------------------------------------------------------


def _shown(impact: Impact) -> tuple[tuple[TypeUse, ...], tuple[PropertyUse, ...], tuple[AffectedTest, ...]]:
    """What the rows name file by file: types that are gone, properties and tests, each within its limit."""
    return tuple(use for use in impact.types if use.removed)[:MAX_ROWS], impact.properties[:MAX_ROWS], impact.tests[:MAX_ROWS]


def _few(names: Sequence[str]) -> str:
    more = len(names) - MAX_NAMED
    return ", ".join(names[:MAX_NAMED]) + (f" and {more} more" if more > 0 else "")


def impact_rows(impact: Impact) -> tuple[str, ...]:
    """The typed impact as the rows both views show: the totals and what was not compared first, so a cut answer keeps them, then the
    lists. A differing class file is counted, not listed file by file: between two releases most of them differ. What a release holds
    is published; what uses it is the project's own text (the plan's operation table admits these two for advice, and `IMPACT_LABEL`
    says what is estimated)."""
    gone, properties, tests = _shown(impact)
    differ = [use for use in impact.types if not use.removed]
    totals = []
    for module, count in impact.modules[:MAX_ROWS]:
        other = "" if module == impact.selected else "; this module's own dependencies were not estimated"
        totals.append(f" module {module or '.'}: {count} file(s) use what changes or test it{other}")
    if len(impact.modules) > MAX_ROWS:
        totals.append(f": {len(impact.modules) - MAX_ROWS} more module(s)")
    if not impact.modules:
        totals.append(f": no affected use was found in {impact.files} file(s) for the {impact.compared} compared artifact(s)")
    if impact.unread:
        totals.append(f": {impact.unread} changed artifact(s) not compared, so uses of them are not listed")
    if impact.undecided:
        totals.append(f": {impact.undecided} used type(s) or propert(ies) belong to an artifact that was not read or read in part")
    if impact.unchanged:
        totals.append(f": {impact.unchanged} imported type(s) keep the size and checksum of their class file in the compared artifacts")
    published = [f" {use.name}: {use.what}; imported by {_few(use.files)}" for use in gone]
    published += [f" {use.name}: {use.what}; {'a key below it ' if use.below else ''}set in {_few(use.files)}" for use in properties]
    if differ:
        files = len({path for use in differ for path in use.files})
        names = _few([use.name + (" (ambiguous)" if use.what.startswith(_AMBIGUOUS) else "") for use in differ])
        published.append(f": {len(differ)} imported type(s) or package(s) in {files} file(s) differ, perhaps not in their API: {names}")
    declared = [f" test {test.path}: {test.why}" for test in tests]
    listed = len(gone) + len(properties) + len(tests)
    if (left := len(impact.types) - len(differ) + len(impact.properties) + len(impact.tests) - listed) > 0:
        declared.append(f": {left} more use(s) not listed")
    return (
        *(based(f"impact{row}", "declared") for row in totals),
        *(based(f"impact{row}", "published") for row in published),
        *(based(f"impact{row}", "declared") for row in declared),
    )


__all__ = [
    "IMPACT_LABEL",
    "ArtifactChange",
    "ConfigFile",
    "Impact",
    "SourceFile",
    "assess",
    "gaps",
    "impact_rows",
    "imported_groups",
    "imports_config",
    "is_config",
    "project_files",
    "read_config",
    "read_java",
]
