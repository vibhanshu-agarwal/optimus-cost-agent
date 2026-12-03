# ADR-055: The Linux product tests run in two CI shards with combined coverage

**Status:** Accepted on 2026-12-03 by the operator: "Approved - \"acceptance of ADR-055\"", in the orchestrator chat, after the first shadow run of PR 809 (both product shards, the combine job and the five-part proof passed). The operator commissioned the work the same day ("Start the product job split"). The mechanisms and numbers were agent proposals.

**Date:** 2026-12-03. **Decider:** the operator.

**Relation to earlier records:** supersedes only [ADR-054](ADR-054-tool-tests-in-three-ci-shards.md)'s sentence "The product job stays whole, with coverage" and its "limited by the product job", and its words "all four test jobs", which become five. [ADR-052](ADR-052-parallel-ci-jobs-and-documentary-route.md) Decision 1 describes one product job ("Job 1"); its other rules stand: the floors are "decided once, on one coverage dataset", a reviewed list for the tool files, the partition proof, and equality before any switch. No xdist is used.

## Context

Measured on Linux in the shadow run of PR 806 (one run): the product tests took 14 min 1 s for 13,803 passed tests; the per-file durations sum to 767 s over 358 files; the job took 17 to 18 minutes. The target is 12 minutes. The tool shards' per-file times come from one run of PR 799.

## Decisions

1. The product tests run as two shards, `product-1` and `product-2`, each with coverage. Tool tests keep three shards.
2. A product test file's shard is `sha256(POSIX path) mod 2`. There is no list for the product shards. The measured durations split 400 s and 367 s.
3. Each shard keeps its data file and run record and fails on a failing test. It applies no floor, because half a suite is below the floors by construction.
4. One combine job merges the two datasets and applies the floors once. It refuses anything but exactly the two shards, each on the combining commit and clean checkout, passed, with the dataset its record names. The old plain `product` selection is removed: nothing needs it.
5. The partition proof covers all five jobs. The seven-module comparison accepts a combined dataset with both shards' session records, and refuses one shard alone.
6. The tool shards are rebalanced by measured time: `test_current_measurement.py` (435 s) has a shard to itself.

## Alternatives

| Option | What the code would do | Disposition |
|---|---|---|
| Two shards by hash | 400 s and 367 s; no list to keep; a new file needs no edit | **Proposed** |
| Three shards by hash | 403, 164 and 200 s: the slowest shard stays at 403 s and one more runner is used | Not proposed: no gain in waiting time |
| A product list file | A reviewed list gives a closer balance, but every new or renamed product test file needs a list edit, and an unlisted file needs a default shard | Not proposed: the hash is already within 33 s of even |
| xdist inside one job, with the reviewed `-n 2` | Keeps one job and one coverage session, with the only xdist shape ADR-020 reviewed. Gains 23.5% to 26.2% were measured without coverage, partly under load. The plugin refuses xdist with coverage, so it needs a reviewed change to that rule and worker data merging | Not proposed: a smaller gain for a wider change |
| Keep one product job | As ADR-054 | Not proposed: a switch would reach about 18 minutes |

## What is lost, and what it costs

- Linux CI no longer exercises state and test order shared between the two halves. The serial full Windows run per candidate still does.
- One more runner, and one short combine job after the shards (time not measured).
- If a file's time grows, the hash cannot rebalance it.

## Not verified

The job times on GitHub, the combined coverage's equality with the full job's (the shadow equality job decides it, and the required check is not switched while it reports a loss), and the re-run behaviour of one failed shard.
