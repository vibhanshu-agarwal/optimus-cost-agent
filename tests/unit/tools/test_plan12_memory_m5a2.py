"""Plan 12.18 Task 9: the M5a successor evaluator. Slice 1a: verified loading, the manifest anchor and refusals
(Fable 5.2 design review of round 158, findings 1, 6, 7 and 8)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from context_engine.dependency_evidence import SUPPORT_SCHEMA
from tools.plan12_memory import m5a2_evaluate as ev2
from tools.plan12_memory import m5a_evaluate as ev1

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
        "operation_table": {},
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
        ({"native_reports": {"r": {"path": "x", "sha256": "hex:" + "0" * 64}}}, "native"),
    ],
)
def test_a_historical_waiver_or_reseal_pin_and_any_open_key_refuse(tmp_path: Path, change: dict[str, Any], reason: str) -> None:
    """Fable findings 5 and 7: closed key sets, checked recursively; a gold pin inside the fresh kit only; neither M5a-1 gold;
    no waiver anywhere; no native report before Task 7's recipes exist."""
    repo, kit, _ = _world(tmp_path, **change)
    with pytest.raises(ev2.Refused, match=reason):
        _load(repo, kit)


def _recontract(repo: Path, manifest: dict[str, Any], **change: Any) -> None:
    """Rewrite the case contract with `change` and re-pin it, so only the contract's content differs."""
    contract = json.loads((repo / "fixtures" / "contract.json").read_bytes())
    contract.update(change)
    manifest["contract"] = {"path": "fixtures/contract.json", **_write(repo / "fixtures" / "contract.json", ev1.canonical(contract))}
    _write(repo / MANIFEST, ev1.canonical(manifest))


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
    "kit_path", ["reseal/other/gold.json", "seal/gold.json", "../elsewhere/gold.json", "/abs/gold.json", "a\\gold.json"]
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


def test_the_cli_refuses_to_qualify_and_reports_held_cases(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, kit, _ = _world(tmp_path)
    monkeypatch.chdir(repo)
    args = ["--manifest", MANIFEST, "--contract", "fixtures/contract.json", "--kit", str(kit)]
    with pytest.raises(ev2.Refused, match="CP3"):
        ev2.main([*args, "--phase", "qualification", "--output", str(tmp_path / "q.json")])
    assert ev2.main([*args, "--phase", "rehearsal", "--output", str(tmp_path / "r.json")]) == 1  # slices still to come
    report = json.loads((tmp_path / "r.json").read_bytes())
    assert report["gold_opened"] is False and report["cases"]["3"] == "HELD: Task 8 (the release-note route)"
    with pytest.raises(ev2.Refused, match="exists"):
        ev2.main([*args, "--phase", "rehearsal", "--output", str(tmp_path / "r.json")])


_REAL_HEAD_BLOB = ev2._head_blob


def test_the_real_anchor_reads_the_head_blob_not_the_working_file(tmp_path: Path) -> None:
    """The other tests stub `_head_blob`; this one runs it on a real repository, so an edited, uncommitted manifest refuses."""
    import subprocess

    repo, _kit, _ = _world(tmp_path)
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    subprocess.run([*git, "add", MANIFEST], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-q", "--no-verify", "-m", "m"], check=True, capture_output=True)
    assert _REAL_HEAD_BLOB(repo, MANIFEST) == (repo / MANIFEST).read_bytes()
    (repo / MANIFEST).write_bytes(b"{}\n")
    assert _REAL_HEAD_BLOB(repo, MANIFEST) != (repo / MANIFEST).read_bytes()
    with pytest.raises(subprocess.CalledProcessError):
        _REAL_HEAD_BLOB(repo, "fixtures/contract.json")  # untracked: no HEAD blob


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
