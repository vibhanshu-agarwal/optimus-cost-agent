"""Plan 12.17 Task 4: one turn's dependency evidence through the real service, client and Gateway handler over loopback (controls
A1's automatic section and `DEPS:` grammar, A2's latch, receipt and offline verifier, D1 and O1)."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from context_engine.dependency_evidence import load_support
from optimus.context.dependency_service import DependencyService, project_reader, workspace_reader
from optimus.context.dependency_turn import (
    SECTION_FOOTER,
    SECTION_HEADER,
    SECTION_MAX_BYTES,
    SECTION_MAX_TOKENS,
    DependencyTurn,
    bind_dependency_digest,
    parse_operation,
    receipt_id,
    verify_receipt,
    wants_dependencies,
)
from optimus.guardrails.file_policy import FilePolicy
from optimus.guardrails.permissions import ExecutionMode
from optimus_gateway import dependency_routes as dr
from tests.unit.context.test_dependency_service import (
    APP,
    GRADLE_FILES,
    PROJECT,
    PYPI_FILES,
    TODAY,
    UV_FILES,
    UV_LINUX,
    World,
    controls,
    dep,
    impact_world,
    pom,
    pypi_lookup_world,
    workspace,
    world,
)
from tests.unit.optimus_gateway.test_dependency_routes import NOW_MS

NOW = datetime.fromtimestamp(NOW_MS / 1000, tz=UTC)  # the fixture Gateway's wall clock: every observation carries it
CONTEXT = "c" * 64


@pytest.fixture
def online() -> Iterator[World]:
    yield from world(controls())


@pytest.fixture
def with_jars() -> Iterator[World]:
    yield from impact_world()


def service(world: World, root: Path, native: Any = None) -> DependencyService:
    support = load_support((Path(dr.__file__).parent / "dependency_sources" / "spring_support.json").read_bytes())
    policy = FilePolicy(root)
    return DependencyService(client=world.client, policy=policy, support=support, today=lambda: TODAY, now=lambda: NOW, native=native)


def tokens(text: str) -> int:
    return len(text) // 4


@pytest.mark.parametrize(
    ("prompt", "wanted"),
    [
        ("Which dependencies does the app module have?", True),
        ("Is Spring Boot 4 supported by the cloud BOM?", True),
        ("Are there CVEs in the pom?", True),
        ("deps of this module", True),
        ("How does dependency injection work in this service?", False),
        ("Refactor the injected repository", False),
        ("Rename the helper in pkg/a.py", False),
        ("Find the CI artifacts from the last build", False),  # Codex CP2 8: "artifacts" alone is not a dependency question
        ("List the starters in the onboarding doc", False),
        ("Upgrade the Spring starters", True),
        ("Which artifacts does this library pull in?", True),
        ("Why does this project depend on dev.firgrove.sample:needle?", True),  # #865, the acpx-m5a-4 question
        ("Which modules depends on spring-web?", True),
        ("Does the controller depend on an injected service?", False),  # #865: injection still wins
        ("This class depends on dependency injection", False),
    ],
)
def test_only_an_explicit_dependency_question_asks_for_metadata(prompt: str, wanted: bool) -> None:
    assert wants_dependencies(prompt) is wanted


def test_a_question_without_dependency_intent_opens_no_run_and_sends_nothing(online: World, tmp_path: Path) -> None:
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    turn.prepare("How does dependency injection work here?")
    assert not turn.started and online.sent() == []
    assert turn.fit_section(tokens, 10_000) == 0 and turn.section_text == ""
    assert turn.why_facts()["omitted"] == ("automatic: no_dependency_intent",)


def test_the_automatic_section_fits_its_caps_once_and_a_tight_allowance_leaves_it_out(online: World, tmp_path: Path) -> None:
    svc = service(online, workspace(tmp_path))
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    turn.prepare("Which dependencies does the app have?")
    charged = turn.fit_section(tokens, 100_000)
    assert 0 < charged <= SECTION_MAX_TOKENS and charged == tokens(turn.section_text)
    assert len(turn.section_text.encode("utf-8")) <= SECTION_MAX_BYTES
    # Codex CP2 8: the section is measured and charged with its frame, exactly as the prompt carries it
    assert turn.section_text.startswith(SECTION_HEADER) and turn.section_text.rstrip().endswith(SECTION_FOOTER)
    assert "dep org.x:a:1 [compile]" in turn.section_text
    sent = len(online.sent())
    assert turn.fit_section(tokens, 100_000) == charged and len(online.sent()) == sent  # rendered once, charged once
    tight = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    tight.prepare("Which dependencies does the app have?")
    assert tight.fit_section(tokens, 0) == 0 and tight.section_text == ""
    assert "automatic: section_does_not_fit" in tight.why_facts()["omitted"]


def test_deps_lines_return_typed_blocks_and_a_refused_line_sends_nothing(online: World, tmp_path: Path) -> None:
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    text, lookup = turn.run("lookup org.x:a")
    # a lookup binds the workspace files that decided which names are local (CP2 Fable review of 4a3a9bb, 2)
    # and the Gradle settings and build files, which name Gradle projects (Plan 12.18 Task 2)
    names = {"pom.xml", "settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts"}
    assert lookup is not None and lookup.operation == "lookup" and set(lookup.inputs) == names and lookup.text == text
    _, why = turn.run("why org.x:a")
    # a module block also binds the Gradle build paths that made it a Maven module (Plan 12.18 Task 2)
    assert why is not None and why.phase == "explicit" and why.module == "com.acme:app:1"
    assert set(why.inputs) == names | {"pyproject.toml", "uv.lock"}  # and a uv project's files (Plan 12.18 Task 3)
    sent = len(online.sent())
    for argument in ("install org.x:a", "lookup ../etc/passwd", "why org.x:a extra", "diff org.x:a", "why org.x:a prerelease",
                     "lookup org.x:a module=app", "lookup " + "g" * 121 + ":a", "diff org.x:a " + "1" * 49):  # fmt: skip
        refused, block = turn.run(argument)
        assert refused.startswith("Refused: ") and block is None, argument
    assert len(online.sent()) == sent


def test_the_receipt_holds_only_dispatched_blocks_and_is_verified_offline(online: World, tmp_path: Path) -> None:
    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, why = turn.run("why org.x:a")
    _, lookup = turn.run("lookup org.x:b")  # produced, never sent to a model
    assert why is not None and lookup is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    bound, receipt, rid, final = turn.seal(CONTEXT)
    assert bound and receipt is not None and rid == receipt_id(receipt)
    assert final == bind_dependency_digest(CONTEXT, rid) and final != CONTEXT
    data = json.loads(receipt)
    assert set(data["blocks"]) == {why.digest} and data["dispatches"] == [{"round": 1, "attempt": 1, "blocks": [why.digest]}]
    assert data["blocks"][why.digest]["text_sha256"] == hashlib.sha256(why.text.encode("utf-8")).hexdigest()  # Codex CP2 re-review 1
    assert data["policy"] == svc.policy_digest
    sent = len(online.sent())
    turn.cancel()
    assert svc.verify(receipt) is None and len(online.sent()) == sent  # after the run ended, with no Gateway call
    (root / "pom.xml").write_bytes(pom("com.acme:app:1", deps=dep("org.x:a:2")))
    assert svc.verify(receipt) == "dependency.input_changed"


def test_a_gradle_build_added_after_a_maven_block_needs_fresh_planning(online: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 2: the ecosystem decision is bound, so a module that became ambiguous is never approved as Maven."""
    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, why = turn.run("why org.x:a")
    assert why is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None and svc.verify(receipt) is None
    (root / "build.gradle").write_bytes(b"dependencies {}\n")
    assert svc.verify(receipt) == "dependency.input_changed"


def test_a_uv_project_added_after_a_maven_block_needs_fresh_planning(online: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 3: a module that became ambiguous with a uv project is never approved as Maven."""
    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, why = turn.run("why org.x:a")
    assert why is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None and svc.verify(receipt) is None
    (root / "pyproject.toml").write_bytes(b"[project]\nname = 'x'\n")
    (root / "uv.lock").write_bytes(b"version = 1\n")
    assert svc.verify(receipt) == "dependency.input_changed"


def test_a_deps_line_selects_the_gradle_module_and_binds_its_files(online: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 2: `module=gradle:.` passes the shared grammar; its block binds the build, catalog and lock."""
    turn = service(online, workspace(tmp_path, {**GRADLE_FILES, "pom.xml": APP})).turn(session_id="s", mode=ExecutionMode.AGENT)
    text, ambiguous = turn.run("inventory")
    assert ambiguous is not None and "ecosystem_ambiguous" in text and "gradle:." in text
    text, block = turn.run("inventory module=gradle:.")
    assert block is not None and "[basis: lock]" in text and "[basis: native-only]" in text
    for path in ("build.gradle", "gradle/libs.versions.toml", "gradle.lockfile"):
        assert block.inputs[path] == hashlib.sha256(GRADLE_FILES[path]).hexdigest()
    assert block.module is None and block.models == {}  # no Maven estimate stands behind a Gradle block
    _, why = turn.run("why org.x:a module=gradle:.")
    assert why is not None and why.text.startswith("deps.why: failed")
    assert online.sent() == []


def test_an_input_no_dispatched_block_read_never_refuses(online: World, tmp_path: Path) -> None:
    """The automatic section was left out, so a change to the build file it would have read does not need fresh planning."""
    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    turn.prepare("Which dependencies does the app have?")
    assert turn.fit_section(tokens, 0) == 0
    _, lookup = turn.run("lookup org.x:a")
    assert lookup is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[lookup])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None
    (root / "notes").mkdir()
    (root / "notes" / "pom.xml").write_bytes(pom("com.acme:notes:1"))  # no module, no parent: no block read it
    assert svc.verify(receipt) is None
    (root / "pom.xml").write_bytes(pom("com.acme:app:1"))  # the lookup's name inventory read this one
    assert svc.verify(receipt) == "dependency.input_changed"


def test_evidence_past_its_validity_limit_or_under_another_policy_needs_fresh_planning(online: World, tmp_path: Path) -> None:
    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, advisories = turn.run("advisories")
    assert advisories is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[advisories])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None
    limits = {s["valid_until"] for b in json.loads(receipt)["blocks"].values() for s in b["sources"]}
    assert limits == {(NOW + timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")}  # OSV's ceiling from when it was observed
    read = workspace_reader(FilePolicy(root))
    check = lambda now, policy=svc.policy_digest: verify_receipt(receipt, read=read, policy_digest=policy, now=lambda: now)  # noqa: E731
    assert check(NOW + timedelta(hours=5)) is None
    assert check(NOW + timedelta(hours=6)) == "dependency.evidence_expired"
    assert check(NOW, "0" * 64) == "dependency.policy_changed"


def test_each_source_is_limited_from_its_own_observation_and_stale_or_undated_evidence_has_no_limit() -> None:
    """A stale citation already says it is not current, so it backs no current claim and never expires a plan; an immutable
    release has no observation time and none either."""
    from context_engine.dependency_evidence import Citation, central_citation
    from context_engine.maven_model import coordinate
    from optimus.context.dependency_turn import _source

    observed = "2027-01-15T08:00:00.000Z"
    limits = {
        label: _source(Citation(label, "https://x.test", observed))["valid_until"]
        for label in ("OSV", "Initializr", "Central", "official snapshot")
    }
    assert limits == {
        "OSV": "2027-01-15T14:00:00Z",
        "Initializr": "2027-01-16T08:00:00Z",
        "Central": "2027-01-16T08:00:00Z",
        "official snapshot": "2027-02-14T08:00:00Z",
    }
    assert _source(Citation("OSV", "https://x.test", observed, stale=True))["valid_until"] is None
    assert _source(Citation("Central", "https://x.test/g/a/1", "", immutable=True))["valid_until"] is None
    # the service cites a verified release POM through central_citation with no observation time: it must stay undated
    release = central_citation(coordinate("org.x", "a", "1"), "")
    assert release.immutable and _source(release)["valid_until"] is None
    # Codex CP2 5: a current support claim stops at its stated end when that comes before its observation ceiling
    ending = Citation("official snapshot", "https://x.test", observed, expires_utc="2027-01-20T00:00:00Z")
    assert _source(ending)["valid_until"] == "2027-01-20T00:00:00Z"
    assert _source(Citation("official snapshot", "https://x.test", observed, expires_utc="never"))["valid_until"] == "1970-01-01T00:00:00Z"
    # CP2 (Fable 1): a refreshable source that cannot say when it was observed cannot show it is current
    for unreadable in ("", "yesterday"):
        assert _source(Citation("Central", "https://x.test/g/a", unreadable))["valid_until"] == "1970-01-01T00:00:00Z"
        assert _source(Citation("OSV", "https://x.test", unreadable))["valid_until"] == "1970-01-01T00:00:00Z"


def test_an_all_clear_advisory_answer_is_cited_with_its_time_so_it_expires() -> None:
    """CP2 (Fable 1): a plan that rests on "no advisory matched" must expire like one that rests on a match."""
    from context_engine.dependency_evidence import OSV_QUERY, AdvisoryCoverage, AdvisoryOutcome, advisories_result

    observed = "2027-01-15T08:00:00.000Z"
    coverage = AdvisoryCoverage(
        (AdvisoryOutcome("g:a:1", "no_match", observed_utc=observed), AdvisoryOutcome("g:b:1", "no_match", observed_utc=observed))
    )
    result = advisories_result(coverage)
    assert result.status == "ok" and [(c.label, c.source, c.observed_utc) for c in result.citations] == [("OSV", OSV_QUERY, observed)]
    turn = DependencyTurn(start=lambda _stop: "dependency.disabled", policy_digest="p")
    from types import SimpleNamespace

    session = SimpleNamespace(selection_reads={}, estimate=lambda selector, phase: None)
    turn.dispatched(planning_round=1, attempt=1, blocks=[turn._block("x", result, session, "explicit", None)])  # noqa: SLF001
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None
    check = lambda now: verify_receipt(receipt, read=lambda path: b"", policy_digest="p", now=lambda: now)  # noqa: E731
    assert check(NOW + timedelta(hours=5)) is None and check(NOW + timedelta(hours=6)) == "dependency.evidence_expired"
    assert "Dependency evidence: OSV observed 2027-01-15T08:00:00.000Z." in turn.notices()


def test_an_unusable_module_pom_is_bound_by_its_content_so_an_unchanged_workspace_verifies(online: World, tmp_path: Path) -> None:
    """CP2 (Fable 2): a module POM that was read but could not be parsed no longer makes every bound plan refuse."""
    files = {
        "pom.xml": pom("com.acme:parent:1", packaging="pom", modules="<module>app</module><module>broken</module>"),
        "app/pom.xml": pom("com.acme:app:1", parent="com.acme:parent:1", deps=dep("org.x:a:1")),
        "broken/pom.xml": b"<project>not a pom",
    }
    root = workspace(tmp_path, files)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, why = turn.run("why org.x:a module=app")
    assert why is not None and why.inputs.get("broken/pom.xml", "").isalnum(), why.inputs
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None and svc.verify(receipt) is None
    (root / "broken" / "pom.xml").write_bytes(b"<project>still not a pom")
    assert svc.verify(receipt) == "dependency.input_changed"


class _FaultySession:
    def __init__(self, fault: Exception | None) -> None:
        self.fault = fault

    def inventory(self, *, phase: str) -> object:
        from context_engine.dependency_evidence import failed

        if self.fault is not None:
            raise self.fault
        return failed("inventory", "root_missing")


def _faulty_start(_stop: object) -> object:
    raise OSError("run could not start")


@pytest.mark.parametrize(
    ("fault", "reason"), [(None, "root_missing"), (RuntimeError("boom"), "fault:RuntimeError"), ("start", "fault:OSError")]
)
def test_a_failed_or_faulting_automatic_inventory_is_left_out_and_binds_nothing(fault: Any, reason: str) -> None:
    """CP2 (Fable 4; Codex 8 for a fault while the run starts): no Maven root, or a fault, puts nothing in the prompt, binds
    nothing and never fails the turn."""
    start = _faulty_start if fault == "start" else (lambda _stop: _FaultySession(fault))
    turn = DependencyTurn(start=start, policy_digest="p")
    turn.prepare("Which dependencies does this need?")
    assert turn.fit_section(tokens, 10_000) == 0 and turn.section_text == ""
    turn.dispatched(planning_round=1, attempt=1, blocks=[])
    assert not turn.bound and ("automatic: " + reason) in turn.why_facts()["omitted"]


@pytest.mark.parametrize(
    "damage",
    [
        lambda r: r[:-1],
        lambda r: json.dumps({**json.loads(r), "schema": "other/1"}),
        lambda r: json.dumps({**json.loads(r), "dispatches": []}),
        lambda r: json.dumps({**json.loads(r), "dispatches": [{"blocks": ["f" * 64]}]}),
        lambda r: json.dumps({**json.loads(r), "blocks": []}),
        lambda r: json.dumps({**json.loads(r), "blocks": {d: {} for d in json.loads(r)["blocks"]}}),
        # Codex CP2 re-review 1: an entry edited after it was bound no longer matches its key
        lambda r: json.dumps({**json.loads(r), "blocks": {d: {**e, "inputs": {}} for d, e in json.loads(r)["blocks"].items()}}),
    ],
)
def test_a_damaged_receipt_needs_fresh_planning(damage: Any, online: World, tmp_path: Path) -> None:
    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, why = turn.run("why org.x:a")
    assert why is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None
    assert verify_receipt(damage(receipt), read=workspace_reader(FilePolicy(root)), policy_digest=svc.policy_digest, now=lambda: NOW) == (
        "dependency.receipt_invalid"
    )


def test_two_scans_that_disagree_on_a_file_bind_a_value_no_read_matches(online: World, tmp_path: Path) -> None:
    """Codex CP2 second re-review 2: a selection read never overwrites a differing name-inventory read of the same file."""
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    _, first = turn.run("why org.x:a")
    assert first is not None and first.inputs["pom.xml"].startswith("reason:") is False
    turn._session.name_reads = {"pom.xml": "0" * 64}  # the inventory saw other bytes than the selection
    _, second = turn.run("why org.x:b")
    assert second is not None and second.inputs["pom.xml"] == "reason:conflicting_reads"


def test_identical_results_from_different_inputs_are_two_receipt_entries(online: World, tmp_path: Path) -> None:
    """Codex CP2 1: a block's receipt identity covers what it was computed from, not only its text, so a second module's inputs
    are never dropped because its result rendered the same. Codex 7: the receipt states the scope and profiles."""
    import dataclasses

    root = workspace(tmp_path)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    _, why = turn.run("why org.x:a")
    assert why is not None
    twin = dataclasses.replace(why, selector="b", inputs={**why.inputs, "b/parent/pom.xml": "0" * 64})
    assert twin.text == why.text and twin.digest != why.digest
    turn.dispatched(planning_round=1, attempt=1, blocks=[why, twin])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None
    blocks = json.loads(receipt)["blocks"]
    assert len(blocks) == 2 and {entry["scope"] for entry in blocks.values()} == {"runtime"}
    assert all(entry["profiles"] == [] for entry in blocks.values())
    read = workspace_reader(FilePolicy(root))
    assert verify_receipt(receipt, read=read, policy_digest=svc.policy_digest, now=lambda: NOW) == "dependency.input_changed"  # the twin's


class _Unrecordable:
    @property
    def digest(self) -> str:
        raise RuntimeError("producer fault")


class _Unserializable:
    digest = "e" * 64

    def receipt_entry(self) -> dict[str, Any]:
        raise RuntimeError("producer fault")


@pytest.mark.parametrize("block", [_Unrecordable(), _Unserializable()])
def test_the_latch_holds_when_the_receipt_cannot_be_produced(block: Any) -> None:
    turn = DependencyTurn(start=lambda _stop: "dependency.disabled", policy_digest="p")
    turn.dispatched(planning_round=1, attempt=1, blocks=[block])
    assert turn.bound
    assert turn.seal(CONTEXT) == (True, None, None, CONTEXT)  # bound, no receipt: application refuses on the missing receipt


def test_nothing_sent_leaves_the_turn_unbound() -> None:
    turn = DependencyTurn(start=lambda _stop: "dependency.disabled", policy_digest="p")
    turn.dispatched(planning_round=1, attempt=1, blocks=[])
    assert turn.seal(CONTEXT) == (False, None, None, CONTEXT)
    assert turn.run("lookup org.x:a") == ("Refused: dependency.disabled", None)


def test_notices_carry_the_fixed_labels_dates_and_coverage_of_what_was_sent(online: World, tmp_path: Path) -> None:
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    _, advisories = turn.run("advisories")
    _, unsent = turn.run("lookup org.x:b")
    assert advisories is not None and advisories.notice is not None and unsent is not None
    assert turn.notices() == ()  # nothing was sent yet
    turn.dispatched(planning_round=1, attempt=1, blocks=[advisories])
    notes = turn.notices()
    assert advisories.notice in notes
    assert "Dependency evidence: OSV observed 2027-01-15T08:00:00.000Z." in notes
    facts = turn.why_facts()
    assert facts["bound"] and facts["dispatches"] == 1 and len(facts["sent"]) == 1
    assert facts["sent"][0].startswith(f"advisories {advisories.digest[:12]} rows ") and "org.x" not in facts["sent"][0]


def test_after_cancel_no_operation_starts(online: World, tmp_path: Path) -> None:
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    turn.cancel()
    assert turn.run("lookup org.x:a") == ("Refused: dependency.turn_closed", None)
    assert online.sent() == []


def test_why_shows_what_dependency_evidence_was_sent_and_left_out_body_free(online: World, tmp_path: Path) -> None:
    from tests.unit.context.test_context_why import _raw, _snapshot

    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    turn.prepare("Rename the helper")
    _, why = turn.run("why org.x:a")
    assert why is not None
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    text = _raw(_snapshot(dependencies=turn.why_facts()))
    assert "**Dependency evidence**" in text and f"why {why.digest[:12]} rows " in text and "sent in 1 model request(s)" in text
    assert "left out: automatic: no\\_dependency\\_intent" in text  # escaped as every /why value is
    assert "org.x:a:1" not in text and "**Dependency evidence**" not in _raw(_snapshot())


async def test_an_agent_plan_on_dependency_evidence_is_followed_by_the_host_notice() -> None:
    from types import SimpleNamespace

    from optimus.acp.spec import AcpDuplexAdapter
    from optimus.agent.models import AgentRunResult, AgentRunStatus
    from tests.unit.acp.test_history_references import _Outbound

    async def emit(mode: ExecutionMode, status: AgentRunStatus, notes: tuple[str, ...]) -> list[str]:
        adapter = SimpleNamespace(_outbound=_Outbound(False))
        turn = SimpleNamespace(
            session_id="s",
            execution_mode=mode,
            dependencies=SimpleNamespace(notices=lambda: notes),
            turn_control=SimpleNamespace(transport_abandoned=lambda: False),
        )
        await AcpDuplexAdapter._emit_dependency_notice(adapter, turn, AgentRunResult.model_construct(status=status))  # type: ignore[arg-type]
        return adapter._outbound.sent

    notes = ("Dependency evidence: OSV observed 2027-01-15T08:00:00.000Z.", "Advisories (OSV): 1 matched")
    [sent] = await emit(ExecutionMode.AGENT, AgentRunStatus.AWAITING_APPROVAL, notes)
    assert json.loads(sent)["update"]["content"]["text"].startswith("\n".join(notes))
    assert await emit(ExecutionMode.CHAT, AgentRunStatus.COMPLETED, notes) == []  # Chat carries them in its answer
    assert await emit(ExecutionMode.AGENT, AgentRunStatus.FAILED, notes) == []
    assert await emit(ExecutionMode.AGENT, AgentRunStatus.COMPLETED, ()) == []


def test_the_run_dispatch_and_receipt_check_leave_body_free_trace_rows(online: World, tmp_path: Path) -> None:
    """Plan 12.17 Task 6: the agent-run suite times A2's late approval from these rows, joined by run id and receipt id."""
    from optimus.acp.debug_trace import configure_debug_trace
    from optimus.context.dependency_turn import receipt_valid_until

    log = tmp_path / "trace.ndjson"
    root = workspace(tmp_path)
    svc = service(online, root)
    configure_debug_trace(enabled=True, log_path=log)
    try:
        turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
        _, why = turn.run("why org.x:a")
        assert why is not None
        turn.dispatched(planning_round=1, attempt=2, blocks=[why])
        _, receipt, rid, _ = turn.seal(CONTEXT)
        assert receipt is not None and svc.verify(receipt) is None
        (root / "pom.xml").write_bytes(pom("com.acme:app:1", deps=dep("org.x:a:2")))
        assert svc.verify(receipt) == "dependency.input_changed"
    finally:
        configure_debug_trace(enabled=False)
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    mine = [(row["message"], row["data"]) for row in rows if row["message"].startswith("dependency.")]
    assert [message for message, _ in mine] == [
        "dependency.run_opened",
        "dependency.dispatch",
        "dependency.receipt_checked",
        "dependency.receipt_checked",
    ]
    opened, dispatch, ok, changed = (data for _, data in mine)
    assert opened["run_id"] == turn._session.run.run_id and dispatch["run_id"] == opened["run_id"]
    assert NOW_MS < opened["deadline_ms"] <= NOW_MS + 3_590_000  # the signed run deadline on the Gateway's wall clock
    assert dispatch == {"run_id": opened["run_id"], "round": 1, "attempt": 2, "blocks": [why.digest]}
    assert ok == {"receipt_id": rid, "reason": None} and changed == {"receipt_id": rid, "reason": "dependency.input_changed"}
    assert receipt_valid_until(receipt) == min(
        (s["valid_until"] for s in json.loads(receipt)["blocks"][why.digest]["sources"] if s["valid_until"] is not None), default=None
    )


def test_a_deps_line_selects_a_uv_project_and_binds_its_files(online: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 3: `module=uv:.,...` passes the shared grammar, Python names use the `pypi` group, and the block binds
    the project and its lock, so a changed lock needs fresh planning."""
    from tests.unit.context.test_dependency_service import UV_FILES, UV_LINUX

    root = workspace(tmp_path, UV_FILES)
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    text, why = turn.run(f"why pypi:urllib3 module={UV_LINUX}")
    assert why is not None and "requests 2.32.3 > urllib3 2.2.2 [basis: lock]" in text
    assert why.inputs["uv.lock"] == hashlib.sha256(UV_FILES["uv.lock"]).hexdigest() and why.module is None
    turn.dispatched(planning_round=1, attempt=1, blocks=[why])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None and svc.verify(receipt) is None
    (root / "uv.lock").write_bytes(UV_FILES["uv.lock"].replace(b"2.2.2", b"2.2.3"))
    assert svc.verify(receipt) == "dependency.input_changed"
    assert online.sent() == []


class _HeldRun:
    def __init__(self) -> None:
        self.stopped = threading.Event()
        self.cancelled = threading.Event()

    def stop(self) -> None:
        self.stopped.set()

    def cancel(self) -> None:
        self.cancelled.set()


def test_a_cancel_during_the_turns_open_returns_at_once_and_the_late_open_is_withdrawn() -> None:
    """#859: the stop flag is published outside the open, `start` reads it, and a run that opens after the cancel is stopped
    and cancelled at the Gateway off the caller's thread."""
    entered, release = threading.Event(), threading.Event()
    seen: list[bool] = []
    run = _HeldRun()

    def start(stop_requested: Callable[[], bool]) -> Any:
        entered.set()
        release.wait(5)  # the attestation and open, in flight
        seen.append(stop_requested())
        return SimpleNamespace(run=run)

    turn = DependencyTurn(start=start, policy_digest="p")
    opening = threading.Thread(target=turn.prepare, args=("Which dependencies does this need?",))
    opening.start()
    assert entered.wait(5)
    began = time.monotonic()
    turn.cancel()  # on the event loop in production: it must not wait for the open
    assert time.monotonic() - began < 0.5 and opening.is_alive()
    release.set()
    opening.join(5)
    assert seen == [True]  # the open's own last checks see the cancel
    assert run.stopped.wait(5) and run.cancelled.wait(5)
    assert not turn.started and "automatic: dependency.turn_closed" in turn.why_facts()["omitted"]


def test_the_turns_stop_flag_reaches_the_real_open(online: World, tmp_path: Path) -> None:
    """#859: `DependencyService.turn` passes the flag into `open_run`, whose last checks refuse before the open is sent."""
    turn = service(online, workspace(tmp_path)).turn(session_id="s", mode=ExecutionMode.AGENT)
    factory, posts = online.client._post_factory, []

    def recording(settings: Any, **options: Any) -> Any:
        post = factory(settings, **options)

        def sent(raw: bytes, **kwargs: Any) -> Any:
            posts.append(options.get("path"))  # every Gateway post sent: the attestation, then the signed open
            return post(raw, **kwargs)

        return sent

    online.client._post_factory = recording  # type: ignore[method-assign]
    stopped = turn._start(lambda: True)
    assert isinstance(stopped, str) and stopped.startswith("dependency.")
    assert posts == [] and online.sent() == []  # refused before the attestation's transport (Fable CP1 minor 10)
    assert not isinstance(turn._start(lambda: False), str)  # the same start opens when nothing asked it to stop


@pytest.mark.parametrize("changed", ["uv.lock", "pyproject.toml"])
def test_a_python_lookup_binds_the_project_and_lock_that_admitted_it(tmp_path: Path, changed: str) -> None:
    """Codex CP1 review major 1: `DEPS: lookup pypi:<name>` is admitted by the root lock, so an approval checks it again."""
    from tests.unit.optimus_gateway.test_dependency_routes import pypi_file, pypi_page

    for live in pypi_lookup_world(pypi_page(**{"2_32_3": [pypi_file()]})):
        root = workspace(tmp_path, PYPI_FILES)
        svc = service(live, root)
        turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
        text, block = turn.run("lookup pypi:requests")
        assert block is not None and "latest stable 2.32.3" in text
        assert block.inputs["uv.lock"] == hashlib.sha256(PYPI_FILES["uv.lock"]).hexdigest() and "pyproject.toml" in block.inputs
        turn.dispatched(planning_round=1, attempt=1, blocks=[block])
        _, receipt = turn.binding()
        assert receipt is not None and svc.verify(receipt) is None
        (root / changed).write_bytes(PYPI_FILES[changed] + b"\n")
        assert svc.verify(receipt) == "dependency.input_changed"


def test_a_diff_of_two_uv_locks_binds_both_projections(online: World, tmp_path: Path) -> None:
    """Codex CP1 review major 5: the request form names two uv modules and no coordinate, and the receipt binds both inputs."""
    root = workspace(tmp_path, {**UV_FILES, **{f"next/{name}": data for name, data in UV_FILES.items()}})
    svc = service(online, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    text, block = turn.run(f"diff module={UV_LINUX} module=uv:next,python=3.12.4,platform=win32")
    assert block is not None and "added colorama==0.4.6" in text
    assert {"uv.lock", "pyproject.toml", "next/uv.lock", "next/pyproject.toml"} <= set(block.inputs)
    turn.dispatched(planning_round=1, attempt=1, blocks=[block])
    _, receipt = turn.binding()
    assert receipt is not None and svc.verify(receipt) is None
    (root / "next" / "uv.lock").write_bytes(b"version = 1\n")
    assert svc.verify(receipt) == "dependency.input_changed"
    for argument in (
        "diff module=uv:.",  # one lock is no comparison
        "diff module=uv:. module=maven:.",
        "diff module=uv:. module=uv:a module=uv:b",
        "diff org.x:a 2 module=uv:. module=uv:a",
        "why org.x:a module=uv:. module=uv:a",
    ):
        refused, none = turn.run(argument)
        assert refused.startswith("Refused: ") and none is None, argument


def test_an_impact_answer_binds_every_project_file_it_looked_at(with_jars: World, tmp_path: Path) -> None:
    """Plan 12.18 Task 5: "nothing else uses it" rests on the files the answer does not name too (Codex)."""
    root = workspace(tmp_path, PROJECT)
    svc = service(with_jars, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    text, block = turn.run("advice org.x:lib 3")
    assert block is not None and "impact org.x.lib.Gone: no longer in org.x:lib 3 (in 2)" in text
    assert "//project-files/4/" in block.inputs
    assert "jar:org.x:lib:2" in block.models and "org.x:lib:2" in block.models
    turn.dispatched(planning_round=1, attempt=1, blocks=[block])
    _, receipt, _, _ = turn.seal(CONTEXT)
    assert receipt is not None
    now = datetime(2027, 1, 1, tzinfo=UTC)  # within the packaged support snapshot's own limit

    def check(**project: Any) -> str | None:
        read = workspace_reader(FilePolicy(root))
        given = project or {"project": project_reader(FilePolicy(root), read)}
        return verify_receipt(receipt, read=read, policy_digest=svc.policy_digest, now=lambda: now, **given)

    assert check() is None
    assert check(project=None) == "dependency.input_changed"  # a caller that cannot check it never passes it
    (root / "README.md").write_bytes(b"no source")
    assert check() is None
    free, new = root / "src/main/java/com/acme/Free.java", root / "src/main/java/com/acme/New.java"
    free.write_bytes(b"import org.x.lib.Gone; class Free {}")
    assert check() == "dependency.input_changed"
    free.write_bytes(PROJECT["src/main/java/com/acme/Free.java"])
    assert check() is None
    new.write_bytes(b"import org.x.lib.Gone; class New {}")
    assert check() == "dependency.input_changed"
    new.unlink()
    (root / "src/main/java/com/acme/Uses.java").unlink()
    assert check() == "dependency.input_changed"


def test_the_service_checks_the_project_files_of_a_receipt(with_jars: World, tmp_path: Path) -> None:
    """A cut reading binds the listing and what was looked at, and `verify` lists and reads the same files again."""
    root = workspace(tmp_path, PROJECT)
    svc = service(with_jars, root)
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("optimus.context.dependency_service.IMPACT_FILES", 2)
        block = turn.run("advice org.x:lib 3")[1]
    assert block is not None and "//project-files/2/" in block.inputs
    turn.dispatched(planning_round=1, attempt=1, blocks=[replace(block, sources=())])  # the support snapshot's own limit is not the point
    receipt = turn.binding()[1]
    assert receipt is not None and svc.verify(receipt) is None
    new = root / "src/main/java/com/acme/New.java"
    new.write_bytes(b"class New {}")
    assert svc.verify(receipt) == "dependency.input_changed"
    new.unlink()
    assert svc.verify(receipt) is None
    inner = root / "src/main/java/pom.xml"  # the same sources, now another module's
    inner.write_bytes(PROJECT["pom.xml"])
    assert svc.verify(receipt) == "dependency.input_changed"
    inner.unlink()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("optimus.context.dependency_service.VERIFY_SECONDS", 0.0)
        assert svc.verify(receipt) == "dependency.check_timed_out"
    assert svc.verify(receipt) is None


def test_what_expires_or_runs_out_during_the_check_does_not_pass(with_jars: World, tmp_path: Path) -> None:
    """The time was taken before the reads, and nothing looked at the clock after the last one (Codex)."""
    root = workspace(tmp_path, PROJECT)
    clock = [NOW]
    svc = service(with_jars, root)
    svc._now = lambda: clock[0]  # noqa: SLF001
    turn = svc.turn(session_id="s", mode=ExecutionMode.AGENT)
    block = turn.run("advice org.x:lib 3")[1]
    assert block is not None
    until = (NOW + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    turn.dispatched(planning_round=1, attempt=1, blocks=[replace(block, sources=({"source": "x", "valid_until": until},))])
    receipt = turn.binding()[1]
    assert receipt is not None and svc.verify(receipt) is None
    real, last = svc._policy.read, sorted(name for name in PROJECT if name.endswith(".java"))[-1]  # noqa: SLF001

    def slow(path: str, **kwargs: Any) -> Any:
        clock[0] = NOW + timedelta(minutes=2)  # the reads outlast the source
        return real(path, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(svc._policy, "read", slow)  # noqa: SLF001
        assert svc.verify(receipt) == "dependency.evidence_expired"
    clock[0] = NOW
    ticks = iter([0.0])

    def monotonic() -> float:
        return next(ticks, late[0])

    late = [0.0]

    def last_is_slow(path: str, **kwargs: Any) -> Any:
        late[0] = 1000.0 if path == last else late[0]
        return real(path, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(svc._policy, "read", last_is_slow)  # noqa: SLF001
        patch.setattr("optimus.context.dependency_service.time.monotonic", monotonic)
        assert svc.verify(receipt) == "dependency.check_timed_out"


def test_a_file_read_in_two_generations_matches_no_read(with_jars: World, tmp_path: Path) -> None:
    """Mixed generations: one answer that rests on two contents of a file is bound to a value no later read can give."""
    root = workspace(tmp_path, PROJECT)
    turn = service(with_jars, root).turn(session_id="s", mode=ExecutionMode.AGENT)
    assert turn.run("advice org.x:lib 3")[1] is not None
    session = turn._session  # noqa: SLF001
    result = session.advice(phase="explicit", group="org.x", artifact="lib", version="3")
    mixed = replace(result, extra_inputs={**result.extra_inputs, "pom.xml": "0" * 64})
    assert turn._block("x", mixed, session, "explicit", None).inputs["pom.xml"] == "reason:conflicting_reads"  # noqa: SLF001


@pytest.mark.parametrize(
    ("line", "wanted"),
    [
        ("advice", {"allow_prerelease": False, "allow_unsupported": False, "selector": None}),
        (
            "advice org.x:lib 3 module=web prerelease",
            {
                "group": "org.x",
                "artifact": "lib",
                "version": "3",
                "allow_prerelease": True,
                "allow_unsupported": False,
                "selector": "web",
            },
        ),
        ("advice org.x:lib", "deps advice takes 2 argument(s)"),
        ("advice org.x:lib ../3", "the version is outside the coordinate grammar"),
        ("advice org.x 3", "the coordinate is outside the group:artifact grammar"),
    ],
)
def test_advice_takes_an_optional_change(line: str, wanted: Any) -> None:
    parsed = parse_operation(line)
    assert (parsed if isinstance(parsed, str) else parsed[1]) == wanted
