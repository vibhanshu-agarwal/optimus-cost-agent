"""The dependency routes' only way out (Plan 12.17 Task 2; controls E1 and K1).

Not `tool_provider_http`: that follows HTTPS redirects to any host, uses the environment's proxy and reads without a
bound. Here a destination is built only from the closed host set (`optimus_security.dependency_policy.CLOSED_HOSTS`)
intersected with the launch's configured subset, and a typed path; `http.client` never reads proxy settings and never
follows a redirect, so a 3xx is just a status. Every read gets only the time left before the attempt's deadline, and a
reply larger than its limit stops. A transport is a seam: the fixture transport (`dependency_fixture`) sits at the same
point, after destination authorization and before any socket opens.

Each attempt is reserved first (`reserve`), at the socket-start seam, so cancellation, deadlines and the send cap are
checked for every POM, sidecar, retry and OSV request. At most three attempts, each at most three seconds inside the
operation deadline; a denial or an integrity failure is never retried.
"""

from __future__ import annotations

import http.client
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from optimus_security.dependency_policy import CLOSED_HOSTS

# spring.io and docs.spring.io serve the Task 1 probe only; no route ever fetches them (design N12).
FETCH_HOSTS = CLOSED_HOSTS - {"spring.io", "docs.spring.io"}

MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_SIDECAR_BYTES = 4096
MAX_ATTEMPTS = 3
ATTEMPT_SECONDS = 3.0
_READ_CHUNK = 64 * 1024
_SHA1 = re.compile(r"[0-9a-f]{40}")
_QUERY_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_USER_AGENT = "optimus-dependency-metadata/1"


class FetchStop(Exception):
    """Why an exchange produced no usable reply. ``transient`` stops may be retried within the attempt limit."""

    def __init__(self, reason: str, *, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


@dataclass(frozen=True)
class Destination:
    """One authorized request. Construct with `destination`, never directly from caller text."""

    method: str
    host: str
    path: str
    body: bytes | None
    accept: str
    limit: int

    @property
    def url(self) -> str:
        return f"https://{self.host}{self.path}"


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes


def destination(
    *,
    method: str,
    host: str,
    path: str,
    allowed_hosts: frozenset[str],
    accept: str,
    limit: int,
    body: bytes | None = None,
    query: tuple[tuple[str, str], ...] = (),
) -> Destination:
    """A destination on a closed, configured host with a plain absolute path and an optional typed query (names and values
    from a strict token set), or `FetchStop("destination_refused")`."""
    if any(not _QUERY_TOKEN.fullmatch(part) for pair in query for part in pair):
        raise FetchStop("destination_refused")
    if method not in {"GET", "POST"} or (body is None) != (method == "GET"):
        raise FetchStop("destination_refused")
    if host not in FETCH_HOSTS or host not in allowed_hosts:
        raise FetchStop("destination_refused")
    if not path.startswith("/") or path.startswith("//") or not path.isascii() or any(c in path for c in "?#\\ \t\r\n%@"):
        raise FetchStop("destination_refused")
    if "/../" in path + "/" or "/./" in path + "/":
        raise FetchStop("destination_refused")
    if limit not in {MAX_DOCUMENT_BYTES, MAX_SIDECAR_BYTES}:
        raise FetchStop("destination_refused")
    suffix = "?" + "&".join(f"{name}={value}" for name, value in query) if query else ""
    return Destination(method=method, host=host, path=path + suffix, body=body, accept=accept, limit=limit)


class DependencyTransport(Protocol):
    def exchange(self, destination: Destination, *, deadline: float) -> Reply: ...


# A seam for the transport tests, which serve plain HTTP on loopback; production is always HTTPS on port 443.
_connection: Callable[..., http.client.HTTPConnection] = http.client.HTTPSConnection
_port = 443


class HttpsTransport:
    """Direct HTTPS to the destination's host: no proxy, no redirect, one deadline across connect, send and every read."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._context = ssl.create_default_context()

    def _left(self, deadline: float) -> float:
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise FetchStop("deadline", transient=True)
        return remaining

    def exchange(self, destination: Destination, *, deadline: float) -> Reply:
        kwargs = {"context": self._context} if _connection is http.client.HTTPSConnection else {}
        # shortcut: name resolution inside connect is not bounded by the socket timeout; the operation deadline and the
        # attempt limit still bound the work. Upgrade with a resolver deadline if a slow resolver is ever observed.
        connection = _connection(destination.host, _port, timeout=self._left(deadline), **kwargs)
        headers = {"Accept": destination.accept, "User-Agent": _USER_AGENT, "Connection": "close"}
        if destination.body is not None:
            headers["Content-Type"] = "application/json"
        try:
            connection.request(destination.method, destination.path, body=destination.body, headers=headers)
            # Kept here: `getresponse` drops `connection.sock` when the reply will close, but reads still use this socket.
            sock = connection.sock
            sock.settimeout(self._left(deadline))
            # shortcut: the TLS handshake and the reply head are bounded per receive (the socket timeout), not as one total;
            # a host that drips them stays within the attempt limit and the run deadline. Add a head deadline if observed.
            response = connection.getresponse()
            return Reply(response.status, self._read(sock, response, destination.limit, deadline))
        except FetchStop:
            raise
        except TimeoutError:
            raise FetchStop("deadline", transient=True) from None
        except (OSError, http.client.HTTPException) as error:
            raise FetchStop(f"transport_{type(error).__name__}", transient=True) from None
        finally:
            connection.close()

    def _read(self, sock: socket.socket, response: http.client.HTTPResponse, limit: int, deadline: float) -> bytes:
        declared = response.getheader("Content-Length")
        if declared is not None and (not declared.isascii() or not declared.isdigit() or int(declared) > limit):
            raise FetchStop("reply_too_large" if declared.isascii() and declared.isdigit() else "reply_framing")
        chunks: list[bytes] = []
        size = 0
        while True:
            if response.isclosed():
                break  # the declared body is complete and http.client has released the socket
            sock.settimeout(self._left(deadline))
            chunk = response.read1(_READ_CHUNK)  # what has arrived: a drip cannot hold one read past the deadline
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                raise FetchStop("reply_too_large")
            chunks.append(chunk)
        body = b"".join(chunks)
        if declared is not None and int(declared) != len(body):
            raise FetchStop("reply_incomplete", transient=True)  # a cut body is never a reply
        return body


def fetch(
    transport: DependencyTransport,
    destination: Destination,
    *,
    deadline: float,
    reserve: Callable[[], None],
    clock: Callable[[], float] = time.monotonic,
) -> Reply:
    """At most three attempts, each reserved at the socket-start seam and at most three seconds inside ``deadline``.

    ``reserve`` raises to deny (cancelled, past a deadline, over the send cap, state unavailable); that propagates and is
    never retried. A transient stop, a 429 or a 5xx is retried while attempts and time remain; the last one is returned
    (a status) or raised (a stop). Any other status is returned for the caller to interpret."""
    last: FetchStop | Reply | None = None
    for _ in range(MAX_ATTEMPTS):
        if deadline - clock() <= 0:
            break
        reserve()
        attempt_deadline = min(deadline, clock() + ATTEMPT_SECONDS)
        try:
            reply = transport.exchange(destination, deadline=attempt_deadline)
        except FetchStop as stop:
            if not stop.transient:
                raise
            last = stop
            continue
        if reply.status == 429 or reply.status >= 500:
            last = reply
            continue
        return reply
    if isinstance(last, Reply):
        return last
    raise last if last is not None else FetchStop("deadline")


def central_path(group: str, artifact: str, version: str | None, filename: str) -> str:
    """A Maven Central path from already-checked coordinate parts (`context_engine.maven_model.coordinate`)."""
    parts = [*group.split("."), artifact] + ([version] if version is not None else [])
    return "/maven2/" + "/".join(parts) + "/" + filename


def sha1_sidecar(data: bytes) -> str | None:
    """The digest a `.sha1` sidecar states, or None when it is not exactly one: its first token, 40 hex digits."""
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None
    tokens = text.split()
    if not tokens:
        return None
    digest = tokens[0].lower()
    return digest if _SHA1.fullmatch(digest) else None
