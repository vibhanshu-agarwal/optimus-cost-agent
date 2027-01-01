import hashlib
import os
import sys
from pathlib import Path

import pytest

from optimus.acp import launch_audit
from optimus.acp.conversation import ConversationOutcome, ConversationSanitizer, ConversationSanitizerInputs, ConversationState
from optimus.acp.debug_trace import DEFAULT_DEBUG_LOG_RELATIVE_PATH
from optimus.acp.operator_paths import resolve_operator_paths
from optimus.acp.settlement import EffectState
from optimus.agent import workspace_context
from optimus.agent.edits import edit_failure_text
from optimus.agent.workspace_context import (
    WorkspaceReferenceDiagnostic,
    WorkspaceReferenceStatus,
    assemble_workspace_context_for_prompt,
    gather_workspace_context_for_prompt,
)
from optimus.guardrails import file_policy
from optimus.telemetry.jsonl import DEFAULT_TELEMETRY_DIRNAME


def test_task_aware_context_includes_explicit_path_ahead_of_alphabetical_filler(tmp_path):
    filler = tmp_path / "a-filler.txt"
    filler.write_text("x" * 900, encoding="utf-8")
    target = tmp_path / "reports" / "fixture" / "example.py"
    target.parent.mkdir(parents=True)
    target.write_text("def answer():\n    return 42\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Add a docstring to reports/fixture/example.py",
        max_total_bytes=600,
    )

    assert "--- reports/fixture/example.py ---" in result.text
    assert "def answer():" in result.text
    assert result.prioritized_paths == ("reports/fixture/example.py",)


def test_unique_basename_is_resolved(tmp_path):
    target = tmp_path / "src" / "example.py"
    target.parent.mkdir(parents=True)
    target.write_text("ok\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Update example.py")

    diagnostic = result.diagnostics[0]
    assert diagnostic.status is WorkspaceReferenceStatus.RESOLVED
    assert diagnostic.candidates == ("src/example.py",)
    assert result.prioritized_paths == ("src/example.py",)


def test_ambiguous_basename_returns_sorted_candidates_and_blocking_reason(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "example.py").write_text("a\n", encoding="utf-8")
    (tmp_path / "b" / "example.py").write_text("b\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Update example.py")

    assert result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"
    assert result.diagnostics == (
        WorkspaceReferenceDiagnostic(
            reference="example.py",
            status=WorkspaceReferenceStatus.AMBIGUOUS,
            candidates=("a/example.py", "b/example.py"),
            ranked=(workspace_context.RankedCandidate("a/example.py"), workspace_context.RankedCandidate("b/example.py")),
        ),
    )
    assert "Retry with one exact workspace-relative path" in result.blocking_message


def test_missing_explicit_path_is_non_blocking_for_file_creation(tmp_path):
    result = assemble_workspace_context_for_prompt(tmp_path, task="Create new/module.py")

    diagnostic = result.diagnostics[0]
    assert diagnostic.status is WorkspaceReferenceStatus.NOT_FOUND
    assert diagnostic.candidates == ()
    assert result.blocking_stop_reason is None


def test_reference_followed_by_sentence_period_is_extracted(tmp_path):
    target = tmp_path / "reports" / "x" / "example.py"
    target.parent.mkdir(parents=True)
    target.write_text("ok\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Please edit reports/x/example.py.",
    )

    diagnostic = result.diagnostics[0]
    assert diagnostic.reference == "reports/x/example.py"
    assert result.prioritized_paths == ("reports/x/example.py",)


def test_dot_prefixed_relative_reference_is_normalized(tmp_path):
    (tmp_path / "example.py").write_text("ok\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Edit ./example.py")

    assert result.prioritized_paths == ("example.py",)


def test_nonexistent_path_inside_skip_directory_is_not_readable(tmp_path):
    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Create .venv/new.py and node_modules/new.js",
    )

    assert {item.reference for item in result.diagnostics} == {".venv/new.py", "node_modules/new.js"}
    assert all(item.status is WorkspaceReferenceStatus.NOT_READABLE for item in result.diagnostics)
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert ".venv/new.py" in result.blocking_message
    assert "node_modules/new.js" not in result.blocking_message


def test_mixed_ambiguous_and_not_readable_resolves_all_diagnostics(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "example.py").write_text("a\n", encoding="utf-8")
    (tmp_path / "b" / "example.py").write_text("b\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Update example.py and create .venv/new.py",
    )

    assert len(result.diagnostics) == 2
    assert result.diagnostics[0].reference == "example.py"
    assert result.diagnostics[0].status is WorkspaceReferenceStatus.AMBIGUOUS
    assert result.diagnostics[1].reference == ".venv/new.py"
    assert result.diagnostics[1].status is WorkspaceReferenceStatus.NOT_READABLE
    assert result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"
    assert "example.py" in result.blocking_message
    assert ".venv/new.py" not in result.blocking_message


def test_absolute_and_parent_traversal_tokens_are_not_prioritized(tmp_path):
    (tmp_path / "inside.py").write_text("ok\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task=r"Edit C:\temp\outside.py and ../outside.py",
    )

    assert result.prioritized_paths == ()
    assert all("outside.py" not in candidate for item in result.diagnostics for candidate in item.candidates)


def test_explicit_binary_or_directory_reference_is_not_readable(tmp_path):
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    package_dir = tmp_path / "package.py"
    package_dir.mkdir()

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Inspect image.png and package.py",
    )

    assert {item.reference for item in result.diagnostics} == {"image.png", "package.py"}
    assert all(item.status is WorkspaceReferenceStatus.NOT_READABLE for item in result.diagnostics)
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"


def test_repeated_reference_is_deduplicated_in_first_mention_order(tmp_path):
    (tmp_path / "a.py").write_text("a\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("b\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Edit b.py then a.py and b.py again")

    assert result.prioritized_paths == ("b.py", "a.py")


def test_priority_file_is_complete_and_precedes_filler(tmp_path):
    (tmp_path / "filler.txt").write_text("FILLER_SENTINEL\n" + "y" * 400, encoding="utf-8")
    (tmp_path / "target.py").write_text("PRIORITY_SENTINEL_COMPLETE\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Edit target.py",
        max_total_bytes=600,
    )

    target_index = result.text.index("--- target.py ---")
    filler_index = result.text.index("--- filler.txt ---")
    assert target_index < filler_index
    assert "PRIORITY_SENTINEL_COMPLETE" in result.text


def test_two_referenced_files_follow_task_mention_order(tmp_path):
    (tmp_path / "a.py").write_text("CONTENT_A\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("CONTENT_B\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Edit b.py then a.py")

    b_index = result.text.index("--- b.py ---")
    a_index = result.text.index("--- a.py ---")
    assert b_index < a_index
    assert "CONTENT_B" in result.text
    assert "CONTENT_A" in result.text


def test_oversized_priority_file_blocks_without_partial_content(tmp_path):
    (tmp_path / "large.py").write_text("x" * 700, encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Edit large.py",
        max_total_bytes=600,
    )

    assert result.text == ""
    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert result.diagnostics[0].status is WorkspaceReferenceStatus.TOO_LARGE
    assert "partial" not in result.blocking_message.lower()


def test_combined_priority_files_over_budget_blocks_instead_of_partial_pack(tmp_path):
    (tmp_path / "a.py").write_text("a" * 200, encoding="utf-8")
    (tmp_path / "b.py").write_text("b" * 200, encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Edit a.py and b.py",
        max_total_bytes=350,
    )

    assert result.text == ""
    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert all(item.status is WorkspaceReferenceStatus.RESOLVED for item in result.diagnostics)
    assert "together" in result.blocking_message


@pytest.mark.parametrize("task", ["Edit small.py and large.py", "Edit large.py and small.py"])
def test_oversized_file_is_identified_independent_of_reference_order(tmp_path, task):
    (tmp_path / "small.py").write_text("x", encoding="utf-8")
    (tmp_path / "large.py").write_text("é" * 300, encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task=task, max_total_bytes=600)

    assert result.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert [(item.reference, item.status) for item in result.diagnostics if item.status is WorkspaceReferenceStatus.TOO_LARGE] == [
        ("large.py", WorkspaceReferenceStatus.TOO_LARGE)
    ]
    assert "large.py" in result.blocking_message and "small.py" not in result.blocking_message


def test_filler_remains_alphabetical_after_priority_files(tmp_path):
    (tmp_path / "z-priority.py").write_text("priority\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("aaa\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("bbb\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Edit z-priority.py")

    priority_index = result.text.index("--- z-priority.py ---")
    a_index = result.text.index("--- a.txt ---")
    b_index = result.text.index("--- b.txt ---")
    assert priority_index < a_index < b_index


def test_result_never_exceeds_max_total_bytes_in_utf8(tmp_path):
    (tmp_path / "emoji.py").write_text("☺" * 300, encoding="utf-8")
    (tmp_path / "ascii.py").write_text("a" * 300, encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Edit emoji.py",
        max_total_bytes=400,
    )

    assert result.used_bytes == len(result.text.encode("utf-8"))
    assert result.used_bytes <= 400


def test_legacy_gather_wrapper_preserves_string_api(tmp_path):
    large = "x" * 500
    (tmp_path / "a.py").write_text(large, encoding="utf-8")
    (tmp_path / "b.py").write_text(large, encoding="utf-8")
    (tmp_path / "c.py").write_text(large, encoding="utf-8")

    context = gather_workspace_context_for_prompt(tmp_path, max_total_bytes=600)

    assert isinstance(context, str)
    assert "--- a.py ---" in context
    assert "--- omitted (size cap):" in context
    assert "b.py" in context
    assert "c.py" in context
    assert "--- c.py ---" not in context


def test_filler_only_path_returns_content_without_silent_empty_result(tmp_path):
    (tmp_path / "a.py").write_text("aa\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("bb\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="", max_total_bytes=92)

    assert result.text != ""
    assert result.used_bytes > 0
    assert result.blocking_stop_reason is None
    assert result.used_bytes <= 92


def test_small_priority_file_not_blamed_when_filler_names_dominate_budget(tmp_path):
    (tmp_path / "target.py").write_text("ok\n", encoding="utf-8")
    for index in range(15):
        (tmp_path / f"filler-{index:02d}.txt").write_text("x\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(
        tmp_path,
        task="Edit target.py",
        max_total_bytes=120,
    )

    assert result.blocking_stop_reason is None
    assert "--- target.py ---" in result.text
    assert result.used_bytes <= 120


def test_large_omission_marker_renders_only_the_fitting_utf8_prefix(monkeypatch):
    candidates = ["a.py", "é🌿 (old).py", *(f"module-{index:04d}.py" for index in range(1300))]
    fitting = "--- omitted (size cap): a.py, é🌿 (old).py ---"
    size = len(fitting.encode("utf-8"))
    original_line = workspace_context._truncation_line
    rendered = []

    def render(names):
        rendered.append(len(names))
        return original_line(names)

    monkeypatch.setattr(workspace_context, "_truncation_line", render)

    assert workspace_context._truncation_line_fitting_budget(7, 8 + size, needs_separator=True, omitted_candidates=candidates) == (
        fitting,
        candidates[:2],
    )
    assert workspace_context._truncation_line_fitting_budget(7, 7 + size, needs_separator=True, omitted_candidates=candidates) == (
        "--- omitted (size cap): a.py ---",
        candidates[:1],
    )
    assert (len(rendered), max(rendered)) == (2, 2)


def test_omission_marker_preserves_invalid_utf8_name_handling():
    candidates = ["a.py", "invalid-\udcff.py"]
    with pytest.raises(UnicodeEncodeError):
        workspace_context._truncation_line_fitting_budget(0, 32, needs_separator=False, omitted_candidates=candidates)
    assert workspace_context._truncation_line_fitting_budget(0, 0, needs_separator=False, omitted_candidates=candidates) == ("", [])


def test_gather_workspace_context_includes_text_files(tmp_path):
    (tmp_path / "example.py").write_text("def greet():\n    return 'hello'\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("hello\n", encoding="utf-8")

    context = gather_workspace_context_for_prompt(tmp_path)

    assert "--- example.py ---" in context
    assert "def greet():" in context
    assert "--- notes.txt ---" in context
    assert "--- end of workspace files ---" not in context


def test_gather_workspace_context_skips_git_and_binary_files(tmp_path):
    (tmp_path / "example.py").write_text("ok\n", encoding="utf-8")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "config").write_text("secret\n", encoding="utf-8")
    (tmp_path / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    context = gather_workspace_context_for_prompt(tmp_path)

    assert "--- example.py ---" in context
    assert ".git" not in context
    assert "image.png" not in context


def test_gather_workspace_context_respects_total_byte_cap_with_truncation_marker(tmp_path):
    large = "x" * 500
    (tmp_path / "a.py").write_text(large, encoding="utf-8")
    (tmp_path / "b.py").write_text(large, encoding="utf-8")
    (tmp_path / "c.py").write_text(large, encoding="utf-8")

    context = gather_workspace_context_for_prompt(tmp_path, max_total_bytes=600)

    assert "--- a.py ---" in context
    assert "--- omitted (size cap):" in context
    assert "b.py" in context
    assert "c.py" in context
    assert "--- c.py ---" not in context


# --- Plan 12.2: the reserved .optimus runtime tree is never workspace context (runtime-context exclusion plan v2) ---

RUNTIME_SENTINEL = "RUNTIME_SENTINEL_7F3A"
SOURCE_SENTINEL = "SOURCE_SENTINEL_2C9E"
RUNTIME_FILES = ("debug-acp.ndjson", "launch-audit.ndjson", "local-gateway.log", "telemetry.jsonl")
WINDOWS = sys.platform == "win32"


def _runtime_tree(parent: Path, name: str = ".optimus") -> Path:
    """The files a launch writes under its runtime tree, each carrying the runtime sentinel."""
    runtime = parent / name
    runtime.mkdir(parents=True)
    for file_name in RUNTIME_FILES:
        (runtime / file_name).write_text(f'{{"event": "{RUNTIME_SENTINEL} {file_name}"}}\n', encoding="utf-8")
    return runtime


def _source(root: Path, relative: str = "src/app.py") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"# {SOURCE_SENTINEL}\n", encoding="utf-8")
    return path


def _assert_runtime_absent(result) -> None:
    assert RUNTIME_SENTINEL not in result.text
    assert ".optimus" not in result.text.casefold()
    assert not any(".optimus" in path.casefold() for path in (*result.prioritized_paths, *result.omitted_paths))


def _symlink_or_skip(link: Path, target: Path, *, directory: bool = False) -> None:
    try:
        link.symlink_to(target, target_is_directory=directory)
    except OSError as exc:  # Windows without the symlink privilege: WinError 1314
        pytest.skip(f"symlink creation is unavailable on this platform account: {exc}")


def test_runtime_tree_is_excluded_before_any_of_its_content_is_read(tmp_path, monkeypatch):
    _runtime_tree(tmp_path)
    _source(tmp_path)
    read: list[Path] = []

    def recording_open(file, *args, **kwargs):  # the file policy opens content only through this name
        read.append(Path(file))
        return open(file, *args, **kwargs)

    monkeypatch.setattr(file_policy, "open", recording_open, raising=False)
    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain src/app.py")

    assert SOURCE_SENTINEL in result.text and result.prioritized_paths == ("src/app.py",)
    _assert_runtime_absent(result)
    assert any(path.name == "app.py" for path in read), "the recorder sees the policy's reads"
    assert not [path for path in read if ".optimus" in path.parts], "no runtime file is opened to decide eligibility"


def test_a_runtime_only_workspace_contributes_no_blocks_candidates_or_omitted_names(tmp_path):
    _runtime_tree(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task="", max_total_bytes=96)

    assert (result.text, result.used_bytes, result.omitted_paths, result.prioritized_paths) == ("", 0, (), ())


def test_a_nested_runtime_tree_is_excluded_and_its_sibling_source_is_kept(tmp_path):
    _runtime_tree(tmp_path / "sub")
    _source(tmp_path, "sub/app.py")

    result = assemble_workspace_context_for_prompt(tmp_path, task="")

    assert "--- sub/app.py ---" in result.text and SOURCE_SENTINEL in result.text
    _assert_runtime_absent(result)


@pytest.mark.parametrize("reference", [".optimus/debug-acp.ndjson", ".optimus/new-file.ndjson", "sub/.optimus/telemetry.jsonl"])
def test_an_explicit_runtime_reference_is_not_readable(tmp_path, reference):
    _runtime_tree(tmp_path)
    _runtime_tree(tmp_path / "sub")
    _source(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Show me {reference}")

    assert result.diagnostics[0].reference == reference
    assert result.diagnostics[0].status is WorkspaceReferenceStatus.NOT_READABLE
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert result.text == ""


def test_a_runtime_only_basename_is_not_found_and_never_packed(tmp_path):
    _runtime_tree(tmp_path)
    _source(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task="What is in debug-acp.ndjson?")

    assert result.diagnostics[0].status is WorkspaceReferenceStatus.NOT_FOUND
    assert result.blocking_stop_reason is None and SOURCE_SENTINEL in result.text
    _assert_runtime_absent(result)


def test_a_normal_source_sharing_a_runtime_basename_resolves_instead_of_being_ambiguous(tmp_path):
    _runtime_tree(tmp_path)
    _source(tmp_path, "logs/telemetry.jsonl")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Summarise telemetry.jsonl")

    assert result.diagnostics[0].status is WorkspaceReferenceStatus.RESOLVED
    assert result.diagnostics[0].candidates == ("logs/telemetry.jsonl",)
    assert result.blocking_stop_reason is None and "--- logs/telemetry.jsonl ---" in result.text
    _assert_runtime_absent(result)


@pytest.mark.parametrize("relative", ["my.optimus/notes.md", ".optimus-notes/notes.md", "optimus/notes.md", "docs/.optimusrc.md"])
def test_names_that_only_resemble_the_runtime_tree_stay_eligible(tmp_path, relative):
    _source(tmp_path, relative)

    result = assemble_workspace_context_for_prompt(tmp_path, task="")

    assert f"--- {relative} ---" in result.text and SOURCE_SENTINEL in result.text


def test_ordinary_logs_json_and_other_dot_directories_stay_eligible(tmp_path):
    for relative in ("logs/app.log", "data/events.ndjson", ".config/settings.json"):
        _source(tmp_path, relative)

    result = assemble_workspace_context_for_prompt(tmp_path, task="")

    for relative in ("logs/app.log", "data/events.ndjson", ".config/settings.json"):
        assert f"--- {relative} ---" in result.text


def test_the_reserved_name_follows_the_platform_case_rule(tmp_path):
    _runtime_tree(tmp_path, ".Optimus")
    _source(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task="")
    reference = assemble_workspace_context_for_prompt(tmp_path, task="Show .Optimus/debug-acp.ndjson")

    if WINDOWS:  # NTFS is case-insensitive: <workspace>/.optimus is this very directory
        assert RUNTIME_SENTINEL not in result.text
        assert reference.diagnostics[0].status is WorkspaceReferenceStatus.NOT_READABLE
    else:  # a distinct, ordinary directory on a case-sensitive filesystem
        assert RUNTIME_SENTINEL in result.text
        assert reference.diagnostics[0].status is WorkspaceReferenceStatus.RESOLVED
    assert SOURCE_SENTINEL in result.text


def test_a_workspace_under_an_ancestor_named_like_the_runtime_tree_keeps_its_files(tmp_path):
    root = tmp_path / ".optimus" / "project"
    _source(root)

    result = assemble_workspace_context_for_prompt(root, task="Explain src/app.py")

    assert SOURCE_SENTINEL in result.text and result.prioritized_paths == ("src/app.py",)


def test_the_omitted_files_marker_never_names_a_runtime_path(tmp_path):
    _runtime_tree(tmp_path)
    for index in range(6):
        _source(tmp_path, f"src/module_{index}.py")

    result = assemble_workspace_context_for_prompt(tmp_path, task="", max_total_bytes=200)

    assert result.omitted_paths and "--- omitted (size cap):" in result.text
    _assert_runtime_absent(result)


def test_a_candidate_whose_target_cannot_be_resolved_is_not_read(tmp_path, monkeypatch):
    _source(tmp_path, "src/app.py")
    _source(tmp_path, "src/unresolvable.py")
    original = Path.resolve

    def failing_resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "unresolvable.py":
            raise OSError("simulated resolution failure")
        return original(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", failing_resolve)
    result = assemble_workspace_context_for_prompt(tmp_path, task="")

    assert "--- src/app.py ---" in result.text
    assert "unresolvable.py" not in result.text


@pytest.mark.skipif(not WINDOWS, reason="final-path resolution (GetFinalPathNameByHandle) is the Windows mechanism")
def test_a_pathname_resolution_fallback_keeps_ordinary_files_and_the_lexical_rule(tmp_path, monkeypatch):
    """Fable review finding 2 (Plan 12.2): a strict resolve would reject every file where pathname resolution cannot
    report a final path (ERROR_INVALID_FUNCTION). Only that lookup fails here; the file policy can still verify each
    opened handle, so ordinary files stay and .optimus stays out. A filesystem where handles cannot be verified either
    is the unverifiable-handle case below (Plan 12.6, ADR-031)."""
    import ntpath

    _runtime_tree(tmp_path)
    _source(tmp_path)

    def unsupported(path):
        raise OSError(22, "Incorrect function", str(path), 1)  # winerror 1: ERROR_INVALID_FUNCTION

    monkeypatch.setattr(ntpath, "_getfinalpathname", unsupported)
    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain src/app.py")

    assert SOURCE_SENTINEL in result.text and result.prioritized_paths == ("src/app.py",)
    _assert_runtime_absent(result)


@pytest.mark.skipif(not WINDOWS, reason="NTFS directory junctions are a Windows mechanism")
def test_a_junction_into_the_runtime_tree_is_excluded_and_an_ordinary_junction_is_kept(tmp_path):
    import _winapi  # CreateJunction needs no privilege, unlike a symlink

    runtime = _runtime_tree(tmp_path)
    _source(tmp_path)
    runtime_alias, source_alias = tmp_path / "logs", tmp_path / "src-alias"
    _winapi.CreateJunction(str(runtime), str(runtime_alias))
    _winapi.CreateJunction(str(tmp_path / "src"), str(source_alias))
    try:
        result = assemble_workspace_context_for_prompt(tmp_path, task="")
        reference = assemble_workspace_context_for_prompt(tmp_path, task="Show logs/debug-acp.ndjson")

        assert "--- src-alias/app.py ---" in result.text, "an ordinary junction stays eligible"
        assert RUNTIME_SENTINEL not in result.text and "logs/" not in result.text
        assert reference.diagnostics[0].status is WorkspaceReferenceStatus.NOT_READABLE
    finally:
        os.rmdir(runtime_alias)  # remove the junctions themselves, never through them
        os.rmdir(source_alias)


def test_a_file_symlink_into_the_runtime_tree_is_excluded_and_an_ordinary_one_is_kept(tmp_path):
    runtime = _runtime_tree(tmp_path)
    source = _source(tmp_path)
    _symlink_or_skip(tmp_path / "notes.ndjson", runtime / "debug-acp.ndjson")
    _symlink_or_skip(tmp_path / "alias.py", source)

    result = assemble_workspace_context_for_prompt(tmp_path, task="")
    reference = assemble_workspace_context_for_prompt(tmp_path, task="Show notes.ndjson")

    assert "--- alias.py ---" in result.text, "an ordinary file alias stays eligible"
    assert RUNTIME_SENTINEL not in result.text and "notes.ndjson" not in result.text
    assert reference.diagnostics[0].status is WorkspaceReferenceStatus.NOT_READABLE


def test_a_file_symlink_to_a_runtime_tree_outside_the_workspace_is_excluded(tmp_path):
    other = _runtime_tree(tmp_path / "other-workspace")
    root = tmp_path / "workspace"
    _source(root)
    _symlink_or_skip(root / "borrowed.ndjson", other / "telemetry.jsonl")

    result = assemble_workspace_context_for_prompt(root, task="")

    assert SOURCE_SENTINEL in result.text and RUNTIME_SENTINEL not in result.text


def test_a_symlink_loop_and_a_directory_symlink_into_the_runtime_tree_are_never_read(tmp_path):
    # Pins traversal semantics the stdlib provides (a loop fails is_file(); rglob does not descend a directory
    # symlink) alongside the alias rule, which would catch runtime-dir/* if directory symlinks were ever traversed.
    runtime = _runtime_tree(tmp_path)
    _source(tmp_path)
    _symlink_or_skip(tmp_path / "loop.txt", tmp_path / "loop.txt")
    _symlink_or_skip(tmp_path / "runtime-dir", runtime, directory=True)

    result = assemble_workspace_context_for_prompt(tmp_path, task="")

    assert SOURCE_SENTINEL in result.text
    assert "loop.txt" not in result.text and "runtime-dir/" not in result.text
    _assert_runtime_absent(result)


def test_the_reserved_name_matches_every_runtime_writer(tmp_path):
    reserved = getattr(workspace_context, "RUNTIME_DIR_NAME", None)
    config = tmp_path / "config"
    paths = resolve_operator_paths(workspace_root=tmp_path / "ws", environ={"APPDATA": str(config), "XDG_CONFIG_HOME": str(config)})

    assert reserved == paths.runtime_root.name == DEFAULT_TELEMETRY_DIRNAME == DEFAULT_DEBUG_LOG_RELATIVE_PATH.parts[0]
    assert paths.debug_log_path.parent == paths.gateway_log_path.parent == paths.runtime_root
    assert launch_audit._audit_path(paths.runtime_root).parent == paths.runtime_root


# --- #385: secret files are never workspace context, as filler or when the task names them ---

SECRET_SENTINEL = "DUMMY_PROOF_TOKEN=not-a-real-secret-0000"  # pragma: allowlist secret - a fake sentinel
SECRET_FILES = (".env", ".env.production", "config/.env.local", "deploy/id_rsa", "certs/server.pem")


def _secret_workspace(root: Path) -> None:
    for relative in SECRET_FILES:
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{SECRET_SENTINEL}\n", encoding="utf-8")
    (root / "README.md").write_text("# demo\n", encoding="utf-8")
    _source(root, "app.py")


def _assert_secrets_absent(result) -> None:
    assert SECRET_SENTINEL not in result.text
    listed = (*result.prioritized_paths, *result.omitted_paths)
    assert not any(name in path for path in listed for name in (".env", "id_rsa", ".pem"))


@pytest.mark.parametrize("task", ["", "Explain what this project does", "Fix the bug in app.py"])
def test_secret_files_at_the_root_and_nested_are_never_packed(tmp_path, task):
    _secret_workspace(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task=task)

    _assert_secrets_absent(result)
    assert "--- app.py ---" in result.text and "--- README.md ---" in result.text
    assert result.blocking_stop_reason is None


def test_secret_files_never_appear_in_the_omitted_files_marker(tmp_path):
    _secret_workspace(tmp_path)
    for index in range(6):
        _source(tmp_path, f"src/module_{index}.py")

    result = assemble_workspace_context_for_prompt(tmp_path, task="", max_total_bytes=200)

    assert result.omitted_paths
    _assert_secrets_absent(result)


@pytest.mark.parametrize("reference", [".env.production", "config/.env.local", "certs/server.pem"])
def test_a_secret_file_named_in_the_task_is_refused_with_a_visible_reason(tmp_path, reference):
    _secret_workspace(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Fix app.py using {reference}")

    assert result.text == "" and result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert reference in (result.blocking_message or "")
    _assert_secrets_absent(result)


def test_a_workspace_under_an_ancestor_named_like_a_secret_keeps_its_files(tmp_path):
    root = tmp_path / "secrets" / "project"
    _source(root)

    result = assemble_workspace_context_for_prompt(root, task="Explain src/app.py")

    assert SOURCE_SENTINEL in result.text and result.prioritized_paths == ("src/app.py",)


def test_a_file_symlink_to_a_secret_file_is_never_packed(tmp_path):
    _secret_workspace(tmp_path)
    _symlink_or_skip(tmp_path / "notes.txt", tmp_path / ".env")

    result = assemble_workspace_context_for_prompt(tmp_path, task="")

    _assert_secrets_absent(result)
    assert "notes.txt" not in result.text and "--- app.py ---" in result.text


@pytest.mark.skipif(not WINDOWS, reason="NTFS directory junctions are a Windows mechanism")
def test_a_junction_into_a_secret_directory_is_never_packed(tmp_path):
    import _winapi  # CreateJunction needs no privilege, unlike a symlink

    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "db.txt").write_text(f"{SECRET_SENTINEL}\n", encoding="utf-8")
    _source(tmp_path)
    alias = tmp_path / "notes"
    _winapi.CreateJunction(str(secrets), str(alias))
    try:
        result = assemble_workspace_context_for_prompt(tmp_path, task="")

        assert SECRET_SENTINEL not in result.text and "notes/" not in result.text
        assert SOURCE_SENTINEL in result.text
    finally:
        os.rmdir(alias)  # remove the junction itself, never through it


@pytest.mark.parametrize("reference", [".env", "config/.env", ".pypirc", "id_rsa", "deploy/id_rsa"])
def test_a_secret_named_without_an_extension_is_refused_with_a_visible_reason(tmp_path, reference):
    _secret_workspace(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Fix app.py using {reference}.")

    assert result.text == "" and result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert f"'{reference}'" in (result.blocking_message or "")
    _assert_secrets_absent(result)


def test_secret_words_in_prose_are_not_references(tmp_path):
    _secret_workspace(tmp_path)

    for name in ("credentials", "token", "secrets"):
        (tmp_path / name).write_text(SECRET_SENTINEL, encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Refresh the token, rotate secrets and fix app.py")

    assert result.blocking_stop_reason is None and result.prioritized_paths == ("app.py",)
    _assert_secrets_absent(result)


@pytest.mark.parametrize("task", ["Read `credentials`.", "Fix app.py with 'token'", 'Use "secrets" in app.py'])
def test_a_quoted_extensionless_secret_name_is_refused_with_a_visible_reason(tmp_path, task):
    _secret_workspace(tmp_path)
    for name in ("credentials", "token", "secrets"):
        (tmp_path / name).write_text(f"{SECRET_SENTINEL}\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task=task)

    assert result.text == "" and result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    _assert_secrets_absent(result)


# --- Plan 12.6 Task 1: automatic context applies the shared includable-files policy ---


def test_optimusignore_and_gitignore_keep_files_out_of_automatic_context(tmp_path):
    _source(tmp_path, "app.py")
    for relative in ("private/notes.md", "build/out.txt"):
        (tmp_path / relative).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / relative).write_text(f"{SECRET_SENTINEL}\n", encoding="utf-8")
    (tmp_path / ".gitignore").write_text("build/\n", encoding="utf-8")
    (tmp_path / ".optimusignore").write_text("private/\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain app.py")

    assert SECRET_SENTINEL not in result.text and "--- app.py ---" in result.text
    assert result.excluded_counts == {"ignored.gitignore": 1, "ignored.optimusignore": 1}
    assert result.policy_revision.startswith("file-policy-v2:")


def test_a_named_ignored_file_is_refused_with_the_rule_that_excluded_it(tmp_path):
    _source(tmp_path, "app.py")
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "notes.md").write_text(f"{SECRET_SENTINEL}\n", encoding="utf-8")
    (tmp_path / ".optimusignore").write_text("private/\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Summarise private/notes.md")

    assert result.text == "" and result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert result.blocking_message == "Workspace reference 'private/notes.md' cannot be read safely: excluded by .optimusignore."


def test_a_named_secret_file_reports_why_it_is_refused(tmp_path):
    _secret_workspace(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Fix app.py using config/.env.local")

    assert result.blocking_message == ("Workspace reference 'config/.env.local' cannot be read safely: a secret or credential file.")


# --- Codex round 82: a file that becomes unavailable after listing is never silently dropped ---


def _vanish_before_packing(monkeypatch, path: Path) -> None:
    original = workspace_context._pack_workspace_context

    def packing(*args, **kwargs):
        path.unlink()  # a real change between the listing and the read
        return original(*args, **kwargs)

    monkeypatch.setattr(workspace_context, "_pack_workspace_context", packing)


def test_a_required_file_that_vanishes_before_packing_stops_preparation(tmp_path, monkeypatch):
    target = _source(tmp_path, "app.py")
    _source(tmp_path, "README.md")
    _vanish_before_packing(monkeypatch, target)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Fix app.py")

    assert result.text == "" and result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert result.blocking_message == "Workspace reference 'app.py' cannot be read safely: not a file."
    assert result.excluded_counts.get("excluded.not_found") == 1


def test_a_filler_file_that_vanishes_before_packing_is_counted(tmp_path, monkeypatch):
    _source(tmp_path, "app.py")
    gone = _source(tmp_path, "notes.md")
    _vanish_before_packing(monkeypatch, gone)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Fix app.py")

    assert result.blocking_stop_reason is None and "--- app.py ---" in result.text
    assert result.excluded_counts == {"excluded.not_found": 1}


def test_pack_keeps_the_original_root_when_the_workspace_is_replaced(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    root.mkdir()
    _source(root, "app.py")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "app.py").write_text("outside text\n", encoding="utf-8")
    original_pack = workspace_context._pack_workspace_context

    def packing(*args, **kwargs):
        original = root.rename(tmp_path / "original")
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(outside), str(root))
        else:
            root.symlink_to(outside, target_is_directory=True)
        try:
            return original_pack(*args, **kwargs)
        finally:
            if sys.platform == "win32":
                root.rmdir()
            else:
                root.unlink()
            original.rename(root)

    monkeypatch.setattr(workspace_context, "_pack_workspace_context", packing)

    result = assemble_workspace_context_for_prompt(root, task="Explain app.py")

    assert result.text == ""
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert result.diagnostics[0].reason == "deny.outside_workspace"


def test_pack_checks_ignore_rules_again_for_each_required_file(tmp_path, monkeypatch):
    _source(tmp_path, "a.py")
    _source(tmp_path, "b.py")
    folder = tmp_path / "unshown"
    folder.mkdir()
    (folder / ".gitignore").write_text("hidden.py\n", encoding="utf-8")
    (folder / "hidden.py").write_text("pass\n", encoding="utf-8")
    ignored = tmp_path / ".optimusignore"
    ignored.write_text("# initially allowed\n", encoding="utf-8")
    selection = file_policy.FilePolicy(tmp_path)
    list(selection.walk(purpose=file_policy.FilePurpose.AUTOMATIC))
    original_read = file_policy.FilePolicy.read

    def read(policy, relative, **kwargs):
        result = original_read(policy, relative, **kwargs)
        if relative == "a.py":
            ignored.write_text("b.py\n", encoding="utf-8")
        return result

    monkeypatch.setattr(file_policy.FilePolicy, "read", read)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Compare a.py and b.py")

    assert result.text == ""
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert result.diagnostics[-1].reason == "ignored.optimusignore"
    assert result.excluded_counts == {"ignored.gitignore": 1, "ignored.optimusignore": 1}
    assert result.policy_revision == selection.revision()


def test_pack_does_not_name_an_omitted_file_after_a_new_ignore_rule(tmp_path, monkeypatch):
    _source(tmp_path, "a.py")
    (tmp_path / "b-filler.py").write_text("x" * 400, encoding="utf-8")
    _source(tmp_path, "private (new).py")
    _source(tmp_path, "z-visible.py")
    ignored = tmp_path / ".optimusignore"
    original_read = file_policy.FilePolicy.read

    def read(policy, relative, **kwargs):
        result = original_read(policy, relative, **kwargs)
        if relative == "a.py":
            ignored.write_text("private (new).py\n", encoding="utf-8")
        return result

    monkeypatch.setattr(file_policy.FilePolicy, "read", read)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain a.py", max_total_bytes=180)

    assert result.blocking_stop_reason is None
    assert "--- a.py ---" in result.text
    assert "private (new).py" not in result.text and "private (new).py" not in result.omitted_paths
    assert "z-visible.py" in result.text and "z-visible.py" in result.omitted_paths


def test_pack_suppresses_every_omitted_name_without_changing_exclusion_counts(tmp_path, monkeypatch):
    """Counts cover scan exclusions and refused content reads. Metadata-only suppression leaves them unchanged."""
    _source(tmp_path, "a.py")
    _source(tmp_path, "b-blocked.py")
    (tmp_path / "b-filler.py").write_text("x" * 400, encoding="utf-8")
    (tmp_path / "empty.md").touch()
    _source(tmp_path, "private (new).py")
    _source(tmp_path, "staged copy.py")

    before = assemble_workspace_context_for_prompt(tmp_path, task="Explain a.py", max_total_bytes=220)
    assert before.omitted_paths == ("private (new).py", "staged copy.py")
    assert before.excluded_counts == {"excluded.empty": 1}

    ignored = tmp_path / ".optimusignore"
    original_read = file_policy.FilePolicy.read

    def read(policy, relative, **kwargs):
        result = original_read(policy, relative, **kwargs)
        if relative == "a.py":
            ignored.write_text("b-blocked.py\nprivate (new).py\nstaged copy.py\n", encoding="utf-8")
        return result

    monkeypatch.setattr(file_policy.FilePolicy, "read", read)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain a.py", max_total_bytes=220)

    assert result.blocking_stop_reason is None
    assert "--- a.py ---" in result.text and "--- b-filler.py ---" in result.text
    assert all(name not in result.text for name in ("b-blocked.py", *before.omitted_paths))
    assert "--- omitted (size cap):" not in result.text
    assert result.omitted_paths == ()
    assert result.excluded_counts == {"excluded.empty": 1, "ignored.optimusignore": 1}


def test_where_no_opened_handle_can_be_verified_automatic_context_is_empty_and_says_why(tmp_path, monkeypatch):
    """Plan 12.6 (ADR-031): when the system cannot report an opened file's path, nothing is read rather than trusting
    the weaker identity checks. Filler is excluded visibly, and a named required file stops preparation."""
    _source(tmp_path, "app.py")
    _source(tmp_path, "README.md")
    monkeypatch.setattr(file_policy, "_handle_path", lambda fd: None)

    filler = assemble_workspace_context_for_prompt(tmp_path, task="")
    named = assemble_workspace_context_for_prompt(tmp_path, task="Fix app.py")

    assert filler.text == "" and filler.blocking_stop_reason is None
    assert filler.excluded_counts == {"deny.unverifiable": 2}
    assert named.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert named.blocking_message == (
        "Workspace reference 'app.py' cannot be read safely: the system cannot confirm which file was opened."
    )


# --- Plan 12.13 #242: one ranked ambiguity policy (reports/plan12-memory-m2a/ranking-policy.json) ----------------------


def _config_workspace(root: Path) -> None:
    for folder in ("src/agent", "src/gateway", "tests/fixtures"):
        (root / folder).mkdir(parents=True)
        (root / folder / "config.py").write_text(f"# {folder}\n", encoding="utf-8")
    (root / "src/gateway/server.py").write_text("import config\n", encoding="utf-8")


def test_an_ambiguous_reference_stays_a_stop_with_every_candidate_ranked_by_task_terms(tmp_path):
    _config_workspace(tmp_path)

    result = assemble_workspace_context_for_prompt(tmp_path, task="fix the route timeout in config.py used by src/gateway/server.py")

    assert result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"
    (stop,) = [item for item in result.diagnostics if item.status is WorkspaceReferenceStatus.AMBIGUOUS]
    assert stop.candidates == ("src/gateway/config.py", "src/agent/config.py", "tests/fixtures/config.py")
    assert [(item.path, item.task_terms) for item in stop.ranked] == [
        ("src/gateway/config.py", ("gateway", "src")),
        ("src/agent/config.py", ("src",)),
        ("tests/fixtures/config.py", ()),
    ]
    # the reference's own name never counts; terms keep lexical_terms' order: "config" and "py" are in every candidate
    assert result.blocking_message == (
        "Workspace reference 'config.py' is ambiguous. Candidates, most likely first: src/gateway/config.py (task terms: gateway, "
        "src); src/agent/config.py (task terms: src); tests/fixtures/config.py. The order is a suggestion and chose nothing. "
        "Retry with one exact workspace-relative path."
    )


def test_ranking_follows_the_frozen_feature_order_and_unverified_hints_count_for_nothing():
    candidates = ("a/x.py", "b/x.py", "c/x.py", "d/x.py")
    hints = workspace_context.RankingHints(verified={"c/x.py": ("Timeout",), "d/x.py": ()}, near=frozenset({"b/x.py"}))

    ranked = workspace_context.rank_candidates(candidates, task="raise the timeout in x.py", reference="x.py", hints=hints)

    # terms (c's verified label), then proximity (b), then verified metadata (d), then path (a)
    assert [item.path for item in ranked] == ["c/x.py", "b/x.py", "d/x.py", "a/x.py"]
    assert ranked[0].task_terms == ("timeout",) and ranked[1].near_task_path and ranked[2].verified_current
    # a label of a file not verified current contributes nothing, and no candidate is ever removed
    stale = workspace_context.RankingHints(verified={}, near=frozenset())
    assert [
        item.path for item in workspace_context.rank_candidates(candidates, task="raise the timeout in x.py", reference="x.py", hints=stale)
    ] == list(candidates)


def test_candidates_nothing_tells_apart_keep_todays_path_order_and_message(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "a" / "example.py").write_text("a\n", encoding="utf-8")
    (tmp_path / "b" / "example.py").write_text("b\n", encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Update example.py")

    assert result.blocking_message == (
        "Workspace reference 'example.py' is ambiguous. Candidates: a/example.py, b/example.py. "
        "Retry with one exact workspace-relative path."
    )


def test_the_exact_path_retry_is_revalidated_and_never_falls_back_to_another_candidate(tmp_path):
    _config_workspace(tmp_path)
    task = "fix the route timeout in {} used by src/gateway/server.py"

    retried = assemble_workspace_context_for_prompt(tmp_path, task=task.format("src/agent/config.py"))
    assert retried.blocking_stop_reason is None and retried.prioritized_paths[0] == "src/agent/config.py"

    (tmp_path / "src/agent/config.py").unlink()
    gone = assemble_workspace_context_for_prompt(tmp_path, task=task.format("src/agent/config.py"))
    (diagnostic,) = [item for item in gone.diagnostics if item.reference == "src/agent/config.py"]
    assert diagnostic.status is WorkspaceReferenceStatus.NOT_FOUND and "src/gateway/config.py" not in gone.prioritized_paths[:1]


def test_verified_hints_need_the_current_bytes_and_link_only_through_verified_records():
    from context_engine.repo_map import MapFile

    files = [
        MapFile("src/gateway/server.py", ("src.gateway.config",)),
        MapFile("src/gateway/config.py", (), ("route_timeout",)),
        MapFile("src/agent/config.py", ("src.gateway.server",), ("Agent",)),
        MapFile("tests/fixtures/config.py"),
    ]
    current = {
        "src/gateway/server.py": b"s",
        "src/gateway/config.py": b"g",
        "src/agent/config.py": b"changed",
        "tests/fixtures/config.py": b"t",
    }
    indexed = {path: hashlib.sha256(data).hexdigest() for path, data in current.items()} | {
        "src/agent/config.py": hashlib.sha256(b"a").hexdigest()
    }

    hints = workspace_context.verified_hints(
        ("src/agent/config.py", "src/gateway/config.py", "tests/fixtures/config.py"),
        ("src/gateway/server.py",),
        files=files,
        hashes=indexed,
        read=current.get,
    )

    assert hints.verified == {"src/gateway/config.py": ("route_timeout",), "tests/fixtures/config.py": ()}  # agent/config.py changed since
    assert hints.near == frozenset({"src/gateway/config.py"}), (
        "agent/config.py imports the task file, but from a record that is not current"
    )
    # a task file whose bytes changed links nothing
    moved = dict(current, **{"src/gateway/server.py": b"edited"})
    assert (
        workspace_context.verified_hints(
            ("src/gateway/config.py",), ("src/gateway/server.py",), files=files, hashes=indexed, read=moved.get
        ).near
        == frozenset()
    )


def test_a_path_named_only_in_history_is_no_dependency_anchor_for_the_index_ranking():
    """Codex CP3 review 1, finding 1: history names server.py, which imports the gateway's config.py. Anchored on it, the index's
    hints would rank that candidate first as linked to a file the task names, though the prompt names no such file."""
    from context_engine.repo_map import MapFile

    files = [MapFile("src/gateway/server.py", ("src.gateway.config",)), MapFile("src/gateway/config.py"), MapFile("src/agent/config.py")]
    data = {item.path: item.path.encode() for item in files}
    hashes = {path: hashlib.sha256(raw).hexdigest() for path, raw in data.items()}
    seen: list[tuple[str, ...]] = []

    def hints_for(candidates, resolved):
        seen.append(tuple(resolved))
        return workspace_context.verified_hints(candidates, resolved, files=files, hashes=hashes, read=data.get)

    server = WorkspaceReferenceDiagnostic("src/gateway/server.py", WorkspaceReferenceStatus.RESOLVED, ("src/gateway/server.py",))
    ambiguous = WorkspaceReferenceDiagnostic(
        "config.py", WorkspaceReferenceStatus.AMBIGUOUS, ("src/agent/config.py", "src/gateway/config.py")
    )

    (from_history,) = [
        item
        for item in workspace_context.rank_ambiguity((server, ambiguous), "explain config.py", hints_for)
        if item.status is WorkspaceReferenceStatus.AMBIGUOUS
    ]
    assert seen[-1] == () and not any(entry.near_task_path for entry in from_history.ranked)
    assert [entry.path for entry in from_history.ranked] == ["src/agent/config.py", "src/gateway/config.py"]  # path order alone

    (from_prompt,) = [
        item
        for item in workspace_context.rank_ambiguity((server, ambiguous), "explain config.py for src/gateway/server.py", hints_for)
        if item.status is WorkspaceReferenceStatus.AMBIGUOUS
    ]
    assert (
        seen[-1] == ("src/gateway/server.py",)
        and from_prompt.ranked[0].path == "src/gateway/config.py"
        and from_prompt.ranked[0].near_task_path
    )


# --- Plan 12.13 Task 4 (found by the acpx run): the exact-path retry in a session whose history holds the stop ---

_EARLIER = "fix the route timeout in config.py"
_STOP = "Workspace reference 'config.py' is ambiguous. Candidates, most likely first: src/gateway/config.py (task terms: gateway, src); src/agent/config.py (task terms: src); tests/fixtures/config.py. The order is a suggestion and chose nothing. Retry with one exact workspace-relative path."


def test_an_exact_path_in_the_prompt_settles_the_earlier_bare_name_its_history_still_holds(tmp_path):
    _config_workspace(tmp_path)
    prompt = "fix the route timeout in src/gateway/config.py"
    # what an attached turn selects on: the prompt, then the earlier turn's prompt and the stop it ended with
    result = assemble_workspace_context_for_prompt(tmp_path, task=f"{prompt}\n{_EARLIER}\n{_STOP}", prompt=prompt)

    assert result.blocking_stop_reason is None, result.blocking_message
    assert "src/gateway/config.py" in result.prioritized_paths
    assert not [item for item in result.diagnostics if item.status is WorkspaceReferenceStatus.AMBIGUOUS]


def test_only_the_prompts_own_path_settles_it_never_one_from_history(tmp_path):
    """The stop listed every candidate, so its paths resolve from history; they choose nothing. A later prompt that names no file
    stays at the stop, ranked on the prompt's own terms only: the stop's words add none."""
    _config_workspace(tmp_path)
    prompt = "what about the agent side of config.py"
    result = assemble_workspace_context_for_prompt(tmp_path, task=f"{prompt}\n{_EARLIER}\n{_STOP}", prompt=prompt)

    assert result.blocking_stop_reason == "AMBIGUOUS_WORKSPACE_REFERENCE"
    (stop,) = [item for item in result.diagnostics if item.status is WorkspaceReferenceStatus.AMBIGUOUS]
    assert [(item.path, item.task_terms) for item in stop.ranked] == [
        ("src/agent/config.py", ("agent",)),
        ("src/gateway/config.py", ()),
        ("tests/fixtures/config.py", ()),
    ]


def test_a_prompt_naming_an_exact_path_and_the_bare_name_together_is_settled(tmp_path):
    _config_workspace(tmp_path)
    result = assemble_workspace_context_for_prompt(tmp_path, task="fix config.py, that is src/agent/config.py")
    assert result.blocking_stop_reason is None and result.prioritized_paths[0] == "src/agent/config.py"


@pytest.mark.parametrize("path", ["token", "config/secret", "password", "my-api_key"])
def test_a_failed_edit_to_a_secret_like_name_does_not_block_the_next_request(tmp_path, path):
    """#574 round 3 (Codex): without an engine, the next Agent request's task carries the JSON history. A quoted path
    in the failed EDIT's text was read as a secret folder reference ("token/") and refused an unrelated request."""
    (tmp_path / "README.md").write_text("# readme\n", encoding="utf-8")
    sanitizer = ConversationSanitizer(ConversationSanitizerInputs(known_secrets=(), path_aliases=()), workspace=tmp_path)
    conversation = ConversationState(sanitizer)
    decision = conversation.prepare_commit(
        1,
        sanitized_user_prompt="Make the change",
        sanitized_plan_text="",
        sanitized_completion_text=conversation.sanitize_text(edit_failure_text("EDIT_SOURCE_UNSEEN", path)),
        outcome=ConversationOutcome.FAILED,
        effect_state=EffectState.NONE,
    )
    conversation.commit_after_final_flush(decision)
    task = f"{conversation.planner_envelope()}\nUpdate the README"  # spec.py _planner_inputs, Agent mode, no engine

    result = assemble_workspace_context_for_prompt(tmp_path, task=task, prompt="Update the README")

    assert workspace_context.extract_file_references(task) == ()
    assert result.blocking_stop_reason is None


@pytest.mark.parametrize("reference", ["aux.txt", "sub/aux.txt", "sub/con.py"])
def test_a_typed_reference_to_a_windows_device_name_is_refused_on_every_host(tmp_path, reference):
    """#590: refused by name, visibly, without a lookup; on Linux the same name would be an ordinary file."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "app.py").write_text("x = 1" + chr(10), encoding="utf-8")

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Show me {reference}")

    assert result.diagnostics[0].reference == reference
    assert result.diagnostics[0].status is WorkspaceReferenceStatus.NOT_READABLE
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"


# --- #634: a path with a space or a non-ASCII character is one reference, never its basename -------------------------------

SPACED = "docs/ops guide.md"
NON_ASCII_FOLDER = "docs/caf" + chr(0xE9) + "/guide.md"  # a letter: today the resolver extracted nothing at all
NON_ASCII_JOINED = "docs/ops" + chr(0x2013) + "guide.md"  # an en dash: today the resolver extracted the basename alone


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("named", [SPACED, NON_ASCII_FOLDER, NON_ASCII_JOINED])
@pytest.mark.parametrize("form", ["exact", "double", "single", "backtick", "backslash"])
def test_a_spaced_or_non_ascii_path_resolves_whole_and_its_basename_never_binds_elsewhere(tmp_path, named, form):
    _write(tmp_path, named, "THE NAMED FILE" + chr(10))
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))
    text = {
        "exact": named,
        "double": f'"{named}"',
        "single": f"'{named}'",
        "backtick": f"`{named}`",
        "backslash": named.replace("/", chr(92)),
    }[form]

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Summarize {text} for me")

    assert [(item.reference, item.status, item.candidates) for item in result.diagnostics] == [
        (named, WorkspaceReferenceStatus.RESOLVED, (named,))
    ]
    assert result.prioritized_paths == (named,)
    assert "THE NAMED FILE" in result.text
    assert "THE COMPETITOR" not in result.text or result.text.index("THE NAMED FILE") < result.text.index("THE COMPETITOR")


def test_a_whole_path_is_not_ambiguous_with_other_files_of_its_basename(tmp_path):
    _write(tmp_path, SPACED, "THE NAMED FILE" + chr(10))
    _write(tmp_path, "a/guide.md", "a" + chr(10))
    _write(tmp_path, "b/guide.md", "b" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Summarize {SPACED}")

    assert result.blocking_stop_reason is None and result.prioritized_paths == (SPACED,)


@pytest.mark.parametrize("named", [SPACED, NON_ASCII_JOINED])
def test_a_quoted_path_that_does_not_exist_is_not_found_and_no_competitor_takes_its_place(tmp_path, named):
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=f'Summarize "{named}"')

    assert [(item.reference, item.status) for item in result.diagnostics] == [(named, WorkspaceReferenceStatus.NOT_FOUND)]
    assert result.prioritized_paths == ()


def test_a_whole_path_the_policy_refuses_is_refused_and_no_competitor_takes_its_place(tmp_path):
    _write(tmp_path, SPACED, "IGNORED" + chr(10))
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))
    _write(tmp_path, ".gitignore", "docs/" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Summarize {SPACED}")

    assert [(item.reference, item.status) for item in result.diagnostics] == [(SPACED, WorkspaceReferenceStatus.NOT_READABLE)]
    assert result.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE" and result.text == ""


@pytest.mark.parametrize(
    "task",
    [
        "Fix the bug in guide.md",
        "Compare src/app.py with guide.md",
        "Look in docs and guide.md",
        "see notes guide.md",
        "Review (guide.md) now",
        'He said "Look at guide.md"',
        '{"1":{"user_prompt":"Look at guide.md","outcome":"completed"}}',
        "'Compare src/app.py guide.md'",
    ],
)
def test_ordinary_prose_naming_a_basename_resolves_as_before(tmp_path, task):
    _write(tmp_path, "src/app.py", "x = 1" + chr(10))
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=task)

    assert ("other/guide.md" in result.prioritized_paths) and result.blocking_stop_reason is None


def test_a_whole_path_in_the_prompt_settles_an_ambiguity_its_history_left(tmp_path):
    named = "my docs/notes.md"
    _write(tmp_path, named, "THE NAMED FILE" + chr(10))
    _write(tmp_path, "a/notes.md", "a" + chr(10))
    prompt = f"use {named}"

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"earlier: look at notes.md{chr(10)}{prompt}", prompt=prompt)

    assert result.blocking_stop_reason is None and result.prioritized_paths == (named,)


# --- #634, Codex review 1 ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("quote", ["", '"'])
def test_a_quote_inside_an_existing_path_does_not_stop_it_resolving_whole(tmp_path, quote):
    named = "docs/owner" + chr(39) + "s guide.md"
    _write(tmp_path, named, "THE NAMED FILE" + chr(10))
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Summarize {quote}{named}{quote}")

    assert result.prioritized_paths == (named,)


def test_a_reference_inside_a_whole_path_is_a_piece_of_it_and_not_a_file_of_its_own(tmp_path):
    named = "docs/draft.md guide.md"
    _write(tmp_path, named, "THE NAMED FILE" + chr(10))
    _write(tmp_path, "docs/draft.md", "THE PIECE" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=f'Summarize "{named}"')

    assert result.prioritized_paths == (named,) and [item.reference for item in result.diagnostics] == [named]


@pytest.mark.parametrize(
    "task",
    [
        '{"1":{"user_prompt":"Compare src/ other/guide.md","outcome":"completed"}}',
        'He said "Look in src/ guide.md"',
        'He said "Look in lib/ guide.md"',
        '{"1":{"user_prompt":"Compare src/app other/guide.md","outcome":"completed"}}',
        '{"1":{"user_prompt":"Compare ' + chr(39) + "src/nowhere" + chr(39) + ' guide.md","outcome":"completed"}}',
    ],
)
def test_a_quoted_folder_written_alone_beside_a_name_reads_as_before(tmp_path, task):
    _write(tmp_path, "src/app/main.py", "x = 1" + chr(10))
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=task)

    assert result.prioritized_paths == ("other/guide.md",)


@pytest.mark.parametrize(
    "relative", ["/outside folder/guide.md", chr(92) + "outside folder" + chr(92) + "guide.md", "../x y/guide.md", "c:/x y/guide.md"]
)
def test_the_disk_lookup_never_leaves_the_workspace(tmp_path, relative, monkeypatch):
    looked: list[Path] = []
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, **kwargs: looked.append(self) or real(self, **kwargs))
    assert workspace_context.on_disk(tmp_path)(relative) is False and looked == []
    assert workspace_context.extract_file_references(f"see {relative}", workspace_context.on_disk(tmp_path))[0][:1] not in (
        "/",
        chr(92),
        ".",
    )


def test_prose_costs_one_listing_of_the_root_and_no_lookups(tmp_path, monkeypatch):
    _write(tmp_path, "other/guide.md", "x" + chr(10))
    looked: list[Path] = []
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, **kwargs: looked.append(self) or real(self, **kwargs))

    references = workspace_context.extract_file_references("word guide.md " * 2000, workspace_context.on_disk(tmp_path))

    assert references == ("guide.md",) and looked == []


# --- #634, Codex review 2 ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("quote", ["", '"'])
def test_a_dot_slash_spelling_of_a_whole_path_resolves_whole(tmp_path, quote):
    named = "docs/my folder/guide.md"
    _write(tmp_path, named, "THE NAMED FILE" + chr(10))
    _write(tmp_path, "folder/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Summarize {quote}./{named}{quote}")

    assert result.prioritized_paths == (named,)


def test_a_quoted_missing_path_never_binds_a_real_file_at_its_suffix(tmp_path):
    _write(tmp_path, "folder/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task='Summarize "docs/my folder/guide.md"')

    assert [(item.reference, item.status) for item in result.diagnostics] == [
        ("docs/my folder/guide.md", WorkspaceReferenceStatus.NOT_FOUND)
    ]
    assert result.prioritized_paths == ()


@pytest.mark.skipif(sys.platform != "win32", reason="a case-insensitive file system")
def test_on_windows_a_case_mismatched_whole_path_is_never_replaced_by_a_competitor(tmp_path):
    _write(tmp_path, "Docs/ops guide.md", "THE NAMED FILE" + chr(10))
    _write(tmp_path, "other/guide.md", "THE COMPETITOR" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task="Summarize docs/ops guide.md")

    assert "other/guide.md" not in result.prioritized_paths and [item.reference for item in result.diagnostics] == ["docs/ops guide.md"]


def test_the_only_file_vanishing_before_packing_leaves_an_empty_context(tmp_path, monkeypatch):
    """Nothing named, and the one listed file gone by the time it is read: no text and nothing omitted. Covered on purpose:
    other tests reached this only by chance, so its coverage changed between runs of the same code (issue 785)."""
    only = _source(tmp_path, "app.py")
    _vanish_before_packing(monkeypatch, only)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain this project")

    assert result.text == "" and result.blocking_stop_reason is None
    assert result.excluded_counts.get("excluded.not_found") == 1


def test_an_explicit_java_token_reference_reaches_automatic_context(tmp_path):
    path = "module/src/test/java/org/example/token/TokenFixture.java"
    target = tmp_path / path
    target.parent.mkdir(parents=True)
    target.write_bytes(b"class TokenFixture {}\n")
    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {path}")
    assert result.blocking_stop_reason is None
    assert result.prioritized_paths == (path,)
    assert "class TokenFixture {}" in result.text
    assert result.secret_path_exclusions == 0
