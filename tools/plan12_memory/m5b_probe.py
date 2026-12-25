"""Plan 12.21 CP1: does a small resolver answer "who uses this symbol" clearly better than quoted SEARCH?

`--phase register` fixes the inputs: corpora, tools, oracle output, sample frames, the drawn targets and the latency queries. It ran, and
its manifest was committed, before the resolver existed. `--phase probe` checks every pinned digest again and then scores.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
import sys
from collections.abc import Mapping, Sequence
from importlib.metadata import version
from pathlib import Path
from typing import Any

from optimus.guardrails.file_policy import FilePolicy
from tools.plan12_memory import m5b_java_oracle, m5b_python_oracle, m5b_score
from tools.plan12_memory.m5b_tokens import UnreadableSource, tokens_of

ROOT = Path(__file__).resolve().parents[2]
REPORTS = ROOT / "reports" / "plan12-memory-m5b"
REGISTERED = (
    "reports/plan12-memory-m5b/scoring-rules.md",
    "tools/plan12_memory/M5bJavaOracle.java",
    "tools/plan12_memory/m5b_java_oracle.py",
    "tools/plan12_memory/m5b_python_oracle.py",
    "tools/plan12_memory/m5b_score.py",
    "tools/plan12_memory/m5b_tokens.py",
)
CORPORA: dict[str, dict[str, str]] = {
    "java": {"root": "C:/worktrees/m5b/lang", "suffix": ".java", "source": "commons-lang3 3.17.0 sources JAR"},
    "python": {
        "root": "C:/worktrees/m5b/py",
        "suffix": ".py",
        "source": "_pytest of pytest 9.1.1 and pluggy 1.6.0, from the worktree environment",
    },
    "optimus": {"root": "C:/worktrees/m5b/optimus", "suffix": "", "source": "git archive of optimus-cost-agent git:728858d"},
    "hadoop": {"root": "C:/worktrees/m5b/hadoop", "suffix": "", "source": "git archive of Hadoop 3.4.3 hadoop-common git:9d50c68"},
}


def digest(data: bytes) -> str:
    return "hex:" + hashlib.sha256(data).hexdigest()  # the prefix keeps the secret scan from reading a digest as a key


def canonical(value: Any) -> str:
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def files_of(name: str) -> dict[str, str]:
    """Every file the policy admits, in listing order: what both tools can see."""
    root = Path(CORPORA[name]["root"])
    return {path: digest((root / path).read_bytes()) for path in FilePolicy(root).names()[0]}


def sources_of(name: str, files: Mapping[str, str]) -> list[str]:
    suffix = CORPORA[name]["suffix"]
    return sorted(path for path in files if path.endswith(suffix if suffix else (".py", ".java")))


def oracle(name: str, sources: Sequence[str], scratch: Path) -> dict[str, Any]:
    root = Path(CORPORA[name]["root"])
    extract = m5b_java_oracle.extract if name == "java" else m5b_python_oracle.extract
    return extract(root, sources, scratch)


def truth_of(name: str, found: Mapping[str, Any], sources: Sequence[str]) -> m5b_score.Truth:
    root = Path(CORPORA[name]["root"])
    return m5b_score.Truth(
        found["declarations"], found["bindings"], {path: tokens_of(path, (root / path).read_bytes()) for path in sources}
    )


def inventory(name: str, sources: Sequence[str], scratch: Path) -> tuple[list[str], list[str]]:
    """Every definition a selector can name in a development tree, used or not, and the files that could not be parsed."""
    root = Path(CORPORA[name]["root"])
    found: set[str] = set()
    failed = []
    for path in sources:
        if path.endswith(".py"):
            try:
                found |= m5b_python_oracle.declared(path, m5b_python_oracle.parsed((root / path).read_text(encoding="utf-8")))[0].keys()
            except SyntaxError, ValueError, RecursionError, MemoryError:
                failed.append(path)
    java = [path for path in sources if path.endswith(".java")]
    if java:
        found |= m5b_java_oracle.extract(root, java, scratch)["declarations"].keys()
    return sorted(found), failed


def toolchain() -> dict[str, str]:
    java = subprocess.run(
        [str(m5b_java_oracle.JDK / "bin" / "java"), "-version"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=True,
    )
    packages = ("mypy", "pytest", "pluggy", "tree-sitter", "tree-sitter-java")
    return {
        "python": sys.version,
        "platform": platform.platform(),
        "processors": platform.processor(),
        "java": java.stderr.splitlines()[0],
        "java-home": str(m5b_java_oracle.JDK),
        **{name: version(name) for name in packages},
    }


def registered_files() -> dict[str, str]:
    """A checkout may have changed the line endings, which is not a change of the rules."""
    return {path: digest((ROOT / path).read_bytes().replace(b"\r\n", b"\n")) for path in REGISTERED}


def register(scratch: Path) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "plan": "12.21 CP1",
        "seed": m5b_score.SEED,
        "registered_files": registered_files(),
        "toolchain": toolchain(),
        "corpora": {},
        "languages": {},
        "latency_queries": {},
    }
    for name, about in CORPORA.items():
        files = files_of(name)
        sources = sources_of(name, files)
        manifest["corpora"][name] = {**about, "files": len(files), "sources": len(sources), "tree": canonical(files)}
        if name in ("java", "python"):
            manifest["corpora"][name]["digests"] = {path: files[path] for path in sources}
            found = oracle(name, sources, scratch / name)
            try:
                truth = truth_of(name, found, sources)
            except UnreadableSource as exc:
                raise SystemExit(f"{name}: a source could not be listed: {exc}") from exc
            frame = truth.frame()
            manifest["languages"][name] = {
                "oracle": canonical(found),
                "oracle_errors": found["errors"],
                "oracle_rows_off_token": len(truth.stray),
                "declarations": len(found["declarations"]),
                "frame": len(frame),
                "frame_digest": canonical(frame),
                "targets": m5b_score.draw(frame, m5b_score.SAMPLE, f"{name}:targets"),
            }
            continue
        names, failed = inventory(name, sources, scratch / name)
        manifest["latency_queries"][name] = {
            "inventory": len(names),
            "inventory_digest": canonical(names),
            "not_parsed": failed,
            "queries": m5b_score.draw(names, m5b_score.QUERIES, f"{name}:queries"),
        }
    return manifest


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("register", "probe"), required=True)
    parser.add_argument("--manifest", type=Path, default=REPORTS / "manifest.json")
    parser.add_argument("--output", type=Path, default=REPORTS / "probe.json")
    parser.add_argument("--scratch", type=Path, default=Path("C:/worktrees/m5b/runs/scratch"))
    parsed = parser.parse_args(argv)
    if parsed.phase == "register":
        if parsed.manifest.exists():
            raise SystemExit(f"{parsed.manifest} exists: a registration is made once")
        text = json.dumps(register(parsed.scratch), indent=1, sort_keys=True) + "\n"
        parsed.manifest.write_text(text, encoding="utf-8", newline="\n")
        return 0
    raise SystemExit("the resolver is not built yet")


if __name__ == "__main__":
    raise SystemExit(main())
