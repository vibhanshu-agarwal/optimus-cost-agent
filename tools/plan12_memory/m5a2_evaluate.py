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
import contextlib
import copy
import dataclasses
import functools
import hashlib
import importlib.util
import io
import itertools
import json
import re
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Final

from context_engine.dependency_evidence import BOOT_GROUP
from tools.plan12_memory import m5a2_codec as codec2
from tools.plan12_memory import m5a_evaluate as m5a1
from tools.plan12_memory.m5a_evaluate import Refused, Unprojected, canonical, sha256, strict_json, write_canonical
from tools.plan12_memory.m5a_shape import conforms

MANIFEST_SCHEMA: Final = "plan12-memory-m5a2.evaluation-manifest.v1"
CONTRACT_SCHEMA: Final = "plan12-memory-m5a2.case-contract.v1"
REFUSAL_SCHEMA: Final = "plan12-memory-m5a2.refusal.v1"
REHEARSAL_SCHEMA: Final = "plan12-memory-m5a2.rehearsal.v1"
PILOT_SCHEMA: Final = "plan12-memory-m5a2.pilot-forms.v1"
FORM_SCHEMAS: Final = {"pilot": PILOT_SCHEMA, "questions": "plan12-memory-m5a2.questions.v1"}
NATIVE_SCHEMA: Final = "plan12-memory-m5a2.native-report.v1"
INDEX_SCHEMA: Final = "plan12-memory-m5a.corpus-index.v1"  # the corpus index format, not a pin: the fresh corpus reuses it
ADVICE_ASKS: Final = (
    "https://repo1.maven.org/maven2/org/springframework/cloud/spring-cloud-dependencies/",
    "https://start.spring.io/",
)
_RELEASED: Final = re.compile(r"^https://repo1\.maven\.org/maven2/(?!.*-SNAPSHOT).+\.pom(?:\.sha1)?$")  # Central never changes one
PYPI_PAGES: Final = "https://pypi.org/pypi/"
MANIFEST_HOME: Final = PurePosixPath("tests/fixtures/plan12_memory_m5a2")
CODEC_PATH: Final = "tools/plan12_memory/m5a2_codec.py"

# Closed key sets (Fable finding 7): anything else refuses, at every level the loader reads.
MANIFEST_REQUIRED: Final = frozenset({"schema", "codec", "contract", "corpus_index", "frontier_witness", "support", "controls"})
MANIFEST_OPTIONAL: Final = frozenset({"pilot", "gold", "native_reports", "questions"})
CONTRACT_REQUIRED: Final = frozenset(
    {"schema", "corpus_index_sha256", "operation_table", "conventions", "evaluation_date_utc", "cutoff_utc"}
)
CONTRACT_OPTIONAL: Final = frozenset({"gold_sha256", "cases", "limits"})  # limits: what the held-out set cannot show
REPO_ENTRY: Final = frozenset({"path", "sha256"})
KIT_ENTRY: Final = frozenset({"kit_path", "sha256"})

# Historical pins (Fable finding 7, kept as a second check beside the closed sets): neither M5a-1 gold, its re-seal path,
# its manifest or twin schema.
M5A1_RESEALED_GOLD: Final = "hex:e33492c5e49e3ffbe4f0c7d89eef0ed56b408dc889c315ac33800bec8d376083"  # ADR-059, spent at the opening
HISTORICAL_DIGESTS: Final = frozenset({M5A1_RESEALED_GOLD, *m5a1.RETIRED_GOLD})
HISTORICAL_STRINGS: Final = frozenset({m5a1.MANIFEST_SCHEMA, m5a1.TWIN_SCHEMA, m5a1.GOLD_KIT_PATH, *HISTORICAL_DIGESTS})

CASES: Final = ("1", "2", "3", "4", "5", "6", "7", "8", "gradle-inventory", "uv-inventory")
PILOT_KINDS: Final = (  # each needs a passing form
    *(*CASES, "support", "impact", "grounding", "operations"),
)
NATIVE_KEYS: Final = {  # one independent native run, projected by whoever ran it
    "schema": str,
    "workspace": dict,  # a graph form's own `inputs`: {"corpus_root": ...} or {"controls": [...]}
    "recipe": str,  # NATIVE_RECIPE, the product's words for the same check
    "files": dict,  # every file the run had: path -> sha256
    "root": str,
    "nodes": list,  # [group:artifact:version, scope], the root left out
    "edges": list,  # [group:artifact:version, group:artifact:version], as the plain tree prints them
    # [requester, selected component, the scope printed] for every line of the verbose tree that the plain tree does not print, or prints
    # with another scope: it prints a component once, under its widest scope. Never from this product, and never by following a component
    # again on another path: Maven reads it once, where its tree keeps it (ADR-060's two readings; round 176's first report took the other).
    "unprinted": list,
    # [requester, component, the scope the requester's own model gives it] for every printed edge the two trees leave open (`_open_edges`),
    # from the POMs the run used: Maven prints a component under its widest scope, not under the one its nearest requester asks for.
    "requested": list,
    "tool": str,
    "executor": str,
    "observed_utc": str,
}
NATIVE_SUPPORTED: Final = "supported"
NATIVE_RECIPE: Final = "maven-tree module=."
FORM_KEYS: Final = frozenset({"conventions_sha256", *m5a1.ADDED_TWIN_KEYS})  # a form's own keys: outside its shape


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
    roots: Mapping[str, bytes] = field(default_factory=dict)  # workspace root name -> descriptor bytes, by the index's digest
    native: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)  # the independent native runs by name
    pilot: Mapping[str, Mapping[str, Any]] | None = None  # the independent author's forms by name, when the manifest pins them
    questions: Mapping[str, Mapping[str, Any]] | None = None  # the held-out questions by name, never an answer


def _head_blob(repository: Path, path: str) -> bytes:
    """The bytes HEAD tracks at `path` (raises when HEAD has none)."""
    return subprocess.run(["git", "-C", str(repository), "cat-file", "blob", f"HEAD:{path}"], capture_output=True, check=True).stdout


def _changed_files(repository: Path, bound: Sequence[str] = ("src", "tools/plan12_memory", "uv.lock", "pyproject.toml")) -> str:
    """What differs from HEAD of all that a run executes or is pinned by: the pins name HEAD's bytes, and Python runs the files'."""
    command = ["git", "-C", str(repository), "status", "--porcelain", "--untracked-files=all", "--", *bound]
    return " ".join(subprocess.run(command, capture_output=True, text=True, check=True).stdout.split())


def _foreign_code(repository: Path) -> str:
    """The project's packages and loaded modules that this interpreter takes from anywhere but `repository`: an environment made
    for another checkout runs that one's code, whatever Git says of this one."""
    source = repository.resolve() / "src"
    packages = {init.parent.name for init in source.glob("*/__init__.py")}
    found = {name: getattr(importlib.util.find_spec(name), "origin", None) for name in packages}
    found |= {
        name: getattr(module, "__file__", None)
        for name, module in list(sys.modules.items())
        if name.split(".")[0] in packages or name.startswith("tools.plan12_memory")
    }
    own = (source, source.parent / "tools")  # not all of `repository`: it may hold another checkout
    return " ".join(sorted(name for name, file in found.items() if not file or not any(map(Path(file).resolve().is_relative_to, own))))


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
    for name in ("contract", "corpus_index", "frontier_witness", "support", "pilot", "questions"):
        if name in manifest and (set(manifest[name]) != REPO_ENTRY or _relative(manifest[name]["path"]) is None):
            raise Refused(f"manifest {name} is not a repository pin {sorted(REPO_ENTRY)}")
    for name in ("controls", "native_reports"):
        entries = manifest.get(name, {})
        if not isinstance(entries, dict) or any(not isinstance(entry, dict) or set(entry) != KIT_ENTRY for entry in entries.values()):
            raise Refused(f"manifest {name} are not kit pins {sorted(KIT_ENTRY)}")
    if "gold" in manifest:
        gold = manifest["gold"]
        path = _relative(gold.get("kit_path")) if isinstance(gold, dict) else None
        if set(gold) != KIT_ENTRY or path is None or {"reseal", "seal", "sealed"} & {*path.parts} or str(path) == m5a1.GOLD_KIT_PATH:
            raise Refused("manifest gold must be a fresh kit-relative pin outside reseal/, seal/ and sealed/")


def _contract_shape(contract: Any, manifest: Mapping[str, Any]) -> None:
    if not isinstance(contract, dict) or contract.get("schema") != CONTRACT_SCHEMA:
        raise Refused(f"the case contract schema is not {CONTRACT_SCHEMA}")
    keys = set(contract)
    if not CONTRACT_REQUIRED <= keys <= CONTRACT_REQUIRED | CONTRACT_OPTIONAL:
        raise Refused(f"case contract keys {sorted(keys)} are not the closed set")
    said = contract.get("limits", ["none"])
    if not isinstance(said, list) or not said or not all(isinstance(one, str) and one for one in said):
        raise Refused("the case contract's limits are not sentences")
    _no_history(contract, "the case contract")
    if contract["corpus_index_sha256"] != manifest["corpus_index"]["sha256"]:
        raise Refused("the case contract pins another corpus index than the manifest")
    if contract.get("gold_sha256") != manifest.get("gold", {}).get("sha256"):
        raise Refused("the case contract's gold_sha256 is not the manifest's gold digest")
    if contract["conventions"] != codec2.CONVENTIONS:
        raise Refused("the case contract's conventions drift from the pinned codec's")
    if contract["operation_table"] != codec2.OPERATION_TABLE or codec2.table_faults(contract["operation_table"]):
        raise Refused("the case contract's operation table drifts from the pinned codec's")


def _native_shape(name: str, report: Any) -> None:
    """One native report's closed keys and types; what it says is judged by `native_agrees`."""
    where = f"native report {name}"
    if not isinstance(report, dict) or report.get("schema") != NATIVE_SCHEMA or set(report) != set(NATIVE_KEYS):
        raise Refused(f"{where} is not a {NATIVE_SCHEMA} record with the closed keys")
    _no_history(report, where)

    def rows(key: str, size: int) -> bool:
        return all(isinstance(row, list) and len(row) == size and all(isinstance(part, str) for part in row) for row in report[key])

    typed = all(isinstance(report[key], kind) and (report[key] or kind is list) for key, kind in NATIVE_KEYS.items())
    if (
        not typed
        or report["recipe"] != NATIVE_RECIPE
        or not (rows("nodes", 2) and rows("edges", 2) and rows("unprinted", 3) and rows("requested", 3))
        or not all(isinstance(digest, str) for digest in report["files"].values())
        or set(report["workspace"]) not in ({"corpus_root"}, {"controls"})
    ):
        raise Refused(f"{where} is malformed")


def binding_sha256(contract: Mapping[str, Any], kind: str) -> str:
    """The digest an author's form of ``kind`` carries: the conventions, the operation table (the author's basis labels follow it)
    and the kind's own field rules, so a rule reworded after the answer unbinds it. The gold digest stays outside it, so a gold can
    name the convention it was written under."""
    told = {"conventions": contract["conventions"], "operation_table": contract["operation_table"], "rules": codec2.rules_of(kind)}
    return sha256(canonical(told))


def form_binding(form: Mapping[str, Any], contract: Mapping[str, Any]) -> str:
    """A custody result for one author form: PASS only when it names this contract's conventions and table and its kind's rules."""
    if form.get("conventions_sha256") == binding_sha256(contract, str(form.get("mirrors"))):
        return "PASS"
    return "convention mismatch: holds sealing"


def bind_forms(forms: Mapping[str, Mapping[str, Any]], contract: Mapping[str, Any], manifest_sha256: str, output: Path | None) -> None:
    """Every author form must be bound to the contract's conventions; one that is not is refused through the non-scoring
    refusal record and is never scored (plan Task 9: a mismatch holds sealing)."""
    _refuse({f"form:{name}": form_binding(form, contract) for name, form in sorted(forms.items())}, manifest_sha256, output)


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


def _roots(index: Mapping[str, Any] | None, bodies: Mapping[str, bytes], kit: Path, custody: dict[str, str]) -> dict[str, bytes]:
    """Each workspace root's descriptor, by the digest the pinned index names: a corpus body, else the capture's probe body
    named by that digest (M5a-1's `_workspace` fallback, checked here once instead of on every replay)."""
    roots: dict[str, bytes] = {}
    faults = 0
    named = index.get("workspace_roots", {}) if isinstance(index, dict) else {}
    for name, digest in sorted(named.items()):
        data = bodies.get(digest)
        if data is None:
            try:
                data = (kit / "live" / "probe-1" / "bodies" / str(digest).removeprefix("hex:")).read_bytes()
            except OSError:
                data = None
        if data is None or sha256(data) != digest:
            faults += 1
            continue
        roots[name] = data
    custody["workspace_roots"] = "PASS" if not faults else f"substituted or missing: {faults}"
    return roots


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


def _forms(name: str, record: Any) -> Mapping[str, Mapping[str, Any]]:
    """The practice forms or the held-out questions of one pinned file, by name."""
    forms = record.get("forms") if isinstance(record, dict) and set(record) == {"schema", "forms"} else None
    if not isinstance(forms, dict) or record["schema"] != FORM_SCHEMAS[name] or not all(isinstance(form, dict) for form in forms.values()):
        raise Refused(f"the {name} forms are not a {FORM_SCHEMAS[name]} record of forms by name")
    _no_history(record, f"the {name} forms")
    return forms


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
        for name in ("contract", "corpus_index", "frontier_witness", "support", "pilot", "questions")
        if name in manifest
    }
    named = {name: _json(pinned.get(name), name, custody) for name in FORM_SCHEMAS if name in manifest}
    contract = _json(pinned["contract"], "contract", custody)
    index = _json(pinned["corpus_index"], "corpus_index", custody)
    witness = _json(pinned["frontier_witness"], "frontier_witness", custody)
    control_bytes: dict[str, bytes] = {}
    controls: dict[str, Mapping[str, Any]] = {}
    native: dict[str, Mapping[str, Any]] = {}
    pins = [("control", name, entry) for name, entry in sorted(manifest["controls"].items())]
    pins += [("native report", name, entry) for name, entry in sorted(manifest.get("native_reports", {}).items())]
    for kind, name, entry in pins:
        label = f"{kind} {name}"
        path = _relative(entry["kit_path"])
        data = None if path is None else _read(kit.parent / path, entry["sha256"], label, custody)
        if path is None:
            custody[label] = "malformed: not a kit-relative path"
        parsed = _json(data, label, custody)
        if data is None or parsed is None:
            continue
        if kind == "control":
            control_bytes[name], controls[name] = data, parsed
        else:
            native[name] = parsed
    changed = _changed_files(repository)
    custody["code"] = f"not HEAD's: {changed}" if changed else "PASS"
    foreign = _foreign_code(repository)
    custody["interpreter"] = f"runs another checkout's: {foreign}" if foreign else "PASS"
    custody["codec"] = "PASS" if f"git:{_codec_blob(repository)}" == manifest["codec"] else "substituted"
    bodies = _bodies(index, kit, custody)
    roots = _roots(index, bodies, kit, custody)
    manifest_sha256 = sha256(raw)
    _refuse(custody, manifest_sha256, output)
    _contract_shape(contract, manifest)
    for name, report in native.items():
        _native_shape(name, report)
    forms = {name: _forms(name, record) for name, record in named.items()}
    assert pinned["support"] is not None and index is not None and witness is not None  # every custody result passed
    return Verified(
        repository,
        kit,
        manifest,
        manifest_sha256,
        contract,
        index,
        witness,
        pinned["support"],
        controls,
        control_bytes,
        bodies,
        custody,
        roots,
        native,
        **forms,
    )


# --- sessions over verified bytes (slice 1b; Fable findings 1, 5 and 9) ---------------------------------------------------------


def support_rows(loaded: Verified) -> tuple[Any, ...]:
    """The pinned support rows observed at or before the contract's cutoff (M5a-1 read the packaged file unpinned)."""
    from datetime import datetime

    from context_engine.dependency_evidence import load_support

    cutoff = datetime.fromisoformat(loaded.contract["cutoff_utc"])
    return tuple(row for row in load_support(loaded.support) if row.observed <= cutoff)


def _late(loaded: Verified, observed_ms: int) -> bool:
    """Captured after the evaluation date."""
    from optimus_gateway.dependency_fixture import _epoch_ms

    return observed_ms > _epoch_ms(f"{loaded.contract['evaluation_date_utc']}T23:59:59.999999Z")


def corpus_exchanges(loaded: Verified) -> dict[tuple[str, str, str], Any]:
    """The corpus's GET exchanges from verified bytes. A captured error with no body replays as its captured status (M5a-1
    dropped it, so the product saw an unmatched request instead of the capture). POST replay is not here: it needs a
    probe-bound request (Plan 12.17 Task 6), and an unreplayed POST is a miss like any other."""
    from optimus_gateway.dependency_fetch import Reply
    from optimus_gateway.dependency_fixture import _epoch_ms, _request_digest

    out: dict[tuple[str, str, str], Any] = {}
    for row in loaded.index["exchanges"]:
        if row.get("method") != "GET":
            continue
        status = int(row["status"])
        if row.get("body_path") is not None:
            body = loaded.bodies[row["body_sha256"]]
        elif status >= 400:
            body = b""
        else:
            continue
        observed = _epoch_ms(row["started_utc"])
        # a list or a mapping would answer for another day, and so would a file's absence
        if _late(loaded, observed) and (status != 200 or _RELEASED.search(row["url"]) is None):
            raise Refused(f"captured after the evaluation date, and it can change: {row['url']}")
        out.setdefault(("GET", row["url"], _request_digest(None)), Reply(status, body, observed))
    return out


def _jar(entries: Mapping[str, str]) -> bytes:
    """A JAR of text entries, stored in order under one fixed time, so its bytes depend on nothing but the entries."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        for name, body in sorted(entries.items()):
            item = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            item.create_system = 3
            archive.writestr(item, body.encode("utf-8"))
    return out.getvalue()


def _archive_rows(payload: Iterable[Mapping[str, Any]]) -> Iterator[tuple[str, bytes, str]]:
    """An archive control's replies: each release's JAR and its .sha1, by URL."""
    from optimus_gateway.dependency_fetch import central_path

    for row in payload:
        data = _jar(row["entries"])
        where = (row["group"], row["artifact"], row["version"])
        url = "https://repo1.maven.org" + central_path(*where, f"{row['artifact']}-{row['version']}.jar")
        yield url, data, row["observed_utc"]
        yield url + ".sha1", hashlib.sha1(data).hexdigest().encode(), row["observed_utc"]  # noqa: S324 (Central's own checksum)


def _control_exchanges(
    loaded: Verified, names: Sequence[str]
) -> tuple[dict[tuple[str, str, str], Any], dict[str, str], dict[tuple[str, str, str], dict[str, Any]]]:
    """The named controls from their verified bytes: transport rows and archives as exchanges, reader files as the workspace, and
    each transport row's raw observed string, body and request by its exchange key (Fable 5.2 review 4, finding 4)."""
    from optimus_gateway.dependency_fetch import Reply
    from optimus_gateway.dependency_fixture import _epoch_ms, _request_digest

    missing = [name for name in names if name not in loaded.controls]
    if missing:
        raise Unprojected(f"a control the manifest does not pin: {missing}")
    exchanges: dict[tuple[str, str, str], Any] = {}
    files: dict[str, str] = {}
    raw: dict[tuple[str, str, str], dict[str, Any]] = {}
    for name in names:
        control = loaded.controls[name]
        if control.get("schema") != m5a1.CONTROL_SCHEMA or control.get("name") != name:
            raise Unprojected(f"control {name} is not a {m5a1.CONTROL_SCHEMA} control named {name}")
        if control.get("kind") == "reader":
            if set(control["payload"]["files"]) & set(files):
                raise Unprojected(f"two reader controls write one workspace file: {sorted(set(control['payload']['files']) & set(files))}")
            files.update(control["payload"]["files"])
            continue
        if control.get("kind") == "archive":
            for url, data, observed in _archive_rows(control["payload"]):
                key = ("GET", url, _request_digest(None))
                if key in exchanges:
                    raise Unprojected(f"two control rows answer one request: GET {url}")
                exchanges[key] = Reply(200, data, _epoch_ms(observed))
            continue
        if control.get("kind") != "transport":
            raise Unprojected(f"control {name} is not a reader, transport or archive control")
        for row in control["payload"]:
            request = row["request"]
            body = None if request is None else json.dumps(request, sort_keys=True, separators=(",", ":")).encode("utf-8")
            key = (row["method"], row["url"], _request_digest(body))
            if key in exchanges:
                raise Unprojected(f"two control rows answer one request: {row['method']} {row['url']}")
            exchanges[key] = Reply(int(row["status"]), row["reply_body"].encode("utf-8"), _epoch_ms(row["observed_utc"]))
            raw[key] = {"observed_utc": row["observed_utc"], "body": row["reply_body"], "request": request}
    return exchanges, files, raw


def _counted(exchanges: Mapping[tuple[str, str, str], Any], label: str) -> Any:
    """The fixture transport, counting each request it answers and each it cannot (Fable finding 5: a log of every request
    asked, as M5a-1 kept, holds the misses too and so proves nothing about them)."""
    from optimus_gateway.dependency_fixture import FixtureTransport, _request_digest

    @dataclass(frozen=True)
    class Counted(FixtureTransport):
        hits: list[tuple[str, str, str]] = field(default_factory=list)
        misses: list[tuple[str, str, str]] = field(default_factory=list)

        def exchange(self, destination: Any, *, deadline: float) -> Any:
            key = (destination.method, destination.url, _request_digest(destination.body))
            (self.hits if key in self.exchanges else self.misses).append(key)
            return super().exchange(destination, deadline=deadline)

    return Counted(exchanges=dict(exchanges), label=label)


@contextlib.contextmanager
def _session(
    loaded: Verified,
    files: Mapping[str, bytes],
    exchanges: Mapping[tuple[str, str, str], Any],
    policy: Any,
    name: str,
    rows: Mapping[tuple[str, str, str], Mapping[str, Any]] | None = None,
    outage: str | None = None,
    clock: int | None = None,
) -> Iterator[tuple[Any, dict[str, Any]]]:
    """The host's dependency service over `files` and `exchanges`. A request nothing answers makes the case unprojected
    when the session closes: an unmatched fixture is never a product answer (design D5). `outage` is why it has no support rows,
    `clock` the time it starts at, else the corpus's own."""
    transport = _counted(exchanges, name)
    # a release file captured later fills a gap and never moves the clock: every other reply would be stale by it
    times = [reply.observed_ms for reply in exchanges.values() if reply.observed_ms is not None]
    start = clock or max((at for at in times if not _late(loaded, at)), default=max(times, default=None))
    record: dict[str, Any] = {
        "hits": transport.hits,
        "misses": transport.misses,
        "policy_sha256": sha256(policy.projection().encode("utf-8")),
        "rows": dict(rows or {}),
        "files": dict(files),
        "clock": start,
        "matched": transport.hits,  # every request answered, in order (M5a-1's `matched`)
    }
    support = support_rows(loaded) if outage is None else outage
    with m5a1._host_session(loaded, files, transport, policy, start, name, support) as session:  # type: ignore[arg-type]
        yield session, record
    if transport.misses:
        raise Unprojected(f"{name}: {len(transport.misses)} request(s) no fixture answers, first {transport.misses[0][:2]}")


@contextlib.contextmanager
def mirror_session(
    loaded: Verified, controls: Sequence[str], *, direct: bool = False, shared: frozenset[str] = frozenset()
) -> Iterator[tuple[Any, dict[str, Any]]]:
    """A synthetic mirror: the named reader controls' files as the workspace, the named transport controls as the Gateway's
    only replies, their Central groups listed for this replay alone (mechanism credit, as M5a-1's mirror)."""
    from optimus_security.dependency_policy import parse_policy

    exchanges, files, rows = _control_exchanges(loaded, controls)
    groups = m5a1._central_groups(url for _method, url, _digest in exchanges)
    captured = m5a1._central_groups(row["url"] for row in loaded.index["exchanges"] if isinstance(row.get("url"), str))
    if clash := set(groups) & set(captured) - shared:
        raise Unprojected(f"a synthetic group the corpus also serves: {sorted(clash)}")
    # a case whose subject is a real group (case 3: only Boot starters have notes) still never answers over a capture
    if shared and {url for _method, url, _digest in exchanges} & {row.get("url") for row in loaded.index["exchanges"]}:
        raise Unprojected("a synthetic reply for a URL the corpus also serves")
    # a mirror is one moment, its own replies': no rule tells its author that a reply is out of date (Fable's code review, 3 and 4)
    times = [reply.observed_ms for reply in exchanges.values() if reply.observed_ms is not None]
    clock = max(times, default=None)
    if clock is not None and clock - min(times) > 3_600_000:  # the product's shortest limit is six hours
        raise Unprojected("a mirror's replies were observed more than an hour apart")
    # every advice asks for Spring Cloud's versions and, for a Boot version, Initializr: a mirror may not make up what was captured
    asked = {k: reply for k, reply in corpus_exchanges(loaded).items() if k[1].startswith(ADVICE_ASKS) and k not in exchanges}
    exchanges |= {k: reply if clock is None else dataclasses.replace(reply, observed_ms=clock) for k, reply in asked.items()}
    environ = dict(m5a1._APPROVED_POLICY)
    if direct:
        environ["OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE"] = "true"
    if added := [group for group in groups if group not in shared]:  # a shared group is already approved: listing it twice is off
        environ["OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS"] += "," + ",".join(added)
    if names := sorted({url[len(PYPI_PAGES) :].split("/")[0] for _method, url, _digest in exchanges if url.startswith(PYPI_PAGES)}):
        environ["OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS"] += ",pypi.org"
        environ["OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS"] += "".join(f",pypi.{name}" for name in names)
    encoded = {rel: text.encode("utf-8") for rel, text in files.items()}
    with _session(loaded, encoded, exchanges, parse_policy(environ), "m5a2-evaluate-mirror", rows, clock=clock) as (session, record):
        record["synthetic_groups"] = groups
        yield session, record


@contextlib.contextmanager
def corpus_session(loaded: Verified, root_text: str, *, outage: str | None = None) -> Iterator[tuple[Any, dict[str, Any]]]:
    """The host path over the pinned corpus with the root's descriptor as the workspace `pom.xml`: a workspace root from its
    verified descriptor, else the root's captured Central POM, whose captured `.sha1` must match it and whose identity must
    be the named root."""
    from context_engine.maven_model import parse_coordinate, project_pom
    from optimus_security.dependency_policy import parse_policy

    root = parse_coordinate(root_text)
    if root_text in loaded.roots:
        descriptor = loaded.roots[root_text]
        body: bytes | None = descriptor
        sidecar: bytes | None = hashlib.sha1(descriptor).hexdigest().encode()  # noqa: S324 (its digest is the pinned index's)
    else:
        rows = {row["url"]: row for row in loaded.index["exchanges"] if row.get("method") == "GET" and row.get("body_path")}
        pom, sha1 = rows.get(m5a1._pom_url(root)), rows.get(m5a1._pom_url(root) + ".sha1")
        body = None if pom is None else loaded.bodies[pom["body_sha256"]]
        sidecar = None if sha1 is None else loaded.bodies[sha1["body_sha256"]]
    if body is None or sidecar is None:
        raise Refused("the root's POM or its .sha1 sidecar is not in the corpus")
    if sidecar.decode("ascii", "replace").split()[:1] != [hashlib.sha1(body).hexdigest()]:  # noqa: S324 (Central's own checksum)
        raise Refused("the root's POM does not match its captured .sha1 sidecar")
    model = project_pom(body)
    group = model.group or (model.parent.group if model.parent else None)
    version = model.version or (model.parent.version if model.parent else None)
    if (group, model.artifact, version) != (root.group, root.artifact, root.version):
        raise Refused("the root's POM names another identity")
    policy = parse_policy(dict(m5a1._APPROVED_POLICY))
    with _session(loaded, {"pom.xml": body}, corpus_exchanges(loaded), policy, "m5a2-evaluate-corpus", outage=outage) as (session, record):
        record["root_pom_sha256"] = sha256(body)
        yield session, record


# --- labels: the basis gate (slice 1c; Fable findings 3 and 4) -----------------------------------------------------------------

BASES: Final = codec2.BASES
BASIS: Final = re.compile(r" \[basis: (" + "|".join(re.escape(b) for b in BASES) + r")\]\Z")
_ANY_BASIS: Final = re.compile(r"\[basis:[^\]]*\]\s*\Z")
_UNKNOWN: Final = re.compile(r"\bunknown\b")


def split_bases(value: Any) -> tuple[Any, dict[str, tuple[str, str]]]:
    """`value` with each string's basis suffix removed, and at each concrete location its (basis, remaining text). The suffix
    is the only carrier: `OperationResult` has no typed basis field, so the plan's "in the typed result" is the row text
    (recorded for the #875 owner). A suffix outside the closed vocabulary is kept and recorded with the basis `?`."""
    found: dict[str, tuple[str, str]] = {}

    def walk(item: Any, where: str) -> Any:
        if isinstance(item, dict):
            return {key: walk(child, f"{where}.{key}") for key, child in item.items()}
        if isinstance(item, list):
            return [walk(child, f"{where}[{i}]") for i, child in enumerate(item)]
        if isinstance(item, str):
            match = BASIS.search(item)
            if match is not None:
                found[where] = (match.group(1), item[: match.start()])
                return item[: match.start()]
            if _ANY_BASIS.search(item):
                found[where] = ("?", item)
        return item

    return walk(value, "$"), found


def basis_faults(bases: Mapping[str, tuple[str, str]], cell: Sequence[Sequence[str]]) -> list[str]:
    """Each labelled item against its operation-table cell of allowed (basis, answer-kind) pairs. An item is an `unknown` when
    its text says so, else an `answer`. `native` always fails: an evaluation session keeps no native
    report, so a record that shows one supplied its own reference; `native-only` is an `unknown` and never carries a graph fact. Locations only: no
    value leaves the scorer."""
    allowed = {(str(pair[0]), str(pair[1])) for pair in cell}
    faults = []
    for where, (basis, text) in sorted(bases.items()):
        kind = "unknown" if _UNKNOWN.search(text) else "answer"
        if basis == "?":
            faults.append(f"{where}: a basis outside the closed vocabulary")
        elif basis == "native":
            faults.append(f"{where}: native, but an evaluation session keeps no native report")
        elif basis == "native-only" and kind != "unknown":
            faults.append(f"{where}: native-only carrying a graph fact")
        elif (basis, kind) not in allowed:
            faults.append(f"{where}: {basis}/{kind} is outside the operation's cell")
    return faults


def cell_for(contract: Mapping[str, Any], case_id: str) -> Sequence[Sequence[str]]:
    """The case's (operation, ecosystem) cell in the contract's frozen operation table."""
    case = contract.get("cases", {}).get(case_id)
    if not isinstance(case, dict):
        raise Unprojected(f"case {case_id} names no operation and ecosystem in the contract")
    cell = contract["operation_table"].get(case.get("operation"), {}).get(case.get("ecosystem"))
    if not isinstance(cell, list) or not cell:
        raise Unprojected(f"case {case_id}: no operation-table cell for {case.get('operation')}/{case.get('ecosystem')}")
    return cell


# --- the successor scorer (slice 1d; Fable finding 2): M5a-1's two functions with the rule table as a parameter ----------------


def canonical_record(case_id: str, record: Any, spec: Mapping[str, Any], rules: Mapping[str, Any]) -> Any:
    """M5a-1's `canonical_record` over `rules` instead of its module-global table: descriptive leaves dropped, each word leaf
    replaced by its product code (a word in no set by a marker that equals nothing)."""
    drop = object()

    def descriptive(path: str) -> bool:
        rule = rules.get(f"{case_id}:{path}")
        return rule is not None and rule.cls == "descriptive"

    def leaf(value: Any, path: str) -> Any:
        rule = rules.get(f"{case_id}:{path}")
        if rule is None:
            return value  # an unmapped leaf is compared as is and trips `unmapped:` in the scorer
        if rule.cls == "descriptive":
            return drop
        domains = re.findall(r"words:(\w+)", rule.encoding)
        if not domains or not isinstance(value, str):
            return value
        if rule.encoding.startswith("'<subject>: <word>'"):
            subject, sep, word = value.rpartition(": ")
            return [subject, codec2.code_for(domains[0], word) or m5a1._NO_WORD] if sep else m5a1._NO_WORD
        return codec2.code_for(domains[0], value) or m5a1._NO_WORD

    def walk(value: Any, sub: Mapping[str, Any], path: str) -> Any:
        kind = sub["type"]
        if kind == "object" and isinstance(value, dict):
            named = {**sub.get("required", {}), **sub.get("optional", {})}
            out = {}
            for key, item in value.items():
                child, child_path = (named[key], f"{path}.{key}") if key in named else (sub.get("rest"), f"{path}{{}}")
                done = item if child is None else walk(item, child, child_path)
                if done is not drop:
                    out[key] = done
            return out
        if kind in ("map", "array") and descriptive(f"{path}{{}}" if kind == "map" else f"{path}[]"):
            return drop
        if kind == "map" and isinstance(value, dict):
            return {key: walk(item, sub["values"], f"{path}{{}}") for key, item in value.items()}
        if kind == "array" and isinstance(value, list):
            return [walk(item, sub["items"], f"{path}[]") for item in value]
        if kind == "tuple" and isinstance(value, list) and len(value) == len(sub["items"]):
            return [walk(item, s, f"{path}[{i}]") for i, (item, s) in enumerate(zip(value, sub["items"], strict=True))]
        if kind in ("object", "map", "array", "tuple"):
            return value
        return leaf(value, path)

    return walk(record, spec, "$")


def score_record(
    case_id: str, expected: Mapping[str, Any], actual: Mapping[str, Any], spec: Mapping[str, Any], rules: Mapping[str, Any]
) -> dict[str, Any]:
    """M5a-1's `score_record` over `rules`: the differing top-level fields and the gates they trip, by name only."""
    e = m5a1._resolved(canonical_record(case_id, {k: v for k, v in expected.items() if k not in FORM_KEYS}, spec, rules))
    a = m5a1._resolved(canonical_record(case_id, actual, spec, rules))
    differs = sorted(name for name in set(e) | set(a) if _held(e, name) != _held(a, name))
    paths = [key.partition(":")[2] for key in rules if key.partition(":")[0] == case_id]

    def under(path: str) -> list[str]:
        return [p for p in paths if p == path or p.startswith(path) and p[len(path)] in ".[{|"]

    def gates_at(path: str, ev: Any, av: Any) -> set[str]:
        if isinstance(ev, dict) and isinstance(av, dict) and any(p.startswith(path + ".") for p in paths):
            return {
                gate
                for key in set(ev) | set(av)
                if _held(ev, key) != _held(av, key)
                for gate in gates_at(f"{path}.{key}", ev.get(key), av.get(key))
            }
        found = {rules[f"{case_id}:{p}"].gate for p in under(path)}
        return found or {f"unmapped:{path}"}

    gates = sorted({gate for name in differs for gate in gates_at(f"$.{name}", e.get(name), a.get(name))})
    return {"status": "PASS" if not differs else "FAIL", "differs": differs, "gates": gates}


_NOTHING: Final = itertools.count()


def _held(record: Mapping[str, Any], key: str) -> tuple[bool, bytes]:
    """A field as compared: an absent key is not an explicit null (Fable 5.2 review 4, finding 3)."""
    text = canonical(record.get(key))
    if m5a1._NO_WORD.encode("unicode_escape").replace(b"\\x00", b"\\u0000") in text:
        return (key in record, text + str(next(_NOTHING)).encode())  # a marker that equals nothing, even itself
    return (key in record, text)


def note_entries(notes: Iterable[str], root: str) -> list[dict[str, str]]:
    """The product's notes as the successor's entries (#868): one per (declaring POM, kind, profile), sorted, duplicate-free.
    `limit` names the root; a marker outside the successor's kinds is Unprojected, never skipped (Fable review 2, finding 6)."""
    found: set[tuple[str, str, str]] = set()
    for note in notes:
        kind, _, rest = note.partition(":")
        parts = rest.split(":", 3)
        if kind == "limit" and not rest:
            found.add((root, kind, ""))
        elif kind in codec2.PROFILE_KINDS and len(parts) == 4 and all(parts):
            found.add((":".join(parts[:3]), kind, parts[3]))
        elif kind in ("repositories", "unresolved_management") and len(parts) == 3 and all(parts):
            found.add((rest, kind, ""))
        else:
            raise Unprojected(f"a note the successor has no entry for: {kind}")
    return [{"subject": s, "kind": k, "profile": p} for s, k, p in sorted(found)]


def _note_faults(entries: Any, path: str) -> list[str]:
    if not isinstance(entries, list):
        return [f"{path}: not a list"]
    faults, keys = [], []
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"subject", "kind", "profile"}
            or not all(isinstance(v, str) for v in entry.values())
        ):
            faults.append(f"{path}: an entry is not a subject, kind and profile")
            continue
        kind = codec2.code_for("note_kind", entry["kind"])
        if kind is None:
            faults.append(f"{path}: a kind outside the note kinds")
        elif kind in codec2.PROFILE_KINDS and not entry["profile"]:
            faults.append(f"{path}: a profile kind names no profile")
        elif kind not in codec2.PROFILE_KINDS and entry["profile"]:
            faults.append(f"{path}: a kind without a profile names a profile")
        keys.append((entry["subject"], kind or entry["kind"], entry["profile"]))
    if keys != sorted(set(keys)):
        faults.append(f"{path}: entries not sorted and duplicate-free")
    return faults


def conventions(case_id: str, record: Mapping[str, Any]) -> list[tuple[str, str]]:
    """One record's breaches of the successor's frozen conventions, as (gate, fault). They fail whichever side carries them,
    so a convention both sides break never passes by agreement."""
    out: list[tuple[str, str]] = []

    def walk(value: Any, path: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "notes":
                    out.extend(("notes", fault) for fault in _note_faults(item, f"{path}.notes"))
                else:
                    walk(item, f"{path}.{key}")

    walk(record, "$")
    gate = record.get("full_case_gate")
    if case_id == "1" and isinstance(gate, str) and codec2.code_for("case_gate", gate) != codec2.case1_gate(record):
        out.append(("support", "$.full_case_gate disagrees with the record's own fields"))
    if case_id == "3" and any(claim.get("basis") != "published" for claim in record.get("release_notes", ())):
        out.append(("labels", "$.release_notes has a basis other than published"))  # a plain field: `split_bases` never sees it
    if case_id == "impact" and record.get("outcome") != codec2.impact_outcome(record):
        out.append(("change", "$.outcome disagrees with the record's own lists and coverage"))
    if case_id == "grounding":
        for entry in record.get("imports", ()):
            if bool(entry.get("versions")) != (entry.get("state") == "other_version"):
                out.append(("grounding", "$.imports names versions for another state than other_version, or none for it"))
    if case_id == "operations":  # plain fields too, each row under the cell of its own operation and ecosystem
        for row in record.get("rows", ()):
            ecosystem, operation, kind, basis = row
            if [basis, kind] not in codec2.OPERATION_TABLE.get(operation, {}).get(ecosystem, ()):
                out.append(("labels", f"$.rows has {kind} on {basis}, which the {operation} cell of {ecosystem} does not admit"))
    if case_id in ("gradle-inventory", "uv-inventory"):  # slice 4b (finding 3): a wrong claim both sides share still fails
        raw = record.get("coverage")
        complete = isinstance(raw, str) and codec2.code_for("coverage", raw) == "complete"
        if case_id == "gradle-inventory" and complete:
            out.append(("completeness", "$.coverage claims a complete Gradle answer"))
        elif case_id == "uv-inventory" and complete == bool(record.get("frontier") or record.get("stale")):
            out.append(("completeness", "$.coverage disagrees with the record's own frontier and stale readings"))
    return out


def score(
    case_id: str,
    expected: Mapping[str, Any],
    actual: Mapping[str, Any],
    spec: Mapping[str, Any],
    cell: Sequence[Sequence[str]],
    rules: Mapping[str, Any] = codec2.RULES,
) -> dict[str, Any]:
    """One case: no waiver hook, a held case refused, the bases split off and judged under `labels` (the product's against its
    cell, and the expected form's against the product's), the rest compared as text under each leaf's own gate."""
    if case_id in codec2.HELD:
        raise Unprojected(f"case {case_id} is held: {codec2.HELD[case_id]}")
    if not any(key.partition(":")[0] == case_id for key in rules):
        raise Unprojected(f"case {case_id} has no codec rule: it cannot be scored")
    e, expected_bases = split_bases({k: v for k, v in expected.items() if k not in FORM_KEYS})
    a, actual_bases = split_bases(actual)
    result = score_record(case_id, e, a, spec, rules)
    departures = [f"expected: {d}" for d in conforms(e, dict(spec))] + [f"product: {d}" for d in conforms(a, dict(spec))]
    if departures:
        result = {**result, "status": "FAIL", "gates": sorted({*result["gates"], "shape"}), "shape": departures}
    faults = basis_faults(actual_bases, cell)
    if {k: b for k, (b, _t) in expected_bases.items()} != {k: b for k, (b, _t) in actual_bases.items()}:
        faults.append("the bases differ from the expected form's")
    if faults:
        result = {**result, "status": "FAIL", "gates": sorted({*result["gates"], "labels"}), "labels": faults}
    breached = [(g, f"expected: {f}") for g, f in conventions(case_id, e)] + [(g, f"product: {f}") for g, f in conventions(case_id, a)]
    if breached:
        gates = {*result["gates"], *(g for g, _f in breached)}
        result = {**result, "status": "FAIL", "gates": sorted(gates), "conventions": [f for _g, f in breached]}
    return result


# --- slices 4a and 4b: the mirror projections and their regression controls (Fable 5.2 reviews 4 and 5) -------------------------

MIRROR_OPERATIONS: Final = {  # each mirror form's operation and ecosystem
    "1": ("advice", "maven"),
    "2": ("advice", "maven"),
    "3": ("advice", "maven"),
    "4": ("inventory", "maven"),
    "5": ("why", "maven"),
    "6": ("conflicts", "maven"),
    "7": ("advisories", "maven"),
    "8": ("conflicts", "maven"),
    "gradle-inventory": ("inventory", "gradle"),
    "uv-inventory": ("inventory", "uv"),
    "support": ("advice", "maven"),
    "impact": ("advice", "maven"),
    "grounding": ("advice", "maven"),  # the advice reads the JARs; the check itself shows no basis
    "operations": ("advice", "maven"),  # its rows are plain fields, each judged against its own cell by `conventions`
}
_M5A1_NOTE_KEYS: Final = frozenset(
    {"note_subjects", "note_subjects_ref", "note_scope", "note_subject_encoding", "note_subject_encoding_ref"}
)
_ROW_BASIS: Final = re.compile(r" \[basis: ([^\]]*)\]\s*\Z")


def mirror_cell(case: str) -> Sequence[Sequence[str]]:
    """A mirror's cell in the pinned table (the contract's table equals it, slice 3)."""
    operation, ecosystem = MIRROR_OPERATIONS[case]
    return codec2.OPERATION_TABLE[operation][ecosystem]


def row_labels(rows: Iterable[str]) -> list[str]:
    """The distinct answer kinds and bases of an operation's rendered rows; a row with no basis label is `unlabelled`, whose
    basis no cell admits (finding 2: the operation-table gate needs the rows' own bases, which the closures do not carry). A set: one
    row's wrong label is not seen when another row carries the same one rightly."""
    out = set()
    for row in rows:
        match = _ROW_BASIS.search(row)
        if match is None:
            out.add("unlabelled [basis: none]")
        else:
            out.add(f"{'unknown' if _UNKNOWN.search(row[: match.start()]) else 'answer'} [basis: {match.group(1)}]")
    return sorted(out)


def projectable(notes: Iterable[str]) -> tuple[str, ...]:
    """The notes M5a-1's projections can take (finding 5): an `unresolved_management` note has no M5a-1 place, so it is kept
    out of that path and reaches `notes` through `successor_notes`; `limit` stays, a cut in cases 4 and 5."""
    words = m5a1.codec.WORDS["note_kind"]
    return tuple(n for n in notes if n == "limit" or (m5a1.legacy_note(n) or ("",))[0] in words)


def successor_notes(record: Mapping[str, Any], notes: Iterable[str], root: str) -> dict[str, Any]:
    """M5a-1's record with its note fields replaced by the successor's entries; any note makes the answer incomplete."""
    raw = tuple(notes)
    out = {key: value for key, value in record.items() if key not in _M5A1_NOTE_KEYS}
    out["notes"] = note_entries(raw, root)
    if raw and m5a1.codec.code_for("coverage", str(out.get("coverage"))):  # case 7's coverage is its provenance, not completeness
        out["coverage"] = m5a1.codec.word("coverage", "incomplete_with_notes")
    return out


def _filtered(replay: Any) -> Any:
    return dataclasses.replace(replay, result=dataclasses.replace(replay.result, notes=projectable(replay.result.notes)))


def _open_edges(root: str, nodes: Mapping[str, str], edges: Iterable[tuple[str, str]], report: Mapping[str, Any]) -> set[tuple[str, str]]:
    """The printed edges whose own scope no tree shows: the component is printed as compile, and another request of it is compile too."""
    stated = {(source, target) for source, target, _scope in report["unprinted"]}
    wide = {target for _source, target, scope in report["unprinted"] if scope == "compile"}
    return {(s, t) for s, t in edges if s != root and (s, t) not in stated and nodes.get(t) == "compile" and t in wide}


def native_inputs(files: Mapping[str, str]) -> str:
    """The product's digest of the files a native run had."""
    from optimus.context.dependency_native import input_manifest

    return input_manifest(_native_recipe(), files)


def native_agrees(report: Mapping[str, Any], inputs: str, closure: Any) -> bool:
    """One independent native run against the product's estimate of the same workspace (the codec's `edge_identity`): the same input
    manifest, the same nodes, the same edges each with the scope of its path, printed or not, and each node's scope the one the product
    gives it. A printed edge has its node's scope unless `unprinted` states what it has instead, or `requested` where the trees leave it open:
    a report silent on one of those, or unable to prove it, agrees with nothing, and neither does one where a component that asks for others is
    printed wider than its own path, kept or, below the test part, any that may be it: no tree shows what that path gives those others.
    The tree's test and provided part is outside the graph (`omissions`), but not a component Maven keeps below it because that is
    nearer: it widens that one to its runtime path's scope."""
    root = report["root"]
    listed = {node: scope for node, scope in report["nodes"]}
    nodes = {node: scope for node, scope in listed.items() if scope not in ("test", "provided")}
    edges = {
        (source, target) for source, target in report["edges"] if source in {root, *nodes} and (target in nodes or target not in listed)
    }
    unprinted = {(source, target, scope) for source, target, scope in report["unprinted"]}
    stated = {(source, target) for source, target, _scope in unprinted}
    asked = {(source, target): scope for source, target, scope in report["requested"]}

    def scope(source: str, target: str) -> str | None:
        wanted = asked.get((source, target))
        return nodes.get(target) if wanted is None else "runtime" if "runtime" in (wanted, nodes.get(source)) else wanted

    product = {(str(edge.source), str(edge.target), edge.scope) for edge in closure.edges}
    kept = {target: {scope(source, target)} for source, target in edges - stated}
    others: dict[str, set[str | None]] = {}
    for _source, target, stated_scope in unprinted:
        others.setdefault(target, set()).add(stated_scope)
    scopes: dict[str, str] = {}
    for edge in closure.edges:  # Maven's choice: a direct declaration's scope, else the widest one that reaches the node
        target = str(edge.target)
        if str(edge.source) == root or edge.scope == "compile" and target not in scopes:
            scopes[target] = edge.scope
    for edge in closure.edges:
        scopes.setdefault(str(edge.target), edge.scope)
    return (
        inputs == native_inputs(report["files"])
        and len(listed) == len(report["nodes"])
        and {root, *nodes} == {str(node) for node in closure.nodes}
        and len(asked) == len(report["requested"])
        and set(asked) == _open_edges(root, nodes, edges, report)
        and set(asked.values()) <= {"compile", "runtime"}
        and all((kept.get(source) or others.get(source)) == {nodes[source]} for source, _target in edges | stated if source in nodes)
        and product == unprinted | {(source, target, scope(source, target)) for source, target in edges - stated}
        and nodes == scopes
    )


def _native_recipe() -> Any:
    """NATIVE_RECIPE as the product holds it."""
    from optimus.guardrails.native_recipe import MAVEN_TREE, Recipe

    return Recipe(MAVEN_TREE, (("module", "."),))


def native_word(loaded: Verified, forms: Mapping[str, Mapping[str, Any]], named: str | None = None) -> str:
    """`supported` when the sibling graph forms ask about captured workspaces, each has an independent run, and every run agrees: only
    the ``named`` one, if the question names it. A synthetic mirror supports nothing here: no repository serves its artifacts."""
    import tempfile

    from optimus.context.dependency_native import NativeChecks

    asked = {_corpus_root(form) for form in forms.values() if form.get("mirrors") in ("4", "5")} - {None}
    reports = {name: report for name, report in loaded.native.items() if named in (None, name)}
    ran = {_corpus_root({"inputs": report["workspace"]}) for report in reports.values()}
    agreed = bool(asked) and asked <= ran
    for _name, report in sorted(reports.items()):
        with _graph_session(loaded, {"inputs": report["workspace"]}) as (session, record):
            closure = session.estimate(phase="explicit").closure
        with tempfile.TemporaryDirectory() as folder:  # the product's own reading of the workspace it just answered about
            for path, data in record["files"].items():
                (Path(folder) / path).parent.mkdir(parents=True, exist_ok=True)
                (Path(folder) / path).write_bytes(data)
            inputs = NativeChecks(workspace_root=Path(folder), environ={}).inputs(_native_recipe())
        agreed = native_agrees(report, inputs, closure) and agreed
    return NATIVE_SUPPORTED if agreed else m5a1._NO_WORD


def case8_record(observed: Mapping[str, Any], rows: Iterable[str], mode: Any, root: str, word: str = m5a1._NO_WORD) -> dict[str, Any]:
    """Case 8 (finding 1): the native comparison equals nothing unless every pinned native report agrees; each variant's one label;
    the notes only while both variants agree, else an entry off the convention, so `notes` fails."""

    def label(variant: str) -> Any:
        labels = observed[variant]["labels"]
        return labels[0] if len(labels) == 1 else m5a1._NO_WORD

    static, native = (tuple(observed[v]["notes"]) for v in ("static", "native"))
    off = [{"subject": m5a1._NO_WORD, "kind": m5a1._NO_WORD, "profile": ""}]
    return {
        "actual_native_comparison": word,
        "labels": row_labels(rows),
        "notes": note_entries(static, root) if sorted(static) == sorted(native) else off,
        "static_reader_label": label("static"),
        "status": mode if isinstance(mode, str) else m5a1._NO_WORD,
        "synthetic_native_shaped_reader_label": label("native"),
    }


def _observe7(loaded: Verified, form: Mapping[str, Any]) -> dict[str, Any]:
    """M5a-1's case 7 observation over the successor session: the advisories batch, then the two direct singletons."""
    from optimus_security.dependency_policy import ADVISORY_ROUTE

    raw_lo = form.get("live_observations")
    lo: Mapping[str, Any] = raw_lo if isinstance(raw_lo, dict) else {}
    singles: dict[str, Any] = {}
    with mirror_session(loaded, m5a1.mirror_controls(form), direct=True) as (session, record):
        estimate = session.estimate(phase="explicit")
        advisories = session.advisories(phase="explicit")
        for kind, name in (("positive_singleton", "positive_coordinate"), ("empty_singleton", "empty_coordinate")):
            parts = str(lo.get(name)).split(":")
            if len(parts) != 3:
                raise Unprojected(f"a {name} that is not group:artifact:version")
            fields = {"identity": dict(zip(("group", "artifact", "version"), parts, strict=True))}
            grant = session.run.grant_direct("osv_query", fields)
            singles[kind] = session.run.call(ADVISORY_ROUTE, "osv_query", fields, phase="explicit", origin="direct", grant=grant)
    return {"notes": estimate.closure.notes, "advisories": advisories, "singles": singles, "record": record, "root": str(estimate.root)}


def _project7(observed: Mapping[str, Any], form: Mapping[str, Any]) -> dict[str, Any]:
    record = m5a1.project_case7({**observed, "notes": projectable(observed["notes"])}, form, "mechanism")
    return {**successor_notes(record, observed["notes"], observed["root"]), "labels": row_labels(observed["advisories"].rows)}


def _observe8(loaded: Verified, form: Mapping[str, Any]) -> tuple[dict[str, Any], tuple[str, ...], str]:
    """M5a-1's two reader variants, each in its own session; the conflict rows of both carry the labels."""
    controls = m5a1.mirror_controls(form)
    files = {name: loaded.controls[name]["payload"]["files"] for name in controls if name in loaded.controls}
    pairs = [(s, n) for s in files for n in files if s != n and files[s].items() < files[n].items()]
    if len(controls) != 2 or len(pairs) != 1:
        raise Unprojected("a case 8 mirror without exactly one static and one native-shaped reader")
    observed, rows, root = {}, (), ""
    for variant, name in zip(("static", "native"), pairs[0], strict=True):
        with mirror_session(loaded, [name]) as (session, _record):
            estimate = session.estimate(phase="explicit")
            result = session.conflicts(phase="explicit")
        observed[variant] = {"labels": result.labels, "notes": estimate.closure.notes}
        if variant == "static":
            root = str(estimate.root)
        rows += tuple(result.rows)
    return observed, rows, root


def _observe6(loaded: Verified, form: Mapping[str, Any]) -> dict[str, Any]:
    """M5a-1's case 6 observation over the successor session, with the conflict rows that carry the labels."""
    with mirror_session(loaded, m5a1.mirror_controls(form)) as (session, record):
        observed = m5a1._case6_observed(session, record, frozenset(url for _method, url, _digest in record["rows"]))
        return {**observed, "rows": tuple(session.conflicts(phase="explicit").rows)}


def _project6(observed: Mapping[str, Any], form: Mapping[str, Any], forms: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """Both halves rest on one replay (a mirror holds both), so each carries its notes and any note degrades the coverage."""
    result = observed["replay"].result
    refs = {name: f["coordinates"] for name, f in forms.items() if isinstance(f.get("coordinates"), list)}
    filtered = {**observed, "replay": _filtered(observed["replay"])}
    record = m5a1.project_case6(filtered, form, coordinates_of=refs, sharing=None)
    root = str(result.roots[0])
    out = {**record, **{half: successor_notes(record[half], result.notes, root) for half in ("managed", "unmanaged")}}
    if result.notes:
        out["coverage"] = m5a1.codec.word("coverage", "incomplete_with_notes")
    return {**out, "labels": row_labels(observed["rows"])}


_UNRESOLVED: Final = re.compile(r"unresolved (\w+) at (\S+:\d+)")


def _by_source(source: str) -> tuple[str, int]:
    path, _, line = source.rpartition(":")
    return path, int(line)


def _observe_gradle(loaded: Verified, form: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
    """One Gradle module's inventory, and what the three graph operations answer."""
    selector = f"gradle:{form.get('module')}"
    with mirror_session(loaded, m5a1.mirror_controls(form)) as (session, _record):
        estimate = session.estimate(selector, phase="explicit")
        if not hasattr(estimate, "scan"):
            raise Unprojected("the host reads no Gradle module there")
        name = ("org.example", "any")
        graph = {
            "why": session.why(*name, selector, phase="explicit"),
            "conflicts": session.conflicts(selector, phase="explicit"),
            "diff": session.diff(*name, "1", selector, phase="explicit"),
        }
        return session.inventory(selector, phase="explicit"), graph


_GRADLE_MODULE: Final = re.compile(r"module (?P<module>.+) \[basis: declared\]")
_GRADLE_DECLARED: Final = re.compile(
    r"declared (?P<kind>module|platform|enforced platform|constraint) (?P<coordinate>\S+:\S+?)(?: \(no version\))? in"
    r" (?P<configuration>\S+)(?P<unknown> \(scope unknown\))? at (?P<source>.+?:\d+)(?: via (?P<via>\S+))? \[basis: declared\]"
)
_GRADLE_EMPTY: Final = re.compile(r"lock empty in (?P<configurations>.+) \[basis: lock\]")
_GRADLE_LOCKED: Final = re.compile(r"lock (?P<coordinate>\S+:\S+:\S+) in (?P<configurations>.+) \[basis: lock\]")
_GRADLE_GRAPH: Final = re.compile(r"graph unknown: .+ \[basis: native-only\]")


def gradle_record(inventory: Any, graph: Mapping[str, Any]) -> dict[str, Any]:
    """What the rendered rows and frontier say, each row in its own form: what a person is not shown is never scored."""
    from context_engine.gradle_dependency import KNOWN_CONFIGURATIONS, NATIVE_REQUIRED

    kinds = (_GRADLE_MODULE, _GRADLE_DECLARED, _GRADLE_EMPTY, _GRADLE_LOCKED, _GRADLE_GRAPH)
    read = [(kind, found) for row in inventory.rows for kind in kinds if (found := kind.fullmatch(row)) is not None]
    rows = {kind: [found for one, found in read if one is kind] for kind in kinds}
    if len(read) != len(inventory.rows) or len(rows[_GRADLE_MODULE]) != 1 or len(rows[_GRADLE_EMPTY]) > 1 or not rows[_GRADLE_GRAPH]:
        raise Unprojected("a Gradle inventory row outside its form")
    if any(bool(row["unknown"]) is (row["configuration"] in KNOWN_CONFIGURATIONS) for row in rows[_GRADLE_DECLARED]):
        raise Unprojected("a Gradle row's word on its scope is not its configuration's")
    stops = [_UNRESOLVED.fullmatch(stop) for stop in inventory.frontier]
    if any(stop is None or stop.group(1) not in codec2.GRADLE_CLASSES for stop in stops):
        raise Unprojected("a Gradle stop with no class: an unusable catalog or lock file, or an unmapped code")
    if any((r.status, r.reason, r.rows) != ("failed", NATIVE_REQUIRED, ()) for r in graph.values()):
        raise Unprojected("a Gradle graph operation answered something other than the native-report refusal")
    declarations = [
        {
            "configuration": row["configuration"],
            "coordinate": row["coordinate"],
            "kind": row["kind"].replace(" ", "_"),
            "source": row["source"],
            "via": row["via"] or "",
        }
        for row in rows[_GRADLE_DECLARED]
    ]
    unresolved = {(stop.group(2), codec2.GRADLE_CLASSES[stop.group(1)]) for stop in stops if stop is not None}
    lock = [{"coordinate": row["coordinate"], "configurations": sorted(row["configurations"].split(", "))} for row in rows[_GRADLE_LOCKED]]
    return {
        "module": rows[_GRADLE_MODULE][0]["module"],
        "declarations": sorted(declarations, key=lambda d: (*_by_source(d["source"]), d["coordinate"], d["configuration"])),
        "unresolved": [{"source": s, "class": c} for s, c in sorted(unresolved, key=lambda u: (*_by_source(u[0]), u[1]))],
        "lock": sorted(lock, key=lambda e: str(e["coordinate"])),
        "lock_empty": sorted(name for row in rows[_GRADLE_EMPTY] for name in row["configurations"].split(", ")),
        "graph": dict.fromkeys(graph, "unknown"),
        "coverage": m5a1.codec.word("coverage", "complete" if inventory.status == "ok" else "incomplete"),
        "labels": row_labels(inventory.rows),
    }


_UV_PROJECT: Final = re.compile(r"project (\S+==\S+|\S+ \(dynamic\)) for python (\S+) on (\S+)(?: with (.+))? \[basis: lock\]")
_DEP: Final = re.compile(r"dep (\S+==\S+|\S+ \(dynamic\)) from (\S+) \((direct|transitive)\) \[basis: lock\]")
_UV_STOP: Final = re.compile(r"(\w+): (\S+) > ([^\s:]+)(?:: .*| when .*)?")
_UV_STALE: Final = re.compile(r"lock stale: (\w+); .*")
_UV_NOTE: Final = re.compile(r"unsupported_source \w+: (.+); never looked up publicly")


def _uv_selector(module: Any, target: Any) -> str:
    chosen: Mapping[str, Any] = target if isinstance(target, dict) else {}
    options = [(name, chosen.get(name)) for name in ("python", "platform", "machine")]
    options += [(name[:-1], item) for name in ("extras", "groups") for item in chosen.get(name) or ()]
    return ",".join([f"uv:{module}", *(f"{name}={value}" for name, value in options)])


def _observe_uv(loaded: Verified, form: Mapping[str, Any]) -> tuple[Any, Any]:
    """One uv project's estimate and inventory for the form's target. The host refuses a target it cannot read, and the record
    carries the target it did read, so a form that states another one fails."""
    selector = _uv_selector(form.get("module"), form.get("target"))
    with mirror_session(loaded, m5a1.mirror_controls(form)) as (session, _record):
        estimate = session.estimate(selector, phase="explicit")
        if not hasattr(estimate, "graph"):
            raise Unprojected("the host projects no uv lock there")
        return estimate, session.inventory(selector, phase="explicit")


def uv_record(estimate: Any, inventory: Any) -> dict[str, Any]:
    """The project, its target and selection, the packages, sources and reach from the rendered rows, the packages held to the graph's
    nodes; the module, the machine and the edges from the estimate, which nothing renders; the rendered frontier (finding 4)."""
    graph = estimate.graph
    headings = [found for row in inventory.rows if (found := _UV_PROJECT.fullmatch(row)) is not None]
    if len(headings) != 1 or headings[0].group(1) != graph.root.label:  # the edges start at the graph's
        raise Unprojected("no one row names the uv project and its target")
    root, python, platform, selection = headings[0].groups()
    rows = [_DEP.fullmatch(row) for row in inventory.rows if row.startswith("dep ")]
    deps = {row.group(1): (row.group(2), row.group(3)) for row in rows if row is not None}
    if len(deps) != len(rows) or sorted(deps) != sorted(node.label for node in graph.nodes) or root in deps:
        raise Unprojected("the rendered packages are not the graph's, or two share one identity")
    coordinates = [root, *sorted(deps)]
    at = {label: i for i, label in enumerate(coordinates)}
    frontier, stale, noted = set(), set(), set()
    for stop in inventory.frontier:
        if (note := _UV_NOTE.fullmatch(stop)) is not None:
            noted.add(note.group(1))
        elif (old := _UV_STALE.fullmatch(stop)) is not None and old.group(1) in codec2.WORDS["uv_stale"]:
            stale.add(old.group(1))
        elif (found := _UV_STOP.fullmatch(stop)) is not None and found.group(1) in codec2.WORDS["uv_frontier"]:
            frontier.add((found.group(2), found.group(3), found.group(1)))
        else:
            raise Unprojected("a uv stop the successor has no field for")
    if noted != {label for label, (source, _reach) in deps.items() if source in ("git", "url", "path")}:
        raise Unprojected("the unsupported-source notes are not the packages from such sources")
    target = estimate.target or {}
    selected = [part.partition(" ") for part in (selection or "").split(", ") if part]
    return {
        "module": estimate.module or ".",
        "target": {
            "python": python,
            "platform": platform,
            "machine": target.get("platform_machine"),
            "extras": sorted({name for kind, _, name in selected if kind == "extra"}),
            "groups": sorted({name for kind, _, name in selected if kind == "group"}),
        },
        "root": root,
        "coordinates": coordinates,
        "sources": [deps[label][0] for label in coordinates[1:]],
        "direct": [at[label] for label in coordinates[1:] if deps[label][1] == "direct"],
        "edges": [list(e) for e in sorted({(at[e.parent.label], at[e.child.label], e.context) for e in graph.edges})],
        "frontier": [{"from": a, "to": b, "reason": reason} for a, b, reason in sorted(frontier)],
        "stale": sorted(stale),
        "coverage": m5a1.codec.word("coverage", "complete" if inventory.status == "ok" else "incomplete"),
        "labels": row_labels(inventory.rows),
    }


def _corpus_root(form: Mapping[str, Any]) -> str | None:
    """The corpus workspace a form's question names, if it names one."""
    inputs = form.get("inputs")
    root = inputs.get("corpus_root") if isinstance(inputs, dict) else None
    return root if isinstance(root, str) else None


def _graph_session(loaded: Verified, form: Mapping[str, Any]) -> Any:
    """A graph form's session: its controls alone, or the pinned corpus alone (live credit needs every assertion on captures)."""
    root = _corpus_root(form)
    if root is None:
        return mirror_session(loaded, m5a1.mirror_controls(form))
    if form["inputs"].get("controls"):
        raise Unprojected("a graph form with a corpus root and controls")
    return corpus_session(loaded, root)


def _advice_inputs(loaded: Verified, form: Mapping[str, Any]) -> tuple[Verified, str, tuple[str, ...], str | None]:
    """A support form's world, with its one support control in place of the pinned rows; its root, starters and outage."""
    from context_engine.dependency_evidence import EvidenceInvalid, load_support

    root, inputs = _corpus_root(form), form["inputs"]
    if root is None:
        raise Unprojected("a support form without a corpus root")
    outage = "support_unreadable" if inputs.get("outage") is True else None
    rows = loaded.support
    if outage is not None:
        if inputs.get("controls"):
            raise Unprojected("a form that asks about an outage names support rows")
    else:
        names = m5a1.mirror_controls(form)
        if len(names) != 1 or names[0] not in loaded.control_bytes:
            raise Unprojected("a support form does not name one pinned support control")
        rows = loaded.control_bytes[names[0]]
        try:
            load_support(rows)
        except EvidenceInvalid as error:
            raise Unprojected(f"the support control {names[0]} is unusable: {error.reason}") from error
    starters = tuple(inputs.get("starters") or ())
    if inputs.get("unknown_starter"):
        starters += (inputs["unknown_starter"],)
    return dataclasses.replace(loaded, support=rows), root, starters, outage


def _advised(loaded: Verified, form: Mapping[str, Any]) -> tuple[Any, Any, Any, dict[str, Any]]:
    """The host's advice on a corpus workspace: the typed advice, its rendered result, the estimate and the session's record."""
    world, root, starters, outage = _advice_inputs(loaded, form)
    with corpus_session(world, root, outage=outage) as (session, record), m5a1.recorded_advice() as made, _recorded_map() as mapped:
        result = session.advice(phase="explicit", starters=starters)
        estimate = session.estimate(phase="explicit")
    if result.status == "failed" or len(made) != 1:
        raise Unprojected("the advice path built no single advice")
    if basis_faults(split_bases(row_labels(result.rows))[1], mirror_cell("1")):
        raise Unprojected("a row outside the advice's bases")
    return made[0], result, estimate, {**record, "mapped": mapped}


@contextlib.contextmanager
def _recorded_map() -> Iterator[dict[str, tuple[str, str, str | None]]]:
    """The starters of the Initializr reply the advice took: it reads none that is stale, refused or unreadable."""
    from unittest import mock

    from context_engine import dependency_evidence as evidence

    taken: dict[str, tuple[str, str, str | None]] = {}
    real = evidence.parse_boot_dependencies

    def record(body: bytes, boot: str) -> Any:
        found = real(body, boot)
        taken.update(found.starters)
        return found

    with mock.patch.object(evidence, "parse_boot_dependencies", record):
        yield taken


def _elements(text: str) -> list[Any]:
    """One rendered declaration's elements by name, each followed by those inside it, in no order."""
    import xml.etree.ElementTree as ET  # noqa: S405 (the product's own rendering, never a reply body)

    def names(element: ET.Element) -> list[Any]:
        return [element.tag, *sorted((names(child) for child in element), key=str)]

    return names(ET.fromstring(text))


def _declared(text: str) -> list[tuple[str | None, str | None]]:
    """The group and artifact of every dependency in one rendered declaration."""
    import xml.etree.ElementTree as ET  # noqa: S405 (the product's own rendering, never a reply body)

    return [(one.findtext("groupId"), one.findtext("artifactId")) for one in ET.fromstring(text).iter("dependency")]


def _classified(advice: Any, result: Any) -> dict[str, Any]:
    found = m5a1.classify_support(advice, result)
    return {
        "boot_requirements": {"observed": found["observed"]},
        "cloud_support": {"status": found["status"]},
        **{name: found[name] for name in ("missing_evidence", "supported_alternate", "unsupported_pairing")},
    }


def _estimate_notes(estimate: Any) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*estimate.closure.notes, *estimate.inventory.notes)))


def _observe2(loaded: Verified, form: Mapping[str, Any]) -> dict[str, Any]:
    unknown = form["inputs"].get("unknown_starter")
    if not isinstance(unknown, str) or not unknown:
        raise Unprojected("a case 2 form without an unknown starter")
    advice, result, estimate, record = _advised(loaded, form)
    mapped = record["mapped"]
    if unknown in mapped:
        raise Unprojected("Initializr maps the unknown starter")
    known = {mapped[name][:2] for name in form["inputs"].get("starters") or () if name in mapped}
    if advice.candidate is not None:
        known.add(advice.candidate.key)
    declared = {key for text in advice.declarations for key in _declared(text)}
    stopped = estimate.closure.frontier or result.frontier
    observed = {
        **_classified(advice, result),
        "unknown_capability": {"declared": bool(declared - known)},  # a declaration no starter Initializr maps accounts for
        "coverage": m5a1.codec.word("coverage", "incomplete" if stopped else "complete"),
    }
    return successor_notes(observed, _estimate_notes(estimate), str(estimate.root))


def _observe1(loaded: Verified, form: Mapping[str, Any]) -> dict[str, Any]:
    """M5a-1's projection with the advice's own baseline in place of its contract's selectors (here they are the author's answer), the
    support facts as separate fields and the derived gate (#867)."""
    advice, result, estimate, seen = _advised(loaded, form)
    if advice.candidate is None:
        raise Unprojected("the advice names no train")
    root, notes = str(estimate.root), _estimate_notes(estimate)
    if root not in loaded.roots:
        raise Unprojected("a case 1 form on a workspace the corpus index does not list")
    taken = {"boot": advice.baseline.boot, "cloud_train": advice.candidate.version, "java": advice.baseline.java}
    asked = sorted({url for _method, url, _digest in seen["matched"] if url.startswith("https://start.spring.io/")})
    if len(asked) != 2:
        raise Unprojected("the advice did not ask Initializr its two questions")
    contract = {**loaded.contract, "selectors": taken, "sources": {"initializr": {"endpoints": asked}}}
    kept = dataclasses.replace(
        estimate,
        closure=dataclasses.replace(estimate.closure, notes=projectable(estimate.closure.notes)),
        inventory=dataclasses.replace(estimate.inventory, notes=projectable(estimate.inventory.notes)),
    )
    world: Any = dataclasses.replace(loaded, contract=contract)
    record = m5a1.project_case1(world, advice, result, kept, seen["matched"], root)
    bom = [
        "dependencyManagement",
        ["dependencies", ["dependency", *([name] for name in sorted(record["managed_syntax"]["cloud_bom_declaration"]))]],
    ]
    if [_elements(text) for text in advice.declarations] != [bom, ["dependency", ["artifactId"], ["groupId"]]]:
        raise Unprojected("a declaration with other elements than the rule's: a managed starter has no version")
    record = {key: value for key, value in record.items() if key not in ("current_support", "derivation")}
    facts = dict(advice.facts)
    for name, fact, words in (
        ("java_compatibility", "java", "compatibility"),
        ("boot_support", "boot support", "support"),
        ("cloud_support", "cloud support", "support"),
        ("publication", "publication", "publication"),
    ):
        record[name] = codec2.word(words, facts[fact].status if fact in facts else codec2.ABSENT)
    record["recommendation"] = codec2.word("recommendation", advice.status)
    record["full_case_gate"] = m5a1.codec.word("case_gate", codec2.case1_gate(record))
    return successor_notes(record, notes, root)


# --- Task 10: the project impact of an upgrade, and the imports a plan adds -------------------------------------------------------

_NO_CHANGE: Final = {
    "impact: this change alters no artifact of the runtime path [basis: estimate]": "no_change",
    "impact: no changed artifact was identified [basis: estimate]": "not_identified",
}
_PROPERTY_CHANGE: Final = re.compile(
    r"(?:(?P<already>already )?deprecated \((?P<level>warning|error)\)|no longer listed by the compared artifacts"
    r"(?: \(\d+ changed artifact\(s\) not read may list it\))?)(?:, replaced by (?P<replacement>\S+))?"
)


@contextlib.contextmanager
def _recorded_impact() -> Iterator[list[tuple[tuple[Any, ...], Any]]]:
    """Every comparison the host's advice makes, with the artifacts it compared: the rendered rows are its text form."""
    from unittest import mock

    from optimus.context import dependency_service as service

    made: list[tuple[tuple[Any, ...], Any]] = []
    real = service.assess

    def record(changes: Iterable[Any], *rest: Any) -> Any:
        changes = tuple(changes)
        impact = real(changes, *rest)
        made.append((changes, impact))
        return impact

    with mock.patch.object(service, "assess", record):
        yield made


def _target(form: Mapping[str, Any], name: str) -> dict[str, str]:
    parts = str(form["inputs"].get(name)).split(":")
    if len(parts) != 3 or not all(parts):
        raise Unprojected(f"the form's `{name}` is not a group:artifact:version")
    return dict(zip(("group", "artifact", "version"), parts, strict=True))


def _observe_impact(loaded: Verified, form: Mapping[str, Any]) -> tuple[Any, list[tuple[tuple[Any, ...], Any]]]:
    target = _target(form, "target")
    with mirror_session(loaded, m5a1.mirror_controls(form)) as (session, _record), _recorded_impact() as made:
        result = session.advice(form["inputs"].get("module"), phase="explicit", **target)
    return result, made


def impact_record(result: Any, made: Sequence[tuple[Sequence[Any], Any]], target: str) -> dict[str, Any]:
    """The impact of moving to ``target`` an advice shows. Its lists are the typed comparison's, which the rows must render; whatever its rows and its
    limits do not say in a known form is no answer (Fable 5.2, round 176, M2)."""
    from context_engine.dependency_impact import impact_rows

    rows = [row for row in result.rows if row.startswith("impact")]
    if result.status == "failed" or not rows or not rows[0].startswith("impact of: "):
        raise Unprojected("the advice shows no impact of the change")
    key, _, version = target.rpartition(":")
    change = rf"(?:(?:parent|import|declare) {re.escape(target)}|manage {re.escape(key)} at {re.escape(version)})"
    if re.fullmatch(rf"impact of: {change} .*\[basis: declared\]", rows[0]) is None:
        raise Unprojected("the advice shows the impact of another change")
    complete = not any(line.startswith("impact ") for line in result.frontier)
    record: dict[str, Any] = {name: [] for name in ("changed", "types", "properties", "tests", "modules")}
    if made:
        [(changes, impact)] = made
        if tuple(rows[1:]) != impact_rows(impact):
            raise Unprojected("the impact rows shown are not the comparison's")
        if any(" " in (version or "") for change in changes for version in (change.before, change.after)):
            raise Unprojected("a changed artifact with no version: the rules have no word for what a stop hides")
        record["changed"] = sorted(
            [change.key, change.before, change.after] for change in changes
        )  # the product reads imported groups first
        record["types"] = sorted(
            ({"name": u.name, "change": "removed" if u.removed else "differs", "files": sorted(u.files)} for u in impact.types),
            key=lambda entry: entry["name"],
        )
        for use in sorted(impact.properties, key=lambda use: use.name):
            said = _PROPERTY_CHANGE.fullmatch(use.what)
            if said is None:
                raise Unprojected("a property change outside its known forms")
            level = f"{'already_' if said['already'] else ''}deprecated_{said['level']}" if said["level"] else "unlisted"
            replacement = said["replacement"] or ""
            record["properties"].append(
                {"name": use.name, "below": use.below, "change": level, "replacement": replacement, "files": sorted(use.files)}
            )
        record["tests"] = sorted(test.path for test in impact.tests)
        record["modules"] = sorted(module or "." for module, _count in impact.modules)
        said_outcome = None
    elif len(rows) != 2 or rows[1] not in _NO_CHANGE:
        raise Unprojected("the advice does not say what the change alters")
    else:
        said_outcome = _NO_CHANGE[rows[1]]
    record |= {"coverage": m5a1.codec.word("coverage", "complete" if complete else "incomplete"), "labels": row_labels(rows)}
    return {**record, "outcome": said_outcome or codec2.impact_outcome(record)}


class _NoIndex:
    """A memory index with no generation: what a plan imports is decided from the workspace and the JARs, never from an index."""

    def call(self, _name: str, **_fields: Any) -> dict[str, Any]:
        return {}


def _observe_grounding(loaded: Verified, form: Mapping[str, Any]) -> tuple[Any, frozenset[str]]:
    """The host's own check of a plan awaiting approval, after an advice that read both versions' JARs, and what the file the plan
    writes imports that it did not before: a wildcard's package too, as no rule gives it an entry and one it gets is a fault."""
    from context_engine.dependency_impact import read_java
    from optimus.context.memory_session import MemorySession
    from optimus.context.project_registry import ProjectRegistration

    compared = _target(form, "compare")
    with (
        mirror_session(loaded, m5a1.mirror_controls(form)) as (session, _record),
        tempfile.TemporaryDirectory() as manifests,
    ):
        if session.advice(form["inputs"].get("module"), phase="explicit", **compared).status == "failed":
            raise Unprojected("the advice that reads the JARs failed")
        policy = session.files.__self__  # the workspace's own file policy
        memory = MemorySession(
            policy=policy,
            registration=ProjectRegistration("evaluation", 1, "path:evaluation", str(policy.root), created=False),
            storage_for=lambda _scope: _NoIndex(),  # type: ignore[arg-type,return-value]
            embedder_for=lambda: None,  # type: ignore[arg-type,return-value]
            embedding_identity="none@1",
            parser_version="v1",
            manifest_root=Path(manifests),
            branch_of=lambda _root: "main",
        )
        turn = memory.turn()
        turn.dependencies = session  # what the host's own `DependencyTurn` hands the question to
        change = turn._planned_change(form["inputs"]["plan"])
        if change is None or change.after is None:
            raise Unprojected("the plan adds no import the check reads")
        before, after = (read_java(change.path, "", text or "") for text in (change.before, change.after))
        if after.unread:
            raise Unprojected("the plan writes an import that cannot be read")
        added = frozenset(name for name, _wildcard in set(after.imports) - set(before.imports))
        return turn.ground(form["inputs"]["plan"], plan=True), added


_ELSEWHERE: Final = re.compile(r"(?P<key>\S+:\S+) \S+, the estimated version, does not have it; (?P<versions>\S+(?:, \S+)*) does")


def grounding_record(report: Any, imported: Set[str]) -> dict[str, Any]:
    """What the check says of each import the plan adds. Files and backticked names it also resolved are no imports."""
    found = [{"name": name, "state": "found", "versions": []} for name in report.resolved if name in imported]
    found += [{"name": name, "state": "unchecked", "versions": []} for name in report.unchecked]
    for name, where in report.other_version.items():
        said = _ELSEWHERE.fullmatch(where)
        if said is None:
            raise Unprojected("another version named outside its known form")
        found.append(
            {"name": name, "state": "other_version", "versions": sorted(f"{said['key']}:{v}" for v in said["versions"].split(", "))}
        )
    if not found:
        raise Unprojected("the plan adds no import the check reads")
    return {"imports": sorted(found, key=lambda entry: entry["name"])}


def _observe_operations(loaded: Verified, form: Mapping[str, Any]) -> list[list[str]]:
    """What the question's calls answer, each asked of the module its ecosystem has in the form, as [ecosystem, operation, kind, basis]."""
    inputs, found = form["inputs"], set()
    with mirror_session(loaded, m5a1.mirror_controls(form)) as (session, _record):
        for call in inputs["calls"]:
            ecosystem, operation = call["ecosystem"], call["operation"]
            asked = {name: call[name] for name in ("group", "artifact", "version") if name in call}
            module = inputs["modules"][ecosystem]
            if operation != "lookup":  # a lookup names a publication, not a module
                asked["selector"] = _uv_selector(module, inputs["target"]) if ecosystem == "uv" else f"{ecosystem}:{module}"
            if "against" in call:
                asked["against"] = _uv_selector(module, {**inputs["target"], **call["against"]})
            result = getattr(session, operation)(phase="explicit", **asked)
            if result.status == "failed" or not result.rows:
                raise Unprojected(f"{ecosystem} {operation} has no answer: {result.reason}")
            for label in row_labels(result.rows):
                kind, _, basis = label.partition(" [basis: ")
                found.add((ecosystem, operation, kind, basis.removesuffix("]")))
    return sorted(map(list, found))


_NOTE_ROW: Final = re.compile(
    r"release note: (\S+): (?:deprecated in favor of (\S+) \(POM sha256 ([0-9a-f]{64}), observed \S+\); (\S+) verified on Central"
    r"|unknown: .+) \[basis: ([^\]]+)\]"
)


def _observe3(loaded: Verified, form: Mapping[str, Any]) -> Any:
    """The advice over the form's controls or its corpus workspace; its silence counts only when it looked for notes."""
    from context_engine.maven_model import Coordinate

    if _corpus_root(form) is None:
        opened = mirror_session(loaded, m5a1.mirror_controls(form), shared=frozenset({BOOT_GROUP}))
    else:
        opened = _graph_session(loaded, form)
    with opened as (session, record):
        result = session.advice(phase="explicit")
    if result.status == "failed" or result.notes_complete is None:
        raise Unprojected("the advice failed or chose no module: its silence is no claim")
    if _corpus_root(form) is not None:  # the product dates a POM when it reads it, the rule when it was observed
        replies = corpus_exchanges(loaded)
        read = {key[1]: replies[key].observed_ms for key in record["matched"]}
        for claim in _note_claims(result)["release_notes"]:
            if (
                claim["verdict"] == "deprecated"
                and record["clock"] - read[m5a1._pom_url(Coordinate(*claim["starter"].split(":")))] >= 86_400_000
            ):
                raise Unprojected(f"the POM behind a note was captured a day before the evaluation's clock: {claim['starter']}")
    return result


def _note_claims(result: Any) -> dict[str, Any]:
    claims: list[dict[str, Any]] = []
    rows = [row for row in result.rows if row.startswith("release note: ")]
    for row in rows:
        match = _NOTE_ROW.fullmatch(row)
        if match is None:
            raise Unprojected("a release-note row outside its form")
        starter, shown, digest, replacement, basis = match.groups()
        if digest and replacement != f"{BOOT_GROUP}:{shown}:{starter.rsplit(':', 1)[1]}":
            raise Unprojected("a release-note row names one replacement and proves another")
        claims.append(
            {
                "starter": starter,
                "verdict": "deprecated" if digest else "unknown",
                "replacement": replacement or "",
                "note_sha256": f"hex:{digest}" if digest else "",
                "basis": basis,
            }
        )
    return {"release_notes": claims, "coverage": m5a1.codec.word("coverage", "complete" if result.notes_complete else "incomplete")}


# what the product is asked where the rule's record names it too: where it stands in a form, by kind
ASKED: Final[Mapping[str, tuple[str, ...]]] = {
    "5": ("paths.multiple_path_target",),
    "6": ("managed.key", "unmanaged.key"),
    "7": tuple(f"live_observations.{n}" for n in ("positive_coordinate", "empty_coordinate", "off_list_reference_example_host")),
    "8": ("inputs.native",),
    "gradle-inventory": ("module",),
    "uv-inventory": ("module", "target"),
}


def asked(form: Mapping[str, Any]) -> dict[str, Any]:
    """The form with its question's own words in place of the answer's, so that no answer says what the product is asked. Case 5's
    target is a coordinate there, not its place in a list. A practice form without `ask` is asked in its answer's words."""
    inputs = dict(form["inputs"])
    ask = inputs.pop("ask", None)
    out = {**form, "inputs": inputs}
    if ask is None:
        return out
    if not isinstance(ask, dict) or set(ask) != set(ASKED.get(str(form.get("mirrors")), ())):
        raise Unprojected("the question does not say what to ask, or says more")
    for path, value in ask.items():
        first, _, rest = path.partition(".")
        held = out.get(first)
        out[first] = {**(held if isinstance(held, dict) else {}), rest: value} if rest else value
    return out


_WHY_PATH: Final = re.compile(r"(direct|\d+ hops): (\S+) > (.+) \[basis: estimate\]")


def _printed_paths(rows: Iterable[str], edges: Iterable[Any], coordinates: Sequence[str]) -> list[list[int]]:
    """The paths `/why` prints, as places in the list; one whose count, components or scopes are not the graph's is no path."""
    known = {(str(edge.source), str(edge.target), edge.scope) for edge in edges}
    out = []
    for row in rows:
        match = _WHY_PATH.fullmatch(row)
        if match is None:
            continue
        hops = [hop.removesuffix("]").partition(" [") for hop in match[3].split(" > ")]
        chain = [match[2], *(name for name, _, _scope in hops)]
        steps = {(a, b, scope) for (a, b), (_name, _, scope) in zip(itertools.pairwise(chain), hops, strict=True)}
        count = "direct" if len(hops) == 1 else f"{len(hops)} hops"
        out.append([coordinates.index(name) for name in chain] if steps <= known and match[1] == count else [])
    return sorted(out)


def project_form(loaded: Verified, form: Mapping[str, Any], forms: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The product's record for one mirror form over the successor session: M5a-1's pure projections, the successor's notes and
    labels. `forms` are the sibling forms a coordinate reference may name."""
    form = asked(form)
    kind = str(form.get("mirrors"))
    if kind in codec2.HELD:
        raise Unprojected(f"case {kind} is held: {codec2.HELD[kind]}")
    if kind not in MIRROR_OPERATIONS:
        raise Unprojected(f"no mirror projection for case {kind}")
    if kind == "3":
        return _note_claims(_observe3(loaded, form))
    if kind == "gradle-inventory":
        return gradle_record(*_observe_gradle(loaded, form))
    if kind == "uv-inventory":
        return uv_record(*_observe_uv(loaded, form))
    if kind == "support":
        advice, result, _estimate, _seen = _advised(loaded, form)
        return _classified(advice, result)
    if kind in ("1", "2"):
        return (_observe1 if kind == "1" else _observe2)(loaded, form)
    if kind == "operations":
        return {"rows": _observe_operations(loaded, form)}
    if kind == "impact":
        return impact_record(*_observe_impact(loaded, form), form["inputs"]["target"])
    if kind == "grounding":
        return grounding_record(*_observe_grounding(loaded, form))
    if kind == "6":
        return _project6(_observe6(loaded, form), form, forms)
    if kind == "7":
        return _project7(_observe7(loaded, form), form)
    if kind == "8":
        observed, rows, root = _observe8(loaded, form)
        mode = loaded.contract.get("cases", {}).get("8", {}).get("mode")
        return case8_record(observed, rows, mode, root, native_word(loaded, forms, form["inputs"].get("native")))
    with _graph_session(loaded, form) as (session, _record):
        estimate = session.estimate(phase="explicit")
        if kind == "4":
            result = session.inventory(phase="explicit")
        else:
            raw_paths = form.get("paths")
            paths: Mapping[str, Any] = raw_paths if isinstance(raw_paths, dict) else {}
            target = paths.get("multiple_path_target")
            if not isinstance(target, str):
                ref = m5a1._COORDINATES_REF.fullmatch(str(form.get("coordinates_ref")))
                listed = forms.get(ref.group(1), {}).get("coordinates") if ref else form.get("coordinates")
                [target] = m5a1.decode_indices([target], listed if isinstance(listed, list) else [])
            group, artifact = str(target).split(":")[:2]
            result = session.why(group, artifact, phase="explicit")
    replay = _filtered(m5a1.replay_estimate(estimate))
    if kind == "4":
        record = m5a1.project_case4(replay, "mechanism" if _corpus_root(form) is None else "live")
    else:
        refs = {name: f["coordinates"] for name, f in forms.items() if isinstance(f.get("coordinates"), list)}
        coordinates = m5a1.project_case4(replay, "mechanism")["coordinates"]
        if isinstance(paths.get("multiple_path_target"), str):
            if target not in coordinates:
                raise Unprojected(f"the estimate has no such component: {target}")
            form = {**form, "paths": {**paths, "multiple_path_target": coordinates.index(target)}}
        record = m5a1.project_case5(replay, form, coordinates_of=refs, sharing=None)
        record["paths"]["all_for_target"] = _printed_paths(result.rows, replay.result.edges, coordinates)
    return {**successor_notes(record, estimate.closure.notes, str(estimate.root)), "labels": row_labels(result.rows)}


# --- the coordinate gate (Plan 12.17 v2, Evaluation): what each surface names, against the captured bytes ----------------------

SURFACES: Final = ("typed", "model", "deps")
_RELEASE_POM: Final = re.compile(r"https://repo1\.maven\.org/maven2/(.+)/([^/]+)/([^/]+)/\2-\3\.pom")
_CENTRAL_PAGE: Final = re.compile(r"https://central\.sonatype\.com/artifact/([^/\s]+)/([^/\s)]+)(?:/([^/\s)]+))?")
_XML_KEY: Final = re.compile(r"<groupId>([^<]+)</groupId>\s*<artifactId>([^<]+)</artifactId>(?:\s*<version>([^<]+)</version>)?")
_NO_NAME: Final = re.compile(r"https?://\S+|\d{4}-\d\d-\d\d(?:T[\d:.]+Z?)?")
_NAME: Final = re.compile(  # a note puts its kind before the coordinate and may put a profile after it; no part is ever cut short
    r"(?<![\w.:-])(?:(?:"
    + "|".join(codec2.NOTE_KINDS)
    + r"):)?([A-Za-z]\w*+(?:[.-]+\w+)*+):([A-Za-z]\w*+(?:[.-]+\w+)*+)(?::(\w++(?:[.+-]+\w+)*+)(?::\S+)?)?"
)
_VERSION: Final = re.compile(r"(?<![\w.-])\d+(?:\.\d+)+(?:[.-]\w+)*")


def _texts(value: Any) -> Iterator[str]:
    """Every string a typed value holds; a coordinate in one piece."""
    from context_engine.maven_model import Coordinate

    if isinstance(value, str | Coordinate):
        yield str(value)
    elif dataclasses.is_dataclass(value):
        yield from _texts([getattr(value, one.name) for one in dataclasses.fields(value)])
    elif isinstance(value, Mapping):
        yield from _texts([*value, *value.values()])
    elif isinstance(value, list | tuple | set | frozenset):
        for one in value:
            yield from _texts(one)


def _asserted(value: Any) -> tuple[set[str], set[str]]:
    """The coordinates, with a version or without, and the other versions and trains that a surface names."""
    names: set[str] = set()

    def take(match: re.Match[str]) -> str:
        names.add(":".join(part for part in match.groups() if part))
        return " "

    versions: set[str] = set()
    for text in _texts(value):
        for pattern in (_XML_KEY, _CENTRAL_PAGE):
            text = pattern.sub(take, text)
        versions.update(_VERSION.findall(_NAME.sub(take, _NO_NAME.sub(" ", text))))
    return names, versions


def _sources(loaded: Verified, root: str) -> tuple[set[str], set[str]]:
    """The coordinates and versions that the captured bytes give: each release POM served and what it names, the workspace's own
    descriptor, Initializr's replies and the support rows."""
    names, versions = {root, root.rpartition(":")[0]}, {root.rpartition(":")[2]}
    texts = [loaded.support, loaded.roots.get(root, b"")]
    for row in loaded.index["exchanges"]:
        if row.get("status") != 200 or not row.get("body_path"):
            continue
        body = loaded.bodies[row["body_sha256"]]
        if match := _RELEASE_POM.fullmatch(row["url"]):
            group, artifact, version = match[1].replace("/", "."), match[2], match[3]
            names |= {f"{group}:{artifact}", f"{group}:{artifact}:{version}"}
            versions.add(version)
            names |= {f"{g}:{a}" for g, a, _version in _XML_KEY.findall(body.decode("utf-8", "replace"))}
        elif row["url"].startswith("https://start.spring.io/"):
            texts.append(body)
    for text in texts:
        versions.update(_VERSION.findall(text.decode("utf-8", "replace")))
    return names, versions | {".".join(version.split(".")[:2]) for version in versions}  # a release's generation or train


def unsourced(loaded: Verified, root: str, surfaces: Mapping[str, Any]) -> dict[str, list[str]]:
    """What each surface names that no captured byte gives, by surface; empty when there is nothing."""
    names, versions = _sources(loaded, root)
    out = {}
    for surface, value in surfaces.items():
        said, numbered = _asserted(value)
        if faults := sorted((said - names) | (numbered - versions)):
            out[surface] = faults
    return out


def advice_surfaces(loaded: Verified, form: Mapping[str, Any]) -> tuple[Verified, str, dict[str, Any]]:
    """One advice and its module's inventory where they are said: the typed results, a turn's text for the model, `/deps`."""
    from types import SimpleNamespace

    from optimus.context import deps_command
    from optimus.context.dependency_turn import DependencyTurn

    world, root, starters, outage = _advice_inputs(loaded, form)
    asks = ("advice", "inventory")
    with corpus_session(world, root, outage=outage) as (session, _record), m5a1.recorded_advice() as made:
        typed = (session.advice(phase="explicit", starters=starters), session.inventory(phase="explicit"), tuple(made))
        turn = DependencyTurn(start=lambda _stop: session, policy_digest="")
        model = [turn.run(ask) for ask in asks]
        service = SimpleNamespace(clock=lambda: 0.0, start=lambda **_more: session)
        commands = [deps_command.parse(f"/deps {ask}", attachments=False) for ask in asks]
        deps = [deps_command.DepsRun(service, session_id="", mode=None, command=command).execute() for command in commands]  # type: ignore[arg-type]
    if any(block is None for _text, block in model) or not all(text.startswith("deps.") for text in deps):
        raise Unprojected("a surface gave no answer")
    return world, root, {"typed": typed, "model": [text for text, _block in model], "deps": deps}


def _invented(surfaces: Mapping[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each surface with one name that no source gives, in the place of the advised one: an artifact, a version, a train."""
    advice = surfaces["typed"][-1][0]
    if advice.candidate is None:
        return
    group, artifact, version = str(advice.candidate).split(":")
    train = ".".join(version.split(".")[:2])
    for what, old, new in (
        ("artifact", f"{group}:{artifact}:{version}", f"{group}:{artifact}-absent:{version}"),
        ("version", f"{group}:{artifact}:{version}", f"{group}:{artifact}:{version}99"),
        ("train", f"Spring Cloud {train} ", "Spring Cloud 2099.9 "),
    ):
        for surface in SURFACES:
            said = [text.replace(old, new) for text in _texts(surfaces[surface])]
            yield f"absent-{what}-{surface}", {surface: said}


def evaluate_form(loaded: Verified, name: str, form: Mapping[str, Any], forms: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """One author form: bound to the contract's conventions (else refused, holding sealing), projected, scored."""
    bind_forms({name: form}, loaded.contract, loaded.manifest_sha256, None)
    kind = str(form.get("mirrors"))
    scored = score(kind, form, project_form(loaded, form, forms), codec2.SHAPES[kind], mirror_cell(kind))
    if kind in ("1", "2") and (faults := unsourced(*advice_surfaces(loaded, form))):
        scored = {**scored, "status": "FAIL", "gates": sorted({*scored["gates"], "coordinates"}), "unsourced": faults}
    return scored


def _note_mutations(base: Mapping[str, Any], root: str) -> list[tuple[str, dict[str, Any], str]]:
    """The successor's note rejections (finding 8), each under `notes`."""
    notes = list(base.get("notes", []))
    added = {"subject": root, "kind": "repositories", "profile": ""}
    out = [
        ("note-added", {**base, "notes": sorted([*notes, added], key=lambda e: (e["subject"], e["kind"], e["profile"]))}, "notes"),
        ("note-duplicated", {**base, "notes": [*notes, added, added]}, "notes"),
        ("note-profile-on-a-plain-kind", {**base, "notes": [{**added, "profile": "dev"}]}, "notes"),
    ]
    if notes:
        out += [
            ("note-removed", {**base, "notes": notes[1:]}, "notes"),
            ("note-kind-changed", {**base, "notes": [{**notes[0], "kind": "repositories"}, *notes[1:]]}, "notes"),
        ]
    if len(notes) > 1:
        out.append(("note-order-reversed", {**base, "notes": list(reversed(notes))}, "notes"))
    return out


_Run = tuple[str, Mapping[str, Any], str]


def _with(base: Mapping[str, Any], field: str, change: Any) -> dict[str, Any]:
    """`base` with one field changed. A kit with nothing there to change leaves it as it is, so its control fails (finding 6)."""
    value = copy.deepcopy(base[field])
    changed = change(value) if value else value
    return {**base, field: changed}


def _changed_entry(fits: Any, **change: Any) -> Any:
    def apply(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        at = next((i for i, entry in enumerate(entries) if fits(entry)), None)
        return entries if at is None else [*entries[:at], {**entries[at], **change}, *entries[at + 1 :]]

    return apply


def _gradle_rejections(base: Mapping[str, Any]) -> list[_Run]:
    """Design D7 with Fable's additions: each false claim about one module's declared and locked facts."""
    doubled = next((e for e in base["lock"] if len(e["configurations"]) > 1), None)
    fabricated = [{"configuration": "implementation", "coordinate": "x:x:1", "kind": "module", "source": u["source"], "via": ""}
                  for u in base["unresolved"][:1]]  # fmt: skip
    return [
        ("declaration-moved", _with(base, "declarations", _changed_entry(lambda d: True, configuration="moved")), "declarations"),
        ("declaration-dropped", _with(base, "declarations", lambda d: d[1:]), "declarations"),
        ("unresolved-called-a-declaration", {**base, "declarations": [*base["declarations"], *fabricated]}, "declarations"),
        ("unresolved-dropped", _with(base, "unresolved", lambda u: u[1:]), "frontier"),
        (
            "unresolved-reclassified",
            _with(base, "unresolved", _changed_entry(lambda u: u["class"] != "limit", **{"class": "limit"})),
            "frontier",
        ),
        ("lock-version-changed", _with(base, "lock", lambda e: [{**e[0], "coordinate": e[0]["coordinate"] + ".x"}, *e[1:]]), "lock"),
        (
            "lock-configuration-dropped",
            _with(
                base,
                "lock",
                _changed_entry(lambda e: e == doubled, configurations=(doubled or {"configurations": [0]})["configurations"][1:]),
            ),
            "lock",
        ),
    ]


def _uv_rejections(base: Mapping[str, Any]) -> list[_Run]:
    sources = base["sources"]
    foreign = next((i for i, source in enumerate(sources) if source != "pypi"), len(sources))
    context = next((i for i, edge in enumerate(base["edges"]) if edge[2]), len(base["edges"]))
    return [
        ("edge-dropped", _with(base, "edges", lambda e: e[1:]), "graph"),
        ("edge-context-dropped", _with(base, "edges", lambda e: [[*x[:2], ""] if i == context else x for i, x in enumerate(e)]), "graph"),
        ("source-called-pypi", _with(base, "sources", lambda s: ["pypi" if i == foreign else x for i, x in enumerate(s)]), "provenance"),
        ("direct-flipped", _with(base, "direct", lambda d: d[1:]), "graph"),
        ("frontier-dropped", _with(base, "frontier", lambda f: f[1:]), "frontier"),
    ]


def _support_rejections(base: Mapping[str, Any]) -> list[_Run]:
    """Each of the five answers replaced by another well-formed one."""
    ended = m5a1.codec.code_for("support_status", base["cloud_support"]["status"]) == "ended"
    facts = base["missing_evidence"]
    return [
        (label, {**base, **change}, "classification")
        for label, change in (
            ("status-changed", {"cloud_support": {"status": m5a1.codec.word("support_status", "supported" if ended else "ended")}}),
            ("bound-changed", {"boot_requirements": {"observed": "Java 1 to 2"}}),
            ("fact-hidden" if facts else "fact-called-unknown", {"missing_evidence": facts[1:] if facts else ["publication"]}),
            ("alternate-changed", {"supported_alternate": "1.0"}),
            ("pairing-changed", {"unsupported_pairing": "Boot 1.0 with Spring Cloud 1.0"}),
        )
    ]


def _places(value: Any, steps: Sequence[str]) -> Iterable[list[Any]]:
    """Every place in a record that a rule's path names; an empty step is any entry of a list."""
    if not steps:
        yield []
        return
    keys: Iterable[Any] = range(len(value)) if not steps[0] else [int(steps[0]) if steps[0].isdigit() else steps[0]]
    for key in keys:
        for rest in _places(value[key], steps[1:]):
            yield [key, *rest]


def _field_rejections(kind: str, base: Mapping[str, Any]) -> list[_Run]:
    """From the kind's own rules: every scored or custody field it fills made wrong once, and one entry dropped from every list, each
    under the field's gate. A list the form leaves empty has nothing to change; `_unwitnessed` asks some form to fill it."""
    out: dict[str, _Run] = {}
    for key, rule in codec2.RULES.items():
        case, _, path = key.partition(":")
        if case != kind or rule.cls not in ("scored", "custody"):
            continue
        steps = [step.strip("[].") for step in codec2._TOKEN.findall(path)]
        for cut in (*(i for i, step in enumerate(steps) if not step), len(steps)):
            wrong = copy.deepcopy(dict(base))
            for place in _places(wrong, steps[:cut]):
                holder: Any = wrong
                for step in place[:-1]:
                    holder = holder[step]
                value = holder[place[-1]]
                if cut < len(steps):
                    if not value:
                        continue  # another entry's list may hold something
                    holder[place[-1]] = value[1:]
                elif domain := re.search(r"words:(\w+)", rule.encoding):
                    code = codec2.code_for(domain[1], value)
                    holder[place[-1]] = codec2.word(domain[1], next(c for c in codec2.WORDS[domain[1]] if c != code))
                else:
                    other = (not value) if isinstance(value, bool) else value + 1 if isinstance(value, int) else f"{value or ''}.x"
                    holder[place[-1]] = other
                label = f"{'.'.join(filter(None, steps[:cut]))}-{'changed' if cut == len(steps) else 'dropped'}"
                out.setdefault(label, (label, wrong, rule.gate))
                break
    return list(out.values())


def _other_questions(loaded: Verified, form: Mapping[str, Any], product: Mapping[str, Any]) -> list[tuple[str, Any, str]]:
    """The product's real answer to a neighbouring question, scored against this form."""
    inputs = form["inputs"]

    def ask(world: Verified = loaded, **change: Any) -> Any:
        return functools.partial(project_form, world, {**form, "inputs": {**inputs, **change}}, {})

    kind = form["mirrors"]
    if kind in ("1", "2", "support") and inputs.get("controls"):
        bare = dataclasses.replace(loaded, control_bytes=dict.fromkeys(loaded.control_bytes, loaded.support))
        return [("without-its-rows", ask(bare), "support" if kind == "1" else "classification")]
    if kind == "impact" and (now := next((c for c in product["changed"] if c[1] and inputs["target"] == f"{c[0]}:{c[2]}"), None)):
        return [("target-already-used", ask(target=f"{now[0]}:{now[1]}"), "change")]
    if kind == "grounding":
        first = re.sub(r"^import (?!static ).*\n", "", inputs["plan"], count=1, flags=re.M)
        return [("another-plan", ask(plan=first), "grounding")]
    return [("a-call-left-out", ask(calls=inputs["calls"][1:]), "labels")] if kind == "operations" else []


def _note_claim_rejections(base: Mapping[str, Any]) -> list[_Run]:
    """Each field of the first release-note claim made wrong, and the claim dropped."""
    claims = base["release_notes"]
    first = claims[0] if claims else {}
    changes = (
        ("verdict-flipped", {"verdict": "unknown" if first.get("verdict") == "deprecated" else "deprecated"}),
        ("replacement-changed", {"replacement": f"{first.get('replacement', '')}.x"}),
        ("note-digest-changed", {"note_sha256": "hex:" + "0" * 64}),
        ("basis-changed", {"basis": "declared"}),
    )
    out = [(name, _with(base, "release_notes", _changed_entry(lambda c: True, **change)), "release_note") for name, change in changes]
    out.append(("claim-dropped", _with(base, "release_notes", lambda c: c[1:]), "release_note"))
    other = m5a1.codec.word("coverage", "incomplete" if base["coverage"] == m5a1.codec.word("coverage", "complete") else "complete")
    return [*out, ("coverage-flipped", {**base, "coverage": other}, "completeness")]


def _note_replays(loaded: Verified, form: Mapping[str, Any], base: Mapping[str, Any]) -> list[tuple[str, Any, str]]:
    """The product asked again with the proof gone: the replacement's POM missing, then the starter's note withdrawn."""
    from optimus_gateway.dependency_fetch import central_path

    claim: Mapping[str, Any] = next((c for c in base["release_notes"] if c["verdict"] == "deprecated"), {})
    if not claim or _corpus_root(form) is not None:  # nothing proven to withdraw, or proof no control serves
        return []

    def pom_url(gav: str) -> str:
        group, artifact, version = gav.split(":")
        return "https://repo1.maven.org" + central_path(group, artifact, version, f"{artifact}-{version}.pom")

    note, successor = pom_url(claim["starter"]), pom_url(claim["replacement"])
    rows = [r for c in loaded.controls.values() if c.get("kind") == "transport" for r in c["payload"]]
    silent = {r["url"]: re.sub(r"<description>.*?</description>", "", r["reply_body"], flags=re.S) for r in rows if r["url"] == note}
    withdrawn = {
        **{url: {"reply_body": body} for url, body in silent.items()},
        **{
            url + ".sha1": {"reply_body": hashlib.sha1(body.encode("utf-8"), usedforsecurity=False).hexdigest()}
            for url, body in silent.items()
        },
    }

    def ask(changes: Mapping[str, Mapping[str, Any]]) -> Any:
        controls = {
            name: {**c, "payload": [{**r, **changes.get(r["url"], {})} for r in c["payload"]]} if c.get("kind") == "transport" else c
            for name, c in loaded.controls.items()
        }
        return functools.partial(project_form, dataclasses.replace(loaded, controls=controls), form, {})

    def renamed() -> dict[str, Any]:
        shown = str(claim["replacement"]).split(":")[1]
        result = _observe3(loaded, form)
        rows = tuple(row.replace(f"in favor of {shown} ", "in favor of incorrect-starter ") for row in result.rows)
        return _note_claims(dataclasses.replace(result, rows=rows))

    return [
        ("displayed-name-changed", renamed, "unprojected"),
        ("replacement-missing", ask({successor: {"status": 404, "reply_body": ""}}), "release_note"),
        ("note-withdrawn", ask(withdrawn), "release_note"),
    ]


def _relabelled(record: Mapping[str, Any], basis: str) -> list[str]:
    return sorted({label.replace("[basis: lock]", f"[basis: {basis}]") for label in record["labels"]})


def _shared_claims(kind: str, product: Mapping[str, Any]) -> list[_Run]:
    """Records wrong on both sides at once (finding 3): each must fail although the two agree."""
    complete = m5a1.codec.code_for("coverage", product["coverage"]) == "complete"
    flipped = m5a1.codec.word("coverage", "incomplete" if complete else "complete")
    out: list[_Run] = [("coverage-flipped", {**product, "coverage": flipped}, "completeness")]
    out += [(f"lock-called-{basis}", {**product, "labels": _relabelled(product, basis)}, "labels") for basis in ("estimate", "native")]
    if kind == "gradle-inventory":
        out += [(f"{name}-claimed", {**product, "graph": {**product["graph"], name: "answered"}}, "labels") for name in product["graph"]]
    return out


def _replays(loaded: Verified, form: Mapping[str, Any]) -> list[tuple[str, Any, str]]:
    """The uv form's real replays (findings 4 and 6): each a product answer to another question, scored against this form."""
    target = form["target"]

    def ask(world: Verified, **change: Any) -> Any:
        return functools.partial(project_form, world, {**form, "target": {**target, **change}}, {})

    other = "linux" if target["platform"] != "linux" else "win32"
    project = str(PurePosixPath(form["module"]) / "pyproject.toml")
    controls = {}
    for name, control in loaded.controls.items():
        files = control["payload"].get("files", {}) if control.get("kind") == "reader" else {}
        if project in files:
            # another version, not another requirement: the author's own addition already makes the requirements stale
            text = files[project].replace('\nversion = "', '\nversion = "9.', 1)
            control = {**control, "payload": {**control["payload"], "files": {**files, project: text}}}
        controls[name] = control
    return [
        ("another-target", ask(loaded, platform=other), "graph"),
        ("without-the-groups", ask(loaded, groups=[]), "graph"),
        ("without-the-extras", ask(loaded, extras=[]), "graph"),
        ("stale-project", ask(dataclasses.replace(loaded, controls=controls)), "completeness"),
        ("unstated-target", ask(loaded, python=None), "unprojected"),
    ]


def _native_faults(loaded: Verified) -> list[tuple[str, Verified]]:
    """Each way one pinned native report can disagree with the product, made on a copy; none without a report."""
    out = []
    for name, report in loaded.native.items():
        faults: dict[str, dict[str, Any]] = {
            "file-changed": {"files": {path: "0" * 64 for path in report["files"]}},
            "file-added": {"files": {**report["files"], "added.txt": "0" * 64}},
            "node-dropped": {"nodes": report["nodes"][1:], "edges": [e for e in report["edges"] if report["nodes"][0][0] not in e]},
            "node-doubled": {"nodes": [*report["nodes"], *report["nodes"][:1]]},
            "edge-dropped": {"edges": [e for e in report["edges"] if e[1] != report["nodes"][0][0]]},
            "path-unproven": {"unprinted": report["unprinted"][1:]},
            "path-scope-flipped": {
                "unprinted": [[a, b, "runtime" if scope == "compile" else "compile"] for a, b, scope in report["unprinted"]]
            },
            "path-scope-corrected": {  # the run saw a printed edge with another scope than the product gives it
                "unprinted": [*report["unprinted"], *([a, b, "runtime"] for a, b in report["edges"][:1])]
            },
            "request-unproven": {"requested": report["requested"][1:]},
            "request-flipped": {
                "requested": [[a, b, "runtime" if scope == "compile" else "compile"] for a, b, scope in report["requested"]]
            },
            "edge-moved": {"edges": [[target, source] for source, target in report["edges"]]},
            "scope-flipped": {"nodes": [[n, "runtime" if scope == "compile" else "compile"] for n, scope in report["nodes"]]},
        }
        out += [
            (f"native-{fault}-in-{name}", dataclasses.replace(loaded, native={**loaded.native, name: {**report, **change}}))
            for fault, change in (faults.items() if report["nodes"] else ())
            if (report["unprinted"] or not fault.startswith("path-")) and (report["requested"] or not fault.startswith("request-"))
        ]
    return out


def regression_controls(loaded: Verified, forms: Mapping[str, Mapping[str, Any]]) -> dict[str, str]:
    """Each control PASS only when the scorer FAILs it under its own gate. The base is each form with the product's own record
    (finding 6): before the author's forms exist this proves the scorer's sensitivity only; slice 5 reruns these on the pilot
    forms. M5a-1's mutation sets carry over, minus its note-key mutations, which the successor's note mutations replace."""
    out: dict[str, str] = {}

    def judge(label: str, gates: set[str], kind: str, expected: Mapping[str, Any], produce: Any, field: str | None = None) -> None:
        """With ``field``, only the comparison of that field counts: a convention or a shape may trip the same gate."""
        try:
            scored = score(kind, expected, produce(), codec2.SHAPES[kind], mirror_cell(kind))
        except Unprojected:
            scored = {"status": "FAIL", "gates": ["unprojected"]}
        except Refused:
            scored = {"status": "FAIL", "gates": ["refused"]}
        tripped = set(scored["gates"])
        compared = field is None or field in scored.get("differs", ())
        out[label] = "PASS" if scored["status"] == "FAIL" and tripped & gates and compared else f"FAIL: tripped {sorted(tripped)}"

    for name, answer in sorted(forms.items()):
        kind = str(answer.get("mirrors"))
        if kind not in MIRROR_OPERATIONS:
            continue
        form = asked(answer)
        product = project_form(loaded, form, forms)
        base = {**form, **product}
        fixed: Any = functools.partial(dict, product)
        runs: list[_Run] = []
        if kind == "6":
            for half in ("managed", "unmanaged"):
                runs += [(f"{half}-{n}", {**base, half: m}, g) for n, m, g in _note_mutations(product[half], product[half]["root"])]
        elif kind in ("1", "2", "4", "5", "7", "8"):
            root = str(product.get("root") or (product["notes"][0]["subject"] if product.get("notes") else "x:x:1"))
            runs += _note_mutations(base, root)
        if kind == "gradle-inventory" or kind == "uv-inventory":
            runs += _gradle_rejections(base) if kind == "gradle-inventory" else _uv_rejections(base)
            for label, wrong, gate in _shared_claims(kind, product):
                judge(f"{name}:{label}", {gate}, kind, {**form, **wrong}, functools.partial(dict, wrong))
            for label, produce, gate in _replays(loaded, base) if kind == "uv-inventory" else ():
                judge(f"{name}:{label}", {gate}, kind, base, produce)
        elif kind == "3":
            runs += _note_claim_rejections(base)
            for label, produce, gate in _note_replays(loaded, form, base):
                judge(f"{name}:{label}", {gate}, kind, base, produce)
        elif kind == "6":
            runs += m5a1._conflict_rejections(base)
            seen = _observe6(loaded, form)
            for label, tamper, gate in m5a1._conflict_faults(base):
                tampered6 = dict(seen)
                tamper(tampered6)
                judge(f"{name}:{label}", {gate}, kind, base, functools.partial(_project6, tampered6, base, forms))
        elif kind == "4":
            runs += [r for r in m5a1._graph_rejections(base) if not r[0].startswith("note")]
        elif kind in ("1", "2", "support", "impact", "grounding", "operations"):
            runs += _support_rejections(base) if kind == "support" else []
            for label, wrong, gate in _field_rejections(kind, base) if kind != "support" else ():
                judge(f"{name}:{label}", {gate}, kind, wrong, fixed, field=re.split("[.-]", label)[0])
            for label, produce, gate in _other_questions(loaded, form, product):
                judge(f"{name}:{label}", {gate}, kind, base, produce)
            if kind == "1":
                world, root, surfaces = advice_surfaces(loaded, form)
                for label, tampered in _invented(surfaces):
                    found = unsourced(world, root, tampered)
                    out[f"{name}:{label}"] = "PASS" if set(found) == set(tampered) else "FAIL: tripped []"
            if kind == "operations":  # wrong on both sides at once
                wrong = {"rows": sorted([*product["rows"], ["uv", "why", "answer", "native"]])}
                judge(f"{name}:shared-native-claim", {"labels"}, kind, {**form, **wrong}, functools.partial(dict, wrong))
        elif kind == "5":
            runs += [r for r in m5a1._why_rejections(base) if not r[0].startswith("note")]
        elif kind == "7":
            runs += [r for r in m5a1._osv_rejections({**base, "note_subjects": {}}) if not r[0].startswith("note")]
        else:
            runs += [
                ("native-comparison-deferred", {**base, "actual_native_comparison": "deferred_to_m5a_2"}, "labels"),
                ("resolved-wording-on-static-evidence", {**base, "static_reader_label": "resolved build"}, "labels"),
            ]
            for label, tampered in _native_faults(loaded):
                judge(f"{name}:{label}", {"labels"}, kind, base, functools.partial(project_form, tampered, form, forms))
            first = m5a1.mirror_controls(form)[0]
            same = {**form, "inputs": {**form["inputs"], "controls": [first, first]}}
            judge(
                f"{name}:both-labels-from-one-workspace",
                set(m5a1._REFUSED),
                kind,
                base,
                functools.partial(project_form, loaded, same, forms),
            )
        for label, mutated, gate in runs:
            judge(f"{name}:{label}", {gate}, kind, mutated, fixed)
        for bad in ("answer [basis: native]", "answer [basis: native-only]") if "labels" in product else ():
            tampered = {**product, "labels": sorted([*product["labels"], bad])}
            judge(f"{name}:label-{bad.split(': ')[1][:-1]}", {"labels"}, kind, {**form, **tampered}, functools.partial(dict, tampered))
        if kind == "7":
            observed = _observe7(loaded, form)
            for label, tamper, gate in m5a1._osv_faults(base):
                copied = {**observed, "record": copy.deepcopy(observed["record"]), "singles": copy.deepcopy(observed["singles"])}
                tamper(copied)
                judge(f"{name}:{label}", {gate}, kind, base, functools.partial(_project7, copied, form))
    return out


# --- slice 5a: the public pilot (Fable 5.2's design review, round 160) ----------------------------------------------------------


def every_occurrence(loaded: Verified, form: Mapping[str, Any]) -> dict[str, Any]:
    """The fields of case 4's record that M5a-1's gold author read another way (ADR-060): every occurrence of a node expanded
    along its own path, not only the first and shallowest. Like that gold's, the walk stays within the product's nodes."""
    from context_engine.dependency import _governors, _resolve_edge, _Walker
    from context_engine.maven_model import project_pom

    with _graph_session(loaded, form) as (session, _record):
        estimate = session.estimate(phase="explicit")
        models = dict(session.verified_models())
    root = estimate.root
    models[root] = project_pom(estimate.selection.descriptors[root])
    record = m5a1.project_case4(_filtered(m5a1.replay_estimate(estimate)), "mechanism")
    at = {text: i for i, text in enumerate(record["coordinates"])}
    walker = _Walker(models.__getitem__)
    governors = _governors(walker, walker.effective(root))
    edges: dict[tuple[int, int], str] = {}
    pairs: set[tuple[int, int]] = set()

    def expand(path: tuple[Any, ...], scope: str, excluded: frozenset[Any]) -> None:
        effective = walker.effective(path[-1])
        for dependency in effective.dependencies:
            resolved = _resolve_edge(walker, effective, dependency, governors, scope, is_root=len(path) == 1)
            if resolved is None or resolved[0].target in path or str(resolved[0].target) not in at:
                continue
            edge, exclusions = resolved
            if any(rule.matches(edge.target.key) for rule in excluded):
                continue
            key = (at[str(path[-1])], at[str(edge.target)])
            edges.setdefault(key, edge.declared_scope)
            if edge.declared_scope == "compile" and edge.scope == "runtime":
                pairs.add(key)
            if edge.target in models:  # the product reads nothing below a version conflict
                expand((*path, edge.target), edge.scope, excluded | frozenset(exclusions))

    expand((root,), "compile", frozenset())
    return {
        "edges": sorted([*key, declared] for key, declared in edges.items()),
        "edge_count": len(edges),
        "runtime_scope_on_compile_edges": sorted(list(key) for key in pairs),
    }


# a request no reply answers refuses the session, so no form can list a body its own walk needed and lacked
_NEVER_LISTED: Final = frozenset({"6:$.unmanaged.missing_required_bodies"})


def _unwitnessed(spec: Mapping[str, Any], values: Sequence[Any], path: str) -> Iterator[str]:
    """The lists under one kind's shape that every given record leaves empty: such a list proves nothing about its gate."""
    if spec.get("type") == "array" and values:
        items = [item for value in values for item in value]
        if items:
            yield from _unwitnessed(spec["items"], items, f"{path}[]")
        else:
            yield path
    for group in ("required", "optional"):
        for key, inner in (spec.get(group) or {}).items():
            yield from _unwitnessed(inner, [value[key] for value in values if key in value], f"{path}.{key}")


def pilot(loaded: Verified, output: Path | None) -> dict[str, Any]:
    """The author's forms scored against the product, and whether they could have shown a mismatch: each kind has a passing
    form, each list is filled by one, one graph rests on the pinned corpus, and at least one graph tells ADR-060's two readings
    apart in every field they change. The controls put the product's record in each form, so they show the scorer's sensitivity
    on the author's questions; only the scores compare the author's answers."""
    forms = loaded.pilot or {}
    bind_forms(forms, loaded.contract, loaded.manifest_sha256, output)
    scored: dict[str, dict[str, Any]] = {}
    for name, form in sorted(forms.items()):
        try:
            scored[name] = evaluate_form(loaded, name, form, forms)
        except Unprojected as error:
            scored[name] = {"status": "FAIL", "gates": ["unprojected"], "reason": str(error)}
    passing = {name: forms[name] for name, result in scored.items() if result["status"] == "PASS"}
    by_kind = {kind: [form for form in passing.values() if form["mirrors"] == kind] for kind in PILOT_KINDS}
    unwitnessed = [f"{kind}:{path}" for kind, held in by_kind.items() for path in _unwitnessed(codec2.SHAPES[kind], held, "$")]
    unwitnessed = [path for path in unwitnessed if path not in _NEVER_LISTED]
    shown = []
    for name, form in passing.items():
        if form["mirrors"] == "4" and all(form[key] != value for key, value in every_occurrence(loaded, form).items()):
            shown.append(name)
    corpus = [name for name, form in passing.items() if form["mirrors"] == "4" and _corpus_root(form) is not None]
    projected = all(result["gates"] != ["unprojected"] for result in scored.values())
    controls = regression_controls(loaded, forms) if projected else {}
    missing = [kind for kind, held in by_kind.items() if not held]
    clean = len(passing) == len(forms) and bool(controls) and set(controls.values()) == {"PASS"}
    return {
        "forms": scored,
        "controls": controls,
        "kinds_without_a_passing_form": missing,
        "unwitnessed": unwitnessed,
        "misreading_shown_by": shown,
        "corpus_forms": corpus,
        "passed": clean and not missing and not unwitnessed and bool(shown) and bool(corpus),
    }


def rehearsal(loaded: Verified, output: Path | None = None) -> dict[str, Any]:
    """Custody, the practice forms if they are pinned, and the held-out questions' value-free preflight if those are."""
    from tools.plan12_memory import m5a2_qualify

    parts = {
        "pilot": pilot(loaded, output) if loaded.pilot is not None else None,
        "preflight": m5a2_qualify.preflight(loaded) if loaded.questions is not None else None,
    }
    ran = [part for part in parts.values() if part is not None]
    return {
        "schema": REHEARSAL_SCHEMA,
        "manifest_sha256": loaded.manifest_sha256,
        "custody": dict(sorted(loaded.custody.items())),
        **parts,
        "gold_opened": False,
        "passed": bool(ran) and all(part["passed"] for part in ran),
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
        from tools.plan12_memory import m5a2_qualify

        cp3 = m5a2_qualify.read_cp3(Path.cwd())
        report = m5a2_qualify.qualify(load(args.manifest, args.contract, args.kit, Path.cwd()), cp3, args.output)
    else:
        from tools.plan12_memory import m5a2_qualify

        report = rehearsal(load(args.manifest, args.contract, args.kit, Path.cwd(), output=args.output), args.output)
        report["candidate"] = m5a2_qualify.candidate(Path.cwd())
        write_canonical(args.output, report)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())


__all__ = [
    "Refused",
    "Unprojected",
    "Verified",
    "basis_faults",
    "canonical",
    "cell_for",
    "corpus_session",
    "load",
    "main",
    "every_occurrence",
    "mirror_session",
    "pilot",
    "rehearsal",
    "score",
    "split_bases",
]
