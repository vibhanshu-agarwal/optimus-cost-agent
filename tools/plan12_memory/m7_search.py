"""Plan 12.22 v2, CP1: one preparation of the shipped turn, and what a model would be sent of it. Evaluation only; the product does not import
this.

The pack is the product's own, with or without the added one-line entries, and so is the request it is checked in: a larger one that does not
fit the model is measured on the pack the product would send instead."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from context_engine.retrieval import Ranked, Retrieval, Retriever
from optimus.agent.prompts import build_indexed_chat_input
from optimus.context.assembly import STATE_HEADER
from optimus.context.context_budget import BudgetPolicy
from optimus.context.memory_session import MemoryTurn, named_symbols

FUSED_DEPTH: Final = 150  # how far down the fused order the reach report looks
_FULLER: Final = {"signature": 1, "outline": 2, "body": 3, "required": 4}

Build = Callable[..., str]  # a request builder: today's, or the one that was measured with
Held = dict[tuple[str, tuple[str, ...], tuple[str, ...]], Retrieval]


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
    line: int | None = None


@dataclass(frozen=True)
class Prepared:
    text: str
    shown: tuple[Shown, ...]
    tokens: int
    blocked: str | None
    epoch: int | None  # None when the index did not answer and the turn went on without it
    ranked: tuple[Ranked, ...]
    retried: bool  # the request did not fit, so the product's smaller pack from the same preparation was sent
    refused: bool  # nor did that one, so nothing was
    total_ms: float
    files: Mapping[str, str] = field(default_factory=dict)  # the hashes an edit of a shown file is checked against
    whole: frozenset[str] = frozenset()  # the files shown from first byte to last, which alone may be overwritten
    search: Retrieval = field(default_factory=lambda: Retrieval("not asked"))  # what the store said last


class OneAnswer:
    """The shipped retriever, put to the store once per question. Keyword scores move for some seconds after a pass, while Redis clears the
    entries it replaced, so packs that each asked again could be compared on different rankings."""

    def __init__(self, inner: Retriever, held: Held) -> None:
        self._inner, self._held = inner, held
        self.last = Retrieval("not asked")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def retrieve(self, text: str, *, named_paths: Sequence[str] = (), named_symbols: Sequence[str] = ()) -> Retrieval:
        asked = text, tuple(named_paths), tuple(named_symbols)
        self.last = self._held.get(asked) or self._inner.retrieve(text, named_paths=named_paths, named_symbols=named_symbols)
        if self.last.state == "ok":
            self._held[asked] = self.last
        return self.last


# what a conversation without earlier turns carries; the delivery check compares it with what is really sent
NO_HISTORY: Final = f"{STATE_HEADER}\nView: exact turns: none; summarized turns: none; omitted turns: none."


def chat_request(turn: MemoryTurn, task: str, text: str, *, results: str = "", build: Build = build_indexed_chat_input) -> str:
    """A Chat turn's request, as the runner builds it for a new conversation: the first, or with `results` one after a search."""
    notes = turn.dependencies
    return build(
        task,
        workspace_context=text,
        conversation_envelope=NO_HISTORY,
        repo_map=turn.repo_map(),
        index_results=results,
        tools_enabled=True,
        dependency_context="" if notes is None else notes.section_text,
        deps_enabled=notes is not None,
    )


def shown_in(manifest: Mapping[str, Any]) -> tuple[Shown, ...]:
    return tuple(
        Shown(row["path"], row["symbol"] if row["kind"] == "symbol" else None, row["file_hash"], row["disclosure"], row["start_line"])
        for row in manifest.get("selected", ())
        if row["disclosure"] != "omitted"
    )


def prepare(
    turn: MemoryTurn,
    task: str,
    profile: Profile,
    extra: int = 0,
    held: Held | None = None,
    *,
    build: Build = build_indexed_chat_input,
) -> Prepared:
    """`extra` is what ships at 0. Preparations that share `held` work from one answer of the store."""
    shipped = turn._retriever
    turn._retriever = search = OneAnswer(shipped, {} if held is None else held)  # type: ignore[assignment]
    started = time.perf_counter()
    try:
        context = turn.assemble(
            run_id="m7",
            task=task,
            selection_text=task,
            model_id=profile.name,
            estimate=profile.estimate,
            usable_input_tokens=profile.usable_input,
            pack_budget=replace(profile.budget, extra_signatures=extra),
        )
    finally:
        turn._retriever = shipped

    def fits(text: str) -> bool:
        return profile.estimate(chat_request(turn, task, text, build=build)) <= profile.usable_input

    text, blocked = context.text, context.blocking_stop_reason
    retried = refused = False
    if blocked is None and not fits(text):
        retried = context.fallback_text is not None and fits(context.fallback_text)
        refused = not retried
        if retried:
            text = context.fallback_text or ""
            context = turn.record_fit_retry() or context
    total = time.perf_counter() - started
    manifest = turn.manifest if blocked is None else {}
    nothing = refused or blocked is not None
    return Prepared(
        "" if refused else text,
        () if refused else shown_in(manifest),
        0 if refused else manifest.get("budget", {}).get("tokens", 0),
        blocked,
        manifest.get("retrieval", {}).get("generation"),
        search.last.ranked,
        retried,
        refused,
        round(total * 1000, 3),
        {} if nothing else dict(context.file_sha256s),
        frozenset() if nothing else context.whole_paths,
        search.last,
    )


def dropped(before: Prepared, after: Prepared) -> list[str]:
    """What `before` showed and `after` does not, or shows less of."""
    left = {(row.path, row.symbol, row.line): _FULLER[row.disclosure] for row in after.shown}
    return [
        row.path + (f"::{row.symbol}" if row.symbol else "")
        for row in before.shown
        if left.get((row.path, row.symbol, row.line), 0) < _FULLER[row.disclosure]
    ]


def explicit(task: str, prepared: Prepared) -> tuple[set[str], set[str]]:
    """What the task named itself: the files shown whole for it, and its symbols."""
    return {row.path for row in prepared.shown if row.disclosure == "required"}, set(named_symbols(task))
