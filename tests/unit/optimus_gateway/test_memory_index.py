"""Plan 12.10 Task 2: the context-index contract and admission, without Redis. The store's behaviour is proven on the real
dedicated Redis in tests/integration/context."""

from __future__ import annotations

import http.client
import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from optimus.config.gateway import OptimusGatewaySettings
from optimus.gateway.client import GatewayClient
from optimus.usage.capture_delivery import CaptureDelivery
from optimus_gateway import memory_index
from optimus_security import memory_index_contract as mic
from tests.unit.optimus_gateway.test_server import _config, _start_server
from tests.unit.usage.test_capture_delivery import _AckingStore, _capture, _fill

_SCOPE = "ab" * 32
_COVERAGE = json.dumps({"op": "coverage", "scope": _SCOPE}).encode()


class _Store:
    def __init__(self, *, release: threading.Event | None = None, error: Exception | None = None) -> None:
        self.release = release
        self.error = error
        self.calls = 0
        self.entered = threading.Condition()

    def dispatch(self, _body: dict[str, Any], *, deadline: float | None = None) -> dict[str, Any]:
        with self.entered:
            self.calls += 1
            self.entered.notify_all()
        self.deadline = deadline
        if self.release is not None:
            self.release.wait(30)  # every test that holds the store sets release; the bound only stops a hang
        if self.error is not None:
            raise self.error
        return {"status": "ok"}

    def wait_for_calls(self, count: int) -> bool:
        with self.entered:
            return self.entered.wait_for(lambda: self.calls >= count, 10)


class _Admissions:
    """Wraps a service's own waiting-slot semaphore and says when every slot is taken, so a test waits on that and not on
    a clock. Wrapping, not copying, keeps whatever the service did to its semaphore visible."""

    def __init__(self, slots: threading.BoundedSemaphore) -> None:
        self.slots = slots
        self.changed = threading.Condition()

    def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
        taken = self.slots.acquire(blocking, timeout)
        with self.changed:
            self.changed.notify_all()
        return taken

    def release(self) -> None:
        self.slots.release()

    def wait_until_full(self) -> bool:
        with self.changed:
            return self.changed.wait_for(lambda: self.slots._value == 0, 10)  # type: ignore[attr-defined]


def _watch_admissions(service: Any) -> _Admissions:
    service._waiting = _Admissions(service._waiting)
    return service._waiting


def _start(target: Any, count: int, threads: list[threading.Thread]) -> None:
    for _ in range(count):
        thread = threading.Thread(target=target)
        thread.start()
        threads.append(thread)  # only once started, so cleanup never joins a thread that never ran


def _saturate(store: Any, admissions: _Admissions, target: Any, threads: list[threading.Thread], *, workers: int, depth: int) -> None:
    """Both workers held in the store, then every waiting slot taken; each thread joins the caller's list as it starts, so
    a failed step is still cleaned up. The waiters start only once the holders are in the store, which is after each gave
    its waiting slot back: started together, a holder between taking its worker and freeing its slot makes the last
    waiter find the queue full, and the queue never fills (#678)."""
    _start(target, workers, threads)
    assert store.wait_for_calls(workers), "both workers were not held in the store"
    _start(target, depth, threads)
    assert admissions.wait_until_full(), "the waiting requests were not all admitted"


def _service(store: _Store, **kwargs: Any) -> memory_index.IndexService:
    return memory_index.IndexService(store, **kwargs)  # type: ignore[arg-type]


def test_two_requests_serve_and_a_full_queue_is_refused_at_once() -> None:
    release = threading.Event()
    store = _Store(release=release)
    service = _service(store)
    admissions = _watch_admissions(service)
    results: list[int] = []

    def request() -> None:  # a far deadline, so the held state cannot time out while the test looks at it
        results.append(service.handle(_COVERAGE, deadline=time.monotonic() + 30)[0])

    threads: list[threading.Thread] = []
    try:
        _saturate(store, admissions, request, threads, workers=mic.SERVING_WORKERS, depth=mic.QUEUE_DEPTH)
        assert store.calls == mic.SERVING_WORKERS
        started = time.monotonic()
        refused = service.handle(_COVERAGE, deadline=time.monotonic() + 5)
        assert refused == (503, mic.error_body("INDEX_BUSY")) and time.monotonic() - started < 1
    finally:
        release.set()
        for thread in threads:
            thread.join(10)
    assert store.calls == len(threads) and results == [200] * len(threads)


def test_a_model_request_and_an_accepted_capture_batch_pass_a_saturated_index(tmp_path: Path) -> None:
    release = threading.Event()
    store = _Store(release=release)
    service = _service(store)
    admissions = _watch_admissions(service)
    ledger = _AckingStore()
    config = replace(_config(), memory_index=service, usage_store=ledger)
    server, thread, host, port = _start_server(config=config)
    capture = _capture(tmp_path)
    _fill(capture, 2)
    client = GatewayClient(settings=OptimusGatewaySettings(gateway_url=f"http://{host}:{port}", optimus_api_key=config.shared_secret))

    def post(path: str, body: bytes) -> tuple[int, dict[str, Any], float]:
        started = time.monotonic()
        connection = http.client.HTTPConnection(host, port, timeout=20)
        connection.request("POST", path, body, {"Authorization": f"Bearer {config.shared_secret}", "Content-Type": "application/json"})
        response = connection.getresponse()
        payload = json.loads(response.read() or b"{}")
        connection.close()
        return response.status, payload, time.monotonic() - started

    held: list[threading.Thread] = []
    try:
        _saturate(store, admissions, lambda: post(mic.PATH, _COVERAGE), held, workers=mic.SERVING_WORKERS, depth=mic.QUEUE_DEPTH)
        # refused at once: a probe admitted after the held requests' product 5 s deadline would also end INDEX_BUSY, later
        status, body, seconds = post(mic.PATH, _COVERAGE)
        assert (status, body) == (503, mic.error_body("INDEX_BUSY")) and seconds < 1
        status, _reply, seconds = post("/v1/responses", json.dumps({"model": "claude-haiku", "input": "hello"}).encode())
        assert status == 200 and seconds < 2
        started = time.monotonic()
        report = CaptureDelivery(capture, client).drain_once()
        assert report.failures == [] and report.committed == capture.writer.stats().confirmed_sequence > 0
        assert ledger.batches and time.monotonic() - started < 2
        assert admissions.slots._value == 0, "the index was still saturated when the batch was accepted"
    finally:
        capture.stop()
        release.set()
        for request in held:
            request.join(10)
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_an_expired_deadline_with_a_free_worker_never_reaches_the_store() -> None:
    store = _Store()
    assert _service(store).handle(_COVERAGE, deadline=time.monotonic() - 1) == (503, mic.error_body("INDEX_TIMEOUT"))
    assert store.calls == 0


def test_a_store_given_an_expired_deadline_does_no_work_at_all() -> None:
    store = memory_index.IndexStore(object(), cursor_key=b"c" * 32)  # type: ignore[arg-type]  # any use of this client would raise
    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch({"op": "coverage", "scope": _SCOPE}, deadline=time.monotonic() - 1)
    assert refused.value.code == "INDEX_TIMEOUT"


def test_lexical_term_counts_use_the_ranking_visibility_and_kinds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_index, "time", SimpleNamespace(monotonic=lambda: 0.0))
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8", b"building": b"4"}
    redis.get.return_value = b'{"epoch": 3}'
    redis.hget.side_effect = [b"4", b"1"]
    pipe = redis.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = [[13], [12], [1]]
    redis.execute_command.return_value = [0]
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)

    reply = store.dispatch(
        {"op": "query", "mode": "lexical", "scope": _SCOPE, "epoch": 2, "kinds": ["file"], "terms": ["rare", "common"], "k": 4}
    )

    selector = f"@scope:{{{_SCOPE}}} @epoch_added:[-inf 2] @epoch_removed:[(2 +inf] @kind:{{file}}"
    expected = [selector, f"{selector} @terms:(common)", f"{selector} @terms:(rare)"]
    assert [command.args for command in pipe.execute_command.call_args_list] == [
        ("FT.SEARCH", "oidx:idx:8", query, "LIMIT", "0", "0", "DIALECT", "2", "TIMEOUT", "5000") for query in expected
    ]
    assert redis.execute_command.call_args.args[2].startswith(selector + " ")
    assert redis.execute_command.call_args.args[-2:] == ("TIMEOUT", "5000")
    assert reply["epoch"] == 2


@pytest.mark.parametrize(("floor", "reason"), [(b"3", "EPOCH_EXPIRED"), (b"1", "INDEX_STORAGE_ERROR")])
def test_lexical_inconsistent_counts_refuse_without_ranking(floor: bytes, reason: str) -> None:
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8"}
    redis.get.return_value = b'{"epoch": 3}'
    redis.hget.side_effect = [None, floor]
    redis.pipeline.return_value.__enter__.return_value.execute.return_value = [[4], [10], [1]]
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)
    request = {"op": "query", "mode": "lexical", "scope": _SCOPE, "epoch": 2, "terms": ["rare", "common"], "k": 4}

    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch(request)

    assert refused.value.code == reason
    redis.execute_command.assert_not_called()


def test_lexical_counts_stop_between_batches_after_the_request_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8"}
    redis.get.return_value = b'{"epoch": 3}'
    pipe = redis.pipeline.return_value.__enter__.return_value
    clock = SimpleNamespace(now=0.0)

    def finish_count_batch() -> list[list[int]]:
        clock.now = 2.0
        return [[1]] * pipe.execute_command.call_count

    pipe.execute.side_effect = finish_count_batch
    monkeypatch.setattr(memory_index, "time", SimpleNamespace(monotonic=lambda: clock.now))
    request = {"op": "query", "mode": "lexical", "scope": _SCOPE, "terms": [f"term{n}" for n in range(64)], "k": 4}
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)

    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch(request, deadline=1.0)

    assert refused.value.code == "INDEX_TIMEOUT"
    assert 0 < pipe.execute_command.call_count < len(request["terms"])
    assert pipe.execute.call_count == 1
    redis.execute_command.assert_not_called()


def test_lexical_ranks_compact_seeds_then_restores_only_present_wire_records(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8"}
    redis.get.return_value = b'{"epoch": 3}'
    redis.hget.return_value = b"1"
    pipe = redis.pipeline.return_value.__enter__.return_value
    pipe.execute.return_value = [[5], [2], [2]]
    scope = _SCOPE.encode()
    a, z, long, gone = [b"oidx:rec:8:" + scope + b":3:" + label for label in (b"a", b"z", b"long", b"gone")]
    clock = SimpleNamespace(now=0.25)

    def lookup(*args: Any) -> list[Any]:
        if "INKEYS" not in args:
            return [4, gone, b"9", long, b"4", z, b"4", a, b"4"]
        if args[2] == "@epoch_added:[-inf +inf]":
            clock.now = 2.5
            return [4, a, b"1", z, b"1", long, b"0.01639344262295082", gone, b"1"]
        return [3, z, [b"path", b"z.py"], long, [b"path", b"long.py"], a, [b"path", b"a.py"]]

    redis.execute_command.side_effect = lookup
    monkeypatch.setattr(memory_index, "time", SimpleNamespace(monotonic=lambda: clock.now))
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)

    request = {"op": "query", "mode": "lexical", "scope": _SCOPE, "terms": ["target", "other"], "k": 4}
    reply = store.dispatch(request, deadline=3.0)

    assert [row["path"] for row in reply["records"]] == ["a.py", "z.py", "long.py"]
    assert [row["id"] for row in reply["records"]] == ["a", "z", "long"]
    first, second, third = [row["score"] for row in reply["records"]]
    assert first == second > third > 0
    assert all("terms" not in row for row in reply["records"])
    seed, norms, final = [call.args for call in redis.execute_command.call_args_list]
    assert norms[3:9] == ("INKEYS", "4", gone, long, z, a)
    assert norms[9:13] == ("SCORER", "TFIDF.DOCNORM", "NOCONTENT", "WITHSCORES")
    assert final[3:9] == ("INKEYS", "4", gone, a, z, long)
    assert seed[-2:] == norms[-2:] == ("TIMEOUT", "2750")
    assert final[-2:] == ("TIMEOUT", "500")
    pipe.hget.assert_not_called()


@pytest.mark.parametrize(
    ("norms", "floor", "reason"),
    [
        ([1, b"other-key", b"1"], b"3", "INDEX_STORAGE_ERROR"),
        ([0], b"4", "EPOCH_EXPIRED"),
        ([1, b"seed", b"0"], b"3", "INDEX_STORAGE_ERROR"),
        ([1, b"seed", b"nan"], b"3", "INDEX_STORAGE_ERROR"),
        ([1, b"seed", b"inf"], b"3", "INDEX_STORAGE_ERROR"),
        ([1, b"seed", b"0.7"], b"3", "INDEX_STORAGE_ERROR"),
        ([1, b"seed", b"unparseable"], b"3", "INDEX_STORAGE_ERROR"),
    ],
)
def test_lexical_inconsistent_native_lengths_refuse_before_metadata(norms: list[Any], floor: bytes, reason: str) -> None:
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8"}
    redis.get.return_value = b'{"epoch": 3}'
    redis.hget.return_value = floor
    redis.pipeline.return_value.__enter__.return_value.execute.return_value = [[2], [1], [1]]
    redis.execute_command.side_effect = [[1, b"seed", b"4"], norms]
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)

    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch({"op": "query", "mode": "lexical", "scope": _SCOPE, "terms": ["target", "other"], "k": 4})

    assert refused.value.code == reason
    assert redis.execute_command.call_count == 2


def test_lexical_native_length_lookup_that_consumes_the_deadline_stops_before_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8"}
    redis.get.return_value = b'{"epoch": 3}'
    redis.pipeline.return_value.__enter__.return_value.execute.return_value = [[2], [1], [1]]
    clock = SimpleNamespace(now=0.0)

    def execute(*args: Any) -> list[Any]:
        if "INKEYS" in args:
            clock.now = 2.0
            return [1, b"seed", b"1"]
        return [1, b"seed", b"4"]

    redis.execute_command.side_effect = execute
    monkeypatch.setattr(memory_index, "time", SimpleNamespace(monotonic=lambda: clock.now))
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)

    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch({"op": "query", "mode": "lexical", "scope": _SCOPE, "terms": ["target", "other"], "k": 4}, deadline=1.0)

    assert refused.value.code == "INDEX_TIMEOUT"
    assert redis.execute_command.call_count == 2


def test_lexical_metadata_that_reaches_the_rounded_deadline_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = MagicMock()
    redis.hgetall.return_value = {b"dimensions": b"8"}
    redis.get.return_value = b'{"epoch": 3}'
    redis.pipeline.return_value.__enter__.return_value.execute.return_value = [[2], [1], [1]]
    clock = SimpleNamespace(now=0.0)

    def execute(*args: Any) -> list[Any]:
        if "INKEYS" not in args:
            return [1, b"seed", b"4"]
        if args[2] == "@epoch_added:[-inf +inf]":
            return [1, b"seed", b"1"]
        clock.now = 0.0015
        return [1, b"seed", [b"path", b"seed.py"]]

    redis.execute_command.side_effect = execute
    monkeypatch.setattr(memory_index, "time", SimpleNamespace(monotonic=lambda: clock.now))
    store = memory_index.IndexStore(redis, cursor_key=b"c" * 32)
    request = {"op": "query", "mode": "lexical", "scope": _SCOPE, "terms": ["target", "other"], "k": 1}

    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch(request, deadline=0.0015)

    assert refused.value.code == "INDEX_TIMEOUT"
    assert [call.args[-2:] for call in redis.execute_command.call_args_list] == [("TIMEOUT", "2")] * 3


def test_the_deadline_reaches_the_store() -> None:
    store = _Store()
    deadline = time.monotonic() + 5
    assert _service(store).handle(_COVERAGE, deadline=deadline)[0] == 200
    assert store.deadline == deadline


def test_a_request_past_its_deadline_is_refused_without_reaching_the_store() -> None:
    release = threading.Event()
    store = _Store(release=release)
    service = _service(store)
    holders = [
        threading.Thread(target=service.handle, args=(_COVERAGE,), kwargs={"deadline": time.monotonic() + 5})
        for _ in range(mic.SERVING_WORKERS)
    ]
    for holder in holders:
        holder.start()
    assert store.wait_for_calls(mic.SERVING_WORKERS)
    assert service.handle(_COVERAGE, deadline=time.monotonic() + 0.05) == (503, mic.error_body("INDEX_BUSY"))
    release.set()
    for holder in holders:
        holder.join(10)


def test_a_failed_startup_check_is_a_stable_refusal_and_is_tried_again() -> None:
    store = _Store()
    outcomes: list[Exception | None] = [memory_index.IndexStartupError("INDEX_REDIS_UNREACHABLE"), None]

    def verify() -> None:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    service = _service(store, verify=verify)
    assert service.handle(_COVERAGE, deadline=time.monotonic() + 1) == (503, mic.error_body("INDEX_REDIS_UNREACHABLE"))
    assert store.calls == 0
    assert service.handle(_COVERAGE, deadline=time.monotonic() + 1) == (200, {"status": "ok"})


def test_a_missing_password_serves_a_stable_refusal() -> None:
    from optimus_security.memory_index_config import EmbeddingConfig, MemoryIndexConfig

    class Keyring:
        def get_password(self, _service: str, _name: str) -> None:
            return None

    embedding = EmbeddingConfig("m", "s", "r", "MIT", 8, 16, "0" * 64)
    config = MemoryIndexConfig(
        "optimus-memory-x", "redis@sha256:" + "0" * 64, "c1", "v1", "127.0.0.1", 9, "u", "n", 64, "0" * 64, embedding
    )
    service = memory_index.build_index_service(config, keyring_backend=Keyring(), hmac_key=b"k" * 32)
    assert service.handle(_COVERAGE, deadline=time.monotonic() + 1) == (503, mic.error_body("INDEX_CREDENTIAL_MISSING"))


def test_the_endpoint_never_shows_its_password() -> None:
    endpoint = memory_index.IndexEndpoint("127.0.0.1", 1, "u", "hunter2", "r")  # pragma: allowlist secret - synthetic test fixture
    assert "hunter2" not in repr(endpoint)


@pytest.mark.parametrize("path", ["../x.py", "/abs.py", "a/../b.py", "C:/x.py", "a\\b.py", "", "a//b.py", "a/./b.py", "bad\x00.py"])
def test_a_path_cannot_leave_its_scope(path: str) -> None:
    with pytest.raises(mic.IndexRequestError):
        mic.relative_path(path)


@pytest.mark.parametrize("terms", [["ok", "a b"], ["*"], ["@scope:{x}"], ["UPPER"], [], ["a"] * (mic.MAX_TEXT_TERMS + 1), "alpha", [1]])
def test_a_lexical_query_cannot_become_query_syntax(terms: Any) -> None:
    with pytest.raises(mic.IndexRequestError):
        mic.query_terms(terms)


def test_a_non_finite_vector_is_refused() -> None:
    import struct

    with pytest.raises(mic.IndexRequestError):
        mic.decode_vector(mic.encode_vector(struct.pack("<2f", 1.0, float("nan"))), 2)
    with pytest.raises(mic.IndexRequestError):
        mic.decode_vector("not base64!!", 2)
    assert mic.decode_vector(mic.encode_vector(struct.pack("<2f", 1.0, 2.0)), 2) == struct.pack("<2f", 1.0, 2.0)


def test_an_embedding_identity_may_name_its_model_and_revision() -> None:
    """A real configured identity, which a stand-in embedder's plain name did not exercise."""
    body = {
        "op": "generation",
        "scope": _SCOPE,
        "action": "open",
        "embedding": "BAAI/bge-small-en-v1.5@aa8f8b060edb",
        "dimensions": 384,
        "schema_version": 1,
    }
    assert mic.parse_request(json.dumps(body).encode())["embedding"] == body["embedding"]
    with pytest.raises(mic.IndexRequestError):
        mic.parse_request(json.dumps({**body, "embedding": "a b"}).encode())


def test_progress_cannot_carry_a_payload() -> None:
    body = {"op": "cursor", "scope": _SCOPE, "action": "set", "token": 1, "value": {"phase": "embedding", "source": "print('x')"}}
    with pytest.raises(mic.IndexRequestError):
        mic.parse_request(json.dumps(body).encode())


@pytest.mark.parametrize("field", ["body", "content", "text", "raw", "source"])
def test_a_record_cannot_carry_a_body_field(field: str) -> None:
    record = {
        "id": "0" * 64,
        "kind": "file",
        "path": "a.py",
        "path_id": "1" * 64,
        "file_hash": "2" * 64,
        "language": "python",
        "terms": "a",
        field: "x",
    }
    body = {"op": "batch", "scope": _SCOPE, "token": 1, "epoch": 1, "records": [record]}
    with pytest.raises(mic.IndexRequestError):
        mic.parse_request(json.dumps(body).encode())
