"""Plan 12.23 CP1, the free comparison: today's search and tools against the same with the project map.

Both arms make the same three calls and one more. Which calls is a fixed rule that reads the question and what the tools printed, never a key.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from context_engine.project_map import Page
from tools.plan12_memory.m7_map_score import tool_parts

_QUOTED: Final = re.compile(r"[`\"']([^`\"'\n]+)[`\"']")
_PATH: Final = re.compile(r"[\w.@+-]+(?:/[\w.@+-]+)+/?")
_FILE_NAME: Final = re.compile(r"(?<![\w./-])[\w-]+(?:\.[\w-]+)*\.\w+")
# A name no one writes in plain prose: joined words, or words joined by an underscore. A path or a file name is not one.
_IDENTIFIER: Final = re.compile(r"(?<![\w./-])(?:[A-Za-z]*[a-z0-9][A-Z]\w*|[A-Z]+[a-z]\w*[A-Z]\w*|\w*[A-Za-z0-9]_\w+)(?![\w/-]|\.\w)")


# What a listing prints between its first line and the end that is not a file: a folder, and what was left out.
_NO_FILE: Final = re.compile(r".+/ \(\d+ files\)|\.\.\. \d+ more (?:entries left out|lines left out by the size limit)")


@dataclass(frozen=True)
class Call:
    tool: str
    argument: str
    text: str
    page: Page | None = None  # what the map's page says, for RELATED: its text is never read for a fact


@dataclass(frozen=True)
class Arms:
    today: tuple[Call, ...]
    map: tuple[Call, ...]


def listed(call: Call) -> list[str]:
    """The files that a listing prints, as whole paths: it names its folder once and each file by its last part."""
    lines = call.text.split("\n")
    if call.tool != "LIST" or not lines[0].startswith("Scope: "):
        return []
    folder = call.argument.strip().replace("\\", "/").strip("/")
    first = "" if folder in {"", "."} else f"{folder}/"
    return [f"{first}{line}" for line in lines[1:] if not _NO_FILE.fullmatch(line)]


def _folder(path: str) -> str:
    return PurePosixPath(path).parent.as_posix()


def _named(prompt: str, known: Callable[[str], bool]) -> list[str]:
    """The paths the question spells out, in its order, that this keeps. Quotes may hold a path with a space."""
    spans = [(match.start(1), match[1]) for match in _QUOTED.finditer(prompt)] + [
        (match.start(), match[0]) for match in _PATH.finditer(prompt)
    ]
    names = (text.rstrip("/.") for _start, text in sorted(spans, key=lambda span: (span[0], -len(span[1]))))
    return [name for name in dict.fromkeys(names) if known(name)]


def arms(prompt: str, run: Callable[[str, str], str], admitted: Iterable[str], related: Callable[[str], Page]) -> Arms:
    files = frozenset(admitted)
    folders = frozenset(parent.as_posix() for path in files for parent in PurePosixPath(path).parents) - {"."}
    in_words = set(_FILE_NAME.findall(prompt))

    def call(tool: str, argument: str) -> Call:
        return Call(tool, argument, run(tool, argument))

    def shown(calls: Sequence[Call]) -> list[str]:
        """The admitted files these calls printed, in order, those the question calls by name first."""
        printed = (path for one in calls for path in (*(part.path for part in tool_parts(one.tool, one.argument, one.text)), *listed(one)))
        return sorted(dict.fromkeys(path for path in printed if path in files), key=lambda path: PurePosixPath(path).name not in in_words)

    search = call("SEARCH", " ".join(prompt.split()))
    found = shown([search])
    best = [*_named(prompt, files.__contains__), *found]
    outline = call("OUTLINE", best[0]) if best else Call("OUTLINE", "", "No file to outline.")
    folder = _folder(best[0]) if best else "."
    identifier = _IDENTIFIER.search(prompt)
    third = call("SYMBOLS", identifier[0]) if identifier else call("LIST", folder)
    shared = (search, outline, third)
    others = [path for path in dict.fromkeys(best) if path != outline.argument]
    if third.tool == "SYMBOLS":
        last = call("LIST", folder)
    else:
        last = call("OUTLINE", others[0]) if others else call("LIST", _folder(folder))
    seeds = [*_named(prompt, lambda name: name in files or name in folders), *shown(shared)]
    if not seeds:
        return Arms((*shared, last), (*shared, last))
    page = related(seeds[0])
    return Arms((*shared, last), (*shared, Call("RELATED", seeds[0], page.text, page)))
