"""Plan 12.3 Design 8: a TEST command runs contained, with a deadline and the turn's cancellation, and its
stop is bounded. Real child processes: a timeout and a cancellation leave no surviving descendants."""

from __future__ import annotations

import json
import os
import sys
import threading
import time

import pytest

from optimus.runtime import process_tree
from optimus.runtime.process_tree import CommandStopped, run_bounded
from tests.support.concurrency import DescendantRecorder, announce_pid_code, assert_descendants_killed
from tests.support.fault_injection import descendant_tree


def _never() -> bool:
    return False


def test_a_command_that_exits_returns_its_output_even_when_it_fills_the_pipe():
    code = "import sys; sys.stdout.write('x' * 1_000_000); sys.exit(3)"
    result = run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=_never)
    assert (result.returncode, len(result.stdout)) == (3, 1_000_000)


def test_a_hung_command_and_its_descendants_are_stopped_at_the_deadline(tmp_path):
    code, roles = descendant_tree(tmp_path, "middle-exited")
    with DescendantRecorder(tmp_path, roles) as recorder:
        started = time.monotonic()
        with pytest.raises(CommandStopped) as stopped:
            run_bounded([sys.executable, "-c", code], deadline=started + 3, cancelled=_never)
        assert stopped.value.outcome == "timed_out"
        assert str(stopped.value) == "timed out after 3 s"
        assert_descendants_killed(recorder, roles, deadline=time.monotonic() + 5.0, what="a timed-out TEST")
    assert time.monotonic() - started < 3 + process_tree._CLEANUP_SECONDS


def test_a_cancelled_command_and_its_descendants_are_stopped(tmp_path):
    code, roles = descendant_tree(tmp_path, "parent-alive")
    cancel = threading.Event()
    with DescendantRecorder(tmp_path, roles) as recorder:
        threading.Thread(target=lambda: (recorder.wait_for(roles, timeout=30), cancel.set()), daemon=True).start()
        with pytest.raises(CommandStopped) as stopped:
            run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=cancel.is_set)
        assert stopped.value.outcome == "cancelled"
        assert_descendants_killed(recorder, roles, deadline=time.monotonic() + 5.0, what="a cancelled TEST")


def test_a_stop_that_cannot_be_confirmed_is_reported_within_the_bound(monkeypatch):
    monkeypatch.setattr(process_tree, "_CLEANUP_SECONDS", 1.0)
    real_kill = process_tree.kill_tree
    survivors = []
    monkeypatch.setattr(process_tree, "kill_tree", survivors.append)  # the kill silently does nothing
    started = time.monotonic()
    with pytest.raises(CommandStopped) as stopped:
        run_bounded([sys.executable, "-c", "import time; time.sleep(60)"], deadline=started + 1, cancelled=_never)
    try:
        assert stopped.value.outcome == "stop_unconfirmed"
        assert time.monotonic() - started < 1 + 1.0 + 1.0
    finally:
        for process in survivors:
            real_kill(process)
            process.wait(10)


def test_a_command_that_cannot_be_contained_is_refused(monkeypatch, tmp_path):
    marker = tmp_path / "ran"

    def refuse(args, **kwargs):
        raise process_tree.ContainmentError("injected: the job refused the process")

    monkeypatch.setattr(process_tree, "popen", refuse)
    with pytest.raises(CommandStopped) as stopped:
        run_bounded([sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"], deadline=time.monotonic() + 60, cancelled=_never)
    assert stopped.value.outcome == "containment_failed"
    assert not marker.exists()


@pytest.mark.parametrize(("left", "stop", "outcome"), [(60, True, "cancelled"), (-1, False, "timed_out")])
def test_a_command_already_stopped_is_never_launched(monkeypatch, left, stop, outcome):
    monkeypatch.setattr(process_tree, "popen", lambda *_args, **_kwargs: pytest.fail("launched"))
    with pytest.raises(CommandStopped, match="before it started") as stopped:
        run_bounded([sys.executable, "-c", "pass"], deadline=time.monotonic() + left, cancelled=lambda: stop)
    assert stopped.value.outcome == outcome


def test_a_deadline_that_passes_while_the_cancellation_is_read_is_seen(monkeypatch):
    monkeypatch.setattr(process_tree, "popen", lambda *_args, **_kwargs: pytest.fail("launched"))
    with pytest.raises(CommandStopped, match="timed out before it started"):
        run_bounded([sys.executable, "-c", "pass"], deadline=time.monotonic() + 0.05, cancelled=lambda: time.sleep(0.2) is not None)


@pytest.mark.parametrize("then", ["; import time; time.sleep(60)", ""])
def test_a_command_that_fills_its_output_file_is_stopped(tmp_path, monkeypatch, then):
    monkeypatch.setattr(process_tree, "MAX_OUTPUT_FILE_BYTES", 1000)
    monkeypatch.setattr(process_tree, "_POLL_SECONDS", 0.2 if then else 40)  # the second one ends before any poll
    code = f"print('x' * 2000, flush=True){then}"
    with open(tmp_path / "log", "xb") as log, pytest.raises(CommandStopped) as stopped:
        run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 50, cancelled=_never, output=log)
    assert stopped.value.outcome == "output_limit"


def test_what_is_written_while_the_tree_is_ended_counts_too(tmp_path, monkeypatch):
    monkeypatch.setattr(process_tree, "MAX_OUTPUT_FILE_BYTES", 1000)
    real_kill = process_tree.kill_tree
    with open(tmp_path / "log", "xb") as log, pytest.raises(CommandStopped) as stopped:

        def kill(process):  # stands for a helper that still writes when the root has ended
            log.write(b"x" * 2000)
            log.flush()
            real_kill(process)

        monkeypatch.setattr(process_tree, "kill_tree", kill)
        run_bounded([sys.executable, "-c", "pass"], deadline=time.monotonic() + 50, cancelled=_never, output=log, end_tree=True)
    assert stopped.value.outcome == "output_limit"


def test_output_can_go_to_a_file_and_not_to_memory(tmp_path):
    code = "import sys; print('out', flush=True); print('err', file=sys.stderr)"
    with open(tmp_path / "log", "xb") as log:
        result = run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=_never, output=log)
    assert (result.returncode, result.stdout, result.stderr) == (0, None, None)
    assert (tmp_path / "log").read_text().split() == ["out", "err"]


def test_a_descendant_that_outlives_its_root_makes_the_stop_unconfirmed(monkeypatch):
    """Codex Checkpoint B, 2: the root exits and its pipes close while a descendant that redirected them runs on."""
    monkeypatch.setattr(process_tree, "_CLEANUP_SECONDS", 3.0)
    real_kill = process_tree.kill_tree
    survivors: list = []
    monkeypatch.setattr(process_tree, "kill_tree", survivors.append)  # injected: the kill does nothing
    code = (
        "import subprocess, sys, time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "time.sleep(2)"
    )
    started = time.monotonic()
    with pytest.raises(CommandStopped) as stopped:
        run_bounded([sys.executable, "-c", code], deadline=started + 1, cancelled=_never)
    try:
        assert stopped.value.outcome == "stop_unconfirmed"
        assert time.monotonic() - started < 1 + 3.0 + 1.0
    finally:
        for process in survivors:
            real_kill(process)


def test_a_missing_executable_is_an_ordinary_launch_failure_not_a_containment_failure():
    # #700: a typed stop the runner can settle, "not_started", never "containment_failed"; the OSError is kept as its cause
    with pytest.raises(CommandStopped) as raised:
        run_bounded(["optimus-no-such-test-runner-12-3"], deadline=time.monotonic() + 60, cancelled=_never)
    assert raised.value.outcome == "not_started"
    assert isinstance(raised.value.__cause__, OSError) and not isinstance(raised.value.__cause__, process_tree.ContainmentError)


@pytest.mark.skipif(sys.platform != "win32", reason="job containment is the Windows path")
def test_a_containment_failure_after_the_child_started_never_claims_it_did_not_run(monkeypatch):
    """Codex Checkpoint B, 1: a resume can let the child run before setup fails; it is stopped, not "not run"."""
    real_resume = process_tree._resume

    def resume_then_fail(pid):
        real_resume(pid)
        raise OSError("injected: setup failed after the child ran")

    monkeypatch.setattr(process_tree, "_resume", resume_then_fail)
    with pytest.raises(CommandStopped) as stopped:
        run_bounded([sys.executable, "-c", "import time; time.sleep(30)"], deadline=time.monotonic() + 60, cancelled=_never)
    assert stopped.value.outcome == "containment_failed"
    assert "after the command started" in str(stopped.value)


@pytest.mark.skipif(sys.platform != "win32", reason="job containment is the Windows path")
def test_a_containment_cleanup_that_fails_is_an_unconfirmed_stop(monkeypatch):
    def fail_resume(_pid):
        raise OSError("injected: resume failed")

    def fail_terminate(_job):
        raise OSError("injected: terminate failed")

    monkeypatch.setattr(process_tree, "_resume", fail_resume)
    monkeypatch.setattr(process_tree, "_terminate_job", fail_terminate)
    with pytest.raises(CommandStopped) as stopped:
        run_bounded([sys.executable, "-c", "pass"], deadline=time.monotonic() + 60, cancelled=_never)
    assert stopped.value.outcome == "stop_unconfirmed"


def test_a_cancellation_that_arrives_as_the_root_exits_still_stops_its_descendants(tmp_path):
    """Codex Checkpoint B re-review: the cancel lands during communicate(), the root exits and closes its pipes,
    and a descendant that redirected them runs on. The tree is still stopped, and the TEST reports a cancellation."""
    marker = tmp_path / "root-exited"
    grandchild = announce_pid_code(tmp_path, "grandchild") + "; import time; time.sleep(60)"
    code = (
        "import pathlib, subprocess, sys, time; "
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}], "
        "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
        "time.sleep(1); "
        f"pathlib.Path({str(marker)!r}).touch()"
    )
    with DescendantRecorder(tmp_path, ("grandchild",)) as recorder:
        with pytest.raises(CommandStopped) as stopped:
            run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=marker.exists)
        assert stopped.value.outcome == "cancelled"
        assert_descendants_killed(recorder, ("grandchild",), deadline=time.monotonic() + 5.0, what="a TEST cancelled as its root exited")


def test_output_that_is_not_valid_text_does_not_fail_the_run():
    # Codex Bundle J r1 M5: strict decoding raised UnicodeDecodeError out of the replay; 0x81 is undefined in cp1252 too
    code = "import sys; sys.stdout.buffer.write(bytes([0x81, 0xFF])); sys.stderr.buffer.write(bytes([0x81]))"
    result = run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=_never)
    assert result.returncode == 0 and isinstance(result.stdout, str)


def test_a_command_runs_in_the_folder_and_with_exactly_the_environment_it_is_given(tmp_path):
    code = "import json, os, sys; sys.stdout.write(json.dumps([os.getcwd(), dict(os.environ)]))"
    env = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if sys.platform == "win32" else {}
    result = run_bounded(
        [sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=_never, cwd=tmp_path, env={**env, "GIVEN": "yes"}
    )
    folder, seen = json.loads(result.stdout)
    assert os.path.samefile(folder, tmp_path)
    assert seen["GIVEN"] == "yes"
    assert "PATH" not in seen


def test_without_them_a_command_inherits_both_as_before(monkeypatch):
    monkeypatch.setenv("INHERITED", "yes")
    code = "import json, os, sys; sys.stdout.write(json.dumps([os.getcwd(), os.environ.get('INHERITED')]))"
    result = run_bounded([sys.executable, "-c", code], deadline=time.monotonic() + 60, cancelled=_never)
    folder, inherited = json.loads(result.stdout)
    assert (os.path.samefile(folder, os.getcwd()), inherited) == (True, "yes")
