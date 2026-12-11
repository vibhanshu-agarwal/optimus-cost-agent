"""Plan 12.18 Task 9 (M5a-2): the successor codec, pinned by the successor manifest's `codec` blob.

M5a-1's rules (`m5a_codec.RULES`) stay unchanged as history. The successor starts from them and removes what M5a-1 deferred
to this plan (Fable 5.2 design review, round 158, finding 2): case 8's native comparison is scored, and case 4's warm
timing is scored against the CP3 released-boundary receipt. Case 3 has no rules until Task 8's release-note route defines
its projection, and is held by name so it can never score as an unknown leaf. Gradle, uv and conventions rules land with
the successor contract (Task 9's later slices); until then their leaves trip `unmapped:` and fail.

Slice 2 (Fable 5.2 round 158 review 2): notes are explicit `{subject, kind, profile}` entries, every one scored (#868), in the
product's own kinds (#871); case 1 scores compatibility, Java compatibility, each support line, publication and the
recommendation as separate fields (#867), each word set the product's statuses plus `absent`, and its gate is derived.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from tools.plan12_memory import m5a_codec as m5a1
from tools.plan12_memory.m5a_codec import Rule

SCHEMA: Final = "plan12-memory-m5a2.codec.v1"
HELD: Final[Mapping[str, str]] = {"3": "Task 8: the release-note route defines case 3's projection"}

_REPLACED: Final[Mapping[str, Rule]] = {
    "8:$.actual_native_comparison": Rule(
        "scored",
        "labels",
        "case 8's held-out comparison: the input manifests equal the oracle's and independent native observations support"
        " every graph and scope claim (Plan 12.18, Successor evaluator); the unreleased-native unknown control does not",
    ),
    "4:$.warm_timing": Rule("scored", "timing", "the CP3 released-boundary receipt in cp3.json, bound at qualification (Task 11)"),
}

ABSENT: Final = "absent"  # the advice returned before the fact existed (no Boot baseline or no candidate train)
_PROFILE_KINDS: Final = ("profile_inactive", "profile_default", "profile_conditional", "profile_inputs", "profile_repositories")
NOTE_KINDS: Final = (*_PROFILE_KINDS, "repositories", "unresolved_management", "limit")
PROFILE_KINDS: Final = frozenset(_PROFILE_KINDS)
# #871: Maven's docs do not say whether a dependency POM's profiles activate; every kind marks the answer incomplete until
# Task 7's native comparison settles it (Fable review 2, finding 3, accepted in part)
DEGRADES_COMPLETENESS: Final[Mapping[str, bool]] = dict.fromkeys(NOTE_KINDS, True)


def _own(*codes: str) -> dict[str, tuple[str, ...]]:
    return {code: (code,) for code in codes}


WORDS: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = {
    **m5a1.WORDS,
    "note_kind": _own(*NOTE_KINDS),
    "compatibility": {**m5a1.WORDS["compatibility"], **_own(ABSENT)},  # cloud_compatibility and java_fact statuses
    "support": {**m5a1.WORDS["support"], **_own(ABSENT)},  # support_fact statuses
    "publication": _own("published", "listed", "unpublished", "prerelease", "unknown", ABSENT),  # _publication_fact
    "recommendation": _own("recommended", "not_recommended", "unknown", ABSENT),  # Advice.status
}


def code_for(domain: str, word: str) -> str | None:
    """The product code a word belongs to in the successor's sets, or None (a word in no set fails its case)."""
    wanted = m5a1.normalize(word)
    found = [code for code, words in WORDS[domain].items() if wanted in {m5a1.normalize(w) for w in words}]
    return found[0] if found else None


def disjoint() -> list[str]:
    """Words that normalize into two codes of one domain (must be empty)."""
    clashes = []
    for domain, codes in WORDS.items():
        seen: dict[str, str] = {}
        for code, words in codes.items():
            for word in words:
                if (other := seen.setdefault(m5a1.normalize(word), code)) != code:
                    clashes.append(f"{domain}: {word!r} in {other} and {code}")
    return clashes


def case1_gate(record: Mapping[str, Any]) -> str:
    """Case 1's gate from its own fields (M5a-1's rule: a recommended, compatible advice with both support lines supported)."""

    def is_(field: str, domain: str, code: str) -> bool:
        value = record.get(field)
        return isinstance(value, str) and code_for(domain, value) == code

    accepted = (
        is_("recommendation", "recommendation", "recommended")
        and is_("compatibility", "compatibility", "compatible")
        and is_("boot_support", "support", "supported")
        and is_("cloud_support", "support", "supported")
    )
    return "accepted" if accepted else "unknown"


_NOTE_BASES: Final = ("1:$", "2:$", "4:$", "5:$", "6:$.managed", "6:$.unmanaged", "7:$", "8:$")
_NOTE_RULES: Final[Mapping[str, Rule]] = {
    f"{base}.notes[].{leaf}": rule
    for base in _NOTE_BASES
    for leaf, rule in (
        ("subject", Rule("scored", "notes", "the note's declaring POM; `limit` names the root", "group:artifact:version")),
        ("kind", Rule("scored", "notes", "the product note's kind", "words:note_kind")),
        ("profile", Rule("scored", "notes", "the profile id for a profile kind", "the id; empty for a kind that names no profile")),
    )
}
_CASE1: Final[Mapping[str, Rule]] = {
    "1:$.compatibility": Rule("scored", "support", "advice fact `compatibility` (cloud_compatibility)", "words:compatibility"),
    "1:$.java_compatibility": Rule("scored", "support", "advice fact `java` (java_fact)", "words:compatibility"),
    "1:$.boot_support": Rule("scored", "support", "advice fact `boot support` (support_fact)", "words:support"),
    "1:$.cloud_support": Rule("scored", "support", "advice fact `cloud support` (support_fact)", "words:support"),
    "1:$.publication": Rule("scored", "support", "advice fact `publication` (_publication_fact)", "words:publication"),
    "1:$.recommendation": Rule("scored", "support", "Advice.status", "words:recommendation"),
    "1:$.full_case_gate": Rule(
        "scored", "support", "derived by case1_gate from the record's own fields; a gate that disagrees with them fails", "words:case_gate"
    ),
}
RULES: Final[Mapping[str, Rule]] = {  # M5a-1 has no case 3 rule (a test holds that)
    **{k: r for k, r in m5a1.RULES.items() if ".note_" not in k and k != "1:$.current_support"},
    **_REPLACED,
    **_NOTE_RULES,
    **_CASE1,
}
