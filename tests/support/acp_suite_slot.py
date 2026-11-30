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

Usage: python -m tests.support.acp_suite_slot prepare <slot-dir> [--gateway-port N] [--stub-port N]
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from optimus_file_lock import FileLock, LockBusy

SEED_FILES = {"README.md": "# ACP scenario suite workspace\n", "b.py": "def b():\n    return 'b'\n"}
PINNED_PATH = r"C:\Windows\System32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0;C:\Program Files\Git\cmd;C:\Program Files\Docker\Docker\resources\bin"
RESERVED_PORTS = frozenset({8765})  # the default Gateway port: a slot never shares it
_GIT_IDENTITY = ["-c", "user.name=acp-suite", "-c", "user.email=acp-suite@invalid"]
_UNSAFE_PATH = re.compile(r'[&|<>^%!"]')  # batch metacharacters: a slot path holding one is refused, never escaped


class SlotError(RuntimeError):
    pass


def git(args: list[str], cwd: Path) -> str:
    """git with every GIT_* variable removed, so GIT_DIR or GIT_WORK_TREE can never redirect a command to another
    checkout (the approval's identity probe strips them the same way)."""
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("GIT_")}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _validate(root: Path, gateway_port: int, stub_port: int) -> None:
    if _UNSAFE_PATH.search(str(root)):
        raise SlotError(f"slot path {root} holds a batch metacharacter ({_UNSAFE_PATH.pattern}); choose another folder")
    for port in (gateway_port, stub_port):
        if not 1024 <= port <= 65535 or port in RESERVED_PORTS:
            raise SlotError(f"port {port} is not allowed (1024-65535, never {sorted(RESERVED_PORTS)})")
    if gateway_port == stub_port:
        raise SlotError("the Gateway and the stub need different ports")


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
        slot = cls(root=root, gateway_port=int(data["gateway_port"]), stub_port=int(data["stub_port"]), seed_commit=str(data["seed_commit"]))
        _validate(slot.root, slot.gateway_port, slot.stub_port)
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
            "OPTIMUS_CONFIG_ROOT": str(self.config_root),
            "PATH": PINNED_PATH,
        }

    def cmd_script(self, command: str) -> str:
        env = "".join(f'set "{name}={value}"\r\n' for name, value in self.launch_env().items())
        return "@echo off\r\n" + env + command + "\r\n"

    def write_launcher(self, path: Path, scripts_dir: Path, debug_log: Path) -> Path:
        """A run's agent launcher: the slot's environment, the optimus-agent of the code under test, and a debug trace
        written to this run's own file."""
        agent = scripts_dir / "optimus-agent.exe"
        _require_safe(agent, debug_log)
        command = f'"{agent}" --workspace-root "{self.workspace}" --debug-trace --debug-log "{debug_log}"'
        path.write_text(self.cmd_script(command), encoding="utf-8", newline="")
        return path

    def verify_checkout(self) -> None:
        """Refuse unless git resolves the slot workspace to itself with its own real .git folder, and nothing under any
        case variant of .optimus is tracked (Windows folds case, git does not)."""
        dot_git = self.workspace / ".git"
        if dot_git.is_symlink() or os.path.isjunction(dot_git) or not dot_git.is_dir():
            raise SlotError(f"{dot_git} is not a plain folder; refusing to reset")
        top, git_dir, common = git(["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"], self.workspace).splitlines()
        if not (_same_path(Path(top), self.workspace) and _same_path(Path(git_dir), dot_git) and _same_path(Path(common), dot_git)):
            raise SlotError(f"git resolves {self.workspace} to {top} / {git_dir} / {common}; refusing to reset")
        tracked = git(["ls-files", "-z"], self.workspace).split("\0") + git(["ls-tree", "-r", "-z", "--name-only", self.seed_commit], self.workspace).split("\0")
        if any(name.split("/", 1)[0].casefold() == ".optimus" for name in tracked if name):
            raise SlotError(".optimus is tracked in the slot workspace; refusing to reset (it holds the launch audit)")

    def reset_workspace(self) -> None:
        """Back to the pinned seed commit in place. Never deletes the folder (that voids the approval) or the runtime
        root (only the approval creates it, and it holds the launch audit)."""
        self.verify_checkout()
        git(["reset", "-q", "--hard", self.seed_commit], self.workspace)
        # ignoreCase forced on: Windows resolves any case variant to the same runtime root, so the exclusion must too
        git(["-c", "core.ignoreCase=true", "clean", "-q", "-fdx", "-e", "/.optimus/"], self.workspace)

    @contextlib.contextmanager
    def lease(self) -> Iterator[None]:
        """One run per slot at a time, across processes: the repository's FileLock on root/lease.lock, one attempt."""
        lock = FileLock(self.root / "lease.lock")
        try:
            lock.acquire(wait=0)
        except LockBusy as exc:
            raise SlotError(f"slot {self.root} is in use by another run") from exc
        try:
            yield
        finally:
            lock.release()


def prepare(root: Path, *, gateway_port: int, stub_port: int, scripts_dir: Path) -> Slot:
    root = root.resolve()
    _validate(root, gateway_port, stub_port)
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
    (root / "slot.json").write_text(json.dumps({"gateway_port": gateway_port, "stub_port": stub_port, "seed_commit": seed}, indent=2) + "\n", encoding="utf-8")
    slot = Slot.load(root)
    trust = f'"{scripts_dir / "optimus-trust.exe"}" --workspace-root "{slot.workspace}"'
    (root / "approve.cmd").write_text(slot.cmd_script(trust + " approve --mode durable"), encoding="utf-8", newline="")
    (root / "revoke.cmd").write_text(slot.cmd_script(trust + " revoke"), encoding="utf-8", newline="")
    return slot


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="acp_suite_slot", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare", help="Create a slot folder, its workspace and its approve/revoke scripts.")
    prep.add_argument("root", type=Path)
    prep.add_argument("--gateway-port", type=int, default=18861)
    prep.add_argument("--stub-port", type=int, default=18869)
    args = parser.parse_args(argv)
    slot = prepare(args.root, gateway_port=args.gateway_port, stub_port=args.stub_port, scripts_dir=Path(sys.executable).parent)
    print(f"slot ready: {slot.root}\noperator: run {slot.root / 'approve.cmd'} in an interactive terminal, then set TEST_ACP_SUITE_SLOT={slot.root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
