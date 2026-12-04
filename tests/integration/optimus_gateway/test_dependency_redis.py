"""Plan 12.17 Task 2, control R1 and K1 in real Redis: the run-state scripts and the odeps cache on a released dedicated Redis.

The unit suite runs the same outcomes against an in-memory double; only real Redis runs the Lua. Every case skips unless
``P1217_DEPENDENCY_REDIS_URL`` names the released instance (never the shared test Redis, the index or memory Redis, or the
product store). Only keys this module creates are removed.
"""

from __future__ import annotations

import hashlib
import os
import secrets
from collections.abc import Iterator

import pytest

from optimus_gateway.dependency_cache import PREFIX, DependencyCache
from optimus_gateway.dependency_state import RUN_LIFETIME_MS, DependencyRunState, RunDenied
from optimus_gateway.tool_state import GatewayToolStateUnavailable

pytestmark = [pytest.mark.requires_plan12_m5a_redis]
URL_NAME = "P1217_DEPENDENCY_REDIS_URL"
NOW_MS = 1_800_000_000_000


@pytest.fixture
def client() -> Iterator:
    url = os.environ.get(URL_NAME, "")
    if not url:
        pytest.skip(f"{URL_NAME} is not set: the dedicated Redis is not released")
    import redis

    connection = redis.Redis.from_url(url, socket_timeout=5, decode_responses=True)  # as the Gateway's tool-state client
    patterns = ("gateway:dependency:run:*", f"{PREFIX}*")
    before = {key for pattern in patterns for key in connection.scan_iter(match=pattern)}
    try:
        yield connection
    finally:
        for pattern in patterns:  # only the keys this test created
            for key in connection.scan_iter(match=pattern):
                if key not in before:
                    connection.delete(key)
        connection.close()


def _state(client, clock: list[int]) -> DependencyRunState:
    return DependencyRunState(client=client, wall_ms=lambda: clock[0])


def _opened(client, clock: list[int]) -> tuple[DependencyRunState, str, str]:
    state, run_id, incarnation = _state(client, clock), secrets.token_hex(16), secrets.token_hex(16)
    state.open(run_id=run_id, incarnation=incarnation, run_deadline_ms=clock[0] + 600_000)
    return state, run_id, incarnation


def test_open_creates_the_whole_marker_once_with_a_bounded_lifetime(client) -> None:
    clock = [NOW_MS]
    state, run_id, incarnation = _opened(client, clock)
    key = f"gateway:dependency:run:{run_id}"
    fields = client.hgetall(key)
    assert fields == {"incarnation": incarnation, "run_deadline": str(NOW_MS + 600_000), "ops": "0", "sends": "0", "cancelled": "0"}
    assert 0 < client.pttl(key) <= 600_000 <= RUN_LIFETIME_MS
    with pytest.raises(RunDenied, match="exists"):
        state.open(run_id=run_id, incarnation=incarnation, run_deadline_ms=NOW_MS + 600_000)


def test_caps_incarnation_deadlines_and_cancel(client) -> None:
    clock = [NOW_MS]
    state, run_id, incarnation = _opened(client, clock)
    deadline = NOW_MS + 5_000
    state.charge_operation(run_id=run_id, incarnation=incarnation, deadline_ms=deadline, cap=1)
    with pytest.raises(RunDenied, match="ops_cap"):
        state.charge_operation(run_id=run_id, incarnation=incarnation, deadline_ms=deadline, cap=1)
    with pytest.raises(RunDenied, match="incarnation"):
        state.check(run_id=run_id, incarnation="f" * 32, deadline_ms=deadline)
    with pytest.raises(RunDenied, match="^deadline$"):
        state.check(run_id=run_id, incarnation=incarnation, deadline_ms=NOW_MS)
    state.cancel(run_id=run_id, incarnation=incarnation, deadline_ms=deadline)
    with pytest.raises(RunDenied, match="cancelled"):
        state.reserve_send(run_id=run_id, incarnation=incarnation, deadline_ms=deadline, cap=10)
    clock[0] = NOW_MS + 600_000
    with pytest.raises(RunDenied, match="run_deadline"):
        state.check(run_id=run_id, incarnation=incarnation, deadline_ms=clock[0] + 1)


@pytest.mark.parametrize("damage", ["delete_counter", "negative", "leading_zero", "delete_marker"])
def test_a_damaged_marker_is_a_denial_and_is_never_recreated(client, damage: str) -> None:
    clock = [NOW_MS]
    state, run_id, incarnation = _opened(client, clock)
    key = f"gateway:dependency:run:{run_id}"
    if damage == "delete_counter":
        client.hdel(key, "sends")
    elif damage == "negative":
        client.hset(key, "ops", "-1")
    elif damage == "leading_zero":
        client.hset(key, "sends", "01")
    else:
        client.delete(key)
    before = client.hgetall(key)
    with pytest.raises(RunDenied, match="absent" if damage == "delete_marker" else "malformed"):
        state.reserve_send(run_id=run_id, incarnation=incarnation, deadline_ms=NOW_MS + 5_000, cap=10)
    assert client.hgetall(key) == before  # no field or key is recreated


def test_at_the_last_unit_only_one_reservation_wins(client) -> None:
    from concurrent.futures import ThreadPoolExecutor

    clock = [NOW_MS]
    state, run_id, incarnation = _opened(client, clock)

    def reserve(_: int) -> bool:
        try:
            state.reserve_send(run_id=run_id, incarnation=incarnation, deadline_ms=NOW_MS + 5_000, cap=1)
            return True
        except RunDenied:
            return False

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(reserve, range(8))) == 1


def test_unreachable_redis_fails_closed() -> None:
    import redis

    state = DependencyRunState(client=redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5), wall_ms=lambda: NOW_MS)
    with pytest.raises(GatewayToolStateUnavailable):
        state.check(run_id="a" * 32, incarnation="b" * 32, deadline_ms=NOW_MS + 5_000)


def test_the_cache_pointer_never_moves_and_a_poisoned_value_is_a_miss(client) -> None:
    cache = DependencyCache(client=client, wall_ms=lambda: NOW_MS)
    assert cache.fill_pom("g.h", "a", "1", b"one") == "filled"
    assert cache.fill_pom("g.h", "a", "1", b"one") == "present"
    assert cache.fill_pom("g.h", "a", "1", b"two") == "quarantined"
    assert cache.immutable_pom("g.h", "a", "1") == b"one"
    pointer = client.get(f"{PREFIX}ptr:central:g.h:a:1")
    client.set(f"{PREFIX}pom:{pointer}", "dHdv")  # base64 of b"two" under the key of b"one"
    assert cache.immutable_pom("g.h", "a", "1") is None


def test_an_observation_expires_at_its_ceiling_from_when_it_was_observed(client) -> None:
    cache = DependencyCache(client=client, wall_ms=lambda: NOW_MS)
    cache.record_observation("osv", b"q", b"body", NOW_MS - 5 * 3_600_000)
    ttl = client.pttl(f"{PREFIX}obs:osv:" + hashlib.sha256(b"q").hexdigest())
    assert 0 < ttl <= 3_600_000
    assert cache.observation("osv", b"q") == (NOW_MS - 5 * 3_600_000, b"body")


def test_a_request_deadline_beyond_the_run_deadline_is_refused_by_the_script(client) -> None:
    clock = [NOW_MS]
    state, run_id, incarnation = _opened(client, clock)  # the run ends at NOW_MS + 600 s
    with pytest.raises(RunDenied, match="^deadline_beyond_run$"):
        state.check(run_id=run_id, incarnation=incarnation, deadline_ms=NOW_MS + 600_001)
    with pytest.raises(RunDenied, match="^deadline_beyond_run$"):
        state.charge_operation(run_id=run_id, incarnation=incarnation, deadline_ms=NOW_MS + 600_001, cap=10)
    assert client.hget(f"gateway:dependency:run:{run_id}", "ops") == "0"
    state.check(run_id=run_id, incarnation=incarnation, deadline_ms=NOW_MS + 600_000)
