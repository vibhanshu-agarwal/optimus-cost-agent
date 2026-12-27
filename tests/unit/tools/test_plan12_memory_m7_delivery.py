"""Plan 12.22 v2, CP2: whole shipped turns on the real runner, client and Gateway, compared with what was measured."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

import pytest

from context_engine.context_pack import Pack
from optimus.context.context_budget import BudgetPolicy
from optimus.context.memory_session import MemorySession
from optimus.runtime.modes import ExecutionMode
from tests.unit.tools.test_plan12_memory_m7_evaluate import (  # noqa: F401 - ready, root, small and small_scale are fixtures
    EVERY,
    FILES,
    TASK,
    Bench,
    _bytes,
    _questions,
    ready,
    root,
    small,
    small_scale,
)
from tools.plan12_memory import m7_delivery, m7_evaluate
from tools.plan12_memory.m7_delivery import KINDS, Product, differences, opened, other_turns
from tools.plan12_memory.m7_search import Held, Profile, chat_request, prepare

FROZEN = BudgetPolicy("model-aware", 900, 200, 100, 400)  # E's shape, scaled to these small trees


class Shop(Bench):
    """The small trees, with the shipped attachment scaled down and everything else in the turn as production has it."""

    def __init__(self, root: Path, product: Product) -> None:  # noqa: F811
        super().__init__(root)
        self.product = product
        self.profiles["haiku"] = Profile("haiku", FROZEN, 100_000, _bytes)


@pytest.fixture
def product() -> Iterator[Product]:
    with opened() as made:
        made.shipped = replace(made.shipped, pack_budget=FROZEN, estimate_request=_bytes, usable_input_tokens=100_000)
        yield made


@pytest.fixture
def shop(root: Path, product: Product, monkeypatch: pytest.MonkeyPatch) -> Shop:  # noqa: F811
    monkeypatch.setattr(m7_evaluate, "FROZEN", FROZEN)
    whole = m7_delivery.notes  # these trees have no room beside a full section
    monkeypatch.setattr(m7_delivery, "notes", lambda: whole(3))
    return Shop(root, product)


def _ready(shop: Shop) -> MemorySession:
    return m7_evaluate._ready(shop.tree("java"), shop.profiles["haiku"])


def test_the_shipped_attachment_is_the_one_a_launch_makes() -> None:
    with opened() as made:
        assert made.shipped.pack_budget == m7_evaluate.FROZEN == m7_evaluate.shipped_profiles()["haiku"].budget
        assert made.shipped.model_id == m7_evaluate.MODEL


def test_a_sent_turn_is_the_measured_one_and_any_difference_is_named(shop: Shop) -> None:
    session, profile, held = _ready(shop), shop.profiles["haiku"], Held()
    measured = prepare(session.turn(), TASK, profile, 400, held)
    whole = replace(measured, text=chat_request(session.turn(), TASK, measured.text))
    sent = shop.product.send(session.turn(), shop.root, TASK, held=held)
    assert differences(whole, sent.prepared) == [] and sent.requests == (whole.text,) and sent.retry is None
    today = shop.product.send(
        session.turn(),
        shop.root,
        TASK,
        held=held,
        attachment=replace(shop.product.shipped, pack_budget=replace(FROZEN, extra_signatures=0)),
    )
    assert differences(whole, today.prepared) == ["text", "shown", "tokens"]


def test_only_what_the_provider_received_counts_as_sent(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_delivery, "digest_of", lambda _text: "hex:" + "0" * 64)
    with pytest.raises(RuntimeError, match="did not receive"):
        shop.product.send(_ready(shop).turn(), shop.root, TASK, held={})


def test_every_other_kind_of_turn_is_sent_as_frozen(shop: Shop) -> None:
    found = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)
    assert found == {kind: {"sent": found[kind]["sent"], "stopped": 0, "wrong": []} for kind in KINDS}
    assert all(row["sent"] for row in found.values())


def _padded(shop: Shop, *, but: str = "") -> Shop:
    """The same trees, indexed again with every file but one grown past what a turn may show whole."""
    for name, text in FILES.items():
        if name != but:
            (shop.root / name).write_text(text + "\n" * 40_000, encoding="utf-8", newline="\n")
    return Shop(shop.root, shop.product)


def _named(shop: Shop) -> list[str]:
    """The files a turn could name, in the order they are shown."""
    pack = prepare(_ready(shop).turn(), TASK, Profile("larger", FROZEN, 100_000, _bytes), 400, Held())
    return list(dict.fromkeys(row.path for row in pack.shown if row.symbol))


def test_a_named_file_too_large_to_show_stops_the_turn_as_today_and_the_next_file_is_named(shop: Shop) -> None:
    shop = _padded(shop, but=_named(shop)[-1])
    named = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)["named"]
    assert named["wrong"] == [] and named["stopped"] == 3 * (len(_named(shop)) - 1) > 0 and named["sent"] == 3


def test_a_prompt_whose_every_file_is_too_large_tests_nothing_and_says_so(shop: Shop) -> None:
    shop = _padded(shop)
    named = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)["named"]
    assert named["sent"] == 0 and named["stopped"] > 0 and named["wrong"] == ["0: nothing to name"]


def test_a_named_file_that_only_the_shipped_turn_stops_on_is_wrong(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    send = Product.send

    def stopped(self: Product, *parts: Any, **how: Any) -> Any:
        sent = send(self, *parts, **how)
        grown = (how["attachment"] or self.shipped).pack_budget.extra_signatures
        return replace(sent, requests=(), prepared=replace(sent.prepared, shown=())) if grown and "Look at" in parts[2] else sent

    monkeypatch.setattr(Product, "send", stopped)
    named = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)["named"]
    assert any(line.startswith("0: dropped src/") for line in named["wrong"])


def test_a_smaller_pack_under_another_name_is_wrong(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    made = Pack.__init__

    def misnamed(self: Pack, *parts: Any, **how: Any) -> None:
        made(self, *parts, **{**how, "fallback": "without-added"})

    monkeypatch.setattr(Pack, "__init__", misnamed)
    found = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)
    assert found["first retry"]["wrong"] == ["0: the smaller pack is not the one it is called"]
    assert found["later retry"]["wrong"] == ["0: the smaller pack is not the one it is called"]


def test_a_shipped_setting_that_is_not_the_frozen_one_is_seen_in_every_kind(shop: Shop) -> None:
    shop.product.shipped = replace(shop.product.shipped, pack_budget=replace(FROZEN, extra_signatures=150))
    found = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)
    assert all("0: not the frozen turn" in found[kind]["wrong"] for kind in ("named", "dependencies", "agent"))


def test_what_todays_pack_showed_and_the_shipped_one_does_not_is_named(shop: Shop) -> None:
    shop.product.shipped = replace(shop.product.shipped, pack_budget=BudgetPolicy("legacy", 60, None))
    found = other_turns(shop.product, _ready(shop), shop.root, [TASK], FROZEN)
    assert any(line.startswith("0: dropped src/shop/") for line in found["agent"]["wrong"])


def test_dependency_notes_reach_the_request_beside_the_larger_pack(shop: Shop) -> None:
    turn = _ready(shop).turn()
    turn.dependencies = m7_delivery.notes()
    sent = shop.product.send(turn, shop.root, TASK, held={})
    assert m7_delivery.NOTE in sent.requests[0] and sent.prepared.shown


def test_an_agent_turn_sends_the_same_pack(shop: Shop) -> None:
    session, held = _ready(shop), Held()
    chat, agent = (
        shop.product.send(session.turn(), shop.root, TASK, held=held, mode=mode) for mode in (ExecutionMode.CHAT, ExecutionMode.AGENT)
    )
    assert agent.requests and agent.prepared.shown == chat.prepared.shown and agent.requests[0] != chat.requests[0]


# --- the phase ------------------------------------------------------------------------------------------------------------


@pytest.mark.usefixtures("small")
def test_delivery_passes_when_every_question_is_sent_as_it_was_measured(shop: Shop) -> None:
    report = m7_evaluate.deliver(shop, _questions(), prompts=EVERY, earlier=None, upgrade=[])
    assert (report["verdict"], report["missing"], report["sent_otherwise"]) == ("PASS", [], [])
    assert report["gates"]["questions not sent as frozen"]["passes"] and report["gates"]["other turns not sent as frozen"]["passes"]
    assert set(report["other_turns"]) == {"java", "optimus"}


@pytest.mark.usefixtures("small")
def test_one_question_sent_otherwise_stops_delivery(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = shop.product.send, []

    def once(*parts: Any, **how: Any) -> Any:
        calls.append(parts)
        sent = real(*parts, **how)
        return replace(sent, prepared=replace(sent.prepared, tokens=1)) if len(calls) == 1 else sent

    monkeypatch.setattr(shop.product, "send", once)
    report = m7_evaluate.deliver(shop, _questions(), prompts=EVERY, earlier=None, upgrade=[])
    assert (report["verdict"], report["sent_otherwise"]) == ("MISS", ["java-0: tokens"])
    assert report["rows"]["haiku"]["E"]["java-0"]["tokens"] == 1  # what was really sent is what is scored


@pytest.mark.usefixtures("small")
def test_delivery_says_which_questions_moved_since_the_screening(shop: Shop) -> None:
    rows = m7_evaluate.screen(shop, _questions(), prompts=EVERY)["rows"]
    rows["haiku"]["B"]["java-0"]["met"] = []
    shop.peaks = [100.0] * 4
    assert m7_evaluate.deliver(shop, _questions(), prompts=EVERY, earlier=rows, upgrade=[])["moved_since_screen"] == {
        "B": ["java-0"],
        "E": [],
    }


@pytest.mark.usefixtures("small")
def test_an_upgrade_that_moved_the_index_stops_delivery(shop: Shop) -> None:
    report = m7_evaluate.deliver(shop, _questions(), prompts=EVERY, earlier=None, upgrade=["the upgrade wrote to the index"])
    assert report["verdict"] == "MISS" and not report["gates"]["an earlier index not used as it was"]["passes"]


def test_a_shipped_budget_that_is_not_the_frozen_one_is_refused(shop: Shop) -> None:
    shop.profiles["haiku"] = replace(shop.profiles["haiku"], budget=replace(FROZEN, target=199))
    with pytest.raises(m7_evaluate.Refused, match="not the frozen"):
        m7_evaluate.deliver(shop, _questions(), prompts=EVERY, earlier=None, upgrade=[])


@pytest.mark.usefixtures("small")
def test_another_model_given_the_added_room_stops_delivery(shop: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    assert m7_evaluate.added_elsewhere() == []
    monkeypatch.setattr(m7_evaluate, "added_elsewhere", lambda: ["another/model"])
    report = m7_evaluate.deliver(shop, _questions(), prompts=EVERY, earlier=None, upgrade=[])
    assert (report["verdict"], report["gates"]["other models given the added room"]["value"]) == ("MISS", 1)


def test_a_run_names_every_file_it_measured_with() -> None:
    assert {"m1_scale.py", "m2b_launch.py", "m2b_paid.py", "m7_delivery.py", "m7_evaluate.py", "m7_search.py"} <= set(m7_evaluate.code())


def test_a_run_on_uncommitted_code_is_refused_and_leaves_no_record(ready: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(m7_evaluate, "uncommitted", lambda _repository: " M src/optimus/context/memory_session.py")
    with pytest.raises(m7_evaluate.Refused, match="changed since the commit"):
        m7_evaluate.main(["--phase", "delivery", "--manifest", str(ready)])
    assert not (ready.parent / "delivery.json").exists()


@pytest.mark.parametrize("wrong, status", [([], 0), (["the upgrade wrote to the index"], 1)])
def test_the_command_fails_unless_delivery_passed(
    ready: Path,  # noqa: F811
    root: Path,  # noqa: F811
    product: Product,
    monkeypatch: pytest.MonkeyPatch,
    wrong: list[str],
    status: int,
) -> None:
    class Stack(Shop):
        trees: ClassVar[list[Any]] = []
        sampled: ClassVar[list[Any]] = []

        def __init__(self, *_parts: Any) -> None:
            super().__init__(root, product)

        def upgraded(self, _case: Any, prompts: Any) -> dict[str, Any]:
            assert prompts
            return {"wrong": wrong}

        def store(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(m7_evaluate, "Stack", Stack)
    monkeypatch.setattr(m7_evaluate, "FROZEN", FROZEN)
    monkeypatch.setattr(m7_evaluate, "opened", lambda: nullcontext(product))
    monkeypatch.setattr(m7_evaluate, "changed_since_frozen", lambda *_parts: ["src/optimus/context/context_why.py"])
    whole = m7_delivery.notes
    monkeypatch.setattr(m7_delivery, "notes", lambda: whole(3))
    assert m7_evaluate.main(["--phase", "delivery", "--manifest", str(ready)]) == status
    [attempt] = json.loads((ready.parent / "delivery.json").read_text(encoding="utf-8"))["attempts"]
    assert (attempt["state"], attempt["result"]["verdict"]) == ("complete", "MISS" if status else "PASS")
    assert attempt["src_changed_since_frozen"] and not (ready.parent / "search.json").exists()


# --- an index from before the change ----------------------------------------------------------------------------------------


def _side(**changes: Any) -> dict[str, Any]:
    return {"records": 0, "today": ["a", "b"], "shipped": ["a", "b"], **changes}


BEFORE, AFTER, BACK = _side(records=900), _side(shipped=["c", "d"]), _side()


def test_an_index_from_before_the_change_is_used_as_it_is_and_the_way_back_works() -> None:
    assert m7_delivery.moved_by_upgrade(BEFORE, AFTER, BACK) == []


@pytest.mark.parametrize(
    "sides, said",
    [
        ((_side(), AFTER, BACK), "the earlier code published nothing"),
        ((BEFORE, {**AFTER, "records": 4}, BACK), "the upgrade wrote to the index"),
        ((BEFORE, {**AFTER, "today": ["a", "x"]}, BACK), "the upgrade changed what was sent without the added entries"),
        ((BEFORE, {**AFTER, "shipped": ["a", "b"]}, BACK), "the upgrade added nothing"),
        ((BEFORE, AFTER, {**BACK, "records": 4}), "the way back wrote to the index"),
        ((BEFORE, AFTER, {**BACK, "shipped": ["c", "d"]}), "the way back does not send what was sent before"),
    ],
)
def test_each_thing_an_upgrade_may_not_do_is_named(sides: tuple[dict[str, Any], ...], said: str) -> None:
    assert m7_delivery.moved_by_upgrade(*sides) == [said]
