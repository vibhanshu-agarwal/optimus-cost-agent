"""Plan 12.23 CP1: the answer keys, what is wrong with a set of them, how the sealed sets are drawn by lot, and what the harness may print."""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import random
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import fields, replace
from itertools import batched, count, cycle, pairwise, product
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from context_engine import project_facts, project_map
from context_engine.context_pack import assemble_pack
from context_engine.project_map import _RACE, LIMITS, THREAD, Page, ProjectMap, Row, _History, _Map, _Refused
from context_engine.retrieval import Hit, Ranked
from optimus.guardrails.file_policy import FilePolicy, reachable_path
from tests.support import child_tripwire
from tools.plan12_memory import m7_map, m7_map_free, m7_map_scale
from tools.plan12_memory.m7_evaluate import nearest_rank
from tools.plan12_memory.m7_map_compare import Arms, Call, arms, listed
from tools.plan12_memory.m7_map_keys import Fact, Key, Line, Project, check_keys, draw, load_keys, lot, open_project
from tools.plan12_memory.m7_map_scale import Scans
from tools.plan12_memory.m7_map_score import Outcome, Part, families, judge, pack_parts, tool_parts
from tools.plan12_memory.m7_map_shown import named, shown
from tools.plan12_memory.m7_map_workspace import Rules, SavedFolder


def _name(pattern: str, first: str, second: str = "0", third: str = "0") -> str:
    """The first name of this shape whose lot begins with one digit out of each group."""
    return next(
        name for name in (pattern.format(n) for n in count()) if lot(name)[0] in first and lot(name)[1] in second and lot(name)[2] in third
    )


USED = _name("src/shop/cart_{}.py", "456789")  # a target for "what uses it", which the question names by its path
BUILDS = _name("src/shop/order_{}.py", "0123", third="1")  # named by its short name, so a question may ask where it belongs
CHANGED = _name("src/shop/price_{}.py", "abcd")
DECISION = _name("ADR-{:03}", "0123456789abcd", third="02468ace")
FOLDER = "src/shop"
COMMITS = tuple(hashlib.sha1(str(n).encode(), usedforsecurity=False).hexdigest() for n in range(4))


@pytest.fixture(autouse=True)
def _any_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests may run right after a file was saved."""
    monkeypatch.setattr(m7_map_free, "STILL", 0)


def _import(path: str) -> str:
    return f"from shop.{Path(path).stem} import thing"


TEXT = {
    USED: "thing = 1\n",
    CHANGED: "thing = 2\n",
    BUILDS: f"{_import(USED)}\n{_import(CHANGED)}\n",
    "src/web/page_view.py": f"import os\n{_import(USED)}\n",
    "tests/test_cart_view.py": f"import pytest\n    {_import(USED)}\n",
    "docs/guide_book.md": f"# Guide\n\nSee `{BUILDS}`.\n",
    "docs/decisions/README.md": f"| [{DECISION}] | Accepted |\n",
    f"docs/decisions/{DECISION}-prices.md": "# Prices\n\nStatus: Accepted\n",
    "pyproject.toml": 'dependencies = ["httpx>=1"]\n',
}
PROJECT = Project(
    text=TEXT,
    changes={CHANGED: COMMITS[:3]},
    subjects=dict(zip(COMMITS, ("Raise prices (#12)", "Lower prices (#13)", "Merge #14", "Inside #14"), strict=True)),
    source=("src/", ".py"),
    tests=("tests/", ".py"),
)


def _fact(relation: str, start: str, end: str, answer: str = "from", **more: Any) -> dict[str, Any]:
    found = start if answer == "from" else end
    lines = [
        {"path": path, "line": number, "text": line.strip()}
        for path, number, line in ((start, number, line) for number, line in enumerate(TEXT.get(start, "").split("\n"), start=1))
        if "thing" in line and Path(end).stem in line
    ]
    return {
        "relation": relation,
        "from": start,
        "to": end,
        "answer": answer,
        "claim": "A fact.",
        "aliases": [found],
        "also": [],
        "scope": "",
        "proof": lines,
        **more,
    }


def _none(relation: str, target: str) -> dict[str, Any]:
    return _fact("none", relation, target, answer="", aliases=[], proof=[], scope="src and tests")


def _case(kind: str, target: str, question: str, *facts: Mapping[str, Any], **more: Any) -> dict[str, Any]:
    named = int(lot(target)[1], 16) % 2 == 0
    forbidden = [{"claim": "Something false.", "aliases": ["src/web/wrong_page.py"]}]
    base = {"id": f"optimus-s-{kind[0]}-01", "kind": kind, "library": False, "target": target, "named": named, "question": question}
    return {**base, "facts": list(facts), "forbidden": forbidden, **more}


def _reverse() -> dict[str, Any]:
    return _case(
        "reverse",
        USED,
        f"Who uses {USED}, and which test refers to it?",
        _fact("imports", BUILDS, USED),
        _fact("imports", "src/web/page_view.py", USED),
        _fact("tests", "tests/test_cart_view.py", USED),
    )


def _structure() -> dict[str, Any]:
    guide = [{"path": "docs/guide_book.md", "line": 3, "text": f"See `{BUILDS}`."}]
    return _case(
        "structure",
        BUILDS,
        f"What does {Path(BUILDS).name} build on, where does it belong and what describes it?",
        _fact("imports", BUILDS, USED, "to"),
        _fact("imports", BUILDS, CHANGED, "to"),
        _fact("member", BUILDS, FOLDER, "to", aliases=["src.shop"]),
        _fact("names", "docs/guide_book.md", BUILDS, aliases=["guide_book.md"], proof=guide),
    )


def _history() -> dict[str, Any]:
    return _case(
        "history",
        CHANGED,
        f"What were the last two changes to {CHANGED}, and for which issue was the newest?",
        _fact("commit", COMMITS[0], CHANGED, aliases=[COMMITS[0][:7]]),
        _fact("commit", COMMITS[2], CHANGED, aliases=[COMMITS[2][:7]], also=[COMMITS[3]]),
        _fact("refers", COMMITS[0], "#12", "to", proof=[]),
    )


def _decision() -> dict[str, Any]:
    proof = [{"path": "docs/decisions/README.md", "line": 1, "text": f"| [{DECISION}] | Accepted |"}]
    return _case(
        "history",
        DECISION,
        f"Does {DECISION} still hold, and did anything replace it?",
        _fact("status", DECISION, "Accepted", "to", proof=proof),
        _none("replaces", DECISION),
    )


def _library() -> dict[str, Any]:
    target = _name("dep:httpx{}", "0123456789abcd")
    proof = [{"path": "pyproject.toml", "line": 1, "text": 'dependencies = ["httpx>=1"]'}]
    return _case(
        "dependencies",
        target,
        f"Where is {target.removeprefix('dep:')} declared, and is it locked?",
        _fact("declares", "pyproject.toml", target, proof=proof),
        _none("locks", target),
        library=True,
    )


def _folder() -> dict[str, Any]:
    target = next(name for name in ("src/shop used-by", "src/web relies-on"))
    facts = [_fact("depends", "src/web", FOLDER, "from" if target.endswith("used-by") else "to")]
    facts[0]["proof"] = [{"path": "src/web/page_view.py", "line": 2, "text": _import(USED)}]
    return _case(
        "dependencies", target, "Which folders use the shop code, and does the web code get used?", *facts, _none("depends", target)
    )


ALL: dict[str, Callable[[], dict[str, Any]]] = {
    "reverse": _reverse,
    "structure": _structure,
    "history": _history,
    "decision": _decision,
    "library": _library,
}


def _wrong(tmp_path: Path, *cases: Mapping[str, Any], practice: bool = False, project: Project = PROJECT) -> list[str]:
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "snapshot": "0" * 40, "cases": cases}), encoding="utf-8")
    return check_keys(load_keys(path, "optimus"), project, practice=practice)


@pytest.mark.parametrize("name", ALL)
def test_keys_that_are_right_have_nothing_wrong(tmp_path: Path, name: str) -> None:
    assert _wrong(tmp_path, ALL[name]()) == []


def test_keys_about_a_folder_are_checked_by_direction(tmp_path: Path) -> None:
    case = _folder()
    found = [line for line in _wrong(tmp_path, case) if "lot" not in line and "named" not in line and "name" not in line]
    assert found == []
    case["facts"][0]["to"], case["facts"][0]["from"] = case["facts"][0]["from"], case["facts"][0]["to"]
    assert any("does not concern the target" in line for line in _wrong(tmp_path, case))


def _set(where: str, value: Any) -> Callable[[dict[str, Any]], None]:
    def change(case: dict[str, Any]) -> None:
        *way, last = [int(part) if part.isdigit() else part for part in where.split(".")]
        item: Any = case
        for part in way:
            item = item[part]
        item[last] = value

    return change


@pytest.mark.parametrize(
    ("name", "change", "said"),
    [
        ("reverse", _set("kind", "structure"), "lot"),
        ("reverse", _set("target", "src/shop/gone.py"), "no such target"),
        ("reverse", _set("named", False), "named"),
        ("reverse", _set("question", "Who uses the cart?"), "does not name its target"),
        ("reverse", _set("question", f"Who uses {USED}, besides page_view.py?"), "gives away page_view.py"),
        ("reverse", lambda case: case["facts"].__delitem__(slice(1, None)), "1 facts, not 2 to 4"),
        ("reverse", _set("facts.0.relation", "commit"), "a reverse question has no commit fact"),
        ("reverse", _set("facts.0.proof.0.line", 9), "is not that line"),
        ("reverse", _set("facts.0.proof.0.text", "from shop"), "is not that line"),
        ("reverse", _set("facts.0.proof.0.path", "src/web/page_view.py"), "proved outside"),
        ("reverse", _set("facts.0.proof", []), "no proof"),
        ("reverse", _set("facts.0.from", "src/web/gone.py"), "no file src/web/gone.py"),
        ("reverse", _set("facts.0.aliases", []), "no alias"),
        ("reverse", _set("facts.0.aliases", ["page_view"]), "does not spell"),
        ("reverse", _set("facts.0.answer", "to"), "does not spell"),
        ("reverse", _set("facts.0.answer", ""), "no answer end"),
        ("reverse", _set("facts.2.from", BUILDS), "is not a test"),
        ("reverse", lambda case: case["facts"].append(case["facts"][0]), "the same fact twice"),
        ("reverse", lambda case: case["forbidden"][0].update(aliases=[BUILDS]), "is also a true one"),
        ("reverse", _set("forbidden", []), "nothing forbidden"),
        ("structure", _set("facts.2.to", "src/web"), "does not belong to"),
        ("history", _set("facts.0.from", COMMITS[3]), "is no change of"),
        ("history", _set("facts.1.also", ["f" * 40]), "unknown commit"),
        ("history", _set("facts.0.aliases", ["1234567"]), "does not spell"),
        ("history", _set("facts.2.to", "#99"), "does not mention"),
        ("decision", _set("facts.0.to", "Superseded"), "does not say"),
        ("decision", _set("facts.1.scope", ""), "no scope"),
        ("decision", _set("facts.1.aliases", ["nothing"]), "must be empty"),
        ("library", _set("library", False), "library"),
    ],
)
def test_keys_that_are_wrong_are_named(tmp_path: Path, name: str, change: Callable[[dict[str, Any]], None], said: str) -> None:
    case = ALL[name]()
    change(case)
    wrong = _wrong(tmp_path, case)
    assert any(said in line for line in wrong), wrong
    assert all(line.startswith(case["id"] + ": ") for line in wrong)


def test_keys_may_name_a_folder_whose_name_begins_the_target(tmp_path: Path) -> None:
    case = _reverse()
    case["facts"][0]["aliases"].append("src/shop")  # it starts the target's path, which the question gives
    assert not any("gives away" in line for line in _wrong(tmp_path, case))


def test_keys_may_spell_an_issue_as_its_link_ends(tmp_path: Path) -> None:
    case = _history()
    case["facts"][2]["aliases"] = ["#12", "issues/12"]
    assert _wrong(tmp_path, case) == []


def test_keys_may_say_that_nothing_describes_a_file(tmp_path: Path) -> None:
    case = _structure()
    case["facts"][3] = _none("names", BUILDS)
    assert _wrong(tmp_path, case) == []


def test_keys_may_name_a_file_by_a_type_it_defines(tmp_path: Path) -> None:
    case = _structure()
    case["question"] = "What does OrderDesk build on, where does it belong and what describes it?"
    assert any("does not name its target" in line for line in _wrong(tmp_path, case))
    project = replace(PROJECT, text={**TEXT, BUILDS: TEXT[BUILDS] + "class OrderDesk(Desk):\n    pass\n"})
    assert _wrong(tmp_path, case, project=project) == []


def test_keys_read_a_status_and_an_issue_through_their_links(tmp_path: Path) -> None:
    index = "docs/decisions/README.md"
    text = f"| [{DECISION}] | Accepted by [ADR-900](ADR-900-x.md), in part; [SHOP-12](https://example.invalid/12), also called T-7 |"
    case = _decision()
    case["facts"][0].update(
        to="Accepted by ADR-900, in part", aliases=["Accepted by ADR-900"], proof=[{"path": index, "line": 1, "text": text}]
    )
    case["facts"].append(
        _fact("refers", index, "SHOP-12", "to", aliases=["SHOP-12", "T-7"], proof=[{"path": index, "line": 1, "text": text}])
    )
    assert _wrong(tmp_path, case, project=replace(PROJECT, text={**TEXT, index: text + "\n"})) == []


def test_keys_do_not_ask_where_a_file_belongs_and_give_its_path(tmp_path: Path) -> None:
    case = _structure()
    case["question"] = f"Where does {BUILDS} belong, and what does it build on?"
    assert any("gives away src/shop" in line for line in _wrong(tmp_path, case))


def test_keys_whose_question_only_describes_the_target_do_not_name_it(tmp_path: Path) -> None:
    odd = _name("src/shop/cart_{}.py", "456789", second="1")
    TEXT_ODD = {**TEXT, odd: "thing = 3\n"}
    case = _reverse()
    case.update(target=odd, named=False, question=f"Who uses {Path(odd).name}?")
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "snapshot": "0" * 40, "cases": [case]}), encoding="utf-8")
    project = Project(TEXT_ODD, PROJECT.changes, PROJECT.subjects, PROJECT.source, PROJECT.tests)
    assert any("names its target" in line for line in check_keys(load_keys(path, "optimus"), project))


def test_keys_for_practice_come_from_their_own_share(tmp_path: Path) -> None:
    assert any("lot" in line for line in _wrong(tmp_path, _reverse(), practice=True))


def test_keys_of_one_set_share_no_id_no_commit_and_no_answer(tmp_path: Path) -> None:
    wrong = _wrong(tmp_path, _history(), _history())
    assert {"two questions have this id", "another question asks for the same facts"} <= {line.split(": ", 1)[1] for line in wrong}
    assert any("answers two questions" in line for line in wrong)


def test_keys_are_taken_in_the_order_of_their_lots(tmp_path: Path) -> None:
    names = sorted((_name("src/shop/cart_{}.py", digit) for digit in "456"), key=lot)
    cases = [{**_reverse(), "id": f"optimus-s-r-0{n}", "target": name} for n, name in enumerate(reversed(names), start=1)]
    assert any("order" in line for line in _wrong(tmp_path, *cases))
    assert not any("order" in line for line in _wrong(tmp_path, *reversed(cases)))


def _drawn(tmp_path: Path, folders: int = 14, libraries: int = 4) -> list[Any]:
    cases = [
        {**_reverse(), "id": f"optimus-s-{kind[0]}-{n:02}", "kind": kind, "target": f"{kind}/{n}"}
        for kind in ("structure", "reverse", "history")
        for n in range(18)
    ]
    cases += [{**_reverse(), "id": f"optimus-s-d-{n:02}", "kind": "dependencies", "target": f"folder/{n} used-by"} for n in range(folders)]
    cases += [
        {**_reverse(), "id": f"optimus-s-d-{n + 50}", "kind": "dependencies", "library": True, "target": f"dep:{n}"}
        for n in range(libraries)
    ]
    path = tmp_path / "all.json"
    path.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "snapshot": "0" * 40, "cases": cases}), encoding="utf-8")
    return load_keys(path, "optimus")


def test_keys_are_drawn_by_lot_and_nobody_chooses(tmp_path: Path) -> None:
    keys = _drawn(tmp_path)
    struck = {"optimus-s-r-03"}
    cp1, cp3, short = draw(keys, struck)
    assert short == []
    kinds = ("structure", "reverse", "dependencies", "history")
    assert [sum(key.kind == kind for key in cp1) for kind in kinds] == [10] * 4
    assert [sum(key.kind == kind for key in cp3) for kind in kinds] == [4] * 4
    assert not any(key.library for key in cp1)
    assert sum(key.library for key in cp3) == 2
    assert not {key.id for key in cp1} & {key.id for key in cp3}
    assert struck.isdisjoint({key.id for key in (*cp1, *cp3)})
    order = sorted(
        (key for key in keys if key.kind == "reverse" and key.id not in struck),
        key=lambda key: hashlib.sha256(f"1223:set:{key.target}".encode()).hexdigest(),
    )
    assert {key.id for key in cp1 if key.kind == "reverse"} == {key.id for key in order[:10]}
    assert {key.id for key in cp3 if key.kind == "reverse"} == {key.id for key in order[10:14]}


def test_keys_that_run_short_fill_the_free_test_first_and_say_so(tmp_path: Path) -> None:
    cp1, cp3, short = draw(_drawn(tmp_path, folders=9, libraries=1), set())
    assert sum(key.kind == "dependencies" for key in cp1) == 9
    assert sum(key.kind == "dependencies" for key in cp3) == 1
    assert short == ["optimus dependencies: 9 of 10 for cp1", "optimus dependencies: 1 of 4 for cp3"]


# --- the pinned projects and the command ------------------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    """A project whose last change came in through a merge, and a manifest that pins it."""
    root = tmp_path / "shop"
    (root / "src/shop").mkdir(parents=True)
    _git(root.parent, "init", "-q", "-b", "main", str(root))
    for number, (name, subject) in enumerate((("a.py", "First (#1)"), ("a.py", "Second (#2)"), (".env", "Settings"))):
        (root / "src/shop" / name).write_text(f"VALUE = {number}\n", encoding="utf-8", newline="\n")
        _git(root, "add", "-A")
        _git(root, "commit", "-q", "-m", subject)
    _git(root, "switch", "-q", "-c", "side")
    (root / "src/shop/a.py").write_text("VALUE = 9\n", encoding="utf-8", newline="\n")
    (root / "left_out.py").write_text("no\n", encoding="utf-8", newline="\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "Inside (#3)")
    _git(root, "switch", "-q", "main")
    _git(root, "merge", "-q", "--no-ff", "-m", "Merge the side", "side")
    manifest = {
        "schema": "plan12-memory-m7-map.manifest.v1",
        "work_dir": "work",
        "sources": {
            "optimus": {
                "repository": "shop",
                "revision": "git:" + _git(root, "rev-parse", "HEAD"),
                "paths": ["/src/"],
                "since": None,
                "source": ["src/", ".py"],
                "tests": ["tests/", ".py"],
            }
        },
        "keys": {},
    }
    return tmp_path, root, manifest


def test_keys_are_checked_against_the_pinned_project_alone(repository: tuple[Path, Path, dict[str, Any]]) -> None:
    base, root, manifest = repository
    merge = _git(root, "rev-parse", "HEAD")
    inside = _git(root, "rev-parse", "side")
    (root / "src/shop/a.py").write_text("later = True\n", encoding="utf-8")
    project = open_project(manifest, "optimus", base)
    assert project.text == {"src/shop/a.py": "VALUE = 9\n"}  # neither a secret, nor a file outside the pinned paths, nor a later edit
    assert project.changes["src/shop/a.py"][0] == merge
    assert len(project.changes["src/shop/a.py"]) == 3
    assert project.subjects[inside] == "Inside (#3)"
    assert open_project(manifest, "optimus", base) == project  # the second time reuses the checkout


@pytest.mark.parametrize(
    "change", ["edited", "edited, and Git was told not to look", "one more, that Git ignores", "one less", "another commit"]
)
def test_keys_refuse_a_checkout_that_someone_changed(repository: tuple[Path, Path, dict[str, Any]], change: str) -> None:
    base, _root, manifest = repository
    open_project(manifest, "optimus", base)
    tree = base / "work/trees/optimus"
    if change.startswith("edited"):
        if "not to look" in change:
            _git(tree, "update-index", "--assume-unchanged", "src/shop/a.py")
        (tree / "src/shop/a.py").write_text("changed = True\n", encoding="utf-8")
    elif change == "one less":
        (tree / "src/shop/a.py").unlink()
    elif change == "another commit":
        _git(tree, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "One more to read")
    else:
        (tree / ".git/info/exclude").write_text("*.log\n", encoding="utf-8")
        (tree / "src/shop/a.log").write_text("x\n", encoding="utf-8")
    if "Git" in change:
        assert _git(tree, "status", "--porcelain") == ""  # Git itself finds nothing wrong with it
    with pytest.raises(ValueError, match="is not the pinned tree"):
        open_project(manifest, "optimus", base)


@pytest.mark.parametrize(
    "change",
    [
        ("sparse-checkout", "disable"),
        ("sparse-checkout", "set", "--no-cone", "/src/", "/left_out.py"),
        ("sparse-checkout", "set", "--cone", "src"),
        ("checkout", "--ignore-skip-worktree-bits", "HEAD", "--", "left_out.py"),  # its rules are left alone
    ],
)
def test_keys_refuse_a_checkout_that_holds_other_files_than_its_rules_give(
    repository: tuple[Path, Path, dict[str, Any]], change: tuple[str, ...]
) -> None:
    base, _root, manifest = repository
    open_project(manifest, "optimus", base)
    tree = base / "work/trees/optimus"
    _git(tree, *change)
    assert _git(tree, "status", "--porcelain") == ""  # Git itself finds nothing wrong with it
    with pytest.raises(ValueError, match="is not the pinned tree"):
        open_project(manifest, "optimus", base)


def test_the_command_prints_counts_and_never_a_question(
    repository: tuple[Path, Path, dict[str, Any]], capsys: pytest.CaptureFixture[str]
) -> None:
    base, _root, manifest = repository
    keys = base / "sealed.json"
    keys.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "snapshot": "0" * 40, "cases": [_reverse()]}), encoding="utf-8")
    digest = "hex:" + hashlib.sha256(keys.read_bytes()).hexdigest()
    manifest["keys"] = {"cp1": [{"repo": "optimus", "path": "sealed.json", "sha256": digest}]}
    path = base / "manifest.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    command = ["keys", "--validate-manifest", "--manifest", str(path), "--repository", str(base)]

    assert m7_map.main([*command, "--detail", str(base / "detail.txt")]) == 1
    out = capsys.readouterr().out
    assert "cp1 optimus: 1 questions, digest ok" in out
    assert USED not in out and "Who uses" not in out and "optimus-s-r-01" not in out
    assert "optimus-s-r-01: no such target" in (base / "detail.txt").read_text(encoding="utf-8")

    manifest["keys"]["cp1"][0]["sha256"] = "hex:" + "0" * 64
    path.write_text(json.dumps(manifest), encoding="utf-8")
    assert m7_map.main(command) == 1
    assert "digest DIFFERS" in capsys.readouterr().out


def test_an_objection_the_custodian_accepted_is_counted_apart_and_no_other(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = _structure()
    case["facts"][0]["aliases"] = ["Something else"]
    path = tmp_path / "keys.json"
    _wrong(tmp_path, case)  # writes it
    monkeypatch.setattr(m7_map, "open_project", lambda *_: PROJECT)

    def said(accepted: Mapping[str, int]) -> tuple[list[str], list[str]]:
        entry = {
            "repo": "optimus",
            "path": path.name,
            "sha256": f"hex:{hashlib.sha256(path.read_bytes()).hexdigest()}",
            "accepted": accepted,
        }
        return m7_map.validate({"keys": {"other": [entry]}}, tmp_path)

    assert ["optimus-s-s-01: fact 1: Something else does not spell" in line for line in said({})[1]] == [True]
    assert said({"optimus-s-s-01": 1}) == (["other optimus: 1 questions, digest ok, 0 things wrong, 1 accepted by the custodian"], [])
    assert len(said({"optimus-s-s-01": 2})[1]) == 1  # not the number that was accepted
    assert len(said({"optimus-s-s-02": 1})[1]) == 1


def test_the_command_draws_the_sealed_sets_and_prints_only_digests(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    received = json.loads(_drawn(tmp_path) and (tmp_path / "all.json").read_text(encoding="utf-8"))
    custody = tmp_path / "custody"
    custody.mkdir()
    for session, kinds in (("a", ("structure", "history")), ("b", ("reverse", "dependencies"))):
        cases = [case for case in received["cases"] if case["kind"] in kinds]
        (custody / f"optimus-{session}.json").write_text(json.dumps({**received, "cases": cases}), encoding="utf-8")
    (custody / "struck.json").write_text('["optimus-s-r-03"]', encoding="utf-8")

    assert m7_map.main(["keys", "--draw", str(custody)]) == 0
    out = capsys.readouterr().out
    for name, size in (("cp1", 40), ("cp3", 16)):
        path = custody / f"{name}-optimus.json"
        assert len(load_keys(path, "optimus")) == size
        assert f"{name}-optimus.json: {size} questions, hex:{hashlib.sha256(path.read_bytes()).hexdigest()}" in out
    assert "optimus-s-" not in out and "folder/" not in out
    with pytest.raises(SystemExit):  # a sealed set is written once
        m7_map.main(["keys", "--draw", str(custody)])


# --- the comparison's arithmetic --------------------------------------------------------------------------------------------


def _outcomes(before: float, after: float, *, repo: str = "optimus", number: int = 40, first: int = 0) -> list[Outcome]:
    """Questions of ten facts each, all alike."""
    shown = [tuple(n < share * 10 for n in range(10)) for share in (before, after)]
    return [Outcome(f"{repo}-{n}", repo, "reverse", f"{repo}-{n}", *shown) for n in range(first, first + number)]


def _judged(*outcomes: Outcome, unsafe: int = 0) -> tuple[str, dict[str, bool]]:
    result = judge(outcomes, unsafe=["a row"] * unsafe, wanted={"optimus": 40, "hadoop": 40})
    return result["verdict"], {name: gate["passes"] for name, gate in result["gates"].items()}


def test_the_comparison_passes_on_a_clear_gain_in_both_projects() -> None:
    verdict, gates = _judged(*_outcomes(0.3, 0.5), *_outcomes(0.3, 0.4, repo="hadoop"))
    assert verdict == "PASS"
    assert gates == {"gain": True, "lower bound": True, "optimus not down": True, "hadoop not down": True, "unsafe rows": True}


@pytest.mark.parametrize(
    ("optimus", "hadoop", "unsafe", "failed"),
    [
        ((0.3, 0.3), (0.3, 0.3), 0, {"gain", "lower bound"}),
        ((0.3, 0.6), (0.3, 0.2), 0, {"hadoop not down"}),
        ((0.3, 0.5), (0.3, 0.5), 1, {"unsafe rows"}),
    ],
)
def test_the_comparison_fails_on_any_one_mark(
    optimus: tuple[float, float], hadoop: tuple[float, float], unsafe: int, failed: set[str]
) -> None:
    verdict, gates = _judged(*_outcomes(*optimus), *_outcomes(*hadoop, repo="hadoop"), unsafe=unsafe)
    assert verdict == "MISS"
    assert {name for name, passes in gates.items() if not passes} == failed


def test_the_comparison_needs_a_gain_that_more_than_a_few_questions_carry() -> None:
    one_family = [Outcome(f"o{n}", "optimus", "reverse", "same", (False,) * 4, (True,) * 4) for n in range(6)]
    rest = _outcomes(0.5, 0.5, number=34)
    verdict, gates = _judged(*one_family, *rest, *_outcomes(0.5, 0.5, repo="hadoop"))
    assert gates["gain"] and not gates["lower bound"]
    assert verdict == "MISS"


def test_the_comparison_with_a_question_missing_says_nothing() -> None:
    verdict, _gates = _judged(*_outcomes(0.3, 0.6, number=39), *_outcomes(0.3, 0.6, repo="hadoop"))
    assert verdict == "INCONCLUSIVE"


def test_questions_that_share_evidence_are_one_family(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    lone = {**_library(), "id": "optimus-s-d-09"}
    shares_a_line = {**_reverse(), "id": "optimus-s-r-02", "facts": _reverse()["facts"][:2]}
    cases = [_reverse(), shares_a_line, _structure(), lone]  # the structure question rests on a line of the first
    path.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "snapshot": "0" * 40, "cases": cases}), encoding="utf-8")
    found = families(load_keys(path, "optimus"))
    assert len({found["optimus-s-r-01"], found["optimus-s-r-02"], found["optimus-s-s-01"]}) == 1
    assert found["optimus-s-d-09"] != found["optimus-s-r-01"]


def test_questions_that_rest_on_one_commit_are_one_family_whichever_id_they_give(tmp_path: Path) -> None:
    def key(name: str, relation: str, start: str, *also: str, repo: str = "optimus") -> Key:
        fact = Fact(relation, start, f"src/{name}.py", "from", (), also, "", ())
        return Key(repo, name, "history", False, "", False, "", (fact,), (), {})

    one, two, three, four = COMMITS
    keys = [
        key("a", "commit", one, two),
        key("b", "commit", three, two),  # the same change inside two merges
        key("c", "refers", three),
        key("d", "commit", four),
        key("e", "refers", "docs/a.md"),
        key("f", "refers", "docs/a.md"),  # one document may name many things
        key("g", "commit", one, repo="hadoop"),
    ]
    assert families(keys) == {"a": "a", "b": "a", "c": "a", "d": "d", "e": "e", "f": "f", "g": "g"}


@pytest.mark.parametrize(
    ("tool", "argument", "line", "part"),
    [
        ("SEARCH", "carts", "src/a b.py:3-9 Cart.add: def add(self, item)", Part("src/a b.py", 3, 9, "Cart.add: def add(self, item)")),
        ("SEARCH", '"add"', "src/cart.py:4: self.add(item): x", Part("src/cart.py", 4, 4, "self.add(item): x")),
        ("SYMBOLS", "Cart", "src/cart.py:1-9 Cart: class Cart", Part("src/cart.py", 1, 9, "Cart: class Cart")),
        ("OUTLINE", "src/cart.py", "3-9 Cart.add: def add(self, item)", Part("src/cart.py", 3, 9, "Cart.add: def add(self, item)")),
    ],
)
def test_a_tool_result_shows_the_lines_it_quotes(tool: str, argument: str, line: str, part: Part) -> None:
    text = "\n".join(("Scope: read 3 of 4 admitted files now.", line, "2 results were left out because their files changed."))
    assert tool_parts(tool, argument, text) == (part,)


def test_a_pack_shows_whole_files_entries_and_excerpts_by_their_lines() -> None:
    files = {"a.py": b"import b\n\nclass A:\n    x = 1\n", "docs/n.md": b"# Notes\n\n--- not a file ---\nend\n"}
    hits = [
        Hit(
            id="1",
            kind="symbol",
            path="a.py",
            file_hash=hashlib.sha256(files["a.py"]).hexdigest(),
            symbol="A",
            signature="class A",
            start_line=3,
            end_line=4,
        )
    ]
    ranked = [Ranked(hit, 1.0, {"lexical": 1}) for hit in hits]
    pack = assemble_pack(required=["docs/n.md"], ranked=ranked, read=files.get, estimate=len, budget_tokens=4000)
    assert set(pack_parts(pack.text)) == {
        Part("docs/n.md", 1, 5, "# Notes\n\n--- not a file ---\nend\n"),
        Part("a.py", 3, 4, "A: class A"),
        Part("a.py", 3, 4, "class A:\n    x = 1"),
    }


@pytest.mark.skipif(sys.platform != "win32", reason="asks the Windows kernel")
def test_the_peak_counts_memory_that_was_given_back() -> None:
    before = m7_map_scale.peak_commit()
    held = bytearray(64 * 1024 * 1024)
    del held
    after = m7_map_scale.peak_commit()
    assert before is not None and after is not None
    assert after >= before + 32 * 1024 * 1024 or after >= 64 * 1024 * 1024
    assert m7_map_scale.peak_commit() >= after


# --- the comparison's four calls --------------------------------------------------------------------------------------------

ADMITTED = ("src/shop/cart.py", "src/shop/order.py", "src/web/page.py", "docs/my guide.md")


def _arms(prompt: str, found: Sequence[str] = (), symbols: Sequence[str] = (), listing: str = "") -> tuple[Arms, list[str]]:
    """The calls of both arms where SEARCH finds these files and SYMBOLS those. RELATED gives back what it was asked."""
    asked: list[str] = []

    def run(tool: str, argument: str) -> str:
        asked.append(f"{tool} {argument}")
        if tool == "LIST" and listing:
            return listing
        paths = {"SEARCH": found, "SYMBOLS": symbols}.get(tool, ())
        return "\n".join(["Scope: all.", *(f"{path}:1-9 Thing: class Thing" for path in paths)])

    return arms(prompt, run, ADMITTED, lambda path: Page("ready", f"page of {path}")), asked


def test_both_arms_share_three_calls_and_differ_in_the_fourth() -> None:
    both, asked = _arms("Who uses the cart when paying?", found=("src/shop/order.py", "src/shop/cart.py"))
    assert [(call.tool, call.argument) for call in both.today] == [
        ("SEARCH", "Who uses the cart when paying?"),
        ("OUTLINE", "src/shop/order.py"),
        ("LIST", "src/shop"),
        ("OUTLINE", "src/shop/cart.py"),
    ]
    assert both.map[:3] == both.today[:3]
    assert (both.map[3].tool, both.map[3].argument, both.map[3].text) == ("RELATED", "src/shop/order.py", "page of src/shop/order.py")
    assert both.map[3].page is not None and all(call.page is None for call in both.today)
    assert len(asked) == 4  # nothing is asked twice


@pytest.mark.parametrize(
    ("prompt", "outline", "seed"),
    [
        ("Who uses src/shop/cart.py?", "src/shop/cart.py", "src/shop/cart.py"),  # by its path
        ("Who uses `src/shop/cart.py`, and src/web/page.py?", "src/shop/cart.py", "src/shop/cart.py"),  # the first of two
        ("Who uses cart.py?", "src/shop/cart.py", "src/shop/cart.py"),  # by its name, once a tool has shown where it is
        ("Which folders does src/web rely on?", "src/shop/order.py", "src/web"),  # a folder is a seed, but has no outline
        ("Who uses src/shop/gone.py?", "src/shop/order.py", "src/shop/order.py"),  # no such file: the best that was found
        ("Is `docs/my guide.md` still right?", "docs/my guide.md", "docs/my guide.md"),
    ],
)
def test_the_file_the_question_names_goes_first(prompt: str, outline: str, seed: str) -> None:
    both, _asked = _arms(prompt, found=("src/shop/order.py", "src/shop/cart.py"))
    assert both.today[1].argument == outline
    assert both.map[3].argument == seed


def test_an_identifier_is_looked_up_and_then_the_folder_is_listed() -> None:
    both, _asked = _arms("What extends BaseCart in the shop?", found=("src/shop/order.py",))
    assert [(call.tool, call.argument) for call in both.today[2:]] == [("SYMBOLS", "BaseCart"), ("LIST", "src/shop")]


def test_without_a_file_the_calls_still_happen_and_the_map_has_no_seed() -> None:
    both, _asked = _arms("What is new?", found=("secret/hidden.py",))  # found, but not admitted
    assert [call.tool for call in both.today] == ["SEARCH", "OUTLINE", "LIST", "LIST"]
    assert both.today[1].text == "No file to outline."
    assert both.map == both.today


def test_a_seed_may_come_from_any_shared_call() -> None:
    both, _asked = _arms("What extends BaseCart?", symbols=("src/web/page.py",))
    assert both.map[3].argument == "src/web/page.py"


def test_a_listing_can_lead_to_the_page_as_any_shared_result_does() -> None:
    """The first of the shared calls that printed an admitted file decides, and LIST prints each by its last part."""
    listing = (
        "Scope: src/shop/ as the file policy admits it, 4 entries. Excluded files are not shown.\ncart.py/ (2 files)\nhidden.py\norder.py"
    )
    both, _asked = _arms("What is new in shop?", found=("src/shop/hidden.py",), listing=listing.replace("src/shop/", "."))
    assert both.map == both.today  # at the top there is no such file
    both, _asked = _arms("What extends BaseCart?", listing=listing)
    assert both.map == both.today  # LIST was the fourth call, and only what both arms share leads anywhere
    top = "Scope: . as the file policy admits it, 2 entries. Excluded files are not shown.\nsrc/ (3 files)\nsetup.py"
    asked: list[str] = []

    def related(path: str) -> Page:
        asked.append(path)
        return Page("ready", "")

    arms("What is new?", lambda tool, _argument: top if tool == "LIST" else "", ("setup.py", "src/shop/cart.py"), related)
    assert asked == ["setup.py"]


@pytest.mark.parametrize(
    ("argument", "first"), [("src/a", "src/a/"), ("src/a/", "src/a/"), (" /src\\a ", "src/a/"), (".", ""), ("./", ""), ("", "")]
)
def test_a_listing_names_its_files_from_the_folder_that_was_asked_for(argument: str, first: str) -> None:
    text = "\n".join(
        (
            "Scope: whatever as the file policy admits it, 9 entries. Excluded files are not shown.",
            "deep/ (2 files)",
            "x.py",
            "... odd.py",
            "notes (2 files)",
            "... 3 more entries left out",
            "... 12 more lines left out by the size limit",
        )
    )
    assert listed(Call("LIST", argument, text)) == [f"{first}x.py", f"{first}... odd.py", f"{first}notes (2 files)"]
    assert listed(Call("SEARCH", argument, text)) == [] and listed(Call("LIST", argument, f"Nothing here.\n{text}")) == []


# --- the scale run's instruments --------------------------------------------------------------------------------------------


def test_the_loop_probe_sees_a_thread_that_holds_the_interpreter() -> None:
    held = 0.12

    def work() -> None:
        time.sleep(0.05)
        until = time.perf_counter() + held
        while time.perf_counter() < until:
            sum(range(2_000_000))  # one long call that never lets another thread run

    quiet, late, cut = list[tuple[float, float]](), list[tuple[float, float]](), list[tuple[float, float]]()
    m7_map_scale.loop_delays(lambda: time.sleep(0.2), quiet)
    m7_map_scale.loop_delays(work, late)
    with pytest.raises(ZeroDivisionError):
        m7_map_scale.loop_delays(lambda: time.sleep(0.2) or 1 / 0, cut)
    assert len(quiet) >= 5 and len(cut) >= 5  # what it saw is kept, though the work broke off
    worst = [max(woken - due for due, woken in waits) for waits in (quiet, late)]
    assert worst[1] > worst[0] and worst[1] > 10 * MS


def test_the_stand_in_parses_until_it_is_told_to_stop(tmp_path: Path) -> None:
    (tmp_path / "A.java").write_text("class A {}\n", encoding="utf-8")
    (tmp_path / "B.java").write_text("class B {}\n\nclass C {}\n", encoding="utf-8")
    with m7_map_scale.parsing([tmp_path / "A.java", tmp_path / "B.java"]) as parsed:
        until = time.perf_counter() + 5
        while parsed() < 4 and time.perf_counter() < until:
            time.sleep(0.01)
    done = parsed()
    assert done >= 4  # more than once round
    time.sleep(0.05)
    assert parsed() == done


def test_a_step_of_the_control_lasts_until_the_stand_in_went_round_its_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    workspace, seen = _java(tmp_path), list[int]()
    control = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=False)

    def one_more() -> int:
        seen.append(len(seen))
        return seen[-1]

    control._rounds = one_more
    control._while("refresh", {}, lambda: None)
    assert seen[-1] - seen[0] == 4


def test_only_files_that_were_parsed_while_the_scan_ran_count_beside_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Not those from before the scan had its turn, nor those after its map was there, nor one that may have been begun before it."""
    workspace, done = _java(tmp_path), [0]
    made = _mapped(workspace)
    project = Scans(workspace)
    project.rounds = lambda: done[0]

    def scan(self: ProjectMap) -> None:
        done[0] += 7
        self._map = made
        done[0] += 100
        self._map = made

    monkeypatch.setattr(ProjectMap, "_scan", scan)
    done[0] = 50
    project._scan()
    assert [one.parsed for one in project.published] == [6, 106]
    project.published.clear()
    monkeypatch.setattr(ProjectMap, "_scan", lambda self: setattr(self, "_map", made))
    project._scan()
    assert [one.parsed for one in project.published] == [0]
    project.close()


def test_what_the_stand_in_did_is_told_beside_each_scan_of_a_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The starts have one stand-in and the changes another."""
    scan = ProjectMap._scan

    def slower(self: ProjectMap) -> None:
        time.sleep(0.2)
        scan(self)

    monkeypatch.setattr(ProjectMap, "_scan", slower)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    found = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True).run(1)
    assert found["wrong"] == [] and len(steps := found["starts"] + found["refreshes"]) == 4
    assert min(one["parsed"] for one in steps) >= 4


def test_a_run_whose_stand_in_broke_off_has_no_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "A.java").write_text("class A {}\n", encoding="utf-8")
    tried = threading.Event()

    def broken(_name: str, _data: bytes) -> None:
        tried.set()
        raise ValueError("no")

    monkeypatch.setattr(m7_map_scale, "parse_file", broken)
    with pytest.raises(ValueError, match="no"), m7_map_scale.parsing([tmp_path / "A.java"]):
        assert tried.wait(30)


# --- whether an arm showed a fact -------------------------------------------------------------------------------------------------------

HASH = "4c04818d" * 5
OTHER = "9e8d7c6b" * 5


def _asked(relation: str, start: str, end: str, *proof: Line, also: tuple[str, ...] = (), aliases: tuple[str, ...] = ()) -> Fact:
    return Fact(relation, start, end, "from", aliases, also, "", proof)


def _related(*rows: Row, names: tuple[str, ...] = (), nothing: tuple[str, ...] = (), state: str = "ready", text: str = "") -> list[Call]:
    return [Call("RELATED", "", text, Page(state, text, rows, nothing, names=names))]


X, Y, RECORD = "src/a/x.py", "src/b/y.py", "docs/decisions/ADR-001-carts.md"


@pytest.mark.parametrize(
    ("row", "relation", "start", "end"),
    [
        (Row("imports", X, Y, X, 3), "imports", X, Y),
        (Row("test imports", "tests/test_y.py", Y), "tests", "tests/test_y.py", Y),
        (Row("names", "p/Two.java", "p/One.java"), "imports", "p/Two.java", "p/One.java"),  # Java needs no import there
        (Row("test names", "p/TestOne.java", "p/One.java"), "tests", "p/TestOne.java", "p/One.java"),
        (Row("test imports", "tests/a/test_y.py", "src/b", words=Y), "tests", "tests/a/test_y.py", "src/b"),
        (Row("relies on", "src/a", "src/b", X, 3, Y), "depends", "src/a", "src/b"),
        (Row("relies on", "core", "lib", "core/src/A.java", 3, "lib/src/B.java"), "depends", "core", "lib/src"),  # printed in full
        (Row("used by", "src/a", "src/b", X, 3, Y), "depends", "src/a", "src/b"),
        (Row("used by", "core", "lib", "core/src/A.java", 3, "lib/src/B.java"), "depends", "core/src", "lib"),
        (Row("imports", X, Y), "depends", "src/a", "src/b"),
        (Row("test imports", "tests/a/test_y.py", "src/b", words=Y), "depends", "tests/a", "src/b"),
        (Row("test names", "p/a/TestY.java", "p/b", words="p/b/Y.java"), "depends", "p/a", "p/b"),
        (Row("document", "docs/guide.md", Y), "names", "docs/guide.md", Y),
        (Row("mentions", "docs/guide.md", "ADR-001"), "names", "docs/guide.md", "ADR-001"),
        (Row("mentions", "docs/guide.md", "Plan 12.3"), "refers", "docs/guide.md", "Plan 12.3"),
        (Row("commit", HASH, X, words="Trim the principal (#12)"), "refers", HASH, "#12"),
        (Row("commit", HASH, "ADR-001", words="Carts, as ADR-001 says"), "refers", HASH, "ADR-001"),
        (Row("commit", HASH, X), "commit", HASH, X),
        (Row("commit", HASH, "src/a", also=(X,)), "commit", HASH, "src/a"),
        (Row("status", "ADR-001", RECORD, "docs/README.md", 4, "**Accepted** 2026-01-02"), "status", "ADR-001", "accepted"),
        (Row("status", "ADR-001", X, "docs/README.md", 4, "[Accepted](a.md); ADR-002 later"), "status", "ADR-001", "Accepted"),
        (Row("replaces", "ADR-002", "ADR-001"), "replaces", "ADR-002", "ADR-001"),
        (Row("member", "src/a", X), "member", X, "src/a"),
        (Row("imports", X, Y), "member", Y, "src/b"),
        (Row("relies on", "src/a", "src/b", X, 3, Y), "member", Y, "src/b"),
        (Row("used by", "src/a", "src/b", X, 3, Y), "member", X, "src/a"),
    ],
)
def test_a_row_that_names_both_ends_and_the_relation_shows_a_fact(row: Row, relation: str, start: str, end: str) -> None:
    assert shown(_asked(relation, start, end), _related(row), "")


def test_a_page_may_call_its_subject_by_either_name() -> None:
    """A decision's page is about its record and about the decision."""
    row, names = Row("document", "docs/guide.md", RECORD), (RECORD, "ADR-001")
    fact = _asked("names", "docs/guide.md", "ADR-001")
    assert shown(fact, _related(row, names=names), "") and not shown(fact, _related(row), "")
    assert not shown(_asked("names", "docs/guide.md", "ADR-002"), _related(row, names=names), "")
    assert shown(_asked("member", RECORD, "docs/decisions"), _related(names=names), "")
    assert not shown(_asked("member", X, "src/a"), _related(names=names), "")


@pytest.mark.parametrize(
    ("row", "relation", "start", "end"),
    [
        (Row("imports", Y, X), "imports", X, Y),  # the other way round
        (Row("imports", f"{X}.old", Y), "imports", X, Y),  # another file
        (Row("imports", f"lib/{X}", Y), "imports", X, Y),
        (Row("relies on", "src/a", "src/b/deep", X, 3, "src/b/deep/y.py"), "depends", "src/a", "src/b"),  # a folder below it
        (Row("relies on", "src/a", "src/bb", X, 3, "src/bb/y.py"), "depends", "src/a", "src/b"),
        (Row("relies on", "core", "lib", "core/src/A.java", 3, "lib/B.java"), "depends", "core/src", "lib"),  # where in core is short there
        (Row("used by", "core", "lib", "core/A.java", 3, "lib/src/B.java"), "depends", "core", "lib/src"),
        (Row("relies on", "src/a", "src/b", X, 3, Y), "imports", X, Y),
        (
            Row("test imports", "tests/test_y.py", "src/b", words=Y),
            "tests",
            "tests/test_y.py",
            Y,
        ),  # a folder's page prints only its last part
        (Row("document", "docs/guide.md", "src/b", words=Y), "names", "docs/guide.md", Y),
        (Row("member", "src/a", X), "member", "x.py", "src/a"),
        (Row("test imports", "tests/test_y.py", "src/b", words=Y), "member", Y, "src/b"),
        (Row("names", "p/a/One.java", "p/b/Two.java"), "depends", "p/a", "p/b"),
        (Row("imports", X, Y), "imports", "src/a", "src/b"),  # a folder counts only between modules
        (Row("document", "docs/guide.md", Y), "imports", "docs/guide.md", Y),  # another relation
        (Row("mentions", "docs/guide.md", "#123"), "refers", "docs/guide.md", "#12"),
        (Row("commit", HASH, X, words="Trim (#123)"), "refers", HASH, "#12"),
        (Row("commit", HASH, X, words="Trim … #1"), "refers", OTHER, "#1"),
        (Row("commit", HASH, X, words=f"Repair what {OTHER} broke"), "commit", OTHER, X),
        (
            Row("commit", HASH, "src/a", also=(X,)),
            "commit",
            HASH,
            X,
        ),  # that it changed this file is what the page rests on, not what it says
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Accepted", (RECORD, X), HASH), "commit", HASH, X),
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Accepted", (RECORD, X), HASH), "refers", HASH, "ADR-001"),
        (Row("delivered", "ADR-001", HASH, "docs/b.md", 4), "commit", HASH, "docs/b.md"),
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Proposed"), "status", "ADR-001", "Accepted"),
        (Row("status", "ADR-002", X, "docs/a.md", 3, "Accepted; replaces ADR-001"), "status", "ADR-001", "Accepted"),
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Not Accepted"), "status", "ADR-001", "Accepted"),
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Accepted?"), "status", "ADR-001", "Accepted"),
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Accepted-with-open-items"), "status", "ADR-001", "Accepted"),
        (Row("status", "ADR-001", X, "docs/a.md", 3, "Acceptedly"), "status", "ADR-001", "Accepted"),
        (Row("decision", "ADR-001", X, RECORD), "status", "ADR-001", ""),
        (Row("replaces", "ADR-002", "ADR-001", words="ADR-002 replaces ADR-001, not ADR-000"), "replaces", "ADR-001", "ADR-002"),
        (Row("replaces", "ADR-002", "ADR-001", words="ADR-002 replaces ADR-001, not ADR-000"), "replaces", "ADR-002", "ADR-000"),
        (Row("unclear", "ADR-002", "docs/README.md", "docs/README.md", 5), "replaces", "ADR-002", "ADR-001"),
        (Row("module", X, "a.x"), "names", X, "a.x"),
    ],
)
def test_a_row_that_says_something_else_does_not_show_a_fact(row: Row, relation: str, start: str, end: str) -> None:
    assert not shown(_asked(relation, start, end), _related(row), "")


# What a page must have found nothing of, by the way the question goes and the relation that is missing. It searched all of the project for each.
ABSENT = [
    ("structure", "imports", X, {"imports"}),
    ("structure", "names", X, {"documents"}),
    ("reverse", "imports", X, {"imported by"}),
    ("reverse", "tests", X, {"tests"}),
    ("relies-on", "depends", "src/a relies-on", {"relies on"}),
    ("relies-on", "imports", "src/a relies-on", {"relies on"}),
    ("used-by", "depends", "src/a used-by", {"used by", "tests"}),  # a test that uses it is a user too
    ("used-by", "imports", "src/a used-by", {"used by", "tests"}),
    ("used-by", "tests", "src/a used-by", {"tests"}),
    ("history", "names", X, {"documents"}),
    ("history", "commit", X, {"commits"}),
    ("history", "status", "ADR-001", {"status"}),
    ("history", "replaces", "ADR-001", {"replaces"}),
]
LABELS = tuple(sorted({label for *_asked_for, wanted in ABSENT for label in wanted} | {"decisions", "commits that name it"}))


@pytest.mark.parametrize(("side", "relation", "end", "wanted"), ABSENT)
def test_an_absence_is_shown_only_by_all_that_the_question_spans(side: str, relation: str, end: str, wanted: set[str]) -> None:
    target = end.partition(" ")[0]
    names = (RECORD, target) if target.startswith("ADR") else (target,)

    def holds(nothing: Sequence[str], names: tuple[str, ...] = names, side: str = side, relation: str = relation) -> bool:
        return shown(_asked("none", relation, end), _related(names=names, nothing=tuple(nothing)), "", side)

    assert holds(LABELS) and holds(sorted(wanted))
    assert not any(holds([label for label in LABELS if label != one]) for one in wanted)  # shown with rows, or not known
    assert not holds(LABELS, names=()) and not holds(LABELS, names=(f"{target}x", f"lib/{target}"))
    assert not holds(LABELS, side="") and not holds(LABELS, relation="member")


def test_no_page_can_say_that_nothing_refers_to_something() -> None:
    """A document may refer to a decision by a link, by its number or by its title, and no page looks for all of them."""
    for side in ("history", "structure"):
        fact = _asked("none", "refers", "ADR-001")
        assert not shown(fact, _related(names=(RECORD, "ADR-001"), nothing=LABELS), "", side)


@pytest.mark.parametrize(
    ("relation", "start", "end"),
    [
        ("imports", X, Y),
        ("depends", "src/a", "src/b"),
        ("names", "docs/guide.md", Y),
        ("commit", HASH, X),
        ("refers", HASH, "#12"),
        ("status", "ADR-001", "Accepted"),
        ("replaces", "ADR-002", "ADR-001"),
        ("member", X, "src/a"),
        ("none", "commit", X),
    ],
)
def test_the_text_of_a_page_is_never_read_for_a_fact(relation: str, start: str, end: str) -> None:
    text = "\n".join(
        (
            f"{X} imports {Y} (line 3)",
            f"{X}:2-2 import b.y",
            f"docs/guide.md names {Y} (line 3)",
            f"Commits that changed {X}, newest first:",
            f"{HASH} 2023-10-02 Trim {X} (#12)",
            'docs/README.md:4 lists the status of ADR-001 as "Accepted"',
            "ADR-002 replaces ADR-001",
            f"No commit that changed {X} was found in all 9 commits.",
        )
    )
    fact = _asked(relation, start, end, Line(X, 2, "import b.y"))
    assert not shown(fact, _related(text=text), "", "history")
    assert not shown(fact, [Call("RELATED", X, text)], "", "history")


@pytest.mark.parametrize(
    ("line", "relation", "start", "end"),
    [
        (f"{X} imports {Y}", "imports", X, Y),
        (f"{Y} is imported by {X}", "imports", X, Y),
        (f"{X} imports {Y}", "depends", "src/a", "src/b"),
        ("src/a relies on src/b", "depends", "src/a", "src/b"),
        ("src/b is used by src/a", "depends", "src/a", "src/b"),
        (f"docs/guide.md names {Y}", "names", "docs/guide.md", Y),
        (f"{Y} is named in docs/guide.md", "names", "docs/guide.md", Y),
        ("ADR-002 replaces ADR-001", "replaces", "ADR-002", "ADR-001"),
        ("The status of ADR-001 is Accepted", "status", "ADR-001", "Accepted"),
        (f"{HASH[:9]} changed {X}", "commit", HASH, X),
        (f"{HASH[:9]}, of 2023-10-02, changed {X}", "commit", HASH, X),
        (f"{HASH[:9]} changed {X} and {Y}", "commit", HASH, Y),  # one commit goes with every file of its line
        (f"{HASH[:9]} changed {X}, {OTHER[:9]} changed {Y}", "commit", OTHER, Y),
        (f"{HASH[:9]} did (#12). {OTHER[:9]} did (#13).", "refers", OTHER, "#13"),
        (f"| {HASH[:9]} {X} | {OTHER[:9]} {Y} |", "commit", HASH, X),
        (f"At `{HASH[:9]}`, {X} gains no move", "commit", HASH, X),  # a denial of something else
        (f"{HASH[:9]} (#12) does not change the rule", "refers", HASH, "#12"),
        (f"Read at {HASH[:9]}. Never edit {X}", "commit", HASH, X),
        (f"{HASH[:9]} Never stop a turn for a file (#12)", "refers", HASH, "#12"),  # what the commit is called, not what is said of it
        (f"- {HASH} Do not start without it (#12)", "refers", HASH, "#12"),
        (f"`{HASH[:9]}` is not rewritten, and {X} stays as it left it", "commit", HASH, X),
    ],
)
def test_a_line_that_todays_tools_or_the_pack_print_counts_as_before(line: str, relation: str, start: str, end: str) -> None:
    fact = _asked(relation, start, end)
    row = f"docs/log.md:3-3 {line}"
    assert shown(fact, [Call("SEARCH", "x", row)], "") and shown(fact, [], f"--- docs/log.md:3-3 ---\n{line}")
    if relation not in {"commit", "refers"}:  # a line that doubts or denies says nothing
        for other in (
            f"{row}?",
            f"docs/log.md:3-3 It is not so that {line}",
            f"docs/log.md:3-3 {line}, if at all",
            f"{row}. Never.",
            f"{row}, or isn't it so",
        ):
            assert not shown(fact, [Call("SEARCH", "x", other)], ""), other


@pytest.mark.parametrize(
    ("line", "relation", "start", "end"),
    [
        (f"{X} never imports {Y}", "imports", X, Y),
        (f"{X} doesn't rely, and nothing imports {Y}", "imports", X, Y),
        (f"{HASH[:9]} changed {X}, {OTHER[:9]} changed {Y}", "commit", HASH, Y),
        (f"{HASH[:9]} changed {X}; {OTHER[:9]} changed {Y}", "commit", OTHER, X),
        (f"{HASH[:9]} did (#12). {OTHER[:9]} did (#13).", "refers", HASH, "#13"),
        (f"| {HASH[:9]} {X} | {OTHER[:9]} {Y} |", "commit", OTHER, X),
        (f"{HASH[:6]} changed {X}", "commit", HASH, X),  # six characters
        (f"{HASH[:9]} did not refer to #12", "refers", HASH, "#12"),  # denied of the commit itself
        (f"{HASH[:9]} did not refer to #12; {HASH[:9]} refers to #13", "refers", HASH, "#12"),  # named again, for something else
        (f"{HASH[:9]} did not refer to #12 but {HASH[:12]} refers to #13", "refers", HASH, "#12"),
        (f"{HASH[:9]} refers to #13, and never forget that {HASH[:9]} did not refer to #12", "refers", HASH, "#12"),
        (f"commit `{HASH[:9]}` never touched {X}", "commit", HASH, X),
        (f"{HASH[:9]} doesn't change {X}", "commit", HASH, X),
        (f"{HASH[:9]} did not change {X}, {OTHER[:9]} changed {Y}", "commit", OTHER, X),  # and it is still one of two on its line
        (f"{X} names {Y}", "imports", X, Y),
        (f"docs/guide.md names {Y}", "names", "docs/guide.md", "src/b"),  # a file in it is not the folder
        ("The status of ADR-002 is Accepted", "status", "ADR-001", "Accepted"),
        ('The status of ADR-002 is "Accepted, as ADR-001 was"', "status", "ADR-001", "Accepted"),
        # sentences that only a page of the map prints prove nothing where another file quotes them
        (f"Files of src/b are imported by the tests {X}", "tests", X, "src/b"),
        (f"p/Two.java names, as same-package candidates, {Y}", "imports", "p/Two.java", Y),
        (f"No test that imports {X} was found in the project's 9 Python test files.", "none", "tests", X),
    ],
)
def test_a_line_of_todays_tools_that_says_something_else_does_not_count(line: str, relation: str, start: str, end: str) -> None:
    assert not shown(_asked(relation, start, end), [Call("SEARCH", "x", f"docs/log.md:3-3 {line}")], line, "reverse")


@pytest.mark.parametrize("link", ["; ", ". ", " but ", " and the commit `", " while commit "])
def test_a_commit_that_one_clause_denies_still_counts_in_the_next(link: str) -> None:
    line = [Call("SEARCH", "x", f"docs/log.md:3-3 {HASH[:9]} did not refer to #12{link}{HASH[:9]} refers to #13")]
    assert shown(_asked("refers", HASH, "#13"), line, "") and not shown(_asked("refers", HASH, "#12"), line, "")


def test_only_another_commit_begins_a_clause_after_a_denial() -> None:
    line = [Call("SEARCH", "x", f"docs/log.md:3-3 {HASH[:9]} did not refer to #12 but {OTHER[:9]} refers to #13 and #14")]
    assert shown(_asked("refers", OTHER, "#14"), line, "")
    line = [Call("SEARCH", "x", f"docs/log.md:3-3 #13 came in and {HASH[:9]} did it")]  # nothing is denied here: the line stays whole
    assert shown(_asked("refers", HASH, "#13"), line, "")


def test_a_commit_that_may_stand_for_it_counts_in_what_todays_tools_print() -> None:
    line = [Call("SEARCH", "x", f"docs/log.md:3-3 {OTHER[:9]} changed {X}")]
    assert shown(_asked("commit", HASH, X, also=(OTHER,)), line, "") and not shown(_asked("commit", HASH, X), line, "")


def test_a_commit_goes_only_with_its_own_line() -> None:
    text = f"Commits that changed {X}, newest first:\n{HASH} 2023-10-02 Trim"
    assert not shown(_asked("commit", HASH, X), [Call("SEARCH", "x", text)], text)


def test_a_question_says_which_way_it_goes(tmp_path: Path) -> None:
    path = tmp_path / "keys.json"
    cases = [_folder(), {**_folder(), "id": "x", "target": "src/shop relies-on"}, _reverse(), _library()]
    path.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "cases": cases}), encoding="utf-8")
    assert [key.side for key in load_keys(path, "optimus")] == ["used-by", "relies-on", "reverse", ""]


def test_a_page_of_the_map_quotes_no_lines_of_a_file() -> None:
    """A heading or a subject that looks like a tool's row is the page's own text."""
    line = "src/a/x.py:2-2 import shop.cart"
    assert tool_parts("SEARCH", "shop cart", line) and tool_parts("RELATED", "docs/a.md", line) == ()
    assert not shown(
        _asked("imports", "src/a/x.py", "src/b/y.py", Line("src/a/x.py", 2, "import shop.cart")), [Call("RELATED", "", line)], ""
    )


def test_the_workspace_tells_a_file_it_cannot_read_from_one_it_refuses(tmp_path: Path) -> None:
    _put(tmp_path, "a.py", "x = 1\n")
    _put(tmp_path, ".env", "KEY=1\n")
    (tmp_path / "paper.pdf").write_bytes(b"%PDF\0\0")
    rules = SavedFolder(tmp_path).reader()
    assert (rules.read("paper.pdf", 100), rules.read("a.py", 2), rules.read(".env", 100)) == (None, None, None)
    assert [rules.admits(name) for name in ("paper.pdf", "a.py", ".env", "gone.py", "../a.py")] == [True, True, False, False, False]


def test_the_workspace_judges_a_name_that_no_file_has(tmp_path: Path) -> None:
    (tmp_path / ".gitignore").write_text("dropped/\n", encoding="utf-8")
    rules = SavedFolder(tmp_path).reader()
    told = {name: rules.may_name(name) for name in ("src/gone.py", ".env", "dropped/a.py")}
    assert told == {"src/gone.py": True, ".env": False, "dropped/a.py": False}


def test_the_workspace_says_how_many_folders_it_could_not_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _put(tmp_path, "a.py", "x = 1\n")
    assert SavedFolder(tmp_path).reader().names(lambda: None) == (("a.py",), 0)
    monkeypatch.setattr(FilePolicy, "names", lambda _policy, _check: (("a.py",), 2))
    assert SavedFolder(tmp_path).reader().names(lambda: None) == (("a.py",), 2)


def test_a_listing_shows_the_files_of_its_folder_as_the_map_does() -> None:
    """The tool names the folder once and each file by its last part; the map prints whole paths. A reader learns the same."""
    listed = "Scope: src/a/ as the file policy admits it, 3 entries. Excluded files are not shown.\ndeep/ (2 files)\nx.py\ny.py"
    top = "Scope: . as the file policy admits it, 1 entries. Excluded files are not shown.\nsetup.py"

    def told(path: str, tool: str, text: str) -> bool:
        return shown(_asked("member", path, "src/a"), [Call(tool, "." if text == top else "src/a", text)], "")

    assert told("src/a/x.py", "LIST", listed) and told("src/a/y.py", "LIST", listed) and told("setup.py", "LIST", top)
    assert not told(".setup.py", "LIST", top)
    assert not told("src/a/z.py", "LIST", listed) and not told("src/b/x.py", "LIST", listed) and not told("src/a/deep/x.py", "LIST", listed)
    assert not told("src/a/x.py", "SEARCH", listed)  # only a listing puts them together
    empty = "Nothing the file policy admits is listed under src/a/. Excluded files are not shown here."
    assert not told("src/a/x.py", "LIST", empty)
    assert named(_asked("member", "src/a/x.py", "src/a"), [Call("LIST", "src/a", listed)], "")


def test_a_commit_inside_a_merge_may_stand_for_it() -> None:
    row = Row("commit", HASH, X)
    assert shown(_asked("commit", COMMITS[1], X, also=(HASH,)), _related(row), "")
    assert not shown(_asked("commit", COMMITS[1], X, also=(OTHER,)), _related(row), "")


@pytest.mark.parametrize("arm", ["pack", "tool"])
def test_a_rendered_proof_shows_a_fact_in_either_arm(arm: str) -> None:
    long = "import shop.cart  # " + "x" * 300
    fact = _asked("imports", "src/a/x.py", "src/b/y.py", Line("src/a/x.py", 2, long))
    for text, expected in ((long, True), (long[:200], True), (long[:199], False), ("import other", False)):
        pack = f"--- src/a/x.py:1-2 ---\nimport os\n{text}"
        calls = [Call("SEARCH", '"shop.cart"', f"src/a/x.py:2: {text}")]
        assert shown(fact, calls if arm == "tool" else [], pack if arm == "pack" else "") is expected, text
    assert not shown(fact, [Call("SEARCH", '"shop.cart"', f"src/a/x.py:3: {long}")], "")  # another line
    assert not shown(fact, [Call("SEARCH", '"shop.cart"', f"src/a/z.py:2: {long}")], "")  # another file


def test_a_fact_is_named_wherever_its_answer_stands() -> None:
    fact = _asked("imports", "src/a/x.py", "src/b/y.py", aliases=("x.py", "a.x"))
    assert named(fact, [Call("LIST", "src/a", "src/a/X.PY")], "")
    assert named(fact, [], "see a.x")
    assert not named(fact, [Call("LIST", "src/b", "src/b/y.py")], "")
    assert not named(_asked("none", "tests", "src/a/x.py"), [Call("LIST", "src/a", "src/a/x.py")], "")


# --- the scale run ----------------------------------------------------------------------------------------------------------------------


def _java(root: Path) -> SavedFolder:
    """Twelve types of one package, each imported by one file of another, and three files that import none of them."""
    for number in range(12):
        _put(root, f"a/src/main/java/kit/Tool{number}.java", f"package kit;\npublic class Tool{number} {{}}\n")
        _put(
            root,
            f"a/src/main/java/use/User{number}.java",
            f"package use;\n\nimport kit.Tool{number};\nclass User{number} {{ Tool{number} tool; }}\n",
        )
    for number in range(3):
        _put(root, f"a/src/main/java/free/Free{number}.java", f"// free\npackage free; // here\nclass Free{number} {{}}\n")
    _put(root, "a/src/test/java/use/TestTool0.java", "package use;\nimport kit.Tool0;\nclass TestTool0 {}\n")
    _older(root)
    return SavedFolder(root)


def _mapped(workspace: SavedFolder) -> _Map:
    project = Scans(workspace)
    project._scan()
    project.close()
    assert project._map is not None
    return project._map


def _started(root: Path) -> tuple[m7_map_scale.Schedule, m7_map_scale.Corpus, Scans]:
    """A schedule after its first start, with a map to change."""
    workspace = _java(root)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()
    assert schedule._map is not None
    return schedule, corpus, schedule._map


def _older(root: Path) -> None:
    """A folder that changed just before a scan is listed again by the next lookup. These changed a minute ago."""
    for path in (
        "",
        "a",
        "a/src",
        "a/src/main",
        "a/src/main/java",
        *(f"a/src/main/java/{one}" for one in ("kit", "use", "free")),
        "a/src/test",
    ):
        os.utime(root / path, (time.time() - 60,) * 2)
    for path in ("a/src/test/java", "a/src/test/java/use"):
        os.utime(root / path, (time.time() - 60,) * 2)


def _put(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text, encoding="utf-8", newline="\n")


def _bytes(root: Path) -> dict[str, bytes]:
    return {str(path): path.read_bytes() for path in root.rglob("*.java")}


def test_the_plain_scan_knows_who_imports_a_type(tmp_path: Path) -> None:
    corpus = m7_map_scale.Corpus(_java(tmp_path))
    corpus.scan()
    assert len(corpus.java) == 28
    assert corpus.importers["a/src/main/java/kit/Tool0.java"] == ["a/src/main/java/use/User0.java", "a/src/test/java/use/TestTool0.java"]
    assert corpus.expected("a/src/main/java/kit/Tool0.java") == "a/src/main/java/use/User0.java"
    assert "a/src/main/java/free/Free0.java" not in corpus.importers
    assert corpus.lines == sum(data.count(b"\n") for data in _bytes(tmp_path).values())


def test_the_plain_scan_takes_no_part_of_the_project_for_the_whole(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    _put(tmp_path, "a/src/main/java/use/User0.java", "")  # an empty file was read, and says nothing
    corpus.scan()
    assert corpus.expected("a/src/main/java/kit/Tool0.java") == "a/src/test/java/use/TestTool0.java"
    (tmp_path / "a/src/main/java/use/User0.java").unlink()
    with pytest.raises(OSError, match="could not be read"):
        corpus.scan()
    with monkeypatch.context() as patch:
        names = Rules.names
        patch.setattr(Rules, "names", lambda self, check: (names(self, check)[0], 1))
        with pytest.raises(OSError, match="could not be listed"):
            m7_map_scale.Corpus(workspace)
    _put(tmp_path, "a/src/main/java/use/.gitignore", "*.class\n")
    whole = m7_map_scale.Corpus(workspace).java
    read = FilePolicy._read_ignore_file

    def locked(self: FilePolicy, folder: tuple[str, ...], name: str) -> tuple[str, bytes | None]:
        return ("unavailable", None) if folder[-1:] == ("use",) and name == ".gitignore" else read(self, folder, name)

    monkeypatch.setattr(FilePolicy, "_read_ignore_file", locked)
    assert len(whole) > sum(path.endswith(".java") for path in workspace.reader().names(lambda: None)[0])  # and no folder is reported
    with pytest.raises(OSError, match="could not be listed"):
        m7_map_scale.Corpus(workspace)


@pytest.mark.parametrize("kind", m7_map_scale.CHANGES)
def test_a_change_is_undone_to_the_byte(tmp_path: Path, kind: str) -> None:
    corpus = m7_map_scale.Corpus(_java(tmp_path))
    corpus.scan()
    before = _bytes(tmp_path)
    file, target = next(corpus.changes(kind))
    shown_file, data, gone, back = m7_map_scale.change(corpus, kind, file, target)
    assert corpus.place(shown_file).read_bytes() == data
    text = data.decode()
    assert f"import {corpus.types[target]};" in text and text.index("package ") < text.index("import ")
    assert (gone == file and not corpus.place(file).exists()) if kind == "rename" else gone == ""
    back()
    assert _bytes(tmp_path) == before


def test_the_schedule_measures_the_map_and_its_control_takes_the_same_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    before = _bytes(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.busy.append((0, Page("building", ""), False))
    found = schedule.run(2)
    assert [one["kind"] for one in found["refreshes"]] == ["save", "save", "add importer", "add importer", "rename", "rename"]
    assert all(0 <= one["published_s"][0] <= one["published_s"][1] < 15 for one in found["refreshes"]), found["refreshes"]
    assert all(one["looks"] >= 1 and one["lookup_ms"] > 0 and one["parsed"] >= 0 for one in found["refreshes"])
    assert len(found["starts"]) == 2 and all(
        0 <= one["source_s"][0] <= one["source_s"][1] <= one["history_s"][1] for one in found["starts"]
    )
    assert [one["state"] for one in found["starts"]] == ["ready", "ready"]
    assert found["wrong"] == []
    assert (found["warm"]["lookups"], found["warm"]["with_expected"], found["warm"]["late"]) == (5, 5, 0)
    assert found["warm_beside_the_stand_in"]["lookups"] == 5
    assert all((one["commits"], one["ended"]) == (0, "whole") for one in found["starts"])  # it is no repository
    during = sum(during for _took, _page, during in schedule.busy)
    assert found["busy"]["asked"] == len(schedule.busy) > found["busy"]["lookups"] == during and found["busy"]["worst_ms"] > 0
    assert m7_map_scale._ms(250 * MS + 1) > 250.0  # a time is not rounded before it is held against a mark
    lookups = [found[some]["worst_ms"] for some in ("busy", "warm", "warm_beside_the_stand_in")]
    assert found["slowest_lookup_ms"] == max(*lookups, *(one["lookup_ms"] for one in found["refreshes"]))
    steps = [json.loads(line) for line in capsys.readouterr().out.splitlines()]  # the figures outlive a process that dies
    assert [len(one["starts"]) + len(one["refreshes"]) for one in steps] == [1, 2, 3, 4, 5, 6, 7, 8, 8, 8]
    assert steps[-1] == json.loads(json.dumps(found))
    control = m7_map_scale.Schedule(workspace, corpus, with_map=False).run(2)
    assert len(capsys.readouterr().out.splitlines()) == 8
    assert control["wake"].keys() == found["wake"].keys() == {"start", "refresh"}
    assert all(one["in_scans"]["wakes"] and "at_an_edge" not in one for one in control["wake"].values())  # it is one scan without an end
    assert "warm" not in control
    assert _bytes(tmp_path) == before


def test_the_schedule_says_that_a_start_left_no_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "Scans", lambda workspace: Scans(workspace, limits=replace(LIMITS, files=1)))
    workspace = _java(tmp_path)
    start = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True).start()
    assert (start["state"], start["commits"], start["ended"]) == ("unavailable", 0, "")


@pytest.mark.parametrize("fails", [True, False])
def test_no_step_follows_a_scan_off_the_clock_that_did_not_end_well(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: bool) -> None:
    """The step would be timed beside that scan, or on the map from before it, which answers all the same. Neither is a miss."""
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()
    project, before = schedule._map, _bytes(tmp_path)
    assert project is not None and schedule.warm()["with_expected"] == 5
    if fails:
        monkeypatch.setattr(project, "_scan", Mock(side_effect=OSError("no")))
    else:
        monkeypatch.setattr(project, "wait", lambda _seconds: False)
    schedule.series["warm"] = {}
    with pytest.raises(RuntimeError, match="before the next step"):
        schedule.warm()
    assert project._ended is not None
    project._ended -= 1000.0
    with pytest.raises(RuntimeError, match="before the next step"):
        schedule.change("save", *next(corpus.changes("save")))
    assert schedule.series["warm"] == {} and schedule.refreshes == [] and _bytes(tmp_path) == before
    project.close()


def test_no_change_begins_beside_an_old_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """There a lookup asks for a scan of its own. Here each step leaves an old map."""
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    told, change, ages = schedule.told, m7_map_scale.change, list[float]()

    def long() -> dict[str, Any]:
        assert schedule._map is not None and schedule._map._ended is not None
        schedule._map._ended -= 0.6 * LIMITS.age_seconds  # not yet old, but it would be before the next change is shown
        return told()

    def begins(*parts: Any) -> Any:
        assert schedule._map is not None and schedule._map._ended is not None
        assert schedule._map.made == schedule._map.published == []  # nothing of an earlier step is held in memory, or taken for this one's
        ages.append(schedule._map._clock() - schedule._map._ended)
        return change(*parts)

    monkeypatch.setattr(schedule, "told", long)
    monkeypatch.setattr(m7_map_scale, "change", begins)
    found = schedule.run(2)
    assert found["wrong"] == [] and len(ages) == 2 * len(m7_map_scale.CHANGES) and max(ages) < LIMITS.age_seconds / 2


def test_the_scan_off_the_clock_before_a_change_is_not_timed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schedule, corpus, project = _started(tmp_path)
    settle = schedule._settle
    assert project._ended is not None

    def slowly() -> None:
        time.sleep(PAUSE)
        settle()

    monkeypatch.setattr(schedule, "_settle", slowly)
    project._ended -= 0.6 * LIMITS.age_seconds
    assert schedule.change("save", *next(corpus.changes("save")))["published_s"][1] < PAUSE
    schedule._close()


SECOND, MS = 1_000_000_000, 1_000_000  # in nanoseconds
PAUSE = 2.0  # seconds: far more than a scan of the small project takes


@pytest.mark.parametrize(
    ("due", "woken", "told"),
    [
        (9.0, 9.125, ([], [], [])),
        (9.0, 9.5, ([], [], [(0.0, 0.5)])),  # due before the scan was asked for, so none of its own
        (9.0, 10.5, ([], [], [(0.5, 1.5)])),  # and held up by it
        (9.25, 9.5, ([], [(0.0, 0.25)], [])),  # asked for, and not yet seen to run
        (9.75, 10.5, ([], [(0.5, 0.75)], [])),
        (12.0, 12.25, ([(0.25, 0.25)], [], [])),
        (12.0, 12.0, ([(0.0, 0.0)], [], [])),  # in time, and counted as such
        (19.75, 20.5, ([(0.25, 0.75)], [], [])),
        (20.0, 20.75, ([], [(0.0, 0.75)], [])),  # its last map was not there yet, or it was
        (20.5, 20.625, ([], [], [])),
        (20.5, 21.5, ([], [], [(0.5, 1.0)])),
        (19.75, 21.5, ([(0.75, 1.75)], [], [])),  # two scans, and what lay between them
        (20.25, 21.5, ([], [(0.5, 1.25)], [])),
        (31.0, 42.0, ([(11.0, 11.0)], [], [])),  # this scan still ran when the step broke off
        (42.5, 43.0, ([], [(0.0, 0.5)], [])),  # or had ended by then, and that was not on the list yet
    ],
)
def test_a_wake_that_was_due_in_a_scan_is_late_by_what_lay_inside_it_at_least(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    due: float,
    woken: float,
    told: tuple[list[tuple[float, float]], list[tuple[float, float]], list[tuple[float, float]]],
) -> None:
    schedule, _corpus, project = _started(tmp_path)
    ran = [(9.25, 10.0, 20.0, 20.5), (20.75, 21.0, 30.0, 30.0), (30.5, 30.5, 42.0, math.inf)]
    said: dict[str, Any] = {}

    def broke_off(_work: object, waits: list[tuple[float, float]]) -> None:
        project.ran.extend(m7_map_scale.Ran(*(SECOND * at for at in stamps)) for stamps in ran)
        waits.append((SECOND * due, SECOND * woken))
        raise RuntimeError

    monkeypatch.setattr(m7_map_scale, "loop_delays", broke_off)
    with pytest.raises(RuntimeError):
        schedule._while("refresh", said, lambda: None)
    groups = zip(("in_scans", "at_an_edge", "before_a_scan"), told, strict=True)
    ends = {name: [1000 * end for end in some[0]] for name, some in groups if some}
    more = {name: {"p99_ms": some} if name == "in_scans" else {} for name, some in ends.items()}
    assert schedule.told()["wake"]["refresh"] == {name: {"wakes": 1, "worst_ms": some} | more[name] for name, some in ends.items()}
    assert said == {"wakes": 0}  # two scans had none
    schedule._close()


def test_a_step_says_how_many_wakes_the_scan_had_that_had_the_fewest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    schedule, _corpus, project = _started(tmp_path)
    said, waits = dict[str, Any](), [(due, due) for due in (1, 2, 3, 11, 12, 30)]

    def two(_work: object, told: list[tuple[float, float]]) -> None:
        project.ran.extend([m7_map_scale.Ran(0, 0, 10, 10), m7_map_scale.Ran(0, 10, 20, 20)])
        told.extend(waits)

    monkeypatch.setattr(m7_map_scale, "loop_delays", two)
    schedule._while("refresh", said, lambda: None)
    assert len(project.ran) == 3 and said == {"wakes": 2}  # that of the step before had none, and is none of this one's
    monkeypatch.setattr(m7_map_scale, "loop_delays", lambda _work, told: told.extend(waits))
    schedule._while("refresh", said, lambda: None)
    assert said == {"wakes": 0}  # no scan began
    project.ran[-1].most = float("inf")
    schedule._while("refresh", said, lambda: None)
    assert said == {"wakes": 2}  # one still ran when the step began
    schedule._close()


def _row(since: int, delays: Iterable[int]) -> list[tuple[int, int]]:
    """Waits of a loop, one after the other."""
    waits = []
    for delay in delays:
        waits.append((since, since + delay))
        since += delay + 1
    return waits


ENDLESS = m7_map_scale.Ran(-math.inf, -math.inf, math.inf)


def test_what_is_told_of_the_wakes(tmp_path: Path) -> None:
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    assert schedule.told()["wake"] == {"start": {}, "refresh": {}}
    scan = m7_map_scale.Ran(1 * SECOND, 2 * SECOND, 1000 * SECOND, 1000 * SECOND)
    for _step in range(2):
        schedule.wakes["start"].add([(500 * MS, 1500 * MS), (1750 * MS, 1812 * MS)], [scan])
    edges = {"at_an_edge": {"wakes": 2, "worst_ms": [0.0, 62.0]}, "before_a_scan": {"wakes": 2, "worst_ms": [0.0, 1000.0]}}
    assert schedule.told()["wake"] == {"start": edges, "refresh": {}}  # though the work was not done
    schedule.wakes["start"].add(_row(2 * SECOND, [62 * MS] * 196 + [125 * MS] * 2), [scan])
    in_scans = {"wakes": 198, "p99_ms": [62.0, 125.0], "worst_ms": [125.0, 125.0]}  # two of 200 may be later, and it takes both steps
    assert schedule.told()["wake"]["start"] == {"in_scans": in_scans, **edges}


@pytest.mark.parametrize(
    ("over", "wakes", "scans", "others", "told"),
    [
        (48, 4801, [(0, 40, 9999, 9999)], [], (10, 10)),  # of 4,801 wakes the 48 worst may be over the mark
        (49, 4801, [(0, 40, 9999, 9999)], [], (60, 60)),
        (48, 4801, [(0, 40, 9999, 9999)], [(5, 70)], (10, 60)),  # with this one they are 49 of 4,802, if it is one of them
        (47, 4801, [(0, 40, 9999, 9999)], [(5, 70)], (10, 10)),
        (48, 4801, [(0, 400, 9999, 9999)], [*_row(5, [0] * 120), (130, 190)], (10, 60)),  # the others do not hide it
        (49, 4801, [(0, 400, 9999, 9999)], _row(5, [0] * 120), (10, 60)),  # with 120 more in time 49 may be over the mark
        (49, 4801, [(0, 400, 9999, 9999)], [(5, 65), *_row(70, [0] * 120)], (10, 60)),  # without the first of them, that is
        (50, 4999, [(0, 40, 9999, 9999)], [(-3, 1)], (60, 60)),  # one from before the request is none of them and thins nothing out
        (125, 12499, [(0, 40, 9999, 9999)], [(5, 6), (11, 100)], (60, 60)),  # nor can the first be one of them and the second not
        (
            125,
            12499,
            [(0, 40, 9999, 9999)],
            [(5, 6), (11, 60)],
            (49, 60),
        ),  # with the second there is a hundred more, and it is late by all of it
        (48, 4798, [(0, 0, 1000, 1100)], [(997, 1097), (1098, 1099)], (60, 60)),  # if the second is one, all of the first lay in the scan
        (48, 4798, [(0, 0, 1000, 1100)], [(1001, 1002), (1003, 1004)], (10, 60)),
        # A scan that one was due in ended after that, so with the 50 in the next scan it is late by more than 50.
        (125, 12499, [(0, 0, 999, 1005), (0, 1050, 9999, 9999)], [(1000, 1100)], (50.000001, 60)),
    ],
)
def test_the_p99_is_that_of_a_course_which_the_scans_can_have_taken(
    over: int, wakes: int, scans: list[tuple[int, ...]], others: list[tuple[int, int]], told: tuple[float, float]
) -> None:
    beside = m7_map_scale.Wakes()
    beside.add(_row(0, [60 * MS] * over + [10 * MS] * (wakes - over)), [ENDLESS])
    beside.add([(MS * due, MS * woken) for due, woken in others], [m7_map_scale.Ran(*(MS * at for at in stamps)) for stamps in scans])
    assert beside.told()["in_scans"]["p99_ms"] == [*told]


@pytest.mark.parametrize("more", [0, 1])
def test_a_time_that_equals_its_mark_meets_it_and_a_billionth_of_a_second_more_does_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, more: int
) -> None:
    schedule, corpus, project = _started(tmp_path)
    since, marks = 10_000_300_000_000, {"slowest lookup, ms": 200 * MS, "slowest refresh, s": 15 * SECOND}
    reads = cycle([since, since + marks["slowest lookup, ms"] + more])
    clock = SimpleNamespace(**{**vars(time), "perf_counter_ns": lambda: next(reads), "perf_counter": lambda: next(reads) / SECOND})
    schedule.slowest = 0
    with monkeypatch.context() as patch:
        patch.setattr(m7_map_scale, "time", clock)
        took, _page = schedule.lookup(corpus.java[0])
    project.published[:] = [m7_map_scale.Published(_mapped(schedule._workspace), *[since + marks["slowest refresh, s"] + more] * 2, 400)]
    said: dict[str, Any] = {}
    schedule._time(said, "published_s", since, [since], lambda _made: True)
    assert took == schedule.slowest and (m7_map_scale._ms(took) <= 200.0) == (not more)
    assert said["published_s"][0] == said["published_s"][1] and (said["published_s"][1] <= 15.0) == (not more)
    schedule._close()


def test_a_wake_right_before_it_was_due_is_in_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """A loop takes what is due within its clock's resolution. That must not put the wake into the scan before."""
    clock = SimpleNamespace(
        **{**vars(time), "monotonic_ns": lambda: time.monotonic_ns() - 10 * MS, "monotonic": lambda: time.monotonic() - 0.01}
    )
    monkeypatch.setattr(m7_map_scale, "time", clock)
    waits = list[tuple[int, int]]()
    m7_map_scale.loop_delays(lambda: time.sleep(0.05), waits)
    assert waits and all(woken >= due for due, woken in waits) and all(one[1] < other[0] for one, other in pairwise(waits))


def _courses(windows: list[tuple[float, float]], end: int, since: int = 0) -> Iterator[list[int]]:
    """When the scans can have begun and ended, by turns."""
    if not windows:
        yield []
        return
    low, high = windows[0]
    for at in range(int(max(low, since)), int(min(high, end)) + 1):
        yield from ([at, *others] for others in _courses(windows[1:], end, at))


def test_the_wakes_are_told_as_all_courses_of_the_scans_have_them() -> None:
    """Held against each course by itself, with no more than the plain meaning of the words."""
    rng, inf, scans = random.Random(1223), math.inf, Counter[int]()
    for _ in range(200):
        waits, ran, now = _row(rng.randint(0, 1), [rng.choice([0, 0, 1, 1, 2, 4]) for _ in range(rng.randint(1, 8))]), [], 0
        for _ in range(rng.choice([1, 1, 1, 2, 2, 3])):
            asked = rng.randint(max(0, now - 2), now + 2)
            began = max(now, asked) + rng.randint(0, 3)
            least = began + rng.randint(0, 5)
            now = least + rng.randint(0, 2)
            unseen = rng.random() < 0.12
            ran.append(m7_map_scale.Ran(asked, *((inf, -inf) if unseen else (began, least)), now))
        if rng.random() < 0.15:
            ran[-1].most = inf  # it still runs
        scans[len(ran)] += 1
        slow = rng.randint(0, 2)
        sure = [0] * (100 * slow - rng.randint(-1, 9)) + [rng.randint(1, 3)] * slow  # a few more make a difference
        beside = m7_map_scale.Wakes()
        beside.add(_row(0, sure), [ENDLESS])
        beside.add(waits, ran)
        seen, due, near = set[tuple[tuple[int, ...], tuple[int, ...], int]](), list[set[int]](), set[int]()
        windows = [ends for one in ran for ends in ((one.asked, one.began), (one.least, one.most))]
        for cuts in _courses(windows, max(now, waits[-1][1]) + 1):
            course = list(batched(cuts, 2, strict=True))
            inside = [sum(max(0, min(woken, end) - max(since, at)) for at, end in course) for since, woken in waits]
            own = {n for n, (since, _woken) in enumerate(waits) if any(at <= since < end for at, end in course)}
            near |= {n for n, (since, woken) in enumerate(waits) if any(at <= woken and since < end for at, end in course)}
            due.append(own)
            seen.add((tuple(inside[n] for n in own), tuple(waits[n][1] - waits[n][0] for n in own), max(inside)))
        told = beside.told()
        always, ever = set.intersection(*due), set.union(*due)
        groups = {"in_scans": always, "at_an_edge": ever - always, "before_a_scan": near - ever}
        count = {name: len(some) for name, some in groups.items()} | {"in_scans": len(always) + len(sure)}
        assert {name: one["wakes"] for name, one in told.items()} == {name: some for name, some in count.items() if some}
        if not told:
            continue
        lows, highs = zip(*(one["worst_ms"] for one in told.values()), strict=True)
        assert max(lows) == max([*sure, min(worst for *_, worst in seen)]) / MS
        assert max(highs) == max([*sure, *(waits[n][1] - waits[n][0] for n in near)]) / MS
        if sure:
            least = min(nearest_rank([*sure, *inside], 0.99) for inside, _whole, _worst in seen)
            most = max(nearest_rank([*sure, *whole], 0.99) for _inside, whole, _worst in seen)
            assert told["in_scans"]["p99_ms"] == [least / MS, most / MS], (waits, ran, sure)
    assert min(scans[1], scans[2], scans[3]) > 20


def test_scans_that_follow_one_another_were_asked_for_with_the_first(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A look-up asks for one more while the thread is at work, also right after it took up the request before: which scan that led to is not
    told, and what lies between the two may belong to either."""
    _schedule, _corpus, project = _started(tmp_path)
    scan, asks = ProjectMap._scan, iter([project.request_refresh])

    def asked_again(self: ProjectMap) -> None:
        for ask in asks:
            ask()
        scan(self)

    monkeypatch.setattr(ProjectMap, "_scan", asked_again)
    project.request_refresh()
    assert project.wait(30)
    before, first, second = project.ran
    assert before.most < first.asked == second.asked <= first.began < first.least <= first.most <= second.began
    project.request_refresh()
    assert project.wait(30) and project.ran[-1].asked > second.most
    project.close()


def test_a_scan_ends_with_its_last_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What its thread does after that, or whether it is held up there, is no part of the build. One that failed worked until then, also where it
    had left a map before."""
    _schedule, _corpus, project = _started(tmp_path)
    scan = ProjectMap._scan

    def fails(self: ProjectMap) -> None:
        lingers(self)
        assert not self._stop.is_set()  # as a scan asks all the time
        raise OSError("no")

    def lingers(self: ProjectMap) -> None:
        scan(self)
        time.sleep(PAUSE)

    monkeypatch.setattr(ProjectMap, "_scan", lingers)
    project.request_refresh()
    assert project.wait(30)
    first = project.ran[-1]
    assert first.asked <= first.began < first.least <= first.most < first.began + PAUSE * SECOND
    monkeypatch.setattr(ProjectMap, "_scan", fails)
    project.request_refresh()
    assert project.wait(30) and first.most < project.ran[-1].asked <= project.ran[-1].began
    last = project.ran[-1]
    assert last.began < last.least - PAUSE * SECOND < last.most - PAUSE * SECOND < last.least
    least, last.most = last.least, float("inf")
    assert not project._stop.is_set() and last.least == least  # only the scan's own thread shows that it is at work
    project.close()


@pytest.mark.parametrize(
    ("where", "least_counts", "most_counts"),
    [
        ("before the request", False, False),
        ("after the request", False, True),
        ("before the scan", False, True),
        ("in the scan", True, True),
        ("before its last map", False, True),
        ("after its last map", False, True),
        ("in the look", False, False),
    ],
)
def test_what_holds_up_the_loop_counts_only_while_a_scan_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, least_counts: bool, most_counts: bool
) -> None:
    """Where it cannot be told whether the scan had begun, or whether its last map was there, it may have counted, and that is told."""
    schedule, corpus, project = _started(tmp_path)
    held, maps = list[float](), count()

    def set_and_hold(self: ProjectMap, name: str, value: Any) -> None:
        last = name == "_map" and next(maps) == 1
        if last and where == "after its last map":
            object.__setattr__(self, name, value)
        (holding(object.__setattr__) if last else object.__setattr__)(self, name, value)

    def holding(real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*parts: Any) -> Any:
            if not held:
                time.sleep(0.05)  # so that no wake is due in the same moment as the scan's own end
                began = time.perf_counter()
                sum(range(30_000_000))  # one long call that never lets another thread run
                held.append(1000 * (time.perf_counter() - began))
                time.sleep(0.05)
            return real(*parts)

        return call

    owner, name = {
        "before the request": (project, "request_refresh"),
        "after the request": (ProjectMap, "request_refresh"),
        "before the scan": (ProjectMap, "_scan"),
        "in the scan": (ProjectMap, "_folder"),
        "in the look": (schedule, "lookup"),
    }.get(where, (None, ""))
    if owner is None:
        monkeypatch.setattr(ProjectMap, "__setattr__", set_and_hold, raising=False)
    else:
        monkeypatch.setattr(owner, name, holding(getattr(owner, name)))
    schedule.change("save", *next(corpus.changes("save")))
    told = schedule.told()["wake"]["refresh"].values()  # none where a scan that nothing holds up is over before a wake is due
    least, most = (max((one["worst_ms"][end] for one in told), default=0.0) for end in (0, 1))
    assert (least > held[0] / 2, most > held[0] / 2) == (least_counts, most_counts), (least, most, held)
    schedule._close()


def test_the_map_of_a_scan_that_the_last_look_asked_for_is_timed_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "TRIES", 1)
    schedule, corpus, project = _started(tmp_path)
    scan, lookup, ran = ProjectMap._scan, schedule.lookup, count()

    def fails_once(self: ProjectMap) -> None:
        if not next(ran):
            raise TimeoutError
        time.sleep(PAUSE / 4)
        scan(self)

    def asks(target: str) -> tuple[float, Page]:
        try:
            return lookup(target)
        finally:
            project.request_refresh()  # as it does where the map is old

    monkeypatch.setattr(ProjectMap, "_scan", fails_once)
    monkeypatch.setattr(schedule, "lookup", asks)
    said = schedule.change("save", *next(corpus.changes("save")))
    assert said["not_shown"]["state"] == "ready" and said["looks"] == 1 and said["published_s"][0] >= PAUSE / 4 - 0.1
    schedule._close()


@pytest.mark.parametrize(
    ("where", "least", "most"),
    [
        ("in the making", False, True),
        ("before the request", False, True),
        ("after the request", False, False),
        ("beside the scan", False, False),
        ("before the look", False, False),
        ("in the request", False, True),
        ("in the publishing", False, True),
        ("in the scan", True, True),  # this one is the map's own time
    ],
)
def test_a_pause_of_another_thread_only_widens_what_is_told_of_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str, least: bool, most: bool
) -> None:
    """Whether the change took at least, and at most, as long as the pause. Nowhere may it seem to have taken longer than the map did."""
    schedule, corpus, project = _started(tmp_path)
    before, armed = _bytes(tmp_path), [True]

    def pause() -> None:
        if armed:
            armed.clear()
            time.sleep(PAUSE)

    def paused(real: Callable[..., Any], *, first: bool) -> Callable[..., Any]:
        def call(*parts: Any, **named: Any) -> Any:
            if first:
                pause()
            found = real(*parts, **named)
            pause()
            return found

        return call

    def set_and_pause(self: ProjectMap, name: str, value: Any) -> None:
        object.__setattr__(self, name, value)
        if name == "_map" and value is not None:
            pause()

    owner, name, first = {
        "in the making": (m7_map_scale, "change", False),
        "before the request": (m7_map_scale, "loop_delays", True),
        "in the request": (ProjectMap, "request_refresh", True),
        "after the request": (project, "request_refresh", False),
        "beside the scan": (project, "wait", True),
        "before the look": (schedule, "lookup", True),
        "in the scan": (ProjectMap, "_scan", True),
    }.get(where, (None, "", False))
    if owner is None:
        monkeypatch.setattr(ProjectMap, "__setattr__", set_and_pause, raising=False)
    else:
        monkeypatch.setattr(owner, name, paused(getattr(owner, name), first=first))
    said = schedule.change("save", *next(corpus.changes("save")))
    low, high = said["published_s"]
    assert not armed and 0 <= low <= high
    assert (low >= PAUSE, high >= PAUSE) == (least, most), said
    assert _bytes(tmp_path) == before
    schedule._close()


def test_a_look_up_that_did_not_show_the_change_does_not_make_the_map_late(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A lookup can run out of time. The map of the first scan held the change all the same."""
    schedule, corpus, _project = _started(tmp_path)
    shows, scan, asked, ran = m7_map_scale._shows, ProjectMap._scan, count(), count()

    def slower(self: ProjectMap) -> None:
        time.sleep(PAUSE if next(ran) else 0)
        scan(self)

    monkeypatch.setattr(m7_map_scale, "_shows", lambda *parts: next(asked) > 0 and shows(*parts))
    monkeypatch.setattr(ProjectMap, "_scan", slower)
    said = schedule.change("save", *next(corpus.changes("save")))
    assert said["looks"] == 2 and said["published_s"][1] < PAUSE and "not_shown" not in said
    schedule._close()


@pytest.mark.parametrize("kind", m7_map_scale.CHANGES)
def test_a_map_without_the_change_is_not_the_one_that_it_is_timed_to(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """The run ends there, since that map took in something else than the project. What the change took by then is told."""
    schedule, corpus, project = _started(tmp_path)
    old, scan, ran = project._map, ProjectMap._scan, count()
    assert old is not None

    def blind(self: ProjectMap) -> None:
        time.sleep(PAUSE / 2)
        if next(ran):
            scan(self)
        else:
            self._map = replace(old, at="again")

    monkeypatch.setattr(ProjectMap, "_scan", blind)
    with pytest.raises(OSError, match="took in something else"):
        schedule.change(kind, *next(corpus.changes(kind)))
    [said] = schedule.refreshes
    assert said["looks"] == 2 and said["published_s"][0] >= PAUSE - 0.1  # the scan can begin a moment before the request comes back
    schedule._close()


@pytest.mark.parametrize("part", ["another text", "no such import", "the old name too"])
def test_a_map_with_a_part_of_the_change_does_not_hold_it(tmp_path: Path, part: str) -> None:
    schedule, corpus, project = _started(tmp_path)
    shown, data, gone, back = m7_map_scale.change(corpus, "rename", *(pair := next(corpus.changes("rename"))))
    project._scan()
    made, target = project._map, pair[1]
    assert made is not None and m7_map_scale._holds(made, shown, data, gone, target)
    other = {
        "another text": {"files": {**made.files, shown: made.files[shown]._replace(digest=b"")}},
        "no such import": {"links": replace(made.links, back={**made.links.back, target: ()})},
        "the old name too": {"files": {**made.files, gone: made.files[shown]}},
    }[part]
    assert not m7_map_scale._holds(replace(made, **other), shown, data, gone, target)  # type: ignore[arg-type]
    back()
    schedule._close()


def test_look_ups_beside_a_scan_that_began_among_them_are_not_warm_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()
    project = schedule._map
    assert project is not None and schedule.warm()["with_expected"] == 5
    lookup = project.lookup

    def aged(target: str) -> Page:
        """The map is old by now, so the lookup asks for a scan, which has ended when the last lookup is made."""
        project.request_refresh()
        assert project.wait(30)
        return lookup(target)

    monkeypatch.setattr(project, "lookup", aged)
    schedule.series["warm"] = {}
    with pytest.raises(RuntimeError, match="among the warm lookups"):
        schedule.warm()
    assert schedule.series["warm"]["with_expected"] == 5  # it is told, and is no warm one
    project.close()


class Told(Scans):
    """A map whose scans begin and end when the test says so."""

    def __init__(self, before: int, after: int, state: str) -> None:
        self.running, self.after, self.state = before, after, state

    def lookup(self, target: str, *, cancelled: Callable[[], bool] = lambda: False) -> Page:
        self.running = self.after
        return Page(self.state, "")


@pytest.mark.parametrize(
    ("before", "after", "state", "counts"),
    [
        (1, 1, "ready", True),
        (1, 1, "building", False),
        (1, 1, "late", False),
        (1, 1, "unknown", False),
        (0, 0, "ready", False),
        (1, 0, "ready", False),
        (0, 1, "ready", False),
        (1, 2, "ready", False),  # the lookup may have fallen between the two
    ],
)
def test_a_lookup_counts_as_one_during_a_scan_only_if_the_same_one_ran_before_and_after_it_and_a_page_came(
    tmp_path: Path, before: int, after: int, state: str, counts: bool
) -> None:
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    schedule._map = Told(before, after, state)
    schedule._look()
    assert [during for _took, _page, during in schedule.busy] == [counts]  # the slowest of all, counted or not, is held against the mark


def test_a_scan_runs_from_its_first_step_to_its_last_however_it_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, seen = Scans(SavedFolder(tmp_path)), list[int]()

    def scan(self: Scans) -> None:
        seen.append(self.running)
        if len(seen) == 2:
            raise OSError("no")

    monkeypatch.setattr(ProjectMap, "_scan", scan)
    for _ in range(3):
        with suppress(OSError):
            project._scan()
        assert project.running == 0  # though `wait` may say a moment longer that the map is not idle
    assert seen == [1, 2, 3]
    project.close()


def test_a_check_that_outlives_its_map_still_says_which_commit_it_saw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Such a check runs on whenever a map is closed. The commit it saw is on the list once the next map starts or the run ends."""
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    _java(tmp_path)
    workspace, close, closed = m7_map_scale.Watched(tmp_path), ProjectMap.close, list[str]()

    def closing(project: ProjectMap) -> None:
        started, name = threading.Event(), f"seen late {len(closed)}"
        closed.append(name)

        def late() -> None:
            started.set()
            time.sleep(0.5)
            workspace.heads.add(name)

        project._pool.submit(late)
        assert started.wait(30)
        close(project)

    monkeypatch.setattr(ProjectMap, "close", closing)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    schedule.start()
    schedule.start()
    assert closed == ["seen late 0"] and {*closed} <= workspace.heads
    schedule.run(1)
    assert len(closed) == 3 and {*closed} <= workspace.heads


@pytest.mark.parametrize(
    ("measured", "folder", "scans"),
    [
        ("start", "a/src/test/java/use", 1),
        ("change", "a/src/test/java/use", 1),
        (
            "change",
            "a/src/main/java/free",
            1,
        ),  # the changed file is under it, so only the second scan shows the change, and that one is whole
        ("change", "a/src/main/java/free", 99),  # and here none does
        ("warm", "a/src/test/java/use", 1),
    ],
)
def test_a_map_that_left_out_a_part_of_the_project_is_not_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, measured: str, folder: str, scans: int
) -> None:
    """One ignore file cannot be read while so many scans run. The scans before them are whole, and so is the plain list."""
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    _put(tmp_path, f"{folder}/.gitignore", "*.class\n")
    _committed(tmp_path)
    _older(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    file, target = next(corpus.changes("save"))
    assert file.startswith("a/src/main/java/free/")
    steps: dict[str, Callable[[], dict[str, Any]]] = {
        "start": schedule.start,
        "change": lambda: schedule.change("save", file, target),
        "warm": schedule.warm,
    }
    before = _bytes(tmp_path)
    for step in steps.values():
        step()
    read, times = FilePolicy._read_ignore_file, count(1)

    def locked(self: FilePolicy, parts: tuple[str, ...], name: str) -> tuple[str, bytes | None]:
        asked = "/".join(parts) == folder and name == ".gitignore"
        return ("unavailable", None) if asked and next(times) <= scans else read(self, parts, name)

    monkeypatch.setattr(FilePolicy, "_read_ignore_file", locked)
    if scans > 1:
        monkeypatch.setattr(m7_map_scale, "LIMITS", replace(LIMITS, refresh_seconds=2.0))
    told = len(schedule.starts), len(schedule.refreshes)
    schedule.series["warm"] = {}
    with pytest.raises(OSError, match=rf"something else .*{folder}/\.gitignore"):
        steps[measured]()
    assert (len(schedule.starts), len(schedule.refreshes)) == (told[0] + (measured == "start"), told[1] + (measured == "change"))
    assert bool(schedule.series["warm"]) == (measured == "warm")
    assert _bytes(tmp_path) == before
    assert schedule._map is not None
    schedule._map.close()


def test_a_map_with_a_file_that_the_project_does_not_have_is_not_measured(tmp_path: Path) -> None:
    workspace = _java(tmp_path)
    _committed(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    _put(tmp_path, "a/Left.java", "class Left {}\n")
    with pytest.raises(OSError, match=r"something else .*a/Left\.java"):
        schedule.start()
    schedule._close()


def test_a_start_that_understood_less_than_another_is_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first start is what the others are held against, so where the fault was its own the second one tells."""
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    parse, times = project_facts._java, count()

    def tight(data: bytes) -> Any:
        if next(times) == 0:
            raise MemoryError
        return parse(data)

    monkeypatch.setattr(project_facts, "_java", tight)
    schedule.start()
    with pytest.raises(OSError, match=r"something else .*\.java"):
        schedule.start()
    assert len(schedule.starts) == 2  # it was timed, and may have been too slow
    schedule._close()


@pytest.mark.parametrize("large", [False, True])
def test_a_change_that_no_page_shows_is_told_and_is_no_broken_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, large: bool) -> None:
    """The map in use is the one of the change before, which was undone since, or there is none any more. No scan of this step left one."""
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    schedule, corpus, _project = _started(tmp_path)
    assert schedule.change("add importer", *next(corpus.changes("add importer")))["published_s"][1] > 0
    assert schedule.failed == []

    def fails(self: ProjectMap) -> None:
        time.sleep(PAUSE / m7_map_scale.TRIES)
        assert not self._stop.is_set()  # as a scan asks all the time
        if large:
            self._map = None
            raise _Refused("too large")
        raise TimeoutError

    monkeypatch.setattr(ProjectMap, "_scan", fails)
    said = schedule.change("rename", *next(corpus.changes("rename")))
    low, high = said["published_s"]
    assert low >= PAUSE - 0.1 and high is None and said["looks"] == m7_map_scale.TRIES  # it took longer than all scans together
    assert said["not_shown"]["state"] == ("unavailable" if large else "ready")
    assert schedule.failed == ["_Refused" if large else "TimeoutError"] * m7_map_scale.TRIES
    schedule._close()


def test_a_change_is_undone_only_when_no_scan_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """And the next one waits until a scan would no longer take the folder for one that is just changing."""
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()
    project, change, ran = schedule._map, m7_map_scale.change, list[bool]()
    assert project is not None
    shows, scan = m7_map_scale._shows, ProjectMap._scan

    def slow(self: ProjectMap) -> None:
        time.sleep(0.2)
        scan(self)

    def shown(*parts: Any) -> bool:
        if found := shows(*parts):
            monkeypatch.setattr(ProjectMap, "_scan", slow)
            project.request_refresh()  # as a lookup does where the map is old
        return found

    def watched(*parts: Any) -> Any:
        *said, back = change(*parts)
        return *said, lambda: (ran.append(project.wait(0)), back())

    monkeypatch.setattr(m7_map_scale, "_shows", shown)
    monkeypatch.setattr(m7_map_scale, "change", watched)
    file, target = next(corpus.changes("rename"))
    schedule.change("rename", file, target)
    assert time.time_ns() - os.stat(corpus.place(file).parent).st_mtime_ns > _RACE
    assert ran == [True]
    schedule._close()


@pytest.mark.parametrize("late", [False, True])
def test_a_map_that_holds_only_a_part_of_the_change_is_not_measured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, late: bool) -> None:
    """The scan after it may hold all of it, and be the one whose page is seen. The folder is held as it was listed, or, where it changed just
    before the scan, and only there, with what the map shares of it."""
    workspace = _java(tmp_path)
    _put(tmp_path, "a/src/main/java/use/.env", "not shared")
    _older(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()
    project = schedule._map
    assert project is not None and project._map is not None
    before = project._map
    shown, data, gone, _back = m7_map_scale.change(corpus, "rename", *next(corpus.changes("rename")))
    above, _, name = shown.rpartition("/")
    moved = os.stat(tmp_path / above).st_mtime_ns
    if late:
        time.sleep(0.2)
    project._scan()
    made, _whole, began = project.made.pop()
    folder = made.folders[above]
    assert (folder.changed == -1, ".env" in folder.names) == (not late, late)

    def holds(files: Mapping[str, Any], folder: Any, **other: Any) -> None:
        project.made.append((replace(made, files=files, folders={**made.folders, above: folder}, **other), True, began))
        schedule._check(shown, data, gone, moved)

    holds(made.files, folder)
    old = before.files[gone]
    without = {path: one for path, one in made.files.items() if path != shown}
    for files in (
        without,
        {**without, gone: old},
        {**made.files, gone: old},
        {**made.files, shown: made.files[shown]._replace(digest=b"")},
    ):
        with pytest.raises(OSError, match="something else"):
            holds(files, folder)
    for names in (folder.names - {name}, folder.names - {min(folder.names - {name, ".env"})}, folder.names | {gone.rpartition("/")[2]}):
        with pytest.raises(OSError, match="something else"):
            holds(made.files, folder._replace(names=names))
    with pytest.raises(OSError, match="something else"):
        holds(without, folder._replace(names=folder.names - {name}))  # the scan listed the folder before the file was in it
    with pytest.raises(OSError, match="something else"):
        holds(made.files, folder, missed=1)
    real = os.listdir
    monkeypatch.setattr(os, "listdir", lambda place: real(tmp_path / "none" if Path(place) == tmp_path / above else place))
    time.sleep(0.2)
    project._scan()
    assert project.made[0][0].folders[above].changed == -1  # it could not be listed, and nothing else is wrong with the map
    with pytest.raises(OSError, match=rf"something else of 1 parts .*{above}/"):
        schedule._check(shown, data, gone, moved)
    project.close()


def test_what_the_first_start_could_not_say_is_held_against_the_next_that_can(tmp_path: Path) -> None:
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    schedule._map = project = Scans(workspace)
    project._scan()
    made = project.made.pop()[0]
    assert made.history is not None
    cut = replace(made, history=replace(made.history, ended="stopped"), delivered={})
    full = replace(made, gone={"Old.java": (0,)}, delivered={"ADR-001": ()})
    for one, whole, gone in ((cut, False, None), (full, True, 1), (cut, False, 1), (full, True, 1)):
        project.made.append((one, whole, 0))
        schedule._check()
        assert schedule.taken_in.get("gone") == gone
    for other in (replace(full, gone={}), replace(full, delivered={})):
        project.made.append((other, True, 0))
        with pytest.raises(OSError, match="something else of 1 parts"):
            schedule._check()
    limit = replace(made.history, commits=(("1", "2", "3"),) * LIMITS.commits, ended="stopped")
    project.made.append((replace(full, history=limit), True, 0))
    with pytest.raises(OSError, match="something else of 1 parts"):  # read as far as the map reads any, so it is held against the others
        schedule._check()
    project.close()


def test_what_was_measured_is_told_although_a_later_step_broke_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Here it is this tool that cannot read what it wrote itself. The step was timed by then, and may have missed its mark."""
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    before = _bytes(tmp_path)
    monkeypatch.setattr(m7_map_scale, "read_facts", Mock(side_effect=MemoryError("no room")))
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    found = schedule.run(2)
    assert found["wrong"] == ["MemoryError: no room"]
    assert len(found["starts"]) == 2 and ["published_s" in one for one in found["refreshes"]] == [True]
    assert found["wake"].keys() == {"start", "refresh"} and found["busy"]["asked"] == len(schedule.busy)
    assert _bytes(tmp_path) == before
    assert m7_map_scale._marks(found, {})["slowest refresh, s"] == (*found["refreshes"][0]["published_s"], 15.0)
    assert schedule._map is not None
    schedule._map.close()


def test_a_run_that_broke_off_at_once_missed_no_mark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    monkeypatch.setattr(schedule, "start", Mock(side_effect=OSError("no")))
    found = schedule.run(2)
    assert found["wrong"] == ["OSError: no"] and found["starts"] == []
    assert [name for name, (_low, high, most) in m7_map_scale._marks(found, {}).items() if high > most] == []


def test_a_folder_that_changed_just_before_the_scan_is_no_other_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The map does not take such a folder's list for whole, and holds what it shares of it instead."""
    real = m7_map_scale.change
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()

    def moving(*args: Any) -> tuple[str, bytes, str, Callable[[], None]]:
        found = real(*args)
        os.utime(corpus.place(found[0]).parent, (time.time() + 60,) * 2)  # however long the scan takes to begin
        return found

    monkeypatch.setattr(m7_map_scale, "change", moving)
    held = list[int]()
    check = schedule._check

    def checked(shown: str = "", *args: Any) -> None:
        assert schedule._map is not None
        held.extend(made.folders[shown.rpartition("/")[0]].changed for made, _whole, _began in schedule._map.made if shown)
        check(shown, *args)

    monkeypatch.setattr(schedule, "_check", checked)
    for kind in ("add importer", "rename"):
        assert schedule.change(kind, *next(corpus.changes(kind)))["published_s"][1] > 0
    assert {*held} == {-1}
    schedule._close()


@pytest.mark.parametrize("kind", ["add importer", "rename"])
def test_a_folder_that_a_late_scan_could_not_list_is_told_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """The scan is late by its own clock, which it reads some time after it was asked for."""
    real, listed, scan = m7_map_scale.change, os.listdir, ProjectMap._scan
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    schedule.start()

    def broken(*args: Any) -> tuple[str, bytes, str, Callable[[], None]]:
        found = real(*args)
        folder = corpus.place(found[0]).parent
        moved = time.time_ns() + 500_000_000
        os.utime(folder, ns=(moved, moved))

        def late(self: ProjectMap) -> None:
            while time.time_ns() <= moved + _RACE:
                time.sleep(0.01)
            scan(self)

        monkeypatch.setattr(ProjectMap, "_scan", late)
        monkeypatch.setattr(os, "listdir", lambda place: listed(tmp_path / "none" if Path(place) == folder else place))
        return found

    monkeypatch.setattr(m7_map_scale, "change", broken)
    with pytest.raises(OSError, match=r"something else of 1 parts .*java/\w+/'"):
        schedule.change(kind, *next(corpus.changes(kind)))
    assert schedule.refreshes[0]["published_s"][1] > 0  # though its page came in time
    schedule._close()


def test_a_run_whose_starts_leave_no_map_goes_on(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    with monkeypatch.context() as patched:
        patched.setattr(ProjectMap, "_scan", Mock(side_effect=TimeoutError))
        assert schedule.start()["state"] == "unavailable"
    assert schedule.failed == ["TimeoutError"]
    assert schedule.starts[0]["source_s"][1] is schedule.starts[0]["history_s"][1] is None
    for kind in m7_map_scale.CHANGES:
        assert schedule.change(kind, *next(corpus.changes(kind)))["published_s"][1] > 0
    assert schedule.warm()["with_expected"] == 5
    schedule._close()


def test_each_field_of_a_map_is_compared_or_computed_from_what_is(tmp_path: Path) -> None:
    """For a new field of the map: does a scan take it from the disk or from Git? Then `_taken` has to hold it."""
    taken = {"head", "files", "folders", "missed", "unread", "unlisted", "history", "gone", "delivered"}
    computed = {"links", "packages", "records", "read", "tests", "large"}  # from the files
    assert {one.name for one in fields(_Map)} == taken | computed | {"at", "limit"}
    project = Scans(_java(tmp_path))
    project._scan()
    ((made, whole, _began),) = project.made
    assert whole and made is project._map
    before = m7_map_scale._taken(made, whole)
    file, folder = next(iter(made.files)), next(iter(made.folders))
    other: dict[str, Any] = {
        "head": "another",
        "files": {**made.files, file: made.files[file]._replace(digest=b"")},
        "folders": {**made.folders, folder: made.folders[folder]._replace(changed=-1)},
        "missed": 1,
        "unread": frozenset({"java"}),
        "unlisted": 1,
        "history": replace(made.history, commits=(("1", "2", "3"),)) if made.history is not None else None,
        "gone": {"Old.java": (0,)},
        "delivered": {"ADR-001": ()},
    }
    assert other.keys() == taken
    for name, value in other.items():
        assert m7_map_scale._taken(replace(made, **{name: value}), whole) != before, name
    later = {path: one._replace(changed=one.changed + 1) for path, one in made.files.items()}
    assert m7_map_scale._taken(replace(made, at="later", files=later), whole) == before
    project.close()


@pytest.mark.parametrize("step", ["start", "save", "rename"])
def test_whatever_call_of_a_scan_breaks_its_map_is_whole_or_told_apart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """Each place in the map's five modules where a healthy scan of this step calls into C breaks once, the first time that the scan comes to
    it, and after a change once more, the first time that it comes to it for the changed folder. So does each answer of Git. Where the scan
    leaves a map all the same, that map is the healthy one in every field, or the comparison tells it apart. Nobody has to name the faults.
    Not in it: Git's own work, whose answers are given here, and a place that only a scan with another fault comes to."""
    workspace = SavedFolder(tmp_path)
    for path, text in {
        "a/kit/Tool.java": "package kit;\npublic class Tool {}\n",
        "a/use/User.java": "package use;\nimport kit.Tool;\nclass User { Tool tool; }\n",
        "a/free/Free.java": "package free;\nclass Free {}\n",
        "lib/__init__.py": "",
        "lib/one.py": "import lib.two\n",
        "lib/two.py": "X = 1\n",
        "lib/old.py": "Y = 1\n",
        ".gitignore": "*.class\n",
    }.items():
        _put(tmp_path, path, text)
    _committed(tmp_path)
    (tmp_path / "lib/old.py").unlink()
    first = _git(tmp_path, "rev-parse", "HEAD")
    _put(tmp_path, "docs/ADR-001-one.md", f"# ADR-001: One\n\nStatus: Accepted\n\nSee lib/one.py.\n\nADR-001 is implemented at {first}.\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "-c", "commit.gpgsign=false", "commit", "-q", "-m", "Two for ADR-001")
    for path in ("", "a", "a/kit", "a/use", "a/free", "lib", "docs"):
        os.utime(tmp_path / path, (time.time() - 60,) * 2)
    git, said, instead = ProjectMap._git, dict[tuple[str, ...], tuple[bytes, str]](), dict[tuple[str, ...], Any]()

    def answers(self: ProjectMap, seconds: float, most: int, *args: str) -> tuple[bytes, str]:
        said[args] = said.get(args) or git(self, seconds, most, *args)
        if isinstance(found := instead.get(args, said[args]), Exception):
            raise found
        return found

    monkeypatch.setattr(ProjectMap, "_git", answers)
    monkeypatch.setattr(threading, "excepthook", lambda _told: None)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    edit: tuple[str, bytes, str, int] = ("", b"", "", 0)
    base = None

    def scan(hook: Any = None) -> tuple[Any, bool]:
        """One scan of this step: the map it left, if any, with no times in it, and whether the scan itself failed."""
        schedule._map = project = Scans(workspace)
        project._map = base
        threading.setprofile(hook)
        sys.setprofile(hook)
        try:
            with suppress(Exception):
                project._scan()
        finally:
            sys.setprofile(None)
            threading.setprofile(None)
        for thread in threading.enumerate():
            if thread.name == f"{THREAD}-history":
                thread.join(30)
        project.close()
        made = [one for one, _whole, _began in project.made]
        assert len(made) < 2
        if not made:
            return None, bool(project.failed)
        files = {path: one._replace(changed=0) for path, one in made[0].files.items()}
        folders = {path: one._replace(changed=min(one.changed, 0)) for path, one in made[0].folders.items()}
        return replace(made[0], at="", files=files, folders=folders), bool(project.failed)

    healthy, _failed = scan()
    schedule._check()
    assert healthy.gone and healthy.delivered and healthy.history.commits and not healthy.unlisted
    if step != "start":
        assert schedule._map is not None
        base = schedule._map._map
        shown, data, gone, _back = m7_map_scale.change(corpus, step, "a/free/Free.java", "a/kit/Tool.java")
        edit = shown, data, gone, os.stat(tmp_path / "a/free").st_mtime_ns
        time.sleep(0.2)  # a scan so long after the change has to list its folder
        healthy, _failed = scan()
        assert healthy.folders["a/free"].changed == 0
        schedule._check(*edit)
    ours = ("project_map.py", "project_facts.py", "file_policy.py", "memory_workspace.py", "m7_map_workspace.py")
    places = dict[tuple[str, int, str], None]()

    def place(frame: Any, event: str, call: Any) -> tuple[str, int, str] | None:
        name = os.path.basename(frame.f_code.co_filename)
        return (name, frame.f_lineno, getattr(call, "__name__", "")) if event == "c_call" and name in ours else None

    def note(*what: Any) -> None:
        if found := place(*what):
            places[found] = None

    scan(note)
    assert len(places) > 100
    told, wrong = Counter[str](), []

    def broken(name: Any, hook: Any = None) -> None:
        made, failed = scan(hook)
        try:
            schedule._check(*edit)
            found = "passed"
        except OSError:
            found = "told apart"
        if made is None:
            told["none"] += 1
            return
        # Without its end a scan is a miss, and so is a history that was cut. What else the map holds is to be right all the same.
        short = {"delivered": healthy.delivered} if failed else {}
        if made.history is None or made.history.ended != "whole":
            short |= {"history": healthy.history, "gone": healthy.gone}
        whole = replace(made, **short) == healthy
        told[f"{'whole' if whole else 'other'}{' but short' if short else ''}, {found}"] += 1
        if whole != (found == "passed"):
            wrong.append((name, found))

    def about(frame: Any, folder: str) -> bool:
        return any(isinstance(value, str) and folder in value.replace(os.sep, "/") for value in frame.f_locals.values())

    for one in places:
        for error, folder in product((OSError, MemoryError), ("",) if step == "start" else ("", "a/free")):
            done = threading.Event()

            def breaks(*what: Any, one: Any = one, error: Any = error, folder: str = folder, done: threading.Event = done) -> None:
                if what[0].f_lineno == one[1] and not done.is_set() and place(*what) == one and (not folder or about(what[0], folder)):
                    done.set()
                    raise error

            broken((*one, error.__name__, folder), breaks)
    for args, (data, _ended) in tuple(said.items()):
        for answer in ((b"", "failed"), (data, "failed"), (data[: len(data) // 2], "stopped"), OSError()):
            instead[args] = answer
            broken((args[0], answer))
        del instead[args]
    assert not wrong, wrong
    assert min(told[one] for one in ("none", "other, told apart", "whole but short, passed")) > 5, told
    schedule._map = None


def test_a_closed_map_has_ended_all_that_it_began(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A read that a failed scan left behind ends before the memory is noted, or there is no result."""
    workspace = _java(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    schedule._map = Scans(workspace)
    released = threading.Event()
    left = threading.Thread(target=released.wait, args=(30,), name=f"{THREAD}-read_0", daemon=True)
    left.start()
    monkeypatch.setattr(m7_map_scale, "CLOSING", 0.2)
    with pytest.raises(TimeoutError):
        schedule._close()
    monkeypatch.setattr(m7_map_scale, "CLOSING", 30.0)
    ended = list[bool]()

    def hands_over() -> None:
        """A scan that hands a read over while the closing already waits for it."""
        time.sleep(0.3)
        threading.Thread(target=lambda: (time.sleep(1.5), ended.append(True)), name=f"{THREAD}-read_1", daemon=True).start()
        released.set()

    threading.Thread(target=hands_over, name=THREAD, daemon=True).start()
    timer = threading.Timer(1.0, lambda: ended.append(True))  # as one of Git's
    timer.start()
    schedule._close()
    assert not left.is_alive() and not timer.is_alive() and ended == [True, True]


def test_a_run_ends_only_when_its_last_scan_did(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A scan that is held up in its look at HEAD when the map is closed still says what it saw, or there is no result."""
    _java(tmp_path)
    workspace = m7_map_scale.Watched(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    looking, released = threading.Event(), threading.Event()

    def head(_folder: SavedFolder) -> str:
        looking.set()
        released.wait(30)
        return "seen late"

    monkeypatch.setattr(SavedFolder, "head", head)
    monkeypatch.setattr(m7_map_scale, "CLOSING", 0.2)
    schedule._map = Scans(workspace)
    schedule._map.request_refresh()
    assert looking.wait(30)
    with pytest.raises(TimeoutError):
        schedule._close()
    monkeypatch.setattr(m7_map_scale, "CLOSING", 30.0)
    threading.Timer(0.5, released.set).start()
    schedule._close()
    assert workspace.heads == {"seen late"}


@pytest.mark.parametrize("ended", ["whole", "failed", ""])
def test_a_start_is_timed_to_its_first_map_and_to_its_first_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ended: str) -> None:
    """A scan that failed between the two, or whose reading of the history did, left a map and no history to work with: that one takes longer
    than the scan did, and nobody knows how long."""
    workspace = _java(tmp_path)
    made = _mapped(workspace)

    def scan(self: ProjectMap) -> None:
        time.sleep(0.5)
        self._map = replace(made, history=None)
        time.sleep(1.0)
        assert not self._stop.is_set()  # as a scan asks all the time
        if not ended:
            raise OSError("no")
        self._map = replace(made, history=_History("", ended, ""))

    monkeypatch.setattr(ProjectMap, "_scan", scan)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    said = schedule.start()
    low, high = said["source_s"]
    assert 0.4 <= low <= high < 1.4 and high >= 0.5 and said["state"] == "ready"
    low, high = said["history_s"]
    assert 1.4 <= low and (high is None) == (ended != "whole") and said["ended"] == ended
    assert schedule.failed == ([] if ended else ["OSError"])
    schedule._close()


@pytest.mark.parametrize(("step", "mapped", "tries"), [("start", False, 1), ("start", True, 1), ("change", False, 1), ("change", False, 3)])
def test_a_scan_that_failed_is_timed_to_its_last_work_and_not_to_when_that_was_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, mapped: bool, tries: int
) -> None:
    """Nor do later ones that fail before they are seen at work take that away."""
    schedule, corpus, _project = _started(tmp_path)
    made, wait, ran = _mapped(schedule._workspace), ProjectMap.wait, count()
    monkeypatch.setattr(m7_map_scale, "TRIES", tries)

    def scan(self: ProjectMap) -> None:
        if next(ran):
            raise OSError("at once")
        if mapped:
            self._map = replace(made, history=None)
        time.sleep(0.5)
        assert not self._stop.is_set()  # as a scan asks all the time
        time.sleep(1.0)
        raise OSError("no")

    monkeypatch.setattr(ProjectMap, "_scan", scan)
    monkeypatch.setattr(ProjectMap, "wait", lambda self, seconds: (time.sleep(PAUSE), wait(self, seconds))[1])
    said = schedule.start() if step == "start" else schedule.change("save", *next(corpus.changes("save")))
    low, high = said["published_s" if step == "change" else "history_s" if mapped else "source_s"]
    assert 0.4 <= low < 1.4 and high is None
    schedule._close()


def test_no_time_is_the_difference_of_two_clocks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, folder = time.perf_counter_ns, ProjectMap._folder
    monkeypatch.setattr(time, "perf_counter_ns", lambda: clock() - 1000 * SECOND)
    monkeypatch.setattr(ProjectMap, "_folder", lambda *parts: (time.sleep(0.1), folder(*parts))[1])  # a scan with wakes of its own
    schedule, corpus, project = _started(tmp_path)
    schedule.change("save", *next(corpus.changes("save")))
    told = schedule.told()
    steps = told["starts"] + told["refreshes"]
    ends = [end for one in steps for name, some in one.items() if name.endswith("_s") for end in some]
    assert len(ends) == 6 and all(0 <= end < 900 for end in ends) and all(one["wakes"] for one in steps)
    assert all(one.asked <= one.began <= one.least <= one.most < one.asked + 900 * SECOND for one in project.ran)
    schedule._close()


@pytest.mark.parametrize(("name", "instead"), [("request_refresh", Mock()), ("_scan", Mock(side_effect=OSError))])
def test_a_scan_that_was_never_seen_at_work_has_neither_a_wake_nor_a_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, instead: Mock
) -> None:
    schedule, corpus, _project = _started(tmp_path)
    monkeypatch.setattr(ProjectMap, name, instead)
    said = schedule.change("save", *next(corpus.changes("save")))
    assert (said["wakes"], said["published_s"]) == (0, [0.0, None])
    schedule._close()


def test_a_pause_right_after_a_wake_makes_the_next_one_late() -> None:
    class Holds(list[tuple[float, float]]):
        def append(self, one: tuple[float, float]) -> None:
            super().append(one)
            if len(self) == 2:
                time.sleep(0.2)

    waits = Holds()
    m7_map_scale.loop_delays(lambda: time.sleep(0.5), waits)
    due, woken = waits[2]
    assert woken - due > 150 * MS


@pytest.mark.parametrize("step", ["start", "change"])
def test_a_step_that_never_asked_for_a_map_says_no_time_of_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """And what it broke off with is what the run is told, not that there was nothing to time."""
    schedule, corpus, project = _started(tmp_path)
    monkeypatch.setattr(ProjectMap, "request_refresh", Mock(side_effect=RuntimeError("no thread")))
    with pytest.raises(RuntimeError, match="no thread"):
        schedule.start() if step == "start" else schedule.change("save", *next(corpus.changes("save")))
    said = schedule.starts[-1] if step == "start" else schedule.refreshes[-1]
    assert not [name for name in said if name.endswith("_s")]
    project.close()


@pytest.mark.parametrize(
    ("head", "ended", "commits", "usable"),
    [
        ("abc", "whole", 1, True),
        ("abc", "stopped", 1, True),  # the map reads no more commits than its limit, or for longer
        ("", "whole", 0, True),  # in no repository
        ("abc", "whole", 0, False),
        ("abc", "stopped", 0, False),
        ("abc", "failed", 1, False),  # though it read some first
        ("abc", "shallow", 1, False),  # no limit of the map cut it
        ("abc", "", 1, False),
    ],
)
def test_which_history_the_start_waits_for(head: str, ended: str, commits: int, usable: bool) -> None:
    assert m7_map_scale._usable(_History(head, ended, "", (("1", "2", "3"),) * commits)) == usable
    assert not m7_map_scale._usable(None)


@pytest.mark.parametrize(("step", "mapped", "times"), [("start", False, set()), ("start", True, {"source_s"}), ("change", False, set())])
def test_a_step_that_breaks_off_says_no_end_of_a_time_that_it_did_not_come_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str, mapped: bool, times: set[str]
) -> None:
    """A lookup raises, before a map was there or after. By then there was no map, or no history, and that is all that is known."""
    workspace, released = _java(tmp_path), threading.Event()
    made, before = _mapped(workspace), _bytes(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    corpus.scan()

    def scan(self: ProjectMap) -> None:
        if mapped:
            self._map = replace(made, history=None)
        while not self._stop.is_set() and not released.wait(0.01):  # as a scan asks all the time
            pass

    def lookup(self: Scans, _target: str, **_: Any) -> Page:
        if mapped and not self.published:
            return Page("building", "")
        time.sleep(0.4)
        raise RuntimeError("no")

    monkeypatch.setattr(ProjectMap, "_scan", scan)
    monkeypatch.setattr(ProjectMap, "lookup", lookup)
    schedule = m7_map_scale.Schedule(workspace, corpus, with_map=True)
    with pytest.raises(RuntimeError, match="no"):
        if step == "start":
            schedule.start()
        else:
            schedule._map = Scans(workspace)
            schedule._map._ended = schedule._map._clock()
            schedule.change("save", *next(corpus.changes("save")))
    [said] = schedule.starts if step == "start" else schedule.refreshes
    assert said["wakes"] >= 10  # the scan still runs, whatever map it left by now
    told = {name: ends for name, ends in said.items() if name.endswith("_s")}
    assert told.keys() == ({"source_s", "history_s"} if step == "start" else {"published_s"})
    assert {name for name, (_low, high) in told.items() if high is not None} == times
    assert all(low >= 0.3 for name, (low, _high) in told.items() if name not in times)
    assert schedule.told()["slowest_lookup_ms"] >= 390.0  # that of the one that raised
    assert _bytes(tmp_path) == before
    released.set()
    schedule._close()


def _start(source: float = 60.0, history: float = 61.0, **other: Any) -> dict[str, Any]:
    done = {"state": "ready", "history": "some", "commits": 9, "ended": "whole", "parsed": 400, "wakes": 1}
    return {"source_s": [source, source], "history_s": [history, history], **done, **other}


SHOWN = {"kind": "rename", "published_s": [8.0, 8.0], "parsed": 400, "wakes": 1}
OTHERS = [{**SHOWN, "kind": kind} for kind in m7_map_scale.CHANGES for _ in range(5)][:-1]


def _wakes(p99: float, worst: float, edge: tuple[float, float] = (0.0, 0.0), **other: Any) -> dict[str, Any]:
    return {"in_scans": {"p99_ms": [p99, p99], "worst_ms": [worst, worst], **other}, "at_an_edge": {"worst_ms": [*edge]}}


def _measured(**change: Any) -> dict[str, Any]:
    run = {
        "starts": [_start()] * 5,
        "refreshes": [*OTHERS, SHOWN],
        "warm": {"lookups": 100, "with_expected": 95, "p95_ms": 200.0},
        "warm_beside_the_stand_in": {"lookups": 100, "p95_ms": 249.0},
        "busy": {"lookups": 20},
        "slowest_lookup_ms": 250.0,
        "wake": {"start": _wakes(50.0, 250.0), "refresh": _wakes(1.0, 2.0)},
        "java": {"files": 12_000, "lines": 1_000_001},
        "taken_in": {"gone": 1},
        "failed_scans": [],
        "wrong": [],
        "peak_commit_bytes": 484 << 20,
    }
    return {**run, **change}


CONTROL = {"wrong": [], "peak_commit_bytes": 100 << 20, "java": {"files": 12_000, "lines": 1_000_001}}
HISTORY = {"exit": 0, "peak_commit_bytes": 1}
WARM = {"lookups": 100, "with_expected": 95, "p95_ms": 1.0}


def test_a_scale_run_that_just_meets_every_mark_passes() -> None:
    assert m7_map_scale.judge_scale(_measured(), CONTROL, HISTORY)["verdict"] == "PASS"


@pytest.mark.parametrize(
    ("change", "mark"),
    [
        ({"starts": [_start()] * 4 + [_start(120.1, 121.0)]}, "slowest start to source map, s"),
        ({"starts": [_start(history=180.1)] * 5}, "slowest history, s"),
        ({"starts": [_start()] * 4 + [_start(source_s=[120.1, None])]}, "slowest start to source map, s"),  # none came by then
        ({"starts": [_start()] * 4 + [_start(history_s=[180.1, None])]}, "slowest history, s"),
        ({"refreshes": [*OTHERS, {**SHOWN, "published_s": [15.1, None]}]}, "slowest refresh, s"),
        ({"starts": [_start()] * 4 + [_start(120.04, 121.0)]}, "slowest start to source map, s"),  # no rounding helps
        ({"warm": {**WARM, "p95_ms": 200.04}}, "warm lookup p95, ms"),
        ({"peak_commit_bytes": (484 << 20) + 1}, "memory the map adds, MiB"),
        ({"refreshes": [*OTHERS, {**SHOWN, "published_s": [15.1, 16.0]}]}, "slowest refresh, s"),
        ({"slowest_lookup_ms": 250.1}, "slowest lookup, ms"),
        ({"warm": {**WARM, "with_expected": 94}}, "warm lookups without the expected row"),
        ({"warm": {**WARM, "p95_ms": 200.1}}, "warm lookup p95, ms"),
        ({"wake": {"start": _wakes(50.1, 60.0), "refresh": _wakes(1.0, 2.0)}}, "wake delay p99 beside the starts, ms"),
        ({"wake": {"start": _wakes(1.0, 2.0), "refresh": _wakes(50.1, 60.0)}}, "wake delay p99 beside the changes, ms"),
        ({"wake": {"start": _wakes(1.0, 250.1), "refresh": _wakes(1.0, 2.0)}}, "worst wake delay beside the starts, ms"),
        ({"wake": {"start": _wakes(1.0, 2.0, (250.1, 251.0)), "refresh": _wakes(1.0, 2.0)}}, "worst wake delay beside the starts, ms"),
        ({"peak_commit_bytes": (484 << 20) + (1 << 18)}, "memory the map adds, MiB"),
    ],
)
def test_one_missed_scale_mark_fails_by_itself(change: dict[str, Any], mark: str) -> None:
    found = m7_map_scale.judge_scale(_measured(**change), CONTROL, HISTORY)
    assert found["verdict"] == "MISS"
    assert [name for name, gate in found["gates"].items() if not gate["passes"]] == [mark]


@pytest.mark.parametrize(
    ("change", "work"),
    [
        ({"starts": [_start()] * 4}, "starts"),
        ({"starts": [_start()] * 4 + [{"state": "ready", "parsed": 400, "wakes": 1}]}, "starts"),
        ({"starts": [_start()] * 4 + [{name: said for name, said in _start().items() if name != "history_s"}]}, "starts"),
        ({"starts": [_start()] * 4 + [_start(source_s=[119.9, 120.1])]}, "slowest start to source map, s"),  # met or missed
        ({"starts": [_start()] * 4 + [_start(history_s=[179.9, 180.1])]}, "slowest history, s"),
        ({"refreshes": [*OTHERS, {**SHOWN, "published_s": [14.9, 15.1]}]}, "slowest refresh, s"),
        ({"starts": [_start()] * 4 + [_start(source_s=[30.0, None])]}, "slowest start to source map, s"),  # its scan failed before that
        ({"starts": [_start()] * 4 + [_start(history_s=[86.0, None])]}, "slowest history, s"),
        ({"refreshes": [*OTHERS, {**SHOWN, "published_s": [14.9, None]}]}, "slowest refresh, s"),
        ({"refreshes": OTHERS}, "refreshes of each kind"),
        (
            {"refreshes": [*OTHERS, {"kind": "rename", "parsed": 400, "wakes": 1}]},
            "refreshes of each kind",
        ),  # one without a time was not done
        ({"refreshes": [*OTHERS, {**SHOWN, "not_shown": []}]}, "changes that no page showed"),  # though the map held it
        ({"refreshes": [*OTHERS, {**SHOWN, "kind": "save"}]}, "refreshes of each kind"),
        ({"failed_scans": ["_Refused"]}, "scans that failed"),  # the plan sets no mark on it
        ({"starts": [_start()] * 4 + [_start(wakes=0)]}, "wakes due in each scan"),
        ({"refreshes": [*OTHERS, {**SHOWN, "wakes": 0}]}, "wakes due in each scan"),
        ({"wake": {"start": _wakes(1.0, 2.0, p99_ms=[49.9, 50.1]), "refresh": _wakes(1.0, 2.0)}}, "wake delay p99 beside the starts, ms"),
        (
            {"wake": {"start": _wakes(1.0, 2.0), "refresh": _wakes(1.0, 2.0, (0.0, 251.0))}},
            "worst wake delay beside the changes, ms",
        ),
        (
            {"wake": {"start": _wakes(1.0, 2.0), "refresh": _wakes(1.0, 2.0, worst_ms=[249.0, 251.0])}},
            "worst wake delay beside the changes, ms",
        ),
        ({"warm": {**WARM, "lookups": 99}}, "warm lookups of each series"),
        ({"warm_beside_the_stand_in": {**WARM, "lookups": 99}}, "warm lookups of each series"),
        ({"busy": {"lookups": 19}}, "lookups during a scan"),
        ({"starts": [_start()] * 4 + [_start(parsed=399)]}, "files parsed beside each scan"),
        ({"refreshes": [*OTHERS, {**SHOWN, "parsed": 399}]}, "files parsed beside each scan"),
        ({"refreshes": [*OTHERS, {"kind": "rename", "wakes": 1, "published_s": [8.0, 8.0]}]}, "files parsed beside each scan"),
        ({"java": {"files": 1, "lines": 1_000_000}}, "Java lines"),
        ({"peak_commit_bytes": None}, "peaks of memory read"),
        ({"control": {**CONTROL, "peak_commit_bytes": None}}, "peaks of memory read"),
        ({"history": {"exit": 0, "peak_commit_bytes": None}}, "peaks of memory read"),
        ({"history": {"exit": 1, "peak_commit_bytes": 1}}, "history command ended"),
    ],
)
def test_work_that_was_not_done_leaves_no_result_and_takes_no_miss_away(change: dict[str, Any], work: str) -> None:
    others = {"control": CONTROL, "history": HISTORY, **{name: change.pop(name) for name in ("control", "history") if name in change}}
    for late, verdict in (({}, "INVALID"), ({"slowest_lookup_ms": 250.1}, "MISS")):
        found = m7_map_scale.judge_scale(_measured(**change, **late), **others)
        assert found["verdict"] == verdict
        assert {name for name, gate in found["gates"].items() if not gate["passes"]} == {*(["slowest lookup, ms"] if late else []), work}
        assert found["missed"] == (["slowest lookup, ms"] if late else [])


def test_the_ends_of_a_time_can_come_from_two_steps() -> None:
    """The slowest of all took at least as long as each did, and at most as long as the one that may have been the slowest."""
    steps = [{**SHOWN, "published_s": [9.0, 9.5]}, {**SHOWN, "published_s": [1.0, 15.0]}]
    gate = m7_map_scale.judge_scale(_measured(refreshes=OTHERS[:-1] + steps), CONTROL, HISTORY)["gates"]["slowest refresh, s"]
    assert gate == {"value": [9.0, 15.0], "at most": 15.0, "passes": True}
    steps = [{**SHOWN, "published_s": [9.0, 9.5]}, {**SHOWN, "published_s": [1.0, None]}]
    found = m7_map_scale.judge_scale(_measured(refreshes=OTHERS[:-1] + steps), CONTROL, HISTORY)
    assert found["gates"]["slowest refresh, s"] == {"value": [9.0, None], "at most": 15.0, "passes": False}
    assert "Infinity" not in json.dumps(found)


def _committed(root: Path) -> None:
    for command in (["init", "-q", "--template="], ["add", "-A"], ["commit", "-q", "-m", "One"]):
        _git(root, "-c", "core.longpaths=true", "-c", "commit.gpgsign=false", *command)


def test_the_timed_tree_is_the_pinned_one_or_the_run_says_which_files_are_not(tmp_path: Path) -> None:
    deep = "/".join(["folder" * 8] * 6) + "/Deep.java"  # past the 260 characters Windows opens by default
    held = {"One.java": "class One {}\n", "Two.java": "class Two {}\n", deep: "class Deep {}\n"}
    base = Path(reachable_path(tmp_path, room=0))
    for path, text in held.items():
        _put(base, path.replace("/", os.sep), text)
    _committed(tmp_path)
    assert m7_map_scale.altered(tmp_path, "HEAD") == []
    pinned = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "No file, but one commit more to read")
    assert m7_map_scale.altered(tmp_path, pinned) == ["HEAD"]
    _git(tmp_path, "reset", "-q", "--soft", pinned)
    assert m7_map_scale.altered(tmp_path, pinned) == []
    _put(tmp_path, "Two.java", "class Two { }\n")
    _put(tmp_path, "Three.java", "class Three {}\n")
    (tmp_path / "One.java").unlink()
    assert m7_map_scale.altered(tmp_path, "HEAD") == ["One.java", "Three.java", "Two.java"]


def test_a_checkout_of_a_part_of_the_project_is_not_timed_as_all_of_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    altered, staged = m7_map_scale.altered, m7_map_scale.staged
    started = _sides(monkeypatch, heads=("", ""))
    monkeypatch.setattr(m7_map_scale, "altered", lambda root, revision, _seen: altered(root, revision))
    monkeypatch.setattr(m7_map_scale, "staged", staged)
    for path in ("README.txt", "src/One.java"):
        _put(tmp_path, path, "text\n")
    _committed(tmp_path)
    assert m7_map_scale.scale(tmp_path, "HEAD", 5)["verdict"] == "PASS"
    _git(tmp_path, "sparse-checkout", "set", "--no-cone", "/src/")
    assert not (tmp_path / "README.txt").exists() and altered(tmp_path, "HEAD") == []  # it is all that this checkout would hold
    found = m7_map_scale.scale(tmp_path, "HEAD", 5)
    assert (found["verdict"], found["first"]) == ("INVALID", ["sparse checkout"])
    _git(tmp_path, "sparse-checkout", "disable")
    assert m7_map_scale.scale(tmp_path, "HEAD", 5)["verdict"] == "PASS" and len(started) == 4
    _git(tmp_path, "read-tree", "--empty")  # each scan asks for what Git tracks, and here it would have less to do
    found = m7_map_scale.scale(tmp_path, "HEAD", 5)
    assert (found["verdict"], found["first"]) == ("INVALID", ["index"]) and len(started) == 4  # known before anything is timed
    assert altered(tmp_path, "HEAD") == ["index"]


def test_both_sides_say_which_files_they_went_through(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    _java(tmp_path)
    first, control = (m7_map_scale.side(tmp_path, 1, with_map=on)["java"] for on in (True, False))
    assert first == control and first["files"] == 28
    (tmp_path / "a/src/main/java/free/Free0.java").rename(tmp_path / "a/src/main/java/free/Free9.java")
    other = m7_map_scale.side(tmp_path, 1, with_map=False)["java"]
    assert (other["files"], other["lines"]) == (first["files"], first["lines"]) and other != first


@pytest.mark.usefixtures("history_git")
def test_the_timing_run_remembers_every_commit_that_it_read_a_history_of(tmp_path: Path) -> None:
    _java(tmp_path)
    _committed(tmp_path)
    pinned, workspace = _git(tmp_path, "rev-parse", "HEAD"), m7_map_scale.Watched(tmp_path)
    schedule = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True)
    assert schedule.start()["commits"] == 1 and workspace.heads == {pinned}
    assert schedule._map is not None
    schedule._map.close()
    _git(tmp_path, "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "One commit more to read")
    moved = _git(tmp_path, "rev-parse", "HEAD")
    assert m7_map_scale.history_child(workspace)["exit"] == 0 and workspace.heads == {pinned, moved}
    _git(tmp_path, "reset", "-q", "--soft", pinned)  # and the tree is the pinned one again when the run ends
    assert m7_map_scale.altered(tmp_path, "HEAD", {pinned, ""}) == ["HEAD"]  # a history whose commit could not be read
    assert m7_map_scale.altered(tmp_path, "HEAD", {pinned}) == [] and m7_map_scale.altered(tmp_path, "HEAD", workspace.heads) == ["HEAD"]


def test_a_side_hands_on_the_commits_whose_history_it_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    _java(tmp_path)
    nowhere = m7_map_scale.Watched(tmp_path)
    assert (nowhere.head(), nowhere.heads) == ("", {""})  # it is no repository yet
    _committed(tmp_path)
    head = _git(tmp_path, "rev-parse", "HEAD")
    assert [m7_map_scale.side(tmp_path, 1, with_map=on)["heads"] for on in (True, False)] == [[head], []]


def _reported_windows_git(git: Path) -> Path:
    """Identify the installation's native program without letting an inherited override vouch for it."""
    if git.name.casefold() != "git.exe":
        raise OSError(f"No verified Git executable at {git}")
    reported = subprocess.run(
        ["git.exe", "--exec-path"],
        executable=git,
        env={key: value for key, value in os.environ.items() if key != "GIT_EXEC_PATH"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=True,
    )
    directory = Path(reported.stdout.strip())
    native = directory / "git.exe"
    if not directory.is_absolute() or not native.is_file():
        raise OSError(f"No verified Git program in the executable directory reported by {git}")
    return native


def _verified_windows_git_launcher(native: Path) -> Path:
    message = f"No verified Git launcher for {native}"
    if len(native.parents) < 4:
        raise OSError(message)
    # Git for Windows places git-core under <install>/<toolchain>/libexec.
    launcher = native.parents[3] / "cmd" / "git.exe"
    try:
        if launcher.is_file() and not launcher.samefile(native) and _reported_windows_git(launcher).samefile(native):
            return launcher
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError(message) from exc
    raise OSError(message)


@contextmanager
def _history_git_environment() -> Iterator[None]:
    """Give the frozen timing harness its ordinary Git for Windows launcher and native child."""
    if sys.platform != "win32":
        yield
        return

    project_map._working_git.cache_clear()
    try:
        with pytest.MonkeyPatch.context() as environment:
            found = shutil.which("git")
            if found is None:
                raise OSError("No verified Git program on PATH")
            git = Path(found)
            native = _reported_windows_git(git)
            if git.samefile(native):
                inherited = os.environ.get("GIT_EXEC_PATH")
                # Session startup can remove GIT_EXEC_PATH while the native program remains first among Git candidates.
                if inherited and not Path(inherited).samefile(native.parent):
                    raise OSError("No verified Git executable directory for the inherited GIT_EXEC_PATH")
                launcher = _verified_windows_git_launcher(native)
                environment.setenv("PATH", str(launcher.parent), prepend=os.pathsep)
                environment.delenv("GIT_EXEC_PATH", raising=False)
                if not (found := shutil.which("git")) or not Path(found).samefile(launcher):
                    raise OSError(f"No verified Git launcher on PATH for {native}")

            selected = project_map.git_command("", "--version")
            if not selected or not Path(selected[0]).samefile(native):
                raise OSError(f"No verified Git program selected for {native}")
            yield
    finally:
        project_map._working_git.cache_clear()


@pytest.fixture
def history_git() -> Iterator[None]:
    with _history_git_environment():
        yield


@pytest.mark.parametrize(
    "lookup",
    ("ordinary", "hook", "hook-scrubbed", "hook-venv-prefix", "missing", "override", "launcher-missing", "launcher-mismatched")
    if sys.platform == "win32"
    else ("ordinary",),
)
def test_history_measurement_git_lookup_is_scoped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup: str) -> None:
    monkeypatch.delenv("GIT_EXEC_PATH", raising=False)
    if sys.platform == "win32":
        native = Path(_git(tmp_path, "--exec-path")) / "git.exe"
        launcher = native.parents[3] / "cmd" / "git.exe"
        if lookup.startswith("launcher-"):
            install = native.parents[3]
            isolated = tmp_path / "isolated-git"
            copied = isolated / native.relative_to(install)
            copied.parent.mkdir(parents=True)
            shutil.copyfile(native, copied)
            if lookup == "launcher-mismatched":
                wrong = isolated / launcher.relative_to(install)
                wrong.parent.mkdir()
                shutil.copyfile(native, wrong)
            # Keep the real installation’s DLLs reachable behind the isolated native program.
            path = [copied.parent, native.parents[2] / "bin"]
        else:
            path = {
                "ordinary": [launcher.parent],
                "hook": [native.parent, launcher.parent],
                "hook-scrubbed": [native.parent, launcher.parent],
                "hook-venv-prefix": [Path(sys.executable).parent, native.parent, launcher.parent],
                "missing": [tmp_path],
                "override": [launcher.parent],
            }[lookup]
        monkeypatch.setenv("PATH", os.pathsep.join(map(str, path)))
        if lookup == "hook":
            monkeypatch.setenv("GIT_EXEC_PATH", str(native.parent))
        if lookup == "override":
            shutil.copyfile(launcher, tmp_path / "git.exe")
            monkeypatch.setenv("GIT_EXEC_PATH", str(tmp_path))

    original = (os.environ["PATH"], os.environ.get("GIT_EXEC_PATH"))
    project_map._working_git.cache_clear()
    try:
        before = project_map.git_command(str(tmp_path), "--version")
        if lookup in {"missing", "override", "launcher-missing", "launcher-mismatched"}:
            expected = "verified Git"
            if lookup.startswith("launcher-"):
                assert before and Path(before[0]).samefile(copied)
                expected = "No verified Git launcher"
            with pytest.raises(OSError, match=expected), _history_git_environment():
                pytest.fail("Git lookup must be refused before measuring history")
        else:
            with _history_git_environment():
                first = shutil.which("git")
                chosen = project_map.git_command(str(tmp_path), "--version")[0]
                if sys.platform == "win32":
                    assert first is not None and Path(first).samefile(launcher)
                    assert Path(chosen).samefile(native)
                else:
                    assert first == chosen
                if lookup == "ordinary":
                    assert (os.environ["PATH"], os.environ.get("GIT_EXEC_PATH")) == original
                else:
                    assert os.environ["PATH"] == os.pathsep.join((str(launcher.parent), original[0]))
                    assert "GIT_EXEC_PATH" not in os.environ
        assert (os.environ["PATH"], os.environ.get("GIT_EXEC_PATH")) == original
        if sys.platform == "win32":
            assert project_map._working_git.cache_info().currsize == 0
        assert project_map.git_command(str(tmp_path), "--version") == before
    finally:
        project_map._working_git.cache_clear()


@pytest.mark.usefixtures("history_git")
def test_the_history_command_is_run_whole_and_its_peak_read(tmp_path: Path) -> None:
    _scale_repository(tmp_path)
    found = m7_map_scale.history_child(SavedFolder(tmp_path))
    assert found["exit"] == 0 and found["bytes"] > 40  # at least the one commit's id
    assert (found["peak_commit_bytes"] is not None) == (sys.platform == "win32")
    assert (found["peak_commit_bytes"] or 0) < (m7_map_scale.peak_commit() or 1)  # Git's, not this process's


@pytest.mark.usefixtures("history_git")
def test_what_a_process_did_is_kept_where_its_peak_cannot_be_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _java(tmp_path)
    _committed(tmp_path)
    monkeypatch.setattr(m7_map_scale, "peak_commit", Mock(side_effect=OSError("no")))
    side = m7_map_scale.side(tmp_path, 1, with_map=False)
    assert side["java"]["files"] == 28 and (side["peak_commit_bytes"], side["peak not read"]) == (None, "OSError: no")
    found = m7_map_scale.history_child(workspace)
    assert found["exit"] == 0 and found["bytes"] > 40 and found["peak_commit_bytes"] is None
    assert found.get("peak not read") == ("OSError: no" if sys.platform == "win32" else None)


def test_a_history_command_that_does_not_end_is_ended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    hangs = [sys.executable, "-c", "import sys, time; sys.stdout.write('half'); sys.stdout.flush(); time.sleep(60)"]
    monkeypatch.setattr(m7_map_scale, "git_command", lambda *_: hangs)
    monkeypatch.setattr(m7_map_scale, "HISTORY", 1.0, raising=False)
    began = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        m7_map_scale.history_child(SavedFolder(tmp_path))
    assert time.monotonic() - began < 30


@pytest.mark.skipif(sys.platform != "win32", reason="only there one program starts Git's own")
@pytest.mark.usefixtures("history_git")
def test_the_peak_of_a_program_that_starts_git_is_not_taken_for_gits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    native = Path(project_map.git_command(str(tmp_path), "--version")[0])
    launcher = _verified_windows_git_launcher(native)
    with monkeypatch.context() as environment:
        environment.setenv("PATH", str(launcher.parent), prepend=os.pathsep)
        selected = shutil.which("git")
        assert selected is not None and Path(selected).samefile(launcher)
        environment.setattr(m7_map_scale, "git_command", lambda *_: [selected, "--version"])
        with pytest.raises(OSError, match="not Git's"):
            m7_map_scale.history_child(SavedFolder(tmp_path))


def _sides(
    monkeypatch: pytest.MonkeyPatch,
    *,
    code: int | None = 0,
    moved: Sequence[str] = (),
    heads: tuple[str, str] = ("abc", "abc"),
    deleted: int | None = 1,
    dies: str = "map",
    silent: bool = False,
    fails: str = "",
    run: Mapping[str, Any] | None = None,
    **other: Any,
) -> list[list[str]]:
    """The scale run with its two processes, Git's command and the tree's check answered here. A process that dies was writing a line."""
    started: list[list[str]] = []

    def ran(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        started.append(list(argv))
        side = argv[argv.index("--side") + 1]
        said = _measured(heads=heads[:1], taken_in={"gone": deleted}, **(run or {})) if side == "map" else {**CONTROL, **other}
        lines = "a line before\n" + json.dumps(said) + "\n"
        if side != dies:
            return subprocess.CompletedProcess(argv, 0, lines, "why")
        lines = "" if silent else lines + '{"starts": [' if code != 0 else lines
        if code is None:
            raise subprocess.TimeoutExpired(argv, timeout, lines if sys.platform == "win32" else lines.encode())
        return subprocess.CompletedProcess(argv, code, lines, "why")

    monkeypatch.setattr(m7_map_scale, "run_command", ran)
    monkeypatch.setattr(m7_map_scale, "history_child", lambda workspace: workspace.heads.add(heads[1]) or HISTORY)
    monkeypatch.setattr(m7_map_scale, "altered", lambda _root, revision, seen: [*moved, *({*seen} - {revision})])
    monkeypatch.setattr(m7_map_scale, "staged", lambda _root, _revision: [])
    if fails:
        monkeypatch.setattr(m7_map_scale, fails, Mock(side_effect=OSError("no")))
    return started


def test_the_scale_run_starts_two_fresh_processes_with_one_schedule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = _sides(monkeypatch)
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert found["verdict"] == "PASS" and found["control"] == CONTROL
    _sides(monkeypatch, deleted=None)
    assert m7_map_scale.scale(tmp_path, "abc", 5)["verdict"] == "PASS"  # no history was read to its end, and the marks judge that
    assert [argv[argv.index("--side") + 1 :] for argv in started] == [
        [name, "--root", str(tmp_path), "--repeats", "5"] for name in ("map", "control")
    ]


@pytest.mark.parametrize(
    ("wrong", "says"),
    [
        ({"code": 3}, "stderr"),
        ({"code": None}, "stderr"),
        ({"code": 3, "dies": "control"}, "stderr"),
        ({"code": None, "dies": "control"}, "stderr"),
        ({"silent": True, "dies": "control"}, "stderr"),
        ({"wrong": ["OSError: no"]}, "stderr"),
        ({"run": {"wrong": ["OSError: no"]}}, "stderr"),
        ({"fails": "history_child"}, "wrong"),
        ({"fails": "altered"}, "wrong"),
        ({"fails": "machine"}, "wrong"),
        ({"moved": ["A.java"]}, "not the pinned tree"),
        ({"heads": ("abd", "abc")}, "not the pinned tree"),  # the map read the history of another commit
        ({"heads": ("abc", "abd")}, "not the pinned tree"),  # or Git's own command did
        ({"java": {"files": 12_000, "lines": 1_000_002}}, "not the same files"),
        ({"deleted": 0}, "no deleted path"),  # Git's list failed every scan alike, so that no two of them differ
    ],
)
def test_a_scale_run_that_measured_something_else_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: dict[str, Any], says: str
) -> None:
    _sides(monkeypatch, **wrong)
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert (found["verdict"], found["over when it broke off"]) == ("INVALID", {}) and says in found
    _sides(monkeypatch, **{**wrong, "run": {**wrong.get("run", {}), "refreshes": [{"published_s": [14.9, 15.1]}]}})
    found = m7_map_scale.scale(tmp_path, "abc", 5)  # a part of a run is not judged, but what stood over its mark is told
    assert (found["verdict"], found["over when it broke off"]) == ("INVALID", {"slowest refresh, s": [14.9, 15.1]}) and says in found
    _sides(monkeypatch, **{**wrong, "run": {**wrong.get("run", {}), "starts": [{"history_s": [90.0, None]}]}})
    assert m7_map_scale.scale(tmp_path, "abc", 5)["over when it broke off"] == {"slowest history, s": [90.0, None]}


def test_a_run_that_broke_off_says_what_it_left_of_its_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write that fails half-way is not undone, and the tree is not to be used again before it is put right."""
    _sides(monkeypatch, code=3, moved=["A.java"])
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert (found["verdict"], found["not the pinned tree"], found["first"], found["exit"]) == ("INVALID", 1, ["A.java"], 3)
    _sides(monkeypatch, code=3, fails="altered")
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert (found["verdict"], found["the tree could not be looked at"], found["exit"]) == ("INVALID", "OSError: no", 3)


def test_a_run_that_broke_off_after_both_sides_tells_what_the_map_added(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sides(monkeypatch, fails="altered", run={"peak_commit_bytes": 600 << 20})
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert found["verdict"] == "INVALID" and found["over when it broke off"].keys() == {"memory the map adds, MiB"}
    assert found["history_child"] == HISTORY and found["control"] == CONTROL  # each is kept, whatever fails after it


def test_a_side_that_said_nothing_leaves_no_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = _sides(monkeypatch, silent=True)
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert (found["verdict"], found["over when it broke off"], found["side"], len(started)) == ("INVALID", {}, "map", 1)


def _scale_repository(root: Path) -> list[str]:
    _put(root, "reports/m.json", json.dumps({"scale": {"root": "tree", "revision": "git:abc"}}))
    _committed(root)
    version = ".".join(platform.python_version_tuple()[:2])
    options = ["--platform", platform.system().lower(), "--python", version, "--repeats", "2"]
    return ["scale", *options, "--manifest", "reports/m.json", "--repository", str(root)]


def _scale_said(verdict: str, **other: str) -> dict[str, Any]:
    """What the scale run says, with the code that each of its processes read."""
    read = {side: {"read": other.get(side, m7_map_free.as_read())} for side in ("map", "control")}
    return {"verdict": verdict, "gates": {}, **(read if verdict != "INVALID" else {})}


@pytest.mark.parametrize(("verdict", "code"), [("PASS", 0), ("MISS", 1), ("INVALID", 1)])
def test_the_scale_command_puts_its_attempt_on_record_before_and_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, code: int
) -> None:
    arguments, record, during = _scale_repository(tmp_path), tmp_path / "reports" / "scale.json", []

    def scale(root: Path, revision: str, repeats: int) -> dict[str, Any]:
        during.append((root, revision, repeats, json.loads(record.read_text(encoding="utf-8"))["attempts"][0]["state"]))
        return _scale_said(verdict)

    monkeypatch.setattr(m7_map_scale, "scale", scale)
    assert m7_map.main(arguments) == code
    assert m7_map.main(arguments) == code
    assert during[0] == (tmp_path / "tree", "abc", 2, "started")
    attempts = json.loads(record.read_text(encoding="utf-8"))["attempts"]
    assert [(one["state"], one["result"]["verdict"]) for one in attempts] == [("complete", verdict)] * 2


@pytest.mark.parametrize("verdict", ["PASS", "MISS"])
@pytest.mark.parametrize("which", ["map", "control", "changed at the end", "put back by the end"])
def test_a_run_whose_processes_read_different_code_has_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str, verdict: str
) -> None:
    """A file can be saved before one process starts, and be put back before the next one does."""
    arguments, now = _scale_repository(tmp_path), {"code": m7_map.code(), "saved": 1}
    monkeypatch.setattr(m7_map_free, "code", lambda: now["code"])
    monkeypatch.setattr(m7_map_free, "last_saved", lambda: now["saved"])
    said = _scale_said(verdict, **({which: "hex:0"} if which in ("map", "control") else {}))

    def scale(*_: object) -> dict[str, Any]:
        now.update({"changed at the end": {"code": {"src": "hex:0"}}, "put back by the end": {"saved": 2}}.get(which, {}))
        return said

    monkeypatch.setattr(m7_map_scale, "scale", scale)
    assert m7_map.main(arguments) == 1
    [attempt] = json.loads((tmp_path / "reports" / "scale.json").read_text(encoding="utf-8"))["attempts"]
    assert attempt["state"] == "complete" and attempt["result"]["verdict"] == "INVALID" and "not one code" in attempt["result"]


@pytest.mark.parametrize("side", ["map", "control"])
def test_each_process_says_which_code_it_read_before_it_measured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], side: str
) -> None:
    read = m7_map_free.as_read()

    def measured(*_: object, with_map: bool) -> dict[str, Any]:
        monkeypatch.setattr(m7_map_free, "code", lambda: {"src": "changed since"})
        return {"with_map": with_map}

    monkeypatch.setattr(m7_map_scale, "side", measured)
    assert m7_map.main(["scale", "--side", side, "--root", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {"with_map": side == "map", "read": read}


def test_a_file_that_was_changed_and_put_back_says_so(tmp_path: Path) -> None:
    for name in ("src/a.py", "tools/b.py", "docs/c.md"):
        _put(tmp_path, name, "x = 1\n")
    _committed(tmp_path)
    for place, when in (("src/a.py", 1000), ("tools/b.py", 2000), ("docs/c.md", 3000)):
        os.utime(tmp_path / place, (when, when))
    assert m7_map_free.last_saved(tmp_path) == 2000 * 10**9
    (tmp_path / "src/a.py").write_bytes((tmp_path / "src/a.py").read_bytes())
    assert m7_map_free.last_saved(tmp_path) > 3000 * 10**9


@pytest.mark.parametrize(("ago", "runs"), [(59, False), (61, True)])
def test_no_timing_run_begins_on_code_that_was_just_saved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ago: int, runs: bool) -> None:
    """This process read its files some seconds ago, and one of them may have been put back since."""
    arguments, begun = _scale_repository(tmp_path), Mock()
    monkeypatch.setattr(m7_map_free, "STILL", 60)
    monkeypatch.setattr(m7_map_free, "last_saved", lambda: time.time_ns() - ago * 10**9)  # that old when it is looked at
    begun.return_value = _scale_said("INVALID")
    monkeypatch.setattr(m7_map_scale, "scale", begun)
    if runs:
        assert m7_map.main(arguments) == 1
    else:
        with pytest.raises(SystemExit, match="saved within the last minute"):
            m7_map.main(arguments)
    assert begun.called == runs and (tmp_path / "reports" / "scale.json").exists() == runs


@pytest.mark.parametrize("when", ["before the commit is looked at", "before the quiet minute is looked for", "after both"])
def test_a_file_that_is_saved_while_a_timing_run_is_prepared_leaves_no_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """This process has read its files by then. Either one of the looks refuses the run, or its processes read something else than was taken."""
    arguments, now = _scale_repository(tmp_path), {"saved": 1}
    changed, still = m7_map.uncommitted, m7_map_free.lain_still
    begun = Mock(side_effect=lambda *_: _scale_said("PASS"))

    def saved(here: str) -> None:
        if here == when:
            now["saved"] = time.time_ns()

    def looked(*parts: Any) -> Any:
        saved("before the commit is looked at")
        return changed(*parts)

    def quiet() -> int:
        saved("before the quiet minute is looked for")
        found = still()
        saved("after both")
        return found

    monkeypatch.setattr(m7_map_free, "STILL", 60)
    monkeypatch.setattr(m7_map_free, "last_saved", lambda: now["saved"])
    monkeypatch.setattr(m7_map, "uncommitted", looked)
    monkeypatch.setattr(m7_map_free, "lain_still", quiet)
    monkeypatch.setattr(m7_map_scale, "scale", begun)
    if when != "after both":
        with pytest.raises(SystemExit, match="saved within the last minute"):
            m7_map.main(arguments)
        assert not begun.called
        return
    assert m7_map.main(arguments) == 1
    [attempt] = json.loads((tmp_path / "reports" / "scale.json").read_text(encoding="utf-8"))["attempts"]
    assert attempt["result"]["verdict"] == "INVALID" and "not one code" in attempt["result"]


@pytest.mark.usefixtures("history_git")
def test_the_scale_command_times_a_small_project_in_its_two_real_processes(tmp_path: Path) -> None:
    """Too small for a verdict, but each process and Git's command come to their end, and all of them read one code."""
    arguments, tree = _scale_repository(tmp_path), tmp_path / "tree"
    _java(tree)
    _put(tree, "Gone.java", "class Gone {}\n")
    _committed(tree)
    (tree / "Gone.java").unlink()
    _git(tree, "-c", "commit.gpgsign=false", "commit", "-q", "-a", "-m", "Two")
    pin = {"scale": {"root": "tree", "revision": "git:" + _git(tree, "rev-parse", "HEAD")}}
    _put(tmp_path, "reports/m.json", json.dumps(pin))
    before = _bytes(tree)
    # In a process of its own, as it is used: what a run read is every file of the harness that is loaded, and other tests load more of them.
    start = "import sys; from tools.plan12_memory import m7_map, m7_map_free; m7_map_free.STILL = 0; sys.exit(m7_map.main(sys.argv[1:]))"
    ran = subprocess.run(
        [sys.executable, "-c", child_tripwire.PRELUDE + start, *arguments, "--repeats", "1"],
        cwd=m7_map.REPOSITORY,
        env=child_tripwire.environment(os.environ.copy(), tmp_path / "child.jsonl"),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert ran.returncode == 1, ran.stderr
    child_tripwire.assert_no_real_adapter_access(tmp_path / "child.jsonl")
    [attempt] = json.loads((tmp_path / "reports" / "scale.json").read_text(encoding="utf-8"))["attempts"]
    found = attempt["result"]
    assert attempt["state"] == "complete" and "gates" in found, found
    assert found["map"]["read"] == found["control"]["read"] == attempt["read"]
    assert found["map"]["wrong"] == found["map"]["failed_scans"] == [] and found["history_child"]["exit"] == 0
    assert all(one["parsed"] >= 0 for what in ("starts", "refreshes") for one in found["map"][what])
    assert not found["gates"]["Java lines"]["passes"] and found["gates"]["history command ended"]["passes"]
    assert _bytes(tree) == before


def test_what_a_run_measured_is_kept_although_the_look_at_the_code_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arguments = _scale_repository(tmp_path)
    monkeypatch.setattr(m7_map_scale, "scale", Mock(return_value=_scale_said("MISS")))
    monkeypatch.setattr(m7_map_free, "as_read", Mock(side_effect=["hex:0", OSError("no")]))
    with pytest.raises(OSError, match="no"):
        m7_map.main(arguments)
    [attempt] = json.loads((tmp_path / "reports" / "scale.json").read_text(encoding="utf-8"))["attempts"]
    assert (attempt["state"], attempt["error"], attempt["result"]["verdict"]) == ("failed", "OSError: no", "MISS")


@pytest.mark.parametrize("command", [["scale", "--side", "map", "--root", "none"], ["compare", "--practice"]])
def test_no_map_of_another_checkout_is_measured(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: list[str]) -> None:
    """As it would be where the environment names another folder for it."""
    begun = Mock(side_effect=AssertionError("a real run was about to start"))
    monkeypatch.setattr(m7_map_scale, "side", begun)
    monkeypatch.setattr(m7_map_free, "measure", begun)
    monkeypatch.setattr(project_map, "__file__", str(tmp_path / "src/context_engine/project_map.py"))
    with pytest.raises(SystemExit, match="not the one of this checkout"):
        m7_map.main(command)


def test_the_scale_command_records_why_an_attempt_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def scale(*_: object) -> dict[str, Any]:
        raise OSError("the disk is full")

    monkeypatch.setattr(m7_map_scale, "scale", scale)
    with pytest.raises(OSError, match="full"):
        m7_map.main(_scale_repository(tmp_path))
    attempt = json.loads((tmp_path / "reports" / "scale.json").read_text(encoding="utf-8"))["attempts"][0]
    assert (attempt["state"], attempt["error"]) == ("failed", "OSError: the disk is full")


def test_the_scale_command_says_its_verdict_although_the_record_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments = _scale_repository(tmp_path)
    monkeypatch.setattr(m7_map_scale, "scale", Mock(return_value=_scale_said("MISS")))
    monkeypatch.setattr(m7_map, "record", Mock(side_effect=[None, OSError("the disk is full")]))
    with pytest.raises(OSError, match="full"):
        m7_map.main(arguments)
    assert json.loads(capsys.readouterr().out)["verdict"] == "MISS"


@pytest.mark.parametrize(("option", "value", "why"), [("--platform", "plan9", "not plan9"), ("--python", "2.7", "with 2.7$")])
def test_the_scale_command_refuses_another_machine_than_it_names(tmp_path: Path, option: str, value: str, why: str) -> None:
    arguments = _scale_repository(tmp_path)
    arguments[arguments.index(option) + 1] = value
    with pytest.raises(SystemExit, match=why):
        m7_map.main(arguments)
    assert not (tmp_path / "reports" / "scale.json").exists()


def test_the_scale_command_refuses_code_that_is_not_committed(tmp_path: Path) -> None:
    arguments = _scale_repository(tmp_path)
    _put(tmp_path, "tools/new.py", "")
    with pytest.raises(SystemExit, match="changed since the commit"):
        m7_map.main(arguments)
