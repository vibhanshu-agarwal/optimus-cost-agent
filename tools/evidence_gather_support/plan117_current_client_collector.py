"""Plan 11.7 v5 E2: pipeline-native current-client collector support.

I/O side of the v5 gate; the pure contract lives in ``plan117_current_client_contract``. Built slice by
slice under test: R-census tracing over production source first.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from evidence_handoff.collector.bundles import RAW_BUNDLE_SCHEMA, _payload_sha256, load_verified_raw_bundle
from evidence_handoff.collector.models import CapturedArtifact, CollectionBatch, Observation, RunContext
from evidence_handoff.collector.pipeline import _OBSERVATION_SCHEMA as OBSERVATION_SCHEMA
from optimus.acp.launch_audit import seek_to_audit_record_boundary
from tools.evidence_gather_support import plan117_current_client_contract as contract
from tools.evidence_gather_support.common import HostError
from tools.evidence_gather_support.plan117_launcher import MODULE_CLOSURE_SCHEMA, render_launcher_bytes
from tools.evidence_gather_support.plan117_workspace_approval import (
    ApprovalWorkspace,
    LaunchApproval,
    NativeWorkspaceApprovals,
    scoped_process_environment,
)

COLLECTOR_ID = "plan117_v5_current_client_collector"
CONTRACT_VERSION = "v1"
FIXTURE_ADAPTER_ID = "plan117_v5_isolated_source_fixture"


# --------------------------------------------------------------------------- R census tracing

_CENSUS_CLASS = "AcpDuplexAdapter"
_CENSUS_FUNCTIONS = (
    "handle_client_request",
    "_handle_client_request",
    "_handle_session_prompt",
    "_refuse_prompt",
    "_mcp_refusal",
    "_handle_savings",
    "_handle_memory_command",
)
_ADMISSION_ANCHOR = "allocate_turn_seq"
_LOCAL_ANSWER = "_answer_locally"  # the host's own command answers share its responses; each call site counts them with its own message


# These two selected errors are part of the first-prompt wire contract. Read their
# literals from the gated source, since the collector and agent can use separate trees.
_SELECTOR_CODES = {"SESSION_UNAVAILABLE": ("RESOURCE_NOT_FOUND", -32002), "TURN_BUSY": ("TURN_BUSY", -32913)}


def _literal_values(module: ast.Module, name: str) -> list[ast.expr]:
    return [
        node.value
        for node in module.body
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name for target in node.targets)
    ]


def _require_wire_code(module: ast.Module, name: str, code: int | None) -> None:
    values = _literal_values(module, name)
    if code is None or len(values) != 1 or ast.unparse(values[0]) != str(code):
        raise HostError("r_census_mismatch")


def _selector_site(module: ast.Module, selector: ast.FunctionDef, outcome: str, code_name: str, wire_code: int) -> str:
    _require_wire_code(module, code_name, wire_code)
    branches = [
        case
        for statement in selector.body
        if isinstance(statement, ast.Match) and ast.unparse(statement.subject) == "outcome"
        for case in statement.cases
        if isinstance(case.pattern, ast.MatchValue) and ast.unparse(case.pattern.value) == f"AcpErrorOutcome.{outcome}"
    ]
    if len(branches) != 1 or branches[0].guard is not None or len(branches[0].body) != 1:
        raise HostError("r_census_mismatch")
    reply = branches[0].body[0]
    if not isinstance(reply, ast.Return) or not isinstance(reply.value, ast.Call):
        raise HostError("r_census_mismatch")
    call = reply.value
    keywords = {item.arg: item.value for item in call.keywords}
    if ast.unparse(call.func) != "JsonRpcError" or call.args or len(call.keywords) != 2 or set(keywords) != {"code", "message"}:
        raise HostError("r_census_mismatch")
    code = keywords["code"]
    message = keywords["message"]
    if not isinstance(code, ast.Name) or code.id != code_name or not isinstance(message, ast.Constant) or type(message.value) is not str:
        raise HostError("r_census_mismatch")
    return f"error:{code_name}:{message.value}"


def _selector_sites(spec: ast.Module, errors_text: str) -> dict[str, str]:
    imports = {
        alias.name
        for node in spec.body
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "optimus.acp.errors"
        for alias in node.names
        if alias.asname is None
    }
    if not {"AcpErrorOutcome", "select_acp_error"} <= imports:
        raise HostError("r_census_mismatch")
    errors = ast.parse(errors_text)
    functions = [node for node in errors.body if isinstance(node, ast.FunctionDef) and node.name == "select_acp_error"]
    if len(functions) != 1:
        raise HostError("r_census_mismatch")
    return {
        f"AcpErrorOutcome.{outcome}": _selector_site(errors, functions[0], outcome, code, value)
        for outcome, (code, value) in _SELECTOR_CODES.items()
    }


def _stop_reasons(value: ast.expr) -> list[object]:
    if isinstance(value, ast.Constant):
        return [value.value]
    if isinstance(value, ast.IfExp) and isinstance(value.body, ast.Constant) and isinstance(value.orelse, ast.Constant):
        return [value.body.value, value.orelse.value]
    return ["*"]


def _sites(
    node: ast.AST,
    prior_idle: bool,
    selected: Mapping[str, str],
    local: tuple[str, ...] = (),
) -> list[tuple[str, bool]]:
    found: list[tuple[str, bool]] = []
    for child in ast.iter_child_nodes(node):
        idle = prior_idle or (isinstance(child, ast.If) and "state.suspended" in ast.unparse(child.test))
        if isinstance(child, ast.Call):
            name = ast.unparse(child.func)
            if name == "JsonRpcError":
                keywords = {item.arg: item.value for item in child.keywords}
                code = ast.unparse(keywords["code"]) if "code" in keywords else "*"
                message = keywords.get("message")
                text = message.value if isinstance(message, ast.Constant) and isinstance(message.value, str) else "*"
                found.append((f"error:{code}:{text}", idle))
            elif name == "select_acp_error" or name.endswith(".select_acp_error"):
                if name != "select_acp_error" or len(child.args) != 1 or child.keywords:
                    raise HostError("r_census_mismatch")
                site = selected.get(ast.unparse(child.args[0]))
                if site is None:
                    raise HostError("r_census_mismatch")
                found.append((site, idle))
            elif name.endswith("._mcp_refusal"):
                reason = child.args[2].value if len(child.args) > 2 and isinstance(child.args[2], ast.Constant) else "*"
                found.append((f"mcp_refusal:{reason}", idle))
            elif name.endswith("._refuse_prompt"):
                found.append(("refuse_prompt", idle))
            elif name.endswith("._handle_savings"):
                found.append(("savings", idle))
            elif name.endswith("._handle_memory_command"):
                found.append(("memory_command", idle))
            elif name.endswith("." + _LOCAL_ANSWER):
                last = child.args[-1] if child.args else None
                message = last.value if isinstance(last, ast.Constant) and isinstance(last.value, str) else "*"
                found.extend((site[:-1] + message if site.startswith("error:") and site.endswith(":*") else site, idle) for site in local)
        elif isinstance(child, ast.Dict):
            for key, value in zip(child.keys, child.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "stopReason":
                    found.extend((f"stop_reason:{item}", idle) for item in _stop_reasons(value))
        found.extend(_sites(child, idle, selected, local))
    return found


def trace_first_prompt_census(spec_text: str, *, errors_text: str) -> tuple[tuple[str, str, bool, int], ...]:
    """``(function, site, prior_idle, count)`` for every first-prompt response-class site.

    ``_handle_session_prompt`` is read only up to its admission (``allocate_turn_seq``) statement;
    sites inside the ``state.suspended`` re-disposition block are marked ``prior_idle``.
    """
    try:
        module = ast.parse(spec_text)
        selected = _selector_sites(module, errors_text)
    except SyntaxError as exc:
        raise HostError("r_census_mismatch") from exc
    counts: dict[tuple[str, str, bool], int] = {}
    for node in module.body:
        if not isinstance(node, ast.ClassDef) or node.name != _CENSUS_CLASS:
            continue
        local = tuple(
            site
            for function in node.body
            if isinstance(function, ast.AsyncFunctionDef) and function.name == _LOCAL_ANSWER
            for statement in function.body
            for site, _ in _sites(ast.Module(body=[statement], type_ignores=[]), False, selected)
        )
        for function in node.body:
            if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) or function.name not in _CENSUS_FUNCTIONS:
                continue
            body = function.body
            if function.name == "_handle_session_prompt":
                cut = next((i for i, statement in enumerate(body) if _ADMISSION_ANCHOR in ast.unparse(statement)), None)
                if cut is None:
                    raise HostError("r_census_anchor_missing")
                body = body[:cut]
            for statement in body:
                for site, idle in _sites(ast.Module(body=[statement], type_ignores=[]), False, selected, local):
                    counts[(function.name, site, idle)] = counts.get((function.name, site, idle), 0) + 1
    return tuple(sorted((f, s, idle, n) for (f, s, idle), n in counts.items()))


def verify_census(fixture: contract.DescriptorFixture, spec_text: str, *, errors_text: str) -> None:
    """Fail closed when production gains, loses or moves a first-prompt response branch."""
    expected = tuple(sorted((e.function, e.site, e.prior_idle, e.count) for e in fixture.census))
    if trace_first_prompt_census(spec_text, errors_text=errors_text) != expected:
        raise HostError("r_census_mismatch")
    errors = ast.parse(errors_text)
    _require_wire_code(errors, "INVALID_REQUEST", -32600)
    for descriptor in fixture.descriptors:
        if descriptor.error_code_name is not None:
            _require_wire_code(errors, descriptor.error_code_name, descriptor.error_code)


# --------------------------------------------------------------------------- frozen isolated patches
#
# Throwaway Task 0 source only. The load-only operations are the probe's existing allowlisted anchors
# (tools/probe_p11_zed_session_load.py ``_INITIALIZE_*``/``_SESSION_*_BRANCH``); each refusal stub adds
# one first-prompt answer taken verbatim from its registered descriptor.

_LOAD_ONLY_OPERATIONS: tuple[tuple[str, str], ...] = (
    (
        '            # session/load remains P11-FEAT-ZED-RESUME; do not advertise loadSession.\n            "sessionCapabilities": {},\n',
        '            "loadSession": True,\n            "sessionCapabilities": {},\n',
    ),
    (
        '        if method == "session/prompt":\n'
        "            return await self._handle_session_prompt(request, ownership_slot=ownership_slot)\n",
        '        if method == "session/prompt":\n'
        "            return await self._handle_session_prompt(request, ownership_slot=ownership_slot)\n"
        '        if method == "session/load":\n'
        '            return self._non_turn(success_response(request_id=request.get("id"), result={}), ownership_slot)\n',
    ),
)
_REFUSAL_ANCHOR = "        if session_id in self._active_turns or session_id in self._report_cancels:\n"


def _refusal_operation(descriptor: contract.Descriptor) -> tuple[str, str]:
    body = contract.descriptor_response_body(descriptor)
    if descriptor.wire_class == "result_stop_reason":
        response = f'success_response(request.get("id"), {body!r})'
    else:
        response = f'error_response(request.get("id"), JsonRpcError(**{body!r}))'
    notice = ""
    if descriptor.notice_text is not None:
        notice = (
            "        with contextlib.suppress(Exception):\n"
            "            await self._outbound.notify(\n"
            f'                "session/update", build_agent_message_chunk_notification(session_id=session_id, text={descriptor.notice_text!r})\n'
            "            )\n"
        )
    stub = (
        f"        # plan117-v5 throwaway refusal stub: {descriptor.descriptor_id}\n"
        '        if getattr(self, "_plan117_v5_prompted", False):\n'
        '            return self._non_turn(error_response(request.get("id"), JsonRpcError(code=INVALID_REQUEST, '
        'message="plan117-v5 stub allows one prompt")), ownership_slot)\n'
        "        self._plan117_v5_prompted = True\n"
        f"{notice}"
        f"        return self._non_turn({response}, ownership_slot)\n"
    )
    return (_REFUSAL_ANCHOR, stub + _REFUSAL_ANCHOR)


def patch_operations(source_kind: str, fixture: contract.DescriptorFixture) -> tuple[tuple[str, str], ...]:
    if source_kind == contract.LOAD_ONLY_STUB:
        return _LOAD_ONLY_OPERATIONS
    descriptors = {item.descriptor_id: item for item in fixture.descriptors}
    descriptor = descriptors.get(source_kind.removeprefix("refusal_stub:"))
    if source_kind not in contract.SOURCE_KINDS or descriptor is None:
        raise HostError("unknown_source_kind")
    return (*_LOAD_ONLY_OPERATIONS, _refusal_operation(descriptor))


def patch_sha256(source_kind: str, fixture: contract.DescriptorFixture) -> str:
    """Identity of the patch itself (its anchor/replacement pairs), independent of base bytes."""
    operations = [list(pair) for pair in patch_operations(source_kind, fixture)]
    return contract.sha256_hex(contract.canonical_json_bytes({"source_kind": source_kind, "operations": operations}))


def render_isolated_spec(spec_bytes: bytes, source_kind: str, fixture: contract.DescriptorFixture) -> bytes:
    """Apply one frozen patch; every anchor must occur exactly once."""
    text = spec_bytes.decode("utf-8")
    for anchor, replacement in patch_operations(source_kind, fixture):
        if text.count(anchor) != 1:
            raise HostError("isolated_patch_anchor_mismatch")
        text = text.replace(anchor, replacement, 1)
    return text.encode("utf-8")


# --------------------------------------------------------------------------- launcher and module-closure report
#
# The hook mechanism (wrap AcpStreamServer.serve/serve_ndjson so the report is written after bootstrap
# imports and before the first byte is read) follows candidate 6208177's launcher.

_CLOSURE_KEYS = ("schema", "pid", "monotonic_ns", "entrypoint_module", "source_root", "entries", "inspection_failures")
_CLOSURE_ENTRY_KEYS = ("module_name", "resolved_path", "source_relative_path", "size_bytes", "sha256")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")


def _closure_error(where: str = "") -> contract.ContractError:
    return contract.ContractError("module_closure_malformed", where)


def parse_closure_report(payload: bytes, *, source_root_canonical: str) -> dict[str, Any]:
    """Strict launcher report → contract closure facts; every entry must lie beneath the isolated root.

    Pure over the captured Windows path text, so it needs no live root after cleanup.
    """
    document = contract.strict_json_loads(payload)
    if type(document) is not dict or set(document) != set(_CLOSURE_KEYS) or document["schema"] != MODULE_CLOSURE_SCHEMA:
        raise _closure_error("$")
    if type(document["source_root"]) is not str or contract.canonicalize_windows_path(document["source_root"]) != source_root_canonical:
        raise _closure_error("$.source_root")
    pid, monotonic = document["pid"], document["monotonic_ns"]
    if type(pid) is not int or pid < 1 or type(monotonic) is not int or monotonic < 0:
        raise _closure_error("$.pid")
    if document["entrypoint_module"] != contract.ENTRYPOINT_MODULE or type(document["entries"]) is not list:
        raise _closure_error("$.entrypoint_module")
    if type(document["inspection_failures"]) is not list or document["inspection_failures"]:
        raise contract.ContractError("module_closure_incomplete", "$.inspection_failures")
    entries = []
    for position, entry in enumerate(document["entries"]):
        where = f"$.entries[{position}]"
        if type(entry) is not dict or set(entry) != set(_CLOSURE_ENTRY_KEYS):
            raise _closure_error(where)
        name, resolved, relative, size, digest = (entry[key] for key in _CLOSURE_ENTRY_KEYS)
        if type(name) is not str or not _MODULE.fullmatch(name) or type(size) is not int or size < 0:
            raise _closure_error(where)
        if type(digest) is not str or not _HEX64.fullmatch(digest) or type(resolved) is not str or type(relative) is not str:
            raise _closure_error(where)
        parts = relative.split("/")
        if any(part in {"", ".", ".."} or "\\" in part or ":" in part for part in parts):
            raise _closure_error(where)
        if contract.canonicalize_windows_path(resolved) != source_root_canonical + "\\" + "\\".join(parts):
            raise _closure_error(where)
        entries.append({"module_name": name, "source_relative_path": relative, "sha256": digest})
    if len({entry["module_name"] for entry in entries}) != len(entries):
        raise _closure_error("$.entries")
    return {
        "report_monotonic_ns": monotonic,
        "pid": pid,
        "entrypoint_module": document["entrypoint_module"],
        "entries": sorted(entries, key=lambda item: item["module_name"]),
    }


# --------------------------------------------------------------------------- wire derivation from relay captures

_RELAY_FILES = ("zed-to-agent.bin", "agent-to-zed.bin", "relay-index.ndjson", "relay-summary.json")
_SESSION = re.compile(r"^session-[0-9a-f]{32}$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,127}$")
_METHOD = re.compile(r"^[A-Za-z_][A-Za-z0-9_/.$-]{0,63}$")
_LOWER_TOKEN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class RelayMessage:
    start: int
    end: int
    message: dict[str, Any]
    text: str


@dataclass(frozen=True, slots=True)
class DerivedWire:
    events: list[dict[str, Any]]
    undecodable: bool
    initialize: dict[str, Any] | None
    relay_valid: bool
    stdin_eof: bool
    child_exit_code: int | None


def parse_ndjson_messages(payload: bytes) -> tuple[list[RelayMessage], bool]:
    """One message per NDJSON line plus an undecodable flag (bad JSON, non-object, unterminated tail)."""
    messages: list[RelayMessage] = []
    undecodable = bool(payload) and not payload.endswith(b"\n")
    offset = 0
    for line in payload.splitlines(keepends=True):
        stripped = line.rstrip(b"\r\n")
        if stripped.strip():
            try:
                decoded = contract.strict_json_loads(stripped)
            except contract.ContractError:
                decoded = _lenient_object(stripped)
                undecodable = True  # strictly invalid (duplicate keys, overflow, ...) but still scanned for signals
            if type(decoded) is dict:
                messages.append(RelayMessage(offset, offset + len(stripped), decoded, stripped.decode("utf-8", "replace")))
            else:
                undecodable = True
        offset += len(line)
    return messages, undecodable


def _lenient_object(payload: bytes) -> dict[str, Any] | None:
    """Permissive decode used only so a strictly invalid line cannot hide a positive signal; never for acceptance."""
    try:
        decoded = json.loads(payload.decode("utf-8", "replace"))
    except ValueError, RecursionError:
        return None
    return decoded if type(decoded) is dict else None


def _prompt_valid(params: Any) -> bool:
    """Production's own first-prompt input validation (spec._handle_session_prompt shape checks + _text_from_content_blocks).

    Only this boolean leaves the collector: no prompt text is retained or promoted.
    """
    from optimus.acp.spec import _text_from_content_blocks

    if type(params) is not dict or type(params.get("sessionId")) is not str or type(params.get("prompt")) is not list:
        return False
    return bool(_text_from_content_blocks(params["prompt"]))


def _member_text(text: str, key: str) -> str | None:
    """Exact source text of one top-level member's value, so an empty-object result keeps its exact bytes."""
    decoder = json.JSONDecoder()
    index = text.index("{") + 1
    while True:
        while text[index] in " \t\r\n,":
            index += 1
        if text[index] == "}":
            return None
        name, index = json.decoder.scanstring(text, index + 1)
        index = text.index(":", index) + 1
        while text[index] in " \t\r\n":
            index += 1
        _value, end = decoder.raw_decode(text, index)
        if name == key:
            return text[index:end]
        index = end


def _session_id(value: Any) -> str | None:
    return value if type(value) is str and _SESSION.fullmatch(value) else None


def wire_event(index: int, direction: str, relay_message: RelayMessage) -> dict[str, Any] | None:
    """Contract wire event for one decoded message, or None for an unrecognized shape."""
    message = relay_message.message
    event: dict[str, Any] = dict.fromkeys(contract._WIRE_KEYS)
    event.update(index=index, direction=direction)
    has_id = "id" in message
    request_id = message.get("id")
    if has_id and not (type(request_id) is int or (type(request_id) is str and _TOKEN.fullmatch(request_id))):
        return None
    params = message["params"] if type(message.get("params")) is dict else {}
    if "method" in message:
        method = message["method"]
        if type(method) is not str or not _METHOD.fullmatch(method):
            return None
        event.update(
            kind="request" if has_id else "notification",
            method=method,
            request_id=request_id if has_id else None,
            session_id=_session_id(params.get("sessionId")),
        )
        if has_id and direction == "zed_to_agent" and method == "session/prompt":
            event["prompt_valid"] = _prompt_valid(message.get("params"))
        if method == "session/update":
            update = params["update"] if type(params.get("update")) is dict else {}
            kind = update.get("sessionUpdate")
            event["update_kind"] = kind if type(kind) is str and _LOWER_TOKEN.fullmatch(kind) else "unrecognized"
            content = update.get("content")
            if type(content) is dict and type(content.get("text")) is str:
                event["text_sha256"] = contract.sha256_hex(content["text"].encode("utf-8"))
        return event
    if not has_id or ("result" in message) == ("error" in message):
        return None
    body = message.get("result", message.get("error"))
    try:
        body_bytes = contract.canonical_json_bytes(body)
    except ValueError:
        return None  # a non-finite body cannot be hashed canonically: unrecognized, flagged undecodable by the caller
    event.update(kind="response", request_id=request_id, response_sha256=contract.sha256_hex(body_bytes))
    if "result" in message:
        try:
            exact = _member_text(relay_message.text, "result")
        except ValueError, IndexError:
            exact = None
        event["result_bytes_sha256"] = contract.sha256_hex((exact or "").encode("utf-8"))
        if type(body) is dict:
            event["result_session_id"] = _session_id(body.get("sessionId"))
            stop = body.get("stopReason")
            event["stop_reason"] = stop if type(stop) is str and _LOWER_TOKEN.fullmatch(stop) else None
    else:
        code = body.get("code") if type(body) is dict else None
        if type(code) is not int:
            return None
        event["error_code"] = code
    return event


def _initialize_facts(event: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    result = message["result"] if type(message.get("result")) is dict else {}
    capabilities = result["agentCapabilities"] if type(result.get("agentCapabilities")) is dict else {}
    session_caps = capabilities["sessionCapabilities"] if type(capabilities.get("sessionCapabilities")) is dict else {}
    load = capabilities.get("loadSession")
    return {
        "result_sha256": event["response_sha256"],
        "load_session": load if type(load) is bool else None,
        "has_resume": "resume" in capabilities or "resume" in session_caps,
    }


def _relay_capture_valid(relay_dir: Path) -> bool:
    from tools.plan117_custody_relay import CustodyContractError, verify_relay_capture

    try:
        verify_relay_capture(relay_dir)
    except CustodyContractError, OSError, ValueError, TypeError:
        return False
    return True


def derive_wire(relay_dir: Path) -> DerivedWire:
    """Ordered wire events from one relay capture, including captures that fail verification."""
    relay_valid = _relay_capture_valid(relay_dir)
    payloads = {}
    for name in _RELAY_FILES:
        path = relay_dir / name
        try:
            if path.is_file():
                payloads[name] = path.read_bytes()
        except OSError:
            relay_valid = False
    return _derive_wire_payloads(payloads, relay_valid=relay_valid)


def _derive_wire_payloads(payloads: dict[str, bytes], *, relay_valid: bool) -> DerivedWire:
    chunk_ends: dict[str, list[tuple[int, int]]] = {"zed_to_agent": [], "agent_to_zed": []}
    try:
        for line in payloads.get("relay-index.ndjson", b"").splitlines():
            record = contract.strict_json_loads(line) if line else {}
            if type(record) is not dict:
                raise ValueError
            if record.get("direction") in chunk_ends and int(record["size"]) > 0:
                chunk_ends[record["direction"]].append((int(record["directional_offset"]) + int(record["size"]), int(record["sequence"])))
    except OSError, ValueError, KeyError, TypeError, contract.ContractError:
        relay_valid = False
    ordered: list[tuple[int, int, str, RelayMessage]] = []
    undecodable = False
    for direction, name in (("zed_to_agent", "zed-to-agent.bin"), ("agent_to_zed", "agent-to-zed.bin")):
        messages, bad = parse_ndjson_messages(payloads.get(name, b""))
        undecodable = undecodable or bad
        for message in messages:
            # Ordered by the global relay sequence of the chunk that carried the message's final byte.
            sequence = next((seq for end, seq in chunk_ends[direction] if end >= message.end), None)
            if sequence is None:
                relay_valid, sequence = False, 1 << 62
            ordered.append((sequence, message.start, direction, message))
    ordered.sort(key=lambda item: (item[0], item[2], item[1]))
    events: list[dict[str, Any]] = []
    initialize = None
    initialize_ids: set[Any] = set()
    for _sequence, _start, direction, message in ordered:
        try:
            event = wire_event(len(events), direction, message)
        except UnicodeEncodeError:
            event = None
        if event is None:
            undecodable = True
            continue
        events.append(event)
        if event["kind"] == "request" and event["method"] == "initialize" and direction == "zed_to_agent":
            initialize_ids.add(event["request_id"])
        elif event["kind"] == "response" and direction == "agent_to_zed" and event["request_id"] in initialize_ids:
            initialize = _initialize_facts(event, message.message)
    summary: dict[str, Any] = {}
    if relay_valid:
        try:
            decoded = contract.strict_json_loads(payloads.get("relay-summary.json", b""))
            if type(decoded) is not dict:
                raise ValueError
            summary = decoded
        except OSError, ValueError, contract.ContractError:
            relay_valid = False
    exit_code = summary.get("child_exit_code")
    return DerivedWire(
        events, undecodable, initialize, relay_valid, summary.get("zed_to_agent_eof") is True, exit_code if type(exit_code) is int else None
    )


# --------------------------------------------------------------------------- closed database copies
#
# Zed's binding lives in sidebar_threads(thread_id BLOB PRIMARY KEY, session_id TEXT) (shape confirmed
# against preserved real evidence in candidate 6208177's probe). Copies are read in a private scratch
# copy so even a read-only SQLite open cannot add sidecar files to the retained artifact.

# A non-null binding that is not a session ID stays non-null: it is still a positive binding signal.
UNRECOGNIZED_BINDING = "session-" + "0" * 32


@dataclass(frozen=True, slots=True)
class DatabaseBinding:
    readable: bool
    thread_id: str | None
    session_binding: str | None
    cleanup_failed: bool = False


@contextmanager
def _open_closed_database_copy(
    main: Path,
    wal: Path | None,
    shm: Path | None,
) -> Iterator[sqlite3.Connection]:
    with tempfile.TemporaryDirectory(prefix="p117v5-db-") as scratch:
        target = Path(scratch) / "db.sqlite"
        shutil.copyfile(main, target)
        for source, suffix in ((wal, "-wal"), (shm, "-shm")):
            if source is not None:
                shutil.copyfile(source, target.with_name(target.name + suffix))
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as connection:
            yield connection


def read_database_binding(main_copy: Path, wal_copy: Path | None = None, shm_copy: Path | None = None) -> DatabaseBinding:
    """Thread identity and binding of the single sidebar_threads row in a closed database copy."""
    rows = None
    cleanup_failed = False
    try:
        with _open_closed_database_copy(main_copy, wal_copy, shm_copy) as connection:
            rows = connection.execute("SELECT thread_id, session_id FROM sidebar_threads").fetchall()
    except (OSError, sqlite3.Error) as exc:
        if rows is None:
            if isinstance(exc, OSError):
                raise
            return DatabaseBinding(False, None, None)
        # Once read, a positive binding still requires STOP if teardown fails.
        cleanup_failed = True
    bound = {binding for _thread, binding in rows if binding is not None}
    binding = None
    if bound:
        only = next(iter(bound)) if len(bound) == 1 else None
        binding = only if type(only) is str and _SESSION.fullmatch(only) else UNRECOGNIZED_BINDING
    thread_id = None
    if len(rows) == 1 and type(rows[0][0]) is bytes and rows[0][0]:
        thread_id = rows[0][0].hex().upper()
    return DatabaseBinding(True, thread_id, binding, cleanup_failed=cleanup_failed)


# --------------------------------------------------------------------------- capture-time path custody and run key

PATH_KEY_LOCATOR = "private/path-key.json"
PATH_KEY_SCHEMA = "plan-11-7-v5-path-key-v1"
_KEY_HEX = re.compile(r"^[0-9a-f]{64}$")


def _canonical_text(text: str) -> str:
    """windows-path-v1 is defined for Windows only; every other host fails closed."""
    if sys.platform != "win32":
        raise HostError("path_capture_requires_win32")
    return contract.canonicalize_windows_path(text)


def capture_path_identity(role: str, path: Path, kind: str) -> dict[str, Any]:
    """Strictly resolve an EXISTING absolute path while it exists, and hash it if it is a file."""
    if not Path(path).is_absolute():
        raise HostError("path_not_absolute")
    try:
        resolved = Path(path).resolve(strict=True)
    except OSError:
        raise HostError("path_missing") from None
    if not (resolved.is_file() if kind == "file" else resolved.is_dir()):
        raise HostError("path_kind_mismatch")
    canonical = _canonical_text(str(resolved))
    payload = resolved.read_bytes() if kind == "file" else None
    return {
        "role": role,
        "raw_path": canonical,
        "canonical_path": canonical,
        "kind": kind,
        "sha256": None if payload is None else contract.sha256_hex(payload),
        "size_bytes": None if payload is None else len(payload),
    }


def is_beneath(child: str, parent: str) -> bool:
    """Strict containment on canonical windows-path-v1 text, case-insensitively, at component boundaries."""
    return child.casefold().startswith(parent.casefold().rstrip("\\") + "\\")


def are_disjoint(left: str, right: str) -> bool:
    return left.casefold() != right.casefold() and not is_beneath(left, right) and not is_beneath(right, left)


def load_run_key(run_dir: Path) -> bytes:
    path = run_dir.joinpath(*PATH_KEY_LOCATOR.split("/"))
    if not path.is_file():
        raise HostError("run_key_missing")
    try:
        document = contract.strict_json_loads(path.read_bytes())
    except contract.ContractError:
        raise HostError("run_key_invalid") from None
    if type(document) is not dict or document.get("schema") != PATH_KEY_SCHEMA or set(document) != {"schema", "key_hex"}:
        raise HostError("run_key_invalid")
    if type(document["key_hex"]) is not str or not _KEY_HEX.fullmatch(document["key_hex"]):
        raise HostError("run_key_invalid")
    return bytes.fromhex(document["key_hex"])


def create_run_key(run_dir: Path) -> bytes:
    """Create the per-run private HMAC key once (at prepare). An existing key is reused, never replaced."""
    path = run_dir.joinpath(*PATH_KEY_LOCATOR.split("/"))
    if path.exists():
        return load_run_key(run_dir)
    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(contract.canonical_json_bytes({"schema": PATH_KEY_SCHEMA, "key_hex": key.hex()}))
    return key


def private_root_commitments(capture_root: Path, run_key: bytes) -> dict[str, str]:
    """The opaque private-root commitments a reviewed RunSpec pins before the live run."""
    identity = capture_path_identity("capture_root", capture_root, "directory")
    return {"capture_root": contract.commit_path(identity["canonical_path"], run_key)}


# --------------------------------------------------------------------------- collection state machine
#
# One run drives A-prime, the six R cases and prompted A/B through substitutable HostActions and returns ONE
# CollectionBatch for the existing raw-bundle writer. Every source, patch, key and root problem refuses
# before the first launch; after it, a failure is preserved as an aborted run and path custody, the
# restoration check and cleanup still run, in that order.

SCENARIO_RELATIVE = "tests/fixtures/evidence/scenarios/plan117-current-client-gate-v7.toml"
ARTIFACT_SCHEMA = "plan-11-7-v5-collector-artifact-v1"
ZED_LAUNCH_TIMEOUT_SECONDS = 900.0
ZED_DRAIN_TIMEOUT_SECONDS = 10.0
LAUNCH_CONFIG: dict[str, Any] = {
    "agent_server_name": "optimus",
    "relay": "tools/plan117_custody_relay.py",
    "module_closure_schema": MODULE_CLOSURE_SCHEMA,
    "zed_launch_timeout_seconds": ZED_LAUNCH_TIMEOUT_SECONDS,
    "zed_drain_timeout_seconds": ZED_DRAIN_TIMEOUT_SECONDS,
    "hermetic_user_data_dir": True,
    "arm_ids": list(contract.ARM_IDS),
    "child_argv": [
        "<interpreter>",
        "-I",
        "<launcher>",
        "--workspace-root",
        "<workspace>",
        "--expected-durable-approval",
        "<approval-id>:<record-digest>",
        "--launch-session-id",
        "<launch-session-id>",
        "--no-auto-start",
    ],
    "scope_approval": "exact-durable-with-intent-v1",
}
LAUNCH_CONFIG_SHA256 = contract.sha256_hex(contract.canonical_json_bytes(LAUNCH_CONFIG))
_EMPTY = contract.EMPTY_BYTES_SHA256


@dataclass(frozen=True, slots=True)
class SourceObservation:
    actual_source_commit: str
    actual_source_tree: str
    tracked_diff_sha256: str
    untracked_digest_sha256: str


@dataclass(frozen=True, slots=True)
class ZedIdentity:
    executable: Path
    executable_sha256: str
    cli_version: str
    app_version: str
    source_revision: str


@dataclass(frozen=True, slots=True)
class SourcePreparation:
    source_kind: str
    source_root: Path
    launcher_path: Path
    closure_report_path: Path
    normal_source_root: Path
    fixture: contract.DescriptorFixture
    source_commit: str


@dataclass(frozen=True, slots=True)
class LaunchRequest:
    arm_id: str
    launch_id: str
    source_kind: str
    source_root: Path
    launcher_path: Path
    closure_report_path: Path
    profile_root: Path
    workspace_root: Path
    relay_dir: Path
    fixture: contract.DescriptorFixture
    approval: LaunchApproval
    launch_session_id: str
    interpreter: Path

    @property
    def child_argv(self) -> list[str]:
        return expected_child_argv(
            str(self.interpreter),
            str(self.launcher_path),
            str(self.workspace_root),
            self.approval.approval_id,
            self.approval.record_digest,
            self.launch_session_id,
        )


def expected_child_argv(
    interpreter: str,
    launcher: str,
    workspace: str,
    approval_id: str,
    record_digest: str,
    launch_session_id: str,
) -> list[str]:
    return [
        interpreter,
        "-I",
        launcher,
        "--workspace-root",
        workspace,
        "--expected-durable-approval",
        f"{approval_id}:{record_digest}",
        "--launch-session-id",
        launch_session_id,
        "--no-auto-start",
    ]


@dataclass(frozen=True, slots=True)
class LaunchResult:
    started_ns: int
    ended_ns: int
    zed_exit_code: int | None
    timed_out: bool
    tree_stopped: bool
    audit_event: dict[str, Any] | None
    interrupted: bool = False


@dataclass(frozen=True, slots=True)
class DatabaseLocation:
    main: Path
    wal: Path | None
    shm: Path | None


def _locate_zed_binding_database(profile_root: Path) -> DatabaseLocation:
    """Select the only closed Zed database with the thread-binding table."""
    root = profile_root.resolve(strict=True)
    matches: list[DatabaseLocation] = []
    for main in sorted(root.rglob("*.sqlite")):
        if not (main.is_file() or main.is_symlink()):
            continue
        wal = main.with_name(main.name + "-wal")
        shm = main.with_name(main.name + "-shm")
        sidecars = tuple(path if path.exists() or path.is_symlink() else None for path in (wal, shm))
        try:
            for path in (main, *sidecars):
                if path is None:
                    continue
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    raise HostError("database_outside_profile")
                if not resolved.is_file():
                    raise HostError("binding_database_unreadable")
            with _open_closed_database_copy(main, *sidecars) as connection:
                table = connection.execute("SELECT type FROM sqlite_schema WHERE name = 'sidebar_threads' COLLATE NOCASE").fetchone()
                if table is None:
                    continue
                if table != ("table",):
                    raise HostError("binding_database_schema_invalid")
                columns = {row[1].lower() for row in connection.execute("PRAGMA table_info(sidebar_threads)")}
                if not {"thread_id", "session_id"} <= columns:
                    raise HostError("binding_database_schema_invalid")
        except (OSError, sqlite3.Error) as exc:
            raise HostError("binding_database_unreadable") from exc
        matches.append(DatabaseLocation(main, wal, shm))

    if not matches:
        raise HostError("binding_database_missing")
    if len(matches) != 1:
        raise HostError("ambiguous_database_location")
    return matches[0]


class WorkspaceApprovalSession(Protocol):
    def approve_all(self) -> None: ...
    def verify(self, arm: str) -> LaunchApproval: ...
    def recover(self, *, processes_stopped: bool) -> bool: ...


@dataclass(frozen=True, slots=True)
class HostActions:
    source_facts: Callable[[Path], SourceObservation]
    normal_source_digest: Callable[[Path], str]
    base_module_bytes: Callable[[Path, str, str], bytes]
    zed_identity: Callable[[], ZedIdentity]
    prepare_source: Callable[[SourcePreparation], None]
    launch: Callable[[LaunchRequest], LaunchResult]
    approvals: Callable[[Path | None, Sequence[ApprovalWorkspace]], WorkspaceApprovalSession]
    interpreter: Path
    locate_database: Callable[[Path], DatabaseLocation]
    remove_tree: Callable[[Path], None]
    monotonic_ns: Callable[[], int]
    wall_now: Callable[[], str]


@dataclass(frozen=True, slots=True)
class CollectInputs:
    context: RunContext
    run_spec: contract.RunSpec
    fixture: contract.DescriptorFixture
    descriptor_fixture_sha256: str
    normal_source_root: Path
    scratch_parent: Path
    approval_control_dir: Path | None = None


def launch_ids_for(arm_id: str) -> tuple[str, str]:
    return contract.PROMPTED_LAUNCH_IDS if arm_id == contract.ARM_PROMPTED else contract.REOPEN_LAUNCH_IDS


class _Emitter:
    """Writes artifacts beneath the run directory and records one observation per transition."""

    def __init__(self, context: RunContext, actions: HostActions) -> None:
        self.context = context
        self.actions = actions
        self.run_dir = context.capture_root / context.run_id
        self.observations: list[Observation] = []
        self.artifacts: list[CapturedArtifact] = []
        self.checkpoint_pending = False

    def artifact(self, role: str, locator: str, payload: bytes | None, media_type: str) -> CapturedArtifact:
        path = self.run_dir.joinpath(*locator.split("/"))
        if payload is None:
            payload = path.read_bytes()
        else:
            if path.exists():
                raise HostError("artifact_exists")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(payload)
        item = CapturedArtifact(
            role=role, media_type=media_type, relative_locator=locator, sha256=contract.sha256_hex(payload), size_bytes=len(payload)
        )
        self.artifacts.append(item)
        return item

    def observe(self, kind: str, item: CapturedArtifact, arm_id: str = "", launch_id: str = "") -> None:
        self.observations.append(
            Observation(
                schema=OBSERVATION_SCHEMA,
                scenario_id=self.context.scenario_id,
                run_id=self.context.run_id,
                collector_id=COLLECTOR_ID,
                sequence=len(self.observations),
                monotonic_offset_ns=max(self.actions.monotonic_ns() - self.context.monotonic_origin_ns, 0),
                observed_at=self.actions.wall_now(),
                observation_kind=f"plan117_v5_{kind}",
                correlation=(("arm_id", arm_id), ("launch_id", launch_id)),
                artifact_role=item.role,
                artifact_sha256=item.sha256,
                reason_code=None,
            )
        )

    def document(self, kind: str, role: str, locator: str, body: dict[str, Any], arm_id: str = "", launch_id: str = "") -> None:
        payload = contract.canonical_json_bytes({"schema": ARTIFACT_SCHEMA, "kind": kind, **body})
        self.observe(kind, self.artifact(role, locator, payload, "application/json"), arm_id, launch_id)


def _preflight(inputs: CollectInputs, actions: HostActions, run_key: bytes) -> tuple[bytes, SourceObservation]:
    spec = inputs.run_spec
    if (
        spec.run_id != inputs.context.run_id
        or spec.evidence_kind != contract.EVIDENCE_KIND_GATE
        or spec.scenario_id != contract.SCENARIO_ID
        or inputs.context.scenario_id != spec.scenario_id
    ):
        raise HostError("run_spec_mismatch")
    if inputs.descriptor_fixture_sha256 != spec.descriptor_fixture_sha256 or LAUNCH_CONFIG_SHA256 != spec.launch_config_sha256:
        raise HostError("run_spec_mismatch")
    if tuple(sorted(contract.REQUIRED_MODULE_PATHS)) != spec.required_modules:
        raise HostError("run_spec_mismatch")
    if any(patch_sha256(kind, inputs.fixture) != spec.patch_sha256s[kind] for kind in contract.SOURCE_KINDS):
        raise HostError("patch_identity_mismatch")
    if private_root_commitments(inputs.context.capture_root, run_key) != dict(spec.private_root_commitments):
        raise HostError("private_root_commitment_mismatch")
    source = actions.source_facts(inputs.normal_source_root)
    if (source.actual_source_commit, source.actual_source_tree) != (spec.source_commit, spec.source_tree):
        raise HostError("source_commit_mismatch")
    if (source.tracked_diff_sha256, source.untracked_digest_sha256) != (_EMPTY, _EMPTY):
        raise HostError("source_dirty")
    normal_root = inputs.normal_source_root
    base_spec = actions.base_module_bytes(normal_root, spec.source_commit, contract.REQUIRED_MODULE_PATHS["optimus.acp.spec"])
    errors = actions.base_module_bytes(normal_root, spec.source_commit, contract.REQUIRED_MODULE_PATHS["optimus.acp.errors"])
    verify_census(inputs.fixture, base_spec.decode("utf-8"), errors_text=errors.decode("utf-8"))
    return base_spec, source


def _failure_code(exc: Exception) -> str:
    """A HostError's own fixed code, else host_action_failed: live probe errors (ProbeError is a RuntimeError) carry
    messages that can embed private paths, so no message ever reaches a record or the CLI."""
    return exc.code if isinstance(exc, HostError) and _LOWER_TOKEN.fullmatch(exc.code) else "host_action_failed"


def collect_current_client_gate(inputs: CollectInputs, actions: HostActions) -> CollectionBatch:
    context, spec = inputs.context, inputs.run_spec
    emit = _Emitter(context, actions)
    normal_root = Path(inputs.normal_source_root)
    run_root = Path(inputs.scratch_parent) / f"p117v5-{context.run_id}"
    try:
        # The key read and scratch allocation are filesystem calls too: their errors' messages carry private paths.
        base_spec, source = _preflight(inputs, actions, load_run_key(emit.run_dir))
        if run_root.exists():
            raise HostError("run_root_exists")
        run_root.mkdir()
    except HostError, contract.ContractError:
        raise
    except Exception as exc:
        raise HostError("host_action_failed") from exc
    try:
        emit.document(
            "run_start",
            "plan117_v5_run_start",
            "artifacts/plan117/run-start.json",
            {
                "run_id": context.run_id,
                "approval_id": spec.approval_id,
                "wall_started_at": actions.wall_now(),
                "monotonic_started_ns": actions.monotonic_ns(),
            },
        )
        emit.observe("path_key", emit.artifact("plan117_v5_path_key", PATH_KEY_LOCATOR, None, "application/json"))
        emit.document(
            "source",
            "plan117_v5_source",
            "artifacts/plan117/source.json",
            {
                "historical_pins": dict(contract.HISTORICAL_PINS),
                "approved_source_commit": spec.source_commit,
                "actual_source_commit": source.actual_source_commit,
                "actual_source_tree": source.actual_source_tree,
                "tracked_diff_sha256": source.tracked_diff_sha256,
                "untracked_digest_sha256": source.untracked_digest_sha256,
                "normal_source_sha256_before": actions.normal_source_digest(normal_root),
                "descriptor_fixture_sha256": inputs.descriptor_fixture_sha256,
                "launch_config_sha256": LAUNCH_CONFIG_SHA256,
                "budget_policy_sha256": spec.budget_policy_sha256,
            },
        )
        zed = actions.zed_identity()
        identities = [capture_path_identity("zed_executable", zed.executable, "file")]
        interpreter = actions.interpreter.resolve(strict=True)
        if identities[0]["sha256"] != zed.executable_sha256:
            raise HostError("zed_identity_mismatch")
        emit.document(
            "client",
            "plan117_v5_client",
            "artifacts/plan117/client.json",
            {
                "executable_sha256": zed.executable_sha256,
                "cli_version": zed.cli_version,
                "app_version": zed.app_version,
                "source_revision": zed.source_revision,
            },
        )
        identities += [
            capture_path_identity("capture_root", context.capture_root, "directory"),
            capture_path_identity("normal_source_root", normal_root, "directory"),
            capture_path_identity("run_root", run_root, "directory"),
        ]
        run_root_text = identities[-1]["canonical_path"]
        identities.append(capture_path_identity("interpreter", interpreter, "file"))
        if not all(are_disjoint(item["canonical_path"], run_root_text) for item in identities[1:3]):
            raise HostError("run_root_overlap")

        sources: dict[str, tuple[Path, Path, Path]] = {}
        records = []
        for kind in contract.SOURCE_KINDS:
            token = kind.replace(":", "-").replace("_", "-")
            source_root = run_root / "src" / token
            launcher = run_root / "build" / token / "launcher.py"
            report = run_root / "build" / token / "module-closure.json"
            source_root.mkdir(parents=True)
            actions.prepare_source(SourcePreparation(kind, source_root, launcher, report, normal_root, inputs.fixture, spec.source_commit))
            spec_bytes = source_root.joinpath("src", "optimus", "acp", "spec.py").read_bytes()
            if spec_bytes != render_isolated_spec(base_spec, kind, inputs.fixture):
                raise HostError("isolated_patch_mismatch")
            if launcher.read_bytes() != render_launcher_bytes(source_root, report):
                raise HostError("launcher_mismatch")
            sources[kind] = (source_root, launcher, report)
            identities += [
                capture_path_identity(f"isolated_source:{kind}", source_root, "directory"),
                capture_path_identity(f"launcher:{kind}", launcher, "file"),
            ]
            records.append(
                {
                    "source_kind": kind,
                    "root_role": f"isolated_source:{kind}",
                    "launcher_role": f"launcher:{kind}",
                    "launcher_sha256": contract.sha256_hex(launcher.read_bytes()),
                    "spec_sha256": contract.sha256_hex(spec_bytes),
                    "patch_sha256": patch_sha256(kind, inputs.fixture),
                }
            )
        emit.document("isolated_sources", "plan117_v5_isolated_sources", "artifacts/plan117/isolated-sources.json", {"sources": records})
        for arm_id in contract.ARM_IDS:
            for leaf in ("profile", "workspace"):
                directory = run_root / "arms" / arm_id / leaf
                directory.mkdir(parents=True)
                identities.append(capture_path_identity(f"{leaf}:{arm_id}", directory, "directory"))
        if not all(
            is_beneath(item["canonical_path"], run_root_text)
            for item in identities
            if item["role"].split(":")[0] in {"isolated_source", "launcher", "profile", "workspace"}
        ):
            raise HostError("root_escape")
    except Exception as exc:
        # Refused before any launch: leave no scratch behind (the run directory keeps what was recorded).
        try:
            actions.remove_tree(run_root)
        except OSError:
            pass
        if isinstance(exc, (HostError, contract.ContractError)):
            raise
        raise HostError("host_action_failed") from exc

    aborted = None
    workspace_approvals = None
    processes_stopped = True
    try:
        workspaces = [
            ApprovalWorkspace(arm, run_root / "arms" / arm / "workspace", sources[contract.source_kind_for_arm(arm)][0])
            for arm in contract.ARM_IDS
        ]
        workspace_approvals = actions.approvals(inputs.approval_control_dir, workspaces)
        workspace_approvals.approve_all()
        for arm_id in contract.ARM_IDS:
            for launch_id in launch_ids_for(arm_id):
                approval = workspace_approvals.verify(arm_id)
                _collect_launch(emit, actions, inputs.fixture, run_root, sources, arm_id, launch_id, identities, approval, interpreter)
    except (Exception, KeyboardInterrupt) as exc:
        code = "run_interrupted" if isinstance(exc, KeyboardInterrupt) else _failure_code(exc)
        processes_stopped = code != "zed_tree_unconfirmed"
        aborted = {"reason_code": code, "stage": "launch"}
    finally:
        try:
            recovered = workspace_approvals is None or workspace_approvals.recover(processes_stopped=processes_stopped)
        except Exception, KeyboardInterrupt:
            recovered = False

    def tail_record(kind: str, body: dict[str, Any]) -> None:
        try:
            emit.document(kind, f"plan117_v5_{kind}", f"artifacts/plan117/{kind.replace('_', '-')}.json", body)
        except OSError:
            # An unstorable record is absent from the batch, so derivation is INVALID (a captured STOP still wins);
            # cleanup and the remaining records still follow, and the storage error's message never escapes.
            pass

    try:
        tail_record(
            "path_custody",
            {"captured_monotonic_ns": actions.monotonic_ns(), "identities": sorted(identities, key=lambda item: item["role"])},
        )
        try:
            restored: str | None = actions.normal_source_digest(normal_root)
        except Exception as exc:
            # Never claim a restoration that was not observed; cleanup and the captured evidence still follow.
            restored = None
            aborted = aborted or {"reason_code": _failure_code(exc), "stage": "restoration"}
        tail_record("restoration", {"normal_source_sha256_after": restored})
    finally:
        started = actions.monotonic_ns()
        removed = False
        if recovered and not emit.checkpoint_pending:
            try:
                actions.remove_tree(run_root)
                removed = True
            except OSError:
                pass
    tail_record(
        "cleanup",
        {
            "started_monotonic_ns": started,
            "ended_monotonic_ns": actions.monotonic_ns(),
            "targets": [{"role": "run_root", "removed": removed, "absent_after": not run_root.exists()}],
        },
    )
    tail_record("run_end", {"wall_ended_at": actions.wall_now(), "monotonic_ended_ns": actions.monotonic_ns(), "aborted": aborted})
    return CollectionBatch(
        collector_id=COLLECTOR_ID, contract_version=CONTRACT_VERSION, observations=tuple(emit.observations), artifacts=tuple(emit.artifacts)
    )


def _collect_launch(
    emit: _Emitter,
    actions: HostActions,
    fixture: contract.DescriptorFixture,
    run_root: Path,
    sources: dict[str, tuple[Path, Path, Path]],
    arm_id: str,
    launch_id: str,
    identities: list[dict[str, Any]],
    approval: LaunchApproval,
    interpreter: Path,
) -> None:
    kind = contract.source_kind_for_arm(arm_id)
    source_root, launcher, report = sources[kind]
    report.unlink(missing_ok=True)
    profile = run_root / "arms" / arm_id / "profile"
    relay_dir = run_root / "relay" / arm_id / launch_id
    request = LaunchRequest(
        arm_id,
        launch_id,
        kind,
        source_root,
        launcher,
        report,
        profile,
        run_root / "arms" / arm_id / "workspace",
        relay_dir,
        fixture,
        approval,
        f"sess_{secrets.token_hex(12)}",
        interpreter,
    )
    base = f"artifacts/plan117/arms/{arm_id}/{launch_id}"
    try:
        result = actions.launch(request)
        if not result.tree_stopped:
            raise HostError("zed_tree_unconfirmed")
    except (Exception, KeyboardInterrupt) as exc:
        if isinstance(exc, HostError) and exc.code != "zed_tree_unconfirmed":
            raise

        # Keep the private root and capture any readable relay prefix for STOP diagnosis.
        emit.checkpoint_pending = True
        try:
            for name in _RELAY_FILES:
                path = relay_dir / name
                try:
                    if path.is_file():
                        with path.open("rb") as stream:
                            payload = stream.read(os.fstat(stream.fileno()).st_size)
                        emit.artifact(
                            f"plan117_v5_relay:{arm_id}:{launch_id}:{name}", f"{base}/relay/{name}", payload, "application/octet-stream"
                        )
                except OSError, HostError:
                    continue
        except (Exception, KeyboardInterrupt) as capture_error:
            # A secondary capture failure cannot authorize approval recovery.
            raise HostError("zed_tree_unconfirmed") from capture_error
        if isinstance(exc, HostError):
            raise
        raise HostError("zed_tree_unconfirmed") from exc

    # The private profile may be the only copy until the checkpoint is recorded.
    emit.checkpoint_pending = True
    for name in _RELAY_FILES:
        path = relay_dir / name
        emit.artifact(
            f"plan117_v5_relay:{arm_id}:{launch_id}:{name}",
            f"{base}/relay/{name}",
            path.read_bytes() if path.is_file() else b"",
            "application/octet-stream",
        )
    emit.artifact(
        f"plan117_v5_closure:{arm_id}:{launch_id}",
        f"{base}/module-closure.json",
        report.read_bytes() if report.is_file() else b"",
        "application/json",
    )
    emit.document(
        "launch",
        f"plan117_v5_launch:{arm_id}:{launch_id}",
        f"{base}/launch.json",
        {
            "arm_id": arm_id,
            "launch_id": launch_id,
            "source_kind": kind,
            "started_ns": result.started_ns,
            "ended_ns": result.ended_ns,
            "zed_exit_code": result.zed_exit_code,
            "timed_out": result.timed_out,
            "approval_id": approval.approval_id,
            "record_digest": approval.record_digest,
            "workspace_digest": approval.workspace_digest,
            "launch_session_id": request.launch_session_id,
            "audit_event": result.audit_event,
        },
        arm_id,
        launch_id,
    )
    label = f"after_{launch_id}"
    location = actions.locate_database(profile)
    role = f"database:{arm_id}:{label}"
    main = capture_path_identity(role, location.main, "file")
    profile_text = next(item["canonical_path"] for item in identities if item["role"] == f"profile:{arm_id}")
    if not is_beneath(main["canonical_path"], profile_text):
        raise HostError("database_outside_profile")
    identities.append(main)
    db_base = f"artifacts/plan117/arms/{arm_id}/{label}/db"
    emit.artifact(f"plan117_v5_db:{arm_id}:{label}:main", f"{db_base}/db.sqlite", location.main.read_bytes(), "application/vnd.sqlite3")
    presence = {"main": True}
    for file_role, sidecar in (("wal", location.wal), ("shm", location.shm)):
        presence[file_role] = sidecar is not None and sidecar.is_file()
        if sidecar is not None and presence[file_role]:
            identities.append(capture_path_identity(f"{role}:{file_role}", sidecar, "file"))
            emit.artifact(
                f"plan117_v5_db:{arm_id}:{label}:{file_role}",
                f"{db_base}/db.sqlite-{file_role}",
                sidecar.read_bytes(),
                "application/octet-stream",
            )
    emit.document(
        "checkpoint",
        f"plan117_v5_checkpoint:{arm_id}:{label}",
        f"artifacts/plan117/arms/{arm_id}/{label}/checkpoint.json",
        {"arm_id": arm_id, "label": label, "copied_monotonic_ns": actions.monotonic_ns(), "presence": presence},
        arm_id,
        launch_id,
    )
    emit.checkpoint_pending = False
    if result.interrupted:
        raise HostError("run_interrupted")
    if not _matches_audit_event(result.audit_event, approval.approval_id, approval.workspace_digest, request.launch_session_id):
        raise HostError("launch_authorization_unverified")
    if result.timed_out:
        raise HostError("zed_shutdown_forced")


# --------------------------------------------------------------------------- raw manifest derivation
#
# Rebuilt from the verified batch alone: every artifact is rehashed against its CapturedArtifact record and a
# mismatch is recorded as a custody failure (never silently trusted); wire facts are re-derived from relay
# bytes, closure from the launcher report, bindings from closed database copies, paths from capture-time custody.

_HEAD_KINDS = ("run_start", "path_key", "source", "client", "isolated_sources")
_TAIL_KINDS = ("path_custody", "restoration", "cleanup", "run_end")


def _expected_transitions() -> list[tuple[str, str, str]]:
    tokens = [(kind, "", "") for kind in _HEAD_KINDS]
    for arm_id in contract.ARM_IDS:
        for launch_id in launch_ids_for(arm_id):
            tokens += [("launch", arm_id, launch_id), ("checkpoint", arm_id, launch_id)]
    return tokens


def _transitions_valid(batch: CollectionBatch, aborted: bool) -> bool:
    tokens = []
    previous = -1
    for position, observation in enumerate(batch.observations):
        if observation.sequence != position or observation.monotonic_offset_ns < previous or observation.collector_id != COLLECTOR_ID:
            return False
        previous = observation.monotonic_offset_ns
        correlation = dict(observation.correlation)
        tokens.append(
            (observation.observation_kind.removeprefix("plan117_v5_"), correlation.get("arm_id", ""), correlation.get("launch_id", ""))
        )
    tail = [(kind, "", "") for kind in _TAIL_KINDS]
    body = tokens[: len(tokens) - len(tail)]
    if tokens[len(body) :] != tail:
        return False
    expected = _expected_transitions()
    return body == expected[: len(body)] and len(body) >= len(_HEAD_KINDS) if aborted else body == expected


class _Artifacts:
    def __init__(self, run_dir: Path, batch: CollectionBatch, failures: list[str]) -> None:
        self.run_dir, self.failures = run_dir, failures
        self.by_role: dict[str, CapturedArtifact] = {}
        for item in batch.artifacts:
            if item.role in self.by_role:
                failures.append("artifact_role_duplicate")
            self.by_role[item.role] = item

    def bytes(self, role: str) -> bytes | None:
        item = self.by_role.get(role)
        if item is None:
            return None
        parts = item.relative_locator.split("/")
        path = self.run_dir.joinpath(*parts)
        if any(part in {"", ".", ".."} for part in parts) or not path.resolve().is_relative_to(self.run_dir.resolve()):
            self.failures.append("artifact_locator_invalid")
            return None
        if not path.is_file():
            self.failures.append("artifact_missing")
            return None
        try:
            payload = path.read_bytes()
        except OSError:
            self.failures.append("artifact_unreadable")
            return None
        if contract.sha256_hex(payload) != item.sha256 or len(payload) != item.size_bytes:
            self.failures.append("artifact_digest_mismatch")
        return payload

    def document(self, role: str, kind: str, keys: tuple[str, ...]) -> dict[str, Any]:
        """A collector JSON artifact, or all-null fields plus a recorded custody failure. Never raises, so a broken
        unrelated artifact cannot stop derivation before captured relay/database signals reach the STOP scan."""
        payload = self.bytes(role)
        try:
            document = contract.strict_json_loads(payload if payload is not None else b"")
        except contract.ContractError:
            document = None
        if (
            type(document) is not dict
            or set(document) != {"schema", "kind", *keys}
            or (document.get("schema"), document.get("kind")) != (ARTIFACT_SCHEMA, kind)
        ):
            self.failures.append("artifact_malformed")
            return {"schema": None, "kind": None, **dict.fromkeys(keys)}
        return document


_SOURCE_DOC_KEYS = (
    "historical_pins",
    "approved_source_commit",
    "actual_source_commit",
    "actual_source_tree",
    "tracked_diff_sha256",
    "untracked_digest_sha256",
    "normal_source_sha256_before",
    "descriptor_fixture_sha256",
    "launch_config_sha256",
    "budget_policy_sha256",
)


def derive_raw_document(
    context: RunContext, batches: Sequence[CollectionBatch], *, provisional_sha256: str | None, ingress_failures: Sequence[str] = ()
) -> dict[str, Any]:
    if len(batches) != 1 or batches[0].collector_id != COLLECTOR_ID:
        raise HostError("collector_batch_mismatch")
    batch = batches[0]
    run_dir = context.capture_root / context.run_id
    failures: list[str] = list(ingress_failures)
    art = _Artifacts(run_dir, batch, failures)
    start = art.document("plan117_v5_run_start", "run_start", ("run_id", "approval_id", "wall_started_at", "monotonic_started_ns"))
    end = art.document("plan117_v5_run_end", "run_end", ("wall_ended_at", "monotonic_ended_ns", "aborted"))
    if start["run_id"] != context.run_id:
        failures.append("run_start_mismatch")
    if not _transitions_valid(batch, end["aborted"] is not None):
        failures.append("transition_chronology_invalid")
    run_key: bytes | None = None
    if art.bytes("plan117_v5_path_key") is None:
        failures.append("run_key_missing")
    else:
        try:
            run_key = load_run_key(run_dir)
        except HostError:
            failures.append("run_key_invalid")
    source = art.document("plan117_v5_source", "source", _SOURCE_DOC_KEYS)
    restoration = art.document("plan117_v5_restoration", "restoration", ("normal_source_sha256_after",))
    client = art.document("plan117_v5_client", "client", ("executable_sha256", "cli_version", "app_version", "source_revision"))
    isolated = art.document("plan117_v5_isolated_sources", "isolated_sources", ("sources",))
    custody = art.document("plan117_v5_path_custody", "path_custody", ("captured_monotonic_ns", "identities"))
    cleanup = art.document("plan117_v5_cleanup", "cleanup", ("started_monotonic_ns", "ended_monotonic_ns", "targets"))
    identities = custody["identities"] if type(custody["identities"]) is list else []
    roots = {
        item["role"]: item["canonical_path"]
        for item in identities
        if type(item) is dict and type(item.get("role")) is str and type(item.get("canonical_path")) is str
    }
    if len(roots) != len(identities):
        failures.append("path_custody_malformed")
    arms = []
    for arm_id in contract.ARM_IDS:
        launches, checkpoints = [], []
        for launch_id in launch_ids_for(arm_id):
            launch_key = f"{arm_id}:{launch_id}"
            checkpoint_key = f"{arm_id}:after_{launch_id}"
            # A missing record affects custody, but must not hide independently captured payloads.
            if (
                f"plan117_v5_launch:{launch_key}" in art.by_role
                or f"plan117_v5_closure:{launch_key}" in art.by_role
                or any(f"plan117_v5_relay:{launch_key}:{name}" in art.by_role for name in _RELAY_FILES)
            ):
                launches.append(_derive_launch(art, arm_id, launch_id, roots))
            if f"plan117_v5_checkpoint:{checkpoint_key}" in art.by_role or any(
                f"plan117_v5_db:{checkpoint_key}:{role}" in art.by_role for role in ("main", "wal", "shm")
            ):
                checkpoints.append(_derive_checkpoint(art, arm_id, launch_id))
        if launches or checkpoints:
            arms.append(
                {
                    "arm_id": arm_id,
                    "profile_role": f"profile:{arm_id}",
                    "workspace_role": f"workspace:{arm_id}",
                    "launches": launches,
                    "checkpoints": checkpoints,
                }
            )
    bundle = json.loads((run_dir / "raw-bundle.json").read_text(encoding="utf-8"))
    return {
        "schema": contract.RAW_SCHEMA,
        "evidence_kind": contract.EVIDENCE_KIND_GATE,
        "scenario_id": context.scenario_id,
        "scenario_sha256": context.scenario_sha256,
        "run_id": context.run_id,
        "approval_id": start["approval_id"],
        "raw_bundle_sha256": bundle["bundle_sha256"],
        "provisional_classification_sha256": provisional_sha256,
        "aborted": end["aborted"],
        "custody_failures": sorted(set(failures)),
        "run_window": {
            "wall_started_at": start["wall_started_at"],
            "wall_ended_at": end["wall_ended_at"],
            "monotonic_started_ns": start["monotonic_started_ns"],
            "monotonic_ended_ns": end["monotonic_ended_ns"],
        },
        "source": {
            **{key: source[key] for key in _SOURCE_DOC_KEYS},
            "normal_source_sha256_after": restoration["normal_source_sha256_after"],
        },
        "client": {
            "executable_role": "zed_executable",
            **{key: client[key] for key in ("executable_sha256", "cli_version", "app_version", "source_revision")},
        },
        "isolated_sources": isolated["sources"],
        "path_identities": custody["identities"],
        "path_commitment_key_hex": None if run_key is None else run_key.hex(),
        "arms": arms,
        "custody": {
            "path_custody_monotonic_ns": custody["captured_monotonic_ns"],
            "cleanup": {key: cleanup[key] for key in ("started_monotonic_ns", "ended_monotonic_ns", "targets")},
        },
    }


def _matches_audit_event(event: Any, approval_id: Any, workspace_digest: Any, session: Any) -> bool:
    return (
        type(event) is dict
        and type(approval_id) is str
        and re.fullmatch(r"appr_[0-9a-f]{24}", approval_id) is not None
        and type(workspace_digest) is str
        and _HEX64.fullmatch(workspace_digest) is not None
        and type(session) is str
        and re.fullmatch(r"sess_[0-9a-f]{24}", session) is not None
        and event.get("event_type") == "authorization"
        and event.get("final_reason_code") == "AUTHORIZED"
        and event.get("approval_mode") == "durable"
        and event.get("approval_migration_disposition") == "none"
        and (event.get("approval_id"), event.get("workspace_digest"), event.get("launch_session_id"))
        == (approval_id, workspace_digest, session)
    )


def _verify_launch_argv(art: _Artifacts, record: dict[str, Any], arm_id: str, launch_id: str, roots: dict[Any, Any]) -> None:
    identifier = record["approval_id"]
    digest = record["record_digest"]
    workspace_digest = record["workspace_digest"]
    session = record["launch_session_id"]
    if not _matches_audit_event(record["audit_event"], identifier, workspace_digest, session):
        art.failures.append("launch_authorization_unverified")
    try:
        interpreter = roots["interpreter"]
        launcher = roots[f"launcher:{record['source_kind']}"]
        workspace = roots[f"workspace:{arm_id}"]
        if not all(type(value) is str for value in (interpreter, launcher, workspace, identifier, digest, session)) or not _HEX64.fullmatch(
            digest
        ):
            raise ValueError
        payload = art.bytes(f"plan117_v5_relay:{arm_id}:{launch_id}:relay-summary.json")
        observed = contract.strict_json_loads(payload or b"{}")["child_argv"]
        expected = expected_child_argv(interpreter, launcher, workspace, identifier, digest, session)
        if len(observed) != len(expected):
            raise ValueError
        for index in (0, 2, 4):
            observed[index] = _canonical_text(observed[index])
        if observed != expected:
            raise ValueError
    except ValueError, TypeError, KeyError, contract.ContractError:
        art.failures.append("launch_argv_mismatch")


def _derive_launch(art: _Artifacts, arm_id: str, launch_id: str, roots: dict[Any, Any]) -> dict[str, Any]:
    record = art.document(
        f"plan117_v5_launch:{arm_id}:{launch_id}",
        "launch",
        (
            "arm_id",
            "launch_id",
            "source_kind",
            "started_ns",
            "ended_ns",
            "zed_exit_code",
            "timed_out",
            "approval_id",
            "record_digest",
            "workspace_digest",
            "launch_session_id",
            "audit_event",
        ),
    )
    _verify_launch_argv(art, record, arm_id, launch_id, roots)
    if (record["arm_id"], record["launch_id"]) != (arm_id, launch_id):
        art.failures.append("launch_record_mismatch")
    payloads = {
        name: payload for name in _RELAY_FILES if (payload := art.bytes(f"plan117_v5_relay:{arm_id}:{launch_id}:{name}")) is not None
    }
    try:
        with tempfile.TemporaryDirectory(prefix="p117v5-relay-") as scratch:
            for name, payload in payloads.items():
                if payload:
                    (Path(scratch) / name).write_bytes(payload)
            relay_valid = _relay_capture_valid(Path(scratch))
    except OSError:
        art.failures.append("relay_scratch_io_failed")
        relay_valid = False
    # Verify through the relay checker, then derive STOP inputs from the retained bytes.
    wire = _derive_wire_payloads(payloads, relay_valid=relay_valid)
    if not wire.relay_valid:
        art.failures.append("relay_capture_invalid")
    closure = None
    closure_payload = art.bytes(f"plan117_v5_closure:{arm_id}:{launch_id}")
    root_text = roots.get(f"isolated_source:{record['source_kind']}")
    if closure_payload and type(root_text) is str:
        try:
            closure = parse_closure_report(closure_payload, source_root_canonical=root_text)
        except contract.ContractError:
            art.failures.append("module_closure_malformed")
    if record["timed_out"] is True:
        mechanism = "forced_kill"
    elif record["timed_out"] is False and wire.relay_valid and wire.stdin_eof:
        mechanism = "clean_eof"
    else:
        mechanism = "unknown"
    events = wire.events
    requests = [e for e in events if e["kind"] == "request" and e["direction"] == "zed_to_agent"]
    return {
        "launch_id": launch_id,
        "source_kind": record["source_kind"],
        "monotonic_started_ns": record["started_ns"],
        "monotonic_ended_ns": record["ended_ns"],
        "module_closure": closure,
        "initialize": wire.initialize,
        "wire": events,
        "counts": {
            "initialize": sum(e["method"] == "initialize" for e in requests),
            "session_new": sum(e["method"] == "session/new" for e in requests),
            "session_load": sum(e["method"] == "session/load" for e in requests),
            "session_prompt": sum(e["method"] == "session/prompt" for e in requests),
            "session_update": sum(
                e["kind"] == "notification" and e["direction"] == "agent_to_zed" and e["method"] == "session/update" for e in events
            ),
        },
        "undecodable_bytes": wire.undecodable,
        "shutdown": {
            "mechanism": mechanism,
            "agent_stdin_eof": wire.stdin_eof,
            "child_exit_code": wire.child_exit_code,
            "zed_exit_code": record["zed_exit_code"],
        },
    }


def _derive_checkpoint(art: _Artifacts, arm_id: str, launch_id: str) -> dict[str, Any]:
    label = f"after_{launch_id}"
    record = art.document(f"plan117_v5_checkpoint:{arm_id}:{label}", "checkpoint", ("arm_id", "label", "copied_monotonic_ns", "presence"))
    presence_known = type(record["presence"]) is dict
    presence = record["presence"] if presence_known else {}
    files, payloads = [], {}
    for file_role in ("main", "shm", "wal"):
        role = f"plan117_v5_db:{arm_id}:{label}:{file_role}"
        # Presence is derived from what was captured; the record's metadata can be wrong but cannot hide a copy.
        captured = role in art.by_role
        if not presence_known or (presence.get(file_role) is True) != captured:
            art.failures.append("checkpoint_presence_mismatch")
        payload = art.bytes(role) if captured else None
        if payload is not None:
            payloads[file_role] = payload
        files.append(
            {
                "file_role": file_role,
                "presence": "present" if payload is not None else "absent",
                "path_role": None
                if payload is None
                else (f"database:{arm_id}:{label}" if file_role == "main" else f"database:{arm_id}:{label}:{file_role}"),
                "copy_sha256": _EMPTY if payload is None else contract.sha256_hex(payload),
            }
        )

    binding = DatabaseBinding(False, None, None)
    if "main" in payloads:
        try:
            with tempfile.TemporaryDirectory(prefix="p117v5-dbcopy-") as scratch:
                copies = {file_role: Path(scratch) / f"db.sqlite-{file_role}" for file_role in payloads}
                for file_role, payload in payloads.items():
                    copies[file_role].write_bytes(payload)
                binding = read_database_binding(copies["main"], copies.get("wal"), copies.get("shm"))
        except OSError:
            art.failures.append("checkpoint_copy_unreadable")
    if binding.cleanup_failed:
        art.failures.append("checkpoint_copy_cleanup_failed")
    return {
        "label": label,
        "copied_monotonic_ns": record["copied_monotonic_ns"],
        "files": files,
        "readable": binding.readable,
        "thread_id": binding.thread_id,
        "session_binding": binding.session_binding,
        "closed_copy": True,
    }


# --------------------------------------------------------------------------- two-phase redaction
#
# This completes the redaction emission candidate 6208177 deferred. Phase 1 (no receipt) stages the sanitized
# manifest and redaction report for private review and writes the private raw manifest and path mapping
# beside the raw bundle. Phase 2 recomputes everything, requires byte-equal staged derivatives and an
# accepting receipt bound to every hash, then promotes manifest, report and attestation in one rename.
# Promotion is about privacy eligibility, not the verdict: STOP and INVALID evidence is promotable too.

RAW_MANIFEST_LOCATOR = "private/raw-manifest.json"
MAPPING_LOCATOR = "private/path-mapping.json"
SANITIZED_NAME = "manifest.json"
REPORT_NAME = "redaction-report.json"
ATTESTATION_NAME = "redaction-attestation.json"


@dataclass(frozen=True, slots=True)
class StagedRedaction:
    status: str
    gate: contract.GateVerificationResult
    raw: contract.Plan117RawManifest | None
    raw_manifest_sha256: str | None
    mapping_sha256: str | None
    sanitized_bytes: bytes | None
    report_bytes: bytes | None


def _write_once(path: Path, payload: bytes) -> None:
    """Write an immutable record; an existing one must already hold exactly these bytes."""
    if path.exists():
        if path.read_bytes() != payload:
            raise HostError("immutable_mismatch")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f"{path.name}.partial-{secrets.token_hex(8)}")
    partial.write_bytes(payload)
    os.replace(partial, path)


_BUNDLE_KEYS = ("schema", "complete", "scenario_id", "run_id", "scenario_sha256", "batches", "bundle_sha256")
_BATCH_KEYS = ("collector_id", "contract_version", "observations", "artifacts")
_OBSERVATION_KEYS = (
    "schema",
    "scenario_id",
    "run_id",
    "collector_id",
    "sequence",
    "monotonic_offset_ns",
    "observed_at",
    "observation_kind",
    "correlation",
    "artifact_role",
    "artifact_sha256",
    "reason_code",
)
_ARTIFACT_KEYS = ("role", "media_type", "relative_locator", "sha256", "size_bytes")
_LOCATOR = re.compile(r"^(?!/)(?!.*(?:^|/)\.\.(?:/|$))[A-Za-z0-9._/-]+$")


_LOADER_ENVELOPE_CODES = frozenset(
    {
        "relative_path_rejected",
        "partial_stage",
        "bundle_missing",
        "invalid_json",
        "unknown_schema",
        "foreign_run_id",
        "foreign_scenario_id",
        "digest_mismatch",
    }
)


def strict_bundle_ingress(context: RunContext) -> tuple[tuple[str, ...], tuple[CollectionBatch, ...] | None]:
    """Closed-schema check of the raw bundle bytes BEFORE the shared loader's int()/str() normalization.

    Returns fixed codes (empty when clean) and, only when the outer envelope verifies on its own (schema, completeness,
    run, scenario, scenario digest, bundle digest), batches built from the exactly-typed KNOWN fields of items bound to
    this run. Unknown keys and malformed containers are recorded; an item with an invalid known field is dropped and
    recorded. Never raises, never reads an artifact: a violation stays a custody failure while
    derivation continues, so malformed or foreign metadata can neither be accepted nor hide an independently captured STOP.
    """
    run_dir = context.capture_root / context.run_id
    codes: set[str] = set()

    def bad() -> None:
        codes.add("raw_bundle_ingress_invalid")

    def text(value: Any) -> bool:
        return type(value) is str

    def count(value: Any) -> bool:
        return type(value) is int and value >= 0

    try:
        payload = (run_dir / "raw-bundle.json").read_bytes()
        document = json.loads(payload)
    except OSError, ValueError:
        return ("raw_bundle_ingress_invalid",), None
    try:
        contract.strict_json_loads(payload)
    except contract.ContractError:
        bad()
    envelope = {key: value for key, value in document.items() if key != "bundle_sha256"} if type(document) is dict else {}
    if (
        not envelope
        or "bundle_sha256" not in document
        or document.get("complete") is not True
        or type(document.get("batches")) is not list
        or (document.get("schema"), document.get("run_id"), document.get("scenario_id"), document.get("scenario_sha256"))
        != (RAW_BUNDLE_SCHEMA, context.run_id, context.scenario_id, context.scenario_sha256)
        or document["bundle_sha256"] != _payload_sha256(envelope)
    ):
        return ("raw_bundle_ingress_invalid",), None
    if set(document) != set(_BUNDLE_KEYS):
        bad()
    batches = []
    for batch in document["batches"]:
        # Attribution needs only the batch identity; each container and item is then judged on its own, so malformed
        # observation metadata or an unknown key is recorded without erasing an otherwise valid artifact binding.
        if type(batch) is not dict or not text(batch.get("collector_id")) or not text(batch.get("contract_version")):
            bad()
            continue
        if set(batch) != set(_BATCH_KEYS):
            bad()
        if batch["contract_version"] != CONTRACT_VERSION:
            codes.add("raw_bundle_identity_mismatch")
        containers: dict[str, Any] = {}
        for key in ("observations", "artifacts"):
            containers[key] = batch.get(key)
            if type(containers[key]) is not list:
                bad()
                containers[key] = []
        observations, artifacts = [], []
        for observation in containers["observations"]:
            if type(observation) is not dict or not set(_OBSERVATION_KEYS) <= set(observation):
                bad()
                continue
            if set(observation) != set(_OBSERVATION_KEYS):
                bad()
            correlation = observation["correlation"]
            if not (
                all(
                    text(observation[key]) for key in ("schema", "scenario_id", "run_id", "collector_id", "observed_at", "observation_kind")
                )
                and count(observation["sequence"])
                and count(observation["monotonic_offset_ns"])
                and all(observation[key] is None or text(observation[key]) for key in ("artifact_role", "artifact_sha256", "reason_code"))
                and type(correlation) is list
                and all(type(pair) is list and len(pair) == 2 and text(pair[0]) and text(pair[1]) for pair in correlation)
            ):
                bad()
                continue
            if (observation["schema"], observation["run_id"], observation["scenario_id"]) != (
                OBSERVATION_SCHEMA,
                context.run_id,
                context.scenario_id,
            ):
                codes.add("raw_bundle_identity_mismatch")
                continue
            observations.append(
                Observation(
                    **{key: observation[key] for key in _OBSERVATION_KEYS if key != "correlation"},
                    correlation=tuple((key, value) for key, value in correlation),
                )
            )
        for artifact in containers["artifacts"]:
            if type(artifact) is not dict or not set(_ARTIFACT_KEYS) <= set(artifact):
                bad()
                continue
            if set(artifact) != set(_ARTIFACT_KEYS):
                bad()
            locator = artifact["relative_locator"]
            if not (
                text(locator)
                and _LOCATOR.fullmatch(locator)
                and "\\" not in locator
                and run_dir.joinpath(*locator.split("/")).resolve().is_relative_to(run_dir.resolve())
            ):
                codes.add("artifact_locator_invalid")
                continue
            if not (
                text(artifact["role"])
                and text(artifact["media_type"])
                and text(artifact["sha256"])
                and _HEX64.fullmatch(artifact["sha256"])
                and count(artifact["size_bytes"])
            ):
                bad()
                continue
            artifacts.append(CapturedArtifact(**{key: artifact[key] for key in _ARTIFACT_KEYS}))
        batches.append(
            CollectionBatch(
                collector_id=batch["collector_id"],
                contract_version=batch["contract_version"],
                observations=tuple(observations),
                artifacts=tuple(artifacts),
            )
        )
    return tuple(sorted(codes)), tuple(batches)


def compute_redaction(context: RunContext, *, identity_tokens: Sequence[str]) -> StagedRedaction:
    """Deterministic raw -> sanitized -> report from the verified bundle; writes only the private records."""
    run_dir = context.capture_root / context.run_id
    ingress, batches = strict_bundle_ingress(context)
    try:
        load_verified_raw_bundle(context=context, bundle_path=run_dir / "raw-bundle.json")
    except (TypeError, KeyError, ValueError) as exc:
        # The shared loader's envelope verdict stands; past a verified envelope only its per-item conversion can fail,
        # which ingress already recorded. Fixed codes only: a conversion message would echo the malformed value.
        code = (
            exc.args[0]
            if type(exc) is ValueError and exc.args and isinstance(exc.args[0], str) and exc.args[0] in _LOADER_ENVELOPE_CODES
            else None
        )
        if code is not None or batches is None:
            raise HostError(code or "bundle_invalid") from None
    if batches is None:
        raise HostError("bundle_invalid")
    provisional = run_dir / "provisional-result.json"
    provisional_sha256 = None
    provisional_failure = "provisional_missing"
    try:
        if provisional.is_file():
            provisional_sha256 = contract.sha256_hex(provisional.read_bytes())
    except FileNotFoundError:
        pass
    except OSError:
        provisional_failure = "provisional_unreadable"
    raw_document = derive_raw_document(context, batches, provisional_sha256=provisional_sha256, ingress_failures=ingress)
    if provisional_sha256 is None:
        custody_hit = contract.GateHit(contract.GateReason.CUSTODY_ARTIFACT_FAILURE, provisional_failure)
        gate = contract.reduce_document(raw_document, layer="raw", extra_hits=(custody_hit,))
        if gate.disposition is not contract.GateDisposition.ZERO_ENTRY_REACHABLE_STOP:
            raise HostError(provisional_failure)
        return StagedRedaction("underivable", gate, None, None, None, None, None)
    gate = contract.reduce_document(raw_document, layer="raw")
    try:
        raw = contract.parse_raw_manifest(raw_document)
    except contract.ContractError:
        return StagedRedaction("underivable", gate, None, None, None, None, None)
    raw_bytes = contract.canonical_json_bytes(raw_document)
    sanitized, mapping = contract.derive_sanitized_manifest(raw)
    sanitized_bytes = contract.canonical_json_bytes(sanitized)
    mapping_bytes = contract.canonical_json_bytes(mapping)
    mapping_binding = contract.commit_private_mapping(mapping_bytes, raw.run_key)
    violations = list(
        contract.find_privacy_violations(
            sanitized, forbidden_strings=contract.private_forbidden_strings(raw), identity_tokens=identity_tokens
        )
    )
    if contract.reduce_document(sanitized, layer="sanitized") != gate:
        violations.append("layer_disagreement")
    report = contract.build_redaction_report(
        raw=raw,
        raw_manifest_sha256=contract.sha256_hex(raw_bytes),
        sanitized_bytes=sanitized_bytes,
        gate=gate,
        privacy_violations=violations,
    )
    _write_once(run_dir.joinpath(*RAW_MANIFEST_LOCATOR.split("/")), raw_bytes)
    _write_once(run_dir.joinpath(*MAPPING_LOCATOR.split("/")), mapping_bytes)
    return StagedRedaction(
        "quarantined" if violations else "awaiting_review",
        gate,
        raw,
        contract.sha256_hex(raw_bytes),
        mapping_binding,
        sanitized_bytes,
        contract.canonical_json_bytes(report),
    )


def stage_redaction(context: RunContext, *, staging_root: Path, quarantine_root: Path, identity_tokens: Sequence[str]) -> StagedRedaction:
    """Phase 1: stage eligible derivatives for private review (or quarantine them); promote nothing."""
    staged = compute_redaction(context, identity_tokens=identity_tokens)
    if staged.sanitized_bytes is not None and staged.report_bytes is not None:
        target = (quarantine_root if staged.status == "quarantined" else staging_root) / context.run_id
        _write_once(target / SANITIZED_NAME, staged.sanitized_bytes)
        _write_once(target / REPORT_NAME, staged.report_bytes)
    return staged


def _publish_promotion(partial: Path, final: Path) -> None:
    if os.name != "nt":
        os.replace(partial, final)
        return

    # A held child can make the Windows directory rename report access denied or a sharing violation.
    for delay in (0.05, 0.2, None):
        try:
            os.rename(partial, final)
        except FileExistsError:
            raise HostError("promoted_run_exists") from None
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
        else:
            return


class PromotionStop(HostError):
    """A captured STOP from evidence that cannot be promoted."""

    def __init__(self, gate: contract.GateVerificationResult) -> None:
        super().__init__("redaction_not_eligible")
        self.gate = gate


def promote_with_receipt(
    context: RunContext, *, staging_root: Path, sanitized_root: Path, receipt_path: Path, identity_tokens: Sequence[str]
) -> Path:
    """Phase 2: recompute, require the staged bytes and an accepting bound receipt, then promote atomically."""
    staged = compute_redaction(context, identity_tokens=identity_tokens)
    raw = staged.raw
    if staged.status != "awaiting_review" or raw is None or staged.sanitized_bytes is None or staged.report_bytes is None:
        if staged.gate.disposition is contract.GateDisposition.ZERO_ENTRY_REACHABLE_STOP:
            raise PromotionStop(staged.gate)
        raise HostError("redaction_not_eligible")
    for name, payload in ((SANITIZED_NAME, staged.sanitized_bytes), (REPORT_NAME, staged.report_bytes)):
        path = staging_root / context.run_id / name
        if not path.is_file() or path.read_bytes() != payload:
            raise HostError("staged_derivative_mismatch")
    final = sanitized_root / context.run_id
    if final.exists():
        raise HostError("promoted_run_exists")
    if not Path(receipt_path).is_file():
        raise HostError("receipt_missing")
    sanitized_sha = contract.sha256_hex(staged.sanitized_bytes)
    try:
        receipt = contract.parse_private_review_receipt(contract.strict_json_loads(Path(receipt_path).read_bytes()))
        contract.verify_receipt_binding(
            receipt,
            contract.ReceiptExpectation(
                run_id=raw.run_id,
                scenario_id=raw.scenario_id,
                scenario_sha256=raw.scenario_sha256,
                source_commit=raw.source.actual_source_commit,
                raw_manifest_sha256=str(staged.raw_manifest_sha256),
                raw_bundle_sha256=raw.raw_bundle_sha256,
                sanitized_manifest_sha256=sanitized_sha,
                mapping_sha256=str(staged.mapping_sha256),
                derivatives=[{"locator": SANITIZED_NAME, "sha256": sanitized_sha}],
                redaction_report_sha256=contract.sha256_hex(staged.report_bytes),
                not_before=raw.run_window.wall_ended_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            ),
        )
    except contract.ContractError as exc:
        raise HostError(exc.code) from None
    attestation = contract.build_attestation(
        raw=raw,
        raw_manifest_sha256=str(staged.raw_manifest_sha256),
        sanitized_bytes=staged.sanitized_bytes,
        mapping_sha256=str(staged.mapping_sha256),
        report_bytes=staged.report_bytes,
        receipt=receipt,
        gate=staged.gate,
    )
    # The receipt's reviewer identity is deliberately public, so only private values are scanned here.
    if contract.find_privacy_violations(attestation, forbidden_strings=contract.private_forbidden_strings(raw)):
        raise HostError("attestation_privacy_violation")
    partial = sanitized_root / f".{context.run_id}.partial-{secrets.token_hex(8)}"
    partial.mkdir(parents=True)
    try:
        (partial / SANITIZED_NAME).write_bytes(staged.sanitized_bytes)
        (partial / REPORT_NAME).write_bytes(staged.report_bytes)
        (partial / ATTESTATION_NAME).write_bytes(contract.canonical_json_bytes(attestation))
        _publish_promotion(partial, final)
    except (OSError, HostError) as exc:
        shutil.rmtree(partial, ignore_errors=True)
        if isinstance(exc, HostError):
            raise
        raise HostError("promotion_failed") from None
    return final


# --------------------------------------------------------------------------- trusted checkout inputs (D11)
#
# The scenario, approved-run registry and descriptor fixture are read from the reviewed checkout only, never
# from a bundle or a caller-chosen location. The reviewed invocation record pins the checkout commit and the
# exact git blob hashes of those three files and must live outside the run roots.

APPROVED_RUNS_RELATIVE = "reports/plan-11-7-v7-approved-runs.json"
DESCRIPTOR_FIXTURE_RELATIVE = contract.DESCRIPTOR_FIXTURE_RELATIVE
INVOCATION_RECORD_SCHEMA = "plan-11-7-v7-invocation-record-v1"
_INVOCATION_KEYS = ("schema", "run_id", "checkout_commit", "scenario_blob_sha1", "registry_blob_sha1", "descriptor_fixture_blob_sha1")


def require_registered_scenario(scenario_path: Path, checkout_root: Path) -> bytes:
    """The current scenario may only be the checkout's registered file (path identity; content cannot widen it)."""
    try:
        expected = checkout_root.joinpath(*SCENARIO_RELATIVE.split("/")).resolve(strict=True)
        supplied = Path(scenario_path).resolve(strict=True)
    except OSError:
        raise HostError("plan117_v5_scenario_unregistered") from None
    if supplied != expected:
        raise HostError("plan117_v5_scenario_unregistered")
    return expected.read_bytes()


def load_trusted_registry(checkout_root: Path) -> tuple[contract.ApprovedRunRegistry, bytes]:
    try:
        payload = checkout_root.joinpath(*APPROVED_RUNS_RELATIVE.split("/")).read_bytes()
    except OSError:
        raise HostError("approved_runs_missing") from None
    try:
        return contract.parse_approved_runs(contract.strict_json_loads(payload)), payload
    except contract.ContractError as exc:
        raise HostError(exc.code) from None


def load_descriptor_fixture(checkout_root: Path) -> tuple[contract.DescriptorFixture, str]:
    payload = checkout_root.joinpath(*DESCRIPTOR_FIXTURE_RELATIVE.split("/")).read_bytes()
    try:
        return contract.parse_descriptor_fixture(contract.strict_json_loads(payload)), contract.sha256_hex(payload)
    except contract.ContractError as exc:
        raise HostError(exc.code) from None


def git_blob_sha1(payload: bytes) -> str:
    """Git's object identity for file bytes (sha1 over the blob header), as the reviewed record pins it."""
    return hashlib.sha1(b"blob %d\x00" % len(payload) + payload, usedforsecurity=False).hexdigest()


def verify_invocation_record(
    record_path: Path, *, checkout_root: Path, checkout_commit: str, forbidden_roots: Sequence[Path], run_id: str
) -> None:
    resolved = Path(record_path).resolve()
    if any(resolved == Path(root).resolve() or resolved.is_relative_to(Path(root).resolve()) for root in forbidden_roots):
        raise HostError("invocation_record_inside_run_roots")
    try:
        record = contract.strict_json_loads(resolved.read_bytes())
    except OSError, contract.ContractError:
        raise HostError("invocation_record_invalid") from None
    if type(record) is not dict or set(record) != set(_INVOCATION_KEYS):
        raise HostError("invocation_record_invalid")

    def blob(relative: str) -> str:
        return git_blob_sha1(checkout_root.joinpath(*relative.split("/")).read_bytes())

    expected = {
        "schema": INVOCATION_RECORD_SCHEMA,
        "run_id": run_id,
        "checkout_commit": checkout_commit,
        "scenario_blob_sha1": blob(SCENARIO_RELATIVE),
        "registry_blob_sha1": blob(APPROVED_RUNS_RELATIVE),
        "descriptor_fixture_blob_sha1": blob(DESCRIPTOR_FIXTURE_RELATIVE),
    }
    if record != expected:
        raise HostError("invocation_record_mismatch")


# --------------------------------------------------------------------------- live seam (E3 only; never under pytest)

_VERSION = re.compile(r"(\d+\.\d+\.\d+)")
_REVISION = re.compile(r"\b([0-9a-f]{40})\b")


def _read_scoped_launch_audit(path: Path, offset: int, request: LaunchRequest) -> dict[str, Any] | None:
    try:
        with path.open("rb") as stream:
            seek_to_audit_record_boundary(stream, offset=offset)
            payload = stream.read(1024 * 1024 + 1)
    except OSError:
        return None
    except ValueError as exc:
        raise HostError("launch_audit_offset_invalid") from exc
    if len(payload) > 1024 * 1024:
        return None
    matches = []
    complete = payload[: payload.rfind(b"\n") + 1]
    for row in complete.splitlines():
        try:
            event = json.loads(row)
        except ValueError:
            return None
        if (
            type(event) is dict
            and event.get("event_type") == "approval_migration"
            and event.get("launch_session_id") == request.launch_session_id
        ):
            return None
        if _matches_audit_event(event, request.approval.approval_id, request.approval.workspace_digest, request.launch_session_id):
            matches.append(event)
    return matches[0] if len(matches) == 1 else None


def real_host_actions(repo_root: Path) -> HostActions:
    """Live HostActions over the existing probe and custody-relay primitives. UNRUN until a released E3."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        raise HostError("plan117_v5_real_actions_forbidden_in_pytest")
    import subprocess
    import time

    import tools.probe_p11_zed_session_load as probe

    environment = scoped_process_environment(os.environ)

    def git(root: Path, *args: str) -> bytes:
        completed = subprocess.run(["git", *args], cwd=root, capture_output=True, check=False, timeout=60)  # noqa: S603, S607
        if completed.returncode != 0:
            raise HostError("git_failed")
        return completed.stdout

    def source_facts(root: Path) -> SourceObservation:
        untracked = sorted(item for item in git(root, "ls-files", "-z", "--others", "--exclude-standard").split(b"\0") if item)
        digest = hashlib.sha256()
        for relative in untracked:
            digest.update(relative + b"\0" + root.joinpath(*relative.decode("utf-8").split("/")).read_bytes() + b"\0")
        return SourceObservation(
            git(root, "rev-parse", "HEAD").decode().strip(),
            git(root, "rev-parse", "HEAD^{tree}").decode().strip(),
            contract.sha256_hex(git(root, "diff", "HEAD", "--binary")),
            digest.hexdigest() if untracked else _EMPTY,
        )

    def zed_identity() -> ZedIdentity:
        executable = probe._resolve_zed_executable()
        output = probe._observe_zed_version()
        version, revision = _VERSION.search(output), _REVISION.search(output)
        if version is None or revision is None:
            raise HostError("zed_identity_unparsed")
        return ZedIdentity(executable, probe._file_sha256(executable), f"Zed {version.group(1)}", version.group(1), revision.group(1))

    def prepare_source(request: SourcePreparation) -> None:
        request.source_root.rmdir()
        probe._copy_normal_workspace_sources(
            request.normal_source_root, request.source_root, probe.normal_workspace_source_paths(request.normal_source_root)
        )
        spec = request.source_root.joinpath("src", "optimus", "acp", "spec.py")
        spec.write_bytes(
            render_isolated_spec(
                probe.git_cat_file_blob(request.normal_source_root, request.source_commit, "src/optimus/acp/spec.py"),
                request.source_kind,
                request.fixture,
            )
        )
        request.launcher_path.parent.mkdir(parents=True, exist_ok=True)
        request.launcher_path.write_bytes(render_launcher_bytes(request.source_root, request.closure_report_path))

    def prepare_zed(request: LaunchRequest, executable: Path, version: str, help_text: str) -> tuple[list[str], Path, int]:
        request.profile_root.mkdir(parents=True, exist_ok=True)
        invocation = probe.discover_hermetic_zed_invocation(
            executable=executable,
            version_output=version,
            help_output=help_text,
            executable_sha256=probe._file_sha256(executable),
            hermetic_root=request.profile_root,
        )
        probe.validate_zed_invocation(invocation, hermetic_root=request.profile_root)
        argv = probe.build_real_zed_launch_argv(invocation, workspace=request.workspace_root, launch_help=help_text)
        if invocation.environment_bind:
            raise HostError("unreviewed_zed_environment")
        relay_args = [
            "-I",
            str(repo_root / "tools" / "plan117_custody_relay.py"),
            "--capture-root",
            str(request.relay_dir.parent),
            "--run-id",
            request.relay_dir.name,
            "--child-executable",
            str(request.interpreter),
            "--",
            *request.child_argv[1:],
        ]
        probe.seed_hermetic_zed_settings(request.profile_root, relay_command=str(request.interpreter), relay_args=relay_args)
        audit_path = request.workspace_root / ".optimus" / "launch-audit.ndjson"
        offset = audit_path.stat().st_size if audit_path.exists() else 0
        return list(argv), audit_path, offset

    def launch(request: LaunchRequest) -> LaunchResult:
        try:
            executable = probe._resolve_zed_executable()
        except (OSError, probe.ProbeError) as exc:
            raise HostError("launch_prepare_failed") from exc
        version, help_text = probe._observe_zed_version(), probe._observe_zed_help(executable)
        try:
            argv, audit_path, offset = prepare_zed(request, executable, version, help_text)
        except (OSError, ValueError, probe.ProbeError) as exc:
            raise HostError("launch_prepare_failed") from exc
        observed: dict[str, Any] | None = None

        def readiness(notify: bool) -> bool:
            nonlocal observed
            observed = _read_scoped_launch_audit(audit_path, offset, request)
            if observed is None:
                return False
            try:
                closure = parse_closure_report(
                    request.closure_report_path.read_bytes(), source_root_canonical=_canonical_text(str(request.source_root))
                )
                if closure["report_monotonic_ns"] < started or not contract.REQUIRED_MODULE_PATHS.keys() <= {
                    entry["module_name"] for entry in closure["entries"]
                }:
                    return False
            except OSError, contract.ContractError:
                return False
            if notify:
                print(f"Zed {request.arm_id}/{request.launch_id}: verified ACP launch; follow this arm's prompt schedule.", flush=True)
            return True

        started = time.monotonic_ns()
        meta = probe._launch_zed_once(
            argv,
            env=environment,
            cwd=request.workspace_root,
            ready=readiness,
            log_path=request.relay_dir.parent / f"{request.relay_dir.name}-zed.log",
            timeout_s=ZED_LAUNCH_TIMEOUT_SECONDS,
            drain_timeout_s=ZED_DRAIN_TIMEOUT_SECONDS,
        )
        audit = _read_scoped_launch_audit(audit_path, offset, request) if meta.get("readiness_verified") is True else None
        return LaunchResult(
            started,
            time.monotonic_ns(),
            meta.get("returncode"),
            meta.get("timed_out") is True,
            meta.get("tree_stopped") is True,
            audit,
            meta.get("interrupted") is True,
        )

    return HostActions(
        source_facts=source_facts,
        normal_source_digest=probe.normal_workspace_source_digest,
        base_module_bytes=probe.git_cat_file_blob,
        zed_identity=zed_identity,
        prepare_source=prepare_source,
        launch=launch,
        locate_database=_locate_zed_binding_database,
        approvals=lambda control, workspaces: NativeWorkspaceApprovals(control, workspaces, environment),
        interpreter=Path(sys.executable),
        remove_tree=shutil.rmtree,
        monotonic_ns=time.monotonic_ns,
        wall_now=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
