"""Bundle L (Codex verification, item 1c; orchestrator ruling b): a malformed HMAC key entry is repaired by rotate-key.

Fake keyring only. Every other command refuses a malformed key with HMAC_KEY_INVALID, and the refusal names the fix.
rotate-key alone opens the store without decoding the existing key, and only to replace it; a backend read failure is
never treated as a malformed key.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from optimus.acp import launch_approval_cli as cli
from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_launch_approvals_multipart import _SERVICE, _record

_MALFORMED = {"not-base64": "!!!not-base64", "wrong-length": "AAAA", "non-ascii": chr(233) * 44, "wrong-type": 12345}


class _KeyringModule(FakeKeyring):
    """Stands in for the imported keyring module (its three functions), backed by the fake store."""


def _cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring: FakeKeyring) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(cli, "_resolve_trusted_roots", lambda: SimpleNamespace(approval_runtime_root=tmp_path / "rt"))
    monkeypatch.setattr(cli, "_require_tty", lambda: None)
    return workspace


@pytest.mark.parametrize("raw", list(_MALFORMED.values()), ids=list(_MALFORMED))
@pytest.mark.parametrize("opener", ["store", "existing-only"])
def test_every_store_open_refuses_a_malformed_key_and_names_the_fix(tmp_path: Path, raw: object, opener: str) -> None:
    keyring = FakeKeyring()
    keyring._store[(_SERVICE, "hmac_integrity_key")] = raw
    open_store = KeyringApprovalStore.open_existing if opener == "existing-only" else KeyringApprovalStore
    with pytest.raises(ApprovalError) as refused:
        open_store(keyring_backend=keyring, runtime_root=tmp_path)
    assert refused.value.code == "HMAC_KEY_INVALID"
    assert "optimus-trust rotate-key" in refused.value.detail and "approve" in refused.value.detail
    assert str(raw) not in str(refused.value) and "length" not in refused.value.detail
    assert keyring._store[(_SERVICE, "hmac_integrity_key")] == raw  # nothing was replaced


@pytest.mark.parametrize("raw", list(_MALFORMED.values()), ids=list(_MALFORMED))
@pytest.mark.parametrize("command", ["inspect", "revoke", "approve", "run", "scoped-preflight"])
def test_cli_commands_refuse_a_malformed_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: object, command: str
) -> None:
    keyring = _KeyringModule()
    keyring._store[(_SERVICE, "hmac_integrity_key")] = raw
    workspace = _cli(tmp_path, monkeypatch, keyring)
    argv = {
        "approve": ["approve", "--mode", "durable"], "run": ["run", "--", "optimus-agent-not-spawned"],
    }.get(command, [command])
    monkeypatch.setattr(cli.subprocess, "run", lambda *_a, **_k: pytest.fail("nothing may be spawned"))

    code = cli.main(["--workspace-root", str(workspace), *argv])

    err = capsys.readouterr().err
    assert code != 0
    assert "HMAC_KEY_INVALID" in err and "rotate-key" in err
    assert keyring._store[(_SERVICE, "hmac_integrity_key")] == raw


@pytest.mark.parametrize("raw", list(_MALFORMED.values()), ids=list(_MALFORMED))
def test_rotate_key_repairs_a_malformed_key_then_revoke_works_and_old_approvals_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: object
) -> None:
    from optimus.acp.trusted_paths import resolve_workspace_security_state

    keyring = _KeyringModule()
    workspace = _cli(tmp_path, monkeypatch, keyring)
    digest = resolve_workspace_security_state(workspace).identity.digest
    before = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path / "rt")
    from optimus.acp.launch_approvals import build_approval_record

    old = build_approval_record(
        mode="durable", workspace_identity=resolve_workspace_security_state(workspace).identity, security_literals={},
        secret_fingerprints={}, monotonic_grants={}, model_observation=None, hmac_key=before.hmac_key,
    )
    before.write_durable(old)
    keyring._store[(_SERVICE, "hmac_integrity_key")] = raw  # the key entry is damaged

    assert cli.main(["--workspace-root", str(workspace), "rotate-key"]) == 0

    repaired = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path / "rt")
    assert keyring.get_password(_SERVICE, "hmac_integrity_key") not in (raw, None)
    with pytest.raises(ApprovalError) as stale:
        repaired.read_durable(digest)
    assert stale.value.code == "INTEGRITY_FAILURE"  # signed under the lost key: unauthenticated
    assert cli.main(["--workspace-root", str(workspace), "revoke"]) == 0
    assert keyring.get_password(_SERVICE, f"durable:{digest}") is None


def test_a_backend_read_failure_is_never_treated_as_a_malformed_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Unreadable(_KeyringModule):
        def get_password(self, service: str, key: str) -> str | None:
            if key == "hmac_integrity_key":
                raise RuntimeError("backend unavailable")
            return super().get_password(service, key)

    keyring = _Unreadable()
    keyring._store[(_SERVICE, "hmac_integrity_key")] = "!!!not-base64"
    workspace = _cli(tmp_path, monkeypatch, keyring)

    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path / "rt")
    assert refused.value.code == "APPROVAL_STORE_READ_FAILED"
    assert cli.main(["--workspace-root", str(workspace), "rotate-key"]) == 2  # no rotation on a read error
    assert "APPROVAL_STORE_READ_FAILED" in capsys.readouterr().err
    assert keyring._store[(_SERVICE, "hmac_integrity_key")] == "!!!not-base64"


def test_a_rotation_whose_read_back_differs_is_a_write_failure(tmp_path: Path) -> None:
    class _Drops(FakeKeyring):
        def set_password(self, service: str, key: str, value: str) -> None:
            if key != "hmac_integrity_key" or (service, key) not in self._store:
                super().set_password(service, key, value)

    keyring = _Drops()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    with pytest.raises(ApprovalError) as refused:
        store.rotate_hmac_key()
    assert refused.value.code == "APPROVAL_STORE_WRITE_FAILED"


def test_an_empty_key_entry_is_replaced_by_a_new_key_and_old_approvals_fail_closed(tmp_path: Path) -> None:
    """Existing behaviour, pinned (not changed by Bundle L): an empty entry reads as absent, so a store creates a new
    random key; nothing signed under the lost key verifies against it, so this fails closed."""
    keyring = FakeKeyring()
    first = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    record = _record(digest="a" * 64)
    from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY

    assert first.hmac_key != _HMAC_KEY
    signed = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=_HMAC_KEY)
    signed.write_durable(record)
    keyring._store[(_SERVICE, "hmac_integrity_key")] = ""

    fresh = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)

    assert keyring.get_password(_SERVICE, "hmac_integrity_key")  # a new key was written
    with pytest.raises(ApprovalError) as stale:
        fresh.read_durable("a" * 64)
    assert stale.value.code == "INTEGRITY_FAILURE"
