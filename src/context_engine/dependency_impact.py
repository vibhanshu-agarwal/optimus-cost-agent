"""Which workspace files statically use what a dependency change alters (Plan 12.18 Task 5, C1). Pure; the host does all I/O.

Inputs are the changed artifacts' JAR facts before and after (`archive_facts`), and the workspace's own Java imports, test
membership and Spring configuration keys. The answer is about text: an import that names a type the artifact no longer has, or
whose class file differs; a configured property the artifacts no longer list, or now deprecate; and the tests one step away. It is
not runtime reachability, and a listed test was not run. A class file may differ without its API changing.

An artifact whose JAR was not read on both sides decides nothing: what it holds is counted as undecided, never as removed or
unchanged. A type more than one compared artifact provides is ambiguous. Fully qualified names, reflection and uses with
no import are not seen. Configuration values never leave the reader, and a matched key is shown by its published name only.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

import yaml

from context_engine.archive_facts import ArchiveFacts
from context_engine.dependency_evidence import based

IMPACT_LABEL = (
    "impact: which artifacts change is a static estimate; a use is an import or a configured key in the project's files, "
    "not runtime reachability; a listed test was not run"
)
MAX_FILES = 4  # files named in one row; the rest are counted
MAX_ROWS = 40  # rows of each kind; the rest are counted
MAX_CONFIG_CHARS = 256 * 1024  # PyYAML is slow, and a Spring configuration file is small
_MAX_YAML_NODES = 20_000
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
    unread: int  # import statements outside the supported form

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
    removed: bool
    files: tuple[str, ...]


@dataclass(frozen=True)
class PropertyUse:
    name: str  # the published name, never the file's own spelling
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
    imports: list[tuple[str, bool]] = []
    unread = 0
    for statement in _without_comments(text.lstrip("\ufeff")).split("{", 1)[0].split(";"):
        statement = _DOTS.sub(".", statement.strip())
        wildcard = statement.endswith(".*")
        if (found := _PACKAGE.fullmatch(statement)) is not None:
            package = found[1]
        elif (found := _IMPORT.fullmatch(statement.removesuffix(".*"))) is not None:
            imports.append((found[1], wildcard))
        elif statement.startswith("import"):
            unread += 1
    return SourceFile(path, module, package, tuple(dict.fromkeys(imports)), unread)


def is_config(path: str) -> bool:
    return _CONFIG.fullmatch(path) is not None


def read_config(path: str, module: str, text: str) -> ConfigFile | str:
    """The keys a Spring configuration file sets, or why it could not be read. Values are dropped here."""
    if len(text) > MAX_CONFIG_CHARS:
        return "too_large"
    keys = _property_keys(text) if path.endswith(".properties") else _yaml_keys(text)
    return keys if isinstance(keys, str) else ConfigFile(path, module, tuple(dict.fromkeys(keys)))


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
    """The dotted path of every mapping key. The node graph is walked, never constructed, within a node budget: an alias shares its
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
                if isinstance(node, yaml.SequenceNode):
                    pending += [(child, prefix) for child in node.value]
                elif isinstance(node, yaml.MappingNode):
                    for name, value in node.value:
                        if isinstance(name, yaml.ScalarNode):
                            path = f"{prefix}.{name.value}" if prefix else name.value
                            keys.append(path)
                            pending.append((value, path))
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


def assess(changes: Iterable[ArtifactChange], sources: Iterable[SourceFile], configs: Iterable[ConfigFile], selected: str = "") -> Impact:
    """The typed impact of ``changes`` on the files read. The ``selected`` module's files come first in every list: the change was
    estimated for that module, and another module's own dependencies were not."""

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
        for target in dict.fromkeys(resolve(*item) for item in file.imports):
            if target is not None:
                used.setdefault(target, []).append(file)

    types: list[TypeUse] = []
    affected: dict[str, list[str]] = {}  # file path -> the affected names it imports
    unchanged = undecided = 0
    for (package, name), files in sorted(used.items(), key=lambda item: (item[0][0], item[0][1] or "")):
        if name is not None:
            verdict = _type_change(package, name, before[package][name], changes)
        else:
            verdict = _package_change(package, [c for c in changes if c.old is not None and package in c.old.classes])
        if verdict is None:
            undecided += 1
        elif not verdict[0]:
            unchanged += name is not None
        else:
            label = f"{package}.{name or '*'}"
            types.append(TypeUse(label, verdict[0], verdict[1], tuple(file.path for file in files)))
            for file in files:
                affected.setdefault(file.path, []).append(label)
    properties, undecided_properties = _property_changes(changes, configs)
    tests = _affected_tests(sources, affected)
    using = {*affected, *(path for use in properties for path in use.files), *(test.path for test in tests)}
    modules = Counter(file.module for file in sources if file.path in using)
    modules.update(file.module for file in configs if file.path in using)
    return Impact(
        compared=sum(change.decided for change in changes),
        unread=sum(not change.decided for change in changes),
        files=len(sources) + len(configs),
        selected=selected,
        modules=tuple(sorted(modules.items(), key=lambda item: (item[0] != selected, item[0]))),
        types=tuple(sorted(types, key=lambda use: (not use.removed, use.name))),
        properties=properties,
        tests=tests,
        unchanged=unchanged,
        undecided=undecided + undecided_properties,
    )


def _type_change(package: str, name: str, owners: Sequence[ArtifactChange], changes: Sequence[ArtifactChange]) -> tuple[str, bool] | None:
    """(what changes, whether the type is gone), an empty text when nothing changes, or None when a JAR it needs was not read."""
    said: list[str] = []
    gone = 0
    for owner in owners:
        if not owner.decided or owner.old is None:
            return None
        now = owner.new.classes.get(package, {}).get(name) if owner.new else None
        if now is None:
            gone += 1
            where = f"{owner.after} (in {owner.before})" if owner.after else f"(removed; in {owner.before})"
            said.append(f"no longer in {owner.key} {where}")
        elif now != owner.old.classes[package][name]:
            said.append(f"class file differs in {owner.key} {owner.before} -> {owner.after}")
    moved = [c for c in changes if c not in owners and c.new is not None and name in c.new.classes.get(package, {})]
    if gone and moved:
        said[-1] += f", now in {' and '.join(f'{c.key} {c.after}' for c in moved)}"
    if said and len(owners) > 1:
        said.insert(0, f"ambiguous, provided by {' and '.join(owner.key for owner in owners)}")
    return "; ".join(said), gone == len(owners) and not moved


def _package_change(package: str, owners: Sequence[ArtifactChange]) -> tuple[str, bool] | None:
    """The same for a wildcard import. Which of the package's types a file uses is not known, so the changes are counted."""
    said = []
    gone = 0
    for owner in owners:
        if not owner.decided or owner.old is None:
            return None
        old, new = owner.old.classes[package], owner.new.classes.get(package, {}) if owner.new else {}
        removed = sum(name not in new for name in old)
        differs = sum(name in new and new[name] != digest for name, digest in old.items())
        gone += removed
        if removed or differs:
            said.append(f"{removed} type(s) no longer in {owner.key} {owner.after or '(removed)'}, {differs} with a differing class file")
    return "; ".join(said), gone > 0


def _property_changes(changes: Sequence[ArtifactChange], configs: Sequence[ConfigFile]) -> tuple[tuple[PropertyUse, ...], int]:
    old: dict[str, tuple[str, str | None] | None] = {}
    new: dict[str, tuple[str, str | None] | None] = {}
    for change in changes:
        old |= change.old.properties if change.old else {}
        new |= change.new.properties if change.new else {}
    owned_by_unread = {name for change in changes if change.old and not change.decided for name in change.old.properties}
    unread = sum(not change.decided for change in changes)  # an unread JAR may be where a property went
    known = {_relaxed(name): name for name in sorted({*old, *new})}
    used: dict[str, list[str]] = {}
    for file in configs:
        for key in file.keys:
            parts = _relaxed(key)
            # the longest published name at or above the key: that property may be a map
            name = next((known[parts[:end]] for end in _prefixes(parts) if parts[:end] in known), None)
            if name is not None and file.path not in used.setdefault(name, []):
                used[name].append(file.path)
    uses: list[PropertyUse] = []
    undecided = 0
    for name, paths in sorted(used.items()):
        if name in new:
            entry = new[name]
            if entry is None:
                continue
            what = f"{'already ' if old.get(name) == entry else ''}deprecated ({entry[0]})"
        elif name in owned_by_unread:
            undecided += 1
            continue
        else:
            entry = old[name]
            what = "no longer listed by the compared artifacts"
            what += f" ({unread} changed artifact(s) not read may list it)" if unread else ""
        uses.append(PropertyUse(name, what + (f", replaced by {entry[1]}" if entry and entry[1] else ""), tuple(paths)))
    return tuple(uses), undecided


def _affected_tests(sources: Sequence[SourceFile], affected: Mapping[str, Sequence[str]]) -> tuple[AffectedTest, ...]:
    """Tests that import an affected type, or that import or share a package with a main class that does: one step, no further."""
    main = {file.type_name for file in sources if not file.test and file.path in affected}
    packages = {name.rpartition(".")[0]: name for name in sorted(main, reverse=True)}

    def why(file: SourceFile) -> str | None:
        if file.path in affected:
            return f"imports {affected[file.path][0]}"
        for name, wildcard in file.imports:
            parts = name.split(".")
            if (hit := next((n for end in _prefixes(parts) if (n := ".".join(parts[:end])) in main), None)) is not None:
                return f"imports {hit}"
            if wildcard and name in packages:
                return f"imports {name}.*, which holds {packages[name]}"
        return f"same package as {packages[file.package]}" if file.package in packages else None

    return tuple(AffectedTest(file.path, reason) for file in sources if file.test and (reason := why(file)) is not None)


# --- the rows --------------------------------------------------------------------------------------------------------


def _shown(impact: Impact) -> tuple[tuple[TypeUse, ...], tuple[PropertyUse, ...], tuple[TypeUse, ...], tuple[AffectedTest, ...]]:
    """What the rows name: types that are gone, properties, types that differ, and tests, each within its limit."""
    gone = tuple(use for use in impact.types if use.removed)[:MAX_ROWS]
    differ = tuple(use for use in impact.types if not use.removed)[:MAX_ROWS]
    return gone, impact.properties[:MAX_ROWS], differ, impact.tests[:MAX_ROWS]


def _files(paths: Sequence[str]) -> str:
    more = len(paths) - MAX_FILES
    return ", ".join(paths[:MAX_FILES]) + (f" and {more} more" if more > 0 else "")


def impact_rows(impact: Impact) -> tuple[str, ...]:
    """The typed impact as the rows both views show, the most consequential first. What a release holds is published; what uses it
    is the project's own text (the plan's operation table admits these two for advice, and `IMPACT_LABEL` says what is estimated)."""
    gone, properties, differ, tests = _shown(impact)
    published = [f"{use.name}: {use.what}; imported by {_files(use.files)}" for use in gone]
    published += [f"{use.name}: {use.what}; set in {_files(use.files)}" for use in properties]
    published += [f"{use.name}: {use.what}; imported by {_files(use.files)}" for use in differ]
    declared = [f" test {test.path}: {test.why}" for test in tests]
    total = len(impact.types) + len(impact.properties) + len(impact.tests)
    if (left := total - len(published) - len(tests)) > 0:
        declared.append(f": {left} more use(s) not listed")
    for module, count in impact.modules[:MAX_ROWS]:
        other = "" if module == impact.selected else "; this module's own dependencies were not estimated"
        declared.append(f" module {module or '.'}: {count} file(s) use what changes or test it{other}")
    if not total:
        declared.append(
            f": no import or configured property of {impact.files} file(s) is affected by the {impact.compared} compared artifact(s)"
        )
    if impact.unread:
        declared.append(f": {impact.unread} changed artifact(s) not compared, so uses of them are not listed")
    if impact.unchanged:
        declared.append(f": {impact.unchanged} imported type(s) of the compared artifacts are unchanged")
    if impact.undecided:
        declared.append(f": {impact.undecided} used type(s) or propert(ies) belong to an artifact that was not compared")
    return (*(based(f"impact {row}", "published") for row in published), *(based(f"impact{row}", "declared") for row in declared))


def named_files(impact: Impact) -> frozenset[str]:
    """The workspace files the rows name: what the answer rests on, so what an approval binds."""
    gone, properties, differ, tests = _shown(impact)
    lists = [use.files for use in (*gone, *differ)] + [use.files for use in properties]
    return frozenset(path for files in lists for path in files[:MAX_FILES]) | {test.path for test in tests}


__all__ = [
    "IMPACT_LABEL",
    "ArtifactChange",
    "ConfigFile",
    "Impact",
    "SourceFile",
    "assess",
    "impact_rows",
    "is_config",
    "named_files",
    "read_config",
    "read_java",
]
