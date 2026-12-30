"""The project map: one page of checked links around a file or a folder (Plan 12.23).

A background thread reads every admitted file's facts (`project_facts`) and the local Git history, keeps them in memory and publishes one
whole map at a time. A lookup picks a page's rows from it, then looks again at every folder and at each file behind a row, through fresh
rules and inside a fixed time. What changed, is no longer admitted or was not checked in time is left out and counted.
"""

from __future__ import annotations

import functools
import gc
import hashlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from bisect import bisect_right
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import PurePosixPath
from posixpath import join, normpath
from typing import Any, Final, NamedTuple, Protocol

from context_engine.project_facts import (
    DECISION,
    DOCUMENT,
    IMPORT,
    LANGUAGES,
    MARKDOWN,
    PACKAGE,
    Delivered,
    Facts,
    Link,
    Links,
    Replaced,
    State,
    folder,
    is_test,
    link,
    read_facts,
)

THREAD: Final = "optimus-project-map"
_LOG = logging.getLogger(__name__)
_BUILDS: Final = ("pom.xml", "build.gradle", "build.gradle.kts")
_LINE_BYTES: Final = 1500  # where a line that lists several files starts again, with what it is about
_MEMBERS: Final = 12  # a folder page's own files; LIST names the rest
_NOTES: Final = 700  # kept free on a page for what the checks leave to say
_RACE: Final = 50_000_000  # ns before a scan in which a folder's change may not have been listed yet
_CODE: Final = (".py", ".java")
_READ: Final = tuple(sorted(set(LANGUAGES.values())))
_PAPERS: Final = ("Markdown",)


@dataclass(frozen=True)
class Limits:
    files: int = 50_000
    folders: int = 12_000
    links: int = 400_000
    text: int = 512 << 20
    file: int = 2 << 20
    build_seconds: float = 600.0
    refresh_seconds: float = 60.0
    commits: int = 2_000
    history_bytes: int = 16 << 20
    history_seconds: float = 180.0
    nodes: int = 64
    candidates: int = 256
    reads: int = 48
    proof_bytes: int = 8 << 20
    page_bytes: int = 8 << 10
    lookup_seconds: float = 0.25
    age_seconds: float = 60.0


LIMITS: Final = Limits()
_NODES: Final = LIMITS.nodes  # more rows of one group could never be shown


class Reader(Protocol):
    """The host's file rules as they are now. Several threads may read at once."""

    def names(self, check: Callable[[], None]) -> tuple[Sequence[str], int]:
        """Every admitted file, and how many folders could not be listed. ``check`` runs often and may raise to stop."""

    def read(self, path: str, max_bytes: int) -> bytes | None:
        """An admitted text file's bytes, or None where it is refused, larger, or changed while it was read."""

    def may_name(self, path: str) -> bool:
        """Whether the rules admit a name, whether or not a file has it."""

    def admits(self, path: str) -> bool:
        """Whether a file is there and admitted by its name and place, whatever it holds."""


class Workspace(Protocol):
    def place(self, path: str) -> str:
        """Where the operating system finds a file or folder of the project; "" is the project's own folder."""

    def reader(self) -> Reader: ...

    def head(self) -> str:
        """The commit HEAD names, or "" outside Git."""

    def unsaved(self) -> Collection[str]:
        """Files with edits the editor has not saved. A lookup waits for this, so it must come from memory."""


class Row(NamedTuple):
    """One thing a page says, and what proves it. The page prints its source and its target in full."""

    kind: str
    source: str
    target: str
    path: str = ""  # the file whose line proves it; "" for a commit
    line: int = 0
    words: str = ""  # what the page quotes; on a folder's page, the file inside it or beyond it that the line names
    also: tuple[str, ...] = ()  # other files it rests on
    commit: str = ""  # the commit that ties a decision to the page


@dataclass(frozen=True)
class Page:
    state: str  # ready, building, unavailable, unknown, changed, late, cancelled
    text: str
    rows: tuple[Row, ...] = ()
    nothing: tuple[str, ...] = ()  # what was searched for and not found
    withheld: int = 0
    omitted: int = 0
    late: bool = False
    names: tuple[str, ...] = ()  # what it calls its subject: the path and, for a decision's record, the decision


class Progress(NamedTuple):
    """How far the map in use has come."""

    at: str  # when its files were read
    commits: int = 0
    reach: str = ""
    oldest: str = ""  # the last commit's date
    ended: str = ""  # how the history read ended, as `_History` says it; "" while it runs


class _File(NamedTuple):
    size: int
    changed: int
    digest: bytes  # b"" for a file whose kind is not read
    facts: Facts | None


class _Folder(NamedTuple):
    place: str
    changed: int
    names: frozenset[str]


class _Commit(NamedTuple):
    id: str
    date: str
    subject: str


@dataclass(frozen=True)
class _History:
    head: str
    ended: str  # whole, stopped at one of the map's limits, shallow where the clone itself holds no more, or failed
    reach: str  # how far back it goes, in words
    commits: tuple[_Commit, ...] = ()
    paths: Mapping[str, tuple[int, ...]] = field(default_factory=dict)  # newest first
    names: Mapping[str, tuple[int, ...]] = field(default_factory=dict)  # by the decision a subject names


@dataclass(frozen=True)
class _Records:
    ids: Mapping[str, str]  # each decision record's ID, or ""
    owner: Mapping[str, str]  # the one record of an ID
    states: Mapping[str, tuple[tuple[str, State], ...]]  # by record: where it is said, tables first
    replaced: Mapping[str, tuple[tuple[str, str, str, Replaced], ...]]  # by record, or by an ID no one record has: where, newer, older


@dataclass(frozen=True)
class _Map:
    at: str
    head: str
    files: Mapping[str, _File]
    folders: Mapping[str, _Folder]
    links: Links
    packages: Mapping[str, tuple[str, ...]]
    records: _Records
    read: Mapping[str, int]  # files read, by language
    tests: Mapping[str, int]
    large: int
    limit: int  # what a file may hold to be read
    missed: int  # refused for what they hold, or gone or changed as the scan reached them
    unread: frozenset[str]  # the languages of which a file was not read, for its size or for any other reason
    unlisted: int  # folders that could not be listed
    history: _History | None = None  # None while it is being read
    gone: Mapping[str, tuple[int, ...]] = field(default_factory=dict)  # its commits by the paths that are away for good
    delivered: Mapping[str, tuple[tuple[str, Delivered, str], ...]] = field(default_factory=dict)


class _Item(NamedTuple):
    """A row, how it reads, and what must still hold for it to be shown."""

    row: Row
    lead: str  # rows with one lead share a line, or the list under it
    piece: str
    same: tuple[str, ...] = ()  # files that must read as they did in the scan
    there: tuple[str, ...] = ()  # files and folders that must still be there and shared
    named: tuple[str, ...] = ()  # files that must be shared or, where they are away, have a name that the rules admit
    doubt: tuple[str, ...] = ()  # a new file of one of these names could be what was meant
    builds: tuple[str, ...] = ()  # folders where a new build file would put a file in another module
    package: str = ""  # a Java package none of whose files may have changed
    commit: bool = False  # it holds only while HEAD has not moved


@dataclass(frozen=True)
class _Group:
    label: str
    items: tuple[_Item, ...] = ()
    total: int = 0
    unit: str = "file"
    none: str = ""  # what to say when there is nothing
    searched: tuple[str, ...] = ()  # the languages all of whose files that rests on
    partial: bool = False  # that leaves something out, so the page does not count it among what is missing
    own: bool = False  # that rests on the page's own file
    commits: bool = False  # that rests on the history
    listed: bool = False  # one piece to a line
    last: bool = False  # it takes only the room others leave


@dataclass(frozen=True)
class _Draft:
    """A page before its checks."""

    names: tuple[str, ...]  # what it calls its subject
    head: str
    groups: list[_Group]
    notes: list[str]
    files: Sequence[str]  # what it is about: one of them must still be shared
    builds: tuple[str, ...] = ()  # the build files that bound a module's page


class _New(NamedTuple):
    """What came to the project's folders since the scan."""

    names: frozenset[str]  # what new files and folders are called, as an import would
    folders: frozenset[str]  # where they are
    builds: frozenset[str]  # where a build file came
    whole: bool  # every folder was looked at in time


class _Stopped(Exception):
    pass


class _Refused(Exception):
    """Why there is no map, in words for the person."""


def _count(number: int, unit: str) -> str:
    return f"{number:,} {unit}{'' if number == 1 else 'es' if unit.endswith('s') else 's'}"


def _said(text: str, most: int) -> str:
    """Words from the project, on one line and without anything that could change how the line reads."""
    text = " ".join("".join(char if char.isprintable() else " " for char in text).split())
    return text if len(text) <= most else f"{text[: most - 1].rstrip()}…"


def _away(place: str) -> bool:
    """Whether the system says that nothing is there. That it cannot tell is no such answer."""
    try:
        os.lstat(place)
    except FileNotFoundError, NotADirectoryError:
        return True
    except OSError:
        return False
    return False


def _groups(items: Iterable[tuple[str, int]]) -> dict[str, tuple[int, ...]]:
    found: dict[str, list[int]] = defaultdict(list)
    for name, number in items:
        found[name].append(number)
    return {name: tuple(numbers) for name, numbers in found.items()}


@functools.cache
def _working_git() -> str | None:
    """On Windows the Git on PATH may be a launcher: killing it leaves the Git it started running, with the pipe still open."""
    git = shutil.which("git")
    if git is None or os.name != "nt":
        return git
    try:
        said = subprocess.run([git, "--exec-path"], stdin=subprocess.DEVNULL, capture_output=True, timeout=10, check=False)
    except OSError, subprocess.TimeoutExpired:
        return git
    return shutil.which("git", path=said.stdout.decode("utf-8", "replace").strip()) or git


def git_command(folder: str, *args: str) -> list[str]:
    """One Git command on this folder that takes no lock and follows no replaced object; [] without Git."""
    git = _working_git()
    settings = ("--no-optional-locks", "--no-replace-objects", "-c", "core.longpaths=true", "-c", "log.showRoot=true")
    return [git, *settings, "-C", folder, *args] if git else []


def history_arguments(head: str, commits: int) -> tuple[str, ...]:
    """The last commits on the way to this one, newest first, and one more to tell whether there are others."""
    shape = ("--first-parent", "-m", "--no-renames", "--name-status", "-z", "--relative", "--format=%x01%H%x02%P%x02%cI%x02%s")
    return ("log", *shape, "-n", str(commits + 1), "--end-of-options", head)


def _history(head: str, data: bytes, ended: str, shallow: bool, limit: int) -> _History:
    """Read `git log --name-status -z`: a header, then a status and a path for each file. A cut listing loses its last commit."""
    commits: list[_Commit] = []
    touched: list[tuple[str, int]] = []
    named: list[tuple[str, int]] = []
    kept = True
    tokens = iter(data.decode("utf-8", "replace").split("\0"))
    for token in tokens:
        token = token.lstrip("\n")
        if token.startswith("\x01"):
            fields = token[1:].split("\x02", 3)
            if len(fields) < 4:
                break
            kept = bool(fields[1]) or not shallow  # a shallow clone's oldest commit seems to add every file
            commits.append(_Commit(fields[0], fields[2][:10], fields[3]))
            named += [(name, len(commits) - 1) for name in dict.fromkeys(DECISION.findall(fields[3]))]
        elif token and commits:
            path = next(tokens, "")
            if kept and path:
                touched.append((path, len(commits) - 1))
    if ended != "whole" and commits:
        last = len(commits) - 1
        commits.pop()
        touched, named = ([one for one in some if one[1] < last] for some in (touched, named))
    if len(commits) > limit:
        touched, named = ([one for one in some if one[1] < limit] for some in (touched, named))
    if ended == "whole" and (len(commits) > limit or shallow):
        ended = "stopped" if len(commits) > limit else "shallow"
    del commits[limit:]
    if commits and not touched and not shallow:
        return _History(head, ended, "the repository around this folder does not hold it")
    if not commits:
        reach = "no commit could be read"
    elif ended == "whole":
        reach = f"all {_count(len(commits), 'commit')}"
    else:
        rest = {"stopped": "older ones were not read", "shallow": "this clone holds no older ones"}.get(
            ended, "Git failed there, so older ones are not known"
        )
        reach = f"the latest {_count(len(commits), 'commit')}, back to {commits[-1].date}; {rest}"
    return _History(head, ended, reach, tuple(commits), _groups(touched), _groups(named))


def _records(files: Mapping[str, _File]) -> _Records:
    pages = {path: one.facts for path, one in files.items() if one.facts is not None and path.endswith(MARKDOWN)}

    def linked(path: str, record: str) -> str:
        found = normpath(join(folder(path), record))
        return found if found in pages else ""

    listed: dict[str, list[tuple[str, State]]] = defaultdict(list)
    ids: dict[str, str] = {}
    for path, facts in pages.items():
        for state in facts.states:
            if state.record and (record := linked(path, state.record)):
                listed[record].append((path, state))
                ids[record] = state.name or ids.get(record, "")
    known = set(ids.values())
    ids |= {path: facts.name for path, facts in pages.items() if facts.name and path not in ids and facts.name not in known}
    owners = defaultdict(list)
    for path, facts in pages.items():  # a document that is only headed by a record's ID leaves it open which of them the ID means
        owners[ids.get(path, facts.name)].append(path)
    owner = {name: paths[0] for name, paths in owners.items() if name and len(paths) == 1}
    states = {path: (*listed.get(path, ()), *((path, state) for state in pages[path].states if not state.record)) for path in ids}
    replaced: dict[str, list[tuple[str, str, str, Replaced]]] = defaultdict(list)
    for path, facts in pages.items():
        for one in facts.replaced:
            # An ID that no one record has stands for itself. A link that leads to no page has no name to give, so the sentence is told as unclear.
            ends = [owner.get(name) or linked(path, name) or (name if DECISION.fullmatch(name) else "") for name in (one.newer, one.older)]
            newer, older = (ids.get(end) or end for end in ends)
            for end in ends if ends[0] != ends[1] else ():
                replaced[end].append((path, newer, older, one if all(ends) else one._replace(sure=False)))
    return _Records(ids, owner, states, {path: tuple(some) for path, some in replaced.items()})


_GRACE: Final = 0.02  # seconds from the last lookup's end until threads take their usual turns again
_MOMENT: Final = 0.2  # seconds from then until Python collects by itself again; a turn lost as a lookup began took up to 90 ms
_SHORT: Final = 0.0001  # seconds of a short turn


class _Quiet:
    """What scans and lookups ask of the whole process, from any thread.

    While either runs, Python threads hand over to each other sooner. A file call gives up its turn, and beside a busy thread it waits
    5 ms for the next, which Windows makes 15: 325 ms a file, where 3 are enough. While a lookup runs, Python also starts no collection
    of cycles by itself. One stops every thread, for up to 150 ms with a large map in memory, and a lookup keeps 50 ms for its page.

    A lookup that ends gives nothing back: what was put off could then begin inside it. A waiting thread does it a moment later, first the
    usual turns, then the collection. In between, a lookup that lost its turn just as it began gets one and says so. The thread does it
    without the lock, which a lookup needs: one that loses its turn while it has the lock keeps the lookup waiting. It gives back only
    where nobody asks, and Python with its global lock changes threads after a call or a jump back, never between that look and the call.

    Both settings follow from who runs, and every step sets them anew, so one that failed leaves nothing wrong behind. The waiting thread
    is not in a forked process, which must not use a map that it inherits."""

    def __init__(self) -> None:
        self._changed = threading.Condition(threading.Lock())
        self._scans = self._lookups = 0
        self._owed = False  # a lookup has ended, and the waiting thread is still to end its quiet
        self._ended = 0.0  # when the last one did
        self._turn: float | None = None  # the usual one, while turns are short
        self._off = False  # this has switched the collection off
        self._waiter: threading.Thread | None = None

    def _hold(self) -> None:
        """With the lock. It takes what those that run ask for, and forgets what has been given back."""
        asked = self._lookups or self._owed
        if (turn := sys.getswitchinterval()) > _SHORT:
            self._turn = turn if asked or self._scans else None
            if self._turn:
                sys.setswitchinterval(_SHORT)
        if gc.isenabled():
            self._off = bool(asked)
            if asked:
                gc.disable()

    def _turns(self) -> None:
        if self._turn is not None and not (self._lookups or self._owed or self._scans):
            sys.setswitchinterval(self._turn)

    def _collect(self) -> None:
        if self._off and not (self._lookups or self._owed):
            gc.enable()
            _ = set()  # the first new object starts what was put off: here, and not in the next lookup
        time.sleep(0)  # a whole turn is more than enough for the next lines, the rest of one may not be
        with self._changed:
            self._hold()

    def _settle(self, step: Callable[[], None]) -> None:
        try:
            step()
        except (RuntimeError, MemoryError) as exc:
            _LOG.warning("project map: setting a lookup's quiet failed and is tried again: %s", type(exc).__name__)
            step()

    @contextmanager
    def scan(self) -> Iterator[None]:
        with self._changed:
            self._scans += 1
        try:
            with self._changed:
                self._settle(self._hold)
            yield
        finally:
            with self._changed:
                self._scans -= 1
            self._settle(self._turns)

    def __enter__(self) -> None:
        with self._changed:
            self._lookups += 1
        held = False
        try:
            with self._changed:
                self._settle(self._hold)
                if self._waiter is None:
                    try:
                        waiter = threading.Thread(target=self._wait, name="project-map-quiet", daemon=True)
                        waiter.start()
                        self._waiter = waiter
                    except (RuntimeError, MemoryError) as exc:  # the last lookup ends it itself
                        _LOG.warning("project map: no thread to end a lookup's quiet: %s", type(exc).__name__)
            held = True
        finally:
            if not held:  # it failed, or Ctrl+C came while it waited for the thread to begin
                self.__exit__()

    def __exit__(self, *_: object) -> None:
        with self._changed:
            self._lookups -= 1
            self._ended = time.perf_counter()
            self._owed = self._waiter is not None
            if self._owed:
                self._changed.notify()
                return
        self._settle(self._turns)
        self._settle(self._collect)

    def _wait(self) -> None:
        with self._changed:
            if self._waiter is not threading.current_thread():  # it runs, but starting it failed
                return
        try:
            while True:
                with self._changed:
                    while not self._owed:
                        self._changed.wait()
                    left = self._ended + _GRACE - time.perf_counter()
                    self._owed = left > 0
                if left > 0:
                    time.sleep(left)
                    continue
                self._settle(self._turns)
                time.sleep(_MOMENT)
                self._settle(self._collect)
        except (RuntimeError, MemoryError) as exc:  # the next lookup starts another
            _LOG.warning("project map: the thread that ends a lookup's quiet has failed: %s", type(exc).__name__)
        finally:
            with self._changed:
                self._waiter, self._owed = None, False
            self._settle(self._turns)
            self._settle(self._collect)


_QUIET: Final = _Quiet()


class ProjectMap:
    """One project folder's map. Every method may be called from any thread; only `lookup` and `wait` take time."""

    def __init__(self, workspace: Workspace, *, limits: Limits = LIMITS, clock: Callable[[], float] = time.monotonic) -> None:
        self._workspace = workspace
        self._limits = limits
        self._clock = clock
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._wanted = False
        self._thread: threading.Thread | None = None
        self._children: set[subprocess.Popen[bytes]] = set()
        self._pool = ThreadPoolExecutor(8, thread_name_prefix=f"{THREAD}-check")
        self._map: _Map | None = None
        self._refused = ""
        self._ended: float | None = None
        self.scans = 0

    # --- the background scan

    def request_refresh(self) -> None:
        """Scan soon. Requests made while one runs become one more."""
        with self._lock:
            if self._stop.is_set():
                return
            self._wanted = True
            if self._thread is None:
                self._idle.clear()
                self._thread = threading.Thread(target=self._work, name=THREAD, daemon=True)
                self._thread.start()

    def wait(self, seconds: float) -> bool:
        """True once no scan is wanted or running."""
        return self._idle.wait(seconds)

    def progress(self) -> Progress | None:
        """What the map in use holds so far, or None before there is one."""
        now = self._map
        if now is None or now.history is None:
            return None if now is None else Progress(now.at)
        commits = now.history.commits
        return Progress(now.at, len(commits), now.history.reach, commits[-1].date if commits else "", now.history.ended)

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            for child in self._children:
                child.kill()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _work(self) -> None:
        while True:
            with self._lock:
                if not self._wanted or self._stop.is_set():
                    self._thread = None
                    self._idle.set()
                    return
                self._wanted = False
            try:
                with _QUIET.scan():
                    self._scan()
            except _Stopped:
                pass
            except _Refused as exc:
                _LOG.warning("project map: %s", exc)
                self._refused = str(exc)
            except Exception as exc:  # the map is optional; the next request tries again
                # What failed and where; never its words, which may hold a path or a file's text.
                where = " < ".join(f"{frame.name}:{frame.lineno}" for frame in reversed(traceback.extract_tb(exc.__traceback__)))
                _LOG.warning("project map: the scan failed: %s %s at %s", type(exc).__name__, getattr(exc, "errno", None) or "", where)
                self._refused = "the scan failed; the log says why"
            with self._lock:
                self.scans += 1
                self._ended = self._clock()

    def _scan(self) -> None:
        limits, workspace, before = self._limits, self._workspace, self._map
        seconds = limits.build_seconds if before is None else limits.refresh_seconds
        end = time.perf_counter() + seconds

        def check() -> None:
            if self._stop.is_set():
                raise _Stopped
            if time.perf_counter() > end:
                raise _Refused(f"the scan was stopped after {seconds:g} seconds")

        def too_large(what: str) -> _Refused:
            self._map = None
            return _Refused(f"this project is too large for the map ({what})")

        began = time.time_ns() - _RACE
        head = workspace.head()
        history = before.history if before is not None else None
        if history is None or history.head != head or history.ended == "failed":
            history = None if head else _History("", "whole", "this folder is not in a Git repository")
        later = self._start_history(head) if history is None else None
        reader = workspace.reader()
        listed, unlisted = reader.names(check)
        names = [name for name in listed if name.isprintable()]
        if len(names) > limits.files:
            raise too_large(f"{_count(len(names), 'file')}; limit {limits.files:,}")
        inside: dict[str, set[str]] = {"": set()}
        for name in names:
            path = name
            while path:
                above, _, last = path.rpartition("/")
                known = above in inside
                inside.setdefault(above, set()).add(last)
                if known:
                    break
                path = above
        if len(inside) > limits.folders:
            raise too_large(f"{_count(len(inside), 'folder')}; limit {limits.folders:,}")
        folders = {}
        for path, admitted in inside.items():
            check()
            folders[path] = self._folder(path, admitted, began)
        found: dict[str, _File] = {}
        unread: dict[str, os.stat_result] = {}
        text = 0
        for name in names:
            check()
            try:
                stat = os.stat(workspace.place(name))
            except OSError:
                continue  # gone since it was listed
            readable = PurePosixPath(name).suffix in LANGUAGES and stat.st_size <= limits.file
            text += stat.st_size if readable else 0
            if text > limits.text:
                raise too_large(f"more than {limits.text:,} bytes of text")
            old = before.files.get(name) if before is not None else None
            if old is not None and (old.size, old.changed) == (stat.st_size, stat.st_mtime_ns):
                found[name] = old
            elif readable:
                unread[name] = stat
            else:
                found[name] = _File(stat.st_size, stat.st_mtime_ns, b"", None)
        for name, data in _read(reader, unread, limits.file, check):
            if data is not None:
                stat = unread[name]
                found[name] = _File(stat.st_size, stat.st_mtime_ns, hashlib.sha256(data).digest(), read_facts(name, data))
        files = {name: found[name] for name in names if name in found}
        try:
            links = link({path: one.facts for path, one in files.items()}, check, limits.links)
        except OverflowError:
            raise too_large(f"more than {limits.links:,} links") from None
        packages = defaultdict(list)
        read, tests = Counter[str](), Counter[str]()
        large = 0
        for path, one in files.items():
            language = LANGUAGES.get(PurePosixPath(path).suffix, "")
            if one.facts is None:
                large += bool(language)
                continue
            read[language] += 1
            tests[language] += is_test(path)
            if one.facts.package:
                packages[one.facts.package].append(path)
        check()

        def gone(history: _History) -> dict[str, tuple[int, ...]]:
            """The commits of paths that are away for good. What Git tracks and is not here, a file or a folder, is only left out of this
            checkout, and so is all under it. Where Git does not list what it tracks, nothing can be told to be gone."""
            data, ended = self._git(10.0, limits.history_bytes, "ls-files", "-z") if history.paths else (b"", "")
            if ended != "whole":
                return {}
            tracked = set(data.decode("utf-8", "replace").split("\0"))
            for name in tuple(tracked):
                while (name := folder(name)) and name not in tracked:
                    tracked.add(name)
            away = functools.cache(lambda path: _away(workspace.place(path)))

            def left_out(path: str) -> bool:
                while path and path not in inside:
                    if path in tracked and away(path):
                        return True
                    path = folder(path)
                return False

            found = {}
            for path, some in history.paths.items():
                check()
                if path not in files and reader.may_name(path) and away(path) and not left_out(path):
                    found[path] = some
            return found

        now = _Map(
            at=datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%SZ"),
            head=head,
            files=files,
            folders=folders,
            links=links,
            packages={name: tuple(paths) for name, paths in packages.items()},
            records=_records(files),
            read=read,
            tests=tests,
            large=large,
            limit=limits.file,
            missed=len(listed) - len(files),
            unread=frozenset(
                language
                for name in listed
                if (language := LANGUAGES.get(PurePosixPath(name).suffix, "")) and (name not in files or files[name].facts is None)
            ),
            unlisted=unlisted,
            history=history,
            gone=gone(history) if history is not None else {},
        )
        self._map, self._refused = now, ""
        if later is not None:
            history = later()
            now = replace(now, history=history, gone=gone(history))
        if head:
            now = replace(now, delivered=self._delivered(now))
        if not self._stop.is_set():
            self._map = now

    def _folder(self, path: str, admitted: Collection[str], began: int) -> _Folder:
        place = self._workspace.place(path)
        try:
            changed = os.stat(place).st_mtime_ns
            if changed < began:
                return _Folder(place, changed, frozenset(os.listdir(place)))
        except OSError:
            pass
        return _Folder(place, -1, frozenset(admitted))  # it changed as this scan began, so a lookup lists it again

    # --- Git

    def _git(self, seconds: float, most: int, *args: str) -> tuple[bytes, str]:
        """The output of one Git command that only reads, and how it ended: whole, stopped at one of these limits, or failed."""
        command = git_command(self._workspace.place(""), *args)
        if not command:
            return b"", "failed"
        with self._lock:
            if self._stop.is_set():
                return b"", "failed"
            try:
                # Never the host's stdin: on Windows a child inheriting a pipe with a read pending blocks until the next ACP message.
                child = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                return b"", "failed"
            self._children.add(child)
        late = threading.Event()

        def give_up() -> None:
            late.set()
            child.kill()

        timer = threading.Timer(seconds, give_up)
        timer.daemon = True
        timer.start()
        try:
            assert child.stdout is not None
            with child.stdout as output:
                data = output.read(most + 1)
            if len(data) > most:
                child.kill()
            code = child.wait()
        finally:
            timer.cancel()
            with self._lock:
                self._children.discard(child)
        if len(data) > most:
            return data[:most], "stopped"
        return data, "whole" if code == 0 else "stopped" if late.is_set() else "failed"

    def _start_history(self, head: str) -> Callable[[], _History]:
        """Git runs while the files are read. The call that is returned waits for it, no longer than its time."""
        limits = self._limits
        found: list[_History] = []

        def run() -> None:
            shallow = self._git(10.0, 100, "rev-parse", "--is-shallow-repository")[0].strip()
            data, ended = self._git(limits.history_seconds, limits.history_bytes, *history_arguments(head, limits.commits))
            ended = ended if shallow in (b"true", b"false") else "failed"
            found.append(_history(head, data, ended, shallow == b"true", limits.commits))

        thread = threading.Thread(target=run, name=f"{THREAD}-history", daemon=True)
        end = time.perf_counter() + limits.history_seconds
        thread.start()

        def result() -> _History:
            while thread.is_alive() and time.perf_counter() < end and not self._stop.is_set():
                thread.join(0.2)
            return found[0] if found else _History(head, "stopped", "no commit could be read in time")

        return result

    def _delivered(self, now: _Map) -> dict[str, tuple[tuple[str, Delivered, str], ...]]:
        """The sentences that record a delivery, where the page is in Git and the commit is an ancestor of HEAD."""
        found: dict[str, list[tuple[str, Delivered, str]]] = defaultdict(list)
        said = [(path, one) for path, file in now.files.items() if file.facts is not None for one in file.facts.delivered]
        for path, one in said[: self._limits.nodes]:
            held = ("ls-files", "--error-unmatch", "-z", "--", f":(literal){path}")
            if one.name in now.records.owner and self._git(10.0, 4096, *held)[1] == "whole":
                commit, ended = self._git(10.0, 100, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{one.commit}^{{commit}}")
                full = commit.decode("ascii", "replace").strip()
                if ended == "whole" and self._git(10.0, 100, "merge-base", "--is-ancestor", full, now.head)[1] == "whole":
                    found[one.name].append((path, one, full))
        return {name: tuple(some) for name, some in found.items()}

    # --- a page

    def lookup(self, target: str, *, cancelled: Callable[[], bool] = lambda: False) -> Page:
        """The page for one saved file or folder, checked now. It ends within its time, whatever the disk does."""
        deadline = time.perf_counter() + 0.8 * self._limits.lookup_seconds  # the rest is for writing the page
        with _QUIET:
            return self._lookup(target, cancelled, deadline)

    def _lookup(self, target: str, cancelled: Callable[[], bool], deadline: float) -> Page:
        now, ended = self._map, self._ended
        if ended is not None and self._clock() - ended > self._limits.age_seconds:
            self.request_refresh()
        if now is None and self._refused:
            return Page("unavailable", f"There is no project map: {self._refused}. Search still works.")
        if now is None:
            return Page("building", "The project map is being built. Try again soon.")
        name = target.removesuffix("/")
        if name in now.files:
            draft = _file_page(now, name)
        elif name and any(path.startswith(f"{name}/") for path in now.files):
            draft = _folder_page(now, name)
        else:
            return _unknown(target)
        workspace, groups, size, folders = self._workspace, draft.groups, len(now.folders) // 8 + 1, list(now.folders.items())
        chosen = _choose(now, self._limits, name, draft.head, groups)
        items = [item for some in chosen for item in some]
        read = {name} & now.files.keys() | {path for item in items for path in item.same}
        # These three are written by the checks, one that is late included, so the page is made from one copy of each.
        compared: dict[str, str] = {}  # of files that were read: same, changed or refused
        shared: dict[str, bool] = {}  # whether what must be there is, and may be shown
        may_name: dict[str, bool] = {}
        readers: list[Reader] = []

        def late() -> bool:
            return time.perf_counter() > deadline

        def compare(paths: Iterable[str]) -> None:
            for path in paths:
                if late():
                    return
                compared[path] = _state(now.files[path], readers[0], path, self._limits.file)

        def shares(paths: Iterable[str]) -> bool | None:
            """Whether one of these files is still shared, or None where time ran out."""
            for path in paths:
                if late():
                    return None
                if readers[0].admits(path):
                    return True
            return False

        def look(paths: Iterable[str], found: dict[str, bool]) -> None:
            for path in paths:
                is_folder = path not in now.files and path in now.folders
                seen = shares((one for one in now.files if one.startswith(f"{path}/")) if is_folder else (path,))
                if seen is None:
                    return
                if not seen and found is may_name:
                    seen = readers[0].may_name(path) and _away(workspace.place(path))
                found[path] = seen

        def begin() -> bool | None:
            """Loads the rules that all the others share, and says whether what the page is about is still there."""
            readers.append(workspace.reader())
            if name in now.files:
                compare([name])
                return compared[name] != "refused" if name in compared else None
            return shares(draft.files)

        # The page's own files go first: without them there is no page.
        first = self._pool.submit(begin)
        looks = [self._pool.submit(_new, folders[at : at + size], deadline) for at in range(0, len(folders), size)]
        commit = self._pool.submit(workspace.head)
        stands = _result(first, deadline)
        if cancelled():
            return Page("cancelled", "Cancelled.")
        if stands is None:
            return _late(name)
        if not stands:
            others = _result(self._pool.submit(shares, [path for path in now.files if path.startswith(f"{name}/")]), deadline)
            return _late(name) if others is None else _moved(name) if others else _unknown(target)
        needed = {path for item in items for path in item.there} | {*draft.builds}
        tasks: list[tuple[Callable[..., None], list[str], tuple[dict[str, bool], ...]]] = [
            (compare, sorted(read - {name}), ()),
            (look, sorted(needed - read), (shared,)),
            (look, sorted({path for item in items for path in item.named}), (may_name,)),
        ]
        checks = []
        for work, paths, more in tasks:
            some = (len(paths) + 7) // 8 or 1  # neighbours together: they share more rules
            checks += [self._pool.submit(work, paths[at : at + some], *more) for at in range(0, len(paths), some)]
        packages = {item.package for item in items if item.package}
        peers = {package: self._pool.submit(_peers, workspace, now, package, deadline) for package in packages}
        unsaved = workspace.unsaved()
        for one in checks:
            _result(one, deadline)
        states = {path: "changed" if state == "same" and path in unsaved else state for path, state in dict(compared).items()}
        known = shared | {path: state != "refused" for path, state in states.items()}
        named = dict(may_name)
        at_head = _result(commit, deadline)
        moved = at_head is not None and at_head != now.head
        kept = {package: _result(one, deadline) for package, one in peers.items()}
        new = _merged([_result(one, deadline) for one in looks])
        if cancelled():
            return Page("cancelled", "Cancelled.")

        def untouched(sure: bool) -> bool | None:
            """What the folders say, which is final only where it is no or all of them were looked at."""
            return sure and (new.whole or None)

        if draft.builds:  # a build file that came or went in a module may have taken files from it, or given it some
            bounds = [known.get(path) for path in draft.builds]
            bounds.append(untouched(not any(f"{path}/".startswith(f"{name}/") for path in new.builds)))
            if False in bounds or None in bounds:
                return _moved(name) if False in bounds else _late(name)

        def holds(item: _Item) -> bool | None:
            """Whether all that a row rests on still stands; None where that was not learned in time and nothing speaks against it."""
            said = [states[path] == "same" if path in states else None for path in item.same]
            said += [known.get(path) for path in item.there] + [named.get(path) for path in item.named]
            meant = new.names.isdisjoint(item.doubt) and new.builds.isdisjoint(item.builds)
            said.append(untouched(meant))
            if item.package:
                said.append(kept[item.package])
                said.append(untouched(new.folders.isdisjoint(folder(path) for path in now.packages[item.package])))
            if item.commit:
                said.append(None if at_head is None else not moved)
            return False if False in said else None if None in said else True

        verdicts = Counter(holds(item) for item in items)
        shown = [[item for item in some if holds(item)] for some in chosen]
        omitted = sum(group.total - len(some) for group, some in zip(groups, chosen, strict=True))
        nothing = []
        absent = []
        for group in groups:
            if group.total or not group.none or (group.own and states[name] != "same"):
                continue
            searched = new.whole and not new.names and not now.unlisted and now.unread.isdisjoint(group.searched)
            if (at_head is not None and not moved) if group.commits else searched:
                absent.append(group.none)
                nothing += [] if group.partial else [group.label]
        notes = [*absent, *draft.notes]
        if new.names:
            notes.append("New files or folders have appeared since the scan, so what is not listed here is not known.")
        if now.unlisted:
            notes.append(f"{_count(now.unlisted, 'folder')} could not be listed, so what is not listed here is not known.")
        if states.get(name) == "changed":
            notes.append(f"{name} changed since the scan, so what it says itself is not listed.")
        if moved:
            notes.append("HEAD has moved since the scan, so commits are not listed.")
        if at_head is None:
            notes.append("HEAD could not be read in time, so commits are not listed.")
        if verdicts[False]:
            notes.append(f"{_count(verdicts[False], 'row')} left out: something behind them changed since the scan.")
        if verdicts[None]:
            notes.append(f"{_count(verdicts[None], 'row')} left out: not checked in time.")
        behind = not new.whole or at_head is None or len(states) < len(read) or verdicts[None] > 0
        if behind and not nothing and not any(shown):
            return _late(name)
        while len((text := _text(draft.head, groups, shown, notes)).encode()) > self._limits.page_bytes and any(shown):
            max(shown, key=len).pop()
            omitted += 1
        rows = tuple(item.row for some in shown for item in some)
        names = tuple(one for one in draft.names if one in text)
        return Page("ready", text, rows, tuple(nothing), verdicts[False], omitted, behind, names)


def _read(reader: Reader, names: Iterable[str], most: int, check: Callable[[], None]) -> Iterator[tuple[str, bytes | None]]:
    """The files' bytes in order. A few threads read a little ahead: opening a file through the rules takes longer than parsing it."""
    pool = ThreadPoolExecutor(4, thread_name_prefix=f"{THREAD}-read")
    ahead: deque[tuple[str, Future[bytes | None]]] = deque()

    def first() -> tuple[str, bytes | None]:
        name, future = ahead.popleft()
        while not future.done():
            check()
            wait([future], 0.2)
        return name, future.result()

    try:
        for name in names:
            check()
            ahead.append((name, pool.submit(reader.read, name, most)))
            if len(ahead) == 16:
                yield first()
        while ahead:
            yield first()
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def _unknown(target: str) -> Page:
    return Page("unknown", f"No saved file or folder of this project has the path {_said(target, 300)}")


def _late(name: str) -> Page:
    return Page("late", f"{_said(name, 300)} could not be checked in time. Try again.", late=True)


def _moved(name: str) -> Page:
    return Page("changed", f"What {_said(name, 300)} holds has changed since the scan. Its page has to wait for the next one.")


def _result[T](future: Future[T], deadline: float) -> T | None:
    try:
        return future.result(max(0.0, deadline - time.perf_counter()))
    except TimeoutError, CancelledError:
        future.cancel()
        return None


def _state(held: _File, reader: Reader, path: str, most: int) -> str:
    data = reader.read(path, most) if held.digest else None
    if data is not None:
        return "same" if hashlib.sha256(data).digest() == held.digest else "changed"
    if not reader.admits(path):
        return "refused"
    return "changed" if held.digest else "same"  # the scan did not read it either, so nothing here rests on what it holds


def _new(folders: Sequence[tuple[str, _Folder]], deadline: float) -> _New:
    """What these folders hold that they did not in the scan, as far as time allowed."""
    names, places, builds = set[str](), set[str](), set[str]()
    whole = True
    for path, held in folders:
        if time.perf_counter() > deadline:
            whole = False
            break
        try:
            if os.stat(held.place).st_mtime_ns == held.changed:
                continue
            with os.scandir(held.place) as entries:
                came = [(entry.name, entry.is_dir()) for entry in entries if entry.name not in held.names]
        except FileNotFoundError, NotADirectoryError:
            continue  # it is gone, and what a row needs of it is looked for by itself
        except OSError:
            whole = False
            continue
        for name, is_folder in came:
            if name.startswith(".") or name == "__pycache__":
                continue
            if is_folder or name in _BUILDS or PurePosixPath(name).suffix in LANGUAGES:
                names.add(name if is_folder or name in _BUILDS else _called(f"{path}/{name}"))
                places.add(path)
                if name in _BUILDS:
                    builds.add(path)
    return _New(frozenset(names), frozenset(places), frozenset(builds), whole)


def _merged(parts: Sequence[_New | None]) -> _New:
    done = [part for part in parts if part is not None]
    return _New(
        frozenset().union(*(part.names for part in done)),
        frozenset().union(*(part.folders for part in done)),
        frozenset().union(*(part.builds for part in done)),
        len(done) == len(parts) and all(part.whole for part in done),
    )


def _peers(workspace: Workspace, now: _Map, package: str, deadline: float) -> bool | None:
    """Whether every file of a Java package has the size and time it had: another one could now declare the type."""
    for path in now.packages[package]:
        if time.perf_counter() > deadline:
            return None
        try:
            stat = os.stat(workspace.place(path))
        except OSError:
            return False
        if (stat.st_size, stat.st_mtime_ns) != now.files[path][:2]:
            return False
    return True


def _called(path: str) -> str:
    """The name an import gives a file."""
    stem = PurePosixPath(path).stem
    return folder(path).rpartition("/")[2] if stem == "__init__" else stem


def _lines(group: _Group, items: Sequence[_Item]) -> list[str]:
    lines: list[str] = []
    lead = None
    for item in items:
        if not item.lead:
            lines.append(item.piece)
        elif group.listed:
            lines += [item.piece] if item.lead == lead else [f"{item.lead}:", item.piece]
        elif item.lead == lead and len(lines[-1]) + len(item.piece) < _LINE_BYTES:
            lines[-1] += f", {item.piece}"
        else:
            lines.append(f"{item.lead} {item.piece}")
        lead = item.lead
    return lines


def _text(head: str, groups: Sequence[_Group], shown: Sequence[Sequence[_Item]], notes: Sequence[str]) -> str:
    lines = [head]
    parts = []
    for group, items in zip(groups, shown, strict=True):
        lines += _lines(group, items)
        if len(items) < group.total:
            parts.append(f"{group.label} {len(items)} of {_count(group.total, group.unit)}")
    if parts:
        lines.append(f"Shown in part: {', '.join(parts)}.")
    return "\n".join((*lines, *notes))


def _choose(now: _Map, limits: Limits, name: str, head: str, groups: Sequence[_Group]) -> list[list[_Item]]:
    """Each group's first rows in turn, as long as they fit the page and what a lookup may read."""
    chosen: list[list[_Item]] = [[] for _ in groups]
    files, others, ends = {name} & now.files.keys(), frozenset[str](), {name}
    base = sum(len(group.none.encode()) + 1 for group in groups if not group.total) + _NOTES
    left = limits.candidates
    for last in (False, True):
        turns = deque(number for number, group in enumerate(groups) if group.last is last)
        while turns and left:
            number = turns.popleft()
            if len(chosen[number]) == len(groups[number].items):
                continue
            left -= 1
            item = groups[number].items[len(chosen[number])]
            read, looked = files | {*item.same}, others | {*item.there, *item.named}
            both = ends | {item.row.source, item.row.target}
            proof = sum(now.files[path].size for path in read if now.files[path].digest)
            if len(read) > limits.reads or max(len(both), len(looked - read)) > limits.nodes or proof > limits.proof_bytes:
                continue
            chosen[number].append(item)
            if len(_text(head, groups, chosen, ()).encode()) + base > limits.page_bytes:
                chosen[number].pop()
                continue
            files, others, ends = read, looked, both
            turns.append(number)
    return chosen


def _group(limit: int, label: str, items: Iterable[_Item], **more: Any) -> _Group:
    some = list(items)
    return _Group(label, tuple(some[:limit]), len(some), **more)


def _linked(now: _Map, row: Link, kind: str, lead: str, piece: str, *, source: str = "", target: str = "", words: str = "") -> _Item:
    """A row for one link. ``source`` and ``target`` name what it stands for where that is not the two files."""
    facts = now.files[row.target].facts if row.target in now.files else None
    renamed = facts is not None and row.target.endswith((".java", *MARKDOWN))  # what it calls itself is part of the link
    also = (row.also,) if row.also else ()
    here = tuple(one for one in also if one in now.files)
    return _Item(
        Row(kind, source or row.source, target or row.target, row.source, row.line, words, here),
        lead,
        piece,
        same=(row.source, *((row.target,) if renamed else ()), *here),
        there=(row.target,),
        doubt=(_called(row.target), *(_called(one) for one in also if one not in now.files)),
        package=facts.package or "" if row.kind == PACKAGE and facts is not None else "",
    )


def _under(now: _Map, path: str, line: int) -> str:
    """The heading a document's line stands under."""
    facts = now.files[path].facts
    headings = facts.headings if facts is not None else ()
    at = bisect_right(headings, line, key=lambda one: one[0])
    return f' under "{_said(headings[at - 1][1], 80)}"' if at else ""


def _commits(
    now: _Map, label: str, lead: str, numbers: Sequence[int], target: str, what: str, witness: Mapping[int, str] | None = None
) -> list[_Group]:
    """The latest of these commits. On a folder's page each needs a ``witness``: a file of the folder that it changed and that may be named."""
    history = now.history
    if history is None or not history.commits:
        return []
    items = []
    for number in numbers[:_NODES]:
        one, seen = history.commits[number], (witness[number],) if witness is not None else ()
        subject = _said(one.subject, 160)
        row = Row("commit", one.id, target, words=subject, also=seen)
        items.append(_Item(row, lead, f"{one.id} {one.date} {subject}", named=seen, commit=True))
    none = "" if history.ended == "failed" else f"No {what} was found in {history.reach}."
    return [_Group(label, tuple(items), len(numbers), "commit", none, commits=True, listed=True)]


def _status(now: _Map, record: str) -> list[tuple[str, State]]:
    """What the tables say of a decision, or its own head where none lists it. Tables that differ are all given."""
    states = now.records.states.get(record, ())
    listed = [one for one in states if one[1].record]
    return list({one[1].words: one for one in reversed(listed)}.values())[::-1] if listed else list(states)


def _decisions(
    now: _Map,
    about: str,
    files: Collection[str],
    links: Iterable[Link],
    numbers: Sequence[int],
    witness: Mapping[int, str],
    *,
    unsure: bool,
) -> _Group:
    """The decisions a file or folder is tied to: a record names it, or a commit that changed it names the decision."""
    records = now.records
    found: dict[str, tuple[str, _Item]] = {}
    for link_ in links:
        if link_.source in records.ids and link_.source not in files and link_.source not in found:
            tie = _linked(now, link_, "decision", "", "")
            row = tie.row._replace(also=(link_.source, link_.target))
            found[link_.source] = f"names {link_.target} at {link_.source}:{link_.line}", tie._replace(row=row)
    history = now.history
    for number in numbers if history is not None else ():
        assert history is not None
        commit = history.commits[number].id
        for name in dict.fromkeys(DECISION.findall(history.commits[number].subject)):
            record = records.owner.get(name)
            if record is not None and record not in files and record not in found:
                row = Row("decision", name, about, record, also=(record, witness[number]), commit=commit)
                found[record] = (
                    f"is named by commit {commit}, which changed {about}",
                    _Item(row, "", "", (record,), named=(witness[number],), commit=True),
                )
    items = []
    for record, (how, tie) in found.items():
        name = records.ids[record] or record
        row = tie.row._replace(source=name, target=about)
        states = _status(now, record)
        for where, state in states:
            words = _said(state.words, 200)
            items.append(
                tie._replace(
                    row=row._replace(kind="status", path=where, line=state.line, words=words),
                    piece=f'{name} {how}. Its status in {where}:{state.line} is "{words}"',
                    same=tuple({*tie.same, where}),
                )
            )
        if not states:
            items.append(tie._replace(row=row, piece=f"{name} {how}."))
    none = "" if unsure else f"No decision record that names {about} was found among {_count(len(records.ids), 'record')}."
    if not records.ids:
        none = f"No decision records were found in the project's {_count(now.read.get('Markdown', 0), 'Markdown file')}."
    return _group(_NODES, "decisions", items, unit="statement", none=none, searched=_PAPERS)


def _record(now: _Map, path: str) -> tuple[list[_Group], list[str]]:
    """What is said about a decision, on its record's own page, and what cannot be said."""
    records = now.records
    name = records.ids[path] or path
    states = [
        _Item(
            Row("status", name, path, where, state.line, _said(state.words, 500)),
            "",
            f'{where}:{state.line} lists the status of {name} as "{_said(state.words, 500)}"'
            if state.record
            else f'The record itself says, at {where}:{state.line}: "{_said(state.words, 500)}"',
            (where,),
        )
        for where, state in records.states.get(path, ())
    ]
    said = list(records.replaced.get(path, ()))
    if name != path:  # where it is not the only one with its ID, the ID has the sentences, and none can be said to mean this one
        said += [(where, newer, older, one._replace(sure=False)) for where, newer, older, one in records.replaced.get(name, ())]
    replaced = [
        _Item(
            Row("replaces", newer, older, where, one.line, _said(one.words, 300)),
            "",
            f'{newer} replaces {older}, wholly or in part: "{_said(one.words, 300)}" ({where}:{one.line})',
            (where,),
        )
        for where, newer, older, one in said
        if one.sure
    ]
    unclear = {
        (where, one.line): _Item(
            Row("unclear", name, where, where, one.line),
            "",
            f"Not listed: {where}:{one.line} speaks of a replacement and does not plainly state one that involves {name}.",
            (where,),
        )
        for where, _newer, _older, one in said
        if not one.sure
    }
    delivered = [
        _Item(
            Row("delivered", name, commit, where, one.line, _said(one.words, 200)),
            "",
            f'{name} is recorded as delivered in {where}:{one.line}, commit {commit}: "{_said(one.words, 200)}"',
            (where,),
            commit=True,
        )
        for where, one, commit in now.delivered.get(name, ())
    ]
    groups = [
        _group(_NODES, "status", states, unit="statement", none=f"No status was found for {name}.", searched=_PAPERS),
        _group(
            _NODES,
            "replaces",
            replaced,
            unit="statement",
            none="" if unclear else f"No statement that {name} replaces a decision or is replaced was found.",
            searched=_PAPERS,
        ),
        _group(_NODES, "unclear", unclear.values(), unit="statement"),
        _group(_NODES, "delivery", delivered, unit="statement"),
    ]
    history = now.history
    if history is None:
        return groups, []
    if records.ids[path]:
        lead, what = f"Commits whose subject names {name}, newest first", f"commit subject that names {name}"
        groups += _commits(now, "commits that name it", lead, history.names.get(name, ()), name, what)
    return groups, [] if delivered else [f"{name}: implementation not verified."]


def _scope(now: _Map) -> list[str]:
    """What the scan read, for the foot of a page. What the look-up itself found out stands below it."""
    read = ", ".join(_count(number, f"{language} file") for language, number in sorted(now.read.items(), reverse=True))
    large = f"; {_count(now.large, 'file')} larger than {now.limit:,} bytes not read" if now.large else ""
    missed = f"; {_count(now.missed, 'file')} could not be read" if now.missed else ""
    git = "Git history is still being read."
    if now.history is not None:
        git = f"{'Git history read' if now.history.commits else 'No Git history'}: {now.history.reach}."
    return [
        f"Everything above comes from the scan at {now.at} of {read or 'no source files'}{large}{missed}, "
        f"and each file behind a row was checked just now. {git}",
        "A row is a reference written in a file or a commit. It says nothing about calls or test coverage. "
        "Not read: names in strings, full type names in Java code, web addresses, paths with backslashes and links to empty files.",
    ]


def _doubts(now: _Map, words: Collection[str], suffixes: tuple[str, ...], files: Collection[str]) -> list[str]:
    """Files that do not parse and hold the name, so whether they refer to it is not known."""
    unread = [
        path for path in now.links.unread if path.endswith(suffixes) and path not in files and not _words(now, path).isdisjoint(words)
    ]
    return [f"Not known: {_count(len(unread), 'file')} with the name could not be parsed."] if unread else []


def _loose(now: _Map, files: Collection[str], where: str, what: str) -> tuple[set[str], set[str], list[str]]:
    """The kinds of reference in these files, and to them, that could not be tied to one file: nothing can be said to be missing there."""
    out = Counter({kind: sum(now.links.open.get((kind, file), 0) for file in files) for kind in (IMPORT, PACKAGE, DOCUMENT)})
    back = Counter({kind: sum(now.links.unsure.get((kind, file), 0) for file in files) for kind in (IMPORT, PACKAGE, DOCUMENT)})
    notes = []
    if out.total():
        notes.append(f"Not shown: {_count(out.total(), 'reference')} in {where} that could not be tied to one project file.")
    if back.total():
        # A reference that may mean several files of a folder is counted for each, so there is no true number to give for a folder.
        notes.append(f"Not shown: {_count(back.total(), 'reference') if len(files) == 1 else 'references'} that may mean {what}.")
    return set(+out), set(+back), notes


def _runs(
    now: _Map, path: str, rows: Collection[Link], tests: Collection[Link], inside: Collection[str] = ()
) -> tuple[bool, bool, list[str]]:
    """For a package's own file that has no such rows: whether others, and whether tests, import something else under its folder. That runs
    this file too, so it cannot be said that none of them imports it. For a folder's page, the files ``inside`` it are no others."""
    above, own = folder(path), path.endswith("/__init__.py")
    found = {
        is_test(row.source)
        for name, some in (now.links.back.items() if own else ())
        if name.startswith(f"{above}/") and name != path
        for row in some
        if row.kind == IMPORT and row.source not in inside and row.source != path
    }
    others, by_tests = False in found and not rows, True in found and not tests
    told = [f"Files under {above} are imported, which runs its __init__.py too. That is not listed."] if others or by_tests else []
    return others, by_tests, told


def _words(now: _Map, path: str) -> frozenset[str]:
    facts = now.files[path].facts
    return facts.words if facts is not None else frozenset()


def _build(now: _Map, path: str) -> str | None:
    """The Maven or Gradle module a file or folder is in: the nearest folder with a build file."""
    while True:
        if any(f"{path}/{name}".lstrip("/") in now.files for name in _BUILDS):
            return path
        if not path:
            return None
        path = folder(path)


def _module(now: _Map, path: str) -> tuple[str, tuple[str, ...]]:
    """The dotted name of a Python file whose folders are all packages up to the root or `src`, and the files that make them so."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts[0] == "src" and len(parts) > 1:
        del parts[0]
    above, packages = folder(path), []
    for _ in parts[:-1]:
        packages.append(f"{above}/__init__.py")
        if packages[-1] not in now.files:
            return "", ()
        above = folder(above)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts), tuple(packages)


def _is(row: Row, piece: str, **more: Any) -> _Item:
    """A row of the first group: what the page's file or folder is."""
    return _Item(row, "", piece, **more)


def _bounds(name: str, module: str | None) -> tuple[str, ...]:
    """The folders where a new build file would put this file in another module than ``module``, or in one if it is in none."""
    found, above = [], folder(name)
    while above != module:
        found.append(above)
        if not above:
            break
        above = folder(above)
    return tuple(found)


def _build_file(now: _Map, path: str) -> str:
    return next(name for build in _BUILDS if (name := f"{path}/{build}".lstrip("/")) in now.files)


def _file_page(now: _Map, path: str) -> _Draft:
    facts, language = now.files[path].facts, LANGUAGES.get(PurePosixPath(path).suffix, "")
    out, back = now.links.forward.get(path, ()), now.links.back.get(path, ())
    head = f"{path}: a saved {f'{language} ' if language else ''}file in {folder(path) or 'the project folder'}"
    known_as = []
    if language == "Python" and (module := _module(now, path))[0]:
        known_as.append(_is(Row("module", path, module[0], also=module[1]), f"It is the module {module[0]}.", there=module[1]))
    if facts is not None and facts.package:
        row = Row("package", path, facts.package, path, facts.package_line)
        known_as.append(_is(row, f"It declares package {facts.package} (line {facts.package_line}).", same=(path,)))
    if language == "Java" and (build := _build(now, folder(path))) is not None:
        by = _build_file(now, build)
        piece = f"It is in the Maven or Gradle module of {by}."
        known_as.append(_is(Row("build", path, by, also=(by,)), piece, there=(by,), builds=_bounds(path, build)))
    code, count = language in {"Python", "Java"}, _count(now.read.get(language, 0), f"{language} file")
    groups = [_group(_NODES, "what it is", known_as, unit="statement")]
    loose, unsure, notes = _loose(now, {path}, path, "this file")
    if code:
        kind = "test imports" if is_test(path) else "imports"
        parsed = facts is not None and facts.parsed
        doubts = _doubts(now, {_called(path)}, (PurePosixPath(path).suffix,), {path})
        importers = [row for row in back if row.kind == IMPORT and not is_test(row.source)]
        tests = [row for row in back if row.kind != DOCUMENT and is_test(row.source)]
        peers = [row for row in back if row.kind == PACKAGE and not is_test(row.source)]
        named = [row for row in out if row.kind == PACKAGE]
        others, by_tests, told = _runs(now, path, importers, tests)
        known = not doubts and (parsed or language == "Python")  # what a Java file declares is known only from inside it
        peer = ", or names it in its own package," if language == "Java" else ""
        ways = {
            IMPORT: ("test imports", f"{path} is imported by the tests"),
            PACKAGE: ("test names", f"{path} is named, as a same-package candidate, by the tests"),
        }
        groups += [
            _group(
                _NODES,
                "imports",
                (_linked(now, row, kind, f"{path} imports", f"{row.target} (line {row.line})") for row in out if row.kind == IMPORT),
                none=f"No import of a project file was found in {path}." if parsed and IMPORT not in loose else "",
                searched=(language,),
                partial=bool(named) or PACKAGE in loose,  # to name a type of one's own package is to use it, without an import
                own=True,
            ),
            _group(
                _NODES,
                "imported by",
                (_linked(now, row, "imports", f"{path} is imported by", f"{row.source}:{row.line}") for row in importers),
                none=f"No import of {path} was found outside tests in the project's {count}."
                if known and not others and IMPORT not in unsure
                else "",
                searched=(language,),
                partial=bool(peers) or PACKAGE in unsure,
            ),
            _group(
                _NODES,
                "tests",
                (_linked(now, row, *ways[row.kind], f"{row.source}:{row.line}") for row in tests),
                none=f"No test that imports {path}{peer} was found in the project's {_count(now.tests.get(language, 0), f'{language} test file')}."
                if known and not by_tests and unsure.isdisjoint({IMPORT, PACKAGE})
                else "",
                searched=(language,),
            ),
        ]
        if language == "Java":
            groups += [
                _group(
                    _NODES,
                    "names",
                    (
                        _linked(now, row, "names", f"{path} names, as same-package candidates,", f"{row.target} (line {row.line})")
                        for row in named
                    ),
                ),
                _group(
                    _NODES,
                    "named by",
                    (
                        _linked(now, row, "names", f"{path} is named, as a same-package candidate, by", f"{row.source}:{row.line}")
                        for row in peers
                    ),
                ),
            ]
        notes += [*doubts, *told]
        if not parsed:
            notes.append(f"{path} was not parsed, so what it imports{' and who uses it' if language == 'Java' else ''} is not known.")
    history = now.history
    numbers = history.paths.get(path, ()) if history is not None else ()
    if path in now.records.ids:
        more, unknown = _record(now, path)
        groups += more
        notes += unknown
    if language == "Markdown" and facts is not None:
        own = now.records.ids.get(path, "")
        leads = {one.subject.partition("-")[0] for one in history.commits} if history is not None else set()
        said = [
            (what, line)
            for what, line in facts.mentions
            if what != own and (what[0] in "#hP" or DECISION.match(what) or what.partition("-")[0] in leads)
        ]
        groups += [
            _group(
                _NODES,
                "names",
                (_linked(now, row, "document", f"{path} names", f"{row.target} (line {row.line})") for row in out),
                none="" if DOCUMENT in loose else f"No name of a project file was found in {path}.",
                searched=_READ,
                own=True,
            ),
            _group(
                _NODES,
                "mentions",
                (
                    _Item(Row("mentions", path, what, path, line), f"{path} mentions", f"{what} (line {line})", (path,))
                    for what, line in said
                ),
                unit="reference",
            ),
        ]
    documents = [row for row in back if row.kind == DOCUMENT]
    groups.append(
        _group(
            _NODES,
            "documents",
            (
                _linked(now, row, "document", f"{path} is named in", f"{row.source}:{row.line}{_under(now, row.source, row.line)}")
                for row in documents
            ),
            none=""
            if DOCUMENT in unsure
            else f"No document that names {path} was found in the project's {_count(now.read.get('Markdown', 0), 'Markdown file')}.",
            searched=_PAPERS,
        )
    )
    if path not in now.records.ids:
        groups.append(_decisions(now, path, {path}, documents, numbers, dict.fromkeys(numbers, path), unsure=DOCUMENT in unsure))
    groups += _commits(now, "commits", f"Commits that changed {path}, newest first", numbers, path, f"commit that changed {path}")
    name = now.records.ids.get(path, "")
    names = (path, name) if now.records.owner.get(name) == path else (path,)
    return _Draft(names, head, groups, [*notes, *_scope(now)], (path,))


def _folder_page(now: _Map, path: str) -> _Draft:
    """A Maven or Gradle module with all it holds, a package with its own files, or else everything under a folder."""
    under = [name for name in now.files if name.startswith(f"{path}/")]
    direct = [name for name in under if folder(name) == path]
    module, reach = any(f"{path}/{name}" in now.files for name in _BUILDS), ""
    home = functools.cache(lambda above: _build(now, above))

    def unit(name: str) -> str:
        above = folder(name)
        found = home(above) if module else None
        return above if found is None else found

    def beyond(item: _Item, name: str) -> _Item:
        """A row that names another file's module holds as long as that module's build files do."""
        if not module:
            return item
        found = home(folder(name))
        return item._replace(there=(*item.there, *(() if found is None else (_build_file(now, found),))), builds=_bounds(name, found))

    known_as = []
    if module:
        files, by = [name for name in under if unit(name) == path], _build_file(now, path)
        known_as.append(_is(Row("build", path, by, also=(by,)), f"It is the Maven or Gradle module of {by}."))
    elif any(name.endswith(_CODE) for name in direct):
        files = direct
        packages = {facts.package: name for name in reversed(direct) if (facts := now.files[name].facts) is not None and facts.package}
        if len(packages) == 1:
            [(package, name)] = packages.items()
            facts = now.files[name].facts
            assert facts is not None
            holds = Row("package", path, package, name, facts.package_line)
            piece = f"It holds {name.removeprefix(f'{path}/')}, which declares package {package} (line {facts.package_line})."
            known_as.append(_is(holds, piece, same=(name,)))
        elif (own := f"{path}/__init__.py") in now.files:
            known_as.append(_is(Row("Python package", path, own, also=(own,)), f"It is a Python package, by {own}.", there=(own,)))
    else:
        files, reach = under, " in and under it"
    inside, only_tests = set(files), all(is_test(name) for name in files)
    relies: dict[str, Link] = {}
    used: dict[str, Link] = {}
    tests: dict[str, Link] = {}
    documents: dict[str, Link] = {row.source: row for row in now.links.back.get(path, ()) if row.source not in inside}
    names_others = named_by_others = False  # as types of their own package, which need no import
    for name in files:
        if only_tests or not is_test(name):
            for row in now.links.forward.get(name, ()):
                if row.kind == IMPORT and row.target not in inside:
                    relies.setdefault(unit(row.target), row)
                names_others |= row.kind == PACKAGE and row.target not in inside
        for row in now.links.back.get(name, ()):
            if row.kind == DOCUMENT:
                if row.source not in inside:
                    documents.setdefault(row.source, row)
            elif is_test(row.source):
                # An import says more than a name.
                better = row.source not in tests or (tests[row.source].kind, row.kind) == (PACKAGE, IMPORT)
                if better and (not is_test(name) or row.source not in inside):
                    tests[row.source] = row
            elif row.source not in inside:
                if row.kind == IMPORT:
                    used.setdefault(unit(row.source), row)
                else:
                    named_by_others = True

    def near(name: str) -> str:
        return name.removeprefix(f"{path}/") if name != path else "the folder"

    def of(one: str) -> str:
        return f"{one or 'the project folder'}: " if module else ""

    ways = {
        IMPORT: ("test imports", f"Files of {path} are imported by the tests"),
        PACKAGE: ("test names", f"Files of {path} are named, as same-package candidates, by the tests"),
    }
    code = [name for name in files if name.endswith(_CODE)]
    languages = tuple(sorted({LANGUAGES[PurePosixPath(name).suffix] for name in code}))
    doubts = _doubts(now, {_called(name) for name in code}, _CODE, inside) if code else []
    broken = [name for name in code if (facts := now.files[name].facts) is None or not facts.parsed]
    known = not doubts and not any(name.endswith(".java") for name in broken)
    package_file = f"{path}/__init__.py" if f"{path}/__init__.py" in inside else ""
    others, by_tests, told = _runs(now, package_file, used.values(), tests.values(), inside)
    aside = ", tests aside" if not only_tests and any(is_test(name) for name in files) else ""
    peer = ", or names it in its own package," if any(name.endswith(".java") for name in files) else ""
    loose, unsure, open_ = _loose(now, {path, *inside}, "its files", "it or one of its files")
    history = now.history.paths if now.history is not None else {}
    witness: dict[int, str] = {}  # for each commit a file of this page that it changed, one that is here if there is any
    for name in files:
        for number in history.get(name, ()):
            witness.setdefault(number, name)
    here = len(witness)
    for name in sorted(now.gone):
        if name.startswith(f"{path}/") and (reach or unit(name) == path):
            for number in now.gone[name]:
                witness.setdefault(number, name)
    numbers = sorted(witness)
    groups = [
        _group(_NODES, "what it is", known_as, unit="statement"),
        _group(
            _NODES,
            "relies on",
            (
                beyond(
                    _linked(
                        now,
                        row,
                        "relies on",
                        f"{path} relies on",
                        f"{of(one)}{row.target} (imported at {near(row.source)}:{row.line})",
                        source=path,
                        target=one,
                        words=row.target,
                    ),
                    row.target,
                )
                for one, row in sorted(relies.items())
            ),
            unit="module" if module else "folder",
            none="" if broken or IMPORT in loose else f"No import of a file outside it was found in {path}{aside}.",
            searched=languages,
            partial=bool(aside) or names_others or PACKAGE in loose,
        ),
        _group(
            _NODES,
            "used by",
            (
                beyond(
                    _linked(
                        now,
                        row,
                        "used by",
                        f"{path} is used by",
                        f"{of(one)}{row.source}:{row.line} (imports {near(row.target)})",
                        source=one,
                        target=path,
                        words=row.target,
                    ),
                    row.source,
                )
                for one, row in sorted(used.items())
            ),
            unit="module" if module else "folder",
            none=f"No import of a file in {path} was found outside it, tests aside."
            if known and not others and IMPORT not in unsure
            else "",
            searched=languages,
            partial=named_by_others or PACKAGE in unsure,
        ),
        _group(
            _NODES,
            "tests",
            (
                _linked(now, row, *ways[row.kind], f"{row.source}:{row.line} ({near(row.target)})", target=path, words=row.target)
                for row in sorted(tests.values(), key=lambda row: (row.kind, row.source))
            ),
            none=f"No test that imports a file of {path}{peer} was found."
            if known and not by_tests and unsure.isdisjoint({IMPORT, PACKAGE})
            else "",
            searched=languages,
        ),
        _group(
            _NODES,
            "documents",
            (
                _linked(
                    now,
                    row,
                    "document",
                    f"{path} is named in",
                    f"{source}:{row.line} ({near(row.target)}){_under(now, source, row.line)}",
                    target=path,
                    words=row.target,
                )
                for source, row in sorted(documents.items())
            ),
            none=""
            if DOCUMENT in unsure
            else f"No document that names {path} or a file in it was found in the project's {_count(now.read.get('Markdown', 0), 'Markdown file')}.",
            searched=_PAPERS,
        ),
        _decisions(now, path, inside, documents.values(), numbers, witness, unsure=DOCUMENT in unsure),
        *_commits(
            now, "commits", f"Commits that changed files of {path}, newest first", numbers, path, f"commit that changed {path}", witness
        ),
        _group(_MEMBERS, "members", (_Item(Row("member", path, name), f"{path} holds", name, there=(name,)) for name in files), last=True),
    ]
    notes = [*open_, *doubts, *told]
    if here < len(witness):
        said = "; today's build files say which module they fall in" if module else ""
        notes.append(f"Some of these commits changed only files that are not here now{said}.")
    if broken:
        notes.append(f"{len(broken)} of its files {'was' if len(broken) == 1 else 'were'} not parsed, so rows may be missing.")
    head = f"{path}: a folder ({_count(len(files), 'file')}{reach} when scanned)"
    builds = tuple(name for name in under if name.rpartition("/")[2] in _BUILDS) if module else ()
    return _Draft((path,), head, groups, [*notes, *_scope(now)], files, builds)
