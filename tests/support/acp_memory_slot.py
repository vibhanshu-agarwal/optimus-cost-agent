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
Every action first checks that the container it touches is this slot's own: its image, its one loopback port, its volume
(and for the memory store, the resource label the launch sets from the slot's own configuration); anything else is refused.

`remove-memory` undoes add-memory: it removes the slot's two containers and volumes, deletes its two keyring entries (an OS
keyring write: run it only with the operator's release) and both configurations, and clears the features; the operator runs
approve.cmd again afterwards.

Usage: python -m tests.support.acp_memory_slot add-memory <slot-dir>
       python -m tests.support.acp_memory_slot ledger up|down <slot-dir>
       python -m tests.support.acp_memory_slot remove-memory <slot-dir>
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

from tests.support.acp_suite_slot import FEATURES, SLOT_INDEXES, Slot, SlotError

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


def ledger_port(slot: Slot) -> int:
    slot_index(slot)
    return slot.gateway_port + 3


def names(slot: Slot) -> dict[str, str]:
    index = slot_index(slot)
    return {"memory_container": f"acp-suite-memory-slot{index}", "memory_volume": f"acp-suite-memory-slot{index}-data",
            "ledger_container": f"acp-suite-ledger-slot{index}", "ledger_volume": f"acp-suite-ledger-slot{index}-data"}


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
    defaults = {**shipped_store_defaults(), "container": label["memory_container"], "volume": label["memory_volume"], "port": memory_port(slot)}
    lock_root = resolve_trusted_operator_roots(platform_name=sys.platform).approval_runtime_root
    store = run_store_setup(slot.config_root, keyring_backend=keyring_backend, confirm=lambda _description: True, lock_root=lock_root,
                            defaults=defaults)
    credential = f"acp-suite-ledger-{secrets.token_hex(8)}"
    keyring_backend.set_password(KEYRING_SERVICE, credential, secrets.token_urlsafe(32))
    accounting.parent.mkdir(parents=True, exist_ok=True)
    accounting.write_text(json.dumps({"schema_version": 1, "host": "127.0.0.1", "port": ledger_port(slot), "database": LEDGER_DATABASE,
                                      "user": LEDGER_USER, "credential_name": credential, "connect_timeout_seconds": 5},
                                     indent=2, sort_keys=True) + "\n", encoding="utf-8")
    data = json.loads((slot.root / "slot.json").read_text(encoding="utf-8"))
    data["features"] = sorted(FEATURES)
    (slot.root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return {"memory_store": str(store), "accounting": str(accounting), "memory_port": memory_port(slot), "ledger_port": ledger_port(slot), **label}


def _owned(container: str, *, image: str, port: int, volume: str, target: str, label: str | None = None) -> bool | None:
    """None when no such container exists; True when it is exactly this slot's (image, one loopback port, its volume and, for
    the memory store, the resource label); False when a container of that name is someone else's."""
    seen = _docker("inspect", "--type", "container", container)
    if seen.returncode != 0:
        return None
    try:
        view = json.loads(seen.stdout)[0]
    except (ValueError, IndexError, TypeError):
        return False
    config, host = view.get("Config") or {}, view.get("HostConfig") or {}
    ports = [(b.get("HostIp"), b.get("HostPort")) for bindings in (host.get("PortBindings") or {}).values() for b in bindings or []]
    volumes = [m.get("Name") for m in view.get("Mounts") or [] if m.get("Destination") == target]
    labelled = label is None or (config.get("Labels") or {}).get("optimus.memory.resource") == label
    return config.get("Image") == image and ports == [("127.0.0.1", str(port))] and volumes == [volume] and labelled


def _docker(*args: str, env: dict[str, str] | None = None, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL,
                          env=env)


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
    owned = _owned(label["ledger_container"], image=LEDGER_IMAGE, port=config.port, volume=label["ledger_volume"],
                   target="/var/lib/postgresql/data")
    if owned is False:
        raise SlotError(f"a container named {label['ledger_container']} exists and is not this slot's ledger; nothing was changed")
    state = _docker("inspect", "--type", "container", "--format", "{{.State.Running}}", label["ledger_container"])
    if state.returncode != 0:
        password = keyring_backend.get_password(KEYRING_SERVICE, config.credential_name)
        if not password:
            raise SlotError("the ledger's keyring entry is missing; run add-memory again on a fresh slot")
        env = {**os.environ, "POSTGRES_PASSWORD": password}  # docker run -e NAME passes it from the environment, never argv
        created = _docker("run", "-d", "--name", label["ledger_container"], "-e", "POSTGRES_PASSWORD", "-e", f"POSTGRES_USER={LEDGER_USER}",
                          "-e", f"POSTGRES_DB={LEDGER_DATABASE}", "-p", f"127.0.0.1:{config.port}:5432",
                          "--mount", f"type=volume,source={label['ledger_volume']},target=/var/lib/postgresql/data", LEDGER_IMAGE, env=env)
        if created.returncode != 0:
            raise SlotError(f"the ledger container did not start: {created.stderr.strip()[:300]}")
    elif state.stdout.strip() != "true" and _docker("start", label["ledger_container"]).returncode != 0:
        raise SlotError("the ledger container did not start")
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if _docker("exec", label["ledger_container"], "pg_isready", "-q", "-h", "127.0.0.1", "-U", LEDGER_USER, "-d", LEDGER_DATABASE).returncode == 0:
            return
        time.sleep(1)
    raise SlotError("the ledger did not become ready")


def ledger_down(slot: Slot) -> None:
    _docker("stop", names(slot)["ledger_container"])


def remove_memory(slot: Slot, *, keyring_backend: Any) -> list[str]:
    """Remove everything add-memory made for this slot; returns what was removed."""
    import shutil

    from optimus_security.accounting_config import KEYRING_SERVICE as LEDGER_SERVICE
    from optimus_security.accounting_config import accounting_root, load
    from optimus_security.memory_store_config import KEYRING_SERVICE as STORE_SERVICE
    from optimus_security.memory_store_config import memory_store_root

    removed: list[str] = []
    label = names(slot)
    ledger = load(accounting_root(slot.config_root))
    store_path = memory_store_root(slot.config_root) / "memory-store.json"
    store = json.loads(store_path.read_text(encoding="utf-8")) if store_path.exists() else None
    with slot.lease():  # no run holds the slot while its resources go
        checks = [(label["memory_container"], label["memory_volume"], "/data", store["image"] if store else "", memory_port(slot),
                   store["resource"] if store else ""),
                  (label["ledger_container"], label["ledger_volume"], "/var/lib/postgresql/data", LEDGER_IMAGE, ledger_port(slot), None)]
        for container, volume, target, image, port, resource in checks:
            if _owned(container, image=image, port=port, volume=volume, target=target, label=resource) is False:
                raise SlotError(f"{container} exists and is not this slot's; nothing was removed")
        failed = False
        for container, volume, *_rest in checks:
            gone = _docker("rm", "-f", container).returncode == 0
            removed += [container] if gone else []
            dropped = _docker("volume", "rm", volume).returncode == 0
            removed += [volume] if dropped else []
            failed = failed or not dropped
        credentials = []
        if ledger is not None and ledger.credential_name.startswith("acp-suite-ledger-"):  # only a name add-memory made
            credentials.append((LEDGER_SERVICE, ledger.credential_name))
        if store is not None:
            credentials.append((STORE_SERVICE, store["credential_name"]))
        for service, name in credentials:
            try:
                keyring_backend.delete_password(service, name)
                removed.append(f"{service}/{name}")
            except Exception:  # noqa: BLE001 - an entry already gone is nothing to remove
                pass
        if failed:  # keep the configuration, so a retry still knows what this slot owns
            raise SlotError(f"some resources were not removed; the configuration is kept for a retry (removed: {removed})")
        for folder in (memory_store_root(slot.config_root), accounting_root(slot.config_root)):
            if folder.exists():
                shutil.rmtree(folder)
                removed.append(str(folder))
        data = json.loads((slot.root / "slot.json").read_text(encoding="utf-8"))
        data.pop("features", None)
        (slot.root / "slot.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="acp_memory_slot", description=(__doc__ or "").splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    add = sub.add_parser("add-memory", help="Give a prepared slot its memory store and usage ledger (writes two keyring entries).")
    add.add_argument("root", type=Path)
    remove = sub.add_parser("remove-memory", help="Undo add-memory (removes containers, volumes, two keyring entries, configs).")
    remove.add_argument("root", type=Path)
    ledger = sub.add_parser("ledger", help="Start or stop the slot's Postgres.")
    ledger.add_argument("action", choices=("up", "down"))
    ledger.add_argument("root", type=Path)
    args = parser.parse_args(argv)
    import keyring

    slot = Slot.load(args.root)
    if args.command == "add-memory":
        print(json.dumps(add_memory(slot, keyring_backend=keyring), indent=2))
        print(f"operator: run {slot.root / 'approve.cmd'} again in an interactive terminal (the approval binds both configurations)")
    elif args.command == "remove-memory":
        print(json.dumps(remove_memory(slot, keyring_backend=keyring), indent=2))
        print(f"operator: run {slot.root / 'approve.cmd'} again in an interactive terminal")
    elif args.action == "up":
        ledger_up(slot, keyring_backend=keyring)
    else:
        ledger_down(slot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
