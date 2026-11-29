"""#712, #713: the approvals signing key on the real Windows Credential Manager (Bundle M live check).

Runs only on Windows with `-m requires_os_keyring_write`, which no default run or CI job selects. Every call goes through
`RedirectedApprovals`: it accepts only the approvals service NAME and sends it to a random throwaway service
(`optimus-bundle-m-test-<hex>`); any other service name is refused before the backend is touched. Neither
`optimus-cost-agent-approvals` nor any other credential is read or written.

WinVaultKeyring keeps the NEWEST entry of a service in its shared slot (target `<service>`) and re-saves the previous
occupant to a compound target (`<key>@<service>`). The cases below place the key in each, and the race puts its victim in
the shared slot, where a rotation's write would re-save it. Every created entry is deleted and its absence confirmed at
both targets. The same cases run on a fake that models those semantics in tests/unit/acp/test_live_key_wrapper.py.
Assertions show codes, types and lengths only.
"""

from __future__ import annotations

import base64
import secrets
import sys
import threading
from collections.abc import Callable, Iterator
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


TargetHolder = Callable[[str], "str | None"]  # the key name held at one WinVault target, or None


def _windows_target_holder(target: str) -> str | None:
    """The UserName stored at `target`, or None. The blob is never returned to the test."""
    import pywintypes  # type: ignore[import-not-found]  # pywin32, a dependency of keyring's Windows backend
    import win32cred  # type: ignore[import-not-found]

    try:
        return win32cred.CredRead(Type=win32cred.CRED_TYPE_GENERIC, TargetName=target)["UserName"]
    except pywintypes.error as exc:
        if exc.winerror == 1168:  # ERROR_NOT_FOUND
            return None
        raise


def absent_everywhere(holder: TargetHolder, service: str, key: str) -> bool:
    return holder(service) != key and holder(f"{key}@{service}") is None


def cleanup(backend: object, wrapper: RedirectedApprovals, holder: TargetHolder) -> list[str]:
    """Delete every touched entry; return the key names still present at either target (reported, never values)."""
    for key in wrapper.touched | {ENTRY}:
        try:
            backend.delete_password(wrapper.service, key)  # type: ignore[attr-defined]  # both targets in one call
        except Exception:  # noqa: BLE001, S110 - already absent; absence is checked below
            pass
    left = [key for key in sorted(wrapper.touched | {ENTRY}) if not absent_everywhere(holder, wrapper.service, key)]
    if holder(wrapper.service) is not None:
        left.append("<shared slot>")
    return left


@pytest.fixture
def live() -> Iterator[tuple[RedirectedApprovals, TargetHolder]]:
    from keyring.backends.Windows import WinVaultKeyring

    backend = WinVaultKeyring()
    wrapper = RedirectedApprovals(backend, f"{NAMESPACE}{secrets.token_hex(8)}")
    try:
        yield wrapper, _windows_target_holder
    finally:
        left = cleanup(backend, wrapper, _windows_target_holder)
        assert not left, f"test entries left behind: {left}"


# --- The cases (each takes the redirecting backend and a target probe; the fake-backed copy runs them too) ----------


def canonical_key_round_trip(redirect: RedirectedApprovals, holder: TargetHolder, slot: str) -> None:
    encoded = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    redirect.set_password(APPROVALS, ENTRY, encoded)
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")  # the newest entry takes the shared slot; the key moves
    assert holder(redirect.service) == (ENTRY if slot == "shared-slot" else "occupant")
    assert (holder(f"{ENTRY}@{redirect.service}") == ENTRY) == (slot == "compound-target")
    stored = redirect.get_password(APPROVALS, ENTRY)
    assert stored == encoded, f"read back {type(stored).__name__} of length {len(stored or '')}"
    assert decode_approval_key(stored) is not None
    assert read_manifest_hmac_key(redirect) == decode_approval_key(stored)


def empty_entry(redirect: RedirectedApprovals, tmp_path: Path) -> str:
    """Returns the backend's answer for an empty value; the store then follows the rule."""
    try:
        redirect.set_password(APPROVALS, ENTRY, "")
    except Exception as exc:  # noqa: BLE001 - a refusal is one of the recorded outcomes
        return f"refused ({type(exc).__name__})"
    stored = redirect.get_password(APPROVALS, ENTRY)
    assert stored in ("", None), f"an empty value read back as {type(stored).__name__} of length {len(stored or '')}"
    store = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)  # absent or empty: a key is created
    assert decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == store.hmac_key
    return f"reads back as {type(stored).__name__}"


def rotate_repairs(redirect: RedirectedApprovals, holder: TargetHolder, tmp_path: Path, slot: str) -> None:
    redirect.set_password(APPROVALS, ENTRY, "!!!not-base64")
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")
    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)
    assert refused.value.code == "HMAC_KEY_INVALID"
    repaired = KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    assert decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == repaired.hmac_key  # logical replacement
    assert holder(redirect.service) == ENTRY  # the rewritten key is now the newest entry
    assert holder(f"{ENTRY}@{redirect.service}") in (None, ENTRY)  # a shadow copy, if any, is the same key name


def rotation_races_a_revoke(redirect: RedirectedApprovals, holder: TargetHolder, tmp_path: Path) -> None:
    """ADR-030's slot re-save: a rotation's write re-saves the shared-slot occupant; the lock must keep a revoked
    occupant from coming back. The victim is written last, so it holds the shared slot when both start."""
    KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    writer = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    writer.write_durable(_record(3000, digest="2" * 64))  # untouched: three parts and a manifest
    untouched = {key: redirect.get_password(APPROVALS, key) for key in redirect.touched if key.startswith("durable:2")}
    victim = f"durable:{'1' * 64}"
    writer.write_durable(_record(digest="1" * 64))
    assert holder(redirect.service) == victim
    start, failures, done = threading.Barrier(2), [], []

    def run(operation: Callable[[], object], name: str) -> None:
        start.wait()
        try:
            operation()
        except ApprovalError as exc:
            failures.append(f"{name}: {exc.code}")
        done.append(name)

    threads = [
        threading.Thread(target=run, args=(lambda: writer.revoke_workspace("1" * 64, legacy_digest="0" * 64), "revoke")),
        threading.Thread(
            target=run,
            args=(lambda: KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path), "rotate"),
        ),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(done) == ["revoke", "rotate"] and failures == []
    assert absent_everywhere(holder, redirect.service, victim)  # neither the shared slot nor a compound copy
    assert {key: redirect.get_password(APPROVALS, key) for key in untouched} == untouched
    assert decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) is not None


# --- Live ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_a_canonical_key_reads_back_identical_and_passes_the_rule(live, slot: str) -> None:
    canonical_key_round_trip(*live, slot)


def test_what_an_empty_entry_becomes(live, tmp_path: Path) -> None:
    print(f"an empty entry: {empty_entry(live[0], tmp_path)}")


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_rotate_key_repairs_a_malformed_entry(live, tmp_path: Path, slot: str) -> None:
    rotate_repairs(*live, tmp_path, slot)


def test_a_rotation_racing_a_revoke_resurrects_nothing(live, tmp_path: Path) -> None:
    rotation_races_a_revoke(*live, tmp_path)
