"""Plan 12.17 Task 2, controls E1 and K1: the dependency routes' fixed-destination fetcher."""

from __future__ import annotations

import socket
import ssl
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from optimus_gateway import dependency_fetch as df
from optimus_security.dependency_policy import CLOSED_HOSTS

ALLOWED = frozenset({"repo1.maven.org", "api.osv.dev", "pypi.org"})


def _get(host: str = "repo1.maven.org", path: str = "/maven2/a/b/1/b-1.pom", limit: int = df.MAX_DOCUMENT_BYTES) -> df.Destination:
    accept = "application/json" if host == "pypi.org" else "application/xml"
    return df.destination(method="GET", host=host, path=path, allowed_hosts=ALLOWED, accept=accept, limit=limit)


@pytest.mark.parametrize(
    ("host", "path"),
    [
        ("repo1.maven.org.evil.test", "/maven2/x"),  # a lookalike of an allowed host
        ("central.sonatype.com", "/x"),  # a citation host is never a destination
        ("start.spring.io", "/x"),  # closed, but not in this launch's subset
        ("evil.test", "/x"),
        ("repo1.maven.org", "x"),
        ("repo1.maven.org", "//evil.test/x"),
        ("repo1.maven.org", "/maven2/../etc"),
        ("repo1.maven.org", "/maven2/./x"),
        ("repo1.maven.org", "/maven2/x?redirect=https://evil.test"),
        ("repo1.maven.org", "/maven2/x#f"),
        ("repo1.maven.org", "/maven2/%2e%2e/x"),
        ("repo1.maven.org", "/maven2/x@evil.test"),
        ("repo1.maven.org", "/maven2/x\\y"),
    ],
)
def test_only_a_closed_configured_host_and_a_plain_path_make_a_destination(host: str, path: str) -> None:
    with pytest.raises(df.FetchStop, match="destination_refused"):
        _get(host, path)


def test_a_destination_refuses_an_odd_limit_or_method_and_body_mismatch() -> None:
    with pytest.raises(df.FetchStop):
        _get(limit=10)
    with pytest.raises(df.FetchStop):
        df.destination(
            method="POST", host="api.osv.dev", path="/v1/querybatch", allowed_hosts=ALLOWED, accept="*/*", limit=df.MAX_DOCUMENT_BYTES
        )
    with pytest.raises(df.FetchStop):
        df.destination(
            method="PUT", host="api.osv.dev", path="/v1/x", allowed_hosts=ALLOWED, accept="*/*", limit=df.MAX_DOCUMENT_BYTES, body=b"{}"
        )


class _Script:
    """A transport that replays a script of replies or stops and records every exchange."""

    def __init__(self, *steps: df.Reply | df.FetchStop) -> None:
        self.steps = list(steps)
        self.calls = 0

    def exchange(self, destination: df.Destination, *, deadline: float) -> df.Reply:
        self.calls += 1
        step = self.steps.pop(0)
        if isinstance(step, df.FetchStop):
            raise step
        return step


def test_every_attempt_is_reserved_before_it_starts_and_a_denial_is_not_retried() -> None:
    order: list[str] = []
    transport = _Script(df.FetchStop("deadline", transient=True), df.Reply(200, b"ok"))

    class _Counting:
        def exchange(self, destination: df.Destination, *, deadline: float) -> df.Reply:
            order.append("send")
            return transport.exchange(destination, deadline=deadline)

    def reserve() -> None:
        order.append("reserve")

    assert df.fetch(_Counting(), _get(), deadline=time.monotonic() + 10, reserve=reserve).body == b"ok"
    assert order == ["reserve", "send", "reserve", "send"]

    class Denied(Exception):
        pass

    def deny() -> None:
        raise Denied

    untouched = _Script(df.Reply(200, b"never"))
    with pytest.raises(Denied):
        df.fetch(untouched, _get(), deadline=time.monotonic() + 10, reserve=deny)
    assert untouched.calls == 0


def test_transient_failures_429_and_5xx_retry_at_most_three_times() -> None:
    transport = _Script(df.Reply(503, b""), df.Reply(429, b""), df.Reply(500, b"last"))
    reply = df.fetch(transport, _get(), deadline=time.monotonic() + 10, reserve=lambda: None)
    assert (reply.status, transport.calls) == (500, 3)

    transport = _Script(*(df.FetchStop("transport_OSError", transient=True),) * 3)
    with pytest.raises(df.FetchStop, match="transport_OSError"):
        df.fetch(transport, _get(), deadline=time.monotonic() + 10, reserve=lambda: None)
    assert transport.calls == 3


def test_a_denial_status_or_an_integrity_stop_is_never_retried() -> None:
    transport = _Script(df.Reply(404, b""), df.Reply(200, b""))
    assert df.fetch(transport, _get(), deadline=time.monotonic() + 10, reserve=lambda: None).status == 404
    assert transport.calls == 1
    transport = _Script(df.FetchStop("reply_too_large"), df.Reply(200, b""))
    with pytest.raises(df.FetchStop, match="reply_too_large"):
        df.fetch(transport, _get(), deadline=time.monotonic() + 10, reserve=lambda: None)
    assert transport.calls == 1


def test_a_past_deadline_starts_nothing() -> None:
    transport = _Script(df.Reply(200, b""))
    reserved: list[int] = []
    with pytest.raises(df.FetchStop, match="deadline"):
        df.fetch(transport, _get(), deadline=time.monotonic() - 1, reserve=lambda: reserved.append(1))
    assert (transport.calls, reserved) == (0, [])


class _Handler(BaseHTTPRequestHandler):
    hits: list[tuple[str, str]] = []
    mode = "ok"
    partial_sent: threading.Event
    release: threading.Event

    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        type(self).hits.append((self.headers.get("Host", ""), self.path))
        if self.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.mode == "big":
            body = b"x" * (df.MAX_SIDECAR_BYTES + 1)
            self.send_response(200)
            self.end_headers()  # no Content-Length: the bound must hold while streaming
            self.wfile.write(body)
        elif self.mode == "short":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"cut")
        elif self.mode == "jar":
            self.send_response(200)
            self.send_header("Content-Length", str(2 * 1024 * 1024))
            self.end_headers()
            self.wfile.write(b"j" * 2 * 1024 * 1024)
        elif self.mode == "over_archive":
            self.send_response(200)
            self.send_header("Content-Length", str(df.MAX_ARCHIVE_BYTES + 1))
            self.end_headers()
        elif self.mode in {"stall_sized", "stall_unsized"}:
            self.send_response(200)
            if self.mode == "stall_sized":
                self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.write(b"cut")
            self.rfile.read(1)  # send nothing more until the client's side is shut down
        elif self.mode == "drip_head":
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"y" * 40:  # each receive returns quickly; the head never ends
                self.wfile.write(bytes([byte]))
                self.wfile.flush()
                time.sleep(0.05)
        elif self.mode in {"silent_head", "silent_chunk_size"}:
            if self.mode == "silent_chunk_size":
                self.wfile.write(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n1\r\nx\r\n")
            time.sleep(0.75)
            self.wfile.write(b"HTTP/1.1 200 OK\r\nX-Slow: y" if self.mode == "silent_head" else b"1")
            self.partial_sent.set()
            self.release.wait(5)  # stay open and send nothing, even after the client closes
        elif self.mode == "drip":
            self.send_response(200)
            self.send_header("Content-Length", "50")
            self.end_headers()
            for _ in range(50):
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.1)
        else:
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[_Handler]]:
    class Handler(_Handler):
        hits: list[tuple[str, str]] = []

    Handler.partial_sent = threading.Event()
    Handler.release = threading.Event()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    port = httpd.server_address[1]
    asked: list[str] = []

    def connect(host: str, timeout: float) -> socket.socket:
        asked.append(host)
        return socket.create_connection(("127.0.0.1", port), timeout=timeout)

    monkeypatch.setattr(df, "_connect", connect)
    monkeypatch.setattr(df, "_TLS", False)
    Handler.asked = asked  # type: ignore[attr-defined]
    try:
        yield Handler
    finally:
        Handler.release.set()
        httpd.shutdown()
        httpd.server_close()


def test_the_transport_connects_only_to_the_destination_host_and_ignores_proxy_settings(server, monkeypatch) -> None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    reply = df.HttpsTransport().exchange(_get(), deadline=time.monotonic() + 5)
    assert (reply.status, reply.body) == (200, b"ok")
    assert server.asked == ["repo1.maven.org"]


def test_a_redirect_is_a_status_and_is_never_followed(server) -> None:
    server.mode = "redirect"
    reply = df.HttpsTransport().exchange(_get(), deadline=time.monotonic() + 5)
    assert reply.status == 302
    assert len(server.hits) == 1 and server.asked == ["repo1.maven.org"]


def test_a_streamed_reply_over_its_limit_stops(server) -> None:
    server.mode = "big"
    with pytest.raises(df.FetchStop, match="reply_too_large"):
        df.HttpsTransport().exchange(_get(path="/maven2/a/b/1/b-1.pom.sha1", limit=df.MAX_SIDECAR_BYTES), deadline=time.monotonic() + 5)


def test_a_cut_body_is_never_a_reply(server) -> None:
    server.mode = "short"
    with pytest.raises(df.FetchStop) as stopped:
        df.HttpsTransport().exchange(_get(), deadline=time.monotonic() + 5)
    assert stopped.value.reason == "reply_incomplete"  # an early end before the deadline is not a deadline


@pytest.mark.parametrize("mode", ["stall_sized", "stall_unsized"])
def test_a_body_ending_at_the_deadline_is_never_a_reply(server, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """#879: an empty read at the deadline must stop, with or without a Content-Length."""
    server.mode = mode
    now = [100.0]
    deadline = now[0] + 30  # also bounds every receive if the cut does not work
    socks: list[socket.socket] = []
    chunks: list[bytes] = []
    plain, read1 = df._connect, df.http.client.HTTPResponse.read1

    def connect(host: str, timeout: float) -> socket.socket:
        socks.append(plain(host, timeout))
        return socks[-1]

    def cut_when_stalled(response: df.http.client.HTTPResponse, n: int = -1) -> bytes:
        if b"".join(chunks) == b"cut":
            socks[0].shutdown(socket.SHUT_WR)  # let the peer close while the next receive is still within budget
            chunk = read1(response, n)
            now[0] = deadline  # the read has returned EOF at the deadline
        else:
            chunk = read1(response, n)
        chunks.append(chunk)
        return chunk

    monkeypatch.setattr(df, "_connect", connect)
    monkeypatch.setattr(df.http.client.HTTPResponse, "read1", cut_when_stalled)
    with pytest.raises(df.FetchStop) as stopped:
        df.HttpsTransport(clock=lambda: now[0]).exchange(_get(), deadline=deadline)
    assert (stopped.value.reason, stopped.value.transient) == ("deadline", True)
    assert b"".join(chunks) == b"cut" and chunks[-1] == b""  # the stop came from the empty read, after part of the body


def test_a_drip_stops_at_the_deadline(server) -> None:
    server.mode = "drip"
    started = time.monotonic()
    with pytest.raises(df.FetchStop, match="deadline"):
        df.HttpsTransport().exchange(_get(), deadline=time.monotonic() + 0.6)
    assert time.monotonic() - started < 2.0


def test_a_dripped_reply_head_stops_at_the_deadline(server) -> None:
    server.mode = "drip_head"
    started = time.monotonic()
    with pytest.raises(df.FetchStop, match="deadline"):
        df.HttpsTransport().exchange(_get(), deadline=time.monotonic() + 0.6)
    assert time.monotonic() - started < 1.5  # the head alone would take about 2.8 s


@pytest.mark.parametrize("mode", ["silent_head", "silent_chunk_size"])
def test_a_partial_reply_from_a_silent_peer_ends_at_the_deadline(server, mode: str) -> None:
    server.mode = mode
    transport = df.HttpsTransport()
    started = time.monotonic()
    with pytest.raises(df.FetchStop) as stopped:
        transport.exchange(_get(), deadline=started + 1.0)
    elapsed = time.monotonic() - started

    assert server.partial_sent.is_set()
    assert (stopped.value.reason, stopped.value.transient) == ("deadline", True)
    assert elapsed < 1.5  # allows scheduling slack, but catches a fresh one-second wait after the partial reply


def test_a_partial_tls_handshake_stops_at_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = df.HttpsTransport()
    partial_sent = threading.Event()
    release = threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as listener:
        address = listener.getsockname()
        listener.settimeout(5)

        def serve_partial_handshake() -> None:
            peer, _ = listener.accept()
            with peer:
                peer.settimeout(5)
                if peer.recv(64):
                    time.sleep(0.75)
                    peer.sendall(b"\x16\x03\x03\x00\x10\x02")  # incomplete TLS handshake record
                    partial_sent.set()
                    release.wait(5)

        monkeypatch.setattr(df, "_connect", lambda host, timeout: socket.create_connection(address, timeout=timeout))
        thread = threading.Thread(target=serve_partial_handshake, daemon=True)
        thread.start()
        try:
            started = time.monotonic()
            with pytest.raises(df.FetchStop) as stopped:
                transport.exchange(_get(), deadline=started + 1.0)
            elapsed = time.monotonic() - started

            assert partial_sent.is_set()
            assert (stopped.value.reason, stopped.value.transient) == ("deadline", True)
            assert elapsed < 1.5
        finally:
            release.set()
            thread.join(6)


def test_a_verified_tls_reply_can_read_the_body_after_connection_close(
    provider_server_tls: ssl.SSLContext, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Handler(_Handler):
        hits: list[tuple[str, str]] = []

    transport = df.HttpsTransport()
    transport._context.load_verify_locations(cafile=tmp_path / "loopback.pem")
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as httpd:
        httpd.socket = provider_server_tls.wrap_socket(httpd.socket, server_side=True)
        address = httpd.server_address
        monkeypatch.setattr(df, "_connect", lambda host, timeout: socket.create_connection(address, timeout=timeout))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            # BaseHTTPRequestHandler sends an HTTP/1.0 reply, so getresponse closes the HTTPConnection before reading its body.
            reply = transport.exchange(replace(_get(), host=address[0]), deadline=time.monotonic() + 5)
            assert (reply.status, reply.body) == (200, b"ok")
        finally:
            httpd.shutdown()
            thread.join(5)


def test_central_paths_and_sidecars() -> None:
    assert df.central_path("org.springframework.boot", "spring-boot", "4.1.3", "spring-boot-4.1.3.pom") == (
        "/maven2/org/springframework/boot/spring-boot/4.1.3/spring-boot-4.1.3.pom"
    )
    assert df.central_path("g.h", "a", None, "maven-metadata.xml") == "/maven2/g/h/a/maven-metadata.xml"
    digest = "a" * 40
    assert df.sha1_sidecar(f"{digest}\n".encode()) == digest
    assert df.sha1_sidecar(f"{digest.upper()}  spring-boot.pom\n".encode()) == digest
    for bad in (b"", b"zz", b"a" * 39, b"a" * 41, "é".encode()):
        assert df.sha1_sidecar(bad) is None


@pytest.mark.parametrize("host", ["spring.io", "docs.spring.io"])
def test_a_probe_only_host_is_never_a_destination_even_when_configured(host: str) -> None:
    with pytest.raises(df.FetchStop, match="destination_refused"):
        df.destination(method="GET", host=host, path="/x", allowed_hosts=CLOSED_HOSTS, accept="*/*", limit=df.MAX_DOCUMENT_BYTES)


def test_name_resolution_and_every_address_attempt_stay_inside_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex CP1 re-review 2: a stalled resolver ends at the deadline; a refused address leaves the rest of it to the next."""
    release = threading.Event()

    def stalled(*args: object, **kwargs: object) -> list[object]:
        release.wait(5)
        raise OSError("late")

    monkeypatch.setattr(df.socket, "getaddrinfo", stalled)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        df._connect("repo1.maven.org", 0.3)
    assert time.monotonic() - started < 1.0
    release.set()
    closed = socket.create_server(("127.0.0.1", 0))
    dead = closed.getsockname()[1]
    closed.close()
    live = socket.create_server(("127.0.0.1", 0))
    port = live.getsockname()[1]
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", dead)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port)),
    ]
    monkeypatch.setattr(df.socket, "getaddrinfo", lambda *args, **kwargs: infos)
    try:
        sock = df._connect("repo1.maven.org", 8.0)  # Windows takes about 2 s to report a refused connection
        assert sock.getpeername()[1] == port
        sock.close()
    finally:
        live.close()


def test_each_address_gets_its_share_and_the_attempt_ends_with_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable: consecutive connect timeouts cannot exceed the attempt, and a blackholed first address cannot starve the next."""
    infos = [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.2", 443)),
    ]
    monkeypatch.setattr(df.socket, "getaddrinfo", lambda *args, **kwargs: infos)
    clock = [100.0]
    monkeypatch.setattr(df.time, "monotonic", lambda: clock[0])
    timeouts: list[float] = []

    class Blackhole:
        def __init__(self, *args: object) -> None:
            self._timeout = 0.0

        def settimeout(self, timeout: float) -> None:
            self._timeout = timeout

        def connect(self, address: object) -> None:
            timeouts.append(self._timeout)
            clock[0] += self._timeout  # each attempt waits out its own timeout
            raise TimeoutError

        def close(self) -> None:
            pass

    monkeypatch.setattr(df.socket, "socket", Blackhole)
    with pytest.raises(TimeoutError):
        df._connect("repo1.maven.org", 4.0)
    assert timeouts == [2.0, 2.0] and clock[0] == 104.0


# Plan 12.18 Task 5: the archive limit and its attempt time

JAR = "/maven2/a/b/1/b-1.jar"


def test_only_a_central_jar_may_ask_for_the_archive_limit() -> None:
    assert df.MAX_ARCHIVE_BYTES == 32 * 1024 * 1024
    jar = _get(path=JAR, limit=df.MAX_ARCHIVE_BYTES)
    assert jar.attempt_seconds == df.ARCHIVE_ATTEMPT_SECONDS > df.ATTEMPT_SECONDS
    assert _get().attempt_seconds == _get(limit=df.MAX_SIDECAR_BYTES).attempt_seconds == 3.0
    for host, path in (
        ("repo1.maven.org", "/maven2/a/b/1/b-1.pom"),
        ("repo1.maven.org", JAR + ".sha1"),
        ("api.osv.dev", JAR),
        ("start.spring.io", JAR),
        ("spring.io", JAR),
        ("docs.spring.io", JAR),
    ):
        with pytest.raises(df.FetchStop, match="destination_refused"):
            df.destination(method="GET", host=host, path=path, allowed_hosts=CLOSED_HOSTS, accept="*/*", limit=df.MAX_ARCHIVE_BYTES)
    for extra in ({"method": "POST", "body": b"{}"}, {"method": "GET", "query": (("a", "b"),)}):
        with pytest.raises(df.FetchStop, match="destination_refused"):
            df.destination(host="repo1.maven.org", path=JAR, allowed_hosts=ALLOWED, accept="*/*", limit=df.MAX_ARCHIVE_BYTES, **extra)  # type: ignore[arg-type]


def test_only_fixed_pypi_project_json_may_use_the_pypi_limit() -> None:
    limit = 16 * 1024 * 1024
    path = "/pypi/pydantic-core/json"
    target = _get("pypi.org", path, limit)
    assert target.attempt_seconds == 3.0
    for host, other in (
        ("repo1.maven.org", path),
        ("pypi.org", "/pypi/pydantic-core/1.0/json"),
        ("pypi.org", "/simple/pydantic-core/"),
        ("pypi.org", "/pypi/Pydantic_Core/json"),
        ("pypi.org", "/pypi/pydantic--core/json"),
    ):
        with pytest.raises(df.FetchStop, match="destination_refused"):
            _get(host, other, limit)
    for extra in ({"method": "POST", "body": b"{}"}, {"method": "GET", "query": (("a", "b"),)}):
        with pytest.raises(df.FetchStop, match="destination_refused"):
            df.destination(host="pypi.org", path=path, allowed_hosts=ALLOWED, accept="application/json", limit=limit, **extra)  # type: ignore[arg-type]


def test_each_attempt_gets_its_destinations_own_time_inside_the_deadline() -> None:
    seen: list[float] = []

    class Slow:
        def exchange(self, destination: df.Destination, *, deadline: float) -> df.Reply:
            seen.append(deadline)
            raise df.FetchStop("deadline", transient=True)

    for target in (_get(), _get("pypi.org", "/pypi/pydantic-core/json", 16 * 1024 * 1024), _get(path=JAR, limit=df.MAX_ARCHIVE_BYTES)):
        with pytest.raises(df.FetchStop):
            df.fetch(Slow(), target, deadline=1_000.0, reserve=lambda: None, clock=lambda: 0.0)
    assert seen == [3.0] * 6 + [df.ARCHIVE_ATTEMPT_SECONDS]  # the same link would not carry the JAR the next time


def test_a_jar_over_one_mebibyte_arrives_whole(server) -> None:
    server.mode = "jar"
    reply = df.HttpsTransport().exchange(_get(path=JAR, limit=df.MAX_ARCHIVE_BYTES), deadline=time.monotonic() + 10)
    assert reply.body == b"j" * 2 * 1024 * 1024


def test_a_jar_is_asked_for_again_after_a_failure_that_is_not_its_time() -> None:
    transport = _Script(df.FetchStop("transport_OSError", transient=True), df.Reply(200, b"jar"))
    target = _get(path=JAR, limit=df.MAX_ARCHIVE_BYTES)
    assert df.fetch(transport, target, deadline=time.monotonic() + 30, reserve=lambda: None).body == b"jar"


def test_a_jar_past_the_archive_limit_stops_declared_or_streamed(server, monkeypatch: pytest.MonkeyPatch) -> None:
    server.mode = "over_archive"
    with pytest.raises(df.FetchStop, match="reply_too_large"):
        df.HttpsTransport().exchange(_get(path=JAR, limit=df.MAX_ARCHIVE_BYTES), deadline=time.monotonic() + 5)
    server.mode = "big"
    monkeypatch.setattr(df, "MAX_ARCHIVE_BYTES", df.MAX_SIDECAR_BYTES)
    with pytest.raises(df.FetchStop, match="reply_too_large"):
        df.HttpsTransport().exchange(_get(path=JAR, limit=df.MAX_ARCHIVE_BYTES), deadline=time.monotonic() + 5)
