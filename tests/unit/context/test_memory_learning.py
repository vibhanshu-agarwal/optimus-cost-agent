"""Plan 12.16 Task 1: outcome credit from the approved plan's citations and the approved TESTs' typed exits, and the fixed score."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import pytest

from context_engine.memory_contracts import ServedMemory
from optimus.agent.directives import approved_tests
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


def run(code: int | None, *, status: str = "completed", ordinal: int | None = 0, branch: str | None = None) -> AgentToolCall:
    return AgentToolCall(
        tool_name="test_runner",
        summary="ran pytest",
        status=status,
        exit_code=code,  # type: ignore[arg-type]
        directive_ordinal=ordinal,
        execution_branch=branch,
    )


def settle(calls, *, cited=(("m-aaaaaaaaaaaaaaaa", 1),), tests=(LENS,), lineage=None, served_version=1, epoch=""):
    lineage = ("r0:tool:0", link(LENS)) if lineage is None else lineage
    served = {"m-aaaaaaaaaaaaaaaa": (served_version, lineage, "5-0")}
    return ml.settle(
        run_id="s:2",
        settled_at_ms=5 * DAY,
        plan_tests=tests,
        tool_calls=calls,
        cited=cited,
        served=served,
        keyed=keyed,
        project=PROJECT,
        epoch=epoch,
    )


def test_the_link_is_keyed_per_project_and_exact_arguments():
    assert link(LENS) == link(LENS) and link(LENS) != link(LENS + ("-q",))
    assert ml.check_link(keyed, "other", LENS) != link(LENS)
    assert link(LENS).startswith("check:") and len(link(LENS)) == len("check:") + 32


def test_a_passing_matched_check_on_a_cited_served_version_earns_credit_once():
    (outcome,) = settle([run(0)], cited=(("m-aaaaaaaaaaaaaaaa", 1), ("m-aaaaaaaaaaaaaaaa", 1)))
    assert outcome == ml.Outcome("m-aaaaaaaaaaaaaaaa", 1, "s:2", "passed", 5 * DAY, "5-0", True, "")
    assert settle([run(0)], epoch=None) == ()  # served from an unknown stream generation: nothing


def test_a_matched_failure_with_every_check_eligible_is_prune_evidence():
    assert [o.verdict for o in settle([run(1)])] == ["failed"]


@pytest.mark.parametrize(
    "calls",
    [[run(2)], [run(3)], [run(4)], [run(5)], [run(None, status="failed")], [run(None)], []],
    ids=["interrupted", "internal", "usage", "no-tests", "stopped", "uncertain", "never-ran"],
)
def test_an_ineligible_terminal_gives_neither_credit_nor_prune_evidence(calls):
    assert settle(calls) == ()


def test_credit_needs_every_selected_check_and_the_own_check_decides_the_verdict():
    """Codex CP1 (on Fable finding 9): a pass of the item's own check clears a suggestion even when a sibling failed, but only a
    run where every selected TEST passed earns strength credit; prune evidence needs every selected TEST eligible."""
    ((passed,),) = [settle([run(0, ordinal=0), run(1, ordinal=1)], tests=(LENS, RIM))]
    assert (passed.verdict, passed.credit) == ("passed", False)
    assert settle([run(1, ordinal=0), run(4, ordinal=1)], tests=(LENS, RIM)) == ()
    ((failed,),) = [settle([run(1, ordinal=0), run(0, ordinal=1)], tests=(LENS, RIM))]
    assert (failed.verdict, failed.credit) == ("failed", False)
    ((both,),) = [settle([run(0, ordinal=0), run(0, ordinal=1)], tests=(LENS, RIM))]
    assert (both.verdict, both.credit) == ("passed", True)


@pytest.mark.parametrize(
    "calls",
    [
        [run(0, ordinal=None)],  # no typed ordinal
        [run(0, ordinal=1)],  # outside the plan
        [run(0, ordinal=0), run(0, ordinal=0)],  # two results for one TEST
    ],
    ids=["untyped", "outside", "duplicate"],
)
def test_facts_that_do_not_match_the_plan_earn_nothing(calls):
    """Codex CP1 finding 3: attribution is by the runner's directive ordinal, never by list position."""
    assert settle(calls) == ()


def test_a_branch_scoped_lesson_earns_nothing_unless_every_test_ran_on_its_branch():
    """Codex CP1 finding 3: the runner samples the branch around each TEST, in its worker; a switch voids the branch."""
    lineage = ("r0:tool:0", link(LENS), "branch:main")
    assert [o.verdict for o in settle([run(0, branch="main")], lineage=lineage)] == ["passed"]
    assert settle([run(0, branch="side")], lineage=lineage) == ()
    assert settle([run(0, branch="")], lineage=lineage) == ()  # switched while it ran
    assert settle([run(0, branch=None)], lineage=lineage) == ()
    assert settle([run(0, ordinal=0, branch="main"), run(0, ordinal=1, branch="side")], tests=(LENS, RIM), lineage=lineage) == ()
    assert [o.verdict for o in settle([run(0, branch="side")])] == ["passed"]  # an unscoped lesson needs no branch


@pytest.mark.parametrize(
    "kwargs",
    [
        {"cited": ()},  # served but not cited
        {"cited": (("m-aaaaaaaaaaaaaaaa", 2),)},  # a stale version
        {"cited": (("m-bbbbbbbbbbbbbbbb", 1),)},  # cited but never served
        {"lineage": ("r0:tool:0",)},  # no validation link: admitted without a passing approved check
        {"tests": (RIM,)},  # an unrelated check
        {"tests": ()},  # no check at all
        {"served_version": 2},
    ],
    ids=["uncited", "stale", "unserved", "unlinked", "unrelated", "none", "retired"],
)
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

        self.rows = [
            SimpleNamespace(
                stream_id=f"{n + 1}-0",
                event=SimpleNamespace(
                    **{
                        "project": PROJECT,
                        "version": 1,
                        "trust": "agent-derived",
                        "status": "active",
                        "kind": "lesson",
                        "title": "t",
                        "statement": "s",
                        "scope": "project",
                        "anchors": (),
                        "lineage": (),
                        "valid_from_ms": None,
                        "valid_until_ms": None,
                        **event,
                    }
                ),
            )
            for n, event in enumerate(events)
        ]

    def page(self, scope: str, *, limit: int, cursor: str | None) -> tuple[list, None, str]:
        return self.rows, None, "1-0"

    def page_at(self, scope: str, *, limit: int, cursor: str | None) -> tuple[list, None, str, int]:
        return self.rows, None, "1-0", ""


def test_the_fourth_lesson_by_id_takes_a_slot_only_with_scores_and_the_set_records_its_selector_and_links():
    from optimus.context import memory_serving as ms

    names = [f"m-{x * 16}" for x in "abcd"]
    store = _Store(*({"item": name, "lineage": ("r:tool:0", link(LENS))} for name in names))
    dormant = ms.from_store(store, "project")
    assert [i.item for i in dormant.optional] == names[:3] and dormant.selector == "baseline" and dormant.omitted_optional == 1
    assert {i: (links, at) for i, _, links, at in dormant.checks}[names[3]] == ((link(LENS),), "4-0")  # every listed item
    ranked = ms.from_store(store, "project", strength=lambda items, epoch: {(names[3], 1): 256})
    assert [i.item for i in ranked.optional] == [names[3], *names[:2]] and ranked.selector == "strength"


def test_a_file_pinned_lesson_keeps_its_slot_under_strength():
    from optimus.context import memory_serving as ms

    pinned = {"item": "m-" + "a" * 16, "lineage": ("file:missing.py@" + "0" * 32,)}
    store = _Store(pinned, *({"item": f"m-{x * 16}"} for x in "bcd"))
    served = ms.from_store(store, "project", strength=lambda items, epoch: {("m-" + "d" * 16, 1): 256})
    assert served.reverify  # without a workspace a pinned item counts as changed and is never served
    assert [i.item for i in served.optional] == ["m-" + "d" * 16, "m-" + "b" * 16, "m-" + "c" * 16]


class _Capable(_Store):
    """A store that also answers capabilities and outcomes, recording what was asked."""

    def __init__(self, *events: dict, capability: dict | None, outcomes: dict | Exception) -> None:
        super().__init__(*events)
        self.capability, self.answer, self.asked, self.moved, self.epoch = capability, outcomes, [], {}, ""
        self.ranking_now = True  # what the Gateway answering the outcome read says now

    def capabilities(self) -> dict:
        self.asked.append("capabilities")
        return {"status": "ok"} if self.capability is None else {"status": "ok", **self.capability}

    def outcomes_at(self, items: list[str]) -> tuple[dict, dict, str, bool]:
        self.asked.append("outcomes")
        if isinstance(self.answer, Exception):
            raise self.answer
        current = {row.event.item: (row.event.version, row.stream_id) for row in self.rows if row.event.item in items}
        current.update(self.moved)
        return self.answer, current, self.epoch, self.ranking_now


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
    moved = _Capable(*({"item": name} for name in FOUR), capability={"strength_ranking": True}, outcomes=CREDITED)
    moved.moved = {FOUR[1]: (2, "9-0")}  # Codex CP1 finding 4: changed between the listing and the read
    served = _commands(moved, strength=True).served()
    assert [i.item for i in served.optional] == FOUR[:3] and served.selector == "baseline"
    restored = _Capable(*({"item": name} for name in FOUR), capability={"strength_ranking": True}, outcomes=CREDITED)
    restored.epoch = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"  # restored between the listing and the read
    assert _commands(restored, strength=True).served().selector == "baseline"


def test_links_follow_the_plan_s_ordinals_through_failures_and_a_stop():
    """CP1 (Fable finding 10): the n-th test_runner call is the plan's n-th TEST; only passing ones get a link."""
    edit = AgentToolCall(tool_name="write_file", summary="wrote src/app.py")
    found = ml.links_for_passing(keyed, PROJECT, (LENS, RIM), [run(1, ordinal=0), edit, run(0, ordinal=1)])
    assert found == {2: link(RIM)}
    assert ml.links_for_passing(keyed, PROJECT, (LENS, RIM), [run(None, status="failed")]) == {}  # stopped: later TESTs never ran
    assert ml.links_for_passing(keyed, PROJECT, (LENS, RIM), [run(0, ordinal=None)]) == {}  # untyped facts give no link


def test_the_real_runner_s_test_calls_feed_the_join(tmp_path):
    """CP1 (Fable finding 10): the approved run's own TEST execution, not a double's fabricated calls, carries the typed exits."""
    import subprocess

    from optimus.agent.runner import AgentRunner, _DirectiveGate
    from optimus.agent.tools import AgentToolbox
    from tests.unit.agent.test_tools import approved_context

    codes = iter((0, 1))
    toolbox = AgentToolbox.for_workspace(
        workspace_root=tmp_path,
        context=approved_context(),
        run_id="s:2",
        shell_runner=lambda command: subprocess.CompletedProcess(command, next(codes), "", ""),
    )
    runner = AgentRunner.__new__(AgentRunner)  # only the TEST execution step is driven
    runner._test_deadline_seconds = 60  # type: ignore[attr-defined]
    plan = "TEST pytest tests/test_lens.py\nTEST pytest tests/test_rim.py\n"
    calls = runner._execute_test_directives(plan, toolbox=toolbox, gate=_DirectiveGate(None, run_id="s:2", phase="approved"))
    tests = approved_tests(plan, hashlib.sha256(plan.encode()).hexdigest())
    assert tests == (LENS, RIM) and [(c.exit_code, c.directive_ordinal) for c in calls] == [(0, 0), (1, 1)]
    assert ml.links_for_passing(keyed, PROJECT, tests, calls) == {0: link(LENS)}
    ((own,),) = [settle(calls, tests=tests)]  # LENS (the item's check) passed and RIM failed: cleared, but no credit
    assert (own.verdict, own.credit) == ("passed", False)


def test_a_served_pinned_lesson_keeps_its_slot_under_strength(tmp_path):
    from optimus.context import memory_serving as ms

    (tmp_path / "gauge.py").write_bytes(b"OFFSET = 7\n")
    digest = hashlib.sha256(b"OFFSET = 7\n").hexdigest()[:32]
    pinned = {"item": "m-" + "a" * 16, "lineage": (f"file:gauge.py@{digest}",)}
    store = _Store(pinned, *({"item": f"m-{x * 16}"} for x in "bcd"))
    served = ms.from_store(store, "project", root=tmp_path, strength=lambda items, epoch: {("m-" + "d" * 16, 1): 256})
    assert not served.reverify
    assert [i.item for i in served.optional] == ["m-" + "a" * 16, "m-" + "d" * 16, "m-" + "b" * 16]  # the pinned lesson stays first


def test_more_than_one_page_of_agent_lessons_keeps_the_baseline():
    """CP1 (Fable finding 7): never a partial strength order."""
    from optimus_security import memory_store_contract as msc

    items = [item(f"m-{n:016x}") for n in range(msc.MAX_OUTCOME_ITEMS + 1)]
    store = _Capable(capability={"strength_ranking": True}, outcomes={})
    assert _commands(store, strength=True)._strength_scores([(i, "1-0") for i in items], "") is None and "outcomes" not in store.asked


def test_the_runner_samples_the_branch_around_each_test_and_a_switch_voids_it(tmp_path, monkeypatch):
    """Codex CP1 finding 3 and its new major: sampled in the run's worker, never on the event loop; a switch while a TEST ran
    leaves no branch to vouch for."""
    import subprocess

    from optimus.agent.runner import AgentRunner, _DirectiveGate
    from optimus.agent.tools import AgentToolbox
    from optimus.context import memory_workspace
    from tests.unit.agent.test_tools import approved_context

    samples = iter(["main", "main", "side"])
    monkeypatch.setattr(memory_workspace, "head_branch", lambda _workspace: next(samples))
    toolbox = AgentToolbox.for_workspace(
        workspace_root=tmp_path,
        context=approved_context(),
        run_id="s:2",
        shell_runner=lambda command: subprocess.CompletedProcess(command, 0, "", ""),
    )
    runner = AgentRunner.__new__(AgentRunner)
    runner._test_deadline_seconds = 60  # type: ignore[attr-defined]
    plan = "TEST pytest tests/test_lens.py\nTEST pytest tests/test_rim.py\n"
    calls = runner._execute_test_directives(plan, toolbox=toolbox, gate=_DirectiveGate(None, run_id="s:2", phase="approved"))
    assert [c.execution_branch for c in calls] == ["main", ""]  # the second TEST saw main before it and side after it
    lineage = ("r0:tool:0", link(LENS), "branch:main")
    assert settle(calls, tests=(LENS, RIM), lineage=lineage) == ()


def test_the_branch_is_read_from_head_without_git_like_current_branch(tmp_path):
    """The runner's sample needs no subprocess; it agrees with current_branch for a branch, a detached HEAD and no Git."""
    from optimus.context import memory_workspace as mw

    assert mw.head_branch(tmp_path) == mw.current_branch(tmp_path)  # outside Git: the same marker
    git = tmp_path / "repo" / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_bytes(b"ref: refs/heads/feature/m6\n")
    assert mw.head_branch(tmp_path / "repo" / "src") == "feature/m6"
    linked = tmp_path / "wt"
    linked.mkdir()
    (git / "worktrees" / "wt").mkdir(parents=True)
    (git / "worktrees" / "wt" / "HEAD").write_bytes(b"0123456789012345678901234567890123456789\n")
    (linked / ".git").write_bytes(b"gitdir: ../repo/.git/worktrees/wt\n")
    assert mw.head_branch(linked) == mw._DETACHED


def test_a_gateway_that_stops_ranking_is_judged_on_that_turn_s_outcome_reply():
    """Codex CP3 review, new 3: a session's capability check is cached, so a Gateway replaced by a dormant one is caught by the
    capability the outcome reply carries: that turn serves the baseline, and the next turn asks the capability again."""
    store = _Capable(*({"item": name} for name in FOUR), capability={"strength_ranking": True}, outcomes=CREDITED)
    commands = _commands(store, strength=True)
    assert commands.served().selector == "strength"
    store.ranking_now = False  # the Gateway was replaced by one started without the flag
    store.capability = {"strength_ranking": False}
    assert commands.served().selector == "baseline"
    store.asked.clear()
    assert commands.served().selector == "baseline" and store.asked == ["capabilities"]  # asked again, then dormant: no outcome read
