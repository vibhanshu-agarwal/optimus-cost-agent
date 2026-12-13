"""#686: one launch, one `.env.gateway` revision. The launch gate and `optimus-trust run-gateway` each read the file once,
after its permission check, and take the Gateway tool settings, the provider credential and the shared secret from that
one reading. The tests replace the file atomically right after its first read; a second read would see the new revision.
Provenance (environment, `.env.gateway`, keyring) is the same whether the file or its parsed mapping is given. Fake
keyrings and synthetic values only; nothing starts."""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from optimus.acp import launch_approval_cli, launch_gate
from optimus.acp.launch_gate import LaunchEnvironmentSnapshot, resolve_launch_candidate
from optimus.acp.local_gateway_secrets import (
    CredentialLayer,
    _parse_env_gateway_file,
    resolve_provider_credentials,
    resolve_shared_secret_with_provenance,
)
from optimus.acp.trusted_paths import TrustedOperatorRoots
from optimus_model_policy.binding import APPROVAL_LITERAL_NAME, trusted_approval_literal
from tests.unit.acp.conftest import FakeKeyring
from tests.unit.acp.test_launch_gate import _HMAC_KEY, _REQUIRED_LAUNCH_ENV, _sample_operator_paths, _sample_workspace_identity

_CAP = "OPTIMUS_GATEWAY_TOOL_MAX_CALLS_PER_TOOL"
_NAMES = (
    "OPTIMUS_LOCAL_GATEWAY_PROVIDER",
    "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY",
    "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET",
    "OPTIMUS_LOCAL_GATEWAY_BASE_URL",
    _CAP,
)


def _revision(tag: str, cap: str) -> dict[str, str]:
    return {"key": "synthkey" + tag * 16, "secret": "synthsecret" + tag * 16, "cap": cap}  # pragma: allowlist secret - synthetic test value


A, B = _revision("a", "2"), _revision("b", "3")


def _text(rev: dict[str, str]) -> str:
    return (
        f"OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter\nOPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY={rev['key']}\n"
        f"OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET={rev['secret']}\n{_CAP}={rev['cap']}\n"
    )


def _write(path: Path, rev: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(".env.gateway.next")
    staged.write_bytes(_text(rev).encode())
    staged.chmod(0o600)  # the permission check refuses anything wider on POSIX
    os.replace(staged, path)  # atomic, as an editor or a setup tool would write it


def _replace_after_first_read(monkeypatch, path: Path) -> list[str]:
    """Write revision A, then swap in revision B as soon as the file has been read once. Returns the readings."""
    _write(path, A)
    original = Path.read_text
    checked_read = launch_gate.read_config_file_checked
    reads: list[str] = []

    def seen(text: str) -> str:
        reads.append(text)
        if len(reads) == 1:
            _write(path, B)
        return text

    def read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        text = original(self, *args, **kwargs)
        return seen(text) if self.name == ".env.gateway" else text

    def read_checked(file_path: Path, **kwargs: Any) -> str:
        return seen(checked_read(file_path, **kwargs))  # #693: the launch's reading, through its checked handle

    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(launch_gate, "read_config_file_checked", read_checked)
    monkeypatch.setattr(launch_approval_cli, "read_config_file_checked", read_checked)
    return reads


def test_the_launch_gate_takes_tools_and_credentials_from_one_revision(monkeypatch, tmp_path: Path) -> None:
    paths = _sample_operator_paths(tmp_path)
    reads = _replace_after_first_read(monkeypatch, paths.config_root / ".env.gateway")

    candidate = resolve_launch_candidate(
        snapshot=LaunchEnvironmentSnapshot.capture(_REQUIRED_LAUNCH_ENV),
        workspace_identity=_sample_workspace_identity(),
        operator_paths=paths,
        hmac_key=_HMAC_KEY,
        credential_keyring_backend=FakeKeyring(),
    )

    assert len(reads) == 1
    assert candidate.gateway_tool_environ[_CAP] == A["cap"]
    assert candidate.provider_credentials is not None and candidate.provider_credentials.secrets is not None
    assert candidate.provider_credentials.secrets.model_provider_api_key == A["key"]
    assert candidate.shared_secret == A["secret"]
    assert candidate.provider_credentials.api_key_provenance.layer is CredentialLayer.CONFIG_FILE


def test_run_gateway_takes_tools_and_credentials_from_one_revision(monkeypatch, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    reads = _replace_after_first_read(monkeypatch, workspace / ".env.gateway")
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)
    approved = SimpleNamespace(security_literals={APPROVAL_LITERAL_NAME: trusted_approval_literal()})
    monkeypatch.setattr(launch_approval_cli.KeyringApprovalStore, "read_durable", lambda self, digest: approved)
    roots = TrustedOperatorRoots(default_config_root=tmp_path / "config", approval_runtime_root=tmp_path / "runtime")
    spawned: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        spawned.update(env=kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(launch_approval_cli.subprocess, "run", run)
    monkeypatch.setattr(launch_approval_cli, "_require_tty", lambda: None)
    assert (
        launch_approval_cli._cmd_run_gateway(
            workspace, bind_host="127.0.0.1", bind_port=8765, trusted_roots=roots, credential_keyring_backend=FakeKeyring()
        )
        == 0
    )

    assert len(reads) == 1
    assert spawned["env"][_CAP] == A["cap"]
    assert spawned["env"]["OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY"] == A["key"]
    assert spawned["env"]["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"] == A["secret"]


def _swap_right_after_the_check(monkeypatch, path: Path) -> list[str]:
    """#693: revision A is the one checked; revision B replaces it the moment this platform's real check returns.
    Returns what each swap did: on Windows an open handle refuses the replace, on POSIX it succeeds."""
    _write(path, A)
    swaps: list[str] = []

    def hook(real: Any) -> Any:
        def check_then_swap(*args: Any, **kwargs: Any) -> None:
            real(*args, **kwargs)
            try:
                _write(path, B)
                swaps.append("replaced")
            except PermissionError:
                swaps.append("refused")

        return check_then_swap

    for name in ("_validate_windows_permissions", "_validate_posix_permissions"):  # only this platform's one runs
        monkeypatch.setattr(launch_gate, name, hook(getattr(launch_gate, name)))
    return swaps


def test_the_launch_gate_parses_the_file_it_checked(monkeypatch, tmp_path: Path) -> None:
    paths = _sample_operator_paths(tmp_path)
    swaps = _swap_right_after_the_check(monkeypatch, paths.config_root / ".env.gateway")

    candidate = resolve_launch_candidate(
        snapshot=LaunchEnvironmentSnapshot.capture(_REQUIRED_LAUNCH_ENV),
        workspace_identity=_sample_workspace_identity(),
        operator_paths=paths,
        hmac_key=_HMAC_KEY,
        credential_keyring_backend=FakeKeyring(),
    )

    assert len(swaps) == 1
    assert candidate.gateway_tool_environ[_CAP] == A["cap"]
    assert candidate.provider_credentials is not None and candidate.provider_credentials.secrets is not None
    assert candidate.provider_credentials.secrets.model_provider_api_key == A["key"]
    assert candidate.shared_secret == A["secret"]


def test_run_gateway_parses_the_file_it_checked(monkeypatch, tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    swaps = _swap_right_after_the_check(monkeypatch, workspace / ".env.gateway")
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)
    approved = SimpleNamespace(security_literals={APPROVAL_LITERAL_NAME: trusted_approval_literal()})
    monkeypatch.setattr(launch_approval_cli.KeyringApprovalStore, "read_durable", lambda self, digest: approved)
    roots = TrustedOperatorRoots(default_config_root=tmp_path / "config", approval_runtime_root=tmp_path / "runtime")
    spawned: dict[str, Any] = {}

    def run(args: list[str], **kwargs: Any) -> SimpleNamespace:
        spawned.update(env=kwargs["env"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(launch_approval_cli.subprocess, "run", run)
    monkeypatch.setattr(launch_approval_cli, "_require_tty", lambda: None)
    assert (
        launch_approval_cli._cmd_run_gateway(
            workspace, bind_host="127.0.0.1", bind_port=8765, trusted_roots=roots, credential_keyring_backend=FakeKeyring()
        )
        == 0
    )

    assert len(swaps) == 1
    assert spawned["env"][_CAP] == A["cap"]
    assert spawned["env"]["OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY"] == A["key"]
    assert spawned["env"]["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"] == A["secret"]


class _SwappingWindowsAdapter:
    """Stands in for the Windows DACL check on any platform: it passes, then swaps the file."""

    def __init__(self, path: Path, checked: list[int]) -> None:
        self.path, self.checked = path, checked

    def check_file_permissions(self, fd: int) -> bool:
        self.checked.append(os.fstat(fd).st_size)  # #726 site 4: it gets the opened file, as the real check does
        with contextlib.suppress(PermissionError):  # Windows: the open handle refuses the replace
            _write(self.path, B)
        return True


@pytest.mark.parametrize("branch", ["posix", "win32"])
def test_each_platform_branch_reads_through_the_handle_it_checked(monkeypatch, tmp_path: Path, branch: str) -> None:
    """#693, both branches on every platform: the check sees the opened file, and the text comes from that same handle."""
    path = tmp_path / ".env.gateway"
    _write(path, A)
    checked: list[int] = []
    adapter = None
    if branch == "posix":

        def posix_stand_in(fd: int) -> None:  # the real one needs a POSIX uid; this keeps its input, the opened file
            checked.append(os.fstat(fd).st_size)
            with contextlib.suppress(PermissionError):
                _write(path, B)

        monkeypatch.setattr(launch_gate, "_validate_posix_permissions", posix_stand_in)
    else:
        adapter = _SwappingWindowsAdapter(path, checked)
    text = launch_gate.read_config_file_checked(path, platform_name=branch, win32_security_adapter=adapter)
    assert (text, checked) == (_text(A), [len(_text(A).encode())])


@pytest.mark.parametrize("branch", ["posix", "win32"])
def test_a_path_that_opens_as_something_else_is_refused_before_any_check_or_read(monkeypatch, tmp_path, branch) -> None:
    """Codex #693 review 1: a FIFO swapped in after the path checks opens (non-blocking) but is not a regular file."""
    path = tmp_path / ".env.gateway"
    _write(path, A)
    real_fstat = os.fstat
    calls: list[str] = []

    def fifo_fstat(fd: int) -> os.stat_result:
        found = real_fstat(fd)
        return os.stat_result((stat.S_IFIFO | 0o600, *tuple(found)[1:]))

    real_open, real_close = os.open, os.close
    opened: list[tuple[int, int]] = []
    closed: list[int] = []

    def recording_open(target: Any, flags: int, *args: Any) -> int:
        fd = real_open(target, flags, *args)
        opened.append((fd, flags))
        return fd

    def recording_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(launch_gate.os, "fstat", fifo_fstat)
    monkeypatch.setattr(launch_gate.os, "open", recording_open)
    monkeypatch.setattr(launch_gate.os, "close", recording_close)
    monkeypatch.setattr(launch_gate, "_validate_posix_permissions", lambda fd: calls.append("posix"))
    adapter = SimpleNamespace(check_file_permissions=lambda _fd: calls.append("win32") or True)
    with pytest.raises(launch_gate.LaunchGateError) as refused:
        launch_gate.read_config_file_checked(path, platform_name=branch, win32_security_adapter=adapter)
    assert refused.value.code == "CONFIG_FILE_NOT_REGULAR" and calls == []
    assert "synth" not in str(refused.value)
    [(fd, flags)] = opened
    nonblocking = getattr(os, "O_NONBLOCK", 0)  # Codex #693 review 2: a FIFO's open must not wait (POSIX only)
    assert flags & nonblocking == nonblocking and closed == [fd]  # the refused descriptor is closed


@pytest.mark.parametrize("layer", [CredentialLayer.ENVIRONMENT, CredentialLayer.CONFIG_FILE, CredentialLayer.KEYRING])
def test_a_parsed_mapping_reports_the_same_values_and_provenance_as_the_file(tmp_path: Path, layer: CredentialLayer) -> None:
    environ: dict[str, str] = {}
    keyring = FakeKeyring()
    if layer is CredentialLayer.ENVIRONMENT:
        environ = {
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY": "envkey" + "e" * 16,  # pragma: allowlist secret - synthetic test value
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": "envsecret" + "e" * 16,
        }  # pragma: allowlist secret - synthetic test value
    if layer is not CredentialLayer.KEYRING:
        _write(tmp_path / ".env.gateway", A)  # below the environment, above the keyring
    keyring.set_password("optimus-cost-agent", "model_provider_api_key", "ringkey" + "k" * 16)
    keyring.set_password("optimus-cost-agent", "local_gateway_shared_secret", "ringsecret" + "k" * 16)
    mapping = _parse_env_gateway_file(tmp_path / ".env.gateway")
    elsewhere = tmp_path / "no-config-here"  # with a mapping given, the file is not read

    from_file = resolve_provider_credentials(environ, config_root=tmp_path, keyring_backend=keyring)
    from_mapping = resolve_provider_credentials(environ, config_root=elsewhere, keyring_backend=keyring, dotenv_values=mapping)
    assert from_mapping == from_file
    assert from_mapping.api_key_provenance.layer is layer

    secret_from_file = resolve_shared_secret_with_provenance(environ, config_root=tmp_path, keyring_backend=keyring)
    secret_from_mapping = resolve_shared_secret_with_provenance(
        environ,
        config_root=elsewhere,
        keyring_backend=keyring,
        dotenv_values=mapping,
    )
    assert secret_from_mapping == secret_from_file
    assert secret_from_mapping[1].layer is layer


def _unreadable_launch(monkeypatch, tmp_path: Path, command: str, contents: bytes) -> int:
    """#726: one real command entry point over a `.env.gateway` with these bytes. Nothing past the refusal may run."""
    from optimus.acp import __main__ as acp_main

    workspace, config = tmp_path / "workspace", tmp_path / "config"
    workspace.mkdir()
    path = (workspace if command == "run-gateway" else config) / ".env.gateway"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(contents)
    path.chmod(0o600)
    for name in _NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in _REQUIRED_LAUNCH_ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", str(config))
    roots = TrustedOperatorRoots(default_config_root=config, approval_runtime_root=tmp_path / "runtime")

    def unreachable(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ran past the refusal")

    if command == "run-gateway":
        monkeypatch.setattr(launch_approval_cli.subprocess, "run", unreachable)
        monkeypatch.setattr(launch_approval_cli, "_require_tty", lambda: None)
        return launch_approval_cli._cmd_run_gateway(
            workspace, bind_host="127.0.0.1", bind_port=8765, trusted_roots=roots, credential_keyring_backend=FakeKeyring()
        )
    monkeypatch.setattr(acp_main, "keyring", FakeKeyring())
    monkeypatch.setattr(acp_main, "resolve_trusted_operator_roots", lambda **_: roots)
    for name in ("ensure_local_redis", "ensure_local_phoenix", "ensure_local_gateway", "confirm_local_redis", "build_configured_server"):
        monkeypatch.setattr(acp_main, name, unreachable)
    return acp_main.main(["--workspace-root", str(workspace)])


@pytest.mark.parametrize("command", ["optimus-agent", "run-gateway"])
def test_an_env_gateway_that_is_not_utf8_is_refused_by_name_without_its_contents(monkeypatch, tmp_path, capsys, command) -> None:
    contents = _text(A).encode() + b"NOTE=caf\xe9\n"  # saved as Latin-1

    assert _unreadable_launch(monkeypatch, tmp_path, command, contents) == 2

    err = capsys.readouterr().err
    assert "CONFIG_FILE_NOT_UTF8" in err and ".env.gateway" in err and "not valid UTF-8" in err
    assert "Traceback" not in err and "synth" not in err and "caf" not in err and "xe9" not in err


def test_the_not_utf8_refusal_does_not_carry_the_files_bytes(tmp_path: Path) -> None:
    """A UnicodeDecodeError holds the whole file in `.object`, so the refusal may not keep it, even as its context."""
    path = tmp_path / ".env.gateway"
    path.write_bytes(_text(A).encode() + b"\xff")
    adapter = SimpleNamespace(check_file_permissions=lambda _fd: True)
    with pytest.raises(launch_gate.LaunchGateError) as refused:
        launch_gate.read_config_file_checked(path, platform_name="win32", win32_security_adapter=adapter)
    assert refused.value.code == "CONFIG_FILE_NOT_UTF8"
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    frames = [frame.frame for frame in refused.traceback if frame.path == Path(launch_gate.__file__)]
    assert frames and "synth" not in repr([frame.f_locals for frame in frames])  # nor its traceback (Codex review 1, finding 2)


@pytest.mark.parametrize("command", ["optimus-agent", "run-gateway"])
def test_an_env_gateway_whose_read_fails_is_refused(monkeypatch, tmp_path, capsys, command) -> None:
    """The sibling of the same shape: the file opens and passes its checks, then the read itself fails (a locked range, a bad disk)."""

    class FailingRead:
        def __enter__(self) -> FailingRead:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self) -> bytes:
            raise OSError(5, "synthread")

    real_open = open
    monkeypatch.setattr(
        launch_gate, "open", lambda file, *a, **k: FailingRead() if isinstance(file, int) else real_open(file, *a, **k), raising=False
    )

    assert _unreadable_launch(monkeypatch, tmp_path, command, _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "CONFIG_FILE_READ_FAILED" in err and ".env.gateway" in err
    assert "Traceback" not in err and "synth" not in err
