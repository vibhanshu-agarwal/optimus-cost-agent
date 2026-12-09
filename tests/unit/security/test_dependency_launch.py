"""Plan 12.17 Task 2, control L1 (host side): the launch gate binds the dependency policy and both launchers sign it."""

from __future__ import annotations

import sys

import pytest

from optimus.acp import launch_policy
from optimus_security import dependency_attestation as da
from optimus_security import dependency_policy as dp
from optimus_security import gateway_identity as gi

KEY = b"k" * 32
POLICY = {
    dp.ENABLED: "true",
    dp.ALLOWED_HOSTS: "repo1.maven.org,api.osv.dev",
    dp.PUBLIC_GROUPS: "org.springframework.boot",
    dp.PRIVATE_GROUPS: "none",
    dp.ALLOW_DIRECT_COORDINATE: "false",
    dp.MAX_CALLS_PER_RUN: "64",
    dp.MAX_SENDS_PER_RUN: "160",
}


def test_the_names_reach_only_the_gateway_and_stay_out_of_the_legacy_tool_policy() -> None:
    for name in dp.POLICY_NAMES:
        policy = launch_policy.LAUNCH_VARIABLE_POLICIES[name]
        assert policy.tier is launch_policy.LaunchVariableTier.SECURITY and policy.approval == "exact_literal"
        assert policy.propagation == frozenset({launch_policy.PropagationTarget.GATEWAY_CHILD})
    assert not set(dp.POLICY_NAMES) & set(gi.TOOL_POLICY_NAMES)  # the v1 identity's fingerprint is unchanged
    assert launch_policy.project_gateway_tool_child_env({**POLICY, dp.PUBLIC_GROUPS: " org.springframework.boot "}) == POLICY


def test_the_launchers_sign_the_keyed_fingerprint_only_when_the_policy_is_on() -> None:
    assert da.manifest_literal({}, KEY) is None
    assert da.manifest_literal({**POLICY, dp.ENABLED: "false"}, KEY) is None
    signed = da.manifest_literal(POLICY, KEY)
    assert signed == da.policy_fingerprint(dp.parse_policy(POLICY).projection(), KEY)  # type: ignore[union-attr]
    assert signed != da.manifest_literal({**POLICY, dp.MAX_CALLS_PER_RUN: "65"}, KEY)
    assert signed != da.manifest_literal(POLICY, b"o" * 32)


@pytest.mark.usefixtures("isolated_windows_known_folders")
def test_the_launch_gate_binds_the_projection_and_turns_a_malformed_policy_off_visibly(tmp_path, tmp_path_factory) -> None:
    from optimus.acp.launch_approvals import KeyringApprovalStore
    from optimus.acp.launch_gate import resolve_launch_candidate
    from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
    from optimus.acp.operator_paths import resolve_authorized_operator_paths
    from optimus.acp.trusted_paths import resolve_workspace_security_state
    from tests.unit.acp.conftest import FakeKeyring
    from tests.unit.acp.test_test_composition import _ENV

    config_root = str(tmp_path_factory.mktemp("config-root"))
    store = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path / ".optimus-runtime")

    def candidate(extra: dict[str, str]):
        snapshot = LaunchEnvironmentSnapshot.capture({**_ENV, "OPTIMUS_CONFIG_ROOT": config_root, **extra})
        paths = resolve_authorized_operator_paths(workspace_root=tmp_path, snapshot_values=snapshot.values, platform_name=sys.platform)
        return resolve_launch_candidate(
            snapshot=snapshot,
            workspace_state=resolve_workspace_security_state(tmp_path),
            operator_paths=paths,
            hmac_key=store.hmac_key,
            test_profile=None,
            stage_c=False,
        )

    without = candidate({})
    bound = candidate(POLICY)
    changed = candidate({**POLICY, dp.MAX_SENDS_PER_RUN: "161"})
    off = candidate({**POLICY, dp.ENABLED: "false"})

    assert dp.SECURITY_LITERAL_NAME not in without.security_literals
    assert dp.SECURITY_LITERAL_NAME not in off.security_literals
    assert bound.security_literals[dp.SECURITY_LITERAL_NAME] == dp.parse_policy(POLICY).projection()  # type: ignore[union-attr]
    assert len({without.security_snapshot_digest, bound.security_snapshot_digest, changed.security_snapshot_digest}) == 3
    assert {k: bound.gateway_tool_environ[k] for k in dp.POLICY_NAMES} == POLICY  # the Gateway gets what was approved
    [row] = [row for row in bound.display_rows if row.name == dp.SECURITY_LITERAL_NAME]
    assert row.decision == "requires exact approval"

    malformed = candidate({**POLICY, dp.MAX_CALLS_PER_RUN: "321"})  # the plan: malformed means off, and the launch goes on
    assert dp.SECURITY_LITERAL_NAME not in malformed.security_literals
    [row] = [row for row in malformed.display_rows if row.name == dp.SECURITY_LITERAL_NAME]
    assert row.display_value.startswith("off (malformed") and row.decision == "off: the dependency policy is malformed"
    assert "321" not in row.display_value + row.decision  # the reason names the setting, never its value


def test_the_policy_group_grammar_is_the_coordinate_grammar() -> None:
    """optimus_security stays stdlib-only, so it carries a copy of Task 1's group grammar; the copy must not drift."""
    from context_engine import maven_model

    assert dp._GROUP.pattern == maven_model._GROUP.pattern
    assert dp.MAX_GROUP_BYTES == maven_model.MAX_GROUP_BYTES
