"""#701: a listed workspace path whose name holds punctuation the reference pattern cannot spell ( ) [ ] & + , ; = @ # ! ' { } ~ is
named whole when the prompt holds it literally, and a pattern match inside it is a piece of it, never a file of its own. Everything
else reads as main reads it: main's extraction is unchanged, and a path that is not in the listing reads as before, tail included.
The prompt-path tests go through `session/prompt` behind the real adapter and the real runner."""

from __future__ import annotations

import asyncio
import json
import string
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore
from optimus.agent import workspace_context
from optimus.agent.workspace_context import WorkspaceReferenceStatus, assemble_workspace_context_for_prompt
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_markdown_path_display import _live
from tests.unit.acp.test_spec_protocol import _recording_outbound, _rpc
from tests.unit.agent.test_directive_path_characters import _RealRunner, _SamePlan, _strings

NAMED = "THE NAMED FILE"
DECOY = "THE DECOY"
Q = chr(39)  # an apostrophe, as a single quote
BS = chr(92)  # a backslash
SWEEP = ["(", ")", "[", "]", "&", "+", ",", ";", "=", "@", "#", "!", Q, "{", "}", "~"]
KEPT = [chr(0xE9), chr(0x4E2D), " "]  # #634's: a non-ASCII letter, a CJK letter, a space
CONTEXT_STOPS = {"AMBIGUOUS_WORKSPACE_REFERENCE", "WORKSPACE_REFERENCE_NOT_READABLE", "REQUIRED_WORKSPACE_FILE_TOO_LARGE"}
H1 = "[README.md](/evil.example/x)/a.py"  # the Zed case from Bundle H's live check
GENERATED = settings(derandomize=True, database=None, max_examples=150, deadline=None)


@pytest.fixture(autouse=True)
def required(monkeypatch) -> list[str]:
    """Every path a turn's reference resolution bound, however the turn assembled its context (the chat and agent paths)."""
    bound: list[str] = []
    real = workspace_context._resolve_reference

    def spy(reference, policy, index):
        found = real(reference, policy, index)
        if found is not None and found.status is WorkspaceReferenceStatus.RESOLVED:
            bound.append(found.candidates[0])
        return found

    monkeypatch.setattr(workspace_context, "_resolve_reference", spy)
    return bound


def _write(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + chr(10), encoding="utf-8")


def _main(text: str, listed=()) -> tuple[str, ...]:
    """Main's reading: the same extraction with no listing, which is main's code path unchanged."""
    return workspace_context.extract_file_references(text, set(listed).__contains__)


def _new(text: str, listed) -> tuple[str, ...]:
    return workspace_context.extract_file_references(text, set(listed).__contains__, listed)


async def _turns(tmp_path: Path, *texts: str, mode: str = "chat", attachment=None):
    """Each text is one prompt in one session. Returns each prompt's result, what the model was sent first, and what was sent out."""
    gateway = _SamePlan("WRITE a.py" + chr(10) + "x" + chr(10))
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(_RealRunner(gateway)),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
        context_attachment=attachment,
    )
    new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    session_id = (await _rpc(adapter, new))["result"]["sessionId"]
    set_mode = {"jsonrpc": "2.0", "id": "m", "method": "session/set_mode", "params": {"sessionId": session_id, "modeId": mode}}
    assert "result" in await _rpc(adapter, set_mode)
    out = []
    for number, text in enumerate(texts, start=2):
        before = len(gateway.calls)
        prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}
        task = asyncio.create_task(_rpc(adapter, {"jsonrpc": "2.0", "id": number, "method": "session/prompt", "params": prompt}))
        permission = asyncio.create_task(outbound.wait_for_request("session/request_permission"))
        await asyncio.wait({task, permission}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if permission.done():  # Agent mode asks before its WRITE; the context was assembled before it asked
            outbound.respond(permission.result()["id"], {"outcome": {"outcome": "selected", "optionId": "cancel"}})
        else:
            permission.cancel()
        response = await asyncio.wait_for(task, timeout=10)
        out.append((response["result"], gateway.calls[before] if len(gateway.calls) > before else "", outbound))
    return out


async def _turn(tmp_path: Path, text: str, mode: str = "chat"):
    [(result, sent, _)] = await _turns(tmp_path, text, mode=mode)
    return result, sent


# --- the named path is attached whole, never dropped and never replaced ------------------------------------------------------


@pytest.mark.parametrize("mode", ["chat", "agent"])
@pytest.mark.parametrize("quote", ["", '"', "`"])
@pytest.mark.parametrize(
    ("named", "decoy"),
    [
        ("New folder (2)/a.py", "a.py"),
        ("docs (old)/guide.md", "guide.md"),
        ("file (1).txt", "other/file.txt"),
        (H1, "README.md"),
        ("a(c)b/x.py", "b/x.py"),
    ],
    ids=["new-folder-2", "docs-old", "file-1", "markdown-h1", "tail-decoy"],
)
async def test_a_punctuated_path_is_attached_whole_and_its_tail_never_stands_in(tmp_path, named, decoy, quote, mode, required):
    _write(tmp_path, named, NAMED)
    _write(tmp_path, decoy, DECOY)

    result, sent = await _turn(tmp_path, f"Explain {quote}{named}{quote} now", mode)

    assert result["_meta"].get("runStopReason") not in CONTEXT_STOPS  # Agent mode may then stop at its declined WRITE
    assert named in required and decoy not in required and NAMED in sent


async def test_the_exact_punctuated_path_settles_the_ambiguity_its_history_left(tmp_path, required):
    _write(tmp_path, H1, NAMED)
    _write(tmp_path, "a.py", DECOY)

    [(first, _, _), (second, sent, _)] = await _turns(tmp_path, "Explain a.py", f'Explain "{H1}"')

    assert first["_meta"]["runStopReason"] == "AMBIGUOUS_WORKSPACE_REFERENCE"
    assert second["_meta"].get("runStopReason") is None
    assert H1 in required and NAMED in sent


@pytest.mark.parametrize("bare", ["file (1).txt", "a(c).py"])
async def test_a_bare_punctuated_name_with_two_owners_is_main_s_ambiguity_stop_shown_inert(tmp_path, bare):
    _write(tmp_path, f"one/{bare}", "one")
    _write(tmp_path, f"two/{bare}", "two")

    [(result, _, outbound)] = await _turns(tmp_path, f"Open {bare}")

    assert result["_meta"]["runStopReason"] == "AMBIGUOUS_WORKSPACE_REFERENCE"
    sent = _strings([n["params"] for n in outbound.notifications])
    assert any("is ambiguous" in text for text in sent) and [text for text in sent if _live(text)] == []


# --- condition a: a literal hit is an ordinary reference from there on ----------------------------------------------------------


@pytest.mark.parametrize(("punctuated", "plain"), [("New folder (2)/a.py", "docs/a.py"), (H1, "docs/b.py")])
def test_a_literal_hit_the_policy_refuses_at_read_stops_exactly_as_an_expressible_name_does(tmp_path, monkeypatch, punctuated, plain):
    for name in (punctuated, plain):
        _write(tmp_path, name, "x")
    real = workspace_context.FilePolicy.read

    def read(self, relative, **kwargs):
        decision, data = real(self, relative, **kwargs)
        return (decision, None) if relative in (punctuated, plain) else (decision, data)

    monkeypatch.setattr(workspace_context.FilePolicy, "read", read)

    odd = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {punctuated}")
    even = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {plain}")

    assert odd.blocking_stop_reason == even.blocking_stop_reason == "WORKSPACE_REFERENCE_NOT_READABLE"
    assert odd.blocking_message == even.blocking_message.replace(plain, punctuated)


@pytest.mark.parametrize(("punctuated", "plain"), [("New folder (2)/a.py", "docs/a.py"), ("file (1).txt", "file.txt")])
def test_a_literal_hit_too_large_stops_exactly_as_an_expressible_name_does(tmp_path, punctuated, plain):
    for name in (punctuated, plain):
        _write(tmp_path, name, "x" * 20_000)

    odd = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {punctuated}")
    even = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {plain}")

    assert odd.blocking_stop_reason == even.blocking_stop_reason == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    assert odd.blocking_message == even.blocking_message.replace(plain, punctuated)


async def test_a_literal_hit_that_cannot_be_read_stops_with_its_name_shown_inert(tmp_path):
    _write(tmp_path, H1, "x" * 20_000)

    [(result, _, outbound)] = await _turns(tmp_path, f'Explain "{H1}"')

    assert result["_meta"]["runStopReason"] == "REQUIRED_WORKSPACE_FILE_TOO_LARGE"
    sent = _strings([n["params"] for n in outbound.notifications])
    assert any("exceeds the available" in text for text in sent) and [text for text in sent if _live(text)] == []


@pytest.mark.parametrize("listed", ["../out (1).py", "/abs (1).py", "C:/x (1).py", BS * 2 + "host" + BS + "s (1).py", "a/../../up (1).py"])
def test_a_literal_hit_never_resolves_outside_the_workspace(tmp_path, listed):
    """A real listing holds only paths under the root; even a hit on such a spelling goes through the safe-relative check."""
    policy = workspace_context.FilePolicy(tmp_path)
    index = workspace_context._build_eligible_file_index([], tmp_path)
    references = workspace_context.extract_file_references(f"Explain {listed} now", None, [listed])

    found = [workspace_context._resolve_reference(reference, policy, index) for reference in references]

    assert [item for item in found if item is not None and item.status is WorkspaceReferenceStatus.RESOLVED] == []


def test_a_name_with_a_character_windows_forbids_stops_by_its_own_name_and_never_binds_the_tail(tmp_path):
    """'|' is legal on POSIX; #590 refuses such a name by name on every platform. The listing stands in for the file."""
    found = workspace_context.resolve_task_references("Explain a|b/x.py", workspace_context.FilePolicy(tmp_path), ["a|b/x.py", "b/x.py"])

    assert [(item.reference, item.status) for item in found] == [("a|b/x.py", WorkspaceReferenceStatus.NOT_READABLE)]


# --- condition b: brackets are name characters; nothing globs ----------------------------------------------------------------


def test_a_bracketed_name_is_itself_and_never_its_glob_reading(tmp_path):
    for name, text in (("a[bc].py", NAMED), ("ab.py", DECOY), ("ac.py", DECOY)):
        _write(tmp_path, name, text)

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain a[bc].py now")

    assert result.prioritized_paths == ("a[bc].py",) and result.blocking_stop_reason is None


def test_a_bracketed_reference_resolves_literally_when_listed_and_is_main_s_refusal_otherwise(tmp_path):
    """Codex review 4, finding 1: main's bracket refusal stays for every name that is not listed."""
    for name in ("ab.py", "dir/a[bc].py"):
        _write(tmp_path, name, "x")
    policy = workspace_context.FilePolicy(tmp_path)
    index = workspace_context._build_eligible_file_index([tmp_path / "ab.py", tmp_path / "dir" / "a[bc].py"], tmp_path)

    listed = workspace_context._resolve_reference("dir/a[bc].py", policy, index)
    unlisted = workspace_context._resolve_reference(
        "a[bc].py", policy, workspace_context._build_eligible_file_index([tmp_path / "ab.py"], tmp_path)
    )

    assert listed is not None and listed.status is WorkspaceReferenceStatus.RESOLVED and listed.candidates == ("dir/a[bc].py",)
    assert unlisted is None


# --- condition c: the cap and the skip ---------------------------------------------------------------------------------------


def test_over_the_cap_the_text_is_read_as_main_and_the_record_says_why(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_context, "_MAX_LITERAL_PATHS", 2)
    names = ["a(1).py", "b(1).py", "New folder (2)/a.py"]
    for name in names:
        _write(tmp_path, name, "x")
    text = "Explain New folder (2)/a.py and a(1).py"

    result = assemble_workspace_context_for_prompt(tmp_path, task=text)

    assert _new(text, names) == _main(text, names)
    assert result.excluded_counts[workspace_context.LITERAL_SEARCH_SKIPPED] == 3
    assert "New folder (2)/a.py" not in result.prioritized_paths


def test_under_the_cap_the_record_has_no_such_entry(tmp_path):
    _write(tmp_path, "New folder (2)/a.py", "x")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain New folder (2)/a.py")

    assert workspace_context.LITERAL_SEARCH_SKIPPED not in result.excluded_counts
    assert result.prioritized_paths == ("New folder (2)/a.py",)


def test_a_prompt_with_none_of_the_listed_names_characters_does_no_literal_work(monkeypatch):
    def refuse(_odd):
        raise AssertionError("the literal search ran")

    monkeypatch.setattr(workspace_context, "_spellings", refuse)

    assert _new("Explain docs/a.py and b.py please", ["New folder (2)/a.py", "docs/a.py"]) == ("docs/a.py", "b.py")
    assert _new("Explain docs/a.py", ["plain/a.py", "docs/a.py", "spaced name/b.py"]) == ("docs/a.py",)


# --- condition d: the boundary rule, table-driven ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "name", "alone"),
    [
        ("x (1).py", "x (1).py", True),  # the whole text
        ("Explain x (1).py now", "x (1).py", True),
        ("Explain x (1).py.", "x (1).py", True),  # a sentence's full stop
        ("Explain x (1).py, then", "x (1).py", True),
        ('"x (1).py"', "x (1).py", True),
        ("`x (1).py`", "x (1).py", True),
        ("(x (1).py)", "x (1).py", True),
        ("Explain " + BS + '"x (1).py' + BS + '"', "x (1).py", True),  # exception 1: an escaped quote in history JSON
        ("Explain " + Q + "x (1).py" + BS + Q, "x (1).py", True),
        ("Explain x (1).py.gz", "x (1).py", False),  # exception 2: a '.' then a name character continues the name
        ("Explain x (1).pyc", "x (1).py", False),
        ("Explain ax (1).py", "x (1).py", False),
        ("Explain _x (1).py", "x (1).py", False),
        ("Explain 9x (1).py", "x (1).py", False),
        ("Explain docs/x (1).py", "x (1).py", False),  # a separator before: part of a longer path
        ("Explain docs" + BS + "x (1).py", "x (1).py", False),
        ("Explain x (1).py/more", "x (1).py", False),  # a separator after
        ("Explain x (1).py" + BS + "more", "x (1).py", False),
        ("Explain x (1).py_old", "x (1).py", False),
        ("Explain x (1).py-v2", "x (1).py", False),  # "-" continues a name: the pattern takes it inside a segment
        ("Explain a-x (1).py", "x (1).py", False),
        ("Explain a.x (1).py", "x (1).py", False),
        ("Explain x (1).py.md", "x (1).py", False),
        ("Explain ./x (1).py", "x (1).py", True),  # a leading ./ names the same path
        ("Explain ." + BS + "x (1).py", "x (1).py", True),
        ("Explain ../x (1).py", "x (1).py", False),  # but ../ climbs out: part of a longer path
        ("See:x (1).py", "x (1).py", True),
        ("- x (1).py", "x (1).py", True),
        ("=x (1).py", "x (1).py", True),
        ("(x (1).py", "x (1).py", True),
        ("`x (1).py", "x (1).py", True),
        (Q + "x (1).py", "x (1).py", True),
    ],
)
def test_the_one_boundary_rule(text, name, alone):
    at = text.index(name)

    assert workspace_context._stands_alone(text, at, at + len(name)) is alone


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Explain New folder (2)/a.py", ("New folder (2)/a.py",)),
        ("Explain New folder (2)" + BS + "a.py", ("New folder (2)/a.py",)),  # either separator names the listed path
        ("Explain new folder (2)/a.py", ()),  # case is compared exactly on every platform, as the listing compares
        ("Explain NEW FOLDER (2)/a.py", ()),
    ],
)
def test_separators_and_case(text, expected):
    assert _new(text, ["New folder (2)/a.py"]) == expected


@pytest.mark.parametrize(
    "text",
    [
        "New folder (2)/a.py",
        "./New folder (2)/a.py",
        "." + BS + "New folder (2)" + BS + "a.py",
        "(New folder (2)/a.py)",
        '"New folder (2)/a.py"',
        "`New folder (2)/a.py`",
        "--file=New folder (2)/a.py",
        "See:New folder (2)/a.py",
        "- New folder (2)/a.py",
        "1. New folder (2)/a.py",
    ],
)
def test_every_ordinary_left_hand_spelling_still_hits(text):
    """Orchestrator ruling on the boundary characters: the left-hand side is where an ordinary spelling could be lost."""
    assert "New folder (2)/a.py" in _new(text, ["New folder (2)/a.py"])


def test_the_boundary_s_name_characters_are_exactly_the_pattern_s_segment_characters():
    assert workspace_context._FILE_REFERENCE_RE.pattern.count(workspace_context._SEGMENT_CHAR + "+") == 2
    assert workspace_context._SEGMENT_CHAR == r"[\w.-]"


def test_main_s_names_keep_main_s_order_beside_a_literal_hit():
    """Codex review 4, F6: a.py, which main returns first, stays ahead of the names after it."""
    listed = ["a.py!", "a.py"] + [f"b{n}.py" for n in range(1, 8)]
    text = "Compare a.py! with " + " ".join(f"b{n}.py" for n in range(1, 8)) + " and a.py"

    assert _new(text, listed)[:2] == ("a.py!", "a.py") and _main(text, listed)[0] == "a.py"


# --- the character sweep ---------------------------------------------------------------------------------------------------


def _sweep_paths(char: str) -> list[str]:
    return [f"a{char}b/x.py", f"dir/a{char}b.py"]  # in a folder name, and in a file name


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("char", SWEEP + KEPT, ids=lambda c: f"U+{ord(c):04X}")
async def test_sweep_every_character_resolves_whole_through_the_prompt_and_never_the_decoy(tmp_path, char, quoted, required):
    for number, named in enumerate(_sweep_paths(char)):
        root = tmp_path / str(number)
        root.mkdir()
        _write(root, named, NAMED)
        _write(root, "b/x.py" if named.startswith("a") else "b.py", DECOY)
        text = f'"{named}"' if quoted else named

        required.clear()
        result, sent = await _turn(root, f"Explain {text} now")

        if char == "@" and named.startswith("dir/"):
            assert result["stopReason"] == "end_turn" and not sent and required == []
            continue
        assert required and set(required) == {named} and NAMED in sent, (named, required, result["_meta"].get("runStopReason"))


@pytest.mark.parametrize("quoted", [False, True])
@pytest.mark.parametrize("char", SWEEP, ids=lambda c: f"U+{ord(c):04X}")
def test_sweep_a_name_that_is_not_listed_reads_as_main(char, quoted):
    """Known limit 1: a named path that is not in the listing is read as main reads it, tail included."""
    for named in _sweep_paths(char):
        text = f'Explain "{named}" now' if quoted else f"Explain {named} now"
        listed = ["b/x.py", "b.py", "other (1)/c.py"]

        assert _new(text, listed) == _main(text, listed)


# --- condition e: monotone over main -------------------------------------------------------------------------------------------
# Main's reading is pinned: tests/fixtures/acp/p701-main-reading.json holds what origin/main's extract_file_references returned for each
# case (made by the review kit's make_main_golden.py). The checks below are written apart from the code: spans, not substrings.

GOLDEN = json.loads((Path(__file__).resolve().parents[2] / "fixtures" / "acp" / "p701-main-reading.json").read_text(encoding="utf-8"))
PUNCTUATED = GOLDEN["listings"][1][: len(GOLDEN["listings"][1]) - len(GOLDEN["listings"][0])]
PLAIN = GOLDEN["listings"][0]
PROSE = [
    "Explain",
    "see",
    "and",
    "then",
    "now",
    "build",
    "(",
    ")",
    "[",
    "]",
    ",",
    ".",
    ";",
    "+",
    "&",
    '"',
    Q,
    "`",
    "=",
    ":",
    "foo(",
    "x)",
    "@",
    "#",
    "!",
    BS,
    "/",
    "-",
    "._draft",
    BS + '"',
    BS + "n",
    "{",
    "}",
]


def _name_char(char: str) -> bool:
    return char != "" and (char.isalnum() or char in "_.-/" + BS)


def _alone(text: str, start: int, end: int) -> bool:
    """The boundary rule as the table above states it."""
    if start >= 2 and text[start - 2 : start] in ("./", "." + BS) and not (start >= 3 and _name_char(text[start - 3])):
        start -= 2
    if start and _name_char(text[start - 1]):
        return False
    if text[end : end + 2] in (BS + '"', BS + Q):
        return True
    if text[end : end + 1] == ".":
        return not _name_char(text[end + 1 : end + 2])
    return not _name_char(text[end : end + 1])


def _spellings(listed: list[str]) -> dict[str, str]:
    odd = [path for path in listed if any(c.isascii() and not c.isalnum() and not c.isspace() and c not in "_.-/" for c in path)]
    names = {spelling: path for path in odd for spelling in (path, path.replace("/", BS))}
    for path in odd:
        base = path.rsplit("/", 1)[-1]
        if any(c.isascii() and not c.isalnum() and not c.isspace() and c not in "_.-/" for c in base):
            names[base] = base
    return names


def _assert_monotone(text: str, listed: list[str]) -> None:
    exists = set(listed).__contains__
    new = workspace_context.extract_file_references(text, exists, listed)
    main = workspace_context.extract_file_references(text, exists)
    occurrences = workspace_context._main_matches(text, exists)
    hits = workspace_context._literal_hits(text, listed)
    allowed = _spellings(listed)
    for start, end, reference in hits:  # every hit is a listed name's spelling, standing alone where the text holds it
        assert allowed.get(text[start:end]) == reference and _alone(text, start, end), (text, start, end, reference)
    for start, end, reference in occurrences:  # (i) each of main's occurrences survives unless it overlaps a hit
        if not any(first < end and start < last for first, last, _ in hits):
            assert reference in new, (text, reference, start)
    hit_names = {reference for _, _, reference in hits}
    for reference in workspace_context._with_secret_tokens(text, []):  # main's secret-token references survive whole, every one
        if reference in main:  # (Codex verification checks: also one a pattern match inside a hit shares, as .env.local in .env.local!)
            assert reference in new, (text, reference)
    for reference in hit_names:  # and every validated hit is in the result
        assert reference in new, (text, reference)
    assert [reference for reference in new if reference not in main and reference not in hit_names] == [], text  # (ii)
    assert [
        reference
        for reference in main
        if reference not in new
        and not any(  # a lost name lay only inside hits
            not any(first < end and start < last for first, last, _ in hits) for start, end, name in occurrences if name == reference
        )
    ] == [reference for reference in main if reference not in new], text


def test_main_s_reading_is_pinned_and_the_result_is_monotone_over_it():
    failures = []
    for text, which, expected in GOLDEN["cases"]:
        listed = GOLDEN["listings"][which]
        if list(workspace_context.extract_file_references(text, set(listed).__contains__)) != expected:
            failures.append(text)
        _assert_monotone(text, listed)
    assert failures == [], failures[:5]


@GENERATED
@given(
    st.lists(st.sampled_from(PUNCTUATED + PLAIN + PROSE + [" "] * 6), min_size=1, max_size=14),
    st.lists(st.sampled_from(PUNCTUATED + PLAIN), max_size=6),
    st.text(alphabet=string.ascii_letters + "(). ", max_size=8),
)
def test_monotone_over_main_on_generated_prompts(pieces, listed, noise):
    text = "".join(pieces) + noise
    _assert_monotone(text, list(dict.fromkeys(listed)))


@pytest.mark.parametrize(
    ("text", "listed", "faulty"),
    [
        ("Read .env and a.py!", ["a.py!"], ("a.py!",)),  # main's secret reference dropped
        ("Read a(b).py.", ["a(b).py"], ()),  # the validated hit dropped
        ("Read .env.local!", [".env.local!"], (".env.local!",)),  # a secret reference whose name a hit also covers, dropped
    ],
)
def test_the_monotone_check_requires_secret_references_and_hits_to_survive(text, listed, faulty, monkeypatch):
    """Codex verification check, F7: the check fails a result that drops either."""
    _assert_monotone(text, listed)
    real = workspace_context.extract_file_references
    monkeypatch.setattr(
        workspace_context, "extract_file_references", lambda task, exists=None, names=(): faulty if names else real(task, exists, names)
    )
    with pytest.raises(AssertionError):
        _assert_monotone(text, listed)


def test_an_occurrence_outside_every_hit_is_kept_even_when_the_same_name_lies_inside_one():
    """Codex review 4, finding 7: the first a.py stands apart from the hit a.py! and is kept."""
    assert _new("Read a.py and a.py!", ["a.py", "a.py!"]) == ("a.py", "a.py!")


@pytest.mark.parametrize(
    ("text", "listed", "expected"),
    [
        ("Open docs [old] v1/guide.md._draft", ["docs [old] v1/guide.md", "v1/guide.md"], None),  # F1: no hit, so exactly main
        ("Read README.md and build the project.", ["README.md", "tools (old)/build", "scripts/build"], ("README.md",)),  # F2
        ("Read docs/a-b.py!", ["docs/a-b.py", "b.py!"], None),  # "-" continues a name, so b.py! is no hit (orchestrator ruling)
    ],
)
def test_codex4_reading_matches_main_where_no_listed_name_stands_alone(text, listed, expected):
    assert _new(text, listed) == (expected if expected is not None else _main(text, listed))


def test_codex4_finding2_an_extensionless_word_is_not_a_bare_name(tmp_path):
    for name in ("README.md", "tools (old)/build", "scripts/build"):
        _write(tmp_path, name, "x")

    result = assemble_workspace_context_for_prompt(tmp_path, task="Read README.md and build the project.")

    assert result.blocking_stop_reason is None and result.prioritized_paths == ("README.md",)


def test_codex4_finding1_a_bracketed_spaced_name_main_does_not_read_stays_unread(tmp_path, monkeypatch):
    for name in ("docs [old] v1/guide.md", "v1/guide.md"):
        _write(tmp_path, name, "x")
    looked: list[Path] = []
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, **kwargs: looked.append(self) or real(self, **kwargs))

    references = workspace_context.extract_file_references(
        "Open docs [old] v1/guide.md._draft", workspace_context.on_disk(tmp_path), ["docs [old] v1/guide.md", "v1/guide.md"]
    )

    assert references == _main("Open docs [old] v1/guide.md._draft") and looked == []


def test_codex4_finding3_ranking_keeps_the_first_pass_s_cap_decision(monkeypatch):
    monkeypatch.setattr(workspace_context, "_MAX_LITERAL_PATHS", 1)
    named = "pkg/a.py!"  # no space, so #634 reads no whole path and main's reading of the prompt holds pkg/a.py
    diagnostics = (
        workspace_context.WorkspaceReferenceDiagnostic(named, WorkspaceReferenceStatus.RESOLVED, (named,)),
        workspace_context.WorkspaceReferenceDiagnostic("pkg/a.py", WorkspaceReferenceStatus.RESOLVED, ("pkg/a.py",)),
        workspace_context.WorkspaceReferenceDiagnostic("a.py", WorkspaceReferenceStatus.AMBIGUOUS, ("other/a.py", "pkg/a.py")),
    )

    ranked = workspace_context.rank_ambiguity(diagnostics, f"Read {named} now", listed=[named, "x(1).py", "pkg/a.py", "other/a.py"])

    assert [item.status for item in ranked] == [WorkspaceReferenceStatus.RESOLVED] * 2  # main's pkg/a.py settled it, as on main


def test_codex4_finding5_a_name_the_resolver_refuses_is_never_a_literal_candidate():
    assert workspace_context._unspellable(["a*b.py", "a?b.py", "a(b).py", "c[d].py", "C:/x (1).py"]) == ["a(b).py", "c[d].py"]


# --- ordinary prose keeps what it names --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("call foo(bar.py) now", ("bar.py",)),
        ("see [the guide](docs/guide.md) for more", ("docs/guide.md",)),
        ("see docs/guide.md).", ("docs/guide.md",)),
        ("Compare bar.py (old) with docs/guide.md", ("bar.py", "docs/guide.md")),
        ("check [bar.py](https://example.com/x.md) first", ("bar.py",)),
        ("run it with --config=docs/guide.md", ("docs/guide.md",)),
        ("look at @bar.py and **docs/guide.md**", ("bar.py", "docs/guide.md")),
        ("files bar.py,docs/guide.md;bar.py", ("bar.py", "docs/guide.md")),
        ("(see bar.py) and [docs/guide.md]", ("bar.py", "docs/guide.md")),
        ("See:docs/guide.md", ("docs/guide.md",)),  # Codex review 3, finding 1
        ('Compare "bar.py"+docs/guide.md', ("bar.py", "docs/guide.md")),
        ("Compare bar.py+docs/guide.md", ("bar.py", "docs/guide.md")),
    ],
)
def test_prose_with_brackets_and_punctuation_names_what_it_named_before(tmp_path, task, expected):
    for name in ("bar.py", "docs/guide.md", "other/x.md", "New folder (2)/a.py"):
        _write(tmp_path, name, "x")

    result = assemble_workspace_context_for_prompt(tmp_path, task=task)

    assert tuple(item.reference for item in result.diagnostics) == expected
    assert [item.status for item in result.diagnostics] == [WorkspaceReferenceStatus.RESOLVED] * len(expected)


def test_prose_around_a_spaced_name_costs_no_lookups(tmp_path, monkeypatch):
    _write(tmp_path, "bar.py", "x")
    looked: list[Path] = []
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda self, **kwargs: looked.append(self) or real(self, **kwargs))

    references = workspace_context.extract_file_references(
        "see (old) [x](y) bar.py, file (1).txt " * 500, workspace_context.on_disk(tmp_path), ["file (1).txt", "bar.py"]
    )

    assert references == ("bar.py", "file (1).txt") and looked == []


# --- the ruled cases that still apply ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("glue", ["+", "&", "#", ")", "!"])
def test_names_on_both_sides_of_a_punctuation_character_are_both_named(tmp_path, glue):
    _write(tmp_path, "a.py", "x")
    _write(tmp_path, "b.py", "y")

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Compare a.py{glue}b.py now")

    assert result.prioritized_paths == ("a.py", "b.py")


@pytest.mark.parametrize(
    "text",
    [
        "a(b/x.py",
        "foo(b/x.py)",
        "a,b/x.py",
        "--flag=b/x.py",
        "a@b/x.py",
        "a;b/x.py",
        "a[b/x.py",
        "a{b/x.py",
        "a~b/x.py",
        "a(c)b/x.py",
        "a&b/x.py",
        "missing.py+b/x.py",
    ],
)
def test_known_limit_1_a_name_not_in_the_listing_reads_as_main_tail_included(tmp_path, text):
    _write(tmp_path, "b/x.py", DECOY)

    result = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {text} now")

    assert result.prioritized_paths == ("b/x.py",)


def test_known_limit_4_a_name_the_policy_ignores_is_not_listed_and_reads_as_main(tmp_path):
    """The old engine refused it by name; main and this read the text without it. Nothing else is attached."""
    _write(tmp_path, "New folder (2)/a.py", NAMED)
    _write(tmp_path, "a.py", DECOY)
    _write(tmp_path, ".gitignore", "New folder (2)/" + chr(10))

    result = assemble_workspace_context_for_prompt(tmp_path, task="Explain New folder (2)/a.py")

    assert result.diagnostics == () and result.prioritized_paths == ()


def test_known_limit_4_an_extensionless_secret_under_a_punctuated_folder_reads_as_main(tmp_path):
    _write(tmp_path, "certs (old)/id_rsa", "secret-free placeholder")

    result = assemble_workspace_context_for_prompt(tmp_path, task='Read "certs (old)/id_rsa" please')

    assert result.prioritized_paths == () and "secret-free placeholder" not in result.text


@pytest.mark.parametrize(("text", "listed_name"), [('Read "../a (1)/x.py"', "(1)/x.py"), ("Open file (1).txt", "(1).txt")])
def test_known_limit_3_a_listed_name_that_begins_with_punctuation_is_found_where_the_text_holds_it(tmp_path, text, listed_name):
    _write(tmp_path, listed_name, DECOY)

    result = assemble_workspace_context_for_prompt(tmp_path, task=text)

    assert result.prioritized_paths == (listed_name,)


@pytest.mark.parametrize("text", [f"Compare {Q}a.py{Q}+{Q}b.py{Q}", f"Compare {Q}a.py!{Q} with b.py"])
def test_a_listed_name_the_text_holds_literally_is_named_whole_however_it_looks(tmp_path, text):
    literal = text.removeprefix(f"Compare {Q}").removesuffix(Q) if text.endswith(Q) else text
    for name in ("a.py", "b.py", "a.py!", literal):
        _write(tmp_path, name, name)

    result = assemble_workspace_context_for_prompt(tmp_path, task=text)

    assert literal in result.prioritized_paths


def test_a_listed_name_an_escaped_quote_ends_in_history_json_is_read_whole(tmp_path):
    for name, text in (("draft (1).tar.gz", NAMED), ("draft (1).tar", DECOY), (H1, NAMED), ("README.md", DECOY)):
        _write(tmp_path, name, text)
    history = '{"1":{"user_prompt":"Explain ' + BS + '"draft (1).tar.gz' + BS + '" and ' + BS + '"' + H1 + BS + '""}}'

    result = assemble_workspace_context_for_prompt(tmp_path, task=history)

    assert result.prioritized_paths == ("draft (1).tar.gz", H1)


@pytest.mark.parametrize(
    ("files", "text", "expected"),
    [
        (["guide.md!", "guide.md"], 'Read "guide.md!"then summarize it.', ("guide.md!",)),  # Codex review 3, finding 2
        (["docs/draft (1).tar"], "Read docs/draft (1).tar.gz", ()),  # finding 4: a missing longer name never binds its prefix
        (["pkg/a,b.py", "b.py"], 'Explain "a,b.py" now', ("pkg/a,b.py",)),  # a bare punctuated basename
        (["a.py!", "a.py"], f"It{Q}s time to read {Q}a.py!{Q} now", ("a.py!",)),
        (["a.py"], 'Read "C:/x is on Windows, see a.py"', ("a.py",)),
        (["docs (old)/guide.md", "guide.md"], 'Read "docs (old)/guide.md" please', ("docs (old)/guide.md",)),
    ],
)
def test_reviewed_forms(tmp_path, files, text, expected):
    for name in files:
        _write(tmp_path, name, name)

    result = assemble_workspace_context_for_prompt(tmp_path, task=text)

    assert result.prioritized_paths == expected


@pytest.mark.parametrize(
    "staging",
    [
        ".optimus-write-0123456789abcdef.tmp",
        "New folder (2)/.optimus-write-0123456789abcdef.tmp",
        "a(c)b/.optimus-write-fedcba9876543210.tmp",
    ],
)
def test_a_leftover_staging_file_is_never_a_literal_candidate_and_never_attached(tmp_path, staging):
    """Orchestrator ruling (#704's staging writes): the file policy denies an unfinished Optimus write (deny.staging_file), so it is never
    listed and the literal step never sees it, whatever folder it sits in. Named, it is refused by name (main's reading); never attached."""
    _write(tmp_path, staging, "PARTIAL")
    _write(tmp_path, "New folder (2)/a.py", NAMED)
    policy = workspace_context.FilePolicy(tmp_path)
    listed = [decision.relative_path for decision in policy.walk(purpose=workspace_context.FilePurpose.AUTOMATIC) if decision.allowed]

    named = assemble_workspace_context_for_prompt(tmp_path, task=f"Explain {staging} and New folder (2)/a.py")
    beside = assemble_workspace_context_for_prompt(tmp_path, task="Explain New folder (2)/a.py")

    assert staging not in listed and workspace_context._unspellable(listed) == ["New folder (2)/a.py"]
    assert "PARTIAL" not in named.text and staging not in named.prioritized_paths
    assert named.blocking_stop_reason in (None, "WORKSPACE_REFERENCE_NOT_READABLE")
    assert beside.prioritized_paths == ("New folder (2)/a.py",) and "PARTIAL" not in beside.text


@pytest.mark.parametrize("mode", ["chat", "agent"])
async def test_masked_listed_path_stops_with_reason_without_disclosure(tmp_path, mode):
    _write(tmp_path, "dir/a@b.py", NAMED)
    _write(tmp_path, "a-decoy.py", DECOY)
    [(result, sent, outbound)] = await _turns(tmp_path, "Explain dir/a@b.py and email person@example.com", mode=mode)
    notices = _strings([n["params"] for n in outbound.notifications])
    assert not sent
    assert any("mask" in notice.lower() and "workspace" in notice.lower() for notice in notices)
    assert all("person@example.com" not in notice and "a@b.py" not in notice for notice in notices)


@pytest.mark.parametrize("reference", ["dir/a@b.py", "a@b.py", '"dir/a@b.py"', r"dir\a@b.py"])
async def test_masked_workspace_reference_stops_for_each_spelling(tmp_path, reference):
    _write(tmp_path, "dir/a@b.py", NAMED)
    _write(tmp_path, "a-decoy.py", DECOY)
    [(result, sent, outbound)] = await _turns(tmp_path, f"Explain {reference}")
    notices = _strings([n["params"] for n in outbound.notifications])
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in notice.lower() for notice in notices)
    assert all("a@b.py" not in notice for notice in notices)


async def test_unlisted_email_remains_masked_and_prompt_runs(tmp_path):
    _write(tmp_path, "a-decoy.py", DECOY)
    [(result, sent, _)] = await _turns(tmp_path, "Explain a-decoy.py and email person@example.com")
    assert result["stopReason"] == "end_turn" and sent
    assert "person@example.com" not in sent


async def test_unrelated_email_is_not_stopped_by_many_unrelated_odd_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_context, "_MAX_LITERAL_PATHS", 1)
    _write(tmp_path, "one (1).py", "one")
    _write(tmp_path, "two (2).py", "two")
    [(result, sent, _)] = await _turns(tmp_path, "Explain the code and email person@example.com")
    assert result["stopReason"] == "end_turn" and sent and "person@example.com" not in sent


async def test_inventory_error_stops_masked_candidate_without_echo(tmp_path, monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise OSError("private path")

    monkeypatch.setattr("optimus.acp.spec.FilePolicy.names", fail)
    [(result, sent, outbound)] = await _turns(tmp_path, "Explain dir/a@b.py")
    notices = _strings([n["params"] for n in outbound.notifications])
    assert result["stopReason"] == "end_turn" and not sent
    assert all("private path" not in notice and "a@b.py" not in notice for notice in notices)
    records = [
        record.getMessage() for record in caplog.records if "masked workspace reference inventory unavailable" in record.getMessage()
    ]
    assert records == ["masked workspace reference inventory unavailable (OSError)"]
    assert all("private path" not in record.getMessage() for record in caplog.records)


async def test_masked_path_stops_before_attached_context_preparation(tmp_path):
    from tests.unit.acp.test_context_engine_admission import make_attachment

    _write(tmp_path, "dir/a@b.py", NAMED)
    _write(tmp_path, "a-decoy.py", DECOY)
    [(result, sent, outbound)] = await _turns(tmp_path, "Explain dir/a@b.py", attachment=make_attachment())
    notices = _strings([n["params"] for n in outbound.notifications])
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in notice.lower() for notice in notices)


@pytest.mark.parametrize("text", ["Compare c.py+a@b.py", "diff x%a@b.py"])
async def test_email_match_containing_a_listed_basename_stops(tmp_path, text):
    _write(tmp_path, "a@b.py", NAMED)
    _write(tmp_path, "c.py", DECOY)
    [(result, sent, outbound)] = await _turns(tmp_path, text)
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in item.lower() for item in _strings([n["params"] for n in outbound.notifications]))


async def test_masked_binary_name_is_stopped_before_attached_context(tmp_path):
    from tests.unit.acp.test_context_engine_admission import make_attachment

    path = tmp_path / "icons" / "logo@2x.png"
    path.parent.mkdir()
    path.write_bytes(b"\x00\xff\x00")
    [(result, sent, outbound)] = await _turns(tmp_path, "Inspect icons/logo@2x.png", attachment=make_attachment())
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in item.lower() for item in _strings([n["params"] for n in outbound.notifications]))


async def test_matching_candidate_limit_stops_with_uncertainty(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_context, "_MAX_LITERAL_PATHS", 1)
    _write(tmp_path, "one/bob@example.com", "one")
    _write(tmp_path, "two/bob@example.com", "two")
    [(result, sent, outbound)] = await _turns(tmp_path, "Email bob@example.com")
    notices = _strings([n["params"] for n in outbound.notifications])
    assert result["stopReason"] == "end_turn" and not sent
    assert any("could not be checked" in text for text in notices)
    assert all("bob@example.com" not in text for text in notices)


async def test_masked_preflight_does_not_read_file_contents(tmp_path, monkeypatch):
    _write(tmp_path, "dir/a@b.py", NAMED)

    def fail(*args, **kwargs):
        raise AssertionError("content walk used")

    monkeypatch.setattr("optimus.acp.spec.FilePolicy.walk", fail)
    [(result, sent, _)] = await _turns(tmp_path, "Explain dir/a@b.py")
    assert result["stopReason"] == "end_turn" and not sent


@pytest.mark.parametrize("named", ["main.py@feature.branch", "folder with space/a@b.py"])
async def test_exact_listed_masked_names_stop(tmp_path, named):
    _write(tmp_path, named, NAMED)
    [(result, sent, outbound)] = await _turns(tmp_path, f'Explain "{named}"')
    notices = _strings([n["params"] for n in outbound.notifications])
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in text.lower() for text in notices)


async def test_unlisted_larger_email_token_does_not_imply_a_file_reference(tmp_path):
    _write(tmp_path, "main.py", NAMED)
    [(result, sent, _)] = await _turns(tmp_path, "Explain main.py@feature.branch")
    assert result["stopReason"] == "end_turn" and sent and "main.py@feature.branch" not in sent


async def test_unmentioned_files_under_email_folder_do_not_exhaust_candidate_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_context, "_MAX_LITERAL_PATHS", 1)
    _write(tmp_path, "mail/bob@example.com/x.py", "one")
    _write(tmp_path, "mail/bob@example.com/y.py", "two")
    [(result, sent, _)] = await _turns(tmp_path, "Email bob@example.com")
    assert result["stopReason"] == "end_turn" and "Current question: Email **********" in sent


async def test_oversized_sanitized_prompt_skips_inventory(tmp_path, monkeypatch):
    from optimus.acp.conversation import CONVERSATION_MAX_BYTES

    def fail(*args, **kwargs):
        raise AssertionError("inventory should not run for a prompt admission must reject")

    monkeypatch.setattr("optimus.acp.spec.FilePolicy.names", fail)
    [(result, sent, _)] = await _turns(tmp_path, "x" * (CONVERSATION_MAX_BYTES + 1) + " person@example.com")
    assert result["stopReason"] == "end_turn" and not sent


async def test_cancel_during_masked_name_inventory_stops_without_notice(tmp_path, monkeypatch):
    import threading

    _write(tmp_path, "dir/a@b.py", NAMED)
    started, release = threading.Event(), threading.Event()
    real = workspace_context.FilePolicy.names

    def held(policy):
        started.set()
        assert release.wait(5)
        return real(policy)

    monkeypatch.setattr(workspace_context.FilePolicy, "names", held)
    gateway = _SamePlan("unused")
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(_RealRunner(gateway)),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    sid = (await _rpc(adapter, new))["result"]["sessionId"]
    request = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "session/prompt",
        "params": {"sessionId": sid, "prompt": [{"type": "text", "text": "Explain dir/a@b.py"}]},
    }
    task = asyncio.create_task(_rpc(adapter, request))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        await adapter.handle_client_notification({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}})
    finally:
        release.set()
    response = await asyncio.wait_for(task, 10)
    assert response["result"]["stopReason"] == "cancelled" and not gateway.calls
    assert not any("workspace reference" in x.lower() for x in _strings([n["params"] for n in outbound.notifications]))


async def test_a_listed_name_overlapped_by_an_earlier_email_stops(tmp_path):
    _write(tmp_path, "b.pya@b.py", NAMED)
    [(result, sent, outbound)] = await _turns(tmp_path, "Explain a@b.pya@b.py")
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in item.lower() for item in _strings([n["params"] for n in outbound.notifications]))


async def test_an_at_prefixed_listed_name_glued_to_email_stops(tmp_path):
    _write(tmp_path, "@b.py", NAMED)
    [(result, sent, outbound)] = await _turns(tmp_path, "Explain c.py+@b.py")
    assert result["stopReason"] == "end_turn" and not sent
    assert any("workspace reference" in item.lower() for item in _strings([n["params"] for n in outbound.notifications]))
