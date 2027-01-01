"""Plan 12.6 Task 1: the one includable-files policy. Real files in temporary workspaces, a real Git for the ignore
semantics comparison, and the real reader; denied content must never be opened."""

import hashlib
import os
import shutil
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from optimus.agent.planning_loop import PlanningReadRequest
from optimus.agent.tools import AgentToolbox
from optimus.guardrails import file_policy
from optimus.guardrails.file_policy import FilePolicy, FilePurpose
from optimus.guardrails.path_safety import PathSafetyValidator
from optimus.guardrails.permissions import ToolSurface
from optimus.guardrails.pre_tool import PreToolGuard, PreToolRequest, PreToolVerdict
from optimus.loops.tools import GuardedLoopToolExecutor, LoopToolBlocked
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.state import AgentState, RuntimeContext
from optimus.tools.mutation_tools import ABSENT, WRITE_FOLDER_POLICY_REFUSAL

SENTINEL = "DUMMY_PROOF_TOKEN=not-a-real-secret-0000"  # pragma: allowlist secret - a fake sentinel
WINDOWS = sys.platform == "win32"
AUTO = FilePurpose.AUTOMATIC


def _write(root: Path, relative: str, text: str = "ordinary\n") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _reasons(policy: FilePolicy) -> dict[str, str]:
    return {decision.relative_path: decision.reason for decision in policy.walk(purpose=AUTO)}


@pytest.mark.parametrize(
    ("relative", "reason"),
    [
        (".env", "deny.secret"),
        ("config/.env.local", "deny.secret"),
        (".ENV.Production", "deny.secret"),
        ("certs/server.pem", "deny.secret"),
        (".optimus/debug-acp.ndjson", "deny.runtime_tree"),
        ("node_modules/pkg/index.js", "deny.skipped_dir"),
        ("src/app.py", "allowed"),
    ],
)
def test_security_denials_and_an_ordinary_control(tmp_path, relative, reason):
    _write(tmp_path, relative, SENTINEL)

    decision = FilePolicy(tmp_path).decide(relative, purpose=AUTO)

    assert decision.reason == reason and decision.allowed is (reason == "allowed")
    assert SENTINEL not in repr(decision), "a decision never carries file content"


def test_an_ignore_file_can_never_negate_a_denial(tmp_path):
    for relative in (".env", "config/.env.local", ".optimus/trace.ndjson", "src/app.py"):
        _write(tmp_path, relative, SENTINEL)
    _write(tmp_path, ".gitignore", "!.env\n!.optimus/\n")
    _write(tmp_path, ".optimusignore", "!.env*\n!config/.env.local\n!**/.optimus/**\n")

    reasons = _reasons(FilePolicy(tmp_path))

    assert reasons[".env"] == reasons["config/.env.local"] == "deny.secret"
    assert reasons[".optimus/trace.ndjson"] == "deny.runtime_tree"
    assert reasons["src/app.py"] == "allowed"


def test_gitignore_and_optimusignore_rules_with_negation_and_nesting(tmp_path):
    for relative in (
        "a.log",
        "keep.log",
        "sub/b.log",
        "build/out.txt",
        "build/keep.txt",
        "private/notes.md",
        "docs/guide.md",
        "docs/keep.md",
        "src/app.py",
    ):
        _write(tmp_path, relative)
    _write(tmp_path, ".gitignore", "*.log\n!keep.log\nbuild/\n!build/keep.txt\n")
    _write(tmp_path, "sub/.gitignore", "!*.log\n")
    _write(tmp_path, ".optimusignore", "private/\ndocs/*.md\n!docs/keep.md\n")

    reasons = _reasons(FilePolicy(tmp_path))

    assert reasons["a.log"] == "ignored.gitignore"
    assert reasons["keep.log"] == "allowed", "a later negation re-includes"
    assert reasons["sub/b.log"] == "allowed", "a deeper ignore file overrides a shallower one"
    assert reasons["build/out.txt"] == reasons["build/keep.txt"] == "ignored.gitignore", "no re-include under an excluded folder"
    assert reasons["private/notes.md"] == reasons["docs/guide.md"] == "ignored.optimusignore"
    assert reasons["docs/keep.md"] == reasons["src/app.py"] == reasons[".gitignore"] == "allowed"


def test_optimusignore_is_read_after_gitignore_so_it_can_re_include(tmp_path):
    _write(tmp_path, "generated/api.md")
    _write(tmp_path, ".gitignore", "generated/*\n")
    _write(tmp_path, ".optimusignore", "!generated/api.md\n")

    assert FilePolicy(tmp_path).decide("generated/api.md", purpose=AUTO).allowed


@pytest.mark.skipif(not WINDOWS, reason="NTFS compares names case-insensitively, as Git's core.ignorecase there")
def test_ignore_patterns_follow_the_platform_case_rule(tmp_path):
    _write(tmp_path, "Private/Notes.md")
    _write(tmp_path, ".optimusignore", "private/\n")

    assert FilePolicy(tmp_path).decide("Private/Notes.md", purpose=AUTO).reason == "ignored.optimusignore"


def test_empty_binary_and_oversized_files(tmp_path):
    _write(tmp_path, "empty.txt", "")
    (tmp_path / "image.bin").write_bytes(b"\x89PNG\x00\x01")
    (tmp_path / "latin1.txt").write_bytes("caf\xe9".encode("latin-1"))
    _write(tmp_path, "big.txt", "x" * 200)
    policy = FilePolicy(tmp_path, max_index_file_bytes=100)

    assert policy.decide("empty.txt", purpose=AUTO).reason == "excluded.empty"
    assert policy.decide("image.bin", purpose=AUTO).reason == "excluded.binary"
    assert policy.decide("latin1.txt", purpose=AUTO).reason == "excluded.binary"
    assert policy.decide("big.txt", purpose=FilePurpose.INDEX).reason == "excluded.too_large"
    assert policy.decide("big.txt", purpose=AUTO).allowed, "the indexing limit is not the automatic-context budget"
    assert file_policy.DEFAULT_MAX_INDEX_FILE_BYTES == 1024 * 1024


def test_denied_and_ignored_content_is_never_opened(tmp_path, monkeypatch):
    for relative in (".env", "secrets/db.txt", ".optimus/trace.ndjson", "private/notes.md", "src/app.py"):
        _write(tmp_path, relative, SENTINEL)
    _write(tmp_path, ".optimusignore", "private/\n")
    opened: list[Path] = []

    def recording(file, *args, **kwargs):  # the policy opens content only through this name
        opened.append(Path(file))
        return open(file, *args, **kwargs)

    monkeypatch.setattr(file_policy, "open", recording, raising=False)
    reasons = _reasons(FilePolicy(tmp_path))

    assert reasons["src/app.py"] == "allowed"
    assert {path.relative_to(tmp_path).as_posix() for path in opened} == {"src/app.py", ".optimusignore"}


def test_policy_revision_binds_the_ignore_files_that_judged_a_decision(tmp_path):
    _write(tmp_path, "docs/a.md")
    _write(tmp_path, "src/app.py")
    _write(tmp_path, "docs/.optimusignore", "draft.md\n")
    before = FilePolicy(tmp_path)
    docs, src = before.decide("docs/a.md", purpose=AUTO), before.decide("src/app.py", purpose=AUTO)
    _write(tmp_path, "docs/.optimusignore", "draft.md\nold.md\n")
    after = FilePolicy(tmp_path).decide("docs/a.md", purpose=AUTO)

    assert docs.policy_revision.startswith(file_policy.POLICY_VERSION + ":")
    assert docs.policy_revision != src.policy_revision, "only docs/a.md is judged by docs/.optimusignore"
    assert after.policy_revision != docs.policy_revision


def test_read_rechecks_the_target_identity_after_reading(tmp_path, monkeypatch):
    _write(tmp_path, "src/app.py")
    _write(tmp_path, "src/other.py")
    policy = FilePolicy(tmp_path)
    original = file_policy.resolve_target
    calls = {"count": 0}

    def swapped(path: Path) -> Path | None:
        calls["count"] += 1
        return original(path) if calls["count"] == 1 else original(tmp_path / "src" / "other.py")

    monkeypatch.setattr(file_policy, "resolve_target", swapped)
    decision, data = policy.read("src/app.py", purpose=AUTO)

    assert data is None and decision.reason == "deny.identity_changed"


@pytest.mark.skipif(not WINDOWS, reason="NTFS directory junctions are a Windows mechanism")
def test_junction_aliases_to_secret_or_outside_targets_are_denied(tmp_path):
    import _winapi  # CreateJunction needs no privilege, unlike a symlink

    root, outside = tmp_path / "ws", tmp_path / "outside"
    _write(root, "secrets/db.txt", SENTINEL)
    _write(root, "src/app.py")
    _write(outside, "shared.txt")
    links = {root / "notes": root / "secrets", root / "shared": outside, root / "src-alias": root / "src"}
    for link, target in links.items():
        _winapi.CreateJunction(str(target), str(link))
    try:
        reasons = _reasons(FilePolicy(root))
    finally:
        for link in links:
            os.rmdir(link)  # remove the junction itself, never through it

    assert reasons["notes/db.txt"] == "deny.secret"
    assert reasons["shared/shared.txt"] == "deny.outside_workspace"
    assert reasons["src-alias/app.py"] == "allowed"


def _deep(root: Path) -> str:
    """A folder whose full path is well past Windows' limit."""
    return "/".join(["a_folder_named_long_enough_to_add_up"] * 10)


def _long_write(root: Path, relative: str, text: str) -> None:
    path = file_policy._extended(str(root.joinpath(*relative.split("/"))))
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


@pytest.mark.skipif(not WINDOWS, reason="the path length limit is a Windows mechanism")
def test_a_file_past_the_windows_path_limit_is_walked_read_and_judged_like_any_other(tmp_path):
    import _winapi

    root, outside = tmp_path / "ws", tmp_path / "outside"
    deep = _deep(root)
    assert len(str(root)) + len(deep) > 300
    _long_write(root, f"{deep}/App.java", "class App {}\n")
    _long_write(root, f"{deep}/.env", SENTINEL)
    _long_write(root, f"{deep}/.gitignore", "skipped.txt\n")
    _long_write(root, f"{deep}/skipped.txt", SENTINEL)
    _write(outside, "shared.txt", SENTINEL)
    link = file_policy._extended(str(root.joinpath(*deep.split("/"), "away")))
    _winapi.CreateJunction(str(outside), link)
    try:
        policy = FilePolicy(root)
        reasons = _reasons(policy)
        decision, data = policy.read(f"{deep}/App.java", purpose=AUTO)
    finally:
        os.rmdir(link)
        shutil.rmtree(file_policy._extended(str(root)))
    assert reasons[f"{deep}/App.java"] == "allowed"
    assert reasons[f"{deep}/.env"] == "deny.secret"
    assert reasons[f"{deep}/skipped.txt"] == "ignored.gitignore"
    assert reasons[f"{deep}/away/shared.txt"] == "deny.outside_workspace"
    assert decision.allowed and data == b"class App {}\n" and decision.resolved_identity == f"{deep}/App.java"


@pytest.mark.skipif(not WINDOWS, reason="NTFS directory junctions are a Windows mechanism")
def test_a_junction_back_to_its_own_ancestor_ends_the_walk_there(tmp_path):
    import _winapi

    root = tmp_path / "ws"
    _write(root, "src/app.py")
    _winapi.CreateJunction(str(root), str(root / "src" / "loop"))
    try:
        reasons = _reasons(FilePolicy(root))
    finally:
        os.rmdir(root / "src" / "loop")
    assert reasons == {"src/app.py": "allowed"}


def test_a_folder_that_cannot_be_listed_is_reported_and_not_skipped_in_silence(tmp_path, monkeypatch):
    _write(tmp_path, "open/a.py")
    _write(tmp_path, "locked/b.py")
    real = os.scandir

    def scandir(path):
        if os.path.basename(path) == "locked":
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(file_policy.os, "scandir", scandir)
    reasons = _reasons(FilePolicy(tmp_path))
    assert reasons == {"locked": "excluded.unreadable", "open/a.py": "allowed"}
    assert file_policy.describe("excluded.unreadable") == "a folder that cannot be listed"


@pytest.mark.parametrize(
    ("name", "special"),
    [
        (".env ", True),
        (".env.", True),
        ("private.key ", True),
        ("a.txt...", True),
        ("CON", True),
        ("nul.txt", True),
        ("Com1.log", True),
        ("LPT9", True),
        ("conin$", True),
        ("aux .txt", True),
        (".env", False),
        ("console.log", False),
        ("nullable.java", False),
        ("com10.txt", False),
        ("a b.txt", False),
        (".hidden", False),
    ],
)
def test_the_names_windows_would_change_or_read_as_a_device(name, special):
    assert file_policy.windows_special_name(name) is special


@pytest.mark.skipif(not WINDOWS, reason="only the Windows extended path form takes these names literally")
@pytest.mark.parametrize("name", [".env ", "private.key ", ".env.", "CON", "NUL.txt", "notes. "])
def test_a_name_only_the_extended_form_reaches_is_denied_unopened(tmp_path, monkeypatch, name):
    root = tmp_path / "ws"
    deep = _deep(root)
    _long_write(root, f"{deep}/{name}", SENTINEL)
    _long_write(root, f"{deep}/control.txt", "ordinary\n")
    opened = []
    real_open = open
    monkeypatch.setattr("builtins.open", lambda path, *a, **k: opened.append(os.fspath(path)) or real_open(path, *a, **k))
    try:
        policy = FilePolicy(root)
        reasons = _reasons(policy)
        decision, data = policy.read(f"{deep}/{name}", purpose=AUTO)
    finally:
        monkeypatch.undo()
        shutil.rmtree(file_policy._extended(str(root)))
    assert reasons[f"{deep}/{name}"] == decision.reason == "deny.windows_name" and data is None
    assert reasons[f"{deep}/control.txt"] == "allowed"
    assert not [path for path in opened if path.endswith(name)], "denied before anything opened it"


def test_a_workspace_root_that_cannot_be_listed_is_reported(tmp_path, monkeypatch):
    _write(tmp_path, "a.py")

    def scandir(path):
        raise PermissionError(path)

    monkeypatch.setattr(file_policy.os, "scandir", scandir)
    assert _reasons(FilePolicy(tmp_path)) == {".": "excluded.unreadable"}


def test_a_link_that_loops_is_left_out_and_the_walk_goes_on(tmp_path, monkeypatch):
    """A real loop needs a symlink privilege Windows accounts often lack, so this one stands in; test_workspace_context has the real one."""
    _write(tmp_path, "a.py")
    real_scandir = os.scandir

    class _Loop:
        name = "loop.txt"
        path = str(tmp_path / "loop.txt")

        def is_symlink(self):
            return True

        def is_junction(self):
            return False

        def is_dir(self, *, follow_symlinks=True):
            return False

        def is_file(self):
            raise OSError(40, "Too many levels of symbolic links")

    monkeypatch.setattr(file_policy.os, "scandir", lambda path: nullcontext(iter([_Loop(), *real_scandir(path)])))
    assert set(_reasons(FilePolicy(tmp_path))) == {"a.py"}


def test_a_path_keeps_its_spelling_until_it_nears_the_limit():
    short = str(Path("C:/short/file.txt"))
    assert file_policy.reachable_path(short) == short
    long = "C:\\" + "x" * 300
    assert file_policy.reachable_path(long) == (f"\\\\?\\{long}" if WINDOWS else long)
    assert file_policy._plain("\\\\?\\C:\\x") == "C:\\x" and file_policy._plain("\\\\?\\UNC\\host\\share") == "\\\\host\\share"


def test_invalid_paths_are_denied_without_touching_the_filesystem(tmp_path):
    policy = FilePolicy(tmp_path)

    for relative in ("", "/etc/passwd", "../escape.txt", "C:/Windows/win.ini", "a/../../b.txt"):
        assert policy.path_denial(relative) == "deny.invalid_path"


@pytest.mark.skipif(shutil.which("git") is None, reason="needs a real Git to compare ignore semantics")
def test_gitignore_semantics_match_native_git(tmp_path):
    files = (
        "a.log",
        "keep.log",
        "sub/b.log",
        "sub/deep/c.log",
        "build/out.txt",
        "build/keep.txt",
        "src/app.py",
        "src/gen/x.py",
        "docs/a.md",
        "docs/sub/b.md",
        "notes/todo.txt",
        "root.tmp",
        "nested/root.tmp",
        "data/raw.csv",
    )
    for relative in files:
        _write(tmp_path, relative)
    _write(tmp_path, ".gitignore", "*.log\n!keep.log\nbuild/\n!build/keep.txt\n/root.tmp\nsrc/**/gen/\ndocs/*.md\ndata/\n")
    _write(tmp_path, "sub/.gitignore", "!*.log\ndeep/\n")
    _write(tmp_path, "notes/.gitignore", "*\n!.gitignore\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    listed = subprocess.run(
        ["git", "-C", str(tmp_path), "ls-files", "--others", "--ignored", "--exclude-standard"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split()

    decided = {path for path, reason in _reasons(FilePolicy(tmp_path)).items() if reason == "ignored.gitignore"}

    assert decided == set(listed)
    assert {"a.log", "build/keep.txt", "root.tmp", "src/gen/x.py", "docs/a.md", "notes/todo.txt"} <= decided
    assert not {"keep.log", "sub/b.log", "nested/root.tmp", "docs/sub/b.md"} & decided


# --- Codex round 82: identity-bound reads, alias targets, ignore-file safety, case negation ---


def _recording_open(monkeypatch, before=None) -> list[Path]:
    """Record every file the policy opens; ``before`` runs a real filesystem change just before the first open."""
    opened: list[Path] = []

    def recording(file, *args, **kwargs):
        if before is not None and not opened:
            before()
        opened.append(Path(file))
        return open(file, *args, **kwargs)

    monkeypatch.setattr(file_policy, "open", recording, raising=False)
    return opened


def test_a_file_replaced_at_the_same_path_after_validation_is_refused_unread(tmp_path, monkeypatch):
    target = _write(tmp_path, "src/app.py")
    replacement = _write(tmp_path, "staging/app.py", SENTINEL)
    _recording_open(monkeypatch, before=lambda: os.replace(replacement, target))

    decision, data = FilePolicy(tmp_path).read("src/app.py", purpose=AUTO)

    assert data is None and decision.reason == "deny.identity_changed"


def test_an_unchanged_file_reads_through_the_validated_handle(tmp_path, monkeypatch):
    source = _write(tmp_path, "src/app.py")
    opened = _recording_open(monkeypatch)

    decision, data = FilePolicy(tmp_path).read("src/app.py", purpose=AUTO)

    assert decision.allowed and data == source.read_bytes()
    assert [path.name for path in opened] == ["app.py"]


@pytest.mark.skipif(not WINDOWS, reason="NTFS directory junctions are a Windows mechanism")
def test_a_junction_swapped_to_a_secret_folder_during_the_read_is_refused(tmp_path, monkeypatch):
    import _winapi

    _write(tmp_path, "docs/a.md")
    _write(tmp_path, "secrets/a.md", SENTINEL)
    alias = tmp_path / "notes"
    _winapi.CreateJunction(str(tmp_path / "docs"), str(alias))

    def swap():
        os.rmdir(alias)
        _winapi.CreateJunction(str(tmp_path / "secrets"), str(alias))

    opened = _recording_open(monkeypatch, before=swap)
    try:
        decision, data = FilePolicy(tmp_path).read("notes/a.md", purpose=AUTO)
    finally:
        os.rmdir(alias)

    assert data is None and decision.reason == "deny.identity_changed"
    assert all("secrets" not in path.parts for path in opened), "the secret folder's file is never opened"


@pytest.mark.skipif(not WINDOWS, reason="NTFS directory junctions are a Windows mechanism")
def test_aliases_into_skipped_folders_are_denied_unopened(tmp_path, monkeypatch):
    import _winapi

    _write(tmp_path, "node_modules/pkg/private.txt", SENTINEL)
    _write(tmp_path, ".venv/lib/site.py", SENTINEL)
    links = {tmp_path / "vendor": tmp_path / "node_modules" / "pkg", tmp_path / "env": tmp_path / ".venv" / "lib"}
    for link, target in links.items():
        _winapi.CreateJunction(str(target), str(link))
    opened = _recording_open(monkeypatch)
    try:
        reasons = _reasons(FilePolicy(tmp_path))
    finally:
        for link in links:
            os.rmdir(link)

    assert reasons["vendor/private.txt"] == reasons["env/site.py"] == "deny.skipped_dir"
    assert not opened


@pytest.mark.skipif(not WINDOWS, reason="the casefolded compare is the Windows rule")
def test_skipped_folder_names_follow_the_platform_case_rule(tmp_path):
    _write(tmp_path, "Node_Modules/pkg/index.js")

    assert FilePolicy(tmp_path).decide("Node_Modules/pkg/index.js", purpose=AUTO).reason == "deny.skipped_dir"


def test_an_oversized_ignore_file_makes_what_it_judges_unavailable(tmp_path):
    _write(tmp_path, "private/notes.md", SENTINEL)
    _write(tmp_path, "src/app.py")
    _write(tmp_path, "other/.gitignore", "*.tmp\n")
    _write(tmp_path, "other/b.txt")
    padding = "# padding\n" * (file_policy._MAX_IGNORE_FILE_BYTES // 10 + 1)
    _write(tmp_path, "private/.optimusignore", "notes.md\n" + padding)

    reasons = _reasons(FilePolicy(tmp_path))

    assert reasons["private/notes.md"] == "deny.ignore_unavailable", "never more permissive than the lost rules"
    assert reasons["src/app.py"] == reasons["other/b.txt"] == "allowed", "folders it does not judge are unaffected"


def test_an_ignore_file_that_is_not_a_regular_file_is_unavailable(tmp_path):
    _write(tmp_path, "src/app.py")
    (tmp_path / "src" / ".gitignore").mkdir()

    assert FilePolicy(tmp_path).decide("src/app.py", purpose=AUTO).reason == "deny.ignore_unavailable"


def test_a_symlinked_ignore_file_is_never_followed(tmp_path, monkeypatch):
    _write(tmp_path, "secrets/rules.txt", "app.py\n")
    _write(tmp_path, "src/app.py")
    try:
        (tmp_path / "src" / ".gitignore").symlink_to(tmp_path / "secrets" / "rules.txt")
    except OSError as exc:  # Windows without the symlink privilege: WinError 1314
        pytest.skip(f"symlink creation is unavailable on this platform account: {exc}")
    opened = _recording_open(monkeypatch)

    assert FilePolicy(tmp_path).decide("src/app.py", purpose=AUTO).reason == "deny.ignore_unavailable"
    assert not [path for path in opened if "secrets" in path.parts]


def test_a_case_variant_negation_never_re_includes(tmp_path):
    _write(tmp_path, "public.txt")
    _write(tmp_path, ".gitignore", "*.txt\n!PUBLIC.TXT\n")

    assert FilePolicy(tmp_path).decide("public.txt", purpose=AUTO).reason == "ignored.gitignore"


# --- Codex round 82 follow-up 1: content is never consumed from a swapped folder; excluded folders stay closed ---


class _ReadRecorder:
    """Wraps a handle the policy opened and records every read of its content."""

    def __init__(self, handle, path: Path, reads: list[Path]) -> None:
        self._handle, self._path, self._reads = handle, path, reads

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return self._handle.__exit__(*exc_info)

    def fileno(self) -> int:
        return self._handle.fileno()

    def read(self, *args):
        self._reads.append(self._path)
        return self._handle.read(*args)


def _recording_reads(monkeypatch, before_open=None, after_open=None) -> list[Path]:
    reads: list[Path] = []

    def recording(file, *args, **kwargs):
        if before_open is not None:
            before_open()
        handle = open(file, *args, **kwargs)
        if after_open is not None:
            after_open()
        return _ReadRecorder(handle, Path(file), reads)

    monkeypatch.setattr(file_policy, "open", recording, raising=False)
    return reads


def _link_folder(link: Path, target: Path) -> None:
    if WINDOWS:
        import _winapi  # CreateJunction needs no privilege, unlike a symlink

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _unlink_folder(link: Path) -> None:
    os.rmdir(link) if WINDOWS else os.unlink(link)  # the link itself, never through it


def test_the_read_observer_sees_an_ordinary_read(tmp_path, monkeypatch):
    _write(tmp_path, "docs/a.md")
    reads = _recording_reads(monkeypatch)

    decision, data = FilePolicy(tmp_path).read("docs/a.md", purpose=AUTO)

    assert decision.allowed and data is not None and [path.name for path in reads] == ["a.md"]


@pytest.mark.parametrize(("handle_path_available", "reason"), [(True, "deny.identity_changed"), (False, "deny.unverifiable")])
def test_a_folder_swapped_after_validation_is_caught_before_any_byte_is_read(tmp_path, monkeypatch, handle_path_available, reason):
    if not handle_path_available:  # e.g. a filesystem without final-path support: never the weaker read
        monkeypatch.setattr(file_policy, "_handle_path", lambda fd: None)
    _write(tmp_path, "docs/a.md")
    _write(tmp_path, "secrets/a.md", SENTINEL)
    docs, parked, secrets = tmp_path / "docs", tmp_path / "docs-parked", tmp_path / "secrets"
    validated_read = file_policy._read_validated

    def swap_then_read(path, target, limit):  # after the policy validated docs/a.md, before its first stat
        os.rename(docs, parked)
        _link_folder(docs, secrets)
        return validated_read(path, target, limit)

    def restore():  # right after the open, so every later pathname check sees docs again
        _unlink_folder(docs)
        os.rename(parked, docs)

    reads = _recording_reads(monkeypatch, after_open=restore)
    monkeypatch.setattr(file_policy, "_read_validated", swap_then_read)

    decision, data = FilePolicy(tmp_path).read("docs/a.md", purpose=AUTO)

    assert data is None and decision.reason == reason
    assert reads == [], "no byte of the swapped-in secret file is consumed"


def test_an_unverifiable_handle_is_never_read_even_for_an_ordinary_file(tmp_path, monkeypatch):
    _write(tmp_path, "docs/a.md")
    reads = _recording_reads(monkeypatch)
    monkeypatch.setattr(file_policy, "_handle_path", lambda fd: None)

    decision, data = FilePolicy(tmp_path).read("docs/a.md", purpose=AUTO)

    assert data is None and decision.reason == "deny.unverifiable" and reads == []


def test_a_file_replaced_after_validation_is_never_consumed(tmp_path, monkeypatch):
    target = _write(tmp_path, "src/app.py")
    replacement = _write(tmp_path, "staging/app.py", SENTINEL)
    # between the identity baseline (stat) and the open: the handle then reaches a different file
    reads = _recording_reads(monkeypatch, before_open=lambda: os.replace(replacement, target))

    decision, data = FilePolicy(tmp_path).read("src/app.py", purpose=AUTO)

    assert data is None and decision.reason == "deny.identity_changed" and reads == []


def test_a_resolved_target_other_than_the_one_authorized_is_never_opened(tmp_path, monkeypatch):
    expected = _write(tmp_path, "expected.py").resolve()
    _write(tmp_path, "replacement.py", SENTINEL)
    opened = _recording_open(monkeypatch)

    decision, data = FilePolicy(tmp_path).read("replacement.py", purpose=AUTO, max_bytes=1024, expected_target=expected)

    assert decision.reason == "deny.identity_changed" and data is None
    assert opened == []


def test_a_nonregular_handle_is_never_consumed(tmp_path, monkeypatch):
    target = _write(tmp_path, "target.py").resolve()
    original_fstat = os.fstat
    identity = target.stat().st_ino

    def report_nonregular_handle(fd):
        stat_result = original_fstat(fd)
        if stat_result.st_ino == identity:
            return SimpleNamespace(st_mode=stat.S_IFIFO, st_ino=identity, st_dev=stat_result.st_dev)
        return stat_result

    reads = _recording_reads(monkeypatch)
    monkeypatch.setattr(file_policy.os, "fstat", report_nonregular_handle)

    decision, data = FilePolicy(tmp_path).read("target.py", purpose=AUTO, max_bytes=1024)

    assert decision.reason == "excluded.not_found" and data is None and reads == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO replacement")
def test_a_file_swapped_for_a_fifo_is_opened_without_waiting(tmp_path, monkeypatch):
    target = _write(tmp_path, "target.py").resolve()
    real_os_open = os.open

    def checked_os_open(path, flags, *args, **kwargs):
        if Path(path) == target:
            assert flags & os.O_NONBLOCK
        return real_os_open(path, flags, *args, **kwargs)

    def replace_with_fifo(path, *args, opener, **kwargs):
        assert Path(path) == target
        target.unlink()
        os.mkfifo(target)
        return open(path, *args, opener=opener, **kwargs)

    monkeypatch.setattr(file_policy.os, "open", checked_os_open)
    monkeypatch.setattr(file_policy, "open", replace_with_fifo, raising=False)

    decision, data = FilePolicy(tmp_path).read("target.py", purpose=AUTO, max_bytes=1024)

    assert decision.reason == "excluded.not_found" and data is None


def test_an_excluded_folders_ignore_file_is_never_opened(tmp_path, monkeypatch):
    _write(tmp_path, ".gitignore", "private/\n")
    _write(tmp_path, "private/.gitignore", "!notes.md\n")
    _write(tmp_path, "private/notes.md", SENTINEL)
    _write(tmp_path, "sub/.gitignore", "*.tmp\n")
    _write(tmp_path, "sub/x.txt")
    opened = _recording_open(monkeypatch)
    policy = FilePolicy(tmp_path)

    assert policy.decide("private/notes.md", purpose=AUTO).reason == "ignored.gitignore"
    assert policy.decide("sub/x.txt", purpose=AUTO).allowed
    names = {path.relative_to(tmp_path).as_posix() for path in opened}
    assert "private/.gitignore" not in names and "private/notes.md" not in names
    assert {".gitignore", "sub/.gitignore", "sub/x.txt"} <= names, "an eligible folder's ignore file is read"


def test_names_judges_by_name_and_opens_nothing(tmp_path, monkeypatch):
    _write(tmp_path, "keep.py", SENTINEL)
    _write(tmp_path, ".env", SENTINEL)
    _write(tmp_path, "ignored.py", SENTINEL)
    _write(tmp_path, ".gitignore", "ignored.py\n")
    (tmp_path / "huge.txt").write_text("x" * (2 * 1024 * 1024), encoding="utf-8")

    real = file_policy._read_validated

    def only_ignore_files(path, target, limit):
        assert path.name in file_policy.IGNORE_FILE_NAMES, f"{path} was opened"
        return real(path, target, limit)

    monkeypatch.setattr(file_policy, "_read_validated", only_ignore_files)
    policy = FilePolicy(tmp_path)
    names, unlisted = policy.names()
    assert set(names) == {".gitignore", "huge.txt", "keep.py"} and unlisted == 0
    admits = policy.admitter()
    assert admits("keep.py") and not admits(".env") and not admits("ignored.py") and not admits("gone.py")


def test_ignore_files_are_read_again_only_when_asked(tmp_path):
    _write(tmp_path, "keep.py", SENTINEL)
    policy = FilePolicy(tmp_path)
    assert policy.decide("keep.py", purpose=AUTO).allowed
    _write(tmp_path, ".optimusignore", "keep.py\n")
    assert policy.decide("keep.py", purpose=AUTO).allowed
    policy.forget_ignore_files()
    assert policy.decide("keep.py", purpose=AUTO).reason == "ignored.optimusignore"


def test_one_folders_verdict_is_shared_within_a_walk_and_its_answers_do_not_change(tmp_path):
    for name in ("build/a.py", "build/b.py", "src/nested/c.py", "src/nested/d.py"):
        _write(tmp_path, name, SENTINEL)
    _write(tmp_path, ".gitignore", "build/\n")
    policy = FilePolicy(tmp_path)
    calls = []
    real = policy._match

    def counting(parts, *, is_dir, folded):
        calls.append(is_dir)
        return real(parts, is_dir=is_dir, folded=folded)

    policy._match = counting
    names = policy.names()[0]
    assert set(names) == {".gitignore", "src/nested/c.py", "src/nested/d.py"}
    assert calls.count(True) <= 8, "each folder is judged once in each case mode"


def test_full_walk_reuses_ancestor_matches_without_changing_file_decisions(tmp_path, monkeypatch):
    paths = {
        ".gitignore": "skip/\n",
        "src/.optimusignore": "ignored.py\n",
        "src/a.py": "allowed\n",
        "src/b.py": "allowed\n",
        "src/ignored.py": SENTINEL,
        "src/sub/c.py": "allowed\n",
        "src/sub/d.py": "allowed\n",
        "skip/a.py": SENTINEL,
        "skip/b.py": SENTINEL,
        "src/empty.py": "",
    }
    for path, text in paths.items():
        _write(tmp_path, path, text)
    policy = FilePolicy(tmp_path)
    reference = FilePolicy(tmp_path)
    expected = [reference.decide(path, purpose=AUTO) for path in sorted(paths)]
    calls = []
    original_match = policy._match

    def record_match(parts, *, is_dir, folded):
        if is_dir:
            calls.append((parts, folded))
        return original_match(parts, is_dir=is_dir, folded=folded)

    monkeypatch.setattr(policy, "_match", record_match)

    assert list(policy.walk(purpose=AUTO)) == expected
    assert policy.revision() == reference.revision()
    assert calls and len(calls) == len(set(calls)), "a folder must be matched once in each case mode"


def test_full_walk_forgets_folder_matches_when_ignore_files_are_refreshed(tmp_path):
    _write(tmp_path, "src/a.py")
    _write(tmp_path, "src/b.py")
    policy = FilePolicy(tmp_path)
    walk = policy.walk(purpose=AUTO)
    assert next(walk).allowed

    _write(tmp_path, ".optimusignore", "src/\n")
    policy.forget_ignore_files()

    assert [(row.relative_path, row.reason) for row in walk] == [("src/b.py", "ignored.optimusignore")]


def test_names_counts_a_folder_it_cannot_list(tmp_path, monkeypatch):
    _write(tmp_path, "keep.py", SENTINEL)
    _write(tmp_path, "locked/hidden.py", SENTINEL)
    real = os.scandir

    def scandir(path):
        if str(path).endswith("locked"):
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(file_policy.os, "scandir", scandir)
    assert FilePolicy(tmp_path).names() == (("keep.py",), 1)


def test_names_and_a_full_walk_agree_on_ordinary_text(tmp_path):
    for name in ("a.py", "pkg/b.py", "docs/c.md", ".env", ".git/config"):
        _write(tmp_path, name, SENTINEL)
    policy = FilePolicy(tmp_path)
    assert set(policy.names()[0]) == {decision.relative_path for decision in policy.walk(purpose=AUTO) if decision.allowed}


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows mechanism")
def test_names_judges_a_junction_out_of_the_workspace_by_its_target(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    _write(root, "keep.py", SENTINEL)
    _write(outside, "secret.py", SENTINEL)
    subprocess.run(["cmd", "/c", "mklink", "/J", str(root / "linked"), str(outside)], check=True, capture_output=True)
    names = FilePolicy(root).names()[0]
    assert "keep.py" in names and "linked/secret.py" not in names


def test_names_judges_a_symlink_by_its_target(tmp_path):
    root = tmp_path / "root"
    _write(root, "keep.py", SENTINEL)
    _write(root, ".env", SENTINEL)
    _write(tmp_path, "outside.py", SENTINEL)
    try:
        (root / "out.py").symlink_to(tmp_path / "outside.py")
        (root / "alias.py").symlink_to(root / ".env")
    except OSError:
        pytest.skip("this host cannot create symbolic links")
    names = FilePolicy(root).names()[0]
    assert names == ("keep.py",)


def test_names_refuses_what_a_read_would_refuse_for_its_spelling(tmp_path, monkeypatch):
    _write(tmp_path, "keep.py", SENTINEL)
    policy = FilePolicy(tmp_path)
    monkeypatch.setattr(policy, "_listing", lambda *_args: iter([(("keep.py",), True), (("a:b.py",), True), (("c\\d.py",), True)]))
    assert policy.names()[0] == ("keep.py",)
    assert not policy.admitter()("a:b.py")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot create this name")
def test_names_and_a_read_agree_on_a_real_file_with_a_colon(tmp_path):
    _write(tmp_path, "keep.py", SENTINEL)
    (tmp_path / "a:b.py").write_text(SENTINEL, encoding="utf-8")
    policy = FilePolicy(tmp_path)
    assert policy.names()[0] == ("keep.py",)
    assert not policy.read("a:b.py", purpose=AUTO)[0].allowed


def test_the_name_admitter_judges_a_name_alone_whether_or_not_a_file_has_it(tmp_path: Path) -> None:
    """Plan 12.13 `/why`: a reference a person typed is shown back only if no secret, reserved or ignore rule denies the name."""
    (tmp_path / ".gitignore").write_text("private/\n", encoding="utf-8")
    (tmp_path / "kept.py").write_text("x = 1\n", encoding="utf-8")
    admits = FilePolicy(tmp_path).name_admitter()
    assert admits("kept.py") and admits("missing.py") and admits("src/gone/config.py")
    assert not admits("private/config.py") and not admits("private/missing.py")
    assert not admits(".env") and not admits("../outside.py") and not admits("/abs.py")
    assert not FilePolicy(tmp_path).admitter()("missing.py")  # the file gate still needs the file


def test_a_listing_stops_when_its_check_does(tmp_path):
    for number in range(20):
        _write(tmp_path, f"d{number}/a.py", SENTINEL)
    calls = []

    def check():
        calls.append(1)
        if len(calls) > 5:
            raise TimeoutError

    with pytest.raises(TimeoutError):
        FilePolicy(tmp_path).names(check)
    assert len(calls) == 6


def test_a_listing_never_takes_a_whole_folder_before_its_check(tmp_path, monkeypatch):
    for number in range(20):
        _write(tmp_path, f"f{number}.py", SENTINEL)
    taken, calls, real = [], [], os.scandir

    @contextmanager
    def counted(folder):
        with real(folder) as found:
            yield (taken.append(1) or entry for entry in found)

    def check():
        calls.append(1)
        if len(calls) > 5:
            raise TimeoutError

    monkeypatch.setattr("optimus.guardrails.file_policy.os.scandir", counted)
    with pytest.raises(TimeoutError):
        FilePolicy(tmp_path).names(check)
    assert len(taken) <= 6


def test_a_very_deep_tree_is_cut_and_said(tmp_path):
    """Each level is a frame: a chain of some 1,000 short folders ended in a RecursionError."""
    made = [file_policy._extended(str(tmp_path))]
    _write(tmp_path, "a.py", SENTINEL)
    try:
        for _ in range(1100):  # os.makedirs and shutil.rmtree recurse too
            made.append(os.path.join(made[-1], "d"))
            os.mkdir(made[-1])
        assert FilePolicy(tmp_path).names() == (("a.py",), 1)
    finally:
        for folder in reversed(made[1:]):
            os.rmdir(folder)


def test_a_listing_checks_before_it_asks_what_an_entry_is(tmp_path, monkeypatch):
    """A folder of broken links yields nothing, so the caller's own check never ran."""
    asked, late = [], [False]

    class _Broken:
        path = str(tmp_path / "link")
        name = "link"

        def is_symlink(self):
            asked.append(1)
            late[0] = True
            return True

        def is_junction(self):
            return False

        def is_dir(self, follow_symlinks=True):
            return False

        def is_file(self):
            return False

    def check():
        if late[0]:
            raise TimeoutError

    monkeypatch.setattr(file_policy.os, "scandir", lambda path: nullcontext(iter([_Broken()] * 50)))
    with pytest.raises(TimeoutError):
        FilePolicy(tmp_path).names(check)
    assert len(asked) == 1


# --- Plan 12.23 v2: `names` works a folder's rules out once and keeps what a matcher answered; its results are the admitter's ---


def _asked(policy: FilePolicy, monkeypatch) -> list[str]:
    """The ignore files a policy looks for on the disk, in order."""
    asked: list[str] = []
    real = policy._read_ignore_file

    def read(folder, name):
        asked.append("/".join((*folder, name)))
        return real(folder, name)

    monkeypatch.setattr(policy, "_read_ignore_file", read)
    return asked


def _names_like_the_admitter(root: Path, monkeypatch) -> tuple[str, ...]:
    """What `names` gives, after a policy of its own has asked the admitter for every listed file in the same order: the same names,
    the same count of folders it could not list, the same ignore files looked for in the same order, and the same revision."""
    fast, slow = FilePolicy(root), FilePolicy(root)
    asked, expected = _asked(fast, monkeypatch), _asked(slow, monkeypatch)
    entries = list(slow._listing(file_policy._extended(str(slow.root)), (), frozenset()))
    admits = slow.admitter()
    wanted = tuple("/".join(parts) for parts in sorted(parts for parts, listed in entries if listed) if admits("/".join(parts)))
    names, unlisted = fast.names()
    assert (names, unlisted) == (wanted, sum(1 for _parts, listed in entries if not listed))
    assert asked == expected and fast.revision() == slow.revision()
    return names


@pytest.mark.parametrize(
    ("ignores", "files", "kept"),
    [
        pytest.param(
            {".gitignore": "*.log\n!keep.log\n"},
            ("a.log", "keep.log", "d/b.log", "d/keep.log"),
            ("d/keep.log", "keep.log"),
            id="last-match",
        ),
        pytest.param({".gitignore": "*.log\n", "d/.gitignore": "!b.log\n"}, ("d/a.log", "d/b.log"), ("d/b.log",), id="deeper-overrides"),
        pytest.param({".gitignore": "a.py\n", ".optimusignore": "!a.py\nb.py\n"}, ("a.py", "b.py"), ("a.py",), id="optimusignore-after"),
        pytest.param({".gitignore": "out/\n"}, ("out/a.py", "d/out"), ("d/out",), id="folder-rule-spares-a-file"),
        pytest.param({".gitignore": "/a.py\nd/*.py\n"}, ("a.py", "d/a.py", "e/a.py", "e/d/a.py"), ("e/a.py", "e/d/a.py"), id="anchored"),
        pytest.param({"d/.gitignore": "/a.py\n"}, ("a.py", "d/a.py", "d/e/a.py"), ("a.py", "d/e/a.py"), id="anchored-below"),
        pytest.param({".gitignore": "out/\n!out/a.py\n", "out/.gitignore": "!a.py\n"}, ("out/a.py",), (), id="nothing-back-from-excluded"),
        pytest.param(
            {"d/.gitignore": "x.py\n", "e/.gitignore": "y.py\n"},
            ("d/x.py", "d/y.py", "e/x.py", "e/y.py"),
            ("d/y.py", "e/x.py"),
            id="siblings",
        ),
        pytest.param({"d/.gitignore": "x/\n", "e/.gitignore": "x/\n"}, ("d/x", "e/x/a.py"), ("d/x",), id="same-rules-file-then-folder"),
        pytest.param({"d/.gitignore": "x/\n", "e/.gitignore": "x/\n"}, ("d/x/a.py", "e/x"), ("e/x",), id="same-rules-folder-then-file"),
        pytest.param(
            {"d/.gitignore": "a.py\n!A.PY\n", "e/.gitignore": "a.py\n!A.PY\n"},
            ("d/A.py", "e/a.py"),
            ("d/A.py",),
            id="same-rules-two-spellings",
        ),
        pytest.param({".gitignore": "!.env\n", "d/.gitignore": "*\n"}, (".env", "node_modules/a.js", "d/key.pem"), (), id="denied-names"),
    ],
)
def test_names_gives_what_the_admitter_gives(tmp_path, monkeypatch, ignores, files, kept):
    for name, text in ignores.items():
        _write(tmp_path, name, text)
    for name in files:
        _write(tmp_path, name)

    names = _names_like_the_admitter(tmp_path, monkeypatch)

    assert tuple(name for name in names if name.rsplit("/", 1)[-1] not in file_policy.IGNORE_FILE_NAMES) == kept


@pytest.mark.parametrize("change", ["added", "changed", "deleted", "same length", "unreadable", "a folder"])
def test_names_judges_afresh_when_an_ignore_file_changed_since_the_last_scan(tmp_path, monkeypatch, change):
    rule = tmp_path / "d" / ".gitignore"
    for name in ("d/a.py", "d/b.py", "d/e/a.py", "z.py"):
        _write(tmp_path, name)
    if change != "added":
        _write(tmp_path, "d/.gitignore", "a.py\n")
    before = _names_like_the_admitter(tmp_path, monkeypatch)
    assert ("d/a.py" in before) is (change == "added")

    if change in ("deleted", "a folder"):
        rule.unlink()
    if change == "a folder":
        rule.mkdir()
    if change in ("added", "changed", "same length"):
        _write(tmp_path, "d/.gitignore", {"added": "a.py\n", "changed": "e/\nb.py\n", "same length": "b.py\n"}[change])
    if change == "unreadable":
        rule.write_bytes(b"#" * (file_policy._MAX_IGNORE_FILE_BYTES + 1))
    after = _names_like_the_admitter(tmp_path, monkeypatch)

    assert {name for name in after if not name.endswith("ignore")} == {
        "added": {"d/b.py", "z.py"},
        "changed": {"d/a.py", "z.py"},
        "deleted": {"d/a.py", "d/b.py", "d/e/a.py", "z.py"},
        "same length": {"d/a.py", "d/e/a.py", "z.py"},
        "unreadable": {"z.py"},
        "a folder": {"z.py"},
    }[change]


def test_names_sees_an_ignore_file_that_came_after_its_folder_was_listed(tmp_path, monkeypatch):
    _write(tmp_path, "d/a.py", SENTINEL)
    _write(tmp_path, "z.py")
    policy = FilePolicy(tmp_path)
    real = policy._listing

    def listing(*args):
        yield from real(*args)
        _write(tmp_path, "d/.optimusignore", "a.py\n")

    monkeypatch.setattr(policy, "_listing", listing)

    assert policy.names() == (("z.py",), 0)
    assert not policy.read("d/a.py", purpose=AUTO)[0].allowed, "a read by the same policy goes by the same rules"


@pytest.mark.parametrize(
    ("rule", "kept"), [("d/b.py\n", ("d/a.py", "z.py")), ("d/\n", ("d/a.py", "z.py")), ("z.py\n", ("d/a.py", "d/b.py"))]
)
def test_names_judges_what_is_left_by_the_new_rules_once_the_ignore_files_are_forgotten(tmp_path, rule, kept):
    for name in ("d/a.py", "d/b.py", "z.py"):
        _write(tmp_path, name)
    _write(tmp_path, ".gitignore", "*.log\n")
    policy, changed = FilePolicy(tmp_path), []

    def check():
        if not changed and ("d",) in policy._ignore_files:  # d/a.py was judged, by the root's rules and its folder's
            _write(tmp_path, ".gitignore", rule)
            policy.forget_ignore_files()
            changed.append(rule)

    names = policy.names(check)[0]

    fresh = FilePolicy(tmp_path)
    fresh.names()
    assert changed and names == (".gitignore", *kept) and policy.revision() == fresh.revision()


@contextmanager
def _another_thread_loading_the_root_rules(policy: FilePolicy, monkeypatch, *, held: str):
    """Another thread that found no rules kept for the root and is held before or after it reads them, until the block lets it go on."""
    waiting, go_on, real = threading.Event(), threading.Event(), policy._read_ignore_file

    def read(folder, name):
        mine = threading.current_thread() is thread and name == {"before": ".gitignore", "after": ".optimusignore"}[held]
        if mine:
            waiting.set()
            assert go_on.wait(10)
        return real(folder, name)

    def finish():
        go_on.set()
        thread.join(10)
        assert not thread.is_alive()

    monkeypatch.setattr(policy, "_read_ignore_file", read)
    thread = threading.Thread(target=policy._load, args=((),))
    thread.start()
    try:
        assert waiting.wait(10)
        yield finish
    finally:
        go_on.set()
        thread.join(10)


def test_names_and_every_later_look_go_by_the_same_rules_when_two_threads_load_them_at_once(tmp_path, monkeypatch):
    for name in ("a.py", "b.py"):
        _write(tmp_path, name)
    _write(tmp_path, ".gitignore", "*.log\n")
    policy = FilePolicy(tmp_path)
    with _another_thread_loading_the_root_rules(policy, monkeypatch, held="before") as finish:

        def check():
            if () in policy._ignore_files and "*.log" in (tmp_path / ".gitignore").read_text():
                _write(tmp_path, ".gitignore", "b.py\n")
                finish()  # it reads the new rules, after this thread kept the old ones

        names = policy.names(check)[0]

    assert (tmp_path / ".gitignore").read_text() == "b.py\n"
    assert names == tuple(name for name in (".gitignore", "a.py", "b.py") if policy.decide(name, purpose=AUTO).allowed)
    assert names == policy.names()[0]


def test_rules_that_were_being_read_when_they_were_forgotten_are_not_kept(tmp_path, monkeypatch):
    for name in ("a.py", "b.py"):
        _write(tmp_path, name)
    _write(tmp_path, ".gitignore", "*.log\n")
    policy = FilePolicy(tmp_path)
    with _another_thread_loading_the_root_rules(policy, monkeypatch, held="after") as finish:
        _write(tmp_path, ".gitignore", "b.py\n")
        policy.forget_ignore_files()
        finish()

    assert policy.names()[0] == (".gitignore", "a.py")


def test_names_never_looks_for_the_ignore_files_of_an_excluded_folder(tmp_path, monkeypatch):
    for name in ("out/deep/a.py", "d/a.py", "key/server.pem"):
        _write(tmp_path, name, SENTINEL)
    _write(tmp_path, ".gitignore", "out/\n")
    policy = FilePolicy(tmp_path)
    asked = _asked(policy, monkeypatch)

    assert policy.names()[0] == (".gitignore", "d/a.py")
    assert asked == [".gitignore", ".optimusignore", "d/.gitignore", "d/.optimusignore"], "each once, outermost first"


@pytest.mark.parametrize("target", ["inside", "with its own rules", "excluded", "skipped", "outside"])
def test_names_judges_a_linked_folder_like_the_admitter(tmp_path, monkeypatch, target):
    root = tmp_path / "root"
    folder = {"excluded": root / "out", "skipped": root / "node_modules", "outside": tmp_path / "away"}.get(target, root / "real")
    _write(folder, "a.py", SENTINEL)
    _write(folder, "b.py", SENTINEL)
    _write(root, "linked/a.py")
    _write(root, ".gitignore", "out/\n")
    if target == "with its own rules":
        _write(folder, ".gitignore", "b.py\n")
    assert "linked/a.py" in _names_like_the_admitter(root, monkeypatch), "an ordinary folder first"

    shutil.rmtree(root / "linked")
    _link_folder(root / "linked", folder)
    try:
        names = _names_like_the_admitter(root, monkeypatch)
    finally:
        _unlink_folder(root / "linked")

    linked = {name for name in names if name.startswith("linked/") and name.endswith(".py")}
    followed = {"inside": {"linked/a.py", "linked/b.py"}, "with its own rules": {"linked/a.py"}} if WINDOWS else {}
    assert linked == followed.get(target, set()), "the listing follows a junction and no symbolic link"


def test_names_takes_a_linked_ignore_name_for_one_that_cannot_be_evaluated(tmp_path, monkeypatch):
    _write(tmp_path, "d/a.py", SENTINEL)
    _write(tmp_path, "e/rules.txt")
    _link_folder(tmp_path / "d" / ".gitignore", tmp_path / "e")
    try:
        names = _names_like_the_admitter(tmp_path, monkeypatch)
    finally:
        _unlink_folder(tmp_path / "d" / ".gitignore")

    assert names == ("e/rules.txt",)


@pytest.mark.skipif(not WINDOWS, reason="NTFS compares names case-insensitively, as Git's core.ignorecase there")
def test_names_goes_by_both_case_readings_like_the_admitter(tmp_path, monkeypatch):
    for name in ("public.txt", "LOUD.TXT", "Out/a.py", "d/a.py"):
        _write(tmp_path, name)
    _write(tmp_path, ".gitignore", "*.txt\n!PUBLIC.TXT\nout/\n")
    _write(tmp_path, "d/.GITIGNORE", "a.py\n")  # Windows finds it by the other name

    assert _names_like_the_admitter(tmp_path, monkeypatch) == (".gitignore", "d/.GITIGNORE")


def _counted_matches(monkeypatch) -> list[str]:
    matched: list[str] = []
    real = file_policy.pathspec.GitIgnoreSpec.check_file

    def check_file(spec, text, *args, **kwargs):
        matched.append(text)
        return real(spec, text, *args, **kwargs)

    monkeypatch.setattr(file_policy.pathspec.GitIgnoreSpec, "check_file", check_file)
    return matched


def test_a_folders_rules_are_worked_out_once_in_a_scan(tmp_path, monkeypatch):
    for name in ("a.py", "d/a.py", "d/b.py", "d/e/a.py", "d/e/b.py"):
        _write(tmp_path, name)
    policy, real, asked = FilePolicy(tmp_path), FilePolicy._load, []
    monkeypatch.setattr(policy, "_load", lambda folder: asked.append(folder) or real(policy, folder))

    assert len(policy.names()[0]) == 5
    assert asked == [(), ("d",), ("d", "e")]

    policy.forget_ignore_files()
    asked.clear()
    policy.names(lambda: policy.forget_ignore_files() if len(asked) == 2 else None)
    assert asked == [(), ("d",), (), ("d",), ("d", "e")], "forgotten once, looked at again once"


def test_a_second_scan_matches_only_what_no_scan_has_matched(tmp_path, monkeypatch):
    monkeypatch.setattr(file_policy, "_ANSWERS", {})
    for name in ("d/a.py", "d/b.py", "e/a.py"):
        _write(tmp_path, name)
    _write(tmp_path, ".gitignore", "*.log\n")
    matched = _counted_matches(monkeypatch)

    first = FilePolicy(tmp_path).names()
    modes = 2 if file_policy._CASE_INSENSITIVE else 1
    assert sorted(matched) == sorted([".gitignore", "d/", "d/a.py", "d/b.py", "e/", "e/a.py"] * modes), "a folder once, not once per file"
    matched.clear()
    assert FilePolicy(tmp_path).names() == first and matched == []
    _write(tmp_path, "e/c.py")
    assert FilePolicy(tmp_path).names()[0] == (*first[0], "e/c.py") and matched == ["e/c.py"] * modes
    matched.clear()
    _write(tmp_path, ".gitignore", "*.tmp\n")
    FilePolicy(tmp_path).names()
    assert len(matched) == 7 * modes, "other rules, so everything is matched again"


def test_an_answer_is_kept_for_its_rules_its_case_reading_and_its_whole_text_only(tmp_path, monkeypatch):
    monkeypatch.setattr(file_policy, "_ANSWERS", {})
    one, two = tmp_path / "one", tmp_path / "two"
    for root, rule in ((one, "a.py\n"), (two, "b.py\n")):
        for name in ("a.py", "b.py"):
            _write(root, name)
        _write(root, ".gitignore", rule)
    assert FilePolicy(one).names()[0] == (".gitignore", "b.py") and FilePolicy(two).names()[0] == (".gitignore", "a.py")

    _write(tmp_path, "three/.gitignore", "X/\n!*.PY\n*.py\n!C.PY\n")
    for name in ("three/x", "three/d/x/a.txt", "three/c.txt"):
        _write(tmp_path, name)
    three = tmp_path / "three"
    kept = _names_like_the_admitter(three, monkeypatch)
    assert "x" in kept and ("d/x/a.txt" in kept) is not file_policy._CASE_INSENSITIVE
    assert {len(key) for key in file_policy._ANSWERS} == {3}


def test_the_kept_answers_are_bounded_and_a_full_table_changes_nothing(tmp_path, monkeypatch):
    for number in range(12):
        _write(tmp_path, f"d{number % 3}/f{number}.py")
    _write(tmp_path, ".gitignore", "f1*.py\n")
    whole = _names_like_the_admitter(tmp_path, monkeypatch)
    table: dict = {}
    monkeypatch.setattr(file_policy, "_ANSWERS", table)
    monkeypatch.setattr(file_policy, "_MAX_ANSWERS", 5)
    sizes = []

    names = FilePolicy(tmp_path).names(lambda: sizes.append(len(table)))[0]

    assert names == whole and len(names) == 10
    assert max(sizes) <= 5 and len(table) <= 5 and sizes.count(0) < len(sizes)


def test_another_thread_may_empty_the_kept_answers_at_any_time(tmp_path, monkeypatch):
    class Emptied(dict):
        def __contains__(self, key):
            if found := super().__contains__(key):
                self.clear()  # `answer` reads in one step and never looks first; if it did, another thread could do this in between
            return found

    for name in ("d/a.py", "d/b.py"):
        _write(tmp_path, name)
    _write(tmp_path, ".gitignore", "b.py\n")
    monkeypatch.setattr(file_policy, "_ANSWERS", Emptied())
    for _scan in range(2):
        assert FilePolicy(tmp_path).names()[0] == (".gitignore", "d/a.py")


def test_two_threads_never_keep_more_answers_than_the_bound(tmp_path, monkeypatch):
    both_looked = threading.Barrier(2)

    class Slow(dict):
        def __len__(self):
            size = super().__len__()
            with suppress(threading.BrokenBarrierError):
                both_looked.wait(0.5)  # where both may look before either adds, both see room for one
            return size

    table = Slow({("", False, ""): None})
    monkeypatch.setattr(file_policy, "_ANSWERS", table)
    monkeypatch.setattr(file_policy, "_MAX_ANSWERS", 2)
    _write(tmp_path, ".gitignore", "a.py\n")
    (rules,) = FilePolicy(tmp_path)._load(())
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda text: rules.answer(text, folded=False), ("a.py", "b.py"))) == [True, None]

    assert dict.__len__(table) <= 2


def test_a_java_token_package_is_eligible_for_each_file_purpose(tmp_path):
    java = "hadoop-common/src/main/java/org/apache/hadoop/security/token/TokenFixture.java"
    target = tmp_path / java
    target.parent.mkdir(parents=True)
    expected = b"class TokenFixture {}\n"
    target.write_bytes(expected)
    for purpose in FilePurpose:
        decision, body = FilePolicy(tmp_path).read(java, purpose=purpose)
        assert decision.allowed and body == expected

    assert java in FilePolicy(tmp_path).names()[0]
    assert FilePolicy(tmp_path).name_admitter()(java)
    _write(tmp_path, ".optimusignore", java + "\n")
    assert java not in FilePolicy(tmp_path).names()[0]
    assert not FilePolicy(tmp_path).decide(java, purpose=FilePurpose.INDEX).allowed


def test_java_token_does_not_admit_other_secret_paths(tmp_path):
    for relative in (
        "src/main/java/org/Token/App.java",
        "src/main/java/org/token/example.py",
        "src/test/java/org/token/readme.md",
        "src/test/java/org/token/invalid-name.java",
        "src/test/java/org/credentials/token/App.java",
        "src/test/java/org/token/secrets/App.java",
        "src/test/java/org/token/private.key",
    ):
        _write(tmp_path, relative)
        assert FilePolicy(tmp_path).read(relative, purpose=AUTO)[1] is None


def _toolbox(workspace: Path) -> AgentToolbox:
    context = RuntimeContext(
        execution_mode=ExecutionMode.AGENT, state=AgentState.EXECUTING, approval_granted=True, user_approval_id="approval-1"
    )
    return AgentToolbox.for_workspace(workspace_root=workspace, context=context, run_id="run-1")


@pytest.mark.parametrize(
    "relative",
    [
        "hadoop-common/src/main/java/org/apache/hadoop/security/token/TokenFixture.java",
        "hadoop-common/src/test/java/org/apache/hadoop/security/token/child/package-info.java",
    ],
)
def test_java_token_packages_admit_workspace_reads_and_approved_edits(tmp_path, relative):
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"class Example {}\n")
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=())
    request = PreToolRequest(
        run_id="run-1",
        session_id=None,
        execution_mode=ExecutionMode.AGENT,
        tool_surface=ToolSurface.FILE_WRITE,
        action="write_file",
        target_path=str(target),
        requested_relative_path=relative.replace("/", "\\"),
    )
    assert guard.check(request).verdict is PreToolVerdict.HOLD
    assert guard.check(replace(request, approval_granted=True)).verdict is PreToolVerdict.ALLOW
    assert guard.check(replace(request, tool_surface=ToolSurface.SHELL, approval_granted=True)).verdict is PreToolVerdict.BLOCK
    assert PathSafetyValidator(workspace_root=tmp_path).validate_read(target).rule_id == "path.secret.read"

    toolbox = _toolbox(tmp_path)
    assert toolbox.read_file(target, requested=relative)[0] == "class Example {}\n"
    existing = hashlib.sha256(target.read_bytes()).hexdigest()
    toolbox.write_file(
        target,
        "class Edited {}\n",
        requested=relative,
        expected_sha256=existing,
        expected_state=None,
        expected_destination=target.resolve(),
        newline="",
    )
    assert target.read_bytes() == b"class Edited {}\n"

    toolbox.write_file(
        target,
        "class Rewritten {}\n",
        requested=relative,
        expected_state=hashlib.sha256(target.read_bytes()).hexdigest(),
        expected_destination=target.resolve(),
    )
    assert target.read_bytes() == b"class Rewritten {}\n"


@pytest.mark.parametrize(
    "protected",
    [
        "src/main/java/org/example/Token/App.java",
        "src/test/JAVA/org/example/token/App.java",
        "src/test/java/org/example/token/App.JAVA",
        "src/test/java/org/example/token/bad-class.java",
        "src/test/java/org/bad-package/token/App.java",
        "src/test/java/org/example/token/README.md",
        "src/test/java/org/example/token/__init__.py",
        "src/test/java/org/example/token",
        "src/dev/java/org/example/token/App.java",
        "token/src/main/java/org/example/token/App.java",
        "secrets/src/main/java/org/example/token/App.java",
        "src/test/java/org/example/credentials/token/App.java",
        "src/test/java/org/example/token/.env.local",
        "src/test/java/org/example/token/sub/../App.java",
        "src/test/java/org/example/token/App.java:alternate",
    ],
)
def test_lexical_protected_side_of_a_resolved_file_still_blocks_reads_and_writes(tmp_path, protected):
    guard = PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=())
    request = PreToolRequest(
        run_id="run-1",
        session_id=None,
        execution_mode=ExecutionMode.AGENT,
        tool_surface=ToolSurface.FILE_READ,
        action="read_file",
        target_path=str(tmp_path / "safe" / "App.java"),
        requested_relative_path=protected,
        approval_granted=True,
    )
    assert guard.check(request).verdict is PreToolVerdict.BLOCK
    assert guard.check(replace(request, tool_surface=ToolSurface.FILE_WRITE)).verdict is PreToolVerdict.BLOCK


def test_a_java_token_path_does_not_exempt_an_outside_or_protected_target(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    guard = PreToolGuard.for_workspace(workspace_root=workspace, allowed_network_hosts=())
    for target in (tmp_path / "src/main/java/token/App.java", workspace / "secrets/App.java"):
        request = PreToolRequest(
            run_id="run-1",
            session_id=None,
            execution_mode=ExecutionMode.AGENT,
            tool_surface=ToolSurface.FILE_READ,
            action="read_file",
            target_path=str(target),
            requested_relative_path="src/main/java/org/example/token/App.java",
            approval_granted=True,
        )
        assert guard.check(request).verdict is PreToolVerdict.BLOCK
        assert guard.check(replace(request, tool_surface=ToolSurface.FILE_WRITE)).verdict is PreToolVerdict.BLOCK


def test_java_token_exception_uses_roots_below_the_workspace(tmp_path):
    workspace = tmp_path / "src/main/java"
    workspace.mkdir(parents=True)
    validator = PathSafetyValidator(workspace_root=workspace)
    candidate = workspace / "token/App.java"
    assert validator.validate_read(candidate, requested_relative_path="token/App.java", allow_java_token=True).rule_id == "path.secret.read"
    candidate = workspace / "token/module/src/main/java/token/App.java"
    assert validator.validate_read(candidate, allow_java_token=True).rule_id == "path.secret.read"


def test_java_token_package_aliases_check_the_name_and_the_real_target(tmp_path):
    qualifying_path = "src/main/java/org/example/token/App.java"
    ordinary = tmp_path / "ordinary"
    approved = tmp_path / "src/main/java/org/example/token"
    protected = tmp_path / "secrets"
    for folder in (ordinary, approved, protected):
        folder.mkdir(parents=True)
        (folder / "App.java").write_bytes(b"class App {}\n")
    aliases = (
        (tmp_path / "unqualified/token", approved, False),
        (tmp_path / "other/src/test/java/org/token", approved, True),
        (tmp_path / "third/src/test/java/org/token", protected, False),
        (tmp_path / "fourth/src/test/java/org/token", ordinary, True),
    )
    policy = FilePolicy(tmp_path)
    toolbox = _toolbox(tmp_path)
    assert policy.read(qualifying_path, purpose=FilePurpose.INDEX)[0].allowed
    for alias, destination, allowed in aliases:
        alias.parent.mkdir(parents=True)
        if sys.platform == "win32":
            import _winapi

            _winapi.CreateJunction(str(destination), str(alias))
        else:
            alias.symlink_to(destination, target_is_directory=True)
        try:
            path = alias / "App.java"
            relative = path.relative_to(tmp_path).as_posix()
            decision, data = policy.read(relative, purpose=FilePurpose.INDEX)
            assert decision.allowed == allowed
            if allowed:
                assert data == b"class App {}\n"
                assert toolbox.read_file(path, requested=relative)[0] == "class App {}\n"
            else:
                assert data is None
                with pytest.raises(PermissionError, match="secret"):
                    toolbox.read_file(path, requested=relative)
        finally:
            if sys.platform == "win32":
                os.rmdir(alias)
            else:
                alias.unlink()


def test_ranged_read_admits_only_the_qualified_java_token_file(tmp_path):
    java = "module/src/main/java/org/example/token/TokenFixture.java"
    blocked = "module/src/main/java/org/example/token/PrivateNotes.md"
    target = tmp_path / java
    target.parent.mkdir(parents=True)
    target.write_bytes(b"class TokenFixture {}\n")
    (tmp_path / blocked).write_bytes(b"protected_body_fixture\n")
    tools = GuardedLoopToolExecutor(guard=PreToolGuard.for_workspace(workspace_root=tmp_path, allowed_network_hosts=()))

    def read(relative: str):
        return tools.read_file_range(
            workspace_root=tmp_path,
            run_id="run-1",
            session_id=None,
            execution_mode=ExecutionMode.AGENT,
            request=PlanningReadRequest(path=relative, start_byte=6, end_byte=18),
        )

    assert read(java).range_text == "TokenFixture"
    with pytest.raises(LoopToolBlocked, match="secret"):
        read(blocked)


def test_an_approved_write_can_create_a_java_file_in_an_existing_token_package(tmp_path):
    relative = "module/src/main/java/org/example/token/NewFixture.java"
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    toolbox = _toolbox(tmp_path)

    resolved, reason = toolbox.planned_write_target(relative, may_create_folders=True)
    assert resolved == target.resolve() and not reason
    assert not target.exists()
    toolbox.write_file(target, "class NewFixture {}\n", requested=relative, expected_state=ABSENT, expected_destination=resolved)
    assert target.read_bytes() == b"class NewFixture {}\n"


@pytest.mark.parametrize("has_token_package", [False, True])
def test_the_file_exception_does_not_authorize_creating_token_or_subpackage_directories(tmp_path, has_token_package):
    token = tmp_path / "module/src/main/java/org/example/token"
    if has_token_package:
        token.mkdir(parents=True)
    parent = token / "subpackage" if has_token_package else token
    target = parent / "NewFixture.java"
    relative = target.relative_to(tmp_path).as_posix()
    toolbox = _toolbox(tmp_path)

    assert toolbox.planned_write_target(relative, may_create_folders=True) == (None, WRITE_FOLDER_POLICY_REFUSAL)
    with pytest.raises(PermissionError, match=WRITE_FOLDER_POLICY_REFUSAL):
        toolbox.write_file(
            target, "class NewFixture {}\n", requested=relative, expected_state=ABSENT, expected_destination=target.resolve()
        )
    assert not parent.exists() and token.exists() is has_token_package
