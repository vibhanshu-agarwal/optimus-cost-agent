# Plan 12.21: Memory M5b, resolved code references

File: docs/superpowers/plans/2026-12-25-plan-12-21-memory-m5b-resolved-references-implementation.md

## Operator summary

Ask Chat or Agent **“Who uses this symbol?”** Get cited Python and Java uses from current workspace source, with binding basis, ambiguity and coverage.

| Decision | State | Disposition |
|---|---|---|
| Sequence and plan review | Decided | M5a is closed. M5b precedes M7 and M3 part 3. Codex drafts, Opus 5.6 High reviews first, Fable 5.2 High second, then the operator approves the SHA-256. |
| Implementer | Open | Recommend Claude for continuity with indexed tools and M5a Java work. |
| Probe disposition | Open | Recommend M7 next if CP1 shows no clear gain. The operator can instead keep M5b open for a separately approved successor. |
| External Java types | Option, not recommended | Class-file signatures could improve coverage. Library targets can be unresolved, and unread library supertypes can make source uses ambiguous. |

**Estimate** · CP1 probe and reviews **3 working days**. CP2 integration and reviews **3–4 working days**. Total **6–7**, excluding release waits. Probe cost **USD 0**. Plan approval accepts two checkpoints for this slice, a deviation from [AGENTS.md](../../../AGENTS.md).

**Operator releases** · Approve the plan hash, filing and each GitHub write. Assign the implementer and release CP1. Separately release mypy on the named corpora with an explicit empty config and the JDK compiler API with `-proc:none` and disposable output. Record the post-probe decision and release CP2 if chosen. Release its dedicated Redis/container and real acpx run separately. Any download, Zed run, paid call or keyring write needs separate release. Approve publication, merge and tracker disposition separately.

## Authority and baseline

ADR-053 records “Yes, that order” for M5a → M5b → M7 → M3 part 3. Open item 2 reserves the conditional skip. PR #933 delivered M5a (`2b224ef`). PR #935 closed Plan 12.18 at `728858d`. [ADR-053](../../decisions/ADR-053-memory-slice-order-after-m6.md) · [#235 handover](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235#issuecomment-8044616404)

Operator, 2026-12-25, shared Round 185 drafting brief:

> I would like to Start work on the plan for M5b in a new thread (not nested)... Codex (Sol 6.2 High) will draft the plan with Opus 5.6 (High) as the first-level reviewer and Fable 5.2 (High) as the second-level reviewer

Claude keeps the draft outside the repository until the operator approves its SHA-256. Plan number 12.21 is provisional until approval.

Discovery v12 (verified SHA-256 `33670c6b84aceccd629437c14f03609ba4293d70cde95b242dd93a2b0ad4fb14`) specifies measured Python and Java resolution in D12 and Component 3 (lines 381 and 603), and M1 as a dependency (line 969). Follow Q18’s lightest-first order and defer its Java class-file recommendation (line 1044). Design v4 §§2–3 govern authority and file access. §8.1 requires a runtime inventory, a bounded probe and missing-runtime controls. ADR-025 keeps model choice in configuration. [Memory design v4](../specs/2026-10-22-plan12-memory-design_v4.md) · [ADR-031](../../decisions/ADR-031-project-memory-and-evidence.md) · [ADR-037](../../decisions/ADR-037-context-index-storage-setup-and-worker.md) · [ADR-038](../../decisions/ADR-038-context-index-retrieval-tools-and-caching.md) · [ADR-025](../../decisions/ADR-025-models-are-configuration-per-model-admission.md)

Inspected clean `agent/claude/m5b-plan` at `728858ddb91462e1c9253c6add3a0429f600cf51`. L1 supplies definitions, observed imports and identifier terms. `SYMBOLS` finds definitions, quoted `SEARCH` finds literal lines, and `_edges` links files by unique dotted import suffix. None binds a use to a selected definition.

## Requirements

- Add one read-only `REFS` query to indexed Chat and Agent. Cite static uses of the selected project symbol, classify uncertain sites and let the user or model choose among same-name definitions.
- Apply FILE_READ and includable-files rules. Report read scope, partial coverage and truncation. Partial scans can prove individual uses. Project-wide absence requires complete coverage.
- Pass CP1’s fixed clear-gain rule in both languages and repeat it on production code at CP2. The operator owns release decisions.

## Design

```mermaid
flowchart LR
    W[Workspace source] --> P[File policy and current reads]
    P --> L1[L1 definitions and observed imports]
    L1 --> I[Search, definitions, repo map and retrieval]
    P --> S[REFS scan and name filter]
    Q[Name or path and owner] --> S
    S --> L2[Python and Java static bindings]
    L2 --> A[Cited uses, status, basis and coverage]
    A --> C[Chat and Agent answers]
```

### Tool and scan

Add a fifth `IndexTools` method accepting `REFS <name>`, `REFS <relative-path>::<Owner.name>` and `REFS "<relative path>"::<Owner.name>` under #711 quote rules. Top-level selectors may use simple names after `::`. Return path-qualified choices for shared bare names. Group same-file, same-owner overloads into one target with all declaration locations. Guard the named path with FILE_READ. Reuse whole-reply grammar, tool rounds and untrusted observation handling. Carry resolved citations, ambiguity and coverage into answers. REFS output grants no grounding, approval or mutation credit. `src/optimus/agent/directives.py` · `src/optimus/agent/index_turn.py`

Reuse `read`, fresh `listing`, cancellation, clock and unlisted callbacks. List the workspace, then start REFS’s own **5 s** clock and apply the **64 MiB** read budget from quoted SEARCH. Read only admitted `.py` and `.java` files and byte-filter by terminal name. Parse matches, classify sites, discard trees and keep compact binding facts. Read owner and supertype source needed for declaration evidence under the same guard and byte budget without rescanning callers. A read may reach the scan boundary. Check time and cancellation between reads and parse units. Include overruns in latency. `src/optimus/context/index_tools.py:19–42,49–77,123–172`

Match quoted SEARCH’s single-pass read-time freshness. Label selected unsaved turn overlay text and exclude unselected buffers from coverage. On a limit, return proven results. After a partial definition search for a bare name, offer observed choices and require a qualified selector. Before trimming, report files read, unreadable, unlisted and unvisited, parse failures and per-status totals. Keep the **8 KiB** whole-line bound and count omitted rows. Measure peak memory separately from source bytes. `src/optimus/context/memory_session.py:505–541`

Keep facts query-local to avoid per-use storage, a wire change, generation invalidation and storage qualification at Hadoop scale. Preserve L1 storage, repo map, neighbours and verified hints, along with M5a’s impact and grounding paths.

### Binding rules

A use is a static binding. Every row, including abstentions, gives `path:line`, status and one basis. `resolved` requires one supported target. `ambiguous` names a competing binding or missing fact. `unresolved` names an unsupported form or unavailable target. Omit excerpts.

| Basis | Supported forms |
|---|---|
| `import` | Explicit imports with one source owner, including Python aliases and relative imports, and Java named imports. |
| `lexical` | Scoped direct names, qualified modules or types, and type, base or annotation references with a proven owner. |
| `own-class` | Python `self`, Java `this` and unqualified own-class member uses. The enclosing class must declare the name. Check binding and shadowing. |
| `declared-type` | Java variables, fields or parameters with a written type, Python annotated receivers, or one `x = Class(...)` binding with a proven source class. The receiver class must declare the member. |

- **Supertype guard.** Affected sites are `ambiguous` when the receiver’s or enclosing type’s chain contains an unread supertype or a readable supertype that declares the same name. Name the unread type. Exempt proven `java.lang.Object` and Python `object`. Report when the selected declaration overrides a readable supertype method.
- **Java.** Use tree-sitter source declarations, imports and scopes. Call arity must fit a declaration in the selected type. Resolve overload groups only with a unique owner. A simple type name is ambiguous if an inherited member type could shadow it, even with an explicit import. A library target without workspace source is `unresolved: external`. Review reuse of M5a’s package header reader. Its import projection and `named_type` alone cannot prove member binding. Product REFS runs in-process on workspace source without the JVM. `src/context_engine/dependency_impact.py:169–191,317–324`
- **Python.** Use `ast` for occurrences and `symtable` for bindings. Permit proven `TYPE_CHECKING` imports. Rebinding, `isinstance` narrowing and factory returns make affected receivers ambiguous. Treat both parsers’ `SyntaxError`, `MemoryError` and `RecursionError` as parse failures. Suppress invalid-escape warnings during parsing, including under `-W error`. Report that renamed re-exports can evade the byte filter.
- **Answer limits.** State the static scope and exclude runtime override reachability. Reflection, generated declarations and uncertain types supply no resolved evidence. Render otherwise-resolved sites from a basis that misses its gate as `ambiguous` and explain why.

Keep two named Java negative controls:

- **Inherited overload.** `Foo extends Base`, `Foo.bar(int)`, `Base.bar(String)`, `Foo x` calling `x.bar("s")`. The oracle must bind `Base.bar(String)`. REFS must abstain from resolving to `Foo.bar`.
- **Inherited member type.** An `AbstractMap` subclass explicitly imports source `p.Entry`. Simple `Entry` can bind to `Map.Entry`. With the library supertype unread, require `ambiguous` and name `AbstractMap`.

## Prerequisites

Task 1 resolves every `unknown` before dependent work and rechecks CP2 facilities at pickup.

| Prerequisite | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|
| M1 indexed turns, guarded reads and quoted SEARCH | yes | Assigned implementer | Present at the inspected base. |
| Approved plan, implementer, filing and execution releases | no | Operator | Merely unauthorized. Current authority covers drafting. |
| Frozen Windows Python 3.14 environment with dev and memory extras | unknown | Operator, implementer checks | Merely unauthorized if provisioning is needed. `pyproject.toml:8,40–56` |
| Resolver, oracle extractors and scorer | no | Assigned implementer | Genuinely absent. Build in CP1. |
| Pinned scoring corpora | unknown | Operator, implementer checks | Genuinely hard for the fixed scored run if a pinned input is missing. Check the reported local copies first. |
| Optimus development tree | yes | Assigned implementer | Present at the inspected base. Required for gated latency. |
| Hadoop development tree | unknown | Operator, implementer checks | Genuinely hard for development and timing on Hadoop if absent. Record Hadoop timing as UNRUN. The scored run can proceed. |
| Pinned mypy and JDK 21 compiler API | unknown | Operator, implementer checks | Merely unauthorized if setup or execution awaits release. An absent JDK leaves the Java oracle UNRUN. Inventory JVM and LSP availability. `pyproject.toml:46` |
| CP2 isolated index Redis with TimeSeries and real Optimus/acpx slot | unknown | Operator, implementer checks | Merely unauthorized if starting or provisioning the released slot is pending. CP1 has no service dependency. |

## Probe and acceptance rule

### Inputs and independent oracles

Develop on Optimus `728858d` and Hadoop 3.4.3 `hadoop-common` (`9d50c68`). Score only the inputs below. Task 1 checks the revision brief’s reported sources and counts.

| Language | Scoring inputs |
|---|---|
| Java | Commons Lang 3.17.0 main sources from the existing sources JAR, SHA-256 `5fdcac21ad329766054a95367d7583dfcdca737d221d5e01a5f2a198c04c6b18`. Reported 249 files compiled under JDK 21 with zero errors and no classpath. |
| Python | pytest 9.1.1’s `_pytest` and Pluggy 1.6.0 from an existing worktree environment. Reported 78 files and 37,752 lines for `_pytest`, 8 files and 1,663 lines for Pluggy. |

Pin source digests, relative paths, toolchains, options and roots. Use a disposable evaluation workspace with identical policy-backed listing and reads for both arms. Exclude datasets and results from runtime imports. Register the corpus manifest, scoring rules and seed before resolver work. Log all scoring attempts in the ledger.

- **Python oracle.** Extract bound declaration identities from locked dev mypy semantic bindings and checked receiver types. Use pinned environment inputs, explicit empty config, isolated scratch and disabled corpus plugins. Mypy trusts annotations and covers the tested typed bindings.
- **Java oracle.** Extract JDK compiler Tree API bound elements and source positions from the pinned main sources. Run with `-proc:none`, no added classpath, disposable output and no project build. An absent JDK yields Java `UNRUN` and probe `INCONCLUSIVE`.
- **Extractor audit.** Enumerate independently every code occurrence of a sampled target's terminal name, then join oracle output. Count unbound or unidentifiable sites as `not scored`, including in the unscored-rate denominator. They earn no negative credit. Record missing or unsupported AST forms. Over **10%** unscored makes that language `INCONCLUSIVE`. CP1 reviewers inspect both extractors and joins. Per language, hand-check **20** random agreements and all disagreements up to **30**, using a registered random selection above that cap. Retain all disagreements, the audited subset and defects.

### Sample and comparison

Per language, build a stable frame of functions, classes and methods with an oracle-bound non-import use, grouping same-owner overloads as REFS does. Sample **200** targets uniformly without replacement using the registered seed. Use the combined corpus for Python. A smaller frame yields `INCONCLUSIVE`. Keep the sample for CP2. Report duplicate-name and full-sample results.

Run actual quoted `SEARCH "<simple-name>"` with ordinary rendering and caps, and REFS with the qualified selector. Compute rendered precision on distinct `(target, path, line)` rows. Exclude the target’s own definition lines, comment-only and string-only lines, and lines with the name only inside a longer identifier from SEARCH scoring. They still occupy slots in SEARCH’s 20-row cap. A remaining line is a hit if it contains a bound use of the target. A code line where the name binds elsewhere with no bound use of the target is a false match. Oracle-unbound candidates remain unscored. For REFS basis precision, compare exact occurrences and declaration identities before coalescing lines, allowing any declaration in the selected overload group.

Recall includes every oracle-bound use of the sampled target in the relevant denominator, including renamed aliases, unsupported syntax and skipped files. Count import uses separately. Break down non-import recall by type, static call, own-class, typed receiver and other. Report ambiguous, unresolved and unvisited cases, preserve unscored counts and explain every false resolved row. A zero prediction denominator earns no precision credit. Report sites resolved before the supertype guard and lost to it, by unread supertype, with their oracle agreement.

### Clear gain and measurement

The quantitative, sample and audit thresholds are **agent-selected** and freeze at plan approval.

| Gate | Required outcome |
|---|---|
| **(a) Precision by basis, per language** | Each basis needs at least **98%** on at least **100** scored resolved sites. Mask any other basis to `ambiguous` before (b) and (c). The gate passes if one basis survives. |
| **(b) Use recall, per language** | Resolve at least **60%** of the sampled targets' oracle-bound non-import uses after masking, by occurrence before byte clipping. |
| **(c) Answer benefit, per language** | For at least **20%** of the 200 targets, SEARCH has rendered precision **below 80%** or rendered non-import recall **below 60%**, and REFS reaches **at least 98%** rendered precision and **at least 60%** rendered non-import recall for the same target after masking. Score only what fits in the rendered results. Truncation affects the gate through recall. Count a target only if SEARCH also fails with its row cap lifted to 8 KiB. Report both counts. |
| **(d) Latency on Optimus** | At least **90%** of the registered Optimus runs, cold and repeat pooled, finish a complete scan within the **5 s** limit after listing. A run stopped by a limit counts as a miss. Report listing and end-to-end time separately. Time Hadoop `hadoop-common` under the same limits without a latency gate. |

Register **40** seeded queries per development tree from its definition inventory. Use guarded reads for each query in a fresh process and repeat in that process. Report pooled nearest-rank p95 after listing, cold and repeat results, peak RSS, timeouts, bytes, remaining files and bounds reached. Keep slow runs. Hadoop-scale results can be partial.

Inventory JVM/LSP and require identical deterministic REFS controls with and without the JVM available. Run both named Java negatives and Python parser and rebinding controls. `CLEAR GAIN` requires valid audited oracles, passing controls and all four gates. A valid miss is `NO CLEAR GAIN`. A missing or invalid required arm is `INCONCLUSIVE`. Model task completion stays **UNRUN, USD 0**.

### Stop after CP1

Time-box CP1 at **3 working days**. Retain partial evidence at expiry, finish checkpoint review, log the verdict and evidence digest in the issue, and wait for the operator. Recommend CP2 on `CLEAR GAIN`. Otherwise recommend probe-only closure and M7 if the operator adopts the skip. If M5b stays open, log the blocker and next decision. Method or scope changes need an approved successor. A failed CP2 rerun holds shipment and returns to the operator.

## Explicit Exceptions

Record both proposed #235 custody entries under the filing release.

| Exception | Owner |
|---|---|
| External Java types and class-file signatures, classpath discovery, language servers, more languages, dynamic dispatch, generated bindings and broader client/buffer coverage | #235 entry **M5b remainder and extensions**. |
| Persistent reference storage, whole-workspace graph, L2 repo-map/retrieval/impact/grounding and product delivery after probe-only closure | #235 entry **M5b remainder and extensions**. On a skip, the assigned implementer holds custody until a successor is assigned. |
| M7 project graph and Q&A | #235 entry **M7**, per ADR-053. |
| Static-import version defect, encryption, HLD/LLD refresh and measured paid-model outcomes | [#921](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/921), [#491](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/491), [#733](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/733) and [#248](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/248), respectively. |

## Tasks

Follow [AGENTS.md](../../../AGENTS.md) for TDD, evidence, ordinary hooks and checkpoint review. `P` means `uv run --no-sync pytest --no-cov -q`. For each code task, run focused checks red before implementation and green before its task commit.

### CP1 — Probe and operator stop · 3 working days

- [ ] **Task 1 — File and pin inputs.** Check approved bytes and assigned worktree against `CONTRIBUTING.md`. File one `kind:plan` issue under #235, add one issue-only live registry pointer to the consolidated backlog and one current row to `docs/README.md`. Record exception custody. Resolve prerequisites and pin corpus, environment, seed and scorer before resolver work. The registered scoring rules fix REFS row order (totals, resolved, ambiguous, unresolved), that precision counts `resolved` rows only, which sites the supertype guard affects, which Java declaration kinds enter the frame, and that CP2 keeps CP1's basis mask and fails if a shipped basis drops below gate (a). Once the operator rules on the skip, draft ADR-066 with exact decision provenance and the implementer decision, and update the decisions index. **Verify** `git status --short --branch`, `git rev-parse HEAD`, `git diff --check`, `P tests/unit/docs/test_open_work_pool_hygiene.py tests/unit/docs/test_docs_index.py` and readback of approved tracker changes. [ADR-022](../../decisions/ADR-022-github-issues-as-the-work-register.md)
- [ ] **Task 2 — Build and run the probe.** Add `tools/plan12_memory/m5b_probe.py`, two oracle extractors and a small candidate resolver through guarded listing and reads. Test owner attribution, the unscored ceiling, unbiased sampling, SEARCH exclusions and recall loss under clipping, REFS byte clipping, basis masking and the named controls. Run registered measurements and audit. Keep all results and attempt identities in `reports/plan12-memory-m5b/probe.json`. Run the checkpoint gate and apply the CP1 stop. **Verify** `P tests/unit/tools/test_plan12_memory_m5b_probe.py` and `uv run --no-sync python -m tools.plan12_memory.m5b_probe --phase probe --manifest <manifest> --output <report>`. Read back the verdict and operator disposition in the issue before CP2.

### CP2 — Product query · 3–4 working days, conditional

- [ ] **Task 3 — Integrate the proven resolver.** Put pure binding logic in `src/context_engine/resolved_references.py`. Reuse `IndexTools` callbacks and output bound. Wire selector grammar, FILE_READ, shared turn dispatch and one fixed prompt line. Test qualified and bare selection, overload grouping, spaced paths, ambiguous inheritance, parser failures, freshness and deadline coverage. Pin the one-time cached prefix change in `test_the_prefix_is_the_request_through_the_map_and_no_further`. Check stability across rounds with `test_each_indexed_request_names_the_same_prefix_as_rounds_change_what_follows` and absence with tools withdrawn. **Verify** `P tests/unit/context_engine/test_resolved_references.py tests/unit/context_engine/test_boundaries.py tests/unit/context/test_memory_tools_and_turns.py tests/unit/agent/test_directives.py tests/unit/agent/test_planning_loop.py`.
- [ ] **Task 4 — Reconcile inventories and qualify.** Check runtime launch/import closure for the module and transitive imports, including frozen Zed probe closure if reachable. Reconcile `tests/support/child_launch_inventory.py`, child-site and keyring inventories, the logging-surface audit and `tests/profiles.toml`. Inventory the evaluation compiler launch. Preserve default marker selection in `pyproject.toml` and `tools/testing/run_context.py`. Add a real `memory_m5b` acpx scenario for Chat and Agent with a scripted loopback provider. Check same-name decoys, citations, ambiguity, partial results and blocked reads. Use dedicated index Redis and independent acpx with the real Optimus process. Rerun Task 2’s scorer with `--phase delivery` on the production candidate with fixed inputs, seed and rule. Verify rendering applies the accepted basis mask. Log all results in `reports/plan12-memory-m5b/delivery.json`. **Verify** `P tests/unit/tools/test_run_context_child_sites.py tests/unit/tools/test_run_context_child_keyring.py tests/unit/tools/test_test_profiles.py tests/unit/tools/test_verify_plan996_logging_surfaces.py` and both released live tiers below.

```bash
uv run --no-sync pytest --no-cov -q -m requires_plan12_index_redis tests/integration/context/test_memory_index.py
uv run --no-sync pytest --no-cov -q -m requires_acpx tests/e2e/acp/test_acpx_runtime_scenarios.py -k memory_m5b
```

Any `requires_redis` selection uses live TimeSeries-capable Redis. Missing released live evidence holds CP2.

## Checkpoint and closure evidence

Run Ruff and a full default suite with coverage at each reached checkpoint on the exact Windows candidate. Bind each run and its evidence to source per [Plan 11.28](2026-10-02-plan-11-28-parallel-local-test-context-implementation.md), [#239](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/239) and [AGENTS.md](../../../AGENTS.md). Use WSL for platform-sensitive reproduction. PR CI covers Linux. `CONTRIBUTING.md:158–180`

```bash
uv run --no-sync python -m ruff check .
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json tmp/coverage/product-coverage-report.json --coverage-json tmp/coverage/coverage.json
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json tmp/coverage/coverage.json --gate-report tmp/coverage/product-coverage-report.json
```

Fable 5.2 High reviews first, then Codex provides one consolidated CLI review. Each invocation uses `codex exec -m gpt-6.2-sol -c 'model_reasoning_effort="high"' -s read-only`. Keep the owner’s log at `docs/superpowers/reviews/plan-12-21-review-checkpoints.md`. Bind post-suite fixes to their focused evidence.

| Closure claim | Evidence |
|---|---|
| Probe completed or stopped | `probe.json`, input/sample digests, all attempts, oracle audit, runtime controls, timing and operator disposition. |
| Product qualified | `delivery.json`, production scorer pass, focused and full-suite records, and real Redis and acpx receipts, tied to tested source. |
| Delivery merged | PR checks and actual-merge CI, tied to their respective SHAs, and issue readback. |

For probe-only closure, retain the verdict, leave CP2 unchecked, assign the remainder in #235 and record M7 next. For delivery, close the issue after actual-merge CI. In both cases, record ADR-066, audit current-state documents under AGENTS.md and archive the frozen plan byte-for-byte with approved registry and index updates.