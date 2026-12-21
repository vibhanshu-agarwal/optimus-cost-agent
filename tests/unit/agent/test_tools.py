import subprocess

import pytest

from optimus.agent.tools import AgentToolbox
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.state import AgentState, RuntimeContext


def approved_context() -> RuntimeContext:
    return RuntimeContext(
        execution_mode=ExecutionMode.AGENT,
        state=AgentState.EXECUTING,
        approval_granted=True,
        user_approval_id="approval-1",
    )


def test_toolbox_reads_workspace_file_and_records_tool_call(tmp_path):
    target = tmp_path / "src" / "example.py"
    target.parent.mkdir()
    target.write_text("def f():\n    return 1\n", encoding="utf-8")
    toolbox = AgentToolbox.for_workspace(workspace_root=tmp_path, context=approved_context(), run_id="run-1")

    text, call = toolbox.read_file(target)

    assert "return 1" in text
    assert call.tool_name == "file_reader"
    assert call.authorization_outcome == "ALLOW"


def test_toolbox_blocks_secret_file_write(tmp_path):
    toolbox = AgentToolbox.for_workspace(workspace_root=tmp_path, context=approved_context(), run_id="run-1")

    with pytest.raises(PermissionError, match="secret or credential path access is denied"):
        toolbox.write_file(tmp_path / ".env", "OPENAI_API_KEY=local", expected_state="absent")


def test_toolbox_runs_pytest_through_guard(tmp_path):
    calls = []
    toolbox = AgentToolbox.for_workspace(
        workspace_root=tmp_path,
        context=approved_context(),
        run_id="run-1",
        shell_runner=lambda command: calls.append(command) or subprocess.CompletedProcess(command, 0, "1 passed", ""),
    )

    call = toolbox.run_tests(("pytest", "tests/unit/agent", "-q"))

    assert calls == [["pytest", "tests/unit/agent", "-q"]]
    assert call.tool_name == "test_runner"
    assert call.authorization_outcome == "ALLOW"


@pytest.mark.parametrize("code", [0, 1, 2, 4, 5])
def test_a_test_run_carries_its_typed_exit_code_outside_every_serialized_form(tmp_path, code):
    """Plan 12.16: credit reads the exit as a value, never from the summary text, and the record shapes stay unchanged."""
    toolbox = AgentToolbox.for_workspace(
        workspace_root=tmp_path,
        context=approved_context(),
        run_id="run-1",
        shell_runner=lambda command: subprocess.CompletedProcess(command, code, "", ""),
    )

    call = toolbox.run_tests(("pytest", "tests/unit/agent", "-q"))

    assert call.exit_code == code
    assert "exit_code" not in call.model_dump() and "exit_code" not in call.model_dump_json()


def test_a_guarded_write_carries_its_relative_path_outside_every_serialized_form(tmp_path):
    """Plan 12.16 checked episodes take the written path from this typed fact, never from the card summary."""
    (tmp_path / "src").mkdir()
    toolbox = AgentToolbox.for_workspace(workspace_root=tmp_path, context=approved_context(), run_id="run-1")

    call = toolbox.write_file(tmp_path / "src" / "new.py", "x = 1\n", requested="src/new.py", expected_state="absent")

    assert call.written_path == "src/new.py" and (tmp_path / "src" / "new.py").read_text(encoding="utf-8") == "x = 1\n"
    assert "written_path" not in call.model_dump() and "written_path" not in call.model_dump_json()
    assert (
        toolbox.run_tests.__name__
        and AgentToolbox.for_workspace(
            workspace_root=tmp_path,
            context=approved_context(),
            run_id="run-1",
            shell_runner=lambda command: subprocess.CompletedProcess(command, 0, "", ""),
        )
        .run_tests(("pytest",))
        .written_path
        is None
    )


def test_toolbox_mcp_methods_exist_and_return_audit_only_tool_call(tmp_path):
    from optimus.agent.models import AgentMcpToolOutput

    class _Svc:
        def list_tools(self, server: str):
            return (
                AgentMcpToolOutput(server_name=server, tool_name="mcp_list_tools", text='{"tools":[]}'),
                __import__("optimus.agent.models", fromlist=["AgentToolCall"]).AgentToolCall(
                    tool_name="mcp_list_tools",
                    summary="listed 0 tools",
                    authorization_outcome="ALLOW",
                ),
            )

    toolbox = AgentToolbox.for_workspace(
        workspace_root=tmp_path,
        context=approved_context(),
        run_id="run-1",
        client_mcp_service=_Svc(),
    )
    out, call = toolbox.mcp_list_tools("tools")
    assert out.untrusted is True
    assert call.tool_name == "mcp_list_tools"
    assert set(call.model_dump()) <= {"tool_name", "summary", "cost_usd", "authorization_outcome", "status"}
