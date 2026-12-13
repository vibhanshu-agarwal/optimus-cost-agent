"""The Gateway's accounting configuration (Plan 12.8; ADR-032). Neutral: the launch gate binds its digest for approval,
the parent signs the accounting literal into the Gateway's manifest, and the Gateway composes the same literal itself
and reads the configuration.

The file `<config_root>/accounting/gateway-accounting.json` holds only non-secret facts: the Postgres endpoint,
database, role, connect timeout and the name of the password's entry in the Gateway-owned keyring namespace. No
password, DSN with a password, or other credential is ever accepted in it. Its absence means accounting is off: capture
still accumulates locally and nothing changes for an existing launch approval.

Plan 12.9 (ADR-034): an operator override of the savings-report reference prices, `savings-references.yaml` beside it,
is bound by the same literal, so the launch approves its exact bytes and a changed file refuses to start. Without the
override the literal is unchanged; without the configuration the override has nothing to configure and is ignored.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path

CONFIG_NAME = "gateway-accounting.json"
REFERENCES_NAME = "savings-references.yaml"
SECURITY_LITERAL_NAME = "_accounting_config"  # not an environment variable, like binding's "_model_registry"
KEYRING_SERVICE = "optimus-gateway-accounting"  # the Gateway's own namespace, apart from approvals and credentials
_MAX_BYTES = 16 * 1024
_MAX_REFERENCES_BYTES = 64 * 1024
_KEYS = frozenset({"schema_version", "host", "port", "database", "user", "credential_name", "connect_timeout_seconds"})
_NAME = re.compile(r"[A-Za-z0-9_.@:/-]{1,128}")
_HOST = re.compile(r"[A-Za-z0-9.:-]{1,253}")


class AccountingConfigError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


@dataclass(frozen=True)
class AccountingConfig:
    host: str
    port: int
    database: str
    user: str
    credential_name: str
    connect_timeout_seconds: int


def accounting_root(config_root: Path) -> Path:
    return config_root / "accounting"


def _file_bytes(path: Path, limit: int) -> bytes | None:
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise AccountingConfigError("not_a_regular_file")
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:  # #726: named, never its contents
        raise AccountingConfigError("read_failed", f"cannot read {path.name}") from exc
    if len(data) > limit:
        raise AccountingConfigError("too_large")
    return data


def _config_bytes(root: Path) -> bytes | None:
    return _file_bytes(root / CONFIG_NAME, _MAX_BYTES)


def config_literal(root: Path) -> str | None:
    """The approval literal of the configuration's exact bytes (and its reference override's, when there is one), or
    None when there is no configuration."""
    return read_with_references(root)[0]


def _literal(data: bytes, references: bytes | None) -> str:
    literal = "accounting-config:sha256:" + hashlib.sha256(data).hexdigest()
    return literal if references is None else literal + "+savings-references:sha256:" + hashlib.sha256(references).hexdigest()


def read(root: Path) -> tuple[str | None, AccountingConfig | None, str | None]:
    """One captured read: the literal and the parsed configuration of the same bytes, so what is verified is what is
    used (Checkpoint B finding 2). Returns (literal, config, refusal code); all None when there is no file."""
    return read_with_references(root)[:3]  # type: ignore[return-value]


def read_with_references(root: Path) -> tuple[str | None, AccountingConfig | None, str | None, bytes | None]:
    """`read`, plus the reference override's bytes that the same literal binds (None when absent or unused)."""
    data = _config_bytes(root)
    if data is None:
        return None, None, None, None
    references = _file_bytes(root / REFERENCES_NAME, _MAX_REFERENCES_BYTES)
    try:
        return _literal(data, references), _parse(data), None, references
    except AccountingConfigError as exc:
        return _literal(data, references), None, exc.code, references


def accounting_literal(root: Path, config: str | None) -> str:
    """What the Gateway's manifest binds: its accounting root and the approved configuration literal (or none)."""
    return json.dumps({"config": config, "root": str(root.resolve())}, sort_keys=True, separators=(",", ":"))


def load(root: Path) -> AccountingConfig | None:
    """The validated configuration, or None when there is none. Anything that is not exactly the documented non-secret
    shape is refused, so a password can never be read from it."""
    data = _config_bytes(root)
    return None if data is None else _parse(data)


def _parse(data: bytes) -> AccountingConfig:
    try:
        document = json.loads(data)
    except ValueError, UnicodeDecodeError:
        raise AccountingConfigError("malformed") from None
    if not isinstance(document, dict) or set(document) != _KEYS or document["schema_version"] != 1:
        raise AccountingConfigError("schema")
    host, port, database, user, name, timeout = (
        document[k] for k in ("host", "port", "database", "user", "credential_name", "connect_timeout_seconds")
    )
    if not (isinstance(host, str) and _HOST.fullmatch(host)) or not (type(port) is int and 0 < port < 65536):
        raise AccountingConfigError("endpoint")
    if not all(isinstance(v, str) and _NAME.fullmatch(v) for v in (database, user, name)):
        raise AccountingConfigError("names")
    if not (type(timeout) is int and 1 <= timeout <= 60):
        raise AccountingConfigError("timeout")
    return AccountingConfig(host, port, database, user, name, timeout)
