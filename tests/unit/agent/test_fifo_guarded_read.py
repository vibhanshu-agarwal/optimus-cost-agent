"""A FIFO swapped in after the runner checks a file must not stall a guarded read (#905)."""

import os
import subprocess
import sys

import pytest

from tests.support import child_keyring


@pytest.mark.skipif(os.name == "nt", reason="requires POSIX FIFO")
@pytest.mark.parametrize("kind", ["read", "before_write"])
def test_fifo_read_does_not_wait_and_preserves_write_boundary(tmp_path, kind):
    # The subprocess timeout converts the old indefinitely blocking open into a bounded failure.
    script = r"""
import asyncio
import errno
import os
import stat
import sys
from pathlib import Path
from optimus.agent.tools import AgentToolbox
from tests.support.contract_doubles import contract_call_scope
from tests.unit.agent.test_directive_path_characters import _drive, _SamePlan

root = Path(sys.argv[1])
kind = sys.argv[2]
fifo = root / "pipe.txt"
fifo.write_text("ordinary file")
original_read = AgentToolbox.read_file
refusals = []
def swap_then_read(self, path, **kwargs):
    if Path(path) == fifo:
        fifo.unlink()
        os.mkfifo(fifo)
        try:
            return original_read(self, path, **kwargs)
        except OSError as exc:
            refusals.append(exc.errno)
            raise
    return original_read(self, path, **kwargs)
AgentToolbox.read_file = swap_then_read
plan = "READ pipe.txt\nWRITE out.py\nX = 1\n" if kind == "read" else "WRITE pipe.txt\nnew\nTEST pytest -q\n"
with contract_call_scope():
    result, outbound, runner, records = asyncio.run(_drive(root, _SamePlan(plan)))
assert refusals == [errno.EINVAL], refusals
assert stat.S_ISFIFO(fifo.stat().st_mode)
if kind == "read":
    assert (root / "out.py").read_text() == "X = 1\n"
else:
    assert result["_meta"]["runStopReason"] == "WRITE_DIRECTIVE_NOT_EXECUTED"
    assert not runner.commands
"""
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), kind],
        capture_output=True,
        text=True,
        timeout=60,
        env=child_keyring.environment(os.environ),
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
