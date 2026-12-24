"""The release note of a Spring Boot starter (Plan 12.18 Task 8, discovery case 3): the description of the starter's own
POM on Central, read through the ordinary verified Maven route (the operator chose this source, 2026-12-22).

The description is untrusted prose. Only a trailing ``(deprecated in favor of <artifactId>)`` in the coordinate grammar is
read, and nothing else it says is repeated. The replacement is proven by its own POM at the same version; anything short
of that is ``unknown``, never "not deprecated"."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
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

MAX_STARTERS = 16  # shortcut: one advice reads at most 16 starters' POMs; raise it if a real module declares more
_PHRASE = "deprecated in favor of"
_NOTE = re.compile(r"\(deprecated in favor of ([^\s()]{1,64})\)\Z")
_ANY = "deprecat"  # any wording at all: what the closed form does not match is unknown, never silence
_OUTSIDE = "the deprecation wording is outside the closed form"


@dataclass(frozen=True)
class NoteRead:
    """One verified POM as the note reader needs it."""

    description: str | None
    unusable: bool  # a description is there but cannot be read
    sha256: str
    observed_ms: int


@dataclass(frozen=True)
class Note:
    """One starter's row with what it rests on, so all of it is kept or left out together."""

    row: str
    citations: tuple[Citation, ...] = ()
    models: tuple[tuple[str, str], ...] = ()  # each POM read for it, and its sha256

    @property
    def unknown(self) -> bool:
        return ": unknown: " in self.row


# coordinates -> each one's verified POM, or the stable reason it was not read
Reader = Callable[[list[Coordinate]], Mapping[Coordinate, NoteRead | str]]


def eligible(group: str, artifact: str) -> bool:
    return group == BOOT_GROUP and artifact.startswith("spring-boot-starter") and artifact != BOOT_PARENT


def parse_note(starter: str, description: str | None) -> tuple[str | None, str | None]:
    """``(replacement, None)``, ``(None, why it cannot be read)``, or ``(None, None)`` when the POM says nothing."""
    text = description or ""
    said = text.lower().count(_ANY)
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


def release_notes(starters: Sequence[Coordinate], read: Reader, now_ms: int) -> tuple[Note, ...]:
    """What each starter's own POM says about its deprecation, in the order given; a POM that says nothing has no note."""
    first = read(list(starters))
    named: dict[Coordinate, Coordinate] = {}
    for identity, note in first.items():
        if isinstance(note, NoteRead) and not note.unusable and not _stale(note, now_ms):
            replacement, _ = parse_note(identity.artifact, note.description)
            if replacement is not None:
                named[identity] = coordinate(BOOT_GROUP, replacement, identity.version)
    proofs = read(sorted(set(named.values()))) if named else {}
    out = []
    for identity in starters:
        note = first[identity]
        if isinstance(note, str):
            out.append(_note(identity, f"unknown: the POM was not read ({note})"))
            continue
        _, problem = parse_note(identity.artifact, note.description)
        if not note.unusable and problem is None and _ANY not in (note.description or "").lower():
            continue
        stale = _stale(note, now_ms)
        observed = format_utc(note.observed_ms)
        source = replace(central_citation(identity, observed), immutable=False, stale=stale)
        models: tuple[tuple[str, str], ...] = ((str(identity), note.sha256),)
        if stale:
            out.append(
                _note(identity, f"unknown: the POM was observed {CENTRAL_VALIDITY // timedelta(hours=1)} h ago or more", source, models)
            )
        elif note.unusable:
            out.append(_note(identity, "unknown: the POM's description cannot be read", source, models))
        elif identity not in named:
            out.append(_note(identity, f"unknown: {problem}", source, models))
        else:
            successor = named[identity]
            proof = proofs[successor]
            if isinstance(proof, str):
                said = f"unknown: the replacement's POM is not verified on Central ({proof})"
                out.append(_note(identity, said, source, models))
                continue
            models = (*models, (str(successor), proof.sha256))
            if proof.unusable:
                out.append(_note(identity, "unknown: the replacement's description cannot be read", source, models))
            elif _ANY in (proof.description or "").lower():
                out.append(_note(identity, "unknown: the replacement's own description mentions deprecation", source, models))
            else:
                said = f"{_PHRASE} {successor.artifact} (POM sha256 {note.sha256}, observed {observed}); {successor} verified on Central"
                found = _note(identity, said, source, models)
                out.append(replace(found, citations=(*found.citations, central_citation(successor, ""))))
    return tuple(out)


def _stale(note: NoteRead, now_ms: int) -> bool:
    """The approval receipt's Central limit: an older observation backs no current claim."""
    return timedelta(milliseconds=now_ms - note.observed_ms) >= CENTRAL_VALIDITY


def _note(identity: Coordinate, said: str, source: Citation | None = None, models: tuple[tuple[str, str], ...] = ()) -> Note:
    return Note(based(f"release note: {identity}: {said}", "published"), () if source is None else (source,), models)
