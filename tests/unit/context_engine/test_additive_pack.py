"""Plan 12.15 Task 2: the additive pack. With a target and the legacy budget L, the pack first makes the exact legacy selection, then the
same greedy pass adds over the extra room (25% signatures, 75% bodies), so every legacy block stays, byte for byte and in fused order."""

from __future__ import annotations

import hashlib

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
