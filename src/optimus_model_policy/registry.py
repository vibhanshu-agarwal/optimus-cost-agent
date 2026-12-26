"""The curated model registry (ADR-004): strict YAML, a typed immutable schema and its effective hash.

Reviewed defaults ship with the package; an optional operator override is combined over them by
declared keys (maps combine, lists replace). The YAML loader rejects every feature that could make
two readers see different data: duplicate keys at any depth, anchors, aliases, ``<<`` merge keys
(quoted or not), non-string keys and any tag outside plain str/int/float/bool/null/map/seq. The
combined result is validated against a strict schema that forbids unknown fields and loose types
(a quoted or boolean integer, a float count), then hashed from its canonical JSON with numbers in
normalized form, so formatting alone (``0.10`` or ``0.1``) never changes the effective snapshot.

This module is neutral: it imports nothing from ``optimus``, ``optimus_gateway`` or
``optimus_security``, so the host and the Gateway share one validator.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Hashable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal, get_args, get_origin

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    ValidationError,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)

if TYPE_CHECKING:
    from pydantic_core import ErrorDetails

__all__ = [
    "CACHE_WRITE_INPUT_MULTIPLIER",
    "Admission",
    "Capabilities",
    "ContextBudget",
    "DataUse",
    "EmpiricalEstimateAdmission",
    "Endpoint",
    "EstimatorProfile",
    "MEMORY_PURPOSES",
    "ModelEntry",
    "Origin",
    "Policy",
    "Prices",
    "ProviderFamilyAdmission",
    "RegistryError",
    "RegistrySnapshot",
    "Role",
    "Route",
    "SummaryReceipt",
    "Tier",
    "load_registry",
    "reasoning_for",
]

MAX_CONTEXT_CEILING_TOKENS = 262_144
"""ADR-003's total context ceiling, output reserve included once."""

CACHE_WRITE_INPUT_MULTIPLIER = Decimal("1.25")
"""A five-minute cache write costs this many times ordinary input, by the qualified provider's documentation. The Gateway's reservation
and the host's model-aware context budget (Plan 12.14) both price a possible write with it."""

SUMMARY_FORMAT = "context-summary-v1"
"""The accepted host-wrapped plain-text summary format (Task 1 contracts §3)."""

# The rest of a summarizer qualification key (Task 1 contracts §3; Plan 12.2 Task 8). A receipt
# qualifies a route only for these exact values: a changed prompt, assessment or fixture invalidates
# every receipt until the check is run and reviewed again. They are pinned here so this neutral package
# need not import the engine; a cross-check test keeps them equal to the engine's prompt, the offline
# assessment's version (tools/evaluate_context_summarizer.py, bound to its reviewed rubric) and the
# fixture's canonical digest. A receipt judged by a lexical validator never matches.
SUMMARY_PROMPT_DIGEST = (
    "6d1b4e77d77f1a7331932633dbc39ae4f1c3bf5c4a79acf8aed9873b410902db"  # pragma: allowlist secret - public prompt digest
)
SUMMARY_VALIDATOR = "context-summary-assessment-v1.1"
# calculator-constraints-v2: v1 with the runtime summary output allocation (8,192 tokens, ADR-018).
SUMMARY_FIXTURE_DIGEST = (
    "f32fd04d25461f435daff8c39049b2468afe3e407e1c4a3a41c9992f3b5e8f19"  # pragma: allowlist secret - public fixture digest
)


class RegistryError(Exception):
    """The registry could not be loaded. ``code`` is ``YAML_REJECTED``, ``OVERRIDE_READ_FAILED``, ``OVERRIDE_NOT_UTF8``,
    ``OVERRIDE_BUDGET_REFUSED`` or ``SCHEMA_INVALID``. ``detail`` never quotes the file: it names schema fields, and gives an
    entry's position or a line number for anything else (#726)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class Origin(StrEnum):
    CHINA = "china"
    NON_CHINA = "non-china"


class Tier(StrEnum):
    ULTRA_CHEAP = "ultra-cheap"
    CHEAP = "cheap"
    REVIEW = "review"


class Role(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    COMPLEX = "complex"
    ESCALATION = "escalation"
    SUMMARIZER = "summarizer"
    REVIEWER = "reviewer"
    CLASSIFIER = "classifier"


IMPLEMENTER_ROLES = frozenset({Role.EASY, Role.MEDIUM, Role.COMPLEX, Role.ESCALATION})
DORMANT_ROLES = frozenset({Role.REVIEWER})
"""Reviewer awaits its artifact contract (ADR-008). The classifier is active wherever a composition assigns it (Plan
12.4 v7 Design 1): the shipped defaults assign none; the pilot's ``evaluation`` and the ``auto`` compositions do."""

CLASSIFIER_REQUEST_BOUND_TOKENS = 8_192
"""The classifier's complete-request bound, frozen with its input contract (Plan 12.4 v7 Design 3): a classifier
model's window must reach this instead of the global context ceiling."""

ReserveClass = Literal["implementer", "summarizer", "reviewer", "classifier"]


def reserve_class(role: Role) -> ReserveClass:
    if role in IMPLEMENTER_ROLES:
        return "implementer"
    return role.value  # type: ignore[return-value]


# --- Strict YAML -----------------------------------------------------------------------------------

_ALLOWED_TAGS = frozenset(
    {
        "tag:yaml.org,2002:str",
        "tag:yaml.org,2002:int",
        "tag:yaml.org,2002:float",
        "tag:yaml.org,2002:bool",
        "tag:yaml.org,2002:null",
        "tag:yaml.org,2002:seq",
        "tag:yaml.org,2002:map",
    }
)
_MERGE_TAG = "tag:yaml.org,2002:merge"


def _line(node: yaml.Node) -> str:
    return f"line {node.start_mark.line + 1}"


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that also refuses anchors, aliases, merge keys, duplicates and non-plain tags."""

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            raise RegistryError("YAML_REJECTED", "aliases are not allowed")
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise RegistryError("YAML_REJECTED", "anchors are not allowed")
        return super().compose_node(parent, index)

    def construct_object(self, node: Any, deep: bool = False) -> Any:
        if node.tag not in _ALLOWED_TAGS and node.tag != _MERGE_TAG:
            raise RegistryError("YAML_REJECTED", f"a tag is not allowed ({_line(node)})")
        return super().construct_object(node, deep=deep)

    def construct_mapping(self, node: Any, deep: bool = False) -> dict[Hashable, Any]:
        if not isinstance(node, yaml.MappingNode):
            raise RegistryError("YAML_REJECTED", "expected a mapping")
        mapping: dict[Hashable, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == _MERGE_TAG:
                raise RegistryError("YAML_REJECTED", "'<<' merge keys are not allowed")
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise RegistryError("YAML_REJECTED", f"a mapping key is not a string ({_line(key_node)})")
            if key == "<<":
                raise RegistryError("YAML_REJECTED", "'<<' merge keys are not allowed")
            if key in mapping:
                raise RegistryError("YAML_REJECTED", f"a key appears twice ({_line(key_node)})")
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _load_yaml(path: Path) -> tuple[dict[str, Any], bytes]:
    raw = path.read_bytes()
    return _parse_yaml(raw, path.name), raw


def _load_operator_yaml(path: Path) -> tuple[dict[str, Any], bytes]:
    """`_load_yaml` for the one file the operator writes by hand (#726): one that cannot be read, or is not UTF-8, is refused
    by name, never with its contents. Both details are safe to show (`binding.refusal_text`)."""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise RegistryError("OVERRIDE_READ_FAILED", f"cannot read {path.name}") from exc
    try:
        raw.decode("utf-8")
        return _parse_yaml(raw, path.name), raw
    except UnicodeDecodeError:
        raw = b""  # refused below, outside the handler: this exception holds the whole file, and this frame did
    raise RegistryError("OVERRIDE_NOT_UTF8", f"{path.name} is not valid UTF-8")


def _parse_yaml(raw: bytes, name: str) -> dict[str, Any]:
    """The strict loader on bytes already read (a launch-bound override is parsed from exactly the bytes it verified)."""
    try:
        loader = _StrictLoader(raw.decode("utf-8"))
        try:
            data = loader.get_single_data()
        finally:
            loader.dispose()
    except RegistryError:
        raise
    # All but the first are PyYAML's raw conversion errors (#726); ArithmeticError is a float too large to represent.
    except (yaml.YAMLError, ValueError, LookupError, ArithmeticError, RecursionError) as exc:
        mark = getattr(exc, "problem_mark", None)
        detail = type(exc).__name__ + (f" (line {mark.line + 1})" if mark is not None else "")
    else:
        if data is None:
            data = {}
        if isinstance(data, dict):
            return data
        detail = "the document must be a mapping"
    raise RegistryError("YAML_REJECTED", f"{name}: {detail}")  # outside the handler: the caught error quotes the file (#726)


def _combine(base: Mapping[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    """Maps combine by declared key; every other value, lists included, is replaced."""
    combined = dict(base)
    for key, value in override.items():
        if isinstance(value, Mapping) and isinstance(combined.get(key), Mapping):
            combined[key] = _combine(combined[key], value)
        else:
            combined[key] = value
    return combined


# --- Typed schema ----------------------------------------------------------------------------------

_FROZEN = ConfigDict(frozen=True, extra="forbid")


def _decimal_text(value: Any) -> Any:
    """Money and ratios come from quoted text or integers, never binary floats."""
    if isinstance(value, (bool, float)):
        raise ValueError('write this number as quoted text, e.g. "0.10"')
    return value


def canonical_decimal(value: Decimal) -> str:
    """One text per value: ``0.10``, ``0.1`` and ``1E-1`` all hash as ``0.1``."""
    return format(value.normalize(), "f")


def _writable[Number: (Decimal, int)](value: Number) -> Number:
    """A number the hash could not write down (``1e1000000``, or a count past Python's digit limit) is refused here, by field,
    where it once escaped raw from the hashing (#726). Anything that can be hashed passes."""
    try:
        canonical_decimal(value) if isinstance(value, Decimal) else str(value)
    except ArithmeticError, ValueError:
        raise ValueError("this number is too large") from None
    return value


_CanonicalJson = PlainSerializer(canonical_decimal, return_type=str, when_used="json")
_Writable = AfterValidator(_writable)
NonNegativeDecimal = Annotated[Decimal, Field(ge=0, allow_inf_nan=False), _Writable, _CanonicalJson]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False), _Writable, _CanonicalJson]
StrictCount = Annotated[int, Field(ge=0, strict=True), _Writable]
PositiveCount = Annotated[int, Field(gt=0, strict=True), _Writable]
StrictFlag = Annotated[bool, Field(strict=True)]


class Prices(BaseModel):
    model_config = _FROZEN

    input_usd_per_million: NonNegativeDecimal
    output_usd_per_million: NonNegativeDecimal

    @field_validator("input_usd_per_million", "output_usd_per_million", mode="before")
    @classmethod
    def prices_from_text(cls, value: Any) -> Any:
        return _decimal_text(value)


MAX_EXTRA_SIGNATURE_TOKENS = 8_192
"""The most Plan 12.22 v2 measured. A larger amount needs its own measurement first."""


class ContextBudget(BaseModel):
    """Plan 12.14 (D3): the context pack's soft input target, in USD per request, priced at the entry's input price. It sets a
    model-aware budget for implementer turns (optimus.context.context_budget); summarizers never use it. Absent, the legacy budget holds.
    `extra_signature_tokens` (Plan 12.22 v2) adds one-line entries to the pack that target gives; absent, nothing is added."""

    model_config = _FROZEN

    input_target_usd: PositiveDecimal
    extra_signature_tokens: Annotated[int, Field(gt=0, le=MAX_EXTRA_SIGNATURE_TOKENS, strict=True)] | None = None

    @field_validator("input_target_usd", mode="before")
    @classmethod
    def target_from_text(cls, value: Any) -> Any:
        return _decimal_text(value)

    @model_serializer(mode="wrap")
    def absent_added_entries_keep_identity(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if self.extra_signature_tokens is None:
            data.pop("extra_signature_tokens", None)
        return data


class DataUse(BaseModel):
    model_config = _FROZEN

    provider_may_train_on_inputs: Literal["yes", "no", "unverified"]
    disclosure: Literal["none", "contributor"]


class Capabilities(BaseModel):
    model_config = _FROZEN

    native_tools: StrictFlag
    text_planning_grammar: StrictFlag
    structured_output: StrictFlag
    reasoning_levels: tuple[str, ...]


class Endpoint(BaseModel):
    model_config = _FROZEN

    provider: Annotated[str, Field(min_length=1)]
    quantization: str | None
    context_window_tokens: PositiveCount | None
    max_output_tokens: PositiveCount | None
    verified: StrictFlag
    observed_on: str | None = None


class Route(BaseModel):
    model_config = _FROZEN

    estimator: Annotated[str, Field(min_length=1)]
    endpoints: Annotated[tuple[Endpoint, ...], Field(min_length=1)]
    allow_fallbacks: StrictFlag = False
    require_parameters: StrictFlag = True
    prompt_cache: Literal["none", "implicit", "top_level", "prefix"] | None = None
    """Absent and ``none`` send what was always sent, as does ``implicit``, which records that the provider caches by itself.
    ``top_level`` adds the root ``cache_control``, which writes the whole prompt, so only an exact repeat reads it (ADR-039).
    ``prefix`` splits a request whose binding names its stable prefix into two text blocks and marks the first; a request naming none
    is sent as always."""

    @model_serializer(mode="wrap")
    def absent_cache_keeps_identity(self, handler: Any) -> dict[str, Any]:
        """Registries that say nothing about caching keep the hashes already approved; opting in enters them."""
        data: dict[str, Any] = handler(self)
        if self.prompt_cache is None:
            data.pop("prompt_cache", None)
        return data

    @property
    def providers(self) -> tuple[str, ...]:
        return tuple(endpoint.provider for endpoint in self.endpoints)

    @property
    def quantizations(self) -> tuple[str | None, ...]:
        return tuple(endpoint.quantization for endpoint in self.endpoints)


class SummaryReceipt(BaseModel):
    """A reviewed passing summary-quality check for one model, route and setting (Plan 12.2 Task 8).
    It binds the exact model ID, the format, the route (each endpoint's provider and quantization),
    reasoning, fixture, prompt and validator; request IDs and date record the run."""

    model_config = _FROZEN

    model_id: Annotated[str, Field(min_length=1)]
    format: str
    providers: tuple[str, ...]
    quantizations: tuple[str | None, ...]
    reasoning: str | None
    fixture_digest: str
    prompt_digest: str
    validator: str
    request_ids: tuple[str, ...]
    recorded_on: str
    result: Literal["pass"]


class EstimatorProfile(BaseModel):
    model_config = _FROZEN

    method: Literal["utf8-bytes-ratio", "utf8-bytes-ratio-empirical"]
    tokens_per_byte: Annotated[Decimal, Field(gt=0, le=4, allow_inf_nan=False), _CanonicalJson]
    per_message_tokens: StrictCount
    fixed_tokens: StrictCount
    verified: StrictFlag

    @field_validator("tokens_per_byte", mode="before")
    @classmethod
    def ratio_from_text(cls, value: Any) -> Any:
        return _decimal_text(value)


EvidenceLines = Annotated[tuple[Annotated[str, Field(min_length=1)], ...], Field(min_length=1)]


class EmpiricalEstimateAdmission(BaseModel):
    """The entry's estimator may be unverified (Plan 12.4 v7 Design 1; ADR-025). Passing calls show only that
    the tested requests fitted; every reply is checked against reported usage."""

    model_config = _FROZEN

    evidence: EvidenceLines
    assumptions: EvidenceLines
    limitations: EvidenceLines


class ProviderFamilyAdmission(BaseModel):
    """The route may use ``provider``'s base slug, which can reach any variant or region of that provider; every
    reply's router metadata must name ``provider_name``."""

    model_config = _FROZEN

    provider: Annotated[str, Field(min_length=1)]
    provider_name: Annotated[str, Field(min_length=1)]
    evidence: EvidenceLines
    limitations: EvidenceLines


class Admission(BaseModel):
    """Per-model admission evidence, approved with the effective hash. The two parts are independent."""

    model_config = _FROZEN

    empirical_estimate: EmpiricalEstimateAdmission | None = None
    provider_family: ProviderFamilyAdmission | None = None


class ModelEntry(BaseModel):
    model_config = _FROZEN

    origin: Origin
    tier: Tier
    prices: Prices
    data_use: DataUse
    capabilities: Capabilities
    default_reasoning: str | None
    route: Route
    admission: Admission | None = None
    summary_receipts: tuple[SummaryReceipt, ...] = ()
    evidence: tuple[str, ...] = ()
    purpose_reasoning: dict[str, str] = Field(default_factory=dict)
    """Purpose-scoped reasoning (CP4 review 10, design R; operator-accepted 2026-11-19): a request bound to one of these
    memory purposes is sent with its setting instead of ``default_reasoning``; nothing else changes. The Gateway admits
    only the exact pair. Absent from the canonical policy when empty, so registries without it keep their hashes."""
    context_budget: ContextBudget | None = None  # Plan 12.14; absent from the canonical policy when None, so hashes hold

    @field_validator("purpose_reasoning")
    @classmethod
    def memory_purposes_only(cls, value: dict[str, str]) -> dict[str, str]:
        unknown = set(value) - set(MEMORY_PURPOSES)
        if unknown:
            raise ValueError(f"purpose_reasoning names {len(unknown)} purpose(s) that are not memory purposes")
        return value

    @model_serializer(mode="wrap")
    def absent_purpose_reasoning_keeps_identity(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.purpose_reasoning:
            data.pop("purpose_reasoning", None)
        if self.context_budget is None:
            data.pop("context_budget", None)
        return data


MEMORY_PURPOSES = ("memory.extract_user", "memory.extract_agent", "memory.compaction")
"""The memory calls a ``purpose_reasoning`` entry may name (`optimus.context.memory_extraction`; a test keeps them equal)."""


def reasoning_for(entry: ModelEntry, purpose: str | None) -> str | None:
    """The reasoning a request of ``purpose`` is sent with: the entry's purpose-scoped setting, else its default. The host
    binds with it and the Gateway admits it from the same rule."""
    if purpose is None:
        return entry.default_reasoning
    return entry.purpose_reasoning.get(purpose, entry.default_reasoning)


class Alerts(BaseModel):
    model_config = _FROZEN

    thresholds_usd: tuple[NonNegativeDecimal, ...] = ()

    @field_validator("thresholds_usd", mode="before")
    @classmethod
    def text_thresholds(cls, value: Any) -> Any:
        return tuple(_decimal_text(v) for v in value) if isinstance(value, (list, tuple)) else value

    @model_validator(mode="after")
    def increasing(self) -> Alerts:
        if list(self.thresholds_usd) != sorted(set(self.thresholds_usd)):
            raise ValueError("alert thresholds must be strictly increasing")
        return self


class Policy(BaseModel):
    model_config = _FROZEN

    schema_version: Literal[1]
    policy_version: Annotated[str, Field(min_length=1)]
    fixture: StrictFlag
    context_ceiling_tokens: Annotated[int, Field(gt=0, le=MAX_CONTEXT_CEILING_TOKENS, strict=True)]
    output_reserve_tokens: dict[ReserveClass, PositiveCount]
    estimators: dict[str, EstimatorProfile]
    role_price_blends: dict[Role, Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]]
    alerts: Alerts
    models: dict[str, ModelEntry]
    roles: dict[Role, tuple[str, ...]]

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_schema_version(cls, value: Any) -> Any:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("schema_version must be the integer 1")
        return value

    @field_validator("role_price_blends", mode="before")
    @classmethod
    def text_blends(cls, value: Any) -> Any:
        return {k: _decimal_text(v) for k, v in value.items()} if isinstance(value, Mapping) else value

    @model_validator(mode="after")
    def unambiguous_and_frozen(self) -> Policy:
        seen: dict[str, int] = {}
        for position, model_id in enumerate(self.models, 1):
            if not model_id or any(character.isspace() for character in model_id):
                raise ValueError(f"the id of model entry {position} must be non-empty with no whitespace")
            folded = model_id.casefold()
            if folded in seen:
                raise ValueError(f"the ids of model entries {seen[folded]} and {position} differ only by case")
            seen[folded] = position
        for name in ("output_reserve_tokens", "estimators", "role_price_blends", "models", "roles"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        return self

    @field_serializer("output_reserve_tokens", "estimators", "role_price_blends", "models", "roles")
    def serialize_mapping(self, value: Mapping[Any, Any]) -> dict[str, Any]:
        def plain(item: Any) -> Any:
            if isinstance(item, BaseModel):
                return item.model_dump(mode="json")
            if isinstance(item, Decimal):
                return canonical_decimal(item)
            if isinstance(item, tuple):
                return list(item)
            return item

        return {str(key): plain(item) for key, item in value.items()}


# --- Snapshot --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    """A validated, immutable registry and its provenance.

    ``effective_hash`` is the SHA-256 of the canonical JSON of the combined typed policy; it is what
    a launch approval binds. ``input_hashes`` records each input file's bytes for provenance only.
    """

    policy: Policy
    effective_hash: str
    input_hashes: tuple[tuple[str, str], ...]


def _canonical_hash(policy: Policy) -> str:
    canonical = json.dumps(policy.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _schema_keys(key: Any) -> frozenset[str]:
    return frozenset(map(str, key if isinstance(key, type) and issubclass(key, StrEnum) else get_args(key)))


_MAP_KEYS = {
    name: _schema_keys(get_args(field.annotation)[0])
    for model in BaseModel.__subclasses__()
    if model.__module__ == __name__
    for name, field in model.model_fields.items()
    if get_origin(field.annotation) is dict
}
"""Each field that is a mapping, with the keys the schema defines for it: the roles for ``roles``, none for ``models``."""


def _field(error: ErrorDetails, data: Any) -> str:
    """Where in ``data`` a schema error is. A key the schema does not define there is the file's own text, so it is given as its
    entry's position, counted from 1 (#726)."""
    location, shown = error["loc"], []
    for index, part in enumerate(location):
        unknown_key = index > 0 and part not in _MAP_KEYS.get(str(location[index - 1]), {part})
        unknown_field = error["type"] == "extra_forbidden" and index == len(location) - 1
        inside = isinstance(data, Mapping) and part in data
        if isinstance(part, int) or not (unknown_key or unknown_field):
            shown.append(str(part))
        else:
            shown.append(f"entry {list(data).index(part) + 1}" if inside else "entry")
        if inside or (isinstance(data, list) and isinstance(part, int)):
            data = data[part]
    return ".".join(shown) or "registry"


def _refuse_operator_budget(layer: Mapping[str, Any], name: str) -> None:
    """Plan 12.15: a context budget acts only once it qualifies in the packaged defaults (#243), so an operator
    override may not set one for any model, not even as null or a packaged value."""
    models = layer.get("models")
    if isinstance(models, Mapping):
        for position, entry in enumerate(models.values(), 1):
            if isinstance(entry, Mapping) and "context_budget" in entry:
                raise RegistryError(
                    "OVERRIDE_BUDGET_REFUSED", f"{name}: an operator override may not set context_budget (model entry {position})"
                )


def load_registry(defaults: Path, *overrides: Path | None, operator: Path | None = None) -> RegistrySnapshot:
    """Read and validate a local policy registry.

    Apply each supplied override in order, then the operator's override, which may not set a context budget.
    Structural findings are reported separately by ``validate_registry``.

    :param defaults: The caller's defaults file.
    :param overrides: Optional trusted override paths (packaged overlays, fixtures). Skip None entries.
    :param operator: The operator's override, composed last, or None.
    :returns: The validated snapshot, effective policy identity and input provenance.
    :raises OSError: If the defaults or a trusted override cannot be read.
    :raises RegistryError: If an input is invalid YAML, the operator's override cannot be read or sets a context budget,
        or the combined policy fails schema validation.
    """
    base, base_raw = _load_yaml(defaults)
    combined = base
    input_hashes = [(defaults.name, hashlib.sha256(base_raw).hexdigest())]
    layers = [(path, False) for path in overrides if path is not None] + ([(operator, True)] if operator is not None else [])
    for path, is_operator in layers:
        extra, extra_raw = _load_operator_yaml(path) if is_operator else _load_yaml(path)
        if is_operator:
            _refuse_operator_budget(extra, path.name)  # checked on the same bytes the input hash records
        combined = _combine(combined, extra)
        input_hashes.append((path.name, hashlib.sha256(extra_raw).hexdigest()))
    try:
        policy = Policy.model_validate(combined)
        effective_hash = _canonical_hash(policy)
        return RegistrySnapshot(policy=policy, effective_hash=effective_hash, input_hashes=tuple(input_hashes))
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        detail = "; ".join(f"{_field(error, combined)}: {error['msg']}" for error in errors)
    except UnicodeEncodeError:  # text with a lone surrogate cannot be hashed
        detail = "a text value cannot be encoded as UTF-8"
    raise RegistryError("SCHEMA_INVALID", detail)  # outside the handlers: the caught error holds the file's values (#726)
