"""Plan 12.18 Task 9: the M5a successor evaluator. Slice 1a: verified loading, the manifest anchor and refusals
(Fable 5.2 design review of round 158, findings 1, 6, 7 and 8)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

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


def _world(tmp: Path, **change: Any) -> tuple[Path, Path, dict[str, Any]]:
    """A repository with a successor manifest pinning a one-exchange corpus, and the kit holding its body and one control.
    ``change`` replaces top-level manifest keys (None deletes one); the manifest is written last."""
    repo, kit = tmp / "repo", tmp / "kit"
    body = _write(kit / "bodies" / "b", BODY)
    index = {
        "schema": ev2.INDEX_SCHEMA,
        "exchanges": [
            {
                "method": "GET",
                "url": "https://repo1.maven.org/maven2/org/x/a/1/a-1.pom",
                "status": 200,
                "started_utc": "2026-12-11T10:00:00Z",
                "body_sha256": body["sha256"],
                "body_path": "bodies/b",
            }
        ],
        "workspace_roots": {},
    }
    index_bytes = ev1.canonical(index)
    contract = {"schema": ev2.CONTRACT_SCHEMA, "corpus_index_sha256": _hex(index_bytes), "operation_table": {}}
    control = {"schema": ev1.CONTROL_SCHEMA, "kind": "transport", "name": "osv-a", "payload": []}
    manifest: dict[str, Any] = {
        "schema": ev2.MANIFEST_SCHEMA,
        "codec": "git:" + "c" * 40,
        "contract": {"path": "fixtures/contract.json", **_write(repo / "fixtures" / "contract.json", ev1.canonical(contract))},
        "corpus_index": {"path": "fixtures/index.json", **_write(repo / "fixtures" / "index.json", index_bytes)},
        "frontier_witness": {"path": "fixtures/witness.json", **_write(repo / "fixtures" / "witness.json", ev1.canonical({"cases": {}}))},
        "support": {"path": "fixtures/support.json", **_write(repo / "fixtures" / "support.json", b'{"rows": []}\n')},
        "controls": {"osv-a": {"kit_path": "kit/controls/osv-a.json", **_write(kit / "controls" / "osv-a.json", ev1.canonical(control))}},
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
    assert loaded.bodies == {_hex(BODY): BODY}
    assert loaded.controls["osv-a"]["name"] == "osv-a" and loaded.manifest_sha256 == _hex((repo / MANIFEST).read_bytes())


def test_a_substituted_kit_index_with_matching_bodies_is_never_served(tmp_path: Path) -> None:
    """Fable finding 1: the kit's own index is never read; bodies are checked against the manifest-pinned index, so a kit
    that swaps both its index and a body consistently is refused."""
    repo, kit, _ = _world(tmp_path)
    forged = b"<project><groupId>org.evil</groupId></project>"
    (kit / "bodies" / "b").write_bytes(forged)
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
