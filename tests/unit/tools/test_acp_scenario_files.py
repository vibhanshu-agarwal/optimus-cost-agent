"""The ACP scenario suite's file format (#748, tests/support/acp_scenarios.py), checked without a live slot."""

from __future__ import annotations

import copy
import json

import pytest

from context_engine.memory_contracts import ServedMemory
from optimus.context import memory_extraction, memory_serving
from optimus.context.shipped_policy import attachment_limits
from optimus_model_policy.binding import trusted_snapshot
from tests.support.acp_memory_slot import shop_files
from tests.support.acp_scenarios import (
    FIXTURE,
    SCENARIO_DIR,
    SCENARIOS,
    _stub_module,
    expected_files,
    load,
    named_model,
    scenario_problems,
    unexplained,
)
from tests.support.acp_suite_slot import SEED_FILES
from tools.tracked_repository_files import tracked_repository_files

SOUND = {
    "name": "x",
    "stub": {"A": {"chat": [{"content": "hi"}]}, "B": {"chat": [{"delay": 5, "content": "late"}]}},
    "steps": [
        {
            "id": "a",
            "prompt": "[s:A]",
            "answers": ["approve"],
            "expect": {
                "calls": ["chat A", "answer"],
                "stop": ["end_turn", "completed"],
                "usage": "reported",
                "files": {"d/": "<dir>", "d/f.py": "f\n"},
                "chat_models": ["m"],
                "text": ["a", "b"],
                "trace": [{"message": "planning turn settled", "data": {"read_byte_counts": [6]}}],
            },
        },
        {
            "id": "b",
            "prompt": "[s:B]",
            "cancel": "in_model_call",
            "expect": {
                "calls": ["chat B"],
                "stop": ["cancelled", "cancelled"],
                "usage": "reported",
                "max_seconds": 5,
                "gaps": {"usage": "#750", "max_seconds": "#441"},
            },
        },
    ],
}


def test_every_tracked_scenario_file_is_listed_and_sound() -> None:
    root = FIXTURE.parents[2]
    tracked = tracked_repository_files(root, pathspecs=[SCENARIO_DIR.relative_to(root).as_posix()])
    assert sorted(path.stem for path in tracked if path.suffix == ".json") == sorted(SCENARIOS), (
        "SCENARIOS must list every tracked scenario file"
    )
    for name in SCENARIOS:
        assert scenario_problems(name, load(name)) == [], name


def test_a_sound_scenario_passes_and_its_files_chain_from_the_seed() -> None:
    assert scenario_problems("x", SOUND) == []
    local = copy.deepcopy(SOUND)
    local["steps"].append({"id": "why", "prompt": "/why", "expect": {"calls": [], "stop": ["end_turn", None], "usage": "none"}})
    assert scenario_problems("x", local) == [], "a local reply's stop has no outcome"
    assert expected_files(SOUND, {"README.md": "r"}, 1) == {"README.md": "r", "d/": "<dir>", "d/f.py": "f\n"}
    seeded = expected_files(SOUND, {"p/q/r.py": "r"}, 1)  # the runner lists the seed's own folders too (Plan 12.22 v2, live run 1)
    assert seeded == {"p/": "<dir>", "p/q/": "<dir>", "p/q/r.py": "r", "d/": "<dir>", "d/f.py": "f\n"}


def test_memory_extraction_is_scripted_separately_from_foreground_calls() -> None:
    scenario = copy.deepcopy(SOUND)
    scenario["needs"] = ["memory_store", "usage_ledger"]
    scenario["stub"]["lesson"] = {"extract_agent": [{"content": '{"candidates":[]}'}]}
    step = scenario["steps"][0]
    step["expect"]["background"] = "extract_agent lesson"
    assert any("background extraction requires a passing TEST" in problem for problem in scenario_problems("x", scenario))
    step["expect"]["test_exit"] = 0
    scenario["steps"].append(
        {
            "id": "read-memory",
            "prompt": "/memory",
            "until_text": "agent lesson",
            "expect": {"calls": [], "stop": ["end_turn", None], "usage": "none"},
        }
    )
    assert scenario_problems("x", scenario) == []

    step["expect"]["calls"].append(step["expect"].pop("background"))
    assert any("not 'systemone <case>', 'chat <case>'" in problem for problem in scenario_problems("x", scenario))


def test_fresh_project_can_be_requested_only_by_a_memory_scenario() -> None:
    scenario = copy.deepcopy(SOUND)
    scenario["fresh_project"] = True
    assert any("fresh_project requires memory_store" in problem for problem in scenario_problems("x", scenario))
    scenario["needs"] = ["memory_store", "usage_ledger"]
    assert any("fresh_project must first read the empty catalogue" in problem for problem in scenario_problems("x", scenario))
    scenario["steps"].insert(
        0,
        {
            "id": "empty",
            "prompt": "/memory",
            "expect": {"calls": [], "stop": ["end_turn", None], "usage": "none", "text": "No memory items yet in this project."},
        },
    )
    assert scenario_problems("x", scenario) == []


def test_wait_for_memory_text_requires_a_read_without_permission_answers() -> None:
    scenario = copy.deepcopy(SOUND)
    scenario["steps"][0]["until_text"] = "learned"
    assert any("until_text requires /memory" in problem for problem in scenario_problems("x", scenario))


def test_prune_extraction_binds_only_an_unambiguous_host_verification() -> None:
    reply = load("memory_prune")["stub"]["prune-lesson"]["extract_agent"][0]
    verification = memory_extraction.Evidence("session-abc:1:tool:1", "verification")
    work = memory_extraction.CompletedWork("Completed the fixture.", (verification,))
    bind = _stub_module().bound_content
    result = memory_extraction.parse_reply(bind("extract_agent", memory_extraction.agent_prompt(work), reply))
    assert [item.evidence for item in result] == [("session-abc:1:tool:1",)]

    duplicate = memory_extraction.CompletedWork("Completed the fixture.", (verification, verification))
    with pytest.raises(ValueError, match="exactly one verification id"):
        bind("extract_agent", memory_extraction.agent_prompt(duplicate), reply)


def test_prune_plan_binds_only_the_unambiguous_served_lesson() -> None:
    reply = load("memory_prune")["stub"]["prune-fail"]["chat"][0]
    lesson = ServedMemory("project", "m-0123456789abcdef", 1, "agent-derived", "lesson", "project", "Fixture", reply["citation_for"], ())
    bind = _stub_module().bound_content
    assert "[memory:m-0123456789abcdef@1]" in bind("chat", memory_serving.render(memory_serving.ServedSet((), (lesson,))), reply)

    with pytest.raises(ValueError, match="exactly one served lesson"):
        bind("chat", memory_serving.render(memory_serving.ServedSet((), (lesson, lesson))), reply)


def _broken(change) -> dict:
    scenario = copy.deepcopy(SOUND)
    change(scenario)
    return scenario


@pytest.mark.parametrize(
    ("change", "why"),
    [
        pytest.param(
            lambda s: s["stub"]["A"]["chat"].append({"content": "unused"}),
            "every scripted reply exactly once",
            id="scripted-reply-never-expected",
        ),
        pytest.param(lambda s: s["stub"]["A"]["chat"][0].update(colour="red"), "unknown key", id="unknown-reply-key"),
        pytest.param(lambda s: s["stub"]["A"]["chat"][0].update(status=500), "an error reply none", id="error-reply-with-content"),
        pytest.param(lambda s: s["stub"].update(A={"systemone": [{"tier": "hard"}]}), "tier must be one of", id="unknown-tier"),
        pytest.param(lambda s: s["stub"]["A"]["chat"][0].update(holds={}), "holds maps", id="holds-nothing"),
        pytest.param(lambda s: s["stub"]["A"]["chat"][0].update(holds={"(": [1, 1]}), "holds maps", id="holds-a-broken-regex"),
        pytest.param(lambda s: s["stub"]["A"]["chat"][0].update(holds={"x": 1}), "holds maps", id="holds-a-bare-number"),
        pytest.param(lambda s: s["stub"]["A"]["chat"][0].update(holds={"x": [2, 1]}), "holds maps", id="holds-an-empty-range"),
        pytest.param(
            lambda s: s["stub"].update(C={"systemone": [{"tier": "easy", "holds": {"x": [1, 1]}}]}), "unknown key", id="holds-on-systemone"
        ),
        pytest.param(
            lambda s: s["steps"][0]["expect"].update(stopp=s["steps"][0]["expect"].pop("stop")),
            "expect needs calls",
            id="unknown-expect-key",
        ),
        pytest.param(lambda s: s["steps"][0]["expect"].update(files=None), "files maps", id="files-null"),
        pytest.param(lambda s: s["steps"][0].update(pad_to=300_000), "pad_to is", id="padded-past-any-request"),
        pytest.param(lambda s: s["steps"][0].update(pad_to=True), "pad_to is", id="pad-not-a-number"),
        pytest.param(lambda s: s["steps"][0]["expect"].update(explained=["x"]), "explained is", id="explained-off-a-why-step"),
        pytest.param(
            lambda s: s["steps"][0].update(prompt="/why") or s["steps"][0]["expect"].update(explained=["("]),
            "explained is",
            id="explained-not-a-regex",
        ),
        pytest.param(
            lambda s: s["steps"][0].update(prompt="/why") or s["steps"][0]["expect"].update(explained=[]),
            "explained is",
            id="explained-empty",
        ),
        pytest.param(lambda s: s["steps"][0]["expect"]["files"].update({"d/": None, "e/": "text"}), "files maps", id="directory-with-text"),
        pytest.param(lambda s: s["steps"][0]["expect"]["files"].update({"f.py": "<dir>"}), "files maps", id="file-as-directory"),
        pytest.param(
            lambda s: s["steps"][0].update(cancel="on_permission"), "a cancelled turn scripts no answers", id="cancel-with-answers"
        ),
        pytest.param(lambda s: s["steps"][0]["expect"].update(gaps={"calls": "#1"}), "gaps maps one of", id="gap-on-an-ungappable-check"),
        pytest.param(
            lambda s: s["steps"][0]["expect"].update(gaps={"max_seconds": "#1"}),
            "a max_seconds gap needs max_seconds",
            id="gap-on-an-absent-check",
        ),
        pytest.param(
            lambda s: s["steps"][0]["expect"].update(usage="none", gaps={"usage": "#1"}),
            "a usage gap needs usage 'reported'",
            id="usage-gap-on-no-usage",
        ),
        pytest.param(lambda s: s["steps"][1]["expect"].update(gaps={"usage": "750"}), "gaps maps one of", id="gap-without-issue"),
        pytest.param(
            lambda s: s["stub"]["B"]["chat"][0].pop("delay"), "exactly one delayed reply", id="in-model-call-without-a-held-reply"
        ),
        pytest.param(lambda s: s["steps"].append({"id": "a", "set_mode": "chat"}), "unique id", id="duplicate-id"),
        pytest.param(
            lambda s: s["steps"].append({"id": "m", "set_mode": "chat", "expect": {}}),
            "takes only id and set_mode",
            id="mode-step-with-expect",
        ),
        pytest.param(lambda s: s.update(name="y"), "equal to the file name", id="name-not-the-file-name"),
        pytest.param(lambda s: s["stub"].update(C={"systemone": [{"tier": []}]}), "tier must be one of", id="tier-not-text"),
        pytest.param(
            lambda s: s["steps"][0]["expect"].update(stop=["end_turn", 3]), "stop is [stopReason, outcome]", id="stop-outcome-not-text"
        ),
        pytest.param(
            lambda s: s["steps"][0]["expect"]["calls"].remove("answer"), "one 'answer' per permission answer", id="answer-marker-missing"
        ),
        pytest.param(
            lambda s: s["steps"][1]["expect"]["calls"].append("answer"),
            "one 'answer' per permission answer",
            id="answer-marker-without-a-question",
        ),
        pytest.param(lambda s: s["steps"][0]["expect"].update(chat_models=["m", "n"]), "one label per chat call", id="chat-models-count"),
        pytest.param(lambda s: s["steps"][0]["expect"].update(chat_models=None), "one label per chat call", id="chat-models-null"),
        pytest.param(lambda s: s["steps"][0]["expect"].update(text=[]), "text is a string or a non-empty list", id="text-empty-list"),
        pytest.param(lambda s: s["steps"][0]["expect"].update(trace=[{"message": "x"}]), "trace is a list of", id="trace-without-data"),
        pytest.param(
            lambda s: s["steps"][0]["expect"].update(stop=[None, "completed"]), "stop is [stopReason, outcome]", id="stop-reason-null"
        ),
        pytest.param(lambda s: s["steps"].append({"id": "m", "set_mode": None}), "set_mode is a mode id", id="set-mode-null"),
        pytest.param(lambda s: s["steps"].append({"id": "c", "set_config": None}), "set_config is", id="set-config-null"),
        pytest.param(
            lambda s: s["steps"].append({"id": "c", "set_config": {"key": "mode"}}), "set_config is", id="set-config-without-value"
        ),
        # Plan 12.16 Task 5: needs, capture with {{name}} placeholders, and answers by option kind
        pytest.param(lambda s: s.update(needs=["redis"]), "needs is a non-empty list", id="needs-unknown-feature"),
        pytest.param(lambda s: s.update(needs=[]), "needs is a non-empty list", id="needs-empty"),
        pytest.param(lambda s: s.update(needs=[["memory_store"]]), "needs is a non-empty list", id="needs-unhashable"),
        pytest.param(
            lambda s: s["steps"][1].update(prompt="/memory episodes purge {{ep}}"),
            "an earlier step captured",
            id="placeholder-never-captured",
        ),
        pytest.param(lambda s: s["steps"][0].update(capture={"ep": "ep-[0-9a-f]+"}), "exactly one group", id="capture-without-a-group"),
        pytest.param(
            lambda s: s["steps"][0].update(capture={"Ep": "(x)"}), "capture maps a lower-case name", id="capture-name-not-lower-case"
        ),
        pytest.param(
            lambda s: s["steps"][0].update(answers=["kind:sometimes"]), "answers is a list of optionIds or 'kind:", id="answer-unknown-kind"
        ),
        pytest.param(
            lambda s: (s["steps"][0].update(capture={"ep": "(x)"}), s["steps"][1].update(capture={"ep": "(y)"})),
            "captured only once",
            id="capture-rebound",
        ),
    ],
)
def test_a_malformed_scenario_is_refused_never_raised(change, why) -> None:
    problems = scenario_problems("x", _broken(change))
    assert any(why in problem for problem in problems), problems


@pytest.mark.parametrize(
    ("text", "label", "model"),
    [
        ("Auto: easy → openai/gpt-6-luna\n", "auto", "openai/gpt-6-luna"),
        ("Auto: escalating to google/gemini-4-hydrogen: the model repeated", "escalated", "google/gemini-4-hydrogen"),
        ("Auto: escalating to vendor/model:variant: the model repeated", "escalated", "vendor/model:variant"),
        ("Auto: medium → anthropic/claude-haiku-5\\.5\n", "auto", "anthropic/claude-haiku-5.5"),
        ("no Auto line here", "escalated", None),
    ],
)
def test_reserved_model_labels_read_the_model_the_agent_names(text, label, model) -> None:
    assert named_model(text, label) == model


def test_a_padded_prompt_is_sound_and_the_runner_pads_it() -> None:
    """Plan 12.22 v2 Task 11: a prompt long enough that only the smaller pack still fits beside it."""
    local = copy.deepcopy(SOUND)
    local["steps"][0]["pad_to"] = 200_000
    assert scenario_problems(local["name"], local) == []
    assert "pad(fill(step.prompt), step.pad_to)" in (FIXTURE / "runner.mjs").read_text(encoding="utf-8")


def test_what_why_explains_may_stand_on_any_of_the_pages_just_read_and_on_no_others() -> None:
    """Plan 12.22 v2 Task 11: /why comes in pages of 40 lines, and a longer pack moves its budget lines to a later page."""
    steps = [
        {"id": "old", "prompt": "/why"},
        {"id": "turn", "prompt": "[s:A]"},
        {"id": "one", "prompt": "/why"},
        {"id": "three", "prompt": "/why 3", "expect": {"explained": ["[1-9][0-9]* of them", "a[.]py: required", "- fit retry"]}},
    ]
    texts = {"old": "- fit retry", "turn": "7 of them", "one": "a.py: required", "three": "0 of them"}
    ran = {name: {"text": text} for name, text in texts.items()}
    assert unexplained(steps, ran, 3) == ["[1-9][0-9]* of them", "- fit retry"]
    ran["three"]["text"] = "- fit retry, 5177 of them"
    assert unexplained(steps, ran, 3) == []


def test_every_scenario_file_is_valid_json_with_steps() -> None:
    for name in SCENARIOS:
        assert json.loads((SCENARIO_DIR / f"{name}.json").read_text(encoding="utf-8"))["steps"], name


def test_captures_feed_later_steps_and_kind_answers_are_valid() -> None:
    """Plan 12.16 Task 5: a value one step captures may be named by a later prompt and expected text; a kind answer is valid."""
    from tests.support.acp_scenarios import fill

    local = copy.deepcopy(SOUND)
    local["needs"] = ["memory_store", "usage_ledger"]
    local["steps"][1]["capture"] = {"ep": "`(ep-[0-9a-f]{16})`"}
    local["steps"].append(
        {
            "id": "use",
            "prompt": "/memory episodes purge {{ep}}",
            "answers": ["kind:allow_once"],
            "expect": {"calls": ["answer"], "stop": ["end_turn", None], "text": "Deleted `{{ep}}`", "usage": "none"},
        }
    )
    assert scenario_problems("x", local) == []
    assert fill("purge {{ep}} and {{other}}", {"ep": "ep-0123456789abcdef"}) == "purge ep-0123456789abcdef and {{other}}"


def _on_fixture(scenario: dict) -> dict:
    """SOUND on the fixture Gateway (Plan 12.17 Task 6): an A2 late answer, and an in_dependency_read cancel."""
    scenario = copy.deepcopy(scenario)
    scenario.update(needs=["context_index", "dependency_fixture"], timeoutMs=4_200_000)
    scenario["fixture"] = {"controls": ["osv-a"], "unmatched": 1, "hold": "/org/x/", "hold_seconds": 30}
    scenario["steps"][0]["answer_after_run_deadline"] = 5
    scenario["steps"][1]["cancel"] = "in_dependency_read"
    scenario["stub"]["B"]["chat"][0].pop("delay")
    scenario["steps"][1]["expect"].pop("gaps")
    return scenario


def test_a_fixture_scenario_with_a_late_answer_and_a_read_cancel_is_sound() -> None:
    assert scenario_problems("x", _on_fixture(SOUND)) == []
    opening = _on_fixture(SOUND)
    opening["fixture"] = {"controls": [], "unmatched": 0, "hold_open_seconds": 4}
    assert scenario_problems("x", opening) == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        pytest.param(lambda s: s.pop("fixture"), 'must say its "fixture"', id="fixture-missing"),
        pytest.param(lambda s: s.update(needs=["context_index"]), 'fixture needs "dependency_fixture"', id="fixture-without-need"),
        pytest.param(lambda s: s["fixture"].pop("unmatched"), "fixture is {controls", id="fixture-without-unmatched"),
        pytest.param(lambda s: s["fixture"].pop("hold_seconds"), "fixture is {controls", id="hold-without-seconds"),
        pytest.param(lambda s: s["fixture"].update(controls=["osv-a.json"]), "fixture is {controls", id="control-name-with-suffix"),
        pytest.param(lambda s: s["fixture"].update(hold_seconds=601), "fixture is {controls", id="hold-too-long"),
        pytest.param(lambda s: s.update(timeoutMs=5_400_001), "timeoutMs is a whole number", id="timeout-too-long"),
        pytest.param(lambda s: s.update(timeoutMs=4.2e6), "timeoutMs is a whole number", id="timeout-not-whole"),
        pytest.param(
            lambda s: (s["fixture"].pop("hold"), s["fixture"].pop("hold_seconds")),
            "in_dependency_read cancel needs",
            id="read-cancel-without-hold",
        ),
        pytest.param(lambda s: s["fixture"].update(hold_open_seconds=5), "fixture is {controls", id="open-held-past-its-deadline"),
        pytest.param(lambda s: s["fixture"].update(hold_open_seconds=None), "fixture is {controls", id="open-hold-not-a-number"),
        pytest.param(lambda s: s["steps"][0].update(answer_after_run_deadline=61), "answer_after_run_deadline is", id="late-too-long"),
        pytest.param(lambda s: s["steps"][0].update(answer_after_run_deadline=True), "answer_after_run_deadline is", id="late-bool"),
        pytest.param(
            lambda s: (s["steps"][0].pop("answers"), s["steps"][0]["expect"]["calls"].remove("answer")),
            "answer_after_run_deadline is",
            id="late-without-answers",
        ),
    ],
)
def test_a_malformed_fixture_scenario_is_refused(change, why) -> None:
    scenario = _on_fixture(SOUND)
    change(scenario)
    problems = scenario_problems("x", scenario)
    assert any(why in problem for problem in problems), problems


def test_a_late_answer_needs_a_fixture() -> None:
    scenario = copy.deepcopy(SOUND)
    scenario["steps"][0]["answer_after_run_deadline"] = 5
    assert any("answer_after_run_deadline is" in p for p in scenario_problems("x", scenario))


def _with_write(scenario: dict) -> dict:
    """Plan 12.17 Task 7: a step that writes a bound input while its permission is pending, and a turn with no dependency run."""
    scenario = copy.deepcopy(scenario)
    scenario["steps"][0]["write_before_answer"] = {"pom.xml": "<project/>", "d/f.py": "g\n"}
    scenario["steps"][0]["expect"]["no_trace"] = ["dependency.run_opened"]
    return scenario


def test_a_write_before_the_answer_and_an_absent_trace_are_sound() -> None:
    assert scenario_problems("x", _with_write(SOUND)) == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={}), "write_before_answer maps", id="empty"),
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={".git/config": "x"}), "write_before_answer maps", id="git"),
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={".OPTIMUS/a": "x"}), "write_before_answer maps", id="audit"),
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={"../out": "x"}), "write_before_answer maps", id="escape"),
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={"C:/x": "x"}), "write_before_answer maps", id="drive"),
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={"d\\f": "x"}), "write_before_answer maps", id="backslash"),
        pytest.param(lambda s: s["steps"][0].update(write_before_answer={"f": 1}), "write_before_answer maps", id="not-text"),
        pytest.param(
            lambda s: (s["steps"][0].pop("answers"), s["steps"][0]["expect"]["calls"].remove("answer")),
            "write_before_answer needs answers",
            id="no-answers",
        ),
        pytest.param(lambda s: s["steps"][0]["expect"].update(no_trace="dependency.run_opened"), "no_trace is", id="no-trace-text"),
        pytest.param(lambda s: s["steps"][0]["expect"].update(no_trace=[""]), "no_trace is", id="no-trace-empty"),
    ],
)
def test_a_malformed_write_or_absent_trace_is_refused(change, why) -> None:
    scenario = _with_write(SOUND)
    change(scenario)
    problems = scenario_problems("x", scenario)
    assert any(why in problem for problem in problems), problems


@pytest.mark.parametrize("content", ["one\ntwo [s:A]\ntwo", [{"type": "text", "text": "one"}, {"type": "text", "text": "two [s:A]\ntwo"}]])
def test_the_stub_counts_what_a_request_holds_and_names_only_what_is_wrong(content: object) -> None:
    """Codex CP2 finding 5 (Plan 12.22): a request without the evidence it should carry was answered like any other."""
    stub, payload = _stub_module(), {"messages": [{"role": "system", "content": "two"}, {"role": "user", "content": content}]}
    assert stub.miscounted({"content": "hi"}, payload) == {}
    assert stub.miscounted({"holds": {"^two": [2, 2], "^one$": [1, 1], "three": [0, 0]}}, payload) == {}
    assert stub.miscounted({"holds": {"^two$": [2, 3], "^one$": [0, 0], "three": [0, 0]}}, payload) == {"^two$": 1, "^one$": 1}


@pytest.mark.parametrize(("case", "name"), [("D1-c", "shop/zone_3.py"), ("R1-c", "shop/zone_3.py"), ("E1-a", "b.py")])
def test_a_file_the_task_names_counts_only_with_every_line_of_it(case: str, name: str) -> None:
    """Codex CP2, closing check: its header and one function passed for the whole file."""
    stub, holds = _stub_module(), load("memory_m7")["stub"][case]["chat"][0]["holds"]
    [whole] = [pattern for pattern in holds if pattern.startswith(f"^--- {name.replace('.', '[.]')} ---")]
    lines = {**SEED_FILES, **shop_files()}[name].splitlines(keepends=True)

    def wrong(kept: list[str]) -> dict[str, int]:
        content = f"--- {name} ---\n{''.join(kept)}\n--- relevant symbols"
        return stub.miscounted({"holds": {whole: [1, 1]}}, {"messages": [{"role": "user", "content": content}]})

    assert wrong(lines) == {}
    assert all(wrong(lines[:n] + lines[n + 1 :]) for n, line in enumerate(lines) if line.strip())


def test_the_label_for_added_entries_is_the_model_the_registry_gives_them() -> None:
    model = named_model("no model is named here", "added_entries")
    assert model is not None and attachment_limits(trusted_snapshot(), model).pack_budget.extra_signatures > 0
