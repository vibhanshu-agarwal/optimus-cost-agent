"""Bounded POSIX regressions for the planning readers' opened-file contract (#920)."""

import os
import subprocess
import sys

import pytest

from tests.support import child_keyring


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX FIFO")
@pytest.mark.parametrize("operation", ["range", "verify"])
def test_planning_fifo_swapped_after_check_is_refused(tmp_path, operation):
    script = r"""
import os
import sys
from pathlib import Path
from optimus.agent.planning_loop import PlanningReadError, PlanningReadRequest, verify_planning_source_hash
from optimus.guardrails.pre_tool import PreToolGuard
from optimus.loops.tools import GuardedLoopToolExecutor
from optimus.runtime.modes import ExecutionMode

root = Path(sys.argv[1])
operation = sys.argv[2]
target = root / "source.py"
target.write_bytes(b"original")
original_is_file = Path.is_file
original_open = os.open
opened = []
swapped = False

def replace_after_check(path):
    global swapped
    result = original_is_file(path)
    if path == target and result and not swapped:
        swapped = True
        path.unlink()
        os.mkfifo(path)
    return result

def track_open(path, flags, *args, **kwargs):
    fd = original_open(path, flags, *args, **kwargs)
    if Path(path) == target:
        opened.append(fd)
    return fd

Path.is_file = replace_after_check
os.open = track_open
try:
    if operation == "range":
        guard = PreToolGuard.for_workspace(workspace_root=root, allowed_network_hosts=())
        GuardedLoopToolExecutor(guard=guard).read_file_range(
            workspace_root=root, run_id="run-1", session_id="session-1",
            execution_mode=ExecutionMode.PLAN,
            request=PlanningReadRequest(path="source.py", start_byte=0, end_byte=4),
        )
    else:
        verify_planning_source_hash(workspace_root=root, path="source.py", expected_sha256="0" * 64)
except PlanningReadError as exc:
    assert exc.code == "PLANNING_READ_FILE_NOT_FOUND", exc.code
else:
    raise AssertionError("non-regular planning input was accepted")

assert swapped and len(opened) == 1, (swapped, opened)
try:
    os.fstat(opened[0])
except OSError:
    pass
else:
    raise AssertionError("refused descriptor was not closed")
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), operation],
        capture_output=True,
        text=True,
        timeout=15,
        env=child_keyring.environment(os.environ),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
