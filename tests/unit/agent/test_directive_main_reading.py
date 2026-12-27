"""#711: the directive parsers read every input of a pinned corpus exactly as origin/main 5c8f719 did, except where an input
names a path with a space; those readings are listed in full, main's and this branch's, and each one is explained.

`tests/fixtures/agent/p711-main-reading.json` was made by `tools/p711_directive_reading.py` from main's own sources. It holds
every input and each changed reading; main's whole reading is pinned below by one digest (see the tool for why)."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from optimus.agent import directives, planning_loop
from tools.p711_directive_reading import reading, readings_sha256

FIXTURE = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "agent" / "p711-main-reading.json").read_text(encoding="utf-8"))
CASES = FIXTURE["cases"]
MAIN_READINGS_SHA256 = "94e15dc8a7c4c77ed678c962cb2bac8ca01ecd86098d3ea66e89456dc8865058"  # pragma: allowlist secret - identity pin of main's corpus reading, not a credential

# A line, under any split the parsers use, that names a spaced path in quotes, or without them (which changes only the
# planning turn's notice).
_QUOTED_SPACED = re.compile(r'^[ \t]*(?:[-*+][ \t]+)*(?:READ:?|WRITE|EDIT|OUTLINE|LIST)[ \t]+"[^"\s][^"]* [^"]*"')
_UNQUOTED_SPACED = re.compile(r'^[ \t]*(?:[-*+][ \t]+)*(?:(?:READ|WRITE|EDIT|OUTLINE|LIST)[ \t]+[^"\s]\S* +\S|READ:\s+[^"\s]\S* .*#bytes=)')


# #258: a model's WRITE or EDIT that names a base itself is refused, with its own notice.
_FORGED_BASE = re.compile(r'^[ \t]*(?:[-*+][ \t]+)*(?:WRITE|EDIT)[ \t]+(?:"[^"]+"|\S+)[ \t]+base_sha256=')


def _branch() -> dict[str, dict[str, str]]:
    return {name: reading(case["input"], directives, planning_loop) for name, case in CASES.items()}


BRANCH = _branch()


def test_the_corpus_is_large_and_holds_the_review_cases():
    assert len(CASES) > 1000
    assert {"codex-f1", "codex-f2-vt", "comment-tail-read-only", "body-read-prose"} <= set(CASES)


def test_every_unchanged_reading_is_main_s():
    """Main's reading, rebuilt from this branch's with the listed changes put back, is exactly the pinned one."""
    rebuilt = {
        name: {key: case["changed"].get(key, {"main": value})["main"] for key, value in BRANCH[name].items()}
        for name, case in CASES.items()
    }
    assert readings_sha256(rebuilt) == MAIN_READINGS_SHA256


def test_every_listed_change_is_what_this_branch_reads():
    assert [
        (name, key) for name, case in CASES.items() for key, change in case["changed"].items() if BRANCH[name][key] != change["branch"]
    ] == []


def test_every_change_names_a_spaced_path():
    unexplained = []
    for name, case in CASES.items():
        lines = case["input"].splitlines()
        quoted = any(_QUOTED_SPACED.match(line) for line in lines)
        notice_only = any(_UNQUOTED_SPACED.match(line) for line in lines) and all(key.startswith("turn") for key in case["changed"])
        forged = any(_FORGED_BASE.match(line) for line in re.split(r"\r\n|\r|\n", case["input"]))
        if case["changed"] and not (quoted or notice_only or forged):
            unexplained.append(name)
    assert unexplained == []


def test_main_s_grammar_reads_every_plan_as_main():
    """The replay guard's reading: with quoted paths off, every plan reads exactly as main read it."""
    rebuilt = {}
    for name, case in CASES.items():
        legacy = reading(case["input"], directives, planning_loop, quoted_paths=False)
        main_plan = {key: case["changed"].get(key, {"main": BRANCH[name][key]})["main"] for key in BRANCH[name] if key.startswith("plan:")}
        rebuilt[name] = {key: value for key, value in legacy.items() if key.startswith("plan:")} == main_plan
    assert [name for name, same in rebuilt.items() if not same] == []


_PIECES = st.sampled_from([*"READWITEDabc. /\t\n\r#<=>-:", "READ ", "WRITE ", "EDIT ", "base_sha256=", "<<<<<<< OLD", "\x0b"])


def _plan_outcome(text: str, *, quoted_paths: bool) -> object:
    try:
        return directives.parse_agent_plan(text, quoted_paths=quoted_paths)
    except directives.AgentDirectiveParseError as exc:
        return (type(exc), str(exc))


def _assert_plan_grammar_parity(text: str) -> None:
    replay = directives._MAIN_GRAMMAR  # noqa: SLF001 - compare against the replay grammar
    no_write_base = r"((?!))?[ \t]*$"
    assert replay.write_header.pattern.endswith(no_write_base)
    write_header = re.compile(
        replay.write_header.pattern.removesuffix(no_write_base) + r"(?:[ \t]+base_sha256=(\S*))?[ \t]*$",
        replay.write_header.flags,
    )
    current = _plan_outcome(text, quoted_paths=True)
    # #258 added a base token to WRITE headers. Extend only that matcher and let
    # replay decide which lines are headers, which are body content, and what fails.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(directives, "_MAIN_GRAMMAR", replace(replay, write_header=write_header))
        expected = _plan_outcome(text, quoted_paths=False)
    assert current == expected


_SHA256 = "a" * 64


@pytest.mark.parametrize(
    ("text", "current", "replay"),
    [
        pytest.param(
            "WRITE READ base_sha256=",
            (directives.AgentDirectiveParseError, "malformed WRITE base_sha256"),
            (directives.AgentDirectiveParseError, "no valid agent directives"),
            id="malformed-write-base",
        ),
        pytest.param(
            f"READ before.py\r\n- WRITE\tfile.py\tbase_sha256={_SHA256}\r\nx = 1\r\nREAD after.py",
            directives.AgentPlanDirectives(("before.py", "after.py"), directives.AgentWriteDirective("file.py", "x = 1\r\n", _SHA256), ()),
            directives.AgentPlanDirectives(("before.py", "after.py"), None, ()),
            id="valid-write-base",
        ),
    ],
)
def test_write_base_is_the_intended_grammar_difference(text, current, replay):
    assert _plan_outcome(text, quoted_paths=True) == current
    assert _plan_outcome(text, quoted_paths=False) == replay
    _assert_plan_grammar_parity(text)


@settings(max_examples=300, deadline=None)
@example("WRITE file.py\nx = 1\n")
@example("READ before.py\nWRITE file.py base_sha256=absent trailing\n")
@example("WRITE file.py\nWRITE other.py base_sha256=\nx = 1\n")
@example("EDIT file.py base_sha256=\n")
@example("WRITE file.py base_sha256=absent\nx = 1\nWRITE other.py\ny = 2\n")
@given(st.lists(_PIECES, max_size=30).map("".join))
def test_a_plan_without_a_quote_reads_the_same_except_for_write_bases(text):
    _assert_plan_grammar_parity(text)
