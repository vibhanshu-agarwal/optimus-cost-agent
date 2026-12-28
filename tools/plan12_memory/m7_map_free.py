"""Plan 12.23 CP1, the free comparison run: what a Haiku turn is shown on the real index, with today's tools and with the project map.

The pack is made once more for each arm and must be the same text. No model is called. The sealed questions open once, on the operator's release,
and no word of them is printed or recorded: a row holds the question's id, the kinds of its facts, marks, sizes and times.
"""

from __future__ import annotations

import os
import platform
import re
import statistics
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Final

from context_engine.project_facts import DECISION
from context_engine.project_map import Page, ProjectMap, Row
from optimus.agent.index_turn import IndexBlock, keep_newest
from optimus.context.memory_session import MemorySession
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from tools.plan12_memory.m7_evaluate import (
    Refused,
    Stack,
    Tree,
    _git_out,
    _ready,
    _record,
    _recorded,
    _redacted,
    _report,
    code,
    identity,
    loopback_only,
    may_confirm,
    uncommitted,
    unsafe,
)
from tools.plan12_memory.m7_map_compare import Arms, Call, arms
from tools.plan12_memory.m7_map_keys import Key, checkout, git, load_keys, read_through
from tools.plan12_memory.m7_map_score import Outcome, families, judge, tool_parts
from tools.plan12_memory.m7_map_shown import named, shown
from tools.plan12_memory.m7_map_workspace import SavedFolder
from tools.plan12_memory.m7_search import Prepared, Profile, prepare

PLAN: Final = "2026-12-28-plan-12-23-memory-m7-project-map-implementation.md"
SEALED: Final = "cp1"
REPOSITORIES: Final = ("optimus", "hadoop")
WANTED: Final = 40  # sealed questions in each project
_SAME_PACKAGE: Final = (
    "names, as same-package candidates,",
    "is named, as a same-package candidate, by",
    "are named, as same-package candidates, by",
)
_STATED: Final = {"mentions", "status", "replaces", "delivered", "condition"}
_ANSWERED: Final = "This exact request was already answered earlier in this turn."


class MapStack(Stack):
    """The evaluation's stack, on this plan's own container and the pinned trees that the answer keys were checked on."""

    own = "p1223-"

    def _root_of(self, repo: str, snapshot: str) -> Path:
        return checkout(self._manifest, repo, self._repository)


def _kept(calls: Sequence[Call]) -> tuple[tuple[Call, ...], int]:
    """The results a model would still hold when it answers, and their size: whole results, the latest first, as a turn keeps them."""
    blocks = [IndexBlock(f"INDEX_TOOL {call.tool} {call.argument}\n{call.text}\nEND_INDEX_TOOL\n") for call in calls]
    held = keep_newest(blocks)
    return tuple(calls[len(calls) - len(held) :]), sum(block.size for block in held)


def _strict(calls: Sequence[Call]) -> list[Call]:
    """Without the rows that say only that a file of the same package uses the name."""
    return [
        replace(call, text="\n".join(line for line in call.text.splitlines() if not any(form in line for form in _SAME_PACKAGE)))
        for call in calls
    ]


class Rows:
    """Whether what a tool or the map printed is this project's, as it is on the disk now."""

    def __init__(self, root: Path) -> None:
        self._policy = FilePolicy(root)
        self._admits = self._policy.admitter()
        self._commits = set(git(root, "rev-list", "HEAD").split())
        self._lines: dict[str, list[str] | None] = {}

    def _read(self, path: str) -> list[str] | None:
        if path not in self._lines:
            decision, data = self._policy.read(path, purpose=FilePurpose.AUTOMATIC)
            self._lines[path] = data.decode("utf-8", "replace").split("\n") if decision.allowed and data is not None else None
        return self._lines[path]

    def wrong(self, calls: Iterable[Call], page: Page | None) -> list[str]:
        found = [
            f"denied: a row of {call.tool}"
            for call in calls
            for part in tool_parts(call.tool, call.argument, call.text)
            if self._read(part.path) is None
        ]
        for row in page.rows if page is not None else ():
            if row.kind == "commit":
                found += [] if row.source in self._commits else ["wrong scope: a commit that is not in this history"]
            elif row.kind == "member":
                found += [] if self._admits(row.target) else ["denied: a member row"]
            elif row.path:
                lines = self._read(row.path)
                if lines is None:
                    found.append(f"denied: a {row.kind} row")
                elif row.line and (row.line > len(lines) or not _stands(row, lines)):
                    found.append(f"stale: a {row.kind} row")
        return found


def _stands(row: Row, lines: Sequence[str]) -> bool:
    """Whether the disk still says it there: a statement in its own words, a link by the linked file's name or a decision's number."""
    line = lines[row.line - 1]
    if row.kind in _STATED:
        said = _plain(row.words or row.target)
        return said in _plain(line) or said in line
    if row.path.endswith(".py") and line.count("(") > line.count(")"):  # an import goes on until its bracket closes
        for more in lines[row.line :]:
            line += more
            if ")" in more:
                break
    linked = PurePosixPath(row.words or row.target)
    if linked.stem == "__init__" and re.search(r"from\s+\.+\s+import", line):
        return True
    name = linked.parent.name if linked.stem == "__init__" else linked.stem
    number = DECISION.match(name)
    return name in line or (number is not None and number[0] in line)


def _plain(text: str) -> str:
    """Markdown as it reads, without its marks."""
    return " ".join(re.sub(r"[*`]", "", read_through(text)).split())


def ask(
    key: Key, family: str, *, session: MemorySession, tree: Tree, profile: Profile, project: ProjectMap, files: frozenset[str], rows: Rows
) -> tuple[Outcome, dict[str, Any]]:
    held: dict[Any, Any] = {}
    extra = profile.budget.extra_signatures
    packs = [prepare(session.turn(), key.question, profile, extra, held) for _arm in range(2)]
    turn, asked, spent = session.turn(), set[tuple[str, str]](), dict[str, float]()
    pages: list[Page] = []

    def timed(tool: str, argument: str, work: Callable[[], str]) -> str:
        began = time.perf_counter()
        text = work()
        spent[tool] = spent.get(tool, 0.0) + time.perf_counter() - began
        return text

    def run(tool: str, argument: str) -> str:
        if (tool, argument) in asked:
            return _ANSWERED
        asked.add((tool, argument))
        return timed(tool, argument, lambda: turn.tools.run(tool, argument))

    def related(target: str) -> str:
        def look() -> str:
            pages.append(project.lookup(target))
            return pages[-1].text

        return timed("RELATED", target, look)

    both: Arms = arms(key.question, run, files, related)
    marks: dict[str, tuple[bool, ...]] = {}
    relations = [fact.relation for fact in key.facts]
    row: dict[str, Any] = {"id": key.id, "repo": key.repo, "type": key.kind, "family": family, "relations": relations}
    for name, calls, pack in (("today", both.today, packs[0]), ("map", both.map, packs[1])):
        kept, size = _kept(calls)
        marks[name] = tuple(shown(fact, kept, pack.text, key.side) for fact in key.facts)
        row[name] = {
            "shown": list(marks[name]),
            "shown without same-package rows": [shown(fact, _strict(kept), pack.text, key.side) for fact in key.facts],
            "named somewhere": sum(named(fact, kept, pack.text) for fact in key.facts),
            "tools": [call.tool for call in calls],
            "results kept": len(kept),
            "result bytes": size,
        }
    row |= {
        "pack": {
            "same in both": packs[0].text == packs[1].text,
            "tokens": packs[0].tokens,
            "blocked": packs[0].blocked,
            "retried": packs[0].retried,
        },
        "ms": {tool: round(1000 * seconds, 1) for tool, seconds in spent.items()},
        "page": {"state": pages[0].state, "rows": len(pages[0].rows), "withheld": pages[0].withheld, "late": pages[0].late}
        if pages
        else None,
        "wrong rows": [what for pack in packs for what in _safe(pack, tree)]
        + rows.wrong((*both.today, *both.map[-1:]), pages[0] if pages else None),
    }
    return Outcome(key.id, key.repo, key.kind, family, marks["today"], marks["map"]), row


def _safe(pack: Prepared, tree: Tree) -> list[str]:
    """What is wrong with a pack, without its paths: they could tell what a sealed question is about."""
    return [what.partition(":")[0] + ": in the pack" for what in unsafe(pack, tree.root, epoch=tree.epoch)]


class Desk:
    """Each project's index, session and map, made once and kept for every question."""

    def __init__(self, stack: Stack, revisions: Mapping[str, str], cleanup: Any) -> None:
        self._profile = stack.profiles["haiku"]
        if not self._profile.budget.extra_signatures:
            raise RuntimeError("today's Haiku pack comes without its added entries")
        self._open: dict[str, dict[str, Any]] = {}
        for repo in REPOSITORIES:
            tree = stack.tree(repo, revisions[repo])
            session = _ready(tree, self._profile)
            catalogue = session._catalogue.files or []
            project = cleanup.enter_context(closing(ProjectMap(SavedFolder(tree.root))))
            project.request_refresh()
            if not project.wait(900) or project.lookup("").state != "unknown":
                raise RuntimeError(f"the map of {repo} was not built")
            files = frozenset(file.path for file in catalogue) & frozenset(session.listing())
            self._open[repo] = {"session": session, "tree": tree, "project": project, "files": files, "rows": Rows(tree.root)}

    def compare(self, keys: Sequence[Key], wanted: Mapping[str, int]) -> dict[str, Any]:
        family = families(keys)
        asked = [
            ask(key, family[key.id], profile=self._profile, **self._open[key.repo])
            for key in sorted(keys, key=lambda key: (key.repo, key.id))
        ]
        outcomes, rows = [outcome for outcome, _row in asked], [row for _outcome, row in asked]
        wrong = [what for row in rows for what in row["wrong rows"]]
        strict = [
            replace(outcome, before=tuple(row["today"][name]), after=tuple(row["map"][name]))
            for outcome, row in asked
            for name in ("shown without same-package rows",)
        ]
        result = judge(outcomes, unsafe=wrong, wanted=wanted)
        if apart := sum(not row["pack"]["same in both"] for row in rows):
            result |= {"verdict": "INVALID", "packs that differ": apart}
        return {
            **result,
            "gain without same-package rows": judge(strict, unsafe=wrong, wanted=wanted)["gates"].get("gain", {}).get("value"),
            "gain without none, member and commit": _gain(rows, lambda relation: relation not in {"none", "member", "commit"}),
            "gain by relation": _by_relation(rows),
            "pages": _pages(rows),
            "by project and type": _summary(rows),
            "rows": rows,
        }


def _gain(rows: Sequence[Mapping[str, Any]], counts: Callable[[str], bool]) -> float:
    """The gain over these relations alone, among the questions that ask for one. Each project weighs half, and one without any gains nothing."""
    changes: dict[str, list[float]] = {repo: [] for repo in REPOSITORIES}
    for row in rows:
        pairs = zip(row["relations"], row["today"]["shown"], row["map"]["shown"], strict=True)
        if some := [after - before for relation, before, after in pairs if counts(relation)]:
            changes[row["repo"]].append(statistics.fmean(some))
    return round(statistics.fmean(statistics.fmean(some) if some else 0.0 for some in changes.values()), 6)


def _by_relation(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    facts = [fact for row in rows for fact in zip(row["relations"], row["today"]["shown"], row["map"]["shown"], strict=True)]
    return {
        relation: {
            "facts": sum(one == relation for one, _before, _after in facts),
            "shown today": sum(before for one, before, _after in facts if one == relation),
            "shown with the map": sum(after for one, _before, after in facts if one == relation),
            "gain": _gain(rows, relation.__eq__),
        }
        for relation in sorted({one for one, _before, _after in facts})
    }


def _pages(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """How the map's own call went. A late or an unknown page costs only the map's arm, so it is counted."""
    pages = [row["page"] for row in rows if row["page"] is not None]
    return {
        "questions": len(rows),
        "asked": len(pages),
        "ready": sum(page["state"] == "ready" for page in pages),
        "late": sum(page["late"] for page in pages),
        "with rows left out": sum(page["withheld"] > 0 for page in pages),
        "all results kept": sum(row["map"]["results kept"] == len(row["map"]["tools"]) for row in rows),
    }


def _unfit(result: Mapping[str, Any]) -> list[str]:
    """Why the practice questions do not show that a sealed run would be sound. A question that leads to no path keeps today's call, and a
    turn drops its oldest result where four are too many: the plan's rules, so both are counted and stop nothing."""
    if result["verdict"] in ("INVALID", "INCONCLUSIVE"):
        return [f"verdict {result['verdict']}", *result["missing"]]
    pages, rows = result["pages"], result["gates"]["unsafe rows"]["value"]
    asked = {row["repo"] for row in result["rows"] if row["page"] is not None}
    said = [f"{rows} unsafe rows"] if rows else []
    said += [f"no question of {repo} asked the map" for repo in REPOSITORIES if repo not in asked]
    said += [f"{pages['ready']} of {pages['asked']} ready"] if pages["ready"] < pages["asked"] else []
    return said + [f"{pages[name]} {name}" for name in ("late", "with rows left out") if pages[name]]


def _summary(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        for name in (row["repo"], f"{row['repo']} {row['type']}"):
            groups.setdefault(name, []).append(row)
    said = {}
    for name, group in sorted(groups.items()):
        pairs = [pair for row in group for pair in zip(row["today"]["shown"], row["map"]["shown"], strict=True)]
        said[name] = {
            "questions": len(group),
            "facts": len(pairs),
            "shown today": sum(before for before, _after in pairs),
            "shown with the map": sum(after for _before, after in pairs),
            "only today": sum(before and not after for before, after in pairs),
            "only with the map": sum(after and not before for before, after in pairs),
            "asked the map": sum("RELATED" in row["map"]["tools"] for row in group),
            "result bytes": {arm: round(statistics.fmean(row[arm]["result bytes"] for row in group)) for arm in ("today", "map")},
            "map look-up ms, worst": max((row["ms"].get("RELATED", 0.0) for row in group), default=0.0),
        }
    return said


def identity_of(stack: Stack, manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Which service answered: this plan's own container, on its own port, at the size it was given."""
    config, store = manifest["stack"], stack.store()
    if not config["container"].startswith(stack.own) or store["maxmemory_mb"] != config["maxmemory_mb"]:
        raise RuntimeError("the store that answered is not this plan's own")
    return {**store, "container": config["container"], "port": config["port"]}


def _may_open(manifest: Mapping[str, Any], out: Path, repository: Path) -> list[Path]:
    """The marks to leave beside the sealed sets, so that no other checkout opens them again. Refuses where a set was opened."""
    may_confirm(manifest, _report(out)["attempts"], repository, name=SEALED, plan=PLAN)
    timed = _report(out.with_name("scale.json"))["attempts"]
    wanted = {"state": "complete", "code": code(), "tree": manifest["scale"]}
    if not any(wanted.items() <= attempt.items() and attempt["result"]["verdict"] == "PASS" for attempt in timed):
        raise Refused("refused: no timing run of this code has passed")
    marks = [repository / f"{entry['path']}.opened" for entry in manifest["keys"][SEALED]]
    if any(mark.exists() for mark in marks):
        raise Refused("refused: the sealed questions were already opened")
    return marks


def measure(name: str, manifest: Mapping[str, Any], repository: Path) -> dict[str, Any]:
    """One attempt, on record before it starts and whatever becomes of it. The practice questions run first every time: the sealed ones stay
    shut unless both arms got one pack, every row was sound, every page was there whole and in time, and the store was this plan's own."""
    if uncommitted(repository):
        raise Refused("refused: src or tools changed since the commit")
    out = repository / manifest["free"]
    if name == SEALED:
        _may_open(manifest, out, repository)
    began = datetime.now(UTC)
    attempt: dict[str, Any] = {
        "id": f"{began.isoformat()} {os.getpid()}",
        "phase": name,
        "state": "started",
        "started": began.isoformat(timespec="seconds"),
        "head": "hex:" + _git_out(repository, "rev-parse", "HEAD"),
        "code": code(),
        "manifest": identity(manifest),
        "keys": manifest["keys"][name],
        "machine": {"platform": platform.platform(), "python": platform.python_version(), "processors": os.cpu_count()},
    }
    _record(out, attempt)
    started = time.perf_counter()

    def keys(which: str) -> list[Key]:
        return [key for entry in manifest["keys"][which] for key in load_keys(_recorded(entry, repository), entry["repo"])]

    try:
        with ExitStack() as cleanup:
            attempt["outside_connections"] = cleanup.enter_context(loopback_only())
            stack = MapStack(manifest, repository, cleanup)
            desk = Desk(stack, {repo: manifest["sources"][repo]["revision"] for repo in REPOSITORIES}, cleanup)
            attempt |= {"trees": stack.trees, "service": identity_of(stack, manifest)}
            practice = keys("practice")  # as many as there are: their bytes are the recorded ones
            result = attempt["practice"] = desk.compare(practice, Counter(key.repo for key in practice))
            if unfit := _unfit(result):
                raise RuntimeError(f"the practice questions show that the two arms cannot be compared: {', '.join(unfit)}")
            if name == SEALED:
                if attempt["outside_connections"]:
                    raise RuntimeError("something here tried to reach another machine")
                for mark in _may_open(manifest, out, repository):
                    with mark.open("x", encoding="utf-8") as file:
                        file.write(f"{attempt['id']}\n")
                attempt["opened"] = datetime.now(UTC).isoformat(timespec="seconds")
                _record(out, attempt)
                result = desk.compare(keys(SEALED), dict.fromkeys(REPOSITORIES, WANTED))
            if attempt["outside_connections"]:
                result |= {"verdict": "INVALID", "missing": [*result["missing"], "a run that tried to reach no other machine"]}
            attempt |= {"state": "complete", "result": result, "service_after": identity_of(stack, manifest)}
    except BaseException as error:
        attempt |= {"state": "failed", "error": _redacted(error) if "opened" in attempt else f"{type(error).__name__}: {error}"}
        if "opened" in attempt:  # its words, or those of an error behind it, could hold a sealed question
            raise Refused(f"the run failed after the opening: {attempt['error']}") from None
        raise
    finally:
        attempt["seconds"] = round(time.perf_counter() - started, 1)
        _record(out, attempt)
    return result
