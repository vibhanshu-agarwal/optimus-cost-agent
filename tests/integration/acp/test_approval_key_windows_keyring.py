"""#731: opt-in approvals signing-key checks against the Windows Credential Manager.

Select this module alone with the existing requires_os_keyring_write marker, set
OPTIMUS_RUN_APPROVAL_KEY_WINDOWS_KEYRING=1, and use -s --no-showlocals. Each case
redirects the approvals service and its usernames to a unique throwaway prefix.
WinVault uses that prefix for the shared slot and every compound target it forms.
The module checks that the namespace is empty before and after the cases.

The rotation pauses after WinVault reads the shared slot for its signing-key write.
The revoke must then encounter real OS contention on the isolated service lock.
The unit companion substitutes in-memory native calls, keeping the pinned
WinVault implementation and the real file lock.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import secrets
import sys
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import IO

import pytest
from keyring.backends.Windows import DecodingCredential, WinVaultKeyring

import optimus_file_lock
from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore
from optimus_security.launch_manifest import decode_approval_key, read_manifest_hmac_key
from tests.support.keyring_isolation import install_fail_keyring
from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY, _record

APPROVALS = "optimus-cost-agent-approvals"
ENTRY = "hmac_integrity_key"
NAMESPACE = "optimus-bundle-m-test-"
OPT_IN = "OPTIMUS_RUN_APPROVAL_KEY_WINDOWS_KEYRING"
_SERVICE_NAME = re.compile(rf"{NAMESPACE}[0-9a-f]{{16}}")
# A durable multipart key is the longest logical name: durable:<64 hex>#<32 hex>:<index>.
_ENTRY_NAME = re.compile(r"[a-z0-9_:#-]{1,107}")
_WORKER_TIMEOUT = 10

pytestmark = [
    pytest.mark.requires_os_keyring_write,
    pytest.mark.skipif(sys.platform != "win32", reason="the Windows Credential Manager is the backend under test"),
    pytest.mark.skipif(os.environ.get(OPT_IN) != "1", reason=f"set {OPT_IN}=1 after the live run is cleared"),
]


def require(ok: bool, what: str) -> None:
    """Fail with a fixed message or a names-only diagnostic."""
    if not ok:
        raise AssertionError(what)


class UnsafeTarget(AssertionError):
    """A WinVault operation would leave the test's namespace."""


def _valid_username(service: str, username: object) -> bool:
    prefix = f"{service}:"
    return isinstance(username, str) and username.startswith(prefix) and _ENTRY_NAME.fullmatch(username.removeprefix(prefix)) is not None


class ScopedWinVault(WinVaultKeyring):
    """Check the physical targets too, including WinVault's re-save of a shared-slot occupant."""

    def __init__(self, service: str) -> None:
        require(_SERVICE_NAME.fullmatch(service) is not None, "the exact throwaway service format is required")
        self._service = service

    def _check_target(self, target: str) -> None:
        suffix = f"@{self._service}"
        if target != self._service and not (target.endswith(suffix) and _valid_username(self._service, target.removesuffix(suffix))):
            raise UnsafeTarget("a WinVault target is outside the throwaway service")

    def _check_username(self, target: str, username: object) -> None:
        if not _valid_username(self._service, username) or target not in (self._service, f"{username}@{self._service}"):
            raise UnsafeTarget("a WinVault username is outside its throwaway target")

    def _read_credential(self, target: str) -> DecodingCredential | None:
        self._check_target(target)
        credential = self._native_read(target)
        if credential is not None:
            self._check_username(target, credential.get("UserName"))
        return credential

    def _set_password(self, target: str, username: str, password: str) -> None:
        self._check_target(target)
        self._check_username(target, username)
        self._native_write(target, username, password)

    def _delete_password(self, target: str) -> None:
        self._check_target(target)
        self._native_delete(target)

    def _native_read(self, target: str) -> DecodingCredential | None:
        return super()._read_credential(target)

    def _native_write(self, target: str, username: str, password: str) -> None:
        super()._set_password(target, username, password)

    def _native_delete(self, target: str) -> None:
        super()._delete_password(target)


class NativeCredentialError(RuntimeError):
    """A backend failure whose original message and arguments may contain stored text."""


@contextmanager
def _sanitized_backend_error() -> Iterator[None]:
    try:
        yield
    except UnsafeTarget:
        raise
    except Exception as exc:  # noqa: BLE001 - discard any native message, including unexpected ones
        raise NativeCredentialError(type(exc).__name__) from None


class RedirectedApprovals:
    """Redirect both inputs that WinVault uses to form its native target names."""

    def __init__(self, backend: object, service: str) -> None:
        require(_SERVICE_NAME.fullmatch(service) is not None, "the exact throwaway service format is required")
        self._backend = backend
        self.service = service
        self.touched: set[str] = set()
        self.workers: list[threading.Thread] = []
        self._key_writer: threading.Thread | None = None

    def _map(self, svc: str, key: str) -> str:
        if svc != APPROVALS:
            raise PermissionError("only the approvals service name is accepted, and it is redirected")
        if _ENTRY_NAME.fullmatch(key) is None:
            raise PermissionError("invalid logical entry name")
        return f"{self.service}:{key}"

    def compound_target(self, key: str) -> str:
        return f"{self._map(APPROVALS, key)}@{self.service}"

    def get_password(self, svc: str, key: str) -> str | None:
        username = self._map(svc, key)
        with _sanitized_backend_error():
            return self._backend.get_password(self.service, username)  # type: ignore[attr-defined]

    def set_password(self, svc: str, key: str, value: str) -> None:
        username = self._map(svc, key)
        self.touched.add(key)
        if key == ENTRY:
            self._key_writer = threading.current_thread()
        try:
            with _sanitized_backend_error():
                self._backend.set_password(self.service, username, value)  # type: ignore[attr-defined]
        finally:
            if key == ENTRY:
                self._key_writer = None

    def delete_password(self, svc: str, key: str) -> None:
        username = self._map(svc, key)
        with _sanitized_backend_error():
            self._backend.delete_password(self.service, username)  # type: ignore[attr-defined]

    def _logical_name(self, credential: Mapping[str, object] | None) -> str | None:
        if credential is None:
            return None
        username = credential.get("UserName")
        prefix = f"{self.service}:"
        if not isinstance(username, str) or not _valid_username(self.service, username):
            raise UnsafeTarget("a throwaway target contains an invalid username")
        return username.removeprefix(prefix)

    def _holder(self, target: str) -> str | None:
        # Callers form targets from the validated service and logical names.
        with _sanitized_backend_error():
            credential = self._backend._read_credential(target)  # type: ignore[attr-defined]
        return self._logical_name(credential)

    def shared_holder(self) -> str | None:
        return self._holder(self.service)

    def compound_holder(self, key: str) -> str | None:
        return self._holder(self.compound_target(key))

    def absent_everywhere(self, key: str) -> bool:
        return self.shared_holder() != key and self.compound_holder(key) is None

    def observe_key_write_shared_read(self, patch: pytest.MonkeyPatch, observe: Callable[[str | None], None]) -> None:
        read = self._backend._read_credential  # type: ignore[attr-defined]

        def read_and_observe(target: str) -> Mapping[str, object] | None:
            credential = read(target)
            if target == self.service and threading.current_thread() is self._key_writer:
                observe(self._logical_name(credential))
            return credential

        patch.setattr(self._backend, "_read_credential", read_and_observe)

    def start_worker(self, worker: threading.Thread) -> None:
        self.workers.append(worker)
        worker.start()

    def workers_stopped(self) -> bool:
        # A registered worker whose startup was interrupted cannot prove it stopped.
        return all(worker.ident is not None and not worker.is_alive() for worker in self.workers)

    def join_workers(self) -> None:
        for worker in self.workers:
            if worker.ident is not None:
                worker.join(timeout=_WORKER_TIMEOUT)
        require(self.workers_stopped(), "a worker did not exit; cleanup is unsafe")

    def cleanup(self) -> list[str]:
        """Delete touched entries only after every worker exited. Return leftover names."""
        require(self.workers_stopped(), "a worker may still write; cleanup was withheld")
        for key in self.touched:
            try:
                self.delete_password(APPROVALS, key)
            except NativeCredentialError:
                pass  # WinVault raises for an absent entry. Verify both targets below.
        left = [key for key in sorted(self.touched) if not self.absent_everywhere(key)]
        if self.shared_holder() is not None:
            left.append("<shared slot>")
        return left


def credential_target_names(enumerate_credentials: Callable[[str, int], Iterable[Mapping[str, object]]]) -> list[str]:
    """Use one documented literal-prefix filter and keep only native target names."""
    try:
        credentials = enumerate_credentials(f"{NAMESPACE}*", 0)
    except Exception as exc:  # noqa: BLE001 - WinVault errors may contain native arguments
        if getattr(exc, "winerror", None) == 1168:  # ERROR_NOT_FOUND: no targets match the filter
            return []
        raise NativeCredentialError("throwaway credential enumeration failed") from None

    names: list[str] = []
    for credential in credentials:
        target = credential.get("TargetName")
        if not isinstance(target, str) or not target.casefold().startswith(NAMESPACE):
            raise UnsafeTarget("credential enumeration returned a target outside the throwaway namespace")
        names.append(target)
    return sorted(names)


def _windows_names() -> list[str]:
    import win32cred  # type: ignore[import-not-found]

    return credential_target_names(win32cred.CredEnumerate)


@contextmanager
def namespace_audit(names: Callable[[], list[str]], workers_stopped: Callable[[], bool], *, showlocals: bool) -> Iterator[None]:
    if showlocals:
        raise pytest.UsageError("the Windows approval-key check refuses --showlocals; use --no-showlocals")
    before = names()
    print(f"#731 namespace before (target names only): {before}")
    require(not before, "the throwaway credential namespace must be empty before the run")
    try:
        yield
    finally:
        if not workers_stopped():
            print("#731 namespace after unavailable: a worker may still write")
            raise AssertionError("a worker may still write; the final namespace check was withheld")
        after = names()
        print(f"#731 namespace after (target names only): {after}")
        require(not after, "the throwaway credential namespace must be empty after the run")


@pytest.fixture(autouse=True)
def _host_keyring_only_for_marked_tests() -> None:
    # Keep the root fixture's fail backend here. Only the explicitly redirected WinVault instance may use the host.
    install_fail_keyring()


@pytest.fixture(scope="module")
def audited_namespace(request: pytest.FixtureRequest) -> Iterator[list[RedirectedApprovals]]:
    if getattr(request.config, "workerinput", None) is not None:
        raise pytest.UsageError("use -n 0 for the single-process Windows approval-key check")
    wrappers: list[RedirectedApprovals] = []

    def workers_stopped() -> bool:
        return all(wrapper.workers_stopped() for wrapper in wrappers)

    with namespace_audit(_windows_names, workers_stopped, showlocals=request.config.getoption("showlocals")):
        yield wrappers


@pytest.fixture
def live(audited_namespace: list[RedirectedApprovals]) -> Iterator[RedirectedApprovals]:
    service = f"{NAMESPACE}{secrets.token_hex(8)}"
    wrapper = RedirectedApprovals(ScopedWinVault(service), service)
    audited_namespace.append(wrapper)
    try:
        yield wrapper
    finally:
        left = wrapper.cleanup()
        require(not left, f"test entries left behind: {left}")


def canonical_key_round_trip(redirect: RedirectedApprovals, slot: str) -> None:
    encoded = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")
    redirect.set_password(APPROVALS, ENTRY, encoded)
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")
    require(redirect.shared_holder() == (ENTRY if slot == "shared-slot" else "occupant"), "shared-slot occupant")
    require((redirect.compound_holder(ENTRY) == ENTRY) == (slot == "compound-target"), "compound target")
    stored = redirect.get_password(APPROVALS, ENTRY)
    require(stored == encoded, "the key did not read back identical")
    key = decode_approval_key(stored)
    require(key is not None, "the stored key fails the rule")
    require(read_manifest_hmac_key(redirect) == key, "the Gateway reader disagrees")


def empty_entry(redirect: RedirectedApprovals, tmp_path: Path) -> str:
    """Return the backend outcome without its stored text."""
    try:
        redirect.set_password(APPROVALS, ENTRY, "")
    except NativeCredentialError as exc:
        return f"refused ({exc})"
    try:
        stored = redirect.get_password(APPROVALS, ENTRY)
    except NativeCredentialError as exc:
        # A present but unreadable blob is a store read failure, not first-run absence.
        with pytest.raises(ApprovalError) as refused:
            KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)
        require(refused.value.code == "APPROVAL_STORE_READ_FAILED", "an unreadable empty value is a store read failure")
        return f"read refused ({exc})"
    require(stored is None or stored == "", "an empty value read back as something else")
    store = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)
    require(decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == store.hmac_key, "the created key")
    return f"reads back as {type(stored).__name__}"


def rotate_repairs(redirect: RedirectedApprovals, tmp_path: Path, slot: str) -> None:
    redirect.set_password(APPROVALS, ENTRY, "!!!not-base64")
    if slot == "compound-target":
        redirect.set_password(APPROVALS, "occupant", "x")
    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path)
    require(refused.value.code == "HMAC_KEY_INVALID", "a malformed key is refused as HMAC_KEY_INVALID")
    repaired = KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    require(decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) == repaired.hmac_key, "logical replacement")
    require(redirect.shared_holder() == ENTRY, "the rewritten key is the newest entry")
    require(redirect.compound_holder(ENTRY) in (None, ENTRY), "a shadow copy, if any, holds the key name")


def _digest(value: str | None) -> str:
    return "absent" if value is None else hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def rotation_races_a_revoke(redirect: RedirectedApprovals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prove real lock contention while WinVault holds the slot occupant it will re-save."""
    KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
    writer = KeyringApprovalStore(keyring_backend=redirect, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    writer.write_durable(_record(3000, digest="2" * 64))
    untouched = {key: _digest(redirect.get_password(APPROVALS, key)) for key in redirect.touched if key.startswith("durable:2")}
    victim = f"durable:{'1' * 64}"
    writer.write_durable(_record(digest="1" * 64))
    require(redirect.shared_holder() == victim, "the victim holds the shared slot")

    shared_read = threading.Event()
    release_rotation = threading.Event()
    first_attempt = threading.Event()
    contended = threading.Event()
    saw_victim = threading.Event()
    failures: list[str] = []
    real_lock = optimus_file_lock._lock
    lock_path = tmp_path / "locks" / "approval-service.lock"

    def pause(occupant: str | None) -> None:
        if occupant == victim:
            saw_victim.set()
        shared_read.set()
        require(release_rotation.wait(_WORKER_TIMEOUT), "the controller did not release rotation")

    def observe_lock(handle: IO[bytes]) -> None:
        if threading.current_thread() is not revoke_worker or Path(handle.name) != lock_path:
            real_lock(handle)
            return
        try:
            real_lock(handle)
        except OSError as exc:
            if exc.errno in optimus_file_lock.CONTENTION_ERRNOS:
                contended.set()
            raise
        finally:
            first_attempt.set()

    def rotate() -> None:
        try:
            KeyringApprovalStore.rotate_key_entry(keyring_backend=redirect, runtime_root=tmp_path)
        except Exception as exc:  # noqa: BLE001 - a thread must never emit native exception text
            failures.append(f"rotate: {type(exc).__name__}")

    def revoke() -> None:
        try:
            writer.revoke_workspace("1" * 64, legacy_digest="0" * 64)
        except Exception as exc:  # noqa: BLE001 - a thread must never emit native exception text
            failures.append(f"revoke: {type(exc).__name__}")
        finally:
            first_attempt.set()

    rotate_worker = threading.Thread(target=rotate, name="approval-key-rotate", daemon=True)
    revoke_worker = threading.Thread(target=revoke, name="approval-key-revoke", daemon=True)
    with monkeypatch.context() as patch:
        redirect.observe_key_write_shared_read(patch, pause)
        patch.setattr(optimus_file_lock, "_lock", observe_lock)
        try:
            redirect.start_worker(rotate_worker)
            require(shared_read.wait(_WORKER_TIMEOUT), "rotation did not read the shared slot for its write")
            require(saw_victim.is_set(), "rotation did not hold the victim as its shared-slot occupant")
            redirect.start_worker(revoke_worker)
            require(first_attempt.wait(_WORKER_TIMEOUT), "revoke did not reach the service lock")
            require(contended.is_set(), "revoke did not encounter OS lock contention during the paused rotation")
        finally:
            release_rotation.set()
            redirect.join_workers()
    require(not failures, f"worker failures: {failures}")
    require(redirect.absent_everywhere(victim), "the revoked victim survives at a target")
    after = {key: _digest(redirect.get_password(APPROVALS, key)) for key in untouched}
    require(after == untouched, "an untouched entry changed")
    require(decode_approval_key(redirect.get_password(APPROVALS, ENTRY)) is not None, "the rotated key fails the rule")


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_a_canonical_key_reads_back_identical_and_passes_the_rule(live: RedirectedApprovals, slot: str) -> None:
    canonical_key_round_trip(live, slot)


def test_what_an_empty_entry_becomes(live: RedirectedApprovals, tmp_path: Path) -> None:
    print(f"an empty entry: {empty_entry(live, tmp_path)}")


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_rotate_key_repairs_a_malformed_entry(live: RedirectedApprovals, tmp_path: Path, slot: str) -> None:
    rotate_repairs(live, tmp_path, slot)


def test_a_rotation_racing_a_revoke_resurrects_nothing(live: RedirectedApprovals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rotation_races_a_revoke(live, tmp_path, monkeypatch)
