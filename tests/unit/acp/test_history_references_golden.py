"""#555: turns that already succeed are unchanged. Every model input of these sequences equals main's byte for byte (sha256 after
replacing the workspace root and session id), in both modes and on both history shapes. The original fixture is the #711 capture
on 42170bd. The v2 fixture captures that same source with #721's planner versions and TEST example applied. The v3 fixture holds the
compared Agent cells that #258 changed (Plan 12.18 Task 6): with its planner versions, its WRITE rule and the `base_sha256=` it adds to a
kept plan undone, each equals 45c3227's under the same test driver, apart from the approved plan's own hash. The v4 fixture
covers the same 17 Agent cells with #409's non-indexed planner version and search grammar. Reversing just the version header
and optional search-grammar suffix of the captured inputs recovers all v3 digests. The v5 fixture covers the same Agent cells
with #665's non-indexed planner version and OBSERVE rule. Reverting just that header and rule in the captured inputs recovers
all v4 digests. Other compared cells retain their earlier inputs, and the closed set of #555 exceptions and their per-turn
facts use the historical behavior table."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.unit.acp import test_history_references as t

# Sequences whose turns all succeed today with every file they name attached, so #555 must leave every model input unchanged.
CASES = {
    "single-file": ["Explain c.py"],
    "follow-up": ["Explain c.py", "Now fix the second function."],
    "no-file": ["What is a good name for a counter?", "And for a total?"],
    "prompt-and-history": ["Explain c.py", "Explain b.py"],
    "history-then-both": ["Explain c.py", "Explain b.py and c.py"],  # the required order is main's on both shapes (Codex shape 1, F1)
    "both-then-reversed": ["Explain b.py and c.py", "Now compare c.py with b.py"],
}
SHAPES_FOR: dict[str, list[str]] = {}

AGENT = [(shape, "agent") for shape in t.SHAPES]  # in these rows main's Chat turn stops, so only Agent's turn succeeds on main


def _docs(root: Path) -> None:
    (root / "docs").mkdir()
    (root / "docs" / "nnotes.py").write_bytes(b"SPURIOUS" + chr(10).encode())


def _notes(root: Path) -> None:
    (root / "notes.py").write_bytes(b"NOTES" + chr(10).encode())  # a real notes.py, and no docs/nnotes.py


def _breaks(root: Path) -> dict:
    return {1: lambda: (root / "c.py").write_bytes(b"y" * (t.MAX + 1))}


# The behaviour table's other rows (design note section 4): only the cells whose every turn succeeds on main are compared.
TABLE = {
    "r4-retry": {"texts": ["Explain a.py", "Explain one/a.py"], "cells": [(shape, mode) for shape in t.SHAPES for mode in t.MODES]},
    "f4-newline": {
        "texts": ["Compare docs" + chr(10) + "notes.py please", "What is a good name for a counter?"],
        "cells": [(shape, mode) for shape in t.SHAPES for mode in t.MODES],
        "setup": _docs,
    },
    "r2-too-large": {"texts": ["Explain big.txt", "What is a good name for a counter variable?"], "cells": AGENT},
    "r3-too-large": {"texts": ["Explain big.txt", "Explain b.py"], "cells": AGENT},
    "r5-too-large": {"texts": ["Explain c.py", "Now explain the second function."], "cells": AGENT, "between": _breaks},
    "r1-too-large": {"texts": ["Explain big.txt"], "cells": AGENT},  # the control: the prompt's own too-large file, ranged reads as on main
    "r2-ambiguous": {"texts": ["Explain a.py", "What is a good name for a counter variable?"], "cells": [("absent", "agent")]},
    "r3-ambiguous": {"texts": ["Explain a.py", "Explain b.py"], "cells": [("absent", "agent")]},
    "history-settles": {"texts": ["Explain one/a.py", "Explain a.py"], "cells": [("absent", "agent")]},
    "f4-real-file": {
        "texts": ["Compare docs" + chr(10) + "notes.py please", "Explain b.py"],
        "cells": [(shape, mode) for shape in t.SHAPES for mode in t.MODES],
        "setup": _notes,
    },
}
FACTS: list[list] = []

# I1's closed list (orchestrator rulings, 2026-11-29): the cells where main sends a request and that request is #555 itself. Every other
# compared cell must equal main byte for byte. Nothing joins this list without the orchestrator's word. Each entry states, per turn,
# the run stop and the required files on main (checked against tests/fixtures/acp/p555-main-facts.json, captured on main) and on
# this branch.
A_STOP = ["AMBIGUOUS_WORKSPACE_REFERENCE", []]
EXCEPTIONS = {
    # The one exception where a turn that answered on main now stops: on the engine-absent shape main ranks over the whole envelope,
    # so history settles the prompt's own ambiguity, which Plan 12.13 Task 4 (a570c94) forbids and the attached shape already
    # refuses. The branch stops as the attached shape does; the stop names the candidates, so the person can type the exact path.
    ("history-settles", "absent", "agent"): (
        "history settles the prompt's ambiguity",
        [[None, ["one/a.py"]], [None, ["one/a.py", "out.py"]]],
        [[None, ["one/a.py"]], A_STOP],
    ),
    ("r4-retry", "absent", "chat"): (
        "the stop notice's second candidate attached",
        [A_STOP, [None, ["one/a.py", "two/a.py"]]],
        [A_STOP, [None, ["one/a.py"]]],
    ),
    ("r4-retry", "absent", "agent"): (
        "the stop notice's second candidate attached",
        [A_STOP, [None, ["one/a.py", "two/a.py"]]],
        [A_STOP, [None, ["one/a.py"]]],
    ),
    ("r2-ambiguous", "absent", "agent"): (
        "the stop notice's candidates attached",
        [A_STOP, [None, ["one/a.py", "two/a.py"]]],
        [A_STOP, [None, []]],
    ),
    ("r3-ambiguous", "absent", "agent"): (
        "the stop notice's candidates attached",
        [A_STOP, [None, ["one/a.py", "two/a.py", "b.py"]]],
        [A_STOP, [None, ["b.py"]]],
    ),
    ("f4-newline", "absent", "chat"): (
        "a file selected through the envelope's escaped newline",
        [[None, []], [None, ["docs/nnotes.py"]]],
        [[None, []], [None, []]],
    ),
    ("f4-newline", "absent", "agent"): (
        "a file selected through the envelope's escaped newline",
        [[None, []], [None, ["docs/nnotes.py", "out.py"]]],
        [[None, []], [None, ["out.py"]]],
    ),
    ("f4-real-file", "absent", "chat"): (
        "a named file dropped, read through the envelope's escaped newline as docs/nnotes.py",
        [[None, ["notes.py"]], [None, ["b.py"]]],
        [[None, ["notes.py"]], [None, ["notes.py", "b.py"]]],
    ),
    ("f4-real-file", "absent", "agent"): (
        "a named file dropped, read through the envelope's escaped newline as docs/nnotes.py",
        [[None, ["notes.py"]], [None, ["out.py", "b.py"]]],
        [[None, ["notes.py"]], [None, ["notes.py", "out.py", "b.py"]]],
    ),
    ("r2-too-large", "absent", "agent"): (
        "nothing shown for a file only turn 1 named",
        [[None, []], [None, []]],
        [[None, []], [None, ["out.py"]]],
    ),
    ("r2-too-large", "attached", "agent"): (
        "nothing shown for a file only turn 1 named",
        [[None, []], [None, []]],
        [[None, []], [None, ["out.py"]]],
    ),
    ("r3-too-large", "absent", "agent"): (
        "nothing shown, b.py included",
        [[None, []], [None, []]],
        [[None, []], [None, ["b.py", "out.py"]]],
    ),
    ("r3-too-large", "attached", "agent"): (
        "nothing shown, b.py included",
        [[None, []], [None, []]],
        [[None, []], [None, ["b.py", "out.py"]]],
    ),
    ("r5-too-large", "absent", "agent"): (
        "nothing shown after c.py grew too large",
        [[None, ["c.py"]], [None, []]],
        [[None, ["c.py"]], [None, ["out.py"]]],
    ),
    ("r5-too-large", "attached", "agent"): (
        "nothing shown after c.py grew too large",
        [[None, ["c.py"]], [None, []]],
        [[None, ["c.py"]], [None, ["out.py"]]],
    ),
}


def digests(tmp_path: Path, calls: list[str], session_ids: list[str]) -> list[str]:
    out = []
    for text in calls:
        for sid in session_ids:
            text = text.replace(sid, "<session>")
        text = text.replace(str(tmp_path), "<root>").replace(tmp_path.as_posix(), "<root>")
        out.append("sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest())  # prefixed: a bare hex string trips the secret scan
    return out


async def run_case(tmp_path: Path, shape: str, mode: str, texts: list[str], setup=None, between=None) -> list[str]:
    root = t._workspace(tmp_path)
    if setup is not None:
        setup(root)
    captured: list[str] = []
    real = t._SamePlan.create_response

    def recording(self, *, model, input_text, metadata=None):
        captured.append(input_text)
        return real(self, model=model, input_text=input_text, metadata=metadata)

    t._SamePlan.create_response = recording  # type: ignore[method-assign]
    try:
        sessions: list[str] = []
        real_session = t._session

        async def session(*args, **kwargs):
            made = await real_session(*args, **kwargs)
            sessions.append(made[3])
            return made

        t._session = session  # type: ignore[assignment]
        try:
            per_turn: list[list[str]] = [[]]
            real_assemble = t.runner_module.assemble_workspace_context_for_prompt

            def spy(*args, **kwargs):  # each turn's required files, as the runner assembled them (no index in these sessions)
                result = real_assemble(*args, **kwargs)
                per_turn[-1] = list(result.prioritized_paths)
                return result

            t.runner_module.assemble_workspace_context_for_prompt = spy  # type: ignore[assignment]
            try:
                out = await t._turns(root, shape, mode, texts, per_turn, between=None if between is None else between(root))
            finally:
                t.runner_module.assemble_workspace_context_for_prompt = real_assemble  # type: ignore[assignment]
        finally:
            t._session = real_session  # type: ignore[assignment]
    finally:
        t._SamePlan.create_response = real  # type: ignore[method-assign]
    FACTS[:] = [[stop, paths] for stop, _sent, paths in out]  # each turn's stop and required files, for the exception cells
    return digests(root, captured, sessions)


PARAMS = [(name, shape, mode) for name in CASES for shape in SHAPES_FOR.get(name, t.SHAPES) for mode in t.MODES]
TABLE_PARAMS = [(name, shape, mode) for name, case in TABLE.items() for shape, mode in case["cells"]]
FIXTURES = Path(__file__).parents[2] / "fixtures" / "acp"
HISTORICAL_MAIN = json.loads((FIXTURES / "p555-main-inputs.json").read_text(encoding="utf-8"))
V2 = json.loads((FIXTURES / "p555-main-inputs_v2.json").read_text(encoding="utf-8"))
V3 = json.loads((FIXTURES / "p555-main-inputs_v3.json").read_text(encoding="utf-8"))
V4 = json.loads((FIXTURES / "p555-main-inputs_v4.json").read_text(encoding="utf-8"))
V5 = json.loads((FIXTURES / "p555-main-inputs_v5.json").read_text(encoding="utf-8"))
MAIN = {**V2, **V3, **V4, **V5}
MAIN_FACTS = json.loads((FIXTURES / "p555-main-facts.json").read_text(encoding="utf-8"))


@pytest.mark.skipif(bool(os.environ.get("P555_CAPTURE")), reason="capturing")
def test_the_fixture_covers_every_case():
    assert sorted(MAIN) == sorted(f"{name}|{shape}|{mode}" for name, shape, mode in (*PARAMS, *TABLE_PARAMS))
    assert V2.keys() == HISTORICAL_MAIN.keys()
    agent = {key for key, calls in HISTORICAL_MAIN.items() if calls and key.endswith("|agent")}
    assert {key for key in V2 if V2[key] != HISTORICAL_MAIN[key]} == agent  # #721 only changes Agent planner inputs.
    assert V3.keys() == agent - {"|".join(cell) for cell in EXCEPTIONS}  # so does #258
    assert all(V3[key] != V2[key] for key in V3)
    assert V4.keys() == V3.keys()
    assert all(V4[key] != V3[key] and len(V4[key]) == len(V3[key]) for key in V4)
    assert V5.keys() == V4.keys()
    assert all(V5[key] != V4[key] and len(V5[key]) == len(V4[key]) for key in V5)
    assert set(EXCEPTIONS) <= set(TABLE_PARAMS)  # every exception is a compared cell of the table
    assert sorted(MAIN_FACTS) == sorted(f"{name}|{shape}|{mode}" for name, shape, mode in TABLE_PARAMS)


@pytest.mark.parametrize(("name", "shape", "mode"), PARAMS)
async def test_a_turn_that_succeeds_today_sends_exactly_mains_model_inputs(tmp_path, name, shape, mode):
    got = await run_case(tmp_path, shape, mode, CASES[name])
    capture = os.environ.get("P555_CAPTURE")  # set only on main, to regenerate the fixture
    if capture:
        found = json.loads(Path(capture).read_text(encoding="utf-8")) if Path(capture).exists() else {}
        found[f"{name}|{shape}|{mode}"] = got
        Path(capture).write_text(json.dumps(found, indent=1, sort_keys=True) + chr(10), encoding="utf-8", newline=chr(10))
        return
    assert got == MAIN[f"{name}|{shape}|{mode}"]


@pytest.mark.parametrize(("name", "shape", "mode"), TABLE_PARAMS)
async def test_every_table_cell_that_succeeds_on_main_is_mains_except_the_named_defects(tmp_path, name, shape, mode):
    """Each cell equals main's model inputs byte for byte, unless EXCEPTIONS names it; a named cell must differ, so the list stays
    exactly the cells where main's success is the defect."""
    case = TABLE[name]
    got = await run_case(tmp_path, shape, mode, case["texts"], case.get("setup"), case.get("between"))
    capture = os.environ.get("P555_CAPTURE")
    if capture:
        found = json.loads(Path(capture).read_text(encoding="utf-8")) if Path(capture).exists() else {}
        found[f"{name}|{shape}|{mode}"] = got
        Path(capture).write_text(json.dumps(found, indent=1, sort_keys=True) + chr(10), encoding="utf-8", newline=chr(10))
        facts = os.environ.get("P555_FACTS")
        if facts:
            seen = json.loads(Path(facts).read_text(encoding="utf-8")) if Path(facts).exists() else {}
            seen[f"{name}|{shape}|{mode}"] = FACTS
            Path(facts).write_text(json.dumps(seen, indent=1, sort_keys=True) + chr(10), encoding="utf-8", newline=chr(10))
        return
    main = MAIN[f"{name}|{shape}|{mode}"]
    if (name, shape, mode) in EXCEPTIONS:
        _why, on_main, on_branch = EXCEPTIONS[(name, shape, mode)]
        assert MAIN_FACTS[f"{name}|{shape}|{mode}"] == on_main  # what main sends, as captured on main
        assert FACTS == on_branch and got != main  # what this branch sends instead
    else:
        assert got == main
