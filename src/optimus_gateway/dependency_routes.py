"""The dependency metadata routes (Plan 12.17 Task 2; controls E1, R1, K1 and the Gateway's share of D1).

``POST /v1/tools/dependency/maven`` (open, cancel, publication, model, archive, spring) and ``POST /v1/tools/dependency/advisory``
(osv_batch, osv_query). The server has already checked the pinned identity and incarnation, the bearer key, strict
framing and the authenticator over the exact raw body (`server._handle_dependency`); this module sees the parsed body.

Every action carries the signed ``run_id`` and ``deadline_utc``; ``open`` also carries ``open_id`` and
``run_deadline_utc``. A missing, malformed or past deadline is refused before any reservation. ``open`` reserves both
identifiers in the process-local fence before Redis, then creates the run; every other action is checked against the
run first (cache-only included). A verified immutable hit is served before any charge and charges nothing; a model miss
and every refreshable operation charge one operation; every physical attempt reserves one send at the socket-start seam.

The Gateway repeats its own checks whatever the host decided: the coordinate grammar, the private deny and the closed
endpoints. It does not decide public origin; the authenticated host does. Central POMs are admitted only when their
``.sha1`` sidecar matches the exact bytes and Task 1's projection accepts them as the requested identity; anything else
leaves the fact unknown and is neither served nor cached. OSV answers are reduced to validated identifiers and
continuation flags; upstream references and details are dropped and never fetched.

``archive`` reads one public release's main JAR (Plan 12.18 Task 5). The caller names a coordinate and nothing else. The sidecar is
read first and must match the JAR's exact bytes; only the facts `context_engine.archive_facts` projects from them leave or are kept.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from redis.exceptions import RedisError

from context_engine.archive_facts import ArchiveRejected, dump_facts, load_facts, project_archive
from context_engine.maven_model import (
    CoordinateRejected,
    PomRejected,
    check_artifact,
    check_group,
    check_version,
    coordinate,
    is_release,
    project_pom,
)
from optimus_gateway.dependency_cache import CEILINGS_MS, DependencyCache
from optimus_gateway.dependency_fetch import (
    MAX_ARCHIVE_BYTES,
    MAX_DOCUMENT_BYTES,
    MAX_PYPI_PROJECT_BYTES,
    MAX_SIDECAR_BYTES,
    PYPI,
    DependencyTransport,
    FetchStop,
    HttpsTransport,
    Reply,
    central_path,
    destination,
    fetch,
    sha1_sidecar,
)
from optimus_gateway.dependency_state import RUN_LIFETIME_MS, DependencyRunState, ReplayFence, RunDenied, check_id
from optimus_gateway.models import GatewayServiceConfig
from optimus_gateway.tool_state import GatewayToolStateUnavailable, RedisGatewayToolStateStore
from optimus_security.dependency_attestation import ServedAttestation, format_utc
from optimus_security.dependency_policy import CoordinateRejected as NameRejected
from optimus_security.dependency_policy import DependencyPolicy, check_pypi_name, is_closed_route, pypi_group, reserved_for_pypi

MAX_REQUEST_BYTES = 16 * 1024
MAX_OSV_BATCH = 24
CENTRAL = "repo1.maven.org"
INITIALIZR = "start.spring.io"
OSV = "api.osv.dev"
MAX_PYPI_VERSIONS = 5_000
MAX_PYPI_SUMMARY_BYTES = 384 * 1024  # covers 5,000 version keys of at most 48 ASCII bytes with their labels
_PYPI_SUMMARY_CACHE = "pypi-summary"
_PYPI_STATES = ("available", "yanked", "no_files")
INITIALIZR_JSON = "application/vnd.initializr.v2.2+json"
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z")
_OSV_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_COMMON = frozenset({"action", "run_id", "deadline_utc"})
_FIELDS: Mapping[str, frozenset[str]] = {
    "open": _COMMON | {"open_id", "run_deadline_utc"},
    "cancel": _COMMON,
    "publication": _COMMON | {"group", "artifact"},
    "model": _COMMON | {"group", "artifact", "version", "cache_only"},
    "archive": _COMMON | {"group", "artifact", "version"},
    "spring": _COMMON | {"boot_version"},
    "osv_batch": _COMMON | {"identities"},
    "osv_query": _COMMON | {"identity"},
    "osv_batch_pypi": _COMMON | {"identities"},
    "pypi_publication": _COMMON | {"name"},
}
# A canonical PEP 440 public version: no local segment; the host sends only `str(Version(v)) == v` (Fable m3).
_N = r"(?:0|[1-9][0-9]*)"
_PYPI_VERSION = re.compile(rf"(?:{_N}!)?{_N}(?:\.{_N})*(?:(?:a|b|rc){_N})?(?:\.post{_N})?(?:\.dev{_N})?")


_LOG = logging.getLogger(__name__)


class _Refused(Exception):
    def __init__(self, status: int, error: str, rule_id: str) -> None:
        super().__init__(rule_id)
        self.status, self.error, self.rule_id = status, error, rule_id


@dataclass(frozen=True)
class DependencyRoutes:
    policy: DependencyPolicy
    attestation: ServedAttestation
    state: DependencyRunState
    cache: DependencyCache
    transport: DependencyTransport
    fence: ReplayFence
    monotonic: Callable[[], float] = time.monotonic


def _epoch_ms(value: object) -> int:
    if not isinstance(value, str) or not _TIME.fullmatch(value):
        raise _Refused(400, "invalid_request", "deadline_malformed")
    try:
        moment = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
    except ValueError:
        raise _Refused(400, "invalid_request", "deadline_malformed") from None
    return int(moment.timestamp() * 1000)


def _identity(item: object) -> tuple[str, str, str]:
    if not isinstance(item, dict) or set(item) != {"group", "artifact", "version"}:
        raise _Refused(400, "invalid_request", "identity_malformed")
    try:
        checked = coordinate(item["group"], item["artifact"], item["version"])
    except CoordinateRejected:
        raise _Refused(400, "invalid_request", "coordinate_rejected") from None
    return checked.group, checked.artifact, checked.version


class _Run:
    """One action's run context: identifiers, deadlines and the reservation seam."""

    def __init__(self, routes: DependencyRoutes, run_id: str, deadline_ms: int) -> None:
        self.routes, self.run_id, self.deadline_ms = routes, run_id, deadline_ms
        self.incarnation = routes.attestation.incarnation
        self.sends = 0

    def check(self) -> None:
        self.routes.state.check(run_id=self.run_id, incarnation=self.incarnation, deadline_ms=self.deadline_ms)

    def charge(self) -> None:
        cap = self.routes.policy.max_calls_per_run
        self.routes.state.charge_operation(run_id=self.run_id, incarnation=self.incarnation, deadline_ms=self.deadline_ms, cap=cap)

    def reserve(self) -> None:
        cap = self.routes.policy.max_sends_per_run
        self.routes.state.reserve_send(run_id=self.run_id, incarnation=self.incarnation, deadline_ms=self.deadline_ms, cap=cap)
        self.sends += 1

    def fetch(self, *, method: str, host: str, path: str, accept: str, limit: int = MAX_DOCUMENT_BYTES, **extra: Any) -> Reply:
        target = destination(
            method=method, host=host, path=path, allowed_hosts=self.routes.policy.hosts, accept=accept, limit=limit, **extra
        )
        remaining = (self.deadline_ms - self.routes.state.now_ms()) / 1000
        return fetch(
            self.routes.transport, target, deadline=self.routes.monotonic() + remaining, reserve=self.reserve, clock=self.routes.monotonic
        )


def handle_dependency_request(*, routes: DependencyRoutes, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """The reply for one authenticated dependency request. Refusals carry fixed codes only, and each leaves one Gateway log
    line with those codes and the run's send count (CP1 P6), never the request's text."""
    status, reply = _handle(routes, path, body)
    if status != 200:
        _LOG.info("Dependency request refused: %s (status %d, sends %d)", reply["rule_id"], status, reply.get("sends", 0))
    return status, reply


def _handle(routes: DependencyRoutes, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    action = body.get("action")
    run: _Run | None = None
    try:
        if not is_closed_route((path, action)) or set(body) != _FIELDS[str(action)]:
            raise _Refused(400, "invalid_request", "action_malformed")
        run_id = check_id(body["run_id"])
        now = routes.state.now_ms()
        deadline_ms = _epoch_ms(body["deadline_utc"])
        if deadline_ms <= now:
            raise _Refused(403, "dependency_denied", "deadline")
        if deadline_ms - now > RUN_LIFETIME_MS:
            raise _Refused(400, "invalid_request", "deadline_malformed")
        run = _Run(routes, run_id, deadline_ms)
        result = _ACTIONS[str(action)](run, body)
        return 200, {"action": action, "run_id": run_id, "sends": run.sends, **result}
    except _Refused as refused:
        return refused.status, {"error": refused.error, "rule_id": refused.rule_id, **_sends(run)}
    except RunDenied as denied:
        status = 429 if denied.reason.endswith("_cap") else 403
        return status, {"error": "dependency_denied", "rule_id": denied.reason, **_sends(run)}
    except GatewayToolStateUnavailable, RedisError:
        return 503, {"error": "state_unavailable", "rule_id": "STATE_UNAVAILABLE", **_sends(run)}
    except FetchStop as stop:
        return 502, {"error": "upstream_failed", "rule_id": stop.reason, **_sends(run)}


def _sends(run: _Run | None) -> dict[str, int]:
    return {} if run is None else {"sends": run.sends}


def _open(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    open_id = check_id(body["open_id"])
    now = run.routes.state.now_ms()
    run_deadline_ms = _epoch_ms(body["run_deadline_utc"])
    if run_deadline_ms <= now or run_deadline_ms - now > RUN_LIFETIME_MS or run.deadline_ms > run_deadline_ms:
        raise _Refused(403, "dependency_denied", "run_deadline")
    # Before Redis, and kept whatever Redis then does: an ambiguous open fails the run and nothing can renew its window.
    run.routes.fence.reserve(run_id=run.run_id, open_id=open_id, lifetime_seconds=(run_deadline_ms - now) / 1000)
    run.routes.state.open(run_id=run.run_id, incarnation=run.incarnation, run_deadline_ms=run_deadline_ms)
    return {"status": "open", "incarnation": run.incarnation}


def _cancel(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    run.routes.state.cancel(run_id=run.run_id, incarnation=run.incarnation, deadline_ms=run.deadline_ms)
    return {"status": "cancelled"}


def _private(run: _Run, group: str) -> None:
    """The Maven actions' group check: the private deny, and never the `pypi` subtree (Fable M2)."""
    if reserved_for_pypi(group):
        raise _Refused(403, "dependency_denied", "reserved_group")
    if run.routes.policy.private_denies(group):
        raise _Refused(403, "dependency_denied", "private_group")


def _listed_name(run: _Run, name: str) -> None:
    """The per-name deny, then the public listing: a Python name has no direct or verified-Central origin, so the listing the
    host requires is required here too (Plan 12.18, Codex CP1 minor 1)."""
    if run.routes.policy.private_denies(pypi_group(name)):
        raise _Refused(403, "dependency_denied", "private_group")
    if not run.routes.policy.publicly_listed(pypi_group(name)):
        raise _Refused(403, "dependency_denied", "unlisted_name")


def _pypi_identity(run: _Run, item: object) -> tuple[str, str]:
    """A normalized Python name and canonical version, refused (never normalized) otherwise; then the per-name policy."""
    if not isinstance(item, dict) or set(item) != {"name", "version"}:
        raise _Refused(400, "invalid_request", "identity_malformed")
    version = item["version"]
    try:
        name = check_pypi_name(item["name"])
    except NameRejected:
        raise _Refused(400, "invalid_request", "coordinate_rejected") from None
    if not isinstance(version, str) or len(version) > 48 or not _PYPI_VERSION.fullmatch(version):
        raise _Refused(400, "invalid_request", "coordinate_rejected")
    _listed_name(run, name)
    return name, version


def _model(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    group, artifact, version = _identity({k: body[k] for k in ("group", "artifact", "version")})
    if not isinstance(body["cache_only"], bool):
        raise _Refused(400, "invalid_request", "cache_only_malformed")
    _private(run, group)
    run.check()
    cached = run.routes.cache.immutable_pom(group, artifact, version)
    if cached is not None:
        return _verified(group, artifact, version, cached, source="cache")
    if body["cache_only"]:
        return {"status": "not_cached"}
    run.charge()
    filename = f"{artifact}-{version}.pom"
    pom = run.fetch(method="GET", host=CENTRAL, path=central_path(group, artifact, version, filename), accept="application/xml")
    if pom.status != 200:
        return {"status": "unknown", "reason": f"http_{pom.status}"}
    sidecar = run.fetch(
        method="GET",
        host=CENTRAL,
        path=central_path(group, artifact, version, filename + ".sha1"),
        accept="text/plain",
        limit=MAX_SIDECAR_BYTES,
    )
    stated = sha1_sidecar(sidecar.body) if sidecar.status == 200 else None
    if stated is None:
        return {"status": "unknown", "reason": "sidecar_unusable"}
    if hashlib.sha1(pom.body, usedforsecurity=False).hexdigest() != stated:
        return {"status": "unknown", "reason": "sidecar_mismatch"}
    try:
        model = project_pom(pom.body)
    except PomRejected as rejected:
        return {"status": "unknown", "reason": f"pom_{rejected.reason}"}
    parent = model.parent
    effective = (model.group or (parent.group if parent else None), model.artifact, model.version or (parent.version if parent else None))
    if effective != (group, artifact, version):
        return {"status": "unknown", "reason": "wrong_identity"}
    if run.routes.cache.fill_pom(group, artifact, version, pom.body) == "quarantined":
        return {"status": "unknown", "reason": "conflicting_body"}
    return _verified(group, artifact, version, pom.body, source="central")


def _verified(group: str, artifact: str, version: str, data: bytes, *, source: str) -> dict[str, Any]:
    return {
        "status": "verified",
        "source": source,
        "identity": {"group": group, "artifact": artifact, "version": version},
        "sha256": hashlib.sha256(data).hexdigest(),
        "body_b64": base64.b64encode(data).decode("ascii"),
    }


def _archive(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    group, artifact, version = _identity({k: body[k] for k in ("group", "artifact", "version")})
    if not is_release(version):
        raise _Refused(400, "invalid_request", "release_required")
    _private(run, group)
    run.check()
    cached = _recorded_archive(run, group, artifact, version)
    if cached is not None:
        return cached
    if run.routes.cache.archive_quarantined(group, artifact, version):
        return {"status": "unknown", "reason": "artifact_digest_drift"}
    run.charge()
    path = central_path(group, artifact, version, f"{artifact}-{version}.jar")
    sidecar = run.fetch(method="GET", host=CENTRAL, path=path + ".sha1", accept="text/plain", limit=MAX_SIDECAR_BYTES)
    stated = sha1_sidecar(sidecar.body) if sidecar.status == 200 else None
    if stated is None:
        return {"status": "unknown", "reason": "sidecar_unusable"}
    jar = run.fetch(method="GET", host=CENTRAL, path=path, accept="application/java-archive", limit=MAX_ARCHIVE_BYTES)
    if jar.status != 200:
        return {"status": "unknown", "reason": f"http_{jar.status}"}
    if hashlib.sha1(jar.body, usedforsecurity=False).hexdigest() != stated:
        return {"status": "unknown", "reason": "sidecar_mismatch"}
    digest = hashlib.sha256(jar.body).hexdigest()
    # other bytes than the recorded ones are drift whether or not they can be read
    drifted = run.routes.cache.archive_conflicts(group, artifact, version, digest)
    try:
        facts = b"" if drifted else dump_facts(project_archive(jar.body))
    except ArchiveRejected as rejected:
        return {"status": "unknown", "reason": rejected.reason}
    if drifted or run.routes.cache.fill_archive(group, artifact, version, digest, facts) == "quarantined":
        return _recorded_archive(run, group, artifact, version) or {"status": "unknown", "reason": "artifact_digest_drift"}
    return _archive_reply(group, artifact, version, digest, facts, source="central")


def _recorded_archive(run: _Run, group: str, artifact: str, version: str) -> dict[str, Any] | None:
    """The recorded original's facts, or None when they are absent, damaged or were written by another reader version."""
    recorded = run.routes.cache.archive(group, artifact, version)
    if recorded is None:
        return None
    try:
        load_facts(recorded[1])
    except ArchiveRejected:
        return None
    reply = _archive_reply(group, artifact, version, *recorded, source="cache")
    if run.routes.cache.archive_quarantined(group, artifact, version):
        reply["drift"] = True  # Central has since served other bytes for this release
    return reply


def _archive_reply(group: str, artifact: str, version: str, digest: str, facts: bytes, *, source: str) -> dict[str, Any]:
    return {
        "status": "verified",
        "source": source,
        "identity": {"group": group, "artifact": artifact, "version": version},
        "sha256": digest,
        "facts_sha256": hashlib.sha256(facts).hexdigest(),
        "body_b64": base64.b64encode(facts).decode("ascii"),
    }


def _observed(
    run: _Run,
    kind: str,
    query: bytes,
    send: Callable[[], Reply],
    valid: Callable[[bytes], bool],
    cacheable: Callable[[bytes], bool] = lambda data: True,
) -> dict[str, Any]:
    """A refreshable fact from the cache or one fetch. Only a 200 the caller's check accepts is returned, and it is
    recorded only when ``cacheable`` also holds. A replayed reply keeps its source time, so it expires as it would have."""
    hit = run.routes.cache.observation(kind, query)
    if hit is not None:
        observed_ms, data = hit
        return {
            "status": "observed",
            "source": "cache",
            "observed_utc": format_utc(observed_ms),
            "body_b64": base64.b64encode(data).decode("ascii"),
        }
    reply = send()
    if reply.status != 200 or not valid(reply.body):
        return {"status": "unknown", "reason": f"http_{reply.status}" if reply.status != 200 else "invalid_reply"}
    observed_ms = reply.observed_ms if reply.observed_ms is not None else run.routes.state.now_ms()
    if cacheable(reply.body):
        run.routes.cache.record_observation(kind, query, reply.body, observed_ms)  # records nothing once past its ceiling
    answer: dict[str, Any] = {
        "status": "observed",
        "source": "upstream",
        "observed_utc": format_utc(observed_ms),
        "body_b64": base64.b64encode(reply.body).decode("ascii"),
    }
    if run.routes.state.now_ms() - observed_ms >= CEILINGS_MS[kind]:
        answer["stale"] = True  # a replayed fact older than its ceiling: the caller must not treat it as current
    return answer


def _publication(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    try:
        group, artifact = check_group(body["group"]), check_artifact(body["artifact"])
    except CoordinateRejected:
        raise _Refused(400, "invalid_request", "coordinate_rejected") from None
    _private(run, group)
    run.check()
    run.charge()
    path = central_path(group, artifact, None, "maven-metadata.xml")
    return _observed(
        run,
        "publication",
        path.encode("ascii"),
        lambda: run.fetch(method="GET", host=CENTRAL, path=path, accept="application/xml"),
        lambda data: _maven_metadata(data, group, artifact),
    )


def _pypi_publication(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    """The versions PyPI publishes for one normalized name, and whether each is yanked (Plan 12.18 Task 3). Only versions
    and flags leave: never a URL, a file name or a yank reason (Fable M4)."""
    try:
        name = check_pypi_name(body["name"])
    except NameRejected:
        raise _Refused(400, "invalid_request", "coordinate_rejected") from None
    _listed_name(run, name)
    run.check()
    run.charge()
    path = f"/pypi/{name}/json"
    query = path.encode("ascii")
    cache = run.routes.cache
    hit = cache.observation(_PYPI_SUMMARY_CACHE, query, max_body_bytes=MAX_PYPI_SUMMARY_BYTES)
    if hit is not None and _valid_pypi_summary(hit[1], name):
        observed_ms, body_bytes = hit
        source = "cache"
    else:
        reply = run.fetch(method="GET", host=PYPI, path=path, accept="application/json", limit=MAX_PYPI_PROJECT_BYTES)
        if reply.status != 200:
            return {"status": "unknown", "reason": f"http_{reply.status}"}
        summary = _pypi_summary(reply.body, name)
        if summary is None:
            return {"status": "unknown", "reason": "invalid_reply"}
        body_bytes = _pypi_summary_bytes(summary)
        if len(body_bytes) > MAX_PYPI_SUMMARY_BYTES:
            return {"status": "unknown", "reason": "invalid_reply"}
        observed_ms = reply.observed_ms if reply.observed_ms is not None else run.routes.state.now_ms()
        cache.record_observation(_PYPI_SUMMARY_CACHE, query, body_bytes, observed_ms)
        source = "upstream"
    result: dict[str, Any] = {
        "status": "observed",
        "source": source,
        "observed_utc": format_utc(observed_ms),
        "body_b64": base64.b64encode(body_bytes).decode("ascii"),
    }
    if run.routes.state.now_ms() - observed_ms >= CEILINGS_MS[_PYPI_SUMMARY_CACHE]:
        result["stale"] = True
    return result


def _pypi_summary_bytes(summary: dict[str, Any]) -> bytes:
    return json.dumps(summary, sort_keys=True, separators=(",", ":")).encode("ascii")


def _pypi_version(value: object) -> bool:
    return isinstance(value, str) and len(value) <= 48 and _PYPI_VERSION.fullmatch(value) is not None


def _valid_pypi_summary(data: bytes, name: str) -> bool:
    summary = _json_object(data)
    if summary is None or summary.keys() != {"name", "versions", "dropped"} or summary["name"] != name:
        return False
    versions, dropped = summary["versions"], summary["dropped"]
    return (
        isinstance(versions, dict)
        and type(dropped) is int
        and 0 <= dropped <= MAX_PYPI_VERSIONS - len(versions)
        and all(_pypi_version(version) and state in _PYPI_STATES for version, state in versions.items())
        and data == _pypi_summary_bytes(summary)
    )


def _pypi_summary(data: bytes, name: str) -> dict[str, Any] | None:
    """`{name, versions: {version: available|yanked|no_files}, dropped}` from a PyPI JSON page naming exactly ``name``, or
    None. A version is yanked only when it has files and every one is yanked; a version outside the canonical grammar is
    counted, never shown."""
    if len(data) > MAX_PYPI_PROJECT_BYTES:
        return None
    parsed = _json_object(data)
    info = parsed.get("info") if parsed else None
    releases = parsed.get("releases") if parsed else None
    if not isinstance(info, dict) or not isinstance(info.get("name"), str) or not isinstance(releases, dict):
        return None
    if re.sub(r"[-_.]+", "-", info["name"]).lower() != name or len(releases) > MAX_PYPI_VERSIONS:
        return None
    versions: dict[str, str] = {}
    dropped = 0
    for version, files in releases.items():
        if not isinstance(files, list) or not all(isinstance(item, dict) for item in files):
            return None
        if not _pypi_version(version):
            dropped += 1
            continue
        if not files:
            versions[version] = "no_files"
        else:
            versions[version] = "yanked" if all(item.get("yanked") is True for item in files) else "available"
    return {"name": name, "versions": versions, "dropped": dropped}


def _maven_metadata(data: bytes, group: str, artifact: str) -> bool:
    """Whether ``data`` is a `maven-metadata.xml` naming exactly this group and artifact (an error page is not)."""
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError, DefusedXmlException, ValueError:
        return False
    return root.tag == "metadata" and root.findtext("groupId") == group and root.findtext("artifactId") == artifact


def _json_object(data: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(data)
    except ValueError, RecursionError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _values(parsed: dict[str, Any], name: str) -> bool:
    entry = parsed.get(name)
    return isinstance(entry, dict) and isinstance(entry.get("values"), list)


def _capabilities(data: bytes) -> bool:
    """The Initializr metadata: Boot versions and dependency groups, each a ``values`` list (an error page is not)."""
    parsed = _json_object(data)
    return parsed is not None and _values(parsed, "bootVersion") and _values(parsed, "dependencies")


def _boot_dependencies(boot: str) -> Callable[[bytes], bool]:
    """The dependency map for exactly the requested Boot version."""

    def valid(data: bytes) -> bool:
        parsed = _json_object(data)
        return parsed is not None and parsed.get("bootVersion") == boot and isinstance(parsed.get("dependencies"), dict)

    return valid


def _spring(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    try:
        boot = check_version(body["boot_version"])
    except CoordinateRejected:
        raise _Refused(400, "invalid_request", "coordinate_rejected") from None
    _private(run, "org.springframework.boot")  # the Boot version is a Boot identity (Codex CP1 re-review 9)
    run.check()
    run.charge()
    replies = {}
    for name, path, query, valid in (
        ("capabilities", "/", (), _capabilities),
        ("dependencies", "/dependencies", (("bootVersion", boot),), _boot_dependencies(boot)),
    ):
        key = (path + "?" + "&".join(f"{k}={v}" for k, v in query)).encode("ascii")

        def send(path: str = path, query: tuple[tuple[str, str], ...] = query) -> Reply:
            return run.fetch(method="GET", host=INITIALIZR, path=path, accept=INITIALIZR_JSON, query=query)

        replies[name] = _observed(run, "spring", key, send, valid)
    return {"status": "observed", "replies": replies}


def _osv_slot(slot: object) -> dict[str, Any]:
    """Only validated identifiers and whether more pages exist. Everything else in the slot is dropped."""
    if not isinstance(slot, dict) or not set(slot) <= {"vulns", "next_page_token"}:
        return {"invalid": True}  # an error object is not the qualified empty slot `{}` (Codex CP1 re-review 3)
    vulns = slot.get("vulns", [])
    if not isinstance(vulns, list) or any(
        not isinstance(v, dict) or not isinstance(v.get("id"), str) or not _OSV_ID.fullmatch(v["id"]) for v in vulns
    ):
        return {"invalid": True}
    token = slot.get("next_page_token")
    if "next_page_token" in slot and not (isinstance(token, str) and token):
        return {"invalid": True}  # an empty or null token is not the qualified empty slot `{}` (Codex CP1 re-review 12)
    return {"ids": sorted({v["id"] for v in vulns}), "vulns_present": "vulns" in slot, "continuation": "next_page_token" in slot}


def _osv_package(group: str, artifact: str, version: str) -> dict[str, Any]:
    return {"package": {"ecosystem": "Maven", "name": f"{group}:{artifact}"}, "version": version}


def _osv(run: _Run, kind_path: str, payload: dict[str, Any], count: int | None) -> dict[str, Any]:
    request = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    run.check()
    run.charge()

    def valid(data: bytes) -> bool:
        try:
            parsed = json.loads(data)
        except ValueError, UnicodeDecodeError:
            return False
        if count is None:
            return isinstance(parsed, dict)
        return isinstance(parsed, dict) and isinstance(parsed.get("results"), list) and len(parsed["results"]) == count

    def slots(data: bytes) -> list[dict[str, Any]]:
        parsed = json.loads(data)
        return [_osv_slot(slot) for slot in parsed["results"]] if count is not None else [_osv_slot(parsed)]

    observed = _observed(
        run,
        "osv",
        kind_path.encode("ascii") + b"\x00" + request,
        lambda: run.fetch(method="POST", host=OSV, path=kind_path, accept="application/json", body=request),
        valid,
        lambda data: not any(slot.get("invalid") for slot in slots(data)),  # an invalid slot is answered, never cached
    )
    if observed["status"] != "observed":
        return observed
    observed["results"] = slots(base64.b64decode(observed.pop("body_b64")))
    return observed


def _osv_batch(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    items = body["identities"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_OSV_BATCH:
        raise _Refused(400, "invalid_request", "batch_malformed")
    identities = [_identity(item) for item in items]
    for group, _, _ in identities:
        _private(run, group)
    return _osv(run, "/v1/querybatch", {"queries": [_osv_package(*identity) for identity in identities]}, len(identities))


def _osv_batch_pypi(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    """OSV for Python identities (Plan 12.18 Task 3): the same batch seam, ecosystem `PyPI`."""
    items = body["identities"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_OSV_BATCH:
        raise _Refused(400, "invalid_request", "batch_malformed")
    identities = [_pypi_identity(run, item) for item in items]
    queries = [{"package": {"ecosystem": "PyPI", "name": name}, "version": version} for name, version in identities]
    return _osv(run, "/v1/querybatch", {"queries": queries}, len(identities))


def _osv_query(run: _Run, body: dict[str, Any]) -> dict[str, Any]:
    group, artifact, version = _identity(body["identity"])
    _private(run, group)
    return _osv(run, "/v1/query", _osv_package(group, artifact, version), None)


_ACTIONS: Mapping[str, Callable[[_Run, dict[str, Any]], dict[str, Any]]] = {
    "open": _open,
    "cancel": _cancel,
    "publication": _publication,
    "model": _model,
    "archive": _archive,
    "spring": _spring,
    "osv_batch": _osv_batch,
    "osv_query": _osv_query,
    "osv_batch_pypi": _osv_batch_pypi,
    "pypi_publication": _pypi_publication,
}


def build_dependency_routes(config: GatewayServiceConfig, *, transport: DependencyTransport | None = None) -> DependencyRoutes | None:
    """The dependency routes, independent of the legacy tool routes: tool-state Redis, an enabled valid policy and the
    startup attestation are required; the legacy allowed domains are not. ``transport`` is an in-process seam only (the
    fixture transport); the entrypoint never passes one, so an ordinary launch always uses `HttpsTransport`."""
    policy, attestation = config.dependency_policy, config.dependency_attestation
    if not isinstance(policy, DependencyPolicy) or attestation is None or not config.tool_redis_url:
        return None
    client = RedisGatewayToolStateStore.from_url(config.tool_redis_url).redis_client
    return DependencyRoutes(
        policy=policy,
        attestation=attestation,
        state=DependencyRunState(client=client),  # type: ignore[arg-type]  # redis.Redis has eval
        cache=DependencyCache(client=client),  # type: ignore[arg-type]  # and get/set
        transport=transport or HttpsTransport(),
        fence=ReplayFence(),
    )
