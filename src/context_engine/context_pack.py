"""The context pack (Plan 12.10 Task 4; ADR-038): pure, so the same inputs always give the same text.

Order is required evidence, then optional context by progressive disclosure: signatures and descriptions, then verified bodies. A
body comes from the host's reader, and only if the file on disk still has the bytes the index saw; an item whose file changed is left
out and reported, so a stale or other-branch record never becomes current evidence. Required evidence that cannot fit makes the pack
incomplete rather than quietly smaller. The repository map is the caller's: it belongs in the stable prefix, not here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Literal

from .file_outline import build_outline
from .pack_utility import Candidate, select
from .retrieval import Hit, Ranked, lexical_terms

SIGNATURE_SHARE: Final = 0.25  # of what optional context has; bodies get the rest
REQUIRED_FLOOR_TOKENS: Final = 1024  # optional room kept above required text when there is room for it (Plan 12.14)
SECTION_REQUIRED: Final = "--- required files ---"
SECTION_SIGNATURES: Final = "--- relevant symbols and sections (from the index) ---"
SECTION_BODIES: Final = "--- verified excerpts (read from disk now) ---"


@dataclass(frozen=True)
class Selected:
    """One item the pack shows or left out, for the manifest. Never holds a body."""

    path: str
    kind: str
    symbol: str | None
    file_hash: str
    start_line: int | None
    end_line: int | None
    disclosure: str  # "required", "outline", "signature", "body" or "omitted"
    score: float = 0.0
    ranks: Mapping[str, int] = field(default_factory=dict)
    reason: str = ""


@dataclass(frozen=True)
class Pack:
    text: str
    tokens: int
    budget_tokens: int
    selected: tuple[Selected, ...]
    file_sha256s: Mapping[str, str]
    missing_required: tuple[str, ...] = ()
    stale_paths: tuple[str, ...] = ()
    outline: Mapping[str, object] | None = None  # Plan 12.14: the overflow outline's body-free metadata, when the pack carries one
    legacy_text: str | None = (
        None  # Plan 12.15: the legacy selection alone, when the pack grew past it; sent only if this pack does not fit
    )
    legacy_selected: tuple[Selected, ...] | None = None  # Plan 12.15: that selection's own manifest rows, recorded when it is the one sent
    legacy_file_sha256s: Mapping[str, str] | None = None  # and its own files
    fallback: Literal["legacy", "without-added"] = "legacy"  # Plan 12.22 v2: which pack `legacy_text` is; today's whole one had no other
    added_tokens: int = 0  # Plan 12.22 v2: what the added one-line entries take of `tokens`
    required_overflow: bool = False
    oversized_required: tuple[str, ...] = ()
    unreadable_required: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        return not self.missing_required


def chosen_budget(ceiling: int, target: int, required: int) -> int:
    """Plan 12.14: the soft target, never below the required text plus a floor of optional room, never above the hard ceiling."""
    return min(ceiling, max(required + min(REQUIRED_FLOOR_TOKENS, ceiling - required), target))


def _excerpt(data: bytes, hit: Hit) -> str | None:
    if hit.start_line is None or hit.end_line is None:
        return None
    try:
        lines = data.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return None
    return "\n".join(lines[max(hit.start_line - 1, 0) : hit.end_line])


def _where(hit: Hit) -> str:
    return f"{hit.path}:{hit.start_line}-{hit.end_line}" if hit.start_line is not None else hit.path


def _signature_line(hit: Hit) -> str | None:
    summary = hit.signature or hit.description or hit.prose
    if summary is None and hit.symbol is None:
        return None
    label = hit.symbol or hit.kind
    return f"{_where(hit)} {label}: {' '.join((summary or '').split())}".rstrip(": ")


def assemble_pack(
    *,
    required: Sequence[str],
    ranked: Sequence[Ranked],
    read: Callable[[str], bytes | None],
    estimate: Callable[[str], int],
    budget_tokens: int,
    policy: str = "baseline",
    task: str = "",
    protected: Sequence[str] = (),
    target_tokens: int | None = None,
    overview_path: str | None = None,
    legacy_tokens: int | None = None,
    extra_signature_tokens: int = 0,
) -> Pack:
    """`read` returns the file's current bytes, or None when policy no longer admits it. `estimate` is the route's token estimator.
    `policy` chooses which optional items fill each phase (pack_utility); `task` gives its terms and `protected` the quota places.
    With `target_tokens` (Plan 12.14), `budget_tokens` is the hard ceiling C: required text that fits it is whole, and optional room is
    chosen_budget(C, target, required) less the required text. Without it, `budget_tokens` is the whole budget, as before.
    `overview_path` (Plan 12.14, D4; with a target only) names the one required file a direct summary task asked for: when it is the whole
    required set and its text is over C, a disclosed outline of it (file_outline) stands in for it if one fits; otherwise, as before.
    `legacy_tokens` (Plan 12.15; with a target only) is the legacy budget L: the pack's budget is never below it, and when the required
    text fits L the exact legacy selection is made first and kept, so a larger budget only adds context.
    `extra_signature_tokens` (Plan 12.22 v2) adds to the finished pack: more signature lines in fused order and nothing else, until the
    whole rendered pack is that much larger or reaches the hard ceiling. A pack that grew carries what to go back to if it does not fit."""
    selected: list[Selected] = []
    hashes: dict[str, str] = {}
    contents: dict[str, bytes | None] = {}

    def current(path: str) -> bytes | None:
        if path not in contents:
            contents[path] = read(path)
        return contents[path]

    blocks: list[str] = []
    missing: list[str] = []
    for path in required:
        data = current(path)
        text = None
        if data is not None:
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                text = None
        if data is None or text is None:
            missing.append(path)
            continue
        blocks.append(f"--- {path} ---\n{text}")
        file_hash = hashlib.sha256(data).hexdigest()
        hashes[path] = file_hash
        selected.append(Selected(path, "file", None, file_hash, None, None, "required", reason="named by the task"))
    required_text = f"{SECTION_REQUIRED}\n" + "\n".join(blocks) if blocks else ""
    used = estimate(required_text) if required_text else 0
    outline = None
    if (
        used > budget_tokens
        and target_tokens is not None
        and overview_path is not None
        and tuple(required) == (overview_path,)
        and not missing
    ):
        # The section header is charged first, so an outline sized to its room still fits C once wrapped (gate item 10 found the gap).
        room_for_outline = budget_tokens - estimate(f"{SECTION_REQUIRED}\n")
        outline = build_outline(overview_path, contents[overview_path] or b"", estimate=estimate, max_tokens=room_for_outline)
        if outline is not None and estimate(f"{SECTION_REQUIRED}\n{outline.text}") <= budget_tokens:
            required_text = f"{SECTION_REQUIRED}\n{outline.text}"
            used = estimate(required_text)
            # file_sha256s names files whose bytes the text shows; an outline shows none, so its hash stays on the row only (Fable CP2 finding 2).
            selected[0] = Selected(
                overview_path,
                "file",
                None,
                hashes.pop(overview_path),
                None,
                None,
                "outline",
                reason="outline only: the whole file is over the budget",
            )
        else:
            outline = None
    if used > budget_tokens:
        oversized = tuple(
            item.path for item, block in zip(selected, blocks, strict=True) if estimate(f"{SECTION_REQUIRED}\n{block}") > budget_tokens
        )
        return Pack(
            "",
            0,
            budget_tokens,
            tuple(selected),
            {},
            tuple(required),
            required_overflow=True,
            oversized_required=oversized,
            unreadable_required=tuple(missing),
        )
    if missing:
        return Pack(required_text, used, budget_tokens, tuple(selected), hashes, tuple(missing))
    ceiling = budget_tokens
    room = budget_tokens - used
    anchor_room: int | None = None  # Plan 12.15: the legacy pack's own room, selected first and kept
    if target_tokens is not None:
        budget_tokens = chosen_budget(budget_tokens, target_tokens, used)
        if legacy_tokens is not None:
            budget_tokens = max(min(legacy_tokens, ceiling), budget_tokens)  # never below the legacy budget
            if used <= legacy_tokens:
                anchor_room = legacy_tokens - used
        # A hard ceiling holds for the whole pack: the two newlines joining its three sections are charged here (legacy is unchanged).
        room = max(0, budget_tokens - used - max(0, estimate("\n\n") - estimate("")))
    signatures_room = int(room * SIGNATURE_SHARE)
    named = set(required)
    stale: list[str] = []
    verified: list[Ranked] = []
    for item in ranked:
        hit = item.hit
        if hit.path in named:
            continue  # shown whole above
        data = current(hit.path)
        if data is None:
            selected.append(_omitted(item, "refused by the file policy now"))
        elif hashlib.sha256(data).hexdigest() != hit.file_hash:
            if hit.path not in stale:
                stale.append(hit.path)
            selected.append(_omitted(item, "the file changed since it was indexed"))
        else:
            verified.append(item)

    task_terms = lexical_terms(task) if policy != "baseline" else []
    keep = frozenset(protected)
    lines_by_id = {item.hit.id: line for item in verified if (line := _signature_line(item.hit)) is not None}
    pool = [
        Candidate(item.hit.id, lines_by_id[item.hit.id], item.score, ordinal)
        for ordinal, item in enumerate(verified)
        if item.hit.id in lines_by_id
    ]
    blocks_pool: list[Candidate] = []
    for ordinal, item in enumerate(verified):
        hit = item.hit
        excerpt = _excerpt(contents[hit.path] or b"", hit) if hit.kind != "file" else None
        if excerpt:
            blocks_pool.append(Candidate(hit.id, f"--- {_where(hit)} ---\n{excerpt}", item.score, ordinal))

    def phase(header: str, candidates: list[Candidate], phase_room: int, seed: Sequence[Candidate] = ()) -> list[Candidate]:
        return select(
            header, candidates, room=phase_room, estimate=estimate, policy=policy, task_terms=task_terms, protected=keep, seed=seed
        )

    def section_tokens(header: str, chosen: Sequence[Candidate], candidates: list[Candidate]) -> int:
        ids = {c.id for c in chosen}
        return estimate("\n".join([header, *[c.text for c in candidates if c.id in ids]])) if ids else 0

    legacy_text: str | None = None
    if anchor_room is None:
        signatures = phase(SECTION_SIGNATURES, pool, signatures_room)
        bodies = phase(SECTION_BODIES, blocks_pool, room - section_tokens(SECTION_SIGNATURES, signatures, pool))
    else:
        # Plan 12.15: the exact legacy selection first, then the same greedy pass over the rest with only the extra room, 25% to
        # signatures and 75% to bodies, so every legacy block stays, byte for byte and in fused order, and the whole pack still fits.
        legacy_signatures = phase(SECTION_SIGNATURES, pool, int(anchor_room * SIGNATURE_SHARE))
        legacy_signature_tokens = section_tokens(SECTION_SIGNATURES, legacy_signatures, pool)
        legacy_body_room = anchor_room - legacy_signature_tokens
        legacy_bodies = phase(SECTION_BODIES, blocks_pool, legacy_body_room)
        extra = max(0, room - anchor_room)
        extra_signatures = int(extra * SIGNATURE_SHARE)
        signatures = phase(SECTION_SIGNATURES, pool, legacy_signature_tokens + extra_signatures, legacy_signatures)
        bodies = phase(SECTION_BODIES, blocks_pool, legacy_body_room + extra - extra_signatures, legacy_bodies)
        if len(signatures) > len(legacy_signatures) or len(bodies) > len(legacy_bodies):
            legacy_text = "\n".join(
                part
                for part in (
                    required_text,
                    _render(SECTION_SIGNATURES, legacy_signatures, pool),
                    _render(SECTION_BODIES, legacy_bodies, blocks_pool),
                )
                if part
            )
    shown_signature = {c.id for c in signatures}
    signature_lines = [c.text for c in pool if c.id in shown_signature]
    signature_text = "\n".join([SECTION_SIGNATURES, *signature_lines]) if signature_lines else ""
    shown_body = {c.id for c in bodies}
    body_blocks = [c.text for c in blocks_pool if c.id in shown_body]
    body_text = "\n".join([SECTION_BODIES, *body_blocks]) if body_blocks else ""

    def disclose(shown_sig: set[str], shown_bod: set[str]) -> tuple[tuple[Selected, ...], dict[str, str]]:
        """The manifest rows and file hashes of one selection, after the shared required, refused and stale rows."""
        rows, files = list(selected), dict(hashes)
        for item in verified:
            hit = item.hit
            if hit.id in shown_bod:
                files[hit.path] = hit.file_hash
                disclosure = "body"
            elif hit.id in shown_sig:
                disclosure = "signature"
            else:
                # A hit with neither a signature line nor an excerpt (a summary-free whole-file match) is never a budget cut (#670).
                showable = hit.id in lines_by_id or any(c.id == hit.id for c in blocks_pool)
                rows.append(_omitted(item, "over the budget" if showable else "no summary or excerpt to show"))
                continue
            rows.append(
                Selected(
                    hit.path,
                    hit.kind,
                    hit.symbol,
                    hit.file_hash,
                    hit.start_line,
                    hit.end_line,
                    disclosure,
                    item.score,
                    dict(item.ranks),
                    _reason(item),
                )
            )
        return tuple(rows), files

    rows, files = disclose(shown_signature, shown_body)
    text = "\n".join(part for part in (required_text, signature_text, body_text) if part)
    if target_tokens is not None and text and estimate(text) > ceiling:
        return Pack("", 0, ceiling, rows, {}, tuple(required))  # Plan 12.15: the anchored pack itself exceeds C, a capacity stop
    # Plan 12.15: the legacy selection's own rows and files, so a fit retry records the pack it actually sent (Codex CP3)
    legacy_rows, legacy_files = (
        disclose({c.id for c in legacy_signatures}, {c.id for c in legacy_bodies}) if legacy_text is not None else (None, None)
    )
    tokens = estimate(text) if text else 0
    added_tokens = 0
    fallback: Literal["legacy", "without-added"] = "legacy"
    if extra_signature_tokens:
        most = ceiling if target_tokens is not None else ceiling + extra_signature_tokens  # growing the ceiling is evaluation-only

        def whole(section: str) -> int:
            return estimate("\n".join(part for part in (required_text, section, body_text) if part))

        more = select(
            SECTION_SIGNATURES,
            pool,
            room=min(tokens + extra_signature_tokens, most),
            estimate=whole,
            policy="baseline",
            task_terms=(),
            protected=frozenset(),
            seed=signatures,
        )
        budget_tokens = min(budget_tokens + extra_signature_tokens, most)
        if len(more) > len(signatures):
            if legacy_text is None:
                legacy_text, legacy_rows, legacy_files, fallback = text, rows, files, "without-added"
            rows, files = disclose({c.id for c in more}, shown_body)
            text = "\n".join(part for part in (required_text, _render(SECTION_SIGNATURES, more, pool), body_text) if part)
            added_tokens = estimate(text) - tokens
    return Pack(
        text,
        tokens + added_tokens,
        budget_tokens,
        rows,
        files,
        (),
        tuple(stale),
        None if outline is None else {**outline.metadata(overview_path or ""), "section_tokens": used},  # V: the outline section's cost
        legacy_text,
        legacy_rows,
        legacy_files,
        fallback=fallback,
        added_tokens=added_tokens,
    )


def _render(header: str, chosen: Sequence[Candidate], candidates: Sequence[Candidate]) -> str:
    ids = {c.id for c in chosen}
    lines = [c.text for c in candidates if c.id in ids]
    return "\n".join([header, *lines]) if lines else ""


def _reason(item: Ranked) -> str:
    return "matched by " + ", ".join(sorted(item.ranks))


def _omitted(item: Ranked, reason: str) -> Selected:
    hit = item.hit
    return Selected(
        hit.path, hit.kind, hit.symbol, hit.file_hash, hit.start_line, hit.end_line, "omitted", item.score, dict(item.ranks), reason
    )
