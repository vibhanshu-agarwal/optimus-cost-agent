"""Plan 12.21 CP1's measurements: both tools over one policy-backed view, the named controls, and one timed query in its own process."""

from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from optimus.context import index_tools
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from tools.plan12_memory import m5b_resolver, m5b_score
from tools.plan12_memory.m5b_score import Site, Truth

SERVERS: Final = (
    "java",
    "javac",
    "jdtls",
    "pyright-langserver",
    "pyright",
    "pylsp",
    "jedi-language-server",
    "ty",
    "pyrefly",
    "mypy",
    "dmypy",
)


class View:
    """The listing and guarded reads that both tools share, as a turn's tools have them."""

    def __init__(self, root: Path) -> None:
        self.policy = FilePolicy(root)
        self.unlisted = 0

    def listing(self) -> tuple[str, ...]:
        names, self.unlisted = self.policy.names()
        return names

    def read(self, path: str) -> bytes | None:
        decision, data = self.policy.read(path, purpose=FilePurpose.AUTOMATIC)
        return data if decision.allowed else None

    def refs(self, selector: str, listing: Callable[[], Sequence[str]] | None = None) -> m5b_resolver.Answer:
        self.policy.forget_ignore_files()
        return m5b_resolver.refs(selector, listing=listing or self.listing, read=self.read, unlisted=lambda: self.unlisted)

    def search(self, name: str) -> str:
        """The shipped quoted SEARCH. It uses neither the index nor its storage."""
        tools = index_tools.IndexTools(
            retriever=None,  # type: ignore[arg-type]
            storage=None,  # type: ignore[arg-type]
            read=self.read,
            listing=self.listing,
            unlisted=lambda: self.unlisted,
            before_each=self.policy.forget_ignore_files,
        )
        return tools.run("SEARCH", f'"{name}"')

    def search_uncapped(self, name: str) -> str:
        """The second arm: only the row cap is lifted."""
        cap = index_tools.LITERAL_RESULTS
        index_tools.LITERAL_RESULTS = sys.maxsize  # type: ignore[misc]
        try:
            return self.search(name)
        finally:
            index_tools.LITERAL_RESULTS = cap  # type: ignore[misc]


# --- gates (a), (b) and (c) for one language --------------------------------------------------------------------------


def _row(site: Site, target: str, truth: Truth) -> dict[str, Any]:
    bound = truth.places.get((site.path, site.line, site.column))
    return {**site._asdict(), "target": target, "oracle": sorted(bound[0]) if bound else None, "form": bound[1] if bound else None}


def score(root: Path, truth: Truth, targets: Sequence[str]) -> dict[str, Any]:
    view = View(root)
    answers = {target: view.refs(target) for target in targets}
    sites = {target: answer.sites for target, answer in answers.items()}
    precision = m5b_score.basis_precision(truth, sites)
    masked = m5b_score.masked_bases(precision)
    rows: dict[str, dict[str, Any]] = {}
    for target, answer in answers.items():
        name = str(truth.declarations[target]["name"])
        replies = {"search": view.search(name), "search-uncapped": view.search_uncapped(name)}
        rows[target] = {
            **{arm: m5b_score.rendered(truth, target, m5b_score.search_lines(reply), claimed=False) for arm, reply in replies.items()},
            "refs": m5b_score.rendered(truth, target, m5b_score.refs_lines(answer.render(masked)), claimed=True),
            "refs-unmasked": m5b_score.rendered(truth, target, m5b_score.refs_lines(answer.text), claimed=True),
            "search_stopped": {arm: reply.partition("\n")[0].partition(", stopped by ")[2] for arm, reply in replies.items()},
            "sites": dict(sorted(Counter(site.status for site in answer.sites).items())),
            "elsewhere": len(answer.elsewhere),
            "stopped": answer.stopped,
            "unvisited": answer.unvisited,
            "failed": answer.failed,
            "unread": answer.unread,
            "seconds": round(answer.seconds, 3),
        }
    names = Counter(str(about["name"]) for about in truth.declarations.values())
    shared = [target for target in targets if names[str(truth.declarations[target]["name"])] > 1]
    unscored = truth.unscored(targets)
    recall = m5b_score.use_recall(truth, sites, masked)
    benefit = m5b_score.benefit(rows)
    gates = {
        "a": any(basis not in masked for basis in m5b_score.BASES),
        "b": bool(recall["passed"]),
        "c": bool(benefit["passed"]),
    }
    return {
        "state": m5b_score.language_state(frame=len(truth.frame()), unscored=unscored["rate"], gates=gates),
        "gates": gates,
        "masked": sorted(masked),
        "precision": precision,
        "recall": recall,
        "recall_unmasked": m5b_score.use_recall(truth, sites, frozenset())["all"],
        "import_statement_uses": _statement_recall(truth, sites),
        "benefit": benefit,
        "benefit_unmasked": m5b_score.benefit({target: {**row, "refs": row["refs-unmasked"]} for target, row in rows.items()}),
        "duplicate_names": {
            "targets": len(shared),
            "recall": m5b_score.use_recall(truth, {target: sites[target] for target in shared}, masked)["all"] if shared else None,
            "benefit": m5b_score.benefit({target: rows[target] for target in shared}) if shared else None,
        },
        "unscored": unscored,
        "statuses": dict(sorted(Counter(site.status for found in sites.values() for site in found).items())),
        "reasons": _reasons(sites),
        "unvisited": sum(answer.unvisited for answer in answers.values()),
        "incomplete": sorted(target for target, answer in answers.items() if not answer.complete),
        "supertype_guard": _lost(truth, sites),
        "false_resolved": [
            _row(site, target, truth)
            for target, found in sites.items()
            for site in found
            if site.status == "resolved" and m5b_score.site_outcome(truth, target, site) == "wrong"
        ],
        "audit": audit_rows(truth, answers),
        "targets": rows,
    }


def _statement_recall(truth: Truth, sites: Mapping[str, Sequence[Site]]) -> dict[str, int]:
    found = Counter[str]()
    for target, listed in sites.items():
        status = {(site.path, site.line, site.column): site.status for site in listed}
        found.update(status.get(place, "not reported") for place in truth.imports.get(target, ()))
    return dict(sorted(found.items()))


def _reasons(sites: Mapping[str, Sequence[Site]]) -> dict[str, int]:
    """Why rows are not resolved, with names left out so that like reasons add up."""
    found: Counter[str] = Counter()
    for site in (site for listed in sites.values() for site in listed if site.status != "resolved"):
        reason = re.sub(r"^\S+(?= (?:is|has|sets|binds|declares) )|(?<=^external )\S+|(?<=^inherited from )\S+", "X", site.detail)
        found[f"{site.status}: " + ("an unread supertype" if site.lost_to else reason)] += 1
    return dict(found.most_common(40))


def _lost(truth: Truth, sites: Mapping[str, Sequence[Site]]) -> dict[str, Any]:
    """Sites that only an unread supertype keeps from being resolved, and whether the oracle would have agreed."""
    by_type: dict[str, Counter[str]] = defaultdict(Counter)
    for target, listed in sites.items():
        for site in listed:
            if site.lost_to:
                by_type[site.lost_to][m5b_score.site_outcome(truth, target, site)] += 1
    total = sum(by_type.values(), Counter[str]())
    ranked = sorted(by_type.items(), key=lambda item: (-item[1].total(), item[0]))
    return {"sites": total.total(), "oracle": dict(sorted(total.items())), "by_supertype": {name: dict(count) for name, count in ranked}}


def audit_rows(truth: Truth, answers: Mapping[str, m5b_resolver.Answer]) -> dict[str, list[dict[str, Any]]]:
    """Every agreement and disagreement of REFS with the oracle, in the registered order. The caller draws from them."""
    agreed: list[dict[str, Any]] = []
    differed: list[dict[str, Any]] = []
    for target, answer in answers.items():
        for site in answer.sites:
            if site.status == "resolved" and (outcome := m5b_score.site_outcome(truth, target, site)) != "unscored":
                (agreed if outcome == "right" else differed).append(_row(site, target, truth))
        for path, line, column in answer.elsewhere & set(truth.uses[target]):
            differed.append(_row(Site(path, line, column, "elsewhere", ""), target, truth))
    order = ("target", "path", "line", "column")
    return {
        "agreements": sorted(agreed, key=lambda row: [row[key] for key in order]),
        "disagreements": sorted(differed, key=lambda row: [row[key] for key in order]),
    }


# --- named controls ---------------------------------------------------------------------------------------------------

_FOO = "package p;\npublic class Foo{} {{ public void bar(int x) {{}} }}\n"
_USE = 'package q;\nimport p.Foo;\nclass Use {\n  void f(Foo x) {\n    x.bar("s");\n    x.bar(1);\n  }\n}\n'
CONTROLS: Final[dict[str, tuple[dict[str, str], str, dict[tuple[str, int], str]]]] = {
    "java: an inherited overload may own the call": (
        {
            "p/Foo.java": _FOO.format(" extends Base"),
            "p/Base.java": "package p;\npublic class Base { public void bar(String s) {} }\n",
            "q/Use.java": _USE,
        },
        "p/Foo.java::Foo.bar",
        {("q/Use.java", 5): "ambiguous", ("q/Use.java", 6): "ambiguous"},
    ),
    "java: the same calls resolve without the supertype": (
        {"p/Foo.java": _FOO.format(""), "q/Use.java": _USE},
        "p/Foo.java::Foo.bar",
        {("q/Use.java", 5): "resolved", ("q/Use.java", 6): "resolved"},
    ),
    "java: an inherited member type may hide an explicit import": (
        {
            "p/Entry.java": "package p;\npublic class Entry {}\n",
            "q/Use.java": (
                "package q;\nimport java.util.AbstractMap;\nimport p.Entry;\nabstract class Use extends AbstractMap<String, String> {\n"
                "  Entry hidden;\n}\nclass Free {\n  Entry seen;\n}\n"
            ),
        },
        "p/Entry.java::Entry",
        {("q/Use.java", 3): "resolved", ("q/Use.java", 5): "ambiguous naming AbstractMap", ("q/Use.java", 8): "resolved"},
    ),
    "python: a file that does not parse is counted and the rest is answered": (
        {"lib.py": "def run(): pass\n", "bad.py": "run( = 1\n", "good.py": "from lib import run\nrun()\n"},
        "lib.py::run",
        {("good.py", 1): "resolved", ("good.py", 2): "resolved", ("bad.py", 0): "failed"},
    ),
    "python: a rebound name is not claimed": (
        {
            "lib.py": "class Lib:\n    def run(self): pass\ndef run(): pass\n",
            "use.py": (
                "from lib import run\ntry:\n    run()\nexcept OSError:\n    run = None\n"
                "def shadow(run):\n    run()\ndef again():\n    from lib import run\n    run()\n"
            ),
        },
        "lib.py::run",
        {("use.py", 3): "ambiguous", ("use.py", 5): "ambiguous", ("use.py", 7): "elsewhere", ("use.py", 10): "resolved"},
    ),
    "python: a rebound or narrowed receiver is not claimed": (
        {
            "lib.py": "class Lib:\n    def run(self): pass\n",
            "use.py": (
                "from lib import Lib\ndef one(x: Lib):\n    x.run()\ndef two(x: Lib):\n    x = object()\n    x.run()\n"
                "def three(x: Lib):\n    if isinstance(x, int):\n        x.run()\n"
            ),
        },
        "lib.py::Lib.run",
        {("use.py", 3): "resolved", ("use.py", 6): "ambiguous", ("use.py", 9): "ambiguous"},
    ),
}


def controls(scratch: Path) -> dict[str, dict[str, Any]]:
    """Each named control's reply, whether it came out as expected, and what it said at each expected line."""
    report = {}
    for index, (name, (files, selector, expected)) in enumerate(CONTROLS.items()):
        root = scratch / f"control-{index}"
        for path, text in files.items():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text(text, encoding="utf-8", newline="\n")
        answer = View(root).refs(selector)
        said = {(path, 0): "failed" for path in answer.failed} | {(path, line): "elsewhere" for path, line, _column in answer.elsewhere}
        for site in answer.sites:
            said[site.path, site.line] = site.status + (f" naming {site.lost_to}" if site.lost_to and "naming" in str(expected) else "")
        got = {place: said.get(place, "not reported") for place in expected}
        report[name] = {
            "passed": got == expected,
            "got": {f"{path}:{line}": status for (path, line), status in got.items()},
            "reply": answer.text,
        }
    return report


# --- one timed query --------------------------------------------------------------------------------------------------


class _Memory(ctypes.Structure):
    _fields_ = [("cb", ctypes.c_ulong), ("faults", ctypes.c_ulong)] + [
        (name, ctypes.c_size_t)
        for name in ("peak_working_set", "working_set", "peak_paged", "paged", "peak_nonpaged", "nonpaged", "pagefile", "peak_pagefile")
    ]


def peak_rss() -> int | None:
    """This process's peak working set in bytes; None where Windows is not there to ask."""
    if sys.platform != "win32":
        return None
    counters = _Memory()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    if not kernel.K32GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(counters.peak_working_set)


def timed(root: Path, selector: str) -> list[dict[str, Any]]:
    """The query as this process's first work, and once more."""
    view = View(root)
    runs = []
    for kind in ("cold", "repeat"):
        started = time.monotonic()
        listed = [started]

        def listing(listed: list[float] = listed) -> tuple[str, ...]:
            names = view.listing()
            listed[0] = time.monotonic()
            return names

        answer = view.refs(selector, listing)
        text = answer.text
        runs.append(
            {
                "selector": selector,
                "kind": kind,
                "scan_seconds": round(answer.seconds, 4),
                "listing_seconds": round(listed[0] - started, 4),
                "end_to_end_seconds": round(time.monotonic() - started, 4),
                "complete": not answer.stopped,
                "stopped": answer.stopped,
                "bytes": answer.spent,
                "files": answer.listed,
                "read": answer.read,
                "unvisited": answer.unvisited,
                "failed": len(answer.failed),
                "unread": len(answer.unread),
                "sites": len(answer.sites),
                "reply_bytes": len(text.encode()),
                "clipped": "more lines left out" in text,
                "peak_rss": peak_rss(),
            }
        )
    return runs


def environments(jdk: Path) -> dict[str, dict[str, str]]:
    """This process's environment with a JVM to be found, and with none."""
    base = {key: value for key, value in os.environ.items() if key.upper() not in {"JAVA_HOME", "JDK_HOME", "PATH"}}
    entries = os.environ.get("PATH", "").split(os.pathsep)
    bare = [entry for entry in entries if entry and shutil.which("java", path=entry) is None]
    return {
        "with": {**base, "JAVA_HOME": str(jdk), "PATH": os.pathsep.join([str(jdk / "bin"), *bare])},
        "without": {**base, "PATH": os.pathsep.join(bare)},
    }


def inventory() -> dict[str, str | None]:
    """The compilers and language servers this process could start."""
    return {name: shutil.which(name) for name in SERVERS}


def main(argv: Sequence[str]) -> int:
    """`query <root> <selector>` or `controls <scratch> <queries.json>`, where the file maps a root to selectors."""
    kind, where, what = argv
    result: Any
    if kind == "query":
        result = timed(Path(where), what)
    else:
        queries = json.loads(Path(what).read_text(encoding="utf-8"))
        views = {root: View(Path(root)) for root in queries}
        replies = {f"{root} {selector}": views[root].refs(selector).text for root, listed in queries.items() for selector in listed}
        result = {"inventory": inventory(), "controls": controls(Path(where)), "replies": replies}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
