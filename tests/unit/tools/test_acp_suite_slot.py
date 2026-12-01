"""The ACP scenario suite's slot pool and per-slot Redis database (#748 step 4): what a run is pointed at, and which slot it takes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.support import acp_suite_slot
from tests.support.acp_suite_slot import Slot, SlotError, lease_any, load_pool

SEED = "a" * 40


@pytest.fixture(autouse=True)
def _private_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The machine-wide port and database locks live in this test's own folder, apart from any live run's."""
    monkeypatch.setattr(acp_suite_slot, "LOCK_DIR", tmp_path / "locks")


def _slot_dir(parent: Path, name: str, gateway: int, stub: int, db: object) -> Path:
    root = parent / name
    root.mkdir()
    data = {"gateway_port": gateway, "stub_port": stub, "seed_commit": SEED}
    if db is not None:
        data["redis_db"] = db
    (root / "slot.json").write_text(json.dumps(data), encoding="utf-8")
    return root


def test_a_launch_uses_the_slot_database_never_the_default_one(tmp_path: Path) -> None:
    slot = Slot(root=tmp_path, gateway_port=18861, stub_port=18869, seed_commit=SEED, redis_db=9)
    assert slot.launch_env()["OPTIMUS_REDIS_URL"] == "redis://127.0.0.1:6379/9"


@pytest.mark.parametrize("db", [0, 16, -1, True, "9", 9.0])
def test_a_slot_refuses_a_database_outside_1_to_15(tmp_path: Path, db: object) -> None:
    with pytest.raises(SlotError, match="Redis database"):
        Slot(root=tmp_path, gateway_port=18861, stub_port=18869, seed_commit=SEED, redis_db=db)  # type: ignore[arg-type]
    with pytest.raises(SlotError, match="Redis database"):
        Slot.load(_slot_dir(tmp_path, "s", 18861, 18869, db))


def test_a_slot_prepared_before_step_4_says_what_to_add(tmp_path: Path) -> None:
    with pytest.raises(SlotError, match="names no redis_db"):
        Slot.load(_slot_dir(tmp_path, "old", 18861, 18869, None))


def test_a_pool_lists_its_slots_in_order(tmp_path: Path) -> None:
    one, two = _slot_dir(tmp_path, "one", 18861, 18869, 9), _slot_dir(tmp_path, "two", 18871, 18879, 10)
    slots = load_pool(f" {one} ;{two};")
    assert [(slot.root, slot.redis_db) for slot in slots] == [(one.resolve(), 9), (two.resolve(), 10)]


@pytest.mark.parametrize(
    ("second", "why"),
    [((18871, 18879, 9), "database"), ((18869, 18879, 10), "stub port as Gateway port"), ((18871, 18869, 10), "stub port")],
)
def test_a_pool_refuses_slots_that_share_a_port_or_a_database(tmp_path: Path, second: tuple[int, int, int], why: str) -> None:
    one, two = _slot_dir(tmp_path, "one", 18861, 18869, 9), _slot_dir(tmp_path, "two", *second)
    with pytest.raises(SlotError, match="must not share"):
        load_pool(f"{one};{two}")


def test_a_pool_refuses_one_slot_named_twice_and_an_empty_list(tmp_path: Path) -> None:
    one = _slot_dir(tmp_path, "one", 18861, 18869, 9)
    with pytest.raises(SlotError, match="must not share"):
        load_pool(f"{one};{one}")
    with pytest.raises(SlotError, match="no slot folder"):
        load_pool(" ; ")


def test_a_run_takes_the_first_slot_no_other_run_holds(tmp_path: Path) -> None:
    slots = load_pool(f"{_slot_dir(tmp_path, 'one', 18861, 18869, 9)};{_slot_dir(tmp_path, 'two', 18871, 18879, 10)}")
    with lease_any(slots) as first:
        assert first == slots[0]
        with lease_any(slots) as second:
            assert second == slots[1]
            with pytest.raises(SlotError, match="all 2 slots are in use"), lease_any(slots):
                pass
    with lease_any(slots) as again:
        assert again == slots[0], "a released slot is free again"


@pytest.mark.parametrize("second", [(18871, 18879, 9), (18871, 18869, 10)], ids=["same database", "same stub port"])
def test_slots_of_different_pools_that_share_a_resource_never_run_at_once(tmp_path: Path, second: tuple[int, int, int]) -> None:
    """Round-1 review: two pools, each listing only its own folder, pass load_pool; the machine-wide lock still keeps a
    second run off a port or database the first holds, and frees it when the first ends."""
    mine = load_pool(str(_slot_dir(tmp_path, "one", 18861, 18869, 9)))
    theirs = load_pool(str(_slot_dir(tmp_path, "two", *second)))
    with lease_any(mine):
        with pytest.raises(SlotError, match="all 1 slots are in use"), lease_any(theirs):
            pass
    with lease_any(theirs) as slot:
        assert slot == theirs[0]
