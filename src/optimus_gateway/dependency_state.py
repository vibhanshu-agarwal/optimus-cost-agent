"""Dependency run state: the open fence, the run marker and both counters (Plan 12.17 Task 2; control R1).

A run is opened once. Before any Redis call the Gateway reserves both the ``run_id`` and the ``open_id`` in a bounded,
process-local fence (`ReplayFence`), so two concurrent opens cannot both reach Redis and a replayed open is refused. The
reservation is kept for the run's whole signed window even when Redis then fails or the reply is lost: an ambiguous
open fails the run, and no later open can renew its window or recreate state that Redis lost. A full fence refuses new
opens rather than evict a live entry. Entries expire on monotonic time.

In tool-state Redis a run is one hash, ``gateway:dependency:run:<run_id>``, created whole by one script and never
recreated: ``incarnation`` (the Gateway process that opened it), ``run_deadline`` (epoch ms), ``ops``, ``sends`` and
``cancelled``. Every later action, cache-only included, goes through a script that requires every field present and
canonical, the same incarnation, neither deadline passed and the run not cancelled; updates never create a missing key
or field. A deleted counter or a malformed value is a denial, never a reset. Times are the Gateway's own wall clock in
epoch milliseconds, passed in, so Redis's clock plays no part; the key's lifetime is a relative expiry no longer than the
existing one-hour tool-state lifetime.

Redis being unreachable fails closed (`GatewayToolStateUnavailable`), as for the legacy tool state.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

from optimus_gateway.tool_state import GatewayToolStateUnavailable, _fail_closed

RUN_LIFETIME_MS = 3_600_000  # the existing tool-state lifetime; no run outlives it
FENCE_CAPACITY = 4096
_ID = re.compile(r"[0-9a-f]{32}")


class RunDenied(Exception):
    """A run action refused before any send. ``reason`` is a fixed code, never a value."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def check_id(value: object) -> str:
    """A run or open identifier: exactly 32 lowercase hex digits, so nothing else can enter a Redis key."""
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise RunDenied("malformed_id")
    return value


class ReplayFence:
    """Process-local reservations of run and open identifiers, each held until its signed window ends."""

    def __init__(self, *, capacity: int = FENCE_CAPACITY, clock: Callable[[], float] = time.monotonic) -> None:
        self._capacity = capacity
        self._clock = clock
        self._lock = threading.Lock()
        self._held: dict[tuple[str, str], float] = {}

    def reserve(self, *, run_id: str, open_id: str, lifetime_seconds: float) -> None:
        """Reserve both identifiers together, or raise `RunDenied` (``replayed`` or ``fence_full``) reserving neither."""
        with self._lock:
            now = self._clock()
            self._held = {key: until for key, until in self._held.items() if until > now}
            if ("run", run_id) in self._held or ("open", open_id) in self._held:
                raise RunDenied("replayed")
            if len(self._held) + 2 > self._capacity:
                raise RunDenied("fence_full")
            until = now + lifetime_seconds
            self._held[("run", run_id)] = until
            self._held[("open", open_id)] = until


# The shared load-and-check, inlined in each script. ARGV[1] incarnation, ARGV[2] now (ms), ARGV[3] operation deadline (ms).
# A signed operation deadline later than the run's own is refused: the run deadline bounds every request (Codex CP1 2).
_LOAD = """
local v = redis.call('HMGET', KEYS[1], 'incarnation', 'run_deadline', 'ops', 'sends', 'cancelled')
if not v[1] and not v[2] and not v[3] and not v[4] and not v[5] then return 'absent' end
for i = 1, 5 do if not v[i] then return 'malformed' end end
for _, i in ipairs({2, 3, 4}) do
  if string.len(v[i]) > 15 or not (v[i] == '0' or string.match(v[i], '^[1-9][0-9]*$')) then return 'malformed' end
end
if v[5] ~= '0' and v[5] ~= '1' then return 'malformed' end
if v[1] ~= ARGV[1] then return 'incarnation' end
local now = tonumber(ARGV[2])
if now >= tonumber(v[2]) then return 'run_deadline' end
if tonumber(ARGV[3]) > tonumber(v[2]) then return 'deadline_beyond_run' end
if now >= tonumber(ARGV[3]) then return 'deadline' end
"""
_OPEN = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 'exists' end
redis.call('HSET', KEYS[1], 'incarnation', ARGV[1], 'run_deadline', ARGV[2], 'ops', '0', 'sends', '0', 'cancelled', '0')
redis.call('PEXPIRE', KEYS[1], ARGV[3])
return 'ok'
"""
_CHECK = (
    _LOAD
    + """
if v[5] == '1' then return 'cancelled' end
return 'ok'
"""
)
# ARGV[4] the counter field, ARGV[5] its cap.
_CHARGE = (
    _LOAD
    + """
if v[5] == '1' then return 'cancelled' end
local index = 3
if ARGV[4] == 'sends' then index = 4 end
if tonumber(v[index]) >= tonumber(ARGV[5]) then return ARGV[4] .. '_cap' end
redis.call('HINCRBY', KEYS[1], ARGV[4], 1)
return 'ok'
"""
)
_CANCEL = (
    _LOAD
    + """
redis.call('HSET', KEYS[1], 'cancelled', '1')
return 'ok'
"""
)


class _ScriptClient(Protocol):
    def eval(self, script: str, numkeys: int, /, *keys_and_args: Any) -> Any: ...


def _key(run_id: str) -> str:
    return f"gateway:dependency:run:{check_id(run_id)}"


class DependencyRunState:
    """The Redis run marker and counters. Every method raises `RunDenied` or `GatewayToolStateUnavailable` to refuse."""

    def __init__(self, *, client: _ScriptClient, wall_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> None:
        self._client = client
        self._wall_ms = wall_ms

    def now_ms(self) -> int:
        return self._wall_ms()

    def _run(self, script: str, run_id: str, *args: object) -> None:
        with _fail_closed():
            outcome = self._client.eval(script, 1, _key(run_id), *(str(arg) for arg in args))
        outcome = outcome.decode("ascii") if isinstance(outcome, bytes) else outcome
        if outcome != "ok":
            raise RunDenied(str(outcome) if isinstance(outcome, str) and outcome.isascii() and len(outcome) < 32 else "malformed")

    def open(self, *, run_id: str, incarnation: str, run_deadline_ms: int) -> None:
        now = self._wall_ms()
        lifetime = run_deadline_ms - now
        if lifetime <= 0 or lifetime > RUN_LIFETIME_MS:
            raise RunDenied("run_deadline")
        self._run(_OPEN, run_id, incarnation, run_deadline_ms, lifetime)

    def check(self, *, run_id: str, incarnation: str, deadline_ms: int) -> None:
        self._run(_CHECK, run_id, incarnation, self._wall_ms(), deadline_ms)

    def charge_operation(self, *, run_id: str, incarnation: str, deadline_ms: int, cap: int) -> None:
        self._run(_CHARGE, run_id, incarnation, self._wall_ms(), deadline_ms, "ops", cap)

    def reserve_send(self, *, run_id: str, incarnation: str, deadline_ms: int, cap: int) -> None:
        self._run(_CHARGE, run_id, incarnation, self._wall_ms(), deadline_ms, "sends", cap)

    def cancel(self, *, run_id: str, incarnation: str, deadline_ms: int) -> None:
        self._run(_CANCEL, run_id, incarnation, self._wall_ms(), deadline_ms)


class InMemoryRunScripts:
    """Unit-test double for the Redis scripts above, with the same outcomes. Never a live backend."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.expiry_ms: dict[str, int] = {}
        self.unavailable = False
        self.fail_after_commit = False  # an open that commits, then the reply is lost (R1 commit-then-timeout)
        self._lock = threading.Lock()

    def eval(self, script: str, numkeys: int, /, *keys_and_args: Any) -> str:
        if self.unavailable:
            raise ConnectionError("unavailable")
        key, args = keys_and_args[0], list(keys_and_args[1:])
        with self._lock:
            if script == _OPEN:
                if key in self.hashes:
                    return "exists"
                self.hashes[key] = {"incarnation": args[0], "run_deadline": args[1], "ops": "0", "sends": "0", "cancelled": "0"}
                self.expiry_ms[key] = int(args[2])
                if self.fail_after_commit:
                    raise ConnectionError("lost after commit")
                return "ok"
            fields = self.hashes.get(key, {})
            names = ("incarnation", "run_deadline", "ops", "sends", "cancelled")
            if not fields:
                return "absent"
            if any(name not in fields for name in names):
                return "malformed"
            for name in ("run_deadline", "ops", "sends"):
                value = fields[name]
                if len(value) > 15 or not (value == "0" or re.fullmatch(r"[1-9][0-9]*", value)):
                    return "malformed"
            if fields["cancelled"] not in {"0", "1"}:
                return "malformed"
            if fields["incarnation"] != args[0]:
                return "incarnation"
            now = int(args[1])
            if now >= int(fields["run_deadline"]):
                return "run_deadline"
            if int(args[2]) > int(fields["run_deadline"]):
                return "deadline_beyond_run"
            if now >= int(args[2]):
                return "deadline"
            if script == _CANCEL:
                fields["cancelled"] = "1"
                return "ok"
            if fields["cancelled"] == "1":
                return "cancelled"
            if script == _CHECK:
                return "ok"
            counter, cap = args[3], int(args[4])
            if int(fields[counter]) >= cap:
                return f"{counter}_cap"
            fields[counter] = str(int(fields[counter]) + 1)
            return "ok"


__all__ = ["DependencyRunState", "GatewayToolStateUnavailable", "InMemoryRunScripts", "ReplayFence", "RunDenied", "check_id"]
