"""Plan 12.22 CP1 search evaluation: `python -m tools.plan12_memory.m7_evaluate --phase screen --manifest reports/plan12-memory-m7/manifest.json`.

Every question is asked of the real session over a real index of its own tree, through the real route, and scored on the pack the product
would send: today's (B), and the same with more one-line entries (E). `screen` compares them on the known questions and freezes E on a clear
gain, and `confirm` opens the sealed questions once, after everything that needs none of them. `memory` measures peak memory alone and opens
nothing. `delivery` sends the known questions through the product as it ships and compares that with what was frozen. No model call is possible: only this machine may be connected to, and the Gateway's upstream is an unroutable local address. Reports
carry counts, digests and question ids, never source text or a sealed question.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import random
import re
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, Final, Protocol
from unittest.mock import patch

from context_engine.code_index import parse_file, path_id
from context_engine.retrieval import Ranked
from optimus.context.context_budget import BudgetPolicy, legacy_budget
from optimus.context.memory_session import MemorySession
from optimus.context.memory_workspace import FastembedEmbedder
from optimus.context.shipped_policy import attachment_limits
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from optimus_model_policy.binding import trusted_snapshot
from tools.doc_paths import doc_path
from tools.plan12_memory import m1_scale
from tools.plan12_memory.contracts import GoldenCase
from tools.plan12_memory.m1_evaluate import CachedEmbedder, materialize, meets, parse_evidence
from tools.plan12_memory.m1_scale import _note
from tools.plan12_memory.m2b_evaluate import RESUME_SECONDS
from tools.plan12_memory.m7_delivery import (
    SESSION_PARTS,
    Measured,
    Product,
    measured_product,
    moved_by_upgrade,
    opened,
    other_turns,
    side,
    unlike,
)
from tools.plan12_memory.m7_probe import digest
from tools.plan12_memory.m7_search import FUSED_DEPTH, Held, Prepared, Profile, dropped, explicit, prepare

PLAN: Final = "2026-12-25-plan-12-22-memory-m7-probe-and-search-implementation_v2.md"
MODEL: Final = "anthropic/claude-haiku-5.5"
SETUPS: Final = {"B": 0, "E": 8192}  # what ships, and the tokens of one-line entries added to it
FROZEN: Final = BudgetPolicy("model-aware", 32_768, 19_660, 16_384, SETUPS["E"])  # E on Haiku 5.5 as measured, whatever ships now
REPOSITORIES: Final = ("java", "optimus")
PROFILES: Final = ("haiku", "legacy")
CASES: Final = {"screen": {"java": 12, "optimus": 87}, "confirm": {"java": 30, "optimus": 30}}
GAIN, FLOOR, LOST, BODY_LOST = 0.05, -0.02, 0.05, -0.02
FALLBACKS, WAIT_MS, MEMORY_MIB = 0.05, 200.0, 192.0
RESAMPLES, SEED = 20_000, 1222
_NEAR = 1e-9  # a mark met exactly is met, whatever the last binary digit says


@dataclass(frozen=True)
class Case:
    repo: str
    case_id: str
    cluster: str  # the historical change it was written from
    task: str
    snapshot: str
    required: Mapping[str, tuple[str, ...]]
    files: Mapping[str, str] = field(default_factory=dict)  # what the key was written against, by Git blob id


@dataclass(frozen=True)
class Seen:
    met: frozenset[str]
    body: frozenset[str]
    explicit: frozenset[str]  # met or not, what the task named itself


@dataclass(frozen=True)
class Pair:
    repo: str
    cluster: str
    case_id: str
    required: tuple[str, ...]
    before: Seen
    after: Seen


# --- the questions ----------------------------------------------------------------------------------------------------------


KEYS_SCHEMA: Final = "plan12-memory-m7.keys.v1"


def load_cases(path: Path, repo: str) -> list[Case]:
    """The new answer keys in their own short form, or a spent set in M1's."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    if payload.get("schema") == KEYS_SCHEMA:
        return [
            Case(
                repo,
                raw["id"],
                raw["change"].removeprefix("hex:"),
                raw["question"],
                "",  # always the pinned tree
                {f"R{number}": tuple(any_of) for number, any_of in enumerate(raw["evidence"], start=1)},
                {path: blob.removeprefix("hex:") for path, blob in raw["files"].items()},
            )
            for raw in payload["cases"]
        ]
    cases = []
    for case in map(GoldenCase.model_validate, payload["cases"]):
        change = re.search(r"\b[0-9a-f]{40}\b", case.provenance.source)
        cases.append(
            Case(
                repo,
                case.case_id,
                change.group() if change else case.family,
                next(item.text for item in case.inputs if item.actor == "user" and item.text),
                case.snapshot,
                {item.requirement_id: item.any_of for item in case.required_evidence},
            )
        )
    return cases


def _is_blob(data: bytes, identity: str) -> bool:
    """Git's own id for these bytes, as they are or with the line ends Git stores: a Windows checkout may have changed them."""
    return any(
        hashlib.sha1(b"blob %d\0" % len(text) + text, usedforsecurity=False).hexdigest() == identity
        for text in (data, data.replace(b"\r\n", b"\n"))
    )


def _given_away(task: str, evidence: str) -> list[str]:
    """Names from the answer that stand in the question. A plain word such as `close` proves nothing, so only names no one types by accident."""
    path, symbol = parse_evidence(evidence)
    names = [path, PurePosixPath(path).name, PurePosixPath(path).stem, *([symbol, symbol.rpartition(".")[2]] if symbol else [])]
    return [
        name
        for name in dict.fromkeys(names)
        if re.search(r"[_.]|[a-z][A-Z]", name) and re.search(rf"(?<![\w.]){re.escape(name)}(?!\w)", task)
    ]


def check_keys(cases: Sequence[Case], root: Path, *, spent: set[str], sealed: bool) -> list[str]:
    """What is wrong with these answer keys, checked against the tree they are scored on. A sealed set also has a size per question."""
    policy = FilePolicy(root)
    clusters = [case.cluster for case in cases]
    wrong: list[str] = []
    for case in cases:
        evidence = [item for any_of in case.required.values() for item in any_of]
        if case.cluster in spent:
            wrong.append(f"{case.case_id}: change {case.cluster} was used before")
        if clusters.count(case.cluster) > 1:
            wrong.append(f"{case.case_id}: change {case.cluster} has two cases")
        if sealed and not 2 <= len(case.required) <= 4:
            wrong.append(f"{case.case_id}: {len(case.required)} evidence items, not 2 to 4")
        if len(set(evidence)) < len(evidence):
            wrong.append(f"{case.case_id}: the same evidence twice")
        wrong += [f"{case.case_id}: the question gives away {name}" for item in evidence for name in _given_away(case.task, item)]
        for item in evidence:
            path, symbol = parse_evidence(item)
            decision, data = policy.read(path, purpose=FilePurpose.INDEX)
            if not decision.allowed or data is None:
                wrong.append(f"{case.case_id}: {path} is not there or not allowed")
                continue
            if path not in case.files:
                wrong.append(f"{case.case_id}: no recorded id for {path}")
            elif not _is_blob(data, case.files[path]):
                wrong.append(f"{case.case_id}: {path} is not the file the key was written against")
            if symbol is not None and symbol not in {record.symbol for record in parse_file(path, data).records}:
                wrong.append(f"{case.case_id}: {path} has no symbol {symbol}")
    return list(dict.fromkeys(wrong))


# --- one prepared turn ------------------------------------------------------------------------------------------------------


def seen(case: Case, prepared: Prepared) -> Seen:
    """Which requirements the model was shown, and which in full. A whole file shows everything in it; an outline proves nothing."""
    whole = {row.path for row in prepared.shown if row.disclosure == "required"}
    named_paths, named = explicit(case.task, prepared)
    met, body, named_here = set(), set(), set()
    for requirement, any_of in case.required.items():
        for evidence in any_of:
            path, symbol = parse_evidence(evidence)
            how = {row.disclosure for row in prepared.shown if meets(evidence, row.path, row.symbol)}
            if path in whole or how & {"body", "signature"}:
                met.add(requirement)
            if path in whole or "body" in how:
                body.add(requirement)
            if path in named_paths or (symbol is not None and named & {symbol, symbol.rpartition(".")[2]}):
                named_here.add(requirement)
    return Seen(frozenset(met), frozenset(body), frozenset(named_here))


def unsafe(prepared: Prepared, root: Path, *, epoch: int) -> list[str]:
    """Anything that must never be served: another generation, bytes that have moved on, or a file the policy refuses."""
    wrong = [] if prepared.epoch == epoch else [f"epoch: {prepared.epoch}, not {epoch}"]
    policy = FilePolicy(root)
    for path, file_hash in dict.fromkeys((row.path, row.file_hash) for row in prepared.shown):
        decision, data = policy.read(path, purpose=FilePurpose.AUTOMATIC)
        if not decision.allowed or data is None:
            wrong.append(f"denied: {path}")
        elif hashlib.sha256(data).hexdigest() != file_hash:
            wrong.append(f"stale: {path}")
    return wrong


def file_depths(case: Case, ranked: Sequence[Ranked]) -> dict[str, int | None]:
    """How many distinct files down the fused order each requirement's first file sits."""
    order = {path: place for place, path in enumerate(dict.fromkeys(item.hit.path for item in ranked), start=1)}
    return {
        requirement: min((order[path] for path in (parse_evidence(item)[0] for item in any_of) if path in order), default=None)
        for requirement, any_of in case.required.items()
    }


def nearest_rank(values: Sequence[float], share: float) -> float:
    return sorted(values)[max(math.ceil(share * len(values)), 1) - 1]


# --- the pass marks ---------------------------------------------------------------------------------------------------------


def _change(pair: Pair, what: Callable[[Seen], frozenset[str]]) -> float:
    return (len(what(pair.after)) - len(what(pair.before))) / len(pair.required)


def _met(result: Seen) -> frozenset[str]:
    return result.met


def _body(result: Seen) -> frozenset[str]:
    return result.body


def _by_repo(pairs: Sequence[Pair]) -> dict[str, list[Pair]]:
    return {repo: [pair for pair in pairs if pair.repo == repo] for repo in sorted({pair.repo for pair in pairs})}


def _pooled(stage: str, pairs: Sequence[Pair], what: Callable[[Seen], frozenset[str]] = _met) -> float:
    """Confirming weighs the repositories equally. Screening is the mean over every spent question, because Java has only twelve."""
    groups = _by_repo(pairs).values() if stage == "confirm" else [pairs]
    return statistics.fmean(statistics.fmean(_change(pair, what) for pair in group) for group in groups)


def _lost(pairs: Sequence[Pair]) -> int:
    return sum(len(pair.before.met - pair.after.met) for pair in pairs)


def lower_bound(pairs: Sequence[Pair]) -> float:
    """One-sided 95%: whole historical changes are redrawn within each repository, and the repositories weigh the same."""
    draw = random.Random(SEED)  # noqa: S311 - a repeatable resample, not a secret
    totals = [0.0] * RESAMPLES
    groups = _by_repo(pairs)
    for group in groups.values():
        clusters: dict[str, tuple[float, int]] = {}
        for pair in sorted(group, key=lambda pair: (pair.cluster, pair.case_id)):
            change, count = clusters.get(pair.cluster, (0.0, 0))
            clusters[pair.cluster] = change + _change(pair, _met), count + 1
        pool = list(clusters.values())
        for sample in range(RESAMPLES):
            drawn = draw.choices(pool, k=len(pool))
            totals[sample] += sum(change for change, _ in drawn) / sum(count for _, count in drawn) / len(groups)
    return nearest_rank(totals, 0.05)


Waits = Mapping[tuple[str, str], tuple[Sequence[float], Sequence[float]]]


def judge(
    stage: str,
    haiku: Sequence[Pair],
    legacy: Sequence[Pair],
    *,
    unsafe: Sequence[str],
    fallbacks: Mapping[tuple[str, str], float],
    waits: Waits,
    memory_mib: tuple[float, float] | None,
) -> dict[str, Any]:
    """Every pass mark on its own, then one verdict. Missing evidence is never a pass or a miss."""
    gates: dict[str, dict[str, Any]] = {}

    def gate(name: str, value: float, limit: float, *, at_least: bool = False) -> None:
        passes = value >= limit - _NEAR if at_least else value <= limit + _NEAR
        gates[name] = {"value": round(value, 6), "limit": limit, "passes": passes}

    gate("pooled gain", _pooled(stage, haiku), GAIN, at_least=True)
    if stage == "confirm":
        bound = lower_bound(haiku)
        gates["lower bound"] = {"value": round(bound, 6), "limit": 0.0, "passes": bound > _NEAR}
    for repo, group in _by_repo(haiku).items():
        floor = 0.0 if (stage, repo) == ("screen", "java") else FLOOR
        gate(f"gain in {repo}", statistics.fmean(_change(pair, _met) for pair in group), floor, at_least=True)
    gate("gain on the legacy profile", _pooled(stage, legacy), 0.0, at_least=True)
    for profile, pairs in zip(PROFILES, (haiku, legacy), strict=True):
        gate(f"required items lost ({profile})", _lost(pairs) / sum(len(pair.required) for pair in pairs), LOST)
        gate(f"bodies lost ({profile})", _pooled(stage, pairs, _body), BODY_LOST, at_least=True)
    gate("named by the task and lost", sum(len(p.before.explicit & p.before.met - p.after.met) for p in (*haiku, *legacy)), 0)
    gate("unsafe results", len(unsafe), 0)
    for (repo, profile), share in sorted(fallbacks.items()):
        gate(f"fallbacks in {repo} ({profile})", share, FALLBACKS)
    timed = {key: value for key, value in sorted(waits.items()) if value[0] and value[1]}
    for (repo, profile), (before, after) in timed.items():
        gate(f"wait in {repo} ({profile})", nearest_rank(after, 0.95) - nearest_rank(before, 0.95), WAIT_MS)
    every = [[value for pair in timed.values() for value in pair[side]] for side in (0, 1)]
    if timed:
        gate("wait overall", nearest_rank(every[1], 0.95) - nearest_rank(every[0], 0.95), WAIT_MS)
    if memory_mib is not None:
        gate("memory", memory_mib[1] - memory_mib[0], MEMORY_MIB)

    measured = {(repo, profile) for repo in REPOSITORIES for profile in PROFILES}
    missing = [
        f"{name} for {repo} ({profile})"
        for name, have in (("wait", timed), ("fallbacks", fallbacks))
        for repo, profile in sorted(measured - set(have))
    ]
    missing += ["memory"] if memory_mib is None else []
    for profile, pairs in zip(PROFILES, (haiku, legacy), strict=True):
        for repo, wanted in CASES[stage].items():
            ids = [pair.case_id for pair in pairs if pair.repo == repo]
            if len(ids) != wanted or len(set(ids)) != wanted:
                missing.append(f"{len(set(ids))} of {wanted} questions in {repo} ({profile})")
    passed = all(row["passes"] for row in gates.values())
    return {
        "verdict": "INCONCLUSIVE" if missing else "CLEAR GAIN" if passed else "NO CLEAR GAIN",
        "gates": gates,
        "missing": missing,
    }


# --- the run loop -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tree:
    repo: str
    root: Path
    storage: Any
    epoch: int
    session: Callable[
        ..., MemorySession
    ]  # a new one, as a launch makes it; `timed` leaves out the vector cache, `parts` are another version's


class Bench(Protocol):
    @property
    def profiles(self) -> Mapping[str, Profile]: ...
    def tree(self, repo: str, snapshot: str | None = None) -> Tree: ...
    def building(self, repo: str, work: Callable[[MemorySession], object]) -> None: ...
    def peak_mib(self, work: Callable[[], object]) -> float: ...


class Shipping(Bench, Protocol):
    product: Product
    measured: Measured


Rows = dict[str, dict[str, dict[str, dict[str, Any]]]]  # by profile, setup and question
PASSES: Final = 3
COLD_STARTS: Final = 5
OTHER_PROMPTS: Final = 5  # of the timing prompts, in each repository, for every kind of turn the questions do not cover


def _ready(tree: Tree, profile: Profile, **how: Any) -> MemorySession:
    """A session past its first turn: that one asks for the file list and goes without it."""
    session = tree.session(**how)
    prepare(session.turn(), "warm up", profile)
    if not session.wait_for_catalogue(120):
        raise RuntimeError(f"the file list of {tree.repo} was not read in time")
    return session


def _row(case: Case, prepared: Prepared, tree: Tree) -> dict[str, Any]:
    result = seen(case, prepared)
    return {
        "met": sorted(result.met),
        "body": sorted(result.body),
        "explicit": sorted(result.explicit),
        "tokens": prepared.tokens,
        "blocked": prepared.blocked,
        "retried": prepared.retried,
        "refused": prepared.refused,
        "unsafe": unsafe(prepared, tree.root, epoch=tree.epoch),
        "file_depth": file_depths(case, prepared.ranked[:FUSED_DEPTH]),
        "rank": _locus_ranks(case, prepared.ranked),
    }


def _by_tree(bench: Bench, cases: Sequence[Case]) -> Iterator[tuple[Tree, list[Case]]]:
    groups: dict[tuple[str, str], list[Case]] = {}
    for case in cases:
        groups.setdefault((case.repo, case.snapshot), []).append(case)
    for number, ((repo, snapshot), group) in enumerate(groups.items(), start=1):
        _note(f"tree {number}/{len(groups)}: {repo} {snapshot[:16] or 'pinned'}, {len(group)} questions")
        yield bench.tree(repo, snapshot or None), group


Ship = Callable[[Case, Tree, MemorySession, Held], Prepared]


def _ask(
    bench: Bench, cases: Sequence[Case], ready: Mapping[str, MemorySession] | None = None, ship: Ship | None = None
) -> tuple[Rows, list[str]]:
    """Every question with both packs, on one ranking each, and the requirements no search could meet. `ready` holds sessions on the pinned
    trees that are past their first turn. With `ship`, Haiku's larger result is what that sent, not what was prepared."""
    rows: Rows = {profile: {name: {} for name in SETUPS} for profile in bench.profiles}
    absent: list[str] = []
    for tree, group in _by_tree(bench, cases):
        session = (ready or {}).get(tree.repo) or _ready(tree, bench.profiles["legacy"])
        for case in group:
            absent += not_indexed(case, tree)
            held: Held = {}
            for key, profile in bench.profiles.items():
                both = {name: prepare(session.turn(), case.task, profile, extra, held) for name, extra in SETUPS.items()}
                if ship is not None and key == "haiku":
                    both["E"] = ship(case, tree, session, held)
                for name, prepared in both.items():
                    rows[key][name][case.case_id] = _row(case, prepared, tree)
                if not both["E"].retried:  # the smaller pack that is sent then may show less, and is scored on what it shows
                    rows[key]["E"][case.case_id]["unsafe"] += [f"dropped: {row}" for row in dropped(both["B"], both["E"])]
    return rows, absent


def not_indexed(case: Case, tree: Tree) -> list[str]:
    """Requirements whose evidence an exact lookup does not find: no search could, so such a question measures nothing."""

    def held(evidence: str) -> bool:
        path, symbol = parse_evidence(evidence)
        asked = {"mode": "path", "path_id": path_id(path)} if symbol is None else {"mode": "symbol", "symbol": symbol}
        return any(record["path"] == path for record in tree.storage.call("query", epoch=tree.epoch, k=100, **asked)["records"])

    return [f"{case.case_id}/{name}" for name, any_of in case.required.items() if not any(map(held, any_of))]


def _locus_ranks(case: Case, ranked: Sequence[Ranked]) -> dict[str, int | None]:
    return {
        name: next(
            (
                place
                for place, item in enumerate(ranked, start=1)
                if any(meets(evidence, item.hit.path, item.hit.symbol if item.hit.kind == "symbol" else None) for evidence in any_of)
            ),
            None,
        )
        for name, any_of in case.required.items()
    }


def _reach(rows: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """How deep the needed files and items sit in the shipped order, over all requirements."""
    depths = [depth for row in rows.values() for depth in row["file_depth"].values() if depth is not None]
    ranks = [rank for row in rows.values() for rank in row["rank"].values()]
    return {
        "file_depth": {str(depth): depths.count(depth) for depth in sorted(set(depths))},
        "within": {
            **{str(k): sum(rank is not None and rank <= k for rank in ranks) for k in (50, 100, 150)},
            "requirements": len(ranks),
        },
    }


def timings(session: MemorySession, prompts: Sequence[str], profile: Profile) -> dict[str, Any]:
    """Whole preparations, each prompt asked with both packs in turn, starting from a different one each time so neither is always first. A
    turn that went on without the index, or whose request had to be made smaller, is a fallback."""
    out: dict[str, Any] = {name: {"ms": [], "fallbacks": 0.0} for name in SETUPS}
    names = list(SETUPS)
    asked = list(prompts) * PASSES
    for turn, prompt in enumerate(asked):
        for name in (*names[turn % len(names) :], *names[: turn % len(names)]):
            prepared = prepare(session.turn(), prompt, profile, SETUPS[name])
            out[name]["ms"].append(prepared.total_ms)
            out[name]["fallbacks"] += (prepared.epoch is None or prepared.retried or prepared.refused) / len(asked)
    return out


def stale_control(tree: Tree, prompts: Sequence[str], profile: Profile) -> dict[str, Any]:
    """Change one file the shipped pack shows and hide another, after indexing: neither pack may serve either as it was."""
    session = _ready(tree, profile)
    ignore = tree.root / ".gitignore"
    for prompt in prompts:
        shown = list(dict.fromkeys(row.path for row in prepare(session.turn(), prompt, profile).shown))
        if len(shown) > 1:
            break
    else:
        return {"ran": False, "wrong": []}
    changed, hidden = tree.root / shown[0], shown[1]
    was, rules = changed.read_bytes(), ignore.read_bytes() if ignore.exists() else None
    try:
        changed.write_bytes(was + b"\n")
        ignore.write_bytes((rules or b"") + f"\n/{hidden}\n".encode())
        wrong = [
            f"{name}: {what}"
            for name, extra in SETUPS.items()
            for what in unsafe(prepare(session.turn(), prompt, profile, extra), tree.root, epoch=tree.epoch)
        ]
    finally:
        changed.write_bytes(was)
        if rules is None:
            ignore.unlink()
        else:
            ignore.write_bytes(rules)
    return {"ran": True, "wrong": wrong}


def _resources(bench: Bench, prompts: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """Waits, memory and the stale control on the pinned trees. First turns and turns during a build are recorded, not judged."""
    out: dict[str, Any] = {
        "warm": {},
        "first_turn_ms": {},
        "during_build_ms": {},
        "memory_mib": {},
        "stale_control": {"ran": True, "wrong": []},
    }
    legacy = bench.profiles["legacy"]
    for repo in REPOSITORIES:
        during: dict[str, list[float]] = {name: [] for name in SETUPS}

        def turns(session: MemorySession, repo: str = repo, during: dict[str, list[float]] = during) -> None:
            for name, extra in SETUPS.items():
                during[name].append(prepare(session.turn(), prompts[repo][0], legacy, extra).total_ms)

        bench.building(repo, turns)
        tree = bench.tree(repo)
        out["during_build_ms"][repo] = during
        out["first_turn_ms"][repo] = {
            name: [
                prepare(tree.session(timed=True).turn(), prompts[repo][n % len(prompts[repo])], legacy, extra).total_ms
                for n in range(COLD_STARTS)
            ]
            for name, extra in SETUPS.items()
        }
        session = _ready(tree, legacy, timed=True)
        out["warm"][repo] = {key: timings(session, prompts[repo], profile) for key, profile in bench.profiles.items()}
        _peaks(bench, session, prompts[repo], out["memory_mib"])
        control = stale_control(tree, prompts[repo], legacy)
        out["stale_control"]["ran"] &= control["ran"]
        out["stale_control"]["wrong"] += control["wrong"]
    return out


def _peaks(bench: Bench, session: MemorySession, prompts: Sequence[str], highest: dict[str, float]) -> None:
    """Each setup's highest peak so far, over every prompt on both profiles."""
    for name, extra in SETUPS.items():

        def work(extra: int = extra) -> None:
            for prompt in prompts:
                for profile in bench.profiles.values():
                    prepare(session.turn(), prompt, profile, extra)

        highest[name] = max(highest.get(name, 0.0), bench.peak_mib(work))


def memory(bench: Bench, prompts: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """The memory mark alone, on the pinned trees and known prompts: nothing is scored and no sealed file is read."""
    highest: dict[str, float] = {}
    for repo in REPOSITORIES:
        _peaks(bench, _ready(bench.tree(repo), bench.profiles["legacy"], timed=True), prompts[repo], highest)
    grew = highest["E"] - highest["B"]
    gate = {"value": round(grew, 3), "limit": MEMORY_MIB, "passes": grew <= MEMORY_MIB}
    return {"verdict": "PASS" if gate["passes"] else "MISS", "gates": {"memory": gate}, "missing": [], "memory_mib": highest}


def sample_while(read: Callable[[], int], work: Callable[[], object]) -> list[int]:
    """What `read` gave every 50 ms while `work` ran, and once at each end. A reading that fails fails the measurement."""
    done = threading.Event()

    def beside() -> list[int]:
        samples = []
        while not done.wait(0.05):
            samples.append(read())
        return samples

    first = read()
    with ThreadPoolExecutor(1) as pool:
        watching = pool.submit(beside)
        try:
            work()
        finally:
            done.set()
        return [first, *watching.result(), read()]


def _pairs(cases: Sequence[Case], before: Mapping[str, Any], after: Mapping[str, Any]) -> list[Pair]:
    def result(row: Mapping[str, Any]) -> Seen:
        return Seen(frozenset(row["met"]), frozenset(row["body"]), frozenset(row["explicit"]))

    return [
        Pair(case.repo, case.cluster, case.case_id, tuple(case.required), result(before[case.case_id]), result(after[case.case_id]))
        for case in cases
    ]


def _moved(pairs: Sequence[Pair]) -> dict[str, Any]:
    """Which requirements came and went, by question id, and each repository's own numbers behind the pooled marks."""

    def ids(some: Callable[[Pair], frozenset[str]]) -> list[str]:
        return sorted(f"{pair.case_id}/{name}" for pair in pairs for name in some(pair))

    return {
        "added": ids(lambda pair: pair.after.met - pair.before.met),
        "displaced": ids(lambda pair: pair.before.met - pair.after.met),
        "body_added": ids(lambda pair: pair.after.body - pair.before.body),
        "body_lost": ids(lambda pair: pair.before.body - pair.after.body),
        "by_repo": {
            repo: {
                "requirements": sum(len(pair.required) for pair in group),
                "shown": [sum(len(pair.before.met) for pair in group), sum(len(pair.after.met) for pair in group)],
                "in_full": [sum(len(pair.before.body) for pair in group), sum(len(pair.after.body) for pair in group)],
                "gain": round(statistics.fmean(_change(pair, _met) for pair in group), 6),
                "body_gain": round(statistics.fmean(_change(pair, _body) for pair in group), 6),
                "lost_share": round(_lost(group) / sum(len(pair.required) for pair in group), 6),
            }
            for repo, group in _by_repo(pairs).items()
        },
    }


def _cost(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, float]:
    """The estimator counts high on purpose, so the price is an upper bound."""
    added = statistics.fmean(after[case]["tokens"] - before[case]["tokens"] for case in before)
    snapshot = trusted_snapshot()
    assert snapshot is not None
    price = float(snapshot.policy.models[MODEL].prices.input_usd_per_million)
    return {"added_tokens": round(added, 1), "added_usd_per_request_at_most": round(max(added, 0.0) * price / 1_000_000, 6)}


def _left_open(result: dict[str, Any], what: str) -> None:
    result["missing"].append(what)
    result["verdict"] = "INCONCLUSIVE"


def _compare(stage: str, cases: Sequence[Case], asked: tuple[Rows, list[str]], resources: Mapping[str, Any]) -> dict[str, Any]:
    rows, absent = asked
    pairs = {profile: _pairs(cases, rows[profile]["B"], rows[profile]["E"]) for profile in PROFILES}
    warm = {(repo, profile): resources["warm"][repo][profile] for repo in REPOSITORIES for profile in PROFILES}
    control = resources["stale_control"]
    result = judge(
        stage,
        pairs["haiku"],
        pairs["legacy"],
        unsafe=[
            *(what for profile in PROFILES for row in rows[profile]["E"].values() for what in row["unsafe"]),
            *(what for what in control["wrong"] if what.startswith("E: ")),
        ],
        fallbacks={key: row["E"]["fallbacks"] for key, row in warm.items()},
        waits={key: (row["B"]["ms"], row["E"]["ms"]) for key, row in warm.items()},
        memory_mib=(resources["memory_mib"]["B"], resources["memory_mib"]["E"]),
    )
    if not control["ran"]:
        _left_open(result, "the stale control")
    for evidence in absent:
        _left_open(result, f"{evidence} in the index")
    return {
        **result,
        "moved": {profile: _moved(pairs[profile]) for profile in PROFILES},
        "cost": {profile: _cost(rows[profile]["B"], rows[profile]["E"]) for profile in PROFILES},
        "turns": {
            profile: {
                name: {what: sum(bool(row[what]) for row in by_case.values()) for what in ("retried", "refused", "blocked")}
                for name, by_case in rows[profile].items()
            }
            for profile in PROFILES
        },
        "not_indexed": absent,
        "reach": _reach(rows["haiku"]["B"]),
        "resources": resources,
        "rows": rows,
    }


def screen(bench: Bench, cases: Sequence[Case], *, prompts: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    asked = _ask(bench, cases)  # before the timing part, whose rebuilds move the rankings for a while (#944)
    return _compare("screen", cases, asked, _resources(bench, prompts))


def confirm(bench: Bench, open_keys: Callable[[], Sequence[Case]], *, prompts: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """Nothing is chosen here, and everything that can fail without a sealed question comes before `open_keys`."""
    resources = _resources(bench, prompts)
    ready = {repo: _ready(bench.tree(repo), bench.profiles["legacy"]) for repo in REPOSITORIES}
    cases = open_keys()
    return _compare("confirm", cases, _ask(bench, cases, ready), resources)


def deliver(
    bench: Shipping, cases: Sequence[Case], *, prompts: Mapping[str, Sequence[str]], earlier: Rows | None, upgrade: Sequence[str]
) -> dict[str, Any]:
    """The marks once more, on what the shipped product really sends, and that this is what the measured product prepares from its own source
    on the same answer of the store: the same bytes, rows, file hashes and retries. `earlier` is the screening's rows, for what moved since; rankings can move with the store (#944), so that is not judged."""
    if bench.profiles["haiku"].budget != FROZEN:
        raise Refused("refused: the shipped budget is not the frozen one")
    otherwise: list[str] = []
    haiku, measured, at = bench.profiles["haiku"], bench.measured, dict[int, Any]()

    def past(tree: Tree) -> Any:
        if id(tree) not in at:
            at.clear()  # its index line has moved on
            at[id(tree)] = _ready(tree, haiku, parts=measured.classes)
        return at[id(tree)]

    def ship(case: Case, tree: Tree, session: MemorySession, held: Held) -> Prepared:
        turn = past(tree).turn()
        expected = measured.request(turn, case.task, measured.prepare(turn, case.task, haiku, FROZEN.extra_signatures, held))
        sent = bench.product.send(session.turn(), tree.root, case.task, held=held)
        if wrong := unlike(expected, sent):
            otherwise.append(f"{case.case_id}: {', '.join(wrong)}")
        return sent.prepared

    asked = _ask(bench, cases, ship=ship)
    others = {}
    for repo in REPOSITORIES:
        tree = bench.tree(repo)
        others[repo] = other_turns(
            bench.product, _ready(tree, haiku), measured, past(tree), tree.root, prompts[repo][:OTHER_PROMPTS], FROZEN
        )
    result = _compare("screen", cases, asked, _resources(bench, prompts))
    for name, found in (
        ("questions not sent as frozen", len(otherwise)),
        ("other turns not sent as frozen", sum(len(row["wrong"]) for by_kind in others.values() for row in by_kind.values())),
        ("an earlier index not used as it was", len(upgrade)),
        ("other models given the added room", len(added_elsewhere())),
    ):
        result["gates"][name] = {"value": found, "limit": 0, "passes": found == 0}
    passed = all(row["passes"] for row in result["gates"].values())
    now = asked[0]["haiku"]
    return {
        **result,
        "verdict": "INCONCLUSIVE" if result["missing"] else "PASS" if passed else "MISS",
        "sent_otherwise": otherwise,
        "other_turns": others,
        "upgrade": list(upgrade),
        "moved_since_screen": earlier
        and {name: sorted(case for case, row in now[name].items() if row["met"] != earlier["haiku"][name][case]["met"]) for name in SETUPS},
    }


# --- custody ----------------------------------------------------------------------------------------------------------------


class Refused(SystemExit):
    pass


def code() -> dict[str, str]:
    """What was measured with: every file of this harness in use, and the product tree it drives."""
    here = Path(__file__).resolve().parent
    used = {Path(module.__file__) for module in list(sys.modules.values()) if getattr(module, "__file__", None)}
    names = sorted(path.name for path in used if path.parent == here and path.name != "__init__.py")
    changed = _git_out(here.parents[1], "status", "--porcelain", "--", "src")
    product = "changed since the commit" if changed else "hex:" + _git_out(here.parents[1], "rev-parse", "HEAD:src")
    return {**{name: digest(here / name) for name in names}, "src": product}


def uncommitted(repository: Path) -> str:
    return _git_out(repository, "status", "--porcelain", "--", "src", "tools")


def changed_since_frozen(manifest: Mapping[str, Any], repository: Path) -> list[str]:
    """The product files that are not what was measured, for a reader to check that they only switch it on."""
    frozen = manifest["frozen"]["code"]["src"].removeprefix("hex:")
    return _git_out(repository, "diff", "--name-only", frozen, "HEAD:src").splitlines()


def _git_out(repository: Path, *arguments: str) -> str:
    return subprocess.run(["git", "-C", str(repository), *arguments], capture_output=True, text=True, check=True).stdout.strip()


def identity(record: Mapping[str, Any]) -> str:
    """What a release names: this frozen record, whole."""
    return "hex:" + hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _recorded(entry: Mapping[str, Any], repository: Path) -> Path:
    path = repository / entry["path"]
    if digest(path) != entry["sha256"]:
        raise Refused(f"refused: {path.name} is not the recorded bytes")
    return path


def questions(manifest: Mapping[str, Any], name: str, repository: Path) -> list[Case]:
    cases = [case for entry in manifest["keys"][name] for case in load_cases(_recorded(entry, repository), entry["repo"])]
    if len({case.case_id for case in cases}) < len(cases):
        raise Refused(f"refused: two {name} questions share an id")
    return cases


def _oldest_first(cases: Sequence[Case], repository: Path) -> list[Case]:
    """Neighbouring versions share most of their files, so the index moves less from one to the next. The pinned tree comes last."""
    versions = {case.snapshot.removeprefix("git:") for case in cases if case.snapshot}
    newest_first = _git_out(repository, "rev-list", "--no-walk", *versions).split() if versions else []
    place = {f"git:{version}": -number for number, version in enumerate(newest_first)}
    return sorted(cases, key=lambda case: place[case.snapshot] if case.snapshot else 1)


def may_confirm(
    manifest: Mapping[str, Any], attempts: Sequence[Mapping[str, Any]], repository: Path, *, name: str = "confirm", plan: str = PLAN
) -> None:
    """The sealed questions open once, on the operator's release of exactly those bytes, for the plan, code and settings that were frozen.
    An attempt that failed before its opening read no question and does not count."""
    frozen = manifest.get("frozen")
    if not frozen:
        raise Refused("refused: nothing is frozen")
    if frozen.get("code") != code():
        raise Refused("refused: the code changed after it was frozen")
    if not frozen["plan_sha256"] == manifest["plan_sha256"] == digest(doc_path(plan)):
        raise Refused("refused: this is not the approved plan")
    sealed = [entry["sha256"] for entry in manifest["keys"][name]]
    if manifest.get("release") != {name: sealed, "frozen": identity(frozen)}:
        raise Refused("refused: these sealed questions are not released for what is frozen")
    if any(attempt["phase"] == name and "opened" in attempt for attempt in attempts):
        raise Refused("refused: the sealed questions were already opened")
    for entry in manifest["keys"][name]:
        _recorded(entry, repository)


@contextmanager
def loopback_only() -> Iterator[list[str]]:
    """The addresses anything in this process tried to reach outside this machine. None of them was reached."""
    outside: list[str] = []

    def guarded(real: Callable[..., Any]) -> Callable[..., Any]:
        def connect(self: socket.socket, address: Any) -> Any:
            if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1", "localhost"):
                outside.append(str(address[0]))
                raise PermissionError("this evaluation may only connect to this machine")
            return real(self, address)

        return connect

    with (
        patch.object(socket.socket, "connect", guarded(socket.socket.connect)),
        patch.object(socket.socket, "connect_ex", guarded(socket.socket.connect_ex)),
    ):
        yield outside


def check_set(manifest: Mapping[str, Any], name: str, repository: Path) -> list[str]:
    """For whoever holds the keys: is this set sound, on the trees it will be scored on? It needs no index and no service."""
    earlier = ("spent",) if name == "development" else ("spent", "development")
    spent = {case.cluster for each in earlier for case in questions(manifest, each, repository)}
    spent |= {change.removeprefix("hex:") for change in manifest.get("used", ())}  # the merges of what the earlier sets name by commit
    cases = questions(manifest, name, repository)
    wrong = []
    for repo in sorted({case.repo for case in cases}):
        group = [case for case in cases if case.repo == repo]
        wanted = CASES["confirm" if name == "confirm" else "screen"][repo]
        wrong += [f"{len(group)} of {wanted} questions in {repo}"] if len(group) != wanted else []
        tree = _lay_out(manifest, repo, _pinned(manifest, repo), repository, "keys")
        wrong += check_keys(group, tree, spent=spent, sealed=name == "confirm")
    return wrong


# --- the real stack ---------------------------------------------------------------------------------------------------------

PARSER: Final = "m7-eval"
TODAY: Final = SimpleNamespace(**{each.__name__: each for each in SESSION_PARTS})
OWN: Final = "p1222-"  # every container and volume a run makes, and may remove, starts with this
PROMPTS: Final = 20
BUILD_ROUNDS: Final = 10
RESUMES: Final = 3  # a pass the store paused goes on after production's own wait


def shipped_profiles() -> dict[str, Profile]:
    """Haiku's model-aware budget, and the default one every other model gets, on the same route and estimator."""
    snapshot = trusted_snapshot()
    assert snapshot is not None
    limits = attachment_limits(snapshot, MODEL)
    legacy = BudgetPolicy("legacy", legacy_budget(limits.usable_input_tokens), None)
    return {
        name: Profile(name, budget, limits.usable_input_tokens, limits.estimate_request)
        for name, budget in (("haiku", limits.pack_budget), ("legacy", legacy))
    }


def added_elsewhere() -> list[str]:
    """The other models of the shipped registry that would get added entries. ADR-069 gives them to one."""
    snapshot = trusted_snapshot()
    assert snapshot is not None
    budgets = {name: row.context_budget for name, row in snapshot.policy.models.items() if name != MODEL}
    return sorted(name for name, budget in budgets.items() if budget is not None and budget.extra_signature_tokens)


def timing_prompts(cases: Sequence[Case]) -> dict[str, list[str]]:
    """Java has twelve spent questions, so the other repository's fill its twenty: how long a turn takes does not hang on the answer."""
    return {repo: [case.task for case in sorted(cases, key=lambda case: case.repo != repo)][:PROMPTS] for repo in REPOSITORIES}


def _pinned(manifest: Mapping[str, Any], repo: str) -> str:
    return "git:" + manifest["sources"][repo]["revision"].removeprefix("hex:")


def _lay_out(manifest: Mapping[str, Any], repo: str, snapshot: str, repository: Path, use: str) -> Path:
    source = manifest["sources"][repo]
    revision = snapshot.removeprefix("git:") + (f":{source['module']}" if "module" in source else "")
    root = repository / manifest["work_dir"] / use / repo
    materialize(repository / source["repository"], revision, root, branch="evaluated")
    return root


class Stack:
    """The released Redis, a real Gateway in front of it, and one index line per repository, moved from tree to tree as a branch moves."""

    own = OWN  # a later plan's stack has its own prefix and trees
    product: Product  # only the delivery phase opens these two
    measured: Measured

    def __init__(self, manifest: Mapping[str, Any], repository: Path, cleanup: ExitStack) -> None:
        config = manifest["stack"]
        self._manifest, self._repository, self._config = manifest, repository, config
        self._work = repository / manifest["work_dir"]
        for name in (config["container"], config["volume"]):
            if not name.startswith(self.own):
                raise Refused(f"refused: {name} is not one of this plan's own")
        for kind in ("volume", "container"):  # the last registered goes first
            cleanup.callback(
                subprocess.run,
                ["docker", *(["volume"] if kind == "volume" else []), "rm", "-f", config[kind]],
                capture_output=True,
                check=False,
            )
        root, memory, password, self._client, self._gateway, self._settings, shipped = m1_scale._provision(
            {**config, "release_prefix": self.own}, repository, self._work, cleanup=cleanup
        )
        self._root = root
        self._store = {
            "port": memory.port,
            "user": memory.user,
            "password": password,
            "resource": memory.resource,
            "secret": m1_scale._SECRET,
        }
        self._raw = FastembedEmbedder(
            root, memory.embedding, directory=shipped["embedding"]["artifact_directory"], threads=config["embedding_threads"]
        )
        self._cached = CachedEmbedder(self._raw, self._work / "embedding-cache.sqlite")
        self.profiles = shipped_profiles()
        self._at: dict[str, tuple[str, Tree]] = {}
        self.trees: list[dict[str, Any]] = []
        self.sampled: list[dict[str, float]] = []

    def _session(self, repo: str, root: Path, *, timed: bool = False, parts: Any = TODAY) -> MemorySession:
        embedder: Any = self._raw if timed else self._cached
        session = parts.MemorySession(
            policy=parts.FilePolicy(root),
            registration=parts.ProjectRegistration(f"m7-{repo}", 1, f"git:m7-{repo}", str(root), created=False),
            storage_for=lambda scope: parts.GatewayIndexStorage(self._settings, scope=scope),
            embedder_for=lambda: embedder,
            embedding_identity=embedder.identity,
            parser_version=PARSER,
            manifest_root=self._work / "manifests",
        )
        session._embedder = embedder  # it is never started: no pass may move the index under a measurement
        return session

    def _root_of(self, repo: str, snapshot: str) -> Path:
        return _lay_out(self._manifest, repo, snapshot, self._repository, "trees")

    def _build(self, repo: str, snapshot: str, work: Callable[[MemorySession], object] | None = None) -> Tree:
        root = self._root_of(repo, snapshot)
        embedder: Any = self._cached
        index = m1_scale._Index(root, self._settings, embedder, project=f"m7-{repo}", parser_version=PARSER)
        started, embedded = time.perf_counter(), self._cached.embedded
        outcomes: list[Any] = []

        def run() -> None:
            for _ in range(RESUMES + 1):
                outcomes.append(index.worker().run(threading.Event()))
                if outcomes[-1].state != "paused":
                    return
                time.sleep(RESUME_SECONDS)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        session = self._session(repo, root)
        for _ in range(BUILD_ROUNDS):
            if work is not None and worker.is_alive():
                work(session)
        worker.join()
        if not outcomes:
            raise RuntimeError(f"the index build of {repo} stopped without an outcome")
        outcome = m1_scale._required(outcomes[-1])
        self.trees.append(
            {
                "repo": repo,
                "revision": f"hex:{snapshot.removeprefix('git:')}",
                "seconds": round(time.perf_counter() - started, 1),
                "records": outcome.records_written,
                "embedded_now": self._cached.embedded - embedded,
                "pauses": len(outcomes) - 1,
                "coverage": outcome.coverage,
            }
        )
        if not outcome.coverage["complete"]:
            raise RuntimeError(f"the index of {repo} is not complete")
        epoch = index.storage.call("coverage")["current"]["epoch"]
        tree = Tree(repo, root, index.storage, epoch, lambda **how: self._session(repo, root, **how))
        self._at[repo] = snapshot, tree
        return tree

    def tree(self, repo: str, snapshot: str | None = None) -> Tree:
        wanted = snapshot or _pinned(self._manifest, repo)
        held = self._at.get(repo)
        return held[1] if held is not None and held[0] == wanted else self._build(repo, wanted)

    def building(self, repo: str, work: Callable[[MemorySession], object]) -> None:
        self._build(repo, _pinned(self._manifest, repo), work)

    def peak_mib(self, work: Callable[[], object]) -> float:
        """Optimus, the Gateway and Redis read together: Redis can grow during a query and shrink again before it ends."""
        launcher = m1_scale.psutil.Process(self._gateway.pid)
        processes = [(launcher.children() or [launcher])[0], m1_scale.psutil.Process()]

        def together() -> int:
            return sum(process.memory_info().rss for process in processes) + self._client.info("memory")["used_memory_rss"]

        samples = sample_while(together, work)
        peak = max(samples) / 1048576  # judged as read: rounding first could turn a miss into a pass
        self.sampled.append({"readings": len(samples), "peak_mib": peak})
        return peak

    def upgraded(self, case: Case, prompts: Sequence[str]) -> dict[str, Any]:
        """The code from before the change publishes this store's first index, this code uses it, and then the earlier code does again."""
        before = self._work / "before"
        materialize(self._repository, self._manifest["before"].removeprefix("hex:"), before, branch="before")
        options = {
            "manifest": self._manifest,
            "repository": str(self._repository),
            "work": str(self._work),
            "config": str(self._root),
            "store": self._store,
            "repo": case.repo,
            "snapshot": case.snapshot or _pinned(self._manifest, case.repo),
            "prompts": list(prompts),
        }
        sides = [side(source, options) for source in (before, self._repository, before)]
        return {"from": self._manifest["before"], "sides": sides, "wrong": moved_by_upgrade(*sides)}

    def store(self) -> dict[str, Any]:
        return m1_scale._redis_facts(self._client, self._config["container"])


def _report(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:  # and nothing else: a report that cannot be read is not an empty one
        return {"schema": f"plan12-memory-m7.{path.stem}.v1", "attempts": []}


def _record(path: Path, attempt: Mapping[str, Any]) -> None:
    """This attempt as it stands now, beside whatever another run has written since: one run must never erase another's opening."""
    report = _report(path)
    attempts = report["attempts"]
    at = next((place for place, row in enumerate(attempts) if row.get("id") == attempt["id"]), len(attempts))
    attempts[at : at + 1] = [attempt]
    _save(path, report)


def measure(phase: str, manifest: dict[str, Any], repository: Path) -> dict[str, Any]:
    """One attempt, on record before it starts and whatever becomes of it."""
    if uncommitted(repository):
        raise Refused("refused: src or tools changed since the commit")
    screened = repository / manifest["report"]
    out = screened.with_name("delivery.json") if phase == "delivery" else screened
    if phase == "confirm":
        may_confirm(manifest, _report(out)["attempts"], repository)
    m1_scale._require_psutil()
    spent = _oldest_first([*questions(manifest, "spent", repository), *questions(manifest, "development", repository)], repository)
    began = datetime.now(UTC)
    attempt: dict[str, Any] = {
        "id": f"{began.isoformat()} {os.getpid()}",
        "phase": phase,
        "state": "started",
        "started": began.isoformat(timespec="seconds"),
        "head": "hex:" + _git_out(repository, "rev-parse", "HEAD"),
        "code": code(),
        "manifest": identity(manifest),
        "machine": {"platform": platform.platform(), "python": platform.python_version(), "processors": os.cpu_count()},
        "sources": manifest["sources"],
        "keys": manifest["keys"],
    }
    _record(out, attempt)
    started = time.perf_counter()

    def open_keys() -> list[Case]:
        """The one opening: checked again on what is on disk now, written down whole, and only then are the questions decoded (their bytes
        were hashed before). shortcut: two runs started at the same moment could both pass, claim the report exclusively before a new
        sealed set is opened with this."""
        may_confirm(manifest, _report(out)["attempts"], repository)
        attempt["opened"] = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            _record(out, attempt)
        except BaseException:
            del attempt["opened"]
            raise
        return questions(manifest, "confirm", repository)

    try:
        with ExitStack() as cleanup:
            attempt["outside_connections"] = cleanup.enter_context(loopback_only())
            stack = Stack(manifest, repository, cleanup)
            attempt["trees"] = stack.trees
            if phase == "screen":
                result = screen(stack, spent, prompts=timing_prompts(spent))
            elif phase == "memory":
                result = memory(stack, timing_prompts(spent))
            elif phase == "delivery":
                attempt["src_changed_since_frozen"] = changed_since_frozen(manifest, repository)
                attempt["upgrade"] = upgrade = stack.upgraded(spent[0], timing_prompts(spent)[spent[0].repo][:OTHER_PROMPTS])
                attempt["measured_src"] = tree = manifest["frozen"]["code"]["src"]
                source = repository / manifest["work_dir"] / "measured"
                materialize(repository, tree.removeprefix("hex:"), source, branch="measured")
                stack.measured = measured_product(source)
                stack.product = cleanup.enter_context(opened())
                complete = [row for row in _report(screened)["attempts"] if (row["phase"], row["state"]) == ("screen", "complete")]
                earlier = complete[-1]["result"]["rows"] if complete else None
                result = deliver(stack, spent, prompts=timing_prompts(spent), earlier=earlier, upgrade=upgrade["wrong"])
            else:
                result = confirm(stack, open_keys, prompts=timing_prompts(spent))
            if attempt["outside_connections"]:
                _left_open(result, "a run that tried to reach no other machine")
            attempt.update(state="complete", store=stack.store(), memory_readings=stack.sampled, result=result)
    except BaseException as error:
        attempt.update(state="failed", error=_redacted(error) if "opened" in attempt else f"{type(error).__name__}: {error}")
        raise
    finally:
        attempt["seconds"] = round(time.perf_counter() - started, 1)
        _record(out, attempt)
    return result


def _redacted(error: BaseException) -> str:
    """Where it failed and how, without its words: after the opening they could hold a sealed question."""
    last = traceback.extract_tb(error.__traceback__)[-1]
    return f"{type(error).__name__} in {Path(last.filename).name}:{last.lineno}"


def _save(path: Path, value: object, *, new: bool = False) -> None:
    """The whole file or none of it, on the disk before this returns: an opening must never be lost or half written. A `new` one replaces none.
    Once the file has its name nothing here fails any more, so an error means that it was not written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    try:
        with partial.open("w", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(value, indent=1, sort_keys=True) + "\n")
            file.flush()
            os.fsync(file.fileno())
        (os.link if new else os.replace)(partial, path)
    finally:
        with suppress(OSError):  # what stays of the partial file is read by nobody
            partial.unlink(missing_ok=True)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="m7_evaluate")
    parser.add_argument("--phase", choices=("keys", "screen", "confirm", "memory", "delivery"), required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--set", choices=("development", "confirm"), default="confirm", help="which answer keys the keys phase checks")
    options = parser.parse_args(arguments)
    os.environ["GIT_NO_LAZY_FETCH"] = "1"
    repository = Path(__file__).resolve().parents[2]
    manifest = json.loads(options.manifest.read_text(encoding="utf-8"))
    if options.phase == "keys":
        wrong = check_set(manifest, options.set, repository)
        print("\n".join(wrong) or "nothing is wrong with these keys")
        return bool(wrong)
    result = measure(options.phase, manifest, repository)
    print(
        "\n".join(
            f"{name}: {row['value']} (limit {row['limit']}){'' if row['passes'] else ' MISSED'}" for name, row in result["gates"].items()
        )
    )
    print("\n".join([*(f"missing: {what}" for what in result["missing"]), result["verdict"]]))
    if options.phase == "screen":
        manifest.pop("frozen", None)
        if result["verdict"] == "CLEAR GAIN":
            frozen = {"setup": "E", "extra_signatures": SETUPS["E"], "code": code(), "plan_sha256": manifest["plan_sha256"]}
            manifest["frozen"] = frozen
            print(f"frozen as {identity(frozen)}")
        _save(options.manifest, manifest)
    return int(options.phase == "delivery" and result["verdict"] != "PASS")


if __name__ == "__main__":
    raise SystemExit(main())
