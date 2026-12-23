"""Assertions shared by the opt-in real-client refusal scenario."""

from typing import Any


def assert_refusal(error: dict[str, Any]) -> None:
    assert error == {
        "code": -32600,
        "message": "client MCP setup refused: the approvals store lock was busy; start the session again",
        "data": {"reason": "LOCK_CONTENTION"},
    }


def assert_wire_refusal(wire: list[dict[str, Any]]) -> None:
    requests = [r["message"] for r in wire if r["direction"] == "outbound" and r["message"].get("method") == "session/new"]
    assert len(requests) == 1
    request = requests[0]
    assert request["params"]["mcpServers"]
    replies = [
        r["message"]
        for r in wire
        if r["direction"] == "inbound" and r["message"].get("id") == request["id"] and "method" not in r["message"]
    ]
    assert len(replies) == 1
    permissions = [r["message"] for r in wire if r["direction"] == "inbound" and r["message"].get("method") == "session/request_permission"]
    assert len(permissions) == 1
    permission = permissions[0]
    options = [o["optionId"] for o in permission["params"]["options"] if o["kind"] == "allow_once"]
    answers = [
        r["message"]
        for r in wire
        if r["direction"] == "outbound" and r["message"].get("id") == permission["id"] and "method" not in r["message"]
    ]
    assert len(options) == len(answers) == 1
    assert answers[0]["result"]["outcome"] == {"outcome": "selected", "optionId": options[0]}
    assert_refusal(replies[0]["error"])
