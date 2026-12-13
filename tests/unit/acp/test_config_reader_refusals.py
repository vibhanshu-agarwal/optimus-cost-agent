"""#726 site 5: the launch's other configuration files. One whose read fails stops the command that needed it with a typed
refusal that names the file, never its contents, where a raw `OSError` escaped before. The failing read is simulated:
each test drives a real entry point over a file that exists. Fake keyrings and synthetic values only; nothing starts."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from optimus.acp import __main__ as acp_main
from optimus.acp import local_infra, memory_setup
from optimus_gateway import __main__ as gateway_main
from optimus_model_policy import binding
from optimus_model_policy.binding import OPERATOR_OVERRIDE_FILENAME
from optimus_security import accounting_config, memory_index_config, memory_store_config
from tests.unit.acp.conftest import FakeKeyring
from tests.unit.acp.test_env_gateway_single_read import A, _text, _unreadable_launch
from tests.unit.acp.test_main_wiring import _authorize, _base_env, _no_host_infrastructure, _patch_common  # noqa: F401 - fixture
from tests.unit.optimus_gateway.test_main_model_registry import _manifest, started  # noqa: F401 - fixture

REGISTRY = OPERATOR_OVERRIDE_FILENAME
ACCOUNTING = f"accounting/{accounting_config.CONFIG_NAME}"
REFERENCES = f"accounting/{accounting_config.REFERENCES_NAME}"
INDEX = f"memory-index/{memory_index_config.CONFIG_NAME}"
STORE = f"memory-store/{memory_store_config.CONFIG_NAME}"

# file -> (the launch gate's code, the Gateway's argument that names it)
_FILES = {
    REGISTRY: ("MODEL_REGISTRY_INVALID", "--registry-override"),
    ACCOUNTING: ("ACCOUNTING_CONFIG_INVALID", "--accounting-root"),
    REFERENCES: ("ACCOUNTING_CONFIG_INVALID", "--accounting-root"),
    INDEX: ("MEMORY_INDEX_CONFIG_INVALID", "--memory-index-root"),
    STORE: ("MEMORY_STORE_CONFIG_INVALID", "--memory-store-root"),
}


@pytest.fixture(autouse=True)
def _no_process_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(binding, "_operator_override", None)  # a launch sets it for its whole process; restored after each test


def _write(config_root: Path, name: str, contents: bytes = b"synthcontents") -> Path:
    path = config_root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if name == REFERENCES:  # read only beside an accounting configuration
        _write(config_root, ACCOUNTING)
    path.write_bytes(contents)
    return path


def _fail_reads_of(monkeypatch: pytest.MonkeyPatch, target: Path) -> None:
    real = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        if self.name == target.name:
            raise PermissionError(13, "synthread", str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def _assert_names_only(err: str, path: Path) -> None:
    assert path.name in err
    assert "Traceback" not in err and "synth" not in err and "xe9" not in err


@pytest.mark.parametrize("name", _FILES)
def test_a_launch_refuses_a_configuration_it_cannot_read(monkeypatch, tmp_path, capsys, name) -> None:
    path = _write(tmp_path / "config", name)
    _fail_reads_of(monkeypatch, path)

    assert _unreadable_launch(monkeypatch, tmp_path, "optimus-agent", _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert _FILES[name][0] in err and "cannot read" in err
    _assert_names_only(err, path)


@pytest.mark.parametrize("name", _FILES)
def test_the_gateway_refuses_to_start_on_a_configuration_it_cannot_read(monkeypatch, tmp_path, capsys, started, name) -> None:  # noqa: F811
    path = _write(tmp_path, name)
    _fail_reads_of(monkeypatch, path)
    option = _FILES[name][1]
    named = path if name == REGISTRY else path.parent

    assert gateway_main.main(["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(None), option, str(named)]) == 2

    err = capsys.readouterr().err
    assert started == [] and "cannot read" in err and "refusing to start" in err
    _assert_names_only(err, path)


def test_run_gateway_refuses_a_registry_override_it_cannot_read(monkeypatch, tmp_path, capsys) -> None:
    path = _write(tmp_path / "config", REGISTRY)
    _fail_reads_of(monkeypatch, path)

    assert _unreadable_launch(monkeypatch, tmp_path, "run-gateway", _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "model registry is not trustworthy" in err and "cannot read" in err
    _assert_names_only(err, path)


@pytest.mark.parametrize("command", ["optimus-agent", "run-gateway", "gateway"])
def test_a_registry_override_that_is_not_utf8_is_refused_by_name(monkeypatch, tmp_path, capsys, started, command) -> None:  # noqa: F811
    path = _write(tmp_path / "config", REGISTRY, b"# synthcontents caf\xe9\n")  # saved as Latin-1

    if command == "gateway":
        argv = ["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(None), "--registry-override", str(path)]
        assert gateway_main.main(argv) == 2
    else:
        assert _unreadable_launch(monkeypatch, tmp_path, command, _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "not valid UTF-8" in err
    _assert_names_only(err, path)


@pytest.mark.parametrize("module", [accounting_config, memory_index_config, memory_store_config])
def test_a_json_configuration_that_is_not_utf8_still_turns_only_its_feature_off(tmp_path, module) -> None:
    """Already typed before #726, and never a reason to refuse the launch: its bytes still give a literal to approve."""
    (tmp_path / module.CONFIG_NAME).write_bytes(b'{"host": "caf\xe9"}')
    literal, config, refusal = module.read(tmp_path)[:3]
    assert literal == module.config_literal(tmp_path) and (config, refusal) == (None, "malformed")


@pytest.mark.parametrize(
    ("name", "ensure", "setup"),
    [
        (INDEX, local_infra.ensure_memory_redis, memory_setup.run_setup),
        (STORE, local_infra.ensure_memory_store_redis, memory_setup.run_store_setup),
    ],
)
def test_memory_setup_and_its_redis_name_the_configuration_they_cannot_read(monkeypatch, tmp_path, name, ensure, setup) -> None:
    path = _write(tmp_path, name)
    _fail_reads_of(monkeypatch, path)

    status = ensure(path.parent, start=False)
    assert status.state == "conflict"
    _assert_names_only(status.detail, path)

    def unreachable(_description: str) -> bool:
        raise AssertionError("asked to set up over a file it could not read")

    with pytest.raises(memory_setup.MemorySetupError) as refused:
        setup(tmp_path, keyring_backend=FakeKeyring(), confirm=unreachable, lock_root=tmp_path)
    _assert_names_only(str(refused.value), path)


@pytest.mark.usefixtures("isolated_windows_known_folders")
@pytest.mark.parametrize("name", [REGISTRY, INDEX, STORE])
@pytest.mark.parametrize("check_config", [False, True])
def test_a_configuration_that_stops_being_readable_after_approval_ends_the_launch_typed(
    monkeypatch, tmp_path, capsys, name, check_config
) -> None:
    """Pre-flight and the server composition read these files again after the gate has passed them."""
    _authorize(monkeypatch, tmp_path, _base_env())
    path = _write(tmp_path / "later", name)

    def read_again(*_args: Any, **_kwargs: Any) -> None:
        _fail_reads_of(monkeypatch, path)
        if name == REGISTRY:
            binding.use_operator_override(path)
            binding.trusted_snapshot()
        else:
            (memory_index_config if name == INDEX else memory_store_config).read(path.parent)

    _patch_common(monkeypatch, server_factory=read_again)
    monkeypatch.setattr(acp_main, "run_preflight", read_again)

    argv = ["--no-auto-start", *(["--check-config"] if check_config else []), "--workspace-root", str(tmp_path)]
    assert acp_main.main(argv) == 2
    err = capsys.readouterr().err
    assert "cannot read" in err
    _assert_names_only(err, path)
