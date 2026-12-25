"""Plan 12.21 CP1: the resolved-references probe's oracles, resolver and scorer on small sources with known answers."""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from tools.plan12_memory import m5b_score, m5b_tokens

# --- the independent enumeration of code occurrences ------------------------------------------------------------------


def _at(tokens: list[m5b_tokens.Token], name: str) -> list[tuple[int, int]]:
    return [(token.line, token.column) for token in tokens if token.text == name]


def test_python_tokens_leave_out_comments_strings_and_longer_names() -> None:
    text = 'def run():  # run\n    "run"\n    rerun = f"{run()} run"\n    return run\n'
    assert _at(m5b_tokens.python_tokens(text), "run") == [(1, 4), (3, 15), (4, 11)]


def test_java_tokens_leave_out_comments_literals_and_longer_names() -> None:
    text = 'class A { // run\n  /* run\n run */ int rerun; char c = \'"\';\n  String s = "run \\" run"; void run() { this.run(); }\n'
    text += '  String t = """\n   run " run\n   """; int run2 = 0x1F; A a = run$x;\n}\n'
    assert _at(m5b_tokens.java_tokens(text), "run") == [(4, 32), (4, 45)]


def test_java_columns_count_characters_and_lines_count_every_ending() -> None:
    assert _at(m5b_tokens.java_tokens("/* é */ run\r\n\trun\r run"), "run") == [(1, 8), (2, 1), (3, 1)]


@pytest.mark.parametrize("path, data", [("a.py", b"\xff"), ("a.py", b"x = (")])
def test_a_file_that_cannot_be_listed_is_said(path: str, data: bytes) -> None:
    with pytest.raises(m5b_tokens.UnreadableSource):
        m5b_tokens.tokens_of(path, data)


# --- the Python oracle ------------------------------------------------------------------------------------------------

_PYTHON = {
    "pkg/__init__.py": "from .base import Base as Exported\n",
    "pkg/base.py": (
        "class Base:\n"
        "    def go(self) -> int:\n"
        "        return self.help()\n"
        "    def help(self) -> int:\n"
        "        return 1\n"
        "def go() -> None: ...\n"
    ),
    "pkg/use.py": (
        "from __future__ import annotations\n"
        "from typing import cast\n"
        "from pkg import Exported\n"
        "from pkg.base import Base, go\n"
        "from pkg import base as b\n"
        "class Child(Base):\n"
        "    def go(self) -> int:\n"
        "        return super().go()\n"
        "def use(x: Base, y: b.Base, z, *, go: int = 0) -> Exported:\n"
        "    x.go(); y.go(); z.go(); b.go()\n"
        "    c = Child()\n"
        "    use(x, y, z, go=c.go())\n"
        "    return cast(Base, x)\n"
        "def other(x: Base | None) -> None:\n"
        "    go()\n"
        "    if x: print(f'{x.go()} {go}')\n"
        "def odd(v: object) -> None:\n"
        "    try: pass\n"
        "    except ValueError as go: pass\n"
        "    match v:\n"
        "        case Base(go=1): pass\n"
        "        case [*go]: pass\n"
        "        case str() as go: pass\n"
    ),
}


@pytest.fixture(scope="module")
def python_oracle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    from tools.plan12_memory import m5b_python_oracle

    root = tmp_path_factory.mktemp("corpus")
    for path, text in _PYTHON.items():
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text(text, encoding="utf-8", newline="\n")
    return m5b_python_oracle.extract(root, list(_PYTHON), tmp_path_factory.mktemp("scratch"))


def _bound(oracle: dict[str, Any], path: str, name: str, source: dict[str, str]) -> dict[tuple[int, int], list[str]]:
    rows = {(line, column): targets for line, column, targets, _form in oracle["bindings"][path]}
    return {place: rows.get(place, []) for place in _at(m5b_tokens.tokens_of(path, source[path].encode()), name)}


def test_mypy_binds_each_receiver_to_the_class_that_declares_the_method(python_oracle: dict[str, Any]) -> None:
    base, child, function = "pkg/base.py::Base.go", "pkg/use.py::Child.go", "pkg/base.py::go"
    found = _bound(python_oracle, "pkg/use.py", "go", _PYTHON)
    assert found == {
        (4, 27): [function],
        (7, 8): [child],  # the definition itself
        (8, 23): [base],
        (9, 34): ["other:parameter"],
        (10, 6): [base],
        (10, 14): [base],
        (10, 22): [],  # an unannotated receiver: unscored
        (10, 30): [function],
        (12, 17): ["other:keyword argument"],
        (12, 22): [child],
        (15, 4): [function],
        (16, 21): [base],
        (16, 28): [function],
        (19, 25): ["other:exception name"],
        (21, 18): [base],
        (22, 15): ["other:captured name"],
        (23, 22): ["other:captured name"],
    }


def test_annotations_casts_bases_and_renamed_exports_keep_their_class(python_oracle: dict[str, Any]) -> None:
    base = ["pkg/base.py::Base"]
    assert set(map(tuple, _bound(python_oracle, "pkg/use.py", "Base", _PYTHON).values())) == {tuple(base)}
    assert len(_bound(python_oracle, "pkg/use.py", "Base", _PYTHON)) == 7
    assert _bound(python_oracle, "pkg/use.py", "Exported", _PYTHON) == {(3, 16): base, (9, 50): base}
    assert _bound(python_oracle, "pkg/base.py", "help", _PYTHON) == {
        (3, 20): ["pkg/base.py::Base.help"],
        (4, 8): ["pkg/base.py::Base.help"],
    }


def test_declarations_are_named_by_path_and_owning_classes(python_oracle: dict[str, Any]) -> None:
    assert python_oracle["declarations"]["pkg/base.py::Base.go"] == {
        "path": "pkg/base.py",
        "owner": "Base",
        "name": "go",
        "kind": "method",
        "lines": [2],
    }
    assert {entry["kind"] for entry in python_oracle["declarations"].values()} == {"class", "function", "method"}


# --- the Java oracle --------------------------------------------------------------------------------------------------

_JAVA = {
    "p/Base.java": (
        "package p;\n"
        "import java.util.AbstractMap;\n"
        "public abstract class Base extends AbstractMap<String, String> {\n"
        "  protected void go(Object x) {}\n"
        "  static int twice(int x) { return 2 * x; }\n"
        "  static String twice(String x) { return x; }\n"
        "  interface Shape { int size(); }\n"
        "}\n"
    ),
    "p/Entry.java": "package p;\npublic class Entry { public Entry() {} public Entry(int x) { this(); } }\n",
    "q/Use.java": (
        "package q;\n"
        "import static java.util.Map.Entry.comparingByKey;\n"
        "import p.*;\n"
        "import p.Base;\n"
        "class Use extends Child {\n"
        "  void go(String x) {}\n"
        "  void run(Child c) {\n"
        '    go("a"); go(1); c.go(null); this.go("b"); super.go(1);\n'
        "    Entry<String, String> e = null; p.Entry mine = new p.Entry(1);\n"
        "    go: for (;;) { break go; }\n"
        "    Runnable r = () -> run(c); java.util.function.Consumer<Child> f = this::run;\n"
        "    var v = c; v.go(2); missing.go(3);\n"
        "    class Local { void go() {} }\n"
        "    new Local().go();\n"
        "  }\n"
        "}\n"
        "abstract class Child extends Base {}\n"
    ),
    "q/Static.java": (
        "package q;\n"
        "import static p.Helper.twice;\n"
        "enum Static { A(twice(1)); Static(int x) {} int twice() { return Static.values().length; } }\n"
        "record Pair(int left, Static right) { Pair { twice(left); } int sum() { return left() + right().twice(); } }\n"
    ),
    "p/Helper.java": "package p;\npublic class Helper { public static int twice(int x) { return x; } public static int twice; }\n",
}


@pytest.fixture(scope="module")
def java_oracle(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    from tools.plan12_memory import m5b_java_oracle

    if not m5b_java_oracle.JDK.exists():
        pytest.skip("the probe's JDK 21 is not on this machine")
    root = tmp_path_factory.mktemp("java")
    for path, text in _JAVA.items():
        (root / path).parent.mkdir(exist_ok=True)
        (root / path).write_text(text, encoding="utf-8", newline="\n")
    return m5b_java_oracle.extract(root, list(_JAVA), tmp_path_factory.mktemp("scratch"))


def test_javac_binds_overloads_inherited_calls_and_labels(java_oracle: dict[str, Any]) -> None:
    base, use = ["p/Base.java::Base.go"], ["q/Use.java::Use.go"]
    assert _bound(java_oracle, "q/Use.java", "go", _JAVA) == {
        (6, 7): use,  # the definition itself
        (8, 4): use,
        (8, 13): base,  # an inherited overload, which the class's own `go` would hide from a reader
        (8, 22): base,
        (8, 37): use,
        (8, 52): base,
        (10, 4): ["other:label"],
        (10, 25): ["other:label"],
        (12, 17): base,
        (12, 32): [],  # an unknown receiver: unscored
        (13, 23): ["other:local definition"],
        (14, 16): ["other:local definition q/Use.java:459"],
    }
    assert set(map(tuple, _bound(java_oracle, "q/Use.java", "run", _JAVA).values())) == {("q/Use.java::Use.run",)}


def test_an_inherited_member_type_wins_over_a_type_of_the_package(java_oracle: dict[str, Any]) -> None:
    found = _bound(java_oracle, "q/Use.java", "Entry", _JAVA)
    assert found[9, 38] == found[9, 57] == ["p/Entry.java::Entry"]
    assert found[9, 4] == ["other:INTERFACE java.util.Map.java.util.Map.Entry"]
    assert java_oracle["declarations"]["p/Entry.java::Entry"]["kind"] == "class"


def test_a_static_import_names_every_member_of_that_name(java_oracle: dict[str, Any]) -> None:
    found = _bound(java_oracle, "q/Static.java", "twice", _JAVA)
    line = _JAVA["q/Static.java"].splitlines()[3]
    assert found == {
        (2, 23): ["other:FIELD p.Helper.twice", "p/Helper.java::Helper.twice"],
        (3, 16): [],  # the enum's own `twice()` hides the import, and does not take a number: an error, so unscored
        (3, 48): ["q/Static.java::Static.twice"],
        (4, line.index("twice(left)")): ["p/Helper.java::Helper.twice"],
        (4, line.index("twice()")): ["q/Static.java::Static.twice"],
    }


def test_each_use_says_how_its_name_is_reached(python_oracle: dict[str, Any], java_oracle: dict[str, Any]) -> None:
    def forms(oracle: dict[str, Any], path: str, line: int, source: dict[str, str], name: str) -> list[str]:
        places = {place for place in _at(m5b_tokens.tokens_of(path, source[path].encode()), name) if place[0] == line}
        return [form for at, column, _targets, form in oracle["bindings"][path] if (at, column) in places]

    assert forms(python_oracle, "pkg/use.py", 10, _PYTHON, "go") == ["receiver", "receiver", "static"]
    assert forms(python_oracle, "pkg/use.py", 8, _PYTHON, "go") == ["own-class"]
    assert forms(python_oracle, "pkg/use.py", 9, _PYTHON, "Base") == ["type", "type"]
    assert forms(java_oracle, "q/Use.java", 8, _JAVA, "go") == ["own-class", "own-class", "receiver", "own-class", "own-class"]
    assert forms(java_oracle, "q/Static.java", 4, _JAVA, "twice") == ["static", "receiver"]
    assert forms(java_oracle, "q/Use.java", 9, _JAVA, "Entry") == ["type", "type", "type"]


# --- the sample and the scorer ----------------------------------------------------------------------------------------

_SCORED = {
    "m.py": "def go(): pass\ndef other(): go(); go()\nx.go()  # go\nunknown.go()\n'go'\nregoes = 1\nfrom m import go\n",
    "n.py": "def go(): pass\n",
}
_TARGET = "m.py::go"


def _truth() -> m5b_score.Truth:
    declarations = {
        "m.py::go": {"path": "m.py", "owner": "", "name": "go", "kind": "function", "lines": [1]},
        "n.py::go": {"path": "n.py", "owner": "", "name": "go", "kind": "function", "lines": [1]},
        "m.py::other": {"path": "m.py", "owner": "", "name": "other", "kind": "function", "lines": [2]},
    }
    bindings = {
        "m.py": [
            [1, 4, [_TARGET], "definition"],
            [2, 4, ["m.py::other"], "definition"],
            [2, 13, [_TARGET], "static"],
            [2, 19, [_TARGET], "static"],
            [3, 2, ["n.py::go"], "receiver"],
            [7, 14, [_TARGET], "import"],
        ],
        "n.py": [[1, 4, ["n.py::go"], "definition"]],
    }
    return m5b_score.Truth(declarations, bindings, {path: m5b_tokens.tokens_of(path, text.encode()) for path, text in _SCORED.items()})


def _site(line: int, column: int, status: str = "resolved", basis: str = "lexical", **more: Any) -> m5b_score.Site:
    return m5b_score.Site("m.py", line, column, status, basis, **more)


def test_the_frame_holds_only_symbols_used_outside_imports() -> None:
    assert _truth().frame() == ["m.py::go", "n.py::go"]


def test_every_member_of_a_frame_is_as_likely_and_order_does_not_matter() -> None:
    frame = [f"t{index}" for index in range(10)]
    assert m5b_score.draw(frame, 4, "x") == m5b_score.draw(reversed(frame), 4, "x")
    picked = Counter(target for seed in range(2000) for target in m5b_score.draw(frame, 4, "x", seed))
    assert set(picked) == set(frame) and all(abs(count - 800) < 100 for count in picked.values())


def test_a_name_the_oracle_did_not_settle_is_unscored_and_counted_once() -> None:
    found = _truth().unscored(["m.py::go"])
    # both uses, the other class's receiver, the unknown receiver, the import, and the other file's definition: not the target's own
    assert (found["occurrences"], found["unscored"], found["sites"]) == (6, 1, [("m.py", 4, 8)])
    assert _truth().unscored(["m.py::go", "n.py::go"])["occurrences"] == 5


@pytest.mark.parametrize("rate, frame, state", [(0.10, 200, "PASS"), (0.1001, 200, "INCONCLUSIVE"), (0.0, 199, "INCONCLUSIVE")])
def test_the_unscored_ceiling_and_the_frame_floor(rate: float, frame: int, state: str) -> None:
    assert m5b_score.language_state(frame=frame, unscored=rate, gates={"a": True}) == state


def test_search_is_not_charged_for_definitions_comments_strings_or_longer_names() -> None:
    reply = "Scope: read 2.\n" + "\n".join(f"m.py:{line}: text go" for line in range(1, 8)) + "\nn.py:1: def go(): pass"
    row = m5b_score.rendered(_truth(), _TARGET, m5b_score.search_lines(reply), claimed=False)
    # line 1 its own definition, 5 a string, 6 a longer name; 4 unsettled; 3 and n.py:1 are other symbols; 2 and 7 are uses
    assert (row["hit"], row["false"], row["unscored"], row["excluded"]) == (2, 2, 1, 3)
    assert (row["precision"], row["recall"]) == (0.5, 1.0)


def test_a_use_that_did_not_fit_in_the_reply_costs_recall_not_precision() -> None:
    row = m5b_score.rendered(
        _truth(), _TARGET, m5b_score.search_lines("Scope\nm.py:1: def go(): pass\n... 7 more lines left out"), claimed=False
    )
    assert (row["precision"], row["recall"]) == (None, 0.0) and m5b_score.search_fails(row)
    refs = m5b_score.rendered(_truth(), _TARGET, m5b_score.refs_lines("totals\n... 3 more lines left out"), claimed=True)
    assert not m5b_score.refs_serves(refs)


def test_refs_is_charged_for_every_resolved_line_and_for_no_other() -> None:
    reply = "REFS m.py::go\nm.py:2 resolved lexical\nm.py:3 ambiguous declared-type; x\nm.py:5 resolved lexical\na b:c.py:9 unresolved lexical; y"
    assert m5b_score.refs_lines(reply) == [("m.py", 2), ("m.py", 5)]
    row = m5b_score.rendered(_truth(), _TARGET, m5b_score.refs_lines(reply), claimed=True)
    assert (row["hit"], row["false"], row["precision"]) == (1, 1, 0.5)


def test_a_basis_needs_its_sites_and_its_precision_and_is_masked_otherwise() -> None:
    truth = _truth()
    good = [_site(2, 13), _site(2, 19)] * 50
    report = m5b_score.basis_precision(
        truth, {_TARGET: [*good, _site(3, 2, basis="declared-type"), _site(4, 8), _site(7, 14, statement=True)]}
    )
    assert report["lexical"] == {"right": 100, "wrong": 0, "unscored": 1, "precision": 1.0, "passed": True}
    assert (report["declared-type"]["wrong"], report["declared-type"]["passed"]) == (1, False)
    assert report["import-statements"]["right"] == 1
    assert m5b_score.masked_bases(report) == {"import", "own-class", "declared-type"}
    assert not m5b_score.basis_precision(truth, {_TARGET: good[:99]})["lexical"]["passed"]
    assert not m5b_score.basis_precision(truth, {_TARGET: [*good, *[_site(3, 2)] * 3]})["lexical"]["passed"]


def test_masking_and_unreported_uses_lower_recall() -> None:
    truth, answers = _truth(), {_TARGET: [_site(2, 13), _site(2, 19, basis="own-class")]}
    assert m5b_score.use_recall(truth, answers, frozenset())["all"]["recall"] == 1.0
    masked = m5b_score.use_recall(truth, answers, frozenset({"own-class"}))
    assert (masked["all"]["recall"], masked["all"]["ambiguous"], masked["passed"]) == (0.5, 1, False)
    assert m5b_score.use_recall(truth, {_TARGET: [_site(2, 13)]}, frozenset())["static call"]["not reported"] == 1


def test_a_target_counts_only_when_search_fails_with_and_without_its_row_cap() -> None:
    bad, good = {"precision": 0.5, "recall": 1.0}, {"precision": 1.0, "recall": 1.0}
    rows = {
        "a": {"search": bad, "search-uncapped": bad, "refs": good},
        "b": {"search": bad, "search-uncapped": good, "refs": good},
        "c": {"search": bad, "search-uncapped": bad, "refs": {"precision": None, "recall": 1.0}},
        "d": {"search": good, "search-uncapped": good, "refs": good},
        "e": {"search": {"precision": 0.8, "recall": 0.6}, "search-uncapped": bad, "refs": good},
    }
    found = m5b_score.benefit(rows)
    assert (found["gained_against_capped_search"], found["gained"], found["passed"]) == (2, 1, True)


def test_a_run_stopped_by_a_limit_misses_however_fast_it_was() -> None:
    runs = [{"complete": True, "scan_seconds": 5.0}] * 9 + [{"complete": False, "scan_seconds": 1.0}]
    assert m5b_score.latency(runs)["passed"]
    assert not m5b_score.latency([*runs[1:], {"complete": True, "scan_seconds": 5.01}])["passed"]
    assert m5b_score.nearest_rank([3, 1, 2], 0.95) == 3


@pytest.mark.parametrize(
    "languages, latency, controls, audited, expected",
    [
        ({"python": "PASS", "java": "PASS"}, True, True, True, "CLEAR GAIN"),
        ({"python": "PASS", "java": "MISS"}, True, True, True, "NO CLEAR GAIN"),
        ({"python": "PASS", "java": "PASS"}, False, True, True, "NO CLEAR GAIN"),
        ({"python": "MISS", "java": "INCONCLUSIVE"}, True, True, True, "INCONCLUSIVE"),
        ({"python": "PASS"}, True, True, True, "INCONCLUSIVE"),
        ({"python": "PASS", "java": "PASS"}, None, True, True, "INCONCLUSIVE"),
        ({"python": "PASS", "java": "PASS"}, True, False, True, "INCONCLUSIVE"),
        ({"python": "PASS", "java": "PASS"}, True, True, False, "INCONCLUSIVE"),
    ],
)
def test_a_missing_or_invalid_arm_decides_before_a_miss(
    languages: dict[str, str], latency: bool | None, controls: bool, audited: bool, expected: str
) -> None:
    assert m5b_score.verdict(languages, latency_passed=latency, controls_passed=controls, audited=audited) == expected
