"""Plan 12.21 CP1: the resolved-references probe's oracles, resolver and scorer on small sources with known answers."""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from tools.plan12_memory import m5b_measure, m5b_probe, m5b_resolver, m5b_score, m5b_tokens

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


# --- the resolver -----------------------------------------------------------------------------------------------------


def _refs(sources: dict[str, str | bytes], selector: str, **options: Any) -> m5b_resolver.Answer:
    data = {path: text if isinstance(text, bytes) else text.encode() for path, text in sources.items()}
    return m5b_resolver.refs(selector, listing=lambda: tuple(sources), read=options.pop("read", data.get), **options)


def _rows(answer: m5b_resolver.Answer) -> list[tuple[str, int, str, str]]:
    return [(site.path, site.line, site.status, site.basis) for site in sorted(answer.sites)]


def _only(answer: m5b_resolver.Answer, path: str, line: int) -> m5b_score.Site:
    (site,) = [site for site in answer.sites if (site.path, site.line) == (path, line)]
    return site


_LIB = "class Base:\n    def go(self): pass\ndef run(): pass\n"


def test_python_imports_aliases_and_qualified_modules_bind_by_one_owner() -> None:
    sources = {
        "src/pkg/__init__.py": "from .lib import run\n",
        "src/pkg/lib.py": _LIB,
        "src/other/lib.py": "def run(): pass\n",
        "src/pkg/a.py": "from pkg.lib import run as start\nstart()\nfrom typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    from . import lib\n",
        "src/pkg/b.py": "import pkg.lib\nfrom pkg import lib, run\npkg.lib.run()\nlib.run()\nrun()\ndef f(run): run()\nf(run=1)\n",
        "src/other/c.py": "from other.lib import run\nrun()\n",
    }
    answer = _refs(sources, "src/pkg/lib.py::run")
    assert _rows(answer) == [
        ("src/pkg/__init__.py", 1, "resolved", "import"),
        ("src/pkg/a.py", 1, "resolved", "import"),
        ("src/pkg/a.py", 2, "resolved", "import"),
        ("src/pkg/b.py", 2, "resolved", "import"),
        ("src/pkg/b.py", 3, "resolved", "lexical"),
        ("src/pkg/b.py", 4, "resolved", "lexical"),
        ("src/pkg/b.py", 5, "resolved", "import"),
    ]
    assert [site.statement for site in sorted(answer.sites)] == [True, True, False, True, False, False, False]
    assert ("src/other/c.py", 2, 0) in answer.elsewhere and ("src/pkg/b.py", 6, 12) in answer.elsewhere
    assert answer.complete


def test_python_own_class_and_declared_receivers_need_the_class_to_declare_the_name() -> None:
    use = (
        "from lib import Base\n"
        "class Own:\n    def go(self): self.go()\n    @classmethod\n    def make(cls): cls.go\n    @staticmethod\n    def no(self): self.go()\n"
        "class Child(Base):\n    def other(self): self.go()\n"
        "def f(x: Base, y: 'Base | None', z, w: Base):\n    x.go(); y.go()\n    z.go()\n    w = 1; w.go()\n"
        "    v = Base(); v.go()\n"
        "def g(x: Base, y: Base):\n    if isinstance(x, int): pass\n    x.go()\n    make().go()\n    super().go()\n    Base.go(y)\n"
    )
    sources = {"lib.py": _LIB, "use.py": use}
    base = _refs(sources, "lib.py::Base.go")
    found = {(site.line, site.column): (site.status, site.basis) for site in base.sites}
    assert found[11, 6] == found[11, 14] == found[14, 18] == ("resolved", "declared-type")
    assert found[20, 9] == ("resolved", "lexical")
    assert found[9, 26] == ("ambiguous", "own-class")  # inherited: the class does not declare it
    assert found[12, 6][0] == found[13, 13][0] == found[17, 6][0] == "ambiguous"  # not written, rebound, narrowed
    assert found[18, 11][0] == found[19, 12][0] == "unresolved"
    own = _refs(sources, "use.py::Own.go")
    assert [(site.line, site.status) for site in sorted(own.sites) if site.status != "unresolved" and site.basis == "own-class"] == [
        (3, "resolved"),
        (5, "resolved"),
    ]
    assert (9, 26) not in {(site.line, site.column) for site in own.sites if site.status == "resolved"}


def test_python_an_unread_or_same_name_supertype_makes_a_member_ambiguous() -> None:
    sources = {
        "a.py": "import enum\nclass A(enum.Enum):\n    def go(self): self.go()\nclass Top(object):\n    def go(self): self.go()\nclass Low(Top):\n    def go(self): self.go()\n"
    }
    lost = _only(_refs(sources, "a.py::A.go"), "a.py", 3)
    assert (lost.status, lost.lost_to) == ("ambiguous", "enum.Enum") and "enum.Enum" in lost.detail
    assert _only(_refs(sources, "a.py::Top.go"), "a.py", 5).status == "resolved"
    low = _refs(sources, "a.py::Low.go")
    assert (_only(low, "a.py", 7).status, _only(low, "a.py", 7).lost_to) == ("ambiguous", "")
    assert "overrides a.py::Top.go" in low.text


def test_python_a_name_bound_twice_is_not_resolved() -> None:
    sources = {
        "m.py": "try:\n    from lib import run\nexcept ImportError:\n    run = None\nrun()\n",
        "n.py": "from lib import *\nrun()\n",
        "o.py": "from lib import run\ndef f():\n    global run\n    run = 1\nrun()\n",
        "lib.py": _LIB,
    }
    answer = _refs(sources, "lib.py::run")
    assert {(site.path, site.line): site.status for site in answer.sites if not site.statement} | {} == {
        ("m.py", 5): "ambiguous",
        ("m.py", 4): "ambiguous",
        ("n.py", 2): "ambiguous",
        ("o.py", 3): "ambiguous",
        ("o.py", 4): "ambiguous",
        ("o.py", 5): "ambiguous",
    }


def test_a_file_that_does_not_parse_is_counted_and_warnings_stay_quiet() -> None:
    import warnings

    deep = "x = " + "(" * 5000 + "run" + ")" * 5000 + "\n"
    sources = {
        "lib.py": _LIB,
        "bad.py": "run( = 1\n",
        "deep.py": deep,
        "nul.py": b"run\x00",
        "latin.py": b"run = '\xff'\n",
        "esc.py": "from lib import run\ns = '\\d'\n",
    }
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        answer = _refs(sources, "lib.py::run")
    assert sorted(answer.failed) == ["bad.py", "deep.py", "nul.py"] and answer.unread == ["latin.py"]
    assert not answer.complete and "3 could not be parsed" in answer.text
    assert _only(answer, "esc.py", 1).status == "resolved"


_FOO = "package p;\npublic class Foo extends Base {\n  public void bar(int x) { bar(1); this.bar(2); }\n}\n"
_BAR = "package p;\npublic class Base { public void bar(String s) {} }\n"


def test_named_control_an_inherited_overload_is_never_claimed_for_the_subclass() -> None:
    use = 'package q;\nimport p.Foo;\nclass Use {\n  void f(Foo x) {\n    x.bar("s");\n  }\n}\n'
    sources = {"p/Foo.java": _FOO, "p/Base.java": _BAR, "q/Use.java": use}
    for selector in ("p/Foo.java::Foo.bar", "p/Base.java::Base.bar"):
        assert _only(_refs(sources, selector), "q/Use.java", 5).status == "ambiguous"
    alone = _refs({**sources, "p/Foo.java": _FOO.replace(" extends Base", "")}, "p/Foo.java::Foo.bar")
    assert _only(alone, "q/Use.java", 5) == m5b_score.Site("q/Use.java", 5, 6, "resolved", "declared-type")


def test_named_control_an_inherited_member_type_may_hide_an_explicit_import() -> None:
    use = "package q;\nimport java.util.AbstractMap;\nimport p.Entry;\nabstract class Use extends AbstractMap<String, String> {\n  Entry e;\n}\nclass Free { Entry e; }\n"
    answer = _refs({"p/Entry.java": "package p;\npublic class Entry {}\n", "q/Use.java": use}, "p/Entry.java::Entry")
    hidden = _only(answer, "q/Use.java", 5)
    assert (hidden.status, hidden.lost_to) == ("ambiguous", "AbstractMap") and "AbstractMap" in hidden.detail
    assert _only(answer, "q/Use.java", 7).status == "resolved" and _only(answer, "q/Use.java", 3).statement


def test_java_receivers_statics_and_scopes() -> None:
    util = "package p;\npublic class Util {\n  public static int twice(int... x) { return 1; }\n  public Util next;\n  public int one(int a) { return one(1); }\n}\n"
    use = (
        "package q;\n"
        "import static p.Util.twice;\n"
        "import p.Util;\n"
        "class Use {\n"
        "  private final Util field = new Util();\n"
        "  int f(Util x, String Util) {\n"
        "    twice(); twice(1, 2);\n"
        "    p.Util.twice(3);\n"
        "    this.field.one(1); field.one(1); x.next.one(1); x.one();\n"
        "    var v = new Util(); v.one(2);\n"
        "    return Util.twice(4);\n"
        "  }\n"
        "  Object g() { return new Object() { int h() { return Util.twice(1); } }; }\n"
        "  java.util.function.IntUnaryOperator m = Util::twice;\n"
        "  <Util> void t(Util u) { u.one(1); }\n"
        "  void one() { one(); missing().one(1); super.one(); }\n"
        "}\n"
    )
    sources = {"src/p/Util.java": util, "src/q/Use.java": use}
    twice = _refs(sources, "src/p/Util.java::Util.twice")
    assert [(site.line, site.status, site.basis) for site in sorted(twice.sites)] == [
        (2, "resolved", "import"),
        (7, "resolved", "import"),
        (7, "resolved", "import"),
        (8, "resolved", "lexical"),
        (11, "unresolved", "declared-type"),  # `Util` is a library String there
        (13, "resolved", "lexical"),
        (14, "resolved", "lexical"),
    ]
    one = _refs(sources, "src/p/Util.java::Util.one")
    assert [(site.line, site.status) for site in sorted(one.sites) if site.status == "resolved"] == [
        (5, "resolved"),
        (9, "resolved"),
        (9, "resolved"),
        (9, "resolved"),
        (10, "resolved"),
    ]
    assert [site.status for site in sorted(one.sites) if site.line == 9][-1] == "unresolved"  # no declaration takes no arguments
    assert "resolved" not in {site.status for site in one.sites if site.line in (15, 16)}
    kinds = _refs(sources, "src/p/Util.java::Util")
    assert {site.line for site in kinds.sites if site.path.endswith("Use.java") and site.status == "resolved"} == {
        2,
        3,
        5,
        6,
        8,
        10,
        13,
        14,
    }


def test_java_wildcards_and_duplicate_types_are_not_guessed() -> None:
    sources = {
        "a/p/Foo.java": "package p;\npublic class Foo {}\n",
        "b/q/Use.java": "package q;\nimport p.*;\nclass Use { Foo f; }\n",
        "b/r/Use.java": "package r;\nimport p.Foo;\nclass Use { Foo f; }\n",
    }
    assert _only(_refs(sources, "a/p/Foo.java::Foo"), "b/q/Use.java", 3).status == "ambiguous"
    twice = _refs({**sources, "c/p/Foo.java": sources["a/p/Foo.java"]}, "a/p/Foo.java::Foo")
    assert "resolved" not in {site.status for site in twice.sites}


def test_a_reply_is_clipped_by_whole_rows_and_the_mask_turns_rows_ambiguous() -> None:
    sources = {"lib.py": _LIB, "use.py": "from lib import run\n" + "run()\n" * 900}
    answer = _refs(sources, "lib.py::run")
    assert len(answer.sites) == 901 and len(answer.text.encode()) <= 8 * 1024
    shown = m5b_score.refs_lines(answer.text)
    assert 100 < len(shown) < 900 and shown[0] == ("use.py", 2) and "more lines left out" in answer.text
    assert "901 resolved" in answer.text
    masked = answer.render(frozenset({"import"}))
    assert m5b_score.refs_lines(masked) == [] and "901 ambiguous" in masked and "basis not precise enough" in masked


def test_a_limit_keeps_what_was_proven_and_says_what_was_not_visited() -> None:
    sources = {"lib.py": _LIB, "a.py": "from lib import run\n", "b.py": "from lib import run\n"}
    ticks = iter([0.0, 0.0, 0.0, 0.0] + [9.0] * 50)
    late = _refs(sources, "lib.py::run", clock=lambda: next(ticks))
    assert not late.complete and late.stopped == "the time limit" and late.unvisited and "stopped by the time limit" in late.text
    big = _refs(sources, "lib.py::run", budget=60)
    assert big.stopped == "the size limit"
    assert _refs(sources, "lib.py::run", cancelled=lambda: True).stopped == "the turn was cancelled"
    assert "No declaration" in _refs(sources, "lib.py::nothing").text


def test_python_every_way_a_method_sets_an_attribute_counts_as_a_binding() -> None:
    source = (
        "class A:\n    def go(self): pass\n"
        "class B:\n"
        "    def __init__(self, a: A):\n        self.one, self.two = a, 1\n        self.three = A()\n        self.four = A()\n"
        "    def use(self):\n        self.one.go()\n        self.three.go()\n        self.four.go()\n        self.five.go()\n"
        "    def reset(self):\n        for self.four in []: pass\n"
        "class C:\n    def go(self): pass\n    def f(self): self.go()\n    def g(self): del self.go\n"
    )
    answer = _refs({"a.py": source}, "a.py::A.go")
    assert {site.line: site.status for site in answer.sites} == {9: "ambiguous", 10: "resolved", 11: "ambiguous", 12: "ambiguous"}
    assert _only(_refs({"a.py": source}, "a.py::C.go"), "a.py", 17).status == "ambiguous"


def test_python_a_file_without_an_attribute_of_the_name_is_not_parsed_for_a_member() -> None:
    sources = {"a.py": "class A:\n    def go(self): pass\n", "b.py": "go = (\n"}
    sources |= {"d.py": "import a\n(a.A.  # why\n go)\n", "e.py": "import a\na.A . \\\n  go\n"}
    answer = _refs(sources, "a.py::A.go")
    assert answer.failed == [] and answer.read == 4
    assert [(site.path, site.line, site.status) for site in sorted(answer.sites)] == [("d.py", 3, "resolved"), ("e.py", 3, "resolved")]


def test_java_an_inherited_field_is_a_receiver_and_a_full_name_keeps_the_doubt_about_its_scope() -> None:
    sources = {
        "p/Fs.java": "package p;\npublic class Fs { public void go() {} }\n",
        "p/Base.java": "package p;\npublic class Base { protected Fs fs; }\n",
        "q/One.java": "package q;\nclass One extends p.Base { void f() { fs.go(); } }\n",
        "q/Two.java": "package q;\nclass Two extends Thread { p.Fs a; void f() { a.go(); fs.go(); } }\nclass Three { p.Fs a; }\n",
    }
    go = _refs(sources, "p/Fs.java::Fs.go")
    assert _only(go, "q/One.java", 2).status == "resolved"
    assert "resolved" not in {site.status for site in go.sites if site.path == "q/Two.java"}
    kind = _refs(sources, "p/Fs.java::Fs")
    assert _only(kind, "q/Two.java", 2) == m5b_score.Site(
        "q/Two.java", 2, 29, "ambiguous", "lexical", "supertype Thread was not read", lost_to="Thread"
    )
    assert _only(kind, "q/Two.java", 3).status == "resolved"


def test_java_a_member_type_is_inherited_only_from_supertypes_that_were_all_read() -> None:
    sources = {
        "p/Policy.java": "package p;\npublic interface Policy { class Action {} }\n",
        "q/One.java": "package q;\nclass One implements p.Policy {\n  Action a;\n}\n",
        "q/Two.java": "package q;\nclass Two extends Thread implements p.Policy {\n  Action a;\n}\nclass Three extends Thread {\n  Action b;\n}\n",
    }
    answer = _refs(sources, "p/Policy.java::Policy.Action")
    assert _only(answer, "q/One.java", 3).status == "resolved"
    assert [(_only(answer, "q/Two.java", line).status, _only(answer, "q/Two.java", line).detail) for line in (3, 6)] == [
        ("ambiguous", "supertype Thread was not read"),
        ("ambiguous", "supertype Thread was not read"),
    ]


# --- the measurements -------------------------------------------------------------------------------------------------


def _written(root: Path, files: dict[str, str]) -> Path:
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text, encoding="utf-8", newline="\n")
    return root


def test_both_tools_see_only_what_the_file_policy_admits(tmp_path: Path) -> None:
    files = {"lib.py": "def run(): pass\n", "use.py": "from lib import run\nrun()\n", ".gitignore": "secret.py\n"}
    view = m5b_measure.View(_written(tmp_path, {**files, "secret.py": "from lib import run\nrun()\n"}))
    answer = view.refs("lib.py::run")
    assert {site.path for site in answer.sites} == {"use.py"} and answer.listed == 2
    assert "secret.py" not in view.search("run") and "use.py:2: run()" in view.search("run")


def test_only_the_row_cap_is_lifted_for_the_second_search_arm(tmp_path: Path) -> None:
    view = m5b_measure.View(
        _written(tmp_path, {"use.py": "run()  # " + "x" * 90 + "\n" + "run()\n" * 40 + "run()  # " + "y" * 200 + "\n" * 1})
    )
    capped, lifted = view.search("run"), view.search_uncapped("run")
    assert len(m5b_score.search_lines(capped)) == 20 and "the result limit" in capped
    assert len(m5b_score.search_lines(lifted)) == 42 and "stopped by" not in lifted
    assert view.search("run") == capped  # the shipped cap is back


def test_the_named_controls_pass_and_a_careless_resolver_fails_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = m5b_measure.controls(tmp_path / "good")
    assert {name for name, row in good.items() if not row["passed"]} == set() and len(good) == 6
    from tools.plan12_memory import m5b_resolve_java

    monkeypatch.setattr(m5b_resolve_java.JavaBinder, "guarded", lambda _self, found, *_rest: found)
    bad = {name for name, row in m5b_measure.controls(tmp_path / "bad").items() if not row["passed"]}
    assert bad == {"java: an inherited overload may own the call", "java: an inherited member type may hide an explicit import"}


def test_a_language_report_scores_masks_and_lists_every_disagreement(tmp_path: Path) -> None:
    files = {
        "lib.py": "class Old:\n    def go(self): pass\nclass New:\n    def go(self): pass\n",
        "use.py": "from lib import New, Old\ndef f(x: New, y: Old):\n    x.go()\n    y.go()\n" + "    x.go()\n" * 120,
    }
    root = _written(tmp_path, files)
    lines = {"lib.py::New.go": [3, *range(5, 125)], "lib.py::Old.go": [4]}
    rows: list[Any] = [[line, 6, [target], "receiver"] for target, at in lines.items() for line in at]
    rows[1][2] = ["lib.py::Old.go"]  # line 5: the oracle disagrees with REFS
    declared = {name: {"name": "go", "kind": "method", "line": line} for name, line in (("lib.py::Old.go", 2), ("lib.py::New.go", 4))}
    tokens = {path: m5b_tokens.tokens_of(path, text.encode()) for path, text in files.items()}
    definitions = [[2, 8, ["lib.py::Old.go"], "definition"], [4, 8, ["lib.py::New.go"], "definition"]]
    truth = m5b_score.Truth(declared, {"use.py": rows, "lib.py": definitions}, tokens)
    report = m5b_measure.score(root, truth, sorted(declared))
    assert report["precision"]["declared-type"]["right"] == 121 and report["precision"]["declared-type"]["wrong"] == 1
    assert report["masked"] == ["import", "lexical", "own-class"] and report["state"] == "INCONCLUSIVE"  # a frame of two
    assert [(row["target"], row["line"], row["status"]) for row in report["audit"]["disagreements"]] == [
        ("lib.py::New.go", 5, "resolved"),
        ("lib.py::Old.go", 5, "elsewhere"),
    ]
    assert len(report["audit"]["agreements"]) == 121 and len(report["false_resolved"]) == 1
    assert report["duplicate_names"]["targets"] == 2
    assert m5b_score.search_fails(report["targets"]["lib.py::Old.go"]["search"]) and report["benefit"]["gained"] == 0


def test_a_timed_query_runs_twice_in_its_process_and_says_what_it_covered(tmp_path: Path) -> None:
    root = _written(tmp_path, {"lib.py": "def run(): pass\n", "use.py": "from lib import run\nrun()\n"})
    cold, repeat = m5b_measure.timed(root, "lib.py::run")
    assert (cold["kind"], repeat["kind"]) == ("cold", "repeat") and cold["complete"] and cold["files"] == cold["read"] == 2
    assert 0 <= cold["scan_seconds"] <= cold["end_to_end_seconds"] and cold["bytes"] > 0
    assert cold["peak_rss"] is None or cold["peak_rss"] > 1024 * 1024


def test_the_environment_without_a_jvm_has_none_on_its_path(tmp_path: Path) -> None:
    import shutil

    found = m5b_measure.environments(tmp_path)
    assert shutil.which("java", path=found["without"]["PATH"]) is None and "JAVA_HOME" not in found["without"]
    assert found["with"]["JAVA_HOME"] == str(tmp_path) and found["with"]["PATH"].startswith(str(tmp_path))


def _attempt(selected: list[dict[str, Any]]) -> dict[str, Any]:
    language = {"state": "PASS", "audit_selection": {"agreements": selected, "disagreements": []}}
    return {
        "outcome": "measured",
        "languages": {"python": language, "java": {**language, "audit_selection": {"agreements": [], "disagreements": []}}},
        "latency": {"optimus": {"passed": True}},
        "controls": {"passed": True},
    }


def test_the_verdict_waits_for_a_hand_check_of_every_selected_row() -> None:
    row = {"target": "a.py::f", "path": "b.py", "line": 3, "column": 4}
    attempt = _attempt([row])
    sound = {"sound": True, "why": "read"}
    checked = {"python": {**sound, "rows": {"a.py::f b.py:3:4": "right"}}, "java": {**sound, "rows": {}}}
    assert m5b_probe.settle(attempt, None)["verdict"] == "INCONCLUSIVE"
    assert m5b_probe.settle(attempt, {**checked, "python": {**sound, "rows": {}}}) == {
        "verdict": "INCONCLUSIVE",
        "unaudited": ["python a.py::f b.py:3:4"],
    }
    assert m5b_probe.settle(attempt, checked)["verdict"] == "CLEAR GAIN"
    assert m5b_probe.settle(attempt, {**checked, "java": {**checked["java"], "sound": False}})["verdict"] == "INCONCLUSIVE"
    assert m5b_probe.settle({**attempt, "latency": {"optimus": {"passed": False}}}, checked)["verdict"] == "NO CLEAR GAIN"
    assert m5b_probe.settle({"outcome": "failed"}, checked)["verdict"] == "INCONCLUSIVE"


def test_a_changed_pin_stops_the_probe_and_the_attempt_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    manifest, output = tmp_path / "manifest.json", tmp_path / "probe.json"
    manifest.write_text((m5b_probe.REPORTS / "manifest.json").read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(m5b_probe, "registered_files", lambda: {"tools/plan12_memory/m5b_score.py": "hex:other"})
    monkeypatch.setattr(m5b_probe, "toolchain", dict)  # the real one runs the JDK, which CI does not have
    arguments = ["--phase", "probe", "--manifest", str(manifest), "--output", str(output), "--scratch", str(tmp_path)]
    for count in (1, 2):
        assert m5b_probe.main(arguments) == 1
        report = json.loads(output.read_text(encoding="utf-8"))
        assert report["verdict"] == "INCONCLUSIVE" and len(report["attempts"]) == count
        assert report["attempts"][-1]["outcome"] == "failed" and "registered_files" in report["attempts"][-1]["error"]


def test_every_scoring_process_has_the_same_hash_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.setenv("PYTHONHASHSEED", "7")
    seen = set()
    for _ in range(2):
        with m5b_probe.workers() as pool:
            seen.add(pool.submit(hash, "m5b").result())
    assert len(seen) == 1 and os.environ["PYTHONHASHSEED"] == "7"
    with m5b_probe.workers() as pool:
        assert pool.submit(os.getenv, "PYTHONHASHSEED").result() == "0"
