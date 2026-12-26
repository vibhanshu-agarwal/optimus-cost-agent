# Plan 12.22: Memory M7, probe and search

File: docs/superpowers/plans/2026-12-25-plan-12-22-memory-m7-probe-and-search-implementation.md

## Operator summary

Test whether everyday search gives the model more of the code it needs. Separately, use small Java and Python projects to check whether factual links can be followed safely and kept current. The product map, RELATED, module pages, Q&A answers, paid comparison and predictive context are outside this plan.

| Decision | State | Disposition |
|---|---|---|
| Scope, number and draft review | Decided | Codex drafts, Opus 5.6 reviews first, Fable 5.2 second, then the operator approves the SHA-256. |
| Implementer | Open | Recommend Claude, with Fable then one Codex CLI review at each implementation checkpoint. |
| Search pass rule | Proposed | Search must show at least five percentage points more of the needed evidence overall, with enough cases to distinguish a gain from chance, neither project losing more than two points, and no stale evidence served. |
| Search and Q&A answer keys | Approval requested | Make fresh search keys for both projects now. Move Q&A keys to the start of the map plan, where it will define correct answers and how to prove a decision was implemented. |
| Reranker (a second model that reorders results) | Approval requested | Leave out this test, which you had confirmed. To reach the missed code it would have to read more results than the wait limit allows. |
| More short entries, or more room | Separate release | Test both. Showing more one-line entries and fewer full excerpts by default, or paying for more room, needs its own decision before shipping. |
| Added wait and memory | Proposed | Allow up to 0.2 seconds more in 19 of 20 turns and up to 192 MiB more memory. |

**CP1 takes 3 / 4.5 / 6 working days.** Run the free tests and stop for the operator. **CP2 adds 1 / 2.5 / 5 days** if a winner is released. Total low / likely / high is **4 / 7 / 11 days**, excluding approval waits.

The plan hash, filing, implementation, the sealed search run and each item listed under Prerequisites need their own release. If nothing qualifies, close after CP1 and keep shipped search for the map comparison. Paid product calls remain **UNRUN, USD 0**.

## Authority and baseline

The 2026-12-25 Round 186 brief records “Yes, estimate them,” “Start with plan 1,” and the plan number, worktree and review choices. Approving this draft’s hash must explicitly cover the two scope changes above. Memory design v4 governs the host boundary, file policy and graph probe. [Memory design v4](../specs/2026-10-22-plan12-memory-design_v4.md) (`:37–51,164–190`).

Draft base is `cead47700cde05d120599885a14171b60f5a9ff1`, matching local `origin/main`, on `agent/claude/m7-plan` in `C:\worktrees\optimus-cost-agent-worktrees\optimus-cost-agent-wt-claude-m7`.

| Baseline | Evidence |
|---|---|
| Hybrid search | RRF k=60. Lexical/dense weights 1.0 each, structure 1.5, recency 0.25, memory 1.0. Lexical and dense ask for 100 each. Named paths already get import neighbours. Preserve shipped exact-symbol, named-path and quota handling. `src/context_engine/retrieval.py:19–37,127–163,265–304` |
| Index | One `path_id` per query, `k≤100`, 5 s route deadline, two serving workers and queue depth eight. Path results have no explicit sort. Code records carry signatures and hashes. Read bodies through the host’s automatic file policy. `src/optimus_security/memory_index_contract.py:25–30,317–335` · `src/optimus_gateway/memory_index.py:485–491` · `src/context_engine/code_index.py:237–276` · `src/optimus/context/memory_session.py:439–441` |
| Pack | Primary baseline is ordinary shipped Haiku 5.5 with ADR-049. Secondary baseline uses ADR-038’s `min(25% of usable input, 16,384)`. Default optional signature share is 25%. `tests/unit/model_policy/test_registry.py:570–580` · `docs/decisions/ADR-038-context-index-retrieval-tools-and-caching.md:51` · `docs/decisions/ADR-049-model-aware-context-budget-for-haiku-5-5.md:29–48` |

The two spent M1 sets give **30 packed / 24 found but unpacked / 11 file only / 9 neither**, out of 74 requirements. Grouping targets the 11 and may lift already-found items. Detail and capacity target the 24. Links can reach the 9. `reports/plan12-memory-m1/retrieval-fresh-held-out.json:3` · `reports/plan12-memory-m1/retrieval-fresh2-held-out.json:3` (case arrays).

## Requirements

1. Run design v4 §8.1’s synthetic G1′ versus G0 probe first, with factual edges only.
2. Make independently authored search keys on both pinned projects. Test each approved change alone, and grouping with links together. Keep direct symbol candidates and required evidence precedence.
3. Judge search at shipped pack sizes. Measure pack detail and extra capacity on that frozen setup as separate comparisons.
4. Stop at CP1. CP2 delivers only the qualified, released settings.

## Design

```mermaid
flowchart LR
    A["Synthetic Java and Python"] --> B["Graph correctness and limits"]
    C["Development cases"] --> D["Test singles and one combination"]
    D --> E["Freeze settings and score fresh cases"]
    E --> F["Compare pack detail and extra room"]
    B --> G["CP1: report and stop"]
    F --> G
    G -->|Winner released| H["CP2: qualify and deliver"]
    G -->|No winner| I["Keep shipped search"]
```

### Synthetic graph probe

Keep the walk under `tools/` only. G0 runs shipped fusion and packing over fixed synthetic channel inputs. G1′ adds bounded traversal using the same inputs and budget. Use module membership, unambiguous explicit imports and a literal document path reference as distinct facts. An import proves a reference. Test new-caller invalidation by adding a new **importer** while leaving the target bytes unchanged. Keep direction, source location, snapshot and endpoint hashes on every edge.

Cap each snapshot at **64 files, 512 KiB and 1 s** to collect and validate. Cap each walk at **two hops, 32 visited nodes, 96 inspected edges and 50 ms**. Test cutoffs with an injected clock and require 30 ordinary repeats per language on Windows within the bounds. Revalidate membership, policy and source hashes before emitting facts. Mark exhausted or changed snapshots incomplete and suppress unverifiable facts.

Pass requires exact expected edges and traversal, zero stale or denied evidence, stable order, **zero G0 evidence losses** and **at least one successful link-dependent localization per language**. Fable checks the fixture expectations against source before the probe runs. Cover new and renamed importers, deletion, same-size edits, ambiguous owners, malformed data, ignore changes, aliases, cycles, forced bounds and hostile text. Verify zero model calls and no source in edge or report storage. A failed correctness case is a defect. Fix and rerun with every attempt retained. An unresolved defect is `FAIL`, missing or unsound evidence is `INCONCLUSIVE`. Carry the gap into the map plan. A pass proves correctness and limits, not real-world benefit.

### Search changes

Apply changes at indexed turn assembly. Keep the explicit SEARCH tool on its current path, since it shares the retriever with turn preparation. Use the same epoch, policy, embedder, inputs and required evidence for baseline and candidates. `src/optimus/context/memory_session.py:494–543,972–1005`.

| Order | Change | Development settings |
|---|---|---|
| 0 | **B — shipped** | Verify both profiles through actual assembly and fit handling. Measure distinct-file depth before selecting lookup counts. |
| 1 | **F — group by file** | Group the first 150 fused hits by distinct path in order of first appearance. Use the median and 90th percentile of observed distinct-file depths, clipped at 20, as the two registered lookup counts. Compare the smaller count with two new matches per file and the larger with three. Add one RRF channel of weight 1.0. |
| 2 | **D — pack detail** | Test **35% and 45% of the whole optional room** for signatures on both profiles. Keep the same pack size and send unused signature room to bodies. Evaluation only on the default profile until a successor to ADR-049’s exact legacy-selection rule is approved. |
| 3 | **L — follow links** | Start from the first four distinct fused paths and use current import neighbours from a complete same-epoch catalogue. Rank neighbour files by distinct lexical query-term matches in their path and catalogue description, then path. Try two or four new files and up to three new matches each, at RRF weight 0.5. Guard and hash-check both endpoints. `src/context_engine/retrieval.py:239–249,290–304` · `src/context_engine/repo_map.py:37–74` |

F and L each use `mode=path, kinds=[symbol], k=100`, one lookup per distinct path at the pinned epoch. Reuse equivalent completed lookups. Rank rows locally by positive distinct query-term matches in symbol name and signature, then line and ID. Keep every original candidate ID, including direct symbols outside the file window. Protect exact named-symbol hits and quota picks in their baseline order and pack space where valid, after required evidence.

F and L share **20 new one-path lookups and 180 ms of extra foreground wait per turn**, whichever comes first, including reconcile attempts and link verification. Reserve L’s selected share when combining. Allow one optional request in flight with no backlog. Keep completed verified groups at cutoff and discard late replies. M1 averaged 6.7–8.5 ms per call, so 20 take about 134–170 ms. `reports/plan12-memory-m1/assembly.json:63–255` · `src/optimus/context/memory_workspace.py:243–265`.

Choose each setting on the mean over all development cases. Java’s 12 cases only check that the change is not negative there. Apply the effect-size, safety and resource gates without the confidence gate. Compare F, L and their combination. Pick the largest pooled gain, then fewer displaced items, lower p95 and fewer changes. Freeze one setup, or B if none qualifies, and at most one D setting. Confirm D separately, like capacity: the frozen setup with and without it. No runner-up is tested on the fresh keys.

**Capacity.** Compare the frozen setup with and without up to **8,192 extra optional estimator tokens**. Preserve its selected blocks, required-file refusals and fit fallback. Cap legacy at `min(25% usable input, 24,576)` and retain ADR-049’s hard ceiling. Use the same pass rule on the incremental gain. Keep complete-request admission. Show the added input and price per turn. Shipping requires separate approval of the affected ADR-038 and ADR-049 policies. `docs/decisions/ADR-018-plan12-cp4-numeric-policy.md:11–21`.

### Corpora and custody

| Input | Pin and use |
|---|---|
| Optimus | `cead47700cde05d120599885a14171b60f5a9ff1`. Reuse 87 spent cases and 204 requirements across the five `tests/fixtures/plan12_memory_m1*`, `_m2b_fresh` and `_m2c_fresh` localization sets. Development uses their historical per-commit trees. Confirmation uses one pinned snapshot. Budget **two hours** for Optimus builds. Reuse cached embeddings by content and model identity. |
| Java | Apache Hadoop `rel/release-3.4.3`, `9d50c6884666e794e45102260a4017bb31802e1b`. Index `hadoop-common-project/hadoop-common` for implementation, tests and docs. One released acquisition holds that module’s file history, **within 2 GiB** including the checkout. Verify offline history before key writing, then disable lazy fetch. Expect about **28,000 chunks and 45 minutes** to build; reserve one hour. `reports/plan12-memory-m1/java-sample.json:5–31,72–75,133–148` |
| New keys | **12 Java development cases and 30 confirmation cases per repository**, 72 new questions. Use 2–4 evidence items per confirmation case. |

Use a fresh Codex session from a `cead477` checkout without this plan. Give it only the repositories, key format and sampling instructions. Fable checks every key against source and file policy on the scored snapshot. Neither builds the change. Sample one plain-language task per distinct historical change cluster. Record the change, its parent and each source hash. Exclude leakage, spent cases and overlapping clusters.

Seal confirmation keys in `optimus-handoff/sandbox-review-kit/plan12-codex-cli/round-186-p1222-plan/custody/search-keys/`, outside every implementer worktree. Fable controls access. Record the bundle digest. After candidate, settings and scorer are frozen, Fable opens it once on release and returns aggregates and redacted discrepancies. Retain it for one CP2 parity run. A leaky or unsound key or insufficient sample yields `INCONCLUSIVE`. Replace only with a fresh independently authored set and operator disposition. Hand both snapshot pins and the sampling record to the map plan for its own answer keys.

### Pass marks

Reuse `tools/plan12_memory/m1_evaluate.py` for key matching, ranks and the held-out gate. Adapt its scorer to the actual guarded prepared pack. M1’s scorer counts **signature or body** as shown. Count a required locus shown inside a whole required file as body evidence. Report body-shown separately in every verdict. `tools/plan12_memory/m1_evaluate.py:49–104,149–179,309–323,426–451`.

| Gate | Required result |
|---|---|
| Primary quality | On shipped Haiku, compute paired differences in each case’s fraction of requirements shown. Require **at least +5 percentage points pooled**, **one-sided 95% lower bound above zero**, and **each repo at or above −2 points**. Weight cases equally within repo and weight repos equally. Use **20,000 paired case-cluster bootstrap resamples**, stratified by repo, seed `1222`. |
| Secondary profile and displacement | Legacy pooled change must be nonnegative. In **each pooled profile**, lose at most **5% of all required IDs** and at most **2 points of body-only recall**. Report both caps’ per-repo values. Require zero new failures of previously satisfied explicit requirements. |
| Correctness | Zero stale, wrong-scope, wrong-epoch or denied evidence served, direct candidates dropped by augmentation, unauthorized reads or outbound product model calls. Warm time/busy fallbacks at most **5%** per repo/profile. |
| Resources | End-to-end preparation p95 **≤ B + 200 ms**, per repo/profile and pooled. Peak combined RSS **≤ B + 192 MiB**, including Optimus, Gateway and dedicated Redis. Use nearest-rank p95 and three paired interleaved warm passes. Check timing first on 20 development prompts per repo and five cold starts per candidate. Also record first-turn and during-build waits. |

Claude’s whole-rule simulation on one profile, with 30 cases per repo, 3 points of losses and some body-to-signature demotions, passed **1%, 44%, 88% and 91%** at true gains of 0, 5, 10 and 15 points (`rule-power-check.py`, `gates.py`, `whole.py`, round custody).

Report `CLEAR GAIN`, `NO CLEAR GAIN` for a valid miss, or `INCONCLUSIVE` for missing or invalid evidence. Include added and displaced IDs, body results, distinct-file depth and ranks 50/100/150. D and capacity are diagnostic if a nonbaseline setup fails confirmation. If screening selected B, each can qualify on its own.

### Conditional delivery and alternatives

| Winner | CP2 change and `/why` |
|---|---|
| F or L | Ship the qualified settings. Show their contribution, limits and fallback reasons. |
| D | Ship only after approval, including a successor to ADR-049 for the default profile. Show the split used. |
| Extra capacity | Ship the separately approved policy. Show the budget and the pack actually used. |

Use the existing body-free `/why` snapshot and current disclosure checks. Qualify upgrade and rollback on a pre-change published epoch. Every shipping option uses existing records, parser and embedding identity and requires no index rebuild. `src/optimus/context/context_why.py:1–8,33–43` · `src/optimus/context/memory_session.py:1090–1117`.

| Option | Disposition |
|---|---|
| Local reranker | Not recommended. The first 12/48/150 results hold 0/9/23 of the 24 missed items. Claude’s timing of the shipped embedder as a stand-in suggests about 0.6 s for 48 short pairs and 1.9 s for 150. That is a sizing proxy, not a reranker benchmark (`rerank-speed-proxy.py`, round custody). |
| Batch path route or raise channel k | Not recommended. Existing calls suffice to measure the premise. |
| Use or store the probe graph in search | Not recommended. Existing import hints are the smaller test. |
| Relax admission to buy pack room | Not recommended. The observed token ratio cannot establish a safe bound. |

## Prerequisites

| Category | Prerequisite | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|---|
| Code | Indexed turns, guarded reads and shipped pack profiles | yes | Implementer | Present at base. |
| Code | Synthetic probe, fresh keys and evaluation adapter | no | Implementer and key author | Genuinely absent. Build in CP1. |
| Authority | Reviewed SHA-256, scope decisions, filing and execution | no | Operator | Merely unauthorized. Drafting is released. |
| Tools | Native Windows Python 3.14 and frozen dev/memory extras | unknown | Operator | Merely unauthorized if provisioning is needed. Check in Task 1. |
| Corpus | Offline Hadoop history and pinned module | no | Operator | Merely unauthorized. Check existing paths, then acquire on release. |
| Services | Dedicated Redis Search/TimeSeries, isolated Gateway and port/volume | unknown | Operator | Merely unauthorized for setup or start. Check in Task 1. |
| Artifact | Pinned M1 embedding artifact usable offline | unknown | Operator | Genuinely hard if the exact artifact is unavailable. Check reported cache and digest in Task 1. |
| People | Independent key author, Fable custody and sealed opening | no | Operator | Merely unauthorized. Assign and release explicitly. |
| CP2 runtime | Real acpx, disposable launch slot and applicable Zed/keyring checks | unknown | Operator | Merely unauthorized for use and writes. Inventory in Task 1. |
| Cost | Loopback isolation and outbound-call tripwire | unknown | Operator | Genuinely hard to qualify if isolation cannot be proved. Check in Task 1. Paid calls remain UNRUN. |

Release containers, the Java acquisition, any embedding download, acpx install/use, Zed launch/interaction and keyring writes independently with named resources. Use disposable credentials. A required check without release cannot qualify CP2.

## Explicit Exceptions

| Exception | Owner |
|---|---|
| Product map, RELATED, module pages, Q&A keys and answers, decision/dependency joins, Git/issue references, >1M-line scale test and paid comparison | #235 entry **M7 map and Q&A**. Receive the snapshot pins and graph findings. |
| Module prose/topic groups, issue/comment text ingestion and Redis/FalkorDB/Neo4j comparison | #235 entry **M7 map and Q&A**. |
| Predictive context, session replay and Zed open-file signal | #235 entry **Predictive context**. Scheduling stays open. |
| LLM-written edges or summaries, hosted/code-aware embeddings and long-run co-change links | #235 entry **M7 deferred extensions**. |
| Resolved symbol references and call links | #235 entry **M5b remainder and extensions**. |
| Local reranker, index format changes, rebuilds and route extensions | #235 entry **M7 search follow-ups**. |
| Broader measured product outcomes | #248. |

## Tasks

`P` means `uv run --no-sync pytest --no-cov -q`. Use focused red then green tests for each code change. Tick only after its verification passes.

### CP1 — Probe, keys and search verdict · 3 / 4.5 / 6 working days

- [ ] **Task 1 — Verify prerequisites and file on approval.** Resolve every unknown before dependent work. After draft reviews and SHA-256 approval, file one `kind:plan` issue under #235, one issue-only live registry pointer in the consolidated backlog and one `docs/README.md` row. Confirm or record the named #235 custody entries in the same authorized filing. Recheck numbering and write/index ADR-067 with the operator’s exact dated words, options and authority boundaries. Assess labels jointly with Claude and Codex. Proposed `priority:high`, `difficulty:high`, `estimate:8d` and the assigned handler. **Verify** `git status --short --branch`, `git rev-parse HEAD`, `uv run --no-sync python -V`, `P tests/unit/docs/test_open_work_pool_hygiene.py` and issue readback.
- [ ] **Task 2 — Run the graph probe first.** Add `tools/plan12_memory/m7_probe.py` and synthetic fixtures. Verify G0, expected facts and negative controls before G1′. Record all attempts in `reports/plan12-memory-m7/graph-probe.json`. **Verify** `P tests/unit/tools/test_plan12_memory_m7_probe.py` and `uv run --no-sync python -m tools.plan12_memory.m7_probe --output reports/plan12-memory-m7/graph-probe.json`.
- [ ] **Task 3 — Seal keys and establish B.** Build per-commit development and fixed confirmation indexes under the approved time and resource slot. Implement `tools/plan12_memory/m7_evaluate.py` using M1 scoring. Validate split disjointness, deliberate bad keys, file policy, exact hits, distinct-file depth and rendered baseline parity. Bind the manifest to source, epoch, profile, estimator, keys and machine. **Verify** `P tests/unit/tools/test_plan12_memory_m1_evaluate.py tests/unit/tools/test_plan12_memory_m7_evaluate.py` and `uv run --no-sync python -m tools.plan12_memory.m7_evaluate --phase baseline --manifest <manifest>`.
- [ ] **Task 4 — Time, screen, freeze and confirm.** Test the turn-wide deadline across retries, stable filtering, direct-hit retention, profile handling and stale controls. Screen singles and the combination. Freeze the candidate and let Fable run the released comparison and the D and capacity deltas. Record `reports/plan12-memory-m7/search.json` and `manifest.json` with timing, custody and all outcomes. Reconcile CP1 tool launches, logging and test profiles. **Verify** `P tests/unit/tools/test_plan12_memory_m7_evaluate.py tests/unit/context_engine/test_retrieval_and_pack.py` and `uv run --no-sync python -m tools.plan12_memory.m7_evaluate --phase screen --manifest <manifest>`, then the same command with `--phase confirm`. Run the checkpoint gate, report every verdict and stop.

### CP2 — Qualify and deliver · 1 / 2.5 / 5 additional working days

- [ ] **Task 5 — Integrate the released setting.** Qualify the turn path, existing epoch, rollback, `/why`, cancellation and fallback. For detail or capacity, use the approved successor policy and test request-fit safety. Reconcile runtime launch/import closure, frozen Zed closure if reached, `tests/support/child_launch_inventory.py`, `tests/unit/tools/run_context_child_sites.json`, helper/keyring and tracked Git listing inventories, Plan 9.96 logging surfaces and `tests/profiles.toml`. **Verify** `P tests/unit/context_engine/test_retrieval_and_pack.py tests/unit/context/test_context_why.py tests/unit/context/test_memory_workspace.py tests/unit/acp/test_launch_gate.py tests/unit/tools/test_run_context_child_sites.py tests/unit/tools/test_run_context_child_keyring.py tests/unit/tools/test_verify_plan996_logging_surfaces.py tests/unit/tools/test_tracked_repository_files.py tests/unit/tools/test_test_profiles.py`.
- [ ] **Task 6 — Qualify exact source.** Have Fable rerun the frozen rule on production assembly. Run Chat and Agent with real Optimus under independently authored acpx and real released dedicated Redis. Use scripted loopback model responses. Cover direct evidence, an edit or denial, fallback and `/why`. Record `reports/plan12-memory-m7/delivery.json`. **Verify** the commands below and the checkpoint gate. The named tiers require their real dependencies. `pyproject.toml:67,79,87` · `tests/e2e/acp/test_acpx_runtime_scenarios.py:653–718`.

```text
uv run --no-sync python -m tools.plan12_memory.m7_evaluate --phase delivery --manifest <manifest>
uv run --no-sync pytest --no-cov -q -m requires_plan12_index_redis tests/integration/context/test_memory_index.py tests/integration/context/test_memory_session.py
uv run --no-sync pytest --no-cov -q -m requires_acpx tests/e2e/acp/test_acpx_runtime_scenarios.py -k memory_m7
```

## Checkpoint and closure evidence

At each executed checkpoint run Ruff and **one native Windows full suite with coverage**. Follow [AGENTS.md](../../../AGENTS.md) for Plan 11.28, one coverage writer, active-run validity, exact source binding and artifact retention. PR CI covers routine Linux verification.

```text
uv run --no-sync python -m ruff check .
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json tmp/coverage/product-coverage-report.json --coverage-json tmp/coverage/coverage.json
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json tmp/coverage/coverage.json --gate-report tmp/coverage/product-coverage-report.json
```

Then run **Fable 5.2**, followed by **one consolidated Codex CLI review**. Give Codex the suite’s commit, any later fix diff, its focused results and prior failures.

```text
codex exec -m gpt-6.2-sol -c 'model_reasoning_effort="high"' -s read-only
```

The owner maintains `docs/superpowers/reviews/plan-12-22-review-checkpoints.md` and posts reviews verbatim under the applicable write release.

| Closure claim | Evidence |
|---|---|
| Graph disposition | `graph-probe.json`, checked expectations, bounds, invalidation and all attempts. |
| Search verdict and handoff | `search.json`, `manifest.json`, case and source digests, timing, custody, operator disposition and snapshot handoff. |
| Product qualified | `delivery.json`, exact-source focused, full-suite and live receipts, upgrade/rollback and applicable policy approvals. |
| Closed or merged | Documentation audit of every current-state claim before the closing commit and merge, PR and merge CI on their own SHAs, and issue readback. Paid comparison stays UNRUN, USD 0. |
