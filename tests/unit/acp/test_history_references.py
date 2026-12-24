"""#555: a reference only an earlier turn of the same session made never stops a later turn.

The shape (design note): main's call first; on a stop, the earlier references that cannot be attached are dropped (did not resolve,
or too large alone by main's own test) and the call is made again; on a further stop, the prompt's own references alone; and, if
those fit only without the line, once more at the full cap. Three invariants: I1 a turn that succeeds on main is main's turn
(test_history_references_golden), I2 no history-only reference yields a stop, I3 no file name reaches the model or the person
beyond what main shows (names go to /why only). Turn tests go through `session/prompt` behind the real adapter and runner, both
modes, both history shapes: engine-absent (decoded records) and attached (the exact selection text)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from optimus.acp.dispatcher import JsonRpcDispatcher
from optimus.acp.spec import AcpDuplexAdapter, AcpSpecSession, InMemoryAcpSpecSessionStore, history_notice_text
from optimus.agent import runner as runner_module
from optimus.agent.workspace_context import DEFAULT_WORKSPACE_CONTEXT_MAX_BYTES, assemble_workspace_context_for_prompt
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_context_engine_admission import SummarizerCall, make_attachment
from tests.unit.acp.test_dispatcher import FakeAgentRunner
from tests.unit.acp.test_spec_protocol import _recording_outbound, _rpc
from tests.unit.agent.test_directive_path_characters import _RealRunner, _SamePlan

NL = chr(10)
BS = chr(92)  # a backslash
MAX = DEFAULT_WORKSPACE_CONTEXT_MAX_BYTES
STOPS = {"AMBIGUOUS_WORKSPACE_REFERENCE", "WORKSPACE_REFERENCE_NOT_READABLE", "REQUIRED_WORKSPACE_FILE_TOO_LARGE"}
MODES = ["chat", "agent"]
SHAPES = ["absent", "attached"]
FIRST = {  # turn 1's prompt and the stop it gives on its own
    "ambiguous": ("Explain a.py", "AMBIGUOUS_WORKSPACE_REFERENCE"),
    "not_readable": ("Explain latin1.txt", "WORKSPACE_REFERENCE_NOT_READABLE"),
    "too_large": ("Explain big.txt", "REQUIRED_WORKSPACE_FILE_TOO_LARGE"),
}
NOTE = "named in earlier messages"  # the person's sentence; the model is told nothing new (orchestrator ruling)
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
        "big.txt": b"BIG_START\n" + b"x" * (MAX + 1) + b"\n",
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
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(_RealRunner(gateway)),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
        context_attachment=attachment,
    )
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
    receives each turn's message chunks, as the person sees them. Returns (run stop, model input, required paths) per turn."""
    adapter, outbound, gateway, session_id = await _session(tmp_path, shape, mode)
    out = []
    for number, text in enumerate(texts, start=2):
        if between and between.get(number - 2):
            between[number - 2]()
        required.append([])
        before = len(gateway.calls)
        seen = len(outbound.notifications)
        if (tmp_path / "out.py").exists():
            (tmp_path / "out.py").write_bytes(b"before\n")  # so the assertion below sees this turn's own WRITE
        prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}
        task = asyncio.create_task(_rpc(adapter, {"jsonrpc": "2.0", "id": number, "method": "session/prompt", "params": prompt}))
        permission = asyncio.create_task(outbound.wait_for_request("session/request_permission"))
        await asyncio.wait({task, permission}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        approved = permission.done()
        if approved:  # Agent asks before its WRITE; approved, so the turn completes and is kept in the history
            outbound.respond(permission.result()["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})
            outbound.requests.clear()  # the next turn waits for its own request
        else:
            permission.cancel()
        response = await asyncio.wait_for(task, timeout=10)
        if approved:
            assert (tmp_path / "out.py").read_text(encoding="utf-8").strip() == "x"  # the approval took effect: the turn committed
        if chunks is not None:
            chunks.append(_chunks(outbound.notifications[seen:]))
        out.append(
            (
                response["result"].get("_meta", {}).get("runStopReason"),
                gateway.calls[before] if len(gateway.calls) > before else "",
                list(required[-1]),
            )
        )
    return out


def _write(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _omitted(result) -> list[tuple[str, str]]:
    return [(item.reference, item.reason) for item in result.history_omissions]


# --- the behaviour table (design note section 2): the desired column, every cell -----------------------------------------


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


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(FIRST))
async def test_row2_a_later_turn_that_names_no_file_is_not_stopped_by_history(tmp_path, kind, mode, shape, required):
    text, _stop = FIRST[kind]
    [_, (got, sent, paths)] = await _turns(
        _workspace(tmp_path), shape, mode, [text, "What is a good name for a counter variable?"], required
    )
    assert got is None and not HISTORY_ONLY & set(paths)
    assert NOTE not in sent  # the model is told nothing new
    if mode == "agent" and kind == "too_large":  # only this turn 1 plans (ranged reads) and writes; the others stop
        assert "out.py" in paths  # N1: the file turn 1's plan wrote is still attached, beside the dropped one


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("kind", sorted(FIRST))
async def test_row3_a_later_turn_naming_another_file_gets_that_file(tmp_path, kind, mode, shape, required):
    text, _stop = FIRST[kind]
    [_, (got, sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, [text, "Explain b.py"], required)
    assert got is None and paths[:1] == ["b.py"] and not HISTORY_ONLY & set(paths) and NOTE not in sent
    if mode == "agent" and kind == "too_large":
        assert "out.py" in paths  # N1


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_row4_the_exact_path_retry_settles_and_attaches_only_the_chosen_file(tmp_path, mode, shape, required):
    [(first, _, _), (got, sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, ["Explain a.py", "Explain one/a.py"], required)
    assert first == "AMBIGUOUS_WORKSPACE_REFERENCE" and got is None
    assert "two/a.py" not in paths and paths[:1] == ["one/a.py"] and NOTE not in sent  # settled by the prompt: nothing left out


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("change", ["not_readable", "too_large"])
async def test_row5_a_completed_turns_file_that_later_breaks_never_stops_the_follow_up(tmp_path, change, mode, shape, required):
    root = _workspace(tmp_path)

    def breaks() -> None:
        data = b"caf" + bytes([0xE9]) + NL.encode() if change == "not_readable" else b"y" * (MAX + 1)
        (root / "c.py").write_bytes(data)

    [(first, _, first_paths), (got, sent, paths)] = await _turns(
        root, shape, mode, ["Explain c.py", "Now explain the second function."], required, between={1: breaks}
    )
    assert first not in STOPS and "c.py" in first_paths
    assert got is None and "c.py" not in paths and NOTE not in sent
    if mode == "agent":
        assert "out.py" in paths  # N1


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_row6_a_follow_up_naming_no_file_still_gets_the_earlier_turns_file(tmp_path, mode, shape, required):
    [_, (got, sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, ["Explain c.py", "Now fix the second function."], required)
    assert got is None and "c.py" in paths and "C_SECOND" in sent and NOTE not in sent


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_f4_a_newline_in_history_never_reads_as_a_path_separator(tmp_path, mode, shape, required):
    root = _workspace(tmp_path)
    (root / "docs").mkdir()
    (root / "docs" / "nnotes.py").write_bytes(b"SPURIOUS" + NL.encode())
    [_, (got, _sent, paths)] = await _turns(
        root, shape, mode, ["Compare docs" + NL + "notes.py please", "What is a good name for a counter?"], required
    )
    assert got is None and "docs/nnotes.py" not in paths


# --- N1: one oversized file named once never costs the rest of the thread its follow-ups ---------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_a_thread_that_named_a_too_large_file_long_ago_still_attaches_later_turns_files(tmp_path, mode, shape, required):
    texts = ["Explain big.txt", "Explain c.py", "What is a good name for a counter?", "Now fix the second function."]
    out = await _turns(_workspace(tmp_path), shape, mode, texts, required)
    stop, sent, paths = out[-1]
    assert stop is None and "c.py" in paths and "C_SECOND" in sent and "big.txt" not in paths


def _limit_workspace(root: Path, cap: int, extra: int) -> Path:
    header = len("--- big.txt ---\n")
    return _write(root, {"big.txt": b"#" * (cap - header + extra), "small.py": b"S" + NL.encode()})


def test_a_history_file_exactly_at_the_single_file_limit_is_not_too_large_alone(tmp_path):
    """Main's own test: a block of exactly the cap fits alone. So it is not dropped in step 3; beside small.py it overflows, and
    step 4 prepares the prompt alone."""
    root = _limit_workspace(tmp_path, 2_000, 0)
    result = assemble_workspace_context_for_prompt(
        root, task=f"Explain big.txt and small.py{NL}What now?", prompt="What now?", max_total_bytes=2_000
    )
    assert result.blocking_stop_reason is None and result.prioritized_paths == ()
    assert _omitted(result) == [("big.txt", "not_attached"), ("small.py", "not_attached")]


def test_a_history_file_one_byte_over_the_single_file_limit_is_dropped_alone(tmp_path):
    root = _limit_workspace(tmp_path, 2_000, 1)
    result = assemble_workspace_context_for_prompt(
        root, task=f"Explain big.txt and small.py{NL}What now?", prompt="What now?", max_total_bytes=2_000
    )
    assert result.blocking_stop_reason is None and result.prioritized_paths == ("small.py",)
    assert _omitted(result) == [("big.txt", "too_large")]


# --- N3: a prompt's own files that fit only without the line are a fresh thread's request ---------------------------------


# --- I2: no reference only history makes yields a workspace-evidence stop (ambiguous, not readable, too large). A request-capacity
# stop at the exact boundary can still involve a kept earlier file, as on main; that is a recorded limit, not tested here. ----------

BAD = ["a.py", "latin1.txt", "big.txt", ".env", "pkg", "nope.py"]  # ambiguous, not readable, too large, secret, a folder, not found
GOOD = ["b.py", "c.py", "one/a.py"]
GENERATED = settings(
    derandomize=True, database=None, max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)


@GENERATED
@given(
    history=st.lists(st.sampled_from([*BAD, *GOOD]), min_size=1, max_size=6),
    prompt=st.sampled_from(["What now?", "Explain b.py", "Explain c.py and b.py"]),
)
def test_i2_and_i3_no_history_only_reference_yields_a_workspace_evidence_stop_or_adds_to_the_workspace_section(tmp_path, history, prompt):
    root = tmp_path / "i2"
    if not root.exists():
        _workspace(root)
        _write(root, {".env": b"X=1" + NL.encode(), "pkg/inner.py": b"I" + NL.encode()})
    earlier = NL.join(f"Explain {name}" for name in history)
    result = assemble_workspace_context_for_prompt(root, task=f"{earlier}{NL}{prompt}", prompt=prompt)
    assert result.blocking_stop_reason is None, (history, prompt, result.blocking_message)
    assert "two/a.py" not in result.prioritized_paths  # an ambiguous name's candidates never attach on their own
    if result.history_omissions:  # I3: the request is a fresh thread's for this prompt and the files kept, and nothing more
        own = assemble_workspace_context_for_prompt(root, task=prompt).prioritized_paths
        kept = [path for path in result.prioritized_paths if path not in own]
        fresh = assemble_workspace_context_for_prompt(root, task=NL.join([prompt, *(f"Explain {path}" for path in kept)]))
        assert result.text == fresh.text and result.prioritized_paths == fresh.prioritized_paths


# --- I3: no file name reaches the model or the person beyond what main shows -----------------------------------------------

SENTINEL = "Sentinel7Q4x"


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_i3_a_left_out_files_path_never_reaches_the_model_or_the_person(tmp_path, mode, shape, required):
    """An ambiguous name's candidate sits under a folder only the listing knows. Its path may reach the model only as main itself
    sends it for this prompt in a fresh thread (a filler block); the person's sentence never shows it."""
    root = _write(tmp_path, {f"{SENTINEL}/x.py": b"X1" + NL.encode(), "other/x.py": b"X2" + NL.encode(), "b.py": b"B" + NL.encode()})
    chunks: list[list[str]] = []
    [(first, _, _), (got, sent, _)] = await _turns(root, shape, mode, ["Explain x.py", "Explain b.py"], required, chunks=chunks)
    assert first == "AMBIGUOUS_WORKSPACE_REFERENCE" and got is None
    told = [chunk for chunk in chunks[1] if NOTE in chunk]
    assert told and not any(SENTINEL in chunk for chunk in told)
    fresh = assemble_workspace_context_for_prompt(root, task="Explain b.py")
    filler = f"--- {SENTINEL}/x.py ---"
    assert filler in fresh.text  # main's own request for this prompt shows the file as filler
    workspace_section = sent.split("--- b.py ---", 1)[1]
    assert workspace_section.count(SENTINEL) == workspace_section.count(filler) and NOTE not in sent


# --- the person's sentence: once per session, after a confirmed flush; true wherever it is shown --------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_the_person_is_told_once_per_session_and_the_model_never(tmp_path, mode, shape, required):
    chunks: list[list[str]] = []
    texts = ["Explain big.txt", "What is a good name for a counter?", "And for a total?"]
    out = await _turns(_workspace(tmp_path), shape, mode, texts, required, chunks=chunks)
    told = [[chunk for chunk in turn if NOTE in chunk] for turn in chunks]
    assert told[0] == [] and told[2] == [] and len(told[1]) == 1
    assert (
        "1 file named in earlier messages may be missing from this message's context. Name one again to make sure it is included."
        in told[1][0]
    )
    assert ("`/why` shows which." in told[1][0]) is (shape == "attached")  # an engine-absent turn records nothing for /why
    assert all(NOTE not in sent for _stop, sent, _paths in out[1:])  # the model is never told


class _Outbound:
    def __init__(self, fail: bool) -> None:
        self.fail, self.sent = fail, []

    async def notify(self, method, payload, *, require_flushed=False):
        assert require_flushed, "the flag is set only after a confirmed flush"
        if self.fail:
            raise OSError("not flushed")
        self.sent.append(json.dumps(payload))


async def _emit(session, *, fail=False) -> list[str]:
    from optimus.agent.models import AgentRunResult, AgentRunStatus

    adapter = SimpleNamespace(_outbound=_Outbound(fail))
    turn = SimpleNamespace(session_id="s", attached=object(), turn_control=SimpleNamespace(transport_abandoned=lambda: False))
    result = AgentRunResult.model_construct(status=AgentRunStatus.COMPLETED, history_dropped=2)
    await AcpDuplexAdapter._emit_history_notice(adapter, session, turn, result)  # type: ignore[arg-type]
    return adapter._outbound.sent


async def test_the_flag_is_set_only_after_a_confirmed_flush_and_a_fresh_session_tells_again():
    session = SimpleNamespace(history_told=False)
    assert await _emit(session, fail=True) == [] and session.history_told is False
    [told] = await _emit(session)
    assert history_notice_text(2, why=True) in told and session.history_told is True
    assert await _emit(session) == []
    assert len(await _emit(SimpleNamespace(history_told=False))) == 1
    assert AcpSpecSession.__dataclass_fields__["history_told"].default is False


@pytest.mark.parametrize("shape", SHAPES)
async def test_naming_the_file_again_makes_it_required_again(tmp_path, shape, required):
    texts = ["Explain big.txt", "What is a good name for a counter?", "Explain big.txt again"]
    [_, (second, _, _), (third, _, _)] = await _turns(_workspace(tmp_path), shape, "chat", texts, required)
    assert second is None and third == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


@pytest.mark.parametrize("shape", SHAPES)
async def test_the_current_prompts_failure_is_reported_never_masked_by_a_history_ambiguity(tmp_path, shape, required):
    [_, (got, _, _)] = await _turns(_workspace(tmp_path), shape, "chat", ["Explain a.py", "Explain big.txt"], required)
    assert got == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


@pytest.mark.parametrize("mode", MODES)
async def test_why_names_what_an_earlier_message_named_and_the_turn_left_out(tmp_path, mode, required):
    root = _workspace(tmp_path)
    _write(root, {".env": b"X=1" + NL.encode()})
    chunks: list[list[str]] = []
    await _turns(
        root, "attached", mode, ["Explain big.txt and .env", "What is a good name for a counter?", "/why"], required, chunks=chunks
    )
    answer = NL.join(chunks[2])
    assert f"- from an earlier message, no longer required: big{BS}.txt (too large for the context)" in answer
    assert ".env" not in answer and "no longer required: (a file not disclosed now)" in answer  # /why's own admission
    assert "required evidence: stopped" not in answer


# --- memory lineage, and the run's public RPC ------------------------------------------------------------------------------


def test_the_public_agent_run_refuses_a_workspace_selection_and_never_returns_the_count(tmp_path):
    runner = FakeAgentRunner()
    dispatcher = JsonRpcDispatcher(agent_runner=checked_agent_runner(runner), workspace_root=tmp_path)
    params = {"run_id": "run-1", "task": "Explain code", "execution_mode": "plan", "workspace_root": str(tmp_path)}
    refused = dispatcher.dispatch(
        {
            "jsonrpc": "2.0",
            "id": "1",
            "method": "optimus.agent.run",
            "params": {**params, "workspace_selection": {"prompt": "p", "text": "t"}},
        }
    )
    assert refused["error"]["message"] == "invalid request" and runner.requests == []
    ran = dispatcher.dispatch({"jsonrpc": "2.0", "id": "2", "method": "optimus.agent.run", "params": params})
    assert "history_dropped" not in ran["result"]


# --- Codex shape round 1 --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("mode", MODES)
async def test_the_engine_absent_selection_keeps_mains_required_order(tmp_path, mode, shape, required):
    """F1 (I1): the earlier turns' files, then the prompt's, as main's envelope gives them."""
    [_, (got, _sent, paths)] = await _turns(_workspace(tmp_path), shape, mode, ["Explain c.py", "Explain b.py and c.py"], required)
    named = [path for path in paths if path in ("b.py", "c.py")]
    assert got is None and named == (["c.py", "b.py"] if shape == "absent" else ["b.py", "c.py"])


def test_the_public_agent_run_never_returns_a_nonzero_count(tmp_path, monkeypatch):
    runner = FakeAgentRunner()
    real = runner.run
    monkeypatch.setattr(runner, "run", lambda request: real(request).model_copy(update={"history_dropped": 2}))
    dispatcher = JsonRpcDispatcher(agent_runner=checked_agent_runner(runner), workspace_root=tmp_path)
    params = {"run_id": "run-1", "task": "Explain code", "execution_mode": "plan", "workspace_root": str(tmp_path)}
    ran = dispatcher.dispatch({"jsonrpc": "2.0", "id": "2", "method": "optimus.agent.run", "params": params})
    assert "result" in ran and "history_dropped" not in ran["result"]
