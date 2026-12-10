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


def test_the_codec_covers_every_leaf_of_every_scored_case_and_waives_only_case_6s_unmanaged_index() -> None:
    found = codec.coverage(_shapes())
    assert found["missing"] == [] and found["extra"] == [] and found["bad"] == [], found
    assert found["waived"] == sorted(codec.WAIVED_AT_OPENING)  # waived at the opening only (design v4.14 W1, F5)
    assert "held" not in found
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


def test_the_waived_leaves_are_case_6s_unmanaged_index_case_4s_timing_and_the_case_7_and_8_notes() -> None:
    """v4.14 W1 (case 6's index), and Task 8 design v2: case 4's warm timing (Q3; a separate timing gate binds Task 7's
    receipt) and the case 7 and 8 notes (operator, 2026-12-10: "Waive at the opening"). The existing classes stay (F5)."""
    assert {k: codec.RULES[k].cls for k in codec.WAIVED_AT_OPENING} == {
        "6:$.unmanaged.coordinates_ref": "reference",
        "6:$.unmanaged.incoming_path_encoding": "descriptive",
        "6:$.unmanaged.prefixes[][]": "scored",
        "6:$.unmanaged.suffixes_by_version{}[][]": "scored",
        "4:$.warm_timing": "fixed",
        "7:$.note_subjects{key}": "scored",
        "7:$.note_subjects{}": codec.RULES["7:$.note_subjects{}"].cls,
        "8:$.note_subjects{key}": "scored",
        "8:$.note_subjects{}": codec.RULES["8:$.note_subjects{}"].cls,
        "1:$.compatibility": "scored",  # operator, 2026-12-10: "Narrow waiver" (ADR-059), a stated reduction of the claim
    }
    # ADR-059: only case 6's unmanaged note entries whose gold value misses the codec leave both sides; the rest stay scored
    assert codec.ENTRY_WAIVED_AT_OPENING == frozenset({"6:$.unmanaged.note_subjects{}"})
    assert not codec.ENTRY_WAIVED_AT_OPENING & codec.WAIVED_AT_OPENING
    assert codec.RULES["6:$.unmanaged.suffixes_by_version{key}"].cls == "scored"  # F1: the version key set stays scored
    assert "4:$.note_subjects{key}" not in codec.WAIVED_AT_OPENING and "5:$.note_subjects_ref" not in codec.WAIVED_AT_OPENING


def test_request_basis_entries_are_descriptive_and_its_root_stays_an_input() -> None:
    """v4.13 R2, C4: no public entry rule was approved, so the entries are listed, never scored; the root stays bound."""
    assert codec.RULES["6:$.unmanaged.request_basis{}"].cls == "descriptive"
    assert codec.RULES["6:$.unmanaged.request_basis.root"].cls == "input"
    assert codec.RULES["6:$.unmanaged.request_basis.root"].gate == "trace"


def test_the_note_rule_states_the_joined_form_the_evaluator_emits() -> None:
    """Round 151: an independent writer read the note rule as one word per subject. The rule must state the evaluator's own
    form for a subject with several kinds, so a record written from the codec alone matches it."""
    from tools.plan12_memory import m5a_evaluate as ev

    rule = codec.RULES["1:$.note_subjects{}"]
    assert "sorted and joined by '; '" in rule.encoding
    notes = ["non_explicit_profile:org.a:a:1:p", "declares_repositories:org.a:a:1"]
    words = sorted(codec.word("note_kind", kind) for kind in ("non_explicit_profile", "declares_repositories"))
    assert ev.note_words(notes) == {"org.a:a:1": "; ".join(words)}


def test_canonical_record_names_each_word_that_falls_out_by_its_codec_rule_path() -> None:
    """The one approved gold-side diagnosis (operator 2026-12-10) reports a word outside its set only by the public codec rule
    path: never the value, never an index or map key."""
    spec = {
        "type": "object",
        "required": {
            "coverage": {"type": "string"},
            "compatibility": {"type": "string"},
            "current_support": {"type": "string"},
        },
    }
    from tools.plan12_memory import m5a_evaluate as ev

    good = codec.word("coverage", "complete")
    record = {"coverage": good, "compatibility": "not-a-word", "current_support": "also-not"}
    misses: list[str] = []
    ev.canonical_record("1", record, spec, misses=misses)
    assert sorted(misses) == ["$.compatibility", "$.current_support"]
    clean: list[str] = []
    ev.canonical_record("1", {**record, "compatibility": None, "current_support": None}, spec, misses=clean)
    assert clean == []
