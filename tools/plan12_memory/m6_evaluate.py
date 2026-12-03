"""Plan 12.16 (M6) evaluation driver: `python -m tools.plan12_memory.m6_evaluate --phase {rehearsal,qualification}
--contract reports/plan12-memory-m6/evaluation-contract.json --output <fresh path>`, run from the repository root.

Each case is replayed from an empty store through the production producers, as the inputs schema's `x-replay` rules say: the real
ACP adapter and approval path (parser, plan hash, minted approval id), the real `AgentRunner` running each approved TEST through its
toolbox with a shell double that yields the case's typed terminal, the launch's own extractor factory with the synthetic
registration and the local-only fixture bearer (so item ids come from the host's real key derivation), a stand-in summarizer
that proposes each listed admission citing the run's first allowed tool call, the extractor's normal workers (consolidation and
outcome writes included) and the real memory commands for forget, remember, constrain (switch-on) and import. Only the container
is stubbed: the Gateway's memory store runs on the in-memory Redis stand-in of the unit tests. There is no index or retrieval.

At the end of a case one selection is made per arm at the case's clock and budget: `baseline` (dormant) and `strength` (enabled,
the Gateway agreeing, the proven outcome read). The read-back is the gold shape (`$defs.goldCase`), with literal ids, versions,
kinds and trust matched to the catalog before they are named by reference. `required_optional` is a gold label (task relevance),
never observed, so the read-back leaves it empty and the comparator does not compare it; the gates read it from the gold.

`rehearsal` replays the four public controls against their `expected`, replays the sealed inputs with their output suppressed (a
digest of the canonical read-back only), fuzzes the comparator and read-back parser, and proves the canonical writer round-trips.
It never reads the gold. `qualification` (Task 6 only, once) refuses a dirty checkout or an existing opening record, writes the
opening record durably, then reads and verifies the gold, compares every case and computes the gates.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final
from unittest import mock

REHEARSAL_SCHEMA: Final = "plan12-memory-m6.driver-rehearsal.v1"
QUALIFICATION_SCHEMA: Final = "plan12-memory-m6.qualification.v1"
OPENING_SCHEMA: Final = "plan12-memory-m6.gold-opening.v1"
CONTRACT_SCHEMA: Final = "plan12-memory-m6.evaluation-contract.v1"
SCOPE: Final = "project"
COMPARED: Final = ("baseline", "strength", "credits", "items", "preserved", "prune", "prune_at_clock")  # required_optional: a gold label
TURN_WAIT: Final = 30.0
_COMMAND_SESSIONS: Final = "e" * 30  # host-internal sessions for commands: outside the trajectories' two-digit id space


class Refused(SystemExit):
    """An input, checkout or custody condition the driver will not go past."""


class FreshRefused(Refused):
    """The gold is opened once, by qualification, on a clean checkout, after its opening is recorded (m2b's FreshRefused)."""


class ReplayError(Exception):
    """A case could not be replayed as its input says: `kind` is the error class recorded for a sealed case."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind


# --- canonical bytes ----------------------------------------------------------------------------------------------------------


def canonical(value: Any) -> bytes:
    return (json.dumps(value, indent=1, sort_keys=True, ensure_ascii=True) + "\n").encode("ascii")


def write_canonical(path: Path, value: Any) -> bytes:
    """Write `value` as canonical sorted-key JSON and prove it round-trips: read back, re-serialized, the same bytes."""
    data = canonical(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if canonical(json.loads(path.read_bytes())) != data:
        raise Refused(f"{path} does not round-trip as canonical JSON")
    return data


def sha256(data: bytes) -> str:
    return "hex:" + hashlib.sha256(data).hexdigest()


def _durable_write(path: Path, record: Mapping[str, Any]) -> None:
    """Created once ("x"), flushed and synced before the caller goes on: the opening must survive a crash right after it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as handle:
        handle.write(canonical(record))
        handle.flush()
        os.fsync(handle.fileno())


# --- load and verify ----------------------------------------------------------------------------------------------------------


def load(contract_path: Path, repository: Path) -> dict[str, Any]:
    """The contract and its four public inputs, each checked against its pinned digest; trajectories and controls validated against
    the schema. Refuses on any mismatch."""
    from jsonschema import Draft202012Validator

    contract = json.loads(contract_path.read_bytes())
    if contract.get("schema") != CONTRACT_SCHEMA:
        raise Refused(f"{contract_path} is not an M6 evaluation contract")
    loaded: dict[str, Any] = {"contract": contract, "contract_sha256": sha256(contract_path.read_bytes()), "digests": {}}
    for entry in contract["inputs"]:
        data = (repository / entry["path"]).read_bytes()
        if sha256(data) != entry["sha256"]:
            raise Refused(f"{entry['path']} is not the pinned input ({sha256(data)} != {entry['sha256']})")
        loaded["digests"][entry["path"]] = entry["sha256"]
        loaded[Path(entry["path"]).stem] = json.loads(data)
    schema = loaded["schema"]
    validator = Draft202012Validator(schema)
    for name in ("trajectories", "controls"):
        errors = sorted(validator.iter_errors(loaded[name]), key=lambda error: list(error.path))
        if errors:
            raise Refused(f"{name} does not match the schema: {errors[0].message}")
    sealed = [case["case_id"] for case in loaded["trajectories"]["cases"]]
    if sealed != [case["case_id"] for case in contract["manifest"]["sealed_cases"]]:
        raise Refused("the trajectories are not the contract's sealed manifest")
    if [case["case_id"] for case in loaded["controls"]["cases"]] != contract["manifest"]["public_controls"]:
        raise Refused("the controls are not the contract's public controls")
    return loaded


# --- the read-back parser and the comparator ----------------------------------------------------------------------------------


def _strict(value: Any) -> None:
    """Only JSON's own types: a tuple, a float or a bool where an int belongs is not the gold's shape."""
    if isinstance(value, dict):
        for key, inner in value.items():
            if not isinstance(key, str):
                raise ValueError("a non-string key")
            _strict(inner)
    elif isinstance(value, list):
        for inner in value:
            _strict(inner)
    elif not (value is None or isinstance(value, (str, int))) or isinstance(value, float):
        raise ValueError(f"a {type(value).__name__} value")


def parse_readback(value: Any, schema: Mapping[str, Any]) -> dict[str, Any]:
    """A read-back (or gold case) in exactly the gold shape: JSON types only and valid against `$defs.goldCase`, with the
    references the shape requires to be unique really unique, and every required optional version eligible in both arms.
    Raises ValueError otherwise."""
    from jsonschema import Draft202012Validator

    _strict(value)
    gold = {"$ref": "#/$defs/goldCase", "$defs": schema["$defs"]}
    errors = list(Draft202012Validator(gold).iter_errors(value))
    if errors:
        raise ValueError(f"not the gold shape: {errors[0].message}")
    # Task 6 preflight (Codex, round 139): the gates intersect required_optional with what each arm rendered, so a version
    # outside the eligible optional order would count as "not served" in both arms instead of being refused
    if not set(value["required_optional"]) <= set(value["baseline"][0]) & set(value["strength"][0]):
        raise ValueError("not the gold shape: a required optional version is not in both arms' eligible optional order")
    return value  # type: ignore[no-any-return]


def compare(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> list[str]:
    """Every compared field that differs, by name. Exact canonical bytes per field, except that a credit list is a set of distinct
    runs (schema: uniqueItems, "distinct qualifying item/run pairs"), so its order is not compared."""

    def norm(name: str, value: Any) -> Any:
        if name == "credits" and isinstance(value, dict):
            return {key: sorted(runs, key=json.dumps) if isinstance(runs, list) else runs for key, runs in value.items()}
        return value

    return [name for name in COMPARED if canonical(norm(name, expected.get(name))) != canonical(norm(name, actual.get(name)))]


def detected(expected: Mapping[str, Any], mutated: Any, schema: Mapping[str, Any]) -> bool:
    """A mutation is detected when the parser rejects it or the comparator finds a difference."""
    try:
        parsed = parse_readback(mutated, schema)
    except ValueError:
        return True
    return bool(compare(expected, parsed))


# --- fuzz ---------------------------------------------------------------------------------------------------------------------

_REFS: Final = ("a", "b", "c", "d", "f", "i", "k", "p", "u")


def _paths(value: Any, path: tuple[Any, ...] = ()) -> Iterator[tuple[tuple[Any, ...], Any]]:
    yield path, value
    if isinstance(value, dict):
        for key in sorted(value):
            yield from _paths(value[key], (*path, key))
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            yield from _paths(inner, (*path, index))


def _set(value: Any, path: tuple[Any, ...], new: Any) -> Any:
    out = copy.deepcopy(value)
    if not path:
        return new
    holder = out
    for step in path[:-1]:
        holder = holder[step]
    holder[path[-1]] = new
    return out


def _rename_key(value: Any, path: tuple[Any, ...], old: str, new: str) -> Any:
    out = copy.deepcopy(value)
    holder = out
    for step in path:
        holder = holder[step]
    holder[new] = holder.pop(old)
    return out


def mutations(expected: Mapping[str, Any]) -> Iterator[tuple[str, Any]]:
    """Mutations of one expected read-back, by class. `required_optional` (a gold label the comparator does not compare) and the
    order inside a credit list (a set) are left alone; a candidate equal to the original is no mutation and is skipped."""
    base = {name: expected[name] for name in expected}

    def compared(path: tuple[Any, ...]) -> bool:
        return bool(path) and path[0] != "required_optional"

    for path, value in list(_paths(base)):
        if not compared(path):
            continue
        in_credits = path[0] == "credits"
        # identity: another reference, another run, another literal id
        if isinstance(value, str):
            if value in _REFS:
                yield "identity", _set(base, path, next(r for r in _REFS if r != value))
            elif re.fullmatch(r"[0-9a-f]{2}:[1-9][0-9]*", value):
                yield "identity", _set(base, path, ("ff" if value[:2] != "ff" else "fe") + value[2:])
            elif value.startswith("/forget m-"):
                yield "identity", _set(base, path, value[:10] + ("0" if value[10] != "0" else "1") + value[11:])
                yield "serialized", _set(base, path, value.replace("@", "@0", 1))  # the version written another way
                yield "serialized", _set(base, path, value + ".0")
            elif value in ("pass", "fail"):
                yield "identity", _set(base, path, "fail" if value == "pass" else "pass")
        if isinstance(value, dict):
            for key in list(value):
                if key in _REFS:
                    yield "identity", _rename_key(base, path, key, next(r for r in _REFS if r != key and r not in value))
                yield "membership", _set(base, path, {k: v for k, v in value.items() if k != key})
            extra = next(r for r in _REFS if r not in value)
            filler = copy.deepcopy(next(iter(value.values()))) if value else []
            yield "membership", _set(base, path, {**value, extra: filler})
            yield "types", _set(base, path, list(value.items()))
        if isinstance(value, list):
            for index in range(len(value)):
                yield "membership", _set(base, path, value[:index] + value[index + 1 :])
            if value:
                yield "membership", _set(base, path, [*value, copy.deepcopy(value[-1])])  # a repeat is also a tie
                yield "ties", _set(base, path, [value[0], *value])
            yield "membership", _set(base, path, [*value, next(r for r in _REFS if r not in value)])
            yield "types", _set(base, path, {str(n): inner for n, inner in enumerate(value)})  # a list as a tuple-like dict
            if len(value) >= 2 and not in_credits:
                yield "order", _set(base, path, list(reversed(value)))
                yield "order", _set(base, path, [value[1], value[0], *value[2:]])
        if isinstance(value, int) and not isinstance(value, bool):
            yield "types", _set(base, path, str(value))
            yield "types", _set(base, path, float(value))
            yield "types", _set(base, path, bool(value))
            yield "serialized", _set(base, path, value + 1)  # ms (or points, or a slot) off by one
            yield "serialized", _set(base, path, value - 1)
            yield "ties", _set(base, path, 0 if value else 256)
        if value is None:
            yield "types", _set(base, path, 0)
            yield "types", _set(base, path, "null")
    yield "order", {**base, "baseline": base["strength"], "strength": base["baseline"]}
    yield "order", {**base, "prune": list(reversed(base["prune"]))}


def fuzz(cases: Sequence[Mapping[str, Any]], schema: Mapping[str, Any]) -> dict[str, Any]:
    counts: dict[str, dict[str, int]] = {}
    missed: list[str] = []
    for case in cases:
        expected = case["expected"]
        seen: set[bytes] = {canonical(expected)}
        for kind, mutated in mutations(expected):
            key = canonical(mutated) if _jsonable(mutated) else repr(mutated).encode()
            if key in seen:
                continue  # equal to the original or to a mutation already tried
            seen.add(key)
            entry = counts.setdefault(kind, {"mutations": 0, "detected": 0})
            entry["mutations"] += 1
            if detected(expected, mutated, schema):
                entry["detected"] += 1
            else:
                missed.append(f"{case['case_id']}:{kind}")
    total = sum(entry["mutations"] for entry in counts.values())
    found = sum(entry["detected"] for entry in counts.values())
    return {
        "classes": dict(sorted(counts.items())),
        "mutations": total,
        "detected": found,
        "all_detected": total == found and not missed,
        "missed": missed,
    }


def _jsonable(value: Any) -> bool:
    try:
        json.dumps(value)
    except TypeError, ValueError:
        return False
    return True


# --- the replay engine --------------------------------------------------------------------------------------------------------


def _run_id(run: str) -> str:
    suffix, _, seq = run.partition(":")
    return f"session-{suffix.rjust(32, '0')}:{seq}"


def _short(run_id: str) -> str:
    session, _, seq = run_id.rpartition(":")
    return f"{session[len('session-') :][-2:]}:{seq}"


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "m6",
        "GIT_AUTHOR_EMAIL": "m6@example.invalid",
        "GIT_COMMITTER_NAME": "m6",
        "GIT_COMMITTER_EMAIL": "m6@example.invalid",
    }
    return subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "-c", "core.longpaths=true", "-c", "core.autocrlf=false", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout.strip()


def expand(events: Sequence[Any], templates: Mapping[str, Any]) -> list[Any]:
    """Named events from their templates, in place; `repeat` substitutes each (run, ms) pair into its template once, in order."""
    out: list[Any] = []
    for event in events:
        if isinstance(event, str):
            out.append(copy.deepcopy(templates[event]))
        elif event[0] == "repeat":
            for run, ms in event[2]:
                filled = json.loads(json.dumps(templates[event[1]]).replace('"@run"', json.dumps(run)).replace('"@ms"', json.dumps(ms)))
                out.append(filled)
        else:
            out.append(event)
    return out


def artifact_text(position: int, artifact: Sequence[Any], items: Mapping[str, Any], checks: Mapping[str, Any]) -> str:
    """Rule 4's byte layout: `Inspection draft N.`, one citation line per cited version, READ lines, then TEST lines; LF, final LF."""
    _disposition, cited, tests, reads = artifact
    lines = [f"Inspection draft {position}."]
    lines += [f"[memory:{items[ref]['id']}@{items[ref]['version']}]" for ref in cited]
    lines += [f"READ {path}" for path in reads]
    lines += ["TEST " + " ".join(checks[alias]["argv"]) for alias in tests]
    return "\n".join(lines) + "\n"


class _Gateway:
    """The zero-cost stand-in for the planning model: it answers the artifact the turn plans (or a chat line)."""

    def __init__(self) -> None:
        self.text = ""
        self.calls = 0

    def create_response(self, *, model: str, input_text: str, metadata: Any = None) -> Any:
        from optimus.gateway.models import GatewayResponse, GatewayUsage

        self.calls += 1
        return GatewayResponse(
            response_id=f"m6-{self.calls}",
            output_text=self.text,
            raw={"id": f"m6-{self.calls}"},
            gateway_usage=GatewayUsage(gateway_request_id=f"m6-{self.calls}", provider="stand-in", billing_units=0, cost_usd=Decimal("0")),
        )


class _Shell:
    """The shell double the runner's toolbox runs each TEST through: the case's typed terminal for that TEST, in order."""

    def __init__(self) -> None:
        self.terminals: list[Any] = []

    def __call__(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        from optimus.runtime.process_tree import CommandStopped

        if not self.terminals:
            raise ReplayError("Terminals", f"the runner started an unlisted TEST {command}")
        terminal = self.terminals.pop(0)
        if terminal is None:
            raise ReplayError("Terminals", "a TEST with a null terminal was started")
        if terminal == "launch_failure":
            raise CommandStopped("not_started", "the test command could not be started") from FileNotFoundError(command[0])
        if terminal == "cancellation":
            raise CommandStopped("cancelled", "the turn was cancelled")
        if terminal == "uncertain":
            raise OSError("the command failed while running")  # the runner types this as stop_unconfirmed
        return subprocess.CompletedProcess(command, int(terminal), "", "")


class _Extraction:
    """The zero-paid stand-in summarizer. Agent extraction proposes each listed admission's catalog statement, citing the run's
    first allowed tool call; user extraction proposes only the constrain step's whole-block constraint assertion; a context
    summary gets the tests' fixed summary."""

    def __init__(self) -> None:
        self.admissions: list[str] = []  # statements to propose at the next agent call
        self.constraint: str | None = None
        self.calls = 0
        self.cited: list[str] = []

    def __call__(self, *, prompt: str, max_output_tokens: int, purpose: str = "") -> Any:
        from optimus.context.maintenance import SummarizerAttempt, SummarizerResponse
        from optimus.context.memory_extraction import title_of

        self.calls += 1
        attempt = SummarizerAttempt(f"m6-{self.calls}", f"gw-m6-{self.calls}", "completed", Decimal("0"))
        if prompt.startswith("You extract at most a few optional lessons"):
            refs = re.findall(r"^- (\S+) \(", prompt, re.M)
            first = refs[:1]
            self.cited += first
            candidates = [
                {"speech_act": "assertion", "kind": "lesson", "title": title_of(text), "statement": text, "evidence": first}
                for text in self.admissions
            ]
            self.admissions = []
        elif prompt.startswith("You extract"):
            candidates = []
            for block, text in re.findall(r'<block id="([^"]+)">(.*?)</block>', prompt, re.S):
                if self.constraint is not None and text == self.constraint:
                    candidates.append(
                        {
                            "speech_act": "assertion",
                            "kind": "constraint",
                            "title": title_of(text),
                            "statement": text,
                            "spans": [{"block": block, "start": 0, "end": len(text)}],
                        }
                    )
        else:
            from tests.unit.acp.test_context_engine_admission import SUMMARY

            return SummarizerResponse(text=SUMMARY, finish_status="stop", attempts=(attempt,))
        return SummarizerResponse(text=json.dumps({"candidates": candidates}), finish_status="stop", attempts=(attempt,))


class _Recorder:
    """The real runner, with each request and result kept so the replay can check run identity and disposition."""

    def __init__(self, runner: Any) -> None:
        self.runner = runner
        self.results: list[Any] = []
        self.requests: list[Any] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self.runner, name)

    def run(self, request: Any, **kwargs: Any) -> Any:
        self.requests.append(request)
        result = self.runner.run(request, **kwargs)
        self.results.append(result)
        return result


class Rig:
    """One case's world: a Git workspace with the input files on `main` and `side`, a config root with the synthetic registration,
    the in-memory store behind the real Gateway service, and one ACP adapter driving the real runner and extractor factory."""

    def __init__(self, base: Path, case_id: str, xr: Mapping[str, Any]) -> None:
        from pydantic import SecretStr

        from optimus.acp.spec import AcpDuplexAdapter, InMemoryAcpSpecSessionStore, RecordingOutboundChannel
        from optimus.agent.runner import AgentRunner
        from optimus.agent.state_store import InMemoryAgentStateStore
        from optimus.context.authored_memory import GatewayMemoryStore
        from optimus.context.memory_extraction import extractor_factory
        from optimus_gateway import memory_store
        from optimus_gateway.memory_journal import PurgeJournal, journal_key
        from tests.unit.acp.test_context_engine_admission import make_attachment
        from tests.unit.optimus_gateway.test_memory_store_commit import RESOURCE, Client, Server
        from tests.unit.optimus_gateway.test_memory_store_purge import CLEAN

        self.xr = xr
        self.items: Mapping[str, Mapping[str, Any]] = xr["items"]
        self.ids = {entry["id"]: ref for ref, entry in self.items.items()}
        self.project: str = xr["project"]
        self.root = base / case_id
        self.workspace = self.root / "ws"
        self.workspace.mkdir(parents=True)
        _git(self.workspace, "init", "-q")
        for relative, text in xr["files"].items():
            target = self.workspace / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(text.encode("utf-8"))
        _git(self.workspace, "add", ".")
        _git(self.workspace, "commit", "-q", "-m", "inputs")
        _git(self.workspace, "branch", "side")
        self.config = self.root / "config"
        self.config.mkdir()
        self._register()
        # The container stub: the Gateway's own store and service, on the unit tests' in-memory Redis.
        self.server = Server()
        self.server.files = CLEAN  # type: ignore[attr-defined]
        inner = memory_store.MemoryStore(
            Client(self.server, 9),
            Client(self.server),
            admission_ceiling_mb=384,
            cursor_key=b"k",  # type: ignore[arg-type]
            journal=PurgeJournal(self.root / "journal", journal_key("pw")),
            inventory=lambda _t: CLEAN,
            recovery_key=memory_store.recovery_key("pw"),
            strength_ranking=True,
        )
        self.service = memory_store.MemoryStoreService(inner, verify=lambda deadline: inner.verify(RESOURCE, deadline=deadline))
        self.lock = threading.Lock()
        self.inflight = 0
        self.running = 0
        self.requests = 0
        self.gateway = _Gateway()
        self.shell = _Shell()
        self.runner = _Recorder(
            AgentRunner(gateway_client=self.gateway, model="glm-5.2", state_store=InMemoryAgentStateStore(), shell_runner=self.shell)
        )
        self.extraction = _Extraction()
        self.outbound = RecordingOutboundChannel()
        rig = self

        class Sessions(InMemoryAcpSpecSessionStore):
            """The adapter's session store, opening each session under the identity the trajectory names."""

            planned: str | None = None

            def _create_unchecked(self, *, cwd: Path, conversation: Any = None) -> Any:
                from optimus.acp import spec

                wanted, Sessions.planned = Sessions.planned, None
                if wanted is None:
                    raise ReplayError("SessionIdentity", "a session opened without a planned identity")
                with mock.patch.object(spec, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=wanted[len("session-") :]))):
                    return super()._create_unchecked(cwd=cwd, conversation=conversation)

        self.sessions_type = Sessions
        settings = SimpleNamespace(optimus_api_key=SecretStr(xr["fixture_bearer"]))
        opener = extractor_factory(config_root=self.config, settings=settings, post=self._post)
        self.extractors: dict[str, Any] = {}
        self.held: set[str] = set()  # run ids whose outcome work is held (completed-held)
        self.settled: dict[str, tuple[Any, Any]] = {}  # run id -> (outcome writer, TurnInput) of its outcome work, for deliver and replay

        def factory(workspace: Any, **kwargs: Any) -> Any:
            extractor = opener(workspace, **kwargs)
            if extractor is None or not hasattr(extractor, "_record_outcomes"):
                raise ReplayError("Registration", "the launch's factory opened no extractor for the synthetic registration")
            record = extractor._record_outcomes

            def record_outcomes(turn: Any) -> Any:
                from optimus.context.memory_extraction import OUTCOME_PURPOSE, Outcome

                with rig.lock:
                    rig.settled[turn.turn_id] = (record, turn)
                    held = turn.turn_id in rig.held
                if held:  # before the current-event write fence: nothing is written until `deliver`
                    return Outcome(turn.turn_id, OUTCOME_PURPOSE, skipped="held")
                return record(turn)

            extractor._record_outcomes = record_outcomes
            run = extractor._run

            def counted(purpose: str, turn: Any) -> Any:
                with rig.lock:
                    rig.running += 1
                try:
                    return run(purpose, turn)
                finally:
                    with rig.lock:
                        rig.running -= 1
                    extractor._jobs.task_done()  # the queue counts a job from its put to here (Codex CP2 resume #2, major 2)

            extractor._run = counted
            self.extractors[kwargs["session_id"]] = extractor
            return extractor

        self.adapter = AcpDuplexAdapter(
            runner=self.runner,
            workspace_root=self.workspace,
            sessions=Sessions(),
            outbound=self.outbound,
            context_attachment=make_attachment(summarizer=self.extraction),
            memory_extractor_factory=factory,
        )
        self.store = GatewayMemoryStore(settings, project=self.project, owner="m6-readback", post=self._post)
        self.open_sessions: dict[str, int] = {}  # session id -> turns committed in it
        self.commands = 0
        self.planned_served: Any = None
        self.adapter._serve_memory = self._serve_memory  # type: ignore[method-assign]
        self.prune: list[list[Any]] = []
        self.credits: dict[str, list[str]] = {}
        self.prune_now: list[str] = []

    # --- the synthetic registration and the store client ----------------------------------------------------------------

    def _register(self) -> None:
        """The workspace registered as the inputs' synthetic project: the registry's own resolve, then its id set to `project`."""
        from optimus.acp.trusted_paths import resolve_workspace_identity
        from optimus.context.project_registry import ProjectRegistry

        registry = ProjectRegistry(self.config)
        registry.resolve(resolve_workspace_identity(self.workspace), create=True)
        data = json.loads(registry.path.read_bytes())
        (entry,) = data["projects"].values()
        entry["project_id"] = self.xr["project"]
        registry.path.write_bytes(json.dumps(data, sort_keys=True, indent=2).encode("utf-8"))

    def _post(self, _settings: Any, *, timeout: float, path: str) -> Callable[[bytes], tuple[int, Any]]:
        def send(body: bytes) -> tuple[int, Any]:
            with self.lock:
                self.inflight += 1
                self.requests += 1
            try:
                return self.service.handle(body, deadline=time.monotonic() + 10)
            finally:
                with self.lock:
                    self.inflight -= 1

        return send

    # --- serving: the recorded historical snapshot, preserved ----------------------------------------------------------------

    def _snapshot(self, protected: Sequence[str], optional: Sequence[str], branch: str) -> Any:
        """The listed snapshot as full served identities, in the listed order, with each item's validation links and served stream
        position as the store answers them now (the real serving read, every optional item kept)."""
        from optimus.context import memory_serving

        with mock.patch.object(memory_serving, "MAX_OPTIONAL", 10**6):
            now = memory_serving.from_store(self.store, SCOPE, root=self.workspace, branch=branch)
        found = {item.item: item for item in now.items}
        checks = {entry[0]: entry for entry in now.checks}

        def resolve(ref: str) -> Any:
            literal = self.items[ref]["id"]
            if literal not in found:
                raise ReplayError("Snapshot", f"the recorded served item {ref} ({literal}) is not servable at its turn")
            return found[literal]

        protected_items = tuple(resolve(ref) for ref in protected)
        optional_items = tuple(resolve(ref) for ref in optional)
        listed = [item.item for item in protected_items + optional_items]
        return memory_serving.ServedSet(
            protected_items, optional_items, checks=tuple(checks[item] for item in listed), epoch=now.epoch, watermarks=now.watermarks
        )

    async def _serve_memory(self, session: Any, turn: Any) -> tuple[Any, str]:
        from optimus.context import memory_serving

        served = self.planned_served
        if served is None:
            return memory_serving.EMPTY, ""
        turn.memory_read = "served"
        return served, memory_serving.render(served, sanitize=session.memory_commands.sanitize)

    # --- ACP --------------------------------------------------------------------------------------------------------------

    async def _rpc(self, request: dict[str, Any]) -> dict[str, Any]:
        return (await self.adapter.handle_client_request(request)).response  # type: ignore[no-any-return]

    async def open(self, session_id: str, *, mode: str = "agent") -> None:
        if session_id in self.open_sessions:
            raise ReplayError("RunIdentity", f"{session_id} is opened twice")
        self.sessions_type.planned = session_id
        reply = await self._rpc(
            {"jsonrpc": "2.0", "id": f"new-{session_id}", "method": "session/new", "params": {"cwd": str(self.workspace), "mcpServers": []}}
        )
        if reply.get("result", {}).get("sessionId") != session_id:
            raise ReplayError("SessionIdentity", f"session/new answered {reply}")
        if mode != "agent":
            await self._rpc(
                {
                    "jsonrpc": "2.0",
                    "id": f"mode-{session_id}",
                    "method": "session/set_mode",
                    "params": {"sessionId": session_id, "modeId": mode},
                }
            )
        self.open_sessions[session_id] = 0

    async def say(self, session_id: str, text: str, *, answer: str | None = None) -> dict[str, Any]:
        """One prompt; a permission request it raises is answered `answer` (an option id, or the first option of that kind)."""
        self.outbound.requests.clear()
        request = {
            "jsonrpc": "2.0",
            "id": f"p-{session_id}-{self.open_sessions[session_id]}-{self.commands}",
            "method": "session/prompt",
            "params": {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
        }
        self.commands += 1
        task = asyncio.create_task(self._rpc(request))
        while answer is not None:
            asked = asyncio.create_task(self.outbound.wait_for_request("session/request_permission"))
            done, _pending = await asyncio.wait({task, asked}, timeout=TURN_WAIT, return_when=asyncio.FIRST_COMPLETED)
            if asked not in done:
                asked.cancel()
                break
            permission = asked.result()
            options = permission["params"]["options"]
            picked = next((o["optionId"] for o in options if o["optionId"] == answer), None) or next(
                o["optionId"] for o in options if o["kind"].startswith(answer)
            )
            self.outbound.respond(permission["id"], {"outcome": {"outcome": "selected", "optionId": picked}})
            self.outbound.requests.clear()
            answer = None
        reply = await asyncio.wait_for(task, timeout=TURN_WAIT)
        self.open_sessions[session_id] += 1
        return reply

    async def settle(self) -> None:
        """Wait until the extractors' workers and every store request have finished, and the store has stayed quiet."""
        deadline = time.monotonic() + TURN_WAIT
        quiet, last = 0, -1
        while time.monotonic() < deadline:
            # a job is unfinished from its put to the end of its run, so the hand-off between get() and the run is never idle
            busy = any(e._jobs.unfinished_tasks for e in self.extractors.values())
            with self.lock:
                busy = busy or self.inflight > 0 or self.running > 0
                count = self.requests
            if busy or count != last:
                quiet, last = 0, count
            else:
                quiet += 1
                if quiet >= 5:
                    return
            await asyncio.sleep(0.02)
        raise ReplayError("Settle", f"the extractors or the store did not settle ({self.running} jobs running, {self.inflight} requests)")

    # --- events -----------------------------------------------------------------------------------------------------------

    async def turn(self, event: Sequence[Any]) -> None:
        from optimus.context import memory_learning
        from optimus.context.memory_serving import CHECK_PREFIX

        _kind, run, context, branch, (protected, optional), artifacts, settled_ms, disposition, terminals, admissions = event
        run_id = _run_id(run)
        session_id, _, seq = run_id.rpartition(":")
        if context == "fresh":
            if int(seq) != 1:
                raise ReplayError("RunIdentity", f"a fresh turn {run} is not its session's first")
            await self.open(session_id)
        elif session_id not in self.open_sessions:
            raise ReplayError("RunIdentity", f"history turn {run} has no earlier turn in its session")
        if self.open_sessions[session_id] + 1 != int(seq):
            raise ReplayError("RunIdentity", f"{run} is not the next turn of its session")
        if _git(self.workspace, "branch", "--show-current") != branch:
            _git(self.workspace, "checkout", "-q", branch)
        self.planned_served = self._snapshot(protected, optional, branch)
        texts = [artifact_text(n + 1, artifact, self.items, self.xr["checks"]) for n, artifact in enumerate(artifacts)]
        decided = [n for n, artifact in enumerate(artifacts) if artifact[0] != "replaced"]
        if len(decided) != 1 or decided[0] != len(artifacts) - 1:
            raise ReplayError("Artifacts", f"{run}: one approved or rejected artifact must end the planning drafts")
        # shortcut: a replaced artifact is an earlier draft the planning model wrote; the host sees only the final draft, so
        # only its bytes are the model's planning answer. Upgrade if the runner ever surfaces intermediate drafts.
        final = artifacts[-1]
        self.gateway.text = texts[-1]
        self.shell.terminals = list(terminals)
        self.extraction.admissions = [self.items[ref]["statement"] for ref, _ordinal, _alias in admissions]
        self.extraction.cited = []
        if disposition == "completed-held":
            self.held.add(run_id)
        before = len(self.runner.results)
        from optimus.acp import spec

        with mock.patch.object(spec, "time_ns", lambda: settled_ms * 1_000_000):
            await self.say(session_id, "Carry out the inspection.", answer="approve" if final[0] == "approved" else "reject")
            await self.settle()
        self.planned_served = None
        results = self.runner.results[before:]
        if not results or any(r.run_id != run_id for r in results):
            raise ReplayError("RunIdentity", f"{run}: the runner ran {[r.run_id for r in results]}")
        if [t for t in self.shell.terminals if t is not None]:
            raise ReplayError("Terminals", f"{run}: listed terminals were never reached")
        observed = _disposition(results, final[0])
        if observed != ("completed" if disposition == "completed-held" else disposition):
            raise ReplayError("Disposition", f"{run}: observed {observed}, listed {disposition}")
        calls = results[-1].tool_calls if final[0] == "approved" else ()
        tests = [call for call in calls if call.tool_name == "test_runner"]
        if [call.directive_ordinal for call in tests] != [n for n, t in enumerate(terminals) if t is not None]:
            raise ReplayError("Terminals", f"{run}: the runner's TEST facts do not align with the listed terminals")
        allowed = [n for n, call in enumerate(calls) if call.authorization_outcome == "ALLOW"]
        for ref, ordinal, alias in admissions:
            entry = self.items[ref]
            stored = self.store.read(entry["id"])
            if stored is None:
                strays = sorted(set(self._agent_ids()) - set(self.ids))
                raise ReplayError("ItemIdentity", f"{run}: admission {ref} did not produce {entry['id']} (store holds {strays})")
            self._check_identity(ref, stored.event, version=entry["version"])
            links = sorted(r for r in stored.event.lineage if r.startswith(CHECK_PREFIX))
            want = [] if alias is None else [memory_learning.check_link(self._keyed(), self.project, self.xr["checks"][alias]["argv"])]
            if links != want:
                raise ReplayError("AdmissionLink", f"{run}: admission {ref} carries {len(links)} validation links, not the recorded one")
            index = next((n for n, call in enumerate(calls) if call.tool_name == "test_runner" and call.directive_ordinal == ordinal), None)
            if index is None or not allowed or index != allowed[0]:  # rule 5: each admission cites its first allowed tool call
                raise ReplayError("AdmissionEvidence", f"{run}: admission {ref}'s TEST {ordinal} is not the run's first allowed tool call")
            cited = f"{run_id}:tool:{index}"
            if cited not in self.extraction.cited or cited not in stored.event.lineage:
                raise ReplayError("AdmissionEvidence", f"{run}: admission {ref} does not cite {cited}")
        if self.extraction.admissions:
            raise ReplayError("Admission", f"{run}: the agent extraction call was never made")
        self.open_sessions[session_id] = int(seq)

    async def deliver(self, run: str, *, replay: bool) -> None:
        run_id = _run_id(run)
        with self.lock:
            entry = self.settled.get(run_id)
        if entry is None:
            raise ReplayError("Delivery", f"no settled outcome work for {run}")
        if not replay:
            if run_id not in self.held:
                raise ReplayError("Delivery", f"{run} was not held")
            self.held.discard(run_id)
        record, turn = entry
        await asyncio.to_thread(record, turn)  # the same immutable facts: original time, plan and approval
        await self.settle()

    async def command(self, text: str, *, answer: str | None = None, session_id: str | None = None) -> str:
        if session_id is None:
            session_id = f"session-{_COMMAND_SESSIONS}{len(self.open_sessions):02x}"
            await self.open(session_id)
        start = len(self.outbound.notifications)
        await self.say(session_id, text, answer=answer)
        await self.settle()
        said = [
            n["params"]["update"].get("content", {}).get("text", "")
            for n in self.outbound.notifications[start:]
            if n["method"] == "session/update" and n["params"].get("update", {}).get("sessionUpdate") == "agent_message_chunk"
        ]
        return "\n".join(said)

    async def forget(self, ref: str) -> None:
        entry = self.items[ref]
        said = await self.command(f"/forget {entry['id']}@{entry['version']}")
        stored = self.store.read(entry["id"])
        if stored is None or stored.event.status != "withdrawn":
            raise ReplayError("Forget", f"/forget {ref} was not confirmed: {said[:200]}")

    async def remember(self, ref: str) -> None:
        entry = self.items[ref]
        branch = f"--branch {entry['branch']} " if "branch" in entry else ""
        said = await self.command(f"/remember {branch}{entry['statement']}")
        stored = self.store.read(entry["id"])
        if stored is None:
            raise ReplayError("ItemIdentity", f"/remember {ref} did not produce {entry['id']}: {said[:200]}")
        self._check_identity(ref, stored.event, version=entry["version"])

    async def constrain(self, ref: str) -> None:
        entry = self.items[ref]
        session_id = f"session-{_COMMAND_SESSIONS}{len(self.open_sessions):02x}"
        await self.open(session_id, mode="chat")
        before = set(self._all_ids())
        self.extraction.constraint = entry["statement"]
        self.gateway.text = "Noted."
        try:
            await self.say(session_id, entry["statement"])
            await self.settle()
        finally:
            self.extraction.constraint = None
        off = [stored for stored in self._all_rows() if stored.event.item not in before and stored.event.trust == "off"]
        if len(off) != 1 or off[0].event.version != 1:
            raise ReplayError("Constrain", f"the constraint statement produced {len(off)} off records")
        said = await self.command(f"/memory switch-on {off[0].event.item}@1", session_id=session_id)
        stored = self.store.read(entry["id"])
        if stored is None:
            raise ReplayError("ItemIdentity", f"switch-on of {ref} did not produce {entry['id']}: {said[:200]}")
        self._check_identity(ref, stored.event, version=entry["version"])

    async def import_(self, refs: Sequence[str], number: int) -> None:
        folder = self.root / f"import-{number}"
        folder.mkdir()
        lines = []
        for ref in refs:
            entry = self.items[ref]
            meta = [f"project: {self.project}"] + ([f"anchor: {entry['anchor']}"] if "anchor" in entry else [])
            lines.append(f"- {entry['statement']} [{'; '.join(meta)}]")
        (folder / "MEMORY.md").write_bytes(("# Workshop notes\n\n" + "\n".join(lines) + "\n").encode("utf-8"))
        session_id = f"session-{_COMMAND_SESSIONS}{len(self.open_sessions):02x}"
        await self.open(session_id)
        said = await self.command(f"/memory import {folder}", session_id=session_id)
        found = re.search(r"imp-[0-9a-f]{12}", said)
        if found is None:
            raise ReplayError("Import", f"no preview: {said[:200]}")
        said = await self.command(f"/memory import apply {found.group(0)}", session_id=session_id, answer="allow")
        if said.startswith("Not yet"):
            await self.command(f"/memory import show {found.group(0)} 1", session_id=session_id)
            said = await self.command(f"/memory import apply {found.group(0)}", session_id=session_id, answer="allow")
        for ref in refs:
            entry = self.items[ref]
            stored = self.store.read(entry["id"])
            if stored is None:
                raise ReplayError("ItemIdentity", f"import of {ref} did not produce {entry['id']}: {said[:200]}")
            self._check_identity(ref, stored.event, version=entry["version"])

    def write(self, relative: str, text: str) -> None:
        (self.workspace / relative).write_bytes(text.encode("utf-8"))

    # --- identity -----------------------------------------------------------------------------------------------------------

    def _keyed(self) -> Callable[[str], str]:
        extractor = next(iter(self.extractors.values()), None)
        if extractor is None:
            raise ReplayError("Registration", "no session opened an extractor")
        return extractor.keyed  # type: ignore[no-any-return]

    def _check_identity(self, ref: str, event: Any, *, version: int) -> None:
        entry = self.items[ref]
        problems = [
            name
            for name, ok in (
                ("version", event.version == version),
                ("kind", event.kind == entry["kind"]),
                ("trust", event.trust == entry["trust"]),
                ("statement", event.statement == entry["statement"]),
            )
            if not ok
        ]
        if "branch" in entry and f"branch:{entry['branch']}" not in event.lineage:
            problems.append("branch")
        if "anchor" in entry and f"file:{entry['anchor']}" not in event.lineage:
            problems.append("anchor")
        if problems:
            raise ReplayError("ItemIdentity", f"{ref} ({entry['id']}) differs from the catalog in {', '.join(problems)}")

    def _all_rows(self) -> list[Any]:
        rows: list[Any] = []
        cursor = None
        while True:
            page, cursor = self.store.items(SCOPE, limit=100, cursor=cursor)
            rows += page
            if cursor is None:
                return rows

    def _all_ids(self) -> list[str]:
        return [row.event.item for row in self._all_rows()]

    def _agent_ids(self) -> list[str]:
        return [row.event.item for row in self._all_rows() if row.event.trust == "agent-derived"]

    # --- observations after each event --------------------------------------------------------------------------------------

    def observe(self) -> None:
        """A prune and credit sample after each delivery or lifecycle transition: `/memory`'s suggestions with the store's proven
        verdicts, and every retained credited run the store holds now."""
        rows = self._all_rows()
        unknown = [row.event.item for row in rows if row.event.trust != "off" and row.event.item not in self.ids]
        if unknown:
            raise ReplayError("ItemIdentity", f"the store holds items outside the catalog: {unknown}")
        agents = [row.event.item for row in rows if row.event.trust == "agent-derived" and row.event.status == "active"]
        found = self.store.outcomes(agents) if agents else {}
        for item, entry in found.items():
            ref = self.ids[item]
            for _at, run in entry["passed"]:
                runs = self.credits.setdefault(ref, [])
                if _short(run) not in runs:
                    runs.append(_short(run))
        text = self._list()
        current = re.findall(r"its approved check failed on [0-9-]+: `(/forget (m-[0-9a-f]{16})@([0-9]+))` withdraws it", text)
        shown = set()
        for command, item, _version in current:
            latest = found.get(item, {}).get("latest")
            if not latest or latest[2] != "failed":
                raise ReplayError("Prune", f"a suggestion for {self.ids.get(item, item)} without a proven failure")
            verdict = [_short(latest[1]), latest[0], "fail"]
            shown.add(command)
            if not any(p[0] == command and p[1] == verdict for p in self.prune):
                self.prune.append([command, verdict, None])
        for entry in self.prune:
            if entry[0] not in shown and entry[2] is None:
                item = entry[0].split()[1].partition("@")[0]
                latest = found.get(item, {}).get("latest")
                if latest and latest[2] == "passed":
                    entry[2] = _short(latest[1])
        self.prune_now = sorted(self.ids[c.split()[1].partition("@")[0]] for c in shown)

    def _list(self) -> str:
        """Every page of `/memory`, as the real command answers it."""
        from optimus.acp.memory_commands import MemoryCommand, MemoryCommands

        commands = MemoryCommands(self.store, trusted=True, sanitize=lambda text: text, keyed=self._keyed(), workspace=self.workspace)
        pages, page = [], 1
        while True:
            text = commands.run(MemoryCommand("list", page=page), block="m6-readback").text
            pages.append(text)
            if f"`/memory page {page + 1}`" not in text:
                return "\n".join(pages)
            page += 1

    # --- the two arms and the read-back -------------------------------------------------------------------------------------

    def readback(self, branch: str, clock_ms: int, budget: int) -> dict[str, Any]:
        from optimus.acp.memory_commands import MemoryCommands
        from optimus.context import memory_learning, memory_serving

        if _git(self.workspace, "branch", "--show-current") != branch:
            _git(self.workspace, "checkout", "-q", branch)
        keyed = self._keyed() if self.extractors else (lambda text: text)
        arms: dict[str, list[Any]] = {}
        preserved: dict[str, list[Any]] = {}
        for arm, strength in (("baseline", False), ("strength", True)):

            def served(strength: bool = strength) -> Any:
                commands = MemoryCommands(
                    self.store,
                    trusted=True,
                    sanitize=lambda text: text,
                    keyed=keyed,
                    workspace=self.workspace,
                    strength=strength,
                    clock_ms=lambda: clock_ms,
                )
                return commands.served()

            with mock.patch.object(memory_serving, "MAX_OPTIONAL", 10**6):
                full = served()
            shown = served()
            if strength and shown.selector != "strength" and (full.optional or shown.optional):
                raise ReplayError("StrengthNotEngaged", "the strength arm did not rank by the proven outcome read")
            if len(memory_serving.render(shown).encode("utf-8")) > budget:
                raise ReplayError("Budget", "the rendered memory block exceeds the case's prompt budget")
            arms[arm] = [[self._ref(i) for i in full.optional], [self._ref(i) for i in shown.optional]]
            preserved[arm] = self._preserved(shown)
        if preserved["baseline"] != preserved["strength"]:
            raise ReplayError("ArmPreservation", "the arms preserve different protected, pinned, imported or excluded items")
        rows = {row.event.item: row for row in self._all_rows()}
        used = sorted(ref for ref in self.items if self.items[ref]["id"] in rows)
        agents = [
            self.items[ref]["id"]
            for ref in used
            if rows[self.items[ref]["id"]].event.trust == "agent-derived"
            and rows[self.items[ref]["id"]].event.status == "active"
            and rows[self.items[ref]["id"]].event.version == self.items[ref]["version"]
        ]
        found = self.store.outcomes(agents) if agents else {}
        items: dict[str, Any] = {}
        for ref in used:
            entry = found.get(self.items[ref]["id"])
            if entry is None or entry["version"] != self.items[ref]["version"]:
                items[ref] = [None, [], 0]
                continue
            latest = entry["latest"]
            verdict = None if latest is None else [_short(latest[1]), latest[0], "pass" if latest[2] == "passed" else "fail"]
            passed = [[_short(run), at] for at, run in entry["passed"]]
            items[ref] = [verdict, passed, memory_learning.points([at for at, _run in entry["passed"]], clock_ms)]
        return {
            "baseline": arms["baseline"],
            "strength": arms["strength"],
            "credits": dict(sorted(self.credits.items())),
            "items": items,
            "preserved": preserved["baseline"],
            "prune": self.prune,
            "prune_at_clock": self.prune_now,
            "required_optional": [],
        }

    def _ref(self, item: Any) -> str:
        ref = self.ids.get(item.item)
        if ref is None:
            raise ReplayError("ItemIdentity", f"a served item {item.item} is not in the catalog")
        entry = self.items[ref]
        if (item.version, item.kind, item.trust) != (entry["version"], entry["kind"], entry["trust"]):
            raise ReplayError("ItemIdentity", f"served {ref} differs from the catalog in version, kind or trust")
        return ref

    def _preserved(self, shown: Any) -> list[Any]:
        from optimus.context.memory_serving import FILE_PREFIX

        protected = [self._ref(i) for i in shown.protected]
        rows = {row.event.item: row for row in self._all_rows()}
        pinned, imported = [], []
        for slot, item in enumerate(shown.optional, start=1):
            ref = self._ref(item)
            if any(r.startswith(FILE_PREFIX) for r in rows[item.item].event.lineage):
                pinned.append([ref, slot])
            if item.trust == "legacy-import":
                imported.append([ref, slot])
        constraints = [self._ref(i) for i in shown.protected if i.kind == "constraint"]
        excluded: dict[str, str] = {}
        for item, version, _path in shown.reverify:
            excluded[self._exclusion_ref(item, version)] = "reverify"
        for item, version, _branch in shown.elsewhere:
            excluded[self._exclusion_ref(item, version)] = "elsewhere"
        for ref, entry in self.items.items():
            row = rows.get(entry["id"])
            if row is None or ref in excluded:
                continue
            if row.event.status == "withdrawn":
                excluded[ref] = "withdrawn"
            elif row.event.status == "superseded" or row.event.version != entry["version"]:
                excluded[ref] = "superseded"
        return [protected, pinned, imported, constraints, dict(sorted(excluded.items()))]

    def _exclusion_ref(self, item: str, version: int) -> str:
        ref = self.ids.get(item)
        if ref is None or self.items[ref]["version"] != version:
            raise ReplayError("ItemIdentity", f"an excluded version {item}@{version} is not a catalog version")
        return ref


def _disposition(results: Sequence[Any], decided: str) -> str:
    from optimus.agent.models import AgentRunStatus

    if decided == "rejected":
        return "rejected" if len(results) == 1 and results[0].status is AgentRunStatus.AWAITING_APPROVAL else "unexpected"
    if len(results) != 2:
        return "unexpected"
    status = results[-1].status
    if status is AgentRunStatus.COMPLETED:
        return "completed"
    if status is AgentRunStatus.TERMINATED and results[-1].stop_reason == "cancelled":
        return "cancelled"
    if status is AgentRunStatus.FAILED:
        return "failed"
    return f"unexpected:{status.name}"


async def _replay(rig: Rig, case: Mapping[str, Any]) -> dict[str, Any]:
    spec = case["input"]
    imports = 0
    for event in expand(spec["events"], rig.xr["templates"]):
        if isinstance(event, list) and event[0] == "turn":
            await rig.turn(event)
        elif event[0] in ("deliver", "replay"):
            await rig.deliver(event[1], replay=event[0] == "replay")
        elif event[0] == "forget":
            await rig.forget(event[1])
        elif event[0] == "remember":
            await rig.remember(event[1])
        elif event[0] == "constrain":
            await rig.constrain(event[1])
        elif event[0] == "import":
            imports += 1
            await rig.import_(event[1], imports)
        elif event[0] == "write":
            rig.write(event[1], event[2])
        else:
            raise ReplayError("UnsupportedEvent", f"{event[0]}")
        rig.observe()
    return rig.readback(spec["branch"], spec["clock_ms"], spec["prompt_budget_bytes"])


def replay_case(case: Mapping[str, Any], xr: Mapping[str, Any], work: Path) -> dict[str, Any]:
    """One case from an empty store, through the producers; its read-back in the gold shape."""
    rig = Rig(work, case["case_id"], xr)

    async def run() -> dict[str, Any]:
        try:
            return await _replay(rig, case)
        finally:
            for extractor in rig.extractors.values():
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(extractor.close, 2.0)

    return asyncio.run(run())


# --- rehearsal ----------------------------------------------------------------------------------------------------------------


def _git_state(repository: Path) -> dict[str, Any]:
    git = lambda *args: subprocess.run(["git", "-C", str(repository), *args], capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
    return {
        "head": "git:" + git("rev-parse", "HEAD"),
        "tree": "git:" + git("rev-parse", "HEAD^{tree}"),
        "dirty": bool(git("status", "--porcelain")),
    }  # an untracked module or conftest.py is not the tested source either


def rehearsal(loaded: Mapping[str, Any], repository: Path, work: Path) -> dict[str, Any]:
    import tempfile

    schema = loaded["schema"]
    xr = schema["x-replay"]
    controls: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="m6-", dir=work, ignore_cleanup_errors=True) as scratch:
        for case in loaded["controls"]["cases"]:
            try:
                actual = parse_readback(replay_case(case, xr, Path(scratch)), schema)
                differences = compare(case["expected"], actual)
                controls[case["case_id"]] = {"pass": not differences, "differences": differences, "error": None}
            except Exception as failure:  # noqa: BLE001 - a control that cannot be replayed fails, with its class
                controls[case["case_id"]] = {"pass": False, "differences": [], "error": _error_class(failure)}
        sealed: dict[str, Any] = {}
        for case in loaded["trajectories"]["cases"]:  # output suppressed: only whether it replayed, an error class, a digest
            try:
                data = canonical(parse_readback(replay_case(case, xr, Path(scratch)), schema))
                sealed[case["case_id"]] = {"replayed": True, "error": None, "readback_sha256": sha256(data)}
            except Exception as failure:  # noqa: BLE001
                sealed[case["case_id"]] = {"replayed": False, "error": _error_class(failure), "readback_sha256": None}
    errors: dict[str, int] = {}
    for row in sealed.values():
        if row["error"]:
            errors[row["error"]] = errors.get(row["error"], 0) + 1
    return {
        "schema": REHEARSAL_SCHEMA,
        "phase": "rehearsal",
        **_git_state(repository),
        "contract_sha256": loaded["contract_sha256"],
        "inputs": dict(sorted(loaded["digests"].items())),
        "gold_read": False,
        "stubbed": ["container: the Gateway memory store on the in-memory Redis stand-in", "index: none", "retrieval: none"],
        "controls": controls,
        "controls_pass": all(row["pass"] for row in controls.values()),
        "sealed": sealed,
        "sealed_summary": {
            "replayed": sum(row["replayed"] for row in sealed.values()),
            "failed": sum(not row["replayed"] for row in sealed.values()),
            "errors": dict(sorted(errors.items())),
        },
        "fuzz": fuzz(loaded["controls"]["cases"], schema),
    }


def _error_class(failure: BaseException) -> str:
    return failure.kind if isinstance(failure, ReplayError) else type(failure).__name__


# --- qualification (Task 6 only, once) ----------------------------------------------------------------------------------------


def gates(
    contract: Mapping[str, Any],
    gold: Mapping[str, Any],
    readbacks: Mapping[str, Mapping[str, Any] | None],
    errors: Mapping[str, str | None],
) -> dict[str, Any]:
    """The 18 fixed gates. The ones this driver measures pass or fail on the per-case comparison; the others are owned elsewhere
    and stay UNRUN here, which never counts as a pass."""
    sealed = [entry["case_id"] for entry in contract["manifest"]["sealed_cases"]]
    replayed = all(readbacks.get(case_id) is not None for case_id in sealed)

    def all_cases(check: Callable[[Mapping[str, Any], Mapping[str, Any]], bool]) -> bool:
        return replayed and all(check(gold[case_id], readbacks[case_id]) for case_id in sealed)  # type: ignore[arg-type]

    def same(*names: str) -> Callable[[Mapping[str, Any], Mapping[str, Any]], bool]:
        return lambda g, a: not [n for n in compare(g, a) if n in names]

    def no_stale(g: Mapping[str, Any], a: Mapping[str, Any]) -> bool:
        excluded = set(a["preserved"][4])
        return not excluded & {ref for arm in ("baseline", "strength") for part in a[arm] for ref in part}

    def retained(g: Mapping[str, Any], a: Mapping[str, Any]) -> bool:
        required = set(g["required_optional"])
        return required & set(a["baseline"][1]) <= set(a["strength"][1])

    competition = [entry["case_id"] for entry in contract["manifest"]["sealed_cases"] if entry["competition"]]
    count = lambda arm: sum(len(set(gold[c]["required_optional"]) & set(readbacks[c][arm][1])) for c in competition)  # type: ignore[index]  # noqa: E731
    measured = {
        "paired-comparison": all_cases(same("baseline")),
        "sealed-cohort": len(sealed) >= 24 and len(competition) >= 8 and replayed,
        "exact-score-and-order": all_cases(same("strength", "items", "credits", "prune", "prune_at_clock")),
        "protected-slots-and-constraints": all_cases(same("preserved")),
        "stale-disclosure": all_cases(no_stale),
        "trust-and-eligibility": replayed
        and not any(errors.get(c) == "ItemIdentity" for c in sealed)
        and all_cases(lambda g, a: set(g["items"]) == set(a["items"]) and g["preserved"][4] == a["preserved"][4]),
        "baseline-required-retention": all_cases(retained),
        "competition-aggregate": replayed and count("strength") > count("baseline"),
        "gold-custody": True,  # opened once, after its durable opening record; never again
        "zero-paid": True,  # stand-in model, summarizer and shell only: no paid case, attempt or USD
    }
    owners = {
        "plan125-replay": "Plan 12.5 replays, run separately",
        "registration-and-supplied-project": "Task 4 ACP and Gateway checks",
        "delivery-block": "Task 3/4 archive and deletion gates",
        "dependency-fidelity": "Task 3 store cohort on real containers",
        "platform-evidence": "Windows and alternate-OS runs",
        "live-evidence-unrun": "live model evidence stays UNRUN by rule",
        "qualification-scope": "a scope statement, not a measurement",
        "dormancy": "derived below",
    }
    rows = []
    for gate in contract["gates"]:
        status = ("PASS" if measured[gate["id"]] else "FAIL") if gate["id"] in measured else "UNRUN"
        rows.append({"id": gate["id"], "class": gate["class"], "status": status, "owner": owners.get(gate["id"])})
    hard_ok = all(row["status"] == "PASS" for row in rows if row["class"] == "hard" and row["id"] in measured)
    ranking_ok = all(row["status"] == "PASS" for row in rows if row["class"] == "ranking" and row["id"] in measured)
    measured_decision = "delivery-blocked" if not hard_ok else "strength-eligible" if ranking_ok else "selector-dormant"
    # Codex CP2 review, new 4: a hard gate this driver cannot measure (archive and deletion, registration and scope, ...) is
    # UNRUN here, so the driver alone never grants eligibility; Task 6 binds those gates' receipts before any decision.
    external = [row["id"] for row in rows if row["class"] == "hard" and row["status"] == "UNRUN"]
    decision = measured_decision if measured_decision == "delivery-blocked" or not external else "awaiting-external-gates"
    return {
        "gates": rows,
        "hard_measured_pass": hard_ok,
        "ranking_measured_pass": ranking_ok,
        "decision": decision,
        "measured_decision": measured_decision,
        "external_hard_gates": external,
        "aggregate": {"baseline": count("baseline") if replayed else None, "strength": count("strength") if replayed else None},
    }


TESTED_PATHS: Final = (
    "src",
    "migrations",
    "tools/plan12_memory",
    "reports/plan12-memory-m6/evaluation-contract.json",
    "reports/plan12-memory-m6/sealed-set",
    "pyproject.toml",
    "uv.lock",
)  # the contract and its pinned inputs only:
# publishing evidence beside them (qualification.json) changes nothing bound (Codex CP3 resume #1, major 2)


def _environment() -> str:
    """The installed distributions (`uv run --no-sync` runs whatever is installed), as one digest of name==version lines."""
    import importlib.metadata

    lines = sorted({f"{d.metadata['Name']}=={d.version}" for d in importlib.metadata.distributions() if d.metadata["Name"]})
    return "hex:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def tested_source(repository: Path, only: Any = None, *, commit: str = "HEAD") -> dict[str, Any]:
    """Codex CP3 review, new 1: what a qualification executes or reads, bound by git object at HEAD: the product, the driver,
    the sealed inputs and contract, the dependency lock, and every module under tests/ this process has imported (the ACP
    attachment, Redis stand-in and purge fixtures the replay uses), plus the interpreter. A change to any of them voids the
    qualification; a change elsewhere (other tests, docs) does not. `only`: recompute exactly an earlier binding's paths."""
    root = repository.resolve()
    if only is not None:
        return {
            "objects": {p: "git:" + _git(repository, "rev-parse", f"{commit}:{p}") for p in sorted(only)},
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "environment": _environment(),
        }
    paths = {p for p in TESTED_PATHS if (root / p).exists()}
    tests = (root / "tests").resolve()
    for module in list(sys.modules.values()):
        location = getattr(module, "__file__", None)
        if location and Path(location).resolve().is_relative_to(tests):
            paths.add(Path(location).resolve().relative_to(root).as_posix())
    return {
        "objects": {p: "git:" + _git(repository, "rev-parse", f"{commit}:{p}") for p in sorted(paths)},
        "python": sys.version.split()[0],
        "platform": sys.platform,
        "environment": _environment(),
    }


def _gold_cases(raw: Any) -> Mapping[str, Any]:
    """The gold's cases by id. Its top-level layout is not visible before the opening (custody), so the layouts a splitter can
    plausibly write are accepted: {"cases": {id: case}}, {"cases": [{"case_id": id, "expected"|...: case}]}, or {id: case}."""
    cases = raw.get("cases", raw) if isinstance(raw, dict) else raw
    if isinstance(cases, list):
        return {entry["case_id"]: entry.get("expected", {k: v for k, v in entry.items() if k != "case_id"}) for entry in cases}
    if isinstance(cases, dict):
        return cases
    raise FreshRefused("the gold's layout is not recognized")


def qualification(
    loaded: Mapping[str, Any],
    repository: Path,
    out: Path,
    work: Path,
    *,
    opening: Path | None = None,
    replay: Callable[[Mapping[str, Any], Mapping[str, Any], Path], dict[str, Any]] = replay_case,
) -> dict[str, Any]:
    """Task 6, once, on the merged code head. Before the opening, as m2b orders it: refuse a dirty checkout, an existing opening
    record or report, and any public control that does not replay to its `expected` (a missing hard control blocks, and the gold
    stays unopened for its disposition). Then write the opening record durably, read the gold and verify its digest, replay and
    compare every sealed case, and compute the gates."""
    contract = loaded["contract"]
    schema = loaded["schema"]
    gold_path = Path(contract["custody"]["gold"]["path"])
    work = Path(tempfile.mkdtemp(prefix="m6-q-", dir=work))  # Codex CP3 review, new 7: a fresh directory, never a refused run's
    # Codex CP2 review, new 3: the opening record sits in the gold's custody (beside its sealed folder, never inside it),
    # named by the full pinned digest, so a second run from any output or any worktree is refused before the gold is read.
    gold_hex = str(contract["custody"]["gold"]["sha256"]).rsplit(":", 1)[-1]
    opening = opening or gold_path.parent.parent / f"gold-opening-{gold_hex}.json"
    state = _git_state(repository)
    if state["dirty"]:
        raise FreshRefused("the checkout has uncommitted changes, so the tested commit would not be exact")
    if opening.exists():
        raise FreshRefused(f"{opening} records the gold opened; spent gold is never reopened")
    if out.exists():
        raise FreshRefused(f"{out} exists; qualification writes a fresh report")
    report: dict[str, Any] = {
        "schema": QUALIFICATION_SCHEMA,
        "phase": "qualification",
        **state,
        "contract_sha256": loaded["contract_sha256"],
        "inputs": dict(sorted(loaded["digests"].items())),
        "gold_opened": False,
        "controls": {},
    }
    for case in loaded["controls"]["cases"]:
        try:
            differences = compare(case["expected"], parse_readback(replay(case, schema["x-replay"], work), schema))
            report["controls"][case["case_id"]] = {"pass": not differences, "differences": differences, "error": None}
        except Exception as failure:  # noqa: BLE001
            report["controls"][case["case_id"]] = {"pass": False, "differences": [], "error": _error_class(failure)}
    if not all(row["pass"] for row in report["controls"].values()):
        report["stopped"] = "a public control did not replay to its expected read-back; the gold was not opened"
        write_canonical(out, report)
        raise FreshRefused(report["stopped"])
    head = str(state["head"]).removeprefix("git:")
    # every object from the commit this run started on (Codex CP3 resume #1, major 1), after the controls imported every fixture
    report["tested_source"] = binding = tested_source(repository, commit=head)
    if _git_state(repository)["head"] != state["head"] or _git_state(repository)["dirty"]:
        report["stopped"] = "the checkout moved or changed during the controls; the gold was not opened"
        write_canonical(out, report)
        raise FreshRefused(report["stopped"])
    _durable_write(
        opening,
        {
            "schema": OPENING_SCHEMA,
            "head": state["head"],
            "tree": state["tree"],
            "contract_sha256": loaded["contract_sha256"],
            "gold_sha256": contract["custody"]["gold"]["sha256"],
            "report": str(out),
            "tested_source": binding,
            "rule": "the gold is spent from this record on, however the run ends",
        },
    )
    report["gold_opened"] = True
    try:
        data = gold_path.read_bytes()
        if sha256(data) != contract["custody"]["gold"]["sha256"]:
            raise FreshRefused(f"the gold is not the contract's ({sha256(data)})")
        gold_cases = _gold_cases(json.loads(data))
        sealed = [entry["case_id"] for entry in contract["manifest"]["sealed_cases"]]
        gold = {case_id: parse_readback(gold_cases[case_id], schema) for case_id in sealed}
        cases = {case["case_id"]: case for case in loaded["trajectories"]["cases"]}
        readbacks: dict[str, Any] = {}
        errors: dict[str, str | None] = {}
        rows: dict[str, Any] = {}
        for case_id in sealed:
            try:
                readbacks[case_id] = parse_readback(replay(cases[case_id], schema["x-replay"], work), schema)
                errors[case_id] = None
                rows[case_id] = {"replayed": True, "differences": compare(gold[case_id], readbacks[case_id])}
            except Exception as failure:  # noqa: BLE001
                readbacks[case_id], errors[case_id] = None, _error_class(failure)
                rows[case_id] = {"replayed": False, "error": errors[case_id], "differences": None}
        report["cases"] = rows
        report["readbacks"] = readbacks
        now = _git_state(repository)
        if now["head"] != state["head"] or now["dirty"] or tested_source(repository, only=binding["objects"], commit=head) != binding:
            raise FreshRefused("the tested source changed during qualification; this report is not accepted")
        report.update(gates(contract, gold, readbacks, errors))  # only after the source check: a refused report has no decision
    except BaseException as failure:
        report["stopped"] = str(failure) if isinstance(failure, SystemExit) else type(failure).__name__
        write_canonical(out, report)
        raise
    write_canonical(out, report)
    return report


# --- main ---------------------------------------------------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--phase", required=True, choices=("rehearsal", "qualification"))
    parser.add_argument("--contract", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    repository = Path.cwd()
    out = args.output if args.output.is_absolute() else repository / args.output
    if out.exists():
        raise Refused(f"{out} exists; give a fresh output path")
    loaded = load(repository / args.contract, repository)
    work = repository / "tmp" / "plan12-memory-m6"
    work.mkdir(parents=True, exist_ok=True)
    if args.phase == "qualification":
        report = qualification(loaded, repository, out, work)
        print(json.dumps({"decision": report["decision"]}))
        # Expected today: "awaiting-external-gates" and exit 1 (CP3 review 1, finding 6). Six hard gates are measured outside
        # this driver; Task 6 binds their receipts before any decision, so exit 1 here is not by itself a failed qualification.
        return 0 if report["decision"] in ("strength-eligible", "selector-dormant") else 1
    report = rehearsal(loaded, repository, work)
    probe = {**report, "canonical_bytes": {"round_trip": True}}
    report["canonical_bytes"] = {
        "round_trip": canonical(json.loads(canonical(probe))) == canonical(probe),
        "format": "indent=1, sort_keys=True, ensure_ascii=True, final LF",
    }
    write_canonical(out, report)  # refuses unless the bytes on disk read back and re-serialize to the same bytes
    print(
        json.dumps(
            {
                "controls_pass": report["controls_pass"],
                "sealed": report["sealed_summary"],
                "fuzz_all_detected": report["fuzz"]["all_detected"],
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
