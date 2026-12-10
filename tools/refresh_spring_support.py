"""Refresh the Gateway's packaged Spring support snapshot, or warn that a refresh is due (#862).

Each row is re-observed from its own ``source``: the api.spring.io generations (support end, Boot lines) or the
docs.spring.io requirements page (Java range). The result must load with the product's strict loader. Any fetch or
shape error exits 2 and writes nothing. ``GITHUB_OUTPUT`` gets ``refresh=true`` when a fact changed or the snapshot
being replaced was due; the weekly workflow opens a PR only then.

Usage:
    python tools/refresh_spring_support.py              # rewrite the snapshot
    python tools/refresh_spring_support.py --check-age  # warn only; never fails

New Boot lines and Cloud trains are not added: a person adds the row.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from context_engine.dependency_evidence import UNDATED_ROW_DAYS, EvidenceInvalid, SupportRow, load_support

SNAPSHOT = Path(__file__).resolve().parents[1] / "src/optimus_gateway/dependency_sources/spring_support.json"
REFRESH_AFTER_DAYS = 21
HOSTS = frozenset({"api.spring.io", "docs.spring.io"})
MAX_BYTES = 4 * 1024 * 1024
_REQUIREMENTS = re.compile(
    r"Spring Boot (\d+\.\d+)\.\d+\S* requires (?:at least )?Java (\d+) "
    r"and is compatible (?:with versions )?up to and including Java (\d+)"
)
_NOT_PROSE = re.compile(r"(?is)<!--.*?(?:-->|$)|<(script|style)\b.*?(?:</\1\s*>|$)")
_OBSERVATION = ("observed_utc", "digest")


class RefreshError(Exception):
    """A source could not be fetched, or no longer has the expected shape."""


def due_rows(rows: tuple[SupportRow, ...], today: date) -> list[SupportRow]:
    """The 21-day check: undated rows old enough to refresh before they go stale."""
    return [row for row in rows if row.support_end is None and (today - row.observed.date()).days >= REFRESH_AFTER_DAYS]


def _require_spring(url: str) -> None:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in HOSTS:
        raise RefreshError(f"{url}: not an https spring.io source")


def fetch(url: str) -> bytes:
    _require_spring(url)
    request = urllib.request.Request(url, headers={"User-Agent": "optimus-spring-support-refresh"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            _require_spring(response.geturl())
            body = response.read(MAX_BYTES + 1)
    except OSError as error:
        raise RefreshError(f"{url}: {error}") from None
    if len(body) > MAX_BYTES:
        raise RefreshError(f"{url}: larger than {MAX_BYTES} bytes")
    return body


def render(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=2) + "\n").encode("ascii")


def _facts(row: dict[str, Any], body: bytes) -> dict[str, Any]:
    """The fields of one row that its source states."""
    scope = row["scope"]
    if row["kind"] == "boot_requirements":
        prose = _NOT_PROSE.sub(" ", body.decode("utf-8"))
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", "", prose)).split())
        stated = set(_REQUIREMENTS.findall(text))
        if len(stated) != 1 or next(iter(stated))[0] != scope["boot"]:
            # The 4.2 row cites the unversioned page. When that moves on, its versioned URL starts to exist.
            raise RefreshError(
                f"{row['source']}: no single Java statement for Boot {scope['boot']}: {sorted(stated)}. If the page moved "
                f"on, set the row's source to https://docs.spring.io/spring-boot/{scope['boot']}/system-requirements.html"
            )
        _, java_min, java_max = stated.pop()
        return {"java_min": int(java_min), "java_max": int(java_max)}
    subject = scope["train" if row["kind"] == "cloud_train" else "boot"]
    listed = json.loads(body)["_embedded"]["generations"]
    generations = {item["name"]: item for item in listed}
    if len(generations) != len(listed):
        raise ValueError("a generation is listed twice")
    generation = generations[f"{subject}.x"]
    facts: dict[str, Any] = {"support_end": date.fromisoformat(generation["ossSupportEndDate"]).isoformat()}
    if row["kind"] == "cloud_train":
        linked = generation["linkedGenerations"]["spring-boot"]
        if not isinstance(linked, list) or not linked:
            raise TypeError("linkedGenerations.spring-boot is not a list of Boot lines")
        facts["boot_generations"] = sorted(name.removesuffix(".x") for name in linked)
    return facts


def refreshed(data: bytes, fetch: Callable[[str], bytes], now: datetime) -> tuple[bytes, bool]:
    """The re-observed snapshot, and whether any fact (not just an observation time or digest) changed."""
    load_support(data)
    document = json.loads(data)
    observed = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    bodies: dict[str, bytes] = {}
    changed = False
    for row in document["rows"]:
        source = row["source"]
        if source not in bodies:
            bodies[source] = fetch(source)
        try:
            facts = _facts(row, bodies[source])
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise RefreshError(f"{source}: unexpected shape for {row['id']}: {error!r}") from None
        changed |= any(row[name] != value for name, value in facts.items() if name not in _OBSERVATION)
        row.update(facts, observed_utc=observed, digest="sha256:" + hashlib.sha256(bodies[source]).hexdigest())
    result = render(document)
    load_support(result)
    return result, changed


def _append(variable: str, line: str) -> None:
    if path := os.environ.get(variable):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")


def _warn_if_due(snapshot: Path, today: date) -> None:
    try:
        due = due_rows(load_support(snapshot.read_bytes()), today)
        if not due:
            return
        last = min(row.observed.date() for row in due) + timedelta(days=UNDATED_ROW_DAYS)
        message = (
            f"Spring support snapshot: {len(due)} undated rows are {REFRESH_AFTER_DAYS} or more days old and are current "
            f"only through {last}. Merge the 'Spring support refresh' PR, or run tools/refresh_spring_support.py."
        )
        print(f"::warning::{message}")
        _append("GITHUB_STEP_SUMMARY", message)
    except (OSError, EvidenceInvalid) as error:
        print(f"::warning::Spring support age check could not finish: {error}")


def main(argv: list[str] | None = None, *, fetch: Callable[[str], bytes] = fetch, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check-age", action="store_true", help="warn when a refresh is due; fetch and write nothing")
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    args = parser.parse_args(argv)
    now = now or datetime.now(UTC)
    if args.check_age:
        _warn_if_due(args.snapshot, now.date())
        return 0
    try:
        data = args.snapshot.read_bytes()
        due = bool(due_rows(load_support(data), now.date()))
        result, changed = refreshed(data, fetch, now)
        args.snapshot.write_bytes(result)
    except (OSError, EvidenceInvalid, RefreshError) as error:
        print(f"Spring support refresh failed, nothing written: {error}", file=sys.stderr)
        return 2
    print(f"Spring support snapshot re-observed. Facts changed: {changed}. Refresh was due: {due}.")
    _append("GITHUB_OUTPUT", f"refresh={str(changed or due).lower()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
