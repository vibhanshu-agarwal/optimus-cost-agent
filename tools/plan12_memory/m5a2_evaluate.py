"""Plan 12.18 Task 9 (M5a-2) successor evaluator, selected explicitly:

    python -m tools.plan12_memory.m5a2_evaluate --manifest tests/fixtures/plan12_memory_m5a2/<manifest>.json
        --phase {rehearsal,qualification} --contract <case contract> --kit <fresh kit> --output <fresh path>

M5a-1's evaluator (`m5a_evaluate`), its manifest, heads, codec and waiver scorer stay unchanged as history; nothing here
imports a waiver or M5a-1's scorer. Slice 1a (Fable 5.2 design review, round 158): every pinned file is read once,
checked against its pin and kept as verified bytes, so no later step reads a path; every custody result is collected
before one refusal, which leaves a non-scoring record.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final

from tools.plan12_memory import m5a_evaluate as m5a1
from tools.plan12_memory.m5a_evaluate import Refused, canonical, sha256, strict_json, write_canonical

MANIFEST_SCHEMA: Final = "plan12-memory-m5a2.evaluation-manifest.v1"
CONTRACT_SCHEMA: Final = "plan12-memory-m5a2.case-contract.v1"
REFUSAL_SCHEMA: Final = "plan12-memory-m5a2.refusal.v1"
REHEARSAL_SCHEMA: Final = "plan12-memory-m5a2.rehearsal.v1"
INDEX_SCHEMA: Final = "plan12-memory-m5a.corpus-index.v1"  # the corpus index format, not a pin: the fresh corpus reuses it
MANIFEST_HOME: Final = PurePosixPath("tests/fixtures/plan12_memory_m5a2")
CODEC_PATH: Final = "tools/plan12_memory/m5a2_codec.py"

# Closed key sets (Fable finding 7): anything else refuses, at every level the loader reads.
MANIFEST_REQUIRED: Final = frozenset({"schema", "codec", "contract", "corpus_index", "frontier_witness", "support", "controls"})
MANIFEST_OPTIONAL: Final = frozenset({"pilot", "gold", "native_reports"})
CONTRACT_REQUIRED: Final = frozenset({"schema", "corpus_index_sha256", "operation_table"})
CONTRACT_OPTIONAL: Final = frozenset({"gold_sha256", "conventions", "cases"})
REPO_ENTRY: Final = frozenset({"path", "sha256"})
KIT_ENTRY: Final = frozenset({"kit_path", "sha256"})

# Historical pins (Fable finding 7, kept as a second check beside the closed sets): neither M5a-1 gold, its re-seal path,
# its manifest or twin schema.
M5A1_RESEALED_GOLD: Final = "hex:e33492c5e49e3ffbe4f0c7d89eef0ed56b408dc889c315ac33800bec8d376083"  # ADR-059, spent at the opening
HISTORICAL_DIGESTS: Final = frozenset({M5A1_RESEALED_GOLD, *m5a1.RETIRED_GOLD})
HISTORICAL_STRINGS: Final = frozenset({m5a1.MANIFEST_SCHEMA, m5a1.TWIN_SCHEMA, m5a1.GOLD_KIT_PATH, *HISTORICAL_DIGESTS})

CASES: Final = ("1", "2", "3", "4", "5", "6", "7", "8")
HELD: Final = {
    "3": "HELD: Task 8 (the release-note route)",
}
PENDING_SLICES: Final = (
    "1b: sessions over verified bytes, with a miss count",
    "1c: the basis gate",
    "1d: the successor codec and a scorer that takes the rule table",
)


@dataclass(frozen=True)
class Verified:
    """Every input the run may use, read once and checked against its pin. Nothing after `load` reads a kit or fixture path."""

    repository: Path
    kit: Path
    manifest: Mapping[str, Any]
    manifest_sha256: str
    contract: Mapping[str, Any]
    index: Mapping[str, Any]
    witness: Mapping[str, Any]
    support: bytes
    controls: Mapping[str, Mapping[str, Any]]
    control_bytes: Mapping[str, bytes]
    bodies: Mapping[str, bytes]  # body digest -> bytes, each checked against the pinned index
    custody: Mapping[str, str]


def _head_blob(repository: Path, path: str) -> bytes:
    """The bytes HEAD tracks at `path` (raises when HEAD has none)."""
    return subprocess.run(["git", "-C", str(repository), "cat-file", "blob", f"HEAD:{path}"], capture_output=True, check=True).stdout


def _codec_blob(repository: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), "rev-parse", f"HEAD:{CODEC_PATH}"], capture_output=True, text=True, check=True
    ).stdout.strip()


def _keys(value: Any, where: str = "$") -> Iterator[tuple[str, str]]:
    """Every (location, key) in a JSON value, recursively."""
    if isinstance(value, dict):
        for key, child in value.items():
            yield where, str(key)
            yield from _keys(child, f"{where}.{key}")
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from _keys(child, f"{where}[{i}]")


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key)
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
    elif isinstance(value, str):
        yield value


def _no_history(value: Any, label: str) -> None:
    """No waiver at any depth, and no M5a-1 pin anywhere (Fable findings 5 and 7)."""
    for where, key in _keys(value):
        if "waive" in key.lower():
            raise Refused(f"{label} names a waiver at {where}.{key}: the successor has none")
    found = sorted(HISTORICAL_STRINGS & set(_strings(value)))
    if found:
        raise Refused(f"{label} names a historical M5a-1 pin: {found}")


def _relative(text: object) -> PurePosixPath | None:
    """A relative POSIX path with no `..` part, or None."""
    if not isinstance(text, str) or not text:
        return None
    path = PurePosixPath(text)
    return None if path.is_absolute() or ".." in path.parts or "\\" in text or ":" in text else path


def _manifest_shape(manifest: Any) -> None:
    if not isinstance(manifest, dict) or manifest.get("schema") != MANIFEST_SCHEMA:
        raise Refused(f"the manifest schema is not {MANIFEST_SCHEMA}")
    keys = set(manifest)
    if not MANIFEST_REQUIRED <= keys <= MANIFEST_REQUIRED | MANIFEST_OPTIONAL:
        raise Refused(f"manifest keys {sorted(keys)} are not the closed set")
    _no_history(manifest, "the manifest")
    for name in ("contract", "corpus_index", "frontier_witness", "support", "pilot"):
        if name in manifest and (set(manifest[name]) != REPO_ENTRY or _relative(manifest[name]["path"]) is None):
            raise Refused(f"manifest {name} is not a repository pin {sorted(REPO_ENTRY)}")
    controls = manifest["controls"]
    if not isinstance(controls, dict) or any(set(entry) != KIT_ENTRY for entry in controls.values()):
        raise Refused(f"manifest controls are not kit pins {sorted(KIT_ENTRY)}")
    if manifest.get("native_reports"):
        raise Refused("manifest native_reports: no native report is admissible before Task 7's recipes exist")
    if "gold" in manifest:
        gold = manifest["gold"]
        path = _relative(gold.get("kit_path")) if isinstance(gold, dict) else None
        if set(gold) != KIT_ENTRY or path is None or path.parts[0] in ("reseal", "seal") or str(path) == m5a1.GOLD_KIT_PATH:
            raise Refused("manifest gold must be a fresh kit-relative pin outside reseal/ and seal/")


def _contract_shape(contract: Any, manifest: Mapping[str, Any]) -> None:
    if not isinstance(contract, dict) or contract.get("schema") != CONTRACT_SCHEMA:
        raise Refused(f"the case contract schema is not {CONTRACT_SCHEMA}")
    keys = set(contract)
    if not CONTRACT_REQUIRED <= keys <= CONTRACT_REQUIRED | CONTRACT_OPTIONAL:
        raise Refused(f"case contract keys {sorted(keys)} are not the closed set")
    _no_history(contract, "the case contract")
    if contract["corpus_index_sha256"] != manifest["corpus_index"]["sha256"]:
        raise Refused("the case contract pins another corpus index than the manifest")
    if contract.get("gold_sha256") != manifest.get("gold", {}).get("sha256"):
        raise Refused("the case contract's gold_sha256 is not the manifest's gold digest")


def _read(path: Path, pin: str, label: str, custody: dict[str, str]) -> bytes | None:
    try:
        data = path.read_bytes()
    except OSError:
        custody[label] = "missing"
        return None
    if sha256(data) != pin:
        custody[label] = "substituted"
        return None
    custody[label] = "PASS"
    return data


def _json(data: bytes | None, label: str, custody: dict[str, str]) -> Any:
    if data is None:
        return None
    try:
        return strict_json(data)
    except ValueError:
        custody[label] = "malformed: not strict JSON"
        return None


def _bodies(index: Mapping[str, Any] | None, kit: Path, custody: dict[str, str]) -> dict[str, bytes]:
    """Every indexed body, read once from the kit and checked against the pinned index (never the kit's own index)."""
    if index is None:
        custody["corpus_bodies"] = "UNRUN: no verified index"
        return {}
    if index.get("schema") != INDEX_SCHEMA or not isinstance(index.get("exchanges"), list):
        custody["corpus_bodies"] = f"malformed: not {INDEX_SCHEMA}"
        return {}
    bodies: dict[str, bytes] = {}
    faults: list[str] = []
    for row in index["exchanges"]:
        path = _relative(row.get("body_path")) if isinstance(row, dict) else None
        if not isinstance(row, dict) or not isinstance(row.get("body_sha256"), str):
            faults.append("malformed row")
            continue
        if row.get("body_path") is None:
            continue
        if path is None:
            faults.append("body path outside the kit")
            continue
        try:
            data = (kit / path).read_bytes()
        except OSError:
            faults.append(f"missing {path}")
            continue
        if sha256(data) != row["body_sha256"]:
            faults.append(f"substituted {path}")
            continue
        bodies[row["body_sha256"]] = data
    custody["corpus_bodies"] = "PASS" if not faults else f"substituted or missing: {len(faults)}"
    return bodies


def _refuse(custody: Mapping[str, str], manifest_sha256: str | None, output: Path | None) -> None:
    """One refusal naming every non-PASS custody result, after a non-scoring record of the whole map (Fable finding 8)."""
    failing = {label: state for label, state in sorted(custody.items()) if state != "PASS"}
    if not failing:
        return
    if output is not None and not output.exists():
        write_canonical(
            output,
            {"schema": REFUSAL_SCHEMA, "scored": False, "manifest_sha256": manifest_sha256, "custody": dict(sorted(custody.items()))},
        )
    raise Refused("custody: " + json.dumps(failing, sort_keys=True))


def load(manifest_path: Path, contract_path: Path, kit: Path, repository: Path, *, output: Path | None = None) -> Verified:
    rel = _relative(manifest_path.as_posix())
    if rel is None or rel.parent != MANIFEST_HOME or rel.suffix != ".json":
        raise Refused(f"{manifest_path} is not a successor manifest path under {MANIFEST_HOME}")
    raw = (repository / rel).read_bytes()
    try:
        tracked = _head_blob(repository, str(rel))
    except subprocess.CalledProcessError:
        tracked = None
    if tracked != raw:
        raise Refused(f"{rel} is not the tracked bytes at HEAD: a manifest is anchored to its blob (Fable finding 6)")
    try:
        manifest = strict_json(raw)
    except ValueError as error:
        raise Refused(f"{rel} is not strict JSON") from error
    _manifest_shape(manifest)
    if _relative(contract_path.as_posix()) != _relative(manifest["contract"]["path"]):
        raise Refused("--contract is not the case contract the manifest pins")
    custody: dict[str, str] = {}
    pinned = {
        name: _read(repository / manifest[name]["path"], manifest[name]["sha256"], name, custody)
        for name in ("contract", "corpus_index", "frontier_witness", "support")
    }
    contract = _json(pinned["contract"], "contract", custody)
    index = _json(pinned["corpus_index"], "corpus_index", custody)
    witness = _json(pinned["frontier_witness"], "frontier_witness", custody)
    control_bytes: dict[str, bytes] = {}
    controls: dict[str, Mapping[str, Any]] = {}
    for name, entry in sorted(manifest["controls"].items()):
        label = f"control {name}"
        path = _relative(entry["kit_path"])
        data = None if path is None else _read(kit.parent / path, entry["sha256"], label, custody)
        if path is None:
            custody[label] = "malformed: not a kit-relative path"
        parsed = _json(data, label, custody)
        if data is not None and parsed is not None:
            control_bytes[name], controls[name] = data, parsed
    custody["codec"] = "PASS" if f"git:{_codec_blob(repository)}" == manifest["codec"] else "substituted"
    bodies = _bodies(index, kit, custody)
    manifest_sha256 = sha256(raw)
    _refuse(custody, manifest_sha256, output)
    _contract_shape(contract, manifest)
    assert pinned["support"] is not None and index is not None and witness is not None  # every custody result passed
    return Verified(
        repository, kit, manifest, manifest_sha256, contract, index, witness, pinned["support"], controls, control_bytes, bodies, custody
    )


def rehearsal(loaded: Verified) -> dict[str, Any]:
    """Slice 1a: custody only. Every case stays unscored until the slices that score it land, so the rehearsal fails."""
    cases = {case: HELD.get(case, "UNRUN: " + PENDING_SLICES[0]) for case in CASES}
    return {
        "schema": REHEARSAL_SCHEMA,
        "manifest_sha256": loaded.manifest_sha256,
        "custody": dict(sorted(loaded.custody.items())),
        "cases": cases,
        "pending_slices": list(PENDING_SLICES),
        "gold_opened": False,
        "passed": False,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="m5a2_evaluate", description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--phase", choices=("rehearsal", "qualification"), required=True)
    parser.add_argument("--contract", type=Path, required=True)
    parser.add_argument("--kit", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise Refused(f"{args.output} exists: every run writes a fresh record")
    if args.phase == "qualification":
        raise Refused("the qualification phase lands in CP3 with cp3.json (Plan 12.18 Task 11); nothing is opened here")
    loaded = load(args.manifest, args.contract, args.kit, Path.cwd(), output=args.output)
    report = rehearsal(loaded)
    write_canonical(args.output, report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())


__all__ = ["Refused", "Verified", "canonical", "load", "main", "rehearsal"]
