"""Which workspace files statically use what a dependency change alters (Plan 12.18 Task 5, C1). Pure; the host does all I/O.

Inputs are the changed artifacts' JAR facts before and after (`archive_facts`), and the workspace's own Java imports, test
membership and Spring configuration keys. The answer is about text: an import that names a type the artifact no longer has, or
whose class file differs; a configured property the artifacts no longer list, or now deprecate; and the tests one step away. It is
not runtime reachability, and a listed test was not run. A class file may differ without its API changing.

An artifact whose JAR was not read on both sides decides nothing: what it holds is counted as undecided, never as removed or
unchanged. A JAR read in part (nested JARs, classes outside a package folder, unusable Spring metadata) loses nothing either. A type more than one compared artifact provides is ambiguous. Fully qualified names, reflection and uses with
no import are not seen. Configuration values never leave the reader, and a matched key is shown by its published name only.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

import yaml

from context_engine.archive_facts import ArchiveFacts
from context_engine.dependency_evidence import based

IMPACT_LABEL = (
    "impact: which artifacts change is a static estimate; a use is an import or a configured key in the project's files, "
    "not runtime reachability; a listed test was not run"
)
MAX_NAMED = 4  # files or types named in one row; the rest are counted
MAX_ROWS = 8  # rows of each kind, so all kinds fit one answer; the rest are counted
MAX_CONFIG_CHARS = 256 * 1024  # PyYAML is slow, and a Spring configuration file is small
MAX_IMPORTS = 1000  # of one file
_MAX_YAML_NODES = 20_000
_MAX_NAME = 512  # characters of one import, package or key; what is longer is counted as unread
_AMBIGUOUS = "ambiguous, provided by "
_MAX_PARTS = 64  # dotted parts looked at in one name
_IMPORT = re.compile(r"import\s+(?:static\s+)?([\w$.]+)")
_PACKAGE = re.compile(r"package\s+([\w$.]+)")
_DOTS = re.compile(r"\s*\.\s*")
_TEST = re.compile(r"(?:^|/)src/(?:test[^/]*|[^/]*Test)/")
_CONFIG = re.compile(r"(?:.*/)?(?:application|bootstrap)(?:-[^/]*)?\.(?:properties|ya?ml)")
_KEY = re.compile(r"((?:[^\\=:\s]|\\.)*)")


@dataclass(frozen=True)
class SourceFile:
    path: str
    module: str  # the workspace module folder holding it, "" for the root
    package: str
    imports: tuple[tuple[str, bool], ...]  # (dotted name, whether it ends in `.*`)
    unread: int  # import statements outside the supported form, or past its bounds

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
    removed: bool  # an artifact no longer has it, even if another now does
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
    unchanged: int  # imported types the compared artifacts provide unchanged
    undecided: int  # imported types and configured properties of an artifact with an unread JAR


# --- reading the workspace's own text --------------------------------------------------------------------------------


def _without_comments(text: str) -> str:
    out: list[str] = []
    at = 0
    for found in re.finditer(r"//|/\*", text):
        if found.start() < at:
            continue
        out.append(text[at : found.start()])
        line = found[0] == "//"
        end = text.find("\n" if line else "*/", found.end())
        if end < 0:
            return "".join(out)
        out.append(" ")
        at = end + (1 if line else 2)
    return "".join((*out, text[at:]))


def read_java(path: str, module: str, text: str) -> SourceFile:
    """The package and imports of one Java file: everything before its first type body."""
    package = ""
    imports: dict[tuple[str, bool], None] = {}
    unread = 0
    for statement in _without_comments(text.lstrip("\ufeff")).split("{", 1)[0].split(";"):
        statement = _DOTS.sub(".", " ".join(statement.split()))  # one space at most, or a long run costs its square
        wildcard = statement.endswith(".*")
        if len(statement) > _MAX_NAME:
            unread += statement.startswith(("import", "package"))
        elif (found := _PACKAGE.fullmatch(statement)) is not None:
            package = found[1]
        elif (found := _IMPORT.fullmatch(statement.removesuffix(".*"))) is not None:
            if len(imports) < MAX_IMPORTS:
                imports[found[1], wildcard] = None
            else:
                unread += (found[1], wildcard) not in imports
        elif statement.startswith("import"):
            unread += 1
    return SourceFile(path, module, package, tuple(imports), unread)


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
    keys: list[str] = []
    continued = False
    for raw in text.splitlines():
        line = raw.lstrip()
        if not continued:
            if not line or line[0] in "#!":
                continue
            found = _KEY.match(line)
            if found is not None and found[1]:
                keys.append(re.sub(r"\\(.)", r"\1", found[1]))
        continued = (len(line) - len(line.rstrip("\\"))) % 2 == 1
    return keys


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
                budget -= 1
                if budget < 0 or len(prefix) > 1000:
                    return "too_large"
                if isinstance(node, yaml.SequenceNode) and node.value:
                    pending += [(child, prefix) for child in node.value]
                elif isinstance(node, yaml.MappingNode) and node.value:
                    for name, value in node.value:
                        if name.tag == "tag:yaml.org,2002:merge":  # `<<: *base` sets the base's keys here
                            pending.append((value, prefix))
                        elif isinstance(name, yaml.ScalarNode):
                            pending.append((value, f"{prefix}.{name.value}" if prefix else name.value))
                elif prefix:
                    keys.append(prefix)
    except yaml.YAMLError, RecursionError, ValueError:
        return "unreadable"
    return keys


# --- the comparison --------------------------------------------------------------------------------------------------


def _relaxed(key: str) -> tuple[str, ...]:
    """Spring's relaxed form: indexes dropped, case and separators ignored, per dotted part."""
    return tuple(re.sub(r"[-_]", "", part).lower() for part in re.sub(r"\[[^\]]*\]", "", key).split(".") if part)


def _prefixes(parts: Sequence[str]) -> Iterable[int]:
    """The lengths of a dotted name's prefixes, longest first."""
    return range(min(len(parts), _MAX_PARTS), 0, -1)


def _part_read(facts: ArchiveFacts) -> bool:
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
        said += [f"{facts.unread_classes} class file(s) outside a package folder"] if facts.unread_classes else []
        said += [f"Spring metadata {facts.metadata}"] if not _lists_properties(facts) else []
        said += [f"{facts.unread_properties} unusual property name(s)"] if facts.unread_properties else []
        if said:
            lines.append(f"{change.key} {version}: {', '.join(said)}")
    return tuple(lines)


def imported_groups(sources: Iterable[SourceFile], groups: Iterable[str]) -> frozenset[str]:
    """Those of ``groups`` that are a dotted prefix of an import."""
    wanted = frozenset(groups)
    found: set[str] = set()
    for parts in {name: name.split(".") for file in sources for name, _ in file.imports}.values():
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
    for change in changes:
        for package, held in (change.old.classes if change.old else {}).items():
            for leaf in held:
                before.setdefault(package, {}).setdefault(leaf, []).append(change)

    def resolve(name: str, wildcard: bool) -> tuple[str, str | None] | None:
        """The type an import names, by the longest package that has it: `a.b.Outer.Inner` is `Outer` in `a.b`."""
        if wildcard and name in before:
            return name, None
        parts = name.split(".")
        for end in _prefixes(parts[:-1]):
            package = ".".join(parts[:end])
            if parts[end] in before.get(package, {}):
                return package, parts[end]
        return None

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
        owners = before[package].get(name, []) if name is not None else []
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
    was not read, or was read in part and so may still hold it."""
    said: list[str] = []
    gone = 0
    for owner in owners:
        if not owner.decided or owner.old is None:
            return None
        now = owner.new.classes.get(package, {}).get(name) if owner.new else None
        if now is None:
            if owner.new and _part_read(owner.new):
                return None
            gone += 1
            where = f"{owner.after} (in {owner.before})" if owner.after else f"(gone from the estimate; in {owner.before})"
            said.append(f"no longer in {owner.key} {where}")
        elif now != owner.old.classes[package][name]:
            said.append(f"class file differs in {owner.key} {owner.before} -> {owner.after}")
    moved = [c for c in changes if c not in owners and c.new is not None and name in c.new.classes.get(package, {})]
    if gone:
        said[-1] += f", now in {' and '.join(f'{c.key} {c.after}' for c in moved)}" if moved else _may_be_elsewhere(changes)
    if said and len(owners) > 1:
        said.insert(0, f"{_AMBIGUOUS}{' and '.join(owner.key for owner in owners)}")
    return "; ".join(said), gone > 0


def _may_be_elsewhere(changes: Sequence[ArtifactChange]) -> str:
    unread = sum(change.after is not None and change.new is None for change in changes)
    return f" ({unread} changed artifact(s) not read may hold it)" if unread else ""


def _package_change(package: str, changes: Sequence[ArtifactChange]) -> tuple[str, bool] | None:
    """The same for a wildcard import. Which of the package's types a file uses is not known, so the changes are counted."""
    said = []
    gone = 0
    for owner in changes:
        if owner.old is None or package not in owner.old.classes:
            continue
        if not owner.decided:
            return None
        old, new = owner.old.classes[package], owner.new.classes.get(package, {}) if owner.new else {}
        removed = sum(name not in new for name in old)
        differs = sum(name in new and new[name] != digest for name, digest in old.items())
        if removed and owner.new and _part_read(owner.new):
            return None
        gone += removed
        if removed or differs:
            said.append(
                f"{removed} type(s) no longer in {owner.key} {owner.after or '(gone from the estimate)'}, {differs} with a differing class file"
            )
    return "; ".join(said) + (_may_be_elsewhere(changes) if gone else ""), gone > 0


def _property_changes(
    changes: Sequence[ArtifactChange], configs: Sequence[ConfigFile], check: Callable[[], None]
) -> tuple[tuple[PropertyUse, ...], int]:
    old: dict[str, tuple[str, str | None] | None] = {}
    new: dict[str, tuple[str, str | None] | None] = {}
    for change in changes:
        old |= change.old.properties if change.old else {}
        new |= change.new.properties if change.new else {}
    # releases whose properties are not known: one may still list a property, or be where it went
    blind = [change for change in changes if change.after is not None and (change.new is None or not _lists_properties(change.new))]
    owned_by_unread = {name for change in blind if change.old for name in change.old.properties}
    known = {_relaxed(name): name for name in sorted({*old, *new})}
    used: dict[tuple[str, bool], dict[str, None]] = {}  # (published name, whether the key is below it) -> files
    for file in configs:
        check()
        for key in file.keys:
            parts = _relaxed(key)
            # the longest published name at or above the key: that property may be a map
            end = next((end for end in _prefixes(parts) if parts[:end] in known), None)
            if end is not None:
                used.setdefault((known[parts[:end]], end < len(parts)), {})[file.path] = None
    uses: list[PropertyUse] = []
    undecided: set[str] = set()
    for (name, below), paths in sorted(used.items()):
        if name in new:
            entry = new[name]
            if entry is None:
                continue
            what = f"{'already ' if old.get(name) == entry else ''}deprecated ({entry[0]})"
        elif name in owned_by_unread:
            undecided.add(name)
            continue
        else:
            entry = old[name]
            what = "no longer listed by the compared artifacts"
            what += f" ({len(blind)} changed artifact(s) not read may list it)" if blind else ""
        uses.append(PropertyUse(name, below, what + (f", replaced by {entry[1]}" if entry and entry[1] else ""), tuple(paths)))
    return tuple(sorted(uses, key=lambda use: use.what.startswith("already "))), len(undecided)  # what this change alters comes first


def _affected_tests(sources: Sequence[SourceFile], affected: Mapping[str, TypeUse], check: Callable[[], None]) -> tuple[AffectedTest, ...]:
    """Tests that import an affected type, or that import or share a package with a main class that does: one step, no further.
    Those a removed type reaches come first."""
    main = {file.type_name: affected[file.path].removed for file in sources if not file.test and file.path in affected}
    packages: dict[str, str] = {}
    for name in sorted(main, key=lambda name: (not main[name], name)):
        packages.setdefault(name.rpartition(".")[0], name)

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
        if file.package in packages:
            return main[packages[file.package]], f"same package as {packages[file.package]}"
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
        totals.append(
            f": no import or configured property of {impact.files} file(s) is affected by the {impact.compared} compared artifact(s)"
        )
    if impact.unread:
        totals.append(f": {impact.unread} changed artifact(s) not compared, so uses of them are not listed")
    if impact.undecided:
        totals.append(f": {impact.undecided} used type(s) or propert(ies) belong to an artifact that was not read or read in part")
    if impact.unchanged:
        totals.append(f": {impact.unchanged} imported type(s) have the same class file in the compared artifacts")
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


def named_files(impact: Impact) -> frozenset[str]:
    """The workspace files the rows name: what the answer rests on, so what an approval binds."""
    gone, properties, tests = _shown(impact)
    lists = [use.files for use in gone] + [use.files for use in properties]
    return frozenset(path for files in lists for path in files[:MAX_NAMED]) | {test.path for test in tests}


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
    "is_config",
    "named_files",
    "read_config",
    "read_java",
]
