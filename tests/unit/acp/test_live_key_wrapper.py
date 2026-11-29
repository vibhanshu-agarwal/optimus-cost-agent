"""Bundle M: the live check's redirecting backend and its cases, proven on a fake before any live run.

The live test (tests/integration/acp/test_approval_key_windows_keyring.py) reaches the real Windows Credential Manager only
through RedirectedApprovals. Here, without any real backend: the wrapper refuses every other service name, and every live
case runs on the pinned keyring's own WinVaultKeyring with only its three native credential calls held in memory, so the
shared-slot and compound-target rules are the real ones by construction.
"""

from __future__ import annotations

import re
from importlib.metadata import version
from pathlib import Path

import pytest
from keyring.backends.Windows import DecodingCredential, WinVaultKeyring

from tests.integration.acp import test_approval_key_windows_keyring as live
from tests.integration.acp.test_approval_key_windows_keyring import APPROVALS, NAMESPACE, RedirectedApprovals
from tests.unit.acp.test_launch_approvals import FakeKeyring

_REPO = Path(__file__).resolve().parents[3]
_OTHERS = ["", "optimus-cost-agent-client-mcp", "optimus-cost-agent-approvals ", "OPTIMUS-COST-AGENT-APPROVALS", "git:https://github.com"]


@pytest.mark.parametrize("service", _OTHERS)
def test_every_other_service_name_is_refused_before_the_backend_is_touched(service: str) -> None:
    backend = FakeKeyring()
    wrapper = RedirectedApprovals(backend, NAMESPACE + "0" * 16)
    for call in (
        lambda: wrapper.get_password(service, "k"),
        lambda: wrapper.set_password(service, "k", "v"),
        lambda: wrapper.delete_password(service, "k"),
    ):
        with pytest.raises(PermissionError):
            call()
    assert backend._store == {} and wrapper.touched == set()


def test_the_approvals_name_is_sent_only_to_the_throwaway_service() -> None:
    backend = FakeKeyring()
    wrapper = RedirectedApprovals(backend, NAMESPACE + "0" * 16)
    wrapper.set_password(APPROVALS, "k", "v")
    assert wrapper.get_password(APPROVALS, "k") == "v"
    assert set(backend._store) == {(NAMESPACE + "0" * 16, "k")}
    wrapper.delete_password(APPROVALS, "k")
    assert backend._store == {}


@pytest.mark.parametrize("service", [APPROVALS, "optimus-p433-test-0", "anything"])
def test_the_wrapper_cannot_be_pointed_at_a_real_service(service: str) -> None:
    with pytest.raises(AssertionError):
        RedirectedApprovals(FakeKeyring(), service)


# --- The live cases, on the pinned WinVaultKeyring with in-memory native storage -------------------------------------


class InMemoryWinVault(WinVaultKeyring):
    """WinVaultKeyring 25.7.0's own get/set/delete logic; only CredRead, CredWrite and CredDelete are in memory. Like the
    wrapper, it refuses any target outside the throwaway namespace."""

    def __init__(self, service: str) -> None:
        self._service = service
        self.targets: dict[str, tuple[str, bytes]] = {}  # target -> (UserName, UTF-16 blob)

    def _own(self, target: str) -> str:
        if not (target == self._service or target.endswith("@" + self._service)):
            raise PermissionError("only the throwaway namespace's targets are accepted")
        return target

    def _read_credential(self, target):  # type: ignore[no-untyped-def]
        found = self.targets.get(self._own(target))
        return None if found is None else DecodingCredential(UserName=found[0], CredentialBlob=found[1])

    def _set_password(self, target, username, password):  # type: ignore[no-untyped-def]
        self.targets[self._own(target)] = (username, password.encode("utf-16-le"))

    def _delete_password(self, target):  # type: ignore[no-untyped-def]
        del self.targets[self._own(target)]

    def holder(self, target: str) -> str | None:
        found = self.targets.get(target)
        return None if found is None else found[0]


def test_the_in_memory_backend_is_the_keyring_version_the_lock_file_pins() -> None:
    lock = (_REPO / "uv.lock").read_text(encoding="utf-8")
    pinned = re.search(r'\nname = "keyring"\nversion = "([^"]+)"', lock)
    assert pinned is not None and version("keyring") == pinned.group(1) == "25.7.0"


def test_the_in_memory_backend_refuses_targets_outside_the_namespace() -> None:
    backend = InMemoryWinVault(NAMESPACE + "f" * 16)
    for target in (APPROVALS, "k@" + APPROVALS, NAMESPACE + "other"):
        with pytest.raises(PermissionError):
            backend.set_password(target, "k", "v")
    assert backend.targets == {}


@pytest.fixture
def modelled():
    service = NAMESPACE + "f" * 16
    backend = InMemoryWinVault(service)
    wrapper = RedirectedApprovals(backend, service)
    yield wrapper, backend.holder
    assert live.cleanup(backend, wrapper, backend.holder) == []
    assert backend.targets == {}


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_the_canonical_key_case_places_the_key_where_it_claims(modelled, slot: str) -> None:
    live.canonical_key_round_trip(*modelled, slot)


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_the_repair_case_runs_in_both_targets(modelled, tmp_path, slot: str) -> None:
    live.rotate_repairs(*modelled, tmp_path, slot)


def test_the_empty_case_follows_the_rule(modelled, tmp_path) -> None:
    assert live.empty_entry(modelled[0], tmp_path) == "reads back as str"


def test_the_race_case_holds_the_rotation_and_the_revoke_waits(modelled, tmp_path) -> None:
    live.rotation_races_a_revoke(*modelled, tmp_path)


def test_the_live_module_has_no_assert_statements() -> None:
    """Value-free by construction: every live check is `require` with a fixed message, so pytest's assertion rewriting
    never renders an operand (a stored value) from that module."""
    source = (_REPO / "tests" / "integration" / "acp" / "test_approval_key_windows_keyring.py").read_text(encoding="utf-8")
    assert re.findall(r"^\s*assert\b", source, re.MULTILINE) == []
