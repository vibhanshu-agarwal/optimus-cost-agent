"""Plan 12.23 CP1: a folder as the project map sees it, read through the product's own file rules.

The product's adapter comes with CP2; this one serves the scale run and the free comparison and has no unsaved files to report.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Sequence
from pathlib import Path

from optimus.context.memory_workspace import head_commit
from optimus.guardrails.file_policy import FilePolicy, FilePurpose, reachable_path


class Rules:
    def __init__(self, root: Path) -> None:
        self._policy = FilePolicy(root)
        self.admits, self.may_name = self._policy.admitter(), self._policy.name_admitter()

    def names(self, check: Callable[[], None]) -> tuple[Sequence[str], int]:
        return self._policy.names(check)

    def read(self, path: str, max_bytes: int) -> bytes | None:
        decision, data = self._policy.read(path, purpose=FilePurpose.AUTOMATIC, max_bytes=max_bytes)
        return data if decision.allowed else b"" if decision.reason == "excluded.empty" else None


class SavedFolder:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()

    def place(self, path: str) -> str:
        return reachable_path(self.root.joinpath(*path.split("/")) if path else self.root)

    def reader(self) -> Rules:
        return Rules(self.root)

    def head(self) -> str:
        return head_commit(self.root) or ""

    def unsaved(self) -> Collection[str]:
        return ()
