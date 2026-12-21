"""#726 site 7: the launch gate reads the approved configuration files once, and the launch reads them again to set the
Gateway up. A file that changes in between is never dropped quietly. Without its accounting the Gateway's usage stream is lost
for the session, so that stops the launch; without the index or the store the launch goes on and the panel says why. Each test
drives a real command and makes the change where it would happen. Fake keyrings and synthetic values only; nothing starts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from optimus.acp import __main__ as acp_main
from optimus.acp import local_infra, trusted_paths
from optimus.acp.gateway_refusal import GatewayRefusalServer
from optimus_model_policy.binding import APPROVAL_LITERAL_NAME, trusted_approval_literal
from optimus_security import accounting_config
from tests.unit.acp.conftest import authorize_workspace_for_test
from tests.unit.acp.test_config_reader_refusals import ACCOUNTING, INDEX, REFERENCES, STORE, _assert_names_only, _fail_reads_of, _write
from tests.unit.acp.test_gateway_attach_wiring import _ENV, launch  # noqa: F401 - fixture
from tests.unit.acp.test_operator_registry_override import _run_gateway

Change = Callable[[pytest.MonkeyPatch, Path], object]

_CHANGES: dict[str, Change] = {
    "deleted": lambda _patch, path: path.unlink(),
    "edited": lambda _patch, path: path.write_bytes(b"synthedited"),
    "too-large": lambda _patch, path: path.write_bytes(b"synth" * 20_000),
    "unreadable": _fail_reads_of,
}
_CODES = {"unreadable": "ACCOUNTING_CONFIG_UNREADABLE"}  # every other change: ACCOUNTING_CONFIG_CHANGED


@pytest.fixture(autouse=True)
def _own_posix_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The suite gives each test its own operator folders on Windows only; these tests write there, so never the real home."""
    home = SimpleNamespace(home_dir=tmp_path.parent / f"{tmp_path.name}-home")
    monkeypatch.setattr(trusted_paths, "_real_posix_home", lambda: home)
    monkeypatch.delenv("OPTIMUS_CONFIG_ROOT", raising=False)  # the launch reads the process environment; the approval does not


def _config_root(workspace: Path) -> Path:
    candidate = authorize_workspace_for_test(env=_ENV, workspace_root=workspace, fake_keyring=acp_main.keyring)  # type: ignore[arg-type]
    return candidate.operator_paths.config_root


def _approve_with(workspace: Path, name: str) -> Path:
    path = _write(_config_root(workspace), name)
    _config_root(workspace)  # approved again, now over the file
    return path


def _after(monkeypatch: pytest.MonkeyPatch, step: str, change: Callable[[], object]) -> None:
    """Make the change once, when the launch reaches this step."""
    real, pending = getattr(acp_main, step), [change]

    def reached(*args: Any, **kwargs: Any) -> Any:
        while pending:
            pending.pop()()
        return real(*args, **kwargs)

    monkeypatch.setattr(acp_main, step, reached)


@pytest.fixture
def no_gateway_child(monkeypatch: pytest.MonkeyPatch) -> None:
    def spawned(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a Gateway was started without the approved configuration")

    monkeypatch.setattr(local_infra.subprocess, "Popen", spawned)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *_a, **_k: False)


# The step after the gate's read and before the launch works out its Gateway's identity; the step between that and the start.
_BEFORE_IDENTITY, _BEFORE_START = "revalidate_workspace_security_state", "ensure_local_redis"


@pytest.mark.parametrize("how", _CHANGES)
@pytest.mark.parametrize("step", [_BEFORE_IDENTITY, _BEFORE_START])
@pytest.mark.parametrize("name", [ACCOUNTING, REFERENCES])
def test_accounting_that_changes_during_a_launch_is_refused_in_the_panel(
    launch,  # noqa: F811
    no_gateway_child,
    monkeypatch,
    tmp_path,
    capsys,
    name,
    step,
    how,
) -> None:
    path = _approve_with(tmp_path, name)
    _after(monkeypatch, step, lambda: _CHANGES[how](monkeypatch, path))

    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0

    [server] = launch["served"]
    assert isinstance(server, GatewayRefusalServer) and launch["built"] == [] and launch["delivery"] == []
    err = capsys.readouterr().err
    assert _CODES.get(how, "ACCOUNTING_CONFIG_CHANGED") in err and "starts without accounting" not in err
    _assert_names_only(err, path)


@pytest.mark.parametrize("flags", [[], ["--check-config", "--strict"]], ids=["serve", "strict-check"])
@pytest.mark.parametrize("how", _CHANGES)
def test_accounting_that_changes_as_the_gateway_starts_is_the_stated_reason(
    launch,  # noqa: F811
    monkeypatch,
    tmp_path,
    capsys,
    how,
    flags,
) -> None:
    """The Gateway reads the file itself and exits when it is not the signed one; the reason used to stay in its log."""
    path = _approve_with(tmp_path, ACCOUNTING)

    class ExitedChild:
        pid, returncode = 1, 2

        def poll(self) -> int:
            return 2

    def start(*_args: Any, **_kwargs: Any) -> ExitedChild:
        _CHANGES[how](monkeypatch, path)
        return ExitedChild()

    monkeypatch.setattr(local_infra.subprocess, "Popen", start)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *_a, **_k: False)

    assert acp_main.main([*flags, "--workspace-root", str(tmp_path)]) == (2 if flags else 0)

    assert launch["built"] == [] and launch["preflight"] == [] and launch["delivery"] == []
    assert flags or isinstance(launch["served"][0], GatewayRefusalServer)
    err = capsys.readouterr().err
    assert _CODES.get(how, "ACCOUNTING_CONFIG_CHANGED") in err and "Traceback" not in err and "synth" not in err


def test_accounting_that_appears_during_a_launch_is_refused(launch, no_gateway_child, monkeypatch, tmp_path, capsys) -> None:  # noqa: F811
    root = _config_root(tmp_path)
    _after(monkeypatch, _BEFORE_IDENTITY, lambda: _write(root, ACCOUNTING))
    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0
    assert isinstance(launch["served"][0], GatewayRefusalServer)
    assert "ACCOUNTING_CONFIG_CHANGED" in capsys.readouterr().err


@pytest.mark.parametrize(
    "flags", [["--check-config"], ["--check-config", "--strict"], ["--check-config", "--no-auto-start"], ["--no-auto-start"]]
)
def test_every_way_to_start_refuses_accounting_that_changed(launch, no_gateway_child, monkeypatch, tmp_path, capsys, flags) -> None:  # noqa: F811
    path = _approve_with(tmp_path, ACCOUNTING)
    _after(monkeypatch, _BEFORE_IDENTITY, path.unlink)
    check = "--check-config" in flags
    assert acp_main.main([*flags, "--workspace-root", str(tmp_path)]) == (2 if check else 0)
    assert len(launch["served"]) == (0 if check else 1) and launch["built"] == [] and launch["preflight"] == []
    err = capsys.readouterr().err
    assert "ACCOUNTING_CONFIG_CHANGED" in err and "Traceback" not in err


def _approval(config_root: Path) -> SimpleNamespace:
    literal = accounting_config.config_literal(accounting_config.accounting_root(config_root))
    return SimpleNamespace(
        security_literals={APPROVAL_LITERAL_NAME: trusted_approval_literal(), accounting_config.SECURITY_LITERAL_NAME: literal}
    )


@pytest.mark.parametrize("name", [ACCOUNTING, REFERENCES])
def test_run_gateway_refuses_accounting_it_cannot_read(monkeypatch, tmp_path, name) -> None:
    path = _write(tmp_path / "config", name)
    approval = _approval(tmp_path / "config")
    _fail_reads_of(monkeypatch, path)

    code, spawned, err = _run_gateway(tmp_path, monkeypatch, approval=approval)

    assert (code, spawned) == (2, []) and "ACCOUNTING_CONFIG_UNREADABLE" in err
    _assert_names_only(err, path)


def test_run_gateway_still_starts_and_says_so_when_accounting_is_not_the_approved_one(monkeypatch, tmp_path) -> None:
    """Edited since the approval, which can be days old: the person at this terminal is told, and the models still work."""
    path = _write(tmp_path / "config", ACCOUNTING)
    approval = _approval(tmp_path / "config")
    path.write_bytes(b"synthedited")

    code, [args], err = _run_gateway(tmp_path, monkeypatch, approval=approval)

    assert code == 0 and "--accounting-root" not in args and "starts without accounting" in err


@pytest.mark.parametrize("how", _CHANGES)
@pytest.mark.parametrize(("name", "notice"), [(INDEX, "memory_notice"), (STORE, "memory_store_notice")], ids=["index", "store"])
def test_an_index_or_store_that_changes_during_a_launch_is_explained_in_the_panel(
    launch,  # noqa: F811
    monkeypatch,
    tmp_path,
    name,
    notice,
    how,
) -> None:
    path = _approve_with(tmp_path, name)
    _after(monkeypatch, _BEFORE_IDENTITY, lambda: _CHANGES[how](monkeypatch, path))
    monkeypatch.setattr(acp_main, "confirm_running_gateway", lambda *_a, **_k: None)

    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0

    [built] = launch["built"]
    text = built[notice]
    assert "changed or could not be read" in text and path.name in text and "optimus-trust approve" in text
    assert "has not approved" not in text and "synth" not in text
    assert "memory_index" not in built and "memory_store" not in built


@pytest.mark.parametrize("how", _CHANGES)
@pytest.mark.parametrize("name", [INDEX, STORE])
def test_an_index_or_store_that_changes_while_services_start_is_the_stated_reason(
    launch,  # noqa: F811
    no_gateway_child,
    monkeypatch,
    tmp_path,
    capsys,
    name,
    how,
) -> None:
    """The launch has already named this feature to its Gateway, so it cannot go on. It used to blame a running Gateway."""
    path = _approve_with(tmp_path, name)
    _after(monkeypatch, _BEFORE_START, lambda: _CHANGES[how](monkeypatch, path))

    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0

    assert isinstance(launch["served"][0], GatewayRefusalServer) and launch["built"] == []
    err = capsys.readouterr().err
    assert "MEMORY_CONFIG_CHANGED" in err and ("context index" if name == INDEX else "memory store") in err
    _assert_names_only(err, path)


def test_a_running_gateway_is_still_reused_when_the_store_changes_while_services_start(launch, monkeypatch, tmp_path) -> None:  # noqa: F811
    path = _approve_with(tmp_path, STORE)
    _after(monkeypatch, _BEFORE_START, path.unlink)
    monkeypatch.setattr(local_infra, "_tcp_reachable", lambda *_a, **_k: True)
    monkeypatch.setattr(local_infra, "verify_local_gateway", lambda *_a, **_k: None)

    assert acp_main.main(["--workspace-root", str(tmp_path)]) == 0

    assert "memory-store.json" in launch["built"][0]["memory_store_notice"]


def test_a_store_that_is_not_running_is_explained_in_the_panel(launch, monkeypatch, tmp_path) -> None:  # noqa: F811
    monkeypatch.setattr(acp_main, "gateway_memory_store", lambda *_a, **_k: (tmp_path, "literal"))
    status = SimpleNamespace(state="unavailable", detail="the container is stopped")
    monkeypatch.setattr(acp_main, "ensure_memory_store_redis", lambda *_a, **_k: status)
    monkeypatch.setattr(acp_main, "confirm_running_gateway", lambda *_a, **_k: None)
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0
    assert launch["built"][0]["memory_store_notice"] == "Memory: unavailable (the container is stopped). This session runs without memory."


def test_a_machine_with_no_store_is_told_nothing(launch, monkeypatch, tmp_path) -> None:  # noqa: F811
    monkeypatch.setattr(acp_main, "confirm_running_gateway", lambda *_a, **_k: None)
    assert acp_main.main(["--no-auto-start", "--workspace-root", str(tmp_path)]) == 0
    assert "memory_store_notice" not in launch["built"][0]
