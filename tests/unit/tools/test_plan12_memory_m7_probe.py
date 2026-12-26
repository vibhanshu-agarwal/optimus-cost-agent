"""Plan 12.22 Task 2: the graph probe's facts, bounds and scorer on small trees with known answers."""

from __future__ import annotations

import itertools
import json
import os
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from tools.plan12_memory import m7_probe
from tools.plan12_memory.m7_probe import Edge

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "plan12_memory_m7"


def _tree(root: Path, files: Mapping[str, str]) -> Path:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8", newline="\n")
    return root


def _links(root: Path, kind: str = "import") -> list[tuple[str, str, int]]:
    return [(edge.source, edge.target, edge.line) for edge in m7_probe.collect(root).edges if edge.kind == kind]


def _clock(*readings: float) -> Callable[[], float]:
    """Gives each reading once, then keeps giving the last."""
    values = itertools.chain(readings, itertools.repeat(readings[-1]))
    return lambda: next(values)


# --- Python imports ---------------------------------------------------------------------------------------------------


def test_a_from_import_names_the_package_and_its_unshadowed_submodule(tmp_path: Path) -> None:
    files = {"lib/p/__init__.py": "x = 1\n", "lib/p/a.py": "y = 1\n", "lib/p/b.py": "\nfrom p import a\n"}
    assert _links(_tree(tmp_path, files)) == [("lib/p/b.py", "lib/p/__init__.py", 2), ("lib/p/b.py", "lib/p/a.py", 2)]


@pytest.mark.parametrize(
    "binding", ["a = 1", "def a(): ...", "from os import path as a", "import a.z", "for a in (): pass", "from os import *"]
)
def test_a_name_the_package_may_bind_itself_is_not_called_its_submodule(tmp_path: Path, binding: str) -> None:
    files = {"p/__init__.py": f"{binding}\n", "p/a.py": "y = 1\n", "p/b.py": "from p import a\n"}
    assert _links(_tree(tmp_path, files)) == [("p/b.py", "p/__init__.py", 1)]


def test_relative_imports_stay_inside_the_importers_own_package(tmp_path: Path) -> None:
    files = {
        "one/p/__init__.py": "", "one/p/a.py": "from .b import x\nfrom ..outside import y\n", "one/p/b.py": "x = 1\n",
        "one/outside.py": "y = 1\n", "two/p/__init__.py": "", "two/p/b.py": "x = 2\n",
    }  # fmt: skip
    assert _links(_tree(tmp_path, files)) == [("one/p/a.py", "one/p/b.py", 1)]


def test_an_absolute_name_with_two_owners_or_a_bare_module_elsewhere_has_no_link(tmp_path: Path) -> None:
    files = {
        "one/p/__init__.py": "", "one/p/b.py": "x = 1\n", "two/p/__init__.py": "", "two/p/c.py": "x = 2\n",
        "q/__init__.py": "", "q/a.py": "import p.b\nimport json\nimport helper\n", "misc/json.py": "x = 3\n",
        "run/helper.py": "x = 4\n", "run/main.py": "import helper\nimport q.a as alias\n",
    }  # fmt: skip
    assert _links(_tree(tmp_path, files)) == [("run/main.py", "q/a.py", 2), ("run/main.py", "run/helper.py", 1)]


def test_a_name_that_is_both_a_module_and_a_package_has_no_link(tmp_path: Path) -> None:
    files = {"p/__init__.py": "", "p/a.py": "x = 1\n", "p/a/__init__.py": "x = 2\n", "p/b.py": "import p.a\n"}
    assert _links(_tree(tmp_path, files)) == []


# --- Java imports -----------------------------------------------------------------------------------------------------


def test_java_imports_lead_to_the_declaring_file(tmp_path: Path) -> None:
    files = {
        "x/Outer.java": "package a.b;\nclass Outer { static class Inner {} }\nclass Second {}\n",
        "y/User.java": (
            "/* import a.b.Second; */\npackage c;\nimport a.b.Outer.Inner;\nimport static a.b.Second.run;\nimport a.b.*;\nclass User {}\n"
        ),
        "z/Misnamed.java": "package d;\nimport a.b.Misnamed;\nclass Other {}\n",
    }
    assert _links(_tree(tmp_path, files)) == [("y/User.java", "x/Outer.java", 3)]


def test_two_declaring_files_or_an_unreadable_candidate_leave_a_java_import_unlinked(tmp_path: Path) -> None:
    user = "package c;\nimport a.T;\nclass User {}\n"
    declared = "package a;\nclass T {}\n"
    assert _links(_tree(tmp_path / "one", {"T.java": declared, "User.java": user})) == [("User.java", "T.java", 2)]
    assert _links(_tree(tmp_path / "two", {"T.java": declared, "copy/T.java": declared, "User.java": user})) == []
    broken = _tree(tmp_path / "broken", {"T.java": declared, "draft/T.java": "class T {{{\n", "User.java": user})
    assert _links(broken) == []
    assert m7_probe.collect(broken).gaps == ("draft/T.java",)


# --- documents and membership -----------------------------------------------------------------------------------------


def test_only_a_whole_literal_path_is_a_document_link(tmp_path: Path) -> None:
    text = "s/a.py.bak old/s/a.py C:/s/a.py ../s/a.py s/a.pyc\\s/a.py\n(s/a.py), s/a.py.\nd/n.md\n"
    root = _tree(tmp_path, {"s/a.py": "x = 1\n", "d/n.md": text})
    assert _links(root, "doc-path") == [("d/n.md", "s/a.py", 2)]


def test_membership_says_where_the_module_is_declared(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"p/__init__.py": "", "p/a.py": "x = 1\n", "s.py": "x = 1\n", "T.java": "\npackage a.b;\nclass T {}\n"})
    members = [(e.source, e.target, e.path, e.line) for e in m7_probe.collect(root).edges if e.kind == "member"]
    assert members == [("module:a.b", "T.java", "T.java", 2), ("module:p", "p/a.py", "p/__init__.py", 1)]


def test_every_edge_carries_its_snapshot_and_both_hashes_and_no_source(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"p/__init__.py": "", "p/a.py": "SENTINEL_BODY = 1\n", "p/b.py": "import p.a\n"})
    snapshot = m7_probe.collect(root)
    edge = next(edge for edge in snapshot.edges if edge.kind == "import")
    assert edge.snapshot == snapshot.id != ""
    assert (edge.source_sha256, edge.target_sha256) == (snapshot.files["p/b.py"], snapshot.files["p/a.py"])
    assert all(len(edge.source_sha256) == len(edge.target_sha256) == 64 for edge in snapshot.edges)
    assert "SENTINEL" not in repr(snapshot)


# --- facts are withheld once the tree they came from is gone ------------------------------------------------------------


_BASE = {"p/__init__.py": "", "p/a.py": "x = 1\n", "p/b.py": "import p.a\n"}


def test_unchanged_facts_are_given_and_a_new_importer_withholds_them(tmp_path: Path) -> None:
    root = _tree(tmp_path, _BASE)
    snapshot = m7_probe.collect(root)
    assert m7_probe.verified(root, snapshot) == m7_probe.Facts(snapshot.edges, None)
    _tree(root, {"p/c.py": "import p.a\n"})  # the target's own bytes are the same
    assert m7_probe.collect(root).files["p/a.py"] == snapshot.files["p/a.py"]
    assert m7_probe.verified(root, snapshot) == m7_probe.Facts((), "changed")


def test_a_same_size_edit_with_the_old_time_withholds_facts(tmp_path: Path) -> None:
    root = _tree(tmp_path, _BASE)
    snapshot = m7_probe.collect(root)
    before = (root / "p/a.py").stat()
    _tree(root, {"p/a.py": "x = 2\n"})
    os.utime(root / "p/a.py", ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (root / "p/a.py").stat().st_size == before.st_size
    assert m7_probe.verified(root, snapshot).reason == "changed"


def test_an_ignore_change_withholds_facts_and_refused_files_are_never_named(tmp_path: Path) -> None:
    root = _tree(tmp_path, {**_BASE, "n.md": "see p/a.py and p/.env\n", "p/.env": "A=1\n"})
    snapshot = m7_probe.collect(root)
    _tree(root, {".gitignore": "p/a.py\n"})
    assert m7_probe.verified(root, snapshot).edges == ()
    after = m7_probe.collect(root)
    assert "p/a.py" not in repr(after) and ".env" not in repr(after)


def test_a_malformed_file_is_a_gap_and_the_other_facts_stay(tmp_path: Path) -> None:
    root = _tree(tmp_path, {**_BASE, "p/bad.py": "import p.a\ndef (:\n", "p/uses.py": "import p.bad\n"})
    facts = m7_probe.verified(root, m7_probe.collect(root))
    assert facts.reason == "malformed file"
    assert [(e.source, e.target) for e in facts.edges if e.kind == "import"] == [("p/b.py", "p/a.py")]


# --- bounds -----------------------------------------------------------------------------------------------------------


def test_the_file_and_byte_limits_hold_exactly(tmp_path: Path) -> None:
    root = _tree(tmp_path / "files", {f"f{n}.py": "x = 1\n" for n in range(m7_probe.MAX_FILES)})
    assert m7_probe.collect(root).exhausted is None
    _tree(root, {"one_more.py": "x = 1\n"})
    assert m7_probe.collect(root).exhausted == "files"
    root = _tree(tmp_path / "bytes", {"a.md": "a" * (m7_probe.MAX_BYTES - 1), "b.md": "b"})
    assert m7_probe.collect(root).exhausted is None
    _tree(root, {"c.md": "c"})
    assert m7_probe.collect(root).exhausted == "bytes"


def test_a_snapshot_out_of_time_or_room_has_no_facts(tmp_path: Path) -> None:
    root = _tree(tmp_path, _BASE)
    whole = m7_probe.collect(root)
    late = m7_probe.collect(root, m7_probe.deadline(1.0, _clock(0.0, 1.0, 1.01)))
    assert (late.exhausted, late.edges) == ("time", ())
    assert m7_probe.verified(root, late) == m7_probe.Facts((), "time")
    assert m7_probe.verified(root, whole, m7_probe.deadline(1.0, _clock(0.0, 1.01))) == m7_probe.Facts((), "time")
    assert m7_probe.collect(root, m7_probe.deadline(1.0, _clock(0.0, 1.0))).exhausted is None  # exactly on time is in time


def _edge(source: str, target: str, kind: str = "import") -> Edge:
    return Edge(kind, source, target, source, 1, "0" * 64, "0" * 64, "s")


def test_each_limit_driven_to_its_end_says_so() -> None:
    assert m7_probe.forced_limits() == m7_probe.FORCED


def test_a_walk_goes_two_hops_both_ways_and_survives_a_cycle() -> None:
    chain = [_edge("a", "b"), _edge("b", "a"), _edge("c", "b"), _edge("d", "c")]
    walked = m7_probe.follow(chain, ["a"])
    assert (walked.reached, walked.stopped) == ((("b", 1), ("c", 2)), None)


def test_a_walk_takes_edges_in_one_fixed_order() -> None:
    edges = [_edge("m", "s", "member"), _edge("doc", "s", "doc-path"), _edge("z", "s"), _edge("s", "y"), _edge("s", "x")]
    expected = (("x", 1), ("y", 1), ("z", 1), ("doc", 1), ("m", 1))
    assert {m7_probe.follow(order, ["s"]).reached for order in itertools.permutations(edges)} == {expected}


def test_a_walk_stops_at_its_node_edge_and_time_limits() -> None:
    star = [_edge(f"i{n:02}", "s") for n in range(40)]
    full = m7_probe.follow(star, ["s"])
    assert (len(full.reached), full.stopped) == (m7_probe.MAX_NODES - 1, "nodes")
    assert m7_probe.follow(star[: m7_probe.MAX_NODES - 1], ["s"]).stopped is None
    names = [f"n{n:02}" for n in range(12)]
    dense = [_edge(a, b) for a in names for b in names if a != b]
    crowded = m7_probe.follow(dense, ["n00"])
    assert (crowded.inspected, crowded.stopped) == (m7_probe.MAX_EDGES, "edges")
    slow = m7_probe.follow(star, ["s"], _clock(0.0, 0.05, 0.05, 0.051))
    assert (slow.reached, slow.stopped) == ((("i00", 1), ("i01", 1)), "time")


# --- the scorer and the report -----------------------------------------------------------------------------------------


def _fixture(**changes: Any) -> dict[str, Any]:
    """A link-only answer: `rate` is in no channel, and `total` imports its file."""
    fixture: dict[str, Any] = {
        "language": "python",
        "files": {
            "p/__init__.py": [],
            "p/a.py": ["from p.b import rate", "", "def total() -> int:", "    return rate()"],
            "p/b.py": ["def rate() -> int:", "    return 1  # SENTINEL_BODY_TEXT_IN_A_COMMENT"],
        },
        "edges": [
            ["import", "p/a.py", "p/b.py", "p/a.py", 1],
            ["member", "module:p", "p/a.py", "p/__init__.py", 1],
            ["member", "module:p", "p/b.py", "p/__init__.py", 1],
        ],
        "walks": [{"seed": "p/a.py", "reached": [["p/b.py", 1], ["module:p", 1]], "inspected": 6}],
        "cases": [
            {
                "id": "rate", "task": "wrong rate in the total", "budget": 1000, "over_budget": False,
                "lexical": [["p/a.py", "total"]], "dense": [["p/a.py", "total"]],
                "required": [["p/a.py", "total"], ["p/b.py", "rate"]], "linked": [["p/b.py", "rate"]],
            }
        ],
        "controls": [
            {
                "name": "new importer", "target": "p/b.py", "write": {"p/c.py": ["import p.b"]}, "stale": True, "removed": [],
                "added": [["import", "p/c.py", "p/b.py", "p/c.py", 1], ["member", "module:p", "p/c.py", "p/__init__.py", 1]],
            },
            {"name": "folder alias", "link": {"q": "p"}, "stale": False, "removed": [], "added": []},
        ],
    }  # fmt: skip
    return {**fixture, **changes}


def test_a_right_fixture_passes_and_reports_no_source() -> None:
    result = m7_probe.probe(_fixture(), repeats=2)
    assert result["failures"] == []
    assert result["cases"][0]["g0"]["shown"] == [["p/a.py", "total"]]
    assert result["cases"][0]["g1"]["linked"] == [["p/b.py", "rate"]]
    assert result["cases"][0]["sweep"]["required_lost_at"] == []
    assert 1000 in result["cases"][0]["sweep"]["linked_at"]
    assert "SENTINEL" not in json.dumps(result)


def _case(**changes: Any) -> list[dict[str, Any]]:
    return [{**_fixture()["cases"][0], **changes}]


@pytest.mark.parametrize(
    "changes, said",
    [
        ({"edges": _fixture()["edges"][1:]}, "edges"),
        ({"edges": [*_fixture()["edges"], ["import", "p/b.py", "p/a.py", "p/b.py", 1]]}, "edges"),
        ({"walks": [{"seed": "p/a.py", "reached": [["module:p", 1], ["p/b.py", 1]], "inspected": 6}]}, "walk p/a.py"),
        ({"walks": [{"seed": "p/a.py", "reached": [["p/b.py", 1], ["module:p", 1]], "inspected": 5}]}, "walk p/a.py"),
        ({"controls": [{**_fixture()["controls"][0], "stale": False}]}, "new importer: facts gathered before the change"),
        ({"controls": [{**_fixture()["controls"][0], "added": []}]}, "new importer: edges after the change"),
        ({"controls": [{**_fixture()["controls"][1], "gaps": ["p/a.py"]}]}, "folder alias: gaps"),
        ({"controls": [{**_fixture()["controls"][0], "target": "p/a.py"}]}, "new importer: no new importer of p/a.py"),
        ({"cases": _case(linked=[["p/a.py", "total"]])}, "rate: linked evidence"),
        ({"cases": _case(linked=[])}, "no linked evidence was found in any case"),
        ({"cases": _case(over_budget=True)}, "rate: nothing was over the budget"),
        ({"cases": _case(budget=60)}, "rate: G0 did not show"),
    ],
)  # fmt: skip
def test_a_wrong_expectation_fails_by_name(changes: dict[str, Any], said: str) -> None:
    failures = m7_probe.probe(_fixture(**changes), repeats=1)["failures"]
    assert any(said in failure for failure in failures), failures


def test_evidence_g0_showed_and_g1_lost_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    importer = ["from p.b import rate", "", "def first() -> int:", "    return 1", "", "def second() -> int:", "    return 2", ""]
    files = {**_fixture()["files"], "p/a.py": [*importer, "def total() -> int:", "    return rate() + first() + second()"]}
    rows = [["p/a.py", name] for name in ("first", "second", "total")]
    fixture = _fixture(files=files, cases=_case(lexical=rows, dense=rows[:2], required=rows, linked=[], budget=250))
    assert not any("G1' lost" in failure for failure in m7_probe.probe(fixture, repeats=1)["failures"])
    monkeypatch.setattr(m7_probe, "GRAPH_WEIGHT", 100.0)  # a link that outranks everything takes the room
    failures = m7_probe.probe(fixture, repeats=1)["failures"]
    assert "rate: G1' lost [['p/a.py', 'total']]" in failures, failures


def test_a_full_pack_may_leave_the_link_out_but_says_so() -> None:
    files = _fixture()["files"]
    files["p/a.py"] += ["", "def other() -> int:", "    return 0"]
    tight = {**_case()[0], "id": "tight", "lexical": [["p/a.py", "total"], ["p/a.py", "other"]], "budget": 110, "over_budget": True}
    result = m7_probe.probe(_fixture(files=files, cases=[*_case(), tight]), repeats=1)
    assert result["failures"] == []
    assert result["cases"][1]["g0"]["shown"] == [["p/a.py", "total"]]
    assert result["cases"][1]["g1"]["linked"] == []


def test_a_loss_at_any_budget_is_a_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_probe, "GRAPH_WEIGHT", 100.0)
    monkeypatch.setattr(m7_probe, "SWEEP", (250, 3000))
    importer = ["from p.b import rate", "", "def first() -> int:", "    return 1", "", "def second() -> int:", "    return 2", ""]
    files = {**_fixture()["files"], "p/a.py": [*importer, "def total() -> int:", "    return rate() + first() + second()"]}
    rows = [["p/a.py", name] for name in ("first", "second", "total")]
    cases = _case(lexical=rows, dense=rows[:2], required=[*rows, ["p/b.py", "rate"]], budget=1000)
    failures = m7_probe.probe(_fixture(files=files, cases=cases), repeats=1)["failures"]
    assert "rate: G1' lost required evidence at budgets [250]" in failures, failures


def test_a_network_call_is_refused_and_counted() -> None:
    with m7_probe.no_network() as calls, socket.socket() as sock, pytest.raises(PermissionError):
        sock.connect(("127.0.0.1", 9))
    assert calls == ["connect"]
    with socket.socket() as sock:  # the guard is gone again
        sock.settimeout(0.01)
        with pytest.raises(OSError) as refused:
            sock.connect(("127.0.0.1", 9))
    assert not isinstance(refused.value, PermissionError)


def _run(tmp_path: Path, fixtures: Sequence[dict[str, Any]], *, checked: bool = True) -> tuple[int, dict[str, Any]]:
    folder = tmp_path / "fixtures"
    folder.mkdir(exist_ok=True)
    for fixture in fixtures:
        (folder / f"{fixture['language']}.json").write_text(json.dumps(fixture), encoding="utf-8")
    pins = {f"{f['language']}.json": m7_probe.digest(folder / f"{f['language']}.json") for f in fixtures} if checked else {}
    (folder / "checked.json").write_text(json.dumps({"by": "a test", "files": pins}), encoding="utf-8")
    output = tmp_path / "out" / "probe.json"
    code = m7_probe.main(["--output", str(output), "--fixtures", str(folder)])
    return code, json.loads(output.read_text(encoding="utf-8"))


def test_every_attempt_is_kept_and_an_unchecked_fixture_is_inconclusive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_probe, "LANGUAGES", ("python",))
    monkeypatch.setattr(m7_probe, "REPEATS", 2)
    elsewhere = [] if sys.platform == "win32" else ["not native Windows"]  # only a native Windows run can pass
    first = _run(tmp_path, [_fixture()], checked=False)[1]["attempts"][-1]
    assert (first["verdict"], first["unsound"]) == ("INCONCLUSIVE", ["a fixture was not checked against its source", *elsewhere])
    assert _run(tmp_path, [_fixture(edges=[])])[1]["attempts"][-1]["verdict"] == "FAIL"
    code, report = _run(tmp_path, [_fixture()])
    last = "INCONCLUSIVE" if elsewhere else "PASS"
    assert [attempt["verdict"] for attempt in report["attempts"]] == ["INCONCLUSIVE", "FAIL", last]
    assert (code, report["verdict"], report["attempts"][-1]["unsound"]) == (len(elsewhere), last, elsewhere)
    assert report["attempts"][-1]["network_calls"] == 0


@pytest.mark.parametrize("language", ["python", "java"])
def test_the_checked_fixtures_pass(language: str) -> None:
    fixture = json.loads((FIXTURES / f"{language}.json").read_text(encoding="utf-8"))
    assert m7_probe.probe(fixture, repeats=1)["failures"] == []
