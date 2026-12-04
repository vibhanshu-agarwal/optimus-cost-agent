from __future__ import annotations

import contextlib
import json
import secrets
import sys
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import SHUT_WR
from typing import Any

from optimus_gateway import request_diagnostics, usage_capture
from optimus_gateway.chat_completions import handle_chat_completions_request
from optimus_gateway.decisions import DECISIONS_PATH, handle_decision_request
from optimus_gateway.dependency_fetch import DependencyTransport
from optimus_gateway.dependency_routes import MAX_REQUEST_BYTES as MAX_DEPENDENCY_BYTES
from optimus_gateway.dependency_routes import DependencyRoutes, build_dependency_routes, handle_dependency_request
from optimus_gateway.models import GatewayServiceConfig, authorize_bearer
from optimus_gateway.observability import (
    OpenTelemetryTraceExporter,
    TraceExporter,
    handle_observability_traces_request,
)
from optimus_gateway.providers import build_tool_dependencies, build_upstream_client
from optimus_gateway.responses import handle_responses_request, model_request_log_line
from optimus_gateway.tool_handlers import TOOL_ROUTE_PATHS, GatewayToolDependencies, handle_tool_request
from optimus_gateway.upstream_client import UpstreamClient, begin_request_budget, end_request_budget
from optimus_gateway.usage_capture import handle_usage_capture_request
from optimus_gateway.usage_report import handle_usage_report_request
from optimus_security import dependency_attestation, gateway_identity, memory_index_contract, memory_store_contract, usage_report_contract
from optimus_security.dependency_policy import ROUTE_PATHS as DEPENDENCY_ROUTE_PATHS
from optimus_security.usage_capture_contract import CAPTURE_REQUEST_HEADER
from optimus_security.usage_capture_contract import MAX_BODY_BYTES as MAX_CAPTURE_BODY_BYTES
from optimus_security.usage_capture_contract import PATH as CAPTURE_PATH

# P11-FU-6: limits for POSTs to routes this handler rejects with 404 (unknown routes and tool routes
# without configured dependencies). The early 404 used to be written, and the connection closed,
# before the request body was consumed; that unread-body-before-close behavior was shown to be
# causally involved in intermittent client-side WinError 10053 failures on the tested Windows host
# (the exact wire-level mechanism was not established). These bounds apply ONLY to that rejection
# path; recognized routes keep their existing behavior. Values are private design choices, not
# configuration.
_REJECTED_POST_MAX_BYTES = 65_536
_REJECTED_POST_BODY_SECONDS = 2.0
_REJECTED_POST_WRITE_SECONDS = 2.0
_REJECTED_POST_READ_CHUNK = 8192
_MAX_LENGTH_DIGITS = len(str(_REJECTED_POST_MAX_BYTES))
# Plan 12.8: the capture route's own bounds (agent-selected): strict framing, one total body deadline and a write deadline.
_CAPTURE_BODY_SECONDS = 10.0
_CAPTURE_WRITE_SECONDS = 10.0
# Plan 12.9: the report route's body and write deadlines; with the worker's database deadline, fifteen seconds in all.
_REPORT_BODY_SECONDS = 5.0
_REPORT_WRITE_SECONDS = 5.0
_REPORT_PATH = usage_report_contract.PATH
# #465: the identity route's body and write deadlines (agent-selected), inside the host's whole-exchange budget.
_IDENTITY_BODY_SECONDS = 1.0
_IDENTITY_WRITE_SECONDS = 1.0
_IDENTITY_PATH = gateway_identity.PATH
_monotonic = time.monotonic
_CORE_ROUTES = frozenset(
    {"/v1/responses", "/v1/chat/completions", DECISIONS_PATH, "/v1/observability/traces", CAPTURE_PATH, _REPORT_PATH, _IDENTITY_PATH}
)
# Plan 12.10: the index route's body and write bounds (agent-selected); the store's own deadline is the contract's.
_INDEX_BODY_SECONDS = 5.0
_INDEX_WRITE_SECONDS = 5.0
_INDEX_PATH = memory_index_contract.PATH
# Plan 12.11: the memory-store route's body and write bounds (agent-selected), the same as the index's.
_MEMORY_BODY_SECONDS = 5.0
_MEMORY_WRITE_SECONDS = 5.0
_MEMORY_PATH = memory_store_contract.PATH
# Plan 12.17: the dependency routes' body and write bounds (agent-selected), inside the host's per-action deadline.
_DEPENDENCY_BODY_SECONDS = 5.0
_DEPENDENCY_WRITE_SECONDS = 5.0


class _RejectedPostError(Exception):
    """A framing or limit rejection on the early-404 path: fixed status and label only."""

    def __init__(self, status: HTTPStatus, error: str) -> None:
        super().__init__(error)
        self.status = status
        self.error = error


def _rejected_post_length(headers: Any, max_bytes: int = _REJECTED_POST_MAX_BYTES) -> int:
    """Classify request framing strictly and return the declared body length (may be 0): one Content-Length, no
    Transfer-Encoding, no Expect, at most ``max_bytes``."""
    lengths = headers.get_all("Content-Length", [])
    encodings = headers.get_all("Transfer-Encoding", [])
    if lengths and encodings:
        raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "invalid request framing")
    if len(lengths) > 1:
        raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "invalid request framing")
    if encodings:
        raise _RejectedPostError(HTTPStatus.NOT_IMPLEMENTED, "transfer encoding not supported")
    significant = ""
    if lengths:
        value = lengths[0].strip(" \t")
        if not value or not value.isascii() or not value.isdigit():
            raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "invalid request framing")
        significant = value.lstrip("0")
    if headers.get_all("Expect", []):
        raise _RejectedPostError(HTTPStatus.EXPECTATION_FAILED, "expectation failed")
    if not significant:
        return 0
    if len(significant) > len(str(max_bytes)):
        raise _RejectedPostError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
    length = int(significant)
    if length > max_bytes:
        raise _RejectedPostError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large")
    return length


def _discard_rejected_post_body(stream: Any, connection: Any, length: int, deadline: float, kept: list[bytes] | None = None) -> None:
    """Consume exactly ``length`` bytes from the buffered stream under one total monotonic deadline (keeping them in
    ``kept`` when given)."""
    remaining = length
    while remaining:
        budget = deadline - _monotonic()
        if budget <= 0:
            raise _RejectedPostError(HTTPStatus.REQUEST_TIMEOUT, "request body timeout")
        connection.settimeout(budget)
        try:
            chunk = stream.read1(min(_REJECTED_POST_READ_CHUNK, remaining))
        except TimeoutError:
            raise _RejectedPostError(HTTPStatus.REQUEST_TIMEOUT, "request body timeout") from None
        if not chunk:
            raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "incomplete request body")
        if kept is not None:
            kept.append(chunk)
        remaining -= len(chunk)
        if _monotonic() >= deadline:
            raise _RejectedPostError(HTTPStatus.REQUEST_TIMEOUT, "request body timeout")


_MODEL_ROUTES = frozenset({"/v1/responses", "/v1/chat/completions", DECISIONS_PATH})
# Routes a log line may name; any other request target is the client's text and may carry a secret.
_KNOWN_ROUTES = _CORE_ROUTES | TOOL_ROUTE_PATHS | DEPENDENCY_ROUTE_PATHS


def _serves_tool_path(path: str, dependencies: GatewayToolDependencies | None) -> bool:
    if dependencies is None or path not in TOOL_ROUTE_PATHS:
        return False
    return path not in {"/v1/tools/web/search", "/v1/tools/web/extract"} or dependencies.web_provider is not None


class OptimusGatewayHandler(BaseHTTPRequestHandler):
    config: GatewayServiceConfig
    upstream_client: UpstreamClient
    tool_dependencies: GatewayToolDependencies | None = None
    dependency_routes: DependencyRoutes | None = None
    trace_exporter: TraceExporter

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_POST(self) -> None:
        path = self.path
        tool_dependencies = self.tool_dependencies
        serves_index = path == _INDEX_PATH and self.config.memory_index is not None
        serves_memory = path == _MEMORY_PATH and self.config.memory_store is not None
        serves_dependency = path in DEPENDENCY_ROUTE_PATHS and self.dependency_routes is not None
        known = serves_index or serves_memory or serves_dependency
        if path not in _CORE_ROUTES and not known and not _serves_tool_path(path, tool_dependencies):
            self._reject_unhandled_post()
            return
        if path == _IDENTITY_PATH:
            self._handle_identity()
            return
        if self._bound_to_another_identity():
            self._refuse_other_identity(path)
            return
        if serves_index:
            self._handle_index()
            return
        if serves_memory:
            self._handle_memory()
            return
        if serves_dependency:
            self._handle_dependency(path)
            return

        # Correction plan v4, C9: one request-scoped diagnostic context per model request, read by `_finish` into the
        # log line and cleared once the reply is sent. Never part of a response.
        request_diagnostics.begin()
        # Plan 12.8: the host request this call serves, for the Gateway's capture stream; local, never forwarded.
        usage_capture.begin(self.headers.get(CAPTURE_REQUEST_HEADER))
        begin_request_budget()
        try:
            self._handle_post(path, tool_dependencies)
        finally:
            end_request_budget()
            usage_capture.end()
            request_diagnostics.end()

    def _handle_post(self, path: str, tool_dependencies: GatewayToolDependencies | None) -> None:
        if path == CAPTURE_PATH:
            self._handle_capture()
            return
        if path == _REPORT_PATH:
            self._handle_report()
            return
        declared = self.headers.get("Content-Length", "0").strip()
        if not (declared.isascii() and declared.isdigit()):
            # C7: a negative or non-integer length is a logged 400, never `read(-1)` or an unhandled error.
            self._finish(path, HTTPStatus.BAD_REQUEST, {"error": "invalid content length"})
            return
        content_length = int(declared)
        raw_body = self.rfile.read(content_length) if content_length else b"{}"
        try:
            request_body = json.loads(raw_body.decode("utf-8"))
        except UnicodeDecodeError, json.JSONDecodeError:
            self._finish(path, HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
            return
        if not isinstance(request_body, dict):
            self._finish(path, HTTPStatus.BAD_REQUEST, {"error": "request body must be a JSON object"})
            return

        if tool_dependencies is not None and _serves_tool_path(path, tool_dependencies):
            status, body = handle_tool_request(
                authorization_header=self.headers.get("Authorization"),
                path=path,
                request_body=request_body,
                config=self.config,
                dependencies=tool_dependencies,
            )
        elif path == "/v1/observability/traces":
            status, body = handle_observability_traces_request(
                authorization_header=self.headers.get("Authorization"),
                request_body=request_body,
                config=self.config,
                upstream_client=self.upstream_client,
                trace_exporter=self.trace_exporter,
            )
        elif path == DECISIONS_PATH:
            status, body = handle_decision_request(
                authorization_header=self.headers.get("Authorization"),
                request_body=request_body,
                config=self.config,
                upstream_client=self.upstream_client,
            )
        elif path == "/v1/responses":
            status, body = handle_responses_request(
                authorization_header=self.headers.get("Authorization"),
                request_body=request_body,
                config=self.config,
                upstream_client=self.upstream_client,
            )
        else:
            status, body = handle_chat_completions_request(
                authorization_header=self.headers.get("Authorization"),
                request_body=request_body,
                config=self.config,
                upstream_client=self.upstream_client,
            )
        self._finish(path, HTTPStatus(status), body)

    def _finish(self, path: str, status: HTTPStatus, body: dict[str, Any]) -> None:
        """Log a model route's outcome, then reply. The Gateway's stderr is its persisted log (local-gateway.log),
        so every model outcome stays diagnosable; a failed or closed log stream never stops the reply."""
        if path in _MODEL_ROUTES:
            with contextlib.suppress(Exception):  # noqa: BLE001 - a diagnostic never stops the reply it describes
                request_diagnostics.write_log_line(model_request_log_line(path, int(status), body, policy=self.config.model_policy))
        self._send_json(status, body)

    def _handle_capture(self) -> None:
        """Plan 12.8 `POST /v1/observability/usage-capture`: authenticated before any body byte is read; strict framing
        (one Content-Length within the contract limit, no Transfer-Encoding, no Expect); one total body deadline; a write
        deadline; the connection closes after the reply. Only a committed batch is acknowledged."""
        self.close_connection = True
        deadline = _monotonic() + _CAPTURE_BODY_SECONDS
        try:
            if not authorize_bearer(authorization_header=self.headers.get("Authorization"), shared_secret=self.config.shared_secret):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "unauthorized")
            length = _rejected_post_length(self.headers, MAX_CAPTURE_BODY_BYTES)
            if not length:
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "empty capture batch")
            kept: list[bytes] = []
            _discard_rejected_post_body(self.rfile, self.connection, length, deadline, kept)
        except _RejectedPostError as rejection:
            status, body = int(rejection.status), {"status": "rejected", "error": rejection.error}
        else:
            status, body = handle_usage_capture_request(
                authorization_header=self.headers.get("Authorization"), raw_body=b"".join(kept), config=self.config
            )
        try:
            self._send_json(status, body, write_deadline=_monotonic() + _CAPTURE_WRITE_SECONDS)
        except TimeoutError:
            request_diagnostics.write_log_line(json.dumps({"event": "reply_undeliverable", "path": CAPTURE_PATH, "status": status}))

    def _handle_report(self) -> None:
        """Plan 12.9 `POST /v1/observability/usage-report`: authenticated before any body byte is read or the ledger is
        opened, then framed as the capture route is, under its own deadlines. Every refusal is a stable code."""
        self.close_connection = True
        deadline = _monotonic() + _REPORT_BODY_SECONDS
        try:
            if not authorize_bearer(authorization_header=self.headers.get("Authorization"), shared_secret=self.config.shared_secret):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED")
            length = _rejected_post_length(self.headers, usage_report_contract.MAX_REQUEST_BYTES)
            if not length:
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "empty report request")
            kept: list[bytes] = []
            _discard_rejected_post_body(self.rfile, self.connection, length, deadline, kept)
        except _RejectedPostError as rejection:
            code = {
                HTTPStatus.UNAUTHORIZED: "UNAUTHORIZED",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE: "REQUEST_TOO_LARGE",
                HTTPStatus.REQUEST_TIMEOUT: "REPORT_TIMEOUT",
            }.get(rejection.status, "REQUEST_INVALID")
            status, body = usage_report_contract.error_body(code)
        else:
            status, body = handle_usage_report_request(raw_body=b"".join(kept), config=self.config)
        try:
            self._send_json(status, body, write_deadline=_monotonic() + _REPORT_WRITE_SECONDS)
        except TimeoutError:
            request_diagnostics.write_log_line(json.dumps({"event": "reply_undeliverable", "path": _REPORT_PATH, "status": status}))

    def _handle_index(self) -> None:
        """Plan 12.10 `POST /v1/context/index`: authenticated before any body byte is read, framed as the capture route is,
        then admitted by the index service, so it never holds a model or capture request. Every refusal is a stable code."""
        self.close_connection = True
        service = self.config.memory_index
        assert service is not None
        deadline = _monotonic() + _INDEX_BODY_SECONDS
        try:
            if not authorize_bearer(authorization_header=self.headers.get("Authorization"), shared_secret=self.config.shared_secret):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED")
            length = _rejected_post_length(self.headers, memory_index_contract.MAX_REQUEST_BYTES)
            if not length:
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "REQUEST_INVALID")
            kept: list[bytes] = []
            _discard_rejected_post_body(self.rfile, self.connection, length, deadline, kept)
        except _RejectedPostError as rejection:
            code = {
                HTTPStatus.UNAUTHORIZED: "UNAUTHORIZED",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE: "REQUEST_TOO_LARGE",
                HTTPStatus.REQUEST_TIMEOUT: "INDEX_TIMEOUT",
            }.get(rejection.status, "REQUEST_INVALID")
            status, body = int(rejection.status), memory_index_contract.error_body(code)
        else:
            status, body = service.handle(b"".join(kept), deadline=_monotonic() + memory_index_contract.DEADLINE_SECONDS)
        try:
            self._send_json(status, body, write_deadline=_monotonic() + _INDEX_WRITE_SECONDS)
        except TimeoutError:
            request_diagnostics.write_log_line(json.dumps({"event": "reply_undeliverable", "path": _INDEX_PATH, "status": status}))

    def _handle_memory(self) -> None:
        """Plan 12.11 `POST /v1/context/memory`: authenticated before any body byte is read, framed as the index route is, then
        admitted by the memory-store service, so it never holds a model or capture request. Every refusal is a stable code."""
        self.close_connection = True
        service = self.config.memory_store
        assert service is not None
        deadline = _monotonic() + _MEMORY_BODY_SECONDS
        try:
            if not authorize_bearer(authorization_header=self.headers.get("Authorization"), shared_secret=self.config.shared_secret):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "UNAUTHORIZED")
            length = _rejected_post_length(self.headers, memory_store_contract.MAX_REQUEST_BYTES)
            if not length:
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "REQUEST_INVALID")
            kept: list[bytes] = []
            _discard_rejected_post_body(self.rfile, self.connection, length, deadline, kept)
        except _RejectedPostError as rejection:
            code = {
                HTTPStatus.UNAUTHORIZED: "UNAUTHORIZED",
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE: "REQUEST_TOO_LARGE",
                HTTPStatus.REQUEST_TIMEOUT: "MEMORY_TIMEOUT",
            }.get(rejection.status, "REQUEST_INVALID")
            reply: Any = contextlib.nullcontext((int(rejection.status), memory_store_contract.error_body(code)))
        else:
            # Plan 12.16: an `episodes` page keeps its SQL row locks until this reply is written or fails to be; a failed send
            # closes the connection and is logged once, never answered twice
            reply = service.held(b"".join(kept), deadline=_monotonic() + memory_store_contract.DEADLINE_SECONDS)
        with reply as (status, body):
            try:
                self._send_json(status, body, write_deadline=_monotonic() + _MEMORY_WRITE_SECONDS)
            except TimeoutError:
                request_diagnostics.write_log_line(json.dumps({"event": "reply_undeliverable", "path": _MEMORY_PATH, "status": status}))

    def _handle_identity(self) -> None:
        """#465 `POST /v1/local/identity`: authenticated before any body byte is read, then framed as the capture route
        is. It answers from what was composed at startup and calls nothing."""
        self.close_connection = True
        served = self.config.local_identity
        if served is None:
            self._reject_unhandled_post()
            return
        deadline = _monotonic() + _IDENTITY_BODY_SECONDS
        try:
            if not authorize_bearer(authorization_header=self.headers.get("Authorization"), shared_secret=self.config.shared_secret):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "unauthorized")
            length = _rejected_post_length(self.headers, gateway_identity.MAX_REQUEST_BYTES)
            kept: list[bytes] = []
            _discard_rejected_post_body(self.rfile, self.connection, length, deadline, kept)
            raw = b"".join(kept)
            nonce = gateway_identity.parse_request(raw)
            attestation = self.config.dependency_attestation
            if nonce is not None:
                reply = served.reply(nonce)
            else:
                # Plan 12.17: the versioned challenge, answered only with the attestation composed at startup.
                versioned = None if attestation is None else dependency_attestation.parse_request(raw)
                if attestation is None or versioned is None:
                    raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "invalid identity request")
                reply = attestation.reply(versioned)
        except _RejectedPostError as rejection:
            status, body = int(rejection.status), {"error": rejection.error}
        else:
            status, body = int(HTTPStatus.OK), reply
        self._send_json(status, body, write_deadline=_monotonic() + _IDENTITY_WRITE_SECONDS)

    def _handle_dependency(self, path: str) -> None:
        """Plan 12.17: the pinned identity and incarnation, then the bearer key, all before any body byte is read; then
        strict framing (one nonzero Content-Length, bounded) under one body deadline; then the authenticator over exactly
        those bytes, recomputed from what this Gateway serves. Only then is the body parsed and the action run."""
        self.close_connection = True
        routes = self.dependency_routes
        if routes is None:
            self._reject_unhandled_post()
            return
        deadline = _monotonic() + _DEPENDENCY_BODY_SECONDS
        consumed = False
        try:
            pinned = routes.attestation.pinned(
                identity_header=self.headers.get(gateway_identity.HEADER),
                incarnation_header=self.headers.get(dependency_attestation.INCARNATION_HEADER),
            )
            if not pinned:
                raise _RejectedPostError(HTTPStatus.CONFLICT, "dependency_attestation_mismatch")
            if not authorize_bearer(authorization_header=self.headers.get("Authorization"), shared_secret=self.config.shared_secret):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "unauthorized")
            length = _rejected_post_length(self.headers, MAX_DEPENDENCY_BYTES)
            if length == 0:
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "invalid request framing")
            kept: list[bytes] = []
            consumed = True
            _discard_rejected_post_body(self.rfile, self.connection, length, deadline, kept)
            raw = b"".join(kept)
            if not routes.attestation.authentic(
                route=path, raw_body=raw, proof_header=self.headers.get(dependency_attestation.PROOF_HEADER)
            ):
                raise _RejectedPostError(HTTPStatus.UNAUTHORIZED, "dependency_proof_invalid")
            try:
                body = json.loads(raw.decode("utf-8"))
            except UnicodeDecodeError, json.JSONDecodeError:
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "invalid JSON") from None
            if not isinstance(body, dict):
                raise _RejectedPostError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
        except _RejectedPostError as rejection:
            status, reply = int(rejection.status), {"error": rejection.error}
            if not consumed:
                with contextlib.suppress(_RejectedPostError):  # a refused request's body is drained, bounded, never read
                    remaining = _rejected_post_length(self.headers)
                    if remaining:
                        _discard_rejected_post_body(self.rfile, self.connection, remaining, _monotonic() + _REJECTED_POST_BODY_SECONDS)
        else:
            status, reply = handle_dependency_request(routes=routes, path=path, body=body)
        self._send_json(status, reply, write_deadline=_monotonic() + _DEPENDENCY_WRITE_SECONDS)

    def _bound_to_another_identity(self) -> bool:
        """#465: a request that names the identity it expects reaches nothing here unless it is this one. A request that
        names none has no expectation to protect; it is the bearer key's to authorize."""
        served = self.config.local_identity
        expected = self.headers.get(gateway_identity.HEADER)
        return (
            served is not None
            and expected is not None
            and not secrets.compare_digest(expected.encode("utf-8", "replace"), served.identity.digest.encode("ascii"))
        )

    def _refuse_other_identity(self, path: str) -> None:
        """Refuse before dispatch, without an upstream call, ledger write or budget charge."""
        self.close_connection = True
        deadline = _monotonic() + _REJECTED_POST_BODY_SECONDS
        oversized = False
        try:
            length = _rejected_post_length(self.headers)
            if length:
                _discard_rejected_post_body(self.rfile, self.connection, length, deadline)
        except _RejectedPostError as rejection:
            oversized = rejection.status == HTTPStatus.REQUEST_ENTITY_TOO_LARGE
        route = path if path in _KNOWN_ROUTES else "unrecognized"
        with contextlib.suppress(Exception):  # noqa: BLE001 - a diagnostic never stops the refusal it describes
            request_diagnostics.write_log_line(json.dumps({"event": "gateway_identity_mismatch", "path": route}))
        self._send_json(
            HTTPStatus.CONFLICT, {"error": "gateway_identity_mismatch"}, write_deadline=_monotonic() + _REJECTED_POST_WRITE_SECONDS
        )
        if oversized:
            # Stage the close so an outstanding body cannot cut off the queued response: closing with unread bytes
            # resets the connection. Nothing read here is kept, so the deadline is the only bound; it ends at the
            # client's end of stream or at the deadline, whichever is first.
            with contextlib.suppress(_RejectedPostError, OSError):
                self.connection.shutdown(SHUT_WR)
                _discard_rejected_post_body(self.rfile, self.connection, sys.maxsize, deadline)

    def _reject_unhandled_post(self) -> None:
        """Terminal handling for the early-404 branch: consume a bounded, well-framed body first."""
        self.close_connection = True
        deadline = _monotonic() + _REJECTED_POST_BODY_SECONDS
        try:
            length = _rejected_post_length(self.headers)
            if length:
                _discard_rejected_post_body(self.rfile, self.connection, length, deadline)
        except _RejectedPostError as rejection:
            status, body = rejection.status, {"error": rejection.error}
        else:
            status, body = HTTPStatus.NOT_FOUND, {"error": "not found"}
        self._send_json(status, body, write_deadline=_monotonic() + _REJECTED_POST_WRITE_SECONDS)

    def _arm_write_deadline(self, deadline: float) -> None:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise TimeoutError("response write deadline expired")
        self.connection.settimeout(remaining)

    def _send_json(self, status: HTTPStatus | int, body: dict[str, Any], *, write_deadline: float | None = None) -> None:
        payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode("utf-8")
        code = int(status)
        try:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if write_deadline is not None:
                self._arm_write_deadline(write_deadline)
            self.end_headers()
            if write_deadline is not None:
                self._arm_write_deadline(write_deadline)
            self.wfile.write(payload)
        except BrokenPipeError, ConnectionAbortedError, ConnectionResetError:
            # The host stopped waiting before the reply. `_finish` already logged the outcome, so one line records the
            # lost reply instead of an unhandled traceback (#397 live Z2).
            self.close_connection = True
            # Only a known route is named: any other request target is the client's text and may carry a secret.
            route = self.path if self.path in _KNOWN_ROUTES else "unrecognized"
            request_diagnostics.write_log_line(json.dumps({"event": "reply_undeliverable", "path": route, "status": code}))


def serve_gateway(
    *,
    config: GatewayServiceConfig,
    upstream_client: UpstreamClient | None = None,
    tool_dependencies: GatewayToolDependencies | None = None,
    trace_exporter: TraceExporter | None = None,
    dependency_routes: DependencyRoutes | None = None,
    dependency_transport: DependencyTransport | None = None,
) -> ThreadingHTTPServer:
    client = upstream_client or build_upstream_client(config)
    resolved_tool_dependencies = tool_dependencies if tool_dependencies is not None else build_tool_dependencies(config)
    # Plan 11.5, Task 4: config carries the Gateway-only OTLP endpoint
    # (`config.otlp_endpoint`, read from `OTEL_EXPORTER_OTLP_ENDPOINT`); the
    # default exporter is built from it here so every `serve_gateway(config=...)`
    # call site (including the standalone `__main__` entrypoint) picks it up
    # without needing its own explicit `trace_exporter=` argument.
    resolved_trace_exporter = (
        trace_exporter if trace_exporter is not None else OpenTelemetryTraceExporter(otlp_endpoint=config.otlp_endpoint)
    )

    class _BoundHandler(OptimusGatewayHandler):
        pass

    _BoundHandler.config = config
    _BoundHandler.upstream_client = client
    _BoundHandler.tool_dependencies = resolved_tool_dependencies
    _BoundHandler.trace_exporter = resolved_trace_exporter
    # Plan 12.17: composed on their own rule (never the legacy allowlist). The transport seam is in-process only.
    _BoundHandler.dependency_routes = (
        dependency_routes if dependency_routes is not None else build_dependency_routes(config, transport=dependency_transport)
    )
    return ThreadingHTTPServer((config.bind_host, config.bind_port), _BoundHandler)
