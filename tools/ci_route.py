"""Which CI route a pull request takes: `documentary` or `full` (ADR-052 Decision 3, #735).

The workflow runs the base commit's copy of this file, so a pull request cannot change the rules it is judged by. It
uses the standard library only. Anything it does not positively admit, and any error, is the full route.

    python ci_route.py classify --repo DIR --event FILE --record FILE
    python ci_route.py tests     # the documentary route's test arguments, one per line
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path, PurePosixPath

CLOSURE = "reports/plan12-memory-m2c/closure.json"
CLOSURE_SCHEMA = "plan12-memory-m2c.closure.v1"
# The documentary route's tests, run beside the `gates` profile.
DOCUMENTARY_TESTS = (
    "tests/unit/docs",
    "tests/unit/guardrails/test_ci_parity.py",
    "tests/unit/tools/test_doc_paths.py",
    "tests/unit/tools/test_github_work_tracking.py",
    "tests/unit/tools/test_plan115_docs.py",
    "tests/unit/tools/test_plan116_local_startup_docs.py",
    "tests/unit/tools/test_run_plan117_custody_feasibility.py",
    "tests/unit/tools/test_verify_masterplan_impact.py",
    "tests/integration/release/test_phase1_release_gate_cli.py",
)
# Standing documents whose every reading test is in DOCUMENTARY_TESTS or the gates profile (reviewed). Any other
# document that another tracked non-Markdown file names takes the full route.
REVIEWED = frozenset(
    {
        "README.md",
        "CONTRIBUTING.md",
        "docs/README.md",
        "docs/decisions/README.md",
        "docs/superpowers/plans/README.md",
        "docs/superpowers/plans/2026-07-01-phase-1-roadmap.md",
        "docs/superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md",
        "docs/superpowers/plans/hardening-runtime-quality-masterplan.md",
    }
)
_ABSENT, _REGULAR = "000000", "100644"


class FullRoute(Exception):
    """Why this change takes the full route."""


def _git(repo: Path, *arguments: str) -> bytes:
    return subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True).stdout  # noqa: S603, S607 - fixed program


def changes(repo: Path, base: str, head: str) -> list[tuple[str, str]]:
    """Every changed path as (status, path). `--no-renames` shows both sides of a rename as a deletion and an addition."""
    fields = _git(repo, "diff", "--raw", "--no-renames", "--no-abbrev", "-z", f"{base}...{head}").decode("utf-8").split("\0")
    found = []
    for meta, path in zip(fields[:-1:2], fields[1::2], strict=True):
        old_mode, new_mode, _, _, status = meta.lstrip(":").split(" ")
        if status not in ("A", "M", "D") or {old_mode, new_mode} - {_ABSENT, _REGULAR}:
            raise FullRoute(f"{path}: not an ordinary added, modified or deleted file")
        found.append((status, path))
    if not found:
        raise FullRoute("empty diff")
    return found


def _is_document(path: str) -> bool:
    if path in ("README.md", "CONTRIBUTING.md"):
        return True
    return path.startswith(("docs/", "reports/")) and path.endswith(".md") and not path.startswith("reports/plan-11-26")


def _named_elsewhere(repo: Path, head: str, path: str, *, reports: bool) -> str | None:
    """A tracked file outside the documentary tests that names this document, so a test there may read it."""
    parts = PurePosixPath(path).parts
    name = "/".join(parts[-2:]) if parts[-1] == "README.md" else parts[-1]
    outside = [f":(exclude){entry}" for entry in (*DOCUMENTARY_TESTS, "*.md", "tools/ci_route.py")]
    if not reports:
        outside.append(":(exclude)reports")
    completed = subprocess.run(  # noqa: S603 - fixed program
        ["git", "grep", "-lF", "-e", name, head, "--", ".", *outside], cwd=repo, capture_output=True, check=False
    )  # noqa: S607
    if completed.returncode not in (0, 1):
        raise FullRoute(f"{path}: the reader search failed")
    return completed.stdout.decode("utf-8").splitlines()[0] if completed.returncode == 0 else None


def _check_closure(repo: Path, base: str, head: str, status: str) -> None:
    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        if len(dict(pairs)) != len(pairs):
            raise FullRoute(f"{CLOSURE}: duplicate key")
        return dict(pairs)

    if status != "M":
        raise FullRoute(f"{CLOSURE}: added or deleted")
    old, new = (json.loads(_git(repo, "show", f"{commit}:{CLOSURE}").decode("utf-8"), object_pairs_hook=unique) for commit in (base, head))
    if not isinstance(new, dict) or new.get("schema") != CLOSURE_SCHEMA or set(new) != set(old):
        raise FullRoute(f"{CLOSURE}: unknown schema or fields")


def _admit(repo: Path, base: str, head: str, status: str, path: str, added: set[str]) -> None:
    if path == CLOSURE:
        _check_closure(repo, base, head, status)
        return
    if not _is_document(path):
        raise FullRoute(f"{path}: not a documentary path")
    if path in REVIEWED and status == "M":
        return
    if status == "M" and "archive" in PurePosixPath(path).parts:
        raise FullRoute(f"{path}: a changed archived document")
    if status == "D" and not any(PurePosixPath(other).name == PurePosixPath(path).name for other in added):
        raise FullRoute(f"{path}: deleted, not moved")
    # A moved document is still found by name (tools/doc_paths.py), so the historical records in reports/ that name it stay valid.
    reader = _named_elsewhere(repo, head, path, reports=status == "M")
    if reader is not None:
        raise FullRoute(f"{path}: named by {reader}")


def classify(repo: Path, event: dict[str, object]) -> dict[str, object]:
    """The route record. Never raises: a problem is the full route with its reason."""
    record: dict[str, object] = {
        "schema": "ci-route-v1",
        "route": "full",
        "base": None,
        "head": None,
        "merge": os.environ.get("GITHUB_SHA"),
    }
    try:
        pull = event.get("pull_request")
        if not isinstance(pull, dict):
            raise FullRoute("not a pull request")
        base, head = str(pull["base"]["sha"]), str(pull["head"]["sha"])
        record.update(base=base, head=head)
        if any(label["name"] == "ci:full" for label in pull["labels"]):
            raise FullRoute("label ci:full")
        base = _git(repo, "merge-base", base, head).decode("ascii").strip()
        found = changes(repo, base, head)
        record["changes"] = found
        added = {path for status, path in found if status == "A"}
        for status, path in found:
            _admit(repo, base, head, status, path, added)
    except FullRoute as why:
        record["reason"] = str(why)
    except Exception as error:  # noqa: BLE001 - fail closed: any classifier error is the full route
        record["reason"] = f"classifier error: {type(error).__name__}"
    else:
        record.update(
            route="documentary",
            reason="every changed path is an admitted document",
            coverage="not recomputed: ADR-052 Decision 3; the push to main after the merge runs in full",
        )
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])  # type: ignore[union-attr]
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("tests")
    classified = commands.add_parser("classify")
    for name in ("repo", "event", "record"):
        classified.add_argument(f"--{name}", type=Path, required=True)
    arguments = parser.parse_args(argv)
    if arguments.command == "tests":
        print("\n".join(DOCUMENTARY_TESTS))
        return 0
    try:
        event = json.loads(arguments.event.read_text(encoding="utf-8"))
    except OSError, ValueError:
        event = {}
    record = classify(arguments.repo, event)
    arguments.record.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    print(f"ci-route: {json.dumps(record['route'])} {json.dumps(record['reason'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
