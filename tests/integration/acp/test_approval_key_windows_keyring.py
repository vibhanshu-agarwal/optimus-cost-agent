"""#712, #713: the approvals signing key on the real Windows Credential Manager (Bundle M live check).

Runs only on Windows with `-m requires_os_keyring_write`, which no default run or CI job selects. Every call goes through
`RedirectedApprovals`: it accepts only the approvals service NAME and sends it to a random throwaway service
(`optimus-bundle-m-test-<hex>`); any other service name is refused before the backend is touched. Neither
`optimus-cost-agent-approvals` nor any other credential is read or written.

WinVaultKeyring keeps the NEWEST entry of a service in its shared slot (target `<service>`) and re-saves the previous
occupant to a compound target (`<key>@<service>`). The cases below place the key in each, and the race puts its victim in
the shared slot, where a rotation's write re-saves it. Every created entry is deleted and its absence confirmed at both
targets. The same cases run in tests/unit/acp/test_live_key_wrapper.py on the pinned WinVaultKeyring itself with only its
native credential calls held in memory.

Value-free by construction: no `assert` statement in this module compares stored text; checks go through `require`,
whose failure message is fixed.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
import sys
import threading
import time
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


def require(ok: bool, what: str) -> None:
    """A check whose failure shows only `what`, never an operand."""
    if not ok:
        raise AssertionError(what)


class RedirectedApprovals:
    """A keyring backend that maps the approvals service name to a throwaway service and refuses every other name.

    `pause_key_write`, when set, is called inside set_password of the key entry, before it is forwarded: the race case
    uses it to hold a rotation mid-write, inside the service lock."""

    def __init__(self, backend: object, service: str) -> None:
        require(service.startswith(NAMESPACE) and service != APPROVALS, "the throwaway service name is required")
        self._backend, self.service, self.touched = backend, service, set()
        self.pause_key_write: Callable[[], None] | None = None

    def _map(self, svc: str) -> str:
        if svc != APPROVALS:
            raise PermissionError("only the approvals service name is accepted, and it is redirected")
        return self.service

    def get_password(self, svc: str, key: str) -> str | None:
        return self._backend.get_password(self._map(svc), key)  # type: ignore[attr-defined]

    def set_password(self, svc: str, key: str, value: str) -> None:
        target = self._map(svc)
        self.touched.add(key)
        if key == ENTRY and self.pause_key_write is not None:
            self.pause_key_write()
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
    """Delete every touched entry; return the key names still present at either target (names only, never values)."""
    wrapper.pause_key_write = None
    for key in wrapper.touched | {ENTRY}:
        try:
            backend.delete_password(wrapper.service, key)  # type: ignore[attr-defined]  # both targets in one call
        except Exception:  # noqa: BLE001, S110 - already absent; absence is checked below
            pass
    left = [key for key in sorted(wrapper.touched | {ENTRY}) if not absent_everywhere(holder, wrapper.service, key)]
    if holder(wrapper.service) is not None:
        left.append("<shared slot>")
    return left


def _digest(value: str | None) -> str:
    return "absent" if value is None else hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


@pytest.fixture
def live() -> Iterator[tuple[RedirectedApprovals, TargetHolder]]:
    from keyring.backends.Windows import WinVaultKeyring

    backend = WinVaultKeyring()
    wrapper = RedirectedApprovals(backend, f"{NAMESPACE}{secrets.token_hex(8)}")
    try:
        yield wrapper, _windows_target_holder
    finally:
        left = cleanup(backend, wrapper, _windows_target_holder)
        require(not left, f"test entries left behind: {left}")  # key names only


# --- The cases (each takes the redirecting backend and a target probe; the in-memory copy runs them too) -----------


def canonical_key_round_trip(redirect: RedirectedApprovals, holder: TargetHolder, slot: str) -> None:
    encoded = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    redirect.set_password(APPROVALS, ENTRY, encoded)
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")  # the newest entry takes the shared slot; the key moves
    require(holder(redirect.service) == (ENTRY if slot == "shared-slot" else "occupant"), "shared-slot occupant")
    require((holder(f"{ENTRY}@{redirect.service}") == ENTRY) == (slot == "compound-target"), "compound target")
    stored = redirect.get_password(APPROVALS, ENTRY)
    require(stored == encoded, "the key did not read back identical")
    key = decode_approval_key(stored)
    require(key is not None, "the stored key fails the rule")
    require(read_manifest_hmac_key(redirect) == key, "the Gateway reader disagrees")


def empty_entry(redirect: RedirectedApprovals, tmp_path: Path) -> str:
    """Returns the backend's answer for an empty value (type names only); the store then follows the rule."""
    try:
        redirect.set_password(APPROVALS, ENTRY, "")
    except Exception as exc:  # noqa: BLE001 - a refusal is one of the recorded outcomes
        return f"refused ({type(exc).__name__})"
    stored = redirect.get_password(APPROVALS, ENTRY)
    require(stored is None or stored == "", "an empty value read back as something else")
    store = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)  # absent or empty: a key is created
    require(decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == store.hmac_key, "the created key")
    return f"reads back as {type(stored).__name__}"


def rotate_repairs(redirect: RedirectedApprovals, holder: TargetHolder, tmp_path: Path, slot: str) -> None:
    redirect.set_password(APPROVALS, ENTRY, "!!!not-base64")
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")
    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)
    require(refused.value.code == "HMAC_KEY_INVALID", "a malformed key is refused as HMAC_KEY_INVALID")
    repaired = KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    require(decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == repaired.hmac_key, "logical replacement")
    require(holder(redirect.service) == ENTRY, "the rewritten key is the newest entry")
    require(holder(f"{ENTRY}@{redirect.service}") in (None, ENTRY), "a shadow copy, if any, holds the key name")


def rotation_races_a_revoke(redirect: RedirectedApprovals, holder: TargetHolder, tmp_path: Path) -> None:
    """ADR-030's slot re-save, made deterministic: a rotation is held mid-write inside the service lock, the revoke of
    the shared-slot occupant starts then and must wait on the lock, and afterwards the occupant is gone at both targets."""
    KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    writer = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    writer.write_durable(_record(3000, digest="2" * 64))  # untouched: three parts and a manifest
    untouched = {key: _digest(redirect.get_password(APPROVALS, key)) for key in redirect.touched if key.startswith("durable:2")}
    victim = f"durable:{'1' * 64}"
    writer.write_durable(_record(digest="1" * 64))
    require(holder(redirect.service) == victim, "the victim holds the shared slot")

    rotating, revoke_started = threading.Event(), threading.Event()
    order: list[str] = []
    failures: list[str] = []

    def pause() -> None:  # inside the rotation's lock, before its write re-saves the slot occupant
        redirect.pause_key_write = None
        rotating.set()
        require(revoke_started.wait(10), "the revoke did not start")
        time.sleep(0.5)  # the revoke is now waiting on the service lock

    def rotate() -> None:
        try:
            KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
        except ApprovalError as exc:
            failures.append(f"rotate: {exc.code}")
        order.append("rotate")

    def revoke() -> None:
        require(rotating.wait(10), "the rotation did not reach its write")
        revoke_started.set()
        started = time.monotonic()
        try:
            writer.revoke_workspace("1" * 64, legacy_digest="0" * 64)
        except ApprovalError as exc:
            failures.append(f"revoke: {exc.code}")
        order.append("revoke" if time.monotonic() - started >= 0.4 else "revoke-did-not-wait")

    redirect.pause_key_write = pause
    threads = [threading.Thread(target=rotate), threading.Thread(target=revoke)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    require(not any(thread.is_alive() for thread in threads), "a worker did not exit")
    require(order == ["rotate", "revoke"], f"order {order}")  # names only
    require(failures == [], f"failures {failures}")  # codes only
    require(absent_everywhere(holder, redirect.service, victim), "the revoked victim survives at a target")
    after = {key: _digest(redirect.get_password(APPROVALS, key)) for key in untouched}
    require(after == untouched, "an untouched entry changed")  # digests only
    require(decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) is not None, "the rotated key fails the rule")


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
