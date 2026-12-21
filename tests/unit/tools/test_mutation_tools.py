import hashlib
import os
import sys

import pytest

from optimus.agent.tools import AgentToolbox
from optimus.guardrails.pre_tool import PreToolGuard, PreToolResult, PreToolVerdict
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.mutation import MutationForbidden
from optimus.runtime.state import AgentState, RuntimeContext
from optimus.tools import mutation_tools
from optimus.tools.mutation_tools import (
    ABSENT,
    WriteFailed,
    WriteSourceChanged,
    in_state,
    shadow_apply,
    shell_exec,
    write_file,
    write_file_keeping_line_endings,
)


class ProbeRunner:
    """Test double for shell_exec runner; records whether execution reached I/O."""

    def __init__(self) -> None:
        self.called = False

    def __call__(self, command: list[str]) -> object:
        self.called = True
        return {"returncode": 0, "command": command}


class ProbeApplier:
    """Test double for shadow_apply applier; records whether patch apply was attempted."""

    def __init__(self) -> None:
        self.called = False

    def __call__(self, patch_text: str) -> object:
        self.called = True
        return {"applied": True, "patch_text": patch_text}


def plan_context() -> RuntimeContext:
    return RuntimeContext(execution_mode=ExecutionMode.PLAN, state=AgentState.CHAT_ONLY)


def approved_agent_context() -> RuntimeContext:
    return RuntimeContext(
        execution_mode=ExecutionMode.AGENT,
        state=AgentState.EXECUTING,
        approval_granted=True,
        user_approval_id="approval-123",
    )


def test_write_file_checks_guard_before_writing(tmp_path):
    target = tmp_path / "blocked.txt"

    with pytest.raises(MutationForbidden):
        write_file(target, "blocked", context=plan_context())

    assert not target.exists()


def test_shell_exec_checks_guard_before_runner_call():
    runner = ProbeRunner()

    with pytest.raises(MutationForbidden):
        shell_exec(["pytest", "-q"], context=plan_context(), runner=runner)

    assert runner.called is False


def test_shadow_apply_checks_guard_before_applier_call():
    applier = ProbeApplier()

    with pytest.raises(MutationForbidden):
        shadow_apply("diff --git a/x b/x", context=plan_context(), applier=applier)

    assert applier.called is False


def test_write_file_allowed_after_agent_approval(tmp_path):
    target = tmp_path / "allowed.txt"
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=("gateway.optimus.ai",))

    write_file(target, "allowed", context=approved_agent_context(), guard=guard)

    assert target.read_text(encoding="utf-8") == "allowed"


def test_shell_exec_allowed_after_agent_approval():
    runner = ProbeRunner()

    result = shell_exec(["pytest", "-q"], context=approved_agent_context(), runner=runner)

    assert runner.called is True
    assert result == {"returncode": 0, "command": ["pytest", "-q"]}


class DenyGuard:
    def __init__(self) -> None:
        self.requests = []

    def check(self, request):
        self.requests.append(request)
        return PreToolResult(PreToolVerdict.BLOCK, "test.block", "blocked by test guard")


def test_shell_exec_checks_pre_tool_guard_before_runner_call():
    runner = ProbeRunner()
    guard = DenyGuard()

    with pytest.raises(MutationForbidden, match="blocked by test guard"):
        shell_exec(["pytest", "-q"], context=approved_agent_context(), runner=runner, guard=guard)

    assert runner.called is False
    assert guard.requests[-1].command == ("pytest", "-q")


def test_write_file_checks_pre_tool_guard_before_write(tmp_path):
    guard = DenyGuard()
    target = tmp_path / "blocked.txt"

    with pytest.raises(MutationForbidden, match="blocked by test guard"):
        write_file(target, "blocked", context=approved_agent_context(), guard=guard)

    assert not target.exists()
    assert guard.requests[-1].target_path == str(target)


def test_shadow_apply_allowed_after_agent_approval(tmp_path):
    applier = ProbeApplier()
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=("gateway.optimus.ai",))

    result = shadow_apply(
        "diff --git a/x b/x",
        context=approved_agent_context(),
        applier=applier,
        guard=guard,
    )

    assert applier.called is True
    assert result == {"applied": True, "patch_text": "diff --git a/x b/x"}


def test_shadow_apply_checks_pre_tool_guard_before_applier_call():
    applier = ProbeApplier()
    guard = DenyGuard()

    with pytest.raises(MutationForbidden, match="blocked by test guard"):
        shadow_apply("diff --git a/x b/x", context=approved_agent_context(), applier=applier, guard=guard)

    assert applier.called is False
    assert guard.requests[-1].action == "shadow_apply"


def test_write_file_never_creates_a_file_in_the_reserved_runtime_tree(tmp_path):
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=())
    target = tmp_path / ".optimus" / "plan12-stage-c" / "forged.jsonl"
    target.parent.mkdir(parents=True)  # so only the guard, never a missing directory, can stop the write

    with pytest.raises(MutationForbidden):
        write_file(target, "{}", context=approved_agent_context(), guard=guard)

    assert not target.exists()
    assert guard.audit_events()[-1].verdict == "BLOCK"


# --- #258: a WRITE goes only over the state that was approved --------------------------------------------------------------


def _agent_write(root, path, body, expected_state):
    guard = PreToolGuard.for_workspace(workspace_root=root, allowed_network_hosts=())
    write_file_keeping_line_endings(
        root / path, body, context=approved_agent_context(), guard=guard, workspace_root=root, expected_state=expected_state
    )


def test_a_file_is_replaced_only_while_it_has_the_approved_digest(tmp_path):
    (tmp_path / "a.txt").write_bytes(b"one\r\ntwo\r\n")
    digest = hashlib.sha256(b"one\r\ntwo\r\n").hexdigest()

    _agent_write(tmp_path, "a.txt", "new\n", digest)

    assert (tmp_path / "a.txt").read_bytes() == b"new\r\n"  # its line endings are still kept
    with pytest.raises(WriteSourceChanged):
        _agent_write(tmp_path, "a.txt", "again\n", digest)
    assert (tmp_path / "a.txt").read_bytes() == b"new\r\n"


def test_a_path_approved_as_new_is_created_with_its_folders_but_never_over_a_file(tmp_path):
    _agent_write(tmp_path, "d/e/a.txt", "new\n", ABSENT)
    assert (tmp_path / "d" / "e" / "a.txt").read_bytes() == b"new\n"
    with pytest.raises(WriteSourceChanged):
        _agent_write(tmp_path, "d/e/a.txt", "again\n", ABSENT)
    assert (tmp_path / "d" / "e" / "a.txt").read_bytes() == b"new\n"


def test_a_mismatch_creates_no_folder(tmp_path):
    with pytest.raises(WriteSourceChanged):
        _agent_write(tmp_path, "gone/a.txt", "x\n", "0" * 64)  # approved over a file that is no longer there
    assert not (tmp_path / "gone").exists()


PUBLISH_NEW = "rename" if sys.platform == "win32" else "link"  # how a path approved as absent is published (#258)


def test_a_file_that_arrives_after_the_last_check_is_not_replaced(tmp_path, monkeypatch):
    publish = getattr(os, PUBLISH_NEW)

    def arrives_first(source, target):
        open(target, "wb").write(b"theirs\n")
        publish(source, target)

    monkeypatch.setattr(mutation_tools.os, PUBLISH_NEW, arrives_first)
    with pytest.raises(WriteFailed) as failed:
        _agent_write(tmp_path, "a.txt", "mine\n", ABSENT)
    assert failed.value.no_effect and [p.name for p in tmp_path.iterdir()] == ["a.txt"]
    assert (tmp_path / "a.txt").read_bytes() == b"theirs\n"


def test_a_folder_is_not_an_absent_path(tmp_path):
    assert not in_state(tmp_path, ABSENT) and in_state(tmp_path / "none", ABSENT) and not in_state(tmp_path / "none", "0" * 64)


def test_folders_kept_around_a_file_that_arrived_are_an_effect(tmp_path, monkeypatch):
    """Fable code review m3: the write made d/e, a file arrived in it before the replace, so d/e stays and the write is not no-effect."""
    publish = mutation_tools._publish  # noqa: SLF001

    def arrives(target, *args, **kwargs):
        target.write_bytes(b"theirs\n")
        publish(target, *args, **kwargs)

    monkeypatch.setattr(mutation_tools, "_publish", arrives)
    with pytest.raises(WriteSourceChanged) as changed:
        _agent_write(tmp_path, "d/e/a.txt", "mine\n", ABSENT)
    assert changed.value.no_effect is False and (tmp_path / "d" / "e" / "a.txt").read_bytes() == b"theirs\n"
    with pytest.raises(WriteSourceChanged) as unchanged:
        _agent_write(tmp_path, "d/e/a.txt", "mine\n", "0" * 64)  # nothing made: no effect
    assert unchanged.value.no_effect is True


def test_an_approved_absence_is_published_without_replacing_a_file_that_arrived(tmp_path, monkeypatch):
    """Codex Task 6 review 3: the POSIX branch links, which fails if anything is at the target by then."""
    monkeypatch.setattr(mutation_tools.sys, "platform", "linux")
    staging, target = tmp_path / "s", tmp_path / "t"
    staging.write_bytes(b"mine")
    target.write_bytes(b"theirs")
    with pytest.raises(FileExistsError):
        mutation_tools._swap_in(staging, target, existed=False, create_only=True)  # noqa: SLF001
    assert target.read_bytes() == b"theirs" and staging.read_bytes() == b"mine"
    target.unlink()
    mutation_tools._swap_in(staging, target, existed=False, create_only=True)  # noqa: SLF001
    assert target.read_bytes() == b"mine" and not staging.exists()


def test_create_only_never_replaces_whatever_is_there(tmp_path):
    """Codex Task 6 review 3: whatever an earlier look saw, an approved absence is never published over a file."""
    target = tmp_path / "t"
    target.write_bytes(b"theirs")
    with pytest.raises(mutation_tools.WriteFailed) as failed:
        mutation_tools._publish(target, target, b"mine", create_only=True)  # noqa: SLF001
    assert failed.value.no_effect and target.read_bytes() == b"theirs" and [p.name for p in tmp_path.iterdir()] == ["t"]


def test_the_bytes_checked_are_the_bytes_converted(tmp_path, monkeypatch):
    """Codex Task 6 review 5: a file that reads differently once is refused, never converted from that other read."""
    (tmp_path / "a.txt").write_bytes(b"x\r\n")
    real, first = mutation_tools._regular_bytes, iter([b"x\n"])  # noqa: SLF001
    monkeypatch.setattr(mutation_tools, "_regular_bytes", lambda path: next(first, None) or real(path))
    with pytest.raises(WriteSourceChanged):
        _agent_write(tmp_path, "a.txt", "y\n", hashlib.sha256(b"x\r\n").hexdigest())
    assert (tmp_path / "a.txt").read_bytes() == b"x\r\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX")
def test_a_fifo_at_the_target_is_refused_without_waiting(tmp_path):
    """Codex Task 6 review 5: the state check opens without waiting and reads only a regular file."""
    os.mkfifo(tmp_path / "a.txt")
    with pytest.raises(mutation_tools.WriteFailed):
        _agent_write(tmp_path, "a.txt", "y\n", "0" * 64)


def test_a_link_that_appeared_at_a_new_path_is_never_followed(tmp_path):
    """Codex Task 6 review 4: a dangling link at a path approved as absent is refused, and its target is not created."""
    try:
        (tmp_path / "a.py").symlink_to(tmp_path / "b.py")
    except OSError:
        pytest.skip("this account cannot make symlinks")
    toolbox = AgentToolbox.for_workspace(workspace_root=tmp_path, context=approved_agent_context(), run_id="run-1")
    with pytest.raises(WriteSourceChanged):
        toolbox.write_file(tmp_path / "a.py", "x = 1\n", requested="a.py", expected_state=ABSENT)
    assert not (tmp_path / "b.py").exists()


def test_a_new_file_needs_the_path_the_plan_named_to_be_absent_too(tmp_path):
    """Codex Task 6 review 4, without a link: the named path is something, so the resolved path being free is not enough."""
    (tmp_path / "named").write_bytes(b"")
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=())
    with pytest.raises(WriteSourceChanged):
        write_file_keeping_line_endings(
            tmp_path / "b.py",
            "x\n",
            context=approved_agent_context(),
            guard=guard,
            workspace_root=tmp_path,
            expected_state=ABSENT,
            named=tmp_path / "named",
        )
    assert not (tmp_path / "b.py").exists()


def test_whatever_arrives_at_a_path_approved_as_absent_is_refused_unopened(tmp_path, monkeypatch):
    """Codex Task 6 review 2, major 2: a large or unreadable arrival is never read; it is refused as something being there."""
    (tmp_path / "a.txt").write_bytes(b"x" * 64)
    monkeypatch.setattr(mutation_tools, "_regular_bytes", lambda path: pytest.fail("an arrival was opened"))
    with pytest.raises(WriteSourceChanged):
        _agent_write(tmp_path, "a.txt", "mine\n", ABSENT)
    assert (tmp_path / "a.txt").read_bytes() == b"x" * 64


def test_a_file_larger_than_any_prompt_is_never_the_file_shown_whole(tmp_path, monkeypatch):
    """Codex Task 6 review 2, major 2: the snapshot is bounded, and a file past the bound is not in the approved state."""
    data = b"0123456789"
    (tmp_path / "a.txt").write_bytes(data)
    monkeypatch.setattr(mutation_tools, "_SNAPSHOT_MAX_BYTES", 4)
    assert not in_state(tmp_path / "a.txt", hashlib.sha256(data).hexdigest())
    with pytest.raises(WriteSourceChanged):
        _agent_write(tmp_path, "a.txt", "y\n", hashlib.sha256(data).hexdigest())
    assert (tmp_path / "a.txt").read_bytes() == data


def test_a_link_reported_as_failed_that_was_made_is_a_published_file(tmp_path, monkeypatch):
    """Codex Task 6 review 2, major 3: a lost reply can report an error for a link that exists; the write then counts as done."""
    monkeypatch.setattr(mutation_tools.sys, "platform", "linux")
    link = os.link

    def made_then_failed(source, target):
        link(source, target)
        raise OSError(5, "lost reply")

    monkeypatch.setattr(mutation_tools.os, "link", made_then_failed)
    staging, target = tmp_path / "s", tmp_path / "t"
    staging.write_bytes(b"mine")
    mutation_tools._swap_in(staging, target, existed=False, create_only=True)  # noqa: SLF001
    assert target.read_bytes() == b"mine" and not staging.exists()
