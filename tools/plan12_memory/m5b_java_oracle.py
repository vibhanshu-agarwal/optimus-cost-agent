"""Plan 12.21 probe: what javac binds each Java name to, in the same shape as the Python oracle's output.

`M5bJavaOracle.java` runs on a named JDK 21, analysing the corpus without generating or running it. This places its offsets on lines.
"""

from __future__ import annotations

import subprocess
from bisect import bisect_right
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from tools.plan12_memory.m5b_tokens import java_line_starts

JDK = Path(r"C:\Program Files\Java\jdk-21.0.11")
PROGRAM = Path(__file__).with_name("M5bJavaOracle.java")


class _Places:
    def __init__(self, text: str) -> None:
        self.starts = java_line_starts(text)
        self.units: list[int] | None = None
        if not text.isascii() and max(text) > "\uffff":  # javac counts UTF-16 units, tokens count characters
            self.units = []
            for index, character in enumerate(text):
                self.units += [index] * (2 if character > "\uffff" else 1)

    def __call__(self, offset: int) -> tuple[int, int]:
        at = self.units[offset] if self.units is not None else offset
        line = bisect_right(self.starts, at)
        return line, at - self.starts[line - 1]


def extract(root: Path, sources: Sequence[str], scratch: Path, *, jdk: Path = JDK, timeout: float = 600) -> dict[str, Any]:
    empty = scratch / "empty"
    empty.mkdir(parents=True, exist_ok=True)
    if any(empty.iterdir()):
        raise ValueError("the compiler's class path and output folder must be empty")
    listing, output = scratch / "sources.txt", scratch / "java-oracle.tsv"
    listing.write_text("\n".join(sources) + "\n", encoding="utf-8", newline="\n")
    output.unlink(missing_ok=True)
    java = [str(jdk / "bin" / "java"), "--add-exports", "jdk.compiler/com.sun.tools.javac.tree=ALL-UNNAMED"]
    done = subprocess.run(
        [*java, str(PROGRAM), str(root), str(listing), str(empty), str(output)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode:
        raise RuntimeError(f"the Java oracle ended with {done.returncode}: {done.stderr[-2000:]}")
    if any(empty.iterdir()):
        raise RuntimeError("the Java oracle wrote class files")
    places = {path: _Places((root / path).read_bytes().decode("utf-8")) for path in sources}
    declarations: dict[str, dict[str, Any]] = {}
    bindings: dict[str, list[list[Any]]] = {path: [] for path in sources}
    errors = 0
    for row in output.read_text(encoding="utf-8").splitlines():
        kind, *fields = row.split("\t")
        if kind == "E":
            errors = int(fields[0])
            continue
        path, offset, name, form, *rest = fields
        line, column = places[path](int(offset))
        if kind == "U":
            bindings[path].append([line, column, sorted(rest), form])
            continue
        owner = rest[0]
        if owner == "null":
            bindings[path].append([line, column, ["other:local definition"], "definition"])
            continue
        identity = f"{path}::{owner}" if form == "constructor" else f"{path}::{owner + '.' if owner else ''}{name}"
        parts = {"path": path, "owner": owner, "name": name, "kind": form, "lines": []}
        bindings[path].append([line, column, [identity], "definition"])
        entry = declarations.setdefault(identity, parts)
        entry["lines"] = sorted({*entry["lines"], line})
    return {"declarations": declarations, "bindings": {path: sorted(rows) for path, rows in bindings.items()}, "errors": errors}
