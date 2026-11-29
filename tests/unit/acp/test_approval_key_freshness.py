"""#713: no locked operation of a keyring-sourced store verifies or signs with a key other than the one read under that lock.

Fake keyring only. An ordinary store adopts the key it rereads, so records signed by the old key fail verification; an
existing-only (scoped) store refuses a changed key. A failed reread fails closed and never falls back to the cached key.
Stores given an explicit key are exempt. Client-MCP trust lookups follow the same rule under the approvals lock.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest

from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore
from optimus.mcp.client_trust import ClientMcpDurableRecord, ClientMcpDurableStore, ClientMcpTrustError
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY, _SERVICE, _record

_ENTRY = "hmac_integrity_key"


def _rotate_elsewhere(keyring: FakeKeyring, tmp_path: Path) -> bytes:
    """What another process's optimus-trust rotate-key does."""
    return KeyringApprovalStore.rotate_key_entry(keyring_backend=keyring, runtime_root=tmp_path).hmac_key


def test_a_store_built_before_a_rotation_no_longer_verifies_old_records(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    from optimus.acp.launch_approvals import build_approval_record
    from tests.unit.acp.test_launch_approvals_multipart import _identity

    record = build_approval_record(
        mode="durable",
        workspace_identity=_identity("a" * 64),
        security_literals={},
        secret_fingerprints={},
        monotonic_grants={},
        model_observation=None,
        hmac_key=store.hmac_key,
    )
    store.write_durable(record)
    assert store.read_durable("a" * 64) is not None

    new_key = _rotate_elsewhere(keyring, tmp_path)

    with pytest.raises(ApprovalError) as stale:
        store.read_durable("a" * 64)
    assert stale.value.code == "INTEGRITY_FAILURE"
    assert store.hmac_key == new_key  # adopted under the lock; the old key is gone from this process


def test_the_same_process_rotating_keeps_working_with_its_new_key(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    store.rotate_hmac_key()  # does not trip its own check
    assert store.read_durable("a" * 64) is None
    assert base64.urlsafe_b64decode(keyring.get_password(_SERVICE, _ENTRY)) == store.hmac_key


def test_an_existing_only_store_refuses_a_rotated_key(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    scoped = KeyringApprovalStore.open_existing(keyring_backend=keyring, runtime_root=tmp_path)
    _rotate_elsewhere(keyring, tmp_path)
    for operation in (
        lambda: scoped.read_durable("a" * 64),
        lambda: scoped.require_empty_durable("a" * 64, "b" * 64),
        lambda: scoped.lookup_durable(
            current_identity=__import__("tests.unit.acp.test_launch_approvals_multipart", fromlist=["_identity"])._identity("a" * 64)
        ),
    ):
        with pytest.raises(ApprovalError) as refused:
            operation()
        assert refused.value.code == "HMAC_KEY_CHANGED"


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        ("read-error", "APPROVAL_STORE_READ_FAILED"),
        ("deleted", "HMAC_KEY_MISSING"),
        ("malformed", "HMAC_KEY_INVALID"),
    ],
)
def test_a_failed_reread_fails_closed_and_never_uses_the_cached_key(tmp_path: Path, damage: str, code: str) -> None:
    class _Ring(FakeKeyring):
        broken = False

        def get_password(self, service: str, key: str) -> str | None:
            if self.broken and key == _ENTRY:
                raise RuntimeError("backend unavailable")
            return super().get_password(service, key)

    keyring = _Ring()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    if damage == "read-error":
        keyring.broken = True
    elif damage == "deleted":
        keyring.delete_password(_SERVICE, _ENTRY)
    else:
        keyring.set_password(_SERVICE, _ENTRY, "!!!not-base64")
    with pytest.raises(ApprovalError) as refused:
        store.read_durable("a" * 64)
    assert refused.value.code == code
    assert keyring._store.get((_SERVICE, _ENTRY)) != base64.urlsafe_b64encode(store.hmac_key).decode("ascii") or damage == "read-error"


def test_a_store_given_an_explicit_key_is_exempt(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    store.write_durable(_record())
    _rotate_elsewhere(keyring, tmp_path)
    assert store.read_durable("a" * 64) is not None
    assert store.hmac_key == _HMAC_KEY


def test_a_scoped_receipt_is_authenticated_under_the_lock_with_the_fresh_key(tmp_path: Path) -> None:
    from optimus.acp.launch_approvals import DurableWriteIntent

    keyring = FakeKeyring()
    KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    scoped = KeyringApprovalStore.open_existing(keyring_backend=keyring, runtime_root=tmp_path)
    intent = DurableWriteIntent("a" * 64, "b" * 64, "appr_" + "c" * 24, "d" * 64, None, (), "")
    from dataclasses import replace

    intent = replace(intent, signature=scoped._intent_signature(intent))
    scoped.verify_intent(intent)
    _rotate_elsewhere(keyring, tmp_path)
    with pytest.raises(ApprovalError) as refused:
        scoped.verify_intent(intent)
    assert refused.value.code == "HMAC_KEY_CHANGED"


# --- Client-MCP trust: the one long-lived reader ---------------------------------------------------------------------


def _client_record(hmac_key: bytes) -> ClientMcpDurableRecord:
    from optimus.mcp.client_trust import compute_identity_fingerprint
    from tests.unit.mcp.test_client_trust import _identity

    identity = _identity()
    return ClientMcpDurableRecord.build(
        workspace_digest="a" * 64,
        identity=identity,
        effect_ceiling="non_mutating",
        hmac_key=hmac_key,
        identity_fingerprint=compute_identity_fingerprint(identity, hmac_key=hmac_key),
    )


def test_client_mcp_trust_approved_before_a_rotation_is_refused_in_a_running_agent(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    approvals = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    trust = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=approvals.hmac_key, locked_key=approvals.locked_key)
    record = _client_record(approvals.hmac_key)
    trust.write(record)
    assert trust.read(record.workspace_digest, record.server_name, record.identity_fingerprint) == record

    _rotate_elsewhere(keyring, tmp_path)

    with pytest.raises(ClientMcpTrustError) as refused:
        trust.read(record.workspace_digest, record.server_name, record.identity_fingerprint)
    assert refused.value.code == "INTEGRITY_FAILURE"


def test_a_client_mcp_lookup_whose_key_cannot_be_reread_is_a_typed_trust_refusal(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    approvals = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    trust = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=approvals.hmac_key, locked_key=approvals.locked_key)
    keyring.set_password(_SERVICE, _ENTRY, "!!!not-base64")
    with pytest.raises(ClientMcpTrustError) as refused:
        trust.read("a" * 64, "server", "f" * 64)
    assert refused.value.code == "HMAC_KEY_INVALID"


def test_rotate_key_states_its_real_effect_on_running_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys
    from types import SimpleNamespace

    from optimus.acp import launch_approval_cli as cli

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring())
    monkeypatch.setattr(cli, "_resolve_trusted_roots", lambda: SimpleNamespace(approval_runtime_root=tmp_path))
    monkeypatch.setattr(cli, "_require_tty", lambda: None)
    assert cli.main(["--workspace-root", str(tmp_path), "rotate-key"]) == 0
    out = capsys.readouterr().out
    assert "approve again" in out and "Restart running Optimus agents and Gateways" in out
    assert "All existing approvals are invalidated" not in out
