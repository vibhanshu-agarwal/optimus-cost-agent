# Plan 12.16: Memory M6, learning: strength decay, consolidation and the episode archive

## Operator summary

M6 records verified outcomes, consolidates duplicate optional lessons and suggests which lessons to withdraw. Strength ranking ships dormant and is expected to act rarely under current admission rules. `/memory episodes` browses plaintext task history and provides a separate episode purge.

**Non-goals.** Admission changes stay with #736. Archive encryption and rotation stay with #491. M6 adds no inference call, execution authority, automatic retention deletion or Postgres dependency to ordinary retrieval.

```mermaid
flowchart LR
    A[Host settles work] -->|records verified outcomes| R[Redis memory]
    A -->|submits duplicate candidates| G[Memory Gate]
    G -->|supersedes duplicates| R
    A -->|submits checked checkpoint facts| P[Gateway and Postgres]
    P -->|serves and purges task history| U["/memory episodes"]
```

| Decision | Disposition |
|---|---|
| Schedule record | **Decided** by the operator in Claude’s chat on 2026-11-30. “New ADR-050 (Recommended)”. A plan-only note and editing frozen ADR-031 were rejected. |
| Number | **Decided**, same source. “Yes, 12.16 (Recommended)”. |
| Archive timing | **Decided**, same source. “Archive in M6, plaintext (Recommended)”. Waiting for M3 part 3 and using temporary pointers and digests were rejected. |
| Admission scope | **Decided**, same source. “Lean M6, file the rule (Recommended)”. #736 owns any relaxation. Relaxing admission in M6 or scheduling a relaxation slice first were rejected. |
| Summary | **Decided**, same source. “Host-written summary (Recommended)”. Checkpoint facts alone and model-written summaries were rejected. |
| Episode deletion | **Decided**, same source. “No item references (Recommended)”. This refines the archive option. The task-history copy has its own purge. `/forget`, item purge and the Plan 12.11 journal have no episode work. Keeping item references or deferring the archive was rejected. |
| Remaining schedule and mechanisms | Recommend leaving M3 part 3’s position after M6 open. Later scheduling extends plaintext exposure. Approve the dormant selector, Gate supersession and SQL purge contract below. |
| Review disposition | Apply the accepted review-5 changes under Claude’s existing memory trust-boundary ruling. |

## Goal and authority

File: `docs/superpowers/plans/2026-11-30-plan-12-16-memory-learning-implementation.md`

**Draft revision 6.** Source inspected at main 97fd0f2. `HEAD` and `origin/main` matched in the clean `agent/claude/m6-plan` worktree. Git warned that the user ignore file was inaccessible. Tests and services were unrun during authoring. The preceding plan hash is `4bfa169aa9f31d0780227c03c97377b6bd464b1f9130ba2f89f747393bf11894`. Retain the reviewed ADR with SHA-256 `150e6244a678b389bf622de4ed983a3381e7c0af35dd9a5428f12db0985c9733`.

Codex authors and reviews. Claude Opus implements and owns the operator thread. Fable 5.2 reviews the drafts before Claude.

The governing inputs are [spec v4](../specs/2026-10-22-plan12-memory-design_v4.md), SHA-256 `708e0e7831f6d4c56b5f6442cd37c4e02eecffd2659db04f3e6a6b1c54506ff9`, and [Plan 12.5 v3](archive/2026-10-22-plan-12-5-memory-evaluation-implementation_v3.md), SHA-256 `c63bdbf26678be9d5d19f13d1270cf31b8e14427cd0308cff1ffa601d163a468`. Discovery v12, SHA-256 `33670c6b84aceccd629437c14f03609ba4293d70cde95b242dd93a2b0ad4fb14`, supplies the §7 dependencies, component 8, B1 and the retention and ranking rules. The delivered M3 and evaluation paths satisfy the design prerequisites. Plan 12.15 succeeded the incomplete Plan 12.14 budget work. M2’s residuals do not gate M6.

## Scope and Explicit Exceptions

M6 owns outcome evidence, dormant ranking, duplicate supersession, prune suggestions and task-history archive operations.

| Explicit exception | Custody |
|---|---|
| Admission changes or wider learning qualification | #736. Preserve both admission rules. |
| Dependency intelligence, project questions and resolved references | M5a, M7 and M5b under #235. M5a gates M7’s dependency integration. |
| Archive encryption and rotation, native keystores, encrypted restore, outstanding K5 and second-model continuity | #491, M3 part 3. |
| Retrieval subagent, semantic-cache serving, plan caching and reranking | Deferred and Gated entries under #235. M4 remains removed. |
| M2 residuals and existing architecture-document refresh | #235 and #733 respectively. |
| Savings presentation and whole-agent sign-off | #248 delivered the report. Its M6 feed is moot because there is no new call. #463 owns B2, B3 and OC-4. #465 closed as completed. Archived Plan 9.6 owns working-agent sign-off. |

## Design contracts

### Credit and strength

- **exists** ACP checks citations in the planning response, approves its artifact, and settles a separate execution result. Completion text can contain only tool summaries. `src/optimus/acp/spec.py:2492–2494`, `:2616–2666`, `:3444–3452`, `:4268–4275`.
- **new** On `AcpPromptTurn`, retain valid citations to the actual served set from the exact hashed artifact awaiting approval. Bind them to run ID, plan hash and the accepted approval ID. Discard them on replacement, rejection, halt or mismatch. Intermediate replies and completion copy supply no citations for learning.
- **new** Bind each approved `TEST` to `(run_id, plan_hash, approval_id, directive_ordinal)`. The runner carries the complete expected set. `AgentToolbox.run_tests` supplies the typed exit verdict. A reusable check identity hashes the exact parsed pytest arguments, registered project and canonical relative test scope with a host key. Match branch where scoped. Exit 0 passes and exit 1 is an observed failure. Launch failure, cancellation, uncertain exit, pytest usage or internal error, and no-tests give neither credit nor prune evidence. No raw command or output enters the record. `src/optimus/agent/runner.py:1326–1366`, `:1816–1866`; `src/optimus/agent/tools.py:194–210`.
- **new** Stamp a validation link at normal Gate admission only when admitted evidence identifies a passing approved check. At committed Agent settlement, join that link to the exact served and approved cited item and matching finished execution. Credit once per item and run if every selected test passed. Prune evidence requires a matched failure and eligible terminal verdicts for all expected checks. Recheck the current item event, scope and active state at write. Credit uses settlement time. Free-form correction and causal benefit are unobservable. Forget and purge end eligibility.
- **exists** Agent extraction is project-scoped. A live user item blocks it, with an independent Gate recheck. Committed history, a captured context checkpoint, documents, external or unreported context can also make the work ineligible. Even a first turn can be tainted. ACP’s evidence classifier has no command producer or typed pass verdict. Approved `TEST` is the reachable check. `spec.py:3392–3408`; `src/optimus/context/assembly.py:866–877`; `src/optimus/context/memory_extraction.py:187–198`, `:750–752`, `:840–847`, `:943–962`; `src/context_engine/memory_gate.py:93–96`.

**Worked credit trace**

1. A fresh untainted session without live user memory passes an approved test. The existing extractor and Gate confirm a lesson backed by that test.
2. A later turn receives that exact version. Its approved plan cites it and asks for the same check. ACP joins the saved citation and typed execution at commit. This turn can earn credit without admitting a lesson.
3. The worker submits `record_outcome` and Redis confirms it. In a four-way case, the credited item earns credit while it fits, before a fourth independently admitted item competes. Both arms receive the same history.

- **new** `record_outcome` writes a bounded per-project Redis hash under the lease and exact item event fence. Capture UTC settlement time once. Keep the latest eligible verdict by maximum `(settled_at_ms, run_id)`. Independently retain the newest 16 distinct successful runs by that order. An older success can enter the retained window without changing the latest verdict. Replay and success below the full cutoff leave state intact. Clear evidence when the event retires. Restore starts neutral.
- **new** Confirm writes with same-connection `WAITAOF`. For reads, capture candidate hash fields and current item events in one watched writer transaction with a sync marker. Return the captured values only after same-connection `WAITAOF`. Lost connection, mismatched event or incomplete proof gives baseline ordering. The stream watermark alone does not prove the hash. Dormant prompt selection skips this read. `/memory` uses it for suggestions. `src/optimus_gateway/memory_store.py:887–919`, `:938–989`.
- **new** At one injected UTC time, give each success 256 integer points and halve it for each complete 90 days. Clamp negative age to zero. Sum and use baseline ties. Reorder optional agent-derived items only within a kind. Preserve protected, pinned and imported slots, applicable constraints, eligibility and explicit lookup. Use the existing three-slot limit. The baseline is kind, ID and version (`src/optimus/context/memory_serving.py:33–34`, `:88–95`). Plan 12.14’s D2 ranked code files.
- **new** Record outcomes while dormant. `memory_store_config._parse` accepts the exact v1 schema as false and v2 with the added boolean `strength_ranking_enabled`. Bind the configuration literal through host approval, Gateway startup and authenticated identity. Use the verified Gateway capability as the selector input. Reject mismatched attachment. Legacy capability permits baseline only. Default false. Activation needs separate approval. `/why` shows the actual historical choice. `src/optimus_security/memory_store_config.py:83–118`; `src/optimus/acp/launch_gate.py:874–887`; `src/optimus_gateway/__main__.py:226–247`, `:263–276`.

### Consolidation and pruning

- **exists** Candidate IDs depend on the checked statement and run-issued references. Independent runs can admit duplicate text under distinct IDs. Identical replay normally reuses the ID. `memory_extraction.py:541–568`, `:949–962`; `memory_gate.py:56–58`.
- **new** After confirmed admission, the worker checks its duplicate group. Require equal sanitized statements, kind, scope, validity, anchors and branch and file conditions. Only independently admitted run evidence may differ. The Gate’s `supersede_duplicate` event retires the higher ID and points to the keeper’s exact version. The Gateway verifies both active versions, equivalence and absence of live user items under one append fence. Refuse on uncertainty. Keep the loser’s history and the keeper’s own outcomes.
- **new** A later matching failed check suggests `/forget <id>@<version>` with its observed verdict. A matching pass clears it. Age, usage, citations alone and unknown evidence cannot trigger it. Existing `/forget` withdraws the exact item without deleting it. The user can write a separate `/remember` statement. Consolidation never revives a withdrawn ID or displaces a user correction. A statement-wide veto would change admission and belongs with #736. This preserves ADR-044 and rejects discovery O16 and O21.
- **new** Use the existing post-task worker and Gate. `memory.extract_agent` already derives lessons. Consolidation spends no additional call and preserves the existing user, agent and compaction slots and accounting. ADR-025 governs model configuration.

**Worked supersession trace**

1. Two eligible fresh sessions independently admit the same checked lesson with different run references.
2. The second worker submits the paired Gateway append through the Gate. The write fence checks both versions, equivalence and the user-item precondition.
3. The higher ID retires, with its history intact. Its credit does not transfer. Concurrent forget or a user correction invalidates the decision. Replay cannot retire a different item.

### Archive facts, authority and scope

- **exists** `ContinuationCheckpoint` has host facts and pointers. The worker samples branch and HEAD today. Redis retains checkpoints and returns at most 20 per query. `src/optimus/context/memory_continuity.py:40`, `:80–83`, `:110–163`; `memory_store.py:353–388`, `:1056–1061`.
- **new** Capture branch and HEAD at the ACP settlement handoff. The worker obtains the subject of that exact commit. Guarded WRITE and EDIT supply successful relative paths. The approved runner supplies typed test results and labels from validated repository-relative pytest targets, with a directive ordinal when a label cannot safely be shown. Use these producers rather than tool-card prose. An unstable commit capture omits the subject.
- **new** Screen the raw and rendered branch, displayed paths, test labels, commit subject and any other text-bearing checkpoint fields before archive persistence. Use `FilePolicy` for paths, the existing sanitizer, injection scanner and B1 overlap check, and reject memory ID and citation forms. Use bounded `AttachedTurn.memory_sources()` and execution inputs in RAM. Also reject a normalized verbatim match to a known served statement, including a short statement below the eight-token overlap threshold. Missing scan input or unsafe summary text omits the affected field. An unsafe or uncheckable checkpoint field declines the archive row while the ordinary checkpoint settles. This provides host-fact provenance and named screening checks. It cannot detect every brief, paraphrased or unavailable source passage. No memory item field, prompt, raw source or raw tool output is sent. `assembly.py:808–826`; `memory_extraction.py:443–467`; `memory_continuity.py:269–272`; spec v4 lines 47 and 61.
- **new** Use the existing memory trust boundary for writes, browse and purge. The HTTP handler authenticates the shared Gateway bearer, and the service validates and dispatches the body. The trusted host resolves the current registration, supplies the outer project and obtains the user’s one-shot purge confirmation. The Gateway rejects requests without a valid bearer and checks closed shapes, key and cursor scope, row digest and ledger instance against the supplied project. There is no additional request signature. A bearer holder is inside the existing host trust boundary and can name a project. Stronger Gateway authority is a cross-cutting candidate follow-up for all memory routes, out of scope and unfiled here. `src/optimus_gateway/server.py:328–350`; `memory_store.py:1516–1543`; `src/optimus/context/authored_memory.py:45–58`; `spec.py:1500–1519`; `src/optimus/acp/memory_commands.py:596–625`.
- **new** Send checked summary fields as an optional checkpoint envelope on that path. The Gateway validates structure, length, lexical safety and the absence of item references. It queues SQL only after confirming the Redis checkpoint, preserving the ordinary checkpoint on archive refusal. Use `(project_id, session, sequence)` as the unique episode key and a stable opaque episode ID scoped to the project. A same-byte replay is idempotent. Different bytes for a live key are refused. Keep summary bytes out of Redis. Use a bounded SQL lane apart from ordinary serving. No backfill.
- **new** Browse and purge use the original project registration. Linked worktrees share it. A fork or fresh registration sees its own rows. Same-ID restore preserves access. Mapped restore leaves SQL rows and access with the source registration, as the archive help explains. Recover the original identity through existing authenticated registry recovery where available. Otherwise the local database operator can erase the old scope with Task 4’s procedure. `src/optimus/context/project_registry.py:66–104`, `:153–161`; `src/optimus/context/memory_recovery.py:797–819`, `:917–937`.
- **new** `/memory` labels the archive plaintext. Add a bounded archive-status read that samples the Redis stream head and returns up to 20 checkpoint keys with proof that the confirmed fold covered that head. If reconciliation fails or the proof is stale or missing, coverage is `unknown`. Compare those keys with SQL keys for the supplied project, counting purge markers as accounted for. Missing keys in a verified comparison mean recent coverage is partial. When a response also claims “healthy empty”, check for missing keys and visible rows in the same SQL snapshot. Only a successful first page with neither supports that claim for the verified window. Older coverage, unconfirmed checkpoints and failed comparisons remain unknown. This detects a checkpoint lost between Redis confirmation and SQL enqueue. Ordinary retrieval and the welcome-back brief use no Postgres. `memory_store.py:786–790`, `:970–1002`, `:1056–1061`.

Example: `ep-0184 · main at 97fd0f2 · completed · touched src/example.py · 2 approved tests passed · commit: Validate archive pages`.

### SQL publication and direct episode purge

- **new** The Gateway page handler owns a bounded, read-write `REPEATABLE READ` transaction from query through the actual HTTP send. Select live rows `FOR SHARE` and build the page and project-and-ledger-bound cursor from that snapshot. Keep locks until the full bounded response is written or the send fails. They conflict with the purge update. The handler closes the transaction, connection and archive slot on every exit. Lock or snapshot failure before sending yields a bounded refusal. A failure after sending starts closes the connection and records an interrupted reply without a second response. An already published page cannot be recalled. Ordinary `MemoryStoreService.handle` returns a body before send, so implement this lifetime in the handler. `server.py:348–352`, `:425–450`.
- **new** Use one row with mutually exclusive live and purged shapes and a non-partial unique episode key. Insert-on-conflict never replaces an existing row. Purge locks the live row and atomically clears the checkpoint and summary, retaining only the key and minimal purge receipt. Two Gateways contend on the same row and key. A delayed insert or checkpoint replay sees the marker and cannot revive the payload.
- **new** `/memory episodes purge <episode-id>` binds the host confirmation to project, episode key, live row digest, ledger instance and action ID. Recheck the bound fields in SQL under the row lock. Require a logged table, local PostgreSQL fsync and `SET LOCAL synchronous_commit = 'local'` in the purge transaction. Report managed deletion only after commit. The same action can reconcile a lost reply against the marker. A later request in that scope can report already purged. Wrong database, changed row, uncertain commit and timeout retain distinct refusal or pending results.
- **new** Retain episodes until explicit purge. Item deletion does no SQL work. Recovery, backup, export and import omit episodes and outcome history. Accounting restores exclude archive tables. An unsupported SQL snapshot restore can revive old rows even with the same ledger ID. Managed deletion removes live payloads. Dead tuples, write-ahead logs and external copies can retain plaintext.

### Migration and M15

- **new** Add `migrations/optimus_usage/003_memory_episodes.sql` and its digest to `_PINNED`. Archive first use and ingest share `UsageStore.migrate()` and one bounded database-scoped transaction advisory lock, acquired before inventory creation or inspection. Connection and lock failures retain transient unavailability. Map DDL denial and schema conflict to stable readiness errors. Roll back and preserve the outbox and cursor until repaired. Reports require all pins. No database configuration gives archive unavailable. Redis progresses during SQL failure. `src/optimus_gateway/usage_store.py:39–50`, `:125–165`, `:201–209`; `src/optimus_gateway/usage_capture.py:237–247`.
- **exists** M15 is unserved `archived:overflow` history in Redis (`memory_store.py:423–437`, Plan 12.5 v3 line 99). Keep it beside the episode archive. Absorbing it would make a different record type depend on SQL.

## Prerequisites

| Prerequisite | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|
| Delivered M3, evaluation contract and M0b ledger | yes | Claude | Their existing paths underpin M6. |
| Credit, supersession and episode operations | no | Claude | genuinely absent. Tasks 1–4 build them. |
| Current source and document fit, reviewers, frozen tools, offline inputs, comparable base coverage, isolated stores, role and grants, credentials and client setup | unknown | Claude verifies. The operator owns machine state. | genuinely hard until Task 0 establishes feasibility. Task 3 verifies actual grants after rehearsal and separate release. |
| Hash acceptance, issue and filing | no | Operator | merely unauthorized. Task 0 records approval. |
| Paid provider work | no | Operator | merely unauthorized. Required evidence is zero-paid. |

M3 part 3 owns later archive custody and does not gate M6.

## Files and inventories

Use the host ACP and agent runner, `memory_extraction.py`, `memory_serving.py`, `memory_continuity.py`, `authored_memory.py` and `context_why.py`. Add `src/optimus/context/memory_learning.py` and `src/optimus_gateway/memory_episode_archive.py`. Wire the Gateway server, store, startup and usage store. Keep engine code independent of host and persistence packages.

Register `record_outcome` and the episode operations in the store validator and dispatch lists. Update `ACTIONS`, `APPEND_ACTIONS`, fold, export and restore for `supersede_duplicate`; the memory-store configuration parser for the ranker flag; and the `memory_commands.py` catalogue advertised by `spec.py`. Add the `requires_plan12_m6_stores` marker to default exclusions, run-context and child-launch inventory. Add migration 003 to `verify_migrations` through `_PINNED`.

## Tasks

Use test-driven development, ordinary hooks and focused local commits. Record the failing test before implementation and the passing command before checking off work. Keep sanitized evidence under `reports/plan12-memory-m6/`.

### Task 0 — Intake, seal and filing

- [ ] Verify the worktree, branch, clean tree, exact source and input hashes, governing HLD, LLD and Test Strategy. Record frozen tools, offline inputs, compatible actual-base Linux coverage, configured role and expected DDL grants, and isolated topology in `prerequisites.json`. Obtain separate approval before any keyring write outside an isolated test service. Preserve [#239](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/239)’s activation, folding and cleanup holds.
- [ ] Trace normal ACP credit and verify four-way fixture reachability before sealing. Codex authors and holds the gold before the ranker exists. Claude receives input bytes, schema and public controls. The operator approves the fixed cases and checks. Produce `evaluation-contract.json`. Use no tuning split.
- [ ] After the operator approves both exact hashes and plan decisions, create the authorized `kind:plan` child of #235. Under the 2026-11-23 filing decision, merge the approved docs-only PR with one issue-only registry pointer, links in `docs/README.md` and the ADR-050 index row. The row records the new order, plaintext task archive without item references and `Accepted-with-open-items`, effective on the filing merge. Add `Its delivery-order sentence is superseded by [ADR-050](ADR-050-memory-m6-before-m5a-m7-and-m3-part-3.md).` to ADR-031’s index summary. Preserve spec v4’s bytes. Run `uv run --no-sync pytest --no-cov tests/unit/docs -q`, the staged scan and the Task 6 PR check.

### Task 1 — Credit, outcome durability and launch binding

- [ ] Test the worked credit trace with citations only in the planning artifact. Check rejection, replacement, stale citation, unrelated or incomplete check, valid pass and failure, ineligible pytest exits, cancellation, replay and retired versions. Implement the ACP join and typed facts.
- [ ] Test both delivery orders, older success after a newer failure, replay after rollover, decay and ties, unconfirmed hash and reconnect. Verify old config bytes, bad booleans, changed launch digest and mismatched Gateway attachment.
- [ ] Run `uv run --no-sync pytest --no-cov tests/unit/context tests/unit/context_engine tests/unit/acp tests/unit/agent tests/unit/optimus_gateway -q`. Produce `outcomes.json`.

### Task 2 — Supersession and prune suggestions

- [ ] Run the supersession trace and reject stale versions, changed conditions, unresolved lineage, tainted work and a concurrently saved user item. Verify history, keeper-only outcomes, replay, projection, export and restore.
- [ ] Verify matched failure, later pass, version-bound forget, independent remember and unchanged model-call slots. Run `uv run --no-sync pytest --no-cov tests/unit/context_engine tests/unit/context tests/unit/acp tests/unit/optimus_gateway tests/unit/usage -q`. Produce `consolidation-and-pruning.json`. Hold CP1.

### Task 3 — Checked episodes, coverage and migration

- [ ] Test moved HEAD, a secret-shaped branch, refused paths and labels, missing scan material, copied source and a short served-memory canary. An unsafe checkpoint still settles in Redis and produces no episode. Test malformed direct bodies, unconfirmed checkpoint, same-byte and conflicting replay, later turns with history, no database and pagination beyond 20.
- [ ] Test bounded status with matched live and purged keys, missing keys, stale or unproved frontier and SQL unavailability. Require the bounded checkpoint read to prove fold coverage of the sampled head, and use one SQL snapshot for matched keys and the empty-page claim. Interrupt after confirmed Redis checkpoint and before SQL enqueue. After restart require recent partial coverage for the missing key, with no invented backfill or healthy-empty claim.
- [ ] Before provisioning containers, rehearse `tools/plan12_memory/m6_evaluate.py` on the real sealed inputs. Stub only container, index and retrieval boundaries. Exercise the actual producer and read-back parser with public controls. Keep held-out labels with Codex and suppress held-out arm output. Fuzz identity, membership, types, order, ties and serialized values. Verify canonical sorted-key bytes and produce `driver-rehearsal.json`.
- [ ] Obtain a separate release for each container. Verify actual Postgres role and grants before applying 003. Race archive-first and ingest against real 002, including archive-only startup. Test DDL refusal, schema conflict, unchanged outbox cursor, report unavailability and Redis progress. Update pinned migration assertions and run the real M15 regression.
- [ ] Run `uv run --no-sync pytest --no-cov tests/unit/optimus_gateway tests/unit/context tests/unit/acp tests/unit/usage -q` and `uv run --no-sync pytest --no-cov -m requires_plan12_m6_stores tests/integration/memory/test_learning_m6.py -q`. Produce `archive-boundary.json`.

### Task 4 — Real send, purge and orphan custody

- [ ] Use two Gateway processes. Pause a delayed insert or checkpoint replay before the unique-key decision. Purge from the other process. Verify the marker and no live payload in both lock orders. Test commit or reply loss, stale digest, wrong ledger and a newly attached client reconciling the result. At the Gateway, reject unauthenticated requests and keys or cursors that do not match the supplied project. Show that SQL reads and deletes stay within that project. Exercise host denial or expiry of confirmation through ACP.
- [ ] Pause at the actual HTTP send boundary with locks held. Prove page-first and purge-first ordering and cleanup on a failed send. Distinguish an interrupted body from a refusal before send. Verify release of all locks and slots. Use a role defaulting to asynchronous commit, record the effective purge setting and local fsync, and verify the marker and absence of payload after isolated database crash and restart.
- [ ] Through ACP, prove that a caller cannot select another registration for browse or purge. Verify linked worktrees, fork, fresh registration, same-ID restore, mapped restore and independent item purge. Check copy omissions and existing sealed recovery generations. Preserve old item journal behavior.
- [ ] Add `docs/runbooks/memory-episode-archive.md` and index it in `docs/README.md` in the same implementation change. Provide metadata-only project and row-count inventory. For an orphan, require separate approval of the exact ledger instance and project, drain or stop archive writers and their queues under authority, and use one synchronous local transaction to replace the scope’s live payloads with markers. Record the effective setting and verify zero live rows, surviving markers and an untouched sibling after restart. Keep archive tables out of accounting restores. Add no general ACP scope-delete command.
- [ ] Rerun Task 3’s store cohort and class sweep. Produce `episode-purge-and-scope.json`. Hold CP2.

### Task 5 — Reversions, clients and CP3

- [ ] Run `uv run --no-sync pytest --no-cov tests/unit/tools/test_plan12_memory_m6.py tests/unit/guardrails tests/unit/docs -q` and the affected classes, including `tests/unit/context_engine` for prompt changes. Verify the Task 4 runbook index entry. Check the Zed applicability closure, Plan 9.96 logging manifest, Gateway inventories, tracked-file scanner reasons, #334 exception sites, `_INDEX_LISTINGS`, `run_context_child_sites.json`, `_REVIEWED_CHEAP_LAUNCHERS` and profile serial and platform rules. Produce `inventory.json`.
- [ ] In isolated copies, revert the approval join, confirmed hash barrier, paired supersession, host screening, SQL scope predicate, purge replay fence and send-lock lifetime individually. Show the named protection fails. For the SQL predicate, test the boundary of the supplied project. Restore exact bytes and produce `revert-checks.json`.
- [ ] Obtain separate releases for each Zed session and the protocol client. Use independent real `acpx` for protocol and real Zed for changed copy. Check catalogue, dormant strength, historical `/why`, prune, archive status, browse and purge with residue wording. Follow Plan 12.15’s dedicated Gateway port, first-prompt gate, workspace and model binding, `Zed.exe -n <folder>` and **+** procedure. Prove zero provider sends with controlled upstream behavior. Produce `acpx.json` and `zed-ui.json`. Close CP3 before final merge, fresh opening or full suite.

### Task 6 — Qualify the merged candidate and deliver

- [ ] Audit current-state docs and issues. Fetch and merge `origin/main`. Verify the parent and clean source and configuration closure. Resolve drift from CP3 before opening. On that merged code head, run `uv run --no-sync python -m tools.plan12_memory.m6_evaluate --phase qualification --contract <sealed-contract> --output <fresh-output>` once. Produce `qualification.json` and verify source binding before committing evidence. A tested-source change voids qualification.
- [ ] Run the single final Windows full suite from PowerShell on that same code head.

```powershell
uv run --no-sync ruff check .
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json tmp/coverage/product-coverage-report.json --coverage-json tmp/coverage/coverage.json
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json tmp/coverage/coverage.json --gate-report tmp/coverage/product-coverage-report.json
```

- [ ] Require the validated informational aggregate row to pass at 80% under repository precision and all enforced floors to pass. Use `tools.testing.coverage_products compare` on compatible actual-base and candidate Linux CI JSON, reports, run records and producer UTC offsets for safety-critical modules. Keep the Windows receipt separate. Missing hard evidence is `INCONCLUSIVE` and blocks acceptance. A load-sensitive replacement requires a Codex ruling and operator disposition. Retain the first failure.
- [ ] Go directly to authorized push and PR after local gates. Verify Linux PR CI at its tested SHA and audit freshness again before authorized merge. Record actual-merge CI separately in `final-gates.json`. Run Ruff before commit, push and PR sign-off with ordinary hooks. Each PR uses `Refs #N`, no closing verb before issue numbers, and exactly one `Master-plan impact:` line checked by `tools/verify_masterplan_impact.py` with `--body-file`, `--changed-files-file`, `--masterplan` and `--backlog-diff-file`. Use `Master-plan impact: none: Plan 12 memory learning and its issue-only registry pointer`.

## Evaluation and releases

Compare baseline kind, ID and version with the fixed score on identical recorded histories, prompt budgets and clock values. Seal at least 24 reachable synthetic trajectories, including eight with optional-slot competition. Include fresh and old successes, independent sessions, ties, protected and anchored items, replay, absent evidence, later forget and served or cited-only cases. Replay the Plan 12.5 authority, isolation, withdrawal, M15 and deletion cases separately.

Require exact expected scores and order, preserved protected and pinned slots and applicable constraints, zero stale disclosure, zero trust or eligibility changes, and no loss of required gold items served by baseline. Require Task 4’s separate ACP registration and Gateway supplied-project checks. Require more distinct gold optional versions in aggregate on the competition cases. This qualifies a mechanism on authored trajectories. Real-work benefit stays unmeasured. Ranking-only failure or missing evidence leaves the selector dormant when all hard protections pass. A missing hard control or invalid protection, archive or deletion gate blocks delivery. Never reopen spent gold.

Use real named dependencies, separate Windows and alternate operating system environments, and alternate-system reproduction for platform-shaped failures. Paid cases, attempts and USD are zero. Live model and billed-provider evidence stay `UNRUN`.

## Checkpoints and Definition of Done

Checkpoint evidence comes from Tasks 0–2 for CP1, Tasks 3–4 for CP2 and Task 5 and the complete product source for CP3. Fable 5.2 goes first, followed by one consolidated `codex exec -m gpt-6.2-sol -c 'model_reasoning_effort="high"' -s read-only` review. Pass model and effort on every call and resume. Report a named-model failure without substitution. Claude posts attributed reviews verbatim and maintains the ignored `docs/superpowers/reviews/plan-12-16-review-checkpoints.md`. The brief’s single final Windows suite applies here. ADR-016’s checkpoint-suite directions cover remaining Plan 12.2 work.

| Done when | Evidence |
|---|---|
| Normal ACP credit and dormant ranking preserve protections. | Tasks 0–1 and 6. |
| Duplicate supersession and user withdrawal work. | Tasks 2 and 5. |
| Checked plaintext history, recent coverage and migration work. | Tasks 3 and 5. |
| SQL publication, purge, restart and scope pass across both Gateways. | Tasks 4 and 5. |
| Source, coverage and delivery custody are attributable. | Tasks 5–7. |

## Evidence discipline

Follow `AGENTS.md`, `CONTRIBUTING.md` and the Evidence and Local Artifact Policy for source and run binding, overlap, validity, failures, skips and platform limits. Use `git:<sha>` and `hex:<digest>` in committed JSON. Run `uv run --no-sync pre-commit run optimus-secret-scan` on staged files.

## Task 7 — Closure

- [ ] With separate authority, post the #491 handover and retain its permalink. Add the task archive and operational copies to encryption and rotation. Extend archive recovery and K5 evidence for keys, old plaintext, interrupted cutover and direct purge. Keep item-level purge evidence separate.
- [ ] Produce `closure.json` with source, actual-merge CI, dormancy, limitations and handover. Audit current docs and issues before closing commit and merge. With authority, close the plan issue and remove its `status:` label. Verify the hosted tracker. Archive the frozen plan byte-for-byte, move its registry pointer and repair mutable links and the index. Preserve the `File:` line and historical evidence paths.

**Estimate.** Tasks 0–7 take 1, 2, 1, 1.5, 2, 1.25, 1 and 0.5 working days respectively, plus 1.25 for review and rework. Total **11.5 working days**, excluding approval waits. Removing the signer reduces the archive integration estimate by half a day. Propose `kind:plan`, `product:optimus`, `priority:high`, `handler:claude`, `difficulty:high` and `estimate:13d`. High difficulty reflects the approval join, persistence and cross-process proof. Claude and Codex agree labels before the authorized write and reassess at checkpoints.

