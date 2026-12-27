"""A memory slot for the agent-run ACP scenario suite (#748, Plan 12.16 Task 5): a prepared slot that also has a memory store
and a usage ledger, so `/memory`, the plaintext task history and its purge can be driven end to end.

`add-memory` turns an approved-or-not slot into a memory slot, once:
  - the memory store's configuration under the slot's own config root, written by the product's own setup
    (optimus.acp.memory_setup.run_store_setup) with this slot's own container, volume and port, never the shipped
    `optimus-memory-store-redis` on 6394 that an operator's own setup uses; the launch creates and starts that container;
  - the usage ledger's configuration (optimus_security.accounting_config) for this slot's own Postgres;
  - one generated password for each in the Gateway's own keyring namespaces (an OS keyring write: run it only with the
    operator's release); nothing else is written to the keyring and no password reaches a file or a command line;
  - "features" in slot.json, so the suite gives this slot only the scenarios that need both.
The approval binds both configurations, so the operator runs the slot's approve.cmd again afterwards.

`ledger up` starts the slot's Postgres (created on first use, its volume kept so the ledger's history stays consistent with the
memory store's, which the launch also keeps); `ledger down` stops it. The password reaches the container through its
environment (docker run -e NAME), read from the keyring, so it is never on a command line. Docker keeps that environment in
the container's configuration (`docker inspect` shows it) until remove-memory removes the container: accepted for this
throwaway, loopback-only, slot-owned test ledger (Codex CP3 review, new 5), never for a shared or production database.
Every ledger action first checks, in one inspection, that the container it touches is this slot's own: its pinned image,
its one loopback port and its volume; anything else, or an inspection that fails for another reason than "no such object",
is refused.

Removing a memory slot is manual and operator-checked (no command: Codex CP3 resume #1, major 3). With the operator's release:
`docker inspect` each of acp-suite-memory-slot<N> and acp-suite-ledger-slot<N> and confirm the image, the one 127.0.0.1 port
and the volume match the slot's configuration; `docker rm -f` them and `docker volume rm` their two volumes; delete the two
keyring entries the slot's memory-store.json and gateway-accounting.json name (only names add-memory made: a fresh
`redis-password-...`/`memory-store-...` credential and `acp-suite-ledger-...`); then remove both configuration folders and
"features" from slot.json, and run approve.cmd again.

`add-dependency` (Plan 12.17 Task 6) gives a slot the dependency policy and the fixture Gateway's inputs (see add_dependency);
it writes no keyring entry and starts nothing. With `--reader` (Task 7) it also commits a reader control's files (a synthetic
workspace pom.xml) onto the slot's seed, so every run starts from them.

`add-index` (Plan 12.17 Task 7) gives a slot its own context index configuration, written by the product's own setup
(optimus.acp.memory_setup.run_setup) with this slot's own container, volume and port, never the shipped ones. The embedding
artifact is copied from a local directory the operator names and its digest is checked against the configured one, so nothing
is downloaded. It writes one keyring entry (the index password): run it only with the operator's release. The launch creates
and starts the index container; the approval binds the configuration, so approve.cmd runs again afterwards.

`add-shop` (Plan 12.22 v2 Task 11) commits a made-up shop onto the slot's seed, more code than a context pack holds, so an indexed
turn has something left to list in one line. It writes no keyring entry; run it before the slot is approved.

Usage: python -m tests.support.acp_memory_slot add-memory <slot-dir>
       python -m tests.support.acp_memory_slot ledger up|down <slot-dir>
       python -m tests.support.acp_memory_slot add-dependency <slot-dir> --policy F --corpus F --bodies DIR [--control F ...]
                                                                [--reader F]
       python -m tests.support.acp_memory_slot add-index <slot-dir> --artifact DIR
       python -m tests.support.acp_memory_slot add-shop <slot-dir>
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from tests.support.acp_suite_slot import _GIT_IDENTITY, SEED_FILES, SLOT_INDEXES, Slot, SlotError, git

MEMORY_FEATURES = ("memory_store", "usage_ledger")  # what add-memory provisions; other features have their own steps

LEDGER_IMAGE = "postgres@sha256:f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"  # postgres:16-alpine, pinned
LEDGER_DATABASE = "acpsuite"
LEDGER_USER = "acpsuite"


def slot_index(slot: Slot) -> int:
    """The prepared slot's number; a hand-written slot is refused, so derived ports never reach a shipped one (6394)."""
    index, rest = divmod(slot.gateway_port - 18851, 10)
    if rest or index not in SLOT_INDEXES or slot.stub_port != slot.gateway_port + 8:
        raise SlotError(f"{slot.root} is not a prepared slot (Gateway 18851+10N, stub +8, N 1-7)")
    return index


def memory_port(slot: Slot) -> int:
    slot_index(slot)
    return slot.gateway_port + 2  # inside the slot's own range: Gateway 18851+10N, stub 18859+10N


def index_port(slot: Slot) -> int:
    slot_index(slot)
    return slot.gateway_port + 4


def ledger_port(slot: Slot) -> int:
    slot_index(slot)
    return slot.gateway_port + 3


def names(slot: Slot) -> dict[str, str]:
    index = slot_index(slot)
    return {
        "memory_container": f"acp-suite-memory-slot{index}",
        "memory_volume": f"acp-suite-memory-slot{index}-data",
        "ledger_container": f"acp-suite-ledger-slot{index}",
        "ledger_volume": f"acp-suite-ledger-slot{index}-data",
    }


def add_memory(slot: Slot, *, keyring_backend: Any) -> dict[str, Any]:
    """Write both configurations and their two keyring entries, then mark the slot. Refuses a slot that already has either."""
    from optimus.acp.memory_setup import run_store_setup, shipped_store_defaults
    from optimus.acp.operator_paths import resolve_trusted_operator_roots
    from optimus_security.accounting_config import CONFIG_NAME, KEYRING_SERVICE, accounting_root
    from optimus_security.memory_store_config import memory_store_root

    if set(slot.features):
        raise SlotError(f"{slot.root} already has features {list(slot.features)}")
    accounting = accounting_root(slot.config_root) / CONFIG_NAME
    if memory_store_root(slot.config_root).exists() or accounting.exists():
        raise SlotError(f"{slot.config_root} already holds a memory store or ledger configuration")
    label = names(slot)
    defaults = {
        **shipped_store_defaults(),
        "container": label["memory_container"],
        "volume": label["memory_volume"],
        "port": memory_port(slot),
    }
    lock_root = resolve_trusted_operator_roots(platform_name=sys.platform).approval_runtime_root
    store = run_store_setup(
        slot.config_root, keyring_backend=keyring_backend, confirm=lambda _description: True, lock_root=lock_root, defaults=defaults
    )
    credential = f"acp-suite-ledger-{secrets.token_hex(8)}"
    keyring_backend.set_password(KEYRING_SERVICE, credential, secrets.token_urlsafe(32))
    accounting.parent.mkdir(parents=True, exist_ok=True)
    accounting.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "host": "127.0.0.1",
                "port": ledger_port(slot),
                "database": LEDGER_DATABASE,
                "user": LEDGER_USER,
                "credential_name": credential,
                "connect_timeout_seconds": 5,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    data = json.loads((slot.root / "slot.json").read_text(encoding="utf-8"))
    data["features"] = sorted({*data.get("features", []), *MEMORY_FEATURES})
    (slot.root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {
        "memory_store": str(store),
        "accounting": str(accounting),
        "memory_port": memory_port(slot),
        "ledger_port": ledger_port(slot),
        **label,
    }


DEPENDENCY_PREFIX = "OPTIMUS_GATEWAY_DEPENDENCY_"
TOOL_REDIS = "OPTIMUS_GATEWAY_TOOL_REDIS_URL"


def _owner_only(path: Path) -> None:
    """Replace a configuration file's DACL with a protected owner-only one (POSIX: 0600), as the launch gate requires
    (launch_gate._validate_windows_permissions). A slot under C:\\worktrees otherwise inherits that folder's ACL
    (Authenticated Users and others), and the approval refuses with CONFIG_FILE_PERMISSIONS_TOO_OPEN."""
    from evidence_handoff.redaction.private_files import PrivateFileError, apply_restrictive_permissions

    try:
        apply_restrictive_permissions(path)
    except PrivateFileError as exc:
        raise SlotError(f"{path.name} could not be made owner-only ({exc})") from exc


def _reader_files(reader: Path) -> dict[str, str]:
    """A reader control's workspace files: relative paths that the prepared seed does not already hold, each with its text."""
    from tests.support.acp_scenarios import _workspace_path

    data = json.loads(reader.read_text(encoding="utf-8"))
    files = data.get("payload", {}).get("files") if isinstance(data, dict) and data.get("kind") == "reader" else None
    if not (isinstance(files, dict) and files and all(_workspace_path(p) and isinstance(t, str) for p, t in files.items())):
        raise SlotError(f"{reader.name} is not a reader control with workspace files")
    if set(files) & set(SEED_FILES):
        raise SlotError(f"{reader.name} would replace a prepared seed file: {sorted(set(files) & set(SEED_FILES))}")
    return files


def _commit_seed(slot: Slot, files: dict[str, str], label: str) -> str:
    """Files onto the seed in place: the approval binds the folder, so it is never recreated (acp_suite_slot). Returns the new seed."""
    slot.verify_checkout()
    slot.reset_workspace()
    for rel, text in files.items():
        target = slot.workspace.joinpath(*rel.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))
    git(["add", "--", *files], slot.workspace)
    git([*_GIT_IDENTITY, "commit", "-q", "-m", f"seed: {label}"], slot.workspace)
    return git(["rev-parse", "HEAD"], slot.workspace)


def shop_files() -> dict[str, str]:
    """Eight zones of a made-up shop, twelve steps each: over 70 KB in functions that all answer one question."""

    def step(zone: int, number: int) -> str:
        lines = "".join(
            f'    price += order["lines"][{line}]["weight"] * {zone * 100 + number * 10 + line}  # rate band {line} of zone {zone}\n'
            for line in range(8)
        )
        return (
            f"def delivery_price_zone_{zone}_step_{number}(order, price=0):\n"
            f'    """Works out step {number} of the delivery price of an order sent to zone {zone}."""\n{lines}    return price\n'
        )

    return {f"shop/zone_{zone}.py": "\n\n".join(step(zone, number) for number in range(1, 13)) for zone in range(1, 9)}


def add_shop(slot: Slot) -> dict[str, Any]:
    if slot.extra_seed:
        raise SlotError(f"{slot.root} already has files of its own on its seed")
    files = shop_files()
    data = json.loads((slot.root / "slot.json").read_text(encoding="utf-8"))
    data.update(seed_commit=_commit_seed(slot, files, "shop"), seed_files=files)
    (slot.root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"seed_files": sorted(files)}


def add_dependency(
    slot: Slot, *, policy: Path, corpus: Path, bodies: Path, controls: list[Path], reader: Path | None = None
) -> dict[str, Any]:
    """Plan 12.17 Task 6: the slot's dependency policy and the fixture Gateway's inputs, once. The policy (only
    OPTIMUS_GATEWAY_DEPENDENCY_* lines, and it must parse as on) and the tool-state Redis on the slot's own database go into
    .env.gateway; slot.json records the corpus and each control by the digest of its bytes, which every run checks."""
    import hashlib

    from optimus_security.dependency_policy import DependencyPolicy, parse_policy
    from tests.support.gateway_dependency_fixture import load_control

    if "dependency_fixture" in slot.features:
        raise SlotError(f"{slot.root} already has its dependency fixture")
    env_file = slot.config_root / ".env.gateway"
    existing = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
    if DEPENDENCY_PREFIX in existing or TOOL_REDIS in existing:
        raise SlotError(f"{env_file} already names a dependency policy or a tool-state Redis; nothing was changed")
    lines = [line.strip() for line in policy.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    values = dict(line.split("=", 1) for line in lines if "=" in line)
    if len(values) != len(lines) or not all(name.startswith(DEPENDENCY_PREFIX) for name in values):
        raise SlotError(f"{policy.name} must hold only {DEPENDENCY_PREFIX}*=value lines")
    if not isinstance(parsed := parse_policy(values), DependencyPolicy):
        raise SlotError(f"{policy.name} does not turn the dependency surface on: {parsed}")
    if not bodies.is_dir():
        raise SlotError(f"{bodies} is not a directory")

    def bound(path: Path) -> dict[str, str]:
        return {"path": str(path.resolve()), "sha256": "hex:" + hashlib.sha256(path.read_bytes()).hexdigest()}

    named = {load_control(path)[0]: bound(path) for path in controls}  # refuses a control that is not transport input
    if len(named) != len(controls):
        raise SlotError("two controls share a name")
    files = _reader_files(reader) if reader is not None else {}
    seed = _commit_seed(slot, files, reader.name) if files and reader is not None else slot.seed_commit
    tool_redis = slot.launch_env()["OPTIMUS_REDIS_URL"]  # the slot's own database on the one Redis a launch accepts
    env_file.parent.mkdir(parents=True, exist_ok=True)
    with env_file.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(("" if not existing or existing.endswith("\n") else "\n") + "\n".join([*lines, f"{TOOL_REDIS}={tool_redis}"]) + "\n")
    _owner_only(env_file)  # the approval checks this file's permissions before it parses it
    data = json.loads((slot.root / "slot.json").read_text(encoding="utf-8"))
    data["dependency_fixture"] = {"corpus": bound(corpus), "bodies": str(bodies.resolve()), "controls": named}
    if files:
        data["dependency_fixture"]["reader"] = bound(reader)  # type: ignore[arg-type]
        data["seed_commit"] = seed
        data["seed_files"] = files
    data["features"] = sorted({*data.get("features", []), "dependency_fixture"})
    (slot.root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"env_gateway": str(env_file), "tool_redis": tool_redis, "controls": sorted(named), "seed_files": sorted(files)}


def add_index(slot: Slot, *, keyring_backend: Any, artifact: Path) -> dict[str, Any]:
    """Plan 12.17 Task 7: the slot's own context index configuration and its one keyring entry, then mark the slot. The
    embedding artifact is copied from `artifact`; run_setup checks its digest against the configured one."""
    import shutil

    from optimus.acp.memory_setup import run_setup, shipped_defaults
    from optimus.acp.operator_paths import resolve_trusted_operator_roots
    from optimus_security.memory_index_config import memory_index_root

    if "context_index" in slot.features:
        raise SlotError(f"{slot.root} already has its context index")
    if memory_index_root(slot.config_root).exists():
        raise SlotError(f"{slot.config_root} already holds a context index configuration")
    if not artifact.is_dir():
        raise SlotError(f"{artifact} is not a directory")
    index = slot_index(slot)
    defaults = {
        **shipped_defaults(),
        "container": f"acp-suite-index-slot{index}",
        "volume": f"acp-suite-index-slot{index}-data",
        "port": index_port(slot),
    }

    def copy(*, repository: str, revision: str, target: Path) -> None:  # the configured artifact, already on this machine
        shutil.copytree(artifact, target, dirs_exist_ok=True)

    lock_root = resolve_trusted_operator_roots(platform_name=sys.platform).approval_runtime_root
    config = run_setup(
        slot.config_root, keyring_backend=keyring_backend, confirm=lambda _d: True, lock_root=lock_root, download=copy, defaults=defaults
    )
    data = json.loads((slot.root / "slot.json").read_text(encoding="utf-8"))
    data["features"] = sorted({*data.get("features", []), "context_index"})
    (slot.root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"config": str(config), "container": defaults["container"], "port": defaults["port"]}


def _ledger_state(slot: Slot, port: int) -> str:
    """One inspection decides the slot ledger's state (Codex CP3 resume #2, finding 1): "absent" only when Docker says no
    such object, "running" or "stopped" only for this slot's own container (its pinned image, one 127.0.0.1 port, its
    volume); a container of that name that is anyone else's, or an inspection that fails otherwise, raises."""
    label = names(slot)
    seen = _docker("inspect", "--type", "container", label["ledger_container"])
    if seen.returncode != 0:
        if "no such object" in (seen.stderr or "").lower() or "no such container" in (seen.stderr or "").lower():
            return "absent"
        raise SlotError(f"could not inspect {label['ledger_container']}: {(seen.stderr or '').strip()[:200]}")
    try:
        view = json.loads(seen.stdout)[0]
    except ValueError, IndexError, TypeError:
        raise SlotError(f"could not read {label['ledger_container']}'s inspection") from None
    config, host = view.get("Config") or {}, view.get("HostConfig") or {}
    ports = [(b.get("HostIp"), b.get("HostPort")) for bindings in (host.get("PortBindings") or {}).values() for b in bindings or []]
    volumes = [m.get("Name") for m in view.get("Mounts") or [] if m.get("Destination") == "/var/lib/postgresql/data"]
    if config.get("Image") != LEDGER_IMAGE or ports != [("127.0.0.1", str(port))] or volumes != [label["ledger_volume"]]:
        raise SlotError(f"a container named {label['ledger_container']} is not this slot's ledger; nothing was changed")
    return "running" if (view.get("State") or {}).get("Running") is True else "stopped"


def _docker(*args: str, env: dict[str, str] | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL, env=env
        )
    except (subprocess.TimeoutExpired, OSError) as exc:  # Codex CP3 resume #3, minor 2: callers handle one failure type
        raise SlotError(f"docker {args[0] if args else ''} failed: {type(exc).__name__}") from None


def ledger_up(slot: Slot, *, keyring_backend: Any, wait_seconds: float = 60.0) -> None:
    """Start the slot's Postgres, creating it (and its kept volume) on first use, and wait until it answers."""
    from optimus_security.accounting_config import KEYRING_SERVICE, accounting_root, load

    if "usage_ledger" not in slot.features:
        raise SlotError(f"{slot.root} has no usage ledger")
    config = load(accounting_root(slot.config_root))
    if config is None:
        raise SlotError(f"{slot.config_root} has no usage ledger configuration")
    if config.port != ledger_port(slot) or config.host != "127.0.0.1":
        raise SlotError(f"{slot.config_root}'s ledger is not this slot's own (127.0.0.1:{ledger_port(slot)})")
    label = names(slot)
    state = _ledger_state(slot, config.port)
    if state == "absent":
        password = keyring_backend.get_password(KEYRING_SERVICE, config.credential_name)
        if not password:
            raise SlotError("the ledger's keyring entry is missing; run add-memory again on a fresh slot")
        env = {**os.environ, "POSTGRES_PASSWORD": password}  # docker run -e NAME passes it from the environment, never argv
        created = _docker(
            "run",
            "-d",
            "--name",
            label["ledger_container"],
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            f"POSTGRES_USER={LEDGER_USER}",
            "-e",
            f"POSTGRES_DB={LEDGER_DATABASE}",
            "-p",
            f"127.0.0.1:{config.port}:5432",
            "--mount",
            f"type=volume,source={label['ledger_volume']},target=/var/lib/postgresql/data",
            LEDGER_IMAGE,
            env=env,
        )
        if created.returncode != 0:
            raise SlotError(f"the ledger container did not start: {created.stderr.strip()[:300]}")
    elif state == "stopped" and _docker("start", label["ledger_container"]).returncode != 0:
        raise SlotError("the ledger container did not start")
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if (
            _docker(
                "exec", label["ledger_container"], "pg_isready", "-q", "-h", "127.0.0.1", "-U", LEDGER_USER, "-d", LEDGER_DATABASE
            ).returncode
            == 0
        ):
            return
        time.sleep(1)
    raise SlotError("the ledger did not become ready")


def ledger_down(slot: Slot) -> None:
    """Stop the slot's Postgres, only once it is proven to be the slot's own (Codex CP3 resume #1, major 3)."""
    from optimus_security.accounting_config import accounting_root, load

    config = load(accounting_root(slot.config_root))
    label = names(slot)
    if config is None:
        raise SlotError(f"{slot.config_root} has no usage ledger configuration")
    if _ledger_state(slot, ledger_port(slot)) == "running" and _docker("stop", label["ledger_container"]).returncode != 0:
        raise SlotError(f"{label['ledger_container']} did not stop")  # a failed stop is never reported as cleaned up


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="acp_memory_slot", description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add-memory", help="Give a prepared slot its memory store and usage ledger (writes two keyring entries).")
    add.add_argument("root", type=Path)
    ledger = sub.add_parser("ledger", help="Start or stop the slot's Postgres.")
    ledger.add_argument("action", choices=("up", "down"))
    ledger.add_argument("root", type=Path)
    dep = sub.add_parser("add-dependency", help="Give a slot its dependency policy and the fixture Gateway's inputs (no keyring).")
    dep.add_argument("root", type=Path)
    dep.add_argument("--policy", type=Path, required=True)
    dep.add_argument("--corpus", type=Path, required=True)
    dep.add_argument("--bodies", type=Path, required=True)
    dep.add_argument("--control", type=Path, action="append", default=[])
    dep.add_argument("--reader", type=Path, default=None)
    idx = sub.add_parser("add-index", help="Give a slot its own context index configuration (writes one keyring entry).")
    idx.add_argument("root", type=Path)
    idx.add_argument("--artifact", type=Path, required=True)
    shop = sub.add_parser("add-shop", help="Commit more code than a context pack holds onto the slot's seed (no keyring).")
    shop.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    slot = Slot.load(args.root)
    if args.command == "add-shop":
        print(json.dumps(add_shop(slot), indent=2))
        return 0
    if args.command == "add-dependency":
        result = add_dependency(slot, policy=args.policy, corpus=args.corpus, bodies=args.bodies, controls=args.control, reader=args.reader)
        print(json.dumps(result, indent=2))
        print(f"operator: run {slot.root / 'approve.cmd'} again in an interactive terminal (the approval binds .env.gateway)")
        return 0
    import keyring

    if args.command == "add-index":
        print(json.dumps(add_index(slot, keyring_backend=keyring, artifact=args.artifact), indent=2))
        print(f"operator: run {slot.root / 'approve.cmd'} again in an interactive terminal (the approval binds the index configuration)")
    elif args.command == "add-memory":
        print(json.dumps(add_memory(slot, keyring_backend=keyring), indent=2))
        print(f"operator: run {slot.root / 'approve.cmd'} again in an interactive terminal (the approval binds both configurations)")
    elif args.action == "up":
        ledger_up(slot, keyring_backend=keyring)
    else:
        ledger_down(slot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
