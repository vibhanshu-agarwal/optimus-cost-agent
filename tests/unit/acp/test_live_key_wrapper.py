"""Bundle M: the live check's redirecting backend refuses every service name but the approvals one, on a fake.

The live test (tests/integration/acp/test_approval_key_windows_keyring.py) reaches the real Windows Credential Manager only
through RedirectedApprovals; this pins, without any real backend, that nothing else can pass through it.
"""

from __future__ import annotations

import pytest

from tests.integration.acp.test_approval_key_windows_keyring import APPROVALS, NAMESPACE, RedirectedApprovals
from tests.unit.acp.test_launch_approvals import FakeKeyring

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


# --- The live cases, run on a fake that models WinVaultKeyring's shared slot and compound targets ---------------------


class FakeWinVault:
    """keyring.backends.Windows.WinVaultKeyring's target rules, in memory: the newest entry of a service holds the
    shared slot `<service>`; writing another re-saves the previous occupant to `<key>@<service>`; delete removes both."""

    def __init__(self) -> None:
        self.targets: dict[str, tuple[str, str]] = {}  # target -> (key name, value)

    def get_password(self, service: str, key: str) -> str | None:
        found = self.targets.get(service)
        if found is None or found[0] != key:
            found = self.targets.get(f"{key}@{service}")
        return None if found is None else found[1]

    def set_password(self, service: str, key: str, value: str) -> None:
        occupant = self.targets.get(service)
        if occupant is not None:
            self.targets[f"{occupant[0]}@{service}"] = occupant
        self.targets[service] = (key, value)

    def delete_password(self, service: str, key: str) -> None:
        deleted = False
        for target in (service, f"{key}@{service}"):
            if self.targets.get(target, ("",))[0] == key:
                del self.targets[target]
                deleted = True
        if not deleted:
            raise KeyError("not found")

    def holder(self, target: str) -> str | None:
        found = self.targets.get(target)
        return None if found is None else found[0]


@pytest.fixture
def modelled():
    from tests.integration.acp import test_approval_key_windows_keyring as live

    backend = FakeWinVault()
    wrapper = RedirectedApprovals(backend, NAMESPACE + "f" * 16)
    yield live, wrapper, backend.holder
    assert live.cleanup(backend, wrapper, backend.holder) == []
    assert backend.targets == {}


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_the_canonical_key_case_places_the_key_where_it_claims(modelled, slot: str) -> None:
    live, wrapper, holder = modelled
    live.canonical_key_round_trip(wrapper, holder, slot)


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_the_repair_case_runs_in_both_targets(modelled, tmp_path, slot: str) -> None:
    live, wrapper, holder = modelled
    live.rotate_repairs(wrapper, holder, tmp_path, slot)


def test_the_empty_case_follows_the_rule(modelled, tmp_path) -> None:
    live, wrapper, _holder = modelled
    assert live.empty_entry(wrapper, tmp_path) == "reads back as str"


def test_the_race_case_starts_with_its_victim_in_the_shared_slot_and_ends_with_it_gone(modelled, tmp_path) -> None:
    live, wrapper, holder = modelled
    live.rotation_races_a_revoke(wrapper, holder, tmp_path)
