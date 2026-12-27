"""Plan 12.16 Task 5: a memory slot for the ACP scenario suite, written with a stand-in keyring (no OS keyring, no Docker)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from optimus_security.accounting_config import KEYRING_SERVICE as LEDGER_SERVICE
from optimus_security.accounting_config import accounting_root, load
from optimus_security.memory_store_config import KEYRING_SERVICE as STORE_SERVICE
from optimus_security.memory_store_config import memory_store_root
from tests.support import acp_memory_slot as ms
from tests.support.acp_suite_slot import Slot, SlotError, prepare, serving


class _Keyring:
    def __init__(self) -> None:
        self.entries: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, name: str, password: str) -> None:
        self.entries[(service, name)] = password

    def get_password(self, service: str, name: str) -> str | None:
        return self.entries.get((service, name))


@pytest.fixture
def slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Slot:
    from optimus.acp import operator_paths

    monkeypatch.setattr(
        operator_paths, "resolve_trusted_operator_roots", lambda **_kwargs: SimpleNamespace(approval_runtime_root=tmp_path / "locks")
    )
    return prepare(tmp_path / "slot3", index=3, scripts_dir=tmp_path / "scripts")


def test_add_memory_writes_the_slot_s_own_store_and_ledger_and_marks_it(slot: Slot) -> None:
    keyring = _Keyring()
    report = ms.add_memory(slot, keyring_backend=keyring)
    assert Path(report["memory_store"]) == memory_store_root(slot.config_root) / "memory-store.json"
    store = json.loads(Path(report["memory_store"]).read_text(encoding="utf-8"))
    # never the shipped container or port an operator's own setup uses
    assert (store["container"], store["volume"], store["port"]) == ("acp-suite-memory-slot3", "acp-suite-memory-slot3-data", 18883)
    ledger = load(accounting_root(slot.config_root))
    assert ledger is not None and (ledger.host, ledger.port, ledger.database, ledger.user) == ("127.0.0.1", 18884, "acpsuite", "acpsuite")
    services = sorted(service for service, _name in keyring.entries)
    assert services == sorted([STORE_SERVICE, LEDGER_SERVICE])  # exactly two keyring entries, one in each Gateway namespace
    assert keyring.get_password(LEDGER_SERVICE, ledger.credential_name)
    written = [
        Path(report["memory_store"]),
        memory_store_root(slot.config_root) / "users.acl",
        Path(report["accounting"]),
        slot.root / "slot.json",
    ]
    text = "".join(path.read_text(encoding="utf-8") for path in written if path.exists())
    assert not any(password in text for password in keyring.entries.values())  # no password reaches a file
    again = Slot.load(slot.root)
    assert again.features == ("memory_store", "usage_ledger")
    with pytest.raises(SlotError, match="already has features"):
        ms.add_memory(again, keyring_backend=keyring)


def test_a_scenario_runs_only_on_a_slot_whose_features_equal_its_needs(slot: Slot, tmp_path: Path) -> None:
    plain = prepare(tmp_path / "slot4", index=4, scripts_dir=tmp_path / "scripts")
    ms.add_memory(slot, keyring_backend=_Keyring())
    memory = Slot.load(slot.root)
    assert serving([plain, memory], []) == [plain]
    assert serving([plain, memory], ["memory_store", "usage_ledger"]) == [memory]
    assert serving([plain], ["memory_store", "usage_ledger"]) == []


def test_a_slot_refuses_unknown_features(tmp_path: Path) -> None:
    with pytest.raises(SlotError, match="not among"):
        Slot(root=tmp_path / "s", gateway_port=18881, stub_port=18889, seed_commit="0" * 40, redis_db=11, features=("gpu",))


def test_the_ledger_password_reaches_docker_through_the_environment_only(slot: Slot, monkeypatch: pytest.MonkeyPatch) -> None:
    keyring = _Keyring()
    ms.add_memory(slot, keyring_backend=keyring)
    memory = Slot.load(slot.root)
    calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    def docker(*args: str, env: dict[str, str] | None = None, timeout: int = 120) -> Any:
        calls.append((args, env))
        if args[0] == "inspect":  # no such container yet: Docker's own wording is the only absence
            return SimpleNamespace(returncode=1, stdout="", stderr="Error: No such object: acp-suite-ledger-slot3")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(ms, "_docker", docker)
    ms.ledger_up(memory, keyring_backend=keyring)
    run = next((args, env) for args, env in calls if args[0] == "run")
    password = keyring.get_password(LEDGER_SERVICE, load(accounting_root(memory.config_root)).credential_name)  # type: ignore[union-attr]
    assert password not in " ".join(run[0]) and "POSTGRES_PASSWORD" in run[0] and run[1]["POSTGRES_PASSWORD"] == password
    assert "127.0.0.1:18884:5432" in run[0]


def test_a_hand_written_slot_is_refused_so_no_port_reaches_a_shipped_one(tmp_path: Path) -> None:
    """CP3 review 1, finding 11: names and ports come only from a prepared slot (Gateway 18851+10N, stub +8)."""
    odd = Slot(root=tmp_path / "odd", gateway_port=6392, stub_port=6400, seed_commit="0" * 40, redis_db=12)
    with pytest.raises(SlotError, match="not a prepared slot"):
        ms.memory_port(odd)


def test_a_container_that_is_not_the_slot_s_own_is_never_started_or_stopped(slot: Slot, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 review, new 4 and resume #1: a container with the slot's name but another image, port or volume is someone
    else's: the ledger neither starts nor stops it, and no keyring entry is touched."""
    keyring = _Keyring()
    keyring.delete_password = lambda service, name: keyring.entries.pop((service, name))  # type: ignore[attr-defined]
    ms.add_memory(slot, keyring_backend=keyring)
    memory = Slot.load(slot.root)
    foreign = json.dumps(
        [
            {
                "Config": {"Image": "postgres:17"},
                "HostConfig": {"PortBindings": {"5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "18884"}]}},
                "Mounts": [{"Destination": "/var/lib/postgresql/data", "Name": "other"}],
            }
        ]
    )
    calls: list[tuple[str, ...]] = []

    def docker(*args: str, **_kw: Any) -> Any:
        calls.append(args)
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout=foreign, stderr="")
        return SimpleNamespace(returncode=0, stdout="true", stderr="")

    monkeypatch.setattr(ms, "_docker", docker)
    with pytest.raises(SlotError, match="not this slot's"):
        ms.ledger_up(memory, keyring_backend=keyring)
    with pytest.raises(SlotError, match="not this slot's"):
        ms.ledger_down(memory)
    assert not any(a[0] in ("rm", "run", "start", "stop") or a[:2] == ("volume", "rm") for a in calls) and len(keyring.entries) == 2


def test_an_inspection_failure_or_a_failed_stop_never_reads_as_success(slot: Slot, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 resume #2, finding 1: only Docker's "no such object" is absence; any other inspection failure refuses both
    start and stop, and a stop Docker refused raises instead of passing for a stopped ledger."""
    keyring = _Keyring()
    ms.add_memory(slot, keyring_backend=keyring)
    memory = Slot.load(slot.root)
    calls: list[tuple[str, ...]] = []

    def broken(*args: str, **_kw: Any) -> Any:
        calls.append(args)
        return SimpleNamespace(returncode=1, stdout="", stderr="error during connect: the docker daemon is not running")

    monkeypatch.setattr(ms, "_docker", broken)
    with pytest.raises(SlotError, match="could not inspect"):
        ms.ledger_up(memory, keyring_backend=keyring)
    with pytest.raises(SlotError, match="could not inspect"):
        ms.ledger_down(memory)
    assert all(a[0] == "inspect" for a in calls)
    own = json.dumps(
        [
            {
                "Config": {"Image": ms.LEDGER_IMAGE},
                "State": {"Running": True},
                "HostConfig": {"PortBindings": {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18884"}]}},
                "Mounts": [{"Destination": "/var/lib/postgresql/data", "Name": "acp-suite-ledger-slot3-data"}],
            }
        ]
    )

    def stop_refused(*args: str, **_kw: Any) -> Any:
        if args[0] == "inspect":
            return SimpleNamespace(returncode=0, stdout=own, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="cannot stop")

    monkeypatch.setattr(ms, "_docker", stop_refused)
    with pytest.raises(SlotError, match="did not stop"):
        ms.ledger_down(memory)


def test_a_docker_call_that_times_out_or_cannot_start_raises_slot_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 resume #3, minor 2: the acpx run catches SlotError to keep its failure manifest, so a Docker timeout or a
    missing executable reaches it as one."""
    import subprocess

    for failure in (subprocess.TimeoutExpired(["docker"], 1), FileNotFoundError("docker")):

        def run(*_args: Any, _failure: BaseException = failure, **_kwargs: Any) -> Any:
            raise _failure

        monkeypatch.setattr(ms.subprocess, "run", run)
        with pytest.raises(SlotError, match="docker stop failed"):
            ms._docker("stop", "x")


def _dependency_inputs(tmp_path: Path) -> dict[str, Any]:
    from tests.unit.tools.test_gateway_dependency_fixture import POLICY_ENV, _control

    policy = tmp_path / "policy.env"
    policy.write_text("".join(line + "\n" for line in POLICY_ENV.splitlines() if "TOOL_REDIS" not in line), encoding="utf-8")
    corpus, bodies = tmp_path / "corpus.json", tmp_path / "bodies"
    corpus.write_text("{}", encoding="utf-8")
    bodies.mkdir()
    return {"policy": policy, "corpus": corpus, "bodies": bodies, "controls": [_control(tmp_path)]}


def test_add_dependency_binds_the_policy_and_every_input_the_suite_will_serve(slot: Slot, tmp_path: Path) -> None:
    """Plan 12.17 Task 6: the run's driver accepts exactly what add-dependency recorded, by digest."""
    from tests.e2e.acp.test_acpx_runtime_scenarios import _fixture_inputs

    inputs = _dependency_inputs(tmp_path)
    ms.add_dependency(slot, **inputs)
    env = (slot.config_root / ".env.gateway").read_text(encoding="utf-8")
    assert "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED=true" in env
    assert f"OPTIMUS_GATEWAY_TOOL_REDIS_URL=redis://127.0.0.1:6379/{slot.redis_db}" in env
    assert Slot.load(slot.root).features == ("dependency_fixture",)
    argv = _fixture_inputs(Slot.load(slot.root), {"fixture": {"controls": ["osv-a"], "unmatched": 0}})
    assert argv[argv.index("--control") + 1] == str(inputs["controls"][0].resolve())
    inputs["corpus"].write_text('{"changed": true}', encoding="utf-8")
    with pytest.raises(RuntimeError, match="not the input the slot recorded"):
        _fixture_inputs(Slot.load(slot.root), {"fixture": {"controls": [], "unmatched": 0}})
    with pytest.raises(SlotError, match="already has"):
        ms.add_dependency(Slot.load(slot.root), **inputs)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        pytest.param(lambda i: i["policy"].write_text("OPTIMUS_REDIS_URL=redis://x\n", encoding="utf-8"), "only", id="foreign-line"),
        pytest.param(
            lambda i: i["policy"].write_text("OPTIMUS_GATEWAY_DEPENDENCY_ENABLED=false\n", encoding="utf-8"), "on", id="policy-off"
        ),
        pytest.param(lambda i: i["bodies"].rmdir(), "not a directory", id="no-bodies"),
        pytest.param(lambda i: i.update(controls=[i["controls"][0]] * 2), "share a name", id="duplicate-control"),
    ],
)
def test_add_dependency_refuses_and_changes_nothing(slot: Slot, tmp_path: Path, change: Any, match: str) -> None:
    inputs = _dependency_inputs(tmp_path)
    change(inputs)
    with pytest.raises(SlotError, match=match):
        ms.add_dependency(slot, **inputs)
    assert not (slot.config_root / ".env.gateway").exists() and Slot.load(slot.root).features == ()


def test_add_dependency_never_overrides_a_policy_already_in_env_gateway(slot: Slot, tmp_path: Path) -> None:
    env_file = slot.config_root / ".env.gateway"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("OPTIMUS_GATEWAY_TOOL_REDIS_URL=redis://127.0.0.1:6379/0\n", encoding="utf-8")
    with pytest.raises(SlotError, match="already names"):
        ms.add_dependency(slot, **_dependency_inputs(tmp_path))
    assert env_file.read_text(encoding="utf-8") == "OPTIMUS_GATEWAY_TOOL_REDIS_URL=redis://127.0.0.1:6379/0\n"


def _reader(tmp_path: Path, files: dict[str, str], kind: str = "reader") -> Path:
    path = tmp_path / "reader-a.json"
    path.write_text(json.dumps({"kind": kind, "name": "reader-a", "payload": {"files": files}}), encoding="utf-8")
    return path


def test_add_dependency_commits_its_reader_onto_the_seed(slot: Slot, tmp_path: Path) -> None:
    """Plan 12.17 Task 7: every run starts from the reader's workspace pom.xml, and the suite expects it as seed."""
    from tests.support.acp_suite_slot import SEED_FILES, git

    pom = "<project><artifactId>turntable</artifactId></project>"
    report = ms.add_dependency(slot, **_dependency_inputs(tmp_path), reader=_reader(tmp_path, {"pom.xml": pom}))
    assert report["seed_files"] == ["pom.xml"]
    again = Slot.load(slot.root)
    assert again.seed_commit != slot.seed_commit and again.seed_commit == git(["rev-parse", "HEAD"], again.workspace)
    assert again.seed_files == {**SEED_FILES, "pom.xml": pom}
    (again.workspace / "pom.xml").write_text("changed", encoding="utf-8")
    again.reset_workspace()
    assert (again.workspace / "pom.xml").read_bytes() == pom.encode("utf-8")


@pytest.mark.parametrize(
    ("files", "kind", "match"),
    [
        pytest.param({"README.md": "x"}, "reader", "would replace a prepared seed file", id="replaces-seed"),
        pytest.param({".git/hooks/x": "x"}, "reader", "not a reader control", id="into-git"),
        pytest.param({"pom.xml": "x"}, "transport", "not a reader control", id="not-a-reader"),
    ],
)
def test_add_dependency_refuses_a_bad_reader_and_changes_nothing(slot: Slot, tmp_path: Path, files: Any, kind: str, match: str) -> None:
    from tests.support.acp_suite_slot import git

    with pytest.raises(SlotError, match=match):
        ms.add_dependency(slot, **_dependency_inputs(tmp_path), reader=_reader(tmp_path, files, kind))
    assert git(["rev-parse", "HEAD"], slot.workspace) == slot.seed_commit and Slot.load(slot.root).features == ()


def test_add_shop_commits_more_code_than_a_pack_holds_onto_the_seed(slot: Slot) -> None:
    """Plan 12.22 v2 Task 11: with all of it in the pack there would be nothing left to list in one line."""
    from tests.support.acp_suite_slot import SEED_FILES, git

    shop = ms.shop_files()
    assert sum(len(text.encode("utf-8")) for text in shop.values()) > 2 * 32_768  # Haiku 5.5 counts a token per byte
    assert all(compile(text, path, "exec") for path, text in shop.items())
    assert ms.add_shop(slot)["seed_files"] == sorted(shop)
    again = Slot.load(slot.root)
    assert again.seed_commit != slot.seed_commit and again.seed_commit == git(["rev-parse", "HEAD"], again.workspace)
    assert again.seed_files == {**SEED_FILES, **shop}
    with pytest.raises(SlotError, match="already has files of its own"):
        ms.add_shop(again)


def test_add_index_writes_the_slot_s_own_index_from_a_local_artifact(slot: Slot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan 12.17 Task 7: the product's own setup, this slot's own container and port, no download, one keyring entry."""
    from optimus.acp import memory_setup
    from optimus_security.memory_index_config import memory_index_root

    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "model.bin").write_bytes(b"weights")
    shipped = memory_setup.shipped_defaults()
    expected = memory_setup.artifact_digest(artifact)
    monkeypatch.setattr(
        memory_setup, "shipped_defaults", lambda: {**shipped, "embedding": {**shipped["embedding"], "artifact_sha256": expected}}
    )
    keyring = _Keyring()
    report = ms.add_index(slot, keyring_backend=keyring, artifact=artifact)
    config = json.loads((memory_index_root(slot.config_root) / "memory-index.json").read_text(encoding="utf-8"))
    assert (config["container"], config["volume"], config["port"]) == ("acp-suite-index-slot3", "acp-suite-index-slot3-data", 18885)
    assert report["port"] == 18885 and len(keyring.entries) == 1
    assert Slot.load(slot.root).features == ("context_index",)
    with pytest.raises(SlotError, match="already has its context index"):
        ms.add_index(Slot.load(slot.root), keyring_backend=keyring, artifact=artifact)


def test_add_index_refuses_an_artifact_whose_digest_is_not_the_configured_one(slot: Slot, tmp_path: Path) -> None:
    from optimus.acp.memory_setup import MemorySetupError

    artifact = tmp_path / "artifact"
    artifact.mkdir()
    (artifact / "model.bin").write_bytes(b"not the model")
    with pytest.raises(MemorySetupError, match="digest"):
        ms.add_index(slot, keyring_backend=_Keyring(), artifact=artifact)
    assert Slot.load(slot.root).features == ()


@pytest.mark.skipif(sys.platform != "win32", reason="the Windows DACL the launch gate checks")
def test_the_slot_s_env_gateway_passes_the_launch_gate_s_own_permission_check(tmp_path: Path) -> None:
    """Plan 12.17 Task 7: slot 4's approval refused CONFIG_FILE_PERMISSIONS_TOO_OPEN, its .env.gateway having inherited
    C:\\worktrees's ACL. A file opened to Authenticated Users is refused by the gate, then accepted once restricted."""
    import subprocess

    from optimus.acp.launch_gate import LaunchGateError, validate_config_file_permissions

    env_file = tmp_path / ".env.gateway"
    env_file.write_text("OPTIMUS_GATEWAY_DEPENDENCY_ENABLED=true\n", encoding="utf-8")
    subprocess.run(["icacls", str(env_file), "/grant", "*S-1-5-11:(M)"], check=True, capture_output=True)
    with pytest.raises(LaunchGateError, match="CONFIG_FILE_PERMISSIONS_TOO_OPEN"):
        validate_config_file_permissions(env_file)
    ms._owner_only(env_file)
    validate_config_file_permissions(env_file)


def test_add_dependency_leaves_env_gateway_as_the_launch_gate_accepts_it(slot: Slot, tmp_path: Path) -> None:
    from optimus.acp.launch_gate import validate_config_file_permissions

    if sys.platform == "win32":  # a fresh file inherits the folder's ACL: make it readable to Users, as a shared folder may be
        import subprocess

        subprocess.run(["icacls", str(slot.config_root), "/grant", "*S-1-5-32-545:(OI)(CI)(RX)"], check=True, capture_output=True)
    ms.add_dependency(slot, **_dependency_inputs(tmp_path))
    validate_config_file_permissions(slot.config_root / ".env.gateway")
