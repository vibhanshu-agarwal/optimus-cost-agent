"""Plan 12.17 Task 6: the scoring codec covers the public case shapes exactly, one frozen rule per leaf (design v4.9 sections 2
and 4). Never reads the gold."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tools.plan12_memory import m5a_codec as codec

SHAPES = Path("reports/plan12-memory-m5a/sealed-set/case-shapes.json")


def _shapes() -> dict[str, Any]:
    return json.loads(SHAPES.read_text(encoding="utf-8"))


def test_the_codec_covers_every_leaf_of_every_scored_case_and_holds_only_case_6s_unmanaged_index() -> None:
    found = codec.coverage(_shapes())
    assert found["missing"] == [] and found["extra"] == [] and found["bad"] == [], found
    assert found["held"] == sorted(codec.HELD)  # refused by rehearsal until the repair rule is frozen (v4.9 section 9, N5)
    assert set(_shapes()["cases"]) == {"1", "2", "4", "5", "6", "7", "8"}


def test_a_missing_extra_or_malformed_rule_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    rules = dict(codec.RULES)
    del rules["4:$.edges[][2]"]
    rules["4:$.not_a_leaf"] = codec.Rule("scored", "edges", "nowhere")
    rules["5:$.coverage"] = codec.Rule("guessed", "completeness", "x")
    rules["7:$.coverage"] = codec.Rule("descriptive", "", "x")  # descriptive must name its enforcing gate
    rules["8:$.status"] = codec.Rule("scored", "labels", "x", "'<subject>: <word>', words:nowhere")
    monkeypatch.setattr(codec, "RULES", rules)
    found = codec.coverage(_shapes())
    assert found["missing"] == ["4:$.edges[][2]"] and found["extra"] == ["4:$.not_a_leaf"]
    assert found["bad"] == ["5:$.coverage", "7:$.coverage", "8:$.status"]


def test_leaves_name_every_wildcard_explicitly() -> None:
    spec = {
        "type": "object",
        "required": {"m": {"type": "map", "values": {"type": "array", "items": {"type": "tuple", "items": [{"type": "integer"}]}}}},
        "optional": {"o": {"any_of": [{"type": "string"}, {"type": "null"}]}},
        "rest": {"type": "string"},
    }
    assert list(codec.leaves(spec)) == ["$.m{key}", "$.m{}[][0]", "$.o|0", "$.o|1", "${}"]


def test_word_sets_accept_spelling_variants_only_and_stay_disjoint(monkeypatch: pytest.MonkeyPatch) -> None:
    assert codec.disjoint() == []
    assert codec.code_for("frontier_reason", "Unavailable-Model") == "unavailable_model"
    assert codec.code_for("note_kind", "non_explicit  profile declarations") == "non_explicit_profile"
    assert codec.code_for("coverage", "incomplete, with notes") == "incomplete_with_notes"
    assert codec.code_for("coverage", "incomplete with notes") is None  # punctuation is not a spelling variant
    assert codec.code_for("frontier_reason", "missing") is None  # a coarser synonym is in no set
    assert codec.code_for("slot_status", "unavailable model") is None  # another domain's word
    clash = {**codec.WORDS, "coverage": {**codec.WORDS["coverage"], "partial": ("Incomplete",)}}
    monkeypatch.setattr(codec, "WORDS", clash)
    assert codec.disjoint() == ["coverage: 'Incomplete' in incomplete and partial"]


def test_every_case_6_unmanaged_index_leaf_is_held_and_no_other() -> None:
    assert all(key.startswith("6:$.unmanaged.") for key in codec.HELD)
    assert codec.HELD <= set(codec.RULES)


def test_the_note_rule_states_the_joined_form_the_evaluator_emits() -> None:
    """Round 151: an independent writer read the note rule as one word per subject. The rule must state the evaluator's own
    form for a subject with several kinds, so a record written from the codec alone matches it."""
    from tools.plan12_memory import m5a_evaluate as ev

    rule = codec.RULES["1:$.note_subjects{}"]
    assert "sorted and joined by '; '" in rule.encoding
    notes = ["non_explicit_profile:org.a:a:1:p", "declares_repositories:org.a:a:1"]
    words = sorted(codec.word("note_kind", kind) for kind in ("non_explicit_profile", "declares_repositories"))
    assert ev.note_words(notes) == {"org.a:a:1": "; ".join(words)}
