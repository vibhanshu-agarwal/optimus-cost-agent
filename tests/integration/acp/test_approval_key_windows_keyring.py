"""#712, #713: the approvals signing key on the real Windows Credential Manager (Bundle M live check).

Runs only on Windows with `-m requires_os_keyring_write`, which no default run or CI job selects. Every call goes through
`RedirectedApprovals`: it accepts only the approvals service NAME and sends it to a random throwaway service
(`optimus-bundle-m-test-<hex>`); any other service name is refused before the backend is touched (pinned on a fake by
tests/unit/acp/test_live_key_wrapper.py). So neither `optimus-cost-agent-approvals` nor any other credential is read or
written. Every created entry is deleted, and absence is confirmed at both WinVault targets: the shared slot
`<service>` and the compound target `<key>@<service>`. Assertions print codes, types and lengths only.
"""

from __future__ import annotations

import base64
import secrets
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore
from optimus_security.launch_manifest import decode_approval_key, read_manifest_hmac_key
from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY, _record

pytestmark = [
    pytest.mark.requires_os_keyring_write,
    pytest.mark.skipif(sys.platform != "win32", reason="the Windows Credential Manager is the backend under test"),
]

APPROVALS = "optimus-cost-agent-approvals"
ENTRY = "hmac_integrity_key"
NAMESPACE = "optimus-bundle-m-test-"


class RedirectedApprovals:
    """A keyring backend that maps the approvals service name to a throwaway service and refuses every other name."""

    def __init__(self, backend: object, service: str) -> None:
        assert service.startswith(NAMESPACE) and service != APPROVALS
        self._backend, self.service, self.touched = backend, service, set()

    def _map(self, svc: str) -> str:
        if svc != APPROVALS:
            raise PermissionError("only the approvals service name is accepted, and it is redirected")
        return self.service

    def get_password(self, svc: str, key: str) -> str | None:
        return self._backend.get_password(self._map(svc), key)  # type: ignore[attr-defined]

    def set_password(self, svc: str, key: str, value: str) -> None:
        target = self._map(svc)
        self.touched.add(key)
        self._backend.set_password(target, key, value)  # type: ignore[attr-defined]

    def delete_password(self, svc: str, key: str) -> None:
        self._backend.delete_password(self._map(svc), key)  # type: ignore[attr-defined]


def _targets_absent(service: str, keys: set[str]) -> bool:
    """Both WinVault targets, read by name only (CredRead of the target; the blob is never returned to the test)."""
    import win32cred  # type: ignore[import-not-found]  # pywin32, a dependency of keyring's Windows backend

    for target in (service, *(f"{key}@{service}" for key in keys)):
        try:
            win32cred.CredRead(Type=win32cred.CRED_TYPE_GENERIC, TargetName=target)
        except Exception as exc:  # noqa: BLE001 - ERROR_NOT_FOUND is the expected outcome
            if getattr(exc, "winerror", None) != 1168:
                raise
            continue
        return False
    return True


@pytest.fixture
def redirect() -> Iterator[RedirectedApprovals]:
    from keyring.backends.Windows import WinVaultKeyring

    backend = WinVaultKeyring()
    wrapper = RedirectedApprovals(backend, f"{NAMESPACE}{secrets.token_hex(8)}")
    try:
        yield wrapper
    finally:
        for key in wrapper.touched | {ENTRY}:
            for _ in range(2):  # a key may sit at both the compound target and the shared slot
                try:
                    backend.delete_password(wrapper.service, key)
                except Exception:  # noqa: BLE001, S110 - already absent; confirmed below
                    pass
        assert _targets_absent(wrapper.service, wrapper.touched | {ENTRY}), "test entries left behind"


def _canonical() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_a_canonical_key_reads_back_identical_and_passes_the_rule(redirect: RedirectedApprovals, slot: str) -> None:
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")  # takes the shared slot, so the key gets the compound target
    encoded = _canonical()
    redirect.set_password(APPROVALS, ENTRY, encoded)
    stored = redirect.get_password(APPROVALS, ENTRY)
    assert stored == encoded, f"read back {type(stored).__name__} of length {len(stored or '')}"
    assert decode_approval_key(stored) is not None
    assert read_manifest_hmac_key(redirect) == decode_approval_key(stored)


def test_what_an_empty_entry_becomes(redirect: RedirectedApprovals, tmp_path: Path) -> None:
    """Records the backend's answer (an empty string, None, or a refused write); the store then follows the rule."""
    try:
        redirect.set_password(APPROVALS, ENTRY, "")
    except Exception as exc:  # noqa: BLE001 - a refusal is one of the recorded outcomes
        pytest.skip(f"the backend refuses an empty value: {type(exc).__name__}")
    stored = redirect.get_password(APPROVALS, ENTRY)
    print(f"an empty entry reads back as {type(stored).__name__} of length {len(stored or '')}")
    assert stored in ("", None)
    store = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)  # absent or empty: a key is created
    assert decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == store.hmac_key


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_rotate_key_repairs_a_malformed_entry(redirect: RedirectedApprovals, tmp_path: Path, slot: str) -> None:
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")
    redirect.set_password(APPROVALS, ENTRY, "!!!not-base64")
    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)
    assert refused.value.code == "HMAC_KEY_INVALID"
    repaired = KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    assert decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == repaired.hmac_key  # logical replacement


def test_a_rotation_contending_with_a_revoke_resurrects_nothing(redirect: RedirectedApprovals, tmp_path: Path) -> None:
    """ADR-030's slot re-save: a rotation and a revoke race through the same service lock; the revoked entry stays gone."""
    KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    writer = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    writer.write_durable(_record(digest="1" * 64))
    writer.write_durable(_record(3000, digest="2" * 64))  # three parts and a manifest
    start, failures = threading.Barrier(2), []

    def revoke() -> None:
        start.wait()
        try:
            writer.revoke_workspace("1" * 64, legacy_digest="0" * 64)
        except ApprovalError as exc:
            failures.append(exc.code)

    def rotate() -> None:
        start.wait()
        try:
            KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
        except ApprovalError as exc:
            failures.append(exc.code)

    threads = [threading.Thread(target=revoke), threading.Thread(target=rotate)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert failures == []
    assert redirect.get_password(APPROVALS, f"durable:{'1' * 64}") is None
    assert redirect.get_password(APPROVALS, f"durable:{'2' * 64}") is not None  # untouched
    assert decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) is not None
