"""The ACP scenario suite's slot pool and per-slot Redis database (#748 step 4): what a run is pointed at, and which slot it takes."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.support.acp_suite_slot import Slot, SlotError, lease_any, load_pool

SEP = os.pathsep  # the pool's separator: ";" on Windows, ":" on Linux

SEED = "a" * 40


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
    slots = load_pool(f" {one} {SEP}{two}{SEP}")
    assert [(slot.root, slot.redis_db) for slot in slots] == [(one.resolve(), 9), (two.resolve(), 10)]


@pytest.mark.parametrize(
    ("second", "why"),
    [((18871, 18879, 9), "database"), ((18869, 18879, 10), "stub port as Gateway port"), ((18871, 18869, 10), "stub port")],
)
def test_a_pool_refuses_slots_that_share_a_port_or_a_database(tmp_path: Path, second: tuple[int, int, int], why: str) -> None:
    one, two = _slot_dir(tmp_path, "one", 18861, 18869, 9), _slot_dir(tmp_path, "two", *second)
    with pytest.raises(SlotError, match="must not share"):
        load_pool(f"{one}{SEP}{two}")


def test_a_pool_refuses_one_slot_named_twice_and_an_empty_list(tmp_path: Path) -> None:
    one = _slot_dir(tmp_path, "one", 18861, 18869, 9)
    with pytest.raises(SlotError, match="must not share"):
        load_pool(f"{one}{SEP}{one}")
    with pytest.raises(SlotError, match="no slot folder"):
        load_pool(f" {SEP} ")


def test_a_run_takes_the_first_slot_no_other_run_holds(tmp_path: Path) -> None:
    slots = load_pool(f"{_slot_dir(tmp_path, 'one', 18861, 18869, 9)}{SEP}{_slot_dir(tmp_path, 'two', 18871, 18879, 10)}")
    with lease_any(slots) as first:
        assert first == slots[0]
        with lease_any(slots) as second:
            assert second == slots[1]
            with pytest.raises(SlotError, match="all 2 slots are in use"), lease_any(slots):
                pass
    with lease_any(slots) as again:
        assert again == slots[0], "a released slot is free again"


class _FakeRedis:
    """Keys and one claims hash, matched with Redis glob rules (fnmatchcase covers *, ? and [...])."""

    def __init__(self, keys: set[str], claims: set[str]) -> None:
        self.keys, self.claims = keys, claims

    def __enter__(self) -> _FakeRedis:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def scan_iter(self, *, match: str, count: int):
        import fnmatch

        return [key for key in sorted(self.keys) if fnmatch.fnmatchcase(key, match)]

    def delete(self, *keys: str) -> int:
        gone = self.keys & set(keys)
        self.keys -= gone
        return len(gone)

    def hdel(self, name: str, *fields: str) -> int:
        assert name == "optimus:usage:claims"
        gone = self.claims & set(fields)
        self.claims -= gone
        return len(gone)


MINE, THEIRS = "session-" + "1" * 32, "session-" + "2" * 32
MY_REQUEST, THEIR_REQUEST = "gw-" + "a" * 32, "gw-" + "b" * 32


def test_a_run_deletes_only_its_own_keys_and_claims(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Round-3 review: unrelated keys and claims in the slot's database survive the run's cleanup."""
    mine = {
        f"run:{MINE}:1:metadata",
        f"telemetry:run:{MINE}:1:metrics:cost_usd",
        f"agent:plan:{MINE}:1:latest",
        f"optimus:usage:{MINE}:1:cost_usd",
    }
    theirs = {f"run:{THEIRS}:1:metadata", f"telemetry:run:{THEIRS}:1:metrics:cost_usd", "optimus:usage:claims", f"notes:{MINE}:x"}
    fake = _FakeRedis(mine | theirs, {MY_REQUEST, THEIR_REQUEST})
    slot = Slot(root=tmp_path, gateway_port=18861, stub_port=18869, seed_commit=SEED, redis_db=9)
    monkeypatch.setattr(Slot, "_client", lambda self, database: fake)
    assert slot.run_keys(MINE) == 4
    assert slot.delete_run_state(MINE, [MY_REQUEST]) == 5
    assert fake.keys == theirs, "only the run's own families go; a key outside them stays, for the test to flag"
    assert fake.claims == {THEIR_REQUEST}


@pytest.mark.parametrize("session", ["session-*", "*", "session-" + "1" * 31, f"{MINE}:*", "SESSION-" + "1" * 32])
def test_cleanup_refuses_anything_but_one_optimus_session_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str) -> None:
    fake = _FakeRedis({f"run:{THEIRS}:1:metadata"}, {THEIR_REQUEST})
    slot = Slot(root=tmp_path, gateway_port=18861, stub_port=18869, seed_commit=SEED, redis_db=9)
    monkeypatch.setattr(Slot, "_client", lambda self, database: fake)
    with pytest.raises(SlotError, match="not an Optimus session id"):
        slot.delete_run_state(session, [])
    with pytest.raises(SlotError, match="not Gateway request ids"):
        slot.delete_run_state(MINE, ["gw-*"])
    assert fake.keys == {f"run:{THEIRS}:1:metadata"} and fake.claims == {THEIR_REQUEST}
