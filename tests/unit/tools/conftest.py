from __future__ import annotations

import inspect
import ntpath
import os
import subprocess
from collections.abc import Iterator
from functools import wraps
from typing import Any

import pytest

_QUALIFICATION_UNIT_FILES = frozenset(
    {
        "test_plan12_memory_m1_evaluate.py",
        "test_plan12_memory_m1_scale.py",
        "test_plan12_memory_m2a.py",
        "test_plan12_memory_m2b.py",
        "test_plan12_memory_m2b_launch.py",
        "test_plan12_memory_m2b_paid.py",
        "test_plan12_memory_m2b_production_bytes.py",
        "test_plan12_memory_m2c_launch.py",
        "test_plan12_memory_m2c_qualification.py",
    }
)
_DOCKER_EXECUTABLES = {"docker", "docker.exe", "docker.com", "docker.bat", "docker.cmd"}


@pytest.fixture(autouse=True)
def refuse_qualification_docker_launches(request: pytest.FixtureRequest) -> Iterator[None]:
    # Some qualification tests undo their own monkeypatches before the test ends.
    with pytest.MonkeyPatch.context() as guard_patch:
        protect_qualification_module(request.node.path.name, guard_patch)
        yield


def protect_qualification_module(module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Catch a missing Docker double before a Python subprocess can reach the host (#769)."""
    if module not in _QUALIFICATION_UNIT_FILES:
        return

    start = subprocess.Popen.__init__
    signature = inspect.signature(start)

    @wraps(start)
    def guarded_start(process: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:
        bound = signature.bind(process, *args, **kwargs).arguments
        command = bound["args"]
        if bound.get("shell") or not isinstance(command, (list, tuple)) or not command:
            pytest.fail("Use a direct argv list or tuple in qualification unit tests")

        executable = bound.get("executable") or command[0]
        if ntpath.basename(os.fsdecode(executable)).rstrip(" .").casefold() in _DOCKER_EXECUTABLES:
            pytest.fail(f"Docker cannot run in qualification unit tests ({executable})")

        start(process, *args, **kwargs)

    # Patch the method on the shared class so earlier imports of Popen and run also reach the guard.
    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_start)
