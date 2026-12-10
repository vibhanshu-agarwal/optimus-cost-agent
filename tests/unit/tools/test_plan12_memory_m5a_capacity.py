"""Plan 12.17 Task 2, CP1: the cap rule over complete cold runs (the replay itself needs the kit's corpus bodies); Task 7: the
warm pass case 4's warm gate measures."""

from __future__ import annotations

from tools.plan12_memory import m5a_capacity as cap


def test_the_rule_is_the_ceiling_of_125_percent_of_the_largest_run_bounded_by_the_hard_ceiling() -> None:
    # 182 model operations and 364 sends, plus the replayed Spring operation (2 sends) and publication list (1 send).
    runs = [{"t": cap._total(184, 367, 3)}, {"t": cap._total(10, 20, 1)}]
    assert runs[0]["t"] == {"operations": 188, "sends": 371}
    assert cap._caps(runs, "t")["proposed_caps"] == {"operations": 235, "sends": 464}
    huge = [{"t": {"operations": 300, "sends": 700}}]
    assert cap._caps(huge, "t")["proposed_caps"] == {"operations": cap.MAX_CALLS_CEILING, "sends": cap.MAX_SENDS_CEILING}
    assert cap._caps([], "t")["proposed_caps"] == {"operations": 0, "sends": 0}


def test_a_warm_pass_over_the_cold_run_s_cache_charges_and_sends_nothing_for_models() -> None:
    """Case 4's warm gate measures this pass: the same root in a fresh run over the cache its cold run filled. A fresh cache
    is the revert check: the same pass then fetches the model and its sidecar again."""
    from context_engine.maven_model import parse_coordinate
    from optimus_gateway.dependency_cache import InMemoryCacheClient
    from optimus_gateway.dependency_fixture import FixtureTransport
    from tests.unit.optimus_gateway.test_dependency_routes import CONTROLS

    replay = cap._Replay(FixtureTransport.controls(CONTROLS, label="unit controls"))
    root, cache = parse_coordinate("org.springframework.boot:spring-boot:4.1.3"), InMemoryCacheClient()
    cold = replay.warm(root, {}, cache)  # the first pass over an empty cache is a cold walk
    warm = replay.warm(root, {}, cache)
    assert (cold["model_operations"], cold["model_sends"]) == (1, 2), cold
    assert warm == {**warm, "model_operations": 0, "model_sends": 0, "nodes": 1, "frontier": [], "stops": []}, warm
    assert replay.warm(root, {}, InMemoryCacheClient())["model_sends"] == 2
    run = {"nodes": cold["nodes"], "frontier": cold["frontier"]}
    assert cap._warm_passes({**run, "warm": warm})
    assert not cap._warm_passes({**run, "warm": {**warm, "seconds": cap.WARM_SECONDS + 0.001}})
    assert not cap._warm_passes({**run, "warm": {**warm, "frontier": ["missing"]}})  # differs from the cold walk
    assert not cap._warm_passes({**run, "warm": {**warm, "model_sends": 1}})
    assert cap._warm_passes({"nodes": 1, "frontier": ["unmanaged_conflict"], "warm": {**warm, "frontier": ["unmanaged_conflict"]}})


def test_case_4_s_root_is_the_workspace_root_whose_body_the_contract_pins() -> None:
    import pytest

    index = {"workspace_roots": {"com.example:web:1": "hex:aa", "com.example:cloud:1": "hex:bb"}}
    contract = {"selectors": {"workspace_input_body_sha256": {"web": "hex:aa", "cloud": "hex:bb"}}}
    assert cap._case4_root(contract, index) == "com.example:web:1"
    with pytest.raises(ValueError):
        cap._case4_root({"selectors": {"workspace_input_body_sha256": {"web": "hex:cc"}}}, index)
