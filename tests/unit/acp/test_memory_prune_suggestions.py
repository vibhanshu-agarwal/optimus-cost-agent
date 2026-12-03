"""Plan 12.16 Task 2: prune suggestions in /memory from a matched failed check, cleared by a later pass, through /forget."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from optimus.acp import memory_commands as mc
from tests.unit.acp.test_memory_commands import SCOPE, _remembered, _run
from tests.unit.context.test_authored_memory import _adapter
from tests.unit.optimus_gateway.test_memory_store_commit import append, call, event, lease
from tests.unit.optimus_gateway.test_memory_store_purge import store as purge_store

LESSON, OTHER = "m-" + "1" * 16, "m-" + "9" * 16
DAY = 86_400_000


def _setup(tmp_path: Path) -> tuple[Any, mc.MemoryCommands]:
    service = purge_store(tmp_path)[0]
    token = lease(service, owner="seed")
    for item in (LESSON, OTHER):
        assert (
            append(
                service,
                token,
                event(
                    item=item,
                    trust="agent-derived",
                    kind="lesson",
                    scope=SCOPE,
                    title="felt ring",
                    statement="A felt ring stops the rattle.",
                    lineage=[f"{item[-4:]}:tool:0"],
                ),
            )[0]
            == 200
        )
    call(service, {"op": "lease", "project": "p-1", "owner": "seed", "action": "release", "token": token})
    return service, mc.MemoryCommands(_adapter(service), trusted=True, sanitize=lambda value: value, scope=SCOPE)


def _settle(service: Any, item: str, run: str, at: int, verdict: str) -> None:
    token = lease(service, owner="worker")
    at_event = str(call(service, {"op": "read", "project": "p-1", "item": item})[1]["item"]["stream_id"])
    assert (
        call(
            service,
            {
                "op": "record_outcome",
                "project": "p-1",
                "token": token,
                "item": item,
                "version": 1,
                "run_id": run,
                "verdict": verdict,
                "settled_at_ms": at,
                "stream_id": at_event,
                "credit": verdict == "passed",
                "epoch": "",
            },
        )[0]
        == 200
    )
    call(service, {"op": "lease", "project": "p-1", "owner": "worker", "action": "release", "token": token})


def _line(text: str, item: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(f"- `{item}@"))


def test_a_matched_failure_suggests_the_version_bound_forget_and_a_later_pass_clears_it(tmp_path: Path) -> None:
    service, commands = _setup(tmp_path)
    assert "check failed" not in _run(commands, "/memory").text  # no evidence: no suggestion
    _settle(service, LESSON, "s:2", 20_000 * DAY, "failed")
    line = _line(_run(commands, "/memory").text, LESSON)
    assert f"its approved check failed on 2024-10-04: `/forget {LESSON}@1` withdraws it" in line
    assert "check failed" not in _line(_run(commands, "/memory").text, OTHER)  # only the item's own evidence
    _settle(service, LESSON, "s:3", 20_001 * DAY, "passed")
    assert "check failed" not in _run(commands, "/memory").text


def test_forget_withdraws_the_exact_version_and_remember_stays_independent(tmp_path: Path) -> None:
    service, commands = _setup(tmp_path)
    _settle(service, LESSON, "s:2", 20_000 * DAY, "failed")
    assert _run(commands, f"/forget {LESSON}@1").notices[0][0].action == "withdraw"
    text = _run(commands, "/memory").text
    assert "check failed" not in text
    assert "forgotten (history kept)" in _line(text, LESSON)  # the exact version withdrawn, nothing deleted
    remembered = _remembered(commands, "A felt ring stops the rattle.")  # the user's own statement is a separate user item
    assert remembered[0] not in (LESSON, OTHER)


def test_an_unproven_read_suggests_nothing(tmp_path: Path) -> None:
    service, commands = _setup(tmp_path)
    _settle(service, LESSON, "s:2", 20_000 * DAY, "failed")
    service._store._redis.server.fsync = 0  # no WAITAOF proof
    service._store._writer.server.fsync = 0
    assert "check failed" not in _run(commands, "/memory").text


def test_a_superseded_duplicate_says_what_it_duplicates(tmp_path: Path) -> None:
    service, commands = _setup(tmp_path)
    token = lease(service, owner="worker")
    retire = event(
        2,
        item=OTHER,
        action="supersede_duplicate",
        status="superseded",
        trust="agent-derived",
        kind="lesson",
        scope=SCOPE,
        title="",
        statement="",
        lineage=[f"duplicate-of:{LESSON}@1"],
    )
    assert append(service, token, retire)[0] == 200
    call(service, {"op": "lease", "project": "p-1", "owner": "worker", "action": "release", "token": token})
    assert f"duplicate of `{LESSON}@1`, kept in its history" in _line(_run(commands, "/memory").text, OTHER)


def test_purging_a_keeper_names_the_duplicates_that_still_hold_its_text(tmp_path: Path) -> None:
    """CP3 review 1, finding 3: a lesson superseded as the purged item's duplicate keeps its own copy of the same statement;
    the purge report names it with the purge that deletes it, and a purge with no duplicates says nothing more."""
    service, commands = _setup(tmp_path)
    token = lease(service, owner="worker")
    retire = event(
        2,
        item=OTHER,
        action="supersede_duplicate",
        status="superseded",
        trust="agent-derived",
        kind="lesson",
        scope=SCOPE,
        title="",
        statement="",
        lineage=[f"duplicate-of:{LESSON}@1"],
    )
    assert append(service, token, retire)[0] == 200
    call(service, {"op": "lease", "project": "p-1", "owner": "worker", "action": "release", "token": token})
    asked = _run(commands, f"/forget {LESSON}@1 --purge")
    assert asked.purge is not None
    done = commands.purge(asked.purge).text
    assert f"`/forget {OTHER}@2 --purge` deletes it." in done and "hold the same text" in done
    assert f"`/forget {OTHER}@2 --purge`" in asked.purge.note and asked.purge.note.startswith(" This purge does not reach")  # before
    alone, other = _setup(tmp_path / "alone")
    asked = _run(other, f"/forget {LESSON}@1 --purge")
    assert asked.purge is not None and "duplicate" not in other.purge(asked.purge).text


def test_duplicates_of_duplicates_are_named_and_an_incomplete_listing_is_disclosed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 review, F3: a duplicate of a duplicate holds the same text too; an already-purged item's report names them as
    well; a listing that could not be read in full says other duplicates may exist."""
    from optimus.acp.memory_notices import purge_permission_params

    service, commands = _setup(tmp_path)
    third = "m-" + "f" * 16  # the higher id retires, so a duplicate of OTHER needs a higher id than OTHER
    token = lease(service, owner="worker")
    assert (
        append(
            service,
            token,
            event(
                item=third,
                trust="agent-derived",
                kind="lesson",
                scope=SCOPE,
                title="felt ring",
                statement="A felt ring stops the rattle.",
                lineage=["ffff:tool:0"],
            ),
        )[0]
        == 200
    )
    for loser, keeper in ((third, OTHER), (OTHER, LESSON)):  # third duplicates OTHER, which later duplicates LESSON
        retire = event(
            2,
            item=loser,
            action="supersede_duplicate",
            status="superseded",
            trust="agent-derived",
            kind="lesson",
            scope=SCOPE,
            title="",
            statement="",
            lineage=[f"duplicate-of:{keeper}@1"],
        )
        assert append(service, token, retire)[0] == 200
    call(service, {"op": "lease", "project": "p-1", "owner": "worker", "action": "release", "token": token})
    asked = _run(commands, f"/forget {LESSON}@1 --purge")
    assert (
        asked.purge is not None
        and f"`/forget {OTHER}@2 --purge`" in asked.purge.note
        and f"`/forget {third}@2 --purge`" in asked.purge.note
    )
    params = purge_permission_params(
        "s", project="p-1", item=LESSON, version=1, title="t", nonce="n", option="o", cancel_option="c", note=asked.purge.note
    )
    assert params["toolCall"]["content"][0]["content"]["text"].endswith(asked.purge.note)  # shown on the card before confirming
    commands.purge(asked.purge)
    again = _run(commands, f"/forget {LESSON}@3 --purge").text  # already purged (withdraw, tombstone): the report still names them
    assert f"`/forget {third}@2 --purge`" in again
    from optimus.acp import memory_commands as mc_module

    monkeypatch.setattr(mc_module, "DUPLICATE_PAGES", 0)  # the listing is not read at all
    assert "could not be read in full" in _run(commands, f"/forget {LESSON}@3 --purge").text


def test_every_purge_says_unlinked_copies_are_not_checked_and_a_slow_scan_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 resume #1, F3 and minor 5: a complete listing still says other unlinked items may hold the same text, and the
    advisory scan stops at its budget with the incomplete-listing warning instead of eating the command's wait."""
    from optimus.acp import memory_commands as mc_module

    _service, commands = _setup(tmp_path)
    note = commands._duplicates_note(LESSON, before=True)
    assert "without being linked to this one" in note and "could not be read in full" not in note
    import threading
    import time

    release = threading.Event()
    listing = commands._store.items

    def stalled(*args: Any, **kwargs: Any) -> Any:  # a listing read still in flight when the budget ends
        release.wait(5)
        return listing(*args, **kwargs)

    monkeypatch.setattr(commands._store, "items", stalled)
    monkeypatch.setattr(mc_module, "DUPLICATE_SECONDS", 0.1)
    started = time.monotonic()
    note = commands._duplicates_note(LESSON, before=True)
    release.set()
    assert "could not be read in full" in note and time.monotonic() - started < 2.0

    # Codex CP3 resume #3, minor 1: a stalled first page that returns a continuation cursor starts no second read
    calls: list[int] = []
    second = threading.Event()

    def one_page(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) > 1:
            second.set()
            return [], None
        time.sleep(0.3)
        return [], "next"

    monkeypatch.setattr(commands._store, "items", one_page)
    note = commands._duplicates_note(LESSON, before=True)
    assert "could not be read in full" in note
    assert not second.wait(1.0) and len(calls) == 1
