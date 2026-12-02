"""ADR-052 Decision 1: tests/ci-tool-job.txt partitions the test files between the product job and the tool job."""

from __future__ import annotations

from pathlib import Path

from tools.tracked_repository_files import tracked_repository_files

ROOT = Path(__file__).resolve().parents[3]
LIST = ROOT / "tests" / "ci-tool-job.txt"
# Product tests of src/optimus/tools, never listed (ADR-052), and the files measured as the only cover of a product line.
NEVER_LISTED = {
    f"tests/unit/tools/{name}.py"
    for name in (
        "test_tool_registry", "test_tool_policy", "test_mutation_tools", "test_line_endings", "test_atomic_write",
        "test_approval_key_tools", "test_bounded_command", "test_evidence_gather", "test_evidence_gather_plan117_v5",
        "test_plan117_current_client_collector", "test_plan12_memory_m2b_launch", "test_plan12_memory_m6",
        "test_plan12_stage_c_launch_rehearsal", "test_process_tree", "test_run_plan117_custody_feasibility",
        "test_run_plan996_acpx_security_evidence",
    )
}


def _listed() -> list[str]:
    return [line for line in LIST.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]


def _problems(listed: list[str], test_files: set[str]) -> list[str]:
    """Why the list is not a partition: the tool job runs exactly the list, the product job every other test file."""
    problems = [f"listed more than once: {name}" for name in sorted({name for name in listed if listed.count(name) > 1})]
    problems += [f"listed but not a tracked test file, so it would run in neither job: {name}" for name in sorted(set(listed) - test_files)]
    problems += [f"outside tests/unit/tools: {name}" for name in listed if not name.startswith("tests/unit/tools/")]
    problems += [f"must stay in the product job: {name}" for name in sorted(set(listed) & NEVER_LISTED)]
    return problems


def _test_files() -> set[str]:
    files = tracked_repository_files(ROOT, pathspecs=("tests",))
    return {path.relative_to(ROOT).as_posix() for path in files if path.name.startswith("test_") and path.suffix == ".py"}


def test_every_test_file_is_in_exactly_one_job() -> None:
    listed, test_files = _listed(), _test_files()
    assert _problems(listed, test_files) == []
    assert listed and listed == sorted(listed)
    assert NEVER_LISTED <= test_files - set(listed)


def test_the_partition_check_refuses_each_broken_list() -> None:
    files = {"tests/unit/tools/test_a.py", "tests/unit/acp/test_b.py", *NEVER_LISTED}
    assert _problems(["tests/unit/tools/test_a.py"], files) == []
    for broken in (
        ["tests/unit/tools/test_a.py"] * 2, ["tests/unit/tools/test_gone.py"], ["tests/unit/acp/test_b.py"], [min(NEVER_LISTED)],
    ):
        assert _problems(broken, files), broken
