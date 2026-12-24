"""Plan 12.18 Task 9: the M5a successor evaluator. Slice 1a: verified loading, the manifest anchor and refusals
(Fable 5.2 design review of round 158, findings 1, 6, 7 and 8)."""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from context_engine import gradle_dependency
from context_engine.dependency_evidence import SUPPORT_SCHEMA
from tests.unit.tools import test_coverage_products as products
from tools.plan12_memory import m5a2_codec as codec2
from tools.plan12_memory import m5a2_evaluate as ev2
from tools.plan12_memory import m5a2_qualify as qualify
from tools.plan12_memory import m5a2_settle as settling
from tools.plan12_memory import m5a_evaluate as ev1
from tools.plan12_memory.m5a_codec import Rule

MANIFEST = "tests/fixtures/plan12_memory_m5a2/evaluation-manifest.json"
BODY = b"<project><groupId>org.x</groupId></project>"


def _hex(data: bytes) -> str:
    return "hex:" + hashlib.sha256(data).hexdigest()


def _write(path: Path, data: bytes) -> dict[str, str]:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {"sha256": _hex(data)}


CENTRAL = "https://repo1.maven.org/maven2/"
AT = "2026-12-11T10:00:00.000000Z"


def _world(
    tmp: Path,
    *,
    rows: list[tuple[str, int, bytes | None]] | None = None,
    control_files: dict[str, dict[str, Any]] | None = None,
    roots: dict[str, str] | None = None,
    **change: Any,
) -> tuple[Path, Path, dict[str, Any]]:
    """A repository with a successor manifest pinning a corpus of GET `rows` (url, status, body or None) and the kit holding
    their bodies and the `control_files`. ``change`` replaces top-level manifest keys (None deletes one); the manifest is last."""
    repo, kit = tmp / "repo", tmp / "kit"
    rows = [(f"{CENTRAL}org/x/a/1/a-1.pom", 200, BODY)] if rows is None else rows
    controls = {"osv-a": {"schema": ev1.CONTROL_SCHEMA, "kind": "transport", "name": "osv-a", "payload": []}}
    controls = controls if control_files is None else control_files
    exchanges = []
    for i, (url, status, data) in enumerate(rows):
        row: dict[str, Any] = {"method": "GET", "url": url, "status": status, "started_utc": AT}
        if data is None:
            row.update(body_sha256=_hex(b""), body_path=None)
        else:
            row.update(body_sha256=_write(kit / "bodies" / str(i), data)["sha256"], body_path=f"bodies/{i}")
        exchanges.append(row)
    index_bytes = ev1.canonical({"schema": ev2.INDEX_SCHEMA, "exchanges": exchanges, "workspace_roots": roots or {}})
    contract = {
        "schema": ev2.CONTRACT_SCHEMA,
        "corpus_index_sha256": _hex(index_bytes),
        "operation_table": json.loads(json.dumps(codec2.OPERATION_TABLE)),
        "conventions": json.loads(json.dumps(codec2.CONVENTIONS)),
        "evaluation_date_utc": "2026-12-11",
        "cutoff_utc": "2026-12-11T12:00:00+00:00",
    }
    support = ev1.canonical({"schema": SUPPORT_SCHEMA, "rows": []})
    manifest: dict[str, Any] = {
        "schema": ev2.MANIFEST_SCHEMA,
        "codec": "git:" + "c" * 40,
        "contract": {"path": "fixtures/contract.json", **_write(repo / "fixtures" / "contract.json", ev1.canonical(contract))},
        "corpus_index": {"path": "fixtures/index.json", **_write(repo / "fixtures" / "index.json", index_bytes)},
        "frontier_witness": {"path": "fixtures/witness.json", **_write(repo / "fixtures" / "witness.json", ev1.canonical({"cases": {}}))},
        "support": {"path": "fixtures/support.json", **_write(repo / "fixtures" / "support.json", support)},
        "controls": {
            name: {"kit_path": f"kit/controls/{name}.json", **_write(kit / "controls" / f"{name}.json", ev1.canonical(value))}
            for name, value in controls.items()
        },
    }
    for key, value in change.items():
        if value is None:
            manifest.pop(key)
        else:
            manifest[key] = value
    _write(repo / MANIFEST, ev1.canonical(manifest))
    return repo, kit, manifest


@pytest.fixture(autouse=True)
def _head(monkeypatch: pytest.MonkeyPatch) -> None:
    """HEAD holds the manifest as written and the codec the manifest pins, unless a test says otherwise."""
    monkeypatch.setattr(ev2, "_head_blob", lambda repository, path: (repository / path).read_bytes())
    monkeypatch.setattr(ev2, "_codec_blob", lambda repository: "c" * 40)
    monkeypatch.setattr(ev2, "_changed_files", lambda repository, *bound: "")
    monkeypatch.setattr(ev2, "_foreign_code", lambda repository: "")
    monkeypatch.setattr(
        qualify, "candidate", lambda repository, commit="HEAD": "hex:" + ("e" if commit in ("HEAD", "a" * 40) else "0") * 64
    )


def _load(repo: Path, kit: Path, output: Path | None = None) -> ev2.Verified:
    return ev2.load(Path(MANIFEST), Path("fixtures/contract.json"), kit, repo, output=output)


def test_a_manifest_whose_pins_all_hold_loads_once_into_verified_bytes(tmp_path: Path) -> None:
    repo, kit, manifest = _world(tmp_path)
    loaded = _load(repo, kit)
    assert set(loaded.custody.values()) == {"PASS"}
    assert loaded.bodies == {_hex(BODY): BODY} and loaded.roots == {}
    assert loaded.controls["osv-a"]["name"] == "osv-a" and loaded.manifest_sha256 == _hex((repo / MANIFEST).read_bytes())


def test_a_substituted_kit_index_with_matching_bodies_is_never_served(tmp_path: Path) -> None:
    """Fable finding 1: the kit's own index is never read; bodies are checked against the manifest-pinned index, so a kit
    that swaps both its index and a body consistently is refused."""
    repo, kit, _ = _world(tmp_path)
    forged = b"<project><groupId>org.evil</groupId></project>"
    (kit / "bodies" / "0").write_bytes(forged)
    forged_index = json.loads((repo / "fixtures" / "index.json").read_bytes())
    forged_index["exchanges"][0]["body_sha256"] = _hex(forged)
    _write(kit / "seal" / "corpus-index.json", ev1.canonical(forged_index))  # where M5a-1's replay reads its index
    with pytest.raises(ev2.Refused, match="corpus_bodies"):
        _load(repo, kit)


def test_a_refusal_records_every_failing_pin_before_it_stops(tmp_path: Path) -> None:
    """Fable finding 8: collect first, refuse once, and leave a non-scoring record of the whole map."""
    repo, kit, _ = _world(tmp_path)
    (repo / "fixtures" / "witness.json").write_bytes(b'{"cases": {"x": 1}}\n')
    (kit / "controls" / "osv-a.json").write_bytes(b"{}\n")
    output = tmp_path / "refusal.json"
    with pytest.raises(ev2.Refused):
        _load(repo, kit, output)
    record = json.loads(output.read_bytes())
    assert record["schema"] == ev2.REFUSAL_SCHEMA and record["scored"] is False
    assert record["custody"]["frontier_witness"] == "substituted" and record["custody"]["control osv-a"] == "substituted"
    assert record["custody"]["contract"] == "PASS"


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        ("tests/fixtures/plan12_memory_m5a/evaluation-manifest.json", "not a successor manifest path"),  # M5a-1's
        ("tests/fixtures/plan12_memory_m5a2/../plan12_memory_m5a/x.json", "not a successor manifest path"),
        (MANIFEST, "not the tracked bytes"),
    ],
)
def test_the_manifest_is_anchored_to_its_tracked_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, reason: str) -> None:
    """Fable finding 6: a caller-supplied manifest cannot pin a consistent substitute."""
    repo, kit, _ = _world(tmp_path)
    monkeypatch.setattr(ev2, "_head_blob", lambda repository, rel: b"{}\n")
    with pytest.raises(ev2.Refused, match=reason):
        ev2.load(Path(path), Path("fixtures/contract.json"), kit, repo)


def test_the_contract_must_be_the_one_the_manifest_pins(tmp_path: Path) -> None:
    repo, kit, _ = _world(tmp_path)
    with pytest.raises(ev2.Refused, match="--contract"):
        ev2.load(Path(MANIFEST), Path("fixtures/witness.json"), kit, repo)


def test_a_codec_other_than_the_pinned_one_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _ = _world(tmp_path)
    monkeypatch.setattr(ev2, "_codec_blob", lambda repository: "d" * 40)
    with pytest.raises(ev2.Refused, match="codec"):
        _load(repo, kit)


GOLD = {"kit_path": "fresh/gold.json", "sha256": "hex:" + "a" * 64}


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"extra": 1}, "manifest keys"),
        ({"support": None}, "manifest keys"),
        ({"controls": {"osv-a": {"kit_path": "kit/controls/osv-a.json", "sha256": "hex:" + "0" * 64, "waiver": "x"}}}, "waive"),
        ({"schema": ev1.MANIFEST_SCHEMA}, "schema"),
        ({"gold": {**GOLD, "kit_path": "reseal/sealed/gold.json"}}, "historical"),
        ({"gold": {**GOLD, "sha256": ev2.M5A1_RESEALED_GOLD}}, "historical"),
        ({"gold": {**GOLD, "sha256": next(iter(ev1.RETIRED_GOLD))}}, "historical"),
        ({"gold": GOLD}, "gold_sha256"),  # the contract names no gold digest, so it cannot equal the manifest's
        ({"native_reports": {"r": {"path": "x", "sha256": "hex:" + "0" * 64}}}, "native_reports are not kit pins"),
    ],
)
def test_a_historical_waiver_or_reseal_pin_and_any_open_key_refuse(tmp_path: Path, change: dict[str, Any], reason: str) -> None:
    """Fable findings 5 and 7: closed key sets, checked recursively; a gold pin inside the fresh kit only; neither M5a-1 gold;
    no waiver anywhere; a native report is a kit pin like a control."""
    repo, kit, _ = _world(tmp_path, **change)
    with pytest.raises(ev2.Refused, match=reason):
        _load(repo, kit)


def _recontract(repo: Path, manifest: dict[str, Any], **change: Any) -> None:
    """Rewrite the case contract with `change` and re-pin it, so only the contract's content differs."""
    contract = json.loads((repo / "fixtures" / "contract.json").read_bytes())
    contract.update(change)
    manifest["contract"] = {"path": "fixtures/contract.json", **_write(repo / "fixtures" / "contract.json", ev1.canonical(contract))}
    _write(repo / MANIFEST, ev1.canonical(manifest))


def test_a_contracts_limits_are_sentences(tmp_path: Path) -> None:
    repo, kit, manifest = _world(tmp_path)
    for limits in ([], [""], "a sentence", [1]):
        _recontract(repo, manifest, limits=limits)
        with pytest.raises(ev2.Refused, match="limits"):
            _load(repo, kit)


def test_a_nested_waiver_key_in_the_contract_refuses(tmp_path: Path) -> None:
    repo, kit, manifest = _world(tmp_path)
    _recontract(repo, manifest, operation_table={"deps.why": {"maven": {"notes": {"Waived_At_Opening": []}}}})
    with pytest.raises(ev2.Refused, match="waive"):
        _load(repo, kit)


def test_a_contract_pinning_another_corpus_index_refuses(tmp_path: Path) -> None:
    repo, kit, manifest = _world(tmp_path)
    _recontract(repo, manifest, corpus_index_sha256="hex:" + "1" * 64)
    with pytest.raises(ev2.Refused, match="another corpus index"):
        _load(repo, kit)


@pytest.mark.parametrize(
    "kit_path",
    [
        "reseal/other/gold.json",
        "seal/gold.json",
        "kit/reseal/gold.json",
        "kit/sealed/gold.json",
        "../elsewhere/gold.json",
        "/abs/gold.json",
        "a\\gold.json",
    ],
)
def test_a_gold_pin_outside_the_fresh_kit_refuses_even_when_the_digests_pair(tmp_path: Path, kit_path: str) -> None:
    """The contract pairs the manifest's gold digest, so only the path can refuse (Fable finding 7)."""
    repo, kit, manifest = _world(tmp_path, gold={**GOLD, "kit_path": kit_path})
    _recontract(repo, manifest, gold_sha256=GOLD["sha256"])
    with pytest.raises(ev2.Refused, match="fresh kit-relative pin"):
        _load(repo, kit)


def test_a_fresh_gold_pin_whose_digests_pair_loads(tmp_path: Path) -> None:
    repo, kit, manifest = _world(tmp_path, gold=GOLD)
    _recontract(repo, manifest, gold_sha256=GOLD["sha256"])
    assert _load(repo, kit).manifest["gold"] == GOLD


def test_the_resealed_gold_constant_is_m5a1s_pinned_gold() -> None:
    m5a1 = json.loads(Path("tests/fixtures/plan12_memory_m5a/evaluation-manifest.json").read_bytes())
    assert ev2.M5A1_RESEALED_GOLD == m5a1["gold"]["sha256"] and ev2.M5A1_RESEALED_GOLD not in ev1.RETIRED_GOLD


def test_the_cli_refuses_to_qualify_without_the_checkpoint_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _ = _world(tmp_path)
    monkeypatch.chdir(repo)
    args = ["--manifest", MANIFEST, "--contract", "fixtures/contract.json", "--kit", str(kit)]
    with pytest.raises(FileNotFoundError, match=r"cp3\.json"):
        ev2.main([*args, "--phase", "qualification", "--output", str(tmp_path / "q.json")])
    assert ev2.main([*args, "--phase", "rehearsal", "--output", str(tmp_path / "r.json")]) == 1  # nothing to rehearse is no pass
    report = json.loads((tmp_path / "r.json").read_bytes())
    assert (report["gold_opened"], report["pilot"], report["preflight"], report["passed"]) == (False, None, None, False)
    with pytest.raises(ev2.Refused, match="exists"):
        ev2.main([*args, "--phase", "rehearsal", "--output", str(tmp_path / "r.json")])


_REAL_HEAD_BLOB = ev2._head_blob
_REAL_CHANGED_FILES = ev2._changed_files
_REAL_FOREIGN_CODE = ev2._foreign_code


def test_code_of_another_checkout_is_never_scored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex's CP2 review, major 4: a clean checkout says nothing of what an environment made for another one imports."""
    here = Path(ev2.__file__).parents[2]
    assert _REAL_FOREIGN_CODE(here) == ""
    repo, kit, _ = _world(tmp_path)
    _write(repo / "src/context_engine/__init__.py", b"")
    monkeypatch.setattr(ev2, "_foreign_code", _REAL_FOREIGN_CODE)
    with pytest.raises(ev2.Refused, match="another checkout's: .*context_engine"):
        _load(repo, kit)
    monkeypatch.setitem(sys.modules, "optimus.context.dependency_service", SimpleNamespace(__file__=str(repo / "src/x.py")))
    assert _REAL_FOREIGN_CODE(here) == "optimus.context.dependency_service"


def test_code_that_differs_from_head_is_never_scored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's CP2 review, part B, major 4: the pins name HEAD's bytes, and Python runs the files'."""
    import subprocess

    def git(*words: str) -> None:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath="]
        subprocess.run(["git", *identity, *words], cwd=repo, check=True, capture_output=True, timeout=60)

    repo, kit, _ = _world(tmp_path)
    codec = repo / ev2.CODEC_PATH
    _write(codec, b"A = 1\n")
    _write(repo / "src/x.py", b"")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "x")
    monkeypatch.setattr(ev2, "_changed_files", _REAL_CHANGED_FILES)
    assert _load(repo, kit).custody["code"] == "PASS"
    _write(repo / "notes.txt", b"")  # nothing runs it
    assert _load(repo, kit).custody["code"] == "PASS"
    _write(repo / "tests/integration/test_tier.py", b"")  # a run before the opening executes it, a rehearsal does not
    assert "test_tier" in _REAL_CHANGED_FILES(repo, qualify.CANDIDATE) and not _REAL_CHANGED_FILES(repo)
    for path in (codec, repo / "src/new.py"):
        _write(path, b"A = 2\n")
        with pytest.raises(ev2.Refused, match="code"):
            _load(repo, kit)
        git("add", "-A")
        git("commit", "-q", "-m", "x")


def test_the_real_anchor_reads_the_head_blob_not_the_working_file() -> None:
    """The other tests stub `_head_blob`; this one runs it on this repository: M5a-1's frozen manifest is tracked and
    unchanged, so HEAD's blob equals the file, and a path HEAD does not track has no blob."""
    import subprocess

    root = Path(__file__).resolve().parents[3]
    assert _REAL_HEAD_BLOB(root, ev1.MANIFEST.as_posix()) == (root / ev1.MANIFEST).read_bytes()
    with pytest.raises(subprocess.CalledProcessError):
        _REAL_HEAD_BLOB(root, "tests/fixtures/plan12_memory_m5a2/not-tracked.json")


# --- slice 1b: sessions over verified bytes ------------------------------------------------------------------------------------

BOOT = "org.springframework.boot"  # a group the approved policy admits, so the corpus session asks for it
ROOT = f"{BOOT}:fixture-root:1.0.0"


def _pom(gav: str, deps: tuple[str, ...] = ()) -> bytes:
    g, a, v = gav.split(":")
    declared = "".join(
        f"<dependency><groupId>{dg}</groupId><artifactId>{da}</artifactId><version>{dv}</version></dependency>"
        for dg, da, dv in (dep.split(":") for dep in deps)
    )
    return (
        f"<project><modelVersion>4.0.0</modelVersion><groupId>{g}</groupId><artifactId>{a}</artifactId><version>{v}</version>"
        f"<dependencies>{declared}</dependencies></project>"
    ).encode()


def _url(gav: str) -> str:
    g, a, v = gav.split(":")
    return f"{CENTRAL}{g.replace('.', '/')}/{a}/{v}/{a}-{v}.pom"


def _served(gav: str, deps: tuple[str, ...] = ()) -> list[tuple[str, int, bytes | None]]:
    data = _pom(gav, deps)
    return [(_url(gav), 200, data), (_url(gav) + ".sha1", 200, hashlib.sha1(data).hexdigest().encode())]


def _corpus_world(tmp: Path, deps: tuple[str, ...], extra: list[tuple[str, int, bytes | None]]) -> ev2.Verified:
    repo, kit, _ = _world(tmp, rows=[*_served(ROOT, deps), *_served(f"{BOOT}:dep-a:1.0.0"), *extra])
    return _load(repo, kit)


def _mirror_controls(*, declared: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    gear = _pom("dev.test.alpha:gear:1.0.0")
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": AT}
    url = _url("dev.test.alpha:gear:1.0.0")
    models = [{**row, "url": url, "reply_body": gear.decode()}, {**row, "url": url + ".sha1", "reply_body": hashlib.sha1(gear).hexdigest()}]
    workspace = _pom("dev.test.alpha.workspace:root:1.0.0", declared).decode()
    return {
        "models": {"schema": ev1.CONTROL_SCHEMA, "kind": "transport", "name": "models", "payload": models},
        "reader": {"schema": ev1.CONTROL_SCHEMA, "kind": "reader", "name": "reader", "payload": {"files": {"pom.xml": workspace}}},
    }


def test_sessions_run_from_verified_bytes_with_the_kit_and_fixtures_gone(tmp_path: Path) -> None:
    """Fable finding 1: after load nothing reads a kit or fixture path, so deleting both cannot change a session."""
    import shutil

    repo, kit, _ = _world(
        tmp_path,
        rows=[*_served(ROOT, (f"{BOOT}:dep-a:1.0.0",)), *_served(f"{BOOT}:dep-a:1.0.0")],
        control_files=_mirror_controls(declared=("dev.test.alpha:gear:1.0.0",)),
    )
    loaded = _load(repo, kit)
    shutil.rmtree(kit)
    shutil.rmtree(repo / "fixtures")
    with ev2.corpus_session(loaded, ROOT) as (session, record):
        nodes = sorted(map(str, session.estimate(phase="explicit").closure.nodes))
    assert nodes == [f"{BOOT}:dep-a:1.0.0", ROOT] and not record["misses"] and record["hits"]
    with ev2.mirror_session(loaded, ["reader", "models"]) as (session, record):
        nodes = sorted(map(str, session.estimate(phase="explicit").closure.nodes))
    assert nodes == ["dev.test.alpha.workspace:root:1.0.0", "dev.test.alpha:gear:1.0.0"] and record["synthetic_groups"] == [
        "dev.test.alpha"
    ]


def test_a_captured_error_replays_as_its_status_not_as_a_miss(tmp_path: Path) -> None:
    """Fable finding 9: a capture with no body (a 404) is replayed as captured, so it is the product's answer to score."""
    gone = f"{BOOT}:dep-gone:1.0.0"
    loaded = _corpus_world(tmp_path, (f"{BOOT}:dep-a:1.0.0", gone), [(_url(gone), 404, None)])
    with ev2.corpus_session(loaded, ROOT) as (session, record):
        closure = session.estimate(phase="explicit").closure
    assert not record["misses"] and ("GET", _url(gone), "") in record["hits"]
    assert any(stop.subject == gone for stop in closure.frontier)


def test_an_uncaptured_corpus_request_makes_the_case_unprojected(tmp_path: Path) -> None:
    """Fable finding 5: the unmatched request is counted, and the case is refused even though the product answered."""
    never = f"{BOOT}:dep-never:1.0.0"
    loaded = _corpus_world(tmp_path, (f"{BOOT}:dep-a:1.0.0", never), [])
    answered = []
    with pytest.raises(ev2.Unprojected, match="no fixture answers"), ev2.corpus_session(loaded, ROOT) as (session, record):
        answered.append(session.estimate(phase="explicit").closure)
    assert answered and record["misses"] == [("GET", _url(never), "")]


def test_an_unmatched_mirror_request_makes_the_case_unprojected(tmp_path: Path) -> None:
    repo, kit, _ = _world(tmp_path, control_files=_mirror_controls(declared=("dev.test.alpha:gear:1.0.0", "dev.test.alpha:lost:1.0.0")))
    loaded = _load(repo, kit)
    with pytest.raises(ev2.Unprojected, match="no fixture answers"), ev2.mirror_session(loaded, ["reader", "models"]) as (session, _r):
        session.estimate(phase="explicit")


def test_a_control_renamed_or_unpinned_is_never_replayed(tmp_path: Path) -> None:
    controls = _mirror_controls(declared=("dev.test.alpha:gear:1.0.0",))
    controls["models"]["name"] = "other"
    repo, kit, _ = _world(tmp_path, control_files=controls)
    loaded = _load(repo, kit)
    with pytest.raises(ev2.Unprojected, match="named models"), ev2.mirror_session(loaded, ["reader", "models"]):
        pass
    with pytest.raises(ev2.Unprojected, match="does not pin"), ev2.mirror_session(loaded, ["reader", "absent"]):
        pass


def test_support_rows_come_from_the_pinned_bytes_up_to_the_cutoff(tmp_path: Path) -> None:
    import dataclasses

    from optimus_gateway import dependency_routes as dr

    repo, kit, _ = _world(tmp_path)
    loaded = _load(repo, kit)
    assert ev2.support_rows(loaded) == ()
    packaged = (Path(dr.__file__).parent / "dependency_sources" / "spring_support.json").read_bytes()
    pinned = dataclasses.replace(loaded, support=packaged, contract={**loaded.contract, "cutoff_utc": "2999-01-01T00:00:00+00:00"})
    assert ev2.support_rows(pinned) and all(row.observed.year < 2999 for row in ev2.support_rows(pinned))
    early = dataclasses.replace(pinned, contract={**loaded.contract, "cutoff_utc": "2000-01-01T00:00:00+00:00"})
    assert ev2.support_rows(early) == ()


@pytest.mark.parametrize(
    ("rows", "reason"),
    [
        ([(_url(ROOT), 200, _pom(ROOT)), (_url(ROOT) + ".sha1", 200, b"0" * 40)], "sidecar"),
        (_served(ROOT)[:1], "not in the corpus"),
        (
            [
                (_url(ROOT), 200, _pom(f"{BOOT}:other:1.0.0")),
                (_url(ROOT) + ".sha1", 200, hashlib.sha1(_pom(f"{BOOT}:other:1.0.0")).hexdigest().encode()),
            ],
            "another identity",
        ),
    ],
)
def test_a_corpus_root_must_match_its_sidecar_and_name(tmp_path: Path, rows: list[tuple[str, int, bytes | None]], reason: str) -> None:
    repo, kit, _ = _world(tmp_path, rows=rows)
    with pytest.raises(ev2.Refused, match=reason), ev2.corpus_session(_load(repo, kit), ROOT):
        pass


def test_a_mirror_group_the_corpus_serves_or_a_doubled_row_is_never_replayed(tmp_path: Path) -> None:
    controls = _mirror_controls(declared=("dev.test.alpha:gear:1.0.0",))
    repo, kit, _ = _world(tmp_path, rows=_served("dev.test.alpha:other:1.0.0"), control_files=controls)
    with pytest.raises(ev2.Unprojected, match="corpus also serves"), ev2.mirror_session(_load(repo, kit), ["reader", "models"]):
        pass
    controls["models"]["payload"].append(controls["models"]["payload"][0])
    repo, kit, _ = _world(tmp_path / "doubled", control_files=controls)
    with pytest.raises(ev2.Unprojected, match="two control rows"), ev2.mirror_session(_load(repo, kit), ["reader", "models"]):
        pass


def test_a_workspace_root_is_read_once_by_its_pinned_digest(tmp_path: Path) -> None:
    descriptor = _pom(f"{BOOT}:workspace-root:1.0.0", (f"{BOOT}:dep-a:1.0.0",))
    name, digest = f"{BOOT}:workspace-root:1.0.0", _hex(descriptor)
    probe = tmp_path / "kit" / "live" / "probe-1" / "bodies" / digest.removeprefix("hex:")
    _write(probe, descriptor)
    repo, kit, _ = _world(tmp_path, rows=_served(f"{BOOT}:dep-a:1.0.0"), roots={name: digest})
    loaded = _load(repo, kit)
    assert loaded.roots == {name: descriptor}
    probe.unlink()
    with ev2.corpus_session(loaded, name) as (session, record):
        nodes = sorted(map(str, session.estimate(phase="explicit").closure.nodes))
    assert nodes == [f"{BOOT}:dep-a:1.0.0", name] and record["root_pom_sha256"] == digest
    probe.write_bytes(descriptor + b" ")
    with pytest.raises(ev2.Refused, match="workspace_roots"):
        _load(repo, kit)
    probe.unlink()
    with pytest.raises(ev2.Refused, match="workspace_roots"):
        _load(repo, kit)


# --- slices 1c and 1d: the basis gate, the successor codec and scorer -----------------------------------------------------------

SPEC = {"type": "object", "required": {"rows": {"type": "array", "items": {"type": "string"}}}}
RULES = {"x:$.rows[]": Rule("scored", "edges", "test rows")}
MAVEN_INVENTORY = [["declared", "answer"], ["estimate", "answer"]]
GRADLE_INVENTORY = [["declared", "answer"], ["lock", "answer"], ["native-only", "unknown"]]


def _rows(*rows: str) -> dict[str, Any]:
    return {"rows": list(rows)}


@pytest.mark.parametrize(
    ("cell", "basis"),
    [(MAVEN_INVENTORY, "estimate"), (GRADLE_INVENTORY, "lock")],
    ids=["maven-estimate", "gradle-lock-inventory"],
)
def test_an_estimate_or_lock_inventory_answer_called_resolved_fails_labels_and_only_labels(cell: list[list[str]], basis: str) -> None:
    """Plan Task 9's named test, made non-vacuous (Fable finding 5): the gate must trip when the expected form calls the row
    native and when the product side does too, and it must be exactly `labels`; the same row with the same basis passes."""
    row = "dependency org.x:a:1.0.0 runtime"
    honest, resolved = f"{row} [basis: {basis}]", f"{row} [basis: native]"
    assert ev2.score("x", _rows(honest), _rows(honest), SPEC, cell, RULES)["status"] == "PASS"
    one_sided = ev2.score("x", _rows(resolved), _rows(honest), SPEC, cell, RULES)
    assert one_sided["status"] == "FAIL" and one_sided["gates"] == ["labels"]
    agreed = ev2.score("x", _rows(resolved), _rows(resolved), SPEC, cell, RULES)
    assert agreed["status"] == "FAIL" and agreed["gates"] == ["labels"] and "keeps no native report" in agreed["labels"][0]


def test_a_text_difference_trips_its_own_gate_not_labels() -> None:
    expected, actual = _rows("dependency org.x:a:1.0.0 [basis: estimate]"), _rows("dependency org.x:a:2.0.0 [basis: estimate]")
    assert ev2.score("x", expected, actual, SPEC, MAVEN_INVENTORY, RULES)["gates"] == ["edges"]


@pytest.mark.parametrize(
    ("row", "cell", "fault"),
    [
        ("dependency org.x:a:1.0.0 [basis: native-only]", GRADLE_INVENTORY, "native-only carrying a graph fact"),
        ("dependency org.x:a:1.0.0 [basis: guessed]", MAVEN_INVENTORY, "outside the closed vocabulary"),
        ("dependency org.x:a:1.0.0 [basis: estimate]", [["lock", "answer"]], "estimate/answer is outside"),
        ("conflicts unknown: resolver history [basis: lock]", [["lock", "answer"]], "lock/unknown is outside"),
    ],
)
def test_a_basis_outside_its_cell_fails_labels(row: str, cell: list[list[str]], fault: str) -> None:
    result = ev2.score("x", _rows(row), _rows(row), SPEC, cell, RULES)
    assert result["gates"] == ["labels"] and fault in result["labels"][0]


def test_the_products_native_only_row_is_an_unknown_the_gradle_cell_admits() -> None:
    from optimus.context.dependency_service import NATIVE_ONLY_GRAPH

    assert ev2.score("x", _rows(NATIVE_ONLY_GRAPH), _rows(NATIVE_ONLY_GRAPH), SPEC, GRADLE_INVENTORY, RULES)["status"] == "PASS"
    assert ev2.split_bases(_rows(NATIVE_ONLY_GRAPH))[1] == {"$.rows[0]": ("native-only", NATIVE_ONLY_GRAPH.rsplit(" [", 1)[0])}


def test_a_held_or_unruled_case_is_never_scored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codec2, "HELD", {"3": "Task 0: held for this test"})
    with pytest.raises(ev2.Unprojected, match="held: Task 0"):
        ev2.score("3", {}, {}, SPEC, MAVEN_INVENTORY)
    with pytest.raises(ev2.Unprojected, match="no codec rule"):
        ev2.score("y", {}, {}, SPEC, MAVEN_INVENTORY, RULES)


def test_the_cell_comes_from_the_contracts_operation_table() -> None:
    contract = {
        "operation_table": {"deps.inventory": {"maven": MAVEN_INVENTORY}},
        "cases": {"4": {"operation": "deps.inventory", "ecosystem": "maven"}},
    }
    assert ev2.cell_for(contract, "4") == MAVEN_INVENTORY
    with pytest.raises(ev2.Unprojected, match="no operation and ecosystem"):
        ev2.cell_for(contract, "5")
    contract["cases"]["5"] = {"operation": "deps.inventory", "ecosystem": "uv"}
    with pytest.raises(ev2.Unprojected, match="no operation-table cell"):
        ev2.cell_for(contract, "5")


def test_the_successor_codec_carries_m5a1_minus_its_deferrals_notes_and_case_1_support() -> None:
    """Fable finding 2: no rule is fixed by a deferral, case 8's native comparison and case 4's warm timing are scored, and
    case 3 has Task 8's release-note rules. Slice 2: M5a-1's note maps and references (#868) and case 1's merged support (#867) are
    replaced. Task 10: cases 1 and 2 state their whole rules, and case 2 leaves out M5a-1's page captures, whose bytes the successor
    has not; case 8's rules say what M5a-1's left unsaid. Every other M5a-1 rule is carried unchanged."""
    from tools.plan12_memory import m5a_codec as codec1

    deferred = [k for k, r in codec2.RULES.items() if r.cls == "fixed" and re.search(r"defer|unrun|m5a-2|until", r.source, re.I)]
    assert deferred == []
    assert codec2.RULES["8:$.actual_native_comparison"].cls == "scored" and codec2.RULES["4:$.warm_timing"].cls == "scored"
    assert not codec2.HELD
    gone = {k for k in codec1.RULES if ".note_" in k} | {"1:$.current_support"}
    gone |= {f"2:$.cloud_support.{leaf}" for leaf in ("http_status", "location|0", "location|1", "request_started_utc", "request_url")}
    gone |= {f"2:$.{part}.response_sha256" for part in ("boot_requirements", "cloud_support", "unknown_capability")}
    gone |= {f"2:$.{name}" for name in ("controlled_expectations", "unknown_capability.establishes", "unknown_capability.status")}
    changed = gone | {"8:$.actual_native_comparison", "4:$.warm_timing"} | {k for k in codec1.RULES if k[:2] in ("1:", "2:")}
    for key in changed - gone - {"8:$.actual_native_comparison", "4:$.warm_timing"}:
        old, new = codec1.RULES[key], codec2.RULES[key]
        assert new.cls == old.cls or (key, new.cls) in {("1:$.boot", "scored"), ("1:$.java", "scored"), ("1:$.cloud_train", "scored")}, key
    root = "6:$.unmanaged.request_basis.root"  # M5a-1's rule named a coordinate where the product gives the POM's digest
    assert codec2.RULES[root] == dataclasses.replace(codec1.RULES[root], encoding="hex:<sha256>")
    changed.add(root)
    for leaf in ("static_reader_label", "synthetic_native_shaped_reader_label", "status"):
        old, new = codec1.RULES[f"8:$.{leaf}"], codec2.RULES[f"8:$.{leaf}"]
        assert (new.cls, new.gate) == (old.cls, old.gate) and not old.encoding and new.encoding, leaf
        changed.add(f"8:$.{leaf}")
    assert not gone & set(codec2.RULES)
    assert {k: r for k, r in codec2.RULES.items() if k in codec1.RULES and k not in changed} == {
        k: r for k, r in codec1.RULES.items() if k not in changed
    }
    bases = {"1:$", "2:$", "4:$", "5:$", "6:$.managed", "6:$.unmanaged", "7:$", "8:$"}
    added = {f"{base}.notes[].{leaf}" for base in bases for leaf in ("subject", "kind", "profile")}
    added |= {f"1:$.{name}" for name in ("java_compatibility", "boot_support", "cloud_support", "publication", "recommendation")}
    added |= {f"{case}:$.labels[]" for case in ("4", "5", "6", "7", "8")}  # slice 4: the operation's row bases
    added |= {f"3:$.release_notes[].{leaf}" for leaf in ("starter", "verdict", "replacement", "note_sha256", "basis")}  # Task 8
    added |= {"3:$.coverage", "2:$.unknown_capability.declared"}
    new = set(codec2.RULES) - set(codec1.RULES)
    assert {k for k in new if k.partition(":")[0].isdigit()} == added  # the other kinds are the successor's own
    support = {
        k: r for k, r in codec2.RULES.items() if k.startswith("support:")
    }  # slice 5d: five of case 2's fields, their rules written out
    assert len(support) == 5
    for key, rule in support.items():
        assert dataclasses.replace(rule, encoding="") == dataclasses.replace(codec1.RULES[key.replace("support:", "2:")], encoding="")
    assert all(codec2.RULES[k].cls == "scored" for k in added)
    for key, rule in codec2.RULES.items():
        for domain in re.findall(r"words:(\w+)", rule.encoding):
            assert domain in codec2.WORDS, key
    assert codec2.disjoint() == []
    assert codec2.SCHEMA != codec1.SCHEMA


def _fact_statuses(function: str) -> set[str]:
    import ast

    tree = ast.parse(Path("src/context_engine/dependency_evidence.py").read_text(encoding="utf-8"))
    [node] = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == function]
    return {
        call.args[0].value
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "Fact" and isinstance(call.args[0], ast.Constant)
    }


def test_case_1_vocabularies_are_the_products_own_statuses_plus_absent() -> None:
    """Fable findings 1 and 7: each case 1 word set is derived from the product, never typed by hand, so a status the product
    adds (as `listed` was missed) fails here; `absent` is a fact the advice never reached."""
    import typing

    from context_engine.dependency_evidence import Advice

    expected = {
        "compatibility": _fact_statuses("cloud_compatibility") | _fact_statuses("java_fact"),
        "support": _fact_statuses("support_fact"),
        "publication": _fact_statuses("_publication_fact"),
        "recommendation": set(typing.get_args(typing.get_type_hints(Advice)["status"])),
    }
    assert "listed" in expected["publication"]
    for domain, statuses in expected.items():
        assert set(codec2.WORDS[domain]) == statuses | {"absent"}, domain


def test_note_kinds_are_exactly_the_products_and_all_mark_the_answer_incomplete() -> None:
    from context_engine import dependency

    source = Path("src/context_engine/dependency.py").read_text(encoding="utf-8")
    kinds = set(re.findall(r'notes\.append\(f?"([a-z_]+)[:"]', source)) - {"profile_"}
    kinds |= {f"profile_{kind}" for kind in dependency._ACTIVATION_KIND.values()}
    assert set(codec2.NOTE_KINDS) == kinds == set(codec2.WORDS["note_kind"])
    assert codec2.DEGRADES_COMPLETENESS == dict.fromkeys(codec2.NOTE_KINDS, True)  # Task 7 owns any relaxation
    assert set(codec2.CONVENTIONS["notes"]["meaning"]) == kinds  # the author is told what each kind means
    named = set(re.findall(r"\w+", codec2.CONVENTIONS["labels"].partition("not one of ")[2].partition(";")[0])) - {"and"}
    assert named == gradle_dependency.KNOWN_CONFIGURATIONS  # every other configuration makes an unknown row


def test_the_roots_own_test_dependency_is_absent_and_its_optional_one_is_kept(tmp_path: Path) -> None:
    """The conventions say so: the graph is the root's runtime classpath."""
    root = _pom(WS, (GEAR, COG)).decode()
    for gav, extra in ((GEAR, "<scope>test</scope>"), (COG, "<optional>true</optional>")):
        name = f"<artifactId>{gav.split(':')[1]}</artifactId><version>1.0.0</version>"
        assert root.count(name) == 1
        root = root.replace(name, name + extra)
    repo, kit, _ = _world(tmp_path, control_files=_controls_for({"reader": {"pom.xml": root}}, {COG: ()}))
    form = ev2.project_form(_load(repo, kit), _form("4"), {})
    assert form["coordinates"] == [WS, COG] and form["edges"] == [[0, 1, "compile"]]


def test_a_note_makes_the_completeness_word_incomplete_and_leaves_case_7s_provenance() -> None:
    notes = ("repositories:org.r:r:1",)
    assert ev2.successor_notes({"coverage": "complete"}, notes, "x:x:1")["coverage"] == "incomplete, with notes"
    assert ev2.successor_notes({"coverage": "mechanism"}, notes, "x:x:1")["coverage"] == "mechanism"


def test_note_entries_name_the_declaring_pom_the_kind_and_the_profile() -> None:
    notes = (
        "repositories:org.r:r:1",
        "profile_inactive:org.c:c:1:spring",
        "profile_repositories:org.c:c:1:spring",
        "unresolved_management:org.m:m:2",
        "limit",
        "limit",
    )
    assert ev2.note_entries(notes, "org.app:app:1") == [
        {"subject": "org.app:app:1", "kind": "limit", "profile": ""},
        {"subject": "org.c:c:1", "kind": "profile_inactive", "profile": "spring"},
        {"subject": "org.c:c:1", "kind": "profile_repositories", "profile": "spring"},
        {"subject": "org.m:m:2", "kind": "unresolved_management", "profile": ""},
        {"subject": "org.r:r:1", "kind": "repositories", "profile": ""},
    ]
    for unknown in ("declares_repositories:org.r:r:1", "profile_inactive:org.c:c:1", "frontier"):
        with pytest.raises(ev2.Unprojected):
            ev2.note_entries((unknown,), "org.app:app:1")


@pytest.mark.parametrize(
    ("entries", "fault"),
    [
        ([{"subject": "a:a:1", "kind": "repositories", "profile": ""}] * 2, "sorted and duplicate-free"),
        (
            [{"subject": "b:b:1", "kind": "repositories", "profile": ""}, {"subject": "a:a:1", "kind": "repositories", "profile": ""}],
            "sorted and duplicate-free",
        ),
        ([{"subject": "a:a:1", "kind": "profile_inactive", "profile": ""}], "names no profile"),
        ([{"subject": "a:a:1", "kind": "repositories", "profile": "p"}], "names a profile"),
        ([{"subject": "a:a:1", "kind": "declarations", "profile": ""}], "outside the note kinds"),
        ([{"subject": "a:a:1", "kind": "repositories"}], "not a subject, kind and profile"),
        ({"a:a:1": "repositories"}, "not a list"),
    ],
)
def test_a_note_list_off_the_convention_fails_notes_even_when_both_sides_agree(entries: Any, fault: str) -> None:
    result = ev2.score("n", {"notes": entries}, {"notes": entries}, NOTE_SPEC, [], NOTE_RULES)
    assert result["status"] == "FAIL" and "notes" in result["gates"]
    assert any(fault in item for item in result["conventions"]), result


def test_a_missed_profile_fails_notes() -> None:
    """Fable finding 5: two inactive profiles on one POM are two entries; a product that notes only one fails."""
    two = ev2.note_entries(("profile_inactive:a:a:1:p1", "profile_inactive:a:a:1:p2"), "a:a:1")
    one = ev2.note_entries(("profile_inactive:a:a:1:p1",), "a:a:1")
    assert ev2.score("n", {"notes": two}, {"notes": two}, NOTE_SPEC, [], NOTE_RULES)["status"] == "PASS"
    assert ev2.score("n", {"notes": two}, {"notes": one}, NOTE_SPEC, [], NOTE_RULES)["gates"] == ["notes"]


def test_a_note_kind_difference_and_a_one_sided_breach_each_fail_notes() -> None:
    inactive = ev2.note_entries(("profile_inactive:a:a:1:p",), "a:a:1")
    default = ev2.note_entries(("profile_default:a:a:1:p",), "a:a:1")
    assert ev2.score("n", {"notes": inactive}, {"notes": default}, NOTE_SPEC, [], NOTE_RULES)["gates"] == ["notes"]
    unsorted = list(reversed(ev2.note_entries(("repositories:a:a:1", "repositories:b:b:1"), "a:a:1")))
    for expected, actual in ((unsorted, sorted(unsorted, key=str)), (sorted(unsorted, key=str), unsorted)):
        result = ev2.score("n", {"notes": expected}, {"notes": actual}, NOTE_SPEC, [], NOTE_RULES)
        assert result["status"] == "FAIL" and len(result["conventions"]) == 1


CASE1 = {
    "compatibility": "compatible",
    "java_compatibility": "compatible",
    "boot_support": "supported",
    "cloud_support": "supported",
    "publication": "published",
    "recommendation": "recommended",
    "full_case_gate": "accepted",
}


@pytest.mark.parametrize(
    ("change", "gate"),
    [
        ({}, "accepted"),
        ({"cloud_support": "ended"}, "unknown"),
        ({"compatibility": "absent", "recommendation": "absent"}, "unknown"),
        ({"recommendation": "not_recommended"}, "unknown"),
    ],
)
def test_case_1s_gate_is_derived_from_its_own_fields(change: dict[str, str], gate: str) -> None:
    record = {**CASE1, **change}
    assert codec2.case1_gate(record) == gate
    consistent = {**record, "full_case_gate": gate}
    assert ev2.conventions("1", consistent) == []
    wrong = {**record, "full_case_gate": "unknown" if gate == "accepted" else "accepted"}
    assert any("full_case_gate" in fault for _gate, fault in ev2.conventions("1", wrong))


NOTE_SPEC = {
    "type": "object",
    "required": {
        "notes": {
            "type": "array",
            "items": {
                "type": "object",
                "required": {"subject": {"type": "string"}, "kind": {"type": "string"}, "profile": {"type": "string"}},
            },
        }
    },
}
NOTE_RULES = {f"n:$.notes[].{leaf}": codec2.RULES[f"4:$.notes[].{leaf}"] for leaf in ("subject", "kind", "profile")}


def test_the_contract_must_carry_the_codecs_conventions_and_table_exactly(tmp_path: Path) -> None:
    """Fable review 3, findings 5 and 6: every definition is bound to the pinned codec, so a contract that drifts from the code
    that scores it refuses before anything is read."""
    repo, kit, manifest = _world(tmp_path)
    _load(repo, kit)  # the codec's own conventions and table load
    contract = json.loads((repo / "fixtures" / "contract.json").read_bytes())
    reworded = json.loads(json.dumps(contract["conventions"]))
    reworded["edge_identity"] = reworded["edge_identity"].replace("first and shallowest", "every")
    recelled = json.loads(json.dumps(contract["operation_table"]))
    recelled["inventory"]["maven"] = [*recelled["inventory"]["maven"], ["lock", "answer"]]
    for change, match in (
        (dict(conventions=reworded), "conventions"),
        (dict(conventions=contract["conventions"], operation_table=recelled), "operation table"),
    ):
        _recontract(repo, manifest, **change)
        with pytest.raises(ev2.Refused, match=match):
            _load(repo, kit)
    del contract["conventions"]
    manifest["contract"] = {"path": "fixtures/contract.json", **_write(repo / "fixtures" / "contract.json", ev1.canonical(contract))}
    _write(repo / MANIFEST, ev1.canonical(manifest))
    with pytest.raises(ev2.Refused, match="closed set"):
        _load(repo, kit)


@pytest.mark.parametrize(
    ("change", "fault"),
    [
        (lambda t: t["why"]["maven"].append(["native", "answer"]), "native"),
        (lambda t: t["why"]["gradle"].append(["native-only", "answer"]), "native-only"),
        (lambda t: t["why"]["uv"].append(["lock", "unknown"]), "duplicate"),
        (lambda t: t.pop("lookup"), "operations"),
        (lambda t: t["diff"].pop("uv"), "ecosystems"),
        (lambda t: t["diff"]["uv"].append(["guessed", "answer"]), "closed"),
        (lambda t: t["diff"]["uv"].append(["lock", "maybe"]), "closed"),
    ],
)
def test_an_operation_table_off_the_closed_shape_has_faults(change: Any, fault: str) -> None:
    assert codec2.table_faults(codec2.OPERATION_TABLE) == []
    table = json.loads(json.dumps(codec2.OPERATION_TABLE))
    change(table)
    assert any(fault in item for item in codec2.table_faults(table)), codec2.table_faults(table)


# Each product renderer and the operation and ecosystems whose rows it produces (Fable review 3, finding 4's guard).
RENDERERS = {
    ("src/context_engine/dependency_evidence.py", "inventory_result"): [("inventory", "maven")],
    ("src/context_engine/dependency_evidence.py", "why_result"): [("why", "maven")],
    ("src/context_engine/dependency_evidence.py", "conflicts_result"): [("conflicts", "maven")],
    ("src/context_engine/dependency_evidence.py", "diff_result"): [("diff", "maven")],
    ("src/context_engine/dependency_evidence.py", "facts_result"): [
        (op, eco) for op in ("compatibility", "advice") for eco in ("maven", "gradle")
    ],
    ("src/context_engine/dependency_evidence.py", "lookup_result"): [("lookup", "maven"), ("lookup", "gradle")],
    ("src/context_engine/dependency_evidence.py", "pypi_lookup_result"): [("lookup", "uv")],
    ("src/context_engine/gradle_dependency.py", "_row"): [("inventory", "gradle")],
    ("src/context_engine/gradle_dependency.py", "gradle_inventory_result"): [("inventory", "gradle")],
    ("src/context_engine/uv_dependency.py", "uv_inventory_result"): [("inventory", "uv")],
    ("src/context_engine/uv_dependency.py", "uv_why_result"): [("why", "uv")],
    ("src/context_engine/uv_dependency.py", "uv_conflicts_result"): [("conflicts", "uv")],
    ("src/context_engine/uv_dependency.py", "uv_diff_result"): [("diff", "uv")],
    ("src/optimus/context/dependency_service.py", "_uv_support"): [("compatibility", "uv"), ("advice", "uv")],
    ("src/optimus/context/dependency_service.py", "<module>"): [("advisories", "gradle")],  # NATIVE_ONLY_GRAPH
    ("src/optimus/context/dependency_service.py", "_impact"): [("advice", "maven")],  # Plan 12.18 Task 5: Maven only
    ("src/context_engine/dependency_impact.py", "impact_rows"): [("advice", "maven")],
    ("src/optimus/context/dependency_release_notes.py", "_note"): [("advice", "maven"), ("advice", "gradle")],
}
# advisories_result takes its basis from the caller: Maven's estimate (its default) or a lock (Gradle, uv)
ADVISORY_BASES = {"maven": "estimate", "gradle": "lock", "uv": "lock"}


def _emitted(path: str, name: str) -> set[str]:
    import ast

    source = Path(path).read_text(encoding="utf-8")
    tree = ast.parse(source)
    if name == "<module>":
        return set(
            re.findall(
                r"\[basis: ([a-z-]+)\]", "".join(ast.get_source_segment(source, n) or "" for n in tree.body if isinstance(n, ast.Assign))
            )
        )
    found: set[str] = set()
    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == name):
        found |= set(re.findall(r"\[basis: ([a-z-]+)\]", ast.get_source_segment(source, fn) or ""))
        for call in ast.walk(fn):
            if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "based" and len(call.args) > 1:
                arg = call.args[1]
                found |= {arg.value} if isinstance(arg, ast.Constant) else {arg.body.value, arg.orelse.value}  # type: ignore[attr-defined]
    return found


def test_every_basis_a_product_renderer_emits_lies_in_its_frozen_cell() -> None:
    """Fable review 3, findings 3 and 4: the table is the product's own rows, so a correct answer never fails `labels`. Every row
    can say unknown; native-only only ever does (a native-only row with an answer fails the basis gate)."""
    import ast

    for (path, name), cells in RENDERERS.items():
        bases = _emitted(path, name)
        assert bases, (path, name)
        for operation, ecosystem in cells:
            cell = {tuple(pair) for pair in codec2.OPERATION_TABLE[operation][ecosystem]}
            for basis in bases - {"native"}:  # no cell has it: only a matching native report upgrades one, and an evaluation keeps none
                assert (basis, "unknown") in cell, (name, operation, ecosystem, basis)
    for ecosystem, basis in ADVISORY_BASES.items():
        assert (basis, "answer") in {tuple(p) for p in codec2.OPERATION_TABLE["advisories"][ecosystem]}
    assert codec2.RULES["3:$.release_notes[].basis"].encoding == "`published`"
    # every renderer that emits a basis is mapped: a new one fails here until it has a cell
    mapped = {name for _path, name in RENDERERS}
    for path in {path for path, _name in RENDERERS}:
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name not in ("based", "advisories_result")):
            assert fn.name in mapped or not _emitted(path, fn.name), (path, fn.name)


def test_the_basis_vocabulary_lives_in_the_pinned_codec() -> None:
    assert ev2.BASES is codec2.BASES
    assert codec2.CONVENTIONS["bases"] == list(codec2.BASES)
    assert codec2.CONVENTIONS["notes"]["kinds"] == list(codec2.NOTE_KINDS)
    assert codec2.CONVENTIONS["notes"]["degrades_completeness"] == dict(codec2.DEGRADES_COMPLETENESS)


def test_a_form_bound_to_other_conventions_or_another_table_is_refused_without_scoring(tmp_path: Path) -> None:
    """Plan Task 9: inject a convention mismatch and require refusal; a mismatch holds sealing. The digest covers the conventions,
    the operation table (the author's basis labels follow the table) and the rules of the form's own kind."""
    contract = {"conventions": codec2.CONVENTIONS, "operation_table": codec2.OPERATION_TABLE, "gold_sha256": "hex:" + "0" * 64}
    bound = ev2.binding_sha256(contract, "4")
    assert bound == ev2.binding_sha256({**contract, "gold_sha256": "hex:" + "1" * 64}, "4")  # the gold digest is outside it
    assert ev2.form_binding({"mirrors": "4", "conventions_sha256": bound}, contract) == "PASS"
    reworded = json.loads(json.dumps(codec2.CONVENTIONS))
    reworded["omissions"] += " "
    recelled = json.loads(json.dumps(codec2.OPERATION_TABLE))
    recelled["why"]["maven"].reverse()
    for form in (
        {},
        {"conventions_sha256": bound},  # it names no kind
        {"mirrors": "5", "conventions_sha256": bound},
        {"mirrors": "4", "conventions_sha256": ev2.binding_sha256({**contract, "conventions": reworded}, "4")},
        {"mirrors": "4", "conventions_sha256": ev2.binding_sha256({**contract, "operation_table": recelled}, "4")},
    ):
        assert ev2.form_binding(form, contract) != "PASS"
    output = tmp_path / "refusal.json"
    with pytest.raises(ev2.Refused, match="holds sealing"):
        ev2.bind_forms({"pilot/case-4.json": {}}, contract, "hex:" + "a" * 64, output)
    record = json.loads(output.read_bytes())
    assert record["scored"] is False and "holds sealing" in record["custody"]["form:pilot/case-4.json"]
    ev2.bind_forms(
        {"pilot/case-4.json": {"mirrors": "4", "conventions_sha256": bound}}, contract, "hex:" + "a" * 64, tmp_path / "unused.json"
    )


def test_a_reworded_rule_unbinds_its_own_kinds_forms_and_no_others(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's review of the forms design, H1: a rule changed after the answer went unnoticed, because no digest covered the rules."""

    def reworded(key: str, **change: str) -> dict[str, str]:
        rule = dataclasses.replace(codec2.RULES[key], **change)
        with monkeypatch.context() as patched:
            patched.setattr(codec2, "RULES", {**codec2.RULES, key: rule})
            return {kind: ev2.binding_sha256(CONTRACT2, kind) for kind in codec2.SHAPES}

    assert reworded("impact:$.tests[]", source="another function of the product") == BOUND  # the author never sees it
    after = reworded("impact:$.tests[]", encoding="all of them")
    assert {kind for kind in BOUND if after[kind] != BOUND[kind]} == {"impact"}
    with monkeypatch.context() as patched:  # a word set counts for the kinds that name it
        patched.setitem(codec2.WORDS, "impact_type", {**codec2.WORDS["impact_type"], "moved": ("moved",)})
        assert {kind for kind in BOUND if ev2.binding_sha256(CONTRACT2, kind) != BOUND[kind]} == {"impact"}


def test_the_case_shapes_are_derived_from_the_codecs_rule_paths() -> None:
    """Slice 4 (Fable 5.2 review 4, finding 3): the codec the author receives is also the shape, so every rule has its leaf and
    every leaf its rule; M5a-1's pinned shapes are never read."""
    from tools.plan12_memory.m5a_codec import leaves
    from tools.plan12_memory.m5a_shape import check_spec

    for case, shape in codec2.SHAPES.items():
        own = sorted(key.partition(":")[2] for key in codec2.RULES if key.partition(":")[0] == case)
        assert sorted(leaves(shape)) == own, case
        assert check_spec(shape) == [], case
    assert set(codec2.SHAPES) == {key.partition(":")[0] for key in codec2.RULES}
    edge = codec2.SHAPES["4"]["required"]["edges"]
    assert edge["type"] == "array" and edge["items"]["type"] == "tuple" and len(edge["items"]["items"]) == 3
    assert codec2.SHAPES["6"]["required"]["unmanaged"]["required"]["suffixes_by_version"]["type"] == "map"
    assert set(codec2.SHAPES["2"]["required"]["cloud_support"]["required"]) == {"status"}  # none of M5a-1's page captures
    assert "rest" in codec2.SHAPES["1"]["required"]["managed_syntax"] and "rest" not in codec2.SHAPES["4"]
    assert set(codec2.SHAPES["4"]["optional"]) == {"encoding"}  # descriptive prose: the author's, never the product's
    assert "remaining_controls" in codec2.SHAPES["7"]["optional"] and "root" in codec2.SHAPES["4"]["required"]


def test_paths_that_give_one_node_two_kinds_have_no_shape() -> None:
    with pytest.raises(ValueError, match="two kinds"):
        codec2.shape_from_paths("x", ["$.a.b", "$.a[]"])


SHAPE = {
    "type": "object",
    "required": {"a": {"type": "any"}, "b": {"type": "object", "required": {"c": {"type": "any"}}}},
}
SHAPE_RULES = {f"s:$.{leaf}": codec2.RULES["4:$.root"] for leaf in ("a", "b.c")}


def test_an_absent_key_is_not_an_explicit_null() -> None:
    """Fable review 4, finding 3: `e.get(name)` made an omitted field equal a null one."""
    rec = {"a": None, "b": {"c": None}}
    assert ev2.score("s", rec, rec, SHAPE, [], SHAPE_RULES)["status"] == "PASS"
    for actual in ({"b": {"c": None}}, {"a": None, "b": {}}):
        result = ev2.score("s", rec, actual, SHAPE, [], SHAPE_RULES)
        assert result["status"] == "FAIL" and "shape" in result["gates"], result
    assert ev2.score_record("s", {"a": None}, {}, SHAPE, SHAPE_RULES)["status"] == "FAIL"
    assert ev2.score_record("s", {"b": {"c": None}}, {"b": {}}, SHAPE, SHAPE_RULES)["status"] == "FAIL"


def test_a_leaf_with_no_rule_fails_shape_even_when_both_sides_agree() -> None:
    rec = {"a": 1, "b": {"c": 2, "x": 3}}
    result = ev2.score("s", rec, rec, SHAPE, [], SHAPE_RULES)
    assert result["status"] == "FAIL" and result["gates"] == ["shape"]
    assert result["shape"] == ["expected: $.b: unknown field", "product: $.b: unknown field"]


def test_a_forms_own_keys_are_outside_its_shape() -> None:
    rec = {"a": 1, "b": {"c": 2}}
    form = {**rec, "conventions_sha256": "hex:" + "0" * 64, "inputs": {"controls": ["x"]}, "mirrors": "4"}
    assert ev2.score("s", form, rec, SHAPE, [], SHAPE_RULES)["status"] == "PASS"
    assert ev2.score("s", rec, form, SHAPE, [], SHAPE_RULES)["status"] == "FAIL"  # the product carries no form keys


# --- slice 4a-ii: mirror projections for cases 4, 5, 7 and 8 and their controls (Fable 5.2 review 4) ---------------------

WS = "dev.test.alpha.workspace:root:1.0.0"
GEAR = "dev.test.alpha:gear:1.0.0"
COG = "dev.test.alpha:cog:1.0.0"
CONTRACT2 = {"conventions": codec2.CONVENTIONS, "operation_table": codec2.OPERATION_TABLE}
BOUND = {kind: ev2.binding_sha256(CONTRACT2, kind) for kind in codec2.SHAPES}
PROFILE = (
    "<profiles><profile><id>dev</id><dependencies><dependency><groupId>dev.test.alpha</groupId>"
    "<artifactId>cog</artifactId><version>1.0.0</version></dependency></dependencies></profile></profiles></project>"
)


def _form(kind: str, **more: Any) -> dict[str, Any]:
    return {"mirrors": kind, "inputs": {"controls": ["reader", "models"]}, "conventions_sha256": BOUND[kind], **more}


def _controls_for(readers: dict[str, dict[str, str]], models: dict[str, tuple[str, ...]]) -> dict[str, dict[str, Any]]:
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": AT}
    payload = []
    for gav, deps in models.items():
        body = _pom(gav, deps)
        payload += [
            {**row, "url": _url(gav), "reply_body": body.decode()},
            {**row, "url": _url(gav) + ".sha1", "reply_body": hashlib.sha1(body).hexdigest()},
        ]
    out = {"models": {"schema": ev1.CONTROL_SCHEMA, "kind": "transport", "name": "models", "payload": payload}}
    for name, files in readers.items():
        out[name] = {"schema": ev1.CONTROL_SCHEMA, "kind": "reader", "name": name, "payload": {"files": files}}
    return out


def _mirror_world(tmp: Path, workspace: str | None = None, **readers: dict[str, str]) -> ev2.Verified:
    files = {"reader": {"pom.xml": workspace or _pom(WS, (GEAR, COG)).decode()}, **readers}
    repo, kit, _ = _world(tmp, control_files=_controls_for(files, {GEAR: (), COG: (GEAR,)}))
    return _load(repo, kit)


def _forms45(loaded: ev2.Verified) -> dict[str, dict[str, Any]]:
    four = _form("4")
    four.update(ev2.project_form(loaded, four, {}))
    five = _form("5", coordinates_ref="cases.c4.coordinates")
    five["paths"] = {"multiple_path_target": four["coordinates"].index(GEAR)}
    five.update(ev2.project_form(loaded, five, {"c4": four}))
    return {"c4": four, "c5": five}


def test_cases_4_and_5_project_through_the_successor_session_in_their_shapes(tmp_path: Path) -> None:
    loaded = _mirror_world(tmp_path)
    forms = _forms45(loaded)
    for name, case in (("c4", "4"), ("c5", "5")):
        record = ev2.project_form(loaded, forms[name], forms)
        assert ev2.conforms(record, codec2.SHAPES[case]) == [], (case, ev2.conforms(record, codec2.SHAPES[case]))
        assert record["notes"] == [] and record["labels"] == sorted(set(record["labels"]))
        assert ev2.evaluate_form(loaded, name, forms[name], forms)["status"] == "PASS"
    assert "answer [basis: estimate]" in forms["c4"]["labels"] and "answer [basis: declared]" in forms["c4"]["labels"]
    assert len(forms["c5"]["paths"]["all_for_target"]) == 2  # gear directly and through cog


def test_the_session_record_carries_the_raw_rows_and_the_matched_requests(tmp_path: Path) -> None:
    """Fable review 4, finding 4: case 6 and 7 projections read each matched row's raw time, body and request."""
    loaded = _mirror_world(tmp_path)
    with ev2.mirror_session(loaded, ["reader", "models"]) as (session, record):
        session.estimate(phase="explicit")
    assert record["matched"] and set(record["matched"]) <= set(record["rows"])
    first = record["rows"][record["matched"][0]]
    assert first["observed_utc"] == AT and first["request"] is None and first["body"]


def test_profile_notes_reach_the_successor_notes_and_mark_the_answer_incomplete(tmp_path: Path) -> None:
    loaded = _mirror_world(tmp_path, _pom(WS, (GEAR,)).decode().replace("</project>", PROFILE))
    record = ev2.project_form(loaded, _form("4"), {})
    assert record["notes"] == ev2.note_entries((f"profile_inactive:{WS}:dev", f"profile_inputs:{WS}:dev"), WS)
    assert record["coverage"] == ev1.codec.word("coverage", "incomplete_with_notes")


def test_an_unresolved_management_note_reaches_the_successor_notes() -> None:
    """Fable review 4, finding 5: M5a-1's note path has no place for it, so it is kept out of that path and added after."""
    raw = (f"unresolved_management:{WS}", f"profile_inactive:{WS}:dev", "limit")
    assert ev2.projectable(raw) == (f"profile_inactive:{WS}:dev", "limit")  # `limit` stays: it is a cut in cases 4 and 5
    record = ev2.successor_notes({"note_subjects": {}, "note_scope": "x", "coverage": "complete", "a": 1}, raw[:1], WS)
    assert record == {
        "a": 1,
        "coverage": ev1.codec.word("coverage", "incomplete_with_notes"),
        "notes": [{"subject": WS, "kind": "unresolved_management", "profile": ""}],
    }


def test_an_unreadable_managed_version_reaches_the_successor_notes_through_a_real_session(tmp_path: Path) -> None:
    managed = (
        "<dependencyManagement><dependencies><dependency><groupId>dev.test.alpha</groupId><artifactId>cog</artifactId>"
        "<version>${nope}</version></dependency></dependencies></dependencyManagement></project>"
    )
    loaded = _mirror_world(tmp_path, _pom(WS, (GEAR,)).decode().replace("</project>", managed))
    record = ev2.project_form(loaded, _form("4"), {})
    assert record["notes"] == [{"subject": WS, "kind": "unresolved_management", "profile": ""}]
    assert record["coverage"] == ev1.codec.word("coverage", "incomplete_with_notes")


def test_a_control_whose_mutation_does_not_fail_is_reported_as_failing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _mirror_world(tmp_path)
    forms = _forms45(loaded)
    monkeypatch.setattr(ev1, "_graph_rejections", lambda base: [("unchanged", dict(base), "graph")])
    report = ev2.regression_controls(loaded, {"c4": forms["c4"]})
    assert report["c4:unchanged"].startswith("FAIL")


def test_labels_are_the_distinct_kinds_and_bases_of_the_rows() -> None:
    rows = ["dep a [basis: estimate]", "dep b [basis: estimate]", "graph unknown: x [basis: native-only]", "plain row"]
    assert ev2.row_labels(rows) == ["answer [basis: estimate]", "unknown [basis: native-only]", "unlabelled [basis: none]"]


def test_a_native_relabel_or_a_native_only_answer_fails_labels_even_when_both_sides_agree(tmp_path: Path) -> None:
    """Fable review 4, finding 2: the operation-table gate fires on the product's projected row bases."""
    loaded = _mirror_world(tmp_path)
    forms = _forms45(loaded)
    product = ev2.project_form(loaded, forms["c4"], forms)
    for bad in ("answer [basis: native]", "answer [basis: native-only]", "unlabelled [basis: none]"):
        record = {**product, "labels": sorted([*product["labels"], bad])}
        result = ev2.score("4", {**forms["c4"], **record}, record, codec2.SHAPES["4"], ev2.mirror_cell("4"))
        assert result["status"] == "FAIL" and "labels" in result["gates"], (bad, result)


def _world8(tmp: Path) -> tuple[ev2.Verified, dict[str, Any]]:
    bare = _pom(WS, ()).decode()
    loaded = _mirror_world(tmp, bare, static={"pom.xml": bare}, native={"pom.xml": bare, "extra.txt": "x"})
    return loaded, {"mirrors": "8", "inputs": {"controls": ["static", "native"]}, "conventions_sha256": BOUND["8"]}


def test_case_8s_native_comparison_equals_nothing_without_an_independent_report(tmp_path: Path) -> None:
    """Fable review 4, finding 1: an agreed deferred value, or the product's own record, cannot pass case 8."""
    loaded, form = _world8(tmp_path)
    record = ev2.project_form(loaded, form, {})
    assert ev2.conforms(record, codec2.SHAPES["8"]) == []
    for expected in ({**form, **record}, {**form, **record, "actual_native_comparison": "deferred_to_m5a_2"}):
        result = ev2.score("8", expected, record, codec2.SHAPES["8"], ev2.mirror_cell("8"))
        assert result["status"] == "FAIL" and "labels" in result["gates"], result
        assert "actual_native_comparison" in result["differs"], result


DEP_A, DEP_B = f"{BOOT}:dep-a:1.0.0", f"{BOOT}:dep-b:1.0.0"
CAPTURED = {"c4": {"mirrors": "4", "conventions_sha256": BOUND["4"], "inputs": {"corpus_root": ROOT}}}


def _native(tmp: Path, **change: Any) -> tuple[ev2.Verified, dict[str, Any]]:
    """Case 8 beside one independent run on a captured workspace: dep-a and dep-b direct, dep-b bringing dep-a too."""
    rows = [*_served(ROOT, (DEP_A, DEP_B)), *_served(DEP_A), *_served(DEP_B, (DEP_A,))]
    report = {
        "schema": ev2.NATIVE_SCHEMA,
        "workspace": {"corpus_root": ROOT},
        "recipe": ev2.NATIVE_RECIPE,
        "files": {"pom.xml": hashlib.sha256(_pom(ROOT, (DEP_A, DEP_B))).hexdigest()},
        "root": ROOT,
        "nodes": [[DEP_A, "compile"], [DEP_B, "compile"]],
        "edges": [[ROOT, DEP_A], [ROOT, DEP_B]],
        "unprinted": [[DEP_B, DEP_A, "compile"]],
        "requested": [],
        "tool": "maven 3.9.6, maven-dependency-plugin 3.11.0",
        "executor": "a person who is not this product",
        "observed_utc": AT,
        **change,
    }
    bare = {"pom.xml": _pom(WS).decode()}
    controls = _controls_for({"static-8": bare, "native-8": {**bare, "extra.txt": "x"}}, {})
    entry = {"kit_path": "kit/native/run.json", **_write(tmp / "kit" / "native" / "run.json", ev1.canonical(report))}
    repo, kit, _ = _world(tmp, rows=rows, control_files=controls, native_reports={"run": entry})
    loaded = _load(repo, kit)
    loaded = dataclasses.replace(loaded, contract={**loaded.contract, "cases": {"8": {"mode": "synthetic_only"}}})
    return loaded, {"mirrors": "8", "inputs": {"controls": ["static-8", "native-8"]}, "conventions_sha256": BOUND["8"]}


def test_case_8_is_supported_only_by_an_independent_run_that_agrees(tmp_path: Path) -> None:
    loaded, form = _native(tmp_path)
    assert loaded.custody["native report run"] == "PASS"
    record = ev2.project_form(loaded, form, CAPTURED)
    assert record["actual_native_comparison"] == "supported"
    assert ev2.evaluate_form(loaded, "c8", {**form, **record}, CAPTURED)["status"] == "PASS"
    report = ev2.regression_controls(loaded, {**CAPTURED, "c8": form})
    assert set(report.values()) == {"PASS"}, report
    faults = (
        *("file-changed", "file-added", "node-dropped", "node-doubled", "edge-dropped", "edge-moved", "scope-flipped"),
        *("path-unproven", "path-scope-flipped", "path-scope-corrected"),
    )
    assert {f"c8:native-{fault}-in-run" for fault in faults} <= set(report)
    for name, faulty in ev2._native_faults(loaded):
        assert ev2.native_word(faulty, CAPTURED) == ev1._NO_WORD, name
    unrun = {**CAPTURED, "c5": {"mirrors": "5", "inputs": {"corpus_root": "org.y:app:1"}}}
    assert ev2.native_word(loaded, unrun) == ev1._NO_WORD  # a captured graph nobody ran natively is not supported
    assert ev2.native_word(loaded, {}) == ev1._NO_WORD  # nor is a run no form's claim rests on


def test_case_8_can_name_the_run_it_rests_on(tmp_path: Path) -> None:
    """Codex's design review, 5: any pinned run of any captured workspace answered for the comparison."""
    loaded, form = _native(tmp_path)
    broken = dataclasses.replace(loaded, native={**loaded.native, "old": {**loaded.native["run"], "nodes": []}})

    def word(name: str, forms: Any = CAPTURED) -> str:
        named = {**form, "inputs": {**form["inputs"], "ask": {"inputs.native": name}}}
        return str(ev2.project_form(broken, named, forms)["actual_native_comparison"])

    assert word("run") == "supported"
    assert word("old") == word("none") == word("run", {}) == ev1._NO_WORD
    assert ev2.project_form(broken, form, CAPTURED)["actual_native_comparison"] == ev1._NO_WORD  # unnamed: every run must agree


def test_a_trees_test_part_is_outside_the_graph_it_is_compared_with(tmp_path: Path) -> None:
    tested = {
        "nodes": [[DEP_A, "compile"], [DEP_B, "compile"], ["org.t:t:1", "test"]],
        "edges": [[ROOT, DEP_A], [ROOT, DEP_B], [ROOT, "org.t:t:1"]],
    }
    assert ev2.native_word(_native(tmp_path, **tested)[0], CAPTURED) == "supported"


def test_a_scope_the_run_states_takes_the_place_of_the_one_its_tree_implies() -> None:
    """A compile node the tree prints under `b`, whose path there is runtime: a product with both scopes on that path is not proven."""
    from optimus.context.dependency_native import input_manifest

    report = {
        "root": "r",
        "files": {},
        "nodes": [["b", "compile"], ["x", "compile"]],
        "edges": [["r", "b"], ["b", "x"]],
        "unprinted": [["r", "x", "compile"], ["b", "x", "runtime"]],
        "requested": [],
    }

    def agrees(*edges: tuple[str, str, str]) -> bool:
        closure = SimpleNamespace(nodes=["r", "b", "x"], edges=[SimpleNamespace(source=a, target=b, scope=c) for a, b, c in edges])
        return ev2.native_agrees(report, input_manifest(ev2._native_recipe(), {}), closure)

    proven = (("r", "b", "compile"), ("r", "x", "compile"), ("b", "x", "runtime"))
    assert agrees(*proven)
    assert not agrees(*proven, ("b", "x", "compile"))


def test_a_component_kept_below_a_test_dependency_is_still_in_the_graph() -> None:
    """Fable's code review, 2: Maven keeps the nearest `x`, below the test `t`, and widens it to the scope of its farther compile path."""
    from optimus.context.dependency_native import input_manifest

    report = {
        "root": "r",
        "files": {},
        "nodes": [["a", "compile"], ["b", "compile"], ["t", "test"], ["x", "compile"], ["y", "compile"]],
        "edges": [["r", "a"], ["a", "b"], ["r", "t"], ["t", "x"], ["x", "y"]],
        "unprinted": [["b", "x", "compile"]],
        "requested": [],
    }

    def agrees(*edges: tuple[str, str], **change: Any) -> bool:
        closure = SimpleNamespace(
            nodes=["r", "a", "b", "x", "y"], edges=[SimpleNamespace(source=a, target=b, scope="compile") for a, b in edges]
        )
        return ev2.native_agrees({**report, **change}, input_manifest(ev2._native_recipe(), {}), closure)

    right = (("r", "a"), ("a", "b"), ("b", "x"), ("x", "y"))
    assert agrees(*right)
    assert not agrees(*right, ("t", "x"))  # the test part's own request is no edge of the graph
    assert not agrees(*right[:-1])
    assert not agrees(*right, unprinted=[])  # nothing says which runtime path reaches `x`
    two = [["a", "x", "runtime"], ["b", "x", "compile"]]
    closure = SimpleNamespace(
        nodes=["r", "a", "b", "x", "y"],
        edges=[
            SimpleNamespace(source=a, target=b, scope="runtime" if (a, b) == ("a", "x") else "compile") for a, b in (*right, ("a", "x"))
        ],
    )
    assert not ev2.native_agrees(
        {**report, "unprinted": two}, input_manifest(ev2._native_recipe(), {}), closure
    )  # which of the two is `x`'s path?


def test_a_kept_components_scope_is_not_taken_for_its_nearest_requests() -> None:
    """Codex's code review, 1: `a` asks for `x` as runtime, the farther `c` as compile. Maven keeps `x` below `a` and prints it as compile."""
    from optimus.context.dependency_native import input_manifest

    report = {
        "root": "r",
        "files": {},
        "nodes": [["a", "compile"], ["b", "compile"], ["c", "compile"], ["x", "compile"]],
        "edges": [["r", "a"], ["a", "x"], ["r", "b"], ["b", "c"]],
        "unprinted": [["c", "x", "compile"]],
        "requested": [["a", "x", "runtime"]],
    }

    def agrees(nearest: str, requester: str = "compile", **change: Any) -> bool:
        edges = (("r", "a", requester), ("a", "x", nearest), ("r", "b", "compile"), ("b", "c", "compile"), ("c", "x", "compile"))
        closure = SimpleNamespace(
            nodes=["r", "a", "b", "c", "x"], edges=[SimpleNamespace(source=a, target=b, scope=c) for a, b, c in edges]
        )
        return ev2.native_agrees({**report, **change}, input_manifest(ev2._native_recipe(), {}), closure)

    assert agrees("runtime") and not agrees("compile")
    assert agrees("compile", requested=[["a", "x", "compile"]])
    for unproven in ([], [["a", "x", "unproven"]], [["a", "x", "runtime"], ["b", "c", "compile"]], [["a", "x", "runtime"]] * 2):
        assert not agrees("runtime", requested=unproven) and not agrees("compile", requested=unproven)
    below_runtime = [[node, "runtime" if node == "a" else scope] for node, scope in report["nodes"]]
    below = {"requester": "runtime", "nodes": below_runtime, "requested": [["a", "x", "compile"]]}
    assert agrees("runtime", **below) and not agrees("compile", **below)  # what a runtime component asks for is runtime
    for unproven in ("unproven", "provided", "test"):  # a runtime requester does not make up for a scope nothing shows
        assert not agrees("runtime", **{**below, "requested": [["a", "x", unproven]]})


def test_what_a_widened_component_asks_for_stays_open() -> None:
    """Codex's second code review, 1: `x` is runtime below `a` and compile only through `c`, so its printed scope says nothing of its own path."""
    from optimus.context.dependency_native import input_manifest

    report = {
        "root": "r",
        "files": {},
        "nodes": [[node, "compile"] for node in "abcxy"],
        "edges": [["r", "a"], ["a", "x"], ["x", "y"], ["r", "b"], ["b", "c"]],
        "unprinted": [["c", "x", "compile"], ["c", "y", "compile"]],
    }

    def agrees(kept: str, below: str, alone: bool = False) -> bool:
        edges = [("r", "a", "compile"), ("a", "x", kept), ("x", "y", below), ("r", "b", "compile"), ("b", "c", "compile")]
        edges += [("c", "x", "compile")] if alone else [("c", "x", "compile"), ("c", "y", "compile")]
        closure = SimpleNamespace(nodes=["r", *"abcxy"], edges=[SimpleNamespace(source=a, target=b, scope=c) for a, b, c in edges])
        asked = {**report, "requested": [["a", "x", kept], ["x", "y", "compile"]]}
        if alone:  # Codex's third code review, 1: nothing else asks for `y`, so its edge is not even an open one
            asked = {**asked, "requested": [["a", "x", kept]], "unprinted": [["c", "x", "compile"]]}
        return ev2.native_agrees(asked, input_manifest(ev2._native_recipe(), {}), closure)

    assert agrees("compile", "compile")
    assert not agrees("runtime", "compile") and not agrees("runtime", "runtime")
    assert agrees("compile", "compile", alone=True) and not agrees("runtime", "compile", alone=True)


def test_both_case_8_variants_carry_their_rows_bases(tmp_path: Path) -> None:
    """Codex's code review, 5: only the static variant's rows were read, so a native claim on the other's could pass."""
    loaded, form = _native(tmp_path)
    real = ev1._host_session

    @contextlib.contextmanager
    def claiming(world: Any, files: Any, *rest: Any) -> Any:
        with real(world, files, *rest) as session:
            if "extra.txt" not in files:
                yield session
                return
            asked = session.conflicts
            claim = "conflict: none [basis: native]"
            tampered = SimpleNamespace(
                estimate=session.estimate, conflicts=lambda **k: dataclasses.replace(asked(**k), rows=(*asked(**k).rows, claim))
            )
            yield tampered

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ev1, "_host_session", claiming)
        record = ev2.project_form(loaded, form, CAPTURED)
    assert "answer [basis: native]" in record["labels"]


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"recipe": "compile module=."},
        {"nodes": [["a"]]},
        {"unprinted": [["a", "b"]]},
        {"requested": [["a", "b"]]},
        {"workspace": {}},
        {"executor": ""},
        {"files": {"pom.xml": 1}},
        {"schema": "x"},
    ],
)
def test_a_malformed_native_report_is_refused(tmp_path: Path, change: dict[str, Any]) -> None:
    with pytest.raises(ev2.Refused, match="native report run"):
        _native(tmp_path, **change)


def test_case_8s_rules_tell_an_author_which_label_an_answer_carries() -> None:
    from context_engine.dependency_evidence import STATIC_LABEL
    from context_engine.native_answers import NATIVE_LABEL

    told = {path: text for path, (_cls, text) in codec2.rules_of("8")["fields"].items()}
    assert STATIC_LABEL in told["$.static_reader_label"] and NATIVE_LABEL in told["$.static_reader_label"]
    assert "no pinned report" in told["$.synthetic_native_shaped_reader_label"]
    assert all(told.values())


def test_case_8_variants_whose_notes_differ_fail_notes() -> None:
    same = ev2.case8_record({"static": {"labels": ("a",), "notes": ()}, "native": {"labels": ("b",), "notes": ()}}, [], None, WS)
    assert same["notes"] == []
    observed = {"static": {"labels": ("a",), "notes": ()}, "native": {"labels": ("b",), "notes": (f"repositories:{WS}",)}}
    differ = ev2.case8_record(observed, [], None, WS)
    result = ev2.score("8", differ, differ, codec2.SHAPES["8"], ev2.mirror_cell("8"))
    assert result["status"] == "FAIL" and "notes" in result["gates"]


def test_every_regression_control_fails_its_own_gate(tmp_path: Path) -> None:
    """Fable review 4, findings 6 and 8: before the author's forms exist, the base is the product's own projection, so these
    prove the scorer's sensitivity only; slice 5 reruns them on the pilot forms."""
    loaded = _mirror_world(tmp_path)
    forms = _forms45(loaded)
    loaded8, form8 = _world8(tmp_path / "eight")
    report = {**ev2.regression_controls(loaded, forms), **ev2.regression_controls(loaded8, {"c8": form8})}
    failing = {label: verdict for label, verdict in report.items() if verdict != "PASS"}
    assert not failing, failing
    for wanted in ("c4:note-added", "c4:note-duplicated", "c4:note-profile-on-a-plain-kind", "c4:label-native", "c5:note-added"):
        assert wanted in report
    assert {"c8:native-comparison-deferred", "c8:resolved-wording-on-static-evidence", "c8:both-labels-from-one-workspace"} <= set(report)
    assert {"c4:edge-dropped", "c4:edge-scope-flipped", "c4:node-changed", "c5:path-dropped", "c5:prose-coordinates-ref"} <= set(report)
    profiled = _mirror_world(tmp_path / "profiled", _pom(WS, (GEAR,)).decode().replace("</project>", PROFILE))
    noted = ev2.regression_controls(profiled, {"p4": _form("4")})
    assert {"p4:note-removed", "p4:note-kind-changed", "p4:note-order-reversed"} <= set(noted)
    assert all(verdict == "PASS" for verdict in noted.values()), noted


def test_a_form_bound_to_other_conventions_is_refused_before_projection(tmp_path: Path) -> None:
    loaded = _mirror_world(tmp_path)
    forms = _forms45(loaded)
    with pytest.raises(ev2.Refused, match="holds sealing"):
        ev2.evaluate_form(loaded, "c4", {**forms["c4"], "conventions_sha256": "hex:" + "0" * 64}, forms)


def test_a_case_with_no_mirror_is_not_scored(tmp_path: Path) -> None:
    loaded = _mirror_world(tmp_path)
    with pytest.raises(ev2.Unprojected, match="no mirror projection"):
        ev2.project_form(loaded, {**_form("4"), "mirrors": "9"}, {})


def test_no_successor_module_reaches_a_waiver_or_m5a1s_scorer() -> None:
    """Design D1: the successor never imports or calls M5a-1's waiver scorer, its waiver sets or its rule-bound scorer."""
    import ast

    banned = {"WAIVED_AT_OPENING", "ENTRY_WAIVED_AT_OPENING", "waive_at_opening", "drop_uncoded_entries", "score_opening"}
    m5a1_scorer = {"score_record", "canonical_record", "RULES"}
    for module in ("tools/plan12_memory/m5a2_evaluate.py", "tools/plan12_memory/m5a2_codec.py"):
        tree = ast.parse(Path(module).read_text(encoding="utf-8"))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not names & banned, module
        reached = {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "m5a1"
        }
        assert not reached & (m5a1_scorer - ({"RULES"} if module.endswith("m5a2_codec.py") else set())), module


# --- slice 4b: the Gradle and uv inventories and case 6's mirror (Fable 5.2 review 5) --------------------------------------------

GRADLE_KIT = {
    "settings.gradle": "rootProject.name = 'shop'\n",
    "gradle/libs.versions.toml": '[versions]\ngear = "3.1"\n[libraries]\ngear = { module = "org.acme:gear", version.ref = "gear" }\n',
    "build.gradle": (
        "plugins {\n    id 'java'\n}\n"
        "dependencies {\n"
        "    implementation platform('org.acme:bom:1.0')\n"  # line 5
        "    implementation libs.gear\n"
        "    implementation 'org.acme:core'\n"
        '    runtimeOnly "org.acme:driver:$driver"\n'
        "    implementation('org.acme:cog:2.0') { transitive = false }\n"
        "    constraints {\n        implementation 'org.acme:pinned:2.0'\n    }\n"  # line 11
        "}\n"
    ),
    "gradle.lockfile": (
        "org.acme:pinned:2.0=runtimeClasspath\norg.acme:core:1.4=runtimeClasspath,compileClasspath\nempty=annotationProcessor\n"
    ),
}
PYPI = '{ registry = "https://pypi.org/simple" }'
UV_KIT = {
    "pyproject.toml": (
        '[project]\nname = "app"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        'dependencies = ["gear", "winlib; sys_platform == \'win32\'", "kernel; platform_release == \'x\'", "tool"]\n'
        '[project.optional-dependencies]\nfast = ["speed"]\n[dependency-groups]\ntest = ["check"]\n'
        '[[tool.uv.index]]\nname = "acme"\nurl = "https://pypi.acme.example:8443/simple"\n'
    ),
    "uv.lock": (
        'version = 1\nrequires-python = ">=3.12"\n'
        '[[package]]\nname = "app"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
        'dependencies = [{ name = "gear" }, { name = "winlib", marker = "sys_platform == \'win32\'" },'
        ' { name = "kernel", marker = "platform_release == \'x\'" }, { name = "tool" }]\n'
        '[package.optional-dependencies]\nfast = [{ name = "speed" }]\n[package.dev-dependencies]\ntest = [{ name = "check" }]\n'
        '[package.metadata]\nrequires-dist = [{ name = "gear" }, { name = "winlib", marker = "sys_platform == \'win32\'" },'
        ' { name = "kernel", marker = "platform_release == \'x\'" }, { name = "tool" }, { name = "speed", marker = "extra == \'fast\'" }]\n'
        '[package.metadata.requires-dev]\ntest = [{ name = "check" }]\n'
        + "".join(
            f'[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {source}\n{deps}'
            for name, version, source, deps in (
                ("check", "1.0", PYPI, ""),
                ("cog", "2.0", PYPI, ""),
                ("gear", "1.0", PYPI, 'dependencies = [{ name = "cog" }]\n'),
                ("kernel", "1.0", PYPI, ""),
                ("speed", "1.0", PYPI, ""),
                ("tool", "1.0", '{ registry = "https://user@pypi.acme.example:8443/simple" }', ""),
                ("winlib", "1.0", PYPI, ""),
            )
        )
    ),
}
LINUX: dict[str, Any] = {"python": "3.12.4", "platform": "linux", "machine": "x86_64", "extras": ["fast"], "groups": ["test"]}


def _kit_world(tmp: Path, **readers: dict[str, str]) -> ev2.Verified:
    repo, kit, _ = _world(tmp, control_files=_controls_for(readers, {}))
    return _load(repo, kit)


def _filled(loaded: ev2.Verified, form: dict[str, Any]) -> dict[str, Any]:
    return {**form, **ev2.project_form(loaded, form, {})}


def _inventory_forms(loaded: ev2.Verified) -> dict[str, dict[str, Any]]:
    gradle = {
        "mirrors": "gradle-inventory",
        "module": ".",
        "inputs": {"controls": ["gradle"]},
        "conventions_sha256": BOUND["gradle-inventory"],
    }
    uv = {
        "mirrors": "uv-inventory",
        "module": ".",
        "target": LINUX,
        "inputs": {"controls": ["uv"]},
        "conventions_sha256": BOUND["uv-inventory"],
    }
    return {"g": _filled(loaded, gradle), "u": _filled(loaded, uv)}


def test_a_gradle_module_projects_its_declared_and_locked_facts(tmp_path: Path) -> None:
    """Written by hand from the build files and the conventions, as the author will."""
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    record = ev2.project_form(loaded, {"mirrors": "gradle-inventory", "module": ".", "inputs": {"controls": ["gradle"]}}, {})

    def declared(coordinate: str, line: int, kind: str = "module", via: str = "") -> dict[str, str]:
        return {"configuration": "implementation", "coordinate": coordinate, "kind": kind, "source": f"build.gradle:{line}", "via": via}

    assert record == {
        "module": ".",
        "declarations": [
            declared("org.acme:bom:1.0", 5, "platform"),
            declared("org.acme:gear:3.1", 6, via="libs.gear"),
            declared("org.acme:core", 7),
            declared("org.acme:cog:2.0", 9),
            declared("org.acme:pinned:2.0", 11, "constraint"),
        ],
        "unresolved": [{"source": "build.gradle:8", "class": "dynamic"}, {"source": "build.gradle:9", "class": "unsupported"}],
        "lock": [
            {"coordinate": "org.acme:core:1.4", "configurations": ["compileClasspath", "runtimeClasspath"]},
            {"coordinate": "org.acme:pinned:2.0", "configurations": ["runtimeClasspath"]},
        ],
        "lock_empty": ["annotationProcessor"],
        "graph": {"why": "unknown", "conflicts": "unknown", "diff": "unknown"},
        "coverage": "incomplete",
        "labels": ["answer [basis: declared]", "answer [basis: lock]", "unknown [basis: native-only]"],
    }


def test_a_uv_project_projects_for_its_own_target(tmp_path: Path) -> None:
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    form = {"mirrors": "uv-inventory", "module": ".", "target": LINUX, "inputs": {"controls": ["uv"]}}
    record = ev2.project_form(loaded, form, {})
    assert record == {
        "module": ".",
        "target": LINUX,
        "root": "app==0.1.0",
        "coordinates": ["app==0.1.0", "check==1.0", "cog==2.0", "gear==1.0", "speed==1.0", "tool==1.0"],
        "sources": ["pypi", "pypi", "pypi", "pypi", "registry:pypi.acme.example"],
        "direct": [1, 3, 4, 5],
        "edges": [[0, 1, "group test"], [0, 3, ""], [0, 4, "extra fast"], [0, 5, ""], [3, 2, ""]],
        "frontier": [{"from": "app", "to": "kernel", "reason": "target_unknown"}],
        "stale": [],
        "coverage": "incomplete",
        "labels": ["answer [basis: declared]", "answer [basis: lock]"],
    }
    windows = ev2.project_form(loaded, {**form, "target": {**LINUX, "platform": "win32", "extras": [], "groups": []}}, {})
    assert windows["coordinates"] == ["app==0.1.0", "cog==2.0", "gear==1.0", "tool==1.0", "winlib==1.0"]


def test_the_inventory_forms_fit_their_shapes_and_pass(tmp_path: Path) -> None:
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    for name, form in _inventory_forms(loaded).items():
        assert ev2.evaluate_form(loaded, name, form, {}) == {"status": "PASS", "differs": [], "gates": []}, name


def test_every_code_the_gradle_scanner_emits_has_one_class() -> None:
    """Fable review 5, finding 2: the codes come from the source, so a new one fails here until the codec classes it."""
    import ast

    tree = ast.parse(Path("src/context_engine/gradle_dependency.py").read_text(encoding="utf-8"))
    emitted: set[str] = set()

    def words(node: ast.AST | None) -> set[str]:
        """The string constants a value can be, not those its condition tests."""
        if isinstance(node, ast.IfExp):
            return words(node.body) | words(node.orelse)
        if isinstance(node, ast.Tuple):
            return set().union(*map(words, node.elts))
        return {node.value} if isinstance(node, ast.Constant) and isinstance(node.value, str) else set()

    for fn in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "limit":
                emitted |= words(node.args[1])
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Constant) and fn.name.lstrip("_") in (
                "declarations", "alias", "notation", "map_notation"
            ):  # fmt: skip
                emitted |= words(node.value)
            elif isinstance(node, ast.Assign) and fn.name == "limit":
                emitted |= words(node.value)
    assert emitted == set(codec2.GRADLE_CLASSES)


def test_the_uv_word_sets_are_the_codes_the_projection_emits() -> None:
    source = Path("src/context_engine/uv_dependency.py").read_text(encoding="utf-8")
    assert set(re.findall(r'reasons\.append\("(\w+)"\)', source)) == set(codec2.WORDS["uv_stale"])
    stops = set(re.findall(r'frontier\.append\(f"(\w+):', source))
    assert stops == set(codec2.WORDS["uv_frontier"])


def test_a_graph_or_completeness_claim_both_sides_share_still_fails(tmp_path: Path) -> None:
    """Fable review 5, finding 3."""
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    forms = _inventory_forms(loaded)
    product = {name: ev2.project_form(loaded, form, {}) for name, form in forms.items()}
    for name, change, gate in (
        ("g", {"graph": {**product["g"]["graph"], "why": "answered"}}, "labels"),
        ("g", {"coverage": "complete"}, "completeness"),
        ("u", {"coverage": "complete"}, "completeness"),
        ("u", {"frontier": []}, "completeness"),  # incomplete with nothing to show for it
    ):
        kind = forms[name]["mirrors"]
        wrong = {**product[name], **change}
        result = ev2.score(kind, {**forms[name], **wrong}, wrong, codec2.SHAPES[kind], ev2.mirror_cell(kind))
        assert result["status"] == "FAIL" and gate in result["gates"], (name, change, result)


@pytest.mark.parametrize(
    ("change", "match"),
    [
        ({"gradle.lockfile": "not a lock line\n"}, "no class"),
        ({"gradle/libs.versions.toml": "= broken"}, "no class"),
    ],
)
def test_a_gradle_module_with_an_unusable_file_is_unprojected(tmp_path: Path, change: dict[str, str], match: str) -> None:
    loaded = _kit_world(tmp_path, gradle={**GRADLE_KIT, **change})
    with pytest.raises(ev2.Unprojected, match=match):
        ev2.project_form(loaded, {"mirrors": "gradle-inventory", "module": ".", "inputs": {"controls": ["gradle"]}}, {})


def test_a_row_the_renderer_drops_or_a_note_it_adds_is_unprojected(tmp_path: Path) -> None:
    """Fable review 5, finding 4: the typed result alone would miss what the user is not shown."""
    import dataclasses

    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    form = {"mirrors": "uv-inventory", "module": ".", "target": LINUX, "inputs": {"controls": ["uv"]}}
    estimate, inventory = ev2._observe_uv(loaded, form)
    fewer = dataclasses.replace(inventory, rows=tuple(row for row in inventory.rows if not row.startswith("dep cog")))
    with pytest.raises(ev2.Unprojected, match="rendered packages"):
        ev2.uv_record(estimate, fewer)
    with pytest.raises(ev2.Unprojected, match="no field for"):
        ev2.uv_record(estimate, dataclasses.replace(inventory, frontier=("something new",)))
    with pytest.raises(ev2.Unprojected, match="unsupported-source"):
        noted = ("unsupported_source git: gear==1.0; never looked up publicly",)
        ev2.uv_record(estimate, dataclasses.replace(inventory, frontier=noted))
    observed = ev2._observe_gradle(loaded, {"module": ".", "inputs": {"controls": ["gradle"]}})
    with pytest.raises(ev2.Unprojected, match="native-report"):
        ev2.gradle_record(observed[0], {**observed[1], "why": observed[0]})


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ("org.acme:cog:2.0 in", "org.acme:cog:2.1 in", "declarations"),
        ("cog:2.0 in implementation at", "cog:2.0 in api at", "declarations"),
        ("cog:2.0 in implementation at", "cog:2.0 in custom at", ""),  # a name without its `(scope unknown)`
        ("build.gradle:9", "build.gradle:10", "declarations"),
        ("declared platform", "declared enforced platform", "declarations"),
        (" via libs.gear", "", "declarations"),
        ("core (no version)", "core", "declarations"),
        ("lock org.acme:core:1.4", "lock org.acme:core:1.5", "lock"),
        ("in runtimeClasspath [", "in compileClasspath [", "lock"),
        ("empty in annotationProcessor", "empty in runtimeClasspath", "lock_empty"),
        ("module . [", "module web [", "module"),
        ("lock org.acme", "locked org.acme", ""),
        ("graph unknown", "graph", ""),
    ],
)
def test_a_gradle_row_that_shows_something_else_is_scored_as_shown(tmp_path: Path, old: str, new: str, field: str) -> None:
    """Codex's CP2 review, major 6: the scan and the lock were scored, and the rows were only counted."""
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    inventory, graph = ev2._observe_gradle(loaded, {"module": ".", "inputs": {"controls": ["gradle"]}})
    shown = dataclasses.replace(inventory, rows=tuple(row.replace(old, new) for row in inventory.rows))
    assert shown != inventory
    if not field:
        with pytest.raises(ev2.Unprojected, match="Gradle"):
            ev2.gradle_record(shown, graph)
        return
    right, wrong = ev2.gradle_record(inventory, graph), ev2.gradle_record(shown, graph)
    differs = [name for name in right if right[name] != wrong[name]]
    assert differs == ([] if old.startswith("core (no") else [field])


@pytest.mark.parametrize(
    ("old", "new", "field"),
    [
        ("python 3.12.4", "python 3.13.0", "target"),
        ("on linux", "on win32", "target"),
        ("extra fast", "extra slow", "target"),
    ],
)
def test_a_uv_heading_that_shows_something_else_is_scored_as_shown(tmp_path: Path, old: str, new: str, field: str) -> None:
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    estimate, inventory = ev2._observe_uv(loaded, {"module": ".", "target": LINUX, "inputs": {"controls": ["uv"]}})
    shown = dataclasses.replace(inventory, rows=(inventory.rows[0].replace(old, new), *inventory.rows[1:]))
    assert shown != inventory, inventory.rows[0]
    assert ev2.uv_record(estimate, inventory)[field] != ev2.uv_record(estimate, shown)[field]
    renamed = inventory.rows[0].replace("app==0.1.0", "app==0.2.0")
    for rows in (inventory.rows[1:], (renamed, *inventory.rows[1:])):
        with pytest.raises(ev2.Unprojected, match="no one row"):
            ev2.uv_record(estimate, dataclasses.replace(inventory, rows=rows))


def test_every_inventory_control_fails_its_own_gate_and_an_indifferent_kit_is_reported(tmp_path: Path) -> None:
    """Fable review 5, finding 6: the same lock for another target, without its group and without its extra, and a project file
    changed after the lock, are real replays; a kit with no such case makes its control FAIL instead of passing empty."""
    loaded = _kit_world(tmp_path, gradle=GRADLE_KIT, uv=UV_KIT)
    report = ev2.regression_controls(loaded, _inventory_forms(loaded))
    assert {label: verdict for label, verdict in report.items() if verdict != "PASS"} == {}
    wanted = {"g:why-claimed", "g:lock-called-estimate", "g:unresolved-called-a-declaration", "g:lock-configuration-dropped"}
    wanted |= {"u:another-target", "u:without-the-groups", "u:without-the-extras", "u:stale-project", "u:unstated-target"}
    assert wanted <= set(report)
    added = {**UV_KIT, "pyproject.toml": UV_KIT["pyproject.toml"].replace('dependencies = ["gear"', 'dependencies = ["late", "gear"', 1)}
    stale = _kit_world(tmp_path / "stale", gradle=GRADLE_KIT, uv=added)  # as the pilot's author leaves it (slice 5c)
    forms = _inventory_forms(stale)
    assert forms["u"]["stale"] == ["requires_dist_changed"]
    assert {label: verdict for label, verdict in ev2.regression_controls(stale, forms).items() if verdict != "PASS"} == {}
    plain = {**UV_KIT, "uv.lock": UV_KIT["uv.lock"].replace("sys_platform == 'win32'", "python_version > '3'")}
    plain["pyproject.toml"] = UV_KIT["pyproject.toml"].replace("sys_platform == 'win32'", "python_version > '3'")
    indifferent = _kit_world(tmp_path / "plain", gradle={**GRADLE_KIT, "gradle.lockfile": "empty=\n"}, uv=plain)
    weak = ev2.regression_controls(indifferent, _inventory_forms(indifferent))
    assert weak["u:another-target"].startswith("FAIL") and weak["g:lock-configuration-dropped"].startswith("FAIL")


def _world6(tmp: Path, change: tuple[str, str] = ("", "")) -> tuple[ev2.Verified, dict[str, dict[str, Any]]]:
    """p and r ask for z:1 and q for z:2 (the unmanaged conflict); the root's imported BOM manages m through a property."""
    names = ("p", "q", "r", "m", "z")
    p, q, r, m, _z = (f"dev.test.alpha:{name}" for name in names)
    z = "dev.test.alpha:z"
    controls = _controls_for({"reader": {}}, {f"{p}:1": (f"{z}:1",), f"{q}:1": (f"{z}:2",), f"{r}:1": (f"{z}:1",), f"{m}:1": ()})
    managed = (
        "<packaging>pom</packaging><properties><m.version>1</m.version></properties><dependencyManagement><dependencies><dependency>"
        "<groupId>dev.test.alpha</groupId><artifactId>m</artifactId><version>${m.version}</version></dependency></dependencies>"
        "</dependencyManagement></project>"
    )
    bom = _pom("dev.test.alpha:bom:1").decode().replace("</project>", managed)
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": AT}
    controls["models"]["payload"] += [
        {**row, "url": _url("dev.test.alpha:bom:1"), "reply_body": bom},
        {**row, "url": _url("dev.test.alpha:bom:1") + ".sha1", "reply_body": hashlib.sha1(bom.encode()).hexdigest()},
    ]
    imported = (
        "<dependencyManagement><dependencies><dependency><groupId>dev.test.alpha</groupId><artifactId>bom</artifactId><version>1</version>"
        "<type>pom</type><scope>import</scope></dependency></dependencies></dependencyManagement>"
    )
    root = _pom(WS, (f"{m}:1", f"{p}:1", f"{q}:1", f"{r}:1")).decode()
    root = root.replace("<artifactId>m</artifactId><version>1</version>", "<artifactId>m</artifactId>")
    assert "<artifactId>m</artifactId></dependency>" in root
    controls["reader"]["payload"]["files"] = {"pom.xml": root.replace("<dependencies>", imported + "<dependencies>", 1)}
    files = controls["reader"]["payload"]["files"]
    files["pom.xml"] = files["pom.xml"].replace(*change, 1)
    repo, kit, _ = _world(tmp, control_files=controls)
    loaded = _load(repo, kit)
    four = _form("4")
    four.update(ev2.project_form(loaded, four, {}))
    ref = {"coordinates_ref": "cases.c4.coordinates"}
    six = _form("6", managed={**ref, "key": m}, unmanaged={**ref, "key": z})
    forms = {"c4": four, "c6": six}
    six.update(ev2.project_form(loaded, six, forms))
    return loaded, forms


def test_case_6_projects_both_halves_through_the_successor_session(tmp_path: Path) -> None:
    loaded, forms = _world6(tmp_path)
    record = ev2.project_form(loaded, forms["c6"], forms)
    assert ev2.conforms(record, codec2.SHAPES["6"]) == []
    assert record["unmanaged"]["versions"] == ["1", "2"] and record["managed"]["effective_version"] == "1"
    assert record["managed"]["management_source"] == "dev.test.alpha:bom:1" and record["managed"]["management_property"] == "m.version"
    assert record["labels"] and all("[basis: estimate]" in label for label in record["labels"])
    assert record["managed"]["notes"] == record["unmanaged"]["notes"] == []
    assert ev2.evaluate_form(loaded, "c6", forms["c6"], forms) == {"status": "PASS", "differs": [], "gates": []}


def test_a_question_is_asked_from_its_inputs_and_never_from_the_answer(tmp_path: Path) -> None:
    """Codex's design review, 4: the evaluator learned from the answer which target, key or module to ask about."""
    for name in ("why", "conflict", "inventories"):
        (tmp_path / name).mkdir()
    why, whys = _pilot_world(tmp_path / "why")
    conflict, conflicts = _world6(tmp_path / "conflict")
    both = _kit_world(tmp_path / "inventories", gradle={**GRADLE_KIT, "other/build.gradle": "plugins {}\n"}, uv=UV_KIT)
    kits = _inventory_forms(both)
    near = whys["c4"]["coordinates"][whys["c5"]["paths"]["multiple_path_target"]]
    far = next(i for i, text in enumerate(whys["c4"]["coordinates"]) if i and text != near)
    keys = {f"{half}.key": conflicts["c6"][half]["key"] for half in ("managed", "unmanaged")}
    worlds: list[tuple[Any, Any, str, dict[str, Any], dict[str, Any]]] = [
        (why, whys, "c5", {"paths.multiple_path_target": near}, {"paths": {**whys["c5"]["paths"], "multiple_path_target": far}}),
        (conflict, conflicts, "c6", keys, {"unmanaged": {**conflicts["c6"]["unmanaged"], "key": "dev.test.alpha:p"}}),
        (both, kits, "g", {"module": "."}, {"module": "other"}),
        (both, kits, "u", {"module": ".", "target": LINUX}, {"target": {**LINUX, "platform": "win32"}}),
    ]
    for loaded, forms, name, ask, other in worlds:
        answer = forms[name]
        form = {**answer, "inputs": {**answer["inputs"], "ask": ask}}
        assert ev2.evaluate_form(loaded, name, form, forms)["status"] == "PASS", name
        bare = {key: form[key] for key in ("mirrors", "inputs", "conventions_sha256")}
        assert ev2.project_form(loaded, bare, forms)  # the question alone can be asked, before anyone answers it
        wrong = ev2.evaluate_form(loaded, name, {**form, **other}, forms)
        assert wrong["status"] == "FAIL" and wrong["gates"] != ["unprojected"], (name, wrong)
        controls = ev2.regression_controls(loaded, {**{k: f for k, f in forms.items() if k != name}, name: form})
        assert {v for k, v in controls.items() if k.startswith(f"{name}:")} == {"PASS"}, controls
        with pytest.raises(ev2.Unprojected, match="does not say what to ask"):
            ev2.project_form(loaded, {**form, "inputs": {**form["inputs"], "ask": {"more": 1, **ask}}}, forms)
    with pytest.raises(ev2.Unprojected, match="no such component"):
        ev2.project_form(why, {**whys["c5"], "inputs": {**whys["c5"]["inputs"], "ask": {"paths.multiple_path_target": "a:b:1"}}}, whys)
    seven = {"mirrors": "7", "inputs": {"controls": []}, "live_observations": {"empty_coordinate": "a:b:1", "batch": 1}}
    fed = {f"live_observations.{n}": n for n in ("positive_coordinate", "empty_coordinate", "off_list_reference_example_host")}
    assert ev2.asked({**seven, "inputs": {"controls": [], "ask": fed}})["live_observations"] == {**{n: n for n in fed.values()}, "batch": 1}


def test_case_5_is_scored_on_the_paths_why_prints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex's design review, 4: the record was rebuilt from the estimate, so a wrong printed path passed with the right labels."""
    from optimus.context.dependency_service import DependencySession

    loaded, forms = _pilot_world(tmp_path)
    assert ev2.evaluate_form(loaded, "c5", forms["c5"], forms)["status"] == "PASS"
    real = DependencySession.why

    def printing(change: Any) -> Any:
        def why(self: Any, *args: Any, **more: Any) -> Any:
            result = real(self, *args, **more)
            return dataclasses.replace(result, rows=change(result.rows))

        return why

    changes = {
        "one path less": lambda rows: rows[1:],
        "a path twice": lambda rows: (rows[0], *rows),
        "another hop": lambda rows: tuple(row.replace(":p:1 [", ":q:1 [") for row in rows),
        "another scope": lambda rows: tuple(row.replace("near:1 [compile]", "near:1 [runtime]") for row in rows),
        "another count": lambda rows: tuple(row.replace("2 hops: ", "3 hops: ") for row in rows),
        "not direct": lambda rows: tuple(row.replace("direct: ", "1 hops: ") for row in rows),
    }
    for name, change in changes.items():
        with monkeypatch.context() as patch:
            patch.setattr(DependencySession, "why", printing(change))
            result = ev2.evaluate_form(loaded, "c5", forms["c5"], forms)
        assert result["status"] == "FAIL" and result["gates"] == ["paths"], (name, result)


UNREADABLE = (
    "<dependency><groupId>dev.test.alpha</groupId><artifactId>w</artifactId><version>${nope}</version></dependency>"
    "</dependencies></dependencyManagement>"
)


@pytest.mark.parametrize(
    ("change", "notes"),
    [
        (("</project>", PROFILE), (f"profile_inactive:{WS}:dev", f"profile_inputs:{WS}:dev")),
        (("</dependencies></dependencyManagement>", UNREADABLE), (f"unresolved_management:{WS}",)),  # no M5a-1 place
    ],
    ids=["profile", "unresolved-management"],
)
def test_a_note_reaches_both_halves_of_case_6_and_its_coverage(tmp_path: Path, change: tuple[str, str], notes: tuple[str, ...]) -> None:
    loaded, forms = _world6(tmp_path, change)
    record = ev2.project_form(loaded, forms["c6"], forms)
    expected = ev2.note_entries(notes, WS)
    assert record["managed"]["notes"] == record["unmanaged"]["notes"] == expected
    assert record["coverage"] == ev1.codec.word("coverage", "incomplete_with_notes")


def test_every_case_6_control_fails_its_own_gate(tmp_path: Path) -> None:
    loaded, forms = _world6(tmp_path)
    report = ev2.regression_controls(loaded, forms)
    assert {label: verdict for label, verdict in report.items() if verdict != "PASS"} == {}
    wanted = {"c6:winner-named", "c6:conflict-path-off-the-graph", "c6:managed-note-added", "c6:unmanaged-note-added", "c6:label-native"}
    assert wanted <= set(report)


# --- slice 5d: the support classification and the corpus form -------------------------------------------------------------------

PARENT = f"{BOOT}:spring-boot-starter-parent:4.1.3"
CLOUD_BOM = "org.springframework.cloud:spring-cloud-dependencies:2025.1.5"
CLOUD_ROOT = "com.example:cloud-root:1.0.0"


def _support_control(*, generations: tuple[str, ...], java: bool) -> dict[str, Any]:
    """The mapped train covers `generations`; the first other train covers another Boot line, the next two cover 4.1."""
    common = {
        "source": "https://spring.io/projects/x",
        "observed_utc": "2026-12-04T18:55:40Z",
        "digest": "sha256:" + "a" * 64,
        "support_end": "2027-07-31",
    }
    trains = {"2025.1": generations, "2026.2": ("4.2",), "2026.1": ("4.1", "4.2"), "2026.0": ("4.1",)}
    rows = [
        {"id": "b", "kind": "boot_support", "scope": {"boot": "4.1"}, **common},
        {"id": "j", "kind": "boot_requirements", "scope": {"boot": "4.1" if java else "4.0"}, "java_min": 17, "java_max": 25, **common},
        *({"id": f"t{t}", "kind": "cloud_train", "scope": {"train": t}, "boot_generations": list(g), **common} for t, g in trains.items()),
    ]
    return {"schema": SUPPORT_SCHEMA, "rows": rows}


def _support_world(tmp: Path) -> tuple[ev2.Verified, dict[str, dict[str, Any]]]:
    """A cloud workspace whose Initializr, Central and POM replies are the pinned corpus, with two support controls."""
    cloud = dict(zip(("groupId", "artifactId", "version"), CLOUD_BOM.split(":"), strict=True))
    mapping = {"bootVersion": "4.1.3", "boms": {"spring-cloud": cloud}, "dependencies": {}}
    listed = "<metadata><groupId>{groupId}</groupId><artifactId>{artifactId}</artifactId>".format(**cloud)
    listed += "<versioning><versions><version>2025.1.5</version></versions></versioning></metadata>"
    root = (
        "<project><modelVersion>4.0.0</modelVersion><parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId><version>4.1.3</version></parent><groupId>com.example</groupId>"
        "<artifactId>cloud-root</artifactId><version>1.0.0</version><properties><java.version>17</java.version></properties>"
        "<dependencyManagement><dependencies><dependency><groupId>org.springframework.cloud</groupId>"
        "<artifactId>spring-cloud-dependencies</artifactId><version>2025.1.5</version><type>pom</type><scope>import</scope>"
        "</dependency></dependencies></dependencyManagement></project>"
    ).encode()
    _write(tmp / "kit" / "live" / "probe-1" / "bodies" / _hex(root).removeprefix("hex:"), root)
    rows: list[tuple[str, int, bytes | None]] = [
        ("https://start.spring.io/", 200, json.dumps({"bootVersion": {"values": [{"id": "4.1.3"}]}}).encode()),
        ("https://start.spring.io/dependencies?bootVersion=4.1.3", 200, json.dumps(mapping).encode()),
        (f"{CENTRAL}org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml", 200, listed.encode()),
        *_served(PARENT),
        *_served(CLOUD_BOM),
    ]
    controls = {
        "current": _support_control(generations=("4.0", "4.1"), java=True),
        "mismatch": _support_control(generations=("3.5", "4.0"), java=False),
    }
    repo, kit, _ = _world(tmp, rows=rows, control_files=controls, roots={CLOUD_ROOT: _hex(root)})
    forms = {
        name: {
            "mirrors": "support",
            "conventions_sha256": BOUND["support"],
            "inputs": {"corpus_root": CLOUD_ROOT, "controls": [name], "starters": ["web", "cloud-config-client"]},
        }
        for name in controls
    }
    return _load(repo, kit), forms


SUPPORT_ANSWERS = {  # worked out from the rows above, not read from the product
    "current": {
        "boot_requirements": {"observed": "Java 17 to 25"},
        "cloud_support": {"status": "supported"},
        "missing_evidence": [],
        "supported_alternate": "none",
        "unsupported_pairing": "none",
    },
    "mismatch": {
        "boot_requirements": {"observed": "unknown"},
        "cloud_support": {"status": "unsupported"},
        "missing_evidence": ["java"],
        "supported_alternate": "2026.1",
        "unsupported_pairing": "Boot 4.1 with Spring Cloud 2025.1",
    },
}


def test_no_surface_may_name_a_coordinate_version_or_train_no_captured_byte_gives(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan 12.17 v2's coordinate gate, asked for again by Codex's design review: the typed result, the model's text and `/deps`."""
    from optimus.context import dependency_turn, deps_command

    loaded, forms = _advice_world(tmp_path)
    form = {**forms["one"], **ev2.project_form(loaded, forms["one"], {})}
    assert ev2.evaluate_form(loaded, "one", form, {}) == {"status": "PASS", "differs": [], "gates": []}
    controls = ev2.regression_controls(loaded, {"one": form})
    named = {f"one:absent-{what}-{surface}" for what in ("artifact", "version", "train") for surface in ("typed", "model", "deps")}
    assert named <= set(controls) and {controls[name] for name in named} == {"PASS"}
    with _advice_changed(alternates=lambda _value: ("2099.9",)):  # nobody's answer scores this field
        result = ev2.evaluate_form(loaded, "one", form, {})
    assert (result["status"], result["gates"]) == ("FAIL", ["coordinates"])
    assert result["unsourced"]["typed"] == ["2099.9"]
    invented = (
        "dev.absent:gone:1.0",
        "profile_inactive:dev.absent:gone:1.0:ci",
        "see https://central.sonatype.com/artifact/dev.absent/gone/1.0",
    )
    for module, surface in ((dependency_turn, "model"), (deps_command, "deps")):
        for text in invented:
            with monkeypatch.context() as patch:
                real = module.render
                patch.setattr(module, "render", lambda *args, real=real, text=text: f"{real(*args)}\n{text}")
                result = ev2.evaluate_form(loaded, "one", form, {})
            assert result["unsourced"] == {surface: ["dev.absent:gone:1.0"]}, (surface, text)
    world, root, surfaces = ev2.advice_surfaces(loaded, forms["outage"])
    assert ev2.unsourced(world, root, surfaces) == {}  # a generation follows from its release, with no support row to name it
    for text in (
        "a:b:1 and 9.9",
        f"{CLOUD_BOM}, {CONFIG_BOM}. 2026-01-02T03:04:05.678Z 4.1.3",
        "<groupId>a</groupId><artifactId>b</artifactId>",
    ):
        found = ev2.unsourced(world, root, {"typed": text}).get("typed", [])
        assert found == {"a": ["9.9", "a:b:1"], "o": [], "<": ["a:b"]}[text[0]]


def test_a_support_form_is_classified_from_its_own_rows_on_the_corpus(tmp_path: Path) -> None:
    loaded, forms = _support_world(tmp_path)
    forms = {name: {**form, **SUPPORT_ANSWERS[name]} for name, form in forms.items()}
    for name, form in forms.items():
        assert ev2.evaluate_form(loaded, name, form, forms) == {"status": "PASS", "differs": [], "gates": []}, name
        swapped = {**form, **SUPPORT_ANSWERS["mismatch" if name == "current" else "current"]}
        assert ev2.evaluate_form(loaded, name, swapped, forms)["gates"] == ["classification"]
    controls = ev2.regression_controls(loaded, forms)
    assert set(controls.values()) == {"PASS"}, controls
    assert {"current:status-changed", "mismatch:fact-hidden", "current:without-its-rows"} <= set(controls)


@pytest.mark.parametrize(
    ("inputs", "reason"),
    [
        ({"controls": ["current", "mismatch"]}, "one pinned support control"),
        ({"controls": ["absent"]}, "one pinned support control"),
        ({"controls": ["osv-a"]}, "support control osv-a"),
        ({"corpus_root": None}, "corpus root"),
    ],
)
def test_a_support_form_that_names_no_usable_rows_is_unprojected(tmp_path: Path, inputs: dict[str, Any], reason: str) -> None:
    loaded, forms = _support_world(tmp_path)
    loaded = dataclasses.replace(loaded, control_bytes={**loaded.control_bytes, "osv-a": b"{}"})
    with pytest.raises(ev2.Unprojected, match=reason):
        ev2.project_form(loaded, {**forms["current"], "inputs": {**forms["current"]["inputs"], **inputs}}, {})


def test_a_graph_form_can_rest_on_the_corpus_alone(tmp_path: Path) -> None:
    """Fable's pilot review, finding 3: the corpus path, live evidence, and no mixing of the two kinds of input."""
    loaded = _corpus_world(tmp_path, (f"{BOOT}:dep-a:1.0.0",), [])
    form = {"mirrors": "4", "conventions_sha256": BOUND["4"], "inputs": {"corpus_root": ROOT}}
    record = ev2.project_form(loaded, form, {})
    assert record["coordinates"] == [ROOT, f"{BOOT}:dep-a:1.0.0"] and record["evidence"] == "live"
    assert ev2.every_occurrence(loaded, form)["edges"] == record["edges"] == [[0, 1, "compile"]]
    mixed = {**form, "inputs": {"corpus_root": ROOT, "controls": ["osv-a"]}}
    with pytest.raises(ev2.Unprojected, match="corpus root and controls"):
        ev2.project_form(loaded, mixed, {})


# --- slice 5a: the public pilot's runner, on stand-in forms (Fable 5.2's pilot design review, round 160) --------------------


def _pilot_world(tmp: Path, *, split: bool = True, profile: str = PROFILE, **pins: Any) -> tuple[ev2.Verified, dict[str, dict[str, Any]]]:
    """ADR-060's structure and a full set of lists. `first` reaches `shared` under an exclusion of everything, `second` reaches
    it at the same depth with none, so `shared -> leaf` is an edge only when every occurrence is expanded. Without ``split``
    that exclusion is absent and the two readings agree. `far -> leaf` is excluded on its only path, so it is an edge in neither. `p` and `q` disagree about `z`, the root has a profile, and
    `near` (case 5's target: one scope on every path, all its form can say) is both direct and below `p`."""
    g = "dev.test.alpha"
    models = {
        f"{g}:first:1": (f"{g}:shared:1",),
        f"{g}:second:1": (f"{g}:shared:1", f"{g}:leaf:1"),
        f"{g}:shared:1": (f"{g}:leaf:1",),
        f"{g}:leaf:1": (),
        f"{g}:p:1": (f"{g}:z:1", f"{g}:near:1"),
        f"{g}:q:1": (f"{g}:z:2", f"{g}:far:1"),
        f"{g}:far:1": (f"{g}:leaf:1",),
        f"{g}:near:1": (),
    }
    root = _pom(WS, tuple(f"{g}:{name}:1" for name in ("first", "second", "p", "q", "near"))).decode()
    second = "<artifactId>second</artifactId><version>1</version>"
    assert root.count(second) == 1
    root = root.replace(second, second + "<scope>runtime</scope>").replace("</project>", profile)
    controls = _controls_for({"reader": {"pom.xml": root}}, models)
    everything = "<exclusions><exclusion><groupId>*</groupId><artifactId>*</artifactId></exclusion></exclusions>"
    for requester, target in (("first", "shared"), ("q", "far"))[0 if split else 1 :]:
        declared = f"<artifactId>{target}</artifactId><version>1</version>"
        for i, row in enumerate(controls["models"]["payload"]):
            if row["url"] == _url(f"{g}:{requester}:1"):
                body = row["reply_body"].replace(declared, declared + everything)
                assert body != row["reply_body"]
                row["reply_body"] = body
                controls["models"]["payload"][i + 1]["reply_body"] = hashlib.sha1(body.encode()).hexdigest()
    repo, kit, _ = _world(tmp, control_files=controls, **pins)
    loaded = _load(repo, kit)
    four = _form("4")
    four.update(ev2.project_form(loaded, four, {}))
    five = _form("5", coordinates_ref="cases.c4.coordinates")
    five["paths"] = {"multiple_path_target": four["coordinates"].index(f"{g}:near:1")}
    five.update(ev2.project_form(loaded, five, {"c4": four}))
    return loaded, {"c4": four, "c5": five}


def _with_a_corpus_form(loaded: ev2.Verified, forms: dict[str, dict[str, Any]]) -> tuple[ev2.Verified, dict[str, dict[str, Any]]]:
    """`forms` with one more graph, whose workspace root and models are corpus captures."""
    rows = [*_served(ROOT, (f"{BOOT}:dep-a:1.0.0",)), *_served(f"{BOOT}:dep-a:1.0.0")]
    captured = [
        {"method": "GET", "url": u, "status": s, "started_utc": AT, "body_sha256": _hex(b), "body_path": _hex(b)} for u, s, b in rows if b
    ]
    loaded = dataclasses.replace(loaded, index={**loaded.index, "exchanges": captured}, bodies={_hex(b): b for _u, _s, b in rows if b})
    form: dict[str, Any] = {"mirrors": "4", "conventions_sha256": BOUND["4"], "inputs": {"corpus_root": ROOT}}
    return loaded, {**forms, "corpus": {**form, **ev2.project_form(loaded, form, {})}}


def _piloted(loaded: ev2.Verified, forms: dict[str, dict[str, Any]]) -> dict[str, Any]:
    return ev2.pilot(dataclasses.replace(loaded, pilot=forms), None)


def test_the_every_occurrence_reading_of_adr_060_is_rebuilt_and_fails_the_edge_gate(tmp_path: Path) -> None:
    loaded, forms = _pilot_world(tmp_path)
    four = forms["c4"]
    misread = ev2.every_occurrence(loaded, four)
    at = {text.split(":")[1]: i for i, text in enumerate(four["coordinates"])}
    extra = [at["shared"], at["leaf"]]
    assert [e for e in misread["edges"] if e not in four["edges"]] == [[*extra, "compile"]]
    assert misread["edge_count"] == four["edge_count"] + 1
    assert [p for p in misread["runtime_scope_on_compile_edges"] if p not in four["runtime_scope_on_compile_edges"]] == [extra]
    product = ev2.project_form(loaded, four, forms)
    scored = ev2.score("4", {**four, **misread}, product, codec2.SHAPES["4"], ev2.mirror_cell("4"))
    assert scored["status"] == "FAIL" and "edges" in scored["gates"]


def test_the_pilot_passes_only_when_every_check_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded, forms = _pilot_world(tmp_path)
    report = _piloted(loaded, forms)
    assert {name: form["status"] for name, form in report["forms"].items()} == {"c4": "PASS", "c5": "PASS"}
    assert set(report["controls"].values()) == {"PASS"} and report["unwitnessed"] == [] and report["misreading_shown_by"] == ["c4"]
    missing = ["1", "2", "3", "6", "7", "8", "gradle-inventory", "uv-inventory", "support", "impact", "grounding", "operations"]
    assert report["kinds_without_a_passing_form"] == missing
    assert report["corpus_forms"] == [] and report["passed"] is False
    monkeypatch.setattr(ev2, "PILOT_KINDS", ("4", "5"))
    assert _piloted(loaded, forms)["passed"] is False  # no graph rests on the corpus
    loaded, forms = _with_a_corpus_form(loaded, forms)
    whole = _piloted(loaded, forms)
    assert whole["corpus_forms"] == ["corpus"] and whole["passed"] is True
    wrong = {**forms, "c4": {**forms["c4"], **ev2.every_occurrence(loaded, forms["c4"])}}
    failed = _piloted(loaded, wrong)
    assert failed["passed"] is False and failed["forms"]["c4"]["status"] == "FAIL" and "edges" in failed["forms"]["c4"]["gates"]
    beside = _piloted(loaded, {**forms, "c4b": wrong["c4"]})  # one wrong form among passing ones
    assert beside["passed"] is False and beside["kinds_without_a_passing_form"] == [] and beside["unwitnessed"] == []
    monkeypatch.setattr(ev2, "PILOT_KINDS", ("4", "5", "6"))
    assert _piloted(loaded, forms)["passed"] is False
    monkeypatch.setattr(ev2, "PILOT_KINDS", ("4", "5"))
    monkeypatch.setattr(ev2, "regression_controls", lambda loaded, forms: {"c4:edge-dropped": "FAIL: tripped []"})
    assert _piloted(loaded, forms)["passed"] is False


def test_a_pilot_that_cannot_show_the_misreading_does_not_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev2, "PILOT_KINDS", ("4", "5"))
    report = _piloted(*_with_a_corpus_form(*_pilot_world(tmp_path, split=False)))
    assert report["misreading_shown_by"] == [] and report["passed"] is False


def test_a_list_no_form_fills_is_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's pilot review, finding 5: an empty list that both sides share proves nothing about its gate."""
    monkeypatch.setattr(ev2, "PILOT_KINDS", ("4", "5"))
    loaded = _mirror_world(tmp_path)
    report = _piloted(loaded, _forms45(loaded))
    assert {"4:$.frontier", "4:$.notes", "4:$.runtime_scope_on_compile_edges", "5:$.notes"} <= set(report["unwitnessed"])
    assert "4:$.edges" not in report["unwitnessed"] and report["passed"] is False
    bare = _piloted(*_with_a_corpus_form(*_pilot_world(tmp_path / "bare", profile="</project>")))  # only the notes are empty
    assert bare["unwitnessed"] == ["4:$.notes", "5:$.notes"] and bare["passed"] is False
    monkeypatch.setattr(ev2, "PILOT_KINDS", ("6",))
    six = _piloted(*_world6(tmp_path / "six"))  # `missing_required_bodies` is empty too, and no form could ever fill it
    assert "6:$.unmanaged.versions" not in six["unwitnessed"] and "6:$.managed.notes" in six["unwitnessed"]
    assert "6:$.unmanaged.missing_required_bodies" not in six["unwitnessed"]
    inner = {"type": "array", "items": {"type": "object", "required": {"ids": {"type": "array", "items": {"type": "string"}}}}}
    assert list(ev2._unwitnessed(inner, [[{"ids": []}], []], "$")) == ["$[].ids"]
    assert list(ev2._unwitnessed(inner, [[{"ids": []}], [{"ids": ["a"]}]], "$")) == []


def test_a_form_that_cannot_be_projected_is_reported_and_the_controls_do_not_run(tmp_path: Path) -> None:
    loaded, forms = _pilot_world(tmp_path)
    report = _piloted(loaded, {**forms, "c9": _form("4", inputs={"controls": ["absent"]})})
    assert report["forms"]["c9"]["gates"] == ["unprojected"] and "absent" in report["forms"]["c9"]["reason"]
    assert report["controls"] == {} and report["passed"] is False


def test_the_rehearsal_reads_the_pinned_pilot_forms_and_refuses_a_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _, forms = _pilot_world(tmp_path / "draft")

    def run(name: str, value: Any) -> tuple[int, Path]:
        home = tmp_path / name
        data = ev1.canonical({"schema": ev2.PILOT_SCHEMA, "forms": value})
        pin = {"path": "fixtures/pilot.json", **_write(home / "repo" / "fixtures" / "pilot.json", data)}
        _pilot_world(home, pilot=pin)
        monkeypatch.chdir(home / "repo")
        out = tmp_path / f"{name}.json"
        args = ["--manifest", MANIFEST, "--contract", "fixtures/contract.json", "--kit", str(home / "kit"), "--phase", "rehearsal"]
        return ev2.main([*args, "--output", str(out)]), out

    code, out = run("good", forms)
    report = json.loads(out.read_bytes())
    assert code == 1 and report["passed"] is False and report["custody"]["pilot"] == "PASS"  # later slices are still to come
    assert report["pilot"]["forms"]["c4"]["status"] == "PASS" and report["pilot"]["misreading_shown_by"] == ["c4"]
    with pytest.raises(ev2.Refused, match="convention mismatch"):
        run("other", {**forms, "c5": {**forms["c5"], "conventions_sha256": "sha256:" + "0" * 64}})
    refusal = json.loads((tmp_path / "other.json").read_bytes())
    assert refusal["schema"] == ev2.REFUSAL_SCHEMA and "pilot" not in refusal  # refused, never scored
    with pytest.raises(ev2.Refused, match="pilot"):
        run("shape", ["not", "forms"])


def test_the_pinned_pilot_belongs_to_this_codec_and_its_record() -> None:
    """Slice 5c: the author's forms are pinned under today's conventions; a reworded convention needs a new author round. The kit's
    controls are outside the repository, so the scores themselves are in the record, made by `m5a2_evaluate.py`."""
    repo = Path(__file__).parents[3]
    home = repo / str(ev2.MANIFEST_HOME)
    raw = (home / "pilot-manifest.json").read_bytes()
    manifest = json.loads(raw)
    ev2._manifest_shape(manifest)
    for name in ("contract", "corpus_index", "frontier_witness", "support", "pilot"):
        assert _hex((repo / manifest[name]["path"]).read_bytes()) == manifest[name]["sha256"], name
    contract, pinned = (json.loads((repo / manifest[name]["path"]).read_bytes()) for name in ("contract", "pilot"))
    ev2._contract_shape(contract, manifest)
    ev2.bind_forms(pinned["forms"], contract, _hex(raw), None)
    record = json.loads((repo / "reports" / "plan12-memory-m5a2" / "pilot.json").read_bytes())
    # a form is pinned as its author last wrote it, once it agreed; the digest of its rules is judged above
    agreed = {name: form for entry in record["rounds"] for name, form in entry["forms"].items() if name not in entry["differences"]}

    def said(forms: dict[str, Any]) -> dict[str, Any]:
        return {name: {**form, "conventions_sha256": ""} for name, form in forms.items()}

    assert record["manifest_sha256"] == _hex(raw) and said(agreed) == said(pinned["forms"])
    assert record["pilot"]["passed"] is True
    assert {result["status"] for result in record["pilot"]["forms"].values()} == {"PASS"}
    assert set(record["pilot"]["controls"].values()) == {"PASS"}


def test_the_pinned_corpus_graph_is_real_mavens_tree() -> None:
    """The referee neither the author nor the product saw: Maven's recorded tree has the same nodes, and each of its edges (one per
    node) is an edge of the pinned form. Its test subtree is outside the runtime graph."""
    repo = Path(__file__).parents[3]
    form = json.loads((repo / str(ev2.MANIFEST_HOME) / "pilot-forms.json").read_bytes())["forms"]["corpus-graph"]
    listed, stack, nodes, tree = form["coordinates"], [], [], set()
    for text in (repo / "reports" / "plan12-memory-m5a" / "case4-maven-oracle-tree.txt").read_text(encoding="utf-8").split("\n"):
        match = re.search(r"[\w.-]+(?::[\w.-]+){3,4}$", text)
        if match is None:
            continue
        depth, parts = match.start() // 3, match.group().split(":")
        stack[depth:] = [":".join((*parts[:2], parts[3]))]
        if parts[-1] == "test":
            assert text.startswith("\\-"), "the test starter is the tree's last branch"
            break
        nodes.append(stack[-1])
        if depth:
            tree.add((listed.index(stack[-2]), listed.index(stack[-1])))
    assert sorted(nodes) == sorted(listed) and len(nodes) == 40
    assert tree <= {(a, b) for a, b, _scope in form["edges"]}


# Task 8: the deps.dev evaluation capture. Every reply here is hand-made; nothing in these tests can send.

SPRING_CORE = "maven/packages/org.springframework%3Aspring-core"
DATABIND = "maven/packages/com.fasterxml.jackson.core%3Ajackson-databind"


def _depsdev_replies() -> dict[str, dict[str, Any]]:
    """A full set of replies: `requests` misses one dependency (a discrepancy) and deps.dev lacks `spring-core`."""
    from tools.plan12_memory import m5a2_depsdev as depsdev

    def key(system: str, name: str, version: str) -> dict[str, str]:
        return {"system": system, "name": name, "version": version}

    replies: dict[str, dict[str, Any]] = {}
    for system, name, version, _source in depsdev.COHORT:
        package, one, dependencies = depsdev.urls(system, name, version)
        published = "2026-05-14T19:25:26Z"
        listed = {"packageKey": {"system": system, "name": name}, "versions": [{"versionKey": key(system, name, version)}]}
        replies[package] = {"status": 200, "body": listed}
        page = {"versionKey": key(system, name, version), "publishedAt": published, "isDeprecated": False, "advisoryKeys": []}
        replies[one] = {"status": 200, "body": page}
        replies[dependencies] = {"status": 200, "body": {"nodes": [{"versionKey": key(system, name, version), "relation": "SELF"}]}}
    for url in [url for url in replies if "spring-core" in url]:
        replies[url] = {"status": 404, "body": "not found"}
    nodes = replies[depsdev.urls("PYPI", "requests", "2.34.2")[2]]["body"]["nodes"]
    nodes += [{"versionKey": key("PYPI", name, "1.0"), "relation": "DIRECT"} for name in ("certifi", "idna", "surprise")]
    databind = replies[depsdev.urls("MAVEN", "com.fasterxml.jackson.core:jackson-databind", "2.12.2")[2]]["body"]["nodes"]
    databind += [{"versionKey": key("MAVEN", "com.fasterxml.jackson.core:jackson-core", "2.12.1"), "relation": "DIRECT"}]
    return replies


def _rehearsal(tmp_path: Path, replies: dict[str, dict[str, Any]]) -> Path:
    path = tmp_path / "replies.json"
    path.write_text(json.dumps({"schema": "plan12-memory-m5a2.depsdev-rehearsal.v1", "replies": replies}), encoding="utf-8")
    return path


def test_depsdev_names_only_the_task_1_cohort_at_the_versions_our_evidence_holds() -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev
    from tools.tracked_repository_files import tracked_repository_files

    repo = Path(__file__).parents[3]
    assert [(system, name, version) for system, name, version, _ in depsdev.COHORT] == [
        ("MAVEN", "org.springframework:spring-core", "7.0.11"),
        ("MAVEN", "com.fasterxml.jackson.core:jackson-databind", "2.12.2"),
        ("PYPI", "packaging", "26.3"),
        ("PYPI", "requests", "2.34.2"),
    ]
    for system, name, version, source in depsdev.COHORT:
        text = (repo / source).read_text(encoding="utf-8")
        artifact = name.rsplit(":", 1)[-1]
        want = f"/{artifact}/{version}/{artifact}-{version}.pom" if system == "MAVEN" else f'name = "{name}"\nversion = "{version}"'
        assert want in text, (name, source)
    assert depsdev.urls("MAVEN", "org.springframework:spring-core", "7.0.11") == tuple(
        f"https://api.deps.dev/v3/systems/{SPRING_CORE}{tail}" for tail in ("", "/versions/7.0.11", "/versions/7.0.11:dependencies")
    )
    assert not [p for p in tracked_repository_files(repo, pathspecs=["src"]) if depsdev.HOST.encode() in (repo / p).read_bytes()]


def test_depsdev_never_sends_without_a_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from optimus_gateway import dependency_fetch
    from tools.plan12_memory import m5a2_depsdev as depsdev

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a rehearsal reached the network transport")

    monkeypatch.setattr(dependency_fetch.HttpsTransport, "exchange", forbidden)
    monkeypatch.setattr(dependency_fetch.HttpsTransport, "__init__", forbidden)
    out = tmp_path / "capture"
    replies = _rehearsal(tmp_path, _depsdev_replies())
    assert depsdev.main(["--capture", str(out)]) == 2 and not out.exists()  # neither replies nor a release
    assert depsdev.main(["--capture", str(out), "--replies", str(replies), "--released", "r1"]) == 2 and not out.exists()
    assert depsdev.main(["--capture", str(out), "--released", " "]) == 2 and not out.exists()
    assert depsdev.main(["--capture", str(out), "--replies", str(replies)]) == 0
    manifest = json.loads((out / "manifest.json").read_bytes())
    assert (manifest["mode"], manifest["release"]) == ("rehearsal", None) and len(manifest["rows"]) == 12
    assert depsdev.main(["--capture", str(out), "--replies", str(replies)]) == 2  # a capture is never overwritten


def test_depsdev_records_the_release_and_a_digest_per_reply_and_verify_checks_them(tmp_path: Path) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    out = tmp_path / "capture"
    transport = depsdev.rehearsal_transport(_rehearsal(tmp_path, _depsdev_replies()))
    rehearsed = depsdev.capture(tmp_path / "rehearsed", transport, release="operator 2026-12-22 deps.dev")
    assert rehearsed["mode"] == "rehearsal"  # a replayed file is never recorded as a live capture

    class Live:
        def exchange(self, destination: Any, *, deadline: float) -> Any:
            return transport.exchange(destination, deadline=deadline)

    manifest = depsdev.capture(out, Live(), release="operator 2026-12-22 deps.dev")
    assert (manifest["mode"], manifest["release"], manifest["tool_version"]) == (
        "live",
        "operator 2026-12-22 deps.dev",
        depsdev.TOOL_VERSION,
    )
    row = manifest["rows"][4]
    body = (out / "replies" / row["sha256"][4:]).read_bytes()
    assert (row["status"], row["bytes"], row["sha256"]) == (200, len(body), _hex(body)) and row["observed_utc"].endswith("Z")
    assert depsdev.verify(out) == [] and depsdev.main(["--verify", str(out)]) == 0
    (out / "replies" / row["sha256"][4:]).write_bytes(body + b" ")
    assert depsdev.verify(out) == [f"row 4: reply bytes differ: {row['url']}"] and depsdev.main(["--verify", str(out)]) == 1
    (out / "replies" / row["sha256"][4:]).write_bytes(body)
    cut = {**manifest, "rows": manifest["rows"][:-1]}
    (out / "manifest.json").write_text(json.dumps(cut), encoding="utf-8")
    assert depsdev.verify(out) == ["the manifest does not list the fixed URLs"]
    escaped = {**manifest, "rows": [{**manifest["rows"][0], "sha256": "hex:../../manifest.json"}, *manifest["rows"][1:]]}
    (out / "manifest.json").write_text(json.dumps(escaped), encoding="utf-8")
    assert depsdev.verify(out) == [f"row 0: not a digest: {manifest['rows'][0]['url']}"]


def test_depsdev_capture_itself_refuses_a_live_send_without_a_release(tmp_path: Path) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    class Live:
        def exchange(self, destination: Any, *, deadline: float) -> Any:
            raise AssertionError("sent without a release")

    for release in (None, "", " ", "a\nb"):
        with pytest.raises(ValueError, match="release"):
            depsdev.capture(tmp_path / "live", Live(), release=release)
    assert not (tmp_path / "live").exists()


def test_depsdev_reads_each_capture_file_once_and_never_past_its_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    out = tmp_path / "capture"
    manifest = depsdev.capture(out, depsdev.rehearsal_transport(_rehearsal(tmp_path, _depsdev_replies())), release=None)
    row = manifest["rows"][4]
    path = out / "replies" / row["sha256"][4:]
    good = path.read_bytes()
    opened: list[str] = []
    real = depsdev._bounded
    monkeypatch.setattr(depsdev, "_bounded", lambda root, name: opened.append(name) or real(root, name))
    problems, _manifest, bodies = depsdev.load(out)
    assert problems == [] and bodies[4] == good and len(opened) == 13  # the manifest and twelve replies
    path.write_bytes(b"x" * (depsdev.MAX_REPLY_BYTES + 1))
    assert real(depsdev._pinned(out), f"replies/{path.name}") is None
    assert depsdev.verify(out) == [f"row 4: reply bytes differ: {row['url']}"]
    path.write_bytes(good)
    # a report is only ever created
    lock, report = tmp_path / "uv.lock", tmp_path / "report.json"
    lock.write_text("", encoding="utf-8")
    report.write_text("mine", encoding="utf-8")
    assert depsdev.main(["--compare", str(out), "--lock", str(lock), "--report", str(report)]) == 2
    assert report.read_text(encoding="utf-8") == "mine"


def test_depsdev_reads_only_regular_files_inside_the_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    out = tmp_path / "capture"
    manifest = depsdev.capture(out, depsdev.rehearsal_transport(_rehearsal(tmp_path, _depsdev_replies())), release=None)
    row = manifest["rows"][4]
    path, outside = out / "replies" / row["sha256"][4:], tmp_path / "outside"
    differs = [f"row 4: reply bytes differ: {row['url']}"]
    path.replace(outside)
    path.mkdir()
    assert depsdev.verify(out) == differs
    path.rmdir()
    outside.replace(path)
    outside.write_bytes(path.read_bytes())
    with monkeypatch.context() as patch:  # the folder is swapped between the check of the name and the open
        real_open = os.open
        patch.setattr(depsdev.os, "open", lambda name, flags: real_open(outside if Path(name) == path else name, flags))
        assert depsdev.verify(out) == differs
    assert depsdev.verify(out) == []
    path.unlink()
    if hasattr(os, "mkfifo"):  # with no writer, a blocking open would wait for ever
        os.mkfifo(path)
        assert depsdev.verify(out) == differs
        path.unlink()
    try:
        path.symlink_to(outside)
    except OSError:
        pytest.skip("this host does not let the user make a link")
    assert depsdev.verify(out) == differs  # the right bytes, but not the capture's own file
    path.unlink()
    outside.replace(path)
    assert depsdev.verify(out) == []
    (out / "replies").replace(tmp_path / "elsewhere")
    (out / "replies").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    assert len(depsdev.verify(out)) == 12


def test_depsdev_reads_one_capture_folder_even_when_another_takes_its_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    out, first = tmp_path / "capture", tmp_path / "first"
    depsdev.capture(out, depsdev.rehearsal_transport(_rehearsal(tmp_path, _depsdev_replies())), release=None)
    real = depsdev._bounded

    def swap(root: Any, name: str) -> bytes | None:
        data = real(root, name)
        if name == "manifest.json":  # the same bytes, in another folder of the same name
            out.replace(first)
            shutil.copytree(first, out)
        return data

    monkeypatch.setattr(depsdev, "_bounded", swap)
    assert len(depsdev.verify(out)) == 12
    monkeypatch.undo()
    assert depsdev.verify(out) == [] and depsdev.verify(tmp_path / "nowhere") == ["no readable manifest"]


@pytest.mark.parametrize(
    ("kind", "body", "state"),
    [
        (2, {}, "malformed"),
        (2, {"nodes": []}, "malformed"),
        (2, {"nodes": [{"versionKey": {"system": "PYPI", "name": "other", "version": "26.3"}, "relation": "SELF"}]}, "malformed"),
        (
            2,
            {
                "nodes": [
                    {"versionKey": {"system": "PYPI", "name": "packaging", "version": "26.3"}, "relation": "SELF"},
                    {"versionKey": {"system": "PYPI", "name": "bad name", "version": "1"}, "relation": "DIRECT"},
                ]
            },
            "malformed",
        ),
        (
            2,
            {
                "nodes": [{"versionKey": {"system": "PYPI", "name": "packaging", "version": "26.3"}, "relation": "SELF"}],
                "error": "resolution failed",
            },
            "partial",
        ),
        (
            2,
            {"nodes": [{"versionKey": {"system": "PYPI", "name": "packaging", "version": "26.3"}, "relation": "SELF", "errors": ["x"]}]},
            "partial",
        ),
        (
            2,
            {
                "nodes": [
                    {"versionKey": {"system": "PYPI", "name": "packaging", "version": "26.3"}, "relation": "SELF"},
                    {"versionKey": {"system": "PYPI", "name": "packaging", "version": "26.3"}},
                ]
            },
            "malformed",
        ),
        (
            2,
            {
                "nodes": [
                    {"versionKey": {**{"system": "PYPI", "name": "packaging", "version": "26.3"}, "system": "MAVEN"}, "relation": "SELF"}
                ]
            },
            "malformed",
        ),
        (
            1,
            {
                "versionKey": {**{"system": "PYPI", "name": "packaging", "version": "26.3"}, "system": "MAVEN"},
                "isDeprecated": False,
                "advisoryKeys": [],
            },
            "malformed",
        ),
        (
            0,
            {
                "packageKey": {"system": "PYPI", "name": "packaging"},
                "versions": [{"versionKey": {**{"system": "PYPI", "name": "packaging", "version": "26.3"}, "name": "other"}}],
            },
            "malformed",
        ),
        (1, {}, "malformed"),
        (
            1,
            {"versionKey": {"system": "PYPI", "name": "packaging", "version": "9"}, "isDeprecated": False, "advisoryKeys": []},
            "malformed",
        ),
        (0, {"versions": []}, "malformed"),
        (1, None, "not_found"),
        (2, None, "not_found"),
    ],
)
def test_depsdev_missing_or_unusable_evidence_is_never_agreement(tmp_path: Path, kind: int, body: Any, state: str) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    replies = _depsdev_replies()
    url = depsdev.urls("PYPI", "packaging", "26.3")[kind]
    replies[url] = {"status": 404, "body": "x"} if body is None else {"status": 200, "body": body}
    lock = tmp_path / "uv.lock"
    lock.write_text('[[package]]\nname = "packaging"\nversion = "26.3"\n', encoding="utf-8")
    out = tmp_path / "capture"
    depsdev.capture(out, depsdev.rehearsal_transport(_rehearsal(tmp_path, replies)), release=None)
    (item,) = [i for i in depsdev.compare(out, lock=lock, corpora=[])["items"] if i["name"] == "packaging"]
    assert item["coverage"][("package", "version", "dependencies")[kind]] == state
    assert item["compared"] == (kind != 2)  # an empty discrepancy list means agreement only where the graphs were compared
    unknown = {1: ("depsdev_deprecated", "depsdev_advisory_ids"), 2: ("depsdev_graph_errors",)}.get(kind, ())
    if state == "partial":  # the graph is there but its resolution failed: counted, not compared
        assert item["depsdev_graph_errors"] == 1
        unknown = ()
    assert all(item[field] is None for field in unknown)
    whole = [i for i in depsdev.compare(out, lock=lock, corpora=[])["items"] if i["name"] == "requests"][0]
    assert whole["depsdev_deprecated"] is False and whole["depsdev_advisory_ids"] == [] and whole["depsdev_graph_errors"] == 0


def test_depsdev_bounds_every_reply_and_every_send(tmp_path: Path) -> None:
    from optimus_gateway.dependency_fetch import Destination, Reply
    from tools.plan12_memory import m5a2_depsdev as depsdev

    replies = _depsdev_replies()
    first = depsdev.urls("MAVEN", "org.springframework:spring-core", "7.0.11")[0]
    replies[first] = {"status": 200, "body": "x" * (depsdev.MAX_REPLY_BYTES + 1)}
    rows = depsdev.capture(tmp_path / "big", depsdev.rehearsal_transport(_rehearsal(tmp_path, replies)), release=None)["rows"]
    assert (rows[0]["status"], rows[0]["reason"], rows[0]["attempts"], rows[0]["bytes"]) == (None, "reply_too_large", 1, 0)
    assert depsdev.verify(tmp_path / "big") == []

    class Down:
        sends = 0

        def exchange(self, destination: Destination, *, deadline: float) -> Reply:
            Down.sends += 1
            assert destination.host == "api.deps.dev" and destination.method == "GET" and destination.limit == depsdev.MAX_REPLY_BYTES
            return Reply(503, b"")

    rows = depsdev.capture(tmp_path / "down", Down(), release="r1")["rows"]
    assert Down.sends == depsdev.MAX_SENDS and [row["attempts"] for row in rows[:2]] == [3, 3]
    assert rows[-1]["reason"] == "send_cap" and rows[-1]["attempts"] == 0 and len(rows) == 12


def test_depsdev_compare_reads_a_pypi_version_by_value_not_by_spelling(tmp_path: Path) -> None:
    """The live capture of 2026-12-22 spells packaging 26.3 as 26.3.0: the same version, never "not listed"."""
    from tools.plan12_memory import m5a2_depsdev as depsdev

    replies = _depsdev_replies()
    package, one, graph = depsdev.urls("PYPI", "packaging", "26.3")
    key = {"system": "PYPI", "name": "packaging", "version": "26.3.0"}
    replies[package]["body"] = {"packageKey": {"system": "PYPI", "name": "packaging"}, "versions": [{"versionKey": key}]}
    replies[one]["body"] = {"versionKey": key, "isDeprecated": False, "advisoryKeys": []}
    nodes = [{"versionKey": key, "relation": "SELF"}, {"versionKey": {**key, "name": "idna", "version": "3.18.0"}, "relation": "DIRECT"}]
    replies[graph]["body"] = {"nodes": nodes, "edges": [], "error": ""}
    lock = tmp_path / "uv.lock"
    lock.write_text(
        '[[package]]\nname = "idna"\nversion = "3.18"\n\n'
        '[[package]]\nname = "packaging"\nversion = "26.3"\ndependencies = [{ name = "idna" }]\n',
        encoding="utf-8",
    )
    out = tmp_path / "capture"
    depsdev.capture(out, depsdev.rehearsal_transport(_rehearsal(tmp_path, replies)), release=None)
    (item,) = [i for i in depsdev.compare(out, lock=lock, corpora=[])["items"] if i["name"] == "packaging"]
    assert item["discrepancies"] == [{"kind": "version_spelling", "dependency": None, "ours": "26.3", "depsdev": "26.3.0"}]


def test_depsdev_compare_reports_discrepancies_coverage_freshness_and_leaves_the_decision_open(tmp_path: Path) -> None:
    from tools.plan12_memory import m5a2_depsdev as depsdev

    pom = (
        b'<?xml version="1.0"?><project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
        b"<groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-databind</artifactId><version>2.12.2</version>"
        b"<dependencies>"
        b"<dependency><groupId>com.fasterxml.jackson.core</groupId><artifactId>jackson-core</artifactId><version>2.12.2</version></dependency>"
        b"<dependency><groupId>org.x</groupId><artifactId>test-only</artifactId><version>1</version><scope>test</scope></dependency>"
        b"<dependency><groupId>org.x</groupId><artifactId>opt</artifactId><version>1</version><optional>true</optional></dependency>"
        b"</dependencies></project>"
    )
    path = "com/fasterxml/jackson/core/jackson-databind/2.12.2/jackson-databind-2.12.2.pom"
    (tmp_path / "bodies").mkdir()
    (tmp_path / "bodies" / "pom").write_bytes(pom)
    index = tmp_path / "index.json"
    exchange = {"method": "GET", "url": CENTRAL + path, "status": 200, "body_path": "bodies/pom", "body_sha256": _hex(pom)}
    index.write_text(
        json.dumps({"schema": "plan12-memory-m5a.corpus-index.v1", "exchanges": [{**exchange, "started_utc": AT}]}), encoding="utf-8"
    )
    lock = tmp_path / "uv.lock"
    lock.write_text(
        '[[package]]\nname = "certifi"\nversion = "1.0"\n\n[[package]]\nname = "idna"\nversion = "2.0"\n\n'
        '[[package]]\nname = "urllib3"\nversion = "1.0"\n\n'
        '[[package]]\nname = "requests"\nversion = "2.34.2"\ndependencies = [\n    { name = "certifi" },\n    { name = "idna" },\n'
        '    { name = "urllib3" },\n    { name = "colorama", marker = "sys_platform == \'win32\'" },\n]\n'
        'sdist = { url = "https://example.invalid/r.tar.gz", upload-time = "2026-05-14T19:25:27.735Z" }\n',
        encoding="utf-8",
    )
    out, report_path = tmp_path / "capture", tmp_path / "report.json"
    depsdev.capture(out, depsdev.rehearsal_transport(_rehearsal(tmp_path, _depsdev_replies())), release=None)
    args = ["--compare", str(out), "--lock", str(lock), "--corpus", f"{index}={tmp_path}", "--report", str(report_path)]
    assert depsdev.main(args) == 0
    report = json.loads(report_path.read_bytes())
    items = {item["name"]: item for item in report["items"]}
    assert report["capture"]["mode"] == "rehearsal" and report["assumptions"]
    assert items["requests"]["discrepancies"] == [
        {"kind": "only_ours", "dependency": "urllib3", "ours": "1.0", "depsdev": None},
        {"kind": "only_depsdev", "dependency": "surprise", "ours": None, "depsdev": "1.0"},
        {"kind": "version", "dependency": "idna", "ours": "2.0", "depsdev": "1.0"},
    ]
    assert items["requests"]["conditional_dependencies"] == ["colorama"]
    assert items["requests"]["freshness"] == {
        "ours_utc": "2026-05-14T19:25:27.735Z",
        "ours_is": "uv.lock first upload",
        "depsdev_published_utc": "2026-05-14T19:25:26Z",
        "depsdev_default_version": None,
    }
    core = items["org.springframework:spring-core"]
    assert core["coverage"] == {"package": "not_found", "version": "not_found", "dependencies": "not_found", "ours": "absent"}
    assert core["discrepancies"] == []
    databind = items["com.fasterxml.jackson.core:jackson-databind"]
    assert databind["coverage"] == {"package": "ok", "version": "ok", "dependencies": "ok", "ours": "present"}
    assert databind["discrepancies"] == [
        {"kind": "version", "dependency": "com.fasterxml.jackson.core:jackson-core", "ours": "2.12.2", "depsdev": "2.12.1"}
    ]
    assert databind["freshness"]["ours_utc"] == "2026-12-11T10:00:00.000Z"
    assert items["packaging"]["coverage"]["ours"] == "absent"
    assert report["recommendation"] == {"owner": "#235", "decision": "", "rationale": "", "decided_by": "", "decided_on": ""}
    reply = next((out / "replies").iterdir())
    reply.write_bytes(reply.read_bytes() + b" ")
    report_path.unlink()
    assert depsdev.main(args) == 1 and not report_path.exists()  # a capture that fails verification is never compared


# Task 8: case 3, the release note of a Boot starter (the description of its own POM).

WEB = f"{BOOT}:spring-boot-starter-web:4.0.0"
MVC = f"{BOOT}:spring-boot-starter-webmvc:4.0.0"
NOTE = "(deprecated in favor of spring-boot-starter-webmvc)"


def _note_controls(web_note: str = NOTE) -> dict[str, dict[str, Any]]:
    def model(gav: str, body: str = "") -> bytes:
        return _pom(gav).replace(b"</project>", f"{body}</project>".encode())

    parent = model(
        f"{BOOT}:spring-boot-starter-parent:4.0.0",
        "<packaging>pom</packaging><dependencyManagement><dependencies><dependency>"
        f"<groupId>{BOOT}</groupId><artifactId>spring-boot-starter-web</artifactId><version>4.0.0</version>"
        "</dependency></dependencies></dependencyManagement>",
    )
    models = {
        f"{BOOT}:spring-boot-starter-parent:4.0.0": parent,
        WEB: model(WEB, f"<description>Starter for web {web_note}</description>"),
        MVC: model(MVC, "<description>Starter for Spring MVC</description>"),
    }
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": AT}
    payload = []
    for gav, body in models.items():
        payload += [
            {**row, "url": _url(gav), "reply_body": body.decode()},
            {**row, "url": _url(gav) + ".sha1", "reply_body": hashlib.sha1(body).hexdigest()},
        ]
    for url in (
        "https://start.spring.io/",
        "https://start.spring.io/dependencies?bootVersion=4.0.0",
        f"{CENTRAL}org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml",
    ):
        payload.append({**row, "url": url, "status": 404, "reply_body": ""})
    project = (
        "<project><modelVersion>4.0.0</modelVersion><groupId>dev.test.alpha.workspace</groupId><artifactId>root</artifactId>"
        f"<version>1.0.0</version><parent><groupId>{BOOT}</groupId><artifactId>spring-boot-starter-parent</artifactId>"
        f"<version>4.0.0</version></parent><dependencies><dependency><groupId>{BOOT}</groupId>"
        "<artifactId>spring-boot-starter-web</artifactId></dependency></dependencies></project>"
    )
    return {
        "models": {"schema": ev1.CONTROL_SCHEMA, "kind": "transport", "name": "models", "payload": payload},
        "reader": {"schema": ev1.CONTROL_SCHEMA, "kind": "reader", "name": "reader", "payload": {"files": {"pom.xml": project}}},
    }


def _note_world(tmp: Path, *, captured: str = f"{BOOT}:spring-boot:4.1.3", **control: str) -> ev2.Verified:
    """The corpus serves the Boot group too, as the pinned one does."""
    repo, kit, _ = _world(tmp, rows=_served(captured), control_files=_note_controls(**control))
    return _load(repo, kit)


def _note_form(controls: dict[str, dict[str, Any]]) -> dict[str, Any]:
    [body] = [row["reply_body"] for row in controls["models"]["payload"] if row["url"] == _url(WEB)]
    claim = {"starter": WEB, "verdict": "deprecated", "replacement": MVC, "note_sha256": _hex(body.encode()), "basis": "published"}
    return _form("3", release_notes=[claim], coverage="complete")


def test_case_3_is_scored_and_needs_a_public_form() -> None:
    assert dict(codec2.HELD) == {} and ev2.MIRROR_OPERATIONS["3"] == ("advice", "maven")
    assert "3" in ev2.PILOT_KINDS
    assert set(codec2.SHAPES["3"]["required"]["release_notes"]["items"]["required"]) == {
        "starter",
        "verdict",
        "replacement",
        "note_sha256",
        "basis",
    }


def test_case_3_projects_the_products_note_rows_and_scores_them(tmp_path: Path) -> None:
    loaded = _note_world(tmp_path)
    form = _note_form(_note_controls())
    assert ev2.project_form(loaded, form, {}) == {"release_notes": form["release_notes"], "coverage": "complete"}
    assert ev2.evaluate_form(loaded, "c3", form, {})["status"] == "PASS"
    wrong = {**form, "release_notes": [{**form["release_notes"][0], "replacement": f"{BOOT}:spring-boot-starter-other:4.0.0"}]}
    assert ev2.evaluate_form(loaded, "c3", wrong, {})["gates"] == ["release_note"]


def test_case_3_reads_a_note_it_cannot_prove_as_unknown(tmp_path: Path) -> None:
    loaded = _note_world(tmp_path, web_note="(deprecated in favor of spring-boot-starter-web)")
    record = ev2.project_form(loaded, _form("3"), {})
    claim = {"starter": WEB, "verdict": "unknown", "replacement": "", "note_sha256": "", "basis": "published"}
    assert record == {"release_notes": [claim], "coverage": "complete"}  # it was read, and that is what it says


def test_case_3_never_scores_a_starter_nobody_read_as_silence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex's CP2 review, major 5: an unread starter, a silent POM and an answer without room all gave the same empty list."""
    from optimus.context.dependency_service import DependencySession

    form = _form("3", release_notes=[])
    silent = ev2.project_form(_note_world(tmp_path / "silent", web_note=""), form, {})
    assert silent == {"release_notes": [], "coverage": "complete"}
    controls = _note_controls()
    files = controls["reader"]["payload"]["files"]
    files["pom.xml"] = files["pom.xml"].replace(
        "<artifactId>spring-boot-starter-web</artifactId>", "<artifactId>spring-boot-starter-web</artifactId><version>${nowhere}</version>"
    )
    repo, kit, _ = _world(tmp_path / "unread", rows=_served(f"{BOOT}:spring-boot:4.1.3"), control_files=controls)
    unread = ev2.project_form(_load(repo, kit), form, {})
    assert unread == {"release_notes": [], "coverage": "incomplete"}
    assert ev2.score("3", {**form, **silent}, unread, codec2.SHAPES["3"], ev2.mirror_cell("3"))["gates"] == ["completeness"]

    loaded, real = _note_world(tmp_path / "full", web_note=""), DependencySession.advice

    def full(self: Any, *args: Any, **more: Any) -> Any:
        result = real(self, *args, **more)
        return dataclasses.replace(result, rows=(*result.rows, "y" * 7000))

    monkeypatch.setattr(DependencySession, "advice", full)
    assert ev2.project_form(loaded, form, {}) == silent  # a full answer that read every starter is no less complete


def test_case_3_never_takes_an_answer_that_chose_no_module_for_silence(tmp_path: Path) -> None:
    """Codex's CP2 confirmation round, finding 5."""
    controls = _note_controls()
    files = controls["reader"]["payload"]["files"]
    module = files["pom.xml"]
    files["pom.xml"] = (
        "<project><modelVersion>4.0.0</modelVersion><groupId>dev.test.alpha.workspace</groupId><artifactId>all</artifactId>"
        "<version>1.0.0</version><packaging>pom</packaging><modules><module>a</module><module>b</module></modules></project>"
    )
    files |= {f"{name}/pom.xml": module.replace("<artifactId>root<", f"<artifactId>{name}<") for name in "ab"}
    repo, kit, _ = _world(tmp_path, rows=_served(f"{BOOT}:spring-boot:4.1.3"), control_files=controls)
    with pytest.raises(ev2.Unprojected, match="no module"):
        ev2.project_form(_load(repo, kit), _form("3"), {})


def test_case_3_refuses_another_basis_even_when_both_sides_agree(tmp_path: Path) -> None:
    form = _note_form(_note_controls())
    assert ev2.conventions("3", form) == []
    form["release_notes"][0]["basis"] = "declared"
    assert [gate for gate, _fault in ev2.conventions("3", form)] == ["labels"]


def test_case_3_never_takes_a_failed_advice_for_silence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from context_engine.dependency_evidence import OperationResult

    loaded = _note_world(tmp_path)
    monkeypatch.setattr(
        "optimus.context.dependency_service.DependencySession.advice", lambda *_a, **_k: OperationResult("advice", "failed")
    )
    with pytest.raises(ev2.Unprojected, match="failed"):
        ev2.project_form(loaded, _form("3"), {})


def test_case_3_regression_controls_each_fail_the_scorer(tmp_path: Path) -> None:
    loaded = _note_world(tmp_path)
    controls = ev2.regression_controls(loaded, {"c3": _note_form(_note_controls())})
    assert set(controls) == {
        f"c3:{name}"
        for name in (
            "verdict-flipped",
            "replacement-changed",
            "note-digest-changed",
            "claim-dropped",
            "basis-changed",
            "replacement-missing",
            "note-withdrawn",
            "displayed-name-changed",
            "coverage-flipped",
        )
    }
    assert set(controls.values()) == {"PASS"}, controls


def test_a_case_3_mirror_never_answers_over_a_captured_reply(tmp_path: Path) -> None:
    loaded = _note_world(tmp_path, captured=WEB)
    with pytest.raises(ev2.Unprojected, match="the corpus also serves"):
        ev2.project_form(loaded, _form("3"), {})


def test_a_case_3_form_with_nothing_proven_has_no_proof_to_withdraw(tmp_path: Path) -> None:
    own = "(deprecated in favor of spring-boot-starter-web)"
    loaded = _note_world(tmp_path, web_note=own)
    form = _form("3")
    form.update(ev2.project_form(loaded, form, {}))
    controls = ev2.regression_controls(loaded, {"c3": form})
    assert not {"c3:replacement-missing", "c3:note-withdrawn", "c3:displayed-name-changed"} & set(controls)
    assert set(controls.values()) == {"PASS"}, controls


# --- Task 10: cases 1 and 2, impact, grounding and the operations (Fable 5.2's design review, round 176) -------------------------

CONFIG_BOM = "org.springframework.cloud:spring-cloud-config-dependencies:5.0.7"
CONFIG_STARTER = "org.springframework.cloud:spring-cloud-starter-config:5.0.7"


def _gav(text: str, *, version: bool = True, more: str = "") -> str:
    group, artifact, number = text.split(":")
    stated = f"<version>{number}</version>" if version else ""
    return f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId>{stated}{more}</dependency>"


def _advice_world(tmp: Path) -> tuple[ev2.Verified, dict[str, dict[str, Any]]]:
    """A corpus workspace with the managed Config starter, its two BOMs, and three sets of support rows."""
    imported = "<type>pom</type><scope>import</scope>"

    def managing(text: str, entry: str) -> bytes:
        managed = f"<dependencyManagement><dependencies>{entry}</dependencies></dependencyManagement></project>"
        return _pom(text).decode().replace("</project>", f"<packaging>pom</packaging>{managed}").encode()

    models = {
        PARENT: _pom(PARENT),
        CLOUD_BOM: managing(CLOUD_BOM, _gav(CONFIG_BOM, more=imported)),
        CONFIG_BOM: managing(CONFIG_BOM, _gav(CONFIG_STARTER)),
        CONFIG_STARTER: _pom(CONFIG_STARTER),
    }
    group, artifact, number = CLOUD_BOM.split(":")
    starter = dict(zip(("groupId", "artifactId"), CONFIG_STARTER.split(":")[:2], strict=True))
    mapping = {
        "bootVersion": "4.1.3",
        "boms": {"spring-cloud": {"groupId": group, "artifactId": artifact, "version": number}},
        "dependencies": {"cloud-config-client": {**starter, "scope": "compile", "bom": "spring-cloud"}},
    }
    listed = f"<metadata><groupId>{group}</groupId><artifactId>{artifact}</artifactId><versioning><versions>"
    listed += f"<version>{number}</version></versions></versioning></metadata>"
    root = (
        "<project><modelVersion>4.0.0</modelVersion><parent><groupId>org.springframework.boot</groupId>"
        "<artifactId>spring-boot-starter-parent</artifactId><version>4.1.3</version></parent><groupId>com.example</groupId>"
        "<artifactId>cloud-root</artifactId><version>1.0.0</version><properties><java.version>17</java.version></properties>"
        f"<dependencyManagement><dependencies>{_gav(CLOUD_BOM, more=imported)}</dependencies></dependencyManagement>"
        f"<dependencies>{_gav(CONFIG_STARTER, version=False)}</dependencies></project>"
    ).encode()
    _write(tmp / "kit" / "live" / "probe-1" / "bodies" / _hex(root).removeprefix("hex:"), root)
    rows: list[tuple[str, int, bytes | None]] = [
        ("https://start.spring.io/", 200, json.dumps({"bootVersion": {"values": [{"id": "4.1.3"}]}}).encode()),
        ("https://start.spring.io/dependencies?bootVersion=4.1.3", 200, json.dumps(mapping).encode()),
        (f"{CENTRAL}org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml", 200, listed.encode()),
    ]
    for text, body in models.items():
        rows += [(_url(text), 200, body), (_url(text) + ".sha1", 200, hashlib.sha1(body).hexdigest().encode())]
    current = _support_control(generations=("4.1",), java=True)
    stale = json.loads(json.dumps(current))
    for row in stale["rows"]:
        if row["id"] in ("j", "t2025.1"):  # no stated end, and seen more than 30 days before the evaluation
            row.update(support_end=None, observed_utc="2026-10-01T00:00:00Z")
    repo, kit, _ = _world(tmp, rows=rows, control_files={"current": current, "stale": stale}, roots={CLOUD_ROOT: _hex(root)})
    asked = {"corpus_root": CLOUD_ROOT, "starters": ["cloud-config-client"]}
    unknown = {**asked, "unknown_starter": "cloud-teleport"}
    return _load(repo, kit), {
        "one": _form("1", inputs={**asked, "controls": ["current"]}),
        "plain": _form("2", inputs={**unknown, "controls": ["current"]}),
        "stale": _form("2", inputs={**unknown, "controls": ["stale"]}),
        "outage": _form("2", inputs={**unknown, "outage": True}),
    }


def test_case_1_reads_its_mapping_from_the_corpus_and_its_support_from_the_forms_rows(tmp_path: Path) -> None:
    loaded, forms = _advice_world(tmp_path)
    record = ev2.project_form(loaded, forms["one"], {})
    assert ev2.conforms(record, codec2.SHAPES["1"]) == [] and ev2.conventions("1", record) == []
    evidence, syntax = record.pop("evidence_sha256"), record.pop("managed_syntax")
    assert record == {
        "boot": "4.1.3",
        "java": 17,
        "cloud_train": "2025.1.5",
        "cloud_bom": CLOUD_BOM,
        "config_bom": CONFIG_BOM,
        "config_starter": CONFIG_STARTER.rpartition(":")[0],
        "compatibility": "compatible",
        "java_compatibility": "compatible",
        "boot_support": "supported",
        "cloud_support": "supported",
        "publication": "published",
        "recommendation": "recommended",
        "full_case_gate": "accepted",
        "coverage": "complete",
        "notes": [],
    }
    assert evidence["cloud_descriptor"] == loaded.index["workspace_roots"][CLOUD_ROOT]
    assert syntax["starter_scope"] == "compile" and "version" not in syntax["config_starter_declaration"]
    controls = ev2.regression_controls(loaded, {"one": forms["one"]})
    assert set(controls.values()) == {"PASS"}, controls
    assert {"one:full_case_gate-changed", "one:evidence_sha256.cloud_bom-changed", "one:without-its-rows", "one:note-added"} <= set(
        controls
    )


@contextlib.contextmanager
def _advice_changed(**change: Any) -> Any:
    """The product building another advice: each named field made from its own value."""
    from optimus.context import dependency_service as service

    real = service.advise_cloud

    def changed(*args: Any, **kwargs: Any) -> Any:
        made = real(*args, **kwargs)
        return dataclasses.replace(made, **{name: make(getattr(made, name)) for name, make in change.items()})

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(service, "advise_cloud", changed)
        yield


def test_an_advice_whose_declarations_or_rows_break_a_rule_is_no_answer(tmp_path: Path) -> None:
    """Codex's code review, 2 and 5: a starter with a version still passed, and so did a row resting on another basis."""
    loaded, forms = _advice_world(tmp_path)
    versioned = _advice_changed(declarations=lambda own: (own[0], own[1].replace("</artifactId>", "</artifactId><version>9.9</version>")))
    second = _advice_changed(declarations=lambda own: (own[0].replace("</dependencies>", f"{own[1]}</dependencies>"), own[1]))
    bare = _advice_changed(declarations=lambda own: (own[0][own[0].index("<dependency>") : own[0].index("</dependencies>")], own[1]))
    wrapped = _advice_changed(declarations=lambda own: (own[0], f"<dependencyManagement>{own[1]}</dependencyManagement>"))
    for odd in (
        versioned,
        second,
        bare,
        wrapped,
    ):  # the last two: its third, 3, the right fields in the wrong place; Codex's second code review: the parser took the first dependency and left the next unseen
        with odd, pytest.raises(ev2.Unprojected, match="other elements"):
            ev2.project_form(loaded, forms["one"], {})
    teleport = _advice_changed(
        declarations=lambda own: (own[0].replace("</dependencies>", f"{own[1].replace('config', 'teleport')}</dependencies>"), *own[1:])
    )
    with teleport:
        assert ev2.project_form(loaded, forms["plain"], {})["unknown_capability"] == {"declared": True}
    real = ev2.row_labels
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ev2, "row_labels", lambda rows: sorted([*real(rows), "answer [basis: native]"]))
        for name in ("one", "plain"):
            with pytest.raises(ev2.Unprojected, match="outside the advice's bases"):
                ev2.project_form(loaded, forms[name], {})


def test_case_2_tells_current_stale_and_missing_rows_apart(tmp_path: Path) -> None:
    """Fable's design review, M1: M5a-1 judged a stale snapshot and an outage, and no public form did."""
    loaded, forms = _advice_world(tmp_path)
    bound, nothing = "Java 17 to 25", "unknown"
    facts = {
        "plain": ("supported", bound, [], "none", "none", "complete"),
        "stale": ("stale", nothing, ["cloud support", "compatibility", "java"], "2026.1", nothing, "complete"),
        "outage": ("outage", nothing, ["boot support", "cloud support", "compatibility", "java"], nothing, nothing, "incomplete"),
    }
    for name, (status, java, missing, alternate, pairing, coverage) in facts.items():
        assert ev2.project_form(loaded, forms[name], {}) == {
            "cloud_support": {"status": status},
            "boot_requirements": {"observed": java},
            "missing_evidence": missing,
            "supported_alternate": alternate,
            "unsupported_pairing": pairing,
            "unknown_capability": {"declared": False},
            "coverage": coverage,
            "notes": [],
        }, name
    controls = ev2.regression_controls(loaded, {name: forms[name] for name in facts})
    assert set(controls.values()) == {"PASS"}, controls
    known = {**forms["plain"], "inputs": {**forms["plain"]["inputs"], "unknown_starter": "cloud-config-client"}}
    odd = {**forms["plain"], "inputs": {**forms["plain"]["inputs"], "unknown_starter": "config"}}  # Codex, 3: part of a name another id has
    assert ev2.project_form(loaded, odd, {})["unknown_capability"] == {"declared": False}
    gone = [{**r, "status": 404, "body_path": None} if "?bootVersion" in r["url"] else r for r in loaded.index["exchanges"]]
    lost = ev2.project_form(dataclasses.replace(loaded, index={**loaded.index, "exchanges": gone}), forms["plain"], {})
    assert lost["unknown_capability"] == {"declared": False}
    with _advice_changed(declarations=lambda own: (*own, own[-1].replace("cloud-starter-config", "cloud-teleport"))):
        assert ev2.project_form(loaded, forms["plain"], {})["unknown_capability"] == {"declared": True}
    with pytest.raises(ev2.Unprojected, match="Initializr maps the unknown starter"):  # a declaration names the artifact, not this id
        ev2.project_form(loaded, known, {})
    for refused in (
        {"started_utc": "2026-12-08T10:00:00.000000Z"},
        {"status": 503},
    ):  # Codex, second review, 4: a map the advice did not take
        rows = [{**r, **refused} if "?bootVersion" in r["url"] else r for r in loaded.index["exchanges"]]
        world = dataclasses.replace(loaded, index={**loaded.index, "exchanges": rows})
        assert ev2.project_form(world, {**known, "inputs": {**known["inputs"], "starters": []}}, {})["unknown_capability"] == {
            "declared": False
        }
    both = {**forms["outage"], "inputs": {**forms["outage"]["inputs"], "controls": ["current"]}}
    with pytest.raises(ev2.Unprojected, match="outage names support rows"):
        ev2.project_form(loaded, both, {})
    with pytest.raises(ev2.Unprojected, match="without an unknown starter"):
        ev2.project_form(loaded, {**forms["plain"], "inputs": forms["one"]["inputs"]}, {})


A = "dev.test.alpha"
JAVA_MAIN, JAVA_TEST = "src/main/java/app/Use.java", "src/test/java/app/UseTest.java"
ADDED_IMPORTS = "import app.Use;\nimport lib.Fresh;\nimport lib.Kept;\nimport static lib.Kept.now;\nimport other.Thing;\n"
PLAN = f"A new test.\n\nWRITE src/test/java/app/NewTest.java\npackage app;\n\n{ADDED_IMPORTS}\nclass NewTest {{\n}}\n"


def _archive(artifact: str, version: str, **entries: str) -> dict[str, Any]:
    names = {name.replace("__", "/").replace("_dot_", "."): text for name, text in entries.items()}
    return {"group": A, "artifact": artifact, "version": version, "observed_utc": AT, "entries": names}


def _java_controls(root: bytes | None = None) -> dict[str, dict[str, Any]]:
    """An app on lib 1, whose move to 2 drops `Gone`, changes `Kept`, adds `Fresh` and deprecates a property."""

    def metadata(**deprecation: Any) -> str:
        return json.dumps({"properties": [{"name": "lib.size", "type": "java.lang.String", **deprecation}]})

    controls = _controls_for(
        {
            "reader": {
                "pom.xml": (root or _pom(WS, (f"{A}:lib:1",))).decode(),
                JAVA_MAIN: "package app;\n\nimport lib.Gone;\nimport lib.Kept;\n\npublic class Use {\n}\n",
                JAVA_TEST: "package app;\n\nclass UseTest {\n}\n",
                "src/main/resources/application.properties": "lib.size=3\n",
            }
        },
        {f"{A}:lib:1": (), f"{A}:lib:2": (), f"{A}:lib:3": ()},
    )
    spring = "META-INF__spring-configuration-metadata_dot_json"
    listed = f"{CENTRAL}org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml"
    row = {"method": "GET", "request": None, "status": 404, "observed_utc": AT, "url": listed, "reply_body": ""}
    controls["models"]["payload"].append(row)
    old = {"lib__Gone_dot_class": "g", "lib__Kept_dot_class": "k", spring: metadata()}
    new = {"lib__Kept_dot_class": "k2", "lib__Fresh_dot_class": "f", spring: metadata(deprecation={"replacement": "lib.extent"})}
    jars = [_archive("lib", "1", **old), _archive("lib", "2", **new), _archive("lib", "3", **old)]
    controls["jars"] = {"schema": ev1.CONTROL_SCHEMA, "kind": "archive", "name": "jars", "payload": jars}
    return controls


JAVA_INPUTS = {"controls": ["reader", "models", "jars"]}


def _java_world(tmp: Path, root: bytes | None = None) -> ev2.Verified:
    repo, kit, _ = _world(tmp, control_files=_java_controls(root))
    return _load(repo, kit)


def test_an_archive_control_serves_one_fixed_jar_and_its_checksum(tmp_path: Path) -> None:
    import io
    import zipfile

    entries = {"b/B.class": "b", "a.txt": "a"}
    data = ev2._jar(entries)
    assert data == ev2._jar(dict(reversed(entries.items())))
    with zipfile.ZipFile(io.BytesIO(data)) as jar:
        assert [(i.filename, i.compress_type, i.date_time) for i in jar.infolist()] == [
            ("a.txt", zipfile.ZIP_STORED, (1980, 1, 1, 0, 0, 0)),
            ("b/B.class", zipfile.ZIP_STORED, (1980, 1, 1, 0, 0, 0)),
        ]
    loaded = _java_world(tmp_path)
    exchanges, _files, _raw = ev2._control_exchanges(loaded, ["jars"])
    bodies = {url: reply.body for (_method, url, _digest), reply in exchanges.items()}
    url = _url(f"{A}:lib:2").removesuffix(".pom") + ".jar"
    assert bodies[url + ".sha1"].decode() == hashlib.sha1(bodies[url]).hexdigest() and len(bodies) == 6
    with pytest.raises(ev2.Unprojected, match="two control rows answer one request"):
        ev2._control_exchanges(loaded, ["jars", "jars"])
    odd = dataclasses.replace(loaded, controls={**loaded.controls, "jars": {**loaded.controls["jars"], "kind": "other"}})
    with pytest.raises(ev2.Unprojected, match="not a reader, transport or archive"):
        ev2._control_exchanges(odd, ["jars"])


def test_an_impact_form_carries_what_the_change_alters_and_what_uses_it(tmp_path: Path) -> None:
    loaded = _java_world(tmp_path)
    form = _form("impact", inputs={**JAVA_INPUTS, "target": f"{A}:lib:2"})
    config = "src/main/resources/application.properties"
    size = {"name": "lib.size", "below": False, "change": "deprecated_warning", "replacement": "lib.extent", "files": [config]}
    assert ev2.project_form(loaded, form, {}) == {
        "outcome": "uses",
        "changed": [[f"{A}:lib", "1", "2"]],
        "types": [
            {"name": "lib.Gone", "change": "removed", "files": [JAVA_MAIN]},
            {"name": "lib.Kept", "change": "differs", "files": [JAVA_MAIN]},
        ],
        "properties": [size],
        "tests": [JAVA_TEST],
        "modules": ["."],
        "coverage": "complete",
        "labels": ["answer [basis: declared]", "answer [basis: published]"],
    }
    controls = ev2.regression_controls(loaded, {"i": form})
    assert set(controls.values()) == {"PASS"}, controls
    assert {"i:types.change-changed", "i:tests-dropped", "i:properties.files-dropped", "i:target-already-used"} <= set(controls)


@pytest.mark.parametrize(
    ("target", "profile", "outcome", "coverage", "basis"),
    [
        ("3", False, "no_use", "complete", None),
        ("1", False, "no_change", "complete", "estimate"),
        ("1", True, "not_identified", "incomplete", "estimate"),  # what the profile adds may be what the change alters
    ],
)
def test_an_impact_that_finds_nothing_says_how_sure_it_is(
    tmp_path: Path, target: str, profile: bool, outcome: str, coverage: str, basis: str | None
) -> None:
    root = _pom(WS, (f"{A}:lib:1",))
    loaded = _java_world(tmp_path, root.replace(b"</project>", PROFILE.encode()) if profile else root)
    record = ev2.project_form(loaded, _form("impact", inputs={**JAVA_INPUTS, "target": f"{A}:lib:{target}"}), {})
    assert (record["outcome"], record["coverage"]) == (outcome, coverage)
    assert record["changed"] == ([[f"{A}:lib", "1", "3"]] if target == "3" else [])
    assert record["labels"] == ["answer [basis: declared]", *([f"answer [basis: {basis}]"] if basis else [])]
    assert not any(record[name] for name in ("types", "properties", "tests", "modules"))


def test_an_impact_in_another_wording_is_no_answer(tmp_path: Path) -> None:
    """Fable's design review, M2: a reworded or missing row must not read as an impact that found nothing."""
    loaded = _java_world(tmp_path)
    result, made = ev2._observe_impact(loaded, _form("impact", inputs={**JAVA_INPUTS, "target": f"{A}:lib:2"}))
    at = next(i for i, row in enumerate(result.rows) if row.startswith("impact"))
    assert ev2.impact_record(result, made, f"{A}:lib:2")["outcome"] == "uses"
    [(changes, impact)] = made
    odd = dataclasses.replace(impact, properties=(dataclasses.replace(impact.properties[0], what="listed twice"),))
    for rows, calls, reason in (
        (result.rows[:at], made, "no impact"),
        ((*result.rows[:at], "impact: unknown [basis: estimate]", *result.rows[at + 1 :]), made, "no impact"),
        (result.rows[:-1], made, "not the comparison's"),
        (result.rows[: at + 1], [], "does not say"),
        ((*result.rows[: at + 1], "impact: nothing found [basis: estimate]"), [], "does not say"),
        ((*result.rows[: at + 1], *_impact_rows(odd)), [(changes, odd)], "outside its known forms"),
    ):
        with pytest.raises(ev2.Unprojected, match=reason):
            ev2.impact_record(dataclasses.replace(result, rows=tuple(rows)), calls, f"{A}:lib:2")
    with pytest.raises(ev2.Unprojected, match="no impact"):
        ev2.impact_record(dataclasses.replace(result, status="failed"), made, f"{A}:lib:2")


def test_an_impacts_changes_are_sorted_whatever_the_project_imports(tmp_path: Path) -> None:
    """Fable's code review, 1: the product compares imported groups first, the rule says sorted."""
    result, [(changes, impact)] = ev2._observe_impact(
        _java_world(tmp_path), _form("impact", inputs={**JAVA_INPUTS, "target": f"{A}:lib:2"})
    )
    other = dataclasses.replace(changes[0], key="a.tools:kit")
    record = ev2.impact_record(result, [((*changes, other), impact)], f"{A}:lib:2")
    assert [change[0] for change in record["changed"]] == ["a.tools:kit", f"{A}:lib"]


def test_an_impact_no_rule_can_write_or_of_another_change_is_no_answer(tmp_path: Path) -> None:
    """Codex's code review, 7: what a new stop may hide has no word in the rules, and the header may name another change."""
    target = f"{A}:lib:2"
    result, [(changes, impact)] = ev2._observe_impact(_java_world(tmp_path), _form("impact", inputs={**JAVA_INPUTS, "target": target}))
    assert ev2.impact_record(result, [(changes, impact)], target)["outcome"] == "uses"
    for hidden in ("below a new stop", "more than one version"):
        with pytest.raises(ev2.Unprojected, match="no version"):
            ev2.impact_record(result, [((dataclasses.replace(changes[0], after=hidden),), impact)], target)
    for other in (f"{A}:lib:3", f"{A}:li:2", f"{A}:lib:22"):
        with pytest.raises(ev2.Unprojected, match="another change"):
            ev2.impact_record(result, [(changes, impact)], other)
    at = next(i for i, row in enumerate(result.rows) if row.startswith("impact of: "))
    for change, own in (
        (f"declare dev:other:7 in {target}", False),  # Codex's second code review, 3: the target as the place
        (f"parent {target} in dev:app:1", True),
        (f"import {target} in dev:app:1", True),
        (f"import {target} first in dev:app:1", True),
        (f"manage {A}:lib at 2 in dev:app:1 and dev:up:1", True),
        (f"manage {A}:lib at 22 in dev:app:1", False),
    ):
        shown = dataclasses.replace(result, rows=(*result.rows[:at], f"impact of: {change} [basis: declared]", *result.rows[at + 1 :]))
        if own:
            assert ev2.impact_record(shown, [(changes, impact)], target)["outcome"] == "uses"
            continue
        with pytest.raises(ev2.Unprojected, match="another change"):
            ev2.impact_record(shown, [(changes, impact)], target)


def _impact_rows(impact: Any) -> tuple[str, ...]:
    from context_engine.dependency_impact import impact_rows

    return impact_rows(impact)


def test_an_outcome_or_versions_that_contradict_the_record_fail_on_either_side() -> None:
    impact: dict[str, Any] = {"changed": [["g:a", "1", "2"]], "types": [], "properties": [], "tests": [], "coverage": "complete"}
    assert ev2.conventions("impact", {**impact, "outcome": "no_use"}) == []
    assert ev2.conventions("impact", {**impact, "changed": [], "outcome": "no_change"}) == []
    assert ev2.conventions("impact", {**impact, "changed": [], "coverage": "incomplete", "outcome": "not_identified"}) == []
    for wrong in ({"outcome": "uses"}, {"changed": [], "outcome": "not_identified"}, {"tests": ["t"], "outcome": "no_use"}):
        assert [gate for gate, _fault in ev2.conventions("impact", {**impact, **wrong})] == ["change"], wrong
    for state, versions, faults in (("found", [], 0), ("other_version", ["g:a:2"], 0), ("found", ["g:a:2"], 1), ("other_version", [], 1)):
        assert len(ev2.conventions("grounding", {"imports": [{"name": "x.Y", "state": state, "versions": versions}]})) == faults


def test_a_grounding_form_says_where_each_added_import_was_found(tmp_path: Path) -> None:
    loaded = _java_world(tmp_path)
    form = _form("grounding", inputs={**JAVA_INPUTS, "compare": f"{A}:lib:2", "plan": PLAN})
    record = ev2.project_form(loaded, form, {})
    assert [(entry["name"], entry["state"], entry["versions"]) for entry in record["imports"]] == [
        ("app.Use", "found", []),
        ("lib.Fresh", "other_version", [f"{A}:lib:2"]),
        ("lib.Kept", "found", []),
        ("lib.Kept.now", "unchecked", []),
        ("other.Thing", "unchecked", []),
    ]
    controls = ev2.regression_controls(loaded, {"g": form})
    assert set(controls.values()) == {"PASS"}, controls
    assert {"g:imports-dropped", "g:imports.state-changed", "g:imports.versions-dropped", "g:another-plan"} <= set(controls)

    def asked(plan: str) -> list[dict[str, Any]]:
        return ev2.project_form(loaded, {**form, "inputs": {**form["inputs"], "plan": plan}}, {})["imports"]

    # Codex's code reviews, 6 and second 2: what the plan's file imports counts, however the plan writes it
    assert asked(PLAN[PLAN.index("WRITE ") :]) == record["imports"]
    assert asked(PLAN.replace("class NewTest {", 'class NewTest {\n    String word = "import";')) == record["imports"]
    assert asked(PLAN.replace("import lib.Kept;", "import /* c */ lib.Kept;")) == record["imports"]
    gone = {"name": "lib.Gone", "state": "found", "versions": []}
    two = asked(PLAN.replace("import lib.Kept;", "import lib.Kept; import lib.Gone;"))
    assert two == sorted([*record["imports"], gone], key=lambda entry: entry["name"])
    with pytest.raises(ev2.Unprojected, match="cannot be read"):
        asked(PLAN.replace("import lib.Kept;", f"import {'x' * 9000};"))
    wild = PLAN.replace("import lib.Kept;", "import lib.Kept;\nimport lib.gear.*;")
    assert asked(wild) == record["imports"]
    again = "Keep `lib.Kept`.\n\nWRITE " + JAVA_MAIN + "\npackage app;\n\nimport lib.Kept;\nimport lib.Fresh;\n\npublic class Use {\n}\n"
    _report, new = ev2._observe_grounding(loaded, {**form, "inputs": {**form["inputs"], "plan": again}})
    assert new == {"lib.Fresh"}  # the file imported the other before
    nested = again.replace("import lib.Kept;", "import static lib.Kept.*;\nimport lib.Kept;")
    controls = json.loads(json.dumps(loaded.controls))
    [files] = [c["payload"]["files"] for c in controls.values() if c["kind"] == "reader" and JAVA_MAIN in c["payload"]["files"]]
    files[JAVA_MAIN] = files[JAVA_MAIN].replace("import lib.Kept;", "import static lib.Kept.*;")
    held = dataclasses.replace(loaded, controls=controls)
    _report, new = ev2._observe_grounding(held, {**form, "inputs": {**form["inputs"], "plan": nested}})
    assert new == {"lib.Kept", "lib.Fresh"}  # Codex's third code review, 2: the file had only what is inside `lib.Kept`
    report, added = ev2._observe_grounding(loaded, {**form, "inputs": {**form["inputs"], "plan": wild}})
    claimed = dataclasses.replace(report, resolved=(*report.resolved, "lib.gear"))
    assert ev2.grounding_record(claimed, added) != {"imports": record["imports"]}  # a wildcard has no entry, so one it gets is a fault
    reworded = dataclasses.replace(report, other_version={"lib.Fresh": "only lib 2 has it"})
    with pytest.raises(ev2.Unprojected, match="outside its known form"):
        ev2.grounding_record(reworded, added)
    with pytest.raises(ev2.Unprojected, match="no import"):
        ev2.project_form(loaded, {**form, "inputs": {**form["inputs"], "plan": "Nothing to write."}}, {})
    with pytest.raises(ev2.Unprojected, match="`compare` is not"):
        ev2.project_form(loaded, {**form, "inputs": {**form["inputs"], "compare": "lib"}}, {})


UV_OPS = {
    "pyproject.toml": '[project]\nname = "stand"\nversion = "1"\nrequires-python = ">=3.13"\ndependencies = ["till"]\n',
    "uv.lock": (
        'version = 1\nrevision = 3\nrequires-python = ">=3.13"\n\n[[package]]\nname = "stand"\nversion = "1"\n'
        'source = { virtual = "." }\ndependencies = [\n    { name = "till" },\n]\n\n[package.metadata]\n'
        'requires-dist = [{ name = "till" }]\n\n[[package]]\nname = "till"\nversion = "3.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
    ),
}


def _operations_world(tmp: Path) -> tuple[ev2.Verified, dict[str, Any]]:
    controls = _java_controls()
    controls["reader"]["payload"]["files"] |= UV_OPS
    page = json.dumps({"info": {"name": "till"}, "releases": {"3.0": [{"yanked": False}]}})
    row = {"method": "GET", "request": None, "status": 200, "observed_utc": AT, "reply_body": page}
    controls["models"]["payload"].append({**row, "url": "https://pypi.org/pypi/till/json"})
    calls = [
        {"ecosystem": "uv", "operation": "why", "group": "pypi", "artifact": "till"},
        {"ecosystem": "uv", "operation": "lookup", "group": "pypi", "artifact": "till"},
        {"ecosystem": "uv", "operation": "diff", "against": {"platform": "win32", "machine": "AMD64"}},
        {"ecosystem": "maven", "operation": "diff", "group": A, "artifact": "lib", "version": "2"},
    ]
    target = {"python": "3.13.1", "platform": "linux", "machine": "x86_64"}
    inputs = {"controls": ["reader", "models"], "modules": {"uv": ".", "maven": "."}, "target": target, "calls": calls}
    repo, kit, _ = _world(tmp, control_files=controls)
    return _load(repo, kit), _form("operations", inputs=inputs)


def test_an_operations_form_scores_each_answer_under_its_own_cell(tmp_path: Path) -> None:
    loaded, form = _operations_world(tmp_path)
    assert ev2.project_form(loaded, form, {}) == {
        "rows": [
            ["maven", "diff", "answer", "declared"],
            ["maven", "diff", "answer", "estimate"],
            ["uv", "diff", "answer", "lock"],
            ["uv", "lookup", "answer", "published"],
            ["uv", "why", "answer", "lock"],
        ]
    }
    controls = ev2.regression_controls(loaded, {"o": form})
    assert set(controls.values()) == {"PASS"}, controls
    assert {"o:rows-dropped", "o:rows.3-changed", "o:a-call-left-out", "o:shared-native-claim"} <= set(controls)
    for row in (["uv", "why", "answer", "estimate"], ["gradle", "why", "answer", "native-only"], ["uv", "nothing", "answer", "lock"]):
        assert [gate for gate, _fault in ev2.conventions("operations", {"rows": [row]})] == ["labels"], row
    real = ev2.score_record  # Codex's code review, 8: a control that only the cell rule trips proves nothing about the comparison
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ev2, "score_record", lambda *a: {**real(*a), "status": "PASS", "differs": [], "gates": []})
        blind = ev2.regression_controls(loaded, {"o": form})
    assert blind["o:rows.3-changed"].startswith("FAIL") and blind["o:shared-native-claim"] == "PASS"
    refused = {**form, "inputs": {**form["inputs"], "calls": [{**form["inputs"]["calls"][3], "version": "$"}]}}
    with pytest.raises(ev2.Unprojected, match="maven diff has no answer"):
        ev2.project_form(loaded, refused, {})


def test_a_mirror_takes_the_captured_spring_replies_and_never_makes_them_up(tmp_path: Path) -> None:
    """Every advice asks for Spring Cloud's versions: with a corpus that holds the list, the list answers, not a control."""
    controls = _java_controls()
    captured = [controls["models"]["payload"].pop()]
    assert "spring-cloud-dependencies" in captured[0]["url"]
    form = _form("impact", inputs={**JAVA_INPUTS, "target": f"{A}:lib:2"})
    repo, kit, _ = _world(tmp_path / "none", control_files=controls)
    with pytest.raises(ev2.Unprojected, match="no fixture answers"):
        ev2.project_form(_load(repo, kit), form, {})
    repo, kit, _ = _world(tmp_path / "held", rows=[(captured[0]["url"], 404, b"")], control_files=controls)
    assert ev2.project_form(_load(repo, kit), form, {})["outcome"] == "uses"


@pytest.mark.parametrize("kind", ["1", "2", "impact", "grounding", "operations"])
def test_the_generated_controls_reach_every_scored_field(kind: str) -> None:
    """One wrong value for each rule of the kind and one dropped entry for each list, on a record that fills them all."""

    def filled(spec: dict[str, Any], path: str) -> Any:
        if spec["type"] == "array":
            return [filled(spec["items"], f"{path}[]")]
        if spec["type"] == "tuple":
            return [filled(item, f"{path}[{i}]") for i, item in enumerate(spec["items"])]
        if spec["type"] == "object":
            return {name: filled(inner, f"{path}.{name}") for name, inner in spec.get("required", {}).items()}
        domain = re.search(r"words:(\w+)", codec2.RULES[f"{kind}:{path}"].encoding)
        return codec2.word(domain[1], next(iter(codec2.WORDS[domain[1]]))) if domain else "x"

    base = filled(codec2.SHAPES[kind], "$")
    runs = ev2._field_rejections(kind, base)
    rules = {key.partition(":")[2]: rule for key, rule in codec2.RULES.items() if key.startswith(f"{kind}:") and rule.cls != "descriptive"}
    lists = {path[: i.start()] for path in rules for i in re.finditer(r"\[\]", path)}
    assert len({label for label, _wrong, _gate in runs}) == len(runs) == len(rules) + len(lists)
    for label, wrong, gate in runs:
        scored = ev2.score(kind, wrong, base, codec2.SHAPES[kind], ev2.mirror_cell(kind))
        assert scored["status"] == "FAIL" and gate in scored["gates"], (label, scored)


def test_a_mirrors_clock_is_its_own_replies(tmp_path: Path) -> None:
    """Fable's code review, 3 and 4: a mirror's replies were judged at the corpus's time or at their own, by their date alone, and
    no rule tells an author that one is out of date."""
    from optimus_gateway.dependency_fixture import _epoch_ms

    loaded = _java_world(tmp_path)
    [row] = loaded.index["exchanges"]
    asked = {**row, "url": "https://start.spring.io/"}  # a captured reply every mirror is given
    loaded = dataclasses.replace(loaded, index={**loaded.index, "exchanges": [row, asked]})
    form = _form("impact", inputs={**JAVA_INPUTS, "target": f"{A}:lib:2"})
    before = ev2.project_form(loaded, form, {})

    def dated(when: str, of: tuple[str, ...] = ("models", "jars")) -> ev2.Verified:
        controls = dict(loaded.controls)
        for name in of:
            controls[name] = {**controls[name], "payload": [{**row, "observed_utc": when} for row in controls[name]["payload"]]}
        return dataclasses.replace(loaded, controls=controls)

    clocks: list[Any] = []
    real = ev1._host_session

    def seen(world: Any, files: Any, transport: Any, policy: Any, start: Any, *rest: Any) -> Any:
        clocks.append((start, {reply.observed_ms for reply in transport.exchanges.values()}))
        return real(world, files, transport, policy, start, *rest)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(ev1, "_host_session", seen)
        for when in ("2026-11-01T09:00:00.000000Z", "2027-03-01T09:00:00.000000Z"):  # before the corpus, and after the evaluation date
            assert ev2.project_form(dated(when), form, {}) == before
            assert clocks.pop() == (_epoch_ms(when), {_epoch_ms(when)})
        loaded = dated("2026-12-11T23:45:00.000000Z", ("models",))  # Codex's code review, 4: over the evaluation date's midnight
        loaded = dated("2026-12-12T00:15:00.000000Z", ("jars",))
        assert ev2.project_form(loaded, form, {}) == before
        assert clocks.pop()[0] == _epoch_ms("2026-12-12T00:15:00.000000Z")
    with pytest.raises(ev2.Unprojected, match="more than an hour apart"):
        ev2.project_form(dated("2026-11-01T09:00:00.000000Z", ("jars",)), form, {})


def test_a_release_file_captured_later_fills_a_gap_and_never_moves_the_clock(tmp_path: Path) -> None:
    """One POM fetched weeks after the capture would else make every Spring reply stale."""
    loaded, forms = _advice_world(tmp_path)
    before = ev2.project_form(loaded, forms["one"], {})
    assert before["recommendation"] == "recommended"

    def dated(wanted: str) -> ev2.Verified:
        rows = [{**row, "started_utc": "2027-01-20T09:00:00.000000Z"} if wanted in row["url"] else row for row in loaded.index["exchanges"]]
        assert rows != loaded.index["exchanges"]
        return dataclasses.replace(loaded, index={**loaded.index, "exchanges": rows})

    assert ev2.project_form(dated("spring-cloud-starter-config"), forms["one"], {}) == before
    for wanted in ("start.spring.io/dependencies", "maven-metadata.xml"):
        with pytest.raises(ev1.Refused, match="it can change"):
            ev2.project_form(dated(wanted), forms["one"], {})
    late = dated("spring-cloud-starter-config")
    missing = [{**r, "status": 404, "body_path": None} if r["started_utc"].startswith("2027") else r for r in late.index["exchanges"]]
    with pytest.raises(ev1.Refused, match="it can change"):  # Codex's code review, 4: a file missing later was perhaps there before
        ev2.project_form(dataclasses.replace(late, index={**late.index, "exchanges": missing}), forms["one"], {})


def test_a_captured_note_a_day_older_than_the_clock_is_not_scored(tmp_path: Path) -> None:
    """Codex's code reviews, 4 and second 5: the product dates a POM when it reads it, the rule when it was observed. Only a claim of
    `deprecated` rests on that: the POM of another component, or of a starter that says nothing, may be old."""
    listed = f"{CENTRAL}org/springframework/cloud/spring-cloud-dependencies/maven-metadata.xml"

    def claims(name: str, said: str, aged: str = "", when: str = "2026-12-10T10:00:00.000000Z") -> list[tuple[str, str]]:
        web = _pom(WEB, (MVC,)).replace(b"</project>", f"<description>Starter for web {said}</description></project>".encode())
        rows = [*_served(ROOT, (WEB,)), (_url(WEB), 200, web), (_url(WEB) + ".sha1", 200, hashlib.sha1(web).hexdigest().encode())]
        (tmp_path / name).mkdir()
        repo, kit, _ = _world(tmp_path / name, rows=[*rows, *_served(MVC), (listed, 404, b"")])
        loaded = _load(repo, kit)
        old = [{**row, "started_utc": when} if aged and _url(aged) in row["url"] else row for row in loaded.index["exchanges"]]
        world = dataclasses.replace(loaded, index={**loaded.index, "exchanges": old})
        made = ev2.project_form(world, _form("3", inputs={"corpus_root": ROOT}), {})["release_notes"]
        return [(claim["starter"], claim["verdict"]) for claim in made]

    assert (
        claims("fresh", NOTE)
        == claims("other", NOTE, MVC)
        == claims("just", NOTE, WEB, "2026-12-10T10:00:01.000000Z")
        == [(WEB, "deprecated")]
    )
    assert claims("silent", "", WEB) == []
    assert claims("itself", "(deprecated in favor of spring-boot-starter-web)", WEB) == [(WEB, "unknown")]  # an old POM's verdict anyway
    with pytest.raises(ev2.Unprojected, match="a day before"):
        claims("old", NOTE, WEB)


# --- the held-out questions (Tasks 10 to 12) ---------------------------------------------------------------------------------------


LIMITS = [qualify.DATES_LIMIT, "another sentence"]


def _held_out(tmp: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, dict[str, Any], dict[str, Any]]:
    """Two questions of the roster on case 8's world, their key, and a checkpoint record under which it may be opened."""
    monkeypatch.setattr(qualify, "ROSTER", {"4": 1, "8": 1})
    monkeypatch.setattr(qualify, "RUNTIME_FLOOR", 2)
    loaded, native = _native(tmp)
    repo, kit, manifest = loaded.repository, loaded.kit, dict(loaded.manifest)
    questions = {
        "graph": CAPTURED["c4"],
        "readers": {**native, "inputs": {**native["inputs"], "ask": {"inputs.native": "run"}}},
    }
    loaded = dataclasses.replace(loaded, questions=questions)
    answers = {name: ev2.project_form(loaded, form, questions) for name, form in questions.items()}
    _write(kit.parent / "fresh" / "gold.json", ev1.canonical({"schema": qualify.GOLD_SCHEMA, "answers": answers}))
    _pin(repo, kit, manifest, questions)
    return repo, kit, manifest, answers


def _pin(repo: Path, kit: Path, manifest: dict[str, Any], questions: dict[str, Any]) -> None:
    held = ev1.canonical({"schema": ev2.FORM_SCHEMAS["questions"], "forms": questions})
    manifest["questions"] = {"path": "fixtures/questions.json", **_write(repo / "fixtures" / "questions.json", held)}
    key = _hex((kit.parent / "fresh" / "gold.json").read_bytes())
    manifest["gold"] = {"kit_path": "fresh/gold.json", "sha256": key}
    _recontract(repo, manifest, gold_sha256=key, cases={"8": {"mode": "synthetic_only"}}, limits=LIMITS)


def _spent(kit: Path) -> bool:
    key = kit.parent / "fresh" / "gold.json"
    return key.with_name(f"opened-{_hex(key.read_bytes()).removeprefix('hex:')}.json").exists()


_BROKEN = products._UNIVERSE[1]


def _suite_run(
    kit: Path, failed: bool = True, run: Any = None, phases: Any = None, folder: str = "", **report: Any
) -> list[dict[str, str]]:
    """What a full suite leaves: the coverage gate's report, the coverage export, the session's own record and its test phases."""
    rows = [{"node": products.run_context._node(name), "when": when, "outcome": "passed"} for name in products._UNIVERSE for when in "sct"]
    if failed:
        rows[4]["outcome"] = "failed"
    coverage = ev1.canonical({"meta": products._meta(products._DURING)})
    session = products._full_run(exit_status=int(failed), streams={"phases": len(rows)}, **(run or {}))
    told = products._gate_report(hashlib.sha256(coverage).hexdigest(), passed=not failed, **report)
    held = {"gate": ev1.canonical(told), "cov": coverage, "run": ev1.canonical(session)}
    held["phases"] = b"".join(json.dumps(row).encode() + b"\n" for row in (phases(rows) if phases else rows))
    paths = {name: f"kit/logs/{_hex(data)[4:20]}/{folder or session['run_id']}/{name}" for name, data in held.items()}
    return [{"kit_path": paths[name], **_write(kit.parent / paths[name], data)} for name, data in held.items()]


def _floor(kit: Path) -> list[dict[str, str]]:
    """A run whose coverage is below a floor too: that is no failed test."""
    evidence = _suite_run(kit)
    path = kit.parent / evidence[0]["kit_path"]
    told = json.loads(path.read_bytes())
    told["verdict"]["failures"].append("optimus 79% < 80%")
    under = "kit/logs/gate-under.json"
    return [{"kit_path": under, **_write(kit.parent / under, ev1.canonical(told))}, *evidence[1:]]


def _offset() -> str:
    text = products._DURING.astimezone().strftime("%z")
    return f"{text[:3]}:{text[3:]}"


def _cp3(repo: Path, kit: Path, practice: Any = None, **timing: Any) -> dict[str, Any]:
    """``practice`` and ``timing``: what those two runs' own records say instead."""
    index = json.loads((repo / "fixtures" / "contract.json").read_bytes())["corpus_index_sha256"]
    log = {"kit_path": "kit/logs/run.log", **_write(kit / "logs" / "run.log", b"a log")}
    ran = {"candidate": "hex:" + "e" * 64, "passed": True}
    own = {
        "pilot": {"schema": ev2.REHEARSAL_SCHEMA, **ran, "pilot": {"passed": True}, **(practice or {})},
        "timing": {"schema": qualify.TIMING_SCHEMA, **ran, "corpus_index_sha256": index, "root": ROOT, "warm_seconds": 0.5, **timing},
    }
    receipts = {}
    for name in qualify.RECEIPTS:
        body = {"schema": qualify.RECEIPT_SCHEMA, "name": name, "candidate": "hex:" + "e" * 64, "release": "asked and given"}
        body |= {"verdict": "PASS", "evidence": [log]}
        if name == "suite":  # it failed, and the receipt says how that was judged
            body |= {"verdict": "FAIL", "judged": {_BROKEN: "the ceiling, #1"}, "evidence": _suite_run(kit)}
            body |= {"utc_offset": _offset()}
        if name in own:
            told = f"kit/logs/{name}-{_hex(ev1.canonical(own[name]))[4:20]}.json"
            body |= {"evidence": [{"kit_path": told, **_write(kit.parent / told, ev1.canonical(own[name]))}]}
        path = f"reports/{name}-{_hex(ev1.canonical(body))[4:20]}.json"
        receipts[name] = {"path": path, **_write(repo / path, ev1.canonical(body))}
    key = _hex((kit.parent / "fresh" / "gold.json").read_bytes())
    return {
        "schema": qualify.CP3_SCHEMA,
        "candidate": "hex:" + "e" * 64,
        "limits": LIMITS,
        "custodian": {"session": "s", "gold_sha256": key, "verdict": "valid"},
        "approval": {"gold_sha256": key, "words": "yes"},
        "receipts": receipts,
        "native": dict.fromkeys(qualify.NATIVE_EVIDENCE, log),
    }


def _qualify(repo: Path, kit: Path, cp3: Any, output: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    _write(repo / qualify.CP3_PATH, ev1.canonical(cp3))
    with monkeypatch.context() as patch:
        patch.chdir(repo)
        args = ["--manifest", MANIFEST, "--contract", "fixtures/contract.json", "--kit", str(kit), "--phase", "qualification"]
        code = ev2.main([*args, "--output", str(output)])
    report = json.loads(output.read_bytes())
    assert code == (0 if report["passed"] else 1)
    return dict(report)


def test_the_key_opens_once_and_its_report_holds_verdicts_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _manifest, _answers = _held_out(tmp_path, monkeypatch)
    loaded = _load(repo, kit)
    assert ev2.rehearsal(loaded)["passed"] and not _spent(kit)
    report = _qualify(repo, kit, _cp3(repo, kit), tmp_path / "one.json", monkeypatch)
    right = {"status": "PASS", "gates": [], "differs": []}
    assert report["verdict"] == "QUALIFIED" and report["questions"] == {"graph": right, "readers": right}
    assert DEP_A not in json.dumps(report) and report["gold_opened"] is True and report["limits"] == LIMITS
    with pytest.raises(ev2.Refused, match="no second opening"):
        _qualify(repo, kit, _cp3(repo, kit), tmp_path / "another" / "two.json", monkeypatch)
    lines = [json.loads(line) for line in (tmp_path / "one.jsonl").read_text().splitlines()]
    assert [line.get("question") for line in lines] == [None, None, "graph", "readers", None] and lines[-1] == {"verdict": "QUALIFIED"}
    second = json.loads((tmp_path / "another" / "two.json").read_bytes())
    assert (second["gold_opened"], second["key"], second["questions"], second["passed"]) == (False, "not read", {}, False)


@pytest.mark.parametrize("spoilt", ["wrong", "missing", "asked", "crash", "refusal"])
def test_what_goes_wrong_after_the_opening_is_a_result_and_the_key_stays_spent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spoilt: str
) -> None:
    repo, kit, manifest, answers = _held_out(tmp_path, monkeypatch)
    if spoilt == "wrong":
        answers["graph"]["coordinates"] = [ROOT, DEP_A, "x:secret:1"]
    elif spoilt == "missing":
        answers.pop("graph")
    elif spoilt == "asked":
        answers["graph"]["inputs"] = {}
    _write(kit.parent / "fresh" / "gold.json", ev1.canonical({"schema": qualify.GOLD_SCHEMA, "answers": answers}))
    _pin(repo, kit, manifest, json.loads((repo / "fixtures" / "questions.json").read_bytes())["forms"])
    if spoilt in ("crash", "refusal"):
        real = ev2.evaluate_form

        def crash(loaded: Any, name: str, *more: Any) -> Any:
            if _spent(kit) and name == "graph":
                raise KeyError("x:secret:1") if spoilt == "crash" else ev2.Refused("x:secret:1")  # a refusal is a SystemExit
            return real(loaded, name, *more)

        monkeypatch.setattr(ev2, "evaluate_form", crash)
    report = _qualify(repo, kit, _cp3(repo, kit), tmp_path / "one.json", monkeypatch)
    assert report["passed"] is False and "secret" not in json.dumps(report) + (tmp_path / "one.jsonl").read_text()
    if spoilt in ("missing", "asked"):
        assert report["questions"] == {} and report["key"].startswith("not the pinned record")
    else:
        assert report["questions"]["readers"]["status"] == "PASS"
        assert report["questions"]["graph"]["status"] == ("FAIL" if spoilt == "wrong" else "ERROR")
        assert spoilt == "wrong" or " at test_plan12_memory_m5a2.py:" in report["questions"]["graph"]["error"]
    assert _spent(kit)


def test_a_run_that_is_cut_off_after_the_opening_leaves_what_it_scored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _manifest, _answers = _held_out(tmp_path, monkeypatch)
    blocked = _write(tmp_path / "file", b"") and tmp_path / "file" / "one.json"
    with pytest.raises(OSError):  # a place that cannot take the report spends nothing
        _qualify(repo, kit, _cp3(repo, kit), blocked, monkeypatch)
    assert not _spent(kit)
    real = ev2.evaluate_form

    def stop(loaded: Any, name: str, *more: Any) -> Any:
        if _spent(kit) and name == "readers":
            raise KeyboardInterrupt
        return real(loaded, name, *more)

    monkeypatch.setattr(ev2, "evaluate_form", stop)
    with pytest.raises(KeyboardInterrupt):
        _qualify(repo, kit, _cp3(repo, kit), tmp_path / "one.json", monkeypatch)
    report = json.loads((tmp_path / "one.json").read_bytes())
    assert report["questions"] == {"graph": {"status": "PASS", "gates": [], "differs": []}} and _spent(kit)
    assert (report["gold_opened"], report["passed"], report["verdict"].split(":")[0]) == (True, False, "INCOMPLETE")
    lines = [json.loads(line) for line in (tmp_path / "one.jsonl").read_text().splitlines()]
    assert lines[2:] == [{"question": "graph", "status": "PASS", "gates": [], "differs": []}]  # there before the next was scored


def test_the_candidate_covers_what_the_runs_before_the_opening_execute() -> None:
    def bound(path: str) -> bool:
        return any(Path(path).is_relative_to(part) for part in qualify.CANDIDATE)

    run = ("tests/integration/memory/test_dependency_cache_m5a.py", "tests/e2e/acp/test_acpx_runtime_scenarios.py", "tests/conftest.py")
    assert all(map(bound, (*run, "src/optimus", "tools/plan12_memory/m5a2_evaluate.py", "uv.lock", "pyproject.toml")))
    assert all(Path(path).exists() for path in run) and not bound(qualify.CP3_PATH)  # the record of them stands beside it


def test_a_report_beside_the_key_or_a_candidate_that_moved_spends_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _manifest, _answers = _held_out(tmp_path, monkeypatch)
    beside = kit.parent / "fresh"
    key = _hex((beside / "gold.json").read_bytes()).removeprefix("hex:")
    for output in (beside / f"opened-{key}.json", beside / ".." / "fresh" / "one.json"):
        with pytest.raises(ev2.Refused, match="beside the key"):
            _qualify(repo, kit, _cp3(repo, kit), output, monkeypatch)
    real = qualify.preflight
    for at, (module, name, new) in enumerate(
        (
            (qualify, "candidate", lambda repository: "hex:" + "1" * 64),
            (ev2, "_changed_files", lambda repository, *bound: " M x" if "tests" in str(bound) else ""),
        )
    ):
        with monkeypatch.context() as patch, pytest.raises(ev2.Refused, match="candidate"):

            def then(*args: Any, patch: Any = patch, module: Any = module, name: str = name, new: Any = new) -> Any:
                report = real(*args)
                patch.setattr(module, name, new)  # while the preflight runs, after the receipts were read
                return report

            patch.setattr(qualify, "preflight", then)
            _qualify(repo, kit, _cp3(repo, kit), tmp_path / f"{at}.json", monkeypatch)
    assert [file.name for file in beside.iterdir()] == ["gold.json"]
    for file, reason in ((kit.parent / _suite_run(kit)[1]["kit_path"], "suite's evidence"), (beside / "gold.json", "the key: missing")):
        with monkeypatch.context() as patch, pytest.raises(ev2.Refused, match=reason):

            def lose(*args: Any, file: Path = file) -> Any:
                report = real(*args)
                file.rename(tmp_path / file.name)
                return report

            patch.setattr(qualify, "preflight", lose)
            _qualify(repo, kit, _cp3(repo, kit), tmp_path / f"lost-{file.name}.json", monkeypatch)
    assert list(beside.iterdir()) == []


def test_nothing_is_spent_while_one_condition_of_the_opening_is_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _manifest, _answers = _held_out(tmp_path, monkeypatch)
    good = _cp3(repo, kit)
    other = {"gold_sha256": "hex:" + "0" * 64, "verdict": "valid", "words": "yes"}

    def receipt(name: str, /, **change: Any) -> dict[str, Any]:
        body = {**json.loads((repo / good["receipts"][name]["path"]).read_bytes()), **change}
        path = f"reports/{_hex(ev1.canonical(body))[4:20]}.json"
        return {"receipts": {**good["receipts"], name: {"path": path, **_write(repo / path, ev1.canonical(body))}}}

    gone = {"kit_path": "kit/logs/gone.log", "sha256": "hex:" + "0" * 64}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"candidate": "hex:" + "1" * 64}, "another candidate"),
        ({"limits": []}, "the same limits"),
        ({"custodian": other}, "custodian"),
        ({"custodian": {**good["custodian"], "verdict": "graph"}}, "custodian"),
        ({"approval": other}, "operator"),
        ({"approval": {**good["approval"], "words": ""}}, "operator"),
        ({"receipts": {k: v for k, v in good["receipts"].items() if k != "redis"}}, "every receipt"),
        ({"native": {}}, "every receipt"),
        ({"native": {**good["native"], "plain": gone}}, "native run's plain"),
        (receipt("redis", verdict="FAIL", disposition="known"), "no released run"),
        (receipt("suite", verdict="UNKNOWN"), "no released run"),
        *(
            (receipt("suite", **told), "receipt suite does not hold")
            for told in (
                {"evidence": [good["native"]["plain"]] * 2},
                {"evidence": _suite_run(kit)[:3]},
                {"evidence": _suite_run(kit)[::-1]},
                {"evidence": _suite_run(kit, run={"completeness": "TRUNCATED"})},  # judged, and its record is still not whole
                {"evidence": _suite_run(kit, worktree_dirty=True)},
                {"evidence": _suite_run(kit, coverage={"coverage_json_sha256": "0" * 64})},
                {"evidence": _suite_run(kit, git_head="b" * 40, git_head_after="b" * 40, run={"head": "b" * 40})},  # another candidate's
                {"evidence": _floor(kit)},
                {"evidence": _suite_run(kit, phases=lambda rows: rows[:-1])},  # cut off
                {"evidence": _suite_run(kit, folder="20261005T010000-522-c0c0c0")},  # another session's
                {"evidence": _suite_run(kit, phases=lambda rows: [*rows[3:], *rows[3:]])},  # a test is missing
                {"evidence": _suite_run(kit, phases=lambda rows: [{**row, "outcome": "passed"} for row in rows])},  # the failure is
                {"evidence": _suite_run(kit, False)},
                {"utc_offset": None},
                {
                    "verdict": "PASS",
                    "judged": {},
                    "evidence": _suite_run(kit, phases=lambda rows: [{**row, "outcome": "passed"} for row in rows]),
                },
                {"verdict": "PASS"},
                {"judged": None},
                {"judged": {_BROKEN: "pending review"}},
                {"judged": {"tests/a.py::c": "#1"}},
            )
        ),
        (receipt("acpx", release=""), "no released run"),
        (receipt("native", candidate="hex:" + "1" * 64), "another candidate"),
        (receipt("gateway", name="redis"), "that run"),
        (receipt("pilot", evidence=[]), "no evidence"),
        (receipt("pilot", evidence=[gone]), "pilot's evidence"),
        ({"receipts": {k: v for k, v in good["receipts"].items() if k != "reviews"}}, "every receipt"),
        *(
            (receipt(name, evidence=[good["native"]["plain"]]), f"{run} run's own")
            for name, run in (("timing", "timing"), ("pilot", "practice"))
        ),
        *(
            ({"receipts": _cp3(repo, kit, **run)["receipts"]}, "warm walk")
            for run in ({"warm_seconds": 5.1}, {"warm_seconds": None}, {"root": WS}, {"corpus_index_sha256": "hex:" + "1" * 64})
        ),
        *(
            ({"receipts": _cp3(repo, kit, **told)["receipts"]}, "own record does not show")
            for wrong in ({"passed": False}, {"schema": "x"}, {"candidate": "hex:" + "1" * 64})
            for told in (wrong, {"practice": wrong})
        ),
        *(
            ({"receipts": _cp3(repo, kit, practice={"pilot": one})["receipts"]}, "holds no practice set")
            for one in (None, {"passed": False})
        ),
    ]
    loaded = _load(repo, kit)
    qualify.check_opening(loaded, good)
    for told in (None, ["unrelated"], [qualify.DATES_LIMIT[:-1]]):  # said alike in both, and not what the operator asked for
        contract = {**loaded.contract, "limits": told} if told else {k: v for k, v in loaded.contract.items() if k != "limits"}
        with pytest.raises(ev2.Refused, match="supplied dates"):
            qualify.check_opening(dataclasses.replace(loaded, contract=contract), {**good, "limits": told})
    passed = receipt("suite", verdict="PASS", judged={}, evidence=_suite_run(kit, False))
    qualify.check_opening(loaded, {**good, **passed})
    for change, reason in cases:
        with pytest.raises(ev2.Refused, match=reason):
            qualify.check_opening(loaded, {**good, **change})
    with pytest.raises(ev2.Refused, match="custodian"):  # the opening itself reads these conditions
        _qualify(repo, kit, {**good, "custodian": other}, tmp_path / "other.json", monkeypatch)
    with monkeypatch.context() as patch, pytest.raises(ev2.Refused, match="preflight does not pass"):
        patch.setattr(qualify, "RUNTIME_FLOOR", 24)
        _qualify(repo, kit, good, tmp_path / "floor.json", monkeypatch)
    assert not _spent(kit)
    (kit.parent / "fresh" / "gold.json").rename(tmp_path / "moved.json")
    with pytest.raises(ev2.Refused, match="the key: missing"):
        _qualify(repo, kit, good, tmp_path / "key.json", monkeypatch)
    assert [file.name for file in (tmp_path / "moved.json", *(kit.parent / "fresh").iterdir())] == ["moved.json"]


def test_the_preflight_points_a_path_and_a_conflict_into_their_own_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Rehearsed on the practice kit: a value-free answer needs the reference that only an author would write."""
    monkeypatch.setattr(qualify, "ROSTER", {"4": 1, "6": 1})
    monkeypatch.setattr(qualify, "RUNTIME_FLOOR", 1)
    loaded, forms = _world6(tmp_path)
    ask = {f"{half}.key": forms["c6"][half]["key"] for half in ("managed", "unmanaged")}
    questions = {name: {key: forms[name][key] for key in qualify.QUESTION_KEYS} for name in ("c4", "c6")}
    questions["c6"] = {**questions["c6"], "inputs": {**questions["c4"]["inputs"], "ask": ask}}
    report = qualify.preflight(dataclasses.replace(loaded, questions=questions))
    assert report["questions"] == {"c4": "PASS", "c6": "PASS"} and report["reached"]["6"] is True
    assert set(report["controls"].values()) == {"PASS"}


def _reordered(answers: dict[str, Any], a: int, b: int) -> dict[str, Any]:
    """The same graph, and the paths in it, by an author who lists two components the other way round."""
    swap = {a: b, b: a}

    def at(value: Any) -> Any:
        return [at(one) for one in value] if isinstance(value, list) else swap.get(value, value) if type(value) is int else value

    graph, paths = dict(answers["graph"]), dict(answers["path"]["paths"])
    names = list(graph["coordinates"])
    names[a], names[b] = names[b], names[a]
    graph |= {"coordinates": names, "edges": sorted(at(graph["edges"]))}
    graph |= {"runtime_scope_on_compile_edges": sorted(at(graph["runtime_scope_on_compile_edges"]))}
    return {**answers, "graph": graph, "path": {**answers["path"], "paths": {key: at(value) for key, value in paths.items()}}}


def test_two_authors_answers_settle_to_a_key_that_a_right_product_passes(tmp_path: Path) -> None:
    """The scorer's own reading and the Maven run, nothing left out: a graph listed in another order is one graph to the scorer, but the
    path question's indexes stand in the product's."""
    loaded, _form8 = _native(tmp_path)
    inputs = {"corpus_root": ROOT}
    questions = {
        "graph": {"mirrors": "4", "conventions_sha256": BOUND["4"], "inputs": inputs},
        "path": {"mirrors": "5", "conventions_sha256": BOUND["5"], "inputs": {**inputs, "ask": {"paths.multiple_path_target": DEP_A}}},
    }
    loaded = dataclasses.replace(loaded, questions=questions)
    full, states = qualify._records(loaded)
    assert states == {"graph": "PASS", "path": "PASS"}  # the reference that the preflight puts in is the right one
    loaded = dataclasses.replace(loaded, roots={ROOT: _pom(ROOT, (DEP_A, DEP_B))})
    right = {name: {key: value for key, value in form.items() if key not in qualify.QUESTION_KEYS} for name, form in full.items()}
    with pytest.MonkeyPatch.context() as patch:  # a right answer that the product does not print whole is no question
        patch.setattr(settling, "MAX_PATHS", len(right["path"]["paths"]["all_for_target"]) - 1)
        assert settling.settle(loaded, right, right, {})[1]["questions"] == {"graph": "same", "path": "dropped: paths"}
    other = _reordered(right, 1, 2)
    assert settling._differs("4", right["graph"], other["graph"]) == set()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(qualify, "reached", lambda forms: {})
        for a, b in ((right, right), (right, other), (other, right)):
            key, report = settling.settle(loaded, a, b, {})
            assert report["whole"] and key == right
        _key, report = settling.settle(loaded, other, other, {})
    assert not report["whole"] and report["questions"]["graph"].startswith("dropped: coordinates, edges")


def test_no_author_writes_whether_the_native_run_agrees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The authors do not see the run: the settling fills the word in, and only beside a graph that the asked run bears out."""
    loaded, form8 = _native(tmp_path)
    report = next(iter(loaded.native))
    inputs = {**form8["inputs"], "ask": {"inputs.native": report}}
    questions = {
        "graph": {"mirrors": "4", "conventions_sha256": BOUND["4"], "inputs": {"corpus_root": ROOT}},
        "native": {"mirrors": "8", "conventions_sha256": BOUND["8"], "inputs": inputs},
    }
    loaded = dataclasses.replace(loaded, questions=questions)
    full, _states = qualify._records(loaded)
    loaded = dataclasses.replace(loaded, roots={ROOT: _pom(ROOT, (DEP_A, DEP_B))})
    right = {name: {key: value for key, value in form.items() if key not in qualify.QUESTION_KEYS} for name, form in full.items()}
    assert right["native"].pop("actual_native_comparison") == ev2.NATIVE_SUPPORTED
    monkeypatch.setattr(qualify, "reached", lambda forms: {})
    said = {**right, "native": {**right["native"], "actual_native_comparison": "not supported"}}
    for a, b in ((right, right), (right, said), (said, said)):
        key, settled = settling.settle(loaded, a, b, {})
        assert settled["whole"] and key["native"] == {**right["native"], "actual_native_comparison": ev2.NATIVE_SUPPORTED}
    short = {**right, "graph": {**right["graph"], "edges": right["graph"]["edges"][1:]}}
    dropped = "dropped: actual_native_comparison"
    assert settling.settle(loaded, short, short, {})[1]["questions"]["native"] == dropped
    with_none = dataclasses.replace(loaded, roots={})  # only a verified workspace of the capture says what the run should have read
    assert settling.settle(with_none, right, right, {})[1]["questions"]["native"] == dropped
    elsewhere = {**loaded.native[report], "files": {"pom.xml": "0" * 64}}  # the same graph, of another descriptor
    assert settling.settle(dataclasses.replace(loaded, native={report: elsewhere}), right, right, {})[1]["questions"]["native"] == dropped
    other = {**questions["native"], "inputs": {**inputs, "ask": {"inputs.native": "another"}}}
    for change in ({"questions": {**questions, "native": other}}, {"native": {}}):
        assert settling.settle(dataclasses.replace(loaded, **change), right, right, {})[1]["questions"]["native"] == dropped


def test_a_conflicts_paths_stand_in_the_graph_beside_it(tmp_path: Path) -> None:
    loaded, forms = _world6(tmp_path)
    answers = {name: {k: v for k, v in forms[name].items() if k not in qualify.QUESTION_KEYS} for name in ("c4", "c6")}
    loaded = dataclasses.replace(loaded, questions=forms)
    pinned = settling._pinned(loaded)
    assert settling.refuted(loaded, "c6", answers, pinned) == set()
    # each wrong in one way: it ends elsewhere, does not start at the root, or takes a link that the graph has not
    cases = (("managed", "representative_paths", ([[0, 2]], [[1]], [[0, 2, 1]])), ("unmanaged", "prefixes", ([[0, 1]], [[2]], [[0, 1, 2]])))
    for half, field, paths in cases:
        for wrong in (*paths, [[0, 99]], None):
            one = {**answers["c6"], half: {**answers["c6"][half], field: wrong}}
            assert settling.refuted(loaded, "c6", {**answers, "c6": one}, pinned) == {half}, (half, wrong)
        one = {**answers["c6"], half: {**answers["c6"][half], "coordinates_ref": "cases.other.coordinates"}}
        assert settling.refuted(loaded, "c6", {**answers, "c6": one}, pinned) == {half}


def test_the_words_that_a_kind_must_reach_are_read_as_the_scorer_reads_them() -> None:
    forms = json.loads(Path("tests/fixtures/plan12_memory_m5a2/pilot-forms.json").read_bytes())["forms"]
    before = qualify.reached(forms)
    assert before["1"] and before["2"] and before["7"] and before["impact"] and before["grounding"]
    said = json.loads(json.dumps(forms).replace('"no match"', '"no-match"').replace('"recommended"', '"Recommended"'))
    assert qualify.reached(said) == before
    known = {name: {**form, "inputs": {**form["inputs"], "unknown_starter": ""}} for name, form in forms.items()}
    assert not qualify.reached(known)["2"]
    unused = {name: {**form, "outcome": "no_use"} if form.get("outcome") == "uses" else form for name, form in forms.items()}
    assert not qualify.reached(unused)["impact"]


def test_only_a_recorded_product_fault_excuses_a_question_without_an_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _manifest, _answers = _held_out(tmp_path, monkeypatch)
    loaded, real = _load(repo, kit), ev2.project_form

    def project(world: Any, form: Any, forms: Any) -> Any:
        if form["mirrors"] == "8":
            raise ev2.Unprojected("x:secret:1")  # its words can hold a value: a report has the line alone
        return real(world, form, forms)

    line = project.__code__.co_firstlineno + 2
    monkeypatch.setattr(ev2, "project_form", project)
    report = qualify.preflight(loaded)
    assert report["passed"] is False and report["questions"] == {
        "graph": "PASS",
        "readers": f"unprojected: Unprojected at {Path(__file__).name}:{line}",
    }
    assert qualify.preflight(loaded, {"readers": ""})["passed"] is False
    assert qualify.preflight(loaded, {"readers": "#1"})["passed"] is True


def test_the_questions_are_the_roster_asked_in_full_and_hold_no_answer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _manifest, _answers = _held_out(tmp_path, monkeypatch)
    loaded = _load(repo, kit)
    qualify.check_questions(loaded)
    held = dict(loaded.questions or {})
    graph, readers = held["graph"], held["readers"]
    unasked = {key: value for key, value in readers["inputs"].items() if key != "ask"}
    cases: list[tuple[dict[str, Any], str]] = [
        ({"more": graph}, "roster"),
        ({"graph": {**graph, "coordinates": []}}, "graph: not a question alone"),
        ({"readers": {**readers, "inputs": unasked}}, "readers: does not say what to ask"),
        ({"graph": {**graph, "inputs": {**graph["inputs"], "ask": {}}}}, "graph: does not say what to ask"),
        *(
            ({"uv": _form("uv-inventory", inputs={"ask": {"module": ".", "target": {"groups": groups}}})}, "uv: a target that is not")
            for groups in (["docs", "dev"], ["dev", "dev"], ["Dev_Test"])
        ),
        ({"readers": {**readers, "inputs": {**readers["inputs"], "ask": {"x": 1}}}}, "readers: the question does not say"),
        ({"readers": {**readers, "inputs": {**readers["inputs"], "controls": ["gone"]}}}, "no pinned control gone"),
        ({"graph": {**graph, "inputs": {"corpus_root": "a:b:1"}}}, "no captured workspace"),
        ({"graph": {**graph, "conventions_sha256": BOUND["8"]}}, "other conventions"),
        (
            {"path": _form("5", inputs={"controls": ["static-8"], "ask": {"paths.multiple_path_target": DEP_A}})},
            "path: no question for the graph",
        ),
    ]
    for change, reason in cases:
        with pytest.raises(ev2.Refused, match=reason):
            qualify.check_questions(dataclasses.replace(loaded, questions={**held, **change}))
    row = {**loaded.index["exchanges"][0], "url": "https://start.spring.io/", "started_utc": "2027-01-01T00:00:00.000Z"}
    late = {**loaded.index, "exchanges": [*loaded.index["exchanges"], row]}
    with pytest.raises(ev2.Refused, match="it can change"):
        qualify.check_questions(dataclasses.replace(loaded, index=late))


def test_what_each_kind_must_reach_is_read_from_the_records() -> None:
    """The practice authors' own answers reach everything; each word is lost when its records are."""
    forms = json.loads(Path("tests/fixtures/plan12_memory_m5a2/pilot-forms.json").read_bytes())["forms"]
    assert set(qualify.reached(forms).values()) == {True}
    for kind in ev2.PILOT_KINDS:
        assert qualify.reached({name: form for name, form in forms.items() if form["mirrors"] != kind})[kind] is False
    assert sum(qualify.ROSTER.values()) == 17 and set(qualify.ROSTER) == set(ev2.PILOT_KINDS)
