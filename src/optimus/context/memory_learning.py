"""Plan 12.16 (M6) learning: verified outcomes and the fixed strength score.

Credit joins three host facts and nothing else: the exact served version the approved plan artifact cites, the validation
link its admission stamped (a passing approved check), and the typed exits of the same approved run's TESTs. Free-form
correction and causal benefit are unobservable, so they never count. The score is fixed: 256 points per retained success,
halved for each complete 90 days of age at one injected time. It only reorders optional agent items within a kind.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

CHECK_PREFIX: Final = "check:"
MAX_RETAINED: Final = 16  # distinct successful runs kept per item version
POINTS: Final = 256
PERIOD_MS: Final = 90 * 86_400_000
_ELIGIBLE: Final = {0: "passed", 1: "failed"}  # pytest: 0 all passed, 1 tests failed; 2-5 and anything else say nothing
_AGENT_RANK: Final = {"lesson": 0, "procedure": 1, "episode": 2}


@dataclass(frozen=True)
class Outcome:
    """One verified outcome for one cited item version in one approved run."""

    item: str
    version: int
    run_id: str
    verdict: str  # "passed" (credit) or "failed" (prune evidence)
    settled_at_ms: int


def check_link(keyed: Callable[[str], str], project: str, argv: Sequence[str]) -> str:
    """The reusable identity of one approved TEST: its exact parsed pytest arguments (which carry its relative test scope) in
    the registered project, keyed with the host's secret so the store cannot test a guess. Stamped into an admitted lesson's
    lineage, and recomputed at settlement.
    shortcut: the scope is the parsed operands as written; a differently spelled path to the same tests is another check."""
    return CHECK_PREFIX + keyed(f"plan12-memory-check/v1\0{project}\0{json.dumps(list(argv))}")[:32]


def verdict(call: Any) -> str | None:
    """"passed", "failed", or None for every terminal that proves nothing: launch failure, cancellation, an uncertain stop,
    pytest's interrupted, internal, usage and no-tests exits."""
    if getattr(call, "tool_name", None) != "test_runner" or getattr(call, "status", None) != "completed":
        return None
    code = getattr(call, "exit_code", None)
    return None if code is None else _ELIGIBLE.get(code)


def links_for_passing(keyed: Callable[[str], str], project: str, plan_tests: Sequence[Sequence[str]],
                      tool_calls: Sequence[Any]) -> dict[int, str]:
    """For admission: tool-call index -> the check link of each approved TEST that passed. The approved run starts its TESTs
    in plan order and stops at the first that does not run, so the n-th test_runner call is the plan's n-th TEST."""
    found: dict[int, str] = {}
    ordinal = 0
    for index, call in enumerate(tool_calls):
        if getattr(call, "tool_name", None) != "test_runner":
            continue
        if ordinal < len(plan_tests) and verdict(call) == "passed":
            found[index] = check_link(keyed, project, plan_tests[ordinal])
        ordinal += 1
    return found


def settle(*, run_id: str, settled_at_ms: int, plan_tests: Sequence[Sequence[str]], tool_calls: Sequence[Any],
           cited: Iterable[tuple[str, int]], served: Mapping[str, tuple[int, Sequence[str]]], keyed: Callable[[str], str],
           project: str) -> tuple[Outcome, ...]:
    """The outcomes one committed, approved Agent run earns. `cited` holds the valid citations kept from the approved plan
    artifact; `served` maps each served item to (version, lineage). Credit needs every selected TEST to pass; prune evidence
    needs a failure of the item's own check with every selected TEST eligible. Once per item and run."""
    runs = [call for call in tool_calls if getattr(call, "tool_name", None) == "test_runner"]
    verdicts = [verdict(runs[n]) if n < len(runs) else None for n in range(len(plan_tests))]
    links = [check_link(keyed, project, argv) for argv in plan_tests]
    out: list[Outcome] = []
    for item, version in sorted(set(cited)):
        entry = served.get(item)
        if entry is None or entry[0] != version:
            continue  # not served in this turn, or not this version
        own = {ref for ref in entry[1] if ref.startswith(CHECK_PREFIX)}
        matched = [n for n, check in enumerate(links) if check in own]
        if not matched:
            continue  # no validation link, or an unrelated check
        if all(v == "passed" for v in verdicts):
            out.append(Outcome(item, version, run_id, "passed", settled_at_ms))
        elif all(v is not None for v in verdicts) and any(verdicts[n] == "failed" for n in matched):
            out.append(Outcome(item, version, run_id, "failed", settled_at_ms))
    return tuple(out)


def points(successes: Iterable[int], now_ms: int) -> int:
    """256 per success, halved for each complete 90 days between its settlement and `now_ms`; negative age is zero."""
    return sum(POINTS >> (max(0, now_ms - at) // PERIOD_MS) for at in successes)


def strength_order(optional: Sequence[Any], scores: Mapping[tuple[str, int], int], *, pinned: frozenset[str]) -> list[Any]:
    """`optional` in baseline order, with each kind's unpinned agent-derived items re-sorted by points among the positions
    they already hold. Imported and pinned items keep their slots; equal points keep baseline order."""
    order = list(optional)
    for kind in _AGENT_RANK:
        places = [n for n, i in enumerate(order) if i.kind == kind and i.trust == "agent-derived" and i.item not in pinned]
        movers = sorted((order[n] for n in places), key=lambda i: -scores.get((i.item, i.version), 0))  # stable: ties stay
        for n, moved in zip(places, movers, strict=True):
            order[n] = moved
    return order


def approved_tests(plan_text: str | None, approved_hash: str | None) -> tuple[tuple[str, ...], ...] | None:
    """The TESTs of the exact artifact the user approved, in plan order, or None: no approval, or bytes that are not the hashed
    artifact (a replaced plan never matches)."""
    if not plan_text or not approved_hash or hashlib.sha256(plan_text.encode("utf-8")).hexdigest() != approved_hash:
        return None
    from optimus.agent.directives import AgentDirectiveParseError, parse_agent_plan

    try:
        return tuple(tuple(test) for test in parse_agent_plan(plan_text).tests)
    except AgentDirectiveParseError:
        return None
