"""Slots for the agent-run ACP scenario suite (#748).

A slot is one approved launch configuration: a workspace, a Gateway port, a stub-provider port and a config root, under a
folder the operator chooses outside the repository. The operator approves it once with the generated ``approve.cmd``
(``optimus-trust`` refuses headless use); durable approvals do not expire, so every later run reuses it as long as the
launch environment below stays identical and the workspace folder is never recreated: the approval binds the root's
path, device and inode (``optimus.acp.trusted_paths``), so runs reset it in place with git.

Zero paid: the Gateway's upstream is the suite's stub provider, which never forwards; the provider key and shared secret
are dummies; the Gateway gets its own port, never 8765.

Usage: python -m tests.support.acp_suite_slot prepare <slot-dir> [--gateway-port N] [--stub-port N]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

SEED_FILES = {"README.md": "# ACP scenario suite workspace\n", "b.py": "def b():\n    return 'b'\n"}
PINNED_PATH = r"C:\Windows\System32;C:\Windows;C:\Windows\System32\WindowsPowerShell\v1.0;C:\Program Files\Git\cmd;C:\Program Files\Docker\Docker\resources\bin"
_GIT_IDENTITY = ["-c", "user.name=acp-suite", "-c", "user.email=acp-suite@invalid"]


@dataclass(frozen=True)
class Slot:
    root: Path
    gateway_port: int
    stub_port: int

    @property
    def workspace(self) -> Path:
        return self.root / "workspace"

    @property
    def config_root(self) -> Path:
        return self.root / "cfg"

    @classmethod
    def load(cls, root: Path) -> Slot:
        data = json.loads((root / "slot.json").read_text(encoding="utf-8"))
        return cls(root=root.resolve(), gateway_port=int(data["gateway_port"]), stub_port=int(data["stub_port"]))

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
        env = "".join(f"set {name}={value}\r\n" for name, value in self.launch_env().items())
        return "@echo off\r\n" + env + command + "\r\n"

    def write_launcher(self, path: Path, scripts_dir: Path) -> Path:
        """A run's agent launcher: the slot's environment and the optimus-agent of the code under test."""
        agent = scripts_dir / "optimus-agent.exe"
        path.write_text(self.cmd_script(f'"{agent}" --workspace-root "{self.workspace}" --debug-trace'), encoding="utf-8", newline="")
        return path

    @property
    def runtime_root(self) -> Path:
        """Created only by the approval ceremony (optimus.acp.operator_paths); launches refuse without it."""
        return self.workspace / ".optimus"

    def reset_workspace(self) -> None:
        """Back to the seed commit in place. Never delete the folder (that voids the approval) or the runtime root
        (only the approval creates it, and it holds the launch audit)."""
        for args in (["reset", "-q", "--hard", "seed"], ["clean", "-q", "-fdx", "-e", ".optimus"]):
            subprocess.run(["git", *args], cwd=self.workspace, check=True)


def prepare(root: Path, *, gateway_port: int, stub_port: int, scripts_dir: Path) -> Slot:
    root = root.resolve()
    if (root / "slot.json").exists():
        raise SystemExit(f"{root} is already a slot")
    root.mkdir(parents=True, exist_ok=True)
    (root / "slot.json").write_text(json.dumps({"gateway_port": gateway_port, "stub_port": stub_port}, indent=2) + "\n", encoding="utf-8")
    slot = Slot.load(root)
    slot.config_root.mkdir()
    slot.workspace.mkdir()
    for rel, text in SEED_FILES.items():
        (slot.workspace / rel).write_bytes(text.encode("utf-8"))
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], [*_GIT_IDENTITY, "commit", "-q", "-m", "seed"], ["tag", "seed"]):
        subprocess.run(["git", *args], cwd=slot.workspace, check=True)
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
