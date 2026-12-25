# Documentation index

Every folder under `docs/` works the same way:

- **The folder root holds only current documents**, in their latest version.
- **Everything else is in that folder's `archive/`**: superseded versions and records of finished
  work. Archived files are kept byte-for-byte and are never edited.

Documents are found by file name, so moving one into `archive/` needs no test or tool change
(see `tools/doc_paths.py`). When a document stops being current, move it to the `archive/` beside
it and remove its line below. A test checks that this index lists every current document.

## Design documents (authoritative)

| Document | What it is |
|---|---|
| [Architecture (HLD) v2.28](Optimus-Cost-Agent-Architecture-v2.28.pdf) | High-level design. v2.28 (#922) summarizes the independent dependency audit and points to Test Strategy v1.13 (§§12–13). v2.27 (#831) changes only the §12 code-coverage row and the §13 Test Strategy pointer: the CI check as split by #785, at `231563c`. v2.26 (#512) changes only §14.8 at `72d2349`: an Agent-mode answer settled after the recovery nudge is treated as a refusal settled after it; all other content is v2.25's. Plan 12.9's cost-savings report and its necessary durable-capture/Postgres accounting source at `a88fde8` (2026-11-02), §14.10. Prior EDIT, registry, Auto, escalation and timing pins remain. The [Plan 12.2 ordinary shipping amendment](sources/plan-12-2-ordinary-shipping/) controls unrefreshed Plan 12.2 material; Plans 12.5–12.7's memory work is not refreshed, nor is Plan 12.10's, 12.11's or 12.13's (M1 index, M3 memory store and continuity, M2a `/why` and ranked ambiguity; see ADR-037 to ADR-046), nor Plan 12.15's model-aware budget for Haiku 5.5 (ADR-049; its 16,384 values describe the hybrid history anchor, not the pack; refresh owned by #733, Claude), nor Plan 12.16's memory learning and episode archive (M6; ADR-050; refresh owned by #733, Claude). The edition states ADR-034 as Proposed at `a88fde8`; ADR-035 has since accepted it. #361 adds search-independent metadata with shared safeguards; qualified unit/loopback evidence only. |
| [LLD v2.52](Optimus-Cost-Agent-LLD-v2.52.pdf) | Low-level design; v2.52 (#722) changes only §4B.1 and §4B.3 (native baseline p. 19) at `7e49871`: a path that holds a space is named in double quotes (READ, WRITE, EDIT, ranged READ, OUTLINE, LIST and TEST arguments), the `PLAN_PATH_UNQUOTED` notice, a quoted EDIT header's binding, the current agent and multi-turn planner prompt versions, and the stored-plan `record_version` guard; all other content is v2.51's. v2.51 (#841) corrects only the §4A mode-specific permission matrix on physical p. 18 (native baseline p. 16): policy-gated web search/extract is `No` in Plan/Chat and `Yes` in Agent; the mode guard denies Plan/Chat, and Agent retains `ToolInvocationPolicy` and provenance controls. HLD v2.27 and runtime behavior are unchanged. Plan 12.17's separate proposed `PUBLIC_METADATA` permission (Chat/Agent allowed, Plan denied) remains outside #841. All other content is v2.50's. v2.50 (#512) changes only §4B.1, §13.11.1 and §13.11.3 at `72d2349`: the multi-turn grammar's `ANSWER:` form, an answer settling as a completed run with `runStopReason` `PLANNING_ANSWERED` and no plan update, and a waiting answer handled as a waiting refusal; all other content is v2.49's. v2.49 (#576) corrected only §4B.5 at `31c6de5`: an unappliable EDIT ends as `end_turn` with `_meta.outcome` `failed` (unless a cancel was accepted first), sends no completed plan, and shows the per-code completion message; all other content is v2.48's. does not cover Plans 12.10 to 12.13's memory (M1 index, M3 memory store, continuity, backups and import, M2a `/why`, ranked ambiguity and the 6 KiB/10 KiB partition; see ADR-037 to ADR-046 and Plans 12.12 and 12.13), nor Plan 12.15's model-aware budget for Haiku 5.5 (ADR-049; refresh owned by #733, Claude), nor Plan 12.16's memory learning and episode archive (M6; ADR-050; refresh owned by #733, Claude). Durable accounting ownership, authenticated usage-report route, ACP `/savings` lifecycle, Auto attribution and reference/snapshot arithmetic at `a88fde8`, §13.13–§13.16. Corrects Redis ledger descriptions and closed route lists. Prior pins and the [Plan 12.2 ordinary shipping amendment](sources/plan-12-2-ordinary-shipping/) remain. The edition states ADR-034 as Proposed at `a88fde8`; ADR-035 has since accepted it. ADR-041 subsequently enables Haiku prefix caching and changes the shipped and Auto composition hashes; this edition retains its stated source pins. #361 adds search-independent metadata with shared safeguards; qualified unit/loopback evidence only. The §11A Test Strategy v1.10 pointer remains a separate pending correction recorded on #733. |
| [Test Strategy v1.13](Optimus-Cost-Agent-Test-Strategy-v1.13.pdf) | Testing approach. v1.13 (#922) records the independent audit, required CI outcomes and dated CI evidence (§8A and §16.3). v1.12 (#831) describes the CI check as split by #785 (§8A, at `231563c`), follows it in §15.1 and §15.6, and adds its dated run-time evidence (§16.2). v1.11's content is otherwise unchanged: it adds the real Postgres capture/report tier, selection and credential-boundary prerequisites, and Plan 12.9's qualified evidence (§15.8, §16.1). Preserves the failed Windows full suite and later paging-fix limitations; Linux PR evidence at `c2ec782` and successful main-push run 41458258151 at `a88fde8` are separately attributed. Retained Plan 12.2 material is read with the [ordinary shipping amendment](sources/plan-12-2-ordinary-shipping/). #361 adds search-independent metadata with shared safeguards; qualified unit/loopback evidence only. |
| [Agent Execution Guardrails and Workflow Strategy v1.5](Optimus-Cost-Agent-Agent-Execution-Guardrails-and-Workflow-Strategy-v1.5.pdf) | Execution guardrails; v1.5 replaces only the v1.4 cover, recording the filed D7 provenance (ADR-018), the merge of the v2.19/v2.42/v1.8 companions (PR #276) and their corrected successors v2.20/v2.43/v1.9 and Roadmap v11, which are local filing candidates like v1.5 itself (2026-10-15); the body is unchanged; its cover and inherited Context Engine activation statements are amended by the [Plan 12.2 ordinary shipping amendment](sources/plan-12-2-ordinary-shipping/) |
| [Architecture Roadmap v11](Optimus-Architecture-Roadmap-v11.pdf) | Long-range roadmap; v11 classifies each phase as implemented, approved requirement or proposed (correction of 2026-10-15; reviewed local filing candidate); current Plan 12.2 status is in the [Plan 12.2 ordinary shipping amendment](sources/plan-12-2-ordinary-shipping/) |
| [Plan 12.2 ordinary shipping amendment](sources/plan-12-2-ordinary-shipping/) | Filed 2026-10-18 Plan 12.2 statements and historical evidence. HLD v2.28 / LLD v2.52 carry forward v2.24 / v2.47 (through HLD v2.25, v2.26 and v2.27, and LLD v2.48, v2.49, v2.50 and v2.51), which retain their earlier registry, production-construction, Auto, escalation and timing refreshes and add Plan 12.9 with its necessary accounting prerequisite; Test Strategy v1.13 carries forward v1.10 through v1.11, which adds that report's checks and qualified evidence, and v1.12. This amendment remains controlling for unrefreshed Plan 12.2 material and retains its Guardrails/evidence/roadmap scope. The frozen amendment and predecessor sources stay unchanged |
| [#922 independent dependency audit sources](sources/issue922-independent-audit/) | HLD v2.28 and Test Strategy v1.13 exact edits, deterministic build tools and validation record |
| [#831 CI job split sources](sources/issue831-ci-job-split/) | HLD v2.27 and Test Strategy v1.12 successor sources, the exact edits, predecessor and output hashes, build and validation record |
| [#512 Agent-mode answer settlement sources](sources/issue512-answer-settlement/) | HLD v2.26 and LLD v2.50 successor sources, exact §14.8, §4B.1, §13.11.1 and §13.11.3 edits, predecessor hashes, build, validation and the comparison with main |
| [#722 LLD v2.52 successor sources](sources/issue722-quoted-paths/) | LLD v2.52 source, exact §4B edits, predecessor and source hashes, reproducible build and validation record |
| [#841 LLD v2.51 successor sources](sources/issue841-web-permission-matrix/) | LLD v2.51 source, exact physical-page-18 permission-matrix edit, predecessor and source hashes, reproducible build and validation record |
| [Plan 12.15 fresh qualification set sources](sources/plan-12-15-fresh-set/) | #673 Task 0: the approved sampling proposal, the builder that reproduces `tests/fixtures/plan12_memory_m2c_fresh/` byte for byte, the frozen pool (every PR considered, with its decision and referenced issues' labels) and the final queries |
| [#576 EDIT failure lifecycle sources](sources/issue576-edit-failure-lifecycle/) | LLD v2.49 successor sources, exact §4B.5 edits, predecessor hash, build, validation and the item-by-item comparison with main |
| [#361 metadata-independence sources](sources/issue361-search-independent-metadata/) | Complete HLD v2.25, LLD v2.48 and Test Strategy v1.11 successor sources, exact edits, predecessor hashes, build/validation and evidence boundaries |
| [Plan 12.9 cost-savings successor sources](sources/plan-12-9-cost-savings-successor/) | Codex's successor text, assembled baseline-keyed sources and filing validation for HLD v2.24, LLD v2.47 and Test Strategy v1.10; scoped report/accounting inspection at `a88fde8`, with separately attributed execution evidence |
| [#397 escalation successor sources](sources/p397-escalation-successor/) | Preserved predecessor text, sources and validation for HLD v2.23 and LLD v2.46 at `5977155`; inputs to the Plan 12.9 successor |
| [Plan 12.4 Auto-mode successor sources](sources/plan-12-4-auto-mode/) | Preserved predecessor text, baseline-keyed sources and validation for HLD v2.22 and LLD v2.45 at `bf440cb`; inputs to the #397 successor |
| [Agent-mode localized EDIT successor sources](sources/agent-localized-edit/) | Preserved predecessor sources and validation for HLD v2.21 and LLD v2.44; their baseline-keyed page bodies are the inputs to the Auto successor |
| [Capability and evidence correction sources](sources/capability-evidence-correction/) | Sources, authoring tools, correction map and validation record for HLD v2.20, LLD v2.43, Roadmap v11 and Test Strategy v1.9, and the Guardrails v1.5 cover |
| [Plan 12.2 closure publication sources](sources/plan-12-2-context-engine-closure/) | Sources the HLD v2.19, LLD v2.42, Guardrails v1.4 and Test Strategy v1.8 were built from (Plan 12.2 Context Engine closure). Still the source of the Guardrails v1.5 body (unchanged from v1.4), and historical provenance for the archived v2.19, v2.42, v1.4 and v1.8 |
| [Plan 12.4 Auto-mode pilot evidence](sources/plan-12-4-auto-pilot/) | Content-free evidence for the Auto judge: the evidence report, every view's tables, the frozen settings and the exploratory combinations; the digest-bearing manifest stays in the review kit, pinned by SHA-256 |
| [Plan 12.4 round 2 evidence](sources/plan-12-4-auto-round2/) | Content-free evidence for round 2, the challenger round on a fresh sealed split: the evidence report, every view's tables, the frozen settings, the manifest and a tool that recomputes every view; H stays (Checkpoint R2, 2026-10-27; Plan 12.4 v10, the closing record, is in the plans archive) |
| [#433 approval-store validation](sources/p433-approval-store/) | Sanitized evidence for bounded multipart approval storage: the measured Windows credential limit, the real Credential Manager round trip and the test runs, with hashes (ADR-030) |
| [#397 escalation validation](sources/p397-escalation/) | Sanitized evidence for one Auto escalation and the two fixes its testing found (#432 and the host/Gateway timing contract): the heads, full suites, revert checks, the scripted and real-model Zed cases, spend and reviews, with hashes (ADR-029) |

## Decision records (ADRs)

Operator decisions with their verbatim context, the options considered and the trade-offs. Read the
relevant records before proposing a change in their area.

| Document | What it is |
|---|---|
| [Decision log guide and index](decisions/README.md) | Rules for recording decisions, and the index of records |
| [ADR-001: Context Engine as a separate product](decisions/ADR-001-context-engine-separate-product.md) | Loose coupling; the Optimus floor stays |
| [ADR-002: History strategies and picker](decisions/ADR-002-history-strategies-and-picker.md) | Compaction (default), hybrid, sliding window; IDE picker |
| [ADR-003: Context ceiling and history limits](decisions/ADR-003-context-ceiling-and-history-limits.md) | About 256K for all models; history past 512 KiB while the engine is attached; Haiku removed |
| [ADR-004: Curated model registry](decisions/ADR-004-curated-model-registry.md) | YAML tiers, origin rule, per-token selection among eligible models |
| [ADR-005: Cost alerts, not limits](decisions/ADR-005-cost-alerts-not-limits.md) | No Optimus cost stops; alerts at thresholds |
| [ADR-006: Summarizer model](decisions/ADR-006-summarizer-model.md) | From the ultra-cheap tier, behind a quality gate |
| [ADR-007: Auto mode tier routing](decisions/ADR-007-auto-mode-tier-routing.md) | Classifying each request into a tier |
| [ADR-008: Final review step and modes](decisions/ADR-008-final-review-step-and-modes.md) | Standard and Thorough |
| [ADR-009: Loop control](decisions/ADR-009-loop-control-without-stopping-the-user.md) | Never open-ended, never a silent stop |
| [ADR-010: Data handling on Chinese-model routes](decisions/ADR-010-data-handling-for-chinese-model-routes.md) | No restriction now (deferred) |
| [ADR-011: How decisions are recorded](decisions/ADR-011-how-decisions-are-recorded.md) | This log, in the repository |
| [ADR-012: Cost-savings report](decisions/ADR-012-cost-savings-report.md) | A Plan 12 feature: net savings, with a stated baseline |
| [ADR-013: Plan 12 effect repair](decisions/ADR-013-plan12-effect-producer-repair.md) | First code step; real WRITE/TEST boundaries and cancellation; later Package A authority |
| [ADR-014: Request guard and source floor](decisions/ADR-014-all-session-request-guard-floor-clarification.md) | ADR-003 clarification with full-floor route evidence required |
| [ADR-015: Cost-stop removal sequencing](decisions/ADR-015-cost-stop-removal-sequencing.md) | After accounting/D6, without waiting for ADR-009 |
| [ADR-016: Checkpoint cadence](decisions/ADR-016-checkpoint-review-cadence.md) | Fable then Codex at at most four checkpoints; local task commits; Package A publication |
| [ADR-017: Package A coverage residual](decisions/ADR-017-package-a-coverage-exception.md) | Exact one-time four-statement exception at 38a465f; result remains NOT MET |
| [ADR-018: Plan 12 CP4 numeric policy](decisions/ADR-018-plan12-cp4-numeric-policy.md) | Measured numeric set, whole-turn availability limitation and the D7 request-capacity exception; the operator's acceptance is quoted verbatim (source S4) |
| [ADR-019: Plan 12 Task 1 policy integration](decisions/ADR-019-plan12-task1-policy-integration.md) | Accepted Task 1 mechanisms and the proposed governed integration of ADR-003 to 006 |
| [ADR-020: Test cadence and staged delivery](decisions/ADR-020-test-cadence-product-coverage-and-staged-delivery.md) | Accepted policy/mechanisms and Plan 11.30 progress exception; Tasks 0–3 locally accepted/delivered; local Task 6 accepted with approved checkout exception; report/docs delivered at 1c7be2d; Stage B Task 4/C/G accepted and local delivery verified at `43eb190`; Task 5/D accepted and local delivery verified at `66ddabf`; Stage B governance and local Task 6 accepted at measured `3cece0a`; results delivered at `26bd667`; corrected integration contract and revised-v5 wording accepted; Claude/Codex responsibility clarified; v5 approved; I1 bootstrap local delivery verified at `6f1935d`; PR279 main-push baseline accepted at `4ed9b25`; current (2026-10-11): I1 merged on main via PR #279 (`4ed9b25`) and its main-push baseline accepted; I2/I3 integration merge committed locally at `ea88814e` (tree `9048bc8d`) and accepted, with I3 evidence including the WSL platform discharge; I4 exact-source finals accepted at `ea88814e` (Windows/WSL canonical gates and validation pass); S1 reader correction delivered at `343b233a` and accepted, with corrected-source I4 finals accepted at that pin (Windows/WSL canonical gates and validation pass; WSL platform obligation discharged at that pin only); documentary delivery `281f8ce7` accepted and its forward WSL platform obligation discharged; PR #280 published at `281f8ce7`, with its candidate Linux CI and seven-module safety comparison (no regression) accepted at merge ref `1946713e`; D3 documentary delivery `228b5f6f` accepted and its WSL platform obligation discharged; D3 pushed to PR #280 without force and its new-head CI accepted at merge ref `789586d7`; PR #280 merged to main at `3dc85529` and its actual main-push CI and seven-module safety comparison accepted; the record was first merged by PR #280 and is now byte-frozen, so its dated draft and status wording is historical; current (2026-10-11, after Codex's 17:11:44 UTC acceptance): the terminal-docs PR #281 merged to main at `d5b4bec3` and its main-push CI accepted, with the record's bytes unchanged; Plan 11.30 v5 completed and archived (operator grant "YES", a direct operator reply in Codex chat on client date 2026-10-12, recorded by Codex at 2026-10-11 19:05:47 UTC, answering the exact question that approved closing Plan 11.30, archiving v5 and the kickoff, Checkpoint A, Checkpoint B dated 2026-10-05 and Task 3 records byte-for-byte, and one normal-hook closing commit); cleanup held |
| [ADR-021: Bounded GitHub authority switch](decisions/ADR-021-bounded-github-authority-switch.md) | Mechanism for moving the status authority of 49 Optimus work records to their GitHub issues, accepted by the operator on 2026-10-12 (sources S6 and S7) and activated by the merge of PR #285 (`f4f0e2f8`, 2026-10-12) |
| [ADR-022: GitHub Issues as the work register](decisions/ADR-022-github-issues-as-the-work-register.md) | Corrects only ADR-021's pool-first intake: new plans, defects and follow-ups are created as issues, the unfinished remainder of the open work migrates in dependency-bounded groups, the backlog is transitional and documents keep scope, design, history and pointers; operator requirement accepted (source S8), mechanism proposed by Claude and reviewed by Codex |
| [ADR-023: Plan 12.2 shipped admission and default planner](decisions/ADR-023-plan12-shipped-empirical-admission-and-default-planner.md) | Historical exact-snapshot Haiku 5.5 empirical admission (`verified: false`) and the medium-then-easy default planner. ADR-025 supersedes the one-hash/one-model admission mechanism with per-entry evidence and the trusted operator override; ADR-023's other decisions and residuals remain |
| [ADR-024: Accepts ADR-009 as scoped](decisions/ADR-024-accepts-adr-009-loop-control-phase-1-scope.md) | Loop control Phase 1: a detector, one nudge and a Continue/Stop check-in, escalation after Auto; operator D1–D3 (source S10) |
| [ADR-025: Models are configuration](decisions/ADR-025-models-are-configuration-per-model-admission.md) | Per-model admission evidence in each registry entry, a conservative default estimator, per-model stops and the operator override; operator N1(a) and N2(a) (source S11) |
| [ADR-026: Exception routes accept one unflagged guardrail stage](decisions/ADR-026-exception-routes-accept-one-unflagged-guardrail-stage.md) | #400 option b1: one `guardrail` stage reporting `flagged` false and no detection, decision, action, conflict or scope passes the exception-route pipeline check; every other stage still refuses; residual risk accepted by the operator |
| [ADR-027: Idle client-MCP lifetime](decisions/ADR-027-idle-client-mcp-lifetime-contract.md) | Retain in-memory continuity; positive idle delay and fresh atomic permission renewal |
| [ADR-028: Accepts ADR-007 with arm H](decisions/ADR-028-accepts-adr-007-auto-judge-h.md) | Auto mode's per-turn judge: the rules when confident, otherwise Jev, routing up when unsure; chosen by the Plan 12.4 pilot's pre-registered rule; operator acceptance (source S13) |
| [ADR-029: Accepts ADR-009's rung 2, one escalation](decisions/ADR-029-accepts-adr-009-rung-2-one-escalation.md) | An Auto turn whose nudge did not help moves once to the escalation model, with a notice and price line, before its check-in; operator choice (a), automatic (source S16; #397) |
| [ADR-030: Approval records in bounded keyring parts](decisions/ADR-030-approval-records-in-bounded-keyring-parts.md) | Keeps the 1,800-byte approval policy; stores a record over one Windows credential blob as two authenticated parts; one service-wide approvals lock (#433) |
| [ADR-031: Project memory, file policy and project identity](decisions/ADR-031-project-memory-and-evidence.md) | Plan 12.x memory architecture; one includable-files policy with `.optimusignore`; registered project identity (Plan 12.6, #390); accepted; its automatic user admission is narrowly superseded by ADR-044 |
| [ADR-032: Durable usage capture and Gateway drain](decisions/ADR-032-durable-usage-capture-and-gateway-drain.md) | Fsynced host outbox uploaded through the Gateway; only the Gateway holds the Postgres credential; database-immutable ledger and per-turn coverage epochs (Plan 12.8, #454); accepted by ADR-033 |
| [ADR-033: Accepts ADR-032](decisions/ADR-033-accepts-adr-032-durable-usage-capture.md) | Accepts durable usage capture as merged, with its disclosed limits; operator acceptance through Codex's review (source S17) |
| [ADR-034: Cost-savings report](decisions/ADR-034-cost-savings-report-read-and-presentation.md) | Gateway read route over the ledger, dated reference-model columns (D3), explicit Auto attribution and `/savings` in Zed (Plan 12.9, #248); accepted by ADR-035 |
| [ADR-035: Accepts ADR-034](decisions/ADR-035-accepts-adr-034-cost-savings-report.md) | Accepts the cost-savings report as merged, with its disclosed limits; delivery evidence stays qualified; operator acceptance confirmed by approval to merge (source S19) |
| [ADR-036: Local Gateway attach identity](decisions/ADR-036-local-gateway-attach-identity.md) | A launch reuses a local Gateway only when it proves this launch's configuration, and otherwise says why in the Agent Panel (#465); accepted by ADR-040 |
| [ADR-037: Context index storage, setup and worker](decisions/ADR-037-context-index-storage-setup-and-worker.md) | The context index lives behind a Gateway route on a dedicated Redis set up once in a terminal; accepted by ADR-040 |
| [ADR-038: Context index retrieval, tools and caching](decisions/ADR-038-context-index-retrieval-tools-and-caching.md) | A turn gets ranked context verified against disk, four read-only tools, opt-in provider caching and the named files' unsaved text in that turn's memory only; accepted by ADR-040 |
| [ADR-039: Cache the stable start of a request](decisions/ADR-039-provider-cache-breakpoint-after-the-map.md) | A measured changed question reads nothing under root caching, so an opt-in mode caches only the start of a request through the repository map; accepted by ADR-040; on by default since ADR-041 |
| [ADR-040: Accepts ADR-036 to ADR-039](decisions/ADR-040-accepts-adr-036-to-039-plan-12-10-memory-m1.md) | Accepts the Plan 12.10 memory M1 decisions as merged, with their disclosed limits; operator acceptance (source S20) |
| [ADR-041: Prefix prompt caching on by default](decisions/ADR-041-prefix-prompt-caching-on-by-default.md) | The shipped Haiku 5.5 route sets `prompt_cache: prefix`; launches re-approve the new registry hash once (#485) |
| [ADR-042: Memory store topology, commit and recovery](decisions/ADR-042-memory-store-topology-commit-and-recovery.md) | Accepted memory lives in one fenced stream per project on its own durable Redis, served only once fsync is confirmed on the appending connection; completed by ADR-045; Proposed under Plan 12.11 (#490) |
| [ADR-043: Durable ACP session retention, replay and interrupted-state refusal](decisions/ADR-043-durable-acp-session-retention-and-replay.md) | Plan 11.7 v5's D1–D13 mechanisms for #240: schema 2 over the existing Redis runtime, sealed-only resume, retained healthy uncommitted replay, sliding TTL and no purge API; accepted with the plan's exact-hash adoption, with empirical open items |
| [ADR-044: Explicit user actions for user memory](decisions/ADR-044-explicit-user-actions-for-user-memory.md) | Fresh, version-bound host commands are the only authority for user memory; automatic extraction captures off metadata; accepted with Plan 12.11 v4's exact-hash approval (#490) |
| [ADR-045: Completes ADR-042, deletion journal and recovery copy](decisions/ADR-045-completes-adr-042-deletion-journal-and-recovery-copy.md) | Purge's payload-free deletion journal and the same-drive plaintext recovery copy, as Plan 12.11 delivered them; ADR-042 stays frozen; Proposed under Plan 12.11 (#490) |
| [ADR-046: `/why`, ranked ambiguity and the 6 KiB/10 KiB partition](decisions/ADR-046-context-why-ranked-ambiguity-and-6-10-partition.md) | `/why` explains a session's last context preparation; ambiguity stops are ranked and never chosen; planning evidence is split 6 KiB/10 KiB; Proposed under Plan 12.13 (#545) |
| [ADR-047: ACP error selection at request boundaries](decisions/ADR-047-acp-error-selection-at-request-boundaries.md) | Wire responses for missing dependencies, unavailable sessions and active-turn contention under #304. Independent review accepted. |
| [ADR-048: Approval capacity and legacy retirement](decisions/ADR-048-approval-capacity-and-legacy-retirement.md) | Approval records up to 6,400 bytes in at most five parts; legacy approvals are no longer promoted and `revoke` removes them (Accepted; partly supersedes ADR-030) |
| [ADR-049: Model-aware context budget for Haiku 5.5](decisions/ADR-049-model-aware-context-budget-for-haiku-5-5.md) | One registry entry packs to a cost target above ADR-038's 16,384-token budget, never below it, keeping the legacy selection (Plan 12.15, #673; Accepted-with-open-items) |
| [ADR-050: Memory M6 before M5a, M7 and M3 part 3](decisions/ADR-050-memory-m6-before-m5a-m7-and-m3-part-3.md) | Supersedes ADR-031's delivery-order sentence: M6 follows M2 and precedes M5a, M7, M3 part 3 and M5b (their relative order settled by ADR-053); M6's episode archive is plaintext task history with no memory item references (Plan 12.16, #738) |
| [ADR-051: Approvals signing key](decisions/ADR-051-approvals-signing-key-rule-repair-and-rotation.md) | One validity rule for the approvals signing key, `rotate-key` as its repair, and rotation taking effect at the next locked operation (Accepted) |
| [ADR-052: Parallel CI jobs and documentary route](decisions/ADR-052-parallel-ci-jobs-and-documentary-route.md) | Accepted successor to ADR-020's Linux CI execution rule: parallel product and tool jobs, undisplaced main evidence, a documentary PR route (#785) |
| [ADR-053: Memory slice order after M6](decisions/ADR-053-memory-slice-order-after-m6.md) | M5a, M5b, M7, then M3 part 3 (encryption, #491) last; completes ADR-050 open item 1 and settles the order it left open; its open item 2 (the M5b skip) is answered by ADR-066: M5b closed after its probe, so M7 is next |
| [ADR-054: Tool tests in three CI shards](decisions/ADR-054-tool-tests-in-three-ci-shards.md) | Amends only ADR-052's job count and 12-minute full-PR target: one product job plus three tool shards (#785) |
| [ADR-055: Product tests in two CI shards](decisions/ADR-055-product-tests-in-two-ci-shards.md) | Two product shards by path hash with combined coverage; supersedes only ADR-054's whole product job (#785) |
| [ADR-056: Memory M5a split and dependency policy](decisions/ADR-056-memory-m5a-split-and-dependency-policy.md) | Splits M5a into Plan 12.17 (M5a-1, Maven and Spring, #836) and M5a-2 (Gradle, uv, C1, #258), numbered Plan 12.18 (#875) by ADR-061; sets the platform-baseline and read-only dependency-tool policy, with C3 and C4 confirmed by the operator |
| [ADR-057: ACP invalid parameters use their JSON-RPC error code](decisions/ADR-057-acp-invalid-parameters.md) | Classifies rejected method parameters and binds the current Plan 11.7 gate to the new first-prompt response (#765) |
| [ADR-058: Plan/Chat WEB follows the mode guard](decisions/ADR-058-plan-chat-web-permission-matrix.md) | Records the operator's documentation-only ruling for #841; Codex and Claude content review complete; Claude review posted on #841; local commit, push and draft PR authorized |
| [ADR-059: M5a gold re-sealed as a recorded plan deviation](decisions/ADR-059-m5a-gold-re-seal-as-a-recorded-plan-deviation.md) | Retires the first qualification gold unopened and bounds the re-seal: codec form and vocabulary only, operator-approved new digest, disclosed (#836); content review complete (Fable 5.2, then Gemini Neon High standing in for Codex) |
| [ADR-060: M5a not qualified; case 4 attributed to the gold's convention](decisions/ADR-060-m5a-not-qualified-case-4-attributed-to-gold-convention.md) | Records the qualification outcome, the Maven oracle and the one-bit check, and the delivery claim "not qualified; attribution: predominantly the evaluation method" (#836); historical: Plan 12.18 requalified M5a (#869, #871); content review complete (Fable 5.2, then Gemini Neon High standing in for Codex) |
| [ADR-061: Memory M5a-2 scope and requalification](decisions/ADR-061-memory-m5a-2-scope-and-requalification.md) | Picks up M5a-2 as Plan 12.18 (#875) before M5b and folds in M5a's requalification (#869) and the M5a-1 follow-ups; closes ADR-056 open item 2; #870 settled as nearest-wins, with option C kept as #876. Delivered 2026-12-24: closure record `reports/plan12-memory-m5a2/closure.json` |
| [ADR-062: A refused client MCP server definition may name its rule in the answer](decisions/ADR-062-client-mcp-definition-rule-id-in-the-answer.md) | Allows the fixed rule ID as `data.reason` when `session/new` refuses a definition with a typed `ClientMcpConfigError`, an answer ADR-057 kept without data (#881); the session export is owed |
| [ADR-063: Diagnostic host after an early local Gateway exit](decisions/ADR-063-diagnostic-host-after-early-gateway-exit.md) | Applies ADR-036's diagnostic host when the owned local Gateway exits before readiness and no compatible listener is available (#726) |
| [ADR-064: Expired dependency-audit exceptions give no credit](decisions/ADR-064-expired-dependency-audit-exceptions.md) | Defines UTC expiry and records the decision to continue the full audit with zero credit for stale records (#919) |
| [ADR-065: Independent dependency audit and static results](decisions/ADR-065-independent-dependency-audit-and-static-results.md) | Records the operator-approved concurrent install and the required independent audit and static results (#918) |
| [ADR-066: Memory M5b scope, implementer and the conditional skip to M7](decisions/ADR-066-memory-m5b-scope-and-conditional-skip.md) | Approves Plan 12.21 (#937) with Claude as implementer; if the probe validly shows no clear gain, M5b closes after it and M7 is next, once the operator has read the verdict; answers ADR-053 open item 2. The probe was inconclusive, and the operator closed M5b on 2026-12-25: `reports/plan12-memory-m5b/probe.json` |
| [ADR-067: Memory M7's first plan](decisions/ADR-067-memory-m7-first-plan-scope.md) | Approves Plan 12.22 (#940) with Claude as implementer: leaves out the reranker the operator had confirmed, writes the Q&A answer keys at the start of the map plan, and keeps pack detail and size as separate decisions |
| [ACP launch-audit append and recovery](decisions/2026-12-05-acp-launch-audit-recovery.md) | Records the operator’s choice for undoing a verified incomplete write and the offline procedure when a torn tail survives (#849) |
| [Memory Store timed waits that expire before the request clock](decisions/2026-11-25-memory-store-timed-wait-classification.md) | Clarifies ADR-042 and records the operator's approved early `MEMORY_TIMEOUT` classification at five #614 boundaries |
| [Ordering/lifecycle/signals and queue decision](decisions/2026-10-27-ordering-lifecycle-signals-queue-contract.md) | Exact operator authority, accepted proposals, alternatives and scoped ADR-027 supersession |
| [Evidence, 2026-09-30](decisions/2026-09-30-industry-context-cost-and-model-evidence.md) | Industry practice, OpenRouter controls, model catalog snapshot |

## Research (input for Plan 12)

| Document | What it is |
|---|---|
| [Context window optimization strategy](context-window-optimization-strategy.md) | Context selection, packing, compaction and cost gates |
| [GraphRAG research](graphrag-research.md) | Graph-based retrieval options |
| [Agent evaluation tooling research](agent-evaluation-tooling-research.md) | Options for measuring agent output quality |

## Operations and policy

| Document | What it is |
|---|---|
| [Local live dependencies runbook](runbooks/local-live-dependencies.md) | Starting Redis, the Gateway and Phoenix locally |
| [Memory purge pending files runbook](runbooks/memory-purge-pending-files.md) | Checking and retiring a file that holds a memory purge pending |
| [Memory episode archive runbook](runbooks/memory-episode-archive.md) | Inventory of the task-history archive and erasing an orphaned project scope |
| [Plan 12.2 Stage C live run runbook](runbooks/plan-12-2-stage-c-live-run.md) | The bounded Stage C test release (r9): its guard, launches, custody checks and stop and continuation rules |
| [Evidence and local artifact policy](governance/evidence-and-local-artifact-policy.md) | What counts as repository evidence |

## Planning

| Document | What it is |
|---|---|
| [Plan 11.32: work-status Bugs table](superpowers/plans/2026-11-03-plan-11-32-work-status-bugs.md) | Approved scope for #354 |
| [Issue #354 classification and validation](superpowers/reports/2026-11-03-issue354-work-status-bugs.md) | Dated classification proposal, authority and evidence |

Status, priority and ownership live in the record's GitHub issue; the transitional backlog holds them only for records not yet marked `Moved` and takes no new work entries (a new plan's issue-only registry pointer row excepted). Plans do not declare their own status.

| Document | What it is |
|---|---|
| [Plans folder guide](superpowers/plans/README.md) | How plans are added, revised and archived |
| [Consolidated backlog](superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md) | Transitional register: work, status and next gates only for records not yet moved to GitHub issues (`Moved` rows link theirs); it takes no new work entries (a new plan's issue-only registry pointer row excepted) |
| [Work status table][work-status-hosted] | Live table of the repository's GitHub issues, the work register, hosted on GitHub Pages (no checkout needed); the issues are authoritative. Source: [`work-status.html`](work-status.html). Fallback: the repository's open issues on GitHub, linked from the page and from the backlog |
| [Phase 1 roadmap](superpowers/plans/2026-07-01-phase-1-roadmap.md) | Historical sequencing of Phase 1 |
| [Plan 11 v1.0 milestone charter](superpowers/plans/2026-07-25-plan-11-v1-milestone-charter.md) | What v1.0 must contain |
| [Hardening masterplan](superpowers/plans/hardening-runtime-quality-masterplan.md) | Status and plan links for the 15 hardening tracks, including the completed audit-tool integrity and typing plan |
| [Duplication remediation candidate disposition ledger](superpowers/reports/2026-12-04-issue323-candidate-disposition-ledger.md) | #323 candidate receipts and source-bound delivery evidence |
| [Hardening: CI guardrail truthfulness](superpowers/plans/hardening-ci-guardrail-truthfulness-implementation.md) | CI guardrail enforcement contract |

Live plans (each listed in the backlog's live plan registry):

| Plan | What it is |
|---|---|
| [Idle client-MCP lifetime v3](superpowers/plans/2026-10-26-idle-mcp-suspension-main-port_v3.md) | #427; A-derived lifetime owner and idle renewal on main |
| [Plan 11.7 v7: Zed resume](superpowers/plans/2026-07-29-plan-11-7-p11-feat-zed-resume-implementation_v7.md) | #240; durable ACP sessions, Zed resume and the offline #765 parameter-code checkpoint. The archived v6 plan retains the #304 checkpoint. |
| [Plan 11.23: client-MCP runtime composition](superpowers/plans/2026-08-18-plan-11-23-p11-fu-20-client-mcp-runtime-composition.md) | Client-supplied MCP servers at runtime |
| [Plan 11.24 v6: guided session-load probe](superpowers/plans/2026-08-18-plan-11-24-zed-guided-session-load-probe_v6.md) | Probe of Zed's `session/load` |
| [Plan 11.27 v12: Git test immunity and CI secret scan](superpowers/plans/2026-09-04-plan-11-27-git-test-immunity-and-production-secret-scan_v12.md) | Latest version; v2 to v10 are in `archive/` |
| [Plan 11.28: Parallel local test context](superpowers/plans/2026-10-02-plan-11-28-parallel-local-test-context-implementation.md) | Default-run attribution, application-folder isolation and parallel acceptance in separate worktrees |
| [P11-FU-6 v2: bounded early POST rejection](superpowers/plans/2026-09-05-p11-fu6-bounded-early-post-rejection_v2.md) | Gateway early-rejection correction |
| [Local-hook UTF-8 repair](superpowers/plans/2026-09-06-local-hook-utf8-repair.md) | Pre-commit hook decoding fix |
| [Evidence collector](superpowers/plans/evidence-handoff-evidence-collector-implementation.md) | Evidence-handoff collector |
| [Plan 12.22: Memory M7, probe and search](superpowers/plans/2026-12-25-plan-12-22-memory-m7-probe-and-search-implementation.md) | #940; a synthetic graph probe and a scored test of better everyday search, then delivery only if released; scheduled by ADR-053, scope by ADR-067 |

## Current designs

| Document | What it is |
|---|---|
| [Plan 12.x memory design (v4)](superpowers/specs/2026-10-22-plan12-memory-design_v4.md) | Whole-feature design for Plan 12.x memory: file policy, hybrid retrieval and project graph, automatic memory and continuity, recovery and key rotation, and durable cost accounting; scope frozen at discovery v12; v4 renumbers the first-slice plans; its automatic admission of user statements is superseded by ADR-044 (explicit user commands) |
| [Idle client-MCP lifetime design](superpowers/specs/2026-10-26-idle-mcp-suspension-main-port-design.md) | Self-contained #427 contract; [intake receipt](superpowers/reports/2026-10-26-idle-mcp-suspension-main-port-receipt.md) |
| [Ordering/lifecycle/signals and queue plan](superpowers/plans/2026-10-27-ordering-lifecycle-signals-queue-plan.md) | Approved two-batch contract; [initial filing receipt](superpowers/reports/2026-10-27-ordering-lifecycle-signals-queue-receipt.md); GitHub issues own work status |
| [Plan 12.2 Context Engine design (v3)](superpowers/specs/2026-10-01-plan-12-2-context-engine-design_v3.md) | Three history strategies, exact host facts, floor, registry and cost integration; v3 adds the CP4 measured adoption and D7 disposition |
| [Plan 12.2 ordinary compaction shipping contract](superpowers/specs/2026-10-18-plan-12-2-ordinary-compaction-shipping-contract.md) | Scoped successor for the shipping candidate: the ordinary composition, the shipped empirical exception, the shared numeric policy, approval migration and the closure gates; filed 2026-10-18; its acceptance and closure gate are tracked in #237 |
| [Plan 12.2 Task 1 contracts (v3)](superpowers/specs/2026-10-02-plan-12-2-task1-contracts_v3.md) | Engine data, summary format, registry/trust/capacity, host integration, D6; v3 adds the CP4 numeric adoption and the trusted test composition. The 2026-10-02 acceptance belongs to the archived first edition |
| [Plan 12.1 advisory-answer design](superpowers/specs/2026-09-29-plan-12-1-plan-chat-advisory-answer-design.md) | ACP Agent/Chat mode, prose-answer and history contract |
| [ACP runtime hardening audit design](superpowers/specs/2026-08-29-plan-11-26-acp-runtime-hardening-audit-design.md) | Governing audit for ACP runtime hardening |
| [Plan 11.28 parallel local test context design](superpowers/specs/2026-10-02-plan-11-28-parallel-local-test-context-design.md) | Selection boundary, native ownership, validated ancestry and proof-based child isolation |
| [A2A ledger design v2](superpowers/specs/evidence-handoff-a2a-ledger-design_v2.md) | Agent-to-agent ledger and channel |
| [A2A ledger remediation scoping](superpowers/specs/evidence-handoff-a2a-ledger-remediation-scoping.md) | Scope of the open ledger remediation slices |
| [Evidence collector design](superpowers/specs/evidence-handoff-evidence-collector-design.md) | Evidence-handoff collector |
| [Zed render-observation design](superpowers/specs/evidence-handoff-zed-render-observation-design.md) | Observing what Zed actually renders |

## Current reviews and references

| Document | What it is |
|---|---|
| [Public Python API reference](public-python-api.md) | Supported Python import paths, contracts and offline examples |
| [Ruff first-tranche disposition and verification](superpowers/reports/2026-10-30-ruff-first-tranche.md) | All 27 original C4/PERF/RET/ASYNC findings, src-only gate, exact-line contracts and provisional Windows evidence under issue #324 |
| [Ruff first-tranche source and evidence manifest](superpowers/reports/2026-10-30-ruff-first-tranche-manifest.yaml) | Original tested hashes, review-fix delta and retained evidence hashes for the bounded Ruff tranche |
| [Pyscn evaluation](superpowers/reports/2026-11-18-issue332-pyscn-evaluation.md) and [evidence manifest](superpowers/reports/2026-11-18-issue332-pyscn-evaluation-evidence.yaml) | Qualified eight-file clone, dead-code and complexity evaluation under issue #332 |
| [H4 historical replay test-contract repair](superpowers/reports/2026-10-30-h4-historical-replay-test-contract-repair.md) | #447: test-only migration to sealed replay, exact node mappings, retained drift guards and source-bound focused evidence |
| [Plan 11.7 v5 adoption record](superpowers/reviews/2026-11-16-plan-11-7-v5-adoption-record.md) | Historical provenance for the v5 adoption, v3 supersession and bounded E1–E2 delivery published through PR #476. Issue #240 owns current status and the next gate. |
| [Plan 12.2 offline delivery merge record](superpowers/reviews/2026-10-08-plan-12-2-offline-merge-record.md) | PR #276 merged as c509fc8 on 2026-10-08, with Package A (#216 marked merged); offline merge gate complete, not a full CP4 pass; three live obligations remain deferred |
| [Plan 12.2 CP4 offline delivery disposition](superpowers/reviews/2026-10-08-plan-12-2-cp4-offline-delivery-disposition.md) | Operator decision, 2026-10-08: offline delivery through 2068366 is complete; Luna qualification, the summary-quality receipt and real-editor Task 13 are deferred as UNRUN obligations; not a full CP4 pass |
| [Plan 12.2 CP4 offline review disposition](superpowers/reviews/2026-10-04-plan-12-2-cp4-offline-review-disposition.md) | Codex accepts the offline batch at cf9bb9d with declared scope; five rulings; full CP4 remains open |
| [Plan 11.25 producer-instrumentation correction](superpowers/reviews/2026-10-01-plan-11-25-effect-instrumentation-correction.md) | Checked historical steps do not establish current runner instrumentation; Plan 12 owns the repair |
| [A2A ledger independent audit](superpowers/reviews/evidence-handoff-a2a-ledger-independent-audit.md) | Findings the open ledger slices fix |
| [CI baseline report exceptions](superpowers/reviews/2026-09-06-baseline-report-exceptions.json) | Live exception set for the CI guardrail track |
| [Plan 9.96 logging-surface audit](superpowers/reviews/2026-07-15-plan-9-96-logging-surface-audit.json) | Historical, but stays here: Plan 11.7's custody tooling binds this exact path |
| [MCP security best practices](superpowers/reports/2026-08-05-mcp-gateway-security-best-practices-reference.md) | Reference for the open client-MCP items |

## Archives

- [Older design document versions](archive/)
- [Finished and superseded plans](superpowers/plans/archive/)
- [Superseded designs](superpowers/specs/archive/)
- [Past reviews and approvals](superpowers/reviews/archive/)
- [Past reports](superpowers/reports/archive/)
- [Past runbooks](runbooks/archive/)
- [Older publication sources](sources/archive/)

- [Plan 12.2 Package A delivery record](superpowers/reviews/2026-10-02-plan-12-2-package-a-delivery.md) — local commits, offline acceptance, residual and evidence custody.

[work-status-hosted]: https://vibhanshu-agarwal.github.io/optimus-cost-agent/work-status.html
