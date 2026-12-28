"""Plan 12.23 CP1: whether what an arm was shown holds a fact, by the rule fixed before any question was written.

A fact is shown by its proof, a rendered part of the file that covers the line and holds its words, or by a rendered line that names both ends and
says the relation. Both arms are read the same way. See `round-189-p1223-cp1/keys/scoring-rules.md` in the handoff kit, rules 1 to 3.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from pathlib import PurePosixPath
from typing import Final, NamedTuple

from tools.plan12_memory.m7_map_compare import Call
from tools.plan12_memory.m7_map_keys import Fact, read_through
from tools.plan12_memory.m7_map_score import pack_parts, tool_parts

_SPOKEN: Final = 200  # of a longer proof line, only its first characters must be there
_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
_HASH: Final = re.compile(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])")
_CHANGED: Final = re.compile(r"Commits that changed (?!files of )(.+), newest first:")


class _Way(NamedTuple):
    """How a line says a relation: what stands before and after the words, and whether the first of them is where the link starts."""

    form: re.Pattern[str]
    proves: frozenset[str]
    forward: bool


def _way(form: str, proves: str, *, forward: bool) -> _Way:
    return _Way(re.compile(form), frozenset(proves.split()), forward)


# A use of a type of the same package proves "imports" and "tests" too: the authors' brief defines them so, since Java needs no import there.
_WAYS: Final = (
    _way(r"(.+?) imports (.+)", "imports tests depends", forward=True),
    _way(r"(.+?) names, as same-package candidates, (.+)", "imports tests", forward=True),
    _way(r"(.+?) relies on (.+)", "imports depends", forward=True),
    _way(r"(.+?) is imported by (.+)", "imports tests depends", forward=False),
    _way(r"(.+?) is named, as a same-package candidate, by (.+)", "imports tests", forward=False),
    _way(r"(.+?) is used by (.+)", "imports depends", forward=False),
    _way(r"Files of (.+?) are imported or named by the tests (.+)", "tests depends", forward=False),
    _way(r"(.+?) (?:names|mentions) (.+)", "names refers", forward=True),
    _way(r"(.+?) is named in (.+)", "names refers", forward=False),
    _way(r"(.+?) replaces (.+)", "replaces", forward=True),
)
# What a page says when it found nothing, by the relation a question may ask about.
_NOTHING: Final = {
    "imports": ("No import of a project file was found in {}.", "No import of {} was found outside tests"),
    "tests": ("No test that imports or names {} was found", "No test that imports or names a file of {} was found"),
    "depends": ("No import of a file outside it was found in {}.", "No import of a file in {} was found outside it"),
    "names": ("No document that names {} was found", "No document that names {} or a file in it was found"),
    "commit": ("No commit that changed {} was found",),
    "status": ("No status was found for {}.",),
    "replaces": ("No statement that {} replaces a decision or is replaced was found.",),
}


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


def _commits(text: str) -> Iterator[tuple[str, str]]:
    """Each line that prints a commit, with the file whose list it stands in, or ""."""
    file = ""
    for line in text.splitlines():
        lead = _CHANGED.fullmatch(line)
        if lead is not None or not _HASH.search(line):
            file = lead[1] if lead is not None else ""
        else:
            yield line, file


def _prints(line: str, commits: Sequence[str]) -> bool:
    return any(commit.startswith(printed) for printed in _HASH.findall(line) for commit in commits)


def _stated(fact: Fact, text: str) -> bool:
    lines = text.splitlines()
    match fact.relation:
        case "none":
            return any(form.format(fact.end) in line for form in _NOTHING.get(fact.start, ()) for line in lines)
        case "member":
            return _holds(text, fact.start)
        case "commit":
            return any(
                _prints(line, (fact.start, *fact.also)) and (file == fact.end or _holds(line, fact.end)) for line, file in _commits(text)
            )
        case "refers" if _COMMIT.fullmatch(fact.start):
            return any(_prints(line, (fact.start,)) and _holds(line, fact.end) for line, _file in _commits(text))
        case "status":
            words = fact.end.casefold()
            return any("status" in line and _holds(line, fact.start) and words in read_through(line).casefold() for line in lines) or any(
                line.startswith("The record itself says") and fact.start in line and words in read_through(line).casefold()
                for line in lines
            )
        case _:
            return any(_said(fact, line) for line in lines)


def shown(fact: Fact, calls: Sequence[Call], pack: str) -> bool:
    parts = [*pack_parts(pack), *(part for call in calls for part in tool_parts(call.tool, call.argument, call.text))]
    proved = any(
        part.path == line.path and part.start <= line.line <= part.end and line.text[:_SPOKEN] in part.text
        for line in fact.proof
        for part in parts
    )
    return proved or any(_stated(fact, text) for text in (pack, *(call.text for call in calls)))


def named(fact: Fact, calls: Sequence[Call], pack: str) -> bool:
    """The looser count reported beside the score: the answer's end stands somewhere, whatever is said about it."""
    text = "\n".join((pack, *(call.text for call in calls))).casefold()
    return any(name.casefold() in text for name in (fact.found, *fact.aliases) if name)
