"""Launch candidate resolution and authorization gate.

Plan 9.96, Task 4: The operator sees the complete display-safe effective
configuration and can author one exact durable or one-shot approval;
headless launch remains read-only.

Step 2: Two-phase config-root resolution. Before reading a custom
OPTIMUS_CONFIG_ROOT, validate file type, containment, symlink target,
owner/current-user accessibility, and platform permissions before parsing
.env.gateway. On POSIX, require current UID ownership and reject any
group/other permission bit (st_mode & 0o077). On Windows, inspect the DACL
through an injectable adapter.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from stat import S_ISREG
from typing import Any, Literal

from optimus.acp.launch_approvals import (
    LAUNCH_POLICY_COMPATIBILITY,
    ApprovalError,
    ApprovalMigrationProvenance,
    DiagnosticGrant,
    KeyringApprovalStore,
    compute_secret_fingerprint,
    compute_security_snapshot_digest,
)
from optimus.acp.launch_policy import (
    DEFAULT_ACP_MCP_IDLE_SECONDS,
    DEFAULT_LIVE_MAX_COST_USD,
    DEFAULT_MAX_PLANNING_TURNS,
    LAUNCH_VARIABLE_POLICIES,
    LOCAL_GATEWAY_PREFIX,
    LaunchEnvironmentSnapshot,
    LaunchPolicyError,
    LaunchVariablePolicy,
    LaunchVariableTier,
    PropagationTarget,
    classify_variable,
    project_gateway_tool_child_env,
)
from optimus.acp.local_gateway_secrets import (
    _LAYER_WORDS,
    CredentialLayer,
    CredentialProvenance,
    CredentialStoreUnavailable,
    ProviderCredentialConfigurationError,
    ProviderCredentialResolution,
    _parse_env_gateway_file,
    _parse_env_gateway_text,
    resolve_provider_credentials,
    resolve_shared_secret_with_provenance,
)
from optimus.acp.operator_paths import OperatorPaths
from optimus.acp.trusted_paths import (
    WORKSPACE_EXCLUSION_POLICY_VERSION,
    WorkspaceChangeSnapshot,
    WorkspaceIdentity,
    WorkspaceSecurityState,
)
from optimus_model_policy import RegistryError
from optimus_model_policy.binding import (
    APPROVAL_LITERAL_NAME,
    AUTO_COMPOSITION,
    COMPOSITION_LITERAL_NAME,
    BindingError,
    approval_literal,
    auto_approval_literal,
    operator_override,
    refusal_text,
    trusted_approval_literal,
    use_operator_override,
)
from optimus_model_policy.stage_c import (
    STAGE_C_LITERAL_NAME,
    STAGE_C_PROFILES,
    compose_stage_c_envelope,
    require_stage_c_profile,
    stage_c_ledger_path,
)
from optimus_model_policy.test_profiles import TEST_PROFILE_LITERAL_NAME, compose_test_profile_snapshot
from optimus_security import dependency_policy
from optimus_security.accounting_config import SECURITY_LITERAL_NAME as ACCOUNTING_LITERAL_NAME
from optimus_security.accounting_config import AccountingConfigError, accounting_root, config_literal
from optimus_security.memory_index_config import SECURITY_LITERAL_NAME as MEMORY_INDEX_LITERAL_NAME
from optimus_security.memory_index_config import MemoryIndexConfigError, memory_index_root
from optimus_security.memory_index_config import config_literal as memory_index_config_literal
from optimus_security.memory_store_config import SECURITY_LITERAL_NAME as MEMORY_STORE_LITERAL_NAME
from optimus_security.memory_store_config import MemoryStoreConfigError, memory_store_root
from optimus_security.memory_store_config import config_literal as memory_store_config_literal
from optimus_security.sanitization import (
    HTTP_URI_SCHEMES,
    REDIS_URI_SCHEMES,
    CredentialUriError,
    canonicalize_credential_uri,
    validate_secret_length,
)

# Plan 9.96, Task 5 Batch 3 Step 5: the reviewed default each monotonic-tier
# name is compared against in _authorize_monotonic_grants(). Values <= this
# default are a tightening (or exact match) and require no approval; values
# above it require an exact matching grant in the approval record.
_MONOTONIC_DEFAULTS: Mapping[str, Decimal | int] = {
    "OPTIMUS_ACP_MCP_IDLE_SECONDS": DEFAULT_ACP_MCP_IDLE_SECONDS,
    "OPTIMUS_LIVE_MAX_COST_USD": DEFAULT_LIVE_MAX_COST_USD,
    "OPTIMUS_MAX_PLANNING_TURNS": DEFAULT_MAX_PLANNING_TURNS,
    "OPTIMUS_LOOP_RECOVERY": 1,  # interactive; headless (0) is a free tightening
}


@dataclass(frozen=True)
class LaunchDisplayRow:
    """One row of the operator-facing launch configuration display."""

    name: str
    tier: LaunchVariableTier
    source_class: str
    display_value: str
    decision: str


@dataclass(frozen=True)
class LaunchCandidate:
    """Complete resolved launch candidate before authorization.

    security_literals, secret_fingerprints, and monotonic_grants are the EXACT
    inputs used to compute security_snapshot_digest. Callers building an
    approval record (e.g. the CLI) MUST reuse these fields verbatim rather
    than reconstructing them from display_rows (which contain display-safe,
    possibly-masked values) — otherwise the resulting record's independently
    computed digest can never match this candidate's digest.
    """

    inherited: LaunchEnvironmentSnapshot
    workspace_identity: WorkspaceIdentity
    workspace_state: WorkspaceSecurityState
    operator_paths: OperatorPaths
    security_snapshot_digest: str
    registry_version: str
    display_rows: tuple[LaunchDisplayRow, ...]
    gateway_environ: Mapping[str, str] = field(repr=False)
    # What require_gateway_tool_urls validated; the Gateway gets exactly this (#680).
    gateway_tool_environ: Mapping[str, str] = field(repr=False)
    agent_environ: Mapping[str, str] = field(repr=False)
    secret_inventory: tuple[str, ...]
    security_literals: Mapping[str, str] = field(repr=False)
    secret_fingerprints: Mapping[str, str]
    monotonic_grants: Mapping[str, str]
    model_observation: str | None
    provider_credentials: ProviderCredentialResolution | None
    shared_secret: str | None = field(repr=False)


@dataclass(frozen=True)
class AuthorizedLaunch:
    """Authorized launch with approval metadata."""

    candidate: LaunchCandidate
    approval_id: str
    approval_mode: str
    launch_session_id: str
    diagnostic_grant: DiagnosticGrant | None = None
    approval_record_state: Literal["current", "migrated"] | None = None
    migration_provenance: ApprovalMigrationProvenance | None = None


class LaunchGateError(ValueError):
    """Raised when launch authorization fails."""

    def __init__(self, *, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def credential_uri_display(name: str, value: str, layer: CredentialLayer) -> str:
    """The display form of a credential-bearing URL, or a refusal that names the variable and its source only.

    #671: the value may hold a password or a pasted key, so neither it nor the parser's exception is kept. Each
    variable takes its consumer's schemes. Userinfo stays a secret subfield of every one (Plan 9.96 policy table).
    """
    schemes = REDIS_URI_SCHEMES if name.endswith("REDIS_URL") else HTTP_URI_SCHEMES
    try:
        return canonicalize_credential_uri(value, schemes=schemes).display_uri
    except CredentialUriError as exc:
        source = _LAYER_WORDS.get(layer, "configuration")
        raise LaunchGateError(code="CREDENTIAL_URI_INVALID", detail=f"{name} from {source} is {exc}; the value is not shown.") from None


def require_gateway_tool_urls(
    config_root: Path,
    environ: Mapping[str, str],
    *,
    dotenv_values: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """The Gateway's tool configuration (.env.gateway over the environment), with each credential-bearing URL validated
    against the source that supplied it (#671). Launchers spawn from this dictionary and never read the file again (#680).
    A launch passes ``dotenv_values``, the one reading its credentials also come from (#686)."""
    if dotenv_values is None:
        dotenv_values = _parse_env_gateway_file(config_root / ".env.gateway")
    from_file = project_gateway_tool_child_env(dotenv_values)
    merged = {**project_gateway_tool_child_env(environ), **from_file}
    for name, value in merged.items():
        if LAUNCH_VARIABLE_POLICIES[name].uri_userinfo:
            credential_uri_display(name, value, CredentialLayer.CONFIG_FILE if name in from_file else CredentialLayer.ENVIRONMENT)
    return merged


# --- Config-root and .env.gateway permission validation ---


def validate_config_file_permissions(
    file_path: Path,
    *,
    platform_name: str | None = None,
    win32_security_adapter: object | None = None,
) -> None:
    """Validate that a config file has restrictive permissions.

    On POSIX: require current UID ownership and reject any group/other
    permission bit (st_mode & 0o077).
    On Windows: uses an injectable security adapter to check the DACL.

    Raises LaunchGateError if validation fails.
    """
    _checked_config_bytes(
        file_path,
        platform_name=platform_name,
        win32_security_adapter=win32_security_adapter,
        read=False,
    )


def read_config_file_checked(
    file_path: Path,
    *,
    platform_name: str | None = None,
    win32_security_adapter: object | None = None,
) -> str:
    """The file's text, read through the one handle its permissions were checked on (#693), so the file checked is the
    file parsed. Checks as `validate_config_file_permissions`; raises LaunchGateError, naming no value."""
    contents = _checked_config_bytes(
        file_path,
        platform_name=platform_name,
        win32_security_adapter=win32_security_adapter,
        read=True,
    )
    try:
        return (contents or b"").decode("utf-8")
    except UnicodeDecodeError:
        # #726: refused below, outside the handler: this exception holds the whole file in `.object`, and this frame in `contents`
        contents = None
    raise LaunchGateError(code="CONFIG_FILE_NOT_UTF8", detail=f"configuration file {file_path.name} is not valid UTF-8")


def _checked_config_bytes(
    file_path: Path,
    *,
    platform_name: str | None,
    win32_security_adapter: object | None,
    read: bool,
) -> bytes | None:
    platform = platform_name or sys.platform

    if not file_path.exists():
        raise LaunchGateError(
            code="CONFIG_FILE_NOT_FOUND",
            detail="configuration file does not exist",
        )

    if not file_path.is_file():
        raise LaunchGateError(
            code="CONFIG_FILE_NOT_REGULAR",
            detail="configuration path is not a regular file",
        )

    # Resolve symlinks and validate the target exists.
    resolved = file_path.resolve()
    if not resolved.exists():
        raise LaunchGateError(
            code="CONFIG_SYMLINK_TARGET_MISSING",
            detail="symlink target does not exist",
        )

    try:
        # Non-blocking, so a FIFO swapped in after the checks above cannot hold the open (Codex #693 review 1).
        fd = os.open(resolved, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    except OSError as exc:
        raise LaunchGateError(code="CONFIG_FILE_STAT_FAILED", detail="cannot open configuration file") from exc
    try:  # the descriptor is checked before any stream wraps it, and closed here on every path (Codex #693 review 2)
        try:
            regular = S_ISREG(os.fstat(fd).st_mode)
        except OSError as exc:
            raise LaunchGateError(code="CONFIG_FILE_STAT_FAILED", detail="cannot stat configuration file") from exc
        if not regular:
            raise LaunchGateError(code="CONFIG_FILE_NOT_REGULAR", detail="configuration path is not a regular file")
        if platform != "win32":
            _validate_posix_permissions(fd)
        else:
            _validate_windows_permissions(fd, adapter=win32_security_adapter)
        if not read:
            return None
        try:
            with open(fd, "rb", closefd=False) as handle:
                return handle.read()
        except OSError as exc:
            raise LaunchGateError(code="CONFIG_FILE_READ_FAILED", detail=f"cannot read configuration file {file_path.name}") from exc
    finally:
        os.close(fd)


def _validate_posix_permissions(fd: int) -> None:
    """POSIX: require current UID ownership and reject group/other bits, on the opened file."""
    try:
        stat = os.fstat(fd)
    except OSError as exc:
        raise LaunchGateError(
            code="CONFIG_FILE_STAT_FAILED",
            detail="cannot stat configuration file",
        ) from exc

    # Require current UID ownership.
    if sys.platform == "win32":
        raise LaunchGateError(code="CONFIG_FILE_PLATFORM_CHECK_FAILED", detail="platform cannot verify file permissions")
    current_uid = os.getuid()
    if stat.st_uid != current_uid:
        raise LaunchGateError(
            code="CONFIG_FILE_WRONG_OWNER",
            detail="configuration file not owned by current user",
        )

    # Reject any group/other permission bit.
    if stat.st_mode & 0o077:
        raise LaunchGateError(
            code="CONFIG_FILE_PERMISSIONS_TOO_OPEN",
            detail="configuration file has group or other permissions",
        )


def _validate_windows_permissions(fd: int, *, adapter: object | None = None) -> None:
    """Windows: check the opened file's DACL, or ask an injected adapter (tests).

    Allow current user, SYSTEM, and Administrators. Reject read/write allow
    ACEs for Everyone, Users, Authenticated Users, or unknown principals.
    """
    if adapter is not None:
        # Use the injected adapter for testing.
        check = getattr(adapter, "check_file_permissions", None)
        if check is not None:
            result = check(fd)  # #726: the opened file, as the real check below gets
            if result is not True:
                raise LaunchGateError(
                    code="CONFIG_FILE_PERMISSIONS_TOO_OPEN",
                    detail=str(result) if result else "Windows DACL check failed",
                )
        return

    # Real Windows DACL check: enumerate every ACE and reject unless every
    # allow-ACE's SID is the current user, SYSTEM, or Administrators.
    if sys.platform != "win32":  # a direct check, so mypy narrows the Windows-only msvcrt call below
        raise LaunchGateError(
            code="CONFIG_FILE_PLATFORM_CHECK_FAILED",
            detail="platform cannot verify file permissions",
        )
    try:
        import msvcrt

        _check_windows_dacl_real(msvcrt.get_osfhandle(fd))
    except (OSError, AttributeError, ImportError) as exc:
        raise LaunchGateError(
            code="CONFIG_FILE_PLATFORM_CHECK_FAILED",
            detail="platform cannot verify file permissions",
        ) from exc


# --- Real Windows DACL enumeration (ctypes) ---
# S-1-5-18 = SYSTEM, S-1-5-32-544 = Administrators (well-known, stable across
# all Windows installs and locales). The current user's SID is resolved from
# the process token at check time.
_SID_SYSTEM = "S-1-5-18"
_SID_ADMINISTRATORS = "S-1-5-32-544"
# OWNER RIGHTS: a well-known placeholder SID (not a distinct principal) that
# Windows attaches to nearly every newly created file via ACL inheritance.
# It represents "whoever currently owns this file" — since ownership itself
# is validated by the POSIX-equivalent containment checks earlier in the
# pipeline and this SID cannot resolve to Everyone/Users/Authenticated Users,
# it is safe to allow. Rejecting it would fail virtually every normal file.
_SID_OWNER_RIGHTS = "S-1-3-4"
_ACCESS_ALLOWED_ACE_TYPE = 0x00
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_DACL_SECURITY_INFORMATION = 0x00000004
_SE_FILE_OBJECT = 1
_ACL_SIZE_INFORMATION_CLASS = 2


def _check_windows_dacl_real(handle: int) -> None:
    """Enumerate the opened file's DACL and reject unauthorized allow-ACEs.

    Every module-level Win32 function used here has explicit argtypes/restype
    declarations — ctypes silently mismarshals pointer-sized arguments when
    left to infer types from bare Python ints, which is exactly the class of
    "looks right, fails on real Windows" bug found earlier in this plan
    (Task 2's SHGetKnownFolderPath GUID issue). Declaring types explicitly
    forces ctypes to marshal correctly rather than truncating/misreading.
    """
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    out_pointer = ctypes.POINTER(ctypes.c_void_p)
    advapi32.GetSecurityInfo.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,  # SE_OBJECT_TYPE
        wintypes.DWORD,
        out_pointer,
        out_pointer,
        out_pointer,
        out_pointer,
        out_pointer,
    ]
    advapi32.GetSecurityInfo.restype = wintypes.DWORD

    advapi32.GetAclInformation.argtypes = [
        ctypes.c_void_p,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.c_int,
    ]
    advapi32.GetAclInformation.restype = wintypes.BOOL

    advapi32.GetAce.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetAce.restype = wintypes.BOOL

    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_wchar_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    # 1-2. The opened file's DACL, and the security descriptor holding it, which this process must free (#693).
    dacl_ptr = ctypes.c_void_p()
    sd_ptr = ctypes.c_void_p()
    if advapi32.GetSecurityInfo(
        handle,
        _SE_FILE_OBJECT,
        _DACL_SECURITY_INFORMATION,
        None,
        None,
        ctypes.byref(dacl_ptr),
        None,
        ctypes.byref(sd_ptr),
    ):
        raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot read security descriptor")
    try:
        if not dacl_ptr:
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="no DACL present on file")
        _reject_unauthorized_aces(dacl_ptr, advapi32, kernel32)
    finally:
        kernel32.LocalFree(sd_ptr)


def _reject_unauthorized_aces(dacl_ptr: Any, advapi32: Any, kernel32: Any) -> None:
    import ctypes
    from ctypes import wintypes

    # 3. Get the ACE count.
    class _AclSizeInformation(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    size_info = _AclSizeInformation()
    if not advapi32.GetAclInformation(dacl_ptr, ctypes.byref(size_info), ctypes.sizeof(size_info), _ACL_SIZE_INFORMATION_CLASS):
        raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot read ACL information")

    allowed_sids = {_current_user_sid_string(), _SID_SYSTEM, _SID_ADMINISTRATORS, _SID_OWNER_RIGHTS}

    # 4. Enumerate every ACE. Reject any ACCESS_ALLOWED_ACE whose SID is not
    # in the allowlist. Deny ACEs don't grant access so they're not checked.
    for index in range(size_info.AceCount):
        ace_ptr = ctypes.c_void_p()
        if not advapi32.GetAce(dacl_ptr, index, ctypes.byref(ace_ptr)):
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot read ACE")

        if ace_ptr.value is None:
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot read ACE")

        # ACE_HEADER: AceType (BYTE) at offset 0.
        ace_type = ctypes.cast(ace_ptr, ctypes.POINTER(ctypes.c_ubyte))[0]
        if ace_type != _ACCESS_ALLOWED_ACE_TYPE:
            continue  # Not an allow ACE; doesn't grant access.

        # ACCESS_ALLOWED_ACE layout: Header (4 bytes) + Mask (4 bytes) + SidStart.
        sid_address = ace_ptr.value + 8
        sid_ptr = ctypes.c_void_p(sid_address)

        sid_str_ptr = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str_ptr)):
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot convert ACE SID to string")
        try:
            sid_str = sid_str_ptr.value or ""
        finally:
            kernel32.LocalFree(sid_str_ptr)

        if sid_str not in allowed_sids:
            raise LaunchGateError(
                code="CONFIG_FILE_PERMISSIONS_TOO_OPEN",
                detail="an unauthorized principal has allow access to the configuration file",
            )


def _current_user_sid_string() -> str:
    """Resolve the current process token's user SID as a string (e.g. S-1-5-21-...)."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]

    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot open process token")

    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        if needed.value == 0:
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot size token user info")

        buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, buf, needed.value, ctypes.byref(needed)):
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot read token user info")

        # TOKEN_USER { SID_AND_ATTRIBUTES User; } where SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }.
        # The first pointer-sized field of the buffer is the PSID.
        sid_ptr_value = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]

        sid_str_ptr = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr_value), ctypes.byref(sid_str_ptr)):
            raise LaunchGateError(code="CONFIG_FILE_DACL_UNREADABLE", detail="cannot convert user SID to string")
        try:
            return sid_str_ptr.value or ""
        finally:
            kernel32.LocalFree(sid_str_ptr)
    finally:
        kernel32.CloseHandle(token)


def _workspace_state_for_candidate(
    *,
    workspace_identity: WorkspaceIdentity | None,
    workspace_state: WorkspaceSecurityState | None,
) -> tuple[WorkspaceIdentity, WorkspaceSecurityState]:
    if workspace_state is not None:
        return workspace_state.identity, workspace_state
    if workspace_identity is None:
        raise TypeError("resolve_launch_candidate requires workspace_state or workspace_identity")
    return workspace_identity, WorkspaceSecurityState(
        identity=workspace_identity,
        change_snapshot=WorkspaceChangeSnapshot(
            canonical_path=workspace_identity.canonical_path,
            device=workspace_identity.device,
            inode=workspace_identity.inode,
            exclusion_policy_version=WORKSPACE_EXCLUSION_POLICY_VERSION,
            immediate_root_digest="",
            diagnostics=(),
        ),
        legacy_v2_digest="",
    )


def resolve_launch_candidate(
    *,
    snapshot: LaunchEnvironmentSnapshot,
    workspace_identity: WorkspaceIdentity | None = None,
    workspace_state: WorkspaceSecurityState | None = None,
    operator_paths: OperatorPaths,
    hmac_key: bytes,
    credential_keyring_backend: object | None = None,
    test_profile: str | None = None,
    stage_c: bool = False,
) -> LaunchCandidate:
    """Resolve the complete launch candidate from the captured environment.

    ``test_profile`` names a reviewed, source-owned Plan 12.2 test profile (release supplement V2): its
    pinned effective hash is bound into the approval instead of the installed trusted snapshot's, so
    the operator approves that exact snapshot. The name itself grants nothing.

    ``stage_c`` (Plan 12.2 Task 13) also binds the shared Stage C test envelope: its release, limits,
    both profiles' hashes, the fixed scenarios and the ledger under this workspace's runtime root. It
    needs one of the Stage C test profiles and grants no spending by itself.

    Classifies all OPTIMUS_* variables, rejects unknown/internal-only inherited
    names, computes display rows and security snapshot digest, and projects
    Gateway/agent child environments from the canonical registry.

    Does NOT reread os.environ — uses only the immutable snapshot.
    Candidate security-snapshot hashing continues to consume only the stable
    workspace identity digest; topology is an ephemeral comparison input.
    """
    workspace_identity, workspace_state = _workspace_state_for_candidate(
        workspace_identity=workspace_identity,
        workspace_state=workspace_state,
    )
    # 1. Classify and reject unknown/internal-only names.
    display_rows: list[LaunchDisplayRow] = []
    secret_inventory: list[str] = []
    security_literals: dict[str, str] = {}
    secret_fingerprints: dict[str, str] = {}
    monotonic_grants: dict[str, str] = {}

    # Check all present OPTIMUS_* variables.
    for name, value in snapshot.values.items():
        if not name.startswith("OPTIMUS_") and name not in LAUNCH_VARIABLE_POLICIES:
            continue

        try:
            policy = classify_variable(name)
        except LaunchPolicyError as exc:
            # Unknown OPTIMUS_* name present in inherited env — reject.
            if name.startswith("OPTIMUS_") or name.startswith(LOCAL_GATEWAY_PREFIX):
                raise LaunchGateError(
                    code="UNCLASSIFIED_VARIABLE",
                    detail=name,
                ) from exc
            continue

        # Internal-only variables must not be inherited.
        if policy.tier == LaunchVariableTier.INTERNAL_ONLY and value.strip():
            raise LaunchGateError(
                code="INTERNAL_ONLY_INHERITED",
                detail=name,
            )

        # Build display row. A credential-bearing URL is validated first, so its display and digest never see a
        # value that would echo (#671).
        if policy.uri_userinfo:
            credential_uri_display(name, value, CredentialLayer.ENVIRONMENT)
        display_value = policy.display(value)
        decision = _compute_decision(policy, value)
        display_rows.append(
            LaunchDisplayRow(
                name=name,
                tier=policy.tier,
                source_class="inherited",
                display_value=display_value,
                decision=decision,
            )
        )

        # Accumulate for snapshot digest.
        if policy.tier == LaunchVariableTier.SECRET:
            # Plan 9.96, Task 6 Batch 2: enforce the MAX_SECRET_TEXT_CHARS
            # cap Batch 1 deliberately deferred. StreamingTextSanitizer's
            # cross-chunk overlap bound assumes every configured secret is
            # <= MAX_SECRET_TEXT_CHARS; an over-length secret would exceed
            # that bound and could leak across a chunk boundary the overlap
            # window can't cover. Fail closed before authorization, not a
            # silent downgrade -- this is a correctness precondition for a
            # security guarantee, not a diagnostics nicety.
            try:
                validate_secret_length(value)
            except ValueError as exc:
                raise LaunchGateError(code="SECRET_TOO_LONG", detail=name) from exc
            secret_inventory.append(name)
            fp = compute_secret_fingerprint(value, field_name=name, hmac_key=hmac_key)
            secret_fingerprints[name] = fp
        elif policy.tier == LaunchVariableTier.SECURITY:
            _record_security_value(
                field_name=name,
                value=value,
                uri_userinfo=policy.uri_userinfo,
                security_literals=security_literals,
                secret_fingerprints=secret_fingerprints,
                hmac_key=hmac_key,
            )
        elif policy.tier == LaunchVariableTier.MONOTONIC_LIMIT:
            try:
                policy.parser(value)
            except ValueError as exc:
                raise LaunchGateError(code="MONOTONIC_VALUE_INVALID", detail=name) from exc
            monotonic_grants[name] = value.strip()

    if "OPTIMUS_ACP_MCP_IDLE_SECONDS" not in snapshot.values:
        idle_policy = LAUNCH_VARIABLE_POLICIES["OPTIMUS_ACP_MCP_IDLE_SECONDS"]
        display_rows.append(
            LaunchDisplayRow(
                name=idle_policy.name,
                tier=idle_policy.tier,
                source_class="default",
                display_value=idle_policy.display(str(DEFAULT_ACP_MCP_IDLE_SECONDS)),
                decision="allowed",
            )
        )

    # Also check non-OPTIMUS provider keys that are in the registry.
    for name in LAUNCH_VARIABLE_POLICIES:
        if name.startswith("OPTIMUS_"):
            continue
        value = snapshot.values.get(name, "")
        if value.strip():
            policy = LAUNCH_VARIABLE_POLICIES[name]
            display_rows.append(
                LaunchDisplayRow(
                    name=name,
                    tier=policy.tier,
                    source_class="inherited",
                    display_value=policy.display(value),
                    decision=_compute_decision(policy, value),
                )
            )
            if policy.tier == LaunchVariableTier.SECRET:
                secret_inventory.append(name)
                fp = compute_secret_fingerprint(value, field_name=name, hmac_key=hmac_key)
                secret_fingerprints[name] = fp

    # 2. Detect model observation.
    model_value = snapshot.values.get("OPTIMUS_AGENT_MODEL", "").strip()
    model_observation = model_value or None

    # 2a. Validate .env.gateway permissions BEFORE it is parsed. This lives
    # here — inside resolve_launch_candidate, the single place that actually
    # calls resolve_provider_credentials/resolve_shared_secret below — rather
    # than in each caller, so every caller (the optimus-trust CLI, __main__.py's
    # authorized launch path, or any future caller) gets this check
    # structurally and cannot bypass it by calling resolve_launch_candidate
    # directly without remembering to validate first. Two independent
    # "remember to call the permission check" call sites is exactly the
    # duplicated-security-check shape that produced the Task 4 digest bug.
    # #686: parsed once; the tools, credentials and shared secret all come from this reading.
    # #693: read through the handle its permissions were checked on.
    env_gateway_path = operator_paths.config_root / ".env.gateway"
    dotenv_values: dict[str, str] = {}
    if env_gateway_path.is_file():
        dotenv_values = _parse_env_gateway_text(read_config_file_checked(env_gateway_path))
    gateway_tool_environ = require_gateway_tool_urls(operator_paths.config_root, snapshot.values, dotenv_values=dotenv_values)

    # 2b. Single-read credential resolution (Step 3). Resolve provider
    # credentials and the shared secret exactly once here, using only the
    # immutable snapshot (never os.environ) and the already-validated
    # operator config root. Downstream Gateway startup (Task 5) must consume
    # these resolved objects from AuthorizedLaunch rather than re-resolving
    # from .env.gateway/keyring/ambient environment.
    import keyring as _default_keyring_module

    keyring_backend = credential_keyring_backend or _default_keyring_module
    try:
        provider_credentials = resolve_provider_credentials(
            snapshot.values,
            config_root=operator_paths.config_root,
            keyring_backend=keyring_backend,
            dotenv_values=dotenv_values,
        )
        resolved_shared_secret, shared_secret_provenance = resolve_shared_secret_with_provenance(
            snapshot.values,
            config_root=operator_paths.config_root,
            keyring_backend=keyring_backend,
            dotenv_values=dotenv_values,
        )
    except CredentialStoreUnavailable as exc:  # #654: unknown is not absent
        raise LaunchGateError(code="GATEWAY_CREDENTIAL_STORE_UNAVAILABLE", detail=exc.user_message) from exc
    except ProviderCredentialConfigurationError as exc:
        raise LaunchGateError(code="GATEWAY_PROVIDER_UNSUPPORTED", detail=exc.user_message) from exc
    if provider_credentials is not None and provider_credentials.secrets is not None:
        credential_uri_display(  # .env.gateway is not in the environment scan above (#671)
            "OPTIMUS_LOCAL_GATEWAY_BASE_URL",
            provider_credentials.secrets.base_url or "",
            provider_credentials.base_url_provenance.layer,
        )

    # 2c. Fold the RESOLVED credentials (which may come from .env.gateway or
    # keyring, not just the environment scan above) into the digest inputs.
    # Without this, swapping a .env.gateway-sourced provider key or shared
    # secret would leave the digest unchanged and a stale approval would
    # remain valid after the effective credential changed — a real
    # approval-reuse hole. Using fixed field names distinct from the
    # OPTIMUS_* env names below avoids collisions; env-sourced values get
    # fingerprinted twice (once by name, once here) which is harmless — the
    # digest only needs to change when the EFFECTIVE value changes.
    if provider_credentials is not None and provider_credentials.secrets is not None:
        resolved = provider_credentials.secrets
        secret_fingerprints["_resolved_provider_api_key"] = compute_secret_fingerprint(
            resolved.model_provider_api_key,
            field_name="_resolved_provider_api_key",
            hmac_key=hmac_key,
        )
        security_literals["_resolved_provider"] = resolved.provider
        if resolved.base_url:
            _record_security_value(
                field_name="_resolved_base_url",
                value=resolved.base_url,
                uri_userinfo=True,
                security_literals=security_literals,
                secret_fingerprints=secret_fingerprints,
                hmac_key=hmac_key,
            )
    if resolved_shared_secret:
        secret_fingerprints["_resolved_shared_secret"] = compute_secret_fingerprint(
            resolved_shared_secret,
            field_name="_resolved_shared_secret",
            hmac_key=hmac_key,
        )

    # 2d. Plan 12.2 Task 5: bind the trusted model registry's effective hash, so the operator
    # approves that exact registry and any change to it requires re-approval. While registry
    # enforcement is inactive there is no literal and the digest is unchanged, so existing
    # approvals stay valid; activation adds it and those approvals then need re-approval.
    auto_launch = model_observation == AUTO_COMPOSITION
    if auto_launch and test_profile is not None:
        raise LaunchGateError(code="AUTO_WITH_TEST_PROFILE", detail="Auto and a test profile are mutually exclusive")
    try:
        if test_profile is None:
            # ADR-025 (ADR-004 option C): the operator's override in the trusted config root, composed over the shipped
            # defaults for this process; the approval binds the resulting effective hash. Test profiles never read it.
            use_operator_override(operator_override(operator_paths.config_root))
            # Plan 12.4 Design 1: OPTIMUS_AGENT_MODEL=auto composes the Auto overlay too, and binds its name beside its
            # hash, so an ordinary approval never authorizes an Auto launch, or the reverse.
            registry_literal = auto_approval_literal() if auto_launch else trusted_approval_literal()
            if auto_launch:
                security_literals[COMPOSITION_LITERAL_NAME] = AUTO_COMPOSITION
        else:
            use_operator_override(None)
            # A named test profile binds its own reviewed snapshot (release supplement V2) and its own name: the
            # shipped defaults compose to the attached profile's hash (Plan 12.2 closure), and equal hashes never
            # mean shared authority, so neither launch's approval authorizes the other.
            registry_literal = approval_literal(compose_test_profile_snapshot(test_profile))
            security_literals[TEST_PROFILE_LITERAL_NAME] = test_profile
    except (BindingError, RegistryError) as exc:
        raise LaunchGateError(code="MODEL_REGISTRY_INVALID", detail=refusal_text(exc)) from exc
    if registry_literal is not None:
        security_literals[APPROVAL_LITERAL_NAME] = registry_literal

    # 2e. Plan 12.2 Task 13 (Stage C): bind the shared test envelope, composed from source and the
    # trusted runtime root, so the operator approves the exact release, limits, scenarios and ledger.
    stage_c_literal = stage_c_release = None
    if stage_c:
        if test_profile not in STAGE_C_PROFILES:
            raise LaunchGateError(code="STAGE_C_NEEDS_TEST_PROFILE", detail="a Stage C launch names one of its test profiles")
        try:
            envelope = compose_stage_c_envelope(ledger=stage_c_ledger_path(operator_paths.runtime_root))
            require_stage_c_profile(envelope, test_profile, compose_test_profile_snapshot(test_profile).effective_hash)
        except BindingError as exc:
            raise LaunchGateError(code="STAGE_C_ENVELOPE_INVALID", detail=exc.code) from exc
        stage_c_literal = envelope.literal
        # What the operator sees beside the literal: the release and its limits, from the envelope itself.
        stage_c_release = f"stage-c-release:{envelope.release_id}:${envelope.limit_usd}/{envelope.max_attempts} attempts/{envelope.window_seconds // 60} min"
        security_literals[STAGE_C_LITERAL_NAME] = stage_c_literal

    # 2f. Plan 12.8 (ADR-032): bind the Gateway's accounting configuration (endpoint, database, role and keyring
    # reference; never a credential) by its exact bytes, so the operator approves it and any change requires
    # re-approval. Without the file there is no literal and existing approvals stay valid.
    # Plan 12.9 (ADR-034): the literal also binds a savings-references override beside it, when there is one.
    try:
        accounting_literal = config_literal(accounting_root(operator_paths.config_root))
    except AccountingConfigError as exc:
        raise LaunchGateError(code="ACCOUNTING_CONFIG_INVALID", detail=str(exc)) from exc
    if accounting_literal is not None:
        security_literals[ACCOUNTING_LITERAL_NAME] = accounting_literal

    # 2g. Plan 12.10 (ADR-037): the context index's configuration, the same way. Its digests cover the ACL file and the
    # embedding artifact. Without the file the feature is off and existing approvals stay valid.
    try:
        memory_index_literal = memory_index_config_literal(memory_index_root(operator_paths.config_root))
    except MemoryIndexConfigError as exc:
        raise LaunchGateError(code="MEMORY_INDEX_CONFIG_INVALID", detail=str(exc)) from exc
    if memory_index_literal is not None:
        security_literals[MEMORY_INDEX_LITERAL_NAME] = memory_index_literal

    # 2h. Plan 12.11 (ADR-042): the memory store's configuration, the same way. Its digest covers the ACL file. Without the
    # file the feature is off and existing approvals stay valid.
    try:
        memory_store_literal = memory_store_config_literal(memory_store_root(operator_paths.config_root))
    except MemoryStoreConfigError as exc:
        raise LaunchGateError(code="MEMORY_STORE_CONFIG_INVALID", detail=str(exc)) from exc
    if memory_store_literal is not None:
        security_literals[MEMORY_STORE_LITERAL_NAME] = memory_store_literal

    # 2i. Plan 12.17 Task 2 (control L1): the dependency metadata policy, normalized, from the same tool configuration the
    # Gateway receives (.env.gateway over the environment). Off adds nothing, so existing approvals stay valid. A set but
    # malformed policy is off too, as the plan requires; it is never silent: the display shows a value-free reason row.
    dependency_policy_value = dependency_policy.parse_policy(gateway_tool_environ)
    dependency_literal: str | None = None
    dependency_off_reason: str | None = None
    if isinstance(dependency_policy_value, dependency_policy.PolicyOff):
        if dependency_policy_value.reason.startswith("malformed"):
            dependency_off_reason = dependency_policy_value.reason  # names the setting, never its value
    else:
        dependency_literal = dependency_policy_value.projection()
        security_literals[dependency_policy.SECURITY_LITERAL_NAME] = dependency_literal

    # 3. Compute security snapshot digest using the SINGLE shared function
    # also used by build_approval_record(). This is required — using two
    # independent hash computations (even with equivalent inputs) produces
    # permanently incompatible digests and breaks authorization entirely.
    snapshot_digest = compute_security_snapshot_digest(
        security_literals=security_literals,
        secret_fingerprints=secret_fingerprints,
        workspace_digest=workspace_identity.digest,
        registry_version=LAUNCH_POLICY_COMPATIBILITY,
    )

    # Plan 10.2: effective credential display rows are presentation-only and
    # must be appended only AFTER the digest returns so they cannot affect
    # authorization inputs.
    _append_effective_credential_display_rows(
        display_rows,
        provider_credentials=provider_credentials,
        shared_secret=resolved_shared_secret,
        shared_secret_provenance=shared_secret_provenance,
    )
    if registry_literal is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=APPROVAL_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class=(
                    f"test-profile:{test_profile}"
                    if test_profile is not None
                    else "auto-composition"
                    if auto_launch
                    else "trusted-composition"
                ),
                display_value=registry_literal,
                decision="requires exact approval",
            )
        )
    if accounting_literal is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=ACCOUNTING_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class="accounting-configuration",
                display_value=accounting_literal,
                decision="requires exact approval",
            )
        )
    if memory_index_literal is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=MEMORY_INDEX_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class="memory-index-configuration",
                display_value=memory_index_literal,
                decision="requires exact approval",
            )
        )
    if memory_store_literal is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=MEMORY_STORE_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class="memory-store-configuration",
                display_value=memory_store_literal,
                decision="requires exact approval",
            )
        )
    if dependency_literal is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=dependency_policy.SECURITY_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class="dependency-policy",
                display_value=dependency_literal,
                decision="requires exact approval",
            )
        )
    if dependency_off_reason is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=dependency_policy.SECURITY_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class="dependency-policy",
                display_value=f"off ({dependency_off_reason})",
                decision="off: the dependency policy is malformed",
            )
        )
    if stage_c_literal is not None and stage_c_release is not None:
        display_rows.append(
            LaunchDisplayRow(
                name=STAGE_C_LITERAL_NAME,
                tier=LaunchVariableTier.SECURITY,
                source_class=stage_c_release,
                display_value=stage_c_literal,
                decision="requires exact approval",
            )
        )

    # 4. Project child environments from registry.
    gateway_environ = project_gateway_tool_child_env(snapshot.values)
    if provider_credentials is not None and provider_credentials.secrets is not None:
        gateway_environ = {
            "OPTIMUS_LOCAL_GATEWAY_PROVIDER": "openrouter",
            **provider_credentials.secrets.as_gateway_child_env(),
            **gateway_environ,
        }
    if resolved_shared_secret:
        gateway_environ["OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET"] = resolved_shared_secret
    agent_environ = _project_child_env(snapshot, PropagationTarget.AGENT_CHILD)

    return LaunchCandidate(
        inherited=snapshot,
        workspace_identity=workspace_identity,
        workspace_state=workspace_state,
        operator_paths=operator_paths,
        security_snapshot_digest=snapshot_digest,
        registry_version=LAUNCH_POLICY_COMPATIBILITY,
        display_rows=tuple(sorted(display_rows, key=lambda r: r.name)),
        gateway_environ=gateway_environ,
        gateway_tool_environ=gateway_tool_environ,
        agent_environ=agent_environ,
        secret_inventory=tuple(sorted(secret_inventory)),
        security_literals=dict(security_literals),
        secret_fingerprints=dict(secret_fingerprints),
        monotonic_grants=dict(monotonic_grants),
        model_observation=model_observation,
        provider_credentials=provider_credentials,
        shared_secret=resolved_shared_secret,
    )


def authorize_launch(
    *,
    candidate: LaunchCandidate,
    store: KeyringApprovalStore,
    approval_id: str | None = None,
    launch_session_id: str,
) -> AuthorizedLaunch:
    """Authorize a launch candidate against the keyring approval store.

    For headless launches, reads an existing durable approval.
    For one-shot, consumes the identified record.
    """

    if approval_id and approval_id.startswith("p996_"):
        # One-shot consumption.
        try:
            record = store.consume_one_shot(approval_id, candidate.security_snapshot_digest)
        except ApprovalError as exc:
            raise LaunchGateError(code=exc.code, detail=exc.detail) from exc
        return AuthorizedLaunch(
            candidate=candidate,
            approval_id=record.approval_id,
            approval_mode="one-shot",
            launch_session_id=launch_session_id,
        )

    try:
        lookup = store.lookup_durable(current_identity=candidate.workspace_identity)
    except ApprovalError as exc:
        raise LaunchGateError(code=exc.code, detail=exc.detail) from exc

    if lookup.state == "legacy_reapproval_required" or lookup.record is None:
        raise LaunchGateError(
            code="NO_APPROVAL",
            detail="no reachable current approval exists; an explicit approval ceremony is required",
        )

    record = lookup.record
    if record.security_snapshot_digest != candidate.security_snapshot_digest:
        raise LaunchGateError(
            code="SNAPSHOT_MISMATCH",
            detail="effective configuration changed since approval",
        )

    _authorize_monotonic_grants(candidate=candidate, record_monotonic_grants=record.monotonic_grants)

    return AuthorizedLaunch(
        candidate=candidate,
        approval_id=record.approval_id,
        approval_mode="durable",
        launch_session_id=launch_session_id,
        approval_record_state=lookup.state,
        migration_provenance=record.migration_provenance,
    )


def verify_exact_durable(
    candidate: LaunchCandidate,
    store: KeyringApprovalStore,
    *,
    approval_id: str,
    record_digest: str,
    launch_session_id: str,
) -> AuthorizedLaunch:
    """Authorize only the scoped current record without allowing legacy promotion."""
    try:
        record = store.read_exact_durable(
            candidate.workspace_identity.digest, candidate.workspace_state.legacy_v2_digest, approval_id, record_digest
        )
    except ApprovalError as exc:
        raise LaunchGateError(code=exc.code, detail=exc.detail) from exc
    if record.security_snapshot_digest != candidate.security_snapshot_digest:
        raise LaunchGateError(code="SNAPSHOT_MISMATCH")
    _authorize_monotonic_grants(candidate=candidate, record_monotonic_grants=record.monotonic_grants)
    return AuthorizedLaunch(
        candidate=candidate, approval_id=record.approval_id, approval_mode="durable", launch_session_id=launch_session_id
    )


def _authorize_monotonic_grants(
    *,
    candidate: LaunchCandidate,
    record_monotonic_grants: Mapping[str, str],
) -> None:
    """Enforce Global Constraint 12 for monotonic-limit variables.

    Plan 9.96, Task 5 Batch 3 Step 5: monotonic_grants is no longer part of
    security_snapshot_digest (digest equality cannot express direction —
    only "changed or unchanged" — so it wrongly forced re-approval on a pure
    tightening). This function performs the actual comparison instead: for
    each present monotonic-tier name, a value <= the reviewed default is
    always allowed (tightening/equal is free); a value > the default
    requires an EXACT matching entry in the approval record's own
    monotonic_grants (the reviewed, approved value) — not merely "any
    higher value was once approved." Any parseable-but-unmatched loosening
    fails closed with MONOTONIC_LOOSENING_UNAPPROVED.
    """
    for name, raw_value in candidate.monotonic_grants.items():
        policy = LAUNCH_VARIABLE_POLICIES[name]
        parsed_value = policy.parser(raw_value)
        if not isinstance(parsed_value, (int, Decimal)):
            raise LaunchGateError(code="MONOTONIC_VALUE_INVALID", detail=name)
        default_value = _MONOTONIC_DEFAULTS[name]
        if parsed_value <= default_value:
            continue  # Tightening or equal-to-default: free, no approval needed.
        approved_raw = record_monotonic_grants.get(name)
        if approved_raw is None or approved_raw.strip() != raw_value:
            raise LaunchGateError(code="MONOTONIC_LOOSENING_UNAPPROVED", detail=name)


def _record_security_value(
    *,
    field_name: str,
    value: str,
    uri_userinfo: bool,
    security_literals: dict[str, str],
    secret_fingerprints: dict[str, str],
    hmac_key: bytes,
) -> None:
    """Record one SECURITY-tier value into digest inputs.

    Mutates only the caller-supplied maps. When uri_userinfo is True, stores
    the credential-free normalized URI and, if userinfo was present, an HMAC
    fingerprint of the complete stripped raw URI under
    ``{field_name}::uri_userinfo``. Never returns raw URI data.
    """
    if uri_userinfo is False:
        security_literals[field_name] = value.strip()
        return

    canonical = canonicalize_credential_uri(value)
    security_literals[field_name] = canonical.normalized_uri
    if canonical.userinfo_present:
        key = f"{field_name}::uri_userinfo"
        secret_fingerprints[key] = compute_secret_fingerprint(value.strip(), field_name=key, hmac_key=hmac_key)


def _append_display_row(
    display_rows: list[LaunchDisplayRow],
    *,
    policy_name: str,
    row_name: str,
    raw_value: str,
    provenance: CredentialProvenance,
) -> None:
    policy = LAUNCH_VARIABLE_POLICIES[policy_name]
    display_rows.append(
        LaunchDisplayRow(
            name=row_name,
            tier=policy.tier,
            source_class=provenance.layer.value,
            display_value=policy.display(raw_value),
            decision=_compute_decision(policy, raw_value),
        )
    )


def _append_effective_credential_display_rows(
    display_rows: list[LaunchDisplayRow],
    *,
    provider_credentials: ProviderCredentialResolution | None,
    shared_secret: str | None,
    shared_secret_provenance: CredentialProvenance,
) -> None:
    if provider_credentials is not None and provider_credentials.secrets is not None:
        secrets = provider_credentials.secrets
        _append_display_row(
            display_rows,
            policy_name="OPTIMUS_LOCAL_GATEWAY_PROVIDER",
            row_name="OPTIMUS_LOCAL_GATEWAY_PROVIDER",
            raw_value=secrets.provider,
            provenance=provider_credentials.provider_provenance,
        )
        _append_display_row(
            display_rows,
            policy_name="OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY",
            row_name="OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY",
            raw_value=secrets.model_provider_api_key,
            provenance=provider_credentials.api_key_provenance,
        )
        if secrets.base_url is not None:
            _append_display_row(
                display_rows,
                policy_name="OPTIMUS_LOCAL_GATEWAY_BASE_URL",
                row_name="OPTIMUS_LOCAL_GATEWAY_BASE_URL",
                raw_value=secrets.base_url,
                provenance=provider_credentials.base_url_provenance,
            )
    elif (
        provider_credentials is not None
        and provider_credentials.secrets is None
        and provider_credentials.api_key_provenance.layer is CredentialLayer.MISSING
    ):
        _append_display_row(
            display_rows,
            policy_name="OPTIMUS_LOCAL_GATEWAY_PROVIDER_API_KEY",
            row_name="provider_api_key",
            raw_value="",
            provenance=provider_credentials.api_key_provenance,
        )

    _append_display_row(
        display_rows,
        policy_name="OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET",
        row_name="OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET",
        raw_value=shared_secret or "",
        provenance=shared_secret_provenance,
    )


def _compute_decision(policy: LaunchVariablePolicy, value: str) -> str:
    """Compute the human-readable decision for a variable."""
    if policy.tier == LaunchVariableTier.SECRET:
        return "requires exact HMAC approval"
    if policy.tier == LaunchVariableTier.INTERNAL_ONLY:
        return "rejected (internal-only)"
    if policy.tier == LaunchVariableTier.MONOTONIC_LIMIT:
        return "monotonic: tighten allowed, loosen requires approval"
    if policy.tier == LaunchVariableTier.OPERATIONAL:
        return "allowed under bounded-model predicate"
    return "requires exact approval"


def _project_child_env(snapshot: LaunchEnvironmentSnapshot, target: PropagationTarget) -> dict[str, str]:
    """Project the authorized child environment for a target."""
    child: dict[str, str] = {}
    for name, policy in LAUNCH_VARIABLE_POLICIES.items():
        if target in policy.propagation:
            value = snapshot.values.get(name, "").strip()
            if value:
                child[name] = value
    return child
