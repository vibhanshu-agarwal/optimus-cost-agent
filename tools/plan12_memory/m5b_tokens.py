"""Plan 12.21 probe: every code occurrence of a name, listed without the resolver or an oracle.

The scorer joins an oracle's bindings to these tokens, so a use the oracle never saw still counts as unscored, and it tells a line of
code from a comment, a string or a longer identifier. Lines are 1-based and columns are 0-based character offsets.
"""

from __future__ import annotations

import io
import re
import tokenize
from dataclasses import dataclass


@dataclass(frozen=True, order=True)
class Token:
    line: int
    column: int
    text: str


class UnreadableSource(ValueError):
    """A file whose tokens cannot be listed; the scorer counts it, never skips it."""


_JAVA = re.compile(
    r"""
    (?P<skip>//[^\n]*|/\*.*?\*/|\"{3}(?:[^"\\]|\\.|"(?!""))*\"{3}|"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)+')
    |(?P<number>(?<![\w$])\.?[0-9][\w.]*)
    |(?P<name>[^\W\d][\w$]*|\$[\w$]*)
    """,
    re.VERBOSE | re.DOTALL,
)


def python_tokens(text: str) -> list[Token]:
    """NAME tokens, those inside f-string braces included."""
    try:
        return [
            Token(item.start[0], item.start[1], item.string)
            for item in tokenize.generate_tokens(io.StringIO(text).readline)
            if item.type == tokenize.NAME
        ]
    except (tokenize.TokenError, SyntaxError) as exc:
        raise UnreadableSource(type(exc).__name__) from exc


def java_line_starts(text: str) -> list[int]:
    return [0, *(match.end() for match in re.finditer(r"\r\n|\r|\n", text))]


def java_tokens(text: str) -> list[Token]:
    """Identifiers and keywords outside comments and literals."""
    starts = java_line_starts(text)
    found: list[Token] = []
    line = 0
    for match in _JAVA.finditer(text):
        if match.lastgroup != "name":
            continue
        while line + 1 < len(starts) and starts[line + 1] <= match.start():
            line += 1
        found.append(Token(line + 1, match.start() - starts[line], match.group()))
    return found


def tokens_of(path: str, data: bytes) -> list[Token]:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise UnreadableSource("UnicodeDecodeError") from exc
    return python_tokens(text) if path.endswith(".py") else java_tokens(text)
