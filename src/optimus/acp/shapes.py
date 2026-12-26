from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Any


def text_content_block(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def tool_call_text_content(text: str) -> dict[str, Any]:
    return {"type": "content", "content": text_content_block(text)}


def code_block(text: str) -> str:
    """`text` as one fenced code block, so a link or an image the model wrote in it is inert (#591). The fence is longer than
    any run of backticks in `text`, so no line of it can close the block. Display only: what is approved, hashed and applied
    is `text` itself."""
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    body = text if text.endswith(("\n", "\r")) else text + "\n"
    return f"{fence}\n{body}{fence}"


def code_block_content(shown: str) -> str:
    """The one line a plan entry's `code_block` wraps, for a reader of plan entries (the live verifier); other text unchanged."""
    fence = re.match("`{3,}", shown)
    if fence and shown.startswith(fence[0] + "\n") and shown.endswith("\n" + fence[0]) and len(shown) > 2 * len(fence[0]) + 1:
        return shown[len(fence[0]) + 1 : -len(fence[0]) - 1]
    return shown


def plan_entries_from_text(plan_text: str) -> list[dict[str, Any]]:
    """One entry per plan line, each the model's own line in a code block (#591)."""
    lines = [line.strip() for line in plan_text.splitlines() if line.strip()]
    if not lines:
        return [{"content": plan_text, "priority": "medium", "status": "pending"}]
    return [{"content": code_block(line), "priority": "medium", "status": "pending"} for line in lines]


def build_plan_session_update(*, session_id: str, plan_text: str, entry_status: str = "pending") -> dict[str, Any]:
    entries = plan_entries_from_text(plan_text)
    if entry_status != "pending":
        entries = [{**entry, "status": entry_status} for entry in entries]
    return {
        "sessionId": session_id,
        "update": {
            "sessionUpdate": "plan",
            "entries": entries,
        },
    }


AGENT_MESSAGE_BLOCK_SEPARATOR = "\n\n"
"""Ends every agent message block. ACP `agent_message_chunk`s are pieces of one
streamed agent message, so a client joins consecutive chunks; Optimus sends each
chunk as a whole block (progress line, notice, completion), and without a break a
client renders "...will be refused.Planning turn 1 of 3.No repository change..."."""


def build_agent_message_chunk_notification(*, session_id: str, text: str) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": text_content_block(text + AGENT_MESSAGE_BLOCK_SEPARATOR),
        },
    }


MODE_CONFIG_ID = "mode"
AGENT_MODE_ID = "agent"
CHAT_MODE_ID = "chat"

# Plan 12.1: the Agent/Chat choice, advertised in order. One canonical session
# mode is projected through both ACP surfaces below; neither holds state.
SESSION_MODE_CHOICES: tuple[tuple[str, str, str], ...] = (
    (AGENT_MODE_ID, "Agent", "Plans workspace changes and applies them only after your approval."),
    (CHAT_MODE_ID, "Chat", "Answers questions from the workspace context without changing any files."),
)


def build_session_mode_state(*, current_mode_id: str) -> dict[str, Any]:
    return {
        "currentModeId": current_mode_id,
        "availableModes": [
            {"id": mode_id, "name": name, "description": description} for mode_id, name, description in SESSION_MODE_CHOICES
        ],
    }


def build_mode_config_options(*, current_mode_id: str) -> list[dict[str, Any]]:
    """The full ``configOptions`` set: exactly one select option for the mode."""
    return [
        {
            "id": MODE_CONFIG_ID,
            "name": "Mode",
            "category": "mode",
            "type": "select",
            "currentValue": current_mode_id,
            "options": [
                {"value": mode_id, "name": name, "description": description} for mode_id, name, description in SESSION_MODE_CHOICES
            ],
        }
    ]


def build_current_mode_update_notification(*, session_id: str, current_mode_id: str) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "update": {"sessionUpdate": "current_mode_update", "currentModeId": current_mode_id},
    }


def build_config_option_update_notification(*, session_id: str, config_options: list[dict[str, Any]]) -> dict[str, Any]:
    """A ``config_option_update`` carrying the full current set (Plan 12.2 Task 10)."""
    return {
        "sessionId": session_id,
        "update": {"sessionUpdate": "config_option_update", "configOptions": config_options},
    }


def build_planning_progress_message(*, settled_turn: int, max_planning_turns: int, read_request_count: int) -> str:
    if read_request_count:
        range_label = "range" if read_request_count == 1 else "ranges"
        return f"Planning turn {settled_turn} of {max_planning_turns}: reading {read_request_count} guarded {range_label}."
    return f"Planning turn {settled_turn} of {max_planning_turns}."


def build_planning_progress_notification(
    *,
    session_id: str,
    settled_turn: int,
    max_planning_turns: int,
    read_request_count: int,
) -> dict[str, Any]:
    return build_agent_message_chunk_notification(
        session_id=session_id,
        text=build_planning_progress_message(
            settled_turn=settled_turn,
            max_planning_turns=max_planning_turns,
            read_request_count=read_request_count,
        ),
    )


def build_permission_tool_call(*, tool_call_id: str, plan_text: str) -> dict[str, Any]:
    return {
        "toolCallId": tool_call_id,
        "title": "Approve plan execution",
        "status": "pending",
        "kind": "edit",
        "content": [tool_call_text_content(code_block(plan_text))],  # the model's plan, byte for byte (#591)
    }


def build_request_permission_params(
    *,
    session_id: str,
    tool_call_id: str,
    plan_text: str,
    plan_hash: str,
    run_id: str,
) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "toolCall": build_permission_tool_call(tool_call_id=tool_call_id, plan_text=plan_text),
        "options": [
            {
                "optionId": "approve",
                "name": "Approve",
                "kind": "allow_once",
                "metadata": {"planHash": plan_hash},
            },
            {
                "optionId": "cancel",
                "name": "Cancel",
                "kind": "reject_once",
                "metadata": {"planHash": plan_hash},
            },
        ],
        "_meta": {"runId": run_id, "planHash": plan_hash},
    }


LOOP_CONTINUE_OPTION_ID = "loop-continue"
LOOP_STOP_OPTION_ID = "loop-stop"


def build_loop_checkin_params(*, session_id: str, tool_call_id: str, text: str, run_id: str) -> dict[str, Any]:
    """A planning-recovery check-in (Plan 12.3, Design 5), separate from plan approval. Its options use
    the plan approval's kinds, because clients such as acpx select by kind, and its own ids, so an
    answer to it can never be read as a plan approval."""
    options = [
        {"optionId": LOOP_CONTINUE_OPTION_ID, "name": "Continue planning", "kind": "allow_once"},
        {"optionId": LOOP_STOP_OPTION_ID, "name": "Stop", "kind": "reject_once"},
    ]
    assert not {option["optionId"] for option in options} & {"approve", "cancel"}  # never a plan approval
    return {
        "sessionId": session_id,
        "toolCall": {
            "toolCallId": tool_call_id,
            "title": "Planning paused: continue?",
            "kind": "think",
            "status": "pending",
            "content": [tool_call_text_content(text)],
        },
        "options": options,
        "_meta": {"runId": run_id, "loopCheckIn": True},
    }


def build_client_mcp_permission_params(
    *,
    session_id: str,
    candidate_id: str,
    server_name: str,
    transport: str,
    identity_fingerprint: str,
    tool_name: str | None = None,
    effect: str | None = None,
) -> dict[str, Any]:
    """ACP session/request_permission params for client-MCP transport or write approval.

    Payload contains only opaque candidate id and safe name/transport/fingerprint
    metadata. Options are allow_once/reject_once only — never allow_always.
    Safe text names ``optimus-trust mcp review`` as the durable-trust route.
    """
    title = "Approve client MCP server"
    if tool_name:
        title = f"Approve client MCP write: {server_name}.{tool_name}"
    detail_lines = [
        f"Server: {server_name}",
        f"Transport: {transport}",
        f"Identity fingerprint: {identity_fingerprint}",
        "Durable trust: run `optimus-trust mcp review`.",
    ]
    if effect is not None:
        detail_lines.insert(2, f"Effect: {effect}")
    tool_call_id = new_tool_call_id()
    return {
        "sessionId": session_id,
        "candidateId": candidate_id,
        "serverName": server_name,
        "transport": transport,
        "identityFingerprint": identity_fingerprint,
        "toolCall": {
            "toolCallId": tool_call_id,
            "title": title,
            "status": "pending",
            "kind": "other",
            "content": [tool_call_text_content("\n".join(detail_lines))],
        },
        "options": [
            {
                "optionId": "allow_once",
                "name": "Allow once",
                "kind": "allow_once",
                "metadata": {"candidateId": candidate_id, "identityFingerprint": identity_fingerprint},
            },
            {
                "optionId": "reject_once",
                "name": "Reject",
                "kind": "reject_once",
                "metadata": {"candidateId": candidate_id, "identityFingerprint": identity_fingerprint},
            },
        ],
        "_meta": {
            "candidateId": candidate_id,
            "identityFingerprint": identity_fingerprint,
            "reviewHint": "optimus-trust mcp review",
        },
    }


def tool_kind_for_name(tool_name: str) -> str:
    return {
        "file_reader": "read",
        "write_file": "edit",
        "test_runner": "execute",
        "native_recipe": "execute",
        "search_file": "search",
        "index_search": "search",
        "index_symbols": "search",
        "index_outline": "read",
        "index_list": "read",
        "index_deps": "fetch",  # Plan 12.17 Task 4: dependency metadata through the Gateway
    }.get(tool_name, "other")


def build_tool_call_notification(
    *,
    session_id: str,
    tool_call_id: str,
    title: str,
    summary: str,
    kind: str,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "update": {
            "sessionUpdate": "tool_call",
            "toolCallId": tool_call_id,
            "title": title,
            "kind": kind,
            "status": status,
            "content": [tool_call_text_content(summary)],
        },
    }


def build_tool_call_update_notification(
    *,
    session_id: str,
    tool_call_id: str,
    title: str,
    summary: str,
    status: str = "completed",
) -> dict[str, Any]:
    return {
        "sessionId": session_id,
        "update": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": tool_call_id,
            "title": title,
            "status": status,
            "content": [tool_call_text_content(summary)],
        },
    }


def build_usage_update(
    *,
    session_id: str,
    used: int,
    size: int,
    cost: Decimal | None = None,
) -> dict[str, Any]:
    """ACP UsageUpdate: used/size are uint64 token gauges (floor(bytes/4)).

    ACP v1 `Cost.amount` is a JSON number (double), not a string; a client may drop a cost it
    cannot read. The session total stays exact in `Decimal` and is converted only for the wire.
    """
    if used < 0 or size < 0:
        raise ValueError("used and size must be non-negative integers")
    update: dict[str, Any] = {
        "sessionUpdate": "usage_update",
        "used": int(used),
        "size": int(size),
    }
    if cost is not None:
        update["cost"] = {"amount": float(cost), "currency": "USD"}
    return {"sessionId": session_id, "update": update}


def new_tool_call_id() -> str:
    return f"tool-{uuid.uuid4().hex}"


def new_approval_id() -> str:
    return f"approval-{uuid.uuid4().hex}"
