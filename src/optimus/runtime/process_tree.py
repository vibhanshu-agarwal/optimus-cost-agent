"""Start a child process so that it and every descendant it ever creates can be killed together.

`taskkill /T` kills the tree it finds by walking parent pids at that moment. A descendant
created during the walk, or one whose parent has already exited, is not found: it survives and
keeps any inherited capture pipes open, so the caller blocks until it exits on its own (P11-FU-33
batch, 2026-10-02: a guarded full run's ledger showed a grandchild started 0.36 s into the kill).

Windows: the child is created suspended, assigned to a new job object and only then resumed, so
every descendant belongs to the job from its first instruction, and `kill_tree` terminates the
whole job in one call. Assigning after an unsuspended start would leave the same window open
whenever this process is descheduled between creating the child and assigning it. The job
neither kills on close nor allows breakaway: closing it leaves running processes alone, and a
descendant that asks to break away fails to start instead of escaping.

POSIX: the child leads a new session, and `kill_tree` signals its whole process group.

`popen` returns a plain `subprocess.Popen`, so callers keep their types; `kill_tree` refuses a
process this module did not start rather than falling back to a partial kill. A child that cannot be
contained raises `ContainmentError` and never runs on: there is no uncontained fallback.

`run_bounded` runs one command to completion, a deadline or a cancellation, with a bounded stop
(Plan 12.3, Design 8: the approved replay's TEST directives).

Moved here from `tools/process_tree.py` (Plan 12.3), which stays as an alias of this module for the
tools and the test harness.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Callable, Mapping, Sequence
from typing import IO, Any

_CREATE_SUSPENDED = 0x00000004
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_THREAD_SUSPEND_RESUME = 0x0002
_SNAPSHOT_THREADS = 0x00000004
_RESUME_FAILED = 0xFFFFFFFF
_JOB_BASIC_ACCOUNTING = 1  # JobObjectBasicAccountingInformation
_KILLED_EXIT_CODE = 1  # what `taskkill /F` reported, so callers see no change
_CLEANUP_SECONDS = 10.0  # the budget for reaping a root whose containment failed

_lock = threading.Lock()
_jobs: weakref.WeakKeyDictionary[subprocess.Popen[Any], int | None] = weakref.WeakKeyDictionary()
_api: Any = None
_entry: Any = None
_structures: Any = None
MAX_OUTPUT_FILE_BYTES = (
    64 * 1024 * 1024
)  # a command whose `output` file grows past this is stopped at the next poll, or refused if it has ended
_POLL_SECONDS = 0.2  # how quickly a cancellation is noticed while a command runs


class ContainmentError(OSError):
    """The child could not be contained. `may_have_run`: a resume had begun, so it may have run;
    `stopped`: its cleanup confirmed that the job was ended and the root reaped."""

    def __init__(self, message: str, *, may_have_run: bool = False) -> None:
        super().__init__(message)
        self.may_have_run = may_have_run
        self.stopped = True


class CommandStopped(RuntimeError):
    """A bounded command that did not finish on its own. `outcome` is timed_out, cancelled, not_started, output_limit,
    containment_failed or stop_unconfirmed, or files_left for one that did finish; the message is the user's text. `left_files`: something of it stays on disk."""

    def __init__(self, outcome: str, text: str, *, left_files: bool = False) -> None:
        self.outcome, self.left_files = outcome, left_files
        super().__init__(text)


def run_bounded(
    args: Sequence[str],
    *,
    deadline: float,
    cancelled: Callable[[], bool],
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    end_tree: bool = False,
    output: IO[bytes] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `args` contained until it exits, `deadline` (a `time.monotonic()` value) passes or `cancelled()`.

    Every wait uses the remaining time and the pipes are drained as it runs, so a full pipe cannot block.
    A stop kills the whole tree, then reaps the root and drains the pipes within `_CLEANUP_SECONDS`, so
    this returns within deadline + `_CLEANUP_SECONDS`. Raises `CommandStopped` for anything but an exit.
    `cwd` and `env` (the whole environment) default to this process's own. With `end_tree`, whatever the root left
    running when it exited is ended too, and an end that cannot be confirmed is a stop that is unconfirmed.
    With `output`, both streams go to that file, up to MAX_OUTPUT_FILE_BYTES, and none is held in memory.
    """
    if cancelled():  # what comes before this call, a guard or a copy, takes time too, and so may this look
        raise CommandStopped("cancelled", "cancelled before it started")
    allowed = max(0.0, deadline - time.monotonic())
    if not allowed:
        raise CommandStopped("timed_out", "timed out before it started")
    try:
        # errors="replace": output that is not valid text must not fail the run (#700); only the exit code is reported
        process = popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if output is None else output,
            stderr=subprocess.PIPE if output is None else subprocess.STDOUT,
            text=True,
            errors="replace",
            cwd=cwd,
            env=env,
        )
    except ContainmentError as error:
        if not error.stopped:
            raise CommandStopped("stop_unconfirmed", "containment failed and the command may still be running") from error
        if error.may_have_run:
            raise CommandStopped("containment_failed", "containment failed after the command started; it was stopped") from error
        raise CommandStopped("containment_failed", "containment failed, so the command was not run") from error
    except OSError as error:  # #700: Popen itself failed (no such program): no process exists, nothing ran
        raise CommandStopped("not_started", "could not be started, so it did not run") from error
    drained = overfull = False

    def filled() -> bool:
        return output is not None and os.fstat(output.fileno()).st_size > MAX_OUTPUT_FILE_BYTES

    finished: subprocess.CompletedProcess[str] | None = None
    while (remaining := deadline - time.monotonic()) > 0 and not cancelled():
        try:
            out, err = process.communicate(timeout=min(_POLL_SECONDS, remaining))
        except subprocess.TimeoutExpired:
            if overfull := filled():
                break
            continue
        overfull = filled()
        if not overfull and not cancelled():
            finished = subprocess.CompletedProcess(process.args, process.returncode, out, err)
            if not end_tree:
                return finished
        drained = True  # cancelled or overfull while the root exited: a descendant may still run, so stop the tree
        break
    cleanup_deadline = time.monotonic() + _CLEANUP_SECONDS
    try:
        kill_tree(process)
        if not drained:
            process.communicate(timeout=max(0.0, cleanup_deadline - time.monotonic()))
        # Pipes can close while a descendant that redirected them still runs: confirm the whole tree.
        while not _tree_stopped(process):
            if time.monotonic() >= cleanup_deadline:
                raise subprocess.TimeoutExpired(process.args, _CLEANUP_SECONDS)
            time.sleep(0.05)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise CommandStopped("stop_unconfirmed", "stop unconfirmed: the command may still be running") from error
    if finished is not None and not (overfull := filled()):  # what still ran may have written more
        return finished
    if overfull:
        raise CommandStopped("output_limit", f"wrote more than {MAX_OUTPUT_FILE_BYTES // 1024 // 1024} MiB of output")
    if remaining <= 0:
        raise CommandStopped("timed_out", f"timed out after {round(allowed)} s")
    raise CommandStopped("cancelled", "cancelled")


def popen(args: Sequence[str], **kwargs: Any) -> subprocess.Popen[Any]:
    """`subprocess.Popen(args, **kwargs)` whose whole process tree `kill_tree` can end."""
    if sys.platform != "win32":
        if kwargs.get("start_new_session") is False:
            raise ValueError("a process tree needs its own session; do not pass start_new_session=False")
        kwargs["start_new_session"] = True
        process = subprocess.Popen(list(args), **kwargs)
        with _lock:
            _jobs[process] = None
        return process
    kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_SUSPENDED
    process = subprocess.Popen(list(args), **kwargs)
    job: int | None = None
    resuming = False
    try:
        job = _new_job()
        _assign(job, process.pid)
        resuming = True  # a resume can succeed for one thread before it fails
        _resume(process.pid)
    except Exception as error:
        refused = ContainmentError(f"the child could not be contained: {error}", may_have_run=resuming)
        _abandon(process, job, refused)
        refused.stopped = not getattr(refused, "__notes__", None)  # _abandon notes every cleanup failure
        raise refused from error
    except BaseException as error:
        _abandon(process, job, error)
        raise
    with _lock:
        _jobs[process] = job
    weakref.finalize(process, _close_handle, job)
    return process


def kill_tree(process: subprocess.Popen[Any]) -> None:
    """Kill `process` and every descendant it created, including ones whose parents have exited."""
    with _lock:
        if process not in _jobs:
            raise ValueError("kill_tree() needs a process started by tools.process_tree.popen()")
        job = _jobs[process]
    if job is not None:
        _terminate_job(job)
        return
    if sys.platform != "win32":  # only a POSIX process has no job
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass  # every member of the group has already exited


class PipeCleanupError(RuntimeError):
    """The contained process or its capture readers could not be confirmed stopped."""


def join_pipe_readers(readers: Sequence[threading.Thread], *, deadline: float) -> bool:
    for reader in readers:
        reader.join(timeout=max(0.0, deadline - time.monotonic()))
    return not any(reader.is_alive() for reader in readers)


def stop_piped_process(
    process: subprocess.Popen[Any],
    readers: Sequence[threading.Thread] = (),
    *,
    deadline: float,
) -> None:
    """Stop a contained tree, reap its root and drain its readers within one cleanup budget."""
    failures = []
    try:
        kill_tree(process)
    except OSError:
        failures.append("process tree termination failed")
    try:
        process.wait(timeout=max(0.0, deadline - time.monotonic()))
    except OSError, subprocess.TimeoutExpired:
        failures.append("root process reap unconfirmed")
    if not join_pipe_readers(readers, deadline=deadline):
        failures.append("capture readers still running")
    if failures:
        raise PipeCleanupError(", ".join(failures))


def wait_for_empty(process: subprocess.Popen[Any], *, deadline: float) -> bool:
    """Wait for the tracked process tree, including children whose root already exited."""
    with _lock:
        if process not in _jobs or (sys.platform == "win32" and _jobs[process] is None):
            raise ValueError("process tree is not tracked")
    while True:
        process.poll()
        if _tree_stopped(process):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def _tree_stopped(process: subprocess.Popen[Any]) -> bool:
    """Whether no member of the job (Windows) or the process group (POSIX) that `popen` gave `process` still runs."""
    with _lock:
        job = _jobs.get(process)
    if job is not None:
        return _active_processes(job) == 0
    if sys.platform != "win32":
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return True
        return False
    return True


def _active_processes(job: int) -> int:
    import ctypes

    info = job_structures().BasicAccounting()
    if not kernel32().QueryInformationJobObject(job, _JOB_BASIC_ACCOUNTING, ctypes.byref(info), ctypes.sizeof(info), None):
        raise _win_error()
    return int(info.ActiveProcesses)


def _abandon(process: subprocess.Popen[Any], job: int | None, error: BaseException) -> None:
    """Undo a containment that failed part-way, then let the caller re-raise `error`.

    A resume can succeed for one thread before a later step fails, so the child may already
    have run and started descendants: the job is terminated, not just closed (closing leaves
    its processes running). The root is then killed and reaped within `_CLEANUP_SECONDS`.
    Each cleanup step runs even if an earlier one failed, and every failure is attached to
    `error` as a note, so the initiating error is kept and nothing is lost.
    """
    if job is not None:
        try:
            _terminate_job(job)
        except Exception as exc:  # noqa: BLE001 - recorded on the initiating error, never swallowed
            error.add_note(f"tools.process_tree cleanup: terminating the job failed: {exc!r}")
        try:
            _close_handle(job)
        except Exception as exc:  # noqa: BLE001 - recorded on the initiating error, never swallowed
            error.add_note(f"tools.process_tree cleanup: closing the job failed: {exc!r}")
    try:
        process.kill()
    except OSError as exc:
        error.add_note(f"tools.process_tree cleanup: killing root pid {process.pid} failed: {exc!r}")
    try:
        process.wait(timeout=_CLEANUP_SECONDS)
    except subprocess.TimeoutExpired:
        error.add_note(f"tools.process_tree cleanup: root pid {process.pid} not reaped within {_CLEANUP_SECONDS}s")


def _new_job() -> int:
    job = kernel32().CreateJobObjectW(None, None)
    if not job:
        raise _win_error()
    return job


def _terminate_job(job: int) -> None:
    if not kernel32().TerminateJobObject(job, _KILLED_EXIT_CODE):
        raise _win_error()


def _assign(job: int, pid: int) -> None:
    api = kernel32()
    handle = api.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
    if not handle:
        raise _win_error()
    try:
        if not api.AssignProcessToJobObject(job, handle):
            raise _win_error()
    finally:
        api.CloseHandle(handle)


def _resume(pid: int) -> None:
    """Resume the suspended child's thread. Subprocess closes the thread handle, so find it by id."""
    import ctypes

    api = kernel32()
    snapshot = api.CreateToolhelp32Snapshot(_SNAPSHOT_THREADS, 0)
    if snapshot in (None, ctypes.c_void_p(-1).value):
        raise _win_error()
    resumed = 0
    try:
        entry = _thread_entry()()
        entry.dwSize = ctypes.sizeof(entry)
        more = api.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = api.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if not thread:
                    raise _win_error()
                try:
                    if api.ResumeThread(thread) == _RESUME_FAILED:
                        raise _win_error()
                finally:
                    api.CloseHandle(thread)
                resumed += 1
            more = api.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        api.CloseHandle(snapshot)
    if not resumed:
        raise OSError(f"the suspended child {pid} has no thread to resume")


def _close_handle(handle: int) -> None:
    kernel32().CloseHandle(handle)


def _win_error() -> OSError:
    import ctypes

    if sys.platform != "win32":  # the Windows job path only; lets the POSIX type check skip it
        raise AssertionError("kernel32 is Windows-only")
    return ctypes.WinError(ctypes.get_last_error())


def _thread_entry() -> Any:
    """THREADENTRY32, defined once: ctypes matches pointer argument types by class identity."""
    global _entry
    if _entry is None:
        import ctypes
        from ctypes import wintypes

        class ThreadEntry32(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ThreadID", wintypes.DWORD),
                ("th32OwnerProcessID", wintypes.DWORD),
                ("tpBasePri", ctypes.c_long),
                ("tpDeltaPri", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
            ]

        _entry = ThreadEntry32
    return _entry


def job_structures() -> Any:
    """The JOBOBJECT_* structures, defined once, for this module and the test run context (#274)."""
    global _structures
    if _structures is None:
        import ctypes
        import types
        from ctypes import wintypes

        class IoCounters(ctypes.Structure):  # IO_COUNTERS
            _fields_ = [
                (name, ctypes.c_ulonglong)
                for name in (
                    "read_operations",
                    "write_operations",
                    "other_operations",
                    "read_bytes",
                    "write_bytes",
                    "other_bytes",
                )
            ]

        class BasicLimit(ctypes.Structure):  # JOBOBJECT_BASIC_LIMIT_INFORMATION
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_longlong),
                ("PerJobUserTimeLimit", ctypes.c_longlong),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class ExtendedLimit(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
            _fields_ = [
                ("Basic", BasicLimit),
                ("IoInfo", IoCounters),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        class BasicAccounting(ctypes.Structure):  # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
            _fields_ = [
                ("TotalUserTime", ctypes.c_int64),
                ("TotalKernelTime", ctypes.c_int64),
                ("ThisPeriodTotalUserTime", ctypes.c_int64),
                ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                ("TotalPageFaultCount", wintypes.DWORD),
                ("TotalProcesses", wintypes.DWORD),
                ("ActiveProcesses", wintypes.DWORD),
                ("TotalTerminatedProcesses", wintypes.DWORD),
            ]

        class AccountingAndIo(ctypes.Structure):  # JOBOBJECT_BASIC_AND_IO_ACCOUNTING_INFORMATION
            _fields_ = [("Basic", BasicAccounting), ("Io", IoCounters)]

        class ProcessIdList(ctypes.Structure):  # JOBOBJECT_BASIC_PROCESS_ID_LIST, sized for 4096 members
            _fields_ = [("Assigned", wintypes.DWORD), ("InList", wintypes.DWORD), ("Pids", ctypes.c_size_t * 4096)]

        _structures = types.SimpleNamespace(
            ExtendedLimit=ExtendedLimit,
            BasicAccounting=BasicAccounting,
            AccountingAndIo=AccountingAndIo,
            ProcessIdList=ProcessIdList,
        )
    return _structures


def kernel32() -> Any:
    """The one kernel32 binding for job objects and the process queries around them (#274).

    `tools.testing.run_context_windows` uses this same object, so every prototype either caller
    needs is declared here, once.
    """
    global _api
    if sys.platform != "win32":  # the Windows job path only; lets the POSIX type check skip it
        raise AssertionError("kernel32 is Windows-only")
    if _api is None:
        import ctypes
        from ctypes import wintypes

        handle = ctypes.c_void_p
        entry = ctypes.POINTER(_thread_entry())
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateJobObjectW.restype = handle
        api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        api.AssignProcessToJobObject.restype = wintypes.BOOL
        api.AssignProcessToJobObject.argtypes = [handle, handle]
        api.QueryInformationJobObject.restype = wintypes.BOOL
        api.QueryInformationJobObject.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p]
        api.TerminateJobObject.restype = wintypes.BOOL
        api.TerminateJobObject.argtypes = [handle, wintypes.UINT]
        api.OpenProcess.restype = handle
        api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.OpenThread.restype = handle
        api.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        api.ResumeThread.restype = wintypes.DWORD
        api.ResumeThread.argtypes = [handle]
        api.CreateToolhelp32Snapshot.restype = handle
        api.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        api.Thread32First.restype = wintypes.BOOL
        api.Thread32First.argtypes = [handle, entry]
        api.Thread32Next.restype = wintypes.BOOL
        api.Thread32Next.argtypes = [handle, entry]
        api.CloseHandle.restype = wintypes.BOOL
        api.CloseHandle.argtypes = [handle]
        # The test run context's own job and identity queries.
        api.GetCurrentProcess.restype = handle
        api.IsProcessInJob.argtypes = [handle, handle, ctypes.POINTER(wintypes.BOOL)]
        api.IsProcessInJob.restype = wintypes.BOOL
        api.SetInformationJobObject.argtypes = [handle, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        api.SetInformationJobObject.restype = wintypes.BOOL
        api.GetProcessTimes.argtypes = [handle] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        api.GetProcessTimes.restype = wintypes.BOOL
        api.WaitForSingleObject.argtypes = [handle, wintypes.DWORD]
        api.WaitForSingleObject.restype = wintypes.DWORD
        api.GetHandleInformation.argtypes = [handle, ctypes.POINTER(wintypes.DWORD)]
        api.GetHandleInformation.restype = wintypes.BOOL
        api.QueryFullProcessImageNameW.argtypes = [handle, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        api.QueryFullProcessImageNameW.restype = wintypes.BOOL
        api.Process32FirstW.argtypes = [handle, ctypes.c_void_p]
        api.Process32FirstW.restype = wintypes.BOOL
        api.Process32NextW.argtypes = [handle, ctypes.c_void_p]
        api.Process32NextW.restype = wintypes.BOOL
        _api = api
    return _api
