"""`optimus-trust memory-setup` (Plan 12.10 Task 2; ADR-037): the one-time terminal step that opts a machine into the context index.
`--store` (Plan 12.11; ADR-042) does the same for the memory store: a separate resource, password and approval.

It is the only place the embedding artifact is downloaded and the index password is created: never an agent launch, never a
startup prompt. The password goes straight to the Gateway's keyring namespace and only its hash reaches a file. Nothing here starts
a container; the ACP host does that from what this writes. The feature stays off until the operator approves the new configuration.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shutil
from collections.abc import Callable
from importlib import resources
from pathlib import Path
from typing import Any

from optimus_security.memory_index_config import (
    ACL_NAME,
    ARTIFACTS_NAME,
    CONFIG_NAME,
    KEYRING_SERVICE,
    MemoryIndexConfigError,
    acl_text,
    artifact_digest,
    memory_index_root,
    read,
)
from optimus_security.memory_store_config import ACL_NAME as STORE_ACL_NAME
from optimus_security.memory_store_config import CONFIG_NAME as STORE_CONFIG_NAME
from optimus_security.memory_store_config import KEYRING_SERVICE as STORE_KEYRING_SERVICE
from optimus_security.memory_store_config import MemoryStoreConfigError, memory_store_root
from optimus_security.memory_store_config import acl_text as store_acl_text
from optimus_security.memory_store_config import read as read_store

_DEFAULTS = "memory_index_defaults.json"
_CREDENTIAL_PREFIX = "redis-password"  # the name every config used before #526; such configs keep reading it as written


def _new_credential_name() -> str:
    """A fresh keyring entry for every setup (#526): two config roots, or a root set up again after its configuration was moved
    away, never overwrite or remove each other's password. Readers use the name the configuration records."""
    return f"{_CREDENTIAL_PREFIX}:{secrets.token_hex(16)}"


# Exactly what the configured digest covers and what is proved to load offline. A wildcard also fetches files outside the digest.
_ALLOWED_ARTIFACT_FILES = ("config.json", "model_optimized.onnx", "special_tokens_map.json", "tokenizer.json", "tokenizer_config.json")


class MemorySetupError(RuntimeError):
    """A setup step that could not finish, with what to do next. Carries no secret."""


_SETUP_LOCK = "memory-setup.lock"
_SETUP_LOCK_SECONDS = 10.0  # another setup holds it only for one keyring write


def _store_password(keyring_backend: Any, service: str, credential: str, password: str, *, lock_root: Path) -> None:
    """Write one setup's password while holding a lock every setup for this OS user shares (#529). keyring's Windows backend
    reads a slot shared by the whole service and then rewrites it, so of two unserialized setups only the later write could
    survive. `lock_root` is the per-user runtime root, never a config root: two config roots must take the same lock."""
    from optimus.context import memory_recovery  # here, not at import: a launch imports this module for its defaults

    lock = lock_root / "locks" / _SETUP_LOCK
    stored = False
    try:
        with memory_recovery._file_lock(lock, wait=_SETUP_LOCK_SECONDS, code="MEMORY_SETUP_BUSY", fault_code="MEMORY_SETUP_LOCK_FAILED"):
            try:
                keyring_backend.set_password(service, credential, password)
            except Exception as exc:  # noqa: BLE001 - any backend failure stops setup before a file claims a credential exists
                raise MemorySetupError(f"The OS keyring refused the password ({type(exc).__name__}); nothing was configured.") from None
            stored = True
    except memory_recovery.RecoveryError as refused:
        if refused.code == "MEMORY_SETUP_LOCK_FAILED":
            raise MemorySetupError(f"The password was not stored: {refused.message} Nothing was configured.") from None
        raise MemorySetupError(
            "Another memory setup is storing its password; nothing was configured. Run this again in a moment."
        ) from None
    except OSError as exc:
        what = "was stored, but releasing the setup lock" if stored else "was not stored: the setup lock"
        raise MemorySetupError(f"The password {what} {lock} failed (errno {exc.errno}); nothing was configured. Run this again.") from None


def shipped_defaults() -> dict[str, Any]:
    """The configured resource and embedding artifact. Models are configuration (ADR-025), so this file is their only source."""
    data: dict[str, Any] = json.loads(resources.files("optimus.context").joinpath(_DEFAULTS).read_text(encoding="utf-8"))
    for field in ("revision", "artifact_sha256"):  # digests are written `hex:<digest>` in tracked files
        data["embedding"][field] = data["embedding"][field].removeprefix("hex:")
    return data


def huggingface_download(*, repository: str, revision: str, target: Path) -> None:
    try:
        from huggingface_hub import snapshot_download
    except ImportError as exc:
        raise MemorySetupError("The memory packages are not installed. Install the `memory` extra, then run this again.") from exc
    snapshot_download(repo_id=repository, revision=revision, local_dir=target, allow_patterns=list(_ALLOWED_ARTIFACT_FILES))


def _atomic_write(path: Path, data: bytes, *, mode: int) -> None:
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "wb") as handle:
        handle.write(data)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def describe(defaults: dict[str, Any], root: Path) -> str:
    embedding = defaults["embedding"]
    return (
        f"  Download once: {embedding['model']} from {embedding['source']} at revision {embedding['revision']}, "
        f"licence {embedding['licence']}, about {defaults['artifact_megabytes']} MB.\n"
        f"  Folder: {root}.\n"
        f"  Keyring: one generated password in {KEYRING_SERVICE}.\n"
        f"  Docker, at the next approved launch: container {defaults['container']}, volume {defaults['volume']}, "
        f"{defaults['host']}:{defaults['port']}, up to {defaults['maxmemory_mb']} MB, image {defaults['image']}.\n"
        "  No model is called. Nothing runs until you approve the launch again."
    )


def run_setup(
    config_root: Path,
    *,
    keyring_backend: Any,
    confirm: Callable[[str], bool],
    lock_root: Path,
    download: Callable[..., None] = huggingface_download,
    defaults: dict[str, Any] | None = None,
) -> Path:
    """Write the configuration, or return it when one is already here. A rerun never replaces a working password."""
    root = memory_index_root(config_root)
    try:
        literal, _config, refusal = read(root)
    except MemoryIndexConfigError as exc:
        raise MemorySetupError(f"The existing memory configuration cannot be read ({exc.code}). Move it aside and run this again.") from exc
    if refusal is not None:
        raise MemorySetupError(f"The existing memory configuration is not usable ({refusal}). Move it aside and run this again.")
    if literal is not None:
        return root / CONFIG_NAME
    settings = shipped_defaults() if defaults is None else defaults
    if not confirm(describe(settings, root)):
        raise MemorySetupError("Setup was not confirmed; nothing was changed.")

    embedding = settings["embedding"]
    root.mkdir(parents=True, exist_ok=True)
    artifact = root / ARTIFACTS_NAME / embedding["artifact_directory"]
    if artifact.exists():  # an earlier attempt's files would be hashed as part of this one
        shutil.rmtree(artifact)
    artifact.mkdir(parents=True)
    download(repository=embedding["repository"], revision=embedding["revision"], target=artifact)
    found = artifact_digest(_content_only(artifact))
    if found != embedding["artifact_sha256"]:
        shutil.rmtree(artifact, ignore_errors=True)  # a rerun clears anything this could not
        raise MemorySetupError(f"The downloaded artifact's digest is {found}, not the configured one; nothing was configured.")

    password, credential = secrets.token_urlsafe(32), _new_credential_name()
    _store_password(keyring_backend, KEYRING_SERVICE, credential, password, lock_root=lock_root)
    acl = acl_text(settings["user"], hashlib.sha256(password.encode("utf-8")).hexdigest()).encode("utf-8")
    # The container's own user reads this bind mount, and it holds only the hash of a generated high-entropy password.
    _atomic_write(root / ACL_NAME, acl, mode=0o644)
    config = {
        "schema_version": 1,
        "resource": f"optimus-memory-{secrets.token_hex(8)}",
        "image": settings["image"],
        "container": settings["container"],
        "volume": settings["volume"],
        "host": settings["host"],
        "port": settings["port"],
        "user": settings["user"],
        "credential_name": credential,
        "maxmemory_mb": settings["maxmemory_mb"],
        "acl_sha256": hashlib.sha256(acl).hexdigest(),
        "embedding": {
            key: embedding[key] for key in ("model", "source", "revision", "licence", "dimensions", "max_input_tokens", "artifact_sha256")
        },
    }
    _atomic_write(root / CONFIG_NAME, json.dumps(config, indent=2, sort_keys=True).encode("utf-8"), mode=0o600)
    return root / CONFIG_NAME


_STORE_DEFAULTS = "memory_store_defaults.json"


def shipped_store_defaults() -> dict[str, Any]:
    """The memory store's configured resource (Plan 12.11, ADR-042)."""
    data: dict[str, Any] = json.loads(resources.files("optimus.context").joinpath(_STORE_DEFAULTS).read_text(encoding="utf-8"))
    return data


def describe_store(defaults: dict[str, Any], root: Path) -> str:
    return (
        f"  Folder: {root}.\n"
        f"  Keyring: one generated password in {STORE_KEYRING_SERVICE}.\n"
        f"  Docker, at the next approved launch: container {defaults['container']}, volume {defaults['volume']}, "
        f"{defaults['host']}:{defaults['port']}, up to {defaults['maxmemory_mb']} MB (new saves stop at "
        f"{defaults['admission_ceiling_mb']} MB), image {defaults['image']}.\n"
        "  Memory lives only in that volume until the recovery export is on; losing the volume loses it.\n"
        "  Nothing is downloaded and no model is called. Nothing runs until you approve the launch again."
    )


def run_store_setup(
    config_root: Path,
    *,
    keyring_backend: Any,
    confirm: Callable[[str], bool],
    lock_root: Path,
    defaults: dict[str, Any] | None = None,
) -> Path:
    """`memory-setup --store`: write the memory store's configuration, or return it when one is already here. The index's
    configuration is untouched. A rerun never replaces a working password, so accepted memory stays readable."""
    root = memory_store_root(config_root)
    try:
        literal, _config, refusal = read_store(root)
    except MemoryStoreConfigError as exc:
        raise MemorySetupError(
            f"The existing memory store configuration cannot be read ({exc.code}). Move it aside and run this again."
        ) from exc
    if refusal is not None:
        raise MemorySetupError(f"The existing memory store configuration is not usable ({refusal}). Move it aside and run this again.")
    if literal is not None:
        return root / STORE_CONFIG_NAME
    settings = shipped_store_defaults() if defaults is None else defaults
    if not confirm(describe_store(settings, root)):
        raise MemorySetupError("Setup was not confirmed; nothing was changed.")

    root.mkdir(parents=True, exist_ok=True)
    password, credential = secrets.token_urlsafe(32), _new_credential_name()
    _store_password(keyring_backend, STORE_KEYRING_SERVICE, credential, password, lock_root=lock_root)
    acl = store_acl_text(settings["user"], hashlib.sha256(password.encode("utf-8")).hexdigest()).encode("utf-8")
    _atomic_write(root / STORE_ACL_NAME, acl, mode=0o644)  # read by the container's user; it holds only the hash
    config = {
        "schema_version": 1,
        "resource": f"optimus-memory-store-{secrets.token_hex(8)}",
        "image": settings["image"],
        "container": settings["container"],
        "volume": settings["volume"],
        "host": settings["host"],
        "port": settings["port"],
        "user": settings["user"],
        "credential_name": credential,
        "maxmemory_mb": settings["maxmemory_mb"],
        "admission_ceiling_mb": settings["admission_ceiling_mb"],
        "acl_sha256": hashlib.sha256(acl).hexdigest(),
    }
    _atomic_write(root / STORE_CONFIG_NAME, json.dumps(config, indent=2, sort_keys=True).encode("utf-8"), mode=0o600)
    return root / STORE_CONFIG_NAME


def _content_only(artifact: Path) -> Path:
    """A download tool's own bookkeeping is not the artifact."""
    cache = artifact / ".cache"
    if cache.exists():
        for path in sorted(cache.rglob("*"), reverse=True):
            path.rmdir() if path.is_dir() else path.unlink()
        cache.rmdir()
    return artifact
