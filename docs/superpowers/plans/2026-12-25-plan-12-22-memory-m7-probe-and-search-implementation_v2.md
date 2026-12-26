# Plan 12.22 v2: Memory M7, probe and search

File: docs/superpowers/plans/2026-12-25-plan-12-22-memory-m7-probe-and-search-implementation_v2.md

## Operator summary

Test one change to everyday search: keep what today's search picks, and add about 38 more one-line entries (file, lines, name, signature) from code the search already found but had no room to show.

The first version of this plan screened seven settings and none passed. Two later trials on the same 99 known questions pointed to this one. In the trial it showed 110 of the 231 needed pieces of code instead of 91, and lost nothing.

- **Risk: at best an even chance.** It was chosen after seeing results. Redrawing the trial reaches the five-point mark 54% of the time, and speed, memory and safety must pass too. It gained nothing on the 12 Hadoop practice questions, because what is missing there ranks below what the added room reaches. Hadoop is half of the sealed test. If that repeats, Optimus must gain about 10 points alone. In the trial it gained 10.6.
- **Price if it ships:** at most USD 0.0041 more per model request on Haiku 5.5. That is 8,192 more tokens by Optimus's own count, which runs high, on about 19,300 today. Retries aside, an Agent turn sends them once. A Chat turn sends them again after each search, at most five times in all, about USD 0.02.
- **What a pass would not show:** that answers get better. The gain is entries that say where to look, not more full code, and no model is called here.

| Decision | State | Disposition |
|---|---|---|
| This plan | Approval requested | It replaces v1. Approval covers its filing in the repository, the update of #940 and the CP1 work. |
| Size of the addition | Proposed | Test 8,192 only. Half and a quarter of it missed the mark on known questions. |
| Opening the sealed questions | Separate release | Once, only if the known questions pass. Given in advance with this approval, the release holds only if Optimus also gains at least 10 points there. Otherwise Claude stops and asks. |
| Pass marks, sealed questions, implementer (Claude) | Decided | Unchanged from v1. |
| Shipping it | Separate release | Only after a sealed pass, and only for Haiku 5.5. It changes ADR-049's budget and needs a new launch approval. |

**CP1 needs 1 / 1.5 / 2.5 more working days** (low / likely / high), then stops for the operator. **CP2 adds 0.5 / 1.5 / 3 days** if released. Approval waits are excluded. On a miss the plan closes after CP1 and today's search stays. Push, PR and merge need their own release. Paid calls remain **UNRUN, USD 0**.

## Authority and finished work

On 2026-12-26 the operator answered "Prepare it" to "Prepare a successor plan to test the larger search result?". [ADR-067](../../decisions/ADR-067-memory-m7-first-plan-scope.md) still governs the scope, and [memory design v4](../specs/2026-10-22-plan12-memory-design_v4.md) (`:37–51,164–190`) the host boundary and file policy. v1 is SHA-256 `5704eb90e2598bac425ed3b810206baa2340ca6502387621a9fdaad62dc925d0`. Work continues on the local branch `agent/claude/p940-m7-probe` at `6bbe03d`, in `C:\worktrees\optimus-cost-agent-worktrees\optimus-cost-agent-wt-claude-m7`.

- [x] **Task 1 — Prerequisites and filing.** #940, ADR-067, merged as `3be9706`.
- [x] **Task 2 — Graph probe.** PASS on synthetic Java and Python. The result goes to the map plan. `c2529fe`, `reports/plan12-memory-m7/graph-probe.json`.
- [x] **Task 3 — Keys and baseline.** 12 Java practice questions and two sealed sets of 30, replaced once on the operator's "Replace both" and found sound by Fable. Never used for scoring. Baseline attempt 1 failed its parity check on 6 of 198 packs, and attempt 2 passed with none. `db1862f`, `50e7614`, `bc9bb45`, `reports/plan12-memory-m7/search.json`.
- [x] **Task 4 — Screening.** No change qualified, so shipped search stayed frozen. v1's sealed run was not made. `search.json` attempt 3, run at `bc9bb45`, recorded in `6bbe03d`.

**New against v1:** one candidate, tested in the product's own code. Two faults in the one-time run are fixed. CP2 checks parity on known questions, so the sealed set is opened once and never again.

## Why this candidate

Gains are percentage points of needed items shown, Haiku / legacy, on the 99 known questions. The mark is +5.

| Change | Gain | Needed items won / lost on Haiku | Disposition |
|---|---|---|---|
| Group by file, two sizes (screened) | −1.1 and −0.5 on Haiku | 0 won | Not recommended. Its files held 16 of 140 missed items, all past its limit per file. |
| Follow links, two sizes (screened) | +0.2 and +0.2 on Haiku | — | Not recommended. |
| Larger share for one-line entries, same room (screened) | +3.0 and +5.9 on Haiku | — | Not recommended. The larger lost 6.9 points of full code; the limit is 2. |
| Grouping that lifts found items (trial) | −0.7 / −0.5 at best | 6 / 7 | Not recommended. |
| 8,192 more tokens, today's split (trial) | +1.4 / +2.8 | 4 / 0 | Not recommended. |
| 8,192 more, 45% share (trial) | +9.2 / +9.9 | 21 / 0 | Not recommended. As good, but it reshuffles today's result. |
| 2,048 or 4,096 more, one-line entries only (trial) | +0.9 / +2.8 or +3.2 / +3.8 | 3 / 0 or 9 / 0 | Not recommended. Below the mark. |
| **8,192 more, one-line entries only (trial)** | **+9.3 / +10.5** | **19 / 0** | **Test it: candidate E.** |

The trials are not recorded attempts and prove nothing. In the last one, leftover room also showed 3 more excerpts, and no gain came from them. More than 8,192 is not recommended: it passes v1's limit and takes room that large required files may need.

## Design

```mermaid
flowchart LR
    A["What today's search picks"] --> B["Add up to 8,192 tokens of one-line entries"]
    B --> C["Known questions: E against today"]
    C -->|Pass, released| D["Sealed questions, once"]
    C -->|Miss| E["CP1: report and stop"]
    D --> E
    E -->|Pass, released| F["CP2: Haiku 5.5 only"]
```

**B** is what ships: Haiku 5.5 with ADR-049's budget, and as the second profile ADR-038's `min(25% of usable input, 16,384)`.

**E** builds B first. It then continues over the signature lines B left out, in fused order, until 8,192 more estimator tokens are used. What no line fits stays unused.

- B's required files, signature lines, excerpts, refusals and file checks do not change. New lines sit among B's by rank, as in the product's own growth. They come only from hits already checked against the file policy and current file bytes.
- The rendered pack, joins included, never exceeds Haiku's existing hard ceiling. For the second profile it never exceeds `min(25% of usable input, 24,576)`. The dependency section is charged first, as today.
- If the larger request does not fit the model, the product's one retry sends B's own retry pack, or B where it has none. On Haiku that is the 16,384-token pack, which is less than today's. Count these turns in every run.
- The explicit SEARCH tool does not change.

E is a value that defaults to 0, carried from `BudgetPolicy` through `pack_limits` and turn preparation to `assemble_pack`, whose `seed` already continues a kept selection. At 0 every byte, record and manifest stays as shipped. `src/optimus/context/context_budget.py:27–32` · `src/optimus/context/memory_session.py:692–697,756–764,990–1000` · `src/context_engine/context_pack.py:225–265` · `src/context_engine/pack_utility.py:48–72`.

v1's harness counted the added room without rendering it (`tools/plan12_memory/m7_search.py:267–286`). v2 scores the pack the product would really send, on both profiles, and reports retries and refusals separately. If E does not qualify, it is removed with its tests and references before CP1's PR, and the measured source stays in the branch history.

## Samples and custody

| Input | Pin and use |
|---|---|
| Known questions | 87 Optimus questions on 76 past versions, 204 needed items. 12 Java questions, 27 needed items. |
| Sealed questions | 30 per project, 2 to 4 needed items each, on Optimus `cead47700cde05d120599885a14171b60f5a9ff1` and Hadoop `9d50c6884666e794e45102260a4017bb31802e1b` (`hadoop-common`). Digests are in `reports/plan12-memory-m7/manifest.json`. |

The questions were written by fresh Codex sessions that build nothing here, one per distinct past change, and Fable checked them. Fable keeps the sealed files outside every implementer worktree. Claude never reads them, their notes or their authors' logs. Fable runs the sealed comparison and returns totals and redacted reasons. A leaked, unsound or too small set is `INCONCLUSIVE`, and only the operator can order a fresh one. Both pins and the sampling record go to the map plan.

## Pass marks (v1's, unchanged)

| Gate | Required result |
|---|---|
| Needed items shown, Haiku | **At least +5 points.** Known questions: the mean over all 99, Optimus no lower than −2 and Java no lower than 0. Sealed questions: both projects weigh the same, **neither below −2**, and the **one-sided 95% lower bound is above zero** (20,000 paired resamples of whole past changes within each project, seed `1222`). |
| Second profile and losses | Second profile no lower than 0. On each profile lose at most **5% of needed items** and **2 points of full code**. No item the task named may be lost. |
| Correctness | Zero stale, wrong-scope, wrong-epoch or denied evidence, dropped direct hits, unauthorized reads or outbound model calls. Warm fallbacks at most **5%** per project and profile. |
| Resources | Preparation p95 **≤ B + 200 ms**, per project and profile and pooled. Peak memory of Optimus, Gateway and Redis **≤ B + 192 MiB**. 20 known prompts per project, three interleaved warm passes, five cold starts. First-turn and during-build waits are recorded. |

An entry or an excerpt counts as shown, as in M1's scorer. Full code is reported separately. The result is `CLEAR GAIN`, `NO CLEAR GAIN` for a valid miss, or `INCONCLUSIVE` for missing or unsound evidence. Report won and lost items, distinct-file depth, ranks within 50/100/150, and added tokens with their price. `tools/plan12_memory/m7_evaluate.py:249–339`.

## Prerequisites

| Category | Prerequisite | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|---|
| Tools and code | Windows Python 3.14, frozen environment with `psutil`, evaluator, indexed turns | yes | Claude | Used by the recorded runs. |
| Services and corpora | The `p1222-` Redis container and volume, ports 6402 and 8782 on this machine only, isolated Gateway, embedding model, offline Hadoop history | yes | Operator | Released on 2026-12-26 for CP1. Removed after each run. |
| Cost | Loopback isolation and outbound-call tripwire | yes | Claude | No outside connection in any run so far. |
| People | Sealed questions and Fable's custody | yes | Fable | Checked before the screening. |
| Code | Candidate E in the pack, safe one-time run | no | Claude | Genuinely absent. Tasks 6 and 7. |
| Authority | This plan's SHA-256, then the sealed opening | no | Operator | Merely unauthorized. |
| CP2 runtime | acpx, disposable launch slot, applicable Zed and keyring checks | unknown | Operator | Merely unauthorized for use and writes. Inventory first in Task 10. |
| CP2 policy | ADR-049 successor and new launch approval | no | Operator | Merely unauthorized. |

## Explicit Exceptions

| Exception | Owner |
|---|---|
| Product map, RELATED, module pages, Q&A keys and answers, decision and dependency joins, Git and issue references, the scale test above 1M lines, the paid comparison, module prose and topic groups, issue and comment text, and the Redis/FalkorDB/Neo4j comparison | #235 entry **M7 map and Q&A** |
| Predictive context, session replay and the Zed open-file signal | #235 entry **Predictive context** |
| Model-written links or summaries, hosted or code-aware embeddings, long-run co-change links | #235 entry **M7 deferred extensions** |
| Resolved symbol references and call links | #235 entry **M5b remainder and extensions** |
| Reranker, index format changes, rebuilds, route extensions, and more work on the changes marked not recommended above | #235 entry **M7 search follow-ups** |
| Rankings that move after a large update or with a second project in the store | #944 |
| Broader measured product outcomes | #248 |

## Tasks

`P` means `uv run --no-sync pytest --no-cov -q`. `M7` means `uv run --no-sync python -m tools.plan12_memory.m7_evaluate --manifest reports/plan12-memory-m7/manifest.json`. Write the failing test first for each code change. Tick only after the stated verification passes.

### CP1 — Test E and stop · 1 / 1.5 / 2.5 working days

- [ ] **Task 5 — File v2 on approval.** Add v2 at the plans root and move v1 unchanged to `archive/`, with only a registered path repair if the link checks need one. Point `docs/README.md` and the backlog's registry row at v2. Record the operator's exact words, the options and the authority boundaries in the next free ADR. Update #940's body and estimate. All of it travels in CP1's PR. **Verify** `P tests/unit/docs/test_open_work_pool_hygiene.py tests/unit/docs/test_plan_relocation_digest_equivalence.py` and the issue readback.
- [ ] **Task 6 — Make the one-time run safe.** Before the opening, do everything that needs no sealed question: stack, both pinned indexes, timing and controls on known prompts, freeze and release checks. Then record the opening on disk, then read the keys. A fault before the opening is kept on record and does not use up the run. After the opening nothing runs again without the operator. Test both, an opening record written whole or not at all, and the refusal of a second run. Bind the release to the frozen digests and to v2's hash. Keep file depth and ranks 50/100/150 in the sealed result. In screening, ask the known questions before the timing part (#944). **Verify** `P tests/unit/tools/test_plan12_memory_m7_evaluate.py`.
- [ ] **Task 7 — Build E, off by default.** Test byte parity at 0 with the manifest, B kept whole and in order, exact token count with joins, a full ceiling, required text over the budget, the outline, stale and denied files, a dependency section, and a request that does not fit with its retry. Make the harness measure the product's pack. Delete the closed changes' code and tests; Git and `search.json` keep the record. Check the inventories in Task 10 that the change reaches. **Verify** `P tests/unit/context/test_context_budget.py tests/unit/context/test_staged_budget_paths.py tests/unit/context_engine/test_additive_pack.py tests/unit/context_engine/test_retrieval_and_pack.py tests/unit/tools/test_plan12_memory_m7_evaluate.py tests/unit/tools/test_probe_p11_zed_session_load.py`.
- [ ] **Task 8 — Merge main, screen and freeze.** Merge `origin/main` first, because the freeze binds the product tree (`tools/plan12_memory/m7_evaluate.py:706–712`). Run all 99 known questions, B against E, about 85 minutes. Keep every earlier attempt. Freeze E only on `CLEAR GAIN`. On any other result go to the checkpoint with the sealed questions closed. **Verify** `M7 --phase screen`, then read back `CLEAR GAIN` and the frozen digests, because the command also exits 0 on a miss.
- [ ] **Task 9 — Sealed comparison, once, on its release.** Fable runs E against B, about 15 minutes, and nothing else. **Verify** `M7 --phase confirm`, then read back the opening record and every gate. Leave unticked if it is not eligible or not released. Then run the checkpoint gate, report every result and stop.

If E does not qualify, shipped search is the map plan's baseline. An unopened set stays sealed.

### CP2 — Qualify and deliver, only if released · 0.5 / 1.5 / 3 working days

- [ ] **Task 10 — Turn E on for one entry.** Inventory the live tools and slots first. Set 8,192 on the `context_budget` of `anthropic/claude-haiku-5.5` alone. Every other model keeps ADR-038. This needs an accepted successor to ADR-049 (by its own pricing rule the target rises from USD 0.0123 to 0.0174 per request), a new budget policy version, new registry and Auto composition hashes and a new launch approval. `/why` shows the added room, what was used and any retry, and still reads old records. Qualify upgrade and rollback on an index published before the change. No index format change or rebuild. Reconcile launch and import closure, the pinned Zed closure, `tests/support/child_launch_inventory.py`, `tests/unit/tools/run_context_child_sites.json`, helper, keyring and tracked Git listing inventories, Plan 9.96 logging surfaces and `tests/profiles.toml`. `src/optimus_model_policy/defaults.yaml:51` · `src/optimus_model_policy/registry.py:301–312,459–475` · `src/optimus/context/shipped_policy.py:117–123` · `src/optimus/context/context_why.py:231–244,323–344`. **Verify** `P tests/unit/model_policy/test_context_budget_field.py tests/unit/context/test_staged_budget_paths.py tests/unit/context_engine/test_retrieval_and_pack.py tests/unit/context/test_context_why.py tests/unit/context/test_memory_workspace.py tests/unit/acp/test_launch_gate.py tests/unit/acp/test_auto_launch_composition.py tests/unit/tools/test_run_context_child_sites.py tests/unit/tools/test_run_context_child_keyring.py tests/unit/tools/test_verify_plan996_logging_surfaces.py tests/unit/tools/test_tracked_repository_files.py tests/unit/tools/test_test_profiles.py tests/unit/tools/test_probe_p11_zed_session_load.py`.
- [ ] **Task 11 — Qualify the exact source.** Add the `delivery` phase and the `memory_m7` scenarios. Review the diff since CP1 as wiring only. On all 99 known questions the shipped entry must send the same bytes, rows, hashes and retries as the frozen E. Repeat the correctness and resource gates. Any mismatch stops delivery. Run Chat and Agent with real Optimus under independently authored acpx and the real dedicated Redis, with scripted loopback replies. Cover direct evidence, an edit or denial, cancellation, fallback and `/why`. Record `reports/plan12-memory-m7/delivery.json`. **Verify** the commands below and the checkpoint gate. A required live check without its release cannot qualify CP2.

```text
M7 --phase delivery
P -m requires_plan12_index_redis tests/integration/context/test_memory_index.py tests/integration/context/test_memory_session.py
P -m requires_acpx tests/e2e/acp/test_acpx_runtime_scenarios.py -k memory_m7
P -m requires_os_keyring_write tests/integration/context/test_memory_native_keyring.py
```

## Checkpoint and closure evidence

At each executed checkpoint run Ruff and **one native Windows full suite with coverage**. Then **Fable 5.2**, then **one consolidated Codex CLI review**, then stop. Give Codex the suite's commit, any later fix diff with its results, and prior failures. Follow [AGENTS.md](../../../AGENTS.md) for Plan 11.28, one coverage writer, active-run validity, exact source binding and artifact retention. PR CI covers routine Linux verification.

```text
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json tmp/coverage/product-coverage-report.json --coverage-json tmp/coverage/coverage.json
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json tmp/coverage/coverage.json --gate-report tmp/coverage/product-coverage-report.json
```

Claude keeps `docs/superpowers/reviews/plan-12-22-review-checkpoints.md` and posts reviews verbatim to #940.

| Closure claim | Evidence |
|---|---|
| Graph disposition | `graph-probe.json`, handed to the map plan. |
| Search verdict | `search.json`, `manifest.json`, all attempts, timing, custody, operator disposition and snapshot handoff. |
| Product qualified | `delivery.json`, exact-source focused, full-suite and live receipts, upgrade and rollback, policy and launch approvals. |
| Closed or merged | Documentation audit of every current-state claim before the closing commit and the merge, PR and merge CI on their own SHAs, and issue readback. |
