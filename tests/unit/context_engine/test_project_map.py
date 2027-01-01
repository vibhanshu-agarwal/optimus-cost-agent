"""Plan 12.23 CP1: the project map's links, history, decisions, refresh and pages."""

from __future__ import annotations

import asyncio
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
from concurrent.futures import Future, ThreadPoolExecutor, wait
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
| [003](ADR-003-zones.md) | Zones. Replaces [ADR-002](ADR-002-order-times.md)'s zone rule; amends ADR-001 | Accepted-with-open-items: item 1 | 2026-01-03 |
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
        ("ADR-003", "ADR-002", "Replaces ADR-002's zone rule", 7),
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
        ("Correction (2026-10-13, proposed): its intake rule replaces ADR-001's.", False),  # what replaces it is no decision
        ("Relation to earlier records: supersedes only ADR-001's sentence.", True),
        ("Moves the work after the release, superseding ADR-001's order.", True),  # when it does something else is no condition
        ("Replaces the related ADR-001 claims.", True),
        ("After the merge, ADR-003 replaces ADR-001.", False),
        ("The draft claims that it replaces ADR-001.", False),
        ("ADR-003 replaces ADR-001, but not yet.", False),
        # denied, asked, possible or only reported, wherever in the clause that stands
        ("ADR-003 replaces ADR-001 in no case.", False),
        ("ADR-003 replaces ADR-001? No.", False),
        ("ADR-003 replaces ADR-001 but not yet.", False),
        ("ADR-003 possibly replaces ADR-001.", False),
        ("If approved, ADR-003 amends ADR-002 and replaces ADR-001.", False),
        ("The example says ADR-003 replaces ADR-001.", False),
        ("The example: ADR-003 replaces ADR-001.", False),
        ("Reviewers wrote ADR-003 replaces ADR-001.", False),
        ("According to the draft, ADR-001 is replaced by ADR-003.", False),
        ("ADR-003 will replace ADR-001.", False),
        ("ADR-003 is meant as the replacement of ADR-001.", False),
        ("ADR-003 does not supersede ADR-001.", False),
        ("ADR-003 replaced ADR-001.", False),  # no form that the map reads as a statement
        ("Text about ADR-001 is superseded by ADR-003.", False),
        ("ADR-003 replaces ADR-003 and ADR-001.", True),  # no decision replaces itself
        ("ADR-003 supersedes ADR-001 as the superseding rule.", True),  # said once, plainly
        # reported behind it: `Replaces the related ADR-001 claims.` above names what is replaced
        ("ADR-003 replaces ADR-001, as the draft claims.", False),
        ("ADR-003 replaces ADR-001 as stated in the draft.", False),
        ("ADR-003 replaces ADR-001, as its author puts it.", False),
        ("ADR-003 replaces ADR-001 as the default, the register states it.", True),  # the comma ends what "as" speaks of
    ],
)
def test_a_replacement_in_doubt_is_not_one_and_is_told_apart(line: str, found: bool) -> None:
    facts = read_facts("docs/ADR-003-x.md", f"# ADR-003: X\n\n{line}\n".encode())
    assert facts is not None
    assert [(one.newer, one.older) for one in facts.replaced if one.sure] == ([("ADR-003", "ADR-001")] if found else [])
    unsure = {name for one in facts.replaced if not one.sure for name in (one.newer, one.older)}
    assert (unsure >= {"ADR-003", "ADR-001"}) if not found else not unsure


def test_a_clause_that_speaks_of_no_replacement_or_of_no_other_decision_leaves_nothing_open() -> None:
    lines = ("ADR-003 follows ADR-001.", "ADR-003 replaces the old rule.", "The replacement of ADR-003 is easy.")
    facts = read_facts("docs/ADR-003-x.md", ("# ADR-003: X\n\n" + "\n\n".join(lines) + "\n").encode())
    assert facts is not None and facts.replaced == ()


@pytest.mark.parametrize(
    "quoted",
    [
        "```\n{}\n```",
        "~~~ text\n{}\n~~~",
        "> {}",
        "- > {}",
        "2. > {}",
        "> Quoted from the draft:\n{}",  # the paragraph goes on without its mark
        "<!-- {} -->",
        "<!--\n{}\n-->",
        "Text <!-- a note\n{} --> more",
    ],
)
def test_what_a_record_only_quotes_or_hides_says_nothing_of_it(quoted: str) -> None:
    said = ("Status: Rejected", "ADR-003 replaces ADR-001.", "ADR-003 is delivered in 5977155.")
    text = "\n\n".join(quoted.format(one) for one in said)
    facts = read_facts("docs/ADR-003-x.md", f"# ADR-003: X\n\n{text}\n\nStatus: Accepted\n".encode())
    assert facts is not None
    assert [(one.words, one.line) for one in facts.states] == [("Accepted", text.count("\n") + 5)]  # the lines keep their numbers
    assert (facts.replaced, facts.delivered) == ((), ())


@pytest.mark.parametrize("before", ["> Quoted.\n\n", "> Quoted.\n- ", "> Quoted.\n## ", "Text <!-- never closed\n\n"])
def test_what_stands_below_a_quote_or_an_open_comment_is_said_again(before: str) -> None:
    facts = read_facts("docs/state.md", f"{before}ADR-003 mentions #12.\n\nADR-003 is delivered in 5977155.\n".encode())
    assert facts is not None and len(facts.delivered) == 1
    facts = read_facts("docs/ADR-003-x.md", f"# ADR-003: X\n\n{before.replace('## ', '- ')}ADR-003 replaces ADR-001.\n".encode())
    assert facts is not None and {(one.newer, one.older) for one in facts.replaced} == {("ADR-003", "ADR-001")}


def test_a_row_of_an_example_table_lists_no_record() -> None:
    row = "| [ADR-001](ADR-001-x.md) | One | Accepted |"
    table = f"| ADR | Title | Status |\n|---|---|---|\n{row}"
    for text, listed in ((table, 1), (f"```\n{table}\n```", 0), (f"<!--\n{table}\n-->", 0)):
        facts = read_facts("docs/README.md", f"# Records\n\n{text}\n".encode())
        assert facts is not None and len(facts.states) == listed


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
    for target in ("src/shop/cart.py", "src/web/page.py", "src/shop", "src/web", "docs/decisions/ADR-003-zones.md"):
        page = project.lookup(target)
        lines = page.text.splitlines()
        assert page.rows and page.names[0] == target
        for row in page.rows:
            if row.kind in {"imports", "test imports", "document", "names", "test names", "relies on", "used by"}:
                assert any(row.source in line and row.target in line for line in lines), row


def test_a_page_calls_a_decisions_record_by_its_path_and_its_number(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    record = "docs/decisions/ADR-001-orders.md"
    assert project.lookup(record).names == (record, "ADR-001")
    assert project.lookup("src/shop/").names == ("src/shop",) and project.lookup("src/gone").names == ()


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
    [test] = [row for row in page.rows if row.kind == "test imports"]
    assert (test.source, test.target, test.words) == ("tests/unit/test_cart.py", "src/shop", "src/shop/cart.py")
    assert [(row.source, row.target, row.words) for row in page.rows if row.kind == "document"] == [
        ("docs/decisions/ADR-001-orders.md", "src/shop", "src/shop/order.py"),
        ("docs/guide.md", "src/shop", "src/shop/cart.py"),
    ]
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
    assert "ADR-003 replaces ADR-002" in page.text and "unclear" not in {row.kind for row in page.rows}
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
    assert [row.also for row in page.rows if row.kind == "status"] == [("docs/decisions/ADR-001-orders.md", "src/shop/order.py")]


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
        # The sentence stays, with the number as it stands there. Neither of the two is said to be meant, nor to be named by none.
        assert "ADR-009" in [row.target for row in project.lookup("docs/decisions/ADR-003-zones.md").rows if row.kind == "replaces"]
        for record in named:
            page = project.lookup(record)
            assert not _found(page, "replaces") and "replaces" not in page.nothing and page.names == (record,)
            assert _found(page, "unclear") == [("ADR-009", "docs/more.md", 3)]


def test_a_decision_number_that_another_document_is_headed_by_is_no_name_of_the_record(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    record, second = "docs/decisions/ADR-003-zones.md", "docs/decisions/ADR-002-order-times.md"
    assert project.lookup(record).names == (record, "ADR-003")
    _write(folder.root, {"docs/old/zones.md": "# ADR-003: Zones, a first draft\n"})
    with _map(folder) as project:
        page = project.lookup(record)
        assert page.names == (record,) and _found(page, "status")  # what the index says of this file still stands
        assert not _found(page, "replaces") and _found(page, "unclear") and "replaces" not in page.nothing
        assert ("ADR-003", "ADR-002", 6) in _found(project.lookup(second), "replaces")


def test_a_record_has_the_number_that_a_table_lists_it_under(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    rows = "| [ADR-010](old/one.md) | One | Accepted |\n| [One](old/one.md) | One. Replaces ADR-010 | Accepted |\n"
    _write(folder.root, {"docs/old/one.md": "# One\n", "docs/more.md": "| ADR | Title | Status |\n|---|---|---|\n" + rows})
    with _map(folder) as project:
        page = project.lookup("docs/old/one.md")
        assert page.names == ("docs/old/one.md", "ADR-010")
        assert not _found(page, "replaces") and not _found(page, "unclear")  # nothing replaces itself, whatever a table calls it


def test_a_replacement_is_told_where_the_other_decision_has_no_record_here(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    record = "docs/decisions/ADR-001-orders.md"
    text = SHOP[record].replace("## Decision", "ADR-099 replaces ADR-001.\n\n## Decision")
    _write(folder.root, {record: text})
    with _map(folder) as project:
        page = project.lookup(record)
        assert _found(page, "replaces") == [("ADR-099", "ADR-001", 5)] and "replaces" not in page.nothing
        assert f'ADR-099 replaces ADR-001, wholly or in part: "ADR-099 replaces ADR-001" ({record}:' in page.text
    table = "| ADR | Title | Status |\n|---|---|---|\n| [Lost](decisions/lost.md) | Lost. Replaces ADR-001 | Accepted |\n"
    _write(folder.root, {record: SHOP[record], "docs/more.md": table})
    with _map(folder) as project:
        page = project.lookup(record)  # what replaces it is a link that leads nowhere, so no name can be given
        assert not _found(page, "replaces") and _found(page, "unclear") == [("ADR-001", "docs/more.md", 3)]
        assert "lost.md" not in page.text and "replaces" not in page.nothing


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
        assert "not verified" not in page.text


def test_a_page_goes_by_no_name_that_it_does_not_print(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    record, here = "docs/plain.md", folder.head()
    _write(folder.root, {record: "# ADR-007: Plain\n", "docs/state.md": f"ADR-007 was delivered in {here[:10]}.\n"})
    _commit(folder.root, "The state of things")
    with _map(folder) as project:
        assert project.lookup(record).names == (record, "ADR-007")
        _write(folder.root, {"docs/state.md": "Nothing was.\n", "src/fresh.py": "x = 1\n"})
        _commit(folder.root, "Not so")
        page = project.lookup(record)
        assert "ADR-007" not in page.text and page.names == (record,)


def test_what_the_scan_found_stands_above_the_line_that_says_so_and_what_was_checked_now_below(tmp_path: Path) -> None:
    with _plain(tmp_path, {"pkg/__init__.py": "x = 1\n", "pkg/mod.py": "y = 1\n", "app.py": "import pkg.mod\n"}) as project:
        _write(tmp_path, {"fresh.py": "x = 1\n"})
        lines = project.lookup("pkg/__init__.py").text.splitlines()
        starts = (
            "Files under pkg are imported, which runs its __init__.py too",
            "Everything above comes from the scan at ",
            "New files or",
        )
        note, foot, now = ([line.startswith(start) for line in lines].index(True) for start in starts)
        assert note < foot < now and ", and each file behind a row was checked just now. " in lines[foot]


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
        assert "Files under pkg are imported, which runs its __init__.py too. That is not listed." in page.text
        folder = project.lookup("pkg")
        assert "used by" not in folder.nothing and "Files under pkg are imported" in folder.text
        assert "tests" not in project.lookup("pkg").nothing and "tests" in project.lookup("pkg/sub/__init__.py").nothing
        assert set(project.lookup("far").nothing) & {"tests", "used by"} == {"used by"}
        page = project.lookup("idle/__init__.py")
        assert "tests" in page.nothing and "imported by" not in page.nothing  # `import idle.mod` runs it, from inside the package too
        assert "Files under idle are imported, which runs its __init__.py too. That is not listed." in page.text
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
        assert "1 of its files was not parsed, so rows may be missing." in project.lookup(f"{J}/a").text
        page = project.lookup(large)  # a Python file goes by its path, but this one was not read and may import what it likes
        assert not {"imported by", "tests"} & set(page.nothing)
        folder = project.lookup("big")
        assert "relies on" not in folder.nothing and "1 of its files was not parsed" in folder.text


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
        assert project.lookup("src.py").text.startswith("src.py: a saved Python file in the project folder\nIt is the module src.\n")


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
        assert "Not known: 1 file with the name could not be parsed." in two.text and not {"imported by", "tests"} & set(two.nothing)
        assert "broken.py" not in two.text  # a note names no other file: nothing checks it
        assert {"imported by", "tests"} <= set(project.lookup("pkg/one.py").nothing)  # a name that file does not hold
        assert "broken.py was not parsed, so what it imports is not known." in project.lookup("broken.py").text
        module = project.lookup("svc")
        assert module.text.startswith("svc: a folder (2 files when scanned)\nIt is the Maven or Gradle module of svc/pom.xml.\n")
        assert _found(module, "relies on") == [("svc", "lib", 2)]
        assert "It is in the Maven or Gradle module of svc/pom.xml." in project.lookup("svc/src/main/java/k/A.java").text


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


WHAT = ("module", "package", "Python package", "build")


def _what(page: Page) -> list[tuple[str, str]]:
    return [(row.kind, row.target) for row in page.rows if row.kind in WHAT]


def test_freshness_what_a_file_or_folder_is_stands_in_rows_like_any_other(modules: tuple[Folder, ProjectMap]) -> None:
    folder, project = modules
    java, package = f"svc/{MAIN}/k/A.java", f"svc/{MAIN}/k"
    said = {target: project.lookup(target).text.splitlines()[1:3] for target in (java, package, "kit/tool.py", "kit", "svc")}
    assert said[java] == ["It declares package k (line 1).", "It is in the Maven or Gradle module of svc/pom.xml."]
    assert said[package][0] == "It holds A.java, which declares package k (line 1)."
    assert said["kit/tool.py"][0] == "It is the module kit.tool."
    assert said["kit"][0] == "It is a Python package, by kit/__init__.py."
    assert said["svc"][0] == "It is the Maven or Gradle module of svc/pom.xml."
    before = project.lookup(java)
    folder.open_files = {java}
    page = project.lookup(java)
    assert _what(page) == [("build", "svc/pom.xml")] and page.withheld == len(before.rows) - len(page.rows)
    folder.open_files = set()
    _write(folder.root, {java: ONE_TYPE.format("other", "", "A"), "svc/src/pom.xml": "<project/>"})  # and a nearer module
    page = project.lookup(java)
    assert _what(page) == [] and page.withheld >= 2 and "left out: something behind them changed" in page.text
    assert _what(project.lookup(package)) == []
    (folder.root / "kit/__init__.py").unlink()
    assert [_what(project.lookup(target)) for target in ("kit/tool.py", "kit")] == [[], []]


def test_map_limits_what_a_file_is_shares_the_limits_of_every_row(modules: tuple[Folder, ProjectMap]) -> None:
    folder, project = modules
    java = f"svc/{MAIN}/k/A.java"
    project._limits = replace(PATIENT, candidates=1)
    page = project.lookup(java)
    assert [row.kind for row in page.rows] == ["package"] and page.omitted >= 2
    project._limits = LIMITS
    released = threading.Event()
    folder.slow = lambda path: released.wait(5) if path != java else None
    folder.admits = lambda path: (path == java or released.wait(5)) and Folder.admits(folder, path)  # type: ignore[method-assign]
    page = project.lookup(java)
    released.set()
    assert page.late and _what(page) == [("package", "k")] and "not checked in time" in page.text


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
        page = project.lookup("docs")
        assert commits(page) == [secret, came] and page.withheld == 0  # what may not be named was never a row
        assert gone in commits(project.lookup("svc"))
    assert commits(docs) == [old, came]  # what the file rules refuse, by name, by place or for what it holds, has no history here
    assert not any(subject in docs.text for subject in ("Rotate the key", "Add a blob", "Point elsewhere"))
    assert commits(svc)[:-1] == [part, gone, came]  # today's build files say what is a module, and that one has none now
    assert len(commits(package)) == 1  # a package is its own files, not what lay below it or beside it
    said = "Some of these commits changed only files that are not here now"
    assert f"{said}." in docs.text and f"{said}; today's build files say which module they fall in." in svc.text
    assert said not in package.text
    witnesses = {row.source: row.also for row in svc.rows if row.kind == "commit"}
    assert witnesses[gone] == (f"svc/{MAIN}/gone/C.java",) and all(len(also) == 1 for also in witnesses.values())


def test_a_condition_on_a_replacement_is_pointed_at_and_not_called_missing(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    where = "docs/decisions/ADR-005-taxes.md"
    _write(folder.root, {where: "# ADR-005: Taxes\n\n**Status:** Proposed.\n\nADR-005 replaces ADR-002 only if the operator approves.\n"})
    with _map(folder) as project:
        page = project.lookup(where)
    assert _found(page, "replaces") == [] and "ADR-005 replaces" not in page.text
    assert "replaces" not in page.nothing and "No statement that ADR-005" not in page.text
    assert f"Not listed: {where}:5 speaks of a replacement and does not plainly state one that involves ADR-005." in page.text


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


def test_a_package_is_declared_on_its_own_line_and_not_on_that_of_an_annotation(tmp_path: Path) -> None:
    with _plain(tmp_path, {"p/package-info.java": '/** All of p. */\n@Stable\n@Open("x")\npackage p;\n'}) as project:
        assert "It declares package p (line 4)." in project.lookup("p/package-info.java").text


@pytest.mark.parametrize("own", ["", None])
def test_freshness_a_submodules_row_rests_on_what_its_package_binds(tmp_path: Path, own: str | None) -> None:
    files = {"shop/cart.py": "x = 1\n", "web.py": "from shop import cart\n"} | ({} if own is None else {"shop/__init__.py": own})
    with _plain(tmp_path, files) as project:
        page = project.lookup("shop/cart.py")
        assert _found(page, "imports") == [("web.py", "shop/cart.py", 1)]
        assert page.rows[0].also == (() if own is None else ("shop/__init__.py",))  # a row names no file that is not there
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


def test_freshness_a_file_that_grew_or_cannot_be_read_has_changed_and_is_not_refused(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    target = "src/shop/cart.py"
    for data in (b"x = 1\n" * 20, b"\0"):
        (folder.root / target).write_bytes(data)
        project._limits = replace(PATIENT, file=100)
        page = project.lookup(target)
        assert (page.state, "imports" in page.nothing) == ("ready", False) and f"{target} changed since the scan" in page.text
        assert _found(page, "imports")  # what others write of it still stands


def test_freshness_what_is_known_to_be_wrong_is_not_called_late(shop: tuple[Folder, ProjectMap]) -> None:
    """One of a row's files is refused and the other was not read in time: the row is out because of the first."""
    folder, project = shop
    target = "src/shop/order.py"
    assert [row.kind for row in project.lookup(target).rows if row.source == "ADR-001"] == ["status"]
    folder.refused.add("docs/decisions/ADR-001-orders.md")
    project._limits = replace(LIMITS, lookup_seconds=3.0)  # Git's answer comes well within it, so only the file is late
    released = threading.Event()
    folder.slow = lambda path: released.wait(30) if path == "docs/decisions/README.md" else None
    page = project.lookup(target)
    released.set()
    assert page.late and page.withheld == 2 and "HEAD could not be read" not in page.text  # the record names the file, and has a status
    assert "0 rows" not in page.text


def test_freshness_a_check_that_ends_while_its_page_is_made_changes_nothing_on_it(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The late file is open with unsaved changes. What its check says after its time must neither break the page nor bring its row back."""
    folder, project = shop
    target, late = "src/shop/cart.py", "src/web/page.py"
    assert (late, target, 1) in _found(project.lookup(target), "imports")
    reading, released, held = threading.Event(), threading.Event(), list[Future[Any]]()
    submit, result = project._pool.submit, project_map._result

    def submitted(work: Callable[..., Any], *args: Any) -> Future[Any]:
        future = submit(work, *args)
        if work.__name__ == "compare" and late in args[0]:
            held.append(future)
        return future

    def ended(future: Future[Any], deadline: float) -> Any:
        """For that one check, time is up while it reads the file, however fast or slow this machine is."""
        if future not in held:
            return result(future, deadline)
        assert reading.wait(30)
        return None

    def slow(path: str) -> None:
        if path == late:
            reading.set()
            released.wait(30)

    class Open(set[str]):
        def __contains__(self, path: object) -> bool:
            released.set()
            assert not wait(held, 30).not_done  # it has written what it found
            return super().__contains__(path)

    monkeypatch.setattr(project._pool, "submit", submitted)
    monkeypatch.setattr(project_map, "_result", ended)
    folder.slow, folder.open_files = slow, Open({late})
    page = project.lookup(target)
    assert len(held) == 1 and released.is_set() and page.late and page.rows and "not checked in time" in page.text
    assert (late, target, 1) not in _found(page, "imports")


def test_freshness_a_folder_whose_own_files_are_gone_is_not_shown_by_what_lies_below_it(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    _write(folder.root, {"src/web/deep/far.py": "x = 1\n"})
    project.request_refresh()
    assert project.wait(30) and project.lookup("src/web").state == "ready"
    own = {name for name in project._map.files if name.startswith("src/web/") and "deep" not in name}  # type: ignore[union-attr]
    folder.refused |= own
    page = project.lookup("src/web")
    assert (page.state, page.rows, page.nothing) == ("changed", (), ())
    assert page.text == "What src/web holds has changed since the scan. Its page has to wait for the next one."
    folder.refused.add("src/web/deep/far.py")
    assert project.lookup("src/web").state == "unknown"


def test_freshness_a_folders_commit_is_shown_only_while_a_file_it_changed_may_be_named(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    root = folder.root
    _write(root, {"src/web/one.py": "x = 1\n", "src/idle/two.py": "x = 1\n"})
    both = _commit(root, "ADR-002 comes to the web")
    with _map(folder) as project:
        [row] = [row for row in project.lookup("src/web").rows if row.source == both]
        assert (row.kind, row.target, row.also) == ("commit", "src/web", ("src/web/one.py",))
        [tied] = [row for row in project.lookup("src/web").rows if row.source == "ADR-002"]
        assert tied.commit == both and tied.also == ("docs/decisions/ADR-002-order-times.md", "src/web/one.py")
        (root / "src/web/one.py").unlink()  # the commit still changed it, and its name is no secret
        assert both in [row.source for row in project.lookup("src/web").rows]
        folder.refused.add("src/web/one.py")
        assert not {both, "ADR-002"} & {row.source for row in project.lookup("src/web").rows}
        folder.refused.clear()
        folder.misplaced.add("src/web/one.py")
        _write(root, {"src/web/one.py": "x = 1\n"})  # there, and behind a link that the rules do not follow
        assert both not in [row.source for row in project.lookup("src/web").rows]


def test_a_place_this_checkout_leaves_out_is_not_said_to_be_gone(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    root = folder.root
    _write(root, {"docs/kept/old.md": "# Old\n", "docs/kept/deep/new.md": "# New\n", "docs/apart.md": "# Apart\n"})
    came = _commit(root, "Three documents")
    _git(root, "rm", "-q", "docs/kept/old.md")
    dropped = _commit(root, "Drop the old one")
    folder.refused.add("docs/shut/key.env")
    _write(root, {"docs/shut/key.env": "KEY=1\n", "docs/shut/note.md": "# Note\n"})
    noted = _commit(root, "A note beside a key")
    _git(root, "rm", "-q", "docs/shut/note.md")
    last = _commit(root, "Drop the note")

    def commits() -> list[str]:
        with _map(folder) as project:
            return [row.source for row in project.lookup("docs").rows if row.kind == "commit"]

    everything = commits()
    assert everything[:4] == [last, noted, dropped, came]  # a folder that is here and holds nothing for the map leaves nothing out
    _git(root, "sparse-checkout", "set", "--no-cone", "/*", "!/docs/kept/", "!/docs/apart.md")
    assert not (root / "docs/kept").exists() and not (root / "docs/apart.md").exists()
    assert commits() == [last, noted, *everything[4:]]  # the old document lay in a folder that this checkout does not hold
    _git(root, "sparse-checkout", "disable")
    real = ProjectMap._git

    def no_list(project: ProjectMap, seconds: float, most: int, *args: str) -> tuple[bytes, str]:
        return (b"", "failed") if args[0] == "ls-files" else real(project, seconds, most, *args)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(ProjectMap, "_git", no_list)
        assert dropped not in commits()  # nothing tells what is only left out


def test_freshness_a_modules_page_waits_when_a_build_file_moved_its_bounds(tmp_path: Path) -> None:
    files = {
        "svc/pom.xml": "<project/>",
        f"svc/{MAIN}/k/A.java": ONE_TYPE.format("k", "import m.B;\n", "A"),
        f"svc/{MAIN}/k/part/D.java": ONE_TYPE.format("k.part", "", "D"),
        "svc/in/pom.xml": "<project/>",
        f"svc/in/{MAIN}/i/I.java": ONE_TYPE.format("i", "", "I"),
        "lib/pom.xml": "<project/>",
        f"lib/{MAIN}/m/B.java": ONE_TYPE.format("m", "", "B"),
        "far/pom.xml": "<project/>",
        "far/F.java": ONE_TYPE.format("f", "", "F"),
        "apps/one/pom.xml": "<project/>",
        "apps/one/X.java": ONE_TYPE.format("x", "", "X"),
    }
    _write(tmp_path, files)
    folder = Folder(tmp_path)
    folder.head = lambda: ""  # type: ignore[method-assign]
    with _map(folder) as project:

        def told() -> tuple[str, list[tuple[str, str, int]]]:
            page = project.lookup("svc")
            return page.state, _found(page, "relies on")

        whole = ("ready", [("svc", "lib", 2)])
        assert told() == whole
        _write(tmp_path, {"far/deep/pom.xml": "<project/>"})  # no file of this page lies there
        assert told() == whole
        _write(tmp_path, {"lib/src/pom.xml": "<project/>"})  # now B is in another module
        assert told() == ("ready", [])
        assert _found(project.lookup(f"svc/{MAIN}/k"), "relies on") == [
            (f"svc/{MAIN}/k", f"lib/{MAIN}/m", 2)
        ]  # a package has no such bounds
        (tmp_path / "lib/src/pom.xml").unlink()
        assert told() == whole
        folder.refused.add("lib/pom.xml")
        assert told() == ("ready", [])
        folder.refused.clear()
        for change in ("came", "went", "refused"):
            if change == "came":
                _write(tmp_path, {f"svc/{MAIN}/k/part/build.gradle": "x\n"})
            elif change == "went":
                (tmp_path / "svc/in/pom.xml").unlink()
            else:
                folder.refused.add("svc/in/pom.xml")
            assert told() == ("changed", []), change
            (tmp_path / f"svc/{MAIN}/k/part/build.gradle").unlink(missing_ok=True)
            _write(tmp_path, {"svc/in/pom.xml": "<project/>"})
            folder.refused.clear()
            assert told() == whole, change
        (tmp_path / "apps/one/pom.xml").unlink()
        assert project.lookup("apps").state == "ready"  # a plain folder has no such bounds


def test_freshness_a_linked_folder_that_is_no_longer_shared_is_not_named(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    _write(folder.root, {"docs/note.md": "All of `src/idle/`.\n"})
    with _map(folder) as project:
        folder.refused.add("src/idle/__init__.py")
        assert _found(project.lookup("docs/note.md"), "document") == [("docs/note.md", "src/idle", 1)]
        folder.refused.add("src/idle/alone.py")
        page = project.lookup("docs/note.md")
        assert (_found(page, "document"), page.withheld) == ([], 1)


@pytest.mark.parametrize("unsaved", [False, True])
def test_freshness_a_file_that_another_row_found_refused_is_named_by_none(shop: tuple[Folder, ProjectMap], unsaved: bool) -> None:
    folder, _project = shop
    one, two = "src/idle/one.py", "src/idle/two.py"
    _write(folder.root, {one: "from idle.two import x\n", two: "from idle.one import y\n"})
    with _map(folder) as project:
        assert _found(project.lookup(one), "imports") == [(one, two, 1), (two, one, 1)]
        folder.refused.add(two)
        folder.open_files = {two} if unsaved else set()
        page = project.lookup(one)
        assert _found(page, "imports") == [] and two not in page.text and page.withheld >= 2


def test_freshness_no_commit_is_said_to_be_missing_once_the_head_moved(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    _write(folder.root, {"src/new.py": "x = 1\n"})
    with _map(folder) as project:
        assert "commits" in project.lookup("src/new.py").nothing
        _commit(folder.root, "Add it")
        page = project.lookup("src/new.py")
        assert "commits" not in page.nothing and "No commit that changed" not in page.text and "HEAD has moved" in page.text


# --- what is not there ----------------------------------------------------------------------------------------------------------------


def test_nothing_is_said_to_be_missing_where_a_file_of_its_language_was_not_read(tmp_path: Path) -> None:
    files = {
        "src/one.py": "x = 1\n",
        "src/two.py": "y = 1\n",
        f"{J}/a/Fine.java": "package com.acme.a;\nclass Fine { }\n",
        "docs/n.md": "# Notes\n",
    }
    everything = {"imports", "imported by", "tests", "documents", "decisions"}
    with _plain(tmp_path, files, file=200) as project:
        assert set(project.lookup("src/one.py").nothing) == everything
        _write(tmp_path, {"src/large.py": "import one\n" + "z = 1\n" * 100})
        project.request_refresh()
        assert project.wait(30)
        page = project.lookup("src/one.py")
        assert set(page.nothing) == {"documents", "decisions"} and "larger than 200 bytes not read" in page.text
        assert set(project.lookup(f"{J}/a/Fine.java").nothing) == everything  # no Java file is missing
        (tmp_path / "src/large.py").unlink()
        (tmp_path / "docs/blob.md").write_bytes(b"\0")  # listed, and refused for what it holds
        project.request_refresh()
        assert project.wait(30)
        assert set(project.lookup("src/one.py").nothing) == everything - {"documents", "decisions"}


def test_an_absence_that_leaves_some_of_it_out_is_printed_and_not_counted(tmp_path: Path) -> None:
    files = {
        "src/one/a.py": "x = 1\n",
        "src/one/test_a.py": "import sys\n",
        f"{J}/a/Fine.java": "package com.acme.a;\nclass Fine { Other o; }\n",
        f"{J}/a/Other.java": "package com.acme.a;\nclass Other { }\n",
    }
    with _plain(tmp_path, files) as project:
        page = project.lookup("src/one")
        assert "No import of a file outside it was found in src/one, tests aside." in page.text and "relies on" not in page.nothing
        page = project.lookup(f"{J}/a/Fine.java")  # to use a type of its own package is to use it, though nothing is imported
        assert f"No import of a project file was found in {J}/a/Fine.java." in page.text and "imports" not in page.nothing
        assert "imported by" in page.nothing
        page = project.lookup(f"{J}/a/Other.java")
        assert f"No import of {J}/a/Other.java was found outside tests" in page.text and "imported by" not in page.nothing
        assert "imports" in page.nothing


def test_a_use_that_needs_no_import_leaves_an_absence_uncounted(tmp_path: Path) -> None:
    extra = "extra/src/main/java/com/acme"
    files = {
        f"{J}/a/Fine.java": "package com.acme.a;\nclass Fine { Twin t; }\n",  # which of the two is not known
        f"{extra}/a/One.java": "package com.acme.a;\nclass One { }\nclass Twin { }\n",
        f"{extra}/a/Two.java": "package com.acme.a;\nclass Two { }\nclass Twin { }\n",
        f"{J}/b/Use.java": "package com.acme.b;\nclass Use { Far f; }\n",
        f"{extra}/b/Far.java": "package com.acme.b;\nclass Far { }\n",
    }
    with _plain(tmp_path, files) as project:
        for target, label, said in (
            (f"{J}/a/Fine.java", "imports", "No import of a project file was found in "),
            (f"{extra}/a/One.java", "imported by", f"No import of {extra}/a/One.java was found outside tests"),
            (f"{J}/a", "relies on", "No import of a file outside it was found in "),
            (f"{extra}/a", "used by", "No import of a file in "),
            (f"{J}/b", "relies on", "No import of a file outside it was found in "),
            (f"{extra}/b", "used by", "No import of a file in "),
        ):
            page = project.lookup(target)
            assert said in page.text and label not in page.nothing, target


def test_a_record_without_a_status_or_a_delivery_is_not_said_to_have_none(tmp_path: Path) -> None:
    files = {"src/a.py": "x = 1\n", "docs/ADR-007-a.md": "# ADR-007: A\n\nWe keep `src/a.py`.\n"}
    _git(tmp_path, "init", "-q", "-b", "main")
    _write(tmp_path, files)
    _commit(tmp_path, "All of it")
    with _map(Folder(tmp_path)) as project:
        page = project.lookup("src/a.py")
        assert [(row.kind, row.source, row.words) for row in page.rows if row.source == "ADR-007"] == [("decision", "ADR-007", "")]
        assert "ADR-007 names src/a.py at docs/ADR-007-a.md:3." in page.text and "status" not in page.text
        page = project.lookup("docs/ADR-007-a.md")
        assert "ADR-007: implementation not verified." in page.text.splitlines()  # and no word on a search that may not have ended
        assert set(page.nothing) >= {"status", "replaces"} and "delivery" not in page.nothing


def test_a_row_holds_the_words_that_its_page_prints(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    long = "Change " + "one thing and " * 30 + "then #99"
    _write(folder.root, {"src/idle/alone.py": "x = 2\n"})
    _commit(folder.root, long)
    with _map(folder) as project:
        page = project.lookup("src/idle/alone.py")
        [words] = [row.words for row in page.rows if row.kind == "commit" and row.words.startswith("Change")]
        assert words in page.text and words.endswith("…") and "#99" not in words


# --- how far the map has come ---------------------------------------------------------------------------------------------------------


def test_the_map_tells_how_far_it_has_come(shop: tuple[Folder, ProjectMap]) -> None:
    folder, _project = shop
    with closing(ProjectMap(folder, limits=PATIENT)) as project:
        assert project.progress() is None
        entered, go, seen = threading.Event(), threading.Event(), []
        real = project._start_history

        def slow(head: str) -> Callable[[], Any]:
            result = real(head)

            def wait() -> Any:
                entered.set()
                go.wait(10)
                return result()

            return wait

        project._start_history = slow  # type: ignore[method-assign]
        project.request_refresh()
        assert entered.wait(30)
        seen.append(project.progress())
        go.set()
        assert project.wait(30)
        seen.append(project.progress())
        first, last = seen
        assert first is not None and (first.commits, first.ended) == (0, "")
        assert last is not None and last.at == first.at and (last.commits, last.reach, last.ended) == (2, "all 2 commits", "whole")
        assert last.oldest == _git(folder.root, "log", "-1", "--format=%cs", "HEAD~1")


def test_the_map_gives_the_day_of_its_oldest_commit(shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch) -> None:
    folder, _project = shop
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2031-05-06T12:00:00Z")
    _write(folder.root, {"src/idle/new.py": "x = 1\n"})
    _commit(folder.root, "Years later")
    with _map(folder) as project:
        said = project.progress()
        assert said is not None and said.commits == 3 and said.oldest < "2031"


def _broken_log(monkeypatch: pytest.MonkeyPatch, ended: str, cut: bytes) -> None:
    real = ProjectMap._git

    def run(project: ProjectMap, seconds: float, most: int, *args: str) -> tuple[bytes, str]:
        data, said = real(project, seconds, most, *args)
        return (data[: data.index(cut)], ended) if args[0] == "log" else (data, said)

    monkeypatch.setattr(ProjectMap, "_git", run)


def test_a_history_read_that_failed_is_not_taken_for_a_short_one(shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch) -> None:
    """Git may fail after it has listed some commits. Those stand; what is missing below them is not known."""
    folder, _project = shop
    _write(folder.root, {"src/idle/new.py": "x = 1\n"})
    _commit(folder.root, "A new one")
    listings = {}
    for ended in ("failed", "stopped"):
        with monkeypatch.context() as patched:
            _broken_log(patched, ended, b"docs/decisions/README.md")
            with _map(folder) as project:
                said = project.progress()
                assert said is not None and (said.commits, said.ended) == (2, ended)
                listings[ended] = project.lookup("src/idle/alone.py")
                scans = project.scans
                project.request_refresh()
                assert project.wait(30) and project.scans == scans + 1
        with _map(folder) as project:
            assert project.progress().ended == "whole"  # type: ignore[union-attr]
    assert "Git failed there, so older ones are not known" in listings["failed"].text and "commits" not in listings["failed"].nothing
    assert "older ones were not read" in listings["stopped"].text and "commits" in listings["stopped"].nothing


def test_a_failed_history_is_read_again_and_one_that_met_a_limit_is_kept(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _project = shop
    for ended, reads in (("failed", 2), ("stopped", 1)):
        with monkeypatch.context() as patched:
            _broken_log(patched, ended, b"docs/decisions/README.md")
            with _map(folder) as project:
                started, real = [1], project._start_history
                project._start_history = lambda head, started=started, real=real: started.append(1) or real(head)  # type: ignore[method-assign]
                project.request_refresh()
                assert project.wait(30) and len(started) == reads, ended


def test_a_history_is_not_whole_when_git_cannot_say_whether_the_clone_is(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _project = shop
    real = ProjectMap._git

    def run(project: ProjectMap, seconds: float, most: int, *args: str) -> tuple[bytes, str]:
        return (b"", "failed") if "--is-shallow-repository" in args else real(project, seconds, most, *args)

    monkeypatch.setattr(ProjectMap, "_git", run)
    with _map(folder) as project:
        assert project.progress().ended == "failed"  # type: ignore[union-attr]


def test_git_tells_a_limit_from_a_failure(shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch) -> None:
    folder, project = shop
    assert project._git(30.0, 1000, "rev-parse", "HEAD") == (f"{folder.head()}\n".encode(), "whole")
    assert project._git(30.0, 5, "rev-parse", "HEAD") == (folder.head()[:5].encode(), "stopped")
    assert project._git(30.0, 1000, "rev-parse", "--verify", "--quiet", "nowhere")[1] == "failed"
    slow = [sys.executable, "-c", "import time; time.sleep(30)"]
    monkeypatch.setattr(project_map, "git_command", lambda _folder, *_args: slow)
    assert project._git(0.2, 1000, "log") == (b"", "stopped")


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
    assert "the module one1." in project.lookup("src/one1.py").text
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


_USUAL_TURN = sys.getswitchinterval()


def _as_before(*, collecting: bool = True) -> bool:
    """Whether threads take their usual turns again and Python collects cycles by itself again. After a lookup a thread sees to it."""
    end = time.perf_counter() + 30
    while time.perf_counter() < end:
        if sys.getswitchinterval() == _USUAL_TURN and gc.isenabled() is collecting:
            return True
        time.sleep(0.002)
    return False


def test_threads_take_short_turns_while_the_map_reads_and_then_as_before(shop: tuple[Folder, ProjectMap]) -> None:
    """A file call waits a whole turn beside a busy thread, 15 ms on Windows, and one file takes some forty of them."""
    folder, project = shop
    seen, looked = [], []
    assert _USUAL_TURN > 0.001 and _as_before()  # the scan that has already ended put it back

    def watch(path: str) -> None:
        seen.append(sys.getswitchinterval())
        if path == "src/shop/order.py" and not looked:
            looked.append(None)
            project.lookup("src/shop/cart.py")  # one that ends while the scan still runs
            looked[0] = sys.getswitchinterval()

    folder.slow = watch
    project.lookup("src/shop/cart.py")
    assert len(seen) > 2 and max(seen) < 0.001
    assert project.wait(30) and _as_before()
    seen.clear()
    looked.clear()
    other = ProjectMap(folder, limits=PATIENT)
    other.request_refresh()
    assert other.wait(30)
    other.close()
    assert len(seen) > 2 and max(seen) < 0.001 and looked[0] < 0.001
    assert project.wait(30) and _as_before()


@pytest.fixture
def collecting() -> Iterator[None]:
    """Whatever a test leaves behind, the next one has Python collect cycles by itself."""
    assert _as_before()
    yield
    gc.enable()


@pytest.mark.usefixtures("collecting")
def test_no_collection_starts_by_itself_from_a_lookups_first_step_to_its_last(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    """One stops every thread, for up to 150 ms with a large map in memory, and a lookup keeps 50 for its page."""
    folder, project = shop
    seen: dict[str, bool] = {}
    write = project_map._text
    monkeypatch.setattr(project_map, "_text", lambda *args: (seen.update(page=gc.isenabled()), write(*args))[1])
    folder.slow = lambda path: seen.update({path: gc.isenabled()})
    assert project.lookup("src/shop/cart.py").state == "ready"
    assert len(seen) > 2 and "page" in seen and not any(seen.values())
    assert _as_before()


@pytest.mark.usefixtures("collecting")
def test_a_scan_leaves_the_collection_on(shop: tuple[Folder, ProjectMap]) -> None:
    """It takes minutes on a large project, and what it drops has to go."""
    folder, project = shop
    seen: list[bool] = []
    folder.slow = lambda _path: seen.append(gc.isenabled())
    with _map(folder):
        assert len(seen) > 2 and all(seen)


@pytest.mark.usefixtures("collecting")
def test_the_collection_comes_back_with_the_last_of_the_lookups_that_overlap(shop: tuple[Folder, ProjectMap]) -> None:
    """They may be of two maps, and the one that began first may be the first to end."""
    folder, project = shop
    second = Folder(folder.root)
    with _map(second) as other:
        begun = [threading.Event(), threading.Event()]
        go = [threading.Event(), threading.Event()]

        def hold(number: int) -> Callable[[str], None]:
            def slow(_path: str) -> None:
                begun[number].set()
                assert go[number].wait(30)

            return slow

        folder.slow, second.slow = hold(0), hold(1)
        with ThreadPoolExecutor(2) as pool:
            try:
                first = pool.submit(project.lookup, "src/shop/cart.py")
                assert begun[0].wait(30)
                last = pool.submit(other.lookup, "src/shop/cart.py")
                assert begun[1].wait(30)
                go[0].set()
                assert first.result(30).state == "ready"
                assert not gc.isenabled()
            finally:
                for one in go:
                    one.set()
            assert last.result(30).state == "ready"
        assert _as_before()


@pytest.mark.usefixtures("collecting")
def test_a_lookup_returns_with_both_held_and_they_come_back_a_moment_later(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Set back within the lookup, a collection that was put off begins inside it, and each further step may cost it a whole turn."""
    _folder, project = shop
    monkeypatch.setattr(project_map, "_GRACE", 0.5)
    asked: list[float] = []

    def cancelled() -> bool:
        asked.append(time.perf_counter())
        return False

    assert project.lookup("src/shop/cart.py", cancelled=cancelled).state == "ready"
    held = not gc.isenabled() and sys.getswitchinterval() < 0.001
    assert held or time.perf_counter() - asked[-1] > 0.5  # a computer so busy that the moment has passed shows nothing
    assert _as_before() and time.perf_counter() - asked[-1] > 0.45


@pytest.mark.usefixtures("collecting")
def test_the_moment_is_counted_from_the_last_lookup_and_once_for_all_of_them(monkeypatch: pytest.MonkeyPatch) -> None:
    ended, waited = [0.0], []

    def enable() -> None:
        waited.append(time.perf_counter() - ended[0])
        gc.enable()

    monkeypatch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=gc.disable, enable=enable))
    monkeypatch.setattr(project_map, "_GRACE", 0.4)
    monkeypatch.setattr(project_map, "_MOMENT", 0.0)  # or the wait between the two hides a grace that is too short
    quiet, begun = project_map._Quiet(), time.perf_counter()
    for pause in (0.25, *[0.0] * 50):
        with quiet:
            ended[0] = time.perf_counter()
        time.sleep(pause)
    assert _as_before() and min(waited) > 0.35
    assert time.perf_counter() - begun < 10  # and not once for each


def test_the_waiting_thread_begins_with_the_first_lookup_and_ends_with_the_process(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[threading.Thread] = []

    class Thread(threading.Thread):
        def start(self) -> None:
            made.append(self)
            super().start()

    monkeypatch.setattr(project_map, "threading", SimpleNamespace(**{**vars(threading), "Thread": Thread}))
    quiet = project_map._Quiet()
    with quiet.scan():
        assert not made
    for _ in range(3):
        with quiet:
            pass
    assert len(made) == 1 and made[0].daemon and _as_before()


def _held() -> bool:
    return not gc.isenabled() and sys.getswitchinterval() < 0.001


def _soon(holds: Callable[[], object]) -> bool:
    end = time.perf_counter() + 30
    while not (well := bool(holds())) and time.perf_counter() < end:
        time.sleep(0.001)
    return well


@pytest.mark.usefixtures("collecting")
@pytest.mark.parametrize("what", ["the usual turns", "the collection"])
@pytest.mark.parametrize("when", ["before", "after"])
def test_a_lookup_that_begins_while_one_of_the_two_goes_back_does_not_wait_for_it_and_has_both(
    what: str, when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The thread that sets it back may lose its turn right then, for 15 ms and more on Windows. Python changes no threads between its
    last look at who runs and the call. If it did, the step after it would still set both right."""
    entered, go, seen, late = threading.Event(), threading.Event(), [], []

    def follows() -> None:
        with quiet:
            entered.set()
            assert go.wait(30)
            seen.append(_held())

    def begin() -> None:
        if not late:
            late.append(threading.Thread(target=follows))
            late[0].start()
            seen.append(entered.wait(5))

    def enable() -> None:
        if what == "the collection" and when == "before":
            begin()
        gc.enable()
        if what == "the collection":
            begin()

    def turn(length: float) -> None:
        mine = what == "the usual turns" and length == _USUAL_TURN
        if mine and when == "before":
            begin()
        sys.setswitchinterval(length)
        if mine:
            begin()

    monkeypatch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=gc.disable, enable=enable))
    monkeypatch.setattr(project_map, "sys", SimpleNamespace(getswitchinterval=sys.getswitchinterval, setswitchinterval=turn))
    quiet = project_map._Quiet()
    with quiet:
        pass
    assert entered.wait(30)
    time.sleep(project_map._MOMENT + 0.2)  # the waiting thread goes on to its end
    go.set()
    late[0].join(30)
    assert seen == [True, True] and _as_before()


@pytest.mark.usefixtures("collecting")
def test_the_usual_turns_come_back_first_and_a_lookup_that_then_begins_keeps_the_collection_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """One that had begun under short turns has yet to get its next turn. The collection comes back only after it could say so."""
    monkeypatch.setattr(project_map, "_MOMENT", 0.4)
    told: list[tuple[str, float]] = []
    begun = threading.Event()

    def sleep(seconds: float) -> None:
        if seconds == project_map._MOMENT and not begun.is_set():
            quiet.__enter__()
            begun.set()
        time.sleep(seconds)

    def enable() -> None:
        told.append(("collection", time.perf_counter()))
        gc.enable()

    def turn(length: float) -> None:
        if length == _USUAL_TURN:
            told.append(("turns", time.perf_counter()))
        sys.setswitchinterval(length)

    monkeypatch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=gc.disable, enable=enable))
    monkeypatch.setattr(project_map, "sys", SimpleNamespace(getswitchinterval=sys.getswitchinterval, setswitchinterval=turn))
    monkeypatch.setattr(project_map, "time", SimpleNamespace(**{**vars(time), "sleep": sleep}))
    quiet = project_map._Quiet()
    with quiet:
        pass
    assert begun.wait(30)
    time.sleep(0.6)
    assert _held()
    quiet.__exit__()
    assert _as_before()
    assert [one[0] for one in told] == ["turns", "turns", "collection"] and told[2][1] - told[1][1] > 0.35


@pytest.mark.usefixtures("collecting")
@pytest.mark.parametrize("stalled", [0.045, 0.199])
def test_a_lookup_that_lost_its_turn_as_the_usual_ones_came_back_still_has_the_collection_off(
    stalled: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It has begun, but it can say so only with its next turn. On Hadoop that took longer than 30 ms twice in 30,000 lookups, and the
    collection came back inside both. The time here is what the waiting thread asks to sleep, so a busy computer changes nothing."""
    told: list[str] = []
    slept = [0.0]

    def sleep(seconds: float) -> None:
        slept[0] += seconds
        if told == ["turns"] and slept[0] >= stalled:
            quiet.__enter__()
            told.append("lookup")
        time.sleep(seconds)

    def enable() -> None:
        told.append("collection")
        gc.enable()

    def turn(length: float) -> None:
        sys.setswitchinterval(length)
        if length == _USUAL_TURN:
            slept[0] = 0.0
            told.append("turns")

    monkeypatch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=gc.disable, enable=enable))
    monkeypatch.setattr(project_map, "sys", SimpleNamespace(getswitchinterval=sys.getswitchinterval, setswitchinterval=turn))
    monkeypatch.setattr(project_map, "time", SimpleNamespace(**{**vars(time), "sleep": sleep}))
    quiet = project_map._Quiet()
    with quiet:
        pass
    assert _soon(lambda: len(told) > 1) and told == ["turns", "lookup"]
    quiet.__exit__()
    assert _as_before() and told == ["turns", "lookup", "turns", "collection"]
    assert project_map._GRACE + slept[0] < 1  # and an idle map gets it back within the second that the long check allows


@pytest.mark.usefixtures("collecting")
def test_a_lookup_that_begins_and_ends_between_the_two_gets_a_moment_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """The thread was about to set the collection back for the one before. The next may begin at once."""
    monkeypatch.setattr(project_map, "_GRACE", 0.3)
    ended, back = [0.0], []

    def enable() -> None:
        back.append(time.perf_counter() - ended[0])
        gc.enable()

    def sleep(seconds: float) -> None:
        time.sleep(seconds)
        if seconds == project_map._MOMENT and not ended[0]:
            with quiet:
                ended[0] = time.perf_counter()

    monkeypatch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=gc.disable, enable=enable))
    monkeypatch.setattr(project_map, "time", SimpleNamespace(**{**vars(time), "sleep": sleep}))
    quiet = project_map._Quiet()
    with quiet:
        pass
    assert _as_before()
    assert len(back) == 1 and back[0] > 0.25


@pytest.mark.usefixtures("collecting")
def test_a_scan_keeps_its_short_turns_where_a_lookup_beside_it_ends(monkeypatch: pytest.MonkeyPatch) -> None:
    lengths: list[float] = []

    def turn(length: float) -> None:
        lengths.append(length)
        sys.setswitchinterval(length)

    monkeypatch.setattr(project_map, "sys", SimpleNamespace(getswitchinterval=sys.getswitchinterval, setswitchinterval=turn))
    quiet = project_map._Quiet()
    with quiet.scan():
        with quiet:
            pass
        end = time.perf_counter() + 30
        while not gc.isenabled() and time.perf_counter() < end:
            time.sleep(0.002)
        assert gc.isenabled() and lengths and max(lengths) < 0.001
    assert _as_before()


@pytest.mark.usefixtures("collecting")
def test_what_was_put_off_starts_in_the_waiting_thread_before_that_asks_for_the_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """After a long one the thread loses its turn. With the lock it would keep the next lookup waiting. So would one that has used up most of
    a turn without losing it, and this one asks for the lock only with a whole turn before it."""
    told: list[tuple[str, str]] = []
    asked = threading.Event()

    def tell(what: str) -> None:
        told.append((what, threading.current_thread().name))

    class Condition(threading.Condition):
        def __enter__(self) -> bool:
            tell("the lock")
            if ("on", "project-map-quiet") in told:
                asked.set()
            return super().__enter__()

    def enable() -> None:
        tell("on")
        gc.enable()

    def note(what: str, _info: dict[str, int]) -> None:
        if what == "start":
            tell("a collection")

    def sleep(seconds: float) -> None:
        if not seconds:
            tell("a new turn")
        time.sleep(seconds)

    monkeypatch.setattr(project_map, "time", SimpleNamespace(**{**vars(time), "sleep": sleep}))
    monkeypatch.setattr(project_map, "threading", SimpleNamespace(**{**vars(threading), "Condition": Condition}))
    monkeypatch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=gc.disable, enable=enable))
    quiet = project_map._Quiet()
    gc.collect()
    gc.callbacks.append(note)
    try:
        with quiet:
            kept = [[number] for number in range(50_000)]  # many times what starts a collection
        assert asked.wait(30)  # and makes nothing meanwhile, which could start the collection here
    finally:
        gc.callbacks.remove(note)
    since = told[told.index(("on", "project-map-quiet")) :]
    assert kept and [what for what, _ in told].index("a collection") > told.index(since[0])
    assert since[1:4] == [(what, "project-map-quiet") for what in ("a collection", "a new turn", "the lock")]


def test_a_lookups_time_runs_from_its_call(shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever keeps it from beginning is a part of what it takes."""
    _folder, project = shop

    class Slow:
        def __enter__(self) -> None:
            time.sleep(0.5)

        def __exit__(self, *_: object) -> None: ...

    monkeypatch.setattr(project_map, "_QUIET", Slow())
    project._limits = replace(LIMITS, lookup_seconds=0.5)
    assert project.lookup("src/shop/cart.py").state == "late"


@pytest.mark.usefixtures("collecting")
def test_the_last_lookup_sets_both_back_itself_when_no_thread_is_to_be_had(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refused(**_kw: object) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(project_map, "threading", SimpleNamespace(**{**vars(threading), "Thread": refused}))
    quiet = project_map._Quiet()
    with quiet, quiet:
        assert not gc.isenabled()
    assert gc.isenabled() and sys.getswitchinterval() == _USUAL_TURN
    assert [record.getMessage() for record in caplog.records][:1] == ["project map: no thread to end a lookup's quiet: RuntimeError"]


@pytest.mark.usefixtures("collecting")
def test_a_lookup_that_cannot_be_kept_quiet_fails_and_holds_nothing_for_good(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refused() -> None:
        raise MemoryError

    quiet = project_map._Quiet()
    with monkeypatch.context() as patch:
        patch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=refused, enable=gc.enable))
        with pytest.raises(MemoryError), quiet:
            pytest.fail("it began")
    assert "project map: setting a lookup's quiet failed and is tried again: MemoryError" in caplog.messages
    with quiet:
        assert not gc.isenabled()
    assert _as_before()


@pytest.mark.usefixtures("collecting")
@pytest.mark.parametrize("when", ["before the thread has begun", "after it", "before that"])
def test_a_lookup_that_is_interrupted_as_it_begins_holds_nothing_for_good(when: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl+C reaches the main thread wherever it is, and there it waits for the new thread to begin. Who asked may go on all the same."""
    made: list[threading.Thread] = []

    class Thread(threading.Thread):
        def start(self) -> None:
            made.append(self)
            if when == "after it":
                super().start()
            raise KeyboardInterrupt

    def interrupted() -> None:
        raise KeyboardInterrupt

    quiet = project_map._Quiet()
    with monkeypatch.context() as patch:
        if when == "before that":
            patch.setattr(project_map, "gc", SimpleNamespace(isenabled=gc.isenabled, disable=interrupted, enable=gc.enable))
        patch.setattr(project_map, "threading", SimpleNamespace(**{**vars(threading), "Thread": Thread}))
        with pytest.raises(KeyboardInterrupt), quiet:
            pytest.fail("it began")
        assert _as_before()
    with quiet:
        assert _held()
    assert _as_before()
    for one in made[:1] if when == "after it" else ():
        one.join(30)
        assert not one.is_alive()


@pytest.mark.usefixtures("collecting")
def test_a_waiting_thread_that_fails_sets_both_back_and_says_so(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    class Condition(threading.Condition):
        def wait(self, timeout: float | None = None) -> bool:
            raise MemoryError

    monkeypatch.setattr(project_map, "threading", SimpleNamespace(**{**vars(threading), "Condition": Condition}))
    with project_map._Quiet():
        pass
    assert _soon(lambda: "project map: the thread that ends a lookup's quiet has failed: MemoryError" in caplog.messages)
    assert _as_before()


def _one(quiet: Any, held: Callable[[], bool]) -> None:
    with quiet:
        assert held()


def _two_that_overlap(quiet: Any, held: Callable[[], bool]) -> None:
    quiet.__enter__()
    quiet.__enter__()
    quiet.__exit__()
    time.sleep(0.02)
    assert held()
    quiet.__exit__()


def _one_that_follows_and_goes_on(quiet: Any, held: Callable[[], bool]) -> None:
    with quiet:
        pass
    with quiet:
        time.sleep(0.02)
        assert _soon(held)  # a call that is replaced lets threads change before it; the step after it sets both right


def _one_beside_a_scan(quiet: Any, held: Callable[[], bool]) -> None:
    with quiet.scan():
        with quiet:
            assert held()
        end = time.perf_counter() + 30
        while not gc.isenabled() and time.perf_counter() < end:
            time.sleep(0.002)
        time.sleep(0.02)
        assert gc.isenabled() and sys.getswitchinterval() < 0.001


def _one_that_outlasts_a_scan(quiet: Any, held: Callable[[], bool]) -> None:
    with quiet:
        with quiet.scan():
            pass
        assert held()


def _one_with_the_collection_off_before(quiet: Any, held: Callable[[], bool]) -> None:
    gc.disable()
    with quiet:
        assert held()
    assert _as_before(collecting=False)
    gc.enable()


@pytest.mark.usefixtures("collecting")
@pytest.mark.parametrize(
    "course",
    [
        _one,
        _two_that_overlap,
        _one_that_follows_and_goes_on,
        _one_beside_a_scan,
        _one_that_outlasts_a_scan,
        _one_with_the_collection_off_before,
    ],
)
def test_any_one_call_may_fail_and_both_are_held_and_come_back(course: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> None:
    """Every call to `gc`, `sys` and `Thread` and every wait fails once, before and after its effect, wherever the course makes it."""
    calls, fails, failed, waits = 0, ("", 0, False), 0, False

    def may_fail(name: str, does: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls, failed
            calls += name == fails[0]
            mine = name == fails[0] and calls == fails[1]
            failed += mine
            if mine and not fails[2]:
                raise MemoryError
            got = does(*args, **kwargs)
            if mine:
                raise MemoryError
            return got

        return call

    made: list[threading.Thread] = []

    class Thread(threading.Thread):
        def start(self) -> None:
            made.append(self)
            may_fail("start", super().start)()

    class Condition(threading.Condition):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal waits
            waits = True
            try:
                return may_fail("wait", super().wait)(timeout)
            finally:
                waits = False

    def failing(module: ModuleType, *names: str) -> SimpleNamespace:
        return SimpleNamespace(**{**vars(module), **{name: may_fail(name, getattr(module, name)) for name in names}})

    monkeypatch.setattr(project_map, "gc", failing(gc, "isenabled", "enable", "disable"))
    monkeypatch.setattr(project_map, "sys", failing(sys, "getswitchinterval", "setswitchinterval"))
    threads = {**vars(threading), "Thread": may_fail("Thread", Thread), "Condition": Condition}
    monkeypatch.setattr(project_map, "threading", SimpleNamespace(**threads))
    monkeypatch.setattr(project_map, "_GRACE", 0.001)
    monkeypatch.setattr(project_map, "_MOMENT", 0.001)

    def state() -> tuple[object, ...]:
        with quiet._changed:
            return quiet._scans, quiet._lookups, quiet._owed, quiet._turn, quiet._off

    def at_rest() -> bool:
        return waits or quiet._waiter is None

    for name in ("isenabled", "enable", "disable", "getswitchinterval", "setswitchinterval", "Thread", "start", "wait"):
        for number in range(1, 60):
            before = failed
            for after in (False, True):
                calls, fails = 0, (name, number, after)
                made.clear()
                quiet = project_map._Quiet()
                course(quiet, _held)
                assert _as_before(), fails
                _one(quiet, _held)
                assert _as_before(), fails
                assert _soon(lambda: state() == (0, 0, False, None, False)), (fails, state())  # its last step may still run
                assert _soon(at_rest), fails  # and so may its way to the next wait
                waiter = quiet._waiter
                for thread in made:
                    if thread is not waiter and thread.ident is not None:
                        thread.join(30)
                        assert not thread.is_alive(), fails
            if failed == before:
                break
        assert number > 1, f"no call to {name} has failed"


@pytest.mark.usefixtures("collecting")
@pytest.mark.parametrize("was_on", [True, False])
@pytest.mark.parametrize("ends", ["with a page", "cancelled", "with an error"])
def test_a_lookup_leaves_the_collection_as_it_was(shop: tuple[Folder, ProjectMap], was_on: bool, ends: str) -> None:
    folder, project = shop
    during: list[bool] = []

    def cancelled() -> bool:
        during.append(gc.isenabled())
        if ends == "with an error":
            raise RuntimeError("the caller's own")
        return ends == "cancelled"

    if not was_on:
        gc.disable()
    if ends == "with an error":
        with pytest.raises(RuntimeError, match="the caller's own"):
            project.lookup("src/shop/cart.py", cancelled=cancelled)
    else:
        assert project.lookup("src/shop/cart.py", cancelled=cancelled).state == ("ready" if ends == "with a page" else "cancelled")
    assert during and not any(during)
    assert _as_before(collecting=was_on)


@pytest.mark.usefixtures("collecting")
def test_the_collection_stays_back_while_a_lookup_runs_on_that_nobody_waits_for(shop: tuple[Folder, ProjectMap]) -> None:
    """A task that is cancelled gives up its wait; the thread that it waited for still reads."""
    folder, project = shop
    begun, go = threading.Event(), threading.Event()

    def slow(_path: str) -> None:
        begun.set()
        assert go.wait(30)

    folder.slow = slow

    async def give_up() -> tuple[bool, Page]:
        running: Future[Page] = pool.submit(project.lookup, "src/shop/cart.py")
        waiter = asyncio.ensure_future(asyncio.shield(asyncio.wrap_future(running)))
        assert await asyncio.to_thread(begun.wait, 30)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        still = not running.done() and not gc.isenabled()
        go.set()
        return still, await asyncio.to_thread(running.result, 30)

    with ThreadPoolExecutor(1) as pool:
        try:
            still, page = asyncio.run(give_up())
        finally:
            go.set()
    assert still and page.state == "ready"
    assert _as_before()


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
    assert (page.state, page.late, page.rows, page.nothing) == ("late", True, (), ())
    assert page.text == "docs/decisions/ADR-001-orders.md could not be checked in time. Try again."


def test_map_limits_a_page_whose_own_check_ended_too_late_is_not_called_unknown(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    _folder, project = shop
    real, seen = project_map._result, []

    def first_is_late(future: Future[object], deadline: float) -> object:
        seen.append(future)
        return real(future, deadline) if len(seen) > 1 else None

    monkeypatch.setattr(project_map, "_result", first_is_late)
    assert project.lookup("src/shop/cart.py").state == "late"


def test_map_limits_what_was_not_looked_at_in_time_is_not_taken_for_unchanged(shop: tuple[Folder, ProjectMap]) -> None:
    _folder, project = shop
    folders, now = list(project._map.folders.items()), time.perf_counter()  # type: ignore[union-attr]
    done, late = project_map._new(folders, now + 60), project_map._new(folders, now - 1)
    assert (done.whole, late.whole) == (True, False)
    assert [project_map._merged(parts).whole for parts in ([done, done], [done, late], [done, None])] == [True, False, False]


def test_map_limits_a_folder_that_may_not_be_listed_any_more_was_not_looked_at(
    shop: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, project = shop
    folders, soon = list(project._map.folders.items()), time.perf_counter() + 60  # type: ignore[union-attr]
    shutil.rmtree(folder.root / "src/idle")
    assert project_map._new(folders, soon).whole  # nothing came to a folder that is gone
    _write(folder.root, {"src/idle": "a file now\n"})
    assert project_map._new(folders, soon).whole
    _write(folder.root, {"src/web/new.py": "x = 1\n"})

    def shut(_path: object) -> object:
        raise PermissionError

    monkeypatch.setattr(project_map.os, "scandir", shut)
    assert not project_map._new(folders, soon).whole


def test_map_limits_a_lookup_that_missed_some_folders_says_no_more_than_it_knows(
    modules: tuple[Folder, ProjectMap], monkeypatch: pytest.MonkeyPatch
) -> None:
    folder, _project = modules
    new, plain = "kit/new.py", "notes.txt"
    _write(folder.root, {new: "from kit.tool import x\n", plain: "x\n"})
    with _map(folder) as project:
        assert _found(project.lookup(new), "imports") == [(new, "kit/tool.py", 1)]
        real = project_map._new
        monkeypatch.setattr(project_map, "_new", lambda folders, deadline: real(folders, deadline)._replace(whole=False))
        assert project.lookup("kit/tool.py").state == "late"  # it has rows, and none that is sure
        assert project.lookup("svc").state == "late"
        for target in (new, plain):  # what Git says needs no folder
            page = project.lookup(target)
            assert (page.state, page.late, page.rows, page.nothing, page.withheld) == ("ready", True, (), ("commits",), 0)
        _write(folder.root, {"svc/tool.py": "x = 1\n", "svc/src/pom.xml": "<project/>"})
        assert project.lookup(new).withheld == 1  # another file has the name now, and no folder that was missed can undo that
        assert project.lookup("svc").state == "changed"


def test_map_limits_a_row_whose_package_was_not_checked_in_time_makes_the_page_late(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _plain(tmp_path, PEERS) as project:
        assert _found(project.lookup(f"{J}/a/Pen.java"), "names")
        monkeypatch.setattr(project_map, "_peers", lambda *_args: None)
        page = project.lookup(f"{J}/a/Pen.java")
        assert page.late and page.rows and not _found(page, "names") and "not checked in time" in page.text


def test_map_limits_a_late_page_keeps_the_rows_that_were_checked(shop: tuple[Folder, ProjectMap]) -> None:
    folder, project = shop
    folder.open_files = {"src/shop/cart.py"}
    folder.head = lambda: None  # type: ignore[assignment,method-assign,return-value]
    page = project.lookup("src/shop/cart.py")
    assert (page.state, page.late, page.nothing) == ("ready", True, ()) and _found(page, "imports")


def test_map_limits_a_row_counts_every_file_it_looks_for(tmp_path: Path) -> None:
    """A module's row looks for the file it names and for the build file that makes it another module's."""
    files = {name: "x = 1\n" for n in range(4) for name in (f"lib{n}/m{n}.py", f"lib{n}/pom.xml")}
    imports = "".join(f"import lib{n}.m{n}\n" for n in range(4))
    with _plain(tmp_path, {**files, "svc/pom.xml": "<project/>", "svc/a.py": imports}, nodes=7) as project:
        page = project.lookup("svc")
        assert _found(page, "relies on") == [("svc", f"lib{n}", n + 1) for n in range(3)] and page.omitted == 1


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
            assert page.omitted + len(page.rows) == 8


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
    assert "of 7 Python files, 5 Markdown files; 2 files could not be read" in page.text
    assert not {"imports", "imported by", "tests"} & set(page.nothing) and "was found outside tests" not in page.text
    assert {"documents", "decisions"} <= set(page.nothing)  # every document was read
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
    assert "this clone holds no older ones" in page.text and "Git failed" not in page.text
    told = project.progress()
    assert told is not None and told.ended == "shallow"
    project.close()


def test_a_shallow_clone_that_holds_more_than_the_limit_was_stopped_by_the_limit(
    shop: tuple[Folder, ProjectMap], tmp_path_factory: pytest.TempPathFactory
) -> None:
    folder, _project = shop
    _write(folder.root, {"src/late.py": "x = 1\n"})
    _commit(folder.root, "A third commit")
    clone = tmp_path_factory.mktemp("shallow") / "shop"
    _git(folder.root, "clone", "-q", "--depth", "2", folder.root.as_uri(), str(clone))
    with _map(Folder(clone), commits=1) as project:
        told = project.progress()
        assert told is not None and (told.commits, told.ended) == (1, "stopped") and "older ones were not read" in told.reach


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
            for relation, start, end in _facts(row):
                fact = Fact(relation, start, end, "from", (), (), "", ())
                assert shown(fact, [Call("RELATED", target, page.text, page)], ""), (target, row)
                assert all(name in page.text for name in (start, end)), (target, row)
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
    record = {label: ("history", label) for label in ("status", "replaces")}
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
            assert shown(fact, [Call("RELATED", target, page.text, page)], "", side), (target, label)
            seen.add((target.endswith(".java") or "/java/" in target, label))
    assert {label for _java, label in seen} == file.keys() | folder_.keys() | record.keys() and (True, "tests") in seen


def _folder(path: str) -> str:
    return path.rpartition("/")[0]


def _facts(row: Row) -> list[tuple[str, str, str]]:
    match row.kind:
        case "imports" | "names":
            return [("names" if row.source.endswith(".md") else "imports", row.source, row.target)]
        case "test imports" | "test names":
            return [("tests" if "." in row.target else "depends", row.source if "." in row.target else _folder(row.source), row.target)]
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
