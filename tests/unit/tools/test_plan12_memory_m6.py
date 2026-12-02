"""Plan 12.16 Task 3: the M6 evaluation driver (tools/plan12_memory/m6_evaluate.py).

The controls replay through the real producers on the real, pinned inputs. Nothing here reads the held-out gold: the sealed
cases' replay is stubbed where a test needs one, and qualification runs on a fake contract and a fake gold in tmp_path.
"""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tools.plan12_memory import m6_evaluate as ev

REPOSITORY = Path(__file__).resolve().parents[3]
CONTRACT = REPOSITORY / "reports" / "plan12-memory-m6" / "evaluation-contract.json"


@pytest.fixture(scope="module")
def loaded() -> dict[str, Any]:
    return ev.load(CONTRACT, REPOSITORY)


def test_verification_refuses_a_changed_input_digest(tmp_path: Path) -> None:
    contract = json.loads(CONTRACT.read_bytes())
    contract["inputs"][2]["sha256"] = "hex:" + "0" * 64
    changed = tmp_path / "contract.json"
    changed.write_text(json.dumps(contract), encoding="utf-8")
    with pytest.raises(ev.Refused, match="controls.json is not the pinned input"):
        ev.load(changed, REPOSITORY)


def test_verification_refuses_changed_input_bytes(tmp_path: Path) -> None:
    for entry in json.loads(CONTRACT.read_bytes())["inputs"]:
        target = tmp_path / entry["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((REPOSITORY / entry["path"]).read_bytes())
    gates = tmp_path / "reports/plan12-memory-m6/sealed-set/gates.json"
    gates.write_bytes(gates.read_bytes().replace(b"Never reopen", b"Never re-open"))
    with pytest.raises(ev.Refused, match="gates.json is not the pinned input"):
        ev.load(CONTRACT, tmp_path)


def test_the_controls_replay_through_the_producers_and_match(loaded: dict[str, Any], tmp_path: Path) -> None:
    """The real rehearsal path on the real files: adapter, runner, extractor factory, commands and store service."""
    xr = loaded["schema"]["x-replay"]
    for case in loaded["controls"]["cases"]:
        actual = ev.parse_readback(ev.replay_case(case, xr, tmp_path), loaded["schema"])
        assert ev.compare(case["expected"], actual) == [], case["case_id"]


def test_the_controls_still_match_when_each_job_s_hand_off_is_slow(loaded: dict[str, Any], tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP2 resume #2, major 2: a worker delayed between taking a job and running it is still unfinished, so the replay
    never samples the store early (control C04's one unreproduced mismatch)."""
    import time

    from optimus.usage import turn_settlement

    start = turn_settlement.Invocation.start

    def slow(self: Any) -> bool:
        time.sleep(0.3)  # longer than the settle loop's quiet window
        return start(self)

    monkeypatch.setattr(turn_settlement.Invocation, "start", slow)
    xr = loaded["schema"]["x-replay"]
    for case in loaded["controls"]["cases"]:
        actual = ev.parse_readback(ev.replay_case(case, xr, tmp_path), loaded["schema"])
        assert ev.compare(case["expected"], actual) == [], case["case_id"]


def test_an_item_id_that_does_not_reproduce_stops_naming_the_item(loaded: dict[str, Any], tmp_path: Path) -> None:
    xr = copy.deepcopy(loaded["schema"]["x-replay"])
    xr["items"]["b"]["id"] = "m-0000000000000b0b"
    case = loaded["controls"]["cases"][1]  # C02: one admission of b
    with pytest.raises(ev.ReplayError, match=r"ItemIdentity: .*admission b did not produce m-0000000000000b0b"):
        ev.replay_case(case, xr, tmp_path)


def test_the_rehearsal_writes_digests_but_no_sealed_read_back(loaded: dict[str, Any], tmp_path: Path,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    controls = {case["case_id"]: case["expected"] for case in loaded["controls"]["cases"]}
    synthetic = controls["C04"]  # gold-shaped, with arm orders and a prune entry

    def replay(case: dict[str, Any], _xr: Any, _work: Path) -> dict[str, Any]:
        return copy.deepcopy(controls.get(case["case_id"], synthetic))

    monkeypatch.setattr(ev, "replay_case", replay)
    _repo(tmp_path)
    report = ev.rehearsal(loaded, tmp_path, tmp_path)
    assert report["controls_pass"] and report["gold_read"] is False
    assert set(report["sealed"]) == {case["case_id"] for case in loaded["trajectories"]["cases"]}
    for row in report["sealed"].values():
        assert set(row) == {"replayed", "error", "readback_sha256"}
        assert row == {"replayed": True, "error": None, "readback_sha256": ev.sha256(ev.canonical(synthetic))}
    sealed_bytes = ev.canonical(report["sealed"]).decode()
    assert '"b"' not in sealed_bytes and "/forget" not in sealed_bytes and "baseline" not in sealed_bytes
    assert report["sealed_summary"] == {"replayed": 25, "failed": 0, "errors": {}}


def test_the_rehearsal_records_a_sealed_failure_by_class_only(loaded: dict[str, Any], tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    controls = {case["case_id"]: case["expected"] for case in loaded["controls"]["cases"]}

    def replay(case: dict[str, Any], _xr: Any, _work: Path) -> dict[str, Any]:
        if case["case_id"] == "T20":
            raise ev.ReplayError("ItemIdentity", "u differs")
        return copy.deepcopy(controls.get(case["case_id"], controls["C02"]))

    monkeypatch.setattr(ev, "replay_case", replay)
    _repo(tmp_path)
    report = ev.rehearsal(loaded, tmp_path, tmp_path)
    assert report["sealed"]["T20"] == {"replayed": False, "error": "ItemIdentity", "readback_sha256": None}
    assert report["sealed_summary"] == {"replayed": 24, "failed": 1, "errors": {"ItemIdentity": 1}}


def test_the_fuzz_detects_every_mutation_class(loaded: dict[str, Any]) -> None:
    schema = loaded["schema"]
    cases = loaded["controls"]["cases"]
    for case in cases:
        assert ev.compare(case["expected"], ev.parse_readback(copy.deepcopy(case["expected"]), schema)) == []
    result = ev.fuzz(cases, schema)
    assert set(result["classes"]) == {"identity", "membership", "types", "order", "ties", "serialized"}
    assert all(entry["mutations"] > 0 and entry["detected"] == entry["mutations"] for entry in result["classes"].values())
    assert result["all_detected"] and not result["missed"]
    # both halves carry weight: some mutations are caught only by the comparator, others only by the parser
    parsed = rejected = 0
    for case in cases:
        for _kind, mutated in ev.mutations(case["expected"]):
            try:
                ev.parse_readback(mutated, schema)
                parsed += 1
            except ValueError:
                rejected += 1
    assert parsed > 0 and rejected > 0


def test_without_the_comparator_the_fuzz_fails(loaded: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    """Revert check: with the comparator reporting nothing, the mutations the parser accepts go undetected."""
    monkeypatch.setattr(ev, "compare", lambda _expected, _actual: [])
    result = ev.fuzz(loaded["controls"]["cases"], loaded["schema"])
    assert not result["all_detected"] and result["missed"]


def test_the_parser_refuses_non_json_types(loaded: dict[str, Any]) -> None:
    expected = copy.deepcopy(loaded["controls"]["cases"][2]["expected"])  # C03
    expected["items"]["b"][2] = 256.0
    with pytest.raises(ValueError):
        ev.parse_readback(expected, loaded["schema"])
    expected["items"]["b"][2] = True
    with pytest.raises(ValueError):
        ev.parse_readback(expected, loaded["schema"])


def test_the_reader_refuses_a_required_optional_version_that_is_not_eligible(loaded: dict[str, Any]) -> None:
    """Task 6 preflight (Codex, round 139): the gates would silently ignore a required optional version outside the case's
    eligible optional order, so the shared reader refuses it; an eligible one still parses."""
    expected = copy.deepcopy(next(case["expected"] for case in loaded["controls"]["cases"] if case["expected"]["baseline"][0]))
    eligible = expected["baseline"][0][0]
    ev.parse_readback({**expected, "required_optional": [eligible]}, loaded["schema"])
    outside = next(ref for ref in ("a", "b", "c", "d", "f", "i", "k", "p", "u") if ref not in expected["baseline"][0])
    with pytest.raises(ValueError, match="eligible optional order"):
        ev.parse_readback({**expected, "required_optional": [outside]}, loaded["schema"])


def test_canonical_bytes_round_trip(tmp_path: Path) -> None:
    value = {"z": [3, {"b": None, "a": "é"}], "a": True}
    data = ev.write_canonical(tmp_path / "out.json", value)
    assert data == (tmp_path / "out.json").read_bytes() == ev.canonical(json.loads(data))
    assert data.endswith(b"}\n") and data.isascii() and data.index(b'"a"') < data.index(b'"z"')
    assert data == (json.dumps(value, indent=1, sort_keys=True, ensure_ascii=True) + "\n").encode()


def test_templates_expand_in_place_and_repeat_substitutes_in_order(loaded: dict[str, Any]) -> None:
    xr = loaded["schema"]["x-replay"]
    events = ev.expand(["one", ["repeat", "inspect", [["10:1", 5], ["11:1", 6]]], ["forget", "b"]], xr["templates"])
    assert events[0] == xr["templates"]["one"]
    assert [e[1] for e in events[1:3]] == ["10:1", "11:1"] and [e[6] for e in events[1:3]] == [5, 6]
    assert events[3] == ["forget", "b"]


def test_artifact_bytes_follow_rule_four(loaded: dict[str, Any]) -> None:
    xr = loaded["schema"]["x-replay"]
    text = ev.artifact_text(2, ["approved", ["b", "d"], ["x", "y"], ["src/gauge.py"]], xr["items"], xr["checks"])
    assert text == ("Inspection draft 2.\n[memory:m-72139ed2fe04ec24@1]\n[memory:m-bcdb2f6daf9e9a36@1]\nREAD src/gauge.py\n"
                    "TEST pytest tests/test_lens.py\nTEST pytest tests/test_rim.py\n")


# --- qualification, on a fake contract and a fake gold ------------------------------------------------------------------------

def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git = lambda *args: subprocess.run(["git", "-c", "init.defaultBranch=main", *args], cwd=path, check=True,  # noqa: E731
                                       capture_output=True, stdin=subprocess.DEVNULL)
    git("init", "-q")
    (path / "tracked.txt").write_text("clean\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=m6", "-c", "user.email=m6@example.invalid", "commit", "-q", "-m", "clean")
    return path


def _fake(loaded: dict[str, Any], tmp_path: Path, *, gold_digest: str | None = None) -> tuple[dict[str, Any], Path, Path, Path]:
    repo = _repo(tmp_path / "repo")
    controls = {case["case_id"]: case["expected"] for case in loaded["controls"]["cases"]}
    gold_path = tmp_path / "held" / "gold.json"
    gold_path.parent.mkdir()
    gold_path.write_bytes(ev.canonical({"cases": {case["case_id"]: controls["C03"] for case in loaded["trajectories"]["cases"]}}))
    fake = copy.deepcopy(dict(loaded))
    fake["contract"]["custody"]["gold"] = {"path": str(gold_path), "sha256": gold_digest or ev.sha256(gold_path.read_bytes())}
    return fake, repo, gold_path, tmp_path / "out" / "qualification.json"


def _replay(loaded: dict[str, Any], seen: list[tuple[str, bool]], opening: Path, *, broken: str | None = None) -> Any:
    controls = {case["case_id"]: case["expected"] for case in loaded["controls"]["cases"]}

    def replay(case: dict[str, Any], _xr: Any, _work: Path) -> dict[str, Any]:
        seen.append((case["case_id"], opening.exists()))
        out = copy.deepcopy(controls.get(case["case_id"], controls["C03"]))
        if case["case_id"] == broken:
            out["prune_at_clock"] = ["d"]
        return out

    return replay


def test_qualification_refuses_a_dirty_checkout(loaded: dict[str, Any], tmp_path: Path) -> None:
    fake, repo, _gold, out = _fake(loaded, tmp_path)
    (repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    opening = out.with_name("opening.json")
    with pytest.raises(ev.FreshRefused, match="uncommitted"):
        ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, [], opening))
    assert not opening.exists() and not out.exists()


def test_qualification_writes_the_opening_before_reading_the_gold(loaded: dict[str, Any], tmp_path: Path,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    fake, repo, gold, out = _fake(loaded, tmp_path)
    opening = out.with_name("opening.json")
    reads: list[bool] = []
    original = Path.read_bytes

    def read_bytes(self: Path) -> bytes:
        if self == gold:
            reads.append(opening.exists())
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    seen: list[tuple[str, bool]] = []
    report = ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, seen, opening))
    assert reads == [True]  # read once, after the durable opening record
    assert [s for s in seen if s[0].startswith("C")] == [(c, False) for c in ("C01", "C02", "C03", "C04")]  # controls first, unopened
    assert all(state for case_id, state in seen if case_id.startswith("T")) and len(seen) == 29
    record = json.loads(original(opening))
    assert record["schema"] == ev.OPENING_SCHEMA and record["gold_sha256"] == fake["contract"]["custody"]["gold"]["sha256"]
    assert report["gold_opened"] and all(row["differences"] == [] for row in report["cases"].values())
    assert json.loads(original(out))["gold_opened"] is True
    gates = {row["id"]: row["status"] for row in report["gates"]}
    assert gates["paired-comparison"] == "PASS" and gates["plan125-replay"] == "UNRUN"
    assert gates["competition-aggregate"] == "FAIL"  # the fake gold requires nothing, so strength serves no more than baseline


def test_qualification_refuses_a_second_opening(loaded: dict[str, Any], tmp_path: Path) -> None:
    fake, repo, _gold, out = _fake(loaded, tmp_path)
    opening = out.with_name("opening.json")
    ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, [], opening))
    out.unlink()  # even with the report gone, the opening record refuses a second use
    seen: list[tuple[str, bool]] = []
    with pytest.raises(ev.FreshRefused, match="never reopened"):
        ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, seen, opening))
    assert seen == [] and not out.exists()


def test_the_opening_is_bound_to_the_gold_not_the_report_path(loaded: dict[str, Any], tmp_path: Path) -> None:
    """Codex CP2 review, new 3 and resume #1: the opening record sits in the gold's custody, named by its full digest, so a
    second run with another output, or from another worktree, is refused before the gold is read."""
    fake, repo, gold, out = _fake(loaded, tmp_path)
    probe = tmp_path / "unused-opening"
    first = ev.qualification(fake, repo, out, tmp_path, replay=_replay(loaded, [], probe))
    gold_hex = fake["contract"]["custody"]["gold"]["sha256"].rsplit(":", 1)[-1]
    assert first["gold_opened"] and (gold.parent.parent / f"gold-opening-{gold_hex}.json").exists()
    other = _repo(tmp_path / "another-worktree")
    for repository, output in ((repo, out.with_name("another.json")), (other, tmp_path / "elsewhere" / "q.json")):
        seen: list[tuple[str, bool]] = []
        with pytest.raises(ev.FreshRefused, match="never reopened"):
            ev.qualification(fake, repository, output, tmp_path, replay=_replay(loaded, seen, probe))
        assert seen == []


def test_unmeasured_hard_gates_withhold_eligibility(loaded: dict[str, Any], tmp_path: Path) -> None:
    """Codex CP2 review, new 4: the driver cannot measure every hard gate, so it never returns an eligible decision alone."""
    fake, repo, _gold, out = _fake(loaded, tmp_path)
    opening = out.with_name("opening.json")
    report = ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, [], opening))
    external = {row["id"] for row in report["gates"] if row["class"] == "hard" and row["status"] == "UNRUN"}
    assert external and set(report["external_hard_gates"]) == external
    assert report["decision"] in ("awaiting-external-gates", "delivery-blocked")
    assert report["decision"] == ("delivery-blocked" if report["measured_decision"] == "delivery-blocked" else "awaiting-external-gates")
    trimmed = copy.deepcopy(fake)
    trimmed["contract"]["gates"] = [g for g in fake["contract"]["gates"] if g["id"] not in external]
    alone = ev.gates(trimmed["contract"], {}, {}, {})
    assert alone["external_hard_gates"] == [] and alone["decision"] == alone["measured_decision"]  # all measured: the driver decides


def test_qualification_refuses_a_gold_digest_mismatch(loaded: dict[str, Any], tmp_path: Path) -> None:
    fake, repo, _gold, out = _fake(loaded, tmp_path, gold_digest="hex:" + "1" * 64)
    opening = out.with_name("opening.json")
    seen: list[tuple[str, bool]] = []
    with pytest.raises(ev.FreshRefused, match="not the contract's"):
        ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, seen, opening))
    assert opening.exists()  # spent: the opening stays recorded however the run ends
    report = json.loads(out.read_bytes())
    assert report["gold_opened"] and "not the contract's" in report["stopped"] and "cases" not in report
    assert not [case_id for case_id, _ in seen if case_id.startswith("T")]


def test_a_failed_control_stops_before_the_opening(loaded: dict[str, Any], tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    fake, repo, gold, out = _fake(loaded, tmp_path)
    opening = out.with_name("opening.json")
    original = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("the gold was read") if self == gold else original(self))
    with pytest.raises(ev.FreshRefused, match="was not opened"):
        ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=_replay(loaded, [], opening, broken="C02"))
    report = json.loads(original(out))
    assert not opening.exists() and report["gold_opened"] is False and report["controls"]["C02"]["differences"] == ["prune_at_clock"]


def test_qualification_binds_its_tested_source_and_refuses_a_change_during_the_run(loaded: dict[str, Any], tmp_path: Path,
                                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP3 review, new 1: the opening record and report bind what the run executes (including imported test fixtures);
    a change before the report is accepted refuses it. New 7: each qualification replays in a fresh work directory."""
    fake, repo, _gold, out = _fake(loaded, tmp_path)
    opening = out.with_name("opening.json")
    works: list[Path] = []
    replay = _replay(loaded, [], opening)

    def recording(case: dict[str, Any], xr: Any, work: Path) -> dict[str, Any]:
        works.append(work)
        return replay(case, xr, work)

    bindings = iter([{"objects": {"src": "a"}}, {"objects": {"src": "b"}}])  # changed between the opening and the report
    monkeypatch.setattr(ev, "tested_source", lambda _repo, only=None, commit="HEAD": next(bindings))
    with pytest.raises(ev.FreshRefused, match="tested source changed"):
        ev.qualification(fake, repo, out, tmp_path, opening=opening, replay=recording)
    assert json.loads(opening.read_bytes())["tested_source"] == {"objects": {"src": "a"}}
    refused = json.loads(out.read_bytes())  # Codex CP3 resume #2, finding 2: a refused report carries no decision
    assert "stopped" in refused and "decision" not in refused
    assert works and all(w.parent == tmp_path and w.name.startswith("m6-q-") for w in works)


def test_the_binding_resolves_from_the_starting_commit_and_ignores_published_evidence(tmp_path: Path) -> None:
    """Codex CP3 resume #1, majors 1-2: objects come from the commit the run started on, the reports folder is bound only
    through the contract and its pinned inputs (publishing qualification.json beside them changes nothing), and the installed
    environment is part of the binding."""
    repo = _repo(tmp_path / "repo")
    (repo / "reports" / "plan12-memory-m6" / "sealed-set").mkdir(parents=True)
    (repo / "reports" / "plan12-memory-m6" / "evaluation-contract.json").write_text("{}", encoding="utf-8")
    (repo / "reports" / "plan12-memory-m6" / "sealed-set" / "schema.json").write_text("{}", encoding="utf-8")
    git = lambda *args: subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, stdin=subprocess.DEVNULL)  # noqa: E731
    git("add", ".")
    git("-c", "user.name=m6", "-c", "user.email=m6@example.invalid", "commit", "-q", "-m", "inputs")
    start = git("rev-parse", "HEAD").stdout.decode().strip()
    bound = ev.tested_source(repo, commit=start)
    assert bound["objects"] == {p: "git:" + git("rev-parse", f"{start}:{p}").stdout.decode().strip() for p in bound["objects"]}
    assert "reports/plan12-memory-m6/evaluation-contract.json" in bound["objects"] and bound["environment"].startswith("hex:")
    assert not any(p == "reports/plan12-memory-m6" for p in bound["objects"])
    (repo / "reports" / "plan12-memory-m6" / "qualification.json").write_text("{}", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=m6", "-c", "user.email=m6@example.invalid", "commit", "-q", "-m", "evidence")
    assert ev.tested_source(repo, only=bound["objects"], commit="HEAD") == bound  # an evidence-only commit keeps the binding
    assert ev.tested_source(repo, only=bound["objects"], commit=start) == bound

