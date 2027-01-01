"""Plans 12.14, 12.15 and 12.22: ModelEntry.context_budget. What is absent is omitted, so a composition without it keeps its hash."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from optimus_model_policy.binding import auto_snapshot, packaged_defaults, trusted_snapshot
from optimus_model_policy.experimental import SHIPPED_DEFAULTS_HASH
from optimus_model_policy.registry import RegistryError, load_registry

HAIKU = "anthropic/claude-haiku-5.5"


def _override(tmp_path: Path, value: str) -> Path:
    path = tmp_path / "override.yaml"
    path.write_text(f"models:\n  {HAIKU}:\n    context_budget: {{input_target_usd: {value}}}\n", encoding="utf-8")
    return path


PRE_CANDIDATE_HASH = (
    "26699b2fe8957e5b294c369321e9e7cc741859ed9eb162b5a97f44aa73211638"  # pragma: allowlist secret - registry identity, not a credential
)


BEFORE_ADDED_ENTRIES_HASH = (
    "1fe414a013e1499ad520d4ebfcd737e4862870e46a6be88dc72160952cf38b0a"  # pragma: allowlist secret - registry identity, not a credential
)


def test_the_one_entry_carries_its_target_and_the_added_entries_and_the_shipped_hash_is_its_own():
    """Plan 12.22 v2: 8,192 tokens of added one-line entries on Haiku 5.5 alone, beside Plan 12.15's target."""
    snapshot = trusted_snapshot()
    entry = snapshot.policy.models[HAIKU]
    assert entry.context_budget is not None and entry.context_budget.input_target_usd == Decimal("0.012288")
    assert entry.model_dump(mode="json")["context_budget"] == {"input_target_usd": "0.012288", "extra_signature_tokens": 8192}
    assert [name for name, other in auto_snapshot().policy.models.items() if other.context_budget is not None] == [HAIKU]
    assert snapshot.effective_hash == SHIPPED_DEFAULTS_HASH not in (PRE_CANDIDATE_HASH, BEFORE_ADDED_ENTRIES_HASH)


@pytest.mark.parametrize(
    "kept, dumped, expected",
    [
        ("", None, PRE_CANDIDATE_HASH),
        ('    context_budget: {input_target_usd: "0.012288"}\n', {"input_target_usd": "0.012288"}, BEFORE_ADDED_ENTRIES_HASH),
    ],
    ids=["no budget", "no added entries"],
)
def test_taking_a_setting_out_again_restores_the_hash_from_before_it(tmp_path, kept, dumped, expected):
    """Omission keeps the canonical form, so each step back hashes as this registry without the setting (the rollback proof)."""
    text = packaged_defaults().read_text(encoding="utf-8")
    shipped = '    context_budget: {input_target_usd: "0.012288", extra_signature_tokens: 8192}\n'
    assert text.count(shipped) == 1
    rolled_back = tmp_path / "defaults.yaml"
    rolled_back.write_text(text.replace(shipped, kept), encoding="utf-8")
    snapshot = load_registry(rolled_back)
    assert snapshot.policy.models[HAIKU].model_dump(mode="json").get("context_budget") == dumped
    assert snapshot.effective_hash == expected


def test_the_field_is_a_positive_decimal_and_changes_the_hash(tmp_path):
    snapshot = load_registry(packaged_defaults(), _override(tmp_path, '"0.008192"'))
    entry = snapshot.policy.models[HAIKU]
    assert entry.context_budget is not None and entry.context_budget.input_target_usd == Decimal("0.008192")
    assert entry.model_dump(mode="json")["context_budget"] == {"input_target_usd": "0.008192", "extra_signature_tokens": 8192}
    assert snapshot.effective_hash != SHIPPED_DEFAULTS_HASH
    same = load_registry(packaged_defaults(), _override(tmp_path, '"0.0081920"'))
    assert same.effective_hash == snapshot.effective_hash  # one canonical text per value


@pytest.mark.parametrize("value", ['"0"', '"-0.01"', "0.008192", '"NaN"', '"Infinity"'])
def test_zero_negative_float_and_non_finite_targets_are_refused(tmp_path, value):
    with pytest.raises(RegistryError) as caught:
        load_registry(packaged_defaults(), _override(tmp_path, value))
    assert caught.value.code == "SCHEMA_INVALID"


@pytest.mark.parametrize("value", ["0", "-1", "8193", "1.5", "true", '"8192"'])
def test_only_a_whole_number_of_added_tokens_up_to_the_measured_amount_is_accepted(tmp_path, value):
    path = tmp_path / "override.yaml"
    path.write_text(f"models:\n  {HAIKU}:\n    context_budget: {{extra_signature_tokens: {value}}}\n", encoding="utf-8")
    with pytest.raises(RegistryError) as caught:
        load_registry(packaged_defaults(), path)
    assert caught.value.code == "SCHEMA_INVALID"
