"""ADR-052 Decision 1: tests/ci-tool-job.txt partitions the test files between the product job and the tool job."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools.testing import test_profiles
from tools.tracked_repository_files import tracked_repository_files

ROOT = Path(__file__).resolve().parents[3]
LIST = ROOT / "tests" / "ci-tool-job.txt"
# Product tests of src/optimus/tools, never listed (ADR-052), and the files measured as the only cover of a product line.
NEVER_LISTED = {
    f"tests/unit/tools/{name}.py"
    for name in (
        "test_tool_registry",
        "test_tool_policy",
        "test_mutation_tools",
        "test_line_endings",
        "test_atomic_write",
        "test_approval_key_tools",
        "test_bounded_command",
        "test_evidence_gather",
        "test_evidence_gather_plan117_v5",
        "test_plan117_current_client_collector",
        "test_plan12_memory_m2b_launch",
        "test_plan12_memory_m6",
        "test_plan12_stage_c_launch_rehearsal",
        "test_process_tree",
        "test_run_plan117_custody_feasibility",
        "test_run_plan996_acpx_security_evidence",
        # Named by per-test coverage after the shadow-equality job of PR 799 reported lost lines (2026-12-03).
        "test_plan12_stage_c_schedule",
        "test_probe_p11_zed_session_load",
        "test_qualification_run",
        "test_verify_plan117_v5_current_client_evidence",
    )
}

# Its nested `pytest --cov` erases the repository's coverage data files, so it never runs in a job that writes them.
NESTED_COVERAGE = "tests/unit/tools/test_run_context_xdist.py"


def _shards() -> dict[str, tuple[str, ...]]:
    return test_profiles.ci_tool_shards(LIST.read_text(encoding="utf-8"))


def _problems(listed: list[str], test_files: set[str]) -> list[str]:
    """Why the list is not a partition: the tool job runs exactly the list (each file in one shard), the product job every other test file."""
    problems = [f"listed more than once: {name}" for name in sorted({name for name in listed if listed.count(name) > 1})]
    problems += [f"listed but not a tracked test file, so it would run in neither job: {name}" for name in sorted(set(listed) - test_files)]
    problems += [f"outside tests/unit/tools: {name}" for name in listed if not name.startswith("tests/unit/tools/")]
    problems += [f"must stay in the product job: {name}" for name in sorted(set(listed) & NEVER_LISTED)]
    return problems


def _test_files() -> set[str]:
    files = tracked_repository_files(ROOT, pathspecs=("tests",))
    return {path.relative_to(ROOT).as_posix() for path in files if path.name.startswith("test_") and path.suffix == ".py"}


def test_every_test_file_is_in_exactly_one_job() -> None:
    shards, test_files = _shards(), _test_files()
    listed = [name for files in shards.values() for name in files]
    assert _problems(listed, test_files) == []
    assert all(list(files) == sorted(files) for files in shards.values())
    assert NEVER_LISTED <= test_files - set(listed)
    assert NESTED_COVERAGE in listed


def test_the_four_jobs_select_every_node_exactly_once() -> None:
    nodes = ("a.py::test_x", "a.py::test_y[1]", "b.py::test_z", "c.py::test_z", "tests/unit/acp/test_b.py::test_z")
    shards = test_profiles.ci_tool_shards("# why\n[1]\na.py\n[2]\nb.py\n[3]\nc.py\n")
    assert [test_profiles.ci_job_nodes(nodes, shards, job) for job in test_profiles.CI_JOBS] == [
        nodes[4:],
        nodes[:2],
        nodes[2:3],
        nodes[3:4],
    ]
    with pytest.raises(test_profiles.ClassificationError):
        test_profiles.ci_job_nodes(nodes, shards, "tools")
    # An empty list, an empty, missing, unknown or repeated shard, or a file outside every shard is never read as a list.
    for text in ("", "[1]\na\n[2]\n[3]\nc\n", "[1]\na\n[2]\nb\n", "[1]\na\n[2]\nb\n[3]\nc\n[4]\nd\n", "[1]\na\n[1]\nb\n", "a\n[1]\nb\n"):
        with pytest.raises(test_profiles.ClassificationError):
            test_profiles.ci_tool_shards(text)


def test_the_partition_check_refuses_each_broken_list() -> None:
    files = {"tests/unit/tools/test_a.py", "tests/unit/acp/test_b.py", *NEVER_LISTED}
    assert _problems(["tests/unit/tools/test_a.py"], files) == []
    for broken in (
        ["tests/unit/tools/test_a.py"] * 2,
        ["tests/unit/tools/test_gone.py"],
        ["tests/unit/acp/test_b.py"],
        [min(NEVER_LISTED)],
    ):
        assert _problems(broken, files), broken
