"""#713 part b: optimus-trust mcp review publishes client-MCP trust under the approvals service lock, with the key read there.

Fake keyring only. Without the lock, a client-MCP trust write was the one unserialized writer of a service keyed by the
approvals root, the race ADR-030's lock exists to prevent; and it signed with whatever key the command read at start.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from optimus.acp.launch_approvals import KeyringApprovalStore
from optimus.mcp.client_trust import (
    ClientMcpDurableRecord,
    ClientMcpDurableStore,
    ClientMcpTrustError,
    compute_identity_fingerprint,
)
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.mcp.test_client_trust import _identity


def _stores(tmp_path: Path) -> tuple[FakeKeyring, KeyringApprovalStore, ClientMcpDurableStore]:
    keyring = FakeKeyring()
    approvals = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    trust = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=approvals.hmac_key, locked_key=approvals.locked_key)
    return keyring, approvals, trust


def _record(hmac_key: bytes) -> ClientMcpDurableRecord:
    identity = _identity()
    return ClientMcpDurableRecord.build(
        workspace_digest="a" * 64,
        identity=identity,
        effect_ceiling="non_mutating",
        hmac_key=hmac_key,
        identity_fingerprint=compute_identity_fingerprint(identity, hmac_key=hmac_key),
    )


def test_a_trust_write_waits_for_the_approvals_lock_and_refuses_typed_when_it_stays_held(tmp_path: Path) -> None:
    keyring, approvals, trust = _stores(tmp_path)
    record = _record(approvals.hmac_key)
    holder = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    with holder._service_lock(), pytest.raises(ClientMcpTrustError) as refused:
        trust.write(record)
    assert refused.value.code == "LOCK_CONTENTION"
    assert not [key for (_service, key) in keyring._store if key.startswith("client-mcp:")]  # nothing was written
    trust.write(record)
    assert trust.read(record.workspace_digest, record.server_name, record.identity_fingerprint) == record


def test_a_trust_write_signed_before_a_rotation_is_refused(tmp_path: Path) -> None:
    keyring, approvals, trust = _stores(tmp_path)
    record = _record(approvals.hmac_key)
    KeyringApprovalStore.rotate_key_entry(keyring_backend=keyring, runtime_root=tmp_path)
    with pytest.raises(ClientMcpTrustError) as refused:
        trust.write(record)
    assert refused.value.code == "INTEGRITY_FAILURE"
    assert not [key for (_service, key) in keyring._store if key.startswith("client-mcp:")]


def test_mcp_review_builds_its_trust_store_on_the_approvals_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus.acp import launch_approval_cli as cli

    built: list[dict] = []

    class _Recording(ClientMcpDurableStore):
        def __init__(self, **kwargs) -> None:
            built.append(kwargs)
            super().__init__(**kwargs)

    monkeypatch.setattr(cli, "ClientMcpDurableStore", _Recording)
    approvals = KeyringApprovalStore(keyring_backend=FakeKeyring(), runtime_root=tmp_path)
    monkeypatch.setattr(cli, "_resolve_store", lambda *_a, **_k: (approvals, tmp_path))
    monkeypatch.setattr(cli, "_require_tty", lambda: None)
    cli.main(["--workspace-root", str(tmp_path), "mcp", "review", "--no-ipc"])  # refused later for missing fields
    assert built and built[0]["locked_key"] == approvals.locked_key
