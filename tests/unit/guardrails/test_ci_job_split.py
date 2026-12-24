"""Guardrails product-shard and independent dependency-audit job contracts."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.unit.guardrails.test_ci_parity import _DOCUMENTARY, _FULL, _run_aggregate
from tools import check_product_coverage as gate
from tools.testing.test_profiles import CI_JOBS

ROOT = Path(__file__).resolve().parents[3]


def _workflow_jobs() -> dict:
    return yaml.safe_load((ROOT / ".github" / "workflows" / "guardrails.yml").read_text(encoding="utf-8"))["jobs"]


def test_the_matrix_shards_are_exactly_the_jobs_the_selection_knows() -> None:
    jobs = _workflow_jobs()
    shards = {prefix: jobs[name]["strategy"]["matrix"]["shard"] for prefix, name in (("product", "product-tests"), ("tools", "tool-tests"))}
    assert tuple(f"{prefix}-{number}" for prefix, numbers in shards.items() for number in numbers) == CI_JOBS
    assert jobs["product-tests"]["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2]}}
    assert jobs["product-tests"]["env"] == {"SHARD": "${{ matrix.shard }}"}


def test_the_combined_floors_read_exactly_the_two_shards_own_evidence() -> None:
    """ADR-055: each shard uploads its data under a visible name; one job combines both artifacts and alone decides the floors."""
    jobs = _workflow_jobs()
    product = {step["name"]: step for step in jobs["product-tests"]["steps"]}
    assert product["Keep the shard's coverage data"]["run"] == f'cp .coverage "${{RUNNER_TEMP}}/product-coverage/{gate.SHARD_DATA}"'
    assert Path(product["Product tests with coverage"]["run"].split("--report-json ")[1].split('"')[1]).with_suffix(".run.json").name == (
        gate.SHARD_RECORD
    )
    artifact = product["Upload product test evidence"]["with"]["name"]
    assert product["Record the partition facts"]["env"] == {"ARTIFACT": artifact} and "matrix.shard" in artifact
    combine = jobs["product-coverage"]["steps"]
    downloads = [step["with"] for step in combine if "download-artifact" in step.get("uses", "")]
    assert downloads == [
        {"name": f"${{{{ needs.product-tests.outputs.artifact_{n} }}}}", "path": f"${{{{ runner.temp }}}}/shards/product-{n}"}
        for n in (1, 2)
    ]
    (step,) = [step for step in combine if "check_product_coverage.py" in step.get("run", "")]
    assert '--combine-product "${RUNNER_TEMP}/shards" --groups tools/product-coverage-groups.json' in step["run"]
    for key in ("universe", "universe_sha256", "selected", "artifact"):
        assert {jobs["product-tests"]["outputs"][f"{key}_{n}"] for n in (1, 2)} == {
            f"${{{{ steps.partition.outputs.{key}_{n} }}}}" for n in (1, 2)
        }


def test_every_job_that_runs_the_ast_grep_rule_test_provisions_the_hook_first() -> None:
    """tests/unit/tools/test_debug_trace_message_rule.py errors without the hook environment. The tool shards run it, and so
    does the documentary job's gates tier (found by the route's first real run, issue 785)."""
    jobs = _workflow_jobs()
    for name in ("tool-tests", "documentary-tests"):
        runs = [str(step.get("run", "")) for step in jobs[name]["steps"]]
        provision = runs.index("uv run pre-commit run optimus-ast-grep --all-files")
        assert all(provision < position for position, run in enumerate(runs) if "pytest" in run), name


def test_each_product_shard_uploads_its_per_test_durations() -> None:
    """ADR-052 condition 6: the shard's run prints every duration and writes them to a report inside its uploaded folder."""
    product = {step["name"]: step for step in _workflow_jobs()["product-tests"]["steps"]}
    run = product["Product tests with coverage"]
    report = run["env"]["PYTEST_ADDOPTS"].removeprefix("--junitxml=")
    assert run["env"] == {"PYTEST_ADDOPTS": f"--junitxml={report}"} and report.endswith(".xml")
    assert Path(report).parent.as_posix() == product["Upload product test evidence"]["with"]["path"].rstrip("/")
    assert gate.product_suite_args("product-1")[-1] == "--durations=0"


def test_the_dependency_audit_has_an_isolated_runner() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/guardrails.yml").read_text(encoding="utf-8"))
    assert workflow["permissions"] == {"contents": "read"}
    audit = workflow["jobs"]["dependency-audit"]
    assert audit == {
        "runs-on": "ubuntu-latest",
        "steps": [
            {
                "name": "Checkout",
                "uses": "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
                "with": {"persist-credentials": False},
            },
            {
                "name": "Install uv",
                "uses": "astral-sh/setup-uv@caf0cab7a618c569241d31dcd442f54681755d39",
                "with": {"enable-cache": False},
            },
            {"name": "Install Python", "run": "uv python install 3.14"},
            {
                "name": "optimus-check: dependency-audit",
                "timeout-minutes": 15,
                "env": {"UV_KEYRING_PROVIDER": "disabled"},
                "run": "uv run --locked --script tools/check_dependency_audit.py",
            },
        ],
    }
    scans = [
        (name, step["name"])
        for name, job in workflow["jobs"].items()
        for step in job["steps"]
        if "tools/check_dependency_audit.py" in step.get("run", "")
    ]
    assert scans == [("dependency-audit", "optimus-check: dependency-audit")]


def test_static_checks_keep_their_order_with_redis_last() -> None:
    static = _workflow_jobs()["static-checks"]
    assert set(static) == {"runs-on", "services", "steps"}
    assert static["runs-on"] == "ubuntu-latest"
    assert [step["name"] for step in static["steps"]] == [
        "Checkout",
        "optimus-check: workflow-security",
        "Install uv",
        "Install Node",
        "Install Python",
        "Install dependencies",
        "Spring support snapshot age",
        "optimus-check: noneditable-package",
        "optimus-check: hygiene",
        "optimus-check: ruff",
        "Verify formatter checkout index",
        "optimus-check: ruff-format",
        "optimus-check: bandit",
        "optimus-check: ast-grep",
        "optimus-check: config-trust-scan",
        "optimus-check: secret-scan",
        "optimus-check: mypy",
        "optimus-check: mypy-win32",
        "optimus-check: mypy-audit",
        "optimus-check: mypy-audit-win32",
        "Live tier: requires_redis",
    ]
    assert all("continue-on-error" not in step for step in static["steps"])


def test_the_aggregate_reads_both_independent_job_results() -> None:
    aggregate = _workflow_jobs()["clean-environment-recheck"]
    assert {"dependency-audit", "static-checks"} <= set(aggregate["needs"])
    (step,) = aggregate["steps"]
    assert step["env"]["AUDIT"] == "${{ needs.dependency-audit.result }}"
    assert step["env"]["STATIC"] == "${{ needs.static-checks.result }}"


@pytest.mark.parametrize("valid_route", [_FULL, _DOCUMENTARY], ids=["full", "documentary"])
@pytest.mark.parametrize(
    "audit_result",
    ["failure", "skipped", "cancelled", "", None, "unknown"],
    ids=["failed", "skipped", "cancelled", "empty", "missing", "unknown"],
)
def test_the_aggregate_denies_each_invalid_audit_result(tmp_path: Path, valid_route: dict[str, str], audit_result: str | None) -> None:
    if audit_result is None:
        result = _run_aggregate(tmp_path, valid_route, unset="AUDIT")
    else:
        result = _run_aggregate(tmp_path, {**valid_route, "AUDIT": audit_result})
    output = result.stdout + result.stderr
    errors = [line for line in output.splitlines() if line.startswith("::error::")]
    shown_result = "missing" if audit_result is None else audit_result
    assert result.returncode != 0, output
    assert len(errors) == 1 and f"audit={shown_result} static=success" in errors[0], output


@pytest.mark.parametrize(
    ("changes", "diagnostic"),
    [
        pytest.param({"AUDIT": "failure", "STATIC": "failure"}, "audit=failure static=failure", id="audit-and-static"),
        pytest.param({"AUDIT": "failure", "PRODUCT": "failure"}, "audit=failure static=success", id="audit-and-routed"),
        pytest.param({"STATIC": "failure"}, "audit=success static=failure", id="static-only"),
        pytest.param({"COMBINE": "failure"}, "route/job case: full/success/failure/success/skipped", id="coverage"),
    ],
)
def test_the_aggregate_preserves_independent_failures(tmp_path: Path, changes: dict[str, str], diagnostic: str) -> None:
    result = _run_aggregate(tmp_path, {**_FULL, **changes})
    output = result.stdout + result.stderr
    errors = [line for line in output.splitlines() if line.startswith("::error::")]
    assert result.returncode != 0, output
    assert len(errors) == 1 and diagnostic in errors[0], output
    assert all(f"{key.lower()}={value}" in result.stdout for key, value in changes.items()), output
