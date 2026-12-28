"""The ACP scenario suite's file format (#748): what a scenario file may say, checked before any launch.

A scenario (tests/fixtures/acp_scenarios/scenarios/<name>.json) holds:
  name (equal to the file name), about, stub: {case: {"systemone": [reply...], "chat": [reply...]}} (replies: see
  stub_provider.py, whose own check validates them here), optional "needs": the slot features it runs on (Plan 12.16
  Task 5: "memory_store", "usage_ledger"; a run takes only a slot whose features equal them, so a scenario without needs
  never meets a memory store or ledger; Plan 12.17 Task 6 adds "context_index" and "dependency_fixture"), optional
  "fresh_project": true  (optional, needs "memory_store") creates a distinct Git project inside the approved workspace;
               its checkout moves to the run evidence on exit and its memory records are retained,
  "timeoutMs": acpx's request timeout for the run (default 180000; a step that waits out a run deadline needs more),
  optional "fixture" (needs "dependency_fixture"): {"controls": [control name...], "unmatched": the exact number of
  dependency requests the fixture Gateway must refuse unmatched, optional "hold": a URL substring and "hold_seconds": how
  long the fixture Gateway holds the first such request, optional "hold_open_seconds": how long it keeps back its answer to the
  first run opened (both for an in_dependency_read cancel)}, and steps: [{"id", one of
  "prompt" | "set_mode" |
  "set_config": {"key", "value"}, and for a prompt:
    "until_text": text  (optional, /memory only) re-read memory for up to 30 seconds until the text is visible; it may
               contain an earlier capture, and each unsuccessful observation is retained in the run evidence,
    "answers": [optionId | "kind:<option kind>"...]  the turn's permission requests, in order; none means it must ask
               none; "kind:allow_once" picks the request's option of that kind (an option id that carries a fresh nonce),
    "pad_to": characters  (optional): the runner pads the prompt to this length, so that the request nears the model's limit
               (Plan 12.22 v2),
    "capture": {name: regex}  (optional) the first group of the regex's first match in this turn's text, for later
               steps: a later prompt or expected text may say {{name}} (an id the agent made up, such as an episode id),
    "cancel": "on_permission" | "in_model_call" | "in_dependency_read"  (optional; in_model_call needs exactly one
               delayed reply in the turn; in_dependency_read cancels once the fixture Gateway holds a request),
    "answer_after_run_deadline": seconds  (optional, needs answers and "dependency_fixture"): the permission is answered
               that long after the signed deadline of the turn's dependency run, read from Optimus's debug trace, and only
               if that is still inside the stored plan's and its evidence's lifetimes; otherwise nothing is answered and
               the step records why (Plan 12.17 A2, a real wait),
    "write_before_answer": {path: text}  (optional, needs answers): written into the workspace when the turn's first
               permission request arrives, before it is answered (Plan 12.17 A2: a bound input changes while permission
               is pending); paths are relative, inside the workspace, never under .git or .optimus,
    "expect": {
      "calls": ["systemone <case>" | "chat <case>" | "answer", ...]  every upstream call made during this turn, and
               every permission answer the client sent ("answer", any outcome, a cancelled one included), in the order
               they happened; one "answer" per scripted answer, or one for an on_permission cancel,
      "test_exit": 0 | 1   (optional, one approved TEST) requires a completed tool card with this exit before continuing,
      "background": "extract_agent <case>"  (optional, once per memory scenario) reply on the extraction worker;
               the runner releases the reply after the originating prompt returns, before the next step,
      "stop": [stopReason, _meta.outcome]  (outcome null for a reply without one, such as a local slash command),
      "usage": "reported" (one usage_update with the session's total cost) | "unknown" (one, without a cost: the
               session's cost is incomplete) | "settling" (one, reconciling the amount if the background work has finished) | "none",
      "files": {path: text | "<dir>" (for "name/") | null (deleted)}  changes from the previous step,
      "options": [["optionId:kind", ...] per permission request]  (optional),
      "text": a substring, or a list of substrings, of the agent's message text  (optional),
      "explained": [regex, ...]  on a /why step: each must match on its page or on one the /why steps right before it read,
                   because a longer pack moves a line to a later page (Plan 12.22 v2)  (optional),
      "chat_models": [label, ...]  one label per chat call in the turn: equal labels mean the same model, different
                     labels different models; "auto" is the model the turn's "Auto: <tier> → <model>" line names, and
                     "escalated" the one its "Auto: escalating to <model>:" line names, and "added_entries" the one
                     the registry gives added one-line entries (Plan 12.22; no model id is written here; models are
                     configuration)  (optional),
      "trace": [{"message": text, "data": {key: value}}]  rows Optimus's own debug trace must hold during the turn,
               each with at least those data values  (optional),
      "no_trace": [message, ...]  debug-trace messages no row of this turn may carry (optional; Plan 12.17 A1's
               negative dependency intent),
      "max_seconds": the turn's longest acceptable duration; for a cancelled turn, from the cancel to the reply (optional),
      "gaps": {"usage" | "max_seconds": "#<issue>"}  (optional) a known bug with one exact failure: "usage" is no
              usage_update at all, "max_seconds" is a turn slower than the limit. Every expectation states the correct
              behaviour; the gap only names the bug that breaks it today.}}]
"""

from __future__ import annotations

import importlib.util
import json
import re
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

from optimus_model_policy.binding import trusted_snapshot

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "acp_scenarios"
SCENARIO_DIR = FIXTURE / "scenarios"
SCENARIOS = (
    "approved_failures",
    "cancel_after_dispatch_first_turn",
    "cancel_classification_first_turn",
    "core_turns",
    "loop_control",
    "memory_m5a",
    "memory_m5a_late",
    "memory_m6",
    "memory_m7",
    "memory_prune",
    "quoted_paths",
    "slash_commands",
    "stub_sequences",
)  # every tracked scenario file (tests/unit/tools/test_acp_scenario_files.py)
ACTIONS = ("prompt", "set_mode", "set_config")
FEATURES = ("context_index", "dependency_fixture", "memory_store", "usage_ledger")  # tests/support/acp_suite_slot.FEATURES
OPTION_KINDS = ("allow_once", "allow_always", "reject_once", "reject_always")
PLACEHOLDER = re.compile(r"\{\{([a-z_]{1,32})\}\}")
CAPTURE_NAME = re.compile(r"[a-z_]{1,32}")
CANCELS = ("on_permission", "in_model_call", "in_dependency_read")
USAGE = ("reported", "unknown", "settling", "none")
GAPS = ("usage", "max_seconds")
CALL = re.compile(r"(systemone|chat) ([A-Za-z0-9-]{1,16})")
BACKGROUND_CALL = re.compile(r"extract_agent ([A-Za-z0-9-]{1,16})")
ISSUE = re.compile(r"#[0-9]+")
DIR = "<dir>"
ANSWER = "answer"
EXPECT_KEYS = (
    "calls",
    "stop",
    "usage",
    "files",
    "options",
    "text",
    "max_seconds",
    "gaps",
    "chat_models",
    "trace",
    "no_trace",
    "explained",
    "background",
    "test_exit",
)
TOP_KEYS = frozenset({"name", "about", "stub", "steps", "needs", "timeoutMs", "fixture", "setup_refusal", "fresh_project"})
MAX_TIMEOUT_MS = 5_400_000  # 90 minutes: A2's real wait past a 3,590-second run deadline, with margin
MAX_PADDED = 229_376  # Haiku 5.5's usable input, at a token per byte
CONTROL_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


def _stub_module() -> Any:
    spec = importlib.util.spec_from_file_location("acp_scenario_stub_provider", FIXTURE / "stub_provider.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load(name: str) -> dict[str, Any]:
    return json.loads((SCENARIO_DIR / f"{name}.json").read_text(encoding="utf-8"))


# chat_models labels bound to the model the agent names in its own Auto lines. A model id may hold a colon, so the
# escalation id runs to the notice's ": " delimiter (an id holds no space).
NAMED_MODELS = {"auto": re.compile(r"Auto: \w+ → (\S+)"), "escalated": re.compile(r"Auto: escalating to (\S+): ")}


ADDED_ENTRIES = "added_entries"


def named_model(text: str, label: str) -> str | None:
    """The model a reserved chat_models label means: the one the registry gives added entries, or the one the agent's text names, with
    markdown escapes removed."""
    if label == ADDED_ENTRIES:
        models = trusted_snapshot().policy.models
        return next(name for name, entry in models.items() if entry.context_budget and entry.context_budget.extra_signature_tokens)
    match = NAMED_MODELS[label].search(text.replace("\\", ""))
    return None if match is None else match.group(1)


def calls_of(step: dict[str, Any]) -> list[str]:
    """The step's expected sequence: upstream calls and "answer" markers, in order."""
    return list(step.get("expect", {}).get("calls", []))


def model_calls_of(step: dict[str, Any]) -> list[str]:
    """The step's expected upstream calls only."""
    return [call for call in calls_of(step) if call != ANSWER]


def fill(text: str, captured: dict[str, str]) -> str:
    """A prompt or expected text with each {{name}} replaced by its captured value (unknown names stay as written)."""
    return PLACEHOLDER.sub(lambda match: captured.get(match.group(1), match.group(0)), text)


def scenario_problems(name: str, scenario: Any) -> list[str]:
    """Everything that makes a scenario file unreadable or self-contradictory; empty when it is sound."""
    if not isinstance(scenario, dict) or set(scenario) - TOP_KEYS or scenario.get("name") != name:
        return ["the file must be an object with name (equal to the file name), about, stub, steps and optional needs, timeoutMs, fixture"]
    if "setup_refusal" in scenario:
        if (
            set(scenario) != {"name", "about", "stub", "steps", "setup_refusal"}
            or scenario["setup_refusal"] != "lock_contention"
            or not isinstance(scenario.get("about"), str)
            or not scenario["about"]
            or scenario["stub"] != {"unused": {"chat": [{"content": "unused"}]}}
            or scenario["steps"] != []
        ):
            return ["setup_refusal requires lock_contention, the unused stub and no steps"]
        return []
    needs = scenario.get("needs", [])
    if "needs" in scenario and not (
        isinstance(needs, list)
        and needs
        and all(isinstance(n, str) for n in needs)
        and set(needs) <= set(FEATURES)
        and len(set(needs)) == len(needs)
    ):
        return [f"needs is a non-empty list of distinct features from {FEATURES}"]
    if "fresh_project" in scenario and (scenario["fresh_project"] is not True or "memory_store" not in needs):
        return ["fresh_project requires memory_store and must be true"]
    timeout = scenario.get("timeoutMs", 180_000)
    if not (type(timeout) is int and 1_000 <= timeout <= MAX_TIMEOUT_MS):
        return [f"timeoutMs is a whole number of milliseconds from 1000 to {MAX_TIMEOUT_MS}"]
    fixture = scenario.get("fixture")
    if fixture_problem := _fixture_problem(fixture, needs):
        return [fixture_problem]
    steps, stub = scenario.get("steps"), scenario.get("stub")
    if not isinstance(steps, list) or not steps or not all(isinstance(step, dict) for step in steps):
        return ["steps must be a non-empty list of objects"]
    try:
        _stub_module().check_script(stub)
    except SystemExit as exc:
        return [str(exc)]
    problems = []
    if scenario.get("fresh_project"):
        first = steps[0]
        expect = first.get("expect")
        if (
            first.get("prompt") != "/memory"
            or first.get("answers")
            or "until_text" in first
            or not isinstance(expect, dict)
            or expect.get("text") != "No memory items yet in this project."
            or expect.get("calls") != []
            or expect.get("stop") != ["end_turn", None]
            or expect.get("usage") != "none"
        ):
            problems.append("fresh_project must first read the empty catalogue with one read-only /memory prompt")
    ids = [step.get("id") for step in steps]
    if not all(isinstance(i, str) and i for i in ids) or len(set(ids)) != len(ids):
        problems.append("every step needs a unique id")
    called: Counter[tuple[str, str]] = Counter()
    captured: set[str] = set()
    for step in steps:
        where = f"step {step.get('id')}"
        actions = [key for key in ACTIONS if key in step]
        if len(actions) != 1:
            problems.append(f"{where}: exactly one of {ACTIONS}")
            continue
        if actions[0] != "prompt":
            value = step[actions[0]]
            if set(step) != {"id", actions[0]}:
                problems.append(f"{where}: a {actions[0]} step takes only id and {actions[0]}")
            elif actions[0] == "set_mode" and not (isinstance(value, str) and value):
                problems.append(f"{where}: set_mode is a mode id")
            elif actions[0] == "set_config" and not (
                isinstance(value, dict) and set(value) == {"key", "value"} and all(isinstance(v, str) and v for v in value.values())
            ):
                problems.append(f"{where}: set_config is {{'key': option id, 'value': value id}}")
            continue
        problems += [f"{where}: {problem}" for problem in _prompt_problems(step, stub, called, fixture=fixture)]
        problems += [f"{where}: {problem}" for problem in _capture_problems(step, captured)]
    if sum(count for (_case, kind), count in called.items() if kind == "extract_agent") > 1:
        problems.append("only one background agent extraction can be attributed per scenario")
    if any(kind == "extract_agent" for _case, kind in called) and "memory_store" not in needs:
        problems.append("background agent extraction needs memory_store")
    scripted = Counter({(case, kind): len(replies) for case, kinds in stub.items() for kind, replies in kinds.items()})
    if called != scripted:
        problems.append(
            f"the expected calls must use every scripted reply exactly once: expected {dict(called)}, scripted {dict(scripted)}"
        )
    return problems


def _fixture_problem(fixture: Any, needs: list[str]) -> str | None:
    """Plan 12.17 Task 6: a scenario on the fixture Gateway says which controls it loads and how many refusals it expects."""
    if fixture is None:
        return 'a scenario that needs "dependency_fixture" must say its "fixture"' if "dependency_fixture" in needs else None
    if "dependency_fixture" not in needs:
        return 'fixture needs "dependency_fixture"'
    opening = fixture.get("hold_open_seconds", 1) if isinstance(fixture, dict) else None
    hold, seconds = fixture.get("hold"), fixture.get("hold_seconds") if isinstance(fixture, dict) else None
    if not (
        isinstance(fixture, dict)
        and set(fixture) <= {"controls", "unmatched", "hold", "hold_seconds", "hold_open_seconds"}
        and {"controls", "unmatched"} <= set(fixture)
        and isinstance(fixture["controls"], list)
        and all(isinstance(c, str) and CONTROL_NAME.fullmatch(c) for c in fixture["controls"])
        and len(set(fixture["controls"])) == len(fixture["controls"])
        and type(fixture["unmatched"]) is int
        and fixture["unmatched"] >= 0
        and type(opening) in (int, float)
        and 0 < opening < 5  # the host waits five seconds for an open, so a longer hold is a deadline and not a cancel
        and (hold is None) == (seconds is None)
        and (hold is None or (isinstance(hold, str) and hold and type(seconds) in (int, float) and 0 < seconds <= 600))
    ):
        return "fixture is {controls: [name...], unmatched: n, and optionally hold (a URL substring) with hold_seconds (0-600], and hold_open_seconds (0-5)}"
    return None


def _capture_problems(step: dict[str, Any], captured: set[str]) -> list[str]:
    """Placeholders name only values an earlier step captured; this step's captures are compilable one-group regexes."""
    problems = []
    texts = [step.get("prompt", "")]
    text = step.get("expect", {}).get("text", "") if isinstance(step.get("expect"), dict) else ""
    texts += [text] if isinstance(text, str) else [t for t in text if isinstance(t, str)]
    texts.append(step.get("until_text"))
    used = {name for t in texts if isinstance(t, str) for name in PLACEHOLDER.findall(t)}
    if used - captured:
        problems.append(f"{{{{name}}}} must name a value an earlier step captured: {sorted(used - captured)}")
    capture = step.get("capture", {})
    if not isinstance(capture, dict) or not all(
        isinstance(k, str) and CAPTURE_NAME.fullmatch(k) and isinstance(v, str) for k, v in capture.items()
    ):
        return [*problems, "capture maps a lower-case name to a regex"]
    for key, pattern in capture.items():
        try:
            groups = re.compile(pattern).groups
        except re.error:
            groups = -1
        if groups != 1:
            problems.append(f"capture {key}: the regex must compile with exactly one group")
        if key in captured:  # Codex CP3 review, new 6: a name is captured once, so expected text never meets a rebound value
            problems.append(f"capture {key}: a name may be captured only once in a scenario")
        captured.add(key)
    return problems


def _workspace_path(path: object) -> bool:
    """A relative path inside the workspace, never into .git or .optimus (the slot's checkout and its launch audit)."""
    if not isinstance(path, str) or not path or "\\" in path or ":" in path or path.startswith("/"):
        return False
    parts = path.split("/")
    return all(part not in ("", ".", "..") for part in parts) and parts[0].lower() not in (".git", ".optimus")


def _patterns(value: object) -> bool:
    try:
        return isinstance(value, list) and bool(value) and all(re.compile(pattern) for pattern in value)
    except TypeError, re.error:
        return False


def _prompt_problems(
    step: dict[str, Any], stub: dict[str, Any], called: Counter[tuple[str, str]], *, fixture: dict[str, Any] | None = None
) -> list[str]:
    """One prompt step's problems; counts its calls into `called` (the script positions they take)."""
    expect = step.get("expect")
    if (
        set(step)
        - {
            "id",
            "prompt",
            "answers",
            "cancel",
            "expect",
            "capture",
            "answer_after_run_deadline",
            "write_before_answer",
            "until_text",
            "pad_to",
        }
        or not isinstance(step.get("prompt"), str)
        or not isinstance(expect, dict)
    ):
        return ["a prompt step takes id, prompt (text), answers, cancel, capture and expect (required)"]
    if set(expect) - set(EXPECT_KEYS) or not {"calls", "stop", "usage"} <= set(expect):
        return [f"expect needs calls, stop and usage, and may add the rest of {EXPECT_KEYS}"]
    problems = []
    if step.get("cancel", CANCELS[0]) not in CANCELS or ("cancel" in step and "answers" in step):
        problems.append(f"cancel is one of {CANCELS}, and a cancelled turn scripts no answers")
    if step.get("cancel") == "in_dependency_read" and (fixture is None or not {"hold", "hold_open_seconds"} & set(fixture)):
        problems.append("an in_dependency_read cancel needs the scenario's fixture to hold a request")
    if "pad_to" in step and not (type(step["pad_to"]) is int and 0 < step["pad_to"] <= MAX_PADDED):
        problems.append(f"pad_to is a whole number of characters up to {MAX_PADDED}")
    if "answer_after_run_deadline" in step:
        after = step["answer_after_run_deadline"]
        if not (type(after) in (int, float) and 0 < after <= 60) or not step.get("answers") or fixture is None:
            problems.append("answer_after_run_deadline is 0-60 seconds, on a step with answers, in a scenario with a fixture")
    if "write_before_answer" in step:
        writes = step["write_before_answer"]
        if not (isinstance(writes, dict) and writes and all(_workspace_path(p) and isinstance(t, str) for p, t in writes.items())):
            problems.append("write_before_answer maps workspace-relative paths (not under .git or .optimus) to text")
        if not step.get("answers"):
            problems.append("write_before_answer needs answers: it runs when a permission request arrives")
    if not (
        isinstance(step.get("answers", []), list)
        and all(isinstance(a, str) and (not a.startswith("kind:") or a[5:] in OPTION_KINDS) for a in step.get("answers", []))
    ):
        problems.append(f"answers is a list of optionIds or 'kind:<kind>' with a kind from {OPTION_KINDS}")
    stop = expect["stop"]
    if not (isinstance(stop, list) and len(stop) == 2 and isinstance(stop[0], str) and (stop[1] is None or isinstance(stop[1], str))):
        problems.append("stop is [stopReason, outcome], outcome null for a reply without one")
    if expect["usage"] not in USAGE:
        problems.append(f"usage is one of {USAGE}")
    files = expect.get("files", {})
    if not isinstance(files, dict) or not all(
        isinstance(path, str) and path and (text is None or (text == DIR) == path.endswith("/") and isinstance(text, str))
        for path, text in files.items()
    ):
        problems.append(f"files maps a file path to its text, a 'name/' path to {DIR!r}, or either to null (deleted)")
    if "options" in expect and not (isinstance(expect["options"], list) and all(isinstance(o, list) for o in expect["options"])):
        problems.append("options is a list of optionId:kind lists, one per permission request")
    text = expect.get("text", "")
    if not (isinstance(text, str) or (isinstance(text, list) and text and all(isinstance(t, str) and t for t in text))):
        problems.append("text is a string or a non-empty list of strings")
    if "explained" in expect and not (step["prompt"].startswith("/why") and _patterns(expect["explained"])):
        problems.append("explained is a non-empty list of regexes on a /why step")
    trace = expect.get("trace", [])
    if not (
        isinstance(trace, list)
        and all(
            isinstance(t, dict) and set(t) == {"message", "data"} and isinstance(t["message"], str) and isinstance(t["data"], dict)
            for t in trace
        )
    ):
        problems.append("trace is a list of {'message': text, 'data': {key: value}}")
    no_trace = expect.get("no_trace", [])
    if not (isinstance(no_trace, list) and all(isinstance(m, str) and m for m in no_trace)):
        problems.append("no_trace is a list of debug-trace messages")
    if "max_seconds" in expect and not (type(expect["max_seconds"]) in (int, float) and expect["max_seconds"] > 0):
        problems.append("max_seconds is a positive number")
    gaps = expect.get("gaps", {})
    if not (isinstance(gaps, dict) and set(gaps) <= set(GAPS) and all(isinstance(i, str) and ISSUE.fullmatch(i) for i in gaps.values())):
        problems.append(f"gaps maps one of {GAPS} to '#<issue>'")
    elif ("usage" in gaps and expect["usage"] != "reported") or ("max_seconds" in gaps and "max_seconds" not in expect):
        problems.append("a usage gap needs usage 'reported', and a max_seconds gap needs max_seconds")
    calls = expect["calls"]
    if not isinstance(calls, list):
        return [*problems, "calls is a list"]
    if "until_text" in step and not (
        step["prompt"] == "/memory"
        and isinstance(step["until_text"], str)
        and step["until_text"]
        and not calls
        and not step.get("answers")
        and "cancel" not in step
        and "background" not in expect
        and expect["stop"] == ["end_turn", None]
        and expect["usage"] == "none"
    ):
        problems.append("until_text requires /memory with text, no calls or answers, and a local reply")
    if "test_exit" in expect and (
        type(expect["test_exit"]) is not int or expect["test_exit"] not in (0, 1) or step.get("answers") != ["approve"]
    ):
        problems.append("test_exit is 0 or 1 on an approved prompt")
    if "background" in expect:
        if type(expect.get("test_exit")) is not int or expect["test_exit"] != 0:
            problems.append("background extraction requires a passing TEST")
        background = expect["background"]
        match = BACKGROUND_CALL.fullmatch(background) if isinstance(background, str) else None
        if match is None or step.get("answers") != ["approve"] or "cancel" in step:
            problems.append("background is 'extract_agent <case>' on an approved prompt")
        else:
            called[(match[1], "extract_agent")] += 1
    answers_due = (
        1 if step.get("cancel") == "on_permission" else len(step.get("answers", [])) if isinstance(step.get("answers", []), list) else 0
    )
    if calls.count(ANSWER) != answers_due:
        problems.append(f"calls needs one {ANSWER!r} per permission answer: {answers_due} here")
    chats = sum(1 for call in calls if isinstance(call, str) and call.startswith("chat "))
    models = expect.get("chat_models")
    if "chat_models" in expect and not (
        isinstance(models, list) and len(models) == chats and all(isinstance(m, str) and m for m in models)
    ):
        problems.append(f"chat_models needs one label per chat call: {chats} here")
    delayed = 0
    for call in calls:
        if call == ANSWER:
            continue
        match = CALL.fullmatch(call) if isinstance(call, str) else None
        if match is None:
            problems.append(f"call {call!r} is not 'systemone <case>', 'chat <case>' or {ANSWER!r}")
            continue
        kind, case = match.groups()
        replies = stub.get(case, {}).get(kind, [])
        position = called[(case, kind)]
        called[(case, kind)] += 1
        delayed += position < len(replies) and bool(replies[position].get("delay"))
    if step.get("cancel") == "in_model_call" and delayed != 1:
        problems.append("an in_model_call cancel needs exactly one delayed reply among the turn's calls")
    return problems


def unexplained(steps: list[dict[str, Any]], ran: dict[str, dict[str, Any]], index: int) -> list[str]:
    """Step `index`'s "explained" patterns that no page matches: its own text, or that of the /why steps right before it."""
    pages: list[str] = []
    for step in reversed(steps[: index + 1]):
        if not step.get("prompt", "").startswith("/why"):
            break
        pages.append(ran[step["id"]]["text"])
    return [pattern for pattern in steps[index]["expect"]["explained"] if not re.search(pattern, "\n".join(pages))]


def expected_files(scenario: dict[str, Any], seed: dict[str, str], index: int) -> dict[str, Any]:
    """The workspace expected after step `index`: the seed with every step's file changes applied in order."""
    folders = {f"{folder.as_posix()}/": DIR for path in seed for folder in PurePosixPath(path).parents if folder.name}
    files: dict[str, Any] = {**folders, **seed}
    for step in scenario["steps"][: index + 1]:
        for path, text in step.get("expect", {}).get("files", {}).items():
            if text is None:
                files.pop(path, None)
            else:
                files[path] = text
    return files
