"""Plan 12.23 CP1, the scale run: the project map on all of Hadoop."""

from __future__ import annotations

import asyncio
import ctypes
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from itertools import cycle
from pathlib import Path
from typing import Final

from context_engine.code_index import parse_file
from tools.plan12_memory.m5b_measure import _Memory

TICK: Final = 0.005


def peak_commit(process: int | None = None) -> int | None:
    """The most memory a process ever had committed, in bytes, this one's by default. The kernel keeps it, so it is read once, at the end;
    None where there is no Windows to ask."""
    if sys.platform != "win32":
        return None
    counters = _Memory()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong]
    if not kernel.K32GetProcessMemoryInfo(process or kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError(ctypes.get_last_error())
    return int(counters.peak_pagefile)


def loop_delays(work: Callable[[], object]) -> list[float]:
    """How late an event loop woke from each 5 ms sleep while this ran on another thread, in seconds."""

    async def watch() -> list[float]:
        loop = asyncio.get_running_loop()
        running = asyncio.ensure_future(asyncio.to_thread(work))
        late: list[float] = []
        while not running.done():
            due = loop.time() + TICK
            await asyncio.sleep(TICK)
            late.append(loop.time() - due)
        await running
        return late

    return asyncio.run(watch())


@contextmanager
def parsing(files: Sequence[Path]) -> Iterator[Callable[[], int]]:
    """A second thread that parses these files round and round, as the search index build would; how many it has done."""
    contents = [(path.name, path.read_bytes()) for path in files]
    stop, done = threading.Event(), [0]

    def run() -> None:
        for name, data in cycle(contents):
            if stop.is_set():
                return
            parse_file(name, data)
            done[0] += 1

    thread = threading.Thread(target=run, name="stand-in-parser", daemon=True)
    thread.start()
    try:
        yield lambda: done[0]
    finally:
        stop.set()
        thread.join()
