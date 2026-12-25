"""Plan 12.22 CP1: the search changes under test, wrapped around the shipped turn. Evaluation only; the product does not import this.

A turn's own retriever is replaced for the one preparation being measured, so the shipped policy, epoch, reader and packer do everything
they always do, and the explicit SEARCH tool keeps the shipped retriever. The setup with nothing in it is exactly what ships.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any, Final, TypeVar
from unittest.mock import patch

from context_engine import context_pack
from context_engine.code_index import path_id, split_terms
from context_engine.context_pack import SECTION_BODIES, SECTION_SIGNATURES, SIGNATURE_SHARE
from context_engine.index_worker import StorageRefusedError, StorageUnavailableError
from context_engine.pack_utility import Candidate, select
from context_engine.repo_map import MapFile, imports_of, neighbours
from context_engine.retrieval import _KIND_ORDER, CatalogueFile, Hit, Ranked, Retrieval, Retriever, fuse, lexical_terms
from optimus.context.context_budget import HARD_MAX_TOKENS, PACK_SHARE, BudgetPolicy
from optimus.context.memory_session import MemoryTurn, named_symbols
from tools.plan12_memory.m7_probe import matching

FUSED_DEPTH = 150  # how far down the fused order grouping looks for files
SEEDS: Final = 4
LINK_MATCHES: Final = 3
ADDED_WEIGHTS: Final = {"files": 1.0, "links": 0.5}
CHANNEL_K: Final = 100
LOOKUPS = 20  # one turn's allowance for both changes together, whichever runs out first
WAIT_SECONDS = 0.180
LEGACY_GROWN_TOKENS: Final = 24_576

T = TypeVar("T")


@dataclass(frozen=True)
class Setup:
    files: int = 0  # group by file: how many files are looked up, and the new matches each may add
    per_file: int = 0
    links: int = 0  # follow links: how many linked files are looked up
    share: float = SIGNATURE_SHARE  # pack detail: the part of the optional room signatures may take
    extra: int = 0  # capacity: more optional tokens


@dataclass(frozen=True)
class Profile:
    name: str
    budget: BudgetPolicy
    usable_input: int
    estimate: Callable[[str], int]


@dataclass(frozen=True)
class Shown:
    path: str
    symbol: str | None  # None for a file or a document section
    file_hash: str
    disclosure: str


@dataclass(frozen=True)
class Prepared:
    text: str  # the shipped rendering; extra capacity is counted in `shown` and `tokens` and not rendered
    shown: tuple[Shown, ...]
    tokens: int
    blocked: str | None
    epoch: int | None
    ranked: tuple[Ranked, ...]
    dropped: tuple[str, ...]  # shipped candidates the change lost: always empty, or the change is wrong
    stopped: tuple[str, ...]  # why optional lookups stopped early
    lookups: int
    extra_ms: float  # what the change made the turn wait
    total_ms: float


class Cut(Exception):
    """Optional work stopped; the message says why."""


class Lane:
    """One optional request at a time for a whole session. A late reply is dropped, and nothing queues behind it."""

    def __init__(self) -> None:
        self._pool = ThreadPoolExecutor(1, thread_name_prefix="m7-lookup")
        self._last: Future[Any] | None = None

    def __enter__(self) -> Lane:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._pool.shutdown(wait=True)

    def ask(self, call: Callable[[], T], seconds: float) -> T:
        if self._last is not None and not self._last.done():
            raise Cut("busy")
        if seconds <= 0:
            raise Cut("time")
        self._last = future = self._pool.submit(call)
        try:
            return future.result(timeout=seconds)
        except TimeoutError:
            raise Cut("time") from None
        except StorageRefusedError as refused:
            raise Cut(f"refused:{refused.code}") from None
        except StorageUnavailableError:
            raise Cut("unavailable") from None


class OneAnswer:
    """The shipped retriever, put to the store once per question. Keyword scores move for some seconds after a pass, while Redis clears the
    entries it replaced, so setups that each asked again could be compared on different rankings."""

    def __init__(self, inner: Retriever, held: dict[tuple[str, tuple[str, ...], tuple[str, ...]], Retrieval]) -> None:
        self._inner, self._held = inner, held

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def retrieve(self, text: str, *, named_paths: Sequence[str] = (), named_symbols: Sequence[str] = ()) -> Retrieval:
        asked = text, tuple(named_paths), tuple(named_symbols)
        if asked not in self._held:
            answer = self._inner.retrieve(text, named_paths=named_paths, named_symbols=named_symbols)
            if answer.state != "ok":
                return answer
            self._held[asked] = answer
        return self._held[asked]


class Augmented:
    """One turn's retriever. The packer may call it again after a repair, so its lookups, its wait and its answers belong to the turn."""

    def __init__(
        self,
        inner: Retriever,
        storage: Any,
        setup: Setup,
        *,
        lane: Lane,
        read: Callable[[str], bytes | None],
        catalogue: Callable[[int, bool], Sequence[CatalogueFile] | None],
    ) -> None:
        self._inner, self._storage, self._setup = inner, storage, setup
        self._lane, self._read, self._catalogue = lane, read, catalogue
        self._answers: dict[tuple[int, str], list[Hit]] = {}
        self._linked: dict[tuple[int, tuple[str, ...]], list[str]] = {}
        self.base = self.last = Retrieval("not asked")
        self.stopped: list[str] = []
        self.lookups = 0
        self.spent = 0.0

    def retrieve(self, text: str, *, named_paths: Sequence[str] = (), named_symbols: Sequence[str] = ()) -> Retrieval:
        self.base = self.last = base = self._inner.retrieve(text, named_paths=named_paths, named_symbols=named_symbols)
        files, links = self._setup.files, self._setup.links
        if base.state != "ok" or base.epoch is None or not (files or links):
            return base
        self.stopped = []
        terms = set(lexical_terms(text))
        known = {item.hit.id for item in base.ranked}
        ordered = list(dict.fromkeys(item.hit.path for item in base.ranked[:FUSED_DEPTH]))
        added: dict[str, list[Hit]] = {}
        said: dict[str, str] = {}
        grouped = ordered[: min(files, LOOKUPS - links)]
        if files:  # links keep their own share of the lookups and of the wait
            until = WAIT_SECONDS * (LOOKUPS - links) / LOOKUPS
            added["files"], said["files"] = self._take(grouped, self._setup.per_file, base.epoch, terms, known, until)
        if links:
            try:
                paths = self._neighbours(base, ordered[:SEEDS], set(grouped), terms)[:links]
            except Cut as cut:
                self.stopped.append(str(cut))
                added["links"], said["links"] = [], f"0 results, stopped: {cut}"
            else:
                added["links"], said["links"] = self._take(paths, LINK_MATCHES, base.epoch, terms, known, WAIT_SECONDS)
        self.last = replace(base, ranked=_merged(base, added, set(named_paths), set(named_symbols)), channels={**base.channels, **said})
        return self.last

    def _timed(self, call: Callable[[], T], until: float) -> T:
        started = time.perf_counter()
        try:
            return self._lane.ask(call, until - self.spent)
        finally:
            self.spent += time.perf_counter() - started

    def _take(self, paths: Sequence[str], limit: int, epoch: int, terms: set[str], known: set[str], until: float) -> tuple[list[Hit], str]:
        found: list[Hit] = []
        for done, path in enumerate(paths):
            try:
                rows = self._symbols(epoch, path, until)
            except Cut as cut:
                self.stopped.append(str(cut))
                return found, f"{len(found)} results, stopped after {done} of {len(paths)} files: {cut}"
            found += [hit for hit in matching(rows, terms, len(rows)) if hit.id not in known][:limit]
        return found, f"{len(found)} results"

    def _symbols(self, epoch: int, path: str, until: float) -> list[Hit]:
        if (epoch, path) not in self._answers:
            if self.lookups == LOOKUPS:
                raise Cut("lookups")
            asked = {"mode": "path", "epoch": epoch, "path_id": path_id(path), "k": CHANNEL_K, "kinds": ["symbol"]}
            self.lookups += 1
            records = self._timed(lambda: self._storage.call("query", **asked)["records"], until)
            self._answers[epoch, path] = [Hit.from_wire(record) for record in records]
        return self._answers[epoch, path]

    def _neighbours(self, base: Retrieval, seeds: Sequence[str], grouped: set[str], terms: set[str]) -> list[str]:
        """Files the seeds import or are imported by, best match first. Both ends must still be admitted and hold the bytes that were indexed."""
        if not base.coverage.get("complete"):
            raise Cut("the index is not complete")
        epoch = base.epoch
        assert epoch is not None
        if (epoch, tuple(seeds)) in self._linked:
            return self._linked[epoch, tuple(seeds)]
        listed = self._catalogue(epoch, True)
        if listed is None:
            raise Cut("the catalogue is not ready")
        files = {item.path: item for item in listed}

        def current(path: str) -> bool:
            data = self._read(path)
            return path in files and data is not None and hashlib.sha256(data).hexdigest() == files[path].file_hash

        def score(path: str) -> tuple[int, str]:
            return -len(terms & set(split_terms([path, files[path].description or ""]).split())), path

        def follow() -> list[str]:
            unchanged = [path for path in seeds if current(path)]
            linked = neighbours([MapFile(item.path, imports_of(item.description)) for item in listed], unchanged)
            chosen: list[str] = []
            for path in sorted((path for path in linked if path not in seeds and path not in grouped), key=score):
                if len(chosen) == self._setup.links:
                    break
                if current(path):
                    chosen.append(path)
            return chosen

        self._linked[epoch, tuple(seeds)] = found = self._timed(follow, WAIT_SECONDS)
        return found


def _merged(base: Retrieval, added: Mapping[str, Sequence[Hit]], paths: set[str], symbols: set[str]) -> tuple[Ranked, ...]:
    """Every shipped candidate with its shipped score. The quota picks and the exact named symbols lead, in their shipped order; the rest,
    old and new, go by score with fusion's own ties."""

    def order(item: Ranked) -> tuple[float, bool, int, str, int, str]:
        hit = item.hit
        return -round(item.score, 12), hit.path not in paths, _KIND_ORDER.get(hit.kind, 3), hit.path, hit.start_line or 0, hit.id

    leads = {
        item.hit.id for item in base.ranked if item.hit.id in base.protected or ("structure" in item.ranks and item.hit.symbol in symbols)
    }
    rest = [item for item in base.ranked if item.hit.id not in leads]
    return (
        *(item for item in base.ranked if item.hit.id in leads),
        *sorted([*rest, *fuse(added, weights=ADDED_WEIGHTS)], key=order),
    )


# --- one measured preparation ---------------------------------------------------------------------------------------------

_Phase = tuple[Sequence[Candidate], Sequence[Candidate], Mapping[str, Any]]


def _grown(phases: Mapping[str, _Phase], extra: int, share: float, headroom: int) -> tuple[dict[str, str], int]:
    """More room for the pack just chosen: all of it stays, and the shipped fill goes on over the rest, as Plan 12.15 grows a legacy pack.
    Room signatures leave goes to bodies. What each newly shown id is shown as, and the tokens added, never past `headroom`."""
    shown: dict[str, str] = {}
    added = 0
    for header, disclosure in ((SECTION_SIGNATURES, "signature"), (SECTION_BODIES, "body")):
        if header not in phases:
            continue
        pool, picked, how = phases[header]
        estimate = how["estimate"]

        def tokens(chosen: Sequence[Candidate], header: str = header, estimate: Callable[[str], int] = estimate) -> int:
            return estimate("\n".join([header, *(item.text for item in sorted(chosen, key=lambda item: item.ordinal))])) if chosen else 0

        held = tokens(picked)
        more = int(min(extra, headroom) * share) if disclosure == "signature" else min(extra - added + how["room"] - held, headroom - added)
        chosen = select(header, pool, **{**how, "room": held + max(more, 0), "seed": picked})
        added += tokens(chosen) - held
        shown.update((item.id, disclosure) for item in chosen)
    return shown, added


def _headroom(profile: Profile, tokens: int) -> int:
    """What the policies still allow: the default profile's own cap, raised for this comparison, or ADR-049's hard ceiling."""
    if profile.budget.target is None:
        return min(int(profile.usable_input * PACK_SHARE), LEGACY_GROWN_TOKENS) - tokens
    return HARD_MAX_TOKENS - tokens


def prepare(turn: MemoryTurn, task: str, profile: Profile, setup: Setup, lane: Lane, *, run_id: str = "m7") -> Prepared:
    shipped = turn._retriever
    search = Augmented(shipped, turn._scope.storage, setup, lane=lane, read=turn._read, catalogue=shipped._catalogue)
    phases: dict[str, _Phase] = {}

    def watched(header: str, candidates: Sequence[Candidate], **how: Any) -> list[Candidate]:
        chosen = select(header, candidates, **how)
        phases[header] = (candidates, chosen, how)  # the last call for a section is the one rendered
        return chosen

    turn._retriever = search  # type: ignore[assignment]
    started = time.perf_counter()
    try:
        with patch.object(context_pack, "SIGNATURE_SHARE", setup.share), patch.object(context_pack, "select", watched):
            context = turn.assemble(
                run_id=run_id,
                task=task,
                selection_text=task,
                model_id=profile.name,
                estimate=profile.estimate,
                usable_input_tokens=profile.usable_input,
                pack_budget=profile.budget,
            )
    finally:
        turn._retriever = shipped
    total = time.perf_counter() - started
    manifest = turn.manifest if context.blocking_stop_reason is None else {}
    shown = {
        (row["path"], row["symbol"], row["start_line"]): Shown(
            row["path"], row["symbol"] if row["kind"] == "symbol" else None, row["file_hash"], row["disclosure"]
        )
        for row in manifest.get("selected", ())
        if row["disclosure"] != "omitted"
    }
    tokens = manifest.get("budget", {}).get("tokens", 0)
    if setup.extra and phases:
        more, added = _grown(phases, setup.extra, setup.share, _headroom(profile, tokens))
        tokens += added
        hits = {item.hit.id: item.hit for item in search.last.ranked}
        for identity, disclosure in more.items():
            hit = hits[identity]
            shown[hit.path, hit.symbol, hit.start_line] = Shown(
                hit.path, hit.symbol if hit.kind == "symbol" else None, hit.file_hash, disclosure
            )
    kept = {item.hit.id for item in search.last.ranked}
    return Prepared(
        context.text,
        tuple(shown.values()),
        tokens,
        context.blocking_stop_reason,
        manifest.get("retrieval", {}).get("generation"),
        search.last.ranked,
        tuple(item.hit.id for item in search.base.ranked if item.hit.id not in kept),
        tuple(search.stopped),
        search.lookups,
        round(search.spent * 1000, 3),
        round(total * 1000, 3),
    )


def explicit(task: str, prepared: Prepared) -> tuple[set[str], set[str]]:
    """What the task named itself: the files shown whole for it, and its symbols."""
    return {row.path for row in prepared.shown if row.disclosure == "required"}, set(named_symbols(task))
