"""Plan 12.21 CP1: does a small resolver answer "who uses this symbol" clearly better than quoted SEARCH?

`--phase register` fixes the inputs: corpora, tools, oracle output, sample frames, the drawn targets and the latency queries. It ran, and
its manifest was committed, before the resolver existed. `--phase probe` checks every pinned digest again, measures, and adds one attempt
to the report. `--phase audit` adds the hand check of the drawn rows, without which there is no verdict.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import platform
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any

from optimus.guardrails.file_policy import FilePolicy
from tools.plan12_memory import m5b_java_oracle, m5b_measure, m5b_python_oracle, m5b_score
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


def changed_pins(manifest: Mapping[str, Any]) -> list[str]:
    """Every registered input that is no longer what was registered, oracle output apart."""
    changed = [name for name, now in (("registered_files", registered_files()), ("toolchain", toolchain())) if manifest[name] != now]
    if changed:
        return changed
    for name, about in manifest["corpora"].items():
        if canonical(files_of(name)) != about["tree"]:
            changed.append(f"corpus {name}")
    return changed


def score_language(name: str, manifest: Mapping[str, Any], scratch: Path) -> dict[str, Any]:
    started = time.monotonic()
    sources = sources_of(name, files_of(name))
    found = oracle(name, sources, scratch / name)
    registered = manifest["languages"][name]
    if canonical(found) != registered["oracle"]:
        raise RuntimeError(f"{name}: the oracle's output is not the registered one")
    truth = truth_of(name, found, sources)
    if canonical(truth.frame()) != registered["frame_digest"]:
        raise RuntimeError(f"{name}: the frame is not the registered one")
    report = m5b_measure.score(Path(CORPORA[name]["root"]), truth, registered["targets"])
    rows = report.pop("audit")
    limits = (("agreements", m5b_score.AUDIT_AGREEMENTS), ("disagreements", m5b_score.AUDIT_DISAGREEMENTS))
    drawn = {}
    for kind, limit in limits:  # drawn by place in the registered order, which a zero-padded index keeps
        numbered = {f"{index:06}": row for index, row in enumerate(rows[kind])}
        drawn[kind] = [numbered[key] for key in m5b_score.draw(numbered, min(limit, len(numbered)), f"{name}:{kind}")]
    return {
        **report,
        "frame": len(truth.frame()),
        "agreements": len(rows["agreements"]),
        "disagreements": rows["disagreements"],
        "audit_selection": drawn,
        "seconds": round(time.monotonic() - started, 1),
    }


def _measure(arguments: Sequence[str], timeout: float, env: Mapping[str, str] | None = None) -> Any:
    done = subprocess.run(
        [sys.executable, "-m", "tools.plan12_memory.m5b_measure", *arguments],
        cwd=ROOT,
        env=None if env is None else dict(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        stdin=subprocess.DEVNULL,
        timeout=timeout,
        check=False,
    )
    if done.returncode:
        raise RuntimeError(f"{arguments[0]} exited {done.returncode}: {done.stderr[-2000:]}")
    return json.loads(done.stdout)


def time_tree(name: str, queries: Sequence[str]) -> dict[str, Any]:
    """Each query in a fresh process, one at a time. A process that fails or hangs is two missed runs, and is kept."""
    runs: list[dict[str, Any]] = []
    for selector in queries:
        started = time.monotonic()
        try:
            found = _measure(["query", CORPORA[name]["root"], selector], timeout=120)
        except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            lost = {"selector": selector, "complete": False, "stopped": f"process: {str(exc)[:500]}", "scan_seconds": 120.0}
            found = [{**lost, "kind": kind} for kind in ("cold", "repeat")]
        found[0]["process_seconds"] = round(time.monotonic() - started, 3)  # both runs and the interpreter's own start
        runs += found
    ran = [run for run in runs if "bytes" in run]
    summary = {
        **m5b_score.latency(runs),
        **{kind: m5b_score.latency([run for run in runs if run["kind"] == kind]) for kind in ("cold", "repeat")},
        "median": m5b_score.nearest_rank([run["scan_seconds"] for run in runs], 0.5),
        "listing_p95": m5b_score.nearest_rank([run["listing_seconds"] for run in ran], 0.95) if ran else None,
        "end_to_end_p95": m5b_score.nearest_rank([run["end_to_end_seconds"] for run in ran], 0.95) if ran else None,
        "peak_rss": max((run["peak_rss"] or 0 for run in ran), default=None),
        "bounds": dict(Counter(run["stopped"] or "none" for run in runs)),
        "unvisited": sum(run["unvisited"] for run in ran),
    }
    return {**summary, "all_runs": runs}


def check_controls(manifest: Mapping[str, Any], scratch: Path) -> dict[str, Any]:
    """The named controls, and the same replies with a JVM to be found and with none."""
    queries = {CORPORA[name]["root"]: manifest["languages"][name]["targets"][:10] for name in ("java", "python")}
    scratch.mkdir(parents=True, exist_ok=True)
    asked = scratch / "control-queries.json"
    asked.write_text(json.dumps(queries), encoding="utf-8")
    found = {
        kind: _measure(["controls", str(scratch / kind), str(asked)], timeout=300, env=env)
        for kind, env in m5b_measure.environments(m5b_java_oracle.JDK).items()
    }
    named = found["without"]["controls"]
    same = all(found["with"][part] == found["without"][part] for part in ("controls", "replies"))
    seen = found["with"]["inventory"]["java"] is not None and found["without"]["inventory"]["java"] is None
    return {
        "passed": all(row["passed"] for row in named.values()) and same and seen,
        "named": named,
        "same_with_and_without_a_jvm": same,
        "jvm_was_found_only_when_offered": seen,
        "replies_compared": len(found["with"]["replies"]) + len(named),
        "replies_digest": canonical(found["without"]["replies"]),
        "inventory": {"this_process": m5b_measure.inventory(), **{kind: row["inventory"] for kind, row in found.items()}},
    }


@contextmanager
def workers() -> Iterator[ProcessPoolExecutor]:
    """Two processes that run this module, `m5b_probe`, with hash seed 0. mypy infers one class of `_pytest/capture.py` in one of two ways depending on that seed, and seed 0
    gives the registered output."""
    before = os.environ.get("PYTHONHASHSEED")
    os.environ["PYTHONHASHSEED"] = "0"
    try:
        with ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
            yield pool
    finally:
        if before is None:
            del os.environ["PYTHONHASHSEED"]
        else:
            os.environ["PYTHONHASHSEED"] = before


def attempt(manifest: Mapping[str, Any], scratch: Path) -> dict[str, Any]:
    if changed := changed_pins(manifest):
        raise RuntimeError(f"not what was registered: {', '.join(changed)}")
    with workers() as pool:
        scored = {name: pool.submit(score_language, name, manifest, scratch) for name in ("python", "java")}
        languages = {name: job.result() for name, job in scored.items()}
    checked = check_controls(manifest, scratch / "controls")
    latency = {name: time_tree(name, manifest["latency_queries"][name]["queries"]) for name in ("optimus", "hadoop")}
    return {"outcome": "measured", "languages": languages, "controls": checked, "latency": latency}


def _key(row: Mapping[str, Any]) -> str:
    return f"{row['target']} {row['path']}:{row['line']}:{row['column']}"


def settle(found: Mapping[str, Any], audit: Mapping[str, Any] | None) -> dict[str, Any]:
    """The verdict one attempt supports. Without a hand check of every selected row the oracles are not audited."""
    if found["outcome"] != "measured":
        return {"verdict": "INCONCLUSIVE", "unaudited": []}
    unaudited = [
        f"{name} {_key(row)}"
        for name, report in found["languages"].items()
        for rows in report["audit_selection"].values()
        for row in rows
        if audit is None or _key(row) not in audit[name]["rows"]
    ]
    result = m5b_score.verdict(
        {name: report["state"] for name, report in found["languages"].items()},
        latency_passed=found["latency"]["optimus"]["passed"],
        controls_passed=found["controls"]["passed"],
        audited=audit is not None and not unaudited and all(audit[name]["sound"] for name in found["languages"]),
    )
    return {"verdict": result, "unaudited": unaudited}


def _commit() -> dict[str, str]:
    def git(*arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments], cwd=ROOT, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=60, check=True
        ).stdout.strip()

    return {"head": "git:" + git("rev-parse", "HEAD"), "status": git("status", "--short")}


def _save(output: Path, attempts: Sequence[Mapping[str, Any]], audit: Mapping[str, Any] | None) -> dict[str, Any]:
    report = {
        "plan": "12.21 CP1",
        **settle(attempts[-1], audit),
        "audit": audit,
        "model_task_completion": "UNRUN, USD 0",
        "attempts": attempts,
    }
    output.write_text(json.dumps(report, indent=1, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return report


def probe(manifest_path: Path, output: Path, scratch: Path) -> int:
    """One more attempt. It is written down before it starts, so one that dies is still in the ledger."""
    attempts = json.loads(output.read_text(encoding="utf-8"))["attempts"] if output.exists() else []
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    number = len(attempts) + 1
    record: dict[str, Any] = {
        "attempt": number,
        "started": datetime.now(UTC).isoformat(timespec="seconds"),
        "manifest": digest(manifest_path.read_bytes().replace(b"\r\n", b"\n")),
        "code": {path.name: digest(path.read_bytes().replace(b"\r\n", b"\n")) for path in sorted(Path(__file__).parent.glob("[mM]5b*"))},
        "commit": _commit(),
        "outcome": "started",
    }
    _save(output, [*attempts, record], None)
    try:
        record |= attempt(manifest, scratch / f"attempt-{number}")
    except Exception as exc:  # noqa: BLE001 - every failure is a result to keep
        record |= {"outcome": "failed", "error": f"{type(exc).__name__}: {exc}"[:4000]}
    record["finished"] = datetime.now(UTC).isoformat(timespec="seconds")
    report = _save(output, [*attempts, record], None)
    print(report["verdict"], record.get("error", ""), f"{len(report['unaudited'])} rows to check by hand")
    return int(record["outcome"] != "measured")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase", choices=("register", "probe", "audit"), required=True)
    parser.add_argument("--manifest", type=Path, default=REPORTS / "manifest.json")
    parser.add_argument("--output", type=Path, default=REPORTS / "probe.json")
    parser.add_argument("--audit", type=Path, default=REPORTS / "audit.json")
    parser.add_argument("--scratch", type=Path, default=Path("C:/worktrees/m5b/runs/scratch"))
    parsed = parser.parse_args(argv)
    if parsed.phase == "register":
        if parsed.manifest.exists():
            raise SystemExit(f"{parsed.manifest} exists: a registration is made once")
        text = json.dumps(register(parsed.scratch), indent=1, sort_keys=True) + "\n"
        parsed.manifest.write_text(text, encoding="utf-8", newline="\n")
        return 0
    if parsed.phase == "audit":
        attempts = json.loads(parsed.output.read_text(encoding="utf-8"))["attempts"]
        report = _save(parsed.output, attempts, json.loads(parsed.audit.read_text(encoding="utf-8")))
        print(report["verdict"], f"{len(report['unaudited'])} rows still to check by hand")
        return 0
    return probe(parsed.manifest, parsed.output, parsed.scratch)


if __name__ == "__main__":
    raise SystemExit(main())
