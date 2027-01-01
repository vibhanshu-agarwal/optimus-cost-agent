"""Plan 12.17 Task 4: dependency evidence through the real runner, the real memory turn and the real service over the loopback
Gateway. A1: indexed Chat and Agent get the `DEPS:` grammar and, for a dependency question, the automatic section. A2: a plan made on
dependency evidence is stored as version 4 with its receipt and applied only through ordinary stored-plan approval, after an offline
check. O1: the host's notices follow a Chat answer whatever it says."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from optimus.agent.models import AgentApproval, AgentRunRequest, AgentRunStatus
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import (
    NO_DEPENDENCY_RECEIPT,
    RESOLVED_DESTINATION_RECORD_VERSION,
    InMemoryAgentStateStore,
    _record_from_mapping,
    _record_to_mapping,
)
from optimus.runtime.modes import ExecutionMode
from tests.unit.context import test_memory_tools_and_turns as mt
from tests.unit.context.test_dependency_service import APP, World, controls, dep, pom, world
from tests.unit.context.test_dependency_turn import CONTEXT, service

PLAN = "WRITE pkg/b.py\nVALUE = 2\n"  # a new file: an overwrite after a DEPS turn needs the file read again (#258)
TASK = "Bump org.x:a and set VALUE"  # names no dependency intent: only DEPS lines bind


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("VALUE = 1\n", encoding="utf-8", newline="\n")
    (tmp_path / "pom.xml").write_bytes(APP)
    return tmp_path


class _Planned:
    def __init__(
        self,
        world: World,
        root: Path,
        replies: list[str],
        *,
        task: str = TASK,
        mode: ExecutionMode = ExecutionMode.AGENT,
        native: Any = None,
    ):
        self.world, self.root = world, root
        self.service = service(world, root)
        self.turn = mt._session(root, mt._Storage()).turn()
        self.turn.dependencies = self.service.turn(session_id="s", mode=mode)
        self.turn.dependencies.prepare(task)  # the host's automatic phase, before planning
        self.gateway = mt._Gateway(replies)
        self.store = InMemoryAgentStateStore()
        self.runner = AgentRunner(
            gateway_client=self.gateway, model="m", state_store=self.store, dependency_verifier=self.service.verify, native_checks=native
        )
        self.request = AgentRunRequest(
            run_id="run-1", session_id="s", task=task, execution_mode=mode, workspace_root=root, context_digest=CONTEXT
        )
        self.result = self.runner.run(self.request, context_packer=mt._Packer(self.turn))
        self.turn.dependencies.cancel()  # the turn's run is over before the person answers

    def record(self) -> Any:
        return self.store.load_plan(run_id="run-1", plan_hash=self.result.plan_hash)

    def approval(self, **changes: Any) -> AgentApproval:
        fields = dict(
            approved=True,
            approval_id="approval-1",
            plan_hash=self.result.plan_hash,
            record_version=self.result.record_version,
            dependency_receipt_id=self.result.dependency_receipt_id,
        )
        return AgentApproval(**{**fields, **changes})

    def apply(self, *, digest: str | None = None, **approval: Any) -> Any:
        update = {"context_digest": self.result.context_digest if digest is None else digest, "approval": self.approval(**approval)}
        return self.runner.run(self.request.model_copy(update=update))

    def written(self) -> bool:
        new = self.root / "pkg" / "b.py"
        return new.is_file() and new.read_text(encoding="utf-8") == "VALUE = 2\n"


@pytest.fixture
def online() -> Iterator[World]:
    yield from world(controls())


def test_a_bound_plan_is_stored_with_its_destination_receipt_and_final_digest(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    assert planned.result.status is AgentRunStatus.AWAITING_APPROVAL
    record = planned.record()
    assert record.record_version == RESOLVED_DESTINATION_RECORD_VERSION and record.dependency_bound is True
    assert _record_from_mapping(_record_to_mapping(record)).resolved_destination == "pkg/b.py"
    receipt = json.loads(record.dependency_receipt)
    assert [entry["operation"] for entry in receipt["blocks"].values()] == ["why"]
    assert record.context_digest == planned.result.context_digest != CONTEXT
    assert [call.tool_name for call in planned.result.tool_calls] == ["index_deps"]
    assert planned.result.tool_calls[0].summary == "DEPS why org.x:a: ok"
    # A1: the planner saw the grammar, then the result in its next request
    assert "DEPS: " in planned.gateway.inputs[0] and "dep org.x:a:1" not in planned.gateway.inputs[0]
    assert "org.x:a:1" in planned.gateway.inputs[1]
    # the same record survives the Redis mapping
    assert _record_from_mapping(_record_to_mapping(record)) == record


def test_an_unchanged_plan_applies_after_the_run_ended_with_no_gateway_call(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    sent, calls = len(online.sent()), len(planned.gateway.inputs)
    result = planned.apply()
    assert result.status is AgentRunStatus.COMPLETED and planned.written()
    assert len(online.sent()) == sent and len(planned.gateway.inputs) == calls


def test_a_late_deps_result_is_bound_and_a_change_to_its_input_while_permission_is_pending_refuses(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["LIST .", "DEPS: why org.x:a", PLAN])
    assert len(json.loads(planned.record().dependency_receipt)["blocks"]) == 1
    (root / "pom.xml").write_bytes(pom("com.acme:app:1", deps=dep("org.x:a:2")))
    result = planned.apply()
    assert result.stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and "dependency.input_changed" in result.output_text
    assert result.mutation_count == 0 and not planned.written()


def test_a_dispatched_automatic_section_is_bound_too(online: World, root: Path) -> None:
    planned = _Planned(online, root, [PLAN], task="Which dependencies does the app need bumped? Then set VALUE")
    assert planned.turn.dependencies.section_text and planned.turn.dependencies.section_text in planned.gateway.inputs[0]
    assert [entry["phase"] for entry in json.loads(planned.record().dependency_receipt)["blocks"].values()] == ["automatic"]
    (root / "pom.xml").write_bytes(pom("com.acme:app:1"))
    assert planned.apply().stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and not planned.written()


def test_a_change_to_an_input_no_bound_result_read_never_refuses(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: lookup org.x:a", PLAN])
    (root / "notes").mkdir()
    (root / "notes" / "pom.xml").write_bytes(pom("com.acme:notes:1"))  # no module, no parent: no bound result read it
    assert planned.apply().status is AgentRunStatus.COMPLETED and planned.written()


def test_a_lookup_plan_is_refused_when_a_workspace_name_file_changes(online: World, root: Path) -> None:
    """CP2 Fable review of 4a3a9bb, 2: a lookup's result depends on which names are local, so the files that decided it are
    bound."""
    planned = _Planned(online, root, ["DEPS: lookup org.x:a", PLAN])
    (root / "pom.xml").write_bytes(pom("com.acme:app:1"))
    assert planned.apply().stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and not planned.written()


def test_a_plan_with_no_dependency_evidence_still_binds_its_destination(online: World, root: Path) -> None:
    planned = _Planned(online, root, [PLAN], task="Set VALUE in pkg/a.py")
    record = planned.record()
    assert (record.record_version, record.dependency_bound, record.dependency_receipt) == (
        RESOLVED_DESTINATION_RECORD_VERSION,
        False,
        NO_DEPENDENCY_RECEIPT,
    )
    assert planned.result.dependency_receipt_id is None and planned.result.context_digest == CONTEXT
    assert online.sent() == []
    assert planned.apply().status is AgentRunStatus.COMPLETED and planned.written()


def test_a_receipt_that_could_not_be_produced_stops_application(online: World, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus.context import dependency_turn

    def fault(self: Any) -> dict[str, Any]:
        raise RuntimeError("producer fault")

    monkeypatch.setattr(dependency_turn.EvidenceBlock, "receipt_entry", fault)
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    # CP2 (Fable 3): bound with no receipt is never stored or offered for approval
    assert planned.result.status is AgentRunStatus.FAILED and planned.result.stop_reason == "DEPENDENCY_EVIDENCE_CHANGED"
    assert "dependency.receipt_missing" in planned.result.output_text and planned.result.plan_hash is None
    assert planned.store.latest_plan_for_run(run_id="run-1") is None and not planned.written()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"record_version": 0}, "dependency.record_version"),
        ({"record_version": 3}, "dependency.record_version"),
        ({"record_version": 4}, "dependency.record_version"),
        ({"dependency_bound": None}, "dependency.flag_missing"),
        ({"dependency_receipt": None}, "dependency.receipt_missing"),
        ({"dependency_receipt": NO_DEPENDENCY_RECEIPT}, "dependency.receipt_missing"),
        ({"dependency_bound": False}, "dependency.receipt_invalid"),
    ],
)
def test_a_damaged_stored_record_stops_application(online: World, root: Path, change: dict[str, Any], reason: str) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    planned.store.save_plan(planned.record().model_copy(update=change))
    result = planned.apply()
    assert result.stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and reason in result.output_text and not planned.written()


@pytest.mark.parametrize(
    ("approval", "reason"),
    [
        ({"dependency_receipt_id": "0" * 64}, "dependency.receipt_mismatch"),
        ({"dependency_receipt_id": None}, "dependency.receipt_mismatch"),
        ({"record_version": 3}, "dependency.record_version"),
        ({"record_version": 4}, "dependency.record_version"),
    ],
)
def test_an_approval_that_does_not_carry_the_held_binding_stops(online: World, root: Path, approval: dict[str, Any], reason: str) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    result = planned.apply(**approval)
    assert reason in result.output_text and not planned.written()


def test_the_pre_planning_digest_never_matches_a_bound_plan(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    assert planned.apply(digest=CONTEXT).stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED" and not planned.written()


def test_a_bound_plan_without_a_verifier_never_applies(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    planned.runner._dependency_verifier = None  # noqa: SLF001 - a launch that bound no dependency service
    assert "dependency.verifier_unavailable" in planned.apply().output_text and not planned.written()


def test_the_bound_inputs_are_checked_again_at_mutation_admission(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    answers = iter([None, "dependency.input_changed"])
    planned.runner._dependency_verifier = lambda receipt: next(answers)  # noqa: SLF001 - the second check sees a change
    result = planned.apply()
    assert result.stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and not planned.written()


def test_a_legacy_plan_still_applies(online: World, root: Path) -> None:
    planned = _Planned(online, root, [PLAN], task="Set VALUE in pkg/a.py")
    text = "READ pkg/a.py\n"
    digest = hashlib.sha256(text.encode()).hexdigest()
    legacy = planned.record().model_copy(
        update={
            "plan_text": text,
            "plan_hash": digest,
            "record_version": 3,
            "dependency_bound": None,
            "dependency_receipt": None,
            "resolved_destination": None,
        }
    )
    planned.store.save_plan(legacy)
    mapping = _record_to_mapping(legacy)
    assert "dependency_bound" not in mapping and _record_from_mapping(mapping).record_version == 3
    assert planned.apply(record_version=None, plan_hash=digest).status is AgentRunStatus.COMPLETED


def test_a_legacy_record_never_applies_a_bound_write(online: World, root: Path) -> None:
    """Codex Task 6 review 2: before record version 5 a base on a WRITE line was the model's own text, so it never counts."""
    planned = _Planned(online, root, [PLAN], task="Set VALUE in pkg/a.py")
    assert " base_sha256=absent\n" in planned.record().plan_text
    planned.store.save_plan(planned.record().model_copy(update={"record_version": 3, "dependency_bound": None, "dependency_receipt": None}))
    result = planned.apply(record_version=None)
    assert result.stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED" and not (root / "pkg" / "b.py").exists()


@pytest.mark.parametrize(
    "damage",
    [
        lambda m: m.pop("record_version"),
        lambda m: m.update(record_version="4x"),
        lambda m: m.update(record_version="04"),
        lambda m: m.update(record_version="\u00b2"),  # Codex CP2 7: a digit that is not ASCII reads as 0, never raises
        lambda m: m.update(record_version="4" * 5000),  # CP2 Fable 5: an overlong number reads as 0, never raises
        lambda m: m.pop("dependency_bound"),
        lambda m: m.update(dependency_bound="yes"),
    ],
)
def test_a_dependency_era_mapping_with_a_missing_or_malformed_version_or_flag_reads_as_version_0(
    online: World, root: Path, damage: Any
) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    mapping = _record_to_mapping(planned.record())
    damage(mapping)
    record = _record_from_mapping(mapping)
    assert record.record_version == 0
    planned.store.save_plan(record)
    assert planned.apply().stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and not planned.written()


def test_a_stored_record_whose_plan_text_is_not_the_approved_text_never_applies(online: World, root: Path) -> None:
    """Codex CP2 4: the approved hash names the text that executes, not only the key the record is stored under."""
    planned = _Planned(online, root, [PLAN], task="Set VALUE in pkg/a.py")
    planned.store.save_plan(planned.record().model_copy(update={"plan_text": planned.record().plan_text.replace("VALUE = 2", "VALUE = 3")}))
    result = planned.apply()
    assert result.stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED" and not (root / "pkg" / "b.py").exists()


@pytest.mark.parametrize("strip", [True, False], ids=["stripped", "intact"])
def test_the_golden_harness_carries_the_plan_era_so_a_stripped_record_never_reads_as_legacy(root: Path, strip: bool) -> None:
    """Codex CP2 3: the alternate approval caller carries the plan's record version and receipt, as the ACP host does."""
    from optimus.agent.golden import AgentGoldenTaskHarness
    from optimus.golden.tasks import GoldenTask

    store = InMemoryAgentStateStore()
    runner = AgentRunner(gateway_client=mt._Gateway([PLAN]), model="m", state_store=store)

    class _Stripping:
        def run(self, request: Any, **kwargs: Any) -> Any:
            if request.approval.approved and strip:
                for key, record in list(store._plans.items()):  # noqa: SLF001 - fields lost between planning and approval
                    store._plans[key] = record.model_copy(
                        update={"record_version": 1, "dependency_bound": None, "dependency_receipt": None}
                    )  # noqa: SLF001
            return runner.run(request, **kwargs)

    task = GoldenTask(
        task_id="t",
        description="Set VALUE in pkg/a.py",
        expected_mode="agent",
        expected_tools=("write_file",),
        max_cost_usd=Decimal("1"),
        expected_final_state="completed",
        mutation_expected=True,
        release_gate=False,
    )
    AgentGoldenTaskHarness(runner=_Stripping(), workspace_root=root).run(task)  # type: ignore[arg-type]
    new = root / "pkg" / "b.py"
    assert (new.is_file() and new.read_text(encoding="utf-8") == "VALUE = 2\n") is not strip


def test_chat_shows_the_host_notices_whatever_the_answer_says(online: World, root: Path) -> None:
    planned = _Planned(online, root, ["DEPS: advisories", "Nothing to worry about."], task="Any advisories?", mode=ExecutionMode.CHAT)
    answer = planned.result.output_text
    assert answer.startswith("Nothing to worry about.\n\n")
    notes = planned.turn.dependencies.notices()
    assert notes and answer.endswith("\n".join(notes))
    assert [call.tool_name for call in planned.result.tool_calls] == ["index_deps"]


def test_a_deps_line_over_its_byte_limit_is_not_a_tool_request() -> None:
    from optimus.agent.directives import MAX_DEPS_LINE_BYTES, parse_index_tool_reply

    fits = "DEPS: lookup org.x:" + "a" * (MAX_DEPS_LINE_BYTES - len("DEPS: lookup org.x:"))
    assert parse_index_tool_reply(fits) is not None
    assert parse_index_tool_reply(fits + "a") is None
    assert parse_index_tool_reply("LIST .\n" + fits + "a") is None  # the whole reply stops being a request


def test_without_the_surface_neither_prompt_offers_deps(root: Path) -> None:
    turn = mt._session(root, mt._Storage()).turn()
    for mode in (ExecutionMode.CHAT, ExecutionMode.AGENT):
        gateway = mt._Gateway(["REFUSE: no"] if mode is ExecutionMode.AGENT else ["Fine."])
        request = AgentRunRequest(run_id="run-1", session_id="s", task="Which dependencies?", execution_mode=mode, workspace_root=root)
        AgentRunner(gateway_client=gateway, model="m").run(request, context_packer=mt._Packer(turn))
        assert "DEPS: " not in gateway.inputs[0]


def test_a_bound_plan_leaves_a_trace_row_with_its_expiry_and_its_evidence_limit(online: World, root: Path, tmp_path: Path) -> None:
    """Plan 12.17 Task 6: the agent-run suite releases A2's late approval inside the stored plan's and the evidence's lifetimes."""
    from optimus.acp.debug_trace import configure_debug_trace
    from optimus.context.dependency_turn import receipt_valid_until

    log = tmp_path / "trace.ndjson"
    configure_debug_trace(enabled=True, log_path=log)
    try:
        planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    finally:
        configure_debug_trace(enabled=False)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    bound = [row["data"] for row in rows if row["message"] == "dependency.plan_bound"]
    record = planned.record()
    assert bound == [
        {
            "plan_hash": record.plan_hash,
            "receipt_id": planned.result.dependency_receipt_id,
            "plan_expires_at_ms": record.expires_at_ms,
            "evidence_valid_until": receipt_valid_until(record.dependency_receipt),
        }
    ]


def test_a_check_that_runs_out_of_time_is_not_called_a_change(online: World, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    planned = _Planned(online, root, ["DEPS: why org.x:a", PLAN])
    monkeypatch.setattr("optimus.context.dependency_service.VERIFY_SECONDS", 0.0)
    result = planned.apply()
    assert "could not be checked in time (dependency.check_timed_out), so nothing was changed" in result.output_text
    assert result.stop_reason == "DEPENDENCY_EVIDENCE_CHANGED" and not planned.written()


def test_an_edit_approved_without_a_destination_must_be_replanned(online: World, root: Path) -> None:
    read = "OBSERVE: the file\nREAD: pkg/a.py#bytes=0:10\n"
    edit = "EDIT pkg/a.py\n<<<<<<< OLD\nVALUE = 1\n======= NEW\nVALUE = 2\n>>>>>>> END\n"
    planned = _Planned(online, root, [read, edit], task="Set VALUE in pkg/a.py")
    current = planned.record()
    assert " base_sha256=" in current.plan_text
    planned.store.save_plan(
        current.model_copy(update={"record_version": 3, "dependency_bound": None, "dependency_receipt": None, "resolved_destination": None})
    )
    assert planned.apply(record_version=None).stop_reason == "PLAN_NOT_FOUND_OR_EXPIRED"
    assert (root / "pkg" / "a.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    planned.store.save_plan(current)
    assert planned.apply().status is AgentRunStatus.COMPLETED
    assert (root / "pkg" / "a.py").read_text(encoding="utf-8") == "VALUE = 2\n"


def test_a_plan_that_only_asks_for_a_native_check_is_offered_with_its_binding(online: World, root: Path) -> None:
    """Plan 12.18 Task 7: after a DEPS answer the model may propose the recipe alone; the host binds it before the person sees it."""
    planned = _Planned(online, root, ["DEPS: why org.x:a", "TEST recipe maven-tree module=.\n"], native=_Bound())
    assert planned.result.status is AgentRunStatus.AWAITING_APPROVAL, planned.result.output_text
    line, facts = planned.result.output_text.splitlines()[-2:]
    assert line == f"TEST recipe maven-tree module=. binding={'e' * 64}" and facts == "Native check: Maven, offline"
    assert "TEST recipe maven-tree module=<folder or .>" in planned.gateway.inputs[0]


class _Bound:
    def bind(self, recipe: Any, *, planned: Any, check: Any) -> tuple[str, str]:
        assert planned == {}
        return "e" * 64, "Maven, offline"
