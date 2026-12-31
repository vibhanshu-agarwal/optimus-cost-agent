"""#555 I1 on the context index's path: a turn that succeeds on main prepares exactly main's context, pack and manifest.

Each case is one MemoryTurn.assemble in a fresh session (the coverage line says how ready the background catalogue was, which
differs between two turns of one session). The digests in tests/fixtures/context/p555-index-main.json were captured on main
(fd51fae) with P555_CAPTURE set to that file."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.unit.context.test_memory_tools_and_turns import _assemble, _session, _Storage
from tests.unit.context.test_memory_tools_and_turns import workspace as workspace  # noqa: F401 - the shared fixture

NL = chr(10)
FIXTURE = Path(__file__).parents[2] / "fixtures" / "context" / "p555-index-main.json"
CASES = {
    "single-file": ("explain pkg/a.py", "explain pkg/a.py"),
    "follow-up": ("now fix the helper", f"explain pkg/a.py{NL}now fix the helper"),
    "no-file": ("what is a good name for a counter?", f"what is a good name?{NL}what is a good name for a counter?"),
    "prompt-and-history": ("explain notes.md", f"explain pkg/a.py{NL}explain notes.md"),
}
VOLATILE = {"created_at", "run_id", "elapsed_ms", "generated_at"}
CAPTURED = {"budget_policy_version": "m2c-v1"}  # Plan 12.22 v2 renames the version; everything else must still be what was captured


def _stable(value):
    if isinstance(value, dict):
        return {key: CAPTURED.get(key, _stable(item)) for key, item in sorted(value.items()) if key not in VOLATILE}
    if isinstance(value, list):
        return [_stable(item) for item in value]
    return value


def _captured_context_text(text: str) -> str:
    """Check #943's exact status wording before comparing the unchanged pack with the historical digest."""
    context, separator, scope = text.rpartition(NL)
    scope_count = "--- scope: index generation 3, complete, 2 of 2"
    scope_end = ". Saying something is absent covers only this scope. ---"
    current_start = f"{scope_count} eligible files; "
    current_end = f"; Credential-like path exclusions: not measured{scope_end}"
    assert scope.startswith(current_start), scope
    assert scope.endswith(current_end), scope
    details = scope[len(current_start) : -len(current_end)]
    return f"{context}{separator}{scope_count} files; {details}{scope_end}"


def _digest(workspace: Path, task: str, selection_text: str) -> str:
    turn = _session(workspace, _Storage()).turn()
    result = _assemble(turn, task=task, selection_text=selection_text)
    facts = {
        "text": _captured_context_text(result.text).replace(str(workspace), "<root>"),
        "required": list(result.prioritized_paths),
        "sha256s": dict(result.file_sha256s),
        "stop": result.blocking_stop_reason,
        "manifest": _stable(turn.manifest),
    }
    return "sha256:" + hashlib.sha256(json.dumps(facts, sort_keys=True, default=str).encode("utf-8")).hexdigest()


@pytest.mark.parametrize("name", sorted(CASES))
def test_an_index_turn_that_succeeds_on_main_is_mains_turn(workspace, name):
    got = _digest(workspace, *CASES[name])
    capture = os.environ.get("P555_CAPTURE")
    if capture:
        found = json.loads(Path(capture).read_text(encoding="utf-8")) if Path(capture).exists() else {}
        found[name] = got
        Path(capture).write_text(json.dumps(found, indent=1, sort_keys=True) + NL, encoding="utf-8")
        return
    assert got == json.loads(FIXTURE.read_text(encoding="utf-8"))[name]
