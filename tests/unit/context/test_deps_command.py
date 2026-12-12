"""Plan 12.17 Task 5: the `/deps` command's strict parser (A1, D1) and its run over the real service, client and Gateway handler
(D1: the typed lookup's one-use grant)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from optimus.context import deps_command as dc
from optimus.context.dependency_client import DependencyClient, DependencyRun
from optimus.context.dependency_service import DependencyService, DependencySession
from optimus.guardrails.permissions import ExecutionMode
from optimus_security import gateway_identity as gi
from tests.unit.context.test_dependency_service import World, controls, workspace, world
from tests.unit.context.test_dependency_turn import service

NAMED = b"<metadata><groupId>org.y</groupId><artifactId>named</artifactId><versioning><versions><version>1</version><version>2</version></versions></versioning></metadata>"
NAMED_URL = "https://repo1.maven.org/maven2/org/y/named/maven-metadata.xml"


@pytest.fixture
def online() -> Iterator[World]:
    yield from world([*controls(), ("GET", NAMED_URL, None, 200, NAMED)])


def allow_direct(online: World) -> None:
    """The opt-in policy on the client side only: the signed literal is unchanged, as in the client's own tests."""
    binding = online.client._binding  # noqa: SLF001
    online.client._binding = replace(binding, policy=replace(binding.policy, allow_direct_coordinate=True))  # noqa: SLF001


@pytest.mark.parametrize(
    "text",
    [
        "hello",
        "please /deps inventory",
        "> /deps inventory",
        "`/deps inventory`",
        "```\n/deps inventory\n```",
        "see this\n/deps inventory",
        "/depsx inventory",
        "/DEPS inventory",
        "",
    ],
)
def test_a_quoted_embedded_or_second_line_deps_is_an_ordinary_prompt(text: str) -> None:
    assert dc.parse(text, attachments=False) is None


def test_the_command_is_the_whole_single_text_block() -> None:
    assert dc.parse("/deps inventory", attachments=True) == dc.ATTACHED
    assert dc.parse("/deps lookup org.y:named", attachments=True) == dc.ATTACHED
    assert dc.parse("/deps inventory\nmore", attachments=False) == dc.ONE_LINE
    assert dc.parse("/deps inventory more", attachments=False) == dc.ONE_LINE
    assert dc.parse("  /deps inventory \n", attachments=False) == dc.DepsCommand("inventory", {"selector": None}, None)


@pytest.mark.parametrize("text", ["/deps", "/deps help", " /deps   HELP "])
def test_help(text: str) -> None:
    assert dc.parse(text, attachments=False) == dc.HELP


@pytest.mark.parametrize(
    "text",
    [
        "/deps frobnicate",
        "/deps why",
        "/deps lookup org.y:na/me",
        "/deps lookup org.y:named module=a",
        "/deps inventory prerelease",
        "/deps lookup org.x:a..b",  # the artifact grammar, not only its characters (Fable Task 5 review 3)
        "/deps why org.x:a..b",
    ],
)
def test_a_grammar_refusal_is_the_answer_and_nothing_is_a_command(text: str) -> None:
    refusal = dc.parse(text, attachments=False)
    assert isinstance(refusal, str) and refusal.startswith("`/deps` refused:") and "Nothing was sent" in refusal


def test_only_a_typed_lookup_names_a_direct_coordinate() -> None:
    lookup = dc.parse("/deps lookup org.y:named prerelease", attachments=False)
    assert lookup == dc.DepsCommand("lookup", {"group": "org.y", "artifact": "named", "allow_prerelease": True}, ("org.y", "named"))
    for text in ("/deps why org.x:a", "/deps diff org.x:a 2", "/deps inventory", "/deps advice", "/deps advisories", "/deps conflicts"):
        command = dc.parse(text, attachments=False)
        assert isinstance(command, dc.DepsCommand) and command.direct is None, text


def _run(online: World, root: Path, text: str) -> tuple[dc.DepsRun, str]:
    command = dc.parse(text, attachments=False)
    assert isinstance(command, dc.DepsCommand)
    run = dc.DepsRun(service(online, root), session_id="s", mode=ExecutionMode.AGENT, command=command)
    return run, run.execute()


def test_a_direct_grant_is_issued_for_the_typed_lookup_and_spent_once(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    allow_direct(online)
    root = workspace(tmp_path)
    grants: list[tuple[str, dict[str, Any]]] = []
    real = DependencySession.lookup

    def twice(self: DependencySession, group: str, artifact: str, *, phase: Any, grant: str | None = None, **kwargs: Any) -> Any:
        grants.append(("lookup", {"grant": grant}))
        first = real(self, group, artifact, phase=phase, grant=grant, **kwargs)
        again = real(self, group, artifact, phase=phase, grant=grant, **kwargs)  # the same grant, already spent
        assert again.status == "failed" and "dependency.origin_unknown" in (again.reason or ""), again
        return first

    monkeypatch.setattr(DependencySession, "lookup", twice)
    _run_, text = _run(online, root, "/deps lookup org.y:named")
    assert "deps.lookup: ok" in text and "version 2" in text, text
    assert grants and grants[0][1]["grant"] is not None
    assert online.sent().count(NAMED_URL) == 1, online.sent()  # not a public group, and it went out once


def test_without_the_opt_in_the_typed_lookup_is_an_ordinary_listed_one(online: World, tmp_path: Path) -> None:
    root = workspace(tmp_path)
    _run_, text = _run(online, root, "/deps lookup org.y:named")
    assert "deps.lookup: failed" in text and "not looked up (dependency.origin_unknown)" in text, text  # D1 wording
    assert NAMED_URL not in online.sent()


def test_no_other_operation_gets_a_grant(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    allow_direct(online)
    root = workspace(tmp_path)
    issued: list[str] = []
    from optimus.context.dependency_client import DependencyRun

    real = DependencyRun.grant_direct
    monkeypatch.setattr(DependencyRun, "grant_direct", lambda self, action, fields: (issued.append(action), real(self, action, fields))[1])
    for text in ("/deps inventory", "/deps why org.x:a", "/deps conflicts", "/deps diff org.x:a 2", "/deps advice", "/deps advisories"):
        _run(online, root, text)
    assert issued == []
    _run(online, root, "/deps lookup org.y:named")
    assert issued == ["publication"]


def test_a_start_that_is_refused_sends_nothing(online: World, tmp_path: Path) -> None:
    online.client._binding = "dependency.launch_identity_unavailable"  # type: ignore[assignment]  # noqa: SLF001
    _run_, text = _run(online, workspace(tmp_path), "/deps inventory")
    assert "dependency.launch_identity_unavailable" in text and "Nothing was sent" in text
    assert online.sent() == []


def test_a_cancel_before_the_operation_cancels_the_run_and_answers_nothing(online: World, tmp_path: Path) -> None:
    command = dc.parse("/deps inventory", attachments=False)
    assert isinstance(command, dc.DepsCommand)
    run = dc.DepsRun(service(online, workspace(tmp_path)), session_id="s", mode=ExecutionMode.AGENT, command=command)
    run.cancel()
    assert run.execute() == "" and online.sent() == []


def test_a_fault_inside_the_service_is_answered_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    """A local command always answers: a fault inside the service is the command's answer (its type only) and one fixed warning
    naming the operation and the type, never the message or a traceback; nothing escapes into the prompt handler."""

    class Faulting:
        def clock(self) -> float:
            return 0.0

        def start(self, **_: Any) -> Any:
            raise RuntimeError("secret detail")

    command = dc.parse("/deps inventory", attachments=False)
    assert isinstance(command, dc.DepsCommand)
    with caplog.at_level("WARNING", logger=dc.__name__):
        text = dc.DepsRun(Faulting(), session_id="s", mode=ExecutionMode.AGENT, command=command).execute()
    assert text == "`/deps inventory` could not be completed (RuntimeError)."
    assert "secret detail" not in text
    assert [record.getMessage() for record in caplog.records] == ["/deps inventory failed (RuntimeError)"]
    assert not any(record.exc_info for record in caplog.records)


# --- Codex Task 5 review 2 and 3: cancellation withdraws unsent work at once; one deadline bounds the signed run --------


def _record_posts(online: World, after: Any = None) -> list[tuple[str | None, str | None]]:
    """Every request the host makes to the Gateway, as (path, action); ``after(path, action)`` runs once each returns."""
    posts: list[tuple[str | None, str | None]] = []
    real = online.client._post_factory  # noqa: SLF001

    def factory(settings: Any, **kw: Any) -> Any:
        post = real(settings, **kw)

        def recorded(raw: bytes, **kwargs: Any) -> Any:
            action = json.loads(raw).get("action") if kw.get("path") != gi.PATH else None
            posts.append((kw.get("path"), action))
            reply = post(raw, **kwargs)
            if after is not None:
                after(kw.get("path"), action)
            return reply

        return recorded

    online.client._post_factory = factory  # noqa: SLF001
    return posts


def _deps(online: World, root: Path, text: str) -> dc.DepsRun:
    command = dc.parse(text, attachments=False)
    assert isinstance(command, dc.DepsCommand)
    return dc.DepsRun(service(online, root), session_id="s", mode=ExecutionMode.AGENT, command=command)


def test_a_cancel_withdraws_a_read_poised_to_send_before_it_returns(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The publication has its transport and is at its last checks when the command is cancelled. The Gateway is never told
    here (its cancel is replaced by a recorder, as if that send were held), so only the stop `cancel` sets before it returns
    can keep the read from leaving."""
    allow_direct(online)
    run = _deps(online, workspace(tmp_path), "/deps lookup org.y:named")
    told: list[str] = []
    monkeypatch.setattr(DependencyRun, "cancel", lambda self: told.append(self.run_id))
    real_post, fired = DependencyRun._post, []  # noqa: SLF001

    def poised(self: DependencyRun, route: str) -> Any:
        post = real_post(self, route)
        if run._session is not None and not fired:  # noqa: SLF001 - the run is open: this is the lookup's transport
            fired.append(route)
            run.cancel()
        return post

    monkeypatch.setattr(DependencyRun, "_post", poised)
    text = run.execute()
    assert fired and "dependency.cancelled" in text, text
    assert NAMED_URL not in online.sent(), online.sent()


def test_a_command_cancelled_while_it_waited_for_a_worker_sends_nothing(online: World, tmp_path: Path) -> None:
    posts = _record_posts(online)
    run = _deps(online, workspace(tmp_path), "/deps inventory")
    run.cancel()
    assert run.execute() == ""
    assert posts == [] and online.sent() == []  # not even the attestation


def test_a_cancel_after_the_attestation_stops_before_the_signed_open(online: World, tmp_path: Path) -> None:
    run: list[dc.DepsRun] = []
    posts = _record_posts(online, after=lambda path, action: run[0].cancel() if path == gi.PATH else None)
    run.append(_deps(online, workspace(tmp_path), "/deps inventory"))
    assert run[0].execute() == ""
    assert posts == [(gi.PATH, None)], posts  # attested, then nothing: no open
    assert online.sent() == []


def test_the_signed_run_ends_by_the_deadline_fixed_before_the_command_was_queued(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Any] = []
    bodies: list[dict[str, Any]] = []
    real_start = DependencyService.start
    monkeypatch.setattr(DependencyService, "start", lambda self, **kw: (opened.append(real_start(self, **kw)), opened[-1])[1])
    real = online.client._post_factory  # noqa: SLF001
    online.client._post_factory = lambda settings, **kw: (  # noqa: SLF001
        lambda post: lambda raw, **kwargs: (bodies.append(json.loads(raw)), post(raw, **kwargs))[1]
    )(real(settings, **kw))
    run = _deps(online, workspace(tmp_path), "/deps inventory")
    assert "deps.inventory" in run.execute()
    [session] = opened
    assert session.run._run_deadline == run.deadline  # noqa: SLF001
    [signed_open] = [body for body in bodies if body.get("action") == "open"]
    assert signed_open["run_deadline_utc"] == session.run._wall(run.deadline)  # noqa: SLF001


def test_a_worker_that_starts_after_the_command_deadline_sends_nothing(online: World, tmp_path: Path) -> None:
    posts = _record_posts(online)
    run = _deps(online, workspace(tmp_path), "/deps inventory")
    real = online.client._monotonic  # noqa: SLF001
    online.client._monotonic = lambda: real() + dc.WAIT_SECONDS + 1.0  # type: ignore[method-assign]  # noqa: SLF001
    text = run.execute()
    assert "dependency.deadline" in text and posts == [] and online.sent() == [], (text, posts)


# --- Codex Task 5 review 1, 5 and 6 -----------------------------------------------------------------------------------


def test_the_off_answer_names_the_launchs_typed_reason() -> None:
    assert dc.unavailable(None) == dc.DISABLED and dc.unavailable("dependency.disabled") == dc.DISABLED
    text = dc.unavailable("dependency.launch_identity_unavailable")
    assert "dependency.launch_identity_unavailable" in text and "Nothing was sent" in text


def test_an_overlength_diff_coordinate_is_refused_before_any_run(online: World, tmp_path: Path) -> None:
    group, artifact, version = "g" * 120, "a" * 64, "1" * 20  # each part within its own bound, the whole past 200 bytes
    text = dc.parse(f"/deps diff {group}:{artifact} {version}", attachments=False)
    assert isinstance(text, str) and "outside the coordinate grammar" in text, text


def test_a_cancel_during_the_signed_open_stops_the_run_before_its_operation(online: World, tmp_path: Path) -> None:
    """The cancel arrives while the open is in flight, after the last pre-open check: the opened run is cancelled at once and
    the operation never starts."""
    run: list[dc.DepsRun] = []
    posts = _record_posts(online, after=lambda path, action: run[0].cancel() if action == "open" else None)
    run.append(_deps(online, workspace(tmp_path), "/deps inventory"))
    assert run[0].execute() == ""
    assert [action for _path, action in posts] == [None, "open", "cancel"], posts
    assert online.sent() == []


# --- Fable's review of the fixes: the Gateway is still told after a stop; a cancel before the run is handed over ----------


def test_a_stopped_run_still_tells_the_gateway_once(online: World, tmp_path: Path) -> None:
    posts = _record_posts(online)
    session = service(online, workspace(tmp_path)).start(session_id="s", mode=ExecutionMode.AGENT)
    assert isinstance(session, DependencySession)
    session.run.stop()
    session.run.cancel()
    session.run.cancel()
    assert [action for _path, action in posts] == [None, "open", "cancel"], posts


def test_a_cancel_at_the_opens_last_checks_withdraws_the_open(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The run is not yet handed to the command, so only the command's own stop, read at the open's last check, can keep the
    signed open from leaving after `cancel` returns."""
    posts = _record_posts(online)
    run = _deps(online, workspace(tmp_path), "/deps inventory")
    real_post, fired = DependencyRun._post, []  # noqa: SLF001

    def poised(self: DependencyRun, route: str) -> Any:
        post = real_post(self, route)
        if not fired:  # the first request on a new run is its open
            fired.append(route)
            run.cancel()
        return post

    monkeypatch.setattr(DependencyRun, "_post", poised)
    assert run.execute() == ""
    assert fired and posts == [(gi.PATH, None)], posts  # attested; the open never left
    assert online.sent() == []


def test_the_indexed_turns_cancel_withdraws_a_read_poised_to_send(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As for `/deps`: the Gateway is never told here, so only the stop the turn's cancel sets before it returns keeps the
    lookup's read from leaving."""
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    monkeypatch.setattr(DependencyRun, "cancel", lambda self: None)
    real_post, fired = DependencyRun._post, []  # noqa: SLF001

    def poised(self: DependencyRun, route: str) -> Any:
        post = real_post(self, route)
        if turn.started and not fired:  # the run is open: this is the lookup's transport
            fired.append(route)
            turn.cancel()
        return post

    monkeypatch.setattr(DependencyRun, "_post", poised)
    text, _ = turn.run("lookup org.x:a")
    assert fired and "dependency.cancelled" in text, text
    assert online.sent() == [], online.sent()


def test_the_clients_off_reason_is_its_refused_binding(online: World) -> None:
    assert online.client.off_reason is None
    refused = DependencyClient(binding="dependency.launch_identity_unavailable", settings=online.client._settings, guard=None)  # noqa: SLF001
    assert refused.off_reason == "dependency.launch_identity_unavailable"


# --- Codex re-review of c6592dd: the attestation's last check; a request already in its transport ---------------------


def test_a_cancel_while_the_attestation_is_set_up_sends_nothing(online: World, tmp_path: Path) -> None:
    posts = _record_posts(online)
    run = _deps(online, workspace(tmp_path), "/deps inventory")
    inner = online.client._post_factory  # noqa: SLF001

    def factory(settings: Any, **kw: Any) -> Any:
        post = inner(settings, **kw)
        if kw.get("path") == gi.PATH:  # the nonce and the transport are built: the cancel lands before the send
            run.cancel()
        return post

    online.client._post_factory = factory  # noqa: SLF001
    assert run.execute() == ""
    assert posts == [] and online.sent() == [], posts


def test_a_read_that_passed_its_last_check_before_the_cancel_is_discarded_and_the_gateway_told(online: World, tmp_path: Path) -> None:
    """The contract's one exception: a request whose last check passed before the cancel is already in its transport. It
    leaves, its reply is never used, and the authenticated cancel still follows."""
    allow_direct(online)
    run = _deps(online, workspace(tmp_path), "/deps lookup org.y:named")
    inner, fired = online.client._post_factory, []  # noqa: SLF001

    def factory(settings: Any, **kw: Any) -> Any:
        post = inner(settings, **kw)

        def in_transport(raw: bytes, **kwargs: Any) -> Any:
            if kw.get("path") != gi.PATH and json.loads(raw).get("action") not in ("open", "cancel") and not fired:
                fired.append(True)
                run.cancel()  # after the last check, before the bytes leave
            return post(raw, **kwargs)

        return in_transport

    online.client._post_factory = factory  # noqa: SLF001
    posts = _record_posts(online)
    text = run.execute()
    assert "dependency.cancelled" in text and "version" not in text, text  # the reply is discarded
    assert fired and any(action not in (None, "open", "cancel") for _path, action in posts), posts  # the read left the host
    give_up = time.monotonic() + 5
    while "cancel" not in [action for _path, action in posts] and time.monotonic() < give_up:
        time.sleep(0.01)  # the authenticated cancel goes off-thread
    assert [action for _path, action in posts][-1] == "cancel", posts


# --- Codex second re-review: the transport-start claim; the run's own stop discards a reply in flight ---------------


@pytest.mark.parametrize("which", ["open", "read"])
def test_a_cancel_while_the_deadline_clock_is_held_sends_nothing(
    online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    """The cancel lands inside the last clock read, after every stop check of the old order: the claim, taken after the
    deadline check under the lock cancellation takes, sees it. Before the run is handed over (the open) and after (a read)."""
    allow_direct(online)
    posts = _record_posts(online)
    run = _deps(online, workspace(tmp_path), "/deps lookup org.y:named")
    monkeypatch.setattr(DependencyRun, "cancel", lambda self: None)  # the Gateway is never told: only the claim can stop it
    real_post, real_clock, armed = DependencyRun._post, online.client._monotonic, []  # noqa: SLF001

    def poised(self: DependencyRun, route: str) -> Any:
        post = real_post(self, route)
        opening = run._session is None  # noqa: SLF001 - not handed over yet: this is the open
        if not armed and opening == (which == "open"):
            armed.append(True)
        return post

    def clock() -> float:
        if armed == [True]:
            armed.append(False)
            run.cancel()
        return real_clock()

    monkeypatch.setattr(DependencyRun, "_post", poised)
    online.client._monotonic = clock  # type: ignore[method-assign]  # noqa: SLF001
    text = run.execute()
    assert armed == [True, False], armed
    sent = [action for _path, action in posts]
    if which == "open":
        assert text == "" and sent == [None], sent  # attested; the open never left
    else:
        assert sent == [None, "open"] and "dependency.cancelled" in text, (sent, text)  # the read never left
    assert online.sent() == []


def test_the_runs_own_stop_discards_a_reply_in_flight(online: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The read claimed its transport before the cancel; the Gateway's cancel is held, so only the stop `cancel` sets on the
    run before it returns makes the late reply unusable (Codex second re-review 2, mutation C3)."""
    allow_direct(online)
    run = _deps(online, workspace(tmp_path), "/deps lookup org.y:named")
    monkeypatch.setattr(DependencyRun, "cancel", lambda self: None)
    inner, fired = online.client._post_factory, []  # noqa: SLF001

    def factory(settings: Any, **kw: Any) -> Any:
        post = inner(settings, **kw)

        def in_transport(raw: bytes, *, claim: Any = None, **kwargs: Any) -> Any:
            def claimed() -> None:
                claim()
                if kw.get("path") != gi.PATH and json.loads(raw).get("action") != "open" and not fired:
                    fired.append(True)
                    run.cancel()  # the claim was made: this cancel comes between it and the first byte

            return post(raw, claim=claimed if claim is not None else None, **kwargs)

        return in_transport

    online.client._post_factory = factory  # noqa: SLF001
    text = run.execute()
    assert fired and NAMED_URL in online.sent()  # the Gateway was never told: the read reached upstream
    assert "dependency.cancelled" in text and "version" not in text, text
