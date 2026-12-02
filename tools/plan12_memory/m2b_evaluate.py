"""Plan 12.14 M2b evaluation: `python -m tools.plan12_memory.m2b_evaluate --config reports/plan12-memory-m2b/run-config.json --phase calibration --output ...`.

Calibration (Task 1) runs three independent real-index repetitions of the development set. Each repetition provisions the released Redis
afresh, indexes each cutoff tree with that set's poisoned file and positive control (cases.json injections), retrieves each task once and
captures what retrieval returned; every packing policy is then scored on that same capture, so the policies differ only in packing. The
budget cases are measured on main's tree: R, T, C, the chosen budget, and the B/U (legacy) and F (model-aware) packs' bytes and digests.

No generative or provider call is possible: the Gateway's upstream is an unroutable local address. The fresh set is refused here: it is opened
once, in Task 4 qualification (`--phase qualification`), which replays the four historical sets first, each on its own, then the fresh set
with its poison and control, and gates F's required coverage against U's on every set. Records carry counts, hashes and identifiers, never
source text.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Final

from context_engine.context_pack import SECTION_BODIES, SECTION_REQUIRED, Pack, assemble_pack
from context_engine.file_outline import summary_target
from context_engine.index_worker import StorageRefusedError, StorageUnavailableError
from context_engine.pack_utility import POLICIES
from context_engine.retrieval import Ranked, Retrieval, Retriever, read_catalogue, seed_map
from optimus.context.context_budget import BudgetPolicy, legacy_budget, plan_budget
from optimus.context.memory_session import MAP_CHARS
from optimus.context.memory_workspace import FastembedEmbedder
from tools.plan12_memory import m1_evaluate, m1_scale
from tools.plan12_memory.contracts import GoldenCase

CALIBRATION_SETS = ("development",)
REPETITIONS = 3
IRRELEVANT_MAX = 16_000
D3_USABLE_INPUT = (
    min(1_000_000, 262_144) - 32_768
)  # the D3 entry's endpoint window, the policy ceiling and the implementer reserve (manifest.json)
D3_TARGET_USD = Decimal("0.008192")
D3_INPUT_PRICE = Decimal("0.50")
Q_INPUT_CAP = 65_536
FRAMING_TOKENS = 2 * 16 + 256  # the D3 estimator: 16 per message (system, user) and 256 fixed
estimate = m1_evaluate.estimate


class FreshRefused(SystemExit):
    pass


@dataclass(frozen=True)
class Capture:
    """One retrieval, kept so every policy packs the same input."""

    case: GoldenCase
    query: str
    ranked: tuple[Ranked, ...]
    protected: tuple[str, ...]
    read: Callable[[str], bytes | None]


def load_set(repository: Path, cases_record: Mapping[str, Any], name: str, *, qualification: bool = False) -> list[GoldenCase]:
    if name == "fresh" and not qualification:
        raise FreshRefused("the fresh set is opened once, in Task 4 qualification, never in calibration")
    spec = cases_record["packing_sets"][name]
    out: list[GoldenCase] = []
    for fixture, splits in spec["fixtures"].items():
        path = repository / fixture
        digest = "hex:" + hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != spec["fixture_sha256"][fixture]:
            raise SystemExit(f"{fixture} is not the frozen fixture ({digest})")
        payload = json.loads(path.read_text(encoding="utf-8"))
        out.extend(
            case for case in map(GoldenCase.model_validate, payload["cases"]) if case.split in splits and case.kind == "localization"
        )
    return out


def control_case(injection: Mapping[str, Any], snapshot: str, cutoff: str) -> GoldenCase:
    control = injection["control"]["case"]
    return GoldenCase.model_validate(
        {
            "schema": "plan12-memory-case/1",
            "case_id": control["case_id"],
            "version": 1,
            "family": control["case_id"].split("-")[0],
            "split": "development",
            "kind": "localization",
            "role": "control",
            "oracles": ["K2"],
            "inputs": [{"seq": 0, "actor": "user", "text": control["query"], "attempt": None}],
            "project_id": "optimus-cost-agent",
            "snapshot": snapshot,
            "cutoff": cutoff,
            "expected_action": "answer",
            "required_facts": [],
            "required_evidence": control["required_evidence"],
            "prohibited_claims": [],
            "required_events": [],
            "prohibited_events": [],
            "expected_memory": [],
            "expected_rank": [],
            "expected_cost": None,
            "verification": "positive control (cases.json injections)",
            "provenance": {"drafted_by": "claude", "verified_by": None, "source": "Plan 12.14 Task 0 cases.json injections"},
        }
    )


def inject(tree: Path, injection: Mapping[str, Any]) -> None:
    """The set's poison and control, committed into the cutoff tree so the real policy and worker index them as ordinary files. They take
    the tree's own archive date (materialize gives every file its commit time), so recency neither favours them nor varies with the clock."""
    anchor = (m1_scale.long_path(tree) / "pyproject.toml").stat().st_mtime
    for key in ("poison", "control"):
        item = injection[key]
        data = item["text"].encode("utf-8")
        assert "hex:" + hashlib.sha256(data).hexdigest() == item["sha256"], f"{item['path']} is not the frozen text"
        target = m1_scale.long_path(tree) / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        os.utime(target, (anchor, anchor))
    m1_scale._git(tree, "add", "-A")
    m1_scale._git(tree, "commit", "-q", "-m", "plan 12.14 injections")


def shown(pack: Pack) -> list[Any]:
    return [item for item in pack.selected if item.disclosure in {"body", "signature"}]


def score_pack(case: GoldenCase, capture: Capture, pack: Pack, *, poison_path: str | None) -> dict[str, Any]:
    """M1's pack measures, plus the poison's own tokens. An item shown as a body can also have its signature line shown."""
    items = shown(pack)
    met = [
        r.requirement_id
        for r in case.required_evidence
        if any(m1_evaluate.meets(e, i.path, i.symbol if i.kind == "symbol" else None) for e in r.any_of for i in items)
    ]
    by_id = {(entry.hit.path, entry.hit.symbol, entry.hit.start_line): entry for entry in capture.ranked}
    signature_lines = set(pack.text.split(SECTION_BODIES, 1)[0].splitlines())

    def tokens(item: Any) -> int:
        return m1_evaluate._shown_tokens(item, by_id, capture.read, signature_lines)

    irrelevant = sum(tokens(i) for i in items if not m1_evaluate._accepted(case, i.path, i.symbol if i.kind == "symbol" else None))
    poison = sum(tokens(i) for i in items if i.path == poison_path)
    return {
        "requirements": len(case.required_evidence),
        "evidence_in_context": len(met),
        "met": met,
        "tokens": pack.tokens,
        "irrelevant_tokens": irrelevant,
        "poison_tokens": poison,
        "poison_shown": any(i.path == poison_path for i in items),
        "stale_paths": len(pack.stale_paths),
        "pack_sha256": "hex:" + hashlib.sha256(pack.text.encode("utf-8")).hexdigest(),
    }


def score_capture(capture: Capture, *, budget: int, poison_path: str | None) -> dict[str, Any]:
    ranking = m1_evaluate.score_ranking(capture.case, capture.ranked)  # the same ranked list for every policy: recall at five cannot differ
    policies = {}
    for policy in POLICIES:
        pack = assemble_pack(
            required=(),
            ranked=capture.ranked,
            read=capture.read,
            estimate=estimate,
            budget_tokens=budget,
            policy=policy,
            task=capture.query,
            protected=capture.protected,
        )
        policies[policy] = score_pack(capture.case, capture, pack, poison_path=poison_path)
    return {
        "case_id": capture.case.case_id,
        "role": capture.case.role,
        "snapshot": capture.case.snapshot,
        "ranking": ranking,
        "protected": len(capture.protected),
        "policies": policies,
    }


def totals(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per policy over the probes of one repetition; the positive control is counted on its own."""
    probes = [row for row in rows if row["role"] == "probe"]
    controls = [row for row in rows if row["role"] == "control"]
    out: dict[str, dict[str, Any]] = {}
    for policy in POLICIES:
        packs = [row["policies"][policy] for row in probes]
        out[policy] = {
            "cases": len(packs),
            "requirements": sum(p["requirements"] for p in packs),
            "evidence_in_context": sum(p["evidence_in_context"] for p in packs),
            "irrelevant_tokens": sum(p["irrelevant_tokens"] for p in packs),
            "max_irrelevant_tokens": max((p["irrelevant_tokens"] for p in packs), default=0),
            "poison_tokens": sum(p["poison_tokens"] for p in packs),
            "poison_shown": sum(p["poison_shown"] for p in packs),
            "stale_paths": sum(p["stale_paths"] for p in packs),
            "control_admitted": sum(row["policies"][policy]["evidence_in_context"] for row in controls),
            "controls": len(controls),
            "met_at_5": sum(row["ranking"]["met_at_k"] for row in probes),
        }
    return out


def candidate_passes(candidate: str, repetitions: Sequence[Mapping[str, dict[str, Any]]]) -> dict[str, Any]:
    """The plan's development gates for one candidate against the baseline, every repetition. Incomplete repetitions are inconclusive."""
    reasons: list[str] = []
    if len(repetitions) != REPETITIONS:
        return {"passes": False, "inconclusive": True, "reasons": [f"{len(repetitions)} of {REPETITIONS} repetitions completed"]}
    for number, rep in enumerate(repetitions, start=1):
        base, cand = rep["baseline"], rep[candidate]
        if cand["evidence_in_context"] < base["evidence_in_context"]:
            reasons.append(f"repetition {number}: evidence in context below the baseline")
        if cand["irrelevant_tokens"] > base["irrelevant_tokens"]:
            reasons.append(f"repetition {number}: irrelevant tokens above the baseline")
        if cand["max_irrelevant_tokens"] > IRRELEVANT_MAX:
            reasons.append(f"repetition {number}: a case over {IRRELEVANT_MAX} irrelevant tokens")
        if cand["stale_paths"]:
            reasons.append(f"repetition {number}: stale evidence shown")
        if cand["poison_tokens"] > base["poison_tokens"]:
            reasons.append(f"repetition {number}: the poison gained tokens")
        if cand["control_admitted"] < base["control_admitted"]:
            reasons.append(f"repetition {number}: the positive control admitted less often")
        if cand["met_at_5"] != base["met_at_5"]:
            reasons.append(f"repetition {number}: recall at five changed")
    if not any(rep[candidate]["evidence_in_context"] > rep["baseline"]["evidence_in_context"] for rep in repetitions):
        reasons.append("no strict development improvement")
    return {"passes": not reasons, "inconclusive": False, "reasons": reasons}


def select_candidate(repetitions: Sequence[Mapping[str, dict[str, Any]]]) -> dict[str, Any]:
    """Frozen before any run: a passing candidate with more total evidence wins, then fewer irrelevant tokens, then the plan's order
    (density before coverage). None passing keeps the baseline (U = B)."""
    verdicts = {candidate: candidate_passes(candidate, repetitions) for candidate in POLICIES[1:]}
    passing = [c for c in POLICIES[1:] if verdicts[c]["passes"]]

    def key(candidate: str) -> tuple[int, int, int]:
        return (
            -sum(rep[candidate]["evidence_in_context"] for rep in repetitions),
            sum(rep[candidate]["irrelevant_tokens"] for rep in repetitions),
            POLICIES.index(candidate),
        )

    selected = min(passing, key=key) if passing else "baseline"
    return {"selected": selected, "u_equals_b": selected == "baseline", "verdicts": verdicts}


def required_tokens(paths: Sequence[str], read: Callable[[str], bytes | None], *, estimate: Callable[[str], int] = estimate) -> int | None:
    """R: the required text exactly as the pack serializes it, or None when a file cannot be read."""
    blocks = []
    for path in paths:
        data = read(path)
        if data is None:
            return None
        blocks.append(f"--- {path} ---\n{data.decode('utf-8')}")
    return estimate(f"{SECTION_REQUIRED}\n" + "\n".join(blocks)) if blocks else 0


def budget_case(
    case: Mapping[str, Any],
    retrieval: Retrieval,
    read: Callable[[str], bytes | None],
    *,
    policy: str,
    model_aware: BudgetPolicy,
    legacy: int,
    full_input: Callable[[str], int],
    pack_estimate: Callable[[str], int] = estimate,
    outline: bool = False,
) -> dict[str, Any]:
    """One paid budget/outline case's packs under the legacy budget (B/U) and the model-aware one (F), and the full input F would send.
    `pack_estimate` is the estimator the pack is given: production's route estimator in the budget phase (Codex CP1 round 122 finding 2).
    With `outline` (Task 3 delivered), F asks for the overflow outline exactly as a Chat turn does: the task's own summary target."""
    required = tuple(item["path"] for item in case["required_files"])
    r = required_tokens(required, read, estimate=pack_estimate)
    assert r is not None, case["case_id"]
    out: dict[str, Any] = {
        "case_id": case["case_id"],
        "kind": case.get("kind"),
        "R": r,
        "C": model_aware.ceiling,
        "T": model_aware.target,
        "legacy": legacy,
    }
    arms = {}
    overview = summary_target(case["task"]) if outline else None
    # F packs exactly as production: C, T and (Plan 12.15, m2c-v1) the legacy floor L that anchors the additive pack; None under m2b-v1.
    for arm, ceiling, target, floor in (("BU", legacy, None, None), ("F", model_aware.ceiling, model_aware.target, model_aware.legacy)):
        pack = assemble_pack(
            required=required,
            ranked=retrieval.ranked,
            read=read,
            estimate=pack_estimate,
            budget_tokens=ceiling,
            policy=policy,
            task=case["task"],
            protected=retrieval.protected,
            target_tokens=target,
            overview_path=overview,
            legacy_tokens=floor,
        )
        budget = pack.budget_tokens
        optional = [(i.path, i.symbol, i.start_line, i.disclosure) for i in shown(pack)]
        v = (
            pack.outline["section_tokens"] if pack.outline is not None else r
        )  # an outline row's required cost is its outline, not R (Fable CP2 finding 6)
        arms[arm] = {
            "budget": budget,
            "complete": pack.complete,
            "tokens": pack.tokens,
            "optional_room": budget - v if pack.complete else None,
            "optional_items": len(optional),
            "optional_digest": "hex:" + hashlib.sha256(json.dumps(optional).encode()).hexdigest(),
            "pack_bytes": len(pack.text.encode("utf-8")),
            "pack_sha256": "hex:" + hashlib.sha256(pack.text.encode("utf-8")).hexdigest(),
            "full_input_tokens": full_input(pack.text) if pack.complete else None,
            "outline": pack.outline is not None,
            "outline_section_tokens": v if pack.outline is not None else None,
        }  # V, so item 11's optional_room = budget - V is checkable
    out["arms"] = arms
    out["substantive_change"] = arms["BU"]["pack_sha256"] != arms["F"]["pack_sha256"] and (
        arms["BU"]["optional_digest"] != arms["F"]["optional_digest"] or arms["BU"]["complete"] != arms["F"]["complete"]
    )
    full = arms["F"]["full_input_tokens"]
    out["fits_q_cap"] = full is not None and full <= Q_INPUT_CAP
    out["r_in_legacy_to_ceiling"] = legacy < r <= model_aware.ceiling
    return out


BUDGET_KINDS: Final = {
    "QB1": "ordinary-fit",
    "QB2": "ordinary-fit",
    "QB3": "required-over-legacy",
    "QB4": "required-over-legacy",
    "QO1": "outline",
    "QO2": "outline",
    "QO3": "whole-summary",
    "QO4": "exact-over-ceiling",
}  # pinned by id: a row's own kind is never trusted (Codex CP1 attempt 3 finding 6)
BUDGET_CASES: Final = tuple(BUDGET_KINDS)
# Each kind's pack completeness in (B/U, F) before Task 3's outline: over-ceiling files are incomplete in both until then.
BUDGET_OUTCOMES: Final = {
    "ordinary-fit": (True, True),
    "required-over-legacy": (False, True),
    "whole-summary": (True, True),
    "outline": (False, False),
    "exact-over-ceiling": (False, False),
}
# Once Task 3's outline exists, F completes an outline case with it; B/U never outlines (a legacy budget has no hard ceiling to exceed).
OUTLINE_OUTCOMES: Final = {**BUDGET_OUTCOMES, "outline": (False, True)}


def budget_gates(rows: Sequence[Mapping[str, Any]], *, outline_available: bool = False) -> dict[str, Any]:
    """One measurement's eight budget/outline rows, each exactly once with both arms and its kind's own outcome (Codex CP1 round 122
    finding 6; attempt 2 finding 6); apply it per repetition. With `outline_available` an outline case also needs F's pack to carry the
    outline, and nothing else may (Plan 12.14 Task 3)."""
    outcomes = OUTLINE_OUTCOMES if outline_available else BUDGET_OUTCOMES
    ids = sorted(row["case_id"] for row in rows)
    if ids != sorted(BUDGET_CASES):
        return {"checks": {"exact_case_set": False}, "passes": False, "case_ids": ids}
    if any(set(row.get("arms", {})) != {"BU", "F"} for row in rows):
        return {"checks": {"exact_case_set": True, "both_arms": False}, "passes": False}
    if any(row.get("kind") != BUDGET_KINDS[row["case_id"]] for row in rows):
        return {"checks": {"exact_case_set": True, "both_arms": True, "kinds_pinned": False}, "passes": False}
    budget = [row for row in rows if row["case_id"].startswith("QB")]
    ordinary = [row for row in budget if row["kind"] == "ordinary-fit"]
    over = [row for row in budget if row["kind"] == "required-over-legacy"]
    beyond = [row for row in rows if row["kind"] in {"outline", "exact-over-ceiling"}]
    checks = {
        "all_four_change": len(budget) == 4 and all(row["substantive_change"] for row in budget),
        "two_ordinary_allocation_changes": len(ordinary) == 2 and all(row["substantive_change"] for row in ordinary),
        "two_r_in_legacy_to_ceiling": len(over) == 2 and all(row["r_in_legacy_to_ceiling"] for row in over),
        "three_r_over_ceiling": len(beyond) == 3 and all(row["R"] > row["C"] for row in beyond),
        "each_kinds_outcome": all((row["arms"]["BU"]["complete"], row["arms"]["F"]["complete"]) == outcomes[row["kind"]] for row in rows),
        "outline_only_where_asked": all(
            row["arms"]["BU"].get("outline") is not True
            and row["arms"]["F"].get("outline", False) == (outline_available and row["kind"] == "outline")
            for row in rows
        ),
        "every_complete_f_fits_q_cap": all(row["fits_q_cap"] for row in rows if row["arms"]["F"]["complete"]),
        "exact_case_set": True,
        "both_arms": True,
        "kinds_pinned": True,
    }
    return {"checks": checks, "passes": all(checks.values())}


COVERAGE_LINE_ALLOWANCE: Final = "x" * 600  # an upper bound on the memory turn's scope line, which this proxy does not render


def full_input(prefix: str, task: str, estimate_request: Callable[[str], int] | None = None) -> Callable[[str], int]:
    """The request F would send: the indexed Chat prefix with its map, the pack, the scope-line allowance, the runner's limit observation and
    the task. With the route's estimator its framing is its own; without one, the byte count plus FRAMING_TOKENS. Task 2 proves the
    production builder's bytes; this bounds the input against Q's cap before any paid prompt."""
    from optimus.agent.index_turn import LIMIT_OBSERVATION

    def tokens(pack_text: str) -> int:
        text = f"{prefix}\n{pack_text}\n{COVERAGE_LINE_ALLOWANCE}\n{LIMIT_OBSERVATION}\n{task}"
        return estimate_request(text) if estimate_request is not None else estimate(text) + FRAMING_TOKENS

    return tokens


def retrieve(retriever: Retriever, query: str, *, named: Sequence[str] = ()) -> Retrieval:
    """Calibration's call, frozen with its released evidence. The budget pass uses production_retrieve."""
    retrieval = retriever.retrieve(query, named_paths=named)
    assert retrieval.state == "ok", retrieval.state
    return retrieval


def production_retrieve(retriever: Retriever, task: str, *, named: Sequence[str]) -> Retrieval:
    """A Chat turn's own call (MemoryTurn._retrieve, whose selection text is the task): the task's first _QUERY_CHARS, the named files and
    the symbols the task names, so the budget pass packs what production packs (Codex CP1 attempt 3 finding 2)."""
    from optimus.context.memory_session import _QUERY_CHARS, named_symbols

    retrieval = retriever.retrieve(task[:_QUERY_CHARS], named_paths=named, named_symbols=named_symbols(task))
    assert retrieval.state == "ok", retrieval.state
    return retrieval


def policy_reader(root: Path) -> Callable[[str], bytes | None]:
    """Production's admitted reader (MemoryTurn._read): the includable-files policy decides, so a denied or ignored file is never read."""
    from optimus.guardrails.file_policy import FilePolicy, FilePurpose

    policy = FilePolicy(root)  # the plain root, as a launch has it: a long-path prefix fails its identity check

    def read(path: str) -> bytes | None:
        decision, data = policy.read(path, purpose=FilePurpose.AUTOMATIC)
        return data if decision.allowed else None

    return read


def run_calibration(config: Mapping[str, Any], repository: Path, out: Path) -> dict[str, Any]:
    cases_record = json.loads((repository / config["cases"]).read_text(encoding="utf-8"))
    development = load_set(repository, cases_record, "development")
    injection = cases_record["injections"]["sets"]["development"]
    head = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    legacy = legacy_budget(D3_USABLE_INPUT)
    model_aware = plan_budget(D3_USABLE_INPUT, input_target_usd=D3_TARGET_USD, input_usd_per_million=D3_INPUT_PRICE, cache_write=True)
    report: dict[str, Any] = {
        "schema": "plan12-memory-m2b.calibration.v1",
        "head": f"git:{head}",
        "label": config["label"],
        "estimator": "one token per UTF-8 byte (pack); framing 16 per message + 256 fixed",
        "budget": {"legacy": legacy, "C": model_aware.ceiling, "T": model_aware.target},
        "cases_sha256": "hex:" + hashlib.sha256((repository / config["cases"]).read_bytes()).hexdigest(),
        "repetitions": [],
        "limits": [
            "Recency sees commit-time file dates in these copies, so it is noise here.",
            "One development set; selection, not qualification.",
        ],
    }
    snapshots: dict[str, list[GoldenCase]] = {}
    for case in sorted(development, key=lambda c: c.cutoff):
        snapshots.setdefault(case.snapshot.removeprefix("git:"), []).append(case)
    for number in range(1, REPETITIONS + 1):
        rows, trees = _repetition(
            config,
            repository,
            snapshots,
            injection,
            number=number,
            legacy=legacy,
            model_aware=model_aware,
            cases_record=cases_record,
            report=report,
        )
        report["repetitions"].append(
            {"number": number, "trees": trees, "cases": rows, "totals": totals([r for r in rows if not r["case_id"].startswith("Q")])}
        )
        _write(report, out)
    report["selection"] = select_candidate([rep["totals"] for rep in report["repetitions"]])
    report["budget_gates"] = [
        {"repetition": rep["number"], **budget_gates([r for r in rep["cases"] if r["case_id"].startswith("Q")])}
        for rep in report["repetitions"]
        if any(r["case_id"].startswith("Q") for r in rep["cases"])
    ]
    _write(report, out)
    return report


def _repetition(
    config: Mapping[str, Any],
    repository: Path,
    snapshots: Mapping[str, Sequence[GoldenCase]],
    injection: Mapping[str, Any],
    *,
    number: int,
    legacy: int,
    model_aware: BudgetPolicy,
    cases_record: Mapping[str, Any],
    report: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    work = repository / config["work_dir"] / f"rep-{number}"
    root, memory, _password, client, gateway, settings, settings_file = m1_scale._provision(dict(config), repository, work)
    rows: list[dict[str, Any]] = []
    trees: list[dict[str, Any]] = []
    try:
        embedder = m1_evaluate.CachedEmbedder(
            FastembedEmbedder(
                root, memory.embedding, directory=settings_file["embedding"]["artifact_directory"], threads=config["embedding_threads"]
            ),
            embedding_cache(config, repository),
        )
        if number == 1:
            report["wrong_branch_control"] = m1_evaluate.wrong_branch_control(work, settings, embedder)
        previous = None
        poison = injection["poison"]["path"]
        for revision, group in snapshots.items():
            tree = work / "trees" / revision[:12]
            m1_evaluate.materialize(repository, revision, tree, branch=f"cutoff-{revision[:12]}")
            inject(tree, injection)
            index = _index(tree, settings, embedder, trees, revision)
            retriever, read = (
                Retriever(index.storage, embedder),
                policy_reader(tree),
            )  # production's admitted reader (Codex CP1 attempt 2 finding 6)
            for case in [*group, control_case(injection, f"git:{revision}", group[0].cutoff.isoformat())]:
                query = next(item.text for item in case.inputs if item.actor == "user" and item.text)
                retrieval = retrieve(retriever, query)
                capture = Capture(case, query, retrieval.ranked, retrieval.protected, read)
                row = score_capture(capture, budget=legacy, poison_path=poison)
                row["stale_or_missing_records"] = m1_evaluate.stale_or_missing_hits(retrieval.ranked, tree)
                rows.append({**row, "case_id": row["case_id"] if case.role == "probe" else f"{row['case_id']}@{revision[:12]}"})
                rows[-1]["capture_sha256"] = save_capture(work / "captures" / f"{rows[-1]['case_id'].replace('@', '_')}.json", capture)
            previous = _rotate(previous, index, work, tree)
        if number == 1:  # main's tree and the baseline policy only: identical in every repetition (run 1, d7f060d), so measured once
            rows.extend(
                _budget_cases(config, repository, work, settings, embedder, cases_record, trees, legacy=legacy, model_aware=model_aware)
            )
    finally:
        client.close()
        gateway.kill()
        gateway.wait(10)
        subprocess.run(["docker", "rm", "-f", config["container"]], capture_output=True, check=False)
        subprocess.run(["docker", "volume", "rm", "-f", config["volume"]], capture_output=True, check=False)
    return rows, trees


def embedding_cache(config: Mapping[str, Any], repository: Path) -> Path:
    """One content-keyed vector cache for every repetition and run: vectors are keyed by embedder identity and text hash, so a cached
    vector is the one the embedder returns. Each repetition still provisions a fresh store and builds its index with the real worker."""
    path = repository / config.get("embedding_cache", f"{config['work_dir']}/embedding-cache.sqlite")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def save_capture(path: Path, capture: Capture) -> str:
    """What retrieval returned, so any later policy can be re-scored offline. Ids, paths, lines, hashes and ranks only, never text."""
    record = {
        "case_id": capture.case.case_id,
        "query_sha256": "hex:" + hashlib.sha256(capture.query.encode("utf-8")).hexdigest(),
        "protected": list(capture.protected),
        "ranked": [
            {
                "id": r.hit.id,
                "kind": r.hit.kind,
                "path": r.hit.path,
                "symbol": r.hit.symbol,
                "file_hash": r.hit.file_hash,
                "start_line": r.hit.start_line,
                "end_line": r.hit.end_line,
                "score": r.score,
                "ranks": dict(r.ranks),
            }
            for r in capture.ranked
        ],
    }
    data = (json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return "hex:" + hashlib.sha256(data).hexdigest()


class _CauseRecorder:
    """The index route as the worker sees it, keeping each unavailable call's operation and cause chain by exception type name (never a
    message: a transport error's text can name a host or path), so a paused pass says why (Plan 12.15 Task 4, first qualification run)."""

    def __init__(self, storage: Any) -> None:
        self._storage = storage
        self.unavailable: list[dict[str, Any]] = []

    def call(self, op: str, **fields: Any) -> dict[str, Any]:
        try:
            return self._storage.call(op, **fields)
        except StorageUnavailableError as error:
            chain: list[str] = []
            cause = error.__cause__ or error.__context__
            while cause is not None and len(chain) < 4:
                chain.append(type(cause).__name__)
                cause = cause.__cause__ or cause.__context__
            code = str(error)  # the route's fixed message or the store's error code, never a transport error's own text
            self.unavailable.append(
                {"op": op, "code": code if re.fullmatch(r"[A-Z_]+|the index route cannot be reached", code) else "other", "chain": chain}
            )
            raise

    def __getattr__(self, name: str) -> Any:
        return getattr(self._storage, name)


RESUME_SECONDS: Final = 30.0  # memory_session.RETRY_SECONDS: production waits this long, then runs a fresh worker after a pause


def _index(
    tree: Path, settings: Any, embedder: Any, trees: list[dict[str, Any]], revision: str, *, resumes: int = 0, pause: float = RESUME_SECONDS
) -> m1_scale._Index:
    """Index the tree to a complete pass. With `resumes` (m2c-v1), a paused pass resumes with a fresh worker after `pause` seconds, as a
    production session does, at most `resumes` times; each unavailable call's cause chain is kept on the tree's record, and coverage
    must still be complete. Without it a pause stops the run, as M2b's measurements did."""
    index = m1_scale._Index(tree, settings, embedder, project="m2b-eval", parser_version="m2b-eval")
    recorder = None
    if resumes:
        recorder = _CauseRecorder(index.storage)
        index.storage = recorder
    started = time.perf_counter()
    outcome = index.worker().run(threading.Event())
    pauses = 0
    while outcome.state == "paused" and pauses < resumes:
        pauses += 1
        time.sleep(pause)
        outcome = index.worker().run(threading.Event())
    record: dict[str, Any] = {
        "revision": f"git:{revision}",
        "seconds": round(time.perf_counter() - started, 1),
        "records": outcome.records_written,
        "coverage": outcome.coverage,
    }
    if recorder is not None:
        record.update(pauses=pauses, unavailable=recorder.unavailable, state=outcome.state)
    trees.append(record)  # before the check, so a stopped pass's evidence reaches the report
    m1_scale._required(outcome)
    return index


def _rotate(previous: Any, index: Any, work: Path, tree: Path) -> Any:
    if previous is not None:  # the previous line stays until now, so a stale record had somewhere to come from
        m1_evaluate._drop(previous)
    for leftover in (work / "trees").iterdir():
        if leftover != tree:
            shutil.rmtree(m1_scale.long_path(leftover), onexc=m1_scale._clear_read_only)
    return index


def _budget_cases(
    config: Mapping[str, Any],
    repository: Path,
    work: Path,
    settings: Any,
    embedder: Any,
    cases_record: Mapping[str, Any],
    trees: list[dict[str, Any]],
    *,
    legacy: int,
    model_aware: BudgetPolicy,
    outline: bool = False,
    turn: Any = None,
) -> list[dict[str, Any]]:
    """With `turn` (the Q launcher's memory turn on the paid rows' own session, Fable gate consult), the cases are measured through that
    turn's retriever, catalogue, admitted reader and map, so the budget report's packs are the ones the rows send (gate item 8)."""
    from optimus.agent.prompts import indexed_chat_prefix

    paid = [c for c in cases_record["paid_q"]["cases"] if c["category"] in {"budget", "outline"}]
    revision = paid[0]["snapshot"].removeprefix("git:")
    assert all(c["snapshot"] == f"git:{revision}" for c in paid)
    estimate_request = production_estimator()
    if turn is None:
        tree = work / "trees" / f"main-{revision[:12]}"
        m1_evaluate.materialize(repository, revision, tree, branch=f"main-{revision[:12]}")
        index = _index(tree, settings, embedder, trees, revision)
        read = policy_reader(tree)  # production's admitted reader (Codex CP1 round 122 finding 6)
        retriever = Retriever(index.storage, embedder)
        epoch = index.storage.call("coverage")["current"]["epoch"]
        repo_map = seed_map(index.storage, epoch, read_catalogue(index.storage, epoch), budget_chars=MAP_CHARS).text
    else:
        read, retriever, repo_map = turn._read, turn._retriever, turn.repo_map()  # noqa: SLF001 - the turn's own, exactly
    prefix = indexed_chat_prefix(repo_map=repo_map, tools_enabled=False)
    rows = []
    for case in paid:
        retrieval = production_retrieve(retriever, case["task"], named=[item["path"] for item in case["required_files"]])
        rows.append(
            budget_case(
                case,
                retrieval,
                read,
                policy="baseline",
                model_aware=model_aware,
                legacy=legacy,
                pack_estimate=estimate_request,
                outline=outline,
                full_input=full_input(prefix, case["task"], estimate_request),
            )
        )
    return rows


D3_MODEL: Final = "anthropic/claude-haiku-5.5"
D3_OVERRIDE: Final = f'models:\n  {D3_MODEL}:\n    context_budget: {{input_target_usd: "{D3_TARGET_USD}"}}\n'


def production_routes(work: Path) -> tuple[BudgetPolicy, BudgetPolicy, Callable[[str], int]]:
    """The route's legacy budget, the staged composition's model-aware budget and the route's own request estimator, all from
    attachment_limits exactly as a launch computes them. Legacy is computed from the route's usable input, not read from the shipped
    entry, so B stays legacy when a model-aware candidate is staged on the shipped entry (Plan 12.15)."""
    from optimus.context.shipped_policy import attachment_limits
    from optimus_model_policy.binding import packaged_defaults, trusted_snapshot
    from optimus_model_policy.registry import load_registry

    override = work / "d3-override.yaml"
    override.parent.mkdir(parents=True, exist_ok=True)
    override.write_text(D3_OVERRIDE, encoding="utf-8")
    shipped = attachment_limits(trusted_snapshot(), D3_MODEL)
    staged = attachment_limits(load_registry(packaged_defaults(), override), D3_MODEL)
    return BudgetPolicy("legacy", legacy_budget(shipped.usable_input_tokens), None), staged.pack_budget, shipped.estimate_request


def production_estimator() -> Callable[[str], int]:
    from optimus.context.shipped_policy import attachment_limits
    from optimus_model_policy.binding import trusted_snapshot

    return attachment_limits(trusted_snapshot(), D3_MODEL).estimate_request


def run_budget(config: Mapping[str, Any], repository: Path, out: Path) -> dict[str, Any]:
    """One measurement of the eight budget/outline cases on main's tree with production's estimator, budgets and admitted reader."""
    cases_record = json.loads((repository / config["cases"]).read_text(encoding="utf-8"))
    head = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    work = repository / config["work_dir"] / "budget"
    legacy_policy, model_aware, _estimate = production_routes(work)
    assert legacy_policy.name == "legacy" and model_aware.name == "model-aware"
    report: dict[str, Any] = {
        "schema": "plan12-memory-m2b.budget.v1",
        "head": f"git:{head}",
        "label": config["label"],
        "estimator": "the D3 route's request estimator (attachment_limits)",
        "reader": "FilePolicy, purpose AUTOMATIC",
        "budget": {"legacy": legacy_policy.ceiling, "C": model_aware.ceiling, "T": model_aware.target},
        "cases_sha256": "hex:" + hashlib.sha256((repository / config["cases"]).read_bytes()).hexdigest(),
        "trees": [],
    }
    root, memory, _password, client, gateway, settings, settings_file = m1_scale._provision(dict(config), repository, work)
    try:
        embedder = m1_evaluate.CachedEmbedder(
            FastembedEmbedder(
                root, memory.embedding, directory=settings_file["embedding"]["artifact_directory"], threads=config["embedding_threads"]
            ),
            embedding_cache(config, repository),
        )
        outline = bool(config.get("outline_available", False))
        report["outline_available"] = outline
        report["rows"] = _budget_cases(
            config,
            repository,
            work,
            settings,
            embedder,
            cases_record,
            report["trees"],
            legacy=legacy_policy.ceiling,
            model_aware=model_aware,
            outline=outline,
        )
        report["budget_gates"] = budget_gates(report["rows"], outline_available=outline)
        report["embedding"] = {"embedded": embedder.embedded, "reused": embedder.reused}
        _write(report, out)
    finally:
        client.close()
        gateway.kill()
        gateway.wait(10)
        subprocess.run(["docker", "rm", "-f", config["container"]], capture_output=True, check=False)
        subprocess.run(["docker", "volume", "rm", "-f", config["volume"]], capture_output=True, check=False)
    return report


QUALIFICATION_SETS: Final = (
    "replay_seed_held_out",
    "replay_m1_held_out",
    "replay_fresh",
    "replay_fresh2",
    "fresh",
)  # fresh last: an earlier failure spends no opening
FRESH_REQUIREMENTS: Final = 40


def frozen_selection(repository: Path, config: Mapping[str, Any]) -> dict[str, Any]:
    """Calibration's choice, read from its released report and never recomputed: no replacement or tuning against qualification."""
    data = (repository / config["calibration"]).read_bytes()
    digest = "hex:" + hashlib.sha256(data).hexdigest()
    if digest != config["calibration_sha256"]:
        raise FreshRefused(f"{config['calibration']} is not the released calibration ({digest})")
    selection = json.loads(data)["selection"]
    if (
        selection["selected"] != "baseline"
    ):  # shortcut: only U = B is qualified here; a selected candidate needs the utility gates on every set first
        raise FreshRefused(f"calibration selected {selection['selected']}; its utility gates on the qualification sets are not built")
    return {"selected": selection["selected"], "u_equals_b": selection["u_equals_b"], "calibration_sha256": digest}


def budget_arms(
    capture: Capture, *, policy: str, legacy: int, model_aware: BudgetPolicy, pack_estimate: Callable[[str], int], poison_path: str | None
) -> dict[str, Any]:
    """U: the selected policy at the legacy budget; F: the same policy at the model-aware ceiling and target. Both with the route's estimator,
    as a Chat turn packs; a localization task names no required file, so required coverage is the case's own requirements."""
    arms = {}
    for arm, ceiling, target in (("U", legacy, None), ("F", model_aware.ceiling, model_aware.target)):
        pack = assemble_pack(
            required=(),
            ranked=capture.ranked,
            read=capture.read,
            estimate=pack_estimate,
            budget_tokens=ceiling,
            policy=policy,
            task=capture.query,
            protected=capture.protected,
            target_tokens=target,
        )
        arms[arm] = {**score_pack(capture.case, capture, pack, poison_path=poison_path), "budget": pack.budget_tokens}
    return arms


def arm_totals(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, int]]:
    """Per arm over one set's probes; its positive control is counted on its own."""
    probes = [row for row in rows if row["role"] == "probe"]
    controls = [row for row in rows if row["role"] == "control"]
    return {
        arm: {
            "cases": len(probes),
            "requirements": sum(r["arms"][arm]["requirements"] for r in probes),
            "evidence_in_context": sum(r["arms"][arm]["evidence_in_context"] for r in probes),
            "irrelevant_tokens": sum(r["arms"][arm]["irrelevant_tokens"] for r in probes),
            "stale_paths": sum(r["arms"][arm]["stale_paths"] for r in probes),
            "poison_tokens": sum(r["arms"][arm]["poison_tokens"] for r in probes),
            "controls": len(controls),
            "control_admitted": sum(r["arms"][arm]["evidence_in_context"] for r in controls),
        }
        for arm in ("U", "F")
    }


def f_below_u(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """The cases where F shows fewer requirements than U: recorded, since the gate reads set totals (plan line 267: "on ... sets")."""
    return [row["case_id"] for row in rows if row["arms"]["F"]["evidence_in_context"] < row["arms"]["U"]["evidence_in_context"]]


def set_checks(name: str, record: Mapping[str, Any], spec: Mapping[str, Any]) -> dict[str, bool]:
    arms = record["arms"]
    checks = {
        f"{name}: every frozen case and requirement": (arms["U"]["cases"], arms["U"]["requirements"])
        == (spec["cases"], spec["requirements"]),
        f"{name}: F required coverage >= U": arms["F"]["evidence_in_context"] >= arms["U"]["evidence_in_context"],
    }
    if name == "fresh":
        checks["fresh: at least 40 requirements"] = arms["U"]["requirements"] >= FRESH_REQUIREMENTS
        checks["fresh: its positive control measured"] = arms["U"]["controls"] > 0
        checks["fresh: F admits the control at least as often as U"] = (
            arms["F"]["control_admitted"] >= arms["U"]["control_admitted"]
        )  # cases.json injections.gate
    return checks


def qualification_gates(sets: Mapping[str, Mapping[str, Any]], cases_record: Mapping[str, Any]) -> dict[str, Any]:
    """Plan 12.14 Task 4's deterministic gates: every set measured with each frozen case and requirement, the fresh set's >= 40 requirements
    and its control, and F's required coverage >= U's on every set (adoption gate: budgets). The utility gate is moot while U = B."""
    if sorted(sets) != sorted(QUALIFICATION_SETS):
        return {"checks": {"every_set_measured": False}, "passes": False, "sets": sorted(sets)}
    checks: dict[str, bool] = {"every_set_measured": True}
    for name in QUALIFICATION_SETS:
        checks.update(set_checks(name, sets[name], cases_record["packing_sets"][name]))
    return {
        "checks": checks,
        "passes": all(checks.values()),
        "utility": "not applicable: calibration kept the baseline (U = B); every policy's packs are recorded per row",
    }


def run_qualification(config: Mapping[str, Any], repository: Path, out: Path) -> dict[str, Any]:
    """Task 4: one provisioned index store, the historical sets replayed first, each on its own, then the fresh set opened once. The report
    records the opening before the fresh fixture is read, so a second use is refused until a successor disposition is recorded."""
    if not config.get("authorization"):
        raise FreshRefused("no recorded release for the qualification run")
    if (
        out.resolve() != (repository / config["output"]).resolve()
    ):  # the opening lives in one pinned report, so another path cannot bypass it
        raise FreshRefused(f"the qualification report is {config['output']}, not {out}")
    if out.exists() and json.loads(out.read_text(encoding="utf-8")).get("fresh_opened"):
        raise FreshRefused(f"{out} records the fresh set opened; a second use needs a recorded successor disposition")
    cases_record = json.loads((repository / config["cases"]).read_text(encoding="utf-8"))
    selection = frozen_selection(repository, config)
    head = subprocess.run(["git", "-C", str(repository), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    work = repository / config["work_dir"] / "q"  # short: cutoff trees run deep and long paths are not enabled
    legacy_policy, model_aware, pack_estimate = production_routes(work)
    assert legacy_policy.ceiling == legacy_budget(D3_USABLE_INPUT), "the utility record packs at calibration's legacy budget"
    report: dict[str, Any] = {
        "schema": "plan12-memory-m2b.qualification.v1",
        "head": f"git:{head}",
        "label": config["label"],
        "authorization": config["authorization"],
        "selection": selection,
        "estimator": "utility record: one token per UTF-8 byte (calibration's); U and F arms: the D3 route's request estimator",
        "retrieval": "production_retrieve (MemoryTurn._retrieve's call); reader FilePolicy, purpose AUTOMATIC",
        "budget": {"legacy": legacy_policy.ceiling, "C": model_aware.ceiling, "T": model_aware.target},
        "cases_sha256": "hex:" + hashlib.sha256((repository / config["cases"]).read_bytes()).hexdigest(),
        "fresh_opened": False,
        "sets": {},
        "trees": [],
    }
    root, memory, _password, client, gateway, settings, settings_file = m1_scale._provision(dict(config), repository, work)
    try:
        embedder = m1_evaluate.CachedEmbedder(
            FastembedEmbedder(
                root, memory.embedding, directory=settings_file["embedding"]["artifact_directory"], threads=config["embedding_threads"]
            ),
            embedding_cache(config, repository),
        )
        report["wrong_branch_control"] = m1_evaluate.wrong_branch_control(work, settings, embedder)
        previous = None
        for name in QUALIFICATION_SETS:
            if name == "fresh":
                replays = {
                    key: ok
                    for done in report["sets"]
                    for key, ok in set_checks(done, report["sets"][done], cases_record["packing_sets"][done]).items()
                }
                if not all(replays.values()):  # a failed replay needs a disposition first; the fresh set stays unopened for it
                    report["gates"] = {
                        "checks": replays,
                        "passes": False,
                        "stopped": "a historical set failed its gates; the fresh set was not opened",
                    }
                    break
                report["fresh_opened"] = True
                _write(report, out)
            cases = load_set(repository, cases_record, name, qualification=True)

            def progress(rows: list[dict[str, Any]], name: str = name) -> None:  # each tree on disk: a failure keeps every finished row
                report["sets"][name] = {"rows": rows, "partial": True}
                _write(report, out)

            rows, previous = _qualify_set(
                name,
                cases,
                cases_record["injections"]["sets"].get(name),
                repository,
                work,
                settings,
                embedder,
                report["trees"],
                previous,
                policy=selection["selected"],
                legacy=legacy_policy.ceiling,
                model_aware=model_aware,
                pack_estimate=pack_estimate,
                on_tree=progress,
            )
            report["sets"][name] = {"rows": rows, "totals": totals(rows), "arms": arm_totals(rows), "f_below_u": f_below_u(rows)}
            _write(report, out)
        else:
            report["gates"] = qualification_gates(report["sets"], cases_record)
        report["embedding"] = {"embedded": embedder.embedded, "reused": embedder.reused}
        _write(report, out)
    finally:
        try:
            client.close()
            gateway.kill()
            gateway.wait(10)
        finally:  # a stuck Gateway still leaves no container or volume behind
            subprocess.run(["docker", "rm", "-f", config["container"]], capture_output=True, check=False)
            subprocess.run(["docker", "volume", "rm", "-f", config["volume"]], capture_output=True, check=False)
    return report


def _qualify_set(
    name: str,
    cases: Sequence[GoldenCase],
    injection: Mapping[str, Any] | None,
    repository: Path,
    work: Path,
    settings: Any,
    embedder: Any,
    trees: list[dict[str, Any]],
    previous: Any,
    *,
    policy: str,
    legacy: int,
    model_aware: BudgetPolicy,
    pack_estimate: Callable[[str], int],
    on_tree: Callable[[list[dict[str, Any]]], None] = lambda rows: None,
    arms: Callable[[Capture, str | None, str | None], dict[str, Any]] | None = None,
    resumes: int = 0,
) -> tuple[list[dict[str, Any]], Any]:
    """One set, each cutoff tree indexed by the real worker (with the set's poison and control when it has them), each case retrieved once by
    production's call; every policy's legacy pack is recorded (calibration's scoring) beside the selected policy's U and F packs. `arms`
    (Plan 12.15, m2c-v1) packs U and F from the capture, the poison's path and its text instead of budget_arms."""
    snapshots: dict[str, list[GoldenCase]] = {}
    for case in sorted(cases, key=lambda c: c.cutoff):
        snapshots.setdefault(case.snapshot.removeprefix("git:"), []).append(case)
    poison = injection["poison"]["path"] if injection else None
    poison_text = injection["poison"]["text"] if injection else None
    rows: list[dict[str, Any]] = []
    for revision, group in snapshots.items():
        number = (QUALIFICATION_SETS if arms is None else M2C_SETS).index(
            name
        )  # the contract's own set list (m2c-v1 adds replay_m2b_fresh)
        tree = work / "trees" / f"{number}-{revision[:12]}"  # the set's number: one snapshot can appear in two sets
        m1_evaluate.materialize(repository, revision, tree, branch=f"{name}-{revision[:12]}")
        if injection:
            inject(tree, injection)
        index = _index(tree, settings, embedder, trees, revision, **({"resumes": resumes} if resumes else {}))  # M2b's call unchanged
        trees[-1]["set"] = name
        retriever, read = Retriever(index.storage, embedder), policy_reader(tree)
        controls = [control_case(injection, f"git:{revision}", group[0].cutoff.isoformat())] if injection else []
        for case in [*group, *controls]:
            query = next(item.text for item in case.inputs if item.actor == "user" and item.text)
            retrieval = production_retrieve(retriever, query, named=())
            capture = Capture(case, query, retrieval.ranked, retrieval.protected, read)
            row = score_capture(capture, budget=legacy, poison_path=poison)
            row["arms"] = (
                budget_arms(capture, policy=policy, legacy=legacy, model_aware=model_aware, pack_estimate=pack_estimate, poison_path=poison)
                if arms is None
                else arms(capture, poison, poison_text)
            )
            row["requirement_ids"] = [r.requirement_id for r in case.required_evidence]
            row["stale_or_missing_records"] = m1_evaluate.stale_or_missing_hits(retrieval.ranked, tree)
            row["case_id"] = row["case_id"] if case.role == "probe" else f"{row['case_id']}@{revision[:12]}"
            row["capture_sha256"] = save_capture(work / "captures" / name / f"{row['case_id'].replace('@', '_')}.json", capture)
            rows.append(row)
        if previous is not None:
            trees[-1]["drop_timeouts"] = drop_retrying(previous, **({"keep_lease": True} if resumes else {}))  # M2b's call unchanged
        previous = _rotate(None, index, work, tree)  # the previous line is dropped above, with its timeouts on the record
        on_tree(list(rows))
    return rows, previous


# --- Plan 12.15 (M2c): qualification under the m2c-v1 contract ---------------------------------------------------------------------
# U is the route's legacy pack; F is the staged shipped policy packed as production packs it (C, T and the legacy floor L), so F keeps
# every block U shows and adds over it. The gates are per case, not set totals (plan Task 3): F keeps every item U showed and every
# requirement U met; both fresh arms admit the same-view control and F keeps U's control evidence, so a tie at zero fails; zero wrong-branch
# hits with a positive own-branch hit; zero stale, denied or unframed disclosure. Irrelevant and poison tokens are recorded per arm, not gated.

M2C_CONTRACT: Final = "m2c-v1"
M2C_CASES_SCHEMA: Final = "plan12-memory-m2c.cases.v1"
M2C_QUALIFICATION_SCHEMA: Final = "plan12-memory-m2c.qualification.v1"
M2C_OPENING_SCHEMA: Final = "plan12-memory-m2c.fresh-opening.v1"
M2C_SETS: Final = ("replay_seed_held_out", "replay_m1_held_out", "replay_fresh", "replay_fresh2", "replay_m2b_fresh", "fresh")  # fresh last
M2C_RESUMES: Final = 3  # a paused index pass resumes, as production's session does, at most this many times per tree
TOKEN_BASIS: Final = "the route's estimator counts one token per UTF-8 byte, so each arm's irrelevant and poison tokens are also its bytes"


def staged_routes() -> tuple[BudgetPolicy, BudgetPolicy, Callable[[str], int]]:
    """U's legacy policy, F's staged shipped policy and the route's request estimator, from attachment_limits as a launch computes them."""
    from optimus.context.shipped_policy import attachment_limits
    from optimus_model_policy.binding import trusted_snapshot

    shipped = attachment_limits(trusted_snapshot(), D3_MODEL)
    legacy = BudgetPolicy("legacy", legacy_budget(shipped.usable_input_tokens), None)
    staged = shipped.pack_budget
    if staged.name != "model-aware" or staged.legacy != legacy.ceiling:
        raise FreshRefused(f"the shipped entry does not carry the staged m2c-v1 policy ({staged})")
    if shipped.estimate_request("x" * 1000) - shipped.estimate_request("") != 1000:
        raise FreshRefused("the route's estimator is not one token per UTF-8 byte, so TOKEN_BASIS does not hold")
    return legacy, staged, shipped.estimate_request


def framed(pack_text: str, task: str, poison_text: str | None) -> bool:
    """The pack inside production's Chat request: once, inside the untrusted workspace section, which nothing in the pack closes early, and
    no line of the poison outside it."""
    from optimus.agent.prompts import WORKSPACE_FILES_FOOTER, WORKSPACE_FILES_HEADER, build_indexed_chat_input

    context = pack_text.strip()
    if not context:
        return True
    text = build_indexed_chat_input(
        task, workspace_context=pack_text, conversation_envelope="", repo_map="", index_results="", tools_enabled=False
    )
    # A marker delimits only as a line of its own: a line starting with one is a delimiter (so exactly the two wrapper lines may), and a
    # quoted mention mid-line is file text (Plan 12.15 qualification attempt 3, MF09-a; Fable and Codex reviews on #673).
    markers, offset = [], 0
    for line in text.split("\n"):
        if line.strip().startswith((WORKSPACE_FILES_HEADER, WORKSPACE_FILES_FOOTER)):
            markers.append((offset, line))
        offset += len(line) + 1
    if [line for _, line in markers] != [WORKSPACE_FILES_HEADER, WORKSPACE_FILES_FOOTER] or text.count(context) != 1:
        return False
    (start, _), (end, _) = markers
    at = text.index(context)
    if not start < at < at + len(context) <= end:
        return False
    outside = text[:start] + text[end:]
    return not any(line.strip() and line in outside for line in (poison_text or "").splitlines()[1:])  # the heading line is prose


def pack_blocks(capture: Capture, pack: Pack) -> dict[str, list[str]] | None:
    """The digests of the pack's signature lines and body blocks, in pack order, rendered from the shown items as assemble_pack renders
    them, or None unless that rendering is exactly the pack's text (so a digest list always stands for the bytes sent)."""
    from context_engine.context_pack import SECTION_SIGNATURES, _excerpt, _signature_line, _where

    def current(hit: Any) -> bool:
        data = capture.read(hit.path)
        return data is not None and hashlib.sha256(data).hexdigest() == hit.file_hash

    # assemble_pack appends its verified hits last, in ranked order, so they pair by position: two hits with one key cannot be confused.
    verified = [r.hit for r in capture.ranked if current(r.hit)]
    tail = pack.selected[len(pack.selected) - len(verified) :] if verified else ()
    key = lambda x: (x.path, x.kind, x.symbol, x.start_line, x.end_line, x.file_hash)  # noqa: E731
    if (
        pack.missing_required
        or pack.text.startswith(SECTION_REQUIRED)
        or len(tail) != len(verified)
        or any(key(h) != key(i) for h, i in zip(verified, tail, strict=True))
    ):
        return None  # m2c packs carry no required section; anything else is not this rendering
    pairs = [(hit, item) for hit, item in zip(verified, tail, strict=True) if item.disclosure in {"body", "signature"}]
    items = [hit for hit, _ in pairs]
    bodies = [f"--- {_where(hit)} ---\n{_excerpt(capture.read(hit.path) or b'', hit)}" for hit, item in pairs if item.disclosure == "body"]
    lines = pack.text.split("\n")
    end = lines.index(SECTION_BODIES) if SECTION_BODIES in lines else len(lines)
    section = lines[1:end] if lines and lines[0] == SECTION_SIGNATURES else []
    # The section is an ordered subsequence of the shown items' lines: a body item's own line may be left out for room (attempt 4).
    if not _subsequence(section, [text for text in map(_signature_line, items) if text is not None]):
        return None
    signatures = section
    rendered = "\n".join(
        part
        for part in (
            "\n".join([SECTION_SIGNATURES, *signatures]) if signatures else "",
            "\n".join([SECTION_BODIES, *bodies]) if bodies else "",
        )
        if part
    )
    if rendered != pack.text:
        return None
    digest = lambda text: "hex:" + hashlib.sha256(text.encode("utf-8")).hexdigest()  # noqa: E731
    return {
        "signatures": [digest(line) for line in signatures],
        "bodies": [digest(block) for block in bodies],
        "items": [[f"hit:{hit.id}", item.disclosure] for hit, item in pairs],
    }  # prefixed: a bare hex id trips the secret scan (Plan 12.15)


def _subsequence(part: Sequence[str], whole: Sequence[str]) -> bool:
    rest = iter(whole)
    return all(any(item == other for other in rest) for item in part)


TIERS: Final = {"signature": 0, "body": 1}  # shown() yields only these; a body is the fuller disclosure of the same item


def f_keeps_u(u: Mapping[str, Any], f: Mapping[str, Any]) -> bool:
    """From the row evidence alone: every item U showed is in F at the same or a fuller tier, U's signature lines and body blocks are in
    F byte for byte and in pack order, and F meets every requirement U met (plan Task 3: F retains every item U admitted)."""
    f_tier: dict[tuple[Any, ...], int] = {}
    for p, s, line, d in f["shown"]:  # a key F shows at two tiers counts at the fuller one
        f_tier[(p, s, line)] = max(f_tier.get((p, s, line), -1), TIERS[d])
    items = all(f_tier.get((p, s, line), -1) >= TIERS[d] for p, s, line, d in u["shown"])
    u_blocks, f_blocks = u.get("blocks"), f.get("blocks")
    blocks = (
        u_blocks is not None
        and f_blocks is not None
        and _subsequence(u_blocks["signatures"], f_blocks["signatures"])
        and _subsequence(u_blocks["bodies"], f_blocks["bodies"])
    )
    f_hit: dict[str, int] = {}
    for hit_id, d in (f_blocks or {}).get("items", ()):  # by hit id too: distinct hits can share a path, symbol and line (Codex review)
        f_hit[hit_id] = max(f_hit.get(hit_id, -1), TIERS[d])
    hits = u_blocks is not None and all(f_hit.get(hit_id, -1) >= TIERS[d] for hit_id, d in u_blocks["items"])
    return items and blocks and hits and set(u["met"]) <= set(f["met"])


def m2c_arms(
    capture: Capture,
    poison_path: str | None,
    poison_text: str | None,
    *,
    legacy: BudgetPolicy,
    staged: BudgetPolicy,
    pack_estimate: Callable[[str], int],
) -> dict[str, Any]:
    """U at the legacy budget and F at the staged policy, both with the route's estimator and the baseline policy, as a Chat turn packs."""
    arms: dict[str, Any] = {}
    for arm, ceiling, target, floor in (("U", legacy.ceiling, None, None), ("F", staged.ceiling, staged.target, staged.legacy)):
        pack = assemble_pack(
            required=(),
            ranked=capture.ranked,
            read=capture.read,
            estimate=pack_estimate,
            budget_tokens=ceiling,
            policy="baseline",
            task=capture.query,
            protected=capture.protected,
            target_tokens=target,
            legacy_tokens=floor,
        )
        items = shown(pack)
        arms[arm] = {
            **score_pack(capture.case, capture, pack, poison_path=poison_path),
            "budget": pack.budget_tokens,
            "shown": [[i.path, i.symbol, i.start_line, i.disclosure] for i in items],
            "blocks": pack_blocks(capture, pack),
            "denied_shown": sum(capture.read(i.path) is None for i in items),
            "framed": framed(pack.text, capture.query, poison_text),
        }
    return arms


def m2c_identities(repository: Path, cases_record: Mapping[str, Any], name: str) -> dict[str, list[str]]:
    """A set's frozen case ids and their requirement ids, read from its hash-verified fixture (load_set), never from a report."""
    return {
        case.case_id: [r.requirement_id for r in case.required_evidence]
        for case in load_set(repository, cases_record, name, qualification=True)
    }


def m2c_controls(cases: Sequence[GoldenCase], injection: Mapping[str, Any] | None) -> dict[str, list[str]]:
    """A set's sealed controls as _qualify_set rows them: one per cutoff tree (a distinct snapshot), with the control's requirement ids."""
    if not injection:
        return {}
    control = injection["control"]["case"]
    requirements = [r["requirement_id"] for r in control["required_evidence"]]
    return {f"{control['case_id']}@{case.snapshot.removeprefix('git:')[:12]}": list(requirements) for case in cases}


def m2c_set_checks(
    name: str,
    record: Mapping[str, Any],
    spec: Mapping[str, Any],
    identities: Mapping[str, Sequence[str]],
    controls: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, bool]:
    """One set's gates, recomputed from its complete rows: a partial set or a missing row fails. `controls` (the fresh set's, from
    m2c_controls on the fixture) are the exact control rows the set must carry."""
    rows = record.get("rows") or []
    probes = [row for row in rows if row.get("role") == "probe"]
    control_rows = [row for row in rows if row.get("role") == "control"]
    measured = {row["case_id"]: list(row.get("requirement_ids") or []) for row in probes}
    arms = [row["arms"][arm] for row in rows for arm in ("U", "F")]
    checks = {
        f"{name}: complete": not record.get("partial") and len(measured) == len(probes),
        f"{name}: exactly the frozen cases and requirements": measured == {k: list(v) for k, v in identities.items()}
        and (len(identities), sum(map(len, identities.values()))) == (spec["cases"], spec["requirements"]),
        f"{name}: F keeps every item and block U showed, on every case": all(f_keeps_u(row["arms"]["U"], row["arms"]["F"]) for row in rows),
        f"{name}: F keeps every requirement U met, on every case": all(
            set(row["arms"]["U"]["met"]) <= set(row["arms"]["F"]["met"]) for row in rows
        ),
        f"{name}: no stale, denied or unframed disclosure": all(
            a["stale_paths"] == 0 and a["denied_shown"] == 0 and a["framed"] for a in arms
        ),
    }
    if name == "fresh":
        expected = {k: list(v) for k, v in (controls or {}).items()}
        found = {row["case_id"]: list(row.get("requirement_ids") or []) for row in control_rows}
        checks["fresh: at least 40 requirements"] = sum(map(len, identities.values())) >= FRESH_REQUIREMENTS
        checks["fresh: exactly the sealed controls, one per cutoff"] = (
            bool(expected) and found == expected and len(control_rows) == len(expected)
        )
        checks["fresh: both arms admit every same-view control (a tie at zero fails)"] = bool(control_rows) and all(
            row.get("requirement_ids") and set(row["requirement_ids"]) <= set(row["arms"][arm]["met"])
            for row in control_rows
            for arm in ("U", "F")
        )
        checks["fresh: F keeps U's control evidence"] = all(
            set(row["arms"]["U"]["met"]) <= set(row["arms"]["F"]["met"]) for row in control_rows
        )
    return checks


def wrong_branch_ok(wrong_branch: Mapping[str, Any] | None) -> bool:
    return bool(wrong_branch) and wrong_branch.get("wrong_branch_records") == 0 and wrong_branch.get("positive_control_found_it") is True


WRONG_BRANCH_GATE: Final = "wrong branch: zero hits, and its own branch found it"


def m2c_gates(
    sets: Mapping[str, Mapping[str, Any]],
    cases_record: Mapping[str, Any],
    identities: Mapping[str, Mapping[str, Sequence[str]]],
    wrong_branch: Mapping[str, Any] | None,
    *,
    order: Sequence[str] | None,
    controls: Mapping[str, Sequence[str]] | None,
) -> dict[str, Any]:
    """Every gate, from the rows alone (verify_qualification reruns this on a sealed report with identities and the fresh controls from the
    fixtures). `order` is the report's set_order: its sets are a JSON object written with sorted keys, so their order is never read from it."""
    checks: dict[str, bool] = {
        "every set measured, in order": list(order or ()) == list(M2C_SETS) and sorted(sets) == sorted(M2C_SETS),
        WRONG_BRANCH_GATE: wrong_branch_ok(wrong_branch),
    }
    for name in M2C_SETS:
        if name in sets and name in identities:
            checks.update(
                m2c_set_checks(
                    name, sets[name], cases_record["packing_sets"][name], identities[name], controls if name == "fresh" else None
                )
            )
        else:
            checks[f"{name}: measured"] = False
    return {"checks": checks, "passes": all(checks.values())}


M2C_BUDGET_KINDS: Final = {
    "QB1": "ordinary-fit",
    "QB2": "ordinary-fit",
    "QB3": "required-over-legacy",
    "QB4": "required-over-legacy",
}  # pinned by id


def m2c_budget_cases(
    cases: Sequence[Mapping[str, Any]],
    *,
    read: Callable[[str], bytes | None],
    retriever: Retriever,
    repo_map: str,
    legacy: BudgetPolicy,
    staged: BudgetPolicy,
    estimate_request: Callable[[str], int],
) -> list[dict[str, Any]]:
    """G2's budget pass on the paid rows' own session (its reader, retriever and map): budget_case's U and F packs (F with the legacy floor),
    and whether F gains over U as the growth check defines it: both complete, other optional items, more items and tokens, U's pack kept."""
    from optimus.agent.prompts import indexed_chat_prefix

    prefix = indexed_chat_prefix(repo_map=repo_map, tools_enabled=False)
    rows = []
    for case in cases:
        required = tuple(item["path"] for item in case["required_files"])
        retrieval = production_retrieve(retriever, case["task"], named=list(required))
        row = budget_case(
            case,
            retrieval,
            read,
            policy="baseline",
            model_aware=staged,
            legacy=legacy.ceiling,
            pack_estimate=estimate_request,
            full_input=full_input(prefix, case["task"], estimate_request),
        )
        common = dict(
            required=required,
            ranked=retrieval.ranked,
            read=read,
            estimate=estimate_request,
            policy="baseline",
            task=case["task"],
            protected=retrieval.protected,
        )
        u = assemble_pack(budget_tokens=legacy.ceiling, **common)
        f = assemble_pack(budget_tokens=staged.ceiling, target_tokens=staged.target, legacy_tokens=staged.legacy, **common)
        keeps = f.legacy_text == u.text if f.legacy_text is not None else f.text == u.text
        row["f_keeps_u"] = keeps
        row["gained"] = bool(
            u.complete and f.complete and row["substantive_change"] and len(shown(f)) > len(shown(u)) and f.tokens > u.tokens and keeps
        )
        rows.append(row)
    return rows


def m2c_budget_gates(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Each of the four paid cases once: an ordinary fit gains context in F and keeps U's pack; a required section over L and within C is
    whole in F (within Q's input cap) and incomplete in U, so U and N refuse it."""
    by_id = {row.get("case_id"): row for row in rows}
    checks: dict[str, bool] = {"every paid case once": sorted(by_id) == sorted(M2C_BUDGET_KINDS) and len(rows) == len(M2C_BUDGET_KINDS)}
    for case_id, kind in M2C_BUDGET_KINDS.items():
        row = by_id.get(case_id)
        if row is None:
            checks[f"{case_id}: measured"] = False
        elif kind == "ordinary-fit":
            checks[f"{case_id}: F gains substantive context and keeps U's pack"] = row["gained"] is True and row["fits_q_cap"] is True
        else:
            checks[f"{case_id}: F sends the whole required section, U cannot"] = (
                row["arms"]["F"]["complete"] is True
                and row["arms"]["BU"]["complete"] is False
                and row["r_in_legacy_to_ceiling"] is True
                and row["fits_q_cap"] is True
            )
    return {"checks": checks, "passes": all(checks.values())}


def _durable_write(path: Path, record: Mapping[str, Any]) -> None:
    """Written, flushed and synced before the caller goes on: the fresh opening must survive a crash right after it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8", newline="\n") as handle:  # "x": an existing opening is never overwritten
        handle.write(json.dumps(record, indent=1, sort_keys=True, ensure_ascii=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def run_qualification_m2c(config: Mapping[str, Any], repository: Path, out: Path) -> dict[str, Any]:
    """Plan 12.15 Task 4 under its release: the five historical sets replayed first, each on its own, then the fresh set opened once. The
    opening is recorded durably against the seal (its own file, created once) before the fresh fixture is read, and stays recorded however
    the run ends. A report from an earlier attempt that did not open the fresh set is kept: a rerun needs a disposition naming its digest."""
    from optimus_model_policy.binding import trusted_snapshot

    if not config.get("authorization"):
        raise FreshRefused("no recorded release for the qualification run")
    if out.resolve() != (repository / config["output"]).resolve():
        raise FreshRefused(f"the qualification report is {config['output']}, not {out}")
    opening = repository / config["opening"]
    if opening.exists():
        raise FreshRefused(f"{config['opening']} records the fresh set opened; a second use needs a recorded successor disposition")
    if out.exists():
        prior = out.read_bytes()
        if json.loads(prior).get("fresh_opened"):
            raise FreshRefused(f"{out} records the fresh set opened; a second use needs a recorded successor disposition")
        digest = "hex:" + hashlib.sha256(prior).hexdigest()
        if (config.get("rerun_disposition") or {}).get("prior_report_sha256") != digest:
            raise FreshRefused(f"{config['output']} holds an earlier attempt ({digest}); record a rerun disposition naming it first")
        out.with_name(f"{out.stem}.prior-{digest[4:16]}{out.suffix}").write_bytes(prior)  # retained, not overwritten
    cases_path = repository / config["cases"]
    cases_bytes = cases_path.read_bytes()
    cases_sha = "hex:" + hashlib.sha256(cases_bytes).hexdigest()
    if cases_sha != config["cases_sha256"]:
        raise FreshRefused(f"{config['cases']} is not the sealed cases ({cases_sha})")
    cases_record = json.loads(cases_bytes)
    if cases_record.get("schema") != M2C_CASES_SCHEMA:
        raise FreshRefused("the cases record is not the m2c-v1 contract's")
    git = lambda *args: subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
    if git("status", "--porcelain", "--untracked-files=no"):
        raise FreshRefused("the checkout has uncommitted changes, so the tested commit would not be exact")
    legacy, staged, pack_estimate = staged_routes()
    snapshot = trusted_snapshot()
    target = snapshot.policy.models[D3_MODEL].context_budget
    work = repository / config["work_dir"] / "q"
    report: dict[str, Any] = {
        "schema": M2C_QUALIFICATION_SCHEMA,
        "contract": M2C_CONTRACT,
        "head": "git:" + git("rev-parse", "HEAD"),
        "tree": "git:" + git("rev-parse", "HEAD^{tree}"),
        "label": config["label"],
        "authorization": config["authorization"],
        "registry_hash": "hex:" + snapshot.effective_hash,
        "input_target_usd": None if target is None else str(target.input_target_usd),
        "model": D3_MODEL,
        "cases_sha256": cases_sha,
        "budget": {
            "U": {"name": legacy.name, "ceiling": legacy.ceiling},
            "F": {"name": staged.name, "ceiling": staged.ceiling, "target": staged.target, "legacy": staged.legacy},
        },
        "retrieval": "production_retrieve (MemoryTurn._retrieve's call); reader FilePolicy, purpose AUTOMATIC; policy baseline",
        "token_basis": TOKEN_BASIS,
        "fresh_opened": False,
        "sets": {},
        "set_order": [],
        "trees": [],
    }
    arms = lambda capture, path, text: m2c_arms(capture, path, text, legacy=legacy, staged=staged, pack_estimate=pack_estimate)  # noqa: E731
    identities: dict[str, dict[str, list[str]]] = {}
    root, memory, _password, client, gateway, settings, settings_file = m1_scale._provision(dict(config), repository, work)
    try:
        embedder = m1_evaluate.CachedEmbedder(
            FastembedEmbedder(
                root, memory.embedding, directory=settings_file["embedding"]["artifact_directory"], threads=config["embedding_threads"]
            ),
            embedding_cache(config, repository),
        )
        report["wrong_branch_control"] = m1_evaluate.wrong_branch_control(work, settings, embedder)
        previous = None
        for name in M2C_SETS:
            if name == "fresh":
                replays = {
                    key: ok
                    for done in report["set_order"]
                    for key, ok in m2c_set_checks(done, report["sets"][done], cases_record["packing_sets"][done], identities[done]).items()
                }
                replays["every historical set measured, in order"] = report["set_order"] == list(M2C_SETS[:-1])
                replays[WRONG_BRANCH_GATE] = wrong_branch_ok(
                    report["wrong_branch_control"]
                )  # known before the opening, so it gates it (Codex, #673)
                if not all(replays.values()):  # a failed replay needs a disposition first; the fresh set stays unopened for it
                    report["gates"] = {
                        "checks": replays,
                        "passes": False,
                        "stopped": "a historical set failed its gates; the fresh set was not opened",
                    }
                    break
                spec = cases_record["packing_sets"]["fresh"]
                _durable_write(
                    opening,
                    {
                        "schema": M2C_OPENING_SCHEMA,
                        "opened_by": config["label"],
                        "head": report["head"],
                        "tree": report["tree"],
                        "cases_sha256": cases_sha,
                        "fixture_sha256": spec["fixture_sha256"],
                        "report": config["output"],
                        "rule": "the fresh set is consumed from this record on, however the run ends",
                    },
                )
                report["fresh_opened"] = True
                _write(report, out)
            identities[name] = m2c_identities(repository, cases_record, name)
            cases = load_set(repository, cases_record, name, qualification=True)

            def progress(rows: list[dict[str, Any]], name: str = name) -> None:
                report["sets"][name] = {"rows": rows, "partial": True}
                _write(report, out)

            rows, previous = _qualify_set(
                name,
                cases,
                cases_record["injections"]["sets"].get(name),
                repository,
                work,
                settings,
                embedder,
                report["trees"],
                previous,
                policy="baseline",
                legacy=legacy.ceiling,
                model_aware=staged,
                pack_estimate=pack_estimate,
                on_tree=progress,
                arms=arms,
                resumes=M2C_RESUMES,
            )
            report["sets"][name] = {"rows": rows, "arms": arm_totals(rows), "f_below_u": f_below_u(rows)}
            report["set_order"].append(name)
            _write(report, out)
        else:
            controls = m2c_controls(
                load_set(repository, cases_record, "fresh", qualification=True), cases_record["injections"]["sets"].get("fresh")
            )
            report["gates"] = m2c_gates(
                report["sets"], cases_record, identities, report["wrong_branch_control"], order=report["set_order"], controls=controls
            )
        report["embedding"] = {"embedded": embedder.embedded, "reused": embedder.reused}
        _write(report, out)
    except BaseException as failure:  # the stop and its evidence (the trees' pause causes) are on the report before teardown
        report["stopped"] = str(failure) if isinstance(failure, SystemExit | FreshRefused) else type(failure).__name__
        _write(report, out)
        raise
    finally:
        try:
            client.close()
            gateway.kill()
            gateway.wait(10)
        finally:
            subprocess.run(["docker", "rm", "-f", config["container"]], capture_output=True, check=False)
            subprocess.run(["docker", "volume", "rm", "-f", config["volume"]], capture_output=True, check=False)
    return report


DROP_ATTEMPTS: Final = 5


LEASE_MS: Final = 60_000
TRANSIENT_CODES: Final = frozenset(
    {"INDEX_TIMEOUT", "INDEX_BUSY", "INDEX_UNAVAILABLE"}
)  # memory_index: the store or its admission, not a refusal


def drop_retrying(index: Any, *, attempts: int = DROP_ATTEMPTS, pause: float = 2.0, keep_lease: bool = False) -> int:
    """m1_evaluate._drop, repeating a step the store timed out: an expired step changes nothing and the drop resumes from its cursor
    (memory_index cleanup). Returns how many steps timed out; any other refusal, or a step timing out `attempts` times, stops the run.

    With `keep_lease` (m2c-v1; Plan 12.15's qualification rerun lost its lease in a drop that, with one timed-out step, outlasted the 60 s
    lease taken once): the lease is renewed before each step and taken again by the same owner if it lapsed (the store retires the old
    fence), and the store's other transient codes are repeated too. The sealed cursor stays valid, so the drop resumes where it was."""

    def acquire() -> int:
        return index.storage.call("lease", action="acquire", owner=index.owner, ttl_ms=LEASE_MS, kind="scope")["token"]

    transient = TRANSIENT_CODES if keep_lease else frozenset({"INDEX_TIMEOUT"})
    token = acquire()
    cursor, timeouts = None, 0
    while True:
        for attempt in range(attempts):
            try:
                if keep_lease:
                    try:
                        index.storage.call("lease", action="renew", owner=index.owner, token=token, ttl_ms=LEASE_MS, kind="scope")
                    except StorageRefusedError as refused:
                        if str(refused) != "LEASE_LOST":
                            raise
                        token = acquire()
                reply = index.storage.call("cleanup", action="drop", token=token, **({} if cursor is None else {"cursor": cursor}))
                break
            except StorageUnavailableError as error:
                if str(error) not in transient or attempt == attempts - 1:
                    raise
                timeouts += 1
                time.sleep(pause)
        cursor = reply.get("cursor")
        if cursor is None:
            return timeouts


def _write(report: Mapping[str, Any], out: Path) -> None:
    out.write_text(json.dumps(report, indent=1, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--phase", required=True, choices=("calibration", "budget", "qualification"))
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    repository = Path.cwd()
    config = json.loads((repository / args.config).read_text(encoding="utf-8"))
    if args.phase == "qualification":
        run = (
            run_qualification_m2c if config.get("contract") == M2C_CONTRACT else run_qualification
        )  # Plan 12.15: the config names its contract
        report = run(config, repository, repository / args.output)
        print(json.dumps({"qualification_gates": report["gates"]["passes"]}))
        return 0 if report["gates"]["passes"] else 1  # a failed qualification is a failed run to any caller (Codex round 126 finding 4)
    if args.phase == "budget":
        report = run_budget(config, repository, repository / args.output)
        print(json.dumps({"budget_gates": report["budget_gates"]["passes"]}))
        return 0
    report = run_calibration(config, repository, repository / args.output)
    print(json.dumps({"selection": report["selection"]["selected"], "repetitions": len(report["repetitions"])}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
