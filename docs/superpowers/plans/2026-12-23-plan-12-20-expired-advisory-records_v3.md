# Plan 12.20 · Expired advisory records · revision 3

[Issue #919](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919) records current work status, verification results and the next gate. This file preserves revision 3's approved scope, design and verification. The [2026-12-23 authorization receipt](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919#issuecomment-7996417739) records the operator's approval.

> For agentic workers, use superpowers:executing-plans after operator approval.

**Spec and authority** — On 2026-12-23 the operator wrote “Let us go with Option A.” and requested separate reviewed plans in the [#917 discussion](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/917). Preserve strict full audits and target human triage within one working day. This is a proposed mechanism, not authority to implement, commit, spend, publish a PR, change controls or merge. Baseline [8b799db](https://github.com/vibhanshu-agarwal/optimus-cost-agent/tree/8b799db). No dependence on the sibling plan landing first.

## Global constraints

- Keep all PRs including documentary changes and every main push covered. An unexcepted finding or an incomplete, invalid, cancelled or missing audit cannot produce a green required gate. No skip for a previously known issue, unchanged lock, severity or path.
- Codex is the proposed implementation owner. Approving a plan does not approve execution or a change to the sibling issue. Keep least privilege, pinned actions, exact public-package inventory, the isolated locked scanner, all existing coverage floors and normal hooks. No live provider keys or paid model calls in tests. No real vulnerable package added to demonstrate failure.
- Before execution, recheck latest main, live issues, HLD, LLD, Test Strategy, decision index, ADR-020/052/054/055, Plan 11.28 design and registry row, and project artifact policy. Record operator wording and trade-offs in a new reviewed ADR where a governing decision changes. Never rewrite a frozen record. Resolve conflicts before dependent work. At authorized repository delivery add only the issue pointer to the plan registry and update applicable mutable indexes in the same change.
- One dedicated branch and worktree per issue from fresh main after authorization. Keep separate locked environments on Windows and Linux and one coverage writer per worktree. For each task run the new failing test first, implement the minimum, repeat to green, refactor and verify again. Use normal task commits only when authorized. Three checkpoints only. Independent Claude Opus 5.6 High review at each checkpoint, Codex disposition and verbatim reviews here, local checkpoint log at execution. Operator owns approvals. Re-estimate remaining working days at each checkpoint.

**Goal** — A well-formed expired record should give no credit and should not stop scanning. A matching live advisory must block. A fixed lock with no other blockers should pass the audit with a visible housekeeping warning.

**Architecture** — Validate the entire policy before partitioning it into active and expired exact keys. Scan once, subtract only active matches and report expired entries independently. Keep the scanner command and strict exit contract stable on every route. This can ship before or after #918.

**Stack** — Python 3.14, UTC dates, uv, the separately locked pip-audit script, pytest.

## Prerequisites

| Capability | Satisfied today? | Owner | If unsatisfied: genuinely hard, or merely unauthorized? |
|---|---|---|---|
| Policy parser, locked scanner, unit tests and #915 example at baseline | yes | Codex | recheck at T1 |
| Nonblocking expiry classification and stale diagnostics | no | implementer | genuinely absent |
| Clean native Windows and Linux environments, Python 3.14, uv, locked extras, PyPI, Actions and real report | unknown | operator | genuinely hard until T1 |
| Operator approval for changed expired-record behavior, short ADR, hosted proof, costs and delivery | no | operator | merely unauthorized |
| #910 fixed release available | unknown | #910 owner | genuinely hard, independent of this plan. Do not wait for it |

## Review focus

1. UTC equality and audits that cross midnight cannot extend approval.
2. Duplicates across the expiry boundary and malformed stale records remain fatal.
3. An expired exception never suppresses an advisory even with another valid exception.
4. Scanner failure stays visible when a stale entry exists.
5. Warning output must not disclose private metadata or break existing consumers.

## CP1 · Establish contract and baseline

- [ ] **T1.** Inspect `tools/check_dependency_audit.py`, its script lock, `.github/dependency-audit-exceptions.json`, `README.md`, `tests/unit/tools/test_check_dependency_audit.py`, CI consumers and test selection. Inventory imports of read_exceptions, callers of main and parsers of the audit summary. Retain current validation for JSON structure, field set, names, sources, owner, approval URL, rationale, dates, duplicate normalized keys, advisory identity and complete responses. Confirm tooling, hosted authority and a sanitized disposable fixture path before dependent tasks. Re-run live audit unmodified and preserve the output. Never assume #915 still exists.
- [ ] **T2.** Approve the UTC and reporting rules. Today expiry raises before scan. A date is effective at its first instant UTC. Record expiry at or before the decision date as stale. Use the later of scan start and decision UTC dates, so midnight cannot extend a waiver or a backward clock restore one already stale at entry. No host time or production exception edits for tests. Malformed or duplicate records remain fatal even when apparently expired. Record this change and its stricter crossing-midnight semantics in a short reviewed ADR. Require explicit policy approval before implementing. Target a ruling before 2027-01-15 00:00 UTC. If this slips, keep today's gate and arrange timely removal under #910. No automatic extension.

## CP2 · Parser and decision tests

- [ ] **T3.** In the existing test module separate the valid equality case from test_exception_requires_current_review_metadata. Preserve invalid date and malformed metadata cases. Add tests for yesterday, today, tomorrow, leap day and invalid calendar dates, blank values, unparseable policies, duplicate JSON fields, canonical-name and ID case duplicates across active/stale and stale/stale, invalid URLs and owners. Assert invalid policy never reaches scan. Run the focused command below, capture failure reasons, then change `tools/check_dependency_audit.py`, its tests and the logging-surface record below.
- [ ] **T4.** Introduce a single parser returning a mapping of normalized Finding tuples (package, version, primary ID) to validated expiry dates. Apply duplicate detection to the complete mapping before classification. Make `read_exceptions(path)` return that mapping. Migrate main and all internal tests together. Stop for compatibility review if new external callers are found. Add a pure partition taking that mapping and the decision date. Return disjoint active and expired sets covering the mapping. Never expand aliases. Do not parse the file twice. Keep name/version normalization and the script dependencies intact.
- [ ] **T5.** In main capture start UTC date, parse once, run the existing verified scan once over the complete inventory with existing batch semantics and timeouts, then classify at decision time. Add tests with frozen UTC boundaries including start before midnight and completion at midnight, backward date, empty policy, stale key still found, stale key absent, removed package, changed version, renamed advisory, valid unrelated waiver, mixed findings and unavailable or malformed scan results. Spy on scan in unit tests only, recording the full pin set. Keep the current stdout summary and normal error text byte-compatible when no stale entries exist.
- [ ] **T6.** Print one deterministic plain stderr warning per expired key in sorted order. Identify only validated normalized package, version and primary ID, keeping dates and all other exception metadata private. When running on Actions, emit on stdout a fixed ::warning:: annotation with a count and a direction to the audit log and policy file. Never interpolate issue-controlled text into workflow commands. Explicitly set GITHUB_ACTIONS=true and clear it for the local case regardless of the test runner. Verify exactly one annotation per audit with stale entries, none locally or when current, unchanged exit semantics, no untrusted fields or injection. Never echo raw JSON, paths, approval text, rationale, vendor payloads or credentials. Keep unexcepted findings in their existing sorted format. On scan failure preserve exit 1 and the audit error, never emit a success summary or award credit. No stale warning required on an incomplete scan. Test stdout and stderr separately, including exact counts and warning deduplication. Update `docs/superpowers/reviews/2026-07-15-plan-9-96-logging-surface-audit.json` for main and any new output functions with exact test nodes and accurate public/private field classifications. Verify the manifest against the actual output even if its structural gate passes.

| Validated case | Expected result |
|---|---|
| Active exact match alone | 0, one excepted |
| Stale match still found | 1, zero credit, stale warning plus unexcepted finding |
| Stale only, no finding | 0, warning, zero credit |
| One active and one stale, both found | 1, exactly one excepted |
| Invalid or duplicate policy | 1 before scan |
| Scan failure, missing pin or malformed response | 1, no successful summary |

- [ ] Run `uv run --locked --no-sync python -m pytest -q tests/unit/tools/test_check_dependency_audit.py` before and after the change. Require every named case green on both platforms. Run `uv run --locked --no-sync python -m pytest -q tests/unit/guardrails/test_ci_parity.py tests/unit/guardrails/test_ci_tool_job_list.py tests/unit/tools/test_verify_plan996_logging_surfaces.py` for selection and integration contracts. Preserve existing test registration.

## CP3 · Operational proof and rollback

- [ ] **T7.** Replace README’s sentence that expired records fail the audit. Document the decision table, UTC rule and cleanup duty in README. An expired entry is never a risk acceptance. The named owner still removes the record with the fixed pin. If a stale warning survives, record it on the owning issue and target next-working-day triage. An expired match with a live finding must still block all PRs and main until a fix or fresh explicitly approved exception. Never renew automatically.
- [ ] **T8.** Run the real locked script on unchanged candidate inputs. Separately use a disposable clean copy at the same SHA, with a single synthetic, fully valid expired metadata fixture for a verified absent advisory and no live waiver changed. Use an explicitly approved test reference. Retain source diff, lock and fixture digests. Require a visible warning, unchanged verified audit counts and same exit as the clean baseline. Repeat once with GITHUB_ACTIONS=true and capture stdout. Prove annotation emission only, not GitHub rendering. Label both as fixture exercises. If unrelated advisories appear report the blocker. Additionally, if #910’s pin and advisory remain present and excepted, use a second isolated disposable copy, changing only that existing record’s expiry to yesterday UTC. Run the same locked script. Require exit 1, zero credit for the stale key, its warning and unexcepted finding. If #910 lands first or the advisory changes, record this specific live proof as unavailable. Do not reintroduce a vulnerable pin. Retain the mandatory unit denial case, require explicit operator disposition before sign-off on any missing live evidence. No synthetic exception, advisory or clock manipulation on main. Verify actual PR and main CI and retain log links.
- [ ] **T9.** On any false green, missing pin, log disclosure or failed validation, stop merges and restore the prior strict parser, tests, logging-surface manifest and README together through a reviewed revert. Keep every merged ADR frozen and record reversal in a new ADR. Anticipate a stale record turning the prior audit red. Coordinate owner-approved stale removal or remediation under its own issue, never suppress the finding. Recheck audit, tests and main. Done requires the full matrix, real scanner and clean final-tree evidence above.

## Verification and delivery

- Baseline and final tree: `uv sync --locked --all-extras`, `uv run --locked --no-sync python -m ruff check .`, the focused commands above and `uv run --locked --script tools/check_dependency_audit.py`. Compare the observed inventory to the current lock. The historical 115 pins and one exception are observations only. Do not freeze counts or assume the feed is unchanged. Report external failures honestly.
- CP1 uses baseline evidence and records prerequisites. CP2 runs focused tests and normal hooks. At CP3 run one serial full Windows coverage suite per delivered candidate for final review and the required full WSL pre-finalize gate with current repository commands. Reuse only unchanged evidence. Confirm current ADR-020 amendments at pickup and obey any stricter applicable gate. Confirm aggregate ≥80% and no critical floor regression. Preserve root selection, guard validity, skips, failed attempts and complete context. For each run retain the checkout, environment, dependency identities, before/after SHA and status, exact command, UTC, run ID, stdout, stderr, exit and hashes. Archive before cleanup. Mark dirty-tree results provisional. Repeat OS-sensitive checks in WSL2 with a separate Linux checkout. No Windows parity inference.
- Before sign-off audit current claims in README, docs index, roadmap, registry, relevant issues and masterplan. Preserve frozen plans. If authorized, refresh from main, resolve overlap deliberately, rerun affected checks, open a draft PR with master-plan declaration then mark ready. Verify all applicable checks including clean-environment-recheck and verify on the exact head. Merge only with separate authority. Verify actual main CI, retain evidence and close only on demonstrated acceptance. No bypass. If current main is red, diagnose and retain the hold.

## Explicit Exceptions

#918 owns independent CI results. #910 owns Pillow remediation and removing its waiver. #917 owns Option A. No changes to dependency versions, repository waiver records on delivery branches, scanner lock, permissions, workflow ordering, daily monitoring or risk authorization. Any unrelated work requires separate custody.
