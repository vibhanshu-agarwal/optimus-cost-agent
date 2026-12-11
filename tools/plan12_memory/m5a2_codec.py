"""Plan 12.18 Task 9 (M5a-2): the successor codec, pinned by the successor manifest's `codec` blob.

M5a-1's rules (`m5a_codec.RULES`) stay unchanged as history. The successor starts from them and removes what M5a-1 deferred
to this plan (Fable 5.2 design review, round 158, finding 2): case 8's native comparison is scored, and case 4's warm
timing is scored against the CP3 released-boundary receipt. Case 3 has no rules until Task 8's release-note route defines
its projection, and is held by name so it can never score as an unknown leaf. Gradle, uv and conventions rules land with
the successor contract (Task 9's later slices); until then their leaves trip `unmapped:` and fail.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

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

RULES: Final[Mapping[str, Rule]] = {**m5a1.RULES, **_REPLACED}  # M5a-1 has no case 3 rule (a test holds that)
