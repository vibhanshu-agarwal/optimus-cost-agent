"""Plans 12.14 and 12.15: ModelEntry.context_budget.input_target_usd. Omitted when absent, so a composition without it keeps its hash."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from optimus_model_policy.binding import packaged_defaults, trusted_snapshot
from optimus_model_policy.experimental import SHIPPED_DEFAULTS_HASH
from optimus_model_policy.registry import RegistryError, load_registry

HAIKU = "anthropic/claude-haiku-5.5"


def _override(tmp_path: Path, value: str) -> Path:
    path = tmp_path / "override.yaml"
    path.write_text(f"models:\n  {HAIKU}:\n    context_budget: {{input_target_usd: {value}}}\n", encoding="utf-8")
    return path


PRE_CANDIDATE_HASH = (
    "4d2f637e822841c23ae617d352c81a6472d11771fd7cd7011b3052c12b506338"  # pragma: allowlist secret - registry identity, not a credential
)


def test_the_staged_entry_carries_the_plan_12_15_target_and_the_shipped_hash():
    """Plan 12.15 Task 2: the candidate is staged on the shipped entry (not adopted); the shipped hash is its composition's."""
    snapshot = trusted_snapshot()
    entry = snapshot.policy.models[HAIKU]
    assert entry.context_budget is not None and entry.context_budget.input_target_usd == Decimal("0.012288")
    assert entry.model_dump(mode="json")["context_budget"] == {"input_target_usd": "0.012288"}
    assert snapshot.effective_hash == SHIPPED_DEFAULTS_HASH != PRE_CANDIDATE_HASH


def test_an_entry_without_the_field_keeps_its_canonical_form_and_the_pre_candidate_hash(tmp_path):
    """Field omission keeps the canonical form: removing the staged lines restores exactly the pre-change hash (the rollback proof)."""
    text = packaged_defaults().read_text(encoding="utf-8")
    staged = '    context_budget: {input_target_usd: "0.012288"}\n'
    assert text.count(staged) == 1
    rolled_back = tmp_path / "defaults.yaml"
    rolled_back.write_text(text.replace(staged, ""), encoding="utf-8")
    snapshot = load_registry(rolled_back)
    entry = snapshot.policy.models[HAIKU]
    assert entry.context_budget is None and "context_budget" not in entry.model_dump(mode="json")
    assert snapshot.effective_hash == PRE_CANDIDATE_HASH


def test_the_field_is_a_positive_decimal_and_changes_the_hash(tmp_path):
    snapshot = load_registry(packaged_defaults(), _override(tmp_path, '"0.008192"'))
    entry = snapshot.policy.models[HAIKU]
    assert entry.context_budget is not None and entry.context_budget.input_target_usd == Decimal("0.008192")
    assert entry.model_dump(mode="json")["context_budget"] == {"input_target_usd": "0.008192"}
    assert snapshot.effective_hash != SHIPPED_DEFAULTS_HASH
    same = load_registry(packaged_defaults(), _override(tmp_path, '"0.0081920"'))
    assert same.effective_hash == snapshot.effective_hash  # one canonical text per value


@pytest.mark.parametrize("value", ['"0"', '"-0.01"', "0.008192", '"NaN"', '"Infinity"'])
def test_zero_negative_float_and_non_finite_targets_are_refused(tmp_path, value):
    with pytest.raises(RegistryError) as caught:
        load_registry(packaged_defaults(), _override(tmp_path, value))
    assert caught.value.code == "SCHEMA_INVALID"
