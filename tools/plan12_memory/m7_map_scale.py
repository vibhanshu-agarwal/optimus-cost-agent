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
import os
import platform
import re
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from itertools import cycle
from pathlib import Path, PurePosixPath
from typing import Any, Final

from context_engine.code_index import parse_file
from context_engine.project_facts import read_facts
from context_engine.project_map import _RACE, LIMITS, THREAD, Page, Progress, ProjectMap, _Map, _Stopped, git_command, history_arguments
from tools.plan12_memory.m5b_measure import _Memory
from tools.plan12_memory.m7_evaluate import nearest_rank
from tools.plan12_memory.m7_map_keys import _sparse, altered, lot, staged
from tools.plan12_memory.m7_map_workspace import SavedFolder
from tools.plan12_memory.probes import run_command

TICK: Final = 0.005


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


def loop_delays(work: Callable[[], object]) -> list[float]:
    """How late an event loop woke from each 5 ms sleep while this ran on another thread, in seconds."""

    async def watch() -> list[float]:
        loop = asyncio.get_running_loop()
        running = asyncio.ensure_future(asyncio.to_thread(work))
        late: list[float] = []
        while not running.done():
            due = loop.time() + TICK
            await asyncio.sleep(TICK)
            late.append(loop.time() - due)
        await running
        return late

    return asyncio.run(watch())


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


def _shows(page: Page, source: str, target: str) -> bool:
    return any((row.source, row.target) == (source, target) and row.kind in {"imports", "test imports"} for row in page.rows)


class Scans(ProjectMap):
    """The map, which of its scans runs right now, 0 for none, and what became of those that ran: the map that each left, with whether the scan
    went on to its end, and what the others failed with. By `wait` one seems to run a moment longer than it does."""

    running = 0
    begun = 0

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.made: list[tuple[_Map, bool]] = []
        self.failed: list[str] = []

    def _scan(self) -> None:
        self.begun += 1
        self.running = self.begun
        before, whole = self._map, False
        try:
            super()._scan()
            whole = not self._stop.is_set()
        except _Stopped:
            raise  # the map was closed
        except Exception as exc:
            self.failed.append(type(exc).__name__)
            raise
        finally:
            # A scan sets the map twice, the second time with no more than the history, the deleted paths and the deliveries put in.
            if self._map is not None and self._map is not before:
                self.made.append((self._map, whole))
            self.running = 0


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


def _undone(made: _Map, found: dict[str, bytes], known: Mapping[str, bytes], shown: str, data: bytes, gone: str) -> dict[str, bytes]:
    """The marks of a map as they are without the change on the disk, where the map holds that change to the byte. Where it holds less of it,
    or the state from before, that file has a mark that no other map has."""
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
        elif one.names == within:  # it changed just before the scan, so the map holds only what it shares of it
            found[f"{above}/"] = known[f"{above}/"]
    return found


class Schedule:
    """The steps of the run. Without a map each one takes as long as the stand-in needs to go round its files once."""

    def __init__(self, workspace: SavedFolder, corpus: Corpus, *, with_map: bool) -> None:
        self._workspace, self._corpus, self._with_map = workspace, corpus, with_map
        self._rounds: Callable[[], int] = lambda: 0
        self._map: Scans | None = None
        self._targets = cycle(corpus.java[:LOOKUPS])
        self._first: dict[str, bytes] = {}  # what the first start took in
        self.taken_in: dict[str, int] = {}
        self.failed: tuple[str, ...] = ()  # what each scan that failed did so with
        self.busy: list[tuple[float, Page, bool]] = []  # lookups beside the scans, and whether one ran and a page came
        self.late: dict[str, list[float]] = {"start": [], "refresh": []}

    def lookup(self, target: str) -> tuple[float, Page]:
        assert self._map is not None
        began = time.perf_counter()
        page = self._map.lookup(target)
        return time.perf_counter() - began, page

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

    def _check(self, shown: str = "", data: bytes = b"", gone: str = "") -> None:
        """Holds each map that a scan has left since the last look against the first start's, off the clock. It took in the same of the project
        and of Git, but for the change that is on the disk, and the files are those of the plain list. Where one took in something else, for
        whatever reason, its time is not the project's, and there is no result. A scan that left no map is only too slow."""
        if self._map is None:
            return
        while self._map.failed:
            self.failed += (self._map.failed.pop(0),)
        while self._map.made:
            made, whole = self._map.made.pop(0)
            found = _taken(made, whole)
            if shown and not self._first:
                continue  # no start left a map, which is a miss, and this one is no measure for the others
            known = self._first or found
            if "//gone" in found:
                self.taken_in = self.taken_in or {"files": len(made.files), "folders": len(made.folders), "gone": len(made.gone)}
            found = _undone(made, found, known, shown, data, gone) if shown else found
            wrong = (known.keys() ^ found.keys()) - _LATE | {name for name in known.keys() & found.keys() if known[name] != found[name]}
            wrong |= {name for name in found if not name.endswith("/") and not name.startswith("//")} ^ self._corpus.files
            if wrong:
                some = sorted(wrong, key=lambda name: (name.endswith("/"), name))[:5]
                raise OSError(f"a map that was measured took in something else of {len(wrong)} parts of the project, such as {some}")
            self._first = {**found, **known}

    def _while(self, what: str, work: Callable[[], None]) -> None:
        """Runs the work beside an event loop and the stand-in; without a map, until the stand-in has parsed all of its files once more."""
        until = self._rounds() + STAND_IN

        def idle() -> None:
            while self._rounds() < until:
                time.sleep(TICK)

        self.late[what] += loop_delays(work if self._with_map else idle)

    def start(self) -> dict[str, Any]:
        """One start with an empty map memory."""
        said: dict[str, Any] = {}
        self._close()
        self._map = None
        gc.collect()

        def work() -> None:
            began = time.perf_counter()
            self._map = Scans(self._workspace)
            self._map.request_refresh()
            said["state"] = "ready"
            while self._map.progress() is None:
                if (page := self._look()).state == "unavailable":
                    said["state"] = page.state
                    break
                time.sleep(0.25)
            said["source_s"] = time.perf_counter() - began
            while not self._map.wait(1.0):
                self._look()
            said["history_s"] = time.perf_counter() - began
            told = self._map.progress() or Progress("")
            said.update(commits=told.commits, ended=told.ended, history=told.reach)

        self._while("start", work)
        self._check()
        return said

    def change(self, kind: str, file: str, target: str) -> dict[str, Any]:
        """One change, from just before it is made to the first page that shows it."""
        said: dict[str, Any] = {"kind": kind, "file": file, "target": target, "lookup_ms": 0.0}
        began = time.perf_counter()
        shown, data, gone, back = change(self._corpus, kind, file, target)

        def work() -> None:
            assert self._map is not None
            page = None
            while time.perf_counter() - began < LIMITS.refresh_seconds:
                self._map.request_refresh()
                while not self._map.wait(1.0):
                    self._look()
                took, page = self.lookup(target)
                said["lookup_ms"] = max(said["lookup_ms"], _ms(took))
                if _shows(page, shown, target) and not (gone and _shows(page, gone, target)):
                    said["published_s"] = time.perf_counter() - began
                    return
            said["not_shown"] = [row[:3] for row in page.rows] if page is not None else []

        try:
            self._while("refresh", work)
            if self._map is not None and not self._map.wait(CLOSING):  # a lookup asks for a scan too, and that one would see half of each
                raise TimeoutError("a scan ran on after the change that it was to show")
        finally:
            back()
        self._check(shown, data, gone)
        time.sleep(2 * _RACE / 1e9)  # so that the next scan finds no folder that changed just before it
        return said

    def warm(self) -> dict[str, Any]:
        """The fixed lookups, one after another, with no scan running."""
        assert self._map is not None
        self._map.request_refresh()  # what the last change's undoing left
        # A failed scan ends too, and leaves the map from before it. Only one that published leaves no reason behind.
        settled = self._map.wait(LIMITS.refresh_seconds) and not self._map._refused
        scans = self._map.begun
        targets = list(self._corpus.importers)[:LOOKUPS]
        asked = [(target, *self.lookup(target)) for target in targets]
        missing = [target for target, _took, page in asked if not _shows(page, self._corpus.expected(target), target)]
        took = [seconds for _target, seconds, _page in asked]
        self._check()
        return {
            "settled": settled and self._map.begun == scans,  # a lookup asks for a scan where the map is old
            "lookups": len(asked),
            "p50_ms": _ms(statistics.median(took)),
            "p95_ms": _ms(nearest_rank(took, 0.95)),
            "worst_ms": _ms(max(took)),
            "with_expected": len(asked) - len(missing),
            "missing": missing,
            "late": sum(page.late for _target, _took, page in asked),
        }

    def run(self, repeats: int) -> dict[str, Any]:
        files = [self._corpus.place(path) for path in self._corpus.java[:STAND_IN]]
        with parsing(files) as self._rounds:
            starts = [self.start() for _ in range(repeats)]
        self._corpus.scan()
        refreshes = []
        with parsing(files) as self._rounds:
            for kind in CHANGES:
                pairs = self._corpus.changes(kind)
                refreshes += [self.change(kind, *next(pairs)) for _ in range(repeats)]
            beside = self.warm() if self._with_map else {}
        warm = self.warm() if self._with_map else {}
        listed = hashlib.sha256("\n".join(self._corpus.java).encode()).hexdigest()  # in the order in which they are taken
        java = {"files": len(self._corpus.package), "lines": self._corpus.lines, "listed": listed}
        result: dict[str, Any] = {"with_map": self._with_map, "java": java}
        if self._with_map:
            result |= {"starts": starts, "refreshes": refreshes, "warm": warm, "warm_beside_the_stand_in": beside}
            result["busy"] = {
                "asked": len(self.busy),
                "lookups": sum(during for _took, _page, during in self.busy),
                "worst_ms": _ms(max(took for took, _page, _during in self.busy)),
                "states": dict(Counter(page.state for _took, page, _during in self.busy)),
            }
            self._close()
            result |= {"taken_in": self.taken_in, "failed_scans": [*self.failed]}
        result["wake"] = {
            what: {"wakes": len(late), "p99_ms": _ms(nearest_rank(late, 0.99)), "worst_ms": _ms(max(late))}
            for what, late in self.late.items()
        }
        return result


def _ms(seconds: float) -> float:
    return 1000 * seconds  # as it was measured: a rounded value could pass a mark that it missed


def side(root: Path, repeats: int, *, with_map: bool) -> dict[str, Any]:
    """One of the two processes, start to end."""
    workspace = Watched(root)
    corpus = Corpus(workspace)
    result = Schedule(workspace, corpus, with_map=with_map).run(repeats)
    gc.collect()
    return {**result, "heads": sorted(workspace.heads), "peak_commit_bytes": peak_commit()}


def history_child(workspace: SavedFolder) -> dict[str, Any]:
    """The map's own history command, once, for what that Git process takes at its peak."""
    began = time.perf_counter()
    command = git_command(workspace.place(""), *history_arguments(workspace.head(), LIMITS.commits))
    child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    assert child.stdout is not None
    with child.stdout as output:
        size = sum(len(data) for data in iter(lambda: output.read(1 << 16), b""))
    code = child.wait()
    peak = peak_commit(int(child._handle)) if sys.platform == "win32" else None  # type: ignore[attr-defined]
    return {"seconds": round(time.perf_counter() - began, 2), "bytes": size, "exit": code, "peak_commit_bytes": peak}


# --- the verdict ----------------------------------------------------------------------------------------------------------------------------


def judge_scale(run: Mapping[str, Any], control: Mapping[str, Any], history: Mapping[str, Any], repeats: int) -> dict[str, Any]:
    """Each mark of the plan by itself. What was not measured fails."""
    published = [one.get("published_s", float("inf")) for one in run["refreshes"]]
    peaks = run["peak_commit_bytes"], control["peak_commit_bytes"]
    grown = (peaks[0] - peaks[1]) / (1 << 20) if None not in peaks else float("inf")
    wakes = [*run["wake"].values()]
    lookups = [run[some]["worst_ms"] for some in ("warm", "warm_beside_the_stand_in", "busy")]
    lookups += [one.get("lookup_ms", float("inf")) for one in run["refreshes"]]
    whole = [one for one in run["starts"] if one["state"] == "ready" and one["commits"] and one["ended"] in {"whole", "stopped"}]
    marks: dict[str, tuple[float, float]] = {
        "slowest start to source map, s": (max(one["source_s"] for one in run["starts"]), 120.0),
        "slowest history, s": (max(one["history_s"] for one in run["starts"]), 180.0),
        "slowest refresh, s": (max(published), 15.0),
        "warm lookup p95, ms": (run["warm"]["p95_ms"], 200.0),
        "slowest lookup, ms": (max(lookups), 250.0),
        "wake delay p99, ms": (max(one["p99_ms"] for one in wakes), 50.0),
        "worst wake delay, ms": (max(one["worst_ms"] for one in wakes), 250.0),
        "memory the map adds, MiB": (grown, 384.0),
        "scans that failed": (len(run["failed_scans"]), 0.0),  # a map can be left all the same, without what the scan did not come to
    }
    gates = {name: {"value": value, "at most": most, "passes": value <= most} for name, (value, most) in marks.items()}
    least = {
        "warm lookups with the expected row": (run["warm"]["with_expected"], 0.95 * LOOKUPS),
        "warm lookups": (run["warm"]["lookups"], LOOKUPS),
        "lookups during a scan": (run["busy"]["lookups"], 20),
        "starts with a map and its history": (len(whole), max(5, len(run["starts"]))),
        "warm lookups after the last scan": (int(run["warm"]["settled"] and run["warm_beside_the_stand_in"]["settled"]), 1),
        "refreshes": (len(run["refreshes"]), 5 * len(CHANGES)),
        "Java lines": (run["java"]["lines"], 1_000_001),
        "history read": (int(history["exit"] == 0 and history["peak_commit_bytes"] is not None), 1),
    }
    gates |= {name: {"value": value, "at least": want, "passes": value >= want} for name, (value, want) in least.items()}
    return {"verdict": "PASS" if all(gate["passes"] for gate in gates.values()) else "MISS", "gates": gates}


def machine(root: Path) -> dict[str, Any]:
    said: dict[str, Any] = {
        "system": platform.platform(),
        "python": platform.python_version(),
        "processor": platform.processor(),
        "processors": os.cpu_count(),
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


def scale(root: Path, revision: str, repeats: int) -> dict[str, Any]:
    """Both processes one after the other, then Git's history command, then the verdict. The files are compared with their commit only at the
    end, because that reads all of them."""
    if other := ["sparse checkout"] if _sparse(root) else staged(root, revision):  # a part of the project can be all it should hold
        return {"verdict": "INVALID", "not the pinned tree": len(other), "first": other}
    sides: dict[str, dict[str, Any]] = {}
    for name in ("map", "control"):
        argv = [sys.executable, "-X", "utf8", "-m", "tools.plan12_memory.m7_map", "scale", "--side", name, "--root", str(root)]
        done = run_command([*argv, "--repeats", str(repeats)], 3600)
        if done.returncode:
            return {**sides, "verdict": "INVALID", "side": name, "exit": done.returncode, "stderr": done.stderr[-2000:]}
        sides[name] = json.loads(done.stdout.splitlines()[-1])
    if sides["map"]["java"] != sides["control"]["java"]:
        return {**sides, "verdict": "INVALID", "not the same files": [side["java"] for side in sides.values()]}
    if sides["map"]["taken_in"].get("gone") == 0:  # each scan alike went without them, so no two of them differ
        return {**sides, "verdict": "INVALID", "no deleted path": "Git did not list what it tracks, or the history deletes nothing"}
    workspace = Watched(root)
    history = history_child(workspace)
    seen = {*sides["map"]["heads"], *workspace.heads}
    if moved := altered(root, revision, seen):
        return {**sides, "verdict": "INVALID", "not the pinned tree": len(moved), "first": moved[:5]}
    return {
        "machine": machine(root),
        "file cache": "left as it was found. Before the runs the parent process had Git compare its index with the commit and read no file of the tree, each side only the names and the "
        f"{STAND_IN} files its stand-in parses. The first start finds what the last program to read the tree left; later ones find it warm.",
        **sides,
        "history_child": history,
        **judge_scale(sides["map"], sides["control"], history, repeats),
    }
