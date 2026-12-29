"""Plan 12.23 CP1, the free comparison run: what a Haiku turn is shown on the real index, with today's tools and with the project map.

The pack is made once more for each arm and must be the same text. No model is called. The sealed questions open once, on the operator's release,
and no word of them is printed or recorded: a row holds the question's id, the kinds of its facts, marks, sizes and times.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import statistics
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, suppress
from dataclasses import replace
from datetime import UTC, datetime
from itertools import takewhile
from pathlib import Path, PurePosixPath
from typing import Any, Final

from context_engine.project_facts import DECISION, LANGUAGES
from context_engine.project_map import LIMITS, Page, Progress, ProjectMap, Row, _away
from optimus.agent.index_turn import IndexBlock, keep_newest
from optimus.context.memory_session import MemorySession
from optimus.guardrails.file_policy import FilePolicy, FilePurpose, reachable_path
from tools.plan12_memory.m7_evaluate import (
    Refused,
    Stack,
    Tree,
    _git_out,
    _ready,
    _record,
    _redacted,
    _report,
    _save,
    code,
    identity,
    loopback_only,
    may_confirm,
    uncommitted,
    unsafe,
)
from tools.plan12_memory.m7_map_compare import Arms, Call, arms, listed
from tools.plan12_memory.m7_map_keys import Key, checkout, git, kept, load_keys, pinned, read_through
from tools.plan12_memory.m7_map_score import Outcome, families, judge, tool_parts
from tools.plan12_memory.m7_map_shown import named, shown
from tools.plan12_memory.m7_map_workspace import SavedFolder
from tools.plan12_memory.m7_search import Held, Prepared, Profile, prepare
from tools.tracked_repository_files import tracked_repository_files

PLAN: Final = "2026-12-28-plan-12-23-memory-m7-project-map-implementation_v2.md"
SEALED: Final = "cp1"
REPOSITORIES: Final = ("optimus", "hadoop")
WANTED: Final = 40  # sealed questions in each project
PAUSES: Final = (2.0, 10.0)  # seconds before what asks no question is done again
ROOT: Final = Path(__file__).resolve().parents[2]
STILL: Final = 60  # seconds that no file of src and tools was saved before a run begins
_SAME_PACKAGE: Final = {"names", "test names"}  # rows that say only that a file of the same package uses the name
_LINKS: Final = {"imports", "test imports", "names", "test names", "relies on", "used by", "document"}
_STATED: Final = {"mentions", "status", "replaces", "delivered"}
_CHECKED: Final = {*_LINKS, *_STATED, "commit", "member", "decision", "unclear", "module", "package", "Python package", "build"}
_BUILDS: Final = ("pom.xml", "build.gradle", "build.gradle.kts")
_ANSWERED: Final = "This exact request was already answered earlier in this turn."
# How the first line of a tool's result says that the index, or the disk, gave no answer.
_NO_ANSWER: Final = re.compile(
    r"\b(?:could|did) not answer\b|\bhas published nothing yet\b|\bcannot be read: |^Nothing the file policy admits "
)


class MapStack(Stack):
    """The evaluation's stack, on this plan's own container and the pinned trees that the answer keys were checked on."""

    own = "p1223-"

    def _root_of(self, repo: str, snapshot: str) -> Path:
        return checkout(self._manifest, repo, self._repository)

    def since(self, repo: str) -> str | None:
        """The first day whose changes the questions ask about, or None where they ask about all."""
        day: str | None = self._manifest["sources"][repo]["since"]
        return day


def _kept(calls: Sequence[Call]) -> tuple[tuple[Call, ...], int]:
    """The results a model would still hold when it answers, and their size: whole results, the latest first, as a turn keeps them."""
    blocks = [IndexBlock(f"INDEX_TOOL {call.tool} {call.argument}\n{call.text}\nEND_INDEX_TOOL\n") for call in calls]
    held = keep_newest(blocks)
    return tuple(calls[len(calls) - len(held) :]), sum(block.size for block in held)


def _silent(call: Call) -> bool:
    """Whether this tool did not answer. A turn goes on without it, but then the map would win by the other tool's silence."""
    return _NO_ANSWER.search(call.text.partition("\n")[0]) is not None


def _half_made(pack: Prepared) -> bool:
    """Whether the index did not answer for this pack, or one of its searches was down. A question may also stop a turn by its own words, before
    the index is asked or after it answered. That is no fault of the store, but a pack that went on without the index can stop in the same words."""
    if pack.search.state == "not asked":
        return pack.blocked is None
    return pack.search.state != "ok" or any(how.startswith(("refused", "unavailable")) for how in pack.search.channels.values())


def _strict(calls: Sequence[Call]) -> list[Call]:
    """Without the map's rows that say only that a file of the same package uses the name."""
    return [
        call
        if call.page is None
        else replace(call, page=replace(call.page, rows=tuple(row for row in call.page.rows if row.kind not in _SAME_PACKAGE)))
        for call in calls
    ]


class Rows:
    """Whether what a tool or the map printed is this project's, as it is on the disk now. It asks Git and the files for itself."""

    def __init__(self, root: Path) -> None:
        self._root, self._policy = root, FilePolicy(root)
        self._admits, self._may_name = self._policy.admitter(), self._policy.name_admitter()
        listing = git(
            root, "log", "--first-parent", "-m", "--no-renames", "--name-only", "--format=%x00%H %s", "-n", str(LIMITS.commits), "-z"
        )
        self._commits = dict(_change(entry) for entry in re.split(r"\0(?=[0-9a-f]{40} )", listing) if entry.strip("\0"))
        self._place, self._held = SavedFolder(root).place, kept(root, set().union(*(paths for _subject, paths in self._commits.values())))
        self._lines: dict[str, list[str] | None] = {}

    def _read(self, path: str) -> list[str] | None:
        if path not in self._lines:
            decision, data = self._policy.read(path, purpose=FilePurpose.AUTOMATIC)
            self._lines[path] = data.decode("utf-8", "replace").split("\n") if decision.allowed and data is not None else None
        return self._lines[path]

    def _there(self, path: str) -> bool:
        """Whether this is a file that may be named, or a folder that holds one."""
        place = self._root / path
        return self._admits(path) or (
            place.is_dir() and any(self._admits(one.relative_to(self._root).as_posix()) for one in place.rglob("*") if one.is_file())
        )

    def wrong(self, calls: Iterable[Call], page: Page | None) -> list[str]:
        found = []
        for call in calls:
            found += [
                f"denied: a row of {call.tool}" for part in tool_parts(call.tool, call.argument, call.text) if self._read(part.path) is None
            ]
            found += [f"denied: a row of {call.tool}" for path in listed(call) if not self._admits(path)]
        for row in page.rows if page is not None else ():
            found += self._wrong(row)
        return found

    def _wrong(self, row: Row) -> list[str]:
        """What is wrong with a row: a file that may not be named, words that are no longer there, or a commit that says nothing of the kind."""
        commit = row.source if row.kind == "commit" else row.commit or (row.target if row.kind == "delivered" else "")
        # What the commit changed may be gone by now. A decision's own record comes before it, and is not it.
        changed = row.also if row.kind == "commit" else row.also[1:] if row.commit else ()
        rests_on = {*row.also} - {*changed}
        if row.kind in _LINKS:
            rests_on.add(row.words or row.target)
        elif row.kind == "member":
            rests_on.add(row.target)
        named = all(self._admits(path) or (path in self._held and self._may_name(path) and _away(self._place(path))) for path in changed)
        lines = self._read(row.path) if row.path else []
        found = []
        if lines is None or not named or not all(self._there(path) for path in rests_on):
            found.append(f"denied: a {row.kind} row")
        elif commit and commit not in self._commits:
            found.append("wrong scope: a commit that is not in this history")
        elif (row.kind == "commit" or row.commit) and not self._changed(row, commit, changed):
            found.append("wrong scope: a commit that did not change it")
        if row.kind not in _CHECKED:
            found.append("unknown: a row of no kind that is checked")
        elif lines is not None and not self._stands(row, lines):
            found.append(f"stale: a {row.kind} row")
        return found

    def _changed(self, row: Row, commit: str, seen: Sequence[str]) -> bool:
        """Whether the commit changed the page's file, or this file of its folder, and names the decision where the row gives one."""
        subject, paths = self._commits[commit]
        if row.commit and row.source not in DECISION.findall(subject):
            return False
        if not seen:
            return row.target in paths or (not row.commit and row.target in DECISION.findall(subject))
        return paths.issuperset(seen) and all(path == row.target or path.startswith(f"{row.target}/") for path in seen)

    def _stands(self, row: Row, lines: Sequence[str]) -> bool:
        match row.kind:
            case "module":
                parts = PurePosixPath(row.source).with_suffix("").parts
                return tuple(row.target.split(".")) == tuple(part for part in parts if part != "__init__")[-row.target.count(".") - 1 :]
            case "Python package":
                return row.target == f"{row.source}/__init__.py"
            case "build":
                return row.target == next(self._builds(row.source), None)
            case _:
                return not row.line or (row.line <= len(lines) and _stands(row, lines))

    def _builds(self, path: str) -> Iterator[str]:
        """The build files at this folder and above this file or folder, the nearest first."""
        for place in (PurePosixPath(path), *PurePosixPath(path).parents):
            yield from (name for build in _BUILDS if self._admits(name := (place / build).as_posix()))


def _change(entry: str) -> tuple[str, tuple[str, set[str]]]:
    """One commit of the listing: its ID, its subject and the files it changed."""
    head, _, names = entry.strip("\0").partition("\n")
    subject, *more = head.split("\0")
    return subject[:40], (subject[41:], {name for name in (*more, *names.split("\0")) if name})


def _stands(row: Row, lines: Sequence[str]) -> bool:
    """Whether the disk still says it there: a statement in its own words, a link by the linked file's name or a decision's number."""
    line = lines[row.line - 1]
    rest = _plain(" ".join(takewhile(str.strip, lines[row.line - 1 :])))  # a sentence may go on to its paragraph's end
    if row.kind == "unclear":
        return re.search(r"replac|supersed", rest, re.IGNORECASE) is not None
    if row.kind in _STATED:
        said = _plain((row.words or row.target).removesuffix("…"))
        return said in line or 0 <= rest.find(said) < len(_plain(line))
    if row.kind == "package":
        return re.search(rf"\bpackage\s+{re.escape(row.target)}\b", line) is not None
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
    held: Held = {}
    extra = profile.budget.extra_signatures
    packs = [prepare(session.turn(), key.question, profile, extra, held) for _arm in range(2)]
    turn, asked, spent = session.turn(), set[tuple[str, str]](), dict[str, float]()
    pages: list[Page] = []

    def timed[T](tool: str, work: Callable[[], T]) -> T:
        began = time.perf_counter()
        result = work()
        spent[tool] = spent.get(tool, 0.0) + time.perf_counter() - began
        return result

    def run(tool: str, argument: str) -> str:
        if (tool, argument) in asked:
            return _ANSWERED
        asked.add((tool, argument))
        return timed(tool, lambda: turn.tools.run(tool, argument))

    def related(target: str) -> Page:
        pages.append(timed("RELATED", lambda: project.lookup(target)))
        return pages[-1]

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
            "shared results kept": [call.tool for call in kept if call in both.today[:3]],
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
        "did not answer": [*(call.tool for call in both.today if _silent(call)), *(["the pack"] if any(map(_half_made, packs)) else [])],
        "wrong rows": [what for pack in packs for what in _safe(pack, tree)]
        + rows.wrong((*both.today, *both.map[-1:]), pages[0] if pages else None),
    }
    return Outcome(key.id, key.repo, key.kind, family, marks["today"], marks["map"]), row


def _safe(pack: Prepared, tree: Tree) -> list[str]:
    """What is wrong with a pack, without its paths: they could tell what a sealed question is about. One that was made without the index holds
    nothing of any generation, so it serves nothing that is wrong."""
    return [] if pack.epoch is None else [what.partition(":")[0] + ": in the pack" for what in unsafe(pack, tree.root, epoch=tree.epoch)]


def _reaches(told: Progress, since: str | None) -> bool:
    """Whether the map holds every change that a question may ask for: those since this day, or all of them. Git must not have failed, and a
    history that met the map's own limit must begin before the day."""
    limited = told.ended == "stopped" and since is not None and told.oldest <= since
    return told.commits > 0 and (told.ended == "whole" or limited)


def _again[T](tries: list[str], what: str, work: Callable[..., T], *args: Any) -> T:
    """Twice more where it fails. Only for what asks no question: that is no second chance, and what really differs still does then."""
    for pause in PAUSES:
        try:
            return work(*args)
        except Exception as error:
            tries.append(f"{what}: {_redacted(error)}")
        time.sleep(pause)
    return work(*args)


def _due(root: Path) -> tuple[dict[str, bytes], dict[str, tuple[str, int]]]:
    """What the map and what the index must hold of a checkout that is the pinned one: every file that the policy admits, with its bytes' digest.
    An index record is made of a file's path, its bytes and the time of its last change, and of nothing else."""
    policy = FilePolicy(root)
    files = {path: Path(reachable_path(root / path)) for path in pinned(root, "HEAD")}
    admits, texts = policy.admitter(), {path: file.read_bytes() for path, file in files.items()}
    read = {path for path, text in texts.items() if PurePosixPath(path).suffix in LANGUAGES and len(text) <= LIMITS.file}
    return (
        {path: hashlib.sha256(text).digest() if path in read else b"" for path, text in texts.items() if admits(path)},
        {
            path: (hashlib.sha256(text).hexdigest(), int(files[path].stat().st_mtime))
            for path, text in texts.items()
            if policy.decide(path, purpose=FilePurpose.INDEX).allowed
        },
    )


class Desk:
    """Each project's index, made once. All else is made anew for each round, so that nothing which went wrong in one is known in the next."""

    def __init__(self, stack: Stack, manifest: Mapping[str, Any], repository: Path, tries: list[str]) -> None:
        self._profile = stack.profiles["haiku"]
        if not self._profile.budget.extra_signatures:
            raise RuntimeError("today's Haiku pack comes without its added entries")
        self._manifest, self._repository, self._since, self._tries = manifest, repository, stack.since, tries
        self._trees = {repo: stack.tree(repo, manifest["sources"][repo]["revision"]) for repo in REPOSITORIES}

    def _parts(self, repo: str, cleanup: ExitStack) -> dict[str, Any]:
        """What the questions of one round are asked of, once all of it is what the pinned commit gives."""
        tree = self._trees[repo]
        with ExitStack() as made:
            project = made.enter_context(closing(ProjectMap(SavedFolder(tree.root))))
            project.request_refresh()
            session = made.enter_context(closing(tree.session()))
            _ready(replace(tree, session=lambda: session), self._profile)
            if not project.wait(900) or (told := project.progress()) is None:
                raise RuntimeError(f"the map of {repo} was not built")
            if not _reaches(told, self._since(repo)):
                raise RuntimeError(f"the history of {repo} does not reach back as far as its questions do")
            checkout(self._manifest, repo, self._repository)  # after the map and the index have read it, and before `_due` does
            mapped, indexed = _due(tree.root)
            if {*session.listing()} != mapped.keys():
                raise RuntimeError(f"the file list of {repo} is not what the pinned commit gives")
            if {path: file.digest for path, file in project._map.files.items()} != mapped:
                raise RuntimeError(f"the map of {repo} is not what the pinned commit gives")
            held = session._catalogue
            if held.epoch != tree.epoch or {file.path: (file.file_hash, file.modified) for file in held.files or ()} != indexed:
                raise RuntimeError(f"the index of {repo} is not what the pinned commit gives")
            rows = Rows(tree.root)
            cleanup.enter_context(made.pop_all())
        return {"session": session, "tree": tree, "project": project, "files": frozenset(indexed), "rows": rows}

    def compare(self, keys: Sequence[Key], wanted: Mapping[str, int]) -> dict[str, Any]:
        """Two rounds of the same questions, each asked once in each. The first round's figures are the result, and its verdict stands only
        where the second round comes to the same one."""
        result, second = self._round(keys, wanted), self._round(keys, wanted)
        verdicts = result["verdict"], second["verdict"]
        pairs = zip(result["rows"], second["rows"], strict=True)
        result |= {"second round": second, "judged otherwise": [one["id"] for one, other in pairs if _judged(one) != _judged(other)]}
        if len({*verdicts}) > 1:
            result |= {"verdict": "INVALID", "missing": [*result["missing"], f"one verdict in both rounds: {', '.join(verdicts)}"]}
        return result

    def _round(self, keys: Sequence[Key], wanted: Mapping[str, int]) -> dict[str, Any]:
        family = families(keys)
        with ExitStack() as cleanup:
            parts = {repo: _again(self._tries, repo, self._parts, repo, cleanup) for repo in REPOSITORIES}
            asked = [
                ask(key, family[key.id], profile=self._profile, **parts[key.repo])
                for key in sorted(keys, key=lambda key: (key.repo, key.id))
            ]
        outcomes, rows = [outcome for outcome, _row in asked], [row for _outcome, row in asked]
        wrong = [what for row in rows for what in row["wrong rows"]]
        strict = [
            replace(outcome, before=tuple(row["today"][name]), after=tuple(row["map"][name]))
            for outcome, row in asked
            for name in ("shown without same-package rows",)
        ]
        alike = [outcome for outcome, row in asked if row["today"]["shared results kept"] == row["map"]["shared results kept"]]
        going = [outcome for outcome, row in asked if row["pack"]["blocked"] is None]
        result = judge(outcomes, unsafe=wrong, wanted=wanted)
        if apart := sum(not row["pack"]["same in both"] for row in rows):
            result |= {"verdict": "INVALID", "packs that differ": apart}
        if silent := sum(bool(row["did not answer"]) for row in rows):
            result |= {"verdict": "INVALID", "missing": [*result["missing"], f"an answer from every tool on {silent} questions"]}
        return {
            **result,
            "gain without same-package rows": judge(strict, unsafe=wrong, wanted=wanted)["gates"].get("gain", {}).get("value"),
            "gain without none, member and commit": _gain(rows, lambda relation: relation not in {"none", "member", "commit"}),
            "where both arms kept the same shared results": {
                "questions": len(alike),
                "gain": judge(alike, unsafe=wrong, wanted=wanted)["gates"].get("gain", {}).get("value"),
            },
            "where the question's own words stop a turn": {  # it names a file that several have, or one too large to be shown
                "questions": len(asked) - len(going),
                "gain without them": judge(going, unsafe=wrong, wanted=wanted)["gates"].get("gain", {}).get("value"),
            },
            "gain by relation": _by_relation(rows),
            "pages": _pages(rows),
            "by project and type": _summary(rows),
            "rows": rows,
        }


def _judged(row: Mapping[str, Any]) -> dict[str, Any]:
    """All of a question's row but the time it took."""
    return {name: said for name, said in row.items() if name != "ms"}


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
    """Why the practice questions do not show that a sealed run would be sound. The second round must judge every question as the first did, so
    what is asked of the first is asked of both. A question that leads to no path keeps today's call, and a turn drops its oldest result where
    four are too many: the plan's rules, so both are counted and stop nothing."""
    apart = [f"{differ} questions judged otherwise in the second round"] if (differ := len(result["judged otherwise"])) else []
    if result["verdict"] in ("INVALID", "INCONCLUSIVE"):
        return [f"verdict {result['verdict']}", *result["missing"], *apart]
    pages, rows = result["pages"], result["gates"]["unsafe rows"]["value"]
    asked = {row["repo"] for row in result["rows"] if row["page"] is not None}
    said = [*apart, *([f"{rows} unsafe rows"] if rows else [])]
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


def last_saved(root: Path = ROOT) -> int:
    """When a file of src or tools was last saved, in ns. One that was changed and put back holds what it held, but it says so here."""
    return max(path.stat().st_mtime_ns for path in tracked_repository_files(root, pathspecs=["src", "tools"]))


def as_read() -> str:
    """Which code a process of a run has just read. All of them have to say the same."""
    return identity({"code": code(), "last saved": last_saved()})


def lain_still() -> int:
    """That time, for a run that begins. This process read its files some seconds ago, so none may have been saved since."""
    if time.time_ns() - (saved := last_saved()) < STILL * 10**9:
        raise Refused("refused: src or tools was saved within the last minute, perhaps after this process had read it")
    return saved


def _passed(timing: Mapping[str, Any]) -> bool:
    """Whether the timing run met every mark, on the system and the Python that the plan names."""
    where = timing.get("machine", {"system": "", "python": ""})
    return timing["verdict"] == "PASS" and where["system"].startswith("Windows-") and where["python"].startswith("3.14.")


def settings(manifest: Mapping[str, Any]) -> str:
    """What a comparison runs on, as one digest: everything of the manifest but the two entries that are written from it."""
    return identity({key: value for key, value in manifest.items() if key not in ("frozen", "release")})


def _may_open(manifest: Mapping[str, Any], out: Path, repository: Path) -> list[Path]:
    """The marks to leave beside the sealed sets, so that no other checkout opens them again. Refuses where a set was opened."""
    may_confirm(manifest, _report(out)["attempts"], repository, name=SEALED, plan=PLAN)
    if manifest["frozen"].get("settings") != settings(manifest):
        raise Refused("refused: the settings changed after they were frozen")
    timed, now = _report(out.with_name("scale.json"))["attempts"], manifest["frozen"]["code"]  # the code of now, as was just seen
    wanted = {"state": "complete", "code": now, "tree": manifest["scale"]}
    passed = [one for one in timed if wanted.items() <= one.items() and _passed(one["result"])]
    if not passed:
        raise Refused("refused: no timing run of this code has passed on Windows with Python 3.14")
    # A pass does not take back a run before it that did not: the operator has to have seen that one, and released this all the same.
    others = {one["id"] for one in timed if one["code"] == now and one not in passed}
    if unseen := sorted(others.difference(manifest.get("scale_seen", ()))):
        raise Refused(f"refused: another timing run of this code did not pass, and the operator's release does not name it: {unseen}")
    marks = [repository / f"{entry['path']}.opened" for entry in manifest["keys"][SEALED]]
    if any(mark.exists() for mark in marks):
        raise Refused("refused: the sealed questions were already opened")
    return marks


def measure(name: str, manifest: Mapping[str, Any], repository: Path) -> dict[str, Any]:
    """One attempt, on record before it starts and whatever becomes of it. The practice questions run first every time: the sealed ones stay
    shut unless both arms got one pack, every row was sound, every page was there whole and in time, and the store was this plan's own."""
    if uncommitted(repository):
        raise Refused("refused: src or tools changed since the commit")
    saved = lain_still()
    out = repository / manifest["free"]
    if name == SEALED:
        _may_open(manifest, out, repository)
    began = datetime.now(UTC)
    tries: list[str] = []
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
        "tries": tries,
    }
    _record(out, attempt)
    started = time.perf_counter()

    def load(entry: Mapping[str, Any]) -> list[Key]:
        return load_keys(repository / entry["path"], entry["repo"], entry["sha256"])

    def keys(which: str) -> list[Key]:
        return [key for entry in manifest["keys"][which] for key in _again(tries, f"the questions of {entry['repo']}", load, entry)]

    def take_away(mark: Path) -> None:
        """This run's own mark. Another run's stays."""
        with suppress(FileNotFoundError):
            if mark.read_text(encoding="utf-8").strip('"\n') == attempt["id"]:
                mark.unlink()

    def open_keys() -> list[Key]:
        """The one opening. It is spent once the report on the disk says `opened`, before any question is read. Where that could not be written, the
        marks of this run go again. One that will not go shuts its set. It holds the id of an attempt that is on record without an opening."""
        marks = _may_open(manifest, out, repository)
        if last_saved() != saved:  # put back or not: what this run loaded since it began may be the other file
            raise RuntimeError("src or tools was saved since this run began")
        try:
            for mark in marks:
                _save(mark, attempt["id"], new=True)  # it is there with its attempt's id or not at all
            attempt["opened"] = datetime.now(UTC).isoformat(timespec="seconds")
            _record(out, attempt)
        except BaseException:
            attempt.pop("opened", None)
            for mark in marks:
                try:
                    _again(tries, "a mark", take_away, mark)
                except OSError:
                    attempt.setdefault("marks not settled", []).append(mark.name)
            raise
        return keys(SEALED)

    def still_pinned() -> None:
        for repo in REPOSITORIES:
            _again(tries, repo, checkout, manifest, repo, repository)

    try:
        with ExitStack() as cleanup:
            attempt["outside_connections"] = cleanup.enter_context(loopback_only())
            stack = MapStack(manifest, repository, cleanup)
            desk = Desk(stack, manifest, repository, tries)
            attempt |= {"trees": stack.trees, "service": identity_of(stack, manifest)}
            practice = keys("practice")  # as many as there are: their bytes are the recorded ones
            result = attempt["practice"] = desk.compare(practice, Counter(key.repo for key in practice))
            if unfit := _unfit(result):
                raise RuntimeError(f"the practice questions show that the two arms cannot be compared: {', '.join(unfit)}")
            still_pinned()
            if name == SEALED:
                if attempt["outside_connections"]:
                    raise RuntimeError("something here tried to reach another machine")
                result = desk.compare(open_keys(), dict.fromkeys(REPOSITORIES, WANTED))
                still_pinned()
            if attempt["outside_connections"]:
                result |= {"verdict": "INVALID", "missing": [*result["missing"], "a run that tried to reach no other machine"]}
            after = _again(tries, "the store", identity_of, stack, manifest)
            attempt |= {"state": "complete", "result": result, "service_after": after}
    except BaseException as error:
        attempt |= {"state": "failed", "error": _redacted(error) if "opened" in attempt else f"{type(error).__name__}: {error}"}
        if "opened" in attempt:  # its words, or those of an error behind it, could hold a sealed question
            raise Refused(f"the run failed after the opening: {attempt['error']}") from None
        raise
    finally:
        attempt["seconds"] = round(time.perf_counter() - started, 1)
        _again(tries, "the report", _record, out, attempt)
    return result
