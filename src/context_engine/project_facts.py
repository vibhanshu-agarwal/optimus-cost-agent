"""What one saved file says about the project's other files, and the links between files that follow (Plan 12.23).

A file is read once into facts: names and line numbers, never its text. Links are then resolved from the facts of all files, so a refresh
reads again only what changed. A link is a reference written in a file. It says nothing about calls or test coverage, and a name that could
mean two files gives no link. Python is read with `ast`, Java with the memory packages' tree-sitter, imported only when a Java file is read.
"""

from __future__ import annotations

import ast
import posixpath
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from operator import attrgetter
from pathlib import PurePosixPath
from typing import Any, Final, NamedTuple
from urllib.parse import unquote

IMPORT: Final = "imports"
PACKAGE: Final = "names"  # a type of its own Java package, which needs no import
DOCUMENT: Final = "document"
MARKDOWN: Final = (".md", ".markdown")
LANGUAGES: Final = {".py": "Python", ".java": "Java", **dict.fromkeys(MARKDOWN, "Markdown")}

_JAVA_FOLDER: Final = re.compile(r"(?:^|/)src/(?:main|test)/java(?:/(.*))?$")
_JAVA_QUERY: Final = """
(program (package_declaration) @package)
(program (import_declaration) @import)
(program [(class_declaration name: (identifier) @top) (interface_declaration name: (identifier) @top) (enum_declaration name: (identifier) @top)
          (record_declaration name: (identifier) @top) (annotation_type_declaration name: (identifier) @top)])
[(class_declaration name: (identifier) @own) (interface_declaration name: (identifier) @own) (enum_declaration name: (identifier) @own)
 (record_declaration name: (identifier) @own) (annotation_type_declaration name: (identifier) @own)
 (type_parameter (type_identifier) @own)]
[(variable_declarator name: (identifier) @variable) (formal_parameter name: (identifier) @variable) (enum_constant name: (identifier) @variable)]
(type_identifier) @use
(scoped_type_identifier (_) (type_identifier) @inner)
[(marker_annotation name: (identifier) @use) (annotation name: (identifier) @use)]
[(method_invocation object: (identifier) @value) (field_access object: (identifier) @value) (method_reference . (identifier) @value)]
"""
_WORD: Final = re.compile(r"[A-Za-z_]\w*")
_PATH: Final = re.compile(r"(?<![\w./\\:-])[\w.@+-]++(?:/[\w.@+-]++)*+/?(?![\w\\/])")
_LINK: Final = re.compile(r"\]\(\s*(<[^<>\n]*>|[^\s()<>]+(?:\([^\s()]*\)[^\s()<>]*)*)(?:\s+(?:\"[^\"]*\"|'[^']*'|\([^()]*\)))?\s*\)")
_REFERENCE: Final = re.compile(r"^ {0,3}\[[^\]]+\]:\s+(<[^<>\n]*>|\S+)")
_UPWARD: Final = re.compile(r"^(?:\.\.?/)+")
_SCHEME: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:|//")
_DOTTED: Final = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
_HEADING: Final = re.compile(r"^ {0,3}(#{1,6})\s+(.*?)(?:\s+#+)?\s*$")
_FENCE: Final = re.compile(r"^ {0,3}(`{3,}|~{3,})")
_QUOTE: Final = re.compile(r"\s*(?:(?:[-*+]|\d+[.)])\s+)*>")
_BLOCK: Final = re.compile(r"\s*(?:#{1,6}\s|[-*+]\s|\d+[.)]\s)")
_LINES: Final = re.compile(r"L(\d+)(?:-L?(\d+))?")
_SPELLED_LINK: Final = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MENTION: Final = re.compile(
    r"https?://[^\s()<>\"'`|]+/(?:issues|pull|browse)/[\w-]+|(?<![\w&#/.-])#\d{1,7}\b|\bPlan \d+(?:\.\d+)*|(?<![\w/.-])[A-Z][A-Z0-9]+-\d+\b"
)
DECISION: Final = re.compile(r"\bADR-\d+\b")
_COMMENT: Final = re.compile(r"<!--.*?-->")
_CELL: Final = re.compile(r"(?<!\\)\|")
_RULE: Final = re.compile(r"\|?(?:\s*:?-+:?\s*\|)+\s*(?::?-+:?\s*)?")
_STATUS: Final = re.compile(
    r"\s{0,3}(?:[-*]\s+)?(?:\*\*[^*]+\*\*.*?\s)?(?:\*\*Status(?:[:.]\*\*|\*\*:)|Status:)\s+(\S.*?)(?:\s+\*\*[^*]+\*\*.*)?"
)
_STOP: Final = re.compile(r"(?<=[.!?])\s+")
_CLAUSE: Final = re.compile(r"(?<=[.!?;])\s+")
_DELIVERY: Final = re.compile(r"(ADR-\d+) (?:is|was) (?:implemented|delivered|shipped) (?:at|in) (?:commit )?([0-9a-f]{7,64})[.!]?")
_REPLACES: Final = re.compile(r"\b(?:supersed|replac)(?:(es|ing)|(ed) by|\w*)\b", re.IGNORECASE)
# Denied, asked, possible, on a condition, or only reported: such a sentence states no replacement.
_DOUBT: Final = (
    r"\b(?:not|never|no|none|nor|neither|cannot|without|hardly|will|would|can|may|might|maybe|could|should|shall|perhaps|possibly|probably|"
    r"if|unless|until|when(?:ever)?|once\s+\w+|provided|providing|assuming|suppos(?:e|ed|ing)|pending|subject to|contingent|"
    r"(?:up)?on\s+(?:\w+\s+)?(?:approval|acceptance|agreement)|says?|said|according|examples?|quot(?:es?|ed|ing)"
)
_DOUBT_BEFORE: Final = re.compile(_DOUBT + r"|states?|stated|claims?|claimed)\b|(?:^|[,:(]\s*)after\b|n't\b|\?", re.IGNORECASE)
# "ADR-3 replaces ADR-1, as the draft claims" reports it. "ADR-3 replaces the ADR-1 claims" does not, so behind it such a word needs its "as".
_REPORTED: Final = r"\bas\b[^,;]*\b(?:states?|stated|claims?|claimed|(?:puts?|has|have)\s+it)\b"
_DOUBT_BEHIND: Final = re.compile(_DOUBT + rf"|after)\b|n't\b|\?|{_REPORTED}", re.IGNORECASE)
_NEXT_CLAUSE: Final = re.compile(r";|,\s+(?:and|so|which|whose|who|where)\b(?!\s+only\b)", re.IGNORECASE)
_HOW_FAR: Final = r"(?:(?:also|only|partly|partially|narrowly|fully|now|wholly|entirely)\s+)*"
_OPENS: Final = r"(?:^|[,:(]\s*|\band\s+)"  # what a clause says it of stands first in it, or behind a label
_SUBJECT: Final = re.compile(rf"{_OPENS}(ADR-\d+),?\s+(?:which\s+)?{_HOW_FAR}$", re.IGNORECASE)
_OWNED: Final = re.compile(rf"{_OPENS}(ADR-\d+)(?:'s\s[^,]*?)?\s+(?:is|are|was|were|has been|have been)\s+{_HOW_FAR}$", re.IGNORECASE)
_UNSAID: Final = re.compile(rf"{_OPENS}{_HOW_FAR}$", re.IGNORECASE)
_NAMED: Final = re.compile(r"[^,;]*?(ADR-\d+(?:(?:,| and|, and| &)\s+ADR-\d+)*)")


class PythonImport(NamedTuple):
    level: int
    module: str
    names: tuple[str, ...]  # what `from` takes; empty for a plain import
    line: int


class JavaImport(NamedTuple):
    name: str  # the type it names, or a type nested in it
    line: int
    hides: str  # the simple name it gives a meaning in the file


class Written(NamedTuple):
    """A reference in a document, as it is written."""

    form: str  # "link", "path" or "name"
    text: str
    line: int


class State(NamedTuple):
    """The status a table or a record's own head gives a decision, in its words."""

    name: str  # its ID, or "" where it has none
    record: str  # the record a table links to, as written; "" for the page itself
    words: str
    line: int


class Replaced(NamedTuple):
    newer: str  # an ID, or the record a table links to where that has none
    older: str
    words: str
    line: int
    sure: bool = True  # False where the words speak of a replacement and do not plainly state this one


class Delivered(NamedTuple):
    name: str
    commit: str
    words: str
    line: int


@dataclass(frozen=True, slots=True)
class Facts:
    lines: int = 0
    parsed: bool = True
    words: frozenset[str] = frozenset()  # every word of a file that does not parse, which can then still be ruled out
    imports: tuple[PythonImport, ...] = ()
    binds: frozenset[str] = frozenset()  # the names a package's own code gives a meaning
    package: str | None = None
    package_line: int = 0
    types: tuple[str, ...] = ()
    java_imports: tuple[JavaImport, ...] = ()
    wide: tuple[str, ...] = ()  # the packages and types a `.*` import takes everything from
    uses: tuple[tuple[str, int], ...] = ()  # the simple type names nothing in the file explains
    headings: tuple[tuple[int, str], ...] = ()
    written: tuple[Written, ...] = ()
    name: str = ""  # the decision its first heading names
    states: tuple[State, ...] = ()
    replaced: tuple[Replaced, ...] = ()
    delivered: tuple[Delivered, ...] = ()
    mentions: tuple[tuple[str, int], ...] = ()


class Link(NamedTuple):
    kind: str
    source: str
    target: str
    line: int
    also: str = ""  # the package file, there or not, that does not give the name another meaning


@dataclass(frozen=True)
class Links:
    all: tuple[Link, ...] = ()
    forward: Mapping[str, tuple[Link, ...]] = field(default_factory=dict)
    back: Mapping[str, tuple[Link, ...]] = field(default_factory=dict)
    unsure: Mapping[tuple[str, str], int] = field(default_factory=dict)  # by kind and file or folder: references that may mean it
    open: Mapping[tuple[str, str], int] = field(
        default_factory=dict
    )  # by kind and file: those in it that mean the project, but not one file
    unread: tuple[str, ...] = ()  # files that do not parse


def folder(path: str) -> str:
    return path.rpartition("/")[0]


def is_test(path: str) -> bool:
    """By where a file is and what it is called, as its language's usual test tools find it."""
    *folders, name = path.split("/")
    stem = name.partition(".")[0]
    if name.endswith(".py"):
        return stem.startswith("test_") or stem.endswith("_test") or not {"test", "tests"}.isdisjoint(folders)
    if name.endswith(".java"):
        return stem.startswith("Test") or stem.endswith("Test") or "/src/test/java/" in f"/{path}"
    return False


def _python(data: bytes) -> Facts:
    tree = ast.parse(data)
    imports: list[PythonImport] = []
    binds: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports += [PythonImport(0, alias.name, (), node.lineno) for alias in node.names]
            binds |= {alias.asname or alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            imports.append(PythonImport(node.level, node.module or "", tuple(alias.name for alias in node.names), node.lineno))
            binds |= {alias.asname or alias.name for alias in node.names}
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Store):
                binds.add(node.id)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            binds.add(node.name)
    return Facts(imports=tuple(sorted(imports, key=lambda one: one.line)), binds=frozenset(binds))


@cache
def _java_tools() -> tuple[Any, Any, Any]:
    import tree_sitter  # noqa: PLC0415 - the optional memory packages, needed only for a Java file
    import tree_sitter_java  # noqa: PLC0415

    language = tree_sitter.Language(tree_sitter_java.language())
    return tree_sitter, language, tree_sitter.Query(language, _JAVA_QUERY)


def _java(data: bytes) -> Facts | None:
    tree_sitter, language, query = _java_tools()
    root, place = tree_sitter.Parser(language).parse(data).root_node, attrgetter("start_byte")
    if root.has_error:
        return None
    found: Mapping[str, Sequence[Any]] = tree_sitter.QueryCursor(query).captures(root)

    def text(node: Any) -> str:
        return data[node.start_byte : node.end_byte].decode()

    def name_in(node: Any) -> Any:
        return next(child for child in node.named_children if child.type in {"scoped_identifier", "identifier"})

    def spelled(node: Any) -> str:
        return "".join(text(name_in(node)).split())

    imports: list[JavaImport] = []
    wide: list[str] = []
    for node in sorted(found.get("import", ()), key=place):  # the parser tells what it found in no fixed order
        name, line, inside = spelled(node), node.start_point[0] + 1, {child.type for child in node.children}
        if "asterisk" in inside:
            if "static" in inside:  # names the type itself
                imports.append(JavaImport(name, line, ""))
            else:
                wide.append(name)
        else:  # a static import names a type's member, which may be a type too
            imports.append(JavaImport(name.rpartition(".")[0] if "static" in inside else name, line, name.rpartition(".")[2]))
    hidden = {text(node) for node in found.get("own", ())} | {one.hides for one in imports}
    variables = {text(node) for node in found.get("variable", ())}
    inner = {node.start_byte for node in found.get("inner", ())}
    first: dict[str, int] = {}
    for capture, taken in (("use", hidden), ("value", hidden | variables)):
        for node in found.get(capture, ()):
            name = text(node)
            if name[:1].isupper() and name not in taken and node.start_byte not in inner:
                first[name] = min(node.start_point[0] + 1, first.get(name, node.start_point[0] + 1))
    package = next(iter(found.get("package", ())), None)
    return Facts(
        package=None if package is None else spelled(package),
        package_line=0 if package is None else name_in(package).start_point[0] + 1,  # annotations may stand above it
        types=tuple(text(node) for node in sorted(found.get("top", ()), key=place)),
        java_imports=tuple(imports),
        wide=tuple(wide),
        uses=tuple(sorted(first.items(), key=lambda one: (one[1], one[0]))),
    )


def reads_as(text: str) -> str:
    """Markdown as it reads: a link is its words, and emphasis and code marks are gone."""
    return re.sub(r"[*`]+", "", _SPELLED_LINK.sub(r"\1", text)).strip()


def _replaced(owner: str, sentence: str, line: int) -> Iterator[Replaced]:
    """Who replaces whom in one sentence. ``owner`` is the decision it is about where it names no other. Words that speak of a replacement and
    of another decision, and do not plainly state who replaces whom, are told as unsure of both."""
    verbs = list(_REPLACES.finditer(sentence))
    known: set[str] = set()
    for number, verb in enumerate(verbs):
        before = sentence[verbs[number - 1].end() if number else 0 : verb.start()]
        after = sentence[verb.end() : verbs[number + 1].start() if number + 1 < len(verbs) else None]
        named = _NAMED.match(after)
        others = DECISION.findall(named[1]) if named is not None else []
        subject = (_OWNED if verb[2] else _SUBJECT).search(before)
        plain = subject is None and DECISION.search(before) is None and (verb[2] or _UNSAID.search(before) is not None)
        one = subject[1] if subject is not None else owner if plain else ""
        if not others and not verb[2] and subject is not None and re.match(r"\s+its\b", after):
            others = [owner]  # "ADR-9 replaces its target", said about the owner
        doubt = _DOUBT_BEFORE.search(sentence[: verb.start()]) or _DOUBT_BEHIND.search(_NEXT_CLAUSE.split(after, maxsplit=1)[0])
        sure = [] if doubt or not one or not (verb[1] or verb[2]) else [other for other in others if other != one]
        for other in sure:
            newer, older = (other, one) if verb[2] else (one, other)
            yield Replaced(newer, older, sentence, line)
        known.update(sure, [one] if sure else ())
        if not sure:
            spoken = [name for name in DECISION.findall(after) if name != owner] or DECISION.findall(before)
            yield from (Replaced(owner, name, sentence, line, sure=False) for name in spoken if name != owner and name not in known)


def _sayings(lines: Sequence[str], first: int, stop: re.Pattern[str]) -> Iterator[tuple[str, int]]:
    """Each sentence of a paragraph as it reads, with the line it begins on."""
    begins: list[int] = []
    text = ""
    for line in lines:
        begins.append(len(text))
        text += reads_as(line) + " "
    at = 0
    for sentence in stop.split(text.rstrip()):
        at = text.index(sentence, at)
        yield sentence.strip(), first + bisect_right(begins, at) - 1
        at += len(sentence)


def _decisions(lines: Sequence[str], headings: Sequence[tuple[int, str]]) -> dict[str, Any]:
    title = next((words for _line, words in headings), "")
    named = DECISION.match(title)
    name = named[0] if named is not None else ""
    body = next((line for line, _words in headings[1:]), len(lines) + 1)  # a record's head ends at its second heading
    states: list[State] = []
    replaced: list[Replaced] = []
    delivered: list[Delivered] = []
    columns: tuple[int, int] | None = None
    number = 1
    while number <= len(lines):
        line = lines[number - 1]
        first = number
        number += 1
        if line.lstrip().startswith("|"):
            cells = [cell.strip() for cell in _CELL.split(line.strip().strip("|"))]
            if number <= len(lines) and _RULE.fullmatch(lines[number - 1].strip()):
                header = [reads_as(cell) for cell in cells]
                key = next((one for one in ("ADR", "Decision") if one in header), None)
                columns = (header.index(key), header.index("Status")) if key is not None and "Status" in header else None
                continue
            record = _LINK.search(cells[columns[0]]) if columns is not None and len(cells) > max(columns) else None
            if columns is not None and record is not None and not _SCHEME.match(record[1]):
                file = record[1].strip("<>").partition("#")[0]
                own = DECISION.match(file.rpartition("/")[2]) or DECISION.match(reads_as(cells[columns[0]]))
                states.append(State(own[0] if own is not None else "", file, reads_as(cells[columns[1]]), first))
                for cell in cells:
                    for sentence, _line in _sayings([cell], first, _CLAUSE):
                        replaced += _replaced(own[0] if own is not None else file, sentence.rstrip(".;"), first)
            for cell in cells:
                sayings = _sayings([cell], first, _STOP)
                delivered += [
                    Delivered(said[1], said[2], one, first) for one, _line in sayings if (said := _DELIVERY.fullmatch(one)) is not None
                ]
            continue
        columns = None
        if not line.strip():
            continue
        if first < body and not states and (status := _STATUS.fullmatch(line)) is not None:
            states.append(State(name, "", reads_as(status[1]), first))
        while number <= len(lines) and lines[number - 1].strip() and not lines[number - 1].lstrip().startswith(("|", "#", "- ", "* ")):
            number += 1  # the rest of the paragraph
        paragraph = lines[first - 1 : number - 1]
        if first < body and name and not line.startswith("#"):
            for sentence, at in _sayings(paragraph, first, _CLAUSE):
                replaced += _replaced(name, sentence.rstrip(".;"), at)
        sayings = _sayings(paragraph, first, _STOP)
        delivered += [Delivered(said[1], said[2], one, at) for one, at in sayings if (said := _DELIVERY.fullmatch(one)) is not None]
    return {"name": name, "states": tuple(states), "replaced": tuple(dict.fromkeys(replaced)), "delivered": tuple(delivered)}


def _stated(lines: Iterable[str]) -> list[str]:
    """The lines without what a document only quotes or hides: fenced blocks, block quotes and comments are left blank in their place."""
    kept: list[str] = []
    fence = hidden = ""
    quoted = False
    for line in lines:
        mark = _FENCE.match(line)
        if fence:
            fence = "" if mark is not None and mark[1].startswith(fence) else fence
            kept.append("")
            continue
        if hidden:
            before, end, rest = line.partition("-->")
            hidden = "" if end or (hidden == "words" and not line.strip()) else hidden
            line = " " * len(before + end) + rest
        elif mark is not None:
            fence, line = mark[1], ""
        quoted = _QUOTE.match(line) is not None or (quoted and bool(line.strip()) and _BLOCK.match(line) is None)
        if quoted:
            line = ""  # so is what goes on below a quote without its mark
        line = _COMMENT.sub(lambda match: " " * len(match[0]), line)
        if "<!--" in line:  # a line that begins with it hides all up to its end, any other no more than its paragraph
            before = line.partition("<!--")[0]
            hidden, line = "words" if before.strip() else "block", before
        kept.append(line)
    return kept


def _markdown(text: str) -> Facts:
    written: list[Written] = []
    mentions: dict[str, int] = {}
    lines = [line.rstrip("\r") for line in text.split("\n")]
    stated = _stated(lines)
    headings = [
        (number, reads_as(heading[2])) for number, line in enumerate(stated, start=1) if (heading := _HEADING.match(line)) is not None
    ]
    for number, line in enumerate(lines, start=1):
        for match in _MENTION.finditer(line):
            mentions.setdefault(match[0], number)
        links = [match for pattern in (_LINK, _REFERENCE) for match in pattern.finditer(line)]
        written += [Written("link", match[1].strip("<>"), number) for match in links]
        for match in links:  # a link's address is not a path from the root as well
            line = f"{line[: match.start(1)]}{' ' * len(match[1])}{line[match.end(1) :]}"
        for match in _PATH.finditer(line):
            word = match[0].rstrip(".")
            if "/" in word or "." in word:
                written.append(Written("name" if _DOTTED.fullmatch(word) else "path", word.removeprefix("./"), number))
    return Facts(
        headings=tuple(headings), written=tuple(dict.fromkeys(written)), mentions=tuple(mentions.items()), **_decisions(stated, headings)
    )


def read_facts(path: str, data: bytes) -> Facts | None:
    """What the file says of others, or None where its kind has no reader. Whatever it holds, reading it raises nothing."""
    suffix = PurePosixPath(path).suffix
    if suffix not in LANGUAGES:
        return None
    if suffix == ".java":
        _java_tools()  # a missing package or a broken query is no fault of the file's
    try:
        text = data.decode("utf-8")
        facts = _python(data) if suffix == ".py" else _java(data) if suffix == ".java" else _markdown(text)
    except SyntaxError, ValueError, RecursionError, MemoryError:
        text, facts = data.decode("utf-8", "replace"), None
    if facts is None:
        facts = Facts(parsed=False, words=frozenset(_WORD.findall(text)))
    lines = data.count(b"\n") + (not data.endswith(b"\n") and bool(data))
    return Facts(**{name: getattr(facts, name) for name in Facts.__slots__} | {"lines": lines})


def _anchors(headings: Iterable[tuple[int, str]]) -> frozenset[str]:
    """The fragments a Markdown page gives its headings, the way GitHub spells them."""
    seen: Counter[str] = Counter()
    found = set()
    for _line, words in headings:
        slug = re.sub(r"[^\w\- ]", "", words.lower()).replace(" ", "-")
        found.add(f"{slug}-{seen[slug]}" if seen[slug] else slug)
        seen[slug] += 1
    return frozenset(found)


class _Project:
    """Who owns which name, from every file's facts. An owner of "" is in the project, but which file it is cannot be told."""

    def __init__(self, files: Mapping[str, Facts | None]) -> None:
        self.files = files
        self.path, self.kind = "", IMPORT  # of the references now being placed
        self.unsure: Counter[tuple[str, str]] = Counter()
        self.folders = {parent.as_posix() for path in files for parent in PurePosixPath(path).parents} - {"."}
        python = [path for path in files if path.endswith(".py")]
        self.python_folders = {parent.as_posix() for path in python for parent in PurePosixPath(path).parents} - {"."}
        self.packages = {folder(path) for path in python if path.rpartition("/")[2] == "__init__.py"}
        self.tops: dict[str, set[str]] = defaultdict(set)  # where a package of this name begins
        for package in self.packages:
            if folder(package) not in self.packages:
                self.tops[package.rpartition("/")[2]].add(folder(package))
        self.tails: dict[str, list[str]] = defaultdict(list)  # files and folders by their last name
        for path in (*files, *self.folders):
            self.tails[path.rpartition("/")[2]].append(path)
        self.types: dict[str, set[str]] = defaultdict(set)
        self.unreadable: set[str] = set()
        for path, facts in files.items():
            if facts is not None and path.endswith(".java"):
                if not facts.parsed:
                    self.unreadable.add(PurePosixPath(path).stem)
                for name in facts.types:
                    self.types[f"{facts.package}.{name}" if facts.package else name].add(path)

    def doubtful(self, meant: Iterable[str]) -> str:
        """Each of these is told that a reference may have meant it."""
        self.unsure.update((self.kind, one) for one in meant if one != self.path)
        return ""

    def one_of(self, found: Sequence[str]) -> str | None:
        """The only owner, if there is one."""
        return None if not found else found[0] if len(found) == 1 else self.doubtful(found)

    def near(self, bases: Iterable[str], parts: Sequence[str], names: Sequence[str] = ()) -> list[str]:
        """The files that an import of this module, or of these names in it, could mean from any of the folders."""
        stems = ["/".join(filter(None, (base, *parts, name))) for base in bases for name in ("", *names)]
        return [path for stem in stems for path in (f"{stem}.py", f"{stem}/__init__.py") if path in self.files]

    def module(self, base: str, parts: Sequence[str]) -> str | None:
        return self.one_of(self.near([base], parts))

    def bases(self, top: str, beside: str | None) -> set[str]:
        """Where a package or module of this name begins."""
        bases = set(self.tops.get(top, ()))
        for base in ("", "src"):
            stem = "/".join(filter(None, (base, top)))
            if f"{stem}.py" in self.files or stem in self.python_folders:
                bases.add(base)
        if beside is not None and beside not in self.packages and "/".join(filter(None, (beside, f"{top}.py"))) in self.files:
            bases.add(beside)
        return bases

    def base_of(self, bases: set[str], beside: str | None) -> str | None:
        """The one that counts: the root or `src`, or the folder of a script that imports a file beside it."""
        return next(iter(bases)) if len(bases) == 1 and bases <= {"", "src", beside} else None

    def python(self, path: str, facts: Facts) -> Iterator[tuple[str, int, str]]:
        here = folder(path)
        for level, module, names, line in facts.imports:
            parts = module.split(".") if module else []
            bases = set() if level else self.bases(parts[0], here)
            if level:
                chain = [here]
                for _ in range(level - 1):
                    chain.append(folder(chain[-1]))
                base = chain[-1] if self.packages.issuperset(chain) else None
                bases = {chain[-1]}
            else:
                base = self.base_of(bases, here)
            if base is None:
                if bases:
                    yield self.doubtful(self.near(bases, parts, names)), line, ""
                continue
            target = self.module(base, parts)
            if target is not None:
                yield target, line, ""
            within = "/".join(filter(None, (base, *parts)))
            own = self.files.get(f"{within}/__init__.py")
            if target is not None and target != f"{within}/__init__.py":
                continue  # two files of that name, or a module, which holds no others
            for name in names:
                if target is None or (own is not None and own.parsed and name not in own.binds and "*" not in own.binds):
                    submodule = self.module(within, [name])
                    if submodule is not None:
                        yield submodule, line, f"{within}/__init__.py"

    def java_owner(self, name: str) -> str | None:
        while name:
            owners = self.types.get(name, ())
            if name.rpartition(".")[2] in self.unreadable:
                return self.doubtful(owners)  # that file may declare this type too
            if owners:
                [owner, *others] = owners
                usual, facts = _JAVA_FOLDER.search(folder(owner)), self.files[owner]
                alone = (
                    not others and usual is not None and facts is not None and (usual[1] or "").replace("/", ".") == (facts.package or "")
                )
                return owner if alone else self.doubtful(owners)
            name = name.rpartition(".")[0]  # a nested type belongs to its enclosing type's file
        return None

    def java_wide(self, facts: Facts) -> Iterator[set[str]]:
        """For each `.*` import, the files whose types the names in this file may come from."""
        own = f"{facts.package}." if facts.package else ""
        for wide in facts.wide:
            taken = {name for name, _line in facts.uses if f"{own}{name}" not in self.types}  # JLS 6.4.1: its own package's type wins
            yield set().union(self.types.get(wide, ()), *(self.types.get(f"{wide}.{name}", ()) for name in taken))

    def document(self, path: str, one: Written) -> str | None:
        if one.form == "link":
            return self._local(path, one.text)
        bare = one.text.rstrip("/")
        if "/" in one.text:
            return bare if bare in self.files or bare in self.folders else self.like(bare)
        if bare in self.files:
            return self.one_of(self.tails[bare])
        meant = self._qualified(bare) if one.form == "name" else None
        return self.like(bare) if meant is None else meant

    def like(self, words: str) -> str | None:
        """What a path that leads nowhere from the project's folder may mean: whatever has it as the end of its own path, or else the one
        file of that name."""
        tail = _UPWARD.sub("", words)
        owners = self.tails.get(tail.rpartition("/")[2], [])
        meant = [one for one in owners if one.endswith(f"/{tail}")] or (owners if len(owners) == 1 and owners[0] in self.files else [])
        return self.doubtful(meant) if meant else None

    def _local(self, path: str, address: str) -> str | None:
        place, _, fragment = address.partition("#")
        place = unquote(place.partition("?")[0])
        if _SCHEME.match(address) or not place:  # a heading or a query of the page itself
            return None
        target = posixpath.normpath(posixpath.join("" if place.startswith("/") else folder(path), place.lstrip("/")))
        if target not in self.files and target not in self.folders and "/" in place:
            target = place  # from the root, as an exact path is written anywhere else
        if target not in self.files and target not in self.folders:
            return self.like(place)
        if not fragment:
            return target
        facts, lines = self.files.get(target), _LINES.fullmatch(fragment)
        if facts is not None and target.endswith(MARKDOWN):
            there = unquote(fragment).lower() in _anchors(facts.headings)
        else:
            there = facts is not None and lines is not None and 0 < int(lines[1]) <= int(lines[2] or lines[1]) <= facts.lines
        return target if there else self.doubtful([target])

    def _qualified(self, name: str) -> str | None:
        parts = name.split(".")
        bases = self.bases(parts[0], None)
        base = self.base_of(bases, None)
        if base is not None:
            meant = self._member(base, parts)
        else:
            some = [one for place in bases if (one := self._member(place, parts))]
            meant = self.doubtful(some) if some else None
        return self.java_owner(name) if meant is None else meant

    def _member(self, base: str, parts: Sequence[str]) -> str | None:
        """The module of a dotted name that may go on to something in it."""
        for size in range(len(parts), 0, -1):
            target = self.module(base, parts[:size])
            if target is None:
                continue
            if not target:
                return ""
            facts, rest = self.files[target], parts[size:]
            known = facts is not None and bool(rest) and rest[0] in facts.binds
            return target if not rest or known or (size > 1 and not target.endswith("/__init__.py")) else None
        return None


def link(files: Mapping[str, Facts | None], check: Callable[[], None] = lambda: None, most: int | None = None) -> Links:
    """Every link that has one meaning, each pair once per kind, at the first line that says it. ``check`` runs for every file and may raise
    to stop. More than ``most`` links are an `OverflowError`."""
    project = _Project(files)
    found: dict[tuple[str, str, str], tuple[int, str]] = {}
    open_: Counter[tuple[str, str]] = Counter()

    def keep(kind: str, source: str, target: str | None, line: int, also: str = "") -> None:
        facts = files.get(target or "")
        if target == "":
            open_[kind, source] += 1
        elif target is not None and target != source and (facts is None or facts.lines):  # nothing in an empty file can be shown
            found.setdefault((kind, source, target), (line, also))
            if most is not None and len(found) > most:
                raise OverflowError(most)

    unread = []
    for path, facts in files.items():
        check()
        project.path = path
        if facts is None:
            continue
        if not facts.parsed:
            unread.append(path)
        elif path.endswith(".py"):
            project.kind = IMPORT
            for target, line, also in project.python(path, facts):
                keep(IMPORT, path, target, line, also)
        elif path.endswith(".java"):
            project.kind = IMPORT
            for one in facts.java_imports:
                keep(IMPORT, path, project.java_owner(one.name), one.line)
            for owners in project.java_wide(facts):
                if owners:
                    open_[IMPORT, path] += 1
                    project.unsure.update((IMPORT, owner) for owner in owners)
            project.kind = PACKAGE
            if facts.package:
                for name, line in facts.uses:
                    keep(
                        PACKAGE,
                        path,
                        project.java_owner(f"{facts.package}.{name}") if f"{facts.package}.{name}" in project.types else None,
                        line,
                    )
        else:
            project.kind = DOCUMENT
            for written in facts.written:
                keep(DOCUMENT, path, project.document(path, written), written.line)
    rows = tuple(
        sorted(
            (Link(*ends, *proof) for ends, proof in found.items()),
            key=lambda row: (row[1], row[3], row[2], row[0]),
        )
    )
    forward, back = defaultdict(list), defaultdict(list)
    for row in rows:
        check()
        forward[row.source].append(row)
        back[row.target].append(row)
    return Links(
        rows,
        {path: tuple(some) for path, some in forward.items()},
        {path: tuple(some) for path, some in back.items()},
        dict(project.unsure),
        dict(open_),
        tuple(unread),
    )
