"""Plan 12.23 CP1: the answer keys, what is wrong with a set of them, how the sealed sets are drawn by lot, and what the harness may print."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from context_engine.context_pack import assemble_pack
from context_engine.project_map import LIMITS, ProjectMap
from context_engine.retrieval import Hit, Ranked
from optimus.guardrails.file_policy import FilePolicy, reachable_path
from tools.plan12_memory import m7_map, m7_map_scale
from tools.plan12_memory.m7_map_compare import Arms, Call, arms
from tools.plan12_memory.m7_map_keys import Fact, Line, Project, check_keys, draw, load_keys, lot, open_project
from tools.plan12_memory.m7_map_score import Outcome, Part, families, judge, pack_parts, tool_parts
from tools.plan12_memory.m7_map_shown import named, shown
from tools.plan12_memory.m7_map_workspace import SavedFolder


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


def _arms(prompt: str, found: Sequence[str] = (), symbols: Sequence[str] = ()) -> tuple[Arms, list[str]]:
    """The calls of both arms where SEARCH finds these files and SYMBOLS those. RELATED gives back what it was asked."""
    asked: list[str] = []

    def run(tool: str, argument: str) -> str:
        asked.append(f"{tool} {argument}")
        paths = {"SEARCH": found, "SYMBOLS": symbols}.get(tool, ())
        return "\n".join(["Scope: all.", *(f"{path}:1-9 Thing: class Thing" for path in paths)])

    return arms(prompt, run, ADMITTED, lambda path: f"page of {path}"), asked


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


# --- the scale run's instruments --------------------------------------------------------------------------------------------


def test_the_loop_probe_sees_a_thread_that_holds_the_interpreter() -> None:
    held = 0.12

    def work() -> None:
        time.sleep(0.05)
        until = time.perf_counter() + held
        while time.perf_counter() < until:
            sum(range(2_000_000))  # one long call that never lets another thread run

    quiet = m7_map_scale.loop_delays(lambda: time.sleep(0.2))
    late = m7_map_scale.loop_delays(work)
    assert len(quiet) >= 5
    assert max(late) > max(quiet)
    assert max(late) > 0.01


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


# --- whether an arm showed a fact -------------------------------------------------------------------------------------------------------

HASH = "4c04818d" * 5
OTHER = "9e8d7c6b" * 5


def _asked(relation: str, start: str, end: str, *proof: Line, also: tuple[str, ...] = (), aliases: tuple[str, ...] = ()) -> Fact:
    return Fact(relation, start, end, "from", aliases, also, "", proof)


@pytest.mark.parametrize(
    ("line", "relation", "start", "end"),
    [
        ("src/a/x.py imports src/b/y.py (line 3), src/b/z.py (line 4)", "imports", "src/a/x.py", "src/b/z.py"),
        ("src/b/y.py is imported by src/a/w.py:1, src/a/x.py:2", "imports", "src/a/x.py", "src/b/y.py"),
        ("src/b/y.py is imported by the tests tests/test_y.py:2", "tests", "tests/test_y.py", "src/b/y.py"),
        ("p/Two.java names, as same-package candidates, p/One.java (line 9)", "imports", "p/Two.java", "p/One.java"),
        ("p/One.java is named, as a same-package candidate, by the tests p/TestOne.java:7", "tests", "p/TestOne.java", "p/One.java"),
        ("src/a relies on src/b/y.py (imported at x.py:3)", "depends", "src/a", "src/b"),
        ("src/b is used by src/a/x.py:3 (imports y.py)", "depends", "src/a", "src/b"),
        ("src/a/x.py imports src/b/y.py (line 3)", "depends", "src/a", "src/b"),
        ('src/b/y.py is named in docs/guide.md:3 under "Use"', "names", "docs/guide.md", "src/b/y.py"),
        ("docs/guide.md names src/b/y.py (line 3)", "names", "docs/guide.md", "src/b/y.py"),
        ("docs/guide.md names docs/decisions/ADR-001-carts.md (line 3)", "names", "docs/guide.md", "ADR-001"),
        ("docs/guide.md mentions #12 (line 4), Plan 12.3 (line 9)", "refers", "docs/guide.md", "Plan 12.3"),
        (f"{HASH} 2023-10-02 Trim the principal (#12)", "refers", HASH, "#12"),
        ('docs/decisions/README.md:4 lists the status of ADR-001 as "**Accepted** 2026-01-02"', "status", "ADR-001", "accepted"),
        ('ADR-002 replaces ADR-001, wholly or in part: "replaces 001" (docs/decisions/README.md:5)', "replaces", "ADR-002", "ADR-001"),
        (f"Commits that changed src/a/x.py, newest first:\n{HASH} 2023-10-02 Trim", "commit", HASH, "src/a/x.py"),
        ("src/a holds src/a/x.py", "member", "src/a/x.py", "src/a"),
        ("Files of src/b are imported by the tests tests/a/test_y.py:2 (y.py)", "depends", "tests/a", "src/b"),
        ("Files of p/b are named, as same-package candidates, by the tests p/a/TestY.java:2 (Y.java)", "tests", "p/a/TestY.java", "p/b"),
        (f"ADR-001 is named by commit {HASH}, which changed src/a/x.py. No status was found for it", "commit", HASH, "src/a/x.py"),
        (f"ADR-001 is named by commit {HASH}, which changed src/a/x.py. No status was found for it", "refers", HASH, "ADR-001"),
        (f"docs/log.md:3: {HASH[:9]} changed src/a/x.py, and {OTHER[:9]} too", "commit", OTHER, "src/a/x.py"),  # a document's own line
        ('ADR-001 names src/a/x.py at docs/a.md:3. Its status in docs/b.md:4 is "Accepted"', "status", "ADR-001", "Accepted"),
        ('The record itself says, at docs/decisions/ADR-001-carts.md:3: "Accepted; ADR-002 later"', "status", "ADR-001", "Accepted"),
    ],
)
def test_a_line_that_names_both_ends_and_the_relation_shows_a_fact(line: str, relation: str, start: str, end: str) -> None:
    assert shown(_asked(relation, start, end), [Call("RELATED", "", line)], "")


@pytest.mark.parametrize(
    ("line", "relation", "start", "end"),
    [
        ("src/b/y.py imports src/a/x.py (line 3)", "imports", "src/a/x.py", "src/b/y.py"),  # the other way round
        ("src/b/y.py is imported by src/a/x.py.old:2", "imports", "src/a/x.py", "src/b/y.py"),  # another file
        ("src/b/y.py is imported by lib/src/a/x.py:2", "imports", "src/a/x.py", "src/b/y.py"),
        ("src/a relies on src/b/deep/y.py (imported at x.py:3)", "depends", "src/a", "src/b"),  # a folder below it
        ("src/a relies on src/bb/y.py (imported at x.py:3)", "depends", "src/a", "src/b"),
        ("src/a/x.py imports src/b/y.py (line 3)", "imports", "src/a", "src/b"),  # a folder counts only between modules
        ("docs/guide.md names src/b/y.py (line 3)", "imports", "docs/guide.md", "src/b/y.py"),  # another relation
        ("docs/guide.md mentions #123 (line 4)", "refers", "docs/guide.md", "#12"),
        ("4c0481 2023-10-02 Trim the principal (#12)", "refers", HASH, "#12"),  # six characters
        ("Commits that changed files of src/a, newest first:\n" + HASH + " 2023-10-02 Trim", "commit", HASH, "src/a/x.py"),
        ('docs/decisions/README.md:4 lists the status of ADR-001 as "Proposed"', "status", "ADR-001", "Accepted"),
        ('docs/decisions/README.md:4 lists the status of ADR-002 as "Accepted"', "status", "ADR-001", "Accepted"),
        ("ADR-002 replaces ADR-001, wholly or in part", "replaces", "ADR-001", "ADR-002"),
        # what is said of one decision says nothing of another that it names
        ('docs/decisions/README.md:4 lists the status of ADR-002 as "Accepted; replaces ADR-001"', "status", "ADR-001", "Accepted"),
        (
            'ADR-002 names src/a/x.py at docs/a.md:3. Its status in docs/b.md:4 is "Accepted, after ADR-001"',
            "status",
            "ADR-001",
            "Accepted",
        ),
        ('The record itself says, at docs/decisions/ADR-002-x.md:3: "Accepted; replaces ADR-001"', "status", "ADR-001", "Accepted"),
        # nor do the words that a row quotes: a subject, a heading or a sentence may name anything
        (
            f"Commits that changed src/a/x.py, newest first:\n{HASH} 2023-10-02 Repair what {OTHER} broke (#12)",
            "commit",
            OTHER,
            "src/a/x.py",
        ),
        (f"{HASH} 2023-10-02 Repair what {OTHER} broke (#12)", "refers", OTHER, "#12"),
        (
            f'ADR-001 is named by commit {HASH}, which changed src/a/x.py. Its status in docs/b.md:4 is "Done at {OTHER}"',
            "commit",
            OTHER,
            "src/a/x.py",
        ),
        (f'ADR-001 is recorded as delivered in docs/b.md:4, commit {HASH}: "Delivered"', "commit", HASH, "docs/b.md"),
        ('src/b/y.py is named in docs/guide.md:3 under "As docs/other.md says", docs/z.md:1', "names", "docs/other.md", "src/b/y.py"),
        ('ADR-003 replaces ADR-002, wholly or in part: "replaces ADR-002, not ADR-001" (docs/b.md:5)', "replaces", "ADR-003", "ADR-001"),
    ],
)
def test_a_line_that_says_something_else_does_not_show_a_fact(line: str, relation: str, start: str, end: str) -> None:
    assert not shown(_asked(relation, start, end), [Call("RELATED", "", line)], "")


# What a page says where it found nothing, by the way the question goes and the relation that is missing.
ABSENT = [
    ("structure", "imports", "src/a/x.py", "No import of a project file was found in src/a/x.py."),
    ("reverse", "imports", "src/a/x.py", "No import of src/a/x.py was found outside tests in the project's 9 Python files."),
    ("reverse", "tests", "src/a/x.py", "No test that imports src/a/x.py was found in the project's 9 Python test files."),
    ("reverse", "tests", "p/A.java", "No test that imports p/A.java, or names it in its own package, was found in the project's 9 files."),
    ("relies-on", "depends", "src/a relies-on", "No import of a file outside it was found in src/a."),
    ("relies-on", "depends", "src/a relies-on", "No import of a file outside it was found in src/a, tests aside."),
    ("relies-on", "imports", "src/a relies-on", "No import of a file outside it was found in src/a."),
    ("used-by", "depends", "src/a used-by", "No import of a file in src/a was found outside it, tests aside."),
    ("used-by", "tests", "src/a used-by", "No test that imports a file of src/a was found."),
    ("used-by", "tests", "p/a used-by", "No test that imports a file of p/a, or names it in its own package, was found."),
    ("structure", "names", "src/a/x.py", "No document that names src/a/x.py was found in the project's 9 Markdown files."),
    ("history", "names", "src/a/x.py", "No document that names src/a/x.py was found in the project's 9 Markdown files."),
    ("history", "commit", "src/a/x.py", "No commit that changed src/a/x.py was found in all 9 commits."),
    ("history", "status", "ADR-001", "No status was found for ADR-001."),
    ("history", "replaces", "ADR-001", "No statement that ADR-001 replaces a decision or is replaced was found."),
    ("history", "refers", "ADR-001", "No commit subject that names ADR-001 was found."),
]


@pytest.mark.parametrize(("side", "relation", "end", "said"), ABSENT)
def test_an_absence_is_shown_only_by_the_sentence_that_answers_the_question(side: str, relation: str, end: str, said: str) -> None:
    def holds(line: str, side: str = side, relation: str = relation) -> bool:
        return shown(_asked("none", relation, end), [Call("RELATED", "", line)], "", side)

    assert holds(said)
    target = end.partition(" ")[0]
    same = {line.replace(name.partition(" ")[0], target) for way, missing, name, line in ABSENT if (way, missing) == (side, relation)}
    others = {line.replace(name.partition(" ")[0], target) for _way, _missing, name, line in ABSENT} - same
    asked_there = (
        {"No document that names"} if relation == "names" else {"No import of a file outside it"} if side == "relies-on" else set()
    )
    assert not [line for line in others if holds(line) and not any(line.startswith(start) for start in asked_there)]
    assert not holds(said.replace(target, f"{target}x")) and not holds(said.replace(target, f"lib/{target}"))
    assert not holds("") and not holds(said, side="") and not holds(said, relation="member")
    assert not holds(f"docs/a.md:3 {said}")  # a heading that a page quotes says nothing of its own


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
        return shown(_asked("member", path, "src/a"), [Call(tool, "src/a", text)], "")

    assert told("src/a/x.py", "RELATED", "src/a holds:\nsrc/a/x.py\nsrc/a/y.py")
    assert told("src/a/x.py", "LIST", listed) and told("src/a/y.py", "LIST", listed) and told("setup.py", "LIST", top)
    assert not told(".setup.py", "LIST", top)
    assert not told("src/a/z.py", "LIST", listed) and not told("src/b/x.py", "LIST", listed) and not told("src/a/deep/x.py", "LIST", listed)
    assert not told("src/a/x.py", "SEARCH", listed)  # only a listing puts them together
    empty = "Nothing the file policy admits is listed under src/a/. Excluded files are not shown here."
    assert not told("src/a/x.py", "LIST", empty)
    assert named(_asked("member", "src/a/x.py", "src/a"), [Call("LIST", "src/a", listed)], "")


def test_a_commit_block_ends_with_its_last_commit() -> None:
    text = f"Commits that changed src/a/x.py, newest first:\n{HASH} 2023-10-02 Trim\nNo document that names src/a/x.py was found.\n{COMMITS[0]} 2023-10-01 Other"
    assert shown(_asked("commit", HASH[:40], "src/a/x.py"), [Call("RELATED", "", text)], "")
    assert not shown(_asked("commit", COMMITS[0], "src/a/x.py"), [Call("RELATED", "", text)], "")
    assert shown(_asked("commit", COMMITS[1], "src/a/x.py", also=(HASH,)), [Call("RELATED", "", text)], "")  # a commit inside the merge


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
    return SavedFolder(root)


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


@pytest.mark.parametrize("kind", m7_map_scale.CHANGES)
def test_a_change_is_undone_to_the_byte(tmp_path: Path, kind: str) -> None:
    corpus = m7_map_scale.Corpus(_java(tmp_path))
    corpus.scan()
    before = _bytes(tmp_path)
    file, target = next(corpus.changes(kind))
    shown_file, gone, back = m7_map_scale.change(corpus, kind, file, target)
    text = corpus.place(shown_file).read_text(encoding="utf-8")
    assert f"import {corpus.types[target]};" in text and text.index("package ") < text.index("import ")
    assert (gone == file and not corpus.place(file).exists()) if kind == "rename" else gone == ""
    back()
    assert _bytes(tmp_path) == before


def test_the_schedule_measures_the_map_and_its_control_takes_the_same_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "STAND_IN", 4)
    monkeypatch.setattr(m7_map_scale, "LOOKUPS", 5)
    workspace = _java(tmp_path)
    corpus = m7_map_scale.Corpus(workspace)
    before = _bytes(tmp_path)
    found = m7_map_scale.Schedule(workspace, corpus, with_map=True).run(2)
    assert [one["kind"] for one in found["refreshes"]] == ["save", "save", "add importer", "add importer", "rename", "rename"]
    assert all(one["published_s"] < 15 and one["lookup_ms"] > 0 for one in found["refreshes"]), found["refreshes"]
    assert len(found["starts"]) == 2 and all(one["source_s"] <= one["history_s"] for one in found["starts"])
    assert [one["state"] for one in found["starts"]] == ["ready", "ready"]
    assert found["warm"]["settled"] and found["warm_beside_the_stand_in"]["settled"]
    assert (found["warm"]["lookups"], found["warm"]["with_expected"], found["warm"]["late"]) == (5, 5, 0)
    assert found["warm_beside_the_stand_in"]["lookups"] == 5
    assert found["busy"]["lookups"] >= 6
    control = m7_map_scale.Schedule(workspace, corpus, with_map=False).run(2)
    assert control["wake"].keys() == found["wake"].keys() == {"start", "refresh"}
    assert "warm" not in control
    assert _bytes(tmp_path) == before


def test_the_schedule_says_that_a_start_left_no_map(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m7_map_scale, "ProjectMap", lambda workspace: ProjectMap(workspace, limits=replace(LIMITS, files=1)))
    workspace = _java(tmp_path)
    start = m7_map_scale.Schedule(workspace, m7_map_scale.Corpus(workspace), with_map=True).start()
    assert (start["state"], start["history"]) == ("unavailable", "")


def _start(
    source: float = 60.0, history: float = 61.0, state: str = "ready", said: str = "Git history read: all 9 commits."
) -> dict[str, Any]:
    return {"source_s": source, "history_s": history, "state": state, "history": said}


def _measured(**change: Any) -> dict[str, Any]:
    run = {
        "starts": [_start()] * 5,
        "refreshes": [{"published_s": 8.0, "lookup_ms": 250.0}] * 15,
        "warm": {"lookups": 100, "with_expected": 95, "p95_ms": 200.0, "worst_ms": 240.0, "settled": True},
        "warm_beside_the_stand_in": {"p95_ms": 249.0, "worst_ms": 250.0, "settled": True},
        "busy": {"lookups": 20, "worst_ms": 250.0},
        "wake": {"start": {"p99_ms": 50.0, "worst_ms": 250.0}, "refresh": {"p99_ms": 1.0, "worst_ms": 2.0}},
        "java": {"files": 12_000, "lines": 1_000_001},
        "peak_commit_bytes": 484 << 20,
    }
    return {**run, **change}


CONTROL = {"peak_commit_bytes": 100 << 20}
HISTORY = {"exit": 0, "peak_commit_bytes": 1}
WARM = {"lookups": 100, "with_expected": 95, "p95_ms": 1.0, "worst_ms": 1.0, "settled": True}


def test_a_scale_run_that_just_meets_every_mark_passes() -> None:
    assert m7_map_scale.judge_scale(_measured(), CONTROL, HISTORY, 5)["verdict"] == "PASS"


@pytest.mark.parametrize(
    ("change", "mark"),
    [
        ({"starts": [_start()] * 4 + [_start(120.1, 121.0)]}, "slowest start to source map, s"),
        ({"starts": [_start(history=180.1)] * 5}, "slowest history, s"),
        ({"starts": [_start()] * 4}, "starts with a map and its history"),
        ({"starts": [_start()] * 4 + [_start(state="unavailable")]}, "starts with a map and its history"),
        ({"starts": [_start()] * 5 + [_start(said="")]}, "starts with a map and its history"),
        (
            {"starts": [_start()] * 4 + [_start(said="No Git history: no commit could be read in time.")]},
            "starts with a map and its history",
        ),
        ({"starts": [_start()] * 4 + [_start(said="")]}, "starts with a map and its history"),
        ({"warm": {**WARM, "settled": False}}, "warm lookups after the last scan"),
        ({"warm_beside_the_stand_in": {**WARM, "settled": False}}, "warm lookups after the last scan"),
        ({"refreshes": [{"published_s": 8.0, "lookup_ms": 1.0}] * 14 + [{"not_shown": [], "lookup_ms": 1.0}]}, "slowest refresh, s"),
        ({"refreshes": [{"published_s": 8.0, "lookup_ms": 1.0}] * 14 + [{"published_s": 8.0, "lookup_ms": 250.1}]}, "slowest lookup, ms"),
        ({"warm": {**WARM, "with_expected": 94}}, "warm lookups with the expected row"),
        ({"warm": {**WARM, "p95_ms": 200.1, "worst_ms": 201.0}}, "warm lookup p95, ms"),
        ({"busy": {"lookups": 20, "worst_ms": 250.1}}, "slowest lookup, ms"),
        ({"warm_beside_the_stand_in": {**WARM, "worst_ms": 250.1}}, "slowest lookup, ms"),
        ({"busy": {"lookups": 19, "worst_ms": 1.0}}, "lookups during a scan"),
        ({"wake": {"start": {"p99_ms": 50.1, "worst_ms": 60.0}}}, "wake delay p99, ms"),
        ({"java": {"files": 1, "lines": 1_000_000}}, "Java lines"),
        ({"peak_commit_bytes": (484 << 20) + (1 << 18)}, "memory the map adds, MiB"),
        ({"peak_commit_bytes": None}, "memory the map adds, MiB"),
    ],
)
def test_one_missed_scale_mark_fails_by_itself(change: dict[str, Any], mark: str) -> None:
    found = m7_map_scale.judge_scale(_measured(**change), CONTROL, HISTORY, 5)
    assert found["verdict"] == "MISS"
    assert [name for name, gate in found["gates"].items() if not gate["passes"]] == [mark]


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
    _put(tmp_path, "Two.java", "class Two { }\n")
    _put(tmp_path, "Three.java", "class Three {}\n")
    (tmp_path / "One.java").unlink()
    assert m7_map_scale.altered(tmp_path, "HEAD") == ["One.java", "Three.java", "Two.java"]


def test_the_history_command_is_run_whole_and_its_peak_read(tmp_path: Path) -> None:
    _scale_repository(tmp_path)
    found = m7_map_scale.history_child(SavedFolder(tmp_path))
    assert found["exit"] == 0 and found["bytes"] > 40  # at least the one commit's id
    assert (found["peak_commit_bytes"] is not None) == (sys.platform == "win32")


def _sides(monkeypatch: pytest.MonkeyPatch, *, code: int = 0, moved: Sequence[str] = ()) -> list[list[str]]:
    """The scale run with its two processes, Git's command and the tree's check answered here."""
    started: list[list[str]] = []

    def run(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        started.append(list(argv))
        said = _measured() if argv[argv.index("--side") + 1] == "map" else CONTROL
        return subprocess.CompletedProcess(argv, code, "a line before\n" + json.dumps(said) + "\n", "why")

    monkeypatch.setattr(m7_map_scale, "run_command", run)
    monkeypatch.setattr(m7_map_scale, "history_child", lambda _workspace: HISTORY)
    monkeypatch.setattr(m7_map_scale, "altered", lambda _root, _revision: list(moved))
    return started


def test_the_scale_run_starts_two_fresh_processes_with_one_schedule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = _sides(monkeypatch)
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert found["verdict"] == "PASS" and found["control"] == CONTROL
    assert [argv[argv.index("--side") + 1 :] for argv in started] == [
        [name, "--root", str(tmp_path), "--repeats", "5"] for name in ("map", "control")
    ]


@pytest.mark.parametrize(("wrong", "says"), [({"code": 3}, "stderr"), ({"moved": ["A.java"]}, "not the pinned tree")])
def test_a_scale_run_that_measured_something_else_is_invalid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrong: dict[str, Any], says: str
) -> None:
    _sides(monkeypatch, **wrong)
    found = m7_map_scale.scale(tmp_path, "abc", 5)
    assert found["verdict"] == "INVALID" and says in found


def _scale_repository(root: Path) -> list[str]:
    _put(root, "reports/m.json", json.dumps({"scale": {"root": "tree", "revision": "git:abc"}}))
    _committed(root)
    version = ".".join(platform.python_version_tuple()[:2])
    options = ["--platform", platform.system().lower(), "--python", version, "--repeats", "2"]
    return ["scale", *options, "--manifest", "reports/m.json", "--repository", str(root)]


@pytest.mark.parametrize(("verdict", "code"), [("PASS", 0), ("MISS", 1), ("INVALID", 1)])
def test_the_scale_command_puts_its_attempt_on_record_before_and_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verdict: str, code: int
) -> None:
    arguments, record, during = _scale_repository(tmp_path), tmp_path / "reports" / "scale.json", []

    def scale(root: Path, revision: str, repeats: int) -> dict[str, Any]:
        during.append((root, revision, repeats, json.loads(record.read_text(encoding="utf-8"))["attempts"][0]["state"]))
        return {"verdict": verdict, "gates": {}}

    monkeypatch.setattr(m7_map_scale, "scale", scale)
    assert m7_map.main(arguments) == code
    assert m7_map.main(arguments) == code
    assert during[0] == (tmp_path / "tree", "abc", 2, "started")
    attempts = json.loads(record.read_text(encoding="utf-8"))["attempts"]
    assert [(one["state"], one["result"]["verdict"]) for one in attempts] == [("complete", verdict)] * 2


def test_the_scale_command_records_why_an_attempt_failed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def scale(*_: object) -> dict[str, Any]:
        raise OSError("the disk is full")

    monkeypatch.setattr(m7_map_scale, "scale", scale)
    with pytest.raises(OSError, match="full"):
        m7_map.main(_scale_repository(tmp_path))
    attempt = json.loads((tmp_path / "reports" / "scale.json").read_text(encoding="utf-8"))["attempts"][0]
    assert (attempt["state"], attempt["error"]) == ("failed", "OSError: the disk is full")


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
