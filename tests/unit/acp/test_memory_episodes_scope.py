"""Plan 12.16 Task 4: browse and purge follow the session's project registration, on real Git repositories and the real project
registry. Linked worktrees share the registration and its task history; a fork or a fresh registration sees only its own rows;
a same-ID registry restore keeps access. Recovery copies (and so a mapped restore), backups, exports and imports carry memory
items only, never episodes or outcome history, so after a mapped restore the rows stay with the source registration; an item
purge never reaches the archive."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from optimus.acp import memory_commands as mc
from optimus.acp.trusted_paths import resolve_workspace_identity
from optimus.context import authored_memory as am
from optimus.context.project_registry import ProjectRegistry
from optimus_gateway.memory_episode_archive import EpisodeArchive
from tests.unit.context.test_project_registry import _repos_template, repos  # noqa: F401 - the shared Git fixture and its template
from tests.unit.optimus_gateway.test_memory_episode_browse import PagedLedger
from tests.unit.optimus_gateway.test_memory_store_commit import store

REPOSITORY = Path(__file__).resolve().parents[3]


def _commands(service: Any, project: str) -> mc.MemoryCommands:
    def post(_settings: Any, *, timeout: float, path: str) -> Any:
        import time

        return lambda body: service.handle(body, deadline=time.monotonic() + 5)

    client = am.GatewayMemoryStore(object(), project=project, owner="host-1", post=post)  # type: ignore[arg-type]
    return mc.MemoryCommands(client, trusted=True, sanitize=lambda text: text, scope="s-1")


def _shown(commands: mc.MemoryCommands) -> set[str]:
    text = commands.run(mc.MemoryCommand("episodes"), block="command:1").text
    return {word.strip("`") for word in text.split() if word.strip("`").startswith("ep-")}


def test_the_archive_follows_the_registration(tmp_path: Path, repos: dict[str, Path]) -> None:  # noqa: F811
    registry = ProjectRegistry(tmp_path / "config")
    project = {name: registry.resolve(resolve_workspace_identity(path), create=True).project_id for name, path in repos.items()}
    service, _server, _ = store()
    ledger = PagedLedger()
    service._store._archive = EpisodeArchive(ledger)
    mine = ledger.add(project["origin"], 1)
    theirs = ledger.add(project["fork"], 2)

    assert _shown(_commands(service, project["origin"])) == {mine}
    assert _shown(_commands(service, project["worktree"])) == {mine}  # a linked worktree shares the registration
    assert _shown(_commands(service, project["fork"])) == {theirs}  # a fork has its own registration and rows
    assert _shown(_commands(service, project["clone"])) == set()  # a fresh registration starts empty

    snapshot = registry.snapshot()  # same-ID restore: the lost registry comes back, elsewhere, with the same project ids
    restored = ProjectRegistry(tmp_path / "restored")
    restored.restore(snapshot)
    again = restored.resolve(resolve_workspace_identity(repos["origin"]), create=False).project_id
    assert again == project["origin"] and _shown(_commands(service, again)) == {mine}


def test_a_purge_through_one_registration_never_reaches_another(tmp_path: Path, repos: dict[str, Path]) -> None:  # noqa: F811
    registry = ProjectRegistry(tmp_path / "config")
    origin = registry.resolve(resolve_workspace_identity(repos["origin"]), create=True).project_id
    fork = registry.resolve(resolve_workspace_identity(repos["fork"]), create=True).project_id
    service, _server, _ = store()
    ledger = PagedLedger()
    service._store._archive = EpisodeArchive(ledger)
    theirs = ledger.add(fork, 1)
    asked = _commands(service, origin).run(mc.MemoryCommand("episode_purge", episode=theirs), block="command:1")
    assert asked.confirm is None and "No episode" in asked.text  # the other registration's episode does not exist here
    assert ledger.rows[(fork, "sess-1", 1)]["summary"] is not None


_COPIES = ("memory_recovery.py", "memory_backups.py", "memory_import.py")


@pytest.mark.parametrize("module", _COPIES)
def test_copies_never_name_the_archive_or_outcome_history(module: str) -> None:
    """Recovery copies, backups and imports read and write memory items only: no episode or outcome operation appears in them."""
    source = (REPOSITORY / "src" / "optimus" / "context" / module).read_text(encoding="utf-8")
    tree = ast.parse(source)
    called = {node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
    assert not called & {"episodes", "episode", "purge_episode", "episode_status", "record_outcome", "outcomes", "outcomes_at"}
    # nor named as a route operation (`store.call("episodes")`, `{"op": "outcomes"}`): CP2 review 1, finding 11
    named = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}
    assert not named & {"episodes", "episode", "episode_purge", "episode_status", "record_outcome", "outcomes"}


def test_an_item_purge_never_reaches_the_archive() -> None:
    """`/forget --purge` runs the store's item purge, which holds no archive handle: only the episode operations use it."""
    source = (REPOSITORY / "src" / "optimus_gateway" / "memory_store.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    users = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
             and any(isinstance(n, ast.Attribute) and n.attr == "_archive" for n in ast.walk(node))}
    assert users == {"__init__", "_op_checkpoint", "_op_episode_status", "episode_compare", "episodes", "episode_held",
                     "_op_episode_purge"}
