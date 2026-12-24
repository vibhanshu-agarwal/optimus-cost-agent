"""Settle the held-out key of Plan 12.18 (Task 10) from two independent authors' answers, showing no answer.

What the pinned bytes or the independent Maven run decide is decided by them, also where both authors agree. What is left goes to a
third author as one closed choice per field. Whether the run agrees is filled in here, never by an author. Printed are the names of
questions and fields, digests and verdicts, never a value.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterator, Mapping, Sequence
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

from context_engine.dependency_evidence import MAX_PATHS
from context_engine.maven_model import parse_coordinate, project_pom
from tools.plan12_memory import m5a2_codec as codec2
from tools.plan12_memory import m5a2_evaluate as ev2
from tools.plan12_memory import m5a2_qualify as qualify
from tools.plan12_memory.m5a_evaluate import CENTRAL, Refused, Unprojected, _pom_url, sha256, strict_json, write_canonical

Answers = Mapping[str, Mapping[str, Any]]
RULINGS: Final = frozenset({"A", "B", "neither", "unclear"})
INDEXED: Final = frozenset({"coordinates", "edges", "runtime_scope_on_compile_edges"})  # a graph's list and the indexes into it
COMPARISON: Final = "actual_native_comparison"  # no author sees the Maven run, so none answers this
_DIGEST: Final = re.compile(r"hex:[0-9a-f]{64}")
_TIME: Final = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z")
_IDENTITY: Final = re.compile(r"[A-Za-z][\w.-]*:([\w.-]+):(\d[\w.-]*)")


def _pinned(loaded: ev2.Verified) -> tuple[set[str], str]:
    """The digests of everything an answer can quote, and all of its text."""
    texts = [*loaded.bodies.values(), *loaded.roots.values(), *loaded.control_bytes.values()]
    for control in loaded.controls.values():  # a control's own replies and files, as the product would read them
        texts += [text.encode("utf-8") for text in ev2._strings(control)]
    rows = " ".join(str(row.get("started_utc")) for row in loaded.index["exchanges"])
    return {sha256(text) for text in texts}, rows + "\n" + b"\n".join(texts).decode("utf-8", "replace")


def _of(part: str, seen: Mapping[str, Any], request: Any, body: str) -> Iterator[tuple[Any, Any]]:
    """What case 7 quotes of one reply, beside what that reply says there."""
    parsed = json.loads(body)
    if part == "batch":
        asked = [f"{one['package']['name']}:{one['version']}" for one in request["queries"]]
        yield seen[part]["empty_slot"], parsed["results"][asked.index(seen["empty_coordinate"])]
    elif part == "empty_singleton":
        yield seen[part]["body"], parsed
    else:
        yield seen["positive_ids_in_response_order"], [one["id"] for one in parsed["vulns"]]


def _cited(loaded: ev2.Verified, question: Mapping[str, Any], answer: Mapping[str, Any]) -> Iterator[tuple[str, Any, set[Any] | list[Any]]]:
    """Each digest and time that an answer quotes for a named source: its field, what it says, and what that source gives."""
    kind, inputs = str(question["mirrors"]), question["inputs"]
    if kind not in ("1", "3", "6", "7"):
        return
    replies = [(row["url"], None, row.get("body_sha256"), row.get("started_utc")) for row in loaded.index["exchanges"]]
    root = {sha256(loaded.roots[inputs["corpus_root"]])} if inputs.get("corpus_root") in loaded.roots else set()
    bodies = {}
    for control in (loaded.controls[name] for name in inputs.get("controls", [])):
        if control.get("kind") == "transport":
            bodies |= {sha256(str(row.get("reply_body")).encode()): row.get("reply_body") for row in control["payload"]}
            replies += [
                (row["url"], row["request"], sha256(str(row.get("reply_body")).encode()), row["observed_utc"]) for row in control["payload"]
            ]
        elif control.get("kind") == "reader" and "pom.xml" in control["payload"]["files"]:
            root = {sha256(control["payload"]["files"]["pom.xml"].encode())}

    def at(start: str, end: str = "") -> set[Any]:
        return {digest for url, _request, digest, _time in replies if url.startswith(start) and url.endswith(end)}

    def pom(identity: str) -> str:
        return _pom_url(parse_coordinate(identity))

    if kind == "1":
        parent = project_pom(loaded.roots[inputs["corpus_root"]]).parent
        group, artifact = answer["config_starter"].split(":")
        page = "https://start.spring.io/"
        sources = {
            "boot_parent": pom(f"{parent.group}:{parent.artifact}:{parent.version}") if parent else "",
            "cloud_bom": pom(answer["cloud_bom"]),
            "config_bom": pom(answer["config_bom"]),
            "config_starter": f"{CENTRAL}{group.replace('.', '/')}/{artifact}/",  # its version stands in the BOM alone
        }
        wanted = {name: at(start, ".pom") for name, start in sources.items()}
        wanted |= {f"{name}_sidecar": at(start, ".pom.sha1") for name, start in sources.items()}
        for name in ("config_starter", "config_starter_sidecar"):  # with two versions captured, nothing here says which one is managed
            wanted[name] = wanted[name] if len(wanted[name]) == 1 else set()
        wanted |= {
            "cloud_descriptor": root,
            "cloud_train_metadata": at(pom(answer["cloud_bom"]).rsplit("/", 2)[0] + "/maven-metadata.xml"),
            "initializr_capabilities": at(page, page),
            "initializr_dependencies": at(f"{page}dependencies?bootVersion=", f"={answer['boot']}"),
        }
        yield from (("evidence_sha256", said, wanted[name]) for name, said in answer["evidence_sha256"].items())
    elif kind == "3":
        yield from (("release_notes", n["note_sha256"], at(pom(n["starter"]), ".pom")) for n in answer["release_notes"] if n["note_sha256"])
    elif kind == "6":
        for name, said in answer["unmanaged"]["request_basis"].items():
            yield "unmanaged", said, root if name == "root" else at(pom(name), ".pom")
    elif kind == "7":
        seen = answer["live_observations"]
        for part, name in (("batch", None), ("positive_singleton", "positive_coordinate"), ("empty_singleton", "empty_coordinate")):
            package, version = seen[name].rsplit(":", 1) if name else ("", "")
            ask = {"package": {"ecosystem": "Maven", "name": package}, "version": version}
            found = [r for r in replies if r[0].endswith("/v1/query" if name else "/v1/querybatch") and (r[1] == ask or not name)]
            said = (seen[part]["response_sha256"], seen[part]["request_started_utc"])  # of one reply, not each of some reply
            yield "live_observations", said, {(digest, time) for _url, _request, digest, time in found}
            for _url, request, digest, time in found:
                if (digest, time) == said:  # what it quotes of that reply is there
                    yield from (("live_observations", one, [its]) for one, its in _of(part, seen, request, bodies[digest]))


def _paths(edges: Sequence[Sequence[Any]], here: int, target: int, walked: tuple[int, ...] = (0,)) -> Iterator[list[int]]:
    for source, following, *_scope in edges:
        if source == here and following not in walked:
            if following == target:
                yield [*walked, following]
            else:
                yield from _paths(edges, following, target, (*walked, following))


def _ran(loaded: ev2.Verified, question: Mapping[str, Any], answer: Mapping[str, Any]) -> bool:
    """Whether an independent run was made on a captured graph question's workspace and every one bears its answer out."""
    reports = [one for one in loaded.native.values() if one["workspace"] == question["inputs"]]
    try:
        pom = sha256(loaded.roots[question["inputs"]["corpus_root"]])
        inputs = ev2.native_inputs({"pom.xml": pom.removeprefix("hex:")})  # of the verified workspace, not of what the report says it read
        names, widened = answer["coordinates"], answer["runtime_scope_on_compile_edges"]
        edges = [  # an answer gives the declared scope and lists the edges that a runtime path narrows; the run has the latter
            SimpleNamespace(source=names[a], target=names[b], scope="runtime" if [a, b] in widened else scope)
            for a, b, scope in answer["edges"]
        ]
        graph = SimpleNamespace(nodes=names, edges=edges)
        return bool(reports) and all(ev2.native_agrees(one, inputs, graph) for one in reports)
    except IndexError, KeyError, TypeError, ValueError:
        return False


def refuted(loaded: ev2.Verified, name: str, answers: Answers, pinned: tuple[set[str], str]) -> set[str]:
    """The fields of one answer that a source contradicts:
    a digest, a time or an identity that no pinned byte gives, or a digest or a time of another source than the one the field names;
    another module, target or coordinate than the question asks for;
    a reference to another graph than the one beside it;
    a captured graph that is not the Maven run's, or one listed in another order than the rule's: the scorer reads it as the same graph,
    but every index into it is wrong;
    paths that are not all the paths of the graph beside them, or more than the product prints, and a conflict's that are none of them.
    """
    questions, digests, text = loaded.questions or {}, *pinned
    question, answer = questions[name], answers[name]
    out = set()
    for field, value in answer.items():
        for said in ev2._strings(value):
            identity = _IDENTITY.fullmatch(said)
            if (
                (_DIGEST.fullmatch(said) and said not in digests)
                or (_TIME.fullmatch(said) and said not in text)
                or (identity and not (identity[1] in text and identity[2] in text))
            ):
                out.add(field)
    try:
        out |= {field for field, said, gives in _cited(loaded, question, answer) if said not in gives}
    except KeyError, TypeError, ValueError, AttributeError:
        out |= {"evidence_sha256", "release_notes", "unmanaged", "live_observations"} & set(answer)
    if question["mirrors"] not in ("5", "8"):  # what the question asks is not the answer's to choose; 5's is a place in the graph, below
        out |= _differs(str(question["mirrors"]), answer, {key: ev2.asked({**question, **answer})[key] for key in answer})
    beside = f"cases.{qualify.graph_beside(questions, question)}.coordinates"
    if question["mirrors"] == "5" and answer.get("coordinates_ref") != beside:
        out.add("coordinates_ref")
    if question["mirrors"] == "6":
        out |= {half for half in ("managed", "unmanaged") if (answer.get(half) or {}).get("coordinates_ref") != beside}
    if question["mirrors"] == "4":
        names = answer.get("coordinates")
        out |= set() if isinstance(names, list) and names[1:] == sorted(map(str, names[1:])) else INDEXED
    if question["mirrors"] == "4" and "corpus_root" in question["inputs"]:
        out |= set() if _ran(loaded, question, answer) else INDEXED
    if question["mirrors"] == "8":  # the word that `settle` fills in stands beside graphs that the asked run bears out, or not at all
        graphs = {one: each for one, each in questions.items() if each["mirrors"] == "4" and "corpus_root" in each["inputs"]}
        run = loaded.native.get(question["inputs"]["ask"]["inputs.native"], {})
        same = run.get("workspace") in [each["inputs"] for each in graphs.values()]
        if not (same and all(_ran(loaded, each, answers[one]) for one, each in graphs.items())):
            out.add(COMPARISON)
    if question["mirrors"] == "5":
        graph = answers[str(qualify.graph_beside(questions, question))]
        try:
            target = min(
                at
                for at, one in enumerate(graph["coordinates"])
                if one.rsplit(":", 1)[0] == question["inputs"]["ask"]["paths.multiple_path_target"].rsplit(":", 1)[0]
            )
            every = sorted(_paths(graph["edges"], 0, target))
            same = (answer["paths"]["multiple_path_target"], answer["paths"]["all_for_target"]) == (target, every)
            same = same and len(every) <= MAX_PATHS
        except IndexError, KeyError, TypeError, ValueError:
            same = False
        out |= set() if same else {"paths"}
    if question["mirrors"] == "6":
        graph = answers[str(qualify.graph_beside(questions, question))]
        for half, field in (("managed", "representative_paths"), ("unmanaged", "prefixes")):
            try:
                key, links = answer[half]["key"], {(a, b) for a, b, *_scope in graph["edges"]}
                ends = {at for at, one in enumerate(graph["coordinates"]) if one.rsplit(":", 1)[0] == key}
                ends = {a for a, b in links if b in ends} if field == "prefixes" else ends
                same = all(one[0] == 0 and one[-1] in ends and set(pairwise(one)) <= links for one in answer[half][field])
            except IndexError, KeyError, TypeError, ValueError:
                same = False
            out |= set() if same else {half}
    return out


def _differs(kind: str, one: Mapping[str, Any], other: Mapping[str, Any]) -> set[str]:
    """The top-level fields on which two answers differ, in the scorer's own reading of each, labels included."""
    (left, left_bases), (right, right_bases) = ev2.split_bases(one), ev2.split_bases(other)
    fields = set(ev2.score_record(kind, left, right, codec2.SHAPES[kind], codec2.RULES)["differs"])
    for where in left_bases.keys() | right_bases.keys():
        if left_bases.get(where, ("",))[0] != right_bases.get(where, ("",))[0]:
            fields.add(re.split(r"[.\[]", where)[1])
    return fields


def faults(kind: str, answer: Mapping[str, Any]) -> list[str]:
    """The gates that an answer breaks by itself: its shape, its labels, the conventions it was written under."""
    try:
        return list(ev2.score(kind, answer, answer, codec2.SHAPES[kind], ev2.mirror_cell(kind))["gates"])
    except (Unprojected, KeyError, TypeError, ValueError, AttributeError) as error:
        return [f"unreadable: {type(error).__name__}"]


def settle(loaded: ev2.Verified, a: Answers, b: Answers, rulings: Mapping[str, Mapping[str, str]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The settled answers with what is still open, and the report. A question that no source and no ruling settles is dropped."""
    questions, pinned = loaded.questions or {}, _pinned(loaded)
    a, b = (
        {name: {**one, **({COMPARISON: ev2.NATIVE_SUPPORTED} if questions[name]["mirrors"] == "8" else {})} for name, one in each.items()}
        for each in (a, b)
    )
    states: dict[str, Any] = {}
    settled: dict[str, dict[str, Any]] = {}
    choices: dict[str, Any] = {}
    readable = {
        name
        for name in questions
        if not any(fault.startswith("unreadable") for one in (a, b) for fault in faults(str(questions[name]["mirrors"]), one[name]))
    }
    for name, question in sorted(questions.items(), key=lambda item: (item[1]["mirrors"] != "4", item[0])):
        if name not in readable:
            states[name] = "dropped: an answer that cannot be read"
            continue
        one, other = a[name], b[name]
        wrong_one, wrong_other = (refuted(loaded, name, {**each, **settled}, pinned) for each in (a, b))  # a path stands in the key's graph
        differs = _differs(str(question["mirrors"]), one, other)
        record, lost, left = dict(one), sorted(wrong_one & wrong_other), {}
        for field in sorted((differs | wrong_one | wrong_other) - set(lost)):
            ruling = "B" if field in wrong_one else "A" if field in wrong_other else rulings.get(name, {}).get(field)
            if ruling is None:
                left[field] = {"A": one.get(field), "B": other.get(field)}
            elif ruling not in ("A", "B"):
                lost.append(field)
            elif ruling == "B":
                record.pop(field, None)
                record |= {field: other[field]} if field in other else {}
        if lost:
            states[name] = f"dropped: {', '.join(lost)}"
        elif left:
            choices[name] = {"mirrors": question["mirrors"], "inputs": question["inputs"], "fields": left}
            states[name] = f"open: {', '.join(left)}"
        else:
            settled[name] = record
            states[name] = "settled" if differs else "same"
    if set(settled) == set(questions):  # a record mixed from two answers has to stand as a whole
        for name, question in questions.items():
            broken = sorted({*faults(str(question["mirrors"]), settled[name]), *refuted(loaded, name, settled, pinned)})
            if broken:
                states[name] = f"dropped: {', '.join(broken)}"
    whole = all(state in ("same", "settled") for state in states.values())
    forms = {name: {**questions[name], **settled[name]} for name in questions} if whole else {}
    report = {
        "questions": states,
        "whole": whole,
        "reached": qualify.reached(forms) if whole else None,
        "always_empty": _always_empty(forms),
    }
    return (settled if whole else choices), report


def _lists(value: Mapping[str, Any], where: str) -> Iterator[tuple[str, bool]]:
    for key, child in value.items():
        if isinstance(child, dict):
            yield from _lists(child, f"{where}.{key}")
        elif isinstance(child, list):
            yield f"{where}.{key}", bool(child)


def _always_empty(forms: Answers) -> list[str]:
    """The lists that no answer of a kind fills: what the key cannot show."""
    found = [one for form in forms.values() for one in _lists(form, str(form["mirrors"]))]
    return sorted({where for where, _filled in found} - {where for where, filled in found if filled})


def read_answers(path: Path, questions: Mapping[str, Any]) -> tuple[Answers, list[str]]:
    """One author's record: an answer to every question, with no part of a question in it. Beside them the questions the author left points open on."""
    try:
        record = strict_json(path.read_bytes())
    except ValueError as error:
        raise Refused(f"{path.name} is not strict JSON") from error
    if not isinstance(record, dict) or set(record) != {"answers", "open_points"}:
        raise Refused(f"{path.name} is not the answers beside the open points")
    answers, points = record["answers"], record["open_points"]
    if not isinstance(points, list) or not all(isinstance(one, dict) and str(one.get("question")) in questions for one in points):
        raise Refused(f"{path.name}: the open points do not each name a question")
    if not isinstance(answers, dict) or set(answers) != set(questions):
        raise Refused(f"{path.name} does not answer exactly the questions")
    if bad := sorted(name for name, one in answers.items() if not isinstance(one, dict) or set(one) & qualify.QUESTION_KEYS):
        raise Refused(f"{path.name}: not an answer alone: {bad}")
    return answers, sorted({str(one["question"]) for one in points})


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="m5a2_settle", description=__doc__.splitlines()[0] if __doc__ else None)
    for name in ("manifest", "contract", "kit", "a", "b"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--rulings", type=Path, help="the third author's {question: {field: A | B | neither | unclear}}")
    parser.add_argument("--reviewed", help="who reviewed what the authors left open, and when")
    parser.add_argument("--choices", type=Path, required=True, help="where the open fields go, for the third author alone")
    parser.add_argument("--key", type=Path, required=True, help="where the settled key goes, once it is whole")
    args = parser.parse_args(argv)
    if args.choices.exists() or args.key.exists():
        raise Refused("every run writes fresh files")
    loaded = ev2.load(args.manifest, args.contract, args.kit, Path.cwd())
    qualify.check_questions(loaded)
    questions = loaded.questions or {}
    rulings = strict_json(args.rulings.read_bytes()) if args.rulings else {}
    if not all(isinstance(one, dict) and set(one.values()) <= RULINGS for one in rulings.values()):
        raise Refused("the rulings are not one closed choice for each field")
    (a, open_a), (b, open_b) = read_answers(args.a, questions), read_answers(args.b, questions)
    if (open_a or open_b) and not args.reviewed:
        raise Refused(f"what the authors left open is not reviewed: {sorted({*open_a, *open_b})}")
    result, report = settle(loaded, a, b, rulings)
    report |= {"open_points": {"a": open_a, "b": open_b}, "reviewed": args.reviewed}
    if report["whole"]:
        report["gold_sha256"] = sha256(write_canonical(args.key, {"schema": qualify.GOLD_SCHEMA, "answers": result}))
    else:
        write_canonical(args.choices, result)
    print(json.dumps(report, indent=1, sort_keys=True))
    return 0 if report["whole"] and all(report["reached"].values()) else 1


if __name__ == "__main__":
    sys.exit(main())
