"""Typed dependency evidence: the static C3 policy, advisory coverage, the eight operations and their rendering
(Plan 12.17 Task 3; controls M1, O1; ADR-056 C3 and C4).

Pure: every fact arrives with its source and observation time, and every result keeps them. The policy (ADR-056 C3):
recommend only stable, supported releases compatible with the project's baseline (its Java release and its managing
Boot version); never change the baseline silently, so an alternate baseline is a separate, labelled proposal; offer
prerelease or out-of-support releases only on explicit request; cite every fact; and a failed or missing lookup means
`unknown`, never "none exists". A negative compatibility claim needs official coverage of the selector.

The estimate is static: it is never labelled resolved, and a conflict's winner stays unknown.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal, cast, get_args

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from packaging.version import InvalidVersion, Version

from context_engine.dependency import ClosureResult, Declaration, Edge, Inventory
from context_engine.maven_model import Coordinate, CoordinateRejected, check_version, coordinate

SUPPORT_SCHEMA = "optimus.dependency.spring_support/1"
UNDATED_ROW_DAYS = 30  # a snapshot row without a stated support end expires 30 days after its observation
CENTRAL_VALIDITY = timedelta(hours=24)  # how long a refreshable Central observation backs an approval receipt
BOOT_GROUP, CLOUD_GROUP = "org.springframework.boot", "org.springframework.cloud"
BOOT_PARENT, BOOT_BOM, CLOUD_BOM = "spring-boot-starter-parent", "spring-boot-dependencies", "spring-cloud-dependencies"
STATIC_LABEL = "static estimate from declared POMs, not a resolved build"
FALLBACK_LABEL = "Initializr unavailable: official snapshot and Central fallback"
MAX_PATHS = 16
CENTRAL_SITE = "https://central.sonatype.com/artifact"
OSV_SITE = "https://osv.dev/vulnerability"
OSV_QUERY = "https://osv.dev (batch query)"
Operation = Literal["inventory", "why", "conflicts", "compatibility", "advice", "diff", "advisories", "lookup"]
OPERATIONS: tuple[Operation, ...] = ("inventory", "why", "conflicts", "compatibility", "advice", "diff", "advisories", "lookup")

_NUMERIC = re.compile(r"(\d+(?:\.\d+)*)(.*)")
_STABLE_QUALIFIERS = re.compile(r"(?i)[.-]?(release|final|ga|sr\d+)")
_PRERELEASE = re.compile(r"(?i)[.-]?(m\d+|rc\d+|cr\d*|alpha\d*|beta\d*|milestone\d*|preview\d*|build-snapshot|snapshot)")
_OSV_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class EvidenceInvalid(ValueError):
    """A packaged or replied document does not have the expected shape. ``reason`` is stable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# --- citations and versions -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Citation:
    label: str  # "official snapshot", "Initializr", "Central", "OSV"
    source: str  # the citable URL; a citation never authorizes a fetch
    observed_utc: str
    stale: bool = False
    immutable: bool = False  # a verified release POM: it never changes, so it has no observation time and no validity limit
    expires_utc: str | None = None  # a current claim's own end (a stated support end), before its observation ceiling

    def text(self) -> str:
        """An immutable verified release has no observation time: it is cited without one, never with an invented date."""
        when = f" (observed {self.observed_utc}{', stale' if self.stale else ''})" if self.observed_utc else ""
        return f"{self.label}: {self.source}{when}"


def merged_citations(citations: Iterable[Citation]) -> tuple[Citation, ...]:
    """One citation per source, time and state, in first-seen order, keeping the earliest stated end any of them carries
    (Plan 12.17 CP2): a receipt never outlives the shortest claim it supports."""
    merged: dict[tuple[str, str, str, bool, bool], Citation] = {}
    for citation in citations:
        key = (citation.label, citation.source, citation.observed_utc, citation.stale, citation.immutable)
        kept = merged.setdefault(key, citation)
        if citation.expires_utc is not None and (kept.expires_utc is None or citation.expires_utc < kept.expires_utc):
            merged[key] = replace(kept, expires_utc=citation.expires_utc)
    return tuple(merged.values())


def stability(version: str) -> Literal["stable", "prerelease", "unknown"]:
    """Recognized stable qualifiers make the stable subset; anything unrecognized is not offered by default."""
    match = _NUMERIC.fullmatch(version)
    if match is None:
        return "unknown"
    rest = match.group(2)
    if rest == "" or _STABLE_QUALIFIERS.fullmatch(rest):
        return "stable"
    if _PRERELEASE.fullmatch(rest):
        return "prerelease"
    return "unknown"


def version_key(version: str) -> tuple[tuple[int, ...], int, str]:
    """An ordering for versions of one artifact: numeric parts, then stable above prerelease, then the text."""
    match = _NUMERIC.fullmatch(version)
    numbers = tuple(int(part) for part in match.group(1).split(".")) if match else ()
    return numbers, 1 if stability(version) == "stable" else 0, version


def line(version: str) -> str | None:
    """``major.minor`` of a version (a Boot line or a Cloud train), or None."""
    match = _NUMERIC.fullmatch(version)
    parts = match.group(1).split(".") if match else []
    return f"{parts[0]}.{parts[1]}" if len(parts) >= 2 else None


def java_release(value: str | None) -> int | None:
    """A Java feature release from a property value: ``17`` or the old ``1.8`` form."""
    if value is None or not re.fullmatch(r"\d{1,2}(\.\d{1,2})?", value):
        return None
    major, _, minor = value.partition(".")
    return int(minor) if major == "1" and minor else int(major)


def _utc(value: object, reason: str) -> datetime:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z", value):
        raise EvidenceInvalid(reason)
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise EvidenceInvalid(reason) from None


def _dated(value: object) -> bool:
    """A well-formed UTC observation time: an answer without one is never current evidence."""
    try:
        _utc(value, "undated")
    except EvidenceInvalid:
        return False
    return True


# --- the official support snapshot ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SupportRow:
    id: str
    kind: Literal["boot_support", "boot_requirements", "cloud_train"]
    subject: str  # the Boot line or the Cloud train
    support_end: date | None
    java_min: int | None
    java_max: int | None
    boot_generations: tuple[str, ...]
    source: str
    observed: datetime
    digest: str

    def citation(self, today: date) -> Citation:
        return Citation("official snapshot", self.source, self.observed.strftime("%Y-%m-%dT%H:%M:%SZ"), self.stale(today))

    def stale(self, today: date) -> bool:
        """A row without a stated end expires; a stated end is honored until it passes (and an ended one stays ended)."""
        return self.support_end is None and today - self.observed.date() > timedelta(days=UNDATED_ROW_DAYS)


def load_support(data: bytes) -> tuple[SupportRow, ...]:
    """Parse the packaged snapshot strictly; any deviation is `EvidenceInvalid` and no row is used."""
    try:
        document = json.loads(data.decode("ascii"))
    except UnicodeDecodeError, ValueError:
        raise EvidenceInvalid("support_unreadable") from None
    if not isinstance(document, dict) or document.get("schema") != SUPPORT_SCHEMA or not isinstance(document.get("rows"), list):
        raise EvidenceInvalid("support_schema")
    rows = []
    seen: set[tuple[str, str]] = set()
    for raw in document["rows"]:
        row = _support_row(raw)
        if (row.kind, row.subject) in seen:
            raise EvidenceInvalid("support_duplicate")
        seen.add((row.kind, row.subject))
        rows.append(row)
    return tuple(rows)


def _support_row(raw: object) -> SupportRow:
    if not isinstance(raw, dict) or raw.get("kind") not in ("boot_support", "boot_requirements", "cloud_train"):
        raise EvidenceInvalid("support_row")
    kind = raw["kind"]
    scope = raw.get("scope")
    subject = scope.get("train" if kind == "cloud_train" else "boot") if isinstance(scope, dict) else None
    if not isinstance(subject, str) or line(subject) != subject:
        raise EvidenceInvalid("support_scope")
    end = raw.get("support_end")
    try:
        support_end = date.fromisoformat(end) if end is not None else None
    except TypeError, ValueError:
        raise EvidenceInvalid("support_end") from None
    java = (raw.get("java_min"), raw.get("java_max")) if kind == "boot_requirements" else (None, None)
    if kind == "boot_requirements" and not (isinstance(java[0], int) and (java[1] is None or isinstance(java[1], int))):
        raise EvidenceInvalid("support_java")
    generations = raw.get("boot_generations", []) if kind == "cloud_train" else []
    if not isinstance(generations, list) or not all(isinstance(g, str) and line(g) == g for g in generations):
        raise EvidenceInvalid("support_generations")
    source, digest = raw.get("source"), raw.get("digest")
    if not isinstance(source, str) or not source.startswith(("https://spring.io/", "https://docs.spring.io/", "https://api.spring.io/")):
        raise EvidenceInvalid("support_source")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or not isinstance(raw.get("id"), str):
        raise EvidenceInvalid("support_digest")
    return SupportRow(
        id=raw["id"],
        kind=kind,
        subject=subject,
        support_end=support_end,
        java_min=java[0],
        java_max=java[1],
        boot_generations=tuple(generations),
        source=source,
        observed=_utc(raw.get("observed_utc"), "support_observed"),
        digest=digest,
    )


@dataclass(frozen=True)
class Fact:
    """One answer with its evidence. ``status`` is a fixed word; ``unknown`` never means "none exists"."""

    status: str
    detail: str
    citations: tuple[Citation, ...] = ()


def _row(rows: Iterable[SupportRow], kind: str, subject: str | None) -> SupportRow | None:
    return next((row for row in rows if row.kind == kind and row.subject == subject), None)


def support_fact(rows: Iterable[SupportRow], kind: Literal["boot_support", "cloud_train"], version: str, today: date) -> Fact:
    """``supported`` while a stated OSS end has not passed, ``ended`` once it has, else ``unknown`` (no row, no stated
    end, or a stale row: then the old observation date is shown)."""
    row = _row(rows, kind, line(version))
    if row is None:
        return Fact("unknown", f"no official support row covers {line(version) or version}")
    citation = row.citation(today)
    if row.support_end is None:
        return Fact("unknown", f"the official source states no support end for {row.subject}", (citation,))
    if today > row.support_end:
        return Fact("ended", f"{row.subject} OSS support ended {row.support_end.isoformat()}", (citation,))
    until = f"{(row.support_end + timedelta(days=1)).isoformat()}T00:00:00Z"  # supported through the stated end day (Codex CP2 5)
    return Fact("supported", f"{row.subject} OSS support until {row.support_end.isoformat()}", (replace(citation, expires_utc=until),))


def java_fact(rows: Iterable[SupportRow], boot: str, java: int | None, today: date) -> Fact:
    row = _row(rows, "boot_requirements", line(boot))
    if java is None:
        return Fact("unknown", "the project's Java release is not statically known")
    if row is None or row.java_min is None:
        return Fact("unknown", f"no official requirements row covers Boot {line(boot) or boot}")
    citation = row.citation(today)
    if citation.stale:
        return Fact("unknown", f"the Boot {row.subject} requirements row is stale", (citation,))
    bound = f"Java {row.java_min}" + (f" to {row.java_max}" if row.java_max is not None else " or later")
    if java < row.java_min or (row.java_max is not None and java > row.java_max):
        return Fact("incompatible", f"Java {java} is outside Boot {row.subject}'s {bound}", (citation,))
    return Fact("compatible", f"Java {java} is within Boot {row.subject}'s {bound}", (citation,))


def cloud_compatibility(rows: Iterable[SupportRow], train: str, boot: str, today: date) -> Fact:
    """Official train-to-Boot coverage: a row that covers the train decides; no row means unknown."""
    row = _row(rows, "cloud_train", line(train))
    if row is None:
        return Fact("unknown", f"no official compatibility row covers Spring Cloud {line(train) or train}")
    citation = row.citation(today)
    if citation.stale:
        return Fact("unknown", f"the Spring Cloud {row.subject} compatibility row is stale", (citation,))
    if line(boot) in row.boot_generations:
        return Fact("compatible", f"Spring Cloud {row.subject} supports Boot {line(boot)}", (citation,))
    supported = ", ".join(row.boot_generations) or "no listed Boot line"
    return Fact("incompatible", f"Spring Cloud {row.subject} supports Boot {supported}, not {line(boot)}", (citation,))


def official_trains(rows: Iterable[SupportRow], boot: str, today: date | None = None) -> tuple[str, ...]:
    """The official trains for a Boot line; given ``today``, only rows still current (a recommendation's independent source)."""
    return tuple(
        row.subject
        for row in rows
        if row.kind == "cloud_train" and line(boot) in row.boot_generations and (today is None or not row.stale(today))
    )


# --- replied documents ------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Observed:
    """A refreshable reply as the host received it: the body, or why there is none."""

    status: Literal["observed", "unknown", "not_looked_up"]
    observed_utc: str | None = None
    body: bytes | None = None
    reason: str | None = None
    stale: bool = False

    @property
    def current(self) -> bool:
        """Current evidence: not replayed past its ceiling, and with a well-formed observation time."""
        return not self.stale and _dated(self.observed_utc)


def parse_capabilities(body: bytes) -> tuple[str, ...]:
    """Initializr's offered Boot versions, in its order."""
    document = _json(body)
    values = document.get("bootVersion", {}).get("values") if isinstance(document.get("bootVersion"), dict) else None
    if not isinstance(values, list):
        raise EvidenceInvalid("initializr_capabilities")
    found = []
    for value in values:
        if isinstance(value, dict) and isinstance(value.get("id"), str):
            try:
                found.append(check_version(value["id"]))
            except CoordinateRejected:
                continue
    return tuple(found)


@dataclass(frozen=True)
class InitializrMap:
    boot: str
    boms: Mapping[str, Coordinate]
    starters: Mapping[str, tuple[str, str, str | None]]  # Initializr id -> (group, artifact, bom id)


def parse_boot_dependencies(body: bytes, boot: str) -> InitializrMap:
    """Initializr's dependency map for exactly ``boot``: its BOMs and the starters they manage."""
    document = _json(body)
    if document.get("bootVersion") != boot or not isinstance(document.get("dependencies"), dict):
        raise EvidenceInvalid("initializr_dependencies")
    boms = {}
    for name, entry in (document.get("boms") or {}).items():
        try:
            boms[name] = coordinate(entry["groupId"], entry["artifactId"], entry["version"])
        except KeyError, TypeError, CoordinateRejected:
            continue
    starters = {}
    for name, entry in document["dependencies"].items():
        if isinstance(entry, dict) and isinstance(entry.get("groupId"), str) and isinstance(entry.get("artifactId"), str):
            bom = entry.get("bom") if isinstance(entry.get("bom"), str) else None
            starters[name] = (entry["groupId"], entry["artifactId"], bom)
    return InitializrMap(boot, boms, starters)


def parse_publication(body: bytes, group: str, artifact: str) -> tuple[str, ...]:
    """The versions a ``maven-metadata.xml`` for exactly this artifact lists, newest first."""
    try:
        root = ElementTree.fromstring(body, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except ElementTree.ParseError, DefusedXmlException, ValueError:
        raise EvidenceInvalid("publication_unreadable") from None
    if root.tag != "metadata" or root.findtext("groupId") != group or root.findtext("artifactId") != artifact:
        raise EvidenceInvalid("publication_identity")
    versions = set()
    for element in root.findall("./versioning/versions/version"):
        try:
            versions.add(check_version((element.text or "").strip()))
        except CoordinateRejected:
            continue
    return tuple(sorted(versions, key=version_key, reverse=True))


def _json(body: bytes) -> dict[str, Any]:
    try:
        document = json.loads(body)
    except UnicodeDecodeError, ValueError:
        raise EvidenceInvalid("json_unreadable") from None
    if not isinstance(document, dict):
        raise EvidenceInvalid("json_shape")
    return document


# --- baseline and C3 advice -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Baseline:
    java: int | None
    java_property: str | None
    boot: str | None
    boot_source: str | None  # the parent or BOM that pins it
    cloud: str | None
    alternate: bool = False  # True when the caller asked about another baseline: a separate proposal, never applied


_JAVA_PROPERTIES = ("maven.compiler.release", "java.version", "maven.compiler.target", "maven.compiler.source")


def baseline(inventory: Inventory) -> Baseline:
    """The selected module's baseline as its effective model states it."""
    java, java_property = None, None
    for name in _JAVA_PROPERTIES:
        found = java_release(inventory.properties.get(name))
        if found is not None:
            java, java_property = found, name
            break
    boot, boot_source = None, None
    for identity in (*inventory.parents, *inventory.boms):
        if identity.group == BOOT_GROUP and identity.artifact in (BOOT_PARENT, BOOT_BOM):
            boot, boot_source = identity.version, str(identity)
            break
    cloud = next((i.version for i in inventory.boms if (i.group, i.artifact) == (CLOUD_GROUP, CLOUD_BOM)), None)
    return Baseline(java, java_property, boot, boot_source, cloud)


@dataclass(frozen=True)
class Publication:
    """A publication list and whether an exact release POM was verified."""

    versions: Observed  # the maven-metadata reply for the artifact
    verified: Mapping[str, Citation] = field(default_factory=dict)  # version -> Central citation of its verified POM


@dataclass(frozen=True)
class Advice:
    status: Literal["recommended", "not_recommended", "unknown"]
    baseline: Baseline
    candidate: Coordinate | None
    facts: tuple[tuple[str, Fact], ...]  # (name, fact) in display order
    declarations: tuple[str, ...]  # the minimal change, as POM text; managed versions omitted
    labels: tuple[str, ...]
    alternates: tuple[str, ...] = ()


def central_citation(identity: Coordinate, observed_utc: str) -> Citation:
    return Citation("Central", f"{CENTRAL_SITE}/{identity.group}/{identity.artifact}/{identity.version}", observed_utc, immutable=True)


def _publication_fact(publication: Publication | None, identity: Coordinate, *, allow_prerelease: bool) -> Fact:
    if publication is None or publication.versions.status != "observed" or publication.versions.body is None:
        reason = publication.versions.reason if publication else "not looked up"
        return Fact("unknown", f"publication of {identity.artifact} unknown ({reason})")
    try:
        versions = parse_publication(publication.versions.body, identity.group, identity.artifact)
    except EvidenceInvalid as error:
        return Fact("unknown", f"publication of {identity.artifact} unknown ({error.reason})")
    listing = Citation(
        "Central",
        f"{CENTRAL_SITE}/{identity.group}/{identity.artifact}",
        publication.versions.observed_utc or "",
        publication.versions.stale,
    )
    verified = publication.verified.get(identity.version)
    citations = (listing, verified) if verified else (listing,)
    current = publication.versions.current
    if identity.version not in versions:
        if not current:
            return Fact("unknown", f"{identity.version} not in a stale or undated publication list", citations)
        return Fact("unpublished", f"{identity.version} is not listed for {identity.artifact}", citations)
    kind = stability(identity.version)
    if kind != "stable" and not allow_prerelease:
        return Fact("prerelease", f"{identity.version} is {kind}: offered only on explicit request", citations)
    if not current:  # a current publication claim needs a current, dated list (Codex CP2 re-review 5)
        return Fact("unknown", f"{identity.version} is listed only in a stale or undated publication list", citations)
    if verified is None:
        return Fact("listed", f"{identity.version} is listed; its release POM was not verified", citations)
    return Fact("published", f"{identity.version} is listed and its release POM verified", citations)


def advise_cloud(
    base: Baseline,
    *,
    starters: tuple[str, ...],
    initializr: Observed,
    publication: Publication | None,
    rows: tuple[SupportRow, ...],
    today: date,
    allow_prerelease: bool = False,
    allow_unsupported: bool = False,
) -> Advice:
    """The Spring Cloud BOM and managed starters for the baseline's Boot and Java (discovery cases 1 and 2)."""
    facts: list[tuple[str, Fact]] = []
    labels = [STATIC_LABEL] + (["alternate baseline: a separate proposal, the project's baseline is unchanged"] if base.alternate else [])
    if base.boot is None:
        facts.append(("baseline", Fact("unknown", "no Spring Boot parent or BOM pins this module's Boot version")))
        return Advice("unknown", base, None, tuple(facts), (), tuple(labels))
    facts.append(("boot support", support_fact(rows, "boot_support", base.boot, today)))
    facts.append(("java", java_fact(rows, base.boot, base.java, today)))
    mapping: InitializrMap | None = None
    citation = Citation(
        "Initializr", f"https://start.spring.io/dependencies?bootVersion={base.boot}", initializr.observed_utc or "", initializr.stale
    )
    if initializr.status == "observed" and initializr.body is not None and not initializr.current:
        facts.append(("initializr", Fact("unknown", "the Initializr mapping is stale or undated; not treated as current", (citation,))))
    elif initializr.status == "observed" and initializr.body is not None:
        try:
            mapping = parse_boot_dependencies(initializr.body, base.boot)
        except EvidenceInvalid as error:
            facts.append(("initializr", Fact("unknown", f"Initializr mapping unreadable ({error.reason})")))
    else:
        facts.append(("initializr", Fact("unknown", f"Initializr mapping unknown ({initializr.reason or initializr.status})")))
    candidate = mapping.boms.get("spring-cloud") if mapping else None
    if mapping is not None and candidate is None:
        facts.append(("initializr", Fact("unknown", f"Initializr maps no Spring Cloud BOM for Boot {base.boot}", (citation,))))
    trains = official_trains(rows, base.boot, today)
    if candidate is not None:
        facts.append(("initializr", Fact("observed", f"Boot {base.boot} maps to {candidate}", (citation,))))
        if trains and line(candidate.version) not in trains:
            facts.append(("disagreement", Fact("disagreement", f"official rows map Boot {line(base.boot)} to {', '.join(trains)}")))
    elif (
        trains
        and publication is not None
        and publication.versions.status == "observed"
        and publication.versions.body
        and publication.versions.current
    ):
        candidate = _fallback_candidate(publication, trains, allow_prerelease)  # official snapshot plus Central proof
        if candidate is not None:
            labels.append(FALLBACK_LABEL)
    if candidate is None:
        return Advice("unknown", base, None, tuple(facts), (), tuple(labels), trains)
    compatibility = cloud_compatibility(rows, candidate.version, base.boot, today)
    facts.append(("compatibility", compatibility))
    published = _publication_fact(publication, candidate, allow_prerelease=allow_prerelease)
    facts.append(("publication", published))
    support = support_fact(rows, "cloud_train", candidate.version, today)
    facts.append(("cloud support", support))
    declarations = _cloud_declarations(candidate, starters, mapping)
    java = next(fact for name, fact in facts if name == "java")
    if compatibility.status == "incompatible" or published.status in ("unpublished", "prerelease") or java.status == "incompatible":
        return Advice("not_recommended", base, candidate, tuple(facts), (), tuple(labels), trains)
    if support.status == "ended" and not allow_unsupported:
        return Advice("not_recommended", base, candidate, tuple(facts), (), tuple(labels), trains)
    status: Literal["recommended", "unknown"] = (
        "recommended"
        if compatibility.status == "compatible" and published.status == "published" and java.status == "compatible"
        else "unknown"
    )
    return Advice(status, base, candidate, tuple(facts), declarations, tuple(labels), trains)


def _fallback_candidate(publication: Publication, trains: tuple[str, ...], allow_prerelease: bool) -> Coordinate | None:
    try:
        versions = parse_publication(publication.versions.body or b"", CLOUD_GROUP, CLOUD_BOM)
    except EvidenceInvalid:
        return None
    for version in versions:  # newest first
        if line(version) in trains and (stability(version) == "stable" or allow_prerelease) and version in publication.verified:
            return coordinate(CLOUD_GROUP, CLOUD_BOM, version)
    return None


def _cloud_declarations(bom: Coordinate, starters: tuple[str, ...], mapping: InitializrMap | None) -> tuple[str, ...]:
    """The BOM import and each requested starter without a version: the BOM manages it."""
    out = [
        "<dependencyManagement><dependencies><dependency>"
        f"<groupId>{bom.group}</groupId><artifactId>{bom.artifact}</artifactId><version>{bom.version}</version>"
        "<type>pom</type><scope>import</scope></dependency></dependencies></dependencyManagement>"
    ]
    for name in starters:
        entry = mapping.starters.get(name) if mapping else None
        if entry is None or entry[2] != "spring-cloud":
            continue  # not a starter this BOM manages: never invent its coordinates
        out.append(f"<dependency><groupId>{entry[0]}</groupId><artifactId>{entry[1]}</artifactId></dependency>")
    return tuple(out)


# --- advisory coverage (control O1) -----------------------------------------------------------------------------------

AdvisoryStatus = Literal["matched", "no_match", "unsupported_identity", "failed", "not_queried"]


@dataclass(frozen=True)
class AdvisoryOutcome:
    identity: str
    status: AdvisoryStatus
    ids: tuple[str, ...] = ()
    incomplete: bool = False  # a continuation the static slice does not follow: more advisories may exist
    observed_utc: str | None = None
    reason: str | None = None
    stale: bool = False  # from a replay past its ceiling: historical, never current coverage
    undated: bool = False  # the answer had no well-formed observation time: never current coverage

    @property
    def citations(self) -> tuple[str, ...]:
        return tuple(f"{OSV_SITE}/{identifier}" for identifier in self.ids)


def outcome_from_slot(
    identity: str, slot: object, *, observed_utc: str | None, empty_qualified: bool, stale: bool = False
) -> AdvisoryOutcome:
    """One submitted identity's slot as the Gateway returned it (only validated ids and the continuation flag). A match from a
    stale replay stays a match, marked stale; a no-match needs a current, dated answer (Codex CP2 6)."""
    if not isinstance(slot, dict) or slot.get("invalid") or not isinstance(slot.get("ids"), list):
        return AdvisoryOutcome(identity, "failed", observed_utc=observed_utc, stale=stale, reason="invalid_slot")
    ids = tuple(i for i in slot["ids"] if isinstance(i, str) and _OSV_ID.fullmatch(i))
    if len(ids) != len(slot["ids"]):
        return AdvisoryOutcome(identity, "failed", observed_utc=observed_utc, stale=stale, reason="invalid_id")
    continuation = bool(slot.get("continuation"))
    dated = _dated(observed_utc)  # Codex CP2 re-review 6: checked before either kind of slot is classified
    if ids:
        return AdvisoryOutcome(identity, "matched", tuple(sorted(ids)), continuation, observed_utc, stale=stale, undated=not dated)
    if continuation:
        return AdvisoryOutcome(identity, "failed", observed_utc=observed_utc, stale=stale, reason="continuation_only")  # token-only
    if stale or not dated:
        return AdvisoryOutcome(
            identity, "failed", observed_utc=observed_utc, stale=stale, reason="stale_answer" if stale else "undated_answer"
        )
    if slot.get("vulns_present") or empty_qualified:
        return AdvisoryOutcome(identity, "no_match", observed_utc=observed_utc, stale=stale)
    return AdvisoryOutcome(identity, "failed", observed_utc=observed_utc, stale=stale, reason="empty_shape_unqualified")


@dataclass(frozen=True)
class AdvisoryCoverage:
    outcomes: tuple[AdvisoryOutcome, ...]

    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(("matched", "no_match", "unsupported_identity", "failed", "not_queried"), 0)
        for outcome in self.outcomes:
            counts[outcome.status] += 1
        counts["incomplete"] = sum(1 for outcome in self.outcomes if outcome.incomplete)
        counts["stale"] = sum(1 for outcome in self.outcomes if outcome.stale and outcome.status == "matched")
        counts["undated"] = sum(1 for outcome in self.outcomes if outcome.undated and outcome.status == "matched")
        return counts

    @property
    def complete(self) -> bool:
        return all(
            outcome.status in ("matched", "no_match") and not (outcome.incomplete or outcome.stale or outcome.undated)
            for outcome in self.outcomes
        )

    def notice(self) -> str:
        """The fixed host notice, appended whenever advisory evidence is sent, even if the model omits it."""
        c = self.counts()
        text = f"Advisories (OSV): {c['matched']} matched, {c['no_match']} no match"
        gaps = c["failed"] + c["not_queried"] + c["unsupported_identity"]
        if gaps or c["incomplete"] or c["stale"] or c["undated"]:
            text += f"; INCOMPLETE: {gaps} not covered, {c['incomplete']} with more pages not read"
            text += f", {c['stale']} matched only in a stale answer" if c["stale"] else ""
            text += f", {c['undated']} matched only in an undated answer" if c["undated"] else ""
        return text + "."


# --- operation results and rendering ----------------------------------------------------------------------------------


Basis = Literal["declared", "estimate", "lock", "published", "native", "native-only"]
_BASIS = re.compile(r" \[basis: (" + "|".join(get_args(Basis)) + r")\]\Z")


# a receipt input that is no path: `//project-files/<how many were looked at>/<selected module folder>`, bound to the digest of the
# project's own files an answer rests on, so one that says "nothing" is checked again too (Codex on Plan 12.18 Task 5)
PROJECT_FILES = "//project-files/"


@dataclass(frozen=True)
class OperationResult:
    operation: Operation
    status: Literal["ok", "partial", "ambiguous", "failed"]
    rows: tuple[str, ...] = ()
    reason: str | None = None
    frontier: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    citations: tuple[Citation, ...] = ()
    labels: tuple[str, ...] = (STATIC_LABEL,)
    coverage: Mapping[str, int] = field(default_factory=dict)
    # what the rows rest on beyond the module's own estimate, for the approval receipt: workspace path and artifact -> sha256
    extra_inputs: Mapping[str, str] = field(default_factory=dict)
    extra_models: Mapping[str, str] = field(default_factory=dict)
    notes_complete: bool | None = None  # whether every declared Boot starter's own note was looked at; None when none was looked for

    @property
    def bases(self) -> tuple[Basis | None, ...]:
        """Each row's basis, typed. The row's own label is the one carrier, so every view shows the same basis."""
        return tuple(cast(Basis, found.group(1)) if (found := _BASIS.search(row)) else None for row in self.rows)


def based(row: str, basis: Basis) -> str:
    """A row with its basis label, as the plan's operation table assigns it (Plan 12.18 design, Fable CP1 Major 5)."""
    return f"{row} [basis: {basis}]"


def failed(operation: Operation, reason: str, *, options: tuple[str, ...] = ()) -> OperationResult:
    return OperationResult(operation, "ambiguous" if options else "failed", reason=reason, options=options, labels=())


def _frontier_lines(result: ClosureResult) -> tuple[str, ...]:
    lines = [f"stop {stop.reason}: {stop.subject}" + (f" (via {' > '.join(stop.path)})" if stop.path else "") for stop in result.frontier]
    return tuple(dict.fromkeys(lines + [f"note {note}" for note in result.notes]))


def _graph_coverage(result: ClosureResult) -> dict[str, int]:
    return {"nodes": len(result.nodes), "edges": len(result.edges), "frontier": len(result.frontier), "conflicts": len(result.conflicts)}


def declaration_name(item: Declaration) -> str:
    kind = f":{item.type}" if item.type != "jar" else ""
    return f"{item.group}:{item.artifact}{kind}" + (f":{item.classifier}" if item.classifier else "")


def declaration_how(item: Declaration) -> str:
    """Where a declaration's version comes from."""
    if item.override:
        return f"override of managed {item.managed_version} ({item.managed_by})"
    if item.omits_managed_version:
        return f"managed by {item.managed_by}"
    return "declared" if item.declared_version else "no version"


def inventory_result(inventory: Inventory, module: str) -> OperationResult:
    rows = [based(f"module {module or '.'}: {inventory.root}", "declared")]
    rows += [based(f"parent {identity}", "declared") for identity in inventory.parents]
    rows += [based(f"bom {identity}", "declared") for identity in inventory.boms]
    for item in inventory.declarations:
        name = declaration_name(item)
        if item.stop:
            rows.append(based(f"dep {name} [{item.scope or '?'}] unread ({item.stop})", "declared"))
            continue
        marks = f"[{item.scope}{', optional' if item.optional else ''}]"
        rows.append(based(f"dep {name}:{item.version or '?'} {marks} {declaration_how(item)}", "estimate"))
    frontier = tuple(f"note {note}" for note in inventory.notes)
    unread = any(item.stop for item in inventory.declarations)
    status: Literal["ok", "partial"] = "partial" if frontier or unread else "ok"
    return OperationResult(
        "inventory",
        status,
        tuple(rows),
        frontier=frontier,
        coverage={"declarations": len(inventory.declarations), "managed": inventory.managed_count},
    )


def _paths(result: ClosureResult, targets: set[Coordinate]) -> list[tuple[Edge, ...]]:
    outgoing: dict[Coordinate, list[Edge]] = {}
    for edge in result.edges:
        outgoing.setdefault(edge.source, []).append(edge)
    found: list[tuple[Edge, ...]] = []
    pending: deque[tuple[Coordinate, tuple[Edge, ...]]] = deque((root, ()) for root in result.roots)
    while pending and len(found) < MAX_PATHS:
        node, path = pending.popleft()
        if node in targets and path:
            found.append(path)
            continue
        for edge in sorted(outgoing.get(node, []), key=lambda e: str(e.target)):
            if all(step.source != edge.target for step in path):  # simple paths only
                pending.append((edge.target, (*path, edge)))
    return found


def why_result(result: ClosureResult, group: str, artifact: str) -> OperationResult:
    """Every justified path to the artifact (shortest first, at most 16), or the conflict paths, or why it is absent."""
    targets = {node for node in result.nodes if (node.group, node.artifact) == (group, artifact) and node not in result.roots}
    rows: list[str] = []
    for path in _paths(result, targets):
        hops = " > ".join(f"{edge.target} [{edge.scope}]" for edge in path)
        rows.append(based(f"{'direct' if len(path) == 1 else f'{len(path)} hops'}: {path[0].source} > {hops}", "estimate"))
    for conflict in result.conflicts:
        if conflict.key == (group, artifact):
            rows += [based(f"conflict path: {' > '.join(path)}", "estimate") for path in conflict.paths]
    stopped = tuple(text for text in _frontier_lines(result) if f"{group}:{artifact}:" in text)
    if not rows:
        reason = "below_frontier" if stopped or result.frontier else "not_in_estimate"
        return OperationResult(
            "why",
            "partial" if result.frontier else "failed",
            reason=reason,
            frontier=stopped or _frontier_lines(result),
            coverage=_graph_coverage(result),
        )
    multiple = len({path[-1].source for path in _paths(result, targets)}) > 1
    if multiple:
        rows.append(based(f"{group}:{artifact} is requested along more than one path", "estimate"))
    status: Literal["ok", "partial"] = "partial" if stopped or any(c.key == (group, artifact) for c in result.conflicts) else "ok"
    return OperationResult("why", status, tuple(rows), frontier=stopped, coverage=_graph_coverage(result))


def conflicts_result(result: ClosureResult, winners: Mapping[tuple[str, str], str] | None = None) -> OperationResult:
    """`winners` is a matching native report's selection (Plan 12.18 Task 7); without one, no winner is named."""
    rows = []
    for conflict in result.conflicts:
        name, versions = ":".join(conflict.key), ", ".join(conflict.versions)
        if winners is None:
            rows.append(based(f"conflict {name}: versions {versions}; winner unknown (static)", "estimate"))
        else:
            rows.append(based(f"conflict {name}: versions {versions}", "estimate"))
            chosen = winners.get(conflict.key)
            rows.append(based(f"  winner {chosen}" if chosen else "  not in the resolved graph", "native"))
        rows += [based(f"  path {' > '.join(path)}", "estimate") for path in conflict.paths]
    status: Literal["ok", "partial"] = "partial" if result.frontier or result.notes else "ok"
    return OperationResult(
        "conflicts",
        status,
        tuple(rows) or (based("no unmanaged version conflict in the estimate", "estimate"),),
        frontier=_frontier_lines(result),
        coverage=_graph_coverage(result),
    )


def diff_result(base: ClosureResult, candidate: ClosureResult, change: str) -> OperationResult:
    """Node differences by artifact between the current estimate and the candidate change's. Incomplete carries both
    frontiers, so a missing node below a stop is never read as removed."""

    def by_key(result: ClosureResult) -> dict[tuple[str, str], set[str]]:
        found: dict[tuple[str, str], set[str]] = {}
        for node in result.nodes:
            found.setdefault(node.key, set()).add(node.version)
        return found

    before, after = by_key(base), by_key(candidate)
    rows = [based(f"change: {change}", "declared")]  # the change asked for
    for key in sorted(set(before) | set(after)):
        old, new = before.get(key, set()), after.get(key, set())
        name = f"{key[0]}:{key[1]}"
        if not old:
            rows.append(based(f"added {name}:{', '.join(sorted(new))}", "estimate"))
        elif not new:
            rows.append(based(f"removed {name}:{', '.join(sorted(old))}", "estimate"))
        elif old != new:
            rows.append(based(f"changed {name}: {', '.join(sorted(old))} -> {', '.join(sorted(new))}", "estimate"))
    frontier = tuple(f"current {text}" for text in _frontier_lines(base)) + tuple(
        f"candidate {text}" for text in _frontier_lines(candidate)
    )
    status: Literal["ok", "partial"] = "partial" if frontier else "ok"
    return OperationResult(
        "diff", status, tuple(rows), frontier=frontier, coverage={"current": len(base.nodes), "candidate": len(candidate.nodes)}
    )


def facts_result(operation: Literal["compatibility", "advice"], advice: Advice) -> OperationResult:
    base = advice.baseline
    rows = [
        f"baseline: Boot {base.boot or 'unknown'}"
        + (f" (from {base.boot_source})" if base.boot_source else "")
        + f", Java {base.java if base.java is not None else 'unknown'}"
        + (f" ({base.java_property})" if base.java_property else "")
        + (f", Spring Cloud {base.cloud}" if base.cloud else "")
    ]
    rows = [based(rows[0], "declared")]
    # the verdict and every fact but the baseline rest on published evidence: support rows, Initializr, Central
    rows.append(based(f"{operation}: {advice.status}" + (f" {advice.candidate}" if advice.candidate else ""), "published"))
    rows += [
        based(f"{name}: {fact.status}: {fact.detail}", "declared" if name == "baseline" else "published") for name, fact in advice.facts
    ]
    if operation == "advice":
        rows += [based(f"declare: {text}", "published") for text in advice.declarations]
    if advice.status != "recommended" and advice.alternates:
        rows.append(based(f"official trains for Boot {line(base.boot or '') or '?'}: {', '.join(advice.alternates)}", "published"))
    citations = merged_citations(c for _, fact in advice.facts for c in fact.citations)
    status: Literal["ok", "partial"] = "ok" if advice.status == "recommended" else "partial"
    return OperationResult(operation, status, tuple(rows), citations=citations, labels=advice.labels)


def advisories_result(coverage: AdvisoryCoverage, basis: Basis = "estimate", native: frozenset[str] = frozenset()) -> OperationResult:
    """OSV coverage; ``basis`` is where the queried identities came from: the estimate (Maven) or a lock (Gradle, uv). ``native`` are
    those a matching native report selected."""
    rows = []
    for outcome in coverage.outcomes:
        detail = ", ".join(outcome.ids) if outcome.ids else outcome.reason or ""
        rows.append(
            based(
                f"{outcome.identity}: {outcome.status}"
                + (f" {detail}" if detail else "")
                + (" (more pages not read)" if outcome.incomplete else ""),
                "native" if outcome.identity in native else basis,
            )
        )
    citations = tuple(
        Citation("OSV", url, outcome.observed_utc or "", outcome.stale) for outcome in coverage.outcomes for url in outcome.citations
    )
    # CP2 (Fable 1): a no-match answer is evidence too, so each observed query is cited with its time even when nothing matched
    queried = dict.fromkeys((outcome.observed_utc, outcome.stale) for outcome in coverage.outcomes if outcome.observed_utc)
    citations += tuple(Citation("OSV", OSV_QUERY, when, stale) for when, stale in queried)
    status: Literal["ok", "partial"] = "ok" if coverage.complete else "partial"
    whole = bool(native) and all(outcome.identity in native for outcome in coverage.outcomes)
    rows = [based(coverage.notice(), "native" if whole else basis), *rows]
    return OperationResult("advisories", status, tuple(rows), citations=citations, labels=(), coverage=coverage.counts())


def lookup_result(identity: tuple[str, str], observed: Observed, *, allow_prerelease: bool = False) -> OperationResult:
    group, artifact = identity
    if observed.status == "not_looked_up":  # D1: an identity with no admissible origin is not looked up, never "unknown"
        return failed("lookup", f"not looked up ({observed.reason or observed.status})")
    if observed.status != "observed" or observed.body is None:
        return failed("lookup", f"publication unknown ({observed.reason or observed.status})")
    try:
        versions = parse_publication(observed.body, group, artifact)
    except EvidenceInvalid as error:
        return failed("lookup", f"publication unknown ({error.reason})")
    offered = [v for v in versions if allow_prerelease or stability(v) == "stable"]
    rows = [
        based(f"{group}:{artifact}: latest {'' if allow_prerelease else 'stable '}{offered[0] if offered else 'none listed'}", "published")
    ]
    rows += [
        based(f"version {v}" + ("" if stability(v) == "stable" else f" ({stability(v)})"), "published")
        for v in (versions if allow_prerelease else offered)
    ]
    citation = Citation("Central", f"{CENTRAL_SITE}/{group}/{artifact}", observed.observed_utc or "", observed.stale)
    return OperationResult(
        "lookup",
        "ok" if observed.current else "partial",
        tuple(rows),
        citations=(citation,),
        labels=(),
        coverage={"versions": len(versions)},
    )


def pypi_lookup_result(name: str, observed: Observed, *, allow_prerelease: bool = False) -> OperationResult:
    """PyPI's publication list for one normalized name (Plan 12.18 Task 3). A page too large or unreadable is unknown,
    never "not published"; a yanked version is listed and never the latest."""
    if observed.status == "not_looked_up":
        return failed("lookup", f"not looked up ({observed.reason or observed.status})")
    if observed.status != "observed" or observed.body is None:
        return failed("lookup", f"publication unknown ({observed.reason or observed.status})")
    try:
        summary = json.loads(observed.body)
        states = summary["versions"]
        ordered = sorted(((Version(v), v, state) for v, state in states.items()), reverse=True)
    except ValueError, KeyError, TypeError, AttributeError, InvalidVersion:
        return failed("lookup", "publication unknown (pypi_summary_malformed)")
    offered = [(parsed, v, s) for parsed, v, s in ordered if allow_prerelease or not parsed.is_prerelease]
    latest = next((v for _, v, s in offered if s == "available"), None)
    rows = [based(f"pypi:{name}: latest {'' if allow_prerelease else 'stable '}{latest or 'none listed'}", "published")]
    rows += [based(f"version {v}" + ("" if s == "available" else f" ({s})"), "published") for _, v, s in offered]
    frontier = (f"{summary.get('dropped')} version(s) outside the canonical grammar not shown",) if summary.get("dropped") else ()
    citation = Citation("PyPI", f"https://pypi.org/project/{name}/", observed.observed_utc or "", observed.stale)
    return OperationResult(
        "lookup",
        "ok" if observed.current and not frontier else "partial",
        tuple(rows),
        frontier=frontier,
        citations=(citation,),
        labels=(),
        coverage={"versions": len(ordered)},
    )


def fits(result: OperationResult, max_bytes: int) -> bool:
    """Whether `render` shows every row and every frontier line within ``max_bytes``."""
    return {*result.rows, *result.frontier} <= set(render(result, max_bytes).splitlines())


def render(result: OperationResult, max_bytes: int) -> str:
    """The result as text within ``max_bytes`` (UTF-8): whole rows only, with room reserved for "N of M shown", the
    frontier and the citations, so a cut never hides that it is a cut."""
    head = f"deps.{result.operation}: {result.status}" + (f" ({result.reason})" if result.reason else "")
    fixed = [head] + [f"label: {label}" for label in result.labels]
    if result.options:
        fixed.append("choose one of: " + ", ".join(result.options))
    tail = [f"frontier: {len(result.frontier)} stop(s)"] if result.frontier else []
    tail += [f"source: {citation.text()}" for citation in result.citations]
    if result.coverage:
        tail.append("coverage: " + ", ".join(f"{name} {count}" for name, count in result.coverage.items()))
    reserve = len(f"shown {len(result.rows)} of {len(result.rows)} rows; frontier lines shown 9999 of 9999\n".encode())

    def size(lines: list[str]) -> int:
        return sum(len(text.encode("utf-8")) + 1 for text in lines)

    budget = max_bytes - size(fixed) - size(tail) - reserve
    if budget < 0:
        return "\n".join([head, f"shown 0 of {len(result.rows)} rows (allowance too small)"])[:max_bytes]
    shown: list[str] = []
    for row in result.rows:
        if size(shown) + len(row.encode("utf-8")) + 1 > budget:
            break
        shown.append(row)
    frontier: list[str] = []
    for text in result.frontier:
        if size(shown) + size(frontier) + len(text.encode("utf-8")) + 1 > budget:
            break
        frontier.append(text)
    lines = fixed + shown + frontier
    if len(shown) < len(result.rows) or len(frontier) < len(result.frontier):
        lines.append(f"shown {len(shown)} of {len(result.rows)} rows; frontier lines shown {len(frontier)} of {len(result.frontier)}")
    return "\n".join(lines + tail)
