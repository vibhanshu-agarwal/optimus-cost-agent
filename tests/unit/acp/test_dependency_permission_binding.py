"""Plan 12.17 Task 4 (A2 through ordinary ACP): the host holds the plan's final digest, record version and receipt id before it sends
`session/request_permission`, and the approved request carries exactly that binding; the client's response never chooses it. A plan
with no binding is approved as before."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
from tests.support.contract_doubles import checked_agent_runner
from tests.unit.acp.test_context_engine_admission import (
    Runner,
    make_adapter,
    make_attachment,
    new_session,
    prompt_request,
    rpc,
    session_of,
)
from tests.unit.acp.test_guard_refusal_ends_turn import _drive
from tests.unit.agent.test_runner import directory_alias as directory_alias

FINAL = "f" * 64
RECEIPT = "d" * 64


class _BoundRunner(Runner):
    def __init__(self, *, binding: dict[str, Any] | None) -> None:
        super().__init__()
        self.binding = binding

    def run(self, request, **kwargs):
        result = super().run(request, **kwargs)
        if self.binding is not None and not request.approval.approved:
            return result.model_copy(update=self.binding)
        return result


async def _approve(tmp_path, runner: Runner, response: dict[str, Any] | None = None):
    outbound = RecordingOutboundChannel()
    adapter = AcpDuplexAdapter(
        runner=checked_agent_runner(runner), workspace_root=tmp_path, sessions=InMemoryAcpSpecSessionStore(), outbound=outbound
    )
    session_id = await new_session(adapter, tmp_path)
    task = asyncio.create_task(rpc(adapter, prompt_request(session_id, "Bump the BOM", "p1")))
    permission = await asyncio.wait_for(outbound.wait_for_request("session/request_permission"), timeout=5)
    outbound.respond(permission["id"], response or {"outcome": {"outcome": "selected", "optionId": "approve"}})
    await asyncio.wait_for(task, timeout=5)
    return runner.requests[-2], runner.requests[-1]


async def test_the_approved_request_carries_the_binding_held_for_the_permission_call(tmp_path):
    destination_id = "e" * 64
    runner = _BoundRunner(
        binding={"context_digest": FINAL, "record_version": 6, "dependency_receipt_id": RECEIPT, "destination_id": destination_id}
    )
    # A client that tries to choose the binding in its response is ignored.
    response = {
        "outcome": {"outcome": "selected", "optionId": "approve"},
        "dependencyReceiptId": "0" * 64,
        "contextDigest": "0" * 64,
        "destinationId": "0" * 64,
    }
    planning, applied = await _approve(tmp_path, runner, response)
    assert applied.approval.approved and applied.context_digest == FINAL != planning.context_digest
    assert (applied.approval.record_version, applied.approval.dependency_receipt_id) == (6, RECEIPT)
    assert applied.approval.destination_id == destination_id


async def test_an_unbound_version_4_plan_is_approved_with_its_version_and_no_receipt(tmp_path):
    runner = _BoundRunner(binding={"context_digest": None, "record_version": 5, "dependency_receipt_id": None})
    planning, applied = await _approve(tmp_path, runner)
    assert (applied.approval.record_version, applied.approval.dependency_receipt_id) == (5, None)
    assert applied.context_digest == planning.context_digest is None


@pytest.mark.parametrize("held_for", [{"run_id": "other"}, {"session_id": "other"}], ids=["run", "session"])
async def test_a_binding_held_for_another_run_approves_nothing(tmp_path, held_for):
    """Codex CP2 4 (and CP2 Fable 2, the session): the held binding is handed off only for the run and session it was held for;
    otherwise the plan is rejected unapplied and no approved request is made."""
    runner = _BoundRunner(binding={"context_digest": FINAL, "record_version": 5, "dependency_receipt_id": RECEIPT, **held_for})
    adapter, outbound, _ = make_adapter(tmp_path, make_attachment(), runner)  # attached, so the host records its approval fact
    session_id = await new_session(adapter, tmp_path)
    task = asyncio.create_task(rpc(adapter, prompt_request(session_id, "Bump the BOM", "p1")))
    permission = await asyncio.wait_for(outbound.wait_for_request("session/request_permission"), timeout=5)
    outbound.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": "approve"}})
    response = await asyncio.wait_for(task, timeout=5)
    assert [request.approval.approved for request in runner.requests] == [False]
    assert response["result"]["stopReason"] == "cancelled"
    # the host's approval fact says the same: nothing was granted (CP2 Fable 2)
    facts = session_of(adapter, session_id).context_approvals
    assert [fact.decision.value for turn in facts.values() for fact in turn] == ["cancelled"]


async def test_a_plan_with_no_record_version_is_approved_as_before(tmp_path):
    planning, applied = await _approve(tmp_path, _BoundRunner(binding=None))
    assert applied.approval.record_version is None and applied.approval.dependency_receipt_id is None
    assert applied.model_dump(exclude={"approval"}) == planning.model_dump(exclude={"approval"})


async def test_the_adapter_applies_an_approved_write_through_a_directory_alias(tmp_path, directory_alias):
    target = tmp_path / "actual"
    target.mkdir()
    alias = tmp_path / "alias"
    directory_alias(alias, target)
    assert alias.resolve() == target.resolve()

    response, outbound, runner, _records = await _drive(tmp_path, "WRITE alias/small.py\nVALUE = 2\n")

    [request] = [r for r in outbound.requests if r["method"] == "session/request_permission"]
    assert "WRITE alias/small.py base_sha256=absent" in request["params"]["toolCall"]["content"][0]["content"]["text"]
    assert response["result"]["stopReason"] == "end_turn"
    assert (target / "small.py").read_bytes() == b"VALUE = 2\n"
    assert not runner.commands


@pytest.mark.parametrize("path, before, bound", [("small.py", b"old\n", "base_sha256="), ("new.py", None, "base_sha256=absent")])
async def test_an_overwrite_is_approved_for_one_file_state_and_a_change_while_permission_is_pending_refuses(tmp_path, path, before, bound):
    """#258 through ordinary ACP: the card shows the bound state, and a file that changed or appeared meanwhile is kept."""
    if before is not None:
        (tmp_path / path).write_bytes(before)
    response, outbound, _runner, _records = await _drive(
        tmp_path, f"WRITE {path}\nx = 1\n", before_approve=lambda: (tmp_path / path).write_bytes(b"theirs\n")
    )
    [request] = [r for r in outbound.requests if r["method"] == "session/request_permission"]
    assert f"WRITE {path} {bound}" in request["params"]["toolCall"]["content"][0]["content"]["text"]
    assert response["result"]["_meta"]["runStopReason"] == "EDIT_NOT_APPLICABLE"
    assert (tmp_path / path).read_bytes() == b"theirs\n"
