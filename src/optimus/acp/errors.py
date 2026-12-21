from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, assert_never

from optimus.gateway.errors import GatewayFailureReason
from optimus.runtime.frozen_exception import frozen_exception
from optimus_security.sanitization import sanitize_for_persistence

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
AUTHENTICATION_REQUIRED = -32000
REQUEST_CANCELLED = -32800
RESOURCE_NOT_FOUND = -32002
MUTATION_FORBIDDEN = -32910
DUPLICATE_REQUEST_ID = -32911
MCP_REOPEN_REFUSED = -32912
TURN_BUSY = -32913

JSON_RPC_STANDARD_ERROR_CODES = frozenset({PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS, INTERNAL_ERROR})
ACP_PROTOCOL_ERROR_CODES = frozenset({*JSON_RPC_STANDARD_ERROR_CODES, AUTHENTICATION_REQUIRED, REQUEST_CANCELLED, RESOURCE_NOT_FOUND})
OPTIMUS_APPLICATION_ERROR_CODES = frozenset({MUTATION_FORBIDDEN, DUPLICATE_REQUEST_ID, MCP_REOPEN_REFUSED, TURN_BUSY})


@dataclass(frozen=True)
class JsonRpcError:
    code: int
    message: str
    data: dict[str, Any] | None = None


class AcpErrorOutcome(StrEnum):
    CLIENT_REJECTED_OUTBOUND = "CLIENT_REJECTED_OUTBOUND"
    DEPENDENCY_UNAVAILABLE = "DEPENDENCY_UNAVAILABLE"
    SESSION_UNAVAILABLE = "SESSION_UNAVAILABLE"
    TURN_BUSY = "TURN_BUSY"


def select_acp_error(outcome: AcpErrorOutcome | GatewayFailureReason) -> JsonRpcError:
    """Select the host-owned wire error for a classified ACP outcome."""
    if isinstance(outcome, GatewayFailureReason):
        return JsonRpcError(
            code=INTERNAL_ERROR,
            message="gateway request failed",
            data={
                "reason": outcome.value,
                "effect_certainty": "no_effect" if outcome is GatewayFailureReason.PREFLIGHT_REFUSED else "unknown",
            },
        )
    match outcome:
        case AcpErrorOutcome.CLIENT_REJECTED_OUTBOUND:
            return JsonRpcError(
                code=INTERNAL_ERROR,
                message="client rejected outbound request",
                data={"reason": outcome.value},
            )
        case AcpErrorOutcome.DEPENDENCY_UNAVAILABLE:
            return JsonRpcError(code=INTERNAL_ERROR, message="dependency unavailable", data={"reason": outcome.value})
        case AcpErrorOutcome.SESSION_UNAVAILABLE:
            return JsonRpcError(code=RESOURCE_NOT_FOUND, message="unknown session")
        case AcpErrorOutcome.TURN_BUSY:
            return JsonRpcError(code=TURN_BUSY, message="a turn is already in progress")
    assert_never(outcome)


# #728, #881: the client-MCP setup causes session/new, and the renewal at session/prompt, may name. A code outside these
# tables is never shown, and every text is fixed: the cause, and only a step that is true in every case. The full repair
# guidance is #883.
# A record is read right after its server is allowed, so "just allowed" names the server, and rejecting it skips the read.
# {again} is the request to repeat. Rejecting needs a new session: during a renewal it refuses the prompt.
_RECORD_STEP = "start the session again and reject that server to skip its stored approval"
_KEY_STEP = (
    "the approvals signing key cannot be read; run optimus-trust rotate-key. It invalidates every existing approval, and its "
    "output says what to approve and restart"
)
_CLIENT_MCP_TRUST_REFUSALS = {
    "INTEGRITY_FAILURE": (
        f"the stored approval of the MCP server you just allowed does not verify with the current approvals signing key; {_RECORD_STEP}"
    ),
    "RECORD_CORRUPT": f"the stored approval of the MCP server you just allowed cannot be read; {_RECORD_STEP}",
    "CREDENTIAL_STORE_READ_FAILED": (
        "the credential store lookup for any stored approval of the MCP server you just allowed failed; "
        "start the session again and reject that server to skip the lookup"
    ),
    "POLICY_MISMATCH": f"the policy version in the stored approval of the MCP server you just allowed does not match the current version; {_RECORD_STEP}",
    "LOCK_CONTENTION": "the approvals store lock was busy; {again}",
    "LOCK_FAILED": "the lock file in the Optimus approvals folder cannot be opened or locked; {again} when it can",
    "APPROVAL_STORE_READ_FAILED": (
        "the approvals signing key could not be read from the operating system credential store; {again} when it can be read"
    ),
    "HMAC_KEY_INVALID": _KEY_STEP,
    "HMAC_KEY_MISSING": _KEY_STEP,
}
_CLIENT_MCP_IPC_REFUSALS = {
    "client_mcp.ipc_stop_incomplete": "the MCP review channel is still closing; {again} when it has closed",
}


def client_mcp_setup_refusal(failure: Exception, *, again: str = "start the session again") -> tuple[JsonRpcError, str]:
    """The wire error for a failed client-MCP setup, and the one word to log: the table's code, or the class name."""
    # Imported here: framing imports this module and needs none of the MCP runtime.
    from optimus.mcp.client_trust import ClientMcpTrustError
    from optimus.mcp.local_ipc import LocalIpcError

    tables: dict[type[Exception], dict[str, str]] = {
        ClientMcpTrustError: _CLIENT_MCP_TRUST_REFUSALS,
        LocalIpcError: _CLIENT_MCP_IPC_REFUSALS,
    }
    for code, text in tables.get(type(failure), {}).items():
        if code == str(failure):  # both types put their code, and nothing else, in their text
            message = f"client MCP setup refused: {text.format(again=again)}"
            return JsonRpcError(code=INVALID_REQUEST, message=message, data={"reason": code}), code
    return JsonRpcError(code=INVALID_REQUEST, message="invalid request"), type(failure).__name__


# ADR-062: the rules session/new may name when it refuses an MCP server definition. Any other text is never shown.
_CLIENT_MCP_DEFINITION_RULES = frozenset(
    {
        "client_mcp.command_not_found",
        "client_mcp.duplicate_env_name",
        "client_mcp.duplicate_header_name",
        "client_mcp.duplicate_server_name",
        "client_mcp.injection_env_name",
        "client_mcp.invalid_bare_command",
        "client_mcp.invalid_named_values",
        "client_mcp.invalid_server_name",
        "client_mcp.invalid_stdio_args",
        "client_mcp.invalid_stdio_command",
        "client_mcp.invalid_transport",
        "client_mcp.invalid_url",
        "client_mcp.invalid_url_fragment",
        "client_mcp.invalid_url_userinfo",
        "injection.control_character",
        "injection.exfiltration_endpoint",
        "injection.fetch_execute_instruction",
        "injection.ignore_previous",
        "injection.secret_access_instruction",
        "injection.unicode_confusable",
        "injection.unicode_format_control",
    }
)


def client_mcp_definition_refusal(rule_id: str) -> tuple[JsonRpcError, str]:
    """The wire error for an unusable MCP server definition, and the one word to log: the listed rule, or the class name."""
    if rule_id in _CLIENT_MCP_DEFINITION_RULES:
        return JsonRpcError(code=INVALID_PARAMS, message="invalid request", data={"reason": rule_id}), rule_id
    return JsonRpcError(code=INVALID_PARAMS, message="invalid request"), "ClientMcpConfigError"


@frozen_exception
@dataclass(frozen=True)
class AcpOutboundError(Exception):
    """ACP outbound/application refusal with a protocol-safe structured reason."""

    code: int
    message: str
    data: dict[str, Any] | None = None

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


class AcpPeerResponseError(AcpOutboundError):
    """A matching outbound request received a peer error or malformed reply."""

    def __init__(self) -> None:
        selected = select_acp_error(AcpErrorOutcome.CLIENT_REJECTED_OUTBOUND)
        super().__init__(code=selected.code, message=selected.message, data=selected.data)


def outbound_error_response(request_id: str | int | None, exc: AcpOutboundError) -> dict[str, Any]:
    """Translate an outbound failure without treating peer fields as wire authority."""
    if isinstance(exc, AcpPeerResponseError):
        error = select_acp_error(AcpErrorOutcome.CLIENT_REJECTED_OUTBOUND)
    else:
        error = JsonRpcError(code=exc.code, message=exc.message, data=exc.data)
    return error_response(request_id, error)


def success_response(request_id: str | int | None, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def sanitize_protocol_error_message(message: str) -> str:
    """Return a protocol-valid sanitized message without a raw fallback."""
    try:
        sanitized = sanitize_for_persistence(message).value
    except Exception:
        return "internal error"
    return sanitized if isinstance(sanitized, str) and sanitized else "internal error"


def sanitize_protocol_error_data(data: object) -> dict[str, Any] | None:
    """Return sanitized structured error context or drop it fail-closed."""
    try:
        sanitized = sanitize_for_persistence(data).value
    except Exception:
        return None
    return sanitized if isinstance(sanitized, dict) else None


def error_response(
    request_id: str | int | None,
    error: JsonRpcError,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {
            "code": error.code,
            "message": sanitize_protocol_error_message(error.message),
        },
    }
    if error.data is not None:
        sanitized_data = sanitize_protocol_error_data(error.data)
        if sanitized_data is not None:
            payload["error"]["data"] = sanitized_data
    return payload
