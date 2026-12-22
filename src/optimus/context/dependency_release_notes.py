"""The release note of a Spring Boot starter (Plan 12.18 Task 8, discovery case 3): the description of the starter's own
POM on Central, read through the ordinary verified Maven route (the operator chose this source, 2026-12-22).

The description is untrusted prose. Only a trailing ``(deprecated in favor of <artifactId>)`` in the coordinate grammar is
read, and nothing else it says is repeated. The replacement is proven by its own POM at the same version; anything short
of that is ``unknown``, never "not deprecated"."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta

from context_engine.dependency_evidence import (
    BOOT_GROUP,
    BOOT_PARENT,
    CENTRAL_VALIDITY,
    Citation,
    based,
    central_citation,
)
from context_engine.maven_model import Coordinate, CoordinateRejected, check_artifact, coordinate
from optimus_security.dependency_attestation import format_utc

MAX_STARTERS = 16  # shortcut: one advice reads at most 16 starters' notes; raise it if a real module declares more
_PHRASE = "deprecated in favor of"
_NOTE = re.compile(r"\(deprecated in favor of ([^\s()]{1,64})\)\Z")
_OUTSIDE = "the deprecation wording is outside the closed form"


@dataclass(frozen=True)
class NoteRead:
    """One verified POM as the note reader needs it."""

    description: str | None
    sha256: str
    observed_ms: int


# coordinates -> each one's verified POM, or the stable reason it was not read
Reader = Callable[[list[Coordinate]], Mapping[Coordinate, NoteRead | str]]


def eligible(group: str, artifact: str) -> bool:
    return group == BOOT_GROUP and artifact.startswith("spring-boot-starter") and artifact != BOOT_PARENT


def parse_note(starter: str, description: str | None) -> tuple[str | None, str | None]:
    """``(replacement, None)``, ``(None, why it cannot be read)``, or ``(None, None)`` when the POM says nothing."""
    text = description or ""
    said = text.lower().count(_PHRASE)
    if not said:
        return None, None
    found = _NOTE.search(text) if said == 1 else None
    if found is None:
        return None, _OUTSIDE
    try:
        successor = check_artifact(found.group(1))
    except CoordinateRejected:
        return None, _OUTSIDE
    if successor == starter:
        return None, "the note names the starter itself"
    return successor, None


def release_notes(starters: Iterable[str], version: str, read: Reader, now_ms: int) -> tuple[tuple[str, ...], tuple[Citation, ...]]:
    """The claim rows and their citations for these Boot starters at ``version``."""
    try:
        wanted = sorted(coordinate(BOOT_GROUP, artifact, version) for artifact in starters)
    except CoordinateRejected:
        return (), ()
    said: dict[Coordinate, str] = {}
    named: dict[Coordinate, tuple[NoteRead, Coordinate]] = {}
    citations: list[Citation] = []
    for identity, note in read(wanted).items():
        if isinstance(note, str):
            said[identity] = f"unknown: the POM was not read ({note})"
            continue
        replacement, problem = parse_note(identity.artifact, note.description)
        if replacement is None and problem is None:
            continue
        # the approval receipt's Central limit: an older observation backs no current claim
        stale = timedelta(milliseconds=now_ms - note.observed_ms) >= CENTRAL_VALIDITY
        citations.append(replace(central_citation(identity, format_utc(note.observed_ms)), immutable=False, stale=stale))
        if stale:
            said[identity] = f"unknown: the POM was observed {CENTRAL_VALIDITY // timedelta(hours=1)} h ago or more"
        elif replacement is None:
            said[identity] = f"unknown: {problem}"
        else:
            named[identity] = (note, coordinate(BOOT_GROUP, replacement, version))
    proofs = read(sorted({successor for _, successor in named.values()})) if named else {}
    for identity, (note, successor) in named.items():
        proof = proofs[successor]
        if isinstance(proof, str):
            said[identity] = f"unknown: the replacement's POM is not verified on Central ({proof})"
        elif _PHRASE in (proof.description or "").lower():
            said[identity] = "unknown: the replacement's own POM says it is deprecated too"
        else:
            said[identity] = (
                f"{_PHRASE} {successor.artifact} (POM sha256 {note.sha256}, observed {format_utc(note.observed_ms)}); "
                f"{successor} verified on Central"
            )
            citations.append(central_citation(successor, ""))
    rows = tuple(based(f"release note: {identity}: {said[identity]}", "release-note") for identity in sorted(said))
    return rows, tuple(citations)
