"""Plan 12.23 CP1: the free comparison run, on a small project with a stand-in index. The live test uses the real one."""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import traceback
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from context_engine import project_map
from context_engine.index_worker import StorageRefusedError, StorageUnavailableError
from context_engine.project_map import LIMITS, Page, Progress, ProjectMap, Row
from context_engine.retrieval import Retrieval, Retriever
from optimus.context.index_tools import IndexTools
from optimus.context.memory_session import MemorySession
from optimus.guardrails import file_policy
from tests.unit.tools.test_plan12_memory_m7_evaluate import (  # noqa: F401 - the last two are fixtures
    FOUND,
    Bench,
    Index,
    _prepared,
    root,
    small_scale,
)
from tests.unit.tools.test_plan12_memory_m7_map import _committed, _git
from tools.plan12_memory import m7_evaluate, m7_map, m7_map_free
from tools.plan12_memory.m7_map_compare import Call
from tools.plan12_memory.m7_map_keys import SCHEMA, Key, kept
from tools.plan12_memory.m7_probe import digest

CART, PRICING, REPORT = "src/shop/cart.py", "src/shop/pricing.py", "src/shop/report.py"
MANY, NEAR, NOTE = "src/shop/many.py", "src/shop/near.py", "ADR-001.md"


def _importer(relation: str, user: str, used: str, line: str) -> dict[str, Any]:
    return {
        "relation": relation,
        "from": user,
        "to": used,
        "answer": "from",
        "claim": "A fact.",
        "aliases": [user],
        "also": [],
        "scope": "",
        "proof": [{"path": user, "line": 1, "text": line}],
    }


def _question(number: int, *facts: dict[str, Any], target: str = CART) -> dict[str, Any]:
    asks = f"Which file imports `{target}`? Question {number}."
    head = {"id": f"q-{number}", "kind": "reverse", "library": False, "target": target, "named": True, "question": asks}
    return {**head, "facts": list(facts), "forbidden": []}


USES_CART = _importer("imports", REPORT, CART, "from shop.cart import checkout_total")
USES_PRICING = _importer("imports", CART, PRICING, "from shop.pricing import discount")
UNTESTED = {**_importer("none", "tests", PRICING, ""), "answer": "none", "aliases": [], "scope": "all tests", "proof": []}


class Two(Bench):
    """The stand-in stack: both projects are the same small tree, committed, and the store says how large it is."""

    own = "p1223-"

    def __init__(self, folder: Path) -> None:
        super().__init__(folder)
        haiku = self.profiles["haiku"]
        self.profiles["haiku"] = replace(haiku, budget=replace(haiku.budget, extra_signatures=100))
        self.trees: list[dict[str, Any]] = []
        self.size = 4096.0

    def store(self) -> dict[str, Any]:
        return {"maxmemory_mb": self.size}

    def since(self, _repo: str) -> str | None:
        return None  # the questions may ask about any change

    def add(self, subject: str, **files: bytes) -> None:
        """Files under `src` that both projects have from now on, committed and in the index."""
        for name, data in files.items():
            (self.root / "src" / name.replace("_", ".")).write_bytes(data)
        _git(self.root, "add", "-A")
        _git(self.root, "-c", "commit.gpgsign=false", "commit", "-q", "-m", subject)
        self.index = Index(self.root, {"lexical": FOUND})


@pytest.fixture
def stack(root: Path) -> Two:  # noqa: F811 - the fixture itself
    _committed(root)
    return Two(root)


@pytest.fixture
def manifest(tmp_path: Path, stack: Two, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A plan's records with one practice and one sealed question in each project, and the operator's release of exactly those."""
    patient = replace(LIMITS, lookup_seconds=30.0)  # a busy test machine may take longer than a lookup is given
    monkeypatch.setattr(m7_map_free, "ProjectMap", lambda folder: ProjectMap(folder, limits=patient))
    entries: dict[str, list[dict[str, str]]] = {}
    for name, facts, target in (("practice", (USES_CART,), CART), ("cp1", (USES_PRICING, UNTESTED), PRICING)):
        for number, repo in enumerate(m7_map_free.REPOSITORIES):
            path = tmp_path / f"{name}-{repo}.json"
            cases = [_question(number + (10 if name == "cp1" else 0), *facts, target=target)]
            if (name, repo) == ("practice", "optimus"):  # the practice sets are not of one size
                cases.append(_question(5, *facts, target=target))
            path.write_text(json.dumps({"schema": SCHEMA, "snapshot": "0", "cases": cases}), encoding="utf-8")
            entries.setdefault(name, []).append({"repo": repo, "path": str(path), "sha256": digest(path)})
    plan = m7_evaluate.digest(m7_evaluate.doc_path(m7_map_free.PLAN))
    told: dict[str, Any] = {
        "schema": "plan12-memory-m7-map.manifest.v1",
        "free": str(tmp_path / "free.json"),
        "keys": entries,
        "plan_sha256": plan,
        "sources": {repo: {"revision": "git:0", "since": None} for repo in m7_map_free.REPOSITORIES},
        "scale": {"root": "hadoop", "revision": "git:0"},
        "stack": {"container": "p1223-index", "volume": "p1223-data", "port": 1, "maxmemory_mb": 4096},
        "scale_seen": ["seen"],
    }
    fixed = {"code": m7_map_free.code(), "plan_sha256": plan, "settings": m7_map_free.settings(told)}
    told |= {
        "frozen": fixed,
        "release": {"cp1": [entry["sha256"] for entry in entries["cp1"]], "frozen": m7_evaluate.identity(fixed)},
    }
    monkeypatch.setattr(m7_map_free, "MapStack", lambda *_parts: stack)
    monkeypatch.setattr(m7_map_free, "checkout", lambda *_parts: stack.root)
    monkeypatch.setattr(m7_map_free, "WANTED", 1)
    monkeypatch.setattr(m7_map_free, "PAUSES", (0, 0))
    monkeypatch.setattr(m7_map_free, "uncommitted", lambda _repository: "")
    monkeypatch.setattr(m7_map_free, "last_saved", lambda: 0)
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(told), encoding="utf-8")
    _timed(path)
    return path


MACHINE = {"system": "Windows-11-10.0.26300-SP0", "python": "3.14.2"}


def _timed(manifest: Path, *before: dict[str, Any], **change: Any) -> None:
    """Puts one attempt of the timing run on record, as `scale` leaves it, and those before it."""
    attempt = {
        "id": "last",
        "state": "complete",
        "code": m7_map_free.code(),
        "tree": json.loads(manifest.read_text(encoding="utf-8"))["scale"],
        "result": {"verdict": "PASS", "machine": MACHINE},
    }
    manifest.with_name("scale.json").write_text(
        json.dumps({"attempts": [*(attempt | one for one in before), attempt | change]}), encoding="utf-8"
    )


def _run(manifest: Path, *options: str) -> int:
    return m7_map.main(["compare", *options, "--manifest", str(manifest)])


def _marks(manifest: Path) -> list[Path]:
    """What was left beside the sealed sets, once they were opened."""
    return [mark for repo in ("hadoop", "optimus") if (mark := manifest.with_name(f"cp1-{repo}.json.opened")).exists()]


def _attempts(manifest: Path) -> list[dict[str, Any]]:
    report = manifest.with_name("free.json")
    return json.loads(report.read_text(encoding="utf-8"))["attempts"] if report.exists() else []


SEALED = ("--sealed", "--once")


# --- what a question's row holds --------------------------------------------------------------------------------------------


def test_only_the_results_a_turn_would_still_hold_count() -> None:
    calls = [Call("SEARCH", str(number), "x" * 8000) for number in range(5)]
    kept, size = m7_map_free._kept(calls)
    assert [call.argument for call in kept] == ["1", "2", "3", "4"]  # a fifth would pass 32 KiB, so the oldest goes, whole
    assert 32_000 < size <= 32 * 1024


def test_both_arms_get_one_pack_and_the_map_shows_who_imports_a_file(manifest: Path) -> None:
    assert _run(manifest, "--practice") == 0
    [attempt] = _attempts(manifest)
    assert attempt["state"] == "complete" and "opened" not in attempt
    result = attempt["result"]
    assert result["verdict"] == "PASS" and result["missing"] == [] and attempt["tries"] == []
    assert result["judged otherwise"] == [] and result["second round"]["verdict"] == "PASS"
    assert [row["id"] for row in result["second round"]["rows"]] == [row["id"] for row in result["rows"]]
    assert [(row["id"], row["repo"]) for row in result["rows"]] == [("q-1", "hadoop"), ("q-0", "optimus"), ("q-5", "optimus")]
    for row in result["rows"]:
        assert row["pack"]["same in both"] and row["wrong rows"] == []
        assert row["today"]["tools"] == ["SEARCH", "OUTLINE", "LIST", "OUTLINE"]
        assert row["map"]["tools"] == ["SEARCH", "OUTLINE", "LIST", "RELATED"]
        assert row["map"]["shown"] == [True] and row["page"]["rows"] > 0
        assert set(row["ms"]) == {"SEARCH", "OUTLINE", "LIST", "RELATED"}
    assert result["by project and type"]["optimus reverse"]["asked the map"] == 2
    assert [row["today"]["shown"] for row in result["rows"]] == [[False]] * 3 and result["gates"]["gain"]["value"] == 1.0
    assert result["pages"] == {"questions": 3, "asked": 3, "ready": 3, "late": 0, "with rows left out": 0, "all results kept": 3}
    assert result["gain by relation"] == {"imports": {"facts": 3, "shown today": 0, "shown with the map": 3, "gain": 1.0}}
    assert result["gain without none, member and commit"] == 1.0
    assert result["where both arms kept the same shared results"] == {"questions": 3, "gain": 1.0}
    assert all(row[arm]["shared results kept"] == ["SEARCH", "OUTLINE", "LIST"] for row in result["rows"] for arm in ("today", "map"))


def test_the_gain_is_told_apart_where_a_long_page_pushed_out_what_both_arms_had(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = m7_map_free._kept

    def kept(calls: Sequence[Call]) -> tuple[tuple[Call, ...], int]:
        some, size = real(calls)
        return (some[1:] if calls[-1].tool == "RELATED" and CART in calls[0].argument and "0." in calls[0].argument else some), size

    monkeypatch.setattr(m7_map_free, "_kept", kept)
    assert _run(manifest, "--practice") in (0, 1)
    result = _attempts(manifest)[0]["result"]
    assert result["rows"][1]["map"]["shared results kept"] == ["OUTLINE", "LIST"]
    assert result["where both arms kept the same shared results"] == {"questions": 2, "gain": 1.0}


def test_a_row_that_is_not_sound_is_told_without_saying_what_it_is_about(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = ProjectMap.lookup

    def lookup(project: ProjectMap, target: str) -> Page:
        page = real(project, target)
        return replace(page, rows=(*page.rows, Row("commit", "0" * 40, target)))

    monkeypatch.setattr(ProjectMap, "lookup", lookup)
    monkeypatch.setattr(m7_map_free, "unsafe", lambda *_parts, **_how: [f"stale: {CART}"])
    with pytest.raises(RuntimeError, match="cannot be compared"):
        _run(manifest, "--practice")
    wrong = [row["wrong rows"] for row in _attempts(manifest)[0]["practice"]["rows"]]
    assert wrong == [["stale: in the pack", "stale: in the pack", "wrong scope: a commit that is not in this history"]] * 3


def test_the_gain_is_told_by_relation_and_without_what_todays_tools_cannot_show() -> None:
    def row(repo: str, relations: str, today: str, with_map: str) -> dict[str, Any]:
        arms = {name: {"shown": [mark == "+" for mark in marks]} for name, marks in (("today", today), ("map", with_map))}
        return {"repo": repo, "relations": relations.split(), **arms}

    rows = [
        row("optimus", "imports none", "--", "++"),
        row("optimus", "imports imports", "+-", "+-"),
        row("optimus", "member", "-", "+"),
        row("hadoop", "imports commit none", "---", "-++"),
    ]
    told = m7_map_free._by_relation(rows)
    assert told["imports"] == {"facts": 4, "shown today": 1, "shown with the map": 2, "gain": 0.25}  # (1 + 0) / 2 and 0, a half each
    assert told["none"] == {"facts": 2, "shown today": 0, "shown with the map": 2, "gain": 1.0}
    assert told["member"]["gain"] == 0.5  # nothing in Hadoop asks for one, which counts as no gain there
    assert m7_map_free._gain(rows, lambda relation: relation not in {"none", "member", "commit"}) == 0.25


def test_a_project_without_a_map_stops_the_run(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_free, "ProjectMap", lambda folder: ProjectMap(folder, limits=replace(LIMITS, files=1)))
    with pytest.raises(RuntimeError, match="the map of optimus was not built"):
        _run(manifest, "--practice")


def test_a_run_that_would_leave_out_the_added_entries_does_not_start(manifest: Path, stack: Two) -> None:
    haiku = stack.profiles["haiku"]
    stack.profiles["haiku"] = replace(haiku, budget=replace(haiku.budget, extra_signatures=0))
    with pytest.raises(RuntimeError, match="without its added entries"):
        _run(manifest, "--practice")


@pytest.mark.parametrize(
    ("told", "says"),
    [
        (None, "the map of optimus was not built"),
        (Progress("1", 9, "", "2020-01-01", "failed"), "the history of optimus does not reach"),
        (Progress("1", 9, "", "2020-01-01", ""), "the history of optimus does not reach"),
        (
            Progress("1", 9, "", "2020-01-01", "stopped"),
            "the history of optimus does not reach",
        ),  # its questions reach back to the first commit
        (Progress("1", 9, "", "2022-03-01", "stopped"), "the history of optimus does not reach"),
        (Progress("1", 0, "", "", "whole"), "the history of optimus does not reach"),
        (Progress("1", 9, "", "2020-01-01", "whole"), ""),
    ],
)
def test_a_map_whose_history_ends_before_the_questions_do_answers_none(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, told: Progress | None, says: str
) -> None:
    monkeypatch.setattr(ProjectMap, "progress", lambda _project: told)
    if says:
        with pytest.raises(RuntimeError, match=says):
            _run(manifest, "--practice")
    else:
        assert _run(manifest, "--practice") == 0


@pytest.mark.parametrize(
    ("oldest", "ended", "enough"), [("2022-02-12", "stopped", True), ("2022-02-13", "stopped", False), ("2022-02-13", "whole", True)]
)
def test_a_limited_history_is_enough_where_the_questions_go_no_further_back(oldest: str, ended: str, enough: bool) -> None:
    assert m7_map_free._reaches(Progress("1", 9, "", oldest, ended), "2022-02-12") is enough
    assert not m7_map_free._reaches(Progress("1", 9, "", oldest, "failed"), "2022-02-12")
    assert not m7_map_free._reaches(Progress("1", 9, "", oldest, "shallow"), "2022-02-12")


def test_a_same_package_candidate_can_be_left_out_of_the_count() -> None:
    kinds = ("names", "imports", "test names", "test imports", "document")
    page = Page("ready", "text", tuple(Row(kind, "A.java", "B.java") for kind in kinds), ("tests",))
    search = Call("SEARCH", "x", "d.md:1-1 A.java names, as same-package candidates, B.java")
    others, related = m7_map_free._strict([search, Call("RELATED", "A.java", "text", page)])
    assert others == search and related.page is not None
    assert [row.kind for row in related.page.rows] == ["imports", "test imports", "document"] and related.page.nothing == ("tests",)


INIT = "src/shop/__init__.py"


@pytest.mark.parametrize(
    ("row", "says"),
    [
        (Row("imports", CART, PRICING, CART, 1), []),
        (Row("imports", CART, REPORT, CART, 1), ["stale: a imports row"]),  # the line names another file
        (Row("imports", CART, PRICING, CART, 99), ["stale: a imports row"]),
        (Row("imports", CART, PRICING, CART, 1, also=(".env",)), ["denied: a imports row"]),  # each file it rests on may be read
        (Row("imports", CART, PRICING, CART, 1, also=("src/shop/gone.py",)), ["denied: a imports row"]),
        (Row("relies on", "src/shop", "src/other", CART, 1, PRICING), []),  # the line names the file; the row stands for its folder
        (Row("used by", "src/shop", "src/other", CART, 1, ".env"), ["denied: a used by row", "stale: a used by row"]),
        (Row("test imports", CART, "src/shop", CART, 1, PRICING), []),
        (Row("imports", MANY, REPORT, MANY, 1), []),  # the statement goes on below the line it starts on
        (Row("imports", MANY, PRICING, MANY, 1), ["stale: a imports row"]),  # but not into the next one
        (Row("imports", NEAR, INIT, NEAR, 1), []),  # its own package, which such a line never names
        (Row("names", ".env", CART, ".env", 1), ["denied: a names row"]),
        (Row("document", NOTE, "src/shop", NOTE, 3), []),  # a folder with files that may be named
        (Row("document", NOTE, "src/none", NOTE, 3), ["denied: a document row", "stale: a document row"]),
        (Row("status", "ADR-001", CART, NOTE, 1, "Accepted (2026-01-02)"), []),  # as the page reads: a link is its words
        (Row("status", "ADR-001", CART, NOTE, 1, "Accep…"), []),  # cut on the page
        (Row("status", "ADR-001", CART, NOTE, 1, "Rejected"), ["stale: a status row"]),
        (Row("status", "ADR-001", CART, NOTE, 1, "Accepted", (NOTE, ".env")), ["denied: a status row"]),
        (Row("decision", "ADR-001", CART, NOTE, also=(NOTE, CART)), []),
        (Row("mentions", NOTE, "log.md", NOTE, 1), []),  # what a link leads to
        (Row("mentions", NOTE, "#12", NOTE, 2), []),  # a control character ends no line
        (Row("replaces", "ADR-002", "ADR-001", NOTE, 4, "ADR-002 replaces ADR-001"), []),
        (Row("unclear", "ADR-001", NOTE, NOTE, 4), []),
        (Row("replaces", "ADR-003", "ADR-001", NOTE, 6, "ADR-003 wholly replaces ADR-001"), []),  # a sentence goes on below its line
        (Row("replaces", "ADR-003", "ADR-001", NOTE, 6, "replaces ADR-001"), ["stale: a replaces row"]),  # but must begin on it
        (Row("replaces", "ADR-003", "ADR-001", NOTE, 7, "Later it stands"), ["stale: a replaces row"]),  # and end in its paragraph
        (Row("unclear", "ADR-001", NOTE, NOTE, 6), []),
        (Row("unclear", "ADR-001", NOTE, NOTE, 9), ["stale: a unclear row"]),
        (Row("mentions", NOTE, "ADR-001", NOTE, 6), ["stale: a mentions row"]),  # it stands on the next line
        (Row("member", "src/shop", CART), []),
        (Row("member", "src/shop", "src/shop/logo.png"), []),  # admitted, though it is no text
        (Row("member", ".", ".env"), ["denied: a member row"]),
        (Row("module", CART, "shop.cart", also=(INIT,)), []),
        (Row("module", CART, "shop.other", also=(INIT,)), ["stale: a module row"]),
        (Row("module", CART, "shop.cart", also=("src/__init__.py",)), ["denied: a module row"]),
        (Row("Python package", "src/shop", INIT, also=(INIT,)), []),
        (Row("Python package", "src", INIT, also=(INIT,)), ["stale: a Python package row"]),
        (Row("package", "svc/in", "k", "svc/in/A.java", 1), []),
        (Row("package", "svc/in", "j", "svc/in/A.java", 1), ["stale: a package row"]),
        (Row("build", "svc/in/A.java", "svc/in/pom.xml", also=("svc/in/pom.xml",)), []),
        (Row("build", "svc/in/A.java", "svc/pom.xml", also=("svc/pom.xml",)), ["stale: a build row"]),  # there is a nearer one
        (Row("build", "svc", "svc/pom.xml", also=("svc/pom.xml",)), []),
        (Row("", CART, CART), ["unknown: a row of no kind that is checked"]),
    ],
)
def test_each_row_of_a_page_is_checked_on_the_disk(stack: Two, row: Row, says: list[str]) -> None:
    for path, text in {
        ".env": "SECRET=1\n",
        NOTE: "Status: **Accepted** ([`2026-01-02`](log.md))\x1c.\nSee #12.\nAll of `src/shop/`.\nADR-002 replaces ADR-001.\n"
        "\nADR-003 wholly\nreplaces ADR-001. Later\n\nit stands.\n",
        MANY: "from shop import (\n    cart,\n    report,\n)\nimport shop.pricing\n",
        NEAR: "from . import cart\n",
        INIT: "",
        "svc/pom.xml": "<project/>",
        "svc/in/pom.xml": "<project/>",
        "svc/in/A.java": "package k;\n",
    }.items():
        (stack.root / path).parent.mkdir(parents=True, exist_ok=True)
        (stack.root / path).write_text(text, encoding="utf-8")
    (stack.root / "src/shop/logo.png").write_bytes(b"\0\0")
    assert m7_map_free.Rows(stack.root).wrong([], Page("ready", "", (row,))) == says


def test_a_commit_row_is_held_against_what_git_says_the_commit_changed(stack: Two) -> None:
    base, first = stack.root, _git(stack.root, "rev-parse", "HEAD")
    (base / "src/shop/.env").write_text("SECRET=1\n", encoding="utf-8")
    (base / NOTE).write_text("# A decision\n", encoding="utf-8")
    (base / CART).write_text("x = 1\n", encoding="utf-8")
    (base / "src/shop/gone.py").write_text("x = 1\n", encoding="utf-8")
    (base / "src/shop/deep").write_text("x\n", encoding="utf-8")
    (base / "src/shop" / NOTE).write_text("# A decision\n", encoding="utf-8")
    _git(base, "add", "-A", "-f")
    _git(base, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Pay as ADR-001 says")
    second = _git(base, "rev-parse", "HEAD")
    (base / "src/shop/gone.py").unlink()
    (base / "src/shop/deep").unlink()
    (base / "src/shop/deep").mkdir()
    away, no_change = "wrong scope: a commit that is not in this history", "wrong scope: a commit that did not change it"

    def wrong(*parts: Any, **more: Any) -> list[str]:
        return m7_map_free.Rows(base).wrong([], Page("ready", "", (Row(*parts, **more),)))

    assert wrong("commit", first, CART) == wrong("commit", second, CART) == []
    assert wrong("commit", "0" * 40, CART) == [away]
    assert wrong("commit", second, PRICING) == [no_change]
    assert wrong("commit", second, "src/shop", also=(CART,)) == wrong("commit", second, "src/shop", also=("src/shop/gone.py",)) == []
    assert wrong("commit", second, "src/shop", also=(PRICING,)) == [no_change]
    assert wrong("commit", second, "src/shop", also=(NOTE,)) == [no_change]  # another folder's file
    assert wrong("commit", second, "src/shop", also=("src/shop/.env",)) == ["denied: a commit row"]
    assert wrong("commit", second, "src/shop", also=("src/shop/deep",)) == ["denied: a commit row"]  # it is there, and no file
    assert wrong("commit", second, "ADR-001") == [] and wrong("commit", second, "ADR-002") == [no_change]
    tie = {"also": (NOTE, CART), "commit": second}
    assert wrong("decision", "ADR-001", CART, NOTE, **tie) == [] and wrong("decision", "ADR-002", CART, NOTE, **tie) == [no_change]
    assert wrong("decision", "ADR-001", CART, NOTE, also=(NOTE, CART), commit=first) == [no_change]  # its subject names no decision
    assert wrong("decision", "ADR-001", PRICING, NOTE, also=(NOTE, PRICING), commit=second) == [no_change]  # it did not change that file
    assert wrong("delivered", "ADR-001", "0" * 40, NOTE, 1, "A decision") == [away]
    # what it changed must be of the page that the decision is tied to
    assert wrong("decision", "ADR-001", "src/shop", NOTE, **tie) == []
    aside = {"also": (NOTE, NOTE), "commit": second}
    assert wrong("decision", "ADR-001", "src/shop", NOTE, **aside) == wrong("decision", "ADR-001", CART, NOTE, **aside) == [no_change]
    assert wrong("decision", "ADR-002", CART, NOTE, commit=second) == [no_change]  # nor does a row without that file go unasked
    assert wrong("decision", "ADR-001", "ADR-001", NOTE, commit=second) == [no_change]  # its own name in the subject is no changed file
    inside = f"src/shop/{NOTE}"
    assert wrong("decision", "ADR-001", "src/shop", inside, also=(inside,), commit=second) == [no_change]  # nor is the record itself
    (base / "src/sho").mkdir()
    (base / "src/sho/other.py").write_text("x = 1\n", encoding="utf-8")
    assert wrong("decision", "ADR-001", "src/sho", NOTE, **tie) == [no_change]  # a folder is not the beginning of a name
    (base / "src/shop/.env").unlink()
    assert wrong("commit", second, "src/shop", also=("src/shop/.env",)) == ["denied: a commit row"]  # gone, and still not to be named


def test_a_file_is_gone_only_where_the_system_says_so(stack: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    base, commit = _with_files_gone(stack)
    row = Row("commit", commit, "src/shop", also=("src/shop/gone.py",))
    rows, real = m7_map_free.Rows(base), os.lstat
    assert rows.wrong([], Page("ready", "", (row,))) == []

    def refused(path: Any, *more: Any, **how: Any) -> Any:
        if str(path).endswith("gone.py"):
            raise PermissionError(5, "no")
        return real(path, *more, **how)

    monkeypatch.setattr(os, "lstat", refused)
    assert rows.wrong([], Page("ready", "", (row,))) == ["denied: a commit row"]


def _with_files_gone(stack: Two) -> tuple[Path, str]:
    """One commit that adds a file to two folders and one that takes both away: the project's root and the first of the two commits."""
    base = stack.root
    gone = [base / "src/shop/gone.py", base / "src/extra/old né.py"]
    for path in gone:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x = 1\n", encoding="utf-8")
    _git(base, "add", "-A")
    _git(base, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Two more")
    commit = _git(base, "rev-parse", "HEAD")
    for path in gone:
        path.unlink()
    _git(base, "add", "-A")
    _git(base, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Neither")
    return base, commit


def test_a_file_that_this_checkout_leaves_out_is_not_one_that_is_gone(stack: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    base, commit = _with_files_gone(stack)

    def wrong(target: str, path: str) -> list[str]:
        return m7_map_free.Rows(base).wrong([], Page("ready", "", (Row("commit", commit, target, also=(path,)),)))

    inside, outside = ("src/shop", "src/shop/gone.py"), ("src/extra", "src/extra/old né.py")
    assert wrong(*inside) == wrong(*outside) == []  # all of the project is here
    _git(base, "sparse-checkout", "set", "--no-cone", "/src/shop/")
    assert wrong(*inside) == [] and wrong(*outside) == ["denied: a commit row"]
    assert kept(base, {CART, PRICING, inside[1], outside[1]}) - {""} == {CART, PRICING, inside[1]}
    real = subprocess.run

    def old(command: Any, *more: Any, **how: Any) -> Any:
        return real([one if one != "check-rules" else "no-such-command" for one in command], *more, **how)

    monkeypatch.setattr(subprocess, "run", old)  # a Git that cannot say what the checkout holds
    with pytest.raises(subprocess.CalledProcessError):
        m7_map_free.Rows(base)
    _git(base, "sparse-checkout", "disable")
    assert wrong(*outside) == []  # nor need it, where nothing is left out


# --- a tool that did not answer ------------------------------------------------------------------------------------------------


def _tools(result: Retrieval, coverage: Any = None, **held: str) -> IndexTools:
    def call(_route: str, **_how: Any) -> Any:
        if coverage is None:
            raise StorageUnavailableError("down")
        return coverage

    texts = {f"src/{name}.py": text.encode() for name, text in held.items()}
    parts: dict[str, Any] = {"retriever": SimpleNamespace(retrieve=lambda _text: result), "storage": SimpleNamespace(call=call)}
    return IndexTools(**parts, read=texts.get, listing=lambda: list(texts))


FULL = {"complete": True, "files_indexed": 1, "files_total": 1}


@pytest.mark.parametrize(
    ("tools", "tool", "argument", "silent"),
    [
        (_tools(Retrieval("unavailable")), "SEARCH", "cart", True),
        (_tools(Retrieval("ok", 1, FULL, channels={"meaning": "unavailable"})), "SEARCH", "cart", True),  # one of its searches
        (_tools(Retrieval("ok", 1, FULL, channels={"meaning": "3 found"})), "SEARCH", "cart", False),
        (_tools(Retrieval("ok")), "SYMBOLS", "cart", True),
        (_tools(Retrieval("ok"), {"current": None}), "SYMBOLS", "cart", True),
        (_tools(Retrieval("ok"), {"current": {"epoch": 1, "coverage": FULL}, "records": []}), "SYMBOLS", "cart", False),
        (_tools(Retrieval("ok")), "OUTLINE", "src/cart.py", True),
        (_tools(Retrieval("ok"), cart="x = 1  # cannot be read: could not answer\n"), "OUTLINE", "src/cart.py", False),
        (_tools(Retrieval("ok")), "LIST", "src", True),
        (_tools(Retrieval("ok"), cart="x = 1\n"), "LIST", "src", False),
    ],
)
def test_a_tool_says_in_its_first_line_that_it_did_not_answer(tools: IndexTools, tool: str, argument: str, silent: bool) -> None:
    call = Call(tool, argument, tools.run(tool, argument))
    assert m7_map_free._silent(call) is silent, call.text
    quoted = replace(call, text="Scope: all of it.\na.py:1-1 The index could not answer, it cannot be read: no")
    assert not m7_map_free._silent(quoted)  # what a file says is no answer of the tool's


def test_a_question_on_which_a_tool_did_not_answer_voids_the_run(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unread = _tools(Retrieval("ok")).outline("src/cart.py")
    monkeypatch.setattr(IndexTools, "outline", lambda _tools, _path: unread)
    with pytest.raises(RuntimeError, match="verdict INVALID, an answer from every tool"):
        _run(manifest, "--practice")
    result = _attempts(manifest)[0]["practice"]
    assert result["verdict"] == "INVALID" and result["gates"]["gain"]["value"] > 0  # which the map alone would have won
    assert [row["did not answer"] for row in result["rows"]] == [["OUTLINE", "OUTLINE"]] * 3


@pytest.mark.parametrize(
    ("which", "missing"),
    [
        (0, ["an answer from every tool on 1 questions", "one verdict in both rounds: INVALID, PASS"]),
        (4, ["one verdict in both rounds: PASS, INVALID"]),
    ],
)
def test_one_answer_that_failed_once_voids_the_run(manifest: Path, monkeypatch: pytest.MonkeyPatch, which: int, missing: list[str]) -> None:
    real, asked = m7_map_free.ask, list[str]()

    def shaky(key: Key, *parts: Any, **how: Any) -> Any:
        outcome, row = real(key, *parts, **how)
        asked.append(key.id)
        return outcome, row | {"did not answer": ["SEARCH"] * (len(asked) == which + 1)}

    monkeypatch.setattr(m7_map_free, "ask", shaky)
    with pytest.raises(RuntimeError, match="verdict INVALID"):
        _run(manifest, "--practice")
    assert asked == ["q-1", "q-0", "q-5"] * 2  # each round asks a question once, and there is no third
    assert _attempts(manifest)[0]["practice"]["missing"] == missing


def test_a_question_that_stops_a_turn_before_the_index_is_asked_voids_nothing(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack.add("Another file of that name", cart_py=b"x = 1\n")
    real = m7_map_free.ask

    def short(key: Key, *parts: Any, **how: Any) -> Any:
        return real(replace(key, question="Which file imports `cart.py`?") if key.id == "q-5" else key, *parts, **how)

    monkeypatch.setattr(m7_map_free, "ask", short)
    assert _run(manifest, "--practice") == 0
    result = _attempts(manifest)[0]["practice"]
    assert [row["pack"]["blocked"] for row in result["rows"]] == [None, None, "AMBIGUOUS_WORKSPACE_REFERENCE"]
    assert not any(row["did not answer"] or row["wrong rows"] for row in result["rows"])
    assert result["where the question's own words stop a turn"] == {"questions": 1, "gain without them": 1.0}


def test_a_question_stopped_by_a_large_file_voids_the_run_only_where_the_search_before_it_failed(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The product's older pack, which it falls back on, stops at such a file too, and looks the same."""
    stack.add("A large file", large_py=b"x = 1\n" * 4000)
    real, retrieve, fails = m7_map_free.ask, Retriever.retrieve, False

    def long(key: Key, *parts: Any, **how: Any) -> Any:
        return real(replace(key, question="Which file imports `src/large.py`?") if key.id == "q-5" else key, *parts, **how)

    def shaky(self: Retriever, text: str, **how: Any) -> Retrieval:
        down = fails and "src/large.py" in how.get("named_paths", ())
        return Retrieval("unavailable", channels={"all": "unavailable"}) if down else retrieve(self, text, **how)

    monkeypatch.setattr(m7_map_free, "ask", long)
    monkeypatch.setattr(Retriever, "retrieve", shaky)
    assert _run(manifest, "--practice") == 0
    fails = True
    with pytest.raises(RuntimeError, match="verdict INVALID, an answer from every tool on 1 questions"):
        _run(manifest, "--practice")
    for attempt, silent in zip(_attempts(manifest), ([], ["the pack"]), strict=True):
        row = attempt["practice"]["rows"][-1]
        assert (row["pack"]["blocked"], row["did not answer"]) == ("REQUIRED_WORKSPACE_FILE_TOO_LARGE", silent)


@pytest.mark.parametrize(
    ("search", "blocked", "failed"),
    [
        (Retrieval("not asked"), "AMBIGUOUS_WORKSPACE_REFERENCE", False),
        (Retrieval("not asked"), None, True),  # nothing stopped the turn, and yet it went without
        (Retrieval("ok", channels={"path": "ok"}), "REQUIRED_WORKSPACE_FILE_TOO_LARGE", False),
        (Retrieval("ok", channels={"path": "ok", "lexical": "refused: QUERY"}), None, True),
        (Retrieval("ok", channels={"path": "ok", "lexical": "unavailable"}), None, True),
        (Retrieval("unpublished"), "REQUIRED_WORKSPACE_FILE_TOO_LARGE", True),
        (Retrieval("expired"), None, True),
    ],
)
def test_a_pack_is_half_made_where_the_index_did_not_answer(search: Retrieval, blocked: str | None, failed: bool) -> None:
    assert m7_map_free._half_made(_prepared(search=search, blocked=blocked)) == failed


@pytest.mark.parametrize("which", [0, 1])
def test_one_pack_made_without_the_index_is_told_too(manifest: Path, monkeypatch: pytest.MonkeyPatch, which: int) -> None:
    real, made = m7_map_free.prepare, count()

    def one_fails(*parts: Any) -> Any:
        return replace(real(*parts), search=Retrieval("unavailable")) if next(made) == which else real(*parts)

    monkeypatch.setattr(m7_map_free, "prepare", one_fails)
    with pytest.raises(RuntimeError, match="verdict INVALID, an answer from every tool on 1 questions, one verdict in both rounds"):
        _run(manifest, "--practice")
    assert [row["did not answer"] for row in _attempts(manifest)[0]["practice"]["rows"]] == [["the pack"], [], []]


# --- two rounds, each made anew -------------------------------------------------------------------------------------------------


def _busy(monkeypatch: pytest.MonkeyPatch, name: str) -> list[bool]:
    """While the first of these is set, the file is there and cannot be read."""
    read, busy = file_policy._read_validated, [False]
    monkeypatch.setattr(
        file_policy,
        "_read_validated",
        lambda path, *more: ("excluded.not_found", None) if busy[0] and path.name == name else read(path, *more),
    )
    return busy


@pytest.mark.parametrize(
    "part", ["prepare", "unsafe", "Rows.wrong"]
)  # while a pack is made, while its rows are checked, or the tools' and the map's
def test_a_file_that_could_not_be_read_for_a_moment_spoils_one_round_and_with_it_the_run(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    owner, name = (m7_map_free.Rows, "wrong") if part == "Rows.wrong" else (m7_map_free, part)
    real, busy, times = getattr(owner, name), _busy(monkeypatch, "cart.py"), count()

    def once(*parts: Any, **how: Any) -> Any:
        busy[0] = next(times) == 0
        try:
            return real(*parts, **how)
        finally:
            busy[0] = False

    monkeypatch.setattr(owner, name, once)
    with pytest.raises(RuntimeError, match="cannot be compared: .*judged otherwise"):
        _run(manifest, "--practice")
    result = _attempts(manifest)[0]["practice"]
    first, second = result["rows"], result["second round"]["rows"]
    assert first[0]["wrong rows"] or not first[0]["pack"]["same in both"]  # the first question of the first round
    assert result["judged otherwise"] == ["q-1"] and result["second round"]["verdict"] == "PASS"
    assert all(row["wrong rows"] == [] and row["pack"]["same in both"] for row in (*first[1:], *second))


def test_no_round_uses_a_part_of_the_one_before(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, used, open_then = m7_map_free.ask, [], []

    def ask(key: Key, *parts: Any, **how: Any) -> Any:
        used.append((key.repo, how["session"], how["project"], how["rows"]))
        open_then.append(not how["session"]._stop.is_set())
        return real(key, *parts, **how)

    monkeypatch.setattr(m7_map_free, "ask", ask)
    assert _run(manifest, "--practice") == 0
    first, second = used[:3], used[3:]
    assert all(one is other for one, other in zip(first[1], first[2], strict=True))  # two questions of one project
    assert [one[0] for one in first] == [one[0] for one in second] == ["hadoop", "optimus", "optimus"]
    assert not any(
        one is other for before, after in zip(first, second, strict=True) for one, other in zip(before[1:], after[1:], strict=True)
    )
    assert open_then == [True] * 6
    for _repo, session, project, _rows in used:  # each was closed with its round
        assert session._stop.is_set()
        with pytest.raises(RuntimeError, match="after shutdown"):
            project.lookup(CART)


def test_a_session_whose_warm_up_fails_is_closed_too(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made = list[MemorySession]()
    monkeypatch.setattr(MemorySession, "wait_for_catalogue", lambda self, _timeout: made.append(self))
    with pytest.raises(RuntimeError, match="the file list of hadoop was not read in time"):
        monkeypatch.setattr(m7_map_free, "REPOSITORIES", ("hadoop",))
        _run(manifest, "--practice")
    assert len(made) == 3 and all(session._stop.is_set() for session in made)


def test_a_question_set_is_checked_and_asked_from_one_look_at_its_file(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held, opens, looks = manifest.with_name("practice-hadoop.json"), Path.open, count()

    def swapped(path: Path, *mode: Any, **how: Any) -> Any:
        if path == held and next(looks) == 1:
            held.write_bytes(held.read_bytes().replace(b"Question 1.", b"Question 9."))
        return opens(path, *mode, **how)

    monkeypatch.setattr(Path, "open", swapped)
    assert _run(manifest, "--practice") == 0
    assert next(looks) == 1 and b"Question 1." in held.read_bytes()


def test_a_question_set_of_other_bytes_is_not_asked(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    held = manifest.with_name("practice-hadoop.json")
    held.write_bytes(held.read_bytes().replace(b"Question 1.", b"Question 9."))
    monkeypatch.setattr(m7_map_free, "ask", None)
    with pytest.raises(m7_evaluate.Refused, match="practice-hadoop.json is not the recorded bytes"):
        _run(manifest, "--practice")


def _thin_list(monkeypatch: pytest.MonkeyPatch, _stack: Two, wrong: Any) -> None:
    real = file_policy.FilePolicy.names

    def names(self: Any, *parts: Any) -> Any:
        listed, unlisted = real(self, *parts)
        return [path for path in listed if path != CART or not wrong()], unlisted

    monkeypatch.setattr(file_policy.FilePolicy, "names", names)


def _thin_listing(monkeypatch: pytest.MonkeyPatch, _stack: Two, wrong: Any) -> None:
    real = MemorySession.listing
    monkeypatch.setattr(MemorySession, "listing", lambda self, **how: [path for path in real(self, **how) if path != CART or not wrong()])


def _thin_map(monkeypatch: pytest.MonkeyPatch, _stack: Two, wrong: Any) -> None:
    real = project_map._read
    monkeypatch.setattr(
        project_map, "_read", lambda *parts: ((path, None if path == CART and wrong() else data) for path, data in real(*parts))
    )


def _other_bytes(monkeypatch: pytest.MonkeyPatch, _stack: Two, wrong: Any) -> None:
    real = project_map._read
    monkeypatch.setattr(
        project_map, "_read", lambda *parts: ((path, b"x = 1\n" if path == CART and wrong() else data) for path, data in real(*parts))
    )


def _catalogue(**change: Any) -> Any:
    def fault(monkeypatch: pytest.MonkeyPatch, stack: Two, wrong: Any) -> None:
        real = Index.call

        def call(self: Index, op: str, **fields: Any) -> dict[str, Any]:
            told = real(self, op, **fields)
            if op != "catalogue" or not wrong():
                return told
            files = [file for file in told["files"] if file["path"] != CART]
            one = next(file for file in told["files"] if file["path"] == CART)
            return {**told, "files": [*files, *([one | change] if change else [])]}

        monkeypatch.setattr(Index, "call", call)

    return fault


FAULTS = [
    (_thin_list, "the file list of hadoop|the map of hadoop"),
    (_thin_listing, "the file list of hadoop"),
    (_thin_map, "the map of hadoop"),
    (_other_bytes, "the map of hadoop"),
    (_catalogue(), "the index of hadoop"),
    (_catalogue(file_hash="0" * 64), "the index of hadoop"),
    (_catalogue(modified=None), "the index of hadoop"),  # the build could not look at the file: it is never among the recent ones
    (_catalogue(modified=1), "the index of hadoop"),
]


@pytest.mark.parametrize(("fault", "says"), FAULTS)
def test_no_question_is_asked_of_an_inventory_that_is_not_the_pinned_commits(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch, fault: Any, says: str
) -> None:
    fault(monkeypatch, stack, lambda: True)
    monkeypatch.setattr(m7_map_free, "REPOSITORIES", ("hadoop",))
    monkeypatch.setattr(m7_map_free, "ask", None)
    with pytest.raises(RuntimeError, match=f"(?:{says}) is not what the pinned commit gives"):
        _run(manifest, "--practice")
    [attempt] = _attempts(manifest)
    assert [re.fullmatch(r"hadoop: RuntimeError in m7_map_free\.py:\d+", one) is not None for one in attempt["tries"]] == [True, True]


@pytest.mark.parametrize("fault", [fault for fault, _says in FAULTS])
def test_an_inventory_that_went_wrong_once_is_made_again_and_thins_no_round(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch, fault: Any
) -> None:
    assert _run(manifest, "--practice") == 0
    real, failed = m7_map_free._redacted, list[BaseException]()
    monkeypatch.setattr(m7_map_free, "_redacted", lambda error: failed.append(error) or real(error))
    fault(monkeypatch, stack, lambda: not failed)  # for all of the first try, and never again
    assert _run(manifest, "--practice") == 0
    sound, shaken = _attempts(manifest)
    assert sound["tries"] == [] and len(shaken["tries"]) == len(failed) == 1
    for one in (shaken["result"], shaken["result"]["second round"]):
        assert [m7_map_free._judged(row) for row in one["rows"]] == [m7_map_free._judged(row) for row in sound["result"]["rows"]]


def test_an_index_of_another_generation_is_not_the_pinned_one(manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    real = Two.tree
    monkeypatch.setattr(Two, "tree", lambda self, *parts: replace(real(self, *parts), epoch=99))
    with pytest.raises(RuntimeError, match="the index of .* is not what the pinned commit gives"):
        _run(manifest, "--practice")


def _otherwise(monkeypatch: pytest.MonkeyPatch, *which: str, **change: Any) -> None:
    """The second round judges these questions in another way."""
    real, seen = m7_map_free.ask, set[str]()

    def ask(key: Key, *parts: Any, **how: Any) -> Any:
        outcome, row = real(key, *parts, **how)
        if key.id not in which or key.id not in seen:
            seen.add(key.id)
            return outcome, row
        return replace(outcome, **change), row | {"map": {**row["map"], "results kept": 0}}

    monkeypatch.setattr(m7_map_free, "ask", ask)


def test_a_practice_question_that_is_judged_otherwise_the_second_time_opens_nothing(
    manifest: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _otherwise(monkeypatch, "q-5")
    with pytest.raises(RuntimeError, match="cannot be compared: 1 questions judged otherwise in the second round$"):
        _run(manifest, *SEALED)
    assert key_reads == [] and _attempts(manifest)[0]["practice"]["verdict"] == "PASS"


def test_a_sealed_question_that_is_judged_otherwise_is_told_and_changes_nothing(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _otherwise(monkeypatch, "q-11")
    assert _run(manifest, *SEALED) == 0
    result = _attempts(manifest)[0]["result"]
    assert (result["verdict"], result["judged otherwise"]) == ("PASS", ["q-11"])
    assert result["rows"][0]["map"]["results kept"] == 4  # the first round's figures are the result
    assert result["second round"]["rows"][0]["map"]["results kept"] == 0


def test_two_rounds_that_disagree_give_no_verdict(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _otherwise(monkeypatch, "q-10", "q-11", after=(False, False))
    assert _run(manifest, *SEALED) == 1
    [attempt] = _attempts(manifest)
    result = attempt["result"]
    assert (attempt["state"], result["verdict"], result["second round"]["verdict"]) == ("complete", "INVALID", "MISS")
    assert result["missing"] == ["one verdict in both rounds: PASS, MISS"]
    assert "second round" not in json.loads(capsys.readouterr().out)
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _run(manifest, *SEALED)


@pytest.mark.parametrize(
    "asks",
    ["What does the package shop.key rely on?", "Who names `src/empty.py`?", "Who names `src/logo.png`?", "And `src/no.py`?"],
)
def test_a_question_whose_own_words_name_no_readable_file_voids_nothing(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch, asks: str
) -> None:
    more = {"_env": b"KEY=1\n", "large_py": b"#" * (LIMITS.file + 1)}  # and one that no one may name, and one that the map does not read
    stack.add("Four files", empty_py=b"", logo_png=b"\0\0", **more)
    real = m7_map_free.ask
    monkeypatch.setattr(m7_map_free, "ask", lambda key, *parts, **how: real(replace(key, question=asks), *parts, **how))
    assert _run(manifest, "--practice") == 0
    assert [row["did not answer"] for row in _attempts(manifest)[0]["result"]["rows"]] == [[]] * 3


# The checkout is looked at before each round, and after the last question of the practice and of the sealed set: in each project every time.
@pytest.mark.parametrize(("first", "marks"), [(0, 0), (2, 0), (4, 0), (6, 2), (8, 2), (10, 2)])
def test_a_tree_that_changes_while_the_questions_are_asked_gives_no_verdict(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch, first: int, marks: int
) -> None:
    looked, for_good = count(), True

    def moved(*_parts: Any) -> Path:
        at = next(looked)
        if at == first or (for_good and at > first):
            raise ValueError("is not the pinned tree")
        return stack.root

    monkeypatch.setattr(m7_map_free, "checkout", moved)
    with pytest.raises(m7_evaluate.Refused if marks else ValueError):
        _run(manifest, *SEALED)
    [attempt] = _attempts(manifest)
    assert (attempt["state"], len(_marks(manifest)), next(looked)) == ("failed", marks, first + 3)
    if not marks:
        looked, for_good = count(), False  # what was wrong for a moment is looked at again
        assert _run(manifest, *SEALED) == 0
        assert len(_attempts(manifest)[-1]["tries"]) == 1 and next(looked) == 13


@pytest.mark.parametrize(
    ("part", "told"), [("identity_of", "the store"), ("load_keys", "the questions of hadoop"), ("_record", "the report")]
)
def test_what_asks_no_question_may_fail_once_after_the_opening(
    manifest: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, part: str, told: str
) -> None:
    real, failed = getattr(m7_map_free, part), []

    def once(*parts: Any) -> Any:
        opened = len(_marks(manifest)) == 2 and _attempts(manifest)[-1].get("opened")
        if not failed and opened and (part != "load_keys" or parts[1] == "hadoop"):  # the second of the two sets
            failed.append(part)
            raise OSError("busy")
        return real(*parts)

    monkeypatch.setattr(m7_map_free, part, once)
    assert _run(manifest, *SEALED) == 0
    [attempt] = _attempts(manifest)
    assert failed == [part] and (attempt["state"], attempt["result"]["verdict"]) == ("complete", "PASS")
    assert len(key_reads) == 2  # a set that was read is not read again
    [tried] = attempt["tries"]
    assert re.fullmatch(rf"{told}: OSError in [a-z0-9_]+\.py:\d+", tried)


def test_a_pack_of_another_generation_is_unsafe(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = m7_map_free.prepare
    monkeypatch.setattr(m7_map_free, "prepare", lambda *parts: replace(real(*parts), epoch=99))
    with pytest.raises(RuntimeError, match="6 unsafe rows"):
        _run(manifest, "--practice")
    assert [row["wrong rows"] for row in _attempts(manifest)[0]["practice"]["rows"]] == [["epoch: in the pack"] * 2] * 3


def _fails(error: Exception) -> Any:
    def answer(*_asked: Any, **_how: Any) -> Any:
        raise error

    return answer


@pytest.mark.parametrize(
    ("part", "answer"),
    [
        ("retrieve", lambda *_asked, **_how: Retrieval("unavailable", channels={"all": "unavailable"})),
        ("_lexical", _fails(StorageUnavailableError("down"))),
        ("_lexical", _fails(StorageRefusedError("QUERY_REFUSED"))),
    ],
)
def test_a_pack_made_without_the_index_or_without_one_of_its_searches_voids_the_run(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, part: str, answer: Any
) -> None:
    monkeypatch.setattr(Retriever, part, answer)
    with pytest.raises(RuntimeError, match="verdict INVALID, an answer from every tool on 3 questions"):
        _run(manifest, "--practice")
    assert [row["did not answer"] for row in _attempts(manifest)[0]["practice"]["rows"]] == [["SEARCH", "the pack"]] * 3


def test_a_quote_from_a_file_that_may_not_be_read_is_not_sound(stack: Two) -> None:
    (stack.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
    rows = m7_map_free.Rows(stack.root)
    assert rows.wrong([Call("SEARCH", '"SECRET"', ".env:1: SECRET=1")], None) == ["denied: a row of SEARCH"]
    listing = "Scope: . as the file policy admits it, 2 entries. Excluded files are not shown.\nsrc/ (3 files)\n.env"
    assert rows.wrong([Call("LIST", ".", listing)], None) == ["denied: a row of LIST"]


# --- the command and the opening ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("options", [("--sealed",), ("--once",), ("--practice", "--once"), ()])
def test_the_sealed_questions_are_asked_for_in_full_or_not_at_all(manifest: Path, options: Sequence[str]) -> None:
    with pytest.raises(SystemExit):
        _run(manifest, *options)
    assert _attempts(manifest) == []


@pytest.fixture
def key_reads(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What stood on disk each time a sealed set was read."""
    real, reads = m7_map_free.load_keys, []

    def load(path: Path, *of: str) -> list[Key]:
        if path.name.startswith("cp1"):
            reads.append(_attempts(manifest)[-1])
        return real(path, *of)

    monkeypatch.setattr(m7_map_free, "load_keys", load)
    return reads


def test_the_opening_is_on_disk_before_a_sealed_question_is_read_and_happens_once(
    manifest: Path, key_reads: list[dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(manifest, *SEALED) in (0, 1)
    assert len(key_reads) == 2 and all(read["opened"] and "result" not in read and read["practice"] for read in key_reads)
    [attempt] = _attempts(manifest)
    assert (attempt["state"], [row["id"] for row in attempt["result"]["rows"]]) == ("complete", ["q-11", "q-10"])
    assert [row["map"]["shown"] for row in attempt["result"]["rows"]] == [[True, True]] * 2  # who imports it, and that no test does
    assert not any(mark.with_name(f"{mark.name}.{os.getpid()}.partial").exists() for mark in _marks(manifest))
    told = manifest.with_name("free.json").read_text(encoding="utf-8") + capsys.readouterr().out
    assert "Question 1" not in told and PRICING not in told
    marks = {mark: mark.read_text(encoding="utf-8") for mark in _marks(manifest)}
    assert [json.loads(text) for text in marks.values()] == [attempt["id"]] * 2
    for mark in marks:
        mark.unlink()  # the report alone is enough
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _run(manifest, *SEALED)
    assert len(key_reads) == 2 and _attempts(manifest) == [attempt]
    for mark, text in marks.items():
        mark.write_text(text, encoding="utf-8")
    manifest.with_name("free.json").unlink()  # another checkout has no such report, but the sets are the same files
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _run(manifest, *SEALED)
    assert len(key_reads) == 2 and _attempts(manifest) == []


@pytest.mark.parametrize("lasts", [1, 2, 3, 4, 7, 99])
@pytest.mark.parametrize("done", [False, True])
def test_wherever_the_disk_fails_an_opening_is_whole_or_undone_or_told(
    manifest: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, done: bool, lasts: int
) -> None:
    """Each file operation from the last look before the opening fails in turn, and so many on end, all with their work done or none. Where no
    question was read, the disk never says that one was, and a mark that stays holds the id of that attempt and is named in its report."""
    fixed, look, report = m7_map_free.code(), m7_map_free._may_open, manifest.with_name("free.json")
    looks, at, broken = count(), count(), -1
    armed, inside, fired = False, False, list[str]()

    def may_open(*parts: Any) -> list[Path]:
        nonlocal armed
        armed = next(looks) % 2 == 1  # the second look, right before the marks are written
        return look(*parts)

    def breaks(owner: Any, name: str) -> None:
        real = getattr(owner, name)

        def whole(*parts: Any, **how: Any) -> Any:
            nonlocal inside
            inside = True  # reading a file opens it: that is one operation
            try:
                return real(*parts, **how)
            finally:
                inside = False

        def operation(*parts: Any, **how: Any) -> Any:
            if not armed or inside:
                return real(*parts, **how)
            if len(fired) == lasts or (not fired and next(at) != broken):
                return whole(*parts, **how)
            fired.append(name)
            if done:
                whole(*parts, **how)
            if name == "exists":
                return False  # as a look that failed is told
            raise OSError(f"fault {len(fired)}")

        monkeypatch.setattr(owner, name, operation)

    def load(entry: Path, *of: str) -> list[Key]:
        nonlocal armed
        armed = armed and not entry.name.startswith("cp1")  # what comes after the opening is not looked at here
        return read(entry, *of)

    read = m7_map_free.load_keys
    monkeypatch.setattr(m7_map_free, "load_keys", load)
    monkeypatch.setattr(m7_map_free, "_may_open", may_open)
    for module in (m7_map_free, m7_evaluate):
        monkeypatch.setattr(module, "code", lambda: fixed)
    monkeypatch.setattr(m7_map_free, "_unfit", lambda _result: [])
    monkeypatch.setattr(m7_map_free.Desk, "compare", lambda *_parts: {"verdict": "PASS", "missing": [], "rows": []})
    for name in ("open", "read_text", "exists", "mkdir", "unlink"):
        breaks(Path, name)
    for name in ("fsync", "replace", "link"):
        breaks(os, name)
    wrong, places, spent = [], [], 0
    for place in count():
        report.write_text(json.dumps({"attempts": [{"id": "earlier", "phase": "cp1", "state": "failed"}]}), encoding="utf-8")
        looks, at, broken = count(), count(), place
        fired.clear()
        key_reads.clear()
        try:
            ended = f"returned {_run(manifest, *SEALED)}"
        except OSError as error:
            ended = str(error)
        armed = False
        if not fired:
            break
        places.append(fired[0])
        attempt, left = _attempts(manifest)[-1], _marks(manifest)
        both = [row["id"] for row in _attempts(manifest)] == ["earlier", attempt["id"]]
        said = [json.loads(mark.read_text(encoding="utf-8") or "null") for mark in left]
        if key_reads:
            fine = ended == "returned 0" and "opened" in attempt and len(left) == 2
        else:
            named = attempt.get("marks not settled", [])  # one that could not be looked at is named too
            stops = (number for number, name in enumerate(fired, 1) if name not in ("exists", "unlink"))  # the others stop nothing
            fine = "opened" not in attempt and (lasts > 2 or not left and not named)
            if (done, lasts, fired[0]) == (True, 99, "replace") and "opened" in attempt:
                spent += 1  # the rename was made and said that it failed, and no write followed: the set counts as opened
                with pytest.raises(m7_evaluate.Refused, match="already opened"):
                    _run(manifest, *SEALED)
                fine = key_reads == []
            elif attempt["state"] == "failed":
                fine = fine and {mark.name for mark in left} <= set(named) and f"fault {next(stops)}" in attempt["error"]
            else:  # the last report was not written either, and the disk failed to the end
                fine = fine and lasts > 2 and ended == f"fault {len(fired)}"
        if not (both and fine) or said != [attempt["id"]] * len(left):
            wrong.append((place, fired[0], ended, sorted(attempt), said))
        for mark in left:
            mark.unlink()
    assert spent == (done and lasts == 99)
    assert ended == "returned 0"  # what is there where nothing fails, after all that was undone or taken away by hand
    assert wrong == [] and len(places) > 15 and {"read_text", "open", "fsync", "replace", "link", "unlink"} <= set(places)


def test_a_set_that_another_run_opened_meanwhile_keeps_its_mark(
    manifest: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    real, another = m7_map_free._may_open, ""

    def late(*parts: Any) -> list[Path]:
        nonlocal another
        marks = real(*parts)
        if _attempts(manifest):  # the second look, right before the marks are written
            marks[1].write_text(another := json.dumps(f"{_attempts(manifest)[-1]['id']}0") + "\n", encoding="utf-8")
        return marks

    monkeypatch.setattr(m7_map_free, "_may_open", late)
    with pytest.raises(FileExistsError):
        _run(manifest, *SEALED)
    assert key_reads == [] and [mark.read_text(encoding="utf-8") for mark in _marks(manifest)] == [another]


def _differs(monkeypatch: pytest.MonkeyPatch, _stack: Two) -> None:
    real, count = m7_map_free.prepare, iter(range(1000))
    monkeypatch.setattr(m7_map_free, "prepare", lambda *parts, **how: replace(real(*parts, **how), text=f"pack {next(count)}"))


def _calls_out(monkeypatch: pytest.MonkeyPatch, _stack: Two) -> None:
    monkeypatch.setattr(m7_map_free, "loopback_only", lambda: nullcontext(["example.invalid"]))


def _unsound(monkeypatch: pytest.MonkeyPatch, _stack: Two) -> None:
    monkeypatch.setattr(m7_map_free.Rows, "wrong", lambda *_parts: ["stale: a row"])


def _page(**change: Any) -> Any:
    def fault(monkeypatch: pytest.MonkeyPatch, _stack: Two) -> None:
        real = ProjectMap.lookup
        monkeypatch.setattr(ProjectMap, "lookup", lambda project, target: replace(real(project, target), **change))

    return fault


def _forgets(monkeypatch: pytest.MonkeyPatch, _stack: Two) -> None:
    real = m7_map_free._kept
    monkeypatch.setattr(m7_map_free, "_kept", lambda calls: (real(calls)[0][1:], real(calls)[1]))


def _no_seed(question: str) -> Any:
    def fault(monkeypatch: pytest.MonkeyPatch, _stack: Two) -> None:
        real = m7_map_free.arms

        def without(prompt: str, run: Any, files: Any, related: Any) -> Any:
            return real(prompt, run, () if question in prompt else files, related)

        monkeypatch.setattr(m7_map_free, "arms", without)

    return fault


def _strange(_monkeypatch: pytest.MonkeyPatch, stack: Two) -> None:
    stack.size = 512.0


def _foreign(_monkeypatch: pytest.MonkeyPatch, stack: Two) -> None:
    stack.own = "p1222-"  # so the container that the manifest names is another plan's


@pytest.mark.parametrize(
    ("fault", "says"),
    [
        (_differs, "cannot be compared"),
        (_unsound, "cannot be compared"),
        (_page(late=True), "cannot be compared: 3 late"),
        (_page(withheld=1), "cannot be compared: 3 with rows left out"),
        (_page(state="unknown"), "cannot be compared: 0 of 3 ready"),
        (_page(state="late", late=True), "cannot be compared: 0 of 3 ready, 3 late"),
        (_no_seed("Question"), "cannot be compared: no question of optimus asked the map, no question of hadoop asked the map"),
        (_no_seed("Question 1."), "cannot be compared: no question of hadoop asked the map"),
        (_calls_out, "tried to reach another machine"),
        (_strange, "not this plan's own"),
        (_foreign, "not this plan's own"),
    ],
)
def test_nothing_is_opened_unless_the_practice_run_was_sound(
    manifest: Path, stack: Two, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch, fault: Any, says: str
) -> None:
    with monkeypatch.context() as patched:
        fault(patched, stack)
        with pytest.raises(RuntimeError, match=says):
            _run(manifest, *SEALED)
    [attempt] = _attempts(manifest)
    assert attempt["state"] == "failed" and says in attempt["error"] and "opened" not in attempt
    assert key_reads == []
    stack.size, stack.own = 4096.0, "p1223-"
    assert _run(manifest, *SEALED) in (0, 1)  # nothing was opened, so the one opening is still there
    assert len(key_reads) == 2


def test_what_the_settled_rules_may_cost_a_question_is_counted_and_stops_nothing(
    manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forgets(monkeypatch, stack)  # four full results are more than a turn keeps
    _no_seed("Question 5.")(monkeypatch, stack)  # no path in the question or the results: today's fourth call stays
    assert _run(manifest, "--practice") in (0, 1)
    result = _attempts(manifest)[0]["result"]
    assert result["pages"] == {"questions": 3, "asked": 2, "ready": 2, "late": 0, "with rows left out": 0, "all results kept": 0}
    assert result["rows"][2]["map"]["tools"] == result["rows"][2]["today"]["tools"]


def test_a_fault_after_the_opening_uses_it_up_and_is_told_without_the_question(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    real = m7_map_free.ask

    def broken(key: Key, *parts: Any, **how: Any) -> Any:
        if key.target == PRICING:
            raise RuntimeError(key.question)
        return real(key, *parts, **how)

    with monkeypatch.context() as patched:
        patched.setattr(m7_map_free, "ask", broken)
        with pytest.raises(m7_evaluate.Refused, match="after the opening: RuntimeError in ") as caught:
            _run(manifest, *SEALED)
    [attempt] = _attempts(manifest)
    assert attempt["state"] == "failed" and attempt["opened"] and "Question" not in attempt["error"]
    assert [mark.name for mark in _marks(manifest)] == ["cp1-hadoop.json.opened", "cp1-optimus.json.opened"]
    said = "".join(traceback.format_exception(caught.value)) + "".join(capfd.readouterr())  # what the command would leave on the screen
    assert "Question" not in said and PRICING not in said
    with pytest.raises(m7_evaluate.Refused, match="already opened"):
        _run(manifest, *SEALED)


@pytest.mark.parametrize(
    "change",
    [
        {"state": "failed"},
        {"result": {"verdict": "MISS", "machine": MACHINE}},
        {"result": {"verdict": "INVALID"}},
        {"result": {"verdict": "PASS"}},  # it does not say where it ran
        {"result": {"verdict": "PASS", "machine": {**MACHINE, "system": "Linux-6.6.87.2-microsoft-standard-WSL2-x86_64"}}},
        {"result": {"verdict": "PASS", "machine": {**MACHINE, "python": "3.15.0"}}},
        {"result": {"verdict": "PASS", "machine": {**MACHINE, "python": "3.140.0"}}},
        {"code": {"src": "hex:0"}},
        {"tree": {"root": "hadoop", "revision": "git:1"}},
    ],
)
def test_without_a_passed_timing_run_of_this_code_nothing_is_opened(
    manifest: Path, key_reads: list[dict[str, Any]], change: dict[str, Any]
) -> None:
    _timed(manifest, **change)
    with pytest.raises(m7_evaluate.Refused, match="no timing run of this code"):
        _run(manifest, *SEALED)
    manifest.with_name("scale.json").unlink()
    with pytest.raises(m7_evaluate.Refused, match="no timing run of this code"):
        _run(manifest, *SEALED)
    assert _attempts(manifest) == [] and key_reads == []
    assert _run(manifest, "--practice") == 0  # the practice questions need none


@pytest.mark.parametrize(
    "other",
    [
        {"state": "started", "result": {}},  # it died
        {"state": "failed", "result": {}},
        {"state": "failed"},  # after its verdict
        {"tree": {"root": "another", "revision": "git:0"}},
        {"result": {"verdict": "INVALID"}},
        {"result": {"verdict": "MISS", "machine": MACHINE}},
    ],
)
def test_a_pass_does_not_take_back_a_run_before_it_that_did_not(
    manifest: Path, key_reads: list[dict[str, Any]], other: dict[str, Any]
) -> None:
    """The operator has to have seen it, and names it in what is released."""
    _timed(manifest, {**other, "id": "one"})
    with pytest.raises(m7_evaluate.Refused, match=r"did not pass, and .* \['one'\]"):
        _run(manifest, *SEALED)
    assert _attempts(manifest) == [] and key_reads == []
    _timed(manifest, {**other, "id": "seen"}, {**other, "id": "of other code", "code": {"src": "hex:0"}}, {"id": "another pass"})
    assert _run(manifest, *SEALED) == 0


def test_an_earlier_run_is_not_overlooked_where_a_file_is_saved_during_the_look(
    manifest: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The code of now is looked at once. Whatever is read after that is another file."""
    _timed(manifest, {"result": {"verdict": "INVALID"}, "id": "one"})
    monkeypatch.setattr(m7_map_free, "code", lambda: {"src": "hex:0"})
    with pytest.raises(m7_evaluate.Refused, match=r"did not pass, and .* \['one'\]"):
        _run(manifest, *SEALED)
    assert _attempts(manifest) == [] and key_reads == []


def test_code_that_was_changed_and_put_back_since_the_start_opens_nothing(
    manifest: Path, key_reads: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """What this process loaded meanwhile may be the changed file, though every digest is right again."""
    times = iter([1])
    monkeypatch.setattr(m7_map_free, "last_saved", lambda: next(times, 2))
    with pytest.raises(RuntimeError, match="saved since this run began"):
        _run(manifest, *SEALED)
    [attempt] = _attempts(manifest)
    assert attempt["state"] == "failed" and "opened" not in attempt and key_reads == [] and _marks(manifest) == []


@pytest.mark.parametrize("options", [("--practice",), SEALED])
def test_no_comparison_begins_on_code_that_was_just_saved(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, options: tuple[str, ...]
) -> None:
    monkeypatch.setattr(m7_map_free, "last_saved", lambda: time.time_ns() - 59 * 10**9)
    monkeypatch.setattr(m7_map_free, "MapStack", Mock(side_effect=AssertionError("a run was about to start")))
    with pytest.raises(m7_evaluate.Refused, match="saved within the last minute"):
        _run(manifest, *options)
    assert _attempts(manifest) == []


@pytest.mark.parametrize(
    "change",
    [
        {"sources": {repo: {"revision": "git:1", "since": None} for repo in m7_map_free.REPOSITORIES}},
        {"sources": {repo: {"revision": "git:0", "since": "2022-02-12"} for repo in m7_map_free.REPOSITORIES}},
        {"stack": {"container": "p1223-index", "volume": "p1223-data", "port": 1, "maxmemory_mb": 8192}},
        {"work_dir": "elsewhere"},
    ],
)
def test_the_release_is_for_the_settings_that_were_frozen(manifest: Path, change: dict[str, Any]) -> None:
    told = json.loads(manifest.read_text(encoding="utf-8")) | change
    manifest.write_text(json.dumps(told), encoding="utf-8")
    with pytest.raises(m7_evaluate.Refused, match="the settings changed after they were frozen"):
        _run(manifest, "--sealed", "--once")
    assert not _marks(manifest)


@pytest.mark.parametrize("release", [None, {"cp1": ["hex:0"], "frozen": "hex:0"}])
def test_without_a_release_of_these_bytes_nothing_runs(manifest: Path, release: Any) -> None:
    told = json.loads(manifest.read_text(encoding="utf-8")) | {"release": release}
    manifest.write_text(json.dumps(told), encoding="utf-8")
    with pytest.raises(m7_evaluate.Refused, match="not released"):
        _run(manifest, *SEALED)
    assert _attempts(manifest) == []


def test_changed_code_that_is_not_committed_runs_nothing(manifest: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_free, "uncommitted", lambda _repository: "tools/plan12_memory/m7_map_free.py")
    with pytest.raises(m7_evaluate.Refused, match="changed since the commit"):
        _run(manifest, "--practice")
    assert _attempts(manifest) == []


def test_a_practice_run_that_reached_out_does_not_count(manifest: Path, stack: Two, monkeypatch: pytest.MonkeyPatch) -> None:
    _calls_out(monkeypatch, stack)
    assert _run(manifest, "--practice") == 0
    assert _attempts(manifest)[0]["result"]["verdict"] == "INVALID"


def test_the_command_prints_the_verdict_without_the_questions_rows_and_ends_by_it(
    manifest: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for verdict, code in (("PASS", 0), ("FAIL", 1), ("INVALID", 1)):
        monkeypatch.setattr(
            m7_map_free, "measure", lambda *_parts, verdict=verdict: {"verdict": verdict, "rows": [{"id": "q-10"}], "second round": {}}
        )
        assert _run(manifest, *SEALED) == code
        assert json.loads(capsys.readouterr().out) == {"verdict": verdict}
