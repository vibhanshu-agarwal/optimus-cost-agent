"""Plan 12.23 CP1: the project map's links, history, decisions, refresh and pages."""

from __future__ import annotations

import gc
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import tracemalloc
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from context_engine import project_facts, project_map
from context_engine.project_facts import DOCUMENT, IMPORT, PACKAGE, Link, Links, is_test, link, read_facts
from context_engine.project_map import LIMITS, Page, ProjectMap, Row
from tools.plan12_memory.m7_map_compare import Call
from tools.plan12_memory.m7_map_keys import Fact
from tools.plan12_memory.m7_map_shown import shown

_PROBE = Path(__file__).resolve().parents[2] / "fixtures" / "plan12_memory_m7"


def _links(files: Mapping[str, str]) -> Links:
    return link({path: read_facts(path, text.encode()) for path, text in files.items()})


def _rows(files: Mapping[str, str], kind: str | None = None) -> set[tuple[str, str, int]]:
    return {(row.source, row.target, row.line) for row in _links(files).all if kind in (None, row.kind)}


# --- links: the probe's checked projects, with every awkward change it found ---------------------------------------------------


def _probe_cases() -> Iterable[Any]:
    for language in ("python", "java"):
        project = json.loads((_PROBE / f"{language}.json").read_text(encoding="utf-8"))
        for control in ({"name": "as it is"}, *project["controls"]):
            yield pytest.param(project, control, id=f"{language}-{control['name'].replace(' ', '-')}")


def _wanted(edges: Iterable[Any]) -> set[tuple[str, ...]]:
    kinds = {"import": IMPORT, "doc-path": DOCUMENT}
    return {(kinds[kind], source, target, str(line)) for kind, source, target, _path, line in edges if kind in kinds}


@pytest.mark.parametrize(("project", "control"), [*_probe_cases()])
def test_links_match_the_probes_checked_projects(project: Mapping[str, Any], control: Mapping[str, Any]) -> None:
    refused = {"src/shop/private_rates.py", "pricing/src/main/java/com/acme/internal/InternalRates.java"} | set(
        control.get("write", {}).get(".gitignore", ())
    )
    files = {path: lines for path, lines in {**project["files"], **control.get("write", {})}.items() if path not in refused}
    files = {path: "\n".join(lines) for path, lines in files.items() if path not in control.get("delete", ())}
    known = {path for path, text in files.items() if "\0" not in text and not path.startswith(".env")}
    found = link({path: read_facts(path, text.encode()) for path, text in files.items() if path in known})
    wanted = _wanted(project["edges"]) - _wanted(control.get("removed", ())) | _wanted(control.get("added", ()))
    gaps = control.get("gaps", project.get("gaps", ()))
    assert sorted(found.unread) == sorted(gaps)
    # The probe linked nothing to a file that does not parse. A path that names one still names it, so the map does. The map also reads
    # full dotted names in documents, and the Java page holds one, inside a sentence that tries to give orders.
    rows = {(row.kind, row.source, row.target, str(row.line)) for row in found.all if row.kind != PACKAGE and row.target not in gaps}
    dotted = (DOCUMENT, "docs/checkout.md", "app/src/main/java/com/acme/web/CheckoutEndpoint.java", "7")
    assert rows - {dotted} == wanted
    assert (dotted in rows) is (dotted[2] in known and dotted[1] in known and dotted[2] not in gaps)


# --- links: Python -------------------------------------------------------------------------------------------------------------


def test_links_reach_folders_without_an_initializer() -> None:
    files = {"tools/plan/run.py": "x = 1\n", "tools/plan/__init__.py": "z = 1\n", "tests/helpers/fake.py": "y = 1\n"}
    caller = "from tools.plan import run\nfrom tests.helpers import fake\nfrom tests.helpers.fake import y\n"
    assert _rows({**files, "tests/test_run.py": caller}) == {
        ("tests/test_run.py", "tools/plan/__init__.py", 1),
        ("tests/test_run.py", "tools/plan/run.py", 1),
        ("tests/test_run.py", "tests/helpers/fake.py", 2),
    }


def test_links_are_withheld_where_a_name_has_two_owners_and_both_are_told() -> None:
    files = {"src/shop/__init__.py": "", "src/shop/cart.py": "", "src/shop/cart/__init__.py": "", "src/web.py": "import shop.cart\n"}
    found = _links(files)
    assert found.all == ()
    assert found.unsure == {(IMPORT, "src/shop/cart.py"): 1, (IMPORT, "src/shop/cart/__init__.py"): 1}
    assert found.open == {(IMPORT, "src/web.py"): 1}


def test_links_from_a_relative_import_need_the_package_chain() -> None:
    files = {"src/shop/cart.py": "total = 1\n", "src/shop/order.py": "from .cart import total\n"}
    assert _rows(files) == set()
    assert _rows({**files, "src/shop/__init__.py": ""}) == {("src/shop/order.py", "src/shop/cart.py", 1)}


def test_links_to_a_module_wait_where_its_package_may_mean_something_else_by_the_name() -> None:
    files = {"shop/__init__.py": "", "shop/cart.py": "x = 1\n", "web.py": "from shop import cart\n"}
    assert ("web.py", "shop/cart.py", 1) in _rows(files)
    assert _rows({**files, "shop/__init__.py": "from os.path import *\n"}) == {("web.py", "shop/__init__.py", 1)}


def test_a_link_in_a_document_is_read_from_where_the_document_is() -> None:
    files = {"lib/a.py": "x = 1\n", "docs/lib/a.py": "x = 1\n", "docs/n.md": "[a](lib/a.py)\n"}
    assert _rows(files, DOCUMENT) == {("docs/n.md", "docs/lib/a.py", 1)}


def test_a_file_that_is_not_utf8_is_not_parsed() -> None:
    facts = read_facts("a.md", b"\xff\xfe [x](a.py)")
    assert facts is not None and not facts.parsed


@pytest.mark.parametrize(
    ("path", "test"),
    [
        ("tests/helpers.py", True),
        ("src/a/test/data.py", True),
        ("src/a/test_x.py", True),
        ("src/a/x_test.py", True),
        ("src/latest/x.py", False),
        ("a/src/test/java/k/Helper.java", True),
        ("a/src/main/java/k/TestX.java", True),
        ("a/src/main/java/k/Latest.java", False),
        ("tests/readme.md", False),
    ],
)
def test_a_test_is_known_by_its_place_and_name(path: str, test: bool) -> None:
    assert is_test(path) is test


def test_links_keep_the_first_line_of_a_repeated_import_and_never_link_a_file_to_itself() -> None:
    text = "import shop.order\nfrom shop import cart\n\n\ndef late():\n    from shop.cart import total\n"
    files = {"src/shop/__init__.py": "", "src/shop/cart.py": "total = 1\n", "src/shop/order.py": text}
    assert _rows(files) == {("src/shop/order.py", "src/shop/cart.py", 2)}


# --- links: Java ---------------------------------------------------------------------------------------------------------------

J = "core/src/main/java/com/acme"
JT = "core/src/test/java/com/acme"


def test_links_follow_a_java_import_to_the_file_of_the_enclosing_type() -> None:
    files = {
        f"{J}/a/Outer.java": "package com.acme.a;\npublic class Outer { public static class Inner { } public static int N = 1; }\n",
        f"{J}/b/User.java": "package com.acme.b;\n\nimport com.acme.a.Outer.Inner;\nimport static com.acme.a.Outer.N;\nimport com.acme.a.*;\n\nclass User { Inner x; }\n",
    }
    assert _rows(files, IMPORT) == {(f"{J}/b/User.java", f"{J}/a/Outer.java", 3)}
    only_wildcard = files[f"{J}/b/User.java"].replace("import com.acme.a.Outer.Inner;", "").replace("import static com.acme.a.Outer.N;", "")
    assert _rows({**files, f"{J}/b/User.java": only_wildcard}, IMPORT) == set()


def test_a_java_file_reads_the_same_in_whatever_order_the_parser_tells_what_it_found(monkeypatch: pytest.MonkeyPatch) -> None:
    text = (
        "package com.acme.b;\nimport com.acme.a.Outer.Inner;\nimport com.acme.a.Outer;\nimport static com.acme.a.Outer.N;\n"
        "class User { Inner x; Near y; Near z; }\nclass Second { }\n"
    )
    files = {
        f"{J}/a/Outer.java": "package com.acme.a;\nclass Outer { static class Inner { } static int N = 1; }\n",
        f"{J}/b/User.java": text,
    }
    path, straight = f"{J}/b/User.java", read_facts(f"{J}/b/User.java", text.encode())
    real, language, query = project_facts._java_tools()

    class Backwards:
        def __init__(self, asked: Any) -> None:
            self.cursor = real.QueryCursor(asked)

        def captures(self, node: Any) -> dict[str, list[Any]]:
            found = self.cursor.captures(node)
            return {name: sorted(nodes, key=lambda one: -one.start_byte) for name, nodes in found.items()}

    tools = (SimpleNamespace(Parser=real.Parser, QueryCursor=Backwards), language, query)
    monkeypatch.setattr(project_facts, "_java_tools", lambda: tools)
    assert read_facts(path, text.encode()) == straight
    assert _rows(files, IMPORT) == {(path, f"{J}/a/Outer.java", 2)}


def test_links_to_a_java_type_need_one_owner_in_a_usual_source_folder() -> None:
    user = {f"{J}/b/User.java": "package com.acme.b;\nimport com.acme.a.Rate;\nclass User { }\n"}
    rate = "package com.acme.a;\npublic class Rate { }\n"
    assert _rows({**user, f"{J}/a/Rate.java": rate}) == {(f"{J}/b/User.java", f"{J}/a/Rate.java", 2)}
    assert _rows({**user, "core/generated/com/acme/a/Rate.java": rate}) == set()  # an unusual layout
    assert _rows({**user, f"{J}/other/Rate.java": rate}) == set()  # not where its package says
    twice = _links({**user, f"{J}/a/Rate.java": rate, "old/src/main/java/com/acme/a/Rate.java": rate})
    assert twice.all == () and set(twice.unsure) == {(IMPORT, f"{J}/a/Rate.java"), (IMPORT, "old/src/main/java/com/acme/a/Rate.java")}


JAVA = {
    f"{J}/c/Rate.java": "package com.acme.c;\nclass Rate { }\n",
    f"{J}/a/Rate.java": "package com.acme.a;\npublic class Rate { }\n",
    "old/src/main/java/com/acme/z/Twin.java": "package com.acme.z;\nclass Twin { }\n",
    "core/generated/com/acme/g/Gen.java": "package com.acme.g;\nclass Gen { }\n",
}
TWINS = {**JAVA, "new/src/main/java/com/acme/z/Twin.java": "package com.acme.z;\nclass Twin { }\n"}
PYTHON = {
    "src/shop/__init__.py": "",
    "src/shop/cart.py": "",
    "lib/tool/__init__.py": "use = 1\n",
    "src/web.py": "def run(): ...\n",
    "web.py": "def run(): ...\n",
    "bare/one.py": "",
    "bare/two.py": "",
}


@pytest.mark.parametrize(
    ("path", "text", "kind", "open_", "unsure"),
    [
        (
            f"{J}/b/U.java",
            "import com.acme.z.Twin;\nclass U { }",
            IMPORT,
            1,
            set(TWINS) - set(JAVA) | {"old/src/main/java/com/acme/z/Twin.java"},
        ),
        (f"{J}/b/U.java", "import com.acme.a.*;\nclass U { Rate r; }", IMPORT, 1, {f"{J}/a/Rate.java"}),
        (f"{J}/b/U.java", "import com.acme.a.Rate.*;\nclass U { Part p; }", IMPORT, 1, {f"{J}/a/Rate.java"}),
        (f"{J}/b/U.java", "import com.acme.a.*;\nclass U { String s; }", IMPORT, 0, set()),  # nothing here is said to come from there
        (f"{J}/b/U.java", "import com.acme.a.*;\nimport org.other.Rate;\nclass U { Rate r; }", IMPORT, 0, set()),
        (f"{J}/c/U.java", "import com.acme.a.*;\nclass U { Rate r; }", IMPORT, 0, set()),  # its own package's type wins
        (f"{J}/b/U.java", "import java.util.List;\nimport java.util.*;\nclass U { List l; Map m; }", IMPORT, 0, set()),
        (f"{J}/b/U.java", "import com.acme.g.Gen;\nclass U { }", IMPORT, 1, {"core/generated/com/acme/g/Gen.java"}),  # an unusual folder
        ("src/x.py", "import web\n", IMPORT, 1, {"web.py", "src/web.py"}),  # in the root and in src
        ("src/x.py", "import tool\n", IMPORT, 1, {"lib/tool/__init__.py"}),  # a package in an unusual folder
        ("src/x.py", "from tool import gone\n", IMPORT, 1, {"lib/tool/__init__.py"}),
        ("bare/x.py", "from .one import y\n", IMPORT, 1, {"bare/one.py"}),  # no package chain
        ("bare/x.py", "from . import two\n", IMPORT, 1, {"bare/two.py"}),
        ("src/x.py", "import os, shop.gone\nfrom shop import nothing\n", IMPORT, 0, set()),
        (
            "docs/n.md",
            "Edit `web.py`, says com.acme.z.Twin.",
            DOCUMENT,
            2,
            {"web.py", "src/web.py", "old/src/main/java/com/acme/z/Twin.java", "new/src/main/java/com/acme/z/Twin.java"},
        ),
        ("docs/n.md", "See [the cart](../src/shop/cart.py#L99).", DOCUMENT, 1, {"src/shop/cart.py"}),
        ("docs/n.md", "See web.run.", DOCUMENT, 1, {"web.py", "src/web.py"}),
        ("docs/n.md", "See tool.use, tool.gone and lib.gone.", DOCUMENT, 1, {"lib/tool/__init__.py"}),
        ("docs/n.md", "See cart.py.", DOCUMENT, 1, {"src/shop/cart.py"}),  # a file's name is no path
        ("docs/n.md", "See Twin.java.", DOCUMENT, 1, set(TWINS) - set(JAVA) | {"old/src/main/java/com/acme/z/Twin.java"}),
        ("docs/n.md", "See shop/cart.py.", DOCUMENT, 1, {"src/shop/cart.py"}),  # the end of its path
        ("docs/n.md", "See [it](gone/cart.py).", DOCUMENT, 1, {"src/shop/cart.py"}),  # no other file has that name
        ("docs/n.md", "See gone/Twin.java and [it](gone/__init__.py).", DOCUMENT, 0, set()),  # several do
        ("docs/n.md", "See src/tool/ and tool/.", DOCUMENT, 1, {"lib/tool"}),
        ("docs/n.md", "See [the site](https://example.invalid/a), `os.path` and [gone](gone.md).", DOCUMENT, 0, set()),
    ],
)
def test_a_reference_to_the_project_that_cannot_be_tied_to_one_file_is_counted(
    path: str, text: str, kind: str, open_: int, unsure: set[str]
) -> None:
    package = f"package com.acme.{path[-8]};\n" if path.endswith(".java") else ""
    found = _links({**TWINS, **PYTHON, path: package + text})
    assert found.open.get((kind, path), 0) == open_
    assert {target for one, target in found.unsure if one == kind} == unsure


def test_a_type_that_a_broken_file_may_declare_too_is_in_doubt_where_it_is_declared() -> None:
    user = "package com.acme.b;\nimport com.acme.a.Circle;\nclass User { }\n"
    shapes = "package com.acme.a;\nclass Circle { }\nclass Square { }\n"
    found = _links({f"{J}/a/Shapes.java": shapes, "other/Circle.java": "class Circle {{{", f"{J}/b/User.java": user})
    assert found.all == ()
    assert found.open == {(IMPORT, f"{J}/b/User.java"): 1} and found.unsure == {(IMPORT, f"{J}/a/Shapes.java"): 1}


PEERS = {
    f"{J}/a/Shapes.java": "package com.acme.a;\n\nclass Circle { }\nclass Square { }\nenum Colour { RED }\n",
    f"{J}/a/Draw.java": 'package com.acme.a;\n\nclass Draw extends Pen<Circle> {\n  Square s = Colour.valueOf("x") == null ? null : new Square();\n}\n',
    f"{J}/a/Pen.java": "package com.acme.a;\n\nabstract class Pen<T> { T held; }\n",
    f"{JT}/a/TestDraw.java": "package com.acme.a;\n\npublic class TestDraw {\n  void draws() { new Draw(); }\n}\n",
}


def test_links_name_the_same_packages_types_wherever_they_are_declared() -> None:
    assert _rows(PEERS, PACKAGE) == {
        (f"{J}/a/Draw.java", f"{J}/a/Shapes.java", 3),
        (f"{J}/a/Draw.java", f"{J}/a/Pen.java", 3),
        (f"{JT}/a/TestDraw.java", f"{J}/a/Draw.java", 4),
    }


@pytest.mark.parametrize(
    ("body", "linked"),
    [
        ("import com.acme.z.Circle;\nclass Use { Circle c; }", False),  # another package's type of that name
        ("import com.acme.z.Outer.Circle;\nclass Use { Circle c; }", False),
        ("import static com.acme.z.Outer.Circle;\nclass Use { Circle c; }", False),
        ("import com.acme.z.*;\nclass Use { Circle c; }", True),  # JLS 6.4.1: a wildcard never hides the package's own type
        ("class Use { Circle c; static class Circle { } }", False),
        ("class Use<Circle> { Circle c; }", False),
        ("class Use { <Circle> void m(Circle c) { } }", False),
        ("class Use { com.acme.z.Circle c; }", False),  # spelled out: the package's own type is not meant
        ("class Use { Circle.Part c; }", True),
        ("class Use { int Circle = 1; int m() { return Circle.x; } }", False),  # JLS 6.4.2: a variable wins over a type
        ("class Use { @Circle void m() { } }", True),
        ('class Use { /* Circle */ String c = "Circle"; }', False),
        ("class Use { Object c = Circle.class; }", True),
        ("class Use { java.util.function.Supplier<Object> c = Circle::new; }", True),
    ],
)
def test_links_to_a_same_package_type_are_withheld_where_the_name_may_mean_another(body: str, linked: bool) -> None:
    files = {f"{J}/a/Shapes.java": PEERS[f"{J}/a/Shapes.java"], f"{J}/a/Use.java": f"package com.acme.a;\n{body}\n"}
    assert (f"{J}/a/Use.java", f"{J}/a/Shapes.java") in {(source, target) for source, target, _line in _rows(files, PACKAGE)} or not linked
    assert bool(_rows(files, PACKAGE)) is linked


# --- links: documents ----------------------------------------------------------------------------------------------------------

DOCUMENTED = {
    "src/shop/__init__.py": "from .cart import total\n",
    "src/shop/cart.py": "def total(): ...\n",
    "docs/guide.md": "# The guide\n\n## Paying, twice\n\ntext\n\n## Paying, twice\n\n```\n# In a fence\n```\n",
    f"{J}/a/Rate.java": "package com.acme.a;\npublic class Rate { }\n",
    "README.md": "",
    "pyproject.toml": "[project]\n",
}


@pytest.mark.parametrize(
    ("line", "target"),
    [
        ("See [the cart](../src/shop/cart.py).", "src/shop/cart.py"),
        ("See [the cart](/src/shop/cart.py 'why').", "src/shop/cart.py"),
        ("See [the cart](<../src/shop/cart.py>).", "src/shop/cart.py"),
        ("[cart]: ../src/shop/cart.py", "src/shop/cart.py"),
        ("See [pay](guide.md#paying-twice).", "docs/guide.md"),
        ("See [pay](guide.md#paying-twice-1).", "docs/guide.md"),
        ("See [pay](guide.md#paying-thrice).", None),  # no such heading
        ("See [the cart](../src/shop/cart.py#L1).", "src/shop/cart.py"),
        ("See [the cart](../src/shop/cart.py#L9-L12).", None),  # no such lines
        ("See [the cart](https://example.invalid/src/shop/cart.py).", None),
        ("See https://example.invalid/src/shop/cart.py for it.", None),
        ("See [the cart](../../src/shop/cart.py).", None),  # leaves the project
        ("See [the shop](../src/shop/#top).", None),  # a folder has no headings
        ("See [it](guide.md#in-a-fence).", None),  # a comment in a code block, not a heading
        (r"Matches `[.:](?:\s|$)`.", None),  # no address before the question mark, so not the folder this page is in
        ("See [the cart](src/shop/cart.py).", "src/shop/cart.py"),  # written from the root
        ("Run `src/shop/cart.py`, now.", "src/shop/cart.py"),
        ("Fails at src/shop/cart.py:12.", "src/shop/cart.py"),
        ("Fails at `src/shop/cart.py::total`.", "src/shop/cart.py"),
        ("Not xsrc/shop/cart.py nor src/shop/cart.pyc.", None),
        ("Not C:\\src/shop/cart.py either.", None),
        ("Everything in `src/shop/`.", "src/shop"),
        ("Call `shop.cart.total`.", "src/shop/cart.py"),
        ("Call shop.cart.", "src/shop/cart.py"),
        ("Call `shop.total`.", "src/shop/__init__.py"),
        ("Call `shop.refund`.", None),  # nothing of that name
        ("Uses `com.acme.a.Rate`.", f"{J}/a/Rate.java"),
        ("Uses `com.acme.a.Rate.of`.", f"{J}/a/Rate.java"),
        ("Uses `com.acme.a`.", None),
        ("Edit `cart.py`.", None),  # a bare file name is no path
        ("Edit `pyproject.toml`.", "pyproject.toml"),  # but at the root it is
    ],
)
def test_links_from_a_document(line: str, target: str | None) -> None:
    found = _rows({**DOCUMENTED, "docs/note.md": f"# Note\n\n{line}\n"}, DOCUMENT)
    assert {row for row in found if row[0] == "docs/note.md"} == ({("docs/note.md", target, 3)} if target else set())


def test_links_from_a_root_level_name_need_it_to_be_the_only_one() -> None:
    files = {**DOCUMENTED, "docs/note.md": "Edit `pyproject.toml`.\n", "sub/pyproject.toml": ""}
    assert _rows(files, DOCUMENT) == set()


def test_links_can_be_asked_from_either_end() -> None:
    found = _links(DOCUMENTED | {"docs/note.md": "`src/shop/cart.py`\n"})
    row = Link(DOCUMENT, "docs/note.md", "src/shop/cart.py", 1)
    assert found.forward["docs/note.md"] == (row,)
    assert row in found.back["src/shop/cart.py"]


# --- decisions -----------------------------------------------------------------------------------------------------------------

INDEX = """# Decisions

| ADR | Title | Status | Date |
|---|---|---|---|
| [001](ADR-001-orders.md) | Orders are kept | Accepted | 2026-01-01 |
| [002](ADR-002-order-times.md) | Order times | Accepted; the zone rule is superseded by [ADR-003](ADR-003-zones.md) | 2026-01-02 |
| [003](ADR-003-zones.md) | Zones. Replaces [ADR-002](ADR-002-order-times.md)'s zone rule, does not replace ADR-001; amends ADR-001 | Accepted-with-open-items: item 1 | 2026-01-03 |
| [Dated record](2026-01-04-dated.md) | A record without a number | Proposed | 2026-01-04 |

| Name | Status |
|---|---|
| [not a decision](guide.md) | Done |
"""


def test_decisions_come_from_the_tables_that_list_records() -> None:
    facts = read_facts("docs/decisions/README.md", INDEX.encode())
    assert facts is not None
    assert [(one.name, one.record, one.words, one.line) for one in facts.states] == [
        ("ADR-001", "ADR-001-orders.md", "Accepted", 5),
        ("ADR-002", "ADR-002-order-times.md", "Accepted; the zone rule is superseded by ADR-003", 6),
        ("ADR-003", "ADR-003-zones.md", "Accepted-with-open-items: item 1", 7),
        ("", "2026-01-04-dated.md", "Proposed", 8),
    ]
    assert [(one.newer, one.older, one.words, one.line) for one in facts.replaced] == [
        ("ADR-003", "ADR-002", "the zone rule is superseded by ADR-003", 6),
        ("ADR-003", "ADR-002", "Replaces ADR-002's zone rule, does not replace ADR-001", 7),
    ]


@pytest.mark.parametrize(
    ("line", "words"),
    [
        ("**Status:** Accepted.", "Accepted."),
        ("**Status.** Accepted-with-open-items. Effective on merge.", "Accepted-with-open-items. Effective on merge."),
        ("Status: Proposed", "Proposed"),
        ("- **Status**: Superseded by [ADR-9](ADR-9-x.md)", "Superseded by ADR-9"),
        ("**Status:** Accepted. **Decider:** Operator.", "Accepted."),
        ("**Date:** 2026-12-23. **Decider:** the operator. **Status:** Accepted for Plan 9.", "Accepted for Plan 9."),
        ("The Status: is unclear", None),
        ("**Status at drafting (2026-10-13):** Proposed", None),  # a dated note, not the state it has now
    ],
)
def test_a_record_says_its_own_status_near_its_top(line: str, words: str | None) -> None:
    facts = read_facts("docs/ADR-007-x.md", f"# ADR-007: X\n\n{line}\n\n## Context\n\nStatus: other\n".encode())
    assert facts is not None
    assert [(one.name, one.record, one.words, one.line) for one in facts.states] == ([("ADR-007", "", words, 3)] if words else [])


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("ADR-029 is implemented at `5977155`.", True),
        ("Text before. **ADR-029** was delivered in 5977155abc! Text after.", True),
        ("| x | ADR-029 was shipped in 5977155 |", True),
        ("ADR-029 is not implemented at 5977155.", False),
        ("Nobody showed that ADR-029 is implemented at 5977155.", False),
        ("ADR-029 is implemented at 5977155 only in part.", False),
        ("| x | Nobody showed that ADR-029 is implemented at 5977155 |", False),
        ("| x | ADR-029 is implemented at 5977155 only in part |", False),
        ("ADR-029 will be implemented at 5977155.", False),
        ("ADR-029 is merged at 5977155.", False),
        ("ADR-029's rung 2 is implemented at 5977155.", False),
        ("ADR-029 is implemented.", False),
    ],
)
def test_a_delivery_needs_the_whole_sentence(line: str, found: bool) -> None:
    facts = read_facts("docs/state.md", f"{line}\n".encode())
    assert facts is not None
    assert [(one.name, one.commit[:7], one.line) for one in facts.delivered] == ([("ADR-029", "5977155", 1)] if found else [])


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("ADR-003 replaces ADR-001.", True),
        ("Replaces ADR-001.", True),
        ("ADR-001 is replaced by ADR-003.", True),
        ("ADR-003 never replaces ADR-001.", False),
        ("If accepted, ADR-003 replaces ADR-001.", False),
        ("ADR-001 may be replaced by ADR-003.", False),
        # a condition may also stand behind it, in the same clause
        ("ADR-003 replaces ADR-001 only if the operator approves.", False),
        ("ADR-003 replaces ADR-001, unless the trial fails.", False),
        ("ADR-003 replaces ADR-001 once it is approved.", False),
        ("ADR-001 is replaced by ADR-003 when both are merged.", False),
        ("ADR-001 is superseded by ADR-003 after the merge.", False),
        ("ADR-003 replaces ADR-001, subject to approval.", False),
        ("ADR-003 replaces ADR-001 pending approval.", False),
        ("ADR-003 replaces ADR-001 on approval.", False),
        ("ADR-003 replaces ADR-001's hashes, and every approval must be renewed once (Plan 12).", True),
        ("ADR-003 replaces ADR-001; if it fails, work stops.", True),
        ("ADR-003 replaces ADR-001, which ends when the trial does.", True),
    ],
)
def test_a_replacement_in_doubt_is_not_one(line: str, found: bool) -> None:
    facts = read_facts("docs/ADR-003-x.md", f"# ADR-003: X\n\n{line}\n".encode())
    assert facts is not None
    assert [(one.newer, one.older) for one in facts.replaced if one.sure] == ([("ADR-003", "ADR-001")] if found else [])


def test_a_document_mentions_issues_plans_and_decisions_as_it_writes_them() -> None:
    text = "See #12, #12 and HADOOP-3.\nhttps://github.com/acme/shop/issues/7 and Plan 12.23 (ADR-004), not a#5, &#160; or UTF-8.\n"
    facts = read_facts("docs/x.md", text.encode())
    assert facts is not None
    assert facts.mentions == (
        ("#12", 1),
        ("HADOOP-3", 1),
        ("https://github.com/acme/shop/issues/7", 2),
        ("Plan 12.23", 2),
        ("ADR-004", 2),
        ("UTF-8", 2),
    )


# --- a map of a real folder with real Git ------------------------------------------------------------------------------------------

SHOP = {
    "src/shop/__init__.py": '"""Shop."""\n',
    "src/shop/cart.py": "def total():\n    return 1\n",
    "src/shop/order.py": "from shop.cart import total\n",
    "src/web/__init__.py": '"""Web."""\n',
    "src/web/page.py": "from shop.cart import total\nfrom shop.order import total as other\n",
    "src/idle/__init__.py": '"""Idle."""\n',
    "src/idle/alone.py": "x = 1\n",
    "tests/unit/test_cart.py": "from shop.cart import total\n",
    "docs/guide.md": "# Guide\n\n## Paying\n\nSee `src/shop/cart.py`, asked for in #12.\n",
    "docs/decisions/README.md": INDEX,
    "docs/decisions/ADR-001-orders.md": "# ADR-001: Orders\n\n**Status:** Accepted.\n\n## Decision\n\nUse `src/shop/order.py`.\n",
    "docs/decisions/ADR-002-order-times.md": "# ADR-002: Times\n\n**Status:** Accepted.\n",
    "docs/decisions/ADR-003-zones.md": "# ADR-003: Zones\n\n**Status:** Proposed.\n",
    "secret.env": "KEY=1\n",
}


class Folder:
    """A project folder as its host gives it to the map. The rules are a set of refused paths; everything else is the real disk and Git."""

    def __init__(self, root: Path, refused: Iterable[str] = ("secret.env",)) -> None:
        self.root = root
        self.refused = set(refused)
        self.misplaced: set[str] = set()  # there, admitted by name and refused by place, as behind a link
        self.open_files: set[str] = set()
        self.unlisted = 0
        self.reads: list[str] = []
        self.slow: Callable[[str], None] = lambda _path: None

    def place(self, path: str) -> str:
        return str(self.root / path)

    def reader(self) -> Folder:
        return self

    def names(self, check: Callable[[], None]) -> tuple[Sequence[str], int]:
        found = []
        for path in sorted(self.root.rglob("*")):
            check()
            name = path.relative_to(self.root).as_posix()
            if path.is_file() and not name.startswith(".git/") and name not in self.refused | self.misplaced:
                found.append(name)
        return found, self.unlisted

    def read(self, path: str, max_bytes: int) -> bytes | None:
        self.reads.append(path)
        self.slow(path)
        try:
            data = (self.root / path).read_bytes()
        except OSError:
            return None
        return data if path not in self.refused and len(data) <= max_bytes and b"\0" not in data else None

    def admits(self, path: str) -> bool:
        return path not in self.refused | self.misplaced and (self.root / path).is_file()

    def may_name(self, path: str) -> bool:
        return path not in self.refused

    def head(self) -> str:
        return _git(self.root, "rev-parse", "HEAD")

    def unsaved(self) -> set[str]:
        return self.open_files


def _git(root: Path, *args: str) -> str:
    settings = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.autocrlf=false", "-c", "commit.gpgsign=false"]
    done = subprocess.run(["git", *settings, "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _write(root: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _commit(root: Path, subject: str) -> str:
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", subject)
    return _git(root, "rev-parse", "HEAD")


@pytest.fixture(scope="module")
def _template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("template") / "shop"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main", "--template=")
    _write(root, SHOP)
    _commit(root, "SHOP-1. Open the shop")
    _write(root, {"src/shop/cart.py": "def total():\n    return 2\n"})
    _commit(root, "Count twice (#12), as ADR-001 says")
    return root


@pytest.fixture
def shop(_template: Path, tmp_path: Path) -> Iterator[tuple[Folder, ProjectMap]]:
    shutil.copytree(_template, tmp_path / "shop")
    folder = Folder(tmp_path / "shop")
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    yield folder, project
    project.close()


PATIENT = replace(LIMITS, lookup_seconds=30.0)  # a busy test machine may take longer than a lookup is given


@contextmanager
def _map(folder: Folder, **limits: Any) -> Iterator[ProjectMap]:
    """Another map of this folder, scanned once."""
    with closing(ProjectMap(folder, limits=replace(PATIENT, **limits))) as project:
        project.request_refresh()
        assert project.wait(30)
        yield project


def _found(page: Page, kind: str) -> list[tuple[str, str, int]]:
    return [(row.source, row.target, row.line) for row in page.rows if row.kind == kind]


def test_a_files_page_says_what_it_rests_on_and_what_rests_on_it(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    page = project.lookup("src/shop/cart.py")
    head = folder.head()
    first = _git(folder.root, "rev-parse", "HEAD~1")
    assert page.state == "ready"
    assert _found(page, "imports") == [("src/shop/order.py", "src/shop/cart.py", 1), ("src/web/page.py", "src/shop/cart.py", 1)]
    assert _found(page, "test imports") == [("tests/unit/test_cart.py", "src/shop/cart.py", 1)]
    assert _found(page, "document") == [("docs/guide.md", "src/shop/cart.py", 5)]
    assert [(row.source, row.words) for row in page.rows if row.kind == "commit"] == [
        (head, "Count twice (#12), as ADR-001 says"),
        (first, "SHOP-1. Open the shop"),
    ]
    assert page.nothing == ("imports",)  # it imports nothing of the project, and the page says so
    for said in ("src/shop/order.py:1", "tests/unit/test_cart.py:1", 'docs/guide.md:5 under "Paying"', head, first, "Count twice"):
        assert said in page.text
    assert len(page.text.encode()) <= 8192


def test_every_shown_link_is_one_line_that_names_both_its_ends(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    for target in ("src/shop/cart.py", "src/web/page.py", "src/shop", "docs/decisions/ADR-003-zones.md"):
        page = project.lookup(target)
        lines = page.text.splitlines()
        assert page.rows
        for row in page.rows:
            if row.kind in {"imports", "test imports", "document", "names", "test names"}:
                short = row.target.removeprefix(f"{target}/")  # a folder's page names its own files from that folder
                assert any(row.source in line and (row.target in line or (target in line and short in line)) for line in lines), row


def test_a_page_with_nothing_says_where_it_looked(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    page = project.lookup("src/idle/alone.py")
    assert set(page.nothing) == {"imports", "imported by", "tests", "documents", "decisions"}
    assert "8 Python files" in page.text and "5 Markdown files" in page.text


def test_a_folders_page_gives_one_proof_for_each_folder_it_uses_or_is_used_by(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    page = project.lookup("src/shop")
    assert _found(page, "used by") == [("src/web", "src/shop", 1)]
    assert "src/shop is used by src/web/page.py:1 (imports cart.py)" in page.text
    assert _found(page, "test imports") == [("tests/unit/test_cart.py", "src/shop/cart.py", 1)]
    assert "relies on" in page.nothing
    assert _found(project.lookup("src/web"), "relies on") == [("src/web", "src/shop", 1)]
    assert "src/web relies on src/shop/cart.py (imported at page.py:1)" in project.lookup("src/web").text


def test_a_decisions_page_gives_the_index_the_record_and_what_replaced_it(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    page = project.lookup("docs/decisions/ADR-002-order-times.md")
    index = "docs/decisions/README.md"
    assert [(row.words, row.path, row.line) for row in page.rows if row.kind == "status"] == [
        ("Accepted; the zone rule is superseded by ADR-003", index, 6),
        ("Accepted.", "docs/decisions/ADR-002-order-times.md", 3),
    ]
    assert [(row.source, row.target, row.line) for row in page.rows if row.kind == "replaces"] == [
        ("ADR-003", "ADR-002", 6),
        ("ADR-003", "ADR-002", 7),
    ]
    assert "ADR-003 replaces ADR-002" in page.text
    assert "implementation not verified" in page.text
    first = project.lookup("docs/decisions/ADR-001-orders.md")
    assert [row.source for row in first.rows if row.kind == "commit" and row.target == "ADR-001"] == [folder.head()]
    assert "replaces" in first.nothing


def test_a_code_page_shows_the_decisions_whose_records_name_it(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    page = project.lookup("src/shop/order.py")
    assert [(row.source, row.target, row.words) for row in page.rows if row.kind == "status"] == [
        ("ADR-001", "src/shop/order.py", "Accepted")
    ]


MORE = """| ADR | Title | Status |
|---|---|---|
| [003](decisions/ADR-003-zones.md) | Zones. Replaces ADR-009 | Accepted |
| [003](decisions/ADR-003-zones.md) | Zones. Replaces ADR-001 | Accepted |
"""


def test_a_decision_number_that_two_records_carry_belongs_to_neither(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    named = {f"docs/{place}/ADR-009-{place}.md": "# ADR-009: Nine\n\n**Status:** Accepted.\n" for place in ("old", "new")}
    _write(folder.root, {**named, "docs/more.md": MORE})
    with _map(folder) as project:
        assert "ADR-001" in [row.target for row in project.lookup("docs/decisions/ADR-003-zones.md").rows if row.kind == "replaces"]
        assert not [row for row in project.lookup("docs/decisions/ADR-003-zones.md").rows if row.target == "ADR-009"]


def test_a_delivery_is_shown_only_from_a_page_in_git_and_for_a_commit_in_this_history(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    root, record = folder.root, "docs/decisions/ADR-001-orders.md"
    here = _git(root, "rev-parse", "HEAD~1")
    _git(root, "checkout", "-q", "-b", "side")
    _write(root, {"side.md": "x\n"})
    aside = _commit(root, "On a side branch")
    _git(root, "checkout", "-q", "main")
    _write(root, {"docs/state.md": f"ADR-001 was delivered in {here[:10]}.\n\nADR-001 was delivered in {aside[:10]}.\n"})
    with _map(folder) as project:
        assert _found(project.lookup(record), "delivered") == []  # the page itself is not in Git yet
    _commit(root, "The state of things")
    with _map(folder) as project:
        page = project.lookup(record)
        assert _found(page, "delivered") == [("ADR-001", here, 1)] and aside[:10] not in page.text


def test_a_page_does_not_say_none_where_it_could_not_tell(tmp_path: Path) -> None:
    twin = "package com.acme.z;\npublic class Twin { }\n"
    user = "package com.acme.b;\nimport com.acme.z.Twin;\nclass User { Twin t; }\n"
    one, two = "one/src/main/java/com/acme/z", "two/src/main/java/com/acme/z"
    _write(tmp_path, {f"{one}/Twin.java": twin, f"{two}/Twin.java": twin, f"{J}/b/User.java": user, "docs/n.md": "Uses com.acme.z.Twin.\n"})
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    with _map(folder) as project:
        for target in (f"{J}/b/User.java", f"{J}/b"):
            page = project.lookup(target)
            assert "imports" not in page.nothing and "relies on" not in page.nothing and "No import of a project file" not in page.text
            assert "No import of a file outside it" not in page.text
            assert "Not shown: 1 reference" in page.text and "could not be tied to one project file" in page.text
        for target, said in ((f"{one}/Twin.java", "2 references that may mean this file."), (one, "references that may mean it or one of")):
            page = project.lookup(target)
            assert not {"imported by", "used by", "tests", "documents"} & set(page.nothing)
            assert f"Not shown: {said}" in page.text  # a folder's files may share one reference, so there is no number to give
        assert "names" not in project.lookup("docs/n.md").nothing
        assert "Not shown: 1 reference in docs/n.md" in project.lookup("docs/n.md").text


@contextmanager
def _plain(root: Path, files: Mapping[str, str], **limits: Any) -> Iterator[ProjectMap]:
    """The map of a folder outside Git."""
    _write(root, files)
    folder = Folder(root)
    folder.head = lambda: ""  # type: ignore[method-assign]
    with _map(folder, **limits) as project:
        yield project


def test_a_file_named_only_by_its_name_is_not_said_to_go_unnamed(tmp_path: Path) -> None:
    record = "# ADR-001: One\n\n**Status:** Accepted.\n\nWe keep cart.py.\n"
    with _plain(tmp_path, {"src/shop/cart.py": "x = 1\n", "src/shop/order.py": "x = 1\n", "docs/ADR-001-one.md": record}) as project:
        page = project.lookup("src/shop/cart.py")
        assert not {"documents", "decisions"} & set(page.nothing) and page.rows == ()
        assert "Not shown: 1 reference that may mean this file." in page.text
        assert "documents" not in project.lookup("src/shop").nothing
        assert {"documents", "decisions"} <= set(project.lookup("src/shop/order.py").nothing)


def test_the_end_of_a_path_may_mean_only_what_ends_with_it(tmp_path: Path) -> None:
    files = {
        "src/shop/cart.py": "x = 1\n",
        "src/workshop/cart.py": "x = 1\n",
        "src/lib/tool/run.py": "x = 1\n",
        "docs/notes.md": "# Notes\n\nnotes.md speaks of ../shop/cart.py and the folder tool/.\n",
    }
    with _plain(tmp_path, files) as project:
        said = {
            target
            for target in ("src/shop/cart.py", "src/workshop/cart.py", "docs/notes.md", "src/lib/tool", "src/workshop")
            if "documents" in project.lookup(target).nothing
        }
        assert said == {"src/workshop/cart.py", "docs/notes.md", "src/workshop"}


def test_a_packages_own_file_is_not_said_to_go_unimported_where_its_modules_are(tmp_path: Path) -> None:
    files = {
        "pkg/__init__.py": "x = 1\n",
        "pkg/mod.py": "y = 1\n",
        "pkg/sub/__init__.py": "z = 1\n",
        "pkg/sub/deep.py": "w = 1\n",
        "idle/__init__.py": "x = 1\n",
        "idle/mod.py": "y = 1\n",
        "idle/peer.py": "import idle.mod\n",
        "own/__init__.py": "from own.mod import y\n",
        "own/mod.py": "y = 1\n",
        "far/__init__.py": "x = 1\n",
        "far/sub/__init__.py": "z = 1\n",
        "far/sub/deep.py": "w = 1\n",
        "app.py": "from pkg.sub.deep import w\n",
        "tests/test_mod.py": "import pkg.mod\nimport far.sub.deep\n",
    }
    with _plain(tmp_path, files) as project:
        page = project.lookup("pkg/__init__.py")
        assert not {"imported by", "tests"} & set(page.nothing)
        assert "Files under pkg are imported, which runs pkg/__init__.py too. That is not listed." in page.text
        folder = project.lookup("pkg")
        assert "used by" not in folder.nothing and "Files under pkg are imported" in folder.text
        assert "tests" not in project.lookup("pkg").nothing and "tests" in project.lookup("pkg/sub/__init__.py").nothing
        assert set(project.lookup("far").nothing) & {"tests", "used by"} == {"used by"}
        page = project.lookup("idle/__init__.py")
        assert "tests" in page.nothing and "imported by" not in page.nothing  # `import idle.mod` runs it, from inside the package too
        assert "Files under idle are imported, which runs idle/__init__.py too. That is not listed." in page.text
        page = project.lookup("idle")
        assert {"tests", "used by"} <= set(page.nothing) and "which runs" not in page.text
        page = project.lookup("own/__init__.py")  # what it imports itself is no use of it
        assert "imported by" in page.nothing and "which runs" not in page.text


def test_a_file_that_could_not_be_read_leaves_open_who_uses_it_and_what_its_folder_needs(tmp_path: Path) -> None:
    broken, large = f"{J}/a/Broken.java", "big/large.py"
    files = {
        broken: "package com.acme.a;\nclass Broken {{{\n",
        f"{J}/a/Fine.java": "package com.acme.a;\nclass Fine { }\n",
        f"{J}/a/User.java": "package com.acme.a;\nclass User { Broken b; }\n",
        "small.py": "x = 1\n",
        large: "import small\n" + "y = 1\n" * 100,
    }
    with _plain(tmp_path, files, file=300) as project:
        for target in (broken, f"{J}/a"):
            page = project.lookup(target)
            assert not {"imported by", "used by", "tests", "imports", "relies on"} & set(page.nothing), target
        assert f"{broken} was not parsed, so what it imports and who uses it is not known." in project.lookup(broken).text
        assert f"Not parsed: {broken}, so rows may be missing." in project.lookup(f"{J}/a").text
        assert {"imported by", "tests"} <= set(project.lookup(large).nothing)  # a Python file goes by its path
        folder = project.lookup("big")
        assert "relies on" not in folder.nothing and "Not parsed: big/large.py, so" in folder.text


def test_a_page_says_what_it_looked_for(tmp_path: Path) -> None:
    files = {
        "src/one/a.py": "x = 1\n",
        "src/one/test_a.py": "import two.b\n",
        "src/two/__init__.py": "y = 1\n",
        "src/two/b.py": "y = 1\n",
        f"{J}/a/Fine.java": "package com.acme.a;\nclass Fine { }\n",
        f"{J}/a/Other.java": "package com.acme.a;\nclass Other { }\n",
        f"{JT}/a/TestOther.java": "package com.acme.a;\nclass TestOther { Other o; }\n",
        f"{J}/c/Lone.java": "package com.acme.c;\nclass Lone { }\n",
    }
    with _plain(tmp_path, files) as project:
        python = project.lookup("src/one/a.py").text
        assert "No test that imports src/one/a.py was found in the project's 1 Python test file." in python
        foot = "Not read: names in strings, full type names in Java code, web addresses, paths with backslashes and links to empty files."
        assert foot in python
        java = project.lookup(f"{J}/a/Fine.java").text
        assert f"No test that imports {J}/a/Fine.java, or names it in its own package, was found in the project's 1 Java test file." in java
        assert "No import of a file outside it was found in src/one, tests aside." in project.lookup("src/one").text
        assert "No test that imports a file of src/one was found." in project.lookup("src/one").text
        assert "No import of a file outside it was found in src/two.\n" in project.lookup("src/two").text
        assert f"No test that imports a file of {J}/c, or names it in its own package, was found." in project.lookup(f"{J}/c").text


def test_a_file_the_map_never_reads_still_has_its_page_and_its_rows(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/paper.pdf").write_bytes(b"%PDF\0\0")
    (tmp_path / "docs/large.txt").write_bytes(b"x" * 400)
    with _plain(tmp_path, {"docs/n.md": "See [it](paper.pdf) and [that](large.txt).\n"}, file=300, proof_bytes=300) as project:
        folder = project._workspace
        for name in ("docs/paper.pdf", "docs/large.txt"):
            page = project.lookup(name)
            assert (page.state, page.withheld, _found(page, "document")) == ("ready", 0, [("docs/n.md", name, 1)])
        assert len(_found(project.lookup("docs/n.md"), "document")) == 2
        assert isinstance(folder, Folder) and folder.reads.count("docs/paper.pdf") == 0
        folder.refused.add("docs/paper.pdf")
        assert project.lookup("docs/paper.pdf").state == "unknown"
        page = project.lookup("docs/n.md")
        assert (page.withheld, _found(page, "document")) == (1, [("docs/n.md", "docs/large.txt", 1)])


def test_a_file_named_as_the_source_folder_has_a_page(tmp_path: Path) -> None:
    with _plain(tmp_path, {"src.py": "x = 1\n"}) as project:
        assert project.lookup("src.py").text.startswith("src.py: a saved Python file in the project folder, module src\n")


def test_a_name_that_cannot_be_printed_is_counted_as_not_read(tmp_path: Path) -> None:
    _write(tmp_path, {"a.py": "x = 1\n"})
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    listed = folder.names
    folder.names = lambda check: ([*listed(check)[0], "bad\x07name.py"], 0)  # type: ignore[method-assign]
    with _map(folder) as project:
        assert "; 1 file could not be read" in project.lookup("a.py").text


def test_a_project_inside_a_repository_has_pages_for_its_own_part(tmp_path: Path) -> None:
    java = "package {0};\n{1}public class {2} {{ }}\n"
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(
        tmp_path,
        {
            "other/x.py": "",
            "app/pkg/__init__.py": "",
            "app/pkg/one.py": "",
            "app/pkg/two.py": "x = 1\n",
            "app/broken.py": "def (:\n    import pkg.two\n",
            "app/svc/pom.xml": "<project/>",
            "app/svc/src/main/java/k/A.java": java.format("k", "import m.B;\n", "A"),
            "app/lib/pom.xml": "<project/>",
            "app/lib/src/main/java/m/B.java": java.format("m", "", "B"),
        },
    )
    first = _commit(tmp_path, "All of it")
    _write(tmp_path, {"other/x.py": "y = 2\n"})
    _commit(tmp_path, "Not in this project")
    with _map(Folder(tmp_path / "app")) as project:
        two = project.lookup("pkg/two.py")
        assert [row.source for row in two.rows if row.kind == "commit"] == [first] and "all 2 commits" in two.text
        assert "Not known: broken.py has the name but does not parse." in two.text and not {"imported by", "tests"} & set(two.nothing)
        assert {"imported by", "tests"} <= set(project.lookup("pkg/one.py").nothing)  # a name that file does not hold
        assert "broken.py was not parsed, so what it imports is not known." in project.lookup("broken.py").text
        module = project.lookup("svc")
        assert module.text.startswith("svc: a folder (2 files when scanned), a Maven or Gradle module\n")
        assert _found(module, "relies on") == [("svc", "lib", 2)]
        assert "in the Maven or Gradle module svc" in project.lookup("svc/src/main/java/k/A.java").text


def test_an_unknown_or_refused_name_gets_no_page(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    for name in ("src/shop/gone.py", "secret.env", "../outside.py", "/etc/passwd", "src\\shop\\cart.py", "", "src/*"):
        page = project.lookup(name)
        assert (page.state, page.rows) == ("unknown", ())


# --- freshness -------------------------------------------------------------------------------------------------------------------


def test_freshness_an_edited_source_is_withheld_until_the_map_has_read_it_again(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"src/web/page.py": "import json\n"})
    page = project.lookup("src/shop/cart.py")
    assert ("src/web/page.py", "src/shop/cart.py", 1) not in _found(page, "imports")
    assert ("src/shop/order.py", "src/shop/cart.py", 1) in _found(page, "imports")
    assert page.withheld >= 1 and "changed since" in page.text
    project.request_refresh()
    assert project.wait(30)
    after = project.lookup("src/shop/cart.py")
    assert (after.withheld, _found(after, "imports")) == (0, [("src/shop/order.py", "src/shop/cart.py", 1)])


def test_freshness_an_edit_that_keeps_size_and_time_is_caught_by_its_hash(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    path = folder.root / "src/web/page.py"
    before = path.stat()
    path.write_bytes(path.read_bytes().replace(b"shop.cart", b"shop.card"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert ("src/web/page.py", "src/shop/cart.py", 1) not in _found(project.lookup("src/shop/cart.py"), "imports")


def test_freshness_a_deleted_or_newly_refused_or_unsaved_source_is_withheld(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    link = ("src/web/page.py", "src/shop/cart.py", 1)
    folder.open_files = {"src/web/page.py"}
    assert link not in _found(project.lookup("src/shop/cart.py"), "imports")
    folder.open_files = set()
    folder.refused.add("src/web/page.py")
    assert link not in _found(project.lookup("src/shop/cart.py"), "imports")
    folder.refused.discard("src/web/page.py")
    assert link in _found(project.lookup("src/shop/cart.py"), "imports")
    (folder.root / "src/web/page.py").unlink()
    assert link not in _found(project.lookup("src/shop/cart.py"), "imports")


def test_freshness_a_refused_target_gets_no_page(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    folder.refused.add("src/shop/cart.py")
    page = project.lookup("src/shop/cart.py")
    assert (page.state, page.rows) == ("unknown", ())
    assert "shop" not in page.text.replace("src/shop/cart.py", "")


def test_freshness_a_refused_file_with_unsaved_edits_gets_no_page(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    folder.open_files = {"src/shop/cart.py"}
    assert project.lookup("src/shop/cart.py").state == "ready"
    folder.refused.add("src/shop/cart.py")
    assert project.lookup("src/shop/cart.py").state == "unknown"


def test_freshness_a_folder_whose_files_are_all_refused_gets_no_page(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    folder.refused |= {"src/idle/__init__.py"}
    assert project.lookup("src/idle").state == "ready"  # one of its files is still shared
    folder.refused |= {"src/idle/alone.py"}
    page = project.lookup("src/idle")
    assert (page.state, page.rows) == ("unknown", ())
    assert "file" not in page.text.replace("No saved file or folder", "")


ONE_TYPE = "package {};\n{}public class {} {{}}\n"
MAIN = "src/main/java"


@pytest.fixture
def modules(tmp_path: Path) -> Iterator[tuple[Folder, ProjectMap]]:
    """Two Maven modules, and a Python package beside them."""
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(
        tmp_path,
        {
            "svc/pom.xml": "<project/>",
            f"svc/{MAIN}/k/A.java": ONE_TYPE.format("k", "", "A"),
            f"svc/{MAIN}/k/B.java": ONE_TYPE.format("k", "", "B"),
            "svc/src/test/java/k/TestA.java": "package k;\nclass TestA { A a; }\n",
            "svc/src/test/java/k/VoteA.java": "package k;\nclass VoteA { A a; }\n",
            "svc/src/test/java/k/UseB.java": "package k;\nimport k.B;\nclass UseB { A a; B b; }\n",
            "kit/__init__.py": "",
            "kit/tool.py": "x = 1\n",
        },
    )
    _commit(tmp_path, "All of it")
    folder = Folder(tmp_path)
    with _map(folder) as project:
        yield folder, project


def test_freshness_a_header_says_only_what_still_stands(modules: tuple[Folder, ProjectMap]) -> None:
    folder, project = modules
    java, package, module = f"svc/{MAIN}/k/A.java", ", declares package k (line 1)", ", in the Maven or Gradle module svc"
    first = f"{java}: a saved Java file in svc/{MAIN}/k"
    assert project.lookup(java).text.startswith(f"{first}{package}{module}\n")
    assert project.lookup(f"svc/{MAIN}/k").text.startswith(f"svc/{MAIN}/k: a folder (2 files when scanned), the Java package k\n")
    assert project.lookup("kit/tool.py").text.startswith("kit/tool.py: a saved Python file in kit, module kit.tool\n")
    assert project.lookup("kit").text.startswith("kit: a folder (2 files when scanned), a Python package\n")
    folder.open_files = {java}
    assert project.lookup(java).text.startswith(f"{first}{module}\n")
    folder.open_files = set()
    _write(folder.root, {java: ONE_TYPE.format("other", "", "A"), "svc/src/pom.xml": "<project/>"})  # and a nearer module
    assert project.lookup(java).text.startswith(f"{first}\n")
    assert project.lookup(f"svc/{MAIN}/k").text.startswith(f"svc/{MAIN}/k: a folder (2 files when scanned)\n")
    (folder.root / "svc/pom.xml").unlink()
    assert project.lookup("svc").text.startswith("svc: a folder (6 files when scanned)\n")
    (folder.root / "kit/__init__.py").unlink()
    assert project.lookup("kit/tool.py").text.startswith("kit/tool.py: a saved Python file in kit\n")
    assert project.lookup("kit").text.startswith("kit: a folder (2 files when scanned)\n")


def test_a_folders_page_tells_tests_that_import_from_tests_that_only_name(modules: tuple[Folder, ProjectMap]) -> None:
    _folder, project = modules
    text, tests = project.lookup(f"svc/{MAIN}/k").text, "svc/src/test/java/k"
    assert f"Files of svc/{MAIN}/k are imported by the tests {tests}/UseB.java:2 (B.java)\n" in text  # it names A as well
    named = f"{tests}/TestA.java:2 (A.java), {tests}/VoteA.java:2 (A.java)"  # one list, though a test that imports stands between them
    assert f"Files of svc/{MAIN}/k are named, as same-package candidates, by the tests {named}\n" in text


def test_a_folders_history_holds_what_was_deleted_from_it(modules: tuple[Folder, ProjectMap]) -> None:
    folder, _project = modules
    root = folder.root
    _write(
        root,
        {
            "docs/guide.md": "# Guide\n",
            "docs/old/deep/plan.md": "# Plan\n",
            f"svc/{MAIN}/gone/C.java": ONE_TYPE.format("gone", "", "C"),
            f"svc/{MAIN}/k/gone/E.java": ONE_TYPE.format("k.gone", "", "E"),
            "svc/part/pom.xml": "<project/>",
            f"svc/part/{MAIN}/p/D.java": ONE_TYPE.format("p", "", "D"),
        },
    )
    came = _commit(root, "More of it")
    _write(root, {"docs/secret.env": "KEY=1\n"})
    folder.refused.add("docs/secret.env")
    secret = _commit(root, "Rotate the key")
    _write(root, {"docs/blob.md": "\0\n"})  # there and refused for what it holds
    _commit(root, "Add a blob")
    _write(root, {"docs/link.md": "# Elsewhere\n"})
    folder.misplaced.add("docs/link.md")
    _commit(root, "Point elsewhere")
    shutil.rmtree(root / "docs/old")
    old = _commit(root, "Drop the plan")
    shutil.rmtree(root / f"svc/{MAIN}/gone")
    shutil.rmtree(root / f"svc/{MAIN}/k/gone")
    gone = _commit(root, "Drop C and E")
    shutil.rmtree(root / "svc/part")
    part = _commit(root, "Drop a module inside")

    def commits(page: Page) -> list[str]:
        return [row.source for row in page.rows if row.kind == "commit"]

    with _map(folder) as project:
        docs, svc, package = (project.lookup(name) for name in ("docs", "svc", f"svc/{MAIN}/k"))
        folder.refused = {"docs/old/deep/plan.md"}  # HEAD stays, so the history is kept, and it is judged by the rules of now
        project.request_refresh()
        assert project.wait(30)
        assert commits(project.lookup("docs")) == [secret, came]
        assert gone in commits(project.lookup("svc"))
    assert commits(docs) == [old, came]  # what the file rules refuse, by name, by place or for what it holds, has no history here
    assert not any(subject in docs.text for subject in ("Rotate the key", "Add a blob", "Point elsewhere"))
    assert commits(svc)[:-1] == [gone, came] and part not in commits(svc)  # that module had a build file of its own
    assert len(commits(package)) == 1  # a package is its own files, not what lay below it or beside it
    said = "Some of these commits changed only files that the map does not hold now."
    assert said in docs.text and said in svc.text and said not in package.text


def test_a_condition_on_a_replacement_is_pointed_at_and_not_called_missing(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    where = "docs/decisions/ADR-005-taxes.md"
    _write(folder.root, {where: "# ADR-005: Taxes\n\n**Status:** Proposed.\n\nADR-005 replaces ADR-002 only if the operator approves.\n"})
    with _map(folder) as project:
        page = project.lookup(where)
    assert _found(page, "replaces") == [] and "ADR-005 replaces" not in page.text
    assert "replaces" not in page.nothing and "No statement that ADR-005" not in page.text
    assert f"Not listed: {where}:5 ties a replacement of or by ADR-005 to a condition." in page.text


def test_a_folder_that_could_not_be_listed_ends_every_no(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    assert {"imported by", "tests", "documents"} <= set(project.lookup("src/idle/alone.py").nothing)
    folder.unlisted = 1
    with _map(folder) as other:
        page = other.lookup("src/idle/alone.py")
    assert set(page.nothing) <= {"commits"} and "found in the project's" not in page.text
    assert "1 folder could not be listed, so what is not listed here is not known." in page.text


def test_freshness_a_new_file_of_the_same_name_makes_the_owner_doubtful(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"src/shop/cart/__init__.py": "total = 1\n"})
    assert _found(project.lookup("src/shop/cart.py"), "imports") == []


def test_freshness_a_folder_that_is_gone_is_no_longer_linked(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    _write(folder.root, {"docs/note.md": "All of `src/idle/`.\n"})
    with _map(folder) as project:
        assert _found(project.lookup("docs/note.md"), "document") == [("docs/note.md", "src/idle", 1)]
        shutil.rmtree(folder.root / "src/idle")
        assert _found(project.lookup("docs/note.md"), "document") == []


@pytest.mark.parametrize("own", ["", None])
def test_freshness_a_submodules_row_rests_on_what_its_package_binds(tmp_path: Path, own: str | None) -> None:
    files = {"shop/cart.py": "x = 1\n", "web.py": "from shop import cart\n"} | ({} if own is None else {"shop/__init__.py": own})
    with _plain(tmp_path, files) as project:
        page = project.lookup("shop/cart.py")
        assert _found(page, "imports") == [("web.py", "shop/cart.py", 1)]
        assert page.rows[0].also == ("shop/__init__.py",)
        _write(tmp_path, {"shop/__init__.py": "cart = 1\n"})  # now the name means this
        page = project.lookup("shop/cart.py")
        assert (_found(page, "imports"), page.withheld) == ([], 1)


def test_freshness_a_changed_file_is_not_said_to_import_nothing(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"src/idle/alone.py": "import shop.cart\n"})
    nothing = project.lookup("src/idle/alone.py").nothing
    assert "imports" not in nothing and "imported by" in nothing


def test_freshness_a_file_that_came_while_the_scan_listed_its_folder_is_noticed(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    listed = folder.names

    def names(check: Callable[[], None]) -> tuple[Sequence[str], int]:
        found = listed(check)
        _write(folder.root, {"src/web/late.py": "import idle.alone\n"})
        return found

    folder.names = names  # type: ignore[method-assign]
    with _map(folder) as project:
        assert project.lookup("src/idle/alone.py").nothing == ()


def test_freshness_a_refresh_reads_an_edit_that_keeps_the_size(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    path = folder.root / "src/web/page.py"
    path.write_bytes(path.read_bytes().replace(b"shop.cart", b"shop.card"))
    project.request_refresh()
    assert project.wait(30)
    page = project.lookup("src/shop/cart.py")
    assert (page.withheld, _found(page, "imports")) == (0, [("src/shop/order.py", "src/shop/cart.py", 1)])


def test_freshness_nothing_found_is_not_said_once_files_came_or_went(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"src/web/new.py": "import idle.alone\n"})
    page = project.lookup("src/idle/alone.py")
    assert page.nothing == ()
    assert "not known" in page.text


def test_freshness_commits_are_withheld_when_the_head_moved(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"other.md": "x\n"})
    _commit(folder.root, "Another")
    page = project.lookup("src/shop/cart.py")
    assert [row for row in page.rows if row.kind == "commit"] == []
    project.request_refresh()
    assert project.wait(30)
    assert len([row for row in project.lookup("src/shop/cart.py").rows if row.kind == "commit"]) == 2


def test_freshness_a_refresh_reads_only_what_changed(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"src/web/page.py": "from shop.cart import total\n"})
    (folder.root / "src/shop/order.py").rename(folder.root / "src/shop/sale.py")
    folder.reads.clear()
    project.request_refresh()
    assert project.wait(30)
    assert sorted(folder.reads) == ["src/shop/sale.py", "src/web/page.py"]
    assert _found(project.lookup("src/shop/cart.py"), "imports") == [
        ("src/shop/sale.py", "src/shop/cart.py", 1),
        ("src/web/page.py", "src/shop/cart.py", 1),
    ]


def test_freshness_same_package_names_wait_when_any_file_of_the_package_changed(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, PEERS)
    _commit(tmp_path, "Shapes")
    folder = Folder(tmp_path)
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    target = f"{J}/a/Draw.java"
    assert _found(project.lookup(target), "test names") == [(f"{JT}/a/TestDraw.java", target, 4)]
    _write(tmp_path, {f"{J}/a/Pen.java": "package com.acme.a;\n\nclass Pen<T> { }\nclass Draw { }\n"})  # a second Draw, in another file
    assert _found(project.lookup(target), "test names") == []
    project.close()


def test_freshness_same_package_names_wait_when_a_file_joins_the_package(tmp_path: Path) -> None:
    _write(tmp_path, PEERS)
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    target = f"{J}/a/Draw.java"
    with _map(folder) as project:
        assert len(_found(project.lookup(target), "test names")) == 1
        _write(tmp_path, {f"{J}/a/Joined.java": "package com.acme.a;\n\nclass Joined { }\nclass Draw { }\n"})
        assert _found(project.lookup(target), "test names") == []


def test_freshness_an_old_scan_or_a_withheld_row_asks_for_a_refresh_at_most_once_a_minute(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    now = [time.monotonic()]
    aged = ProjectMap(folder, limits=PATIENT, clock=lambda: now[0])
    aged.request_refresh()
    assert aged.wait(30)
    scans = aged.scans
    aged.lookup("src/shop/cart.py")
    assert aged.wait(30) and aged.scans == scans  # it is not a minute old
    now[0] += 61
    aged.lookup("src/shop/cart.py")
    assert aged.wait(30) and aged.scans == scans + 1
    _write(folder.root, {"src/web/page.py": "import json\n"})
    aged.lookup("src/shop/cart.py")
    assert aged.wait(30) and aged.scans == scans + 1  # withheld, but the last one just ended
    now[0] += 61
    aged.lookup("src/shop/cart.py")
    assert aged.wait(30) and aged.scans == scans + 2
    aged.close()


# --- limits ------------------------------------------------------------------------------------------------------------------------


def test_a_scan_reads_files_side_by_side(tmp_path: Path) -> None:
    _write(tmp_path, {f"src/one{number}.py": "x = 1\n" for number in range(4)})
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    both = threading.Barrier(2)
    folder.slow = lambda _path: both.wait(5) and None
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    folder.slow = lambda _path: None
    assert "module one1" in project.lookup("src/one1.py").text
    project.close()


@pytest.mark.skipif(os.name != "nt", reason="only Git for Windows puts a launcher on PATH")
def test_the_git_it_starts_is_the_one_that_does_the_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Killing the launcher at the time limit would leave the Git it started running, and the map waiting for its output."""
    working = Path(_git(tmp_path, "--exec-path"))
    launcher = working.parents[2] / "cmd" / "git.exe"
    if not launcher.is_file():
        pytest.skip("this Git has no launcher")
    monkeypatch.setenv("PATH", str(launcher.parent))
    project_map._working_git.cache_clear()
    try:
        assert Path(project_map.git_command(str(tmp_path), "version")[0]).parent == working
    finally:
        project_map._working_git.cache_clear()


def test_a_reader_that_fails_ends_the_scan_with_a_reason(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    _write(tmp_path, {"src/one.py": "x = 1\n"})
    folder = Folder(tmp_path)

    folder.head = lambda: ""  # type: ignore[method-assign]

    def fail(_path: str) -> None:
        raise TimeoutError("the disk gave up")  # what a wait in this code raises too

    folder.slow = fail
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(10)
    assert project.lookup("src/one.py").state == "unavailable"
    assert "TimeoutError" in caplog.text and "at fail:" in caplog.text and "read:" in caplog.text
    assert "the disk gave up" not in caplog.text  # a reader's words may hold a path
    project.close()


def test_reading_a_java_file_keeps_none_of_its_text() -> None:
    """The parser can take its text in pieces, which would let other threads run, but its binding never lets go of a piece."""
    text = b"package com.acme.a;\nclass Large { }\n" + b"// a line of text\n" * 6000
    read_facts(f"{J}/a/Large.java", text)
    tracemalloc.start()
    try:
        before = tracemalloc.get_traced_memory()[0]
        for number in range(20):
            read_facts(f"{J}/a/Large.java", text + b"// %d\n" % number)
        gc.collect()
        assert tracemalloc.get_traced_memory()[0] - before < len(text)
    finally:
        tracemalloc.stop()


def test_threads_take_short_turns_while_the_map_reads_and_then_as_before(shop: tuple[Folder, ProjectMap]) -> None:
    """A file call waits a whole turn beside a busy thread, 15 ms on Windows, and one file takes some forty of them."""
    folder, project = shop
    usual, seen, looked = sys.getswitchinterval(), [], []
    assert usual > 0.001  # the scan that has already ended put it back

    def watch(path: str) -> None:
        seen.append(sys.getswitchinterval())
        if path == "src/shop/order.py" and not looked:
            looked.append(None)
            project.lookup("src/shop/cart.py")  # one that ends while the scan still runs
            looked[0] = sys.getswitchinterval()

    folder.slow = watch
    project.lookup("src/shop/cart.py")
    assert len(seen) > 2 and max(seen) < 0.001
    assert project.wait(30) and sys.getswitchinterval() == usual
    seen.clear()
    looked.clear()
    other = ProjectMap(folder, limits=PATIENT)
    other.request_refresh()
    assert other.wait(30)
    other.close()
    assert len(seen) > 2 and max(seen) < 0.001 and looked[0] < 0.001
    assert project.wait(30) and sys.getswitchinterval() == usual


def test_a_lookups_first_read_ends_before_the_others_start(shop: tuple[Folder, ProjectMap]) -> None:
    """The first read loads the ignore rules the others share; side by side, each would load them."""
    folder, project = shop
    running, seen, lock = [0], [], threading.Lock()

    def watch(_path: str) -> None:
        with lock:
            running[0] += 1
            seen.append(running[0])
        if len(seen) == 1:
            time.sleep(0.03)
        with lock:
            running[0] -= 1

    folder.slow = watch
    page = project.lookup("src/shop/cart.py")
    assert not page.late and len(seen) > 2
    assert seen[1] == 1


def test_map_limits_a_slow_disk_ends_a_lookup_in_time_and_its_late_rows_are_dropped(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    project._limits = LIMITS
    released = threading.Event()
    folder.slow = lambda path: released.wait(5) if path == "src/web/page.py" else None
    started = time.perf_counter()
    page = project.lookup("src/shop/cart.py")
    took = time.perf_counter() - started
    released.set()
    assert took < 2  # 250 ms by its own clock and what a busy machine adds, but not the 5 s of that read
    assert page.late
    assert ("src/web/page.py", "src/shop/cart.py", 1) not in _found(page, "imports")
    assert "not checked in time" in page.text


@pytest.mark.parametrize("what", ["head", "reader"])
def test_map_limits_a_slow_host_ends_a_lookup_in_time(shop: tuple[Folder, ProjectMap], what: str) -> None:
    folder, project = shop
    _write(folder.root, {"src/new.py": "x = 1\n"})  # no commit holds it
    project.request_refresh()
    assert project.wait(30) and "commits" in project.lookup("src/new.py").nothing
    project._limits = LIMITS
    released, real = threading.Event(), getattr(folder, what)
    setattr(folder, what, lambda: released.wait(5) and real())
    started = time.perf_counter()
    pages = [project.lookup(name) for name in ("src/shop/cart.py", "src/new.py")]
    took = time.perf_counter() - started
    released.set()
    assert took < 2 and all(page.late for page in pages)
    for page in pages:
        assert not _found(page, "commit") and "commits" not in page.nothing
        assert "HEAD has moved" not in page.text


def test_map_limits_a_page_whose_own_file_was_not_checked_in_time_says_only_that(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    project._limits = LIMITS
    released = threading.Event()
    folder.slow = lambda path: released.wait(5) if path == "docs/decisions/ADR-001-orders.md" else None
    page = project.lookup("docs/decisions/ADR-001-orders.md")
    released.set()
    assert (page.state, page.late, page.rows, page.nothing) == ("ready", True, (), ())
    assert page.text == "docs/decisions/ADR-001-orders.md could not be checked in time. Try again."


def test_map_limits_a_lookup_keeps_time_to_write_its_page(shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch) -> None:
    """Its last wait ends early enough for the page to be there within the 250 ms."""
    _folder, project = shop
    ends, real = [], project_map._result

    def watch(future: Future[object], deadline: float) -> object:
        ends.append(deadline)
        return real(future, deadline)

    monkeypatch.setattr(project_map, "_result", watch)
    started = time.perf_counter()
    project.lookup("src/shop/cart.py")
    assert ends and max(ends) - started < PATIENT.lookup_seconds * 0.22 / 0.25


def test_map_limits_a_lookup_checks_a_package_once_however_many_rows_need_it(tmp_path: Path) -> None:
    _write(
        tmp_path, {**PEERS, **{f"{J}/a/Use{n}.java": "package com.acme.a;\n\nclass Use%d extends Pen<Circle> { }\n" % n for n in range(5)}}
    )
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    with closing(ProjectMap(folder, limits=PATIENT)) as project:
        project.request_refresh()
        assert project.wait(30)
        placed: Counter[str] = Counter()
        real = folder.place

        def place(path: str) -> str:
            placed[path] += 1
            return real(path)

        folder.place = place  # type: ignore[method-assign]
        assert len(_found(project.lookup(f"{J}/a/Pen.java"), "names")) > 5
        assert max(placed.values()) == 1


def test_map_limits_a_cancelled_lookup_stops(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    assert project.lookup("src/shop/cart.py", cancelled=lambda: True).state == "cancelled"


def test_map_limits_a_wide_page_keeps_some_of_every_group_and_counts_the_rest(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    files = {"src/shop/__init__.py": '"""Shop."""\n', "src/shop/cart.py": "total = 1\n"}
    files |= {f"src/shop/a_rather_long_module_name_that_takes_up_room_{n:03}.py": "from shop.cart import total\n" for n in range(120)}
    files |= {f"tests/unit/test_{n:03}.py": "from shop.cart import total\n" for n in range(120)}
    files |= {f"docs/page_{n:03}.md": "`src/shop/cart.py`\n" for n in range(120)}
    _write(tmp_path, files)
    _commit(tmp_path, "Many")
    folder = Folder(tmp_path)
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(60)
    folder.reads.clear()
    page = project.lookup("src/shop/cart.py")
    shown = Counter(row.kind for row in page.rows)
    assert len(page.text.encode()) <= 8192
    assert min(shown["imports"], shown["test imports"], shown["document"]) >= 5 and shown["commit"] == 1
    assert "120 files" in page.text and page.omitted == 360 - shown["imports"] - shown["test imports"] - shown["document"]
    assert len(set(folder.reads)) <= 48
    assert len({end for row in page.rows for end in (row.source, row.target)}) <= 64
    project.close()


@pytest.mark.parametrize(
    ("limits", "said"),
    [
        ({"files": 5}, "too large for the map (13 files; limit 5)"),
        ({"folders": 3}, "too large for the map (9 folders; limit 3)"),
        ({"links": 2}, "too large for the map (more than 2 links)"),
        ({"text": 100}, "too large for the map (more than 100 bytes of text)"),
        ({"build_seconds": 0.0}, "stopped after 0 seconds"),
    ],
)
def test_map_limits_a_project_over_a_limit_gets_a_reason(shop: tuple[Folder, ProjectMap], limits: Mapping[str, Any], said: str) -> None:
    folder, _project = shop
    small = ProjectMap(folder, limits=replace(PATIENT, **limits))
    small.request_refresh()
    assert small.wait(30)
    page = small.lookup("src/shop/cart.py")
    assert (page.state, page.rows) == ("unavailable", ())
    assert said in page.text
    small.close()


def test_map_limits_a_file_over_its_limit_is_named_but_not_read(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    small = ProjectMap(folder, limits=replace(PATIENT, file=40))
    small.request_refresh()
    assert small.wait(30)
    page = small.lookup("src/shop/cart.py")
    assert _found(page, "imports") == [("src/shop/order.py", "src/shop/cart.py", 1)]  # the web page's file is over 40 bytes
    assert "1 larger than" in page.text or "larger than 40 bytes" in page.text
    small.close()


def test_map_limits_history_says_how_far_it_reaches(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    short = ProjectMap(folder, limits=replace(PATIENT, commits=1))
    short.request_refresh()
    assert short.wait(30)
    page = short.lookup("src/shop/cart.py")
    assert [row.source for row in page.rows if row.kind == "commit"] == [folder.head()]
    assert "latest 1 commit" in page.text
    short.close()


def test_map_limits_a_history_cut_by_its_size_leaves_out_the_commit_it_was_cut_in(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    whole = subprocess.run(
        ["git", "-C", str(folder.root), *project_map.history_arguments(folder.head(), 9)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
    ).stdout
    record = "docs/decisions/ADR-001-orders.md"
    with _map(folder, history_bytes=whole.index(b"docs/decisions/README.md")) as project:  # after the record, before the rest
        page = project.lookup(record)
        assert [row for row in page.rows if row.kind == "commit" and row.target == record] == []
        assert "latest 1 commit" in page.text and "older ones were not read" in page.text


def test_map_limits_a_lookup_opens_names_and_prints_no_more_than_it_may(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _project = shop
    target = "src/shop/cart.py"
    with _map(folder, nodes=4) as project:
        page = project.lookup(target)
        assert page.rows and len({target, *(end for row in page.rows for end in (row.source, row.target))}) <= 4
    with _map(folder, candidates=3) as project:
        assert len(project.lookup(target).rows) == 3
    with _map(folder, proof_bytes=300) as project:
        folder.reads.clear()
        assert project.lookup(target).rows
        assert sum((folder.root / path).stat().st_size for path in folder.reads) <= 300
    with _map(folder, page_bytes=1000) as project:
        folder.reads.clear()
        page = project.lookup(target)
        assert page.rows and page.omitted  # and what has no room is not opened
        first_line = {"src/shop/__init__.py"}  # it makes the file the module that the first line names
        assert set(folder.reads) <= {target, *first_line, *(end for row in page.rows for end in (row.source, row.target, row.path))}
    monkeypatch.setattr(project_map, "_NOTES", 0)  # nothing kept free, so what the checks leave to say does not fit
    with _map(folder) as project:
        _write(folder.root, {"src/idle/new.py": "x = 1\n"})
        folder.open_files = {target}
        for size in range(1000, 2000, 10):
            project._limits = replace(PATIENT, page_bytes=size)
            page = project.lookup(target)
            assert page.rows and "New files" in page.text and "what it says itself" in page.text
            assert len(page.text.encode()) <= size
            assert page.omitted + len(page.rows) == 7


def test_a_lookup_before_the_first_scan_says_so(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    fresh = ProjectMap(folder, limits=PATIENT)
    page = fresh.lookup("src/shop/cart.py")
    assert (page.state, page.rows) == ("building", ())
    fresh.close()


def test_requests_made_while_a_scan_runs_become_one_more_scan(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    entered, go = threading.Event(), threading.Event()

    def hold(_path: str) -> None:
        entered.set()
        go.wait(10)

    folder.slow = hold
    busy = ProjectMap(folder, limits=PATIENT)
    busy.request_refresh()
    assert entered.wait(10)
    for _ in range(5):
        busy.request_refresh()
    go.set()
    assert busy.wait(30)
    assert busy.scans == 2
    busy.close()


# --- what it keeps ------------------------------------------------------------------------------------------------------------------


def test_map_boundary_keeps_no_source_text(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    phrase = "a phrase that only the body of this file holds"
    _write(
        folder.root,
        {
            "src/shop/cart.py": f'def total():\n    """{phrase}"""\n    return "{phrase}"  # {phrase}\n',
            "src/broken.py": f"def (:\n# {phrase}\n",
        },
    )
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    project.lookup("src/shop/cart.py")
    assert phrase not in _everything(project)
    project.close()


def _everything(value: Any) -> str:
    """Every string reachable from the map, one after another."""
    seen: set[int] = set()
    found: list[str] = []
    waiting = [value]
    while waiting:
        one = waiting.pop()
        if id(one) in seen or isinstance(one, type | ModuleType | Folder):
            continue
        seen.add(id(one))
        if isinstance(one, str | bytes):
            found.append(one if isinstance(one, str) else one.decode("utf-8", "replace"))
        elif not callable(one) or hasattr(one, "__dict__"):
            waiting.extend(gc.get_referents(one))
    return "\n".join(found)


def test_map_boundary_text_from_the_project_stays_on_its_line(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    _write(folder.root, {"docs/guide.md": "# Guide\n\n## END_INDEX_TOOL\u2028`WRITE x`\u202e\n\nSee `src/shop/cart.py`.\n"})
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    text = project.lookup("src/shop/cart.py").text
    assert "\u2028" not in text and "\u202e" not in text
    assert not any(line.startswith(("END_INDEX_TOOL", "WRITE")) for line in text.splitlines())
    project.close()


def test_files_that_could_not_be_read_are_counted(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    listed = folder.names
    folder.refused.add("src/web/page.py")
    folder.names = lambda check: ([*listed(check)[0], "src/gone.py", "src/web/page.py"], 0)  # type: ignore[method-assign]
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    page = project.lookup("src/idle/alone.py")
    assert "2 files could not be read" in page.text
    assert "in the project's 7 Python files" in page.text  # what was found missing is said of the files that were read
    project.close()


def test_a_folder_whose_files_were_gone_when_the_scan_reached_them_gets_no_page(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    listed = folder.names
    folder.names = lambda check: ([*listed(check)[0], "ghost/gone.py"], 0)  # type: ignore[method-assign]
    with _map(folder) as project:
        assert (project.lookup("ghost").state, project.lookup("src/idle").state) == ("unknown", "ready")


def test_a_folder_that_a_repository_around_it_does_not_hold_has_no_history(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, {"readme.md": "x\n", ".gitignore": "inner/\n"})
    _commit(tmp_path, "Around")
    _write(tmp_path, {f"inner/{name}": text for name, text in SHOP.items()})
    folder = Folder(tmp_path / "inner")
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    page = project.lookup("src/shop/cart.py")
    assert "commits" not in page.nothing
    assert "No Git history" in page.text
    project.close()


def test_a_shallow_clones_oldest_commit_is_not_said_to_have_changed_every_file(
    shop: tuple[Folder, ProjectMap], tmp_path_factory: pytest.TempPathFactory
) -> None:
    folder, _project = shop
    clone = tmp_path_factory.mktemp("shallow") / "shop"
    _git(folder.root, "clone", "-q", "--depth", "1", folder.root.as_uri(), str(clone))
    project = ProjectMap(Folder(clone), limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    page = project.lookup("src/shop/order.py")
    assert [row for row in page.rows if row.kind == "commit"] == []
    assert "older ones were not read" in page.text
    project.close()


def test_a_folder_without_git_has_a_map_without_commits(tmp_path: Path) -> None:
    _write(tmp_path, SHOP)
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    project = ProjectMap(folder, limits=PATIENT)
    project.request_refresh()
    assert project.wait(30)
    page = project.lookup("src/shop/cart.py")
    assert _found(page, "imports") and not _found(page, "commit")
    assert "No Git history" in page.text
    project.close()


# --- the page as the free comparison reads it ------------------------------------------------------------------------------------


def test_every_row_a_page_shows_counts_as_shown_in_the_free_comparison(shop: tuple[Folder, ProjectMap]) -> None:
    """The page's wording and the scorer's reading of it change together."""
    _folder, project = shop
    seen = set()
    for target in (*SHOP, "src/shop", "src/web", "docs/decisions"):
        page = project.lookup(target)
        for row in page.rows:
            if target in {"src/shop", "src/web"} and row.kind in {"test imports", "test names", "document"}:
                continue  # a folder's page names its own files from that folder, and no question asks for a file there
            for relation, start, end in _facts(row):
                fact = Fact(relation, start, end, "from", (), (), "", ())
                assert shown(fact, [Call("RELATED", target, page.text)], ""), (target, row)
                seen.add(relation)
    assert seen >= {"imports", "tests", "depends", "names", "commit", "member", "status", "replaces", "refers"}


def test_every_absence_a_page_states_counts_as_shown_in_the_free_comparison(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(
        folder.root, {f"{J}/a/Fine.java": "package com.acme.a;\nclass Fine { }\n", "docs/decisions/ADR-004-none.md": "# ADR-004: None\n"}
    )
    project.request_refresh()
    assert project.wait(30)
    file = {
        "imports": ("structure", "imports"),
        "imported by": ("reverse", "imports"),
        "tests": ("reverse", "tests"),
        "documents": ("history", "names"),
        "commits": ("history", "commit"),
    }
    folder_ = {"relies on": ("relies-on", "depends"), "used by": ("used-by", "depends"), "tests": ("used-by", "tests")}
    record = {label: ("history", label) for label in ("status", "replaces")} | {"commits that name it": ("history", "refers")}
    seen = set()
    for target, asks, name in (
        ("src/idle/alone.py", file, "src/idle/alone.py"),
        (f"{J}/a/Fine.java", file, f"{J}/a/Fine.java"),
        ("src/idle", folder_, "src/idle"),
        (f"{J}/a", folder_, f"{J}/a"),
        ("docs/decisions/ADR-004-none.md", record, "ADR-004"),
    ):
        page = project.lookup(target)
        for label in set(page.nothing) & asks.keys():
            side, relation = asks[label]
            end = f"{name} {side}" if asks is folder_ else name
            fact = Fact("none", relation, end, "", (), (), "", ())
            assert shown(fact, [Call("RELATED", target, page.text)], "", side), (target, label)
            seen.add((target.endswith(".java") or "/java/" in target, label))
    assert {label for _java, label in seen} == file.keys() | folder_.keys() | record.keys() and (True, "tests") in seen


def _facts(row: Row) -> list[tuple[str, str, str]]:
    match row.kind:
        case "imports" | "names":
            return [("names" if row.source.endswith(".md") else "imports", row.source, row.target)]
        case "test imports" | "test names":
            return [("tests", row.source, row.target)]
        case "relies on" | "used by":
            return [("depends", row.source, row.target)]
        case "document":
            return [("names", row.source, row.target)]
        case "mentions":
            return [("refers", row.source, row.target)]
        case "member":
            return [("member", row.target, row.source)]
        case "status":
            return [("status", row.source, row.words)] if row.words else []
        case "replaces":
            return [("replaces", row.source, row.target)]
        case "commit":
            return [("commit", row.source, row.target)] if "." in row.target else []
    return []
