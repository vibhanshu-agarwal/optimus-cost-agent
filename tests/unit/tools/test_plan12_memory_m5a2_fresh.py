"""Plan 12.18 Task 10: the fresh corpus's capture and timing, and the settling of two authors' answers."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tools.plan12_memory import m5a2_evaluate as ev2
from tools.plan12_memory import m5a2_fresh as fresh
from tools.plan12_memory import m5a2_qualify as qualify
from tools.plan12_memory import m5a2_settle as settle
from tools.plan12_memory import m5a_probe as probe

FIXTURES = Path("tests/fixtures/plan12_memory_m5a2")
POMS = [FIXTURES / "fresh-graph-pom.xml", FIXTURES / "fresh-cloud-pom.xml"]
BOOT, CLOUD = "org.springframework.boot", "org.springframework.cloud"
STARTERS = ("web", "validation", "actuator", "data-redis")


def _central(managed: str = "") -> dict[str, bytes]:
    """A Central and an Initializr with just what the two workspaces need: a parent and a train that manage their starters."""

    def pom(gav: str, inner: str = "", packaging: str = "jar") -> tuple[str, bytes]:
        group, artifact, version = gav.split(":")
        body = (
            f"<groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version><packaging>{packaging}</packaging>"
        )
        path = f"{probe.CENTRAL}/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"
        return path, f"<project><modelVersion>4.0.0</modelVersion>{body}{inner}</project>".encode()

    def manage(*gavs: str) -> str:
        rows = "".join(
            "<dependency><groupId>{}</groupId><artifactId>{}</artifactId><version>{}</version></dependency>".format(*g.split(":"))
            for g in gavs
        )
        return f"<dependencyManagement><dependencies>{rows}</dependencies></dependencyManagement>"

    starters = [f"{BOOT}:spring-boot-starter-{name}:4.0.11" for name in STARTERS]
    config = f"{CLOUD}:spring-cloud-starter-config:5.0.1"
    served = dict(
        [
            pom(f"{BOOT}:spring-boot-starter-parent:4.0.11", manage(*starters) + managed, "pom"),
            *map(pom, [*starters, config, f"{BOOT}:spring-boot-starter-webmvc:4.0.11"]),
            pom(f"{CLOUD}:spring-cloud-dependencies:2025.1.6", manage(config), "pom"),
        ]
    )
    served |= {url + ".sha1": hashlib.sha1(body, usedforsecurity=False).hexdigest().encode() for url, body in served.items()}
    served["https://start.spring.io/"] = b"{}"
    served["https://start.spring.io/dependencies?bootVersion=4.0.11"] = b'{"boms": {"spring-cloud": {"version": "2025.1.6"}}}'
    served[f"{probe.CENTRAL}/org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml"] = b"<metadata/>"
    return served


def _capture(kit: Path, served: Mapping[str, bytes], statuses: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """``statuses``: what a URL answers instead, or a list of its answers one after another; a word there is a cut connection."""
    now = [0.0]

    def transport(_method: str, url: str, _headers: Any, _body: Any, _deadline: float, _limit: int) -> probe.Reply:
        status = (statuses or {}).get(url, 200 if url in served else 404)
        status = status.pop(0) if isinstance(status, list) else status
        if isinstance(status, str):
            raise probe.Stop(status)
        return probe.Reply(status, "text/xml", served.get(url, b""))

    return fresh.capture(POMS, kit, transport, "released", clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))


def test_the_capture_asks_for_each_file_once_and_its_index_loads(tmp_path: Path) -> None:
    served = _central()
    record = _capture(tmp_path / "kit", served)
    assert (
        record["stopped"] is None
        and record["complete"]
        and {root: walk["frontier"] for root, walk in record["walks"].items()}
        == {
            "com.example.fresh:ledger-service:1.0.0": [],
            "com.example.fresh:config-reader:1.0.0": [],
        }
    )
    index = json.loads((tmp_path / "kit" / "corpus-index.json").read_bytes())
    asked = [row["url"] for row in index["exchanges"]]
    assert sorted(asked) == sorted(served)  # the mapped train, the renamed starter; nothing twice
    custody: dict[str, str] = {}
    bodies = ev2._bodies(index, tmp_path / "kit", custody)
    roots = ev2._roots(index, bodies, tmp_path / "kit", custody)
    assert set(roots) == set(index["workspace_roots"])
    assert custody == {"corpus_bodies": "PASS", "workspace_roots": "PASS"}
    cloud = roots["com.example.fresh:config-reader:1.0.0"]
    assert cloud == POMS[1].read_bytes().replace(b"mapped-train", b"2025.1.6")  # an advice on another train would ask for its files
    with pytest.raises(probe.Refused, match="fresh"):
        _capture(tmp_path / "kit", served)


WEB = f"{probe.CENTRAL}/org/springframework/boot/spring-boot-starter-web/4.0.11/spring-boot-starter-web-4.0.11.pom"


@pytest.mark.parametrize(
    ("url", "status", "sends"),
    [
        ("https://start.spring.io/", 429, 1),
        (WEB, 429, None),
        (WEB, 503, None),
        (WEB, "transport_TimeoutError", None),
        (WEB, "deadline", None),
    ],
)
def test_a_refused_request_ends_the_capture_with_a_record_and_no_index(tmp_path: Path, url: str, status: Any, sends: int | None) -> None:
    record = _capture(tmp_path / "kit", _central(), {url: status})
    assert str(status) in record["stopped"] and record["exchanges"][-1]["url"] == url and not record["complete"]
    assert sends in (None, record["sends"])
    assert len(record["tried_again"]) == (2 if status in (503, "transport_TimeoutError") else 0)
    assert json.loads((tmp_path / "kit" / fresh.CAPTURED / "capture.json").read_bytes()) == record
    assert not (tmp_path / "kit" / "corpus-index.json").exists()


def test_a_cut_connection_is_tried_again_and_a_missing_file_is_no_whole_capture(tmp_path: Path) -> None:
    record = _capture(tmp_path / "kit", _central(), {WEB: ["transport_ConnectionResetError", 503, 200]})
    assert record["complete"] and record["tried_again"] == [f"transport_ConnectionResetError {WEB}", f"status_503 {WEB}"]
    for name, url in (("pom", WEB), ("sidecar", WEB + ".sha1")):
        record = _capture(tmp_path / name, _central(), {url: 404})
        assert record["stopped"] is None and not record["complete"]
        assert record["walks"]["com.example.fresh:ledger-service:1.0.0"]["frontier"]
        assert (tmp_path / name / "corpus-index.json").exists()  # kept: without that starter the workspace needs no other collection


def test_the_capture_refuses_other_projects_and_no_release(tmp_path: Path) -> None:
    other = tmp_path / "pom.xml"
    other.write_bytes(POMS[0].read_bytes().replace(b"4.0.11", b"4.0.10"))
    with pytest.raises(ev2.Refused, match="one Boot version"):
        fresh._workspaces([POMS[1], other])
    other.write_bytes(POMS[0].read_bytes().replace(b"spring-boot-starter-parent", b"some-parent"))
    with pytest.raises(ev2.Refused, match="its parent is not Boot's"):
        fresh._workspaces([other])
    other.write_bytes(POMS[1].read_bytes().replace(b"mapped-train", b"2025.1.5"))
    with pytest.raises(ev2.Refused, match="mapped train"):
        fresh._workspaces([POMS[0], other])
    with pytest.raises(ev2.Refused, match="no release"):
        fresh.capture(POMS, tmp_path / "kit", lambda *_a: probe.Reply(200, "", b""), "")
    assert not (tmp_path / "kit").exists()


# --- timing and settling, on the practice forms as if they were two authors' answers -----------------------------------------------

ROOT, DEP_A, DEP_B = (f"{BOOT}:{name}:1.0.0" for name in ("fixture-root", "dep-a", "dep-b"))
GRAPH: dict[str, Any] = {
    "coordinates": [ROOT, DEP_A, DEP_B],
    "edges": [[0, 1, "compile"], [0, 2, "runtime"], [2, 1, "compile"]],
    "runtime_scope_on_compile_edges": [[2, 1]],
    "frontier": [],
}


def _pom(gav: str, *deps: str) -> bytes:
    rows = "".join(
        "<dependency><groupId>{}</groupId><artifactId>{}</artifactId><version>{}</version></dependency>".format(*d.split(":")) for d in deps
    )
    group, artifact, version = gav.split(":")
    return (
        f"<project><modelVersion>4.0.0</modelVersion><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
        f"<version>{version}</version><dependencies>{rows}</dependencies></project>"
    ).encode()


def _loaded(tmp: Path) -> ev2.Verified:
    """A captured workspace of two components, the Maven run's report on it, and a graph and a path question about it."""
    poms = {ROOT: _pom(ROOT, DEP_A, DEP_B), DEP_A: _pom(DEP_A), DEP_B: _pom(DEP_B, DEP_A)}
    rows, bodies = [], {}
    for gav, body in poms.items():
        group, artifact, version = gav.split(":")
        url = f"{probe.CENTRAL}/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.pom"
        for at, data in ((url, body), (url + ".sha1", hashlib.sha1(body, usedforsecurity=False).hexdigest().encode())):
            digest = ev2.sha256(data)
            bodies[digest] = data
            rows.append(
                {
                    "method": "GET",
                    "url": at,
                    "status": 200,
                    "started_utc": "2026-12-11T10:00:00.000000Z",
                    "body_sha256": digest,
                    "body_path": "x",
                }
            )
    report = {
        "workspace": {"corpus_root": ROOT},
        "files": {"pom.xml": ev2.sha256(poms[ROOT])},
        "root": ROOT,
        "nodes": [[DEP_A, "compile"], [DEP_B, "runtime"]],
        "edges": [[ROOT, DEP_A], [ROOT, DEP_B]],
        "unprinted": [[DEP_B, DEP_A, "runtime"]],
        "requested": [],
    }
    ask = {"paths.multiple_path_target": DEP_A}
    questions = {
        "graph": {"mirrors": "4", "conventions_sha256": "x", "inputs": {"corpus_root": ROOT}},
        "path": {"mirrors": "5", "conventions_sha256": "x", "inputs": {"corpus_root": ROOT, "ask": ask}},
    }
    contract = {"evaluation_date_utc": "2026-12-11", "corpus_index_sha256": "hex:" + "a" * 64}
    return ev2.Verified(
        repository=tmp,
        kit=tmp,
        manifest={},
        manifest_sha256="",
        contract=contract,
        index={"exchanges": rows},
        witness={},
        support=b"",
        controls={},
        control_bytes={},
        bodies=bodies,
        custody={},
        roots={ROOT: poms[ROOT]},
        native={"run": report},
        questions=questions,
    )


PATH = {"paths": {"multiple_path_target": 1, "all_for_target": [[0, 1], [0, 2, 1]], "direct": [0, 1], "multi_hop": [0, 2, 1]}}


def _settle(monkeypatch: pytest.MonkeyPatch, loaded: ev2.Verified, a: Any, b: Any, rulings: Any = None) -> tuple[Any, Any]:
    """With the scorer's own reading of a form left out: here the sources decide, on fields the small answers hold."""
    monkeypatch.setattr(settle, "faults", lambda kind, answer: [])
    monkeypatch.setattr(settle, "_differs", lambda kind, one, other: {f for f in one.keys() | other.keys() if one.get(f) != other.get(f)})
    monkeypatch.setattr(qualify, "reached", lambda forms: {"4": True})
    return settle.settle(loaded, a, b, rulings or {})


def test_the_maven_run_and_the_pinned_bytes_decide_before_any_third_author(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _loaded(tmp_path)
    right = {"graph": GRAPH, "path": PATH}
    key, report = _settle(monkeypatch, loaded, right, right)
    assert report["questions"] == {"graph": "same", "path": "same"} and report["whole"] and key == right
    assert report["always_empty"] == ["4.frontier"]
    lost_edge = {**GRAPH, "edges": GRAPH["edges"][:2]}
    lost_path = {"paths": {**PATH["paths"], "all_for_target": [[0, 1]]}}
    made_up = [
        {**GRAPH, "note": "hex:" + "0" * 64},
        {**GRAPH, "note": "2026-12-11T10:00:01.000000Z"},
        {**GRAPH, "note": f"{BOOT}:dep-z:1.0.0"},
    ]
    for wrong in ({"graph": lost_edge, "path": lost_path}, {"graph": GRAPH, "path": lost_path}):
        for pair in ((right, wrong), (wrong, right)):
            assert _settle(monkeypatch, loaded, *pair)[0] == right
    for one in made_up:
        answer = {"graph": one, "path": PATH}
        assert _settle(monkeypatch, loaded, answer, right)[0] == right
        assert _settle(monkeypatch, loaded, answer, answer)[1]["questions"]["graph"] == "dropped: note"
    wrong = {"graph": lost_edge, "path": lost_path}
    _none, report = _settle(monkeypatch, loaded, wrong, wrong)  # agreed on, and against the Maven run all the same
    assert report["questions"]["graph"] == "dropped: coordinates, edges, runtime_scope_on_compile_edges" and not report["whole"]
    unsure = {**wrong, "path": {**lost_path, "coverage": "complete"}}
    assert _settle(monkeypatch, loaded, unsure, wrong)[1]["questions"] == {
        "graph": "dropped: coordinates, edges, runtime_scope_on_compile_edges",
        "path": "open: coverage",
    }


def test_what_no_source_decides_is_one_closed_choice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _loaded(tmp_path)
    a = {"graph": {**GRAPH, "coverage": "complete"}, "path": PATH}
    b = {"graph": {**GRAPH, "coverage": "incomplete"}, "path": PATH}
    choices, report = _settle(monkeypatch, loaded, a, b)
    assert report["questions"] == {"graph": "open: coverage", "path": "same"} and report["reached"] is None
    assert choices["graph"]["fields"] == {"coverage": {"A": "complete", "B": "incomplete"}} and set(choices) == {"graph"}
    for ruling, expected in (("A", a), ("B", b)):
        assert _settle(monkeypatch, loaded, a, b, {"graph": {"coverage": ruling}})[0] == expected
    for ruling in ("neither", "unclear"):
        assert _settle(monkeypatch, loaded, a, b, {"graph": {"coverage": ruling}})[1]["questions"]["graph"] == "dropped: coverage"


def test_the_scorers_own_reading_finds_no_fault_in_a_practice_answer_and_names_one_wrong_leaf(tmp_path: Path) -> None:
    """On three practice forms whose inputs are not needed to read them."""
    forms = json.loads((FIXTURES / "pilot-forms.json").read_bytes())["forms"]
    kinds = {name: forms[name]["mirrors"] for name in ("impact-shed", "why", "starters")}
    for name, kind in kinds.items():
        answer = {key: value for key, value in forms[name].items() if key not in qualify.QUESTION_KEYS}
        assert settle.faults(kind, answer) == [] and settle._differs(kind, answer, json.loads(json.dumps(answer))) == set()
    why = {key: value for key, value in forms["why"].items() if key not in qualify.QUESTION_KEYS}
    relabelled = {**why, "labels": [label.replace("estimate", "declared") for label in why["labels"]]}
    assert settle._differs("5", why, relabelled) == {"labels"} and settle.faults("5", relabelled) == ["labels"]
    shed = {key: value for key, value in forms["impact-shed"].items() if key not in qualify.QUESTION_KEYS}
    assert settle._differs("impact", shed, {**shed, "outcome": "no_change"}) == {"outcome"}
    assert settle.faults("impact", {"outcome": 3})


def test_an_answer_file_holds_every_question_and_no_part_of_one(tmp_path: Path) -> None:
    file = tmp_path / "a.json"
    for text, reason in (
        ("{", "strict JSON"),
        ('{"x": {}}', "exactly"),
        ('{"q": 1}', "answer alone"),
        ('{"q": {"inputs": {}}}', "answer alone"),
    ):
        file.write_text(text, encoding="utf-8")
        with pytest.raises(ev2.Refused, match=reason):
            settle.read_answers(file, {"q": {}})
    file.write_text('{"q": {"coverage": "complete"}}', encoding="utf-8")
    assert settle.read_answers(file, {"q": {}}) == {"q": {"coverage": "complete"}}


def test_the_timing_walks_the_graph_question_and_passes_only_warm_and_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.plan12_memory import m5a_capacity as capacity

    monkeypatch.setattr(qualify, "candidate", lambda repository: "hex:" + "e" * 64)
    loaded = _loaded(tmp_path)
    report = fresh.timing(loaded)
    assert (report["passed"], report["root"], report["nodes"], report["frontier"]) == (True, ROOT, 3, [])
    assert report["cold"]["model_sends"] and not report["warm"]["model_sends"]
    gap = dataclasses.replace(loaded, index={"exchanges": [row for row in loaded.index["exchanges"] if "dep-b" not in row["url"]]})
    assert fresh.timing(gap)["passed"] is False
    real = capacity._Replay.warm
    for changed in ({"seconds": 5.1}, {"model_sends": 1}, {"stops": ["deadline"]}):
        monkeypatch.setattr(capacity._Replay, "warm", lambda self, *args, more=changed: {**real(self, *args), **more})
        assert fresh.timing(loaded)["passed"] is False
