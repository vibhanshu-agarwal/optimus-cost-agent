"""#726 site 8: a registry number that the snapshot's hash cannot write down is refused at validation, by field and without its
value. Everything that could be hashed before still loads, with the same hash."""

from __future__ import annotations

import traceback
from decimal import Decimal
from pathlib import Path

import pytest

from optimus_model_policy import RegistryError, load_registry
from optimus_model_policy.binding import packaged_defaults
from optimus_model_policy.experimental import SHIPPED_DEFAULTS_HASH
from optimus_model_policy.test_profiles import TEST_PROFILES, compose_test_profile_snapshot
from tests.unit.model_policy.test_registry import _edited, _write

_HUGE_COUNT = "0x1" + "0" * 5000  # YAML reads hex of any length; past 4,300 decimal digits Python cannot write it down


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ('input_usd_per_million: "0.10"', 'input_usd_per_million: "7e1000000"', "models.entry 1.prices.input_usd_per_million"),
        ('output_usd_per_million: "0.80"', 'output_usd_per_million: "7e1000000"', "models.entry 2.prices.output_usd_per_million"),
        (
            "    default_reasoning: high\n",
            '    default_reasoning: high\n    context_budget: {input_target_usd: "7e1000000"}\n',
            "input_target_usd",
        ),
        ("thresholds_usd: []", 'thresholds_usd: ["1", "7e1000000"]', "alerts.thresholds_usd.1"),
        ("per_message_tokens: 8\n", f"per_message_tokens: {_HUGE_COUNT}\n", "estimators.entry 1.per_message_tokens"),
        ("fixed_tokens: 64\n", f"fixed_tokens: {_HUGE_COUNT}\n", "estimators.entry 1.fixed_tokens"),
        ("implementer: 16384\n", f"implementer: {_HUGE_COUNT}\n", "output_reserve_tokens.implementer"),
        (
            "context_window_tokens: 300000",
            f"context_window_tokens: {_HUGE_COUNT}",
            "models.entry 1.route.endpoints.0.context_window_tokens",
        ),
        ("max_output_tokens: 32768", f"max_output_tokens: {_HUGE_COUNT}", "models.entry 1.route.endpoints.0.max_output_tokens"),
    ],
    ids=["input-price", "output-price", "budget", "alert", "message-count", "fixed-count", "reserve", "window", "max-output"],
)
def test_a_number_too_large_to_hash_is_refused_by_field_without_its_value(tmp_path: Path, old: str, new: str, field: str) -> None:
    """#726: each passed validation, then escaped raw while the snapshot was hashed."""
    with pytest.raises(RegistryError) as rejected:
        load_registry(_write(tmp_path, "defaults.yaml", _edited(old, new)), None)
    assert rejected.value.code == "SCHEMA_INVALID" and field in rejected.value.detail
    shown = "".join(traceback.format_exception(rejected.value))
    assert "7e1000000" not in shown and "7E+1000000" not in shown and "0000000000" not in shown


@pytest.mark.parametrize("price", ["1e999999", "1e-1000000", "9" * 5000, "0e1000000"])
def test_an_extreme_price_that_can_be_hashed_still_loads(tmp_path: Path, price: str) -> None:
    """Only what could never load is refused: these loaded before #726 and still do."""
    text = _edited('input_usd_per_million: "0.10"', f'input_usd_per_million: "{price}"')
    assert load_registry(_write(tmp_path, "defaults.yaml", text), None).policy.models["cn/alpha"].prices.input_usd_per_million == Decimal(
        price
    )


def test_the_shipped_registries_keep_their_reviewed_hashes() -> None:
    """#706: adopted compositions pin these, so the number check may not move them."""
    assert load_registry(packaged_defaults()).effective_hash == SHIPPED_DEFAULTS_HASH
    assert all(compose_test_profile_snapshot(name).effective_hash == profile.effective_hash for name, profile in TEST_PROFILES.items())


@pytest.mark.parametrize(
    ("code", "old", "new", "said"),
    [
        ("SCHEMA_INVALID", "  medium: [us/beta, cn/alpha]\n", "  synthvalue: [us/beta]\n", "roles.entry 1.[key]: "),
        ("SCHEMA_INVALID", "  medium: [us/beta, cn/alpha]\n", "  synthvalue: 1\n", "roles.entry 1: Input should be a valid tuple"),
        (
            "SCHEMA_INVALID",
            'input_usd_per_million: "0.10"',
            "input_usd_per_million: synthvalue",
            "models.entry 1.prices.input_usd_per_million: ",
        ),
        ("SCHEMA_INVALID", "default_reasoning: high", 'default_reasoning: "synthvalue \\ud800"', "cannot be encoded as UTF-8"),
        ("SCHEMA_INVALID", "fixture: true\n", "fixture: true\nsynthvalue: 1\n", "entry 4: Extra inputs are not permitted"),
        ("SCHEMA_INVALID", "    tier: cheap\n", "    tier: cheap\n    synthvalue: 1\n", "models.entry 1.entry 3: Extra inputs"),
        ("SCHEMA_INVALID", "fixture: true\n", "fixture: true\nfixed_tokens: 1\n", "entry 4: Extra inputs are not permitted"),
        (
            "SCHEMA_INVALID",
            "  fixture-bytes:\n    method: utf8-bytes-ratio\n",
            "  quantization:\n    method: 1\n",
            "estimators.entry 1.method: ",
        ),
        ("SCHEMA_INVALID", "  medium: [us/beta, cn/alpha]\n", "  fixed_tokens: [us/beta]\n", "roles.entry 1.[key]: "),
        ("SCHEMA_INVALID", "  us/beta:\n", "  synth value:\n", "the id of model entry 2 must be non-empty with no whitespace"),
        ("SCHEMA_INVALID", "  us/beta:\n", "  CN/Alpha:\n", "the ids of model entries 1 and 2 differ only by case"),
        ("YAML_REJECTED", "fixture: true\n", "fixture: !synthvalue 1\n", "a tag is not allowed (line 3)"),
        ("YAML_REJECTED", "fixture: true\n", "fixture: true\n7770777: 1\n", "a mapping key is not a string (line 4)"),
        ("YAML_REJECTED", "fixture: true\n", "synthvalue: 1\nsynthvalue: 1\n", "a key appears twice (line 4)"),
        ("YAML_REJECTED", "fixture: true\n", "fixture: {synthvalue: [\n", "defaults.yaml: ParserError (line "),
        ("YAML_REJECTED", "fixture: true\n", "fixture: !!int synthvalue\n", "defaults.yaml: ValueError"),
    ],
    ids=[
        "map-key",
        "map-key-and-value",
        "price",
        "surrogate",
        "unknown-field",
        "unknown-model-field",
        "field-named-elsewhere",
        "estimator-named-like-a-field",
        "map-key-named-like-a-field",
        "model-id",
        "model-ids-by-case",
        "yaml-tag",
        "yaml-key",
        "yaml-duplicate",
        "yaml-syntax",
        "yaml-conversion",
    ],
)
def test_a_refusal_carries_no_text_from_the_file(tmp_path: Path, code: str, old: str, new: str, said: str) -> None:
    """Codex, site 8 rounds 1 and 2: neither in the detail nor in an exception it keeps as its cause or context. An entry is
    named by its position, counted from 1 in the combined registry."""
    with pytest.raises(RegistryError) as rejected:
        load_registry(_write(tmp_path, "defaults.yaml", _edited(old, new)), None)
    detail = rejected.value.detail
    assert rejected.value.code == code and said in detail
    written = ("synth", "ud800", "alpha", "beta", "fixture-bytes", "777", "quantization", "fixed_tokens")
    assert not [text for text in written if text in ascii(detail).lower()]
    assert rejected.value.__cause__ is None and rejected.value.__context__ is None
