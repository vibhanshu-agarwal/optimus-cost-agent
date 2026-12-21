"""The dependency routes' only way out (Plan 12.17 Task 2; controls E1 and K1).

Not `tool_provider_http`: that follows HTTPS redirects to any host, uses the environment's proxy and reads without a
bound. Here a destination is built only from the closed host set (`optimus_security.dependency_policy.CLOSED_HOSTS`)
intersected with the launch's configured subset, and a typed path; `http.client` never reads proxy settings and never
follows a redirect, so a 3xx is just a status. Every read gets only the time left before the attempt's deadline, and a
reply larger than its limit stops. A transport is a seam: the fixture transport (`dependency_fixture`) sits at the same
point, after destination authorization and before any socket opens.

Each attempt is reserved first (`reserve`), at the socket-start seam, so cancellation, deadlines and the send cap are
checked for every POM, sidecar, retry and OSV request. At most three attempts, each at most three seconds inside the
operation deadline; a denial or an integrity failure is never retried. A Central JAR alone may ask for 32 MiB and the longer
attempt time (Plan 12.18 Task 5).
"""

from __future__ import annotations

import http.client
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from optimus_security.dependency_policy import CLOSED_HOSTS

# spring.io and docs.spring.io serve the Task 1 probe only; no route ever fetches them (design N12).
FETCH_HOSTS = CLOSED_HOSTS - {"spring.io", "docs.spring.io"}

MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_SIDECAR_BYTES = 4096
MAX_ARCHIVE_BYTES = 32 * 1024 * 1024
MAX_ATTEMPTS = 3
ATTEMPT_SECONDS = 3.0
# Plan 12.18 Task 5: a cold fetch of hibernate-core 6.6.13.Final (12 MB) took 0.47 s; this also lets the 32 MiB cap through at 27 Mbit/s
ARCHIVE_ATTEMPT_SECONDS = 10.0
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

    @property
    def attempt_seconds(self) -> float:
        return ARCHIVE_ATTEMPT_SECONDS if self.limit == MAX_ARCHIVE_BYTES else ATTEMPT_SECONDS


@dataclass(frozen=True)
class Reply:
    status: int
    body: bytes
    observed_ms: int | None = None  # a replayed reply's source time; a live reply is observed when it arrives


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
    archive = method == "GET" and host == "repo1.maven.org" and path.endswith(".jar") and not query
    if limit not in {MAX_DOCUMENT_BYTES, MAX_SIDECAR_BYTES} and not (limit == MAX_ARCHIVE_BYTES and archive):
        raise FetchStop("destination_refused")
    suffix = "?" + "&".join(f"{name}={value}" for name, value in query) if query else ""
    return Destination(method=method, host=host, path=path + suffix, body=body, accept=accept, limit=limit)


class DependencyTransport(Protocol):
    def exchange(self, destination: Destination, *, deadline: float) -> Reply: ...


_port = 443


def _resolve(host: str, timeout: float) -> list[tuple[Any, ...]]:
    """Name resolution bounded by ``timeout`` (Codex CP1 re-review 2). shortcut: a resolver that never returns keeps its
    daemon thread until the system resolver gives up; the attempt itself ends at the deadline. Upgrade to an async
    resolver if leaked resolver threads are ever observed."""
    box: dict[str, Any] = {}

    def run() -> None:
        try:
            box["infos"] = socket.getaddrinfo(host, _port, type=socket.SOCK_STREAM)
        except OSError as error:
            box["error"] = error  # re-raised on the calling thread below

    thread = threading.Thread(target=run, name="dependency-resolve", daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise TimeoutError
    if "error" in box:
        raise box["error"]
    return box["infos"]


def _connect(host: str, timeout: float) -> socket.socket:
    """The socket-start seam: resolution and every address attempt share ``timeout``. The transport tests replace it
    (and `_TLS`) to serve plain HTTP on loopback."""
    end = time.monotonic() + timeout
    infos = _resolve(host, timeout)
    failure: OSError = OSError("no address")
    for index, (family, kind, protocol, _, address) in enumerate(infos):
        left = end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        sock = socket.socket(family, kind, protocol)
        try:
            sock.settimeout(left / (len(infos) - index))  # a blackholed first address cannot starve the rest (Fable)
            sock.connect(address)
            return sock
        except OSError as error:
            sock.close()
            failure = error
    raise failure


_TLS = True


class _Watchdog:
    """Shuts the socket down at the attempt deadline, so a host that drips the handshake or the reply head cannot hold
    the attempt past it: each blocked receive then returns at once (Codex CP1 2)."""

    def __init__(self, sock: socket.socket, seconds: float) -> None:
        self._sock = sock
        self._lock = threading.Lock()
        self._done = False
        self._timer = threading.Timer(seconds, self._cut)
        self._timer.daemon = True
        self._timer.start()

    def _cut(self) -> None:
        with self._lock:
            if not self._done:
                try:
                    socket.socket.shutdown(self._sock, socket.SHUT_RDWR)  # the raw socket, under any TLS layer
                except OSError:
                    pass

    def stop(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._done = True  # the socket is closed only after this, so a late cut never reaches a reused descriptor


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
        headers = {"Accept": destination.accept, "User-Agent": _USER_AGENT, "Connection": "close"}
        if destination.body is not None:
            headers["Content-Type"] = "application/json"
        sock: socket.socket | None = None
        watchdog: _Watchdog | None = None
        connection: http.client.HTTPConnection | None = None
        try:
            sock = _connect(destination.host, self._left(deadline))
            if _TLS:
                sock = self._context.wrap_socket(sock, server_hostname=destination.host, do_handshake_on_connect=False)
            watchdog = _Watchdog(sock, self._left(deadline))
            if isinstance(sock, ssl.SSLSocket):
                sock.settimeout(self._left(deadline))
                sock.do_handshake()
            connection = http.client.HTTPSConnection(destination.host, _port, context=self._context)
            connection.sock = sock  # already connected: `request` never opens another socket
            connection.request(destination.method, destination.path, body=destination.body, headers=headers)
            sock.settimeout(self._left(deadline))
            response = connection.getresponse()  # drops `connection.sock` when the reply will close; reads still use `sock`
            return Reply(response.status, self._read(sock, response, destination.limit, deadline))
        except FetchStop:
            raise
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, TimeoutError) or self._clock() >= deadline:
                raise FetchStop("deadline", transient=True) from None  # includes the watchdog's cut
            raise FetchStop(f"transport_{type(error).__name__}", transient=True) from None
        finally:
            if watchdog is not None:
                watchdog.stop()
            if connection is not None:
                connection.close()
            if sock is not None:
                sock.close()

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
                self._left(deadline)  # the watchdog's cut also reads as an empty chunk: then it is `deadline`, not the end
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
    """At most three attempts, each reserved at the socket-start seam and given the destination's attempt time inside ``deadline``.

    ``reserve`` raises to deny (cancelled, past a deadline, over the send cap, state unavailable); that propagates and is
    never retried. A transient stop, a 429 or a 5xx is retried while attempts and time remain; the last one is returned
    (a status) or raised (a stop). Any other status is returned for the caller to interpret."""
    last: FetchStop | Reply | None = None
    for _ in range(MAX_ATTEMPTS):
        if deadline - clock() <= 0:
            break
        reserve()
        attempt_deadline = min(deadline, clock() + destination.attempt_seconds)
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
