"""Evidence validation for the Windows #767 ACP conformance gate."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from tests.support.acp_suite_slot import git

UPSTREAM_COMMIT = "24efec9bd23d63bcbe675a35a92cdc1d6c67c51c"  # pragma: allowlist secret - public Git object pin
LIFETIME_PATH = "conformance/runner/adapter-lifetime.ts"
ORIGINAL_BLOB = "19692b200cb3053cf9338aed6d7db0f8cfa7e69e"  # pragma: allowlist secret - public Git object pin
PATCHED_BLOB = "2a84b54edaba3b269417f255203850c3168b18b7"  # pragma: allowlist secret - public Git object pin
PROFILE = "acp-core-v1"
PROFILE_PATH = f"conformance/profiles/{PROFILE}.json"
TSX_PATH = "node_modules/tsx/dist/cli.mjs"
RUNNER_PATH = "conformance/runner/run.ts"
PNPM = "pnpm@11.28.12"
REQUIRED_CASES = frozenset(
    {
        "acp.v1.initialize.handshake",
        "acp.v1.session.new.basic",
        "acp.v1.session.prompt.single_turn",
        "acp.v1.session.update.termination",
        "acp.v1.session.cancel.idle",
        "acp.v1.session.prompt.multi_turn",
        "acp.v1.errors.invalid_params",
        "acp.v1.errors.invalid_prompt_session_type",
        "acp.v1.errors.unknown_session",
        "acp.v1.session.prompt.echo_empty",
        "acp.v1.session.prompt.unrecognized",
        "acp.v1.errors.invalid_params.cwd_null",
        "acp.v1.session.prompt.structured_blocks",
        "acp.v1.session.prompt.background_completion",
    }
)


def upstream_source(checkout: Path) -> dict[str, str]:
    """Admit the pinned upstream tree with exactly the approved unstaged patch."""
    root = Path(git(["rev-parse", "--show-toplevel"], checkout)).resolve()
    if root != checkout.resolve():
        raise ValueError("select the root of the dedicated upstream checkout")
    if git(["rev-parse", "HEAD"], root) != UPSTREAM_COMMIT:
        raise ValueError("upstream checkout is not at the pinned commit")
    if git(["rev-parse", f"HEAD:{LIFETIME_PATH}"], root) != ORIGINAL_BLOB:
        raise ValueError("upstream original lifetime blob does not match the pin")

    # The shared Git helper strips surrounding whitespace, including the first porcelain status column.
    status = git(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none"], root)
    index = git(["ls-files", "-v", "-z"], root).rstrip("\0").split("\0")
    if status != f"M {LIFETIME_PATH}\0" or any(not entry.startswith("H ") for entry in index):
        raise ValueError("upstream working tree must contain only the approved unstaged lifetime patch")
    patched = git(["hash-object", "--path", LIFETIME_PATH, LIFETIME_PATH], root)
    if patched != PATCHED_BLOB:
        raise ValueError("upstream lifetime patch does not match the approved blob")
    return {"commit": UPSTREAM_COMMIT, "original_blob": ORIGINAL_BLOB, "patched_blob": patched}


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def installed_inputs(checkout: Path) -> dict[str, str]:
    """Record the frozen install independently of Git status, which ignores node_modules."""
    modules = checkout / "node_modules"
    manifest = modules / ".modules.yaml"
    if json.loads(manifest.read_bytes()).get("packageManager") != PNPM:
        raise ValueError(f"prepare the upstream checkout with {PNPM}")
    installed_lock = modules / ".pnpm/lock.yaml"
    pinned_lock = checkout / "pnpm-lock.yaml"
    installed_text = installed_lock.read_text(encoding="utf-8")
    if pinned_lock.read_text(encoding="utf-8") != installed_text:
        raise ValueError("the installed pnpm lockfile does not match the upstream lockfile")
    tsx = (checkout / TSX_PATH).resolve(strict=True)
    if not tsx.is_relative_to(modules.resolve()) or not tsx.is_file() or modules.resolve() != modules:
        raise ValueError("the installed tsx entry point must be inside this checkout's node_modules")
    return {
        "manager": PNPM,
        "lock_blob": git(["rev-parse", "HEAD:pnpm-lock.yaml"], checkout),
        "installed_lock_sha256": file_digest(installed_lock),
        "manifest_sha256": file_digest(manifest),
        "tsx_sha256": file_digest(tsx),
    }


def optimus_source(repo: Path) -> dict[str, object]:
    """Bind even provisional runs to their tracked edits and exact untracked inputs."""
    head = git(["rev-parse", "HEAD"], repo)
    status = git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], repo)
    diff = git(["diff", "--binary", "--no-ext-diff", "--no-textconv", "HEAD", "--"], repo)
    untracked = git(["ls-files", "--others", "--exclude-standard", "-z"], repo).split("\0")
    return {
        "head": head,
        "dirty": bool(status),
        "status_sha256": hashlib.sha256(status.encode()).hexdigest(),
        "diff_sha256": hashlib.sha256(diff.encode()).hexdigest(),
        "untracked_sha256": {name: file_digest(repo / name) for name in untracked if name},
    }


def validate_report(report: object) -> list[dict[str, Any]]:
    """Reject a partial, malformed, unsuccessful or different profile."""
    if not isinstance(report, dict) or report.get("profileId") != PROFILE:
        raise ValueError(f"expected upstream profile {PROFILE}")
    count = len(REQUIRED_CASES)
    totals = report.get("totals")
    if (
        not isinstance(totals, dict)
        or totals != {"cases": count, "passed": count, "failed": 0}
        or any(type(value) is not int for value in totals.values())
    ):
        raise ValueError(f"expected {count} cases, {count} passed and no failures")
    rows = report.get("results")
    if not isinstance(rows, list) or len(rows) != count:
        raise ValueError(f"expected {count} case results")
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not isinstance(case_id := row.get("id"), str) or case_id not in REQUIRED_CASES or case_id in seen:
            raise ValueError("unknown, malformed or duplicate case ID")
        if row.get("passed") is not True or "error" in row or type(row.get("durationMs")) is not int or row["durationMs"] < 0:
            raise ValueError(f"case {case_id} did not record a valid pass")
        seen.add(case_id)
    return rows


def stub_request_count(rows: list[dict[str, Any]], port: int) -> int:
    """Require traffic exclusively to the refuse-all stub, with no served replies."""
    if (
        not rows
        or not isinstance(start := rows[0], dict)
        or (start.get("event") != "start" or start.get("port") != port or start.get("cases") != [])
    ):
        raise ValueError("missing reject-all stub readiness")
    requests = rows[1:]
    if requests and isinstance(requests[-1], dict) and requests[-1].get("event") == "stop" and set(requests[-1]) <= {"event", "at"}:
        requests = requests[:-1]
    if not requests or any(
        not isinstance(row, dict)
        or type(row.get("status")) is not int
        or row["status"] != 500
        or row.get("outcome") != "unexpected_case"
        or "event" in row
        for row in requests
    ):
        raise ValueError("expected nonzero stub traffic and only HTTP 500 refusals")
    return len(requests)


def startup_observations(report: dict[str, Any], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Estimate start-to-initialize-arrival per case using the unmodified runner and Optimus trace."""
    results = report["results"]
    arrivals = [
        row["timestamp"]
        for row in rows
        if row.get("location") == "server.py:process_request:entry" and row.get("data", {}).get("method") == "initialize"
    ]
    if len(arrivals) != len(results) or any(type(arrival) is not int for arrival in arrivals):
        raise ValueError("cannot associate exactly one initialize arrival with each case")
    report_start = datetime.fromisoformat(report["startedAt"])
    if report_start.utcoffset() is None:
        raise ValueError("the upstream report has no start time offset")
    start = round(report_start.timestamp() * 1000)
    observations = []
    for result, arrival in zip(results, arrivals, strict=True):
        observations.append({"id": result["id"], "initialize_arrival_estimate_ms": arrival - start})
        start += result["durationMs"]
    return observations
