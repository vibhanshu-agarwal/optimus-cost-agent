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
