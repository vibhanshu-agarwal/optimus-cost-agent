"""Plan 12.16 Task 4: `/memory episodes` on the host, through the real client and Gateway service (the archive's ledger is the
in-memory stand-in with migration 003's rules). The project is always the session's own registration: no command names one.
A purge asks once, bound to the project, episode, live row digest, ledger instance and a fresh action; denial or expiry deletes
nothing (the ACP confirmation path is tests/unit/acp/test_memory_commands.py's), and an unconfirmed outcome reconciles."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from optimus.acp import memory_commands as mc
from optimus_gateway.memory_episode_archive import EpisodeArchive
from tests.unit.context.test_authored_memory import _adapter
from tests.unit.optimus_gateway.test_memory_episode_browse import LEDGER, PagedLedger
from tests.unit.optimus_gateway.test_memory_store_commit import store


@pytest.fixture
def rig() -> tuple[mc.MemoryCommands, PagedLedger]:
    service, _server, _ = store()
    ledger = PagedLedger()
    service._store._archive = EpisodeArchive(ledger)
    commands = mc.MemoryCommands(_adapter(service), trusted=True, sanitize=lambda text: text, scope="s-1")
    return commands, ledger


def run(commands: mc.MemoryCommands, text: str) -> mc.MemoryAnswer:
    command = mc.parse_command(text, attachments=False)
    assert isinstance(command, mc.MemoryCommand), command
    return commands.run(command, block="command:1")


@pytest.mark.parametrize("text", ["/memory episodes all", "/memory episodes purge", "/memory episodes purge m-0123456789abcdef",
                                  "/memory episodes purge ep-0123 p-2", "/memory episodes next 2", "/memory episodes --project p-2"])
def test_no_command_names_a_project_or_a_malformed_episode(text: str) -> None:
    assert mc.parse_command(text, attachments=False) == mc.USAGE


def test_browse_shows_host_facts_newest_first_and_pages_on(rig: Any) -> None:
    commands, ledger = rig
    for n in range(1, 13):
        ledger.add("p-1", n)
    ledger.add("p-2", 50)
    text = run(commands, "/memory episodes").text
    assert "plaintext, not encrypted" in text and "`/memory episodes next`" in text
    assert ("- `ep-000000000000000c` · main at aaaaaaa · completed · touched src/a.py · 1 of 1 approved tests passed · "
            "commit: Change 12") in text
    assert "Change 2" not in text and "ep-0000000000000032" not in text  # another registration's rows never appear
    older = run(commands, "/memory episodes next").text
    assert "Change 2" in older and "Change 1" in older and "`/memory episodes next`" not in older
    assert "No more task history" in run(commands, "/memory episodes next").text
    assert all(project == "p-1" for project, _after in ledger.page_calls)


def test_a_purge_asks_once_bound_to_what_was_shown_and_reports_residue(rig: Any) -> None:
    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    asked = run(commands, f"/memory episodes purge {ident}")
    confirmation = asked.confirm
    assert confirmation is not None and confirmation.kind == "episodes" and not asked.text
    assert confirmation.meta["project"] == "p-1" and confirmation.meta["ledger"] == LEDGER
    assert confirmation.meta["digest"] == ledger.rows[("p-1", "sess-1", 1)]["digest"] and len(confirmation.meta["action"]) == 64
    assert "write-ahead log" in confirmation.text and "cannot be undone" in confirmation.text
    assert ledger.rows[("p-1", "sess-1", 1)]["summary"] is not None  # nothing happens before the user confirms
    done = commands.confirmed(confirmation).text
    assert done.startswith(f"Deleted the task history of `{ident}`") and "write-ahead log" in done
    assert ledger.rows[("p-1", "sess-1", 1)]["summary"] is None
    assert "was already deleted" in run(commands, f"/memory episodes purge {ident}").text


def test_a_confirmation_from_another_project_or_a_changed_row_deletes_nothing(rig: Any) -> None:
    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    confirmation = run(commands, f"/memory episodes purge {ident}").confirm
    assert confirmation is not None
    moved = mc.Confirmation(confirmation.kind, confirmation.title, confirmation.text, {**confirmation.meta, "project": "p-2"},
                            confirmation.nonce)
    assert "another project" in commands.confirmed(moved).text
    stale = mc.Confirmation(confirmation.kind, confirmation.title, confirmation.text, {**confirmation.meta, "digest": "0" * 64},
                            confirmation.nonce)
    assert "changed since you were asked" in commands.confirmed(stale).text
    ledger.ledger = "2" * 32
    assert "different usage ledger" in commands.confirmed(confirmation).text
    assert ledger.rows[("p-1", "sess-1", 1)]["summary"] is not None


def test_an_unconfirmed_purge_is_reconciled_by_the_same_action(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    confirmation = run(commands, f"/memory episodes purge {ident}").confirm
    assert confirmation is not None
    real = ledger.purge_episode

    def lost(*args: Any, **kwargs: Any) -> dict[str, str]:
        real(*args, **kwargs)  # the commit happened; its reply did not arrive
        return {"result": "uncertain"}

    monkeypatch.setattr(ledger, "purge_episode", lost)
    assert "is not confirmed" in commands.confirmed(confirmation).text
    monkeypatch.setattr(ledger, "purge_episode", real)
    reconciled = run(commands, f"/memory episodes purge {ident}").text  # no new question: the pending action is replayed
    assert reconciled.startswith(f"Deleted the task history of `{ident}`")
    assert "was already deleted" in run(commands, f"/memory episodes purge {ident}").text  # a new session's view


@pytest.mark.parametrize("committed", [False, True])
def test_consecutive_lost_answers_keep_the_same_confirmed_action(rig: Any, monkeypatch: pytest.MonkeyPatch, committed: bool) -> None:
    """Codex CP2 review, new 1: whether or not the lost purge committed, every retry replays the confirmed action and only a
    definitive answer forgets it; the user is never asked again and a second lost answer loses nothing."""
    from optimus.context.authored_memory import MemoryStoreUnavailable

    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    confirmation = run(commands, f"/memory episodes purge {ident}").confirm
    assert confirmation is not None
    action = confirmation.meta["action"]
    real = commands._store.purge_episode
    sent: list[str] = []

    def lost(episode: str, digest: str, ledger_id: str, act: str) -> Any:
        sent.append(act)
        if committed and len(sent) == 1:
            real(episode, digest, ledger_id, act)  # the first attempt committed; its answer was lost
        raise MemoryStoreUnavailable("the memory route cannot be reached")

    monkeypatch.setattr(commands._store, "purge_episode", lost)
    assert "is not confirmed" in commands.confirmed(confirmation).text
    retried = run(commands, f"/memory episodes purge {ident}")  # the row may still be live: no new question
    assert retried.confirm is None and "is not confirmed" in retried.text
    monkeypatch.setattr(commands._store, "purge_episode", lambda *args: (sent.append(args[3]), real(*args))[1])
    done = run(commands, f"/memory episodes purge {ident}").text
    assert done.startswith(f"Deleted the task history of `{ident}`") and sent == [action, action, action]
    assert ledger.rows[("p-1", "sess-1", 1)]["action"] == action and commands._episode_pending == {}


@pytest.mark.parametrize("result", ["timeout", "not_durable", "wrong_ledger"])
def test_a_retry_that_settles_nothing_keeps_the_pending_binding(rig: Any, monkeypatch: pytest.MonkeyPatch, result: str) -> None:
    """Codex CP2 resume #1, N1: a retry answered timeout, not_durable or wrong_ledger says nothing about the earlier attempt whose
    answer was lost, so the binding stays pending and the next retry replays the same action."""
    from optimus.context.authored_memory import MemoryStoreUnavailable

    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    confirmation = run(commands, f"/memory episodes purge {ident}").confirm
    assert confirmation is not None
    real = commands._store.purge_episode

    def lost(*_args: Any) -> Any:
        raise MemoryStoreUnavailable("the memory route cannot be reached")

    monkeypatch.setattr(commands._store, "purge_episode", lost)
    commands.confirmed(confirmation)
    monkeypatch.setattr(commands._store, "purge_episode", lambda *_args: {"result": result})
    retried = run(commands, f"/memory episodes purge {ident}").text
    assert commands._episode_pending[ident][2] == confirmation.meta["action"]
    # Codex CP2 resume #2, minor 3: the retry speaks for itself only; the earlier request is still unconfirmed
    assert "nothing was deleted" not in retried and "earlier deletion request" in retried and "still not confirmed" in retried
    monkeypatch.setattr(commands._store, "purge_episode", real)
    assert run(commands, f"/memory episodes purge {ident}").text.startswith(f"Deleted the task history of `{ident}`")
    assert ledger.rows[("p-1", "sess-1", 1)]["action"] == confirmation.meta["action"] and commands._episode_pending == {}


@pytest.mark.parametrize("answer", ["go", "cancel", "other", "expired"])
def test_through_acp_only_its_own_confirmation_purges(tmp_path: Path, answer: str) -> None:
    """The real adapter asks with a host-only `session/request_permission` (two options, never "always"); denial, another
    option or expiry (an error response) deletes nothing."""
    from tests.unit.acp.test_context_engine_admission import new_session, prompt_request, rpc
    from tests.unit.acp.test_memory_commands import _acp, _PurgeSource

    async def scenario() -> None:
        service, _server, _ = store()
        ledger = PagedLedger()
        service._store._archive = EpisodeArchive(ledger)
        ident = ledger.add("p-1", 1)
        adapter, outbound, runner = _acp(tmp_path, _PurgeSource(_adapter(service)))
        session_id = await new_session(adapter, tmp_path, mode="chat")
        task = asyncio.create_task(rpc(adapter, prompt_request(session_id, f"/memory episodes purge {ident}", "p-1")))
        asked = await asyncio.wait_for(outbound.wait_for_request("session/request_permission"), timeout=5)
        params = asked["params"]
        assert params["toolCall"]["toolCallId"].startswith("memory/episodes-")
        assert params["_meta"]["memoryEpisodes"]["project"] == "p-1" and params["_meta"]["memoryEpisodes"]["episode_id"] == ident
        assert [o["kind"] for o in params["options"]] == ["allow_once", "reject_once"]
        reply = {"go": {"outcome": {"outcome": "selected", "optionId": params["options"][0]["optionId"]}},
                 "cancel": {"outcome": {"outcome": "selected", "optionId": params["options"][1]["optionId"]}},
                 "other": {"outcome": {"outcome": "selected", "optionId": "approve"}},
                 "expired": {"error": {"code": -32000, "message": "request expired"}}}[answer]
        outbound.respond(asked["id"], reply)
        response = await asyncio.wait_for(task, timeout=5)
        assert response["result"]["stopReason"] == "end_turn"
        assert (ledger.rows[("p-1", "sess-1", 1)]["summary"] is None) is (answer == "go")
        assert runner.requests == []  # a memory command never reaches a model

    asyncio.run(scenario())


def test_read_only_sessions_browse_but_never_purge_and_a_missing_ledger_is_named(rig: Any) -> None:
    _commands, ledger = rig
    service, _server, _ = store()
    service._store._archive = EpisodeArchive(ledger)
    ident = ledger.add("p-1", 1)
    viewer = mc.MemoryCommands(_adapter(service), trusted=False, sanitize=lambda text: text, scope="s-1")
    assert ident in run(viewer, "/memory episodes").text
    assert run(viewer, f"/memory episodes purge {ident}").text == mc.READ_ONLY
    bare_service, _s, _ = store()
    bare = mc.MemoryCommands(_adapter(bare_service), trusted=True, sanitize=lambda text: text, scope="s-1")
    assert "needs the Gateway's usage ledger" in run(bare, "/memory episodes").text
    ledger.down = True
    assert run(viewer, "/memory episodes").text == mc._REFUSALS["ARCHIVE_UNAVAILABLE"]


def test_archive_refusals_are_refusals_never_unknown_outcomes(rig: Any) -> None:
    """CP2 review 1, finding 2: the Gateway sends archive refusals as 503, decided before any SQL write. Browse and purge say
    nothing was shown or deleted, and a refused purge is never left pending; only a lost answer is."""
    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    ledger.busy = True
    assert run(commands, "/memory episodes").text == mc._REFUSALS["ARCHIVE_BUSY"]
    ledger.busy = False
    confirmation = run(commands, f"/memory episodes purge {ident}").confirm
    assert confirmation is not None
    ledger.down = True
    assert commands.confirmed(confirmation).text == mc._REFUSALS["ARCHIVE_UNAVAILABLE"]
    assert commands._episode_pending == {} and ledger.rows[("p-1", "sess-1", 1)]["summary"] is not None
    assert run(commands, f"/memory episodes purge {ident}").text == mc._REFUSALS["ARCHIVE_UNAVAILABLE"]
    ledger.down = False
    assert all(d is not None for d in ledger.deadlines)  # every archive call ran under the request's deadline


def test_a_full_page_slot_is_a_refusal_and_other_commands_keep_memory_busy_unknown(rig: Any,
                                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus.context.authored_memory import MemoryStoreUnavailable

    commands, ledger = rig
    ledger.add("p-1", 1)

    def busy(*_args: Any, **_kwargs: Any) -> Any:
        raise MemoryStoreUnavailable("MEMORY_BUSY")

    monkeypatch.setattr(commands._store, "episodes", busy)
    assert run(commands, "/memory episodes").text == mc._REFUSALS["MEMORY_BUSY"]
    monkeypatch.setattr(commands._store, "read", busy)
    assert run(commands, "/memory view m-0123456789abcdef").text == mc.UNAVAILABLE  # a multi-step write may meet it midway


@pytest.mark.parametrize("code", ["ARCHIVE_BUSY", "ARCHIVE_UNAVAILABLE", "MEMORY_BUSY"])
def test_a_refused_retry_of_a_pending_purge_says_the_earlier_request_is_open(rig: Any, monkeypatch: pytest.MonkeyPatch,
                                                                             code: str) -> None:
    """Codex CP2 resume #3, minor 3: a retry the Gateway refuses before any SQL still says the earlier request is unconfirmed."""
    from optimus.context.authored_memory import MemoryStoreUnavailable

    commands, ledger = rig
    ident = ledger.add("p-1", 1)
    confirmation = run(commands, f"/memory episodes purge {ident}").confirm
    assert confirmation is not None

    def answer(text: str) -> Any:
        def raise_it(*_args: Any) -> Any:
            raise MemoryStoreUnavailable(text)
        return raise_it

    monkeypatch.setattr(commands._store, "purge_episode", answer("the memory route cannot be reached"))
    commands.confirmed(confirmation)  # the first answer was lost: pending
    monkeypatch.setattr(commands._store, "purge_episode", answer(code))
    retried = run(commands, f"/memory episodes purge {ident}").text
    assert retried.startswith(mc._REFUSALS[code]) and "still not confirmed" in retried
    assert commands._episode_pending[ident][2] == confirmation.meta["action"]

