"""Tripwire for a child process that a test launches: did it reach a real operator-root adapter?

Test support only. A test adds `PRELUDE` as the first line of the child's own program and passes
`environment(...)` to the launch it already makes. In the child, `install()` runs before any product
import. It replaces the real Windows known-folder and POSIX home adapters as soon as the product's
trusted-path module is imported. The replacement records the call and raises before resolution.

A child that runs a script file or a module gets the same tripwire through
`hooked_environment(...)`, which loads it at interpreter start-up instead.

The parent reads the result with `observed()`. A result is trusted only if the child recorded that
the tripwire loaded, and loaded before the trusted-path module was imported. Records hold event
names and a process ID only.

Both environments also select keyring's `fail` backend for the child (`tests.support.child_keyring`,
#540). At start-up the child refuses to run its program unless its own environment carries that
selection, and records that it does; a clean result requires the record.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from tests.support import child_keyring

FILE_VARIABLE = "OPTIMUS_TEST_CHILD_TRIPWIRE_FILE"
PRELUDE = "import tests.support.child_tripwire as _child_tripwire; _child_tripwire.install()\n"
REFUSAL = "TEST_CHILD_TRIPWIRE_REAL_ADAPTER"
KEYRING_REFUSAL = "TEST_CHILD_TRIPWIRE_KEYRING_NOT_FAIL"
_TARGET = "optimus.acp.trusted_paths"


def environment(base: dict[str, str], record: Path) -> dict[str, str]:
    """The launch environment the test already built, plus where the child records and keyring's `fail` backend."""
    return {**child_keyring.environment(base), FILE_VARIABLE: str(record)}


def hooked_environment(base: dict[str, str], record: Path) -> dict[str, str]:
    """The same, for a child that runs a script file or a module: a start-up hook loads the tripwire.

    The hook folder and the repository root go in front of whatever PYTHONPATH the test built.
    """
    root = Path(__file__).resolve().parents[2]
    paths = [str(Path(__file__).resolve().parent / "child_tripwire_site"), str(root), base.get("PYTHONPATH", "")]
    return {**child_keyring.environment(base), FILE_VARIABLE: str(record), "PYTHONPATH": os.pathsep.join(path for path in paths if path)}


def observed(record: Path) -> dict[str, object]:
    """What the child recorded: whether the tripwire loaded in time, and every real-adapter call."""
    events = [json.loads(line)["event"] for line in record.read_text(encoding="utf-8").splitlines()] if record.is_file() else []
    return {
        "loaded": events.count("loaded"),
        "loaded_after_product_import": events.count("loaded_after_product_import"),
        "trusted_paths_imported": "trusted_paths_imported" in events,
        "real_adapter_calls": events.count("real_adapter_call"),
        "keyring_fail_selected": events.count("keyring_fail_selected"),
    }


def assert_no_real_adapter_access(record: Path) -> dict[str, object]:
    """Fail unless the tripwire provably loaded first and the child never asked for the real folders."""
    seen = observed(record)
    assert seen["loaded"] == 1 and seen["loaded_after_product_import"] == 0, f"tripwire did not load first: {seen}"
    assert seen["real_adapter_calls"] == 0, f"the child asked for a real operator-root adapter: {seen}"
    assert seen["keyring_fail_selected"] == 1, f"the child's environment did not select keyring's fail backend: {seen}"
    return seen


def _note(event: str) -> None:
    with open(os.environ[FILE_VARIABLE], "a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": event, "pid": os.getpid()}) + "\n")


def _refuse() -> object:
    _note("real_adapter_call")
    raise RuntimeError(REFUSAL)


def _arm(module: object) -> None:
    module._real_windows_known_folders = _refuse  # type: ignore[attr-defined]  # noqa: SLF001
    module._real_posix_home = _refuse  # type: ignore[attr-defined]  # noqa: SLF001
    _note("trusted_paths_imported")


class _Finder:
    """Arms the tripwire at the moment the trusted-path module finishes importing."""

    _busy = False

    def find_spec(self, name: str, path: object = None, target: object = None) -> object:
        if name != _TARGET or self._busy:
            return None
        import importlib.util

        self._busy = True
        try:
            spec = importlib.util.find_spec(name)
        finally:
            self._busy = False
        if spec is None or spec.loader is None:
            return None
        execute = spec.loader.exec_module

        def exec_module(module: object) -> None:
            execute(module)
            _arm(module)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


def install() -> None:
    """Child side. Fails closed: without a record file the child does not run its program."""
    if FILE_VARIABLE not in os.environ:
        raise RuntimeError("TEST_CHILD_TRIPWIRE_NOT_CONFIGURED")
    if os.environ.get(child_keyring.VARIABLE) != child_keyring.FAIL_BACKEND:
        raise RuntimeError(KEYRING_REFUSAL)  # before the child's own program can reach the host's store (#540)
    _note("keyring_fail_selected")
    if getattr(sys, "_main5_guard_activated", False):
        # The MAIN-5 guard already refuses and records this in the child, and checks its own
        # adapter patch. It is left in force; this tripwire only reports that it ran.
        _note("loaded")
        return
    if _TARGET in sys.modules:
        _arm(sys.modules[_TARGET])
        _note("loaded_after_product_import")
        return
    sys.meta_path.insert(0, _Finder())
    _note("loaded")
