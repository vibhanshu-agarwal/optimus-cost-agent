"""Plan 12.16 Task 1: verified outcomes in the memory store: the bounded per-project hash, its fence and its durability proof."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from optimus_gateway import memory_store
from optimus_security import memory_store_contract as msc
from tests.unit.optimus_gateway.test_memory_store_commit import append, call, event, lease, store

ITEM = "m-0123456789abcdef"
DAY = 86_400_000


def lesson(version: int = 1, **changes: Any) -> dict[str, Any]:
    return event(version, trust="agent-derived", kind="lesson", **changes)


def served_at(service: Any, item: str = ITEM) -> str:
    return str(call(service, {"op": "read", "project": "p-1", "item": item})[1]["item"]["stream_id"])


def record(
    service: Any,
    token: int,
    run: str,
    at: int,
    verdict: str = "passed",
    version: int = 1,
    *,
    credit: bool | None = None,
    stream: str | None = None,
    epoch: str = "",
) -> tuple[int, dict[str, Any]]:
    return call(
        service,
        {
            "op": "record_outcome",
            "project": "p-1",
            "token": token,
            "item": ITEM,
            "version": version,
            "run_id": run,
            "verdict": verdict,
            "settled_at_ms": at,
            "stream_id": stream if stream is not None else served_at(service),
            "credit": verdict == "passed" if credit is None else credit,
            "epoch": epoch,
        },
    )


def outcomes(service: Any, *items: str) -> tuple[int, dict[str, Any]]:
    return call(service, {"op": "outcomes", "project": "p-1", "items": list(items or (ITEM,))})


def evidence(service: Any) -> dict[str, Any] | None:
    status, reply = outcomes(service)
    assert status == 200, reply
    return reply["outcomes"].get(ITEM)


@pytest.fixture
def admitted() -> tuple[Any, Any, int]:
    service, server, _ = store()
    token = lease(service)
    assert append(service, token, lesson())[0] == 200
    return service, server, token


@pytest.mark.parametrize("order", [("new", "old"), ("old", "new")])
def test_both_delivery_orders_settle_to_the_same_state(admitted: tuple[Any, Any, int], order: tuple[str, str]) -> None:
    service, _, token = admitted
    runs = {"new": ("s:3", 3 * DAY, "failed"), "old": ("s:2", 2 * DAY, "passed")}
    for name in order:
        status, reply = record(service, token, *runs[name])
        assert status == 200 and reply == {"status": "ok", "recorded": True, "durable_state": "confirmed"}
    assert evidence(service) == {"version": 1, "latest": [3 * DAY, "s:3", "failed"], "passed": [[2 * DAY, "s:2"]]}


def test_a_replay_changes_nothing_and_is_still_confirmed(admitted: tuple[Any, Any, int]) -> None:
    service, server, token = admitted
    record(service, token, "s:2", 2 * DAY)
    sync = server.strings.get(memory_store.MemoryStore._key("p-1", "sync"))
    assert record(service, token, "s:2", 2 * DAY) == (200, {"status": "ok", "recorded": False, "durable_state": "confirmed"})
    assert record(service, token, "s:2", 2 * DAY, "failed") == (409, msc.error_body("OUTCOME_CONFLICT"))  # never changes
    assert server.strings.get(memory_store.MemoryStore._key("p-1", "sync")) != sync  # the replay's WAITAOF covered something
    assert evidence(service) == {"version": 1, "latest": [2 * DAY, "s:2", "passed"], "passed": [[2 * DAY, "s:2"]]}


def test_the_newest_sixteen_successes_are_kept_and_an_older_one_after_rollover_changes_nothing(admitted: tuple[Any, Any, int]) -> None:
    service, _, token = admitted
    for n in range(1, 18):
        record(service, token, f"s:{n}", n * DAY)
    kept = evidence(service)
    assert kept is not None and [run for _at, run in kept["passed"]] == [f"s:{n}" for n in range(17, 1, -1)]
    assert record(service, token, "s:1", 1 * DAY)[1]["recorded"] is False  # replay after rollover
    assert record(service, token, "s:0", 0)[1]["recorded"] is False  # below the full window's cutoff
    assert evidence(service) == kept


def test_an_older_success_enters_the_window_without_changing_the_newer_failure(admitted: tuple[Any, Any, int]) -> None:
    service, _, token = admitted
    record(service, token, "s:5", 5 * DAY, "failed")
    record(service, token, "s:4", 4 * DAY)
    assert evidence(service) == {"version": 1, "latest": [5 * DAY, "s:5", "failed"], "passed": [[4 * DAY, "s:4"]]}


def test_a_stale_version_or_a_retired_item_is_refused_and_a_new_version_starts_neutral(admitted: tuple[Any, Any, int]) -> None:
    service, server, token = admitted
    record(service, token, "s:2", 2 * DAY)
    outcomes_key = memory_store.MemoryStore._key("p-1", "outcomes")
    assert ITEM in server.hashes[outcomes_key]
    assert record(service, token, "s:3", 3 * DAY, version=2) == (409, msc.error_body("OUTCOME_STALE"))
    assert append(service, token, lesson(2))[0] == 200  # an update retires version 1 and its evidence
    assert evidence(service) is None
    assert ITEM not in server.hashes[outcomes_key]  # removed in the update's transaction, not just ignored
    assert record(service, token, "s:3", 3 * DAY, version=1) == (409, msc.error_body("OUTCOME_STALE"))
    assert record(service, token, "s:4", 4 * DAY, version=2)[0] == 200
    withdrawn = lesson(3, action="withdraw", status="withdrawn", title="", statement="")
    assert append(service, token, withdrawn)[0] == 200
    assert evidence(service) is None and record(service, token, "s:5", 5 * DAY, version=3) == (409, msc.error_body("OUTCOME_STALE"))


def test_a_purge_clears_the_evidence(tmp_path: Path) -> None:
    from tests.unit.optimus_gateway.test_memory_store_purge import purge
    from tests.unit.optimus_gateway.test_memory_store_purge import store as purge_store

    service, server, _ = purge_store(tmp_path)
    token = lease(service)
    assert append(service, token, lesson())[0] == 200
    record(service, token, "s:2", 2 * DAY)
    assert ITEM in server.hashes[memory_store.MemoryStore._key("p-1", "outcomes")]
    assert purge(service, token)[0] == 200
    assert ITEM not in server.hashes[memory_store.MemoryStore._key("p-1", "outcomes")]


def test_an_unknown_item_or_a_lost_lease_writes_nothing(admitted: tuple[Any, Any, int]) -> None:
    service, server, token = admitted
    body = {
        "op": "record_outcome",
        "project": "p-1",
        "token": token,
        "item": "m-" + "f" * 16,
        "version": 1,
        "run_id": "s:2",
        "verdict": "passed",
        "settled_at_ms": 0,
        "stream_id": "1-0",
        "credit": True,
        "epoch": "",
    }
    assert call(service, body) == (409, msc.error_body("OUTCOME_STALE"))
    assert record(service, token + 1, "s:2", 2 * DAY) == (409, msc.error_body("LEASE_LOST"))
    assert (
        memory_store.MemoryStore._key("p-1", "outcomes") not in server.hashes
        or not server.hashes[memory_store.MemoryStore._key("p-1", "outcomes")]
    )


def test_an_unconfirmed_write_says_so_and_an_unproven_read_gives_nothing(admitted: tuple[Any, Any, int]) -> None:
    service, server, token = admitted
    server.fsync = 0
    assert record(service, token, "s:2", 2 * DAY)[1]["durable_state"] == "unconfirmed"
    assert outcomes(service) == (503, msc.error_body("MEMORY_UNAVAILABLE"))  # the host keeps the baseline order


def test_a_reconnect_during_the_read_gives_nothing(admitted: tuple[Any, Any, int]) -> None:
    service, server, token = admitted
    record(service, token, "s:2", 2 * DAY)
    writer = service._store._writer
    stream = memory_store.MemoryStore._key("p-1", "events")

    def reconnect() -> None:
        writer.connection = 8
        server.touch(stream)

    server.before_exec = reconnect
    status, _ = outcomes(service)
    assert status == 503


def test_evidence_written_for_another_event_of_the_same_version_reads_as_neutral(admitted: tuple[Any, Any, int]) -> None:
    """CP1 (Fable finding 10): the stored state is bound to the item's exact event, not only its version."""
    import json

    service, server, token = admitted
    record(service, token, "s:2", 2 * DAY)
    key = memory_store.MemoryStore._key("p-1", "outcomes")
    state = json.loads(server.hashes[key][ITEM])
    server.hashes[key][ITEM] = json.dumps({**state, "event": "e-other"}).encode()
    assert evidence(service) is None


def test_only_agent_lessons_are_credited() -> None:
    """CP1 (Fable finding 8): a user-authored or imported item never records an outcome."""
    service, _server, _ = store()
    token = lease(service)
    for trust, kind in (("user-authored", "fact"), ("legacy-import", "fact")):
        item = "m-" + ("5" if trust == "user-authored" else "6") * 16
        assert append(service, token, event(item=item, trust=trust, kind=kind))[0] == 200
        body = {
            "op": "record_outcome",
            "project": "p-1",
            "token": token,
            "item": item,
            "version": 1,
            "run_id": "s:2",
            "verdict": "passed",
            "settled_at_ms": 0,
            "stream_id": served_at(service, item),
            "credit": True,
            "epoch": "",
        }
        assert call(service, body) == (409, msc.error_body("OUTCOME_STALE"))


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("failed", False, 2), ("passed", True, 2)),  # a failed run replayed as passed at the same time
        (("passed", True, 2), ("passed", True, 3)),  # a retained run replayed with a later time
        (("passed", False, 2), ("passed", True, 2)),  # the newest run replayed with credit it did not earn
        (("passed", True, 2), ("passed", False, 2)),
    ],
    ids=["failed-then-passed", "later-time", "credit-added", "credit-removed"],
)
def test_conflicting_facts_for_a_known_run_change_nothing(admitted: tuple[Any, Any, int], first: tuple, second: tuple) -> None:
    """Codex CP1 finding 2."""
    service, _, token = admitted
    assert record(service, token, "s:2", first[2] * DAY, first[0], credit=first[1])[0] == 200
    before = evidence(service)
    assert record(service, token, "s:2", second[2] * DAY, second[0], credit=second[1]) == (409, msc.error_body("OUTCOME_CONFLICT"))
    assert evidence(service) == before


def test_a_pass_without_credit_moves_the_verdict_but_adds_no_strength(admitted: tuple[Any, Any, int]) -> None:
    service, _, token = admitted
    record(service, token, "s:2", 2 * DAY, "failed")
    record(service, token, "s:3", 3 * DAY, "passed", credit=False)  # its own check passed, a sibling did not
    assert evidence(service) == {"version": 1, "latest": [3 * DAY, "s:3", "passed"], "passed": []}


def test_a_delayed_write_for_an_event_no_longer_served_is_refused(admitted: tuple[Any, Any, int]) -> None:
    """Codex CP1 finding 1: the job names the exact stream position it was served; a restore re-stamps every event."""
    service, _, token = admitted
    assert record(service, token, "s:2", 2 * DAY, stream="9-9") == (409, msc.error_body("OUTCOME_STALE"))
    assert evidence(service) is None


def test_a_write_from_another_stream_generation_is_refused(admitted: tuple[Any, Any, int]) -> None:
    """Codex CP1 finding 1: a restore re-uses stream positions, so its random identity fences the write and the read."""
    service, server, token = admitted
    assert record(service, token, "s:2", 2 * DAY, epoch="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa") == (409, msc.error_body("OUTCOME_STALE"))
    server.strings[memory_store.MemoryStore._key("p-1", "epoch")] = b"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    assert record(service, token, "s:2", 2 * DAY, epoch="") == (409, msc.error_body("OUTCOME_STALE"))
    assert record(service, token, "s:2", 2 * DAY, epoch="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")[0] == 200
    assert outcomes(service)[1]["epoch"] == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def test_a_list_read_that_races_a_restore_is_refused(admitted: tuple[Any, Any, int], monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP1 (third answer): rows of the old fold are never labelled with a new restore identity."""
    service, server, _token = admitted
    real = memory_store.MemoryStore._whole

    def restored_meanwhile(record: Any) -> Any:
        server.strings[memory_store.MemoryStore._key("p-1", "epoch")] = (
            b"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"  # another Gateway restored during the page
        )
        return real(record)

    monkeypatch.setattr(memory_store.MemoryStore, "_whole", staticmethod(restored_meanwhile))
    status, _ = call(service, {"op": "list", "project": "p-1", "scope": "s-1", "limit": 10})
    assert status == 503
    monkeypatch.undo()
    status, reply = call(service, {"op": "list", "project": "p-1", "scope": "s-1", "limit": 10})
    assert status == 200 and reply["epoch"] == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def test_a_restore_by_another_gateway_rebuilds_the_writer_fold_even_at_an_equal_head(admitted: tuple[Any, Any, int]) -> None:
    """Codex CP1 (fourth answer): a new restore identity invalidates the cached writer fold, whatever the stream head."""
    service, server, token = admitted
    record(service, token, "s:2", 2 * DAY)  # warms this Gateway's writer fold
    store = service._store
    stale = store._writer_folds["p-1"]
    restored = "c" * 32
    server.strings[memory_store.MemoryStore._key("p-1", "epoch")] = restored.encode()  # another Gateway restored the project
    assert record(service, token, "s:3", 3 * DAY, epoch=restored)[0] == 200
    assert store._writer_folds["p-1"] is not stale and store._writer_epochs["p-1"] == restored
