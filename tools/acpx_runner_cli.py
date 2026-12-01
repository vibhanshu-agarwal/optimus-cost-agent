"""Shared CLI mechanics for the ACPX evidence runners."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any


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
