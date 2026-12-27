"""Slots for the agent-run ACP scenario suite (#748).

A slot is one approved launch configuration: a workspace, a Gateway port, a stub-provider port and a config root, under a
folder the operator chooses outside the repository. The operator approves it once with the generated ``approve.cmd``
(``optimus-trust`` refuses headless use); durable approvals do not expire, so every later run reuses it as long as the
launch environment below stays identical and the workspace folder is never recreated: the approval binds the root's
path, device and inode (``optimus.acp.trusted_paths``), so runs reset it in place with git. The approval also creates
the workspace runtime root ``.optimus`` (``optimus.acp.operator_paths``), which holds the launch audit; nothing here
creates or deletes it.

Zero paid: the Gateway's upstream is the suite's stub provider, which never forwards; the provider key and shared secret
are dummies; the Gateway gets its own port, never 8765.

A pool is several slots, one folder each (TEST_ACP_SUITE_SLOT lists them, separated by os.pathsep); a run takes the first
one no other run holds, so parallel agent threads never share a workspace or a port. Slot N (1-7) has the Gateway on
18851+10N, the stub on 18859+10N and Redis database 8+N of the optimus-redis container, the only Redis a launch accepts
on its loopback port (optimus.acp.local_infra, #480). Database 0, which every other launch uses, is never a slot's, so
the suite adds nothing to it. Nothing here empties a database: every key Optimus writes is named after the run id
`<session>:<turn>` (or, for a usage claim, after a Gateway request id), so a new session never sees an earlier one's
state, and each run deletes exactly its own keys once it has recorded where they were.

Usage: python -m tests.support.acp_suite_slot prepare <slot-dir> [--index N]
       python -m tests.support.acp_suite_slot scripts <slot-dir>   (rewrite approve.cmd and revoke.cmd from slot.json)
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import socket
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

import redis

from optimus.acp.local_infra import LocalInfrastructureError, confirm_local_redis
from optimus_file_lock import FileLock, LockBusy

SEED_FILES = {"README.md": "# ACP scenario suite workspace\n", "b.py": "def b():\n    return 'b'\n"}
PINNED_PATH = r"C:\Windows\System32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0;C:\Program Files\Git\cmd;C:\Program Files\Docker\Docker\resources\bin"
RESERVED_PORTS = frozenset({8765})  # the default Gateway port: a slot never shares it
SLOT_INDEXES = range(1, 8)
# Plan 12.16 Task 5: what a slot serves beyond the plain launch (tests/support/acp_memory_slot.py adds both). A scenario's
# "needs" must equal a slot's features for the run to take that slot, so plain scenarios never meet a memory store or ledger.
FEATURES = frozenset({"context_index", "dependency_fixture", "memory_store", "usage_ledger"})
REDIS_CONTAINER = "optimus-redis"
REDIS_PORT = 6379
REDIS_DATABASES = range(1, 16)  # never 0, the database every other launch uses
CLAIMS_KEY = "optimus:usage:claims"  # settled usage, one hash field per Gateway request id (optimus.telemetry.redis_adapter)
# Every key Optimus writes for a run, by run id <session>:<turn> (optimus.telemetry.redis_adapter, optimus.agent.state_store)
RUN_KEY_FAMILIES = ("run:{session}:*", "telemetry:run:{session}:*", "agent:plan:{session}:*", "optimus:usage:{session}:*")
SESSION_ID = re.compile(r"session-[0-9a-f]{32}")
GATEWAY_REQUEST_ID = re.compile(r"gw-[0-9a-f]{32}")
_GIT_IDENTITY = ["-c", "user.name=acp-suite", "-c", "user.email=acp-suite@invalid"]
_UNSAFE_PATH = re.compile(r'[&|<>^%!"]')  # batch metacharacters: a slot path holding one is refused, never escaped


class SlotError(RuntimeError):
    pass


def git(args: list[str], cwd: Path) -> str:
    """git with every GIT_* variable removed, so GIT_DIR or GIT_WORK_TREE can never redirect a command to another
    checkout (the approval's identity probe strips them the same way)."""
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _validate(root: Path, gateway_port: int, stub_port: int, redis_db: int) -> None:
    if _UNSAFE_PATH.search(str(root)):
        raise SlotError(f"slot path {root} holds a batch metacharacter ({_UNSAFE_PATH.pattern}); choose another folder")
    for port in (gateway_port, stub_port):
        if not 1024 <= port <= 65535 or port in RESERVED_PORTS:
            raise SlotError(f"port {port} is not allowed (1024-65535, never {sorted(RESERVED_PORTS)})")
    if gateway_port == stub_port:
        raise SlotError("the Gateway and the stub need different ports")
    if type(redis_db) is not int or redis_db not in REDIS_DATABASES:
        raise SlotError(f"Redis database {redis_db!r} is not allowed (1-15; database 0 belongs to every other launch)")


def _require_safe(*paths: Path) -> None:
    for path in paths:
        if _UNSAFE_PATH.search(str(path)):
            raise SlotError(f"path {path} holds a batch metacharacter ({_UNSAFE_PATH.pattern})")


def _same_path(a: Path, b: Path) -> bool:
    a, b = a.resolve(), b.resolve()
    return str(a).casefold() == str(b).casefold() if sys.platform == "win32" else a == b


@dataclass(frozen=True)
class Slot:
    root: Path
    gateway_port: int
    stub_port: int
    seed_commit: str
    redis_db: int
    features: tuple[str, ...] = ()
    extra_seed: tuple[tuple[str, str], ...] = ()  # Plan 12.17 Task 7: files add-dependency --reader committed into the seed

    def __post_init__(self) -> None:
        _validate(self.root, self.gateway_port, self.stub_port, self.redis_db)
        if not set(self.features) <= FEATURES:
            raise SlotError(f"slot features {list(self.features)} are not among {sorted(FEATURES)}")

    @property
    def seed_files(self) -> dict[str, str]:
        """The workspace at its seed commit: the prepared files and any a dependency slot's reader added."""
        return {**SEED_FILES, **dict(self.extra_seed)}

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def config_root(self) -> Path:
        return self.root / "cfg"

    @property
    def runtime_root(self) -> Path:
        """Created only by the approval ceremony (optimus.acp.operator_paths); launches refuse without it."""
        return self.workspace / ".optimus"

    @classmethod
    def load(cls, root: Path) -> Slot:
        root = root.resolve()
        data = json.loads((root / "slot.json").read_text(encoding="utf-8"))
        if "redis_db" not in data:
            raise SlotError(f"{root / 'slot.json'} names no redis_db (prepared before #748 step 4): add one, run scripts, re-approve")
        slot = cls(
            root=root,
            gateway_port=int(data["gateway_port"]),
            stub_port=int(data["stub_port"]),
            seed_commit=str(data["seed_commit"]),
            redis_db=data["redis_db"],
            features=tuple(sorted(data.get("features", []))),
            extra_seed=tuple(sorted(data.get("seed_files", {}).items())),
        )
        if not re.fullmatch(r"[0-9a-f]{40}", slot.seed_commit):
            raise SlotError("slot.json seed_commit is not a full commit id")
        return slot

    def launch_env(self) -> dict[str, str]:
        """The exact environment the approval binds; approve.cmd and every run's launcher set these and nothing else."""
        return {
            "OPTIMUS_AGENT_MODEL": "auto",
            "OPTIMUS_MAX_PLANNING_TURNS": "10",
            "OPTIMUS_LOCAL_GATEWAY_BASE_URL": f"http://127.0.0.1:{self.stub_port}/api/v1",
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY": "acp-suite-stub-dummy-key",  # pragma: allowlist secret
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER": "openrouter",
            "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": "acp-suite-dummy-shared-secret",  # pragma: allowlist secret
            "OPTIMUS_GATEWAY_URL": f"http://127.0.0.1:{self.gateway_port}",
            "OPTIMUS_REDIS_URL": f"redis://127.0.0.1:{REDIS_PORT}/{self.redis_db}",
            "OPTIMUS_CONFIG_ROOT": str(self.config_root),
            "PATH": PINNED_PATH,
        }

    def cmd_script(self, command: str) -> str:
        env = "".join(f'set "{name}={value}"\r\n' for name, value in self.launch_env().items())
        return "@echo off\r\n" + env + command + "\r\n"

    def write_launcher(
        self, path: Path, scripts_dir: Path, debug_log: Path, *, stderr_capture: Path | None = None, prune_test_tools: bool = False
    ) -> Path:
        """A run's agent launcher: the slot's environment, the optimus-agent of the code under test, and a debug trace
        written to this run's own file."""
        agent = scripts_dir / "optimus-agent.exe"
        _require_safe(agent, debug_log)
        command = f'"{agent}" --workspace-root "{self.workspace}" --debug-trace --debug-log "{debug_log}"'
        if stderr_capture is not None:
            python = scripts_dir / "python.exe"
            helper = Path(__file__).resolve().parents[1] / "fixtures" / "acp_scenarios" / "capture_agent_stderr.py"
            _require_safe(python, helper, stderr_capture)
            command = f'"{python}" -I "{helper}" "{stderr_capture}" {command}'
        if prune_test_tools:
            if ";" in str(scripts_dir):
                raise SlotError("the prune Scripts directory must be a single PATH entry")
            # The approved TEST resolves pytest from the locked worktree environment, after the slot's existing tools.
            command = f'set "PATH=%PATH%;{scripts_dir}"\r\n{command}'
        path.write_text(self.cmd_script(command), encoding="utf-8", newline="")
        return path

    def verify_checkout(self) -> None:
        """Refuse unless git resolves the slot workspace to itself with its own real .git folder, and nothing under any
        case variant of .optimus is tracked (Windows folds case, git does not)."""
        dot_git = self.workspace / ".git"
        if dot_git.is_symlink() or os.path.isjunction(dot_git) or not dot_git.is_dir():
            raise SlotError(f"{dot_git} is not a plain folder; refusing to reset")
        top, git_dir, common = git(
            ["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"], self.workspace
        ).splitlines()
        if not (_same_path(Path(top), self.workspace) and _same_path(Path(git_dir), dot_git) and _same_path(Path(common), dot_git)):
            raise SlotError(f"git resolves {self.workspace} to {top} / {git_dir} / {common}; refusing to reset")
        tracked = git(["ls-files", "-z"], self.workspace).split("\0") + git(
            ["ls-tree", "-r", "-z", "--name-only", self.seed_commit], self.workspace
        ).split("\0")
        if any(name.split("/", 1)[0].casefold() == ".optimus" for name in tracked if name):
            raise SlotError(".optimus is tracked in the slot workspace; refusing to reset (it holds the launch audit)")

    def reset_workspace(self) -> None:
        """Back to the pinned seed commit in place. Never deletes the folder (that voids the approval) or the runtime
        root (only the approval creates it, and it holds the launch audit)."""
        self.verify_checkout()
        git(["reset", "-q", "--hard", self.seed_commit], self.workspace)
        # ignoreCase forced on: Windows resolves any case variant to the same runtime root, so the exclusion must too
        git(["-c", "core.ignoreCase=true", "clean", "-q", "-fdx", "-e", "/.optimus/"], self.workspace)

    def _client(self, database: int) -> redis.Redis:
        """The server the launch connects to (its OPTIMUS_REDIS_URL host and port), on one database."""
        return redis.Redis(
            host="127.0.0.1", port=REDIS_PORT, db=database, socket_timeout=10, socket_connect_timeout=5, decode_responses=True
        )

    def verify_redis(self) -> None:
        """Before the run's custody is read: something must answer on the launch's Redis address, and it must prove it is
        the optimus-redis container by the product's own check (the one a launch runs, #480)."""
        try:
            socket.create_connection(("127.0.0.1", REDIS_PORT), timeout=2).close()
        except OSError as exc:
            raise SlotError(f"nothing answers on 127.0.0.1:{REDIS_PORT}; start the {REDIS_CONTAINER} container first") from exc
        try:
            confirm_local_redis(self.launch_env()["OPTIMUS_REDIS_URL"])
        except LocalInfrastructureError as exc:
            raise SlotError(f"{exc.code}: {exc}") from exc

    def redis_keys(self, pattern: str, *, database: int | None = None) -> int:
        """How many keys match ``pattern`` in this slot's database, or in ``database``; read only."""
        with self._client(self.redis_db if database is None else database) as client:
            return sum(1 for _key in client.scan_iter(match=pattern, count=1000))

    def claimed(self, requests: Iterable[str], *, database: int) -> int:
        """How many of these Gateway requests have a usage claim in ``database``; read only."""
        with self._client(database) as client:
            return sum(1 for request in _request_ids(requests) if client.hexists(CLAIMS_KEY, request))

    def run_keys(self, session: str, *, database: int | None = None) -> int:
        """How many keys of the run's known families ``session`` has in this slot's database, or in ``database``."""
        with self._client(self.redis_db if database is None else database) as client:
            return sum(1 for pattern in _run_patterns(session) for _key in client.scan_iter(match=pattern, count=1000))

    def delete_run_state(self, session: str, requests: Iterable[str]) -> int:
        """Delete exactly this run's state from the slot's database: its session's keys in the known run families and
        the usage claims of its own Gateway requests. Both ids are validated first, so no glob can reach anyone else's."""
        patterns, fields = _run_patterns(session), _request_ids(requests)
        deleted = 0
        with self._client(self.redis_db) as client:
            for pattern in patterns:
                keys = list(client.scan_iter(match=pattern, count=1000))
                deleted += client.delete(*keys) if keys else 0
            deleted += client.hdel(CLAIMS_KEY, *fields) if fields else 0
        return deleted

    @contextlib.contextmanager
    def lease(self) -> Iterator[None]:
        """One run per slot at a time, across processes: the repository's FileLock on root/lease.lock, one attempt. Two
        pools that name the same port fail closed: the run checks its ports are free, and a launch refuses a Gateway on its
        port that is not its own."""
        lock = FileLock(self.root / "lease.lock")
        try:
            lock.acquire(wait=0)
        except LockBusy as exc:
            raise SlotError(f"slot {self.root} is in use by another run") from exc
        try:
            yield
        finally:
            lock.release()


def _run_patterns(session: str) -> list[str]:
    if not SESSION_ID.fullmatch(session):
        raise SlotError(f"{session!r} is not an Optimus session id; refusing to match Redis keys by it")
    return [family.format(session=session) for family in RUN_KEY_FAMILIES]


def _request_ids(requests: Iterable[str]) -> list[str]:
    ids = list(requests)
    if bad := [request for request in ids if not GATEWAY_REQUEST_ID.fullmatch(request)]:
        raise SlotError(f"not Gateway request ids: {bad[:3]!r}")
    return ids


def load_pool(raw: str) -> list[Slot]:
    """Every slot TEST_ACP_SUITE_SLOT names (folders separated by os.pathsep); no two may share a folder, port or database."""
    slots = [Slot.load(Path(part.strip())) for part in raw.split(os.pathsep) if part.strip()]
    if not slots:
        raise SlotError("no slot folder given")
    ports = [port for slot in slots for port in (slot.gateway_port, slot.stub_port)]
    roots = {str(slot.root).casefold() for slot in slots}
    if len(set(ports)) != len(ports) or len({slot.redis_db for slot in slots}) != len(slots) or len(roots) != len(slots):
        raise SlotError("the slots of a pool must not share a folder, a port or a Redis database")
    return slots


def serving(slots: list[Slot], needs: Iterable[str]) -> list[Slot]:
    """The slots whose features are exactly a scenario's needs (Plan 12.16 Task 5)."""
    wanted = set(needs)
    return [slot for slot in slots if set(slot.features) == wanted]


@contextlib.contextmanager
def lease_any(slots: list[Slot]) -> Iterator[Slot]:
    """The first slot no other run holds, held until the block ends."""
    for slot in slots:
        with contextlib.ExitStack() as held:
            try:
                held.enter_context(slot.lease())
            except SlotError:
                continue
            yield slot
            return
    raise SlotError(f"all {len(slots)} slots are in use by other runs")


def write_scripts(slot: Slot, scripts_dir: Path) -> None:
    _require_safe(scripts_dir / "optimus-trust.exe")
    trust = f'"{scripts_dir / "optimus-trust.exe"}" --workspace-root "{slot.workspace}"'
    (slot.root / "approve.cmd").write_text(slot.cmd_script(trust + " approve --mode durable"), encoding="utf-8", newline="")
    (slot.root / "revoke.cmd").write_text(slot.cmd_script(trust + " revoke"), encoding="utf-8", newline="")


def prepare(root: Path, *, index: int, scripts_dir: Path) -> Slot:
    if index not in SLOT_INDEXES:
        raise SlotError(f"slot index {index} is not 1-7")
    root = root.resolve()
    gateway_port, stub_port, redis_db = 18851 + 10 * index, 18859 + 10 * index, 8 + index
    _validate(root, gateway_port, stub_port, redis_db)
    _require_safe(scripts_dir / "optimus-trust.exe")  # before any slot file exists
    if (root / "slot.json").exists():
        raise SlotError(f"{root} is already a slot")
    workspace = root / "workspace"
    (root / "cfg").mkdir(parents=True)
    workspace.mkdir()
    for rel, text in SEED_FILES.items():
        (workspace / rel).write_bytes(text.encode("utf-8"))
    git(["init", "-q", "-b", "main"], workspace)
    git(["config", "core.autocrlf", "false"], workspace)  # keep the seed bytes exact across resets
    git(["add", "-A"], workspace)
    git([*_GIT_IDENTITY, "commit", "-q", "-m", "seed"], workspace)
    seed = git(["rev-parse", "HEAD"], workspace)
    data = {"gateway_port": gateway_port, "stub_port": stub_port, "redis_db": redis_db, "seed_commit": seed}
    (root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    slot = Slot.load(root)
    write_scripts(slot, scripts_dir)
    return slot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="acp_suite_slot", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare", help="Create a slot folder, its workspace and its approve/revoke scripts.")
    prep.add_argument("root", type=Path)
    prep.add_argument("--index", type=int, default=1, help="slot number 1-7: picks its ports and Redis database")
    rewrite = sub.add_parser("scripts", help="Rewrite approve.cmd and revoke.cmd from slot.json; the operator approves again.")
    rewrite.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    if args.command == "scripts":
        slot = Slot.load(args.root)
        write_scripts(slot, Path(sys.executable).parent)
    else:
        slot = prepare(args.root, index=args.index, scripts_dir=Path(sys.executable).parent)
    print(
        f"slot ready: {slot.root}\noperator: run {slot.root / 'approve.cmd'} in an interactive terminal, then add {slot.root} to TEST_ACP_SUITE_SLOT"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
