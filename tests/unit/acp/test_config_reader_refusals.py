"""#726 site 5: the launch's other configuration files. One whose read fails stops the command that needed it with a typed
refusal that names the file, never its contents, where a raw `OSError` escaped before. The failing read is simulated:
each test drives a real entry point over a file that exists. Fake keyrings and synthetic values only; nothing starts."""

from __future__ import annotations

from pathlib import Path

import pytest

from optimus.acp import __main__ as acp_main
from optimus.acp import launch_approval_cli, local_infra, memory_setup
from optimus.acp.operator_paths import OperatorPathConfigurationError, resolve_authorized_operator_paths
from optimus.acp.trusted_paths import TrustedOperatorRoots
from optimus_gateway import __main__ as gateway_main
from optimus_model_policy import binding, registry
from optimus_model_policy.binding import OPERATOR_OVERRIDE_FILENAME
from optimus_model_policy.registry import RegistryError, load_registry
from optimus_security import accounting_config, memory_index_config, memory_store_config
from tests.unit.acp.conftest import FakeKeyring
from tests.unit.acp.test_env_gateway_single_read import A, _text, _unreadable_launch
from tests.unit.acp.test_local_infra_model_registry import _spawned_args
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
    assert path.name in err and str(path.parent) not in err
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


@pytest.mark.parametrize(
    ("name", "compose"),
    [
        (INDEX, local_infra.gateway_memory_index),
        (STORE, local_infra.gateway_memory_store),
    ],
)
def test_a_configuration_that_stops_being_readable_after_approval_says_why_its_feature_is_off(monkeypatch, tmp_path, name, compose) -> None:
    path = _write(tmp_path, name)
    _fail_reads_of(monkeypatch, path)
    lines: list[str] = []

    assert compose(tmp_path, "the approved literal", log=lines.append) == (None, None)

    _assert_names_only("\n".join(lines), path)
    assert "cannot read" in lines[0]


@pytest.mark.parametrize("name", [ACCOUNTING, REFERENCES])
def test_an_accounting_file_that_stops_being_readable_after_approval_stops_the_launch(monkeypatch, tmp_path, name) -> None:
    """A Gateway without accounting loses its own usage stream for the session, so the launch must not go on quietly."""
    path = _write(tmp_path, name)
    approved = accounting_config.config_literal(accounting_config.accounting_root(tmp_path))
    _fail_reads_of(monkeypatch, path)

    with pytest.raises(local_infra.LocalInfrastructureError) as stopped:
        _spawned_args(tmp_path, monkeypatch, config_root=tmp_path, usage_accounting=True, approved_accounting_config=approved)
    assert stopped.value.code == "ACCOUNTING_CONFIG_UNREADABLE"
    _assert_names_only(stopped.value.user_message, path)


def test_the_not_utf8_registry_refusal_does_not_carry_the_files_bytes(tmp_path) -> None:
    """Codex review 1: a UnicodeDecodeError holds the whole file in `.object`, and the reader's frame held it too."""
    path = _write(tmp_path, REGISTRY, b"# synthcontents caf\xe9\n")
    with pytest.raises(RegistryError) as refused:
        load_registry(binding.packaged_defaults(), operator=path)
    assert refused.value.code == "OVERRIDE_NOT_UTF8"
    assert refused.value.__cause__ is None and refused.value.__context__ is None
    frames = [frame.frame for frame in refused.traceback if frame.path == Path(registry.__file__)]
    assert frames and "synth" not in repr([frame.f_locals for frame in frames])


@pytest.mark.parametrize(
    "value",
    ["!!int synthcontents", "!!bool synthcontents", "!!float synthcontents", "!!int ''", "9" * 5000, "[" * 3000]
    + ["!!float '" + "1:" * 400 + "1'"],
    ids=["int", "bool", "float", "empty", "too-long", "too-deep", "too-large"],
)
def test_a_registry_override_value_yaml_cannot_convert_is_refused_without_the_value(monkeypatch, tmp_path, capsys, value) -> None:
    """Codex review 2: the YAML library raises its own plain errors here, and some of them quote the value."""
    _write(tmp_path / "config", REGISTRY, f"policy_version: {value}\n".encode())

    assert _unreadable_launch(monkeypatch, tmp_path, "optimus-agent", _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "MODEL_REGISTRY_INVALID: YAML_REJECTED" in err and "synth" not in err and "Traceback" not in err


def test_a_registry_override_with_text_that_cannot_be_encoded_is_refused(monkeypatch, tmp_path, capsys) -> None:
    """A lone surrogate parses and validates, then cannot be hashed for the approval literal."""
    _write(tmp_path / "config", REGISTRY, b'models: {anthropic/claude-haiku-5.5: {default_reasoning: "synthcontents \\ud800"}}\n')

    assert _unreadable_launch(monkeypatch, tmp_path, "optimus-agent", _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "MODEL_REGISTRY_INVALID: SCHEMA_INVALID" in err and "synth" not in err and "Traceback" not in err


@pytest.mark.parametrize("command", ["optimus-agent", "run-gateway", "gateway"])
@pytest.mark.parametrize(
    "override",
    [
        'models: {anthropic/claude-haiku-5.5: {prices: {input_usd_per_million: "7e1000000"}}}',
        "output_reserve_tokens: {implementer: 0x7" + "0" * 5000 + "}",
    ],
    ids=["price", "count"],
)
def test_a_registry_override_number_too_large_to_hash_is_refused(monkeypatch, tmp_path, capsys, started, command, override) -> None:  # noqa: F811
    """Site 8: it passed validation, then hashing it for the approval literal ended the command with a traceback."""
    path = _write(tmp_path / "config", REGISTRY, override.encode())

    if command == "gateway":
        argv = ["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(None), "--registry-override", str(path)]
        assert gateway_main.main(argv) == 2 and started == []
    else:
        assert _unreadable_launch(monkeypatch, tmp_path, command, _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "SCHEMA_INVALID" in err and "1000000" not in err and "0000" not in err and "Traceback" not in err


def _unreachable(monkeypatch: pytest.MonkeyPatch, directory: Path) -> None:
    real = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self == directory:  # what Windows raises for a network share that refuses the sign-in, even when not strict
            raise OSError(22, "synthrefused", str(self), 1326)
        return real(self, strict)

    monkeypatch.setattr(Path, "resolve", resolve)


@pytest.mark.parametrize("command", ["optimus-agent", "run-gateway"])
def test_a_configuration_directory_that_cannot_be_resolved_is_refused(monkeypatch, tmp_path, capsys, command) -> None:
    """Site 8: `OPTIMUS_CONFIG_ROOT` on a share or drive Windows cannot open ended the command with a traceback."""
    (tmp_path / "config").mkdir()
    _unreachable(monkeypatch, tmp_path / "config")

    assert _unreadable_launch(monkeypatch, tmp_path, command, _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "configuration directory cannot be opened" in err and "OPTIMUS_CONFIG_ROOT" in err
    assert "Traceback" not in err and "synth" not in err


@pytest.mark.parametrize("root", ["relative", "unreachable"])
@pytest.mark.parametrize("command", ["approve", "run", "scoped-verify"])
def test_optimus_trust_refuses_a_bad_configuration_directory(monkeypatch, tmp_path, capsys, command, root) -> None:
    """Site 8: these commands resolve the directory before they open the approval store, and did not catch its refusal."""
    config = tmp_path / "config"
    monkeypatch.setenv("OPTIMUS_CONFIG_ROOT", "relative-config" if root == "relative" else str(config))
    _unreachable(monkeypatch, config)
    monkeypatch.setattr(launch_approval_cli, "_require_tty", lambda: None)
    monkeypatch.setattr(launch_approval_cli.DurableWriteIntent, "read", lambda _receipt: None)
    monkeypatch.setattr(launch_approval_cli, "_resolve_store", lambda *_a, **_k: pytest.fail("opened the approval store"))
    rest = {
        "approve": ["--mode", "durable"],
        "run": ["--", "synthtarget"],
        "scoped-verify": [str(tmp_path / "receipt"), "0" * 64],
    }

    assert launch_approval_cli.main(["--workspace-root", str(tmp_path), command, *rest[command]]) == 2

    err = capsys.readouterr().err
    assert err.startswith("optimus-trust: ") and "OPTIMUS_CONFIG_ROOT" in err and "synth" not in err


def test_a_default_configuration_directory_that_cannot_be_resolved_is_refused(monkeypatch, tmp_path) -> None:
    """The same for the operating system's own folder, which a company can redirect to a share."""
    roots = TrustedOperatorRoots(default_config_root=tmp_path / "config", approval_runtime_root=tmp_path / "runtime")
    _unreachable(monkeypatch, roots.default_config_root)

    with pytest.raises(OperatorPathConfigurationError):
        resolve_authorized_operator_paths(workspace_root=tmp_path / "workspace", snapshot_values={}, trusted_roots=roots)


@pytest.mark.parametrize("override", [True, False])
def test_a_workspace_that_cannot_be_resolved_is_not_blamed_on_the_configuration_directory(monkeypatch, tmp_path, override) -> None:
    """Codex, site 8 round 2: the operator would be told to repair the wrong folder."""
    roots = TrustedOperatorRoots(default_config_root=tmp_path / "config", approval_runtime_root=tmp_path / "runtime")
    _unreachable(monkeypatch, tmp_path / "workspace")

    with pytest.raises(OperatorPathConfigurationError, match="WORKSPACE_ROOT_UNAVAILABLE") as refused:
        resolve_authorized_operator_paths(
            workspace_root=tmp_path / "workspace",
            snapshot_values={"OPTIMUS_CONFIG_ROOT": str(tmp_path / "config")} if override else {},
            trusted_roots=roots,
        )

    assert "synthrefused" not in str(refused.value)
    assert isinstance(refused.value.__cause__, OSError)


@pytest.mark.parametrize("override", [True, False])
def test_each_configuration_directory_lookup_is_translated_and_none_is_added(monkeypatch, tmp_path, override) -> None:
    """Codex, site 8 round 4: a share can fail at any lookup, and one lookup more than before can refuse a launch that worked."""
    config = tmp_path / "config"
    roots = TrustedOperatorRoots(default_config_root=config, approval_runtime_root=tmp_path / "runtime")
    real, seen, fail_at = Path.resolve, 0, 0

    def resolve(self: Path, strict: bool = False) -> Path:
        nonlocal seen
        if self == config:
            seen += 1
            if seen == fail_at:
                raise OSError(22, "synthrefused", str(self), 1326)
        return real(self, strict)

    def run(failing: int = 0) -> None:
        nonlocal seen, fail_at
        seen, fail_at = 0, failing
        values = {"OPTIMUS_CONFIG_ROOT": str(config)} if override else {}
        resolve_authorized_operator_paths(workspace_root=tmp_path / "workspace", snapshot_values=values, trusted_roots=roots)

    monkeypatch.setattr(Path, "resolve", resolve)
    run()
    assert seen == (4 if override else 1)  # what it was before the refusal was typed
    for failing in range(1, seen + 1):
        with pytest.raises(OperatorPathConfigurationError, match="cannot be opened"):
            run(failing)


@pytest.mark.parametrize(
    ("main", "args"),
    [(acp_main.main, []), (acp_main.main, ["--setup"]), (launch_approval_cli.main, ["run-gateway"])],
)
def test_workspace_resolution_failure_is_a_value_free_cli_refusal(monkeypatch, tmp_path, capsys, main, args) -> None:
    workspace = tmp_path / "synth-workspace"
    _unreachable(monkeypatch, workspace)

    assert main(["--workspace-root", str(workspace), *args]) == 2

    err = capsys.readouterr().err
    assert "WORKSPACE_ROOT_UNAVAILABLE" in err
    assert "configuration directory" not in err and "synth" not in err and "Traceback" not in err


@pytest.mark.parametrize("command", ["optimus-agent", "run-gateway", "gateway"])
def test_launch_refuses_unreadable_packaged_registry(monkeypatch, tmp_path, capsys, started, command) -> None:  # noqa: F811
    package_file = binding.packaged_defaults()
    _fail_reads_of(monkeypatch, package_file)

    if command == "gateway":
        assert gateway_main.main(["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(None)]) == 2
        assert started == []
    else:
        assert _unreadable_launch(monkeypatch, tmp_path, command, _text(A).encode()) == 2

    err = capsys.readouterr().err
    assert "PACKAGED_REGISTRY_READ_FAILED" in err and "cannot read the installed model registry" in err
    assert str(package_file.parent) not in err and "synth" not in err and "Traceback" not in err


@pytest.mark.parametrize(
    ("filename", "flags", "code"),
    [
        ("auto_overlay.yaml", ["--auto-composition"], "PACKAGED_REGISTRY_READ_FAILED"),
        ("test_profile_attached.yaml", ["--plan12-test-profile", "attached"], "PACKAGED_REGISTRY_READ_FAILED"),
    ],
)
def test_gateway_refuses_unreadable_packaged_overlay(monkeypatch, capsys, started, filename, flags, code) -> None:  # noqa: F811
    package_file = binding.packaged_defaults().with_name(filename)
    _fail_reads_of(monkeypatch, package_file)

    assert gateway_main.main(["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(None), *flags]) == 2

    err = capsys.readouterr().err
    assert started == [] and code in err
    assert str(package_file.parent) not in err and "synth" not in err and "Traceback" not in err


@pytest.mark.parametrize(
    ("argument", "reason"),
    [
        ("--accounting-root", "ACCOUNTING_ROOT_UNAVAILABLE"),
        ("--memory-index-root", "MEMORY_INDEX_ROOT_UNAVAILABLE"),
        ("--memory-store-root", "MEMORY_STORE_ROOT_UNAVAILABLE"),
    ],
)
def test_relative_gateway_directory_cannot_be_resolved_after_cwd_disappears(monkeypatch, capsys, started, argument, reason) -> None:  # noqa: F811
    relative_root = Path("synth-relative-root")
    _unreachable(monkeypatch, relative_root)
    argv = ["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", _manifest(None), argument, str(relative_root)]

    assert gateway_main.main(argv) == 2

    err = capsys.readouterr().err
    assert started == [] and reason in err
    assert "synth" not in err and "Traceback" not in err
