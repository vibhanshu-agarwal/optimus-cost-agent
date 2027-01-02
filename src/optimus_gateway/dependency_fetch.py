"""The dependency routes' only way out (Plan 12.17 Task 2; controls E1 and K1).

Not `tool_provider_http`: that follows HTTPS redirects to any host, uses the environment's proxy and reads without a
bound. Here a destination is built only from the closed host set (`optimus_security.dependency_policy.CLOSED_HOSTS`)
intersected with the launch's configured subset, and a typed path; `http.client` never reads proxy settings and never
follows a redirect, so a 3xx is just a status. Every read gets only the time left before the attempt's deadline, and a
reply larger than its limit stops. A transport is a seam: the fixture transport (`dependency_fixture`) sits at the same
point, after destination authorization and before any socket opens.

Each attempt is reserved first (`reserve`), at the socket-start seam, so cancellation, deadlines and the send cap are
checked for every POM, sidecar, retry and OSV request. At most three attempts, each at most three seconds inside the
operation deadline. A denial or an integrity failure is never retried. A Central JAR may ask for 32 MiB and the longer
attempt time (Plan 12.18 Task 5). A PyPI project JSON request may ask for 16 MiB with the standard attempt time (#878).
"""

from __future__ import annotations

import http.client
import io
import re
import socket
import ssl
import threading
import time
from collections.abc import Buffer, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from optimus_security.dependency_policy import CLOSED_HOSTS, CoordinateRejected, check_pypi_name

# spring.io and docs.spring.io serve the Task 1 probe only; no route ever fetches them (design N12).
FETCH_HOSTS = CLOSED_HOSTS - {"spring.io", "docs.spring.io"}

MAX_DOCUMENT_BYTES = 1024 * 1024
MAX_PYPI_PROJECT_BYTES = 16 * 1024 * 1024
PYPI = "pypi.org"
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
    if limit == MAX_PYPI_PROJECT_BYTES and method == "GET" and host == PYPI and accept == "application/json" and not query:
        name = path.removeprefix("/pypi/").removesuffix("/json")
        try:
            check_pypi_name(name)
        except CoordinateRejected:
            raise FetchStop("destination_refused") from None
        if path != f"/pypi/{name}/json":
            raise FetchStop("destination_refused")
    elif limit not in {MAX_DOCUMENT_BYTES, MAX_SIDECAR_BYTES} and not (limit == MAX_ARCHIVE_BYTES and archive):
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


class _DeadlineReader(io.RawIOBase):
    """Apply the remaining attempt time to each receive, including those inside a buffered readline."""

    def __init__(self, sock: socket.socket, raw: socket.SocketIO, remaining: Callable[[], float]) -> None:
        self._raw = raw
        self._sock = sock
        self._remaining = remaining

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int | None:
        self._sock.settimeout(self._remaining())
        return self._raw.readinto(buffer)

    def close(self) -> None:
        try:
            super().close()
        finally:
            self._raw.close()


class _DeadlineSocket:
    """The socket interface used by http.client for a single, already-connected request."""

    def __init__(self, sock: socket.socket, remaining: Callable[[], float]) -> None:
        self._sock = sock
        self._remaining = remaining

    def sendall(self, data: Buffer) -> None:
        self._sock.settimeout(self._remaining())
        self._sock.sendall(data)

    def makefile(self, mode: Literal["rb"]) -> io.BufferedReader:
        # SocketIO keeps the socket open if HTTPConnection hands ownership to the response.
        raw = self._sock.makefile(mode, buffering=0)
        return io.BufferedReader(_DeadlineReader(self._sock, raw, self._remaining))

    def close(self) -> None:
        self._sock.close()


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
        connection: http.client.HTTPSConnection | None = None
        response: http.client.HTTPResponse | None = None

        def remaining() -> float:
            return self._left(deadline)

        try:
            sock = _connect(destination.host, remaining())
            if _TLS:
                sock = self._context.wrap_socket(sock, server_hostname=destination.host, do_handshake_on_connect=False)
            if isinstance(sock, ssl.SSLSocket):
                # The TLS implementation already treats this timeout as a total handshake budget.
                sock.settimeout(remaining())
                sock.do_handshake()
            connection = http.client.HTTPSConnection(destination.host, _port, context=self._context)
            # http.client uses sendall, makefile and close on this preconnected socket.
            connection.sock = cast("ssl.SSLSocket", _DeadlineSocket(sock, remaining))
            connection.request(destination.method, destination.path, body=destination.body, headers=headers)
            response = connection.getresponse()
            remaining()
            body = self._read(response, destination.limit, deadline)
            remaining()
            return Reply(response.status, body)
        except (OSError, http.client.HTTPException) as error:
            if isinstance(error, TimeoutError) or self._clock() >= deadline:
                raise FetchStop("deadline", transient=True) from None
            raise FetchStop(f"transport_{type(error).__name__}", transient=True) from None
        finally:
            if response is not None:
                response.close()
            if connection is not None:
                connection.close()
            if sock is not None:
                sock.close()

    def _read(self, response: http.client.HTTPResponse, limit: int, deadline: float) -> bytes:
        declared = response.getheader("Content-Length")
        if declared is not None and (not declared.isascii() or not declared.isdigit() or int(declared) > limit):
            raise FetchStop("reply_too_large" if declared.isascii() and declared.isdigit() else "reply_framing")
        chunks: list[bytes] = []
        size = 0
        while True:
            if response.isclosed():
                break  # the declared body is complete and http.client has released the socket
            chunk = response.read1(_READ_CHUNK)
            self._left(deadline)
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
    """At most three attempts, each reserved at the socket-start seam and given the destination's attempt time inside ``deadline``.

    ``reserve`` raises to deny (cancelled, past a deadline, over the send cap, state unavailable); that propagates and is
    never retried. A transient stop (but a JAR's own time limit), a 429 or a 5xx is retried while attempts and time remain; the last one is returned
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
            if not stop.transient or stop.reason == "deadline" and destination.limit == MAX_ARCHIVE_BYTES:
                raise  # a JAR this link could not carry in its time would start again from its first byte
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
