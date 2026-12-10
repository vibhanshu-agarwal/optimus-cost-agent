"""HMAC-signed Gateway child manifest.

Plan 9.96, Task 5 Step 4: The standalone Gateway entrypoint no longer trusts
inherited OPTIMUS_LOCAL_GATEWAY_BIND_HOST/PORT. The authorized parent passes
code-derived bind host/port as explicit arguments plus a short-lived HMAC
child manifest bound to the approved snapshot; the Gateway process validates
the manifest against its exact provider/base/credential inputs before
constructing GatewayServiceConfig. Direct unmanifested startup fails closed.

optimus_gateway is a distinct process/deployable that does not import
optimus.acp (see docs/superpowers/plans/archive/2026-07-07-local-optimus-gateway-service.md).
This module lives in the neutral optimus_security package so both the ACP
parent and the Gateway child can build/verify manifests without either side
importing the other's package.

The manifest contains no secret material — only HMAC fingerprints of the
provider API key, the shared secret and the provider base URL (#681: it may
carry userinfo or a query token, and the manifest is on the child's command
line; the child reads the URL itself from its environment), signed under a domain distinct from the
approval-store's other HMAC uses (record HMAC, secret fingerprints, one-shot
handles) so a manifest signature can never be reused as one of those, or
vice versa.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

# #681: the manifest travels on the child's command line, which other processes can read, so it binds the provider
# base URL by keyed fingerprint, never verbatim. That format starts at 101, so a manifest in the earlier format (1 to 24,
# with a plaintext base_url) is refused as corrupt rather than misread. The offsets below are unchanged.
MANIFEST_SCHEMA_VERSION = 101
# Plan 12.2 Task 5: a manifest that binds a trusted model registry is version 102 and signs the
# registry's approval literal. Version 101 manifests (no registry) keep their exact field set.
MANIFEST_REGISTRY_SCHEMA_VERSION = 102
# Plan 12.2 Task 13 (Stage C): a manifest that also binds the shared test envelope is version 103 and signs
# its literal beside the registry's. Version 101 and 102 manifests keep their exact field set.
MANIFEST_STAGE_C_SCHEMA_VERSION = 103
# Plan 12.8 (ADR-032): a manifest that also binds the Gateway's accounting literal (its accounting root and the approved
# accounting configuration's digest) is its version plus 3 (4, 5 or 6) and signs that literal too. Manifests without it
# keep their exact version and bytes.
MANIFEST_ACCOUNTING_VERSION_OFFSET = 3
# Plan 12.10 (ADR-037): a manifest that also binds the context index's literal is its version plus 6, the same way.
MANIFEST_MEMORY_INDEX_VERSION_OFFSET = 6
# Plan 12.11 (ADR-042): a manifest that also binds the memory store's literal is its version plus 12, the same way.
MANIFEST_MEMORY_STORE_VERSION_OFFSET = 12
# Plan 12.17: a manifest that also binds the dependency policy's keyed fingerprint (never the policy itself: this travels
# on the command line) is its version plus 24, the same way. Subset sums of 3, 6, 12 and 24 stay distinct.
MANIFEST_DEPENDENCY_POLICY_VERSION_OFFSET = 24
MANIFEST_MAX_AGE_SECONDS = 60

# Plan 9.96, Task 5 Batch 3 (review finding): the SINGLE shared source for
# each provider's default base URL. Both the parent (ProviderSecrets /
# resolve_provider_credentials in optimus.acp.local_gateway_secrets) and the
# Gateway (GatewayServiceConfig.from_env in optimus_gateway.models) MUST
# resolve an omitted OPTIMUS_LOCAL_GATEWAY_BASE_URL to this SAME concrete
# value. A prior version had each side independently default it —
# ProviderSecrets.base_url stayed None while GatewayServiceConfig.from_env
# applied its own _DEFAULT_BASE_URLS — so a manifest signed with base_url=None
# was rejected by the real Gateway with MANIFEST_BASE_URL_MISMATCH even for a
# completely legitimate default-base_url launch. This lives in the neutral
# optimus_security package (not optimus.acp or optimus_gateway) so neither
# side imports the other's package to share it — the same reason
# launch_manifest.py itself lives here.
_GATEWAY_PROVIDER = "openrouter"
_DEFAULT_GATEWAY_BASE_URL = "https://openrouter.ai/api/v1"


def resolve_effective_base_url(*, provider: str, base_url: str | None) -> str | None:
    """Resolve the OpenRouter Gateway's effective base URL.

    Both the parent and the Gateway call this exact function so an omitted
    OPTIMUS_LOCAL_GATEWAY_BASE_URL resolves identically on both sides.
    """
    if provider != _GATEWAY_PROVIDER:
        raise ValueError(f"provider must be {_GATEWAY_PROVIDER!r}, got {provider!r}")
    if base_url:
        return base_url
    return _DEFAULT_GATEWAY_BASE_URL


# Shared with the ACP approval store: one root key, domain-separated per use.
# The neutral owner keeps the Gateway independent of ACP.
APPROVAL_KEYRING_SERVICE = "optimus-cost-agent-approvals"
APPROVAL_HMAC_KEY_ENTRY = "hmac_integrity_key"

_MANIFEST_SIGNATURE_DOMAIN = b"p996-gateway-child-manifest-v1"
_MANIFEST_FINGERPRINT_DOMAIN = b"p996-manifest-credential-fingerprint-v1"
_CLIENT_MCP_DOMAIN = b"p11-fu-9-client-mcp-credential-fingerprint-v1"


class LaunchManifestError(ValueError):
    """Raised when manifest construction or verification fails."""

    def __init__(self, *, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class GatewayChildManifest:
    """A short-lived, HMAC-signed manifest binding an approved launch snapshot
    to explicit Gateway construction parameters. Contains no secret."""

    schema_version: int
    policy_version: str
    workspace_digest: str
    security_snapshot_digest: str
    provider: str
    base_url_fingerprint: str | None
    bind_host: str
    bind_port: int
    provider_api_key_fingerprint: str
    shared_secret_fingerprint: str
    issued_at: datetime
    expires_at: datetime
    nonce: str
    signature: str
    model_registry: str | None = None
    stage_c_envelope: str | None = None
    accounting: str | None = None
    memory_index: str | None = None
    memory_store: str | None = None
    dependency_policy: str | None = None


def _schema_version(
    model_registry: str | None,
    stage_c_envelope: str | None,
    accounting: str | None = None,
    memory_index: str | None = None,
    memory_store: str | None = None,
    dependency_policy: str | None = None,
) -> int:
    offset = 0 if accounting is None else MANIFEST_ACCOUNTING_VERSION_OFFSET
    offset += 0 if memory_index is None else MANIFEST_MEMORY_INDEX_VERSION_OFFSET
    offset += 0 if memory_store is None else MANIFEST_MEMORY_STORE_VERSION_OFFSET
    offset += 0 if dependency_policy is None else MANIFEST_DEPENDENCY_POLICY_VERSION_OFFSET
    if stage_c_envelope is not None:
        return MANIFEST_STAGE_C_SCHEMA_VERSION + offset
    return (MANIFEST_SCHEMA_VERSION if model_registry is None else MANIFEST_REGISTRY_SCHEMA_VERSION) + offset


APPROVAL_KEY_REPAIR = (
    "the approvals signing key cannot be read; run optimus-trust rotate-key, then approve again "
    "(rotation invalidates every existing approval)"
)


def decode_approval_key(raw: object) -> bytes | None:
    """The approvals signing key an entry holds, or None. The one rule (#712), for every reader: a valid entry is a str
    equal to the URL-safe Base64 of 32 bytes, exactly what every Optimus writer stores; the round trip refuses anything else.
    """
    if not isinstance(raw, str):
        return None
    try:
        key = base64.urlsafe_b64decode(raw)
    except ValueError:  # binascii.Error, and non-ASCII text
        return None
    return key if len(key) == 32 and base64.urlsafe_b64encode(key).decode("ascii") == raw else None


def read_manifest_hmac_key(keyring_backend: Any) -> bytes:
    """Read the shared approval-store HMAC key from the dedicated keyring
    namespace through this neutral module. Raises LaunchManifestError if the
    key is missing or malformed — there is no fallback key."""
    try:
        raw = keyring_backend.get_password(APPROVAL_KEYRING_SERVICE, APPROVAL_HMAC_KEY_ENTRY)
    except Exception:  # noqa: BLE001 - every backend failure is unavailable; its message may hold stored text
        raise LaunchManifestError(code="MANIFEST_KEY_UNAVAILABLE", detail="keyring read failed") from None
    if raw is None or (isinstance(raw, str) and not raw):
        raise LaunchManifestError(code="MANIFEST_KEY_UNAVAILABLE", detail="approval-store HMAC key not found")
    key = decode_approval_key(raw)
    if key is None:
        raise LaunchManifestError(code="MANIFEST_KEY_INVALID", detail=APPROVAL_KEY_REPAIR)
    return key


def credential_field_fingerprint(value: str, *, domain: bytes, field_name: str, hmac_key: bytes) -> str:
    """Fingerprint a UTF-8 credential field under its caller's domain."""
    msg = domain + b"\0" + field_name.encode("utf-8") + b"\0" + value.encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def client_mcp_credential_fingerprint(value: str, *, kind: str, name: str, index: int, hmac_key: bytes) -> str:
    """Fingerprint an MCP credential's kind, canonical name, index and value."""
    msg = _CLIENT_MCP_DOMAIN + b"\0" + f"{kind}\0{name}\0{index}\0{value}".encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def _fingerprint_credential(value: str, *, field_name: str, hmac_key: bytes) -> str:
    return credential_field_fingerprint(value, domain=_MANIFEST_FINGERPRINT_DOMAIN, field_name=field_name, hmac_key=hmac_key)


def _fingerprint_base_url(base_url: str | None, *, hmac_key: bytes) -> str | None:
    """#681: the base URL exactly as given (both sides hash the string the Gateway serves), or None for no URL."""
    return None if base_url is None else _fingerprint_credential(base_url, field_name="base_url", hmac_key=hmac_key)


def _canonical_fields(
    *,
    schema_version: int,
    policy_version: str,
    workspace_digest: str,
    security_snapshot_digest: str,
    provider: str,
    base_url_fingerprint: str | None,
    bind_host: str,
    bind_port: int,
    provider_api_key_fingerprint: str,
    shared_secret_fingerprint: str,
    issued_at: str,
    expires_at: str,
    nonce: str,
    model_registry: str | None = None,
    stage_c_envelope: str | None = None,
    accounting: str | None = None,
    memory_index: str | None = None,
    memory_store: str | None = None,
    dependency_policy: str | None = None,
) -> dict[str, Any]:
    """Canonical field mapping used for BOTH signing and serialization.

    Field order/types must be identical between build and verify — any
    divergence produces a signature that can never match, which is exactly
    the class of bug that made Task 4's candidate/approval digest
    computation permanently incompatible before the shared-function fix.

    ``model_registry`` is present only in a version-2 or version-3 manifest, so a manifest without a
    registry signs exactly the version-1 field set; ``stage_c_envelope`` only in a version-3 one.
    """
    fields: dict[str, Any] = {
        "schema_version": schema_version,
        "policy_version": policy_version,
        "workspace_digest": workspace_digest,
        "security_snapshot_digest": security_snapshot_digest,
        "provider": provider,
        "base_url_fingerprint": base_url_fingerprint,
        "bind_host": bind_host,
        "bind_port": bind_port,
        "provider_api_key_fingerprint": provider_api_key_fingerprint,
        "shared_secret_fingerprint": shared_secret_fingerprint,
        "issued_at": issued_at,
        "expires_at": expires_at,
        "nonce": nonce,
    }
    if model_registry is not None:
        fields["model_registry"] = model_registry
    if stage_c_envelope is not None:
        fields["stage_c_envelope"] = stage_c_envelope
    if accounting is not None:
        fields["accounting"] = accounting
    if memory_index is not None:
        fields["memory_index"] = memory_index
    if memory_store is not None:
        fields["memory_store"] = memory_store
    if dependency_policy is not None:
        fields["dependency_policy"] = dependency_policy
    return fields


def _compute_signature(fields: dict[str, Any], *, hmac_key: bytes) -> str:
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    msg = _MANIFEST_SIGNATURE_DOMAIN + b"\x00" + canonical.encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def build_gateway_child_manifest(
    *,
    workspace_digest: str,
    security_snapshot_digest: str,
    provider: str,
    base_url: str | None,
    bind_host: str,
    bind_port: int,
    provider_api_key: str,
    shared_secret: str,
    hmac_key: bytes,
    policy_version: str,
    model_registry: str | None = None,
    stage_c_envelope: str | None = None,
    accounting: str | None = None,
    memory_index: str | None = None,
    memory_store: str | None = None,
    dependency_policy: str | None = None,
) -> GatewayChildManifest:
    """Build a signed manifest. issued_at/expires_at are exactly
    MANIFEST_MAX_AGE_SECONDS apart. ``model_registry`` is the trusted registry's approval literal
    (Plan 12.2 Task 5), or None while registry enforcement is inactive. ``stage_c_envelope`` is the
    shared Stage C test envelope's literal (Plan 12.2 Task 13), only beside a test profile's registry."""
    if provider != _GATEWAY_PROVIDER:
        raise LaunchManifestError(code="MANIFEST_PROVIDER_INVALID")
    if stage_c_envelope is not None and model_registry is None:
        raise LaunchManifestError(code="MANIFEST_STAGE_C_REQUIRES_REGISTRY")

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=MANIFEST_MAX_AGE_SECONDS)
    nonce = secrets.token_hex(16)

    provider_fp = _fingerprint_credential(provider_api_key, field_name="provider_api_key", hmac_key=hmac_key)
    shared_fp = _fingerprint_credential(shared_secret, field_name="shared_secret", hmac_key=hmac_key)
    base_url_fp = _fingerprint_base_url(base_url, hmac_key=hmac_key)

    schema_version = _schema_version(model_registry, stage_c_envelope, accounting, memory_index, memory_store, dependency_policy)
    fields = _canonical_fields(
        schema_version=schema_version,
        policy_version=policy_version,
        workspace_digest=workspace_digest,
        security_snapshot_digest=security_snapshot_digest,
        provider=provider,
        base_url_fingerprint=base_url_fp,
        bind_host=bind_host,
        bind_port=bind_port,
        provider_api_key_fingerprint=provider_fp,
        shared_secret_fingerprint=shared_fp,
        issued_at=now.isoformat(),
        expires_at=expires_at.isoformat(),
        nonce=nonce,
        model_registry=model_registry,
        stage_c_envelope=stage_c_envelope,
        accounting=accounting,
        memory_index=memory_index,
        memory_store=memory_store,
        dependency_policy=dependency_policy,
    )
    signature = _compute_signature(fields, hmac_key=hmac_key)

    return GatewayChildManifest(
        schema_version=schema_version,
        policy_version=policy_version,
        workspace_digest=workspace_digest,
        security_snapshot_digest=security_snapshot_digest,
        provider=provider,
        base_url_fingerprint=base_url_fp,
        bind_host=bind_host,
        bind_port=bind_port,
        provider_api_key_fingerprint=provider_fp,
        shared_secret_fingerprint=shared_fp,
        issued_at=now,
        expires_at=expires_at,
        nonce=nonce,
        signature=signature,
        model_registry=model_registry,
        stage_c_envelope=stage_c_envelope,
        accounting=accounting,
        memory_index=memory_index,
        memory_store=memory_store,
        dependency_policy=dependency_policy,
    )


def serialize_gateway_child_manifest(manifest: GatewayChildManifest) -> str:
    """Serialize to canonical compact JSON. Contains no secret."""
    data = {
        "schema_version": manifest.schema_version,
        "policy_version": manifest.policy_version,
        "workspace_digest": manifest.workspace_digest,
        "security_snapshot_digest": manifest.security_snapshot_digest,
        "provider": manifest.provider,
        "base_url_fingerprint": manifest.base_url_fingerprint,
        "bind_host": manifest.bind_host,
        "bind_port": manifest.bind_port,
        "provider_api_key_fingerprint": manifest.provider_api_key_fingerprint,
        "shared_secret_fingerprint": manifest.shared_secret_fingerprint,
        "issued_at": manifest.issued_at.isoformat(),
        "expires_at": manifest.expires_at.isoformat(),
        "nonce": manifest.nonce,
        "signature": manifest.signature,
    }
    if manifest.model_registry is not None:
        data["model_registry"] = manifest.model_registry
    if manifest.stage_c_envelope is not None:
        data["stage_c_envelope"] = manifest.stage_c_envelope
    if manifest.accounting is not None:
        data["accounting"] = manifest.accounting
    if manifest.memory_index is not None:
        data["memory_index"] = manifest.memory_index
    if manifest.memory_store is not None:
        data["memory_store"] = manifest.memory_store
    if manifest.dependency_policy is not None:
        data["dependency_policy"] = manifest.dependency_policy
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def verify_gateway_child_manifest(
    serialized: str,
    *,
    hmac_key: bytes,
    provider: str,
    base_url: str | None,
    provider_api_key: str,
    shared_secret: str,
    bind_host: str,
    bind_port: int,
    model_registry: str | None = None,
    stage_c_envelope: str | None = None,
    accounting: str | None = None,
    memory_index: str | None = None,
    memory_store: str | None = None,
    dependency_policy: str | None = None,
) -> GatewayChildManifest:
    """Verify a serialized manifest against the Gateway's actual construction
    inputs. Rejects missing, expired, mismatched, or invalid manifests.

    provider/base_url/provider_api_key/shared_secret/bind_host/bind_port are
    the EXACT values the Gateway process is ABOUT to construct
    GatewayServiceConfig with. All six must match the manifest's signed
    values, or the manifest was issued for a different launch and startup
    must fail closed. provider is signed as is and base_url by keyed
    fingerprint (#681: the manifest is on the child's command line) —
    without comparing them here, a manifest valid for one endpoint could be
    replayed against a different (attacker-controlled) base_url while still
    presenting the same credentials, exfiltrating the provider API key to an
    unapproved endpoint. This is caught the same way bind_host/bind_port
    mismatches are.

    ``model_registry`` is the approval literal of the registry this Gateway composed itself (Plan
    12.2 Task 5), or None when it enforces none. The manifest must bind exactly that value: a
    registry the Gateway does not enforce, or one it does but the manifest omits, fails closed.

    ``stage_c_envelope`` is the literal of the Stage C envelope this Gateway composed itself from its
    actual ledger argument (Plan 12.2 Task 13), or None when it guards none; the manifest must bind
    exactly that value the same way.

    ``accounting`` is the accounting literal this Gateway composed itself from its accounting root and the configuration
    it found there (Plan 12.8), or None without one; the manifest must bind exactly that value too. ``memory_index`` is
    the same for the context index (Plan 12.10), and ``memory_store`` for the memory store (Plan 12.11).
    ``dependency_policy`` is the keyed fingerprint of the dependency policy this Gateway parsed from its own environment
    (Plan 12.17), or None when that policy is off; the manifest must bind exactly that value too.
    """
    try:
        data = json.loads(serialized)
    except (json.JSONDecodeError, TypeError) as exc:
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="invalid JSON") from exc

    try:
        fields = _canonical_fields(
            schema_version=data["schema_version"],
            policy_version=data["policy_version"],
            workspace_digest=data["workspace_digest"],
            security_snapshot_digest=data["security_snapshot_digest"],
            provider=data["provider"],
            base_url_fingerprint=data["base_url_fingerprint"],
            bind_host=data["bind_host"],
            bind_port=data["bind_port"],
            provider_api_key_fingerprint=data["provider_api_key_fingerprint"],
            shared_secret_fingerprint=data["shared_secret_fingerprint"],
            issued_at=data["issued_at"],
            expires_at=data["expires_at"],
            nonce=data["nonce"],
            model_registry=data.get("model_registry"),
            stage_c_envelope=data.get("stage_c_envelope"),
            accounting=data.get("accounting"),
            memory_index=data.get("memory_index"),
            memory_store=data.get("memory_store"),
            dependency_policy=data.get("dependency_policy"),
        )
        signature = data["signature"]
    except (KeyError, TypeError, AttributeError) as exc:
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="missing required field") from exc
    # Only signed fields and the signature: an unsigned extra (such as the earlier plaintext base_url, #681) is refused.
    if set(data) != {*fields, "signature"}:
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="unexpected field")

    signed_base_url = fields["base_url_fingerprint"]
    if signed_base_url is not None and not isinstance(signed_base_url, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="base_url_fingerprint must be a string")
    signed_registry = fields.get("model_registry")
    if signed_registry is not None and not isinstance(signed_registry, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="model_registry must be a string")
    signed_envelope = fields.get("stage_c_envelope")
    if signed_envelope is not None and not isinstance(signed_envelope, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="stage_c_envelope must be a string")
    if signed_envelope is not None and signed_registry is None:
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="a Stage C envelope needs a registry")
    signed_accounting = fields.get("accounting")
    if signed_accounting is not None and not isinstance(signed_accounting, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="accounting must be a string")
    signed_memory_index = fields.get("memory_index")
    if signed_memory_index is not None and not isinstance(signed_memory_index, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="memory_index must be a string")
    signed_memory_store = fields.get("memory_store")
    if signed_memory_store is not None and not isinstance(signed_memory_store, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="memory_store must be a string")
    signed_dependency_policy = fields.get("dependency_policy")
    if signed_dependency_policy is not None and not isinstance(signed_dependency_policy, str):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="dependency_policy must be a string")
    if fields["schema_version"] != _schema_version(
        signed_registry, signed_envelope, signed_accounting, signed_memory_index, signed_memory_store, signed_dependency_policy
    ):
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="schema version and signed literals disagree")

    expected_signature = _compute_signature(fields, hmac_key=hmac_key)
    if not hmac.compare_digest(signature, expected_signature):
        raise LaunchManifestError(code="MANIFEST_INVALID_SIGNATURE")

    try:
        issued_at = datetime.fromisoformat(data["issued_at"])
        expires_at = datetime.fromisoformat(data["expires_at"])
    except ValueError as exc:
        raise LaunchManifestError(code="MANIFEST_CORRUPT", detail="invalid timestamp") from exc

    # Reject a signed-but-abnormally-long-lived manifest even though the
    # signature is valid — defends against a manifest-construction bug, not
    # just tampering.
    if (expires_at - issued_at) > timedelta(seconds=MANIFEST_MAX_AGE_SECONDS):
        raise LaunchManifestError(code="MANIFEST_INVALID_LIFETIME")

    if datetime.now(timezone.utc) > expires_at:
        raise LaunchManifestError(code="MANIFEST_EXPIRED")

    actual_provider_fp = _fingerprint_credential(provider_api_key, field_name="provider_api_key", hmac_key=hmac_key)
    if not hmac.compare_digest(actual_provider_fp, data["provider_api_key_fingerprint"]):
        raise LaunchManifestError(code="MANIFEST_CREDENTIAL_MISMATCH", detail="provider_api_key")

    actual_shared_fp = _fingerprint_credential(shared_secret, field_name="shared_secret", hmac_key=hmac_key)
    if not hmac.compare_digest(actual_shared_fp, data["shared_secret_fingerprint"]):
        raise LaunchManifestError(code="MANIFEST_CREDENTIAL_MISMATCH", detail="shared_secret")

    # provider and base_url are signed (base_url as a keyed fingerprint, #681); without this comparison a
    # validly-signed manifest for one endpoint could be presented alongside a
    # different (attacker-controlled) base_url while reusing the same
    # credentials, exfiltrating the provider API key to an unapproved host.
    if data["provider"] != provider:
        raise LaunchManifestError(code="MANIFEST_PROVIDER_MISMATCH")

    actual_base_url = _fingerprint_base_url(base_url, hmac_key=hmac_key)
    if actual_base_url is None or signed_base_url is None:
        base_url_matches = actual_base_url is signed_base_url  # both None: neither side names a base URL
    else:
        base_url_matches = hmac.compare_digest(actual_base_url, signed_base_url)
    if not base_url_matches:
        raise LaunchManifestError(code="MANIFEST_BASE_URL_MISMATCH")

    if data["bind_host"] != bind_host or data["bind_port"] != bind_port:
        raise LaunchManifestError(code="MANIFEST_BIND_MISMATCH")

    if signed_registry != model_registry:
        raise LaunchManifestError(code="MANIFEST_MODEL_REGISTRY_MISMATCH")

    if signed_envelope != stage_c_envelope:
        raise LaunchManifestError(code="MANIFEST_STAGE_C_ENVELOPE_MISMATCH")

    if signed_accounting != accounting:
        raise LaunchManifestError(code="MANIFEST_ACCOUNTING_MISMATCH")

    if signed_memory_index != memory_index:
        raise LaunchManifestError(code="MANIFEST_MEMORY_INDEX_MISMATCH")

    if signed_memory_store != memory_store:
        raise LaunchManifestError(code="MANIFEST_MEMORY_STORE_MISMATCH")

    if signed_dependency_policy != dependency_policy:
        raise LaunchManifestError(code="MANIFEST_DEPENDENCY_POLICY_MISMATCH")

    return GatewayChildManifest(
        schema_version=data["schema_version"],
        policy_version=data["policy_version"],
        workspace_digest=data["workspace_digest"],
        security_snapshot_digest=data["security_snapshot_digest"],
        provider=data["provider"],
        base_url_fingerprint=signed_base_url,
        bind_host=data["bind_host"],
        bind_port=data["bind_port"],
        provider_api_key_fingerprint=data["provider_api_key_fingerprint"],
        shared_secret_fingerprint=data["shared_secret_fingerprint"],
        issued_at=issued_at,
        expires_at=expires_at,
        nonce=data["nonce"],
        signature=signature,
        model_registry=signed_registry,
        stage_c_envelope=signed_envelope,
        accounting=signed_accounting,
        memory_index=signed_memory_index,
        memory_store=signed_memory_store,
        dependency_policy=signed_dependency_policy,
    )
