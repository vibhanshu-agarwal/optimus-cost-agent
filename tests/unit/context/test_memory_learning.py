"""Plan 12.16 Task 1: outcome credit from the approved plan's citations and the approved TESTs' typed exits, and the fixed score."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import pytest

from context_engine.memory_contracts import ServedMemory
from optimus.agent.models import AgentToolCall
from optimus.context import memory_learning as ml

DAY = 86_400_000
PROJECT = "11112222333344445555666677778888"
LENS = ("pytest", "tests/test_lens.py")
RIM = ("pytest", "tests/test_rim.py")


def keyed(text: str) -> str:
    return hmac.new(b"host-secret", text.encode("utf-8"), hashlib.sha256).hexdigest()


def link(argv: tuple[str, ...]) -> str:
    return ml.check_link(keyed, PROJECT, argv)


def run(code: int | None, *, status: str = "completed") -> AgentToolCall:
    return AgentToolCall(tool_name="test_runner", summary="ran pytest", status=status, exit_code=code)  # type: ignore[arg-type]


def settle(calls, *, cited=(("m-aaaaaaaaaaaaaaaa", 1),), tests=(LENS,), lineage=None, served_version=1):
    lineage = ("r0:tool:0", link(LENS)) if lineage is None else lineage
    served = {"m-aaaaaaaaaaaaaaaa": (served_version, lineage)}
    return ml.settle(run_id="s:2", settled_at_ms=5 * DAY, plan_tests=tests, tool_calls=calls, cited=cited, served=served,
                     keyed=keyed, project=PROJECT)


def test_the_link_is_keyed_per_project_and_exact_arguments():
    assert link(LENS) == link(LENS) and link(LENS) != link(LENS + ("-q",))
    assert ml.check_link(keyed, "other", LENS) != link(LENS)
    assert link(LENS).startswith("check:") and len(link(LENS)) == len("check:") + 32


def test_a_passing_matched_check_on_a_cited_served_version_earns_credit_once():
    (outcome,) = settle([run(0)], cited=(("m-aaaaaaaaaaaaaaaa", 1), ("m-aaaaaaaaaaaaaaaa", 1)))
    assert outcome == ml.Outcome("m-aaaaaaaaaaaaaaaa", 1, "s:2", "passed", 5 * DAY)


def test_a_matched_failure_with_every_check_eligible_is_prune_evidence():
    assert [o.verdict for o in settle([run(1)])] == ["failed"]


@pytest.mark.parametrize("calls", [[run(2)], [run(3)], [run(4)], [run(5)], [run(None, status="failed")], [run(None)], []],
                         ids=["interrupted", "internal", "usage", "no-tests", "stopped", "uncertain", "never-ran"])
def test_an_ineligible_terminal_gives_neither_credit_nor_prune_evidence(calls):
    assert settle(calls) == ()


def test_every_selected_check_must_pass_and_an_ineligible_sibling_blocks_prune_evidence():
    assert settle([run(0), run(1)], tests=(LENS, RIM)) == ()  # credit needs all; the failure is not the item's check
    assert settle([run(1), run(4)], tests=(LENS, RIM)) == ()  # prune evidence needs every check eligible
    assert [o.verdict for o in settle([run(1), run(0)], tests=(LENS, RIM))] == ["failed"]


@pytest.mark.parametrize("kwargs", [
    {"cited": ()},  # served but not cited
    {"cited": (("m-aaaaaaaaaaaaaaaa", 2),)},  # a stale version
    {"cited": (("m-bbbbbbbbbbbbbbbb", 1),)},  # cited but never served
    {"lineage": ("r0:tool:0",)},  # no validation link: admitted without a passing approved check
    {"tests": (RIM,)},  # an unrelated check
    {"tests": ()},  # no check at all
    {"served_version": 2},
], ids=["uncited", "stale", "unserved", "unlinked", "unrelated", "none", "retired"])
def test_no_credit_without_the_exact_join(kwargs):
    assert settle([run(0)], **kwargs) == ()


def test_a_success_halves_per_complete_ninety_days_and_negative_age_counts_in_full():
    assert ml.points([0], 0) == 256
    assert ml.points([0], 90 * DAY - 1) == 256
    assert ml.points([0], 90 * DAY) == 128
    assert ml.points([0], 180 * DAY) == 64
    assert ml.points([10 * DAY], 0) == 256  # clock earlier than the settlement: clamped to zero age
    assert ml.points([0, 0, 90 * DAY], 90 * DAY) == 128 + 128 + 256
    assert ml.points([0], 90 * DAY * 9) == 0


def item(name: str, kind: str = "lesson", trust: str = "agent-derived") -> ServedMemory:
    return ServedMemory(PROJECT, name, 1, trust, kind, "project", "t", "s", ())


def test_strength_reorders_only_agent_items_within_their_kind_and_ties_keep_baseline():
    a, b, c, d = (item(f"m-{x * 16}") for x in "abcd")
    p = item("m-eeeeeeeeeeeeeeee", "procedure")
    imported = item("m-0000000000000000", trust="legacy-import")
    pinned = item("m-1111111111111111")
    baseline = [imported, pinned, a, b, c, d, p]
    scores = {(d.item, 1): 256, (c.item, 1): 256, (b.item, 1): 128}
    order = ml.strength_order(baseline, scores, pinned=frozenset({pinned.item}))
    assert order == [imported, pinned, c, d, b, a, p]  # c before d: equal points keep baseline order
    assert ml.strength_order(baseline, {}, pinned=frozenset()) == baseline
    assert ml.strength_order(baseline, {(p.item, 1): 999}, pinned=frozenset()) == baseline  # a procedure never passes a lesson


class _Store:
    """One page of confirmed rows, as the Gateway store answers `page`."""

    def __init__(self, *events: dict) -> None:
        from types import SimpleNamespace

        self.rows = [SimpleNamespace(event=SimpleNamespace(**{"project": PROJECT, "version": 1, "trust": "agent-derived", "status": "active",
                                                              "kind": "lesson", "title": "t", "statement": "s", "scope": "project",
                                                              "anchors": (), "lineage": (), "valid_from_ms": None, "valid_until_ms": None,
                                                              **event})) for event in events]

    def page(self, scope: str, *, limit: int, cursor: str | None) -> tuple[list, None, str]:
        return self.rows, None, "1-0"


def test_the_fourth_lesson_by_id_takes_a_slot_only_with_scores_and_the_set_records_its_selector_and_links():
    from optimus.context import memory_serving as ms

    names = [f"m-{x * 16}" for x in "abcd"]
    store = _Store(*({"item": name, "lineage": ("r:tool:0", link(LENS))} for name in names))
    dormant = ms.from_store(store, "project")
    assert [i.item for i in dormant.optional] == names[:3] and dormant.selector == "baseline" and dormant.omitted_optional == 1
    assert dict((i, links) for i, _, links in dormant.checks)[names[3]] == (link(LENS),)  # links of every listed item
    ranked = ms.from_store(store, "project", strength=lambda items: {(names[3], 1): 256})
    assert [i.item for i in ranked.optional] == [names[3], *names[:2]] and ranked.selector == "strength"


def test_a_file_pinned_lesson_keeps_its_slot_under_strength():
    from optimus.context import memory_serving as ms

    pinned = {"item": "m-" + "a" * 16, "lineage": ("file:missing.py@" + "0" * 32,)}
    store = _Store(pinned, *({"item": f"m-{x * 16}"} for x in "bcd"))
    served = ms.from_store(store, "project", strength=lambda items: {("m-" + "d" * 16, 1): 256})
    assert served.reverify  # without a workspace a pinned item counts as changed and is never served
    assert [i.item for i in served.optional] == ["m-" + "d" * 16, "m-" + "b" * 16, "m-" + "c" * 16]


class _Capable(_Store):
    """A store that also answers capabilities and outcomes, recording what was asked."""

    def __init__(self, *events: dict, capability: dict | None, outcomes: dict | Exception) -> None:
        super().__init__(*events)
        self.capability, self.answer, self.asked = capability, outcomes, []

    def capabilities(self) -> dict:
        self.asked.append("capabilities")
        return {"status": "ok"} if self.capability is None else {"status": "ok", **self.capability}

    def outcomes(self, items: list[str]) -> dict:
        self.asked.append("outcomes")
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _commands(store: Any, *, strength: bool) -> Any:
    from optimus.acp.memory_commands import MemoryCommands

    return MemoryCommands(store, trusted=True, sanitize=str, strength=strength, clock_ms=lambda: 100 * DAY)


FOUR = [f"m-{x * 16}" for x in "abcd"]
CREDITED = {FOUR[3]: {"version": 1, "latest": [99 * DAY, "s:9", "passed"], "passed": [[99 * DAY, "s:9"]]}}


def test_a_dormant_session_never_reads_capabilities_or_outcomes_and_serves_the_baseline():
    store = _Capable(*({"item": name} for name in FOUR), capability={"strength_ranking": True}, outcomes=CREDITED)
    served = _commands(store, strength=False).served()
    assert [i.item for i in served.optional] == FOUR[:3] and served.selector == "baseline" and store.asked == []


def test_strength_needs_the_host_flag_and_the_gateway_capability_and_a_proven_read():
    from optimus.context.authored_memory import MemoryStoreUnavailable

    ranked = _Capable(*({"item": name} for name in FOUR), capability={"strength_ranking": True}, outcomes=CREDITED)
    served = _commands(ranked, strength=True).served()
    assert [i.item for i in served.optional] == [FOUR[3], *FOUR[:2]] and served.selector == "strength"
    for capability in (None, {"strength_ranking": False}):  # a legacy Gateway, or one started without the flag: mismatched
        store = _Capable(*({"item": name} for name in FOUR), capability=capability, outcomes=CREDITED)
        served = _commands(store, strength=True).served()
        assert served.selector == "baseline" and "outcomes" not in store.asked
    unproven = _Capable(*({"item": name} for name in FOUR), capability={"strength_ranking": True}, outcomes=MemoryStoreUnavailable())
    served = _commands(unproven, strength=True).served()
    assert [i.item for i in served.optional] == FOUR[:3] and served.selector == "baseline"
