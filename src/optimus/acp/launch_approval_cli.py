"""Interactive writer-only optimus-trust CLI command.

Plan 9.96, Task 4 Step 5: Commands are setup-credentials, approve --mode durable,
approve --mode one-shot -- <argv>, inspect, revoke, and rotate-key.
Authoring and rotation require stdin.isatty() and stdout.isatty().
One-shot target argv may contain {approval_id} and {launch_session_id} placeholders;
replace them in-memory, invoke with shell=False, never print the identifiers, and
delete the one-shot record if spawning fails.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from optimus.acp.launch_approvals import (
    LAUNCH_POLICY_COMPATIBILITY,
    REVOKE_REACH,
    ApprovalError,
    ApprovalMode,
    ClientMcpReviewDisplay,
    DurableWriteIntent,
    KeyringApprovalStore,
    build_approval_record,
    compute_secret_fingerprint,
    format_client_mcp_review_lines,
)
from optimus.acp.launch_gate import (
    LaunchCandidate,
    LaunchGateError,
    authorize_launch,
    credential_uri_display,
    read_config_file_checked,
    require_gateway_tool_urls,
    resolve_launch_candidate,
    verify_exact_durable,
)
from optimus.acp.launch_policy import LaunchEnvironmentSnapshot
from optimus.acp.local_gateway_secrets import (
    ProviderCredentialConfigurationError,
    _parse_env_gateway_text,
    resolve_provider_credentials,
    resolve_shared_secret,
)
from optimus.acp.local_infra import (
    LocalInfrastructureError,
    ensure_local_phoenix,
    gateway_accounting,
    gateway_memory_index,
    gateway_memory_store,
)
from optimus.acp.operator_paths import (
    OperatorPathConfigurationError,
    OperatorPaths,
    WorkspaceRuntimeRootError,
    bootstrap_workspace_runtime_root,
    resolve_authorized_operator_paths,
    resolve_workspace_root,
)
from optimus.acp.trusted_paths import (
    TrustedOperatorRoots,
    TrustedPathError,
    format_trusted_path_operator_message,
    resolve_trusted_operator_roots,
    resolve_workspace_identity,
    resolve_workspace_security_state,
)
from optimus.mcp.client_config import ClientMcpSafeIdentity
from optimus.mcp.client_trust import (
    ClientMcpDurableStore,
    ClientMcpTrustError,
    EffectCeiling,
    compute_identity_fingerprint,
    derive_ipc_auth_key,
    write_client_mcp_durable_from_fingerprint,
)
from optimus.mcp.local_ipc import PendingClientMcpCandidateEndpoint, SafeCandidateSnapshot
from optimus_model_policy import RegistryError
from optimus_model_policy.binding import (
    APPROVAL_LITERAL_NAME,
    AUTO_COMPOSITION,
    COMPOSITION_LITERAL_NAME,
    BindingError,
    auto_approval_literal,
    operator_override,
    refusal_text,
    trusted_approval_literal,
    use_operator_override,
)
from optimus_model_policy.stage_c import (
    STAGE_C_LITERAL_NAME,
    StageCEnvelope,
    StageCLedgerError,
    compose_stage_c_envelope,
    initialize_stage_c_ledger,
    stage_c_ledger_path,
    stage_c_ledger_status,
)
from optimus_model_policy.test_profiles import TEST_PROFILE_NAMES
from optimus_security.accounting_config import SECURITY_LITERAL_NAME as ACCOUNTING_LITERAL_NAME
from optimus_security.dependency_attestation import manifest_literal as dependency_manifest_literal
from optimus_security.launch_manifest import build_gateway_child_manifest, serialize_gateway_child_manifest
from optimus_security.memory_index_config import SECURITY_LITERAL_NAME as MEMORY_INDEX_LITERAL_NAME
from optimus_security.memory_store_config import SECURITY_LITERAL_NAME as MEMORY_STORE_LITERAL_NAME


class CliError(SystemExit):
    """CLI error with user-facing message."""

    code: int

    def __init__(self, message: str, *, exit_code: int = 2) -> None:
        self.message = message
        super().__init__(exit_code)


def _require_tty() -> None:
    """Authoring and rotation require both stdin and stdout to be a TTY."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise CliError(
            "optimus-trust: this command requires an interactive terminal (TTY). "
            "Headless processes cannot author, rotate, or revoke approvals.",
            exit_code=2,
        )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="optimus-trust",
        description="Manage operator launch approvals for the Optimus Cost Agent.",
    )
    parser.add_argument(
        "--workspace-root",
        default=".",
        help="Workspace root for approval binding (default: current directory).",
    )

    subparsers = parser.add_subparsers(dest="command")

    # approve
    approve_parser = subparsers.add_parser("approve", help="Author a new launch approval.")
    approve_parser.add_argument(
        "--mode",
        choices=["durable", "one-shot"],
        required=True,
        help="Approval mode: durable (persists) or one-shot (single use).",
    )
    approve_parser.add_argument(
        "--plan12-test-profile",
        choices=TEST_PROFILE_NAMES,
        default=None,
        help="Reviewed Plan 12.2 test profile whose exact effective hash the approval binds (must match the target's own --plan12-test-profile).",
    )
    approve_parser.add_argument(
        "--plan12-stage-c",
        action="store_true",
        default=False,
        help="Bind the shared Plan 12.2 Stage C test envelope (with a Stage C test profile; must match the target's own flag).",
    )
    # Remaining args after -- are the target argv for one-shot spawning.
    approve_parser.add_argument(
        "target_argv",
        nargs=argparse.REMAINDER,
        default=[],
        help="Target command for one-shot (after --).",
    )

    scoped = subparsers.add_parser("scoped-preflight", help="Inspect the exact scoped workspace without creating approval state.")
    scoped.add_argument("expected_workspace", nargs="?")
    for command in ("scoped-approve", "scoped-verify", "scoped-revoke"):
        scoped = subparsers.add_parser(command)
        scoped.add_argument("receipt", type=Path)
        if command != "scoped-revoke":
            scoped.add_argument("expected_workspace")

    # inspect
    subparsers.add_parser("inspect", help="Display approval metadata (no secrets).")

    # revoke
    subparsers.add_parser(
        "revoke",
        help="Revoke this workspace's durable approval. " + REVOKE_REACH,
    )

    # rotate-key
    subparsers.add_parser("rotate-key", help="Rotate the HMAC integrity key (invalidates all approvals).")

    # setup-credentials
    subparsers.add_parser("setup-credentials", help="Interactively store provider credentials.")

    # memory-setup
    memory_setup_parser = subparsers.add_parser(
        "memory-setup",
        help="One-time opt-in to the context index: download the configured embedding artifact and provision the index password.",
    )
    memory_setup_parser.add_argument(
        "--store",
        action="store_true",
        help="Opt in to the memory store instead (Plan 12.11): its own Redis resource and password; no download.",
    )

    # run (with optional --elevated-debug)
    run_parser = subparsers.add_parser("run", help="Run a command with an existing durable approval.")
    run_parser.add_argument(
        "--elevated-debug",
        action="store_true",
        help="Enable elevated diagnostic output for this launch.",
    )
    run_parser.add_argument(
        "--plan12-test-profile",
        choices=TEST_PROFILE_NAMES,
        default=None,
        help="Reviewed Plan 12.2 test profile whose exact effective hash the approval binds (must match the target's own --plan12-test-profile).",
    )
    run_parser.add_argument(
        "--plan12-stage-c",
        action="store_true",
        default=False,
        help="Bind the shared Plan 12.2 Stage C test envelope (with a Stage C test profile; must match the target's own flag).",
    )
    run_parser.add_argument(
        "target_argv",
        nargs=argparse.REMAINDER,
        default=[],
        help="Target command (after --).",
    )

    # run-gateway
    run_gateway_parser = subparsers.add_parser("run-gateway", help="Start the local gateway with approval ceremony.")
    run_gateway_parser.add_argument(
        "--with-local-phoenix",
        action="store_true",
        default=False,
        help="Auto-start local Phoenix and inject OTEL_EXPORTER_OTLP_ENDPOINT into the Gateway child only.",
    )
    run_gateway_parser.add_argument(
        "--auto",
        action="store_true",
        default=False,
        help="Serve the Auto composition (Plan 12.4): signed only when the durable approval binds it.",
    )

    mcp_parser = subparsers.add_parser("mcp", help="Client-supplied ACP MCP trust ceremony.")
    mcp_sub = mcp_parser.add_subparsers(dest="mcp_command")
    mcp_review = mcp_sub.add_parser("review", help="Author a durable client-MCP trust record.")
    mcp_review.add_argument(
        "--fingerprint",
        default=None,
        help="Rendered identity fingerprint (required for --no-ipc; must match derived identity).",
    )
    mcp_review.add_argument("--server-name", default=None, help="ASCII model-safe server name (manual path).")
    mcp_review.add_argument(
        "--no-ipc",
        action="store_true",
        default=False,
        help="Manual review fallback when pending-candidate IPC is unavailable.",
    )
    mcp_review.add_argument("--transport", default="http", choices=["stdio", "http", "sse"])
    mcp_review.add_argument(
        "--canonical-target",
        default=None,
        help="Canonical executable or URL identity (required for --no-ipc).",
    )
    mcp_review.add_argument("--candidate-id", default=None, help="Opaque pending candidate id from IPC.")
    mcp_review.add_argument(
        "--ipc-address",
        default=None,
        help="Local AF_PIPE/AF_UNIX address for pending-candidate IPC.",
    )
    mcp_review.add_argument(
        "--effect-ceiling",
        default=None,
        choices=["non_mutating", "side_effect_eligible"],
        help="Operator-selected client effect ceiling (default: prompt / non_mutating).",
    )
    mcp_review.add_argument(
        "--credential-name",
        action="append",
        default=[],
        help="Named credential field (header/env/query name) for manual review display/binding.",
    )
    mcp_review.add_argument(
        "--credential-fingerprint",
        action="append",
        default=[],
        help="Keyed credential fingerprint matching --credential-name order (manual path).",
    )
    mcp_review.add_argument(
        "--received-at",
        default=None,
        help="Optional ISO-8601 received-at provenance for operator display.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point for the optimus-trust CLI."""
    args = _parse_args(argv)

    if args.command is None:
        _parse_args(["--help"])
        return 0

    try:
        workspace_root = resolve_workspace_root(Path(args.workspace_root))
        if args.command == "approve":
            return _cmd_approve(
                workspace_root,
                mode=args.mode,
                target_argv=args.target_argv,
                test_profile=args.plan12_test_profile,
                stage_c=args.plan12_stage_c,
            )
        if args.command == "scoped-approve":
            return _cmd_approve(workspace_root, mode="durable", target_argv=[], scope=(args.receipt, args.expected_workspace))
        if args.command == "scoped-preflight":
            return _cmd_scoped_preflight(workspace_root, args.expected_workspace)
        if args.command == "scoped-verify":
            return _cmd_scoped_verify(workspace_root, args.receipt, args.expected_workspace)
        if args.command == "scoped-revoke":
            _require_tty()
            store, _ = _resolve_store(workspace_root, existing_only=True)
            removed = store.revoke_exact_durable(DurableWriteIntent.read(args.receipt))
            return 0 if removed else 3
        if args.command == "inspect":
            return _cmd_inspect(workspace_root)
        if args.command == "revoke":
            return _cmd_revoke(workspace_root)
        if args.command == "rotate-key":
            return _cmd_rotate_key(workspace_root)
        if args.command == "setup-credentials":
            return _cmd_setup_credentials(workspace_root)
        if args.command == "memory-setup":
            return _cmd_memory_setup(workspace_root, store=args.store)
        if args.command == "run":
            return _cmd_run(
                workspace_root,
                target_argv=args.target_argv,
                elevated_debug=args.elevated_debug,
                test_profile=args.plan12_test_profile,
                stage_c=args.plan12_stage_c,
            )
        if args.command == "run-gateway":
            return _cmd_run_gateway_default(
                workspace_root,
                with_local_phoenix=bool(getattr(args, "with_local_phoenix", False)),
                auto=bool(getattr(args, "auto", False)),
            )
        if args.command == "mcp":
            if getattr(args, "mcp_command", None) != "review":
                print("optimus-trust: mcp requires a subcommand (review)", file=sys.stderr)
                return 2
            return _cmd_mcp_review(
                workspace_root,
                fingerprint=args.fingerprint,
                server_name=args.server_name,
                no_ipc=bool(args.no_ipc),
                transport=args.transport,
                canonical_target=args.canonical_target,
                candidate_id=args.candidate_id,
                ipc_address=args.ipc_address,
                effect_ceiling=getattr(args, "effect_ceiling", None),
                credential_names=tuple(getattr(args, "credential_name", None) or ()),
                credential_fingerprints=tuple(getattr(args, "credential_fingerprint", None) or ()),
                received_at=getattr(args, "received_at", None),
            )
    except CliError as exc:
        print(exc.message, file=sys.stderr)
        return exc.code
    except TrustedPathError as exc:
        print(
            format_trusted_path_operator_message(
                exc,
                prefix="optimus-trust",
                workspace_root=workspace_root,
                when="initial",
            ),
            file=sys.stderr,
        )
        return 2
    except ApprovalError as exc:
        print(f"optimus-trust: {exc}", file=sys.stderr)
        return 2
    except LaunchGateError as exc:
        print(f"optimus-trust: {exc}", file=sys.stderr)
        return 2
    except WorkspaceRuntimeRootError as exc:
        print(f"optimus-trust: {exc.code}", file=sys.stderr)
        return 2
    except OperatorPathConfigurationError as exc:
        print(f"optimus-trust: {exc.user_message}", file=sys.stderr)
        return exc.exit_code

    print(f"optimus-trust: unknown command '{args.command}'", file=sys.stderr)
    return 2


def _resolve_trusted_roots() -> TrustedOperatorRoots:
    """Resolve OS-derived trusted roots. NEVER reads inherited APPDATA/HOME/
    XDG_CONFIG_HOME (Plan 9.96 Global Constraint 8)."""
    return resolve_trusted_operator_roots(platform_name=sys.platform)


def _resolve_store(workspace_root: Path, *, existing_only: bool = False) -> tuple[KeyringApprovalStore, Path]:
    """Resolve the approval store from trusted roots."""
    import keyring as keyring_backend

    roots = _resolve_trusted_roots()
    open_store = KeyringApprovalStore.open_existing if existing_only else KeyringApprovalStore
    store = open_store(keyring_backend=keyring_backend, runtime_root=roots.approval_runtime_root)
    return store, roots.approval_runtime_root


def _prepare_candidate_context(workspace_root: Path) -> tuple[LaunchEnvironmentSnapshot, OperatorPaths]:
    """Capture the one authorization snapshot and resolve its operator paths.

    This common preparation is deliberately non-bootstrapping so headless
    durable-record consumers such as ``optimus-trust run`` cannot initialize
    a workspace runtime root.
    """
    snapshot = LaunchEnvironmentSnapshot.capture(os.environ)
    paths = resolve_authorized_operator_paths(
        workspace_root=workspace_root,
        snapshot_values=snapshot.values,
        platform_name=sys.platform,
    )
    return snapshot, paths


def _prepare_approval_context(workspace_root: Path) -> tuple[LaunchEnvironmentSnapshot, OperatorPaths]:
    """Prepare the TTY-gated approval ceremony and initialize its root."""
    snapshot, paths = _prepare_candidate_context(workspace_root)
    bootstrap_workspace_runtime_root(paths)
    return snapshot, paths


def _resolve_candidate(
    workspace_root: Path,
    store: KeyringApprovalStore,
    *,
    snapshot: LaunchEnvironmentSnapshot,
    operator_paths: OperatorPaths,
    test_profile: str | None = None,
    stage_c: bool = False,
) -> LaunchCandidate:
    """Resolve the full launch candidate from an already-captured context.

    Plan 9.96, Task 5 cutover: uses resolve_authorized_operator_paths() —
    the single shared helper composing trusted-root resolution and
    OPTIMUS_CONFIG_ROOT override validation — exclusively. Never the legacy
    resolve_operator_paths(), which bootstraps from inherited
    APPDATA/HOME/XDG_CONFIG_HOME. __main__.py's authorized launch path calls
    the same shared helper, so there is exactly one implementation of this
    security-relevant resolution rather than two independently-maintained
    ones.

    Global Constraint 6: os.environ is read exactly once, into the snapshot.
    Every downstream decision — including the OPTIMUS_CONFIG_ROOT override
    used to resolve operator paths — reads from snapshot.values, never
    os.environ again. A second direct os.environ read here would let the
    approval's digest (bound to the snapshot's OPTIMUS_CONFIG_ROOT) diverge
    from the config root this function actually resolves and reads
    .env.gateway from — the same credential-swap shape as the Task 4 digest
    hole, reintroduced through an ambient re-read.

    .env.gateway's permissions are validated by resolve_launch_candidate()
    itself (read_config_file_checked(), POSIX owner/mode bits or real
    Windows DACL enumeration) before it is parsed — that check lives inside
    resolve_launch_candidate rather than here, so every caller gets it
    structurally rather than by remembering to call it.
    """
    workspace_state = resolve_workspace_security_state(workspace_root)

    return resolve_launch_candidate(
        snapshot=snapshot,
        workspace_state=workspace_state,
        operator_paths=operator_paths,
        hmac_key=store.hmac_key,
        test_profile=test_profile,
        stage_c=stage_c,
    )


def _display_candidate(candidate: LaunchCandidate) -> None:
    """Display the effective configuration for operator confirmation."""
    print("optimus-trust: effective launch configuration:")
    print(f"  Workspace: {candidate.workspace_identity.canonical_path}")
    print(f"  Snapshot digest: {candidate.security_snapshot_digest[:16]}...")
    print()
    for row in candidate.display_rows:
        print(f"  [{row.tier.value:>15}] {row.name} = {row.display_value}")
        print(f"  {'':>17} decision: {row.decision}")
        print(f"  {'':>17} source: {row.source_class}")
    print()


def _confirm_approval() -> bool:
    try:
        answer = input("optimus-trust: approve this exact launch configuration? [y/N]: ")
    except EOFError:
        answer = ""
    if answer.strip().casefold() in {"y", "yes"}:
        return True
    print("optimus-trust: approval cancelled; no record was written.")
    return False


def _strip_separator(argv: list[str]) -> list[str]:
    """Strip the leading '--' from REMAINDER-captured argv."""
    if argv and argv[0] == "--":
        return argv[1:]
    return argv


def _initialize_stage_c_ledger(candidate: LaunchCandidate) -> None:
    """Plan 12.2 Task 13 (Stage C): the release ceremony creates the shared ledger once, after the operator
    approved its envelope; an existing ledger is kept as it is, never reset. Launches only reopen it.

    Plan 12.2 F1: this runs before any approval is persisted, and a refusal here is typed, so nothing is persisted
    after it. A filesystem error creating the ledger is ``STAGE_C_LEDGER_WRITE_FAILED`` (any partial file is kept,
    never deleted); an existing ledger is kept only once it binds this envelope, unlocked and not halted."""
    ledger = stage_c_ledger_path(candidate.operator_paths.runtime_root)
    envelope = compose_stage_c_envelope(ledger=ledger)
    if envelope.literal != candidate.security_literals.get(STAGE_C_LITERAL_NAME):
        raise LaunchGateError(code="STAGE_C_ENVELOPE_INVALID", detail="the approved envelope is not this release's")
    try:
        initialize_stage_c_ledger(ledger, envelope)
    except StageCLedgerError as exc:
        if exc.code != "STAGE_C_LEDGER_EXISTS":
            raise LaunchGateError(code=exc.code, detail=exc.detail) from exc
        _keep_existing_stage_c_ledger(ledger, envelope)
        return
    except OSError as exc:
        raise LaunchGateError(
            code="STAGE_C_LEDGER_WRITE_FAILED", detail="the release ledger could not be written; any partial file is kept for inspection"
        ) from exc
    print(
        f"optimus-trust: Stage C ledger initialized for {envelope.release_id}: ${envelope.limit_usd}, {envelope.max_attempts} "
        f"physical attempts, one {envelope.window_seconds // 60}-minute window from the first Stage C launch."
    )


def _keep_existing_stage_c_ledger(ledger: Path, envelope: StageCEnvelope) -> None:
    """Plan 12.2 F1: keep an existing ledger only after a read-only replay binds it to this envelope (its bytes are
    never written; the lock probe may create the empty ``.lock`` sibling a Gateway also uses). A ledger that is not a
    file, unreadable, corrupt, another envelope's, held by a running Gateway, or halted or in doubt is refused. An
    expired or exhausted ledger is kept with its replayed state shown; the launch guard's admission refusals decide."""
    try:
        status = stage_c_ledger_status(ledger, envelope)
    except StageCLedgerError as exc:
        raise LaunchGateError(code=exc.code, detail=exc.detail) from exc
    except OSError as exc:
        raise LaunchGateError(code="STAGE_C_LEDGER_UNREADABLE", detail="the existing ledger or its lock could not be read") from exc
    if not status.lock_free:
        raise LaunchGateError(code="STAGE_C_LEDGER_LOCKED", detail="a running Gateway holds this ledger; stop that session first")
    state = status.state
    if state.halted is not None:
        raise LaunchGateError(code="STAGE_C_HALTED", detail=state.halted)
    window = "not started"
    if state.window_start is not None and state.deadline is not None:
        window = f"{state.window_start.isoformat()} to {state.deadline.isoformat()}"
    print(
        f"optimus-trust: the Stage C ledger already exists and is kept as it is (never reset): {state.attempts}/{envelope.max_attempts} "
        f"attempts, ${state.charged_usd} of ${envelope.limit_usd} charged, window {window}."
    )


def _cmd_scoped_preflight(workspace_root: Path, expected_workspace: str | None) -> int:
    state = resolve_workspace_security_state(workspace_root)
    identity = state.identity
    digest = identity.digest
    if expected_workspace is not None and digest != expected_workspace:
        raise ApprovalError(code="WORKSPACE_IDENTITY_CHANGED")
    store, _ = _resolve_store(workspace_root, existing_only=True)
    store.require_empty_durable(digest, state.legacy_v2_digest)
    print(
        json.dumps(
            {
                "workspace_digest": digest,
                "canonical_path": identity.canonical_path,
                "device": identity.device,
                "inode": identity.inode,
                "git_context": identity.git_context.disposition.value,
            }
        )
    )
    return 0


def _cmd_scoped_verify(workspace_root: Path, receipt: Path, expected_workspace: str) -> int:
    intent = DurableWriteIntent.read(receipt)
    snapshot, paths = _prepare_candidate_context(workspace_root)
    store, _ = _resolve_store(workspace_root, existing_only=True)
    store.verify_intent(intent)
    candidate = _resolve_candidate(workspace_root, store, snapshot=snapshot, operator_paths=paths)
    if candidate.workspace_identity.digest != expected_workspace or intent.workspace_digest != expected_workspace:
        raise ApprovalError(code="WORKSPACE_IDENTITY_CHANGED")
    verify_exact_durable(
        candidate,
        store,
        approval_id=intent.approval_id,
        record_digest=intent.record_digest,
        launch_session_id="scoped-check",
    )
    print(
        json.dumps(
            {
                "approval_id": intent.approval_id,
                "record_digest": intent.record_digest,
                "workspace_digest": expected_workspace,
                "configuration_sha256": candidate.security_snapshot_digest,
            }
        )
    )
    return 0


def _cmd_approve(
    workspace_root: Path,
    *,
    mode: ApprovalMode,
    target_argv: list[str],
    test_profile: str | None = None,
    stage_c: bool = False,
    scope: tuple[Path, str] | None = None,
) -> int:
    """Author a durable or one-shot approval."""
    _require_tty()
    target_argv = _strip_separator(target_argv)

    if scope is not None:
        if mode != "durable" or target_argv or test_profile is not None or stage_c or scope[0].exists():
            raise ApprovalError(code="APPROVAL_INTENT_INVALID")
        _cmd_scoped_preflight(workspace_root, scope[1])
        store, _ = _resolve_store(workspace_root, existing_only=True)
    snapshot, paths = _prepare_approval_context(workspace_root)
    if scope is None:
        store, _ = _resolve_store(workspace_root)
    candidate = _resolve_candidate(
        workspace_root, store, snapshot=snapshot, operator_paths=paths, test_profile=test_profile, stage_c=stage_c
    )
    if scope is not None and candidate.workspace_identity.digest != scope[1]:
        raise ApprovalError(code="WORKSPACE_IDENTITY_CHANGED")

    # Display the effective configuration for operator review.
    _display_candidate(candidate)

    # P9.96-FU-7: the confirmation gate is enforced here; the effective-row display gap
    # for keyring/config/default-sourced settings remains open under this same finding.
    if not _confirm_approval():
        return 1

    # Build the approval record by REUSING the candidate's exact
    # security_literals/secret_fingerprints/monotonic_grants/model_observation.
    # These MUST be reused verbatim (not reconstructed from display_rows) so
    # that build_approval_record()'s digest computation matches
    # candidate.security_snapshot_digest exactly — both call the same shared
    # compute_security_snapshot_digest() with identical inputs.
    hmac_key = store.hmac_key

    record = build_approval_record(
        mode=mode,
        workspace_identity=candidate.workspace_identity,
        security_literals=candidate.security_literals,
        secret_fingerprints=candidate.secret_fingerprints,
        monotonic_grants=candidate.monotonic_grants,
        model_observation=candidate.model_observation,
        hmac_key=hmac_key,
    )

    # Plan 12.2 F1: prepare the Stage C ledger before any approval is persisted, so a refused preparation persists
    # nothing (an earlier durable approval stays as it was). A keyring failure while persisting below is a typed
    # refusal and no success is reported; the approval store rolls back its own publication and reports the confirmed
    # outcome (#433), but the prepared ledger is not rolled back. The two stores are never claimed to be atomic.
    if stage_c:
        _initialize_stage_c_ledger(candidate)

    if mode == "durable":
        if scope is None:
            store.write_durable(record)
        else:
            receipt, _ = scope
            store.publish_durable_if_absent(record, candidate.workspace_state.legacy_v2_digest, lambda intent: intent.persist(receipt))
        print(f"optimus-trust: durable approval written (id: {record.approval_id})")
        return 0

    # One-shot: write, spawn with placeholder substitution, delete on failure.
    nonce = secrets.token_bytes(32)
    handle = store.write_one_shot(record, nonce)
    launch_session_id = f"sess_{secrets.token_hex(12)}"

    if not target_argv:
        # No target command — just report success (handle is NOT printed).
        print(f"optimus-trust: one-shot approval written (id: {record.approval_id})")
        return 0

    # Substitute placeholders in target argv (in-memory only, never printed).
    substituted_argv = [arg.replace("{approval_id}", handle).replace("{launch_session_id}", launch_session_id) for arg in target_argv]

    # Spawn with shell=False. Delete the one-shot record if spawning fails.
    try:
        result = subprocess.run(
            substituted_argv,
            shell=False,
            check=False,
        )
    except OSError as exc:
        # Spawning failed — delete the one-shot record. The OSError text can name the substituted argv (the handle),
        # and the store's detail is free text: print only the exception type, errno and error code (#653).
        # Clean up before printing, so a failed stderr write cannot skip it.
        cleanup_code: str | None = None
        try:
            store.consume_one_shot(handle, candidate.security_snapshot_digest)
        except ApprovalError as cleanup_exc:
            cleanup_code = cleanup_exc.code
        except OSError:
            # e.g. the lock file cannot be closed; caught so the spawn failure stays the cause and exit code.
            cleanup_code = "CLEANUP_IO_ERROR"
        print(f"optimus-trust: spawn failed: {type(exc).__name__} (errno {exc.errno})", file=sys.stderr)
        if cleanup_code is None:
            print("optimus-trust: one-shot approval removed after the failed spawn", file=sys.stderr)
        elif cleanup_code in {"APPROVAL_EXPIRED", "ONE_SHOT_NOT_FOUND"}:
            # consume_one_shot confirmed the record is gone under the lock before raising these.
            print(f"optimus-trust: one-shot approval absent after the failed spawn (code: {cleanup_code})", file=sys.stderr)
        else:
            print(f"optimus-trust: one-shot approval cleanup not confirmed (code: {cleanup_code})", file=sys.stderr)
        return 3

    return result.returncode


def _cmd_inspect(workspace_root: Path) -> int:
    """Display approval metadata (no secrets, no handles). Does not promote."""
    workspace_state = resolve_workspace_security_state(workspace_root)
    store, _ = _resolve_store(workspace_root)

    current = store.read_durable(workspace_state.identity.digest)
    if current is not None:
        if current.migration_provenance is not None:
            print("optimus-trust: approval record state: migrated from v2")
            print("  inherited-trust: pre_migration_assurance_not_upgraded (compatibility, not a fresh approval ceremony)")
        else:
            print("optimus-trust: approval record state: current")
        print(f"  Approval ID: {current.approval_id}")
        print(f"  Mode: {current.mode}")
        print(f"  Created: {current.created_at.isoformat()}")
        print(f"  Policy: {current.policy_compatibility}")
        print(f"  Snapshot digest: {current.security_snapshot_digest[:16]}...")
        return 0

    if store.durable_entry_present(workspace_state.legacy_v2_digest):
        print("optimus-trust: approval record state: legacy (no longer authorizes)")
        print(
            "  A pre-v3 durable approval entry exists for this workspace; it no longer authorizes a launch (#433)."
            " Run optimus-trust revoke, then optimus-trust approve --mode durable, with the same --workspace-root."
        )
        return 1

    print("optimus-trust: no reachable current approval exists; an explicit approval ceremony is required.")
    return 1


def _confirm_client_mcp_review() -> bool:
    """Require explicit operator confirmation before writing a durable client-MCP record."""
    try:
        answer = input("optimus-trust: write durable client MCP trust for this identity? [y/N]: ")
    except EOFError:
        answer = ""
    if answer.strip().casefold() in {"y", "yes"}:
        return True
    print("optimus-trust: client MCP review cancelled; no record was written.")
    return False


def _select_effect_ceiling(explicit: str | None) -> EffectCeiling:
    if explicit in {"non_mutating", "side_effect_eligible"}:
        return explicit  # type: ignore[return-value]
    try:
        answer = input("optimus-trust: effect ceiling [non_mutating/side_effect_eligible] (default non_mutating): ")
    except EOFError:
        answer = ""
    choice = answer.strip().casefold()
    if choice in {"", "non_mutating", "n", "non-mutating"}:
        return "non_mutating"
    if choice in {"side_effect_eligible", "s", "side-effect-eligible"}:
        return "side_effect_eligible"
    raise CliError(
        "optimus-trust: effect ceiling must be non_mutating or side_effect_eligible",
        exit_code=2,
    )


def _credential_names_from_canonical_target(canonical_target: str) -> tuple[str, ...]:
    """Extract query parameter names (values are fingerprints in canonical URLs)."""
    try:
        query = urlsplit(canonical_target).query
    except ValueError:
        return ()
    if not query:
        return ()
    return tuple(name for name, _value in parse_qsl(query, keep_blank_values=True) if name)


def _client_mcp_credential_names_for_display(
    *,
    canonical_target: str,
    explicit_names: tuple[str, ...],
) -> tuple[str, ...]:
    if explicit_names:
        return explicit_names
    return _credential_names_from_canonical_target(canonical_target)


def _display_client_mcp_review(display: ClientMcpReviewDisplay) -> None:
    for line in format_client_mcp_review_lines(display):
        print(line)
    print()


def _cmd_mcp_review(
    workspace_root: Path,
    *,
    fingerprint: str | None,
    server_name: str | None,
    no_ipc: bool,
    transport: str,
    canonical_target: str | None,
    candidate_id: str | None,
    ipc_address: str | None,
    effect_ceiling: str | None = None,
    credential_names: tuple[str, ...] = (),
    credential_fingerprints: tuple[str, ...] = (),
    received_at: str | None = None,
) -> int:
    """Author a durable client-MCP record bound to a derived identity fingerprint."""
    _require_tty()
    resolved = _resolve_store(workspace_root)
    launch_store = resolved[0] if isinstance(resolved, tuple) else resolved
    workspace_identity = resolve_workspace_identity(workspace_root)
    client_store = ClientMcpDurableStore(
        keyring_backend=launch_store._keyring, hmac_key=launch_store.hmac_key, locked_key=launch_store.locked_key
    )

    snapshot: SafeCandidateSnapshot | None = None
    session_id = ""
    provenance = "client_supplied_acp"
    scanner_rule_ids: tuple[str, ...] = ()
    rendered_fingerprint = fingerprint
    identity_transport = transport
    identity_server = server_name
    identity_target = canonical_target
    identity_arguments: tuple[str, ...] = ()
    identity_cred_fps = credential_fingerprints

    if no_ipc:
        print("optimus-trust: manual client MCP review (IPC absent)")
        if not server_name or not canonical_target or not fingerprint:
            raise CliError(
                "optimus-trust: --no-ipc requires --server-name, --canonical-target, and --fingerprint",
                exit_code=2,
            )
        if len(credential_names) != len(credential_fingerprints) and credential_fingerprints:
            raise CliError(
                "optimus-trust: --credential-name and --credential-fingerprint counts must match",
                exit_code=2,
            )
        identity_server = server_name
        identity_target = canonical_target
        identity_transport = transport
        identity_cred_fps = credential_fingerprints
        rendered_fingerprint = fingerprint
    else:
        if not candidate_id or not ipc_address:
            raise CliError(
                "optimus-trust: mcp review requires --candidate-id and --ipc-address, or --no-ipc",
                exit_code=2,
            )
        authkey = derive_ipc_auth_key(launch_store.hmac_key)
        try:
            snapshot = PendingClientMcpCandidateEndpoint.consume_remote_snapshot(
                address=ipc_address,
                authkey=authkey,
                candidate_id=candidate_id,
            )
        except LookupError as exc:
            raise CliError(
                "optimus-trust: pending candidate not found or expired (use --no-ipc for manual review)",
                exit_code=2,
            ) from exc
        except Exception as exc:
            raise CliError(
                "optimus-trust: IPC unavailable or unreadable (use --no-ipc for manual review)",
                exit_code=2,
            ) from exc

        identity_transport = snapshot.transport
        identity_server = snapshot.server_name
        identity_target = snapshot.canonical_target
        identity_arguments = snapshot.arguments
        identity_cred_fps = snapshot.credential_name_fingerprints
        rendered_fingerprint = snapshot.rendered_fingerprint
        session_id = snapshot.session_id
        provenance = snapshot.provenance or "client_supplied_acp"
        scanner_rule_ids = snapshot.scanner_rule_ids
        if fingerprint is not None and fingerprint != snapshot.rendered_fingerprint:
            raise CliError("optimus-trust: IDENTITY_MISMATCH", exit_code=2)
        if snapshot.workspace_digest != workspace_identity.digest:
            raise CliError("optimus-trust: workspace digest mismatch", exit_code=2)

    assert identity_server is not None
    assert identity_target is not None
    assert rendered_fingerprint is not None

    identity = ClientMcpSafeIdentity(
        transport=identity_transport,
        server_name=identity_server,
        canonical_target=identity_target,
        arguments=identity_arguments,
        credential_name_fingerprints=identity_cred_fps,
    )
    derived = compute_identity_fingerprint(identity, hmac_key=launch_store.hmac_key)
    if rendered_fingerprint != derived:
        raise CliError("optimus-trust: IDENTITY_MISMATCH", exit_code=2)

    display_names = _client_mcp_credential_names_for_display(
        canonical_target=identity_target,
        explicit_names=credential_names,
    )
    display = ClientMcpReviewDisplay(
        workspace_digest=workspace_identity.digest if snapshot is None else snapshot.workspace_digest,
        session_id=session_id,
        received_at=received_at or "",
        server_name=identity_server,
        transport=identity_transport,
        canonical_target=identity_target,
        credential_field_names=display_names,
        credential_name_fingerprints=identity_cred_fps,
        rendered_fingerprint=rendered_fingerprint,
        provenance=provenance if provenance == "client_supplied_acp" else "client_supplied_acp",
        scanner_rule_ids=scanner_rule_ids,
    )
    _display_client_mcp_review(display)

    selected_ceiling = _select_effect_ceiling(effect_ceiling)
    print(f"optimus-trust: selected effect ceiling: {selected_ceiling}")

    if not _confirm_client_mcp_review():
        return 1

    try:
        write_client_mcp_durable_from_fingerprint(
            store=client_store,
            workspace_digest=display.workspace_digest,
            identity=identity,
            rendered_fingerprint=rendered_fingerprint,
            effect_ceiling=selected_ceiling,
        )
    except ClientMcpTrustError as exc:
        if exc.code == "INTEGRITY_FAILURE":  # #713: signed before a rotation that landed while this command ran
            raise CliError(
                "optimus-trust: INTEGRITY_FAILURE: the review does not verify with the current approvals signing key "
                "(it may have been rotated while this command ran); run optimus-trust mcp review again",
                exit_code=2,
            ) from exc
        raise CliError(f"optimus-trust: {exc.code}", exit_code=2) from exc
    print(f"optimus-trust: reviewed client MCP server={identity_server}")
    return 0


def _cmd_revoke(workspace_root: Path) -> int:
    """Revoke the durable approval for this workspace."""
    _require_tty()

    # #433 R1: resolve the workspace first; an unresolvable one raises before the store opens or anything is deleted.
    state = resolve_workspace_security_state(workspace_root)
    store, _ = _resolve_store(workspace_root)

    store.revoke_workspace(state.identity.digest, legacy_digest=state.legacy_v2_digest)
    print("optimus-trust: durable approval revoked; every address it reaches is confirmed absent. " + REVOKE_REACH)
    return 0


def _cmd_rotate_key(workspace_root: Path) -> int:
    """Rotate the HMAC integrity key."""
    _require_tty()

    import keyring as keyring_backend

    # #712: the one command that opens the store without decoding the stored key, so it also repairs a malformed one.
    KeyringApprovalStore.rotate_key_entry(keyring_backend=keyring_backend, runtime_root=_resolve_trusted_roots().approval_runtime_root)
    print(
        "optimus-trust: HMAC key rotated. Every new launch and optimus-trust command uses the new key, and existing "
        "approvals (launch and client MCP) are refused: approve again. Restart running Optimus agents and Gateways: "
        "until they restart they keep the old key for Gateway manifests a running agent signs, Gateway identity "
        "proofs, MCP review and Gateway memory cursors, so a reused or restarted Gateway is refused."
    )
    return 0


def _cmd_memory_setup(workspace_root: Path, *, store: bool = False) -> int:
    """Plan 12.10 (ADR-037): the one place the artifact is downloaded and the index password created. With `store`
    (Plan 12.11, ADR-042), the one place the memory store's password is created."""
    _require_tty()

    import keyring as keyring_backend

    from optimus.acp.memory_setup import MemorySetupError, run_setup, run_store_setup

    feature = "the memory store" if store else "the context index"

    def confirm(description: str) -> bool:
        print(f"optimus-trust: this opts this machine into {feature}:\n{description}")
        return input("optimus-trust: continue? [y/N]: ").strip().lower() == "y"

    # The same resolution a launch uses, or a launch with OPTIMUS_CONFIG_ROOT never finds what this configured.
    try:
        _snapshot, paths = _prepare_candidate_context(workspace_root)
        setup = run_store_setup if store else run_setup
        lock_root = resolve_trusted_operator_roots(platform_name=sys.platform).approval_runtime_root  # one lock for every config root
        path = setup(paths.config_root, keyring_backend=keyring_backend, confirm=confirm, lock_root=lock_root)
    except OperatorPathConfigurationError as exc:
        print(f"optimus-trust: {exc.user_message}", file=sys.stderr)
        return exc.exit_code
    except MemorySetupError as exc:
        print(f"optimus-trust: {exc}", file=sys.stderr)
        return 2
    print(f"optimus-trust: {feature} is configured at {path}. Approve the launch again to turn it on.")
    return 0


def _cmd_setup_credentials(workspace_root: Path) -> int:
    """Interactive credential setup (delegates to existing flow via trusted roots)."""
    _require_tty()

    from optimus.acp.local_gateway_secrets import run_setup_wizard

    roots = resolve_trusted_operator_roots(platform_name=sys.platform)
    return run_setup_wizard(config_root=roots.default_config_root)


def _cmd_run(
    workspace_root: Path, *, target_argv: list[str], elevated_debug: bool, test_profile: str | None = None, stage_c: bool = False
) -> int:
    """Run a command with an existing durable approval.

    For --elevated-debug: creates a diagnostic grant, substitutes
    {approval_id}, {launch_session_id}, {diagnostic_grant_id} in argv.
    """
    target_argv = _strip_separator(target_argv)
    if not target_argv:
        print("optimus-trust run: no target command specified.", file=sys.stderr)
        return 2

    snapshot, paths = _prepare_candidate_context(workspace_root)
    store, _ = _resolve_store(workspace_root)
    candidate = _resolve_candidate(
        workspace_root, store, snapshot=snapshot, operator_paths=paths, test_profile=test_profile, stage_c=stage_c
    )

    try:
        authorized = authorize_launch(
            candidate=candidate,
            store=store,
            launch_session_id=secrets.token_hex(12),
        )
    except LaunchGateError as exc:
        if exc.code == "NO_APPROVAL":
            print(
                "optimus-trust: no reachable current approval exists; an explicit approval ceremony is required.",
                file=sys.stderr,
            )
        else:
            print(f"optimus-trust: {exc}", file=sys.stderr)
        return 2

    launch_session_id = authorized.launch_session_id

    # Elevated debug: create a diagnostic grant (TTY required).
    diagnostic_grant_id = ""
    if elevated_debug:
        _require_tty()
        from dataclasses import replace
        from datetime import datetime, timedelta, timezone

        from optimus.acp.launch_approvals import DIAGNOSTIC_TTL_SECONDS, DiagnosticGrant, compute_grant_hmac

        diagnostic_grant_id = f"diag_{secrets.token_hex(12)}"
        unsigned_grant = DiagnosticGrant(
            grant_id=diagnostic_grant_id,
            workspace_digest=candidate.workspace_identity.digest,
            approval_id=authorized.approval_id,
            launch_session_id=launch_session_id,
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=DIAGNOSTIC_TTL_SECONDS),
            record_hmac="",
        )
        # Plan 9.96, Task 6 Batch 2: sign the grant with the store's own
        # HMAC key before persisting it, closing the Task 5 stub. Without
        # this, consume_diagnostic_grant's own HMAC verification (added in
        # the same batch) would reject every grant this CLI writes.
        grant = replace(unsigned_grant, record_hmac=compute_grant_hmac(unsigned_grant, hmac_key=store.hmac_key))
        store.write_diagnostic_grant(grant)

    # Substitute placeholders — never print identifiers.
    substituted_argv = [
        arg.replace("{approval_id}", authorized.approval_id)
        .replace("{launch_session_id}", launch_session_id)
        .replace("{diagnostic_grant_id}", diagnostic_grant_id)
        for arg in target_argv
    ]

    try:
        result = subprocess.run(substituted_argv, shell=False, check=False)
    except OSError as exc:
        print(f"optimus-trust run: spawn failed: {exc}", file=sys.stderr)
        return 3

    return result.returncode


_DEFAULT_GATEWAY_BIND_HOST = "127.0.0.1"
_DEFAULT_GATEWAY_BIND_PORT = 8765


def _cmd_run_gateway_default(workspace_root: Path, *, with_local_phoenix: bool = False, auto: bool = False) -> int:
    """Entry point for `optimus-trust run-gateway` with real trusted roots
    and the real OS keyring (no injectable parameters) — the production
    call path. _cmd_run_gateway itself takes explicit trusted_roots/
    credential_keyring_backend parameters so tests never touch either the
    real filesystem-derived roots or the real OS keychain.
    """
    import keyring as keyring_backend

    return _cmd_run_gateway(
        workspace_root,
        bind_host=_DEFAULT_GATEWAY_BIND_HOST,
        bind_port=_DEFAULT_GATEWAY_BIND_PORT,
        trusted_roots=_resolve_trusted_roots(),
        credential_keyring_backend=keyring_backend,
        with_local_phoenix=with_local_phoenix,
        auto=auto,
    )


def _cmd_run_gateway(
    workspace_root: Path,
    *,
    bind_host: str,
    bind_port: int,
    trusted_roots: TrustedOperatorRoots,
    credential_keyring_backend: object,
    with_local_phoenix: bool = False,
    auto: bool = False,
) -> int:
    """Start the local Gateway with the approval ceremony, reading the
    repository's own .env.gateway as untrusted DATA — never sourced or
    executed.

    Plan 9.96, Task 5 Batch 3 Step 4: earlier checkout-root Gateway launcher scripts
    previously did `source .env.gateway` (bash) or hand-parsed it into the
    invoking shell's own environment (PowerShell) — either way, executing
    or copying repository-controlled file content into the operator's
    shell. This command replaces that: .env.gateway is parsed the same way
    resolve_provider_credentials/resolve_shared_secret parse any other
    .env.gateway (as key=value data, never `source`d), its permissions are
    validated first, the safe snapshot is displayed, and a short-lived
    HMAC-signed GatewayChildManifest is built and passed to the real
    optimus_gateway subprocess via --bind-host/--port/--manifest — never
    through OPTIMUS_LOCAL_GATEWAY_BIND_HOST/PORT env vars.
    """
    _require_tty()

    config_root = resolve_workspace_root(workspace_root)
    env_gateway_path = config_root / ".env.gateway"
    if not env_gateway_path.is_file():
        print(
            f"optimus-trust run-gateway: no .env.gateway found at {env_gateway_path}. Copy .env.gateway.example and add your provider key.",
            file=sys.stderr,
        )
        return 2

    try:
        checked_text = read_config_file_checked(env_gateway_path)  # through the handle it checked (#693)
    except LaunchGateError as exc:
        print(f"optimus-trust run-gateway: {exc.code}: .env.gateway: {exc.detail}.", file=sys.stderr)  # fixed text
        return 2

    dotenv_values = _parse_env_gateway_text(checked_text)  # the one reading this Gateway uses (#686)
    try:
        provider_credentials = resolve_provider_credentials(
            os.environ,
            config_root=config_root,
            keyring_backend=credential_keyring_backend,
            dotenv_values=dotenv_values,
        )
        shared_secret = resolve_shared_secret(
            os.environ,
            config_root=config_root,
            keyring_backend=credential_keyring_backend,
            dotenv_values=dotenv_values,
        )
    except ProviderCredentialConfigurationError as exc:  # #654: an unreadable keychain refuses here too
        print(f"optimus-trust run-gateway: {exc.user_message}", file=sys.stderr)
        return 2

    provider_secrets = provider_credentials.secrets
    if provider_secrets is None or not shared_secret:
        print(
            "optimus-trust run-gateway: no compatible local gateway credentials found in "
            f"{env_gateway_path}. Run `optimus-trust setup-credentials` or edit .env.gateway.",
            file=sys.stderr,
        )
        return 2

    try:  # #671: validated before anything shows or binds it
        base_url = credential_uri_display(
            "OPTIMUS_LOCAL_GATEWAY_BASE_URL", provider_secrets.base_url or "", provider_credentials.base_url_provenance.layer
        )
        tool_environ = require_gateway_tool_urls(
            config_root,
            LaunchEnvironmentSnapshot.capture(os.environ).values,
            dotenv_values=dotenv_values,
        )
    except LaunchGateError as exc:
        print(f"optimus-trust run-gateway: {exc}", file=sys.stderr)
        return 2

    # Display the safe (non-secret) snapshot before starting anything.
    print("optimus-trust run-gateway: effective gateway configuration:")
    print("  Gateway credential: OpenRouter (configured)")
    print(f"  Base URL: {base_url or '(provider default)'}")
    print(f"  Bind: {bind_host}:{bind_port}")
    print()

    # Plan 12.2 Task 5: the Gateway refuses to start unless the manifest binds its own registry, so an
    # untrustworthy registry stops here with a typed message (None while enforcement is inactive).
    # ADR-025: the operator's override from the same trusted config root a launch resolves, composed for this process.
    try:
        operator_paths = resolve_authorized_operator_paths(
            workspace_root=workspace_root,
            snapshot_values=LaunchEnvironmentSnapshot.capture(os.environ).values,
            platform_name=sys.platform,
            trusted_roots=trusted_roots,
        )
        registry_override = operator_override(operator_paths.config_root)
        use_operator_override(registry_override)
        model_registry = auto_approval_literal() if auto else trusted_approval_literal()
    except OperatorPathConfigurationError as exc:
        print(f"optimus-trust run-gateway: {exc.user_message}", file=sys.stderr)
        return 2
    except (BindingError, RegistryError, LaunchGateError) as exc:
        print(f"optimus-trust run-gateway: model registry is not trustworthy ({refusal_text(exc)}).", file=sys.stderr)
        return 2

    workspace_identity = resolve_workspace_identity(workspace_root)
    hmac_key_source = KeyringApprovalStore(keyring_backend=credential_keyring_backend, runtime_root=trusted_roots.approval_runtime_root)
    approval = None
    # ADR-025: with the registry now operator data, this command signs only a registry hash that the workspace's durable
    # launch approval already binds, so composing a changed override never authorizes itself.
    if model_registry is not None:
        try:
            approval = hmac_key_source.read_durable(workspace_identity.digest)
        except ApprovalError as exc:
            if exc.code in {"LOCK_CONTENTION", "LOCK_FAILED", "APPROVAL_STORE_READ_FAILED", "HMAC_KEY_MISSING", "HMAC_KEY_INVALID"}:
                raise  # #433, #713: a store or key failure is not a missing approval; main reports it as typed
            approval = None
        # Plan 12.4 Design 1: the Auto composition is signed only under an approval that binds its name too, and an
        # ordinary run never under an Auto approval.
        if (
            approval is None
            or approval.security_literals.get(APPROVAL_LITERAL_NAME) != model_registry
            or approval.security_literals.get(COMPOSITION_LITERAL_NAME) != (AUTO_COMPOSITION if auto else None)
        ):
            print(
                "optimus-trust run-gateway: MODEL_REGISTRY_NOT_APPROVED: no durable launch approval for this workspace "
                "binds this model registry. Approve the launch first (optimus-trust approve).",
                file=sys.stderr,
            )
            return 2
    security_snapshot_digest = compute_secret_fingerprint(
        provider_secrets.model_provider_api_key + "\x00" + shared_secret,
        field_name="run_gateway_snapshot",
        hmac_key=hmac_key_source.hmac_key,
    )
    # #465 (ADR-036): the accounting a launch under this approval would serve, so an agent can still reuse this Gateway.
    try:
        accounting_dir, accounting = gateway_accounting(
            operator_paths.config_root,
            None if approval is None else approval.security_literals.get(ACCOUNTING_LITERAL_NAME),
            log=lambda msg: print(msg, file=sys.stderr),
        )
    except LocalInfrastructureError as exc:
        print(f"optimus-trust run-gateway: {exc.code}: {exc.user_message}", file=sys.stderr)
        return 2

    memory_dir, memory_index = gateway_memory_index(
        operator_paths.config_root,
        None if approval is None else approval.security_literals.get(MEMORY_INDEX_LITERAL_NAME),
        log=lambda msg: print(msg, file=sys.stderr),
    )
    store_dir, memory_store = gateway_memory_store(
        operator_paths.config_root,
        None if approval is None else approval.security_literals.get(MEMORY_STORE_LITERAL_NAME),
        log=lambda msg: print(msg, file=sys.stderr),
    )

    manifest = build_gateway_child_manifest(
        workspace_digest=workspace_identity.digest,
        security_snapshot_digest=security_snapshot_digest,
        provider=provider_secrets.provider,
        base_url=provider_secrets.base_url,
        bind_host=bind_host,
        bind_port=bind_port,
        provider_api_key=provider_secrets.model_provider_api_key,
        shared_secret=shared_secret,
        hmac_key=hmac_key_source.hmac_key,
        policy_version=LAUNCH_POLICY_COMPATIBILITY,
        # Plan 12.2 Task 5: the Gateway refuses to start unless this matches its own registry.
        model_registry=model_registry,
        accounting=accounting,
        memory_index=memory_index,
        memory_store=memory_store,
        # Plan 12.17 Task 2: an enabled Gateway refuses to start unless the launch signed its dependency policy.
        dependency_policy=dependency_manifest_literal(tool_environ, hmac_key_source.hmac_key),
    )
    serialized_manifest = serialize_gateway_child_manifest(manifest)

    child_env: dict[str, str] = {
        "OPTIMUS_LOCAL_GATEWAY_PROVIDER": provider_secrets.provider,
        "OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET": shared_secret,
        **provider_secrets.as_gateway_child_env(),
        # #465 (ADR-036): the same composition an agent expects: this file, with inherited values filling what it omits.
        # #671: the values validated above, not a second read of the file.
        **tool_environ,
    }
    for key in ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP"):
        value = os.environ.get(key, "")
        if value:
            child_env[key] = value

    if with_local_phoenix:
        try:
            otlp_endpoint = ensure_local_phoenix(log=lambda msg: print(msg, file=sys.stderr))
        except LocalInfrastructureError as exc:
            print(f"optimus-trust run-gateway: {exc.code}: {exc.user_message}", file=sys.stderr)
            return 2
        child_env["OTEL_EXPORTER_OTLP_ENDPOINT"] = otlp_endpoint

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "optimus_gateway",
            "--bind-host",
            bind_host,
            "--port",
            str(bind_port),
            "--manifest",
            serialized_manifest,
            *([] if registry_override is None else ["--registry-override", str(registry_override)]),
            *(["--auto-composition"] if auto else []),
            *([] if accounting_dir is None else ["--accounting-root", str(accounting_dir)]),
            *([] if memory_dir is None else ["--memory-index-root", str(memory_dir)]),
            *([] if store_dir is None else ["--memory-store-root", str(store_dir)]),
        ],
        env=child_env,
        shell=False,
        check=False,
    )
    return result.returncode
