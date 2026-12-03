"""Bundle L (Codex code round 2, finding 1): every malformed stored value ends in a typed refusal, and never blocks revoke.

Fake keyring and synthetic values only. Each case is a value another writer (or damage) could leave in the approvals
keyring service. Before this change several escaped as RecursionError, OverflowError, TypeError or UnicodeEncodeError.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from optimus.acp.launch_approvals import ApprovalError, DurableWriteIntent, serialize_approval_record
from tests.unit.acp.test_launch_approvals import FakeKeyring
from tests.unit.acp.test_launch_approvals_multipart import _SERVICE, _record, _store

_KEY = "durable:" + "d" * 64
_BASE = json.loads(serialize_approval_record(_record(digest="d" * 64)))


def _mutated(**fields: object) -> str:
    return json.dumps({**_BASE, **fields}, sort_keys=True, separators=(",", ":"))


def _replaced(old: str, new: str) -> str:
    raw = _mutated()
    assert old in raw
    return raw.replace(old, new, 1)


_RECORD_CASES = {
    "non-ascii-record-hmac": _mutated(record_hmac=chr(233) * 64),
    "short-record-hmac": _mutated(record_hmac="ab"),
    "schema-version-infinite": _replaced('"schema_version":2', '"schema_version":1e400'),
    "schema-version-nan": _replaced('"schema_version":2', '"schema_version":NaN'),
    "schema-version-float": _mutated(schema_version=2.0),
    "schema-version-bool": _mutated(schema_version=True),
    "schema-version-huge": _replaced('"schema_version":2', '"schema_version":' + "9" * 5000),
    "schema-version-negative": _mutated(schema_version=-2),
    "schema-version-string": _mutated(schema_version="2"),
    "identity-version-infinite": _replaced('"identity_format_version":3', '"identity_format_version":1e400'),
    "identity-version-string": _mutated(identity_format_version="3"),
    "deeply-nested-root": "[" * 100000 + "]" * 100000,
    "deeply-nested-field": _replaced('"model_observation":null', '"model_observation":' + "[" * 50000 + "]" * 50000),
    "list-root": "[1,2]",
    "literals-list": _mutated(security_literals=["a"]),
    "literal-nested-object": _mutated(security_literals={"A": {"b": 1}}),
    "literal-int": _mutated(security_literals={"A": 5}),
    "fingerprint-float": _mutated(secret_fingerprints={"A": 1.5}),
    "lone-surrogate": _replaced('"creator_identity":"', '"creator_identity":"\\ud800'),
    "created-at-int": _mutated(created_at=5),
    "created-at-not-a-date": _mutated(created_at="not a date"),
    "consumed-string": _mutated(consumed="yes"),
    "provenance-list": _mutated(migration_provenance=[1]),
    "provenance-types": _mutated(
        migration_provenance={
            "disposition": 1,
            "source_identity_format_version": "2",
            "source_workspace_digest": 5,
            "inherited_trust": None,
        }
    ),
    "mode-int": _mutated(mode=1),
    "grant-value-int": _mutated(monotonic_grants={"A": 5}),
    "manifest-deeply-nested": '{"approval_parts":' + "[" * 50000 + "]" * 50000 + "}",
}


@pytest.mark.parametrize("raw", list(_RECORD_CASES.values()), ids=list(_RECORD_CASES))
def test_a_malformed_durable_entry_is_a_typed_refusal_and_revoke_removes_it(tmp_path: Path, raw: str) -> None:
    keyring = FakeKeyring()
    keyring.set_password(_SERVICE, _KEY, raw)
    store = _store(tmp_path, keyring)

    with pytest.raises(ApprovalError) as refused:
        store.read_durable("d" * 64)
    assert refused.value.code in {"RECORD_CORRUPT", "INTEGRITY_FAILURE"}

    store.revoke_workspace("d" * 64, legacy_digest="0" * 64)
    assert keyring.get_password(_SERVICE, _KEY) is None


def test_a_non_ascii_part_is_typed_corruption(tmp_path: Path) -> None:
    from tests.unit.acp.test_launch_approvals_multipart import _manifest

    keyring = FakeKeyring()  # the Windows-limit fake cannot even store a lone surrogate
    record = _record(2000, digest="d" * 64)
    store = _store(tmp_path, keyring)
    store.write_durable(record)
    generation = _manifest(keyring, _KEY)["generation"]
    keyring.set_password(_SERVICE, f"{_KEY}#{generation}:0", chr(0xD800) * 10)

    with pytest.raises(ApprovalError) as refused:
        store.read_durable("d" * 64)
    assert refused.value.code == "RECORD_CORRUPT"


_GRANT = {
    "grant_id": "g",
    "workspace_digest": "w",
    "approval_id": "a",
    "launch_session_id": "s",
    "expires_at": "2030-01-01T00:00:00+00:00",
    "record_hmac": "0" * 64,
}
_GRANT_CASES = {
    "list-root": "[1]",
    "deeply-nested": "[" * 50000 + "]" * 50000,
    "record-hmac-int": json.dumps({**_GRANT, "record_hmac": 5}),
    "record-hmac-non-ascii": json.dumps({**_GRANT, "record_hmac": chr(233) * 64}),
    "expires-at-int": json.dumps({**_GRANT, "expires_at": 5}),
    "session-id-list": json.dumps({**_GRANT, "launch_session_id": ["s"]}),
}


@pytest.mark.parametrize("raw", list(_GRANT_CASES.values()), ids=list(_GRANT_CASES))
def test_a_malformed_diagnostic_grant_is_grant_corrupt(tmp_path: Path, raw: str) -> None:
    keyring = FakeKeyring()
    keyring.set_password(_SERVICE, "grant:g", raw)

    with pytest.raises(ApprovalError) as refused:
        _store(tmp_path, keyring).consume_diagnostic_grant("g", "s")
    assert refused.value.code == "GRANT_CORRUPT"


@pytest.mark.parametrize("body", ["[" * 2000 + "]" * 2000, "[1,2,3,4,5,6,7]", '"x"', "1e400"])
def test_a_malformed_scoped_receipt_is_intent_invalid(tmp_path: Path, body: str) -> None:
    path = tmp_path / "receipt.json"
    path.write_text(body)
    with pytest.raises(ApprovalError) as refused:
        DurableWriteIntent.read(path)
    assert refused.value.code == "APPROVAL_INTENT_INVALID"


# --- Codex verification item 1a: exact revoke hashes stored text; 1b: naive expiries ------------------------------


@pytest.mark.parametrize("where", ["part", "inline-extra-field"])
def test_exact_revoke_of_a_value_holding_a_lone_surrogate_is_a_typed_refusal(tmp_path: Path, where: str) -> None:
    from tests.unit.acp.test_launch_approvals_multipart import WindowsLimitKeyring, _manifest

    keyring = FakeKeyring() if where == "part" else WindowsLimitKeyring()
    store = _store(tmp_path, keyring)
    record = _record(6000 if where == "part" else 1000, digest="a" * 64)
    intent = store.publish_durable_if_absent(record, "b" * 64, lambda _intent: None)
    key = "durable:" + "a" * 64
    if where == "part":
        part = f"{key}#{_manifest(keyring, key)['generation']}:2"
        keyring.set_password(_SERVICE, part, chr(0xD800) + keyring.get_password(_SERVICE, part)[1:])
    else:  # an unauthenticated extra field: the record still verifies, but the stored text is not canonical
        keyring._store[(_SERVICE, key)] = keyring.get_password(_SERVICE, key)[:-1] + ',"x":"' + chr(0xD800) + '"}'

    with pytest.raises(ApprovalError) as refused:
        store.revoke_exact_durable(intent)
    assert refused.value.code in {"APPROVAL_PART_CONFLICT", "APPROVAL_RECORD_MISMATCH", "RECORD_CORRUPT"}


def test_a_signed_one_shot_with_a_naive_expiry_is_record_corrupt(tmp_path: Path) -> None:
    from dataclasses import replace

    from optimus.acp.launch_approvals import compute_record_hmac
    from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY

    keyring = FakeKeyring()
    store = _store(tmp_path, keyring)
    record = _record(mode="one-shot")
    naive = replace(record, expires_at=record.expires_at.replace(tzinfo=None))
    naive = replace(naive, record_hmac=compute_record_hmac(naive, hmac_key=_HMAC_KEY))
    keyring.set_password(_SERVICE, "oneshot:p996_naive", serialize_approval_record(naive))

    with pytest.raises(ApprovalError) as refused:
        store.consume_one_shot("p996_naive", record.security_snapshot_digest)
    assert refused.value.code == "RECORD_CORRUPT"


def test_a_signed_grant_with_a_naive_expiry_is_grant_corrupt(tmp_path: Path) -> None:
    from datetime import datetime, timedelta

    from optimus.acp.launch_approvals import DiagnosticGrant, compute_grant_hmac
    from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY

    keyring = FakeKeyring()
    store = _store(tmp_path, keyring)
    grant = DiagnosticGrant("g", "w", "a", "s", datetime.now() + timedelta(minutes=5), "")  # noqa: DTZ005 - the defect
    from dataclasses import replace

    store.write_diagnostic_grant(replace(grant, record_hmac=compute_grant_hmac(grant, hmac_key=_HMAC_KEY)))

    with pytest.raises(ApprovalError) as refused:
        store.consume_diagnostic_grant("g", "s")
    assert refused.value.code == "GRANT_CORRUPT"


def test_a_durable_record_with_a_naive_created_at_still_round_trips(tmp_path: Path) -> None:
    """Codex re-verify item 1b: only an expiry must carry a UTC offset (it is compared with now()); created_at is not
    compared, and build_approval_record accepts a naive override_created_at, so such a record must still publish."""
    from datetime import datetime

    from optimus.acp.launch_approvals import build_approval_record
    from tests.unit.acp.test_launch_approvals_multipart import _HMAC_KEY, _identity

    record = build_approval_record(
        mode="durable",
        workspace_identity=_identity("a" * 64),
        security_literals={},
        secret_fingerprints={},
        monotonic_grants={},
        model_observation=None,
        hmac_key=_HMAC_KEY,
        override_created_at=datetime(2026, 11, 29, 12, 0, 0),  # noqa: DTZ001 - the case under test
    )
    store = _store(tmp_path, FakeKeyring())
    store.write_durable(record)
    assert store.read_durable("a" * 64) == record
