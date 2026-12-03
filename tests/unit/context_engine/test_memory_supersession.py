"""Plan 12.16 Task 2: deterministic duplicate supersession in the engine: equivalence, the Gate's decision and the fold."""

from __future__ import annotations

from dataclasses import replace

import pytest

from context_engine import memory_gate
from context_engine.contracts import ContractError
from context_engine.memory_contracts import MemoryEvent
from context_engine.memory_projection import ItemState, fold

KEEPER, LOSER = "m-" + "1" * 16, "m-" + "9" * 16


def lesson(item: str, *lineage: str, **changes: object) -> ItemState:
    base = ItemState(
        "p-1",
        item,
        1,
        "agent-derived",
        "active",
        "lesson",
        "felt ring",
        "A felt ring stops the rattle.",
        "project",
        (),
        lineage or (f"{item}:run:tool:0",),
        None,
        None,
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def test_only_independent_run_evidence_may_differ():
    link = "check:" + "a" * 32
    assert memory_gate.duplicates(lesson(KEEPER, "r1:tool:0", link), lesson(LOSER, "r2:tool:3", link))
    # CP1 (Fable finding 3): different validation links are not duplicates, or an unlinked keeper would block credit for good
    assert not memory_gate.duplicates(lesson(KEEPER, "r1:tool:0"), lesson(LOSER, "r2:tool:3", link))
    assert not memory_gate.duplicates(lesson(KEEPER, "r1:tool:0", "check:" + "b" * 32), lesson(LOSER, "r2:tool:3", link))
    assert memory_gate.duplicates(lesson(KEEPER, "branch:main", "r1:tool:0"), lesson(LOSER, "r2:tool:0", "branch:main"))


@pytest.mark.parametrize(
    "changes",
    [
        {"statement": "A felt ring stops the hum."},
        {"kind": "procedure"},
        {"scope": "other"},
        {"valid_until_ms": 5},
        {"anchors": ("b:0-4",)},
        {"lineage": ("r2:tool:0", "branch:side")},
        {"lineage": ("r2:tool:0", "file:src/gauge.py@" + "0" * 32)},
        {"project": "p-2"},
    ],
    ids=["statement", "kind", "scope", "validity", "anchors", "branch", "file", "project"],
)
def test_any_other_difference_is_not_a_duplicate(changes: dict[str, object]):
    assert not memory_gate.duplicates(lesson(KEEPER), lesson(LOSER, **changes))  # type: ignore[arg-type]


def test_the_higher_id_retires_to_the_keeper_s_exact_version():
    decision = memory_gate.supersede_duplicate(lesson(LOSER), lesson(KEEPER, version=3), user_items_in_scope=False)
    assert (decision.outcome, decision.reason) == ("append", "SUPERSEDED_DUPLICATE")
    draft = decision.draft
    assert draft is not None and (draft.item, draft.expected_version, draft.action, draft.status, draft.title, draft.statement) == (
        LOSER,
        1,
        "supersede_duplicate",
        "superseded",
        "",
        "",
    )
    assert draft.lineage == (f"duplicate-of:{KEEPER}@3",)


@pytest.mark.parametrize(
    ("loser", "keeper", "users", "reason"),
    [
        (lesson(LOSER), lesson(KEEPER), True, "USER_ITEMS_IN_SCOPE"),
        (lesson(KEEPER), lesson(LOSER), False, "NOT_A_DUPLICATE"),  # never the lower id
        (lesson(LOSER), lesson(LOSER), False, "NOT_A_DUPLICATE"),
        (lesson(LOSER), lesson(KEEPER, status="withdrawn"), False, "DUPLICATE_NOT_ACTIVE"),
        (lesson(LOSER, status="reverify"), lesson(KEEPER), False, "DUPLICATE_NOT_ACTIVE"),
        (lesson(LOSER, trust="user-authored", kind="fact"), lesson(KEEPER), False, "DUPLICATE_NOT_ACTIVE"),
        (lesson(LOSER, trust="legacy-import"), lesson(KEEPER), False, "DUPLICATE_NOT_ACTIVE"),
        (lesson(LOSER, statement="other"), lesson(KEEPER), False, "NOT_A_DUPLICATE"),
    ],
    ids=["user-item", "lower-id", "same-item", "keeper-withdrawn", "loser-reverify", "user-authored", "imported", "different"],
)
def test_anything_uncertain_is_refused(loser: ItemState, keeper: ItemState, users: bool, reason: str):
    decision = memory_gate.supersede_duplicate(loser, keeper, user_items_in_scope=users)
    assert (decision.outcome, decision.reason, decision.draft) == ("refuse", reason, None)


def _event(version: int, action: str, **changes: object) -> MemoryEvent:
    fields = {
        "event_id": f"e-{version}",
        "project": "p-1",
        "item": LOSER,
        "version": version,
        "action": action,
        "trust": "agent-derived",
        "status": "active",
        "kind": "lesson",
        "title": "felt ring",
        "statement": "A felt ring stops the rattle.",
        "scope": "project",
        "anchors": (),
        "lineage": ("r2:tool:0",),
        "valid_from_ms": 0,
        "valid_until_ms": 0,
        **changes,
    }
    return MemoryEvent(**fields)  # type: ignore[arg-type]


def test_the_fold_keeps_what_was_said_and_points_at_the_keeper():
    retired = _event(2, "supersede_duplicate", status="superseded", title="", statement="", lineage=(f"duplicate-of:{KEEPER}@1",))
    state = fold([_event(1, "admit"), retired])[LOSER]
    assert (state.version, state.status, state.statement, state.lineage) == (
        2,
        "superseded",
        "A felt ring stops the rattle.",
        (f"duplicate-of:{KEEPER}@1",),
    )
    assert not state.live and not state.servable


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "superseded"},  # a payload
        {"status": "withdrawn", "title": "", "statement": ""},
        {"status": "superseded", "title": "", "statement": "", "trust": "legacy-import"},
        {"status": "superseded", "title": "", "statement": "", "lineage": ()},
        {"status": "superseded", "title": "", "statement": "", "lineage": (f"duplicate-of:{KEEPER}@1", "r:tool:0")},
    ],
    ids=["payload", "status", "trust", "no-keeper", "extra-lineage"],
)
def test_a_supersession_names_only_its_keeper_and_carries_nothing(changes: dict[str, object]):
    with pytest.raises(ContractError):
        _event(2, "supersede_duplicate", **changes)


@pytest.mark.parametrize("ref", ["imported:note-3", "s:1:context:history", "anything"], ids=["imported", "context", "bare"])
def test_lineage_of_unknown_provenance_is_never_treated_as_run_evidence(ref: str):
    """Codex CP1 finding 5: only host-issued '<run>:tool:<n>' references and the condition and link forms are understood."""
    assert not memory_gate.duplicates(lesson(KEEPER, "r1:tool:0"), lesson(LOSER, ref))
    assert memory_gate.duplicates(lesson(KEEPER, "s-1:4:tool:0"), lesson(LOSER, "s-2:7:tool:12"))


def test_two_branch_conditions_are_ambiguous_and_never_merge():
    """Codex CP1 finding 5: serving reads only the first branch condition, so two are never compared as a set."""
    assert not memory_gate.duplicates(
        lesson(KEEPER, "r1:tool:0", "branch:main", "branch:side"), lesson(LOSER, "r2:tool:0", "branch:side", "branch:main")
    )
