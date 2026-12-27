# Phase 1 Implementation Roadmap

This roadmap preserves the current decomposition derived from the authoritative PDF docs so future work can continue even if this chat context is unavailable.

The PDFs under `docs/*.pdf` remain authoritative. This file is a planning companion, not a replacement for the HLD, LLD, Guardrails Strategy, Roadmap, or Test Strategy.

## Roadmap Rules

- Keep each implementation plan sized to roughly 2-3 weeks of human development effort.
- Use Spec-Driven Development for architectural changes.
- Use TDD for implementation: write the failing test, watch it fail, implement the minimum code, then refactor.
- Keep local runtime credentials limited to `OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY`.
- Do not introduce local Tavily, OpenAI, OpenRouter, GLM, LangSmith, or provider keys.
- If HLD, LLD, and Test Strategy conflict, stop and resolve the conflict before coding.

## Operator Provenance

Plan numbers are scheduling labels, not stable or immutable evidence identifiers. For evidence,
approvals, and historical claims, use commit SHAs, approval-record digests, and file paths; never
rely on a plan number alone.

## Cross-Cutting: Context Window Optimization & Intelligent Selection

Context Window Optimization - with Intelligent Selection as the primary control plane and Intelligent Pruning as one named strategy inside it - is core Phase 1 architecture, not an optional later-phase optimization. It governs how evidence, tool output, and conversation state get selected, packed, compacted, and evicted across the plans below, and it is tracked here so it stays visible even though it is not yet scheduled as its own plan.

**Canonical source:** `docs/context-window-optimization-strategy.md` is the standalone, senior-architect-approved canonical design note for this initiative. It stays standalone - intentionally separate from the HLD, LLD, and Test Strategy PDFs - until gates, traces, and ablations are defined and calibrated. See "PDF fold-in" below.

**Placeholder targets stay placeholders.** Values such as the >= 15% fully-loaded cost savings target, the "no material regression" threshold, latency/cache-hit baselines, and cooldown windows are calibration items, not release gates. Do not wire them into Test Strategy or the release-gate runner as pass/fail thresholds until they are calibrated on Optimus eval runs.

**How the existing plans carry this initiative:**
- Plan 7 owns the cost-attribution prerequisite: every prompt block, retrieval/compression/summarization/reranking step, and model call must be attributable by strategy, stage, `run_id`/`session_id`, token count, `cost_usd`, `cache_hit`, model, and provider. Without this, the selection layer's cost gates are not measurable.
- Plan 8 (extended by Plan 8.5) owns leaving room in the fitness-gate and release-gate machinery for the offline promotion gates, the baseline/ablation plan, and context-regret checks defined in the design note - without binding them in as enforced gates yet.
- Plans 4, 5, 6, 6.5, and 9 supply the context-selection inputs this initiative packs and scores, but do not implement selection themselves: Plan 4 provides evidence-ledger and tool-output-trust signals, Plans 5, 6, and 6.5 provide the guardrail, MCP, runtime-trust, and config-trust signals that feed freshness/trust gating, and Plan 9 provides loop state and skill-selection signals for on-demand procedural context.

**PDF fold-in:** the HLD, LLD, and Test Strategy PDFs remain authoritative and untouched by this initiative for now. Only the accepted policy folds into those PDFs, and only after calibration baselines, trace fields, ablation criteria, and promotion gates are accepted.

## Plan 1: Core Runtime, ACP Transport, and Test Harness

**Plan file:** `docs/superpowers/plans/archive/2026-07-01-core-runtime-acp-transport.md`

**User story:** As a local ACP client, I can send framed JSON-RPC requests and receive deterministic responses.

**Source anchors:**
- LLD sections covering ACP framing, stream transport, task lifecycle, and Sprint 1 Transport & Protocol gates.
- Test Strategy Schema Validation Tests and Phase 1 Release Gates.

**Notes:** Do not cite Test Strategy section 5 for transport/framing ownership. Section 5 is Mode and State Transition Tests. The real transport/framing ownership appears in the schema validation and release-gate transport material.

**Known follow-up:** Plan 1 is a transport foundation slice, not the full Sprint 1 transport sign-off. Continuous stdio serving, the 50-burst fragmented-header simulation, Task Manager semantics beyond dispatcher-level duplicate tracking, max declared body-size enforcement that maps oversized bodies to `-32600 Invalid Request`, and any buffered-reader treatment for zero-length frames with trailing bytes should be handled in a transport hardening task before the final release gate.

## Plan 2: Mode, State Machine, and Mutation Guard

**User story:** As a user, I can trust Plan/Chat mode to be advisory-only and Agent mode to mutate only after approval.

**Source anchors:**
- Architecture section 7.
- LLD section 4A.
- Test Strategy section 5.

**Expected deliverables:**
- `ExecutionMode`, generation scope classification, lifecycle states, transition validator, `AwaitingApproval`, `MutationGuard`, and `assert_mutation_allowed()`.
- Tests proving Plan/Chat cannot mutate, Agent mode must pass through approval, invalid transitions fail closed, and mutation tools check the primitive before I/O.

**Scope boundary (2026-09-29):** Plan 2's scope was the enforcement half of HLD §7 Plan/Chat mode (the deliverables above), and that half is delivered. The user-facing advisory-answer half (selecting the mode from an ACP client, answering read-only questions in prose, and non-AGENT conversation) was never in Plan 2's scope. It is tracked as `P12-FU-1` in the [Consolidated Deferred Follow-Ups backlog](2026-07-23-consolidated-deferred-followups-backlog.md), designated to Plan 12. This does not reopen Plan 2.

## Plan 3: Gateway-Only Configuration and Gateway Client

**User story:** As a developer, I run locally with only `OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY`; all provider credentials stay gateway-side.

**Source anchors:**
- Architecture sections 5A and 11.
- LLD section 0A.
- Test Strategy section 7.

**Expected deliverables:**
- Gateway settings model, trusted origin validation, production-mode rules, authorization header construction, provider-key rejection, `/v1/responses` request shape, and typed gateway error handling.
- Tests proving local provider keys are rejected or ignored according to mode, gateway origins are validated, and no local provider key is needed for a mocked full run.

## Plan 4: Tool Policy and Evidence Acquisition

**User story:** As the agent runtime, I authorize tool calls deterministically and record external evidence with gateway usage.

**Source anchors:**
- Architecture section 8.
- LLD section 9 and Evidence Ledger material.
- Test Strategy section 6.

**Expected deliverables:**
- `ToolInvocationPolicy`, reason codes, local-first evidence policy, web search/extract request wrappers, URL provenance checks, per-run call caps, and `EvidenceLedgerEntry`.
- Tests proving web search requires a trigger, extract URLs must come from approved search results, call caps are atomic, and gateway usage propagates into evidence records.

## Plan 5: Permission Engine, Pre-Tool Guard, and Shell Safety

**User story:** As a project owner, I can enforce deny-before-allow permissions and block unsafe shell/file/network operations before execution.

**Source anchors:**
- Guardrails Strategy sections 2-4.
- LLD section 12A.
- Test Strategy sections 14.1-14.3.

**Expected deliverables:**
- `PermissionPolicy`, `PermissionDecision`, `PreToolGuard`, impact classification, and local deterministic `CommandSafetyValidator`.
- Tests for deny precedence, mode short-circuiting, human approval holds, destructive commands, pipe-to-shell patterns, env/credential reads, ANSI controls, insecure transport, network egress, and Unicode/homoglyph confusion.

## Plan 6: Prompt-Injection, MCP Trust, and CI Guardrail Parity

**User story:** As a maintainer, I can prevent poisoned repo/MCP metadata from widening trust and verify guardrails locally and in CI.

**Source anchors:**
- Guardrails Strategy sections 5-6.
- LLD section 12B.
- Test Strategy sections 14.4-14.7.

**Expected deliverables:**
- Prompt-injection fixture handling, MCP autoload denial, trusted MCP registration flow, pre-commit rule parity, CI clean-environment re-checks, and bypass tests.
- Tests proving poisoned config cannot escalate permissions, cloned repo MCP servers do not auto-load, `--no-verify`/unsafe env/network patterns are caught by gates, and local/CI checks exercise the same rule set.

## Plan 6.5: Guardrail Hardening and MCP Runtime Trust Wiring

**Plan file:** `docs/superpowers/plans/archive/2026-07-04-plan-6-5-guardrail-hardening-mcp-runtime-trust.md`

**User story:** As a maintainer, I can close Plan 6 review/CI gaps before usage accounting depends on stable guardrail and MCP trust events.

**Source anchors:**
- Plan 6 review follow-ups and CI findings.
- Guardrails Strategy sections 5-6.
- LLD sections 12A and 12B.
- Test Strategy sections 14.1-14.7.

**Expected deliverables:**
- Missing-path fail-closed handling for MCP manifest scans, env-aware git bypass hardening, maintained Unicode confusable detection, and runtime MCP trust wiring.
- Tests proving unreadable MCP manifests block cleanly, `GIT_CONFIG_*` and alias/hook bypasses are caught at the shell/pre-tool boundary, Unicode spoofing detection is shared by config and command scanners, and MCP runtime calls cannot bypass the trust registry.

## Plan 7: Usage Accounting, Evidence Ledger, and Observability

**Plan file:** `docs/superpowers/plans/archive/2026-07-04-usage-accounting-evidence-ledger-observability.md`

**User story:** As a FinOps reviewer, I can reconcile every billable call from gateway response to persisted usage and evidence records.

**Source anchors:**
- Architecture sections 4, 5, and 12.
- LLD sections 9E, 10, 10A, and 11A.
- Test Strategy section 8.

**Expected deliverables:**
- `GatewayUsage`, `ProviderUsage`, usage accounting service, Redis HASH/TimeSeries adapter boundaries, JSONL telemetry event schema, and reconciliation methods.
- Tests proving `gateway_request_id`, provider, cache_hit, billing_units, cost_usd, native_unit, optimus_credits_debited, model/version, run_id, and session_id are recorded from gateway response fields and not estimated post-hoc.

## Plan 8: Retry, Fitness Gates, Golden Tasks, and Release Gate

**Plan file:** `docs/superpowers/plans/archive/2026-07-05-retry-fitness-gates-golden-tasks-release-gate.md`

**User story:** As a release owner, I can prove the system fails closed, retries boundedly, passes coverage, and completes Gateway-only credential release gates.

**Source anchors:**
- Architecture sections 3, 6, 9, and 12.
- LLD section 11.
- Test Strategy sections 9, 12, and 13.

**Expected deliverables:**
- Failure classification, retry/backoff policy, max 3 transient retries, composite gate results, golden task fixtures, and release-gate runner.
- Tests proving permanent failures do not retry, transient failures cap at 3 attempts, gate failures leave no partial writes, golden tasks validate expected mode/tools/cost band/final state, and full release gate runs with only Optimus credentials.

## Plan 8.5: Release-Gate Hardening and Golden-Harness Wiring

**Plan file:** `docs/superpowers/plans/archive/2026-07-06-plan-8-5-release-gate-hardening.md`

**User story:** As a release owner, I can trust that shadow-workspace promotion matches exactly what the fitness gates evaluated, that the zero-upstream-credential scanner covers every local artifact that could leak a provider key, and that the Phase 1 release-gate CLI can actually reach a real PASS end-to-end.

**Source anchors:**
- PR #21 code review (2026-07-06).
- Plan 8 plan file "Notes for reviewers" and Deferred Follow-Ups (P8-FU-1 deletion propagation, unchecked golden-harness CLI and staging Gateway E2E items).
- Test Strategy sections 9, 12, and 13 (same anchors as Plan 8 — this closes gaps against existing requirements, it does not add new ones).

**Expected deliverables** (each maps to a review finding; keep traceability during implementation):

1. **Shadow-workspace deletion propagation** — `changed_paths()` / `promote_shadow_changes()` must detect and promote file deletions (present in `workspace_root`, absent from `shadow_root`), preserving rollback-on-partial-promotion-failure. Closes P8-FU-1 and Critical Issue #1: gates can evaluate a shadow tree missing a file while promotion never removes it from the real workspace, so promoted state can diverge from what passed.
2. **Zero-upstream-credential scanner default wiring** — the Gateway-only credential gate in `build_phase1_release_gates()` currently scans only `.env`, `.env.local`, and `pyproject.toml`, while `scan_local_credentials()` supports arbitrary `config_paths`. Either extend the default scan surface to every local artifact the release runner produces or reads, or explicitly document and test the accepted scan boundary so the gap is a reviewed decision, not an implicit one.
3. **Golden-harness wiring for the default CLI** — `tools/run_phase1_release_gate.py` fails by default (`golden task harness not configured`) because no harness is injected. Provide either a deterministic local harness that runs `phase1_golden_tasks.json` against the real runtime with only Optimus credentials, or a documented CLI flag/config path to supply one, plus an explicit decision on whether staging Gateway E2E is required for Sprint 1 sign-off or stays a documented manual step. Closes Plan 8 PR unchecked test-plan items.
4. **Release-gate command timeout** — `CommandGate` / `_run_command` has no `subprocess` timeout; a hung test run would hang the release gate indefinitely. Add a bounded timeout with a failed-gate result on expiry.
5. **Shadow-workspace copy cost** — `ShadowWorkspace` recreates a full `copytree` on every gated-retry attempt, ignoring only `.git`, `__pycache__`, `.pytest_cache`. Add a broader/configurable ignore list (`.venv`, `node_modules`, build/dist output, etc.) and/or reuse one shadow copy across retry attempts instead of recopying from scratch each time.
6. **Fitness-gate telemetry cost accuracy** — `GatedRetryRunner._emit_fitness_gate` hardcodes `cost_usd=Decimal("0")` instead of the candidate's actual cost, misreporting gate-attempt cost in telemetry used for Plan 7 reconciliation.
7. **Promotion failure test-hook removal** — `fail_after_promoted_paths` on `ShadowWorkspaceMutationRunner` is a test-only fault-injection parameter on a production-callable signature. Remove it from the runtime API and retain deterministic mid-promotion rollback coverage through a test-only seam (injected copier, promotion strategy, or private test helper). Closes P8-FU-3.
8. **(Optional, lower priority)** Refactor `classify_failure`'s in-function deferred import of `CompositeGateError` into a shared low-level exceptions module, removing the `retry`↔`gates` circular-import workaround.

**Tests proving:**
- A shadow candidate that deletes a file promotes the deletion and still rolls back cleanly on a later promotion failure.
- The zero-upstream-credential gate fails when a provider key is resolvable from any in-scope local artifact, not only the three hardcoded paths.
- The default `tools/run_phase1_release_gate.py` run reaches a real PASS/FAIL against golden-task fixtures without manual harness injection.
- A release-gate command exceeding its timeout is reported as a failed gate rather than hanging.
- Fitness-gate telemetry events carry non-placeholder cost figures.
- Rollback-on-partial-promotion-failure tests remain equivalent or stronger without `fail_after_promoted_paths` on production APIs.

## Plan 9: Bounded Goal Loops and Curated Workflow Skills

**User story:** As an agent operator, I can bound long-running goal loops and load only trusted workflow skills without widening permissions.

**Source anchors:**
- Guardrails Strategy sections 7-8 and 10-11.
- LLD sections 12C and 12D.
- Test Strategy sections 14.8-14.9.

**Priority note:** This is explicit Phase 1 architectural support but appears lower priority than the release-gate foundation because the LLD Sprint 1 checklist and Test Strategy release gates do not foreground it. Keep it explicit so it is not silently dropped.

**Expected deliverables:**
- `GoalLoopController`, `IterationState`, `CompletionEvaluator`, `ProgressLedger`, `LoopBudgetPolicy`, `SkillRegistry`, `SkillManifest`, `SkillTrustPolicy`, and `SkillInvocationPolicy`.
- Tests proving loop stops on completion, max iterations, budget exhaustion, wall-clock limit, repeated failure, and human halt; skill loading only occurs for matched trusted skills and cannot widen the tool surface or override deny rules.

## Plan 9.5: Agent Orchestration and End-to-End Coding Workflow

**Plan file:** `docs/superpowers/plans/archive/2026-07-07-agent-orchestration-end-to-end-coding-workflow.md`

**User story:** As an operator, I can give the local Optimus Agent a normal coding task and receive a planned, approved, guarded, validated, and cost-attributed outcome.

**Expected deliverables:**
- `AgentRunner`, `AgentRunRequest`, `AgentRunResult`, guarded tool adapters, `optimus.agent.run`, and `AgentGoldenTaskHarness`.
- Tests proving Plan/Chat advisory-only behavior, Agent-mode approval before mutation, guarded tool use, bounded-loop stop integration, skill selection, real golden harness execution, and zero-upstream-credential release evidence.

**Completion plan:** `docs/superpowers/plans/archive/2026-07-07-plan-9-5-working-acp-agent-completion.md`

**Mandatory completion deliverables:**
- Spawnable Agent Client Protocol stdio process for IDE integration through `python -m optimus.acp` and `optimus-agent`.
- Agent Client Protocol conformance for newline-delimited JSON-RPC: client-to-agent requests `initialize`, `session/new`, and `session/prompt`; client-to-agent notification `session/cancel`; plus agent-to-client `session/update` and `session/request_permission`.
- Production `AcpStreamServer` wiring with real `GatewayClient`, `AgentRunner`, Redis-backed agent state, configured `workspace_root`, and shared `PreToolGuard`.
- Framed `optimus.agent.run` integration tests through `AcpStreamServer.handle_one()`, including the two-call approval flow.
- Redis-backed persisted plan replay so approved Agent-mode execution uses the exact stored plan text instead of re-planning through a live Gateway.
- Versioned directive prompt contract, typed unparseable-plan failure, and checked-in redacted smoke transcript for real Gateway evidence.
- Operator-friendly startup messages for missing Optimus credentials or missing, unsafe, or unreachable Redis configuration.
- README launch instructions and smoke checks that prove a running agent deliverable, not only importable code.

**Status:** Plan 9.5 is the build plan and is complete when the completion plan's Tasks 0-8 land with their own DoD tests green. Plan 9.5 completion does NOT constitute working-agent sign-off; that gate is owned by Plan 9.6. The smoke-transcript and live-evidence expectations formerly attached to Plan 9.5 have transferred to Plan 9.6.

## Plan 9.6: Live Verification and LLD Alignment

**Plan file:** `docs/superpowers/plans/archive/2026-07-07-plan-9-6-live-verification-and-lld-alignment.md`

**User story:** As the operator, I can verify on my own machine — against a real TimeSeries-capable Redis, real Optimus Gateway credentials, and a real spawned ACP stdio process — that the agent Plan 9.5 built actually works, before anything is signed off.

**Expected deliverables:**
- Pre-flight checks (`preflight.py`) shared by `--check-config [--strict]`, pytest fixtures, `tools/verify_live_agent.py`, and the release gate: credential presence, Redis PING, RedisTimeSeries capability probe, gateway auth probe, workspace writability — all failing closed with operator action messages.
- Live test tiers with registered markers: `requires_redis` (live state-store, telemetry, bootstrap, and server-stream tests — no Redis fakes), `requires_gateway` (real model calls, cost-capped), and `e2e` (spawned `python -m optimus.acp` subprocess over real ndjson pipes).
- LLD v2.38 §10 conformance: live TS.CREATE/TS.ALTER retention tests, `run:{run_id}:metadata` hash contract tests, `redis.asyncio` shared-pool migration, and `RedisTelemetryAdapter` wired into production bootstrap.
- Committed evidence: `reports/plan-9-6-e2e-acp-transcript.json`, the `verify_live_agent` transcript, the Zed HITL session artifact, and the recorded Task L10 plan-text governance decision.

**Status:** Complete (2026-07-11). The active execution checklist records all 8/8 claim-to-evidence
rows and Phases A-F complete. Phase D alignment/evidence merged through PR #40
(`8aa9776411e6f433463c1493b118435520fc6f3c`); final Phase F sign-off merged through PR #42
(`3ac2f914e14dcf62045375faae5c85908e73c075`). The Phase 1 working-agent gate passed, so this
Plan 12 prerequisite is no longer open.

### Plan 9.6 closure — complete

The real-IDE HITL row closed through Plan 9.75's conformant ACP approval/completion flow and
`reports/plan-9-75-zed-hitl-runtime-evidence.md`. Subprocess, live Redis/Gateway, operator-only,
manual PATH/keychain, and post-merge Zed evidence are recorded in
`docs/superpowers/plans/archive/2026-07-10-plan-9-6-live-signoff-execution.md` and its linked reports. The
operator/IDE launch path remains standardized on `uv tool install --editable .`.

## Plan 9.7: Local Dev Infra Auto-Start and Keychain-Based Setup

**Plan file:** `docs/superpowers/plans/archive/2026-07-08-plan-9-7-local-dev-infra-autostart-and-setup.md`

**User story:** As an operator, I run `optimus-agent` and it ensures its own local dependencies
(Redis via Docker, the local Optimus Gateway process) are up, instead of me hand-editing two
`.env` files and starting each dependency manually in separate shells first.

**Expected deliverables:**
- `local_gateway_secrets.py`: precedence-chain secret resolution (env var → `.env.gateway` →
  Windows keychain via `keyring`) and an `optimus-agent --setup` one-time interactive wizard.
- `local_infra.py`: `apply_local_defaults()`, `ensure_local_redis()` (Docker auto-start/reuse),
  `ensure_local_gateway()` (spawn/track the gateway child process, torn down when `optimus-agent`
  exits, never left as an orphaned secret-holding background process).
- `--no-auto-start` opt-out flag; `.env`/`.env.gateway` retained as a transitional fallback.

**Status:** Merged to `main` (2026-07-09, PR #32). The complete Windows operator walkthrough
(global PATH install, keychain-only `--setup`, zero `OPTIMUS_*` shell variables, auto-start, and a
real planning call) is recorded in `reports/plan-9-7-manual-e2e-evidence.md`. The formerly deferred
IDE turn completed through Plan 9.75. Windows-only scope remains; Linux/WSL keyring-backend support
is deferred. This lane stays orthogonal to Plan 9.6 live-verification scope.

## Plan 9.75 (Complete)

**Plan:** Zed HITL ACP conformance — plan `entries`, permission `toolCall`, approval handling, and
visible completion.

**Plan file:**
`docs/superpowers/plans/archive/2026-07-09-plan-9-75-zed-hitl-acp-toolcall-permission.md`.
Its **Verified defects** section is the authoritative protocol-shape record.

**Status:** Complete (2026-07-10). PR #36 merged at
`4fe353bb21ff3a39914e5cf84979a4494c54e25b`. Runtime and post-fix Zed evidence is in
`reports/plan-9-75-zed-hitl-runtime-evidence.md`; the original diagnosis is retained in
`reports/plan-9-75-zed-hitl-defect-notes.md`. PR #40 later aligned Phase D operator verification to
the post-#36 shapes, and PR #42 closed the parent Plan 9.6 sign-off gate.

**Separate client-stability custody:** Plan 9.8 later raised `P9.8-FU-5` for a Zed 1.10.2 panic
after correctly rendering the ambiguous-refusal text. That is not a regression or reopened item in
this completed lane; it is owned by the
[Consolidated Deferred Follow-Ups backlog](2026-07-23-consolidated-deferred-followups-backlog.md)
and must not be folded into Plan 12.

## Plan 9.8: Task-Aware Workspace Context for Planning

**Plan file:** `docs/superpowers/plans/archive/2026-07-10-plan-9-8-task-aware-workspace-context.md`

**User story:** As an operator, when I ask the agent to change an explicitly referenced file, the
planner receives that file's content even when task-blind workspace filler would otherwise exhaust
the context budget.

**Status:** Implemented and live-verified 2026-07-11. Evidence:
[`reports/plan-9-8-task-aware-context-evidence.md`](../../../reports/plan-9-8-task-aware-context-evidence.md).

Plan 9.8 guarantees context inclusion for exact relative paths and unique basenames and visibly
rejects ambiguous/oversized required references. It does not provide multi-turn replanning or
Plan 12 intelligent selection and does not prove mutation tasks generally.

**Known limitation (P9.8-FU-5):** On Zed 1.10.2, the ambiguous-refusal corrective text can flash and
then panic the client (`range end index 3 out of range for slice of length 2`). Agent-side refusal
contract and independent `acpx` durable UI remain proven; durable Zed stay-up on that path is
deferred, not claimed. Sole custody is the
[Consolidated Deferred Follow-Ups backlog](2026-07-23-consolidated-deferred-followups-backlog.md);
this work must not be folded into Plan 12 or the completed Plan 9.75 lane.

**P9.8-FU-6 (substantively resolved, no discrete closing commit):** the acceptance criteria —
a documented operator/pre-GUI evidence path uses independently authored `acpx` exclusively, and
hand-rolled Plan 9.8 harnesses are removed or clearly marked non-evidence — are met in practice.
`tools/run_plan98_live_evidence.py`, the hand-rolled harness named in this follow-up's original
trigger, no longer exists in the repository; every live-evidence tool added since
(`tools/run_plan987_acpx_live_evidence.py`, `tools/run_plan988_fu4b_live_evidence.py`, and Plan
9.96/9.98's real-`acpx` capture tooling) drives real `acpx` exclusively, and "use real `acpx`, never
a hand-rolled ACP client fake" has been the enforced integration-evidence policy across every plan
since. Unlike other closed follow-ups in this document, this resolution happened gradually as
adopted practice across Plans 9.87, 9.88, 9.96, and 9.98 rather than through one dedicated PR, so
there is no single commit to cite; recorded here as the closure this roadmap was missing.

## Plan 9.85: Multi-Turn Read-Observe-Replan Workflow

**Raised:** Deferred from Plan 9.8 as `P9.8-FU-1` (2026-07-10 draft); formalized as its own
tracked roadmap entry 2026-07-11 during Plan 9.8 evidence review, closing a gap where the plan
document named a candidate plan number that was never added to the roadmap.

**User story:** As the agent runtime, when a required task spans files whose complete priority
blocks exceed the workspace-context budget, or the model needs READ evidence before it can safely
form a WRITE, I run bounded READ -> observe -> replan iterations instead of either silently
truncating required context or failing closed on every multi-file task.

**Status:** Implemented and live-verified 2026-07-12 for the oversized-required-context trigger.
Evidence: [`reports/plan-9-85-multi-turn-acpx-evidence.md`](../../../reports/plan-9-85-multi-turn-acpx-evidence.md).

Plan 9.85 adapts the existing `GoalLoopController` with a bounded, turn-capped READ -> observe ->
replan iteration; enforces the 4 KiB/12 KiB observation/current-read evidence partition (6 KiB/10 KiB since Plan 12.13) fail-closed
with no silent truncation; charges and records every Gateway wire attempt (including retries)
against `max_cost_usd`; and exposes only the final settled plan for ACP approval, hashing, and
persistence. Real `acpx` 0.12.0 evidence proves a live multi-turn success path (settled turns
progressing to a final plan, exactly one permission request, post-approval mutation gated on that
approval, `end_turn`) and a live turn-limit terminal failure (`PLANNING_TURN_LIMIT_EXHAUSTED`, zero
permission requests, zero mutation, sanitized corrective text, `end_turn`).

**Deferred (`P9.85-FU-4`, `P9.85-FU-5`) -> Plan 9.87:** model-initiated replanning when Plan 9.8's
single-pass context already fits, and a live model-emitted `REFUSE:` demonstration as dedicated
Plan 9.85 closure evidence, are closed with recorded deferrals rather than silently claimed. See
Plan 9.87 below. (A live `REFUSE:` was independently observed during Plan 9.85 evidence-gathering
as a supplementary artifact and is credited to Plan 9.87's scope, not claimed as Plan 9.85 proof.)

**Known limitations (retained, not claimed live-proven beyond this scope):**

- Fixed observation-vs-current-read partition: 4 KiB/12 KiB until Plan 12.13 recalibrated it to 6 KiB/10 KiB
  ([ADR-046](../../decisions/ADR-046-context-why-ranked-ambiguity-and-6-10-partition.md)); no intelligent compression (Plan 12).
- Raw evidence is visible for one turn only; earlier evidence carries forward as untrusted
  observations with path/range/hash provenance, never silently re-read as if complete.
- Superseded/wrong plan-hash rejection (`PLAN_NOT_FOUND_OR_EXPIRED`) is proven by unit and ACP
  tests, not live `acpx` hash injection: the ACP wire protocol never accepts a client-supplied plan
  hash for approval replay (`spec.py` always re-uses the server's own just-settled hash), so there
  is no live wire-level surface to inject a stale hash against.
- `P9.85-FU-6`: `RetryController` wraps every settled-turn Gateway call; aggregating usage from a
  billable failure that aborts a retry sequence (as opposed to a cost-free transient failure)
  remains open.
- `P9.85-FU-7`: ACP debug-trace redaction (`redact_for_telemetry` applied in `acp_debug_log`) is a
  brute-force, unconditional fix landed ahead of this closure; a deliberate-access design
  (session/time-scoped opt-out for legitimate raw-trace debugging, plus a broader logging-surface
  audit) is owned by Plan 9.95, scheduled after Plan 9.9.

## Plan 9.87 (Closed): Model-Initiated Replanning and Live Refusal Evidence

**Raised:** Deferred from Plan 9.85 as `P9.85-FU-4` and `P9.85-FU-5` when closing the
oversized-required-context workflow.

**Initial scope:**
- Let a model enter the bounded guarded READ_MORE workflow when Plan 9.8 context fits but is
  insufficient for a safe WRITE, without imposing multi-turn cost on tasks that settle single-pass.
- Produce real `acpx` evidence that the live model emits `REFUSE:` and that ACP surfaces
  `PLANNING_MODEL_REFUSED` with sanitized text, zero plan hash, zero permission requests, zero
  mutation, and `end_turn`.

**Status:** Closed. FU-4A and FU-5 are proven with verified real-dependency evidence. FU-4B is
**accepted-open** (exhausted, not qualifying) under Plan 9.88 Task 8 Outcome B — ceremony HEAD
`fec114b7fc79da35ea399f4d66e22e776e6b76a3`, operator `vibhanshu-agarwal`, timestamp
`2026-07-14T08:13:56Z`; pair-plus-exhaustion gate PASS; `--require fu4b` correctly FAIL.
Accepted-open is not qualifying FU-4B evidence. This planning-loop lane remains separate from
Plan 9.9 packaging/credential diagnostics and from Plan 12 intelligent selection/compression —
do not fold this scope into either.

## Plan 9.88 (Closed): FU-4B Evidence Remediation and Plan 9.87 Closure

**Raised:** 2026-07-13 from Plan 9.87's documented FU-4B characterization. This is a dedicated
follow-up lane, not a reopening of the frozen Plan 9.87 capture driver.

**Initial scope:**
- Use a new FU-4B `acpx` capture helper with task wording that explicitly names `policy.txt`,
  reusing only safe, read-only machinery from the frozen Plan 9.87 helper.
- Pre-register a maximum of three completed model attempts. Each later attempt changes exactly one
  dimension (`wording`, `fixture`, or `model`); a model change retains fixture/task digests, records
  the prior model, uses the normal model-resolution path rather than a hardcoded model, and requires
  a priced model plus a Gateway restart and strict preflight. Disclose infrastructure-invalid runs
  without counting them.
- Extend only the post-capture verifier so the selected FU-4B claim watches `src/optimus` and the
  new helper; retain the existing FU-4A/FU-5 verifier semantics and watched paths unchanged.
- If a qualifying FU-4B capture succeeds, run the full FU-4A/FU-4B/FU-5 closure gate. If the cap
  exhausts, require contemporaneous operator sign-off before an honest Plan 9.87 amendment changes
  the closure command to FU-4A/FU-5 and records FU-4B as an accepted-open limitation; never make
  the FU-4B verifier pass vacuously.

**Sequencing guard-rail:** `main` must stay frozen on `src/optimus/**` and
`tools/run_plan987_acpx_live_evidence.py` until Plan 9.88 records the Plan 9.87 closure gate.
Doc-only merges are safe; any change to either watched path before that ceremony would permanently
invalidate the spent FU-5 evidence. Plan 9.88 must complete this closure decision before Plan 9.9
starts.

**Status:** Closed under Outcome B (exhausted ledger + contemporaneous accepted-open). Ceremony
HEAD `fec114b7fc79da35ea399f4d66e22e776e6b76a3`; disposition recorded in
`reports/plan-9-87-model-replanning-refusal-acpx-evidence.md`. Plan 9.88 carries forward
`P9.87-FU-1` (raw-evidence grounding guard, unresolved) and `P9.85-FU-6` (billable retry
accounting, unresolved) from Plan 9.87, and adds `P9.88-FU-2` (ledger digest specification)
and `P9.88-FU-3` (frozen-code read-range telemetry misattribution) — see Plan 9.88's Deferred
Follow-Ups. No `P9.88-FU-1` (unsafe-final follow-up) was created — terminal disposition was
exhaustion, not unsafe.

## Plan 9.9 (Implemented and Live-Verified): Operator Packaging and Credential Diagnostics

**Raised:** 2026-07-11 while closing Plan 9.7 review follow-ups during Plan 9.8 review.

**User story:** As a Windows operator, I get an actionable diagnostic when provider identity and
provider key resolve from incompatible configuration layers, and `optimus-agent` finds its project
resources correctly from both editable and non-editable tool installations.

**Initial scope (exactly these two deferred Plan 9.7 seeds):**

- Cross-layer provider/key mismatch diagnostics: `resolve_provider_secrets` currently resolves the
  provider name and provider API key independently through env -> `.env.gateway` -> keyring. An
  env-overridden provider can therefore be paired with a keyring key for a different provider,
  spawning the local gateway and surfacing only a confusing upstream 401 in
  `reports/local-gateway.log`. Plan 9.9 must warn or fail closed at the `ensure_local_gateway`
  call site without logging either key.
- Non-editable-install project-root discovery: `Path(__file__).parents[3]` in
  `src/optimus/acp/__main__.py` and the same pattern in `src/optimus/acp/debug_trace.py` can resolve
  the installed package tree rather than the repository/project root. That can skip
  `.env.gateway` discovery and place gateway/debug logs under the wrong tree. Plan 9.9 must define
  and test an explicit resource/config/log-root contract for editable and non-editable installs.

**Status:** Implemented and live-verified. Implementation plan approved by the reviewer agent and
operator on 2026-07-14
(`docs/superpowers/plans/archive/2026-07-14-plan-9-9-operator-packaging-and-credential-diagnostics.md`);
implementation SHA `f120a5afde39e3b3a8a405211ae71653b6e75665`, evidence report SHA
`cde9cb9d22c32d0d0fe05b019543d6b1b5ba78a5`. Real `acpx` packaging evidence:
`reports/plan-9-9-operator-packaging-evidence.md`.

Plan 9.9 established and live-verified the non-editable install contract. Future operator and
Plan 9.8 regression runs use `uv tool install . --reinstall`; the historical Plan 9.8 evidence
remains unchanged.

`P9.9-FU-1` (workspace-influenced agent launch environment) is deliberately deferred, not
implemented here. Its sole current custody line is under Plan 9.96 below.

## Plan 9.95 (Implemented): Usage, Telemetry, and Evidence-Tooling Correctness

**Raised:** 2026-07-14 as the custody entry for open deferred follow-ups. The operator approved
the three-lane split on 2026-07-14; the detailed Plan 9.95 implementation plan is
`docs/superpowers/plans/archive/2026-07-14-plan-9-95-usage-telemetry-evidence-tooling-correctness.md`
was approved by the reviewer-agent and operator on 2026-07-14. Implemented 2026-07-15 on branch
`agent/kiro/plan-9-95-usage-telemetry-evidence`; implementation SHA
`41a9cddddbacad766d8a432b7129a18d8976b54a`; evidence in
`reports/plan-9-95-usage-telemetry-evidence.md`.

- `P9.85-FU-6` — billable failed-retry aggregation / unknown transport cost — **closed**.
- `P9.88-FU-2` — ledger digest specification and verifier helper — **closed**.
- `P9.88-FU-3` — read-range telemetry misattribution in `planning_loop.py` — **closed**.

**Custody transfer record (trace only, not ownership):**

- `P9.85-FU-7` moved from Plan 9.95 to Plan 9.96.
- `P9.9-FU-1` moved from Plan 9.95 to Plan 9.96.
- `P9.87-FU-1` moved from Plan 9.95 into the consolidated deferred-follow-ups backlog, now owned
  by Plan 11.

FU-4B accepted-open is deliberately not in this entry: it is a closed disposition under the Plan
9.88 ceremony, not a TODO. **Status:** Implemented; `P9.85-FU-6`, `P9.88-FU-2`, and `P9.88-FU-3`
closed with evidence. Remaining deferred follow-ups are owned by Plan 12 or the consolidated open-work pool.

## Plan 9.96 (Implemented): Operator-Controlled Debug and Launch Trust

**Raised:** 2026-07-14 by the approved Plan 9.95 lane split.

**Foundation:** This lane builds on the landed Plan 9.9 implementation commit
`f120a5afde39e3b3a8a405211ae71653b6e75665` and its verified evidence artifact
`reports/plan-9-9-operator-packaging-evidence.md`. Those proven code and evidence anchors, not a
prior plan document, are the dependency contract for this lane.

**Design-entry gate:** Satisfied on 2026-07-15. The dedicated security review froze
`docs/superpowers/specs/2026-07-15-plan-9-96-operator-controlled-debug-and-launch-trust-security-design.md`
at SHA-256 `8B67FC187B92F0B66A9932AAAD9A013C476C19C165A1044F57F338245A01786C`; its adjacent approval record
is `docs/superpowers/reviews/2026-07-15-plan-9-96-security-contract-approval.md` at SHA-256
`63F2200FE3A4540A4455CF737B42E042D9613648454736B543846A6CB4BD211D`.

**Owned follow-ups (closed by Task 9):**

- `P9.85-FU-7` — deliberate-access design for session-scoped elevated diagnostics, sink audit, and
  sanitized real-`acpx` transcripts — **closed** with
  `reports/plan-9-96-operator-debug-launch-trust-evidence.md`.
- `P9.9-FU-1` — workspace-influenced agent launch environment / exact launch-trust ceremony —
  **closed** with the same evidence report.

**Status:** Implemented. Tasks 0–8 merged via PR #60; Task 9 real-dependency evidence verified
2026-07-23 against base `031fc651dbc6b1d21cd714a0c8f5db9ea006b028`. Plan 9.98
(`74d4ff21173a597c3b274cf6e6cbdf8a7eb43697`) and Plan 9.99 (`f2b6b21`, PR #66) were prerequisites
for Task 9 Steps 2/3/5 and URI-snapshot fidelity respectively.

**Disclosed follow-ups (Plan 9.96 Task 9; Plan 10.1 dispositions recorded 2026-07-23; Plan 10.2
closed the remaining FU-7 half 2026-07-24):**
`P9.96-FU-1` through `P9.96-FU-4` and `P9.96-FU-6` are **closed by Plan 10.1** (implementation
commits `daccb0d7469814930922eae67a86552435258cf6`, `d83953880a15419097e91da262678f736905cccd`,
`cc66d660cd8580eb3b821d0eb25ed04b27605dc0`, and a no-code disposition for `FU-6`); `P9.96-FU-5` is
**closed by Plan 10.1 evidence** with no source/test change; `P9.96-FU-7` is **closed** under its
original stable ID — Plan 10.1 commit `278d95bec4e9a62c55c5de1237a61af1ca661309` landed the
confirmation-gate half, and Plan 10.2 commit `4350ae6f455c83f6d8a79c2a0bbdfe149755a4ef` closed the
effective-row display provenance half without changing the approval digest contract. The Plan 9.98
inner-audit ordering observation is unaffected by Plan 10.1/10.2 and remains a custody note, not a
Plan 10 catalog item. Full evidence and named tests are in the
[consolidated backlog](2026-07-23-consolidated-deferred-followups-backlog.md) and
`docs/superpowers/reviews/plan-10-*-review-checkpoints.md`.

Plan 9.96 Task 9 Steps 2, 3, and 5 depended on Plan 9.98's implementation commit
`74d4ff21173a597c3b274cf6e6cbdf8a7eb43697` and its real-dependency evidence report at
`reports/plan-9-98-real-acpx-session-evidence.md`.

## Plan 9.98 (Implemented): Real ACPX Session Evidence for Plan 9.96 Task 9

**Raised:** 2026-07-18 when Plan 9.96 Task 9's committed `acpx --version` capture helper proved
structurally unable to drive the real sessions required by Steps 2, 3, and 5.

**Foundation:** Plan 9.96 Tasks 0-8 at
`d0c467041015b5f3630c7d4b984c0a2b396a8bb8`.

**Implementation and evidence:** Implemented at
`74d4ff21173a597c3b274cf6e6cbdf8a7eb43697`. The independently verified ordinary and elevated
real-ACPX evidence, immutable artifact SHA-256 values, bounded completion rule, Redis-derived cost,
and exact environment-role audit are recorded in
`reports/plan-9-98-real-acpx-session-evidence.md`.

**Dependency:** Plan 9.96 Task 9 may now run its Step 2 capture commands with `--drive-session`.
Plan 9.98 was necessary but not sufficient for Plan 9.96 closure until Plan 9.99 also landed.

**Status:** Implemented and real-dependency verified on 2026-07-19.

### P9.98-FU-1 (Implemented): Workspace Identity TOCTOU Repair and Linux CI Isolation

**Raised:** 2026-07-19, by Linux CI failures on PR #60 discovered before that PR merged. Two
defects: (1) workspace revalidation remembered only the resolved target path, so a symlink
retargeted after authorization, or a delete-and-recreate that happened to reuse an inode, could
evade detection; (2) the default Linux CI suite implicitly depended on host keyring availability,
POSIX file-creation defaults, and Python locale coercion that do not hold in a clean CI environment.

**Root cause and fix:** `WorkspaceIdentity` (`src/optimus/acp/trusted_paths.py`) now binds the
original absolute lexical input path alongside the resolved canonical path, device, inode, and a
`st_ctime_ns` change-time token. Revalidation reconstructs a fresh identity from the stored lexical
path -- not the previously-resolved target -- and compares the complete digest, so a retargeted
symlink or a same-path replacement fails closed with `WORKSPACE_IDENTITY_CHANGED` before spawn.
Plan 11.15 later removed `st_ctime_ns` from v3 stable identity; immediate-root topology is the
change signal (`reports/plan-11-15-durable-approval-identity-release.md`).
`optimus-trust inspect` now resolves workspace identity before opening the keyring-backed approval
store, so a nonexistent workspace fails before any keyring access. Default-suite tests were made
host-independent (fake keyring at every boundary, permission checks recorded rather than exercised
against the real filesystem, explicit Popen-environment assertions) without adding a Redis, Gateway,
ACPX, or keyring dependency to CI.

**Design and plan:**
`docs/superpowers/specs/2026-07-19-plan-9-98-fu-1-workspace-identity-ci-design.md`; implementation
plan `docs/superpowers/plans/archive/2026-07-19-plan-9-98-fu-1-workspace-identity-linux-ci.md`, approved and
amended twice (v2 widened Task 1's identity-test scope, v3 corrected the verifier invocation) via
`docs/superpowers/reviews/2026-07-19-plan-9-98-fu-1-implementation-plan-approval.md` and its
`-v2`/`-v3` amendment records.

**Implementation:** Commits `e77904257e647bdbdf4df85fc64155426df07a8e` ("fix: harden workspace
identity revalidation"), `3079de205c1509599b36518f60fe97844406a7b6` ("fix: validate inspect
workspace before keyring"), and `4818533c43202441152de42364b66f54aa5cdd31` ("test: make launch
trust checks portable in CI") -- all merged as part of PR #60 (`agent/kiro/plan-9-96`, 2026-07-19),
the same documented operator exception that bundled Plan 9.96 Tasks 0-8 and all of Plan 9.98 into
one PR ahead of a weekly usage-limit reset. This plan's own Task 5 (an independent push, reviewer
sign-off, and GitHub Actions verification cycle written assuming its own dedicated PR) was
superseded by that bundling decision rather than skipped; the code and tests it specifies are the
same code and tests live on `main` today.

**Status:** Implemented. Re-verified 2026-07-23: `tests/unit/acp/test_trusted_paths.py` and the
related launch-trust suites pass on current `main` (aside from the separately tracked Windows
subprocess handle-duplication flake below, which is unrelated). This plan's own Task 5 and
Definition-of-Done checkboxes remain unticked because that closure ceremony never ran as its own PR;
this entry is the closure record this roadmap was missing.

### P9.98-FU-2 (Implemented): Approval-Time Runtime Bootstrap

**Raised:** 2026-07-19, as an immediate follow-up to Plan 9.98-FU-1, on the same pre-merge PR #60.
FU-1's own `st_ctime_ns` workspace-identity binding introduced a self-invalidation defect: the first
time a `.optimus` runtime-root directory was created inside the resolved workspace -- whether by an
agent launch or the evidence tooling -- that creation itself changed the *parent* workspace
directory's own change-time on POSIX, immediately invalidating the identity FU-1 had captured at
approval time. A durable approval could pass authoring and then never actually be reusable.

**Root cause and fix:** The TTY-gated `optimus-trust approve` ceremony
(`src/optimus/acp/launch_approval_cli.py`) now creates and validates the empty resolved-workspace
`.optimus` directory itself, before it captures the identity bound into the approval, so the
directory's own creation can no longer retroactively change a stored identity's change-time.
`append_launch_audit_event()` (`src/optimus/acp/launch_audit.py`) became a strict read-only consumer
of that directory: it never creates it, and treats a missing, non-directory, or symlinked runtime
root as fatal instead of silently bootstrapping one. Only the approve path, after `_require_tty()`,
may create `.optimus`; `optimus-agent`, `optimus-trust run`, the evidence tool, `inspect`, `revoke`,
and verification commands must never initialize it, preserving the no-launch-side-runtime-root-
creation boundary the design set.

**Design and plan:** `docs/superpowers/specs/2026-07-19-workspace-runtime-bootstrap-ci-design.md`;
implementation plan
`docs/superpowers/plans/archive/2026-07-19-plan-9-98-fu-2-approval-time-runtime-bootstrap.md`, approved via
`docs/superpowers/reviews/2026-07-19-plan-9-98-fu-2-implementation-plan-approval.md`.

**Implementation:** Commits `16cc68c7b3233945cbb17654b4d91a9b42dc9c01` ("fix: require initialized
workspace runtime root"), `d31f93e4d46175e882cf0d5cc5fb2bf9e7c60610` ("fix: bootstrap runtime root
during approval"), `cbe7b1d17291475ec286cf7e984a847d18286a78` ("test: cover approved runtime root
lifecycle"), and `900edfe159429b19b05449efae4382bddb72f21d` ("test: preserve missing runtime root
regression") -- all merged as part of the same bundled PR #60. As with FU-1, this plan's own
checkboxes were never ticked in-file because progress tracking did not go back through the plan
document during the bundled push; the underlying work is real, live, and tested.

**Downstream connection:** Discovering and fixing this exact class of POSIX change-time mutation is
what led directly to a later CI run surfacing a related but distinct test-alignment gap -- five
runtime-root failure-path tests whose fixtures did not yet account for the new fail-closed
behavior this FU introduced -- tracked and separately closed as **Plan 9.98-FU-3** immediately below.
That is why FU-3 already existed in this roadmap while FU-1 and FU-2, the causal work, did not.

**Status:** Implemented. Re-verified 2026-07-23: `tests/unit/acp/test_launch_approval_cli.py` and
`tests/unit/acp/test_launch_audit.py` pass on current `main` (aside from the separately tracked
Windows subprocess handle-duplication flake below, which is unrelated). This entry is the closure
record this roadmap was missing.

### P9.98-FU-3 (Complete): POSIX Runtime-Root Failure-Path Test Alignment

**Raised:** 2026-07-19 by GitHub Actions `clean-environment-recheck` on PR #60
([run 29690328862](https://github.com/vibhanshu-agarwal/optimus-cost-agent/actions/runs/29690328862)).

**Known CI status:** The Windows-local full suite passed, but the clean Linux run failed five
runtime-root tests.  On POSIX, removing or replacing the direct child `.optimus` after a durable
approval changes the workspace directory's bound `st_ctime_ns`.  The durable-approval lookup then
correctly fails closed as `NO_APPROVAL` before the audit consumer can emit
`AUDIT_DIR_UNAVAILABLE`.  Windows does not expose this test setup because its `st_ctime` has
creation-time semantics.

**Owned follow-up:** Reconcile the test contracts without weakening FU-1's lexical-path,
device/inode, or change-time identity binding.  Launch and evidence flows that mutate `.optimus`
before reauthorization must prove the earlier `NO_APPROVAL` failure, no runtime-root recreation,
and no child/infra side effect.  Direct audit-consumer tests must independently prove
`AUDIT_DIR_UNAVAILABLE` for a missing or unsafe already-authorized runtime root.  Do not skip,
deselect, or platform-xfail the Linux tests.

**Acceptance boundary:** A fresh, separately reviewed plan must name all five failures from run
29690328862, keep the direct audit-root failure coverage, preserve the POSIX mutation-detection
proof, and finish with an unskipped clean Linux CI run.  No production-code defect is assumed by
this entry; the next plan must re-establish that conclusion from current source and CI evidence.

**Status:** Complete.  Resolved by a fresh, separately reviewed design spec and implementation plan
(`docs/superpowers/specs/2026-07-22-plan-9-98-fu-3-posix-runtime-root-tests-design.md`,
`docs/superpowers/plans/archive/2026-07-22-plan-9-98-fu-3-posix-runtime-root-tests.md`), implemented and
merged via [PR #61](https://github.com/vibhanshu-agarwal/optimus-cost-agent/pull/61)
(`06937d334b6fbc614ca3054d5da793c7290d6f32`) on 2026-07-22.  All five named failures from run
29690328862 are resolved: the two full-entrypoint tests now assert POSIX `NO_APPROVAL` at durable
lookup, and the three evidence-tool tests mutate the runtime root only after a real authorization
succeeds, proving `AUDIT_DIR_UNAVAILABLE` from the real audit consumer.  FU-1's lexical-path,
device/inode, and `st_ctime_ns` identity binding is unchanged; no file under `src/` or `tools/`
was modified.  The final clean Ubuntu `clean-environment-recheck` run
([29921106279](https://github.com/vibhanshu-agarwal/optimus-cost-agent/actions/runs/29921106279))
passed with `1452 passed, 0 failed, 9 skipped, 25 deselected` and 85.57% coverage, unskipped and
unmodified with respect to the five named tests.  PR #60 merged 2026-07-19 under a documented
operator exception because this follow-up was still outstanding; that exception is now resolved.

## Plan 9.99 (Implemented): Credential URI Security-Snapshot Canonicalization

**Raised:** 2026-07-18 by the Plan 9.98 v6 security audit.

**Owned finding:** SECURITY-tier URI values previously entered the launch security snapshot only after
URI-userinfo masking, so changing only userinfo could leave the digest unchanged despite Plan 9.96's
URI-userinfo-HMAC requirement. Literal display of `OPTIMUS_GATEWAY_URL` could also expose URI userinfo
during approval.

**Status:** Implemented. Merged via PR #66 at `f2b6b21` (`feat: canonicalize credential URI userinfo
in launch security snapshots`). Required before Plan 9.96 Task 9 closure; Task 9 evidence used
policy compatibility `P9.99-v1`.

## Plan 10 (Retired): Consolidated Deferred Follow-Ups Pool

**What this is:** The
[`consolidated deferred follow-ups backlog`](2026-07-23-consolidated-deferred-followups-backlog.md)
remains the stable-ID catalog for open, unscheduled Plan 9-series follow-ups. The former Plan 10
pool is retired as a numbered planning lane: Plans 10.1, 10.2, and 10.3 are closed, Plan 10.4 was
never allocated, and no future item receives a Plan 10.x slot. Plan 11 now owns the single combined
backlog for the carried-over items and any follow-ups discovered during Plan 11 feature work.

The catalog's existing seven entries remain keyed by their source IDs. `P9.8-FU-2`, `P9.8-FU-3`,
`P9.85-FU-1`, and `P9.85-FU-2` remain designated to Plan 12. `P9.8-FU-5` and `P9.87-FU-1` are
carried into the consolidated open-work pool. `P9.85-FU-3` remains parked and undecided outside Plan 11's
initial scope pending the Gateway budget-enforcement authority decision. `P9.87-FU-1` is folded
here from the retired Plan 9.97 lane.

The catalog now contains the seven `P9.96-FU-1..7` rows and the attached Plan 9.98 custody note;
it is the sole detailed ledger for those entries.

**Retired allocation rule:** Do not reserve or allocate Plan 10.x numbers. When a pool item
item is scheduled into a concrete implementation plan, keep its stable source ID and record the
promotion, date, plan-file link, evidence, and disposition in its GitHub issue (in this backlog only for a record that has not moved).

**Open-work source of truth:** GitHub Issues are the work register ([ADR-022](../../decisions/ADR-022-github-issues-as-the-work-register.md)): a record's live status is in
its issue. The [consolidated open-work pool](2026-07-23-consolidated-deferred-followups-backlog.md) is transitional and holds live
status only for a record that has not yet moved to an issue ([ADR-021](../../decisions/ADR-021-bounded-github-authority-switch.md)
moved the first 49). This roadmap preserves milestone scope, sequencing,
historical narrative, and pointers rather than live open-item status.

**Adding future items:** All new non-A2A work is issue-first ([ADR-022](../../decisions/ADR-022-github-issues-as-the-work-register.md)): create each genuinely deferred, unscheduled follow-up
directly as a GitHub issue, do not add it to the pool or to this roadmap, and identify it by its issue number. Follow-ups discovered during
Plan 11 feature development take the same route; do not create a second Plan 11 pool or a new
Plan 10 lane. Plan 9.96's `P9.85-FU-7` and `P9.9-FU-1` are closed and must not be reintroduced here.

**Status:** The former Plan 10.1, Plan 10.2, and Plan 10.3 lanes are closed with their evidence
recorded below. Plan 10.4 was never consumed. The consolidated backlog remains active under Plan 11
custody, and its items are promoted only when scheduled or folded into their designated Plan 12
scope.

**Plan 10.1 (Closed 2026-07-23; Task 7 gate passed):** Drafted and approved 2026-07-23; frozen plan SHA-256:
`44041F0423584530BEE101C7917E5569757DD9E639069AD2BCF1F62646EE74B4`. Scope: six items closed
(`P9.96-FU-1`, `FU-2`, `FU-3`, `FU-4` by implementation commit; `FU-5` by evidence; `FU-6` by
no-code disposition) plus the confirmation-gate half of `FU-7` (remains partially open under its
original row for the effective-row display gap). Implementation commits:
`daccb0d7469814930922eae67a86552435258cf6` (FU-1/FU-2), `d83953880a15419097e91da262678f736905cccd`
(FU-3), `cc66d660cd8580eb3b821d0eb25ed04b27605dc0` (FU-4), `278d95bec4e9a62c55c5de1237a61af1ca661309`
(FU-7 confirmation gate). See the
[`Plan 10.1 implementation plan`](archive/2026-07-23-plan-10-1-p9-96-follow-up-remediation.md) and the
[consolidated backlog](2026-07-23-consolidated-deferred-followups-backlog.md) for the full
FU-by-FU disposition table and named tests. [PR #72](https://github.com/vibhanshu-agarwal/optimus-cost-agent/pull/72)
was the documentation-only freeze merge; implementation landed on
`agent/cursor/plan-10-1-p996-remediation` afterward, with Task 7's fitness/handoff gate passing at
`cb059db` (manifest entry for `optimus.acp.launch_approval_cli:_confirm_approval:stdout_export`
added under operator-ruled Option 1). The Plan 10.1 lane is closed; its remaining catalog custody is
now governed by the consolidated open-work pool.

**Plan 10.2 (Closed 2026-07-24; Task 6 fitness/handoff complete):** Drafted and approved 2026-07-23. Frozen plan SHA-256:
`4303D6AD5C44ED62A85A0509C8C87366505D4D470DD7BC4E0B4309BBE6E3C771` (approval record:
[`2026-07-23-plan-10-2-implementation-plan-approval.md`](../reviews/2026-07-23-plan-10-2-implementation-plan-approval.md)).
Approved design spec SHA-256: `30C0554C720D50E6F2CF198A21627E9441FAEBA9D632C405E90F334964538897`.
Scope: closes the remaining effective-row display half of `P9.96-FU-7` (the confirmation-gate half
is already closed by Plan 10.1, above); stays under the original `P9.96-FU-7` stable ID, with no
new catalog ID or second Plan 10 backlog document. Implementation commit:
`4350ae6f455c83f6d8a79c2a0bbdfe149755a4ef` on branch `agent/cursor/plan-10-2-effective-row-display`
(plan/approval text named `agent/codex/plan-10-2-effective-row-display`, which was already checked
out in another worktree). See the
[`Plan 10.2 implementation plan`](archive/2026-07-23-plan-10-2-p9-96-fu7-effective-row-display-provenance.md)
and its [design spec](../specs/2026-07-23-plan-10-2-fu7-display-provenance-design.md). Evidence:
gitignored `docs/superpowers/reviews/plan-10-2-review-checkpoints.md`. The Plan 10.2 lane is closed;
its historical catalog work remains recorded here and open custody is now governed by Plan 11.

**Plan 10.3 (Closed 2026-07-24; Task 4 fitness/handoff complete):** Drafted and approved 2026-07-24. Frozen plan SHA-256:
`E66ECA48C588E7DB618D4850FDF0CEE901B4966BC0AB405E21C857AE6BE24F32` (approval record:
[`2026-07-24-plan-10-3-implementation-plan-approval.md`](../reviews/2026-07-24-plan-10-3-implementation-plan-approval.md)).
Scope: closes the two formerly tracked lightweight notes: `uv.lock` missing direct
`keyring`/`redis` chain, and the tools-only `SurfaceAuditError` frozen-dataclass CI wart; no open
follow-up custody is carried by Plan 11. Implementation commits:
`1b152a8` ("chore: refresh uv lock for declared gateway dependencies") and
`4d1f086` ("fix(tools): allow surface audit errors to carry tracebacks") on branch
`agent/cursor/plan-10-3-uv-lock-surface-audit`. See the
[`Plan 10.3 implementation plan`](archive/2026-07-24-plan-10-3-uv-lock-surface-audit-remediation.md).
Evidence: gitignored `docs/superpowers/reviews/plan-10-3-review-checkpoints.md`. The Plan 10.3 lane
is closed; open follow-ups are now governed by the consolidated open-work pool. The frozen Plan 10.3 plan
header retains its pre-approval draft wording because its approval record pins the plan bytes; this
closed roadmap entry and that approval record govern the lane's state.

## Backlog: Re-pin FU-4A/FU-5 Live Evidence

**Raised:** 2026-07-15 by Plan 9.95 Task 5 Implementation Amendment. The Plan 9.87 evidence
report's `--require fu4a` and `--require fu5` gates fail with `implementation drift` because
34 files in `src/optimus` changed between the pinned implementation SHAs (`4bf20fff` for fu4a,
`bfcea0da` for fu5) and `origin/main` at the time of Plan 9.95's branch-cut — caused by Plan 9.9
and other unrelated prior work. Re-establishing freshness requires re-capturing live `acpx`
evidence against the current codebase. This is not a correctness defect (the underlying
implementations remain functionally correct) but a watched-path-drift gap in the evidence chain.

Plan 9.96 will materially modify `src/optimus/**`, increasing watched-path drift, and freezes the
Plan 9.87/9.88 raw-capture helpers as non-qualifying while introducing a sanitized capture path.
The future re-pin must be prioritized with that change in mind and explicitly choose its capture
path (expected to be the reviewed Plan 9.96 tool if that implementation has landed); it must not
assume the frozen helpers remain an acceptable current-evidence path.

**Open-work custody:** The [consolidated open-work pool](2026-07-23-consolidated-deferred-followups-backlog.md)
entry [`P11-FU-4`](2026-07-23-consolidated-deferred-followups-backlog.md#p11-fu-4-re-pin-fu-4a-fu-5-live-evidence)
is a `Moved` pointer to [#259](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/259); that issue owns the live state. The `P11-FEAT-ZED-RESUME` Zed live-evidence work should coordinate with this
re-pin where its capture path overlaps; this roadmap section retains the historical origin and
analysis.

## Backlog: NDJSON Session Initial-Send Broken-Pipe Race (Resolved)

**Raised:** 2026-07-22, after `test_run_operator_live_session_surfaces_no_approval_remediation`
failed with `BrokenPipeError: [Errno 32] Broken pipe` on three separate `main`-branch CI runs within
four days: the Plan 9.98-FU-3 closure commit (`40d5fa2`, resolved by rerun), the Plan 9.98-FU-3
implementation merge (`06937d3`, PR #61), and the Plan 9.99 docs merge (`efabbbe`, PR #63). The same
test passed clean on the intervening PR #62 merge, confirming genuine intermittency rather than a
commit-specific regression.

**Root cause:** `NdjsonSubprocessSession.send()`
(`src/optimus/acp/ndjson_subprocess_session.py:74-80`) writes to `process.stdin` with no exception
handling. `_fail_subprocess_exited()` (same file, lines 159-181) is the code that detects an
early-exited child and translates its stderr into the clean, value-free gate-rejection message via
`_extract_gate_rejection_message()` — but it is only reached from `read_next()`, which runs strictly
after `send()` returns. When a spawned agent child exits and closes stdin before the parent's first
`send()` call completes (as happens whenever `__main__.py`'s launch gate rejects before the ACP
handshake begins), the raw `BrokenPipeError` propagates instead of ever reaching that remediation
path. This is not test-only flakiness: any real operator hitting this exact timing would see a bare
traceback instead of the intended "run `optimus-trust ... approve --mode durable`" guidance.

**Second race found during implementation:** Fixing the above exposed a related, pre-existing race:
`_fail_subprocess_exited()` (shared by `send()`, `wait_for()`, and `read_next()`) read
`stderr_text()` with no guarantee the background `_read_stderr` thread had drained the child's
already-printed gate-rejection line yet. `wait_for()`'s `poll()` check fires on its very first loop
iteration with zero delay, so it could call `_fail_subprocess_exited()` before the reader thread had
appended anything, falling through to the generic "exited early, empty stderr" message instead of the
real remediation text — confirmed on real CI (run `29933994440`) immediately after the first fix
landed. The synchronization was centralized inside `_fail_subprocess_exited()` itself rather than
duplicated per caller.

**Scope clarity:** This is a Plan 9.96 follow-up, not a Plan 9.8 or Plan 9.98 one. The affected code
(`NdjsonSubprocessSession`, `operator_verify.py`) is Plan 9.96 Task 5 Batch 3's own work — every
attribution comment in the affected files says so (`ndjson_subprocess_session.py:163`,
`operator_verify.py:3`, `test_verify_live_agent_cli.py:39,225,323`). Plan 9.98 and Plan 9.99 never
touched this file; they are only the contexts where this pre-existing flake happened to surface in
CI, since the full suite runs on every commit regardless of what changed. Plan 9.96 itself remains
open — only Task 9 (real launch-trust evidence, gated behind Plan 9.99) is outstanding — so this
flake is a real risk to Plan 9.96's own eventual Task 9 closure-evidence run, which will need a clean
full-suite pass. It does not block or reopen Plan 9.98 (already closed) or Plan 9.99 (docs-only,
unaffected by this test).

**Acceptance boundary:** Wrap the initial `send()` write/flush against `BrokenPipeError`/`OSError`;
on that failure, route through the same `_fail_subprocess_exited()` / gate-rejection-message
detection already used for read-time exits, so a send-time pipe closure produces the identical clean
`LiveSessionError` an operator gets today from a read-time exit. Preserve the test's real (non-mocked)
subprocess design. Demonstrate the fix with repeated runs showing zero flakes before closing.

**Resolution:** Fixed in PR #65 (commits `aef45e9`, `a806c06`), merged to `main` at `39c7992` on
2026-07-22. `send()`/`close_stdin()` now convert an already-exited child's broken pipe into the same
clean `LiveSessionError` a read-time exit produces, and `_fail_subprocess_exited()` waits for the
process and drains the stderr reader before building its message, closing both races. Five new
deterministic unit tests in `tests/unit/acp/test_ndjson_subprocess_session.py` reproduce each race
without relying on OS-scheduling timing; the previously-flaky integration test passed 25/25 local
repeated runs and green on real `clean-environment-recheck` CI (run `29934807930`) before merge.

**Evidence anchors:** `docs/superpowers/reviews/plan-9-98-fu-3-review-checkpoints.md:245-279`
(first documented occurrence); CI runs `29921106279`, `29922900606`, `29930887488` (failures) and
`29923341465` (clean pass, same test, same day); CI run `29933994440` (the second race, exposed after
the first fix); CI run `29934807930` and post-merge `main` run `29935529847` (clean, both fixes
applied).

**Status:** Resolved 2026-07-22.

## Backlog: Windows Subprocess Handle-Duplication Flake, WinError 6/50

**Raised:** 2026-07-22, during Plan 9.99 Task 7 repository-wide verification. Independently reproduced
by both the implementing agent (Cursor) and the reviewing agent (Claude) on the same Windows
development host, in two separate full-suite runs taken minutes apart.

**Signature:** `uv run pytest -q` intermittently fails with `OSError: [WinError 6] The handle is
invalid` or `[WinError 50] The request is not supported`. Every occurrence raises inside CPython's own
`subprocess.py`, at `Popen.__init__` -> `_get_handles` -> `_make_inheritable` ->
`_winapi.DuplicateHandle`, for a THIRD-PARTY child process spawned directly via stdlib
`subprocess.run`/`Popen` (`git.exe`, `icacls.exe`, or the real subprocess launched by
`tests/integration/release/test_verify_live_agent_cli.py`, which exercises the real
`NdjsonSubprocessSession`/`operator_verify.ensure_verify_workspace` machinery). The failure occurs
before any Optimus-authored code gets control of the child process. Two independent full-suite runs on
the same host produced: one completely clean pass (1469 passed, 0 failed) and one run failing an
identical set of 11 tests (see Evidence anchors).

**Explicitly distinct from the just-resolved NDJSON broken-pipe race above:** that bug was a genuine
logic defect inside `NdjsonSubprocessSession` itself -- two real races in Optimus's own code, confirmed
on real Linux CI, fixed in PR #65. This entry must NOT be assumed to be the same kind of problem merely
because it is also subprocess-related and also intermittent. Treating a reproducible failure as "just
flaky" without root-causing it is exactly the mistake the broken-pipe entry above shows this project
has made before real evidence corrected it; this entry exists so the same mistake is not repeated here
by default.

**Root cause: not yet established.** Plausible causes as originally recorded 2026-07-22, each now
annotated with the 2026-07-25 investigation result (see "Investigation update" below):
- Windows handle-table growth/exhaustion within a single long-lived `uv run pytest` process across
  roughly 1500 tests, many of which spawn subprocesses -- potentially aggravated by
  `NdjsonSubprocessSession`'s background reader threads holding pipe handles alive longer than
  strictly necessary across unrelated later tests.
  **-- DISPROVEN as stated (2026-07-25):** `NdjsonSubprocessSession` already joins both reader
  threads and calls `process.wait()` in `_fail_subprocess_exited`
  (`src/optimus/acp/ndjson_subprocess_session.py`), and the ctypes DACL path
  `_current_user_sid_string` (`src/optimus/acp/launch_gate.py`) releases its token via `CloseHandle`
  and `LocalFree` in `finally`. No handle leak found in Optimus-owned code.
- A known class of CPython-on-Windows `subprocess` race between one call's handle duplication and
  concurrent garbage collection of a previously-exited `Popen` object under load.
  **-- NOT SUPPORTED (2026-07-25):** the suite has no `pytest-xdist` and runs strictly serially, so
  there is no concurrent-spawn race to exploit. Related stale-std-handle variants were tested
  directly and also fail to explain it: on Python 3.14.4/UCRT, `os.dup2` over fds 0-2 keeps the
  Win32 std handle in sync, and `os.close(0)` (or an already-closed stdin) makes `GetStdHandle`
  return `None`, which CPython handles via its documented `CreatePipe` fallback.
- Restrictions specific to the sandboxed Bash-tool shell this evidence was collected through (job
  objects / handle-inheritance limits) that may not reproduce in a native terminal, in WSL2, or in
  real CI.
  **-- STILL OPEN, BUT UNSUPPORTED (2026-07-25):** the flake did not reproduce in the sandboxed
  shell either, so a clean native-terminal result does not discriminate between "sandbox-specific"
  and "rare everywhere." This hypothesis is neither confirmed nor excluded.

**Acceptance boundary:** This may only be closed as environment-only noise after:
1. Reproducing (or failing to reproduce) the identical failure set on a plain native Windows terminal,
   outside any sandboxed tool shell, with the result recorded.
   **-- SATISFIED 2026-07-25 (failed to reproduce):** 4 consecutive native Windows PowerShell
   full-suite runs, all clean.
2. Reproducing (or failing to reproduce) on the project's WSL2 Ubuntu-24.04 substitute (see the
   "WSL2 = local Linux CI substitute" operating note) and checking real GitHub Actions CI history, to
   establish whether this is Windows-general, sandbox-specific, or already absent on the Linux runners
   CI actually uses.
   **-- PARTLY UNSATISFIABLE AS WRITTEN (2026-07-25):** there is no Windows CI history to check.
   `.github/workflows/guardrails.yml` is the repository's only workflow and runs solely on
   `runs-on: ubuntu-latest`, so this failure mode can never surface in CI as currently configured;
   it is a local-Windows-developer concern only. Any future pickup must drop the CI-history clause
   or replace it with an explicit decision about whether Windows CI should exist at all.
3. Auditing whether any Optimus-owned code -- in particular `NdjsonSubprocessSession`'s reader threads,
   and any other call site constructing `subprocess.Popen`/`subprocess.run` without promptly closing
   pipes or joining reader threads -- leaves handles alive longer than necessary in a way that could
   contribute to handle-table pressure, even though the failure itself surfaces inside stdlib rather
   than in Optimus's own code.
4. Only classifying this as a pure OS/sandbox environment limitation once (1) and (2) point away from
   an Optimus code defect. If (3) turns up a real resource-lifecycle issue, it must be fixed with a real
   PR, the same way the NDJSON broken-pipe race was, not suppressed or skip-marked away.

**Evidence anchors:** Plan 9.99 Task 7 handoff checkpoint log
(`docs/superpowers/reviews/plan-9-99-review-checkpoints.md` -- gitignored, cite by content since it is
not in git history). Two full-suite runs on the same host: one clean (1469 passed, 0 failed, 20
skipped, 25 deselected) and one reproducing exactly this set --
`tests/integration/release/test_verify_live_agent_cli.py` (`test_verify_live_agent_defaults_to_scratch_workspace`,
`test_verify_live_agent_preflight_failure_exits_2`, `test_verify_live_agent_success_exits_0`,
`test_verify_live_agent_runtime_failure_exits_3`),
`tests/unit/acp/test_launch_gate.py::TestRealWindowsDaclEnumeration` (all 3 cases),
`tests/unit/acp/test_trusted_paths.py::TestWorkspaceIdentity::test_identity_includes_git_root_when_present`,
`tests/unit/tools/test_run_plan996_acpx_security_evidence.py::test_capture_timeout_terminates_parent_and_descendant_in_an_isolated_probe`,
`tests/unit/tools/test_verify_plan987_acpx_evidence.py::test_post_capture_verifier_is_directly_executable`,
`tests/unit/tools/test_verify_plan987_acpx_evidence.py::test_cli_digest_gate_rejects_non_lowercase_or_non_sha256_value`.

**Scope clarity:** None of the affected tests overlap with any file Plan 9.99 changed
(`src/optimus_security/sanitization.py`, `src/optimus/acp/launch_policy.py`,
`src/optimus/acp/launch_gate.py`, `src/optimus/acp/launch_approvals.py`,
`src/optimus/acp/launch_approval_cli.py`, and their test files); the failure set and signature are
identical whether or not Plan 9.99's changes are present in the working tree. This does not block
Plan 9.99 completion, commit, or PR -- it is an unrelated, pre-existing, environment-surfaced flake,
tracked here rather than inside the Plan 9.99 plan file.

**Investigation update (2026-07-25, reviewer-agent, baseline `8f80b97`):** A feasibility pass was
run before any implementation work was scoped, specifically to establish whether this item is
actionable. It is not yet actionable as a reproduce-and-fix exercise, but the pass surfaced a
separate, independently provable defect that should not be lost.

- **Not reproducible: 10 consecutive clean full-suite runs, zero failures** (1496 passed, 20 skipped,
  27 deselected each) -- 6 through the sandboxed agent shell and 4 in a plain native Windows
  PowerShell window. The 2026-07-22 signature did not recur in either environment.
- **No change explains the disappearance.** The NDJSON broken-pipe fix is not the cure: PR #65
  (`39c7992`, 2026-07-22 21:23) is an ancestor of Plan 9.99's implementation commit (`f2b6b21`,
  23:59 the same day), during whose Task 7 verification this flake was observed -- so that fix was
  already present when the failures occurred. Characterize this item as rare and latent, not
  resolved.
- **Existing in-repo mitigation precedent, not referenced when this entry was raised:**
  `tests/integration/release/test_phase1_release_gate_cli.py` already documents this exact failure
  ("File-backed pipes avoid WinError 6 when pytest captures stdio on Windows") and mitigates it with
  `stdin=subprocess.DEVNULL` plus file-backed stdout/stderr. The tests in the failure set above are
  precisely the call sites that do not use that pattern.
- **Separate latent defect found while auditing acceptance item 3 -- this is the actionable part.**
  13 of 15 `subprocess` call sites under `src/` pass no explicit `stdin`, so they inherit and reach
  the same `GetStdHandle` -> `_make_inheritable` -> `DuplicateHandle` frame that fails here. Two of
  them matter beyond test noise: `_git_repository_root` and `_git_common_dir`
  (`src/optimus/acp/trusted_paths.py`) swallow `OSError` with a bare `pass` and return `None`. Those
  values feed `_compute_identity_digest` in the same module; that digest is HMAC'd into the durable
  approval record and is the durable lookup key (`durable:{digest}`) in
  `src/optimus/acp/launch_approvals.py`, and is revalidated on every launch via
  `revalidate_workspace_identity` in `src/optimus/acp/__main__.py`. A single transient `WinError 6`
  in either git call therefore changes the workspace identity digest silently, invalidating the
  operator's durable launch approval and producing a spurious `NO_APPROVAL`. This needs no test
  harness to occur, is security-adjacent, and -- unlike the flake itself -- is provable
  deterministically by fault injection (forcing `subprocess.run` to raise `OSError` with
  `winerror=6`), with no dependence on reproducing the original flake.
- **Consequence for any future pickup:** the flake itself can only receive an evidenced
  non-reproduction disposition, not a fix. The durable-approval defect above is the part carrying
  real value, and because correcting it touches the workspace-identity/approval-digest contract, it
  needs an explicit position on whether any digest input changes and what that means for approvals
  already issued -- a careless fix could itself invalidate them, which is the exact failure being
  prevented.

**Open-work custody:** The [consolidated open-work pool](2026-07-23-consolidated-deferred-followups-backlog.md)
entry [`P11-FU-5`](2026-07-23-consolidated-deferred-followups-backlog.md#p11-fu-5-windows-subprocess-handle-duplication-flake-winerror-650)
is a `Moved` pointer to [#260](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/260); that issue owns the live state. This remains excluded from the initial Plan 11 feature scope and v1.0 gate because
the flake is reproduced, context known but has no deterministic causal edge or fix; the issue records
that state and the future custody decision. This roadmap section retains the feasibility findings and
historical analysis.

## Work tracking maintenance (Tracked, Not Yet Scheduled)

Tracked, Not Yet Scheduled. No implementation plan exists, and none is needed until this entry is scheduled (AGENTS.md, deferred-work
custody). This entry is the continuing owner of two follow-ups that the bounded Plan 11.29 cutover left undelivered, recorded in the
[consolidated open-work pool](2026-07-23-consolidated-deferred-followups-backlog.md) and, under
[ADR-022](../../decisions/ADR-022-github-issues-as-the-work-register.md), tracked in GitHub issues: `P11.29-FU-1` ([#290](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/290)), an offline `Work tracking impact:`
pull-request declaration replacing the masterplan-impact gate, and `P11.29-FU-2` ([#291](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/291)), the `**Tracking issue:**` plan-header convention and
its offline check. Plan 11.29 is their origin ([ADR-021](../../decisions/ADR-021-bounded-github-authority-switch.md)).

- **Scope:** the two mechanisms that Plan 11.29's Task 4 and Design contract section 3 specified. Neither changes the status authority
  of the migrated records, and neither reopens the migration, which ADR-022 carried out for all non-A2A open work.
- **Priority and size:** kept in the two issues ([#290](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/290) and [#291](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/291)); this entry does not repeat them.
- **Custody:** implementer Claude; architect and reviewer Codex; the operator decides any merge. The existing `Master-plan impact:` gate
  stays in force until `P11.29-FU-1` is delivered. This entry creates no issue of its own; the two follow-ups are the issues named above.
- **To schedule:** a reviewed plan or successor names the tasks and the acceptance criteria written in the two entries (kept in their issues). Replacing a
  required check is a policy change, and whether it needs its own decision record is for Codex to rule.

## Plan 11 (v1.0 Milestone; Unified Gateway Capabilities Broker and ACP Release)

**Raised:** 2026-07-08, during Plan 9.7 review. The client-side zero-upstream-credential Gateway-only contract is already
shaped for this: `src/optimus/evidence/acquisition.py` posts to `/v1/tools/web/search` and
`src/optimus/telemetry/observability.py` posts to `/v1/observability/traces` through
`GatewayClient`, the same gateway-only seam model calls already use — but the local gateway
(`src/optimus_gateway/server.py`) only implements `/v1/responses`. Those calls would 404 against
the local gateway today. The gap is not in the agent-side contract; it's that the local gateway
stub hasn't grown routes/upstream adapters for web search or observability export yet. Any real
web-search or observability provider key (e.g. Tavily, LangSmith) would need to live gateway-side
once those routes exist, per the same zero-upstream-credential model already enforced for model calls.

**User story:** As an operator, the agent process holds zero upstream credentials, and the local
gateway brokers web search, web extract, observability export, and MCP tools the same way it brokers
model calls — vendor keys for those capabilities live gateway-side only, never in the agent's own
environment.

The Gateway capability was ratified as four identities: `P11-FEAT-GATEWAY-CORE` (Plan 11.1,
including `/v1/observability/traces`), `P11-FEAT-GATEWAY-TOOLS` (web and package/advisory tool
routes), `P11-FEAT-GATEWAY-COST-OBS` (normalization, ledger, and observability-cost concerns), and
historical/retired `P11-FEAT-GATEWAY-MCP` (bounded static-profile, dual-transport, tools-only MCP
brokering). Plan numbers for the latter three identities were assigned at pickup. Plan 11.1 does not include budget
enforcement; `P9.85-FU-3` remains parked pending the operator decision.

**Charter:** [`Plan 11 v1.0 milestone charter`](2026-07-25-plan-11-v1-milestone-charter.md).

### Execution snapshot

This milestone-level snapshot retains terminal and historical Plan 11 lane outcomes. It does not
publish a live lane's state or next gate: the
[`consolidated open-work pool`](2026-07-23-consolidated-deferred-followups-backlog.md) owns those only for a record not yet marked `Moved` (transitional, ADR-022); a record's GitHub issue owns them once it has moved.

| Plan | Summary state | Evidence |
|---|---|---|
| Plan 11.1 | Closed | PR #85 |
| Plan 11.2 | Closed | PR #88 |
| Plan 11.3 | Closed | PR #88 |
| Plan 11.4 | Closed | PR #91 |
| Plan 11.5 | Closed | PR #95 |
| Plan 11.6 | Merged | PR #97 |
| Plan 11.7 | [Issue #240](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/240) owns status and the next gate | [Plan 11.7 v7](2026-07-29-plan-11-7-p11-feat-zed-resume-implementation_v7.md) |
| Plan 11.8 | Historical | Plan 11.12 retirement; precursor PR #116; PR #118 |
| Plan 11.9 | Closed | PR #123; PR #124 |
| Plan 11.10 | Closed | PR #130 |
| Plan 11.11 | Historical | Plan 11.12 retirement; precursor PR #134; PR #135 |
| Plan 11.12 | Retired | Gateway MCP code removal and living-status custody |
| Plan 11.13 | Complete | Published HLD v2.18, LLD v2.41, Guardrails v1.3, and Test Strategy v1.7; [evidence](../reports/2026-08-15-plan-11-13-authoritative-document-reversal-evidence.md) records output hashes, old-PDF integrity, audit, and rendered-page inspection |
| Plan 11.25 | Closed | Multi-turn conversation Slice 1 merged through PR #188 and follow-up PR #189; evidence: [baseline](../../../reports/plan-11-25-multi-turn-baseline.md), [contract evidence](../../../reports/plan-11-25-multi-turn-contract-evidence.md), [release review](../../../reports/plan-11-25-multi-turn-release-review.md) |

**Milestone charter:** Plan 11 is the v1.0 milestone. `P11-FEAT-GATEWAY-CORE` (Plan 11.1)
closes the Gateway core and observability-route gate; the ratified TOOLS and COST-OBS identities
are accounted for separately. The milestone retains the Gateway Capabilities Broker scope above
while expanding the completion target to a fully working, feature-complete agent except
for Plan 12's context-window and intelligent-selection work. Zed is the v1.0 IDE proof; ACP registry
registration is expected to satisfy the broader multi-IDE distribution requirement. IDE-specific
testing is conditional and is not an unconditional v1.0 gate. JetBrains Air and JetBrains AI
Assistant remain legitimate future or conditional candidates, not required v1.0 integrations.
The release must finish in a shape ready for ACP registry registration and the v1.0 cut; outward
publication requires explicit operator approval at execution time.

**Backlog rule:** `P9.8-FU-5` and `P9.87-FU-1` are carried into the consolidated open-work pool; the
new `P11-FU-1` session-resume capability item is owned by `P11-FEAT-ZED-RESUME` (plan number assigned at pickup), not parked. New follow-ups
discovered during Plan 11 feature development join that same backlog. `P11-FU-2` is owned by
`P11-FEAT-GATEWAY-TOOLS` for the unimplemented package/advisory capability. `P11-FU-3` owned the
conditional route/typed-contract publication gate for `P11-FEAT-GATEWAY-MCP`; it closed on
2026-08-06 after the charter amendment and all four amended PDFs were approved and published.
`P11-FU-12` through `P11-FU-15` and `P11-FU-22` are closed won't-do by Plan 11.12's Gateway MCP
retirement; `P11-FU-16` separately owns reverse research-to-documentation freshness. `P9.85-FU-3` remains parked and undecided outside Plan 11.1's
initial scope; revisit it only if Plan 11 Gateway work organically reaches budget or cost policy.

**Completion gate:** Complete `P11-FEAT-GATEWAY-CORE` and its observability route as Plan 11.1's
first gate, then assign and close the ratified TOOLS and COST-OBS slices and work through the
consolidated open-work pool before v1.0 sign-off. Plan 11 does not ship with open backlog items.
Plan 12 is not a v1.0 prerequisite and begins only as the post-launch v1.x phase. Conditional IDE
testing does not become a gate unless an explicit charter amendment says so. `P11-FEAT-REGISTRY`
is held as the last primary Plan 11 slice. Once the consolidated pool closes, the operator and
reviewer must record whether outward publication stays in 11.x-last or splits into a 13.x train; the
v1.0 release-version contract and excluded-capability inventory remain in Plan 11 either way.

**Historical Plan 11.7 context (non-authoritative; live status and next gate are in the Plan 11.7 issue [#240](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/240),
which the consolidated backlog's plan registry points to):** Plan 11.7 (`P11-FEAT-ZED-RESUME`) was partially implemented and blocked after the closed
Plan 11.1/11.2/11.4/11.5/11.6 slices. Frozen Task 0 Steps 1-4 are sealed with disposition
`stop_amend_plan_session_load_unreachable` (historical Zed 1.13.1 did not issue `session/load` after
full restart). A 2026-08-15 re-probe at commit `71cb9ed` observed Zed `1.15.0 e17dc4f…`,
independent acpx `0.12.0`, and live Redis. The live `agentCapabilities` omitted `loadSession`
and `sessionCapabilities.resume`, which is the Optimus agent's deliberate current gate. The result
is **INDETERMINATE / INTERNAL_CAPABILITY_UNAVAILABLE**, not a claim about Zed: acpx did not force
an unsupported call, Zed was not launched, and no origin-A launch occurred. It does not supersede
the historical seal or give an origin-A/amendment disposition. Three frozen Task 0 artifact paths
are absent from `origin/main`, so the repository cannot independently compare the historical 1.13.1
result; the [custody note](../../../reports/p11-feat-zed-resume-task0-evidence-custody-note.md)
records that limitation without classifying it as loss. The separate real-Zed temporary-advertisement
re-probe must commit sanitized evidence; see the [re-probe report](../../../reports/p11-feat-zed-resume-session-load-reprobe.md).
Frozen Plan 11.7
Task 0 Steps 5-7 and Tasks 1-11 remain blocked.

**Current-version evidence (2026-08-22) — supersedes the 1.13.1 technical premise, does not unblock.**
The real-Zed temporary-advertisement re-probe called for above was executed against **Zed 1.16.1**
(`eb8e1c8b5502b7007465fbbc465f4a736fa39210`) as a matched A/B control in a hermetic
`--user-data-dir` profile: arm A (Optimus not advertising) recorded `initialize` only; arm B
(advertising top-level `loadSession`) recorded exactly one `session/load` for the seeded session, with
no `session/new` fallback. Zed's capability gate is byte-identical between 1.13.1 and 1.16.1, so the
change is in what Optimus advertised, not in Zed. The historical
`stop_amend_plan_session_load_unreachable` seal stands as immutable Zed 1.13.1 evidence and is neither
retracted nor re-executed. **Tasks 1-11 stay blocked:** the approved custody amendment blocks them
regardless of correlation outcome, and that authority must be superseded by an approved forward-only
**Plan 11.7 v2** — independent review (Codex, 2026-08-22) records **GO for drafting v2, NO-GO for
starting Tasks 1-11 directly**, and additionally requires v2 to reconcile the pre-Plan-11.25 task
decomposition against the now-merged `ConversationState` / `TurnControl` / `NoticeControl` / settlement
/ dedicated-writer architecture. **The 2026-08-22 artifacts remain untracked and unpromoted through the
redaction gate**, so the "must commit sanitized evidence" requirement above is not yet satisfied.

The unimplemented error-code subset of frozen Plan 11.7 is now completed by `P11-FU-10` / Plan 11.18; this transfer does not unblock `session/load`. The standalone
server-side custody feasibility amendment is approved; the origin-A fixture v2 correction amendment
is also approved and merged (`5BB327D8…9A4D` / PR #108). Corrected `origin-a-3` executed and sealed
as Option B process-invalid (`next_corr=4` / `next_prompt=3` unclaimed; DoD success false).
Retry-preflight amendment (`P11-FU-11` / PR #110) implemented through Task 5 Path A fail-closed
terminal stop (2026-08-05; offline `unavailable_proof`; no accepted live retry). Parent Task 5
remains blocked; clean relaunch needs a budget-expansion amendment. No feasibility conclusion is
claimed. The bounded correction cycle has no approved correction pending after that Path A stop.
Owned `P11-FU-1` and `P9.8-FU-5` remain open because resume is still unimplemented and the required
Zed defect/live-evidence disposition has not been obtained; any budget-expansion/live-retry path
requires a separate amendment. The three digest-pinned amendment files intentionally retain their
approval-time draft labels and unchecked boxes; the living consolidated pool and committed
checkpoints/seals own current execution status. The existing plan-only Redis state store is not
sufficient by assumption. The charter and ratified feature sequencing map remain recorded in
[`Plan 11 v1.0 milestone charter`](2026-07-25-plan-11-v1-milestone-charter.md).
`P11-FEAT-GATEWAY-MCP` is retired by Plan 11.12. Plan 11.8 and Plan 11.11 are historical precursor
work. Plan 11.13 published HLD v2.18, LLD v2.41, Guardrails v1.3, and Test Strategy v1.7 through
the sibling reversal package; the historical amendment source tree remains immutable provenance.
The [publication evidence](../reports/2026-08-15-plan-11-13-authoritative-document-reversal-evidence.md)
records exact hashes and gates. This remains distinct from client-supplied ACP `mcpServers` under
`P11-FU-9` (all nine tasks closed through PR #119 / merge `9a93137`; deferred pinning/HTTP-SSE
relaxation/authenticated-upstream remain in the consolidated backlog; Plan 11.8 flake custody now
lives under still-open `P11-FU-6`),
`P11-FEAT-ZED-RESUME` session custody, and ACP registry publication under
`P11-FEAT-REGISTRY`. The ACP registry has a public authoritative process; pickup must pin and
execute against the then-current validator/CI behavior before freezing registration scope. The
verified local state remains version `0.1.0` in both `pyproject.toml` and ACP `agentInfo.version`,
with `authMethods: []`; the registry guide's Agent/Terminal Auth admission rule remains an external
claim to reproduce at pickup. REGISTRY must align both version declarations at the v1.0 cut and is
held last in 11.x pending the post-pool placement decision for outward publication.
`P11-FEAT-IDE` remains conditional if registry registration does not satisfy the broader multi-IDE
expectation.

## Plan 12 (Post-v1.0 v1.x Phase; Context Window Optimization and Intelligent Selection)

**Design source:** `docs/context-window-optimization-strategy.md` (standalone canonical design note; no HLD/LLD/Test Strategy anchors yet - see the Cross-Cutting section above)

**Context/intelligence implementation plan:** Plan 12.2 was first filed through PR #214 (`1f7b6a2`, 2026-10-01) as its [first implementation plan](archive/2026-10-01-plan-12-2-context-engine-implementation.md) and [first design](../specs/archive/2026-10-01-plan-12-2-context-engine-design.md). The final editions, [implementation plan v4](archive/2026-10-01-plan-12-2-context-engine-implementation_v4.md) and [design v3](../specs/2026-10-01-plan-12-2-context-engine-design_v3.md), reached `main` through PR #276 (`c509fc8`, 2026-10-08); they do not inherit PR #214's filing. Package A has local offline acceptance at 38a465f with the exact four-statement residual; [delivery](../reviews/2026-10-02-plan-12-2-package-a-delivery.md). The CP4 offline batch is accepted at cf9bb9d ([disposition](../reviews/2026-10-04-plan-12-2-cp4-offline-review-disposition.md)). The ordinary compaction delivery under the [shipping contract](../specs/2026-10-18-plan-12-2-ordinary-compaction-shipping-contract.md) shipped to `main` through PR #382 (`4c7a006a`, 2026-10-21), with the ordinary live proof passed on the exact candidate. Plan 12.2 closed as completed on 2026-10-22, and its plan is archived. Its record and its open residuals (R-4, R-13 and R-15) are in [#237](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/237); the backlog's Plan 12.2 row is a `Moved` pointer to it, under "Archived moved plans". Plan 12.1 remains separate.

**User story:** As the agent runtime, I select, pack, summarize, invalidate, evict, and measure context under a cost- and freshness-aware policy, so the agent gets smarter while fully-loaded cost goes down, without ever silently dropping required evidence to fit a budget.

**Status:** Post-v1.0 v1.x delivery; work started in parallel under the 2026-09-29 operator direction below. The original sequence deferred all Plan 12 work until after Plan 11's v1.0 gates and the prerequisite agent and evidence work. That start restriction is superseded for parallel Plan 12 work. Each intelligent-selection slice must still assess the cost, evidence, trust, freshness, loop/skill, and agent-run inputs it needs.

**2026-09-29 operator direction:** Plan 12 work started in parallel ahead of the v1.0 gate described
above. This does not make any Plan 12 item a v1.0 requirement. The Plan/Chat advisory-answer
residual (`P12-FU-1`) was ruled out of v1.0 and carried into Plan 12. It and its separately owned
non-AGENT conversation dependency (`P11.25-FU-1`) were delivered by
[Plan 12.1](archive/2026-09-29-plan-12-1-plan-chat-advisory-answer-implementation.md), on a separate
branch from `main`, not in the Optimus sandbox (PR #212). Plan 12.1 and both records were closed as
completed on 2026-10-20 (#238, #246, #247). Plan 12.2 was subsequently filed and Package A locally
accepted; Package A reached `main` through PR #276 (`c509fc8`, 2026-10-08). The sandbox retains its reported effect-producer gap until separately synchronized.
Plan 12's live status is in [#235](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235) (the pool's `Plan 12` row is a `Moved` pointer to it); ADR-016 records the four-checkpoint cadence.

**Source anchors:**
- `docs/context-window-optimization-strategy.md` - Context Type x Mechanism Matrix, Selection Pipeline, Selection Model, Freshness and Dependency Precedence, Prompt Packing and Cost Controls, Compaction, Offline Promotion Gates, Online Guardrails, Context Regret, Baseline and Ablation Plan, Calibration Items.
- Depends on: Plan 7's cost-attribution ledger, Plan 4's evidence/tool-output trust, Plans 5/6/6.5's guardrail and MCP/config/runtime trust signals, Plan 9's loop/skill state.

**Owned deferred follow-ups (sole custody):**
- `P9.8-FU-2` — intelligent ambiguous-reference ranking with measured wrong-target regret and a
  fail-closed threshold.
- `P9.8-FU-3` — dynamic, model-aware context budgets and injection-safe required-file
  summarization with measured quality/cost trade-offs. [#243](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/243)
  owned it until it closed on 2026-11-29; Plan 12.15 ([#673](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/673),
  [ADR-049](../../decisions/ADR-049-model-aware-context-budget-for-haiku-5-5.md)) delivered a model-aware budget for one entry
  (Haiku 5.5), and Plan 12.22 v2 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940),
  [ADR-069](../../decisions/ADR-069-added-one-line-entries-for-haiku-5-5.md)) adds one-line entries after it; the remaining routes and the required-file outline work moved to
  [#235](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235) when #243 closed.
- `P9.85-FU-1` — intelligent observation compression replacing fixed fail-closed carryover.
- `P9.85-FU-2` — dynamic planning-evidence partition replacing the fixed split. Plan 12.13 (#245) recalibrated the fixed
  split from 4 KiB/12 KiB to 6 KiB/10 KiB; no dynamic partition is built.
- `P11.25-FU-1` — non-AGENT conversation carriage (designated 2026-09-29).
- `P12-FU-1` — Plan/Chat advisory-answer capability, the residual of HLD §7 outside Plan 2's scope
  (designated 2026-09-29). It depends on `P11.25-FU-1` and reuses Plan 2's enforcement unchanged.

Full acceptance criteria for all six live in the
[Consolidated Deferred Follow-Ups backlog](2026-07-23-consolidated-deferred-followups-backlog.md);
this list is a pointer, not a duplicate.

`P9.8-FU-5` is explicitly excluded; its Zed client-stability custody remains in that same
consolidated backlog document, not owned by Plan 12.

**Expected deliverables:**
- Selection/scoring engine implementing the utility function (weighted relevance, dependency-coverage gain, authority, recency, user pin, failure recurrence, evidence-diversity gain, minus redundancy penalty), dependency-closure resolution, and budget-constrained packing.
- Two-phase trust/freshness gating, cache-stable prompt packing, and compaction triggered by the defined high-water marks (context usage threshold, iteration boundary, tool-output budget, repeated-failure pollution, model-tier downgrade, scope/approval change).
- Offline promotion-gate harness (patch correctness, fully-loaded cost, stale-context rejection, context regret, coverage@line-budget, injection safety) and the null-baseline / single-mechanism / combination ablation suite.
- Online guardrail circuit breakers (missing attribution, budget overshoot, incomplete dependency closure, low freshness confidence, cache-hit degradation) with anti-thrash cooldown.

**Explicit non-goal for this plan's initial scope:** promoting any calibration placeholder (15% savings target, regression thresholds, latency/cache baselines) to a binding release gate, and folding this content into the HLD/LLD/Test Strategy PDFs. Both happen later, and only after Optimus eval runs calibrate the placeholders and the promotion gates are accepted.

## Recommended Sequence

1. Plan 1: Core runtime and ACP transport.
2. Plan 2: Mode/state/mutation boundary.
3. Plan 3: Gateway-only configuration and gateway client.
4. Plan 4: Tool policy and evidence acquisition.
5. Plan 5: Permission/pre-tool/shell guardrails.
6. Plan 6: Prompt-injection/MCP/CI parity.
7. Plan 6.5: Guardrail hardening and MCP runtime trust wiring.
8. Plan 7: Usage accounting and observability.
9. Plan 8: Retry, fitness gates, and release gates.
10. Plan 8.5: Release-gate hardening and golden-harness wiring.
11. Plan 9: Bounded loops and curated workflow skills.
12. Plan 9.5: Agent orchestration and end-to-end coding workflow.
13. Plan 9.7: Local dev infra auto-start and keychain-based setup — **merged (PR #32,
    2026-07-09); complete operator walkthrough recorded 2026-07-11.** IDE `session/prompt`
    completion was subsequently closed by Plan 9.75.
14. Plan 9.75: Zed HITL ACP conformance and real Zed completion — **complete (2026-07-10),**
    merged through PR #36 at `4fe353bb21ff3a39914e5cf84979a4494c54e25b`; evidence in
    `reports/plan-9-75-zed-hitl-runtime-evidence.md`.
15. Plan 9.8: Task-aware workspace context for planning — implemented and live-verified 2026-07-11;
    exact-path Zed mutation under filler pressure proven; ambiguous refusal on-wire with Zed stay-up
    deferred as P9.8-FU-5; evidence in `reports/plan-9-8-task-aware-context-evidence.md`.
16. Plan 9.85: Multi-turn read-observe-replan workflow — implemented and live-verified
    2026-07-12 for the oversized-required-context trigger; deferred from Plan 9.8 as P9.8-FU-1;
    closes the gap where required context exceeds the single-pass budget; evidence in
    `reports/plan-9-85-multi-turn-acpx-evidence.md`.
17. Plan 9.87: Model-initiated replanning and live refusal evidence — **closed**; FU-4A/FU-5
    proven, FU-4B accepted-open (exhausted) via Plan 9.88 ceremony
    `fec114b7fc79da35ea399f4d66e22e776e6b76a3`.
18. Plan 9.88: FU-4B evidence remediation and Plan 9.87 closure — **closed** (Outcome B
    accepted-open); completed before Plan 9.9 began.
19. Plan 9.9: Operator packaging and credential diagnostics — **implemented and live-verified**;
    implementation SHA `f120a5afde39e3b3a8a405211ae71653b6e75665`, evidence report SHA
    `cde9cb9d22c32d0d0fe05b019543d6b1b5ba78a5`; owns cross-layer provider/key mismatch diagnostics
    and non-editable-install root discovery; evidence in
    `reports/plan-9-9-operator-packaging-evidence.md`.
20. Plan 9.95: Usage, telemetry, and evidence-tooling correctness — implemented;
    `P9.85-FU-6`, `P9.88-FU-2`, and `P9.88-FU-3` closed; evidence in
    `reports/plan-9-95-usage-telemetry-evidence.md`.
21. Plan 9.96: Operator-controlled debug and launch trust — **implemented**; Task 9 evidence
    verified 2026-07-23 against base `031fc651dbc6b1d21cd714a0c8f5db9ea006b028`; closes
    `P9.85-FU-7` and `P9.9-FU-1`; evidence in
    `reports/plan-9-96-operator-debug-launch-trust-evidence.md`.
22. Plan 9.98: Real ACPX session evidence for Plan 9.96 Task 9 — **implemented and
    real-dependency verified** at `74d4ff21173a597c3b274cf6e6cbdf8a7eb43697`; evidence in
    `reports/plan-9-98-real-acpx-session-evidence.md`.
23. Plan 9.99: Credential URI security-snapshot canonicalization — **implemented** at `f2b6b21`
    (PR #66); prerequisite for Plan 9.96 Task 9 closure.
24. Plan 10: Consolidated deferred follow-ups pool — **retired** after Plans 10.1–10.3 closed;
    Plan 10.4 was never allocated. No future Plan 10.x slot will be created. The remaining open
    custody is carried by the consolidated open-work pool, with Plan 12 retaining its explicitly owned
    context-intelligence follow-ups.
25. Plan 11: Unified Gateway Capabilities Broker — **v1.0 milestone**: feature-complete agent
    except for Plan 12, Zed ACP proof, ACP registry registration/readiness, and closure of the
    consolidated open-work pool before sign-off. Registry registration is expected to satisfy the
    broader multi-IDE requirement; IDE-specific testing is conditional and not an unconditional gate.
    REGISTRY is the last primary 11.x holding position, with outward publication reassessed for a
    possible 13.x split after the consolidated pool closes.
26. Plan 12: Context window optimization and intelligent selection — explicit **post-v1.0 v1.x**
    phase. The original sequence started it only after Plan 11's feature and backlog-closure gates,
    Plan 9.8, Plan 9.5 task-level agent orchestration, and the real golden harness were stable
    (superseded for parallel sandbox work by the 2026-09-29 operator direction in the Plan 12
    section).

The recommended sequence builds the executable release skeleton while ensuring the higher-risk guardrail surface is stable before Plan 7 starts recording guardrail and MCP audit events. Plan 8.5 closes PR #21 review gaps in shadow promotion fidelity, zero-upstream-credential scan coverage, golden-harness CLI wiring, command timeouts, shadow copy cost, and fitness-gate telemetry cost before Sprint 1 sign-off is treated as complete. Plan 9.5 composes the Phase 1 primitives into a working local-first coding agent; Plan 9.8 establishes the specific task-aware context correctness floor before Plan 12 adds context-window intelligence. The original sequence placed Plan 12 last because it depends on Plan 9.8 and inputs from Plans 4, 5, 6, 6.5, 7, 9, and 9.5. The 2026-09-29 operator direction supersedes that start order for parallel sandbox work; its PDF fold-in remains deferred until calibration is accepted.

Plan 9.9 follows Plan 9.8 as a separate operator-runtime hardening lane. It owns the two deferred
Plan 9.7 packaging/credential diagnostics and does not expand Plan 9.8's context-selection scope.
Plan 9.9 established and live-verified the non-editable install contract. Future operator and
Plan 9.8 regression runs use `uv tool install . --reinstall`; the historical Plan 9.8 evidence
remains unchanged.
Plan 9.85 is a separate lane from both Plan 9.8 and Plan 9.9: it extends Plan 9.8's single-pass
correctness floor to bounded multi-turn planning when required context cannot fit one pass, and it
neither depends on nor blocks Plan 9.9. Plan 9.85 is implemented and live-verified for the
oversized-required-context trigger; `P9.85-FU-4` (model-initiated replanning when Plan 9.8 context
already fits) and `P9.85-FU-5` (live model-emitted `REFUSE:` demonstration) are explicitly deferred
to the newly tracked **Plan 9.87**, which follows Plan 9.85; **Plan 9.88** remediated FU-4B
and closed Plan 9.87 (Outcome B accepted-open) before Plan 9.9 in the sequence above. Plan 9.87
and Plan 9.88 are closed; Plan 9.9 is now itself implemented and live-verified (implementation SHA
`f120a5afde39e3b3a8a405211ae71653b6e75665`).

Plans 9.6 and 9.7 sit alongside each other, not in a strict dependency order: Plan 9.6 owns the Phase 1 working-agent sign-off gate (live Redis/Gateway/e2e proof plus the real-IDE HITL artifact) and the original sequence deferred Plan 12 until it passed (superseded for parallel sandbox work by the 2026-09-29 operator direction above); Plan 9.7 only changes how an operator's local Redis/Gateway dependencies get started before a session and does not touch what Plan 9.6 proves or gate. Plan 9.7 merged independently of Plan 9.6's remaining open HITL item. **Plan 9.75** follows Plan 9.7 in the recommended sequence: it fixes the open Zed HITL / `toolCall` permission payload and closes Plan 9.7's deferred planning-bar DoD using the Plan 9.7 operator PATH install for manual verification. Plan 11 is tracked separately as the v1.0 milestone and is not yet scheduled; do not fold its gateway-capability-broker scope into 9.6, 9.7, or 9.75 when picking up either.
