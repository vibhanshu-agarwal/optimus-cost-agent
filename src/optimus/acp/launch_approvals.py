"""HMAC-protected keyring approvals and single-use consumption.

Plan 9.96, Task 3: Durable and one-shot records have fixed schema, size,
integrity, workspace binding, expiry/revocation, and concurrency semantics.

Approval records contain no literal secret/URI userinfo. Secret fields use
domain-separated HMAC-SHA-256 fingerprints. The record_hmac binds all fields
to the approval-store HMAC key.
"""

from __future__ import annotations

import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Literal

from optimus.acp.trusted_paths import WorkspaceIdentity
from optimus_file_lock import FileLock, LockBusy, LockFault
from optimus_security.launch_manifest import APPROVAL_KEY_REPAIR, decode_approval_key

ApprovalMode = Literal["one-shot", "durable"]

# --- Constants ---

APPROVAL_SCHEMA_VERSION = 2
LEGACY_APPROVAL_SCHEMA_VERSION = 1
LAUNCH_POLICY_COMPATIBILITY = "P9.99-v1"
# #289 (Bundle L): raised from 1,800 now that a record is stored as at most _MAX_PARTS bounded parts.
MAX_APPROVAL_RECORD_BYTES = 6400
# Windows CRED_MAX_CREDENTIAL_BLOB_SIZE; its keyring backend stores values as UTF-16-LE (#433). Applied on every
# platform, so a record over this is split into bounded parts behind an authenticated manifest.
MAX_KEYRING_VALUE_UTF16_BYTES = 2560
ONE_SHOT_TTL_SECONDS = 300
DIAGNOSTIC_TTL_SECONDS = 900

_KEYRING_SERVICE = "optimus-cost-agent-approvals"
_HMAC_KEY_ENTRY = "hmac_integrity_key"
_HANDLE_DOMAIN = b"p996-one-shot-handle-v1"
_FINGERPRINT_DOMAIN = b"p996-secret-fingerprint-v1"
_RECORD_HMAC_DOMAIN = b"p996-record-hmac-v1"
_GRANT_HMAC_DOMAIN = b"p996-diagnostic-grant-hmac-v1"
_MANIFEST_HMAC_DOMAIN = b"p433-approval-parts-manifest-v1"
_MANIFEST_FIELDS = frozenset(
    {"approval_parts", "generation", "legacy_source_digest", "manifest_hmac", "part_lengths", "payload_sha256", "workspace_digest"}
)
_MAX_PARTS = 5  # 5 x 2,560 UTF-16-LE bytes holds MAX_APPROVAL_RECORD_BYTES of ASCII JSON
_GENERATION_RE = re.compile(r"[0-9a-f]{32}")
_HEX64_RE = re.compile(r"[0-9a-f]{64}")
# Any malformed JSON, including nesting deeper than the parser's recursion limit (RecursionError).
_JSON_FAILURES = (ValueError, RecursionError)
_RECORD_STR_FIELDS = (
    "approval_id",
    "ceremony_cli_version",
    "created_at",
    "creator_identity",
    "mode",
    "policy_compatibility",
    "registry_version",
    "security_snapshot_digest",
    "workspace_digest",
)
_RECORD_MAP_FIELDS = ("security_literals", "secret_fingerprints", "monotonic_grants")
_GRANT_STR_FIELDS = ("grant_id", "workspace_digest", "approval_id", "launch_session_id", "expires_at")
_LOCK_WAIT_SECONDS = 2.0
_LOCK_POLL_SECONDS = 0.02
_LOCK_FILE_NAME = "approval-service.lock"
# Errnos a non-blocking acquire reports when another holder has the lock (msvcrt: EACCES; flock: EWOULDBLOCK).
_CREDENTIAL_FUNCTIONS = frozenset({"CredRead", "CredWrite", "CredDelete"})
# The one statement of what ordinary revoke reaches, shared by the refusals, the CLI and ADR-048 (Bundle L).
REVOKE_REACH = (
    "optimus-trust revoke reaches this workspace's resolved current durable address always, its current legacy address "
    "when the workspace identity resolves, and a legacy source only when the authenticated inline record or "
    "authenticated multipart manifest names one; it never touches a receipt file, and legacy records at other "
    "addresses are not reachable."
)
_LEGACY_PRESENT_DETAIL = (
    "a legacy (pre-v3) approval entry exists for this workspace and no longer authorizes; run optimus-trust revoke "
    "with the same --workspace-root, then approve again. " + REVOKE_REACH
)


# --- Error type ---


class ApprovalError(ValueError):
    """Raised when an approval operation fails.

    Not a frozen dataclass because Python's exception machinery needs to set
    __traceback__ during propagation, which frozen dataclasses prevent.
    """

    def __init__(self, *, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)

    def __str__(self) -> str:
        if self.detail:
            return f"{self.code}: {self.detail}"
        return self.code


# --- Data classes ---


@dataclass(frozen=True)
class ApprovalMigrationProvenance:
    """Authenticated origin of a promoted durable record. Not fresh assurance."""

    disposition: Literal["legacy_v2_to_v3"]
    source_identity_format_version: Literal[2]
    source_workspace_digest: str
    inherited_trust: Literal["pre_migration_assurance_not_upgraded"]


@dataclass(frozen=True)
class ApprovalRecord:
    """An HMAC-protected approval record bound to a workspace digest."""

    schema_version: int
    policy_compatibility: str
    approval_id: str
    mode: ApprovalMode
    identity_format_version: int
    workspace_digest: str
    created_at: datetime
    expires_at: datetime | None
    creator_identity: str
    ceremony_cli_version: str
    security_literals: Mapping[str, str]
    secret_fingerprints: Mapping[str, str]
    monotonic_grants: Mapping[str, str]
    model_observation: str | None
    registry_version: str
    security_snapshot_digest: str
    consumed: bool
    record_hmac: str
    migration_provenance: ApprovalMigrationProvenance | None = None


@dataclass(frozen=True)
class DurableApprovalLookup:
    """Result of ordered v3-then-legacy durable lookup."""

    record: ApprovalRecord | None
    state: Literal["current", "migrated", "legacy_reapproval_required"]


@dataclass(frozen=True)
class DiagnosticGrant:
    """A short-lived grant for elevated diagnostic output."""

    grant_id: str
    workspace_digest: str
    approval_id: str
    launch_session_id: str
    expires_at: datetime
    record_hmac: str


# --- Helper functions ---


def _package_version() -> str:
    try:
        return version("optimus-cost-agent")
    except PackageNotFoundError:
        return "dev"


def _creator_identity() -> str:
    """Identify who created this approval (username@hostname, no secrets)."""
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    return user


def compute_security_snapshot_digest(
    *,
    security_literals: Mapping[str, str],
    secret_fingerprints: Mapping[str, str],
    workspace_digest: str,
    registry_version: str,
) -> str:
    """Compute a digest over all security-relevant content.

    This is the SINGLE shared implementation used by both approval-record
    construction (build_approval_record) and launch-candidate resolution
    (launch_gate.resolve_launch_candidate). Both sides MUST call this exact
    function with the same inputs, or the resulting digests can never match
    and authorization becomes permanently impossible.

    Plan 9.96, Task 5 Batch 3 (Step 5 monotonic pinning): monotonic_grants is
    deliberately NOT hashed into this digest. An earlier version folded
    monotonic values in, which made ANY change to them — including a pure
    tightening, which Global Constraint 12 explicitly allows without
    approval — trigger SNAPSHOT_MISMATCH and force re-approval. Digest
    equality can only express "changed or unchanged," never "looser or
    tighter," so it cannot correctly gate a monotonic comparison.
    authorize_launch() enforces the actual tighten-or-equal-is-free /
    loosen-requires-exact-approval comparison directly against
    ApprovalRecord.monotonic_grants, which remains protected by
    compute_record_hmac (unaffected by this change) — approved loosenings
    still cannot be tampered with, they are just no longer part of THIS
    digest.
    """
    hasher = hashlib.sha256()
    hasher.update(b"security-snapshot-v3\x00")
    hasher.update(workspace_digest.encode("utf-8"))
    hasher.update(b"\x00")
    hasher.update(registry_version.encode("utf-8"))
    hasher.update(b"\x00")
    for key in sorted(security_literals):
        hasher.update(key.encode("utf-8"))
        hasher.update(b"=")
        hasher.update(security_literals[key].encode("utf-8"))
        hasher.update(b"\x00")
    for key in sorted(secret_fingerprints):
        hasher.update(key.encode("utf-8"))
        hasher.update(b"=")
        hasher.update(secret_fingerprints[key].encode("utf-8"))
        hasher.update(b"\x00")
    return hasher.hexdigest()


# --- Public API ---


def compute_secret_fingerprint(
    value: str,
    *,
    field_name: str,
    hmac_key: bytes,
) -> str:
    """Compute a domain-separated HMAC-SHA-256 fingerprint for a secret value.

    The fingerprint is bound to the field name (domain separation) so the same
    raw value under different fields produces different fingerprints.
    """
    msg = _FINGERPRINT_DOMAIN + b"\x00" + field_name.encode("utf-8") + b"\x00" + value.encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def derive_one_shot_handle(nonce: bytes) -> str:
    """Derive a one-shot handle from a 32-byte nonce.

    Returns 'p996_' + unpadded base64url of SHA-256(domain || nonce).
    The writer never prints this handle.
    """
    digest = hashlib.sha256(_HANDLE_DOMAIN + b"\x00" + nonce).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"p996_{encoded}"


def compute_record_hmac(record: ApprovalRecord, *, hmac_key: bytes) -> str:
    """Compute HMAC-SHA-256 over all approval record fields (except record_hmac itself)."""
    # Canonical field serialization for HMAC input.
    parts: list[bytes] = [
        _RECORD_HMAC_DOMAIN,
        b"\x00",
        str(record.schema_version).encode(),
        b"\x00",
        record.policy_compatibility.encode(),
        b"\x00",
        record.approval_id.encode(),
        b"\x00",
        record.mode.encode(),
        b"\x00",
        record.workspace_digest.encode(),
        b"\x00",
        record.created_at.isoformat().encode(),
        b"\x00",
        (record.expires_at.isoformat() if record.expires_at else "").encode(),
        b"\x00",
        record.creator_identity.encode(),
        b"\x00",
        record.ceremony_cli_version.encode(),
        b"\x00",
        record.registry_version.encode(),
        b"\x00",
        record.security_snapshot_digest.encode(),
        b"\x00",
    ]
    # Include security literals in sorted order.
    for key in sorted(record.security_literals):
        parts.append(key.encode())
        parts.append(b"=")
        parts.append(record.security_literals[key].encode())
        parts.append(b"\x00")
    # Include secret fingerprints in sorted order.
    for key in sorted(record.secret_fingerprints):
        parts.append(key.encode())
        parts.append(b"=")
        parts.append(record.secret_fingerprints[key].encode())
        parts.append(b"\x00")
    # Include monotonic grants in sorted order.
    for key in sorted(record.monotonic_grants):
        parts.append(key.encode())
        parts.append(b"=")
        parts.append(record.monotonic_grants[key].encode())
        parts.append(b"\x00")
    # Model observation.
    parts.append((record.model_observation or "").encode())
    if record.schema_version >= 2:
        parts.append(b"\x00")
        parts.append(str(record.identity_format_version).encode())
        parts.append(b"\x00")
        provenance = record.migration_provenance
        if provenance is None:
            parts.append(b"")
        else:
            parts.append(provenance.disposition.encode())
            parts.append(b"\x00")
            parts.append(str(provenance.source_identity_format_version).encode())
            parts.append(b"\x00")
            parts.append(provenance.source_workspace_digest.encode())
            parts.append(b"\x00")
            parts.append(provenance.inherited_trust.encode())

    msg = b"".join(parts)
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def compute_grant_hmac(grant: DiagnosticGrant, *, hmac_key: bytes) -> str:
    """Compute HMAC-SHA-256 over every DiagnosticGrant field except
    record_hmac itself.

    Plan 9.96, Task 6 Batch 2: closes the "" / "placeholder" record_hmac
    stub left in Task 5's launch_approval_cli.py (_cmd_run's --elevated-debug
    branch, explicitly commented "Grant HMAC computed separately in
    Task 6"). Uses a domain-separation prefix (_GRANT_HMAC_DOMAIN) distinct
    from _RECORD_HMAC_DOMAIN so a DiagnosticGrant and an ApprovalRecord with
    coincidentally matching field content can never produce colliding
    HMACs — the two types must remain cryptographically unrelated even
    though both are signed with the same underlying store hmac_key.

    launch_session_id is the field consume_diagnostic_grant's session check
    depends on being tamper-evident: without this HMAC, a same-process
    attacker (or a serialization bug) could rewrite the raw keyring entry's
    launch_session_id to match an attacker-controlled session and the grant
    would still verify.
    """
    parts: list[bytes] = [
        _GRANT_HMAC_DOMAIN,
        b"\x00",
        grant.grant_id.encode(),
        b"\x00",
        grant.workspace_digest.encode(),
        b"\x00",
        grant.approval_id.encode(),
        b"\x00",
        grant.launch_session_id.encode(),
        b"\x00",
        grant.expires_at.isoformat().encode(),
    ]
    msg = b"".join(parts)
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def build_approval_record(
    *,
    mode: ApprovalMode,
    workspace_identity: WorkspaceIdentity,
    security_literals: Mapping[str, str],
    secret_fingerprints: Mapping[str, str],
    monotonic_grants: Mapping[str, str],
    model_observation: str | None,
    hmac_key: bytes,
    override_created_at: datetime | None = None,
) -> ApprovalRecord:
    """Build a complete approval record with HMAC integrity."""
    now = override_created_at or datetime.now(timezone.utc)
    expires_at = (now + timedelta(seconds=ONE_SHOT_TTL_SECONDS)) if mode == "one-shot" else None

    registry_version = LAUNCH_POLICY_COMPATIBILITY
    snapshot_digest = compute_security_snapshot_digest(
        security_literals=security_literals,
        secret_fingerprints=secret_fingerprints,
        workspace_digest=workspace_identity.digest,
        registry_version=registry_version,
    )

    # Build record without HMAC first, then compute and attach.
    record = ApprovalRecord(
        schema_version=APPROVAL_SCHEMA_VERSION,
        policy_compatibility=LAUNCH_POLICY_COMPATIBILITY,
        approval_id=f"appr_{secrets.token_hex(12)}",
        mode=mode,
        identity_format_version=workspace_identity.format_version,
        workspace_digest=workspace_identity.digest,
        created_at=now,
        expires_at=expires_at,
        creator_identity=_creator_identity(),
        ceremony_cli_version=_package_version(),
        security_literals=dict(security_literals),
        secret_fingerprints=dict(secret_fingerprints),
        monotonic_grants=dict(monotonic_grants),
        model_observation=model_observation,
        registry_version=registry_version,
        security_snapshot_digest=snapshot_digest,
        consumed=False,
        record_hmac="",  # Placeholder.
        migration_provenance=None,
    )
    record_hmac = compute_record_hmac(record, hmac_key=hmac_key)
    return replace(record, record_hmac=record_hmac)


def serialize_approval_record(record: ApprovalRecord) -> str:
    """Serialize an approval record to canonical compact JSON.

    Sorted keys, no extra whitespace. The result must fit within
    MAX_APPROVAL_RECORD_BYTES UTF-8 bytes.
    """
    data = {
        "approval_id": record.approval_id,
        "ceremony_cli_version": record.ceremony_cli_version,
        "consumed": record.consumed,
        "created_at": record.created_at.isoformat(),
        "creator_identity": record.creator_identity,
        "expires_at": record.expires_at.isoformat() if record.expires_at else None,
        "mode": record.mode,
        "model_observation": record.model_observation,
        "monotonic_grants": dict(record.monotonic_grants),
        "policy_compatibility": record.policy_compatibility,
        "record_hmac": record.record_hmac,
        "registry_version": record.registry_version,
        "schema_version": record.schema_version,
        "secret_fingerprints": dict(record.secret_fingerprints),
        "security_literals": dict(record.security_literals),
        "security_snapshot_digest": record.security_snapshot_digest,
        "workspace_digest": record.workspace_digest,
    }
    if record.schema_version >= 2:
        data["identity_format_version"] = record.identity_format_version
        data["migration_provenance"] = None
        if record.migration_provenance is not None:
            data["migration_provenance"] = {
                "disposition": record.migration_provenance.disposition,
                "inherited_trust": record.migration_provenance.inherited_trust,
                "source_identity_format_version": record.migration_provenance.source_identity_format_version,
                "source_workspace_digest": record.migration_provenance.source_workspace_digest,
            }
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _is_hex64(value: object) -> bool:
    return type(value) is str and _HEX64_RE.fullmatch(value) is not None


def _require_record_shape(data: object) -> None:
    """Raise TypeError unless `data` has exactly the JSON types a stored record is written with (Bundle L).

    Exact types, so a float, bool, string or infinite number never reaches int() or the HMAC; the record HMAC must be
    64 hex digits, so compare_digest only ever sees ASCII.
    """
    if not isinstance(data, dict):
        raise TypeError("an approval record is an object")
    if any(type(data[name]) is not str for name in _RECORD_STR_FIELDS) or not _is_hex64(data["record_hmac"]):
        raise TypeError("approval record text fields")
    if type(data["schema_version"]) is not int or type(data.get("consumed", False)) is not bool:
        raise TypeError("approval record version or consumed flag")
    if data["schema_version"] == APPROVAL_SCHEMA_VERSION and type(data["identity_format_version"]) is not int:
        raise TypeError("approval record identity version")
    if any(data.get(name) is not None and type(data[name]) is not str for name in ("expires_at", "model_observation")):
        raise TypeError("approval record optional text fields")
    for name in _RECORD_MAP_FIELDS:
        entries = data.get(name, {})
        if not isinstance(entries, dict) or any(type(k) is not str or type(v) is not str for k, v in entries.items()):
            raise TypeError("approval record bound settings")


def _parse_migration_provenance(raw: object) -> ApprovalMigrationProvenance | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise TypeError("migration_provenance must be an object or null")
    if (
        any(type(raw[name]) is not str for name in ("disposition", "source_workspace_digest", "inherited_trust"))
        or type(raw["source_identity_format_version"]) is not int
        or raw["source_identity_format_version"] != 2
    ):
        raise TypeError("migration_provenance field types")
    return ApprovalMigrationProvenance(
        disposition=raw["disposition"],
        source_identity_format_version=2,
        source_workspace_digest=raw["source_workspace_digest"],
        inherited_trust=raw["inherited_trust"],
    )


def _deserialize_approval_record(raw: str, *, hmac_key: bytes) -> ApprovalRecord:
    """Deserialize and verify an approval record from JSON."""
    try:
        data = json.loads(raw)
    except _JSON_FAILURES as exc:
        raise ApprovalError(code="RECORD_CORRUPT", detail="invalid JSON") from exc

    try:
        _require_record_shape(data)
        schema_version = data["schema_version"]
        created_at = datetime.fromisoformat(data["created_at"])
        expires_at = datetime.fromisoformat(data["expires_at"]) if data.get("expires_at") else None
        if expires_at is not None and expires_at.tzinfo is None:
            raise ValueError("an approval expiry must carry a UTC offset")  # else comparing it with now() raises
        if schema_version == LEGACY_APPROVAL_SCHEMA_VERSION:
            identity_format_version = 2
            provenance = None
        elif schema_version == APPROVAL_SCHEMA_VERSION:
            identity_format_version = data["identity_format_version"]
            provenance = _parse_migration_provenance(data.get("migration_provenance"))
        else:
            raise ValueError("unsupported schema_version")

        record = ApprovalRecord(
            schema_version=schema_version,
            policy_compatibility=data["policy_compatibility"],
            approval_id=data["approval_id"],
            mode=data["mode"],
            identity_format_version=identity_format_version,
            workspace_digest=data["workspace_digest"],
            created_at=created_at,
            expires_at=expires_at,
            creator_identity=data["creator_identity"],
            ceremony_cli_version=data["ceremony_cli_version"],
            security_literals=data.get("security_literals", {}),
            secret_fingerprints=data.get("secret_fingerprints", {}),
            monotonic_grants=data.get("monotonic_grants", {}),
            model_observation=data.get("model_observation"),
            registry_version=data["registry_version"],
            security_snapshot_digest=data["security_snapshot_digest"],
            consumed=data.get("consumed", False),
            record_hmac=data["record_hmac"],
            migration_provenance=provenance,
        )
        # Inside the try: a well-formed record whose text cannot be encoded is corruption, not a crash (Bundle L).
        expected_hmac = compute_record_hmac(record, hmac_key=hmac_key)
        matches = hmac.compare_digest(record.record_hmac, expected_hmac)
    except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
        raise ApprovalError(code="RECORD_CORRUPT", detail="missing or invalid fields") from exc

    if not matches:
        raise ApprovalError(code="INTEGRITY_FAILURE", detail="record HMAC mismatch")

    return record


# --- Bounded multipart storage (#433) ---


@dataclass(frozen=True)
class _PartsManifest:
    """A verified manifest: the publication value of a record stored as generation-specific parts."""

    generation: str
    part_lengths: tuple[int, ...]
    payload_sha256: str
    workspace_digest: str
    legacy_source_digest: str | None


def _utf16_len(value: str) -> int:
    return len(value.encode("utf-16-le"))


def _canonical_json(data: Mapping[str, object]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"))


def _part_key(publication_key: str, generation: str, index: int) -> str:
    return f"{publication_key}#{generation}:{index}"


def _manifest_hmac(body: Mapping[str, object], *, publication_key: str, hmac_key: bytes) -> str:
    """HMAC over every manifest field except manifest_hmac, bound to the key the manifest is published at."""
    unsigned = {name: value for name, value in body.items() if name != "manifest_hmac"}
    msg = _MANIFEST_HMAC_DOMAIN + b"\x00" + publication_key.encode() + b"\x00" + _canonical_json(unsigned).encode()
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def _parse_manifest(raw: str, *, publication_key: str, hmac_key: bytes) -> _PartsManifest | None:
    """Return the verified manifest published at a key, or None when the value is a single-entry record."""
    try:
        data = json.loads(raw)
    except _JSON_FAILURES:
        return None
    if not isinstance(data, dict) or "approval_parts" not in data:
        return None
    try:
        lengths = data["part_lengths"]
        manifest = _PartsManifest(
            generation=data["generation"],
            part_lengths=tuple(lengths),
            payload_sha256=data["payload_sha256"],
            workspace_digest=data["workspace_digest"],
            legacy_source_digest=data["legacy_source_digest"],
        )
        if (
            set(data) != _MANIFEST_FIELDS
            or type(data["approval_parts"]) is not int  # not JSON true or 1.0
            or data["approval_parts"] != 1
            or not isinstance(manifest.generation, str)
            or not _GENERATION_RE.fullmatch(manifest.generation)
            or not isinstance(lengths, list)
            or not 1 <= len(lengths) <= _MAX_PARTS
            or not all(type(length) is int and length > 0 for length in lengths)
            or not all(_is_hex64(data[name]) for name in ("payload_sha256", "workspace_digest", "manifest_hmac"))
            or not (manifest.legacy_source_digest is None or _is_hex64(manifest.legacy_source_digest))
        ):
            raise ValueError("invalid approval manifest")
    except (KeyError, TypeError, ValueError) as exc:
        raise ApprovalError(code="RECORD_CORRUPT", detail="invalid approval manifest") from exc
    expected = _manifest_hmac(data, publication_key=publication_key, hmac_key=hmac_key)
    if not hmac.compare_digest(data["manifest_hmac"].encode(), expected.encode()):
        raise ApprovalError(code="INTEGRITY_FAILURE", detail="approval manifest HMAC mismatch")
    return manifest


def _part_generation(raw: str | None) -> str | None:
    """The generation a publication value names, unverified: used to delete parts, never to authorize."""
    try:
        generation = json.loads(raw)["generation"] if raw else None
    except ValueError, RecursionError, TypeError, KeyError:
        return None
    return generation if isinstance(generation, str) and _GENERATION_RE.fullmatch(generation) else None


def _backend_failure(exc: Exception) -> str:
    """Name a keyring backend failure without its message, which a backend may build from the stored value."""
    funcname, winerror = getattr(exc, "funcname", None), getattr(exc, "winerror", None)
    if funcname in _CREDENTIAL_FUNCTIONS and type(winerror) is int:
        return f"keyring backend {type(exc).__name__} ({funcname}, winerror {winerror})"
    return f"keyring backend {type(exc).__name__}"


def _policy_serialization(record: ApprovalRecord) -> str:
    """The canonical record JSON, refused when it exceeds the 1,800-byte policy (setting names only in the detail)."""
    serialized = serialize_approval_record(record)
    byte_len = len(serialized.encode("utf-8"))
    if byte_len > MAX_APPROVAL_RECORD_BYTES:
        names = ", ".join(sorted({*record.security_literals, *record.secret_fingerprints, *record.monotonic_grants}))
        raise ApprovalError(
            code="RECORD_TOO_LARGE",
            detail=(
                f"{byte_len} bytes exceeds {MAX_APPROVAL_RECORD_BYTES} limit; bound settings: {names or '(none)'}; "
                "unset a listed setting you do not need, or shorten its value, then approve again"
            ),
        )
    return serialized


def _manifest_metadata(record: ApprovalRecord) -> tuple[str, str | None]:
    """The record facts a manifest repeats: its workspace digest and its legacy source, if migrated."""
    provenance = record.migration_provenance
    return record.workspace_digest, provenance.source_workspace_digest if provenance is not None else None


# --- Keyring Approval Store ---


@dataclass(frozen=True, slots=True)
class DurableWriteIntent:
    """Authenticated receipt for one exclusive durable publication."""

    workspace_digest: str
    legacy_digest: str
    approval_id: str
    record_digest: str
    generation: str | None
    part_digests: tuple[str, ...]
    signature: str

    def persist(self, path: Path) -> None:
        """Flush the receipt and publish it exclusively before keyring mutation."""
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(_canonical_json(asdict(self)).encode())
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, path)
            # On Windows, flush the linked file by its final name as well.
            with path.open("r+b") as stream:
                os.fsync(stream.fileno())
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        except OSError as exc:
            raise ApprovalError(code="APPROVAL_INTENT_WRITE_FAILED") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @classmethod
    def read(cls, path: Path) -> DurableWriteIntent:
        try:
            with path.open("rb") as stream:
                data = json.loads(stream.read(4097))
            if len(data) != 7 or type(data["part_digests"]) is not list:
                raise ValueError
            intent = cls(**{**data, "part_digests": tuple(data["part_digests"])})
            if not all(
                re.fullmatch(r"[0-9a-f]{64}", value)
                for value in (intent.workspace_digest, intent.legacy_digest, intent.record_digest, intent.signature, *intent.part_digests)
            ) or not re.fullmatch(r"appr_[0-9a-f]{24}", intent.approval_id):
                raise ValueError
            if intent.generation is None:
                if intent.part_digests:
                    raise ValueError
            elif not _GENERATION_RE.fullmatch(intent.generation) or not 2 <= len(intent.part_digests) <= _MAX_PARTS:
                raise ValueError
        except (KeyError, OSError, RecursionError, TypeError, ValueError) as exc:
            raise ApprovalError(code="APPROVAL_INTENT_INVALID") from exc
        return intent


_KEY_CHANGED_DETAIL = "the approvals signing key changed while this command ran; run it again"


def _absent(raw: object) -> bool:
    """An absent or empty key entry: the only values for which an ordinary store creates a key (#712)."""
    return raw is None or (isinstance(raw, str) and not raw)


def _decode_key(raw: object) -> bytes:
    """The stored key under the one rule (decode_approval_key), or HMAC_KEY_INVALID naming the repair; never the value."""
    key = decode_approval_key(raw)
    if key is None:
        raise ApprovalError(code="HMAC_KEY_INVALID", detail=APPROVAL_KEY_REPAIR)
    return key


def _record_digest(serialized: str) -> str:
    # surrogatepass: stored text holding a lone surrogate hashes (and so fails to match) instead of raising (Bundle L).
    return hashlib.sha256(serialized.encode("utf-8", "surrogatepass")).hexdigest()


def _part_payloads(serialized: str) -> tuple[str, ...]:
    """The fewest even parts (at least two) that each fit one keyring value; two parts split as before #289."""
    count = max(2, -(-_utf16_len(serialized) // MAX_KEYRING_VALUE_UTF16_BYTES))
    bounds = [len(serialized) * index // count for index in range(count + 1)]
    return tuple(serialized[start:end] for start, end in zip(bounds, bounds[1:], strict=False))


class KeyringApprovalStore:
    """Manages approval records in the OS keyring with HMAC integrity.

    Uses a dedicated service namespace distinct from provider credentials.
    """

    _service_name: str = _KEYRING_SERVICE

    def __init__(
        self,
        *,
        keyring_backend: Any,
        runtime_root: Path,
        hmac_key: bytes | None = None,
        existing_only: bool = False,
    ) -> None:
        self._keyring = keyring_backend
        self._runtime_root = runtime_root
        self._existing_only = existing_only
        self._from_keyring = False  # set once the key is read; an explicit key (tests, the ephemeral key) stays exempt
        self._hmac_key = self._read_existing_key() if existing_only else hmac_key or self._ensure_hmac_key()
        self._from_keyring = existing_only or not hmac_key

    @classmethod
    def open_existing(cls, *, keyring_backend: Any, runtime_root: Path) -> KeyringApprovalStore:
        return cls(keyring_backend=keyring_backend, runtime_root=runtime_root, existing_only=True)

    def _read_existing_key(self) -> bytes:
        raw = self._get(_HMAC_KEY_ENTRY)
        if raw is None:
            raise ApprovalError(code="HMAC_KEY_MISSING")
        return _decode_key(raw)

    @classmethod
    def rotate_key_entry(cls, *, keyring_backend: Any, runtime_root: Path) -> KeyringApprovalStore:
        """rotate-key (#712): replace the key without decoding the stored one, so it also repairs a malformed entry.

        The only path that opens the store without decoding the stored key, and only to replace it.
        """
        store = cls(keyring_backend=keyring_backend, runtime_root=runtime_root, hmac_key=secrets.token_bytes(32))
        store.rotate_hmac_key()
        return store

    def _refresh_key(self) -> None:
        """#713: the key this locked operation uses is the one stored now; a failed or unusable read fails closed.

        An ordinary store adopts it, so records signed by a rotated-out key fail verification. An existing-only store
        refuses a change: a scoped flow spans several commands and must not switch keys between them.
        """
        key = self._read_existing_key()
        if self._existing_only and not hmac.compare_digest(key, self._hmac_key):
            raise ApprovalError(code="HMAC_KEY_CHANGED", detail=_KEY_CHANGED_DETAIL)
        self._hmac_key = key

    def _require_current_signature(self, signature: str, expected: str) -> None:
        """#713: a keyring-sourced store publishes only what the key read under this lock signed. The caller holds it."""
        if self._from_keyring and not hmac.compare_digest(signature.encode(), expected.encode()):
            raise ApprovalError(code="HMAC_KEY_CHANGED", detail=_KEY_CHANGED_DETAIL)

    @contextmanager
    def locked_key(self) -> Iterator[bytes]:
        """The service lock, holding the key read under it: for stores keyed by this root (client-MCP trust, #713)."""
        with self._service_lock():
            yield self._hmac_key

    def _write_key(self, key: bytes) -> None:
        """Store `key` and confirm it by a read-back. The caller holds the service lock."""
        encoded = base64.urlsafe_b64encode(key).decode("ascii")
        self._set(_HMAC_KEY_ENTRY, encoded)
        try:
            stored = self._get(_HMAC_KEY_ENTRY)
        except ApprovalError:  # written, but not confirmed: distinct from the initial read that stops a rotation
            stored = None
        if stored != encoded:
            raise ApprovalError(
                code="APPROVAL_STORE_WRITE_FAILED",
                detail="the new approvals signing key was not confirmed by a read-back; run optimus-trust rotate-key again",
            )

    @property
    def hmac_key(self) -> bytes:
        """Public accessor for the approval-store HMAC integrity key.

        Callers outside this module (the optimus-trust CLI, __main__.py's
        authorized launch path, and anything that needs to sign a
        GatewayChildManifest with the same root key) should use this
        property rather than reaching into the private _hmac_key attribute
        across a module boundary — that pattern reads fine today but quietly
        becomes load-bearing and brittle as more call sites accumulate.
        """
        return self._hmac_key

    def _ensure_hmac_key(self) -> bytes:
        """Load or create the HMAC integrity key.

        Reading an existing key needs no lock (a read cannot resurrect an entry); creation re-reads under the
        service lock, so two first-time stores cannot install different keys.
        """
        raw = self._get(_HMAC_KEY_ENTRY)
        if _absent(raw):  # absent or empty: first run (#712 keeps this; nothing else creates a key)
            with self._service_lock(fresh=False):
                raw = self._get(_HMAC_KEY_ENTRY)
                if _absent(raw):
                    key = secrets.token_bytes(32)
                    self._set(_HMAC_KEY_ENTRY, base64.urlsafe_b64encode(key).decode("ascii"))
                    return key
        return _decode_key(raw)

    def read_durable(self, workspace_digest: str) -> ApprovalRecord | None:
        """Read a durable approval record for the given workspace digest."""
        with self._service_lock():
            loaded = self._load(f"durable:{workspace_digest}")
        if loaded is None:
            return None
        if loaded.policy_compatibility != LAUNCH_POLICY_COMPATIBILITY:
            raise ApprovalError(code="POLICY_MISMATCH")
        return loaded

    def _require_empty_durable(self, workspace_digest: str, legacy_digest: str) -> None:
        if any(self._get(f"durable:{digest}") is not None for digest in (workspace_digest, legacy_digest)):
            raise ApprovalError(
                code="APPROVAL_ALREADY_EXISTS",
                detail=(
                    "this workspace already has a durable approval entry (current or legacy); run optimus-trust revoke "
                    "with the same --workspace-root first. " + REVOKE_REACH
                ),
            )

    def require_empty_durable(self, workspace_digest: str, legacy_digest: str) -> None:
        with self._service_lock():
            self._require_empty_durable(workspace_digest, legacy_digest)

    @staticmethod
    def _require_exact_record(record: ApprovalRecord, workspace_digest: str, approval_id: str) -> None:
        if record.workspace_digest != workspace_digest or record.approval_id != approval_id:
            raise ApprovalError(code="APPROVAL_ID_MISMATCH")
        if record.policy_compatibility != LAUNCH_POLICY_COMPATIBILITY:
            raise ApprovalError(code="POLICY_MISMATCH")
        if (
            record.mode != "durable"
            or record.migration_provenance is not None
            or record.consumed
            or record.expires_at is not None
            or record.schema_version != APPROVAL_SCHEMA_VERSION
            or record.identity_format_version != 3
        ):
            raise ApprovalError(code="APPROVAL_NOT_EXACT_DURABLE")

    def read_exact_durable(
        self,
        workspace_digest: str,
        legacy_digest: str,
        approval_id: str,
        record_digest: str | None = None,
    ) -> ApprovalRecord:
        with self._service_lock():
            if self._get(f"durable:{legacy_digest}") is not None:
                raise ApprovalError(code="LEGACY_APPROVAL_PRESENT", detail=_LEGACY_PRESENT_DETAIL)
            record = self._load(f"durable:{workspace_digest}")
            if record is None:
                raise ApprovalError(code="NO_APPROVAL")
            self._require_exact_record(record, workspace_digest, approval_id)
            if record_digest is not None and _record_digest(serialize_approval_record(record)) != record_digest:
                raise ApprovalError(code="APPROVAL_RECORD_MISMATCH")
            return record

    def _intent_signature(self, intent: DurableWriteIntent) -> str:
        values = asdict(intent)
        del values["signature"]
        return hmac.new(
            self._hmac_key, b"optimus-scoped-durable-intent-v1\0" + _canonical_json(values).encode(), hashlib.sha256
        ).hexdigest()

    def publish_durable_if_absent(
        self,
        record: ApprovalRecord,
        legacy_digest: str,
        persist_intent: Callable[[DurableWriteIntent], None],
    ) -> DurableWriteIntent:
        self._require_exact_record(record, record.workspace_digest, record.approval_id)
        serialized = _policy_serialization(record)
        generation = secrets.token_hex(16) if _utf16_len(serialized) > MAX_KEYRING_VALUE_UTF16_BYTES else None
        part_digests = tuple(_record_digest(part) for part in _part_payloads(serialized)) if generation else ()
        intent = DurableWriteIntent(
            record.workspace_digest, legacy_digest, record.approval_id, _record_digest(serialized), generation, part_digests, ""
        )
        key = f"durable:{intent.workspace_digest}"
        with self._service_lock():
            self._require_current_signature(record.record_hmac, compute_record_hmac(record, hmac_key=self._hmac_key))
            intent = replace(intent, signature=self._intent_signature(intent))  # signed with the key read under the lock
            self._require_empty_durable(intent.workspace_digest, intent.legacy_digest)
            if generation and any(self._get(_part_key(key, generation, i)) is not None for i in range(_MAX_PARTS)):
                raise ApprovalError(code="APPROVAL_PART_CONFLICT")
            persist_intent(intent)
            self._publish(key, record, generation=generation)
        return intent

    def verify_intent(self, intent: DurableWriteIntent) -> None:
        """Authenticate a scoped receipt with the key read under the service lock (#713)."""
        with self._service_lock():
            self._verify_intent(intent)

    def _verify_intent(self, intent: DurableWriteIntent) -> None:
        if not hmac.compare_digest(self._intent_signature(intent), intent.signature):
            raise ApprovalError(code="APPROVAL_INTENT_INVALID")

    def revoke_exact_durable(self, intent: DurableWriteIntent) -> bool:
        key = f"durable:{intent.workspace_digest}"
        with self._service_lock():
            self._verify_intent(intent)
            if self._get(f"durable:{intent.legacy_digest}") is not None:
                raise ApprovalError(code="LEGACY_APPROVAL_PRESENT", detail=_LEGACY_PRESENT_DETAIL)
            published = self._get(key)
            if published is not None:
                manifest = _parse_manifest(published, publication_key=key, hmac_key=self._hmac_key)
                if manifest is None:
                    record = _deserialize_approval_record(published, hmac_key=self._hmac_key)
                    self._require_exact_record(record, intent.workspace_digest, intent.approval_id)
                    if intent.generation is not None or _record_digest(published) != intent.record_digest:
                        raise ApprovalError(code="APPROVAL_RECORD_MISMATCH")
                elif (
                    manifest.generation != intent.generation
                    or manifest.payload_sha256 != intent.record_digest
                    or manifest.workspace_digest != intent.workspace_digest
                    or manifest.legacy_source_digest is not None
                    or len(manifest.part_lengths) != len(intent.part_digests)
                ):
                    raise ApprovalError(code="APPROVAL_RECORD_MISMATCH")
            parts = []
            if intent.generation is not None:
                for index, digest in enumerate(intent.part_digests):
                    name = _part_key(key, intent.generation, index)
                    value = self._get(name)
                    if value is not None:
                        if _record_digest(value) != digest:
                            raise ApprovalError(code="APPROVAL_PART_CONFLICT")
                        parts.append(name)
            if published is not None:
                self._delete(key)
            for part in parts:
                self._delete(part)
            return published is not None or bool(parts)

    def write_durable(self, record: ApprovalRecord) -> None:
        """Write a durable approval record.

        Replacing a migrated record first deletes its authenticated legacy source (confirmed), so revoking the
        replacement later cannot expose that legacy record to lookup. An unauthenticated previous value names no
        legacy source and is replaced as it is (after rotate-key every value is unauthenticated).
        """
        key = f"durable:{record.workspace_digest}"
        with self._service_lock():
            _policy_serialization(record)
            self._require_current_signature(record.record_hmac, compute_record_hmac(record, hmac_key=self._hmac_key))
            try:
                legacy_digest = self._legacy_source(key)
            except ApprovalError as exc:
                if exc.code not in {"RECORD_CORRUPT", "INTEGRITY_FAILURE"}:
                    raise
                legacy_digest = None
            if legacy_digest is not None:
                self._unpublish(f"durable:{legacy_digest}")
            self._publish(key, record)

    def write_one_shot(self, record: ApprovalRecord, nonce: bytes) -> str:
        """Write a one-shot approval record and return the handle."""
        handle = derive_one_shot_handle(nonce)
        with self._service_lock():
            self._require_current_signature(record.record_hmac, compute_record_hmac(record, hmac_key=self._hmac_key))
            self._publish(f"oneshot:{handle}", record)
        return handle

    # --- Keyring access: typed failures, bounded parts, publication last. Callers hold the service lock. ---

    def _get(self, key: str) -> str | None:
        try:
            return self._keyring.get_password(self._service_name, key)
        except Exception as exc:  # noqa: BLE001 - every backend failure becomes a typed refusal
            raise ApprovalError(code="APPROVAL_STORE_READ_FAILED", detail=_backend_failure(exc)) from None

    def _set(self, key: str, value: str) -> None:
        try:
            self._keyring.set_password(self._service_name, key, value)
        except Exception as exc:  # noqa: BLE001 - every backend failure becomes a typed refusal
            raise ApprovalError(code="APPROVAL_STORE_WRITE_FAILED", detail=_backend_failure(exc)) from None

    def _delete(self, key: str) -> None:
        """Delete an entry and confirm it is gone. Backends differ on deleting a missing entry, so absence decides."""
        failure = ""
        try:
            self._keyring.delete_password(self._service_name, key)
        except Exception as exc:  # noqa: BLE001 - a missing entry raises on some backends; the read below decides
            failure = _backend_failure(exc)
        if self._get(key) is not None:
            raise ApprovalError(code="DELETION_FAILED", detail=failure)

    def _delete_parts(self, key: str, raw: str | None) -> None:
        """Best-effort removal of the parts a publication value names; unreferenced parts authorize nothing."""
        generation = _part_generation(raw)
        if generation is None:
            return
        for index in range(_MAX_PARTS):
            try:
                self._delete(_part_key(key, generation, index))
            except ApprovalError:
                pass

    def _read(self, key: str) -> tuple[str, _PartsManifest | None] | None:
        """Return the canonical record JSON published at `key` and its manifest, or None; fail closed on any defect.

        The caller holds the service lock, so no replacement or deletion removes parts mid-read.
        """
        raw = self._get(key)
        if raw is None:
            return None
        manifest = _parse_manifest(raw, publication_key=key, hmac_key=self._hmac_key)
        payload = raw
        if manifest is not None:
            parts = [self._get(_part_key(key, manifest.generation, index)) for index in range(len(manifest.part_lengths))]
            for part, length in zip(parts, manifest.part_lengths, strict=True):
                if part is None or not part.isascii() or len(part) != length or _utf16_len(part) > MAX_KEYRING_VALUE_UTF16_BYTES:
                    raise ApprovalError(code="RECORD_CORRUPT", detail="approval part missing or invalid")
            payload = "".join(part for part in parts if part is not None)
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if not hmac.compare_digest(digest.encode(), manifest.payload_sha256.encode()):
                raise ApprovalError(code="INTEGRITY_FAILURE", detail="approval parts do not match their manifest")
        if not payload.isascii():
            raise ApprovalError(code="RECORD_CORRUPT", detail="approval record is not canonical ASCII JSON")
        if len(payload) > MAX_APPROVAL_RECORD_BYTES:
            raise ApprovalError(code="RECORD_CORRUPT", detail="approval record exceeds the size limit")
        return payload, manifest

    def _publish(self, key: str, record: ApprovalRecord, *, generation: str | None = None) -> str:
        """Publish a record at `key` and return its canonical JSON.

        A record that fits one keyring value is stored inline, as before #433. A larger one is written as two
        immutable generation-specific parts, each read back, then the authenticated manifest is published last and
        verified by a full read. A failure is rolled back and reported with its confirmed outcome (_rollback), so a
        partial record is never published and the previous approval is never claimed without a confirming read.
        """
        serialized = _policy_serialization(record)
        value, parts = serialized, {}
        if _utf16_len(serialized) > MAX_KEYRING_VALUE_UTF16_BYTES:
            generation = generation or secrets.token_hex(16)
            chunks = _part_payloads(serialized)
            parts = {_part_key(key, generation, index): chunk for index, chunk in enumerate(chunks)}
            workspace_digest, legacy_source_digest = _manifest_metadata(record)
            body: dict[str, object] = {
                "approval_parts": 1,
                "generation": generation,
                "legacy_source_digest": legacy_source_digest,
                "part_lengths": [len(chunk) for chunk in chunks],
                "payload_sha256": hashlib.sha256(serialized.encode("utf-8")).hexdigest(),
                "workspace_digest": workspace_digest,
            }
            body["manifest_hmac"] = _manifest_hmac(body, publication_key=key, hmac_key=self._hmac_key)
            value = _canonical_json(body)
        if any(_utf16_len(stored) > MAX_KEYRING_VALUE_UTF16_BYTES for stored in (value, *parts.values())):
            raise ApprovalError(code="RECORD_TOO_LARGE", detail="an approval part exceeds the keyring value limit")

        previous = self._get(key)
        key_written = False
        try:
            for part_key, chunk in parts.items():
                self._set(part_key, chunk)
                if self._get(part_key) != chunk:
                    raise ApprovalError(code="APPROVAL_STORE_WRITE_FAILED", detail="approval part read-back mismatch")
            key_written = True
            self._set(key, value)
            try:
                published = self._read(key)
            except ApprovalError as exc:
                raise ApprovalError(code="APPROVAL_STORE_WRITE_FAILED", detail=f"read-back verification failed ({exc.code})") from None
            if published is None or published[0] != serialized:
                raise ApprovalError(code="APPROVAL_STORE_WRITE_FAILED", detail="read-back verification failed")
        except ApprovalError as failure:
            raise self._rollback(failure, key, previous, parts, key_written=key_written) from None
        self._delete_parts(key, previous)
        return serialized

    def _rollback(
        self, failure: ApprovalError, key: str, previous: str | None, new_parts: Mapping[str, str], *, key_written: bool
    ) -> ApprovalError:
        """Undo a failed publication and return the error naming its confirmed outcome.

        A publication key that was never written still holds `previous`: the lock is held and parts use other keys
        (WinVault's slot re-save moves a value, never changes it), so it is left alone even when reads fail. Otherwise
        the outcome is confirmed by a read. It is decided before any cleanup, and cleanup failures never change it.
        An unknown outcome claims no invalidation: an inline value has no parts, and the same faults can block part
        deletion.
        """
        outcome = "unknown" if key_written else "kept"
        if key_written:
            try:
                if self._get(key) != previous:
                    if previous is None:
                        self._delete(key)
                    else:
                        self._set(key, previous)
            except ApprovalError:
                pass  # a restore can store and still raise; only the read below decides
            try:
                if self._get(key) == previous:
                    outcome = "kept"
            except ApprovalError:
                pass
        if outcome == "unknown":
            try:
                self._delete(key)
                outcome = "removed"
            except ApprovalError:
                pass
        for part_key in new_parts:
            try:
                self._delete(part_key)
            except ApprovalError:
                pass  # unreferenced, or behind an outcome already reported as unknown
        if outcome == "kept":
            kept = "previous approval unchanged" if previous is not None else "no approval was written"
            return ApprovalError(code=failure.code, detail=f"{failure.detail}; {kept}")
        if outcome == "removed":
            self._delete_parts(key, previous)
            return ApprovalError(
                code="APPROVAL_STORE_WRITE_FAILED",
                detail=f"{failure.detail}; the previous approval could not be restored and was removed; approve again",
            )
        return ApprovalError(
            code="APPROVAL_STORE_STATE_UNKNOWN",
            detail=(
                f"{failure.detail}; the approval entry could not be restored or removed, so it may hold the new "
                "approval, the previous one, or none; check it with optimus-trust inspect"
            ),
        )

    def _load(self, key: str) -> ApprovalRecord | None:
        """The verified record published at `key`; a manifest must repeat the record's own metadata."""
        published = self._read(key)
        if published is None:
            return None
        payload, manifest = published
        record = _deserialize_approval_record(payload, hmac_key=self._hmac_key)
        if manifest is not None and (manifest.workspace_digest, manifest.legacy_source_digest) != _manifest_metadata(record):
            raise ApprovalError(code="INTEGRITY_FAILURE", detail="approval manifest does not match its record")
        return record

    def _legacy_source(self, key: str) -> str | None:
        """The authenticated legacy source of the record published at `key`, without needing its parts.

        Raises RECORD_CORRUPT / INTEGRITY_FAILURE when the publication value cannot be authenticated.
        """
        raw = self._get(key)
        if raw is None:
            return None
        manifest = _parse_manifest(raw, publication_key=key, hmac_key=self._hmac_key)
        if manifest is not None:
            return manifest.legacy_source_digest
        return _manifest_metadata(_deserialize_approval_record(raw, hmac_key=self._hmac_key))[1]

    def _unpublish(self, key: str) -> None:
        """Delete a publication value and confirm it is gone, then its parts: once it is gone nothing authorizes."""
        raw = self._get(key)
        if raw is None:
            return
        self._delete(key)
        self._delete_parts(key, raw)

    @contextmanager
    def _service_lock(self, *, wait: bool = True, fresh: bool = True) -> Iterator[None]:
        """Serialize every operation on the approvals keyring service (#433).

        WinVaultKeyring.set_password re-saves whatever entry occupies the service's shared slot before it writes, so
        an unserialized writer could resurrect an entry another process had just consumed or revoked. Every process
        builds its store on the per-user approval runtime root, so they share this file. `wait` retries real
        contention until _LOCK_WAIT_SECONDS; otherwise one attempt. Any other lock failure is LOCK_FAILED at once. The lock
        itself is optimus_file_lock's (#532). Under the lock a keyring-sourced store rereads its key (`fresh`, #713);
        only key creation and rotation, which write the key, skip it.
        """
        lock = FileLock(self._runtime_root / "locks" / _LOCK_FILE_NAME)
        try:
            lock.acquire(wait=_LOCK_WAIT_SECONDS if wait else 0.0, poll=_LOCK_POLL_SECONDS)
        except LockBusy as exc:
            raise ApprovalError(code="LOCK_CONTENTION", detail="another consumer holds the lock") from exc
        except LockFault as exc:
            verb = "open" if exc.stage == "open" else "lock"
            raise ApprovalError(code="LOCK_FAILED", detail=f"cannot {verb} the approval lock file (errno {exc.errno})") from None
        try:
            if fresh and self._from_keyring:
                self._refresh_key()
            yield
        finally:
            lock.release()

    def lookup_durable(self, *, current_identity: WorkspaceIdentity) -> DurableApprovalLookup:
        """The verified v3 record for this workspace, or "legacy_reapproval_required" when there is none.

        Legacy (identity v2) approvals are never promoted (#433 R1, Bundle L): they predate the model-registry binding,
        so none can match today's snapshot, and promotion was the only way a revoked approval could come back. A record
        an earlier build already migrated still authorizes and reports "migrated".
        """
        with self._service_lock():
            record = self._load(f"durable:{current_identity.digest}")
        if record is None:
            return DurableApprovalLookup(record=None, state="legacy_reapproval_required")
        if record.policy_compatibility != LAUNCH_POLICY_COMPATIBILITY:
            raise ApprovalError(code="POLICY_MISMATCH")
        return DurableApprovalLookup(record=record, state="migrated" if record.migration_provenance is not None else "current")

    def durable_entry_present(self, workspace_digest: str) -> bool:
        """Whether any value is stored at a durable address, authenticated or not (inspect reports legacy debris)."""
        with self._service_lock():
            return self._get(f"durable:{workspace_digest}") is not None

    def consume_one_shot(self, handle: str, expected_snapshot_digest: str) -> ApprovalRecord:
        """Consume a one-shot record: lock, verify, delete, return.

        The entire read-verify-delete-confirm sequence is wrapped in a
        cross-platform file lock (msvcrt.locking on Windows, fcntl.flock on
        POSIX) per Plan 9.96 Step 3. Under the lock: verify handle/HMAC/
        snapshot/expiry, delete the record, confirm deletion, then return it.
        Crash or deletion failure leaves startup unauthorized. #433: the lock is
        the service lock, taken in one attempt before anything is read, so no
        record is peeked at outside it.
        """
        entry_key = f"oneshot:{handle}"

        with self._service_lock(wait=False):
            loaded = self._load(entry_key)
            if loaded is None:
                raise ApprovalError(code="ONE_SHOT_NOT_FOUND")
            record = loaded

            if record.schema_version != APPROVAL_SCHEMA_VERSION:
                raise ApprovalError(
                    code="ONE_SHOT_VERSION_MISMATCH",
                    detail="outstanding one-shot records must be reissued",
                )

            # Check policy compatibility.
            if record.policy_compatibility != LAUNCH_POLICY_COMPATIBILITY:
                raise ApprovalError(code="POLICY_MISMATCH")

            # Check expiry.
            if record.expires_at and datetime.now(timezone.utc) > record.expires_at:
                self._unpublish(entry_key)
                raise ApprovalError(code="APPROVAL_EXPIRED")

            # Check snapshot digest.
            if record.security_snapshot_digest != expected_snapshot_digest:
                raise ApprovalError(code="SNAPSHOT_MISMATCH")

            # Delete before returning (delete-before-use semantics); _unpublish confirms the deletion
            # (DELETION_FAILED if the record still exists) before removing any parts.
            self._unpublish(entry_key)
            return record

    def write_diagnostic_grant(self, grant: DiagnosticGrant) -> None:
        """Write a diagnostic grant."""
        data = {
            "grant_id": grant.grant_id,
            "workspace_digest": grant.workspace_digest,
            "approval_id": grant.approval_id,
            "launch_session_id": grant.launch_session_id,
            "expires_at": grant.expires_at.isoformat(),
            "record_hmac": grant.record_hmac,
        }
        serialized = json.dumps(data, sort_keys=True, separators=(",", ":"))
        entry_key = f"grant:{grant.grant_id}"
        with self._service_lock():
            self._require_current_signature(grant.record_hmac, compute_grant_hmac(grant, hmac_key=self._hmac_key))
            self._set(entry_key, serialized)

    def consume_diagnostic_grant(self, grant_id: str, launch_session_id: str) -> DiagnosticGrant:
        """Consume a diagnostic grant: verify session, delete, return."""
        with self._service_lock():
            return self._consume_diagnostic_grant(grant_id, launch_session_id)

    def _consume_diagnostic_grant(self, grant_id: str, launch_session_id: str) -> DiagnosticGrant:
        entry_key = f"grant:{grant_id}"
        raw = self._get(entry_key)
        if raw is None:
            raise ApprovalError(code="GRANT_NOT_FOUND")

        try:
            data = json.loads(raw)
            if (
                not isinstance(data, dict)
                or any(type(data[name]) is not str for name in _GRANT_STR_FIELDS)
                or not _is_hex64(data["record_hmac"])
            ):
                raise TypeError("diagnostic grant field types")
            grant = DiagnosticGrant(
                grant_id=data["grant_id"],
                workspace_digest=data["workspace_digest"],
                approval_id=data["approval_id"],
                launch_session_id=data["launch_session_id"],
                expires_at=datetime.fromisoformat(data["expires_at"]),
                record_hmac=data["record_hmac"],
            )
            if grant.expires_at.tzinfo is None:
                raise ValueError("diagnostic grant expiry must carry a UTC offset")
            matches = hmac.compare_digest(grant.record_hmac, compute_grant_hmac(grant, hmac_key=self._hmac_key))
        except (ValueError, RecursionError, KeyError, OverflowError, TypeError) as exc:
            raise ApprovalError(code="GRANT_CORRUPT") from exc

        if not matches:
            raise ApprovalError(code="GRANT_INTEGRITY_FAILURE", detail="grant HMAC mismatch")

        if grant.launch_session_id != launch_session_id:
            raise ApprovalError(code="GRANT_SESSION_MISMATCH")

        if datetime.now(timezone.utc) > grant.expires_at:
            self._delete(entry_key)
            raise ApprovalError(code="GRANT_EXPIRED")

        # Delete before returning.
        self._delete(entry_key)
        return grant

    def revoke_workspace(self, workspace_digest: str, *, legacy_digest: str) -> None:
        """Revoke a workspace's durable approval at the addresses below; on return each is confirmed absent.

        REVOKE_REACH, word for word: "optimus-trust revoke reaches this workspace's resolved current durable address
        always, its current legacy address when the workspace identity resolves, and a legacy source only when the
        authenticated inline record or authenticated multipart manifest names one; it never touches a receipt file, and
        legacy records at other addresses are not reachable." Lookup never reads legacy addresses, so those are inert.

        `legacy_digest` is the workspace's current legacy (identity v2) address, which the caller resolved from the
        workspace itself: it is deleted whatever it holds, authenticated or not, as is the legacy source an
        authenticated record names in its provenance. Deletion is the safe direction, and lookup never promotes legacy
        approvals (#433 R1), so an entry that cannot be authenticated is deleted too. Legacy addresses go first, so a
        failure while deleting them leaves the v3 entry in place (pinned by a test); any failure raises, and then
        nothing is claimed about what remains (revoke again). A backend read failure is raised as such and is never
        treated as damage.
        """
        entry_key = f"durable:{workspace_digest}"
        with self._service_lock():
            try:
                source = self._legacy_source(entry_key)
            except ApprovalError as exc:
                if exc.code not in {"RECORD_CORRUPT", "INTEGRITY_FAILURE"}:
                    raise
                source = None
            for digest in dict.fromkeys(d for d in (legacy_digest, source) if d):
                self._unpublish(f"durable:{digest}")
            self._unpublish(entry_key)

    def rotate_hmac_key(self) -> None:
        """Rotate the HMAC integrity key.

        WARNING: This invalidates all existing approval records.
        """
        key = secrets.token_bytes(32)
        with self._service_lock(fresh=False):
            self._get(_HMAC_KEY_ENTRY)  # a backend read failure stops the rotation; the old value is never decoded
            self._write_key(key)
            self._hmac_key, self._from_keyring = key, True


# --- P11-FU-9 client-MCP ceremony helpers (CLI display + keyed fingerprints) ---

# Must match optimus.mcp.client_config credential fingerprint domain so manual
# ceremony fingerprints bind to the same identity surface as normalization.
_CLIENT_MCP_CREDENTIAL_FP_DOMAIN = b"p11-fu-9-client-mcp-credential-fingerprint-v1"


@dataclass(frozen=True)
class ClientMcpReviewDisplay:
    """Safe ceremony display inputs — names and fingerprints only, never raw values."""

    workspace_digest: str
    session_id: str
    received_at: str
    server_name: str
    transport: str
    canonical_target: str
    credential_field_names: tuple[str, ...]
    credential_name_fingerprints: tuple[str, ...]
    rendered_fingerprint: str
    provenance: str = "client_supplied_acp"
    scanner_rule_ids: tuple[str, ...] = ()


def compute_client_mcp_credential_fingerprint(
    value: str,
    *,
    kind: str,
    name: str,
    index: int,
    hmac_key: bytes,
) -> str:
    """Domain-separated HMAC fingerprint keyed by kind, canonical name, and index."""
    msg = _CLIENT_MCP_CREDENTIAL_FP_DOMAIN + b"\0" + f"{kind}\0{name}\0{index}\0{value}".encode("utf-8")
    return hmac.new(hmac_key, msg, hashlib.sha256).hexdigest()


def format_client_mcp_review_lines(display: ClientMcpReviewDisplay) -> tuple[str, ...]:
    """Render operator-facing review lines with names/fingerprints only."""
    names = ", ".join(display.credential_field_names) if display.credential_field_names else "(none)"
    fingerprints = ", ".join(display.credential_name_fingerprints) if display.credential_name_fingerprints else "(none)"
    rules = ", ".join(display.scanner_rule_ids) if display.scanner_rule_ids else "(none)"
    return (
        "optimus-trust: client MCP candidate for review:",
        f"  Provenance: {display.provenance}",
        f"  Session: {display.session_id or '(manual)'}",
        f"  Workspace digest: {display.workspace_digest[:16]}...",
        f"  Received-at: {display.received_at or '(not provided)'}",
        f"  Server: {display.server_name}",
        f"  Transport: {display.transport}",
        f"  Canonical target: {display.canonical_target}",
        f"  Credential field names: {names}",
        f"  Credential fingerprints: {fingerprints}",
        f"  Identity fingerprint: {display.rendered_fingerprint}",
        f"  Scanner rules: {rules}",
    )
