from __future__ import annotations

from pathlib import Path

import pytest

from tests.support.acp_refusal import assert_refusal


def test_typed_refusal_and_generic_fault_control() -> None:
    error = {
        "code": -32600,
        "message": "client MCP setup refused: the approvals store lock was busy; start the session again",
        "data": {"reason": "LOCK_CONTENTION"},
    }
    assert_refusal(error)
    with pytest.raises(AssertionError):
        assert_refusal({"code": -32600, "message": "invalid request"})


def test_lock_helper_releases_on_stdin_close(tmp_path) -> None:
    import os
    import subprocess
    import sys

    from optimus_file_lock import FileLock, LockBusy
    from tests.support import child_keyring

    path = tmp_path / "lock"
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parents[2] / "support/acp_refusal_lock.py"), str(path), "3"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=child_keyring.environment(os.environ),
    )
    try:
        assert process.stdout.readline().strip() == "acquired"
        contender = FileLock(path)
        with pytest.raises(LockBusy):
            contender.acquire(wait=0)
        process.stdin.close()
        assert process.wait(timeout=5) == 0
        contender.acquire(wait=0)
        contender.release()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_lock_helper_deadline_releases_without_parent_cooperation(tmp_path) -> None:
    import os
    import subprocess
    import sys

    from optimus_file_lock import FileLock
    from tests.support import child_keyring

    path = tmp_path / "lock"
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve().parents[2] / "support/acp_refusal_lock.py"), str(path), "0.3"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env=child_keyring.environment(os.environ),
    )
    try:
        assert process.stdout.readline().strip() == "acquired"
        assert process.wait(timeout=5) == 0
        lock = FileLock(path)
        lock.acquire(wait=0)
        lock.release()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stdin.close()


def test_setup_refusal_scenario_is_opt_in_and_has_no_turns() -> None:
    import json

    from tests.support.acp_scenarios import FIXTURE, scenario_problems

    scenario = json.loads((FIXTURE / "refusal.json").read_text(encoding="utf-8"))
    assert scenario_problems("refusal", scenario) == []
    assert scenario_problems("refusal", scenario | {"setup_refusal": "other"})
    assert scenario_problems("refusal", scenario | {"steps": [{"id": "bad", "prompt": "hi"}]})


def test_wire_refusal_matches_the_session_request_and_rejects_generic_fault() -> None:
    from tests.support.acp_refusal import assert_wire_refusal

    wire = [
        {"direction": "outbound", "message": {"id": 7, "method": "session/new", "params": {"mcpServers": [{"name": "tools"}]}}},
        {
            "direction": "inbound",
            "message": {"id": 8, "method": "session/request_permission", "params": {"options": [{"kind": "allow_once", "optionId": "a"}]}},
        },
        {"direction": "outbound", "message": {"id": 8, "result": {"outcome": {"outcome": "selected", "optionId": "a"}}}},
        {
            "direction": "inbound",
            "message": {
                "id": 7,
                "error": {
                    "code": -32600,
                    "message": "client MCP setup refused: the approvals store lock was busy; start the session again",
                    "data": {"reason": "LOCK_CONTENTION"},
                },
            },
        },
    ]
    assert_wire_refusal(wire)
    wire[-1]["message"]["error"] = {"code": -32600, "message": "invalid request"}
    with pytest.raises(AssertionError):
        assert_wire_refusal(wire)


def test_wire_refusal_rejects_missing_setup_permission() -> None:
    from tests.support.acp_refusal import assert_wire_refusal

    wire = [
        {"direction": "outbound", "message": {"id": 7, "method": "session/new", "params": {"mcpServers": [{"name": "tools"}]}}},
        {
            "direction": "inbound",
            "message": {
                "id": 7,
                "error": {
                    "code": -32600,
                    "message": "client MCP setup refused: the approvals store lock was busy; start the session again",
                    "data": {"reason": "LOCK_CONTENTION"},
                },
            },
        },
    ]
    with pytest.raises(AssertionError):
        assert_wire_refusal(wire)
