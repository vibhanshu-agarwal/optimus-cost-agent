from __future__ import annotations

import errno
import os
import re
import stat
import subprocess
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any

from optimus.agent.directives import IndexToolRequest, validate_mcp_name, windows_path_shape
from optimus.agent.models import AgentMcpToolOutput, AgentToolCall
from optimus.guardrails.file_policy import DEFAULT_MAX_INDEX_FILE_BYTES, FilePolicy, FilePurpose, describe
from optimus.guardrails.native_recipe import Invocation, Recipe, parse_recipe
from optimus.guardrails.permissions import ToolSurface
from optimus.guardrails.pre_tool import PreToolGuard, PreToolRequest, PreToolVerdict
from optimus.guardrails.runtime_tree import resolve_target
from optimus.runtime.modes import GenerationScope
from optimus.runtime.mutation import MutationForbidden, MutationKind, assert_mutation_allowed
from optimus.runtime.process_tree import CommandStopped
from optimus.runtime.state import RuntimeContext
from optimus.tools.mutation_tools import (
    DEFAULT_TEST_DEADLINE_SECONDS,
    WRITE_FOLDER_POLICY_REFUSAL,
    WriteDestinationChanged,
    WriteSourceChanged,
    assert_write_destination,
    permitted_missing_write_folders,
    shell_exec,
)
from optimus.tools.mutation_tools import write_file as exact_write_file
from optimus.tools.mutation_tools import write_file_keeping_line_endings as guarded_write_file  # #410: a WRITE

if TYPE_CHECKING:
    from optimus.context.dependency_native import NativeChecks


FILE_SEARCH_MAX_BYTES = DEFAULT_MAX_INDEX_FILE_BYTES
_FILE_SEARCH_MAX_MATCHING_LINES = 10
_FILE_SEARCH_LINE_END = re.compile(rb"\r\n|[\r\n]")


def format_test_command(command: tuple[str, ...]) -> str:
    """Show spaces within TEST arguments and retain quoting present in legacy token text."""
    shown: list[str] = []
    for argument in command:
        already_quoted = argument.startswith(("'", '"')) and argument.endswith(argument[:1])
        shown.append(f'"{argument}"' if " " in argument and not already_quoted else argument)
    return " ".join(shown)


class GuardDenied(PermissionError):
    """The guard or the mutation gate refused a file read or write before any effect (#589). Its text is the guard's fixed
    reason; a write keeps the MutationForbidden as its cause."""


class AgentToolbox:
    def __init__(
        self,
        *,
        workspace_root: Path,
        context: RuntimeContext,
        run_id: str,
        session_id: str | None,
        guard: PreToolGuard,
        shell_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        client_mcp_service: Any | None = None,
        mcp_permission_broker: Any | None = None,
        native_checks: NativeChecks | None = None,
    ) -> None:
        self._workspace_root = workspace_root.resolve()
        self._context = context
        self._run_id = run_id
        self._session_id = session_id
        self._guard = guard
        self._shell_runner = shell_runner
        self._client_mcp_service = client_mcp_service
        self._mcp_permission_broker = mcp_permission_broker
        self._native_checks = native_checks

    @classmethod
    def for_workspace(
        cls,
        *,
        workspace_root: str | Path,
        context: RuntimeContext,
        run_id: str,
        session_id: str | None = None,
        guard: PreToolGuard | None = None,
        shell_runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
        client_mcp_service: Any | None = None,
        mcp_permission_broker: Any | None = None,
        native_checks: NativeChecks | None = None,
    ) -> "AgentToolbox":
        root = Path(workspace_root).resolve()
        return cls(
            workspace_root=root,
            context=context,
            run_id=run_id,
            session_id=session_id,
            guard=guard or PreToolGuard.for_workspace(workspace_root=root, allowed_network_hosts=()),
            shell_runner=shell_runner,
            client_mcp_service=client_mcp_service,
            mcp_permission_broker=mcp_permission_broker,
            native_checks=native_checks,
        )

    def read_file(
        self, path: str | Path, *, requested: str | None = None, newline: str | None = None, expected_destination: Path | None = None
    ) -> tuple[str, AgentToolCall]:
        """Read one file after the guard allows it. ``requested`` is the model's workspace-relative path as given, so the
        guard judges it beside the resolved target; an unresolvable target is denied through the guard, never read.
        ``newline=""`` returns the text with its line endings untranslated (an EDIT's base, #407)."""
        resolved = resolve_target(Path(path))
        result = self._guard.check(
            PreToolRequest(
                run_id=self._run_id,
                session_id=self._session_id,
                execution_mode=self._context.execution_mode,
                tool_surface=ToolSurface.FILE_READ,
                action="read_file",
                target_path=str(path if resolved is None else resolved),
                generation_scope=GenerationScope.INLINE_SNIPPET,
                approval_granted=self._context.approval_granted,
                approver=self._context.user_approval_id,
                requested_relative_path=requested,
                target_unresolved=resolved is None,
            )
        )
        if result.verdict is not PreToolVerdict.ALLOW or resolved is None:
            raise GuardDenied(result.reason)
        target = resolved
        assert_write_destination(Path(path), target, expected_destination)
        # A file can become a FIFO after the runner's path check. Open without waiting and inspect
        # the opened object, rather than trusting a separate stat of the path.
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "the target is not a regular file")
            with os.fdopen(fd, "r", encoding="utf-8", newline=newline, closefd=False) as handle:
                text = handle.read()
        finally:
            os.close(fd)
        return text, AgentToolCall(
            tool_name="file_reader",
            summary=f"read {target.relative_to(self._workspace_root).as_posix()}",
            authorization_outcome=result.verdict.value,
        )

    def search_file(self, path: str, literal: str, *, max_range_bytes: int) -> tuple[str, AgentToolCall, str]:
        """Find literal text in one admitted file. Return positions only, so a guarded READ must supply raw lines."""
        requested = self._workspace_root / path
        resolved = resolve_target(requested)
        verdict = self._guard.check(
            PreToolRequest(
                run_id=self._run_id,
                session_id=self._session_id,
                execution_mode=self._context.execution_mode,
                tool_surface=ToolSurface.FILE_READ,
                action="search_file",
                target_path=str(requested if resolved is None else resolved),
                generation_scope=GenerationScope.INLINE_SNIPPET,
                requested_relative_path=path,
                target_unresolved=resolved is None,
            )
        )
        if not verdict.allowed or resolved is None:
            outcome = "BLOCK" if verdict.allowed else verdict.verdict.value
            call = AgentToolCall(tool_name="search_file", summary="file search refused by the guard", authorization_outcome=outcome)
            return "File search refused by the read guard.", call, verdict.reason

        decision, data = FilePolicy(self._workspace_root).read(
            path, purpose=FilePurpose.AUTOMATIC, max_bytes=FILE_SEARCH_MAX_BYTES, expected_target=resolved
        )
        if data is None:
            reason = (
                f"larger than the {FILE_SEARCH_MAX_BYTES}-byte search limit"
                if decision.reason == "excluded.too_large"
                else describe(decision.reason)
            )
            call = AgentToolCall(tool_name="search_file", summary=f"file search unavailable: {reason}", authorization_outcome="BLOCK")
            return f"File search unavailable: {reason}.", call, decision.reason

        ranges, truncated = _matching_file_lines(data, literal.encode("utf-8"))
        summary = f"{len(ranges)} matching line(s)" if ranges else "no matching lines"
        coverage = "More matching lines were omitted by the result limit." if truncated else "The admitted file was searched in full."
        shown_path = f'"{path}"' if " " in path else path
        readable_ranges = [f"bytes={start}:{end}" for start, end in ranges if end - start <= max_range_bytes]
        result_lines = [f"Searched {shown_path}: {summary}. {coverage}", *readable_ranges]
        too_long = len(ranges) - len(readable_ranges)
        if too_long:
            result_lines.append(f"{too_long} matching line(s) exceed the guarded READ evidence budget. Their ranges were omitted.")
        result = "\n".join(result_lines)
        call = AgentToolCall(tool_name="search_file", summary=summary, authorization_outcome=verdict.verdict.value)
        return result, call, verdict.reason

    @staticmethod
    def index_tool_name(request: IndexToolRequest) -> str:
        return f"index_{request.tool.lower()}"

    def index_tool(self, request: IndexToolRequest, tools: Any) -> tuple[str, AgentToolCall, str]:
        """One read-only index tool after the guard allows it, under the same FILE_READ surface as any read. A tool that names a path
        is judged on that path; one that does not is judged on the workspace, and the file policy still decides each file it reads."""
        names_path = request.tool in {"OUTLINE", "LIST"}
        # The file policy reads a backslash as a separator on every platform, so the guard must judge the same path.
        named = request.argument.replace("\\", "/")
        # #590: the plan path rule, before any lookup; a root in either separator style (//./NUL).
        if names_path and (named.startswith("/") or windows_path_shape(request.argument)):
            raise PermissionError("the path is not a plain workspace-relative path")
        target = self._workspace_root / named if names_path else self._workspace_root
        resolved = resolve_target(target)
        result = self._guard.check(
            PreToolRequest(
                run_id=self._run_id,
                session_id=self._session_id,
                execution_mode=self._context.execution_mode,
                tool_surface=ToolSurface.FILE_READ,
                action=self.index_tool_name(request),
                target_path=str(target if resolved is None else resolved),
                generation_scope=GenerationScope.INLINE_SNIPPET,
                approval_granted=self._context.approval_granted,
                approver=self._context.user_approval_id,
                requested_relative_path=named if names_path and named != "." else None,
                target_unresolved=resolved is None,
            )
        )
        if result.verdict is not PreToolVerdict.ALLOW or resolved is None:
            raise PermissionError(result.reason)
        started = time.monotonic()
        text = tools.run(request.tool, request.argument)
        milliseconds = round((time.monotonic() - started) * 1000)
        return (
            text,
            AgentToolCall(
                tool_name=self.index_tool_name(request),
                summary=f"{request.tool} {request.argument[:80]}: {text.count(chr(10)) + 1} lines in {milliseconds} ms",
                authorization_outcome=result.verdict.value,
            ),
            result.reason,
        )

    def planned_write_target(self, requested: str, *, may_create_folders: bool) -> tuple[Path | None, str]:
        """The admitted resolved target, or a fixed refusal reason, without granting approval or opening the file."""
        path = self._workspace_root / requested
        resolved = resolve_target(path)
        result = self._guard.check(
            PreToolRequest(
                run_id=self._run_id,
                session_id=self._session_id,
                execution_mode=self._context.execution_mode,
                tool_surface=ToolSurface.FILE_WRITE,
                action="write_file",
                target_path=str(path if resolved is None else resolved),
                generation_scope=GenerationScope.FILE_MUTATION,
                requested_relative_path=requested,
                target_unresolved=resolved is None,
            )
        )
        if result.verdict is PreToolVerdict.BLOCK:
            return None, result.reason
        if resolved is None:
            return None, "an unresolvable write target is denied"
        if not resolved.is_relative_to(self._workspace_root):
            return None, "the write target is outside the workspace"
        if may_create_folders and permitted_missing_write_folders(resolved.parent, self._workspace_root) is None:
            return None, WRITE_FOLDER_POLICY_REFUSAL
        return resolved, ""

    def write_file(
        self,
        path: str | Path,
        content: str,
        *,
        requested: str | None = None,
        newline: str | None = None,
        expected_sha256: str | None = None,
        expected_state: str | None,  # required, so no WRITE path forgets it (#258); an EDIT passes None
        expected_destination: Path | None = None,
    ) -> AgentToolCall:
        """Write one file after the guard allows it, judging ``requested`` beside the resolved target (Plan 12.2 W).

        A WRITE body (no ``expected_sha256``) takes the file's line endings, final newline and BOM (#410), and only over the
        approved ``expected_state`` (#258). An EDIT's
        computed content is written exactly, with ``newline`` and ``expected_sha256`` passed through (#407)."""
        if expected_sha256 is None and expected_state is None:
            raise ValueError("a WRITE needs its approved state (#258)")
        resolved = resolve_target(Path(path))
        destination = path if resolved is None else resolved
        try:
            if expected_sha256 is None:
                guarded_write_file(
                    destination,
                    content,
                    context=self._context,
                    guard=self._guard,
                    requested_relative_path=requested,
                    target_unresolved=resolved is None,
                    workspace_root=self._workspace_root,  # #689: a WRITE may need new folders; an EDIT's file exists
                    expected_state=expected_state,
                    named=Path(path),  # a link that appeared at a path approved as absent is never followed (#258)
                    expected_destination=expected_destination,
                )
            else:
                exact_write_file(
                    destination,
                    content,
                    context=self._context,
                    guard=self._guard,
                    requested_relative_path=requested,
                    target_unresolved=resolved is None,
                    newline=newline,
                    expected_sha256=expected_sha256,
                    expected_destination=expected_destination,
                    named=Path(path),
                )
        except WriteSourceChanged, WriteDestinationChanged:
            raise
        except MutationForbidden as exc:
            raise GuardDenied(str(exc)) from exc
        target = resolved if resolved is not None else Path(path)
        relative = target.relative_to(self._workspace_root).as_posix()
        return AgentToolCall(tool_name="write_file", summary=f"wrote {relative}", authorization_outcome="ALLOW", written_path=relative)

    def run_tests(
        self, command: tuple[str, ...], *, deadline: float | None = None, cancelled: Callable[[], bool] | None = None
    ) -> AgentToolCall:
        recipe = parse_recipe(command)
        if recipe is not None:
            return self._run_recipe(recipe, deadline=deadline, cancelled=cancelled)
        result = shell_exec(
            command,
            context=self._context,
            runner=self._shell_runner,
            guard=self._guard,
            deadline=deadline,
            cancelled=cancelled,
        )
        command_text = format_test_command(command)
        return AgentToolCall(
            tool_name="test_runner",
            summary=f"ran {command_text} exit={result.returncode}",
            authorization_outcome="ALLOW",
            exit_code=result.returncode,
        )

    def _run_recipe(self, recipe: Recipe, *, deadline: float | None, cancelled: Callable[[], bool] | None) -> AgentToolCall:
        """A native dependency check (Plan 12.18). Its call has its own name and no exit code: it is no test, so it earns no outcome."""
        assert_mutation_allowed(self._context, MutationKind.SHELL_EXEC)
        if self._native_checks is None:
            raise CommandStopped("not_started", "native checks are not available in this session")
        until = time.monotonic() + DEFAULT_TEST_DEADLINE_SECONDS if deadline is None else deadline
        stop = cancelled or (lambda: False)

        def execute(invocation: Invocation, env: Mapping[str, str], output: IO[bytes]) -> subprocess.CompletedProcess[str]:
            return shell_exec(
                invocation.argv,
                context=self._context,
                guard=self._guard,
                deadline=until,
                cancelled=stop,
                cwd=invocation.cwd,
                env=env,
                recipe=invocation,
                output=output,
            )

        result = self._native_checks.run(recipe, execute, deadline=until, cancelled=stop)
        named = replace(recipe, binding=None).command
        return AgentToolCall(
            tool_name="native_recipe", summary=f"ran {format_test_command(named)}: {result.text}", authorization_outcome="ALLOW"
        )

    def mcp_list_tools(self, server: str) -> tuple[AgentMcpToolOutput, AgentToolCall]:
        try:
            safe_server = validate_mcp_name(server, label="server")
        except ValueError:
            return self._unavailable_mcp(
                server=server,
                tool_name="mcp_list_tools",
                audit_name="mcp_list_tools",
                summary="unsafe MCP server name",
                outcome="BLOCK",
            )
        service = self._client_mcp_service
        if service is None:
            return self._unavailable_mcp(
                server=safe_server,
                tool_name="mcp_list_tools",
                audit_name="mcp_list_tools",
                summary="client MCP service unavailable",
                outcome="BLOCK",
            )
        return service.list_tools(safe_server)

    def mcp_call(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, Any] | Any,
    ) -> tuple[AgentMcpToolOutput, AgentToolCall]:
        try:
            safe_server = validate_mcp_name(server, label="server")
            safe_tool = validate_mcp_name(tool, label="tool")
        except ValueError:
            return self._unavailable_mcp(
                server=server,
                tool_name=tool,
                audit_name="mcp_call",
                summary="unsafe MCP server or tool name",
                outcome="BLOCK",
            )
        if not isinstance(arguments, Mapping) or isinstance(arguments, (str, bytes)):
            return self._unavailable_mcp(
                server=safe_server,
                tool_name=safe_tool,
                audit_name="mcp_call",
                summary="MCP arguments must be a JSON object",
                outcome="BLOCK",
            )
        args = dict(arguments)
        service = self._client_mcp_service
        if service is None:
            return self._unavailable_mcp(
                server=safe_server,
                tool_name=safe_tool,
                audit_name="mcp_call",
                summary="client MCP service unavailable",
                outcome="BLOCK",
            )

        one_call_approval: str | None = None
        requires_write = getattr(service, "requires_write_approval", None)
        if callable(requires_write) and requires_write(safe_server, safe_tool):
            broker = self._mcp_permission_broker
            if broker is None:
                return self._unavailable_mcp(
                    server=safe_server,
                    tool_name=safe_tool,
                    audit_name="mcp_call",
                    summary="write-classified MCP call requires permission broker",
                    outcome="HOLD",
                )
            request = PreToolRequest(
                run_id=self._run_id,
                session_id=self._session_id,
                execution_mode=self._context.execution_mode,
                tool_surface=ToolSurface.MCP,
                action=f"{safe_server}.{safe_tool}",
                generation_scope=GenerationScope.INLINE_SNIPPET,
                approval_granted=False,
                mcp_authority="client_session",
                mcp_server_id=safe_server,
                mcp_tool_name=safe_tool,
                mcp_arguments=args,
            )
            approval = broker.request_write(request)
            if approval is None:
                return self._unavailable_mcp(
                    server=safe_server,
                    tool_name=safe_tool,
                    audit_name="mcp_call",
                    summary="write approval denied or timed out",
                    outcome="HOLD",
                )
            one_call_approval = approval.token

        return service.call_tool(
            safe_server,
            safe_tool,
            args,
            one_call_approval=one_call_approval,
        )

    @staticmethod
    def _unavailable_mcp(
        *,
        server: str,
        tool_name: str,
        audit_name: str,
        summary: str,
        outcome: str,
    ) -> tuple[AgentMcpToolOutput, AgentToolCall]:
        return (
            AgentMcpToolOutput(
                server_name=server,
                tool_name=tool_name,
                text="unavailable:rejected",
            ),
            AgentToolCall(
                tool_name=audit_name,
                summary=summary,
                authorization_outcome=outcome,
            ),
        )


def _matching_file_lines(data: bytes, literal: bytes) -> tuple[list[tuple[int, int]], bool]:
    ranges: list[tuple[int, int]] = []
    end = 0
    while (offset := data.find(literal, end)) >= 0:
        if len(ranges) == _FILE_SEARCH_MAX_MATCHING_LINES:
            return ranges, True
        start = 1 + max(data.rfind(b"\r", end, offset), data.rfind(b"\n", end, offset), end - 1)
        terminator = _FILE_SEARCH_LINE_END.search(data, offset + len(literal))
        end = terminator.end() if terminator is not None else len(data)
        ranges.append((start, end))
    return ranges, False
