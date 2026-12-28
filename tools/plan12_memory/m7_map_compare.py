"""Plan 12.23 CP1, the free comparison: today's search and tools against the same with the project map.

Both arms make the same three calls and one more. Which calls is a fixed rule that reads the question and what the tools printed, never a key.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Final

from tools.plan12_memory.m7_map_score import tool_parts

_QUOTED: Final = re.compile(r"[`\"']([^`\"'\n]+)[`\"']")
_PATH: Final = re.compile(r"[\w.@+-]+(?:/[\w.@+-]+)+/?")
_FILE_NAME: Final = re.compile(r"(?<![\w./-])[\w-]+(?:\.[\w-]+)*\.\w+")
# A name no one writes in plain prose: joined words, or words joined by an underscore. A path or a file name is not one.
_IDENTIFIER: Final = re.compile(r"(?<![\w./-])(?:[A-Za-z]*[a-z0-9][A-Z]\w*|[A-Z]+[a-z]\w*[A-Z]\w*|\w*[A-Za-z0-9]_\w+)(?![\w/-]|\.\w)")


@dataclass(frozen=True)
class Call:
    tool: str
    argument: str
    text: str


@dataclass(frozen=True)
class Arms:
    today: tuple[Call, ...]
    map: tuple[Call, ...]


def _folder(path: str) -> str:
    return PurePosixPath(path).parent.as_posix()


def _named(prompt: str, known: Callable[[str], bool]) -> list[str]:
    """The paths the question spells out, in its order, that this keeps. Quotes may hold a path with a space."""
    spans = [(match.start(1), match[1]) for match in _QUOTED.finditer(prompt)] + [
        (match.start(), match[0]) for match in _PATH.finditer(prompt)
    ]
    names = (text.rstrip("/.") for _start, text in sorted(spans, key=lambda span: (span[0], -len(span[1]))))
    return [name for name in dict.fromkeys(names) if known(name)]


def arms(prompt: str, run: Callable[[str, str], str], admitted: Iterable[str], related: Callable[[str], str]) -> Arms:
    files = frozenset(admitted)
    folders = frozenset(parent.as_posix() for path in files for parent in PurePosixPath(path).parents) - {"."}
    in_words = set(_FILE_NAME.findall(prompt))

    def call(tool: str, argument: str) -> Call:
        return Call(tool, argument, run(tool, argument))

    def shown(calls: Sequence[Call]) -> list[str]:
        """The admitted files these calls printed, in order, those the question calls by name first."""
        paths = dict.fromkeys(part.path for one in calls for part in tool_parts(one.tool, one.argument, one.text) if part.path in files)
        return sorted(paths, key=lambda path: PurePosixPath(path).name not in in_words)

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
    return Arms((*shared, last), (*shared, Call("RELATED", seeds[0], related(seeds[0])) if seeds else last))
