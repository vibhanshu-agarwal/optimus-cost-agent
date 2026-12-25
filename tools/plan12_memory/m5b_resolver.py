"""Plan 12.21 CP1's candidate: which places in the workspace statically use one definition.

`refs("path::Owner.name", ...)` reads admitted source through the caller's guarded `read`, keeps files that hold the name, and asks the
language's binder about each occurrence. A binder claims a use only when one declaration can own it. A competing binding, an unread
supertype or a missing type makes the site `ambiguous`, and a form it does not follow is `unresolved`. The JVM and mypy are never used.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

from optimus.context.index_tools import LITERAL_BYTES, _bounded
from tools.plan12_memory.m5b_score import Place, Site

SCAN_SECONDS: Final = 5.0
MASKED: Final = "basis not precise enough to claim"
SUFFIXES: Final = {".py": "python", ".java": "java"}


class Stopped(Exception):
    """A limit was reached or the turn was cancelled."""


class Unparsed(Exception):
    """A file the language's own parser refuses."""


@dataclass(frozen=True)
class Found:
    """What an expression or name means. `ref` ignores the doubts; `doubt` is why it may still be something else, and `lost` names the
    unread supertype when that is the only doubt."""

    ref: Any = None
    doubt: str = ""
    lost: str = ""

    def doubted(self, doubt: str, lost: str = "") -> Found:
        if not doubt or (self.doubt and not self.lost):
            return self
        return Found(self.ref, doubt, lost)


class Unknown(str):
    """A ref that is not known, saying why. `form` marks a form the binder does not follow."""

    form = False


class Unsupported(Unknown):
    form = True


class External(str):
    """A ref to something without workspace source."""


class Elsewhere(str):
    """A ref to something that is certainly not a function, class or method of the workspace."""


class Binder(Protocol):
    def __init__(self, workspace: Workspace, target: Target) -> None: ...

    def declaration(self) -> tuple[list[int], str]: ...

    def possible(self, path: str, data: bytes) -> bool: ...

    def sites(self, path: str, data: bytes) -> Iterator[Site | Place]: ...


@dataclass(frozen=True)
class Target:
    path: str
    qualified: str

    @property
    def id(self) -> str:
        return f"{self.path}::{self.qualified}"

    @property
    def name(self) -> str:
        return self.qualified.rpartition(".")[2]

    @property
    def owner(self) -> str:
        return self.qualified.rpartition(".")[0]


@dataclass
class Workspace:
    """Guarded reads under one budget and one clock."""

    names: tuple[str, ...]
    reader: Callable[[str], bytes | None]
    clock: Callable[[], float]
    cancelled: Callable[[], bool]
    budget: int
    started: float
    spent: int = 0
    held: dict[str, Any] = field(default_factory=dict)  # facts of files read for a declaration or a supertype
    _ends: dict[str, list[str]] = field(default_factory=dict)

    def check(self) -> None:
        if self.cancelled():
            raise Stopped("the turn was cancelled")
        if self.clock() - self.started > SCAN_SECONDS:
            raise Stopped("the time limit")

    def read(self, path: str) -> bytes | None:
        self.check()
        if self.spent > self.budget:
            raise Stopped("the size limit")
        data = self.reader(path)
        self.spent += len(data or b"")
        return data

    def ending(self, suffix: str) -> list[str]:
        """Listed paths that end in these path parts."""
        if not self._ends:
            for path in self.names:
                self._ends.setdefault(path.rpartition("/")[2], []).append(path)
        found = self._ends.get(suffix.rpartition("/")[2], [])
        return [path for path in found if path == suffix or path.endswith("/" + suffix)]


@dataclass
class Answer:
    target: Target
    lines: list[int]
    overrides: str
    sites: list[Site]
    elsewhere: set[Place]
    read: int
    listed: int
    unread: list[str]
    failed: list[str]
    unvisited: int
    unlisted: int
    stopped: str
    seconds: float
    spent: int

    @property
    def complete(self) -> bool:
        return not (self.stopped or self.unread or self.failed or self.unlisted)

    @property
    def text(self) -> str:
        return self.render(frozenset())

    def render(self, masked: frozenset[str]) -> str:
        if not self.lines:
            return _bounded([f"REFS {self.target.id}", "No declaration of that name in that file as it is now.", self._coverage()])
        shown = [
            site._replace(status="ambiguous", detail=MASKED) if site.status == "resolved" and site.basis in masked else site
            for site in self.sites
        ]
        totals = Counter(site.status for site in shown)
        statements = sum(site.statement and site.status == "resolved" for site in shown)
        order = {"resolved": 0, "ambiguous": 1, "unresolved": 2}
        rows = [
            f"{site.path}:{site.line} {site.status} {site.basis}" + (f"; {site.detail}" if site.detail else "")
            for site in sorted(shown, key=lambda site: (order[site.status], site.statement, site))
        ]
        return _bounded(
            [
                f"REFS {self.target.id}: static uses in workspace source; runtime overrides are not followed.",
                f"Declared at line {', '.join(map(str, self.lines))}" + (f"; overrides {self.overrides}." if self.overrides else "."),
                self._coverage(),
                f"Totals: {totals['resolved']} resolved ({statements} import statements), {totals['ambiguous']} ambiguous, "
                f"{totals['unresolved']} unresolved, {len(self.elsewhere)} bound to something else.",
                *dict.fromkeys(rows),
            ]
        )

    def _coverage(self) -> str:
        parts = [f"Scope: read {self.read} of {self.listed} admitted source files now"]
        if self.stopped:
            parts.append(f"stopped by {self.stopped} with {self.unvisited} not visited")
        if self.unread:
            parts.append(f"{len(self.unread)} could not be read as text")
        if self.failed:
            parts.append(f"{len(self.failed)} could not be parsed")
        if self.unlisted:
            parts.append(f"{self.unlisted} folders could not be listed")
        return "; ".join(parts) + ("." if self.complete else ". Other uses may exist there.")


def word(name: str) -> re.Pattern[bytes]:
    """The name as a whole word; a neighbouring non-ASCII letter is left for the parser to judge."""
    return re.compile(rb"(?<![\w$])" + re.escape(name.encode()) + rb"(?![\w$])")


def refs(
    selector: str,
    *,
    listing: Callable[[], Sequence[str]],
    read: Callable[[str], bytes | None],
    clock: Callable[[], float] = time.monotonic,
    cancelled: Callable[[], bool] = lambda: False,
    unlisted: Callable[[], int] = lambda: 0,
    budget: int = LITERAL_BYTES,
) -> Answer:
    from tools.plan12_memory.m5b_resolve_java import JavaBinder  # noqa: PLC0415 - the binders use this module's types
    from tools.plan12_memory.m5b_resolve_python import PythonBinder  # noqa: PLC0415

    path, _, qualified = selector.rpartition("::")
    target = Target(path.strip('"'), qualified)
    suffix = next((ending for ending in SUFFIXES if target.path.endswith(ending)), "")
    names = tuple(name for name in listing() if suffix and name.endswith(suffix))
    started = clock()
    workspace = Workspace(names, read, clock, cancelled, budget, started)
    answer = Answer(target, [], "", [], set(), 0, len(names), [], [], len(names), 0, "", 0.0, 0)
    pattern, needle = word(target.name), target.name.encode()
    try:
        workspace.check()
        binder: Binder = (JavaBinder if suffix == ".java" else PythonBinder)(workspace, target)
        answer.lines, answer.overrides = binder.declaration()
        for path in names if answer.lines else ():
            data = workspace.read(path)
            answer.unvisited -= 1
            if data is None:
                answer.unread.append(path)
                continue
            answer.read += 1
            if needle not in data or pattern.search(data) is None or not binder.possible(path, data):
                continue
            try:
                data.decode("utf-8")
                for found in binder.sites(path, data):
                    if isinstance(found, Site):
                        answer.sites.append(found)
                    else:
                        answer.elsewhere.add(found)
            except UnicodeDecodeError:
                answer.unread.append(path)
            except Unparsed:
                answer.failed.append(path)
    except Stopped as stop:
        answer.stopped = str(stop)
    answer.unlisted = unlisted()
    answer.seconds = clock() - started
    answer.spent = workspace.spent
    return answer


def identity_of(ref: Any) -> str | None:
    """`path::Owner.name` of a declaration, None for anything a selector cannot name."""
    return None if isinstance(ref, str) else getattr(ref, "id", None)


def judged(target: Target, found: Found, identity: str | None, place: Place, basis: str, *, statement: bool = False) -> Site | Place:
    """The row for one occurrence, or its place alone when it is certainly something else."""
    ref = found.ref
    row = Site(*place, "ambiguous", basis, statement=statement)
    if isinstance(ref, External) and found.doubt:
        return row._replace(detail=found.doubt)
    if isinstance(ref, External):
        return row._replace(status="unresolved", detail=f"external {ref}")
    if isinstance(ref, Unknown):
        return row._replace(status="unresolved" if ref.form else "ambiguous", detail=found.doubt or str(ref))
    if identity == target.id:
        return row._replace(detail=found.doubt, lost_to=found.lost) if found.doubt else row._replace(status="resolved")
    if found.doubt and not found.lost:
        return row._replace(detail=found.doubt)
    return place
