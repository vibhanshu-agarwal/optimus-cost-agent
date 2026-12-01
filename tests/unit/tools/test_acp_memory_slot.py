"""Plan 12.16 Task 5: a memory slot for the ACP scenario suite, written with a stand-in keyring (no OS keyring, no Docker)."""

from __future__ import annotations

import json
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

    monkeypatch.setattr(operator_paths, "resolve_trusted_operator_roots",
                        lambda **_kwargs: SimpleNamespace(approval_runtime_root=tmp_path / "locks"))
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
    written = [Path(report["memory_store"]), memory_store_root(slot.config_root) / "users.acl", Path(report["accounting"]), slot.root / "slot.json"]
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
        code = 1 if args[0] == "inspect" else 0
        return SimpleNamespace(returncode=code, stdout="", stderr="")

    monkeypatch.setattr(ms, "_docker", docker)
    ms.ledger_up(memory, keyring_backend=keyring)
    run = next((args, env) for args, env in calls if args[0] == "run")
    password = keyring.get_password(LEDGER_SERVICE, load(accounting_root(memory.config_root)).credential_name)  # type: ignore[union-attr]
    assert password not in " ".join(run[0]) and "POSTGRES_PASSWORD" in run[0] and run[1]["POSTGRES_PASSWORD"] == password
    assert "127.0.0.1:18884:5432" in run[0]
