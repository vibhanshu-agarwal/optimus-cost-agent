"""The one includable-files policy (Plan 12.6 Task 1, ADR-031): which workspace files automatic context, a future
index and anchor reads may open.

Every purpose shares the security denials, judged from path metadata before any content is read, on both the spelling
and the workspace-relative real target: skipped tool folders, the reserved runtime tree, secret files (#385,
`secret_paths`), an unresolvable target and a target outside the workspace. Then `.gitignore` and `.optimusignore` (Git
wildmatch syntax, nested files, `.optimusignore` read after `.gitignore` in each folder, the last match wins, and
nothing under an excluded folder is re-included). An ignore file that exists but cannot be evaluated (an alias, a
denied target, unreadable or too large) makes every decision it would judge unavailable, never more permissive. Then
empty, binary and, for indexing only, oversized files. A denial can never be negated by an ignore file.

Content is read only from the validated target, through a handle whose file identity must equal the one validated,
and the target is rechecked after reading, so an alias swapped or a file replaced meanwhile is refused. Decisions carry
a rule id, never content, and the policy revision binds the ignore files that judged them.

Windows refuses a path near its length limit unless told not to normalize it, so such a path gets the extended form for
its I/O alone. Every path here is built from validated parts under the resolved root, and every check still sees the plain
spelling. That form also turns off Windows' own normalization, which could let `.env ` past a check that knows `.env`, so a
name Windows would normalize or treat as a device is denied, on the spelling and the target, before anything is opened. A
folder that cannot be listed, the root included, is reported and never skipped in silence, because what is missing must not
look like what was excluded.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Final

import pathspec

from optimus.guardrails.runtime_tree import has_runtime_component, is_staging_name, resolve_target, target_reserved
from optimus.guardrails.secret_paths import is_secret_path, target_secret

POLICY_VERSION = "file-policy-v2"
DEFAULT_MAX_INDEX_FILE_BYTES = 1024 * 1024
IGNORE_FILE_NAMES = (".gitignore", ".optimusignore")
SKIP_DIR_NAMES = frozenset({".git", "__pycache__", ".venv", "node_modules", ".idea"})
_MAX_DEPTH = 200  # folders below the root; a deeper one is said as one that cannot be listed
_MAX_IGNORE_FILE_BYTES = 1024 * 1024
# NTFS and APFS treat names case-insensitively, and Git's core.ignorecase there depends on the repository. A file is
# ignored if either the exact or the case-folded rules ignore it, so neither reading can make more files eligible.
_CASE_INSENSITIVE = sys.platform in ("win32", "darwin")
# What an ignore file's rules said of a text: the file's SHA-256, whether the case-folded rules were asked, and the whole text, with the
# slash that marks a folder. Nothing else goes into such an answer, so it is as good for the next scan. It is never a decision on a file.
_ANSWERS: dict[tuple[str, bool, str], bool | None] = {}
_MAX_ANSWERS = 131_072  # some 36 MiB by estimate; a full table is emptied
_ANSWERS_ADDED = threading.Lock()
_WINDOWS_PATH_ROOM: Final = 240  # below MAX_PATH, and below the shorter limit on folders
_EXTENDED: Final = "\\\\?\\"
_WINDOWS_DEVICES: Final = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$", *(f"{port}{n}" for port in ("com", "lpt") for n in "123456789¹²³")}
)

ALLOWED = "allowed"
REASON_TEXT = {
    "deny.invalid_path": "not a workspace-relative path",
    "deny.windows_name": "a name Windows would normalize or treat as a device",
    "deny.skipped_dir": "inside a skipped tool folder",
    "deny.runtime_tree": "inside the Optimus runtime folder",
    "deny.staging_file": "an unfinished Optimus write",
    "deny.secret": "a secret or credential file",  # pragma: allowlist secret - a reason label
    "deny.unresolvable": "its target cannot be resolved",
    "deny.outside_workspace": "its target is outside the workspace",
    "deny.identity_changed": "it changed while being read",
    "deny.unverifiable": "the system cannot confirm which file was opened",
    "deny.ignore_unavailable": "an ignore file that applies to it cannot be evaluated",
    "ignored.gitignore": "excluded by .gitignore",
    "ignored.optimusignore": "excluded by .optimusignore",
    "excluded.not_found": "not a file",
    "excluded.empty": "empty",
    "excluded.binary": "not UTF-8 text",
    "excluded.too_large": "larger than the indexing file limit",
    "excluded.unreadable": "a folder that cannot be listed",
}


class FilePurpose(StrEnum):
    AUTOMATIC = "automatic"
    INDEX = "index"
    ANCHOR = "anchor"


@dataclass(frozen=True)
class FileDecision:
    relative_path: str
    allowed: bool
    reason: str
    policy_revision: str
    resolved_identity: str | None = None  # the workspace-relative real target, once path checks pass


@dataclass(frozen=True)
class _IgnoreFile:
    name: str
    spec: pathspec.GitIgnoreSpec
    folded_spec: pathspec.GitIgnoreSpec
    sha256: str

    def answer(self, text: str, *, folded: bool) -> bool | None:
        """True where its last matching rule excludes ``text``, False where it includes it, None where no rule matches."""
        key = (self.sha256, folded, text)
        try:
            return _ANSWERS[key]  # one step: another thread may empty the table at any time
        except KeyError:
            found = (self.folded_spec if folded else self.spec).check_file(text.casefold() if folded else text).include
        with _ANSWERS_ADDED:  # or two threads could both find room for one more
            if len(_ANSWERS) >= _MAX_ANSWERS:
                _ANSWERS.clear()
            _ANSWERS[key] = found
        return found


_Rules = tuple[tuple[int, _IgnoreFile], ...]  # each with how many folders deep it lies


def _excluded(rules: _Rules, parts: tuple[str, ...], *, is_dir: bool) -> bool:
    """Whether the last matching rule excludes ``parts``, in either case reading."""
    for folded in (False, True) if _CASE_INSENSITIVE else (False,):
        excluded = False
        for depth, item in rules:
            found = item.answer("/".join(parts[depth:]) + ("/" if is_dir else ""), folded=folded)
            excluded = excluded if found is None else found
        if excluded:
            return True
    return False


class FilePolicy:
    def __init__(self, workspace_root: Path, *, max_index_file_bytes: int = DEFAULT_MAX_INDEX_FILE_BYTES) -> None:
        self._root = workspace_root.resolve()
        self._max_index_file_bytes = max_index_file_bytes
        self._ignore_files: dict[tuple[str, ...], tuple[_IgnoreFile, ...] | None] = {}
        self._folder_matches: dict[tuple[tuple[str, ...], bool], str | None] = {}

    @property
    def root(self) -> Path:
        return self._root

    @property
    def max_index_file_bytes(self) -> int:
        return self._max_index_file_bytes

    def revision(self) -> str:
        """The policy version bound to every ignore file consulted so far."""
        entries = sorted(
            ("/".join((*folder, item.name)), item.sha256) for folder, items in self._ignore_files.items() for item in items or ()
        )
        unavailable = sorted("/".join(folder) for folder, items in self._ignore_files.items() if items is None)
        digest = hashlib.sha256(repr((entries, unavailable)).encode("utf-8")).hexdigest()[:16]
        return f"{POLICY_VERSION}:{digest}"

    def path_denial(self, relative_path: str) -> str | None:
        """A security denial judged from the spelling alone, so a path that does not exist can still be refused."""
        parts = _relative_parts(relative_path)
        return "deny.invalid_path" if parts is None else _parts_denial(parts)

    def decide(self, relative_path: str, *, purpose: FilePurpose) -> FileDecision:
        return self._evaluate(relative_path, purpose, folders=self._folder_matches)[0]

    def read(
        self, relative_path: str, *, purpose: FilePurpose, max_bytes: int | None = None, expected_target: Path | None = None
    ) -> tuple[FileDecision, bytes | None]:
        """Return the content of an admitted, unchanged file. Read at most max_bytes + 1 and refuse a larger file when bounded.
        If the caller already authorized a resolved target, expected_target binds admission to that target before reading it."""
        return self._evaluate(relative_path, purpose, max_bytes, expected_target=expected_target)

    def forget_ignore_files(self) -> None:
        """They are read once and then kept, so anything that lives longer than one operation says when to look at them again."""
        self._ignore_files = {}
        self._folder_matches = {}

    def read_any(self, relative_path: str, *, max_bytes: int) -> bytes | None:
        """The validated bytes of any file the path rules admit, an empty or binary one included, for a byte copy of the workspace; None
        for a refused, changed or larger one."""
        gate = self._gate(relative_path)
        if isinstance(gate, FileDecision):
            return None
        outcome, data = _read_validated(gate[0], gate[1], max_bytes)
        return data if outcome == ALLOWED else None

    def admitter(self) -> Callable[[str], bool]:
        """Whether the path, exclusions, links and ignore files admit a file, for many files at one moment. Nothing is opened, so what only
        its bytes can decide is open. Files of one folder share its verdicts, which a large repository's ignore rules would otherwise spend
        most of a walk repeating."""
        folders: dict[tuple[tuple[str, ...], bool], str | None] = {}
        return lambda relative_path: not isinstance(self._gate(relative_path, folders), FileDecision)

    def name_admitter(self) -> Callable[[str], bool]:
        """Whether a name alone is admitted: a valid relative path with no secret or reserved part that no ignore file excludes, whether
        or not a file has it. For words a person typed, such as a reference that resolved to nothing; an existing file is `admitter`'s."""
        folders: dict[tuple[tuple[str, ...], bool], str | None] = {}

        def admits(relative_path: str) -> bool:
            parts = _relative_parts(relative_path)
            return parts is not None and _parts_denial(parts) is None and self._ignored(parts, folders) is None

        return admits

    def names(self, check: Callable[[], None] = lambda: None) -> tuple[tuple[str, ...], int]:
        """Every file an `admitter` admits, and how many folders could not be listed. A full `walk` reads every file, which takes most of a
        minute on a large repository; this is for what must look at the tree during a person's turn. A path with no link on the way cannot
        resolve anywhere else, so only one with a link needs resolving, and it gets the whole gate. The ignore files of a
        folder are looked at once, when the first file below it is judged, and again once they were forgotten. ``check`` runs for every
        entry and may raise to stop."""
        links: set[tuple[str, ...]] = set()
        entries = []
        for found in self._listing(_extended(str(self._root)), (), frozenset(), links, check):
            check()
            entries.append(found)
        rules: dict[tuple[str, ...], _Rules | None] = {}
        judged_by = self._ignore_files
        admits = self.admitter()
        kept: list[str] = []
        for parts in sorted(parts for parts, listed in entries if listed):
            check()
            if links and any(parts[:end] in links for end in range(1, len(parts) + 1)):
                admitted = admits("/".join(parts))
            else:
                admitted = _relative_parts("/".join(parts)) == parts and _parts_denial(parts) is None
                if admitted:
                    held = self._ignore_files
                    if held is not judged_by:  # `forget_ignore_files` was called meanwhile
                        rules, judged_by = {}, held
                    judging = self._rules(parts[:-1], rules)
                    admitted = judging is not None and not _excluded(judging, parts, is_dir=False)
            if admitted:
                kept.append("/".join(parts))
        return tuple(kept), sum(1 for _parts, listed in entries if not listed)

    def walk(self, *, purpose: FilePurpose) -> Iterator[FileDecision]:
        """Every file under the workspace in sorted order, with its decision (exclusions are coverage). A folder that cannot
        be listed has a decision of its own."""
        found = {Path(*parts): listed for parts, listed in self._listing(_extended(str(self._root)), (), frozenset())}
        for path in sorted(found):
            relative = path.as_posix()
            yield self.decide(relative, purpose=purpose) if found[path] else self._decision(relative, "excluded.unreadable", ())

    def _listing(
        self,
        folder: str,
        parts: tuple[str, ...],
        ancestors: frozenset[tuple[int, int]],
        links: set[tuple[str, ...]] | None = None,
        check: Callable[[], None] = lambda: None,
    ) -> Iterator[tuple[tuple[str, ...], bool]]:
        """(parts, True) for each file and (parts, False) for each folder that cannot be listed. A junction is followed, so what
        it reaches is judged by its real target, and one leading back to its own ancestor ends here: no path limit stops it now."""
        check()
        if len(parts) > _MAX_DEPTH:  # each level is a frame of this generator
            yield parts, False
            return
        try:
            facts = os.stat(folder)
            identity = (facts.st_dev, facts.st_ino)
            if identity in ancestors:
                return
            found = os.scandir(folder)
        except OSError:
            yield parts, False
            return
        entries = []
        with found as listing:
            while True:
                check()  # one folder may hold any number; outside the handler, which would take a TimeoutError for a folder's error
                try:
                    entry = next(listing, None)
                except OSError:
                    yield parts, False
                    return
                if entry is None:
                    break
                entries.append(entry)
        for entry in entries:
            check()  # asking what a link is may resolve it, and a broken one yields nothing the caller could check at
            child = (*parts, entry.name)
            if links is not None and (entry.is_symlink() or entry.is_junction()):
                links.add(child)
            if entry.is_dir(follow_symlinks=False):
                yield from self._listing(entry.path, child, ancestors | {identity}, links, check)
                continue
            try:
                is_file = entry.is_file()
            except OSError:  # a symlink loop raises here, where a broken link only answers False
                continue
            if is_file:
                yield child, True

    def _gate(
        self, relative_path: str, folders: dict[tuple[tuple[str, ...], bool], str | None] | None = None
    ) -> FileDecision | tuple[Path, Path, str, tuple[tuple[str, ...], ...]]:
        """Everything decided before a file is opened: a refusal, or what reading it needs."""
        parts = _relative_parts(relative_path)
        if parts is None:
            return self._decision(relative_path, "deny.invalid_path", ())
        denial = _parts_denial(parts)
        if denial is not None:
            return self._decision(relative_path, denial, ())
        path = self._root.joinpath(*parts)
        if not os.path.isfile(reachable_path(path)):
            return self._decision(relative_path, "excluded.not_found", ())
        target = _resolved(path)
        if target is None:
            return self._decision(relative_path, "deny.unresolvable", ())
        identity = _relative_identity(target, self._root)
        if identity is None:
            outside = "deny.runtime_tree" if target_reserved(target, self._root) else None
            outside = outside or ("deny.secret" if target_secret(target, self._root) else "deny.outside_workspace")
            return self._decision(relative_path, outside, ())
        target_parts = tuple(identity.split("/"))
        if target_parts != parts:
            denial = _parts_denial(target_parts)
            if denial is not None:
                return self._decision(relative_path, denial, ())
        chains = (parts, target_parts)
        for chain in dict.fromkeys(chains):
            ignored = self._ignored(chain, {} if folders is None else folders)
            if ignored is not None:
                return self._decision(relative_path, ignored, chains)
        return path, target, identity, chains

    def _evaluate(
        self,
        relative_path: str,
        purpose: FilePurpose,
        max_bytes: int | None = None,
        *,
        expected_target: Path | None = None,
        folders: dict[tuple[tuple[str, ...], bool], str | None] | None = None,
    ) -> tuple[FileDecision, bytes | None]:
        gate = self._gate(relative_path, folders)
        if isinstance(gate, FileDecision):
            return gate, None
        path, target, identity, chains = gate
        if expected_target is not None and target != expected_target:
            return self._decision(relative_path, "deny.identity_changed", chains), None
        limit = max_bytes if max_bytes is not None else self._max_index_file_bytes if purpose is FilePurpose.INDEX else None
        outcome, data = _read_validated(path, target, limit)
        if outcome != ALLOWED:
            return self._decision(relative_path, outcome, chains), None
        assert data is not None
        if not data:
            return self._decision(relative_path, "excluded.empty", chains), None
        if b"\x00" in data or not _is_utf8(data):
            return self._decision(relative_path, "excluded.binary", chains), None
        return self._decision(relative_path, ALLOWED, chains, identity), data

    def _decision(self, relative_path: str, reason: str, chains: tuple[tuple[str, ...], ...], identity: str | None = None) -> FileDecision:
        return FileDecision(
            relative_path=relative_path,
            allowed=reason == ALLOWED,
            reason=reason,
            policy_revision=self._chain_revision(chains),
            resolved_identity=identity,
        )

    def _chain_revision(self, chains: tuple[tuple[str, ...], ...]) -> str:
        entries = sorted(
            {
                ("/".join((*chain[:depth], item.name)), item.sha256)
                for chain in chains
                for depth in range(len(chain))
                for item in self._ignore_files.get(chain[:depth]) or ()
            }
        )
        digest = hashlib.sha256(repr(entries).encode("utf-8")).hexdigest()[:16]
        return f"{POLICY_VERSION}:{digest}"

    def _ignored(self, parts: tuple[str, ...], folders: dict[tuple[tuple[str, ...], bool], str | None]) -> str | None:
        modes = (False, True) if _CASE_INSENSITIVE else (False,)
        # Git: nothing under an excluded folder is re-included. Each folder is judged by its ancestors' rules before
        # its own ignore files are opened, so an excluded folder's ignore files are never read.
        for end in range(len(parts)):
            for folded in modes if end else ():
                key = (parts[:end], folded)
                if key not in folders:
                    folders[key] = self._match(parts[:end], is_dir=True, folded=folded)
                verdict = folders[key]
                if verdict is not None:
                    return verdict
            if self._load(parts[:end]) is None:
                return "deny.ignore_unavailable"
        for folded in modes:
            verdict = self._match(parts, is_dir=False, folded=folded)
            if verdict is not None:
                return verdict
        return None

    def _rules(self, folder: tuple[str, ...], known: dict[tuple[str, ...], _Rules | None]) -> _Rules | None:
        """What judges the files directly in ``folder``, outermost first, or None where none of them is admitted: it lies in an excluded
        folder, or an ignore file on the way cannot be evaluated. The order is `_ignored`'s, so an excluded folder's own are never opened."""
        if folder not in known:
            above = self._rules(folder[:-1], known) if folder else ()
            own = None if above is None or (folder and _excluded(above, folder, is_dir=True)) else self._load(folder)
            known[folder] = None if above is None or own is None else (*above, *((len(folder), item) for item in own))
        return known[folder]

    def _match(self, parts: tuple[str, ...], *, is_dir: bool, folded: bool) -> str | None:
        verdict: str | None = None
        for depth in range(len(parts)):  # the root's ignore files first, so deeper ones override them
            candidate = "/".join(parts[depth:]) + ("/" if is_dir else "")
            for item in self._load(parts[:depth]) or ():
                spec = item.folded_spec if folded else item.spec
                result = spec.check_file(candidate.casefold() if folded else candidate)
                if result.include is not None:
                    verdict = f"ignored{item.name}" if result.include else None  # "ignored.gitignore"
        return verdict

    def _load(self, folder: tuple[str, ...]) -> tuple[_IgnoreFile, ...] | None:
        """The folder's ignore files, or None when one exists but cannot be evaluated safely. Threads may share a policy: what is loaded goes
        into the table that was looked in, never into one that replaced it, and the first to be kept stays until they are forgotten."""
        held = self._ignore_files
        if folder in held:
            return held[folder]
        loaded: list[_IgnoreFile] | None = []
        for name in IGNORE_FILE_NAMES:
            state, data = self._read_ignore_file(folder, name)
            if state == "unavailable":
                loaded = None
                break
            if state == "absent" or data is None or loaded is None:
                continue
            text = data.decode("utf-8", errors="replace")
            loaded.append(
                _IgnoreFile(
                    name=name,
                    spec=pathspec.GitIgnoreSpec.from_lines(text.splitlines()),
                    folded_spec=pathspec.GitIgnoreSpec.from_lines(text.casefold().splitlines()),
                    sha256=hashlib.sha256(data).hexdigest(),
                )
            )
        return held.setdefault(folder, None if loaded is None else tuple(loaded))

    def _read_ignore_file(self, folder: tuple[str, ...], name: str) -> tuple[str, bytes | None]:
        """("absent", None), ("present", bytes), or ("unavailable", None) when it exists but cannot be evaluated: an
        alias (Git does not follow one either), a denied target, unreadable or over the size cap."""
        path = self._root.joinpath(*folder, name)
        spelled = reachable_path(path)
        if not os.path.lexists(spelled):
            return "absent", None
        parent = _resolved(path.parent)
        target = _resolved(path)
        if os.path.islink(spelled) or not os.path.isfile(spelled) or parent is None or target is None or target != parent / name:
            return "unavailable", None
        identity = _relative_identity(target, self._root)
        if identity is None or _parts_denial(tuple(identity.split("/"))) is not None:
            return "unavailable", None
        outcome, data = _read_validated(path, target, _MAX_IGNORE_FILE_BYTES)
        if outcome != ALLOWED or data is None:
            return "unavailable", None
        return "present", data


def reachable_path(path: Path | str, *, room: int = _WINDOWS_PATH_ROOM) -> str:
    """The spelling to open a path with: itself, or the extended form on Windows once it nears the length limit."""
    text = os.fspath(path)
    return _extended(text) if sys.platform == "win32" and len(text) >= room else text


def _extended(text: str) -> str:
    if sys.platform != "win32" or text.startswith(_EXTENDED):
        return text
    return f"{_EXTENDED}UNC\\{text[2:]}" if text.startswith("\\\\") else f"{_EXTENDED}{text}"


def _plain(text: str) -> str:
    if text.startswith(f"{_EXTENDED}UNC\\"):
        return "\\\\" + text[8:]
    return text.removeprefix(_EXTENDED)


def _resolved(path: Path) -> Path | None:
    """`resolve_target` that can see past the length limit, so a link deep in a long path is followed rather than taken at its word."""
    spelled = reachable_path(path)
    if spelled == os.fspath(path):
        return resolve_target(path)
    target = resolve_target(Path(spelled))
    return None if target is None else Path(_plain(os.fspath(target)))


def describe(reason: str) -> str:
    return REASON_TEXT.get(reason, reason)


def secret_path_exclusion_notice(count: int | None) -> str:
    if count is None:
        return "Credential-like path exclusions: not measured."
    noun = "path contains" if count == 1 else "paths contain"
    return f"Excluded by file policy: {count} {noun} a credential-like name."


def windows_special_name(name: str) -> bool:
    """A name Windows would change or read as a device through an ordinary path, but which the extended form takes literally."""
    return name != name.rstrip(" .") or name.split(".", 1)[0].rstrip(" ").casefold() in _WINDOWS_DEVICES


def _parts_denial(parts: tuple[str, ...]) -> str | None:
    if sys.platform == "win32" and any(windows_special_name(part) for part in parts):
        return "deny.windows_name"
    names = tuple(part.casefold() for part in parts) if _CASE_INSENSITIVE else parts
    if any(name in SKIP_DIR_NAMES for name in names):
        return "deny.skipped_dir"
    if has_runtime_component(parts):
        return "deny.runtime_tree"
    if is_staging_name(parts[-1]):  # #691: a WRITE's leftover staging file
        return "deny.staging_file"
    if is_secret_path("/".join(parts), allow_java_token=True):
        return "deny.secret"
    return None


def _open_without_waiting(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _read_validated(path: Path, target: Path, limit: int | None) -> tuple[str, bytes | None]:
    """Read ``target`` only once the opened handle is proven to be the validated file: the operating system's real
    path of the handle must be the validated target (so a folder swapped after validation is caught before any byte
    is read) and its file identity must equal the one stat'd. After the read, the alias must still resolve there and
    the file be unchanged. ``limit``: the size cap, if any. Where the OS cannot report the handle's path (a filesystem
    without final-path support, a platform _handle_path does not cover), nothing is read: identity checks alone cannot
    rule out a swapped folder."""
    spelled = reachable_path(target)
    try:
        before = os.stat(spelled)
        if limit is not None and before.st_size > limit:
            return "excluded.too_large", None
        with open(spelled, "rb", opener=_open_without_waiting) as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode):
                return "excluded.not_found", None
            real = _handle_path(handle.fileno())
            if real is None:
                return "deny.unverifiable", None
            if os.path.normcase(real) != os.path.normcase(target):
                return "deny.identity_changed", None  # a folder on the way was swapped: nothing is read
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                return "deny.identity_changed", None  # replaced after validation: nothing is read
            data = handle.read() if limit is None else handle.read(limit + 1)
        after = os.stat(spelled)
    except OSError:
        return "excluded.not_found", None
    if limit is not None and len(data) > limit:
        return "excluded.too_large", None
    unchanged = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    if not unchanged or _resolved(path) != target:
        return "deny.identity_changed", None
    return ALLOWED, data


def _handle_path(fd: int) -> str | None:
    """The real path of an open file as the operating system reports it, or None where it cannot."""
    try:
        if sys.platform == "win32":
            import ctypes
            import msvcrt
            from ctypes import wintypes

            get_final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
            get_final_path.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
            get_final_path.restype = wintypes.DWORD
            buffer = ctypes.create_unicode_buffer(32768)
            length = get_final_path(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)
            if not 0 < length < len(buffer):
                return None
            return _plain(buffer.value)
        if sys.platform == "darwin":
            import fcntl

            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            return os.fsdecode(raw.split(b"\x00", 1)[0])
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError, AttributeError, ValueError:
        return None


def _relative_parts(relative_path: str) -> tuple[str, ...] | None:
    text = relative_path.replace("\\", "/")
    if not text or text.startswith("/") or ":" in text:
        return None
    parts = tuple(part for part in PurePosixPath(text).parts if part != ".")
    if not parts or ".." in parts:
        return None
    return parts


def _relative_identity(target: Path, root: Path) -> str | None:
    try:
        return target.relative_to(root).as_posix()
    except ValueError:
        return None


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True
