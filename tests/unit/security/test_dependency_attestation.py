"""Plan 12.17 Task 2, control L1: the versioned identity challenge, the request authenticator and the manifest literal."""

from __future__ import annotations

import json

import pytest

from optimus_security import dependency_attestation as da
from optimus_security import gateway_identity as gi
from optimus_security import launch_manifest as lm

KEY = b"r" * 32
DIGEST = "d" * 64


def _served(**kwargs: object) -> da.ServedAttestation:
    return da.ServedAttestation.compose(digest=DIGEST, projection="{}", hmac_key=KEY, **kwargs)  # type: ignore[arg-type]


def test_the_legacy_request_is_not_a_versioned_request_and_vice_versa() -> None:
    nonce = gi.new_nonce()
    assert gi.parse_request(gi.build_request(nonce)) == nonce
    assert da.parse_request(gi.build_request(nonce)) is None
    assert gi.parse_request(da.build_request(nonce)) is None  # an old Gateway answers the versioned request with 400
    assert da.parse_request(da.build_request(nonce)) == nonce
    assert da.parse_request(json.dumps({"schema": da.SCHEMA, "nonce": nonce, "x": 1}).encode()) is None
    assert da.parse_request(json.dumps({"schema": gi.SCHEMA, "nonce": nonce}).encode()) is None


def test_a_versioned_reply_proves_the_policy_and_incarnation_for_this_nonce() -> None:
    served = _served()
    nonce = gi.new_nonce()
    attested = da.read_reply(served.reply(nonce), nonce=nonce, hmac_key=KEY)
    assert attested == da.Attestation(DIGEST, da.policy_fingerprint("{}", KEY), served.incarnation)


@pytest.mark.parametrize("field", ["digest", "dependency_policy", "incarnation"])
def test_a_changed_reply_field_fails_its_proof(field: str) -> None:
    nonce = gi.new_nonce()
    reply = _served().reply(nonce)
    reply[field] = ("e" * 32) if field == "incarnation" else ("e" * 64)
    with pytest.raises(gi.IdentityReplyError, match="proof"):
        da.read_reply(reply, nonce=nonce, hmac_key=KEY)


def test_a_replayed_reply_or_another_key_fails() -> None:
    nonce = gi.new_nonce()
    reply = _served().reply(nonce)
    with pytest.raises(gi.IdentityReplyError):
        da.read_reply(reply, nonce=gi.new_nonce(), hmac_key=KEY)
    with pytest.raises(gi.IdentityReplyError):
        da.read_reply(reply, nonce=nonce, hmac_key=b"o" * 32)
    with pytest.raises(gi.IdentityReplyError, match="shape"):
        da.read_reply({**reply, "fields": {}}, nonce=nonce, hmac_key=KEY)


def test_each_gateway_process_has_its_own_incarnation() -> None:
    assert _served().incarnation != _served().incarnation


def test_keys_stay_out_of_the_repr() -> None:
    served = _served()
    assert served.proof_key.hex() not in repr(served) and served.request_key.hex() not in repr(served)
    assert "request_key" not in repr(served)


def _proof(served: da.ServedAttestation, raw: bytes, route: str = "/v1/tools/dependency/maven", **override: str) -> str:
    values = {"policy": served.dependency_policy, "digest": served.digest, "incarnation": served.incarnation, "route": route}
    values.update(override)
    return da.sign_request(key=da.request_key(KEY), raw_body=raw, **values)


def test_the_authenticator_binds_every_input() -> None:
    served = _served()
    raw = b'{"action":"open"}'
    assert served.authentic(route="/v1/tools/dependency/maven", raw_body=raw, proof_header=_proof(served, raw))
    assert not served.authentic(route="/v1/tools/dependency/maven", raw_body=raw + b" ", proof_header=_proof(served, raw))
    assert not served.authentic(route="/v1/tools/dependency/advisory", raw_body=raw, proof_header=_proof(served, raw))
    for override in ({"policy": "f" * 64}, {"digest": "f" * 64}, {"incarnation": "f" * 32}):
        # The Gateway recomputes from what it serves: a proof over claimed values never matches.
        assert not served.authentic(route="/v1/tools/dependency/maven", raw_body=raw, proof_header=_proof(served, raw, **override))
    other_key = da.sign_request(
        key=da.request_key(b"o" * 32),
        policy=served.dependency_policy,
        digest=DIGEST,
        incarnation=served.incarnation,
        route="/x",
        raw_body=raw,
    )
    assert not served.authentic(route="/x", raw_body=raw, proof_header=other_key)
    for header in (None, "", "v2." + _proof(served, raw)[3:], _proof(served, raw)[3:]):
        assert not served.authentic(route="/v1/tools/dependency/maven", raw_body=raw, proof_header=header)


def test_the_request_key_and_the_reply_proof_key_differ_from_the_root_and_each_other() -> None:
    assert len({KEY, da.request_key(KEY), gi.proof_key(KEY)}) == 3


def test_pinning_needs_both_the_identity_and_this_incarnation() -> None:
    served = _served()
    assert served.pinned(identity_header=DIGEST, incarnation_header=served.incarnation)
    assert not served.pinned(identity_header=None, incarnation_header=served.incarnation)
    assert not served.pinned(identity_header=DIGEST, incarnation_header=None)
    assert not served.pinned(identity_header=DIGEST, incarnation_header="0" * 32)
    assert not served.pinned(identity_header="0" * 64, incarnation_header=served.incarnation)


def _manifest(**literal: str | None) -> str:
    manifest = lm.build_gateway_child_manifest(
        workspace_digest="w",
        security_snapshot_digest="s",
        provider="openrouter",
        base_url=None,
        bind_host="127.0.0.1",
        bind_port=1,
        provider_api_key="pk",  # pragma: allowlist secret - synthetic test fixture
        shared_secret="ss",  # pragma: allowlist secret - synthetic test fixture
        hmac_key=KEY,
        policy_version="v",
        **literal,  # type: ignore[arg-type]
    )
    return lm.serialize_gateway_child_manifest(manifest)


def _verify(serialized: str, **literal: str | None) -> lm.GatewayChildManifest:
    return lm.verify_gateway_child_manifest(
        serialized,
        hmac_key=KEY,
        provider="openrouter",
        base_url=None,
        provider_api_key="pk",  # pragma: allowlist secret - synthetic test fixture
        shared_secret="ss",  # pragma: allowlist secret - synthetic test fixture
        bind_host="127.0.0.1",
        bind_port=1,
        **literal,  # type: ignore[arg-type]
    )


def test_a_manifest_without_the_literal_keeps_its_version_and_field_set() -> None:
    data = json.loads(_manifest())
    assert data["schema_version"] == lm.MANIFEST_SCHEMA_VERSION and "dependency_policy" not in data
    assert _verify(_manifest()).dependency_policy is None


def test_the_literal_is_signed_versioned_and_must_match_exactly() -> None:
    fingerprint = da.policy_fingerprint('{"v":1}', KEY)
    serialized = _manifest(dependency_policy=fingerprint)
    data = json.loads(serialized)
    assert data["schema_version"] == lm.MANIFEST_SCHEMA_VERSION + lm.MANIFEST_DEPENDENCY_POLICY_VERSION_OFFSET
    assert '{"v":1}' not in serialized  # the projection never travels on the command line
    assert _verify(serialized, dependency_policy=fingerprint).dependency_policy == fingerprint
    for gateway_side in (None, da.policy_fingerprint('{"v":2}', KEY)):
        with pytest.raises(lm.LaunchManifestError, match="MANIFEST_DEPENDENCY_POLICY_MISMATCH"):
            _verify(serialized, dependency_policy=gateway_side)
    with pytest.raises(lm.LaunchManifestError, match="MANIFEST_DEPENDENCY_POLICY_MISMATCH"):
        _verify(_manifest(), dependency_policy=fingerprint)  # an enabled Gateway the launch did not sign refuses to start


def test_the_literal_cannot_be_added_without_the_version() -> None:
    data = json.loads(_manifest())
    data["dependency_policy"] = "x"
    with pytest.raises(lm.LaunchManifestError, match="MANIFEST_CORRUPT"):
        _verify(json.dumps(data), dependency_policy="x")


def test_offsets_combine_without_collision() -> None:
    offsets = [
        lm.MANIFEST_ACCOUNTING_VERSION_OFFSET,
        lm.MANIFEST_MEMORY_INDEX_VERSION_OFFSET,
        lm.MANIFEST_MEMORY_STORE_VERSION_OFFSET,
        lm.MANIFEST_DEPENDENCY_POLICY_VERSION_OFFSET,
    ]
    sums = {sum(o for i, o in enumerate(offsets) if mask >> i & 1) for mask in range(16)}
    assert len(sums) == 16
    bases = (lm.MANIFEST_SCHEMA_VERSION, lm.MANIFEST_REGISTRY_SCHEMA_VERSION, lm.MANIFEST_STAGE_C_SCHEMA_VERSION)
    assert len({base + offset for base in bases for offset in sums}) == 48
