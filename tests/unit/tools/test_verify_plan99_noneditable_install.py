from __future__ import annotations

import os
from pathlib import Path

import pytest

import tools.verify_plan99_noneditable_install as verifier
from tests.support import child_keyring
from tools.verify_plan99_noneditable_install import (
    HOSTILE_PROVIDER_KEY,
    HOSTILE_SHARED_SECRET,
    VerificationError,
    assert_no_secret_values,
    build_offline_commands,
    installed_script_path,
    parse_live_output,
    select_wheel,
    validate_live_prerequisites,
)


def test_select_wheel_requires_exactly_one_wheel(tmp_path):
    with pytest.raises(VerificationError, match="exactly one wheel"):
        select_wheel(tmp_path)
    first = tmp_path / "optimus_cost_agent-0.1.0-py3-none-any.whl"
    first.write_bytes(b"wheel-one")
    assert select_wheel(tmp_path) == first.resolve()
    (tmp_path / "second-0.1.0-py3-none-any.whl").write_bytes(b"wheel-two")
    with pytest.raises(VerificationError, match="exactly one wheel"):
        select_wheel(tmp_path)


def test_installed_script_path_uses_scripts_on_windows_and_bin_on_posix(tmp_path):
    assert installed_script_path(tmp_path / "venv", "optimus-agent", windows=True) == (tmp_path / "venv" / "Scripts" / "optimus-agent.exe")
    assert installed_script_path(tmp_path / "venv", "optimus-agent", windows=False) == (tmp_path / "venv" / "bin" / "optimus-agent")


def test_offline_commands_build_isolated_environment_without_editable_install(tmp_path):
    wheel = tmp_path / "optimus_cost_agent-0.1.0-py3-none-any.whl"
    venv = tmp_path / "venv"
    commands = build_offline_commands(
        uv_executable="uv",
        venv_root=venv,
        wheel_path=wheel,
        windows=True,
    )
    rendered = "\n".join(" ".join(command) for command in commands)
    assert "--editable" not in rendered
    assert " -e " not in f" {rendered} "
    assert commands[0] == ["uv", "venv", str(venv), "--python", "3.14", "--clear"]
    assert commands[1] == [
        "uv",
        "pip",
        "install",
        "--python",
        str(venv / "Scripts" / "python.exe"),
        str(wheel),
    ]


def test_live_mode_requires_real_acpx_and_explicit_report(tmp_path):
    with pytest.raises(VerificationError, match="--report"):
        validate_live_prerequisites(acpx_command=["acpx"], report_path=None)
    with pytest.raises(VerificationError, match="acpx"):
        validate_live_prerequisites(
            acpx_command=[],
            report_path=tmp_path / "plan99-evidence.md",
        )


def test_live_mode_offers_no_acpx_override_and_drives_only_the_pinned_acpx():
    """An --acpx override could name any executable on PATH, including the frozen global 0.12 or an npm shim."""
    with pytest.raises(SystemExit):
        verifier.main(["--wheel-dir", "w", "--scratch-root", "s", "--live", "--acpx", "acpx"])
    source = Path("tools/verify_plan99_noneditable_install.py").read_text(encoding="utf-8")
    assert "acpx = resolve_pinned_acpx()[0]" in source


def test_sanitized_evidence_rejects_secret_values():
    with pytest.raises(VerificationError, match="secret value"):
        assert_no_secret_values(
            f"gateway startup accidentally included {HOSTILE_PROVIDER_KEY}",
            secret_values=(HOSTILE_PROVIDER_KEY, HOSTILE_SHARED_SECRET),
        )


def test_live_prerequisites_check_acpx_redis_and_credentials(tmp_path, monkeypatch):
    (tmp_path / ".env.gateway").write_text("OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=omitted\n")  # pragma: allowlist secret - placeholder

    class ReachableSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    reported = {"stdout": "0.23.0\n"}
    version_commands: list[list[str]] = []

    def fake_run(command, *args, **kwargs):
        version_commands.append(list(command))
        return type("Result", (), {"returncode": 0, "stdout": reported["stdout"], "stderr": ""})()

    monkeypatch.setattr(verifier, "pinned_acpx_version", lambda: "0.23.0")
    monkeypatch.setattr(verifier.subprocess, "run", fake_run)
    monkeypatch.setattr(verifier.socket, "create_connection", lambda *args, **kwargs: ReachableSocket())

    verifier.validate_live_prerequisites(
        acpx_command=["node", "C:/x/cli.js"],
        report_path=tmp_path / "report.md",
        config_root=tmp_path,
        environ={"OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379"},
    )
    assert version_commands == [["node", "C:/x/cli.js", "--version"]]

    # The frozen global 0.12 install, a pre-release or a decorated version string does not satisfy the live check.
    for other in ("0.12.0\n", "0.23.0-beta.1\n", "acpx 0.23.0\n"):
        reported["stdout"] = other
        with pytest.raises(VerificationError, match="pinned version 0.23.0"):
            verifier.validate_live_prerequisites(
                acpx_command=["node", "C:/x/cli.js"],
                report_path=tmp_path / "report.md",
                config_root=tmp_path,
                environ={"OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379"},
            )


_OPTIONS = '[{"optionId":"approve","kind":"allow_once"},{"optionId":"cancel","kind":"reject_once"}]'
_REQUEST = '{"jsonrpc":"2.0","id":3,"method":"session/request_permission","params":{"options":' + _OPTIONS + "}}"
_APPROVED = '{"jsonrpc":"2.0","id":3,"result":{"outcome":{"outcome":"selected","optionId":"approve"}}}'
_PERMISSION = _REQUEST + "\n" + _APPROVED
_END_TURN = '{"jsonrpc":"2.0","id":2,"result":{"stopReason":"end_turn"}}'


def test_parse_live_output_requires_end_turn_and_permission_evidence():
    records = parse_live_output(f"{_PERMISSION}\n{_END_TURN}\n")
    assert len(records) == 3
    with pytest.raises(VerificationError, match="end-turn"):
        parse_live_output(f"{_PERMISSION}\n")
    with pytest.raises(VerificationError, match="permission"):
        parse_live_output(f"{_END_TURN}\n")


@pytest.mark.parametrize(
    "reply",
    [
        '{"jsonrpc":"2.0","id":3,"result":{"outcome":{"outcome":"selected","optionId":"cancel"}}}',
        '{"jsonrpc":"2.0","id":3,"result":{"outcome":{"outcome":"cancelled"}}}',
        '{"jsonrpc":"2.0","id":4,"result":{"outcome":{"outcome":"selected","optionId":"approve"}}}',
        '{"jsonrpc":"2.0","id":3,"result":{"outcome":{"outcome":"selected","optionId":"something-else"}}}',
    ],
    ids=["denied", "cancelled", "reply-to-another-request", "option-not-offered"],
)
def test_a_request_that_was_not_approved_is_not_approval_evidence(reply):
    with pytest.raises(VerificationError, match="permission"):
        parse_live_output(f"{_REQUEST}\n{reply}\n{_END_TURN}\n")


@pytest.mark.parametrize("kind", ["allow_typo", "allowed", "reject_once", ""])
def test_only_an_allow_once_or_allow_always_option_counts_as_approval(kind):
    options = '[{"optionId":"approve","kind":"' + kind + '"}]'
    request = '{"jsonrpc":"2.0","id":3,"method":"session/request_permission","params":{"options":' + options + "}}"
    with pytest.raises(VerificationError, match="permission"):
        parse_live_output(f"{request}\n{_APPROVED}\n{_END_TURN}\n")
    always = request.replace(f'"kind":"{kind}"', '"kind":"allow_always"')
    assert parse_live_output(f"{always}\n{_APPROVED}\n{_END_TURN}\n")


def test_parse_live_output_takes_evidence_only_from_json_rpc_records():
    """Words in a non-JSON-RPC record (an acpx lifecycle or error record) are not protocol evidence."""
    lookalikes = '{"event":"permission_request"}\n{"stop_reason":"end_turn","approved":true}\n'
    with pytest.raises(VerificationError, match="no usable JSON-RPC evidence"):
        parse_live_output(lookalikes)
    with pytest.raises(VerificationError, match="permission"):
        parse_live_output(lookalikes + f"{_END_TURN}\n")


def test_script_delegates_acp_protocol_to_acpx():
    source = Path("tools/verify_plan99_noneditable_install.py").read_text(encoding="utf-8")
    for required in ('"--format"', '"--approve-all"', '"--cwd"', "*agent,", '"exec"'):
        assert required in source
    for forbidden in ('"--agent"', '"initialize"', '"session/new"', '"session/prompt"', "Content-Length"):
        assert forbidden not in source


def test_hostile_env_gateway_fixture_uses_resolver_readable_variable_names():
    """Regression guard: wrong var names make 'ignored' probes vacuously true."""
    contents = verifier.HOSTILE_ENV_GATEWAY_CONTENTS
    assert "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=" in contents
    assert "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=" in contents
    assert HOSTILE_PROVIDER_KEY in contents
    assert HOSTILE_SHARED_SECRET in contents
    # These names are NEVER read by resolve_provider_credentials / resolve_shared_secret.
    assert "OPENAI_API_KEY=" not in contents
    assert contents.count("OPTIMUS_API_KEY=") == 0


def test_live_gateway_log_status_uses_live_workspace_path():
    source = Path("tools/verify_plan99_noneditable_install.py").read_text(encoding="utf-8")
    assert 'gateway_log = workspace / ".optimus" / "local-gateway.log"' in source
    assert 'gateway_log = Path(str(paths["gateway_log"]))' not in source


def test_safe_env_sets_redis_and_gateway_defaults_only_when_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTIMUS_REDIS_URL", raising=False)
    monkeypatch.delenv("OPTIMUS_GATEWAY_URL", raising=False)
    monkeypatch.delenv("OPTIMUS_API_KEY", raising=False)
    env = verifier._safe_env(config_root=tmp_path)
    assert env["OPTIMUS_REDIS_URL"] == "redis://127.0.0.1:6379/0"
    assert env["OPTIMUS_GATEWAY_URL"] == "http://127.0.0.1:8765"
    assert env["OPTIMUS_CONFIG_ROOT"] == str(tmp_path)

    monkeypatch.setenv("OPTIMUS_REDIS_URL", "redis://127.0.0.1:6380/1")
    monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:9000")
    env_override = verifier._safe_env(config_root=tmp_path)
    assert env_override["OPTIMUS_REDIS_URL"] == "redis://127.0.0.1:6380/1"
    assert env_override["OPTIMUS_GATEWAY_URL"] == "http://127.0.0.1:9000"


def test_live_acpx_command_uses_posix_cwd_and_names_the_wrapper_through_agent_config():
    source = Path("tools/verify_plan99_noneditable_install.py").read_text(encoding="utf-8")
    assert "workspace.as_posix()" in source
    # acpx 0.23 takes the wrapper as an argv element in the run's .acpxrc.json, not as raw --agent text.
    assert 'agent_config(workspace, "optimus-plan99", [str(wrapper)])' in source
    assert "wrapper.as_posix()" not in source


# --- Plan 12.2 Task 12: packaged extraction --------------------------------------------------------


def _extraction(venv: Path, **changes: object) -> dict[str, object]:
    values: dict[str, object] = {
        "context_engine": str(venv / "Lib" / "site-packages" / "context_engine" / "__init__.py"),
        "host_modules_after_engine_import": [],
        "model_policy": str(venv / "Lib" / "site-packages" / "optimus_model_policy" / "__init__.py"),
        "defaults": str(venv / "Lib" / "site-packages" / "optimus_model_policy" / "defaults.yaml"),
        "policy_version": "2026-10-02.1",
        "effective_hash": "a" * 64,
    }
    return {**values, **changes}


def test_extraction_evidence_accepts_only_an_isolated_engine_import_with_packaged_defaults(tmp_path):
    venv, repo = tmp_path / "venv", tmp_path / "repo"

    verifier.validate_extraction_evidence(_extraction(venv), venv_root=venv, repo_root=repo)

    bad = {
        "host module": _extraction(venv, host_modules_after_engine_import=["optimus"]),
        "no host report": _extraction(venv, host_modules_after_engine_import=None),
        "source checkout": _extraction(venv, context_engine=str(repo / "src" / "context_engine" / "__init__.py")),
        "outside venv": _extraction(venv, defaults=str(tmp_path / "elsewhere" / "defaults.yaml")),
        "defaults not loaded": _extraction(venv, effective_hash=""),
    }
    for values in bad.values():
        with pytest.raises(VerificationError):
            verifier.validate_extraction_evidence(values, venv_root=venv, repo_root=repo)


def test_the_extraction_probe_reports_a_clean_engine_import_and_is_caught_in_a_checkout(tmp_path):
    """The real probe script, run in this repository's editable environment: `context_engine` loads
    no host package, the packaged defaults load, and the validator refuses the source checkout."""
    import json
    import subprocess
    import sys

    script = tmp_path / "probe.py"
    script.write_text(verifier.EXTRACTION_PROBE, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env=child_keyring.environment(os.environ),
    )
    values = json.loads(result.stdout)

    assert values["host_modules_after_engine_import"] == []
    assert Path(values["defaults"]).name == "defaults.yaml" and values["effective_hash"]
    with pytest.raises(VerificationError, match="inside repository checkout"):
        verifier.validate_extraction_evidence(values, venv_root=Path(sys.prefix), repo_root=Path(__file__).resolve().parents[3])


def test_the_extraction_probe_detects_a_host_package_loaded_with_the_engine(tmp_path):
    """Fable CP4 review MINOR-6: the probe itself, not only the validator, sees a host import."""
    import json
    import subprocess
    import sys

    script = tmp_path / "tainted_probe.py"
    script.write_text("import optimus.acp.conversation\n" + verifier.EXTRACTION_PROBE, encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
        env=child_keyring.environment(os.environ),
    )
    values = json.loads(result.stdout)

    assert "optimus" in values["host_modules_after_engine_import"]
    with pytest.raises(VerificationError, match="context_engine imported host packages"):
        verifier.validate_extraction_evidence(values, venv_root=Path(sys.prefix), repo_root=tmp_path / "elsewhere")
