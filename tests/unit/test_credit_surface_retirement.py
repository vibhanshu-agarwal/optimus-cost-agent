"""Machine gate for the Plan 11.5 Task 6 USD migration.

Zero retired provider-balance identifiers may remain in active source or
test surfaces, with exactly one allowlisted exception: the provider-native
unit literal for Tavily's billing units, plus Plan 12.16's lesson-outcome vocabulary in the
files listed in ``_LESSON_OUTCOME`` (a memory lesson earns strength points when its
approved check passes; no provider balance). This mirrors the Step 4 repo-wide
census (``rg`` over ``src/**``/``tests/**``) as an ordinary pytest test so
CI enforces it without a separate shell invocation.

The retired-name substring is assembled at runtime from smaller literals
(rather than spelled out as a single token) so this file does not trip its
own gate the way a literal occurrence would.
"""

from __future__ import annotations

import re
from pathlib import Path

from tools.tracked_repository_files import tracked_repository_files

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TOKEN_PATTERN = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")
_RETIRED_SUBSTRING = "cred" + "it"
_ALLOWLISTED_TOKEN = "tavily_" + _RETIRED_SUBSTRING + "s"
_SCAN_ROOTS = ("src", "tests")
_C, _CS = _RETIRED_SUBSTRING, _RETIRED_SUBSTRING.capitalize()
# Plan 12.16 (#738) lesson outcome, by file and exact token: never a provider balance. A new token, or any token in another
# file, still fails; an entry that no longer occurs fails too, so the exemption cannot outlive its use.
_LESSON_OUTCOME: dict[str, frozenset[str]] = {
    "src/context_engine/memory_gate.py": frozenset({_C}),
    "src/optimus/acp/spec.py": frozenset({_C}),
    "src/optimus/agent/directives.py": frozenset({_C}),
    "src/optimus/agent/models.py": frozenset({_C}),
    "src/optimus/context/authored_memory.py": frozenset({_C}),
    "src/optimus/context/memory_extraction.py": frozenset({_C + "able"}),
    "src/optimus/context/memory_learning.py": frozenset({_C, _CS}),
    "src/optimus/context/memory_serving.py": frozenset({_C}),
    "src/optimus_gateway/memory_store.py": frozenset({_C, _C + "ed"}),
    "src/optimus_security/memory_store_contract.py": frozenset({_C}),
    "tests/unit/acp/test_memory_outcome_" + _C + ".py": frozenset({_C}),
    "tests/unit/acp/test_memory_prune_suggestions.py": frozenset({_C}),
    "tests/unit/agent/test_tools.py": frozenset({_C}),
    "tests/unit/context/test_memory_extraction.py": frozenset({_C + "able"}),
    "tests/unit/context/test_memory_extractor.py": frozenset({_C}),
    "tests/unit/context/test_memory_learning.py": frozenset(
        {
            _C,
            _C.upper() + "ED",
            "test_a_passing_matched_check_on_a_cited_served_version_earns_" + _C + "_once",
            "test_an_ineligible_terminal_gives_neither_" + _C + "_nor_prune_evidence",
            "test_" + _C + "_needs_every_selected_check_and_the_own_check_decides_the_verdict",
            "test_no_" + _C + "_without_the_exact_join",
        }
    ),
    "tests/unit/context_engine/test_memory_supersession.py": frozenset({_C}),
    "tests/unit/optimus_gateway/test_memory_store_contract.py": frozenset({_C}),
    "tests/unit/optimus_gateway/test_memory_store_outcomes.py": frozenset(
        {
            _C,
            "test_only_agent_lessons_are_" + _C + "ed",
            "test_a_pass_without_" + _C + "_moves_the_verdict_but_adds_no_strength",
        }
    ),
    "tests/unit/optimus_gateway/test_memory_store_supersession.py": frozenset({_C}),
}


def _iter_scanned_files() -> "list[Path]":
    return list(tracked_repository_files(_REPO_ROOT, pathspecs=_SCAN_ROOTS))


def _scan() -> "tuple[dict[str, int], set[tuple[str, str]]]":
    counts: dict[str, int] = {}
    exempted: set[tuple[str, str]] = set()
    for path in _iter_scanned_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError, OSError:
            continue
        relative = path.relative_to(_REPO_ROOT).as_posix()
        for token in _TOKEN_PATTERN.findall(text):
            if _RETIRED_SUBSTRING in token.lower() and token != _ALLOWLISTED_TOKEN:
                if token in _LESSON_OUTCOME.get(relative, ()):
                    exempted.add((relative, token))
                else:
                    counts[token] = counts.get(token, 0) + 1
    return counts, exempted


def _violations() -> dict[str, int]:
    return _scan()[0]


def test_no_legacy_provider_balance_identifiers_remain_in_active_surfaces() -> None:
    """Reproduces the Step 4 census: only the allowlisted provider-native unit survives."""
    violations = _violations()

    assert violations == {}, (
        "retired provider-balance identifiers found in active src/tests surfaces "
        f"(only {_ALLOWLISTED_TOKEN!r} is allowlisted): {sorted(violations)}"
    )


def test_every_lesson_outcome_exemption_is_still_in_use() -> None:
    """Plan 12.16's exemption names exact (file, token) pairs; one that no longer occurs is removed, never kept for later."""
    _, exempted = _scan()
    stale = {(path, token) for path, tokens in _LESSON_OUTCOME.items() for token in tokens} - exempted
    assert not stale, f"unused lesson-outcome exemptions: {sorted(stale)}"


def test_allowlisted_provider_native_unit_literal_is_the_sole_exception() -> None:
    assert _ALLOWLISTED_TOKEN == "tavily_credits"
