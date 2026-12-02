from decimal import Decimal

import pytest

from optimus.telemetry.redis_adapter import _SETTLE_SCRIPT, RedisTelemetryAdapter, RunMetadata
from optimus.usage.errors import DuplicateGatewayRequestError
from tests.support.redis_settle import run_settle_script


class FakeRedis:
    def __init__(self, fail_create_existing: bool = False) -> None:
        self.fail_create_existing = fail_create_existing
        self.commands: list[tuple[object, ...]] = []
        self._created_series: set[str] = set()
        self._hashes: dict[str, dict[str, str]] = {}

    async def execute_command(self, *args: object):
        self.commands.append(args)
        if args[0] == "EVAL":
            return self._settle(args)
        if args[0] == "TS.CREATE":
            key = args[1]
            if self.fail_create_existing or key in self._created_series:
                raise RuntimeError("TSDB: key already exists")
            self._created_series.add(key)
        return "OK"

    def _settle(self, args: tuple[object, ...]) -> int:
        return run_settle_script(self.commands, self._hashes, args)

    async def hset(self, key: str, mapping: dict[str, str]):
        self.commands.append(("HSET", key, mapping))
        return len(mapping)

    async def hsetnx(self, key: str, field: str, value: str):
        self.commands.append(("HSETNX", key, field, value))
        bucket = self._hashes.setdefault(key, {})
        if field in bucket:
            return 0
        bucket[field] = value
        return 1

    async def hget(self, key: str, field: str):
        self.commands.append(("HGET", key, field))
        return self._hashes.get(key, {}).get(field)

    async def hdel(self, key: str, *fields: str):
        self.commands.append(("HDEL", key, *fields))
        bucket = self._hashes.get(key, {})
        removed = 0
        for field in fields:
            if bucket.pop(field, None) is not None:
                removed += 1
        return removed

    async def expire(self, key: str, ttl_seconds: int):
        self.commands.append(("EXPIRE", key, ttl_seconds))
        return True


async def test_ensure_series_alters_existing_key():
    client = FakeRedis(fail_create_existing=True)
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.ensure_series("telemetry:run:run-1:metrics:cost_usd")

    assert ("TS.CREATE", "telemetry:run:run-1:metrics:cost_usd", "RETENTION", 2_592_000_000) in client.commands
    assert ("TS.ALTER", "telemetry:run:run-1:metrics:cost_usd", "RETENTION", 2_592_000_000) in client.commands


async def test_record_metric_writes_timeseries_value():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.record_metric(run_id="run-1", metric_name="cost_usd", value="0.003")

    assert ("TS.ADD", "telemetry:run:run-1:metrics:cost_usd", "*", "0.003") in client.commands


async def test_write_run_metadata_sets_hash_and_ttl():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.write_run_metadata(
        RunMetadata(
            run_id="run-1",
            execution_mode="PLAN",
            generation_scope="INLINE_SNIPPET",
            rigor_level="LOW",
            user_approval_id="unauthorized_direct_run",
            assumption_count=2,
        )
    )

    assert (
        "HSET",
        "run:run-1:metadata",
        {
            "execution_mode": "PLAN",
            "generation_scope": "INLINE_SNIPPET",
            "rigor_level": "LOW",
            "user_approval_id": "unauthorized_direct_run",
            "assumption_count": "2",
        },
    ) in client.commands
    assert ("EXPIRE", "run:run-1:metadata", 2_592_000) in client.commands


async def test_record_settled_usage_writes_exact_ts_create_and_ts_add_sequence():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.record_settled_usage(
        run_id="run-1",
        gateway_request_id="gw-1",
        provider="tavily",
        provider_request_id="provider-1",
        billing_units=10,
        cost_usd=Decimal("0.002"),
    )

    assert client.commands == [
        ("HGET", "optimus:usage:claims", "gw-1"),
        (
            "TS.CREATE",
            "optimus:usage:run-1:cost_usd",
            "RETENTION",
            2_592_000_000,
            "LABELS",
            "run_id",
            "run-1",
            "metric",
            "cost_usd",
        ),
        (
            "TS.CREATE",
            "optimus:usage:run-1:billing_units",
            "RETENTION",
            2_592_000_000,
            "LABELS",
            "run_id",
            "run-1",
            "metric",
            "billing_units",
        ),
        client.commands[3],
        ("TS.ADD", "optimus:usage:run-1:cost_usd", "*", "0.002"),
        ("TS.ADD", "optimus:usage:run-1:billing_units", "*", "10"),
    ]
    assert client.commands[3][:6] == (
        "EVAL",
        _SETTLE_SCRIPT,
        3,
        _CLAIMS,
        "optimus:usage:run-1:cost_usd",
        "optimus:usage:run-1:billing_units",
    )


async def test_record_settled_usage_identical_replay_is_a_noop():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)
    kwargs = dict(
        run_id="run-1",
        gateway_request_id="gw-1",
        provider="tavily",
        provider_request_id="provider-1",
        billing_units=10,
        cost_usd=Decimal("0.002"),
    )

    await adapter.record_settled_usage(**kwargs)
    await adapter.record_settled_usage(**kwargs)

    assert sum(1 for command in client.commands if command[0] == "TS.ADD") == 2


async def test_record_settled_usage_divergent_duplicate_raises_and_writes_no_second_point():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)
    await adapter.record_settled_usage(
        run_id="run-1",
        gateway_request_id="gw-1",
        provider="tavily",
        provider_request_id="provider-1",
        billing_units=10,
        cost_usd=Decimal("0.002"),
    )

    with pytest.raises(DuplicateGatewayRequestError, match="gw-1"):
        await adapter.record_settled_usage(
            run_id="run-1",
            gateway_request_id="gw-1",
            provider="tavily",
            provider_request_id="provider-1",
            billing_units=10,
            cost_usd=Decimal("0.004"),
        )

    assert sum(1 for command in client.commands if command[0] == "TS.ADD") == 2


async def test_record_settled_usage_reuses_existing_series_for_second_request_in_same_run():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.record_settled_usage(
        run_id="run-1",
        gateway_request_id="gw-1",
        provider="tavily",
        provider_request_id="provider-1",
        billing_units=10,
        cost_usd=Decimal("0.002"),
    )
    await adapter.record_settled_usage(
        run_id="run-1",
        gateway_request_id="gw-2",
        provider="tavily",
        provider_request_id="provider-2",
        billing_units=5,
        cost_usd=Decimal("0.001"),
    )

    assert ("TS.ALTER", "optimus:usage:run-1:cost_usd", "RETENTION", 2_592_000_000) in client.commands
    assert ("TS.ALTER", "optimus:usage:run-1:billing_units", "RETENTION", 2_592_000_000) in client.commands
    assert sum(1 for command in client.commands if command[0] == "TS.ADD") == 4


async def test_record_settled_usage_rejects_missing_run_id():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    with pytest.raises(ValueError, match="run_id"):
        await adapter.record_settled_usage(
            run_id="",
            gateway_request_id="gw-1",
            provider="tavily",
            provider_request_id="provider-1",
            billing_units=10,
            cost_usd=Decimal("0.002"),
        )


_BASE = dict(
    run_id="run-1",
    gateway_request_id="gw-1",
    provider="tavily",
    provider_request_id="provider-1",
    billing_units=10,
    cost_usd=Decimal("0.003"),
)
_CLAIMS = "optimus:usage:claims"
_CANONICAL = (
    '{"billing_units": 10, "cost_usd": "0.003", "gateway_request_id": "gw-1", "provider": "tavily", "provider_request_id": "provider-1"}'
)


def _ts_adds(client: FakeRedis) -> int:
    return sum(1 for command in client.commands if command[0] == "TS.ADD")


def _seeded(stored: str | bytes | None) -> FakeRedis:
    client = FakeRedis()
    if stored is not None:
        client._hashes[_CLAIMS] = {"gw-1": stored}  # type: ignore[dict-item]
    return client


@pytest.mark.parametrize(("first", "second"), [("0.003", "0.0030"), ("0.0030", "0.003"), ("1E+1", "10"), ("10", "1E+1")])
async def test_record_settled_usage_replay_with_other_cost_exponent_is_a_noop(first: str, second: str):
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.record_settled_usage(**{**_BASE, "cost_usd": Decimal(first)})
    await adapter.record_settled_usage(**{**_BASE, "cost_usd": Decimal(second)})

    assert _ts_adds(client) == 2


async def test_record_settled_usage_pins_the_stored_fingerprint_format():
    client = FakeRedis()
    await RedisTelemetryAdapter(client=client).record_settled_usage(**_BASE)

    assert client._hashes[_CLAIMS]["gw-1"] == _CANONICAL


@pytest.mark.parametrize("stored", [_CANONICAL, _CANONICAL.encode()])
async def test_record_settled_usage_honours_a_claim_stored_in_the_current_format(stored: str | bytes):
    client = _seeded(stored)

    await RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "cost_usd": Decimal("0.0030")})

    assert _ts_adds(client) == 0


@pytest.mark.parametrize(
    "change",
    [
        {"gateway_request_id": "gw-other"},  # the stored claim's id differs from its hash field
        {"provider": "other"},
        {"provider_request_id": "provider-2"},
        {"provider_request_id": None},
        {"billing_units": 11},
        {"cost_usd": Decimal("0.004")},
    ],
)
async def test_record_settled_usage_any_differing_field_raises_and_writes_no_point(change: dict):
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)
    await adapter.record_settled_usage(**_BASE)
    if "gateway_request_id" in change:
        client._hashes[_CLAIMS]["gw-1"] = client._hashes[_CLAIMS]["gw-1"].replace('"gw-1"', '"gw-other"')
        change = {}

    with pytest.raises(DuplicateGatewayRequestError, match="gw-1") as raised:
        await adapter.record_settled_usage(**{**_BASE, **change})

    assert raised.value.args == ("divergent gateway_request_id: gw-1",)
    assert _ts_adds(client) == 2


_F = '"billing_units": 10, "gateway_request_id": "gw-1", "provider": "tavily", "provider_request_id": "provider-1"'


@pytest.mark.parametrize(
    "stored",
    [
        # Only the canonical written form is honoured: a duplicated key whose last value equals the
        # replay's cost, an extra key, and a different key order or spacing all diverge.
        '{"cost_usd": "0.004", ' + _F + ', "cost_usd": "0.003"}',
        "{" + _F + ', "cost_usd": "0.003", "extra": 1}',
        '{"cost_usd": "0.003", ' + _F + "}",
        "{" + _F.replace(", ", ",") + ',"cost_usd":"0.003"}',
        "not json",
        "[]",
        '"text"',
        "null",
        "{" + _F + "}",
        "{" + _F + ', "cost_usd": 0.003}',
        "{" + _F + ', "cost_usd": "abc"}',
        "{" + _F + ', "cost_usd": "NaN"}',
        "{" + _F + ', "cost_usd": "Infinity"}',
        # canonical layout, but a cost spelling str(Decimal) never writes
        _CANONICAL.replace('"0.003"', '" 0.003 "'),
        _CANONICAL.replace('"0.003"', '"0.00_3"'),
        b"\xff\xfe",  # invalid UTF-8
        pytest.param("[" * 100_000, id="deeply-nested"),  # json.loads raises RecursionError at this depth
        None,  # the settle script found a claim that was gone again when read
    ],
)
async def test_record_settled_usage_corrupt_stored_claim_is_divergent(stored: str | bytes | None):
    client = _seeded(stored)
    if stored is None:
        client._settle = _lost_settle  # type: ignore[method-assign]

    with pytest.raises(DuplicateGatewayRequestError, match="gw-1"):
        await RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "cost_usd": Decimal("0.0030")})

    assert _ts_adds(client) == 0


def _lost_settle(*args: object):
    return 0


@pytest.mark.parametrize("cost", ["sNaN", "NaN", "Infinity"])
async def test_record_settled_usage_non_finite_replay_against_a_finite_claim_is_divergent(cost: str):
    client = _seeded(_CANONICAL)

    with pytest.raises(DuplicateGatewayRequestError, match="gw-1"):
        await RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "cost_usd": Decimal(cost)})

    assert _ts_adds(client) == 0


async def test_record_settled_usage_nan_replay_against_its_own_stored_string_is_still_a_noop():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.record_settled_usage(**{**_BASE, "cost_usd": Decimal("NaN")})
    await adapter.record_settled_usage(**{**_BASE, "cost_usd": Decimal("NaN")})

    assert _ts_adds(client) == 2


async def test_record_settled_usage_claim_the_client_cannot_decode_is_divergent():
    # A decoding client raises inside hget on a stored claim that is not UTF-8; callers still get the duplicate error.
    client = _seeded(_CANONICAL)

    async def undecodable_hget(key: str, field: str):
        raise UnicodeDecodeError("utf-8", bytes([255, 254]), 0, 1, "invalid start byte")

    client.hget = undecodable_hget  # type: ignore[method-assign]

    with pytest.raises(DuplicateGatewayRequestError, match="gw-1"):
        await RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "cost_usd": Decimal("0.0030")})

    assert _ts_adds(client) == 0


# #573 cross-run: a gateway_request_id is unique across runs, so the claim is global, not per run.
async def test_record_settled_usage_replay_under_another_run_is_a_noop_counted_once():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)

    await adapter.record_settled_usage(**_BASE)
    await adapter.record_settled_usage(**{**_BASE, "run_id": "run-2", "cost_usd": Decimal("0.0030")})

    assert _ts_adds(client) == 2
    assert not any("run-2" in str(command) for command in client.commands)


async def test_record_settled_usage_divergent_record_under_another_run_raises_and_writes_nothing():
    client = FakeRedis()
    adapter = RedisTelemetryAdapter(client=client)
    await adapter.record_settled_usage(**_BASE)

    with pytest.raises(DuplicateGatewayRequestError, match="gw-1"):
        await adapter.record_settled_usage(**{**_BASE, "run_id": "run-2", "billing_units": 11})

    assert _ts_adds(client) == 2
    assert not any("run-2" in str(command) for command in client.commands)


# #646: an interrupted write must not double-count or lose a point on retry or concurrent replay.
class _Interrupted(FakeRedis):
    """Drops the connection on the n-th command the adapter sends, before it is sent or after it applied."""

    def __init__(self, at: int, applied: bool, hdel_fails: bool) -> None:
        super().__init__()
        self.at, self.applied, self.hdel_fails, self.writes = at, applied, hdel_fails, 0

    async def execute_command(self, *args: object):
        if args[0] != "TS.ALTER":  # the retry's own ALTERs are not part of the first attempt
            self.writes += 1
            if self.writes == self.at:
                if self.applied:
                    await super().execute_command(*args)
                raise ConnectionError("connection reset by peer")
        return await super().execute_command(*args)

    async def hdel(self, key: str, *fields: str):
        if self.hdel_fails:
            raise RuntimeError("hdel failed too")
        return await super().hdel(key, *fields)


def _points(client: FakeRedis, metric: str) -> int:
    return sum(1 for command in client.commands if command[0] == "TS.ADD" and str(command[1]).endswith(metric))


@pytest.mark.parametrize("applied", [False, True], ids=["before-send", "reply-lost"])
@pytest.mark.parametrize("at", [1, 2, 3, 4])
@pytest.mark.parametrize("hdel_fails", [False, True], ids=["", "hdel-fails"])
async def test_record_settled_usage_retry_after_an_interrupted_write_counts_each_point_once(at: int, applied: bool, hdel_fails: bool):
    client = _Interrupted(at, applied, hdel_fails)
    raised = None
    try:
        await RedisTelemetryAdapter(client=client).record_settled_usage(**_BASE)
    except ConnectionError as exc:
        raised = exc
    assert (raised is not None) == (client.writes >= at), "the original error reaches the caller"

    await RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "cost_usd": Decimal("0.0030")})

    assert (_points(client, ":cost_usd"), _points(client, ":billing_units")) == (1, 1)
    assert client._hashes[_CLAIMS]["gw-1"] in (_CANONICAL, _CANONICAL.replace('"0.003"', '"0.0030"'))


async def test_record_settled_usage_concurrent_replays_count_each_point_once():
    import asyncio

    class Interleaving(FakeRedis):
        async def hget(self, key: str, field: str):
            await asyncio.sleep(0)
            return await super().hget(key, field)

        async def execute_command(self, *args: object):
            await asyncio.sleep(0)
            return await super().execute_command(*args)

    client = Interleaving()
    await asyncio.gather(
        RedisTelemetryAdapter(client=client).record_settled_usage(**_BASE),
        RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "run_id": "run-2"}),
        RedisTelemetryAdapter(client=client).record_settled_usage(**{**_BASE, "cost_usd": Decimal("0.0030")}),
    )

    assert (_points(client, ":cost_usd"), _points(client, ":billing_units")) == (1, 1)
    assert client._hashes[_CLAIMS]["gw-1"] == _CANONICAL
