"""Plan 12.15 Task 2: the additive pack. With a target and the legacy budget L, the pack first makes the exact legacy selection, then the
same greedy pass adds over the extra room (25% signatures, 75% bodies), so every legacy block stays, byte for byte and in fused order."""

from __future__ import annotations

import hashlib
from dataclasses import replace

import pytest

from context_engine.context_pack import SECTION_BODIES, SECTION_SIGNATURES, assemble_pack, chosen_budget
from context_engine.retrieval import Hit, Ranked

LINES = [f"line {i:03d} " + "x" * (i % 7) for i in range(400)]
SOURCE = ("\n".join(LINES) + "\n").encode("utf-8")
DIGEST = hashlib.sha256(SOURCE).hexdigest()


def _estimate(text: str) -> int:
    return len(text)


def _hit(i: int, start: int, end: int, *, signature: bool = True) -> Ranked:
    hit = Hit(
        id=f"h{i}",
        kind="symbol",
        path="a.py",
        file_hash=DIGEST,
        symbol=f"s{i}" if signature else None,
        signature=f"def s{i}(arg_{i})" if signature else None,
        start_line=start,
        end_line=end,
    )
    return Ranked(hit, 1.0 / (i + 1), {"lexical": i + 1})


def _pack(ranked, budget, **kw):
    return assemble_pack(required=(), ranked=ranked, read={"a.py": SOURCE}.get, estimate=_estimate, budget_tokens=budget, **kw)


def _section(text: str, header: str) -> str:
    if header not in text:
        return ""
    rest = text.split(header, 1)[1]
    return rest.split(SECTION_BODIES, 1)[0] if header == SECTION_SIGNATURES else rest


def _blocks(section: str) -> list[str]:
    return ["--- " + part.rstrip("\n") for part in section.split("\n--- ")[1:]] if section else []


def _in_order(needles: list[str], haystack: str) -> bool:
    at = 0
    for needle in needles:
        found = haystack.find(needle, at)
        if found < 0:
            return False
        at = found + len(needle)
    return True


# Uneven sizes in fused order, so a larger room changes greedy choices.
RANKED = [_hit(i, 1 + (i * 37) % 300, 1 + (i * 37) % 300 + (3 + (i * 11) % 25)) for i in range(30)]


def test_every_legacy_block_stays_byte_for_byte_and_in_order():
    legacy = _pack(RANKED, 600)
    grown = _pack(RANKED, 2_000, target_tokens=1_400, legacy_tokens=600)
    legacy_signatures = [line for line in _section(legacy.text, SECTION_SIGNATURES).splitlines() if line]
    assert legacy_signatures and _in_order(legacy_signatures, _section(grown.text, SECTION_SIGNATURES))
    legacy_bodies = _blocks(_section(legacy.text, SECTION_BODIES))
    assert legacy_bodies and _in_order(legacy_bodies, _section(grown.text, SECTION_BODIES))
    assert grown.tokens > legacy.tokens  # it adds context
    assert grown.budget_tokens == chosen_budget(2_000, 1_400, 0) and grown.tokens <= grown.budget_tokens


def test_an_unseeded_larger_pass_evicts_a_legacy_block_that_the_anchored_pass_keeps():
    big, small = _hit(0, 1, 60, signature=False), _hit(1, 100, 104, signature=False)  # big ranks first
    size = lambda h: len(f"--- a.py:{h.hit.start_line}-{h.hit.end_line} ---\n" + "\n".join(LINES[h.hit.start_line - 1 : h.hit.end_line]))  # noqa: E731
    header = len(SECTION_BODIES) + 1
    legacy_budget = header + size(small) + 10  # big does not fit, small does
    ceiling = header + size(big) + 10  # big fits, big + small does not
    assert size(big) + size(small) + header + 1 > ceiling
    legacy = _pack([big, small], legacy_budget)
    assert "a.py:100-104" in legacy.text and "a.py:1-60" not in legacy.text
    unseeded = _pack([big, small], ceiling, target_tokens=ceiling)
    assert "a.py:1-60" in unseeded.text and "a.py:100-104" not in unseeded.text  # why the anchor exists
    anchored = _pack([big, small], ceiling, target_tokens=ceiling, legacy_tokens=legacy_budget)
    assert "a.py:100-104" in anchored.text


def test_a_target_below_legacy_gives_exactly_the_legacy_pack():
    # L above chosen_budget's own floor (no required text: 1,024), so the legacy budget is what binds.
    legacy = _pack(RANKED, 1_600)
    grown = _pack(RANKED, 4_000, target_tokens=100, legacy_tokens=1_600)
    assert chosen_budget(4_000, 100, 0) == 1_024 and grown.budget_tokens == 1_600
    assert _section(grown.text, SECTION_SIGNATURES) == _section(legacy.text, SECTION_SIGNATURES)
    assert _blocks(_section(grown.text, SECTION_BODIES)) == _blocks(_section(legacy.text, SECTION_BODIES))


def test_the_extra_room_is_split_a_quarter_to_signatures():
    only_signatures = [_hit(i, 1, 1) for i in range(200)]
    for item in only_signatures:  # no bodies: a signature line only
        object.__setattr__(item.hit, "start_line", None)
        object.__setattr__(item.hit, "end_line", None)
    legacy = _pack(only_signatures, 800)
    grown = _pack(only_signatures, 4_000, target_tokens=4_000, legacy_tokens=800)
    legacy_tokens = len(_section(legacy.text, SECTION_SIGNATURES)) + len(SECTION_SIGNATURES)
    room = grown.budget_tokens - 2  # the two joiner characters the ceiling charges
    extra = room - 800
    grown_tokens = len(_section(grown.text, SECTION_SIGNATURES)) + len(SECTION_SIGNATURES)
    longest = max(len(f"a.py s{i}: def s{i}(arg_{i})") for i in range(200)) + 1
    assert legacy_tokens <= grown_tokens <= legacy_tokens + int(extra * 0.25)
    assert grown_tokens > legacy_tokens + int(extra * 0.25) - 2 * longest  # it uses its quarter, no more


def test_required_text_over_legacy_is_whole_and_the_budget_never_falls_below_legacy():
    big = ("y" * 900 + "\n").encode("utf-8")
    pack = assemble_pack(
        required=("r.py",),
        ranked=RANKED,
        read={"a.py": SOURCE, "r.py": big}.get,
        estimate=_estimate,
        budget_tokens=2_000,
        target_tokens=100,
        legacy_tokens=600,
    )
    assert pack.complete and big.decode() in pack.text
    assert pack.budget_tokens == max(600, chosen_budget(2_000, 100, len("--- required files ---\n--- r.py ---\n") + len(big.decode())))
    assert pack.tokens <= pack.budget_tokens


def test_stale_and_refused_hits_stay_out_of_the_grown_pack():
    stale = Ranked(
        Hit(id="st", kind="symbol", path="a.py", file_hash="0" * 64, symbol="st", signature="def st()", start_line=1, end_line=3),
        2.0,
        {"lexical": 1},
    )
    refused = Ranked(
        Hit(id="rf", kind="symbol", path="secret.py", file_hash=DIGEST, symbol="rf", signature="def rf()", start_line=1, end_line=3),
        2.0,
        {"lexical": 1},
    )
    grown = _pack([stale, refused, *RANKED], 2_000, target_tokens=1_400, legacy_tokens=600)
    reasons = {item.symbol: item.reason for item in grown.selected if item.disclosure == "omitted"}
    assert reasons["st"] == "the file changed since it was indexed" and reasons["rf"] == "refused by the file policy now"
    assert "def st()" not in grown.text and "def rf()" not in grown.text and grown.stale_paths == ("a.py",)


def test_an_anchored_pack_over_the_ceiling_is_a_capacity_stop_not_a_smaller_pack():
    # Legacy charges no joiners, so at C == L a full legacy pack can exceed the hard ceiling by them; the pack then stops.
    required = ("r.py",)
    files = {"a.py": SOURCE, "r.py": b"z" * 200}
    legacy = assemble_pack(required=required, ranked=RANKED, read=files.get, estimate=_estimate, budget_tokens=600)
    assert legacy.tokens > 600
    stopped = assemble_pack(
        required=required, ranked=RANKED, read=files.get, estimate=_estimate, budget_tokens=600, target_tokens=600, legacy_tokens=600
    )
    assert stopped.text == "" and stopped.missing_required == required


def test_the_grown_packs_fallback_is_exactly_the_legacy_pack():
    """Plan 12.15: the fit retry sends the legacy pack itself, byte for byte; a pack that did not grow carries no fallback."""
    files = {"a.py": SOURCE, "r.py": b"required text\n"}
    legacy = assemble_pack(required=("r.py",), ranked=RANKED, read=files.get, estimate=_estimate, budget_tokens=600)
    grown = assemble_pack(
        required=("r.py",), ranked=RANKED, read=files.get, estimate=_estimate, budget_tokens=2_000, target_tokens=1_400, legacy_tokens=600
    )
    assert grown.text != legacy.text and grown.legacy_text == legacy.text
    same = assemble_pack(
        required=("r.py",), ranked=RANKED, read=files.get, estimate=_estimate, budget_tokens=2_000, target_tokens=100, legacy_tokens=1_900
    )
    assert same.legacy_text is None


# --- Plan 12.22 v2: today's whole pack, then more one-line entries only ------------------------------------------------------

MANY = [*RANKED, *(_hit(i, 1 + i, 3 + i) for i in range(30, 120))]
SHIPPED = {"legacy": dict(budget=1_600), "model-aware": dict(budget=6_000, target_tokens=2_400, legacy_tokens=1_600)}


def _lines(pack) -> list[str]:
    return [line for line in _section(pack.text, SECTION_SIGNATURES).splitlines() if line]


@pytest.mark.parametrize("shape", SHIPPED)
def test_more_one_line_entries_keep_todays_pack_whole_and_in_order(shape):
    today, more = _pack(MANY, **SHIPPED[shape]), _pack(MANY, **SHIPPED[shape], extra_signature_tokens=900)
    assert _in_order(_lines(today), "\n".join(_lines(more))) and len(_lines(more)) > len(_lines(today)) > 0
    assert _section(more.text, SECTION_BODIES) == _section(today.text, SECTION_BODIES) != ""  # no excerpt gains or loses a byte
    order = [int(line.split(" s", 1)[1].split(":")[0]) for line in _lines(more)]
    assert order == sorted(order)  # new lines sit among today's by rank
    assert more.file_sha256s == today.file_sha256s and more.stale_paths == today.stale_paths
    before, after = ({row.symbol: row for row in pack.selected} for pack in (today, more))
    changed = {symbol for symbol in before if before[symbol] != after[symbol]}
    assert changed and {(before[s].disclosure, after[s].disclosure) for s in changed} == {("omitted", "signature")}


@pytest.mark.parametrize("shape", SHIPPED)
def test_the_added_room_counts_the_whole_rendered_pack_with_its_joins(shape):
    """The estimator here is the text's own length, so the count is exact: the next entry left out would not have fitted."""
    today, more = _pack(MANY, **SHIPPED[shape]), _pack(MANY, **SHIPPED[shape], extra_signature_tokens=900)
    assert more.tokens == len(more.text) <= len(today.text) + 900
    shown = {row.symbol for row in more.selected if row.disclosure != "omitted"} | {line.split(" ")[1].rstrip(":") for line in _lines(more)}
    shortest = min(
        len(f"a.py:{r.hit.start_line}-{r.hit.end_line} {r.hit.symbol}: {r.hit.signature}") for r in MANY if r.hit.symbol not in shown
    )
    assert len(more.text) + 1 + shortest > len(today.text) + 900
    assert more.budget_tokens == today.budget_tokens + 900
    assert (today.added_tokens, more.added_tokens) == (0, len(more.text) - len(today.text))


@pytest.mark.parametrize("shape", SHIPPED)
def test_without_added_room_the_pack_is_the_one_that_ships(shape):
    assert _pack(MANY, **SHIPPED[shape], extra_signature_tokens=0) == _pack(MANY, **SHIPPED[shape])


def test_the_added_room_never_passes_the_hard_ceiling():
    full = dict(budget=1_700, target_tokens=1_700, legacy_tokens=1_600)
    today, more = _pack(MANY, **full), _pack(MANY, **full, extra_signature_tokens=8_192)
    assert len(today.text) <= len(more.text) <= 1_700 == more.budget_tokens
    assert _in_order(_lines(today), more.text) and _section(more.text, SECTION_BODIES) == _section(today.text, SECTION_BODIES)
    joined = {"a.py": SOURCE, "r.py": b"z" * 200}  # an anchored pack that the joins alone put over the ceiling stops, as it does today
    stopped = assemble_pack(
        required=("r.py",),
        ranked=RANKED,
        read=joined.get,
        estimate=_estimate,
        budget_tokens=600,
        target_tokens=600,
        legacy_tokens=600,
        extra_signature_tokens=900,
    )
    assert stopped.text == "" and stopped.missing_required == ("r.py",)


@pytest.mark.parametrize("files", [{"r.py": b"y" * 9_000}, {}], ids=["over the budget", "unreadable"])
@pytest.mark.parametrize("shape", SHIPPED)
def test_required_files_that_stop_a_turn_still_stop_it(shape, files):
    how = {**SHIPPED[shape], "budget_tokens": SHIPPED[shape]["budget"]}
    del how["budget"]
    read = {"a.py": SOURCE, **files}.get
    today, more = (
        assemble_pack(required=("r.py",), ranked=MANY, read=read, estimate=_estimate, **how, extra_signature_tokens=extra)
        for extra in (0, 900)
    )
    assert not today.complete and more == today


def test_an_outline_stays_what_it_is_and_entries_are_added_beside_it():
    big = ("\n".join(f"def f{i}():\n    return {i}" for i in range(400)) + "\n").encode("utf-8")
    today, more = (
        assemble_pack(
            required=("r.py",),
            ranked=MANY,
            read={"a.py": SOURCE, "r.py": big}.get,
            estimate=_estimate,
            budget_tokens=6_000,
            target_tokens=2_400,
            legacy_tokens=1_600,
            overview_path="r.py",
            extra_signature_tokens=extra,
        )
        for extra in (0, 900)
    )
    assert today.outline is not None and more.outline == today.outline
    assert more.text.split(SECTION_SIGNATURES)[0] == today.text.split(SECTION_SIGNATURES)[0]
    assert len(more.text) <= 6_000 and more.selected[0] == today.selected[0]


def test_changed_and_refused_files_give_no_added_entry():
    changed = replace(_hit(200, 1, 3).hit, file_hash="0" * 64)
    refused = replace(_hit(201, 1, 3).hit, path="secret.py")
    ranked = [Ranked(changed, 2.0, {"lexical": 1}), Ranked(refused, 2.0, {"lexical": 1}), *MANY]
    for shipped in SHIPPED.values():
        today, more = _pack(ranked, **shipped), _pack(ranked, **shipped, extra_signature_tokens=4_000)
        assert more.tokens > today.tokens and more.stale_paths == ("a.py",)
        assert "s200" not in more.text and "s201" not in more.text
        reasons = {row.symbol: row.reason for row in more.selected if row.disclosure == "omitted"}
        assert reasons["s200"] == "the file changed since it was indexed" and reasons["s201"] == "refused by the file policy now"


def test_the_retry_is_todays_own_retry_pack_or_todays_pack_where_it_has_none():
    legacy, today = _pack(MANY, 1_600), _pack(MANY, **SHIPPED["model-aware"])
    assert today.legacy_text == legacy.text
    more = _pack(MANY, **SHIPPED["model-aware"], extra_signature_tokens=900)
    assert (more.legacy_text, more.legacy_selected, more.legacy_file_sha256s) == (
        legacy.text,
        today.legacy_selected,
        today.legacy_file_sha256s,
    )
    assert (today.fallback, more.fallback) == ("legacy", "legacy")
    more = _pack(MANY, **SHIPPED["legacy"], extra_signature_tokens=900)
    assert (more.legacy_text, more.legacy_selected, more.legacy_file_sha256s) == (legacy.text, legacy.selected, legacy.file_sha256s)
    assert more.fallback == "without-added"  # today's own pack, whatever its budget was
    nothing_left = _pack(RANKED[:2], 6_000, extra_signature_tokens=900)  # nothing was added, so there is nothing to go back from
    assert nothing_left.legacy_text is None and nothing_left.text == _pack(RANKED[:2], 6_000).text
