"""Plan 12.17 Task 6 (A2 by a real wait): the agent-run suite answers a stored plan's permission only inside a window computed from
Optimus's own trace rows (tests/fixtures/acp_scenarios/late_release.mjs), never at a fixed delay."""

from __future__ import annotations

import json
import shutil
import subprocess
from typing import Any

import pytest

from tests.support.acp_scenarios import FIXTURE

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node runs the suite's runner")
START = 1_800_000_000_000
DEADLINE = START + 3_590_000
HOUR = 3_600_000


def _window(rows: list[dict[str, Any]], after: float = 5, started: int = START) -> dict[str, Any]:
    script = (
        f"import({json.dumps((FIXTURE / 'late_release.mjs').as_uri())}).then((m) => "
        f"process.stdout.write(JSON.stringify(m.lateWindow({json.dumps(rows)}, {started}, {after}))));"
    )
    out = subprocess.run([NODE, "--input-type=module", "-e", script], capture_output=True, text=True, check=True)  # type: ignore[list-item]
    return json.loads(out.stdout)


def _rows(*, plan_expiry: int = START + 2_000 + HOUR, evidence: str | None = None, run: str = "r1", extra: list[Any] = ()) -> list[Any]:
    return [
        {"timestamp": START - 10, "message": "dependency.run_opened", "data": {"run_id": "old", "deadline_ms": 1}},  # an earlier turn
        {"timestamp": START + 100, "message": "dependency.run_opened", "data": {"run_id": run, "deadline_ms": DEADLINE}},
        {"timestamp": START + 900, "message": "dependency.dispatch", "data": {"run_id": run, "round": 1, "attempt": 1, "blocks": ["b"]}},
        {
            "timestamp": START + 2_000,
            "message": "dependency.plan_bound",
            "data": {"plan_hash": "h", "receipt_id": "r", "plan_expires_at_ms": plan_expiry, "evidence_valid_until": evidence},
        },
        *extra,
    ]


def test_the_release_is_computed_from_the_signed_deadline_inside_both_lifetimes() -> None:
    facts = _window(_rows(evidence="2027-01-16T00:00:00Z"))
    assert facts == {
        "run_id": "r1",
        "deadline_ms": DEADLINE,
        "plan_expires_at_ms": START + 2_000 + HOUR,
        "evidence_valid_until": "2027-01-16T00:00:00Z",
        "release_ms": DEADLINE + 5_000,
    }


def test_immutable_evidence_has_no_limit_and_only_the_plan_bounds_the_window() -> None:
    assert "error" not in _window(_rows(evidence=None))


@pytest.mark.parametrize(
    ("rows", "after"),
    [
        pytest.param(_rows(plan_expiry=DEADLINE + 9_999), 5, id="plan-expires-inside-the-margin"),
        pytest.param(_rows(evidence="2027-01-15T08:59:59Z"), 5, id="evidence-expires-first"),  # START is 08:00:00Z; the release 08:59:55Z
        pytest.param(_rows(), 60, id="a-late-release-past-the-plan"),
        pytest.param(_rows(evidence="not a time"), 5, id="unreadable-evidence-limit"),
    ],
)
def test_outside_the_window_nothing_is_answered(rows: list[Any], after: float) -> None:
    assert _window(rows, after)["error"] == "UNRUN: no window"


@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(_rows()[:2] + _rows()[3:], id="no-dispatch"),
        pytest.param(
            _rows(extra=[{"timestamp": START + 3_000, "message": "dependency.dispatch", "data": {"run_id": "r2"}}]), id="two-runs"
        ),
        pytest.param(_rows(extra=[_rows()[3]]), id="two-bound-plans"),
        pytest.param(_rows()[2:], id="dispatch-without-its-opening"),
    ],
)
def test_anything_but_one_run_and_one_bound_plan_is_unrun(rows: list[Any]) -> None:
    assert _window(rows)["error"].startswith("UNRUN: expected one dispatched run")
