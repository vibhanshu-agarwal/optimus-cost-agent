"""Plan 12.17 Task 6 (D4; K1): the fixture Gateway the agent-run suite's `memory_m5a` scenario borrows, and the seam it uses.

The entry runs the real Gateway main with the slot's launch inputs, so it serves exactly the identity the agent composes for
its own launch; only `serve_gateway` is wrapped, to pass the Task 2 fixture transport. Product code never reaches it."""

from __future__ import annotations

import ast
import base64
import json
import os
import re
import socket
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from optimus_gateway import dependency_fixture
from optimus_gateway.dependency_fetch import FetchStop, Reply
from optimus_security.launch_manifest import APPROVAL_HMAC_KEY_ENTRY, APPROVAL_KEYRING_SERVICE
from tests.support import child_keyring
from tests.support import gateway_dependency_fixture as entry
from tests.unit.acp.conftest import FakeKeyring
from tools.tracked_repository_files import tracked_repository_files

REPO = Path(__file__).resolve().parents[3]
URL = "https://repo1.maven.org/maven2/org/x/a/1/a-1.pom"
OSV = "https://api.osv.dev/v1/querybatch"
POLICY_ENV = (
    "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED=true\n"
    "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS=repo1.maven.org,start.spring.io,api.osv.dev\n"
    "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS=org.springframework.boot\n"
    "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS=com.acme\n"
    "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE=false\n"
    "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN=10\n"
    "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN=20\n"
    "OPTIMUS_GATEWAY_TOOL_REDIS_URL=redis://127.0.0.1:6379/9\n"
)


def _destination(method: str, url: str, body: bytes | None = None) -> Any:
    return SimpleNamespace(method=method, url=url, body=body, limit=1 << 20)


def _control(tmp_path: Path, *, kind: str = "transport", request: Any = None) -> Path:
    row = {"method": "POST", "url": OSV, "request": request, "status": 200, "reply_body": '{"results":[]}',
           "observed_utc": "2026-12-01T00:00:00.000000Z"}  # fmt: skip
    data = {"schema": entry.CONTROL_SCHEMA, "name": "osv-a", "kind": kind, "format_source": "x", "recipe": "r", "payload": [row]}
    path = tmp_path / "osv-a.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --- K1: the seam stays test-only ---------------------------------------------------------------------------------------


def test_the_gateway_entrypoint_never_imports_the_fixture_transport() -> None:
    code = "import sys, optimus_gateway.__main__; print('optimus_gateway.dependency_fixture' in sys.modules)"
    env = {"PYTHONPATH": str(REPO / "src"), "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=child_keyring.environment(env), cwd=REPO)
    assert (out.returncode, out.stdout.strip()) == (0, "False"), out.stderr[-2000:]


def test_the_gateway_entrypoint_passes_no_transport_to_serve_gateway() -> None:
    tree = ast.parse((REPO / "src" / "optimus_gateway" / "__main__.py").read_text(encoding="utf-8"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "serve_gateway"]
    assert calls and all([k.arg for k in call.keywords] == ["config"] and not call.args for call in calls)


@pytest.mark.parametrize("path", ["src/optimus/acp/local_infra.py", "src/optimus/acp/launch_approval_cli.py"])
def test_both_gateway_launch_sites_keep_the_literal_module_name(path: str) -> None:
    assert re.search(r'"-m",\s*"optimus_gateway",', (REPO / path).read_text(encoding="utf-8"))


def test_nothing_in_src_imports_tests() -> None:
    offenders = []
    for path in (p for p in tracked_repository_files(REPO, pathspecs=("src",)) if p.suffix == ".py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            offenders += [f"{path.relative_to(REPO)}: {n}" for n in names if n == "tests" or n.startswith("tests.")]
    assert offenders == []


# --- the transport ------------------------------------------------------------------------------------------------------


def test_the_corpus_then_a_json_equal_control_answer_and_anything_else_stops_unmatched(tmp_path: Path) -> None:
    record = entry.Record(tmp_path / "record.ndjson")
    corpus = dependency_fixture.FixtureTransport(exchanges={("GET", URL, ""): Reply(200, b"<pom/>", 5)}, label="corpus")
    _, digest, rows = entry.load_control(_control(tmp_path, request={"queries": [{"package": {"purl": "pkg:maven/a/b@1"}}]}))
    transport = entry.RecordingTransport(corpus, rows, record)
    assert transport.exchange(_destination("GET", URL), deadline=1e12).body == b"<pom/>"
    reordered = json.dumps({"queries": [{"package": {"purl": "pkg:maven/a/b@1"}}]}, indent=3).encode()  # equal as JSON, not as bytes
    reply = transport.exchange(_destination("POST", OSV, reordered), deadline=1e12)
    assert (reply.status, reply.body, reply.observed_ms) == (200, b'{"results":[]}', 1796083200000)
    with pytest.raises(FetchStop, match="fixture_unmatched"):
        transport.exchange(_destination("POST", OSV, b'{"queries":[]}'), deadline=1e12)
    exchanges = [(r["url"], r["matched"], r.get("source")) for r in _rows(tmp_path / "record.ndjson") if r["event"] == "exchange"]
    assert exchanges == [(URL, True, "corpus"), (OSV, True, "control:osv-a"), (OSV, False, None)]
    assert transport.counts == Counter(matched=2, unmatched=1) and digest.startswith("hex:")


def test_a_control_of_another_kind_is_not_transport_input(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not a transport control"):
        entry.load_control(_control(tmp_path, kind="support"))


def test_the_designated_request_is_held_once_and_recorded(tmp_path: Path) -> None:
    record = entry.Record(tmp_path / "record.ndjson")
    corpus = dependency_fixture.FixtureTransport(exchanges={("GET", URL, ""): Reply(200, b"<pom/>", 5)}, label="corpus")
    transport = entry.RecordingTransport(corpus, (), record, hold="/org/x/a/", hold_seconds=0.05)
    transport.exchange(_destination("GET", URL), deadline=1e12)
    transport.exchange(_destination("GET", URL), deadline=1e12)
    assert [r["event"] for r in _rows(tmp_path / "record.ndjson")] == ["start", "held", "released", "exchange", "exchange"]


def test_only_the_first_open_is_answered_late_and_a_run_called_off_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus_gateway import dependency_routes

    order: list[str] = []
    actions = {name: lambda run, body, name=name: order.append(name) or {"done": name} for name in ("open", "cancel")}
    monkeypatch.setattr(dependency_routes, "_ACTIONS", actions)
    monkeypatch.setattr(entry.time, "sleep", lambda seconds: order.append(f"wait {seconds}"))
    entry.hold_first_open(entry.Record(tmp_path / "record.ndjson"), 4)
    assert [actions[name](SimpleNamespace(run_id=run), {})["done"] for name, run in (("open", "a"), ("cancel", "a"), ("open", "b"))] == [
        "open",
        "cancel",
        "open",
    ]
    assert order == ["open", "wait 4", "cancel", "open"]  # the run is really open at the Gateway while its answer waits
    rows = [(row["event"], row.get("run_id")) for row in _rows(tmp_path / "record.ndjson")]
    assert rows == [("start", None), ("held", "a"), ("released", "a"), ("run_cancelled", "a")]


def test_the_record_is_never_appended_to(tmp_path: Path) -> None:
    entry.Record(tmp_path / "record.ndjson")
    with pytest.raises(FileExistsError):
        entry.Record(tmp_path / "record.ndjson")


# --- the socket guard ---------------------------------------------------------------------------------------------------


def test_the_guard_refuses_and_records_a_connection_that_would_leave_the_machine(tmp_path: Path) -> None:
    record, hits = entry.Record(tmp_path / "record.ndjson"), Counter[str]()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        with entry.socket_guard(record, hits):
            with socket.socket() as local:
                local.connect(listener.getsockname())  # loopback is allowed
            for address in (("192.0.2.1", 443), ("repo1.maven.org", 443)):
                with socket.socket() as outbound, pytest.raises(ConnectionRefusedError):
                    outbound.connect(address)
    assert hits == Counter({"192.0.2.1:443": 1, "repo1.maven.org:443": 1})
    with socket.socket() as after, pytest.raises(OSError):
        after.settimeout(0.01)
        after.connect(("192.0.2.1", 9))  # the real connect again: it times out, not refused by the guard
    assert [r["destination"] for r in _rows(tmp_path / "record.ndjson") if r["event"] == "guard"] == [
        "192.0.2.1:443",
        "repo1.maven.org:443",
    ]


# --- the launch inputs: the identity the agent expects --------------------------------------------------------------------


def test_the_entry_serves_exactly_the_identity_the_agent_composes_for_the_slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import optimus_gateway.__main__ as gateway_main
    from optimus_gateway import server

    keyring = FakeKeyring()
    keyring.set_password(APPROVAL_KEYRING_SERVICE, APPROVAL_HMAC_KEY_ENTRY, base64.urlsafe_b64encode(b"k" * 32).decode("ascii"))
    config_root = tmp_path / "cfg"
    config_root.mkdir()
    (config_root / ".env.gateway").write_text(POLICY_ENV, encoding="utf-8")
    env = {
        "OPTIMUS_AGENT_MODEL": "auto",
        "OPTIMUS_LOCAL_GATEWAY_BASE_URL": "http://127.0.0.1:18869/api/v1",
        "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY": "dummy-key",  # pragma: allowlist secret
        "OPTIMUS_LOCAL_GATEWAY_PROVIDER": "openrouter",
        "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": "dummy-secret",  # pragma: allowlist secret
        "OPTIMUS_GATEWAY_URL": "http://127.0.0.1:18861",
        "OPTIMUS_CONFIG_ROOT": str(config_root),
    }
    slot = SimpleNamespace(launch_env=lambda: dict(env), config_root=config_root, gateway_port=18861)
    inputs = entry.launch_inputs(slot, keyring_backend=keyring)
    served: dict[str, Any] = {}

    def fake_serve(*, config: Any, dependency_transport: Any) -> Any:
        served["identity"], served["transport"] = config.local_identity.identity.digest, dependency_transport
        served["attested"] = config.dependency_attestation is not None
        return SimpleNamespace(server_address=("127.0.0.1", 18861), serve_forever=lambda: None, server_close=lambda: None)

    monkeypatch.setattr(gateway_main, "_keyring_module", keyring)
    monkeypatch.setattr(server, "serve_gateway", fake_serve)
    monkeypatch.setattr(entry.os, "environ", dict(entry.os.environ))  # the entry replaces the process environment
    record = entry.Record(tmp_path / "record.ndjson")
    transport = entry.RecordingTransport(None, (), record)
    assert entry.serve(inputs, transport, record) == 0
    assert served == {"identity": inputs.expected_identity, "transport": transport, "attested": True}
    assert [r for r in _rows(tmp_path / "record.ndjson") if r["event"] == "ready"][0]["identity"] == inputs.expected_identity
    assert "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED" in inputs.env and "--auto-composition" in inputs.argv


# --- the suite's binding of the fixture inputs to the slot's record ------------------------------------------------------


def _slot_with_fixture(tmp_path: Path) -> tuple[Any, dict[str, Any]]:
    import hashlib

    corpus, control = tmp_path / "corpus-index.json", _control(tmp_path)
    corpus.write_text("{}", encoding="utf-8")
    digest = {p: "hex:" + hashlib.sha256(p.read_bytes()).hexdigest() for p in (corpus, control)}
    record = {
        "corpus": {"path": str(corpus), "sha256": digest[corpus]},
        "bodies": str(tmp_path),
        "controls": {"osv-a": {"path": str(control), "sha256": digest[control]}},
    }
    (tmp_path / "slot.json").write_text(json.dumps({"dependency_fixture": record}), encoding="utf-8")
    scenario = {"fixture": {"controls": ["osv-a"], "unmatched": 0, "hold": "/org/", "hold_seconds": 3}}
    return SimpleNamespace(root=tmp_path), scenario


def test_the_suite_serves_only_the_inputs_the_slot_recorded(tmp_path: Path) -> None:
    from tests.e2e.acp.test_acpx_runtime_scenarios import _fixture_inputs

    slot, scenario = _slot_with_fixture(tmp_path)
    argv = _fixture_inputs(slot, scenario)
    assert argv == ["--corpus", str(tmp_path / "corpus-index.json"), "--bodies", str(tmp_path), "--control", str(tmp_path / "osv-a.json"),
                    "--hold", "/org/", "--hold-seconds", "3"]  # fmt: skip
    (tmp_path / "osv-a.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="not the input the slot recorded"):
        _fixture_inputs(slot, scenario)
    scenario["fixture"]["controls"] = ["osv-b"]
    with pytest.raises(RuntimeError, match="records no control osv-b"):
        _fixture_inputs(slot, scenario)
    (tmp_path / "slot.json").write_text("{}", encoding="utf-8")
    with pytest.raises(RuntimeError, match="records no dependency_fixture"):
        _fixture_inputs(slot, scenario)
