"""Plan 12.22 CP1 search evaluation: `python -m tools.plan12_memory.m7_evaluate --phase baseline --manifest reports/plan12-memory-m7/manifest.json`.

Every question is asked of the real session over a real index of its own tree, through the real route, and scored on the guarded pack the
shipped assembly prepared. `baseline` measures what ships and picks the lookup counts, `screen` compares the changes on spent questions and
freezes one, and `confirm` opens the sealed questions once, after everything that needs none of them. No model call is possible: only this machine may be connected to, and the
Gateway's upstream is an unroutable local address. Reports carry counts, digests and question ids, never source text or a sealed question.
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
import threading
import time
import traceback
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final, Protocol
from unittest.mock import patch

from context_engine.code_index import parse_file, path_id
from context_engine.retrieval import Ranked
from optimus.context.context_budget import BudgetPolicy, legacy_budget
from optimus.context.memory_session import MemorySession, MemoryTurn
from optimus.context.memory_workspace import FastembedEmbedder, GatewayIndexStorage
from optimus.context.project_registry import ProjectRegistration
from optimus.context.shipped_policy import attachment_limits
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from optimus_model_policy.binding import trusted_snapshot
from tools.doc_paths import doc_path
from tools.plan12_memory import m1_scale
from tools.plan12_memory.contracts import GoldenCase
from tools.plan12_memory.m1_evaluate import CachedEmbedder, materialize, meets, parse_evidence
from tools.plan12_memory.m1_scale import _note
from tools.plan12_memory.m2b_evaluate import RESUME_SECONDS
from tools.plan12_memory.m7_probe import digest
from tools.plan12_memory.m7_search import FUSED_DEPTH, Lane, OneAnswer, Prepared, Profile, Setup, explicit, prepare

PLAN: Final = "2026-12-25-plan-12-22-memory-m7-probe-and-search-implementation_v2.md"
MODEL: Final = "anthropic/claude-haiku-5.5"
EXTRA_TOKENS: Final = 8192
REPOSITORIES: Final = ("java", "optimus")
PROFILES: Final = ("haiku", "legacy")
CASES: Final = {"screen": {"java": 12, "optimus": 87}, "confirm": {"java": 30, "optimus": 30}}
GAIN, FLOOR, LOST, BODY_LOST = 0.05, -0.02, 0.05, -0.02
FALLBACKS, WAIT_MS, MEMORY_MIB = 0.05, 200.0, 192.0
RESAMPLES, SEED = 20_000, 1222
MOST_LOOKUPS: Final = 20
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
    """Anything that must never be served: a lost direct result, another generation, bytes that have moved on, or a file the policy refuses."""
    wrong = [f"dropped: {len(prepared.dropped)} shipped candidates"] if prepared.dropped else []
    if prepared.epoch != epoch:
        wrong.append(f"epoch: {prepared.epoch}, not {epoch}")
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


def lookup_counts(depths: Sequence[int]) -> tuple[int, int]:
    return min(int(nearest_rank(depths, 0.5)), MOST_LOOKUPS), min(int(nearest_rank(depths, 0.9)), MOST_LOOKUPS)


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
        "displaced": _lost(haiku),
        "p95_ms": nearest_rank(every[1], 0.95) if timed else None,
    }


def _preference(row: Mapping[str, Any]) -> tuple[float, int, float, int]:
    return -round(row["gates"]["pooled gain"]["value"], 6), row["displaced"], row["p95_ms"] or math.inf, row["changes"]


def choose(rows: Mapping[str, Mapping[str, Any]]) -> str:
    """The largest gain, then fewest displaced, shortest wait and fewest changes; what ships, when nothing qualifies."""
    fit = [name for name, row in rows.items() if row["verdict"] == "CLEAR GAIN"]
    return min(fit, key=lambda name: (*_preference(rows[name]), name), default="B")


# --- the run loop -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Tree:
    repo: str
    root: Path
    storage: Any
    epoch: int
    session: Callable[..., MemorySession]  # a new one, as a launch makes it; `timed` leaves out the vector cache


class Bench(Protocol):
    @property
    def profiles(self) -> Mapping[str, Profile]: ...
    @property
    def lane(self) -> Lane: ...
    def tree(self, repo: str, snapshot: str | None = None) -> Tree: ...
    def building(self, repo: str, work: Callable[[MemorySession], object]) -> None: ...
    def peak_mib(self, work: Callable[[], object]) -> float: ...


Rows = dict[str, dict[str, dict[str, dict[str, Any]]]]  # by profile, setup and question
PASSES: Final = 3
COLD_STARTS: Final = 5


def _ready(tree: Tree, profile: Profile, lane: Lane, *, timed: bool = False) -> MemorySession:
    """A session past its first turn: that one asks for the file list and goes without it."""
    session = tree.session(timed=timed)
    prepare(session.turn(), "warm up", profile, Setup(), lane)
    if not session.wait_for_catalogue(120):
        raise RuntimeError(f"the file list of {tree.repo} was not read in time")
    return session


def _turn(session: MemorySession, held: dict[Any, Any]) -> MemoryTurn:
    """A turn that reuses the answers already in `held`, so that everything asked of one question is compared on one ranking."""
    turn = session.turn()
    turn._retriever = OneAnswer(turn._retriever, held)  # type: ignore[assignment, arg-type]
    return turn


def _row(case: Case, prepared: Prepared, tree: Tree) -> dict[str, Any]:
    result = seen(case, prepared)
    return {
        "met": sorted(result.met),
        "body": sorted(result.body),
        "explicit": sorted(result.explicit),
        "tokens": prepared.tokens,
        "blocked": prepared.blocked,
        "stopped": list(prepared.stopped),
        "lookups": prepared.lookups,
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


def _ask(bench: Bench, cases: Sequence[Case], setups: Mapping[str, Setup], ready: Mapping[str, MemorySession] | None = None) -> Rows:
    """Every question under every setup, on one ranking each. `ready` holds sessions on the pinned trees that are past their first turn."""
    rows: Rows = {profile: {name: {} for name in setups} for profile in bench.profiles}
    for tree, group in _by_tree(bench, cases):
        session = (ready or {}).get(tree.repo) or _ready(tree, bench.profiles["legacy"], bench.lane)
        for case in group:
            held: dict[Any, Any] = {}
            for key, profile in bench.profiles.items():
                for name, setup in setups.items():
                    rows[key][name][case.case_id] = _row(case, prepare(_turn(session, held), case.task, profile, setup, bench.lane), tree)
    return rows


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


def baseline(bench: Bench, cases: Sequence[Case]) -> dict[str, Any]:
    """What ships: its pack for every question, whether this harness renders it byte for byte, and how deep the answers sit."""
    rows: Rows = {profile: {"B": {}} for profile in bench.profiles}
    differs: list[str] = []
    absent: list[str] = []
    for tree, group in _by_tree(bench, cases):
        session = _ready(tree, bench.profiles["legacy"], bench.lane)
        for case in group:
            absent += not_indexed(case, tree)
            held: dict[Any, Any] = {}
            for key, profile in bench.profiles.items():
                prepared = prepare(_turn(session, held), case.task, profile, Setup(), bench.lane)
                plain = _turn(session, held).assemble(
                    run_id="m7",
                    task=case.task,
                    selection_text=case.task,
                    model_id=profile.name,
                    estimate=profile.estimate,
                    usable_input_tokens=profile.usable_input,
                    pack_budget=profile.budget,
                )
                differs += [f"{case.case_id} ({key})"] if prepared.text != plain.text else []
                rows[key]["B"][case.case_id] = _row(case, prepared, tree)
    reach = _reach(rows["haiku"]["B"])
    found = [int(depth) for depth, count in reach["file_depth"].items() for _ in range(count)]
    return {
        "lookups": list(lookup_counts(found)),
        **reach,
        "text_differs": differs,
        "not_indexed": absent,
        "unsafe": [f"{case}: {what}" for by_case in rows.values() for case, row in by_case["B"].items() for what in row["unsafe"]],
        "rows": rows,
    }


def timings(session: MemorySession, prompts: Sequence[str], setups: Mapping[str, Setup], profile: Profile, lane: Lane) -> dict[str, Any]:
    """Whole preparations, each prompt asked of every setup in turn, starting from a different one each time so none is always first."""
    out: dict[str, Any] = {name: {"ms": [], "stopped": []} for name in setups}
    names = list(setups)
    for turn, prompt in enumerate(list(prompts) * PASSES):
        for name in (*names[turn % len(names) :], *names[: turn % len(names)]):
            prepared = prepare(session.turn(), prompt, profile, setups[name], lane)
            out[name]["ms"].append(prepared.total_ms)
            out[name]["stopped"] += [prepared.stopped] if {"time", "busy"} & set(prepared.stopped) else []
    return {name: {"ms": row["ms"], "fallbacks": len(row["stopped"]) / len(row["ms"])} for name, row in out.items()}


def stale_control(tree: Tree, prompts: Sequence[str], profile: Profile, setups: Mapping[str, Setup], lane: Lane) -> dict[str, Any]:
    """Change one file the shipped pack shows and hide another, after indexing: no setup may serve either as it was."""
    session = _ready(tree, profile, lane)
    ignore = tree.root / ".gitignore"
    for prompt in prompts:
        shown = list(dict.fromkeys(row.path for row in prepare(session.turn(), prompt, profile, Setup(), lane).shown))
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
            for name, setup in setups.items()
            for what in unsafe(prepare(session.turn(), prompt, profile, setup, lane), tree.root, epoch=tree.epoch)
        ]
    finally:
        changed.write_bytes(was)
        if rules is None:
            ignore.unlink()
        else:
            ignore.write_bytes(rules)
    return {"ran": True, "wrong": wrong}


def _resources(bench: Bench, prompts: Mapping[str, Sequence[str]], setups: Mapping[str, Setup]) -> dict[str, Any]:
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
        during: dict[str, list[float]] = {name: [] for name in setups}

        def turns(session: MemorySession, repo: str = repo, during: dict[str, list[float]] = during) -> None:
            for name, setup in setups.items():
                during[name].append(prepare(session.turn(), prompts[repo][0], legacy, setup, bench.lane).total_ms)

        bench.building(repo, turns)
        tree = bench.tree(repo)
        out["during_build_ms"][repo] = during
        out["first_turn_ms"][repo] = {
            name: [
                prepare(tree.session(timed=True).turn(), prompts[repo][n % len(prompts[repo])], legacy, setup, bench.lane).total_ms
                for n in range(COLD_STARTS)
            ]
            for name, setup in setups.items()
        }
        session = _ready(tree, legacy, bench.lane, timed=True)
        out["warm"][repo] = {key: timings(session, prompts[repo], setups, profile, bench.lane) for key, profile in bench.profiles.items()}
        for name, setup in setups.items():

            def work(setup: Setup = setup, repo: str = repo, session: MemorySession = session) -> None:
                for prompt in prompts[repo]:
                    for profile in bench.profiles.values():
                        prepare(session.turn(), prompt, profile, setup, bench.lane)

            out["memory_mib"][name] = max(out["memory_mib"].get(name, 0.0), bench.peak_mib(work))
        control = stale_control(tree, prompts[repo], legacy, setups, bench.lane)
        out["stale_control"]["ran"] &= control["ran"]
        out["stale_control"]["wrong"] += control["wrong"]
    return out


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
    return {"added_tokens_per_turn": round(added, 1), "added_usd_per_turn_at_most": round(max(added, 0.0) * price / 1_000_000, 6)}


def _compare(
    stage: str, cases: Sequence[Case], rows: Rows, resources: Mapping[str, Any], before: str, after: str, *, changes: int = 1
) -> dict[str, Any]:
    pairs = {profile: _pairs(cases, rows[profile][before], rows[profile][after]) for profile in PROFILES}
    warm = {(repo, profile): resources["warm"][repo][profile] for repo in REPOSITORIES for profile in PROFILES}
    control = resources["stale_control"]
    result = judge(
        stage,
        pairs["haiku"],
        pairs["legacy"],
        unsafe=[
            *(what for profile in PROFILES for row in rows[profile][after].values() for what in row["unsafe"]),
            *(what for what in control["wrong"] if what.startswith(f"{after}: ")),
        ],
        fallbacks={key: row[after]["fallbacks"] for key, row in warm.items()},
        waits={key: (row[before]["ms"], row[after]["ms"]) for key, row in warm.items()},
        memory_mib=(resources["memory_mib"][before], resources["memory_mib"][after]),
    )
    if not control["ran"]:
        result["missing"].append("the stale control")
        result["verdict"] = "INCONCLUSIVE"
    return {
        **result,
        "changes": changes,
        "moved": {profile: _moved(pairs[profile]) for profile in PROFILES},
        "cost": {profile: _cost(rows[profile][before], rows[profile][after]) for profile in PROFILES},
    }


def screen(bench: Bench, cases: Sequence[Case], counts: tuple[int, int], *, prompts: Mapping[str, Sequence[str]]) -> dict[str, Any]:
    """Each change alone and one combination, on spent questions; then at most one search setup and one share are frozen."""
    grouping = {"F1": Setup(files=counts[0], per_file=2), "F2": Setup(files=counts[1], per_file=3)}
    linking = {"L1": Setup(links=2), "L2": Setup(links=4)}
    shares = {"D1": Setup(share=0.35), "D2": Setup(share=0.45)}
    both = {f"{f}+{name}": replace(setup, links=link.links) for f, setup in grouping.items() for name, link in linking.items()}
    setups = {"B": Setup(), **grouping, **linking, **shares, **both}
    rows = _ask(bench, cases, setups)  # before the timing part, whose rebuilds move the rankings for a while (#944)
    resources = _resources(bench, prompts, setups)
    compared = {name: _compare("screen", cases, rows, resources, "B", name, changes=name.count("+") + 1) for name in setups if name != "B"}

    def leading(names: Iterable[str]) -> str:
        return min(names, key=lambda name: (*_preference(compared[name]), name))

    combination = (
        f"{leading(grouping)}+{leading(linking)}"  # the others were run only because the trees are gone by now; none is considered
    )
    considered = {name: row for name, row in compared.items() if name not in both or name == combination}
    search = choose({name: row for name, row in considered.items() if name not in shares})
    share = choose({name: considered[name] for name in shares})
    return {
        "comparisons": considered,
        "combination": combination,
        "frozen": {"search": search, "setup": asdict(setups[search]), "detail": None if share == "B" else shares[share].share},
        "stale_control": resources["stale_control"],
        "resources": resources,
        "reach": _reach(rows["haiku"]["B"]),
        "rows": rows,
    }


def confirm(
    bench: Bench, open_keys: Callable[[], Sequence[Case]], frozen: Mapping[str, Any], *, prompts: Mapping[str, Sequence[str]]
) -> dict[str, Any]:
    """The frozen setup against what ships, then each addition against the frozen setup. Nothing is chosen here, and everything that can
    fail without a sealed question comes before `open_keys`."""
    kept = Setup(**frozen["setup"])
    base = "B" if frozen["search"] == "B" else "search"
    setups = {"B": Setup(), base: kept, "room": replace(kept, extra=EXTRA_TOKENS)}
    if frozen["detail"] is not None:
        setups["detail"] = replace(kept, share=frozen["detail"])
    resources = _resources(bench, prompts, setups)
    ready = {repo: _ready(bench.tree(repo), bench.profiles["legacy"], bench.lane) for repo in REPOSITORIES}
    cases = open_keys()
    rows = _ask(bench, cases, setups, ready)
    steps = [("B", "search"), (base, "detail"), (base, "room")]
    compared = {after: _compare("confirm", cases, rows, resources, before, after) for before, after in steps if after in setups}
    missed = "search" in compared and compared["search"]["verdict"] != "CLEAR GAIN"
    for name in ("detail", "room"):
        if name in compared:
            compared[name]["diagnostic_only"] = missed
    return {
        "comparisons": compared,
        "stale_control": resources["stale_control"],
        "resources": resources,
        "reach": _reach(rows["haiku"]["B"]),
        "rows": rows,
    }


# --- custody ----------------------------------------------------------------------------------------------------------------


class Refused(SystemExit):
    pass


def code() -> dict[str, str]:
    """What was measured with: this harness, and the product tree it drives."""
    here = Path(__file__).resolve().parent
    names = ("m1_evaluate.py", "m1_scale.py", "m7_evaluate.py", "m7_probe.py", "m7_search.py")
    changed = _git_out(here.parents[1], "status", "--porcelain", "--", "src")
    product = "changed since the commit" if changed else "hex:" + _git_out(here.parents[1], "rev-parse", "HEAD:src")
    return {**{name: digest(here / name) for name in names}, "src": product}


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


def may_confirm(manifest: Mapping[str, Any], attempts: Sequence[Mapping[str, Any]], repository: Path) -> None:
    """The sealed questions open once, on the operator's release of exactly those bytes, for the plan, code and settings that were frozen.
    An attempt that failed before its opening read no question and does not count."""
    frozen = manifest.get("frozen")
    if not frozen:
        raise Refused("refused: nothing is frozen")
    if frozen.get("code") != code():
        raise Refused("refused: the code changed after it was frozen")
    if not frozen["plan_sha256"] == manifest["plan_sha256"] == digest(doc_path(PLAN)):
        raise Refused("refused: this is not the approved plan")
    sealed = [entry["sha256"] for entry in manifest["keys"]["confirm"]]
    if manifest.get("release") != {"confirm": sealed, "frozen": identity(frozen)}:
        raise Refused("refused: these sealed questions are not released for what is frozen")
    if any(attempt["phase"] == "confirm" and "opened" in attempt for attempt in attempts):
        raise Refused("refused: the sealed questions were already opened")
    for entry in manifest["keys"]["confirm"]:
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

    def __init__(self, manifest: Mapping[str, Any], repository: Path, cleanup: ExitStack) -> None:
        config = manifest["stack"]
        self._manifest, self._repository, self._config = manifest, repository, config
        self._work = repository / manifest["work_dir"]
        for name in (config["container"], config["volume"]):
            if not name.startswith(OWN):
                raise Refused(f"refused: {name} is not one of this plan's own")
        for kind in ("volume", "container"):  # the last registered goes first
            cleanup.callback(
                subprocess.run,
                ["docker", *(["volume"] if kind == "volume" else []), "rm", "-f", config[kind]],
                capture_output=True,
                check=False,
            )
        root, memory, _password, self._client, self._gateway, self._settings, shipped = m1_scale._provision(
            {**config, "release_prefix": OWN}, repository, self._work, cleanup=cleanup
        )
        self._raw = FastembedEmbedder(
            root, memory.embedding, directory=shipped["embedding"]["artifact_directory"], threads=config["embedding_threads"]
        )
        self._cached = CachedEmbedder(self._raw, self._work / "embedding-cache.sqlite")
        self.profiles = shipped_profiles()
        self.lane = cleanup.enter_context(Lane())
        self._at: dict[str, tuple[str, Tree]] = {}
        self.trees: list[dict[str, Any]] = []

    def _session(self, repo: str, root: Path, *, timed: bool = False) -> MemorySession:
        embedder: Any = self._raw if timed else self._cached
        session = MemorySession(
            policy=FilePolicy(root),
            registration=ProjectRegistration(f"m7-{repo}", 1, f"git:m7-{repo}", str(root), created=False),
            storage_for=lambda scope: GatewayIndexStorage(self._settings, scope=scope),
            embedder_for=lambda: embedder,
            embedding_identity=embedder.identity,
            parser_version=PARSER,
            manifest_root=self._work / "manifests",
        )
        session._embedder = embedder  # it is never started: no pass may move the index under a measurement
        return session

    def _build(self, repo: str, snapshot: str, work: Callable[[MemorySession], object] | None = None) -> Tree:
        root = _lay_out(self._manifest, repo, snapshot, self._repository, "trees")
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
        launcher = m1_scale.psutil.Process(self._gateway.pid)
        pids = {"gateway": (launcher.children() or [launcher])[0].pid, "optimus": os.getpid()}
        with m1_scale._Sampler(pids, interval=0.05) as sampler:
            work()
        together = [sum(sample[1] for sample in samples) for samples in zip(*sampler.samples.values(), strict=False)]
        return round((max(together) + self._client.info("memory")["used_memory_rss"]) / 1048576, 1)

    def store(self) -> dict[str, Any]:
        return m1_scale._redis_facts(self._client, self._config["container"])


def _report(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"schema": "plan12-memory-m7.search.v1", "attempts": []}


def measure(phase: str, manifest: dict[str, Any], repository: Path) -> dict[str, Any]:
    """One attempt, on record before it starts and whatever becomes of it."""
    out = repository / manifest["report"]
    report = _report(out)
    if phase == "screen" and "lookups" not in manifest:
        raise Refused("refused: the baseline has not set the lookup counts")
    if phase == "confirm":
        may_confirm(manifest, report["attempts"], repository)
    m1_scale._require_psutil()
    spent = _oldest_first([*questions(manifest, "spent", repository), *questions(manifest, "development", repository)], repository)
    attempt: dict[str, Any] = {
        "phase": phase,
        "state": "started",
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "head": "hex:" + _git_out(repository, "rev-parse", "HEAD"),
        "code": code(),
        "machine": {"platform": platform.platform(), "python": platform.python_version(), "processors": os.cpu_count()},
        "sources": manifest["sources"],
        "keys": manifest["keys"],
    }
    report["attempts"].append(attempt)
    _save(out, report)
    started = time.perf_counter()

    def open_keys() -> list[Case]:
        """The one opening: checked again on what is on disk now, written down whole, and only then are the questions read."""
        may_confirm(manifest, _report(out)["attempts"], repository)
        attempt["opened"] = datetime.now(UTC).isoformat(timespec="seconds")
        try:
            _save(out, report)
        except BaseException:
            del attempt["opened"]
            raise
        return questions(manifest, "confirm", repository)

    try:
        with ExitStack() as cleanup:
            attempt["outside_connections"] = cleanup.enter_context(loopback_only())
            stack = Stack(manifest, repository, cleanup)
            attempt["trees"] = stack.trees
            if phase == "baseline":
                result = baseline(stack, spent)
            elif phase == "screen":
                result = screen(stack, spent, tuple(manifest["lookups"]), prompts=timing_prompts(spent))
            else:
                result = confirm(stack, open_keys, manifest["frozen"], prompts=timing_prompts(spent))
            attempt.update(state="complete", store=stack.store(), result=result)
    except BaseException as error:
        attempt.update(state="failed", error=_redacted(error) if "opened" in attempt else f"{type(error).__name__}: {error}")
        raise
    finally:
        attempt["seconds"] = round(time.perf_counter() - started, 1)
        _save(out, report)
    return result


def _redacted(error: BaseException) -> str:
    """Where it failed and how, without its words: after the opening they could hold a sealed question."""
    last = traceback.extract_tb(error.__traceback__)[-1]
    return f"{type(error).__name__} in {Path(last.filename).name}:{last.lineno}"


def _save(path: Path, value: object) -> None:
    """The whole file or none of it, on the disk before this returns: an opening must never be lost or half written."""
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.{os.getpid()}.partial")
    try:
        with partial.open("w", encoding="utf-8", newline="\n") as file:
            file.write(json.dumps(value, indent=1, sort_keys=True) + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="m7_evaluate")
    parser.add_argument("--phase", choices=("keys", "baseline", "screen", "confirm"), required=True)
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
    if options.phase == "baseline":
        broken = result["text_differs"] or result["unsafe"]
        if not broken:
            manifest["lookups"] = result["lookups"]
            _save(options.manifest, manifest)
        print(f"lookups {result['lookups']}, text differs for {len(result['text_differs'])}, unsafe {len(result['unsafe'])}")
        return bool(broken)
    if options.phase == "screen":
        manifest["frozen"] = {**result["frozen"], "code": code(), "plan_sha256": manifest["plan_sha256"]}
        _save(options.manifest, manifest)
        print(f"frozen: {result['frozen']}")
    print("\n".join(f"{name}: {row['verdict']}" for name, row in result["comparisons"].items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
