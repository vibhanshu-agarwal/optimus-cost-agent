"""Plan 12.23 CP1: the answer keys. What one is, what is wrong with a set of them, and how the sealed sets are drawn by lot.

A set is checked against its pinned project by Git and the file policy alone: nothing here knows the project map. What is wrong is said by question
id and place, never by a question's words, but a sealed set's account still belongs to its custodian. The brief the authors worked from is in the
handoff kit's `round-189-p1223-cp1/keys`.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Final

from optimus.guardrails.file_policy import FilePolicy, FilePurpose, reachable_path
from tools.plan12_memory.m7_evaluate import Refused
from tools.plan12_memory.m7_evaluate import _is_blob as is_blob
from tools.plan12_memory.m7_probe import digest_of

SCHEMA: Final = "plan12-memory-m7-map.keys.v1"
RELATIONS: Final = {
    "structure": {"imports", "member", "names", "none"},
    "reverse": {"imports", "tests", "none"},
    "dependencies": {"depends", "declares", "locks", "none"},
    "history": {"status", "replaces", "refers", "commit", "names", "none"},
}
SHARES: Final = {"structure": "0123", "reverse": "456789", "history": "abcd"}  # the first digit of a file's lot
PRACTICE: Final = "ef"
DRAWN: Final = {"cp1": 10, "cp3": 4}  # questions per project and kind
_COMMIT: Final = re.compile(r"[0-9a-f]{40}")
_LINK: Final = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_DEFINED: Final = re.compile(r"^(?:[\w@]+ +)*(?:class|interface|enum|record|def) +(\w+)", re.MULTILINE)


@dataclass(frozen=True)
class Line:
    path: str
    line: int
    text: str


@dataclass(frozen=True)
class Fact:
    relation: str
    start: str
    end: str
    answer: str
    aliases: tuple[str, ...]
    also: tuple[str, ...]
    scope: str
    proof: tuple[Line, ...]

    @property
    def found(self) -> str:
        """The end the reader has to find."""
        return {"from": self.start, "to": self.end}.get(self.answer, "")


@dataclass(frozen=True)
class Key:
    repo: str
    id: str
    kind: str
    library: bool
    target: str
    named: bool
    question: str
    facts: tuple[Fact, ...]
    forbidden: tuple[tuple[str, tuple[str, ...]], ...]
    raw: Mapping[str, Any]

    @property
    def side(self) -> str:
        """Which way the question goes: a folder's direction, or else its kind. A library question has none."""
        way = self.target.rpartition(" ")[2]
        return self.kind if self.kind != "dependencies" else way if way in {"relies-on", "used-by"} else ""


@dataclass(frozen=True)
class Project:
    text: Mapping[str, str]  # every file the assistant could be shown
    changes: Mapping[str, Sequence[str]]  # a file's first-parent changes in the window, newest first
    subjects: Mapping[str, str]  # every commit
    source: tuple[str, str]  # where source files start and how they end
    tests: tuple[str, str]

    def is_source(self, path: str) -> bool:
        return path in self.text and path.startswith(self.source[0]) and path.endswith(self.source[1])

    def is_test(self, path: str) -> bool:
        return path in self.text and path.startswith(self.tests[0]) and path.endswith(self.tests[1])

    def is_folder(self, folder: str) -> bool:
        return any(_folder(path) == folder for path in self.text if self.is_source(path))


def lot(name: str) -> str:
    return hashlib.sha256(f"1223:{name}".encode()).hexdigest()


def _folder(path: str) -> str:
    return PurePosixPath(path).parent.as_posix()


def load_keys(path: Path, repo: str, recorded: str | None = None) -> list[Key]:
    """The questions of one set. The bytes that are compared with the recorded digest are the ones that are read."""
    data = path.read_bytes()
    if recorded is not None and digest_of(data) != recorded:
        raise Refused(f"refused: {path.name} is not the recorded bytes")
    payload = json.loads(data)
    if payload.get("schema") != SCHEMA:
        raise ValueError(f"{path.name} is no set of keys")
    return [
        Key(
            repo,
            raw["id"],
            raw["kind"],
            raw["library"],
            raw["target"],
            raw["named"],
            raw["question"],
            tuple(
                Fact(
                    fact["relation"],
                    fact["from"],
                    fact["to"],
                    fact["answer"],
                    tuple(fact["aliases"]),
                    tuple(fact["also"]),
                    fact["scope"],
                    tuple(Line(line["path"], line["line"], line["text"]) for line in fact["proof"]),
                )
                for fact in raw["facts"]
            ),
            tuple((claim["claim"], tuple(claim["aliases"])) for claim in raw["forbidden"]),
            raw,
        )
        for raw in payload["cases"]
    ]


# --- what is wrong with a set -----------------------------------------------------------------------------------------------


def read_through(text: str) -> str:
    """Markdown as it reads: a link is its words."""
    return _LINK.sub(r"\1", text)


def _spelled(name: str, text: str) -> bool:
    """Whether a name stands in the text by itself, not as the start of a longer path or dotted name. A plain word such as `cart` proves nothing,
    so only names no one types by accident."""
    unusual = re.search(r"[_./#]|[a-z][A-Z]|\d", name)
    return bool(unusual) and re.search(rf"(?<![\w./]){re.escape(name)}(?![\w/]|\.\w)", text) is not None


def _type(target: str) -> str:
    if target.startswith("dep:"):
        return "library"
    if target.endswith((" relies-on", " used-by")):
        return "folder"
    return "decision" if re.fullmatch(r"ADR-\d+", target) else "file"


def _decision(name: str, project: Project) -> bool:
    return any(re.fullmatch(rf"(.*/)?{re.escape(name)}(?!\d)[^/]*\.md", path) for path in project.text)


def _target_wrong(key: Key, project: Project, practice: bool) -> Iterator[str]:
    kind, digits = _type(key.target), lot(key.target)
    allowed = {"history": {"file", "decision"}, "dependencies": {"folder", "library"}}.get(key.kind, {"file"})
    if kind not in allowed or key.library != (kind == "library"):
        yield f"a {key.kind} question about a {kind}, library {key.library}"
    if kind == "file" and not (project.is_source(key.target) and (key.kind != "history" or len(project.changes.get(key.target, ())) > 1)):
        yield "no such target, or not changed twice in the window"
    if kind == "folder" and not project.is_folder(key.target.rpartition(" ")[0]):
        yield "no such target"
    if kind == "decision" and not _decision(key.target, project):
        yield "no such target"
    share = PRACTICE if practice else SHARES[key.kind] if kind == "file" else "0123456789abcd"
    if digits[0] not in share:
        yield f"its lot begins with {digits[0]}, not one of {share}"
    if key.named != (int(digits[1], 16) % 2 == 0):
        yield "named does not follow from the second digit of its lot"

    place = key.target.removeprefix("dep:").removesuffix(" relies-on").removesuffix(" used-by")
    short = [PurePosixPath(place).name, PurePosixPath(place).stem]
    if kind == "folder":
        short += [".".join(PurePosixPath(place).parts[-n:]) for n in range(2, len(PurePosixPath(place).parts) + 1)]
    if not key.named:
        yield from (f"the question names its target ({name})" for name in dict.fromkeys((place, *short)) if _spelled(name, key.question))
    elif kind == "file" and int(digits[2], 16) % 2 == 0:
        if place not in key.question:
            yield "the question does not name its target by its path"
    elif not any(
        re.search(rf"(?<!\w){re.escape(name)}(?!\w)", key.question, re.IGNORECASE)
        for name in (place, *short, *_DEFINED.findall(project.text.get(place, "")))
    ):
        yield "the question does not name its target"


def _ends_wrong(fact: Fact, project: Project) -> Iterator[str]:
    """Whether both ends are what the relation says they are."""
    start, end = fact.start, fact.end
    files = {"imports": (start, end), "tests": (start, end), "member": (start,), "commit": (end,)}.get(fact.relation, ())
    if fact.relation in {"names", "declares", "locks"} or (fact.relation == "refers" and not _COMMIT.fullmatch(start)):
        files = (start,)
    yield from (f"no file {path}" for path in files if path not in project.text)
    if fact.relation in {"imports", "tests"} and project.is_test(start) != (fact.relation == "tests"):
        yield f"{start} is {'not a test' if fact.relation == 'tests' else 'a test'}"
    if fact.relation == "member":
        dotted = _folder(start).replace("/", ".")
        if end != _folder(start) and not (end and f".{dotted}".endswith(f".{end}")):
            yield f"{start} does not belong to {end}"
    if fact.relation == "depends":
        yield from (f"no folder {folder}" for folder in (start, end) if not project.is_folder(folder))
    if fact.relation == "commit" and start not in project.changes.get(end, ()):
        yield f"{start[:7]} is no change of {end} in the window"
    if fact.relation == "refers" and _COMMIT.fullmatch(start) and end not in project.subjects.get(start, ""):
        yield f"{start[:7]} does not mention {end}"
    if fact.relation in {"status", "replaces"}:
        decisions = (start,) if fact.relation == "status" else (start, end)
        yield from (f"no decision {name}" for name in decisions if not _decision(name, project))
    yield from (f"unknown commit {commit[:7]}" for commit in fact.also if commit not in project.subjects)


def _proof_wrong(fact: Fact, project: Project) -> Iterator[str]:
    if not fact.proof and not (fact.relation in {"member", "commit"} or (fact.relation == "refers" and _COMMIT.fullmatch(fact.start))):
        yield "no proof"
    for line in fact.proof:
        lines = project.text.get(line.path, "").split("\n")
        if not (0 < line.line <= len(lines) and lines[line.line - 1].strip() == line.text and line.text):
            yield f"{line.path}:{line.line} is not that line"
        if (fact.relation == "depends" and _folder(line.path) != fact.start) or (
            fact.relation in {"imports", "tests", "names", "refers", "declares", "locks"} and line.path != fact.start
        ):
            yield f"proved outside {fact.start}"
    if fact.relation == "status" and not any(fact.end.casefold() in read_through(line.text).casefold() for line in fact.proof):
        yield f"the proof does not say {fact.end}"


def _aliases_wrong(key: Key, fact: Fact, project: Project) -> Iterator[str]:
    if fact.answer not in {"from", "to"}:
        yield "no answer end"
        return
    if not fact.aliases:
        yield "no alias"
    spellings = [
        fact.found,
        fact.found.replace("/", "."),
        *(read_through(line.text) for line in fact.proof if fact.relation in {"status", "locks", "declares", "refers"}),
    ]
    names = Counter(PurePosixPath(path).name for path in project.text)
    file = [PurePosixPath(fact.found).name, PurePosixPath(fact.found).stem] if fact.found in project.text else []
    yield from (f"the question gives away {name}" for name in dict.fromkeys((*fact.aliases, *file)) if _spelled(name, key.question))
    if fact.relation == "member" and f"{_folder(fact.start)}/" in key.question:
        yield f"the question gives away {_folder(fact.start)}"
    if fact.relation == "refers" and fact.end.startswith("#"):
        spellings.append(f"issues/{fact.end[1:]} pull/{fact.end[1:]}")
    for alias in fact.aliases:
        commits = [commit for commit in (fact.start, *fact.also) if fact.relation == "commit"]
        exact = any(commit.startswith(alias) and len(alias) >= 7 for commit in commits)
        if not exact and not (alias and any(alias.casefold() in spelling.casefold() for spelling in spellings if not commits)):
            yield f"{alias} does not spell {fact.found[:7] if commits else fact.found}"
        elif not commits and "/" not in alias and names[alias] > 1:
            yield f"{names[alias]} files are called {alias}"


def _facts_wrong(key: Key, project: Project) -> Iterator[str]:
    if not 2 <= len(key.facts) <= 4:
        yield f"{len(key.facts)} facts, not 2 to 4"
    if len({(fact.relation, fact.start, fact.end) for fact in key.facts}) < len(key.facts):
        yield "the same fact twice"
    place = key.target.removesuffix(" relies-on").removesuffix(" used-by")
    for number, fact in enumerate(key.facts, start=1):
        if fact.relation not in RELATIONS[key.kind]:
            yield f"fact {number}: a {key.kind} question has no {fact.relation} fact"
            continue
        if fact.relation == "none":
            wrong = [] if fact.scope else ["no scope"]
            wrong += ["proof, aliases and answer must be empty"] if fact.proof or fact.aliases or fact.answer else []
        else:
            wrong = [*_ends_wrong(fact, project), *_proof_wrong(fact, project), *_aliases_wrong(key, fact, project)]
            concerned = {" relies-on": (fact.start,), " used-by": (fact.end,)}.get(key.target.removeprefix(place), (fact.start, fact.end))
            if place not in concerned and fact.relation not in {"refers", "declares", "locks"}:
                wrong.append("does not concern the target")
        yield from (f"fact {number}: {what}" for what in wrong)
    if not key.forbidden:
        yield "nothing forbidden"
    true = {alias.casefold() for fact in key.facts for alias in fact.aliases}
    yield from (
        f"the forbidden {alias} is also a true one" for _claim, aliases in key.forbidden for alias in aliases if alias.casefold() in true
    )


def check_keys(keys: Sequence[Key], project: Project, *, practice: bool = False) -> list[str]:
    """What is wrong with these keys, by question. Whether an answer is complete, and a question fair, is for the custodian to judge."""
    wrong: list[str] = []
    ids = Counter(key.id for key in keys)
    answers = Counter(frozenset((fact.relation, fact.start, fact.end) for fact in key.facts) for key in keys)
    commits = Counter(commit for key in keys for commit in {fact.start for fact in key.facts if fact.relation == "commit"})
    last: dict[tuple[str, str], str] = {}
    for key in keys:
        if key.kind not in RELATIONS:
            wrong.append(f"{key.id}: no kind {key.kind}")
            continue
        found = [*_target_wrong(key, project, practice), *_facts_wrong(key, project)]
        found += ["two questions have this id"] if ids[key.id] > 1 else []
        found += (
            ["another question asks for the same facts"] if answers[frozenset((f.relation, f.start, f.end) for f in key.facts)] > 1 else []
        )
        found += [f"{f.start[:7]} answers two questions" for f in key.facts if f.relation == "commit" and commits[f.start] > 1]
        line = (key.kind, _type(key.target))
        found += ["taken out of the order of the lots"] if lot(key.target) < last.get(line, "") else []
        last[line] = lot(key.target)
        wrong += [f"{key.id}: {what}" for what in found]
    return list(dict.fromkeys(wrong))


# --- the sealed sets --------------------------------------------------------------------------------------------------------


def draw(keys: Sequence[Key], struck: set[str]) -> tuple[list[Key], list[Key], list[str]]:
    """The free test's set, the paid one's, and what either lacks. A new lot decides, so no one chooses, and the free test is filled first.
    Libraries are asked about in the paid test only."""
    cp1: set[str] = set()
    cp3: set[str] = set()
    short: list[str] = []
    for repo in sorted({key.repo for key in keys}):
        for kind in RELATIONS:
            left = sorted(
                (key for key in keys if (key.repo, key.kind) == (repo, kind) and key.id not in struck),
                key=lambda key: hashlib.sha256(f"1223:set:{key.target}".encode()).hexdigest(),
            )
            libraries = [key.id for key in left if key.library]
            others = [key.id for key in left if not key.library]
            free, rest = others[: DRAWN["cp1"]], others[DRAWN["cp1"] :]
            half = DRAWN["cp3"] // 2
            paid = [*rest[:half], *libraries[:half]] if kind == "dependencies" else rest[: DRAWN["cp3"]]
            cp1.update(free)
            cp3.update(paid)
            short += [
                f"{repo} {kind}: {len(got)} of {DRAWN[name]} for {name}"
                for name, got in (("cp1", free), ("cp3", paid))
                if len(got) < DRAWN[name]
            ]
    return [key for key in keys if key.id in cp1], [key for key in keys if key.id in cp3], short


# --- the pinned projects ----------------------------------------------------------------------------------------------------


def git(root: Path, *args: str, given: str = "") -> str:
    """Never the caller's stdin: on Windows a child that inherits a pipe with a read pending waits for it."""
    return subprocess.run(
        ["git", "-c", "core.longpaths=true", "-c", "core.quotepath=off", "-C", str(root), *args],
        input=given.encode(),
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8", "replace")


def _sparse(root: Path) -> bool:
    return git(root, "config", "--type=bool", "--default=false", "--get", "core.sparseCheckout").strip() == "true"


def kept(root: Path, paths: set[str]) -> set[str]:
    """Those of the paths that this checkout would hold, by Git's own rules: all of them, unless it leaves some of the project out."""
    if not _sparse(root):
        return paths
    return {*git(root, "sparse-checkout", "check-rules", "-z", given="\0".join(paths)).split("\0")}


def pinned(root: Path, revision: str) -> dict[str, str]:
    """The files of this commit that the checkout would hold, each with Git's own id for its bytes."""
    listed = (entry.partition("\t") for entry in git(root, "ls-tree", "-r", "-z", revision).split("\0"))
    blobs = {path: row.split()[2] for row, _, path in listed if path and row.startswith("100")}
    held = kept(root, {*blobs})
    return {path: blob for path, blob in blobs.items() if path in held}


def staged(root: Path, revision: str) -> list[str]:
    """The index, where it does not list the pinned commit's files, also those that the checkout leaves out: each scan asks for that list."""
    return ["index"] if git(root, "diff-index", "--cached", "--name-only", "--ignore-submodules=none", revision) else []


def altered(root: Path, revision: str, seen: Iterable[str] = ()) -> list[str]:
    """The files of the checkout that are not the pinned commit's, by their bytes: Git's own word for it can be switched off file by file.
    HEAD is named where it is another commit, or was one while a run went on, since the history that was read is HEAD's; so is the index."""
    head, wanted = (git(root, "rev-parse", f"{name}^{{commit}}").strip() for name in ("HEAD", revision))
    blobs = pinned(root, revision)
    base = Path(reachable_path(root.resolve(), room=0))  # some of Hadoop's paths are longer than Windows opens by default
    found = ((path.relative_to(base), path) for path in base.rglob("*") if path.is_file())
    there = {name.as_posix(): path for name, path in found if name.parts[0] != ".git"}
    changed = [path for path, blob in blobs.items() if path not in there or not is_blob(there[path].read_bytes(), blob)]
    return [*(["HEAD"] if {head, *seen} != {wanted} else []), *staged(root, revision), *sorted([*changed, *(there.keys() - blobs.keys())])]


def checkout(manifest: Mapping[str, Any], repo: str, repository: Path) -> Path:
    """The pinned commit with its history, holding only the pinned paths. It borrows the objects of the repository it comes from, and is made
    once: one that has since changed is refused, not repaired."""
    source = manifest["sources"][repo]
    revision = source["revision"].removeprefix("git:")
    root = repository / manifest["work_dir"] / "trees" / repo
    if not (root / ".git").is_dir():
        common = git(repository / source["repository"], "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        root.mkdir(parents=True)
        git(root, "init", "-q")
        (root / ".git/objects/info/alternates").write_text(f"{common}/objects\n", encoding="utf-8", newline="\n")
        for setting in ("core.longpaths=true", "core.autocrlf=false", "maintenance.auto=false", "gc.auto=0"):
            git(root, "config", *setting.split("="))
        if source["paths"]:
            git(root, "sparse-checkout", "set", "--no-cone", *source["paths"])
        git(root, "checkout", "-q", "--detach", revision)
    rules = git(root, "sparse-checkout", "list").splitlines() if _sparse(root) else []
    if rules != source["paths"] or altered(root, revision):
        raise ValueError(f"{root} is not the pinned tree")
    return root


def open_project(manifest: Mapping[str, Any], repo: str, repository: Path) -> Project:
    source = manifest["sources"][repo]
    root = checkout(manifest, repo, repository)
    policy = FilePolicy(root)
    text = {}
    for path in policy.names()[0]:
        decision, data = policy.read(path, purpose=FilePurpose.INDEX)
        if decision.allowed and data is not None:
            text[path] = data.decode("utf-8", "replace").replace("\r\n", "\n")
    changes: dict[str, list[str]] = {}
    window = [f"--since={source['since']}"] if source["since"] else []
    listed = git(root, "log", "--first-parent", "-m", "--no-renames", "--name-only", "--format=%x00%H", *window, "--", *_paths(source))
    for entry in listed.split("\0")[1:]:
        commit, *names = filter(None, entry.split("\n"))
        for name in names:
            changes.setdefault(name, []).append(commit)
    subjects = dict(line.split("\t", 1) for line in git(root, "log", "--format=%H%x09%s").splitlines() if "\t" in line)
    return Project(text, changes, subjects, tuple(source["source"]), tuple(source["tests"]))


def _paths(source: Mapping[str, Any]) -> list[str]:
    return [path.strip("/") for path in source["paths"]] or ["."]
