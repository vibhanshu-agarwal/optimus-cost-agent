"""The held-out questions of Plan 12.18 (Tasks 10 to 12): what they must be, the value-free preflight and the one opening.

Nothing here reads the sealed answers except `qualify`, once, after its opening record stands beside the key. No record this module
writes holds an answer: names of questions, fields and gates, and verdicts only.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import traceback
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any, Final

from packaging.utils import canonicalize_name

from context_engine.maven_model import parse_coordinate
from tools.plan12_memory import m5a2_codec as codec2
from tools.plan12_memory import m5a2_evaluate as ev2
from tools.plan12_memory import m5a_evaluate as m5a1
from tools.plan12_memory.m5a_evaluate import Refused, Unprojected, canonical, sha256, strict_json
from tools.testing import coverage_products, run_context

PREFLIGHT_SCHEMA: Final = "plan12-memory-m5a2.preflight.v1"
GOLD_SCHEMA: Final = "plan12-memory-m5a2.gold.v1"
CP3_SCHEMA: Final = "plan12-memory-m5a2.cp3.v1"
TIMING_SCHEMA: Final = "plan12-memory-m5a2.timing.v1"
RECEIPT_SCHEMA: Final = "plan12-memory-m5a2.receipt.v1"
QUALIFICATION_SCHEMA: Final = "plan12-memory-m5a2.qualification.v1"
CP3_PATH: Final = "reports/plan12-memory-m5a2/cp3.json"
QUESTION_KEYS: Final = frozenset({"mirrors", "inputs", "conventions_sha256"})
ROSTER: Final[Mapping[str, int]] = {**dict.fromkeys(ev2.PILOT_KINDS, 1), "2": 2, "4": 2, "impact": 2}
CANDIDATE: Final = ("src", "tools", "tests", "uv.lock", "pyproject.toml")  # the plan's set and what the runs before the opening execute
RECEIPTS: Final = ("acpx", "gateway", "native", "pilot", "redis", "reviews", "suite", "timing")
DATES_LIMIT: Final = (  # the operator accepted supplied dates on this condition
    "The support dates are made up and supplied with the questions, not read from Spring's pages: cases 1 and 2 and the support question"
    " show that dates are applied correctly, not that they are current."
)
NATIVE_EVIDENCE: Final = ("plain", "repository", "settings", "tool", "verbose")  # what the offline Maven run ran with and printed
RUNTIME_FLOOR: Final = 24
WARM_SECONDS: Final = 5


def candidate(repository: Path, commit: str = "HEAD") -> str:
    """One digest of every tracked byte a run executes or is pinned by. A record added elsewhere does not change it."""
    command = ["git", "-C", str(repository), "ls-tree", "-r", commit, "--", *CANDIDATE]
    return sha256(subprocess.run(command, capture_output=True, check=True).stdout)


def graph_beside(questions: Mapping[str, Mapping[str, Any]], form: Mapping[str, Any]) -> str | None:
    """The question for the graph that a path or conflict question's indexes stand in: the one on the same input."""
    inputs = {key: value for key, value in form["inputs"].items() if key != "ask"}
    return next((name for name, one in sorted(questions.items()) if one["mirrors"] == "4" and one["inputs"] == inputs), None)


def check_questions(loaded: ev2.Verified) -> None:
    """The questions' own rules, with no product call: the roster, no answer beside a question, each asked in full, every named
    input pinned, the conventions they were written under, and no reply captured after the evaluation date that can change."""
    questions = loaded.questions or {}
    served = {row.get("url") for row in loaded.index["exchanges"]}
    faults = []
    if Counter(str(form.get("mirrors")) for form in questions.values()) != Counter(ROSTER):
        faults.append("the kinds are not the roster's")
    for name, form in sorted(questions.items()):
        if set(form) != QUESTION_KEYS or not isinstance(form["inputs"], dict):
            faults.append(f"{name}: not a question alone")
            continue
        try:
            ev2.asked(form)
        except Unprojected as error:
            faults.append(f"{name}: {error}")
        if (str(form["mirrors"]) in ev2.ASKED) != ("ask" in form["inputs"]):
            faults.append(f"{name}: does not say what to ask")
        target = (form["inputs"].get("ask") or {}).get("target")
        lists = [one for one in target.values() if isinstance(one, list)] if isinstance(target, dict) else []
        if any(one != sorted({canonicalize_name(str(word)) for word in one}) for one in lists):  # an answer lists them so
            faults.append(f"{name}: a target that is not in the rule's order and spelling")
        if str(form["mirrors"]) in ("5", "6") and graph_beside(questions, form) is None:
            faults.append(f"{name}: no question for the graph its answer points into")
        controls = form["inputs"].get("controls", [])
        faults += [f"{name}: no pinned control {one}" for one in controls if one not in loaded.controls]
        root = form["inputs"].get("corpus_root")
        if root is not None and root not in loaded.roots and m5a1._pom_url(parse_coordinate(root)) not in served:
            faults.append(f"{name}: no captured workspace {root}")
        if ev2.form_binding(form, loaded.contract) != "PASS":
            faults.append(f"{name}: written under other conventions")
    if faults:
        raise Refused("the questions: " + "; ".join(faults))
    ev2.corpus_exchanges(loaded)


def reached(forms: Mapping[str, Mapping[str, Any]]) -> dict[str, bool]:
    """Whether each kind's records reach what its question is there for. The key's settling reads the same words from it."""
    by: dict[str, list[Mapping[str, Any]]] = {kind: [f for f in forms.values() if f["mirrors"] == kind] for kind in ev2.PILOT_KINDS}

    def some(kind: str, test: Any) -> bool:
        return any(test(form) for form in by[kind])

    def coded(domain: str, words: Any) -> set[str | None]:  # an author may write any word the scorer reads as the same
        return {codec2.code_for(domain, str(word)) for word in words}

    def two(test: Any) -> bool:
        return some("2", lambda f: bool(f["inputs"].get("unknown_starter")) and test(f))

    return {
        "1": some("1", lambda f: coded("recommendation", [f["recommendation"]]) == {"recommended"} and bool(f["config_starter"])),
        "2": two(lambda f: f["inputs"].get("outage") is True)
        and two(lambda f: coded("support_status", [f["cloud_support"]["status"]]) == {"stale"}),
        "3": some(
            "3", lambda f: any(coded("note_verdict", [n["verdict"]]) == {"deprecated"} and n["replacement"] for n in f["release_notes"])
        ),
        "4": some("4", lambda f: f["runtime_dependency_count"] >= RUNTIME_FLOOR and not f["frontier"]),
        "5": some("5", lambda f: bool(f["paths"]["direct"]) and bool(f["paths"]["multi_hop"])),
        "6": some(
            "6",
            lambda f: (
                len(f["unmanaged"]["versions"]) > 1
                and f["unmanaged"]["key"] in {stop["key"] for stop in f["unmanaged"]["frontier"]}
                and f["managed"]["conflict"] is False
                and bool(f["managed"]["management_source"] and f["managed"]["representative_paths"])
            ),
        ),
        "7": some("7", lambda f: {"matched", "no_match"} < coded("slot_status", f["live_observations"]["batch"]["slot_statuses"])),
        "8": some("8", lambda f: f["actual_native_comparison"] == ev2.NATIVE_SUPPORTED),
        "gradle-inventory": some("gradle-inventory", lambda f: bool(f["declarations"] and f["lock"] and f["unresolved"])),
        "uv-inventory": some("uv-inventory", lambda f: bool(f["target"]["groups"] and f["target"]["extras"] and f["frontier"])),
        "support": some("support", lambda f: f["unsupported_pairing"] != "none"),
        "impact": some("impact", lambda f: coded("impact_outcome", [f["outcome"]]) == {"uses"} and bool(f["types"] and f["properties"]))
        and some("impact", lambda f: coded("impact_outcome", [f["outcome"]]) == {"not_identified"}),
        "grounding": {"found", "unchecked", "other_version"}
        <= coded("import_state", (one["state"] for f in by["grounding"] for one in f["imports"])),
        "operations": some("operations", lambda f: bool(f["rows"])),
    }


def _where(error: BaseException) -> str:
    """An error by its type and the line that raised it: its own words can hold a value of an answer."""
    frame = traceback.extract_tb(error.__traceback__)[-1]
    return f"{type(error).__name__} at {Path(frame.filename).name}:{frame.lineno}"


def _records(loaded: ev2.Verified) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """The product's answer to every question that it can be asked, and each question's state."""
    questions = loaded.questions or {}
    full: dict[str, dict[str, Any]] = {}
    states = {}
    for name, question in sorted(questions.items(), key=lambda item: (item[1]["mirrors"] != "4", item[0])):
        given = dict(question)
        if question["mirrors"] in ("5", "6"):
            ref = {"coordinates_ref": f"cases.{graph_beside(questions, question)}.coordinates"}
            given |= ref if question["mirrors"] == "5" else {"managed": ref, "unmanaged": ref}
        try:
            full[name] = {**given, **ev2.project_form(loaded, given, {**questions, **full})}
        except Unprojected as error:
            states[name] = f"unprojected: {_where(error)}"
    for name, form in full.items():
        scored = ev2.evaluate_form(loaded, name, form, full)  # its own answer: a rule or a gate that it breaks by itself
        states[name] = "PASS" if scored["status"] == "PASS" else f"FAIL: {', '.join(scored['gates'])}"
    return full, states


def preflight(loaded: ev2.Verified, product_faults: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Whether the key may be opened, from the open side alone and as often as wanted. ``product_faults`` names the issue of each
    question that a product fault, already reproduced in public, keeps from an answer; it excuses that question and nothing else."""
    check_questions(loaded)
    excused = {name for name, issue in (product_faults or {}).items() if issue}
    full, states = _records(loaded)
    controls = ev2.regression_controls(loaded, full)
    kinds = reached(full)
    asked = {str(form["mirrors"]) for form in (loaded.questions or {}).values()}
    asked -= {str(form["mirrors"]) for name, form in (loaded.questions or {}).items() if name in excused}
    return {
        "schema": PREFLIGHT_SCHEMA,
        "manifest_sha256": loaded.manifest_sha256,
        "candidate": candidate(loaded.repository),
        "questions": states,
        "product_faults": dict(product_faults or {}),
        "reached": kinds,
        "controls": controls,
        "gold_opened": False,
        "passed": all(state == "PASS" for name, state in states.items() if name not in excused)
        and all(kinds[kind] for kind in asked)
        and bool(controls)
        and set(controls.values()) == {"PASS"},
    }


def _entry(loaded: ev2.Verified, entry: Any, label: str) -> bytes:
    """The bytes of one repository or kit pin, checked."""
    keys = set(entry) if isinstance(entry, dict) else set()
    path = ev2._relative(entry.get("path", entry.get("kit_path"))) if keys in (ev2.REPO_ENTRY, ev2.KIT_ENTRY) else None
    if path is None:
        raise Refused(f"{label} is not a pin")
    file = (loaded.repository if "path" in keys else loaded.kit.parent) / path
    data = file.read_bytes() if file.is_file() else None
    if data is None or sha256(data) != entry["sha256"]:
        raise Refused(f"{label}: missing or substituted")
    return data


def _receipt(loaded: ev2.Verified, name: str, entry: Any, digest: str) -> list[bytes]:
    """The evidence, still as it was, of one receipt of a released run on this candidate that passed."""
    receipt = strict_json(_entry(loaded, entry, f"receipt {name}"))
    if not isinstance(receipt, dict) or receipt.get("schema") != RECEIPT_SCHEMA or receipt.get("name") != name:
        raise Refused(f"receipt {name} is no {RECEIPT_SCHEMA} of that run")
    if receipt.get("candidate") != digest:
        raise Refused(f"receipt {name} is of another candidate")
    failed = name == "suite" and receipt.get("verdict") == "FAIL"  # one that stays a failure, if each part of it is judged
    if not (receipt.get("verdict") == "PASS" or failed) or not receipt.get("release"):
        raise Refused(f"receipt {name} shows no released run that passed")
    evidence = receipt.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise Refused(f"receipt {name} names no evidence")
    data = [_entry(loaded, one, f"receipt {name}'s evidence") for one in evidence]
    if name == "suite":
        _suite(loaded, data, receipt)
    return data


def _suite(loaded: ev2.Verified, evidence: Sequence[bytes], receipt: Mapping[str, Any]) -> None:
    """The coverage gate's report of the full suite, its coverage export, the session's own record and every test phase it recorded:
    one whole run of this candidate, bound by the repository's own rules, whose one allowed problem is a failed test with an issue."""
    try:
        report, coverage, record, phases = evidence
        ran, session = strict_json(report), strict_json(record)
        rows = [strict_json(line) for line in phases.splitlines()]
        folders = {Path(str(one.get("kit_path") or one.get("path"))).parent.name for one in receipt["evidence"][2:]}
        told = {row["node"] for row in rows if row["outcome"] == "failed"}  # not from the printed log: tests print runs of their own
        side = coverage_products.Side("suite", ran, coverage, (session,), str(receipt.get("utc_offset")))
        problems = coverage_products._side_problems(side, [])
        if told:  # that one alone: a coverage floor missed beside it reads otherwise
            problems = [one for one in problems if not one.startswith("suite: the gate failed (full suite exit 1),")]
        counts = (len({row["node"] for row in rows}), len(rows))
        if counts != (session["selected"], session["streams"]["phases"]) or folders != {session["run_id"]}:  # a phase names no run
            problems.append("the phases are not all of that session's")
        if candidate(loaded.repository, ran["run"]["git_head"]) != receipt["candidate"]:
            problems.append("the run was of another candidate")
    except (AttributeError, KeyError, TypeError, ValueError, subprocess.CalledProcessError) as error:
        raise Refused(f"receipt suite does not hold one whole run: {_where(error)}") from None
    issues = receipt.get("judged") or {}
    if (receipt["verdict"] == "FAIL") is not bool(told) or {run_context._node(one) for one in issues} != told:
        problems.append("its verdict is not the run's, or not each failed test is judged")
    if not all(re.search(r"#\d+", str(one)) for one in issues.values()):
        problems.append("a failed test is judged under no issue")
    if problems:
        raise Refused(f"receipt suite does not hold: {'; '.join(problems)}")


def _own_record(evidence: Sequence[bytes], schema: str, digest: str, label: str) -> dict[str, Any]:
    """The one record that a run wrote itself, of this candidate and passed: what it says, not what a receipt says about it."""
    try:
        [data] = evidence
        record = strict_json(data)
        if (record["schema"], record["candidate"], record["passed"]) == (schema, digest, True):
            return dict(record)
    except KeyError, TypeError, ValueError:
        pass
    raise Refused(f"the {label} run's own record does not show that it passed on this candidate")


def graph_question(loaded: ev2.Verified) -> Mapping[str, Any]:
    """The one graph question on a captured workspace: what the native run and the timing are about."""
    [graph] = [form for form in (loaded.questions or {}).values() if form["mirrors"] == "4" and "corpus_root" in form["inputs"]]
    return graph


def check_opening(loaded: ev2.Verified, cp3: Any) -> None:
    """Every condition that others than the preflight establish, read from their records and not from a claim."""
    if not isinstance(cp3, dict) or cp3.get("schema") != CP3_SCHEMA:
        raise Refused(f"{CP3_PATH} is not a {CP3_SCHEMA} record")
    digest, gold = candidate(loaded.repository), loaded.manifest.get("gold", {}).get("sha256")
    if gold is None or cp3.get("candidate") != digest:
        raise Refused("cp3.json is of another candidate, or no key is pinned")
    if changed := ev2._changed_files(loaded.repository, CANDIDATE):
        raise Refused(f"the checkout is not its candidate: {changed}")
    if DATES_LIMIT not in (said := loaded.contract.get("limits") or []):
        raise Refused("the contract does not say that the key rests on supplied dates")
    if cp3.get("limits") != said:
        raise Refused("the contract and cp3.json do not state the same limits of this key")
    custodian = cp3.get("custodian") or {}
    if (custodian.get("gold_sha256"), custodian.get("verdict")) != (gold, "valid"):
        raise Refused("the custodian has not found this key valid")
    approval = cp3.get("approval") or {}
    if approval.get("gold_sha256") != gold or not approval.get("words"):
        raise Refused("the operator has not approved this key")
    _entry(loaded, loaded.manifest["gold"], "the key")  # its digest alone: a key that is not there is not spent
    receipts, native = cp3.get("receipts") or {}, cp3.get("native") or {}
    if set(receipts) != set(RECEIPTS) or set(native) != set(NATIVE_EVIDENCE):
        raise Refused("cp3.json does not hold every receipt and the native run's evidence")
    for name in NATIVE_EVIDENCE:
        _entry(loaded, native[name], f"the native run's {name}")
    read = {name: _receipt(loaded, name, receipts[name], digest) for name in RECEIPTS}
    if not (_own_record(read["pilot"], ev2.REHEARSAL_SCHEMA, digest, "practice").get("pilot") or {}).get("passed"):
        raise Refused("the practice run's own record holds no practice set")
    timing = _own_record(read["timing"], TIMING_SCHEMA, digest, "timing")
    warm = timing.get("warm_seconds")
    if (
        not isinstance(warm, int | float)
        or timing.get("corpus_index_sha256") != loaded.contract["corpus_index_sha256"]
        or timing.get("root") != graph_question(loaded)["inputs"]["corpus_root"]
        or not 0 < warm <= WARM_SECONDS
    ):
        raise Refused("the timing run is not a warm walk of this graph within its limit")


def _lasting(file: IO[bytes], data: bytes) -> None:
    file.write(data)
    file.flush()
    os.fsync(file.fileno())


def _key_file(loaded: ev2.Verified) -> Path:
    return loaded.kit.parent / ev2._relative(loaded.manifest["gold"]["kit_path"])  # type: ignore[operator,no-any-return]


def _open(loaded: ev2.Verified, cp3: Any) -> Any:
    """Spend the key, then read what it says, if every condition still holds after the preflight and the key's own bytes are in hand.
    The record stands beside the key, so every checkout and every output folder sees it."""
    check_opening(loaded, cp3)
    pin, key = loaded.manifest["gold"], _key_file(loaded)
    data = _entry(loaded, pin, "the key")
    record = {"gold_sha256": pin["sha256"], "manifest_sha256": loaded.manifest_sha256, "candidate": cp3["candidate"]}
    try:
        with key.with_name(f"opened-{pin['sha256'].removeprefix('hex:')}.json").open("xb") as file:
            _lasting(file, canonical(record))
    except FileExistsError as error:
        raise Refused("this key has been opened: there is no second opening") from error
    try:
        gold = strict_json(data)
    except ValueError:
        return None
    answers = gold.get("answers") if isinstance(gold, dict) and gold.get("schema") == GOLD_SCHEMA else None
    whole = isinstance(answers, dict) and set(answers) == set(loaded.questions or {})
    return answers if whole and all(isinstance(one, dict) and not set(one) & QUESTION_KEYS for one in answers.values()) else None


def qualify(loaded: ev2.Verified, cp3: Any, output: Path) -> dict[str, Any]:
    """The one opening. Everything that can refuse does so first, a place for the report included; after it, whatever happens is a
    result. Each one is a line in the journal beside ``output`` before the next question is scored, and no line is written twice."""
    check_opening(loaded, cp3)
    if output.resolve().parent == _key_file(loaded).resolve().parent:
        raise Refused("the report does not go beside the key: its name could stand for the opening record")
    ready = preflight(loaded, cp3.get("product_faults"))
    if not ready["passed"]:
        raise Refused("the preflight does not pass: " + json.dumps({k: ready[k] for k in ("questions", "reached")}, sort_keys=True))
    questions = loaded.questions or {}
    results: dict[str, dict[str, Any]] = {}
    report = {
        "schema": QUALIFICATION_SCHEMA,
        "manifest_sha256": loaded.manifest_sha256,
        "gold_sha256": loaded.manifest["gold"]["sha256"],
        "candidate": cp3["candidate"],
        "limits": loaded.contract["limits"],
        "preflight": ready,
        "gold_opened": False,
        "key": "not read",
        "questions": results,
        "verdict": "INCOMPLETE: the run ended before its last question",
        "passed": False,
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as file, output.with_name(output.name + "l").open("xb") as journal:

        def note(**now: Any) -> None:
            _lasting(journal, json.dumps(now, sort_keys=True).encode() + b"\n")

        try:
            note(gold_sha256=report["gold_sha256"], candidate=report["candidate"], state="opening")
            answers = _open(loaded, cp3)
            report |= {"gold_opened": True, "key": "read" if answers is not None else "not the pinned record of an answer to each question"}
            note(key=report["key"])
            forms = {name: {**questions[name], **answers[name]} for name in questions} if answers is not None else {}
            for name, form in sorted(forms.items()):
                try:
                    scored = ev2.evaluate_form(loaded, name, form, forms)
                    results[name] = {key: scored[key] for key in ("status", "gates", "differs")}
                except Unprojected as error:
                    results[name] = {"status": "FAIL", "gates": ["unprojected"], "differs": [], "error": _where(error)}
                except (Exception, SystemExit) as error:  # noqa: BLE001 - the key is spent: a crash or a refusal is this question's result
                    results[name] = {"status": "ERROR", "gates": ["evaluator"], "differs": [], "error": _where(error)}
                note(question=name, **results[name])
            passed = bool(results) and all(result["status"] == "PASS" for result in results.values())
            report |= {"passed": passed, "verdict": "QUALIFIED" if passed else "NOT QUALIFIED until each failure is attributed"}
            note(verdict=report["verdict"])
        finally:
            _lasting(file, canonical(report))
    return report


def read_cp3(repository: Path) -> Any:
    """The checkpoint's record, as tracked."""
    try:
        data = ev2._head_blob(repository, CP3_PATH)
    except subprocess.CalledProcessError as error:
        raise Refused(f"no {CP3_PATH} is committed: nothing is opened") from error
    if (repository / CP3_PATH).read_bytes() != data:
        raise Refused(f"{CP3_PATH} is not the tracked bytes at HEAD")
    return strict_json(data)


__all__: Sequence[str] = ["candidate", "check_opening", "check_questions", "preflight", "qualify", "reached", "read_cp3"]
