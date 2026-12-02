from __future__ import annotations

import subprocess
from subprocess import Popen as start_child
from subprocess import run as run_child
from typing import Any

import pytest

from tests.unit.tools.conftest import protect_qualification_module


@pytest.fixture()
def qualification_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    protect_qualification_module("test_plan12_memory_m2c_qualification.py", monkeypatch)


def _unexpected_child(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("qualification guard delegated to the child launcher")


@pytest.mark.usefixtures("qualification_guard")
@pytest.mark.parametrize(
    ("args", "options"),
    [
        (["docker", "version"], {}),
        ([r"C:\Program Files\Docker\DOCKER.EXE"], {}),
        (["/usr/bin/docker"], {}),
        (["display-name"], {"executable": "/usr/bin/docker"}),
        ("docker version", {}),
        (["unknown-command"], {"shell": True}),
    ],
)
def test_the_guard_refuses_docker_before_launch_through_an_imported_popen(
    monkeypatch: pytest.MonkeyPatch,
    args: str | list[str],
    options: dict[str, Any],
) -> None:
    monkeypatch.setattr(start_child, "_execute_child", _unexpected_child)
    with pytest.raises(pytest.fail.Exception, match="qualification unit tests"):
        start_child(args, **options)


@pytest.mark.usefixtures("qualification_guard")
def test_the_guard_refuses_docker_through_an_imported_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(start_child, "_execute_child", _unexpected_child)
    with pytest.raises(pytest.fail.Exception, match="qualification unit tests"):
        run_child(["docker", "version"], check=False)


@pytest.mark.usefixtures("qualification_guard")
def test_the_guard_allows_git() -> None:
    result = subprocess.run(["git", "--version"], check=True, capture_output=True, text=True)
    assert result.stdout.startswith("git version ")


@pytest.mark.parametrize(
    "module",
    [
        "test_plan12_memory_m1_evaluate.py",
        "test_plan12_memory_m1_scale.py",
        "test_plan12_memory_m2a.py",
        "test_plan12_memory_m2b.py",
        "test_plan12_memory_m2b_launch.py",
        "test_plan12_memory_m2b_paid.py",
        "test_plan12_memory_m2b_production_bytes.py",
        "test_plan12_memory_m2c_launch.py",
        "test_plan12_memory_m2c_qualification.py",
    ],
)
def test_the_guard_protects_each_audited_qualification_module(module: str, monkeypatch: pytest.MonkeyPatch) -> None:
    protect_qualification_module(module, monkeypatch)
    monkeypatch.setattr(start_child, "_execute_child", _unexpected_child)
    with pytest.raises(pytest.fail.Exception, match="Docker cannot run"):
        run_child(["docker", "version"], check=False)


def test_the_guard_leaves_other_modules_unpatched(monkeypatch: pytest.MonkeyPatch) -> None:
    original = start_child.__init__
    protect_qualification_module("test_process_tree.py", monkeypatch)
    assert start_child.__init__ is original
