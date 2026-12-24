"""What one published JAR contains, as bounded facts (Plan 12.18 Task 5, C1).

Pure and in memory: the Gateway hands over bytes that matched Central's checksum and gets back the class inventory and the
Spring configuration property names. Nothing is extracted, loaded or run. The central directory is walked first, so an archive
with too many entries, or one whose directory is not exactly what it declares, is refused before `zipfile` builds anything.
One entry is ever expanded, the Spring configuration metadata, and only up to a fixed size.

A class is a top-level type with a digest over its own, its nested types' and its multi-release copies' entries (name, CRC-32 and
size, as the archive records them). Equal digests mean the recorded entries are equal; different ones mean something in the type
changed, never what. Names must be Java identifiers and property names a strict token form. Upstream prose (descriptions,
deprecation reasons) and default values are dropped here, so nothing free-form can reach a model.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import struct
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, get_args

MAX_ENTRIES = 50_000
MAX_METADATA_BYTES = 4 * 1024 * 1024
MAX_FACTS_BYTES = 2 * 1024 * 1024  # the host reads at most 4 MiB of reply, which carries these base64-encoded
FACTS_SCHEMA = "optimus.dependency.archive_facts/2"
SPRING_METADATA = "META-INF/spring-configuration-metadata.json"

MetadataState = Literal["read", "absent", "ambiguous", "too_large", "unreadable"]
_LEVELS = ("warning", "error")
_STORED_LEVELS = (*_LEVELS, "mixed")  # the entries of one name disagree
_IDENTIFIER = re.compile(r"(?:[^\W\d]|\$)[\w$]*")
_PROPERTY = re.compile(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*")
_MAX_PROPERTY = 200
_VERSIONED = re.compile(r"META-INF/versions/[0-9]{1,4}/")
_DIGEST = re.compile(r"[0-9a-f]{16}")
_END, _LOCATOR64, _HEADER = b"PK\x05\x06", b"PK\x06\x07", b"PK\x01\x02"


class ArchiveRejected(ValueError):
    """The bytes are outside the supported subset. ``reason`` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ArchiveFacts:
    classes: Mapping[str, Mapping[str, str]]  # package -> top-level type -> digest
    properties: Mapping[str, tuple[str, str | None] | None]  # name -> (deprecation level, replacement) or None
    metadata: MetadataState
    nested_archives: int  # JARs inside this one: their classes are not read
    unread_classes: int  # class entries outside a plain package folder (`BOOT-INF/classes/...`), or of a type stored twice
    unread_properties: int  # metadata entries whose name is not a plain property name


def _directory(data: bytes) -> None:
    """Refuse unless the central directory is exactly the one its end record declares, within the entry cap."""
    at = data.rfind(_END, max(0, len(data) - 65_557))
    if at < 0 or len(data) - at < 22:
        raise ArchiveRejected("archive_malformed")
    disk, start_disk, here, count, size, _, comment = struct.unpack("<4H2LH", data[at + 4 : at + 22])
    if count == 0xFFFF or here == 0xFFFF or size == 0xFFFFFFFF or data[max(0, at - 20) : at].startswith(_LOCATOR64):
        raise ArchiveRejected("archive_zip64")  # the entry cap is below what needs it
    if disk or start_disk or here != count or at + 22 + comment != len(data) or size > at:
        raise ArchiveRejected("archive_malformed")
    if count > MAX_ENTRIES:
        raise ArchiveRejected("archive_too_many_entries")
    position = at - size
    for _ in range(count):
        if position + 46 > at or data[position : position + 4] != _HEADER:
            raise ArchiveRejected("archive_malformed")
        position += 46 + sum(struct.unpack("<3H", data[position + 28 : position + 34]))
    if position != at:
        raise ArchiveRejected("archive_malformed")


def _type(name: str) -> tuple[str, str] | None:
    """(package, top-level type) of a class entry, or None when it sits in no plain package folder."""
    *folders, leaf = _VERSIONED.sub("", name, count=1).removesuffix(".class").split("/")
    outer = leaf.split("$", 1)[0] or leaf  # a type may itself begin with `$`
    if not all(_IDENTIFIER.fullmatch(part) for part in (*folders, leaf)):
        return None
    return ".".join(folders), outer


def project_archive(data: bytes) -> ArchiveFacts:
    """The facts of one JAR, or `ArchiveRejected`. Unusable Spring metadata is a state, never a refusal: the classes stand."""
    _directory(data)
    entries: dict[tuple[str, str], list[tuple[str, int, int]]] = {}
    nested = unread = 0
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for item in archive.infolist():
                name = item.filename
                if name.endswith((".jar", ".war")):
                    nested += 1
                if not name.endswith(".class") or name.rsplit("/", 1)[-1] in ("module-info.class", "package-info.class"):
                    continue
                found = _type(name)
                if found is None:
                    unread += 1
                    continue
                entries.setdefault(found, []).append((name, item.CRC, item.file_size))
            state, properties, skipped = _properties(archive)
    except (zipfile.BadZipFile, UnicodeDecodeError, struct.error, NotImplementedError, ValueError) as error:
        raise ArchiveRejected("archive_malformed") from error
    classes: dict[str, dict[str, str]] = {}
    for (package, name), parts in sorted(entries.items()):
        if len({entry for entry, _, _ in parts}) < len(parts):  # one name stored twice: which one a loader takes is not known
            unread += len(parts)
            continue
        text = json.dumps(sorted(parts), separators=(",", ":"))
        classes.setdefault(package, {})[name] = hashlib.sha256(text.encode("ascii")).hexdigest()[:16]
    return ArchiveFacts(classes, properties, state, nested, unread, skipped)


def _properties(archive: zipfile.ZipFile) -> tuple[MetadataState, dict[str, tuple[str, str | None] | None], int]:
    found = [item for item in archive.infolist() if item.filename == SPRING_METADATA]
    if len(found) != 1:
        return ("ambiguous" if found else "absent"), {}, 0
    item = found[0]
    if item.file_size > MAX_METADATA_BYTES:
        return "too_large", {}, 0
    if item.flag_bits & 1 or item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        return "unreadable", {}, 0
    try:
        with archive.open(item) as stream:
            body = stream.read(MAX_METADATA_BYTES + 1)  # zipfile expands no more than asked for, and checks the CRC at the end
        document = json.loads(body)
    except zipfile.BadZipFile, zlib.error, EOFError, ValueError, RecursionError, NotImplementedError, RuntimeError:
        return "unreadable", {}, 0
    rows = document.get("properties", []) if isinstance(document, dict) else None
    if not isinstance(rows, list):
        return "unreadable", {}, 0
    out: dict[str, tuple[str, str | None] | None] = {}
    skipped = 0
    for row in rows:
        name = _property(row.get("name")) if isinstance(row, dict) else None
        if name is None:
            skipped += 1
            continue
        entry = _deprecation(row)
        out[name] = entry if out.get(name, entry) == entry else ("mixed", None)
    return "read", out, skipped


def _property(value: object) -> str | None:
    return value if isinstance(value, str) and len(value) <= _MAX_PROPERTY and _PROPERTY.fullmatch(value) else None


def _deprecation(row: Mapping[str, Any]) -> tuple[str, str | None] | None:
    """The deprecation's level and replacement; Spring's default level is `warning`, and so is the old `deprecated` flag."""
    stated = row.get("deprecation")
    if not isinstance(stated, dict):
        return ("warning", None) if row.get("deprecated") is True else None
    level = stated.get("level")
    return (level if level in _LEVELS else "warning"), _property(stated.get("replacement"))


def dump_facts(facts: ArchiveFacts) -> bytes:
    """The canonical document the cache and the reply carry. Facts past the bound are refused, never cut."""
    document = {
        "schema": FACTS_SCHEMA,
        "classes": facts.classes,
        "properties": facts.properties,
        "metadata": facts.metadata,
        "nested_archives": facts.nested_archives,
        "unread_classes": facts.unread_classes,
        "unread_properties": facts.unread_properties,
    }
    data = json.dumps(document, sort_keys=True, separators=(",", ":")).encode("ascii")
    if len(data) > MAX_FACTS_BYTES:
        raise ArchiveRejected("facts_too_large")
    return data


def load_facts(data: bytes) -> ArchiveFacts:
    """Parse the document strictly; any deviation is `ArchiveRejected("facts_malformed")`."""
    try:
        document = json.loads(data.decode("ascii"))
        _check_shape(document)
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise ArchiveRejected("facts_malformed") from error
    return ArchiveFacts(
        document["classes"],
        {name: None if entry is None else (entry[0], entry[1]) for name, entry in document["properties"].items()},
        document["metadata"],
        document["nested_archives"],
        document["unread_classes"],
        document["unread_properties"],
    )


def _check_shape(document: object) -> None:
    counts = ("nested_archives", "unread_classes", "unread_properties")
    if not isinstance(document, dict) or set(document) != {"schema", "classes", "properties", "metadata", *counts}:
        raise ValueError("fields")
    if document["schema"] != FACTS_SCHEMA or document["metadata"] not in get_args(MetadataState):
        raise ValueError("schema")
    if any(type(document[name]) is not int or document[name] < 0 for name in counts):
        raise ValueError("counts")
    classes, properties = document["classes"], document["properties"]
    if not isinstance(classes, dict) or not isinstance(properties, dict):
        raise ValueError("maps")
    for package, types in classes.items():
        if package and not all(_IDENTIFIER.fullmatch(part) for part in package.split(".")):
            raise ValueError("package")
        if not isinstance(types, dict) or not types:
            raise ValueError("types")
        if any(not _IDENTIFIER.fullmatch(name) or not isinstance(d, str) or not _DIGEST.fullmatch(d) for name, d in types.items()):
            raise ValueError("type")
    for name, entry in properties.items():
        if _property(name) is None:
            raise ValueError("property")
        if entry is not None and not (
            isinstance(entry, list)
            and len(entry) == 2
            and entry[0] in _STORED_LEVELS
            and (entry[1] is None or _property(entry[1]) is not None)
        ):
            raise ValueError("deprecation")
