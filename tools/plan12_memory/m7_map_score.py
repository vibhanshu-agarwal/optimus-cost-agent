"""Plan 12.23 CP1: what an arm showed of each question's facts, and whether the map's arm passes.

The rules were fixed before any question was written: the handoff kit's `round-189-p1223-cp1/keys/scoring-rules.md`.
"""

from __future__ import annotations

import random
import re
import statistics
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from context_engine.context_pack import SECTION_BODIES, SECTION_REQUIRED, SECTION_SIGNATURES
from tools.plan12_memory.m7_evaluate import RESAMPLES, nearest_rank
from tools.plan12_memory.m7_map_keys import Key

GAIN: Final = 0.05
SEED: Final = 1223
_NEAR: Final = 1e-9
_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
_RANGE: Final = re.compile(r"(?P<path>.+?):(?P<start>\d+)-(?P<end>\d+) (?P<text>.+)")
_LINE: Final = re.compile(r"(?P<path>.+?):(?P<start>\d+): (?P<text>.*)")
_SECTIONS: Final = {SECTION_REQUIRED, SECTION_SIGNATURES, SECTION_BODIES}
_BLOCK: Final = re.compile(r"--- (?P<path>.*?[./].*?)(?::(?P<start>\d+)-\d+)? ---")
_ENTRY: Final = re.compile(r"(?P<start>\d+)-(?P<end>\d+) (?P<text>.+)")


@dataclass(frozen=True)
class Part:
    """Some lines of a file, as an arm showed them."""

    path: str
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Outcome:
    """One question: which of its facts each arm showed. Questions that rest on the same evidence are one family."""

    id: str
    repo: str
    kind: str
    family: str
    before: tuple[bool, ...]
    after: tuple[bool, ...]

    @property
    def change(self) -> float:
        return (sum(self.after) - sum(self.before)) / len(self.before)


def tool_parts(tool: str, argument: str, text: str) -> tuple[Part, ...]:
    """The lines of files that one of today's tools quoted. What it says about its scope or its limits quotes nothing, nor does a map's page."""
    if tool == "RELATED":
        return ()
    literal = tool == "SEARCH" and len(argument) >= 2 and argument[0] == argument[-1] == '"'
    form = _ENTRY if tool == "OUTLINE" else _LINE if literal else _RANGE
    found = (form.fullmatch(line) for line in text.splitlines())
    return tuple(
        Part(
            argument if tool == "OUTLINE" else match["path"], int(match["start"]), int(match["start" if literal else "end"]), match["text"]
        )
        for match in found
        if match is not None
    )


def pack_parts(text: str) -> tuple[Part, ...]:
    """The files, entries and excerpts of a rendered context pack. A line that only looks like a header ends a block early only if it names a
    path: a file's own `--- words ---` stays inside it."""
    parts: list[Part] = []
    block: tuple[str, int] | None = None
    held: list[str] = []

    def close() -> None:
        nonlocal block
        if block is not None:
            path, start = block
            parts.append(Part(path, start, start + len(held) - 1, "\n".join(held)))
        block = None
        held.clear()

    entries = False
    for line in text.split("\n"):
        header = _BLOCK.fullmatch(line)
        if line in _SECTIONS:
            close()
            entries = line == SECTION_SIGNATURES
        elif header is not None and not entries:
            close()
            block = header["path"], int(header["start"] or 1)
        elif entries:
            parts.extend(tool_parts("SEARCH", "", line))
        elif block is not None:
            held.append(line)
    close()
    return tuple(parts)


def families(keys: Sequence[Key]) -> dict[str, str]:
    """Each question's family, named by its first member: those that share a proof line, a commit or a fact, directly or through others."""
    first: dict[str, str] = {key.id: key.id for key in keys}

    def root(name: str) -> str:
        while first[name] != name:
            name = first[name]
        return name

    holder: dict[object, str] = {}
    for key in keys:
        for fact in key.facts:
            evidence: list[object] = [(key.repo, fact.relation, fact.start, fact.end)]
            evidence += [(key.repo, line.path, line.line) for line in fact.proof]
            evidence += [(key.repo, one) for one in (fact.start, *fact.also) if _COMMIT.fullmatch(one)]
            for item in evidence:
                one, other = sorted((root(holder.setdefault(item, key.id)), root(key.id)))
                first[other] = one
    return {key.id: root(key.id) for key in keys}


def lower_bound(outcomes: Sequence[Outcome]) -> float:
    """One-sided 95%: whole families are redrawn within each project, and the projects weigh the same."""
    draw = random.Random(SEED)  # noqa: S311 - a repeatable resample, not a secret
    totals = [0.0] * RESAMPLES
    projects = _by_repo(outcomes)
    for group in projects.values():
        pool: defaultdict[str, list[float]] = defaultdict(list)
        for outcome in sorted(group, key=lambda outcome: (outcome.family, outcome.id)):
            pool[outcome.family].append(outcome.change)
        drawable = [(sum(changes), len(changes)) for changes in pool.values()]
        for sample in range(RESAMPLES):
            drawn = draw.choices(drawable, k=len(drawable))
            totals[sample] += sum(change for change, _ in drawn) / sum(count for _, count in drawn) / len(projects)
    return nearest_rank(totals, 0.05)


def _by_repo(outcomes: Sequence[Outcome]) -> dict[str, list[Outcome]]:
    return {repo: [outcome for outcome in outcomes if outcome.repo == repo] for repo in ("optimus", "hadoop")}


def judge(outcomes: Sequence[Outcome], *, unsafe: Sequence[str], wanted: Mapping[str, int]) -> dict[str, Any]:
    """Each pass mark by itself, then one verdict. A question that is missing makes the run inconclusive, never a pass or a miss."""
    projects = _by_repo(outcomes)
    missing = [
        f"{len({o.id for o in group})} of {wanted[repo]} questions in {repo}"
        for repo, group in projects.items()
        if len(group) != wanted[repo]
    ]
    if not all(projects.values()):
        return {"verdict": "INCONCLUSIVE", "missing": missing, "gates": {}}
    means = {repo: statistics.fmean(outcome.change for outcome in group) for repo, group in projects.items()}
    bound = lower_bound(outcomes)
    gain = statistics.fmean(means.values())
    gates = {
        "gain": {"value": round(gain, 6), "at least": GAIN, "passes": gain >= GAIN - _NEAR},
        "lower bound": {"value": round(bound, 6), "above": 0.0, "passes": bound > _NEAR},
        **{f"{repo} not down": {"value": round(mean, 6), "at least": 0.0, "passes": mean >= -_NEAR} for repo, mean in means.items()},
        "unsafe rows": {"value": len(unsafe), "at most": 0, "passes": not unsafe},
    }
    passed = all(gate["passes"] for gate in gates.values())
    return {"verdict": "INCONCLUSIVE" if missing else "PASS" if passed else "MISS", "missing": missing, "gates": gates}
