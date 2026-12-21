"""Boundary proofs for the pytest run context: selection, native failures and the record policy.

Selection probes run real nested pytest sessions against a synthetic target in
`test_run_context.py`. The target carries a marker only when a probe asks for one through the
environment, so no live service is involved and an operator's own marker runs never select it.
Native failures are injected over the real kernel32 binding, one call at a time. The collision
proof runs in its own interpreter against a job that the proof itself creates.
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import subprocess
import sys
import threading
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support import child_keyring, child_tripwire
from tools.testing import run_context, run_context_records, run_context_windows

_ROOT = Path(__file__).resolve().parents[3]
_TARGET = "tests/unit/tools/test_run_context.py::test_probe_sentinel"
_APPROVED = run_context.APPROVED_DEFAULT_MARKER_EXPRESSION
_windows = pytest.mark.skipif(sys.platform != "win32", reason="native job ownership is Windows-only")


def _context(request: pytest.FixtureRequest) -> run_context.RunContext:
    for value in request.config.stash._storage.values():  # noqa: SLF001 - the stash key is private to conftest
        if isinstance(value, run_context.RunContext):
            return value
    raise AssertionError("the root conftest did not start a run context")


def _probe(tmp_path: Path, arguments: tuple[str, ...], mark: str) -> tuple[int, dict[str, object] | None, str]:
    """Run the synthetic target in a real nested pytest; return exit code, what it reported, and output."""
    sentinel = tmp_path / "sentinel.json"
    environment = {**os.environ, "OPTIMUS_TEST_RUN_CONTEXT_PROBE_SENTINEL": str(sentinel)}
    environment.pop("OPTIMUS_TEST_RUN_CONTEXT_PROBE_MARK", None)
    if mark:
        environment["OPTIMUS_TEST_RUN_CONTEXT_PROBE_MARK"] = mark
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", _TARGET, *arguments],
        cwd=_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    reported = json.loads(sentinel.read_text(encoding="utf-8")) if sentinel.is_file() else None
    return completed.returncode, reported, completed.stdout + completed.stderr


def _alternate_config(tmp_path: Path, expression: str) -> tuple[str, ...]:
    config = tmp_path / "alternate.ini"
    config.write_text(
        f'[pytest]\npythonpath = src .\nasyncio_mode = auto\naddopts = --import-mode=importlib -m "{expression}"\n',
        encoding="utf-8",
    )
    return ("-c", str(config), "--rootdir", str(_ROOT))


def test_the_frozen_default_expression_equals_the_repository_configuration() -> None:
    addopts = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]["addopts"]
    assert addopts[addopts.index("-m") + 1] == _APPROVED
    assert addopts.count("-m") == 1


# --- A1: only the approved default selection, under the repository's own configuration, is ACTIVE.

_PASSIVE_PROBES = [
    pytest.param(("-o", "addopts=-m e2e"), "e2e", "overridden_addopts", id="overridden-addopts-selects-e2e"),
    pytest.param(("-o", "addopts=-m e2e", "-m", _APPROVED), "", "overridden_addopts", id="mixed-override-then-default"),
    pytest.param(("-m", "e2e"), "e2e", "non_default_selection", id="explicit-non-default"),
    pytest.param(("-m", "not e2e"), "", "non_default_selection", id="unknown-partial-expression"),
    pytest.param(("--test-run-context=passive",), "", "requested", id="requested-passive"),
]


@pytest.mark.parametrize(("arguments", "mark", "reason"), _PASSIVE_PROBES)
def test_a_selection_that_is_not_the_approved_default_runs_passive(
    tmp_path: Path, arguments: tuple[str, ...], mark: str, reason: str
) -> None:
    code, reported, output = _probe(tmp_path, arguments, mark)
    assert code == 0 and reported is not None, output
    assert (reported["mode"], reported["reason"]) == ("passive", reason), output
    assert reported["guard"] == "not_installed" and reported["owns_job"] is False, reported
    assert reported["real_adapter_replaced"] is False and reported["protected_roots"] == 0, reported
    if sys.platform == "linux":
        assert reported["posix_home_is_authenticated"] is True, reported
    assert f"mode=passive reason={reason}" in output and "guard=not_installed" in output, output


@pytest.mark.parametrize(("expression", "mark"), [(_APPROVED, ""), ("e2e", "e2e")], ids=["same-default", "selects-e2e"])
def test_another_config_file_runs_passive_whatever_it_selects(tmp_path: Path, expression: str, mark: str) -> None:
    code, reported, output = _probe(tmp_path, _alternate_config(tmp_path, expression), mark)
    assert code == 0 and reported is not None, output
    assert (reported["mode"], reported["reason"]) == ("passive", "foreign_configuration"), output
    assert reported["guard"] == "not_installed" and reported["owns_job"] is False, reported
    assert reported["real_adapter_replaced"] is False, reported


def test_the_default_written_out_explicitly_stays_active(tmp_path: Path) -> None:
    code, reported, output = _probe(tmp_path, ("-m", _APPROVED), "")
    assert code == 0 and reported is not None, output
    assert (reported["mode"], reported["reason"]) == ("active", "default_selection"), output
    if sys.platform == "win32":
        assert reported["owns_job"] is True and reported["guard"] in {"pytest_process_guard", "main5_guard_present"}
    if sys.platform == "linux":
        assert reported["guard"] == "unsupported_platform" and reported["posix_home_is_authenticated"] is False, reported


def test_a_collection_only_run_is_passive_and_executes_nothing(tmp_path: Path) -> None:
    code, reported, output = _probe(tmp_path, ("--collect-only",), "")
    assert code == 0 and reported is None, output
    assert "mode=passive reason=collection_only" in output and "guard=not_installed" in output, output


def _config(**changes: object) -> SimpleNamespace:
    option = {"markexpr": _APPROVED, "collectonly": False, "test_run_context": "auto", "override_ini": None}
    paths = {"inipath": _ROOT / "pyproject.toml", "rootpath": _ROOT}
    for name, value in changes.items():
        (paths if name in paths else option)[name] = value
    return SimpleNamespace(option=SimpleNamespace(**option), **paths)


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (_config(), ("active", "default_selection")),
        (_config(markexpr="e2e"), ("passive", "non_default_selection")),
        (_config(markexpr=""), ("passive", "non_default_selection")),
        (_config(markexpr=_APPROVED + " and not slow"), ("passive", "non_default_selection")),
        (_config(markexpr="e2e", override_ini=["addopts=-m e2e"]), ("passive", "overridden_addopts")),
        (_config(override_ini=["addopts=-m e2e"]), ("passive", "overridden_addopts")),
        (_config(override_ini=["log_level=INFO"]), ("active", "default_selection")),
        (_config(inipath=_ROOT / "tests" / "pytest.ini"), ("passive", "foreign_configuration")),
        (_config(inipath=None), ("passive", "foreign_configuration")),
        (_config(rootpath=_ROOT / "tests"), ("passive", "foreign_configuration")),
        (_config(collectonly=True), ("passive", "collection_only")),
        (_config(test_run_context="passive"), ("passive", "requested")),
    ],
)
def test_the_classifier_never_compares_a_session_with_its_own_configuration(config: SimpleNamespace, expected: tuple[str, str]) -> None:
    assert run_context.classify(config) == expected


@_windows
def test_an_active_interpreter_refuses_a_later_passive_session(request: pytest.FixtureRequest) -> None:
    context = _context(request)
    assert context.mode == "active" and run_context_windows.owner() is not None
    before = run_context._sessions_started  # noqa: SLF001
    with pytest.raises(pytest.UsageError, match="separate interpreter"):
        run_context.start_run(_config(markexpr="e2e"))
    assert run_context._sessions_started == before  # noqa: SLF001 - refused before anything was recorded


# --- A2: a failed native query is UNKNOWN, never "no parent"; a name collision changes nothing.


class _Faulty:
    """The real kernel32 binding with one or more calls replaced."""

    def __init__(self, real: object, **replaced: object) -> None:
        self._real, self._replaced = real, replaced

    def __getattr__(self, name: str) -> object:
        return self._replaced[name] if name in self._replaced else getattr(self._real, name)


def _fail(code: int, result: int = 0):  # noqa: ANN202
    def call(*_arguments: object) -> int:
        ctypes.set_last_error(code)
        return result

    return call


def _inject(monkeypatch: pytest.MonkeyPatch, **replaced: object) -> None:
    monkeypatch.setattr(run_context_windows, "_api", _Faulty(run_context_windows._kernel32(), **replaced))  # noqa: SLF001


def _parent_status() -> dict[str, object]:
    return run_context._discover_parent_run("20000101T000000-1-000000")  # noqa: SLF001


@_windows
def test_real_ancestry_lists_only_running_processes_created_before_their_child() -> None:
    chain, stopped = run_context_windows.ancestors()
    assert chain, stopped
    younger = run_context_windows.current_identity()
    for ancestor in chain:
        assert ancestor.live is True and ancestor.creation_time is not None and ancestor.error is None
        assert ancestor.creation_time <= younger.creation_time
        younger = ancestor
    assert stopped in {"root_reached", "ancestor_exited", "access_denied"}, stopped


@_windows
@pytest.mark.parametrize(
    ("replaced", "stopped"),
    [
        ({"CreateToolhelp32Snapshot": _fail(8, ctypes.c_void_p(-1).value)}, "snapshot_failed"),
        ({"Process32FirstW": _fail(5)}, "snapshot_incomplete"),
        ({"Process32NextW": _fail(5)}, "snapshot_incomplete"),
        ({"OpenProcess": _fail(5)}, "access_denied"),
        ({"OpenProcess": _fail(31)}, "identity_failed"),
        ({"WaitForSingleObject": _fail(31, 0xFFFFFFFF)}, "identity_failed"),
        ({"WaitForSingleObject": _fail(87, 0xFFFFFFFF)}, "identity_failed"),
        ({"WaitForSingleObject": lambda _handle, _timeout: 0x80}, "identity_failed"),
    ],
    ids=["snapshot", "first-entry", "iteration", "open-denied", "open-error", "liveness", "liveness-87", "liveness-odd-answer"],
)
def test_a_failed_native_query_makes_the_parent_unknown(monkeypatch: pytest.MonkeyPatch, replaced: dict[str, object], stopped: str) -> None:
    _inject(monkeypatch, **replaced)
    assert run_context_windows.ancestors() == ([], stopped)
    assert _parent_status() == {"status": "UNKNOWN", "reason": stopped, "method": "validated_process_ancestry"}


@_windows
def test_a_listing_cut_short_after_this_process_was_listed_is_still_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """The partial list holds this process and its parent, so only the error code shows it is partial."""
    real = run_context_windows._kernel32()  # noqa: SLF001
    listed_own = []

    def next_entry(snapshot: object, entry: object) -> int:
        if listed_own:
            ctypes.set_last_error(5)
            return 0
        more = real.Process32NextW(snapshot, entry)
        if more and entry._obj.th32ProcessID == os.getpid():  # noqa: SLF001 - the entry behind ctypes.byref
            listed_own.append(True)
        return more

    _inject(monkeypatch, Process32NextW=next_entry)
    assert run_context_windows.ancestors() == ([], "snapshot_incomplete")
    assert listed_own == [True]
    assert _parent_status()["status"] == "UNKNOWN"


@_windows
@pytest.mark.parametrize("code", [31, 87])
def test_a_failed_creation_time_read_is_not_taken_for_an_exited_parent(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    """The handle opened, so even error 87 from the query is a failed query, not a vanished process."""
    real = run_context_windows._kernel32()  # noqa: SLF001
    own = real.GetCurrentProcess()

    def times(handle: object, *rest: object) -> int:
        if handle == own:
            return real.GetProcessTimes(handle, *rest)
        ctypes.set_last_error(code)
        return 0

    _inject(monkeypatch, GetProcessTimes=times)
    assert run_context_windows.ancestors() == ([], "identity_failed")
    assert _parent_status()["status"] == "UNKNOWN"


@_windows
@pytest.mark.parametrize("how", ["open_reports_no_such_process", "wait_reports_terminated"])
def test_an_exited_ancestor_ends_the_chain_without_proving_absence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, how: str) -> None:
    # An empty registry of its own: the machine's real registry may be beyond its ceiling, which is UNKNOWN on its own account.
    monkeypatch.setattr(run_context_records, "registry_root", lambda: tmp_path)
    if how == "open_reports_no_such_process":
        _inject(monkeypatch, OpenProcess=_fail(87))
    else:
        _inject(monkeypatch, WaitForSingleObject=lambda _handle, _timeout: 0)
    assert run_context_windows.ancestors() == ([], "ancestor_exited")
    assert _parent_status() == {"status": "not_found", "reason": "ancestor_exited", "method": "validated_process_ancestry"}


@_windows
def test_a_refused_wait_right_leaves_the_live_state_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    real = run_context_windows._kernel32()  # noqa: SLF001

    def open_process(access: int, inherit: int, pid: int) -> object:
        if access & 0x00100000:
            ctypes.set_last_error(5)
            return 0
        return real.OpenProcess(access, inherit, pid)

    _inject(monkeypatch, OpenProcess=open_process)
    parent = run_context_windows.process_identity(os.getppid())
    assert parent.opened is True and parent.creation_time is not None and parent.live is None and parent.error == 5
    assert run_context_windows.ancestors() == ([], "access_denied")
    assert _parent_status()["status"] == "UNKNOWN"


@_windows
def test_live_state_does_not_depend_on_the_exit_code() -> None:
    """A process that exited with 259, the 'still active' number, is reported as exited."""
    exited = subprocess.Popen([sys.executable, "-c", "import os; os._exit(259)"])
    running = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    try:
        assert exited.wait(timeout=60) == 259
        # Popen keeps its own handle, so the PID cannot be reused while these are read.
        gone = run_context_windows.process_identity(exited.pid)
        alive = run_context_windows.process_identity(running.pid)
        assert (gone.opened, gone.live, gone.error) == (True, False, None) and gone.creation_time is not None
        assert (alive.opened, alive.live, alive.error) == (True, True, None) and alive.creation_time is not None
    finally:
        running.kill()
        running.wait(timeout=60)
    assert run_context_windows.process_identity(running.pid).live is False


_COLLISION_SCRIPT = """
import ctypes, json, sys
from ctypes import wintypes
from tools.testing import run_context_windows as native

run_id = sys.argv[1]
api = native._kernel32()
existing = api.CreateJobObjectW(None, "optimus-test-run-" + run_id)
owner = native.enroll(run_id)
member = wintypes.BOOL()
asked = api.IsProcessInJob(api.GetCurrentProcess(), existing, ctypes.byref(member))
extended = native._structures().ExtendedLimit
limits, returned = extended(), wintypes.DWORD()
read = api.QueryInformationJobObject(existing, 9, ctypes.byref(limits), ctypes.sizeof(limits), ctypes.byref(returned))
print(json.dumps({
    "existing_created": bool(existing), "valid": owner.valid, "handle": owner.handle, "facts": owner.facts,
    "membership_read": bool(asked), "member_of_existing": bool(member.value),
    "limits_read": bool(read), "existing_limit_flags": int(limits.Basic.LimitFlags),
    "second_call_same_owner": native.enroll(run_id) is owner,
}))
"""


@_windows
def test_a_job_name_that_already_exists_is_rejected_without_changing_that_job(tmp_path: Path) -> None:
    script = tmp_path / "collision.py"
    script.write_text(_COLLISION_SCRIPT, encoding="utf-8")
    run_id = f"20000101T000000-{os.getpid()}-{secrets.token_hex(3)}"
    completed = subprocess.run(
        [sys.executable, str(script), run_id],
        cwd=_ROOT,
        env={**os.environ, "PYTHONPATH": str(_ROOT)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    seen = json.loads(completed.stdout)
    assert seen["existing_created"] is True
    assert (seen["valid"], seen["handle"]) == (False, None)
    assert seen["facts"] == {"enrolled": False, "name_already_existed": True, "created": False, "create_error": 183}
    assert seen["membership_read"] is True and seen["member_of_existing"] is False
    assert seen["limits_read"] is True and seen["existing_limit_flags"] == 0
    assert seen["second_call_same_owner"] is True


def test_a_failed_enrolment_is_never_summarised_as_a_job(request: pytest.FixtureRequest) -> None:
    real = _context(request)
    failed = run_context.RunContext(
        run_id=real.run_id,
        mode="active",
        reason="default_selection",
        record_dir=real.record_dir,
        started_utc=real.started_utc,
        worktree=real.worktree,
        parent_run={"status": "UNKNOWN", "reason": "snapshot_failed"},
        native={"supported": True, "attempted": True, "valid": False, "enrolled": False, "name_already_existed": True},
    )
    line = run_context.summary_line(failed, None)
    assert "native=INVALID" in line and "job=" not in line and "processes=" not in line
    assert "parent=UNKNOWN" in line


# --- A3: the writer, the reader and the summary enforce one bounded, typed field table.


def _valid(request: pytest.FixtureRequest) -> dict[str, object]:
    record = run_context_records.read_record(_context(request).record_dir / "run.json")
    assert record is not None
    record.pop("schema")
    return record


def _sensitive(kind: str) -> str:
    # Built at run time so that no secret-shaped literal sits in this file.
    return {"assignment": "token" + "=" + "hunter2" * 2, "labelled": "password" + ": " + "hunter2" * 2}[kind]


_BREAKERS = {
    "extra-top-level-field": lambda record: record.update(note="anything"),
    "extra-nested-field": lambda record: record["root"].update(command_line="python -m pytest"),
    "extra-deep-field": lambda record: record["native"].update(detail={"argv": ["x"]}),
    "schema-supplied": lambda record: record.update(schema="test-run-context-v1"),
    "schema-replaced": lambda record: record.update(schema="something-else"),
    "run-id-control-characters": lambda record: record.update(run_id="20000101T000000-1-00000\x1b"),
    "run-id-free-text": lambda record: record.update(run_id="run with spaces"),
    "run-id-names-another-process": lambda record: record.update(run_id="20000101T000000-1-000000"),
    "parent-run-id-free-text": lambda record: record.update(parent_run={"status": "parent", "run_id": "x\ny"}),
    "branch-control-characters": lambda record: record.update(branch="agent/a/b\x00c"),
    "branch-sensitive": lambda record: record.update(branch=_sensitive("assignment")),
    "worktree-sensitive": lambda record: record.update(worktree="C:\\w\\" + _sensitive("labelled")),
    "worktree-control-characters": lambda record: record.update(worktree="C:\\w\nrun=forged"),
    "image-path": lambda record: record["root"].update(image="C:\\Users\\someone\\python.exe"),
    "number-as-text": lambda record: record["root"].update(pid="1234"),
    "flag-as-number": lambda record: record["native"].update(supported=1),
    "list-for-a-table": lambda record: record.update(native=["enrolled"]),
    "unknown-mode": lambda record: record.update(mode="observer"),
    "root-missing": lambda record: record.pop("root"),
    "root-without-pid": lambda record: record["root"].pop("pid"),
    "root-without-creation-time": lambda record: record["root"].pop("creation_time"),
    "member-without-creation-time": lambda record: record.update(members={"ok": True, "complete": True, "identities": [{"pid": 1}]}),
    "parent-run-without-status": lambda record: record.update(parent_run={}),
}


@pytest.mark.parametrize("name", sorted(_BREAKERS))
def test_the_writer_refuses_a_record_outside_the_field_table(request: pytest.FixtureRequest, tmp_path: Path, name: str) -> None:
    record = _valid(request)
    run_context_records.write_record(tmp_path / "control.json", record)
    assert run_context_records.read_record(tmp_path / "control.json") is not None
    _BREAKERS[name](record)
    with pytest.raises(ValueError, match=run_context_records.REJECTED) as refusal:
        run_context_records.write_record(tmp_path / "refused.json", record)
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["control.json"]
    assert "hunter2" not in str(refusal.value) and "forged" not in str(refusal.value)


@pytest.mark.parametrize("name", sorted(set(_BREAKERS) - {"schema-supplied", "branch-sensitive", "worktree-sensitive"}))
def test_the_reader_refuses_a_stored_record_outside_the_field_table(request: pytest.FixtureRequest, tmp_path: Path, name: str) -> None:
    record = _valid(request)
    _BREAKERS[name](record)
    stored = tmp_path / "stored.json"
    stored.write_text(json.dumps({"schema": run_context_records.SCHEMA, **record}), encoding="utf-8")
    assert run_context_records.read_record(stored) is None


def test_an_incomplete_registry_identity_is_refused_and_cannot_abort_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """A well-formed entry, filed under its own run ID, whose root has no process ID."""
    run_id = f"20000101T000000-123-{secrets.token_hex(3)}"
    incomplete = {
        "schema": run_context_records.SCHEMA,
        "checkpoint": "start",
        "run_id": run_id,
        "mode": "active",
        "reason": "default_selection",
        "root": {"creation_time": 1},
    }
    assert run_context_records.violation(incomplete) == "record.root.pid"
    assert run_context_records.violation({**incomplete, "root": {"pid": 123, "creation_time": None}}) is None
    planted = run_context_records.registry_root() / f"{run_id}.json"
    try:
        planted.write_text(json.dumps(incomplete), encoding="utf-8")
        assert run_context_records.read_record(planted) is None
        assert run_id not in [entry["run_id"] for entry in run_context_records.registry_entries("none")[0]]
        first = _parent_status() if sys.platform == "win32" else {"status": "unsupported"}
    finally:
        planted.unlink(missing_ok=True)
    assert first["status"] in {"parent", "none", "not_found", "UNKNOWN", "unsupported"}

    # Even if such entries reached discovery, none names an ancestor and none raises.
    unusable = [
        {"mode": "active", "run_id": run_id, "root": {"creation_time": 1}},
        {"mode": "active", "run_id": run_id, "root": {"pid": os.getppid()}},
        {"mode": "active", "run_id": run_id, "root": {"pid": True, "creation_time": 1}},
        {"mode": "active", "run_id": run_id, "root": "text"},
        {"mode": "active", "run_id": run_id},
        {"mode": "active", "root": {"pid": 1, "creation_time": 1}},
        {},
    ]
    monkeypatch.setattr(run_context_records, "registry_entries", lambda _exclude: (unusable, "ok"))
    second = _parent_status() if sys.platform == "win32" else {"status": "unsupported"}
    assert second["status"] in {"none", "not_found", "UNKNOWN", "unsupported"} and second.get("run_id") != run_id


# --- A4: the child tripwire used at the two rebuilt-environment launch sites is itself sensitive.

_TRIPWIRE_PROGRAM = """
import sys
from optimus.acp import trusted_paths
try:
    trusted_paths.resolve_trusted_operator_roots(platform_name=PLATFORM_LITERAL)
    print("RESOLVED")
except BaseException as error:
    print("REFUSED=" + type(error).__name__)
"""


def _tripwire_child(tmp_path: Path, program: str, *, hooked: bool = False) -> tuple[str, Path]:
    """Launch a script file the way the product sites do: this interpreter, a rebuilt PYTHONPATH.

    `hooked` loads the tripwire through the start-up hook instead of a prelude line in the program.
    """
    script, record = tmp_path / "child.py", tmp_path / "tripwire.jsonl"
    script.write_text(program, encoding="utf-8")
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_ROOT / "src"), str(_ROOT)])}
    if hooked:
        environment = child_tripwire.hooked_environment({**os.environ, "PYTHONPATH": str(_ROOT / "src")}, record)
    else:
        environment = child_tripwire.environment(environment, record)
    completed = subprocess.run(
        [sys.executable, str(script)],
        cwd=_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return completed.stdout + completed.stderr, record


@pytest.mark.skipif(getattr(sys, "_main5_guard_activated", False), reason="the MAIN-5 guard owns the child's adapter there")
@pytest.mark.parametrize("loaded_by", ["prelude", "start_up_hook"])
@pytest.mark.parametrize(
    "platform_name",
    [
        "win32",
        pytest.param("linux", marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux real POSIX home adapter")),
    ],
)
def test_the_child_tripwire_records_and_refuses_a_real_adapter_request(tmp_path: Path, loaded_by: str, platform_name: str) -> None:
    program = _TRIPWIRE_PROGRAM.replace("PLATFORM_LITERAL", repr(platform_name))
    if loaded_by == "prelude":
        output, record = _tripwire_child(tmp_path, child_tripwire.PRELUDE + program)
    else:
        output, record = _tripwire_child(tmp_path, program, hooked=True)
    assert "REFUSED=RuntimeError" in output and "RESOLVED" not in output, output
    assert child_tripwire.observed(record) == {
        "loaded": 1,
        "loaded_after_product_import": 0,
        "trusted_paths_imported": True,
        "real_adapter_calls": 1,
        "keyring_fail_selected": 1,
    }
    with pytest.raises(AssertionError, match="asked for a real operator-root adapter"):
        child_tripwire.assert_no_real_adapter_access(record)


@pytest.mark.skipif(getattr(sys, "_main5_guard_activated", False), reason="the MAIN-5 guard owns the child's adapter there")
def test_a_tripwire_that_is_missing_or_late_never_counts_as_a_clean_child(tmp_path: Path) -> None:
    with pytest.raises(AssertionError, match="tripwire did not load first"):
        child_tripwire.assert_no_real_adapter_access(tmp_path / "never-written.jsonl")
    late = "from optimus.acp import trusted_paths\n" + child_tripwire.PRELUDE + "print('RAN')\n"
    output, record = _tripwire_child(tmp_path, late)
    assert "RAN" in output, output
    assert child_tripwire.observed(record)["loaded_after_product_import"] == 1
    with pytest.raises(AssertionError, match="tripwire did not load first"):
        child_tripwire.assert_no_real_adapter_access(record)
    unconfigured = subprocess.run(
        [sys.executable, "-c", child_tripwire.PRELUDE + "print('RAN')"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=child_keyring.environment({name: value for name, value in os.environ.items() if name != child_tripwire.FILE_VARIABLE}),
    )
    assert unconfigured.returncode != 0 and "RAN" not in unconfigured.stdout
    assert "TEST_CHILD_TRIPWIRE_NOT_CONFIGURED" in unconfigured.stderr


def test_checkout_text_that_is_not_fit_to_persist_is_withheld_by_name(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    real = _context(request)
    odd = run_context.RunContext(
        run_id=real.run_id,
        mode=real.mode,
        reason=real.reason,
        record_dir=tmp_path,
        started_utc=real.started_utc,
        worktree="C:\\w\\" + _sensitive("labelled"),
        branch="agent/" + _sensitive("assignment") + "/x",
        head="not-a-commit",
        declared_agent=_sensitive("assignment"),
        root=real.root,
        parent_run=real.parent_run,
        native=real.native,
        guard_mode=real.guard_mode,
    )
    payload = run_context._payload(odd, checkpoint="start")  # noqa: SLF001
    assert [payload[name] for name in ("worktree", "branch", "head", "declared_agent")] == [None] * 4
    assert payload["withheld"] == ["branch", "declared_agent", "head", "worktree"]
    run_context_records.write_record(tmp_path / "run.json", payload)
    text = (tmp_path / "run.json").read_text(encoding="utf-8")
    assert "hunter2" not in text and "not-a-commit" not in text
    assert "hunter2" not in run_context.summary_line(odd, None)


def test_a_forged_registry_entry_never_reaches_a_record_or_the_terminal(request: pytest.FixtureRequest) -> None:
    """Two planted entries claim this process as their root: one malformed, one filed under another name."""
    context = _context(request)
    own = run_context_records.read_record(run_context_records.registry_root() / f"{context.run_id}.json")
    assert own is not None
    registry = run_context_records.registry_root()
    marker = secrets.token_hex(4)
    malformed = {**own, "run_id": f"forged-{marker} token=hunter2hunter2\x1b[31m parent=forged"}
    misfiled = {**own, "run_id": f"20000101T000000-{os.getpid()}-{marker[:6]}"}
    planted = [registry / f"zzz-{marker}-malformed.json", registry / f"zzz-{marker}-misfiled.json"]
    try:
        planted[0].write_text(json.dumps(malformed), encoding="utf-8")
        planted[1].write_text(json.dumps(misfiled), encoding="utf-8")
        accepted = [entry["run_id"] for entry in run_context_records.registry_entries("none")[0]]
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "tests/unit/tools/test_run_context.py::test_probe_noop"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    finally:
        for path in planted:
            path.unlink(missing_ok=True)
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    assert malformed["run_id"] not in accepted and misfiled["run_id"] not in accepted and context.run_id in accepted
    assert "hunter2" not in output and "forged" not in output and misfiled["run_id"] not in output
    child_run = output.split("run=", 1)[1].split(" ", 1)[0]
    child = run_context_records.read_record(_ROOT / "tmp" / "test-runs" / child_run / "run.json")
    assert child is not None
    if sys.platform == "win32":
        assert child["parent_run"] == {"status": "parent", "run_id": context.run_id, "method": "validated_process_ancestry"}
        assert f"parent={context.run_id}" in output


# --- #477: a reader holding a record open does not cost the write ---------------------------------------------------


def _start_payload(request: pytest.FixtureRequest, tmp_path: Path) -> dict[str, object]:
    real = _context(request)
    copy = run_context.RunContext(
        run_id=real.run_id,
        mode=real.mode,
        reason=real.reason,
        record_dir=tmp_path,
        started_utc=real.started_utc,
        worktree=real.worktree,
        branch=real.branch,
        head=real.head,
        declared_agent=real.declared_agent,
        root=real.root,
        parent_run=real.parent_run,
        native=real.native,
        guard_mode=real.guard_mode,
    )
    return run_context._payload(copy, checkpoint="start")  # noqa: SLF001


def test_a_refused_replace_is_retried_within_its_bound(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload, real_replace, attempts, waits = _start_payload(request, tmp_path), os.replace, [], []

    def refused(times: int):
        def replace(source: object, target: object) -> None:
            attempts.append(target)
            if len(attempts) <= times:
                raise PermissionError(13, "Access is denied")
            real_replace(source, target)  # type: ignore[arg-type]

        return replace

    monkeypatch.setattr(run_context_records.time, "sleep", waits.append)
    monkeypatch.setattr(run_context_records.os, "replace", refused(2))
    run_context_records.write_record(tmp_path / "run.json", payload)
    assert len(attempts) == 3 and waits == [0.05, 0.2]
    assert run_context_records.read_record(tmp_path / "run.json") == {"schema": run_context_records.SCHEMA, **payload}

    attempts.clear()
    monkeypatch.setattr(run_context_records.os, "replace", refused(3))
    with pytest.raises(PermissionError):  # bounded: the third refusal is the caller's, which records it as INVALID
        run_context_records.write_record(tmp_path / "other.json", payload)
    assert len(attempts) == 3


@_windows
def test_a_record_a_reader_holds_open_is_still_replaced(request: pytest.FixtureRequest, tmp_path: Path) -> None:
    """The real Windows refusal: a record open for reading cannot be replaced (WinError 5) until the reader closes it."""
    payload, target = _start_payload(request, tmp_path), tmp_path / "run.json"
    run_context_records.write_record(target, payload)
    held = target.open(encoding="utf-8")
    try:
        with pytest.raises(PermissionError):
            os.replace(_write(tmp_path / "probe.tmp"), target)  # the refusal this test is about, shown first
        threading.Timer(0.1, held.close).start()
        run_context_records.write_record(target, {**payload, "session_index": 2})
    finally:
        held.close()
    assert run_context_records.read_record(target) == {"schema": run_context_records.SCHEMA, **payload, "session_index": 2}


def _write(path: Path) -> Path:
    path.write_text("{}", encoding="utf-8")
    return path
