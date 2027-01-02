"""Offline negative controls for the #767 ACP conformance gate."""

import importlib
from pathlib import Path

import pytest

from tests.support.acp_suite_slot import git

CASES = [
    "acp.v1.initialize.handshake",
    "acp.v1.session.new.basic",
    "acp.v1.session.prompt.single_turn",
    "acp.v1.session.update.termination",
    "acp.v1.session.cancel.idle",
    "acp.v1.session.prompt.multi_turn",
    "acp.v1.errors.invalid_params",
    "acp.v1.errors.invalid_prompt_session_type",
    "acp.v1.errors.unknown_session",
    "acp.v1.session.prompt.echo_empty",
    "acp.v1.session.prompt.unrecognized",
    "acp.v1.errors.invalid_params.cwd_null",
    "acp.v1.session.prompt.structured_blocks",
    "acp.v1.session.prompt.background_completion",
]


def _gate():
    return importlib.import_module("tests.support.acpx_conformance")


@pytest.mark.parametrize("defect", [None, "duplicate", "omitted", "unknown", "non_boolean", "profile", "totals", "failure"])
def test_report_requires_an_exact_successful_core_profile(defect):
    gate = _gate()
    rows = [{"id": case, "passed": True, "durationMs": 250} for case in CASES]
    report = {
        "profileId": "acp-core-v1",
        "totals": {"cases": 14, "passed": 14, "failed": 0},
        "results": rows,
    }
    match defect:
        case "duplicate":
            rows[-1]["id"] = rows[0]["id"]
        case "omitted":
            rows.pop()
        case "unknown":
            rows[-1]["id"] = "not-an-upstream-case"
        case "non_boolean":
            rows[0]["passed"] = 1
        case "profile":
            report["profileId"] = "acpx-mock-v1"
        case "totals":
            report["totals"]["failed"] = False
        case "failure":
            rows[0]["passed"] = False
    if defect is None:
        assert [row["id"] for row in gate.validate_report(report)] == CASES
    else:
        with pytest.raises(ValueError):
            gate.validate_report(report)


@pytest.mark.parametrize("defect", [None, "no_traffic", "success", "served", "wrong_port", "malformed_row", "duplicate_start"])
def test_stub_requires_nonzero_500_traffic_and_no_served_replies(defect):
    gate = _gate()
    start = {"event": "start", "port": 18879, "cases": []}
    request = {"status": 500, "outcome": "unexpected_case"}
    rows = [start, request]
    match defect:
        case "no_traffic":
            rows.pop()
        case "success":
            request["status"] = 200
        case "served":
            request["outcome"] = "served"
        case "wrong_port":
            start["port"] = 18869
        case "malformed_row":
            rows.append([])
        case "duplicate_start":
            rows.append(start)
    if defect is None:
        assert gate.stub_request_count(rows, 18879) == 1
    else:
        with pytest.raises(ValueError):
            gate.stub_request_count(rows, 18879)


def test_upstream_identity_requires_only_the_exact_unstaged_patch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    gate = _gate()
    git(["init", "-q"], tmp_path)
    rel = "conformance/runner/adapter-lifetime.ts"
    lifetime = tmp_path / rel
    lifetime.parent.mkdir(parents=True)
    lifetime.write_bytes(b"original\n")
    git(["add", rel], tmp_path)
    git(["-c", "user.email=tests@example.invalid", "-c", "user.name=Tests", "commit", "-qm", "fixture"], tmp_path)
    head = git(["rev-parse", "HEAD"], tmp_path)
    original = git(["rev-parse", f"HEAD:{rel}"], tmp_path)
    lifetime.write_bytes(b"patched\n")
    patched = git(["hash-object", "--path", rel, rel], tmp_path)
    monkeypatch.setattr(gate, "UPSTREAM_COMMIT", head)
    monkeypatch.setattr(gate, "ORIGINAL_BLOB", original)
    monkeypatch.setattr(gate, "PATCHED_BLOB", patched)
    assert gate.upstream_source(tmp_path)["patched_blob"] == patched
    with pytest.raises(ValueError, match="checkout"):
        gate.upstream_source(lifetime.parent)

    for invalid_content in (b"original\n", b"different patch\n"):
        lifetime.write_bytes(invalid_content)
        with pytest.raises(ValueError):
            gate.upstream_source(tmp_path)
    lifetime.write_bytes(b"patched\n")
    unexpected = tmp_path / "unexpected.txt"
    unexpected.write_text("untracked", encoding="utf-8")
    with pytest.raises(ValueError, match="working tree"):
        gate.upstream_source(tmp_path)
    unexpected.unlink()
    git(["add", rel], tmp_path)
    with pytest.raises(ValueError, match="working tree"):
        gate.upstream_source(tmp_path)
    git(["restore", "--staged", rel], tmp_path)
    monkeypatch.setattr(gate, "UPSTREAM_COMMIT", "0" * 40)
    with pytest.raises(ValueError, match="commit"):
        gate.upstream_source(tmp_path)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_reject_all_stub_writes_http_500_for_a_real_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str):
    import http.client
    from http.server import ThreadingHTTPServer
    from threading import Thread

    from tests.fixtures.acp_scenarios import stub_provider

    log = tmp_path / "stub-requests.ndjson"
    monkeypatch.setattr(stub_provider, "LOG", log)
    monkeypatch.setattr(stub_provider, "REJECT_ALL", True)
    with ThreadingHTTPServer(("127.0.0.1", 0), stub_provider.Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            payload = b"x" * (1024 * 1024) if method == "POST" else None
            client.request(method, "/api/v1/chat/completions", payload)
            response = client.getresponse()
            assert response.status == 500
            assert b"conformance fixture rejects" in response.read()
        finally:
            client.close()
            server.shutdown()
            worker.join(timeout=3)

    from json import loads

    record = loads(log.read_text(encoding="utf-8"))
    assert record["status"] == 500
    assert record["outcome"] == "unexpected_case"


@pytest.mark.parametrize("defect", [None, "timeout", "nonzero", "job", "ports", "redis", "unattributed", "dirty"])
def test_run_fails_closed_and_finishes_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defect):
    import json
    import subprocess
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from tests.e2e.acp import test_acpx_conformance as live

    cleanup = []
    slot = SimpleNamespace(
        redis_db=10,
        gateway_port=18871,
        stub_port=18879,
        workspace=tmp_path,
        launch_env=dict,
        verify_redis=lambda: None,
        redis_keys=lambda _pattern: 0,
        reset_workspace=lambda: None,
    )
    monkeypatch.setattr(live, "upstream_source", lambda _path: {"commit": "pinned"})
    monkeypatch.setattr(live, "installed_inputs", lambda _path: {"manager": "pinned"})
    monkeypatch.setattr(live, "optimus_source", lambda _path: {"head": "candidate", "dirty": defect == "dirty"})
    monkeypatch.setattr(live, "_port_is_free", lambda _port: True)
    monkeypatch.setattr(
        live,
        "subprocess",
        SimpleNamespace(
            DEVNULL=subprocess.DEVNULL,
            STDOUT=subprocess.STDOUT,
            TimeoutExpired=subprocess.TimeoutExpired,
            run=lambda *args, **kwargs: SimpleNamespace(stdout="v24.18.0\n"),
        ),
    )

    def port_result(_slot):
        cleanup.append("ports")
        return defect != "ports"

    def redis_result(_slot, _trace):
        cleanup.append("redis")
        return {"after": int(defect == "redis"), "malformed_trace_rows": 0, "sessions": int(defect != "unattributed")}

    def stub_ready(_process, log, port):
        events = [{"event": "start", "port": port, "cases": []}, {"status": 500, "outcome": "unexpected_case"}]
        log.write_text("\n".join(json.dumps(event) for event in events), encoding="utf-8")

    def runner_wait(timeout):
        if defect == "timeout":
            raise subprocess.TimeoutExpired("node", timeout)
        if defect == "nonzero":
            return 1
        started = datetime(2027, 1, 2, tzinfo=UTC)
        report = {
            "profileId": "acp-core-v1",
            "totals": {"cases": 14, "passed": 14, "failed": 0},
            "results": [{"id": case, "passed": True, "durationMs": 250} for case in CASES],
            "startedAt": started.isoformat(),
        }
        (tmp_path / "report.json").write_text(json.dumps(report), encoding="utf-8")
        trace = [
            {
                "location": "server.py:process_request:entry",
                "timestamp": int(started.timestamp() * 1000) + index * 250 + 100,
                "data": {"method": "initialize"},
            }
            for index in range(14)
        ]
        (tmp_path / "debug-acp.ndjson").write_text("\n".join(map(json.dumps, trace)), encoding="utf-8")
        return 0

    stub, runner = SimpleNamespace(label="stub"), SimpleNamespace(label="runner", wait=runner_wait)
    processes = iter((stub, runner))

    def stop_job(process):
        cleanup.append(process.label)
        return defect != "job" or process is stub

    monkeypatch.setattr(live, "popen", lambda *args, **kwargs: next(processes))
    monkeypatch.setattr(live, "_wait_for_stub", stub_ready)
    monkeypatch.setattr(live, "_stop_job", stop_job)
    monkeypatch.setattr(live, "_ports_released", port_result)
    monkeypatch.setattr(live, "_redis_cleanup", redis_result)
    agent = tmp_path / "optimus-agent.exe"
    agent.write_bytes(b"fixture")

    failures = live._run(slot, tmp_path, "node", agent, tmp_path)
    record = json.loads((tmp_path / "summary.json").read_bytes())
    assert bool(failures) == (defect is not None)
    assert record["verdict"] == ("pass" if defect is None else "fail")
    if defect == "dirty":
        assert record["optimus_before"]["dirty"] is True
        assert "runner_exit" not in record
        assert cleanup == ["ports"]
        assert "Optimus source checkout must be clean" in (tmp_path / "errors.txt").read_text(encoding="utf-8")
        return
    assert cleanup[:3] == ["runner", "stub", "ports"]
    assert ("redis" in cleanup) == (defect != "job")
    assert record["stub_500_requests"] == 1
    if defect == "unattributed":
        assert "stub traffic without a validated session" in failures
    if defect == "timeout":
        assert record["runner_exit"] == "timeout"
    elif defect == "nonzero":
        assert record["runner_exit"] == 1
    else:
        assert [case["initialize_arrival_estimate_ms"] for case in record["startup"]] == [100] * 14


def test_redis_cleanup_uses_validated_session_ids_from_trace_data(tmp_path: Path):
    import json
    from types import SimpleNamespace

    from tests.e2e.acp import test_acpx_conformance as live

    first = "session-" + "1" * 32
    second = "session-" + "2" * 32
    top_level_decoy = "session-" + "3" * 32
    request = "gw-" + "4" * 32
    rows = [
        {
            "sessionId": "debug_1735776000",
            "timestamp": 1735776000010,
            "location": "server.py:process_request:entry",
            "data": {"method": "session/prompt", "session_id": first},
        },
        {
            "sessionId": "debug_1735776000",
            "timestamp": 1735776000020,
            "location": "debug_trace.py:log_provider_attempts",
            "data": {"session_id": first, "gateway_request_ids": [request, request + "*"]},
        },
        {
            "sessionId": "debug_1735776001",
            "timestamp": 1735776000030,
            "location": "server.py:process_request:entry",
            "data": {"method": "session/prompt", "session_id": second},
        },
        {"sessionId": top_level_decoy, "data": {"session_id": "session-*"}},
        {"sessionId": "debug_1735776002", "data": None},
    ]
    trace = tmp_path / "debug-acp.ndjson"
    trace.write_text("\n".join(map(json.dumps, rows)) + "\n", encoding="utf-8")
    calls = []

    def delete_run_state(session, requests):
        calls.append((session, set(requests)))
        return 1

    slot = SimpleNamespace(
        delete_run_state=delete_run_state,
        verify_redis=lambda: None,
        redis_keys=lambda _pattern: 0,
    )

    assert live._redis_cleanup(slot, trace) == {
        "after": 0,
        "keys_and_claims_deleted": 2,
        "sessions": 2,
        "gateway_requests": 1,
        "malformed_trace_rows": 0,
    }
    assert calls == [(first, {request}), (second, {request})]
