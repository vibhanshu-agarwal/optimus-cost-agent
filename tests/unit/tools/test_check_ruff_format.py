"""Exercise formatter selection and byte sources through Git and Ruff."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from tests.support import child_keyring
from tools import check_ruff_format

ROOT = Path(__file__).resolve().parents[3]
CHECKER = ROOT / "tools/check_ruff_format.py"


def _git(repo: Path, *args: str, env: dict[str, str] | None = None, stdin: bytes | None = None) -> bytes:
    return subprocess.run(
        [
            "git",
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.longpaths=true",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Formatter Test",
            "-c",
            "user.email=formatter@example.invalid",
            *args,
        ],
        cwd=repo,
        env=env,
        input=stdin,
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def _write(repo: Path, path: str, text: str) -> Path:
    destination = repo / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(text.encode("utf-8"))
    return destination


def _commit(repo: Path, description: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", description)
    return _git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    checkout = tmp_path / "repo"
    checkout.mkdir()
    _git(checkout, "init", "-q", "-b", "main")
    _write(checkout, "src/a.py", "value = 1\n")
    _write(checkout, "tests/unchanged.py", "old=1\n")
    for config in ("pyproject.toml", "src/ruff.toml"):
        destination = checkout / config
        shutil.copyfile(ROOT / config, destination)
    _commit(checkout, "initial")
    return checkout


def _invoke(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CHECKER), *args],
        cwd=repo,
        env=child_keyring.environment(os.environ if env is None else env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _expect(result: subprocess.CompletedProcess[str], code: int, text: str) -> None:
    assert result.returncode == code, (result.stdout, result.stderr)
    assert text in result.stdout + result.stderr


def _pr_env(repo: Path, base: str, head: str) -> dict[str, str]:
    event = repo.parent / "event.json"
    event.write_text(json.dumps({"pull_request": {"base": {"sha": base}, "head": {"sha": head}}}), encoding="utf-8")
    return {**os.environ, "GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": str(event)}


@pytest.mark.parametrize(
    ("stage", "worktree", "code"),
    [
        ("value = 2\n", "value=3\n", 0),
        ("value=2\n", "value = 3\n", 1),
    ],
)
def test_staged_bytes_control_the_gate(repo: Path, stage: str, worktree: str, code: int) -> None:
    source = _write(repo, "src/a.py", stage)
    _git(repo, "add", "src/a.py")
    source.write_bytes(worktree.encode())
    index = (repo / ".git/index").read_bytes()
    result = _invoke(repo)
    _expect(result, code, "selected=1")
    assert source.read_bytes() == worktree.encode()
    assert (repo / ".git/index").read_bytes() == index


def test_zero_checks_config_without_selecting_unstaged_or_untracked_paths(repo: Path) -> None:
    _write(repo, "src/a.py", "value=3\n")
    _write(repo, "src/untracked.py", "another=3\n")
    _expect(_invoke(repo), 0, "selected=0")
    _write(repo, "src/ruff.toml", '[format]\nquote-style = "single"\n')
    _git(repo, "add", "src/ruff.toml")
    _expect(_invoke(repo), 2, "src/ruff.toml")


def test_staged_config_controls_the_gate(repo: Path) -> None:
    config = repo / "pyproject.toml"
    original = config.read_bytes()
    config.write_bytes(b"[invalid")
    _git(repo, "add", "pyproject.toml")
    config.write_bytes(original)
    _expect(_invoke(repo), 2, "pyproject.toml")


def test_unexpected_nested_ruff_config_fails_closed_at_zero(repo: Path) -> None:
    _write(repo, "tests/sub/.ruff.toml", "line-length = 140\n")
    _git(repo, "add", "tests/sub/.ruff.toml")
    _expect(_invoke(repo), 2, "unsupported Ruff config")


def test_real_empty_blob_passes_but_intent_to_add_fails(repo: Path) -> None:
    _write(repo, "src/empty.pyi", "")
    _git(repo, "add", "src/empty.pyi")
    _expect(_invoke(repo), 0, "selected=1")
    _write(repo, "src/intent.py", "unformatted=1\n")
    _git(repo, "add", "-N", "src/intent.py")
    _expect(_invoke(repo), 2, "intent-to-add")


def test_default_excluded_tracked_path_is_checked_and_fixture_is_ignored(repo: Path) -> None:
    _write(repo, ".gitignore", "build/\n")
    _write(repo, "src/build/tracked.py", "value=2\n")
    _git(repo, "add", "-f", "src/build/tracked.py")
    _write(repo, "tests/fixtures/sample.py", "value=2\n")
    _git(repo, "add", "tests/fixtures/sample.py")
    result = _invoke(repo)
    _expect(result, 1, "selected=1")
    assert "src/build/tracked.py" in result.stdout


def test_alternate_index_uses_its_own_postimage(repo: Path) -> None:
    _write(repo, "src/a.py", "value=2\n")
    _git(repo, "add", "src/a.py")
    linked = repo.parent / "alternate"
    env = {**os.environ, "GIT_INDEX_FILE": str(linked)}
    _git(repo, "read-tree", "HEAD", env=env)
    _write(repo, "src/a.py", "value = 3\n")
    _git(repo, "add", "src/a.py", env=env)
    _expect(_invoke(repo, env=env), 0, "selected=1")
    _expect(_invoke(repo), 1, "selected=1")


def _ruff(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ruff", "format", "--no-cache", "--force-exclude", *args],
        cwd=repo,
        env=child_keyring.environment(os.environ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
    )


def _merge_lines(first: str = "first = 1", last: str = "last = 1") -> str:
    return f"{first}\nmid_one = 1\nmid_two = 2\nmid_three = 3\nmid_four = 4\n{last}\n"


def test_ci_uses_head_blob_and_config_when_merge_checkout_differs(repo: Path) -> None:
    _write(repo, "src/a.py", _merge_lines())
    original = _commit(repo, "split text fixture")
    _git(repo, "switch", "-qc", "pull")
    _write(repo, "src/a.py", _merge_lines(first="first = 2"))
    head = _commit(repo, "formatted pull")
    _git(repo, "switch", "-q", "main")
    _write(repo, "src/a.py", _merge_lines(last="last=2"))
    _write(repo, "src/non_pr.py", "unformatted=1\n")
    config_path = repo / "pyproject.toml"
    config_path.write_bytes(config_path.read_bytes().replace(b"line-length = 140", b"line-length = 100"))
    base = _commit(repo, "main drift alongside a pull edit")
    preview = _git(repo, "merge-tree", "--write-tree", base, head)
    assert _git(repo, "rev-parse", "HEAD").decode().strip() == base
    _git(repo, "merge", "-q", "--no-ff", head, "-m", "synthetic merge")
    assert _git(repo, "rev-parse", "HEAD^{tree}") == preview
    assert (repo / "src/a.py").read_text(encoding="utf-8") == _merge_lines(first="first = 2", last="last=2")
    _expect(_ruff(repo, "--check", "--", "src/a.py"), 1, "Would reformat")
    actual_head = _git(repo, "rev-parse", "HEAD").decode().strip()
    actual_index = (repo / ".git/index").read_bytes()
    result = _invoke(repo, "--ci", env=_pr_env(repo, base, head))
    _expect(result, 0, "selected=1")
    assert f"base={original} head={head} checkout_head={actual_head}" in result.stdout
    assert (repo / ".git/index").read_bytes() == actual_index
    assert _git(repo, "status", "--porcelain") == b""


def test_ci_rejects_a_bad_head_blob_even_when_the_checkout_blob_is_good(repo: Path) -> None:
    loose_call = 'value = build(\n    "first",\n    "second",\n    "third",\n    "fourth",\n    "fifth",\n    "last"\n)\n'
    _write(repo, "src/a.py", loose_call)
    _commit(repo, "split call fixture")
    _git(repo, "switch", "-qc", "pull")
    head_call = loose_call.replace('"first"', '"new"')
    _write(repo, "src/a.py", head_call)
    head = _commit(repo, "pull keeps an unformatted call")
    _expect(_ruff(repo, "--check", "--", "src/a.py"), 1, "Would reformat")
    _git(repo, "switch", "-q", "main")
    _write(repo, "src/a.py", loose_call.replace('"last"', '"last",'))
    base = _commit(repo, "main adds the trailing comma")
    _git(repo, "merge", "-q", "--no-ff", head, "-m", "synthetic merge")
    assert (repo / "src/a.py").read_text(encoding="utf-8") == head_call.replace('"last"', '"last",')
    _expect(_ruff(repo, "--check", "--", "src/a.py"), 0, "1 file already formatted")
    before = (repo / ".git/index").read_bytes()
    _expect(_invoke(repo, "--ci", env=_pr_env(repo, base, head)), 1, "src/a.py")
    assert (repo / ".git/index").read_bytes() == before
    assert _git(repo, "status", "--porcelain") == b""


@pytest.mark.parametrize("bad_id", ["HEAD", "f" * 40, "--help"])
def test_ci_rejects_nonexistent_or_unvalidated_event_ids(repo: Path, bad_id: str) -> None:
    base = _git(repo, "rev-parse", "HEAD").decode().strip()
    _expect(_invoke(repo, "--ci", env=_pr_env(repo, base, bad_id)), 2, "event head")


def test_valid_config_only_check(repo: Path) -> None:
    root_config = repo / "pyproject.toml"
    root_config.write_bytes(root_config.read_bytes() + b"\n# New project documentation.\n")
    _git(repo, "add", "pyproject.toml")
    _expect(_invoke(repo), 0, "zero-selection")


def test_staged_removals_renames_and_mode_changes(repo: Path) -> None:
    for path in ("outside.py", "src/outgoing.py", "tests/removed.py", "src/chmod.py"):
        _write(repo, path, "value=2\n")
    _commit(repo, "path operations fixture")
    _git(repo, "mv", "outside.py", "src/incoming.pyi")
    _git(repo, "mv", "src/outgoing.py", "outgoing.py")
    _git(repo, "rm", "tests/removed.py")
    _git(repo, "update-index", "--chmod=+x", "src/chmod.py")
    result = _invoke(repo)
    _expect(result, 1, "selected=2")
    assert "src/incoming.pyi" in result.stdout and "src/chmod.py" in result.stdout
    assert "outgoing" not in result.stdout and "removed" not in result.stdout


def test_exclusions_remain_exact_and_apply_to_direct_force_exclude(repo: Path) -> None:
    excluded = (
        "src/optimus/acp/settlement.py",
        "src/optimus/acp/lifecycle.py",
        "src/optimus/acp/outbound_writer.py",
        "tests/unit/optimus_gateway/wire_baseline_scenarios.py",
        "tests/unit/tools/plan1126_runtime_audit/test_composite_report.py",
        "tests/fixtures/generated.py",
        "docs/example.py",
        "reports/example.py",
    )
    included = (
        "src/optimus/acp/settlement_extra.py",
        "tests/fixtures_extra/generated.py",
        "tests/unit/tools/plan1126_runtime_audit/test_composite_report_extra.py",
    )
    for path in excluded + included:
        _write(repo, path, "value=2\n")
    _git(repo, "add", "-A")
    indexed = _invoke(repo)
    direct = _ruff(repo, "--check", "--", *excluded, *included)

    base = _git(repo, "rev-parse", "HEAD").decode().strip()
    head = _commit(repo, "add excluded files and their near neighbors")
    _git(repo, "switch", "--detach", base)
    hosted = _invoke(repo, "--ci", env=_pr_env(repo, base, head))

    for result in (indexed, hosted):
        _expect(result, 1, "selected=3")
        assert all(path in result.stdout for path in included)
        assert all(path not in result.stdout for path in excluded)
    _expect(direct, 1, "3 files would be reformatted")
    direct_output = direct.stdout.replace("\\", "/")
    assert all(path in direct_output for path in included)
    assert all(path not in direct_output for path in excluded)


@pytest.mark.parametrize(
    ("mode", "filename", "reason"),
    [
        ("120000", "src/link.py", "nonregular Python postimage"),
        ("120000", "src/ruff.toml", "nonregular config"),
    ],
)
def test_nonregular_index_postimage_is_rejected(repo: Path, mode: str, filename: str, reason: str) -> None:
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin=b"../elsewhere").decode().strip()
    _git(repo, "update-index", "--add", "--cacheinfo", f"{mode},{blob},{filename}")
    _expect(_invoke(repo), 2, reason)


def test_unmerged_entry_is_rejected_even_outside_python_scope(repo: Path) -> None:
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin=b"synthetic\n").decode().strip()
    _git(repo, "update-index", "--index-info", stdin=f"100644 {blob} 2\tdocs/unresolved.md\n".encode())
    _expect(_invoke(repo), 2, "unmerged index entry")


def test_invalid_python_reports_tool_error(repo: Path) -> None:
    _write(repo, "src/a.py", "def broken[\n")
    _git(repo, "add", "src/a.py")
    _expect(_invoke(repo), 2, "Ruff formatter failed")


@pytest.mark.parametrize("state", ["index", "head"])
def test_required_repository_input_is_never_a_zero_selection(repo: Path, state: str) -> None:
    if state == "index":
        missing = {**os.environ, "GIT_INDEX_FILE": str(repo.parent / "nonexistent-index")}
        _expect(_invoke(repo, env=missing), 2, "effective Git index is missing")
        return
    _git(repo, "switch", "--orphan", "unborn")
    _write(repo, "src/a.py", "value = 2\n")
    _git(repo, "add", "src/a.py")
    _expect(_invoke(repo), 2, "HEAD")


def test_linked_worktree_checks_its_own_index(repo: Path) -> None:
    linked = repo.parent / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "side", str(linked))
    _write(linked, "src/a.py", "value=2\n")
    _git(linked, "add", "src/a.py")
    _expect(_invoke(linked), 1, "selected=1")
    _expect(_invoke(repo), 0, "selected=0")


def _stage_fixture_blobs(repo: Path, names: list[bytes], body: bytes) -> None:
    blob = _git(repo, "hash-object", "-w", "--stdin", stdin=body).strip()
    entries = b"".join(b"100644 " + blob + b"\t" + name + b"\0" for name in names)
    _git(repo, "update-index", "-z", "--index-info", stdin=entries)
    staged = set(_git(repo, "diff", "--cached", "--name-only", "-z").split(b"\0"))
    assert staged == {*names, b""}, "fixture must stage exactly the requested raw Git paths"


def test_nul_delimited_path_is_not_split_into_multiple_files(repo: Path) -> None:
    name = b"src/value with tab\tand line\nbreak.py"
    body = b"value = 2\n"
    try:
        (repo / os.fsdecode(name)).touch()
    except OSError:
        # Git for Windows declines to stage this name. Build a genuine PR
        # tree containing it without checking it out on this filesystem.
        blob = _git(repo, "hash-object", "-w", "--stdin", stdin=body).strip()
        src = _git(repo, "ls-tree", "-z", "HEAD:src")
        src += b"100644 blob " + blob + b"\t" + name.split(b"/", 1)[1] + b"\0"
        new_src = _git(repo, "mktree", "-z", stdin=src).strip()
        remaining = [entry for entry in _git(repo, "ls-tree", "-z", "HEAD").split(b"\0") if entry and not entry.endswith(b"\tsrc")]
        root = _git(repo, "mktree", "-z", stdin=b"\0".join([*remaining, b"040000 tree " + new_src + b"\tsrc"]) + b"\0").decode().strip()
        base = _git(repo, "rev-parse", "HEAD").decode().strip()
        head = _git(repo, "commit-tree", root, "-p", base, "-m", "unrepresentable name").decode().strip()
        _expect(_invoke(repo, "--ci", env=_pr_env(repo, base, head)), 2, "cannot be represented losslessly")
    else:
        _stage_fixture_blobs(repo, [name], body)
        _expect(_invoke(repo), 0, "selected=1")


def test_unrepresentable_component_does_not_turn_into_a_zero_selection(repo: Path) -> None:
    name = b"src/" + b"x" * 300 + b".py"
    _stage_fixture_blobs(repo, [name], b"value = 2\n")
    _expect(_invoke(repo), 2, "cannot represent Git path in formatter scratch")


def test_long_explicit_paths_are_passed_in_bounded_batches(repo: Path) -> None:
    directory = f"src/{'group ' + 'x' * 87}"
    names = [f"{directory}/{number:02} {'y' * 85}.py".encode() for number in range(66)]
    _stage_fixture_blobs(repo, names, b"value = 2\n")
    _expect(_invoke(repo), 0, "selected=66")


def test_pr_crisscross_history_fails_closed(repo: Path) -> None:
    parent = _git(repo, "rev-parse", "HEAD").decode().strip()
    tree = _git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    one = _git(repo, "commit-tree", tree, "-p", parent, "-m", "one").decode().strip()
    two = _git(repo, "commit-tree", tree, "-p", parent, "-m", "two").decode().strip()
    base = _git(repo, "commit-tree", tree, "-p", one, "-p", two, "-m", "left").decode().strip()
    head = _git(repo, "commit-tree", tree, "-p", two, "-p", one, "-m", "right").decode().strip()
    _expect(_invoke(repo, "--ci", env=_pr_env(repo, base, head)), 2, "expected one PR merge base, found 2")


def test_non_pr_event_and_duplicate_members_fail_closed(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    env = _pr_env(repo, head, head)
    _expect(_invoke(repo, "--ci", env={**env, "GITHUB_EVENT_NAME": "push"}), 2, "requires the pull_request event")
    event = Path(env["GITHUB_EVENT_PATH"])
    event.write_text('{"pull_request":{},"pull_request":' + json.dumps({"base": {"sha": head}, "head": {"sha": head}}) + "}")
    _expect(_invoke(repo, "--ci", env=env), 2, "duplicate event member")


def test_the_checkout_index_step_detects_an_unexpected_staged_change(repo: Path) -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/guardrails.yml").read_text(encoding="utf-8"))
    step = next(
        step for step in workflow["jobs"]["clean-environment-recheck"]["steps"] if step["name"] == "Verify formatter checkout index"
    )
    command = shlex.split(step["run"].splitlines()[-1])
    clean = subprocess.run(command, cwd=repo, check=False, capture_output=True, timeout=30)
    assert clean.returncode == 0
    _write(repo, "src/a.py", "value = 2\n")
    _git(repo, "add", "src/a.py")
    dirty = subprocess.run(command, cwd=repo, check=False, capture_output=True, timeout=30)
    assert dirty.returncode == 1


def _install_formatter_hook(repo: Path) -> dict[str, str]:
    config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    (hook,) = [hook for entry in config["repos"] for hook in entry["hooks"] if hook["id"] == "optimus-ruff-format"]
    _write(repo, ".pre-commit-config.yaml", yaml.safe_dump({"repos": [{"repo": "local", "hooks": [hook]}]}))
    shutil.copyfile(ROOT / "uv.lock", repo / "uv.lock")
    (repo / "tools").mkdir(exist_ok=True)
    shutil.copyfile(CHECKER, repo / "tools/check_ruff_format.py")
    _commit(repo, "record the actual local formatter hook")
    env = child_keyring.environment(
        {**os.environ, "UV_PROJECT_ENVIRONMENT": sys.prefix, "PRE_COMMIT_HOME": str(repo.parent / "pre-commit")}
    )
    installed = _precommit(repo, env, "install", "--hook-type", "pre-commit", "--hook-type", "pre-merge-commit")
    _expect(installed, 0, "pre-commit installed")
    return env


def _precommit(repo: Path, env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pre_commit", *args],
        cwd=repo,
        env=child_keyring.environment(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )


def _gate_refused(error: pytest.ExceptionInfo[subprocess.CalledProcessError]) -> None:
    stream = error.value.stdout + error.value.stderr
    assert error.value.returncode == 1 and b"optimus-check: ruff-format" in stream
    assert b"ruff-format: would-reformat" in stream


def test_installed_hook_honors_partial_commit_and_commit_all(repo: Path) -> None:
    _write(repo, "src/other.py", "other = 1\n")
    env = _install_formatter_hook(repo)
    _write(repo, "src/other.py", "other=2\n")
    _git(repo, "add", "src/other.py")
    _write(repo, "src/a.py", "value = 5\n")
    _git(repo, "commit", "-qm", "only the formatted path", "--", "src/a.py", env=env)
    assert _git(repo, "show", "HEAD:src/a.py") == b"value = 5\n"
    assert _git(repo, "show", "HEAD:src/other.py") == b"other = 1\n"
    assert _git(repo, "diff", "--cached", "--name-only") == b"src/other.py\n"
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError) as error:
        _git(repo, "commit", "-aqm", "reject unformatted commit-all", env=env)
    _gate_refused(error)
    assert _git(repo, "rev-parse", "HEAD") == head
    manual = _precommit(repo, env, "run", "optimus-ruff-format", "--hook-stage", "manual", "--files", "src/a.py")
    _expect(manual, 1, "src/other.py")


def test_installed_premerge_hook_checks_the_ordinary_merge_index(repo: Path) -> None:
    _write(repo, "src/a.py", _merge_lines())
    _commit(repo, "split text before either branch")
    _git(repo, "switch", "-qc", "side")
    _write(repo, "src/a.py", _merge_lines(first="first = 2"))
    side = _commit(repo, "change one side of the composed source")
    _git(repo, "switch", "-q", "main")
    _write(repo, "src/a.py", _merge_lines(last="last=2"))
    _commit(repo, "independently change the other side")
    env = _install_formatter_hook(repo)
    main = _git(repo, "rev-parse", "HEAD").decode().strip()
    with pytest.raises(subprocess.CalledProcessError) as error:
        _git(repo, "merge", "--no-ff", side, "-m", "reject the synthetic composition", env=env)
    _gate_refused(error)
    assert _git(repo, "rev-parse", "HEAD").decode().strip() == main


def test_ordinary_conflict_merge_fails_until_bounded_composition_is_formatted(repo: Path) -> None:
    _write(repo, "src/a.py", _merge_lines())
    _write(repo, "src/conflict.py", "choice = 1\n")
    _commit(repo, "split text and conflict before either branch")
    _git(repo, "switch", "-qc", "side")
    _write(repo, "src/a.py", _merge_lines(first="first = 2"))
    _write(repo, "src/conflict.py", "choice = 2\n")
    side = _commit(repo, "prepare candidate")
    _git(repo, "switch", "-q", "main")
    _write(repo, "src/a.py", _merge_lines(last="last=2"))
    _write(repo, "src/conflict.py", "choice = 3\n")
    _write(repo, "src/upstream.py", "upstream=1\n")
    _commit(repo, "upstream adds unrelated existing Ruff debt")
    env = _install_formatter_hook(repo)
    main = _git(repo, "rev-parse", "HEAD").decode().strip()
    with pytest.raises(subprocess.CalledProcessError) as conflict:
        _git(repo, "merge", "--no-ff", "--no-commit", side, env=env)
    assert b"CONFLICT" in conflict.value.stdout and _git(repo, "diff", "--name-only", "--diff-filter=U") == b"src/conflict.py\n"
    assert (repo / "src/a.py").read_text(encoding="utf-8") == _merge_lines(first="first = 2", last="last=2")
    _write(repo, "src/conflict.py", "choice = 4\n")
    _git(repo, "add", "src/conflict.py")
    tree = _git(repo, "write-tree").decode().strip()
    with pytest.raises(subprocess.CalledProcessError) as rejection:
        _git(repo, "commit", "-m", "unformatted staged merge", env=env)
    _gate_refused(rejection)
    assert _git(repo, "rev-parse", "HEAD").decode().strip() == main
    assert _git(repo, "write-tree").decode().strip() == tree
    bad = _git(repo, "commit-tree", tree, "-p", main, "-p", side, "-m", "exact rejected bytes for CI").decode().strip()
    _expect(_invoke(repo, "--ci", env=_pr_env(repo, main, bad)), 1, "src/a.py")
    _expect(_ruff(repo, "--", "src/a.py"), 0, "1 file reformatted")
    _git(repo, "add", "src/a.py")
    _git(repo, "commit", "-qm", "ordinary reviewed merge", env=env)
    head = _git(repo, "rev-parse", "HEAD").decode().strip()
    assert _git(repo, "show", "-s", "--format=%P", head).decode().split() == [main, side]
    assert _git(repo, "show", "HEAD:src/upstream.py") == b"upstream=1\n"
    result = _invoke(repo, "--ci", env=_pr_env(repo, main, head))
    _expect(result, 0, "selected=2")


def test_wrong_ruff_version_is_refused_before_checking(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(check_ruff_format, "RUFF_VERSION", "ruff 0.0.0")
    with pytest.raises(check_ruff_format.CheckError, match=r"expected ruff 0\.0\.0; Ruff version check failed \(0\)"):
        check_ruff_format._verify_ruff(tmp_path)


@pytest.mark.parametrize(
    ("stdout", "count", "status"),
    [
        ("Would reformat: src/a.py\nUNEXPECTED_CHILD_TEXT\n1 file would be reformatted\n", 1, 1),
        ("Would reformat: UNEXPECTED_CHILD_TEXT\n1 file would be reformatted\n", 1, 1),
        ("Would reformat: src/a.py\nWould reformat: src/a.py\n2 files would be reformatted\n", 2, 1),
        ("UNEXPECTED_CHILD_TEXT\n", 1, 2),
    ],
)
def test_unexpected_ruff_output_fails_closed(tmp_path, monkeypatch, capsys, stdout, count, status) -> None:
    def child(args, **kwargs):
        result_out = stdout if kwargs.get("text") else stdout.encode()
        error = "UNEXPECTED_CHILD_ERROR" if status == 2 else ""
        result_err = error if kwargs.get("text") else error.encode()
        return subprocess.CompletedProcess(args, status, result_out, result_err)

    monkeypatch.setattr(check_ruff_format.subprocess, "run", child)
    monkeypatch.setattr(sys, "argv", [str(CHECKER)])
    monkeypatch.setattr(check_ruff_format, "_check", lambda _ci: check_ruff_format._format(tmp_path, ["src/a.py", "src/b.py"][:count]))
    assert check_ruff_format.main() == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "Ruff" in output.err
    assert "UNEXPECTED_CHILD" not in output.err


@pytest.mark.parametrize("failure", ["git", "version", "settings", "exception"])
def test_child_failures_use_fixed_diagnostics(tmp_path, monkeypatch, capsys, failure) -> None:
    def child(args, **kwargs):
        if failure == "exception":
            raise OSError("UNEXPECTED_CHILD_ERROR")
        marker = b"UNEXPECTED_CHILD_ERROR\n"
        code = 1
        out = b""
        if failure == "version":
            code = 0
            out = marker
        if failure == "settings" and "--version" in args:
            code = 0
            out = check_ruff_format.RUFF_VERSION.encode() + b"\n"
            marker = b""
        return subprocess.CompletedProcess(
            args, code, out.decode() if kwargs.get("text") else out, marker.decode() if kwargs.get("text") else marker
        )

    monkeypatch.setattr(check_ruff_format.subprocess, "run", child)
    monkeypatch.setattr(sys, "argv", [str(CHECKER)])

    def check(_ci):
        if failure == "git":
            check_ruff_format._git("rev-parse", "--show-object-format")
        else:
            check_ruff_format._verify_ruff(tmp_path)
        return 0

    monkeypatch.setattr(check_ruff_format, "_check", check)
    assert check_ruff_format.main() == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err.startswith("ruff-format: error: ")
    assert "UNEXPECTED_CHILD" not in output.err


def test_python_helpers_preserve_the_child_only_fail_backend(repo, monkeypatch) -> None:
    environments = []

    def record(args, **kwargs):
        environments.append(kwargs.get("env"))
        return subprocess.CompletedProcess(args, 0, "pre-commit installed", "")

    monkeypatch.setattr(subprocess, "run", record)
    monkeypatch.setattr(sys.modules[__name__], "_commit", lambda *_: "synthetic")
    before = os.environ.get(child_keyring.VARIABLE)
    supplied = {"FORMATTER_CONTROL": "kept", child_keyring.VARIABLE: "synthetic.backend"}
    _invoke(repo, env=supplied)
    _invoke(repo)
    _ruff(repo, "--version")
    hook = _install_formatter_hook(repo)

    assert len(environments) == 4
    assert all(env is not None and env.get(child_keyring.VARIABLE) == child_keyring.FAIL_BACKEND for env in environments)
    assert environments[0]["FORMATTER_CONTROL"] == "kept"
    assert hook[child_keyring.VARIABLE] == child_keyring.FAIL_BACKEND
    assert hook["UV_PROJECT_ENVIRONMENT"] == sys.prefix
    assert hook["PRE_COMMIT_HOME"] == str(repo.parent / "pre-commit")
    assert supplied[child_keyring.VARIABLE] == "synthetic.backend"
    assert os.environ.get(child_keyring.VARIABLE) == before


def test_checker_ignores_a_ruff_module_on_pythonpath(repo: Path) -> None:
    shadow = repo.parent / "pythonpath"
    marker = repo.parent / "ruff-shadow-ran"
    _write(
        shadow,
        "ruff.py",
        "import os\n"
        "from pathlib import Path\n"
        'Path(os.environ["FORMATTER_SHADOW_MARKER"]).write_text("ran", encoding="utf-8")\n'
        'print("synthetic Ruff shadow")\n',
    )
    inherited = os.environ.get("PYTHONPATH", "")
    pythonpath = os.pathsep.join([str(shadow), inherited]) if inherited else str(shadow)
    env = {**os.environ, "PYTHONPATH": pythonpath, "FORMATTER_SHADOW_MARKER": str(marker)}
    for contents, expected_exit, evidence in (
        ("value = 2\n", 0, "selected=1"),
        ("value=2\n", 1, "Would reformat: 'src/a.py'"),
        ("def broken[\n", 2, "Ruff formatter failed"),
    ):
        _write(repo, "src/a.py", contents)
        _git(repo, "add", "src/a.py")
        result = _invoke(repo, env=env)
        assert not marker.exists(), "The checker ran the synthetic PYTHONPATH Ruff shadow"
        _expect(result, expected_exit, evidence)
