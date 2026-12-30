"""Plan 12.10 Task 2: the context-index route over real HTTP, on the released dedicated Redis under its real ACL.

Selected with `-m requires_plan12_index_redis`, excluded from every default and profile run; see this folder's conftest for how
the resource is provisioned. Each test works in scopes of its own.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import struct
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import replace
from typing import Any

import pytest
import redis

from optimus_gateway import memory_index
from optimus_gateway.models import GatewayServiceConfig
from optimus_gateway.server import serve_gateway
from optimus_security import memory_index_contract as mic
from tests.integration.context.conftest import Provisioned

pytestmark = [pytest.mark.requires_plan12_index_redis]

_SECRET = "index-test-secret"  # pragma: allowlist secret - synthetic test fixture
_DIMENSIONS = 8
_REVISION = "a" * 64


def _h(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _vector(*leading: float) -> str:
    values = [*leading, *([0.0] * (_DIMENSIONS - len(leading)))]
    return mic.encode_vector(struct.pack(f"<{_DIMENSIONS}f", *values))


def _file(path: str, content_hash: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": _h(f"file:{path}:{content_hash}"),
        "kind": "file",
        "path": path,
        "path_id": _h(path),
        "file_hash": content_hash,
        "language": "python",
        "terms": path.replace("/", " ").replace(".", " ").lower(),
        "modified": 100,
        **extra,
    }


def _symbol(path: str, content_hash: str, symbol: str, terms: str, vector: str) -> dict[str, Any]:
    return {
        "id": _h(f"sym:{path}:{content_hash}:{symbol}"),
        "kind": "symbol",
        "path": path,
        "path_id": _h(path),
        "file_hash": content_hash,
        "language": "python",
        "symbol": symbol,
        "signature": f"def {symbol}()",
        "terms": terms,
        "start_line": 1,
        "end_line": 2,
        "vector": vector,
    }


@pytest.fixture(scope="module")
def client(provisioned: Provisioned) -> Iterator[redis.Redis]:
    connection = provisioned.connect()
    yield connection
    connection.close()


@pytest.fixture
def gateway(client: redis.Redis) -> Iterator[int]:
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    config = GatewayServiceConfig(
        bind_host="127.0.0.1",
        bind_port=0,
        shared_secret=_SECRET,
        provider="openrouter",
        provider_api_key="sk-or-test",  # pragma: allowlist secret - synthetic test fixture
        base_url="http://127.0.0.1:9/api/v1",
    )
    server = serve_gateway(config=replace(config, memory_index=memory_index.IndexService(store)), upstream_client=object())  # type: ignore[arg-type]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()
    thread.join(5)


class Rpc:
    def __init__(self, port: int) -> None:
        self.port = port
        self.scope = _h(uuid.uuid4().hex)

    def raw(self, body: bytes, *, secret: str = _SECRET) -> tuple[int, dict[str, Any]]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("POST", mic.PATH, body, {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"})
        response = connection.getresponse()
        payload = json.loads(response.read())
        connection.close()
        return response.status, payload

    def call(self, op: str, *, scope: str | None = None, **fields: Any) -> tuple[int, dict[str, Any]]:
        return self.raw(json.dumps({"op": op, "scope": scope or self.scope, **fields}).encode("utf-8"))

    def ok(self, op: str, **fields: Any) -> dict[str, Any]:
        status, body = self.call(op, **fields)
        assert status == 200, body
        return body

    def refused(self, code: str, op: str, **fields: Any) -> None:
        status, body = self.call(op, **fields)
        assert status != 200 and body == mic.error_body(code), (status, body)

    def open_line(self) -> int:
        self.ok("generation", action="open", embedding="test-embedding", dimensions=_DIMENSIONS, schema_version=1)
        return self.ok("lease", action="acquire", owner="ab" * 8, ttl_ms=30000, kind="scope")["token"]

    def publish(self, token: int, epoch: int, *, complete: bool = True, files: int = 1) -> dict[str, Any]:
        return self.ok(
            "generation",
            action="publish",
            token=token,
            epoch=epoch,
            revision=_REVISION,
            dirty=False,
            coverage={"complete": complete, "files_indexed": files, "files_total": files},
        )


@pytest.fixture
def rpc(gateway: int) -> Rpc:
    return Rpc(gateway)


def _paths(body: dict[str, Any]) -> list[str]:
    return sorted(file["path"] for file in body["files"])


def test_nothing_is_visible_until_it_is_published(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch", token=token, epoch=epoch, records=[_file("a.py", "1" * 64), _symbol("a.py", "1" * 64, "alpha", "alpha one", _vector(1))]
    )
    rpc.refused("NOT_PUBLISHED", "query", mode="lexical", terms=["alpha"], k=5)
    rpc.refused("NOT_PUBLISHED", "catalogue")
    rpc.publish(token, epoch)
    found = rpc.ok("query", mode="lexical", terms=["alpha"], k=5)
    assert [record["symbol"] for record in found["records"]] == ["alpha"]
    assert found["epoch"] == epoch and found["current"]["revision"] == _REVISION
    assert _paths(rpc.ok("catalogue")) == ["a.py"]


def test_a_reader_pinned_to_an_epoch_keeps_seeing_it_while_the_next_one_is_published(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    old = "1" * 64
    rpc.ok("batch", token=token, epoch=first, records=[_file("a.py", old), _symbol("a.py", old, "alpha", "alpha", _vector(1))])
    rpc.publish(token, first)

    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    new = "2" * 64
    rpc.ok(
        "batch",
        token=token,
        epoch=second,
        removals=[{"path_id": _h("a.py")}],
        records=[_file("a.py", new), _symbol("a.py", new, "beta", "beta", _vector(0, 1))],
    )
    # Mid-update: the published view is untouched, in both directions.
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["alpha"], k=5)["records"]] == ["alpha"]
    assert rpc.ok("query", mode="lexical", terms=["beta"], k=5)["records"] == []

    rpc.publish(token, second)
    assert rpc.ok("query", mode="lexical", terms=["alpha"], k=5)["records"] == []
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["beta"], k=5)["records"]] == ["beta"]
    # A reader who pinned the first epoch still sees it, and its file hash.
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["alpha"], k=5, epoch=first)["records"]] == ["alpha"]
    assert rpc.ok("catalogue", epoch=first)["files"][0]["file_hash"] == old
    assert rpc.ok("catalogue")["files"][0]["file_hash"] == new


def test_a_reader_cannot_name_an_epoch_that_is_still_building(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=first, records=[_symbol("a.py", "1" * 64, "alpha", "alpha", _vector(1))])
    rpc.refused("NOT_PUBLISHED", "query", mode="lexical", terms=["alpha"], k=5, epoch=first)
    rpc.publish(token, first)
    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=second, records=[_symbol("b.py", "2" * 64, "beta", "beta", _vector(0, 1))])
    rpc.refused("NOT_PUBLISHED", "query", mode="lexical", terms=["beta"], k=5, epoch=second)
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["alpha"], k=5, epoch=first)["records"]] == ["alpha"]


def test_only_the_building_epoch_can_be_written_or_published(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.refused("EPOCH_NOT_BUILDING", "batch", token=token, epoch=epoch + 1, records=[_file("a.py", "1" * 64)])
    rpc.publish(token, epoch, files=0)
    rpc.refused("EPOCH_NOT_BUILDING", "batch", token=token, epoch=epoch, records=[_file("a.py", "1" * 64)])
    rpc.refused(
        "EPOCH_NOT_BUILDING",
        "generation",
        action="publish",
        token=token,
        epoch=epoch,
        revision=_REVISION,
        dirty=False,
        coverage={"complete": True, "files_indexed": 1, "files_total": 1},
    )
    assert rpc.ok("catalogue")["files"] == []


def test_a_retirement_is_written_once_so_an_earlier_view_stays_as_it_was(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=first, records=[_symbol("a.py", "1" * 64, "alpha", "alpha", _vector(1))])
    rpc.publish(token, first)
    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=second,
        removals=[{"path_id": _h("a.py")}],
        records=[_symbol("a.py", "2" * 64, "beta", "beta", _vector(1))],
    )
    rpc.publish(token, second)
    third = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=third,
        removals=[{"path_id": _h("a.py")}],
        records=[_symbol("a.py", "3" * 64, "gamma", "gamma", _vector(1))],
    )
    assert rpc.ok("query", mode="lexical", terms=["alpha"], k=5)["records"] == []  # the old record must not return to the published view
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["beta"], k=5)["records"]] == ["beta"]


def test_after_a_prune_an_earlier_epoch_is_refused_and_never_answers_partly(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=first,
        records=[_file(f"f{n}.py", "1" * 64) for n in range(3)] + [_symbol("f0.py", "1" * 64, "alpha", "alpha", _vector(1))],
    )
    rpc.publish(token, first, files=3)
    old_page = rpc.ok("catalogue", limit=2)
    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=second, removals=[{"path_id": _h("f0.py")}], records=[_file("f0.py", "2" * 64)])
    rpc.publish(token, second, files=3)
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["alpha"], k=5, epoch=first)["records"]] == [
        "alpha"
    ]  # still readable before a prune
    cursor = None
    while True:
        cursor = rpc.ok("cleanup", token=token, action="prune", **({"cursor": cursor} if cursor else {}))["cursor"]
        if cursor is None:
            break
    rpc.refused("EPOCH_EXPIRED", "query", mode="lexical", terms=["alpha"], k=5, epoch=first)
    rpc.refused("EPOCH_EXPIRED", "catalogue", epoch=first)
    rpc.refused("EPOCH_EXPIRED", "catalogue", cursor=old_page["cursor"])
    assert len(rpc.ok("catalogue")["files"]) == 3


def test_the_catalogue_names_a_path_with_records_but_no_file_record(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch", token=token, epoch=epoch, records=[_file("whole.py", "1" * 64), _symbol("part.py", "2" * 64, "alpha", "alpha", _vector(1))]
    )
    page = rpc.ok("catalogue", epoch=epoch)
    assert _paths(page) == ["whole.py"] and page["unfinished"] == [_h("part.py")]


class _Interleaved:
    """The real client, running one action straight after a transaction's first read: the moment another request could arrive."""

    def __init__(self, client: redis.Redis, action: Any) -> None:
        self._client = client
        self._action = action

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def pipeline(self, *args: Any, **kwargs: Any) -> Any:
        pipe = self._client.pipeline(*args, **kwargs)
        real_get = pipe.get

        def get(key: str) -> Any:
            value = real_get(key)
            if self._action is not None:
                action, self._action = self._action, None
                action()
            return value

        pipe.get = get  # type: ignore[method-assign]
        return pipe


def test_a_resumer_never_replaces_a_lease_another_owner_took_meanwhile(client: redis.Redis) -> None:
    scope = _h(uuid.uuid4().hex)
    key = f"oidx:lease:{scope}"
    client.set(key, "1:" + "ab" * 8, px=30000)
    store = memory_index.IndexStore(_Interleaved(client, lambda: client.set(key, "2:" + "cd" * 8, px=30000)), cursor_key=b"c" * 32)  # type: ignore[arg-type]
    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch({"op": "lease", "scope": scope, "action": "acquire", "owner": "ab" * 8, "ttl_ms": 30000, "kind": "scope"})
    assert refused.value.code == "LEASE_HELD"
    assert client.get(key) == b"2:" + b"cd" * 8
    client.delete(key)


def test_cleanup_decides_from_what_it_read_inside_its_transaction(rpc: Rpc, client: redis.Redis) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=first, records=[_file("a.py", "1" * 64)])
    rpc.publish(token, first)
    second: list[int] = []

    def a_writer_continues() -> None:
        second.append(rpc.ok("generation", action="begin", token=token)["epoch"])
        rpc.ok("batch", token=token, epoch=second[0], records=[_symbol("b.py", "2" * 64, "beta", "beta", _vector(1))])

    store = memory_index.IndexStore(_Interleaved(client, a_writer_continues), cursor_key=b"c" * 32)  # type: ignore[arg-type]
    request = {"op": "cleanup", "scope": rpc.scope, "token": token, "action": "prune"}
    while True:
        step = store.dispatch(request)
        if step["cursor"] is None:
            break
        request["cursor"] = step["cursor"]
    rpc.publish(token, second[0])
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["beta"], k=5)["records"]] == ["beta"]


def _drop(rpc: Rpc, token: int) -> None:
    cursor = None
    while True:
        cursor = rpc.ok("cleanup", token=token, action="drop", **({"cursor": cursor} if cursor else {}))["cursor"]
        if cursor is None:
            return


def test_a_drop_during_a_read_is_a_refusal_and_not_an_empty_answer(rpc: Rpc, client: redis.Redis) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_symbol("a.py", "1" * 64, "alpha", "alpha", _vector(1))])
    rpc.publish(token, epoch)
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    real = store._query

    def query_then_drop(scope: str, body: dict[str, Any]) -> dict[str, Any]:
        result = real(scope, body)
        _drop(rpc, token)
        return result

    store._query = query_then_drop  # type: ignore[method-assign]
    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch({"op": "query", "scope": rpc.scope, "mode": "lexical", "terms": ["alpha"], "k": 5})
    assert refused.value.code == "SCOPE_UNKNOWN"


def test_a_drop_takes_the_line_out_of_service_in_its_first_step(rpc: Rpc, monkeypatch: pytest.MonkeyPatch) -> None:
    """Between a large drop's batches nothing may read a part of the line. An interrupted drop stays out of service until it is run again."""
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=epoch,
        records=[_file(f"f{n}.py", "1" * 64) for n in range(3)] + [_symbol("f0.py", "1" * 64, "alpha", "alpha", _vector(1))],
    )
    rpc.publish(token, epoch, files=3)
    monkeypatch.setattr(memory_index, "_CLEANUP_STEP", 1)
    first = rpc.ok("cleanup", token=token, action="drop")
    assert first["cursor"] is not None
    assert rpc.ok("coverage")["current"] is None
    rpc.refused("NOT_PUBLISHED", "query", mode="lexical", terms=["alpha"], k=5)
    rpc.refused("NOT_PUBLISHED", "catalogue")
    rpc.refused("NOT_PUBLISHED", "query", mode="lexical", terms=["alpha"], k=5, epoch=epoch)
    rpc.refused("SCOPE_DROPPING", "generation", action="open", embedding="test-embedding", dimensions=_DIMENSIONS, schema_version=1)
    rpc.refused("SCOPE_DROPPING", "generation", action="begin", token=token)
    rpc.refused("SCOPE_DROPPING", "batch", token=token, epoch=epoch, records=[_file("late.py", "1" * 64)])
    rpc.refused("SCOPE_DROPPING", "cleanup", token=token, action="prune")
    monkeypatch.setattr(memory_index, "_CLEANUP_STEP", 512)
    _drop(rpc, token)  # started again from the beginning, as a host recovering from an interrupted drop would
    rpc.refused("SCOPE_UNKNOWN", "coverage")
    token = rpc.open_line()
    fresh = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.publish(token, fresh, files=0)
    assert rpc.ok("query", mode="lexical", terms=["alpha"], k=5)["records"] == []
    assert rpc.ok("catalogue")["files"] == []


def test_a_catalogue_cannot_name_or_seal_an_epoch_the_line_does_not_have(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_file(f"f{n}.py", "1" * 64) for n in range(3)])
    rpc.refused("NOT_PUBLISHED", "catalogue", epoch=10**12)
    assert len(rpc.ok("catalogue", epoch=epoch)["files"]) == 3  # its writer may read what it is building
    rpc.publish(token, epoch, files=3)
    rpc.refused("NOT_PUBLISHED", "catalogue", epoch=epoch + 1000)
    rpc.refused("NOT_PUBLISHED", "catalogue", epoch=epoch + 1000, limit=1)


@pytest.mark.parametrize("op", ["open", "acquire", "renew"])
def test_a_request_that_expires_partway_changes_nothing_more(
    rpc: Rpc, client: redis.Redis, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    token = rpc.open_line()
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    other = _h(uuid.uuid4().hex)
    bodies = {
        "open": {"op": "generation", "scope": other, "action": "open", "embedding": "e", "dimensions": _DIMENSIONS, "schema_version": 1},
        "acquire": {"op": "lease", "scope": rpc.scope, "action": "acquire", "owner": "ab" * 8, "ttl_ms": 30000, "kind": "scope"},
        "renew": {
            "op": "lease",
            "scope": rpc.scope,
            "action": "renew",
            "owner": "ab" * 8,
            "ttl_ms": 30000,
            "kind": "scope",
            "token": token,
        },
    }
    calls = {"n": 0}
    real = time.monotonic

    def clock() -> float:  # past the deadline from the second look at the clock on
        calls["n"] += 1
        return real() + (0 if calls["n"] == 1 else 1000)

    held = client.get(f"oidx:lease:{rpc.scope}")
    monkeypatch.setattr(memory_index.time, "monotonic", clock)
    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch(bodies[op], deadline=real() + 5)
    monkeypatch.undo()
    assert refused.value.code == "INDEX_TIMEOUT"
    assert client.get(f"oidx:lease:{rpc.scope}") == held
    assert not client.hget(f"oidx:line:{other}", "floor")


class _CountingClient:
    """The real client, noting each command, with an action after the chosen one: the moment a command finishes past the deadline."""

    def __init__(self, client: redis.Redis, after: int, action: Any) -> None:
        self._client = client
        self._after = after
        self._action = action
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._client, name)

        def call(*args: Any, **kwargs: Any) -> Any:
            result = real(*args, **kwargs)
            self.calls.append(name)
            if len(self.calls) == self._after:
                self._action()
            return result

        return call


@pytest.mark.parametrize("after", [1, 3, 4, 5, 6, 7], ids=["field-1", "field-3", "counter", "floor", "lines", "line"])
def test_opening_a_line_starts_no_further_command_after_its_deadline(
    client: redis.Redis, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    real_time = time.monotonic
    counting = _CountingClient(client, after, lambda: monkeypatch.setattr(memory_index.time, "monotonic", lambda: real_time() + 1000))
    store = memory_index.IndexStore(counting, cursor_key=b"c" * 32)  # type: ignore[arg-type]
    store._created_indexes.add(_DIMENSIONS)
    body = {
        "op": "generation",
        "scope": _h(uuid.uuid4().hex),
        "action": "open",
        "embedding": "e",
        "dimensions": _DIMENSIONS,
        "schema_version": 1,
    }
    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch(body, deadline=real_time() + 5)
    monkeypatch.undo()
    assert refused.value.code == "INDEX_TIMEOUT"
    assert len(counting.calls) == after, counting.calls


def test_a_read_that_finishes_late_is_refused(rpc: Rpc, client: redis.Redis, monkeypatch: pytest.MonkeyPatch) -> None:
    rpc.open_line()
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    real_time = time.monotonic
    deadline = real_time() + 5
    real_op = store._op_coverage

    def late(*args: Any) -> Any:
        result = real_op(*args)
        monkeypatch.setattr(memory_index.time, "monotonic", lambda: real_time() + 1000)
        return result

    store._op_coverage = late  # type: ignore[method-assign]
    with pytest.raises(mic.IndexRequestError) as refused:
        store.dispatch({"op": "coverage", "scope": rpc.scope}, deadline=deadline)
    assert refused.value.code == "INDEX_TIMEOUT"


def test_nothing_from_before_a_drop_can_name_the_line_that_replaced_it(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=first, records=[_file(f"f{n}.py", "1" * 64) for n in range(3)])
    rpc.publish(token, first, files=3)
    old_cursor = rpc.ok("catalogue", limit=2)["cursor"]
    _drop(rpc, token)
    token = rpc.open_line()
    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    assert second > first
    rpc.ok("batch", token=token, epoch=second, records=[_file("new.py", "2" * 64)])
    rpc.publish(token, second)
    rpc.refused("EPOCH_EXPIRED", "catalogue", cursor=old_cursor)
    rpc.refused("EPOCH_EXPIRED", "catalogue", epoch=first)
    rpc.refused("EPOCH_EXPIRED", "query", mode="lexical", terms=["new"], k=5, epoch=first)
    assert _paths(rpc.ok("catalogue")) == ["new.py"]


def test_a_read_whose_only_step_outlasts_its_deadline_is_refused(rpc: Rpc, client: redis.Redis) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_file("only.py", "1" * 64)])
    rpc.publish(token, epoch)
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    real = store._live_file

    def slow(*args: Any) -> Any:
        time.sleep(0.2)
        return real(*args)

    store._live_file = slow  # type: ignore[method-assign]
    body = json.dumps({"op": "catalogue", "scope": rpc.scope}).encode()
    assert memory_index.IndexService(store).handle(body, deadline=time.monotonic() + 0.1) == (503, mic.error_body("INDEX_TIMEOUT"))


def test_a_batch_that_outlasts_its_deadline_writes_nothing(rpc: Rpc, client: redis.Redis) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    real = store._mapping

    def slow(*args: Any) -> Any:
        time.sleep(0.2)
        return real(*args)

    store._mapping = slow  # type: ignore[method-assign]
    body = json.dumps({"op": "batch", "scope": rpc.scope, "token": token, "epoch": epoch, "records": [_file("late.py", "1" * 64)]}).encode()
    assert memory_index.IndexService(store).handle(body, deadline=time.monotonic() + 0.1) == (503, mic.error_body("INDEX_TIMEOUT"))
    assert rpc.ok("catalogue", epoch=epoch)["files"] == []


def test_a_slow_startup_check_counts_against_the_deadline(rpc: Rpc, client: redis.Redis) -> None:
    rpc.open_line()
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    service = memory_index.IndexService(store, verify=lambda: time.sleep(0.2))
    body = json.dumps({"op": "coverage", "scope": rpc.scope}).encode()
    assert service.handle(body, deadline=time.monotonic() + 0.1) == (503, mic.error_body("INDEX_TIMEOUT"))


def test_a_slow_catalogue_stops_at_its_deadline(rpc: Rpc, client: redis.Redis) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_file(f"f{n}.py", "1" * 64) for n in range(5)])
    rpc.publish(token, epoch, files=5)
    store = memory_index.IndexStore(client, cursor_key=b"c" * 32)
    real = store._live_file
    looked_at: list[str] = []

    def slow(*args: Any) -> Any:
        looked_at.append(args[1])
        time.sleep(0.05)
        return real(*args)

    store._live_file = slow  # type: ignore[method-assign]
    body = json.dumps({"op": "catalogue", "scope": rpc.scope}).encode()
    assert memory_index.IndexService(store).handle(body, deadline=time.monotonic() + 0.12) == (503, mic.error_body("INDEX_TIMEOUT"))
    assert len(looked_at) < 5, "it should stop as soon as the time is up, not finish the page first"


def test_a_deleted_file_leaves_the_published_view(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=first, records=[_file("a.py", "1" * 64), _file("b.py", "2" * 64)])
    rpc.publish(token, first, files=2)
    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=second, records=[], removals=[{"path_id": _h("a.py")}])
    rpc.publish(token, second)
    assert _paths(rpc.ok("catalogue")) == ["b.py"]


def test_dense_search_finds_the_nearest_vector_and_pins_its_epoch(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=epoch,
        records=[
            _symbol("a.py", "1" * 64, "near", "near", _vector(1, 0)),
            _symbol("b.py", "2" * 64, "far", "far", _vector(0, 1)),
        ],
    )
    rpc.publish(token, epoch)
    records = rpc.ok("query", mode="dense", vector=_vector(1, 0.1), k=2)["records"]
    assert [record["symbol"] for record in records] == ["near", "far"]
    assert records[0]["score"] > records[1]["score"]


def test_symbol_and_path_lookups_are_exact(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    content = "1" * 64
    rpc.ok(
        "batch",
        token=token,
        epoch=epoch,
        records=[
            _file("pkg/a.py", content),
            _symbol("pkg/a.py", content, "Foo.bar", "foo bar", _vector(1)),
            _symbol("pkg/a.py", content, "Foo.baz", "foo baz", _vector(1)),
        ],
    )
    rpc.publish(token, epoch)
    assert [r["symbol"] for r in rpc.ok("query", mode="symbol", symbol="Foo.bar", k=5)["records"]] == ["Foo.bar"]
    assert len(rpc.ok("query", mode="path", path_id=_h("pkg/a.py"), k=5, kinds=["symbol"])["records"]) == 2


def test_a_replayed_batch_changes_nothing(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    batch = [_file("a.py", "1" * 64), _symbol("a.py", "1" * 64, "alpha", "alpha", _vector(1))]
    rpc.ok("batch", token=token, epoch=epoch, records=batch)
    rpc.ok("batch", token=token, epoch=epoch, records=batch)
    rpc.publish(token, epoch)
    assert len(rpc.ok("query", mode="lexical", terms=["alpha"], k=5)["records"]) == 1


def test_a_resuming_writer_continues_its_building_epoch(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    assert rpc.ok("generation", action="begin", token=token)["epoch"] == epoch


def test_a_fenced_out_writer_can_change_nothing(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    resumed = rpc.ok("lease", action="acquire", owner="ab" * 8, ttl_ms=30000, kind="scope")["token"]
    assert resumed > token
    rpc.refused("LEASE_LOST", "batch", token=token, epoch=epoch, records=[_file("a.py", "1" * 64)])
    rpc.refused(
        "LEASE_LOST",
        "generation",
        action="publish",
        token=token,
        epoch=epoch,
        revision=_REVISION,
        dirty=False,
        coverage={"complete": False, "files_indexed": 0, "files_total": 0},
    )
    rpc.refused("LEASE_LOST", "cursor", action="set", token=token, value={"phase": "embedding"})
    rpc.ok("batch", token=resumed, epoch=epoch, records=[_file("a.py", "1" * 64)])


def test_another_owner_cannot_take_a_held_lease(rpc: Rpc) -> None:
    rpc.open_line()
    rpc.refused("LEASE_HELD", "lease", action="acquire", owner="cd" * 8, ttl_ms=30000, kind="scope")


def test_competing_writers_leave_one_winner(rpc: Rpc) -> None:
    rpc.ok("generation", action="open", embedding="test-embedding", dimensions=_DIMENSIONS, schema_version=1)
    outcomes: list[int] = []

    def compete(owner: str) -> None:
        outcomes.append(rpc.call("lease", action="acquire", owner=owner, ttl_ms=30000, kind="scope")[0])

    threads = [threading.Thread(target=compete, args=(f"{n:016x}",)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert sorted(outcomes) == [200, 409, 409, 409, 409, 409]


def test_a_cursor_cannot_change_scope(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_file(f"f{n}.py", "1" * 64) for n in range(5)])
    rpc.publish(token, epoch, files=5)
    page = rpc.ok("catalogue", limit=2)
    assert page["cursor"] is not None
    other = Rpc(rpc.port)
    other.open_line()
    other.refused("CURSOR_INVALID", "catalogue", cursor=page["cursor"])
    rpc.refused("CURSOR_INVALID", "catalogue", cursor=page["cursor"] + "0")


def test_paging_covers_every_file_exactly_once(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_file(f"f{n}.py", "1" * 64) for n in range(7)])
    rpc.publish(token, epoch, files=7)
    seen: list[str] = []
    cursor = None
    while True:
        page = rpc.ok("catalogue", limit=3, **({"cursor": cursor} if cursor else {}))
        seen += _paths(page)
        cursor = page["cursor"]
        if cursor is None:
            break
    assert sorted(seen) == sorted(f"f{n}.py" for n in range(7))


def test_a_scope_with_the_same_key_can_read_another_scope_only_by_naming_it(rpc: Rpc) -> None:
    """The stated residual: the Gateway authenticates the shared key, not the workspace. Scopes never leak by accident, but
    a host holding the key that asserts another scope reads it, which is why the trusted host binds scope."""
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=epoch, records=[_symbol("a.py", "1" * 64, "secretish", "secretish", _vector(1))])
    rpc.publish(token, epoch)
    other = Rpc(rpc.port)
    other_token = other.open_line()
    other_epoch = other.ok("generation", action="begin", token=other_token)["epoch"]
    other.publish(other_token, other_epoch, files=0)
    assert other.ok("query", mode="lexical", terms=["secretish"], k=5, epoch=other_epoch)["records"] == []
    assert len(other.ok("query", scope=rpc.scope, mode="lexical", terms=["secretish"], k=5)["records"]) == 1


def test_prune_keeps_the_published_view_and_drop_removes_the_scope(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok("batch", token=token, epoch=first, records=[_file("a.py", "1" * 64), _symbol("a.py", "1" * 64, "alpha", "alpha", _vector(1))])
    rpc.publish(token, first)
    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=second,
        removals=[{"path_id": _h("a.py")}],
        records=[_file("a.py", "2" * 64), _symbol("a.py", "2" * 64, "beta", "beta", _vector(1))],
    )
    rpc.publish(token, second)

    def run(action: str) -> int:
        removed, cursor = 0, None
        while True:
            step = rpc.ok("cleanup", token=token, action=action, **({"cursor": cursor} if cursor else {}))
            removed += step["removed"]
            cursor = step["cursor"]
            if cursor is None:
                return removed

    assert run("prune") == 2
    assert [r["symbol"] for r in rpc.ok("query", mode="lexical", terms=["beta"], k=5)["records"]] == ["beta"]
    assert run("drop") == 2
    rpc.refused("SCOPE_UNKNOWN", "coverage")


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"not json", "REQUEST_INVALID"),
        (b"{}", "REQUEST_INVALID"),
        (json.dumps({"op": "flushall", "scope": "0" * 64}).encode(), "REQUEST_INVALID"),
        (json.dumps({"op": "coverage", "scope": "NOT-HEX"}).encode(), "REQUEST_INVALID"),
        (json.dumps({"op": "coverage", "scope": "0" * 64, "extra": 1}).encode(), "REQUEST_INVALID"),
    ],
    ids=["not-json", "no-op", "unknown-op", "bad-scope", "unknown-field"],
)
def test_malformed_requests_are_refused_with_a_stable_code(rpc: Rpc, body: bytes, code: str) -> None:
    assert rpc.raw(body) == (400, mic.error_body(code))


def test_the_key_is_checked_before_anything_else(rpc: Rpc) -> None:
    assert rpc.raw(b"not json", secret="wrong") == (
        401,
        mic.error_body("UNAUTHORIZED"),
    )  # pragma: allowlist secret - synthetic test fixture


def test_a_source_body_field_is_refused(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.refused("REQUEST_INVALID", "batch", token=token, epoch=epoch, records=[{**_file("a.py", "1" * 64), "body": "print('source')"}])


def test_a_wrong_length_vector_refuses_the_whole_batch(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    bad = _symbol("a.py", "1" * 64, "alpha", "alpha", mic.encode_vector(b"\0" * 12))
    rpc.refused("VECTOR_DIMENSIONS_INVALID", "batch", token=token, epoch=epoch, records=[_file("b.py", "2" * 64), bad])
    rpc.publish(token, epoch, files=0)
    assert rpc.ok("catalogue")["files"] == []


def test_a_scope_cannot_change_its_embedding(rpc: Rpc) -> None:
    rpc.open_line()
    rpc.refused("SCOPE_CONFIGURATION_MISMATCH", "generation", action="open", embedding="another", dimensions=_DIMENSIONS, schema_version=1)


def test_a_batch_or_a_body_over_the_limit_is_refused(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    too_many = [_file(f"f{n}.py", "1" * 64) for n in range(mic.MAX_RECORDS + 1)]
    rpc.refused("BATCH_TOO_LARGE", "batch", token=token, epoch=epoch, records=too_many)
    connection = http.client.HTTPConnection("127.0.0.1", rpc.port, timeout=10)
    connection.putrequest("POST", mic.PATH)
    connection.putheader("Authorization", f"Bearer {_SECRET}")
    connection.putheader("Content-Length", str(mic.MAX_REQUEST_BYTES + 1))
    connection.endheaders()  # refused on the length alone, before any body byte
    response = connection.getresponse()
    assert (response.status, json.loads(response.read())) == (413, mic.error_body("REQUEST_TOO_LARGE"))
    connection.close()


def test_a_different_resource_is_refused_at_startup(client: redis.Redis) -> None:
    client.delete("oidx:resource")
    memory_index.verify_resource(client, "first")
    memory_index.verify_resource(client, "first")
    with pytest.raises(memory_index.IndexStartupError) as raised:
        memory_index.verify_resource(client, "another")
    assert raised.value.code == "INDEX_REDIS_RESOURCE_MISMATCH"
    client.delete("oidx:resource")


def test_lexical_top_k_does_not_change_when_another_project_publishes(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rare = "projectcobalt"
    common = "projectzircon"
    records = [
        _file("rare.py", "1" * 64, terms=rare),
        _file("common.py", "1" * 64, terms=common),
        *[_file(f"common{n}.py", "1" * 64, terms=common) for n in range(10)],
    ]
    rpc.ok("batch", token=token, epoch=epoch, records=records)
    rpc.publish(token, epoch, files=len(records))
    query = {"mode": "lexical", "terms": [rare, common], "k": 2, "epoch": epoch}
    before = rpc.ok("query", **query)["records"]
    assert before[0]["path"] == "rare.py"

    other = Rpc(rpc.port)
    other_token = other.open_line()
    other_epoch = other.ok("generation", action="begin", token=other_token)["epoch"]
    records = [
        _file("rare.py", "2" * 64, terms=rare),
        *[_file(f"other{n}.py", "2" * 64, terms=rare) for n in range(127)],
    ]
    other.ok("batch", token=other_token, epoch=other_epoch, records=records)
    other.publish(other_token, other_epoch, files=len(records))
    own = other.ok("query", mode="path", path_id=_h("rare.py"), k=1)["records"]
    assert [row["file_hash"] for row in own] == ["2" * 64]
    assert rpc.ok("query", **query)["records"] == before


def test_lexical_ranking_survives_pruning_retired_records(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rare = "prunecobalt"
    common = "prunezircon"
    kept = [
        _file("rare.py", "1" * 64, terms=rare),
        *[_file(f"common{n}.py", "1" * 64, terms=common) for n in range(10)],
    ]
    replaced = [f"changed{n}.py" for n in range(128)]
    rpc.ok("batch", token=token, epoch=first, records=[*kept, *[_file(path, "1" * 64, terms=rare) for path in replaced]])
    rpc.publish(token, first, files=len(kept) + len(replaced))

    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    rpc.ok(
        "batch",
        token=token,
        epoch=second,
        records=[_file(path, "2" * 64, terms="neutral") for path in replaced],
        removals=[{"path_id": _h(path), "keep_hash": "2" * 64} for path in replaced],
    )
    rpc.publish(token, second, files=len(kept) + len(replaced))
    query = {"mode": "lexical", "terms": [rare, common], "k": 2, "epoch": second}
    before = rpc.ok("query", **query)["records"]

    removed, cursor = 0, None
    while True:
        step = rpc.ok("cleanup", token=token, action="prune", **({"cursor": cursor} if cursor else {}))
        removed += step["removed"]
        cursor = step["cursor"]
        assert rpc.ok("query", **query)["records"] == before
        if cursor is None:
            break
    assert removed == len(replaced)
    assert before[0]["path"] == "rare.py"


def test_lexical_ties_and_duplicates_keep_the_same_bounded_prefix(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    term = "equalresults"
    records = [_file(f"tie{n}.py", "1" * 64, terms=term) for n in range(25)]
    rpc.ok("batch", token=token, epoch=epoch, records=records)
    rpc.publish(token, epoch, files=len(records))

    top = rpc.ok("query", mode="lexical", terms=[term], k=3)["records"]
    more = rpc.ok("query", mode="lexical", terms=[term], k=15)["records"]
    widest = rpc.ok("query", mode="lexical", terms=[term, *[f"absent{n}" for n in range(62)], term], k=3)["records"]

    assert len(top) == 3
    assert len(more) == 15
    assert top == more[:3] == widest
    assert rpc.ok("query", mode="lexical", terms=["missing"], k=3)["records"] == []


def test_single_term_finds_the_short_match_beyond_the_multi_term_candidate_pool(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    term = "commoncutoff"
    long_terms = " ".join([term, *[f"distractor{n}" for n in range(20)]])
    count = 2_080
    for start in range(0, count, mic.MAX_RECORDS):
        records = [_file(f"large{n}.py", "1" * 64, terms=long_terms) for n in range(start, min(start + mic.MAX_RECORDS, count))]
        rpc.ok("batch", token=token, epoch=epoch, records=records)
    rpc.ok("batch", token=token, epoch=epoch, records=[_file("focused.py", "1" * 64, terms=term.upper())])
    rpc.publish(token, epoch, files=count + 1)

    one = rpc.ok("query", mode="lexical", terms=[term], k=1)["records"]
    greatest = rpc.ok("query", mode="lexical", terms=[term], k=mic.MAX_QUERY_RESULTS)["records"]
    assert [row["path"] for row in one] == ["focused.py"]
    assert 0 < greatest[1]["score"] < one[0]["score"]
    assert greatest[:1] == one


def test_lexical_dismax_rewards_overlap_as_well_as_rare_terms(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    rare, common = "overlapcobalt", "overlapzircon"
    records = [
        _file("single.py", "1" * 64, terms=rare),
        _file("both.py", "1" * 64, terms=f"{rare} {common}"),
        *[_file(f"common{n}.py", "1" * 64, terms=common) for n in range(10)],
    ]
    rpc.ok("batch", token=token, epoch=epoch, records=records)
    rpc.publish(token, epoch, files=len(records))

    results = rpc.ok("query", mode="lexical", terms=[common, rare], k=3)["records"]
    assert [row["path"] for row in results[:2]] == ["both.py", "single.py"]
    assert results[0]["score"] > results[1]["score"] > results[2]["score"]


def test_lexical_length_normalization_rewards_focused_matches(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    terms = ["focuscobalt", "focuszircon"]
    extras = [f"distraction{n}" for n in range(100)]
    records = [
        _file("long.py", "1" * 64, terms=" ".join(terms + extras)),
        _file("focused.py", "1" * 64, terms="FocusCobalt, focusZircon!"),
    ]
    rpc.ok("batch", token=token, epoch=epoch, records=records)
    rpc.publish(token, epoch, files=len(records))

    result = rpc.ok("query", mode="lexical", terms=terms, k=2)["records"]
    assert [row["path"] for row in result] == ["focused.py", "long.py"]
    assert result[0]["score"] > result[1]["score"] > 0
    assert all("terms" not in row for row in result)


def test_lexical_accepts_64_distinct_present_terms(rpc: Rpc) -> None:
    token = rpc.open_line()
    epoch = rpc.ok("generation", action="begin", token=token)["epoch"]
    terms = [f"widelexical{n:02}" for n in range(64)]
    records = [
        *[_file(f"term{n}.py", "1" * 64, terms=term) for n, term in enumerate(terms)],
        _file("all.py", "1" * 64, terms=" ".join(terms)),
    ]
    rpc.ok("batch", token=token, epoch=epoch, records=records)
    rpc.publish(token, epoch, files=len(records))

    result = rpc.ok("query", mode="lexical", terms=terms, k=2)["records"]
    reversed_query = rpc.ok("query", mode="lexical", terms=terms[::-1], k=2)["records"]
    assert result[0]["path"] == "all.py"
    assert result == reversed_query
    assert len(result) == 2
    expanded = rpc.ok("query", mode="lexical", terms=terms, k=mic.MAX_QUERY_RESULTS)["records"]
    assert len(expanded) == len(records)
    assert expanded[:2] == result
    assert rpc.ok("query", mode="lexical", terms=["absentleft", "absentright"], k=3)["records"] == []


def test_lexical_file_weights_exclude_symbols_in_the_same_scope(rpc: Rpc) -> None:
    token = rpc.open_line()
    first = rpc.ok("generation", action="begin", token=token)["epoch"]
    rare = "kindcobalt"
    common = "kindzircon"
    records = [
        _file("rare.py", "1" * 64, terms=rare),
        *[_file(f"common{n}.py", "1" * 64, terms=common) for n in range(12)],
    ]
    rpc.ok("batch", token=token, epoch=first, records=records)
    rpc.publish(token, first, files=len(records))
    query = {"mode": "lexical", "terms": [rare, common], "kinds": ["file"], "k": 2}
    before = rpc.ok("query", **query)["records"]

    second = rpc.ok("generation", action="begin", token=token)["epoch"]
    symbols = [_symbol("rare.py", "1" * 64, f"named{n}", rare, _vector(1)) for n in range(128)]
    rpc.ok("batch", token=token, epoch=second, records=symbols)
    rpc.publish(token, second, files=len(records))

    assert before[0]["path"] == "rare.py"
    assert rpc.ok("query", **query)["records"] == before
