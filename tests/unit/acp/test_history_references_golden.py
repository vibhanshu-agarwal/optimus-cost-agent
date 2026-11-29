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


def digests(tmp_path: Path, calls: list[str], session_ids: list[str]) -> list[str]:
    out = []
    for text in calls:
        for sid in session_ids:
            text = text.replace(sid, "<session>")
        text = text.replace(str(tmp_path), "<root>").replace(tmp_path.as_posix(), "<root>")
        out.append("sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest())  # prefixed: a bare hex string trips the secret scan
    return out


async def run_case(tmp_path: Path, shape: str, mode: str, texts: list[str]) -> list[str]:
    root = t._workspace(tmp_path)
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
            await t._turns(root, shape, mode, texts, [[]])
        finally:
            t._session = real_session  # type: ignore[assignment]
    finally:
        t._SamePlan.create_response = real  # type: ignore[method-assign]
    return digests(root, captured, sessions)


PARAMS = [(name, shape, mode) for name in CASES for shape in SHAPES_FOR.get(name, t.SHAPES) for mode in t.MODES]
MAIN = json.loads((Path(__file__).parents[2] / "fixtures" / "acp" / "p555-main-inputs.json").read_text(encoding="utf-8"))


@pytest.mark.skipif(bool(os.environ.get("P555_CAPTURE")), reason="capturing")
def test_the_fixture_covers_every_case():
    assert sorted(MAIN) == sorted(f"{name}|{shape}|{mode}" for name, shape, mode in PARAMS)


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
