"""#433 residual R1 (Bundle L): legacy approvals are no longer promoted, and revoke removes them.

Fake keyring only. Legacy (identity v2) approvals cannot match today's snapshot (they predate the model-registry
binding), so promotion is retired; revoke deletes the workspace's current legacy address with a confirming read, then
the v3 entry even when it cannot be authenticated.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from optimus.acp.launch_approvals import (
    ApprovalError,
    ApprovalMigrationProvenance,
    compute_record_hmac,
    serialize_approval_record,
)
from tests.unit.acp.test_launch_approvals_multipart import (
    _HMAC_KEY,
    _SERVICE,
    WindowsLimitKeyring,
    _fail_on,
    _identity,
    _legacy_record,
    _manifest,
    _part_keys,
    _record,
    _store,
)

_CURRENT = "d" * 64


def _seed_legacy(keyring: WindowsLimitKeyring, chars: int = 1200):
    legacy = _legacy_record(chars)
    keyring.set_password(_SERVICE, f"durable:{legacy.workspace_digest}", serialize_approval_record(legacy))
    return legacy


def _seed_migrated(tmp_path: Path, keyring: WindowsLimitKeyring, *, chars: int = 1500, source: str = "e" * 64):
    """A v3 record written by an earlier build's promotion: it carries authenticated provenance."""
    record = replace(
        _record(chars, digest=_CURRENT),
        migration_provenance=ApprovalMigrationProvenance(
            disposition="legacy_v2_to_v3",
            source_identity_format_version=2,
            source_workspace_digest=source,
            inherited_trust="pre_migration_assurance_not_upgraded",
        ),
    )
    record = replace(record, record_hmac=compute_record_hmac(record, hmac_key=_HMAC_KEY))
    _store(tmp_path, keyring).write_durable(record)
    return record


def _lookup(tmp_path: Path, keyring: WindowsLimitKeyring):
    return _store(tmp_path, keyring).lookup_durable(current_identity=_identity(_CURRENT))


def test_a_valid_legacy_approval_is_never_promoted(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    before = dict(keyring._store)

    lookup = _lookup(tmp_path, keyring)

    assert lookup.state == "legacy_reapproval_required" and lookup.record is None
    assert keyring._store == before  # nothing written, nothing deleted
    assert keyring.get_password(_SERVICE, f"durable:{legacy.workspace_digest}") is not None


def test_an_already_migrated_record_still_authorizes_and_reports_migrated(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    migrated = _seed_migrated(tmp_path, keyring)

    lookup = _lookup(tmp_path, keyring)

    assert lookup.state == "migrated" and lookup.record == migrated


def test_r1b_approve_then_revoke_removes_the_unmigrated_legacy_approval(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    _store(tmp_path, keyring).write_durable(_record(digest=_CURRENT))

    _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)

    assert keyring.keys() == set()
    assert _lookup(tmp_path, keyring).state == "legacy_reapproval_required"


def test_r1c_revoke_alone_removes_the_unmigrated_legacy_approval(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)

    _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)

    assert keyring.keys() == set()


@pytest.mark.parametrize("damage", ["inline-value", "manifest-hmac"])
def test_r1_revoking_an_unauthenticated_entry_removes_it_and_the_legacy_approval(tmp_path: Path, damage: str) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    _seed_migrated(tmp_path, keyring, source=legacy.workspace_digest)
    key = f"durable:{_CURRENT}"
    if damage == "manifest-hmac":
        manifest = _manifest(keyring, key)
        manifest["manifest_hmac"] = "0" * 64
        keyring.set_password(_SERVICE, key, json.dumps(manifest, sort_keys=True, separators=(",", ":")))
    else:
        for part in _part_keys(keyring, key):
            keyring.delete_password(_SERVICE, part)
        keyring.set_password(_SERVICE, key, '{"not":"a record"}')

    _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)

    assert keyring.keys() == set()
    assert _lookup(tmp_path, keyring).state == "legacy_reapproval_required"


def test_revoke_removes_both_the_provenance_source_and_the_current_legacy_address(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    old_source = _seed_legacy(keyring)  # the address the record was migrated from
    current_legacy = replace(_legacy_record(1100, legacy_digest="b" * 64))
    current_legacy = replace(current_legacy, record_hmac=compute_record_hmac(current_legacy, hmac_key=_HMAC_KEY))
    keyring.set_password(_SERVICE, f"durable:{'b' * 64}", serialize_approval_record(current_legacy))
    _seed_migrated(tmp_path, keyring, source=old_source.workspace_digest)

    _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest="b" * 64)

    assert keyring.keys() == set()


def test_revoke_after_key_rotation_removes_the_stale_legacy_entry(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    store = _store(tmp_path, keyring)
    store.rotate_hmac_key()

    store.revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)

    assert keyring.get_password(_SERVICE, f"durable:{legacy.workspace_digest}") is None


def test_a_legacy_delete_that_fails_leaves_the_v3_record_and_reports_it(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    record = _record(digest=_CURRENT)
    _store(tmp_path, keyring).write_durable(record)
    legacy_key = f"durable:{legacy.workspace_digest}"
    _fail_on(keyring, "delete", lambda k: k == legacy_key, error=RuntimeError("backend refused"))

    with pytest.raises(ApprovalError) as refused:
        _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)

    keyring.hook = None
    assert refused.value.code == "DELETION_FAILED"
    assert _store(tmp_path, keyring).read_durable(_CURRENT) == record  # still active: revoke again


def test_a_read_failure_is_not_damage_and_deletes_nothing(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    _store(tmp_path, keyring).write_durable(_record(digest=_CURRENT))
    before = dict(keyring._store)
    _fail_on(keyring, "get", lambda k: k == f"durable:{_CURRENT}", error=RuntimeError("backend unavailable"))

    with pytest.raises(ApprovalError) as refused:
        _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)

    keyring.hook = None
    assert refused.value.code == "APPROVAL_STORE_READ_FAILED"
    assert keyring._store == before


def test_presence_check_reports_an_entry_it_cannot_authenticate(tmp_path: Path) -> None:
    keyring = WindowsLimitKeyring()
    keyring.set_password(_SERVICE, f"durable:{'c' * 64}", "not json")
    store = _store(tmp_path, keyring)
    assert store.durable_entry_present("c" * 64) is True
    assert store.durable_entry_present("9" * 64) is False


# --- CLI ------------------------------------------------------------------------------------------------------------


def _cli_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, keyring: WindowsLimitKeyring):
    from optimus.acp import launch_approval_cli as cli

    store = _store(tmp_path, keyring)
    monkeypatch.setattr(cli, "_require_tty", lambda: None)
    monkeypatch.setattr(cli, "_resolve_store", lambda _workspace, **_kw: (store, tmp_path / "approval-runtime"))
    return cli, store


def test_cli_revoke_deletes_the_legacy_address_the_workspace_resolves_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from optimus.acp.trusted_paths import resolve_workspace_security_state

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = resolve_workspace_security_state(workspace)
    keyring = WindowsLimitKeyring()
    legacy = _legacy_record(1200, legacy_digest=state.legacy_v2_digest)
    keyring.set_password(_SERVICE, f"durable:{state.legacy_v2_digest}", serialize_approval_record(legacy))
    cli, _ = _cli_store(tmp_path, monkeypatch, keyring)

    assert cli._cmd_revoke(workspace) == 0

    assert keyring.keys() == set()
    assert "revoked" in capsys.readouterr().out


def test_cli_revoke_deletes_nothing_when_the_workspace_does_not_resolve(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from optimus.acp.trusted_paths import TrustedPathError

    keyring = WindowsLimitKeyring()
    _seed_legacy(keyring)
    before = dict(keyring._store)
    cli, _ = _cli_store(tmp_path, monkeypatch, keyring)

    def unresolved(_path: Path):
        raise TrustedPathError(code="WORKSPACE_IDENTITY_UNAVAILABLE", detail="git context unavailable")

    monkeypatch.setattr(cli, "resolve_workspace_security_state", unresolved)
    monkeypatch.setattr(cli, "_resolve_store", lambda *_a, **_k: pytest.fail("the store must not open first"))
    with pytest.raises(TrustedPathError):
        cli._cmd_revoke(tmp_path)
    assert keyring._store == before
    assert "revoked" not in capsys.readouterr().out


def test_cli_inspect_says_a_legacy_entry_no_longer_authorizes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from optimus.acp.trusted_paths import resolve_workspace_security_state

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    state = resolve_workspace_security_state(workspace)
    keyring = WindowsLimitKeyring()
    keyring.set_password(_SERVICE, f"durable:{state.legacy_v2_digest}", "stale entry")
    cli, _ = _cli_store(tmp_path, monkeypatch, keyring)

    assert cli._cmd_inspect(workspace) == 1

    out = capsys.readouterr().out
    assert "no longer authorizes" in out and "optimus-trust revoke" in out and "approve --mode durable" in out
    assert "stale entry" not in out


def _mistyped(field: str) -> str:
    data = json.loads(serialize_approval_record(_record(digest=_CURRENT)))
    data[field] = {"record_hmac": 12345, "security_literals": {"OPTIMUS_AGENT_MODEL": 5}, "approval_id": ["x"]}[field]
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


@pytest.mark.parametrize("field", ["record_hmac", "security_literals", "approval_id"])
def test_a_well_formed_record_with_mistyped_fields_is_typed_corruption_and_revoke_removes_it(
    tmp_path: Path, field: str
) -> None:
    keyring = WindowsLimitKeyring()
    legacy = _seed_legacy(keyring)
    keyring.set_password(_SERVICE, f"durable:{_CURRENT}", _mistyped(field))

    with pytest.raises(ApprovalError) as refused:
        _store(tmp_path, keyring).read_durable(_CURRENT)
    assert refused.value.code == "RECORD_CORRUPT"

    _store(tmp_path, keyring).revoke_workspace(_CURRENT, legacy_digest=legacy.workspace_digest)
    assert keyring.keys() == set()
