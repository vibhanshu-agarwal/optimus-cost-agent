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
    assert "Gateway manifests a running agent signs" in out and "Gateway memory cursors" in out
    assert "All existing approvals are invalidated" not in out


# --- Codex code round 1, item 1: rotated between signature and publication -> HMAC_KEY_CHANGED, nothing written ----


def _signed_now(store: KeyringApprovalStore, mode: str = "durable"):
    from optimus.acp.launch_approvals import build_approval_record
    from tests.unit.acp.test_launch_approvals_multipart import _identity

    return build_approval_record(
        mode=mode,
        workspace_identity=_identity("a" * 64),
        security_literals={},
        secret_fingerprints={},
        monotonic_grants={},
        model_observation=None,
        hmac_key=store.hmac_key,
    )


def _approval_entries(keyring: FakeKeyring) -> set[str]:
    return {key for (service, key) in keyring._store if service == _SERVICE and key != _ENTRY}


@pytest.mark.parametrize("operation", ["durable", "one-shot", "grant"])
def test_a_record_signed_before_a_rotation_is_never_published(tmp_path: Path, operation: str) -> None:
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone

    from optimus.acp.launch_approvals import DiagnosticGrant, compute_grant_hmac

    keyring = FakeKeyring()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    record = _signed_now(store, "one-shot" if operation == "one-shot" else "durable")
    grant = DiagnosticGrant(
        grant_id="grant_" + "a" * 24,
        workspace_digest="a" * 64,
        approval_id=record.approval_id,
        launch_session_id="sess_" + "b" * 24,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        record_hmac="",
    )
    grant = replace(grant, record_hmac=compute_grant_hmac(grant, hmac_key=store.hmac_key))

    _rotate_elsewhere(keyring, tmp_path)  # lands after signing, before publication

    publish = {
        "durable": lambda: store.write_durable(record),
        "one-shot": lambda: store.write_one_shot(record, b"n" * 32),
        "grant": lambda: store.write_diagnostic_grant(grant),
    }[operation]
    with pytest.raises(ApprovalError) as refused:
        publish()
    assert refused.value.code == "HMAC_KEY_CHANGED" and "run it again" in refused.value.detail
    assert _approval_entries(keyring) == set()


def test_a_scoped_publication_signed_before_a_rotation_is_never_published(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    scoped = KeyringApprovalStore.open_existing(keyring_backend=keyring, runtime_root=tmp_path)
    record = _signed_now(scoped)
    _rotate_elsewhere(keyring, tmp_path)
    persisted: list[object] = []
    with pytest.raises(ApprovalError) as refused:
        scoped.publish_durable_if_absent(record, "b" * 64, persisted.append)
    assert refused.value.code == "HMAC_KEY_CHANGED"
    assert persisted == [] and _approval_entries(keyring) == set()


def test_a_record_signed_with_the_current_key_is_still_published(tmp_path: Path) -> None:
    keyring = FakeKeyring()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    store.write_durable(_signed_now(store))
    assert store.read_durable("a" * 64) is not None


# --- Codex code round 1, item 2: a confirmation read that raises is an unconfirmed write ---------------------------


def test_a_rotation_whose_confirmation_read_fails_is_unconfirmed_not_a_read_failure(tmp_path: Path) -> None:
    class _BlindAfterWrite(FakeKeyring):
        written = False

        def set_password(self, service: str, key: str, value: str) -> None:
            super().set_password(service, key, value)
            self.written = self.written or key == _ENTRY

        def get_password(self, service: str, key: str) -> str | None:
            if self.written and key == _ENTRY:
                raise RuntimeError("backend unavailable")
            return super().get_password(service, key)

    keyring = _BlindAfterWrite()
    keyring._store[(_SERVICE, _ENTRY)] = base64.urlsafe_b64encode(bytes(32)).decode("ascii")
    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore.rotate_key_entry(keyring_backend=keyring, runtime_root=tmp_path)
    assert refused.value.code == "APPROVAL_STORE_WRITE_FAILED" and "not confirmed" in refused.value.detail


# --- Codex code round 1, item 5: session/new waits off the loop and refuses typed when the lock stays held ----------


@pytest.mark.asyncio
async def test_session_new_lookup_waits_off_the_loop_and_refuses_typed(tmp_path: Path) -> None:
    import asyncio

    from optimus.mcp.client_config import ClientMcpConfigNormalizer
    from optimus.mcp.client_disposition import ClientMcpDisposition
    from optimus.mcp.client_trust import ClientMcpLeaseAuthority

    keyring = FakeKeyring()
    approvals = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    trust = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=approvals.hmac_key, locked_key=approvals.locked_key)
    disposition = ClientMcpDisposition(
        normalizer=ClientMcpConfigNormalizer(),
        lease_authority=ClientMcpLeaseAuthority(store=trust),
        hmac_key=approvals.hmac_key,
        controlled_path=str(tmp_path / "bin"),
        workspace_digest="d" * 64,
    )
    entry = {"type": "http", "name": "tools", "url": "https://mcp.example.com/v1", "headers": []}

    async def allow(_params: dict) -> str:
        return "allow"

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.05)
            ticks += 1

    holder = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    task = asyncio.create_task(ticker())
    try:
        with holder._service_lock(), pytest.raises(ClientMcpTrustError) as refused:
            await asyncio.wait_for(disposition.disposition_for_new_session("s1", tmp_path, [entry], allow), timeout=20)
    finally:
        task.cancel()
    assert refused.value.code == "LOCK_CONTENTION"  # typed: not a hang, not a silent "no trusted servers"
    assert ticks >= 10  # the loop kept running through the lock wait


def _contended_disposition(tmp_path: Path):
    from optimus.mcp.client_config import ClientMcpConfigNormalizer
    from optimus.mcp.client_disposition import ClientMcpDisposition
    from optimus.mcp.client_trust import ClientMcpLeaseAuthority

    keyring = FakeKeyring()
    approvals = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    trust = ClientMcpDurableStore(keyring_backend=keyring, hmac_key=approvals.hmac_key, locked_key=approvals.locked_key)
    disposition = ClientMcpDisposition(
        normalizer=ClientMcpConfigNormalizer(),
        lease_authority=ClientMcpLeaseAuthority(store=trust),
        hmac_key=approvals.hmac_key,
        controlled_path=str(tmp_path / "bin"),
        workspace_digest="d" * 64,
    )
    holder = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    entry = {"type": "http", "name": "tools", "url": "https://mcp.example.com/v1", "headers": []}
    return disposition, holder, entry, keyring


async def _allow(_params: dict) -> str:
    return "allow"


@pytest.mark.asyncio
async def test_cancelling_session_new_during_a_contended_lookup_cancels_at_once(tmp_path: Path) -> None:
    """Codex code round 2, item 1: the caller's cancel wins, and the abandoned lookup only reads and releases its lock."""
    import asyncio
    import time

    disposition, holder, entry, keyring = _contended_disposition(tmp_path)
    before = dict(keyring._store)
    with holder._service_lock():
        task = asyncio.create_task(disposition.disposition_for_new_session("s1", tmp_path, [entry], _allow))
        await asyncio.sleep(0.3)  # the lookup is now waiting on the approvals lock in its thread
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < 1.0  # not held for the lock wait
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:  # the abandoned lookup ends (contention or a read) and releases the lock
        try:
            with holder._service_lock(wait=False):
                break
        except ApprovalError:
            await asyncio.sleep(0.05)
    else:
        pytest.fail("the abandoned lookup kept the approvals lock")
    assert keyring._store == before  # it only read


@pytest.mark.asyncio
async def test_a_contended_lookup_stays_out_of_the_timed_cleanup_lane(tmp_path: Path) -> None:
    """Codex code round 2, item 2: another session's close (run_blocking) is not delayed by a lookup waiting on the lock."""
    import asyncio
    import time

    disposition, holder, entry, _keyring = _contended_disposition(tmp_path)
    with holder._service_lock():
        task = asyncio.create_task(disposition.disposition_for_new_session("s1", tmp_path, [entry], _allow))
        await asyncio.sleep(0.3)
        started = time.monotonic()
        await disposition.run_blocking(lambda: None)  # what a close does
        assert time.monotonic() - started < 0.5
        with pytest.raises(ClientMcpTrustError):
            await task
