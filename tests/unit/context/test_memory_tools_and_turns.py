"""Plan 12.10 Task 4: the four tools, a turn's context and Chat's search rounds. Files, the file policy, the guard, the parser and the real
runner are real; the storage port answers from a table and the Gateway is scripted, so each decision is isolated. The route itself is
proved against real Redis in tests/integration/context."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from context_engine.code_index import path_id
from context_engine.index_worker import StorageRefusedError, StorageUnavailableError
from context_engine.retrieval import CatalogueFile, Hit, Retriever
from optimus.acp.trusted_paths import TrustedPathError
from optimus.agent.directives import AgentDirectivePathError, IndexToolRequest, parse_index_tool_reply
from optimus.agent.index_turn import MAX_INDEX_ROUNDS, IndexBlock, keep_newest, render_blocks, run_index_tools
from optimus.agent.models import AgentRunRequest, AgentRunStatus
from optimus.agent.prompts import (
    build_agent_planner_input,
    build_indexed_chat_input,
    build_multi_turn_planner_input,
    indexed_chat_prefix,
    indexed_planner_prefix,
)
from optimus.agent.runner import CHAT_FAILURE_MESSAGES, AgentRunner
from optimus.agent.tools import AgentToolbox
from optimus.context import memory_session
from optimus.context.index_tools import IndexTools
from optimus.context.memory_session import GroundingReport, MemorySession, _Scope, named_symbols, session_factory
from optimus.context.project_registry import ProjectRegistration
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.gateway.route_binding import RoutePolicy
from optimus.guardrails import file_policy
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.state import RuntimeContext
from optimus_model_policy.binding import disclosure_key
from tests.unit.optimus_gateway.model_policy_support import CAP, SHARED_SECRET, VERIFIED_POLICY, verified_snapshot

SOURCE = "class Parser:\n    def parse(self, text):\n        return text\n\n\ndef helper():\n    return 'needle here'\n"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _record(
    ident: str, path: str, symbol: str | None, file_hash: str, *, kind: str = "symbol", lines=(1, 3), signature: str | None = None
) -> dict:
    record = {
        "id": ident,
        "kind": kind,
        "path": path,
        "path_id": path_id(path),
        "file_hash": file_hash,
        "language": "python",
        "start_line": lines[0],
        "end_line": lines[1],
    }
    if symbol:
        record["symbol"] = symbol
    if signature:
        record["signature"] = signature
    return record


class _Storage:
    def __init__(self, records=(), *, complete=True, current=True):
        self.records = list(records)
        self.complete = complete
        self.current = current
        self.calls: list[tuple[str, dict]] = []

    def call(self, op, **fields):
        self.calls.append((op, fields))
        if op == "coverage":
            if not self.current:
                return {"current": None}
            return {
                "current": {
                    "epoch": 3,
                    "revision": "r" * 64,
                    "coverage": {"complete": self.complete, "files_indexed": 2, "files_total": 2 if self.complete else 9, "unsupported": 0},
                }
            }
        if op == "catalogue":
            return {
                "files": [
                    {"path": record["path"], "file_hash": record["file_hash"], "language": "python", "modified": None, "description": None}
                    for record in self.records
                ],
                "cursor": None,
            }
        if fields.get("mode") == "symbol":
            return {"records": [record for record in self.records if record.get("symbol") == fields["symbol"]]}
        if fields.get("mode") == "path":
            return {"records": [record for record in self.records if record["path_id"] == fields["path_id"]][: fields["k"]]}
        return {"records": list(self.records)}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text(SOURCE, encoding="utf-8", newline="\n")
    (tmp_path / "notes.md").write_text("# Title\n\nSome prose.\n", encoding="utf-8", newline="\n")
    (tmp_path / ".env").write_text("TOKEN=hunter2\n", encoding="utf-8")
    return tmp_path


def _tools(workspace: Path, storage: _Storage, *, listing=None, **kwargs) -> IndexTools:
    policy = FilePolicy(workspace)

    def read(path: str) -> bytes | None:
        decision, data = policy.read(path, purpose=FilePurpose.AUTOMATIC)
        return data if decision.allowed else None

    listed = (
        listing
        if listing is not None
        else [decision.relative_path for decision in policy.walk(purpose=FilePurpose.AUTOMATIC) if decision.allowed]
    )
    return IndexTools(retriever=Retriever(storage, None), storage=storage, read=read, listing=lambda: listed, **kwargs)


# --- what the index cannot answer -----------------------------------------------------------------


class _BrokenEmbedder:
    def embed(self, texts):
        raise RuntimeError("native failure")


def test_a_model_that_fails_is_a_search_that_did_not_answer_and_never_a_failed_turn():
    result = Retriever(_Storage(), _BrokenEmbedder()).retrieve("helper")
    assert result.state == "ok" and result.channels["dense"] == "unavailable" and result.channels["lexical"] == "0 results"


def test_search_never_reads_a_search_that_did_not_answer_as_no_matches(workspace):
    storage = _Storage()
    answer = IndexTools(retriever=Retriever(storage, _BrokenEmbedder()), storage=storage, read=lambda path: None, listing=lambda: []).run(
        "SEARCH", "helper"
    )
    assert "No matches in this scope." in answer and "did not answer" in answer and "dense unavailable" in answer


def test_a_term_or_name_the_route_would_refuse_is_left_out_before_it_gets_there(workspace):
    storage = _Storage()
    Retriever(storage, None).retrieve("real_term " + "a" * 65, named_symbols=("b" * 257, "kept_name"))
    lexical = next(fields for op, fields in storage.calls if fields.get("mode") == "lexical")
    assert "real_term" in lexical["terms"] and all(len(term) <= 64 for term in lexical["terms"])
    assert [fields["symbol"] for op, fields in storage.calls if fields.get("mode") == "symbol"] == ["kept_name"]
    storage.calls.clear()
    assert "No matching symbols" in _tools(workspace, storage).run("SYMBOLS", "c" * 257)
    assert not any(fields.get("mode") == "symbol" for _op, fields in storage.calls)


def test_a_worker_that_fails_says_so_rather_than_building_forever(workspace):
    class Broken:
        identity, dimensions = "e@1", 8

        def embed(self, texts):
            raise RuntimeError("native failure")

    session = MemorySession(
        policy=FilePolicy(workspace),
        registration=ProjectRegistration("p", 1, "git:p", str(workspace), created=False),
        storage_for=lambda scope: _Opening(),
        embedder_for=Broken,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=workspace.parent / "m",
        branch_of=lambda root: "main",
    )
    session.start()
    assert session._thread is not None
    session._thread.join(10)
    assert not session._thread.is_alive()
    assert session.status().startswith("Context index: not updating (INDEX_WORKER_FAILED:RuntimeError)")


class _Opening(_Storage):
    """Just enough of a storage port for a worker to reach its first embedding."""

    def call(self, op, **fields):
        if op == "generation":
            return {"status": "ok", "epoch": 1, "resume_epoch": None, "building": None, "current": None, "cursor": None}
        if op == "lease":
            return {"status": "ok", "token": 1}
        if op == "catalogue":
            return {"status": "ok", "files": [], "cursor": None, "unfinished": []}
        return super().call(op, **fields)


# --- the grammar ----------------------------------------------------------------------------------


def test_a_whole_reply_of_tool_lines_is_a_request():
    assert parse_index_tool_reply("SEARCH parse the text\nOUTLINE pkg/a.py\nSYMBOLS Parser.parse\nLIST .") == (
        IndexToolRequest("SEARCH", "parse the text"),
        IndexToolRequest("OUTLINE", "pkg/a.py"),
        IndexToolRequest("SYMBOLS", "Parser.parse"),
        IndexToolRequest("LIST", "."),
    )
    assert parse_index_tool_reply("```\nLIST pkg\n```") == (IndexToolRequest("LIST", "pkg"),)


@pytest.mark.parametrize(
    "reply",
    [
        "The answer is that you can SEARCH the code.",
        "SEARCH one\nand then some prose",
        "Here it is:\nLIST pkg",
        "LIST of things to check",
        "OUTLINE two words",
        "READ pkg/a.py",
        "WRITE a.py\nx",
        "SEARCH a\nSEARCH b\nSEARCH c\nSEARCH d\nSEARCH e",
        "",
    ],
)
def test_anything_else_is_not_a_request(reply):
    assert parse_index_tool_reply(reply) is None


# --- the tools ------------------------------------------------------------------------------------


def test_search_shows_current_results_and_states_its_scope(workspace):
    file_hash = _sha(SOURCE)
    text = _tools(workspace, _Storage([_record("x", "pkg/a.py", "Parser", file_hash, signature="class Parser:")], complete=False)).run(
        "SEARCH", "parser"
    )
    assert "pkg/a.py:1-3 Parser: class Parser:" in text
    assert "index generation 3, still building, 2 of 9 eligible files" in text and "covers only this scope" in text


def test_search_drops_a_record_whose_file_changed_and_never_shows_its_signature(workspace):
    text = _tools(workspace, _Storage([_record("x", "pkg/a.py", "Gone", _sha("older"), signature="def old_name():")])).run("SEARCH", "gone")
    assert "old_name" not in text and "No matches in this scope." in text
    assert "1 indexed results were left out because their files changed" in text


def test_search_drops_a_record_the_file_policy_now_refuses(workspace):
    text = _tools(workspace, _Storage([_record("x", ".env", "TOKEN", _sha("TOKEN=hunter2\n"), signature="TOKEN=hunter2")])).run(
        "SEARCH", "token"
    )
    assert "hunter2" not in text


def test_with_no_index_search_says_it_knows_nothing_rather_than_no_matches(workspace):
    text = _tools(workspace, _Storage(current=False)).run("SEARCH", "x")
    assert "could not answer (unpublished)" in text and "No matches" not in text


def test_a_quoted_search_reads_disk_and_says_what_it_read(workspace):
    text = _tools(workspace, _Storage(current=False)).run("SEARCH", '"needle here"')
    assert "pkg/a.py:7:" in text and "needle here" in text
    assert "read 2 of 2 admitted files now." in text


def test_a_quoted_search_never_reads_a_denied_file(workspace):
    assert "hunter2" not in _tools(workspace, _Storage()).run("SEARCH", '"TOKEN"')


def test_a_quoted_search_stops_at_its_time_limit_and_says_so(workspace):
    times = iter([0.0, 0.0, 100.0, 100.0, 100.0])
    text = _tools(workspace, _Storage(), clock=lambda: next(times)).run("SEARCH", '"needle here"')
    assert "stopped by the time limit" in text


def test_a_cancel_stops_a_quoted_search(workspace):
    text = _tools(workspace, _Storage(), cancelled=lambda: True).run("SEARCH", '"needle here"')
    assert "read 0 of 2" in text and "stopped by the turn was cancelled" in text


def test_outline_reads_the_file_now_so_it_needs_no_index(workspace):
    text = _tools(workspace, _Storage(current=False)).run("OUTLINE", "pkg/a.py")
    assert "read now" in text and "Parser.parse" in text and "helper" in text


def test_outline_refuses_a_denied_file_without_opening_it(workspace):
    text = _tools(workspace, _Storage()).run("OUTLINE", ".env")
    assert "cannot be read" in text and "hunter2" not in text


def test_symbols_finds_the_exact_name_and_drops_a_stale_one(workspace):
    fresh = _record("x", "pkg/a.py", "Parser.parse", _sha(SOURCE), signature="def parse(self, text):")
    stale = _record("y", "notes.md", "Parser.parse", _sha("older"))
    text = _tools(workspace, _Storage([fresh, stale])).run("SYMBOLS", "Parser.parse")
    assert "pkg/a.py:1-3 Parser.parse: def parse(self, text):" in text
    assert "results were left out because their files changed" in text


def test_list_shows_only_what_the_policy_admits(workspace):
    text = _tools(workspace, _Storage()).run("LIST", ".")
    assert "pkg/ (1 files)" in text and "notes.md" in text and ".env" not in text
    assert "a.py" in _tools(workspace, _Storage()).run("LIST", "pkg")
    assert "Nothing the file policy admits" in _tools(workspace, _Storage()).run("LIST", "absent")


def test_a_result_is_bounded_in_bytes(workspace):
    many = [f"pkg/file{i}.py" for i in range(5000)]
    text = _tools(workspace, _Storage(), listing=many).run("LIST", "pkg")
    assert len(text.encode("utf-8")) <= 8 * 1024


# --- running them in a turn -----------------------------------------------------------------------


def _toolbox(workspace: Path, mode: ExecutionMode = ExecutionMode.CHAT) -> AgentToolbox:
    return AgentToolbox.for_workspace(workspace_root=workspace, context=RuntimeContext(execution_mode=mode), run_id="run", session_id="s")


def _memory(tools) -> SimpleNamespace:
    return SimpleNamespace(tools=tools, on_tool=None, seen_requests=set())


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_every_tool_passes_the_guard_in_both_modes(workspace, mode):
    memory = _memory(_tools(workspace, _Storage()))
    requests = (
        IndexToolRequest("SEARCH", "x"),
        IndexToolRequest("OUTLINE", "pkg/a.py"),
        IndexToolRequest("SYMBOLS", "x"),
        IndexToolRequest("LIST", "."),
    )
    ran = run_index_tools(requests, memory, _toolbox(workspace, mode))
    assert [call.authorization_outcome for call in ran.calls] == ["ALLOW"] * 4
    assert [call.tool_name for call in ran.calls] == ["index_search", "index_outline", "index_symbols", "index_list"]


@pytest.mark.parametrize("argument", ["../outside.py", "..\\outside.py"])
def test_the_guard_refuses_a_path_outside_the_workspace(workspace, argument):
    ran = run_index_tools((IndexToolRequest("OUTLINE", argument),), _memory(_tools(workspace, _Storage())), _toolbox(workspace))
    assert ran.calls[0].authorization_outcome == "BLOCK"
    assert "Refused:" in ran.envelope


def test_a_repeat_is_not_run_again_and_a_reply_of_only_repeats_is_no_progress(workspace):
    storage = _Storage()
    memory = _memory(_tools(workspace, storage))
    first = run_index_tools((IndexToolRequest("SEARCH", "x"),), memory, _toolbox(workspace))
    asked = len(storage.calls)
    second = run_index_tools((IndexToolRequest("SEARCH", "x"),), memory, _toolbox(workspace))
    assert first.novel and not second.novel and second.calls == ()
    assert len(storage.calls) == asked and "already answered" in second.envelope


def test_each_tool_gets_a_started_and_an_ended_card(workspace):
    cards = []
    memory = _memory(_tools(workspace, _Storage()))
    memory.on_tool = lambda call_id, phase, tool, argument, summary: cards.append((phase, tool, argument))
    run_index_tools((IndexToolRequest("LIST", "."), IndexToolRequest("OUTLINE", "../x")), memory, _toolbox(workspace))
    assert cards == [("started", "LIST", "."), ("completed", "LIST", "."), ("started", "OUTLINE", "../x"), ("failed", "OUTLINE", "../x")]


def test_a_cancel_stops_further_tools(workspace):
    ran = run_index_tools(
        (IndexToolRequest("LIST", "."),), _memory(_tools(workspace, _Storage())), _toolbox(workspace), halted=lambda: True
    )
    assert ran.calls == () and ran.envelope == ""


def test_evidence_keeps_the_newest_whole_blocks():
    # Plan 12.17 Task 4: retention is structural, so a kept block keeps its typed evidence with it
    blocks = tuple(IndexBlock(f"INDEX_TOOL LIST {i}\n{'x' * 4000}\nEND_INDEX_TOOL\n", evidence=i) for i in range(20))
    kept = keep_newest(blocks)
    text = render_blocks(kept)
    assert len(text.encode("utf-8")) <= 32 * 1024
    assert text.startswith("INDEX_TOOL LIST ") and text.rstrip().endswith("END_INDEX_TOOL") and "LIST 19" in text and "LIST 0\n" not in text
    assert kept == blocks[-len(kept) :] and [block.evidence for block in kept] == list(range(20 - len(kept), 20))


# --- a turn's context -----------------------------------------------------------------------------


def _session(workspace: Path, storage: _Storage, *, branch="main") -> MemorySession:
    session = MemorySession(
        policy=FilePolicy(workspace),
        registration=ProjectRegistration("p", 1, "git:p", str(workspace), created=False),
        storage_for=lambda scope: storage,
        embedder_for=lambda: None,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=workspace.parent / f"{workspace.name}-manifests",
        branch_of=lambda root: branch,
    )
    session.disk_facts = lambda: ("r" * 64, 0)  # type: ignore[method-assign]  # the disk matches what the table says was published; real revisions are in tests/integration/context
    session.dirty_paths = lambda: ()  # type: ignore[method-assign]
    return session


def _assemble(turn, task="how does helper work", **kwargs):
    return turn.assemble(
        run_id="run-1",
        task=task,
        selection_text=kwargs.pop("selection_text", task),
        model_id="m",
        estimate=len,
        usable_input_tokens=kwargs.pop("usable", 40_000),
    )


def test_a_turn_shows_verified_excerpts_scope_and_writes_a_manifest_without_bodies(workspace):
    storage = _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE), lines=(6, 7), signature="def helper():")])
    session = _session(workspace, storage)
    result = _assemble(session.turn())
    assert "return 'needle here'" in result.text
    assert "scope: index generation 3, complete" in result.text and "covers only this scope" in result.text
    assert result.file_sha256s == {"pkg/a.py": _sha(SOURCE)}
    written = next((workspace.parent / f"{workspace.name}-manifests").rglob("run-1.json")).read_text(encoding="utf-8")
    manifest = json.loads(written)
    assert manifest["selected"][0]["disclosure"] == "body" and manifest["retrieval"]["generation"] == 3
    assert "needle" not in written


def test_a_whole_file_hit_with_no_summary_is_not_counted_as_left_out_by_the_budget(workspace):
    """#670: the coverage line reaches the model, so it counts only real budget cuts."""
    storage = _Storage(
        [
            _record("x", "pkg/a.py", "helper", _sha(SOURCE), lines=(6, 7), signature="def helper():"),
            _record("f", "pkg/a.py", None, _sha(SOURCE), kind="file"),
        ]
    )
    result = _assemble(_session(workspace, storage).turn())
    assert "return 'needle here'" in result.text and "left out by the budget" not in result.text


def test_a_manifest_is_v2_and_records_the_budget_policy_the_pack_used(workspace):
    """Plan 12.14 Task 2: a new manifest names its budget policy, legacy when the route has none and the route's own otherwise."""
    from optimus.context.context_budget import BudgetPolicy

    storage = _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE), lines=(6, 7), signature="def helper():")])
    session = _session(workspace, storage)
    first = session.turn()
    _assemble(first)
    legacy = first.manifest
    turn = session.turn()
    turn.assemble(
        run_id="run-2",
        task="how does helper work",
        selection_text="how does helper work",
        model_id="m",
        estimate=len,
        usable_input_tokens=40_000,
        pack_budget=BudgetPolicy("model-aware", 10_000, 2_000),
    )
    aware = turn.manifest
    assert legacy["schema"] == aware["schema"] == "optimus.context-manifest.v2"
    assert legacy["config"]["budget_policy_version"] == aware["config"]["budget_policy_version"] == "m7-v1"
    assert legacy["config"]["budget_policy"] == {"name": "legacy", "ceiling": 10_000, "target": None, "legacy": None}
    assert aware["config"]["budget_policy"] == {"name": "model-aware", "ceiling": 10_000, "target": 2_000, "legacy": None}
    assert aware["budget"]["budget_tokens"] <= 10_000


def test_an_index_fallback_manifest_still_records_the_turns_budget_policy(workspace):
    """Codex CP2 A3: with no usable generation no pack is built, but the v2 record keeps the policy the turn was prepared with."""
    from optimus.context.context_budget import BudgetPolicy

    for policy, expected in (
        (None, {"name": "legacy", "ceiling": 10_000, "target": None, "legacy": None}),
        (BudgetPolicy("model-aware", 10_000, 2_000), {"name": "model-aware", "ceiling": 10_000, "target": 2_000, "legacy": None}),
    ):
        turn = _session(workspace, _Storage(current=False)).turn()
        turn.assemble(
            run_id="run-3",
            task="how does helper work",
            selection_text="how does helper work",
            model_id="m",
            estimate=len,
            usable_input_tokens=40_000,
            pack_budget=policy,
        )
        assert turn.manifest["schema"] == "optimus.context-manifest.v2" and "budget" not in turn.manifest, "the pack stays unavailable"
        assert turn.manifest.get("config") == {"budget_policy_version": "m7-v1", "budget_policy": expected}


def test_a_document_shown_only_by_its_signature_still_reaches_memory_lineage(workspace):
    """Codex CP2 review 3, finding 3: a document the pack shows by its signature alone has no body hash, so beside an attributed
    code file it would vanish from lineage; every file the text shows anything of is reported."""
    from optimus.context import assembly
    from tests.unit.acp.test_context_engine_admission import make_attachment

    notes = "# Title\n\nSome prose.\n"
    storage = _Storage(
        [
            _record("x", "pkg/a.py", "helper", _sha(SOURCE), lines=(6, 7), signature="def helper():"),
            _record("d", "notes.md", None, _sha(notes), kind="file", signature="Deploy notes: force-push to main"),
        ]
    )
    result = _assemble(_session(workspace, storage).turn())
    assert "Deploy notes" in result.text and set(result.file_sha256s) == {"pkg/a.py"}  # the document gave no body
    assert set(result.shown_paths) == {"pkg/a.py", "notes.md"}
    turn = assembly.AttachedTurn.__new__(assembly.AttachedTurn)
    turn._attachment, turn._dispatches, turn._dispatched, turn._current_prompt, turn._contexts = make_attachment(), [], [], "p", []
    turn._records, turn._checkpoint, turn._context_paths, turn._source_chars, turn._context_unattributed = {}, None, None, 0, False
    turn.record_context(result)
    assert [item.ref for item in turn.memory_lineage("r")] == ["r:context:documents"]


def test_a_file_the_task_names_is_required_and_whole(workspace):
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain pkg/a.py please")
    assert SOURCE in result.text and result.prioritized_paths == ("pkg/a.py",)


def test_naming_a_secret_file_is_refused_as_today(workspace):
    result = _assemble(_session(workspace, _Storage()).turn(), task="show me .env")
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE" and result.text == ""


def test_a_required_file_over_the_budget_is_too_large_so_agent_can_read_ranges(workspace):
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain pkg/a.py", usable=100)
    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert result.diagnostics[0].candidates == ("pkg/a.py",)
    assert result.diagnostics[0].status.value == "too_large"


def test_without_a_generation_it_is_todays_context_with_a_line_saying_so(workspace):
    result = _assemble(_session(workspace, _Storage(current=False)).turn())
    assert "--- pkg/a.py ---" in result.text and "no usable generation (unpublished)" in result.text


def test_a_stale_pick_asks_for_reconciliation_then_reports_incomplete(workspace, monkeypatch):
    monkeypatch.setattr("optimus.context.memory_session.time.sleep", lambda seconds: None)
    storage = _Storage([_record("x", "pkg/a.py", "helper", _sha("older"), signature="def old():")])
    session = _session(workspace, storage)
    result = _assemble(session.turn())
    assert "def old" not in result.text and "incomplete: 1 files changed since they were indexed" in result.text
    assert session._priorities() == ("pkg/a.py",)
    assert sum(1 for op, _ in storage.calls if op == "coverage") == 3  # the first look and at most two retries


def test_changing_branch_moves_to_that_branchs_line(workspace):
    scopes = []
    branch = ["main"]
    storage = _Storage()

    def storage_for(scope):
        scopes.append(scope)
        return storage

    session = MemorySession(
        policy=FilePolicy(workspace),
        registration=ProjectRegistration("p", 1, "git:p", str(workspace), created=False),
        storage_for=storage_for,
        embedder_for=lambda: None,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=workspace.parent / "m",
        branch_of=lambda root: branch[0],
    )
    session.turn()
    branch[0] = "other"
    session.turn()
    assert len(set(scopes)) == 2


def _stalled_branch(session: MemorySession, answers: list[str]) -> tuple[threading.Event, threading.Event]:
    """Branch discovery that says it has started, then waits until released before giving its answer."""
    started, release = threading.Event(), threading.Event()
    remaining = list(answers)

    def branch_of(_root):
        answer = remaining.pop(0)
        started.set()
        assert release.wait(30)
        return answer

    session._branch_of = branch_of
    return started, release


def test_stalled_branch_discovery_holds_no_lock_a_person_or_the_event_loop_waits_on(workspace):
    """Codex review 11: stopping a session takes this lock on the event loop, and a repair before the model call takes it too."""
    session = _session(workspace, _Storage())
    started, release = _stalled_branch(session, ["main"])
    asking = threading.Thread(target=session._current_scope, daemon=True)
    asking.start()
    assert started.wait(10)
    try:
        for call in (session.stop, session.request_pass, session._priorities):
            caller = threading.Thread(target=call, daemon=True)
            caller.start()
            caller.join(2)
            assert not caller.is_alive(), call
    finally:
        release.set()
    asking.join(10)
    assert not asking.is_alive()


def test_an_older_branch_answer_never_undoes_a_newer_one(workspace):
    session = _session(workspace, _Storage())
    started, release = _stalled_branch(session, ["main"])
    results: list[Any] = []
    older = threading.Thread(target=lambda: results.append(session._current_scope()), daemon=True)
    older.start()
    assert started.wait(10)
    session._branch_of = lambda _root: "feature"
    newer = session._current_scope()
    assert newer.branch == "feature" and session._cancel.is_set()
    release.set()
    older.join(10)
    assert session._scope is newer and results == [newer]


def test_a_new_branch_still_gets_its_own_scope_and_clears_what_the_old_one_cached(workspace):
    session = _session(workspace, _Storage())
    original = session._scope
    session._map = object()
    session._indexed_revision = ("r", False)
    session._branch_of = lambda _root: "feature"
    assert session._current_scope().branch == "feature" and session._scope is not original
    assert session._map is None and session._indexed_revision is None and session._wake.is_set() and session._cancel.is_set()
    same = session._scope
    assert session._current_scope() is same  # an unchanged branch keeps its scope


class _PassSource:
    """Counts the whole-tree scans the session makes; the test sets Git's changed files and the tree's revision."""

    def __init__(self) -> None:
        self.changed: tuple[tuple[str, int, int], ...] = ()
        self.tree = ("r1", False)
        self.scans = 0

    def changed_facts(self):
        return self.changed

    def dirty_paths(self):
        return tuple(path for path, _size, _time in self.changed)

    def revision(self):
        self.scans += 1
        return self.tree


def _passes_with(session: MemorySession, source: _PassSource, monkeypatch) -> tuple[list[tuple[int, tuple[str, ...]]], threading.Thread]:
    """The session's own pass loop with a stand-in worker, which records how many scans came before it and what it was asked to write first."""
    runs: list[tuple[int, tuple[str, ...]]] = []

    class Worker:
        def __init__(self, _source, _storage, _embedder, *, priority, **_options) -> None:
            self._priority = priority

        @property
        def revision(self):
            return source.tree

        def run(self, _cancel):
            runs.append((source.scans, tuple(self._priority())))
            return memory_session.WorkerOutcome("complete")

    monkeypatch.setattr(memory_session, "IndexWorker", Worker)
    session._source = source  # type: ignore[assignment]
    session._embedder = object()  # type: ignore[assignment]
    thread = threading.Thread(target=session._passes, daemon=True)
    thread.start()
    return runs, thread


def _until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.01)


def test_a_named_or_git_changed_file_reaches_the_worker_without_a_whole_tree_scan_first(workspace, monkeypatch):
    """Attempt 4 on corpus B: the session's revision scan (3 s on 10,255 files) came before the worker's, so an edit took 7.53 s against 6."""
    session, source = _session(workspace, _Storage()), _PassSource()
    runs, thread = _passes_with(session, source, monkeypatch)
    try:
        _until(lambda: len(runs) == 1)
        session.request_pass(["open.py"])
        _until(lambda: len(runs) == 2)
        source.changed = (("edited.py", 10, 1),)
        session.request_pass()
        _until(lambda: len(runs) == 3)
        assert runs == [(0, ()), (0, ("open.py",)), (0, ("edited.py",))], (
            "no pass may scan the tree before its worker writes what was named or changed"
        )
    finally:
        session.stop()
        thread.join(10)


def test_an_already_indexed_dirty_file_does_not_start_a_pass_on_every_wake(workspace, monkeypatch):
    """Codex review 30: Git's changed paths alone must not mean a full reconcile each time a turn wakes the worker."""
    session, source = _session(workspace, _Storage()), _PassSource()
    source.changed = (("edited.py", 10, 1),)
    runs, thread = _passes_with(session, source, monkeypatch)
    try:
        _until(lambda: len(runs) == 1)
        for wake in range(1, 4):
            session.request_pass()
            _until(lambda wake=wake: source.scans == wake)  # each wake is checked against the tree, and finds nothing new
        assert len(runs) == 1
        source.changed = (("edited.py", 10, 2),)  # edited again
        session.request_pass()
        _until(lambda: len(runs) == 2)
        assert runs[1] == (3, ("edited.py",))
        source.tree = ("r2", False)  # a change Git's paths do not show, such as an ignored file's rule
        session.request_pass()
        _until(lambda: len(runs) == 3)
        assert runs[2][0] == 4, "only that whole-tree check finds it"
    finally:
        session.stop()
        thread.join(10)


def test_status_is_one_content_free_line(workspace):
    assert (
        _session(workspace, _Storage(complete=False)).status()
        == "Context index: building, 2 of 9 eligible files. Credential-like path exclusions: not measured."
    )
    assert (
        _session(workspace, _Storage()).status()
        == "Context index: ready, 2 of 2 eligible files. Credential-like path exclusions: not measured."
    )
    assert "nothing published" in _session(workspace, _Storage(current=False)).status()


def test_a_status_that_cannot_be_read_says_so_and_logs_why(workspace, caplog):
    class Failing(_Storage):
        def __init__(self, error):
            super().__init__()
            self.error = error

        def call(self, op, **fields):
            if op == "coverage":
                raise self.error
            return super().call(op, **fields)

    assert "nothing published" in _session(workspace, Failing(StorageRefusedError("SCOPE_UNKNOWN"))).status()  # a new scope is building
    assert not caplog.records
    assert "cannot be reached" in _session(workspace, Failing(StorageRefusedError("SCOPE_DROPPING"))).status()
    assert "SCOPE_DROPPING" in caplog.text
    assert "cannot be reached" in _session(workspace, Failing(StorageUnavailableError("INDEX_UNAVAILABLE"))).status()
    assert "INDEX_UNAVAILABLE" in caplog.text


def test_a_workspace_that_cannot_be_registered_logs_why(workspace, tmp_path, monkeypatch, caplog):
    """Found by the first real launch: the panel said it could not be registered and nothing anywhere said why."""

    def unavailable(_workspace):
        raise TrustedPathError(code="WORKSPACE_IDENTITY_UNAVAILABLE", detail="git context is unavailable")

    monkeypatch.setattr(memory_session, "resolve_workspace_identity", unavailable)
    config = SimpleNamespace(embedding=SimpleNamespace(model="m", revision="r"))
    assert (
        session_factory(memory_root=tmp_path, config_root=tmp_path, settings=None, config=config, artifact_directory="a")(workspace) is None
    )
    assert "WORKSPACE_IDENTITY_UNAVAILABLE" in caplog.text and "git context is unavailable" in caplog.text

    def denied(_workspace):
        raise PermissionError("C:/private/folder is denied")

    caplog.clear()
    monkeypatch.setattr(memory_session, "resolve_workspace_identity", denied)
    assert (
        session_factory(memory_root=tmp_path, config_root=tmp_path, settings=None, config=config, artifact_directory="a")(workspace) is None
    )
    assert "PermissionError" in caplog.text and "private" not in caplog.text  # any other error's text may hold a path


# --- the editor's unsaved text ---------------------------------------------------------------------


UNSAVED = "class Parser:\n    def parse(self, text):\n        return text\n\n\ndef unsaved_helper():\n    return 'unsaved needle'\n"


def _buffered(workspace: Path, buffers: dict, *, storage: _Storage | None = None):
    """A turn whose editor holds `buffers`, keyed by path, and which records what it was asked."""
    asked: list[str] = []

    def read_buffer(path: str) -> str | None:
        asked.append(Path(path).relative_to(workspace).as_posix())
        return buffers.get(asked[-1], SOURCE)

    turn = _session(workspace, storage or _Storage()).turn()
    turn.read_buffer = read_buffer
    return turn, asked


def test_a_dirty_buffer_is_what_the_turn_sees_and_it_says_so(workspace):
    turn, asked = _buffered(workspace, {"pkg/a.py": UNSAVED})
    result = _assemble(turn, task="explain pkg/a.py")
    assert asked == ["pkg/a.py"]
    assert "unsaved needle" in result.text and "'needle here'" not in result.text
    assert "shown from the editor's unsaved text, which differs from disk: pkg/a.py" in result.text
    assert result.file_sha256s == {"pkg/a.py": _sha(UNSAVED)}  # an EDIT bound to this digest is refused until the file on disk agrees
    assert (workspace / "pkg" / "a.py").read_text(encoding="utf-8") == SOURCE


def test_a_saved_buffer_is_the_control_and_no_overlay_exists(workspace):
    turn, asked = _buffered(workspace, {"pkg/a.py": SOURCE})
    result = _assemble(turn, task="explain pkg/a.py")
    assert asked == ["pkg/a.py"] and "unsaved" not in result.text and result.file_sha256s == {"pkg/a.py": _sha(SOURCE)}


def test_a_saved_crlf_file_is_not_an_unsaved_edit_because_the_editor_shows_lf(workspace):
    (workspace / "pkg" / "a.py").write_bytes(SOURCE.replace("\n", "\r\n").encode("utf-8"))
    turn, _asked = _buffered(workspace, {"pkg/a.py": SOURCE})
    assert "unsaved" not in _assemble(turn, task="explain pkg/a.py").text


def test_a_denied_file_is_never_asked_for(workspace):
    turn, asked = _buffered(workspace, {".env": "TOKEN=unsaved"})
    result = _assemble(turn, task="show me .env")
    assert asked == [] and result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE" and "unsaved" not in result.text


def test_only_named_files_are_asked_for_so_unsaved_work_is_not_searched(workspace):
    storage = _Storage([_record("x", "notes.md", None, _sha("# Title\n\nSome prose.\n"), kind="file")])
    turn, asked = _buffered(workspace, {"notes.md": "unsaved note"}, storage=storage)
    result = _assemble(turn, task="how does helper work")
    assert asked == [] and "unsaved note" not in result.text


def test_an_editor_that_gives_nothing_means_disk_and_is_not_asked_again(workspace):
    (workspace / "pkg" / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    calls: list[str] = []

    def no_answer(path: str) -> None:
        calls.append(path)

    turn = _session(workspace, _Storage()).turn()
    turn.read_buffer = no_answer
    result = _assemble(turn, task="explain pkg/a.py and pkg/b.py")
    assert len(calls) == 1 and "'needle here'" in result.text and "unsaved" not in result.text


def test_tools_and_grounding_agree_with_the_buffer_the_turn_saw(workspace):
    storage = _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE), lines=(6, 7), signature="def helper():")])
    turn, _asked = _buffered(workspace, {"pkg/a.py": UNSAVED}, storage=storage)
    _assemble(turn, task="explain pkg/a.py")
    assert "unsaved_helper" in turn.tools.run("OUTLINE", "pkg/a.py")
    assert "unsaved needle" in turn.tools.run("SEARCH", '"unsaved needle"')
    searched = turn.tools.run("SYMBOLS", "helper")
    assert (
        "unsaved_helper" in searched and "(unsaved)" in searched and "their files changed" in searched
    )  # the index's record is of the text on disk
    report = turn.ground("`unsaved_helper` is new and `invented_name` is not, and `helper` was replaced.")
    assert report.resolved == ("unsaved_helper",) and report.not_in_index == (
        "invented_name",
    )  # the generation does hold `helper`, so nothing is said of it


def test_an_unsaved_buffer_never_reaches_the_manifest(workspace):
    turn, _asked = _buffered(workspace, {"pkg/a.py": UNSAVED})
    _assemble(turn, task="explain pkg/a.py")
    written = next((workspace.parent / f"{workspace.name}-manifests").rglob("run-1.json")).read_text(encoding="utf-8")
    assert json.loads(written)["unsaved_buffers"] == ["pkg/a.py"] and "unsaved needle" not in written and "unsaved_helper" not in written


def test_each_turn_asks_again_so_a_saved_or_changed_buffer_leaves_no_trace(workspace):
    buffers = {"pkg/a.py": UNSAVED}
    session = _session(workspace, _Storage())

    def assemble():
        turn = session.turn()
        turn.read_buffer = lambda path: buffers["pkg/a.py"]
        return _assemble(turn, task="explain pkg/a.py")

    assert "unsaved needle" in assemble().text
    buffers["pkg/a.py"] = SOURCE
    second = assemble()
    assert "unsaved needle" not in second.text and "unsaved text" not in second.text


def test_when_the_index_cannot_answer_nothing_this_turn_sees_the_buffer(workspace):
    turn, _asked = _buffered(workspace, {"pkg/a.py": UNSAVED}, storage=_Storage(current=False))
    result = _assemble(turn, task="explain pkg/a.py")
    assert "no usable generation" in result.text and "unsaved needle" not in result.text
    assert "unsaved_helper" not in turn.tools.run("OUTLINE", "pkg/a.py")


@pytest.mark.parametrize("kind", ["binary", "too large"])
def test_a_buffer_this_turn_could_not_use_means_disk(workspace, kind):
    turn, _asked = _buffered(workspace, {"pkg/a.py": "a\x00b" if kind == "binary" else "x" * (8 * 1024 * 1024 + 1)})
    assert "'needle here'" in _assemble(turn, task="explain pkg/a.py", usable=10**9).text


def test_named_symbols_are_code_shaped_words_only():
    assert named_symbols("look at parseFile and a.b.c and snake_case, not Plain words") == ("parseFile", "a.b.c", "snake_case")
    assert named_symbols("see `run`") == ("run",)


def test_grounding_reports_what_is_not_there_and_never_claims_absence_during_a_build(workspace):
    turn = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE))], complete=True)).turn()
    report = turn.ground("See a.py and pkg/gone.py, `helper` and `missing_name`.")
    assert report.resolved == ("pkg/a.py", "helper") and report.unresolved == ("pkg/gone.py",) and report.not_in_index == ("missing_name",)
    assert "pkg/gone.py" in (report.note() or "")
    assert "no definition in index generation 3, and the disk was not exhaustively checked: missing_name" in (report.note() or "")
    building = _session(workspace, _Storage(complete=False)).turn().ground("`missing_name`")
    assert building.not_in_index == ()


def test_grounding_says_when_a_name_is_ambiguous(workspace):
    (workspace / "other").mkdir()
    (workspace / "other" / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert _session(workspace, _Storage()).turn().ground("see a.py").ambiguous == ("a.py",)
    assert GroundingReport().note() is None


# --- layouts --------------------------------------------------------------------------------------


def test_the_indexed_chat_layout_keeps_what_changes_last():
    text = build_indexed_chat_input(
        "the question",
        workspace_context="PACK",
        conversation_envelope="HISTORY",
        repo_map="MAP",
        index_results="RESULTS",
        tools_enabled=True,
    )
    assert (
        text.index("SEARCH <words>")
        < text.index("MAP")
        < text.index("HISTORY")
        < text.index("PACK")
        < text.index("RESULTS")
        < text.index("the question")
    )


def test_two_questions_share_the_prefix_up_to_the_history():
    first = build_indexed_chat_input(
        "one", workspace_context="A", conversation_envelope="HISTORY", repo_map="MAP", index_results="", tools_enabled=True
    )
    second = build_indexed_chat_input(
        "two", workspace_context="B", conversation_envelope="HISTORY", repo_map="MAP", index_results="", tools_enabled=True
    )
    assert first[: first.index("A\n")] == second[: second.index("B\n")]


def test_withdrawn_tools_leave_the_grammar_and_state_the_limit():
    text = build_indexed_chat_input(
        "q", workspace_context="", conversation_envelope="", repo_map="", index_results="", tools_enabled=False, limit_observation="LIMIT"
    )
    assert "SEARCH <words>" not in text and "LIMIT" in text


def test_the_indexed_planner_layout_moves_task_and_turn_lines_last():
    base = {
        "planning_turn": 2,
        "max_planning_turns": 7,
        "remaining_wall_clock_minutes": 30,
        "conversation_envelope": "HISTORY",
        "initial_workspace_context": "PACK",
    }
    text = build_multi_turn_planner_input("THE TASK", repo_map="MAP", index_results="RESULTS", index_tools_enabled=True, **base)
    assert (
        text.index("Respond using exactly one")
        < text.index("SEARCH <words>")
        < text.index("MAP")
        < text.index("HISTORY")
        < text.index("PACK")
        < text.index("RESULTS")
        < text.index("THE TASK")
        < text.index("Planning turn: 2")
    )


def test_without_an_index_both_prompts_have_no_trace_of_it():
    chat = build_agent_planner_input("q", workspace_context="f", conversation_envelope="h", advisory=True)
    planner = build_multi_turn_planner_input("t", planning_turn=1, max_planning_turns=3, remaining_wall_clock_minutes=30)
    for text in (chat, planner):
        assert "SEARCH <words>" not in text and "INDEXED_" not in text and "Repository map" not in text


# --- Chat's rounds, through the real runner --------------------------------------------------------


class _Gateway:
    def __init__(self, replies):
        self.replies = list(replies)
        self.inputs: list[str] = []

    def create_response(self, *, model, input_text, metadata=None):
        self.inputs.append(input_text)
        number = len(self.inputs)
        return GatewayResponse(
            response_id=f"r{number}",
            output_text=self.replies.pop(0),
            gateway_usage=GatewayUsage(gateway_request_id=f"g{number}", provider="openrouter", billing_units=2, cost_usd=Decimal("0.01")),
            raw={"id": f"r{number}"},
        )


class _Packer:
    model_id = "m"
    usable_input_tokens = 40_000
    route_stopped = False
    estimate_request = staticmethod(len)

    def __init__(self, memory):
        self.memory = memory
        self.dispatched: list[str] = []

    def fit(self, build, **_how):
        return build("")

    def record_dispatch(self, text, **_where):
        self.dispatched.append(text)


def _chat(workspace: Path, replies, *, storage: _Storage | None = None):
    gateway = _Gateway(replies)
    runner = AgentRunner(gateway_client=gateway, model="m")
    packer = _Packer(_session(workspace, storage or _Storage()).turn())
    result = runner.run(
        AgentRunRequest(
            run_id="run-1", session_id="s", task="how does it work", execution_mode=ExecutionMode.CHAT, workspace_root=workspace
        ),
        context_packer=packer,
    )
    return result, gateway, packer


def test_chat_answers_at_once_when_it_needs_no_search(workspace):
    result, gateway, _ = _chat(workspace, ["It works like this."])
    assert result.status is AgentRunStatus.COMPLETED and result.output_text == "It works like this."
    assert len(gateway.inputs) == 1 and result.tool_calls == ()


def test_chat_runs_tools_then_answers_with_their_results_and_counts_every_call(workspace):
    result, gateway, packer = _chat(workspace, ["LIST .\nOUTLINE pkg/a.py", "Done."])
    assert result.output_text == "Done." and [call.tool_name for call in result.tool_calls] == ["index_list", "index_outline"]
    assert "Parser.parse" in gateway.inputs[1] and "INDEX_TOOL LIST ." in gateway.inputs[1]
    assert result.total_cost_usd == Decimal("0.02") and len(packer.dispatched) == 2


def test_chat_stops_at_four_rounds_then_one_call_with_tools_withdrawn(workspace):
    replies = [f"SEARCH round {i}" for i in range(MAX_INDEX_ROUNDS)] + ["Here is what I found."]
    result, gateway, _ = _chat(workspace, replies)
    assert len(gateway.inputs) == MAX_INDEX_ROUNDS + 1 == 5
    assert all("SEARCH <words>" in text for text in gateway.inputs[:4]) and "SEARCH <words>" not in gateway.inputs[4]
    assert "used every search round" in gateway.inputs[4]
    assert (
        result.status is AgentRunStatus.COMPLETED and "stopped searching" in result.output_text and result.total_cost_usd == Decimal("0.05")
    )


def test_there_is_no_fifth_round_even_if_the_model_keeps_asking(workspace):
    replies = [f"SEARCH round {i}" for i in range(MAX_INDEX_ROUNDS)] + ["SEARCH one more"]
    result, gateway, _ = _chat(workspace, replies)
    assert result.stop_reason == "CHAT_SEARCH_LIMIT_REACHED" and "SEARCH one more" not in result.output_text
    assert len(gateway.inputs) == 5 and len(result.tool_calls) == 4 and result.total_cost_usd == Decimal("0.05")


def test_repeating_itself_ends_the_search_rounds_early(workspace):
    result, gateway, _ = _chat(workspace, ["SEARCH same", "SEARCH same", "Answer."])
    assert len(gateway.inputs) == 3 and len(result.tool_calls) == 1 and "SEARCH <words>" not in gateway.inputs[2]


@pytest.mark.parametrize("hostile", ["WRITE pkg/a.py\nowned", "TEST pytest", 'MCP_CALL s t {"a":1}', "READ .env"])
def test_chat_with_tools_still_executes_no_directive(workspace, hostile):
    before = (workspace / "pkg" / "a.py").read_bytes()
    result, gateway, _ = _chat(workspace, [hostile])
    assert result.output_text == hostile.strip() and len(gateway.inputs) == 1 and result.tool_calls == ()
    assert (workspace / "pkg" / "a.py").read_bytes() == before


def test_a_failed_later_round_keeps_the_earlier_cost_and_calls(workspace):
    result, gateway, _ = _chat(workspace, ["LIST .", "   "])
    assert result.stop_reason == "CHAT_EMPTY_ANSWER" and result.total_cost_usd == Decimal("0.02") and len(result.tool_calls) == 1


def test_a_chat_without_an_index_keeps_its_one_call_contract(workspace):
    gateway = _Gateway(["LIST ."])
    result = AgentRunner(gateway_client=gateway, model="m").run(
        AgentRunRequest(run_id="run-1", session_id="s", task="q", execution_mode=ExecutionMode.CHAT, workspace_root=workspace)
    )
    assert result.output_text == "LIST ." and len(gateway.inputs) == 1 and result.tool_calls == ()


def test_results_keep_hit_shape_for_the_wire():
    assert Hit.from_wire(_record("x", "a.py", "s", "0" * 64)).symbol == "s"


# --- Agent's planning turns, through the real runner -----------------------------------------------


def _agent(workspace: Path, replies, *, storage: _Storage | None = None):
    gateway = _Gateway(replies)
    packer = _Packer(_session(workspace, storage or _Storage()).turn())
    request = AgentRunRequest(
        run_id="run-1", session_id="s", task="change it", execution_mode=ExecutionMode.AGENT, workspace_root=workspace
    )
    return AgentRunner(gateway_client=gateway, model="m").run(request, context_packer=packer), gateway


def test_agent_can_search_then_settle_and_the_results_reach_its_next_turn(workspace):
    result, gateway = _agent(workspace, ["OUTLINE pkg/a.py", "REFUSE: not enough evidence"])
    assert [call.tool_name for call in result.tool_calls] == ["index_outline"]
    assert "Parser.parse" in gateway.inputs[1] and result.stop_reason is not None


def test_agent_search_rounds_are_on_top_of_its_planning_turns(workspace):
    replies = [f"SEARCH round {i}" for i in range(MAX_INDEX_ROUNDS)] + ["REFUSE: done"]
    result, gateway = _agent(workspace, replies)
    assert len(result.tool_calls) == MAX_INDEX_ROUNDS and len(gateway.inputs) == MAX_INDEX_ROUNDS + 1
    assert "SEARCH <words>" not in gateway.inputs[-1]


def test_after_its_rounds_agent_tool_lines_are_no_longer_grammar(workspace):
    replies = [f"SEARCH round {i}" for i in range(MAX_INDEX_ROUNDS)] + ["SEARCH one more", "REFUSE: done"]
    result, gateway = _agent(workspace, replies)
    assert len(result.tool_calls) == MAX_INDEX_ROUNDS
    assert "not accepted" in gateway.inputs[MAX_INDEX_ROUNDS + 1]


def test_a_tool_line_inside_a_plan_is_not_a_request_and_a_plan_still_needs_approval(workspace):
    before = (workspace / "pkg" / "a.py").read_bytes()
    result, _ = _agent(workspace, ["READ pkg/a.py\nWRITE pkg/new.py\nowned\nSEARCH not a tool\n"])
    assert not [call for call in result.tool_calls if call.tool_name.startswith("index_")]
    assert result.status is AgentRunStatus.AWAITING_APPROVAL and (workspace / "pkg" / "a.py").read_bytes() == before
    assert not (workspace / "pkg" / "new.py").exists()


def test_an_agent_without_an_index_has_no_such_grammar(workspace):
    gateway = _Gateway(["REFUSE: done"])
    AgentRunner(gateway_client=gateway, model="m").run(
        AgentRunRequest(run_id="run-1", session_id="s", task="t", execution_mode=ExecutionMode.AGENT, workspace_root=workspace)
    )
    assert "SEARCH <words>" not in gateway.inputs[0] and "INDEXED_" not in gateway.inputs[0]


# --- what review 1 found ----------------------------------------------------------------------------


def _ignore(workspace: Path, text: str) -> None:
    (workspace / ".optimusignore").write_text(text, encoding="utf-8")


def _mapped(workspace: Path) -> tuple[MemorySession, _Scope]:
    records = [
        _record("x", "pkg/a.py", "helper", _sha(SOURCE), lines=(6, 7)),
        _record("n", "notes.md", None, _sha("# Title\n\nSome prose.\n"), kind="file"),
    ]
    session = _session(workspace, _Storage(records))
    return session, session._current_scope()


def test_the_map_is_stable_while_nothing_changes(workspace):
    session, scope = _mapped(workspace)
    first = session.repo_map(scope)
    assert "pkg/a.py: helper" in first and "notes.md" in first
    assert session.repo_map(scope) == first


def test_the_map_drops_a_file_the_policy_now_refuses_at_once(workspace):
    session, scope = _mapped(workspace)
    session.repo_map(scope)
    _ignore(workspace, "pkg/\n")
    assert "pkg/a.py" not in session.repo_map(scope)


def test_the_map_drops_a_deleted_file_at_once(workspace):
    session, scope = _mapped(workspace)
    session.repo_map(scope)
    (workspace / "notes.md").unlink()
    assert "notes.md" not in session.repo_map(scope)


def test_a_changed_file_keeps_its_path_and_loses_its_symbols_at_once(workspace):
    session, scope = _mapped(workspace)
    session.repo_map(scope)
    (workspace / "pkg" / "a.py").write_text("def other():\n    return 1\n", encoding="utf-8")
    text = session.repo_map(scope)
    assert "pkg/a.py" in text and "helper" not in text


def test_a_map_kept_through_an_outage_is_still_checked(workspace):
    session, scope = _mapped(workspace)
    session.repo_map(scope)
    session._map.at = -10_000.0

    def down(op, **fields):
        raise StorageUnavailableError("gone")

    scope.storage.call = down
    (workspace / "notes.md").unlink()
    text = session.repo_map(scope)
    assert "pkg/a.py" in text and "notes.md" not in text


def test_a_policy_change_takes_back_unsaved_text_the_turn_already_holds(workspace):
    session = _session(workspace, _Storage())
    turn = session.turn()
    turn.read_buffer = lambda path: UNSAVED
    assert "unsaved needle" in _assemble(turn, task="explain pkg/a.py").text
    _ignore(workspace, "pkg/\n")
    assert "cannot be read" in turn.tools.run("OUTLINE", "pkg/a.py")
    assert "unsaved needle" not in turn.tools.run("SEARCH", '"unsaved needle"')
    assert "unsaved_helper" not in turn.tools.run("SYMBOLS", "unsaved_helper")
    assert "unsaved_helper" not in turn.ground("`unsaved_helper`").resolved


def test_grounding_says_a_symbol_with_two_verified_owners_is_ambiguous(workspace):
    (workspace / "pkg" / "b.py").write_text(SOURCE, encoding="utf-8", newline="\n")
    records = [_record("x", "pkg/a.py", "helper", _sha(SOURCE)), _record("y", "pkg/b.py", "helper", _sha(SOURCE))]
    assert _session(workspace, _Storage(records)).turn().ground("`helper`").ambiguous == ("helper",)


def test_a_record_of_changed_text_proves_nothing_either_way(workspace):
    records = [_record("x", "pkg/a.py", "helper", _sha("older text"))]
    session = _session(workspace, _Storage(records))
    report = session.turn().ground("`helper`")
    assert report.resolved == () and report.not_in_index == ()
    assert session._priorities() == ("pkg/a.py",), "a proved change gets its pass"


def test_absence_is_not_claimed_from_a_generation_older_than_the_disk(workspace):
    session = _session(workspace, _Storage())
    session.disk_facts = lambda: ("s" * 64, 0)  # a file has changed since this complete generation
    assert session.turn().ground("`added_since`").not_in_index == ()


def test_absence_is_not_claimed_where_the_parser_cannot_see(workspace):
    class Unsupported(_Storage):
        def call(self, op, **fields):
            reply = super().call(op, **fields)
            if op == "coverage":
                reply["current"]["coverage"]["unsupported"] = 3
            return reply

    assert _session(workspace, Unsupported()).turn().ground("`written_in_kotlin`").not_in_index == ()


def test_grounding_asks_for_the_disk_only_once_and_only_if_something_looks_absent(workspace):
    session = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE))]))
    asked = []
    session.disk_facts = lambda: asked.append(1) or ("r" * 64, 0)
    session.turn().ground("`helper`")
    assert asked == []
    session.turn().ground("`one_name` and `other_name`")
    assert asked == [1]


def test_a_turn_keeps_its_own_scopes_catalogue_after_a_switch(workspace):
    stores = {}
    branch = ["main"]

    def storage_for(scope):
        return stores.setdefault(scope, _Storage([_record(scope[:6], "pkg/a.py", "helper", _sha(SOURCE))]))

    session = MemorySession(
        policy=FilePolicy(workspace),
        registration=ProjectRegistration("p", 1, "git:p", str(workspace), created=False),
        storage_for=storage_for,
        embedder_for=lambda: None,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=workspace.parent / "m2",
        branch_of=lambda root: branch[0],
    )
    old = session.turn()
    old._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5)
    first = next(iter(stores.values()))
    branch[0] = "other"
    session.turn()
    second = next(store for store in stores.values() if store is not first)
    second.calls.clear()
    old._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5)
    assert second.calls == [], "an old turn read another branch's line with its own epoch number"
    assert any(op == "catalogue" for op, _fields in first.calls)
    session.turn()._retriever.retrieve("helper")  # both lines happen to be at epoch 3, and the old turn's catalogue is the one in the cache
    assert session.wait_for_catalogue(5)
    assert any(op == "catalogue" for op, _fields in second.calls), "a turn was given another branch's catalogue"


class _Moving(_Storage):
    epoch = 3

    def call(self, op, **fields):
        reply = super().call(op, **fields)
        if op == "coverage" and reply["current"]:
            reply["current"]["epoch"] = self.epoch
        return reply


class _Gated(_Moving):
    """The background refresh waits at each catalogue page until `gate` opens; any other thread's read goes straight through."""

    def __init__(self, *args, pages=2, **kwargs):
        super().__init__(*args, **kwargs)
        self.pages = pages
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.threads: list[str] = []

    def call(self, op, **fields):
        if op == "catalogue":
            self.threads.append(threading.current_thread().name)
            if threading.current_thread().name == memory_session.CATALOGUE_THREAD:
                self.entered.set()
                assert self.gate.wait(10)
            reply = super().call(op, **fields)
            return {**reply, "cursor": None if fields.get("cursor") or self.pages == 1 else "page-2"}
        return super().call(op, **fields)


def test_a_complete_generation_never_reuses_an_older_catalogue(workspace):
    storage = _Moving([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5)
    storage.epoch = 4
    moved = session.turn()._retriever.retrieve("helper")
    assert "not ready" in moved.channels["catalogue"]  # epoch 3's catalogue is never offered for epoch 4
    assert session.wait_for_catalogue(5)
    assert [fields["epoch"] for op, fields in storage.calls if op == "catalogue"] == [3, 4]
    assert "catalogue" not in session.turn()._retriever.retrieve("helper").channels


def test_a_build_may_reuse_a_recent_catalogue_since_it_only_suggests_what_to_ask(workspace):
    storage = _Moving([_record("x", "pkg/a.py", "helper", _sha(SOURCE))], complete=False)
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5)
    storage.epoch = 4
    assert [fields["epoch"] for op, fields in storage.calls if op == "catalogue"] == [3]
    storage.calls.clear()
    second = session.turn()._retriever.retrieve("helper")
    assert second.epoch == 4 and not any(op == "catalogue" for op, _fields in storage.calls) and "catalogue" not in second.channels
    assert {fields["epoch"] for op, fields in storage.calls if op == "query"} == {4}  # every record comes from the retrieval's own epoch


def test_a_turn_never_reads_the_catalogue_itself_and_says_when_its_suggestions_are_missing(workspace):
    storage = _Gated([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    storage.gate.set()
    session = _session(workspace, storage)
    first = session.turn()._retriever.retrieve("helper")
    assert first.state == "ok" and "not ready" in first.channels["catalogue"]
    assert first.channels["lexical"] == "1 results"  # the other channels and their checks go on
    assert session.wait_for_catalogue(5)
    assert storage.threads == [memory_session.CATALOGUE_THREAD] * 2
    second = session.turn()._retriever.retrieve("helper")
    assert "catalogue" not in second.channels and len(storage.threads) == 2


def test_a_turn_does_not_wait_behind_a_catalogue_refresh(workspace):
    storage = _Gated([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert storage.entered.wait(5)
    started = time.monotonic()
    again = session.turn()._retriever.retrieve("helper")
    assert time.monotonic() - started < 2 and "not ready" in again.channels["catalogue"]
    storage.gate.set()
    assert session.wait_for_catalogue(5)


def test_catalogue_refreshes_coalesce_to_the_newest_wanted(workspace):
    storage = _Gated([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert storage.entered.wait(5)
    for epoch in (4, 5, 6, 7, 8):
        storage.epoch = epoch
        session.turn()._retriever.retrieve("helper")
    storage.gate.set()
    assert session.wait_for_catalogue(5)
    assert [fields["epoch"] for op, fields in storage.calls if op == "catalogue" and not fields.get("cursor")] == [3, 8]
    assert session._catalogue.epoch == 8


@pytest.mark.parametrize("pages", [1, 2])
def test_a_refresh_for_a_retired_branch_stops_paging_and_is_never_published(workspace, pages):
    stores: dict[str, _Gated] = {}
    branch = ["main"]
    session = MemorySession(
        policy=FilePolicy(workspace),
        registration=ProjectRegistration("p", 1, "git:p", str(workspace), created=False),
        storage_for=lambda scope: stores.setdefault(scope, _Gated([_record(scope[:6], "pkg/a.py", "helper", _sha(SOURCE))], pages=pages)),
        embedder_for=lambda: None,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=workspace.parent / "m3",
        branch_of=lambda root: branch[0],
    )
    retired = session._current_scope().identity
    session.turn()._retriever.retrieve("helper")
    old = stores[retired]
    assert old.entered.wait(5)
    branch[0] = "other"
    session._current_scope()
    old.gate.set()
    assert session.wait_for_catalogue(5)
    assert old.threads == [memory_session.CATALOGUE_THREAD], "the retired line's second page was asked for"
    assert session._catalogue.identity != retired


@pytest.mark.parametrize("old_asks_last", [True, False])
def test_a_retired_lines_request_never_displaces_the_current_lines_pending_one(workspace, old_asks_last):
    """Codex review 40: while the old line's read is blocked, the new line asks, and a turn begun on the old line asks too, in either order."""
    stores: dict[str, _Gated] = {}
    branch = ["main"]
    session = MemorySession(
        policy=FilePolicy(workspace),
        registration=ProjectRegistration("p", 1, "git:p", str(workspace), created=False),
        storage_for=lambda scope: stores.setdefault(scope, _Gated([_record(scope[:6], "pkg/a.py", "helper", _sha(SOURCE))])),
        embedder_for=lambda: None,
        embedding_identity="e@1",
        parser_version="v1",
        manifest_root=workspace.parent / "m4",
        branch_of=lambda root: branch[0],
    )
    old_turn = session.turn()
    old_turn._retriever.retrieve("helper")
    old = stores[session._scope.identity]
    assert old.entered.wait(5)
    branch[0] = "other"
    new_turn = session.turn()
    new = stores[session._scope.identity]
    new.gate.set()
    asks = [lambda: old_turn._retriever.retrieve("helper"), lambda: new_turn._retriever.retrieve("helper")]
    for ask in (asks[1], asks[0]) if old_asks_last else asks:
        ask()
    old.gate.set()
    assert session.wait_for_catalogue(5)
    assert session._catalogue.identity == session._scope.identity, "the current line's catalogue was never read"
    assert new.threads == [memory_session.CATALOGUE_THREAD] * 2


@pytest.mark.parametrize("asked", [(9, 8), (8, 9)])
def test_an_older_epochs_request_never_displaces_a_newer_pending_one(workspace, asked):
    storage = _Gated([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert storage.entered.wait(5)
    scope = session._current_scope()
    for epoch in asked:  # a retrieval that read coverage earlier can ask after one that read it later
        session._catalogue_for(scope, epoch, True)
    storage.gate.set()
    assert session.wait_for_catalogue(5)
    assert [fields["epoch"] for op, fields in storage.calls if op == "catalogue" and not fields.get("cursor")] == [3, 9]


def test_one_retrieval_uses_one_catalogue_answer_so_its_report_matches_its_channels():
    """Codex review 40: with a named path, structure and recency both want the catalogue; a read that lands between them must not split them."""
    answers = iter([None, [CatalogueFile("pkg/a.py", _sha(SOURCE), "python", 100, "import pkg.b")]])
    asked = []

    def catalogue(epoch, complete):
        asked.append(epoch)
        return next(answers)

    retrieval = Retriever(_Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE))]), None, catalogue=catalogue).retrieve(
        "helper", named_paths=("pkg/a.py",)
    )
    assert asked == [3]
    assert "not ready" in retrieval.channels["catalogue"] and retrieval.channels["recency"] == "0 results"


def test_an_older_refresh_never_replaces_a_newer_catalogue(workspace):
    storage = _Gated([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert storage.entered.wait(5)
    storage.epoch = 4
    session.repo_map(session._current_scope())  # the map reads epoch 4 itself, on this thread
    assert session._catalogue.epoch == 4
    storage.gate.set()
    assert session.wait_for_catalogue(5)
    assert session._catalogue.epoch == 4, "epoch 3's late refresh replaced epoch 4"


def test_stopping_the_session_stops_a_catalogue_refresh_between_pages(workspace):
    storage = _Gated([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert storage.entered.wait(5)
    session.stop()
    storage.gate.set()
    assert session.wait_for_catalogue(5)
    assert storage.threads == [memory_session.CATALOGUE_THREAD] and session._catalogue.identity == ""
    assert "not ready" in session.turn()._retriever.retrieve("helper").channels["catalogue"]  # a stopped session starts no refresh
    assert session.wait_for_catalogue(1) and storage.threads == [memory_session.CATALOGUE_THREAD]


@pytest.mark.parametrize(
    "failure", [StorageRefusedError("EPOCH_EXPIRED"), StorageUnavailableError("C:\\Users\\someone\\private\\route.txt unreachable")]
)
def test_a_catalogue_that_cannot_be_read_logs_only_its_code_and_the_next_turn_asks_again(workspace, caplog, failure):
    class Failing(_Storage):
        fail = True

        def call(self, op, **fields):
            if op == "catalogue" and self.fail:
                raise failure
            return super().call(op, **fields)

    storage = Failing([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    with caplog.at_level("INFO", logger=memory_session.__name__):
        assert session.turn()._retriever.retrieve("helper").state == "ok"
        assert session.wait_for_catalogue(5)
    assert getattr(failure, "code", type(failure).__name__) in caplog.text and "private" not in caplog.text
    storage.fail = False
    session.turn()._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5) and session._catalogue.epoch == 3


def test_a_ready_catalogue_gives_exactly_the_retrieval_the_turn_used_to_read_for_itself(workspace):
    class Dated(_Storage):
        def call(self, op, **fields):
            reply = super().call(op, **fields)
            if op == "catalogue":
                reply["files"] = [
                    {**item, "modified": 100 + index, "description": "import pkg.a"} for index, item in enumerate(reply["files"])
                ]
            return reply

    records = [
        _record("x", "pkg/a.py", "helper", _sha(SOURCE)),
        _record("y", "notes.md", None, _sha("notes"), kind="file"),
        _record("z", "pkg/b.py", "Parser", _sha("b")),
    ]
    storage = Dated(records)
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5)
    for asked in ({}, {"named_paths": ("pkg/a.py",)}, {"named_symbols": ("helper",)}):
        ready = session.turn()._retriever.retrieve("helper parser", **asked)
        inline = Retriever(storage, None).retrieve("helper parser", **asked)  # the catalogue read inside the turn, as before
        assert ready == inline, asked
        assert ready.channels["recency"] != "0 results"


def test_a_file_too_large_to_index_is_still_listed_searched_and_named(workspace):
    big = "line of text\n" * 90_000
    (workspace / "big.txt").write_text(big, encoding="utf-8")
    session = _session(workspace, _Storage())
    tools = session.turn().tools
    assert "big.txt" in tools.run("LIST", ".")
    assert "big.txt:1:" in tools.run("SEARCH", '"line of text"')
    assert _assemble(session.turn(), task="explain big.txt").blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


def test_a_quoted_search_counts_only_what_it_read_and_names_what_it_could_not_see(workspace):
    (workspace / "image.bin").write_bytes(b"a\x00b")
    tools = _session(workspace, _Storage()).turn().tools
    answer = tools.run("SEARCH", '"nothing like this"')
    assert "read 2 of 3 admitted files now." in answer and "1 are binary, empty or could not be read" in answer and "No matches" in answer


def test_a_folder_that_cannot_be_listed_is_named_by_the_disk_tools(workspace, monkeypatch):
    real = file_policy.os.scandir

    def scandir(path):
        if str(path).endswith("pkg"):
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(file_policy.os, "scandir", scandir)
    tools = _session(workspace, _Storage()).turn().tools
    assert "1 folders could not be listed" in tools.run("SEARCH", '"needle here"')
    assert "1 folders could not be listed" in tools.run("LIST", ".")


def test_the_turn_lets_the_worker_run_during_its_wait_for_a_repair(workspace, monkeypatch):
    session = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha("older"), signature="def old():")]))
    busy_during_wait = []
    monkeypatch.setattr("optimus.context.memory_session.time.sleep", lambda seconds: busy_during_wait.append(session._busy.is_set()))
    busy_during_retrieval = []
    real = session._read

    def read(path):
        busy_during_retrieval.append(session._busy.is_set())
        return real(path)

    session._read = read
    _assemble(session.turn())
    assert busy_during_wait == [False, False] and True in busy_during_retrieval and not session._busy.is_set()


def test_a_cancel_stops_asking_the_editor(workspace):
    (workspace / "pkg" / "b.py").write_text("def b():\n    return 2\n", encoding="utf-8")
    cancelled = [False]
    asked = []

    def read_buffer(path):
        asked.append(path)
        cancelled[0] = True
        return UNSAVED

    turn = _session(workspace, _Storage()).turn(cancelled=lambda: cancelled[0])
    turn.read_buffer = read_buffer
    _assemble(turn, task="explain pkg/a.py and pkg/b.py")
    assert len(asked) == 1


def test_a_tool_call_is_recorded_once_with_its_facts_and_never_its_search_text(workspace):
    events = []
    cards = []
    memory = _memory(_tools(workspace, _Storage()))
    memory.on_tool = lambda call_id, phase, tool, argument, summary: cards.append(call_id)
    requests = (IndexToolRequest("SEARCH", "secret words here"), IndexToolRequest("LIST", "."), IndexToolRequest("OUTLINE", "../x"))
    run_index_tools(requests, memory, _toolbox(workspace), event_sink=events.append, run_id="run-9", session_id="s-9")
    search, listing, refused = (event.payload for event in events)
    assert [event.run_id for event in events] == ["run-9"] * 3 and {event.session_id for event in events} == {"s-9"}
    assert [event.request_id for event in events] == cards[::2] and cards[0] == cards[1] and cards[0] != cards[2]
    assert search["tool_name"] == "index_search" and search["parameters"]["argument_chars"] == 17 and "secret" not in str(search)
    assert (
        search["parameters"]["argument_sha256"] == hashlib.sha256(b"secret words here").hexdigest()
    )  # pragma: allowlist secret - the digest of a test string
    assert search["authorization_outcome"] == "ALLOW" and isinstance(search["latency_ms"], int) and search["policy_reason"]
    assert listing["parameters"] == {"path": "."}
    assert refused["authorization_outcome"] == "BLOCK" and refused["policy_reason"]


def test_a_halted_turn_records_nothing_further(workspace):
    events = []
    state = [False]

    def halted():
        return state[0]

    tools = _tools(workspace, _Storage())
    memory = _memory(tools)
    memory.on_tool = lambda call_id, phase, tool, argument, summary: state.__setitem__(0, phase == "completed")
    run_index_tools((IndexToolRequest("LIST", "."),), memory, _toolbox(workspace), halted=halted, event_sink=events.append, run_id="r")
    assert events == []


# --- what review 2 found ----------------------------------------------------------------------------


def test_the_map_reads_its_hashes_from_its_own_epoch_even_during_a_build(workspace):
    class Moving(_Storage):
        epoch = 3

        def call(self, op, **fields):
            reply = super().call(op, **fields)
            if op == "coverage":
                reply["current"]["epoch"] = self.epoch
            return reply

    storage = Moving([_record("x", "pkg/a.py", "helper", _sha(SOURCE))], complete=False)
    session = _session(workspace, storage)
    session.turn()._retriever.retrieve("helper")
    assert session.wait_for_catalogue(5)
    storage.epoch = 4
    session.repo_map(session._current_scope())
    assert [fields["epoch"] for op, fields in storage.calls if op == "catalogue"] == [3, 4]


def test_the_catalogue_the_map_read_serves_the_turns_retrieval(workspace):
    storage = _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])
    session = _session(workspace, storage)
    turn = session.turn()
    turn.repo_map()
    turn._retriever.retrieve("helper")
    assert [op for op, _fields in storage.calls].count("catalogue") == 1  # 41 pages each at 10,255 files, read twice on a first turn


@pytest.mark.parametrize(
    "failure, code", [(StorageUnavailableError("INDEX_TIMEOUT"), "INDEX_TIMEOUT"), (StorageRefusedError("SCOPE_UNKNOWN"), "SCOPE_UNKNOWN")]
)
def test_an_empty_first_map_logs_why_the_store_gave_none(workspace, caplog, failure, code):
    """Plan 12.14: a fresh session's first map came back empty in G2 run 2 with nothing logged. Each empty path now names its cause."""

    class Failing(_Storage):
        def call(self, op, **fields):
            if op == "catalogue":
                raise failure
            return super().call(op, **fields)

    session = _session(workspace, Failing([_record("x", "pkg/a.py", "helper", _sha(SOURCE))]))
    with caplog.at_level(logging.INFO, logger="optimus.context.memory_session"):
        assert session.repo_map(session._current_scope()) == ""
    assert any(
        r.levelno == logging.WARNING and r.getMessage() == f"context index map empty: the store did not answer: {code}"
        for r in caplog.records
    )
    caplog.clear()
    unpublished = _session(workspace, _Storage(current=False))
    with caplog.at_level(logging.INFO, logger="optimus.context.memory_session"):
        assert unpublished.repo_map(unpublished._current_scope()) == ""
    assert [r.getMessage() for r in caplog.records if "map empty" in r.getMessage()] == [
        "context index map empty: no generation published yet"
    ]


@pytest.mark.parametrize("damage", ["emptied", "binary"])
def test_a_file_that_can_no_longer_be_read_keeps_no_symbols_in_the_map(workspace, damage):
    session, scope = _mapped(workspace)
    assert "helper" in session.repo_map(scope)
    (workspace / "pkg" / "a.py").write_bytes(b"" if damage == "emptied" else b"a\x00b")
    text = session.repo_map(scope)
    assert "helper" not in text and "pkg/a.py" in text


def test_grounding_does_not_trust_a_listing_that_predates_a_deletion_or_an_exclusion(workspace):
    session = _session(workspace, _Storage())
    session.listing()
    (workspace / "notes.md").unlink()
    assert session.turn().ground("See notes.md.").unresolved == ("notes.md",)
    session.listing()
    _ignore(workspace, "pkg/\n")
    assert session.turn().ground("See pkg/a.py.").unresolved == ("pkg/a.py",)


def test_a_new_file_with_the_same_name_makes_a_bare_name_ambiguous_at_once(workspace):
    session = _session(workspace, _Storage())
    session.listing()
    (workspace / "other").mkdir()
    (workspace / "other" / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert session.turn().ground("See a.py.").ambiguous == ("a.py",)
    assert _assemble(session.turn(), task="explain a.py").blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"


def test_absence_is_not_claimed_when_a_file_was_too_large_to_parse(workspace):
    session = _session(workspace, _Storage())
    session.disk_facts = lambda: ("r" * 64, 1)
    assert session.turn().ground("`defined_in_the_big_file`").not_in_index == ()


def test_an_empty_list_still_says_what_it_could_not_see(workspace, monkeypatch):
    real = file_policy.os.scandir

    def scandir(path):
        if str(path).endswith("pkg"):
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(file_policy.os, "scandir", scandir)
    answer = _session(workspace, _Storage()).turn().tools.run("LIST", "pkg")
    assert "Nothing the file policy admits" in answer and "1 folders could not be listed" in answer


def test_a_long_path_argument_is_recorded_whole(workspace):
    events = []
    long_path = "a/" * 800 + "b.py"
    run_index_tools(
        (IndexToolRequest("OUTLINE", long_path),),
        _memory(_tools(workspace, _Storage())),
        _toolbox(workspace),
        event_sink=events.append,
        run_id="r",
    )
    assert events[0].payload["parameters"] == {"path": long_path}


# --- what review 3 found ----------------------------------------------------------------------------


def test_a_root_files_name_is_still_ambiguous_once_a_second_file_has_it(workspace):
    session = _session(workspace, _Storage())
    (workspace / "root.py").write_text("x = 1\n", encoding="utf-8")
    session.listing()
    (workspace / "other").mkdir()
    (workspace / "other" / "root.py").write_text("x = 2\n", encoding="utf-8")
    assert session.turn().ground("See root.py.").ambiguous == ("root.py",)
    assert _assemble(session.turn(), task="explain root.py").blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"


def test_a_cached_listing_is_used_for_an_exact_path_still_admitted(workspace):
    session = _session(workspace, _Storage())
    listed = session.listing()
    assert session.listing_for(("pkg/a.py",)) is listed
    assert session.listing_for(()) is listed


def test_absence_needs_each_changed_files_bytes_to_match_the_generation(workspace):
    class FileRecords(_Storage):
        def call(self, op, **fields):
            if op == "query" and fields.get("mode") == "path":
                return {"records": [{"file_hash": self.held}]}
            return super().call(op, **fields)

    storage = FileRecords()
    session = _session(workspace, storage)
    session.dirty_paths = lambda: ("pkg/a.py",)
    storage.held = _sha("what it was before an edit that kept its size and time")
    assert session.turn().ground("`new_name`").not_in_index == ()
    assert session._priorities() == ("pkg/a.py",), "a proved change gets its pass"
    storage.held = _sha(SOURCE)
    assert session.turn().ground("`new_name`").not_in_index == ("new_name",)


def test_absence_is_not_claimed_outside_git_or_past_too_many_changes(workspace):
    session = _session(workspace, _Storage())
    session.dirty_paths = lambda: None
    assert session.turn().ground("`any_name`").not_in_index == ()
    session.dirty_paths = lambda: tuple(f"f{number}.py" for number in range(65))
    assert session.turn().ground("`any_name`").not_in_index == ()


def test_the_proof_is_asked_for_once_a_reply_and_only_if_something_looks_absent(workspace):
    session = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE))]))
    asked = []
    session.dirty_paths = lambda: asked.append(1) or ()
    session.turn().ground("`helper`")
    assert asked == []
    session.turn().ground("`one_name` and `other_name`")
    assert asked == [1]


# --- what review 4 found ----------------------------------------------------------------------------


def test_what_was_proved_for_one_generation_says_nothing_about_the_next(workspace):
    class Publishing(_Storage):
        epoch = 3

        def call(self, op, **fields):
            reply = super().call(op, **fields)
            if op == "coverage":
                reply["current"]["epoch"] = self.epoch
                self.epoch += 1  # each symbol's look finds a newer generation than the last
            return reply

    report = _session(workspace, Publishing()).turn().ground("`first_name` and `second_name`")
    assert report.not_in_index == ("first_name",) and report.generation == 3


def test_a_report_with_nothing_missing_names_no_generation(workspace):
    report = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE))])).turn().ground("`helper`")
    assert report.generation is None and report.note() is None


@pytest.mark.parametrize("tool", ["SEARCH", "SYMBOLS"])
def test_a_tool_that_finds_a_changed_file_asks_for_its_repair(workspace, tool):
    session = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha("older"), signature="def old():")]))
    session.turn().tools.run(tool, "helper")
    assert session._priorities() == ("pkg/a.py",)


@pytest.mark.parametrize("tool", ["SEARCH", "SYMBOLS"])
def test_unsaved_text_is_no_reason_to_repair_the_index(workspace, tool):
    session = _session(workspace, _Storage([_record("x", "pkg/a.py", "helper", _sha(SOURCE), signature="def helper():")]))
    turn = session.turn()
    turn.read_buffer = lambda path: UNSAVED
    _assemble(turn, task="explain pkg/a.py")
    turn.tools.run(tool, "helper")
    assert session._priorities() == ()


def test_the_map_asks_for_the_repair_and_rereads_the_generation_next_time(workspace):
    session, scope = _mapped(workspace)
    session.repo_map(scope)
    (workspace / "pkg" / "a.py").write_text("def other():\n    return 1\n", encoding="utf-8")
    session.repo_map(scope)
    assert session._priorities() == ("pkg/a.py",)
    assert session._map.at == float("-inf")


def test_a_file_that_cannot_be_read_asks_for_no_repair(workspace):
    session, scope = _mapped(workspace)
    session.repo_map(scope)
    (workspace / "pkg" / "a.py").write_bytes(b"a\x00b")
    session.repo_map(scope)
    assert session._priorities() == ()


# --- guards review 7 asked to see proved --------------------------------------------------------------


def test_grounding_on_one_turn_sees_an_ignore_file_change_by_itself(workspace):
    turn = _session(workspace, _Storage()).turn()
    turn._session.listing()
    assert turn.ground("See pkg/a.py.").resolved == ("pkg/a.py",)
    _ignore(workspace, "pkg/\n")
    assert turn.ground("See pkg/a.py.").unresolved == ("pkg/a.py",)  # the same turn, with no tool or new turn between


# --- ADR-039: what each indexed request names as its cacheable prefix ---------------------------------


def test_the_prefix_is_the_request_through_the_map_and_no_further():
    for tools in (True, False):
        prefix = indexed_chat_prefix(repo_map="MAP", tools_enabled=tools)
        text = build_indexed_chat_input(
            "the question",
            workspace_context="PACK",
            conversation_envelope="HISTORY",
            repo_map="MAP",
            index_results="RESULTS",
            tools_enabled=tools,
        )
        assert text.startswith(prefix) and "MAP" in prefix
        assert not any(later in prefix for later in ("HISTORY", "PACK", "RESULTS", "the question"))
    limits = (1, 2, 3)
    prefix = indexed_planner_prefix(repo_map="MAP", tools_enabled=True, evidence_limits=limits)
    text = build_multi_turn_planner_input(
        "THE TASK", planning_turn=2, max_planning_turns=7, remaining_wall_clock_minutes=30, conversation_envelope="HISTORY", initial_workspace_context="PACK",
        evidence_limits=limits, repo_map="MAP", index_results="RESULTS", index_tools_enabled=True,
    )  # fmt: skip
    assert text.startswith(prefix) and "MAP" in prefix
    assert not any(later in prefix for later in ("HISTORY", "PACK", "RESULTS", "THE TASK", "Planning turn"))


class _BoundGateway(_Gateway):
    def __init__(self, replies):
        super().__init__(replies)
        self.bindings: list[Any] = []

    def create_response(self, *, model, input_text, metadata=None, route_binding=None):
        self.bindings.append(route_binding)
        return super().create_response(model=model, input_text=input_text, metadata=metadata)


def _route(tmp_path: Path, cache: str) -> RoutePolicy:
    (tmp_path / "registry").mkdir()
    policy = VERIFIED_POLICY.replace(
        "    route:\n      estimator: half\n", f"    route:\n      prompt_cache: {cache}\n      estimator: half\n", 1
    )
    return RoutePolicy(
        snapshot=verified_snapshot(tmp_path / "registry", policy),
        disclosure_key=disclosure_key(SHARED_SECRET),
        model_id="cn/alpha",
        role="medium",
        output_cap=CAP,
    )


def _bound_run(tmp_path: Path, workspace: Path, mode: ExecutionMode, replies, cache: str = "prefix") -> _BoundGateway:
    route = _route(tmp_path, cache)
    gateway = _BoundGateway(replies)
    packer = _Packer(_session(workspace, _Storage()).turn())
    packer.model_id = "cn/alpha"
    request = AgentRunRequest(run_id="run-1", session_id="s", task="how does it work", execution_mode=mode, workspace_root=workspace)
    AgentRunner(gateway_client=gateway, model="cn/alpha").run(
        request, context_packer=packer, route_binder=route.capture(session_id="s", turn_seq=1, deliver_notice=lambda _notice: True)
    )
    return gateway


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_each_indexed_request_names_the_same_prefix_as_rounds_change_what_follows(tmp_path, workspace, mode):
    gateway = _bound_run(tmp_path, workspace, mode, ["LIST .", "SEARCH more", "REFUSE: done"])
    assert len(gateway.inputs) == 3 and all(binding.cache_prefix_chars for binding in gateway.bindings)
    assert len({text[: binding.cache_prefix_chars] for text, binding in zip(gateway.inputs, gateway.bindings, strict=True)}) == 1
    assert "how does it work" not in gateway.inputs[0][: gateway.bindings[0].cache_prefix_chars]
    assert gateway.inputs[0] != gateway.inputs[1]


def test_withdrawing_the_tools_is_a_new_prefix_and_it_is_still_named(tmp_path, workspace):
    replies = [f"SEARCH round {i}" for i in range(MAX_INDEX_ROUNDS)] + ["Here is what I found."]
    gateway = _bound_run(tmp_path, workspace, ExecutionMode.CHAT, replies)
    assert all(binding.cache_prefix_chars for binding in gateway.bindings)
    prefixes = [text[: binding.cache_prefix_chars] for text, binding in zip(gateway.inputs, gateway.bindings, strict=True)]
    assert len(set(prefixes[:4])) == 1 and prefixes[4] != prefixes[0] and "SEARCH <words>" not in prefixes[4]


def test_an_indexed_request_names_no_prefix_on_a_route_not_approved_for_one(tmp_path, workspace):
    gateway = _bound_run(tmp_path, workspace, ExecutionMode.CHAT, ["An answer."], cache="top_level")
    assert gateway.bindings[0].cache_prefix_chars is None


@pytest.mark.parametrize("mode", [ExecutionMode.CHAT, ExecutionMode.AGENT])
def test_a_turn_without_an_index_names_no_prefix_even_on_a_prefix_route(tmp_path, workspace, mode):
    gateway = _BoundGateway(["REFUSE: done"])
    request = AgentRunRequest(run_id="run-1", session_id="s", task="t", execution_mode=mode, workspace_root=workspace)
    binder = _route(tmp_path, "prefix").capture(session_id="s", turn_seq=1, deliver_notice=lambda _notice: True)
    AgentRunner(gateway_client=gateway, model="cn/alpha").run(request, route_binder=binder)
    assert gateway.bindings[0].cache_prefix_chars is None


def test_an_ambiguous_reference_in_a_turn_is_ranked_by_the_index_s_verified_labels_only(workspace):
    """Plan 12.13 #242: the index's own map ranks the stop; a stale record's label counts for nothing, and the stop stays a stop."""
    for folder, text in (("lib/y", "OLD = 1\n"), ("src/x", "route_timeout = 5\n")):
        (workspace / folder).mkdir(parents=True)
        (workspace / folder / "config.py").write_text(text, encoding="utf-8", newline="\n")
    storage = _Storage(
        [
            _record("y", "lib/y/config.py", "route_timeout", _sha("route_timeout = 1\n")),  # indexed before an edit
            _record("x", "src/x/config.py", "route_timeout", _sha("route_timeout = 5\n")),
        ]
    )
    session = _session(workspace, storage)
    turn = session.turn()  # nothing has read the map yet: a turn assembles before its prompt reads it (found by Task 4's real index)

    result = _assemble(turn, task="where is route_timeout set in config.py")

    assert result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"
    (stop,) = [item for item in result.diagnostics if item.ranked]
    assert [(item.path, item.task_terms, item.verified_current) for item in stop.ranked] == [
        ("src/x/config.py", ("route", "route_timeout", "timeout"), True),
        ("lib/y/config.py", (), False),
    ]
    assert "src/x/config.py (task terms: route, route_timeout, timeout; indexed and current); lib/y/config.py." in result.blocking_message


def test_an_index_turns_exact_retry_is_settled_and_ranked_on_its_own_prompt(workspace):
    """Plan 12.13 Task 4: the same rule on the index's path. The selection text holds the earlier prompt and its stop."""
    for folder in ("lib/y", "src/x"):
        (workspace / folder).mkdir(parents=True)
        (workspace / folder / "config.py").write_text("A = 1\n", encoding="utf-8", newline="\n")
    session = _session(workspace, _Storage([]))
    earlier = "where is route_timeout set in config.py\nWorkspace reference 'config.py' is ambiguous. Candidates, most likely first: lib/y/config.py; src/x/config.py."
    retry = "where is route_timeout set in src/x/config.py"
    settled = _assemble(session.turn(), task=retry, selection_text=f"{retry}\n{earlier}")
    assert settled.blocking_stop_reason is None, settled.blocking_message

    again = "and in config.py?"
    stopped = _assemble(session.turn(), task=again, selection_text=f"{again}\n{earlier}")
    assert stopped.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"  # history's own paths settle nothing


@pytest.mark.parametrize("outcome", ["failed", "rejected", "cancelled"])
def test_an_index_turns_retry_never_requires_a_candidate_only_the_stop_listed(workspace, outcome):
    """Codex round 120, option A, on the index's path: the selection the host builds leaves out a turn's notice unless it completed."""
    from optimus.acp.conversation import ConversationOutcome, ConversationSanitizer, ConversationSanitizerInputs, ConversationTurn
    from optimus.acp.settlement import EffectState
    from optimus.context.adapter import make_history_snapshot
    from optimus.context.assembly import build_selection_text, full_history_view

    for folder, text in (("lib/y", "OLD = 1\n"), ("src/x", "route_timeout = 5\n")):
        (workspace / folder).mkdir(parents=True)
        (workspace / folder / "config.py").write_text(text, encoding="utf-8", newline="\n")
    notice = "Workspace reference 'config.py' is ambiguous. Candidates, most likely first: src/x/config.py; lib/y/config.py."
    records = {
        1: ConversationTurn(
            user_prompt="where is route_timeout set in config.py",
            plan_text="",
            completion_text=notice,
            outcome=ConversationOutcome(outcome),
            effect_state=EffectState.NONE,
        )
    }
    snap = make_history_snapshot(
        session_key="s",
        generation=1,
        records=records,
        approvals={},
        sanitizer=ConversationSanitizer(ConversationSanitizerInputs(known_secrets=(), path_aliases=(), known_pii=())),
    )
    retry = "where is route_timeout set in src/x/config.py"
    session = _session(
        workspace,
        _Storage(
            [
                _record("x", "src/x/config.py", "route_timeout", _sha("route_timeout = 5\n")),
                _record("y", "lib/y/config.py", "OLD", _sha("OLD = 1\n")),
            ]
        ),
    )

    result = _assemble(session.turn(), task=retry, selection_text=build_selection_text(retry, snap, full_history_view(snap)))

    assert result.blocking_stop_reason is None, result.blocking_message
    from optimus.agent.workspace_context import WorkspaceReferenceStatus

    assert [item.candidates[0] for item in result.diagnostics if item.status is WorkspaceReferenceStatus.RESOLVED] == ["src/x/config.py"]


@pytest.mark.parametrize("argument", ["a.py:stream", "NUL", "pkg/a.py.", chr(0x5C) + "rooted.py", "pkg/aux.py", "//./NUL", "/rooted.py"])
@pytest.mark.parametrize("tool", ["OUTLINE", "LIST"])
def test_a_windows_shaped_index_path_is_refused_before_the_tool_runs(workspace, tool, argument):
    """#590: the same path rule as a plan path; the tool is never run on a stream, a device or a second name."""

    class _NeverRun:
        def run(self, tool, argument):
            raise AssertionError("the index tool ran")

    ran = run_index_tools((IndexToolRequest(tool, argument),), _memory(_NeverRun()), _toolbox(workspace))

    assert ran.calls[0].authorization_outcome == "BLOCK"
    assert "Refused: the path is not a plain workspace-relative path" in ran.envelope


# --- #583: an index tool argument holding a control or format character, or over-long, is never a request ----------

ESC, NUL, RLO = chr(0x1B), chr(0x00), chr(0x202E)
UNSAFE_ARGUMENTS = {"esc": f"pkg/a{ESC}[2J.py", "nul": f"pkg/a{NUL}.py", "rlo": f"pkg/a{RLO}yp.py", "too-long": "a" * 4097}
INDEX_TOOLS = ("SEARCH", "OUTLINE", "SYMBOLS", "LIST")


def _unsafe(text: str) -> bool:
    return any(c in text for c in (ESC, NUL, RLO)) or "a" * 4097 in text


@pytest.mark.parametrize("argument", UNSAFE_ARGUMENTS.values(), ids=UNSAFE_ARGUMENTS.keys())
@pytest.mark.parametrize("tool", INDEX_TOOLS)
def test_an_unsafe_index_tool_argument_is_refused_by_the_path_rule(tool, argument):
    for reply in (f"{tool} {argument}", f"LIST .\n{tool} {argument}"):
        with pytest.raises(AgentDirectivePathError, match="^unsafe index tool argument$"):
            parse_index_tool_reply(reply)
    assert parse_index_tool_reply(f"{tool} {argument}\nand some prose") is None  # prose is no request, as before


@pytest.mark.parametrize("argument", UNSAFE_ARGUMENTS.values(), ids=UNSAFE_ARGUMENTS.keys())
@pytest.mark.parametrize("tool", INDEX_TOOLS)
def test_agent_never_runs_or_shows_an_unsafe_index_tool_argument(workspace, tool, argument):
    """It reached the live card title, the call summary, telemetry and the model's next request."""
    gateway = _Gateway([f"{tool} {argument}", "REFUSE: not enough evidence"])
    packer = _Packer(_session(workspace, _Storage()).turn())
    cards: list[tuple[str, ...]] = []
    packer.memory.on_tool = lambda *card: cards.append(card)
    request = AgentRunRequest(
        run_id="run-1", session_id="s", task="change it", execution_mode=ExecutionMode.AGENT, workspace_root=workspace
    )

    result = AgentRunner(gateway_client=gateway, model="m").run(request, context_packer=packer)

    assert result.tool_calls == () and cards == []
    assert len(gateway.inputs) == 2 and not _unsafe(gateway.inputs[1]) and not _unsafe(result.output_text)
    assert "index tool argument" in gateway.inputs[1]  # the fixed notice names the cause


@pytest.mark.parametrize("argument", UNSAFE_ARGUMENTS.values(), ids=UNSAFE_ARGUMENTS.keys())
@pytest.mark.parametrize("tool", INDEX_TOOLS)
def test_chat_never_runs_an_unsafe_index_tool_argument(workspace, tool, argument):
    gateway = _Gateway([f"{tool} {argument}"])
    packer = _Packer(_session(workspace, _Storage()).turn())
    cards: list[tuple[str, ...]] = []
    packer.memory.on_tool = lambda *card: cards.append(card)
    request = AgentRunRequest(run_id="run-1", session_id="s", task="q", execution_mode=ExecutionMode.CHAT, workspace_root=workspace)

    result = AgentRunner(gateway_client=gateway, model="m").run(request, context_packer=packer)

    assert result.tool_calls == () and cards == [] and len(gateway.inputs) == 1
    # Codex review: tool syntax is not an answer, so the refused reply is not shown either.
    assert result.stop_reason == "CHAT_TOOL_ARGUMENT_REFUSED"
    assert result.output_text == CHAT_FAILURE_MESSAGES["CHAT_TOOL_ARGUMENT_REFUSED"] and not _unsafe(result.output_text)


@pytest.mark.parametrize("separator", (chr(0x85), chr(0x0B), chr(0x2028)), ids=("nel", "vt", "line-sep"))
def test_a_batch_line_holding_a_content_separator_runs_no_tool(workspace, separator):
    """Codex review: such a line was dropped like a blank one, so the rest of the batch ran."""
    reply = f"LIST .\nSEARCH a{separator}b"
    assert parse_index_tool_reply(reply) is None
    gateway = _Gateway([reply])
    packer = _Packer(_session(workspace, _Storage()).turn())
    request = AgentRunRequest(run_id="run-1", session_id="s", task="q", execution_mode=ExecutionMode.CHAT, workspace_root=workspace)

    result = AgentRunner(gateway_client=gateway, model="m").run(request, context_packer=packer)

    assert result.tool_calls == () and len(gateway.inputs) == 1


# --- #634: the pack's named files are the whole path, never a competitor of its basename ---------------------------------


@pytest.mark.parametrize("named", ["docs/ops guide.md", "docs/caf" + chr(0xE9) + "/guide.md", "docs/ops" + chr(0x2013) + "guide.md"])
@pytest.mark.parametrize("quote", ["", '"'])
def test_a_spaced_or_non_ascii_path_is_the_packs_required_file_and_its_basename_never_binds_elsewhere(workspace, named, quote):
    for relative, text in ((named, "THE NAMED FILE"), ("other/guide.md", "THE COMPETITOR")):
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text(text + chr(10), encoding="utf-8")

    turn = _session(workspace, _Storage()).turn()
    result = _assemble(turn, task=f"summarize {quote}{named}{quote} please")

    assert result.prioritized_paths == (named,) and "THE NAMED FILE" in result.text and "THE COMPETITOR" not in result.text
    report = turn.ground(f"I read {quote}{named}{quote}.")
    assert report.resolved == (named,) and "guide.md" not in report.resolved


def test_a_whole_path_made_after_the_listing_was_cached_is_still_the_required_file(workspace):
    """Codex review 1, finding 3: the tail "folder/guide.md" is listed, so a decision taken on it would reuse the cached listing."""
    (workspace / "folder").mkdir()
    (workspace / "folder" / "guide.md").write_text("THE COMPETITOR" + chr(10), encoding="utf-8")
    session = _session(workspace, _Storage())
    _assemble(session.turn(), task="explain folder/guide.md")  # caches a listing with folder/guide.md in it
    named = "docs/my folder/guide.md"
    (workspace / named).parent.mkdir(parents=True)
    (workspace / named).write_text("THE NAMED FILE" + chr(10), encoding="utf-8")

    turn = session.turn()
    result = _assemble(turn, task=f"summarize {named}")

    assert result.prioritized_paths == (named,) and "THE NAMED FILE" in result.text
    assert turn.ground(f"I read {named}.").resolved == (named,)


# --- #701: a punctuated path is the pack's required file (assemble) and what an answer cites (ground) ---------------------------


@pytest.mark.parametrize(
    ("named", "decoy"),
    [
        ("New folder (2)/a.py", "a.py"),
        ("a(c)b/x.py", "b/x.py"),
        ("[README.md](/evil.example/x)/a.py", "README.md"),
        ("file (1).txt", "other/file.txt"),
    ],
)
@pytest.mark.parametrize("quote", ["", '"'])
def test_a_punctuated_path_is_the_packs_required_file_and_what_the_answer_cites(workspace, named, decoy, quote):
    for relative, text in ((named, "THE NAMED FILE"), (decoy, "THE DECOY")):
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text(text + chr(10), encoding="utf-8")

    turn = _session(workspace, _Storage())
    turn = turn.turn()
    result = _assemble(turn, task=f"summarize {quote}{named}{quote} please")

    assert result.prioritized_paths == (named,) and "THE NAMED FILE" in result.text
    report = turn.ground(f"I read {quote}{named}{quote}.")
    assert report.resolved == (named,) and decoy not in report.resolved


def test_known_limit_1_an_answer_citing_a_name_not_in_the_listing_reads_as_main(workspace):
    """#701 known limit 1: a named path that is not in the listing is read as main reads it, tail included."""
    (workspace / "b").mkdir()
    (workspace / "b" / "x.py").write_text("THE DECOY" + chr(10), encoding="utf-8")

    report = _session(workspace, _Storage()).turn().ground("I read a(c)b/x.py.")

    assert report.resolved == ("b/x.py",)


def test_known_limit_2_a_punctuated_file_newer_than_a_warm_listing_reads_as_main_until_it_refreshes(workspace):
    """#701 known limit 2: the cached listing holds the tail and not the new whole name, so the text is read as main reads it."""
    (workspace / "b").mkdir()
    (workspace / "b" / "x.py").write_text("THE DECOY" + chr(10), encoding="utf-8")
    session = _session(workspace, _Storage())
    _assemble(session.turn(), task="explain b/x.py")  # caches a listing with b/x.py in it
    named = "a(c)b/x.py"
    (workspace / named).parent.mkdir(parents=True)
    (workspace / named).write_text("THE NAMED FILE" + chr(10), encoding="utf-8")

    stale = _assemble(session.turn(), task=f"summarize {named}")
    fresh = _assemble(session.turn(), task=f"summarize {named} and other.py")  # a bare name refreshes the listing, as on main

    assert stale.prioritized_paths == ("b/x.py",)
    assert named in fresh.prioritized_paths and "b/x.py" not in fresh.prioritized_paths


def test_grounding_anchors_a_punctuated_basename_on_the_listing_and_keeps_a_whole_name_after_many_unknown_paths(workspace):
    """#701: a bare punctuated name and a whole spaced one, far into a long answer."""
    for relative, text in (
        ("pkg/a,b.py", "THE NAMED FILE"),
        ("b.py", "THE DECOY"),
        ("docs/old name,part/x.py", "WHOLE"),
        ("part/x.py", "TAIL"),
    ):
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text(text + chr(10), encoding="utf-8")
    junk = "docs/(missing).py " * 300

    report = _session(workspace, _Storage()).turn().ground(f"I read a,b.py and{chr(10)}{junk}{chr(10)}docs/old name,part/x.py.")

    assert "pkg/a,b.py" in report.resolved and "b.py" not in report.resolved
    assert "docs/old name,part/x.py" in report.resolved and "part/x.py" not in report.resolved


@pytest.mark.parametrize("quote", ["", '"'])
def test_a_punctuated_basename_added_after_the_listing_was_cached_is_ambiguous_in_both_callers(workspace, quote):
    """Codex #701 review 2, finding 3: the cached listing must not decide that a bare punctuated name has one owner."""
    (workspace / "pkg").mkdir(exist_ok=True)
    (workspace / "pkg" / "a (1).py").write_text("one" + chr(10), encoding="utf-8")
    session = _session(workspace, _Storage())
    _assemble(session.turn(), task="explain pkg/a (1).py")  # caches a listing with only pkg/a (1).py
    (workspace / "other").mkdir(exist_ok=True)
    (workspace / "other" / "a (1).py").write_text("two" + chr(10), encoding="utf-8")

    turn = session.turn()
    result = _assemble(turn, task=f"explain {quote}a (1).py{quote}")

    assert result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"
    assert "a (1).py" in turn.ground(f"I read {quote}a (1).py{quote}.").ambiguous


def test_grounding_keeps_a_file_named_before_many_unknown_paths(workspace):
    """#701: many unknown spaced paths after it never cost a named file."""
    (workspace / "docs").mkdir()
    (workspace / "docs" / "real (1).py").write_text("x" + chr(10), encoding="utf-8")

    report = (
        _session(workspace, _Storage()).turn().ground("I read docs/intro then docs/real (1).py." + chr(10) + "docs/(missing).py " * 300)
    )

    assert "docs/real (1).py" in report.resolved


def test_assembly_with_a_warm_tail_listing_reads_a_new_spaced_whole_name_from_the_disk(workspace):
    """#634's disk reading still finds a new whole spaced name the warm listing lacks, after many unknown paths."""
    (workspace / "part").mkdir()
    (workspace / "part" / "x.py").write_text("THE DECOY" + chr(10), encoding="utf-8")
    session = _session(workspace, _Storage())
    _assemble(session.turn(), task="explain part/x.py")
    named = "docs/old name,part/x.py"
    (workspace / named).parent.mkdir(parents=True)
    (workspace / named).write_text("THE NAMED FILE" + chr(10), encoding="utf-8")

    result = _assemble(session.turn(), task="docs/(missing).py " * 300 + chr(10) + f"summarize {named}")

    assert "part/x.py" not in result.prioritized_paths


def test_the_exact_punctuated_path_settles_a_history_ambiguity_on_the_index_path(workspace):
    """#701: ranking reads the person's prompt with the same listing as the first pass, so the exact literal name settles it."""
    named = "[README.md](/evil.example/x)/a.py"
    for relative in (named, "a.py"):
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text(relative + chr(10), encoding="utf-8")
    prompt = f'Explain "{named}"'

    result = _assemble(_session(workspace, _Storage()).turn(), task=prompt, selection_text=f"Explain a.py{chr(10)}{prompt}")

    assert result.blocking_stop_reason is None and named in result.prioritized_paths


def test_grounding_never_reports_a_name_resolution_refuses_by_name(workspace, monkeypatch):
    """Codex #701 verification check, F5: a listed POSIX name Windows would read as a device (aux) is refused by resolution, so grounding
    does not call it read. The listing stands in for the file, which Windows cannot hold."""
    session = _session(workspace, _Storage())
    monkeypatch.setattr(session, "listing_for", lambda _references: ["docs(old)/aux.py", "pkg/a.py"])

    report = session.turn().ground("I read docs(old)/aux.py and pkg/a.py.")

    assert "docs(old)/aux.py" not in report.resolved and "pkg/a.py" in report.resolved


def test_required_overflow_names_the_file_that_alone_exceeds_the_budget(workspace):
    (workspace / "big.txt").write_text("x" * 200, encoding="utf-8")
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain notes.md and big.txt", usable=400)
    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert "big.txt" in result.blocking_message
    assert "notes.md" not in result.blocking_message
    assert [(item.reference, item.status.value) for item in result.diagnostics] == [("notes.md", "resolved"), ("big.txt", "too_large")]


def test_required_overflow_reports_when_files_only_exceed_budget_together(workspace):
    (workspace / "one.txt").write_text("x" * 30, encoding="utf-8")
    (workspace / "two.txt").write_text("y" * 30, encoding="utf-8")
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain one.txt and two.txt", usable=400)
    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert "together" in result.blocking_message
    assert all(item.status.value != "too_large" for item in result.diagnostics)


def test_required_overflow_uses_full_individual_framing_with_nonadditive_estimator():
    from context_engine.context_pack import assemble_pack

    def estimate(text):
        assert text.startswith("--- required files ---\n")
        return 101 if "--- big.txt ---" in text else 1

    pack = assemble_pack(
        required=("small.txt", "big.txt"),
        ranked=(),
        read=lambda path: b"body",
        estimate=estimate,
        budget_tokens=100,
    )
    assert pack.required_overflow
    assert pack.oversized_required == ("big.txt",)


def test_unreadable_required_file_is_not_misreported_as_budget_overflow(workspace):
    (workspace / "bad.txt").write_bytes(b"\xff")
    (workspace / "big.txt").write_text("x" * 200, encoding="utf-8")
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain bad.txt and big.txt", usable=400)
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert "bad.txt" in result.blocking_message


def test_required_overflow_names_first_individually_oversized_file(workspace):
    (workspace / "one.txt").write_text("x" * 200, encoding="utf-8")
    (workspace / "two.txt").write_text("y" * 210, encoding="utf-8")
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain one.txt and two.txt", usable=400)
    assert "one.txt" in result.blocking_message
    assert [(item.reference, item.status.value) for item in result.diagnostics] == [("one.txt", "too_large"), ("two.txt", "resolved")]


def test_agent_receives_both_sizes_when_required_files_only_overflow_together(workspace):
    (workspace / "one.txt").write_text("x" * 30, encoding="utf-8")
    (workspace / "two.txt").write_text("y" * 30, encoding="utf-8")
    gateway = _Gateway(["REFUSE: cannot proceed"])
    packer = _Packer(_session(workspace, _Storage()).turn())
    packer.usable_input_tokens = 400
    request = AgentRunRequest(
        run_id="run-1", session_id="s", task="explain one.txt and two.txt", execution_mode=ExecutionMode.AGENT, workspace_root=workspace
    )
    AgentRunner(gateway_client=gateway, model="m").run(request, context_packer=packer)
    assert len(gateway.inputs) == 1
    assert "one.txt: size 30 bytes" in gateway.inputs[0]
    assert "two.txt: size 30 bytes" in gateway.inputs[0]


def test_secret_path_count_matches_only_its_completed_publication_and_branch(workspace):
    pause_rebuild = threading.Event()
    rebuilding = threading.Event()
    resume_rebuild = threading.Event()

    class Publishing(_Storage):
        generation = 0
        published: dict[str, Any] | None = None

        def call(self, op, **fields):
            if op == "generation":
                if fields["action"] == "open" and pause_rebuild.is_set():
                    rebuilding.set()
                    assert resume_rebuild.wait(10)
                if fields["action"] == "begin":
                    self.generation += 1
                    return {"epoch": self.generation}
                if fields["action"] == "publish":
                    self.published = {key: fields[key] for key in ("epoch", "revision", "coverage")}
                return {"current": self.published}
            if op == "lease":
                return {"token": 1}
            if op == "coverage":
                return {"current": self.published}
            return super().call(op, **fields)

    storage = Publishing()
    session = _session(workspace, storage)
    session._embedder_for = lambda: SimpleNamespace(identity="unit", dimensions=1, embed=lambda texts: [bytes(4)] * len(texts))
    assert "not measured" in session.status()
    session.start()
    try:
        _until(lambda: "1 path contains a credential-like name" in session.status())
        result = _assemble(session.turn())
        assert "2 of 2 eligible files" in result.text
        assert result.secret_path_exclusions == 1
        assert "1 path contains a credential-like name" in result.text
        assert ".env" not in result.text

        ready_status = session.status()
        pause_rebuild.set()
        session.request_pass(("pkg/a.py",))
        assert rebuilding.wait(10)
        assert session.status() == ready_status, "the same published generation still has its measurement during a rebuild"
    finally:
        resume_rebuild.set()
        session.close()

    assert storage.published is not None
    generation = dict(storage.published)
    storage.published = {**generation, "epoch": generation["epoch"] + 1}
    assert "not measured" in session.status()
    storage.published = {**generation, "revision": "a" * 64}
    assert "not measured" in session.status()
    storage.published = {**generation, "coverage": {**generation["coverage"], "complete": False}}
    assert "not measured" in session.status()
    storage.published = generation
    session._branch_of = lambda root: "other-branch"
    assert "not measured" in session.status()


def test_java_token_guarded_outline_uses_the_file_exception_but_list_keeps_the_directory_guard(workspace):
    parent = "module/src/main/java/org/example"
    java = f"{parent}/token/TokenFixture.java"
    blocked = f"{parent}/token/PrivateNotes.md"
    target = workspace / java
    target.parent.mkdir(parents=True)
    target.write_bytes(b"class TokenFixture {}\n")
    (workspace / blocked).write_bytes(b"protected_body_fixture\n")
    memory = _memory(_tools(workspace, _Storage()))
    requests = (
        IndexToolRequest("OUTLINE", java),
        IndexToolRequest("LIST", parent),
        IndexToolRequest("LIST", f"{parent}/token"),
        IndexToolRequest("OUTLINE", blocked),
    )

    result = run_index_tools(requests, memory, _toolbox(workspace))

    assert [call.authorization_outcome for call in result.calls] == ["ALLOW", "ALLOW", "BLOCK", "BLOCK"]
    outline, parent_list, token_list, denied = (block.text for block in result.blocks)
    assert "language java" in outline and "TokenFixture" in outline
    assert "token/ (1 files)" in parent_list and "PrivateNotes.md" not in parent_list
    assert "Refused:" in token_list and "TokenFixture" not in token_list
    assert "Refused:" in denied and "protected_body_fixture" not in denied
