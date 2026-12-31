"""The secret-path rule (#385): one predicate shared by model-issued file access (the permission guard's
``deny.path.secret``) and automatic workspace context, so a secret file is never read for the model either way.

A path is secret when any component is a credential name (``.env``, ``.pypirc``, ``.netrc``, SSH keys,
``credentials``, ``token``, ``secrets``), an ``.env.*`` variant (``.env.local``, ``.env.production``), or a
``*.pem`` / ``*.key`` file. Components compare case-insensitively. Workspace file admission and guarded file access can exempt lowercase
Java token package components under the exact source roots approved in ADR-071.
"""

from __future__ import annotations

import ntpath
import re
from pathlib import Path, PurePosixPath

_SECRET_NAMES = frozenset({".env", ".pypirc", ".netrc", "id_rsa", "id_ed25519", "credentials", "token", "secrets"})


_JAVA_SOURCE_ROOTS = (("src", "main", "java"), ("src", "test", "java"))
_JAVA_IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
_JAVA_SOURCE_FILENAME = re.compile(r"(?:[A-Za-z_$][A-Za-z0-9_$]*|package-info)\.java")
_MODULE_COMPONENT = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_])?")


def is_secret_path(path: str, *, allow_java_token: bool = False) -> bool:
    """Whether any component of ``path`` (either separator style) names a secret or credential file."""
    text = path.replace("\\", "/")
    parts = PurePosixPath(text).as_posix().split("/")
    secret_parts = [(index, part) for index, part in enumerate(parts) if _is_secret_name(part.lower())]
    if not secret_parts:
        return False
    if not allow_java_token or any(part != "token" for _, part in secret_parts):
        return True
    # Only a plain relative spelling can qualify. A drive, alternate stream, or
    # normalized component cannot participate in the exception.
    if text != "/".join(parts) or any(ntpath.isreserved(part) or part in ("", ".", "..") for part in parts):
        return True
    if not _JAVA_SOURCE_FILENAME.fullmatch(parts[-1]):
        return True
    first_token = secret_parts[0][0]
    return not any(
        tuple(parts[start : start + 3]) in _JAVA_SOURCE_ROOTS
        and all(_MODULE_COMPONENT.fullmatch(part) for part in parts[:start])
        and all(_JAVA_IDENTIFIER.fullmatch(part) for part in parts[start + 3 : -1])
        for start in range(first_token - 2)
    )


def guarded_target_secret(target: Path, root: Path) -> bool:
    """Apply the exception to a workspace-relative target, retaining the absolute ancestor checks of the file guard."""
    try:
        relative = target.relative_to(root)
    except ValueError:
        return is_secret_path(target.as_posix())
    return is_secret_path(root.as_posix()) or is_secret_path(relative.as_posix(), allow_java_token=True)


def target_secret(target: Path, root: Path) -> bool:
    """Whether a resolved target is secret, judged from path metadata alone (its content is never opened). As with
    `runtime_tree.target_reserved`, a target inside the workspace is judged by its workspace-relative parts, so a
    workspace under an ancestor named like a secret keeps its files; a target outside it by its absolute parts."""
    try:
        relative = target.relative_to(root)
    except ValueError:
        return is_secret_path(target.as_posix())
    return is_secret_path(relative.as_posix())


def _is_secret_name(part: str) -> bool:
    return part in _SECRET_NAMES or part.startswith(".env.") or part.endswith((".pem", ".key"))
