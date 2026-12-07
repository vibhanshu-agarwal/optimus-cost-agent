"""The test-only fixture transport for the dependency routes (Plan 12.17 Task 2; control K1).

It stands where `dependency_fetch.HttpsTransport` stands: after destination authorization, before any socket. A request
is answered only when its exact method, URL and request-body digest match a recorded exchange (the Task 1 corpus or a
labelled control); anything else stops with ``fixture_unmatched`` and nothing falls back to the network. Recorded bodies
are checked against their digests when loaded, so a damaged corpus fails at load, not as a quiet wrong answer.

Only an in-process caller can select it (`serve_gateway(dependency_transport=...)`). The Gateway entrypoint never builds
one, so an ordinary launch cannot reach this seam; launch-time selection for released runs reuses the test-profile
composition and is decided in Task 6.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from optimus_gateway.dependency_fetch import Destination, FetchStop, Reply


def _request_digest(body: bytes | None) -> str:
    return "" if body is None else hashlib.sha256(body).hexdigest()


@dataclass(frozen=True)
class FixtureTransport:
    exchanges: Mapping[tuple[str, str, str], Reply]
    label: str

    def exchange(self, destination: Destination, *, deadline: float) -> Reply:
        key = (destination.method, destination.url, _request_digest(destination.body))
        reply = self.exchanges.get(key)
        if reply is None:
            raise FetchStop("fixture_unmatched")
        if len(reply.body) > destination.limit:
            raise FetchStop("reply_too_large")
        return reply

    @classmethod
    def from_corpus(
        cls, index: Path, bodies_root: Path, *, label: str = "plan12-memory-m5a corpus", posts: Mapping[str, bytes] | None = None
    ) -> FixtureTransport:
        """GET exchanges from a `plan12-memory-m5a.corpus-index.v1` file. A POST has no recorded request identity there, so
        it is replayed only when ``posts`` names its reply digest with the request bytes it answers (the caller proves those
        bytes against the probe record's request digest, Plan 12.17 Task 6); any other POST is not replayed."""
        data = json.loads(index.read_text(encoding="utf-8"))
        if data.get("schema") != "plan12-memory-m5a.corpus-index.v1":
            raise ValueError("not a corpus index")
        posts = posts or {}
        exchanges: dict[tuple[str, str, str], Reply] = {}
        for row in data["exchanges"]:
            request = posts.get(row.get("body_sha256", "")) if row["method"] == "POST" else None
            if (row["method"] != "GET" and request is None) or row.get("body_path") is None:
                continue
            body = (bodies_root / row["body_path"]).read_bytes()
            if "hex:" + hashlib.sha256(body).hexdigest() != row["body_sha256"]:
                raise ValueError("a corpus body does not match its digest")
            observed = _epoch_ms(row["started_utc"])  # a replayed fact is as old as its capture, never fresh
            exchanges.setdefault((row["method"], row["url"], _request_digest(request)), Reply(int(row["status"]), body, observed))
        return cls(exchanges=exchanges, label=label)

    @classmethod
    def controls(cls, rows: list[tuple[str, str, bytes | None, int, bytes]], *, label: str) -> FixtureTransport:
        """Labelled control exchanges: (method, url, request body, status, reply body)."""
        return cls(exchanges={(m, u, _request_digest(b)): Reply(s, r) for m, u, b, s, r in rows}, label=label)


def _epoch_ms(value: object) -> int:
    """A capture time (``YYYY-MM-DDTHH:MM:SS.ffffffZ``) in epoch milliseconds; anything else is not a corpus row."""
    if not isinstance(value, str):
        raise ValueError("a corpus row has no capture time")
    return int(datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc).timestamp() * 1000)
