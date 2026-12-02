"""#555 on the context index's path: the same calls as the ordinary path, each main's own `MemoryTurn` preparation. A reference only
earlier turns made never stops the turn, and the model is told nothing new; what was dropped is returned for the person's notice and
/why. The index's cancellation is checked before each extra call."""

from __future__ import annotations

from pathlib import Path

from tests.unit.context.test_memory_tools_and_turns import _assemble, _session, _Storage
from tests.unit.context.test_memory_tools_and_turns import workspace as workspace  # noqa: F401 - the shared fixture

NL = chr(10)
NOTE = "named in earlier messages"


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline=NL)


def _omitted(result) -> list[tuple[str, str]]:
    return [(item.reference, item.reason) for item in result.history_omissions]


def test_an_earlier_too_large_file_is_dropped_alone_and_the_prompts_file_is_attached(workspace):
    _write(workspace, "big.txt", "x" * 60_000)
    result = _assemble(
        _session(workspace, _Storage()).turn(), task="explain pkg/a.py", selection_text=f"explain big.txt and notes.md{NL}explain pkg/a.py"
    )
    assert result.blocking_stop_reason is None
    assert result.prioritized_paths == ("pkg/a.py", "notes.md")  # N1: the earlier file that fits stays
    assert _omitted(result) == [("big.txt", "too_large")] and NOTE not in result.text


def test_an_earlier_ambiguous_name_is_never_a_stop_and_names_nothing(workspace):
    for folder in ("one", "two"):
        _write(workspace, f"{folder}/x.py", "X = 1" + NL)
    result = _assemble(_session(workspace, _Storage()).turn(), task="what now?", selection_text=f"explain x.py{NL}what now?")
    assert result.blocking_stop_reason is None and result.prioritized_paths == ()
    assert _omitted(result) == [("x.py", "ambiguous")] and "one/x.py" not in result.text and NOTE not in result.text


def test_the_prompts_own_too_large_file_still_stops_whatever_history_holds(workspace):
    _write(workspace, "big.txt", "x" * 60_000)
    for folder in ("one", "two"):
        _write(workspace, f"{folder}/x.py", "X = 1" + NL)
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain big.txt", selection_text=f"explain x.py{NL}explain big.txt")
    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"


def test_earlier_files_that_fit_alone_but_not_together_leave_the_prompt_alone(workspace):
    """Aggregate overflow of earlier files that each fit: step 4, a fresh thread's turn (the accepted coarseness)."""
    _write(workspace, "h1.py", "#" * 4_000)
    _write(workspace, "h2.py", "#" * 4_000)
    result = _assemble(
        _session(workspace, _Storage()).turn(),
        task="explain pkg/a.py",
        selection_text=f"compare h1.py and h2.py{NL}explain pkg/a.py",
        usable=20_000,
    )
    assert result.blocking_stop_reason is None and result.prioritized_paths == ("pkg/a.py",)
    assert _omitted(result) == [("h1.py", "not_attached"), ("h2.py", "not_attached")]


def test_an_earlier_secret_is_never_named(workspace):
    result = _assemble(_session(workspace, _Storage()).turn(), task="explain pkg/a.py", selection_text=f"show me .env{NL}explain pkg/a.py")
    assert result.blocking_stop_reason is None and ".env" not in result.text and _omitted(result) == [(".env", "not_readable")]


def test_cancelled_work_makes_no_extra_call(workspace):
    for folder in ("one", "two"):
        _write(workspace, f"{folder}/x.py", "X = 1" + NL)
    turn = _session(workspace, _Storage()).turn()
    calls: list[int] = []
    real = turn._prepare  # noqa: SLF001
    turn._prepare = lambda *args, **kwargs: calls.append(1) or real(*args, **kwargs)  # noqa: SLF001
    turn._cancelled = lambda: True  # noqa: SLF001
    result = _assemble(turn, task="what now?", selection_text=f"explain x.py{NL}what now?")
    assert calls == [1] and result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"  # main's own call only; the turn is discarded


# --- Codex shape round 1 --------------------------------------------------------------------------------------------------


def test_an_index_that_does_not_answer_leaves_recovery_to_todays_selection_once(workspace):
    """F3: main's call stops before retrieval, so the first retry finds the index silent; today's selection then does #555 itself,
    and nothing retries around it."""
    for folder in ("one", "two"):
        _write(workspace, f"{folder}/x.py", "X = 1" + NL)
    turn = _session(workspace, _Storage(current=False)).turn()
    calls: list[int] = []
    real = turn._prepare  # noqa: SLF001
    turn._prepare = lambda *args, **kwargs: calls.append(1) or real(*args, **kwargs)  # noqa: SLF001
    result = _assemble(turn, task="explain pkg/a.py", selection_text=f"explain x.py{NL}explain pkg/a.py")
    assert result.blocking_stop_reason is None and calls == [1, 1] and _omitted(result) == [("x.py", "ambiguous")]


def test_the_prompt_only_retry_queries_with_the_prompt_alone(workspace):
    """F4: step 3 is a fresh thread's turn, so its retrieval reads the prompt, never the earlier turns' terms."""
    _write(workspace, "h1.py", "#" * 4_000)
    _write(workspace, "h2.py", "#" * 4_000)
    turn = _session(workspace, _Storage()).turn()
    queries: list[str] = []
    real = turn._retrieve  # noqa: SLF001
    turn._retrieve = lambda text, *args, **kwargs: queries.append(text) or real(text, *args, **kwargs)  # noqa: SLF001
    _assemble(turn, task="explain pkg/a.py", selection_text=f"compare h1.py and h2.py{NL}explain pkg/a.py", usable=20_000)
    assert queries[-1] == "explain pkg/a.py" and queries[0] != queries[-1]


def test_an_earlier_file_unreadable_now_is_dropped_alone_and_the_healthy_one_stays(workspace, monkeypatch):
    """F7: a read refusal after listing costs only that file."""
    _write(workspace, "gone.py", "G = 1" + NL)
    turn = _session(workspace, _Storage()).turn()
    real = turn._read  # noqa: SLF001
    monkeypatch.setattr(turn, "_read", lambda path: None if path == "gone.py" else real(path))
    result = _assemble(turn, task="explain pkg/a.py", selection_text=f"see gone.py and notes.md{NL}explain pkg/a.py")
    assert result.blocking_stop_reason is None and result.prioritized_paths == ("pkg/a.py", "notes.md")
    assert _omitted(result) == [("gone.py", "not_readable")]


def test_an_index_silent_on_the_last_retry_keeps_what_was_dropped(workspace):
    """Codex re-verify, finding 4: what was dropped is known before any pack, so a silent index cannot lose it."""
    from context_engine.retrieval import Retrieval

    _write(workspace, "h1.py", "#" * 4_000)
    _write(workspace, "h2.py", "#" * 4_000)
    turn = _session(workspace, _Storage()).turn()
    real = turn._retrieve  # noqa: SLF001
    seen: list[int] = []

    def retrieve(*args, **kwargs):
        seen.append(1)
        return (Retrieval("unavailable"), None) if len(seen) == 2 else real(*args, **kwargs)  # main's call answers; the last retry does not

    turn._retrieve = retrieve  # noqa: SLF001
    result = _assemble(turn, task="explain pkg/a.py", selection_text=f"compare h1.py and h2.py{NL}explain pkg/a.py", usable=20_000)
    assert len(seen) == 2 and result.blocking_stop_reason is None
    assert _omitted(result) == [("h1.py", "not_attached"), ("h2.py", "not_attached")]


# --- Plan 12.15 composition (merge of 97fd0f2) -------------------------------------------------------------------------------


def test_a_fit_retry_onto_the_legacy_pack_keeps_what_was_dropped_for_why(workspace):
    """A step-2 pack that grew past the legacy one: when it does not fit the route, AttachedTurn swaps in the legacy context from the
    same preparation, and /why reads that context. It must still say which earlier reference was dropped."""
    from optimus.context.context_budget import BudgetPolicy
    from tests.unit.tools.test_plan12_memory_m2b_production_bytes import LOADER, TASK, _records, _SymbolsOnly

    (workspace / "pkg" / "b.py").write_text(LOADER, encoding="utf-8", newline=NL)
    for folder in ("one", "two"):
        _write(workspace, f"{folder}/x.py", "X = 1" + NL)
    turn = _session(workspace, _SymbolsOnly(_records())).turn()
    result = turn.assemble(
        run_id="run-1",
        task=TASK,
        selection_text=f"explain x.py{NL}{TASK}",
        model_id="m",
        estimate=len,
        usable_input_tokens=50_000,
        pack_budget=BudgetPolicy("model-aware", 1_500, 1_200, 150),
    )
    assert result.blocking_stop_reason is None and result.fallback_text is not None, "step 2 answered with a pack that grew"
    assert _omitted(result) == [("x.py", "ambiguous")]
    legacy = turn.record_fit_retry()
    assert legacy is not None and legacy.text == result.fallback_text
    assert _omitted(legacy) == [("x.py", "ambiguous")], "the legacy context /why reads after a fit retry keeps the omission"


# --- Codex delta round on the 97fd0f2 merge: the step-2 query ---------------------------------------------------------------

WIDGET = "def retired_widget():" + NL + "    return 'old'" + NL


class _ByTerm(_Storage):
    """Lexical search finds `old/retired_widget.py` only when the query carries that name; the catalogue omits it, so recency cannot."""

    def call(self, op, **fields):
        if fields.get("mode") == "lexical":
            self.calls.append((op, fields))
            return {"records": [record for record in self.records if any("retired" in term for term in fields["terms"])]}
        if op == "catalogue":
            return {"files": [], "cursor": None}
        return super().call(op, **fields)


def _widget_turn(workspace, task: str):
    """A session whose catalogue this thread has already read (one earlier turn), so the scope line's channel notes are pinned too."""
    from tests.unit.context.test_memory_tools_and_turns import _record, _sha
    from tests.unit.tools.test_plan12_memory_m2b_production_bytes import LOADER

    _write(workspace, "pkg/b.py", LOADER)  # the prompt names `Loader`: optional evidence both turns find, so the model-aware pack grows
    for folder in ("old", "new"):
        _write(workspace, f"{folder}/retired_widget.py", WIDGET)
    session = _session(
        workspace,
        _ByTerm(
            [
                _record("w", "old/retired_widget.py", "retired_widget", _sha(WIDGET), lines=(1, 2), signature="def retired_widget():"),
                _record("y", "pkg/b.py", "Loader", _sha(LOADER), lines=(1, 3), signature="class Loader:"),
            ]
        ),
    )
    session.turn().assemble(run_id="warm", task=task, selection_text=task, model_id="m", estimate=len, usable_input_tokens=50_000)
    return session.turn()


def _rows(turn) -> list[dict]:
    return turn.manifest["selected"]


def test_a_dropped_earlier_name_never_retrieves_evidence_a_fresh_thread_would_not(workspace):
    """Codex delta round (97fd0f2), I3: step 2 queries with the prompt alone, as a fresh thread naming the same files would. On the
    model-aware route the grown pack and its legacy pack both equal a fresh preparation, text and manifest rows; the other route is
    pinned with it; and /why's rows never name the excerpt only the dropped name found."""
    from optimus.context.context_budget import BudgetPolicy

    task = "Explain how pkg/a.py relates to `Loader`."
    earlier = f"explain retired_widget.py{NL}{task}"
    for policy in (BudgetPolicy("model-aware", 1_500, 1_200, 150), None):
        retried, fresh = _widget_turn(workspace, task), _widget_turn(workspace, task)
        got = retried.assemble(
            run_id="run-1", task=task, selection_text=earlier, model_id="m", estimate=len, usable_input_tokens=50_000, pack_budget=policy
        )
        want = fresh.assemble(
            run_id="run-2", task=task, selection_text=task, model_id="m", estimate=len, usable_input_tokens=50_000, pack_budget=policy
        )
        assert got.blocking_stop_reason is None and _omitted(got) == [("retired_widget.py", "ambiguous")], policy
        assert got.prioritized_paths == want.prioritized_paths == ("pkg/a.py",), policy
        assert got.text == want.text and got.fallback_text == want.fallback_text and _rows(retried) == _rows(fresh), policy
        assert "retired_widget" not in got.text and all(row["path"] != "old/retired_widget.py" for row in _rows(retried)), policy
        assert any(row["path"] == "pkg/b.py" for row in _rows(retried)) and (got.fallback_text is not None) is (policy is not None), policy
        if policy is not None:
            legacy, fresh_legacy = retried.record_fit_retry(), fresh.record_fit_retry()
            assert legacy is not None and fresh_legacy is not None and legacy.text == fresh_legacy.text and _rows(retried) == _rows(fresh)
            assert _omitted(legacy) == [("retired_widget.py", "ambiguous")]
