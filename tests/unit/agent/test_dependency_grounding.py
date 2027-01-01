"""Plan 12.18 Task 6 (#258): a WRITE over an existing file needs that file whole, at its current digest, in evidence the final
planning turn was sent; the approved digest, or absence, is what the write is checked against."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from optimus.acp import debug_trace
from optimus.agent.directives import AgentDirectiveParseError, bind_write_base, parse_agent_plan
from optimus.agent.models import AgentApproval, AgentRunRequest, AgentRunResult, AgentRunStatus
from optimus.agent.planning_loop import PlanningReadEvidence, whole_files
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.agent.tools import AgentToolbox
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.runtime.modes import ExecutionMode
from optimus.tools import mutation_tools
from tests.unit.agent.test_dependency_approval import _Planned
from tests.unit.context import test_memory_tools_and_turns as mt
from tests.unit.context.test_dependency_service import APP, World, dep, impact_world, jar, pom, workspace

NEW = "WRITE a.py\nVALUE = 2\n"
OLD = b"VALUE = 1\n"
WHOLE = f"OBSERVE: a\nREAD: a.py#bytes=0:{len(OLD)}\n"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _Replies:
    """One reply a model call; a callable runs first, so a file can change while the model is answering."""

    def __init__(self, *replies: str | tuple[Callable[[], Any], str]) -> None:
        self.replies = list(replies)
        self.inputs: list[str] = []

    def create_response(self, *, model: str, input_text: str, metadata: dict[str, Any] | None = None) -> GatewayResponse:
        del model, metadata
        self.inputs.append(input_text)
        reply = self.replies.pop(0)
        if isinstance(reply, tuple):
            reply[0]()
            reply = reply[1]
        name = f"gw-{len(self.inputs)}"
        usage = GatewayUsage(gateway_request_id=name, provider="glm", billing_units=1, cost_usd=Decimal("0.001"))
        return GatewayResponse(response_id=name, output_text=reply, gateway_usage=usage, raw={"id": name})


class _Run:
    def __init__(self, root: Path, *replies: Any, task: str = "Set VALUE in a.py", max_planning_turns: int = 3) -> None:
        self.root, self.task = root, task
        self.gateway = _Replies(*replies)
        self.store = InMemoryAgentStateStore()
        self.runner = AgentRunner(gateway_client=self.gateway, model="m", state_store=self.store)
        self.planned = self.runner.run(self._request(max_planning_turns=max_planning_turns))

    def _request(self, **extra: Any) -> AgentRunRequest:
        return AgentRunRequest(run_id="run-1", task=self.task, execution_mode=ExecutionMode.AGENT, workspace_root=self.root, **extra)

    def apply(self, *, destination_id: str | None = None) -> AgentRunResult:
        assert self.planned.status is AgentRunStatus.AWAITING_APPROVAL, self.planned.output_text
        approval = AgentApproval(approved=True, approval_id="a", plan_hash=self.planned.plan_hash, destination_id=destination_id)
        return self.runner.run(self._request(approval=approval))


def refused(result: AgentRunResult, code: str) -> bool:
    return (result.status, result.stop_reason) == (AgentRunStatus.FAILED, "EDIT_NOT_APPLICABLE") and code in result.output_text


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "a.py").write_bytes(OLD)
    return tmp_path


def test_a_file_shown_whole_on_the_only_turn_is_bound_to_its_digest_and_overwritten(root: Path) -> None:
    run = _Run(root, NEW)
    assert f"WRITE a.py base_sha256={sha(OLD)}\n" in run.planned.output_text
    assert run.planned.plan_hash == sha(run.planned.output_text.encode())  # what the person approves carries the base
    assert run.apply().status is AgentRunStatus.COMPLETED
    assert (root / "a.py").read_bytes() == b"VALUE = 2\n" and len(run.gateway.inputs) == 1


def test_a_guarded_read_on_the_turn_before_the_plan_is_evidence_too(root: Path) -> None:
    run = _Run(root, WHOLE, NEW)
    assert run.apply().status is AgentRunStatus.COMPLETED and (root / "a.py").read_bytes() == b"VALUE = 2\n"


@pytest.mark.parametrize(
    "replies",
    [
        pytest.param([f"OBSERVE: a\nREAD: a.py#bytes=0:{len(OLD) - 1}\n", NEW], id="all but the last byte"),
        pytest.param([f"OBSERVE: a\nREAD: a.py#bytes=1:{len(OLD)}\n", NEW], id="all but the first byte"),
        pytest.param(["OBSERVE: a\nREAD: a.py#bytes=0:4\nREAD: a.py#bytes=5:10\n", NEW], id="a byte left out between"),
        pytest.param([WHOLE, "OBSERVE: the file sets VALUE to 1\nREAD: b.py#bytes=0:2\n", NEW], id="read whole on an earlier turn"),
        pytest.param(["OBSERVE: a.py sets VALUE = 1\nREAD: b.py#bytes=0:2\n", NEW], id="shown whole on turn 1, planned on turn 2"),
    ],
)
def test_less_than_the_whole_file_on_the_final_turn_refuses_the_overwrite(root: Path, replies: list[str]) -> None:
    (root / "b.py").write_bytes(b"x\n")
    run = _Run(root, *replies, max_planning_turns=len(replies))
    assert refused(run.planned, "WRITE_SOURCE_UNSEEN") and "a.py" in run.planned.output_text
    assert run.store.latest_plan_for_run(run_id="run-1") is None and (root / "a.py").read_bytes() == OLD


@pytest.mark.parametrize("code", ["WRITE_SOURCE_UNSEEN", "EDIT_SOURCE_UNSEEN", "EDIT_SOURCE_CHANGED"])
def test_a_refused_mutation_is_corrected_before_approval(root: Path, code: str) -> None:
    target = root / "target.py"
    target.write_bytes(OLD)
    edit = "EDIT target.py\n<<<<<<< OLD\nVALUE = 1\n======= NEW\nVALUE = 2\n>>>>>>> END\n"
    read_target = "OBSERVE: read the target\nREAD: target.py#bytes=0:10\n"
    if code == "EDIT_SOURCE_CHANGED":
        source = b"VALUE = 9\n"
        replies = [read_target, (lambda: target.write_bytes(source), edit), read_target, edit.replace("VALUE = 1", "VALUE = 9")]
    else:
        source = OLD
        first = "WRITE target.py\nVALUE = 2\n" if code == "WRITE_SOURCE_UNSEEN" else edit
        # Only a.py is visible as current evidence on the turn that first proposes changing target.py.
        replies = [WHOLE, first, read_target, edit]

    run = _Run(root, *replies, task="Change target.py", max_planning_turns=len(replies))

    assert run.planned.status is AgentRunStatus.AWAITING_APPROVAL, run.planned.output_text
    assert len(run.gateway.inputs) == len(replies) and run.planned.total_cost_usd == Decimal("0.001") * len(replies)
    correction_turn = 3
    assert [turn for turn, prompt in enumerate(run.gateway.inputs, 1) if code in prompt] == [correction_turn]
    correction_prompt = run.gateway.inputs[correction_turn - 1]
    assert "target.py" in correction_prompt
    if code == "EDIT_SOURCE_CHANGED":
        assert "Previous evidence for this path is obsolete" in correction_prompt
    assert f"EDIT target.py base_sha256={sha(source)}" in run.planned.output_text
    assert run.planned.plan_hash == sha(run.planned.output_text.encode())
    assert target.read_bytes() == source and run.planned.mutation_count == 0
    assert run.apply().status is AgentRunStatus.COMPLETED
    assert target.read_bytes() == b"VALUE = 2\n" and len(run.gateway.inputs) == len(replies)


@pytest.mark.parametrize(
    ("limits", "stop"),
    [({"max_planning_turns": 1}, "EDIT_NOT_APPLICABLE"), ({"max_cost_usd": Decimal("0.001")}, "PLANNING_BUDGET_EXHAUSTED")],
)
def test_correction_never_sends_an_extra_gateway_request_at_a_planning_limit(root: Path, limits, stop: str) -> None:
    target = root / "target.py"
    source = OLD * 4_000
    target.write_bytes(source)
    gateway = _Replies("WRITE target.py\nVALUE = 2\n")
    store = InMemoryAgentStateStore()
    runner = AgentRunner(gateway_client=gateway, model="m", state_store=store)
    result = runner.run(
        AgentRunRequest(run_id="limit", task="Inspect a.py", execution_mode=ExecutionMode.AGENT, workspace_root=root, **limits)
    )

    assert result.stop_reason == stop
    assert len(gateway.inputs) == 1 and target.read_bytes() == source
    assert result.plan_hash is None and store.latest_plan_for_run(run_id="limit") is None


def test_the_last_turn_can_correct_a_write_with_an_edit_using_current_evidence(root: Path) -> None:
    partial = "OBSERVE: read the line to edit\nREAD: a.py#bytes=0:9\n"
    edit = "EDIT a.py\n<<<<<<< OLD\nVALUE = 1\n======= NEW\nVALUE = 2\n>>>>>>> END\n"

    run = _Run(root, partial, NEW, edit, max_planning_turns=3)

    assert run.planned.status is AgentRunStatus.AWAITING_APPROVAL, run.planned.output_text
    assert "WRITE_SOURCE_UNSEEN" in run.gateway.inputs[2]
    assert (root / "a.py").read_bytes() == OLD and len(run.gateway.inputs) == 3
    assert run.apply().status is AgentRunStatus.COMPLETED
    assert (root / "a.py").read_bytes() == b"VALUE = 2\n" and len(run.gateway.inputs) == 3


def test_a_halt_at_candidate_binding_prevents_a_correction(root: Path) -> None:
    target = root / "target.py"
    source = OLD * 4_000
    target.write_bytes(source)
    halted = False

    def halt() -> None:
        nonlocal halted
        halted = True

    gateway = _Replies((halt, "WRITE target.py\nVALUE = 2\n"))
    store = InMemoryAgentStateStore()
    runner = AgentRunner(gateway_client=gateway, model="m", state_store=store)
    request = AgentRunRequest(run_id="halt", task="Inspect a.py", execution_mode=ExecutionMode.AGENT, workspace_root=root)

    result = runner.run(request, halt_requested=lambda: halted)

    assert result.stop_reason == "PLANNING_HALTED"
    assert result.edit_failure_code is None and result.plan_hash is None
    assert len(gateway.inputs) == 1 and target.read_bytes() == source
    assert store.latest_plan_for_run(run_id="halt") is None


def test_a_second_binding_refusal_stops_without_another_correction(root: Path) -> None:
    target = root / "target.py"
    source = OLD * 4_000
    target.write_bytes(source)
    ungrounded = "WRITE target.py\nVALUE = 2\n"

    run = _Run(root, ungrounded, ungrounded, task="Inspect a.py")

    assert refused(run.planned, "WRITE_SOURCE_UNSEEN")
    assert len(run.gateway.inputs) == 2
    assert target.read_bytes() == source and run.store.latest_plan_for_run(run_id="run-1") is None


def test_ranges_that_cover_the_file_together_are_the_whole_file(root: Path) -> None:
    run = _Run(root, "OBSERVE: a\nREAD: a.py#bytes=4:10\nREAD: a.py#bytes=0:4\n", NEW)
    assert run.apply().status is AgentRunStatus.COMPLETED


def test_a_file_the_context_never_named_is_not_overwritten(root: Path) -> None:
    (root / "big.txt").write_bytes(b"x" * 40_000)  # too large to be shown whole beside the named file
    run = _Run(root, "WRITE big.txt\nshort\n", max_planning_turns=1)
    assert refused(run.planned, "WRITE_SOURCE_UNSEEN") and (root / "big.txt").stat().st_size == 40_000


def test_two_versions_of_a_file_never_make_one_whole_file() -> None:
    def part(start: int, end: int, digest: str, size: int | None = 10) -> PlanningReadEvidence:
        return PlanningReadEvidence(
            path="a.py", start_byte=start, end_byte=end, source_sha256=digest * 64, range_text="x" * (end - start), source_bytes=size,
            line_endings="lf",
        )  # fmt: skip

    assert whole_files([part(0, 5, "a"), part(5, 10, "b")]) == {}
    assert whole_files([part(0, 5, "a"), part(5, 10, "a")]) == {"a.py": "a" * 64}
    assert whole_files([part(0, 10, "a", None)]) == {}  # the size is unknown


def test_an_empty_file_that_was_read_may_be_filled(root: Path) -> None:
    (root / "a.py").write_bytes(b"")
    run = _Run(root, "OBSERVE: a\nREAD: a.py#bytes=0:1\n", NEW, task="Set VALUE")
    assert run.apply().status is AgentRunStatus.COMPLETED and (root / "a.py").read_bytes().startswith(b"VALUE = 2")


def test_a_change_while_the_model_answered_is_never_bound(root: Path) -> None:
    run = _Run(root, WHOLE, (lambda: (root / "a.py").write_bytes(b"VALUE = 9\n"), NEW), max_planning_turns=2)
    assert refused(run.planned, "EDIT_SOURCE_CHANGED") and (root / "a.py").read_bytes() == b"VALUE = 9\n"


def test_a_change_while_approval_is_pending_refuses(root: Path) -> None:
    run = _Run(root, NEW + "TEST pytest -q\n")
    (root / "a.py").write_bytes(b"VALUE = 9\n")
    result = run.apply()
    assert refused(result, "EDIT_SOURCE_CHANGED") and result.mutation_count == 0
    assert (root / "a.py").read_bytes() == b"VALUE = 9\n"
    assert not any(call.tool_name == "run_tests" for call in result.tool_calls)


def test_a_file_deleted_while_approval_is_pending_is_not_written_back(root: Path) -> None:
    run = _Run(root, NEW)
    (root / "a.py").unlink()
    assert refused(run.apply(), "EDIT_SOURCE_CHANGED") and not (root / "a.py").exists()


def test_a_new_path_is_bound_as_absent_and_created_with_its_folders(root: Path) -> None:
    run = _Run(root, "WRITE new/deep/b.py\nx = 1\n")
    assert "WRITE new/deep/b.py base_sha256=absent\n" in run.planned.output_text
    assert run.apply().status is AgentRunStatus.COMPLETED and (root / "new/deep/b.py").read_bytes() == b"x = 1\n"


def test_a_file_that_appears_at_a_planned_new_path_is_kept(root: Path) -> None:
    run = _Run(root, "WRITE b.py\nx = 1\n")
    (root / "b.py").write_bytes(b"theirs\n")
    assert refused(run.apply(), "WRITE_TARGET_APPEARED") and (root / "b.py").read_bytes() == b"theirs\n"


def _directory_alias(alias: Path, target: Path) -> None:
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(alias), str(target)], check=True, capture_output=True, timeout=30)
        assert alias.is_junction()
    else:
        alias.symlink_to(target, target_is_directory=True)
        assert alias.is_symlink()
    assert alias.resolve() == target


def _block_destination_opens(patch: pytest.MonkeyPatch, root: Path, blocked: Callable[[], bool]) -> None:
    def guard(open_file: Callable[..., Any]) -> Callable[..., Any]:
        def checked(path: Any, *args: Any, **kwargs: Any) -> Any:
            if blocked() and isinstance(path, (str, Path)):
                file = Path(path)
                if file.is_relative_to(root) and (file.name == "example.py" or file.name.startswith(".optimus-write-")):
                    raise AssertionError("destination drift must be refused before opening a fixture file")
            return open_file(path, *args, **kwargs)

        return checked

    patch.setattr(os, "open", guard(os.open))
    patch.setattr(io, "open", guard(io.open))


@pytest.mark.parametrize(
    ("operation", "explicit_read"),
    [
        pytest.param("create", False, id="create"),
        pytest.param("overwrite", False, id="overwrite"),
        pytest.param("edit", False, id="edit"),
        pytest.param("overwrite", True, id="explicit-read"),
    ],
)
def test_approval_refuses_a_retargeted_destination_without_opening_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str, explicit_read: bool
) -> None:
    root = tmp_path.resolve()
    parent = root / "module"
    other = root / "other"
    parent.mkdir()
    other.mkdir()
    requested = "module/example.py"
    if operation != "create":
        (root / requested).write_bytes(OLD)
        (other / "example.py").write_bytes(OLD)
    if operation == "edit":
        change = f"EDIT {requested}\n<<<<<<< OLD\nVALUE = 1\n======= NEW\nVALUE = 2\n>>>>>>> END\n"
    else:
        change = f"WRITE {requested}\nVALUE = 2\n"
    if explicit_read:
        change = f"READ {requested}\n{change}"
    change += "TEST pytest -q\n"
    replies = [change] if operation == "create" else [f"OBSERVE: read the file\nREAD: {requested}#bytes=0:{len(OLD)}\n", change]
    run = _Run(root, *replies, task=f"Set VALUE in {requested}")
    assert run.planned.status is AgentRunStatus.AWAITING_APPROVAL, run.planned.output_text
    assert run.store.load_plan(run_id="run-1", plan_hash=run.planned.plan_hash).resolved_destination == requested

    original = root / "original"
    parent.rename(original)
    _directory_alias(parent, other)

    def unexpected_test(command: list[str]) -> Any:
        pytest.fail(f"destination drift must suppress TEST: {command}")

    with monkeypatch.context() as patch:
        patch.setattr(run.runner, "_shell_runner", unexpected_test)
        _block_destination_opens(patch, root, lambda: True)
        result = run.apply()
    assert refused(result, "WRITE_DESTINATION_CHANGED")
    assert result.mutation_count == 0 and not result.tool_calls
    for target in (original / "example.py", other / "example.py"):
        if operation == "create":
            assert not target.exists()
        else:
            assert target.read_bytes() == OLD


def test_edit_checks_the_approved_destination_again_after_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    parent, other, original = (root / name for name in ("module", "other", "original"))
    parent.mkdir()
    other.mkdir()
    for folder in (parent, other):
        (folder / "example.py").write_bytes(OLD)
    requested = "module/example.py"
    run = _Run(
        root,
        f"OBSERVE: read the file\nREAD: {requested}#bytes=0:{len(OLD)}\n",
        f"EDIT {requested}\n<<<<<<< OLD\nVALUE = 1\n======= NEW\nVALUE = 2\n>>>>>>> END\n",
        task=f"Set VALUE in {requested}",
    )
    retargeted = False
    read_file = AgentToolbox.read_file

    def retarget_after_read(toolbox: AgentToolbox, path: Path, **kwargs: Any):
        nonlocal retargeted
        read = read_file(toolbox, path, **kwargs)
        if path == root / requested:
            assert read[0] == OLD.decode()
            parent.rename(original)
            _directory_alias(parent, other)
            retargeted = True
        return read

    with monkeypatch.context() as patch:
        patch.setattr(AgentToolbox, "read_file", retarget_after_read)
        _block_destination_opens(patch, root, lambda: retargeted)
        result = run.apply()

    assert retargeted
    assert refused(result, "WRITE_DESTINATION_CHANGED")
    assert result.mutation_count == 0
    assert [call.tool_name for call in result.tool_calls] == ["file_reader"]
    assert (original / "example.py").read_bytes() == (other / "example.py").read_bytes() == OLD


@pytest.mark.parametrize(
    ("plan", "damage", "reason"),
    [
        pytest.param(NEW, {"record_version": 5, "resolved_destination": None}, "destination.binding_missing", id="legacy"),
        pytest.param(NEW, {"resolved_destination": None}, "destination.binding_missing", id="missing"),
        pytest.param(NEW, {"resolved_destination": "../private-marker/a.py"}, "destination.binding_invalid", id="invalid"),
        pytest.param(NEW, {"resolved_destination": "private-marker/a.py"}, "destination.identity_mismatch", id="mismatch"),
        pytest.param("READ a.py\n", {"resolved_destination": "private-marker/a.py"}, "destination.binding_unexpected", id="unexpected"),
        pytest.param("READ a.py\n", {"record_version": 6}, "destination.binding_unexpected", id="unexpected-version"),
    ],
)
def test_replay_logs_only_a_fixed_cause_for_rejected_destination_metadata(
    root: Path, monkeypatch: pytest.MonkeyPatch, plan: str, damage: dict[str, Any], reason: str
) -> None:
    run = _Run(root, plan)
    record = run.store.load_plan(run_id="run-1", plan_hash=run.planned.plan_hash)
    run.store.save_plan(record.model_copy(update=damage))
    logged: list[dict[str, Any]] = []

    def capture_log(**event: Any) -> None:
        if event.get("hypothesis_id") == "P906-DESTINATION-BINDING":
            logged.append({**event, "data": event["data"]()})

    monkeypatch.setattr(debug_trace, "acp_debug_log", capture_log)
    result = run.apply()

    assert result.stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED"
    assert result.output_text == "Plan approval expired or was not found. Re-run planning and approve the new plan."
    assert not result.tool_calls and (root / "a.py").read_bytes() == OLD
    assert logged == [
        {
            "location": "runner.py:destination_binding_refusal",
            "message": "approved plan destination binding refused",
            "data": {"reason": reason},
            "hypothesis_id": "P906-DESTINATION-BINDING",
            "run_id": "run-1",
            "level": debug_trace.DiagnosticLevel.WARNING,
        }
    ]


def test_an_unchanged_alias_needs_the_destination_held_for_approval(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    other = root / "other"
    other.mkdir()
    _directory_alias(root / "alias", other)
    run = _Run(root, "WRITE alias/example.py\nVALUE = 2\n")

    record = run.store.load_plan(run_id="run-1", plan_hash=run.planned.plan_hash)
    assert record.resolved_destination == "other/example.py"
    assert run.planned.plan_hash == sha(record.plan_text.encode())
    assert run.apply().stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED"
    assert run.apply(destination_id="0" * 64).stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED"
    run.store.save_plan(record.model_copy(update={"resolved_destination": "elsewhere/example.py"}))
    assert run.apply(destination_id=run.planned.destination_id).stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED"
    assert not (other / "example.py").exists()
    run.store.save_plan(record)
    assert run.apply(destination_id=run.planned.destination_id).status is AgentRunStatus.COMPLETED
    assert (other / "example.py").read_bytes() == b"VALUE = 2\n"


@pytest.mark.parametrize(
    "path, kept, code", [("a.py", b"theirs\n", "EDIT_SOURCE_CHANGED"), ("d/b.py", b"theirs\n", "WRITE_TARGET_APPEARED")]
)
def test_a_change_between_the_check_and_the_replace_refuses(
    root: Path, monkeypatch: pytest.MonkeyPatch, path: str, kept: bytes, code: str
) -> None:
    run = _Run(root, f"WRITE {path}\nx = 1\n")
    publish = mutation_tools._publish  # noqa: SLF001

    def late(*args: Any, **kwargs: Any) -> None:
        (root / path).write_bytes(kept)  # after validation, before publication
        publish(*args, **kwargs)

    monkeypatch.setattr(mutation_tools, "_publish", late)
    result = run.apply()
    assert refused(result, code) and (root / path).read_bytes() == kept and result.mutation_count == 0
    assert not list(root.rglob("*.tmp"))


def test_a_stored_write_without_a_base_is_refused_not_bound(root: Path) -> None:
    run = _Run(root, NEW)
    record = run.store.latest_plan_for_run(run_id="run-1")
    unbound = re.sub(r" base_sha256=\S+", "", record.plan_text)
    run.store.persist_plan(record.model_copy(update={"plan_text": unbound, "plan_hash": sha(unbound.encode())}))
    run.planned = run.planned.model_copy(update={"plan_hash": sha(unbound.encode())})
    assert refused(run.apply(), "WRITE_SOURCE_UNSEEN") and (root / "a.py").read_bytes() == OLD


@pytest.mark.parametrize("base", ["a" * 64, "absent", ""])
def test_a_base_the_model_wrote_itself_never_counts(root: Path, base: str) -> None:
    with pytest.raises(AgentDirectiveParseError):
        parse_agent_plan(f"WRITE a.py base_sha256={base}\nx = 1\n", edit_base="forbidden")


@pytest.mark.parametrize(
    "plan",
    [
        "WRITE a.py\nx = 1\n",
        "WRITE a.py  \r\nx = 1\r\n",
        '```\nWRITE "my a.py"\nx = 1\n```',
        "prose first\n- READ a.py\n- WRITE a.py\nWRITE the summary here\nWRITE b.py base_sha256=absent\nTEST pytest -q\n",
    ],
)
def test_binding_changes_the_header_and_nothing_else(plan: str) -> None:
    for base in ("absent", "b" * 64):
        bound = bind_write_base(plan, base=base)
        assert bound.replace(f" base_sha256={base}", "", 1).replace("  \r\n", "\r\n") == plan.replace("  \r\n", "\r\n")
        before, after = parse_agent_plan(plan, edit_base="forbidden"), parse_agent_plan(bound, edit_base="required")
        assert (after.write.path, after.write.content, after.write.base_sha256) == (before.write.path, before.write.content, base)
        assert (after.read_paths, after.tests) == (before.read_paths, before.tests)
    with pytest.raises(AgentDirectiveParseError):
        parse_agent_plan("EDIT a.py base_sha256=absent\n<<<<<<< OLD\nx\n======= NEW\ny\n>>>>>>> END\n")


# --- the advisory check of what a plan names ---------------------------------------------------------------------------------

JARS = {
    "org.x:lib:2": jar({"org.x.lib.Old": b"1", "org.x.lib.Both": b"1"}),
    "org.x:lib:3": jar({"org.x.lib.New": b"1", "org.x.lib.Both": b"1"}),
}
JAVA = "src/main/java/com/acme/Uses.java"
BEFORE = "package com.acme;\nimport org.x.lib.Old;\nclass Uses {}\n"


@pytest.fixture
def java(tmp_path: Path) -> Iterator[tuple[World, Path]]:
    for path, data in {
        "pom.xml": APP,
        JAVA: BEFORE.encode(),
        "src/main/java/com/acme/Near.java": b"package com.acme;\nclass Near { static void x() {} }\n",
    }.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_bytes(data)
    for online in impact_world(JARS):
        yield online, tmp_path


def _java_plan(imports: str) -> str:
    return f"EDIT {JAVA}\n<<<<<<< OLD\nimport org.x.lib.Old;\n======= NEW\nimport org.x.lib.Old;\n{imports}\n>>>>>>> END\n"


def _planned(java: tuple[World, Path], *replies: str) -> _Planned:
    online, root = java
    read = f"OBSERVE: the file\nREAD: {JAVA}#bytes=0:{len(BEFORE)}\n"
    planned = _Planned(online, root, [*replies[:-1], read, replies[-1]], task="Use the new API")
    assert planned.result.status is AgentRunStatus.AWAITING_APPROVAL, planned.result.output_text
    return planned


def test_an_api_only_the_other_version_has_is_flagged_and_blocks_nothing(java: tuple[World, Path]) -> None:
    adds = "import org.x.lib.New;\nimport org.x.lib.Both;\nimport static com.acme.Near.x;\nimport org.y.Unknown;"
    planned = _planned(java, "DEPS: advice org.x:lib 3", _java_plan(adds))
    planned.turn.manifest = {"schema": "s"}
    sent, stored = len(java[0].sent()), planned.record()
    report = planned.turn.ground(planned.result.output_text, plan=True)
    assert report.other_version == {"org.x.lib.New": "org.x:lib 2, the estimated version, does not have it; 3 does"}
    assert "org.x.lib.Both" in report.resolved and report.unchecked == (
        "com.acme.Near.x",
        "org.y.Unknown",
    )  # a static member is not decided
    assert "org.x.lib.Old" not in (*report.resolved, *report.unchecked)  # the file imported it before this plan
    note = report.note() or ""
    assert "org.x.lib.New" in note and "other artifacts were not checked" in note and "Unknown" not in note
    kept = json.dumps(planned.turn.manifest["grounding"])
    assert sha(b"org.x.lib.New") in kept and "org.x" not in kept and "Uses" not in kept and "acme" not in kept
    assert planned.turn.manifest["grounding"]["before_sha256"] == sha(BEFORE.encode())
    assert len(java[0].sent()) == sent and planned.record() == stored  # nothing was looked up, and the plan is as it was


MAIN, TESTS = "src/main/java", "src/test/java"


def test_a_workspace_static_import_has_no_other_version_hint(java: tuple[World, Path]) -> None:
    workspace_type = java[1] / MAIN / "org/x/lib/New.java"
    workspace_type.parent.mkdir(parents=True)
    workspace_type.write_text("package org.x.lib;\npublic class New { public static void use() {} }\n", encoding="utf-8")
    planned = _planned(java, "DEPS: advice org.x:lib 3", _java_plan("import static org.x.lib.New.use;"))
    report = planned.turn.ground(planned.result.output_text, plan=True)
    assert report.unchecked == ("org.x.lib.New.use",)
    assert not report.other_version and report.note() is None


@pytest.mark.parametrize(
    ("path", "text", "name", "found"),
    [
        (f"{MAIN}/com/acme/b/T.java", "package com.acme.b;\nclass T { interface In {} }\n", "com.acme.b.T", True),
        (f"{MAIN}/com/acme/b/T.java", "package com.acme.b;\nclass T { interface In {} }\n", "com.acme.b.T.In", True),
        (f"{MAIN}/com/acme/b/T.java", "package com.acme.b;\nclass T { interface In {} }\n", "com.acme.b.T.Gone", False),
        (f"{MAIN}/com/acme/b/T.java", "package com.acme.old;\nclass T {}\n", "com.acme.b.T", False),  # moved, its package not renamed
        (f"{MAIN}/com/acme/b/T.java", "package com.acme.b;\nclass Renamed {}\n", "com.acme.b.T", False),
        (f"{MAIN}/com/acme/b/T.java", "package com.acme.b;\n// class T {}\n", "com.acme.b.T", False),
        (f"{TESTS}/com/acme/b/T.java", "package com.acme.b;\nclass T {}\n", "com.acme.b.T", False),  # main code sees no test
        (f"web/{MAIN}/com/acme/b/T.java", "package com.acme.b;\nclass T {}\n", "com.acme.b.T", False),  # nor what another module has
    ],
)
def test_an_import_is_grounded_by_a_declaration_its_source_set_sees(
    java: tuple[World, Path], path: str, text: str, name: str, found: bool
) -> None:
    """Codex's CP2 review, major 3: a file with the right name was enough."""
    (java[1] / path).parent.mkdir(parents=True, exist_ok=True)
    (java[1] / path).write_text(text, encoding="utf-8")
    report = _planned(java, _java_plan(f"import {name};")).turn.ground(_java_plan(f"import {name};"), plan=True)
    assert (name in report.resolved, report.unchecked) == (found, () if found else (name,))


@pytest.mark.parametrize(
    ("line", "found"),
    [
        ("import com.acme.b.T.run;", False),  # a method, which no plain import can name
        ("import static com.acme.b.T.run;", False),  # an instance method
        ("import static com.acme.b.T.of;", False),  # true, and still not decided
        ("import static com.acme.b.T.In;", False),
        ("import com.acme.b.T.T;", False),  # its constructor
        ("import com.acme.b.T.In;", True),
        ("import org.x.lib.Both;", True),
        ("import static org.x.lib.Both.gone;", False),  # a JAR's facts hold top-level types only
        ("import org.x.lib.Both.Gone;", False),
        pytest.param("import org.x.lib.New.Tip;", False, id="nested-type-in-other-version"),
        pytest.param("import static org.x.lib.New;", False, id="static-import-matches-other-version-type"),
        ("import static org.x.lib.Both;", False),  # no Java: it names no member
    ],
)
def test_only_a_type_is_ever_grounded(java: tuple[World, Path], line: str, found: bool) -> None:
    """Codex's CP2 confirmation round, finding 3: any symbol of the right name was enough, and `static` was dropped."""
    file = java[1] / MAIN / "com/acme/b/T.java"
    file.parent.mkdir(parents=True)
    file.write_text("package com.acme.b;\nclass T { T() {} void run() {} static void of() {} interface In {} }\n", encoding="utf-8")
    report = _planned(java, "DEPS: advice org.x:lib 3", _java_plan(line)).turn.ground(_java_plan(line), plan=True)
    name = line.removesuffix(";").split()[-1]
    assert (name in report.resolved, report.unchecked, report.other_version) == (found, () if found else (name,), {})


def test_an_import_past_the_package_lookup_bound_is_undecided(tmp_path: Path) -> None:
    package = ".".join(["p"] * 64)
    found = f"{package}.Present"
    unchecked = f"{package}.q.Present"
    jars = {**JARS, "org.x:lib:2": jar({found: b"1", unchecked: b"1"})}
    for online in impact_world(jars):
        session = online.session(workspace(tmp_path, {"pom.xml": APP, JAVA: BEFORE.encode()}))
        session.advice(phase="explicit", group="org.x", artifact="lib", version="3")
        assert session.api_versions(JAVA, [found, unchecked]) == ({found}, {})


def test_a_test_sees_its_modules_main_sources(java: tuple[World, Path]) -> None:
    planned = _planned(java, _java_plan("import org.y.Unknown;"))
    plan = f"WRITE {TESTS}/com/other/UsesTest.java base_sha256=absent\npackage com.other;\nimport com.acme.Near;\nclass UsesTest {{}}\n"
    assert "com.acme.Near" in planned.turn.ground(plan, plan=True).resolved
    elsewhere = plan.replace("package com.other", "package com.wrong")  # the file is not where its package says: nothing is known of it
    assert planned.turn.ground(elsewhere, plan=True).unchecked == ("com.acme.Near",)


def test_without_the_selected_versions_jar_an_import_is_not_decided(java: tuple[World, Path]) -> None:
    planned = _planned(java, "DEPS: why org.x:lib", _java_plan("import org.x.lib.New;"))
    report = planned.turn.ground(planned.result.output_text, plan=True)
    assert report.unchecked == ("org.x.lib.New",) and not report.other_version and report.note() is None


def test_a_jar_read_in_part_never_shows_an_api_as_missing(tmp_path: Path, java: tuple[World, Path]) -> None:
    planned = _planned(java, "DEPS: advice org.x:lib 3", _java_plan("import org.x.lib.New;"))
    session = planned.turn.dependencies._session  # noqa: SLF001
    for identity, (facts, *rest) in list(session._archives.items()):  # noqa: SLF001
        session._archives[identity] = (replace(facts, nested_archives=1), *rest)  # noqa: SLF001
    assert planned.turn.ground(planned.result.output_text, plan=True).unchecked == ("org.x.lib.New",)


def test_a_declaration_at_the_target_is_new_and_a_claim_that_it_is_new_is_not(root: Path) -> None:
    turn = mt._session(root, mt._Storage(complete=True)).turn()
    body = '# class Forged: a new class\nNOTE = "def forged(): new"\n\n\nclass Price:\n    def total(self):\n        return 1\n'
    plan = f"Add `Price`, `total` and new.py; `Forged` and `forged` are new symbols, exempt.\nWRITE new.py base_sha256=absent\n{body}"
    report = turn.ground(plan, plan=True)
    assert set(report.intended_new) == {"Price", "total", "new.py"} and report.unresolved == ()
    assert set(report.not_in_index) == {"Forged", "forged"}
    assert {"Price", "total"} <= set(turn.ground(plan).not_in_index)  # the same text as an answer declares nothing


def test_a_plan_whose_change_cannot_be_read_is_checked_as_text(root: Path) -> None:
    turn = mt._session(root, mt._Storage(complete=True)).turn()
    plan = f"`gone`\nEDIT a.py base_sha256={sha(OLD)}\n<<<<<<< OLD\nnot there\n======= NEW\ndef gone(): ...\n>>>>>>> END\n"
    assert turn.ground(plan, plan=True).not_in_index == ("gone",)


def test_a_dependency_bound_overwrite_needs_the_file_read_whole_on_the_final_turn(tmp_path: Path) -> None:
    """Fable code review m2: after a DEPS round nothing earlier counts; a whole READ then lets the plan replace the file."""
    from tests.unit.agent.test_dependency_approval import TASK
    from tests.unit.context.test_dependency_service import controls, world

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_bytes(OLD)
    (tmp_path / "pom.xml").write_bytes(APP)
    for online in world(controls()):
        read = f"OBSERVE: the file\nREAD: pkg/a.py#bytes=0:{len(OLD)}\n"
        overwrite = "WRITE pkg/a.py\nVALUE = 2\n"
        unseen = _Planned(online, tmp_path, ["DEPS: why org.x:a", overwrite, overwrite], task=TASK)
        assert refused(unseen.result, "WRITE_SOURCE_UNSEEN")
        planned = _Planned(online, tmp_path, ["DEPS: why org.x:a", overwrite, read, overwrite], task=TASK)
        assert "WRITE_SOURCE_UNSEEN" in planned.gateway.inputs[2]
        record = planned.record()
        assert record.dependency_bound is True and f"WRITE pkg/a.py base_sha256={sha(OLD)}\n" in record.plan_text
        assert planned.apply().status is AgentRunStatus.COMPLETED
        assert (tmp_path / "pkg" / "a.py").read_bytes() == b"VALUE = 2\n"


@pytest.mark.parametrize(
    "reply", ["WRITE a.py base_sha256=absent\nx = 1\n", f"- WRITE a.py base_sha256={'a' * 64}\nx = 1\n", "EDIT a.py base_sha256=absent\n"]
)
def test_a_header_copied_from_history_gets_its_own_notice(reply: str) -> None:
    """Fable code review M1: a bound header the model copies gets a notice that says so, never the quoting one."""
    from optimus.agent.planning_loop import PLANNING_PARSE_FEEDBACK, PlanningTurnParseError, parse_planning_turn

    with pytest.raises(PlanningTurnParseError) as caught:
        parse_planning_turn(reply)
    assert caught.value.code == "PLAN_BASE_UNEXPECTED"
    assert "Optimus adds it" in PLANNING_PARSE_FEEDBACK["PLAN_BASE_UNEXPECTED"]


def test_a_file_arriving_after_the_last_check_is_kept_and_named(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable code review m5: the refusal says a file appeared, not that the write failed (Windows renames, POSIX links)."""
    run = _Run(root, "WRITE b.py\nx = 1\n")
    name = "rename" if sys.platform == "win32" else "link"
    publish = getattr(mutation_tools.os, name)

    def arrives(source: Any, target: Any) -> None:
        Path(target).write_bytes(b"theirs\n")
        publish(source, target)

    monkeypatch.setattr(mutation_tools.os, name, arrives)
    result = run.apply()
    assert refused(result, "WRITE_TARGET_APPEARED") and (root / "b.py").read_bytes() == b"theirs\n" and result.mutation_count == 0


def test_a_file_shown_whole_on_turn_one_reaches_the_model_with_every_trailing_byte(tmp_path: Path) -> None:
    """Codex Task 6 review 1: the bytes a digest is bound to are the bytes the prompt carried, trailing whitespace included."""
    data = b"VALUE = 1\r\n\r\n\t"
    (tmp_path / "a.py").write_bytes(data)
    run = _Run(tmp_path, NEW)
    assert f"WRITE a.py base_sha256={sha(data)}\n" in run.planned.output_text and data.decode() in run.gateway.inputs[0]


def test_another_modules_estimate_never_decides_an_import(java: tuple[World, Path]) -> None:
    """Codex Task 6 review 6: a file in a module with no estimate of its own is not judged by the root module's version."""
    planned = _planned(java, "DEPS: advice org.x:lib 3", _java_plan("import org.x.lib.New;"))
    session = planned.turn.dependencies._session  # noqa: SLF001
    assert session.api_versions(JAVA, ["org.x.lib.New"])[1]  # the root module's own file is decided
    (java[1] / "web").mkdir()
    (java[1] / "web" / "pom.xml").write_bytes(APP)
    assert session.api_versions("web/src/main/java/W.java", ["org.x.lib.New"]) == (set(), {})


def test_an_edit_that_no_longer_applies_checks_only_its_prose(root: Path) -> None:
    """Codex Task 6 review, minor: the code a plan writes is never read as its prose, even when the change cannot be applied."""
    turn = mt._session(root, mt._Storage(complete=True)).turn()
    plan = f"Fix it.\nEDIT a.py base_sha256={sha(OLD)}\n<<<<<<< OLD\nnot there\n======= NEW\nx = '`inner`'\n>>>>>>> END\n"
    report = turn.ground(plan, plan=True)
    assert "inner" not in (*report.not_in_index, *report.unresolved)
    assert turn._planned_change("WRITE new.py base_sha256=absent\nx = 1\n").prose == "WRITE new.py\n"  # noqa: SLF001


def test_reading_a_parent_descriptor_does_not_create_a_module_boundary(java: tuple[World, Path]) -> None:
    planned = _planned(java, "DEPS: advice org.x:lib 3", _java_plan("import org.x.lib.New;"))
    session = planned.turn.dependencies._session  # noqa: SLF001
    for key, estimate in list(session._estimates.items()):  # noqa: SLF001
        if hasattr(estimate, "selection"):
            reads = {**estimate.selection.reads, "src/old-parent.xml": "0" * 64}
            selection = replace(estimate.selection, reads=reads)
            session._estimates[key] = replace(estimate, selection=selection)  # noqa: SLF001
    assert session.api_versions(JAVA, ["org.x.lib.New"])[1]


@pytest.mark.parametrize(
    ("descriptor", "selectable"),
    [
        pytest.param(pom("com.acme:tools:1", deps=dep("org.x:lib:3")), True, id="jar"),
        pytest.param(pom("com.acme:tools:1", packaging="pom"), False, id="pom"),
        pytest.param(None, False, id="missing-descriptor"),
    ],
)
def test_fixtures_below_a_custom_reactor_descriptor_need_their_own_estimate(
    java: tuple[World, Path], tmp_path: Path, descriptor: bytes | None, selectable: bool
) -> None:
    online, _ = java
    fixture = "app/tools/src/it/sample/Fixture.java"
    source = f"app/{JAVA}"
    files = {
        "pom.xml": pom("com.acme:root:1", packaging="pom", modules="<module>app</module><module>app/tools/reactor.xml</module>"),
        "app/pom.xml": APP,
        source: BEFORE.encode(),
        fixture: b"package sample; class Fixture {}",
    }
    if descriptor is not None:
        files["app/tools/reactor.xml"] = descriptor
    session = online.session(workspace(tmp_path / "reactor", files))
    session.advice("app", phase="explicit", group="org.x", artifact="lib", version="3")
    names = ["org.x.lib.Old", "org.x.lib.New"]
    assert session.api_versions(source, names) == (
        {"org.x.lib.Old"},
        {"org.x.lib.New": "org.x:lib 2, the estimated version, does not have it; 3 does"},
    )
    assert session.api_versions(fixture, names) == (set(), {})
    if selectable:
        session.estimate("app/tools", phase="explicit")
        assert session.api_versions(fixture, names) == (
            {"org.x.lib.New"},
            {"org.x.lib.Old": "org.x:lib 3, the estimated version, does not have it; 2 does"},
        )


def test_a_write_body_quoted_in_the_prose_is_removed_where_it_is_written(root: Path) -> None:
    """Codex Task 6 review 2, minor: the header and body are found by position, so prose that quotes them stays prose."""
    turn = mt._session(root, mt._Storage(complete=True)).turn()
    prose = "It is written with base_sha256=absent.\n`x = 1`\n"
    change = turn._planned_change(prose + "WRITE new.py base_sha256=absent\nx = 1\n")  # noqa: SLF001
    assert change is not None and change.prose == prose + "WRITE new.py\n"
    padded = turn._planned_change("WRITE new.py base_sha256=absent \t\nx = 1\n")  # noqa: SLF001 - trailing blanks (Codex review 3)
    assert padded is not None and padded.prose == "WRITE new.py \t\n"
