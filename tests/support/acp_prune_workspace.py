"""Custody of the fresh Git projects created under the leased ACP memory slot."""

from __future__ import annotations

import json
import re
import stat
from pathlib import Path
from typing import Any

from tests.support.acp_suite_slot import Slot, SlotError, git

PREFIX = "memory_prune-"
RUN_NAME = re.compile(r"memory_prune-[0-9]{8}T[0-9]{12}Z")
CLAIM = "prune-workspace-owner.json"
ARCHIVE = "project-workspace"


def _plain(path: Path, *, directory: bool = True) -> list[int]:
    try:
        info = path.lstat()
    except OSError as exc:
        raise SlotError(f"cannot inspect the prune fixture path {path}: {exc}") from exc
    reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    is_plain = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if reparse or not is_plain or info.st_ino <= 0:
        raise SlotError(f"prune fixture path {path} is not a plain {'directory' if directory else 'record'}")
    return [info.st_dev, info.st_ino]


def _workspace(slot: Slot, out: Path) -> Path:
    if out.parent != slot.root / "runs" or not RUN_NAME.fullmatch(out.name):
        raise SlotError(f"{out} is not a prune run directory for {slot.root}")
    for directory in (slot.root, slot.workspace, out.parent, out):
        _plain(directory)
    return slot.workspace / out.name


def _ownership(slot: Slot, out: Path) -> dict[str, Any]:
    workspace = _workspace(slot, out)
    root_identity = _plain(workspace)
    git_dir = workspace / ".git"
    git_identity = _plain(git_dir)
    paths = [
        Path(item)
        for item in git(["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-dir", "--git-common-dir"], workspace).splitlines()
    ]
    if paths != [workspace, git_dir, git_dir]:
        raise SlotError(f"{workspace} does not own its Git metadata")
    return {
        "schema": 1,
        "slot": str(slot.root),
        "workspace": str(workspace),
        "identity": root_identity,
        "git_identity": git_identity,
    }


def create_project(slot: Slot, out: Path) -> Path:
    """Claim a fresh checkout before it is passed to the runner, while holding the slot lease."""
    workspace = _workspace(slot, out)
    workspace.mkdir()
    git(["init", "--quiet"], workspace)
    with (out / CLAIM).open("x", encoding="utf-8") as record:
        json.dump(_ownership(slot, out), record, indent=2)
        record.write("\n")
    return workspace


def _record(path: Path) -> dict[str, Any]:
    _plain(path, directory=False)
    try:
        with path.open(encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError) as exc:
        raise SlotError(f"cannot read prune custody record {path}") from exc
    if not isinstance(data, dict):
        raise SlotError(f"invalid prune custody record {path}")
    return data


def _archive_paths(slot: Slot, out: Path, manifest: dict[str, Any]) -> tuple[Path, Path]:
    workspace = _workspace(slot, out)
    if manifest.get("slot") != str(slot.root) or manifest.get("project_workspace") != str(workspace):
        raise SlotError(f"prune run {out} does not bind its checkout")
    if manifest.get("cleanup") not in ("not started", "job empty"):
        raise SlotError(f"prune run {out} has no confirmed job quiescence")
    if _record(out / CLAIM) != _ownership(slot, out):
        raise SlotError(f"prune workspace {workspace} does not match its recorded identity")
    target = out / ARCHIVE
    try:
        target.lstat()
    except FileNotFoundError:
        return workspace, target
    raise SlotError(f"prune archive destination already exists: {target}")


def archive_project(slot: Slot, out: Path, manifest: dict[str, Any]) -> str:
    """Move a proven, quiescent checkout to its own run directory without replacing anything."""
    workspace, target = _archive_paths(slot, out, manifest)
    return str(workspace.rename(target))


def archive_leftover_projects(slot: Slot) -> list[str]:
    """Validate every reserved checkout before moving any, and before the suite resets the leased workspace."""
    _plain(slot.root)
    _plain(slot.workspace)
    moves = []
    for entry in sorted(slot.workspace.iterdir()):
        if entry.name.casefold().startswith(PREFIX):
            out = slot.root / "runs" / entry.name
            _workspace(slot, out)
            moves.append(_archive_paths(slot, out, _record(out / "manifest.json")))
    return [str(source.rename(target)) for source, target in moves]
