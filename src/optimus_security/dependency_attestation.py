"""Dependency launch proof: the versioned identity challenge and the per-request authenticator (Plan 12.17; L1, T1).

The #465 identity (`gateway_identity`) stays byte-identical for legacy callers: its request is exactly ``{"nonce"}`` and
its reply has five keys. A dependency-capable host asks a second, versioned question on the same route,
``{"schema": "optimus.gateway_identity.v2", "nonce"}``, and the reply adds what the legacy identity cannot say:

- ``dependency_policy``: a keyed fingerprint of the Gateway's normalized dependency policy (`dependency_policy`). The same
  fingerprint is the signed manifest literal, so the projection itself never travels on a command line.
- ``incarnation``: drawn once when this Gateway process starts. A replacement with an identical configuration has another
  one, so requests pinned to the old process cannot be served by the new one.

An old Gateway answers the versioned request with 400 and an old host never sends it, so either pairing keeps legacy
attachment and leaves dependency dispatch off.

Every dependency request carries an authenticator keyed by a purpose-specific key derived from the approval store's
key. It binds the policy fingerprint, the approved identity, the incarnation, the route and the SHA-256 of the exact raw
body, which holds the run identity and the signed deadlines. The Gateway recomputes it from what it serves, never from
what the request says. Keys stay out of every repr.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from optimus_security.dependency_policy import DependencyPolicy, PolicyOff, parse_policy
from optimus_security.gateway_identity import IdentityReplyError, proof_key

SCHEMA = "optimus.gateway_identity.v2"
INCARNATION_HEADER = "X-Optimus-Gateway-Incarnation"
PROOF_HEADER = "X-Optimus-Dependency-Proof"
_PROOF_PREFIX = "v1."

_POLICY_DOMAIN = b"p1217-dependency-policy-v1"
_REQUEST_KEY_DOMAIN = b"p1217-dependency-request-key-v1"
_REPLY_DOMAIN = b"p1217-gateway-identity-v2-proof-v1"
_REQUEST_DOMAIN = b"p1217-dependency-request-v1"
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_REPLY_KEYS = frozenset({"schema", "nonce", "digest", "dependency_policy", "incarnation", "proof"})


def _mac(key: bytes, domain: bytes, *parts: str) -> str:
    return hmac.new(key, domain + b"".join(b"\x00" + part.encode("utf-8") for part in parts), hashlib.sha256).hexdigest()


def policy_fingerprint(projection: str, hmac_key: bytes) -> str:
    """The keyed fingerprint of a policy projection (`DependencyPolicy.projection` or the literal ``off``)."""
    return _mac(hmac_key, _POLICY_DOMAIN, projection)


def request_key(hmac_key: bytes) -> bytes:
    """What both sides keep to sign and check dependency requests: derived, so neither handler holds the root key."""
    return hmac.new(hmac_key, _REQUEST_KEY_DOMAIN, hashlib.sha256).digest()


def new_incarnation() -> str:
    return secrets.token_hex(16)


def build_request(nonce: str) -> bytes:
    return json.dumps({"nonce": nonce, "schema": SCHEMA}, sort_keys=True, separators=(",", ":")).encode("ascii")


def parse_request(raw: bytes) -> str | None:
    """The nonce of exactly this contract's versioned request, or None."""
    try:
        body = json.loads(raw)
    except ValueError, UnicodeDecodeError:
        return None
    if not isinstance(body, dict) or set(body) != {"nonce", "schema"} or body["schema"] != SCHEMA:
        return None
    nonce = body["nonce"]
    return nonce if isinstance(nonce, str) and _HEX32.fullmatch(nonce) else None


def _request_mac(key: bytes, *, policy: str, digest: str, incarnation: str, route: str, raw_body: bytes) -> str:
    return _mac(key, _REQUEST_DOMAIN, policy, digest, incarnation, route, hashlib.sha256(raw_body).hexdigest())


def sign_request(*, key: bytes, policy: str, digest: str, incarnation: str, route: str, raw_body: bytes) -> str:
    """The proof header value for these exact body bytes."""
    return _PROOF_PREFIX + _request_mac(key, policy=policy, digest=digest, incarnation=incarnation, route=route, raw_body=raw_body)


@dataclass(frozen=True)
class Attestation:
    """What a verified versioned reply proves for one challenge."""

    digest: str
    dependency_policy: str
    incarnation: str


@dataclass(frozen=True)
class ServedAttestation:
    """What a Gateway serves, composed at startup from its verified manifest values. Keys never appear in a repr."""

    digest: str
    dependency_policy: str
    incarnation: str
    proof_key: bytes
    request_key: bytes

    @classmethod
    def compose(cls, *, digest: str, projection: str, hmac_key: bytes, incarnation: str | None = None) -> ServedAttestation:
        return cls(
            digest=digest,
            dependency_policy=policy_fingerprint(projection, hmac_key),
            incarnation=incarnation or new_incarnation(),
            proof_key=proof_key(hmac_key),
            request_key=request_key(hmac_key),
        )

    def __repr__(self) -> str:
        return f"ServedAttestation(digest={self.digest!r}, incarnation={self.incarnation!r})"

    def reply(self, nonce: str) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "nonce": nonce,
            "digest": self.digest,
            "dependency_policy": self.dependency_policy,
            "incarnation": self.incarnation,
            "proof": _mac(self.proof_key, _REPLY_DOMAIN, nonce, self.digest, self.dependency_policy, self.incarnation),
        }

    def pinned(self, *, identity_header: str | None, incarnation_header: str | None) -> bool:
        """Whether a request names this Gateway's identity and this process. Checked before any body byte is read."""
        return (
            identity_header is not None
            and incarnation_header is not None
            and secrets.compare_digest(identity_header.encode("utf-8", "replace"), self.digest.encode("ascii"))
            and secrets.compare_digest(incarnation_header.encode("utf-8", "replace"), self.incarnation.encode("ascii"))
        )

    def authentic(self, *, route: str, raw_body: bytes, proof_header: str | None) -> bool:
        """Whether the proof matches these exact bytes under what this Gateway serves (never what the request claims)."""
        if proof_header is None or not proof_header.startswith(_PROOF_PREFIX):
            return False
        expected = _request_mac(
            self.request_key,
            policy=self.dependency_policy,
            digest=self.digest,
            incarnation=self.incarnation,
            route=route,
            raw_body=raw_body,
        )
        return secrets.compare_digest(proof_header[len(_PROOF_PREFIX) :].encode("utf-8", "replace"), expected.encode("ascii"))


def read_reply(reply: Any, *, nonce: str, hmac_key: bytes) -> Attestation:
    """What a versioned reply proves for this nonce, or `IdentityReplyError`. Strict: any other shape is unsupported."""
    return _verified_reply(reply, nonce=nonce, reply_key=proof_key(hmac_key))


def _verified_reply(reply: Any, *, nonce: str, reply_key: bytes) -> Attestation:
    if not isinstance(reply, dict) or set(reply) != _REPLY_KEYS:
        raise IdentityReplyError("shape")
    if reply["schema"] != SCHEMA or reply["nonce"] != nonce:
        raise IdentityReplyError("nonce")
    digest, policy, incarnation, proof = reply["digest"], reply["dependency_policy"], reply["incarnation"], reply["proof"]
    if not all(isinstance(value, str) and _HEX64.fullmatch(value) for value in (digest, policy, proof)):
        raise IdentityReplyError("fields")
    if not isinstance(incarnation, str) or not _HEX32.fullmatch(incarnation):
        raise IdentityReplyError("fields")
    expected = _mac(reply_key, _REPLY_DOMAIN, nonce, digest, policy, incarnation)
    if not hmac.compare_digest(proof, expected):
        raise IdentityReplyError("proof")
    return Attestation(digest=digest, dependency_policy=policy, incarnation=incarnation)


def manifest_literal(environ: Mapping[str, str], hmac_key: bytes) -> str | None:
    """What a launcher signs into the Gateway child's manifest: the keyed policy fingerprint, or None when the surface is
    off. Computed from the same tool environment the child receives, so the Gateway's own fingerprint must match it."""
    policy = parse_policy(environ)
    return None if isinstance(policy, PolicyOff) else policy_fingerprint(policy.projection(), hmac_key)


def format_utc(epoch_ms: int) -> str:
    """The signed time form both sides use: UTC, millisecond precision."""
    moment = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{epoch_ms % 1000:03d}Z"


@dataclass(frozen=True)
class LaunchBinding:
    """What the ACP host's launch knows about the Gateway it composed, handed in-process to the dependency client (never
    through the environment): the expected identity, the approved policy and its fingerprint, and the two derived keys.
    The root key is not kept. Keys never appear in a repr."""

    identity_digest: str
    policy: DependencyPolicy
    dependency_policy: str
    reply_key: bytes
    request_key: bytes

    @classmethod
    def compose(cls, *, identity_digest: str, policy: DependencyPolicy, hmac_key: bytes) -> LaunchBinding:
        return cls(
            identity_digest=identity_digest,
            policy=policy,
            dependency_policy=policy_fingerprint(policy.projection(), hmac_key),
            reply_key=proof_key(hmac_key),
            request_key=request_key(hmac_key),
        )

    def __repr__(self) -> str:
        return f"LaunchBinding(identity_digest={self.identity_digest!r}, dependency_policy={self.dependency_policy!r})"

    def attest(self, reply: Any, *, nonce: str) -> Attestation:
        """The verified reply, or `IdentityReplyError` for any other shape, proof, identity or policy."""
        attested = _verified_reply(reply, nonce=nonce, reply_key=self.reply_key)
        if not hmac.compare_digest(attested.digest, self.identity_digest):
            raise IdentityReplyError("identity")
        if not hmac.compare_digest(attested.dependency_policy, self.dependency_policy):
            raise IdentityReplyError("policy")
        return attested

    def sign(self, *, incarnation: str, route: str, raw_body: bytes) -> str:
        return sign_request(
            key=self.request_key,
            policy=self.dependency_policy,
            digest=self.identity_digest,
            incarnation=incarnation,
            route=route,
            raw_body=raw_body,
        )
