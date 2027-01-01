"""The pinned acpx resolver and the per-run agent config (#748 step 6), plus the guard that keeps maintained runners off
the global acpx on PATH."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from tools import acpx_runner_cli as cli
from tools.tracked_repository_files import tracked_repository_files

_ROOT = Path(__file__).resolve().parents[3]


def _pinned_root(tmp_path: Path, *, pin: str = "0.23.0", installed: str | None = "0.23.0") -> Path:
    root = tmp_path / "acp_scenarios"
    root.mkdir()
    (root / "package.json").write_text(json.dumps({"dependencies": {"acpx": pin}}), encoding="utf-8")
    if installed is not None:
        package = root / "node_modules" / "acpx"
        (package / "dist").mkdir(parents=True)
        (package / "package.json").write_text(json.dumps({"version": installed}), encoding="utf-8")
    return root


def _completed(stdout: str, returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


def test_the_repository_pins_acpx_to_an_exact_version() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", cli.pinned_acpx_version())


def test_a_version_range_is_not_a_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "PINNED_ACPX_ROOT", _pinned_root(tmp_path, pin="^0.23.0"))
    with pytest.raises(cli.AcpxClientError, match="exact version"):
        cli.pinned_acpx_version()


def test_the_pinned_acpx_runs_its_cli_js_on_node_not_a_cmd_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _pinned_root(tmp_path)
    monkeypatch.setattr(cli, "PINNED_ACPX_ROOT", root)
    monkeypatch.setattr(cli.shutil, "which", lambda name: r"C:\node\node.exe" if name == "node" else None)
    calls: list[list[str]] = []
    monkeypatch.setattr(cli.subprocess, "run", lambda argv, **_: calls.append(argv) or _completed("0.23.0\n"))

    command, version = cli.resolve_pinned_acpx()

    assert command == [r"C:\node\node.exe", str(root / "node_modules" / "acpx" / "dist" / "cli.js")]
    assert version == "0.23.0"
    assert calls == [[*command, "--version"]]


@pytest.mark.parametrize(("installed", "found"), [(None, "None"), ("0.12.0", "'0.12.0'")])
def test_a_missing_or_other_installed_acpx_is_refused_with_the_install_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: str | None, found: str
) -> None:
    root = _pinned_root(tmp_path, installed=installed)
    monkeypatch.setattr(cli, "PINNED_ACPX_ROOT", root)
    with pytest.raises(cli.AcpxClientError, match=rf"found {re.escape(found)}.*npm ci --ignore-scripts --prefix"):
        cli.resolve_pinned_acpx()


def test_no_node_on_path_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "PINNED_ACPX_ROOT", _pinned_root(tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _name: None)
    with pytest.raises(cli.AcpxClientError, match="node is not on PATH"):
        cli.resolve_pinned_acpx()


@pytest.mark.parametrize(("stdout", "returncode"), [("0.22.0\n", 0), ("", 1), ("0.23.0\n", 2)])
def test_a_cli_that_reports_another_version_or_fails_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str, returncode: int
) -> None:
    monkeypatch.setattr(cli, "PINNED_ACPX_ROOT", _pinned_root(tmp_path))
    monkeypatch.setattr(cli.shutil, "which", lambda _name: "node")
    monkeypatch.setattr(cli.subprocess, "run", lambda *_a, **_k: _completed(stdout, returncode))
    with pytest.raises(cli.AcpxClientError, match="expected 0.23.0"):
        cli.resolve_pinned_acpx()


def test_a_run_names_its_agent_by_argv_and_removes_the_config_afterwards(tmp_path: Path) -> None:
    argv = [r"C:\Program Files\Optimus\optimus-agent.exe", "--workspace-root", r"C:\work space\a\b", "--note", 'say "hi"']
    config = tmp_path / ".acpxrc.json"
    with cli.agent_config(tmp_path, "optimus-collector", argv) as agent:
        assert agent == ["optimus-collector"]
        assert json.loads(config.read_text(encoding="utf-8")) == {"agents": {"optimus-collector": {"argv": argv}}}
    assert not config.exists()


def test_the_config_is_removed_when_the_run_fails(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="acpx died"), cli.agent_config(tmp_path, "optimus-x", ["agent.exe"]):
        raise RuntimeError("acpx died")
    assert not (tmp_path / ".acpxrc.json").exists()


def test_two_runs_in_one_workspace_one_after_the_other_both_work(tmp_path: Path) -> None:
    for session in ("evidence-1", "evidence-2"):
        with cli.agent_config(tmp_path, "optimus-collector", ["agent.exe", "--launch-session-id", session]):
            assert session in (tmp_path / ".acpxrc.json").read_text(encoding="utf-8")
    assert not (tmp_path / ".acpxrc.json").exists()


def test_an_existing_config_is_neither_overwritten_nor_removed(tmp_path: Path) -> None:
    config = tmp_path / ".acpxrc.json"
    config.write_text('{"agents": {"mine": {"argv": ["operator.exe"]}}}\n', encoding="utf-8")
    with pytest.raises(cli.AcpxClientError, match="already exists"), cli.agent_config(tmp_path, "optimus-x", ["agent.exe"]):
        pass
    assert config.read_text(encoding="utf-8") == '{"agents": {"mine": {"argv": ["operator.exe"]}}}\n'


def test_a_config_someone_else_rewrote_during_the_run_is_left_alone(tmp_path: Path) -> None:
    config = tmp_path / ".acpxrc.json"
    with cli.agent_config(tmp_path, "optimus-x", ["agent.exe"]):
        config.write_text("{}\n", encoding="utf-8")
    assert config.read_text(encoding="utf-8") == "{}\n"


@pytest.mark.parametrize(
    ("name", "argv"), [("Optimus", ["a.exe"]), ("optimus x", ["a.exe"]), ("optimus-x", []), ("optimus-x", ["a.exe", ""])]
)
def test_a_bad_agent_name_or_argv_is_refused_before_anything_is_written(tmp_path: Path, name: str, argv: list[str]) -> None:
    with pytest.raises(cli.AcpxClientError), cli.agent_config(tmp_path, name, argv):
        pass
    assert not (tmp_path / ".acpxrc.json").exists()


def test_a_replacement_with_the_same_bytes_is_left_alone(tmp_path: Path) -> None:
    """Same content, different file: an operator who saved an identical config during the run keeps it."""
    config = tmp_path / ".acpxrc.json"
    with cli.agent_config(tmp_path, "optimus-x", ["agent.exe"]):
        twin = tmp_path / "twin.json"
        twin.write_bytes(config.read_bytes())
        os.replace(twin, config)
    assert json.loads(config.read_text(encoding="utf-8")) == {"agents": {"optimus-x": {"argv": ["agent.exe"]}}}


def test_a_crlf_rewrite_of_the_same_json_is_left_alone(tmp_path: Path) -> None:
    config = tmp_path / ".acpxrc.json"
    with cli.agent_config(tmp_path, "optimus-x", ["agent.exe"]):
        crlf = config.read_bytes().replace(b"\n", b"\r\n")
        twin = tmp_path / "twin.json"
        twin.write_bytes(crlf)
        os.replace(twin, config)
    assert config.read_bytes() == crlf


@pytest.mark.parametrize(
    "handle",
    [
        ["--launch-approval-id", "h-1"],
        ["--launch-approval-id=h-1"],
        ["--launch-appr", "h-1"],
        ["--launch-a=h-1"],
        ["--diagnostic-grant-id", "g-1"],
        ["--diagnostic-grant-id=g-1"],
        ["--diag", "g-1"],
        ["--di=g-1"],
    ],
)
def test_a_one_shot_launch_handle_never_reaches_a_workspace_file(tmp_path: Path, handle: list[str]) -> None:
    """Every spelling optimus-agent's argparse accepts: the flag, flag=value, and an unambiguous prefix."""
    with pytest.raises(cli.AcpxClientError, match="durable approval"), cli.agent_config(tmp_path, "optimus-x", ["agent.exe", *handle]):
        pass
    assert list(tmp_path.iterdir()) == []


def test_the_agents_other_options_are_not_mistaken_for_handles() -> None:
    argv = [
        "agent.exe",
        "--workspace-root",
        "C:/w",
        "--launch-session-id",
        "s-1",
        "--debug-trace",
        "--debug-log=C:/l",
        "--no-auto-start",
        "--with-local-phoenix",
        "--expected-durable-approval",
        "d",
        "--model",
        "auto",
        "--d",
        "-l",
    ]
    assert cli.launch_handle_options(argv) == ["--diagnostic-grant-id"]  # "--d" alone is a prefix argparse would expand
    assert cli.launch_handle_options(argv[:-2]) == []


def test_the_files_only_resolution_starts_no_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _pinned_root(tmp_path)
    monkeypatch.setattr(cli, "PINNED_ACPX_ROOT", root)
    monkeypatch.setattr(cli.shutil, "which", lambda _name: "node")
    monkeypatch.setattr(cli.subprocess, "run", pytest.fail)
    assert cli.pinned_acpx_command() == ["node", str(root / "node_modules" / "acpx" / "dist" / "cli.js")]


@pytest.mark.parametrize("prompt", ["", "line\nfeed", "carriage\rreturn", "nul\x00byte"], ids=("empty", "LF", "CR", "NUL"))
def test_one_shot_rejects_invalid_prompt_before_executable_lookup(tmp_path: Path, prompt: str) -> None:
    with pytest.raises(cli.AcpxClientError, match="invalid one-shot session inputs"):
        cli.one_shot_acpx(
            acpx=["node", "cli.js"],
            workspace=tmp_path,
            agent_argv=["agent"],
            flag="--launch-approval-id",
            handle="p996_" + "A" * 43,
            prompt=prompt,
            timeout_seconds=30,
        )


# Tools frozen with evidence recorded against the global acpx 0.12.0, which they must keep resolving from PATH: the FU-9
# and FU-10 resolver (tools/acpx_runner_cli.py::resolve_acpx), Plan 12.10 M1 scale, the Plan 11.24 probe and the Plan
# 9.87 / 9.88 capture runners. A new or maintained runner uses resolve_pinned_acpx.
_FROZEN_PATH_ACPX = {
    "tools/acpx_runner_cli.py",
    "tools/plan12_memory/m1_scale.py",
    "tools/probe_p11_zed_session_load.py",
    "tools/run_plan987_acpx_live_evidence.py",
    "tools/run_plan988_fu4b_live_evidence.py",
}


def test_only_frozen_tools_resolve_acpx_from_path() -> None:
    lookup = re.compile(r"""which\(\s*["']acpx["']""")
    found = {
        path.relative_to(_ROOT).as_posix()
        for path in tracked_repository_files(_ROOT, pathspecs=["tools", "src"])
        if path.suffix == ".py" and lookup.search(path.read_text(encoding="utf-8"))
    }
    assert found <= _FROZEN_PATH_ACPX, (
        f"resolve acpx with tools.acpx_runner_cli.resolve_pinned_acpx instead: {sorted(found - _FROZEN_PATH_ACPX)}"
    )
