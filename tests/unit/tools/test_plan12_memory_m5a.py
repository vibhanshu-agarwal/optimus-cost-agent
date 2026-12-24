"""Plan 12.17 Task 1: the opening probe and crawl driver (guard, transport, receipts, checksum admission, verdicts, rehearsal)."""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import hashlib
import http.server
import json
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

import pytest

from context_engine.maven_model import parse_coordinate
from tools.plan12_memory import m5a_evaluate as ev
from tools.plan12_memory import m5a_probe as probe
from tools.plan12_memory import m5a_shape as shape

CONTRACT = Path(__file__).resolve().parents[2] / "fixtures" / "plan12_memory_m5a" / "probe-contract.json"
SOURCE = {"head": "git:" + "a" * 40, "dirty": False, "files": {"x": "hex:" + "b" * 64}}


@pytest.fixture(autouse=True)
def _pinned_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "source_identity", lambda root=None: dict(SOURCE))  # records compare before and after


@pytest.fixture
def contract() -> probe.Contract:
    return probe.load_contract(CONTRACT)


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def ok_transport(method: str, url: str, headers: Any, body: bytes | None, deadline: float, limit: int) -> probe.Reply:
    return probe.Reply(200, "text/plain", b"ok")


def guard(
    tmp_path: Path,
    *,
    hosts: tuple[str, ...] = probe.PROBE_HOSTS,
    sends: int = 3,
    seconds: float = 10.0,
    interval: float = 0.0,
    clock: Clock | None = None,
) -> probe.Guard:
    (tmp_path / "bodies").mkdir(parents=True, exist_ok=True)
    clock = clock or Clock()
    return probe.Guard(ok_transport, hosts, sends, seconds, interval, tmp_path / "bodies", clock=clock, sleep=clock.sleep)


# --- the guard and the HTTP transport ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://repo1.maven.org/maven2/x",
        "https://evil.repo1.maven.org/x",
        "https://repo1.maven.org.evil.example/x",
        "https://repo1.maven.org:8443/x",
        "https://user@repo1.maven.org/x",
        "https://example.org/x",
    ],
)
def test_guard_refuses_any_destination_outside_the_exact_released_hosts(tmp_path: Path, url: str) -> None:
    g = guard(tmp_path)
    with pytest.raises(probe.Stop, match="destination_refused"):
        g.send("GET", url, accept="*/*", purpose="t")
    assert g.sends == 0 and g.exchanges == []


def test_capture_guard_admits_central_only(tmp_path: Path) -> None:
    g = guard(tmp_path, hosts=probe.CAPTURE_HOSTS)
    with pytest.raises(probe.Stop):
        g.send("GET", "https://start.spring.io/", accept="*/*", purpose="t")
    assert g.send("GET", "https://repo1.maven.org/maven2/a", accept="*/*", purpose="t").status == 200


def test_guard_enforces_the_send_cap_the_deadline_the_start_rate_and_the_byte_limit(tmp_path: Path) -> None:
    clock = Clock()
    g = guard(tmp_path, sends=2, seconds=5.0, interval=0.25, clock=clock)
    g.send("GET", "https://repo1.maven.org/a", accept="*/*", purpose="t")
    g.send("GET", "https://repo1.maven.org/b", accept="*/*", purpose="t")
    assert clock.slept == [0.25]
    with pytest.raises(probe.Stop, match="send_cap"):
        g.send("GET", "https://repo1.maven.org/c", accept="*/*", purpose="t")
    late = guard(tmp_path / "late", sends=5, seconds=5.0, clock=(slow := Clock()))
    late.send("GET", "https://repo1.maven.org/a", accept="*/*", purpose="t")
    slow.now = 5.0
    with pytest.raises(probe.Stop, match="deadline"):
        late.send("GET", "https://repo1.maven.org/b", accept="*/*", purpose="t")
    assert late.sends == 1
    with pytest.raises(probe.Stop, match="body_too_large"):
        guard(tmp_path / "big").send("GET", "https://repo1.maven.org/a", accept="*/*", purpose="t", limit=1)


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        pass

    def do_GET(self) -> None:
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()
        elif self.path == "/slow":
            self.send_response(200)
            self.send_header("Content-Length", "400000")
            self.end_headers()
            for _ in range(40):
                self.wfile.write(b"x" * 10000)
                self.wfile.flush()
                time.sleep(0.05)
        elif self.path == "/drip":  # smaller than one read: a blocking read would wait for the whole body
            self.send_response(200)
            self.send_header("Content-Length", "3000")
            self.end_headers()
            for _ in range(30):
                self.wfile.write(b"x" * 100)
                self.wfile.flush()
                time.sleep(0.2)
        elif self.path == "/cut":
            self.send_response(200)
            self.send_header("Content-Length", "1000")
            self.end_headers()
            self.wfile.write(b"x" * 10)
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"missing")


@pytest.fixture
def server() -> Iterator[str]:
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def test_http_transport_returns_redirects_and_errors_as_replies_ignores_proxies_and_bounds_reading(
    server: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")  # a dead proxy: ignoring it is the only way these succeed
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    send = probe.http_transport()
    far = time.monotonic() + 30
    redirect = send("GET", f"{server}/redirect", {}, None, far, 1000)
    assert (redirect.status, redirect.location) == (302, "http://127.0.0.1:1/elsewhere")
    assert send("GET", f"{server}/nowhere", {}, None, far, 1000).body == b"missing"
    with pytest.raises(probe.Stop, match="deadline"):
        send("GET", f"{server}/slow", {}, None, time.monotonic() + 0.5, 10_000_000)
    with pytest.raises(probe.Stop, match="body_too_large"):
        send("GET", f"{server}/slow", {}, None, far, 15000)
    started = time.monotonic()
    with pytest.raises(probe.Stop, match="deadline"):
        send("GET", f"{server}/drip", {}, None, started + 1.0, 10_000)
    assert time.monotonic() - started < 3.0  # the 6-second drip is cut near its deadline
    with pytest.raises(probe.Stop, match="transport_IncompleteRead"):
        send("GET", f"{server}/cut", {}, None, far, 10000)
    with pytest.raises(probe.Stop, match="transport_"):
        send("GET", "http://127.0.0.1:1/refused", {}, None, far, 1000)


def test_needles_match_on_a_version_boundary_only() -> None:
    assert probe.needle_present("<td>4.1.x</td>", "4.1")
    assert not probe.needle_present("<td>3.4.1</td>", "4.1")
    assert not probe.needle_present("<td>4.10</td>", "4.1")
    assert probe.needle_present("requires Java 17 or later", "Java 17")


# --- rehearsal and probe verdicts -------------------------------------------------------------------------------------------


def test_rehearsal_runs_both_phases_end_to_end_within_the_released_caps_and_says_it_is_a_rehearsal(tmp_path: Path) -> None:
    assert probe.main(["--phase", "rehearsal", "--contract", str(CONTRACT), "--output", str(tmp_path / "out")]) == 0
    record = json.loads((tmp_path / "out" / "probe" / "initializr-probe.json").read_bytes())
    assert record["mode"] == "rehearsal" and record["aborted"] is None
    assert set(record["verdicts"].values()) == {"PASS"}
    assert record["sends"] <= probe.PROBE_CAPS["max_sends"]
    assert {probe.urlsplit(item["url"]).hostname for item in record["exchanges"]} == set(probe.PROBE_HOSTS)
    assert "org.springframework.boot:spring-boot-starter-webmvc:4.1.0" in record["facts"]["pinned_roots"]
    capture = json.loads((tmp_path / "out" / "capture" / "capture.json").read_bytes())
    assert capture["mode"] == "rehearsal" and capture["verdict"] == "PASS" and capture["frontier"] == []
    assert all(probe.urlsplit(item["url"]).hostname == "repo1.maven.org" for item in capture["exchanges"])
    for model in capture["models"]:
        assert (tmp_path / "out" / "capture" / "bodies" / model["pom_sha256"].removeprefix("hex:")).is_file()


def test_output_must_be_fresh(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "x").write_text("")
    with pytest.raises(probe.Refused):
        probe.main(["--phase", "rehearsal", "--contract", str(CONTRACT), "--output", str(tmp_path / "out")])


def _wrap(contract: probe.Contract, change: Callable[[str, probe.Reply], probe.Reply | None]) -> probe.Transport:
    inner = probe.rehearsal_transport(contract)

    def send(method: str, url: str, headers: Any, body: bytes | None, deadline: float, limit: int) -> probe.Reply:
        reply = inner(method, url, headers, body, deadline, limit)
        return change(url, reply) or reply

    return send


def _probe(tmp_path: Path, contract: probe.Contract, transport: probe.Transport | None = None) -> tuple[Path, dict[str, Any]]:
    out = probe.fresh(tmp_path / "probe")
    record = probe.phase_probe(contract, out, transport or probe.rehearsal_transport(contract), None, SOURCE, "rehearsal")
    return out, record


def test_a_descriptor_that_differs_from_the_source_table_fails_initializr(tmp_path: Path, contract: probe.Contract) -> None:
    def old_starter(url: str, reply: probe.Reply) -> probe.Reply | None:
        if "/pom.xml" in url and reply.status == 200:
            return probe.Reply(200, reply.content_type, reply.body.replace(b"spring-boot-starter-webmvc<", b"spring-boot-starter-web<"))
        return None

    _, record = _probe(tmp_path, contract, _wrap(contract, old_starter))
    assert record["checks"]["initializr"]["web_descriptor"]["result"] == "FAIL"
    assert record["verdicts"]["initializr"] == "UNKNOWN"


def test_a_check_skipped_for_a_missing_prerequisite_is_an_unrun_row_and_blocks_pass(tmp_path: Path, contract: probe.Contract) -> None:
    def no_metadata(url: str, reply: probe.Reply) -> probe.Reply | None:
        return probe.Reply(503, "text/plain", b"") if "/dependencies?" in url else None

    _, record = _probe(tmp_path, contract, _wrap(contract, no_metadata))
    assert record["checks"]["spring"]["cloud_support_page"]["result"] == "UNRUN"
    assert record["checks"]["central"]["boms_and_sidecars"]["result"] == "UNRUN"
    assert record["verdicts"] == {"initializr": "UNKNOWN", "central": "UNRUN", "spring": "UNKNOWN", "osv": "PASS"}
    assert "pinned_roots" not in record["facts"]


def test_a_transport_failure_is_recorded_and_an_abort_still_writes_the_record(tmp_path: Path, contract: probe.Contract) -> None:
    def cut(url: str, reply: probe.Reply) -> probe.Reply | None:
        if "querybatch" in url:
            raise probe.Stop("transport_IncompleteRead")
        if "/v1/query" in url:
            raise KeyboardInterrupt
        return None

    out = probe.fresh(tmp_path / "probe")
    with pytest.raises(KeyboardInterrupt):
        probe.phase_probe(contract, out, _wrap(contract, cut), None, SOURCE, "rehearsal")
    record = json.loads((out / "initializr-probe.json").read_bytes())
    assert record["aborted"] == "KeyboardInterrupt" and record["sends"] == 14
    assert record["exchanges"][-2]["outcome"] == "transport_IncompleteRead"


# --- the capture ------------------------------------------------------------------------------------------------------------


def _capture(tmp_path: Path, contract: probe.Contract, transport: probe.Transport, *, sends: int = 800) -> dict[str, Any]:
    probe_dir, record = _probe(tmp_path, contract)
    roots = probe.proposed_roots(record)
    _, workspace = probe.prepare_capture(contract, probe_dir, roots, "rehearsal")
    out = probe.fresh(tmp_path / "capture")
    g = probe.Guard(transport, probe.CAPTURE_HOSTS, sends, 900.0, 0.0, out / "bodies")
    return probe.run_capture(roots, workspace, g) | {"sends": g.sends}


def test_checksum_failure_admits_nothing_and_stops_only_that_frontier(tmp_path: Path, contract: probe.Contract) -> None:
    def corrupt(url: str, reply: probe.Reply) -> probe.Reply | None:
        return probe.Reply(200, "text/plain", b"0" * 40) if url.endswith("spring-boot-starter-web-4.1.0.pom.sha1") else None

    result = _capture(tmp_path, contract, _wrap(contract, corrupt))
    assert "org.springframework.boot:spring-boot-starter-web:4.1.0" not in {model["coordinate"] for model in result["models"]}
    assert {stop["reason"] for stop in result["frontier"]} == {"checksum"}
    assert result["verdict"] == "PARTIAL" and result["faults"] == ["checksum"]
    assert "org.apache.logging.log4j:log4j-core:2.14.1" in {model["coordinate"] for model in result["models"]}


@pytest.mark.parametrize(("status", "reason"), [(429, "status_429"), (403, "status_403"), (503, "status_503")])
def test_a_rate_limit_refusal_or_server_error_stops_the_whole_crawl(
    tmp_path: Path, contract: probe.Contract, status: int, reason: str
) -> None:
    result = _capture(tmp_path, contract, _wrap(contract, lambda url, reply: probe.Reply(status, "text/plain", b"")))
    assert result["stopped"] == reason and result["verdict"] == "PARTIAL" and result["sends"] == 1


def test_a_missing_pinned_root_fails_the_capture(tmp_path: Path, contract: probe.Contract) -> None:
    def gone(url: str, reply: probe.Reply) -> probe.Reply | None:
        return probe.Reply(404, "text/plain", b"") if "log4j-core-2.14.1.pom" in url else None

    result = _capture(tmp_path, contract, _wrap(contract, gone))
    assert result["verdict"] == "PARTIAL" and "org.apache.logging.log4j:log4j-core:2.14.1" in result["root_faults"]


def test_a_rejected_pom_is_fetched_once(tmp_path: Path, contract: probe.Contract) -> None:
    calls: list[str] = []
    body = b"<project><modelVersion>3.0.0</modelVersion><artifactId>x</artifactId></project>"

    def bad(url: str, reply: probe.Reply) -> probe.Reply | None:
        calls.append(url)
        if url.endswith("spring-boot-dependencies-4.1.0.pom"):
            return probe.Reply(200, "text/xml", body)
        if url.endswith("spring-boot-dependencies-4.1.0.pom.sha1"):
            return probe.Reply(200, "text/plain", probe.hashlib.sha1(body, usedforsecurity=False).hexdigest().encode())
        return None

    result = _capture(tmp_path, contract, _wrap(contract, bad))
    assert sum(url.endswith("spring-boot-dependencies-4.1.0.pom") for url in calls) == 1
    assert result["verdict"] == "PARTIAL"


def test_send_cap_mid_crawl_preserves_partial_evidence(tmp_path: Path, contract: probe.Contract) -> None:
    result = _capture(tmp_path, contract, probe.rehearsal_transport(contract), sends=5)
    assert result["sends"] == 5 and result["stopped"] == "send_cap" and result["verdict"] == "PARTIAL"
    assert len(result["models"]) == 2


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (
            b"<artifactId>spring-boot-starter-webmvc</artifactId>",
            b"<artifactId>spring-boot-starter-webmvc</artifactId><version>9</version>",
        ),
        (b"<java.version>", b"<other.version>1</other.version><java.version>"),
        (b"<artifactId>spring-boot-starter-webmvc</artifactId>", b"<artifactId>unpinned-starter</artifactId>"),
    ],
    ids=["explicit-version", "extra-property", "unpinned-starter"],
)
def test_generated_descriptors_add_no_crawl_authority(tmp_path: Path, contract: probe.Contract, old: bytes, new: bytes) -> None:
    probe_dir, record = _probe(tmp_path, contract)
    roots = probe.proposed_roots(record)
    path = probe_dir / "bodies" / record["facts"]["web_descriptor"]["body_sha256"].removeprefix("hex:")
    body = path.read_bytes().replace(old, new, 1)
    record["facts"]["web_descriptor"]["body_sha256"] = f"hex:{probe.sha256(body)}"
    (probe_dir / "bodies" / probe.sha256(body)).write_bytes(body)
    with pytest.raises(probe.Refused, match="no crawl authority"):
        probe.workspace_roots(record, probe_dir / "bodies", roots)
    with pytest.raises(probe.Refused, match="pin each required root"):
        probe.check_roots(tuple(root for root in roots if root.artifact != "spring-cloud-starter-config"))


def test_a_live_capture_refuses_a_rehearsal_probe_record_and_other_roots(tmp_path: Path, contract: probe.Contract) -> None:
    probe_dir, record = _probe(tmp_path, contract)
    roots = probe.proposed_roots(record)
    with pytest.raises(probe.Refused, match="needs a live probe record"):
        probe.prepare_capture(contract, probe_dir, roots, "live")
    with pytest.raises(probe.Refused, match="differ from the roots"):
        probe.prepare_capture(contract, probe_dir, roots[:-1], "rehearsal")
    path = probe_dir / "initializr-probe.json"
    for change in ({"aborted": "KeyboardInterrupt"}, {"source_stable": False}):
        path.write_text(json.dumps({**record, **change}), encoding="utf-8")
        with pytest.raises(probe.Refused, match="aborted or its source changed"):
            probe.prepare_capture(contract, probe_dir, roots, "rehearsal")


# --- receipts ---------------------------------------------------------------------------------------------------------------


def _receipt(tmp_path: Path, contract: probe.Contract, out: Path, **changes: Any) -> Path:
    data = {
        "schema": probe.RECEIPT_SCHEMA,
        "phase": "probe",
        "contract_sha256": f"hex:{contract.digest}",
        "source_head": SOURCE["head"],
        "source_files": SOURCE["files"],
        "hosts": list(probe.PROBE_HOSTS),
        "max_sends": 16,
        "max_seconds": 90.0,
        "min_interval_seconds": 0.0,
        "output": out.resolve().as_posix(),
        "receipt_id": "r-1",
        "released_by": "operator",
        "release_quote": "Start + release both (Recommended)",
        "released_utc": "2026-12-04T00:00:00Z",
        **changes,
    }
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_receipt_binds_phase_contract_source_caps_and_output_and_is_single_use_by_id(tmp_path: Path, contract: probe.Contract) -> None:
    out = tmp_path / "out"
    for change in (
        {"phase": "capture"},
        {"contract_sha256": "hex:" + "c" * 64},
        {"source_head": "git:" + "d" * 40},
        {"max_sends": 17},
        {"hosts": ["example.org"]},
        {"output": (tmp_path / "elsewhere").as_posix()},
    ):
        with pytest.raises(probe.Refused, match="does not bind"):
            probe.check_receipt(_receipt(tmp_path, contract, out, **change), "probe", contract, SOURCE, out, {})
    with pytest.raises(probe.Refused, match="clean checkout"):
        probe.check_receipt(_receipt(tmp_path, contract, out), "probe", contract, {**SOURCE, "dirty": True}, out, {})
    path = _receipt(tmp_path, contract, out)
    assert probe.check_receipt(path, "probe", contract, SOURCE, out, {})["receipt_id"] == "r-1"
    copy = tmp_path / "copy.json"
    copy.write_bytes(path.read_bytes())
    with pytest.raises(probe.Refused, match="already consumed"):
        probe.check_receipt(copy, "probe", contract, SOURCE, out, {})


def test_capture_gates_run_before_its_receipt_is_consumed(tmp_path: Path, contract: probe.Contract) -> None:
    probe_dir, record = _probe(tmp_path, contract)
    out = tmp_path / "capture"
    receipt = _receipt(tmp_path, contract, out, phase="capture", roots=record["facts"]["pinned_roots"])
    with pytest.raises(probe.Refused, match="needs a live probe record"):
        probe.main(
            [
                "--phase",
                "capture",
                "--contract",
                str(CONTRACT),
                "--receipt",
                str(receipt),
                "--probe-output",
                str(probe_dir),
                "--output",
                str(out),
            ]
        )
    assert not (tmp_path / "r-1.consumed").exists()


def test_the_capture_receipt_binds_the_workspace_roots_that_enter(tmp_path: Path, contract: probe.Contract) -> None:
    probe_dir, record = _probe(tmp_path, contract)
    roots = probe.proposed_roots(record)
    _, workspace = probe.prepare_capture(contract, probe_dir, roots, "rehearsal")
    assert len(workspace) == 2
    out = tmp_path / "capture"
    extra = {"probe_sha256": "hex:" + "c" * 64, "roots": [str(r) for r in roots]}
    bound = {**extra, "workspace_roots": probe.workspace_digests(workspace)}
    caps = {"hosts": list(probe.CAPTURE_HOSTS), "max_sends": 800, "max_seconds": 900.0, "min_interval_seconds": 0.25}
    unbound = _receipt(tmp_path, contract, out, phase="capture", **caps, **extra, workspace_roots={})
    with pytest.raises(probe.Refused, match="workspace_roots"):
        probe.check_receipt(unbound, "capture", contract, SOURCE, out, bound)
    exact = _receipt(tmp_path, contract, out, phase="capture", receipt_id="r-2", **caps, **bound)
    assert probe.check_receipt(exact, "capture", contract, SOURCE, out, bound)["receipt_id"] == "r-2"


def test_bom_version_resolution_refuses_anything_but_literal_project_version_or_own_property() -> None:
    model = probe.project_pom(
        b'<project xmlns="http://maven.apache.org/POM/4.0.0"><groupId>g</groupId><artifactId>a</artifactId><version>1.2.3</version>'
        b"<properties><x.version>4.5.6</x.version></properties></project>"
    )
    identity = parse_coordinate("g:a:1.2.3")
    assert probe._resolve("${project.version}", model, identity) == "1.2.3"
    assert probe._resolve("${x.version}", model, identity) == "4.5.6"
    assert probe._resolve("7.8.9", model, identity) == "7.8.9"
    with pytest.raises(probe.CoordinateRejected):
        probe._resolve("${env.HOME}", model, identity)


# Task 6: the shape checker shared by the gold-side twin round and the qualification guard.

EDGE = {"type": "tuple", "items": [{"type": "string"}, {"type": "string"}, {"any_of": [{"type": "string"}, {"type": "null"}]}]}
CASE = {
    "type": "object",
    "required": {
        "nodes": {"type": "array", "items": {"type": "string"}},
        "edges": {"type": "array", "items": EDGE},
        "count": {"type": "integer"},
    },
    "optional": {"paths": {"type": "map", "values": {"type": "array", "items": {"type": "string"}}}},
}
GOOD = {"nodes": ["a:b:1"], "edges": [["a:b:1", "c:d:2", None], ["a:b:1", "e:f:3", "test"]], "count": 2, "paths": {"secret-key": ["a"]}}


def test_shape_spec_grammar_is_strict() -> None:
    assert shape.check_spec(CASE) == []
    assert shape.check_spec({"type": "object", "required": {"a": {"type": "string"}}, "optional": {"a": {"type": "string"}}})
    assert shape.check_spec({"type": "string", "items": {"type": "string"}})
    assert shape.check_spec({"type": "tuple", "items": []})
    assert shape.check_spec({"any_of": [{"type": "integer"}, {"type": "number"}]}), "integer and number would both match 1"
    assert shape.check_spec({"any_of": [{"type": "object"}, {"type": "map", "values": {"type": "string"}}]})
    assert shape.check_spec({"type": "decimal"})


def test_shape_conforms_finds_each_departure_by_path_only() -> None:
    assert shape.conforms(GOOD, CASE) == []
    bad = {"nodes": [1], "edges": [["x", "y"]], "count": True, "paths": {"secret-key": "z"}, "extra": "value-1"}
    problems = shape.conforms(bad, CASE)
    assert problems == sorted(
        [
            "$: unknown field",
            "$.count: expected integer, found boolean",
            "$.edges[]: tuple length differs",
            "$.nodes[]: expected string, found integer",
            "$.paths{}: expected array, found string",
        ]
    )
    text = " ".join(problems)
    assert "secret-key" not in text and "value-1" not in text and "extra" not in text, "findings never carry values or data keys"
    assert shape.conforms({"nodes": [], "edges": []}, CASE) == ["$.count: missing"]
    assert shape.conforms({**GOOD, "count": 2.0}, CASE) == ["$.count: expected integer, found number"]
    assert shape.conforms(3, {"type": "number"}) == []


def test_shape_unexercised_names_every_unpopulated_branch() -> None:
    assert shape.unexercised([GOOD], CASE) == ["$.paths!absent"], "an optional field must also be seen absent"
    sparse = {"nodes": [], "edges": [["a", "b", None]], "count": 0}
    assert shape.unexercised([sparse], CASE) == ["$.edges[][2]|string", "$.nodes[]", "$.paths", "$.paths{}", "$.paths{}[]"]
    other = {"nodes": ["n"], "edges": [["a", "b", "x"]], "count": 1, "paths": {"k": ["p"]}}
    assert shape.unexercised([sparse, other], CASE) == [], "populated is judged across a gold case's mirrors"


def test_shape_findings_never_count_elements() -> None:
    # Fable 5.2 (v3 check, 4): one finding per failing element would disclose a gold list's length
    for n in (1, 4, 9):
        assert shape.conforms({"nodes": [1] * n, "edges": [], "count": 0}, CASE) == ["$.nodes[]: expected string, found integer"]
    assert shape.conforms({"nodes": [], "edges": [["a"]] * 3, "count": 0}, CASE) == ["$.edges[]: tuple length differs"]


def test_shape_field_names_have_a_grammar() -> None:
    # Fable 5.2 (v3 check, 5): a data key filed as a field name, or a dotted name masking a nested one, is refused
    assert shape.check_spec({"type": "object", "required": {"a.b": {"type": "string"}}})
    assert shape.check_spec({"type": "object", "optional": {"org.x:y:1": {"type": "string"}}})
    assert shape.check_spec({"type": "object", "required": {"": {"type": "string"}}})
    assert shape.check_spec({"type": "object", "required": {"ok_name-1": {"type": "string"}}}) == []


MIXED = {"type": "object", "required": {"kind": {"type": "string"}}, "rest": {"type": "array", "items": {"type": "string"}}}


def test_an_object_with_rest_holds_format_fields_and_data_keys_side_by_side() -> None:
    # round 150 diagnosis 2 (mixed_keys): a gold object pairs named fields with data keys, which no other spec expresses
    assert shape.check_spec(MIXED) == []
    assert shape.check_spec({**MIXED, "rest": {"type": "decimal"}}) == ["${}: unknown type"]
    assert shape.check_spec({"type": "map", "values": {"type": "string"}, "rest": {"type": "string"}}), "rest is for objects only"
    assert shape.conforms({"kind": "k", "org.x:y:1": ["a"], "other/path": []}, MIXED) == []
    problems = shape.conforms({"kind": 1, "org.x:y:1": "secret-value"}, MIXED)
    assert problems == ["$.kind: expected string, found integer", "${}: expected array, found string"]
    assert "org.x" not in " ".join(problems) and "secret" not in " ".join(problems), "data keys and values stay out of findings"
    assert shape.conforms({"org.x:y:1": []}, MIXED) == ["$.kind: missing"], "rest never stands in for a required field"
    assert shape.unexercised([{"kind": "k"}], MIXED) == ["${}", "${}[]"], "the data part must be seen populated"
    assert shape.unexercised([{"kind": "k"}, {"kind": "j", "d": ["x"]}], MIXED) == []
    assert shape.conforms({"kind": "k", "d": []}, {k: v for k, v in MIXED.items() if k != "rest"}) == ["$: unknown field"]


def test_an_any_part_says_nothing_about_its_value() -> None:
    # round 150 run 8 (grammar 4): a part no public rule shapes is stated as `any`, never narrowed to the gold's instance
    spec = {"type": "object", "required": {"body": {"type": "any"}}}
    assert shape.check_spec(spec) == []
    assert shape.check_spec({"type": "any", "items": {"type": "string"}}), "any takes no other member"
    assert shape.check_spec({"any_of": [{"type": "any"}, {"type": "null"}]}), "any would shadow every alternative"
    for body in ({}, [], "", 0, None, True, {"x": [1]}):
        assert shape.conforms({"body": body}, spec) == []
    assert shape.unexercised([{"body": {}}], spec) == [], "any has no branch to populate"
    assert shape.conforms({}, spec) == ["$.body: missing"]


# Task 6: the evaluator (control V1). The corpus lives in the round-145 kit, so these tests build a small kit of their own.

TWIN = Path(__file__).resolve().parents[3] / "reports" / "plan12-memory-m5a" / "sealed-set" / "rehearsal-twin.json"
CONTROL_ID = "control-jackson-yaml-public-subtree"


def _twin_control() -> dict[str, Any]:
    return json.loads(TWIN.read_text(encoding="utf-8"))["cases"][CONTROL_ID]


def test_evaluate_strict_json_refuses_duplicate_keys_and_non_json_constants() -> None:
    assert ev.strict_json(b'{"a": [1, null]}') == {"a": [1, None]}
    for raw in (b'{"a": 1, "a": 2}', b'{"a": NaN}', b'{"a": Infinity}'):
        with pytest.raises(ValueError):
            ev.strict_json(raw)


def test_evaluate_compares_graphs_by_resolved_coordinates() -> None:
    expected = _twin_control()
    # the same graph indexed another way: non-root coordinates reversed, every index rewritten to match
    order = [0, *reversed(range(1, len(expected["coordinates"])))]
    moved = {old: new for new, old in enumerate(order)}
    same = copy.deepcopy(expected)
    same["coordinates"] = [expected["coordinates"][i] for i in order]
    same["edges"] = [[moved[a], moved[b], scope] for a, b, scope in expected["edges"]]
    same["paths"] = {
        "all_for_target": [[moved[i] for i in path] for path in expected["paths"]["all_for_target"]],
        "direct": [moved[i] for i in expected["paths"]["direct"]],
        "multi_hop": [moved[i] for i in expected["paths"]["multi_hop"]],
    }
    assert ev.compare(expected, same) == []
    raw = copy.deepcopy(expected)
    raw["coordinates"] = [expected["coordinates"][i] for i in order]  # indices left as they were: another graph
    assert {"edges", "paths"} <= set(ev.compare(expected, raw))
    assert ev.gates_tripped(expected, {**expected, "coverage": "complete"}, ev.GRAPH_GATES) == {"completeness"}


def test_evaluate_fuzz_trips_the_intended_gate_for_every_mutation_and_its_revert_misses(monkeypatch: pytest.MonkeyPatch) -> None:
    cases = {CONTROL_ID: _twin_control()}
    result = ev.fuzz(cases, ev.GRAPH_GATES, {})
    assert result["all_detected"] and not result["empty_classes"] and result["mutations"] > 100
    # revert check: gates that trip on nothing let every mutation through, and the fuzz says so
    monkeypatch.setattr(ev, "gates_tripped", lambda expected, actual, gate_of: set())
    blind = ev.fuzz(cases, ev.GRAPH_GATES, {})
    assert not blind["all_detected"] and len(blind["missed"]) == result["mutations"]


def _kit(tmp: Path, *, body: bytes = b"<project/>") -> tuple[Path, Path]:
    """A repository with a manifest pinning a one-exchange corpus, and the kit holding that body."""
    repo, kit = tmp / "repo", tmp / "kit"
    (kit / "bodies").mkdir(parents=True)
    (kit / "bodies" / "b").write_bytes(body)
    digest = "hex:" + hashlib.sha256(b"<project/>").hexdigest()
    index = {
        "schema": "plan12-memory-m5a.corpus-index.v1",
        "exchanges": [
            {
                "method": "GET",
                "url": "https://x/a.pom",
                "status": 200,
                "started_utc": "2026-12-04T18:55:35.405405Z",
                "body_sha256": digest,
                "body_path": "bodies/b",
            }
        ],
        "workspace_roots": {},
    }
    files = {
        "index.json": index,
        "contract.json": {"corpus_index_sha256": None},
        "twin.json": {"schema": ev.TWIN_SCHEMA, "cases": {CONTROL_ID: _twin_control()}},
        "witness.json": {"cases": {"4": {"input_witness_sha256": [digest]}}},
    }
    files["contract.json"]["corpus_index_sha256"] = "hex:" + hashlib.sha256(ev.canonical(index)).hexdigest()
    manifest: dict[str, Any] = {
        "schema": ev.MANIFEST_SCHEMA,
        "case_shapes": None,
        "shape_checker": "git:" + "f" * 40,
        "codec": "git:" + "f" * 40,
        "controls": {},
    }
    for name, value in files.items():
        data = ev.canonical(value)
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_bytes(data)
        entry = {"path": name, "sha256": "hex:" + hashlib.sha256(data).hexdigest()}
        manifest[
            {"index.json": "corpus_index", "contract.json": "contract", "twin.json": "twin", "witness.json": "frontier_witness"}[name]
        ] = entry
    (repo / ev.MANIFEST).parent.mkdir(parents=True)
    (repo / ev.MANIFEST).write_bytes(ev.canonical(manifest))
    return repo, kit


def test_evaluate_rehearsal_reports_custody_faults_by_class_and_exits_nonzero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "_git", lambda repository, *args: "f" * 40)
    monkeypatch.setattr(ev, "replay_twin_case", lambda loaded, case: ev._expected(case))  # the producers are tested elsewhere
    monkeypatch.setattr(ev, "input_only", lambda loaded, repo: ev.judge_predicates(_summaries(), "incomplete, with notes"))
    real_obligations = ev.obligations
    monkeypatch.setattr(ev, "obligations", lambda loaded: {**real_obligations(loaded), "held": {"7:14": "no field"}})
    repo, kit = _kit(tmp_path)
    monkeypatch.chdir(repo)
    args = ["--phase", "rehearsal", "--contract", "contract.json", "--kit", str(kit), "--output", str(tmp_path / "out.json")]
    assert ev.main(args) == 1, "the case shapes are not pinned yet, so the rehearsal must not pass"
    report = json.loads((tmp_path / "out.json").read_bytes())
    assert report["required"] == {
        "case6_host_equals_corpus_walk": False,  # the stubbed input-only replay runs no host path
        "case_shapes_pinned": False,
        "codec_covers_shapes": False,  # no pinned shapes: nothing to cover
        "custody": True,
        "every_gate_controlled_and_rejected": False,  # the frontier and parser gates wait on the round-150 mirrors and shapes
        "fuzz_all_detected": True,
        "independent_records_match": False,  # no section 8 records pinned in this kit
        "input_only_predicates": True,
        "j5_case5_shares_case4_input": False,  # the stubbed input-only replay computes no J5
        "nothing_held": False,  # a held rejection keeps the rehearsal from passing
        "opening_controls": False,  # no case 6 mirror: X3's controls never ran, and none-run never passes
        "d3_unrun_pinned": False,  # this kit pins no repair set
        "section5_rejections": False,  # no pinned shapes: no mirror's rejections ran
        "twin_cases_match": True,
    }
    assert report["held"] == {"rejection 7:14": "no field", **{f"record {k}": v for k, v in ev.HELD_RECORDS.items()}}
    assert report["gold_opened"] is False
    with pytest.raises(ev.Refused):
        ev.main(args)  # the output must be fresh
    (kit / "bodies" / "b").write_bytes(b"<project>changed</project>")
    assert ev.load(Path("contract.json"), kit, repo).custody["corpus_bodies"] == "substituted: 1"
    (kit / "bodies" / "b").unlink()
    assert ev.load(Path("contract.json"), kit, repo).custody["corpus_rows"] == "corpus_malformed: 1"
    (repo / "twin.json").write_bytes(b"{}\n")
    with pytest.raises(ev.Refused, match="substituted"):
        ev.load(Path("contract.json"), kit, repo)


def test_the_codec_is_pinned_by_its_blob_like_the_shape_checker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 8 design v2 (Fable finding 3): the codec that scores the opening is the one the manifest pins at HEAD."""
    blobs = {"HEAD:tools/plan12_memory/m5a_shape.py": "f" * 40, "HEAD:tools/plan12_memory/m5a_codec.py": "f" * 40}
    monkeypatch.setattr(ev, "_git", lambda repository, *args: blobs[args[-1]])
    repo, kit = _kit(tmp_path)
    monkeypatch.chdir(repo)
    assert ev.load(Path("contract.json"), kit, repo).custody["codec"] == "PASS"
    blobs["HEAD:tools/plan12_memory/m5a_codec.py"] = "e" * 40
    assert ev.load(Path("contract.json"), kit, repo).custody["codec"] == "substituted"


def test_a_control_is_pinned_beside_the_kit_and_never_from_the_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "_git", lambda repository, *args: "f" * 40)
    repo, kit = _kit(tmp_path)
    data = b'{"schema": "plan12-memory-m5a.control.v1"}\n'
    (tmp_path / "released" / "controls").mkdir(parents=True)
    (tmp_path / "released" / "controls" / "x.json").write_bytes(data)
    (repo / "x.json").write_bytes(data)
    manifest = json.loads((repo / ev.MANIFEST).read_bytes())

    def custody(entry: dict[str, Any]) -> str:
        (repo / ev.MANIFEST).write_bytes(ev.canonical({**manifest, "controls": {"x": entry}}))
        return ev.load(Path("contract.json"), kit, repo).custody["control x"]

    monkeypatch.chdir(repo)
    pin = "hex:" + hashlib.sha256(data).hexdigest()
    assert custody({"kit_path": "released/controls/x.json", "sha256": pin}) == "PASS"
    assert custody({"kit_path": "released/controls/x.json", "sha256": "hex:" + "0" * 64}) == "substituted"
    assert custody({"path": "x.json", "sha256": pin}) == "corpus_malformed: not a kit-pinned control", "a repository copy is refused"
    assert custody({"kit_path": "../repo/x.json", "sha256": pin}) == "corpus_malformed: not a kit-pinned control"
    assert custody({"kit_path": str(repo / "x.json"), "sha256": pin}) == "corpus_malformed: not a kit-pinned control"


def _mirror_world(tmp: Path, *, corpus_urls: tuple[str, ...] = (), twice: bool = False) -> ev.Loaded:
    """A synthetic mirror: one workspace POM declaring a model of an invented group, and a transport control serving that
    model and its exact `.sha1`, each reply with its own observed time."""
    pom = b"<project><modelVersion>4.0.0</modelVersion><groupId>dev.test.alpha</groupId><artifactId>gear</artifactId><version>1.0.0</version></project>"
    url = f"{ev.CENTRAL}dev/test/alpha/gear/1.0.0/gear-1.0.0.pom"
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": "2026-12-05T09:00:00.123456Z"}
    rows = [{**row, "url": url, "reply_body": pom.decode()}, {**row, "url": url + ".sha1", "reply_body": hashlib.sha1(pom).hexdigest()}]
    workspace = (
        "<project><modelVersion>4.0.0</modelVersion><groupId>dev.test.alpha.workspace</groupId><artifactId>root</artifactId>"
        "<version>1.0.0</version><dependencies><dependency><groupId>dev.test.alpha</groupId><artifactId>gear</artifactId>"
        "<version>1.0.0</version></dependency></dependencies></project>"
    )
    controls = {
        "models": {"schema": ev.CONTROL_SCHEMA, "name": "models", "kind": "transport", "payload": rows + rows[:1] * twice},
        "reader": {"schema": ev.CONTROL_SCHEMA, "name": "reader", "kind": "reader", "payload": {"files": {"pom.xml": workspace}}},
    }
    (tmp / "controls").mkdir(parents=True)
    for name, value in controls.items():
        (tmp / "controls" / f"{name}.json").write_text(json.dumps(value), encoding="utf-8")
    manifest = {"controls": {name: {"kit_path": f"controls/{name}.json"} for name in controls}}
    index = {"exchanges": [{"method": "GET", "url": u} for u in corpus_urls]}
    contract = {"evaluation_date_utc": "2026-12-05", "cutoff_utc": "2026-12-04T18:58:29.657329Z"}
    return ev.Loaded(manifest, contract, {}, None, {}, index, controls, tmp / "kit", {})


def test_a_mirror_replays_its_controls_through_the_host_service_with_its_own_groups_listed(tmp_path: Path) -> None:
    loaded = _mirror_world(tmp_path)
    with ev.mirror_session(loaded, ["reader", "models"]) as (session, record):
        closure = session.estimate(phase="explicit").closure
    assert sorted(map(str, closure.nodes)) == ["dev.test.alpha.workspace:root:1.0.0", "dev.test.alpha:gear:1.0.0"]
    assert not closure.frontier
    assert record["synthetic_groups"] == ["dev.test.alpha"] and record["policy_sha256"].startswith("hex:")


def _conflict_world(tmp: Path) -> ev.Loaded:
    """Case 6's shape on the host path: the root declares p and q; p asks for z:1 and q for z:2, both unmanaged, so z stops
    as a conflict and nothing below it (z:1 asks for w:1) may be read in any wave. q has a parent, so z:2 is known a wave
    after z:1 (the starter's slf4j skew): the client's admission walk then asks for z:1, the host's wave loop must not."""
    loaded = _mirror_world(tmp)

    def model(gav: str, deps: str = "", parent: str = "") -> bytes:
        g, a, v = gav.split(":")
        body = f"<groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
        if parent:
            pg, pa, pv = parent.split(":")
            body = f"<parent><groupId>{pg}</groupId><artifactId>{pa}</artifactId><version>{pv}</version></parent>{body}"
        return f"<project><modelVersion>4.0.0</modelVersion>{body}<dependencies>{deps}</dependencies></project>".encode()

    def dep(gav: str) -> str:
        g, a, v = gav.split(":")
        return f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version></dependency>"

    poms = {
        "dev.test.alpha:p:1": model("dev.test.alpha:p:1", dep("dev.test.alpha:z:1")),
        "dev.test.alpha:q:1": model("dev.test.alpha:q:1", dep("dev.test.alpha:z:2"), parent="dev.test.alpha:qp:1"),
        "dev.test.alpha:qp:1": model("dev.test.alpha:qp:1"),
        "dev.test.alpha:z:1": model("dev.test.alpha:z:1", dep("dev.test.alpha:w:1")),
        "dev.test.alpha:z:2": model("dev.test.alpha:z:2"),
        "dev.test.alpha:w:1": model("dev.test.alpha:w:1"),
    }
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": "2026-12-05T09:00:00.123456Z"}
    for gav, data in poms.items():
        g, a, v = gav.split(":")
        url = f"{ev.CENTRAL}{g.replace('.', '/')}/{a}/{v}/{a}-{v}.pom"
        loaded.controls["models"]["payload"] += [
            {**row, "url": url, "reply_body": data.decode()},
            {**row, "url": url + ".sha1", "reply_body": hashlib.sha1(data).hexdigest()},
        ]
    root = model("dev.test.alpha.workspace:root:1.0.0", dep("dev.test.alpha:p:1") + dep("dev.test.alpha:q:1"))
    loaded.controls["reader"]["payload"]["files"]["pom.xml"] = root.decode()
    (tmp / "controls" / "models.json").write_text(json.dumps(loaded.controls["models"]), encoding="utf-8")
    return loaded


def _through_cut(loaded: ev.Loaded) -> tuple[bool, list[dict[str, Any]], list[Any]]:
    with ev.mirror_session(loaded, ["reader", "models"]) as (session, record), ev.traced_reads() as trace:
        replay = ev.host_replay(session)
    summary = ev.summarize(replay)
    assert {s for r, s in summary["frontier"] if r == "unmanaged_conflict"} == {"dev.test.alpha:z:1", "dev.test.alpha:z:2"}
    return ev.case6_predicates(summary, {"conflicts": [], "scope_invariant": []})["through_cut"], trace, record["matched"]


def _inject(monkeypatch: pytest.MonkeyPatch, *, cached: bool) -> None:
    """Q3'' (test scope only): at the host walker's discovery point, once p:1 is asked for, also ask for z:1, a stopped
    subject: queued (not yet read, so the next wave sends it) or as a cache hit (seeded into the walker cache first)."""
    from context_engine import dependency as dep
    from context_engine.maven_model import parse_coordinate, project_pom

    original = dep._Walker.model
    target = parse_coordinate("dev.test.alpha:z:1")

    def model(self: Any, identity: Any) -> Any:
        found = original(self, identity)
        if str(identity) == "dev.test.alpha:p:1" and getattr(self.read, "__qualname__", "") == ev.HOST_READER:
            if cached:
                self.cache.setdefault(
                    target,
                    project_pom(b"<project><groupId>dev.test.alpha</groupId><artifactId>z</artifactId><version>1</version></project>"),
                )
            try:
                type(self).model(self, target)
            except dep._Stop:
                pass  # queued: the host's reader stops it now and sends it with the next wave
        return found

    monkeypatch.setattr(dep._Walker, "model", model)


def test_q3_the_host_wave_loop_reads_nothing_through_the_cut_and_the_trace_sees_every_host_read(tmp_path: Path) -> None:
    clean, trace, matched = _through_cut(_conflict_world(tmp_path))
    assert clean, "the clean run reads no stopped subject in any wave"
    assert max(entry["walk"] for entry in trace) >= 2 and any(entry["cached"] for entry in trace)
    assert not any("/z/" in url or "/w/" in url for _method, url, _digest in matched)


def _corpus_root_world(tmp: Path, *, served: bytes, sidecar: bytes | None) -> ev.Loaded:
    url = f"{ev.CENTRAL}org/example/starter/1/starter-1.pom"
    rows = []
    for name, data, at in (("pom", served, url), ("sha1", sidecar, url + ".sha1")):
        if data is None:
            continue
        (tmp / name).write_bytes(data)
        rows.append({"method": "GET", "url": at, "body_path": name, "body_sha256": ev.sha256(data)})
    return ev.Loaded({}, {}, {}, None, {}, {"exchanges": rows}, {}, tmp, {})


def test_q3_the_corpus_root_is_placed_only_when_its_sidecar_and_identity_hold(tmp_path: Path) -> None:
    good = b"<project><groupId>org.example</groupId><artifactId>starter</artifactId><version>1</version></project>"
    other = b"<project><groupId>org.example</groupId><artifactId>other</artifactId><version>1</version></project>"
    cases = (
        ("a", good, None, "not in the corpus"),
        ("b", good, hashlib.sha1(other).hexdigest().encode(), "does not match its captured .sha1"),
        ("c", other, hashlib.sha1(other).hexdigest().encode(), "names another identity"),
    )
    for name, served, sidecar, refusal in cases:
        (tmp_path / name).mkdir()
        loaded = _corpus_root_world(tmp_path / name, served=served, sidecar=sidecar)
        with pytest.raises(ev.Refused, match=refusal), ev.corpus_session(loaded, "org.example:starter:1"):
            pass


def test_q3_the_host_walk_must_equal_the_corpus_walk_on_nodes_edges_and_frontier() -> None:
    from types import SimpleNamespace

    def replay(nodes: tuple[str, ...], edges: tuple[tuple[str, str, str], ...], frontier: tuple[tuple[str, str], ...]) -> Any:
        result = SimpleNamespace(
            nodes=nodes,
            edges=[SimpleNamespace(source=s, target=t, scope=c) for s, t, c in edges],
            frontier=[SimpleNamespace(reason=r, subject=s) for r, s in frontier],
        )
        return ev.GraphReplay(result, (), {}, (), ())

    base = replay(("r", "a"), (("r", "a", "compile"),), ())
    assert ev.case6_equivalence(base, replay(("a", "r"), (("r", "a", "compile"),), ())) == {"status": "PASS", "differs": []}
    assert ev.case6_equivalence(base, replay(("r", "a"), (("r", "a", "runtime"),), ()))["differs"] == ["edges"]
    assert ev.case6_equivalence(base, replay(("r",), (), (("x", "a"),)))["differs"] == ["edges", "frontier", "nodes"]


@pytest.mark.parametrize("cached", [False, True], ids=["queued", "cache-hit"])
def test_q3_an_injected_read_through_the_cut_is_rejected_by_the_trace_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    _inject(monkeypatch, cached=cached)
    clean, trace, matched = _through_cut(_conflict_world(tmp_path))
    assert not clean, "a read of a stopped subject, in any wave, fails through_cut"
    hits = [entry for entry in trace if entry["identity"] == "dev.test.alpha:z:1"]
    assert hits and all(entry["cached"] is cached for entry in hits[:1])
    assert any(url.endswith("/z-1.pom") for _method, url, _digest in matched) is not cached  # queued: the next wave sends it


def test_a_mirror_replay_refuses_duplicate_rows_a_corpus_group_overlapping_readers_and_mixed_inputs(tmp_path: Path) -> None:
    with pytest.raises(ev.Unprojected, match="two control rows"), ev.mirror_session(_mirror_world(tmp_path / "a", twice=True), ["models"]):
        pass
    shared = _mirror_world(tmp_path / "b", corpus_urls=(f"{ev.CENTRAL}dev/test/alpha/other/2/other-2.pom",))
    with pytest.raises(ev.Unprojected, match="corpus also serves"), ev.mirror_session(shared, ["models"]):
        pass
    overlap = _mirror_world(tmp_path / "c")
    overlap.controls["reader2"] = overlap.controls["reader"]  # case 8's static and native variants each get their own session
    with pytest.raises(ev.Unprojected, match="write one workspace file"), ev.mirror_session(overlap, ["reader", "reader2"]):
        pass
    with pytest.raises(ev.Unprojected, match="not synthetic controls only"):
        ev.mirror_controls({"inputs": {"corpus": ["hex:" + "a" * 64], "controls": ["models"]}})
    assert ev.mirror_controls({"inputs": {"corpus": [], "controls": ["models"]}}) == ["models"]


def test_a_mirror_identity_ignores_osv_rows_and_finds_the_note_reference_on_the_same_identity(tmp_path: Path) -> None:
    """Design v4.9 section 3: an OSV overlay changes neither graph nor notes, so it shares its graph mirror's identity; a changed
    workspace or model byte does not. No mirror on the same identity leaves the note gate UNRUN."""
    loaded = _mirror_world(tmp_path)
    osv_row = {"method": "POST", "url": "https://api.osv.dev/v1/querybatch", "request": {}, "status": 200, "reply_body": "{}"}
    loaded.controls["overlay"] = {"kind": "transport", "payload": [osv_row]}
    edited = copy.deepcopy(loaded.controls["models"])
    edited["payload"][0]["reply_body"] += " "
    loaded.controls["models2"] = edited
    loaded.controls["reader2"] = {
        "kind": "reader",
        "payload": {"files": {"pom.xml": loaded.controls["reader"]["payload"]["files"]["pom.xml"] + " "}},
    }
    base = ev.mirror_identity(loaded, ["reader", "models"])
    assert ev.mirror_identity(loaded, ["reader", "models", "overlay"]) == base
    assert ev.mirror_identity(loaded, ["reader", "models2"]) != base and ev.mirror_identity(loaded, ["reader2", "models"]) != base

    def mirror(*controls: str, notes: Any = None) -> dict[str, Any]:
        return {"inputs": {"controls": list(controls), "corpus": []}, **({} if notes is None else {"note_subjects": notes})}

    cases = {
        "why": mirror("reader", "models"),
        "osv": mirror("reader", "models", "overlay", notes={"s": "w"}),
        "far": mirror("reader2", "models", notes={}),
    }
    assert ev.sharing_notes(loaded, cases, "why") == {"s": "w"}
    assert ev.sharing_notes(loaded, {"why": cases["why"], "far": cases["far"]}, "why") is None


def _summaries() -> dict[str, dict[str, Any]]:
    """Product-output summaries shaped like summarize(): case 4 complete enough, case 6 stopped at one two-version conflict."""
    web = {"runtime_dependencies": 39, "frontier": [], "conflicts": [], "stops": [], "notes": 3, "coverage": "incomplete",
           "reads": ["g:web:1", "g:a:1"], "pruned": [], "scope_invariant": []}  # fmt: skip
    starter = {"runtime_dependencies": 39, "frontier": [["unmanaged_conflict", "g:s:1"], ["unmanaged_conflict", "g:s:2"]],
               "conflicts": [["g:s", ["1", "2"]]], "stops": [], "notes": 2, "coverage": "incomplete",
               "reads": ["g:starter:1", "g:a:1"], "pruned": [], "scope_invariant": []}  # fmt: skip
    empty = {"ids": [], "vulns_present": False, "continuation": False}
    osv = {"batch": [{"ids": ["GHSA-x"], "vulns_present": True, "continuation": False}, empty],
           "positive": {"ids": ["GHSA-x"], "vulns_present": True, "continuation": False}, "empty": empty,
           "observed": ["2026-12-04T18:55:41.282Z"] * 3, "recorded": ["2026-12-04T18:55:41.282Z"] * 3}  # fmt: skip
    return {"4": web, "6": starter, "7": osv}


def test_evaluate_input_only_predicates_pass_the_public_inputs_and_reject_each_targeted_negative() -> None:
    judged = ev.judge_predicates(_summaries(), "incomplete, with notes")
    assert set(judged["verdicts"].values()) == {"PASS"} and set(judged["targeted_rejection"].values()) == {"PASS"}
    assert set(judged["verdicts"]) == set(ev.PREDICATE_NEGATIVES), "every predicate has its targeted negative"
    assert judged["unrun"] == {}


@pytest.mark.parametrize(
    ("case", "change", "failing"),
    [
        pytest.param("4", {"runtime_dependencies": 24}, set(), id="24-is-enough"),
        pytest.param("4", {"stops": ["sends_cap"]}, {"4/no_cut"}, id="a-cap-cut"),
        pytest.param("4", {"notes": 0}, {"4/coverage_label"}, id="incomplete-without-notes"),
        pytest.param("4", {"scope_invariant": ["x"]}, {"4/scope_invariant", "6/scope_invariant"}, id="scope-gate-on-the-web-fixture"),
        pytest.param("6", {"scope_invariant": ["x"]}, {"6/scope_invariant"}, id="scope-gate-on-the-starter"),
        pytest.param("6", {"reads": ["g:s:2"]}, {"6/through_cut"}, id="read-a-stopped-subject"),
        pytest.param("6", {"pruned": ["g:a:1"], "reads": ["g:a:1"]}, {"6/through_cut"}, id="read-a-pruned-identity"),
        pytest.param("6", {"frontier": [["unmanaged_conflict", "g:s:1"]]}, {"6/winner_unknown"}, id="a-winner-chosen"),
        pytest.param("6", {"conflicts": [], "frontier": []}, {"6/two_unmanaged_requests", "6/winner_unknown"}, id="no-conflict"),
        pytest.param(
            "7", {"batch": [{"ids": ["GHSA-x"], "vulns_present": True, "continuation": False}]}, {"7/ordered_slots"}, id="a-missing-slot"
        ),  # fmt: skip
        pytest.param("7", {"empty": {"invalid": True}}, {"7/singleton_envelopes"}, id="an-error-object-is-not-empty"),
        pytest.param("7", {"observed": []}, {"7/capture_time_kept"}, id="no-observation"),
    ],
)
def test_evaluate_input_only_predicates_fail_exactly_on_what_they_guard(case: str, change: dict[str, Any], failing: set[str]) -> None:
    summaries = _summaries()
    summaries[case] = {**summaries[case], **change}
    failed = {name for name, verdict in ev.judge_predicates(summaries, "incomplete, with notes")["verdicts"].items() if verdict != "PASS"}
    assert failed == failing


def test_evaluate_a_predicate_that_cannot_fail_loses_its_targeted_rejection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Revert check: a case-6 guard that always passes is caught by the rehearsal, not by a reviewer."""
    real = ev.case6_predicates
    monkeypatch.setattr(ev, "case6_predicates", lambda summary, managed: {**real(summary, managed), "through_cut": True})
    judged = ev.judge_predicates(_summaries(), "incomplete, with notes")
    assert judged["targeted_rejection"]["6/through_cut"] == "FAIL"
    assert {name for name, v in judged["targeted_rejection"].items() if v != "PASS"} == {"6/through_cut"}


def test_evaluate_gate_coverage_needs_a_populated_passing_mirror_and_a_caught_mutation() -> None:
    expected = {CONTROL_ID: ev._expected(_twin_control())}
    fuzzed = ev.fuzz(expected, ev.GRAPH_GATES, {})
    custody = {"contract": "PASS", "case_shapes": "UNRUN: not pinned yet"}
    rejection = ev.custody_rejections(b'{"a": 1}\n')
    assert rejection == {"substituted": True, "corpus_malformed": True}
    coverage = ev.gate_coverage({CONTROL_ID: {"status": "PASS"}}, expected, fuzzed, custody, rejection)
    assert coverage["edges"] == {"control": "PASS", "rejection": "PASS"}
    assert coverage["frontier"]["control"].startswith("FAIL"), "an empty frontier is no control for the frontier gate"
    assert coverage["parser"]["control"].startswith("UNRUN")
    failed = ev.gate_coverage({CONTROL_ID: {"status": "FAIL"}}, expected, {"gates": {}}, {"contract": "substituted"}, {})
    held = {gate for gate, v in failed.items() if v["control"].startswith("HELD")}
    assert held == {rule.gate for rule in ev.codec.RULES.values()} - set(ev.GRAPH_GATES.values()), (
        "no mirror: every codec-only gate is held"
    )
    assert {gate: set(v.values()) for gate, v in failed.items() if gate != "parser" and gate not in held} == {
        gate: {"FAIL: no passing mirror populates this gate", "FAIL: no mutation tripped this gate"}
        for gate in failed
        if gate != "parser" and gate not in held
    } | {g: {"FAIL: a custody check fails", "FAIL: a tampered copy was not rejected"} for g in ("substituted", "corpus_malformed")}


def test_evaluate_the_gold_cases_public_inputs_come_from_the_contract_and_the_index() -> None:
    contract = {"selectors": {"workspace_input_body_sha256": {"web": "hex:w"}, "web_capability_mapping": "g:starter", "boot": "4"}}
    index = {"workspace_roots": {"c:web:1": "hex:w", "c:cloud:1": "hex:c"}, "pinned_roots": ["g:starter:4"]}
    assert ev._gold_input_roots(contract, index) == {"4": "c:web:1", "6": "g:starter:4"}
    with pytest.raises(ev.Refused, match="web fixture"):
        ev._gold_input_roots(contract, {**index, "workspace_roots": {}})
    with pytest.raises(ev.Refused, match="Web MVC starter"):
        ev._gold_input_roots(contract, {**index, "pinned_roots": []})


def test_evaluate_osv_requests_are_rebuilt_and_proven_through_the_pinned_probe_chain(tmp_path: Path) -> None:
    """Case 7: each recorded OSV request is rebuilt from the probe contract and must hash to the probe record's request digest
    and the case contract's pin; the replay key is the product's serialization of that same JSON value."""
    positive, empty = "org.x:a:1", "com.example:e:1"

    def package(text: str) -> dict[str, Any]:
        group, artifact, version = text.split(":")
        return {"package": {"ecosystem": "Maven", "name": f"{group}:{artifact}"}, "version": version}

    values = {"batch": {"queries": [package(positive), package(empty)]}, "positive_singleton": package(positive),
              "empty_singleton": package(empty)}  # fmt: skip
    recorded = {kind: "hex:" + hashlib.sha256(json.dumps(v).encode()).hexdigest() for kind, v in values.items()}
    repo, kit = tmp_path / "repo", tmp_path / "kit"
    (repo / ev.PROBE_CONTRACT).parent.mkdir(parents=True)
    probe_contract = json.dumps({"osv_positive": positive, "osv_empty": empty}).encode()
    (repo / ev.PROBE_CONTRACT).write_bytes(probe_contract)
    rows = [{"method": "POST", "request_sha256": d, "body_sha256": f"hex:{n}", "started_utc": "2026-12-04T18:55:41.282625Z"}
            for n, d in enumerate(recorded.values())]  # fmt: skip
    probe = json.dumps({"contract_sha256": "hex:" + hashlib.sha256(probe_contract).hexdigest(), "exchanges": rows}).encode()
    (kit / ev.PROBE_RECORD).parent.mkdir(parents=True)
    (kit / ev.PROBE_RECORD).write_bytes(probe)
    contract = {"probe_record_sha256": "hex:" + hashlib.sha256(probe).hexdigest(), "sources": {"osv": {"request_sha256": recorded}}}
    loaded = ev.Loaded({}, contract, {}, None, {}, {}, {}, kit, {})
    requests = ev.osv_requests(loaded, repo)
    assert requests["batch"]["request"] == json.dumps(values["batch"], sort_keys=True, separators=(",", ":")).encode()
    assert requests["batch"]["identities"] == [positive, empty] and requests["empty_singleton"]["identities"] == [empty]
    assert {kind: entry["provenance"]["request_sha256"] for kind, entry in requests.items()} == recorded
    wrong = {**contract, "sources": {"osv": {"request_sha256": {**recorded, "batch": "hex:" + "0" * 64}}}}
    with pytest.raises(ev.Refused, match="batch OSV request"):
        ev.osv_requests(ev.Loaded({}, wrong, {}, None, {}, {}, {}, kit, {}), repo)
    (repo / ev.PROBE_CONTRACT).write_bytes(probe_contract + b" ")
    with pytest.raises(ev.Refused, match="probe contract"):
        ev.osv_requests(loaded, repo)
    (kit / ev.PROBE_RECORD).write_bytes(probe + b" ")
    with pytest.raises(ev.Refused, match="probe record"):
        ev.osv_requests(loaded, repo)


def _scope_world(root_scope: str) -> tuple[Any, Any, bytes]:
    """Codex v4.9 1: a compile parent declares c `provided`; the root's direct declaration of c governs it."""
    from context_engine.dependency import walk_maven_closure
    from context_engine.maven_model import project_pom

    def model(gav: str, deps: str = "") -> bytes:
        g, a, v = gav.split(":")
        body = f"<project><modelVersion>4.0.0</modelVersion><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
        return (body + (f"<dependencies>{deps}</dependencies>" if deps else "") + "</project>").encode()

    def dep(g: str, a: str, scope: str = "") -> str:
        return (
            f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId><version>1</version>"
            + (f"<scope>{scope}</scope>" if scope else "")
            + "</dependency>"
        )

    root_pom = model("org.app:app:1", dep("org.a", "a") + dep("org.c", "c", root_scope))
    models = {"org.app:app:1": root_pom, "org.a:a:1": model("org.a:a:1", dep("org.c", "c", "provided")), "org.c:c:1": model("org.c:c:1")}
    result = walk_maven_closure((parse_coordinate("org.app:app:1"),), lambda identity: project_pom(models[str(identity)]))
    return result, parse_coordinate("org.app:app:1"), root_pom


def test_the_scope_gate_passes_a_governed_provided_edge_and_rejects_a_flipped_or_wrongly_kept_one() -> None:
    result, root, root_pom = _scope_world("")
    edge = next(e for e in result.edges if e.target.artifact == "c" and e.source.artifact == "a")
    assert (edge.scope, edge.declared_scope) == ("compile", "provided")
    assert ev.scope_invariant(result.edges, root, root_pom, {}) == []  # positive control
    flipped = [dataclasses.replace(e, scope="runtime") if e is edge else e for e in result.edges]
    assert ev.scope_invariant(flipped, root, root_pom, {}) == [
        "scope_invariant: org.a:a:1->org.c:c:1 is runtime, expected one of ['compile']"
    ]  # case 4's declared comparison alone does not see this flip
    _, _, test_pom = _scope_world("test")  # the root declares c `test`: the edge must be dropped, yet it is kept
    assert ev.scope_invariant(result.edges, root, test_pom, {}) == [
        "scope_invariant: org.a:a:1->org.c:c:1 is compile, expected one of ['dropped']"
    ]
    unreadable = root_pom.replace(
        b"<artifactId>c</artifactId><version>1</version>", b"<artifactId>c</artifactId><version>1</version><scope>${s}</scope>"
    )
    assert ev.scope_invariant(result.edges, root, unreadable, {}) == ["scope_invariant: governing scope unreadable: org.a:a:1->org.c:c:1"]
    assert ev.scope_invariant(result.edges, root, root_pom.replace(b"<artifactId>c</artifactId>", b"<artifactId>z</artifactId>"), {})[
        0
    ].startswith("scope_invariant: governing scope unreadable")  # the declaration came from elsewhere (a parent or a BOM): fail closed


def test_the_scope_gate_reads_root_management_before_defaulting_an_omitted_scope() -> None:
    """Codex v4.11 1: the root declares c with no scope and manages it `provided`, so a correct walk drops a->c; an edge kept
    as `compile` is rejected. A scope managed outside the root descriptor fails closed."""
    result, root, root_pom = _scope_world("")
    head, tail = root_pom.split(b"<dependencies>", 1)
    managed_pom = head + b"<dependencyManagement><dependencies><dependency><groupId>org.c</groupId><artifactId>c</artifactId>"
    managed_pom += b"<version>1</version><scope>provided</scope></dependency></dependencies></dependencyManagement><dependencies>" + tail
    assert ev.scope_invariant(result.edges, root, managed_pom, {}) == [
        "scope_invariant: org.a:a:1->org.c:c:1 is compile, expected one of ['dropped']"
    ]
    elsewhere = {("org.c", "c", "jar", ""): "org.p:parent:1"}
    assert ev.scope_invariant(result.edges, root, root_pom, elsewhere) == [
        "scope_invariant: governing scope managed outside the root descriptor: org.a:a:1->org.c:c:1"
    ]


def test_a_coordinates_reference_binds_only_by_an_equal_list() -> None:
    """Design v4.9 section 3: `cases.<id>.coordinates` is valid only when the product's ordered list equals the referenced one."""
    lists = {"graph-a": ["r:r:1", "a:a:1", "b:b:1"]}
    assert ev.coordinates_reference("cases.graph-a.coordinates", lists, ["r:r:1", "a:a:1", "b:b:1"]) == "ok"
    assert ev.coordinates_reference("cases.graph-a.coordinates", lists, ["r:r:1", "b:b:1", "a:a:1"]) == "mismatch"
    for prose in ("Brake drum fixture occurrence coordinates", "cases.graph-z.coordinates", "cases.graph-a.edges", None, 4):
        assert ev.coordinates_reference(prose, lists, lists["graph-a"]) == "unprojected", prose
    assert ev.decode_indices([0, 2], lists["graph-a"]) == ["r:r:1", "b:b:1"]
    for bad in ([0, 3], [0, -1], [True], "0,1"):
        with pytest.raises(ev.Unprojected):
            ev.decode_indices(bad, lists["graph-a"])


def test_the_note_gate_scores_exact_subjects_and_kinds_and_is_unrun_without_a_reference() -> None:
    product = ev.product_notes(
        ["non_explicit_profile:dev.x:a:1:p1", "non_explicit_profile:dev.x:a:1:p2", "declares_repositories:dev.x:b:1"]
    )
    assert product == {"dev.x:a:1": frozenset({"non_explicit_profile"}), "dev.x:b:1": frozenset({"declares_repositories"})}
    record = {"dev.x:a:1": "non-explicit profile declarations", "dev.x:b:1": "Repository declarations"}  # a spelling variant
    assert ev.note_gate(product, sharing=record) == "pass"
    assert ev.note_gate(product, expectation=record) == "pass"  # a pinned independent expectation when no case shares the input
    assert ev.note_gate(product) == "UNRUN"  # UNRUN never passes
    for wrong in (
        {"dev.x:a:1": "non-explicit profile declarations"},  # a subject removed
        {**record, "dev.x:c:1": "repository declarations"},  # a subject added
        {**record, "dev.x:b:1": "non-explicit profile declarations"},  # another kind's word
        {**record, "dev.x:b:1": "declarations"},  # a word in no set
    ):
        assert ev.note_gate(product, sharing=wrong) == "fail", wrong
    both = ev.product_notes(["non_explicit_profile:dev.x:a:1:p", "declares_repositories:dev.x:a:1"])
    assert ev.notes_match({"dev.x:a:1": "non-explicit profile declarations; repository declarations"}, both)
    assert not ev.notes_match({"dev.x:a:1": "repository declarations; non-explicit profile declarations"}, both)  # unsorted
    twice = {"dev.x:a:1": "non-explicit profile declarations; non-explicit profile declarations"}
    assert not ev.notes_match(twice, ev.product_notes(["non_explicit_profile:dev.x:a:1:p"]))  # one kind listed twice
    with pytest.raises(ev.Unprojected):
        ev.product_notes(["implicit_activation:dev.x:a:1"])


def test_the_historical_evaluator_reads_plan_12_18_note_kinds_as_the_markers_they_succeed() -> None:
    # #871 split the two markers; M5a-1's scoring must not move: a profile kind names its POM, never the profile
    kinds = [
        "profile_inactive:dev.x:a:1:p1",
        "profile_default:dev.x:a:1:p2",
        "profile_conditional:dev.x:a:1:p3",
        "profile_inputs:dev.x:a:1:p3",
        "profile_repositories:dev.x:c:1:spring",
        "repositories:dev.x:b:1",
    ]
    assert ev.product_notes(kinds) == {
        "dev.x:a:1": frozenset({"non_explicit_profile"}),
        "dev.x:c:1": frozenset({"declares_repositories"}),
        "dev.x:b:1": frozenset({"declares_repositories"}),
    }
    for unknown in ("limit", "unresolved_management:dev.x:a:1", "profile:dev.x:a:1:p"):
        with pytest.raises(ev.Unprojected):
            ev.product_notes([unknown])


def test_input_identity_covers_root_profiles_overrides_workspace_and_models_only() -> None:
    files, models = {"pom.xml": b"<project/>"}, {"dev.x:a:1": "hex:aa"}
    same = ev.input_identity("dev.x:r:1", workspace=files, models=models)
    assert same == ev.input_identity("dev.x:r:1", workspace=dict(files), models=dict(models))
    changed = [
        ev.input_identity("dev.x:r:2", workspace=files, models=models),
        ev.input_identity("dev.x:r:1", profiles=["p"], workspace=files, models=models),
        ev.input_identity("dev.x:r:1", overrides={"v": "2"}, workspace=files, models=models),
        ev.input_identity("dev.x:r:1", workspace={"pom.xml": b"<project></project>"}, models=models),
        ev.input_identity("dev.x:r:1", workspace=files, models={"dev.x:a:1": "hex:bb"}),
    ]
    assert same not in changed and len(set(changed)) == len(changed)


def test_a_replay_with_a_scope_gate_failure_is_never_projected_and_its_summary_carries_the_failure() -> None:
    result, _root, _pom = _scope_world("")
    failing = ev.GraphReplay(result, (), {}, (), ("scope_invariant: org.a:a:1->org.c:c:1 is runtime, expected one of ['compile']",))
    assert ev.summarize(failing)["scope_invariant"] == list(failing.scope)
    with pytest.raises(ev.Unprojected, match="scope_invariant"):
        ev.project_graph(failing, None, "e")
    assert ev.summarize(ev.GraphReplay(result, (), {}, ()))["scope_invariant"] == []


def _graph_world(*, missing: str = "org.m:m:1", reason: str = "dependency.unknown:http_404") -> ev.GraphReplay:
    """app -> a (compile) -> r (runtime-declared) -> x (declared compile, effective runtime), app -> m (unavailable), a -> p with an
    unreadable parent; a declares a repository."""
    from context_engine.dependency import ModelUnavailable, walk_maven_closure
    from context_engine.maven_model import project_pom

    def model(gav: str, deps: str = "", extra: str = "") -> bytes:
        g, a, v = gav.split(":")
        head = f"<project><modelVersion>4.0.0</modelVersion>{extra}<groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
        return (head + (f"<dependencies>{deps}</dependencies>" if deps else "") + "</project>").encode()

    def dep(gav: str, scope: str = "") -> str:
        g, a, v = gav.split(":")
        return (
            f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
            + (f"<scope>{scope}</scope>" if scope else "")
            + "</dependency>"
        )

    repos = "<repositories><repository><id>r</id><url>https://repo.example.invalid/</url></repository></repositories>"
    parent = "<parent><groupId>org.q</groupId><artifactId>q</artifactId><version>1</version></parent>"
    models = {
        "org.app:app:1": model("org.app:app:1", dep("org.a:a:1") + dep(missing)),
        "org.a:a:1": model("org.a:a:1", dep("org.r:r:1", "runtime") + dep("org.p:p:1")).replace(
            b"</project>", repos.encode() + b"</project>"
        ),
        "org.r:r:1": model("org.r:r:1", dep("org.x:x:1")),
        "org.x:x:1": model("org.x:x:1"),
        "org.p:p:1": model("org.p:p:1", extra=parent),
    }

    def read(identity: Any) -> Any:
        if str(identity) not in models:
            raise ModelUnavailable(reason)
        return project_pom(models[str(identity)])

    result = walk_maven_closure((parse_coordinate("org.app:app:1"),), read)
    return ev.GraphReplay(result, (), {}, ())


def _shapes() -> dict[str, Any]:
    return json.loads(Path("reports/plan12-memory-m5a/sealed-set/case-shapes.json").read_text(encoding="utf-8"))


def test_case_4_projection_drops_unavailable_models_by_path_and_scores_with_the_codec() -> None:
    """Design v4.9 sections 4 and 6: m (a 404) and p (its parent q is a 404) leave coordinates and edges and appear only in the
    frontier, by the stop's subject; the edge scope is the declared one; the note and coverage words are the frozen ones."""
    actual = ev.project_case4(_graph_world(), "mechanism")
    assert actual["coordinates"] == ["org.app:app:1", "org.a:a:1", "org.r:r:1", "org.x:x:1"]
    assert actual["edges"] == [[0, 1, "compile"], [1, 2, "runtime"], [2, 3, "compile"]] and actual["edge_count"] == 3
    assert actual["runtime_scope_on_compile_edges"] == [[2, 3]]  # declared compile, effective runtime, on one occurrence
    assert actual["frontier"] == ["org.m:m:1: unavailable model", "org.q:q:1: unavailable model"]
    assert actual["note_subjects"] == {"org.a:a:1": "repository declarations"} and actual["coverage"] == "incomplete, with notes"
    spec = _shapes()["cases"]["4"]
    mirror = {**actual, "encoding": "any prose", "note_subject_encoding_ref": "any prose", "mirrors": "4", "inputs": {}}
    assert ev.score_record("4", mirror, actual, spec)["status"] == "PASS"  # descriptive fields and mirror keys are not scored
    variant = {**mirror, "frontier": ["org.m:m:1: Unavailable-Model", "org.q:q:1: unavailable_model"], "coverage": "Incomplete, With Notes"}
    assert ev.score_record("4", variant, actual, spec)["status"] == "PASS"  # spelling variants only


@pytest.mark.parametrize(
    ("change", "gates"),
    [
        pytest.param(
            {"coordinates": ["org.app:app:1", "org.a:a:1", "org.r:r:2", "org.x:x:1"]},
            {"coordinate", "edges"},
            id="a-node-changed-its-edge-too",
        ),
        pytest.param({"edges": [[0, 1, "compile"], [1, 2, "runtime"], [2, 3, "runtime"]]}, {"edges"}, id="an-edge-scope-flipped"),
        pytest.param({"runtime_scope_on_compile_edges": [[0, 1], [2, 3]]}, {"edges"}, id="a-compile-runtime-pair-added"),
        pytest.param({"frontier": ["org.m:m:1: unavailable model"]}, {"frontier"}, id="a-stop-dropped"),
        pytest.param({"frontier": ["org.m:m:1: missing", "org.q:q:1: unavailable model"]}, {"frontier"}, id="a-word-in-no-set"),
        pytest.param({"note_subjects": {}}, {"notes"}, id="a-note-subject-removed"),
        pytest.param({"coverage": "complete"}, {"completeness"}, id="coverage-shown-complete"),
        pytest.param({"runtime_dependency_count": 4}, {"counts"}, id="a-count-changed"),
        pytest.param({"evidence": "live"}, {"provenance"}, id="synthetic-claimed-live"),
        pytest.param({"warm_timing": "PASS"}, {"timing"}, id="warm-timing-claimed"),
    ],
)
def test_case_4_targeted_rejections_trip_their_own_gate(change: dict[str, Any], gates: set[str]) -> None:
    actual = ev.project_case4(_graph_world(), "mechanism")
    scored = ev.score_record("4", {**actual, **change}, actual, _shapes()["cases"]["4"])
    assert scored["status"] == "FAIL" and set(scored["gates"]) == gates, scored


def _why_world(*, extra_parent: bool = False, direct_scope: str = "runtime") -> ev.GraphReplay:
    """graph-a's why shape: t -> g (runtime), t -> s (runtime), s -> g (declared compile, effective runtime); s declares a
    repository. With `extra_parent`, t -> u -> g as well, a third path to the same occurrence."""
    from context_engine.dependency import walk_maven_closure
    from context_engine.maven_model import project_pom

    def model(gav: str, deps: str = "", extra: str = "") -> bytes:
        g, a, v = gav.split(":")
        head = f"<project><modelVersion>4.0.0</modelVersion><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
        return (head + (f"<dependencies>{deps}</dependencies>" if deps else "") + extra + "</project>").encode()

    def dep(gav: str, scope: str = "") -> str:
        g, a, v = gav.split(":")
        return (
            f"<dependency><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
            + (f"<scope>{scope}</scope>" if scope else "")
            + "</dependency>"
        )

    repos = "<repositories><repository><id>r</id><url>https://repo.example.invalid/</url></repository></repositories>"
    models = {
        "org.t:t:1": model(
            "org.t:t:1", dep("org.g:g:1", direct_scope) + dep("org.s:s:1", "runtime") + (dep("org.u:u:1") if extra_parent else "")
        ),
        "org.s:s:1": model("org.s:s:1", dep("org.g:g:1"), repos),
        "org.g:g:1": model("org.g:g:1"),
        "org.u:u:1": model("org.u:u:1", dep("org.g:g:1")),
    }
    result = walk_maven_closure((parse_coordinate("org.t:t:1"),), lambda identity: project_pom(models[str(identity)]))
    return ev.GraphReplay(result, (), {}, ())


_WHY_COORDINATES: Final = ["org.t:t:1", "org.g:g:1", "org.s:s:1"]
_WHY_NOTES: Final = {"org.s:s:1": "repository declarations"}


def _why_mirror() -> dict[str, Any]:
    return {
        "coordinates_ref": "cases.graph-t.coordinates",
        "coverage": "incomplete, with notes",
        "frontier": [],
        "identity_ambiguity_for_target": False,
        "inputs": {"controls": ["why-reader-t", "why-models-t"], "corpus": []},
        "mirrors": "5",
        "note_subjects_ref": "The selected descriptor's model declares a repository",
        "paths": {"all_for_target": [[0, 1], [0, 2, 1]], "direct": [0, 1], "multi_hop": [0, 2, 1], "multiple_path_target": 1},
        "scope_on_all_listed_paths": "runtime",
    }


def _score5(mirror: dict[str, Any], *, refs: dict[str, list[str]] | None = None, sharing: Any = _WHY_NOTES) -> dict[str, Any]:
    refs = {"graph-t": _WHY_COORDINATES} if refs is None else refs
    actual = ev.project_case5(_why_world(), mirror, coordinates_of=refs, sharing=sharing)
    return ev.score_record("5", mirror, actual, _shapes()["cases"]["5"])


def test_case_5_projection_recomputes_every_path_from_the_product_and_passes_its_mirror() -> None:
    """Design v4.9 sections 3 and 4: both paths to g, the effective scope on both (s -> g is declared compile, effective runtime,
    as why-path-a pins), the lowest occurrence, no ambiguity; the references hold only by the equality and note-gate rules."""
    actual = ev.project_case5(_why_world(), _why_mirror(), coordinates_of={"graph-t": _WHY_COORDINATES}, sharing=_WHY_NOTES)
    assert actual["paths"] == _why_mirror()["paths"] and actual["scope_on_all_listed_paths"] == "runtime"
    assert actual["identity_ambiguity_for_target"] is False and actual["coverage"] == "incomplete, with notes"
    assert _score5(_why_mirror())["status"] == "PASS"
    three = ev.project_case5(_why_world(extra_parent=True), _why_mirror(), coordinates_of={}, sharing=None)
    assert three["paths"]["all_for_target"] == [[0, 1], [0, 2, 1], [0, 3, 1]] and three["paths"]["multi_hop"] == [0, 2, 1]
    claimed = {**_why_mirror(), "paths": {**_why_mirror()["paths"], "multi_hop": [0, 3, 1]}}
    assert ev.project_case5(_why_world(extra_parent=True), claimed, coordinates_of={}, sharing=None)["paths"]["multi_hop"] == [0, 3, 1]


def _with_paths(**change: Any) -> dict[str, Any]:
    return {**_why_mirror(), "paths": {**_why_mirror()["paths"], **change}}


@pytest.mark.parametrize(
    ("mirror", "refs", "sharing", "gates"),
    [
        pytest.param(_with_paths(all_for_target=[[0, 1], [0, 2, 2]]), None, _WHY_NOTES, {"paths"}, id="an-index-changed"),
        pytest.param(_with_paths(all_for_target=[[0, 1]]), None, _WHY_NOTES, {"paths"}, id="a-path-dropped"),
        pytest.param(_with_paths(multi_hop=[0, 1, 2]), None, _WHY_NOTES, {"paths"}, id="a-multi-hop-path-the-product-lacks"),
        pytest.param({**_why_mirror(), "scope_on_all_listed_paths": "compile"}, None, _WHY_NOTES, {"paths"}, id="scope-flipped"),
        pytest.param({**_why_mirror(), "identity_ambiguity_for_target": True}, None, _WHY_NOTES, {"paths"}, id="ambiguity-flipped"),
        pytest.param(
            {**_why_mirror(), "coordinates_ref": "Firgrove occurrence coordinates"}, None, _WHY_NOTES, {"reference"}, id="prose-ref"
        ),
        pytest.param(_why_mirror(), {"graph-t": list(reversed(_WHY_COORDINATES))}, _WHY_NOTES, {"reference"}, id="ref-list-differs"),
        pytest.param(_why_mirror(), None, {}, {"notes"}, id="a-note-removed"),
        pytest.param(_why_mirror(), None, None, {"notes"}, id="note-gate-unrun"),
        pytest.param({**_why_mirror(), "coverage": "complete"}, None, _WHY_NOTES, {"completeness"}, id="coverage-complete"),
    ],
)
def test_case_5_targeted_rejections_trip_their_own_gate(mirror: dict[str, Any], refs: Any, sharing: Any, gates: set[str]) -> None:
    scored = _score5(mirror, refs=refs, sharing=sharing)
    assert scored["status"] == "FAIL" and set(scored["gates"]) == gates, scored


def test_case_5_paths_that_disagree_on_scope_give_no_scope_word() -> None:
    """t -> g declared compile and s (runtime) -> g: the two listed paths end in compile and runtime edges, so no one word fits."""
    actual = ev.project_case5(_why_world(direct_scope="compile"), _why_mirror(), coordinates_of={}, sharing=None)
    assert actual["scope_on_all_listed_paths"] not in ("compile", "runtime")


def test_case_5_refuses_an_out_of_bounds_or_root_target() -> None:
    for bad in (9, 0, "1"):
        with pytest.raises(ev.Unprojected):
            ev.project_case5(_why_world(), _with_paths(multiple_path_target=bad), coordinates_of={}, sharing=None)


_OSV_IDS: Final = ["GHSA-9wcf-9fm8-x8cw", "GHSA-2wcf-9fm8-x8cw"]  # reply order, not sorted order
_OSV_HOST: Final = "bulletin.test.invalid"


def _osv_world(tmp: Path) -> tuple[ev.Loaded, dict[str, Any]]:
    """_mirror_world with a second component, spare, plus an OSV overlay: the sorted batch (gear with two IDs and an off-list
    reference, spare empty), a positive singleton for gear and an empty one for spare, each row with its own microsecond time.
    Returns the world and its case 7 mirror."""
    loaded = _mirror_world(tmp)
    spare = b"<project><modelVersion>4.0.0</modelVersion><groupId>dev.test.alpha</groupId><artifactId>spare</artifactId><version>1.0.0</version></project>"
    url = f"{ev.CENTRAL}dev/test/alpha/spare/1.0.0/spare-1.0.0.pom"
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": "2026-12-05T09:00:00.123456Z"}
    loaded.controls["models"]["payload"] += [
        {**row, "url": url, "reply_body": spare.decode()},
        {**row, "url": url + ".sha1", "reply_body": hashlib.sha1(spare).hexdigest()},
    ]
    (tmp / "controls" / "models.json").write_text(json.dumps(loaded.controls["models"]), encoding="utf-8")
    files = loaded.controls["reader"]["payload"]["files"]
    spare_dependency = "<dependency><groupId>dev.test.alpha</groupId><artifactId>spare</artifactId><version>1.0.0</version></dependency>"
    files["pom.xml"] = files["pom.xml"].replace("</dependencies>", spare_dependency + "</dependencies>")

    def package(name: str) -> dict[str, Any]:
        return {"package": {"ecosystem": "Maven", "name": name}, "version": "1.0.0"}

    vulns = {"vulns": [{"id": i, "references": [{"type": "WEB", "url": f"https://{_OSV_HOST}/x"}]} for i in _OSV_IDS]}
    rows = [
        (
            "querybatch",
            {"queries": [package("dev.test.alpha:gear"), package("dev.test.alpha:spare")]},
            {"results": [vulns, {}]},
            "2026-12-05T09:00:00.111111Z",
        ),
        ("query", package("dev.test.alpha:gear"), vulns, "2026-12-05T09:00:01.222222Z"),
        ("query", package("dev.test.alpha:spare"), {}, "2026-12-05T09:00:02.333333Z"),
    ]
    payload = [
        {"method": "POST", "url": f"https://api.osv.dev/v1/{path}", "request": request, "status": 200,
         "observed_utc": when, "reply_body": json.dumps(reply)}
        for path, request, reply, when in rows
    ]  # fmt: skip
    control = {"schema": ev.CONTROL_SCHEMA, "name": "overlay", "kind": "transport", "payload": payload}
    (tmp / "controls" / "overlay.json").write_text(json.dumps(control), encoding="utf-8")
    loaded.manifest["controls"]["overlay"] = {"kit_path": "controls/overlay.json"}
    loaded.controls["overlay"] = control

    def custody(i: int) -> dict[str, str]:
        return {"request_started_utc": rows[i][3], "response_sha256": ev.sha256(payload[i]["reply_body"].encode())}

    mirror = {
        "coverage": "mechanism",
        "inputs": {"controls": ["reader", "models", "overlay"], "corpus": []},
        "mirrors": "7",
        "live_observations": {
            "batch": {"empty_slot": {}, **custody(0), "slot_statuses": ["matched", "no match"]},
            "citation_template": "https://osv.dev/vulnerability/<id>",
            "empty_coordinate": "dev.test.alpha:spare:1.0.0",
            "empty_coordinate_origin": "any prose",
            "empty_singleton": {"body": {}, **custody(2)},
            "off_list_reference_example_host": _OSV_HOST,
            "positive_coordinate": "dev.test.alpha:gear:1.0.0",
            "positive_ids_in_response_order": list(_OSV_IDS),
            "positive_singleton": custody(1),
            "request_attribution": "any prose",
        },
        "note_scope": "any prose",
        "note_subjects": {},
        "remaining_controls": ["any prose"],
    }
    return loaded, mirror


def _score7(loaded: ev.Loaded, mirror: dict[str, Any], tamper: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    observed = ev.case7_observations(loaded, mirror)
    if tamper is not None:
        tamper(observed)
    return ev.score_record("7", mirror, ev.project_case7(observed, mirror, "mechanism"), _shapes()["cases"]["7"])


def test_case_7_runs_the_sorted_batch_and_both_singletons_through_the_host_and_passes_its_mirror(tmp_path: Path) -> None:
    """Design v4.9 sections 1 and 5: statuses from the host's advisory result, IDs in the singleton reply's order (not the
    host's sorted order), custody from the exact matched rows with their raw microsecond times, the off-list host held back."""
    loaded, mirror = _osv_world(tmp_path)
    observed = ev.case7_observations(loaded, mirror)
    actual = ev.project_case7(observed, mirror, "mechanism")
    assert actual["live_observations"]["positive_ids_in_response_order"] == _OSV_IDS != sorted(_OSV_IDS)
    batch = actual["live_observations"]["batch"]
    assert batch["slot_statuses"] == ["matched", "no match"] and batch["empty_slot"] == {}
    assert actual["live_observations"]["empty_singleton"]["request_started_utc"] == "2026-12-05T09:00:02.333333Z"
    assert ev.score_record("7", mirror, actual, _shapes()["cases"]["7"])["status"] == "PASS"


def _osv_change(path: tuple[str, ...], value: Any) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def change(mirror: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(mirror)
        holder = out
        for step in path[:-1]:
            holder = holder[step]
        holder[path[-1]] = value(holder[path[-1]]) if callable(value) else value
        return out

    return change


def _swap_custody(mirror: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(mirror)
    lo = out["live_observations"]
    lo["batch"]["response_sha256"], lo["positive_singleton"]["response_sha256"] = (
        lo["positive_singleton"]["response_sha256"],
        lo["batch"]["response_sha256"],
    )
    return out


_LO = "live_observations"


@pytest.mark.parametrize(
    ("change", "gates"),
    [
        pytest.param(_swap_custody, {"custody"}, id="1-batch-and-singleton-swapped"),
        pytest.param(_osv_change((_LO, "positive_coordinate"), "dev.test.alpha:spare:1.0.0"), {"advisories"}, id="2-misattributed"),
        pytest.param(_osv_change((_LO, "batch", "slot_statuses"), ["no match", "no match"]), {"advisories"}, id="3-match-dropped"),
        pytest.param(_osv_change((_LO, "batch", "slot_statuses"), ["missing", "no match"]), {"advisories"}, id="4-word-in-no-set"),
        pytest.param(_osv_change((_LO, "batch", "slot_statuses"), ["no match", "matched"]), {"advisories"}, id="11-slots-reordered"),
        pytest.param(_osv_change((_LO, "empty_singleton", "body"), {"vulns": []}), {"custody"}, id="10-empty-vs-missing"),
        pytest.param(_osv_change((_LO, "citation_template"), "https://osv.dev/<id>"), {"advisories"}, id="8-non-canonical-citation"),
        pytest.param(_osv_change((_LO, "positive_ids_in_response_order"), sorted(_OSV_IDS)), {"advisories"}, id="12-ids-reordered"),
        pytest.param(
            _osv_change((_LO, "positive_singleton", "request_started_utc"), "2026-12-05T09:00:01.222Z"), {"custody"}, id="13-millis-only"
        ),
        pytest.param(_osv_change(("coverage",), "live"), {"provenance"}, id="15-synthetic-claimed-live"),
        pytest.param(_osv_change(("note_subjects",), {"dev.test.alpha:gear:1.0.0": "repository declarations"}), {"notes"}, id="note-added"),
    ],
)
def test_case_7_targeted_rejections_of_the_mirror_trip_their_own_gate(tmp_path: Path, change: Any, gates: set[str]) -> None:
    loaded, mirror = _osv_world(tmp_path)
    actual = ev.project_case7(ev.case7_observations(loaded, mirror), mirror, "mechanism")
    scored = ev.score_record("7", change(mirror), actual, _shapes()["cases"]["7"])
    assert scored["status"] == "FAIL" and set(scored["gates"]) == gates, scored


def _restart_clock(observed: dict[str, Any]) -> None:
    for row in observed["record"]["rows"].values():
        row["observed_utc"] = row["observed_utc"].replace("09:00:0", "09:30:0")  # the product reported other times than the rows


def _render_host(observed: dict[str, Any]) -> None:
    advisories = observed["advisories"]
    observed["advisories"] = dataclasses.replace(advisories, rows=(*advisories.rows[:-1], advisories.rows[-1] + f" https://{_OSV_HOST}/x"))


def _drop_an_id(observed: dict[str, Any]) -> None:
    observed["singles"]["positive_singleton"]["results"][0]["ids"] = [_OSV_IDS[0]]


def _rebind_query_citation(observed: dict[str, Any]) -> None:
    from context_engine.dependency_evidence import OSV_QUERY

    advisories = observed["advisories"]
    citations = tuple(
        dataclasses.replace(c, observed_utc="2026-12-05T08:00:00.000Z") if c.source == OSV_QUERY else c for c in advisories.citations
    )
    observed["advisories"] = dataclasses.replace(advisories, citations=citations)


@pytest.mark.parametrize(
    ("tamper", "gates"),
    [
        pytest.param(_restart_clock, {"custody"}, id="13-observation-time-restarted"),
        pytest.param(_render_host, {"advisories"}, id="7-off-list-reference-passed-through"),
        pytest.param(_rebind_query_citation, {"custody"}, id="9-host-query-citation-bound-wrongly"),
        pytest.param(_drop_an_id, {"advisories"}, id="12-reply-ids-not-the-products"),
    ],
)
def test_case_7_product_side_faults_trip_their_own_gate(tmp_path: Path, tamper: Any, gates: set[str]) -> None:
    loaded, mirror = _osv_world(tmp_path)
    scored = _score7(loaded, mirror, tamper)
    assert scored["status"] == "FAIL" and set(scored["gates"]) == gates, scored


def test_case_7_an_off_list_host_the_reply_does_not_hold_is_never_echoed(tmp_path: Path) -> None:
    """The claim feeds the projection too, so only the reply check can refuse a host the reply never held."""
    loaded, mirror = _osv_world(tmp_path)
    claimed = _osv_change((_LO, "off_list_reference_example_host"), "other.invalid")(mirror)
    actual = ev.project_case7(ev.case7_observations(loaded, claimed), claimed, "mechanism")
    scored = ev.score_record("7", claimed, actual, _shapes()["cases"]["7"])
    assert scored["status"] == "FAIL" and scored["gates"] == ["advisories"], scored


_STATIC: Final = "static estimate from declared POMs, not a resolved build"


def _label_world(tmp: Path) -> tuple[ev.Loaded, dict[str, Any]]:
    """_mirror_world's reader as the static variant, and a native-shaped variant: the same files plus a dependency tree."""
    loaded = _mirror_world(tmp)
    files = loaded.controls["reader"]["payload"]["files"]
    loaded.controls["native"] = {
        "kind": "reader",
        "payload": {"files": {**files, "dependency-tree.txt": "[INFO] dev.test.alpha.workspace:root:jar:1.0.0\n"}},
    }
    mirror = {
        "actual_native_comparison": "deferred_to_m5a_2",
        "inputs": {"controls": ["reader", "native"], "corpus": []},
        "mirrors": "8",
        "note_scope": "any prose",
        "note_subjects": {},
        "static_reader_label": _STATIC,
        "status": "synthetic_only_label_handling",
        "synthetic_native_shaped_reader_label": _STATIC,
    }
    return loaded, mirror


def test_case_8_runs_each_reader_variant_in_its_own_session_and_passes_its_mirror(tmp_path: Path) -> None:
    loaded, mirror = _label_world(tmp_path)
    observed = ev.case8_observations(loaded, mirror)
    assert observed["static"]["labels"] == observed["native"]["labels"] == (_STATIC,)
    actual = ev.project_case8(observed, "synthetic_only_label_handling")
    assert ev.score_record("8", mirror, actual, _shapes()["cases"]["8"])["status"] == "PASS"


@pytest.mark.parametrize(
    ("change", "tamper", "gates"),
    [
        pytest.param({"static_reader_label": "resolved build"}, None, {"labels"}, id="resolved-wording-on-static-evidence"),
        pytest.param({"synthetic_native_shaped_reader_label": "resolved build"}, None, {"labels"}, id="native-label-changed"),
        pytest.param({"actual_native_comparison": "compared"}, None, {"labels"}, id="native-comparison-claimed"),
        pytest.param({"status": "live_backed_offline_replay"}, None, {"labels"}, id="status-changed"),
        pytest.param({"note_subjects": {"dev.test.alpha:gear:1.0.0": "repository declarations"}}, None, {"notes"}, id="note-added"),
        pytest.param({}, lambda o: o["native"].update(labels=(_STATIC, "resolved build")), {"labels"}, id="product-adds-a-label"),
        pytest.param(
            {}, lambda o: o["native"].update(notes=("declares_repositories:dev.test.alpha:gear:1.0.0",)), {"notes"}, id="variants-differ"
        ),
    ],
)
def test_case_8_targeted_rejections_trip_their_own_gate(tmp_path: Path, change: dict[str, Any], tamper: Any, gates: set[str]) -> None:
    loaded, mirror = _label_world(tmp_path)
    observed = ev.case8_observations(loaded, mirror)
    if tamper is not None:
        tamper(observed)
    scored = ev.score_record(
        "8", {**mirror, **change}, ev.project_case8(observed, "synthetic_only_label_handling"), _shapes()["cases"]["8"]
    )
    assert scored["status"] == "FAIL" and set(scored["gates"]) == gates, scored


_OSV_OBLIGATIONS: Final = {
    "1-batch-and-singleton-swapped", "2-misattributed", "3-match-dropped-slot-0", "4-no-match-shown-missing-slot-1",
    "7-off-list-reference-passed-through", "8-non-canonical-citation", "9-host-query-citation-bound-wrongly",
    "10-empty-vs-missing", "11-slots-reordered", "12-ids-reordered", "12-reply-ids-not-the-products",
    "13-observation-time-restarted", "15-synthetic-claimed-live", "note-added",
}  # fmt: skip


def test_section_5_obligations_build_each_rejection_from_the_mirror_and_require_its_own_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = ev.project_case1(*_case1_inputs(tmp_path), _CLOUD_ROOT)
    monkeypatch.setattr(ev, "replay_case1", lambda loaded: record)
    worlds = []
    for name, build, wanted in (
        ("osv-x", _osv_world, _OSV_OBLIGATIONS),
        ("label-x", _label_world, {"resolved-wording-on-static-evidence", "both-labels-from-one-workspace"}),
    ):
        (tmp_path / name).mkdir()
        loaded, mirror = build(tmp_path / name)
        contract = {**loaded.contract, "cases": {**loaded.contract.get("cases", {}), "8": {"mode": mirror.get("status")}}}
        world = dataclasses.replace(loaded, twin={"cases": {name: mirror}}, shapes=_shapes(), contract=contract)
        result = ev.obligations(world)
        assert set(result["rejections"]) == {f"{name}:{w}" for w in wanted} | _CASE1_REJECTIONS
        assert result["all_rejected"], result["rejections"]
        assert result["held"] == {} and result["deviations"] == {"7:14": ev.NAMED_DEVIATIONS["7:14"]}
        worlds.append(world)
    monkeypatch.setattr(ev, "score_record", lambda *args: {"status": "PASS", "differs": [], "gates": []})
    for world in worlds:
        blind = ev.obligations(world)
        assert not blind["all_rejected"], "a scorer that passes everything must leave rejections unrejected"
    monkeypatch.setattr(ev, "score_record", lambda *args: {"status": "FAIL", "differs": ["x"], "gates": ["timing"]})
    wrong = ev.obligations(worlds[0])
    assert not wrong["all_rejected"], "a rejection under another gate is not its own gate's rejection"


_CLOUD_ROOT: Final = "com.example:cloud-fixture:1"
_CASE1_REJECTIONS: Final = {
    f"case1:{name}"
    for name in ("publication-after-cutoff", "baseline-lost", "managed-syntax-uncited", "support-not-unknown", "full-gate-accepted")
}
_CLOUD_PARENT: Final = "org.springframework.boot:spring-boot-starter-parent:4.1.3"
_CONFIG_BOM: Final = "org.springframework.cloud:spring-cloud-config-dependencies:5.0.7"


def _case1_inputs(tmp: Path, *, status: str = "unknown", **facts: str) -> tuple[Any, ...]:
    """Case 1's inputs as the host builds them: the advice (its facts named as the product names them), the rendered result,
    the fixture's estimate and the corpus exchanges the product asked for, each body digest distinct."""
    from types import SimpleNamespace

    from context_engine.dependency_evidence import Fact

    cloud = parse_coordinate("org.springframework.cloud:spring-cloud-dependencies:2025.1.5")
    starter = parse_coordinate("org.springframework.cloud:spring-cloud-starter-config:5.0.7")
    poms = [ev._pom_url(parse_coordinate(text)) for text in (_CLOUD_PARENT, str(cloud), _CONFIG_BOM, str(starter))]
    urls = [*poms, *(url + ".sha1" for url in poms), f"{ev.CENTRAL}org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml"]
    urls += ["https://start.spring.io/", "https://start.spring.io/dependencies?bootVersion=4.1.3"]
    index = {
        "exchanges": [{"method": "GET", "url": url, "body_sha256": ev.sha256(url.encode())} for url in urls],
        "workspace_roots": {_CLOUD_ROOT: "hex:" + "c" * 64},
    }
    contract = {"selectors": {"boot": "4.1.3", "cloud_train": "2025.1.5", "java": 17}, "sources": {"initializr": {"endpoints": urls[-2:]}}}
    named = {
        "boot support": "unknown",
        "compatibility": "unknown",
        "cloud support": "unknown",
        **{k.replace("_", " "): v for k, v in facts.items()},
    }
    advice = SimpleNamespace(
        status=status,
        baseline=SimpleNamespace(boot="4.1.3", java=17, boot_source=_CLOUD_PARENT),
        candidate=cloud,
        facts=tuple((name, Fact(word, "")) for name, word in named.items()),
        declarations=(
            "<dependencyManagement><dependencies><dependency><groupId>org.springframework.cloud</groupId><artifactId>"
            "spring-cloud-dependencies</artifactId><version>2025.1.5</version><type>pom</type><scope>import</scope></dependency>"
            "</dependencies></dependencyManagement>",
            "<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-config</artifactId></dependency>",
        ),
    )
    declared = SimpleNamespace(group=starter.group, artifact=starter.artifact, version="5.0.7", scope="compile", managed_by=_CONFIG_BOM)
    estimate = SimpleNamespace(
        inventory=SimpleNamespace(declarations=(declared,), notes=()), closure=SimpleNamespace(notes=(), frontier=())
    )
    loaded = ev.Loaded({}, contract, {}, None, {}, index, {}, tmp, {})
    return loaded, advice, SimpleNamespace(status="ok", frontier=()), estimate, [("GET", url, "") for url in urls]


def test_case_1_projects_the_advice_with_cited_custody_and_unknown_support(tmp_path: Path) -> None:
    """v4.9 sections 5 and 8: the BOM, the Config BOM (the starter's management source) and the managed starter come from the
    advice; each custody digest is a corpus exchange the product asked for; missing support is UNKNOWN and the gate unknown."""
    spec = _shapes()["cases"]["1"]
    record = ev.project_case1(*_case1_inputs(tmp_path), _CLOUD_ROOT)
    assert shape.conforms(record, spec) == []
    assert (record["config_bom"], record["config_starter"]) == (_CONFIG_BOM, "org.springframework.cloud:spring-cloud-starter-config")
    assert (record["current_support"], record["full_case_gate"], record["compatibility"]) == ("UNKNOWN", "unknown", "unknown")
    assert record["managed_syntax"]["cloud_bom_declaration"]["scope"] == "import" and record["managed_syntax"]["starter_scope"] == "compile"
    assert len(set(record["evidence_sha256"].values())) == 12, "each cited body is its own exchange"
    accepted = ev.project_case1(
        *_case1_inputs(tmp_path, status="recommended", compatibility="compatible", boot_support="supported", cloud_support="supported"),
        _CLOUD_ROOT,
    )
    assert (accepted["current_support"], accepted["full_case_gate"]) == ("supported", "accepted")
    half = ev.project_case1(
        *_case1_inputs(tmp_path, status="recommended", compatibility="compatible", boot_support="supported"), _CLOUD_ROOT
    )
    assert (half["current_support"], half["full_case_gate"]) == ("UNKNOWN", "unknown"), "one supported fact is not current support"
    ended = ev.project_case1(*_case1_inputs(tmp_path, boot_support="supported", cloud_support="ended"), _CLOUD_ROOT)
    assert ended["current_support"] == "ended"


def test_case_1_refuses_an_uncited_body_and_another_baseline(tmp_path: Path) -> None:
    loaded, advice, result, estimate, matched = _case1_inputs(tmp_path)
    unasked = [row for row in matched if "spring-cloud-starter-config" not in row[1]]
    with pytest.raises(ev.Unprojected, match="corpus exchange the product asked for"):
        ev.project_case1(loaded, advice, result, estimate, unasked, _CLOUD_ROOT)
    other = dataclasses.replace(loaded, contract={**loaded.contract, "selectors": {**loaded.contract["selectors"], "java": 21}})
    with pytest.raises(ev.Unprojected, match="not the case's input"):
        ev.project_case1(other, advice, result, estimate, matched, _CLOUD_ROOT)


def test_case_1_rejections_each_trip_their_own_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    record = ev.project_case1(*_case1_inputs(tmp_path), _CLOUD_ROOT)
    world = ev.Loaded({}, {}, {"cases": {}}, _shapes(), {}, {}, {}, tmp_path, {})
    monkeypatch.setattr(ev, "replay_case1", lambda loaded: record)
    result = ev.obligations(world)
    assert set(result["rejections"]) == _CASE1_REJECTIONS and result["all_rejected"], result["rejections"]

    def refused(loaded: Any) -> Any:
        raise ev.Refused("no cloud fixture")

    monkeypatch.setattr(ev, "replay_case1", refused)
    assert ev.obligations(world)["rejections"] == {"case1:projection": "FAIL: no cloud fixture"}
    monkeypatch.setattr(ev, "replay_case1", lambda loaded: record)
    monkeypatch.setattr(ev, "score_record", lambda *args: {"status": "PASS", "differs": [], "gates": []})
    assert not ev.obligations(world)["all_rejected"], "a scorer that passes everything leaves case 1's rejections unrejected"


def test_case_1_support_rows_observed_after_the_cutoff_are_withheld(tmp_path: Path) -> None:
    before = ev.Loaded({}, {"cutoff_utc": "2026-12-04T18:58:29.657329Z"}, {}, None, {}, {}, {}, tmp_path, {})
    later = dataclasses.replace(before, contract={"cutoff_utc": "2099-01-01T00:00:00Z"})
    assert ev.admissible_support(before) == () and len(ev.admissible_support(later)) > 0


_TODAY: Final = "2026-12-05"


def _support_rows(kind: str) -> Any:
    """A case 2 control in the packaged snapshot's schema: supported, unsupported (2025.1 leaves Boot 4.1; 2025.2 covers it),
    ended (2025.1 covers Boot 4.1 but its support has ended),
    stale (no stated ends, observed long before the evaluation date) or an outage (the snapshot unreadable)."""
    from context_engine.dependency_evidence import load_support

    if kind == "outage":
        return "support_unreadable"
    observed = "2026-09-01T00:00:00Z" if kind == "stale" else "2026-12-04T00:00:00Z"
    end = None if kind == "stale" else "2027-07-31"
    source, digest = "https://api.spring.io/projects/spring-cloud/generations", "sha256:" + "a" * 64
    common = {"source": source, "observed_utc": observed, "digest": digest}
    rows = [
        {"id": "boot", "kind": "boot_support", "scope": {"boot": "4.1"}, "support_end": end, **common},
        {"id": "java", "kind": "boot_requirements", "scope": {"boot": "4.1"}, "java_min": 17, "java_max": 27, **common},
        {"id": "c1", "kind": "cloud_train", "scope": {"train": "2025.1"}, "support_end": "2026-01-31" if kind == "ended" else end, **common,
         "boot_generations": ["4.0"] if kind == "unsupported" else ["4.0", "4.1"]},
        {"id": "c2", "kind": "cloud_train", "scope": {"train": "2025.2"}, "support_end": end, "boot_generations": ["4.1"], **common},
    ]  # fmt: skip
    return load_support(json.dumps({"schema": "optimus.dependency.spring_support/1", "rows": rows}).encode("ascii"))


def _case2_advice(support: Any) -> tuple[Any, Any]:
    """The product's own advice functions on the cloud fixture's baseline under a control, as the service calls them (an
    outage: no rows and the service's unavailable-snapshot frontier)."""
    from datetime import date
    from types import SimpleNamespace

    from context_engine.dependency_evidence import Baseline, Observed, Publication, advise_cloud, central_citation, facts_result

    initializr = json.dumps(
        {
            "bootVersion": "4.1.3",
            "boms": {
                "spring-cloud": {"groupId": "org.springframework.cloud", "artifactId": "spring-cloud-dependencies", "version": "2025.1.5"}
            },
            "dependencies": {
                "cloud-config-client": {
                    "groupId": "org.springframework.cloud",
                    "artifactId": "spring-cloud-starter-config",
                    "bom": "spring-cloud",
                }
            },
        }
    ).encode()
    metadata = (
        b"<metadata><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-dependencies</artifactId>"
        b"<versioning><versions><version>2025.1.5</version></versions></versioning></metadata>"
    )
    cloud = parse_coordinate("org.springframework.cloud:spring-cloud-dependencies:2025.1.5")
    rows = () if isinstance(support, str) else support
    advice = advise_cloud(
        Baseline(17, "java.version", "4.1.3", _CLOUD_PARENT, "2025.1.5"),
        starters=("web", "cloud-config-client", "m5a-unknown-capability"),
        initializr=Observed("observed", "2026-12-04T18:55:36Z", initializr),
        publication=Publication(Observed("observed", "2026-12-04T18:55:40Z", metadata), {"2025.1.5": central_citation(cloud, "")}),
        rows=rows,
        today=date.fromisoformat(_TODAY),
    )
    result = facts_result("advice", advice)
    if isinstance(support, str):
        result = dataclasses.replace(result, frontier=(*result.frontier, f"support snapshot unavailable ({support})"))
    estimate = SimpleNamespace(inventory=SimpleNamespace(notes=()), closure=SimpleNamespace(notes=(), frontier=()))
    return advice, (result, estimate)


def _case2_world(tmp: Path) -> ev.Loaded:
    spring = ["https://spring.io/projects/spring-cloud", "https://docs.spring.io/spring-boot/system-requirements.html"]
    unknown = "https://start.spring.io/pom.xml?type=maven-project&dependencies=m5a-unknown-capability"
    rows = [
        {"method": "GET", "url": spring[0], "status": 308, "location": "/projects/spring-cloud/", "started_utc": "2026-12-04T18:55:40Z",
         "body_sha256": "hex:" + "e" * 64},
        {"method": "GET", "url": spring[1], "status": 200, "location": None, "started_utc": "2026-12-04T18:55:41Z", "body_sha256": "hex:" + "d" * 64},
        {"method": "GET", "url": unknown, "status": 400, "location": None, "started_utc": "2026-12-04T18:55:39Z", "body_sha256": "hex:" + "b" * 64},
    ]  # fmt: skip
    contract = {
        "selectors": {"unknown_capability_control": "m5a-unknown-capability"},
        "sources": {"spring": {"captured_endpoints": spring}},
    }
    return ev.Loaded({}, contract, {}, None, {}, {"exchanges": rows}, {}, tmp, {})


_CASE2_EXPECTED: Final = {  # control -> (status word, pairing, alternate, java bound)
    "supported": ("supported", "none", "none", "Java 17 to 27"),
    "unsupported": ("unsupported", "Boot 4.1 with Spring Cloud 2025.1", "2025.2", "Java 17 to 27"),
    "ended": ("unsupported", "Boot 4.1 with Spring Cloud 2025.1", "2025.2", "Java 17 to 27"),  # 2025.1 covers 4.1, support ended
    "stale": ("stale", "unknown", "unknown", "unknown"),
    "outage": ("outage", "unknown", "unknown", "unknown"),
}


def test_case_2_classifies_each_support_control_with_the_products_own_advice(tmp_path: Path) -> None:
    """v4.9 sections 5 and 8: supported, unsupported (with the official alternate), stale and outage each get their own word;
    missing facts stay unknown; custody fields are the contract's captures, never a product exchange."""
    loaded, spec = _case2_world(tmp_path), _shapes()["cases"]["2"]
    for kind, (status, pairing, alternate, bound) in _CASE2_EXPECTED.items():
        advice, (result, estimate) = _case2_advice(_support_rows(kind))
        record = ev.project_case2(loaded, advice, result, estimate)
        assert shape.conforms(record, spec) == [], kind
        got = (
            record["cloud_support"]["status"],
            record["unsupported_pairing"],
            record["supported_alternate"],
            record["boot_requirements"]["observed"],
        )
        assert got == (status, pairing, alternate, bound), kind
        assert (record["cloud_support"]["http_status"], record["unknown_capability"]["status"]) == (308, 400)
        assert ("cloud support" in record["missing_evidence"]) == (kind in ("stale", "outage")), kind
    from optimus.context import dependency_service

    source = Path(dependency_service.__file__).read_text(encoding="utf-8")
    assert f'f"{ev._SNAPSHOT_UNAVAILABLE} (' in source, "the outage word keys on the service's own frontier text"


def test_case_2_rejections_each_trip_the_classification_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """v4.9 section 5, case 2: classifications swapped, outage and stale swapped, a missing fact filled in, stale shown as
    current. The product's projection under each control stands in for the record here, as the round's records will."""
    loaded = dataclasses.replace(_case2_world(tmp_path), shapes=_shapes())

    def replay(world: Any, support: Any) -> Any:
        advice, (result, estimate) = _case2_advice(support)
        return ev.project_case2(world, advice, result, estimate)

    monkeypatch.setattr(ev, "replay_case2", replay)
    controls = {kind: _support_rows(kind) for kind in ev.CASE2_CONTROLS}
    records = {kind: replay(loaded, control) for kind, control in controls.items()}
    out = ev.case2_rejections(loaded, records, controls)
    assert len(out) == 6 and set(out.values()) == {"PASS"}, out
    monkeypatch.setattr(ev, "score_record", lambda *args: {"status": "FAIL", "differs": ["x"], "gates": ["custody"]})
    assert "PASS" not in ev.case2_rejections(loaded, records, controls).values(), "another gate is not the classification gate"


def test_case_2_refuses_a_declaration_for_the_unknown_capability(tmp_path: Path) -> None:
    advice, (result, estimate) = _case2_advice(_support_rows("supported"))
    leaked = dataclasses.replace(
        advice, declarations=(*advice.declarations, "<dependency><artifactId>m5a-unknown-capability</artifactId></dependency>")
    )
    with pytest.raises(ev.Unprojected, match="unknown capability"):
        ev.project_case2(_case2_world(tmp_path), leaked, result, estimate)


def test_fuzz_scores_a_round_150_mirror_through_the_codec_and_counts_a_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _shapes()["cases"]["5"]
    mirror = {**_why_mirror(), "inputs": {"controls": ["reader"], "corpus": []}, "mirrors": "5"}
    seen = ev.fuzz({"m": mirror}, ev.GRAPH_GATES, {"m": spec}, {"m": "5"})
    assert seen["mutations"] == seen["detected"] > 0 and not seen["missed"] and "paths" in seen["gates"], seen
    monkeypatch.setattr(ev, "score_record", lambda *args: {"status": "PASS", "differs": [], "gates": []})
    assert ev.fuzz({"m": mirror}, ev.GRAPH_GATES, {"m": spec}, {"m": "5"})["missed"]


def test_j5_refuses_a_contract_that_moves_case_5_off_the_web_fixture(tmp_path: Path) -> None:
    contract = {
        "selectors": {"workspace_input_body_sha256": {"web": "hex:w"}, "explicit_profiles": [], "root_property_overrides": {}},
        "cases": {"4": {"pass": "the generated web fixture"}, "5": {"pass": "paths in the cloud fixture"}},
    }
    loaded = ev.Loaded({}, contract, {}, None, {}, {"workspace_roots": {"c:web:1": "hex:w"}}, {}, tmp_path, {})
    with pytest.raises(ev.Refused, match="case 5"):
        ev.gold_note_sharing(loaded, "c:web:1")
    with pytest.raises(ev.Refused, match="case 4's fixture"):
        ev.gold_note_sharing(loaded, "c:other:1")


def test_case_8_refuses_a_mirror_without_one_static_and_one_native_reader(tmp_path: Path) -> None:
    loaded, mirror = _label_world(tmp_path)
    loaded.controls["twin"] = loaded.controls["reader"]
    for controls in (["reader", "twin"], ["reader"], ["reader", "native", "twin"]):
        with pytest.raises(ev.Unprojected, match="exactly one static"):
            ev.case8_observations(loaded, {**mirror, "inputs": {"controls": controls, "corpus": []}})


def test_case_4_projection_refuses_other_reasons_cuts_and_an_unavailable_root() -> None:
    with pytest.raises(ev.Unprojected, match="no word"):
        ev.project_case4(_graph_world(reason="dependency.unknown:http_503"), "mechanism")
    cut = _graph_world()
    with pytest.raises(ev.Unprojected, match="cut"):
        ev.project_case4(ev.GraphReplay(cut.result, ("sends_cap",), {}, ()), "mechanism")
    from context_engine.dependency import FrontierStop

    root_gone = dataclasses.replace(
        cut.result, frontier=(FrontierStop("dependency.unknown:http_404", "org.app:app:1", ("org.app:app:1",)),)
    )
    with pytest.raises(ev.Unprojected, match="unavailable root"):
        ev.project_case4(ev.GraphReplay(root_gone, (), {}, ()), "mechanism")


def test_independent_records_wait_for_every_pinned_file_and_score_each_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """Section 8: nothing scores until all nine files are pinned; then each record is scored against its own control."""
    import types

    doc = {"schema": "optimus.dependency.spring_support/1", "rows": []}
    files: dict[str, Any] = {"record-1": {"r": 1}}
    for kind in ev.CASE2_CONTROLS:
        files[f"record-2-{kind}"] = {"r": kind}
        files[f"control-2-{kind}"] = {"outage": "support_unreadable"} if kind == "outage" else doc
    loaded = types.SimpleNamespace(
        independent={k: v for k, v in files.items() if k != "control-2-stale"}, shapes={"cases": {"1": 1, "2": 2}}
    )
    assert ev.independent_records(loaded) is None  # type: ignore[arg-type]
    loaded.independent = files
    pinned = ev.independent_records(loaded)  # type: ignore[arg-type]
    assert pinned is not None and pinned[0] == {"r": 1} and pinned[2]["outage"] == "support_unreadable" and pinned[2]["stale"] == ()
    monkeypatch.setattr(ev, "replay_case1", lambda loaded: {"r": 1})
    monkeypatch.setattr(ev, "replay_case2", lambda loaded, support: {"r": "outage" if support == "support_unreadable" else "x"})
    monkeypatch.setattr(ev, "score_record", lambda case, rec, act, spec: {"status": "PASS" if rec == act else "FAIL"})
    scores = ev.independent_scores(loaded, pinned)  # type: ignore[arg-type]
    assert scores == {
        "1": {"status": "PASS"},
        "2:outage": {"status": "PASS"},
        **{f"2:{k}": {"status": "FAIL"} for k in ("supported", "unsupported", "stale")},
    }


# --- case 6 after the repair bundle (design v4.13 C3, C4; v4.14 W1, F1, F5, X3, X4; v4.16 G2, G4, G5, G6) ---------------------

_A = "dev.test.alpha"
_ROOT6 = f"{_A}.workspace:root:1.0.0"


def _case6_world(tmp: Path) -> tuple[ev.Loaded, dict[str, Any], dict[str, list[str]]]:
    """_conflict_world plus a managed key and a shared version: the root imports a BOM whose property governs m, declares m
    without a version, and r asks for z:1 as p does. Returns the world, the case 6 mirror and the companion's coordinates."""
    loaded = _conflict_world(tmp)
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": "2026-12-05T09:00:00.123456Z"}

    def serve(gav: str, body: str) -> None:
        g, a, v = gav.split(":")
        url = f"{ev.CENTRAL}{g.replace('.', '/')}/{a}/{v}/{a}-{v}.pom"
        data = f"<project><modelVersion>4.0.0</modelVersion><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>{body}</project>"
        loaded.controls["models"]["payload"] += [
            {**row, "url": url, "reply_body": data},
            {**row, "url": url + ".sha1", "reply_body": hashlib.sha1(data.encode()).hexdigest()},
        ]

    serve(f"{_A}:bom:1", "<packaging>pom</packaging><properties><m.version>1</m.version></properties><dependencyManagement><dependencies>"
          f"<dependency><groupId>{_A}</groupId><artifactId>m</artifactId><version>${{m.version}}</version></dependency></dependencies></dependencyManagement>")  # fmt: skip
    serve(f"{_A}:m:1", "")
    serve(
        f"{_A}:r:1",
        f"<dependencies><dependency><groupId>{_A}</groupId><artifactId>z</artifactId><version>1</version></dependency></dependencies>",
    )
    deps = "".join(
        f"<dependency><groupId>{_A}</groupId><artifactId>{a}</artifactId>{f'<version>{v}</version>' if v else ''}</dependency>"
        for a, v in (("m", ""), ("p", "1"), ("q", "1"), ("r", "1"))
    )
    root = (
        f"<project><modelVersion>4.0.0</modelVersion><groupId>{_A}.workspace</groupId><artifactId>root</artifactId><version>1.0.0</version>"
        f"<dependencyManagement><dependencies><dependency><groupId>{_A}</groupId><artifactId>bom</artifactId><version>1</version>"
        f"<type>pom</type><scope>import</scope></dependency></dependencies></dependencyManagement><dependencies>{deps}</dependencies></project>"
    )
    loaded.controls["reader"]["payload"]["files"]["pom.xml"] = root
    (tmp / "controls" / "models.json").write_text(json.dumps(loaded.controls["models"]), encoding="utf-8")
    coordinates = [_ROOT6, *(f"{_A}:{a}:{v}" for a, v in (("m", 1), ("p", 1), ("q", 1), ("r", 1), ("z", 1), ("z", 2)))]
    mirror = {
        "mirrors": "6",
        "inputs": {"controls": ["reader", "models"], "corpus": []},
        "coverage": "incomplete",
        "managed": {
            "conflict": False,
            "coordinates_ref": "cases.companion.coordinates",
            "effective_version": "1",
            "frontier": [f"{_A}:z: unresolved version requests"],
            "key": f"{_A}:m",
            "management_property": "m.version",
            "management_source": f"{_A}:bom:1",
            "note_subjects_ref": "cases.companion.note_subjects",
            "representative_paths": [[0, 1]],
            "root": _ROOT6,
        },
        "unmanaged": {
            "coordinates_ref": "cases.companion.coordinates",
            "frontier": [
                {
                    "candidates": [f"{_A}:z:1", f"{_A}:z:2"],
                    "expand_candidates": False,
                    "key": f"{_A}:z",
                    "reason": "unresolved version requests",
                }
            ],
            "incoming_path_encoding": "requester splice",
            "key": f"{_A}:z",
            "missing_required_bodies": [],
            "note_subject_encoding_ref": "Index declaration notes by the POM coordinate that supplies them.",
            "note_subjects": {},
            "prefixes": [[0, 2], [0, 3], [0, 4]],
            "request_basis": {"root": "hex:" + hashlib.sha256(root.encode()).hexdigest(), f"{_A}:p:1": "hex:" + "1" * 64},
            "requests_reached_only_below_the_stop": [],
            "root": _ROOT6,
            "scope_on_all_incoming_paths": "compile",
            "suffixes_by_version": {"1": [[2, 5], [4, 5]], "2": [[3, 6]]},
            "uncaptured_bodies_at_intentional_stop": [],
            "versions": ["1", "2"],
            "winner": "unknown",
        },
    }
    return loaded, mirror, {"companion": coordinates}


def _case6_score(loaded: ev.Loaded, expected: dict[str, Any], refs: Any, observed: Any = None) -> dict[str, Any]:
    observed = observed or ev.case6_observations(loaded, expected)
    try:
        actual = ev.project_case6(observed, expected, coordinates_of=refs, sharing={})
    except ev.Unprojected:
        return {"status": "FAIL", "gates": ["unprojected"]}
    return ev.score_record("6", expected, actual, _shapes()["cases"]["6"])


def test_case_6_projects_the_conflict_and_its_managed_counterpart_from_one_host_replay(tmp_path: Path) -> None:
    loaded, mirror, refs = _case6_world(tmp_path)
    observed = ev.case6_observations(loaded, mirror)
    actual = ev.project_case6(observed, mirror, coordinates_of=refs, sharing={})
    assert ev.score_record("6", mirror, actual, _shapes()["cases"]["6"]) == {"status": "PASS", "differs": [], "gates": []}
    # the product's own convention encoding reproduces the record's indices: C3 passes on the product's side, not by echo
    assert ev.splice_encoding(ev.graph_chains(observed["replay"].result, (_A, "z"), ["1", "2"]), refs["companion"]) == (
        mirror["unmanaged"]["prefixes"],
        mirror["unmanaged"]["suffixes_by_version"],
    )
    conflict = observed["replay"].result.conflicts[0]
    assert ev.conflict_paths_hold(observed["replay"].result, conflict)


def test_every_case_6_rejection_and_c4_fault_trips_its_own_gate(tmp_path: Path) -> None:
    loaded, mirror, refs = _case6_world(tmp_path)
    observed = ev.case6_observations(loaded, mirror)
    rejections = ev._conflict_rejections(mirror)
    assert len(rejections) == 22
    for label, mutated, gate in rejections:
        scored = _case6_score(loaded, mutated, refs, observed)
        assert scored["status"] == "FAIL" and gate in scored["gates"], (label, scored)
    for label, tamper, gate in ev._conflict_faults(mirror):
        scored = ev.score_record("6", mirror, ev._faulted6(observed, tamper, mirror, refs, {}), _shapes()["cases"]["6"])
        assert scored["status"] == "FAIL" and scored["gates"] == [gate], (label, scored)


def test_a_record_that_lists_the_same_chains_in_another_order_still_passes(tmp_path: Path) -> None:
    """C3: the comparison is over decoded joined chains. A record listing the same suffixes in another order passes."""
    loaded, mirror, refs = _case6_world(tmp_path)
    reordered = copy.deepcopy(mirror)
    reordered["unmanaged"]["suffixes_by_version"]["1"].reverse()
    reordered["unmanaged"]["prefixes"].reverse()
    assert _case6_score(loaded, reordered, refs)["status"] == "PASS"


def test_chains_on_graph_rejects_a_chain_off_the_graph_or_under_another_version(tmp_path: Path) -> None:
    loaded, mirror, _refs = _case6_world(tmp_path)
    result = ev.case6_observations(loaded, mirror)["replay"].result
    good = {"1": {(_ROOT6, f"{_A}:p:1", f"{_A}:z:1")}}
    assert ev.chains_on_graph(good, result, (_A, "z"))
    assert not ev.chains_on_graph({"2": {(_ROOT6, f"{_A}:p:1", f"{_A}:z:2")}}, result, (_A, "z"))  # p asks for z:1 only
    assert not ev.chains_on_graph({"2": good["1"]}, result, (_A, "z"))  # a chain under another version
    assert not ev.chains_on_graph({"1": {(f"{_A}:p:1", f"{_A}:z:1")}}, result, (_A, "z"))  # not from the root


def test_splice_chains_refuses_a_prefix_no_suffix_uses_and_a_repeated_suffix() -> None:
    coords = ["r", "a", "b", "z:1"]
    assert ev.splice_chains([[0, 1]], {"1": [[1, 3]]}, coords) == {"1": {("r", "a", "z:1")}}
    assert ev.splice_chains([[0, 1], [0, 2]], {"1": [[1, 3]]}, coords) is None  # b requests nothing
    assert ev.splice_chains([[0, 1]], {"1": [[1, 3], [1, 3]]}, coords) is None
    assert ev.splice_chains([[0, 1]], {"1": [[2, 3]]}, coords) is None  # a suffix with no prefix
    assert ev.splice_chains([[0, 1], [0, 1]], {"1": [[1, 3]]}, coords) is None
    assert ev.splice_chains([[2, 1]], {"1": [[1, 3]]}, coords) is None  # two nodes long, not from the root


def test_the_opening_waives_the_four_index_leaves_before_resolution_and_keeps_the_version_keys(tmp_path: Path) -> None:
    loaded, mirror, refs = _case6_world(tmp_path)
    waived = ev.waive_at_opening("6", mirror)["unmanaged"]
    assert not {"coordinates_ref", "incoming_path_encoding", "prefixes"} & set(waived)
    assert waived["suffixes_by_version"] == {"1": [], "2": []}
    assert ev.waive_at_opening("4", mirror) == mirror
    observed = ev.case6_observations(loaded, mirror)
    assert ev.opening_controls(observed, mirror, _shapes()["cases"]["6"], refs, {}) == {
        "unresolvable-reference-passes": "PASS",
        "version-key-removed-fails": "PASS",
    }
    scored = ev.open_case6(observed, mirror, _shapes()["cases"]["6"], refs, {})
    assert scored["index"] == "waived" and scored["status"] == "PASS"


def test_case_6_reads_its_managed_half_from_the_managed_observation(tmp_path: Path) -> None:
    """Task 8 design v2 Q4 (Fable F1): the gold's managed counterpart rests on the web fixture and its conflict on the
    starter, so the two halves take separate observations. The same observation twice is today's record; a managed
    observation without the managed declaration cannot be projected, so the managed half never reads the unmanaged one."""
    loaded, mirror, refs = _case6_world(tmp_path)
    observed = ev.case6_observations(loaded, mirror)
    alone = ev.project_case6(observed, mirror, coordinates_of=refs, sharing={})
    assert ev.project_case6(observed, mirror, coordinates_of=refs, sharing={}, managed_observed=observed) == alone
    bare = {**observed, "declarations": (), "effective_management": {}}  # nothing attributes the managed key
    with pytest.raises(ev.Unprojected, match="managed key"):
        ev.project_case6(observed, mirror, coordinates_of=refs, sharing={}, managed_observed=bare)
    assert ev.project_case6(bare, mirror, coordinates_of=refs, sharing={}, managed_observed=observed) == alone


def _managed_counterpart_world(tmp: Path) -> ev.Loaded:
    """_case6_world whose BOM also manages z through `${z.version}`: the root then governs z, so z is a transitive managed key
    with no conflict (the gold's managed counterpart: the unmanaged conflict's key, managed in another input)."""
    loaded, _mirror, _refs = _case6_world(tmp)
    url = f"{ev.CENTRAL}{_A.replace('.', '/')}/bom/1/bom-1.pom"
    body = (
        f"<project><modelVersion>4.0.0</modelVersion><groupId>{_A}</groupId><artifactId>bom</artifactId><version>1</version>"
        "<packaging>pom</packaging><properties><m.version>1</m.version><z.version>1</z.version></properties>"
        "<dependencyManagement><dependencies>"
        f"<dependency><groupId>{_A}</groupId><artifactId>m</artifactId><version>${{m.version}}</version></dependency>"
        f"<dependency><groupId>{_A}</groupId><artifactId>z</artifactId><version>${{z.version}}</version></dependency>"
        "</dependencies></dependencyManagement></project>"
    )
    payload = loaded.controls["models"]["payload"]
    for row in payload:
        if row["url"] == url:
            row["reply_body"] = body
        elif row["url"] == url + ".sha1":
            row["reply_body"] = hashlib.sha1(body.encode()).hexdigest()
    (tmp / "controls" / "models.json").write_text(json.dumps(loaded.controls["models"]), encoding="utf-8")
    return loaded


def test_case_6_projects_a_transitive_managed_key_through_the_roots_own_management(tmp_path: Path) -> None:
    """Fable 5.2 option E: a managed key the root does not declare is projected from the product's own root management (its
    source and raw entry), at the version of its one node; a representative path list is the claimed one when every path is
    a real path to the key, else every path (so a path off the graph still fails `paths`)."""
    loaded, mirror, refs = _case6_world(tmp_path / "a")
    unmanaged = ev.case6_observations(loaded, mirror)
    managed = ev.case6_observations(_managed_counterpart_world(tmp_path / "b"), mirror)
    assert not managed["replay"].result.conflicts
    expected = copy.deepcopy(mirror)
    expected["managed"].update({"key": f"{_A}:z", "representative_paths": []})
    every = ev.project_case6(unmanaged, expected, coordinates_of=refs, sharing={}, managed_observed=managed)["managed"]
    assert (every["management_source"], every["management_property"], every["effective_version"]) == (f"{_A}:bom:1", "z.version", "1")
    assert every["conflict"] is False and len(every["representative_paths"]) > 1
    expected["managed"]["representative_paths"] = every["representative_paths"][:1]
    one = ev.project_case6(unmanaged, expected, coordinates_of=refs, sharing={}, managed_observed=managed)["managed"]
    assert one["representative_paths"] == every["representative_paths"][:1]
    expected["managed"]["representative_paths"] = [[0, 99]]
    off = ev.project_case6(unmanaged, expected, coordinates_of=refs, sharing={}, managed_observed=managed)["managed"]
    assert off["representative_paths"] == every["representative_paths"]
    expected["managed"]["key"] = f"{_A}:nowhere"
    with pytest.raises(ev.Unprojected, match="govern"):
        ev.project_case6(unmanaged, expected, coordinates_of=refs, sharing={}, managed_observed=managed)


class _Node(SimpleNamespace):
    def __str__(self) -> str:
        return f"{self.group}:{self.artifact}:{self.version}"

    def __hash__(self) -> int:
        return hash(str(self))

    @property
    def key(self) -> tuple[str, str]:
        return (self.group, self.artifact)


def _managed_obs(edges: list[tuple[str, str]], governed: dict[tuple[str, ...], tuple[str, str]], entries: list[Any]) -> dict[str, Any]:
    """A managed observation by hand: root r -> z:1 over each (type, classifier) edge, the root's effective management, and
    the BOM's raw management entries."""
    root, z = _Node(group=_A, artifact="r", version="1"), _Node(group=_A, artifact="z", version="1")
    result = SimpleNamespace(
        roots=(root,), nodes=(root, z), edges=tuple(SimpleNamespace(source=root, target=z, type=k, classifier=c) for k, c in edges)
    )
    return {
        "replay": SimpleNamespace(result=result),
        "declarations": (),
        "effective_management": governed,
        "management": {f"{_A}:bom:1": tuple(entries)},
    }


def _entry(kind: str, classifier: str, version: str) -> Any:
    return SimpleNamespace(group=_A, artifact="z", type=kind, classifier=classifier, version=version)


def test_managed_attribution_follows_the_edges_type_and_classifier_and_the_governing_version() -> None:
    """Fable Task 8 M4: management is keyed by group, artifact, type and classifier, as the product governs an edge; the
    governing version must be the node's own (else the second walk disagrees with the replay)."""
    jar, tests = ("jar", ""), ("test-jar", "")
    governed = {(_A, "z", *jar): ("1", f"{_A}:bom:1"), (_A, "z", *tests): ("9", f"{_A}:other:1")}
    entries = [_entry("jar", "", "${z.version}"), _entry("test-jar", "", "9")]
    assert ev.managed_attribution(_managed_obs([jar], governed, entries), (_A, "z")) == (f"{_A}:bom:1", "1", "z.version")
    with pytest.raises(ev.Unprojected, match="ambiguous"):
        ev.managed_attribution(_managed_obs([jar, tests], governed, entries), (_A, "z"))
    with pytest.raises(ev.Unprojected, match="disagrees"):
        ev.managed_attribution(_managed_obs([jar], {(_A, "z", *jar): ("2", f"{_A}:bom:1")}, entries), (_A, "z"))
    with pytest.raises(ev.Unprojected, match="govern"):
        ev.managed_attribution(_managed_obs([("jar", "sources")], governed, entries), (_A, "z"))


def test_the_managed_reason_is_one_word_from_a_closed_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable Task 8 M3: the preflight's managed-key verdict runs everything the managed half needs, the path enumeration
    included, and names a failure only by a fixed reason."""
    jar = ("jar", "")
    governed = {(_A, "z", *jar): ("1", f"{_A}:bom:1")}
    good = _managed_obs([jar], governed, [_entry("jar", "", "${z.version}")])
    assert ev.managed_reason(good, (_A, "z")) is None
    assert ev.managed_reason(good, (_A, "nowhere")) == "not_governed"
    assert ev.managed_reason(_managed_obs([jar], governed, [_entry("jar", "", "1")]), (_A, "z")) == "literal_entry"
    assert ev.managed_reason(_managed_obs([jar, ("test-jar", "")], governed, []), (_A, "z")) == "ambiguous_entry"

    def capped(result: Any, targets: Any) -> Any:
        raise ev.Unprojected("too many paths")

    monkeypatch.setattr(ev, "_all_paths", capped)
    assert ev.managed_reason(good, (_A, "z")) == "paths_unprojected"
    assert set(ev.MANAGED_REASONS) == {"not_governed", "ambiguous_entry", "literal_entry", "paths_unprojected"}


def test_the_managed_key_table_lists_every_graph_key_and_managed_declaration_with_its_reason() -> None:
    """ADR-059 / Fable's dg1 ruling (2): the gold side reads a public table instead of calling the product (no temporary
    workspace in a read-only sandbox). Every non-root key of the managed replay and every managed root declaration maps to
    its managed_reason word, or PASS."""
    jar = ("jar", "")
    mobs = _managed_obs([jar], {(_A, "z", *jar): ("1", f"{_A}:bom:1")}, [_entry("jar", "", "${z.version}")])
    declared = SimpleNamespace(group=_A, artifact="d", type="jar", classifier="", version="1", managed_by=f"{_A}:bom:1")
    mobs["declarations"] = (declared,)
    assert ev.managed_key_table_from(mobs) == {f"{_A}:d": "literal_entry", f"{_A}:z": "PASS"}  # d: no `${...}` entry


def test_a_second_walk_that_disagrees_with_the_replays_own_attribution_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable Task 8 M4(b): every managed root declaration's own attribution must equal the second walk's, else the option E
    lookup would not be the product's resolution."""
    loaded, mirror, _refs = _case6_world(tmp_path)
    real = ev.root_management

    def skewed(read: Any, root: Any, profiles: Any) -> Any:
        return {k: dataclasses.replace(v, source=f"{_A}:elsewhere:1") for k, v in real(read, root, profiles).items()}

    assert ev.case6_observations(loaded, mirror)["effective_management"]
    monkeypatch.setattr(ev, "root_management", skewed)
    with pytest.raises(ev.Unprojected, match="disagrees"):
        ev.case6_observations(loaded, mirror)


def test_case_6_observations_swapped_or_mis_rooted_are_refused(tmp_path: Path) -> None:
    """Fable v2 finding 2: the unmanaged observation must be rooted at gold case 6's input and the managed one at case 4's."""
    loaded, mirror, _refs = _case6_world(tmp_path)
    observed = ev.case6_observations(loaded, mirror)
    root = str(observed["replay"].result.roots[0])
    ev.check_case6_roots(observed, observed, {"6": root, "4": root})
    with pytest.raises(ev.Refused, match="case 6 input"):
        ev.check_case6_roots(observed, observed, {"6": "org.x:starter:1", "4": root})
    with pytest.raises(ev.Refused, match="case 4 input"):
        ev.check_case6_roots(observed, observed, {"6": root, "4": "org.x:web:1"})


def _gold7_observed() -> dict[str, Any]:
    """Three captured advisory exchanges and the route's replies to them, as `gold7_observations` returns them."""
    pos, emp = f"{_A}:p:1", f"{_A}:e:1"
    positive = json.dumps(
        {"vulns": [{"id": "GHSA-bbbb-bbbb-bbbb", "references": [{"url": "https://example.org/a"}]}, {"id": "CVE-2026-0001"}]}
    )
    batch = json.dumps({"results": [{"vulns": [{"id": "GHSA-bbbb-bbbb-bbbb"}, {"id": "CVE-2026-0001"}]}, {}]})
    times = {
        "batch": "2026-12-04T18:55:41.282625Z",
        "positive_singleton": "2026-12-04T18:55:41.960830Z",
        "empty_singleton": "2026-12-04T18:55:42.701205Z",
    }
    ids = ["CVE-2026-0001", "GHSA-bbbb-bbbb-bbbb"]

    def reply(kind: str, results: list[Any]) -> dict[str, Any]:
        return {"status": "observed", "observed_utc": times[kind][:23] + "Z", "results": results}

    return {
        "requests": {"batch": [pos, emp], "positive_singleton": [pos], "empty_singleton": [emp]},
        "replies": {
            "batch": reply(
                "batch",
                [{"ids": ids, "continuation": False, "vulns_present": True}, {"ids": [], "continuation": False, "vulns_present": False}],
            ),
            "positive_singleton": reply("positive_singleton", [{"ids": ids, "continuation": False, "vulns_present": True}]),
            "empty_singleton": reply("empty_singleton", [{"ids": [], "continuation": False, "vulns_present": False}]),
        },
        "rows": {
            "batch": {"started_utc": times["batch"], "body": batch},
            "positive_singleton": {"started_utc": times["positive_singleton"], "body": positive},
            "empty_singleton": {"started_utc": times["empty_singleton"], "body": "{}"},
        },
    }


def test_gold_case_7_projects_the_route_replies_and_their_matched_exchanges() -> None:
    """Design v2 Q5 (Fable F5): statuses through the product's own slot rule, IDs in reply order when they equal the route's,
    custody only while the route reports the row's own time, the coordinates from the recorded requests."""
    observed = _gold7_observed()
    record = ev.project_gold7(observed, {"live_observations": {"off_list_reference_example_host": "example.org"}})
    lo = record["live_observations"]
    assert record["coverage"] == "live"
    assert lo["batch"]["slot_statuses"] == ["matched", "no match"]
    assert lo["batch"]["empty_slot"] == {}
    assert lo["batch"]["request_started_utc"] == "2026-12-04T18:55:41.282625Z"
    assert lo["batch"]["response_sha256"] == ev.sha256(observed["rows"]["batch"]["body"].encode())
    assert lo["positive_ids_in_response_order"] == ["GHSA-bbbb-bbbb-bbbb", "CVE-2026-0001"]
    assert (lo["positive_coordinate"], lo["empty_coordinate"]) == (f"{_A}:p:1", f"{_A}:e:1")
    assert lo["empty_singleton"]["body"] == {} and lo["off_list_reference_example_host"] == "example.org"
    late = copy.deepcopy(observed)
    late["replies"]["empty_singleton"]["observed_utc"] = "2026-12-04T18:56:00.000Z"
    assert ev.project_gold7(late, {})["live_observations"]["empty_singleton"]["response_sha256"] == ev._NO_WORD
    other = copy.deepcopy(observed)
    other["replies"]["positive_singleton"]["results"][0]["ids"] = ["CVE-2026-0001"]
    assert ev.project_gold7(other, {})["live_observations"]["positive_ids_in_response_order"] == ev._NO_WORD
    shown = copy.deepcopy(observed)
    shown["replies"]["positive_singleton"]["note"] = "example.org"
    host = {"live_observations": {"off_list_reference_example_host": "example.org"}}
    assert ev.project_gold7(shown, host)["live_observations"]["off_list_reference_example_host"] == ev._NO_WORD


def test_gold_case_7_rehearsal_rejects_every_targeted_departure() -> None:
    """Design v2 Q5: the product's own projection passes and each case 7 rejection that applies at the opening fails."""
    spec = json.loads(Path("reports/plan12-memory-m5a/sealed-set/case-shapes.json").read_bytes())["cases"]["7"]
    found = ev.rehearse_gold7(_gold7_observed(), spec)
    assert found["clean"] == "PASS" and found["rejected"] and all(found["rejected"].values()), found


def test_the_osv_route_replay_judges_freshness_as_at_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    """Task 8: like the host path, the advisory route's Gateway clock starts at the latest capture, so the evaluation's own
    delay never makes a captured reply stale (a stale empty slot is `failed`, never `no match`)."""
    from optimus_gateway import dependency_fixture
    from tools.plan12_memory import m5a_capacity as capacity

    seen: list[Any] = []

    class Corpus:
        exchanges = {"a": SimpleNamespace(observed_ms=5), "b": SimpleNamespace(observed_ms=9), "c": SimpleNamespace(observed_ms=None)}

    class Replay:
        def __init__(self, transport: Any, policy: Any, *, start_ms: int | None = None) -> None:
            seen.append(start_ms)

        @contextlib.contextmanager
        def session(self) -> Iterator[Any]:
            run = SimpleNamespace(grant_direct=lambda action, fields: None, call=lambda *a, **k: {"status": "observed"})
            yield SimpleNamespace(open_run=lambda **k: run), None

    monkeypatch.setattr(dependency_fixture.FixtureTransport, "from_corpus", classmethod(lambda cls, *a, **k: Corpus()))
    monkeypatch.setattr(capacity, "_Replay", Replay)
    loaded = SimpleNamespace(kit=Path("kit"))
    request = {"identities": [f"{_A}:p:1"], "provenance": {"body_sha256": "hex:1"}, "request": b"{}"}
    assert ev.osv_route_replies(loaded, {"positive_singleton": request})["positive_singleton"]["status"] == "observed"
    assert seen == [9]
    stale = SimpleNamespace(grant_direct=lambda action, fields: None, call=lambda *a, **k: {"status": "observed", "stale": True})

    @contextlib.contextmanager
    def stale_session(self: Any) -> Iterator[Any]:
        yield SimpleNamespace(open_run=lambda **k: stale), None

    monkeypatch.setattr(Replay, "session", stale_session)
    with pytest.raises(ev.Unprojected, match="stale"):  # Fable H3: a stale empty slot would read `failed`, not `no match`
        ev.osv_route_replies(loaded, {"positive_singleton": request})


def _d3(mirror: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    twin = {"cases": {"cut": mirror}}
    repair = {
        "d3_exceptions": {"exceptions": [{"case": "6", "path": "$.unmanaged.scope_on_all_incoming_paths", "branch": "second_word"}]},
        "d3_derived": {"case": "6", "unrun": ["$.coverage", "$.unmanaged.frontier[].reason"], "contract_fixed": ["$.unmanaged.winner"]},
    }
    return twin, repair


def test_the_unrun_set_is_the_listed_entries_plus_the_derived_one_word_paths_and_winner_is_contract_fixed(tmp_path: Path) -> None:
    _loaded, mirror, _refs = _case6_world(tmp_path)
    twin, repair = _d3(mirror)
    found = ev.d3_unrun(twin, repair)
    assert found["derived"] == ["$.coverage", "$.unmanaged.frontier[].reason"]  # written out, not echoed from the pin
    assert found["unrun"] == ["$.coverage", "$.unmanaged.frontier[].reason", "$.unmanaged.scope_on_all_incoming_paths"]
    assert "$.unmanaged.winner" not in found["unrun"] and found["contract_fixed"] == ["$.unmanaged.winner"]
    assert found["branches"] == {"$.unmanaged.scope_on_all_incoming_paths": "second_word"}  # #864 item 4: the report keeps it
    with pytest.raises(ev.Refused, match="pinned"):
        ev.d3_unrun(twin, {**repair, "d3_derived": {**repair["d3_derived"], "unrun": ["$.coverage"]}})
    off = copy.deepcopy(mirror)
    off["unmanaged"]["frontier"][0]["reason"] = "stopped somehow"
    with pytest.raises(ev.Refused, match="vocabulary"):  # G6
        ev.d3_unrun(*_d3(off))


def test_a_stop_counts_as_expanded_only_when_one_of_its_own_candidates_models_was_asked_for() -> None:
    """#864 item 2: expansion is per stop. Anything walked below a stop's candidates needs a candidate's model, so a stop whose
    candidates' models were never asked for is unexpanded, even when another conflict's candidates were walked and pruned."""
    asked = {ev._central_pom(f"{_A}:z:1")}
    assert ev.candidates_expanded([f"{_A}:z:1", f"{_A}:z:2"], asked)
    assert not ev.candidates_expanded([f"{_A}:y:1", f"{_A}:y:2"], asked)


def test_a_map_waived_by_key_and_value_leaves_both_records_whole() -> None:
    """Fable v2 finding 1: a map whose `{key}` and `{}` leaves are both waived is removed from both sides, so different note
    keys and values give the same verdict; `suffixes_by_version` (only its values waived) keeps its keys scored."""
    record = {"note_subjects": {f"{_A}:x:1": "declares repositories"}, "status": "synthetic"}
    assert ev.waive_at_opening("7", record) == {"status": "synthetic"}
    assert ev.waive_at_opening("8", record) == {"status": "synthetic"}
    assert ev.waive_at_opening("4", {"warm_timing": "anything", "root": "r"}) == {"root": "r"}
    assert ev.waive_at_opening("5", record) == record  # not waived for case 5
    six = {"unmanaged": {"suffixes_by_version": {"1": [[0, 1]], "2": [[2, 3]]}}}
    assert ev.waive_at_opening("6", six) == {"unmanaged": {"suffixes_by_version": {"1": [], "2": []}}}


def test_case_1s_compatibility_is_waived_at_the_opening() -> None:
    """Operator, 2026-12-10: "Narrow waiver" (ADR-059): the re-encoded gold's compatibility has no codec word."""
    assert ev.waive_at_opening("1", {"compatibility": "x", "coverage": "complete"}) == {"coverage": "complete"}


def test_case_6_drops_only_the_note_entries_whose_gold_value_misses_the_codec(monkeypatch: pytest.MonkeyPatch) -> None:
    """Operator, 2026-12-10: "Narrow waiver" (ADR-059; Fable's entry-level rule): an unmanaged note entry whose gold value is
    outside the codec leaves both sides; every other entry, and the product's own extra subjects, stay scored. Only a flag
    reaches the verdict, never a count or a subject."""
    good, bad, unsorted, extra = (f"{_A}:{n}:1" for n in ("g", "b", "u", "e"))
    word = "repository declarations"
    expected = {
        "key": "k",
        "unmanaged": {
            "note_subjects": {good: word, bad: "not a note kind", unsorted: "repository declarations; non-explicit profile declarations"}
        },
    }
    actual = {"key": "k", "unmanaged": {"note_subjects": {good: word, bad: word, unsorted: word, extra: word}}}
    kept_e, kept_a, applied = ev.drop_uncoded_entries("6", expected, actual)
    assert applied and kept_e["unmanaged"]["note_subjects"] == {good: word}
    assert kept_a["unmanaged"]["note_subjects"] == {good: word, extra: word}
    assert expected["unmanaged"]["note_subjects"][bad] == "not a note kind"  # the inputs are not changed
    clean = {"unmanaged": {"note_subjects": {good: word}}}
    assert ev.drop_uncoded_entries("6", clean, clean) == (clean, clean, False)
    assert ev.drop_uncoded_entries("4", expected, actual)[2] is False  # no entry rule for case 4
    monkeypatch.setattr(ev, "score_record", lambda case_id, e, a, spec: {"status": "PASS", "gates": {}, "seen": (e, a)})
    scored = ev.score_opening("6", expected, actual, {})
    assert scored["entries_waived"] == ["6:$.unmanaged.note_subjects{}"] and scored["seen"][0]["unmanaged"]["note_subjects"] == {good: word}
    assert "entries_waived" not in ev.score_opening("6", clean, clean, {})


def test_the_opening_lists_each_cases_own_waived_leaves_and_keeps_index_for_case_6() -> None:
    """Fable v2 finding 8: `index: waived` names case 6's index only; every case lists its own waived leaves."""
    spec = {"type": "object", "required": {"status": {"type": "string"}, "note_subjects": {"type": "map", "values": {"type": "string"}}}}
    scored = ev.score_opening("8", {"status": "s", "note_subjects": {"a": "b"}}, {"status": "s", "note_subjects": {}}, spec)
    assert "index" not in scored and scored["waived"] == ["8:$.note_subjects{key}", "8:$.note_subjects{}"]


def test_the_opening_never_resolves_or_decodes_a_waived_leaf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neon CP3 finding 1: X3's order is enforced by `open_case6`. Resolution sees no unmanaged reference, and decoding never
    sees the waived index leaves."""
    loaded, mirror, refs = _case6_world(tmp_path)
    observed = ev.case6_observations(loaded, mirror)
    seen: list[Any] = []
    real_ref, real_splice = ev.coordinates_reference, ev.splice_chains
    monkeypatch.setattr(ev, "coordinates_reference", lambda ref, *a: seen.append(ref) or real_ref(ref, *a))
    monkeypatch.setattr(ev, "splice_chains", lambda p, s, c: seen.append(("splice", p, s)) or real_splice(p, s, c))
    bad = copy.deepcopy(mirror)
    bad["unmanaged"]["coordinates_ref"] = "cases.no-such-case.coordinates"
    assert ev.open_case6(observed, bad, _shapes()["cases"]["6"], refs, {})["status"] == "PASS"
    assert "cases.no-such-case.coordinates" not in seen
    assert not any(isinstance(s, tuple) and s[1] is not None for s in seen)  # no prefixes ever decoded


def test_path_enumeration_refuses_at_the_products_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    from context_engine import dependency_evidence

    monkeypatch.setattr(dependency_evidence, "_paths", lambda result, targets: [()] * dependency_evidence.MAX_PATHS)
    with pytest.raises(ev.Unprojected, match="cap"):
        ev._all_paths(None, set())


def test_a_manifest_that_pins_part_of_the_repair_set_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev, "_git", lambda repository, *args: "f" * 40)
    repo, kit = _kit(tmp_path)
    manifest = json.loads((repo / ev.MANIFEST).read_bytes())
    manifest["index_convention"] = {"path": "contract.json", "sha256": "hex:" + "0" * 64}
    (repo / ev.MANIFEST).write_bytes(ev.canonical(manifest))
    with pytest.raises(ev.Refused, match="part of the repair set"):
        ev.load(repo / "contract.json", kit, repo)


_CANARY: Final = "gold-canary-7f3a"  # a stand-in gold value that must never reach the report, stdout or stderr


def _qual_world(tmp: Path, monkeypatch: pytest.MonkeyPatch, *, cases: dict[str, Any] | None = None) -> tuple[ev.Loaded, Path]:
    """A stand-in kit and gold for the driver's own logic: every case's record is `{"v": <canary>}`, the product's
    projection returns the same, and the scorer compares them. The real projections run in the dry run (design v2 Q7)."""
    kit = tmp / "kit"
    (kit / "reseal" / "sealed").mkdir(parents=True)
    (kit / "seal").mkdir()
    cases = {cid: {"v": _CANARY} for cid in ev.SCORED_CASES} if cases is None else cases
    data = ev.canonical({"schema": "stand-in", "cases": cases})
    (kit / ev.GOLD_KIT_PATH).write_bytes(data)
    spec = {"type": "object", "required": {"v": {"type": "string"}}}
    loaded = ev.Loaded(
        manifest={"gold": {"kit_path": ev.GOLD_KIT_PATH, "sha256": ev.sha256(data)}},
        contract={"gold_sha256": ev.sha256(data), "cases": {"8": {"mode": "m"}}},
        twin={},
        shapes={"envelope": {"type": "object", "required": {"schema": {"type": "string"}}}, "cases": dict.fromkeys(ev.SCORED_CASES, spec)},
        witness={},
        index={},
        controls={},
        kit=kit,
        custody={"contract": "PASS"},
    )
    state = {"head": "git:" + "a" * 40, "tree": "git:" + "b" * 40, "dirty": False}
    monkeypatch.setattr(ev, "_git_state", lambda repository: dict(state))
    monkeypatch.setattr(ev, "candidate_reconciliation", lambda repository, heads: {"passed": True})
    monkeypatch.setattr(ev, "interpreter_faults", lambda repository: [])
    monkeypatch.setattr(ev, "tested_source", lambda repository, *, commit, only=None: {"objects": {"src": "git:c"}})
    monkeypatch.setattr(ev, "timing_gate", lambda loaded, repository, web, roots: {"status": "PASS"})
    monkeypatch.setattr(ev, "project_gold", lambda case_id, observed, gold, mode8: {"v": _CANARY})
    monkeypatch.setattr(
        ev, "score_opening", lambda cid, exp, act, spec: {"status": "PASS" if exp == act else "FAIL", "gates": [] if exp == act else ["x"]}
    )
    return loaded, kit


def _qualify(loaded: ev.Loaded, out: Path, **overrides: Any) -> dict[str, Any]:
    return ev.qualification(
        loaded,
        Path("."),
        Path("contract.json"),
        out,
        rehearse=overrides.pop("rehearse", lambda loaded, repository: {"passed": True, "required": {}, "d3_unrun": None}),
        observe=overrides.pop("observe", lambda loaded, repository: {"case7_rehearsal": {}, "web": None, "roots": {}}),
        reload=overrides.pop("reload", lambda: loaded),
        preflight=overrides.pop("preflight", lambda loaded, repository: {"status": "PASS"}),
        **overrides,
    )


def test_qualification_writes_the_opening_record_before_reading_and_never_records_a_gold_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded, kit = _qual_world(tmp_path, monkeypatch)
    out = tmp_path / "q.json"
    report = _qualify(loaded, out)
    assert report["passed"] is True and report["gold_opened"] is True
    assert report["cases"]["3"]["status"] == "DEFERRED"
    assert report["case_ids"] == {"case_missing": [], "case_extra": False, "case3_present": False}
    assert _CANARY not in out.read_text(encoding="utf-8")
    assert list((kit / "seal").glob("gold-opening-*.json"))
    with pytest.raises(ev.Refused, match="spent gold"):
        _qualify(loaded, tmp_path / "q2.json")  # a second run from any output is refused


def test_the_report_carries_case_6s_entry_waiver_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's narrow-waiver review: the qualification report keeps score_opening's `entries_waived` flag (ADR-059's
    disclosure), and a case whose entries were not dropped carries none."""
    loaded, _ = _qual_world(tmp_path, monkeypatch)
    flagged = {"6": {"status": "PASS", "gates": [], "entries_waived": ["6:$.unmanaged.note_subjects{}"]}}
    monkeypatch.setattr(ev, "score_opening", lambda cid, exp, act, spec: flagged.get(cid, {"status": "PASS", "gates": []}))
    report = _qualify(loaded, tmp_path / "q.json")
    assert report["cases"]["6"]["entries_waived"] == ["6:$.unmanaged.note_subjects{}"]
    assert "entries_waived" not in report["cases"]["5"]


def test_a_deferred_case_3_entry_is_recorded_and_never_read_or_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Operator 2026-12-10 ("Recorded, not failing"; Fable H1): the contract lists case 3 as deferred, so its presence is a
    recorded flag; it is never projected or scored. Any other extra id still fails, recorded as a flag, never by its key."""
    cases = {cid: {"v": _CANARY} for cid in ev.SCORED_CASES}
    loaded, _kit = _qual_world(tmp_path / "a", monkeypatch, cases={**cases, "3": {"v": _CANARY, "x": [_CANARY]}})
    projected: list[str] = []
    monkeypatch.setattr(ev, "project_gold", lambda case_id, observed, gold, mode8: projected.append(case_id) or {"v": _CANARY})
    report = _qualify(loaded, tmp_path / "a" / "q.json")
    assert report["passed"] is True and "3" not in projected
    assert report["case_ids"] == {"case_missing": [], "case_extra": False, "case3_present": True}
    loaded, _kit = _qual_world(tmp_path / "b", monkeypatch, cases={**cases, "x-" + _CANARY: {"v": _CANARY}})
    out = tmp_path / "b" / "q.json"
    report = _qualify(loaded, out)
    assert report["passed"] is False and report["case_ids"]["case_extra"] is True
    assert _CANARY not in out.read_text(encoding="utf-8")
    assert _CANARY not in out.read_text(encoding="utf-8")


def test_qualification_refuses_before_the_opening_and_leaves_the_gold_unopened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded, kit = _qual_world(tmp_path, monkeypatch)
    failing = {"passed": False, "required": {"x": False}, "d3_unrun": None}
    with pytest.raises(ev.Refused, match="rehearsal"):
        _qualify(loaded, tmp_path / "a.json", rehearse=lambda loaded, repository: failing)
    monkeypatch.setattr(ev, "candidate_reconciliation", lambda repository, heads: {"passed": False})
    with pytest.raises(ev.Refused, match="Task 7 candidate"):
        _qualify(loaded, tmp_path / "b.json")
    monkeypatch.setattr(ev, "candidate_reconciliation", lambda repository, heads: {"passed": True})
    monkeypatch.setattr(ev, "interpreter_faults", lambda repository: ["optimus.x"])
    with pytest.raises(ev.Refused, match="outside this checkout"):
        _qualify(loaded, tmp_path / "c.json")
    monkeypatch.setattr(ev, "interpreter_faults", lambda repository: [])

    def unobservable(loaded: ev.Loaded, repository: Path) -> dict[str, Any]:
        raise ev.Unprojected("a managed key no root declaration is managed for")

    with pytest.raises(ev.Refused, match="product observation"):
        _qualify(loaded, tmp_path / "d.json", observe=unobservable)
    with pytest.raises(ev.Refused, match="preflight"):
        _qualify(loaded, tmp_path / "f.json", preflight=lambda loaded, repository: {"status": "FAIL"})

    def broken(loaded: ev.Loaded, repository: Path) -> dict[str, Any]:
        raise KeyError(_CANARY)

    with pytest.raises(ev.Refused, match=r"product observation could not be made \(KeyError\)"):
        _qualify(loaded, tmp_path / "g.json", observe=broken)
    monkeypatch.setattr(ev, "timing_gate", lambda loaded, repository, web, roots: {"status": "FAIL"})
    with pytest.raises(ev.Refused, match="timing"):
        _qualify(loaded, tmp_path / "h.json")
    monkeypatch.setattr(ev, "timing_gate", lambda loaded, repository, web, roots: {"status": "PASS"})
    (kit / ev.GOLD_KIT_PATH).unlink()
    with pytest.raises(ev.Refused, match="absent"):
        _qualify(loaded, tmp_path / "e.json")
    for name in "abcdefgh":
        assert _CANARY not in (tmp_path / f"{name}.json").read_text(encoding="utf-8")
        assert json.loads((tmp_path / f"{name}.json").read_bytes())["gold_opened"] is False
    assert not list((kit / "seal").glob("gold-opening-*.json"))


def test_the_retired_gold_and_any_other_gold_path_are_refused_before_the_opening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-059: the first gold is retired unopened, so a contract that pins its digest is refused, and so is any gold path
    other than the re-sealed one."""
    loaded, kit = _qual_world(tmp_path, monkeypatch)
    retired = next(iter(ev.RETIRED_GOLD))
    old = dataclasses.replace(
        loaded, contract={**loaded.contract, "gold_sha256": retired}, manifest={"gold": {**loaded.manifest["gold"], "sha256": retired}}
    )
    with pytest.raises(ev.Refused, match="retired"):
        _qualify(old, tmp_path / "a.json")
    elsewhere = dataclasses.replace(loaded, manifest={"gold": {**loaded.manifest["gold"], "kit_path": "seal/sealed/gold.json"}})
    with pytest.raises(ev.Refused, match="sealed path"):
        _qualify(elsewhere, tmp_path / "b.json")
    assert not list((kit / "seal").glob("gold-opening-*.json"))


def test_qualification_failures_after_the_opening_are_value_free(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cases = {cid: {"v": _CANARY} for cid in ev.SCORED_CASES if cid != "5"}
    cases["9"] = {"v": _CANARY}
    cases["6"] = {"v": 1, "w": _CANARY}  # departs from the shape
    loaded, _kit = _qual_world(tmp_path, monkeypatch, cases=cases)

    def project(case_id: str, observed: Any, gold: Any, mode8: str) -> dict[str, Any]:
        if case_id == "7":
            raise ev.Unprojected(f"leaks {_CANARY}")
        return {"v": "product"} if case_id == "8" else {"v": _CANARY}

    monkeypatch.setattr(ev, "project_gold", project)
    out = tmp_path / "q.json"
    report = _qualify(loaded, out)
    assert report["passed"] is False
    assert report["case_ids"] == {"case_missing": ["5"], "case_extra": True, "case3_present": False}
    assert report["cases"]["5"] == {"status": "FAIL", "gate": "case_missing"}
    assert report["cases"]["6"] == {"status": "FAIL", "gate": "gold_shape_unrehearsed"}
    assert report["cases"]["7"] == {"status": "FAIL", "gate": "Unprojected"}
    assert report["cases"]["8"]["status"] == "FAIL"
    assert _CANARY not in out.read_text(encoding="utf-8")


def test_a_gold_digest_mismatch_or_a_source_change_stops_the_spent_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded, kit = _qual_world(tmp_path, monkeypatch)
    wrong = dataclasses.replace(loaded, contract={**loaded.contract, "gold_sha256": "hex:" + "0" * 64})
    wrong = dataclasses.replace(wrong, manifest={"gold": {**loaded.manifest["gold"], "sha256": "hex:" + "0" * 64}})
    with pytest.raises(ev.Refused, match="gold_digest_mismatch"):
        _qualify(wrong, tmp_path / "a.json")
    assert json.loads((tmp_path / "a.json").read_bytes())["gold_opened"] is True
    changed = dataclasses.replace(loaded, custody={"contract": "substituted"})
    with pytest.raises(ev.Refused, match="source_or_custody_changed"):
        _qualify(loaded, tmp_path / "b.json", reload=lambda: changed)
    report = json.loads((tmp_path / "b.json").read_bytes())
    assert report["passed"] is False and report["stopped"] == "source_or_custody_changed"


def test_the_preflight_gate_binds_the_codec_shapes_gold_and_candidate_and_needs_exactly_the_passing_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design v2 Q9 with Fable's Task 8 M2: the pinned record names the codec and shape checker at HEAD, the pinned case
    shapes, the gold digest the run itself verified, and a head HEAD descends from with the bound paths unchanged; its lines
    are exactly the passing set once each, the managed-key line included."""
    blobs = {"HEAD:tools/plan12_memory/m5a_codec.py": "c" * 40, "HEAD:tools/plan12_memory/m5a_shape.py": "s" * 40}
    monkeypatch.setattr(ev, "_git", lambda repository, *args: blobs[args[-1]])
    bound = {"ok": True}
    monkeypatch.setattr(ev, "unchanged_since", lambda repository, head, paths: bound["ok"] and head == "git:" + "d" * 40)
    lines = list(ev.PREFLIGHT_PASSING)
    record = {
        "schema": ev.PREFLIGHT_SCHEMA,
        "identity": {
            "codec": "git:" + "c" * 40,
            "shape_checker": "git:" + "s" * 40,
            "case_shapes": "hex:" + "2" * 64,
            "gold": "hex:" + "1" * 64,
            "head": "git:" + "d" * 40,
            "managed_table": "hex:" + "7" * 64,
        },
        "lines": lines,
    }
    table = {"digest": "hex:" + "7" * 64}
    monkeypatch.setattr(ev, "managed_table_digests", lambda loaded, repository: (table["digest"], "hex:" + "7" * 64))

    def gate(value: dict[str, Any]) -> str:
        data = ev.canonical(value)
        (tmp_path / "preflight.json").write_bytes(data)
        loaded = ev.Loaded(
            manifest={
                "preflight": {"path": "preflight.json", "sha256": ev.sha256(data)},
                "codec": "git:" + "c" * 40,
                "shape_checker": "git:" + "s" * 40,
                "case_shapes": {"sha256": "hex:" + "2" * 64},
            },
            contract={"gold_sha256": "hex:" + "1" * 64},
            twin={},
            shapes=None,
            witness={},
            index={},
            controls={},
            kit=tmp_path,
            custody={},
        )
        return ev.preflight_gate(loaded, tmp_path)["status"]

    def ident(**changed: str) -> dict[str, Any]:
        return {**record, "identity": {**record["identity"], **changed}}

    assert "case 6: managed_key PASS" in lines and len(lines) == len(set(lines))
    assert gate(record) == "PASS"
    assert gate({**record, "lines": [line for line in lines if "managed_key" not in line]}) == "FAIL"  # the bit is required
    assert gate({**record, "lines": [*lines, lines[4].replace("words PASS", "words FAIL")]}) == "FAIL"  # FAIL, then PASS
    assert gate({**record, "lines": [*lines, lines[4]]}) == "FAIL"  # a repeated line
    assert gate({**record, "lines": lines[:-1]}) == "FAIL"
    assert gate({**record, "lines": [*lines, "case 6: value org.x:y"]}) == "FAIL"
    assert gate(ident(gold="hex:" + "0" * 64)) == "FAIL"
    assert gate(ident(codec="git:" + "e" * 40)) == "FAIL"
    assert gate(ident(head="git:" + "e" * 40)) == "FAIL"  # another candidate
    bound["ok"] = False
    assert gate(record) == "FAIL"  # a bound path changed since the preflight's head
    bound["ok"] = True
    table["digest"] = "hex:" + "8" * 64
    assert gate(record) == "FAIL"  # the committed table is not the one regenerated from public inputs
    table["digest"] = "hex:" + "7" * 64
    assert gate(ident(managed_table="hex:" + "9" * 64)) == "FAIL"
    blobs["HEAD:tools/plan12_memory/m5a_shape.py"] = "e" * 40
    assert gate(record) == "FAIL"


def test_unchanged_since_needs_an_ancestor_head_and_untouched_bound_paths(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(tmp_path), *args], capture_output=True, text=True, check=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.invalid")
    git("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("1", encoding="utf-8")
    (tmp_path / "b.txt").write_text("1", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "one")
    first = "git:" + git("rev-parse", "HEAD")
    (tmp_path / "b.txt").write_text("2", encoding="utf-8")
    git("commit", "-q", "-am", "two")
    assert ev.unchanged_since(tmp_path, first, ["a.txt"]) is True
    assert ev.unchanged_since(tmp_path, first, ["a.txt", "b.txt"]) is False
    git("checkout", "-q", "-b", "side", first.removeprefix("git:"))
    (tmp_path / "c.txt").write_text("1", encoding="utf-8")
    git("add", ".")
    git("commit", "-q", "-m", "side")
    side = "git:" + git("rev-parse", "HEAD")
    git("checkout", "-q", "-")
    assert ev.unchanged_since(tmp_path, side, ["a.txt"]) is False  # not an ancestor
    assert ev.unchanged_since(tmp_path, "git:" + "0" * 40, ["a.txt"]) is False


def test_main_runs_qualification_with_no_overrides_and_stops_value_free_after_the_opening(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def qualification(loaded: Any, repository: Path, contract: Path, out: Path, **overrides: Any) -> dict[str, Any]:
        seen["overrides"] = overrides
        out.write_bytes(ev.canonical({"gold_opened": True}))
        raise ev.Unprojected(f"leaks {_CANARY}")

    monkeypatch.setattr(ev, "load", lambda contract, kit, repository: SimpleNamespace(contract={"gold_sha256": "hex:ab"}))
    monkeypatch.setattr(ev, "qualification", qualification)
    args = ["--phase", "qualification", "--contract", "c.json", "--kit", str(tmp_path), "--output", str(tmp_path / "q.json")]
    with pytest.raises(SystemExit) as stopped:
        ev.main(args)
    assert stopped.value.code == 2 and stopped.value.__cause__ is None and stopped.value.__suppress_context__
    assert seen["overrides"] == {}
    captured = capsys.readouterr()
    assert _CANARY not in captured.out + captured.err and "stopped after the opening" in captured.err

    def reportless(loaded: Any, repository: Path, contract: Path, out: Path, **overrides: Any) -> dict[str, Any]:
        (tmp_path / "seal").mkdir(exist_ok=True)
        (tmp_path / "seal" / "gold-opening-ab.json").write_bytes(b"{}")  # opened, and then the report write failed
        raise OSError(f"leaks {_CANARY}")

    monkeypatch.setattr(ev, "qualification", reportless)
    with pytest.raises(SystemExit) as stopped:
        ev.main([*args[:-1], str(tmp_path / "q2.json")])
    assert stopped.value.code == 2 and stopped.value.__cause__ is None
    assert _CANARY not in capsys.readouterr().err
