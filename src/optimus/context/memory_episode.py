"""Plan 12.16 (M6) checked episodes: the host facts of one settled turn, screened before they may enter the plaintext archive.

The archive holds task history only: the branch and HEAD captured at the settlement handoff, the subject of that exact commit,
the relative paths a guarded WRITE or EDIT actually wrote, and the approved TESTs' typed results with labels taken from their
validated repository-relative targets. Never a memory item, its id or version, a prompt, raw source or raw tool output.

Every text field is screened: the file policy for paths, the persistence sanitizer, the injection scanner, the eight-token
source-overlap check against what the turn held in RAM, a ban on memory id and citation forms, and a whole-word match against
the statements the turn was served, ignoring case and punctuation (which catches a short one below the overlap threshold). An unsafe or uncheckable
summary field is left out; an unsafe or uncheckable checkpoint field (the branch) declines the whole archive row, while the
ordinary checkpoint still settles. This proves where each fact came from and which checks it passed; it cannot detect every
brief, paraphrased or unavailable source passage.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

MAX_PATHS: Final = 20
MAX_TESTS: Final = 20
MAX_TEXT: Final = 200  # characters per field
MAX_SUBJECT: Final = 120
_MEMORY_FORM: Final = re.compile(r"m-[0-9a-f]{16}|\[memory:", re.IGNORECASE)
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f]")
_WORD: Final = re.compile(r"\w+")  # Unicode word characters: a statement in any script has words
_BARE_FLAGS: Final = re.compile(r"-[qvxsl]+")  # pytest's short flags that take no value (as the TEST rule reads them)
_PATH: Final = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*/?")


@dataclass(frozen=True)
class EpisodeFacts:
    """What the settlement handoff captured, in RAM only: host facts plus the material the screening needs."""

    branch: str
    head: str  # 40 or 64 hex, or "" when it could not be read
    outcome: str
    paths: tuple[str, ...]  # relative paths a guarded WRITE or EDIT wrote, in order
    tests: tuple[tuple[str, str], ...]  # (validated relative target or "", "passed" | "failed" | "not run" | "not eligible")
    sources: tuple[str, ...] | None  # what the turn sent besides the user's words; None when more than could be kept
    served: tuple[str, ...] = field(default=())  # the statements of the memory the turn was served
    plan: str | None = None  # the approved plan's text: scanned for free text, not for the typed paths and labels it names


def capture(
    *,
    workspace: Path,
    outcome: str,
    tool_calls: Sequence[Any],
    plan_tests: Sequence[Sequence[str]] | None,
    sources: tuple[str, ...] | None,
    served: Sequence[str],
    plan: str | None = None,
) -> EpisodeFacts:
    """The settlement handoff's capture. File reads only (no git process on the ACP event loop): the branch and HEAD come
    from the repository's own files; paths and results from the runner's typed facts, never from card text."""
    from optimus.context import memory_learning
    from optimus.context.memory_workspace import head_branch, head_commit

    head = head_commit(workspace)
    branch = head_branch(workspace)
    if head_commit(workspace) != head:
        head = ""  # HEAD moved while it was captured: an unstable capture names no commit, so the subject is omitted
    paths = tuple(dict.fromkeys(p for call in tool_calls if (p := getattr(call, "written_path", None))))[:MAX_PATHS]
    tests: list[tuple[str, str]] = []
    if plan_tests:
        found = memory_learning._by_ordinal(plan_tests, tool_calls) or {}
        for ordinal, argv in enumerate(plan_tests[:MAX_TESTS]):
            if argv[0] == "recipe":  # a native check (Plan 12.18): its result is a dependency report, not a test's
                continue
            call = found.get(ordinal)
            result = "not run" if call is None else (memory_learning.verdict(call) or "not eligible")
            tests.append((_target(argv), result))
    return EpisodeFacts(branch, head, outcome, paths, tuple(tests), sources, tuple(served), plan)


def _target(argv: Sequence[str]) -> str:
    """The TEST's first path-shaped repository-relative operand without its node id, or "" (shown by its ordinal). An option's
    value never becomes a label (`-c x`, `--rootdir x`, `--deselect x`): a token is an operand only after a bare flag, a
    `--opt=value` token, another operand or a bare `--`."""
    tokens, operands = list(argv), False
    for previous, token in zip(tokens, tokens[1:], strict=False):
        if token == "--" and not operands:
            operands = True
            continue
        operand = operands or (
            not token.startswith("-") and (not previous.startswith("-") or "=" in previous or bool(_BARE_FLAGS.fullmatch(previous)))
        )
        path = token.split("::", 1)[0]
        if operand and _PATH.fullmatch(path) and (path.endswith(".py") or "/" in path):
            return path
    return ""


def _words(text: str) -> str:
    """Word tokens joined by single spaces, padded, so containment is whole-word and ignores case, spacing and punctuation."""
    return " " + " ".join(_WORD.findall(text.casefold())) + " "


def _squeezed(text: str) -> str:
    """Word characters only, for scripts written without spaces (Codex CP2 review, F1): containment there is by characters."""
    return "".join(_WORD.findall(text.casefold()))


def _copies(text: str, served: str) -> bool:
    """Whether ``text`` holds the served statement verbatim, ignoring case, spacing and punctuation: whole words for a
    statement in ASCII, characters for any other (a statement in Japanese or Chinese has no spaces between its words)."""
    statement = _words(served)
    if not statement.strip():  # no word characters at all (an emoji-only statement): a literal match, ignoring case
        literal = served.strip().casefold()
        return bool(literal) and literal in text.casefold()
    return statement in _words(text) or (not served.isascii() and _squeezed(served) in _squeezed(text))


def safe(text: str, *, facts: EpisodeFacts, sanitize: Callable[[str], str], limit: int = MAX_TEXT, typed: bool = False) -> bool:
    """Whether one text field may be persisted. Missing scan material (no sources) is uncheckable, so unsafe. A `typed` field (a
    written path or a validated test target) is not scanned against the approved plan, which names those paths by design."""
    from optimus.context.memory_extraction import overlaps_source
    from optimus.guardrails.prompt_injection import ConfigTrustScanner, TrustScanSubject
    from optimus_security.sanitization import REDACTION_MASK

    if not text or len(text) > limit or _CONTROL.search(text) or _MEMORY_FORM.search(text):
        return False
    if facts.sources is None or REDACTION_MASK in text or sanitize(text) != text:
        return False
    if not ConfigTrustScanner().scan_text(text, subject=TrustScanSubject.TOOL_OUTPUT, source_path="memory-episode").allowed:
        return False
    if overlaps_source(text, facts.sources if typed or not facts.plan else (*facts.sources, facts.plan)):
        return False
    return not any(_copies(text, served) for served in facts.served)


def summarize(
    facts: EpisodeFacts, *, subject: str | None, workspace: Path, sanitize: Callable[[str], str], render: Callable[[str], str]
) -> dict[str, Any] | None:
    """The checked envelope sent with the checkpoint, or None when a checkpoint field is unsafe or uncheckable (the archive row
    is declined; the ordinary checkpoint still settles). Both the raw branch and its rendered form (`render`, the checkpoint's
    own identity form) are screened. Unsafe summary fields are left out; an unsafe label is shown by its ordinal."""
    from optimus.guardrails.file_policy import FilePolicy

    branch = render(facts.branch)
    if not (safe(facts.branch, facts=facts, sanitize=sanitize) and safe(branch, facts=facts, sanitize=sanitize)):
        return None
    admits = FilePolicy(workspace).name_admitter()
    paths = [p for p in facts.paths if admits(p) and safe(p, facts=facts, sanitize=sanitize, typed=True)]
    tests = [
        {
            "label": label if label and admits(label) and safe(label, facts=facts, sanitize=sanitize, typed=True) else f"TEST {n + 1}",
            "result": result,
        }
        for n, (label, result) in enumerate(facts.tests)
    ]
    envelope: dict[str, Any] = {"branch": branch, "head": facts.head, "outcome": render(facts.outcome), "paths": paths, "tests": tests}
    if subject is not None and facts.head and safe(subject, facts=facts, sanitize=sanitize, limit=MAX_SUBJECT):
        envelope["subject"] = subject
    return envelope
