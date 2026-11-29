"""#555 PROTOTYPE BRANCH: the current head's tests, kept as the golden test's helpers; tests of removed machinery fail by design.

A file named only in an earlier turn of the same session never stops a later turn.

Every test goes through `session/prompt` behind the real adapter and the real runner, multi-turn in one session, for both
modes and for both history shapes: engine-absent (history is the JSON envelope) and attached (the exact selection text).
Each test asserts the DESIRED behaviour; the design note records what main does today for each row.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore
from optimus.agent import runner as runner_module
from optimus.agent.workspace_context import DEFAULT_WORKSPACE_CONTEXT_MAX_BYTES
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_context_engine_admission import SummarizerCall, make_attachment
from tests.unit.acp.test_spec_protocol import _recording_outbound, _rpc
from tests.unit.agent.test_directive_path_characters import _RealRunner, _SamePlan

NL = chr(10)
BS = chr(92)  # a backslash
STOPS = {"AMBIGUOUS_WORKSPACE_REFERENCE", "WORKSPACE_REFERENCE_NOT_READABLE", "REQUIRED_WORKSPACE_FILE_TOO_LARGE"}
MODES = ["chat", "agent"]
SHAPES = ["absent", "attached"]
# turn 1's prompt and the stop it gives on its own
FIRST = {
    "ambiguous": ("Explain a.py", "AMBIGUOUS_WORKSPACE_REFERENCE"),
    "not_readable": ("Explain latin1.txt", "WORKSPACE_REFERENCE_NOT_READABLE"),
    "too_large": ("Explain big.txt", "REQUIRED_WORKSPACE_FILE_TOO_LARGE"),
}


NOTE = "named in earlier messages"  # the desired bounded line in the workspace context (design note 4a)
HISTORY_ONLY = {"one/a.py", "two/a.py", "latin1.txt", "big.txt"}


@pytest.fixture(autouse=True)
def required(monkeypatch) -> list[list[str]]:
    """Per turn, the required (prioritized) paths of the last workspace context the runner assembled (no index in these sessions)."""
    per_turn: list[list[str]] = [[]]
    real = runner_module.assemble_workspace_context_for_prompt

    def spy(*args, **kwargs):
        result = real(*args, **kwargs)
        per_turn[-1] = list(result.prioritized_paths)
        return result

    monkeypatch.setattr(runner_module, "assemble_workspace_context_for_prompt", spy)
    return per_turn


def _workspace(root: Path) -> Path:
    for relative, data in {
        "one/a.py": b"ONE_A\n",
        "two/a.py": b"TWO_A\n",
        "latin1.txt": b"caf" + bytes([0xE9]) + b"\n",
        "big.txt": b"BIG_START\n" + b"x" * (DEFAULT_WORKSPACE_CONTEXT_MAX_BYTES + 1) + b"\n",
        "b.py": b"B_BODY\n",
        "c.py": b"def first():\n    return 'C_FIRST'\n\ndef second():\n    return 'C_SECOND'\n",
    }.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


async def _session(tmp_path: Path, shape: str, mode: str):
    gateway = _SamePlan("WRITE out.py" + NL + "x" + NL)
    outbound = _recording_outbound()
    attachment = make_attachment(summarizer=SummarizerCall(), tail=100_000) if shape == "attached" else None
    adapter = AcpDuplexAdapter(runner=checked_agent_runner(_RealRunner(gateway)), workspace_root=tmp_path,
                               sessions=InMemoryAcpSpecSessionStore(), outbound=outbound, context_attachment=attachment)
    new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    session_id = (await _rpc(adapter, new))["result"]["sessionId"]
    set_mode = {"jsonrpc": "2.0", "id": "m", "method": "session/set_mode", "params": {"sessionId": session_id, "modeId": mode}}
    assert "result" in await _rpc(adapter, set_mode)
    return adapter, outbound, gateway, session_id


def _chunks(notifications) -> list[str]:
    updates = [n["params"]["update"] for n in notifications if n["method"] == "session/update"]
    return [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"]


async def _turns(tmp_path: Path, shape: str, mode: str, texts, required, between=None, chunks: list[list[str]] | None = None):
    """Each item of `texts` is one prompt in one session; `between[i]`, if given, runs before prompt i (a file changes). `chunks`
    receives each turn's message chunks, as the person sees them."""
    adapter, outbound, gateway, session_id = await _session(tmp_path, shape, mode)
    out = []
    for number, text in enumerate(texts, start=2):
        if between and between.get(number - 2):
            between[number - 2]()
        required.append([])
        before = len(gateway.calls)
        seen = len(outbound.notifications)
        prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}
        task = asyncio.create_task(_rpc(adapter, {"jsonrpc": "2.0", "id": number, "method": "session/prompt", "params": prompt}))
        permission = asyncio.create_task(outbound.wait_for_request("session/request_permission"))
        await asyncio.wait({task, permission}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        approved = permission.done()
        if approved:  # Agent asks before its WRITE; approved, so the turn completes and is kept in the history
            (tmp_path / "out.py").unlink(missing_ok=True)
            outbound.respond(permission.result()["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})
            outbound.requests.clear()  # the next turn waits for its own request
        else:
            permission.cancel()
        response = await asyncio.wait_for(task, timeout=10)
        if approved:
            assert (tmp_path / "out.py").read_text(encoding="utf-8").strip() == "x"  # the approval took effect: the turn committed
        if chunks is not None:
            chunks.append(_chunks(outbound.notifications[seen:]))
        out.append((response["result"].get("_meta", {}).get("runStopReason"), gateway.calls[before] if len(gateway.calls) > before else "", list(required[-1])))
    return out


# --- row 1: turn 1's own stop is unchanged ---------------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(FIRST))
async def test_row1_the_current_prompts_own_reference_still_stops(tmp_path, kind, mode, shape, required):
    text, stop = FIRST[kind]
    [(got, sent, _)] = await _turns(_workspace(tmp_path), shape, mode, [text], required)
    if mode == "agent" and kind == "too_large":
        # Agent plans with ranged reads of a too-large file it was asked about (main): sized for the planner, never shown
        assert got not in STOPS and "- big.txt: size " in sent and "BIG_START" not in sent
    else:
        assert got == stop


# --- row 2: turn 2 names no file -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(FIRST))
async def test_row2_a_later_turn_that_names_no_file_is_not_stopped_by_history(tmp_path, kind, mode, shape, required):
    text, _stop = FIRST[kind]
    [_, (got, sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, [text, "What is a good name for a counter variable?"], required)
    assert got not in STOPS
    assert not HISTORY_ONLY & set(paths)  # nothing history could not attach cleanly is required, notice candidates included
    assert NOTE in sent  # and the model is told what was not attached


# --- row 3: turn 2 names a different file --------------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(FIRST))
async def test_row3_a_later_turn_naming_another_file_gets_that_file(tmp_path, kind, mode, shape, required):
    text, _stop = FIRST[kind]
    [_, (got, sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, [text, "Explain b.py"], required)
    assert got not in STOPS
    assert paths[:1] == ["b.py"] and not HISTORY_ONLY & set(paths) and NOTE in sent


# --- row 4: turn 2 names the exact path that settles turn 1's ambiguity (Plan 12.13 Task 4, unchanged) -------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_row4_the_exact_path_retry_settles_and_attaches_only_the_chosen_file(tmp_path, mode, shape, required):
    [(first, _, _), (got, _sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, ["Explain a.py", "Explain one/a.py"], required)
    assert first == "AMBIGUOUS_WORKSPACE_REFERENCE"
    assert got not in STOPS
    assert paths == ["one/a.py"]  # never the unchosen candidate the stop notice listed


# --- row 5: a file an earlier completed turn attached later becomes unreadable or too large ------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("change", ["not_readable", "too_large"])
async def test_row5_a_completed_turns_file_that_later_breaks_never_stops_the_follow_up(tmp_path, change, mode, shape, required):
    root = _workspace(tmp_path)

    def breaks() -> None:
        data = b"caf" + bytes([0xE9]) + NL.encode() if change == "not_readable" else b"y" * (DEFAULT_WORKSPACE_CONTEXT_MAX_BYTES + 1)
        (root / "c.py").write_bytes(data)

    [(first, _, first_paths), (got, sent, paths)] = await _turns(root, shape, mode, ["Explain c.py", "Now explain the second function."], required,
                                                                 between={1: breaks})
    assert first not in STOPS and "c.py" in first_paths
    assert got not in STOPS
    assert "c.py" not in paths and NOTE in sent and "c.py" in sent.split(NOTE, 1)[1].split(chr(10), 1)[0]


# --- row 6: the Plan 12.2 follow-up still gets the earlier turn's file ---------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_row6_a_follow_up_naming_no_file_still_gets_the_earlier_turns_file(tmp_path, mode, shape, required):
    [_, (got, sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, ["Explain c.py", "Now fix the second function."], required)
    assert got not in STOPS
    assert "c.py" in paths and "C_SECOND" in sent and NOTE not in sent


# --- F4 (#701): a newline in an earlier prompt never joins two names into a path ----------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_f4_a_newline_in_history_never_reads_as_a_path_separator(tmp_path, mode, shape, required):
    root = _workspace(tmp_path)
    (root / "docs").mkdir()
    (root / "docs" / "nnotes.py").write_bytes(b"SPURIOUS" + NL.encode())
    [_, (got, _sent, paths)] = await _turns(root, shape, mode, ["Compare docs" + NL + "notes.py please", "What is a good name for a counter?"], required)
    assert got not in STOPS and "docs/nnotes.py" not in paths


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_f4_a_punctuated_name_split_by_a_newline_never_selects_and_an_exact_history_path_still_does(tmp_path, mode, shape, required):
    root = _workspace(tmp_path)
    (root / "docs (old)").mkdir()
    (root / "docs (old)" / "nnotes.py").write_bytes(b"SPURIOUS" + NL.encode())
    (root / "docs" / "real.py").parent.mkdir()
    (root / "docs" / "real.py").write_bytes(b"REAL" + NL.encode())
    texts = ["Compare docs (old)" + NL + "notes.py please, and docs/real.py", "What is a good name for a counter?"]
    [_, (got, _sent, paths)] = await _turns(root, shape, mode, texts, required)
    assert got not in STOPS and "docs (old)/nnotes.py" not in paths
    assert "docs/real.py" in paths  # the control: a whole path an earlier prompt named is still suggested and attached


# --- the person's notice (orchestrator ruling 3): once per file and reason, never in the history -------------------------

TOLD = "named in earlier messages"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_the_person_is_told_once_per_file_and_reason_and_again_when_the_reason_changes(tmp_path, mode, shape, required):
    root = _workspace(tmp_path)

    def unreadable() -> None:
        (root / "big.txt").write_bytes(b"caf" + bytes([0xE9]) + NL.encode())

    chunks: list[list[str]] = []
    texts = ["Explain big.txt", "What is a good name for a counter?", "And for a total?", "And for a maximum?"]
    out = await _turns(root, shape, mode, texts, required, between={3: unreadable}, chunks=chunks)
    told = [[chunk for chunk in turn if TOLD in chunk] for turn in chunks]
    assert told[0] == [] and len(told[1]) == 1 and "big" + BS + ".txt (too large for the context)" in told[1][0]  # escaped as #688 does
    assert "Name a file again to require it." in told[1][0]
    assert told[2] == []  # the same file, the same reason: `/why` only
    assert len(told[3]) == 1 and "big" + BS + ".txt (cannot be read safely)" in told[3][0]  # the reason changed
    assert all(NOTE in sent for _stop, sent, _paths in out[1:])  # the model is told on every affected turn


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_a_turn_after_a_noticed_turn_selects_nothing_from_the_notice(tmp_path, mode, shape, required):
    """The model's line names `one/a.py` and `two/a.py` and the person's notice names `a.py`; neither is ever in the history,
    so neither selects."""
    texts = ["Explain a.py", "What is a good name for a counter?", "And for a total?"]
    chunks: list[list[str]] = []
    out = await _turns(_workspace(tmp_path), shape, mode, texts, required, chunks=chunks)
    assert any(TOLD in chunk for chunk in chunks[1]) and "a.py (ambiguous: one/a.py, two/a.py)" in out[1][1]  # both were sent
    for _stop, _sent, paths in out[1:]:
        assert not {"one/a.py", "two/a.py"} & set(paths)


@pytest.mark.parametrize("shape", SHAPES)
async def test_naming_the_file_again_makes_it_required_again(tmp_path, shape, required):
    texts = ["Explain big.txt", "What is a good name for a counter?", "Explain big.txt again"]
    [_, (second, _, _), (third, _, _)] = await _turns(_workspace(tmp_path), shape, "chat", texts, required)
    assert second not in STOPS and third == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


@pytest.mark.parametrize("shape", SHAPES)
async def test_the_current_prompts_failure_is_reported_never_masked_by_a_history_ambiguity(tmp_path, shape, required):
    [_, (got, _, _)] = await _turns(_workspace(tmp_path), shape, "chat", ["Explain a.py", "Explain big.txt"], required)
    assert got == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_history_files_that_fit_alone_but_not_together_keep_the_first_and_say_why(tmp_path, mode, shape, required):
    root = _workspace(tmp_path)
    for name in ("h1.py", "h2.py"):
        (root / name).write_bytes(name.encode() + b"\n" + b"#" * (DEFAULT_WORKSPACE_CONTEXT_MAX_BYTES // 2))
    chunks: list[list[str]] = []
    [_, (got, sent, paths)] = await _turns(root, shape, mode, ["Compare h1.py with h2.py", "Explain b.py"], required, chunks=chunks)
    assert got not in STOPS and paths[:2] == ["b.py", "h1.py"] and "h2.py" not in paths
    assert "h2.py (did not fit beside this turn's files)" in sent


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_a_secret_named_earlier_is_counted_never_shown(tmp_path, mode, shape, required):
    root = _workspace(tmp_path)
    (root / ".env").write_bytes(b"X=1" + NL.encode())
    chunks: list[list[str]] = []
    out = await _turns(root, shape, mode, ["Explain .env", "What is a good name for a counter?"], required, chunks=chunks)
    [(first, _, _), (got, sent, _)] = out
    assert first == "WORKSPACE_REFERENCE_NOT_READABLE" and got not in STOPS
    [told] = [chunk for chunk in chunks[1] if TOLD in chunk]
    assert ".env" not in told and "1 file not shown" in told
    line = sent.split(NOTE, 1)[1].split(NL, 1)[0]
    assert ".env" not in line and "1 other file" in line


@pytest.mark.parametrize("mode", MODES)
async def test_a_deleted_or_newly_ambiguous_file_from_history_never_stops_the_follow_up(tmp_path, mode, required):
    root = _workspace(tmp_path)

    def changes() -> None:
        (root / "b.py").unlink()
        (root / "sub").mkdir()
        (root / "sub" / "c.py").write_bytes(b"OTHER_C" + NL.encode())

    texts = ["Explain b.py and c.py", "Now explain the second function."]
    [_, (got, sent, paths)] = await _turns(root, "attached", mode, texts, required, between={1: changes})
    assert got not in STOPS and not {"b.py", "c.py", "sub/c.py"} & set(paths)
    assert "c.py (ambiguous: c.py, sub/c.py)" in sent  # a deleted file is simply gone, as an unknown name is today


@pytest.mark.parametrize("mode", MODES)
async def test_why_explains_a_file_an_earlier_message_named_and_the_turn_left_out(tmp_path, mode, required):
    chunks: list[list[str]] = []
    texts = ["Explain big.txt", "What is a good name for a counter?", "/why"]
    await _turns(_workspace(tmp_path), "attached", mode, texts, required, chunks=chunks)
    answer = chr(10).join(chunks[2])
    assert "from an earlier message, not attached whole: big" + BS + ".txt (too large for the context)" in answer
    assert "required evidence: stopped" not in answer
