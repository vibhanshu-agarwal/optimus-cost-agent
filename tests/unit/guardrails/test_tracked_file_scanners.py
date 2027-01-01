from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from tools.tracked_repository_files import tracked_repository_files

REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True, slots=True)
class WalkerCall:
    key: str
    receiver_shape: str


class _WalkerVisitor(ast.NodeVisitor):
    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.function_name = "<module>"
        self.calls: list[WalkerCall] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        previous = self.function_name
        self.function_name = node.name
        self.generic_visit(node)
        self.function_name = previous

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.visit_FunctionDef(node)

    def visit_Call(self, node: ast.Call) -> None:
        walker = _walker_name(node.func)
        if walker is not None:
            pattern = _literal_pattern(node)
            key = f"{self.relative_path}:{self.function_name}:{walker}:{pattern}"
            receiver = node.func.value if isinstance(node.func, ast.Attribute) else node.func
            self.calls.append(WalkerCall(key=key, receiver_shape=ast.dump(receiver)))
        self.generic_visit(node)


def _walker_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Attribute) and node.attr in {"glob", "iglob", "rglob"}:
        return node.attr
    if isinstance(node, ast.Attribute) and node.attr == "walk" and not (isinstance(node.value, ast.Name) and node.value.id == "ast"):
        return node.attr
    return None


def _literal_pattern(node: ast.Call) -> str:
    if not node.args:
        return "<none>"
    value = node.args[0]
    return value.value if isinstance(value, ast.Constant) and isinstance(value.value, str) else "<dynamic>"


def _walker_calls_from_source(relative_path: str, source: str) -> tuple[WalkerCall, ...]:
    visitor = _WalkerVisitor(relative_path)
    visitor.visit(ast.parse(source))
    return tuple(visitor.calls)


def _tracked_python_files() -> tuple[Path, ...]:
    return tuple(path for path in tracked_repository_files(REPO_ROOT, pathspecs=("tests", "tools")) if path.suffix == ".py")


def _repository_walker_inventory() -> tuple[WalkerCall, ...]:
    calls: list[WalkerCall] = []
    for path in _tracked_python_files():
        relative = path.relative_to(REPO_ROOT).as_posix()
        calls.extend(_walker_calls_from_source(relative, path.read_text(encoding="utf-8")))
    return tuple(calls)


def test_sweep_detects_local_alias_and_parameter_rooted_walkers() -> None:
    source = """
from pathlib import Path
REPO_ROOT = Path(__file__).resolve().parents[1]

def indirect():
    root = REPO_ROOT / "tests"
    return tuple(root.rglob("*"))

def parameter(project_root):
    return tuple((project_root / "src").rglob("*.py"))
"""

    calls = _walker_calls_from_source("synthetic.py", source)

    assert {call.key for call in calls} == {
        "synthetic.py:indirect:rglob:*",
        "synthetic.py:parameter:rglob:*.py",
    }


# Every surviving filesystem walk needs a reviewed reason. Repository-truth walkers
# have no place in this map: they must use tracked_repository_files instead.
ALLOWED_NON_REPOSITORY_WALKERS: dict[str, str] = {
    "tests/integration/context/test_memory_b1_canaries.py:_persisted_files:rglob:*": "Reads the AOF and RDB files copied out of the released test container into tmp_path.",
    "tests/unit/context/test_memory_recovery.py:test_a_full_disk_that_also_refuses_the_failure_record_is_still_a_readable_answer:glob:*.tmp": "Checks that a refused state write left no temporary file in the recovery state folder this test made under tmp_path.",
    "tests/unit/context/test_memory_recovery.py:test_a_location_or_copy_the_os_cannot_write_is_a_readable_answer:glob:.staging-*": "Checks that a refused recovery-copy write left no staging folder in the recovery location this test made under tmp_path.",
    "tests/unit/context/test_memory_backups.py:test_b11_a_failed_write_keeps_the_last_good_backup_and_retries_only_transients:glob:.staging-*": "Checks that no staging folder is left in the backup folder this test made under tmp_path.",
    "tests/unit/context/test_memory_backups.py:test_interrupted_publication_never_counts_staging:glob:.staging-*": "Checks that an interrupted backup left no staging folder in the backup folder this test made under tmp_path.",
    "tests/unit/context/test_memory_backups.py:test_f14_a_crash_while_writing_a_file_leaves_no_generation:glob:.staging-*": "Checks the staging folder an interrupted backup left in the backup folder this test made under tmp_path, then that the next run removed it.",
    "tests/unit/context/test_memory_import.py:test_a_failed_head_swap_keeps_the_last_record:glob:*.tmp": "Checks that a failed swap of the import progress log left no staged head beside the log this test made under tmp_path.",
    "tests/unit/acp/test_guard_refusal_ends_turn.py:_files:rglob:*": "Reads every file of the workspace this test made under tmp_path, to show a refused step changed nothing.",
    "tests/unit/context/test_memory_recovery.py:_files:rglob:*": "Reads every file of the recovery location this test wrote under tmp_path, to show withdrawn text is gone.",
    "tests/unit/context/test_memory_recovery.py:test_a_lost_or_damaged_deletion_journal_publishes_nothing:rglob:*": "Finds a segment of the deletion journal this test's store wrote under tmp_path, to damage it.",
    "tests/unit/context/test_memory_recovery.py:test_a_removed_location_moves_only_on_confirmation_and_the_old_one_is_cleaned:glob:gen-*": "Checks that no generation is left in the old recovery location this test made under tmp_path.",
    "tests/integration/context/test_memory_b1_canaries.py:test_the_canaries_really_are_in_the_source:rglob:*": "Reads the canary repository this test module wrote under tmp_path.",
    "tests/integration/context/test_memory_b1_canaries.py:test_the_host_side_writes_no_cache_or_journal_with_source_text:rglob:*": "Scans the test's own config root and canary repository for leaked text and leftovers.",
    "tests/integration/context/test_memory_native_keyring.py:test_the_real_keyring_holds_the_password_and_no_file_does:rglob:*": "Scans the configuration folder setup wrote under tmp_path for the password.",
    "tests/unit/context/test_memory_store_setup.py:test_store_setup_writes_only_non_secret_files_and_the_keyring_holds_the_password:rglob:*": "Scans the store configuration folder setup wrote under tmp_path for the password.",
    "tests/integration/memory/test_native_keyring.py:test_the_real_keyring_holds_the_password_and_no_file_does:rglob:*": "Scans the store configuration folder setup wrote under tmp_path for the password.",
    "tests/integration/evidence/test_acpx_capture_live.py:test_acpx_capture_streams_into_redaction_gate_without_raw_transcript:rglob:*": "Walks a tmp_path capture created by this test.",
    "tests/integration/evidence/test_collector_redaction_live.py:test_collector_redaction_live_os_keyring_and_public_gate:rglob:*": "Walks the test-created capture tree.",
    "tests/integration/evidence/test_collector_redaction_live.py:test_collector_redaction_live_os_keyring_and_public_gate:rglob:artifact": "Finds generated artifact directories in the test capture.",
    "tests/integration/evidence/test_collector_redaction_live.py:test_collector_redaction_live_os_keyring_and_public_gate:rglob:process_dump-*.bin": "Finds generated dump fixtures in the test capture.",
    "tests/integration/evidence/test_mixed_artifact_gate.py:test_mixed_artifact_dispositions:rglob:*": "Walks a tmp_path mixed-artifact fixture.",
    "tests/integration/evidence/test_mixed_artifact_gate.py:test_mixed_artifact_dispositions:rglob:artifact": "Finds generated artifact directories in a tmp_path fixture.",
    "tests/integration/evidence_handoff/test_authenticated_service.py:test_reviewer_append_success_and_implementer_rejection_live:rglob:*": "Checks files generated beneath the test control root.",
    "tests/integration/evidence_handoff/test_redaction_service.py:_scan_control_and_db:rglob:*": "Scans a live-test control root and database export, not repository source.",
    "tests/investigation/evidence/test_zed_user_data_live.py:_validate_user_data_root:rglob:*": "Validates an operator-supplied Zed user-data tree.",
    "tests/unit/acp/test_main_wiring.py:test_identity_unavailable_at_initial_resolution_never_constructs_store:rglob:debug-acp.ndjson": "Checks that a tmp_path run did not create a debug log.",
    "tests/unit/acp/test_main_wiring.py:test_identity_unavailable_at_initial_resolution_never_constructs_store:rglob:launch-audit.ndjson": "Checks that a tmp_path run did not create a launch audit.",
    "tests/integration/context/test_memory_session.py:test_a_turn_writes_no_body_to_its_manifest_or_the_store:rglob:run-1.json": "Finds the manifest the session wrote under the test's tmp_path.",
    "tests/unit/context/test_memory_tools_and_turns.py:test_an_unsaved_buffer_never_reaches_the_manifest:rglob:run-1.json": "Finds the manifest the session wrote beside the test's tmp_path.",
    "tests/unit/guardrails/test_file_policy.py:test_names_and_a_full_walk_agree_on_ordinary_text:walk:<none>": "The file policy's own walk of the workspace this test wrote under tmp_path.",
    "tests/unit/context/test_memory_tools_and_turns.py:_tools:walk:<none>": "The file policy's own walk of the workspace this test wrote under tmp_path.",
    "tests/unit/tools/test_atomic_write.py:test_a_leftover_staging_file_is_never_indexed_listed_or_attached:walk:<none>": "The file policy's own walk of the workspace this test wrote under tmp_path.",
    "tests/unit/context/test_memory_tools_and_turns.py:test_a_turn_shows_verified_excerpts_scope_and_writes_a_manifest_without_bodies:rglob:run-1.json": "Finds the manifest the session wrote under the test's tmp_path.",
    "tests/unit/context/test_memory_setup.py:test_setup_writes_only_non_secret_files_and_the_keyring_holds_the_password:rglob:*": "Scans the configuration folder setup wrote under tmp_path for the password.",
    "tests/unit/docs/test_plan_directory_hygiene.py:test_plan_archive_is_flat_and_contains_no_registered_live_plan:glob:*.md": "C-MP1 intentionally observes plan-root worktree state, including untracked files.",
    "tests/unit/docs/test_plan_directory_hygiene.py:test_plan_root_contains_only_governance_and_registered_live_plans:glob:*.md": "C-MP1 intentionally observes plan-root worktree state, including untracked files.",
    "tests/unit/docs/test_plan_directory_hygiene.py:test_separately_named_amendments_cannot_be_live_root_plans:glob:*.md": "C-MP1 intentionally observes plan-root worktree state, including untracked files.",
    "tests/unit/evidence/test_gate.py:test_screenshot_with_matching_approval_promotes:rglob:*.partial": "Checks a tmp_path promotion workspace for partial files.",
    "tests/unit/evidence/test_structured_ingress.py:_file_tree_text:rglob:*": "Reads a caller-supplied test fixture tree.",
    "tests/unit/evidence_handoff/test_auth.py:test_no_token_persisted_under_control_root:rglob:*": "Checks a tmp_path control root for leaked tokens.",
    "tests/unit/evidence_handoff/test_signing_key_custody_resolve.py:test_r4_durable_key_lives_in_keyring_not_chmod_file:rglob:*": "Checks a tmp_path custody root for key files.",
    "tests/unit/gates/test_mutation_flow.py:apply_candidate:rglob:*": "Applies mutations to a temporary candidate tree.",
    "tests/unit/guardrails/test_file_policy.py:_reasons:walk:<none>": "Walks a tmp_path workspace each test creates, through the file policy under test.",
    "tests/unit/guardrails/test_file_policy.py:test_full_walk_reuses_ancestor_matches_without_changing_file_decisions:walk:<none>": "Walks this test's tmp_path workspace to compare file decisions with direct policy decisions and check shared ancestor matches.",
    "tests/unit/guardrails/test_file_policy.py:test_full_walk_forgets_folder_matches_when_ignore_files_are_refreshed:walk:<none>": "Resumes the file policy walk over this test's tmp_path workspace after changing its ignore rules to check folder match invalidation.",
    "tests/unit/agent/test_workspace_context.py:test_pack_checks_ignore_rules_again_for_each_required_file:walk:<none>": "Captures the scan's policy revision for this test's tmp_path workspace before the test changes ignore rules during packing.",
    "tests/unit/acp/test_workspace_name_punctuation.py:test_a_leftover_staging_file_is_never_a_literal_candidate_and_never_attached:walk:<none>": "Walks the tmp_path workspace this test creates, through the file policy, to show a staging file is never listed.",
    "tests/unit/tools/plan1126_runtime_audit/test_checkpoints.py:test_checkpoint_write_failure_preserves_prior_file_and_removes_temp:glob:<dynamic>": "Checks a tmp_path checkpoint directory for temporary files.",
    "tests/unit/tools/plan1126_runtime_audit/test_current_measurement.py:test_a_later_stage_failure_leaves_earlier_evidence_verifiable:glob:*.evidence.json": "Finds the evidence sidecars generated in this test's tmp_path to prove a later stage failure preserves earlier, still-verifiable evidence.",
    "tests/unit/tools/plan1126_runtime_audit/test_current_measurement.py:test_an_identical_result_reseals_idempotently:glob:*.evidence.json": "Counts the evidence sidecars generated in this test's tmp_path to establish that an identical result reseals idempotently to one file.",
    "tests/unit/tools/plan1126_runtime_audit/test_current_measurement.py:test_duplicate_entries_in_one_run_are_refused_before_any_measurement:glob:*.evidence.json": "Checks that a refused run generated no evidence sidecar in its isolated tmp_path output directory.",
    "tests/unit/tools/test_evidence_gather.py:test_collect_keeps_a_valid_one_shot_handle_on_the_private_route:rglob:*": "Scans the temporary capture tree this test generated for any persisted synthetic handle.",
    "tests/unit/tools/test_evidence_gather.py:test_collect_keeps_a_valid_one_shot_handle_on_the_private_route:rglob:acp-debug-suffix.ndjson": "Checks that a refused one-shot run left no debug artifact in its test-created capture tree.",
    "tests/unit/tools/test_evidence_gather.py:test_collect_keeps_a_valid_one_shot_handle_on_the_private_route:rglob:collect-result.json": "Finds the temporary run summary to verify runtime provenance or establish its absence on refusal.",
    "tests/unit/tools/test_run_redaction_gate_live_evidence.py:promote:glob:acpx-*": "Reads both test-generated ACP capture streams before promotion to check that the synthetic handle was masked.",
    "tests/unit/tools/test_run_redaction_gate_live_evidence.py:test_one_shot_redaction_captures_through_the_private_launch:glob:acpx-*": "Checks that the generated capture files were removed from the temporary workspace.",
    "tests/unit/tools/test_evidence_gather.py:test_redact_promotes_text_and_writes_report_then_inspect_is_body_free:rglob:artifact": "Finds generated artifact directories beneath tmp_path.",
    "tests/unit/tools/test_evidence_gather.py:test_unknown_adapter_fails_before_fixture_mutation:rglob:*": "Snapshots a test-created capture tree before and after failure.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:_scan_tree_for_canary:rglob:*": "Scans a caller-supplied isolated Zed fixture tree.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:fake_launch:glob:p1119-real-zed-*": "Discovers test-created throwaway workspaces.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:fake_launch_with_boundary_asserts:glob:p1119-real-zed-*": "Discovers test-created throwaway workspaces.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:test_prepare_probe_excludes_gitignored_secret_like_files:rglob:*": "Inspects an isolated temporary Git fixture including ignored files.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:test_real_zed_revoke_failure_retains_workspace_and_blocks_publish:glob:p1119-real-zed-*": "Discovers retained test workspaces after a simulated failure.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:test_real_zed_revoke_interrupt_retains_workspace_and_records_remediation:glob:p1119-real-zed-*": "Discovers retained test workspaces after a simulated interrupt.",
    "tests/unit/tools/test_probe_p11_zed_session_load.py:test_real_zed_sidecar_and_bundle_include_bounded_sanitized_child_stderr_excerpt:rglob:*": "Inspects generated files in an isolated probe workspace.",
    "tools/evidence_handoff_live_support/canary.py:scan_raw_canaries:rglob:*": "Scans an operator-selected evidence tree whose files are not repository assets.",
    "tests/unit/tools/test_qualification_assess.py:_seal:rglob:*": "Seals the scripted run folder this test created in its tmp_path.",
    "tests/unit/tools/test_qualification_assess.py:_snapshot:rglob:*": "Snapshots a test-created sealed run folder to prove assess never writes to it.",
    "tools/evaluate_context_summarizer.py:verify_run:rglob:*": "Lists one operator-named sealed evidence folder outside the repository, to refuse any file its manifest does not seal.",
    "tools/plan12_memory/evaluate.py:validate_cases:glob:*.json": "Validates the one fixture directory the caller names, as it stands, so a new or edited case file is checked before it is committed; it does not recurse.",
    "tools/plan12_memory/client_probe.py:scan_sinks:rglob:*": "Scans the operator-released Zed state and log directories outside the repository for synthetic canaries; every file there is a candidate sink, tracked or not.",
    "tools/plan12_memory/probe_child.py:embed:rglob:*": "Sizes the embedding-model cache under the ignored probe directory outside source control; it reads file sizes only.",
    "tools/plan12_memory/probe_child.py:model_fetch:rglob:*": "Digests and sizes the downloaded model snapshot under the ignored probe directory, to bind it to its published digests and budget.",
    "tools/plan12_memory/probes.py:_tree_bytes:rglob:*": "Sizes the isolated probe venv under the ignored probe directory to enforce the download limit; it reads file sizes only.",
    "tools/plan12_stage_c_schedule.py:verify_workspace:rglob:*": "Lists one generated Stage C run workspace outside the repository, to refuse any entry its fixture does not name before the first launch.",
    "tools/probe_p11_zed_session_load.py:throwaway_tree_digest:rglob:*": "Digests a newly created throwaway Zed tree.",
    "tools/evidence_gather_support/plan117_current_client_collector.py:_locate_zed_binding_database:rglob:*.sqlite": "Scans the generated per-launch Zed profile and requires one schema-valid binding database. Unreadable, out-of-profile or ambiguous candidates fail closed.",
    "tools/plan1126_runtime_audit/measurement.py:current_bytecode_cache:rglob:*.pyc": "Inspects the executing interpreter's private bytecode cache (PYTHONPYCACHEPREFIX) for generated .pyc files; a fresh measurement refuses a cache any earlier compilation could have populated. Generated cache files are deliberately outside repository-truth inventory.",
    "tools/run_plan1126_runtime_audit.py:_path_fingerprint:rglob:*": "Handles explicitly supplied external harness directories; repository paths use tracked inventory.",
    "tools/run_redaction_gate_live_evidence.py:_promote_and_record:glob:<dynamic>": "Finds generated live-evidence artifacts selected by the operator.",
    "tools/run_redaction_gate_live_evidence.py:run_drive_acp_only:rglob:*": "Scans a generated ACP evidence workspace.",
    "tools/run_redaction_gate_live_evidence.py:run_inspect:rglob:*": "Inspects a generated live-evidence output tree.",
    "tools/run_redaction_gate_live_evidence.py:run_inspect:rglob:manifest.json": "Finds generated manifests in a live-evidence output tree.",
    "tools/run_redaction_gate_live_evidence.py:run_verify:rglob:*": "Verifies a generated live-evidence output tree.",
    "tools/testing/coverage_products.py:_bound_record:glob:*/run.json": "Finds this checkout's run-context records in the git-ignored tmp/test-runs folder; they are run evidence written by test sessions, not repository files.",
    "tools/testing/coverage_products.py:main:glob:*/run.json": "Finds this checkout's run-context records in the git-ignored tmp/test-runs folder for the CI partition facts; run evidence, not repository files.",
    "tests/unit/tools/test_coverage_products.py:test_the_one_eligible_full_session_is_found_among_nested_collection_and_foreign_records:glob:tmp/test-runs/*/run.json": "Lists run records this test planted in its tmp_path.",
    "tests/unit/tools/test_coverage_products.py:test_two_eligible_sessions_or_none_bind_nothing:glob:tmp/test-runs/*/run.json": "Lists run records this test planted in its tmp_path.",
    "tools/verify_plan99_noneditable_install.py:select_wheel:glob:*.whl": "Selects a wheel generated in an isolated build directory.",
    "tools/check_product_coverage.py:run_full_suite:glob:.coverage*": "Removes generated coverage data files (`.coverage`, `.coverage.<suffix>`) at the repository root before the one full-suite run; run output, never repository assets.",
    "tests/unit/acp/test_main5_guard.py:_guarded_probe:glob:*.jsonl": "Reads refusal rows written by this helper's guarded child in its tmp_path log directory.",
    "tests/unit/acp/test_main5_guard.py:test_ambiguous_directory_descriptor_is_refused_and_recorded:glob:*.jsonl": "Reads the ambiguous-descriptor refusal ledger generated beneath this test's tmp_path.",
    "tests/unit/acp/test_main5_guard.py:test_audit_guard_allows_pipe_file_descriptors:glob:*.jsonl": "Checks the fixture child's tmp_path guard ledgers for unexpected pipe-descriptor refusals.",
    "tests/unit/acp/test_main5_guard.py:test_explicit_fake_known_folder_adapter_succeeds_without_violation:glob:*.jsonl": "Checks the fake known-folder child's tmp_path refusal ledgers for unintended violations.",
    "tests/unit/acp/test_main5_guard.py:test_guard_records_census_event_names_only:glob:*.census": "Reads the child-generated tmp_path census ledger to verify sanitized audit event names.",
    "tests/unit/acp/test_main5_guard.py:test_guard_refusal_row_has_fixed_code_and_process_identity_only:glob:*.jsonl": "Reads the tmp_path refusal ledger to assert its fixed code and process-identity-only schema.",
    "tests/unit/acp/test_main5_guard.py:test_guard_spawn_ledger_classifies_python_argument_shape_without_text:glob:*.spawn": "Reads tmp_path spawn ledgers to verify argument-shape classifications without raw argument text.",
    "tests/unit/acp/test_main5_guard.py:test_guard_spawn_ledger_joins_venv_launcher_to_guarded_runtime:glob:*.spawn": "Reads the fixture's tmp_path spawn ledgers to join launcher and guarded-runtime identities.",
    "tests/unit/acp/test_main5_guard.py:test_guard_spawn_ledger_records_short_no_site_child_without_arguments:glob:*.spawn": "Reads tmp_path spawn ledgers to verify the short no-site child is recorded without arguments.",
    "tests/unit/acp/test_main5_guard.py:test_real_known_folder_adapter_is_refused_and_recorded:glob:*.jsonl": "Reads the fixture-created refusal ledger to verify real known-folder adapter access is refused.",
    "tests/unit/acp/test_main5_guard.py:test_suppressed_write_violation_is_recorded_without_writing:glob:*.jsonl": "Reads tmp_path refusal ledgers to verify a caught write violation remains recorded.",
    "tools/testing/test_main5_runner.py:test_attempt_activation_is_unshadowable_idempotent_and_config_owned:glob:*.jsonl": "Reads refusal ledgers in the temporary activation fixture to verify configuration tampering is refused without disclosing content.",
    "tools/testing/test_main5_runner.py:test_attempt_activation_is_unshadowable_idempotent_and_config_owned:glob:<dynamic>": "Reads only the fixture child PID's spawn ledger in its temporary attempt to verify activation is idempotent.",
    "tools/testing/test_main5_runner.py:test_runner_uses_attempt_venv_not_shared_venv:glob:*.jsonl": "Reads the runner-under-test's temporary control and scored ledgers to verify control/scored separation.",
    "tests/integration/usage/test_durable_capture_postgres.py:test_a_killed_writer_recovers_through_production_delivery_with_exact_rows:glob:seg-*.log": "Lists the outbox segments of the killed child's stream under this test's tmp_path config root.",
    "tests/unit/tools/test_run_context_child_sites.py:_census_child:glob:*.jsonl": "Reads the census rows that this test's own child wrote into its tmp_path.",
    "tools/testing/test_main5_runner.py:test_scoped_plugin_contains_publication_failure_and_removes_only_own_temp:glob:.shutdown-probe-*.tmp": "Inspects generated staging files in this test's tmp_path collector attempt to verify publication failure and cleanup containment.",
    "tools/testing/test_main5_runner.py:test_scoped_plugin_review_target_appearing_at_publication_is_preserved:glob:.shutdown-probe-*.tmp": "Checks generated staging files in this test's tmp_path collector attempt after a competing target prevents publication.",
    "tools/plan12_memory/m1_scale.py:count_corpus:walk:<none>": "Counts the corpus root the manually run measurement tool was given, its own copy under its work folder, not repository truth.",
    "tools/plan12_memory/m1_scale.py:edit_target:rglob:<dynamic>": "Lists files of one kind in the measurement tool's own corpus copy under its work folder, then asks the product's file policy which one it admits.",
    "tools/plan12_memory/m5a2_evaluate.py:_foreign_code:glob:*/__init__.py": "Lists the packages directly under one checkout's src, to refuse an interpreter that imports them from another checkout.",
    "tools/plan12_memory/m5a_capacity.py:run:walk:<dynamic>": "Not a filesystem walk: `ClosureSession.walk` resolves a Maven dependency closure over POM models already in memory.",
    "tools/plan12_memory/m5a_evaluate.py:replay_root:walk:<dynamic>": "Not a filesystem walk: `ClosureSession.walk` resolves a Maven dependency closure over the evaluator's digest-checked corpus models in memory.",
    "tools/plan12_memory/m5a_capacity.py:warm:walk:<dynamic>": "Not a filesystem walk: `ClosureSession.walk` resolves the warm gate's Maven dependency closure over POM models already in memory.",
    "tools/plan12_memory/m5b_probe.py:probe:glob:[mM]5b*": "Digests the probe's own source files beside it, committed or not, to bind an attempt to the code that ran.",
    "tests/unit/tools/test_plan12_memory_m7_evaluate.py:test_an_opening_that_cannot_be_written_whole_opens_nothing:glob:*search.json*": "Lists the report files this test's own run left in its tmp_path, to prove none is half written.",
    "tests/unit/tools/test_plan12_memory_m5a.py:test_qualification_writes_the_opening_record_before_reading_and_never_records_a_gold_value:glob:gold-opening-*.json": "Lists the opening records this test's own qualification wrote, or must not have written, in its tmp_path kit's seal folder.",
    "tests/unit/tools/test_plan12_memory_m5a.py:test_qualification_refuses_before_the_opening_and_leaves_the_gold_unopened:glob:gold-opening-*.json": "Lists the opening records this test's own qualification wrote, or must not have written, in its tmp_path kit's seal folder.",
    "tests/unit/tools/test_plan12_memory_m5a.py:test_the_retired_gold_and_any_other_gold_path_are_refused_before_the_opening:glob:gold-opening-*.json": "Lists the opening records this test's own qualification wrote, or must not have written, in its tmp_path kit's seal folder.",
    "tests/integration/memory/test_dependency_native_m5a2.py:python_project:glob:python*/site-packages": "Finds the site-packages folder of the virtual environment this test made under tmp_path.",
    "tests/integration/memory/test_dependency_native_m5a2.py:tree:rglob:*": "Digests every file of the workspace this test made under tmp_path, ignored ones too, to show a native check changed nothing.",
    "tests/unit/context/test_dependency_native.py:in_the_runs_own:rglob:*": "Lists the caches a native check made for its tool in the run's scratch folder under tmp_path, to show what the tool would find.",
    "tests/unit/context/test_dependency_native.py:execute:rglob:*": "Reads the scratch copy the native check under test made of a tmp_path workspace, to show what the tool would see.",
    "tests/unit/agent/test_dependency_grounding.py:test_a_change_between_the_check_and_the_replace_refuses:rglob:*.tmp": "Shows the refused replace left no staging file in this test's tmp_path workspace.",
    "tests/unit/tools/test_plan12_memory_m7_map.py:_bytes:rglob:*.java": "Compares the made-up Java files under tmp_path before and after the timing schedule's edits, to show each edit is undone.",
    "tools/plan12_memory/m7_map_keys.py:altered:rglob:*": "Compares the pinned checkouts of the manually run Plan 12.23 timing and comparison, under their ignored work folder, with the pinned commit; an untracked file there must be found too.",
    "tools/plan12_memory/m7_map_free.py:_there:rglob:*": "Asks whether one folder of the manually run comparison's pinned checkout holds a file that the product's file policy admits, now and on the disk; it reads no file and judges nothing about the commit.",
    "tests/unit/context_engine/test_project_map.py:names:rglob:*": "The project map tests' stand-in workspace lists the files of its own tmp_path folder.",
}


def test_every_filesystem_walker_is_migrated_or_has_a_reviewed_non_repository_reason() -> None:
    inventory = _repository_walker_inventory()
    actual = {call.key for call in inventory}

    assert actual == set(ALLOWED_NON_REPOSITORY_WALKERS), (
        "unreviewed filesystem walkers: "
        f"{sorted(actual - set(ALLOWED_NON_REPOSITORY_WALKERS))}; "
        "stale walker rationales: "
        f"{sorted(set(ALLOWED_NON_REPOSITORY_WALKERS) - actual)}"
    )
    assert all(reason.strip() for reason in ALLOWED_NON_REPOSITORY_WALKERS.values())
