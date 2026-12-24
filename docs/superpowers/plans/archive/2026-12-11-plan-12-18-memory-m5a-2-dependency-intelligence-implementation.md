# Plan 12.18: Memory M5a-2, dependency intelligence for Gradle and uv, project impact, grounding, and M5a requalification

File: docs/superpowers/plans/2026-12-11-plan-12-18-memory-m5a-2-dependency-intelligence-implementation.md

## Operator summary

Add Gradle and uv dependency answers, show which project modules, settings and tests a change could affect, and check the evidence behind file overwrites. Optimus will download JARs from Maven Central through the Gateway for impact analysis. One fresh gold covers Maven, Gradle and uv. Full reactor resolution, arbitrary repositories, build-tooling analysis and application runtime loading remain outside this plan.

| Decision | Disposition |
|---|---|
| Pickup and scope | **Decided.** Start M5a-2 now as Plan 12.18, before M5b. Fold in requalification and the named follow-ups. |
| Maven paths, #870 | **Open, operator.** Show only what Maven resolves **(recommended)**, show every path it sees, or show what Maven resolves and list the other paths. |
| Estimate | **Open, operator.** Fold-in was chosen on “about 3–5 days, to roughly 13–21 in all”. Revised total is **15–24 working days** with nearest occurrence, plus **2–4** for every occurrence or the separate path list. “Checklist only” remains the alternative at **9.5–17 days** before shared verification savings, with requalification deferred. |

Three checkpoints cover adapters and repairs, impact and evaluation, then live verification and qualification. One pilot round over a small public mirror set widens the quoted “one public mirror case”. It covers every scoring gate and all three ecosystems before any gold is spent.

1. Approve both document hashes and filing. Decide #870 and the revised estimate.
2. Release downloads, public captures, the JAR and release-note routes and each native recipe as applicable. Native runs use tool offline flags with no OS network block.
3. Release each container, Gateway or credential step, acpx, optional Zed and any keyring write separately. Paid calls default to **UNRUN, USD 0**.
4. Approve the new gold digest, then release its one opening separately.
5. Authorize publication and merge.

## Authority and baseline

Baseline: main `0f98a9f404f2993965919d35e0a4fe2471e9b002`. Plan 12.17’s outcome: [closure record](../../../reports/plan12-memory-m5a/closure.json), [ADR-060](../../decisions/ADR-060-m5a-not-qualified-case-4-attributed-to-gold-convention.md) and the [#235 handover](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235#issuecomment-7600960190). [ADR-061](../../decisions/ADR-061-memory-m5a-2-scope-and-requalification.md) records the scope decision. Apply ADR-031, ADR-053, ADR-056 and ADR-025.

| Governing input | Verified SHA-256 |
|---|---|
| [Memory design v4 §8](../specs/2026-10-22-plan12-memory-design_v4.md) | `708e0e7831f6d4c56b5f6442cd37c4e02eecffd2659db04f3e6a6b1c54506ff9` |
| Discovery v12, §§7, 15, 16.5–16.8, 16.14 C1 and 16.15 | `33670c6b84aceccd629437c14f03609ba4293d70cde95b242dd93a2b0ad4fb14` |
| Plan 12.17 v2 (archive), handover at line 46 | `6162f2ad12c49d7080dd73b9496e1a3e067b8a2cbb7e09394233f6b7eb969f9f` |

| Inspected seam | Source |
|---|---|
| Guarded reads, Maven model, nearest-first, typed results | `src/optimus/context/dependency_service.py:85,237,362`, `src/context_engine/maven_model.py:324`, `src/context_engine/dependency.py:554`, `src/context_engine/dependency_evidence.py:641,855` |
| Attested run, routes, PyPI/OSV seams, `/deps` | `src/optimus/context/dependency_client.py:99,191`, `src/optimus_gateway/dependency_routes.py:117,228,389`, `src/optimus_gateway/tool_providers.py:192,446`, `src/optimus/acp/spec.py:1653` |
| Fetch hosts, 1 MiB and 4 KiB caps, `.sha1` parser. No deps.dev host. | `src/optimus_gateway/dependency_fetch.py:29–35,97,294`, `src/optimus_security/dependency_policy.py` |
| Imports, grounding, raw-evidence digest, stored application | `src/context_engine/code_index.py:219,272`, `src/optimus/context/memory_session.py:1060`, `src/optimus/agent/planning_loop.py:2320`, `src/optimus/agent/runner.py:1482,2644` |
| WRITE has no expected digest. EDIT has one. | `src/optimus/agent/tools.py:189–218`, `src/optimus/tools/mutation_tools.py:83–114` |
| TEST path (pytest-only parser/validator) and `run_bounded` without cwd or env | `src/optimus/agent/directives.py:554`, `src/optimus/guardrails/command_safety.py:113,196`, `src/optimus/agent/tools.py:227`, `src/optimus/tools/mutation_tools.py:424–459`, `src/optimus/runtime/process_tree.py:77–87` |
| Evaluator pins: manifest, contract, heads, deferred case 3, waivers | `tools/plan12_memory/m5a_evaluate.py:48–49,171–181,3183–3188,3502–3518` |

## Design

### Dependency operations

Reuse Plan 12.17’s launch proof, disclosure, quotas, cancellation, indexed access, prompt isolation and receipt, and its eight read-only operations across indexed inclusion, `DEPS:` rounds and `/deps`. Require a selector when ecosystem, module or target is ambiguous. Bind newly dispatched inputs and observations to the receipt and preserve local revalidation at approval. Use C3’s current baseline policy. Each result states its origin, scope, freshness and coverage.

Every item carries a basis label, `declared`, `estimate`, `lock`, `published` or `native`, in the typed result, the model-facing text and `/deps`. `native-only` needs a matching approved native report. Otherwise the answer is `unknown`, even when lock or declaration facts are shown. A report matches when its manifest, effective-settings, target and tool digests equal the answer’s.

| Operation | Maven | Gradle | uv |
|---|---|---|---|
| `deps.inventory` | estimate | lock versions by configuration, declared, native-only graph | lock |
| `deps.why` | estimate | native-only | lock |
| `deps.conflicts` | competing requests, winner estimate | native-only | unknown for resolver history |
| `deps.compat`, `deps.advise`, `deps.lookup` | declared, published | declared, published | declared, published |
| `deps.diff` | estimate | native-only graph | lock for comparable locks, unknown for an unlocked graph |
| `deps.advisories` | identities with observed replies | lock identities with replies, graph coverage native-only | lock identities with replies |

A matching Maven tree JSON report upgrades Maven `inventory`, `why`, `conflicts` winners and advisory graph coverage to `native`, and a Gradle resolution report every Gradle native-only cell. `diff` is `native` only when both sides have matching reports. Otherwise each side keeps its own label. The compile and uv import recipes confirm only that check’s compile or import, never a graph answer.

**Gradle.** Scan admitted Groovy and Kotlin literals and the standard catalog with bounded input, nesting and output. Support literal modules, platforms/BOMs, constraints and catalog aliases. Mark dynamic declarations, convention logic and unsupported syntax unresolved. No new grammar wheels. The Maven walker never runs on Gradle. [Gradle dependency locking](https://docs.gradle.org/current/userguide/dependency_locking.html)

**uv.** Read `pyproject.toml` and the universal `uv.lock` for an explicit workspace member, Python and platform marker environment, groups and extras. Preserve normalized name, version and source, marker forks and per-edge extra context. Unknown targets, ambiguous forks, stale locks and unsupported sources keep a visible frontier. Add `packaging` as a direct runtime dependency with the dependency audit and frozen-lock update, and use its marker and version semantics. `Requires-Python` is a constraint. Support and recommendations need their own evidence. Reuse the PyPI and OSV seams through the attested policy path. Prove private denial, provenance and separate graph/advisory coverage before widening sends. [uv lockfile](https://docs.astral.sh/uv/concepts/projects/layout/#the-lockfile)

### Maven path decision

Real offline Maven corroborated the product on old case 4. The one-bit check matched the old gold only under every-occurrence expansion. [#870](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/870) · [Maven oracle](../../../reports/plan12-memory-m5a/case4-maven-oracle-tree.txt) · [One-bit check](../../../reports/plan12-memory-m5a/case4-one-bit-check.json)

| Option | Consequence |
|---|---|
| **Show only what Maven resolves. Recommended.** | Keep nearest-first expansion within the static subset and its estimate label. The graph oracle is real offline Maven’s tree, with the projection and coverage stated. |
| **Show every path it sees.** | Expand bounded occurrence states with path-local exclusions, effective scope and cycle stops, labelled apart from native winners. Explicit frontier when capped. **Add 2–4 days.** |
| **Show what Maven resolves and list the other paths.** | Keep the nearest graph and list omitted occurrences in a labelled `deps.why` section. Score the graph against offline Maven and the other paths against separate source-derived expectations. **Add 2–4 days.** |

### C1 impact and the JAR route

Add a typed impact section to `deps.advise`, shared by both views. Compare changed artifacts’ class/package inventories and Spring configuration metadata to admitted Java imports, module membership, properties/YAML and test imports. Verify index candidates with guarded reads or coherent typed facts. Report ambiguity, truncation, stale generations, missing JARs and unclassified inputs as coverage limits. It describes static use and affected tests, not runtime reachability or executed tests.

Add one closed route for the main JAR of one admitted public Maven coordinate per request. The Gateway builds the artifact and `.sha1` sidecar paths under fixed `repo1.maven.org` through the existing guarded `destination()` path. The caller supplies no URL or filename. Admit exact release versions only, refusing ranges, `SNAPSHOT`, `LATEST` and `RELEASE`. The sidecar must parse under `sha1_sidecar` and match the bytes. A missing, malformed or mismatched sidecar refuses. This route alone gets its own attempt timeout and the **32 MiB** cap. Other routes keep 3 s and 1 MiB, and the sidecar the **4 KiB** cap. Task 1 confirms fit against the released set and pins the attempt timeout from a measured cold fetch of the largest artifact. Each attempt reserves a send under the run quota. Compute the SHA-256 and read the archive in memory, never extracting or loading it, with bounded entries and metadata expansion.

Cache bounded verified facts, never JAR bytes, as shared-immutable entries in **`odeps:` on tool-state Redis**: a coordinate-to-digest record and a digest-keyed fact record. A later fetch whose digest differs from the recorded one reports `artifact_digest_drift` and quarantines the coordinate for 24 h, serving the verified original, as the POM class does (`dependency_cache.py:30`). No JAR bytes reach the workspace. Preserve private-origin checks and the POM limits. The JAR release authorizes Central JARs only.

### Native checks and the workspace cache

Use a closed list of four host-owned recipes with fixed argv. The only substitutions are validated, approval-bound selectors and pinned paths.

| Recipe | Command contract |
|---|---|
| Maven tree JSON | Pinned Maven and dependency plugin, `--offline`, the fully qualified `dependency:tree` goal with `-DoutputType=json` and a scratch output file. |
| Gradle resolution | Pinned installed Gradle with `--offline --no-daemon --project-cache-dir <scratch> --init-script <host-script>` and a fixed report task projecting `ResolutionResult` for the approved module and configuration. |
| Compile | Pinned Maven offline compile of the reviewed inputs, with outputs in the scratch copy. |
| uv import | Host-owned import program through pinned uv with `--offline --no-sync`, bound by interpreter path, for the bound import name. The installed version must equal the lock’s, else `unresolved`. |

Each recipe runs from an approval-bound scratch copy of the admitted inputs. Caches, build outputs and bytecode go to scratch or to explicitly approved tool homes: the Maven local repository, `GRADLE_USER_HOME` and the uv cache. Set `PYTHONDONTWRITEBYTECODE=1` and a scratch `PYTHONPYCACHEPREFIX`. Extend `shell_exec` and `run_bounded` with keyword-only `cwd` and `env`, keeping callers’ defaults. The approval binds the resolved executable and its digest, the effective inputs (Maven user and global `settings.xml`, `.mvn/` config, extensions and plugins, Gradle `init.d` scripts and `gradle.properties`, uv config) and the scrubbed environment. An effective input outside the reviewed set refuses. Recheck everything before spawn. A recipe is requested by a closed TEST recipe form: a name plus selectors from a strict token set. The host builds argv. `_parse_test_command` stays pytest-only; an approved-only recipe check in `CommandSafetyValidator` admits only typed host-built argv. Bind the tool digest to the distribution and JDK, not the launcher script. Use the Agent TEST approval, guard and Windows job-object containment. No recipe is a `deps.*` tool or runs from Chat. A missing local artifact or cache miss yields `unresolved`. Label results **“offline by tool flag, not an OS network block”**. Fallback follows Q31: matching prior reports, verified partial facts, then labelled estimates. [Maven tree goal](https://maven.apache.org/plugins/maven-dependency-plugin/tree-mojo.html)

Store sanitized workspace-dependent projections in a second `odeps:` cache class. Bind project, guarded build-input and membership digests, target, effective settings, tool, plugin, policy and repository identities. Validate on reuse and publish complete entries atomically after a successful attributable run.

### Grounding and #258

A `WRITE` that overwrites an existing file is refused unless the file’s current digest equals the whole-file source digest of guarded raw evidence for that file dispatched in the final planning turn, extending `EDIT_SOURCE_UNSEEN`. Summaries, omitted ranges, prior turns and model-supplied hashes do not count. A new path passes this check and stays subject to approval and guards. The check covers non-dependency overwrites.

The approved expected digest, or expected absence for a new path, travels to the WRITE path as an explicit digest-or-absent state for immediate and stored application, keeping WRITE’s line-ending and new-folder behaviour. It is rechecked immediately before replace and refuses on any mismatch, including a file that appears at a planned new path.

Separately and advisorily, flag references as evidenced, absent within coverage or unresolved, check dependency APIs against the selected version, and recognize intended new symbols from declarations parsed at the proposed target. Record digests and reason codes only. [#258](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/258)

### Successor evaluator and opening order

Add a versioned successor: `plan12-memory-m5a2.evaluation-manifest.v1`, its contract, projections and scorer, selected explicitly. M5a-1’s pinned manifest, heads and waiver scorer stay as history. The successor scores case 3, holds regression controls for cases 3, 7 and 8, and refuses any historical waiver or re-seal pin. Every path uses verified index and body bytes.

Order before opening: integrate main and pin the exact candidate, run the value-free preflight, collect the required live evidence, then open once. The candidate is the tree digest of the bound set: `src`, `uv.lock`, `pyproject.toml`, the successor evaluator, its fixtures and contracts. The preflight pin and the four tier receipts live in `cp3.json`, outside that set, each naming that digest. The opening refuses unless all do. The manifest pins the pilot and fresh contracts. Any change to the set reruns preflight and the live tiers.

Case 8’s held-out comparison must show that the product’s input manifests match the oracle’s, and that independent native observations support every graph and scope claim. The unreleased-native `unknown` control does not satisfy it.

## Prerequisites

Task 1 checks every `unknown` before dependent work.

| Prerequisite | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|
| M1 guarded workspace and Maven paths | yes | Claude | Present at baseline. |
| Adapters, JAR route, grounding, recipes, successor evaluator | no | Claude | Genuinely absent. Built here. |
| Maven 3.9.6 and Java 25.0.3 on PATH | yes | Operator | Pinned in Task 1. |
| Dependency plugin 3.7.0 or newer, local | unknown | Claude checks | Merely unauthorized download if Task 1 finds none. |
| Gradle distribution | no | Operator | Merely unauthorized. Pinned download. |
| Fixture JDK for Gradle | no | Operator | Merely unauthorized. Matching JDK download. |
| uv and frozen Python versions | unknown | Claude checks | Genuinely hard until Task 1 pins. Mismatch holds Tasks 3 and 7. |
| Local native artifacts for fixtures | unknown | Claude checks | Merely unauthorized download if Task 1 finds gaps, else `unresolved` recorded. |
| Public development, mirror and held-out inputs | unknown | Claude checks | Genuinely hard until Task 1 confirms. Unavailable: hold Tasks 9–10. |
| HLD/LLD/Test Strategy conformance | unknown | Claude checks | Genuinely hard until Task 1. Conflict: hold and escalate. |
| Plan 11.28 live registry | unknown | Claude checks | Genuinely hard until Task 1 reads it. Preserve current holds. |
| Alternate-OS slot | unknown | Operator | Merely unauthorized. Task 1. Unavailable: withhold Linux claims, owned in `cp1.json`. |
| Central JARs and `.sha1` sidecars | unknown | Claude checks | Merely unauthorized capture. Task 1. |
| Case 3 release-note source | unknown | Claude checks | Genuinely hard if Task 1 finds none: hold case 3, owned by #869. |
| deps.dev public cohort | unknown | Claude checks | Merely unauthorized capture. Task 1. |
| Independent gold author | unknown | Claude coordinates | Genuinely hard until Task 1 confirms. Default a fresh read-only Codex session. Unavailable: hold Tasks 9–10. |
| Codex CLI quota | unknown | Operator | Genuinely hard: external quota. Task 1. Exhausted: hold the gate, no substitute without the operator. |
| Executor for case 8’s independent native runs | unknown | Operator | Merely unauthorized. Task 1 names it. Unnamed: hold Task 10. |
| Fresh custody kit | no | Claude | Genuinely absent. Tasks 9–10. |
| Job-object containment | yes | Claude | Present. |
| Docker | yes | Operator | 29.10.1. Starts released. |
| TimeSeries and tool-state Redis | yes | Operator | Proven (12.17). Use unreleased. |
| Fixture and real Gateway | yes | Operator | Proven (12.17). Use unreleased. |
| acpx and real Optimus slot | yes | Operator | Proven (12.17). Use unreleased. |
| Credentials and attestation | yes | Operator | Merely unauthorized. Only `OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY` locally. |
| Optional Zed trust and GUI | unknown | Operator | Merely unauthorized. Task 1 applicability. Separately released. |
| Optional keyring write | unknown | Operator | Merely unauthorized. Task 1 applicability. Separately released. |
| Hashes, filing, estimate, #870, gold digest, opening | no | Operator | Merely unauthorized. |
| Paid evidence | no | Operator | Merely unauthorized. UNRUN, USD 0, enforceable cap first. |

## Explicit Exceptions

| Exception | Owner |
|---|---|
| Bundled-data versioning and release-age gating | [#863](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/863). |
| Full reactor resolution, arbitrary repositories, build-tooling analysis | [#235](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235), named entry “Dependency intelligence beyond the bounded build subset”. |
| Enforced OS network isolation for native recipes | #235, named entry “Native dependency checks in a no-network container”. |
| Runtime loading and reachability, automatic upgrades, broad SCA, more ecosystems | #235, named entry “Dependency intelligence beyond static project impact”. |
| Product adoption of deps.dev | #235, named entry “deps.dev adoption decision”, operator’s disposition. Adoption gets its own issue first. |
| L2 resolution, graph integration and impact decision links | M5b and M7, named slices under #235 and ADR-053. |
| M3 part 3 encryption | [#491](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/491), after M7. |

## Tasks

Opus, Sonnet and Haiku 5.5 High implement complex, medium and simple work, with TDD and ordinary hooks. **Focused pytest** means `uv run --no-sync pytest --no-cov <listed paths> -q`, and **Tier** `<marker> <path>` means `uv run --no-sync pytest --no-cov -m <marker> <path> -q`. **Evaluate** means `uv run --no-sync python -m tools.plan12_memory.m5a2_evaluate` with the listed arguments. Preserve failing controls and rerun on revised source. Implementation (Task 2 onward) starts only after Task 1 records the operator’s acceptance of the estimate and #870.

### CP1 — Adapters and repairs, 5–8 working days

**Task 0 — Review and file. Simple, Haiku.**

- [ ] Under issue-write authority, file one `kind:plan` issue under #235 proposing `handler:claude`, `priority:high`, `difficulty:high` and `estimate:13d`, with the full range and next gate. Confirm or create the four named #235 entries. Add the registry pointer row, the `docs/README.md` row and ADR-061 in `docs/decisions/README.md` with its effect on ADR-056.  
  **Verify.** `git diff --check`, read back the issue, parent and entries, focused pytest `tests/unit/docs`.

**Task 1 — Decisions and prerequisites. Complex, Opus.** #869, #870.

- [ ] Record #870, the estimate acceptance and each `unknown` prerequisite’s disposition. Pin the matrix: Maven 3.9.6 and an exact plugin version, proposed Gradle 8.14.3 with JDK 21 (a compatible pair after download release), exact uv and interpreter versions with lock version 1 revision 3, plus tool and recipe digests, platform, module/configuration, uv groups/extras, the JAR attempt timeout and the release-note and deps.dev selectors. Keep development, mirror and held-out inputs distinct.  
  **Verify.** `git rev-parse HEAD origin/main`, `git status --porcelain=v1 --branch`, `uv --version`, `uv run --no-sync python --version`, released binary version and digest checks against the matrix, read back #870.

**Task 2 — Gradle projection. Complex, Opus.**

- [ ] Scanner, lock projection and operation table through the shared service. Test Groovy/Kotlin equivalents, comments, unsupported interpolation, catalog/platform, scope ambiguity, lock-only inventory labelled `lock` and native-only `unknown`.  
  **Focused pytest.** `tests/unit/context_engine/test_gradle_dependency.py tests/unit/context/test_dependency_service.py tests/unit/acp/test_dependency_acp.py`.

**Task 3 — uv projection and policy. Complex, Opus.**

- [ ] Add and audit `packaging`. Test marker forks, workspace groups/extras, unknown target, stale lock, ambiguous names/sources and the PyPI and OSV paths with allowed, denied, empty and incomplete slots.  
  **Verify.** `uv lock --check`. **Focused pytest.** `tests/unit/context_engine/test_uv_dependency.py tests/unit/context/test_dependency_service.py tests/unit/context/test_dependency_client.py tests/unit/optimus_gateway/test_dependency_routes.py`.

**Task 4 — Maven walk, intent and cancellation. Complex, Opus.** #864, #866, #859, #865, #870.

- [ ] #866: follow kept edges from the root without crossing earlier accepted conflict keys, keeping shallowest-first acceptance and a deterministic shortest witness. Test with and without the second requester and a pruned requester. Expose a narrow verified-model accessor for case 6, preserving C4. Confirm #864 items 2 and 4 landed and deliver 1 and 3. Apply the #870 choice and test duplicates, scope and exclusions.
- [ ] #865: recognize “depend on” and “depends on”, keeping injection and pack-budget controls. #859: publish the stop flag without waiting for attestation or open, and hand transport cancellation off the ACP loop. Test before-send and in-flight races, loop progress and the stop-flag revert.  
  **Focused pytest.** `tests/unit/context_engine/test_dependency_closure.py tests/unit/context/test_dependency_turn.py tests/unit/context/test_dependency_client.py tests/unit/acp/test_dependency_acp.py tests/unit/tools/test_plan12_memory_m5a.py`.

### CP2 — Pilot, impact, grounding and native checks, 8–12.5 working days

**Task 9 — Successor evaluator and the public pilot. Complex, Opus. First in CP2.** #867, #868, #869, #871.

- [ ] Build the successor manifest, contract, projections and scorer. Verify index and body digests on every path. Test a substituted index, unmatched fixture transport, a historical waiver pin (refused), and estimate or lock-inventory answers called resolved (fail).
- [ ] #867: separate compatibility from support/recommendation. #868: explicit subject/kind entries, all scored. #871: check cases 1, 4, 5 and 6 against public evidence, then fix attributable faults or record an evidence-based dismissal.
- [ ] Give the independent author the pinned codec and convention. Freeze edge identity, scope and duplicate/omission conventions, reference encoding and the operation table in the successor contract. Run one public mirror round covering advisories, classification, completeness, labels, notes, provenance, edges and scope, with a Gradle form and a target-specific uv form. Compare the author’s forms with the evaluator projection. Inject a convention mismatch and require refusal. A mismatch holds sealing. Public controls earn no live-tier credit. After the pilot passes and capture is released, the author works on the fresh kit while Claude continues Tasks 5–8.  
  **Focused pytest.** `tests/unit/tools/test_plan12_memory_m5a.py tests/unit/tools/test_plan12_memory_m5a_codec.py tests/unit/tools/test_plan12_memory_m5a2.py`.  
  **Pilot.** Evaluate `--phase rehearsal --contract <pilot-contract> --kit <public-mirror-kit> --output <pilot-report>`.

**Task 5 — JAR route and C1. Complex, Opus.**

- [ ] Route, sidecar contract, release-only admission, scoped cap, in-memory projection and both cache records. Test a body above 1 MiB, over-cap framing, missing and wrong sidecar, `SNAPSHOT` and range refusal, malformed archive, entry-count and expansion caps, another route using the JAR limit or note host (refused), private identity, cancellation, poisoned cache, digest drift quarantine, restart hit and no complete entry after refusal. After the JAR release, fetch the largest released artifact cold within the attempt timeout.
- [ ] Impact packet. Test ambiguous package ownership, changed versus unaffected imports, YAML/properties, deprecation replacements, test membership and mixed generations, with inputs bound to the receipt.  
  **Focused pytest.** `tests/unit/optimus_gateway/test_dependency_fetch.py tests/unit/optimus_gateway/test_dependency_routes.py tests/unit/context_engine/test_dependency_impact.py tests/unit/context/test_dependency_service.py tests/unit/agent/test_dependency_approval.py`.

**Task 6 — Overwrite grounding. Complex, Opus.** #258.

- [ ] Overwrite check, expected digest or absence carried to the guarded write, advisory flags. Test dispatch-qualified evidence, observation-only and earlier-turn refusal, immediate and stored approval, a change between validation and publication, a file appearing at a planned new path, a legitimate new declaration, a forged exemption and an API seen only at the other version.  
  **Focused pytest.** `tests/unit/agent/test_dependency_grounding.py tests/unit/agent/test_context_plan_binding.py tests/unit/agent/test_dependency_approval.py tests/unit/acp/test_dependency_permission_binding.py tests/unit/tools/test_mutation_tools.py`.

**Task 7 — Native recipes, cache and case 8. Complex, Opus.**

- [ ] `run_bounded` `cwd` and `env`, scratch copies and the four recipes with their bindings. Test refusal of an unreviewed effective input and of cmd metacharacters in a selector, a changed tool or manifest, approval and cancellation races, cache-miss `unresolved`, cross-project misses, partial or failed results and atomic publication. Through the real approved Agent path, verify an unchanged workspace tree digest, over every file including ignored directories, after every recipe. After recipe releases, compare real Maven and Gradle reports on public development fixtures and run real compile and import checks. The case 8 oracle stays in independent custody. Disposition remaining Maven gaps.
- [ ] Mark the real native file `requires_plan12_m5a2_native`. Declare it and its default exclusion in `pyproject.toml`, `tools/testing/run_context.py` `EXCLUDED_BY_DEFAULT` and `tests/support/child_launch_inventory.py` `_EXCLUDED_MARKERS`, and extend `tests/unit/tools/test_run_context.py`. Review new child sites.  
  **Focused pytest.** `tests/unit/context/test_dependency_native.py tests/unit/tools/test_bounded_command.py tests/unit/tools/test_run_context.py tests/unit/tools/test_test_profiles.py`.  
  **Native tier.** Tier `requires_plan12_m5a2_native tests/integration/memory/test_dependency_native_m5a2.py`.

**Task 8 — Case 3 and deps.dev. Medium, Sonnet.**

- [ ] Case 3: add one fixed, closed Gateway route for the release-note documents Task 1 names (exact host and paths, 1 MiB cap, counted send), separately released. The note host is admitted for that route only. Cite a versioned official note for a real renamed or removed starter and prove the coordinates separately. Test missing, stale and contradictory notes.
- [ ] deps.dev: evaluation only. A host-owned capture tool fetches fixed v3 endpoints for the Task 1 cohort under a released collection, bounded and digest-recorded. No product route. Compare against native, lock or publication evidence and record coverage, assumptions, freshness, discrepancies and a recommendation for the #235 owner.  
  **Focused pytest.** `tests/unit/context/test_dependency_release_notes.py tests/unit/optimus_gateway/test_dependency_routes.py tests/unit/tools/test_plan12_memory_m5a2.py`. Verify capture digests. [deps.dev API](https://docs.deps.dev/api/v3/)

### CP3 — Fresh gold, live boundaries and one opening, 2–3.5 working days

**Task 10 — Finish and seal the fresh kit. Complex, Opus.**

- [ ] Pin the fresh corpus, cutoff, controls, independent native oracle inputs, contract and gold. Seal before any held-out evaluation. Reuse Plan 12.17’s custody mechanics. Claude never reads the gold, and the independent side returns only verdicts. Obtain the operator’s digest approval.  
  **Verify.** Evaluate `--phase rehearsal --contract <fresh-contract> --kit <fresh-sealed-kit> --output <fresh-rehearsal-report>`.

**Task 11 — Pin the candidate and collect live evidence. Complex, Opus.**

- [ ] First add one independently authored public form each for impact, grounding, case 3 and case 8. Integrate main and pin the exact candidate. Re-verify all forms on the final codec and projection with the Task 9 **Pilot** command. Run the value-free preflight. Then run the released tiers on that candidate. Each of the four is required before opening:
  - Redis, extending `tests/integration/memory/test_dependency_cache_m5a.py` to both new cache classes: Tier `requires_plan12_m5a_redis` on that file.
  - Native: the Task 7 command.
  - Real Gateway JAR and release-note routes: Tier `requires_gateway tests/integration/memory/test_dependency_gateway_m5a2.py`.
  - acpx with the real Optimus process: Tier `requires_acpx tests/e2e/acp/test_acpx_runtime_scenarios.py` with `-k memory_m5a`. Cover `/deps`, indexed Chat/Agent, `/why`, first-round intent, cancel during open, approval drift, denial of unreleased recipes and a refused **non-dependency overwrite** without the current raw digest, with an evidenced overwrite as the positive control. Zero provider sends.
- [ ] Record optional Zed, keyring and paid results or UNRUN, each separately released. Run the CP3 full suite and reviews on the exact candidate.

**Task 12 — Qualify once and close. Complex, Opus.**

- [ ] On the unchanged candidate, verify contract, preflight, pilot re-verification, replay digests and releases, then open once. The opening record spends the gold whatever follows. Apply registered attribution and give public reproducible product failures named issues. Evaluator, custody or unclassified failures leave #869 open.  
  **Verify.** Evaluate `--phase qualification --contract <fresh-contract> --kit <fresh-sealed-kit> --output <qualification-report>`.
- [ ] Before publishing, run the final exact-source review on the publication head: ADR-016’s delta review of post-opening records, not a fourth checkpoint or second full suite. Complete the freshness audit and authorized delivery, verify PR and merge CI at their SHAs, record the disposition and residuals in the plan issue and #235, then archive the plan byte-for-byte and repair links and indexes.  
  **Verify.** Read back the closure record, archived digest, stable `File:` line, issue and hosted tracker.

## Qualification and checkpoint evidence

Inherit Plan 12.17’s evaluation matrix, blocking controls, custody and **Evidence discipline**. Score all three ecosystems with the operation table, plus case 3’s release-note claim, case 8’s native comparison, Gradle lock-inventory and `unknown` controls, uv markers/groups/extras, label controls, C1 impact and grounding. A missing required tier, fabricated fact, false completeness or false advisory all-clear cannot qualify M5a. Pre-register attribution and stop rules before opening. Plan 12.17’s diagnosis and ADR-059’s departures stay historical. With a public reproduction and named custody, #869 can record **NOT QUALIFIED, product failure owned**. A method or custody failure leaves requalification open. No automatic re-seal or second opening.

Six records under `reports/plan12-memory-m5a2/` bind retained evidence by digest: `cp1.json`, `pilot.json`, `cp2.json`, `cp3.json`, `qualification.json` and `closure.json`.

At each checkpoint run one full suite with coverage, then Fable 5.2 for complex work, then one consolidated Codex CLI review with `codex exec -m gpt-6.2-sol -c 'model_reasoning_effort="high"' -s read-only` on every invocation or resume. Claude records attributed output in `docs/superpowers/reviews/plan-12-18-review-checkpoints.md`. Apply AGENTS.md and Plan 11.28’s live registry.

```powershell
uv run --no-sync ruff check .
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json <checkpoint>/product-coverage-report.json --coverage-json <checkpoint>/coverage.json
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json <checkpoint>/coverage.json --gate-report <checkpoint>/product-coverage-report.json
```
