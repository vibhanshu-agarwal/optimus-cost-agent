"""deps.dev v3, evaluation only (Plan 12.18 Task 8). No product route: this host-owned tool alone knows the host.

A rehearsal (the default) answers from a replies file and never sends; a live capture needs ``--released NAME``, which the
manifest records. Every reply is data: it is digest-recorded and compared, never followed.

    python -m tools.plan12_memory.m5a2_depsdev --capture DIR --replies FILE
    python -m tools.plan12_memory.m5a2_depsdev --capture DIR --released NAME
    python -m tools.plan12_memory.m5a2_depsdev --verify DIR
    python -m tools.plan12_memory.m5a2_depsdev --compare DIR --lock uv.lock --corpus INDEX=BODIES_ROOT --report FILE
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import time
import tomllib
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

from packaging.version import InvalidVersion, Version

from context_engine.maven_model import project_pom
from optimus_gateway.dependency_fetch import (
    MAX_DOCUMENT_BYTES,
    Destination,
    FetchStop,
    HttpsTransport,
    central_path,
    fetch,
)
from optimus_gateway.dependency_fixture import FixtureTransport
from optimus_security.dependency_attestation import format_utc

TOOL_VERSION: Final = "plan12-memory-m5a2.depsdev/2"
CAPTURE_SCHEMA: Final = "plan12-memory-m5a2.depsdev-capture.v1"
REHEARSAL_SCHEMA: Final = "plan12-memory-m5a2.depsdev-rehearsal.v1"
REPORT_SCHEMA: Final = "plan12-memory-m5a2.depsdev-report.v2"
HOST: Final = "api.deps.dev"
MAX_REPLY_BYTES: Final = MAX_DOCUMENT_BYTES
MAX_SENDS: Final = 24  # 12 URLs; a transient URL takes up to 3 of these
_URL_SECONDS = 10.0
# Task 1's cohort, each at a version our own evidence holds, with the file that holds it.
COHORT: Final = (
    ("MAVEN", "org.springframework:spring-core", "7.0.11", "tests/fixtures/plan12_memory_m5a2/pilot-corpus-index.json"),
    ("MAVEN", "com.fasterxml.jackson.core:jackson-databind", "2.12.2", "reports/plan12-memory-m5a/corpus-index.json"),
    ("PYPI", "packaging", "26.3", "uv.lock"),
    ("PYPI", "requests", "2.34.2", "uv.lock"),
)
_KINDS: Final = ("package", "version", "dependencies")
_SHA = re.compile(r"hex:[0-9a-f]{64}")
_RELEASE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._:#/-]{0,127}")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+!-]{0,199}")  # a name or version a report may repeat
ASSUMPTIONS: Final = (
    "deps.dev resolves a dependency graph for a generic 64-bit Linux install; uv.lock covers every platform, so a "
    "dependency with a marker is listed as conditional and not compared.",
    "Maven is compared with the direct compile and runtime jar dependencies the version's own POM declares; a version the "
    "POM leaves to a property, parent or BOM is not compared.",
    "uv.lock holds the versions this repository resolved; deps.dev resolved a generic install when captured, so a version "
    "difference is not by itself an error in either source.",
    "No Central publication listing is in our evidence for the Maven cohort, so Maven publish times are not compared.",
    "deps.dev documents GetDependencies as deprecated; it stops working on 2027-05-20 (docs.deps.dev/api/v3).",
)


def urls(system: str, name: str, version: str) -> tuple[str, str, str]:
    """GetPackage, GetVersion and GetDependencies for one pinned version, in `_KINDS` order."""
    package = f"https://{HOST}/v3/systems/{system.lower()}/packages/{quote(name, safe='')}"
    one = f"{package}/versions/{quote(version, safe='')}"
    return package, one, f"{one}:dependencies"


def _all_urls() -> list[str]:
    return [url for system, name, version, _ in COHORT for url in urls(system, name, version)]


def _hex(data: bytes) -> str:
    return "hex:" + hashlib.sha256(data).hexdigest()


def _now() -> str:
    return format_utc(int(time.time() * 1000))


def rehearsal_transport(replies: Path) -> FixtureTransport:
    data = json.loads(replies.read_text(encoding="utf-8"))
    if data.get("schema") != REHEARSAL_SCHEMA:
        raise ValueError("not a rehearsal replies file")
    rows = []
    for url, reply in data["replies"].items():
        body = reply["body"]
        rows.append(("GET", url, None, reply["status"], (body if isinstance(body, str) else json.dumps(body)).encode()))
    return FixtureTransport.controls(rows, label="deps.dev rehearsal")


def _released(release: str | None) -> bool:
    return release is not None and bool(release.strip()) and _RELEASE.fullmatch(release) is not None


def capture(out: Path, transport: Any, *, release: str | None, clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Fetch the fixed URLs into a new folder. Only a fixture transport runs without ``release``, the operator's release of a
    live capture, and only a fixture is recorded as a rehearsal. An existing capture is never overwritten."""
    rehearsal = isinstance(transport, FixtureTransport)
    if not rehearsal and not _released(release):
        raise ValueError("a live capture needs the name of its release")
    out.mkdir(parents=True, exist_ok=False)
    (out / "replies").mkdir()
    rows: list[dict[str, Any]] = []
    sends = 0
    for url in _all_urls():
        attempts = 0

        def reserve() -> None:
            nonlocal sends, attempts
            if sends >= MAX_SENDS:
                raise FetchStop("send_cap")
            sends += 1
            attempts += 1

        row: dict[str, Any] = {"url": url, "status": None, "reason": None, "bytes": 0, "sha256": None}
        # Built here, not by `destination`: the closed product host set must not admit this host. Path and host are constants.
        target = Destination("GET", HOST, url.removeprefix(f"https://{HOST}"), None, "application/json", MAX_REPLY_BYTES)
        try:
            reply = fetch(transport, target, deadline=clock() + _URL_SECONDS, reserve=reserve, clock=clock)
        except FetchStop as stop:
            row["reason"] = stop.reason
        else:
            digest = _hex(reply.body)
            (out / "replies" / digest[4:]).write_bytes(reply.body)
            row.update(status=reply.status, bytes=len(reply.body), sha256=digest)
        row.update(attempts=attempts, observed_utc=_now())
        print(json.dumps({"event": "depsdev_fetch", **row}, sort_keys=True))
        rows.append(row)
    manifest = {
        "schema": CAPTURE_SCHEMA,
        "tool_version": TOOL_VERSION,
        "mode": "rehearsal" if rehearsal else "live",
        "release": release,
        "captured_utc": _now(),
        "rows": rows,
    }
    (out / "manifest.json").write_bytes((json.dumps(manifest, indent=1, sort_keys=True) + "\n").encode())
    return manifest


Pinned = tuple[Path, os.stat_result]


def _pinned(out: Path) -> Pinned:
    """The capture folder's real path and identity, taken once: every read of one load is of this folder."""
    root = out.resolve(strict=True)
    return root, os.lstat(root)


def _bounded(pinned: Pinned, name: str) -> bytes | None:
    """The bytes of the capture's own regular file ``name``, read once and never past the reply cap; else None. A link is not
    followed out of the capture, and a pipe or device is never waited on."""
    root, home = pinned
    path = root / name
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as file:
            opened = os.fstat(file.fileno())
            # after the open, so a folder swapped under it is seen: what was opened must be the capture's own file
            if not (
                stat.S_ISREG(opened.st_mode)
                and path.resolve(strict=True) == path
                and os.path.samestat(home, os.lstat(root))
                and os.path.samestat(opened, os.lstat(path))
            ):
                return None
            data = file.read(MAX_REPLY_BYTES + 1)
    except OSError:
        return None
    return data if len(data) <= MAX_REPLY_BYTES else None


Loaded = tuple[list[str], dict[str, Any], list[bytes | None]]


def load(out: Path) -> Loaded:
    """Why the capture is not what its manifest records (empty when every reply re-hashes), the manifest, and the very reply
    bytes that were checked, in `_all_urls` order."""
    try:
        pinned = _pinned(out)
        data = _bounded(pinned, "manifest.json")
        manifest = json.loads(data or b"")
        if manifest["schema"] != CAPTURE_SCHEMA or [row["url"] for row in manifest["rows"]] != _all_urls():
            return ["the manifest does not list the fixed URLs"], {}, []
    except OSError, ValueError, KeyError, TypeError, RecursionError:
        return ["no readable manifest"], {}, []
    manifest["sha256"] = _hex(data or b"")
    problems: list[str] = []
    bodies: list[bytes | None] = []
    for index, row in enumerate(manifest["rows"]):
        digest, body = row.get("sha256"), None
        if digest is None:
            if row.get("status") is not None:
                problems.append(f"row {index}: a status with no digest: {row['url']}")
        elif not isinstance(digest, str) or not _SHA.fullmatch(digest):  # also keeps the file name inside `replies/`
            problems.append(f"row {index}: not a digest: {row['url']}")
        else:
            body = _bounded(pinned, f"replies/{digest[4:]}")
            if body is None or len(body) != row.get("bytes") or _hex(body) != digest:
                problems.append(f"row {index}: reply bytes differ: {row['url']}")
        bodies.append(body)
    return problems, manifest, bodies


def verify(out: Path) -> list[str]:
    return load(out)[0]


def _token(value: object) -> str | None:
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else None


def _pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _same(system: str, mine: str, theirs: str | None) -> bool:
    """One version, however it is spelled: PyPI's 26.3 and 26.3.0 are equal, Maven's text is compared as it is."""
    if system == "PYPI" and theirs is not None:
        try:
            return Version(mine) == Version(theirs)
        except InvalidVersion:
            pass
    return mine == theirs


def _objects(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _key(row: Mapping[str, Any]) -> tuple[str | None, str | None, str | None]:
    """A reply row's (ecosystem, name, version)."""
    key = row.get("versionKey")
    key = key if isinstance(key, dict) else {}
    return _token(key.get("system")), _token(key.get("name")), _token(key.get("version"))


def _graph_errors(graph: Mapping[str, Any]) -> int:
    return sum(bool(row.get("errors")) for row in _objects(graph.get("nodes"))) + bool(graph.get("error"))


def _reply(kind: str, system: str, name: str, version: str, row: Mapping[str, Any], body: bytes | None) -> tuple[str, dict[str, Any]]:
    """One verified reply as (coverage, JSON object). Only a reply of the documented shape about the version asked for is ``ok``:
    anything else is no evidence, never an empty answer."""
    if row["status"] == 404:
        return "not_found", {}
    if row["status"] != 200:
        return row["reason"] or f"status_{row['status']}", {}
    try:
        value = json.loads(body or b"")
    except ValueError, RecursionError:
        return "unreadable", {}
    if not isinstance(value, dict):
        return "malformed", {}

    def asked(entry: Mapping[str, Any]) -> bool:
        *found, at = _key(entry)
        return found == [system, name] and _same(system, version, at)

    def whole(rows: object, *prefix: str) -> bool:
        """A list of rows that each name one version, under this ecosystem (and package)."""
        good = isinstance(rows, list) and bool(rows) and all(isinstance(row, dict) for row in rows)
        return good and all(None not in _key(row) and _key(row)[: len(prefix)] == prefix for row in _objects(rows))

    if kind == "package":
        good = value.get("packageKey") == {"system": system, "name": name} and whole(value.get("versions"), system, name)
    elif kind == "version":
        advisories = value.get("advisoryKeys")
        good = asked(value) and isinstance(value.get("isDeprecated"), bool) and isinstance(advisories, list)
        good = good and all(isinstance(entry, dict) and _token(entry.get("id")) for entry in advisories or [])
    else:
        nodes = value.get("nodes")
        good = whole(nodes, system) and all(node.get("relation") in ("SELF", "DIRECT", "INDIRECT") for node in _objects(nodes))
        good = good and [asked(node) for node in _objects(nodes) if node["relation"] == "SELF"] == [True]
        if good and _graph_errors(value):
            return "partial", value  # its resolution failed somewhere: what it lists is not the whole graph
    return ("ok", value) if good else ("malformed", {})


def _lock_evidence(lock: Mapping[str, Any], name: str, version: str) -> dict[str, Any] | None:
    packages = _objects(lock.get("package"))
    found = next((p for p in packages if _pypi_name(p["name"]) == name and p.get("version") == version), None)
    if found is None:
        return None
    files = [found.get("sdist"), *found.get("wheels", [])]
    uploads = [f["upload-time"] for f in files if isinstance(f, dict) and "upload-time" in f]
    direct: dict[str, str | None] = {}
    conditional = []
    for entry in _objects(found.get("dependencies")):
        dependency = _pypi_name(entry["name"])
        if "marker" in entry:
            conditional.append(dependency)
            continue
        versions = {p.get("version") for p in packages if _pypi_name(p["name"]) == dependency}
        direct[dependency] = entry.get("version") or (versions.pop() if len(versions) == 1 else None)
    return {
        "direct": direct,
        "conditional": sorted(conditional),
        "ours_utc": min(uploads, key=datetime.fromisoformat) if uploads else None,
        "ours_is": "uv.lock first upload",
    }


def _pom_evidence(corpora: list[FixtureTransport], name: str, version: str) -> dict[str, Any] | None:
    group, artifact = name.split(":")
    url = "https://repo1.maven.org" + central_path(group, artifact, version, f"{artifact}-{version}.pom")
    reply = next((c.exchanges[("GET", url, "")] for c in corpora if ("GET", url, "") in c.exchanges), None)
    if reply is None or reply.status != 200:
        return None
    direct: dict[str, str | None] = {}
    for dependency in project_pom(reply.body).dependencies:
        if dependency.scope in (None, "compile", "runtime") and dependency.optional != "true" and dependency.type == "jar":
            literal = dependency.version if dependency.version and "${" not in dependency.version else None
            direct[f"{dependency.group}:{dependency.artifact}"] = literal
    observed = None if reply.observed_ms is None else format_utc(reply.observed_ms)
    return {"direct": direct, "conditional": [], "ours_utc": observed, "ours_is": "Central POM observed"}


def _item(system: str, name: str, version: str, replies: list[tuple[str, dict[str, Any]]], ours: dict[str, Any] | None) -> dict[str, Any]:
    coverage = {kind: state for kind, (state, _) in zip(_KINDS, replies, strict=True)}
    coverage["ours"] = "absent" if ours is None else "present"
    package, one, graph = (value for _, value in replies)
    listed = _objects(package.get("versions"))
    default = next((_key(row)[2] for row in listed if row.get("isDefault") is True), None)
    published = one.get("publishedAt") if isinstance(one.get("publishedAt"), str) else None
    discrepancies: list[dict[str, Any]] = []

    def differs(kind: str, dependency: str | None, mine: str | None, theirs: str | None) -> None:
        discrepancies.append({"kind": kind, "dependency": dependency, "ours": mine, "depsdev": theirs})

    if coverage["package"] == "ok":
        spelled = sorted(v for _, _, v in map(_key, listed) if v and _same(system, version, v))
        if not spelled:
            differs("version_not_listed", None, version, None)
        elif version not in spelled:
            differs("version_spelling", None, version, spelled[0])
    if system == "PYPI" and ours and ours["ours_utc"] and published:
        try:
            apart = abs((datetime.fromisoformat(published) - datetime.fromisoformat(ours["ours_utc"])).total_seconds())
        except ValueError, TypeError:
            apart = None
        if apart is None or apart > 86_400:
            differs("published_time", None, ours["ours_utc"], _token(published))
    nodes = _objects(graph.get("nodes"))
    compared = coverage["dependencies"] == "ok" and ours is not None
    if compared and ours is not None:
        clean = _pypi_name if system == "PYPI" else str
        theirs = {clean(n): v for row in nodes if row.get("relation") == "DIRECT" for _, n, v in [_key(row)] if n}
        mine = ours["direct"]
        for dependency in sorted(mine.keys() - theirs.keys()):
            differs("only_ours", dependency, mine[dependency], None)
        for dependency in sorted(theirs.keys() - mine.keys() - set(ours["conditional"])):
            differs("only_depsdev", dependency, None, theirs[dependency])
        for dependency in sorted(mine.keys() & theirs.keys()):
            locked = mine[dependency]
            if locked is not None and not _same(system, locked, theirs[dependency]):
                differs("version", dependency, locked, theirs[dependency])
    return {
        "system": system,
        "name": name,
        "version": version,
        "coverage": coverage,
        "compared": compared,  # with no comparison, an empty discrepancy list says nothing
        "freshness": {
            "ours_utc": ours["ours_utc"] if ours else None,
            "ours_is": ours["ours_is"] if ours else None,
            "depsdev_published_utc": _token(published),
            "depsdev_default_version": default,
        },
        "discrepancies": discrepancies,
        "conditional_dependencies": ours["conditional"] if ours else [],
        "depsdev_deprecated": one.get("isDeprecated"),
        "depsdev_advisory_ids": [row["id"] for row in one["advisoryKeys"]] if one else None,
        "depsdev_graph_errors": _graph_errors(graph) if graph else None,
    }


def compare(capture: Path | Loaded, *, lock: Path, corpora: list[FixtureTransport]) -> dict[str, Any]:
    """The capture beside our own evidence: uv.lock for PyPI, the version's Central POM for Maven."""
    problems, manifest, bodies = load(capture) if isinstance(capture, Path) else capture
    if problems:
        raise ValueError("the capture does not verify")
    locked = lock.read_bytes()
    lock_data = tomllib.loads(locked.decode("utf-8"))
    rows = zip(manifest["rows"], bodies, strict=True)
    items = []
    for system, name, version, _ in COHORT:
        replies = [_reply(kind, system, name, version, *next(rows)) for kind in _KINDS]
        ours = _lock_evidence(lock_data, name, version) if system == "PYPI" else _pom_evidence(corpora, name, version)
        items.append(_item(system, name, version, replies, ours))
    return {
        "schema": REPORT_SCHEMA,
        "tool_version": TOOL_VERSION,
        "capture": {
            **{field: manifest[field] for field in ("mode", "release", "captured_utc")},
            "manifest_sha256": manifest["sha256"],
        },
        "lock_sha256": _hex(locked),
        "items": items,
        "assumptions": list(ASSUMPTIONS),
        # left for a person: the #235 owner decides on adoption
        "recommendation": {"owner": "#235", "decision": "", "rationale": "", "decided_by": "", "decided_on": ""},
    }


def _corpus(text: str) -> FixtureTransport:
    index, _, root = text.partition("=")
    return FixtureTransport.from_corpus(Path(index), Path(root))


def main(argv: list[str] | None = None) -> int:
    """0 done; 1 the capture does not verify; 2 refused."""
    parser = argparse.ArgumentParser(prog="m5a2_depsdev", description="deps.dev v3 evaluation capture (rehearsal by default)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--capture", type=Path, help="write a new capture folder")
    mode.add_argument("--verify", type=Path, help="re-hash a capture against its manifest")
    mode.add_argument("--compare", type=Path, help="compare a verified capture with our evidence")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--replies", type=Path, help="rehearsal replies; nothing is sent")
    source.add_argument("--released", help="the operator's release of a live capture, recorded in the manifest")
    parser.add_argument("--lock", type=Path, default=Path("uv.lock"))
    parser.add_argument("--corpus", action="append", default=[], metavar="INDEX=BODIES_ROOT")
    parser.add_argument("--report", type=Path)
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return int(stop.code or 0)

    def refuse(reason: str) -> int:
        print(json.dumps({"event": "depsdev_refused", "reason": reason}))
        return 2

    if args.capture is not None:
        if args.released is not None and not _released(args.released):
            return refuse("--released must name the release")
        if args.released is None and args.replies is None:
            return refuse("a live capture needs --released; a rehearsal needs --replies")
        if args.capture.exists():
            return refuse("the capture folder exists; a capture is never overwritten")
        transport = HttpsTransport() if args.released is not None else rehearsal_transport(args.replies)
        capture(args.capture, transport, release=args.released)
        return 0
    loaded = load(args.verify or args.compare)
    problems = loaded[0]
    print(json.dumps({"event": "depsdev_verify", "problems": problems}))
    if problems:
        return 1
    if args.compare is not None:
        if args.report is None:
            return refuse("--compare needs --report naming a new file")
        report = compare(loaded, lock=args.lock, corpora=[_corpus(text) for text in args.corpus])
        try:
            with args.report.open("xb") as file:  # created here or not at all: never over a file, nor through a link
                file.write((json.dumps(report, indent=1, sort_keys=True) + "\n").encode())
        except FileExistsError:
            return refuse("--compare needs --report naming a new file")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
