# ADR-054: The Linux tool tests run in three CI shards

**Status:** Accepted on 2026-12-02 by the operator: "Tool tests in 3 shards", in the orchestrator chat, answering how to proceed when two jobs cannot reach 12 minutes. A later answer in the implementer chat, "Two jobs, shadow", conflicted with it; asked about both, the operator confirmed there on the same day: "Tool tests in 3 shards (Recommended)". An unpublished draft until its first merge.

**Date:** 2026-12-02. **Decider:** the operator, for the shard count. The mechanisms and the range below are agent proposals.

**Relation to [ADR-052](ADR-052-parallel-ci-jobs-and-documentary-route.md):** amends only the job count of its Decision 1 and the 12-minute full-PR target of its acceptance condition 5. Everything else in it stands.

## Context

Estimates only: they come from progress-line timestamps of four Linux runs, with files placed by a Windows collection order. They are test seconds, without checkout, install, start-up or validation. No per-test Linux durations exist yet.

| Estimate | Seconds |
|---|---|
| Product tests, one job | 653 to 870 |
| Tool tests, one job | 1,042 to 1,515 |
| Tool tests, slowest of three shards as listed | 349 to 508 |

Two jobs would leave the tool job at about 18 to 27 minutes in all, so the two-job shape cannot meet 12 minutes.

## Decision

1. The tool list runs as three shards, without coverage and without xdist. The product job stays whole, with coverage.
2. `tests/ci-tool-job.txt` holds the three shards. Every listed file is in exactly one shard; the shards are balanced by the estimates above. The partition proof covers all four test jobs.
3. The full-PR target becomes a range to be confirmed by shadow runs, not a promise: **about 12 to 16 minutes**, limited by the product job. The documentary target is unchanged.
4. The 96 listed files stay. Coverage equality is proven in CI: a shadow step compares the product job's coverage with the full job's on the same commit, and names every lost line and branch. The required check is not switched while it reports a loss; the responsible files move to the product job.

## Alternatives

| Option | Estimated slowest job | Disposition |
|---|---|---|
| Two jobs | 18 to 27 min | Not chosen |
| Three tool shards | 12 to 16 min | **Accepted** |
| Three shards, and the product job split with combined coverage | 7 to 10 min | Not in scope; a possible later step. It changes the coverage gate and its validity check |
| Two jobs, xdist on the tool job | 13 to 20 min | Not chosen: the plugin's limits stay |

## Not verified

The estimates, the shard balance and the range. The first shadow runs log per-test durations, and shards are rebalanced from them.
