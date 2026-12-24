"""A fixture Gateway for the agent-run suite's `memory_m5a` scenario (Plan 12.17 Task 6, D4; control K1).

The agent borrows a Gateway already listening on its configured port once the Gateway proves the identity the agent
composes for its own launch (#465, ADR-036). This test entry is that Gateway: it runs the real
`optimus_gateway.__main__.main` with the slot's own launch inputs and a manifest signed the way the agent signs one, and
only `serve_gateway` is wrapped, to pass the Task 2 fixture transport. Product code is unchanged: the Gateway entrypoint
still never builds a fixture transport, and an ordinary launch cannot reach this seam.

The entry also writes a Gateway-side record (NDJSON) the scenario asserts on: the served identity once listening; every
dependency exchange with whether a fixture matched it; a request held on purpose for the `in_dependency_read` cancel;
every non-loopback connection the socket guard refused; and the totals at exit. Vendor sends are therefore observed,
not assumed: the guard refuses and counts any socket that would leave the machine.

Usage: python -m tests.support.gateway_dependency_fixture --slot <slot-dir> --corpus <corpus-index.json>
           --bodies <bodies-root> --record <record.ndjson> [--control <control.json> ...]
           [--hold <url substring> --hold-seconds <n>] [--hold-open-seconds <n>]
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import ipaddress
import json
import os
import socket
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

RECORD_SCHEMA = "plan12-memory-m5a.fixture-gateway-record.v1"
CONTROL_SCHEMA = "plan12-memory-m5a.control.v1"


class Record:
    """The Gateway-side record: one JSON object per line, flushed as written, so a killed process leaves what it saw."""

    def __init__(self, path: Path) -> None:
        self._file = path.open("x", encoding="utf-8", newline="\n")  # a fresh record per run, never appended to
        self._lock = threading.Lock()
        self.write({"event": "start", "schema": RECORD_SCHEMA, "pid": os.getpid()})

    def write(self, row: Mapping[str, Any]) -> None:
        line = json.dumps({**row, "at_ms": int(time.time() * 1000)}, sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._file.write(line + "\n")
            self._file.flush()


# --- the transport ----------------------------------------------------------------------------------------------------


def _observed_ms(text: str) -> int:
    return int(datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp() * 1000)


@dataclass(frozen=True)
class ControlRow:
    method: str
    url: str
    request: Any  # the JSON request value, matched by equality with what the product sends; None for a bodiless request
    status: int
    reply: bytes
    observed_ms: int
    control: str


def load_control(path: Path) -> tuple[str, str, tuple[ControlRow, ...]]:
    """A round-150 transport control: ``(name, digest, rows)``. Other kinds are not transport input and are refused here."""
    raw = path.read_bytes()
    data = json.loads(raw)
    if data.get("schema") != CONTROL_SCHEMA or data.get("kind") != "transport":
        raise ValueError(f"{path.name} is not a transport control")
    name = data["name"]
    rows = tuple(
        ControlRow(
            row["method"],
            row["url"],
            row["request"],
            int(row["status"]),
            row["reply_body"].encode("utf-8"),
            _observed_ms(row["observed_utc"]),
            name,
        )  # fmt: skip
        for row in data["payload"]
    )
    canonical = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return name, "hex:" + hashlib.sha256(canonical).hexdigest(), rows


class RecordingTransport:
    """The corpus by exact (method, URL), then the controls by method, URL and JSON-equal request. Anything else stops with
    ``fixture_unmatched``: nothing falls back to the network. One request whose URL holds ``hold`` waits first, so the
    agent-run suite can cancel while a dependency read is in flight."""

    def __init__(
        self,
        corpus: Any,
        controls: tuple[ControlRow, ...],
        record: Record,
        *,
        hold: str | None = None,
        hold_seconds: float = 0.0,
    ) -> None:
        self._corpus, self._controls, self._record = corpus, controls, record
        self._hold, self._hold_seconds = hold, hold_seconds
        self._held = threading.Event()
        self.counts: Counter[str] = Counter()

    def _control(self, destination: Any) -> ControlRow | None:
        try:
            request = None if destination.body is None else json.loads(destination.body)
        except ValueError:
            return None
        for row in self._controls:
            if (row.method, row.url) == (destination.method, destination.url) and row.request == request:
                return row
        return None

    def exchange(self, destination: Any, *, deadline: float) -> Any:
        from optimus_gateway.dependency_fetch import FetchStop, Reply

        if self._hold is not None and self._hold in destination.url and not self._held.is_set():
            self._held.set()
            self._record.write({"event": "held", "method": destination.method, "url": destination.url})
            time.sleep(max(0.0, min(self._hold_seconds, deadline - time.monotonic())))
            self._record.write({"event": "released", "url": destination.url})
        source: str | None = None
        try:
            reply = self._corpus.exchange(destination, deadline=deadline)
            source = "corpus"
        except FetchStop as stop:
            if str(stop) != "fixture_unmatched":
                raise
            row = self._control(destination)
            if row is None:
                self.counts["unmatched"] += 1
                self._record.write({"event": "exchange", "method": destination.method, "url": destination.url, "matched": False})
                raise
            if len(row.reply) > destination.limit:
                raise FetchStop("reply_too_large") from None
            reply, source = Reply(row.status, row.reply, row.observed_ms), f"control:{row.control}"
        self.counts["matched"] += 1
        self._record.write({"event": "exchange", "method": destination.method, "url": destination.url, "matched": True, "source": source})
        return reply


def hold_first_open(record: Record, seconds: float) -> None:
    """Plan 12.18 Task 11: the first run is opened as always and its answer kept back, so a turn can be cancelled while its open is in
    flight; every run the host then calls off is recorded, by run id. Runs in this process only, for its whole life."""
    from optimus_gateway import dependency_routes

    actions: dict[str, Any] = dependency_routes._ACTIONS  # type: ignore[assignment]  # noqa: SLF001
    opening, cancelling = actions["open"], actions["cancel"]
    held = threading.Event()

    def open_late(run: Any, body: dict[str, Any]) -> dict[str, Any]:
        reply = opening(run, body)
        if not held.is_set():
            held.set()
            record.write({"event": "held", "action": "open", "run_id": run.run_id})
            time.sleep(seconds)
            record.write({"event": "released", "run_id": run.run_id})
        return reply

    def cancel(run: Any, body: dict[str, Any]) -> dict[str, Any]:
        reply = cancelling(run, body)
        record.write({"event": "run_cancelled", "run_id": run.run_id})
        return reply

    actions.update(open=open_late, cancel=cancel)


# --- the socket guard -------------------------------------------------------------------------------------------------


def _loopback(address: Any) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    if not isinstance(host, str):
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a name: resolving it is itself a send, so it is refused unresolved


@contextlib.contextmanager
def socket_guard(record: Record, hits: Counter[str]) -> Iterator[None]:
    """Refuse and record every connection that would leave the machine, for the life of the process."""
    original_connect, original_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def check(sock: socket.socket, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not _loopback(address):
            destination = f"{address[0]}:{address[1]}" if isinstance(address, tuple) else str(address)
            hits[destination] += 1
            record.write({"event": "guard", "destination": destination})
            raise ConnectionRefusedError("fixture Gateway: non-loopback connection refused")

    def connect(sock: socket.socket, address: Any) -> None:
        check(sock, address)
        return original_connect(sock, address)

    def connect_ex(sock: socket.socket, address: Any) -> int:
        check(sock, address)
        return original_connect_ex(sock, address)

    socket.socket.connect, socket.socket.connect_ex = connect, connect_ex  # type: ignore[method-assign]
    try:
        yield
    finally:
        socket.socket.connect, socket.socket.connect_ex = original_connect, original_connect_ex  # type: ignore[method-assign]


# --- the launch inputs ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchInputs:
    """What `ensure_local_gateway` would give its Gateway child for this slot: the child environment and the argv after
    ``-m optimus_gateway``, with a manifest signed by the launch key."""

    env: dict[str, str] = field(repr=False)  # these three hold the launch's own secrets: no failure text may show them
    argv: list[str] = field(repr=False)
    expected_identity: str = field(repr=False)


def launch_inputs(slot: Any, *, keyring_backend: Any = None) -> LaunchInputs:
    from optimus.acp.launch_gate import require_gateway_tool_urls
    from optimus.acp.local_gateway_secrets import resolve_provider_credentials
    from optimus.acp.local_infra import (
        _SYSTEM_ENV_KEYS,
        config_literal,
        dependency_manifest_literal,
        expected_gateway_identity,
        gateway_accounting,
        gateway_memory_index,
        gateway_memory_store,
        memory_index_config_literal,
        memory_store_config_literal,
    )
    from optimus_model_policy.binding import approval_literal, auto_snapshot, operator_override
    from optimus_security.launch_manifest import (
        build_gateway_child_manifest,
        read_manifest_hmac_key,
        serialize_gateway_child_manifest,
    )

    if keyring_backend is None:
        import keyring as keyring_backend
    environ = slot.launch_env()
    assert environ["OPTIMUS_AGENT_MODEL"] == "auto", "the suite's slots launch Auto, whose Gateway composes the Auto registry"
    config_root = slot.config_root
    tool_environ = require_gateway_tool_urls(config_root, environ)
    credentials = resolve_provider_credentials(environ, config_root=config_root, keyring_backend=keyring_backend)
    secrets = credentials.secrets
    if secrets is None:
        raise SystemExit("the slot resolves no provider credentials")
    shared_secret = environ["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"]
    hmac_key = read_manifest_hmac_key(keyring_backend)
    if operator_override(config_root) is not None:
        raise SystemExit("the slot holds an operator registry override; the fixture Gateway composes only the plain Auto registry")
    snapshot = auto_snapshot()
    registry = None if snapshot is None else approval_literal(snapshot)
    accounting_dir, accounting = gateway_accounting(config_root, _literal(config_literal, config_root, "accounting"))
    memory_dir, memory_index = gateway_memory_index(config_root, _literal(memory_index_config_literal, config_root, "memory-index"))
    store_dir, memory_store = gateway_memory_store(config_root, _literal(memory_store_config_literal, config_root, "memory-store"))
    host, port = "127.0.0.1", slot.gateway_port
    manifest = build_gateway_child_manifest(
        workspace_digest="fixture-gateway",  # carried, not compared, by the Gateway
        security_snapshot_digest="fixture-gateway",
        provider=secrets.provider,
        base_url=secrets.base_url,
        bind_host=host,
        bind_port=port,
        provider_api_key=secrets.model_provider_api_key,
        shared_secret=shared_secret,
        hmac_key=hmac_key,
        policy_version="fixture-gateway",
        model_registry=registry,
        accounting=accounting,
        memory_index=memory_index,
        memory_store=memory_store,
        dependency_policy=dependency_manifest_literal(tool_environ, hmac_key),
    )
    env = {
        "OPTIMUS_LOCAL_GATEWAY_PROVIDER": secrets.provider,
        "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": shared_secret,
        **secrets.as_gateway_child_env(),
        **tool_environ,
        **{key: os.environ[key] for key in _SYSTEM_ENV_KEYS if os.environ.get(key)},
    }
    argv = ["--bind-host", host, "--port", str(port), "--manifest", serialize_gateway_child_manifest(manifest), "--auto-composition"]
    for flag, directory in (("--accounting-root", accounting_dir), ("--memory-index-root", memory_dir), ("--memory-store-root", store_dir)):
        if directory is not None:
            argv += [flag, str(directory)]
    identity = expected_gateway_identity(
        gateway_url=environ["OPTIMUS_GATEWAY_URL"],
        provider_credentials=credentials,
        shared_secret=shared_secret,
        manifest_hmac_key=hmac_key,
        tool_environ=tool_environ,
        config_root=config_root,
        model_registry=registry,
        auto_composition=True,
        usage_accounting=True,
        approved_accounting_config=None if accounting is None else _literal(config_literal, config_root, "accounting"),
        approved_memory_index=None if memory_index is None else _literal(memory_index_config_literal, config_root, "memory-index"),
        approved_memory_store=None if memory_store is None else _literal(memory_store_config_literal, config_root, "memory-store"),
    )
    if identity is None:
        raise SystemExit("the slot names no local upstream, so no Gateway can be borrowed")
    return LaunchInputs(env=env, argv=argv, expected_identity=identity.digest)


def _literal(read: Callable[[Path], str | None], config_root: Path, kind: str) -> str | None:
    """The configuration literal found under the slot's config root, as the agent's launch approval captured it."""
    from optimus.acp import local_infra

    root = {
        "accounting": local_infra.accounting_root,
        "memory-index": local_infra.memory_index_root,
        "memory-store": local_infra.memory_store_root,
    }[kind](config_root)
    try:
        return read(root)
    except Exception as exc:  # an unusable configuration is a literal too, exactly as the agent's launch records it
        return f"unusable:{getattr(exc, 'code', type(exc).__name__)}"


# --- the entry --------------------------------------------------------------------------------------------------------


def serve(inputs: LaunchInputs, transport: RecordingTransport, record: Record) -> int:
    """Run the real Gateway main with the slot's inputs; only `serve_gateway` is wrapped, to pass the fixture transport."""
    import optimus_gateway.__main__ as gateway_main
    from optimus_gateway import server

    def serve_with_fixture(*, config: Any) -> Any:
        served = config.local_identity.identity.digest if config.local_identity is not None else None
        if served != inputs.expected_identity:
            record.write({"event": "identity_mismatch"})
            raise SystemExit("the fixture Gateway would not serve the identity the agent expects")
        running = server.serve_gateway(config=config, dependency_transport=transport)
        record.write({"event": "ready", "port": running.server_address[1], "identity": served})
        return running

    os.environ.clear()
    os.environ.update(inputs.env)
    gateway_main.serve_gateway = serve_with_fixture  # type: ignore[attr-defined]
    return gateway_main.main(inputs.argv)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gateway_dependency_fixture")
    parser.add_argument("--slot", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--bodies", type=Path, required=True)
    parser.add_argument("--record", type=Path, required=True)
    parser.add_argument("--control", type=Path, action="append", default=[])
    parser.add_argument("--hold")
    parser.add_argument("--hold-seconds", type=float, default=0.0)
    parser.add_argument("--hold-open-seconds", type=float, default=0.0)
    args = parser.parse_args(argv)
    if (args.hold is None) != (args.hold_seconds == 0.0):
        parser.error("--hold and a positive --hold-seconds go together")

    from optimus_gateway.dependency_fixture import FixtureTransport
    from tests.support.acp_suite_slot import Slot

    record = Record(args.record)
    hits: Counter[str] = Counter()
    corpus_digest = "hex:" + hashlib.sha256(args.corpus.read_bytes()).hexdigest()
    corpus = FixtureTransport.from_corpus(args.corpus, args.bodies)
    controls = [load_control(path) for path in args.control]
    record.write({"event": "inputs", "corpus": corpus_digest, "controls": {name: digest for name, digest, _ in controls}})
    transport = RecordingTransport(
        corpus, tuple(row for _, _, rows in controls for row in rows), record, hold=args.hold, hold_seconds=args.hold_seconds
    )
    if args.hold_open_seconds:
        hold_first_open(record, args.hold_open_seconds)
    status = 1
    try:
        with socket_guard(record, hits):
            inputs = launch_inputs(Slot.load(args.slot))  # the keyring is read before the guard could matter: it is local
            status = serve(inputs, transport, record)
    finally:
        record.write(
            {
                "event": "exit",
                "status": status,
                "matched": transport.counts["matched"],
                "unmatched": transport.counts["unmatched"],
                "guard_hits": dict(hits),
            }
        )
    return status


if __name__ == "__main__":
    sys.exit(main())
