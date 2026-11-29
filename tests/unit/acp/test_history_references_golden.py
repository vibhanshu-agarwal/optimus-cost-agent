"""#555: turns that already succeed are unchanged. Every model input of these sequences equals main's byte for byte (sha256 after
replacing the workspace root and session id), in both modes and on both history shapes. The fixture was made on main fd51fae by
the kit's `capture_inputs.py` (this module's capture half); regenerate it only if main's model inputs change."""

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


def _breaks(root: Path) -> dict:
    return {1: lambda: (root / "c.py").write_bytes(b"y" * (t.MAX + 1))}


# The behaviour table's other rows (design note section 4): only the cells whose every turn succeeds on main are compared.
TABLE = {
    "r4-retry": {"texts": ["Explain a.py", "Explain one/a.py"], "cells": [(shape, mode) for shape in t.SHAPES for mode in t.MODES]},
    "f4-newline": {"texts": ["Compare docs" + chr(10) + "notes.py please", "What is a good name for a counter?"],
                   "cells": [(shape, mode) for shape in t.SHAPES for mode in t.MODES], "setup": _docs},
    "r2-too-large": {"texts": ["Explain big.txt", "What is a good name for a counter variable?"], "cells": AGENT},
    "r3-too-large": {"texts": ["Explain big.txt", "Explain b.py"], "cells": AGENT},
    "r5-too-large": {"texts": ["Explain c.py", "Now explain the second function."], "cells": AGENT, "between": _breaks},
}

# I1's closed list (orchestrator ruling, 2026-11-29): the cells where main sends a request and that request is #555 itself. Every
# other compared cell must equal main byte for byte. Nothing joins this list without the orchestrator's word.
EXCEPTIONS = {
    ("r4-retry", "absent", "chat"): "main also attaches two/a.py, the stop notice's second candidate; the branch attaches one/a.py only",
    ("r4-retry", "absent", "agent"): "main also attaches two/a.py, the stop notice's second candidate; the branch attaches one/a.py only",
    ("f4-newline", "absent", "chat"): "main attaches docs/nnotes.py, read through the envelope's escaped newline; the branch attaches nothing",
    ("f4-newline", "absent", "agent"): "main attaches docs/nnotes.py, read through the envelope's escaped newline; the branch attaches nothing",
    ("r2-too-large", "absent", "agent"): "main plans with an empty workspace section for a file only turn 1 named; the branch shows out.py",
    ("r2-too-large", "attached", "agent"): "main plans with an empty workspace section for a file only turn 1 named; the branch shows out.py",
    ("r3-too-large", "absent", "agent"): "main plans with nothing shown, b.py included; the branch shows b.py and out.py",
    ("r3-too-large", "attached", "agent"): "main plans with nothing shown, b.py included; the branch shows b.py and out.py",
    ("r5-too-large", "absent", "agent"): "main plans with nothing shown after c.py grew too large; the branch shows out.py",
    ("r5-too-large", "attached", "agent"): "main plans with nothing shown after c.py grew too large; the branch shows out.py",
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
            await t._turns(root, shape, mode, texts, [[]], between=None if between is None else between(root))
        finally:
            t._session = real_session  # type: ignore[assignment]
    finally:
        t._SamePlan.create_response = real  # type: ignore[method-assign]
    return digests(root, captured, sessions)


PARAMS = [(name, shape, mode) for name in CASES for shape in SHAPES_FOR.get(name, t.SHAPES) for mode in t.MODES]
TABLE_PARAMS = [(name, shape, mode) for name, case in TABLE.items() for shape, mode in case["cells"]]
MAIN = json.loads((Path(__file__).parents[2] / "fixtures" / "acp" / "p555-main-inputs.json").read_text(encoding="utf-8"))


@pytest.mark.skipif(bool(os.environ.get("P555_CAPTURE")), reason="capturing")
def test_the_fixture_covers_every_case():
    assert sorted(MAIN) == sorted(f"{name}|{shape}|{mode}" for name, shape, mode in (*PARAMS, *TABLE_PARAMS))
    assert set(EXCEPTIONS) <= set(TABLE_PARAMS)  # every exception is a compared cell of the table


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
        return
    main = MAIN[f"{name}|{shape}|{mode}"]
    if (name, shape, mode) in EXCEPTIONS:
        assert got != main, f"{name}|{shape}|{mode} now equals main: take it off EXCEPTIONS"
    else:
        assert got == main
