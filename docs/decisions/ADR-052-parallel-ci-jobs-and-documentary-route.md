# ADR-052: Linux CI runs product and tool tests in parallel jobs, with a documentary PR route

**Status:** Accepted on 2026-12-02 by the operator: "Accept all eight", in the orchestrator chat, answering "Accept ADR-052's recommendation on all eight open decisions?" (relayed verbatim by the orchestrator session). Decision 8 was put as "Stay full" (option A), with the finding that quick depth saves at most about a minute on Linux as the reason. An unpublished draft until its first merge. The CI changes take effect only once the acceptance conditions are met.

**Date:** 2026-12-02. **Decider:** the operator, for the eight accepted outcomes below. The mechanisms and numbers were agent proposals; acceptance does not make them operator-originated requirements.

**Drafted by:** Claude for pieces 3 and 4 of [#785](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/785). Operator's words, as relayed in #785 (2026-12-02): "I would like to go ahead with the first 4 rows". That commissioned the work; the acceptance above settles the policy.

**Relation to [ADR-020](ADR-020-test-cadence-product-coverage-and-staged-delivery.md):** changes only how Linux CI executes the full default selection. ADR-020's serial full **Windows** run per delivered candidate (line 59), its floors (line 60) and its other holds stand. It also replaces, for CI, the "one full serial coverage run" text of [#735](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/735)'s "Done when" and the "`full` remains one serial invocation" rule of archived Plan 11.30 v5 (line 182).

## Context

Line numbers are from `main` at `b2116e3`. Run figures are Actions runs 46697681953 (push, `c67074a`) and 46682077537 (its PR, head `4d7d2ba`).

- **One serial job.** `guardrails.yml:143` runs `check_product_coverage.py --run-full-suite` on every PR and main push (`:3-7`). That step took 2,139 s and 2,356 s, of jobs of 38.0 and 42.0 minutes.
- **Where the step goes.** From the progress-line timestamps, `tests/unit/tools/` took about 1,475 s of 2,075 s (71%) on the push and 1,625 s of 2,283 s on the PR. Everything else took about 600 s and 658 s. Estimates: lines are 72 tests wide and files were placed by collection order.
- **The directory is not all tooling.** `tests/unit/tools/` also holds the unit tests of the product package `src/optimus/tools/`: `test_tool_registry.py`, `test_tool_policy.py`, `test_mutation_tools.py`, `test_line_endings.py` and `test_atomic_write.py` import it. `registry.py`, `policy.py` and `runtime/mutation.py` are three of the seven safety modules (`coverage_products.py:55-58`). In all, 48 of its 111 test files import a `src/` package directly. So "`tests/unit/tools/**` adds no product coverage" is not established and is doubtful.
- **The split is not only a workflow edit.** The gate takes no pytest arguments, so the selection cannot be narrowed (`check_product_coverage.py:10-11,53`). The validity check refuses a session whose tests are not the whole default universe (`coverage_products.py:244`).
- **Safety comparison.** CI runs `coverage_products validate` (`guardrails.yml:151`) only. The seven-module `compare` is run by a reviewer on uploaded artifacts; no workflow invokes it.
- **Main evidence is being lost.** `guardrails.yml:12-14` cancels by ref. Of the 60 most recent main-push runs (2026-11-26 to 2026-12-02), 14 were cancelled.
- **Required checks.** Branch protection requires `clean-environment-recheck` and `verify`, with `strict: false`; there are no rulesets. `verify` is the job in `masterplan-impact.yml:11`, which runs on `pull_request` only, not on push.
- **PR mix.** Of the last 40 first-parent merges (to `b2116e3`), 19 change no `src/` file. Only 3 fit the documentary route below and 3 the tools-only paths; two documents-or-reports merges do not fit (`AGENTS.md` alone; a machine-readable report alone).

## What does not change

- Every default-selection test still runs on every non-documentary PR and every main push, documentary merges included.
- The 80% floors (Optimus, Context Engine, Model Policy), the groups file and their fail-closed behaviour. They are decided once, on one coverage dataset, with validity and SHA-bound evidence uploaded. The seven-module comparison stays possible on that dataset.
- `audit-current` at full depth, the `requires_redis` tier, every static check, and the local commit hook.

## Decision 1: two parallel test jobs

| Option | What the code would do | Disposition |
|---|---|---|
| A. Keep serial | One job runs all tests under coverage, as today | Rejected as the end state: tool tests take about 70% of the step. It is the fallback if an acceptance condition fails |
| B. Split by directory | Job 1 runs everything outside `tests/unit/tools/**` under coverage; job 2 runs the directory without | Rejected: drops five product test files from the dataset, with three safety modules in their reach |
| C. Split by a reviewed list | Job 1 (product, coverage) runs every collected test except the listed files. Job 2 (tools, no coverage) runs exactly the listed files, all under `tests/unit/tools/`. An unlisted or new file runs in job 1. The five files above are never listed; nor is any file whose removal changes a product total | **Accepted** |
| D. C plus moving the five files to another directory | As C, with a path rule instead of a list | Not chosen: renames touch `tests/profiles.toml` rules and several inventories for no time gain |
| E. C plus xdist | Job 1 also runs `core-parallel` on workers and merges data with `coverage combine` | Deferred. ADR-020 records 26.2%, 23.5% and 26.2% at two workers, coverage-free, part of it under load (lines 65, 197, 201, 205). The audit's 3 to 4x is unproven. The plugin refuses xdist with coverage or any count but two (`profiles_plugin.py:87-112`) |

Required of C:

- **Partition proof.** The two node sets are disjoint and their union equals the collected default universe. Each job records its selection count and digest; the aggregate check compares them. A mismatch fails.
- **Coverage tools change with it.** The gate gains one fixed product selection, still with no free arguments. The validity check binds to that selection rather than the whole universe. `compare` must refuse a pre-split base against a post-split candidate unless the equality evidence below covers it.
- **Static checks** move to a third job. Left in job 1 the measured figures add up to about 13 minutes (98 s before the step, 600 s of tests and 45 s of start-up, then validation and Redis), over the 12-minute target.
- **What is lost:** Linux CI no longer exercises accumulated state and test order across the two sets. The serial full Windows run per candidate (ADR-020 line 59) still does.
- **What it depends on:** job 2 is about 25 minutes on Linux today. Pieces 1 and 2, as measured on Windows by their sessions (not checked here), save about 12 minutes on the Plan 11.26 family (2,657 s to 1,916 s at full depth) and roughly 8 on the other files; 5 to 8 minutes in total are expected on Linux. The 12-minute target therefore rests on the split and on the audit tests' length (Decision 4), not on pieces 1 and 2. In the two Linux runs, three progress lines near the start of the directory, where the audit files sit, took 704 s and 775 s.

## Decision 2: main evidence cannot be displaced

| Option | What the code would do | Disposition |
|---|---|---|
| A. Keep | A later main push cancels the earlier run | Rejected: 14 of 60 runs lost |
| B. `cancel-in-progress: false` on main, same group | The running run finishes, but GitHub keeps one pending run per group by default, so a third push cancels the second's pending run | Rejected: closes only half the gap |
| C. Own group per main run | The group includes the run id on `main`, so nothing is cancelled or queued behind another. PR runs keep today's supersession | **Accepted**; this is #735's rule ("cannot cancel or displace"). Cost: concurrent runners |

## Decision 3: cheaper PR routes

Classification runs inside the workflow, before the jobs, on the whole PR diff (both sides of renames, and deletions). The rules are read from the base commit. Base, head and tested merge SHA, route and reason are recorded and uploaded. An unmapped path, an incomplete diff, a missing base policy, a classifier error or a `ci:full` label (which does not exist yet) gives the full route. Pushes to main always take the full route.

**Documentary route.** Reuses #735's plan of record ([revision 3](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/292#issuecomment-7260696897), checkpoint 3 and "Done when").

- **Paths:** Markdown under `docs/` and `reports/`, root `README.md` and `CONTRIBUTING.md`, and the one record #735 admitted, `reports/plan12-memory-m2c/closure.json` with its schema. Everything else is full, including `AGENTS.md`, `CLAUDE.md`, `.github/**`, `tests/**/*.md`, and scripts, JSON, YAML, TOML or binaries under `docs/` or `reports/`.
- **Checks:** every step of `guardrails.yml` except the coverage run, its validation and its records; `tests/unit/docs/**`, `test_doc_paths.py`, the `gates` tier, and every other test that reads an admitted path (the Plan 11.5 and 11.6 docs tests, the frozen-document pins in `test_ci_parity.py`). Implementation enumerates those readers. An admitted document read by a test outside the list takes the full route.
- **Coverage:** not recomputed, because no `src/`, test or configuration file changed. The record names this ADR as the exemption. The main push after the merge runs in full.
- **Where this differs from #785's wording:** #785 and the audit say `docs/**`, `reports/**`, `*.md` less machine-readable files. This keeps #735's narrower set. `reports/` holds files that tests replay and pin, and `docs/` holds 37 Python files.
- **Where this differs from #735:** the full route is the split of Decision 1, not one serial run.

**Tools-only route.**

| Option | What the code would do | Disposition |
|---|---|---|
| A. As in #785 | `tools/**`, `tests/unit/tools/**` and `tests/fixtures/**` run the tool job only | Rejected: 56 test files outside `tests/unit/tools/` import `tools`, 34 refer to fixtures, and the five product test files are inside the paths |
| B. Corrected paths | `tools/**` and Decision 1's listed files only; runs the whole tool job, the `gates` tier and every outside consumer, without coverage | Possible, but the jobs run in parallel: skipping job 1 saves runner time and little waiting |
| C. Selected tool tests | Only changed files and direct dependents run | Needs the selector in CI, which is out of scope |
| D. Not yet | Tools-only PRs take the full route | **Accepted.** 3 of 40 merges; revisit once the split is measured |

## Decision 4: audits

`tests/profiles.toml:48-54` says `audit-current` files "measure the current tree". They sit in `tests/unit/acp`, `tests/unit/context_engine` and `tests/unit/tools`.

- **`audit-current` membership (accepted with the split, no alternative offered):** runs on every full route, whichever job holds the file. No route may skip it when `src/optimus/acp/**`, `tools/plan1126_runtime_audit/**` or any other declared or imported input changes. The documentary route qualifies because it admits none of them.
- **`audit-current` depth on PRs:** a trade of quality for time, settled as A (outcome 8).

| Option | What the code would do | Cost |
|---|---|---|
| A. Today | Every PR and every main push runs at full depth: H5 repeats 100 | **Accepted.** Time only |
| B. Quick on PRs | PR runs pass `--audit-depth=quick`; every main push runs full depth | Rejected: at most about a minute saved on Linux. A PR no longer catches a failure that shows only across repeats of H5's close paths and terminal causes: an intermittent leaked thread or task, an incomplete close, a wrong close count. It still runs each family once, with the other checks unchanged. The main push runs the 100 repeats and catches a failure they reproduce, after merge |

  - **Seam.** The pytest option `--audit-depth`, default full (`profiles_plugin.py:71-78`), read through the `audit_budget` fixture (`:291-304`). Only one probe has a reduced budget, `h5.shutdown_schedule` 100 to 1 (`:40-42`), used by one test (`test_plan1126_shutdown.py:285-292`). Every other audit, `test_current_measurement.py` included, stays full, so quick depth does not shorten it. Budget: ADR-020 line 167.
  - **Label.** The terminal record carries `audit_depth` and each budget used (`tests/conftest.py:219-228`), and the console prints `REDUCED-DEPTH`. B must keep both.
  - **The gate cannot pass it today.** Its arguments are fixed (`check_product_coverage.py:53`), and validity requires full depth (`coverage_products.py:237`, `run_profile.py:198-202`). ADR-020 line 182 also says quick depth does not permit "quick final/checkpoint/coverage acceptance". H5's file is in `tests/unit/acp`, so under Decision 1 it runs in job 1, the coverage job: B needs that sentence superseded, or H5 run outside the coverage session and the equality condition still met.
  - **Size on Linux.** Not measured per test. In both runs, before piece 2, no 72-test progress line outside `tests/unit/tools/` took more than 51 s and 59 s, so H5 cost at most about a minute there (634 s on Windows after piece 2, as reported). B would save at most that, in job 1.

- **`audit-sealed`:** (A, **accepted**) keep it in every full run; piece 2 cuts its cost. (B, rejected) Run it on path triggers plus nightly. Then a break caused by anything outside the trigger list (an imported `src/` or `tools/` helper, a schema library or Python upgrade, a fixture) is found only at night, after merge. Nightly CI is also "not commissioned" (ADR-020 line 61).

## Decision 5: required checks on every route

| Option | What the code would do | Disposition |
|---|---|---|
| A. Aggregate job keeps the name | `clean-environment-recheck` becomes a final job with `if: always()` and `needs` on every other job. It passes only if each job the route requires succeeded, and the jobs the route omits were skipped by the recorded route | **Accepted**: no settings change |
| B. Change branch protection | Each new job becomes a required check | Rejected: GitHub treats a skipped job as passing, so a broken classifier could pass; needs an operator settings change per job |
| C. Workflow-level path filters | The workflow does not start on documentary PRs | Rejected: the required check never reports and the PR stays blocked |

`verify` is untouched. It reports on every PR on every route.

## Acceptance conditions for the implementation

1. **Equality, before the split is activated.** On one commit, product totals from the split (statements, branches and misses per group, and the missing lines and branches of the seven safety modules) equal the serial run's. The two serial runs above agree to four decimals in every group, so equality is a fair test. If not equal, move the responsible files into job 1; never accept a lower total.
2. **Shadow, before any route is activated.** The route runs beside the full run. Seeded failures on each route are caught: a broken plan reference, a malformed or unknown record, a mixed diff, a policy edit, a workflow edit, a failing product test and a failing tool test in the split, an `audit-current` break from a `src/optimus/acp/` change, a job cancelled or skipped under the aggregate, a node missing from both jobs. Zero unsafe exemptions.
3. **Main evidence.** #735's three-rapid-push exercise yields three distinct SHA-bound artifacts, one of them from a documentary merge.
4. **Parity in the same PR.** `test_ci_parity.py` changes with the workflow. So do the other tests that read the job: `test_check_product_coverage.py:462`, `test_mypy_ratchet.py:463,509,523`, and `test_open_work_pool_hygiene.py:1379` (checkout depth).
5. **Targets.** Full PR: required checks in 12 minutes or less. Documentary PR: 5 minutes median (#735 also sets 8 minutes at the 90th percentile). Report each measurement with its sample size.
6. **Durations.** The first split run records per-test durations for the tool job, and for H5 in the product job.
7. **Reversal.** Return to the serial run if totals or evidence diverge, and to the full route for every PR if an exemption misses a relevant failure.

## Decisions

Accepted by the operator on 2026-12-02, each as recommended.

1. **Split:** by a reviewed list (Decision 1 C), without xdist, after pieces 1 and 2.
2. **Main pushes:** each has its own concurrency group (Decision 2 C). This may land first, alone, with its parity test.
3. **Documentary route:** adopted, with #735's narrower paths (Decision 3).
4. **Tools-only route:** not now (Decision 3, tools-only D). Decided after the split is measured.
5. **`audit-sealed`:** stays in every full run (Decision 4).
6. **Required checks:** an aggregate job keeps the name `clean-environment-recheck` (Decision 5 A).
7. **Base freshness:** `strict: false` stays. A PR can merge on checks from an older base; the main push is the backstop.
8. **`audit-current` depth on PRs:** full (Decision 4, depth A). It may be reopened only with per-test Linux durations from a split run.

## Out of scope

A `product-focused` route with touched-package coverage, and unifying the local selector with CI. Also Hypothesis depth changes, a Windows CI job, and any change to the commit hook.

## Authority and limits

Acceptance settles policy. Implementation was commissioned separately, by the operator's "go ahead with the first 4 rows" (tracked in #785). Publication and merge still need the operator, and this record does not close #785 or #735. Not verified by this record: per-test Linux times, product totals of any split run, GitHub's queueing beyond its documented default.
