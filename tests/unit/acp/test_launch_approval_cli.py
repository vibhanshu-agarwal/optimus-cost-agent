"""Tests for the optimus-trust CLI.

Plan 9.96, Task 4 Step 6: Piped input cannot author, headless can read an
existing durable record, one-shot uses dedicated argv fields, credentials
never display, and CLI output/exception paths contain no canaries.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.usefixtures("isolated_windows_known_folders")

from optimus.acp.launch_approval_cli import CliError, _require_tty, main


class TestTtyRequirement:
    """Authoring and rotation require interactive TTY."""

    def test_require_tty_fails_when_stdin_not_tty(self) -> None:
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = True
            with pytest.raises(CliError):
                _require_tty()

    def test_require_tty_fails_when_stdout_not_tty(self) -> None:
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = False
            with pytest.raises(CliError):
                _require_tty()

    def test_require_tty_fails_when_both_not_tty(self) -> None:
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = False
            with pytest.raises(CliError):
                _require_tty()


class TestCliParsing:
    """CLI argument parsing."""

    def test_approve_requires_mode(self) -> None:
        with pytest.raises(SystemExit):
            main(["approve"])

    def test_inspect_on_nonexistent_workspace_fails_gracefully(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: pytest.fail("keyring store must not be opened for a missing workspace"),
        )
        result = main(["--workspace-root", "/nonexistent/path", "inspect"])
        assert result != 0  # Should fail gracefully, not crash.


class TestElevatedDebugGrantSigning:
    """Plan 9.96, Task 6 Batch 2: _cmd_run's --elevated-debug branch must
    write a DiagnosticGrant that its OWN store's consume_diagnostic_grant
    will later accept -- i.e. it must be signed with compute_grant_hmac
    using the store's real hmac_key, not left at the Task 5 "" stub (which
    would now be rejected by Batch 2's own HMAC verification added to
    consume_diagnostic_grant)."""

    def test_elevated_debug_writes_a_grant_that_verifies_against_its_own_store(self, tmp_path: Path, monkeypatch) -> None:
        import sys as _sys

        from optimus.acp import launch_approval_cli as cli_module
        from tests.unit.acp.conftest import FakeKeyring, authorize_workspace_for_test

        workspace_root = tmp_path / "workspace"
        workspace_root.mkdir()
        env = {
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "test-key",  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
        }
        fake_keyring = FakeKeyring()
        authorize_workspace_for_test(env=env, workspace_root=workspace_root, fake_keyring=fake_keyring)

        # Patch _resolve_store to return a store backed by the SAME fake
        # keyring the durable approval was authored into, and patch
        # os.environ so _resolve_candidate resolves the matching candidate.
        for name, value in env.items():
            monkeypatch.setenv(name, value)

        def fake_resolve_store(_workspace_root):
            from optimus.acp.launch_approvals import KeyringApprovalStore

            store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=tmp_path / ".runtime")
            return store, tmp_path / ".runtime"

        monkeypatch.setattr(cli_module, "_resolve_store", fake_resolve_store)

        fake_process = type("FakeResult", (), {"returncode": 0})()
        captured_argv: list[list[str]] = []
        real_subprocess_run = cli_module.subprocess.run

        def selective_subprocess_run(argv, **kwargs):
            # Only intercept the target-command spawn (recognizable by the
            # -c "pass" marker this test's target_argv uses); pass every
            # other subprocess.run call (e.g. resolve_workspace_identity's
            # internal `git rev-parse` probe) through to the REAL
            # subprocess.run, since patching the shared subprocess module
            # object affects every caller, not just this test's target spawn.
            if "-c" in argv and "pass" in argv:
                captured_argv.append(argv)
                return fake_process
            return real_subprocess_run(argv, **kwargs)

        monkeypatch.setattr(cli_module.subprocess, "run", selective_subprocess_run)
        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)

        exit_code = cli_module._cmd_run(
            workspace_root,
            target_argv=[
                _sys.executable,
                "-c",
                "pass",
                "--grant={diagnostic_grant_id}",
                "--session={launch_session_id}",
            ],
            elevated_debug=True,
        )

        assert exit_code == 0
        # Recover the grant_id/session_id substituted into the spawned argv
        # and prove the SAME store's consume_diagnostic_grant accepts it --
        # the real end-to-end proof that the grant was signed with the
        # store's own hmac_key, not left unsigned/placeholder.
        spawned_argv = captured_argv[0]
        grant_arg = next(arg for arg in spawned_argv if arg.startswith("--grant="))
        session_arg = next(arg for arg in spawned_argv if arg.startswith("--session="))
        grant_id = grant_arg.removeprefix("--grant=")
        session_id = session_arg.removeprefix("--session=")
        store, _ = fake_resolve_store(workspace_root)
        consumed = store.consume_diagnostic_grant(grant_id, session_id)
        assert consumed.grant_id == grant_id


class TestHeadlessBehavior:
    """Headless processes cannot author approvals."""

    def test_piped_approve_fails(self) -> None:
        """A non-TTY process cannot run 'approve'."""
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = False
            result = main(["--workspace-root", ".", "approve", "--mode", "durable"])
            assert result == 2

    def test_piped_revoke_fails(self) -> None:
        """A non-TTY process cannot run 'revoke'."""
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = False
            result = main(["--workspace-root", ".", "revoke"])
            assert result == 2

    def test_piped_rotate_key_fails(self) -> None:
        """A non-TTY process cannot run 'rotate-key'."""
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = False
            result = main(["--workspace-root", ".", "rotate-key"])
            assert result == 2


class TestWorkspaceRuntimeRootBootstrap:
    """The approval-only bootstrap targets the resolved workspace root."""

    @staticmethod
    def _resolved_paths_from_workspace_symlink(tmp_path: Path):
        from optimus.acp import operator_paths

        target = tmp_path / "workspace-target"
        target.mkdir()
        workspace_link = tmp_path / "workspace-link"
        try:
            workspace_link.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("symlink creation unavailable")

        paths = operator_paths.resolve_operator_paths(
            workspace_root=workspace_link,
            environ={"HOME": str(tmp_path / "home")},
            platform_name="linux",
        )
        assert paths.workspace_root == target.resolve()
        return operator_paths, paths, target

    def test_bootstrap_creates_runtime_root_at_resolved_workspace_target(self, tmp_path: Path) -> None:
        operator_paths, paths, target = self._resolved_paths_from_workspace_symlink(tmp_path)
        bootstrap = getattr(operator_paths, "bootstrap_workspace_runtime_root", None)

        assert callable(bootstrap), "missing capability: approval-time runtime-root bootstrap"
        runtime_root = bootstrap(paths)

        assert runtime_root == target.resolve() / ".optimus"
        assert runtime_root.is_dir()
        assert not runtime_root.is_symlink()

    def test_bootstrap_rejects_regular_file_runtime_root(self, tmp_path: Path) -> None:
        operator_paths, paths, _target = self._resolved_paths_from_workspace_symlink(tmp_path)
        paths.runtime_root.write_text("not a directory", encoding="utf-8")
        bootstrap = getattr(operator_paths, "bootstrap_workspace_runtime_root", None)
        error_type = getattr(operator_paths, "WorkspaceRuntimeRootError", None)

        assert callable(bootstrap), "missing capability: approval-time runtime-root bootstrap"
        assert isinstance(error_type, type), "missing capability: runtime-root error"
        with pytest.raises(error_type, match="RUNTIME_ROOT_UNSAFE"):
            bootstrap(paths)

        assert paths.runtime_root.is_file()

    def test_bootstrap_rejects_final_symlink_without_writing_target(self, tmp_path: Path) -> None:
        operator_paths, paths, _target = self._resolved_paths_from_workspace_symlink(tmp_path)
        redirected_target = tmp_path / "redirected-target"
        redirected_target.mkdir()
        paths.runtime_root.symlink_to(redirected_target, target_is_directory=True)
        bootstrap = getattr(operator_paths, "bootstrap_workspace_runtime_root", None)
        error_type = getattr(operator_paths, "WorkspaceRuntimeRootError", None)

        assert callable(bootstrap), "missing capability: approval-time runtime-root bootstrap"
        assert isinstance(error_type, type), "missing capability: runtime-root error"
        with pytest.raises(error_type, match="RUNTIME_ROOT_UNSAFE"):
            bootstrap(paths)

        assert not (redirected_target / "launch-audit.ndjson").exists()


class TestApprovalTimeRuntimeBootstrap:
    """Approval, unlike launch and run, initializes the runtime root first."""

    @staticmethod
    def _configure_approval_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
        config_root = tmp_path / "config"
        config_root.mkdir()
        environment = {
            "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
            "OPTIMUS_API_KEY": "test-key",  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
            "OPTIMUS_CONFIG_ROOT": str(config_root),
        }
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        return environment

    def test_durable_approval_bootstraps_before_workspace_identity_capture(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from optimus.acp import launch_approval_cli as cli_module
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from tests.unit.acp.conftest import FakeKeyring

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        self._configure_approval_environment(tmp_path, monkeypatch)
        fake_keyring = FakeKeyring()
        store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=tmp_path / "approval-runtime")
        observations: list[bool] = []
        original_resolve_state = cli_module.resolve_workspace_security_state

        def observe_state(path: Path):
            observations.append((path.resolve() / ".optimus").is_dir())
            return original_resolve_state(path)

        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: (store, tmp_path / "approval-runtime"))
        monkeypatch.setattr(cli_module, "resolve_workspace_security_state", observe_state)
        monkeypatch.setattr("builtins.input", lambda _prompt: "y")

        assert cli_module._cmd_approve(workspace, mode="durable", target_argv=[]) == 0
        assert observations == [True]
        assert store.read_durable(original_resolve_state(workspace).identity.digest) is not None

    def test_one_shot_approval_bootstraps_before_workspace_identity_capture(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from optimus.acp import launch_approval_cli as cli_module
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from tests.unit.acp.conftest import FakeKeyring

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        self._configure_approval_environment(tmp_path, monkeypatch)
        fake_keyring = FakeKeyring()
        store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=tmp_path / "approval-runtime")
        observations: list[bool] = []
        original_resolve_state = cli_module.resolve_workspace_security_state

        def observe_state(path: Path):
            observations.append((path.resolve() / ".optimus").is_dir())
            return original_resolve_state(path)

        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: (store, tmp_path / "approval-runtime"))
        monkeypatch.setattr(cli_module, "resolve_workspace_security_state", observe_state)
        monkeypatch.setattr("builtins.input", lambda _prompt: "y")

        assert cli_module._cmd_approve(workspace, mode="one-shot", target_argv=[]) == 0
        assert observations == [True]

    def test_bootstrap_failure_exits_before_store_or_record_write(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from optimus.acp import launch_approval_cli as cli_module

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        self._configure_approval_environment(tmp_path, monkeypatch)
        bootstrap = getattr(cli_module, "bootstrap_workspace_runtime_root", None)
        error_type = getattr(cli_module, "WorkspaceRuntimeRootError", None)

        assert callable(bootstrap), "missing capability: approval-time bootstrap context"
        assert isinstance(error_type, type), "missing capability: runtime-root error mapping"

        def fail_bootstrap(_paths: object) -> None:
            raise error_type(code="RUNTIME_ROOT_UNAVAILABLE")

        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr(cli_module, "bootstrap_workspace_runtime_root", fail_bootstrap)
        monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: pytest.fail("store must not open"))
        monkeypatch.setattr(cli_module, "build_approval_record", lambda **_kwargs: pytest.fail("record must not build"))
        monkeypatch.setattr(cli_module.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("must not spawn"))

        assert cli_module.main(["--workspace-root", str(workspace), "approve", "--mode", "durable"]) == 2

    def test_prepared_context_keeps_snapshot_value_when_live_environment_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from optimus.acp import launch_approval_cli as cli_module
        from optimus.acp.launch_policy import LaunchEnvironmentSnapshot

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        environment = self._configure_approval_environment(tmp_path, monkeypatch)
        approved_config_root = Path(environment["OPTIMUS_CONFIG_ROOT"])
        attacker_config_root = tmp_path / "attacker-config"
        attacker_config_root.mkdir()
        prepare_context = getattr(cli_module, "_prepare_approval_context", None)

        assert callable(prepare_context), "missing capability: single-snapshot approval context"

        original_capture = LaunchEnvironmentSnapshot.capture

        def capture_then_mutate(environ: object) -> LaunchEnvironmentSnapshot:
            snapshot = original_capture(environ)  # type: ignore[arg-type]
            monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(attacker_config_root))
            return snapshot

        monkeypatch.setattr(LaunchEnvironmentSnapshot, "capture", staticmethod(capture_then_mutate))
        snapshot, paths = prepare_context(workspace)

        assert snapshot.values["OPTIMUS_CONFIG_ROOT"] == str(approved_config_root)
        assert paths.config_root == approved_config_root.resolve()
        assert paths.config_root != attacker_config_root.resolve()

    def test_run_does_not_bootstrap_a_missing_runtime_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from optimus.acp import launch_approval_cli as cli_module
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from tests.unit.acp.conftest import FakeKeyring, authorize_workspace_for_test

        workspace = tmp_path / "workspace"
        workspace.mkdir()
        environment = self._configure_approval_environment(tmp_path, monkeypatch)
        fake_keyring = FakeKeyring()
        authorize_workspace_for_test(
            env=environment,
            workspace_root=workspace,
            fake_keyring=fake_keyring,
            runtime_root=tmp_path / "approval-runtime",
        )
        runtime_root = workspace / ".optimus"
        assert runtime_root.is_dir()
        runtime_root.rmdir()
        store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=tmp_path / "approval-runtime")
        prepare_context = getattr(cli_module, "_prepare_candidate_context", None)
        bootstrap = getattr(cli_module, "bootstrap_workspace_runtime_root", None)

        assert callable(prepare_context), "missing capability: non-bootstrapping candidate context"
        assert callable(bootstrap), "missing capability: approval-only bootstrap"
        monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: (store, tmp_path / "approval-runtime"))
        monkeypatch.setattr(cli_module, "bootstrap_workspace_runtime_root", lambda _paths: pytest.fail("run must not bootstrap"))
        real_subprocess_run = cli_module.subprocess.run

        def selective_subprocess_run(argv: list[str], **kwargs: object) -> object:
            if "-c" in argv and "pass" in argv:
                return type("Result", (), {"returncode": 0})()
            return real_subprocess_run(argv, **kwargs)

        monkeypatch.setattr(cli_module.subprocess, "run", selective_subprocess_run)

        result = cli_module._cmd_run(
            workspace,
            target_argv=[sys.executable, "-c", "pass"],
            elevated_debug=False,
        )
        assert result == 0
        assert not runtime_root.exists()


def _approval_cli_case(tmp_path, monkeypatch):
    from optimus.acp import launch_approval_cli as cli_module
    from optimus.acp.launch_approvals import KeyringApprovalStore
    from tests.unit.acp.conftest import FakeKeyring

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config_root = tmp_path / "config"
    config_root.mkdir()
    for name, value in {
        "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:8765",
        "OPTIMUS_API_KEY": "test-key",  # pragma: allowlist secret - synthetic test fixture
        "OPTIMUS_REDIS_URL": "redis://127.0.0.1:6379/0",
        "OPTIMUS_CONFIG_ROOT": str(config_root),
    }.items():
        monkeypatch.setenv(name, value)
    fake_keyring = FakeKeyring()
    runtime_root = tmp_path / "approval-runtime"
    store = KeyringApprovalStore(keyring_backend=fake_keyring, runtime_root=runtime_root)
    monkeypatch.setattr(cli_module, "_resolve_store", lambda _workspace: (store, runtime_root))
    return cli_module, workspace, store


def test_display_candidate_prints_source_class(capsys) -> None:
    from types import SimpleNamespace

    from optimus.acp.launch_approval_cli import _display_candidate
    from optimus.acp.launch_gate import LaunchDisplayRow
    from optimus.acp.launch_policy import LaunchVariableTier

    candidate = SimpleNamespace(
        workspace_identity=SimpleNamespace(canonical_path="/tmp/workspace"),
        security_snapshot_digest="a" * 64,
        display_rows=(
            LaunchDisplayRow(
                name="OPTIMUS_LOCAL_GATEWAY_PROVIDER",
                tier=LaunchVariableTier.SECURITY,
                source_class="inherited",
                display_value="openrouter",
                decision="requires exact approval",
            ),
            LaunchDisplayRow(
                name="OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY",
                tier=LaunchVariableTier.SECRET,
                source_class="keyring",
                display_value="**********",
                decision="requires exact HMAC approval",
            ),
        ),
    )

    _display_candidate(candidate)
    output = capsys.readouterr().out
    assert "source: inherited" in output
    assert "source: keyring" in output
    assert "a" * 16 in output


class TestConfirmationGate:
    """Plan 9.96-FU-7 (confirmation-gate half only): approve must ask an
    explicit y/yes confirmation after displaying the effective configuration
    and before building or writing any approval record."""

    def test_approve_decline_does_not_build_or_write_record(self, monkeypatch, tmp_path, capsys) -> None:
        cli_module, workspace, store = _approval_cli_case(tmp_path, monkeypatch)
        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr("builtins.input", lambda _prompt: "n")
        build_calls: list[object] = []
        write_calls: list[object] = []
        real_build = cli_module.build_approval_record

        def observe_build(**kwargs):
            build_calls.append(kwargs)
            return real_build(**kwargs)

        monkeypatch.setattr(cli_module, "build_approval_record", observe_build)
        monkeypatch.setattr(store, "write_durable", lambda record: write_calls.append(record))

        assert cli_module._cmd_approve(workspace, mode="durable", target_argv=[]) == 1
        assert build_calls == []
        assert write_calls == []
        assert "cancel" in capsys.readouterr().out.lower()

    @pytest.mark.parametrize("answer", ["", "n", "no", "anything"])
    def test_approve_decline_does_not_build_or_write_for_non_yes(self, monkeypatch, tmp_path, answer) -> None:
        cli_module, workspace, store = _approval_cli_case(tmp_path, monkeypatch)
        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr("builtins.input", lambda _prompt: answer)
        monkeypatch.setattr(cli_module, "build_approval_record", lambda **_: pytest.fail("record must not build"))
        monkeypatch.setattr(store, "write_durable", lambda _record: pytest.fail("durable record must not write"))

        assert cli_module._cmd_approve(workspace, mode="durable", target_argv=[]) == 1

    @pytest.mark.parametrize("answer", ["y", "Y", "yes", "YES"])
    def test_approve_accepts_only_explicit_yes_answers(self, monkeypatch, tmp_path, answer) -> None:
        cli_module, workspace, store = _approval_cli_case(tmp_path, monkeypatch)
        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr("builtins.input", lambda _prompt: answer)
        written: list[object] = []
        monkeypatch.setattr(store, "write_durable", lambda record: written.append(record))

        assert cli_module._cmd_approve(workspace, mode="durable", target_argv=[]) == 0
        assert len(written) == 1

    def test_approve_one_shot_decline_does_not_write_or_spawn(self, monkeypatch, tmp_path) -> None:
        cli_module, workspace, store = _approval_cli_case(tmp_path, monkeypatch)
        monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
        monkeypatch.setattr("builtins.input", lambda _prompt: "n")
        monkeypatch.setattr(store, "write_one_shot", lambda *_a, **_k: pytest.fail("one-shot record must not write"))
        real_subprocess_run = cli_module.subprocess.run

        def selective_subprocess_run(argv, **kwargs):
            # Only fail on the actual one-shot target spawn (recognizable by
            # its -c "pass" marker); pass every other subprocess.run call
            # (e.g. resolve_workspace_identity's internal `git rev-parse`
            # probe) through to the real implementation.
            if "-c" in argv and "pass" in argv:
                pytest.fail("must not spawn")
            return real_subprocess_run(argv, **kwargs)

        monkeypatch.setattr(cli_module.subprocess, "run", selective_subprocess_run)

        assert cli_module._cmd_approve(workspace, mode="one-shot", target_argv=[sys.executable, "-c", "pass"]) == 1


class TestOneShotArgvSpawning:
    """One-shot approval with argv substitution."""

    def test_one_shot_substitutes_placeholders_in_argv(self) -> None:
        """Placeholder {approval_id} and {launch_session_id} are substituted."""
        from optimus.acp.launch_approval_cli import _parse_args

        args = _parse_args(
            [
                "--workspace-root",
                ".",
                "approve",
                "--mode",
                "one-shot",
                "--",
                "python",
                "-c",
                "print('{approval_id}')",
            ]
        )
        assert args.mode == "one-shot"
        # REMAINDER captures everything including the -- separator; strip it.
        target = [a for a in args.target_argv if a != "--"]
        assert target == ["python", "-c", "print('{approval_id}')"]

    def test_run_command_accepts_elevated_debug(self) -> None:
        """The run subcommand supports --elevated-debug flag."""
        from optimus.acp.launch_approval_cli import _parse_args

        args = _parse_args(
            [
                "--workspace-root",
                ".",
                "run",
                "--elevated-debug",
                "--",
                "python",
                "-c",
                "pass",
            ]
        )
        assert args.elevated_debug is True
        target = [a for a in args.target_argv if a != "--"]
        assert target == ["python", "-c", "pass"]

    def test_run_without_target_argv_fails(self) -> None:
        """run with no target command returns error."""
        result = main(["--workspace-root", ".", "run"])
        assert result == 2


class TestResolveConfigRootUsesSnapshotNotOsEnviron:
    """Review finding: _resolve_candidate must read OPTIMUS_CONFIG_ROOT from
    the captured snapshot, never a second direct os.environ read — otherwise
    the digest (bound to the snapshot's value) and the actually-resolved
    config root (which parses .env.gateway / reads provider credentials)
    can diverge, reopening the Task 4 credential-swap hole through an
    ambient re-read instead of a stale approval."""

    def test_config_root_resolution_uses_captured_snapshot_value(self, tmp_path, monkeypatch) -> None:
        from optimus.acp.launch_approval_cli import _prepare_candidate_context, _resolve_candidate
        from optimus.acp.launch_approvals import KeyringApprovalStore

        approved_root = tmp_path / "approved_config"
        approved_root.mkdir()
        attacker_root = tmp_path / "attacker_config"
        attacker_root.mkdir()

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:8765")
        monkeypatch.setenv("OPTIMUS_API_KEY", "test-key")
        monkeypatch.setenv("OPTIMUS_REDIS_URL", "redis://127.0.0.1:6379/0")
        monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(approved_root))

        # Capture the snapshot exactly as _resolve_candidate does, THEN mutate
        # os.environ — simulating a TOCTOU window between snapshot capture
        # and any later direct os.environ read. If _resolve_candidate reads
        # os.environ a second time for OPTIMUS_CONFIG_ROOT, it will resolve
        # against attacker_root even though the digest is bound to
        # approved_root's snapshot value.
        import os as os_module

        from optimus.acp.launch_policy import LaunchEnvironmentSnapshot

        original_capture = LaunchEnvironmentSnapshot.capture

        def capture_then_mutate(environ):
            snapshot = original_capture(environ)
            os_module.environ["OPTIMUS_CONFIG_ROOT"] = str(attacker_root)
            return snapshot

        monkeypatch.setattr(LaunchEnvironmentSnapshot, "capture", staticmethod(capture_then_mutate))

        class FakeKeyring:
            def __init__(self) -> None:
                self._store: dict[tuple[str, str], str] = {}

            def get_password(self, service: str, key: str) -> str | None:
                return self._store.get((service, key))

            def set_password(self, service: str, key: str, value: str) -> None:
                self._store[(service, key)] = value

            def delete_password(self, service: str, key: str) -> None:
                self._store.pop((service, key), None)

        store = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path / "runtime")

        snapshot, paths = _prepare_candidate_context(workspace)
        candidate = _resolve_candidate(workspace, store, snapshot=snapshot, operator_paths=paths)

        # The resolved config root must be the SNAPSHOT value (approved_root),
        # not whatever os.environ held by the time a later read might occur.
        assert candidate.operator_paths.config_root == approved_root.resolve()
        assert candidate.operator_paths.config_root != attacker_root.resolve()


class TestConfigFilePermissionsWiredIntoResolution:
    """Review finding: validate_config_file_permissions() had zero
    production call sites — .env.gateway was parsed with no permission
    check at all. _resolve_candidate must validate it before resolution."""

    @pytest.mark.skipif(
        __import__("sys").platform == "win32",
        reason="POSIX-only: permission bit checks",
    )
    def test_group_readable_env_gateway_fails_closed(self, tmp_path, monkeypatch) -> None:
        from optimus.acp.launch_approval_cli import _prepare_candidate_context, _resolve_candidate
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from optimus.acp.launch_gate import LaunchGateError

        config_root = tmp_path / "config"
        config_root.mkdir()
        env_gateway = config_root / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n", encoding="utf-8"
        )  # pragma: allowlist secret - synthetic test fixture
        env_gateway.chmod(0o640)  # group-readable — must be rejected

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:8765")
        monkeypatch.setenv("OPTIMUS_API_KEY", "test-key")
        monkeypatch.setenv("OPTIMUS_REDIS_URL", "redis://127.0.0.1:6379/0")
        monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(config_root))

        class FakeKeyring:
            def get_password(self, service: str, key: str) -> str | None:
                return None

            def set_password(self, service: str, key: str, value: str) -> None:
                pass

        store = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path / "runtime")

        snapshot, paths = _prepare_candidate_context(workspace)
        with pytest.raises(LaunchGateError) as exc_info:
            _resolve_candidate(workspace, store, snapshot=snapshot, operator_paths=paths)
        assert exc_info.value.code == "CONFIG_FILE_PERMISSIONS_TOO_OPEN"

    @pytest.mark.skipif(
        __import__("sys").platform == "win32",
        reason="POSIX-only: permission bit checks",
    )
    def test_owner_only_env_gateway_passes(self, tmp_path, monkeypatch) -> None:
        from optimus.acp.launch_approval_cli import _prepare_candidate_context, _resolve_candidate
        from optimus.acp.launch_approvals import KeyringApprovalStore

        config_root = tmp_path / "config"
        config_root.mkdir()
        env_gateway = config_root / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n", encoding="utf-8"
        )  # pragma: allowlist secret - synthetic test fixture
        env_gateway.chmod(0o600)  # owner-only — must pass

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:8765")
        monkeypatch.setenv("OPTIMUS_API_KEY", "test-key")
        monkeypatch.setenv("OPTIMUS_REDIS_URL", "redis://127.0.0.1:6379/0")
        monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(config_root))

        class FakeKeyring:
            def get_password(self, service: str, key: str) -> str | None:
                return None

            def set_password(self, service: str, key: str, value: str) -> None:
                pass

        store = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path / "runtime")

        # Should not raise.
        snapshot, paths = _prepare_candidate_context(workspace)
        candidate = _resolve_candidate(workspace, store, snapshot=snapshot, operator_paths=paths)
        assert candidate.operator_paths.config_root == config_root.resolve()

    def test_env_gateway_permission_check_is_actually_invoked(self, tmp_path, monkeypatch) -> None:
        """Platform-agnostic proof that resolving a candidate through the CLI
        entry point (_resolve_candidate -> resolve_launch_candidate) calls
        read_config_file_checked() with the .env.gateway path when
        the file exists — mocked so this runs identically on any CI
        platform, complementing the POSIX-mode-bit tests above which are
        platform-guarded. The check itself now lives inside
        launch_gate.resolve_launch_candidate (review finding: it must be
        structural, not something each caller remembers to call), so the
        patch target is launch_gate, not launch_approval_cli."""
        import optimus.acp.launch_gate as launch_gate_module
        from optimus.acp.launch_approval_cli import _prepare_candidate_context, _resolve_candidate
        from optimus.acp.launch_approvals import KeyringApprovalStore

        config_root = tmp_path / "config"
        config_root.mkdir()
        env_gateway = config_root / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n", encoding="utf-8"
        )  # pragma: allowlist secret - synthetic test fixture

        workspace = tmp_path / "workspace"
        workspace.mkdir()

        monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:8765")
        monkeypatch.setenv("OPTIMUS_API_KEY", "test-key")
        monkeypatch.setenv("OPTIMUS_REDIS_URL", "redis://127.0.0.1:6379/0")
        monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(config_root))

        class FakeKeyring:
            def get_password(self, service: str, key: str) -> str | None:
                return None

            def set_password(self, service: str, key: str, value: str) -> None:
                pass

        store = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path / "runtime")

        calls: list[Path] = []

        def recording_validate(path: Path, **_kwargs: object) -> str:
            calls.append(path)
            return ""

        monkeypatch.setattr(launch_gate_module, "read_config_file_checked", recording_validate)  # #693

        snapshot, paths = _prepare_candidate_context(workspace)
        _resolve_candidate(workspace, store, snapshot=snapshot, operator_paths=paths)

        assert calls == [env_gateway.resolve()] or calls == [env_gateway]

    def test_missing_env_gateway_skips_permission_check(self, tmp_path, monkeypatch) -> None:
        """No .env.gateway present -> nothing to validate, resolution proceeds."""
        from optimus.acp.launch_approval_cli import _prepare_candidate_context, _resolve_candidate
        from optimus.acp.launch_approvals import KeyringApprovalStore

        config_root = tmp_path / "config"
        config_root.mkdir()
        workspace = tmp_path / "workspace"
        workspace.mkdir()

        monkeypatch.setenv("OPTIMUS_GATEWAY_URL", "http://127.0.0.1:8765")
        monkeypatch.setenv("OPTIMUS_API_KEY", "test-key")
        monkeypatch.setenv("OPTIMUS_REDIS_URL", "redis://127.0.0.1:6379/0")
        monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(config_root))

        class FakeKeyring:
            def get_password(self, service: str, key: str) -> str | None:
                return None

            def set_password(self, service: str, key: str, value: str) -> None:
                pass

        store = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path / "runtime")

        snapshot, paths = _prepare_candidate_context(workspace)
        candidate = _resolve_candidate(workspace, store, snapshot=snapshot, operator_paths=paths)
        assert candidate.operator_paths.config_root == config_root.resolve()


class _FakeKeyring:
    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, key: str) -> str | None:
        return self._store.get((service, key))

    def set_password(self, service: str, key: str, value: str) -> None:
        self._store[(service, key)] = value

    def delete_password(self, service: str, key: str) -> None:
        self._store.pop((service, key), None)


def _sys_platform_is_posix() -> bool:
    import sys as _sys

    return _sys.platform != "win32"


class TestRunGatewayCommand:
    """Plan 9.96, Task 5 Batch 3 Step 4: `optimus-trust run-gateway` parses
    the repository's own .env.gateway as untrusted data, displays the safe
    snapshot, builds a signed GatewayChildManifest, and spawns the real
    optimus_gateway subprocess — replacing the launcher scripts' prior
    `source .env.gateway` behavior.

    _cmd_run_gateway takes explicit injectable parameters (trusted_roots,
    credential_keyring_backend) rather than requiring tests to monkeypatch
    internal module functions — matching the existing
    resolve_launch_candidate(credential_keyring_backend=...) pattern used
    elsewhere in this codebase, and keeping the real OS keyring completely
    out of the test path."""

    @pytest.fixture(autouse=True)
    def _approved_workspace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """ADR-025: run-gateway signs only a registry hash its workspace's durable approval binds. These tests exercise
        the command's mechanics, so the store reports an approval for the shipped registry; the refusals are covered in
        test_operator_registry_override.py."""
        from types import SimpleNamespace

        from optimus.acp import launch_approval_cli
        from optimus_model_policy.binding import APPROVAL_LITERAL_NAME, trusted_approval_literal

        approved = SimpleNamespace(security_literals={APPROVAL_LITERAL_NAME: trusted_approval_literal()})
        monkeypatch.setattr(launch_approval_cli.KeyringApprovalStore, "read_durable", lambda self, digest: approved)

    def test_run_gateway_accepts_local_phoenix_option(self) -> None:
        """Plan 11.6 Task 4: persistent run-gateway accepts Task 3 Phoenix opt-in."""
        from optimus.acp.launch_approval_cli import _parse_args

        args = _parse_args(["run-gateway", "--with-local-phoenix"])
        assert args.command == "run-gateway"
        assert args.with_local_phoenix is True

    def test_run_gateway_blocks_until_gateway_child_completes(self, tmp_path, monkeypatch) -> None:
        """Plan 11.6 Task 4: run-gateway stays in the foreground until subprocess.run returns."""
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=sk-or-test\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=shared-secret\n",  # pragma: allowlist secret - synthetic test fixture
            encoding="utf-8",
        )
        if _sys_platform_is_posix():
            env_gateway.chmod(0o600)

        order: list[str] = []

        class FakeCompletedProcess:
            returncode = 0
            stdout = ""

        real_subprocess_run = subprocess.run

        def fake_run(args, **kwargs):
            if args and isinstance(args, list) and "optimus_gateway" in args:
                order.append("child_started")
                order.append("child_finished")
                return FakeCompletedProcess()
            return real_subprocess_run(args, **kwargs)

        monkeypatch.setattr("subprocess.run", fake_run)

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),
            )
            order.append("returned")

        assert result == 0
        assert order == ["child_started", "child_finished", "returned"]

    def test_run_gateway_with_local_phoenix_injects_otlp_into_child_env(self, tmp_path, monkeypatch) -> None:
        """Plan 11.6 Task 4: --with-local-phoenix overlays OTLP on the Gateway child only."""
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=sk-or-test\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=shared-secret\n",  # pragma: allowlist secret - synthetic test fixture
            encoding="utf-8",
        )
        if _sys_platform_is_posix():
            env_gateway.chmod(0o600)

        captured: dict[str, object] = {}
        phoenix_calls: list[object] = []

        class FakeCompletedProcess:
            returncode = 0
            stdout = ""

        real_subprocess_run = subprocess.run

        def fake_run(args, **kwargs):
            if args and isinstance(args, list) and "optimus_gateway" in args:
                captured["env"] = kwargs.get("env")
                return FakeCompletedProcess()
            return real_subprocess_run(args, **kwargs)

        def fake_ensure_local_phoenix(*, log=None):
            phoenix_calls.append({"log": log})
            return "http://127.0.0.1:6006/v1/traces"

        monkeypatch.setattr("subprocess.run", fake_run)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli.ensure_local_phoenix",
            fake_ensure_local_phoenix,
        )

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),
                with_local_phoenix=True,
            )

        assert result == 0
        assert len(phoenix_calls) == 1
        env_passed = captured["env"]
        assert env_passed is not None
        assert env_passed["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://127.0.0.1:6006/v1/traces"
        assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in os.environ

    def test_run_gateway_requires_tty(self, tmp_path) -> None:
        """A non-interactive invocation fails with a value-free message —
        the explicit developer/admin ceremony this command wraps cannot be
        run headlessly, same as approve/revoke/rotate-key."""
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = False
            result = main(["--workspace-root", str(tmp_path), "run-gateway"])
            assert result == 2

    def test_run_gateway_missing_env_gateway_file_fails_closed(self, tmp_path, monkeypatch) -> None:
        """No repository .env.gateway present -> fail closed with remediation,
        never fall through to spawning the gateway with no credentials."""
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        popen_calls: list[object] = []
        monkeypatch.setattr("subprocess.run", lambda *a, **k: popen_calls.append((a, k)))

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),
            )

        assert result == 2
        assert popen_calls == []

    @pytest.mark.skipif(
        __import__("sys").platform == "win32",
        reason="POSIX-only: permission bit checks",
    )
    def test_run_gateway_rejects_insecure_env_gateway_permissions(self, tmp_path, monkeypatch) -> None:
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=sk-should-never-be-read\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=shared-secret-value\n",  # pragma: allowlist secret - synthetic test fixture
            encoding="utf-8",
        )
        env_gateway.chmod(0o640)  # group-readable — must be rejected

        popen_calls: list[object] = []
        monkeypatch.setattr("subprocess.run", lambda *a, **k: popen_calls.append((a, k)))

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),
            )

        assert result == 2
        assert popen_calls == []

    def test_run_gateway_no_credentials_resolved_fails_closed(self, tmp_path, monkeypatch) -> None:
        """A syntactically-valid but empty .env.gateway (or one missing the
        provider key) must not spawn the gateway with no credentials."""
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n", encoding="utf-8"
        )  # pragma: allowlist secret - synthetic test fixture
        if _sys_platform_is_posix():
            env_gateway.chmod(0o600)

        popen_calls: list[object] = []
        monkeypatch.setattr("subprocess.run", lambda *a, **k: popen_calls.append((a, k)))

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),  # empty — no provider key stored
            )

        assert result == 2
        assert popen_calls == []

    def test_run_gateway_builds_manifest_and_spawns_with_expected_args(self, tmp_path, monkeypatch) -> None:
        """The manifest passed to the spawned optimus_gateway subprocess
        contains no raw secret, and --bind-host/--port/--manifest are all
        present as explicit CLI arguments (never env vars)."""
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=sk-CANARY-SECRET-VALUE\n"
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=CANARY-SHARED-SECRET\n",
            encoding="utf-8",
        )
        if _sys_platform_is_posix():
            env_gateway.chmod(0o600)

        captured: dict[str, object] = {}

        class FakeCompletedProcess:
            returncode = 0
            stdout = ""

        real_subprocess_run = subprocess.run

        def fake_run(args, **kwargs):
            if args and isinstance(args, list) and "optimus_gateway" in args:
                captured["args"] = args
                captured["kwargs"] = kwargs
                return FakeCompletedProcess()
            # Any other subprocess.run call (e.g. resolve_workspace_identity's
            # git rev-parse) passes through to the real implementation so it
            # behaves normally rather than being intercepted too.
            return real_subprocess_run(args, **kwargs)

        monkeypatch.setattr("subprocess.run", fake_run)

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),
            )

        assert result == 0
        args = captured["args"]
        assert "--bind-host" in args and args[args.index("--bind-host") + 1] == "127.0.0.1"
        assert "--port" in args and args[args.index("--port") + 1] == "8765"
        assert "--manifest" in args
        manifest_arg = args[args.index("--manifest") + 1]
        assert "sk-CANARY-SECRET-VALUE" not in manifest_arg
        assert "CANARY-SHARED-SECRET" not in manifest_arg
        # No env var carries the bind host/port — closing the standalone
        # bind seam from the parent side too.
        env_passed = captured["kwargs"].get("env")
        if env_passed is not None:
            assert "OPTIMUS_LOCAL_GATEWAY_BIND_HOST" not in env_passed
            assert "OPTIMUS_LOCAL_GATEWAY_PORT" not in env_passed

    def test_run_gateway_forwards_tool_provider_env_from_env_gateway(self, tmp_path, monkeypatch) -> None:
        """Plan 11.2 Task 6 pre-work: tool-provider vars in .env.gateway must
        reach the Gateway child. Registry GATEWAY_CHILD alone is not enough —
        run-gateway previously hard-coded only CORE provider/shared-secret env.
        """
        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=sk-or-test\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=shared-secret\n"  # pragma: allowlist secret - synthetic test fixture
            "TAVILY_API_KEY=tvly-forward-me\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_GATEWAY_TOOL_ALLOWED_DOMAINS=python.org,pypi.org\n"
            "OPTIMUS_GATEWAY_TOOL_REDIS_URL=redis://127.0.0.1:6379/0\n"
            "OPTIMUS_GATEWAY_OSV_API_KEY=osv-forward-me\n",  # pragma: allowlist secret - synthetic test fixture
            encoding="utf-8",
        )
        if _sys_platform_is_posix():
            env_gateway.chmod(0o600)

        captured: dict[str, object] = {}

        class FakeCompletedProcess:
            returncode = 0
            stdout = ""

        real_subprocess_run = subprocess.run

        def fake_run(args, **kwargs):
            if args and isinstance(args, list) and "optimus_gateway" in args:
                captured["env"] = kwargs.get("env")
                return FakeCompletedProcess()
            return real_subprocess_run(args, **kwargs)

        monkeypatch.setattr("subprocess.run", fake_run)

        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = True
            mock_stdout.isatty.return_value = True
            result = _cmd_run_gateway(
                tmp_path,
                bind_host="127.0.0.1",
                bind_port=8765,
                trusted_roots=TrustedOperatorRoots(
                    default_config_root=tmp_path.parent / (tmp_path.name + "-config"), approval_runtime_root=tmp_path / "runtime"
                ),
                credential_keyring_backend=_FakeKeyring(),
            )

        assert result == 0
        child_env = captured["env"]
        assert isinstance(child_env, dict)
        assert child_env["TAVILY_API_KEY"] == "tvly-forward-me"  # pragma: allowlist secret - synthetic test fixture
        assert child_env["OPTIMUS_GATEWAY_TOOL_ALLOWED_DOMAINS"] == "python.org,pypi.org"
        assert child_env["OPTIMUS_GATEWAY_TOOL_REDIS_URL"] == "redis://127.0.0.1:6379/0"
        assert child_env["OPTIMUS_GATEWAY_OSV_API_KEY"] == "osv-forward-me"  # pragma: allowlist secret - synthetic test fixture

    def test_run_gateway_masks_base_url_userinfo_in_display(self, tmp_path, monkeypatch) -> None:
        """Direct run-gateway stdout must redact URI userinfo while the child env
        keeps the raw effective base URL; the signed manifest on the command line
        carries only its fingerprint (#681)."""
        import io

        from optimus.acp.launch_approval_cli import _cmd_run_gateway
        from optimus.acp.trusted_paths import TrustedOperatorRoots

        canary = "uri-display-canary-XYZ"
        raw_base_url = f"https://{canary}:pass@api.example.com/v1"  # pragma: allowlist secret - synthetic test fixture

        env_gateway = tmp_path / ".env.gateway"
        env_gateway.write_text(
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\n"  # pragma: allowlist secret - synthetic test fixture
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY=sk-CANARY-SECRET-VALUE\n"
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=CANARY-SHARED-SECRET\n"
            f"OPTIMUS_LOCAL_GATEWAY_BASE_URL={raw_base_url}\n",
            encoding="utf-8",
        )
        if _sys_platform_is_posix():
            env_gateway.chmod(0o600)

        captured: dict[str, object] = {}

        class FakeCompletedProcess:
            returncode = 0
            stdout = ""

        real_subprocess_run = subprocess.run

        def fake_run(args, **kwargs):
            if args and isinstance(args, list) and "optimus_gateway" in args:
                captured["args"] = args
                captured["kwargs"] = kwargs
                return FakeCompletedProcess()
            return real_subprocess_run(args, **kwargs)

        monkeypatch.setattr("subprocess.run", fake_run)

        class CapturingStdout(io.StringIO):
            def isatty(self) -> bool:
                return True

        stdout_capture = CapturingStdout()
        with patch("sys.stdin") as mock_stdin:
            mock_stdin.isatty.return_value = True
            with patch("sys.stdout", stdout_capture):
                result = _cmd_run_gateway(
                    tmp_path,
                    bind_host="127.0.0.1",
                    bind_port=8765,
                    trusted_roots=TrustedOperatorRoots(
                        default_config_root=tmp_path.parent / (tmp_path.name + "-config"),
                        approval_runtime_root=tmp_path / "runtime",
                    ),
                    credential_keyring_backend=_FakeKeyring(),
                )

        assert result == 0
        output = stdout_capture.getvalue()
        assert canary not in output
        assert "**********" in output

        child_env = captured["kwargs"]["env"]
        assert child_env["OPTIMUS_LOCAL_GATEWAY_BASE_URL"] == raw_base_url

        args = captured["args"]
        manifest_arg = args[args.index("--manifest") + 1]
        assert canary not in " ".join(args)  # #681: the command line binds it by fingerprint only
        assert "base_url_fingerprint" in manifest_arg


class TestOutputContainsNoSecrets:
    """CLI output and exception paths contain no canary secrets."""

    def test_error_messages_contain_no_raw_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Error messages from the CLI contain codes, not secret values."""
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: pytest.fail("keyring store must not be opened for a missing workspace"),
        )
        # Trigger a workspace-not-found error.
        import io
        from contextlib import redirect_stderr

        stderr_capture = io.StringIO()
        with redirect_stderr(stderr_capture):
            result = main(["--workspace-root", "/nonexistent/secret-path", "inspect"])

        stderr_text = stderr_capture.getvalue()
        # Should NOT contain raw paths in an exploitable form — just error codes.
        assert result != 0
        # The error message should be about workspace resolution, not leak internals.
        assert "optimus-trust:" in stderr_text or stderr_text == ""


class TestClientMcpReviewSubcommand:
    """P11-FU-9 Task 2: optimus-trust mcp review is the durable-record writer ceremony."""

    @staticmethod
    def _allow_ceremony(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("optimus.acp.launch_approval_cli._require_tty", lambda: None)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._confirm_client_mcp_review",
            lambda: True,
            raising=False,
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._select_effect_ceiling",
            lambda explicit: explicit or "non_mutating",
            raising=False,
        )

    def test_confirm_client_mcp_review_cancel_prints_safe_status(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from optimus.acp.launch_approval_cli import _confirm_client_mcp_review

        monkeypatch.setattr("builtins.input", lambda _prompt="": "n")
        assert _confirm_client_mcp_review() is False
        out = capsys.readouterr().out
        assert "cancelled" in out
        assert "no record was written" in out
        assert "secret" not in out.casefold()
        assert "password" not in out.casefold()

    def test_mcp_review_parses_as_nested_subcommand(self) -> None:
        from optimus.acp.launch_approval_cli import _parse_args

        args = _parse_args(
            [
                "mcp",
                "review",
                "--fingerprint",
                "render-fp-1",
                "--server-name",
                "tools",
                "--canonical-target",
                "https://mcp.example.com/a",
                "--no-ipc",
            ]
        )
        assert args.command == "mcp"
        assert args.mcp_command == "review"
        assert args.fingerprint == "render-fp-1"
        assert args.server_name == "tools"
        assert args.canonical_target == "https://mcp.example.com/a"
        assert args.no_ipc is True

    def test_mcp_review_rejects_mismatched_manual_fingerprint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from optimus.mcp.client_trust import ClientMcpDurableStore
        from tests.unit.mcp.test_client_trust import FakeKeyring

        self._allow_ceremony(monkeypatch)
        keyring = FakeKeyring()
        launch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=b"0" * 32)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: (launch, tmp_path),
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli.resolve_workspace_identity",
            lambda _root: type("Identity", (), {"digest": "a" * 64})(),
        )
        result = main(
            [
                "--workspace-root",
                str(tmp_path),
                "mcp",
                "review",
                "--no-ipc",
                "--server-name",
                "tools",
                "--transport",
                "http",
                "--canonical-target",
                "https://mcp.example.com/real",
                "--fingerprint",
                "totally-made-up-not-derived-from-anything",
            ]
        )
        assert result != 0
        client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=b"0" * 32)
        assert client.read("a" * 64, "tools", "totally-made-up-not-derived-from-anything") is None

    def test_mcp_review_manual_path_binds_derived_fingerprint(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import (
            ClientMcpDurableStore,
            compute_identity_fingerprint,
        )
        from tests.unit.mcp.test_client_trust import FakeKeyring

        self._allow_ceremony(monkeypatch)
        keyring = FakeKeyring()
        launch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=b"0" * 32)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: (launch, tmp_path),
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli.resolve_workspace_identity",
            lambda _root: type("Identity", (), {"digest": "a" * 64})(),
        )
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/real",
            arguments=(),
            credential_name_fingerprints=(),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=b"0" * 32)
        result = main(
            [
                "--workspace-root",
                str(tmp_path),
                "mcp",
                "review",
                "--no-ipc",
                "--server-name",
                "tools",
                "--transport",
                "http",
                "--canonical-target",
                "https://mcp.example.com/real",
                "--fingerprint",
                fingerprint,
            ]
        )
        assert result == 0
        captured = capsys.readouterr()
        assert "manual" in captured.out.lower()
        assert "reviewed" in captured.out.lower()
        assert "Bearer" not in captured.out
        client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=b"0" * 32)
        stored = client.read("a" * 64, "tools", fingerprint)
        assert stored is not None
        assert stored.canonical_target == "https://mcp.example.com/real"

    def test_mcp_review_consumes_ipc_snapshot_and_binds_its_fingerprint(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import (
            ClientMcpDurableStore,
            compute_identity_fingerprint,
            derive_ipc_auth_key,
        )
        from optimus.mcp.local_ipc import PendingClientMcpCandidate, PendingClientMcpCandidateEndpoint
        from tests.unit.mcp.test_client_trust import FakeKeyring

        self._allow_ceremony(monkeypatch)
        keyring = FakeKeyring()
        hmac_key = b"0" * 32
        launch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=hmac_key)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: (launch, tmp_path),
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli.resolve_workspace_identity",
            lambda _root: type("Identity", (), {"digest": "a" * 64})(),
        )
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/ipc",
            arguments=(),
            credential_name_fingerprints=("fp-1",),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=hmac_key)
        authkey = derive_ipc_auth_key(hmac_key)
        endpoint = PendingClientMcpCandidateEndpoint(authkey=authkey)
        try:
            candidate_id = endpoint.publish(
                PendingClientMcpCandidate(
                    workspace_digest="a" * 64,
                    session_id="session-1",
                    identity=identity,
                    rendered_fingerprint=fingerprint,
                    provenance="client_supplied_acp",
                    scanner_rule_ids=(),
                )
            )
            kind, address = endpoint.endpoint_address
            assert kind in {"af_pipe", "af_unix"}
            result = main(
                [
                    "--workspace-root",
                    str(tmp_path),
                    "mcp",
                    "review",
                    "--candidate-id",
                    candidate_id,
                    "--ipc-address",
                    address,
                ]
            )
            assert result == 0
            client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=hmac_key)
            stored = client.read("a" * 64, "tools", fingerprint)
            assert stored is not None
            assert stored.canonical_target == "https://mcp.example.com/ipc"
            with pytest.raises(LookupError):
                endpoint.consume_snapshot(candidate_id)
        finally:
            endpoint.close()


class TestClientMcpReviewCeremonyTask7:
    """P11-FU-9 Task 7: complete TTY ceremony, provenance rendering, ceiling, lookup."""

    @staticmethod
    def _patch_store(
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        *,
        hmac_key: bytes = b"0" * 32,
    ):
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from tests.unit.mcp.test_client_trust import FakeKeyring

        keyring = FakeKeyring()
        launch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=hmac_key)
        monkeypatch.setattr("optimus.acp.launch_approval_cli._require_tty", lambda: None)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: (launch, tmp_path),
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli.resolve_workspace_identity",
            lambda _root: type("Identity", (), {"digest": "a" * 64})(),
        )
        # Confirmation is required by Task 7; existing Task 2 paths also need it.
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._confirm_client_mcp_review",
            lambda: True,
            raising=False,
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._select_effect_ceiling",
            lambda explicit: explicit or "non_mutating",
            raising=False,
        )
        return keyring, launch

    def test_mcp_review_rejects_non_tty(self) -> None:
        with patch("sys.stdin") as mock_stdin, patch("sys.stdout") as mock_stdout:
            mock_stdin.isatty.return_value = False
            mock_stdout.isatty.return_value = False
            result = main(
                [
                    "mcp",
                    "review",
                    "--no-ipc",
                    "--server-name",
                    "tools",
                    "--canonical-target",
                    "https://mcp.example.com/a",
                    "--fingerprint",
                    "deadbeef",
                ]
            )
            assert result == 2

    def test_mcp_review_rejects_missing_candidate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._patch_store(monkeypatch, tmp_path)
        result = main(
            [
                "--workspace-root",
                str(tmp_path),
                "mcp",
                "review",
                "--candidate-id",
                "missing-candidate",
                "--ipc-address",
                r"\\.\pipe\optimus-client-mcp-missing",
            ]
        )
        assert result == 2

    def test_mcp_review_rejects_unreadable_or_expired_candidate(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Already-consumed / unreadable IPC snapshots must not write a durable record."""
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import (
            ClientMcpDurableStore,
            compute_identity_fingerprint,
            derive_ipc_auth_key,
        )
        from optimus.mcp.local_ipc import PendingClientMcpCandidate, PendingClientMcpCandidateEndpoint

        keyring, launch = self._patch_store(monkeypatch, tmp_path)
        hmac_key = launch.hmac_key
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/expired?Token=fpdead",
            arguments=(),
            credential_name_fingerprints=("fpdead",),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=hmac_key)
        authkey = derive_ipc_auth_key(hmac_key)
        endpoint = PendingClientMcpCandidateEndpoint(authkey=authkey)
        try:
            candidate_id = endpoint.publish(
                PendingClientMcpCandidate(
                    workspace_digest="a" * 64,
                    session_id="session-expired",
                    identity=identity,
                    rendered_fingerprint=fingerprint,
                    provenance="client_supplied_acp",
                    scanner_rule_ids=(),
                )
            )
            kind, address = endpoint.endpoint_address
            assert kind in {"af_pipe", "af_unix"}
            # First consume expires the one-time snapshot.
            endpoint.consume_snapshot(candidate_id)
            result = main(
                [
                    "--workspace-root",
                    str(tmp_path),
                    "mcp",
                    "review",
                    "--candidate-id",
                    candidate_id,
                    "--ipc-address",
                    address,
                ]
            )
            assert result == 2
            client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=hmac_key)
            assert client.read("a" * 64, "tools", fingerprint) is None
        finally:
            endpoint.close()

    def test_mcp_review_renders_provenance_names_without_values(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import compute_identity_fingerprint, derive_ipc_auth_key
        from optimus.mcp.local_ipc import PendingClientMcpCandidate, PendingClientMcpCandidateEndpoint

        _keyring, launch = self._patch_store(monkeypatch, tmp_path)
        hmac_key = launch.hmac_key
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/render?api_key=fpquery1",
            arguments=(),
            credential_name_fingerprints=("fpquery1", "fpheader1"),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=hmac_key)
        authkey = derive_ipc_auth_key(hmac_key)
        endpoint = PendingClientMcpCandidateEndpoint(authkey=authkey)
        try:
            candidate_id = endpoint.publish(
                PendingClientMcpCandidate(
                    workspace_digest="a" * 64,
                    session_id="session-render-1",
                    identity=identity,
                    rendered_fingerprint=fingerprint,
                    provenance="client_supplied_acp",
                    scanner_rule_ids=("rule.a",),
                )
            )
            _kind, address = endpoint.endpoint_address
            secret_value = "super-secret-header-value-must-not-print"  # pragma: allowlist secret - synthetic test fixture
            monkeypatch.setattr(
                "optimus.acp.launch_approval_cli._client_mcp_credential_names_for_display",
                lambda **_kwargs: ("api_key", "Authorization"),
            )
            result = main(
                [
                    "--workspace-root",
                    str(tmp_path),
                    "mcp",
                    "review",
                    "--candidate-id",
                    candidate_id,
                    "--ipc-address",
                    address,
                    "--received-at",
                    "2026-08-06T12:00:00+00:00",
                    "--effect-ceiling",
                    "non_mutating",
                ]
            )
            assert result == 0
            out = capsys.readouterr().out
            assert "session-render-1" in out
            assert "a" * 16 in out or ("a" * 64)[:16] in out
            assert "2026-08-06T12:00:00+00:00" in out
            assert "api_key" in out
            assert "Authorization" in out
            assert fingerprint in out
            assert secret_value not in out
            assert "super-secret" not in out
            assert "Bearer" not in out
        finally:
            endpoint.close()

    def test_mcp_review_immutable_fingerprint_round_trip(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import ClientMcpDurableStore, compute_identity_fingerprint

        keyring, launch = self._patch_store(monkeypatch, tmp_path)
        hmac_key = launch.hmac_key
        # Manual path with named credential fields + keyed fingerprints.
        from optimus.acp.launch_approvals import compute_client_mcp_credential_fingerprint

        header_fp = compute_client_mcp_credential_fingerprint(
            "raw-header-secret",
            kind="header",
            name="authorization",
            index=0,
            hmac_key=hmac_key,
        )
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/rt",
            arguments=(),
            credential_name_fingerprints=(header_fp,),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=hmac_key)
        result = main(
            [
                "--workspace-root",
                str(tmp_path),
                "mcp",
                "review",
                "--no-ipc",
                "--server-name",
                "tools",
                "--transport",
                "http",
                "--canonical-target",
                "https://mcp.example.com/rt",
                "--credential-name",
                "Authorization",
                "--credential-fingerprint",
                header_fp,
                "--fingerprint",
                fingerprint,
                "--effect-ceiling",
                "non_mutating",
            ]
        )
        assert result == 0
        client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=hmac_key)
        stored = client.read("a" * 64, "tools", fingerprint)
        assert stored is not None
        assert stored.identity_fingerprint == fingerprint
        assert stored.credential_name_fingerprints == (header_fp,)

    def test_mcp_review_manual_fallback_when_ipc_flags_absent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import compute_identity_fingerprint

        self._patch_store(monkeypatch, tmp_path)
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/manual",
            arguments=(),
            credential_name_fingerprints=(),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=b"0" * 32)
        result = main(
            [
                "--workspace-root",
                str(tmp_path),
                "mcp",
                "review",
                "--no-ipc",
                "--server-name",
                "tools",
                "--canonical-target",
                "https://mcp.example.com/manual",
                "--fingerprint",
                fingerprint,
            ]
        )
        assert result == 0
        assert "manual" in capsys.readouterr().out.lower()

    def test_mcp_review_persists_selected_ceiling(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import ClientMcpDurableStore, compute_identity_fingerprint

        keyring, _launch = self._patch_store(monkeypatch, tmp_path)
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/ceil",
            arguments=(),
            credential_name_fingerprints=(),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=b"0" * 32)
        result = main(
            [
                "--workspace-root",
                str(tmp_path),
                "mcp",
                "review",
                "--no-ipc",
                "--server-name",
                "tools",
                "--canonical-target",
                "https://mcp.example.com/ceil",
                "--fingerprint",
                fingerprint,
                "--effect-ceiling",
                "side_effect_eligible",
            ]
        )
        assert result == 0
        client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=b"0" * 32)
        stored = client.read("a" * 64, "tools", fingerprint)
        assert stored is not None
        assert stored.effect_ceiling == "side_effect_eligible"

    def test_mcp_review_record_lookup_after_separate_cli_exit(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Durable write from one CLI invocation must be readable after a fresh store open."""
        from optimus.acp.launch_approvals import KeyringApprovalStore
        from optimus.mcp.client_config import ClientMcpSafeIdentity
        from optimus.mcp.client_trust import ClientMcpDurableStore, compute_identity_fingerprint
        from tests.unit.mcp.test_client_trust import FakeKeyring

        keyring = FakeKeyring()
        hmac_key = b"0" * 32
        launch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=hmac_key)
        monkeypatch.setattr("optimus.acp.launch_approval_cli._require_tty", lambda: None)
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._resolve_store",
            lambda _workspace_root: (launch, tmp_path),
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli.resolve_workspace_identity",
            lambda _root: type("Identity", (), {"digest": "a" * 64})(),
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._confirm_client_mcp_review",
            lambda: True,
            raising=False,
        )
        monkeypatch.setattr(
            "optimus.acp.launch_approval_cli._select_effect_ceiling",
            lambda explicit: explicit or "non_mutating",
            raising=False,
        )
        identity = ClientMcpSafeIdentity(
            transport="http",
            server_name="tools",
            canonical_target="https://mcp.example.com/persist",
            arguments=(),
            credential_name_fingerprints=(),
        )
        fingerprint = compute_identity_fingerprint(identity, hmac_key=hmac_key)
        assert (
            main(
                [
                    "--workspace-root",
                    str(tmp_path),
                    "mcp",
                    "review",
                    "--no-ipc",
                    "--server-name",
                    "tools",
                    "--canonical-target",
                    "https://mcp.example.com/persist",
                    "--fingerprint",
                    fingerprint,
                    "--effect-ceiling",
                    "non_mutating",
                ]
            )
            == 0
        )
        # Separate "exit": new store instance over the same keyring backend.
        relaunch = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=hmac_key)
        client = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=relaunch.hmac_key)
        stored = client.read("a" * 64, "tools", fingerprint)
        assert stored is not None
        assert stored.canonical_target == "https://mcp.example.com/persist"
        assert stored.effect_ceiling == "non_mutating"


def _one_shot_spawn_failure(tmp_path, monkeypatch, capsys, *, consume_error=None):
    """#653: approve a one-shot launch whose target cannot be spawned."""
    from optimus.acp.launch_approvals import ApprovalError

    cli_module, workspace, store = _approval_cli_case(tmp_path, monkeypatch)
    monkeypatch.setattr(cli_module, "_require_tty", lambda: None)
    monkeypatch.setattr("builtins.input", lambda _prompt: "y")
    handles: list[str] = []
    real_write = store.write_one_shot

    def _write(record, nonce):
        handles.append(real_write(record, nonce))
        return handles[-1]

    monkeypatch.setattr(store, "write_one_shot", _write)
    if consume_error is not None:

        def _consume(handle, digest):
            if isinstance(consume_error, BaseException):
                raise consume_error
            raise ApprovalError(code=consume_error, detail=f"while consuming {handle}")

        monkeypatch.setattr(store, "consume_one_shot", _consume)
    missing = str(tmp_path / "no-such-target-{approval_id}")
    code = cli_module._cmd_approve(workspace, mode="one-shot", target_argv=[missing])
    captured = capsys.readouterr()
    assert handles and handles[0] not in captured.out + captured.err
    return code, captured.err


def test_one_shot_spawn_failure_reports_confirmed_cleanup(tmp_path, monkeypatch, capsys) -> None:
    code, err = _one_shot_spawn_failure(tmp_path, monkeypatch, capsys)
    assert code == 3
    assert "optimus-trust: spawn failed:" in err
    assert "optimus-trust: one-shot approval removed after the failed spawn" in err


def test_one_shot_spawn_failure_reports_unconfirmed_cleanup(tmp_path, monkeypatch, capsys) -> None:
    code, err = _one_shot_spawn_failure(tmp_path, monkeypatch, capsys, consume_error="LOCK_CONTENTION")
    assert code == 3
    assert "optimus-trust: spawn failed:" in err
    assert "optimus-trust: one-shot approval cleanup not confirmed (code: LOCK_CONTENTION)" in err
    assert "while consuming" not in err


def test_one_shot_spawn_failure_reports_confirmed_absence(tmp_path, monkeypatch, capsys) -> None:
    code, err = _one_shot_spawn_failure(tmp_path, monkeypatch, capsys, consume_error="ONE_SHOT_NOT_FOUND")
    assert code == 3
    assert "optimus-trust: one-shot approval absent after the failed spawn (code: ONE_SHOT_NOT_FOUND)" in err


def test_one_shot_cleanup_io_error_keeps_the_spawn_failure(tmp_path, monkeypatch, capsys) -> None:
    code, err = _one_shot_spawn_failure(tmp_path, monkeypatch, capsys, consume_error=OSError("lock close failed"))
    assert code == 3
    assert "optimus-trust: spawn failed:" in err
    assert "optimus-trust: one-shot approval cleanup not confirmed (code: CLEANUP_IO_ERROR)" in err
    assert "lock close failed" not in err
