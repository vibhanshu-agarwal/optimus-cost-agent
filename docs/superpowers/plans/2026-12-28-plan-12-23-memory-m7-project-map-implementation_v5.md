# Plan 12.23: Memory M7, project map with cited answers

File: docs/superpowers/plans/2026-12-28-plan-12-23-memory-m7-project-map-implementation_v5.md

Version 5 replaces version 4 (SHA-256 `87bf3acdc927fd2b6e45933033a198651dca28217c60597d7d419f8735608303`). The long check that version 4 asks for failed. In the second attempt at the CP1 timing below, version 5 sets how long the correction for lookups waits before Python collects by itself again, and allows one new long check. Everything else is version 4 word for word.

## Operator summary

Ask “What uses `src/context_engine/retrieval.py`, and which tests refer to it?” or “Why did ADR-069 add one-line context entries for Haiku 5.5?” Chat cites files, decisions and commits. `/map src/context_engine` is free and works without a model. Example line: `Tests  test_retrieval_and_pack.py imports retrieval.py`. The map covers saved files. Written summaries, issue text, call links and predictive context are outside this delivery.

| Decision | Recommendation |
|---|---|
| Free test passes when | The map shows at least 5 points more of the needed evidence than today's search, the gain is above zero at 95% confidence, and neither project gets worse. A miss stops the work, about 3 days in. |
| Paid test | 32 new questions, each asked three ways. The map must add at least 10 points to both correct answers and supported citations. About USD 4, stopped at USD 8. Haiku decides when to use the map. In simulation, a map that helped and hurt equally often (12% each) still passed about 1 time in 10. |
| Limits | Measured on Hadoop (15,586 files) and refused above 50,000. Each lookup ends within 250 ms. The page lists what it could not check, and search keeps working. |
| “Implemented” | Say “Recorded as delivered” only when a document says so and names the commit. Otherwise say “implementation not verified” and list the commits that name the decision. |

**Evidence 2 / 3 / 5**, **Build 3 / 4 / 6**, **Paid check 1 / 2 / 3** working days, low / likely / high. Total **6 / 9 / 14**, plus about 2.5 for planning and review. Approve the plan hash first. Each later step (filing, services, sealed questions, paid calls, publishing, turning it on) needs its own approval.

## Basis and requirements

Draft 7, Round 188, 2026-12-28. Reviewed source `06d5136ee8ee9f04fed5fc4aa7f43cee7ea3ffe1`, clean `agent/claude/m7-map-plan`. Operator confirmed Package A (“Yes, estimate them”, 2026-12-25) and this outline (“Start planning”, “Draft it”, 2026-12-28). Codex drafts, Opus 5.6 then Fable 5.2 review, the operator approves the SHA-256, Claude implements. ADR-067 requires keys first and the #491 check (`docs/decisions/ADR-067-memory-m7-first-plan-scope.md:54–56`).

PDF pins and requirements: `docs/superpowers/reports/2026-12-28-plan-12-23-requirements-inventory.md`. Companion SHA-256: `0fbed0e3a3a22b746974af89edc14eede8dc4722c32eb247253598fe5cff33e1`. Limits and marks below are agent-selected.

| A | Check |
|---|---|
| 1–3 Links, wording, zero provider calls | `test_links` |
| 4 Current evidence and omissions | `test_freshness` |
| 5–6 Citations, decision state, delivery | `test_map_answers` and CP3 |
| 7–8 RELATED and shared page | `test_map_surfaces` |
| 9 M3/M5a joins | `test_map_joins` |
| 10 Inert text; zero stored source, diffs or diagnostics | `test_map_boundary` |
| 11 Whole Hadoop on Windows/Python 3.14 | `scale.json` |

Names are test prefixes in the T3, T5 and T6 files.

## Design

```mermaid
flowchart LR
    F[Saved files and local Git history] --> M[Map built on a background thread]
    M --> V[Recheck and render one page]
    D[Saved decisions and local dependency facts] --> V
    V --> P[Free /map command]
    V --> R[RELATED in Chat]
    R --> C[Answer and citation check]
```

### Links and what a module means

Keep one-hop forward/reverse rows with kind, path, range and proof hashes. Use Python `ast` and shipped tree-sitter Java (`src/context_engine/code_index.py:174–192`); reuse probe cases (`tools/plan12_memory/m7_probe.py:147–300`).

| Kind | Words shown | Extract | Withhold |
|---|---|---|---|
| Membership | “Saved file in”; “declares package” | Relative parent for all files. Add Python import name, Java package and build membership where proved. | Unproved admission or owner. |
| Import | “Imports”; “import names this file candidate” | Explicit Python absolute/relative imports and Java type imports, including static owner. Markdown has no imports. | Dynamic/wildcard, ambiguity or unsupported layout. |
| Same-package Java type | “Names …; same-package candidate” | Type use and unique top-level declaration in checked package folders, including differently named files. | Possible shadow, duplicate or incomplete check. |
| Test | “Test imports” or “test names” | Python test folders or `test_*.py`/`*_test.py`, Java test roots or `Test*`/`*Test`, plus underlying proof. Markdown guides use document links. | Filename resemblance alone or failed proof. |
| Document | “Names … at …” | Markdown local links, exact paths, `path::symbol` or qualified Python/Java names with one owner. Keep heading and lines. | Ambiguous name, external URL, bad fragment or denied path. |
| Commit | “Commit … changed this path” | Git names across languages, first-parent merge delta, recorded add/delete paths. | Changed HEAD, expired proof or denied page path. |
| Issue / plan / decision ref | “Mentions …” | Explicit issue IDs/URLs, Jira keys, plan and ADR IDs in Markdown and commit subjects. Code joins through those sources. | Ambiguous namespace or source; zero issue-body fetches. |
| Decision | “Index says”; “record says”; “replaces [scope]” | Markdown status and supersession rules below. Code joins through a proved reference. | Unproved field; show competing valid sources. |

Python module means a `.py` or package initializer under root/`src/`, with a proved chain for relative imports. Java package means a declared name within a build module/source set under conventional `src/main/java` or `src/test/java`. Maven/Gradle module means the descriptor's build-project directory. `/map <folder>` selects a unique build module there, else its proved package, else the folder. Stop membership at nested build boundaries. Show members, dependencies both ways, tests, documents, decisions and recent commits. Links assert zero call or test-coverage claims.

### Build, refresh and limits

Use one coalescing background thread like the catalogue (`src/optimus/context/memory_session.py:443–490`). Sessions share one generation per active workspace. First enabled attachment starts it; process restart or workspace switch rebuilds. ACP does no parsing and never waits for the build. Use the existing off-loop read pattern for bounded lookups (`src/optimus/acp/spec.py:1648–1655,4019–4028`). The CP1 harness and CP2 adapter share `context_engine/project_map.py`. Zero host/Gateway imports in the core, index rebuilds, persistence or provider calls.

| Bound | Behavior |
|---|---|
| 50,000 admitted files, 12,000 folders, 400,000 edges, 512 MiB parsed text/generation, 2 MiB/file | Above file cap show “This project is too large for the map (N files; limit 50,000)”. Show a lower bound if census times out. Identify other caps and keep search available. |
| Build stops after 10 min, refresh after 60 s (CP1 marks are tighter) | Show “Map building” or previous rechecked rows with scan time. Drop late or superseded work. |
| History 2,000 reachable commits, 16 MiB, 180 s | Independent of source readiness. A Git child in the shape of `_git`, whose 10 s limit is too short here, started first and collected after the source map, with fixed read-only args and capped output. State range/truncation. No rename detection or diffs. `src/optimus/context/memory_workspace.py:30,43–61`. |
| 64 nodes incl. seed, 256 candidates, 48 proof reads, 8 MiB proof, 8 KiB rendered, 250 ms wall | One hop. Show omissions, discard late work and honor cancellation. |

Refresh lists admitted file sizes and mtimes plus folder mtimes. Reparse changed files and publish hashes with captured HEAD. Known saves, renames and HEAD changes ask for a refresh. So do a withheld row, and a Chat turn or lookup when the scan is over 60 s old, which finds edits made outside Optimus (2.7 s to list and compare Hadoop). One runs at a time. After it ends or fails, age and withheld rows wait 60 s. Model and strategy switches ask for none. Refresh policy using `FilePolicy` (`src/optimus/guardrails/file_policy.py:116–158,171–252`).

Lookup directly stats all admitted folders and lists folders owning the candidate names, including Java peers and relevant policy/descriptor inputs. Differences in names, sizes or times withhold affected rows and request refresh. Hash only files behind rows about to be shown, with fresh policy reads. Withhold known unsaved, denied, unreadable or changed-HEAD evidence. Report reverse discovery as “Verified matches from the scan at …”. A miss names the scope searched. Unit-test slow reads and timeout.

Residual: a link added by an edit Optimus did not see appears after the next refresh. An edit that preserves size and mtime can leave a name claim wrong until restart. A shown link's own files are always hashed.

### Decisions and joins

| Evidence | Predicate |
|---|---|
| Project ADR | Find Markdown tables with `ADR` or `Decision`, local record links and `Status`. Recognize ID headings and `Status:`, `**Status:**` or `**Status.**` near the top. Show the status words as written, with any qualifier (this index uses Proposed, Accepted, Accepted-with-open-items, Deferred and Superseded), and keep partial scope. Unique index status wins. Show conflicting headers, disputed indexes or header-only status. Show scope if no index/records. `docs/decisions/README.md:382,436,449–452`. |
| Recorded delivery | A tracked, admitted Markdown sentence or table cell must match `<decision ID> is\|was <implemented\|delivered\|shipped> at\|in <commit ID>`, allowing Markdown formatting and terminal punctuation. The commit must resolve uniquely and be reachable from captured HEAD. A sentence with a negation, future or conditional word does not count. Nor do `merged` and `landed`: all five such matches here describe the record's own merge. Show every qualifying sentence. Recheck document hash and HEAD. Quote the sentence under “Recorded as delivered in <document>, commit <id>” with both citations, else “implementation not verified”. Either way list commits whose subject names the decision. |
| M3 | Join confirmed servable `kind=decision` by the verified `file:<path>@<digest>` in `MemoryEvent.lineage`, with current scope, branch and version. Expose only surviving item/version/path proof. A failed pin suppresses the join. A decision saved without a pin (`/memory switch-on` saves none) joins by an exact admitted path in its statement, shown as “mentions”. **#491 is unnecessary**. Read active rows only, with zero archive access or schema changes. `src/context_engine/memory_contracts.py:96–106,162–193,273–300`; `src/optimus/context/memory_serving.py:168–185,198–211,236–299`; `ADR-053:36–42`. |
| M5a | Reuse local Maven/Gradle/uv inventory readers for module pages. After it publishes the source map, the map thread reads each module's local inventory. Serve it only while every file the reader consulted, or found missing, is unchanged, else “dependencies not read yet, use /deps”. `dep:<name>` lists the modules that declare or lock that exact library. Distinguish declared, locked and incomplete evidence. Zero native resolution or public lookup. `src/optimus/context/dependency_service.py:591–686,1040–1057`. |

### RELATED, /map and citation check

`RELATED <relative-file-or-folder>` or `RELATED dep:<name>` follows the LLD §4B.1 path rule: double quotes only around a path that holds a space. Chat-only, in the whole-reply grammar with SEARCH, OUTLINE, SYMBOLS and LIST, with existing validation, batch and round limits. Reject globs, URLs, absolute paths and mixed prose. `/map <folder>` or `/map dep:<name>` renders the same page from one text block before admission like `/deps` and `/why`. Disabled/malformed commands get local status or usage. Zero model calls, conversation turns, workspace writes or changes to `/why`. `src/optimus/agent/directives.py:103–108,171–203`; `src/optimus/context/index_tools.py:19–42,75–77`; `src/optimus/acp/spec.py:2346–2363`.

Cite `[file:path#Lx-Ly]`, `[file:path]` (membership), `[section:path#Lx-Ly]`, `[decision:path#Lx-Ly]`, `[commit:full-id]` and `[memory:item@version]`. Canonicalize/escape paths. Record actual dispatched row identities, scope and versions after fitting and trimming, including existing tool/search locators. Flag malformed, absent, unserved, obsolete or out-of-range citations in the shape of `check_citations`. The host checks what was shown. CP3 checks whether it supports the claim. `src/optimus/context/memory_serving.py:345–380`; `src/optimus/acp/spec.py:3410–3426`.

## Evidence

Plan 12.22 pins are Optimus `cead47700cde05d120599885a14171b60f5a9ff1` and Hadoop `9d50c6884666e794e45102260a4017bb31802e1b`. Q&A uses `hadoop-common` with its admitted related sources. Scale uses all Hadoop (`reports/plan12-memory-m7/manifest.json:79–88`).

**Keys first.** Independent Codex authors write CP1 80 (40/repo) and CP3 32 (16/repo), each balanced across structure, reverse links/tests, decisions/history and dependencies (in CP1, between project modules only). Use distinct changes/evidence families, including scoped absence. Fable checks 2–4 atoms per key, equivalents, locators and forbidden claims. Freeze key digests before candidate work. Claude sees eight separate practice prompts. Fable keeps sets outside implementer access and opens each once on its own approval after the run freeze. A leaked key or invalid run is inconclusive, with no automatic replacement or rerun.

**CP1 paired free.** B uses actual shipped ADR-069 Haiku search and tools, C the same plus RELATED. Use the live dedicated Redis index and capture actual rendered packs. Both run SEARCH on prompt terms, OUTLINE on first named or top eligible file, then SYMBOLS on first identifier or LIST on its folder. B's fourth call is LIST on parent or OUTLINE on the next file. C substitutes RELATED with the first explicit or first eligible path from shared calls. No seed keeps B's call. Eligible means admitted and indexed. The rule reads only the prompt and tool output. Ties use canonical path. Misses consume the slot. Use 8 KiB/result and 32 KiB retained/four rounds, existing tool/turn clocks, no backfill. Same pack and budgets. `src/optimus/context/index_tools.py:19–25`; `src/optimus/agent/index_turn.py:23–24,159–173`; `ADR-069:35–42`.

Score rendered required atoms per question. Report B-only losses, C-only gains, bytes, calls and time by type/repo. Pass at **≥+5 points**, equal project weights, one-sided 95% lower bound >0 (20,000 paired evidence-family resamples within project, seed 1223), neither project down, zero stale/denied/wrong-scope rows. In 3,000 simulated runs the rule passed 0% at 5% helped/5% hurt, 77% at 20%/3% and 100% at 35%/3%. A miss stops CP2.

**CP1 scale.** Record native Windows/Python 3.14, hardware/filesystem, versions, pins and >1 million admitted Java lines. Five starts with empty map memory, no deliberate cache warmup before the first. Report cache state. Time start to source publication (≤120 s each) and history (ready or explicitly truncated by 180 s). Five warm refreshes each for save, add-importer and rename. Measure change to expected publication (≤15 s each). Run 100 fixed warm lookups (p95 ≤200 ms and ≥95% return expected eligible evidence) and 20 during build/refresh. Every lookup ends within 250 ms. During builds, with a second parsing thread standing in for the search index build, measure asyncio 5 ms sleep wake delay from each requested wake time: p99 ≤50 ms and worst ≤250 ms.

Read the kernel's `PeakPagefileUsage` of the harness process once, at its end. Its growth over a second fresh process with the same schedule and stand-in thread but no map must be ≤384 MiB. Run the history command once under the harness and report that Git process's own peak separately. A missing peak invalidates the pair. `tools/plan12_memory/m5b_measure.py:276–292` declares the structure but returns the working set, so add a reader.

**CP1 scale, second attempt.** The timing of 2026-12-29 (attempt `2026-12-29T16:16:47.012908+00:00 56512`, code `ebe1e27`) is a miss: one change took up to 16.4 s, and 15 s are allowed. Every other mark was met. The operator allows one second attempt. For this one miss, this paragraph goes before the row “CP1 miss/invalid” below. After the second attempt that row holds.

- The first trial of this attempt (2026-12-29, code `488a4a1`) stopped it: the slowest lookup took 253.4 ms, and 250 ms are allowed. Every change took at most 10.52 s and every other mark was met. The operator allows one correction for it, the second point below. That trial is kept apart from the two new ones.
- What may change: `FilePolicy.names()` gets faster. Names, their order, the count of unlisted folders, refusals, opened files and the policy revision stay the same. Every scan still checks and validates the ignore files that apply afresh, in today's order, and reads none below an excluded folder.
- What may change too: while `ProjectMap.lookup()` runs, Python's automatic cyclic garbage collection is held back and threads take the short turns that a lookup already gives them, in the whole process, so for a scan and any other thread beside it too. One collection can take more than half of a lookup's time. Reference counting and explicit collections go on. The rules by which a lookup checks its rows and writes its page and its time limits stay the same. Which rows are checked in time can change. One waiting thread, started by the first lookup, sets both back as they were: no earlier than 20 ms after the last lookup has ended, cancelled ones and exceptions included, and only while none runs. It first tries to set the turns back, then waits at least 200 ms, then tries to set the collection back. A setting that something still asks for stays: turns can stay short through a whole scan while the collection goes back. A scan keeps its own short turns. If that thread cannot start, or ends with this still to do, both are set back as soon as no lookup runs. So a pause mostly comes after the answer. It does not go away, and one can still begin just before a lookup takes its hold. Lookups that overlap or follow each other within 20 ms can put both off without end, and the collection alone those that follow each other within about 220 ms, so CP2 must limit that time for both settings, and test the limit, before Chat or `/map` can use the map. Version 3 set the collection back at the lookup's end (`25ca878`). No trial of that ran: in Claude's studies a collection could still start just before the end, and 3 of 2,400 lookups took over 250 ms. Version 4's code (`7708c94`) waited 30 ms between the two tries, a figure that the plan did not name.
- The long check of version 4 (2026-12-30, code `7708c94`) failed. Two automatic collections, of 62 and 43 ms, began inside a lookup; both lookups ended within 250 ms. The record fits this course: each lookup began just as the turns went back, lost its turn before it could take its hold, and was still without one 30 ms later. It does not prove when the turn was lost or came back. Three other lookups took 250.9, 253.7 and 275.0 ms with no such collection beside them, on a computer in use. The operator allows one further correction, the 200 ms above, and nothing else in the guard changes. In Claude's studies of the guard alone, no lookup waited longer than 42 ms for its hold with 100 or 200 ms, in 22,488 lookups at that moment. In the blocks that were measured there, the collection was never seen to go back, so they do not show that this is safe at the new moment. The new long check must meet its marks with the new pauses.
- What stays: the marks, the pins, the workload, the timing tool, the scoring and the sealed questions. The second parsing thread runs beside the timed changes too, as in the first attempt.
- Before the first new trial, and once `m7_map_free.PLAN` and the manifest's plan digest are those of version 5, the corrected and reviewed code passes a long check, by the timing tool's own clock and beside its second parsing thread: 30,000 lookups over the 100 targets in the tool's order, half in batches of 100 without a pause, half with pauses of 0 to 240 ms, and both settings must be seen set back in the longer ones. The thirteen pauses are 0, 2, 10, 20, 21, 22, 23, 30, 40, 221, 223, 240 and 240 ms. The first nine are those of version 4's long check; those of 20 to 23 ms reach the moment that failed. The lookups during ten rescans come on top. It is a stress test and gives no probability of passing. It passes if no lookup takes over 250 ms, no automatic collection of over 20 ms overlaps a lookup, one that crosses its start or end included, both settings are seen set back in at least 1,000 of the about 4,600 pauses over 200 ms, both are back within 1 s of the last lookup, and the record is whole.
- The long check may run while the computer is in use. A first run that did not begin under the start conditions of the trials below is repeated once, under them and with the same code and workload, only if its record is whole, both settings were seen set back in at least 1,000 of those pauses, and its only fault is one or more lookups over 250 ms that no such collection overlapped. After any other failure, a failure of a first run under those conditions, or a failed repeat, no trial starts and the operator decides. Version 5 allows one new first run after the failure named above, and at most that one repeat. If code that affects the measurement changes after a long check, that check no longer counts, and another needs a decision of the operator. If an automatic collection of over 20 ms overlaps a lookup again, across its start or end included, this guard gets no further correction in this attempt.
- Beside the result of CP1 stand the failed long check of version 4 and, from the new one: the longest time with collection held back and the growth of memory in it, how long setting back took, the collections after answers, and the late pages and expected rows shown. The timing's wake delays are those beside starts and changes; that is said too.
- Two trial runs of the corrected code come next, once `m7_map_free.PLAN` and the manifest's plan digest are those of version 5. They use the timing tool's own workload, are written outside `scale.json`, and are kept. Both must finish, meet every mark, and show each of the 15 changes at or below 12.0 s at its latest time. A started trial that misses any of this, is invalid or does not finish ends CP1 as evidence only, without another correction. A trial never counts as the pass. The trials are of the code that is frozen. If code that affects the measurement changes after them, they are run again.
- The final timing comes last. Before it, on the same reviewed and frozen code, the full Windows suite, the live test and the practice comparison must have passed. If code must change after it, the operator decides.
- Trials and final timing start only with 8 GiB of RAM and 16 GiB of commit free and the computer under 20% busy over one minute. Load, free memory and disk reads are recorded during the run. They excuse no result.
- A second timing that misses, is invalid or does not finish ends CP1 as evidence only. Nothing is repeated by itself.
- The first miss, the stopped trial and the failed long check stay on record and are named in the operator's decision to open the sealed questions. That decision is separate. This paragraph does not release them.

**CP3 real Chat.** Fresh session for each question/arm, balanced frozen order: T tools alone, S plus shipped search, M plus RELATED. Haiku 5.5 on real loopback Gateway, same instructions and shipped limits except search ablation and map availability. Model chooses all tools within four rounds and final answer call. Record RELATED calls/misses, use on eligible questions, displaced evidence and round exhaustion. `src/optimus/agent/runner.py:2380–2397,2445–2472`.

A script scores shuffled replies by sealed aliases and exact locators. Fable 5.2 judges only what it cannot match, with citations masked and the arm hidden. Unclear counts as wrong. No paid grader. Correct requires all required claims and zero material false claims. Citation mark is the fraction of required atoms with an exact served source that supports them. Report all arms by type/repo. M beats S by **≥10 points on both marks**, neither project worse on either, zero invented/out-of-turn citations, stale/denied rows or false status/delivery claims in M. With independent binary flips and marks moving together, 32 questions pass 10% of the time at 12% better/12% worse, 44% at 20%/10%, 79% at 30%/10% and 97% at 35%/5%, before safety gates.

Expected **USD 3.94** = 32 × 3 × 2 requests × (30,000 input × USD 0.625/M + 700 output × USD 2.50/M). Requests and tokens are assumptions. USD 0.625/M budgets cache writes above the USD 0.50/M input price. Reserve two route attempts before each send, including tool follow-ups, against settled spend plus worst admitted tokens and tariff. Reconcile Gateway receipts before the next send. Refuse above **USD 8**, or on unknown cost/tariff or attribution failure. After the first four questions in every arm (12 turns), stop and report if their average cost projects the whole run above USD 8. The guard is evaluation-only. `src/optimus_model_policy/defaults.yaml:37–40,48–68`; `ADR-069:37–39,51–57`; `tools/plan12_memory/m2b_paid.py:69–96,295–304`; `src/optimus_model_policy/binding.py:245`.

| Result | Disposition |
|---|---|
| CP1 pass | Report free gains/losses and scale limits. Seek CP2 approval. |
| CP1 miss/invalid | Evidence only, keep ADR-069. No product surface. Redis via Gateway after a scale miss is a separate decision. |
| CP2 pass | Candidate stays off for CP3 decision. |
| CP3 pass | Report all marks, calls and spend. Publication and launch activation need distinct approvals. |
| CP3 miss/incomplete/held | Map stays off. Report why and keep shipped search. Browse-only shipment needs its own decision. |

## Prerequisites

| Prerequisite | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|
| Pinned source and ADR-069 baseline | yes | Claude | — |
| Native Windows/Python 3.14 | yes | Operator | — |
| Hadoop snapshot | yes | Operator | — |
| Free memory and load for the timing (8 GiB of RAM, 16 GiB of commit, under 20% busy) | no | Operator | Merely unauthorized. The operator decides what is closed. |
| Optimus evaluation snapshot and the local embedding cache | yes | Claude | — |
| Dedicated index Redis started | no | Operator | Merely unauthorized. |
| Isolated Gateway started | no | Operator | Merely unauthorized. |
| acpx version/setup | unknown | Operator | Merely unauthorized. Check in T1. |
| Zed setup | unknown | Operator | Merely unauthorized. Check in T1. |
| Scoped keyring action | no | Operator | Merely unauthorized. |
| Haiku route, prices and receipt setup | unknown | Claude | Merely unauthorized. Check in T1 and prove in T7. |
| Map core and host binding | no | Claude | Genuinely absent. T3/T5/T6 deliver them. |
| Sealed independent keys | no | Codex authors/Fable | Genuinely absent. T2 writes and seals them. |
| Plan and action approvals | no | Operator | Merely unauthorized. |

## Tasks

Write failing tests first. From the worktree in Git Bash, define the command shortcuts once:

```bash
P() { uv run --no-sync pytest "$@"; }
M() { uv run --no-sync python -m tools.plan12_memory.m7_map "$@"; }
```

### CP1 — Evidence

- [ ] **T1 Preflight and file.** Resolve each unknown above. After SHA and filing approvals, create one `kind:plan` issue under #235, issue-only registry pointer, `docs/README.md` row, and ADR-070 with exact operator choices/turn references. Recheck the next free ADR at filing. Verify GitHub readback and `P tests/unit/docs/test_open_work_pool_hygiene.py`.
- [ ] **T2 Keys.** Write, check and seal both sets first. Verify `M keys --validate-manifest` and Fable's receipt.
- [ ] **T3 Core and scale.** Harness uses `context_engine/project_map.py` for links, history, refresh and decisions. Classify its Git and harness launches before CP1's suite. CP1 adds no product surface. Verify `P tests/unit/context_engine/test_project_map.py tests/unit/tools/test_plan12_memory_m7_map.py` and `M scale --platform windows --python 3.14 --repeats 5`.
- [ ] **T4 Free comparison.** Check pack parity and service identity before opening. Verify `P --no-cov -m requires_plan12_index_redis tests/integration/memory/test_m7_map.py` and `M compare --sealed --once`. Read both verdicts.

### CP2 — Build

- [ ] **T5 Bind measured core.** Add refresh triggers and the M3/M5a joins. Rerun T3 scale only if the measured path changes. Verify `P tests/unit/context_engine/test_project_map.py tests/unit/context/test_project_map.py tests/unit/context/test_memory_serving.py`.
- [ ] **T6 Bind disabled launch and surfaces.** Add RELATED, `/map`, cancellation and citations. Reconcile launch/import and Zed probe closure, existing Git child/helper site, Plan 9.96 logging surfaces, test profiles and specific exception sites. Verify `P tests/unit/acp/test_map_command.py tests/unit/agent/test_map_tools.py tests/unit/acp/test_launch_gate.py tests/unit/tools/test_probe_p11_zed_session_load.py tests/unit/tools/test_run_context_child_sites.py tests/unit/tools/test_verify_plan996_logging_surfaces.py tests/unit/tools/test_test_profiles.py tests/unit/tools/test_tracked_repository_files.py`.

### CP3 — Paid answer check

- [ ] **T7 Dry/live checks.** Verify bound launches, cancellation, real acpx process, Zed rendering, zero model traffic for `/map`, cap refusals and receipts. Verify `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `P --no-cov -m requires_acpx tests/integration/memory/test_m7_map.py`, `P --no-cov -m requires_zed tests/integration/memory/test_m7_map.py` and `M paid --preflight`. The index tier uses real dedicated `P1210_INDEX_REDIS_URL` (`pyproject.toml:79,87`).
- [ ] **T8 Paid run.** With separate call and opening approvals verify `M paid --sealed --once` and reconcile report and receipts. Activation needs separate approval.

**Each checkpoint.** Run `uv run --no-sync ruff check .`. For changed product code, run one native Windows full suite with coverage:

```bash
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json tmp/coverage/product-coverage-report.json --coverage-json tmp/coverage/coverage.json
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json tmp/coverage/coverage.json --gate-report tmp/coverage/product-coverage-report.json
```

Follow Plan 11.28/#239 and one coverage writer per worktree. Linux uses PR CI. Reproduce platform-shaped failures on the alternate OS. Fable 5.2 then one consolidated `codex exec -m gpt-6.2-sol -c 'model_reasoning_effort="high"' -s read-only` review.

**Records and approvals.** Manifest and `free.json`, `scale.json`, `product.json`, `paid.json` under `reports/plan12-memory-m7-map/` bind source, commands, dependencies, exits and hashes. Retain all attempts, skips and UNRUN rows. Separate approvals for filing/GitHub writes, acquisition, containers/services, each sealed opening, acpx, Zed, keyring writes, paid calls, push/PR/merge, activation and cleanup. Claude maintains the checkpoint log and audits current docs and issue/registry before closing and merge.

## Explicit Exceptions

| Exception | Owner |
|---|---|
| Written module summaries, topic groups, issue/comment bodies, persistent map and FalkorDB/Neo4j comparison | #235 **M7 map and Q&A** |
| Predictive context and its plan placement | #235 **Predictive context** |
| Model-written links, multi-hop expansion, long-run co-change, hosted/code-aware embeddings and open-editor signal | #235 **M7 deferred extensions** |
| Everyday search changes, reranking and pack tuning | #235 **M7 search follow-ups** |
| Call links and semantic symbol resolution | #235 **M5b remainder and extensions** |
| Archive encryption | #491 |
| Phase 1 working-agent sign-off | Plan 9.6 release gate. #235 **M7 map and Q&A** owns this slice's evidence. |

## Options considered

| Option | For | Against | Disposition |
|---|---|---|---|
| Separate process | Isolates CPU/faults | One thread mapped Hadoop's 12,114 Java files in 41 s at 123 MiB peak, delaying the loop 26 ms p99, 90 ms worst | Not recommended. Measured thread fits. |
| Index import records | Already available | Measured 82.8% recall, 88.0% precision | Not recommended. Use source. |
| Rehash Java peer files | Catches preserved metadata | 39 folders exceed 48 reads, holding 26% of Java files | Not recommended. List peer metadata. |
| Count “merged” as delivered | Finds five more decisions | All five sentences describe the record's own merge | Not recommended. It would claim work that was not shown. |
| Fixed tool order in the paid test | One answer call per question | Cannot show whether Haiku asks for the map | Not recommended. Use real Chat turns. |
| Rebuild per session | Simple lifetime | Repeats Hadoop build | Not recommended. Share map. |
| Redis or graph store now | Persistent reuse | New storage work | Not recommended before a measured miss. |
