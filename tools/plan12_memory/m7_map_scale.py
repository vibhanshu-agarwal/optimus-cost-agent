"""Plan 12.23 CP1, the scale run: the project map on all of Hadoop.

Two fresh processes go through one schedule, the first with the map and the second without it, so that what the map adds to the peak of memory can
be told apart. A page is held against a plain scan of the import lines that shares no code with the map. The tree it edits is its own checkout.
"""

from __future__ import annotations

import asyncio
import ctypes
import gc
import hashlib
import importlib.metadata
import json
import math
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
import traceback
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import accumulate, chain, cycle, product
from pathlib import Path, PurePosixPath
from typing import Any, Final, NamedTuple

from context_engine.code_index import parse_file
from context_engine.project_facts import IMPORT, read_facts
from context_engine.project_map import (
    _RACE,
    LIMITS,
    THREAD,
    Page,
    Progress,
    ProjectMap,
    _Folder,
    _History,
    _Map,
    _Stopped,
    git_command,
    history_arguments,
)
from tools.plan12_memory.m5b_measure import _Memory
from tools.plan12_memory.m7_evaluate import nearest_rank
from tools.plan12_memory.m7_map_keys import _sparse, altered, lot, staged
from tools.plan12_memory.m7_map_workspace import SavedFolder
from tools.plan12_memory.probes import run_command

# All times are held against their marks as whole nanoseconds: the difference of two that are fractions can miss a mark that it met.
SECOND: Final = 1_000_000_000
TICK: Final = 5_000_000


def peak_commit(process: int | None = None) -> int | None:
    """The most memory a process ever had committed, in bytes, this one's by default. The kernel keeps it, so it is read once, at the end;
    None where there is no Windows to ask."""
    if sys.platform != "win32":
        return None
    counters = _Memory()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    if not kernel.K32GetProcessMemoryInfo(process or kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(counters.peak_pagefile)


def _peak(process: int | None = None) -> dict[str, Any]:
    """That peak, for the report. Where it cannot be read there is no verdict, but all else that the process did stays."""
    try:
        return {"peak_commit_bytes": peak_commit(process)}
    except OSError as exc:
        return {"peak_commit_bytes": None, "peak not read": f"{type(exc).__name__}: {exc}"}


def loop_delays(work: Callable[[], object], waits: list[tuple[int, int]]) -> None:
    """Adds when an event loop was to wake from each 5 ms sleep while this ran on another thread, and when it did, also where the work broke
    off."""

    async def watch() -> None:
        loop = asyncio.get_running_loop()
        running = asyncio.ensure_future(asyncio.to_thread(work))
        now = time.monotonic_ns()
        while not running.done():
            due, woken = now + TICK, loop.create_future()  # from the last wake on, so that no pause falls between two waits
            loop.call_at(due / SECOND, woken.set_result, None)
            await woken
            now = max(due, time.monotonic_ns())  # a loop takes what is due by the next tick of its clock
            waits.append((due, now))
        await running

    asyncio.run(watch())


@contextmanager
def parsing(files: Sequence[Path]) -> Iterator[Callable[[], int]]:
    """A second thread that parses these files round and round, as the search index build would; how many it has done. Where it broke off,
    what was measured beside it has no result."""
    contents = [(path.name, path.read_bytes()) for path in files]
    stop, done = threading.Event(), [0]

    def run() -> None:
        for name, data in cycle(contents):
            if stop.is_set():
                return
            parse_file(name, data)
            done[0] += 1

    with ThreadPoolExecutor(1, thread_name_prefix="stand-in-parser") as pool:
        parser = pool.submit(run)
        try:
            yield lambda: done[0]
        finally:
            stop.set()
        parser.result()


# --- the schedule ---------------------------------------------------------------------------------------------------------------------------

CHANGES: Final = ("save", "add importer", "rename")
LOOKUPS: Final = 100
STAND_IN: Final = 400  # files the second parsing thread goes round
CLOSING: Final = 60.0  # seconds that each thread of a closed map has to end, once its checks have ended
HISTORY: Final = 300.0  # seconds that Git's history command is given
TRIES: Final = 5  # scans after a change, each with a look at the page that has to show it
_PACKAGE: Final = re.compile(rb"^package\s+([\w.]+)\s*;.*$", re.MULTILINE)
_IMPORT: Final = re.compile(rb"^import\s+([\w.]+)\s*;", re.MULTILINE)


class Corpus:
    """What a plain scan of the import lines says. It reads the files only when `scan` is called, so that the first start of a map finds them
    as the last program left them."""

    def __init__(self, workspace: SavedFolder) -> None:
        self._workspace, self.lines = workspace, 0
        rules = workspace.reader()
        names, unlisted = rules.names(lambda: None)
        # What lies under an ignore file that could not be read is left out without a word.
        if unlisted or None in rules._policy._ignore_files.values():
            raise OSError("a part of the project could not be listed")
        self.files = frozenset(names)
        self.java = sorted((path for path in names if path.endswith(".java")), key=lot)
        self.package: dict[str, str] = {}
        self.types: dict[str, str] = {}
        self.importers: dict[str, list[str]] = {}

    def scan(self) -> None:
        rules = self._workspace.reader()
        found: dict[str, tuple[str, set[str]]] = {}
        for path in sorted(self.java):
            data = rules.read(path, LIMITS.file)
            if data is None:  # without it another file could pass for the one that a page has to show
                raise OSError(f"{path} could not be read")
            if data:
                self.lines += data.count(b"\n")
                package = _PACKAGE.search(data)
                found[path] = (package[1].decode() if package else "", {name.decode() for name in _IMPORT.findall(data)})
        owners: dict[str, list[str]] = {}
        for path, (package, _imports) in found.items():
            owners.setdefault(f"{package}.{PurePosixPath(path).stem}", []).append(path)
        back: dict[str, list[str]] = {}
        for path in sorted(found):
            for name in found[path][1]:
                if len(owned := owners.get(name, [])) == 1 and owned[0] != path:
                    back.setdefault(owned[0], []).append(path)
        self.package = {path: package for path, (package, _imports) in found.items()}
        self.types = {paths[0]: name for name, paths in owners.items() if len(paths) == 1}
        self.importers = {path: back[path] for path in sorted(back, key=lot)}

    def place(self, path: str) -> Path:
        return Path(self._workspace.place(path))

    def expected(self, target: str) -> str:
        """The first importer in path order, a test only where there is no other: a page shows the first row of each of its groups."""
        some = self.importers[target]
        return next((path for path in some if not _is_test(path)), some[0])

    def changes(self, kind: str) -> Iterator[tuple[str, str]]:
        """A file to change and a type of another package. Few files import the type, so its page has room for one more."""
        targets = [path for path, some in self.importers.items() if len(some) <= 3 and not _is_test(path)]
        if kind == "rename":
            yield from ((self.expected(target), target) for target in targets if not _is_test(self.expected(target)))
        files = [path for path in self.java if not _is_test(path) and self.package.get(path)]
        yield from (
            (file, target)
            for file, target in zip(files, reversed(targets), strict=False)
            if file not in self.importers[target] and self.package[file] != self.package[target]
        )


def _is_test(path: str) -> bool:
    return "/src/test/" in path or PurePosixPath(path).stem.startswith("Test") or PurePosixPath(path).stem.endswith("Test")


def change(corpus: Corpus, kind: str, file: str, target: str) -> tuple[str, bytes, str, Callable[[], object]]:
    """Makes one change on the disk: the file that should now be shown importing the target and what was to be in it, the one that no longer
    may, and the way back."""
    place = corpus.place(file)
    before = place.read_bytes()
    if kind == "rename":
        new = f"{PurePosixPath(file).parent}/MapScaleRenamed.java"
        place.rename(corpus.place(new))
        return new, before, file, lambda: corpus.place(new).rename(place)
    package = _PACKAGE.search(before)
    assert package is not None
    line = f"\nimport {corpus.types[target]};".encode()
    if kind == "save":
        data = before[: package.end()] + line + before[package.end() :]
        place.write_bytes(data)
        return file, data, "", lambda: place.write_bytes(before)
    new, data = f"{PurePosixPath(file).parent}/MapScaleAdded.java", package[0] + line + b"\nclass MapScaleAdded {}\n"
    corpus.place(new).write_bytes(data)
    return new, data, "", corpus.place(new).unlink


def _holds(made: _Map, shown: str, data: bytes, gone: str, target: str) -> bool:
    """Whether this map holds the change: that file with these bytes and its import of the target, and the other one no longer."""
    file = made.files.get(shown)
    imports = any((row.kind, row.source) == (IMPORT, shown) for row in made.links.back.get(target, ()))
    return imports and file is not None and file.digest == hashlib.sha256(data).digest() and gone not in made.files


def _shows(page: Page, source: str, target: str) -> bool:
    return any((row.source, row.target) == (source, target) and row.kind in {"imports", "test imports"} for row in page.rows)


class Published(NamedTuple):
    """A map that a scan put in use, the time right before that and right after it, and how many files the stand-in began and ended since the
    scan began."""

    map: _Map
    before: int
    after: int
    parsed: int


def _usable(history: _History | None) -> bool:
    """Whether this is the history that the plan waits for: all of it, or cut by a limit of the map, which it then says. One without any commit
    counts only where the folder is in no repository."""
    return history is not None and history.ended in {"whole", "stopped"} and bool(history.commits or not history.head)


@dataclass
class Ran:
    """One scan, by an event loop's clock. It began between the first two of these, when it was asked for and when it was first seen at work, and
    ended between the last two: right before and right after its last map was there, or, where it failed, when it was last seen at work and
    when it was seen to have failed."""

    asked: float
    began: float = math.inf
    least: float = -math.inf
    most: float = math.inf


class Asked(threading.Event):
    """What a scan asks all the time, whether it is to stop. So it is seen at work."""

    def __init__(self, ran: Sequence[Ran]) -> None:
        super().__init__()
        self._ran = ran

    def is_set(self) -> bool:
        if threading.current_thread().name == THREAD and self._ran and (one := self._ran[-1]).most == math.inf:
            one.least = time.monotonic_ns()
            one.began = min(one.began, one.least)
        return super().is_set()


class Scans(ProjectMap):
    """The map, which of its scans runs right now, 0 for none, and what became of those that ran: the map that each left, with whether the scan
    went on to its end and from when on it took a folder's change for too fresh, and what the others failed with. By `wait` one seems to run a
    moment longer than it does."""

    running = 0
    begun = 0
    _fresh = 0
    _parsed = 0  # by the stand-in, when the scan began
    _asked = 0  # when the first of the scans was asked for that its thread is now at work for
    _left = 0, 0  # right before and right after the last map was there

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.made: list[tuple[_Map, bool, int]] = []
        self.published: list[Published] = []
        self.ran: list[Ran] = []
        self._stop = Asked(self.ran)
        self.failed: list[str] = []
        self.rounds: Callable[[], int] = lambda: 0

    def request_refresh(self) -> None:
        if self._idle.is_set():
            self._asked = time.monotonic_ns()
        super().request_refresh()

    def __setattr__(self, name: str, value: Any) -> None:
        """The scan publishes a map by this one assignment, on its own thread. No pause of another thread can move these stamps."""
        if name != "_map" or value is None:
            super().__setattr__(name, value)
            return
        parsed = max(0, self.rounds() - self._parsed - 1)  # one of them may have been begun before the scan
        before = time.monotonic_ns()
        super().__setattr__(name, value)
        self._left = before, time.monotonic_ns()
        self.published.append(Published(value, *self._left, parsed))

    def _scan(self) -> None:
        self.begun += 1
        self.running = self.begun
        self._parsed = self.rounds()
        before, whole = self._map, False
        self.ran.append(Ran(self._asked))
        try:
            super()._scan()
            whole = not self._stop.is_set()
        except _Stopped:
            raise  # the map was closed
        except Exception as exc:
            self.failed.append(type(exc).__name__)
            raise
        finally:
            seen, now = self.ran[-1], time.monotonic_ns()
            seen.least, seen.most = self._left if whole else (seen.least, now)  # without a fault nothing follows its last map
            # A scan sets the map twice, the second time with no more than the history, the deleted paths and the deliveries put in.
            if self._map is not None and self._map is not before:
                self.made.append((self._map, whole, self._fresh))
            self.running = 0

    def _folder(self, path: str, admitted: Collection[str], began: int) -> _Folder:
        self._fresh = began
        return super()._folder(path, admitted, began)


_LATE: Final = frozenset({"//history", "//gone", "//delivered"})  # a map can be without them, and then another mark judges the scan


def _mark(what: object) -> bytes:
    return hashlib.blake2b(repr(what).encode("utf-8", "surrogatepass"), digest_size=8).digest()


def _taken(made: _Map, whole: bool) -> dict[str, bytes]:
    """A mark of each thing that a map took from the disk or from Git, but for the times: by file, by folder with a slash behind, and by part
    with two before. All else in it is worked out from these. A folder with no time of its own is listed again by each lookup."""
    said: dict[str, object] = {path: (one.size, one.digest, one.facts) for path, one in made.files.items()}
    said |= {f"{path}/": (one.changed < 0, sorted(one.names)) for path, one in made.folders.items()}
    said["//counts"] = made.head, made.missed, sorted(made.unread), made.unlisted
    if (history := made.history) is not None and (history.ended == "whole" or len(history.commits) == LIMITS.commits):
        said |= {"//history": history, "//gone": sorted(made.gone.items())}  # one that its time cut is as long as the machine was fast
    if whole:
        said["//delivered"] = sorted(made.delivered.items())
    return {name: _mark(what) for name, what in said.items()}


def _undone(
    made: _Map, found: dict[str, bytes], known: Mapping[str, bytes], shown: str, data: bytes, gone: str, moving: bool
) -> dict[str, bytes]:
    """The marks of a map as they are without the change on the disk, where the map holds that change to the byte. Where it holds less of it,
    or the state from before, that file has a mark that no other map has. The folder was moving if it changed just before the scan: only then
    does the map hold what it shares of it, and no more."""
    found = {**found}
    if found.pop(shown, None) != _mark((len(data), hashlib.sha256(data).digest(), read_facts(shown, data))):
        found[shown] = b""
    elif shown in known:
        found[shown] = known[shown]
    if gone:
        found[gone] = b"" if gone in found else known[gone]
    above, _, name = shown.rpartition("/")
    if shown not in known and (one := made.folders.get(above)) is not None:
        within = {path.removeprefix(f"{above}/").split("/")[0] for path in made.files if path.startswith(f"{above}/")}
        if one.changed >= 0:
            found[f"{above}/"] = _mark((False, sorted(one.names ^ {name, *([PurePosixPath(gone).name] if gone else [])})))
        elif moving and one.names == within:
            found[f"{above}/"] = known[f"{above}/"]
    return found


class Wakes:
    """How late the wakes beside some scans were, at least and at most, over every course of the scans that their stamps leave open. A course
    says when each one began, from when it was asked for to when it was first seen at work, and when it ended; none begins before the one before
    it has ended. A wake that was due while one ran is one of the scan's, late by what lay in a scan at least and by all of it at most."""

    def __init__(self) -> None:
        self._sure: list[tuple[float, float]] = []  # those due in a scan that no course tells anything else of
        self._open: list[list[tuple[float, dict[tuple[int, int], float]]]] = []  # of the others, by step

    def add(self, waits: Sequence[tuple[int, int]], ran: Sequence[Ran]) -> None:
        """The waits of one loop, by when each was due and over. Before each scan, in each and after the last is a turn, so a scan has an odd
        one. What a wait can have lain in is told by the turns in which it was due and over. A scan that it was due in ended after that, by a
        nanosecond at least."""
        first = [*accumulate([-math.inf, *(at for one in ran for at in (one.asked, one.least)), math.inf], max)]
        last = [*accumulate([math.inf, *(at for one in reversed(ran) for at in (one.most, one.began)), -math.inf], min)][::-1]

        def turns(at: float) -> list[int]:
            return [turn for turn in range(len(first) - 1) if first[turn] <= at < last[turn + 1]]

        some = []
        for due, over in waits:
            ways = {
                (p, q): sum(
                    max(int(turn == p < q), (over if turn == q else first[turn + 1]) - (due if turn == p else last[turn]))
                    for turn in range(p | 1, q + 1, 2)
                )
                for p, q in product(turns(due), turns(over))
                if p <= q
            }
            if len(ways) == 1 and all(p % 2 for p, _q in ways):
                self._sure.append((*ways.values(), over - due))
            elif any(p % 2 or p < q for p, q in ways):
                some.append((over - due, ways))
        self._open.append(some)

    def _p99(self, end: int) -> float:
        """The first value that no more than one wake in a hundred is later than, by the course that makes it least, or most."""
        pick = (min, max)[end]

        def holds(value: float) -> bool:
            score = sum(100 * (one[end] > value) - 1 for one in self._sure)
            for some in self._open:
                best = {0: 0}  # by the turn in which the wait before was over
                for whole, ways in some:
                    after: dict[int, int] = {}
                    for (p, q), inside in ways.items():
                        own = p % 2 * (100 * ((inside, whole)[end] > value) - 1)
                        had = pick(before for turn, before in best.items() if turn <= p) + own
                        after[q] = pick(had, after.get(q, had))
                    best = after
                score += pick(best.values())
            return score <= 0

        others = (late for whole, ways in chain.from_iterable(self._open) for late in (whole, *ways.values()))
        values = sorted({*chain.from_iterable(self._sure), *others})
        return values[bisect_left(values, True, key=holds)]

    def told(self) -> dict[str, dict[str, Any]]:
        groups: dict[str, list[tuple[float, float]]] = {"in_scans": [*self._sure], "at_an_edge": [], "before_a_scan": []}
        for whole, ways in chain.from_iterable(self._open):
            due = {p % 2 for p, _q in ways}
            groups["in_scans" if due == {1} else "at_an_edge" if 1 in due else "before_a_scan"].append((min(ways.values()), whole))
        return {
            name: {"wakes": len(some), "worst_ms": [_ms(max(end)) for end in zip(*some, strict=True)]}
            | ({"p99_ms": [_ms(self._p99(end)) for end in (0, 1)]} if name == "in_scans" else {})
            for name, some in groups.items()
            if some
        }


class Schedule:
    """The steps of the run. Without a map each one takes as long as the stand-in needs to go round its files once."""

    def __init__(self, workspace: SavedFolder, corpus: Corpus, *, with_map: bool) -> None:
        self._workspace, self._corpus, self._with_map = workspace, corpus, with_map
        self._rounds: Callable[[], int] = lambda: 0
        self._map: Scans | None = None
        self._targets = cycle(corpus.java[:LOOKUPS])
        self._first: dict[str, bytes] = {}  # what the first start took in
        self.taken_in: dict[str, int] = {}
        self.failed: list[str] = []  # what each scan that failed did so with
        self.wrong: list[str] = []  # what ended the run
        self.starts: list[dict[str, Any]] = []
        self.refreshes: list[dict[str, Any]] = []
        self.series: dict[str, dict[str, Any]] = {"warm": {}, "warm_beside_the_stand_in": {}}
        self.busy: list[tuple[int, Page, bool]] = []  # lookups beside the scans, and whether one ran and a page came
        self.wakes = {"start": Wakes(), "refresh": Wakes()}
        self.slowest = 0  # of all lookups

    def lookup(self, target: str) -> tuple[int, Page]:
        assert self._map is not None
        began = time.perf_counter_ns()
        try:
            page = self._map.lookup(target)
        finally:
            took = time.perf_counter_ns() - began
            self.slowest = max(self.slowest, took)
        return took, page

    def _look(self) -> Page:
        """The next of the fixed targets, asked for while a scan runs. It counts as such only if the same one ran before and after it."""
        assert self._map is not None
        before = self._map.running
        took, page = self.lookup(next(self._targets))
        self.busy.append((took, page, 0 < before == self._map.running and page.state == "ready"))
        return page

    def _close(self) -> None:
        """Waits for all that the map began: a late look at HEAD still says which commit it saw, and a late read still takes memory."""
        if self._map is None:
            return
        self._map.close()
        self._map._pool.shutdown()

        def left() -> list[threading.Thread]:
            some = [one for one in threading.enumerate() if one.name.startswith(THREAD) or isinstance(one, threading.Timer)]  # Git's timers
            return [one for one in some if not one.name.startswith(f"{THREAD}-check")]

        while some := left():  # looked for again after each: a scan can begin a read while it is waited for
            some[0].join(CLOSING)
            if some[0].is_alive():
                raise TimeoutError(f"{some[0].name} ran on after its map was closed")

    def _check(self, shown: str = "", data: bytes = b"", gone: str = "", moved: int = 0) -> None:
        """Holds each map that a scan has left since the last look against the first start's, off the clock. It took in the same of the project
        and of Git, but for the change that is on the disk, by which its folder moved at that time, and the files are those of the plain list.
        Where one took in something else, for whatever reason, its time is not the project's. A scan that left no map is only too slow."""
        while self._map is not None and self._map.made:
            made, whole, fresh = self._map.made.pop(0)
            found = _taken(made, whole)
            if shown and not self._first:
                continue  # no start left a map, which is a miss, and this one is no measure for the others
            known = self._first or found
            if "//gone" in found:
                self.taken_in = self.taken_in or {"files": len(made.files), "folders": len(made.folders), "gone": len(made.gone)}
            found = _undone(made, found, known, shown, data, gone, moved >= fresh) if shown else found
            wrong = (known.keys() ^ found.keys()) - _LATE | {name for name in known.keys() & found.keys() if known[name] != found[name]}
            wrong |= {name for name in found if not name.endswith("/") and not name.startswith("//")} ^ self._corpus.files
            if wrong:
                some = sorted(wrong, key=lambda name: (name.endswith("/"), name))[:5]
                raise OSError(f"a map that was measured took in something else of {len(wrong)} parts of the project, such as {some}")
            self._first = {**found, **known}
        if self._map is not None:
            self._map.published.clear()  # they would keep maps in memory that nothing uses any more

    def _while(self, what: str, said: dict[str, Any], work: Callable[[], None]) -> None:
        """Runs the work beside an event loop and the stand-in; without a map, until the stand-in has parsed all of its files once more."""
        until = self._rounds() + STAND_IN
        before = sum(one.most < math.inf for one in self._map.ran) if self._map is not None else 0  # they are none of this step's

        def idle() -> None:
            while self._rounds() < until:
                time.sleep(TICK / SECOND)

        waits: list[tuple[int, int]] = []
        try:
            loop_delays(work if self._with_map else idle, waits)
        finally:
            ran = self._map.ran[before:] if self._map is not None else []
            if not self._with_map:
                ran = [Ran(-math.inf, -math.inf, math.inf)]
            self.wakes[what].add(waits, ran)
            said["wakes"] = min((sum(one.began <= due < one.least for due, _woken in waits) for one in ran), default=0)

    def _time(self, said: dict[str, Any], what: str, began: int, asked: list[int], holds: Callable[[_Map], bool]) -> None:
        """How long it took to the first map that holds this, at least and at most: from after the map was first asked, and from before the step
        began. A pause of any thread but the map's own can only widen that. Where none has come it takes longer than any scan was seen at
        work, and nobody knows how long at most."""
        if self._map is None or not asked:
            return
        if (found := next((one for one in self._map.published if holds(one.map)), None)) is None:
            said[what] = [max([0, *(one.least - asked[0] for one in self._map.ran)]) / SECOND, None]
        else:
            said[what] = [max(0, found.before - asked[0]) / SECOND, (found.after - began) / SECOND]
            said.setdefault("parsed", found.parsed)

    def start(self) -> dict[str, Any]:
        """One start with an empty map memory."""
        said: dict[str, Any] = {}
        self._close()
        self._map = None
        gc.collect()
        began, asked = time.monotonic_ns(), list[int]()

        def work() -> None:
            self._map = Scans(self._workspace)
            self._map.failed, self._map.rounds = self.failed, lambda: self._rounds()  # the changes have a stand-in of their own
            self._map.request_refresh()
            asked.append(time.monotonic_ns())
            said["state"] = "ready"
            while self._map.progress() is None:
                if (page := self._look()).state == "unavailable":
                    said["state"] = page.state
                    break
                time.sleep(0.25)
            while not self._map.wait(1.0):
                self._look()
            told = self._map.progress() or Progress("")
            said.update(commits=told.commits, ended=told.ended, history=told.reach)

        self.starts.append(said)
        try:
            self._while("start", said, work)
        finally:
            self._time(said, "source_s", began, asked, lambda _made: True)
            self._time(said, "history_s", began, asked, lambda made: _usable(made.history))
        self._check()
        return said

    def change(self, kind: str, file: str, target: str) -> dict[str, Any]:
        """One change, from just before it is made to the first map that holds it, and whether a page then shows it."""
        said: dict[str, Any] = {"kind": kind, "file": file, "target": target, "looks": 0, "lookup_ms": 0.0}
        if self._map is not None and self._map._clock() - (self._map._ended or 0.0) > LIMITS.age_seconds / 2:
            self._settle()  # a lookup beside the change would ask for a scan of its own
            self._check()
        self.refreshes.append(said)
        began, asked = time.monotonic_ns(), list[int]()
        shown, data, gone, back = change(self._corpus, kind, file, target)

        def work() -> None:
            assert self._map is not None
            page = Page("", "")
            for _ in range(TRIES):
                self._map.request_refresh()
                asked.append(time.monotonic_ns())
                while not self._map.wait(1.0):
                    self._look()
                took, page = self.lookup(target)
                said.update(looks=said["looks"] + 1, lookup_ms=max(said["lookup_ms"], _ms(took)))
                if _shows(page, shown, target) and not (gone and _shows(page, gone, target)):
                    break
            else:
                said["not_shown"] = {"state": page.state, "rows": [row[:3] for row in page.rows]}
            if not self._map.wait(CLOSING):  # a lookup asks for a scan too, and that one would see half of the undoing
                raise TimeoutError("a scan ran on after the change that it was to show")

        try:
            try:
                self._while("refresh", said, work)
            finally:
                self._time(said, "published_s", began, asked, lambda made: _holds(made, shown, data, gone, target))
            moved = os.stat(self._corpus.place(shown).parent).st_mtime_ns
        finally:
            back()
        self._check(shown, data, gone, moved)
        time.sleep(2 * _RACE / 1e9)  # so that the next scan finds no folder that changed just before it
        return said

    def _settle(self) -> None:
        """One scan off the clock, for what the last undoing left. A failed one ends too, and leaves the map from before it: only one that
        published leaves no reason behind. Without it the next step would not be what it is said to be, and that is no miss."""
        assert self._map is not None
        self._map.request_refresh()
        if not self._map.wait(LIMITS.refresh_seconds) or self._map._refused:
            raise RuntimeError(f"the scan before the next step did not end well: {self._map._refused or 'it still runs'}")

    def warm(self, name: str = "warm") -> dict[str, Any]:
        """The fixed lookups, one after another, with no scan running."""
        assert self._map is not None
        self._settle()
        scans = self._map.begun
        targets = list(self._corpus.importers)[:LOOKUPS]
        asked = [(target, *self.lookup(target)) for target in targets]
        missing = [target for target, _took, page in asked if not _shows(page, self._corpus.expected(target), target)]
        took = [one for _target, one, _page in asked]
        self.series[name] = said = {
            "lookups": len(asked),
            "p50_ms": _ms(statistics.median(took)),
            "p95_ms": _ms(nearest_rank(took, 0.95)),
            "worst_ms": _ms(max(took)),
            "with_expected": len(asked) - len(missing),
            "missing": missing,
            "late": sum(page.late for _target, _took, page in asked),
        }
        self._check()
        if self._map.begun != scans:  # a lookup asks for one where the map is old
            raise RuntimeError("a scan began among the warm lookups")
        return said

    def _steps(self, repeats: int) -> Iterator[None]:
        files = [self._corpus.place(path) for path in self._corpus.java[:STAND_IN]]
        with parsing(files) as self._rounds:
            for _ in range(repeats):
                yield self.start()
        self._corpus.scan()
        with parsing(files) as self._rounds:
            for kind in CHANGES:
                pairs = self._corpus.changes(kind)
                for _ in range(repeats):
                    yield self.change(kind, *next(pairs))
            if self._with_map:
                yield self.warm("warm_beside_the_stand_in")
        if self._with_map:
            yield self.warm()
            self._close()

    def run(self, repeats: int) -> dict[str, Any]:
        """All steps, and what they measured. Whatever goes wrong ends them and is told beside what was measured by then. The figures are written
        after each step too, for a process that does not come to its end."""
        try:
            for _ in self._steps(repeats):
                print(json.dumps(self.told()), flush=True)
        except Exception as exc:
            traceback.print_exc()
            self.wrong.append(f"{type(exc).__name__}: {exc}")
        return self.told()

    def told(self) -> dict[str, Any]:
        listed = hashlib.sha256("\n".join(self._corpus.java).encode()).hexdigest()  # in the order in which they are taken
        java = {"files": len(self._corpus.package), "lines": self._corpus.lines, "listed": listed}
        result: dict[str, Any] = {"with_map": self._with_map, "wrong": self.wrong, "java": java}
        if self._with_map:
            result |= {"starts": self.starts, "refreshes": self.refreshes, **self.series}
            result |= {"slowest_lookup_ms": _ms(self.slowest), "taken_in": self.taken_in, "failed_scans": self.failed}
            result["busy"] = {
                "asked": len(self.busy),
                "lookups": sum(during for _took, _page, during in self.busy),
                "worst_ms": _ms(max((took for took, _page, _during in self.busy), default=0)),
                "states": dict(Counter(page.state for _took, page, _during in self.busy)),
            }
        result["wake"] = {what: wakes.told() for what, wakes in self.wakes.items()}
        return result


def _ms(took: float) -> float:
    return 1000 * took / SECOND  # as it was measured: a rounded value could pass a mark that it missed


def side(root: Path, repeats: int, *, with_map: bool) -> dict[str, Any]:
    """One of the two processes, start to end."""
    workspace = Watched(root)
    corpus = Corpus(workspace)
    result = Schedule(workspace, corpus, with_map=with_map).run(repeats)
    gc.collect()
    # Where Git's own program was not found, a launcher starts it for each command, which only takes longer.
    return {**result, "git": git_command("")[:1], "heads": sorted(workspace.heads), **_peak()}


def history_child(workspace: SavedFolder) -> dict[str, Any]:
    """The map's own history command, once, for what that Git process takes at its peak."""
    began = time.perf_counter()
    command = git_command(workspace.place(""), *history_arguments(workspace.head(), LIMITS.commits))
    if sys.platform == "win32" and command[:1] == [shutil.which("git")]:
        raise OSError("Git's own program was not found, and the peak of what starts it is not Git's")
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE) as child:
        try:
            output, _ = child.communicate(timeout=HISTORY)
        except subprocess.TimeoutExpired:
            child.kill()
            raise
        said = {"seconds": round(time.perf_counter() - began, 2), "bytes": len(output), "exit": child.returncode}
        return said | (_peak(int(child._handle)) if sys.platform == "win32" else {"peak_commit_bytes": None})  # type: ignore[attr-defined]


# --- the verdict ----------------------------------------------------------------------------------------------------------------------------


def _marks(run: Mapping[str, Any], control: Mapping[str, Any]) -> dict[str, tuple[float, float, float]]:
    """What the plan sets a mark on, and nothing else: at least, at most, and the most that is allowed. Of a run that broke off it tells no more
    than what was measured by then."""
    warm, wakes = run["warm"], {what: [*run["wake"].get(what, {}).values()] for what in ("start", "refresh")}
    peaks = run.get("peak_commit_bytes"), control.get("peak_commit_bytes")
    slowest: dict[str, tuple[float, float, float]] = {}
    for name, steps, what, most in (
        ("slowest start to source map, s", run["starts"], "source_s", 120.0),
        ("slowest history, s", run["starts"], "history_s", 180.0),
        ("slowest refresh, s", run["refreshes"], "published_s", 15.0),
        ("wake delay p99 beside the starts, ms", wakes["start"], "p99_ms", 50.0),
        ("wake delay p99 beside the changes, ms", wakes["refresh"], "p99_ms", 50.0),
        ("worst wake delay beside the starts, ms", wakes["start"], "worst_ms", 250.0),
        ("worst wake delay beside the changes, ms", wakes["refresh"], "worst_ms", 250.0),
    ):
        told = [(low, math.inf if high is None else high) for low, high in (one[what] for one in steps if what in one)] or [(0.0, 0.0)]
        slowest[name] = max(low for low, _high in told), max(high for _low, high in told), most
    others = {
        "warm lookup p95, ms": (warm.get("p95_ms", 0.0), 200.0),
        "slowest lookup, ms": (run["slowest_lookup_ms"], 250.0),
        "memory the map adds, MiB": (0.0 if None in peaks else (peaks[0] - peaks[1]) / (1 << 20), 384.0),
        "warm lookups without the expected row": (warm.get("lookups", 0) - warm.get("with_expected", 0), 0.05 * LOOKUPS),
    }
    return slowest | {name: (value, value, most) for name, (value, most) in others.items()}


def _told(least: float, most: float) -> float | list[float | None]:
    return least if least == most else [least, None if most == math.inf else most]


def judge_scale(run: Mapping[str, Any], control: Mapping[str, Any], history: Mapping[str, Any]) -> dict[str, Any]:
    """Each mark of the plan by itself, for a run that came to its end. One that is missed is a miss. One that a time may have missed or met, and
    work that was not done, leave no result, but take no miss away."""
    marks = _marks(run, control)
    gates: dict[str, dict[str, Any]] = {
        name: {"value": _told(low, high), "at most": most, "passes": high <= most} for name, (low, high, most) in marks.items()
    }
    missed = [name for name, (low, _high, most) in marks.items() if low > most]
    peaks = [one["peak_commit_bytes"] for one in (run, control, history)]
    timed = [one for one in run["refreshes"] if "published_s" in one]
    least = {
        "starts": (sum(one.keys() >= {"source_s", "history_s"} for one in run["starts"]), 5),
        "refreshes of each kind": (min(Counter(one["kind"] for one in timed)[kind] for kind in CHANGES), 5),
        "wakes due in each scan": (min((one.get("wakes", 0) for one in run["starts"] + run["refreshes"]), default=0), 1),
        "warm lookups of each series": (min(run["warm"]["lookups"], run["warm_beside_the_stand_in"]["lookups"]), LOOKUPS),
        "lookups during a scan": (run["busy"]["lookups"], 20),
        # As many as a step of the control takes.
        "files parsed beside each scan": (min((one.get("parsed", 0) for one in run["starts"] + run["refreshes"]), default=0), STAND_IN),
        "Java lines": (run["java"]["lines"], 1_000_001),
        "history command ended": (int(history["exit"] == 0), 1),
        "peaks of memory read": (sum(one is not None for one in peaks), 3),
    }
    gates |= {name: {"value": value, "at least": want, "passes": value >= want} for name, (value, want) in least.items()}
    none = {
        "scans that failed": len(run["failed_scans"]),  # a map can be left all the same, without what the scan did not come to
        "changes that no page showed": sum("not_shown" in one for one in run["refreshes"]),
    }
    gates |= {name: {"value": value, "at most": 0, "passes": not value} for name, value in none.items()}
    whole = all(gate["passes"] for gate in gates.values())
    return {"verdict": "MISS" if missed else "PASS" if whole else "INVALID", "missed": missed, "gates": gates}


def machine(root: Path) -> dict[str, Any]:
    said: dict[str, Any] = {
        "system": platform.platform(),
        "python": platform.python_version(),
        "processor": platform.processor(),
        "processors": os.cpu_count(),
        "clock_s": time.get_clock_info("monotonic").resolution,
        "packages": {name: importlib.metadata.version(name) for name in ("tree-sitter", "tree-sitter-java", "pathspec")},
    }
    if sys.platform == "win32":
        kernel, installed, kind = ctypes.WinDLL("kernel32"), ctypes.c_ulonglong(), ctypes.create_unicode_buffer(32)
        kernel.GetPhysicallyInstalledSystemMemory(ctypes.byref(installed))
        kernel.GetVolumeInformationW(root.resolve().anchor, None, 0, None, None, None, kind, len(kind))
        said |= {"memory_gib": round(installed.value / (1 << 20), 1), "filesystem": kind.value}
    return said


class Watched(SavedFolder):
    """The folder, and each commit that it said HEAD is at: the map and the history command read the history of the one they are told here."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.heads: set[str] = set()

    def head(self) -> str:
        found = super().head()
        self.heads.add(found)  # one that could not be read too: it is not the pin
        return found


def _figures(output: str | bytes | None) -> dict[str, Any]:
    """The last figures that a side wrote. The line that it was writing when it died is not whole."""
    text = output.decode("utf-8", "replace") if isinstance(output, bytes) else output or ""
    lines = [line for line in text.split("\n")[:-1] if line.startswith("{")]
    return json.loads(lines[-1]) if lines else {}


def scale(root: Path, revision: str, repeats: int) -> dict[str, Any]:
    """Both processes one after the other, then Git's history command, then the verdict. The files are compared with their commit only at the
    end, because that reads all of them. A run that broke off is not judged: a part of it can say neither that a mark was missed nor that none
    was. It tells what stood over its mark by then, and it is repeated only once that is explained."""
    if other := ["sparse checkout"] if _sparse(root) else staged(root, revision):  # a part of the project can be all it should hold
        return {"verdict": "INVALID", "not the pinned tree": len(other), "first": other}
    sides: dict[str, dict[str, Any]] = {}

    def none(**wrong: Any) -> dict[str, Any]:
        marks = _marks(sides["map"], sides.get("control", {})) if "map" in sides else {}
        over = {name: _told(low, high) for name, (low, high, most) in marks.items() if high > most}
        return {**sides, "verdict": "INVALID", "over when it broke off": over, **wrong}

    def left() -> dict[str, Any]:
        """What a process that broke off left of its change: the tree is not to be used again before that is put right."""
        try:
            moved = altered(root, revision, ())
        except Exception as exc:
            return {"the tree could not be looked at": f"{type(exc).__name__}: {exc}"}
        return {"not the pinned tree": len(moved), "first": moved[:5]} if moved else {}

    try:
        for name in ("map", "control"):
            argv = [sys.executable, "-X", "utf8", "-m", "tools.plan12_memory.m7_map", "scale", "--side", name, "--root", str(root)]
            try:
                done = run_command([*argv, "--repeats", str(repeats)], 3600)
                code, output, why = done.returncode, done.stdout, done.stderr
            except subprocess.TimeoutExpired as exc:
                code, output, why = -1, exc.output, "it did not end within an hour"
            if found := _figures(output):
                sides[name] = found
            if code or not found or found["wrong"]:
                return none(side=name, exit=code, stderr=why[-2000:], **left())
        if sides["map"]["java"] != sides["control"]["java"]:
            return none(**{"not the same files": [side["java"] for side in sides.values()]})
        if sides["map"]["taken_in"].get("gone") == 0:  # each scan alike went without them, so no two of them differ
            return none(**{"no deleted path": "Git did not list what it tracks, or the history deletes nothing"})
        workspace = Watched(root)
        history = sides["history_child"] = history_child(workspace)
        seen = {*sides["map"]["heads"], *workspace.heads}
        if moved := altered(root, revision, seen):
            return none(**{"not the pinned tree": len(moved), "first": moved[:5]})
        return {
            "machine": machine(root),
            "file cache": "left as it was found. Before the runs the parent process had Git compare its index with the commit and read no file of the tree, each side only the names and the "
            f"{STAND_IN} files its stand-in parses. The first start finds what the last program to read the tree left; later ones find it warm.",
            **sides,
            **judge_scale(sides["map"], sides["control"], history),
        }
    except Exception as exc:
        traceback.print_exc()
        return none(wrong=f"{type(exc).__name__}: {exc}")
