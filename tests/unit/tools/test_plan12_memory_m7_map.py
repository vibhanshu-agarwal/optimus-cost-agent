"""Plan 12.23 CP1: the answer keys, what is wrong with a set of them, how the sealed sets are drawn by lot, and what the harness may print."""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Mapping
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from tools.plan12_memory import m7_map
from tools.plan12_memory.m7_map_keys import Project, check_keys, draw, load_keys, lot, open_project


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


def _wrong(tmp_path: Path, *cases: Mapping[str, Any], practice: bool = False) -> list[str]:
    path = tmp_path / "keys.json"
    path.write_text(json.dumps({"schema": "plan12-memory-m7-map.keys.v1", "snapshot": "0" * 40, "cases": cases}), encoding="utf-8")
    return check_keys(load_keys(path, "optimus"), PROJECT, practice=practice)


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


def test_keys_refuse_a_checkout_that_someone_changed(repository: tuple[Path, Path, dict[str, Any]]) -> None:
    base, _root, manifest = repository
    open_project(manifest, "optimus", base)
    (base / "work/trees/optimus/src/shop/a.py").write_text("changed = True\n", encoding="utf-8")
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
