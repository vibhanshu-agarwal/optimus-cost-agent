"""The memory-store RPC both sides share (Plan 12.11 Task 1; ADR-042): `POST /v1/context/memory`.

The Gateway owns the Redis adapter and its secret; the host owns authority, scans, notices and the registry. Everything is a
closed operation with a validated shape: no command, key or filesystem path crosses this route. Projects are host-asserted,
as the index's scopes are (ADR-037): the Gateway authenticates the shared key, not the workspace, so a host holding that key
can name another project. The trusted host binds them and the model never selects one.

One stream per project is authoritative: `append` (admit, update, withdraw, off) and `checkpoint` add one event under the
project's fenced lease; `read`, `list`, `history` and `checkpoints` serve only what `WAITAOF` confirmed. `purge` destroys one item's text
behind a journalled tombstone and `purge_status` reports and drives its disk step (Task 2). `export` pages a signed recovery
generation, `restore` stages one into an empty project and publishes it, and `restore_status` reports where that stands (Task 4).
Limits are agent-selected, frozen in `reports/plan12-memory-m3/targets.json`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any, Final

PATH: Final = "/v1/context/memory"
MAX_REQUEST_BYTES: Final = 262_144
MAX_RESPONSE_BYTES: Final = 1_048_576
DEADLINE_SECONDS: Final = 5.0
SERVING_WORKERS: Final = 2
QUEUE_DEPTH: Final = 8
SCHEMA_VERSION: Final = 1

# The engine's vocabularies (context_engine.memory_contracts); a unit test keeps the two equal.
TRUST: Final = ("user-authored", "agent-derived", "legacy-import", "off")
STATUS: Final = ("active", "reverify", "conflicted", "superseded", "withdrawn", "purged")
KINDS: Final = ("fact", "preference", "decision", "constraint", "episode", "procedure", "lesson")
APPEND_ACTIONS: Final = ("admit", "update", "withdraw", "off", "supersede_duplicate")  # a tombstone is written only by purge
MAX_STATEMENT_CHARS: Final = 2000
MAX_TITLE_CHARS: Final = 120
MAX_REFERENCES: Final = 32
MAX_LIST: Final = 100
MAX_OFF_RECORDS: Final = 200  # live off records per project (targets.json admission); the overflow archive is Task 4's
MAX_OFF_BYTES: Final = 524_288
MAX_CHECKPOINTS: Final = 20
MAX_HISTORY: Final = 20  # versions per `/memory view` page (Q4)
MAX_RESTORE_BATCH: Final = 10  # ten maximal events stay well inside the request bound
MAX_VERSION: Final = 2**31 - 1
LEASE_TTL_MS: Final = (1_000, 300_000)

_OPAQUE = re.compile(r"[A-Za-z0-9._:@/-]{1,128}")
_ITEM = re.compile(r"m-[0-9a-f]{16}")
_EPOCH = re.compile(r"(?:[0-9a-f]{32})?")  # Plan 12.16: a restore's random identity; empty before any restore
_DUPLICATE_OF = re.compile(r"duplicate-of:m-[0-9a-f]{16}@[1-9][0-9]{0,9}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_BASELINE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})?")
_PLAN_HASH = re.compile(r"(?:[0-9a-f]{64})?")
_CURSOR = re.compile(r"[A-Za-z0-9_=-]{1,512}\.[0-9a-f]{64}")


class MemoryRequestError(ValueError):
    """A refusal with a stable code. Never carries request content."""

    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def error_body(code: str) -> dict[str, str]:
    return {"status": "rejected", "error": code}


def _refuse(code: str = "REQUEST_INVALID") -> MemoryRequestError:
    return MemoryRequestError(code)


def _fields(body: dict[str, Any], required: set[str], optional: frozenset[str] = frozenset()) -> None:
    if not required <= set(body) <= required | optional:
        raise _refuse()


def _opaque(value: Any) -> str:
    if type(value) is not str or not _OPAQUE.fullmatch(value):
        raise _refuse()
    return value


def _match(value: Any, pattern: re.Pattern[str]) -> str:
    if type(value) is not str or not pattern.fullmatch(value):
        raise _refuse()
    return value


def _integer(value: Any, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise _refuse()
    return value


def _line(value: Any, limit: int) -> str:
    """One line: no control characters (C0, DEL, C1) except tab, and no bidi overrides or isolates. Other format characters,
    such as the joiners inside emoji, are text."""
    if type(value) is not str or len(value) > limit or any(_forbidden(c) for c in value):
        raise _refuse()
    return value


def _forbidden(c: str) -> bool:
    code = ord(c)
    return (code < 32 and c != "\t") or 0x7F <= code <= 0x9F or 0x202A <= code <= 0x202E or 0x2066 <= code <= 0x2069


def _choice(value: Any, allowed: tuple[str, ...]) -> str:
    if type(value) is not str or value not in allowed:
        raise _refuse()
    return value


def _references(value: Any) -> None:
    if type(value) is not list or len(value) > MAX_REFERENCES:
        raise _refuse()
    for entry in value:
        _opaque(entry)


_EVENT_FIELDS = {
    "event_id",
    "item",
    "version",
    "action",
    "trust",
    "status",
    "kind",
    "scope",
    "title",
    "statement",
    "anchors",
    "lineage",
    "valid_from_ms",
    "valid_until_ms",
}


def event(value: Any) -> dict[str, Any]:
    """One event as the host proposes it. The payload rules are the engine's: an off record and a withdrawal carry no payload."""
    if not isinstance(value, dict) or set(value) != _EVENT_FIELDS:
        raise _refuse()
    _opaque(value["event_id"])
    _match(value["item"], _ITEM)
    _integer(value["version"], 1, MAX_VERSION)
    action = _choice(value["action"], APPEND_ACTIONS)
    trust = _choice(value["trust"], TRUST)
    status = _choice(value["status"], STATUS)
    _choice(value["kind"], KINDS)
    _opaque(value["scope"])
    title, statement = _line(value["title"], MAX_TITLE_CHARS), _line(value["statement"], MAX_STATEMENT_CHARS)
    _references(value["anchors"])
    _references(value["lineage"])
    start = _integer(value["valid_from_ms"], 0, 2**53)
    end = _integer(value["valid_until_ms"], 0, 2**53)  # 0: still valid
    if end and end <= start:
        raise _refuse()
    # an off record is written off and may later be withdrawn (D10: `/forget`, or retired by switch-on); never anything else
    if (action == "off") != (trust == "off" and action != "withdraw") or (trust == "off" and statement):
        raise _refuse()
    if action == "withdraw" and (title or statement):
        raise _refuse()
    # Plan 12.16: a supersession is payload-free, retires an agent lesson and carries exactly its keeper's item@version
    if (action == "supersede_duplicate") and (
        title
        or statement
        or value["anchors"]
        or status != "superseded"
        or trust != "agent-derived"
        or len(value["lineage"]) != 1
        or not _DUPLICATE_OF.fullmatch(str(value["lineage"][0]))
    ):
        raise _refuse()
    if (action == "withdraw") != (status == "withdrawn") or status == "purged":
        raise _refuse()
    if (action == "admit") != (value["version"] == 1) and action != "off":  # the engine's fold refuses anything else for good
        raise _refuse()
    return value


_CHECKPOINT_FIELDS = {
    "session",
    "sequence",
    "branch",
    "worktree",
    "baseline",
    "settled_at_ms",
    "outcome",
    "objective",
    "provenance",
    "plan_hash",
    "pending",
    "amendments",
    "completion",
    "verification",
    "remaining",
}


def checkpoint(value: Any) -> dict[str, Any]:
    """The deterministic turn checkpoint (engine `ContinuationCheckpoint`): host references only, never source text."""
    if not isinstance(value, dict) or set(value) != _CHECKPOINT_FIELDS:
        raise _refuse()
    for name in ("session", "branch", "worktree", "outcome", "objective", "provenance"):
        _opaque(value[name])
    _integer(value["sequence"], 1, MAX_VERSION)
    _integer(value["settled_at_ms"], 0, 2**53)
    _match(value["baseline"], _BASELINE)
    _match(value["plan_hash"], _PLAN_HASH)
    for name in ("pending", "amendments", "completion", "verification", "remaining"):
        _references(value[name])
    return value


# Plan 12.16 checked episodes: the optional summary a checkpoint carries to the plaintext task archive. The host screened
# every field; this checks the shape again, with lengths, lexical safety and no memory item reference. Never stored in Redis.
MAX_EPISODE_PATHS: Final = 20
MAX_EPISODE_TESTS: Final = 20
MAX_EPISODE_TEXT: Final = 200
MAX_EPISODE_SUBJECT: Final = 120
EPISODE_RESULTS: Final = frozenset({"passed", "failed", "not run", "not eligible"})
_EPISODE_FIELDS: Final = frozenset({"branch", "head", "outcome", "paths", "tests"})
_ITEM_REFERENCE = re.compile(r"m-[0-9a-f]{16}|\[memory:", re.IGNORECASE)
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def _episode_text(value: Any, limit: int) -> str:
    if type(value) is not str or not value or len(value) > limit or _CONTROL.search(value) or _ITEM_REFERENCE.search(value):
        raise _refuse()
    return value


def _episode_path(value: Any) -> str:
    """A repository-relative POSIX path: never absolute, a drive, a backslash or a parent step."""
    path = _episode_text(value, MAX_EPISODE_TEXT)
    if path.startswith("/") or "\\" in path or re.match(r"[A-Za-z]:", path) or ".." in path.split("/"):
        raise _refuse()
    return path


def episode(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not _EPISODE_FIELDS <= set(value) <= _EPISODE_FIELDS | {"subject"}:
        raise _refuse()
    _episode_text(_opaque(value["branch"]), MAX_EPISODE_TEXT)
    _match(value["head"], _BASELINE)
    _episode_text(_opaque(value["outcome"]), MAX_EPISODE_TEXT)
    paths, tests = value["paths"], value["tests"]
    if type(paths) is not list or len(paths) > MAX_EPISODE_PATHS or len(set(map(str, paths))) != len(paths):
        raise _refuse()
    for path in paths:
        _episode_path(path)
    if type(tests) is not list or len(tests) > MAX_EPISODE_TESTS:
        raise _refuse()
    for test in tests:
        if not isinstance(test, dict) or set(test) != {"label", "result"} or test["result"] not in EPISODE_RESULTS:
            raise _refuse()
        _episode_path(test["label"]) if not re.fullmatch(r"TEST [1-9][0-9]?", str(test["label"])) else None
    if "subject" in value:
        if not value["head"]:
            raise _refuse()  # a subject is only ever the subject of the captured commit
        _episode_text(value["subject"], MAX_EPISODE_SUBJECT)
    return value


def parse_request(raw: bytes) -> dict[str, Any]:
    """The validated request: a JSON object naming one known operation, with exactly that operation's fields."""
    try:
        body = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError, RecursionError:
        raise _refuse() from None
    if not isinstance(body, dict) or not isinstance(body.get("op"), str) or body["op"] not in _SHAPES:
        raise _refuse()
    _SHAPES[body["op"]](body)
    return body


def _capabilities(body: dict[str, Any]) -> None:
    _fields(body, {"op"})


def _lease(body: dict[str, Any]) -> None:
    action = body.get("action")
    if action == "acquire":
        _fields(body, {"op", "project", "owner", "action", "ttl_ms"})
    elif action == "renew":
        _fields(body, {"op", "project", "owner", "action", "ttl_ms", "token"})
    elif action == "release":
        _fields(body, {"op", "project", "owner", "action", "token"})
    else:
        raise _refuse()
    _opaque(body["project"])
    _opaque(body["owner"])
    if "ttl_ms" in body:
        _integer(body["ttl_ms"], *LEASE_TTL_MS)
    if "token" in body:
        _integer(body["token"], 1, 2**63 - 1)


def _append(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "token", "expected_version", "idempotency_key", "event"})
    _opaque(body["project"])
    _integer(body["token"], 1, 2**63 - 1)
    expected = _integer(body["expected_version"], 0, MAX_VERSION - 1)
    _match(body["idempotency_key"], _DIGEST)
    if event(body["event"])["version"] != expected + 1:
        raise _refuse()


def _read(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "item"})
    _opaque(body["project"])
    _match(body["item"], _ITEM)


def _list(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "scope", "limit"}, frozenset({"cursor"}))
    _opaque(body["project"])
    _opaque(body["scope"])
    _integer(body["limit"], 1, MAX_LIST)
    if "cursor" in body:
        _match(body["cursor"], _CURSOR)


def _history(body: dict[str, Any]) -> None:
    """One page of an item's versions, newest first, for `/memory view` (Q4): `before` is the version the page starts below."""
    _fields(body, {"op", "project", "item", "limit"}, frozenset({"before"}))
    _opaque(body["project"])
    _match(body["item"], _ITEM)
    _integer(body["limit"], 1, MAX_HISTORY)
    if "before" in body:
        _integer(body["before"], 2, MAX_VERSION)


def _checkpoint(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "token", "checkpoint"}, frozenset({"episode"}))
    _opaque(body["project"])
    _integer(body["token"], 1, 2**63 - 1)
    checkpoint(body["checkpoint"])
    if "episode" in body:
        episode(body["episode"])


def _checkpoints(body: dict[str, Any]) -> None:
    """The newest checkpoints, optionally only those on one branch, or one branch and worktree (Codex CP3 review 1, finding 5)."""
    _fields(body, {"op", "project", "limit"}, frozenset({"branch", "worktree"}))
    _opaque(body["project"])
    _integer(body["limit"], 1, MAX_CHECKPOINTS)
    if "worktree" in body and "branch" not in body:
        raise _refuse()
    for name in ("branch", "worktree"):
        if name in body:
            _opaque(body[name])


def _purge(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "token", "item", "idempotency_key"})
    _opaque(body["project"])
    _integer(body["token"], 1, 2**63 - 1)
    _match(body["item"], _ITEM)
    _match(body["idempotency_key"], _DIGEST)


def _purge_status(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "item"})
    _opaque(body["project"])
    _match(body["item"], _ITEM)


def _export(body: dict[str, Any]) -> None:
    """A page of the project's recovery generation (D5); the host writes the one fixed location. `bind` is the digest of the host's
    generation metadata, which the seal binds; `pin`, the head of the generation being read (every page after the first, and
    a re-read that authenticates a copy)."""
    _fields(body, {"op", "project", "limit", "bind"}, frozenset({"cursor", "pin"}))
    _opaque(body["project"])
    _integer(body["limit"], 1, MAX_LIST)
    _match(body["bind"], _DIGEST)
    if "cursor" in body:
        _match(body["cursor"], _CURSOR)
    if "pin" in body:
        _match(body["pin"], _STREAM)


def _verify_bind(body: dict[str, Any]) -> None:
    """Whether a generation's metadata digest carries this Gateway's MAC: authenticates a manifest without restoring it."""
    _fields(body, {"op", "project", "bind", "mac"})
    _opaque(body["project"])
    _match(body["bind"], _DIGEST)
    _match(body["mac"], _DIGEST)


_ENTRY_FIELDS = {
    "event_id",
    "item",
    "version",
    "action",
    "trust",
    "status",
    "kind",
    "scope",
    "title",
    "statement",
    "anchors",
    "lineage",
    "valid_from_ms",
    "valid_until_ms",
    "stream_id",
}
_STREAM = re.compile(r"[0-9]{1,20}-[0-9]{1,20}")


def recovery_entry(value: Any) -> dict[str, Any]:
    """One item of a recovery generation: its latest event and the store's entry id. Only an active item keeps a payload; every
    other carries none (D8: active payloads only). Its HMAC is checked by the Gateway, not here."""
    if not isinstance(value, dict) or set(value) != _ENTRY_FIELDS:
        raise _refuse()
    _match(value["stream_id"], _STREAM)
    action = _choice(value["action"], (*APPEND_ACTIONS, "tombstone"))
    status = _choice(value["status"], STATUS)
    if (action == "tombstone") != (status == "purged"):
        raise _refuse()
    payload_free = status != "active" or value["trust"] == "off"
    if payload_free and (value["statement"] or (value["title"] and value["trust"] != "off") or value["anchors"]):
        raise _refuse()
    if value["trust"] == "off" and value["title"]:
        raise _refuse()  # an off record's scanned title is not exported either
    shaped = {name: value[name] for name in _ENTRY_FIELDS - {"stream_id"}}
    if action == "tombstone":
        shaped = {**shaped, "action": "withdraw", "status": "withdrawn"}  # the shape check below knows no tombstone
    event(shaped)
    return value


def _entries(value: Any) -> None:
    if type(value) is not list or not 1 <= len(value) <= MAX_RESTORE_BATCH:
        raise _refuse()
    for entry in value:
        if not isinstance(entry, dict) or set(entry) != {"entry", "mac"}:
            raise _refuse()
        recovery_entry(entry["entry"])
        _match(entry["mac"], _DIGEST)


def _restore(body: dict[str, Any]) -> None:
    """One batch of a recovery generation into an empty project (D8): batches are numbered from 0 and the last says so. The last
    names the generation's head and deletion frontier, which its seal binds, and the items the host withdrew since (each can
    only remove a payload, never add one). `source`, on every batch, is the project a user-confirmed mapping restores from: the
    generation is authenticated as that project's, and published into `project` (Plan 12.11 Task 5, M21)."""
    final = body.get("final")
    if "source" in body:
        _opaque(body["source"])
    if final is True:
        _fields(
            body,
            {
                "op",
                "project",
                "token",
                "generation",
                "batch",
                "final",
                "entries",
                "head",
                "frontier",
                "withdrawn",
                "bind",
                "journal",
                "purged",
            },
            frozenset({"source"}),
        )
        _match(body["head"], _STREAM)
        _match(body["bind"], _DIGEST)
        _integer(body["journal"], 0, MAX_VERSION)
        frontier = body["frontier"]
        if not isinstance(frontier, dict) or set(frontier) != {"deletions", "last"}:
            raise _refuse()
        _integer(frontier["deletions"], 0, MAX_VERSION)
        if frontier["last"] != "" and not _STREAM.fullmatch(str(frontier["last"])):
            raise _refuse()
        if type(body["withdrawn"]) is not list or len(body["withdrawn"]) > MAX_LIST * 100:
            raise _refuse()
        for name in ("withdrawn", "purged"):
            if type(body[name]) is not list or len(body[name]) > MAX_LIST * 100:
                raise _refuse()
            for item in body[name]:
                _match(item, _ITEM)
    elif final is False:
        _fields(body, {"op", "project", "token", "generation", "batch", "final", "entries"}, frozenset({"source"}))
    else:
        raise _refuse()
    _opaque(body["project"])
    _integer(body["token"], 1, 2**63 - 1)
    _match(body["generation"], _DIGEST)
    _integer(body["batch"], 0, MAX_VERSION)
    if not (final and body["entries"] == []):  # only the last batch may be empty (a generation of one full batch)
        _entries(body["entries"])


def _restore_status(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "generation"})
    _opaque(body["project"])
    _match(body["generation"], _DIGEST)


VERDICTS: Final = ("passed", "failed")  # Plan 12.16: an approved TEST's eligible verdicts; every other terminal records nothing
MAX_OUTCOME_ITEMS: Final = 100  # items per `outcomes` read: one list page


def _record_outcome(body: dict[str, Any]) -> None:
    """Plan 12.16: one verified outcome for an item's exact version: its run, verdict and settlement time. No command, output or
    test name: only what the host already derived."""
    _fields(body, {"op", "project", "token", "item", "version", "run_id", "verdict", "settled_at_ms", "stream_id", "credit", "epoch"})
    _opaque(body["project"])
    _integer(body["token"], 1, 2**63 - 1)
    _match(body["item"], _ITEM)
    _integer(body["version"], 1, MAX_VERSION)
    _opaque(body["run_id"])
    if body["verdict"] not in VERDICTS:
        raise _refuse()
    _integer(body["settled_at_ms"], 0, 2**53)
    _match(body["stream_id"], _STREAM)  # the exact event the turn was served (Codex CP1 finding 1)
    _match(body["epoch"], _EPOCH)  # and the restore identity of the stream it was served from
    if type(body["credit"]) is not bool or (body["credit"] and body["verdict"] != "passed"):
        raise _refuse()


def _outcomes(body: dict[str, Any]) -> None:
    _fields(body, {"op", "project", "items"})
    _opaque(body["project"])
    items = body["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_OUTCOME_ITEMS or len(set(map(str, items))) != len(items):
        raise _refuse()
    for item in items:
        _match(item, _ITEM)


def _episode_status(body: dict[str, Any]) -> None:
    """Plan 12.16: the bounded archive-status read for one project."""
    _fields(body, {"op", "project"})
    _opaque(body["project"])


MAX_EPISODE_PAGE: Final = 10  # live episodes per `/memory episodes` page
_EPISODE_ID = re.compile(r"ep-[0-9a-f]{16}")
_LEDGER = re.compile(r"[0-9a-f]{32}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _episodes(body: dict[str, Any]) -> None:
    """Plan 12.16: one page of the project's live archived episodes, newest first; the cursor is bound to project and ledger."""
    _fields(body, {"op", "project"}, frozenset({"cursor"}))
    _opaque(body["project"])
    if "cursor" in body:
        _match(body["cursor"], _CURSOR)


def _episode(body: dict[str, Any]) -> None:
    """Plan 12.16: one episode of the project, as a purge confirmation shows it (live row digest and ledger instance)."""
    _fields(body, {"op", "project", "episode_id"})
    _opaque(body["project"])
    _match(body["episode_id"], _EPISODE_ID)


def _episode_purge(body: dict[str, Any]) -> None:
    """Plan 12.16: purge one episode the user confirmed, bound to project, episode, live row digest, ledger and action."""
    _fields(body, {"op", "project", "episode_id", "digest", "ledger", "action"})
    _opaque(body["project"])
    _match(body["episode_id"], _EPISODE_ID)
    _match(body["digest"], _DIGEST)
    _match(body["ledger"], _LEDGER)
    _match(body["action"], _DIGEST)


_SHAPES: Final[dict[str, Callable[[dict[str, Any]], None]]] = {
    "capabilities": _capabilities,
    "lease": _lease,
    "append": _append,
    "read": _read,
    "list": _list,
    "history": _history,
    "checkpoint": _checkpoint,
    "checkpoints": _checkpoints,
    "purge": _purge,
    "purge_status": _purge_status,
    "export": _export,
    "restore": _restore,
    "restore_status": _restore_status,
    "verify_bind": _verify_bind,
    "record_outcome": _record_outcome,
    "outcomes": _outcomes,
    "episode_status": _episode_status,
    "episodes": _episodes,
    "episode": _episode,
    "episode_purge": _episode_purge,
}
OPERATIONS: Final = frozenset(_SHAPES)
UNAVAILABLE: Final[frozenset[str]] = frozenset()  # every operation is served since Task 4
