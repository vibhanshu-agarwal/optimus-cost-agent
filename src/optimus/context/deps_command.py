"""Plan 12.17 Task 5: the `/deps` command (controls A1, L1, D1).

`/deps <operation> ...` answers one dependency operation locally, before admission and with no model prompt, index or plan. The
operation grammar is `dependency_turn.parse_operation` (the one `DEPS:` lines use) and the answer is `dependency_evidence.render`,
so a person and a model see the same labels, dates and coverage.

The command is strict: the whole prompt is one text block that is exactly `/deps ...`. A quoted, embedded or second-line
`/deps`, an attachment or any other block, and model text never produce a command. Only this strict form can confer the direct
origin (D1), and only on the one `lookup` of the exact `group:artifact` it typed: every other operation, and every identity a run
derives (a version picked from the listing, a transitive node), needs its own normal origin.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from context_engine.dependency_evidence import render
from optimus.context.dependency_client import DependencyStop
from optimus.context.dependency_turn import RESULT_MAX_BYTES, parse_operation

_LOG = logging.getLogger(__name__)

COMMAND: Final = "deps"
DESCRIPTION: Final = "Look up this workspace's Maven dependencies from its POMs and public sources"
HINT: Final = (
    "[inventory | why <g:a> | conflicts | compatibility | advice [<g:a> <version>] | diff <g:a> <version> | advisories | lookup <g:a>]"
)
WAIT_SECONDS: Final = 45.0  # five seconds to open the run plus its thirty seconds of explicit work, with room for the answer
HELP: Final = (
    "`/deps` shows dependency facts for this workspace without asking a model. Send it as the whole message:\n"
    "- `/deps inventory` lists the module's declared dependencies; `/deps conflicts` and `/deps compatibility` check them.\n"
    "- `/deps why <group:artifact>` explains why a dependency is on the classpath.\n"
    "- `/deps diff <group:artifact> <version>` compares the module with that version.\n"
    "- `/deps diff module=uv:<folder> module=uv:<folder>` compares two uv locks of one project.\n"
    "- `/deps advice [prerelease] [unsupported]` suggests a Spring Boot and Cloud baseline.\n"
    "- `/deps advice <group:artifact> <version>` also lists the project files and tests that change would affect.\n"
    "- `/deps advisories` lists known advisories for the resolved dependencies.\n"
    "- `/deps lookup <group:artifact> [prerelease]` lists the published versions of that coordinate.\n"
    "Add `module=<name>` to pick a module of an aggregator."
)
DISABLED: Final = "`/deps` is not enabled in this launch. Nothing was sent."
ATTACHED: Final = "`/deps` works only as the whole message, with no attachment or other block. Nothing was sent."
ONE_LINE: Final = "`/deps` works only as one line. Nothing was sent."
_NOTHING_SENT: Final = " Nothing was sent. `/deps help` lists the commands."


def unavailable(reason: str | None) -> str:
    """The answer when the surface is off: the fixed disabled text when it was never enabled, else its typed reason."""
    if reason is None or reason == "dependency.disabled":
        return DISABLED
    return f"`/deps` is unavailable here ({reason}).{_NOTHING_SENT}"


@dataclass(frozen=True)
class DepsCommand:
    operation: str
    kwargs: Mapping[str, Any]
    direct: tuple[str, str] | None  # the typed group and artifact of a `lookup`: the only thing a direct grant may name


def parse(text: str, *, attachments: bool) -> DepsCommand | str | None:
    """None: not `/deps` (an ordinary prompt, which includes a quoted or embedded `/deps`). A command, or the answer text for
    help or a refusal. ``attachments``: the prompt held anything but the one text block this text came from."""
    stripped = text.strip()
    words = stripped.split(maxsplit=1)
    if not words or words[0] != f"/{COMMAND}":
        return None
    if attachments:
        return ATTACHED
    if len(stripped.splitlines()) > 1:
        return ONE_LINE
    argument = words[1].strip() if len(words) == 2 else ""
    if argument.lower() in {"", "help"}:
        return HELP
    parsed = parse_operation(argument)
    if isinstance(parsed, str):
        return f"`/deps` refused: {parsed}.{_NOTHING_SENT}"
    operation, kwargs, _selector = parsed
    return DepsCommand(operation, kwargs, (kwargs["group"], kwargs["artifact"]) if operation == "lookup" else None)


class DepsRun:
    """One command's run: ``execute`` blocks (call it on a worker thread) and ``cancel`` may come from any thread."""

    def __init__(self, service: Any, *, session_id: str, mode: Any, command: DepsCommand) -> None:
        self._service, self._session_id, self._mode, self._command = service, session_id, mode, command
        # One absolute deadline, fixed before the work is queued: a late worker cannot extend the signed run (Codex Task 5 review 3)
        self.deadline = service.clock() + WAIT_SECONDS
        self._lock = threading.Lock()
        self._session: Any = None
        self._cancelled = False

    def execute(self) -> str:
        try:
            with self._lock:
                if self._cancelled:  # cancelled while it waited for a worker: nothing starts
                    return ""
            started = self._service.start(
                session_id=self._session_id, mode=self._mode, outer_deadline=self.deadline, stop_requested=self._stop_requested
            )
            if isinstance(started, str):  # attestation, identity, mode, host, deadline or cancel refused: nothing more was sent
                return "" if self._cancelled else unavailable(started)
            with self._lock:
                self._session = started
                cancelled = self._cancelled
            if cancelled:  # told outside the lock, so a second `cancel` on the event loop never waits behind this POST
                started.run.cancel()
                return ""
            return render(self._operate(started), RESULT_MAX_BYTES)
        except Exception as error:  # noqa: BLE001 - a local command answers, whatever went wrong inside the service
            _LOG.warning("/deps %s failed (%s)", self._command.operation, type(error).__name__)  # never the message or a path
            return f"`/deps {self._command.operation}` could not be completed ({type(error).__name__})."

    def _stop_requested(self) -> bool:
        """The command's stop, read under the lock `cancel` sets it under, so a run's transport-start claim is ordered against
        it before the run is handed over. Lock order: the run's lock, then this one; never the reverse."""
        with self._lock:
            return self._cancelled

    def _operate(self, session: Any) -> Any:
        kwargs = dict(self._command.kwargs)
        if self._command.direct is not None:
            group, artifact = self._command.direct
            try:  # D1: this one typed coordinate and nothing else; off by policy, the lookup is a normal listed one
                kwargs["grant"] = session.run.grant_direct("publication", {"group": group, "artifact": artifact})
            except DependencyStop as stop:
                if stop.reason != "dependency.direct_disabled":
                    raise
        return getattr(session, self._command.operation)(phase="explicit", **kwargs)

    def cancel(self) -> None:
        """No request starts after this; the open run is cancelled off the caller's thread (best effort upstream)."""
        with self._lock:
            self._cancelled = True
            session = self._session
        if session is not None:
            session.run.stop()  # nothing queued leaves after this returns (Codex Task 5 review 2); the Gateway is told off-thread
            threading.Thread(target=session.run.cancel, name="deps-cancel", daemon=True).start()


__all__ = ["COMMAND", "DESCRIPTION", "DISABLED", "HINT", "WAIT_SECONDS", "DepsCommand", "DepsRun", "parse", "unavailable"]
