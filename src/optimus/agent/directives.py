from __future__ import annotations

import hashlib
import json
import ntpath
import re
import shlex
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path, PureWindowsPath
from typing import Literal

from optimus.guardrails.native_recipe import KEYWORD as RECIPE_KEYWORD
from optimus.guardrails.native_recipe import Recipe, parse_recipe
from optimus.mcp.client_config import MCP_NAME_RE

# #410 R1: directive syntax, EDIT's included, is separated by spaces and tabs only.
# #711: a path that holds a space is written in double quotes. No escape is needed: the path rule refuses a quote in every
# part. The quoted form must hold a space, so READ "a.py" stays main's path error.
# Rule B: the only whitespace a quoted path may hold is the plain space U+0020, and no path part begins or ends with one.
# Any other quoted text (a no-break space, a tab, a part with a leading or trailing space) is no directive, as on main, so
# such names stay unnameable, a tool that strips a path cannot read another one, and a shown path keeps its spelling.
# Group 1 is a quoted path, group 2 a bare one; main's grammar (`_MAIN_GRAMMAR`) has the same groups, the quoted never set.
# A part may be empty (a//b), as in a bare path: the quoted form is stricter than the bare one only about whitespace.
_QUOTED_PART = r'[^"\s/\\]+(?: +[^"\s/\\]+)*'
QUOTED_PATH = rf'"(?=[^"]* )((?:{_QUOTED_PART})?(?:[/\\](?:{_QUOTED_PART})?)*)"'
_QUOTED_PATH_PATTERN = re.compile(QUOTED_PATH)
_NO_QUOTED_PATH = r"(?!)()"


def _path_patterns(quoted: str, write_base: str) -> tuple[re.Pattern[str], ...]:
    return (
        re.compile(rf"^READ[ \t]+(?:{quoted}|(\S+))[ \t]*$"),
        re.compile(rf"^WRITE[ \t]+(?:{quoted}|(\S+))[ \t]*$"),
        re.compile(rf"^WRITE[ \t]+(?:{quoted}|(\S+)){write_base}[ \t]*$"),
        re.compile(rf"^EDIT[ \t]+(?:{quoted}|(\S+))(?:[ \t]+base_sha256=(\S*))?[ \t]*$"),
    )


@dataclass(frozen=True)
class _Grammar:
    read: re.Pattern[str]
    write: re.Pattern[str]  # as a model writes it: this ends a WRITE body, so a bound header inside one stays content
    write_header: re.Pattern[str]  # also with the base the harness binds (#258)
    edit: re.Pattern[str]


_GRAMMAR = _Grammar(*_path_patterns(QUOTED_PATH, r"(?:[ \t]+base_sha256=(\S*))?"))
# #711: a plan stored before quoted paths, and before a WRITE could carry a base (#258; its group is never set)
_MAIN_GRAMMAR = _Grammar(*_path_patterns(_NO_QUOTED_PATH, r"((?!))?"))
READ_DIRECTIVE, WRITE_DIRECTIVE, _EDIT_DIRECTIVE = _GRAMMAR.read, _GRAMMAR.write, _GRAMMAR.edit
_EDIT_PREFIX = re.compile(r"^EDIT(?:[ \t]|$)")
# #711: a line whose bare operand runs on past a plain space (quoting can name it; a tab it cannot). Only picks a notice.
_UNQUOTED_SPACED_PATH = re.compile(r'^(READ|WRITE|EDIT|OUTLINE|LIST)[ \t]+[^"\s]\S* +\S')


def directive_path(match: re.Match[str]) -> str:
    """The path a READ, WRITE or EDIT match names: the quoted one, else the bare one (#711)."""
    return match.group(1) if match.group(1) is not None else match.group(2)


def unquoted_spaced_path_keyword(line: str) -> str | None:
    """#711: the keyword (READ, WRITE, EDIT, OUTLINE or LIST) of a line that would name a path with a space without quotes;
    such a line is no directive and no index tool line."""
    normalized = _normalize_directive_line(line)
    match = _UNQUOTED_SPACED_PATH.match(normalized)
    patterns = (READ_DIRECTIVE, _GRAMMAR.write_header, _EDIT_DIRECTIVE, _INDEX_TOOL_LINE)  # a bound header has its own notice (#258)
    if match is None or any(pattern.match(normalized) for pattern in patterns):
        return None
    return match.group(1)


def names_a_base(plan_text: str) -> bool:
    """#258: whether a top-level WRITE or EDIT line of the reply carries ``base_sha256=``, which only the harness writes. Like
    the keyword check below it only picks the notice for a reply that failed to parse."""
    for line in plan_lines(_unwrap_markdown_code_fence(plan_text)):
        normalized = _normalize_directive_line(line)
        match = _GRAMMAR.write_header.match(normalized) or _EDIT_DIRECTIVE.match(normalized)
        if match is not None and match.group(3) is not None:
            return True
    return False


def unquoted_spaced_path_keywords(plan_text: str) -> frozenset[str]:
    """#711: the keywords of the reply's unquoted spaced-path lines, by the final-plan parser's own line split and fence. It
    knows no WRITE body or EDIT block: a caller asks it only of a reply with none (Rule A) or of one that failed to parse."""
    lines = plan_lines(_unwrap_markdown_code_fence(plan_text))
    return frozenset(keyword for line in lines if (keyword := unquoted_spaced_path_keyword(line)) is not None)


_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_CR_LF = re.compile(r"\r\n|\n|\r")
_CR_LF_LINE = re.compile(r"[^\r\n]*(?:\r\n|\n|\r)|[^\r\n]+\Z")
# Reserved whole lines that delimit EDIT blocks (#407). A bare "=======" would collide with RST headings.
EDIT_OLD_MARKER = "<<<<<<< OLD"
EDIT_NEW_MARKER = "======= NEW"
EDIT_END_MARKER = ">>>>>>> END"
_EDIT_MARKERS = frozenset({EDIT_OLD_MARKER, EDIT_NEW_MARKER, EDIT_END_MARKER})
TEST_DIRECTIVE = re.compile(r"^TEST[ \t]+(.+)$")
_MCP_LIST_DIRECTIVE = re.compile(r"^MCP_LIST[ \t]+(\S+)[ \t]*$")
_MCP_CALL_DIRECTIVE = re.compile(r"^MCP_CALL[ \t]+(\S+)[ \t]+(\S+)[ \t]+(\{.*\})[ \t]*$")
_INDEX_TOOL_LINE = re.compile(
    rf"^(?:(SEARCH)[ \t]+(\S.*?)|(OUTLINE|SYMBOLS|LIST)[ \t]+(\S+)|(OUTLINE|LIST)[ \t]+{QUOTED_PATH}"  # #711
    r"|(DEPS):[ \t]+(\S.*?))[ \t]*$"  # Plan 12.17 Task 4: a read-only dependency operation, in the same four-line batch
)
MAX_DEPS_LINE_BYTES = 512
MAX_INDEX_TOOL_LINES = 4
_SHELL_METACHARACTERS = re.compile(r"[;|&`$<>]|&&|\|\||\$\(")
_ABSOLUTE_PATH = re.compile(r"^[A-Za-z]:[\\/]|^/")


class AgentDirectiveParseError(ValueError):
    pass


class AgentDirectivePathError(AgentDirectiveParseError):
    """#583: the path rule refused a plan path, so the planner can name that cause in its fixed notice."""


@dataclass(frozen=True)
class AgentWriteDirective:
    path: str
    content: str
    # Bound by the harness before approval, never by the model (#258): the sha256 of the file replaced, or ``absent``.
    base_sha256: str | None = None


@dataclass(frozen=True)
class AgentEditBlock:
    """Whole lines, without terminators: OLD must match the file exactly once; NEW replaces it (#407)."""

    old_lines: tuple[str, ...]
    new_lines: tuple[str, ...]


@dataclass(frozen=True)
class AgentEditDirective:
    path: str
    blocks: tuple[AgentEditBlock, ...]
    # Bound by the harness before approval, never by the model: the sha256 of the evidence the model saw.
    base_sha256: str | None = None


# How a caller treats a WRITE's or EDIT's base: a model's plan must not carry one, a stored (approved) EDIT must. A stored WRITE
# without one still parses, as an older record's does; the runner refuses to apply it (#258).
EditBase = Literal["forbidden", "required", "any"]


@dataclass(frozen=True)
class AgentPlanDirectives:
    read_paths: tuple[str, ...]
    # The plan's one mutation directive: a whole-file WRITE or an EDIT of an existing file.
    write: AgentWriteDirective | AgentEditDirective | None
    tests: tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class AgentMcpListDirective:
    server: str


@dataclass(frozen=True)
class AgentMcpCallDirective:
    server: str
    tool: str
    arguments: dict[str, object]


@dataclass(frozen=True)
class IndexToolRequest:
    """One read-only index tool request (Plan 12.10): SEARCH, OUTLINE, SYMBOLS or LIST."""

    tool: str
    argument: str


def parse_index_tool_reply(text: str) -> tuple[IndexToolRequest, ...] | None:
    """The requests when a whole reply is nothing but tool lines; otherwise None, because a line inside prose or a plan is not a request.
    Raises AgentDirectivePathError when such a reply holds an argument the path rule refuses (#583)."""
    # #583 (Codex review): a line holding a content separator is not blank, so it makes the reply prose rather
    # than being dropped while the rest of the batch runs.
    lines = [directive_text(item) for item in plan_lines(_unwrap_markdown_code_fence(text)) if plan_line_text(item)]
    if not lines or len(lines) > MAX_INDEX_TOOL_LINES:
        return None
    requests: list[IndexToolRequest] = []
    for line in lines:
        match = _INDEX_TOOL_LINE.match(line)
        if match is None:
            return None
        if match.group(7) and len(line.encode("utf-8")) > MAX_DEPS_LINE_BYTES:
            return None  # an over-long dependency line is not a request
        requests.append(
            IndexToolRequest(
                match.group(1) or match.group(3) or match.group(5) or match.group(7),
                match.group(2) or match.group(4) or match.group(6) or match.group(8),
            )
        )
    # #583: the argument reaches the tool card, the call summary and the model's next request, so the path rule
    # applies to it, raised only once the whole reply is tool lines.
    if any(unsafe_path_text(request.argument) for request in requests):
        raise AgentDirectivePathError("unsafe index tool argument")
    return tuple(requests)


def parse_canonical_json_object(text: str) -> dict[str, object]:
    """Parse a JSON object that must already be in canonical dump form."""
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgentDirectiveParseError("MCP_CALL arguments must be valid JSON") from exc
    if not isinstance(value, dict):
        raise AgentDirectiveParseError("MCP_CALL arguments must be a JSON object")
    canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
    if canonical != text:
        raise AgentDirectiveParseError("MCP_CALL arguments must be canonical JSON")
    return value


def validate_mcp_name(name: str, *, label: str) -> str:
    if MCP_NAME_RE.fullmatch(name) is None:
        raise AgentDirectiveParseError(f"unsafe MCP {label} name")
    return name


def parse_mcp_list_line(line: str) -> AgentMcpListDirective | None:
    match = _MCP_LIST_DIRECTIVE.match(_normalize_directive_line(line))
    if match is None:
        return None
    return AgentMcpListDirective(server=validate_mcp_name(match.group(1), label="server"))


def parse_mcp_call_line(line: str) -> AgentMcpCallDirective | None:
    match = _MCP_CALL_DIRECTIVE.match(_normalize_directive_line(line))
    if match is None:
        return None
    server = validate_mcp_name(match.group(1), label="server")
    tool = validate_mcp_name(match.group(2), label="tool")
    arguments = parse_canonical_json_object(match.group(3))
    return AgentMcpCallDirective(server=server, tool=tool, arguments=arguments)


def parse_agent_plan(plan_text: str, *, edit_base: EditBase = "any", quoted_paths: bool = True) -> AgentPlanDirectives:
    """
    Parses a plan text containing agent directives and translates it into structured
    data. The plan text may contain directives to read files, write content to a specific
    path, edit an existing file, or perform tests with given commands. This function
    validates and organizes the parsed data for further processing.

    :param plan_text: The raw input plan text that contains agent directives.
    :type plan_text: str
    :param edit_base: Whether an EDIT may (``"any"``), must not (``"forbidden"``, a model's
        plan) or must (``"required"``, a stored plan) carry its bound ``base_sha256``.
    :param quoted_paths: ``False`` reads the plan with main's grammar before #711, for a plan stored before it.
    :return: An instance of AgentPlanDirectives containing parsed read paths, the one
        mutation directive, and test commands.
    :rtype: AgentPlanDirectives
    :raises AgentDirectiveParseError: If the input contains invalid or improperly
        formatted directives, such as more than one WRITE or EDIT directive, a malformed
        EDIT block, or a lack of any valid directives.
    """
    # EDIT lines are exact: only CR, LF and CRLF end them (#407). So the exact split decides first. Every other plan
    # takes #410's R1 split: LF and CRLF lines that keep their terminators, so a WRITE body keeps its bytes. An EDIT
    # that exists only under that split is not one.
    grammar = _GRAMMAR if quoted_paths else _MAIN_GRAMMAR
    exact_error: AgentDirectiveParseError | None = None
    try:
        exact = _parse_plan_lines(
            split_cr_lf(_unwrap_markdown_code_fence(plan_text, exact=True)), edit_base=edit_base, keepends=False, grammar=grammar
        )
    except AgentDirectiveParseError as exc:
        exact, exact_error = None, exc
    if exact is not None and isinstance(exact.write, AgentEditDirective):
        return exact
    plan = _parse_plan_lines(plan_lines(_unwrap_markdown_code_fence(plan_text)), edit_base=edit_base, keepends=True, grammar=grammar)
    if isinstance(plan.write, AgentEditDirective) or _invents_an_edit(plan_text, grammar):
        raise exact_error or AgentDirectiveParseError("malformed EDIT directive")
    return plan


def _invents_an_edit(plan_text: str, grammar: _Grammar) -> bool:
    """#407: an EDIT header that only `str.splitlines()` sees (it also breaks on U+2028, VT, FF and others), outside
    a WRITE body, makes the plan an error rather than one read some other way, whether or not that EDIT would parse
    or validate (Codex rounds 53-54). WRITE bodies stay opaque, as in the parser: a body ends at the next directive
    line, and an EDIT line is not one."""
    lines = _unwrap_markdown_code_fence(plan_text).splitlines()
    index = 0
    while index < len(lines):
        line = _normalize_directive_line(lines[index])
        if grammar.write_header.match(line) is not None:
            index += 1
            while index < len(lines) and not _is_directive_line(lines[index], grammar):
                index += 1
            continue
        if _EDIT_PREFIX.match(line) is not None:
            return True
        index += 1
    return False


def _parse_plan_lines(lines: list[str], *, edit_base: EditBase, keepends: bool, grammar: _Grammar) -> AgentPlanDirectives:
    """`keepends`: the lines carry their own terminators (#410's R1 split), otherwise they are #407's exact EDIT
    lines without them."""
    read_paths: list[str] = []
    tests: list[tuple[str, ...]] = []
    write: AgentWriteDirective | AgentEditDirective | None = None
    index = 0

    while index < len(lines):
        line = _normalize_directive_line(lines[index])
        if _MCP_LIST_DIRECTIVE.match(line) is not None or _MCP_CALL_DIRECTIVE.match(line) is not None:
            raise AgentDirectiveParseError("MCP directives are not valid in a final mutation plan")
        if lines[index].strip() in _EDIT_MARKERS:
            raise AgentDirectiveParseError("EDIT block marker outside an EDIT directive")

        read_match = grammar.read.match(line)
        if read_match is not None:
            path = directive_path(read_match)
            _validate_relative_path(path)
            read_paths.append(path)
            index += 1
            continue

        write_match = grammar.write_header.match(line)
        if write_match is not None:
            if isinstance(write, AgentWriteDirective):
                raise AgentDirectiveParseError("multiple WRITE directives are not supported")
            if write is not None:
                raise AgentDirectiveParseError(_ONE_MUTATION)
            path, base = directive_path(write_match), write_match.group(3)
            _validate_relative_path(path)
            _validate_base(base, "WRITE", edit_base=edit_base, absent=True)
            index += 1
            content_lines = []
            while index < len(lines) and not _is_directive_line(lines[index], grammar):
                content_lines.append(lines[index])
                index += 1
            if not keepends:  # an exact EDIT parse: a WRITE here is never returned (the plan is re-parsed)
                write = AgentWriteDirective(path=path, content="\n".join(content_lines), base_sha256=base)
                continue
            if index < len(lines) and content_lines and content_lines[-1] in ("\n", "\r\n"):
                content_lines.pop()  # #410 R2: one empty line before the next directive separates it from the body
            write = AgentWriteDirective(path=path, content="".join(content_lines), base_sha256=base)
            continue

        if _EDIT_PREFIX.match(line) is not None:
            if write is not None:
                raise AgentDirectiveParseError(_ONE_MUTATION)
            write, index = _parse_edit(lines, index, edit_base=edit_base, grammar=grammar)
            continue

        test_match = TEST_DIRECTIVE.match(line)
        if test_match is not None:
            command = _parse_recipe_command(test_match.group(1), edit_base=edit_base) or _parse_test_command(
                test_match.group(1), quoted_paths=grammar is _GRAMMAR
            )
            tests.append(command)
            index += 1
            continue

        index += 1

    if not read_paths and write is None and not tests:
        raise AgentDirectiveParseError("no valid agent directives")

    return AgentPlanDirectives(
        read_paths=tuple(read_paths),
        write=write,
        tests=tuple(tests),
    )


_ONE_MUTATION = "a plan may hold at most one WRITE or EDIT directive"


def bind_edit_base(plan_text: str, *, base_sha256: str) -> str:
    """Return the model's plan with its EDIT header bound to ``base_sha256``; every other byte is kept (#407)."""
    if _SHA256_HEX.match(base_sha256) is None:
        raise AgentDirectiveParseError("malformed EDIT base_sha256")
    edit = parse_agent_plan(plan_text, edit_base="forbidden").write
    if not isinstance(edit, AgentEditDirective):
        raise AgentDirectiveParseError("no EDIT directive to bind")
    lines = _CR_LF_LINE.findall(plan_text)
    for index, line in enumerate(lines):
        body = line.rstrip("\r\n")
        match = _EDIT_DIRECTIVE.match(_normalize_directive_line(body))
        if match is not None and directive_path(match) == edit.path:
            lines[index] = f"{body.rstrip()} base_sha256={base_sha256}{line[len(body) :]}"
            break
    bound = "".join(lines)
    # The first matching line is the header; the re-parse proves it and that nothing else moved.
    if parse_agent_plan(bound, edit_base="required").write != replace(edit, base_sha256=base_sha256):
        raise AgentDirectiveParseError("EDIT header could not be bound")
    return bound


def bind_write_base(plan_text: str, *, base: str) -> str:
    """Return the model's plan with its WRITE header bound to ``base``, a sha256 or ``absent``; every other byte is kept (#258)."""
    plan = parse_agent_plan(plan_text, edit_base="forbidden")
    if not isinstance(plan.write, AgentWriteDirective):
        raise AgentDirectiveParseError("no WRITE directive to bind")
    lines = plan_lines(plan_text)
    for index, line in enumerate(lines):
        if _GRAMMAR.write.match(_normalize_directive_line(line)) is not None:
            body = line.rstrip(" \t\r\n")
            lines[index] = f"{body} base_sha256={base}{line[len(body) :]}"
            break
    bound = "".join(lines)
    # The first matching line is the header; the re-parse proves it and that nothing else moved.
    if parse_agent_plan(bound, edit_base="any") != replace(plan, write=replace(plan.write, base_sha256=base)):
        raise AgentDirectiveParseError("WRITE header could not be bound")
    return bound


NATIVE_FACTS_PREFIX = "Native check: "


def bind_recipes(plan_text: str, bind: Callable[[Recipe], tuple[str, str]]) -> str:
    """Return the model's plan with each `TEST recipe` line bound (Plan 12.18) and the host's facts on a line right after it, where no
    directive reads them; every other byte is kept. `bind` gives a recipe's binding and facts."""
    plan = parse_agent_plan(plan_text)
    lines = plan_lines(plan_text)
    if any(plan_line_text(line).startswith(NATIVE_FACTS_PREFIX.strip()) for line in lines):
        raise AgentDirectiveParseError("a plan may not write the host's native check facts itself")
    recipes = [recipe for command in plan.tests if (recipe := parse_recipe(command)) is not None]
    bound_tests: list[tuple[str, ...]] = []
    inside_edit = False
    for index, line in enumerate(lines):
        text = directive_text(line)
        if text in (EDIT_OLD_MARKER, EDIT_END_MARKER):
            inside_edit = text == EDIT_OLD_MARKER
        match = None if inside_edit else TEST_DIRECTIVE.match(_normalize_directive_line(line))
        if match is None or match.group(1).split()[0] != RECIPE_KEYWORD or len(bound_tests) == len(recipes):
            continue
        binding, facts = bind(recipes[len(bound_tests)])
        bound_tests.append(replace(recipes[len(bound_tests)], binding=binding).command)
        body = line.rstrip(" \t\r\n")
        ending = "\r\n" if line.endswith("\r\n") else "\n"
        lines[index] = f"{body} binding={binding}{ending}{NATIVE_FACTS_PREFIX}{facts}{line[len(body) :]}"
    bound = "".join(lines)
    left = iter(bound_tests)
    expected = replace(plan, tests=tuple(next(left, ()) if parse_recipe(command) is not None else command for command in plan.tests))
    if parse_agent_plan(bound) != expected:  # proves that only the recipes' lines changed
        raise AgentDirectiveParseError("a TEST recipe could not be bound")
    return bound


def _validate_base(base: str | None, keyword: str, *, edit_base: EditBase, absent: bool = False) -> None:
    if base is not None and _SHA256_HEX.match(base) is None and not (absent and base == "absent"):
        raise AgentDirectiveParseError(f"malformed {keyword} base_sha256")
    if base is not None and edit_base == "forbidden":
        raise AgentDirectiveParseError(f"a model's {keyword} must not carry base_sha256")


def _parse_edit(lines: list[str], index: int, *, edit_base: EditBase, grammar: _Grammar) -> tuple[AgentEditDirective, int]:
    match = grammar.edit.match(_normalize_directive_line(lines[index]))
    if match is None:
        raise AgentDirectiveParseError("malformed EDIT directive")
    path, base = directive_path(match), match.group(3)
    _validate_relative_path(path)
    _validate_base(base, "EDIT", edit_base=edit_base)
    if base is None and edit_base == "required":
        raise AgentDirectiveParseError("a stored EDIT must carry base_sha256")
    index += 1
    blocks: list[AgentEditBlock] = []
    while True:
        while index < len(lines) and not lines[index].strip():
            index += 1
        if index >= len(lines) or lines[index].strip() != EDIT_OLD_MARKER:
            break
        old_lines, index = _edit_block_lines(lines, index + 1, until=EDIT_NEW_MARKER)
        if not old_lines:
            raise AgentDirectiveParseError("an EDIT block's OLD must not be empty")
        new_lines, index = _edit_block_lines(lines, index + 1, until=EDIT_END_MARKER)
        blocks.append(AgentEditBlock(old_lines=old_lines, new_lines=new_lines))
        index += 1
    if not blocks:
        raise AgentDirectiveParseError("EDIT requires at least one OLD/NEW block")
    return AgentEditDirective(path=path, blocks=tuple(blocks), base_sha256=base), index


def _edit_block_lines(lines: list[str], index: int, *, until: str) -> tuple[tuple[str, ...], int]:
    body: list[str] = []
    while index < len(lines):
        marker = lines[index].strip()
        if marker == until:
            return tuple(body), index
        if marker in _EDIT_MARKERS:
            raise AgentDirectiveParseError("EDIT block markers are out of order")
        body.append(lines[index])
        index += 1
    raise AgentDirectiveParseError("unterminated EDIT block")


def is_directive_line(line: str) -> bool:
    """Where a WRITE body ends: at the next line that is a whole READ, WRITE, TEST, MCP_LIST or MCP_CALL directive.
    The planning turn uses this same rule (#575)."""
    return _is_directive_line(line, _GRAMMAR)


def _is_directive_line(line: str, grammar: _Grammar) -> bool:
    normalized = _normalize_directive_line(line)
    return (
        grammar.read.match(normalized) is not None
        or grammar.write.match(normalized) is not None
        or TEST_DIRECTIVE.match(normalized) is not None
        or _MCP_LIST_DIRECTIVE.match(normalized) is not None
        or _MCP_CALL_DIRECTIVE.match(normalized) is not None
    )


BULLET_PREFIXES = ("- ", "* ", "+ ")  # list markers a directive line may sit behind; planning_loop imports this
_DIRECTIVE_BLANKS = " \t"  # #410 R1: the only padding stripped around directive syntax
# #410 R1: what `splitlines()` treats as a line break but a plan treats as content. A line holding one is never
# directive syntax, wherever it sits; a CR is content unless it begins a CRLF terminator.
_CONTENT_SEPARATORS = frozenset("\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029")
_REPLY_PADDING = re.compile(r"\A(?:[ \t]|\r?\n)+|(?:[ \t]|\r?\n)+\Z")


def plan_lines(text: str) -> list[str]:
    """#410 R1: lines end at LF only and keep their terminator (a CR before it makes CRLF); every other separator
    that `splitlines()` knows is content, so a WRITE body keeps its bytes. Every plan-line recognizer uses this."""
    *lines, tail = text.split("\n")
    return [line + "\n" for line in lines] + ([tail] if tail else [])


def plan_line_text(line: str) -> str:
    """A plan line without its own LF or CRLF terminator, and without spaces or tabs around it."""
    text = line[:-2] if line.endswith("\r\n") else line.removesuffix("\n")
    return text.strip(_DIRECTIVE_BLANKS)


def directive_text(line: str) -> str:
    """The text directive syntax is matched against: empty, so never a directive, when it holds a content separator."""
    text = plan_line_text(line)
    return "" if _CONTENT_SEPARATORS.intersection(text) else text


def strip_plan_text(text: str) -> str:
    """A reply without leading or trailing spaces, tabs and LF/CRLF breaks; a content separator there survives."""
    return _REPLY_PADDING.sub("", text)


def split_cr_lf(text: str) -> list[str]:
    """``str.splitlines()`` without its extra boundaries: only CRLF, LF and CR end a line (#407's EDIT lines)."""
    lines = _CR_LF.split(text)
    if lines[-1] == "":
        lines.pop()
    return lines


def split_cr_lf_keepends(text: str) -> list[str]:
    """#407's EDIT lines (CRLF, LF or CR ends one), each with its own terminator."""
    return _CR_LF_LINE.findall(text)


def outside_edit_blocks(text: str) -> list[str]:
    """The lines outside EDIT blocks: OLD/NEW bodies are opaque content, never directives (#407). Blocks end
    at CR/LF lines, as the plan parser's do; the text outside them takes #410's R1 split (LF and CRLF lines that
    keep their terminators), like the final-plan parser's."""
    outside: list[str] = []
    pending = ""
    inside = False
    for line in split_cr_lf_keepends(text):
        marker = line.strip()
        if inside:
            inside = marker != EDIT_END_MARKER
        elif marker == EDIT_OLD_MARKER:
            outside += plan_lines(pending)
            pending, inside = "", True
        else:
            pending += line
    return outside + plan_lines(pending)


def _unwrap_markdown_code_fence(plan_text: str, *, exact: bool = False) -> str:
    """The fenced plan's inner text. `exact` uses #407's EDIT split (CRLF, LF and CR; the inner lines rejoined with
    LF); otherwise #410's R1 split, whose lines keep their own terminators."""
    stripped = plan_text.strip() if exact else strip_plan_text(plan_text)
    if not stripped.startswith("```"):
        return plan_text
    lines = split_cr_lf(stripped) if exact else plan_lines(stripped)
    if len(lines) < 2:
        return plan_text
    closing_index = len(lines) - 1
    while closing_index > 0 and not (lines[closing_index].strip() if exact else plan_line_text(lines[closing_index])).startswith("```"):
        closing_index -= 1
    if closing_index == 0:
        return plan_text
    return "\n".join(lines[1:closing_index]) if exact else "".join(lines[1:closing_index])


def _normalize_directive_line(line: str) -> str:
    normalized = directive_text(line)
    while True:
        for prefix in BULLET_PREFIXES:
            if normalized.startswith(prefix):
                normalized = normalized[len(prefix) :].lstrip(_DIRECTIVE_BLANKS)
                break
        else:
            return normalized


MAX_PATH_CHARS = 4096  # #583: a safety bound, in code points, on a model-authored path; not a filesystem limit
# #583: control, format (bidi overrides and isolates among them), surrogate, unassigned, private use, separator.
_UNSAFE_PATH_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Cn", "Co", "Zl", "Zp"})
# #583: ZWNJ and ZWJ are allowed: Persian, Indic scripts and emoji need them, and they neither reorder nor drive a terminal.
_ALLOWED_FORMAT_CHARACTERS = frozenset({"\N{ZERO WIDTH NON-JOINER}", "\N{ZERO WIDTH JOINER}"})
# #583: fillers that render blank, which no category catches (Hangul fillers, the blank Braille pattern).
_BLANK_FILLERS = frozenset(chr(code) for code in (0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800))


def unsafe_path_text(path_text: str) -> bool:
    """#583: a model's path that could reorder or hide text, or drive a terminal, where a person or the model reads it."""
    return len(path_text) > MAX_PATH_CHARS or any(
        c in _BLANK_FILLERS or (unicodedata.category(c) in _UNSAFE_PATH_CATEGORIES and c not in _ALLOWED_FORMAT_CHARACTERS)
        for c in path_text
    )


def windows_path_shape(path_text: str) -> bool:
    """#590: a colon (drive letter, alternate data stream), a leading backslash (drive root), or a part Windows reserves:
    a device name (NUL, aux.txt), a trailing dot or space (a second name for the same file), or one of ``*?"<>|``.
    Applied on every host, so a plan means the same file everywhere. Not for TEST tokens (pytest node ids hold ::)."""
    return ":" in path_text or path_text.startswith(chr(0x5C)) or ntpath.isreserved(path_text)


def _validate_relative_path(path_text: str) -> None:
    if not path_text or unsafe_path_text(path_text) or windows_path_shape(path_text):
        raise AgentDirectivePathError("no valid agent directives")
    path = Path(path_text)
    if path.is_absolute() or ".." in path.parts:
        raise AgentDirectivePathError("no valid agent directives")
    if _ABSOLUTE_PATH.match(path_text):
        raise AgentDirectivePathError("no valid agent directives")


# #590: the pytest options whose value is one path, and the short flags that take no value. Any other option's value
# is not judged here: it may be text that holds a colon or a wildcard (-p no:cacheprovider, --ignore-glob=*_slow.py).
_PYTEST_PATH_OPTIONS = frozenset({"-c", "--rootdir", "--confcutdir", "--basetemp", "--junitxml", "--junit-xml", "--debug"})
_PYTEST_BARE_FLAGS = re.compile(r"-[qvxsl]+")
_PYTEST_GROUPED_CONFIG = re.compile(r"-[qvxsl]+c")  # -qc NUL


def _parse_recipe_command(command_text: str, *, edit_base: EditBase) -> tuple[str, ...] | None:
    """`TEST recipe ...` (Plan 12.18), or None for any other TEST. Its binding is the harness's to write, as a WRITE's base is."""
    tokens = tuple(command_text.split())
    if tokens[0] != RECIPE_KEYWORD:
        return None
    recipe = parse_recipe(tokens)
    if recipe is None:
        raise AgentDirectiveParseError("unsafe TEST directive")
    if recipe.binding is not None and edit_base == "forbidden":
        raise AgentDirectiveParseError("a model's TEST recipe must not carry a binding")
    return recipe.command


def _parse_test_command(command_text: str, *, quoted_paths: bool) -> tuple[str, ...]:
    if _SHELL_METACHARACTERS.search(command_text):
        raise AgentDirectiveParseError(f"unsafe TEST directive: {command_text}")
    try:
        tokens = tuple(shlex.split(command_text, posix=False))
    except ValueError as exc:
        raise AgentDirectiveParseError(f"unsafe TEST directive: {command_text}") from exc
    if not tokens or tokens[0] != "pytest":
        raise AgentDirectiveParseError(f"unsafe TEST directive: {command_text}")
    operands_only = False  # after a bare --, pytest reads every token as a file argument
    command = [tokens[0]]
    end = command_text.index(tokens[0]) + len(tokens[0])
    for previous, token in zip(tokens, tokens[1:], strict=False):
        start = command_text.index(token, end)
        end = start + len(token)
        path_option_value = not operands_only and (previous in _PYTEST_PATH_OPTIONS or _PYTEST_GROUPED_CONFIG.fullmatch(previous))
        file_argument = operands_only or not previous.startswith("-") or "=" in previous or _PYTEST_BARE_FLAGS.fullmatch(previous)
        if quoted_paths and token.startswith('"') and (path_option_value or file_argument):
            value = token[1:-1]
            path = value if path_option_value else value.split("::", 1)[0]
            if _QUOTED_PATH_PATTERN.fullmatch(f'"{path}"'):
                # Non-POSIX shlex can end a quoted token without a separator. Require one for the new syntax.
                if (
                    command_text[start - 1] not in " \t\r\n"
                    or (end < len(command_text) and command_text[end] not in " \t\r\n")
                    or (not operands_only and value.startswith("-"))
                    or ".." in PureWindowsPath(path).parts
                ):
                    raise AgentDirectiveParseError("unsafe TEST directive")
                token = value
        command.append(token)
        if _SHELL_METACHARACTERS.search(token):
            raise AgentDirectiveParseError(f"unsafe TEST directive: {command_text}")
        if ".." in Path(token).parts or _ABSOLUTE_PATH.match(token):
            raise AgentDirectiveParseError(f"unsafe TEST directive: {command_text}")
        # #583: fixed text. No joiner exemption here: the shell guard refuses every format character.
        if unsafe_path_text(token) or any(c != " " and unicodedata.category(c) in ("Cf", "Zs") for c in token):
            raise AgentDirectiveParseError("unsafe TEST directive")
        # #590: a file argument (the part before a node id's ::) and the value of a path option follow the plan path
        # rule. @file is refused: pytest would read arguments from it that this loop never sees.
        # shortcut: the value of an option outside the two sets above, or glued to a short option (-cNUL), is not
        # judged; a person approves every TEST command. Upgrade if TEST ever runs unapproved.
        if token == "--" and not operands_only:
            operands_only = True
            continue
        if operands_only or not token.startswith("-"):
            if path_option_value:
                shaped = windows_path_shape(token)
            elif file_argument:
                shaped = windows_path_shape(token.split("::", 1)[0])
            else:
                shaped = False  # the value of an option this rule does not know
        else:
            option, _, value = token.partition("=")
            shaped = option in _PYTEST_PATH_OPTIONS and windows_path_shape(value)
        if token.startswith("@") or shaped:
            raise AgentDirectiveParseError("unsafe TEST directive")
    return tuple(command)


def approved_tests(plan_text: str | None, approved_hash: str | None) -> tuple[tuple[str, ...], ...] | None:
    """Plan 12.16 outcome credit: the TESTs of the exact artifact the user approved, in plan order, or None: no approval, or bytes
    that are not the hashed artifact (a replaced plan never matches). Here, not in memory_learning, so the memory modules a lock
    or setup child imports never pull in the agent runner (and its keyring closure)."""
    if not plan_text or not approved_hash or hashlib.sha256(plan_text.encode("utf-8")).hexdigest() != approved_hash:
        return None
    try:
        return tuple(tuple(test) for test in parse_agent_plan(plan_text).tests)
    except AgentDirectiveParseError:
        return None
