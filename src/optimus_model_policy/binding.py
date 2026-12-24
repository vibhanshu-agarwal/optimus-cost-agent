"""Trusted registry composition and the per-request route binding (Plan 12.2 Task 5).

Shared by the host, the launch gate and the Gateway, so each side computes the same digests from the
same code. Enforcement is active (Plan 12.2 closure plan v3; the operator's approval of the offline scope
and policy, #237 6249169293): :func:`trusted_snapshot` composes the packaged defaults, whose reviewed hash is
``experimental.SHIPPED_DEFAULTS_HASH``; launch approvals and Gateway manifests bind it and the Gateway
enforces it. It was built inactive (operator decision 2026-10-02). Activation stays a reviewed code change,
never an environment variable, file or caller field. The operator's registry override (ADR-025, ADR-004 option C)
changes what the snapshot holds, never whether it is enforced, and counts only through the effective hash the
operator approves in the launch approval.

Trust flows one way. The launch gate composes the snapshot, folds :func:`approval_literal` into the
HMAC-protected approval (so the operator approves that exact effective hash) and signs it into the
Gateway child manifest; the Gateway composes its own snapshot and refuses to start unless the two
agree. A ``registry_hash`` in a request is only the caller's view, checked against that trusted
snapshot; it never grants anything.

Plan 12.2 test composition (closure release supplement V2, 2026-10-04): a launch may instead name one
of the reviewed, source-owned profiles in :mod:`optimus_model_policy.test_profiles`. That is this
same reviewed-code route, not caller-supplied activation: a fixed name selects packaged data with a
pinned effective hash, both sides compose it independently, and it enforces only after the operator
approves that exact hash in the HMAC launch approval and signed manifest. ``ENFORCEMENT_ACTIVE`` and
:func:`trusted_snapshot` are unchanged by it, and no file path, hash or environment value supplied
by a caller is accepted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from optimus_model_policy.capacity import Message
from optimus_model_policy.registry import ModelEntry, RegistrySnapshot, load_registry

__all__ = [
    "APPROVAL_LITERAL_NAME",
    "AUTO_COMPOSITION",
    "COMPOSITION_LITERAL_NAME",
    "ATTEMPT_COMPLETED",
    "ATTEMPT_NOT_SENT",
    "ATTEMPT_OUTCOMES",
    "ATTEMPT_REJECTED",
    "ATTEMPT_UNCERTAIN",
    "ENFORCEMENT_ACTIVE",
    "GATEWAY_REQUEST_BUDGET_SECONDS",
    "HOST_GATEWAY_TIMEOUT_SECONDS",
    "MAX_ROUTE_ATTEMPTS",
    "OPERATOR_OVERRIDE_FILENAME",
    "ROUTE_BINDING_VERSION",
    "UPSTREAM_ATTEMPT_TIMEOUT_SECONDS",
    "WIRE_QUANTIZATIONS",
    "WIRE_REASONING_EFFORTS",
    "BindingError",
    "DisclosureAuthorization",
    "RouteBinding",
    "approval_literal",
    "auto_approval_literal",
    "auto_snapshot",
    "compose_trusted_snapshot",
    "disclosure_key",
    "issue_disclosure",
    "operator_override",
    "payload_digest",
    "refusal_text",
    "route_digest",
    "trusted_approval_literal",
    "trusted_snapshot",
    "use_operator_override",
    "verify_disclosure",
]

ENFORCEMENT_ACTIVE: Final = True
"""Registry enforcement and its default model (closure plan v3): on, over the reviewed packaged defaults."""

APPROVAL_LITERAL_NAME: Final = "_model_registry"
"""The security-literal name under which a launch approval binds the effective registry hash."""

COMPOSITION_LITERAL_NAME: Final = "_composition"
"""The security-literal name under which an Auto launch's approval also binds its composition (Plan 12.4 Design 1):
equal hashes never mean shared authority, as with a test profile's name."""

AUTO_COMPOSITION: Final = "auto"
AUTO_OVERLAY_FILENAME: Final = "auto_overlay.yaml"

_APPROVAL_LITERAL_PREFIX: Final = "optimus-model-registry-v1:"
ROUTE_BINDING_VERSION: Final = 1
"""Wire version of the ``route_binding`` request field. Other versions are rejected, not ignored."""

_DISCLOSURE_KEY_DOMAIN: Final = b"plan12-contributor-disclosure-key-v1"
_DISCLOSURE_MAC_DOMAIN: Final = b"plan12-contributor-disclosure-v1"
_HEX_DIGEST_LENGTH: Final = 64
_PURPOSE: Final = re.compile(r"(?=.{3,64}\Z)[a-z][a-z0-9_]*(\.[a-z0-9_]+)+")  # the capture contract's purpose shape, bounded


class BindingError(ValueError):
    """A trusted-composition or route-binding failure, identified by a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


# --- Trusted composition ---------------------------------------------------------------------------


def packaged_defaults() -> Path:
    return Path(__file__).with_name("defaults.yaml")


OPERATOR_OVERRIDE_FILENAME: Final = "model-registry.yaml"
"""The operator's registry override (ADR-004 option C; ADR-025): one file in the trusted operator config root."""

_operator_override: Path | None = None


def operator_override(config_root: Path) -> Path | None:
    """The operator's override in the trusted ``config_root``, or None when there is none. Only a regular file
    counts: a symlink or any other kind of entry is refused, never followed."""
    path = config_root / OPERATOR_OVERRIDE_FILENAME
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise BindingError("OPERATOR_OVERRIDE_UNSAFE", "the operator registry override must be a regular file")
    return path if path.is_file() else None


def use_operator_override(path: Path | None) -> None:
    """Fix the operator override this process composes its trusted snapshot with (ADR-025). The launch gate sets it
    from the trusted config root it resolved; the Gateway sets it from its signed launch's argument. The override
    counts only through the effective hash the operator approved, which the Gateway compares with its manifest."""
    global _operator_override
    _operator_override = path


def load_launch_registry(defaults: Path, *overlays: Path, operator: Path | None = None) -> RegistrySnapshot:
    """Translate I/O failures from the installation files. The public loader keeps its caller-file contract."""
    try:
        return load_registry(defaults, *overlays, operator=operator)
    except OSError as exc:
        raise BindingError("PACKAGED_REGISTRY_READ_FAILED", "cannot read the installed model registry") from exc


def compose_trusted_snapshot(defaults: Path, override: Path | None = None) -> RegistrySnapshot:
    """Load the registry a launch may trust: the defaults, then the operator override if any. Fixture policies never
    activate."""
    snapshot = load_launch_registry(defaults, operator=override)
    if snapshot.policy.fixture:
        raise BindingError("FIXTURE_POLICY", "a fixture registry cannot be trusted at launch")
    return snapshot


def trusted_snapshot() -> RegistrySnapshot | None:
    """The snapshot this install enforces (with this process's operator override), or None while enforcement is
    inactive."""
    if not ENFORCEMENT_ACTIVE:
        return None
    return compose_trusted_snapshot(packaged_defaults(), _operator_override)


def refusal_text(exc: Exception) -> str:
    """What a launch may show for a refused registry: its code alone, since a detail can quote the file. A file that could
    not be read as text has only its name in the detail, so that is shown too (#726)."""
    code = getattr(exc, "code", type(exc).__name__)
    return str(exc) if code in ("OVERRIDE_READ_FAILED", "OVERRIDE_NOT_UTF8", "PACKAGED_REGISTRY_READ_FAILED") else code


def approval_literal(snapshot: RegistrySnapshot) -> str:
    """The bounded value a launch approval and a Gateway manifest bind: schema version and hash."""
    return _APPROVAL_LITERAL_PREFIX + snapshot.effective_hash


def trusted_approval_literal() -> str | None:
    snapshot = trusted_snapshot()
    return None if snapshot is None else approval_literal(snapshot)


def auto_snapshot() -> RegistrySnapshot | None:
    """The ``auto`` composition (Plan 12.4 Design 1, ADR-028): the shipped defaults, then the shipped Auto overlay,
    then this process's operator override; None while enforcement is inactive. ``trusted_snapshot()`` stays the
    ordinary composition."""
    if not ENFORCEMENT_ACTIVE:
        return None
    snapshot = load_launch_registry(packaged_defaults(), Path(__file__).with_name(AUTO_OVERLAY_FILENAME), operator=_operator_override)
    if snapshot.policy.fixture:
        raise BindingError("FIXTURE_POLICY", "a fixture registry cannot be trusted at launch")
    return snapshot


def auto_approval_literal() -> str | None:
    snapshot = auto_snapshot()
    return None if snapshot is None else approval_literal(snapshot)


# --- Digests ---------------------------------------------------------------------------------------


def _sha256_canonical(value: Any) -> str:
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def route_digest(model_id: str, entry: ModelEntry) -> str:
    """Identity of one model's approved route: its endpoint allow-set and routing controls."""
    return _sha256_canonical({"model": model_id, "route": entry.route.model_dump(mode="json")})


def payload_digest(
    model_id: str,
    messages: Sequence[Message],
    output_cap: int,
    *,
    reasoning: str | None,
    prompt_cache: str | None = None,
    cache_prefix_chars: int | None = None,
) -> str:
    """Identity of the final upstream payload, after every host and Gateway transformation: model,
    messages, output cap and the approved reasoning setting it is sent with. Only ``top_level`` caching
    and a named prefix change those bytes, so only they change this digest."""
    payload = {
        "model": model_id,
        "messages": [[message.role, message.content] for message in messages],
        "output_cap": output_cap,
        "reasoning": reasoning,
    }
    if cache_prefix_chars is not None:
        return _sha256_canonical({**payload, "prompt_cache": "prefix", "cache_prefix_chars": cache_prefix_chars})
    return _sha256_canonical({**payload, "prompt_cache": prompt_cache} if prompt_cache == "top_level" else payload)


# --- Upstream wire mapping and attempts ------------------------------------------------------------

WIRE_REASONING_EFFORTS: Final = frozenset({"max", "xhigh", "high", "medium", "low", "minimal", "none"})
"""Reasoning levels OpenRouter's ``reasoning.effort`` request field expresses. A route's approved
level must be one of these, or the request could not carry it."""

WIRE_QUANTIZATIONS: Final = frozenset({"int4", "int8", "fp4", "mxfp4", "nvfp4", "fp6", "fp8", "mxfp8", "fp16", "bf16", "fp32", "unknown"})
"""Values OpenRouter's ``provider.quantizations`` filter accepts. A recorded quantization outside this
set could not be expressed, so the route could never be constrained to it."""

MAX_ROUTE_ATTEMPTS: Final = 2
"""Provider attempts per host model request under enforcement: one primary attempt plus at most one
identical-payload recovery attempt, and only after an attempt that certainly reached no model (Task 1
contracts §4: a finite bound of 2; §6: an uncertain, possibly billed attempt is never re-sent)."""

UPSTREAM_ATTEMPT_TIMEOUT_SECONDS: Final = 60.0
"""How long the Gateway waits for one upstream attempt: a model, a decision or a tool provider."""

GATEWAY_REQUEST_BUDGET_SECONDS: Final = MAX_ROUTE_ATTEMPTS * UPSTREAM_ATTEMPT_TIMEOUT_SECONDS
"""The Gateway's upstream-dispatch budget for one host request: each upstream attempt is waited for no longer than its
deadline (``optimus_gateway.upstream_client.AttemptDeadline``), and none is dispatched that could still be running after
this budget (``request_budget_admits``). The Gateway's own processing (reading the request, the Stage C ledger, logging,
writing the reply) is outside it."""

HOST_GATEWAY_TIMEOUT_SECONDS: Final = GATEWAY_REQUEST_BUDGET_SECONDS + 15.0
"""How long the host waits for one Gateway reply: the upstream-dispatch budget plus 15 s of slack for the Gateway's own
processing, enough while that processing and its storage are responsive. Any shorter, and a reply the provider already
billed can be abandoned while the Gateway still works on it, its cost then recorded as unknown (#397 live Z2: a 30 s
host wait against a 60 s attempt)."""

ATTEMPT_COMPLETED: Final = "completed"
ATTEMPT_NOT_SENT: Final = "not_sent"
ATTEMPT_REJECTED: Final = "rejected"
ATTEMPT_UNCERTAIN: Final = "uncertain"
ATTEMPT_OUTCOMES: Final = frozenset({ATTEMPT_COMPLETED, ATTEMPT_NOT_SENT, ATTEMPT_REJECTED, ATTEMPT_UNCERTAIN})
"""How one provider attempt ended. ``not_sent``: the request never left (no model ran, nothing billed).
``rejected``: the provider refused it before any model ran. ``uncertain``: it may have run and been
billed (a timeout, a broken connection, a server error or an unreadable reply), so its cost is unknown.
``completed``: a reply with verified usage."""


# --- Contributor disclosure ------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DisclosureAuthorization:
    """The host's binding of a Contributor notice to one request, route and payload.

    It is an integrity binding under the per-launch key the host and Gateway share, not independent
    proof: anything holding the launch's bearer secret can mint one, so the guarantee is that the host
    component delivering the notice issues it for exactly this payload. One authorization covers
    identical-payload transport retries on the same route; a changed payload, another route,
    maintenance or a fallback needs a new notice and a new authorization.
    """

    route_digest: str
    payload_digest: str
    mac: str


def disclosure_key(shared_secret: str) -> bytes:
    """Per-launch key, derived from the secret host and Gateway already share for this launch."""
    return hmac.new(shared_secret.encode("utf-8"), _DISCLOSURE_KEY_DOMAIN, hashlib.sha256).digest()


def _disclosure_mac(key: bytes, *, request_id: str, model_id: str, route: str, payload: str) -> str:
    # Each field is length-prefixed, so no request or model text can shift a field boundary.
    fields = (request_id.encode("utf-8"), model_id.encode("utf-8"), route.encode("ascii"), payload.encode("ascii"))
    message = _DISCLOSURE_MAC_DOMAIN + b"".join(len(field).to_bytes(4, "big") + field for field in fields)
    return hmac.new(key, message, hashlib.sha256).hexdigest()


def issue_disclosure(key: bytes, *, request_id: str, model_id: str, route: str, payload: str) -> DisclosureAuthorization:
    """Called by the host only after it has delivered the Contributor notice for this payload."""
    return DisclosureAuthorization(
        route_digest=route,
        payload_digest=payload,
        mac=_disclosure_mac(key, request_id=request_id, model_id=model_id, route=route, payload=payload),
    )


def verify_disclosure(
    key: bytes, authorization: DisclosureAuthorization, *, request_id: str, model_id: str, route: str, payload: str
) -> bool:
    if authorization.route_digest != route or authorization.payload_digest != payload:
        return False
    expected = _disclosure_mac(key, request_id=request_id, model_id=model_id, route=route, payload=payload)
    return hmac.compare_digest(authorization.mac, expected)


# --- Route binding (wire) --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RouteBinding:
    """The host's per-request binding: the snapshot it composed, its request identity, the output
    cap it reserved, for a Contributor route its disclosure authorization and, on a ``prefix`` caching route,
    where the stable prefix ends: a count of Unicode code points of the final flattened input."""

    registry_hash: str
    request_id: str
    output_cap: int
    disclosure: DisclosureAuthorization | None = None
    cache_prefix_chars: int | None = None
    purpose: str | None = None
    reasoning: str | None = None
    """A purpose-scoped reasoning setting and the purpose it is approved for (``ModelEntry.purpose_reasoning``; CP4
    review 10), both or neither. Neither: the entry's default reasoning."""

    def to_wire(self) -> dict[str, Any]:
        wire: dict[str, Any] = {
            "version": ROUTE_BINDING_VERSION,
            "registry_hash": self.registry_hash,
            "request_id": self.request_id,
            "output_cap": self.output_cap,
        }
        if self.disclosure is not None:
            wire["disclosure"] = {
                "route_digest": self.disclosure.route_digest,
                "payload_digest": self.disclosure.payload_digest,
                "mac": self.disclosure.mac,
            }
        if self.cache_prefix_chars is not None:
            wire["cache_prefix_chars"] = self.cache_prefix_chars
        if self.reasoning is not None:
            wire["purpose"], wire["reasoning"] = self.purpose, self.reasoning
        return wire

    @classmethod
    def from_wire(cls, raw: object) -> RouteBinding:
        """Strict parse: unknown fields, other versions and malformed values are rejected."""
        if not isinstance(raw, Mapping):
            raise BindingError("BINDING_MALFORMED", "route_binding must be an object")
        _exact_keys(
            raw,
            required={"version", "registry_hash", "request_id", "output_cap"},
            optional={"disclosure", "cache_prefix_chars", "purpose", "reasoning"},
        )
        version = raw["version"]
        if isinstance(version, bool) or not isinstance(version, int):
            raise BindingError("BINDING_MALFORMED", "version must be an integer")
        if version != ROUTE_BINDING_VERSION:
            raise BindingError("BINDING_VERSION_UNSUPPORTED", f"route_binding version {version!r}")
        output_cap = raw["output_cap"]
        if isinstance(output_cap, bool) or not isinstance(output_cap, int):
            raise BindingError("BINDING_MALFORMED", "output_cap must be an integer")
        request_id = raw["request_id"]
        if not isinstance(request_id, str) or not request_id.strip():
            raise BindingError("BINDING_MALFORMED", "request_id must be a non-empty string")
        disclosure = None
        if raw.get("disclosure") is not None:
            item = raw["disclosure"]
            if not isinstance(item, Mapping):
                raise BindingError("BINDING_MALFORMED", "disclosure must be an object")
            _exact_keys(item, required={"route_digest", "payload_digest", "mac"}, optional=set())
            disclosure = DisclosureAuthorization(
                route_digest=_hex_digest(item["route_digest"], "route_digest"),
                payload_digest=_hex_digest(item["payload_digest"], "payload_digest"),
                mac=_hex_digest(item["mac"], "mac"),
            )
        cache_prefix_chars = raw.get("cache_prefix_chars")
        if cache_prefix_chars is not None and (
            isinstance(cache_prefix_chars, bool) or not isinstance(cache_prefix_chars, int) or cache_prefix_chars <= 0
        ):
            raise BindingError("BINDING_MALFORMED", "cache_prefix_chars must be a positive integer")
        purpose, reasoning = raw.get("purpose"), raw.get("reasoning")
        if (purpose is None) != (reasoning is None):
            raise BindingError("BINDING_MALFORMED", "purpose and reasoning are bound together or not at all")
        if purpose is not None and not (isinstance(purpose, str) and _PURPOSE.fullmatch(purpose)):
            raise BindingError("BINDING_MALFORMED", "purpose must be a dotted lowercase name")
        if reasoning is not None and not (isinstance(reasoning, str) and reasoning in WIRE_REASONING_EFFORTS):
            raise BindingError("BINDING_MALFORMED", "reasoning must be an upstream reasoning level")
        return cls(
            registry_hash=_hex_digest(raw["registry_hash"], "registry_hash"),
            request_id=request_id,
            output_cap=output_cap,
            disclosure=disclosure,
            cache_prefix_chars=cache_prefix_chars,
            purpose=purpose,
            reasoning=reasoning,
        )


def _exact_keys(raw: Mapping[Any, Any], *, required: set[str], optional: set[str]) -> None:
    keys = set(raw)
    missing = required - keys
    if missing:
        raise BindingError("BINDING_MALFORMED", f"missing {sorted(missing)}")
    unknown = keys - required - optional
    if unknown:
        raise BindingError("BINDING_MALFORMED", f"unknown fields ({len(unknown)})")  # never the caller's names


def _hex_digest(value: object, field: str) -> str:
    if not isinstance(value, str) or len(value) != _HEX_DIGEST_LENGTH or any(character not in "0123456789abcdef" for character in value):
        raise BindingError("BINDING_MALFORMED", f"{field} must be a lower-case SHA-256 hex digest")
    return value
