"""Explicit real-client test. Installs and launches no product services or credentials."""

from __future__ import annotations

import json
import os
import pickle
import subprocess
from pathlib import Path

import pytest

from optimus.runtime import process_tree
from tools.acpx_runner_cli import AcpxClientError, one_shot_acpx, pinned_acpx_command

pytestmark = pytest.mark.requires_acpx
_AGENT = Path(__file__).resolve().parents[2] / "fixtures" / "acp_scenarios" / "one_shot_agent.mjs"
_HOST = {"COMSPEC", "PATHEXT", "PATH", "SYSTEMDRIVE", "SYSTEMROOT", "TEMP", "TMP", "WINDIR"}


@pytest.mark.parametrize(
    ("mode", "flag", "value", "expected_exit"),
    [
        ("healthy", "--launch-approval-id", "p996_" + "A" * 43, 0),
        ("healthy", "--diagnostic-grant-id", "diag_" + "a" * 24, 0),
        ("agent-stderr", "--launch-approval-id", "p996_" + "A" * 43, 0),
        ("disconnect", "--launch-approval-id", "p996_" + "A" * 43, 2),
        ("echo", "--launch-approval-id", "p996_" + "A" * 43, 2),
    ],
    ids=("approval", "diagnostic", "agent-stderr", "disconnect", "echo"),
)
def test_pinned_acpx_one_shot_handoff(tmp_path: Path, mode: str, flag: str, value: str, expected_exit: int) -> None:
    try:
        acpx = pinned_acpx_command()
    except AcpxClientError as exc:
        pytest.skip(str(exc))
    workspace = tmp_path / "workspace with spaces"
    workspace.mkdir()
    config = workspace / ".acpxrc.json"
    config.write_bytes(b"invalid workspace client config")
    home = tmp_path / "home"
    user_config = home / ".acpx" / "config.json"
    user_config.parent.mkdir(parents=True)
    user_config.write_bytes(b"invalid user client config")
    client_state = tmp_path / "unexpected-client-state"
    launch = one_shot_acpx(
        acpx=acpx,
        workspace=workspace,
        agent_argv=[acpx[0], str(_AGENT), mode],
        flag=flag,
        handle=value,
        prompt="inert prompt",
        timeout_seconds=10,
    )
    env = {key: item for key, item in os.environ.items() if key.upper() in _HOST}
    env.update(HOME=str(home), USERPROFILE=str(home), ACPX_HOME=str(client_state))
    process = launch.spawn(env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        stdout, stderr = process.communicate(timeout=25)
    finally:
        if process.poll() is None:
            process_tree.kill_tree(process)
            process.wait(timeout=5)

    assert value not in stdout and value not in stderr and all(value not in arg for arg in launch.command)
    assert value not in repr(launch)
    with pytest.raises(TypeError, match="process-local"):
        pickle.dumps(launch)
    assert process.returncode == expected_exit, stderr
    records = [json.loads(line) for line in stdout.splitlines()]
    checks = [row["result"]["transportChecks"] for row in records if "transportChecks" in row.get("result", {})]
    assert checks == [{"intended": True, "inherited": False, "grandchildExit": 0, "workspace": True}]
    if expected_exit == 0:
        assert any(row.get("method") == "session/prompt" and isinstance(row.get("id"), int) for row in records)
        assert any(row.get("result", {}).get("stopReason") == "end_turn" for row in records)
        assert stderr == ""
    else:
        assert stderr == "acpx one-shot session failed\n"
    assert config.read_bytes() == b"invalid workspace client config"
    assert user_config.read_bytes() == b"invalid user client config"
    assert not client_state.exists()
    assert list(workspace.iterdir()) == [config]
