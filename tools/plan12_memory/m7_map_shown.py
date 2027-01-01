"""Plan 12.23 CP1: whether what an arm was shown holds a fact, by the rule fixed before any question was written.

A fact is shown by its proof, a rendered part of the file that covers the line and holds its words, or by a statement that names both ends and
says the relation. The map states its rows, so those are read and never its page's text; what today's tools and the pack print is read line by
line. See `round-189-p1223-cp1/keys/scoring-rules.md` in the handoff kit, rules 1 to 3.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from pathlib import PurePosixPath
from typing import Final, NamedTuple

from context_engine.project_facts import DECISION
from context_engine.project_map import Page, Row
from tools.plan12_memory.m7_map_compare import Call, listed
from tools.plan12_memory.m7_map_keys import Fact, read_through
from tools.plan12_memory.m7_map_score import pack_parts, tool_parts

_SPOKEN: Final = 200  # of a longer proof line, only its first characters must be there
_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
_HASH: Final = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])")
# "abcdef012 did not refer to #12": denied of the commit itself, right behind it. A denial further on is of something else, and one with a
# capital begins what the commit is called.
_DENIED: Final = re.compile(rf"{_HASH.pattern}[`*_)\]\s]*(?:(?:does|did)(?:\s+not|n't)|never)\b")
_DOUBT: Final = re.compile(
    r"\b(?:not|never|no|none|nothing|nor|neither|cannot|without|if|unless|until|would|could|should|may|might|maybe|perhaps|possibly|probably)\b"
    r"|n't\b|\?",
    re.IGNORECASE,
)
_CLAUSE: Final = re.compile(r"[,;|]|[.!?](?=\s|$)")
_NEXT: Final = re.compile(rf"{_CLAUSE.pattern}|\s(?:and|but|or|yet|while|whereas)\s(?=(?:the\s)?(?:commit\s)?[`*_(\[]*{_HASH.pattern})")

# --- the map's rows -------------------------------------------------------------------------------------------------------------------------

_IMPORTS: Final = {"imports", "test imports"}
# A use of a type of the same package proves "imports" and "tests" too: the authors' brief defines them so, since Java needs no import there.
_KINDS: Final[Mapping[str, set[str]]] = {
    "imports": {*_IMPORTS, "names", "test names"},
    "tests": {*_IMPORTS, "names", "test names"},
    "depends": {*_IMPORTS, "test names", "relies on", "used by"},
    "names": {"document", "mentions"},
    "refers": {"document", "mentions"},
    "replaces": {"replaces"},
}
# The groups of a page that must all have found nothing, by the way the question goes and the relation that is missing. Each looks through the
# whole project. None looks for all that may refer to a decision, so no page says that nothing does.
_SPANS: Final[Mapping[tuple[str, str], set[str]]] = {
    ("structure", "imports"): {"imports"},
    ("structure", "names"): {"documents"},
    ("reverse", "imports"): {"imported by"},
    ("reverse", "tests"): {"tests"},
    ("relies-on", "depends"): {"relies on"},
    ("relies-on", "imports"): {"relies on"},
    ("used-by", "depends"): {"used by", "tests"},
    ("used-by", "imports"): {"used by", "tests"},
    ("used-by", "tests"): {"tests"},
    ("history", "names"): {"documents"},
    ("history", "commit"): {"commits"},
    ("history", "status"): {"status"},
    ("history", "replaces"): {"replaces"},
}


def _near(row: Row) -> dict[str, bool]:
    """What a row's link starts from, as its page prints it in full, and whether that is a file."""
    return {row.source: False, row.path: True} if row.kind == "used by" else {row.source: row.kind != "relies on"}


def _far(row: Row) -> dict[str, bool]:
    return (
        {row.target: False, row.words: True} if row.kind == "relies on" else {row.target: not row.words}
    )  # a folder's page gives its file


def _in(folder: str, ends: Mapping[str, bool]) -> bool:
    """Whether one of these is the folder or a file directly in it."""
    return any(PurePosixPath(end).parent.as_posix() == folder if is_file else end == folder for end, is_file in ends.items())


def _shows(fact: Fact, page: Page, side: str) -> bool:
    start, end, rows = fact.start, fact.end, [row for row in page.rows if row.kind in _KINDS.get(fact.relation, ())]
    commits = [row for row in page.rows if row.kind == "commit"]
    match fact.relation:
        case "none":
            wanted = _SPANS.get((side, start))
            return wanted is not None and end.removesuffix(f" {side}") in page.names and wanted <= {*page.nothing}
        case "member":
            return start in page.names or any(start in (*_near(row), *_far(row)) for row in page.rows)
        case "commit":
            return any(row.source in (start, *fact.also) and row.target == end for row in commits)
        case "refers" if _COMMIT.fullmatch(start):
            return any(row.source == start and _holds(row.words, end) for row in commits)
        case "status":
            told = (_plain(row.words) for row in page.rows if row.kind == "status" and row.source == start)
            return any(re.match(rf"{re.escape(_plain(end))}(?![\w-])", words) is not None and "?" not in words for words in told)
        case "depends":
            return any(_in(start, _near(row)) and _in(end, _far(row)) for row in rows)
        case _:  # a page may call its subject by its path or, where that is a decision's record, by the decision
            subject = page.names if end in page.names else (end,)
            return any(row.source == start and row.target in subject for row in rows)


def _plain(text: str) -> str:
    return re.sub(r"[*`_]", "", read_through(text)).strip().casefold()


# --- what today's tools and the pack print --------------------------------------------------------------------------------------------------


class _Way(NamedTuple):
    """How a line says a relation: what stands before and after the words, and whether the first of them is where the link starts."""

    form: re.Pattern[str]
    proves: frozenset[str]
    forward: bool


def _way(form: str, proves: str, *, forward: bool) -> _Way:
    return _Way(re.compile(form), frozenset(proves.split()), forward)


_WAYS: Final = (
    _way(r"(.+?) imports (.+)", "imports tests depends", forward=True),
    _way(r"(.+?) relies on (.+)", "imports depends", forward=True),
    _way(r"(.+?) is imported by (.+)", "imports tests depends", forward=False),
    _way(r"(.+?) is used by (.+)", "imports depends", forward=False),
    _way(r"(.+?) (?:names|mentions) (.+)", "names refers", forward=True),
    _way(r"(.+?) is named in (.+)", "names refers", forward=False),
    _way(r"(.+?) replaces (.+)", "replaces", forward=True),
)


def _holds(text: str, end: str, *, folder: bool = False) -> bool:
    """Whether the text names this path, decision or reference, and not a longer one that contains it."""
    path = "/" in end or PurePosixPath(end).suffix != ""
    after = r"(?![\w/-]|\.\w)" if path else r"(?!\w)"
    if re.search(rf"(?<![\w./-]){re.escape(end)}{after}", text) or (not path and re.search(rf"(?<!\w){re.escape(end)}{after}", text)):
        return True
    return folder and re.search(rf"(?<![\w./-]){re.escape(end)}/[^/\s,:()]+\.\w+(?![\w/-])", text) is not None


def _said(fact: Fact, line: str) -> bool:
    folder = fact.relation == "depends"
    for form, proves, forward in _WAYS:
        match = form.fullmatch(line)
        if match is not None and fact.relation in proves:
            start, end = match.groups() if forward else reversed(match.groups())
            if _holds(start, fact.start, folder=folder) and _holds(end, fact.end, folder=folder):
                return True
    return False


def _beside(line: str) -> list[str]:
    """The words that go with a commit: all of the line where it prints one, and where it prints several or denies something of one, only each
    one's own clause. After a denial the next commit begins a clause of its own."""
    if _DENIED.search(line):
        return _NEXT.split(line)
    return [line] if len({*_HASH.findall(line)}) < 2 else _CLAUSE.split(line)


def _prints(words: str, commits: Sequence[str]) -> bool:
    named, denied = (tuple(_HASH.findall(text)) for text in (words, " ".join(_DENIED.findall(words))))
    return any(commit.startswith(named) and not commit.startswith(denied) for commit in commits)


def _about(line: str, decision: str) -> bool:
    """Whether the line speaks of this decision, and not of another whose words name it."""
    first = DECISION.search(line)
    return _holds(line, decision) and (first is None or first[0] in DECISION.findall(decision))


def _stated(fact: Fact, text: str) -> bool:
    lines = text.splitlines()
    match fact.relation:
        case "none":
            return False  # none of these tools says that it looked everywhere and found nothing
        case "member":
            return _holds(text, fact.start)
        case "commit":
            commits = (fact.start, *fact.also)
            return any(_prints(words, commits) and _holds(words, fact.end) for line in lines for words in _beside(line))
        case "refers" if _COMMIT.fullmatch(fact.start):
            return any(_prints(words, (fact.start,)) and _holds(words, fact.end) for line in lines for words in _beside(line))
        case "status":
            words = fact.end.casefold()
            told = [line for line in lines if "status" in line and not _DOUBT.search(line)]
            return any(_about(line, fact.start) and words in read_through(line).casefold() for line in told)
        case _:
            return any(_said(fact, line) for line in lines if not _DOUBT.search(line))


def shown(fact: Fact, calls: Sequence[Call], pack: str, side: str = "") -> bool:
    """``side`` is the way the question goes, `Key.side`: an absence is shown only where all that the question spans was looked through."""
    others = [call for call in calls if call.tool != "RELATED"]
    parts = [*pack_parts(pack), *(part for call in others for part in tool_parts(call.tool, call.argument, call.text))]
    proved = any(
        part.path == line.path and part.start <= line.line <= part.end and line.text[:_SPOKEN] in part.text
        for line in fact.proof
        for part in parts
    )
    texts = (pack, *(call.text for call in others), *("\n".join(listed(call)) for call in others))
    pages = (call.page for call in calls if call.page is not None)
    return proved or any(_stated(fact, text) for text in texts) or any(_shows(fact, page, side) for page in pages)


def named(fact: Fact, calls: Sequence[Call], pack: str) -> bool:
    """The looser count reported beside the score: the answer's end stands somewhere, whatever is said about it."""
    text = "\n".join((pack, *(call.text for call in calls), *(path for call in calls for path in listed(call)))).casefold()
    return any(name.casefold() in text for name in (fact.found, *fact.aliases) if name)
