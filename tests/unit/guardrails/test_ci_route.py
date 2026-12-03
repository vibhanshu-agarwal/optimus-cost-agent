"""ADR-052 Decision 3: the documentary route admits only reviewed documentary changes; everything else is the full route."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tools import ci_route

ROOT = Path(__file__).resolve().parents[3]
CLOSURE = {"schema": ci_route.CLOSURE_SCHEMA, "plan": "p", "state": "open"}
BASE_FILES = {
    "README.md": "readme\n",
    "AGENTS.md": "agents\n",
    "docs/guide.md": "guide\n",
    "docs/pinned.md": "pinned\n",
    "docs/recorded.md": "recorded\n",
    "docs/plan.md": "plan\n",
    "docs/archive/old.md": "old\n",
    "docs/tool.py": "x = 1\n",
    "tests/unit/acp/test_reader.py": "NAME = 'pinned.md'\n",
    "tests/unit/docs/test_x.py": "NAME = 'guide.md'\n",
    "reports/seal.json": '["recorded.md", "plan.md"]\n',
    "src/optimus/acp/a.py": "x = 1\n",
    "tests/notes.md": "n\n",
    ".github/workflows/w.yml": "a: 1\n",
    "tools/ci_route.py": "# policy\n",
    ci_route.CLOSURE: json.dumps(CLOSURE),
}


def _git(repo: Path, *arguments: str) -> str:
    return subprocess.run(["git", *arguments], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _write(repo: Path, files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _commit(repo: Path, files: dict[str, str | None]) -> str:
    _write(repo, files)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    _git(tmp_path, "init", "-q")
    for key, value in (("user.email", "fixture@example.invalid"), ("user.name", "Fixture"), ("core.autocrlf", "false")):
        _git(tmp_path, "config", key, value)
    return tmp_path, _commit(tmp_path, BASE_FILES)


def _event(base: str, head: str, *labels: str) -> dict[str, object]:
    return {"pull_request": {"base": {"sha": base}, "head": {"sha": head}, "labels": [{"name": name} for name in labels]}}


@pytest.mark.parametrize(
    "files",
    [
        {"docs/guide.md": "new\n"},
        {"README.md": "new\n", "docs/new-page.md": "page\n"},
        {
            "docs/plan.md": None,
            "docs/archive/plan.md": "plan\n",
            ci_route.CLOSURE: json.dumps({**CLOSURE, "state": "closed"}),
        },  # #734's shape
    ],
)
def test_reviewed_documentary_changes_take_the_documentary_route(repo: tuple[Path, str], files: dict[str, str | None]) -> None:
    path, base = repo
    record = ci_route.classify(path, _event(base, _commit(path, files)))
    assert record["route"] == "documentary", record


@pytest.mark.parametrize(
    ("files", "reason"),
    [
        ({}, "empty diff"),
        ({"docs/guide.md": "new\n", "src/optimus/acp/a.py": "x = 2\n"}, "src/optimus/acp/a.py"),  # mixed diff
        ({".github/workflows/w.yml": "a: 2\n"}, ".github/workflows/w.yml"),
        ({"tools/ci_route.py": "# laxer\n"}, "tools/ci_route.py"),
        ({"AGENTS.md": "new\n"}, "AGENTS.md"),
        ({"tests/notes.md": "new\n"}, "tests/notes.md"),
        ({"docs/tool.py": "x = 2\n"}, "docs/tool.py"),
        ({"reports/seal.json": "[]\n"}, "reports/seal.json"),
        ({"docs/tool.py": None, "docs/tool.md": "x = 1\n"}, "docs/tool.py"),  # both sides of a rename
        ({"docs/guide.md": None}, "deleted, not moved"),
        ({"docs/archive/old.md": "edited\n"}, "a changed archived document"),
        ({"docs/pinned.md": "new\n"}, "named by"),  # a test outside the route reads it
        ({"docs/recorded.md": "new\n"}, "named by"),  # a record that tests may replay pins it
        ({ci_route.CLOSURE: "{"}, "classifier error"),
        ({ci_route.CLOSURE: json.dumps({**CLOSURE, "schema": "other"})}, "unknown schema"),
        ({ci_route.CLOSURE: json.dumps({**CLOSURE, "extra": 1})}, "unknown schema or fields"),
        ({ci_route.CLOSURE: '{"schema": "a", "schema": "b"}'}, "duplicate key"),
        ({ci_route.CLOSURE: None}, "added or deleted"),
    ],
)
def test_every_other_change_takes_the_full_route(repo: tuple[Path, str], files: dict[str, str | None], reason: str) -> None:
    path, base = repo
    record = ci_route.classify(path, _event(base, _commit(path, files)))
    assert record["route"] == "full" and reason in str(record["reason"]), record


def test_a_special_file_a_label_an_unreadable_base_and_a_push_take_the_full_route(repo: tuple[Path, str]) -> None:
    path, base = repo
    head = _commit(path, {"docs/guide.md": "new\n"})
    assert ci_route.classify(path, _event(base, head, "ci:full"))["reason"] == "label ci:full"
    for event in (_event("0" * 40, head), {}, {"pull_request": {}}):
        assert ci_route.classify(path, event)["route"] == "full"
    blob = _git(path, "rev-parse", "HEAD:docs/plan.md")
    _git(path, "update-index", "--cacheinfo", f"120000,{blob},docs/plan.md")
    _git(path, "commit", "-q", "-m", "symlink")
    record = ci_route.classify(path, _event(base, _git(path, "rev-parse", "HEAD")))
    assert record["route"] == "full" and "not an ordinary" in str(record["reason"])


def test_a_base_that_moved_on_does_not_hide_or_add_changes(repo: tuple[Path, str]) -> None:
    path, base = repo
    head = _commit(path, {"docs/guide.md": "new\n"})
    _git(path, "checkout", "-q", "-b", "main-line", base)
    moved = _commit(path, {"src/optimus/acp/a.py": "x = 3\n"})
    record = ci_route.classify(path, _event(moved, head))
    assert (record["route"], record["changes"]) == ("documentary", [("M", "docs/guide.md")])


def test_the_command_records_the_route_and_an_unreadable_event_is_the_full_route(
    repo: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    path, _base = repo
    record = path / "route.json"
    assert ci_route.main(["classify", "--repo", str(path), "--event", str(path / "absent.json"), "--record", str(record)]) == 0
    assert json.loads(record.read_text(encoding="utf-8"))["route"] == "full"
    assert capsys.readouterr().out.startswith('ci-route: "full" ')


def test_the_route_s_declarations_still_name_tracked_files() -> None:
    for name in (*ci_route.DOCUMENTARY_TESTS, *ci_route.REVIEWED, ci_route.CLOSURE):
        assert (ROOT / name).exists(), name
