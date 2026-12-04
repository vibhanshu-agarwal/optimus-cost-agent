"""Plan 12.17 Task 2, CP1: the cap rule over complete cold runs (the replay itself needs the kit's corpus bodies)."""

from __future__ import annotations

from tools.plan12_memory import m5a_capacity as cap


def test_the_rule_is_the_ceiling_of_125_percent_of_the_largest_run_bounded_by_the_hard_ceiling() -> None:
    runs = [{"t": cap._total(182, 364, 3)}, {"t": cap._total(10, 20, 1)}]
    assert runs[0]["t"] == {"operations": 188, "sends": 371}
    assert cap._caps(runs, "t")["proposed_caps"] == {"operations": 235, "sends": 464}
    huge = [{"t": {"operations": 300, "sends": 700}}]
    assert cap._caps(huge, "t")["proposed_caps"] == {"operations": cap.MAX_CALLS_CEILING, "sends": cap.MAX_SENDS_CEILING}
    assert cap._caps([], "t")["proposed_caps"] == {"operations": 0, "sends": 0}
