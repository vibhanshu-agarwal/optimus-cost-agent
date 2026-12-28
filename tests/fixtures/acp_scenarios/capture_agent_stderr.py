"""Forward the agent's ACP stdio and retain only screened stderr for the prune fixture."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from optimus_security.sanitization import EVIDENCE_REDACTION_POLICY, sanitize_for_persistence

LINE_LIMIT = 8192
RECORD_LIMIT = 128 * 1024
SECRET_ENV = re.compile(r"(KEY|PASSWORD|SECRET|TOKEN|CREDENTIAL)", re.IGNORECASE)


def capture(destination: Path, argv: list[str]) -> int:
    known_secrets = tuple(value for key, value in os.environ.items() if SECRET_ENV.search(key))
    with destination.open("xb") as log, subprocess.Popen(argv, stderr=subprocess.PIPE) as child:
        assert child.stderr is not None
        remaining = RECORD_LIMIT
        while chunk := child.stderr.readline(LINE_LIMIT + 1):
            if len(chunk) > LINE_LIMIT:
                while chunk and not chunk.endswith(b"\n"):
                    chunk = child.stderr.readline(LINE_LIMIT + 1)
                screened = b"[oversized agent diagnostic omitted]\n"
            else:
                line = chunk.decode("utf-8", errors="replace")
                screened = sanitize_for_persistence(line, known_secrets=known_secrets, policy=EVIDENCE_REDACTION_POLICY).value.encode()
            if len(screened) <= remaining:
                log.write(screened)
                log.flush()
                remaining -= len(screened)
        return child.wait()


if __name__ == "__main__":
    raise SystemExit(capture(Path(sys.argv[1]), sys.argv[2:]))
