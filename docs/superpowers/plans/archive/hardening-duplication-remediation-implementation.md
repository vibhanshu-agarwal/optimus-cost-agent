# Duplication remediation implementation plan

**Status** Local review draft, 28 November 2026. **Planning owner** Codex. **Planning reviewer** Claude. **Register** [#323](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/323). **Source pin** `eca23530fe6d1b4f506358bd226dcf1ec75dbe1e`. The operator released one working day to draft this plan, map #336 and obtain read-only review, using the existing checkouts. The implementation owner, execution checkout, implementation release, publication, merges and closures are separate decisions. Implementation, GitHub writes and live E3 are held in this planning pass.

**Goal** Deliver verified, behavior-preserving remediation or a reviewed terminal disposition for each of the six remaining Task 13 candidates, then close #323 on the strength of all twelve candidate receipts.

**Architecture** Give genuinely shared behavior one owner at the lowest existing layer that can serve the current callers. Keep adapters at the call sites where types, diagnostics, formats, platform behavior, policy or historical custody differ. Record accepted intentional variation in the owning issue. Reuse earlier delivery when current source and retained evidence establish the same obligation.

**Tech stack** Python 3.14 or newer within the frozen repository environment, Git, Ruff, pytest and coverage.py with pytest-cov. The normal pre-commit profile and hosted Guardrails are the existing delivery gates.

**Governing sources** [Current masterplan order](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/superpowers/plans/hardening-runtime-quality-masterplan.md#L216), [Task 13 audit](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/reports/plan-11-26-duplication-audit.json), [design and test-strategy index](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/README.md), [ADR-016](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/decisions/ADR-016-checkpoint-review-cadence.md), [ADR-022](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/decisions/ADR-022-github-issues-as-the-work-register.md), and the [evidence policy](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/governance/evidence-and-local-artifact-policy.md). HLD v2.26, LLD v2.50 and Test Strategy v1.11 apply. The drafting pass checked their Gateway credential model, redaction and domain-policy boundaries, independent ACP test-driver requirement, and coverage policy.

## Requirements and constraints

- Cover the accepted Task 13 member set, retaining rank order. Confirm behavior and call sites against current main before editing a candidate. A definition, identical name or equal literal establishes a match to inspect. It does not establish a shared contract.
- Use [the #336 member map](issue336-current-path-map.md) as the reviewed first candidate inventory. Preserve Task 13 and the independently reproduced #330 baseline byte-for-byte. Map the other five candidate inventories from the same frozen JSON. Require the same independent, read-only acceptance of each candidate map before its edits. Batch map review into the preceding checkpoint where possible. The four implementation reviews below remain the only implementation checkpoints. Restrict a candidate's change to its mapped callers, their shared owner and necessary tests.
- Retain explicit production credential policy, registry direction, and provider ownership at the Optimus Gateway. Keep sanitization rule order, confidentiality, fail-closed policy and custody invariants. Resolve a changed observable behavior through a recorded operator decision in its owning issue before including it.
- The planning file is stored in ignored scratch. If separately authorized to file it, adopt `hardening-duplication-remediation-implementation.md`, the child-plan filename designated by the governing masterplan and its reviewed member map as durable repository-visible evidence. #323 and its existing children hold work state. Follow live-plan registry and index rules at filing. This draft reserves no new plan number or work item.
- Use TDD on released work. For an existing behavior, establish the characterization tests first, then use a fail-first assertion for the targeted improvement or defect and keep characterization parity. Include the actual current caller on each side. Fakes are limited to the unit tier. Named live and ACP protocol tiers retain the Test Strategy's real-dependency and independent `acpx` requirements.
- Retain ordinary Ruff and commit hooks. Each implementation checkpoint has focused tests plus one bound full suite with coverage and its validator before the applicable independent review. Respect the operator's checkpoint and cross-agent rules after the implementation owner is assigned. If Claude implements, apply the Fable-first and consolidated Codex cadence in AGENTS.md. No hook skip is assumed here.
- Bind evidence to source, platform, exact commands, selection, result and validity. Preserve failed runs, skips, unknowns and native/guard capability separately. Use one coverage writer per worktree and a distinct frozen environment per OS. Check Plan 11.28 and #239 before execution, preserving the recorded holds. Keep the three enforced 80% product floors and require no safety-module coverage regression. The checker reports evidence-handoff and all-source aggregate as informational. Record the aggregate separately against the 80% Python production-code standard in AGENTS.md.
- Plan changes retain the same six candidate lanes and ownership. A new independently schedulable finding needs a named owning issue and its own approval. Switches in scope or authority use the repository's versioned plan rules.

## Prerequisites

| Requirement | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
| --- | --- | --- | --- |
| Five earlier runtime tracks #317–#321 completed | yes | #232 / operator | — |
| Frozen Task 13 candidate rows, #330 reproducibility receipt and twelve live issue states | yes | #323 / Codex planning | — |
| Operator adoption of reviewed plan and map and implementation release | no | Operator | Merely unauthorized. Record the accepted file identities, scope and release. |
| Valid exact-base safety-coverage baseline per required platform and comparable producer configuration | unknown | Implementation owner / operator | Merely unauthorized to run a baseline today. At intake look for valid exact-base evidence. If missing, obtain one authorized full baseline per required platform before evaluating candidate coverage. |
| Implementation owner, reviewer cadence and execution checkout | unknown | Operator | Merely unauthorized. Confirm them at release before any code change. |
| Current source binding, overlap with other edits and whether the verified contract still exists for each candidate | unknown | Implementation owner | Genuinely hard if source semantics or ownership is unresolved. Run the read-only candidate intake before any dependent task. Fresh main was `eca2353` during planning. |
| Frozen Python/uv/test environment and Windows/WSL runner/guard capability in the chosen execution checkout | unknown | Operator / implementation owner | Merely unauthorized to provision or execute today. Preflight the exact environment and inspect mode, native status and run-record completeness before any measured gate. |
| Current Package A persistence-caller performance and applicability of #622 with required detection preserved | unknown | #339 implementation owner | Genuinely hard until a bounded offline measurement and evidence comparison establish the answer. Task 4 makes this its first step. |
| Offline unit fixtures and normal CI access for the scoped checks | unknown | Implementation owner / operator | Merely unauthorized to execute or publish. Confirm usable fixtures and a normal CI path at intake. |
| Real gateway/keyring/paid runs and Zed GUI or live E3 | no | Operator / #240 | Merely unauthorized. Outside these offline closure claims and explicitly held. Any later real-dependency claim requires its own release and proof. |

## Fixed scope and checkpoints

Keep the masterplan's twelve ranks. Carry six completed receipts forward. Each checkpoint is a review unit. Within it, each candidate has its own diff scope, tests, disposition and issue evidence. Pick the smallest reviewable PR grouping that preserves independent auditability. These groupings are a proposal, with no change to issue ownership.

| Checkpoint | Rank and issue | Historical member count | Scope |
| --- | --- | ---: | --- |
| 1 | 1 [#336](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/336) | 4 of 37 | FU-9 and FU-10 lookup and version only |
| 2 | 1 [#336](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/336) | 33 of 37 | Remaining evidence-runner helpers and versioned contract pins |
| 2 | 2 [#337](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/337) | 25 | Audit canonicalization, symbols, citations and visitor primitives |
| 3 | 3 [#338](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/338) | 15 | Credential fingerprints and launch-security constants |
| 3 | 4 [#339](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/339) | 13 | Security-text sanitization and validation, including Package A intake |
| 4 | 5 [#340](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/340) | 12 | Domain and HTTPS normalization and matching |
| 4 | 7 [#342](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/342) | 10 | Redaction cleanup, containment, hashing and counts |

**Completed carry-forward.** Rank 6 [#341](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/341#issuecomment-7133074956) via PR #572. Ranks 8 and 9 [#343](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/343#issuecomment-7132088789) via PR #571 and [#344](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/344#issuecomment-7113064360) via PR #561. Rank 10 [#345](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/345#issuecomment-7113061507) via PR #561. Ranks 11 and 12 [#346](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/346#issuecomment-7110790844) via PR #560 and [#347](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/347#issuecomment-7108084184) via PR #556. All five recorded merge commits are ancestors of the planning source pin. Keep their issue receipts, including exact scope and limitations.

**Baseline.** [#330](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/330#issuecomment-6606666395) verifies re-derivation of the pinned inventory and frozen 176-group artifact. The accepted Task 13 candidates govern scope. [#332](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/332#issuecomment-6974548342) declined pyscn for the evaluated second-opinion use. Preserve that evaluation and its scope. A new scanner run is outside this plan.

## Explicit Exceptions

| Work outside this plan | Owning record |
| --- | --- |
| Live Zed E3/E4, real resume qualification and associated evidence campaigns | [#240](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/240), Plan 11.7 v6. Release and live E3 remain held. |
| Unrelated ambient lookup inventory and remediation | [#232](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/232), verified D6 custody from #321 |
| Independent shutdown/Windows relay incidents and gateway queue timing observation | [#436](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/436) and [#678](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/678). No waiver or reproduction is included. |
| Parallel test activation, rollout and cleanup | [#239](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/239), Plan 11.28 |
| Ruff repository-wide formatting and its prerequisites | [#325](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/325), parked |
| New scanner adoption and broader evaluation decisions | [#316](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/316) and [#363](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/363) |
| FU-9 `resolve_optimus_agent` and redaction-runner `_ACP_TIMEOUT_SECONDS` | Outside #336’s accepted member set. Leave both definitions untouched by this child plan. Existing ownership is recorded in the [Plan 11 FU-9 archive](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/superpowers/plans/archive/2026-08-06-p11-fu-9-client-supplied-acp-mcp-servers-implementation.md#L571) and the [redaction-gate implementation archive](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/eca23530fe6d1b4f506358bd226dcf1ec75dbe1e/docs/superpowers/plans/archive/evidence-handoff-redaction-gate-implementation.md#L256). |
| Historical out-of-product clone scopes | Existing Task 13 affirmative exclusions under Evidence Collector and A2A Ledger ownership, plus the original Plan 11.26 production-risk boundary for test scaffolding |

## Review focus

- A missing or failing `acpx` lookup must produce the intended caller error and preserve independent-client requirements. Version timeouts and historical capture timeouts are different contracts. Task 1 owns these gates.
- A refactor can retain a verifier's return shape while changing hash inputs, ordered traversal or canonical output. Tasks 1 and 2 check bytes, identifiers and failure paths.
- Importing a tool helper into production or equating formats across HMAC/fingerprint families can change the trust boundary. Task 3 checks ownership, typed failure and secret-free diagnostics.
- Equivalent happy-path filters can differ on normalization, malformed input, or rule ordering. Tasks 4 and 5 pin both acceptance and refusal.
- Cleanup failures or staged-path edge cases can preserve happy-path artifacts while leaking resources or skewing counts. Task 7 uses synthetic data and real temporary filesystem units.

## Checkpoint 1 — Four #336 lookup and version members

### Task 1 — #336 runner contracts

**Files and interfaces.** The [37-row map](issue336-current-path-map.md) fixes the exact eleven current paths and their existing entry names. Start only with `tools/run_p11_fu_9_acpx_evidence.py` and `tools/run_p11_fu_10_acpx_error_code_evidence.py`, preserving `resolve_acpx() -> str` and `acpx_version(acpx: str) -> str`. Treat `tools/evidence_gather_support/acp.py` as an ownership check before choosing a shared helper. It exposes a different combined return and error contract. Prefer a small tools-layer implementation for the common mechanics with local translation where needed. Neither the exact helper path nor a compatibility-breaking API is approved by this draft.

- [ ] Read-only intake: rebind all 37 members and their actual use sites on the implementation base. Check import cycles, timeout/deadline scope, environment construction, evidence formats and preservation of archived producer/verifier independence. Mark each as a proposed share, prior verified delivery or intentional split.
- [ ] Extend the FU-9/FU-10 unit tests for PATH hit, missing client with exact caller errors, 30-second version lookup, stdout/stderr selection, nonzero and empty output, and timeout behavior. Retain existing 25.0 and 600.0 capture defaults, each runner’s own module-level replaceable functions and its public `AcpxNotFoundError` and `AcpxEvidenceError` classes. Check helper imports in the module and direct-script modes without running an evidence campaign. Prove the fail-first consolidation assertion and keep behavior tests passing.
- [ ] Implement only the first verified equivalent lookup/version slice. Run `uv run --frozen pytest tests/unit/tools/test_run_p11_fu_9_acpx_evidence.py tests/unit/tools/test_run_p11_fu_10_acpx_error_code_evidence.py` with repository selection. Record equivalent output and one common implementation under the approved owner.

**Checkpoint 1 acceptance.** Run the full coverage and comparison gate, then obtain the applicable independent checkpoint review. The proposed first operator release permits only the four FU-9/FU-10 members in findings 014 and 024, their minimal common implementation, and their regression tests. Each later checkpoint requires its own scoped operator release after the preceding checkpoint’s review and acceptance of the relevant member maps. Checkpoint 2 is the earliest release for the remaining 33 #336 members. The first release leaves #336 open.

## Checkpoint 2 — Remaining runner contracts and audit primitives

### #336 remaining scope

- [ ] Resolve the remaining rows in the same candidate before asking for #336 closure. Work by the map's Transcript, Child environment, Wrapper, Originals, Pins, Relay, Planning limits and Timeouts checks. Perform focused Windows and WSL verification for wrappers, executable lookup and process behavior as applicable. Record every row, including the intentional production 3 versus experiment 8 and distinct capture deadlines. Use synthetic or tracked fixtures for custody and relay.
- [ ] Retain source-bound evidence and exact unchanged historical pins. Close only after the approved checkpoint and actual-main acceptance. The first slice alone does not satisfy all 37.

### Task 2 — #337 audit primitives

**Files and interfaces.** Source members are the rank 2 row and its ten finding IDs in the Task 13 audit. Seed paths include `tools/plan1126_runtime_audit/{inventory,model,provenance,telemetry}.py`, the related characterization modules and `tools/run_plan1126_runtime_audit.py`. The current report and historical replay entry shapes remain compatible.

- [ ] Map all 25 members before editing. Separate canonicalization, symbol identity, citations and visitor traversal by invariants. Record where duplicate-looking functions bind to different evidence or ordering.
- [ ] Pin byte output for canonicalization/citations and node identity/traversal, including missing members, malformed structures and deterministic order. Use affected modules' existing tests and `tests/unit/tools/plan1126_runtime_audit/test_duplication.py`. Review selection for archival, offline and live-only cases.
- [ ] Consolidate only demonstrated equivalents in their appropriate tools-layer owner. Run the mapped unit files and the pinned-source #330 re-derivation guard through normal selection. Require byte-for-byte frozen artifacts and a negative mismatch control.
- [ ] Record each member's disposition and keep validated source/evidence in #337.

**Checkpoint 2 acceptance.** After both candidates' focused contracts pass, run the full gate with coverage validator and acquire the applicable independent implementation review. Review #336 separately within that checkpoint for per-runner semantics and #337 for exact evidence semantics. Any approved PR push or merge still follows its own operator release.

## Checkpoint 3 — Credential contracts and security text

### Task 3 — #338 credential contracts

**Files and interfaces.** Source members are the rank 3 row and seven finding IDs. Seed owners include `src/optimus/acp/launch_approvals.py`, `local_gateway_secrets.py`, the trusted/operator path files, MCP client trust/config, Gateway model contracts and `src/optimus_security/launch_manifest.py`. Prepare a per-caller match table for all 15 members. Source dependencies and test fixture interfaces are fixed before any change.

- [ ] Pin fingerprint domains, type/format, stable values, negative input and error-display behavior. Compare existing control paths, including #671's refusal protections. Use synthetic inputs through `tests/unit/security/test_launch_manifest.py`, `test_launch_manifest_base_url_fingerprint.py`, `tests/unit/mcp/test_client_trust.py` and the mapped ACP tests.
- [ ] Put only proved common behavior under the production security owner while preserving adapters and error handling. Run the focused Windows/WSL tests where credential/path/serialization behavior is platform-sensitive. Use unit fixtures without a real keyring.
- [ ] Record every member disposition, unaffected credential ownership and exact focused evidence for #338.

### Task 4 — #339 security text

**Files and interfaces.** Source members are the rank 4 row and seven finding IDs. Seed paths include `src/optimus_security/sanitization.py`, ACP and Gateway text/error rendering, guardrails, redaction models and source-pinned custody tools. Preserve the production persistence API and its policy parameters.

- [ ] Bind all 13 members and the Package A performance observation to the actual current conversation-persistence caller. Compare [#622's shipped behavior](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/622#issuecomment-7182460195) with that caller's exact effective policy before claiming custody. The old timing is a lead with an unestablished cause.
- [ ] After execution release, document a bounded offline measurement using synthetic benign input and a small fixed size series. Set the comparison, run budget and proposed pass bound before running it. Reuse representative current fixtures, keep original historical evidence separate, and attach detection/ordering checks to the same source pin. Disposition when prior delivery already covers the exact obligation requires reviewed evidence from the persistence caller.
- [ ] Pin redaction, rule order, token boundaries, counts and output compatibility through `tests/unit/security/test_sanitization.py`, `test_sanitization_properties.py` and the mapped persistence/caller tests. Consolidate only compatible primitives or propose a separately reviewed scoped remedy if the measured gate still fails.
- [ ] Record all 13 dispositions and the bounded Package A result. Keep an unresolved or unfounded performance claim out of the closure proof.

**Checkpoint 3 acceptance.** Run the full coverage/validity gate after focused parity. Review changed data flow and any proposed remaining uncertainty. Production behavior changes require a recorded decision and scoped release before #338 or #339 advances to shipment.

## Checkpoint 4 — Domain policy, redaction lifetime and roll-up

### Task 5 — #340 domain and HTTPS

**Files and interfaces.** Source members are the rank 5 row and five finding IDs. Seed paths are `src/optimus/net/https.py`, `src/optimus/evidence/domain_policy.py`, local infrastructure and Gateway config/policy/model/provider call sites. Separate normalization from policy authorization.

- [ ] Map all 12 members and their purpose. Use `tests/unit/net/test_https.py`, `tests/unit/evidence/test_domain_policy.py` and the mapped Gateway/config tests. Pin classification of accepted and rejected inputs, normalization and comparison rules, and caller-specific refusal. Cover both Windows and WSL for platform-sensitive paths.
- [ ] Consolidate only compatible functions and keep policy choices at their owners. Verify unchanged allowlist intersection and diagnostics with controlled, offline unit inputs. Record every member disposition with evidence.

### Task 7 — #342 redaction lifetime

**Files and interfaces.** Source members are the rank 7 row and four finding IDs, after completed #341. Seed paths include `src/evidence_handoff/redaction/{gate,images,ingress,models,quarantine,structured,text}.py` and `tools/run_redaction_gate_live_evidence.py`. Preserve each caller's cleanup and staging ownership.

- [ ] Map all ten members. Pin resource lifecycle through forced failure in test-owned temp paths, containment and symlink behavior under capabilities, stable hashes and deterministic count aggregation. Use mapped unit tests, including the image, structured/text, and redaction-gate runner unit files. Exercise actual Windows and WSL filesystem behavior when applicable.
- [ ] Consolidate only equivalent ownership paths. Preserve no-overwrite and failure cleanup behavior, hashes and field/count results at each caller. Do not require live E3, live services or user data for these unit claims.
- [ ] Record exact source/test dispositions and platform qualifications for #342. Close only after shipment and actual-main CI.

### Parent closeout

- [ ] Run the Checkpoint 4 full coverage validator and independent review. Verify completed candidates' source and closure receipts without reopening work that still meets its accepted scope. Audit current documentation, masterplan, roadmap, issue pointers and status claims during pre-merge review.
- [ ] With separate authority, publish and merge the approved artifacts. Re-verify actual merged commit/tree, required CI, canonical coverage context and affected redistributable evidence. Resolve main drift deliberately and label source/platform accurately.
- [ ] With separate closeout authority, publish per-member dispositions and close each shipped candidate in accepted order. Each must reference its reviewed PR, verified actual-main CI, tests and terminal dispositions. An unresolved in-scope candidate or unowned follow-up keeps the parent open.
- [ ] Read GitHub back. Close #323 only once all twelve candidate records have verified terminal dispositions and the independently reviewed child plan has satisfied its checkpoints. Verify the tracker projection after the GitHub readback. Keep live E3 held.

## Verification recipe for authorized execution

Before each run record absolute checkout, branch, HEAD/tree, status, exact command, interpreter, OS, frozen lock/configuration and environment. Repeat HEAD/status afterward. Use a fresh evidence directory, preserve original stdout/stderr and hashes, and archive records before they can be pruned. A Windows capability skip or WSL unsupported guard stays explicit.

- Focused Windows and WSL commands use `uv run --frozen pytest <the mapped paths>` with the repository's root conftest and default selection. Fill the exact nodes and expected results at the candidate intake gate. Run `uv run --frozen ruff check .` before any authorized commit. Use supported active test selection and keep manual/live tiers separate.
- From a clean exact acceptance checkout, run `uv run --frozen python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json <run-dir>/gate.json --coverage-json <run-dir>/coverage.json`, then `uv run --frozen python -m tools.testing.coverage_products validate --coverage-json <run-dir>/coverage.json --gate-report <run-dir>/gate.json --run-record <verified-full-session-run.json>` on the producing host. Separately prove exactly one eligible full-default session bound to the measured source. Retain all run IDs, guard/native context, failures, skips and validator result.
- The coverage baseline is the clean exact main commit recorded at the release of the checkpoint, `eca2353` only if it is still the accepted base. For each required platform, bind baseline and candidate coverage JSON, gate report, run record and actual producer offset. Reuse retained base evidence only if it validates and meets same-platform, selection and configuration comparability. Otherwise obtain one authorized base receipt. Run `uv run --frozen python -m tools.testing.coverage_products compare --base <base>/coverage.json --base-report <base>/gate.json --base-run-record <base>/run.json --base-producer-utc-offset <base-offset> --candidate <run-dir>/coverage.json --candidate-report <run-dir>/gate.json --candidate-run-record <run-dir>/run.json --candidate-producer-utc-offset <candidate-offset>`. Require the three enforced 80% floors (the optimus and context_engine groups and the optimus_model_policy package) and no safety-module statement or branch regression. Report evidence_handoff and all-source aggregate as the checker’s informational rows. Separately demonstrate the 80% aggregate Python production-code standard from AGENTS.md using the bound coverage evidence, or record any discrepancy for operator disposition before sign-off. This plan adds no automated floor. A missing or incomparable baseline, invalid receipt or detected regression keeps that gate open.
- Only source-pinned evidence with valid records can satisfy a check. A green focused unit run establishes its named unit contract. ACP/live claims require the independently authored driver and appropriate real tier under separately authorized scope.

## Planning handoff

This workday is bounded to the local child-plan draft, the exact #336 map and the technical review of those bytes. Leave all implementation steps unchecked. The next operator decision is adoption of the reviewed scope, the implementation owner/reviewer and checkout choice, and release of #336's first slice. The broader estimate is set after the source/current behavior intake and agreed by the assigned agents under the issue-label rules.

