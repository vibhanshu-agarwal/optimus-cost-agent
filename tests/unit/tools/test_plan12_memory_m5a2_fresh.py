"""Plan 12.18 Task 10: the fresh corpus's capture and timing, and the settling of two authors' answers."""

from __future__ import annotations

import dataclasses
import functools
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
PAGE, MAPPING = "https://start.spring.io/", "https://start.spring.io/dependencies?bootVersion=4.0.11"
LISTING = f"{probe.CENTRAL}/org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml"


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
    config, validator = f"{CLOUD}:spring-cloud-starter-config:5.0.1", "org.hibernate.validator:hibernate-validator:9.1.0.Final"
    served = dict(
        [
            pom(f"{BOOT}:spring-boot-starter-parent:4.0.11", manage(*starters, validator) + managed, "pom"),
            pom(starters[0], "<description>Web (deprecated in favor of spring-boot-starter-webmvc)</description>"),
            *map(pom, [*starters[1:], config, validator, f"{BOOT}:spring-boot-starter-webmvc:4.0.11"]),
            pom(f"{CLOUD}:spring-cloud-dependencies:2025.1.6", manage(config), "pom"),
        ]
    )
    served |= {url + ".sha1": hashlib.sha1(body, usedforsecurity=False).hexdigest().encode() for url, body in served.items()}
    served[PAGE] = b'{"bootVersion": {"values": [{"id": "4.0.11"}]}}'
    train = {"groupId": CLOUD, "artifactId": "spring-cloud-dependencies", "version": "2025.1.6"}
    client = {"groupId": CLOUD, "artifactId": "spring-cloud-starter-config", "bom": "spring-cloud"}
    mapped = {"bootVersion": "4.0.11", "dependencies": {"cloud-config-client": client}, "boms": {"spring-cloud": train}}
    served[MAPPING] = json.dumps(mapped).encode()
    served[LISTING] = (
        f"<metadata><groupId>{CLOUD}</groupId><artifactId>spring-cloud-dependencies</artifactId>"
        "<versioning><versions><version>2025.1.6</version></versions></versioning></metadata>"
    ).encode()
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
MVC = WEB.replace("starter-web", "starter-webmvc")
LEDGER = "com.example.fresh:ledger-service:1.0.0"


def _index(kit: Path) -> dict[str, Any]:
    return {row["url"]: row["status"] for row in json.loads((kit / "corpus-index.json").read_bytes())["exchanges"]}


@pytest.mark.parametrize(
    ("url", "answer", "reason"),
    [
        (PAGE, 429, "status_429"),
        (PAGE, b"{}", "initializr_capabilities"),
        (MAPPING, b'{"bootVersion": "4.0.11", "dependencies": {}}', "spring-cloud"),
        (MAPPING, b'{"bootVersion": "4.0.10", "dependencies": {}}', "initializr_dependencies"),
        (MAPPING, _central()[MAPPING].replace(b"cloud-config-client", b"cloud-config-server"), "no stable train with the Config Client"),
        (MAPPING, _central()[MAPPING].replace(b"starter-config", b"config-client"), "no stable train with the Config Client"),
        (MAPPING, _central()[MAPPING].replace(b"cloud-dependencies", b"cloud-other"), "no stable train with the Config Client"),
        (MAPPING, _central()[MAPPING].replace(b"2025.1.6", b"2025.1.6-RC1"), "no stable train with the Config Client"),
        (LISTING, b"<metadata/>", "publication_identity"),
        (LISTING, _central()[LISTING].replace(b"2025.1.6", b"2025.1.5"), "does not list"),
    ],
)
def test_a_page_that_an_advice_could_not_use_ends_the_capture_before_any_crawl(tmp_path: Path, url: str, answer: Any, reason: str) -> None:
    served = _central() | ({url: answer} if isinstance(answer, bytes) else {})
    record = _capture(tmp_path / "kit", served, {url: answer} if isinstance(answer, int) else None)
    assert reason in record["stopped"] and record["sends"] <= 3 and record["exchanges"][-1]["url"] == url and not record["complete"]
    assert not (tmp_path / "kit" / "corpus-index.json").exists()


@pytest.mark.parametrize(("status", "tries"), [(429, 1), (503, 3), ("transport_TimeoutError", 3), ("deadline", 1)])
def test_a_refused_file_ends_the_crawl_and_keeps_what_was_read(tmp_path: Path, status: Any, tries: int) -> None:
    record = _capture(tmp_path / "kit", _central(), {WEB: status})
    assert str(status) in record["stopped"] and not record["complete"]
    assert [row["url"] for row in record["exchanges"][-tries:]] == [WEB] * tries and record["exchanges"][-tries - 1]["url"] != WEB
    assert json.loads((tmp_path / "kit" / fresh.CAPTURED / "capture.json").read_bytes()) == record
    assert PAGE in _index(tmp_path / "kit") and record["walks"][LEDGER]["frontier"]


def test_each_try_is_a_send_under_the_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kit = tmp_path / "kit"
    record = _capture(kit, _central(), {WEB: ["transport_ConnectionResetError", 503, 200]})
    assert record["complete"] and record["sends"] == len(record["exchanges"]) == len(_central()) + 2
    assert _index(kit)[WEB] == 200 and len(_index(kit)) == len(_central())  # the failed tries are in the record, not in the corpus
    before = next(row["n"] for row in record["exchanges"] if row["url"] == WEB)
    monkeypatch.setattr(fresh, "MAX_SENDS", before + 1)  # the cap falls between the second try and the third
    record = _capture(tmp_path / "capped", _central(), {WEB: [503, 503, 200]})
    assert record["sends"] == before + 1 and record["stopped"] == "send_cap" and WEB in _index(tmp_path / "capped")
    monkeypatch.undo()
    monkeypatch.setattr(fresh, "MAX_SECONDS", 0.25 * before + 5.0)  # and the deadline within the second pause
    record = _capture(tmp_path / "late", _central(), {WEB: [503, 503, 200]})
    assert record["stopped"] == "deadline" and [row["url"] for row in record["exchanges"]].count(WEB) == 2


def test_a_missing_file_is_no_whole_capture_and_costs_nothing_else(tmp_path: Path) -> None:
    for name, url in (("pom", WEB), ("sidecar", WEB + ".sha1")):
        record = _capture(tmp_path / name, _central(), {url: 404})
        assert record["stopped"] is None and not record["complete"] and record["walks"][LEDGER]["frontier"]
        assert len(_index(tmp_path / name)) > 10  # without that starter the workspace needs no other collection


def _described(served: dict[str, bytes], url: str, old: bytes, new: bytes) -> dict[str, bytes]:
    assert old in served[url]
    body = served[url].replace(old, new)
    return served | {url: body, url + ".sha1": hashlib.sha1(body, usedforsecurity=False).hexdigest().encode()}


def test_the_replacement_that_a_declared_starters_own_note_names_is_read(tmp_path: Path) -> None:
    [note] = _capture(tmp_path / "kit", _central())["notes"]
    assert (
        f"deprecated in favor of {BOOT}:spring-boot-starter-webmvc" in note or "deprecated in favor of spring-boot-starter-webmvc" in note
    )
    record = _capture(tmp_path / "gone", _central(), {MVC: 404})
    assert record["missing_proofs"] == [f"{BOOT}:spring-boot-starter-webmvc:4.0.11"] and "unknown" in record["notes"][0]
    assert not record["complete"] and record["stopped"] is None and WEB in _index(tmp_path / "gone")
    assert not any(walk["frontier"] for walk in record["walks"].values())
    other = _described(_central(), WEB, b"starter-webmvc)", b"starter-actuator)")  # another name, and nothing asked for beside it
    record = _capture(tmp_path / "other", other)
    assert record["complete"] and MVC not in _index(tmp_path / "other")
    doubtful = _described(_central(), MVC, b"</project>", b"<description>itself deprecated</description></project>")
    record = _capture(tmp_path / "doubtful", doubtful)  # read whole, and it proves nothing: the record says so
    assert record["complete"] and "unknown: the replacement's own description" in record["notes"][0]
    # a note on a starter that no workspace declares is nobody's question
    inner = _described(_central(), WEB, b"</project>", _DEEP)
    deep = WEB.replace("starter-web", "starter-deep")
    inner |= {
        deep: _pom(f"{BOOT}:spring-boot-starter-deep:4.0.11").replace(
            b"</project>", b"<description>Deep (deprecated in favor of spring-boot-starter-gone)</description></project>"
        )
    }
    inner |= {deep + ".sha1": hashlib.sha1(inner[deep], usedforsecurity=False).hexdigest().encode()}
    record = _capture(tmp_path / "deep", inner)
    assert record["complete"] and deep in _index(tmp_path / "deep") and len(record["notes"]) == 1


_DEEP = (
    f"<dependencies><dependency><groupId>{BOOT}</groupId><artifactId>spring-boot-starter-deep</artifactId><version>4.0.11</version>"
    "</dependency></dependencies></project>"
).encode()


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
        "files": {"pom.xml": ev2.sha256(poms[ROOT]).removeprefix("hex:")},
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


PATH = {
    "coordinates_ref": "cases.graph.coordinates",
    "paths": {"multiple_path_target": 1, "all_for_target": [[0, 1], [0, 2, 1]], "direct": [0, 1], "multi_hop": [0, 2, 1]},
}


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
    lost_path = {**PATH, "paths": {**PATH["paths"], "all_for_target": [[0, 1]]}}
    made_up = [
        {**GRAPH, "note": "hex:" + "0" * 64},
        {**GRAPH, "note": "2026-12-11T10:00:01.000000Z"},
        {**GRAPH, "note": f"{BOOT}:dep-z:1.0.0"},
    ]
    for wrong in ({"graph": lost_edge, "path": lost_path}, {"graph": GRAPH, "path": lost_path}):
        for pair in ((right, wrong), (wrong, right)):
            assert _settle(monkeypatch, loaded, *pair)[0] == right
    elsewhere = {"graph": GRAPH, "path": {**PATH, "coordinates_ref": "cases.other.coordinates"}}
    assert _settle(monkeypatch, loaded, elsewhere, right)[0] == right
    assert _settle(monkeypatch, loaded, elsewhere, elsewhere)[1]["questions"]["path"] == "dropped: coordinates_ref"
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


def _said(value: Any, path: tuple[Any, ...] = ()) -> dict[tuple[Any, ...], str]:
    """Each digest and time in an answer, by where it stands."""
    if isinstance(value, dict | list):
        items = value.items() if isinstance(value, dict) else enumerate(value)
        return {where: said for key, child in items for where, said in _said(child, (*path, key)).items()}
    return {path: value} if isinstance(value, str) and (settle._DIGEST.fullmatch(value) or settle._TIME.fullmatch(value)) else {}


def test_a_digest_or_a_time_is_the_one_of_the_source_that_its_field_names(tmp_path: Path) -> None:
    """The four kinds whose answers quote one: each quote exchanged for that of another pinned source is refuted, agreed on or not."""
    sha = lambda text: ev2.sha256(text.encode())  # noqa: E731
    url = lambda gav: probe.CENTRAL + "/{0}/{1}/{2}/{1}-{2}.pom".format(gav.split(":")[0].replace(".", "/"), *gav.split(":")[1:])  # noqa: E731
    starter, config = f"{CLOUD}:spring-cloud-starter-config", f"{CLOUD}:spring-cloud-config-dependencies:5.0.1"
    poms = {
        "boot_parent": f"{BOOT}:spring-boot-starter-parent:4.0.11",
        "cloud_bom": f"{CLOUD}:spring-cloud-dependencies:2025.1.6",
        "config_bom": config,
        "config_starter": f"{starter}:5.0.1",
    }
    sources = {name: url(gav) for name, gav in poms.items()} | {f"{name}_sidecar": url(gav) + ".sha1" for name, gav in poms.items()}
    sources |= {"cloud_train_metadata": LISTING, "initializr_capabilities": PAGE, "initializr_dependencies": MAPPING}
    web, tomcat = f"{BOOT}:spring-boot-starter-web:4.0.11", f"{BOOT}:spring-boot-starter-tomcat:4.0.11"
    rows = [
        {"url": at, "body_sha256": sha(at), "started_utc": "2026-12-11T10:00:00.000000Z", "status": 200, "method": "GET"}
        for at in [*sources.values(), url(web), url(tomcat)]
    ]
    descriptor = POMS[1].read_text(encoding="utf-8")

    def reply(at: str, request: Any, second: int, body: str = "") -> dict[str, Any]:
        return {"url": at, "request": request, "reply_body": body or at, "observed_utc": f"2026-12-11T10:00:0{second}.000000Z"}

    ask = [{"package": {"ecosystem": "Maven", "name": f"x:{name}"}, "version": "1"} for name in "ab"]
    osv = "https://api.osv.dev/v1/query"
    slots = '{"results": [{"vulns": [{"id": "B"}, {"id": "A"}]}, {"vulns": []}]}'
    transport = [reply(url("x:a:1"), None, 1), reply(url("x:b:1"), None, 1), reply(osv + "batch", {"queries": ask}, 2, slots)]
    transport += [reply(osv, ask[0], 3, '{"vulns": [{"id": "B"}, {"id": "A"}]}'), reply(osv, ask[1], 4, "{}")]
    told = [{"response_sha256": sha(row["reply_body"]), "request_started_utc": row["observed_utc"]} for row in transport]
    controls = {
        "replies": {"kind": "transport", "payload": transport},
        "reader": {"kind": "reader", "payload": {"files": {"pom.xml": "the workspace"}}},
    }
    loaded = dataclasses.replace(
        _loaded(tmp_path), index={"exchanges": rows}, roots={ROOT: descriptor.encode()}, controls=controls, control_bytes={}
    )
    corpus, synthetic = {"corpus_root": ROOT}, {"controls": ["reader", "replies"]}
    answers: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
        "1": (
            corpus,
            {
                "boot": "4.0.11",
                "cloud_bom": poms["cloud_bom"],
                "config_bom": config,
                "config_starter": starter,
                "evidence_sha256": {name: sha(at) for name, at in sources.items()} | {"cloud_descriptor": sha(descriptor)},
            },
        ),
        "3": (corpus, {"release_notes": [{"starter": one, "note_sha256": sha(url(one))} for one in (web, tomcat)]}),
        "6": (
            synthetic,
            {
                "unmanaged": {
                    "request_basis": {
                        "root": sha("the workspace"),
                        "x:a:1": told[0]["response_sha256"],
                        "x:b:1": told[1]["response_sha256"],
                    }
                }
            },
        ),
        "7": (
            synthetic,
            {
                "live_observations": {
                    "positive_coordinate": "x:a:1",
                    "empty_coordinate": "x:b:1",
                    "batch": {**told[2], "empty_slot": {"vulns": []}},
                    "positive_singleton": told[3],
                    "positive_ids_in_response_order": ["B", "A"],
                    "empty_singleton": {**told[4], "body": {}},
                }
            },
        ),
    }
    quotes = 0
    for kind, (inputs, answer) in answers.items():
        question, said = {"mirrors": kind, "inputs": inputs}, _said(answer)
        assert all(one in gives for _field, one, gives in settle._cited(loaded, question, answer)), kind
        for path, other in ((p, o) for p, value in said.items() for o in {*said.values()} - {value} if o[:4] == value[:4]):
            wrong = json.loads(json.dumps(answer))
            holder = wrong
            for step in path[:-1]:
                holder = holder[step]
            holder[path[-1]] = other
            named = [field for field, one, gives in settle._cited(loaded, question, wrong) if one not in gives]
            assert named == [path[0]], (kind, path)
            pinned = {ev2.sha256(b""), *said.values()}, " ".join(said.values()) + descriptor + " x:a:1 x:b:1"
            graph = {"mirrors": "4", "inputs": inputs}
            asked = dataclasses.replace(loaded, questions={"q": question, "graph": graph})
            refuted = settle.refuted(asked, "q", {"q": wrong, "graph": GRAPH}, pinned)
            assert path[0] in refuted, (kind, path)
        quotes += len(said)
    assert quotes == 12 + 2 + 3 + 6
    seen = answers["7"][1]["live_observations"]
    for change in (  # an empty result as the other reply writes it, or ids in another order
        {"batch": {**seen["batch"], "empty_slot": {}}},
        {"empty_singleton": {**seen["empty_singleton"], "body": {"vulns": []}}},
        {"positive_ids_in_response_order": ["A", "B"]},
    ):
        cited = settle._cited(loaded, {"mirrors": "7", "inputs": synthetic}, {"live_observations": {**seen, **change}})
        assert [field for field, one, gives in cited if one not in gives] == ["live_observations"], change
    more = reply(osv + "batch", {"queries": ask, "page": 2}, 5, "[]")  # a digest of one reply and the time of another are of none
    paged = dataclasses.replace(loaded, controls={**controls, "replies": {"kind": "transport", "payload": [*transport, more]}})
    twin = reply(osv + "batch", {"queries": [ask[0]]}, 5, slots)  # the same body to another request, at another time
    twins = dataclasses.replace(loaded, controls={**controls, "replies": {"kind": "transport", "payload": [*transport, twin]}})
    cited = settle._cited(twins, {"mirrors": "7", "inputs": synthetic}, {"live_observations": seen})
    assert all(one in gives for _field, one, gives in cited)
    for second, right in ((told[2]["request_started_utc"], True), (more["observed_utc"], False)):
        mixed = {"live_observations": {**seen, "batch": {**seen["batch"], "request_started_utc": second}}}
        cited = settle._cited(paged, {"mirrors": "7", "inputs": synthetic}, mixed)
        assert all(one in gives for _field, one, gives in cited) is right
    two = [*rows, {**rows[0], "url": sources["config_starter"].replace("5.0.1", "5.0.2"), "body_sha256": sha("x")}]
    unsure = dataclasses.replace(loaded, index={"exchanges": two})
    inputs, answer = answers["1"]
    wrong = [one for _field, one, gives in settle._cited(unsure, {"mirrors": "1", "inputs": inputs}, answer) if one not in gives]
    assert wrong == [answer["evidence_sha256"]["config_starter"]]  # which of two captured versions is managed, no source says


def test_an_answer_does_not_choose_what_its_question_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every word that a question says instead of its answer, on the practice answers: another one there is refuted."""
    monkeypatch.setattr(settle, "_cited", lambda loaded, question, answer: ())
    forms = json.loads((FIXTURES / "pilot-forms.json").read_bytes())["forms"]
    seen = set()
    for form in forms.values():
        kind = form["mirrors"]
        if kind not in ev2.ASKED or kind in ("5", "8"):
            continue
        answer = {key: value for key, value in form.items() if key not in qualify.QUESTION_KEYS}
        ask = {path: functools.reduce(lambda value, part: value[part], path.split("."), form) for path in ev2.ASKED[kind]}
        for path in (None, *ask):
            other = {"group": "x"} if path == "target" else "x:other:1"
            inputs = {**form["inputs"], "ask": {**ask, path: other} if path else ask}
            questions = {"q": {"mirrors": kind, "inputs": inputs}, "graph": {"mirrors": "4", "inputs": form["inputs"]}}
            world = dataclasses.replace(_loaded(tmp_path), questions=questions)
            found = settle.refuted(world, "q", {"q": answer, "graph": GRAPH}, ({*_said(answer).values()}, json.dumps(answer)))
            # what the small graph here says of a conflict's paths is another test's
            assert (path is None and (not found or kind == "6")) or (path is not None and path.split(".")[0] in found), (kind, path, found)
            seen.add((kind, path))
    assert len(seen) == sum(1 + len(ev2.ASKED[kind]) for kind in ("6", "7", "gradle-inventory", "uv-inventory"))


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
        ('{"q": {}}', "open points"),
        ('{"answers": {"q": {}}}', "open points"),
        ('{"answers": null, "open_points": []}', "exactly"),
        ('{"answers": {"x": {}}, "open_points": []}', "exactly"),
        ('{"answers": {"q": {}}, "open_points": null}', "open points"),
        ('{"answers": {"q": {}}, "open_points": ["q"]}', "open points"),
        ('{"answers": {"q": {}}, "open_points": [{"question": "x"}]}', "open points"),
        ('{"answers": {"q": 1}, "open_points": []}', "answer alone"),
        ('{"answers": {"q": {"inputs": {}}}, "open_points": []}', "answer alone"),
    ):
        file.write_text(text, encoding="utf-8")
        with pytest.raises(ev2.Refused, match=reason):
            settle.read_answers(file, {"q": {}})
    file.write_text('{"answers": {"q": {"coverage": "complete"}}, "open_points": [{"question": "q"}]}', encoding="utf-8")
    assert settle.read_answers(file, {"q": {}}) == ({"q": {"coverage": "complete"}}, ["q"])


def test_what_an_author_left_open_holds_the_settling_until_it_is_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both authors can read a rule alike and both say that it is unclear: their agreement alone settles nothing."""
    loaded = _loaded(tmp_path)
    monkeypatch.setattr(ev2, "load", lambda *_args: loaded)
    monkeypatch.setattr(qualify, "check_questions", lambda _loaded: None)
    _settle(monkeypatch, loaded, {"graph": GRAPH, "path": PATH}, {"graph": GRAPH, "path": PATH})  # leaves its stand-ins for the scorer
    args = ["--manifest", "m", "--contract", "c", "--kit", "k"]
    for name, points in (("a", []), ("b", [{"question": "graph", "problem": "a value"}])):
        (tmp_path / name).write_text(json.dumps({"answers": {"graph": GRAPH, "path": PATH}, "open_points": points}), encoding="utf-8")
        args += [f"--{name}", str(tmp_path / name)]
    args += ["--choices", str(tmp_path / "choices"), "--key", str(tmp_path / "key")]
    with pytest.raises(ev2.Refused, match=r"not reviewed.*graph"):
        settle.main(args)
    assert not (tmp_path / "key").exists()
    assert settle.main([*args, "--reviewed", "the third author, 24 December"]) == 0
    told = capsys.readouterr().out
    report = json.loads(told)
    assert (report["open_points"], report["reviewed"]) == ({"a": [], "b": ["graph"]}, "the third author, 24 December")
    assert (tmp_path / "key").exists() and "a value" not in told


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
