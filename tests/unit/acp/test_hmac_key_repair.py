"""#712: a malformed approvals signing key is refused, typed and value-free, by every reader; rotate-key repairs it.

Fake keyring only. One rule decides what a valid key entry is (a str equal to the URL-safe Base64 of 32 bytes); every
reader applies it through optimus_security.launch_manifest.decode_approval_key. rotate-key alone replaces a key it
cannot decode, and a backend read failure is never treated as a malformed key.
"""

from __future__ import annotations

import base64
import string
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from optimus.acp import __main__ as acp_main
from optimus.acp import launch_approval_cli as cli
from optimus.acp.launch_approvals import ApprovalError, KeyringApprovalStore, build_approval_record
from optimus.acp.trusted_paths import resolve_workspace_security_state
from optimus_security.launch_manifest import LaunchManifestError, decode_approval_key, read_manifest_hmac_key
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_launch_approvals_multipart import _SERVICE, _identity, _record
from tests.unit.acp.test_main_wiring import _authorize, _base_env, _side_effect_sinks

_ENTRY = "hmac_integrity_key"
_CANONICAL = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
_ALPHABET = string.ascii_uppercase + string.ascii_lowercase + string.digits + "-_"  # URL-safe Base64
# The last data character carries 2 unused bits; flipping one decodes to the same 32 bytes but is not canonical.
_TRAILING_BITS = _CANONICAL[:42] + _ALPHABET[_ALPHABET.index(_CANONICAL[42]) ^ 1] + "="
_MALFORMED: dict[str, object] = {
    "bad-base64": "!!!not-base64",
    "no-padding": _CANONICAL.rstrip("="),
    "wrong-length": "AAAA",
    "31-bytes": base64.urlsafe_b64encode(bytes(31)).decode("ascii"),  # also 44 characters
    "33-bytes": base64.urlsafe_b64encode(bytes(33)).decode("ascii"),  # also 44 characters
    "non-canonical-trailing-bits": _TRAILING_BITS,
    "extra-padding": _CANONICAL + "=",
    "non-ascii": chr(233) * 44,
    "trailing-newline": _CANONICAL + "\n",
    "standard-alphabet": base64.b64encode(bytes([251] * 32)).decode("ascii"),
    "int": 12345,
    "zero": 0,
    "list": [],
    "bytes": _CANONICAL.encode("ascii"),
}
_SHAPES = pytest.mark.parametrize("raw", list(_MALFORMED.values()), ids=list(_MALFORMED))


def _refusal_is_value_free(text: str, raw: object) -> None:
    assert "optimus-trust rotate-key" in text and "approve again" in text
    for leak in {str(raw), repr(raw)} - {"0", "[]", ""}:
        assert leak not in text
    assert "length" not in text


def _cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring: FakeKeyring) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setitem(sys.modules, "keyring", keyring)
    monkeypatch.setattr(cli, "_resolve_trusted_roots", lambda: SimpleNamespace(approval_runtime_root=tmp_path / "rt"))
    monkeypatch.setattr(cli, "_require_tty", lambda: None)
    monkeypatch.setattr(cli.subprocess, "run", lambda *_a, **_k: pytest.fail("nothing may be spawned"))
    return workspace


def _damaged(raw: object) -> FakeKeyring:
    keyring = FakeKeyring()
    keyring._store[(_SERVICE, _ENTRY)] = raw  # type: ignore[assignment]
    return keyring


# --- The one rule ---------------------------------------------------------------------------------------------------


def test_the_rule_accepts_exactly_what_optimus_writes() -> None:
    assert decode_approval_key(_CANONICAL) == bytes(range(32))
    for raw in (*_MALFORMED.values(), None, ""):
        assert decode_approval_key(raw) is None


# --- Every reader refuses a malformed key, typed and value-free, and replaces nothing ------------------------------


@_SHAPES
@pytest.mark.parametrize("opener", ["store", "existing-only"])
def test_every_store_open_refuses_a_malformed_key_and_names_the_fix(tmp_path: Path, raw: object, opener: str) -> None:
    keyring = _damaged(raw)
    open_store = KeyringApprovalStore.open_existing if opener == "existing-only" else KeyringApprovalStore
    with pytest.raises(ApprovalError) as refused:
        open_store(keyring_backend=keyring, runtime_root=tmp_path)
    assert refused.value.code == "HMAC_KEY_INVALID"
    _refusal_is_value_free(str(refused.value), raw)
    assert keyring._store[(_SERVICE, _ENTRY)] is raw  # nothing was replaced


@_SHAPES
@pytest.mark.parametrize("opener", ["store", "existing-only"])
def test_a_key_damaged_after_the_store_opens_is_refused_at_lookup(tmp_path: Path, raw: object, opener: str) -> None:
    # #712 item 4: the lookup's own locked reread applies the rule, not only the store open.
    keyring = _damaged(_CANONICAL)
    open_store = KeyringApprovalStore.open_existing if opener == "existing-only" else KeyringApprovalStore
    store = open_store(keyring_backend=keyring, runtime_root=tmp_path)
    keyring._store[(_SERVICE, _ENTRY)] = raw  # type: ignore[assignment]
    with pytest.raises(ApprovalError) as refused:
        store.lookup_durable(current_identity=_identity("a" * 64))
    assert refused.value.code == "HMAC_KEY_INVALID"
    _refusal_is_value_free(str(refused.value), raw)
    assert keyring._store[(_SERVICE, _ENTRY)] is raw  # nothing was replaced


@_SHAPES
def test_the_gateway_reader_refuses_a_malformed_key_and_names_the_fix(raw: object) -> None:
    with pytest.raises(LaunchManifestError) as refused:
        read_manifest_hmac_key(_damaged(raw))
    assert refused.value.code == "MANIFEST_KEY_INVALID"
    _refusal_is_value_free(str(refused.value), raw)
    assert refused.value.__cause__ is None


@_SHAPES
@pytest.mark.parametrize(
    "command", ["inspect", "revoke", "approve", "run", "scoped-preflight", "scoped-approve", "scoped-verify", "scoped-revoke"]
)
def test_cli_commands_refuse_a_malformed_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], raw: object, command: str
) -> None:
    keyring = _damaged(raw)
    workspace = _cli(tmp_path, monkeypatch, keyring)
    digest = resolve_workspace_security_state(workspace).identity.digest
    receipt = tmp_path / "receipt.json"
    receipt.write_text(
        '{"approval_id":"appr_'
        + "a" * 24
        + '","generation":null,"legacy_digest":"'
        + "b" * 64
        + '","part_digests":[],"record_digest":"'
        + "c" * 64
        + '","signature":"'
        + "d" * 64
        + '","workspace_digest":"'
        + digest
        + '"}',
        encoding="ascii",
    )
    argv = {
        "approve": ["approve", "--mode", "durable"],
        "run": ["run", "--", "optimus-agent-not-spawned"],
        "scoped-approve": ["scoped-approve", str(tmp_path / "new-receipt.json"), digest],
        "scoped-verify": ["scoped-verify", str(receipt), digest],
        "scoped-revoke": ["scoped-revoke", str(receipt)],
    }.get(command, [command])

    code = cli.main(["--workspace-root", str(workspace), *argv])

    err = capsys.readouterr().err
    assert code == 2
    assert "HMAC_KEY_INVALID" in err
    _refusal_is_value_free(err, raw)
    assert keyring._store[(_SERVICE, _ENTRY)] is raw


@_SHAPES
@pytest.mark.parametrize("durable", [False, True], ids=["launch", "scoped-child-launch"])
def test_the_agent_launch_refuses_a_malformed_key_before_any_side_effect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str], raw: object, durable: bool
) -> None:
    _authorize(monkeypatch, tmp_path, _base_env())
    acp_main.keyring._store[(_SERVICE, _ENTRY)] = raw
    sinks = _side_effect_sinks(monkeypatch)
    expected = ["--expected-durable-approval", f"appr_{'a' * 24}:{'b' * 64}"] if durable else []

    result = acp_main.main(["--workspace-root", str(tmp_path), "--no-auto-start", *expected])

    err = capsys.readouterr().err
    assert result == 2
    assert "HMAC_KEY_INVALID" in err
    _refusal_is_value_free(err, raw)
    assert not any(sinks.values())
    assert acp_main.keyring._store[(_SERVICE, _ENTRY)] is raw


# --- rotate-key repairs it; afterwards revoke works and old approvals are unauthenticated ---------------------------


@_SHAPES
def test_rotate_key_repairs_a_malformed_key_then_revoke_works_and_old_approvals_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw: object
) -> None:
    keyring = FakeKeyring()
    workspace = _cli(tmp_path, monkeypatch, keyring)
    identity = resolve_workspace_security_state(workspace).identity
    before = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path / "rt")
    before.write_durable(
        build_approval_record(
            mode="durable",
            workspace_identity=identity,
            security_literals={},
            secret_fingerprints={},
            monotonic_grants={},
            model_observation=None,
            hmac_key=before.hmac_key,
        )
    )
    keyring._store[(_SERVICE, _ENTRY)] = raw  # type: ignore[assignment]  # the key entry is damaged

    assert cli.main(["--workspace-root", str(workspace), "rotate-key"]) == 0

    assert decode_approval_key(keyring.get_password(_SERVICE, _ENTRY)) is not None
    repaired = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path / "rt")
    with pytest.raises(ApprovalError) as stale:
        repaired.read_durable(identity.digest)
    assert stale.value.code == "INTEGRITY_FAILURE"  # signed under the lost key: unauthenticated
    assert cli.main(["--workspace-root", str(workspace), "revoke"]) == 0
    assert keyring.get_password(_SERVICE, f"durable:{identity.digest}") is None


def test_a_backend_read_failure_is_never_treated_as_a_malformed_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Unreadable(FakeKeyring):
        def get_password(self, service: str, key: str) -> str | None:
            if key == _ENTRY:
                raise RuntimeError("backend unavailable")
            return super().get_password(service, key)

    keyring = _Unreadable()
    keyring._store[(_SERVICE, _ENTRY)] = "!!!not-base64"
    workspace = _cli(tmp_path, monkeypatch, keyring)

    for open_store in (KeyringApprovalStore, KeyringApprovalStore.open_existing):
        with pytest.raises(ApprovalError) as refused:
            open_store(keyring_backend=keyring, runtime_root=tmp_path / "rt")
        assert refused.value.code == "APPROVAL_STORE_READ_FAILED"
    with pytest.raises(LaunchManifestError) as gateway:
        read_manifest_hmac_key(keyring)
    assert gateway.value.code == "MANIFEST_KEY_UNAVAILABLE"
    assert gateway.value.__cause__ is None and gateway.value.__suppress_context__  # no backend message rides along
    assert cli.main(["--workspace-root", str(workspace), "rotate-key"]) == 2  # no rotation on a read error
    assert "APPROVAL_STORE_READ_FAILED" in capsys.readouterr().err
    assert keyring._store[(_SERVICE, _ENTRY)] == "!!!not-base64"


def test_a_rotation_whose_read_back_differs_is_an_unconfirmed_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class _Drops(FakeKeyring):
        def set_password(self, service: str, key: str, value: str) -> None:
            if key != _ENTRY or (service, key) not in self._store:
                super().set_password(service, key, value)

    keyring = _Drops()
    store = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)
    with pytest.raises(ApprovalError) as refused:
        store.rotate_hmac_key()
    assert refused.value.code == "APPROVAL_STORE_WRITE_FAILED"
    assert "not confirmed" in refused.value.detail
    workspace = _cli(tmp_path, monkeypatch, keyring)
    assert cli.main(["--workspace-root", str(workspace), "rotate-key"]) == 2
    assert "rotated" not in capsys.readouterr().out


# --- Absent and empty: unchanged first-run behaviour, pinned -------------------------------------------------------


@pytest.mark.parametrize("raw", [None, ""], ids=["absent", "empty"])
def test_an_absent_or_empty_entry_creates_a_key_and_old_approvals_fail_closed(tmp_path: Path, raw: str | None) -> None:
    from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY

    keyring = FakeKeyring()
    KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path, hmac_key=_HMAC_KEY).write_durable(_record())
    if raw is not None:
        keyring._store[(_SERVICE, _ENTRY)] = raw

    fresh = KeyringApprovalStore(keyring_backend=keyring, runtime_root=tmp_path)

    assert decode_approval_key(keyring.get_password(_SERVICE, _ENTRY)) == fresh.hmac_key
    with pytest.raises(ApprovalError) as stale:
        fresh.read_durable("a" * 64)
    assert stale.value.code == "INTEGRITY_FAILURE"


@pytest.mark.parametrize(("raw", "code"), [(None, "HMAC_KEY_MISSING"), ("", "HMAC_KEY_INVALID")], ids=["absent", "empty"])
def test_existing_only_readers_never_create_a_key(tmp_path: Path, raw: str | None, code: str) -> None:
    keyring = FakeKeyring() if raw is None else _damaged(raw)
    with pytest.raises(ApprovalError) as refused:
        KeyringApprovalStore.open_existing(keyring_backend=keyring, runtime_root=tmp_path)
    assert refused.value.code == code
    assert keyring._store.get((_SERVICE, _ENTRY)) == raw
    with pytest.raises(LaunchManifestError) as gateway:
        read_manifest_hmac_key(keyring)
    assert gateway.value.code == "MANIFEST_KEY_UNAVAILABLE"


def test_the_wrong_lengths_really_are_44_characters() -> None:
    """Guards the matrix: these are the shapes a text-length check would have let through (Codex code round 1, item 4)."""
    for name in ("31-bytes", "33-bytes", "non-canonical-trailing-bits"):
        assert len(_MALFORMED[name]) == len(_CANONICAL) == 44  # type: ignore[arg-type]
    assert base64.urlsafe_b64decode(_TRAILING_BITS) == bytes(range(32))


def test_a_gateway_refusal_names_the_repair(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from optimus_gateway import __main__ as gateway_main

    def refuse(_backend: object) -> bytes:
        raise LaunchManifestError(code="MANIFEST_KEY_INVALID", detail="run optimus-trust rotate-key, then approve again")

    monkeypatch.setattr(gateway_main, "read_manifest_hmac_key", refuse)
    monkeypatch.setenv("OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET", "shared-secret-value")  # pragma: allowlist secret - synthetic
    monkeypatch.setenv("OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY", "sk-or-test-key")  # pragma: allowlist secret - synthetic
    monkeypatch.setattr(gateway_main, "_keyring_module", FakeKeyring())
    code = gateway_main.main(["--bind-host", "127.0.0.1", "--port", "8765", "--manifest", "{}"])
    err = capsys.readouterr().err
    assert code == 2 and "MANIFEST_KEY_INVALID" in err and "rotate-key" in err
