"""Shared acpx client helpers for the evidence runners.

Maintained runners use `resolve_pinned_acpx` and `agent_config` (#748 step 6). The first gives the project's pinned acpx.
The second writes the one per-run config file through which acpx 0.23 takes an agent's argv on Windows. `resolve_acpx`
and `acpx_version` resolve whatever acpx is on PATH (`find_acpx`), and only the historical FU-9 and FU-10 runners still
call them. `parse_jsonl_records` is the runners' shared transcript parser (#336). The
global install on PATH stays frozen at 0.12.0 so that evidence recorded against it can be replayed; maintained code
never uses it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
# The one acpx pin: the #748 scenario suite drives this same install through acpx/runtime. An upgrade bumps this
# package.json and its lockfile, then runs the scenario suite and a CLI smoke.
PINNED_ACPX_ROOT = REPO_ROOT / "tests" / "fixtures" / "acp_scenarios"
AGENT_CONFIG_NAME = ".acpxrc.json"
_AGENT_NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
_EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+")
# One-shot launch handles never go into a workspace file: a one-shot approval is consumed without checking the launch
# session, and a diagnostic grant's session id travels in the same argv. Until a reviewed handoff exists, a run that
# needs one is refused before anything is written (Codex, #748 step 6).
LAUNCH_HANDLE_FLAGS = ("--launch-approval-id", "--diagnostic-grant-id")


def launch_handle_options(argv: Sequence[str]) -> list[str]:
    """The LAUNCH_HANDLE_FLAGS an argv sets, in any spelling argparse accepts (`--flag`, `--flag=value`, a prefix)."""
    found = set()
    for part in argv:
        option = part.split("=", 1)[0]
        if option.startswith("--") and len(option) > 2:
            found.update(flag for flag in LAUNCH_HANDLE_FLAGS if flag.startswith(option))
    return sorted(found)


class AcpxClientError(RuntimeError):
    """The pinned acpx is unavailable, or a run's agent config cannot be written safely."""


def pinned_acpx_version() -> str:
    """The exact acpx version tests/fixtures/acp_scenarios/package.json pins."""
    package = json.loads((PINNED_ACPX_ROOT / "package.json").read_text(encoding="utf-8"))
    pin = package.get("dependencies", {}).get("acpx")
    if not isinstance(pin, str) or not _EXACT_VERSION.fullmatch(pin):
        raise AcpxClientError(f"{PINNED_ACPX_ROOT / 'package.json'} must pin acpx to an exact version, found {pin!r}")
    return pin


def _install_hint() -> str:
    return f"install it with: npm ci --ignore-scripts --prefix {PINNED_ACPX_ROOT}"


def pinned_acpx_command() -> list[str]:
    """The command prefix that runs the pinned acpx, checked from its files alone; it starts no process.

    It is node with the package's dist/cli.js, not the npm .cmd shim. A shim would hand every argument, the prompt
    included, to cmd.exe's parser. A caller that may launch only through an authorized path (Plan 9.96) uses this and
    lets that path run `--version`.
    """
    pin = pinned_acpx_version()
    package = PINNED_ACPX_ROOT / "node_modules" / "acpx"
    try:
        installed = json.loads((package / "package.json").read_text(encoding="utf-8")).get("version")
    except (OSError, ValueError):
        installed = None
    if installed != pin:
        raise AcpxClientError(f"acpx {pin} is not installed at {package} (found {installed!r}); {_install_hint()}")
    node = shutil.which("node")
    if node is None:
        raise AcpxClientError("node is not on PATH; the pinned acpx runs on Node.js")
    return [node, str(package / "dist" / "cli.js")]


def resolve_pinned_acpx() -> tuple[list[str], str]:
    """pinned_acpx_command, plus a `--version` run that must report exactly the pin."""
    pin = pinned_acpx_version()
    command = pinned_acpx_command()
    completed = subprocess.run(  # noqa: S603
        [*command, "--version"],
        capture_output=True,
        text=True,
        check=False,
        shell=False,
        timeout=30,
    )
    reported = (completed.stdout or "").strip()
    if completed.returncode != 0 or reported != pin:
        raise AcpxClientError(
            f"the pinned acpx reported {reported!r} (exit {completed.returncode}), expected {pin}; {_install_hint()}"
        )
    return command, reported


@contextmanager
def agent_config(cwd: Path, name: str, argv: Sequence[str]) -> Iterator[list[str]]:
    """Name one agent by its argv for one acpx run, in <cwd>/.acpxrc.json, and remove that file afterwards.

    acpx 0.23 refuses raw --agent strings on Windows. It reads argv only from <--cwd>/.acpxrc.json or the user's global
    config. The file is created exclusively, so an operator's config or a concurrent run's is never overwritten. It is
    removed only while it is still the file this run created (same file identity) holding exactly the bytes it wrote.
    An argv carrying a one-shot launch handle is refused before anything is written. Yields the positional token that
    replaces `--agent <string>` in the acpx command.
    """
    if not _AGENT_NAME.fullmatch(name):
        raise AcpxClientError(f"agent name {name!r} must be lowercase letters, digits and hyphens")
    if not argv or not all(isinstance(part, str) and part for part in argv):
        raise AcpxClientError("agent argv must be a non-empty list of non-empty strings")
    handles = launch_handle_options(argv)
    if handles:
        raise AcpxClientError(f"{', '.join(handles)} cannot go into a workspace acpx config; use a durable approval")
    path = cwd / AGENT_CONFIG_NAME
    body = (json.dumps({"agents": {name: {"argv": list(argv)}}}, indent=2) + "\n").encode("utf-8")
    try:
        with path.open("xb") as handle:
            handle.write(body)
            created = os.fstat(handle.fileno())
    except FileExistsError:
        raise AcpxClientError(f"{path} already exists; refusing to overwrite another run's or the operator's acpx config") from None
    try:
        yield [name]
    finally:
        try:
            current = path.stat()
            # shortcut: a replacement landing between this check and unlink would still be removed; a handle-based
            # delete would close that window. Upgrade if an unattended process ever rewrites run workspaces.
            if (current.st_dev, current.st_ino) == (created.st_dev, created.st_ino) and path.read_bytes() == body:
                path.unlink()
        except FileNotFoundError:
            pass


def find_acpx() -> str | None:
    return shutil.which("acpx")


def resolve_acpx(not_found_error: type[RuntimeError]) -> str:
    acpx = find_acpx()
    if acpx is None:
        raise not_found_error(
            "acpx not found on PATH. Install the independent acpx ACP client "
            "(https://github.com/openclaw/acpx); never substitute a project client."
        )
    return acpx


def acpx_version(acpx: str, evidence_error: type[ValueError]) -> str:
    completed = subprocess.run(  # noqa: S603
        [acpx, "--version"],
        capture_output=True,
        text=True,
        check=False,
        shell=False,
        timeout=30,
    )
    if completed.returncode != 0:
        raise evidence_error("acpx --version failed")
    version = (completed.stdout or completed.stderr or "").strip()
    if not version:
        raise evidence_error("acpx --version returned empty output")
    return version


def parse_jsonl_records(text: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records
