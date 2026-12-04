"""ADR-055: the product shards' evidence and the one combine job that decides the floors."""

from __future__ import annotations

from pathlib import Path

import yaml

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
