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
import sys
import sysconfig
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, NoReturn

from optimus.runtime import process_tree
from optimus_security.sanitization import StreamingTextSanitizer

REPO_ROOT = Path(__file__).resolve().parents[1]
# The one acpx pin: the #748 scenario suite drives this same install through acpx/runtime. An upgrade bumps this
# package.json and its lockfile, then runs the scenario suite and a CLI smoke.
PINNED_ACPX_ROOT = REPO_ROOT / "tests" / "fixtures" / "acp_scenarios"
AGENT_CONFIG_NAME = ".acpxrc.json"
_AGENT_NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")
_EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+")
# One-shot launch handles never go into a workspace file: a one-shot approval is consumed without checking the launch
# session, and a diagnostic grant's session id travels in the same argv. #772 uses a private pipe for these runs.
LAUNCH_HANDLE_FLAGS = ("--launch-approval-id", "--diagnostic-grant-id")
_HANDLE_PATTERNS = dict(zip(LAUNCH_HANDLE_FLAGS, (re.compile(r"p996_[A-Za-z0-9_-]{43}"), re.compile(r"diag_[0-9a-f]{24}")), strict=True))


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
    except OSError, ValueError:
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
        raise AcpxClientError(f"the pinned acpx reported {reported!r} (exit {completed.returncode}), expected {pin}; {_install_hint()}")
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


def valid_launch_handle(flag: str, value: str) -> bool:
    pattern = _HANDLE_PATTERNS.get(flag)
    return pattern is not None and pattern.fullmatch(value) is not None


def _native_executable(path: str) -> Path:
    candidate = Path(path)
    if not candidate.is_absolute():
        raise AcpxClientError("one-shot acpx requires absolute executable paths")
    try:
        resolved = candidate.resolve()
    except OSError, RuntimeError:
        raise AcpxClientError("one-shot executable path unavailable") from None
    if not resolved.is_file() or (sys.platform == "win32" and resolved.suffix.lower() != ".exe"):
        raise AcpxClientError("one-shot acpx requires native executables")
    return resolved


def installed_agent_executable() -> Path:
    """Resolve the active environment's console entry without searching the workspace or PATH."""
    name = "optimus-agent.exe" if sys.platform == "win32" else "optimus-agent"
    return _native_executable(str(Path(sysconfig.get_path("scripts")) / name))


class OneShotAcpxLaunch:
    __slots__ = ("_handle", "command")

    def __init__(self, command: tuple[str, ...], handle: str) -> None:
        self.command = command
        self._handle = handle

    def __reduce_ex__(self, protocol: int) -> NoReturn:
        raise TypeError("one-shot launch data is process-local")

    def stream_sanitizer(self) -> StreamingTextSanitizer:
        return StreamingTextSanitizer(known_secrets=(self._handle,))

    def spawn(self, *, env: Mapping[str, str], **options: Any) -> subprocess.Popen[str]:
        """Prefill a small anonymous pipe, and give the reader only to the contained client."""
        if any(self._handle in value for value in env.values()):
            raise AcpxClientError("one-shot handle appears in the client environment")
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as reader:
            with os.fdopen(write_fd, "wb", buffering=0) as writer:
                # The validated handle fits in one pipe write. No prompt or unbounded input goes through it.
                payload = self._handle.encode("ascii")
                if writer.write(payload) != len(payload):
                    raise AcpxClientError("one-shot pipe write incomplete")
            return process_tree.popen(self.command, cwd=str(REPO_ROOT), env=dict(env), stdin=reader, shell=False, **options)


def one_shot_runtime_path(acpx: Sequence[str]) -> Path:
    """Resolve the runtime sibling of the checked acpx CLI entry for command and provenance."""
    return Path(acpx[-1]).with_name("runtime.js").resolve()


def one_shot_acpx(
    *,
    acpx: Sequence[str],
    workspace: Path,
    agent_argv: Sequence[str],
    flag: str,
    handle: str,
    prompt: str,
    timeout_seconds: float,
) -> OneShotAcpxLaunch:
    """Build the #772 launch from the checked pin without starting acpx or reading client config."""
    if not valid_launch_handle(flag, handle) or launch_handle_options(agent_argv):
        raise AcpxClientError("invalid one-shot launch arguments")
    if len(acpx) != 2 or not agent_argv or not prompt or any(ch in prompt for ch in ("\r", "\n", "\x00")):
        raise AcpxClientError("invalid one-shot session inputs")
    if not 0.001 <= timeout_seconds <= 2_147_483:
        raise AcpxClientError("invalid one-shot session timeout")
    if any(handle in argument for argument in (*acpx, str(workspace), prompt, *agent_argv)):
        raise AcpxClientError("one-shot handle appears in a client argument")
    workspace = workspace.resolve()
    node = _native_executable(acpx[0])
    target = _native_executable(agent_argv[0])
    if node.is_relative_to(workspace):
        raise AcpxClientError("Node executable resolves inside the launch workspace")
    if target.is_relative_to(workspace) and target != installed_agent_executable():
        raise AcpxClientError("agent executable resolves inside the launch workspace")
    runtime = one_shot_runtime_path(acpx)
    if not runtime.is_relative_to(PINNED_ACPX_ROOT.resolve()) or not runtime.is_file():
        raise AcpxClientError("pinned acpx runtime unavailable")
    command = (
        str(node),
        str(REPO_ROOT / "tools" / "acpx_one_shot.mjs"),
        str(runtime),
        str(workspace),
        flag,
        str(int(timeout_seconds * 1000)),
        prompt,
        str(target),
        *agent_argv[1:],
    )
    if any(handle in argument for argument in command):
        raise AcpxClientError("one-shot handle appears in a client argument")
    return OneShotAcpxLaunch(command, handle)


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
