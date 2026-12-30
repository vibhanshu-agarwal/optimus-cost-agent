"""Fake-backed proof of #731 using the pinned WinVault algorithm and a real temporary-file lock."""

from __future__ import annotations

import ast
import re
import threading
from collections.abc import Iterator
from importlib.metadata import version
from pathlib import Path
from unittest.mock import Mock

import pytest
from keyring.backends.Windows import DecodingCredential

from tests.integration.acp import test_approval_key_windows_keyring as live
from tests.integration.acp.test_approval_key_windows_keyring import APPROVALS, ENTRY, NAMESPACE, RedirectedApprovals
from tests.unit.acp.test_launch_approvals import FakeKeyring

_REPO = Path(__file__).resolve().parents[3]
_SERVICE = NAMESPACE + "f" * 16
_OTHERS = ["", "optimus-cost-agent-client-mcp", "optimus-cost-agent-approvals ", "OPTIMUS-COST-AGENT-APPROVALS", "git:https://github.com"]


@pytest.mark.parametrize("service", _OTHERS)
def test_every_other_service_name_is_refused_before_the_backend_is_touched(service: str) -> None:
    backend = Mock(spec=FakeKeyring)
    wrapper = RedirectedApprovals(backend, _SERVICE)
    for call in (
        lambda: wrapper.get_password(service, "k"),
        lambda: wrapper.set_password(service, "k", "v"),
        lambda: wrapper.delete_password(service, "k"),
    ):
        with pytest.raises(PermissionError):
            call()
    assert not backend.mock_calls
    assert not wrapper.touched


def test_the_approvals_name_and_username_are_both_redirected() -> None:
    backend = FakeKeyring()
    wrapper = RedirectedApprovals(backend, _SERVICE)
    wrapper.set_password(APPROVALS, "k", "v")
    live.require(wrapper.get_password(APPROVALS, "k") == "v", "the redirected value did not round-trip")
    assert set(backend._store) == {(_SERVICE, f"{_SERVICE}:k")}
    wrapper.delete_password(APPROVALS, "k")
    assert not list(backend._store)


@pytest.mark.parametrize("service", [APPROVALS, "optimus-p433-test-0", "anything", NAMESPACE + "g" * 16, _SERVICE + "\0"])
def test_the_wrapper_requires_an_exact_random_service_shape(service: str) -> None:
    with pytest.raises(AssertionError, match="throwaway service"):
        RedirectedApprovals(FakeKeyring(), service)


@pytest.mark.parametrize("key", ["", "entry@other", "entry\0", "entry\n", "x" * 108])
def test_the_wrapper_refuses_malformed_logical_names(key: str) -> None:
    backend = Mock(spec=FakeKeyring)
    wrapper = RedirectedApprovals(backend, _SERVICE)
    for call in (
        lambda: wrapper.get_password(APPROVALS, key),
        lambda: wrapper.set_password(APPROVALS, key, "v"),
        lambda: wrapper.delete_password(APPROVALS, key),
    ):
        with pytest.raises(PermissionError, match="logical entry name"):
            call()
    assert not backend.mock_calls


class InMemoryWinVault(live.ScopedWinVault):
    """Keep WinVault 25.7.0's own get/set/delete logic and the live test's native target checks."""

    def __init__(self, service: str) -> None:
        super().__init__(service)
        self._targets: dict[str, tuple[str, bytes | None]] = {}

    def _native_read(self, target: str) -> DecodingCredential | None:
        found = self._targets.get(target)
        return None if found is None else DecodingCredential(UserName=found[0], CredentialBlob=found[1])

    def _native_write(self, target: str, username: str, password: str) -> None:
        self._targets[target] = (username, password.encode("utf-16-le"))

    def _native_delete(self, target: str) -> None:
        del self._targets[target]

    def target_names(self) -> list[str]:
        return sorted(self._targets)


class EmptyBlobWinVault(InMemoryWinVault):
    """Model either a missing empty entry or a present native credential without blob bytes."""

    def __init__(self, *, keeps_empty: bool) -> None:
        super().__init__(_SERVICE)
        self.keeps_empty = keeps_empty
        self.replacement_written = False

    def _native_write(self, target: str, username: str, password: str) -> None:
        if password == "":
            if self.keeps_empty:
                self._targets[target] = (username, None)
            return
        self.replacement_written = True
        super()._native_write(target, username, password)


@pytest.mark.parametrize(
    ("keeps_empty", "outcome"),
    [(False, "reads back as NoneType"), (True, "read refused (AttributeError)")],
    ids=["empty-write-keeps-no-target", "present-target-has-no-blob"],
)
def test_empty_native_blob_outcomes_are_distinct(tmp_path: Path, keeps_empty: bool, outcome: str) -> None:
    backend = EmptyBlobWinVault(keeps_empty=keeps_empty)
    wrapper = RedirectedApprovals(backend, _SERVICE)
    try:
        assert live.empty_entry(wrapper, tmp_path) == outcome
        assert backend.replacement_written is not keeps_empty
    finally:
        assert wrapper.cleanup() == []


def test_the_in_memory_backend_is_the_keyring_version_the_lock_file_pins() -> None:
    lock = (_REPO / "uv.lock").read_text(encoding="utf-8")
    pinned = re.search(r'\nname = "keyring"\nversion = "([^"]+)"', lock)
    assert pinned is not None and version("keyring") == pinned.group(1) == "25.7.0"


def test_the_native_boundary_refuses_targets_outside_the_service() -> None:
    backend = InMemoryWinVault(_SERVICE)
    for target in (APPROVALS, "k@" + _SERVICE, NAMESPACE + "other", f"{_SERVICE}:k@{APPROVALS}"):
        with pytest.raises(live.UnsafeTarget):
            backend.set_password(target, f"{_SERVICE}:k", "v")
    assert backend.target_names() == []


def test_a_foreign_shared_slot_occupant_is_never_resaved() -> None:
    backend = InMemoryWinVault(_SERVICE)
    backend._native_write(_SERVICE, "foreign-username", "synthetic-secret")
    wrapper = RedirectedApprovals(backend, _SERVICE)
    with pytest.raises(live.UnsafeTarget, match="username"):
        wrapper.set_password(APPROVALS, ENTRY, "v")
    assert backend.target_names() == [_SERVICE]


def test_compound_target_is_in_the_same_prefix_as_the_shared_slot() -> None:
    backend = InMemoryWinVault(_SERVICE)
    redirect = RedirectedApprovals(backend, _SERVICE)
    key = "durable:" + "1" * 64 + "#" + "2" * 32 + ":4"
    redirect.set_password(APPROVALS, key, "part")
    redirect.set_password(APPROVALS, ENTRY, "key")
    compound = redirect.compound_target(key)
    assert compound == f"{_SERVICE}:{key}@{_SERVICE}"
    assert len(compound.split("@")[0]) <= 513
    assert len(compound) <= 32767
    assert backend.target_names() == [_SERVICE, compound]


@pytest.fixture
def modelled() -> Iterator[RedirectedApprovals]:
    backend = InMemoryWinVault(_SERVICE)
    wrapper = RedirectedApprovals(backend, _SERVICE)
    try:
        yield wrapper
    finally:
        leftover_entries = wrapper.cleanup()
        live.require(not leftover_entries, f"entries left in fake keyring: {leftover_entries}")
        leftover_targets = backend.target_names()
        live.require(not leftover_targets, f"native targets left in fake keyring: {leftover_targets}")


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_the_canonical_key_case_places_the_key_where_it_claims(modelled: RedirectedApprovals, slot: str) -> None:
    live.canonical_key_round_trip(modelled, slot)


@pytest.mark.parametrize("slot", ["shared-slot", "compound-target"])
def test_the_repair_case_runs_in_both_targets(modelled: RedirectedApprovals, tmp_path: Path, slot: str) -> None:
    live.rotate_repairs(modelled, tmp_path, slot)


def test_the_empty_case_follows_the_rule(modelled: RedirectedApprovals, tmp_path: Path) -> None:
    assert live.empty_entry(modelled, tmp_path) == "reads back as str"


def test_the_race_waits_for_os_contention_after_the_shared_read(
    modelled: RedirectedApprovals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live.rotation_races_a_revoke(modelled, tmp_path, monkeypatch)


def test_the_race_cannot_pass_without_an_os_lock_attempt(
    modelled: RedirectedApprovals, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bypass_lock(_store: object, _digest: str, *, legacy_digest: str) -> None:
        pass

    monkeypatch.setattr(live.KeyringApprovalStore, "revoke_workspace", bypass_lock)
    with pytest.raises(AssertionError, match="did not encounter OS lock contention"):
        live.rotation_races_a_revoke(modelled, tmp_path, monkeypatch)


def test_cleanup_refuses_while_a_worker_could_write() -> None:
    backend = InMemoryWinVault(_SERVICE)
    redirect = RedirectedApprovals(backend, _SERVICE)
    redirect.set_password(APPROVALS, ENTRY, "initial")
    release = threading.Event()

    def write_after_release() -> None:
        if release.wait(10):
            redirect.set_password(APPROVALS, ENTRY, "later")

    worker = threading.Thread(target=write_after_release, daemon=True)
    redirect.start_worker(worker)
    try:
        with pytest.raises(AssertionError, match="worker"):
            redirect.cleanup()
        assert backend.target_names() == [_SERVICE]
    finally:
        release.set()
        redirect.join_workers()
    assert redirect.cleanup() == []
    assert backend.target_names() == []


def test_names_only_enumeration_preserves_shared_and_compound_targets() -> None:
    compound = f"{_SERVICE}:k@{_SERVICE}"

    def enumerate_credentials(filter_text: str, flags: int) -> list[dict[str, object]]:
        assert (filter_text, flags) == (f"{NAMESPACE}*", 0)
        return [
            {"TargetName": compound, "UserName": "unused", "CredentialBlob": b"unused"},
            {"TargetName": _SERVICE, "UserName": "unused", "CredentialBlob": b"unused"},
        ]

    assert live.credential_target_names(enumerate_credentials) == [_SERVICE, compound]


def test_names_only_enumeration_handles_the_native_no_match_status() -> None:
    class NoMatch(OSError):
        winerror = 1168

    def enumerate_credentials(_filter_text: str, _flags: int) -> list[dict[str, object]]:
        raise NoMatch("synthetic native message")

    assert live.credential_target_names(enumerate_credentials) == []


def test_names_only_enumeration_sanitizes_a_native_failure() -> None:
    synthetic_value = "synthetic-native-value"

    def enumerate_credentials(_filter_text: str, _flags: int) -> list[dict[str, object]]:
        raise OSError(synthetic_value)

    with pytest.raises(live.NativeCredentialError) as caught:
        live.credential_target_names(enumerate_credentials)
    live.require(synthetic_value not in str(caught.value), "a native error message was exposed")
    assert caught.value.__suppress_context__


def test_showlocals_refuses_before_the_namespace_probe() -> None:
    def unexpected_native_call() -> list[str]:
        pytest.fail("the namespace probe ran with --showlocals enabled")

    with (
        pytest.raises(pytest.UsageError, match="--showlocals"),
        live.namespace_audit(unexpected_native_call, lambda: True, showlocals=True),
    ):
        pytest.fail("the live run proceeded with --showlocals enabled")


def test_the_namespace_check_stops_before_running_if_the_precheck_finds_a_target(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(AssertionError, match="empty before"), live.namespace_audit(lambda: [_SERVICE], lambda: True, showlocals=False):
        pytest.fail("the live run proceeded with a populated throwaway namespace")
    output = capsys.readouterr().out
    assert f"before (target names only): {[_SERVICE]}" in output
    assert "namespace after" not in output


def test_the_namespace_postcheck_runs_on_case_failure(capsys: pytest.CaptureFixture[str]) -> None:
    samples: Iterator[list[str]] = iter([[], []])
    with pytest.raises(AssertionError, match="case failed"), live.namespace_audit(lambda: next(samples), lambda: True, showlocals=False):
        raise AssertionError("case failed")
    output = capsys.readouterr().out
    assert "before (target names only): []" in output
    assert "after (target names only): []" in output


def test_the_namespace_postcheck_refuses_leftover_target_names(capsys: pytest.CaptureFixture[str]) -> None:
    samples = iter([[], [_SERVICE]])
    with pytest.raises(AssertionError, match="empty after"), live.namespace_audit(lambda: next(samples), lambda: True, showlocals=False):
        pass
    assert f"after (target names only): {[_SERVICE]}" in capsys.readouterr().out


def test_the_namespace_postcheck_cannot_claim_empty_while_a_worker_may_write(capsys: pytest.CaptureFixture[str]) -> None:
    samples: Iterator[list[str]] = iter([[]])
    with (
        pytest.raises(AssertionError, match="check was withheld"),
        live.namespace_audit(lambda: next(samples), lambda: False, showlocals=False),
    ):
        pass
    assert "namespace after unavailable" in capsys.readouterr().out


def test_the_live_module_has_no_rewritten_assert_operands() -> None:
    source = (_REPO / "tests" / "integration" / "acp" / "test_approval_key_windows_keyring.py").read_text(encoding="utf-8")
    assert not any(isinstance(node, ast.Assert) for node in ast.walk(ast.parse(source)))
