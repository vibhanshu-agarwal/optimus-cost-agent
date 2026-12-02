"""Plan 12.16 Task 2: the Gateway's paired check for supersede_duplicate, under the append's fence, and what the store keeps."""

from __future__ import annotations

from typing import Any

import pytest

from optimus_gateway import memory_store
from optimus_security import memory_store_contract as msc
from tests.unit.optimus_gateway.test_memory_store_commit import append, call, event, lease, read, store

KEEPER, LOSER = "m-" + "1" * 16, "m-" + "9" * 16
SAID = "A felt ring stops the rattle."


def lesson(item: str, version: int = 1, **changes: Any) -> dict[str, Any]:
    fields = {
        "trust": "agent-derived",
        "kind": "lesson",
        "scope": "project",
        "title": "felt ring",
        "statement": SAID,
        "lineage": [f"{item[-4:]}:tool:0"],
        **changes,
    }
    return event(version, item=item, **fields)


def retire(loser: str = LOSER, keeper: str = KEEPER, keeper_version: int = 1, version: int = 2) -> dict[str, Any]:
    return event(
        version,
        item=loser,
        action="supersede_duplicate",
        status="superseded",
        trust="agent-derived",
        kind="lesson",
        scope="project",
        title="",
        statement="",
        lineage=[f"duplicate-of:{keeper}@{keeper_version}"],
    )


@pytest.fixture
def pair() -> tuple[Any, Any, int]:
    service, server, _ = store()
    token = lease(service)
    assert append(service, token, lesson(KEEPER))[0] == 200
    assert append(service, token, lesson(LOSER))[0] == 200
    return service, server, token


def outcome(service: Any, token: int, item: str, run: str) -> int:
    served = str(call(service, {"op": "read", "project": "p-1", "item": item})[1]["item"]["stream_id"])
    return call(
        service,
        {
            "op": "record_outcome",
            "project": "p-1",
            "token": token,
            "item": item,
            "version": 1,
            "run_id": run,
            "verdict": "passed",
            "settled_at_ms": 1_000,
            "stream_id": served,
            "credit": True,
            "epoch": "",
        },
    )[0]


def test_the_higher_id_retires_keeps_its_history_and_the_keeper_keeps_only_its_own_outcomes(pair: tuple[Any, Any, int]) -> None:
    service, server, token = pair
    assert outcome(service, token, KEEPER, "s:1") == 200 and outcome(service, token, LOSER, "s:2") == 200
    status, reply = append(service, token, retire())
    assert status == 200 and reply["durable_state"] == "confirmed"
    assert (read(service, LOSER)["status"], read(service, LOSER)["lineage"]) == ("superseded", [f"duplicate-of:{KEEPER}@1"])
    versions = call(service, {"op": "history", "project": "p-1", "item": LOSER, "limit": 20})[1]["versions"]
    assert [v["version"] for v in versions] == [2, 1] and versions[1]["statement"] == SAID  # the loser's history is kept
    outcomes = server.hashes[memory_store.MemoryStore._key("p-1", "outcomes")]
    assert KEEPER in outcomes and LOSER not in outcomes  # its credit does not transfer
    assert append(service, token, retire()) == (200, {**reply, "replayed": True})  # a replay appends nothing


@pytest.mark.parametrize("change", ["keeper-version", "keeper-withdrawn", "different", "keeper-higher", "user-item", "condition"])
def test_anything_uncertain_is_refused_under_the_fence(pair: tuple[Any, Any, int], change: str) -> None:
    service, _, token = pair
    request = retire()
    if change == "keeper-version":
        request = retire(keeper_version=2)
    elif change == "keeper-withdrawn":
        assert append(service, token, lesson(KEEPER, 2, action="withdraw", status="withdrawn", title="", statement=""))[0] == 200
    elif change == "different":
        assert append(service, token, lesson(LOSER, 2, statement="A felt ring stops the hum."))[0] == 200
        request = retire(version=3)
    elif change == "keeper-higher":
        request = retire(loser=KEEPER, keeper=LOSER)
    elif change == "user-item":
        user = event(item="m-" + "5" * 16, trust="user-authored", kind="fact", scope="project")
        assert append(service, token, user)[0] == 200
    elif change == "condition":
        assert append(service, token, lesson(LOSER, 2, lineage=["9999:tool:0", "branch:side"]))[0] == 200
        request = retire(version=3)
    assert append(service, token, request) == (409, msc.error_body("DUPLICATE_REFUSED"))


def test_a_stale_loser_version_is_a_version_conflict(pair: tuple[Any, Any, int]) -> None:
    service, _, token = pair
    assert append(service, token, lesson(LOSER, 2))[0] == 200  # changed meanwhile: the decision was for version 1
    request = {**retire(), "event_id": "e-other-2"}
    status, _ = call(
        service, {"op": "append", "project": "p-1", "token": token, "expected_version": 1, "idempotency_key": "d" * 64, "event": request}
    )
    assert status == 409


def test_export_keeps_the_keeper_reference_and_restore_accepts_it(pair: tuple[Any, Any, int]) -> None:
    service, _, token = pair
    append(service, token, retire())
    record = {**read(service, LOSER), "stream_id": "1-0"}
    exported = memory_store._exported(record)
    assert exported["lineage"] == [f"duplicate-of:{KEEPER}@1"] and exported["statement"] == "" and exported["title"] == ""
    assert msc.recovery_entry({**exported, "stream_id": "1-0"})["action"] == "supersede_duplicate"


@pytest.mark.parametrize("change", ["unresolved-lineage", "scope"])
def test_the_gateway_refuses_unresolved_lineage_and_a_changed_scope(change: str) -> None:
    """Codex CP1 finding 5."""
    service, _, _ = store()
    token = lease(service)
    assert append(service, token, lesson(KEEPER))[0] == 200
    lineage = ["imported:note-3"] if change == "unresolved-lineage" else [f"{LOSER[-4:]}:tool:0"]
    assert append(service, token, lesson(LOSER, lineage=lineage))[0] == 200
    request = retire() if change == "unresolved-lineage" else {**retire(), "scope": "other"}
    assert append(service, token, request) == (409, msc.error_body("DUPLICATE_REFUSED"))


def test_the_gateway_refuses_two_branch_conditions() -> None:
    service, _, _ = store()
    token = lease(service)
    for item, order in ((KEEPER, ["branch:main", "branch:side"]), (LOSER, ["branch:side", "branch:main"])):
        assert append(service, token, lesson(item, lineage=[f"{item[-4:]}:tool:0", *order]))[0] == 200
    assert append(service, token, retire()) == (409, msc.error_body("DUPLICATE_REFUSED"))
