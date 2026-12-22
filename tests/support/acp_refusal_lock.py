"""Bounded, isolated lock holder for the opt-in ACP refusal test."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

from optimus_file_lock import FileLock


def main() -> None:
    path = Path(sys.argv[1])
    seconds = float(sys.argv[2])
    if not 0 < seconds <= 15:
        raise ValueError("lock deadline must be at most 15 seconds")
    lock = FileLock(path)
    lock.acquire(wait=0)
    try:
        done = threading.Event()
        threading.Thread(target=lambda: (os.read(0, 1), done.set()), daemon=True).start()
        print("acquired", flush=True)
        done.wait(seconds)
    finally:
        lock.release()
        print("released", flush=True)


if __name__ == "__main__":
    main()
