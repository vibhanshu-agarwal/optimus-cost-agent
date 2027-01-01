"""#711: a directive names a path that holds a space by quoting it, READ "New folder (2)/a.py". The quoted form applies only
to a path with a space, never begins with a blank, and every unquoted line keeps main's meaning. A plan stored before the
change replays to main's directives or not at all. The end-to-end cases go through `session/prompt` behind the real
adapter and the real runner."""

from __future__ import annotations

import asyncio
import hashlib

import pytest

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, _completion_message, _shown
from optimus.agent import prompts
from optimus.agent.directives import (
    AgentDirectiveParseError,
    AgentDirectivePathError,
    AgentEditDirective,
    AgentWriteDirective,
    bind_edit_base,
    is_directive_line,
    parse_agent_plan,
    parse_index_tool_reply,
)
from optimus.agent.edits import edit_failure_text
from optimus.agent.models import AgentApproval, AgentRunResult, AgentRunStatus
from optimus.agent.planning_loop import PLANNING_PARSE_FEEDBACK, PlanningTurnKind, PlanningTurnParseError, parse_planning_turn
from optimus.agent.state_store import QUOTED_PATHS_RECORD_VERSION
from optimus.runtime.modes import ExecutionMode
from optimus.tools.line_endings import WRITE_LINE_ENDINGS_MIXED, write_line_endings_mixed_text
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_markdown_path_display import _live
from tests.unit.acp.test_spec_protocol import _recording_outbound, _rpc
from tests.unit.agent.test_context_plan_binding import _plan, _request
from tests.unit.agent.test_directive_path_characters import _RealRunner, _SamePlan, _strings

LF = chr(10)
SPACED = "New folder (2)/a.py"
HEX = "0" * 64


def _edit(header: str) -> str:
    return LF.join([header, "<<<<<<< OLD", "old", "======= NEW", "new", ">>>>>>> END", ""])


# --- the grammar ---------------------------------------------------------------------------------------------------------


def test_a_quoted_read_write_and_edit_name_the_path_inside_the_quotes():
    assert parse_agent_plan(f'READ "{SPACED}"' + LF).read_paths == (SPACED,)
    assert parse_agent_plan(f'WRITE "{SPACED}"' + LF + "x = 1" + LF).write == AgentWriteDirective(SPACED, "x = 1" + LF)
    edit = parse_agent_plan(_edit(f'EDIT "{SPACED}"'), edit_base="forbidden").write
    assert isinstance(edit, AgentEditDirective) and edit.path == SPACED and edit.base_sha256 is None


def test_a_quoted_edit_keeps_its_bound_base_token():
    edit = parse_agent_plan(_edit(f'EDIT "{SPACED}" base_sha256={HEX}'), edit_base="required").write
    assert isinstance(edit, AgentEditDirective) and (edit.path, edit.base_sha256) == (SPACED, HEX)


def test_binding_a_quoted_edit_keeps_its_header_spelling():
    bound = bind_edit_base(_edit(f'EDIT "{SPACED}"'), base_sha256=HEX)
    assert bound.splitlines()[0] == f'EDIT "{SPACED}" base_sha256={HEX}'


def test_a_file_named_like_the_base_token_is_named_by_quoting_it():
    edit = parse_agent_plan(_edit(f'EDIT "a.py base_sha256={HEX}"')).write
    assert isinstance(edit, AgentEditDirective) and (edit.path, edit.base_sha256) == (f"a.py base_sha256={HEX}", None)


def test_doubled_spaces_inside_the_quotes_are_kept():
    assert parse_agent_plan('READ "a  b.py"' + LF).read_paths == ("a  b.py",)


def test_a_bulleted_quoted_directive_is_one_too():
    assert parse_agent_plan(f'- READ "{SPACED}"' + LF).read_paths == (SPACED,)


@pytest.mark.parametrize("line", ['READ "a.py"', 'WRITE "a.py"'])
def test_a_quoted_path_without_a_space_is_what_it_is_on_main_a_path_error(line):
    """Codex note review 1: on main this is a path error, and that error decides which line split wins."""
    with pytest.raises(AgentDirectivePathError):
        parse_agent_plan(line + LF + "x" + LF)


@pytest.mark.parametrize(
    "line",
    [
        'READ " a.py"',  # a leading blank (Codex note review 3)
        'READ "a.py"  # new file',  # a tail after the quotes
        'READ "a b.py',  # unterminated
        'READ "a b" c',
        'READ "a b.py "',  # a trailing blank
        'LIST "Team Docs' + chr(0xA0) + '"',  # a trailing no-break space (Codex code review 1)
    ],
)
def test_a_malformed_quoted_line_is_no_directive(line):
    assert not is_directive_line(line)
    with pytest.raises(AgentDirectiveParseError):
        parse_agent_plan(line + LF)


@pytest.mark.parametrize("path", ["", "a b.py.", "a b/c:d.py", "a b/../c.py", "C: a/b.py"])
def test_the_path_rule_judges_the_quoted_path(path):
    with pytest.raises(AgentDirectivePathError):
        parse_agent_plan(f'WRITE "{path}"' + LF + "x" + LF)


@pytest.mark.parametrize(
    "plan",
    [
        "READ the docs first" + LF + "READ a.py" + LF,
        "WRITE notes.md" + LF + "WRITE the summary here" + LF,
        "WRITE README.md" + LF + "READ THIS FIRST" + LF,
        f"EDIT a.py base_sha256={HEX}" + LF + "<<<<<<< OLD" + LF + "x" + LF + "======= NEW" + LF + "y" + LF + ">>>>>>> END" + LF,
    ],
)
def test_an_unquoted_line_keeps_main_s_meaning(plan):
    assert parse_agent_plan(plan) == parse_agent_plan(plan, quoted_paths=False)


def test_a_quoted_line_is_main_s_grammar_with_quoted_paths_off():
    with pytest.raises(AgentDirectiveParseError):
        parse_agent_plan(f'READ "{SPACED}"' + LF, quoted_paths=False)


# --- index tools ---------------------------------------------------------------------------------------------------------


def test_outline_and_list_take_a_quoted_path():
    [outline, listing] = parse_index_tool_reply(f'OUTLINE "{SPACED}"' + LF + 'LIST "New folder (2)"')
    assert (outline.tool, outline.argument, listing.tool, listing.argument) == ("OUTLINE", SPACED, "LIST", "New folder (2)")


def test_symbols_and_search_keep_their_own_reading():
    [symbols] = parse_index_tool_reply("SYMBOLS foo")
    [search] = parse_index_tool_reply('SEARCH "exact text"')
    assert (symbols.argument, search.argument) == ("foo", '"exact text"')
    assert parse_index_tool_reply('SYMBOLS "a b"') is None


def test_a_quoted_index_path_without_a_space_keeps_its_quotes_as_on_main():
    [outline] = parse_index_tool_reply('OUTLINE "a.py"')
    assert outline.argument == '"a.py"'


def test_a_leading_blank_never_reaches_the_list_tool():
    """Codex note review 3: the toolbox guarded ' docs' while the list tool listed 'docs'."""
    assert parse_index_tool_reply('LIST " docs"') is None


def test_no_whitespace_at_either_end_reaches_the_list_tool():
    """Codex code review 1: 'Team Docs' plus a no-break space was guarded as itself and listed as 'Team Docs'."""
    assert parse_index_tool_reply('LIST "Team Docs' + chr(0xA0) + '"') is None
    assert parse_index_tool_reply('LIST "' + chr(0xA0) + 'Team Docs"') is None


# --- the ranged READ -----------------------------------------------------------------------------------------------------


def test_a_quoted_ranged_read_names_the_path():
    decision = parse_planning_turn("OBSERVE: the header" + LF + f'READ: "{SPACED}"#bytes=0:10' + LF)
    assert decision.kind is PlanningTurnKind.READ_MORE and decision.read_requests[0].path == SPACED


# --- the correction notice -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [
        f"WRITE {SPACED}" + LF + "x = 1" + LF,
        "READ a.py" + LF + f"WRITE {SPACED}" + LF + "x = 1" + LF,  # would settle read-only (Codex note review 4)
        "READ a.py" + LF + "WRITE a.py  # new file" + LF + "x = 1" + LF,
        "OBSERVE: the header" + LF + f"READ: {SPACED}#bytes=0:10" + LF,
    ],
)
def test_an_unquoted_spaced_path_gets_its_own_notice(reply):
    with pytest.raises(PlanningTurnParseError) as caught:
        parse_planning_turn(reply)
    assert caught.value.code == "PLAN_PATH_UNQUOTED"


def test_an_unquoted_spaced_index_path_gets_the_notice_when_index_tools_are_on():
    """Codex code review 4."""
    with pytest.raises(PlanningTurnParseError) as caught:
        parse_planning_turn("OUTLINE Team Notes.md" + LF, index_tools=True)
    assert caught.value.code == "PLAN_PATH_UNQUOTED"


def test_an_accepted_plan_s_bare_spaced_read_is_ignored_as_on_main():
    """Codex code review 4, ruled: the operand may be prose (READ the docs first); a missed READ loses evidence, not a change."""
    assert parse_planning_turn("READ a.py" + LF + "READ Team Notes.md" + LF).directives.read_paths == ("a.py",)


def test_the_notice_says_how_and_is_not_the_longest():
    notice = PLANNING_PARSE_FEEDBACK["PLAN_PATH_UNQUOTED"]
    assert 'WRITE "My Notes/a.md"' in notice and "nothing after it" in notice
    longest = max(len(text.encode("utf-8")) for code, text in PLANNING_PARSE_FEEDBACK.items() if code != "PLAN_PATH_UNQUOTED")
    assert len(notice.encode("utf-8")) < longest


# --- the prompt ----------------------------------------------------------------------------------------------------------


def test_every_planner_grammar_teaches_the_quoted_form():
    assert 'READ "My Notes/a.md"' in prompts._MULTI_TURN_DIRECTIVE_GRAMMAR
    assert 'READ: "My Notes/a.md"#bytes=0:10' in prompts._MULTI_TURN_DIRECTIVE_GRAMMAR
    assert 'READ "My Notes/a.md"' in prompts._DIRECTIVE_GRAMMAR
    assert '"<relative-path with a space>"' in prompts._INDEX_TOOL_GRAMMAR
    assert 'SEARCH_FILE: "My Notes/a.md" "section title"' in prompts._FILE_SEARCH_GRAMMAR
    assert "p409" in prompts.MULTI_TURN_PLANNER_PROMPT_VERSION
    # Plan 12.17 Task 4 moved both indexed prompts on again (the DEPS grammar); they still teach the quoted form
    assert all("p1217" in version for version in (prompts.INDEXED_PLANNER_PROMPT_VERSION, prompts.INDEXED_CHAT_PROMPT_VERSION))
    assert 'TEST pytest "New folder/test_a.py"' in prompts._DIRECTIVE_GRAMMAR
    assert 'TEST pytest "New folder/test_a.py"' in prompts._MULTI_TURN_DIRECTIVE_GRAMMAR
    assert all(
        "p258" in version  # after #721, which taught it
        for version in (
            prompts.AGENT_PLANNER_PROMPT_VERSION,
            prompts.INDEXED_PLANNER_PROMPT_VERSION,
        )
    )


def test_the_re_read_hint_quotes_a_spaced_path():
    sections = prompts._multi_turn_evidence(
        initial_workspace_context="x",
        initial_workspace_file_sizes={SPACED: 4, "a.py": 2},
        required_file_sizes=None,
        carried_observations_envelope="",
        current_read_evidence_envelope="",
        mcp_evidence_envelope="",
        recovery_note="",
    )
    text = "".join(sections)
    assert f'READ: "{SPACED}"#bytes=0:4' in text and "READ: a.py#bytes=0:2" in text


# --- stored plans --------------------------------------------------------------------------------------------------------


def _stored(tmp_path, plan_text: str, version: int):
    """A record of `version` stored under the hash of its own text, as that version's approval would be (Codex code review 6)."""
    runner, gateway, store, _, planned = _plan(tmp_path)
    record = store.load_plan(run_id="session-1:3", plan_hash=planned.plan_hash)
    plan_hash = hashlib.sha256(plan_text.encode("utf-8")).hexdigest()
    # a record of an older version has no dependency fields (Plan 12.17 Task 4)
    update = {
        "plan_text": plan_text,
        "plan_hash": plan_hash,
        "record_version": version,
        "dependency_bound": None,
        "dependency_receipt": None,
        "resolved_destination": None,
    }
    store.save_plan(record.model_copy(update=update))
    return runner, gateway, AgentApproval(approved=True, approval_id="approval-1", plan_hash=plan_hash)


def test_a_new_record_is_at_least_version_three(tmp_path):
    _, _, store, _, planned = _plan(tmp_path)
    # The destination-binding version also keeps quoted paths.
    assert store.load_plan(run_id="session-1:3", plan_hash=planned.plan_hash).record_version == 6 > QUOTED_PATHS_RECORD_VERSION


def test_a_legacy_record_whose_meaning_changed_asks_for_a_new_plan(tmp_path):
    """On main this WRITE's body ends with the line READ "my notes.md"; with quoted paths the body is cut there and the plan
    gains a READ. A version 2 approval meant main's reading, so nothing of it runs."""
    text = LF.join(["WRITE example.py", "x = 1", "", 'READ "my notes.md"', ""])
    runner, gateway, approval = _stored(tmp_path, text, 2)
    before = (tmp_path / "example.py").read_text(encoding="utf-8")

    result = runner.run(_request(tmp_path, digest="a" * 64, approval=approval))

    assert result.stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED" and result.mutation_count == 0
    assert (tmp_path / "example.py").read_text(encoding="utf-8") == before


def test_a_legacy_record_with_main_s_meaning_replays_unchanged(tmp_path):
    runner, _, approval = _stored(tmp_path, LF.join(["Look first.", "READ example.py", ""]), 2)

    result = runner.run(_request(tmp_path, digest="a" * 64, approval=approval))

    assert result.status is AgentRunStatus.COMPLETED and result.plan_hash == approval.plan_hash
    assert [call.summary for call in result.tool_calls] == ["read example.py"]


def test_a_legacy_record_s_write_names_no_approved_state_so_it_asks_for_a_new_plan(tmp_path):
    """#258: what the person approved to replace is not in an older record, so nothing is written over the file."""
    runner, _, approval = _stored(tmp_path, LF.join(["WRITE example.py", "x = 1", ""]), 2)
    before = (tmp_path / "example.py").read_bytes()

    result = runner.run(_request(tmp_path, digest="a" * 64, approval=approval))

    assert "WRITE_SOURCE_UNSEEN" in result.output_text and result.mutation_count == 0
    assert (tmp_path / "example.py").read_bytes() == before


# --- shown text ----------------------------------------------------------------------------------------------------------

MARKDOWN_SPACED = "[x](https://a.example) dir [y](https://b.example), because z.md"  # links on both sides of a space


def _result(stop_reason: str, output_text: str) -> AgentRunResult:
    return AgentRunResult(
        run_id="r",
        session_id=None,
        execution_mode=ExecutionMode.AGENT,
        status=AgentRunStatus.FAILED,
        final_state="FAILED",
        output_text=output_text,
        tool_calls=(),
        stop_reason=stop_reason,
    )


def test_an_edit_failure_escapes_the_whole_spaced_path():
    text = edit_failure_text("EDIT_OLD_NOT_FOUND", MARKDOWN_SPACED)
    shown = _completion_message(_result("EDIT_NOT_APPLICABLE", text), _shown)
    assert _live(shown) == [] and shown.endswith("(EDIT_OLD_NOT_FOUND)")


@pytest.mark.parametrize("path", ["Team  Notes/a.md", "a   b/[x](y).md"])
def test_a_shown_path_keeps_its_runs_of_spaces(path):
    """Codex code review 3: `Team  Notes/a.md` must not be shown as `Team Notes/a.md`, another file's name."""
    edit = _completion_message(_result("EDIT_NOT_APPLICABLE", edit_failure_text("EDIT_OLD_NOT_FOUND", path)), _shown)
    mixed = _completion_message(_result(WRITE_LINE_ENDINGS_MIXED, write_line_endings_mixed_text(path)), _shown)
    assert _shown(path).count(" ") == path.count(" ") and _shown(path) in edit and _shown(path) in mixed and _live(edit) == []


def test_a_mixed_line_endings_stop_escapes_the_whole_spaced_path():
    shown = _completion_message(_result(WRITE_LINE_ENDINGS_MIXED, write_line_endings_mixed_text(MARKDOWN_SPACED)), _shown)
    assert _live(shown) == [] and "has mixed line endings" in shown


# --- through session/prompt ----------------------------------------------------------------------------------------------


async def _drive(tmp_path, plan: str, *, option: str = "approve"):
    gateway = _SamePlan(plan)
    runner = _RealRunner(gateway)
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=tmp_path, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    session_id = (await _rpc(adapter, new))["result"]["sessionId"]
    prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": f"Change {SPACED}"}]}
    task = asyncio.create_task(_rpc(adapter, {"jsonrpc": "2.0", "id": 2, "method": "session/prompt", "params": prompt}))
    permission = asyncio.create_task(outbound.wait_for_request("session/request_permission"))
    await asyncio.wait({task, permission}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    if permission.done():
        outbound.respond(permission.result()["id"], {"outcome": {"outcome": "selected", "optionId": option}})
    else:
        permission.cancel()
    response = await asyncio.wait_for(task, timeout=10)
    return response["result"], outbound, gateway


def _spaced_file(tmp_path, text: str = "old" + LF):
    target = tmp_path / "New folder (2)" / "a.py"
    target.parent.mkdir()
    target.write_text(text, encoding="utf-8")
    return target


def _approval_text(outbound) -> str:
    [request] = [r for r in outbound.requests if r["method"] == "session/request_permission"]
    return "".join(_strings(request["params"]))


async def test_a_quoted_write_is_planned_approved_and_applied(tmp_path):
    target = _spaced_file(tmp_path)

    result, outbound, _ = await _drive(tmp_path, f'READ "{SPACED}"' + LF + f'WRITE "{SPACED}"' + LF + "x = 1" + LF)

    assert result["stopReason"] == "end_turn" and result["_meta"]["runStopReason"] is None, result
    assert target.read_text(encoding="utf-8") == "x = 1" + LF
    assert f'WRITE "{SPACED}"' in _approval_text(outbound)
    sent = _strings([n["params"] for n in outbound.notifications])
    escaped = _shown(SPACED)  # the whole path, escaped as #688 shows it
    assert escaped != SPACED and f"read {escaped}" in sent and f"wrote {escaped}" in sent


async def test_a_quoted_edit_is_planned_approved_and_applied(tmp_path):
    target = _spaced_file(tmp_path)

    result, outbound, _ = await _drive(tmp_path, _edit(f'EDIT "{SPACED}"'))

    assert result["stopReason"] == "end_turn" and result["_meta"]["runStopReason"] is None, result
    assert target.read_text(encoding="utf-8") == "new" + LF
    assert f'EDIT "{SPACED}" base_sha256=' in _approval_text(outbound)


async def test_a_declined_quoted_write_changes_nothing(tmp_path):
    target = _spaced_file(tmp_path)

    result, _, _ = await _drive(tmp_path, f'WRITE "{SPACED}"' + LF + "x = 1" + LF, option="cancel")

    assert target.read_text(encoding="utf-8") == "old" + LF and result["_meta"]["outcome"] == "rejected", result


async def test_an_unquoted_spaced_write_is_told_to_quote_and_changes_nothing(tmp_path):
    target = _spaced_file(tmp_path)

    result, _, gateway = await _drive(tmp_path, f"WRITE {SPACED}" + LF + "x = 1" + LF)

    assert result["_meta"]["runStopReason"] == "PLANNING_UNPARSEABLE_RESPONSE"
    assert target.read_text(encoding="utf-8") == "old" + LF
    assert PLANNING_PARSE_FEEDBACK["PLAN_PATH_UNQUOTED"] in gateway.calls[1]


class _Replies(_SamePlan):
    """Each planning turn returns the next reply; the last one repeats."""

    def __init__(self, *replies: str) -> None:
        super().__init__(replies[-1])
        self._replies = list(replies)

    def create_response(self, *, model, input_text, metadata=None):
        self._plan = self._replies[min(len(self.calls), len(self._replies) - 1)]
        return super().create_response(model=model, input_text=input_text, metadata=metadata)


async def _session(tmp_path, gateway):
    outbound = _recording_outbound()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(_RealRunner(gateway)),
        workspace_root=tmp_path,
        sessions=InMemoryAcpSpecSessionStore(),
        outbound=outbound,
    )
    new = {"jsonrpc": "2.0", "id": 1, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}}
    return adapter, outbound, (await _rpc(adapter, new))["result"]["sessionId"]


async def _prompt(adapter, outbound, session_id, text: str, number: int, option: str = "approve"):
    prompt = {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]}
    task = asyncio.create_task(_rpc(adapter, {"jsonrpc": "2.0", "id": number, "method": "session/prompt", "params": prompt}))
    permission = asyncio.create_task(outbound.wait_for_request("session/request_permission"))
    await asyncio.wait({task, permission}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    if permission.done():
        outbound.respond(permission.result()["id"], {"outcome": {"outcome": "selected", "optionId": option}})
    else:
        permission.cancel()
    return (await asyncio.wait_for(task, timeout=10))["result"]


async def test_an_unquoted_reply_is_corrected_and_the_retry_applies_within_the_turn(tmp_path):
    """The orchestrator's condition (i): the notice is what stands between P9-a1's unquoted form and a failed turn."""
    target = _spaced_file(tmp_path)
    show = "OBSERVE: the file" + LF + f'READ: "{SPACED}"#bytes=0:{target.stat().st_size}' + LF
    gateway = _Replies(f"WRITE {SPACED}" + LF + "x = 1" + LF, show, f'WRITE "{SPACED}"' + LF + "x = 1" + LF)
    adapter, outbound, session_id = await _session(tmp_path, gateway)

    result = await _prompt(adapter, outbound, session_id, f"Change {SPACED}", 2)

    assert result["stopReason"] == "end_turn" and result["_meta"]["runStopReason"] is None, result
    assert target.read_text(encoding="utf-8") == "x = 1" + LF
    assert len(gateway.calls) == 3 and PLANNING_PARSE_FEEDBACK["PLAN_PATH_UNQUOTED"] in gateway.calls[1]


MARKDOWN_FOLDER_PATH = "New folder/[x](y).md"


async def test_every_shown_surface_escapes_a_spaced_markdown_path_whole(tmp_path):
    """Approval, tool cards, the completion and /why show the unquoted path, escaped as #688 does; the plan stays fenced."""
    (tmp_path / "New folder").mkdir()
    gateway = _SamePlan(f'WRITE "{MARKDOWN_FOLDER_PATH}"' + LF + "hello" + LF)
    adapter, outbound, session_id = await _session(tmp_path, gateway)

    result = await _prompt(adapter, outbound, session_id, "Create the note", 2)
    why = await _prompt(adapter, outbound, session_id, "/why", 3)

    assert result["stopReason"] == "end_turn" and why["stopReason"] == "end_turn"
    assert (tmp_path / "New folder" / "[x](y).md").read_text(encoding="utf-8") == "hello" + LF
    sent = _strings([n["params"] for n in outbound.notifications]) + _strings(list(outbound.requests))
    assert [(text, _live(text)) for text in sent if _live(text)] == []
    assert f"wrote {_shown(MARKDOWN_FOLDER_PATH)}" in sent


@pytest.mark.parametrize(
    "reply",
    [
        "WRITE guide.md" + LF + "MCP_LIST is explained here" + LF + "WRITE the summary here" + LF,  # both lines are the body
        "```" + LF + "READ a.py" + LF + "```" + LF + "WRITE the summary here" + LF,  # after the fence the parser reads
    ],
)
def test_the_notice_never_refuses_a_plan_the_final_parser_accepts_by_its_own_boundaries(reply):
    """Codex code review 2: the notice found lines by the planning surface's rules, not the final parser's."""
    assert parse_planning_turn(reply).kind is PlanningTurnKind.FINAL_PLAN


# --- Rule A and Rule B (orchestrator, after Codex code review round 2) ----------------------------------------------------


@pytest.mark.parametrize(
    ("path", "named"),
    [
        ("a  b.py", True),  # doubled plain spaces are kept
        ("New folder (2)/a b.py", True),
        ("Team Docs" + chr(0xA0) + "/a b.md", False),  # a no-break space
        ("a" + chr(9) + "b c.py", False),  # a tab
        ("a b.py ", False),  # a trailing space
        (" a b.py", False),  # a leading space
        ("a /b c.py", False),  # a part ending with a space
        ("a/ b.py", False),  # a part beginning with a space
        ("./    notes.md", False),  # Codex code review round 2, finding 4
        ("a b" + chr(0x2003) + "c.py", False),  # another Unicode space
    ],
)
def test_rule_b_a_quoted_path_holds_only_plain_spaces_and_no_part_begins_or_ends_with_one(path, named):
    line = f'READ "{path}"'
    assert is_directive_line(line) is named
    if named:
        assert parse_agent_plan(line + LF).read_paths == (path,)


def test_rule_a_a_cr_split_edit_is_accepted_as_on_main():
    """Codex code review round 2, finding 1: the exact parse finds this EDIT's OLD block after a bare CR."""
    reply = (
        "EDIT guide.md"
        + chr(13)
        + "<<<<<<< OLD"
        + LF
        + "WRITE the summary here"
        + LF
        + "======= NEW"
        + LF
        + "new text"
        + LF
        + ">>>>>>> END"
        + LF
    )
    assert isinstance(parse_planning_turn(reply).directives.write, AgentEditDirective)


def test_a_tab_separated_operand_gets_no_quote_advice():
    """Codex code review round 2, finding 5: quoting cannot name a tab, so the notice would mislead."""
    with pytest.raises(PlanningTurnParseError) as caught:
        parse_planning_turn("OUTLINE a" + chr(9) + "b.py" + LF, index_tools=True)
    assert caught.value.code != "PLAN_PATH_UNQUOTED"


@pytest.mark.parametrize(
    ("quoted", "bare"),
    [
        ("Team Docs//index.md", "a//b.py"),  # an empty part (Codex verification check, item 3)
        ("Team Docs/", "a/"),  # a trailing separator
        ("/Team Docs/a.md", "/a.md"),  # a root: the path rule refuses both
        ("Team Docs/../a.md", "a/../b.md"),
    ],
)
def test_rule_b_the_quoted_form_is_stricter_than_the_bare_one_only_about_whitespace(quoted, bare):
    def outcome(path: str) -> object:
        try:
            return ("read", parse_agent_plan(f"READ {path}" + LF).read_paths == (path.strip('"'),))
        except AgentDirectiveParseError as exc:
            return (type(exc).__name__, str(exc))

    assert outcome(f'"{quoted}"') == outcome(bare)
    if outcome(bare)[0] == "read":
        assert parse_agent_plan("WRITE g.md" + LF + "body" + LF + f'READ "{quoted}"' + LF).read_paths == (quoted,)
