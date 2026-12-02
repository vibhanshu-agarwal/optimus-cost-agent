"""Check Ruff formatting for changed Python blobs from a Git index or PR head."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

ROOT_CONFIG = b"pyproject.toml"
SRC_CONFIG = b"src/ruff.toml"
PYTHON_ROOTS = (b"src/", b"tests/", b"tools/")
EXCLUDED_PYTHON = (
    b"src/optimus/acp/settlement.py",
    b"src/optimus/acp/lifecycle.py",
    b"src/optimus/acp/outbound_writer.py",
    b"tests/unit/optimus_gateway/wire_baseline_scenarios.py",
    b"tests/unit/tools/plan1126_runtime_audit/test_composite_report.py",
)
FORMAT_EXCLUSIONS = [os.fsdecode(path) for path in EXCLUDED_PYTHON] + ["docs/**", "reports/**", "tests/fixtures/**", "**/*.ipynb"]
FORMAT_SETTINGS = {
    "quote-style": "double",
    "indent-style": "space",
    "skip-magic-trailing-comma": False,
    "line-ending": "lf",
    "docstring-code-format": False,
    "preview": False,
}
REGULAR = {b"100644", b"100755"}
DIFF_FLAGS = ("--no-renames", "--no-relative", "--no-ext-diff", "--no-textconv", "--ignore-submodules=none")
RUFF_VERSION = "ruff 0.15.20"
BATCH_SIZE = 64
BATCH_ARGUMENT_BYTES = 12_000
COMMAND_TIMEOUT = 120


class CheckError(Exception):
    """An authored diagnostic for a failed formatter check."""

    def __init__(self, diagnostic: str) -> None:
        super().__init__(diagnostic)
        self.diagnostic = diagnostic


@dataclass(frozen=True)
class Entry:
    mode: bytes
    oid: bytes


@dataclass(frozen=True)
class View:
    mode: str
    base: str
    head: str
    checkout_head: str
    tree: str
    index_digest: str
    event_base: str | None
    entries: dict[bytes, Entry]
    paths: tuple[bytes, ...]


def _git(*args: str, data: bytes | None = None) -> bytes:
    result = subprocess.run(
        ["git", "--no-replace-objects", *args],
        input=data,
        capture_output=True,
        timeout=COMMAND_TIMEOUT,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode:
        raise CheckError(f"git {args[0]} failed ({result.returncode})")
    return result.stdout


def _records(raw: bytes) -> list[bytes]:
    if not raw:
        return []
    if not raw.endswith(b"\0"):
        raise CheckError("Git returned incomplete NUL-delimited records")
    return raw[:-1].split(b"\0")


def _one_line(raw: bytes) -> str:
    if not raw.endswith(b"\n"):
        raise CheckError("Git returned a missing or incomplete input")
    return os.fsdecode(raw[:-1])


def _object_id(raw: str, width: int) -> str:
    if re.fullmatch(rf"[0-9a-f]{{{width}}}", raw) is None:
        raise CheckError("Git returned an invalid object ID")
    return raw


def _config_path(path: bytes) -> bool:
    if path in {ROOT_CONFIG, SRC_CONFIG, b"ruff.toml", b".ruff.toml"}:
        return True
    return path.startswith(PYTHON_ROOTS) and path.rsplit(b"/", 1)[-1].lower() in {b"pyproject.toml", b"ruff.toml", b".ruff.toml"}


def _eligible(path: bytes) -> bool:
    return (
        path.startswith(PYTHON_ROOTS)
        and path.endswith((b".py", b".pyi"))
        and not path.startswith(b"tests/fixtures/")
        and path not in EXCLUDED_PYTHON
    )


def _inventory(raw: bytes, *, index: bool, width: int) -> dict[bytes, Entry]:
    inventory: dict[bytes, Entry] = {}
    for record in _records(raw):
        metadata, path = record.split(b"\t", 1)
        if index:
            mode, oid, stage = metadata.split()
            if stage != b"0":
                raise CheckError("unmerged index entry")
        else:
            mode, _, oid = metadata.split()
        if re.fullmatch(rb"[0-7]{6}", mode) is None:
            raise CheckError("Git returned an invalid inventory mode")
        _object_id(oid.decode("ascii"), width)
        if path in inventory:
            raise CheckError("ambiguous Git inventory entry")
        inventory[path] = Entry(mode, oid)
    return inventory


def _selected(raw: bytes, inventory: dict[bytes, Entry]) -> tuple[bytes, ...]:
    records = _records(raw)
    if len(records) % 2:
        raise CheckError("Git returned incomplete raw diff pairs")
    selected = set()
    for metadata, path in zip(records[::2], records[1::2], strict=True):
        if not metadata.startswith(b":"):
            raise CheckError("Git returned an invalid raw diff entry")
        _, post_mode, _, post_oid, status = metadata[1:].split()
        if status == b"D":
            if path in inventory:
                raise CheckError("deleted path has a postimage")
            continue
        postimage = Entry(post_mode, post_oid)
        if status not in {b"A", b"M", b"T"} or postimage != inventory.get(path):
            raise CheckError("unexplained diff postimage")
        if _eligible(path):
            if post_mode not in REGULAR:
                raise CheckError("nonregular Python postimage")
            if path in selected:
                raise CheckError("duplicate selected path")
            selected.add(path)
    return tuple(sorted(selected))


def _commit(oid: object, role: str, width: int) -> str:
    if not isinstance(oid, str) or re.fullmatch(rf"[0-9a-f]{{{width}}}", oid) is None:
        raise CheckError(f"{role} is not a full lowercase Git object ID")
    try:
        resolved = _one_line(_git("rev-parse", "--verify", "--end-of-options", f"{oid}^{{commit}}"))
    except CheckError as exc:
        raise CheckError(f"{role} is not an available Git commit: {oid}") from exc
    if resolved != oid:
        raise CheckError(f"{role} must identify a commit directly")
    return oid


def _event_path() -> Path:
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
        raise CheckError("--ci requires the pull_request event")
    location = os.environ.get("GITHUB_EVENT_PATH")
    if not location:
        raise CheckError("--ci requires GITHUB_EVENT_PATH")
    return Path(location)


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    members: dict[str, object] = {}
    for key, value in pairs:
        if key in members:
            raise CheckError("duplicate event member")
        members[key] = value
    return members


def _event_commits(width: int) -> tuple[str, str]:
    try:
        event = json.loads(_event_path().read_text(encoding="utf-8"), object_pairs_hook=_unique_members)["pull_request"]
        base, head = event["base"]["sha"], event["head"]["sha"]
    except (KeyError, TypeError, ValueError) as exc:
        raise CheckError("malformed pull_request event payload") from exc
    return _commit(base, "event base", width), _commit(head, "event head", width)


def _index_digest() -> str:
    index = Path(_one_line(_git("rev-parse", "--path-format=absolute", "--git-path", "index")))
    if not index.is_file():
        raise CheckError("the effective Git index is missing")
    with index.open("rb") as content:
        return hashlib.file_digest(content, "sha256").hexdigest()


def _view(ci: bool, width: int) -> View:
    index_digest = _index_digest()
    try:
        current_head = _object_id(_one_line(_git("rev-parse", "--verify", "HEAD^{commit}")), width)
    except CheckError as exc:
        raise CheckError("HEAD does not identify an available Git commit") from exc
    if ci:
        event_base, head = _event_commits(width)
        try:
            common = _git("merge-base", "--all", event_base, head).decode("ascii").splitlines()
        except CheckError as exc:
            raise CheckError("PR commits have no available merge base") from exc
        if len(common) != 1:
            raise CheckError(f"expected one PR merge base, found {len(common)}")
        base = _commit(common[0], "PR merge base", width)
        tree = _object_id(_one_line(_git("rev-parse", "--verify", f"{head}^{{tree}}")), width)
        entries = _inventory(_git("ls-tree", "-rz", "--full-tree", tree), index=False, width=width)
        raw = _git("diff", "--raw", "-z", "--no-abbrev", *DIFF_FLAGS, base, head, "--")
        return View("pull_request", base, head, current_head, tree, index_digest, event_base, entries, _selected(raw, entries))
    entries = _inventory(_git("ls-files", "--stage", "-z"), index=True, width=width)
    added = ("diff", "--cached", "--name-only", "-z", "--diff-filter=A", *DIFF_FLAGS)
    visible = set(_records(_git(*added, "--ita-visible-in-index", current_head, "--")))
    invisible = set(_records(_git(*added, "--ita-invisible-in-index", current_head, "--")))
    intent = sorted(path for path in visible - invisible if _eligible(path) or _config_path(path))
    if intent:
        raise CheckError("intent-to-add must be staged before checking")
    raw = _git("diff", "--cached", "--raw", "-z", "--no-abbrev", *DIFF_FLAGS, "--ita-invisible-in-index", current_head, "--")
    tree = _object_id(_one_line(_git("rev-parse", "--verify", f"{current_head}^{{tree}}")), width)
    return View("index", current_head, current_head, current_head, tree, index_digest, None, entries, _selected(raw, entries))


def _read_blobs(entries: list[Entry], algorithm: str) -> dict[bytes, bytes]:
    ids = sorted({entry.oid for entry in entries})
    blobs: dict[bytes, bytes] = {}
    for start in range(0, len(ids), BATCH_SIZE):
        batch = ids[start : start + BATCH_SIZE]
        data = _git("cat-file", "--batch", data=b"\n".join(batch) + b"\n")
        offset = 0
        for oid in batch:
            line_end = data.find(b"\n", offset)
            fields = data[offset:line_end].split()
            if line_end < 0 or len(fields) != 3 or fields[:2] != [oid, b"blob"] or not fields[2].isdigit():
                raise CheckError(f"unavailable or invalid Git blob {oid.decode('ascii')}")
            size = int(fields[2])
            end = line_end + 1 + size
            body = data[line_end + 1 : end]
            digest = hashlib.new(algorithm, b"blob " + fields[2] + b"\0" + body).hexdigest().encode("ascii")
            if data[end : end + 1] != b"\n" or digest != oid:
                raise CheckError(f"Git blob bytes did not match {oid.decode('ascii')}")
            blobs[oid] = body
            offset = end + 1
        if offset != len(data):
            raise CheckError("Git returned unexpected data after the requested blobs")
    return blobs


def _config_entries(view: View) -> list[Entry]:
    unexpected = sorted(path for path in view.entries if _config_path(path) and path not in {ROOT_CONFIG, SRC_CONFIG})
    if unexpected:
        raise CheckError("unsupported Ruff config; only pyproject.toml and src/ruff.toml are permitted")
    for path in (ROOT_CONFIG, SRC_CONFIG):
        if path not in view.entries or view.entries[path].mode not in REGULAR:
            raise CheckError(f"missing or nonregular config {os.fsdecode(path)!r}")
    return [view.entries[path] for path in (ROOT_CONFIG, SRC_CONFIG)]


def _toml(body: bytes, path: bytes) -> dict:
    try:
        return tomllib.loads(body.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise CheckError(f"malformed {os.fsdecode(path)}") from exc


def _validate_config(root: bytes, src: bytes) -> None:
    try:
        settings = _toml(root, ROOT_CONFIG)["tool"]["ruff"]
        formatter = settings["format"]
        lint = settings["lint"]
    except (KeyError, TypeError) as exc:
        raise CheckError("pyproject.toml must contain Ruff formatter and lint settings") from exc
    if (
        not isinstance(settings, dict)
        or not isinstance(formatter, dict)
        or not isinstance(lint, dict)
        or set(settings) != {"line-length", "target-version", "lint", "format"}
        or settings["line-length"] != 140
        or settings["target-version"] != "py314"
        or formatter != {**FORMAT_SETTINGS, "exclude": FORMAT_EXCLUSIONS}
    ):
        raise CheckError("pyproject.toml has unsupported Ruff formatter settings")
    inherited = _toml(src, SRC_CONFIG)
    if set(inherited) != {"extend", "lint"} or inherited["extend"] != "../pyproject.toml" or not isinstance(inherited["lint"], dict):
        raise CheckError("src/ruff.toml must extend ../pyproject.toml with lint-only settings")


def _project(scratch: Path, name: bytes, body: bytes) -> str:
    path = os.fsdecode(name)
    segments = path.split("/")
    if (
        os.fsencode(path) != name
        or any(segment in {"", ".", ".."} for segment in segments)
        or (os.name == "nt" and any("\\" in segment or os.path.isreserved(segment) for segment in segments))
    ):
        raise CheckError("path cannot be represented losslessly")
    parent = scratch
    try:
        for segment in segments[:-1]:
            child = parent / segment
            child.mkdir(exist_ok=True)
            if segment not in os.listdir(parent):
                raise CheckError("filesystem aliases a Git path")
            parent = child
        leaf = segments[-1]
        with (parent / leaf).open("xb") as output:
            output.write(body)
        if leaf not in os.listdir(parent):
            raise CheckError("filesystem aliases a Git path")
    except OSError as exc:
        raise CheckError("cannot represent Git path in formatter scratch") from exc
    return path


def _ruff(scratch: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-m", "ruff", *args],
        cwd=scratch,
        capture_output=True,
        timeout=COMMAND_TIMEOUT,
        env={name: value for name, value in os.environ.items() if not name.startswith("RUFF_")},
    )


def _verify_ruff(scratch: Path) -> None:
    version = _ruff(scratch, "--version")
    if version.returncode or version.stderr or version.stdout.strip() != RUFF_VERSION.encode("ascii"):
        raise CheckError(f"expected {RUFF_VERSION}; Ruff version check failed ({version.returncode})")
    checked = _ruff(scratch, "check", "--no-cache", "--show-settings", "--config", "src/ruff.toml", "src/ruff.toml")
    if checked.returncode or checked.stderr:
        raise CheckError(f"Ruff could not validate staged/head config ({checked.returncode})")


def _format_batches(paths: list[str]) -> Iterator[list[str]]:
    # Stay comfortably within Windows' command-line limit, even after quoting.
    batch: list[str] = []
    size = 0
    for path in paths:
        weight = len(os.fsencode(path)) + 4
        if weight > BATCH_ARGUMENT_BYTES:
            raise CheckError("formatter argument is too long")
        # Ruff's output is line-framed and renders non-UTF-8 names lossily. Keep
        # either kind in its own batch so its full record has a unique owner.
        if "\n" in path or any("\udc80" <= char <= "\udcff" for char in path):
            if batch:
                yield batch
                batch, size = [], 0
            yield [path]
            continue
        if batch and (len(batch) == BATCH_SIZE or size + weight > BATCH_ARGUMENT_BYTES):
            yield batch
            batch, size = [], 0
        batch.append(path)
        size += weight
    if batch:
        yield batch


def _format(scratch: Path, paths: list[str]) -> int:
    total_unformatted = 0
    for batch in _format_batches(paths):
        result = _ruff(scratch, "format", "--check", "--no-cache", "--config", "pyproject.toml", "--", *batch)
        if result.returncode not in {0, 1} or result.stderr or not result.stdout.endswith(b"\n"):
            raise CheckError(f"Ruff formatter failed ({result.returncode})")
        records, _, summary = result.stdout[:-1].rpartition(b"\n")
        match = re.fullmatch(
            rb"(?:(\d+) files? would be reformatted(?:, (\d+) files? already formatted)?|(\d+) files? already formatted)",
            summary,
        )
        if match is None:
            raise CheckError(f"Ruff formatter failed ({result.returncode})")
        unformatted, mixed, formatted = (int(count or 0) for count in match.groups())
        if unformatted + mixed + formatted != len(batch) or result.returncode != int(bool(unformatted)):
            raise CheckError("Ruff did not account for every selected blob")
        expected = {
            b"Would reformat: " + os.fsencode(path.replace("/", os.sep)).decode("utf-8", errors="replace").encode("utf-8"): path
            for path in batch
        }
        lines = ([records] if len(batch) == 1 else records.split(b"\n")) if records else []
        if len(lines) != unformatted or len(set(lines)) != unformatted or any(line not in expected for line in lines):
            raise CheckError("Ruff returned unexpected selected-path records")
        for line in lines:
            print(f"Ruff: Would reformat: {expected[line]!a}")
        total_unformatted += unformatted
    return total_unformatted


def _check(ci: bool) -> int:
    algorithm = _one_line(_git("rev-parse", "--show-object-format"))
    if algorithm not in {"sha1", "sha256"}:
        raise CheckError("unsupported Git object format")
    width = hashlib.new(algorithm).digest_size * 2
    view = _view(ci, width)
    configs = _config_entries(view)
    files = [view.entries[path] for path in view.paths]
    blobs = _read_blobs(configs + files, algorithm)
    root, src = (blobs[entry.oid] for entry in configs)
    _validate_config(root, src)
    with tempfile.TemporaryDirectory(prefix="ruff-format-") as temporary:
        scratch = Path(temporary)
        _project(scratch, ROOT_CONFIG, root)
        _project(scratch, SRC_CONFIG, src)
        _verify_ruff(scratch)
        paths = [_project(scratch, path, blobs[entry.oid]) for path, entry in zip(view.paths, files, strict=True)]
        unformatted = _format(scratch, paths)
    if _view(ci, width) != view:
        raise CheckError("Git comparison inputs changed during formatter verification")
    manifest = hashlib.sha256()
    for path, entry in zip(view.paths, files, strict=True):
        manifest.update(path + b"\0" + entry.mode + b"\0" + entry.oid + b"\0")
    config_ids = ",".join(entry.oid.decode("ascii") for entry in configs)
    result = "would-reformat" if unformatted else ("formatted" if view.paths else "zero-selection")
    event = f" event_base={view.event_base}" if view.event_base else ""
    exit_code = int(bool(unformatted))
    print(
        f"ruff-format: {result} mode={view.mode} base={view.base} head={view.head} checkout_head={view.checkout_head} postimage_tree={view.tree}"
        f"{event} index_sha256={view.index_digest} selected={len(view.paths)} would_reformat={unformatted}"
        f" manifest_sha256={manifest.hexdigest()} config_blobs={config_ids} version={RUFF_VERSION.split()[1]} exit={exit_code}"
    )
    return exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ci", action="store_true", help="compare the exact GitHub pull request commits")
    try:
        return _check(parser.parse_args().ci)
    except CheckError as failure:
        diagnostic = failure.diagnostic
    except OSError:
        diagnostic = "Git, Ruff or formatter scratch I/O failed"
    except subprocess.SubprocessError:
        diagnostic = "formatter subprocess execution failed"
    except ValueError:
        diagnostic = "malformed formatter input"
    print(f"ruff-format: error: {diagnostic}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(main())
