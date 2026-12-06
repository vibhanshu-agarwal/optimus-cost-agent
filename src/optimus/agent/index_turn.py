"""Running the model's index tool requests inside a turn (Plan 12.10 Task 4; ADR-038), the same way for Chat and Agent.

Each request passes the toolbox's guard, gets a tool card, and is bounded. A repeat within the turn is answered from nothing: the
model is told it already has that result, and a reply of only repeats counts as no progress. Results are untrusted data for the next
model call; a tool never changes policy, and these tools cannot write.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol

from optimus.agent.directives import IndexToolRequest
from optimus.agent.models import AgentToolCall
from optimus.agent.tools import AgentToolbox
from optimus.telemetry.events import TelemetryEvent

MAX_INDEX_ROUNDS: Final = 4
MAX_INDEX_EVIDENCE_BYTES: Final = 32 * 1024
LIMIT_OBSERVATION: Final = "You have used every search round. Answer now from what you have, and state plainly what you could not inspect."
LIMIT_NOTICE: Final = "Optimus stopped searching after its limit of search rounds, so what it did not reach is not covered by this answer."


class IndexedTurn(Protocol):
    """The host's turn. The agent package sees only this, so it stays independent of the index."""

    tools: object
    on_tool: Callable[[str, str, str, str, str], None] | None
    seen_requests: set[tuple[str, str]]


@dataclass(frozen=True)
class IndexBlock:
    """One result exactly as the model will see it. ``evidence`` is the host's typed dependency block for a `DEPS:` result, which the
    host binds at dispatch (Plan 12.17 Task 4); None for an index result. Retention keeps or drops whole blocks by their encoded
    length, never by finding marker text in what a tool returned."""

    text: str
    evidence: object | None = None

    @property
    def size(self) -> int:
        return len(self.text.encode("utf-8"))


@dataclass(frozen=True)
class IndexRound:
    blocks: tuple[IndexBlock, ...]
    calls: tuple[AgentToolCall, ...]
    novel: bool

    @property
    def envelope(self) -> str:
        return render_blocks(self.blocks)


def _parameters(request: IndexToolRequest) -> dict[str, Any]:
    """A path argument as it is. Search text can quote source, so it is told apart by digest and length, never kept."""
    if request.tool in {"OUTLINE", "LIST"}:
        return {"path": request.argument}
    return {
        "argument_sha256": hashlib.sha256(request.argument.encode("utf-8")).hexdigest(),
        "argument_chars": len(request.argument),
        "literal": request.argument.startswith('"'),
    }


def run_index_tools(
    requests: Sequence[IndexToolRequest],
    memory: IndexedTurn,
    toolbox: AgentToolbox,
    *,
    halted: Callable[[], bool] = lambda: False,
    event_sink: Callable[[TelemetryEvent], None] | None = None,
    run_id: str = "",
    session_id: str | None = None,
) -> IndexRound:
    blocks: list[IndexBlock] = []
    calls: list[AgentToolCall] = []
    novel = False
    for request in requests:
        if halted():
            break
        key = (request.tool, request.argument)
        if key in memory.seen_requests:
            blocks.append(
                IndexBlock(
                    f"INDEX_TOOL {request.tool} {request.argument}\nThis exact request was already answered earlier in this turn.\nEND_INDEX_TOOL\n"
                )
            )
            continue
        memory.seen_requests.add(key)
        novel = True
        call_id = f"tool-{uuid.uuid4().hex}"
        if memory.on_tool is not None:
            memory.on_tool(call_id, "started", request.tool, request.argument, "")
        started = time.monotonic()
        evidence: object | None = None
        try:
            if request.tool == "DEPS":
                text, call, reason, evidence = _dependency_tool(request, memory, toolbox)
            else:
                text, call, reason = toolbox.index_tool(request, memory.tools)
        except PermissionError as refused:
            reason = str(refused)
            text = f"Refused: {refused}"
            call = AgentToolCall(
                tool_name=toolbox.index_tool_name(request),
                summary=f"{request.tool} {request.argument[:80]}: refused",
                authorization_outcome="BLOCK",
            )
        if memory.on_tool is not None:
            memory.on_tool(
                call_id, "completed" if call.authorization_outcome == "ALLOW" else "failed", request.tool, request.argument, call.summary
            )
        if event_sink is not None and not halted():  # after an abandoned transport, ordinary telemetry is denied
            event_sink(
                TelemetryEvent.tool_call(
                    run_id=run_id,
                    session_id=session_id,
                    request_id=call_id,
                    occurred_at=datetime.now(tz=UTC),
                    tool_name=call.tool_name,
                    parameters=_parameters(request),
                    result_summary="refused" if call.authorization_outcome != "ALLOW" else f"{text.count(chr(10)) + 1} lines",
                    latency_ms=round((time.monotonic() - started) * 1000),
                    policy_reason=reason,
                    authorization_outcome=call.authorization_outcome,
                )
            )
        calls.append(call)
        blocks.append(IndexBlock(f"INDEX_TOOL {request.tool} {request.argument}\n{text}\nEND_INDEX_TOOL\n", evidence))
    return IndexRound(tuple(blocks), tuple(calls), novel)


def _dependency_tool(
    request: IndexToolRequest, memory: IndexedTurn, toolbox: AgentToolbox
) -> tuple[str, AgentToolCall, str, object | None]:
    """A `DEPS:` line runs on the turn's dependency evidence (Plan 12.17 Task 4): read-only, through the dependency client's own
    PUBLIC_METADATA guard and the file policy; an unindexed or disabled turn has none, and the line is refused."""
    dependencies = getattr(memory, "dependencies", None)
    if dependencies is None:
        raise PermissionError("dependency evidence is not available in this session")
    text, evidence = dependencies.run(request.argument)
    allowed = evidence is not None
    call = AgentToolCall(
        tool_name=toolbox.index_tool_name(request),
        summary=f"DEPS {request.argument[:80]}: " + ("ok" if allowed else "refused"),
        authorization_outcome="ALLOW" if allowed else "BLOCK",
    )
    return text, call, "allow.public_metadata.fixed_route" if allowed else "dependency.refused", evidence


def render_blocks(blocks: Sequence[IndexBlock]) -> str:
    return "".join(block.text for block in blocks)


def keep_newest(blocks: Sequence[IndexBlock]) -> tuple[IndexBlock, ...]:
    """Earlier results give way to later ones, as whole blocks counted by their encoded length, so the evidence stays bounded."""
    kept: list[IndexBlock] = []
    total = 0
    for block in reversed(blocks):
        if total + block.size > MAX_INDEX_EVIDENCE_BYTES:
            break
        kept.append(block)
        total += block.size
    return tuple(reversed(kept))


def dependency_evidence(blocks: Sequence[IndexBlock]) -> list[object]:
    """The typed dependency blocks among the retained results, in order: what a dispatch of these results sends."""
    return [block.evidence for block in blocks if block.evidence is not None]
