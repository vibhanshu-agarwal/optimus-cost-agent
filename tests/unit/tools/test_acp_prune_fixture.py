"""The prune scenario's launcher diagnostics and interrupted checkout custody."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from optimus.agent.directives import parse_agent_plan
from tests.support import child_tripwire
from tests.support.acp_scenarios import FIXTURE, load
from tests.support.acp_suite_slot import PINNED_PATH, Slot, SlotError, git


def _slot(tmp_path: Path) -> Slot:
    slot = Slot(root=tmp_path / "slot", gateway_port=18861, stub_port=18869, seed_commit="a" * 40, redis_db=9)
    slot.workspace.mkdir(parents=True)
    git(["init", "--quiet"], slot.workspace)
    (slot.root / "runs").mkdir()
    return slot


def _run(slot: Slot, stamp: str) -> Path:
    out = slot.root / "runs" / f"memory_prune-{stamp}"
    out.mkdir()
    return out


def test_prune_capture_keeps_the_same_environment_and_generic_launcher(tmp_path: Path) -> None:
    slot = _slot(tmp_path)
    scripts = tmp_path / "scripts"
    logs = tmp_path / "logs"
    generic = slot.write_launcher(tmp_path / "generic.cmd", scripts, logs / "debug-acp.ndjson")
    captured = slot.write_launcher(tmp_path / "prune.cmd", scripts, logs / "debug-acp.ndjson", stderr_capture=logs / "agent-stderr.txt")
    generic_lines = generic.read_text(encoding="utf-8").splitlines()
    captured_lines = captured.read_text(encoding="utf-8").splitlines()
    assert generic_lines[:-1] == captured_lines[:-1]
    assert f'set "PATH={PINNED_PATH}"' in captured_lines
    assert generic_lines[-1].startswith(f'"{scripts / "optimus-agent.exe"}"')
    assert "capture_agent_stderr.py" in captured_lines[-1]
    assert str(logs / "agent-stderr.txt") in captured_lines[-1]
    assert generic_lines[-1] in captured_lines[-1]


def test_prune_appends_only_the_locked_scripts_directory_to_its_child_path(tmp_path: Path) -> None:
    slot = _slot(tmp_path)
    scripts = tmp_path / "project" / ".venv" / "Scripts"
    debug = tmp_path / "debug-acp.ndjson"
    original = slot.write_launcher(tmp_path / "generic.cmd", scripts, debug).read_bytes()

    prune = slot.write_launcher(tmp_path / "prune.cmd", scripts, debug, prune_test_tools=True)
    path_line = f'set "PATH=%PATH%;{scripts}"'
    lines = prune.read_text(encoding="utf-8").splitlines()
    assert lines[-2] == path_line
    assert prune.read_bytes().replace((path_line + chr(13) + chr(10)).encode(), b"", 1) == original
    assert slot.write_launcher(tmp_path / "legacy.cmd", scripts, debug).read_bytes() == original
    assert slot.launch_env()["PATH"] == PINNED_PATH


def test_only_the_owned_quiescent_checkout_is_archived(tmp_path: Path) -> None:
    from tests.support.acp_prune_workspace import archive_leftover_projects, create_project

    slot = _slot(tmp_path)
    out = _run(slot, "20261227T100101123456Z")
    project = create_project(slot, out)
    (project / "evidence.txt").write_text("keep me", encoding="utf-8")
    (out / "manifest.json").write_text(
        json.dumps({"slot": str(slot.root), "project_workspace": str(project), "cleanup": "job empty"}), encoding="utf-8"
    )

    assert archive_leftover_projects(slot) == [str(out / "project-workspace")]
    assert not project.exists()
    assert (out / "project-workspace/evidence.txt").read_text(encoding="utf-8") == "keep me"
    assert archive_leftover_projects(slot) == []


def test_unproven_quiescence_or_ownership_fails_closed(tmp_path: Path) -> None:
    from tests.support.acp_prune_workspace import archive_leftover_projects, create_project

    slot = _slot(tmp_path)
    out = _run(slot, "20261227T100101123456Z")
    project = create_project(slot, out)
    manifest = out / "manifest.json"
    manifest.write_text(
        json.dumps({"slot": str(slot.root), "project_workspace": str(project), "cleanup": "job still has processes"}), encoding="utf-8"
    )
    with pytest.raises(SlotError, match="quiescence"):
        archive_leftover_projects(slot)
    assert project.is_dir()

    moved = project.with_name("kept-original")
    project.rename(moved)
    project.mkdir()
    git(["init", "--quiet"], project)
    manifest.write_text(json.dumps({"slot": str(slot.root), "project_workspace": str(project), "cleanup": "job empty"}), encoding="utf-8")
    with pytest.raises(SlotError, match="identity"):
        archive_leftover_projects(slot)
    assert project.is_dir()
    assert moved.is_dir()


def test_legacy_unclaimed_project_prevents_any_recovery_move(tmp_path: Path) -> None:
    """If a run dies before writing its manifest, keep the slot out of service until the operator can verify the
    checkout's ownership and that no process still holds it. Under the slot lease, archive that verified checkout
    beside its original run evidence before restarting the slot.
    """
    from tests.support.acp_prune_workspace import archive_leftover_projects, create_project

    slot = _slot(tmp_path)
    first = _run(slot, "20261227T100101123456Z")
    owned = create_project(slot, first)
    (first / "manifest.json").write_text(
        json.dumps({"slot": str(slot.root), "project_workspace": str(owned), "cleanup": "job empty"}), encoding="utf-8"
    )
    second = _run(slot, "20261227T100102123456Z")
    unclaimed = slot.workspace / second.name
    unclaimed.mkdir()
    git(["init", "--quiet"], unclaimed)
    (second / "manifest.json").write_text(
        json.dumps({"slot": str(slot.root), "project_workspace": str(unclaimed), "cleanup": "job empty"}), encoding="utf-8"
    )
    with pytest.raises(SlotError, match="prune-workspace-owner"):
        archive_leftover_projects(slot)
    assert owned.exists()
    assert unclaimed.exists()
    assert not (first / "project-workspace").exists()


def test_capture_shields_stderr_redacts_secrets_and_preserves_transcript_stdout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPTIMUS_FIXTURE_DUMMY_KEY", "held-for-redaction")
    sink = tmp_path / "agent-stderr.txt"
    child = (
        "import os, sys; print('ACP output'); "
        "print('agent ready', file=sys.stderr); "
        "print(os.environ['OPTIMUS_FIXTURE_DUMMY_KEY'], file=sys.stderr); "
        "print('x' * 10000 + 'unsafe-tail', file=sys.stderr); "
        "print('end of diagnostics', file=sys.stderr); raise SystemExit(7)"
    )
    agent = [sys.executable, "-c", child]
    record = tmp_path / "tripwire.jsonl"
    result = subprocess.run(
        [sys.executable, str(FIXTURE / "capture_agent_stderr.py"), str(sink), *agent],
        env=child_tripwire.hooked_environment(dict(os.environ), record),
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 7
    assert result.stdout == "ACP output\n"
    assert result.stderr == ""
    events_by_pid: dict[int, list[str]] = {}
    for line in record.read_text(encoding="utf-8").splitlines():
        events_by_pid.setdefault(json.loads(line)["pid"], []).append(line)
    assert len(events_by_pid) == 2, "the capture helper and its synthetic agent must each record the startup tripwire"
    for pid, events in events_by_pid.items():
        child_record = tmp_path / f"tripwire-{pid}.jsonl"
        child_record.write_text("\n".join(events) + "\n", encoding="utf-8")
        child_tripwire.assert_no_real_adapter_access(child_record)
    assert sink.read_text(encoding="utf-8").splitlines() == [
        "agent ready",
        "**********",
        "[oversized agent diagnostic omitted]",
        "end of diagnostics",
    ]


def test_memory_prune_uses_identical_safe_test_directives_in_both_plans() -> None:
    replies = load("memory_prune")["stub"]
    before = parse_agent_plan(replies["prune-pass"]["chat"][0]["content"])
    cited = replies["prune-fail"]["chat"][0]["content"].replace("{{lesson}}", "[memory:m-0123456789abcdef@1]")
    after = parse_agent_plan(cited)
    assert before.tests == after.tests == (("pytest", "-q", "-p", "no:cacheprovider", "--doctest-glob=prune_probe.txt", "prune_probe.txt"),)
