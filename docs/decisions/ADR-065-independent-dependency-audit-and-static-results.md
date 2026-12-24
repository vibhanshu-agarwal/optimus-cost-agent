# ADR-065: Require independent dependency audit and static results in CI

**Date:** 2026-12-23. **Decider:** the operator. **Status:** Accepted for Plan 12.19.

## Operator decision

In the [#917 discussion](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/917) on 2026-12-23, the operator wrote:

> Let us go with Option A.

Option A keeps the full dependency audit mandatory on every PR and every main push. It targets human triage within one working day of detection. The triage target gives no audit credit.

After reviewing [Plan 12.19 revision 3](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/918) and its sibling plan, the operator wrote on the same date:

> Approved, including #918’s concurrent installation decision. Please proceed with #919 followed by #918, using separate worktrees, Claude Opus 5.6 High reviews and the usual CI, merge and cleanup process.

The [shared authorization receipt](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919#issuecomment-7996417739) also records the operator's separate approval for T7:

> Approve the isolated draft rehearsal and cleanup

Codex proposed the job and aggregate mechanism in revision 3. The operator's approval accepts concurrent installation and the bounded rehearsal. Delivery remains subject to the plan's evidence and review gates and the operator's merge authority.

## Context and trade-offs

The [#912 failure](https://github.com/vibhanshu-agarwal/optimus-cost-agent/actions/runs/51135591832/job/157917498026) stopped the static job at the dependency audit. Install and all later static steps through live Redis were skipped. The routed jobs completed independently and the aggregate failed. In the [green #926 PR](https://github.com/vibhanshu-agarwal/optimus-cost-agent/actions/runs/51512637159/job/159197462489), the audit and all later static steps succeeded.

Keeping the audit before the static job's project install prevents that one runner from installing when the audit fails. It also suppresses later static results. Moving the audit to the end of the same job would let an earlier failure suppress the audit. Continuing on error would weaken the direct evidence of failure and complicate the required verdict. Separate jobs expose both results and add one hosted runner per event. Delivery compares elapsed time, queueing and billed usage where available. The static runner may begin installing locked project dependencies while the audit is pending or may install dependencies that the audit later flags. Routed test jobs already install independently.

## Adopted rule

- Amend [ADR-052](ADR-052-parallel-ci-jobs-and-documentary-route.md)'s static-job boundary and aggregate dependency list. Run the existing locked scanner in an unconditional GitHub-hosted `dependency-audit` job beside `static-checks`, on the same event commit. Both run on every PR, including documentary PRs, and every push to main. Keep the scanner's inputs and exit semantics, including [ADR-064](ADR-064-expired-dependency-audit-exceptions.md). Workflow security stays in `static-checks`, with live Redis last.
- Keep the audit and static runners isolated. Use pinned setup and checkout, repository contents read access only, no persisted checkout credentials and no repository or environment secrets. Disable shared caching for the audit and keep its locked scanner environment separate from the project install. The audit has no project sync, Node or Redis.
- Keep `clean-environment-recheck` as the required aggregate. Require exact success from the audit, static and route jobs before evaluating the route-specific results. Failed, cancelled, skipped, missing and unknown audit results block the gate. Keep branch protection, route selection, separate main-run evidence, [ADR-054](ADR-054-tool-tests-in-three-ci-shards.md)'s tool shards and [ADR-055](ADR-055-product-tests-in-two-ci-shards.md)'s product shards and coverage floors.

## Verification and rollback

T7 permits one isolated, disposable draft PR with the exact candidate workflow and only a structurally invalid policy entry appended in a rehearsal commit. The entry must be incapable of granting an exception. The draft has no repository or environment secrets or cache shared with trusted jobs and must never merge. Require the real audit to reject the policy, the aggregate to fail, and static and otherwise healthy routed jobs to complete through their prescribed checks. This demonstrates independent scheduling and enforcement of scanner failure. Capture the exact run and fault delta before closing the draft and cleaning up under the recorded authorization. [#918](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/918) owns verification and [#922](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/922) owns the specification follow-up.

If evidence is lost, permissions exceed the boundary, the gate gives a false success or the operator rejects the measured runner cost, hold merges. Restore the prior strict pre-install workflow and its documentation together through a reviewed revert and confirm the required checks on main. Record any decision reversal in a new ADR.
