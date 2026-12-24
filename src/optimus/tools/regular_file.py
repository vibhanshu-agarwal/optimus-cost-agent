from __future__ import annotations

import os
import stat
from pathlib import Path


def read_regular_file_bytes(target: Path) -> bytes | None:
    """Read the opened regular file; refuse other objects without waiting for a FIFO writer."""
    fd = os.open(target, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read()
    finally:
        os.close(fd)
