"""Plan 12.17 Task 5: the `/deps` command's strict parser (A1, D1) and its run over the real service, client and Gateway handler
(D1: the typed lookup's one-use grant)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from optimus.context import deps_command as dc
from optimus.context.dependency_service import DependencySession
from optimus.guardrails.permissions import ExecutionMode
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
    ["/deps frobnicate", "/deps why", "/deps lookup org.y:na/me", "/deps lookup org.y:named module=a", "/deps inventory prerelease"],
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
    assert "deps.lookup: failed" in text and "origin_unknown" in text, text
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
