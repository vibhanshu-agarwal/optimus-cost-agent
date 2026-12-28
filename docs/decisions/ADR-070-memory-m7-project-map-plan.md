# ADR-070: Memory M7's second plan, a project map with cited answers

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-28.

**Decider.** The operator.

## Context and evidence

[ADR-067](ADR-067-memory-m7-first-plan-scope.md) records three confirmed M7 packages, three proposed plans, and the operator's decision to start with Plan 12.22 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)). Predictive context's plan placement remains open. Plan 12.22 is delivered and closed: its graph probe passed, and its search change is on for Haiku 5.5 ([ADR-069](ADR-069-added-one-line-entries-for-haiku-5-5.md)). The project map with cited answers is next. In paraphrase, the operator confirmed its eleven requirements on 2026-12-25 as package A.

Claude measured these on the operator's Windows machine while the plan was drafted. They are sizing checks, not checkpoint evidence:

| Question | Result |
|---|---|
| Can today's index supply the links? | No. Its import records keep 82.8% of this project's Python file links, and 88.0% of the links they give are right. |
| Can one background thread build the map? | A trial build linked Hadoop's 12,114 Java files in 41 seconds, with a peak of 123 MiB. The event loop's wake-ups were at most 90 ms late. |
| How often is a decision recorded as delivered in one plain sentence that names the commit? | Never, in the documents tracked at `06d5136`. |

## Operator selections

The source is Claude's M7 planning chat (Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`). The operator's words, verbatim, with UTC times. The operator's local date was 2026-12-28 for all three.

- To the question whether to start planning the project map: “Start planning” (2026-12-27T19:44:49Z)
- To an outline and an offer whose text Claude wrote: “Draft it” (2026-12-27T20:27:43Z). The offer covered the number 12.23 “with this as the next M7 plan”, “the same roles as last time: Codex drafts, Opus 5.6 reviews first, then Fable 5.2, and Claude implements”, and a new worktree and local branch.
- To the finished plan, a selected option whose text Claude wrote: “Approve and file” (2026-12-28T02:58:26Z)

Claude's message presenting the plan listed, under “What you'd be agreeing to”:

> - **Free test:** the map must show at least 5 points more of the needed evidence than today's search, with neither project getting worse.
> - **Paid test:** it must add at least 10 points to both correct answers and supported citations, over 32 questions. That is a small sample: in simulation, a map with no real benefit still passed about 1 time in 10, and a real 10-point gain passed under half the time. More questions would cost more; 48 hardly improved those odds.
> - **"Implemented":** the map says a decision was delivered only if a document says so in one plain sentence naming the commit. No document here does yet, so every decision will first read "implementation not verified".
> - **Size:** projects above 50,000 files are refused. I've only measured up to Hadoop's 15,586.

These bullets summarize the offer. The approved plan defines the full gates and the assumptions behind the simulated odds.

The message said that “Approve and file” covers:

> - approving this exact text
> - creating its GitHub issue under #235, with labels
> - committing the plan, its requirements table, the index entries and decision record ADR-070
> - pushing the branch and opening a pull request

It then said: “I'd ask you separately before merging, starting checkpoint 1, starting any service, opening the sealed questions or making a paid call.” It offered “Approve and file” and “Change it first”.

## Options and trade-offs

| Question | Option | Trade-off and disposition |
|---|---|---|
| Where the map lives | In memory, built by one background thread | No new storage, and nothing stale survives a restart. Each start rebuilds it. Selected. |
| Where the map lives | Redis or a graph database | Survives restarts, but adds storage work before any measured need. Passed over until a scale miss. |
| When a decision counts as delivered | One sentence of the form “ADR-029 is implemented at” a commit reachable from the current one | Misses deliveries recorded in other words. It says nothing that a document does not say. Selected. |
| When a decision counts as delivered | Any sentence that puts a decision, a delivery word and a commit together | Finds more, but credits decisions with work that belongs to another change. Passed over. |
| Size of the paid test | 32 questions, about USD 4 | A small sample with the odds quoted above. Selected. |
| Size of the paid test | 48 questions | Costs about half as much again and hardly changes the odds. Passed over. |

## Decision and authority

1. M7's second plan is Plan 12.23 ([#959](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/959)), approved at SHA-256 `abb023664e0fd33cf9c51dde0739c716a80188e5f7d3afbb6d67c19fe684406b`. It pins its requirements inventory at `0fbed0e3a3a22b746974af89edc14eede8dc4722c32eb247253598fe5cff33e1`. Claude implements it.
2. Answer keys are written and sealed before any candidate work, as ADR-067 requires.
3. Linking saved decisions does not need [#491](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/491). The plan reads active decisions only, never the archive. This is the check that ADR-067 decision 3 asked for.
4. A miss at checkpoint 1 stops the work with nothing added to the product. The map is built switched off, and a miss at checkpoint 3 leaves it off.
5. Written module summaries, topic groups, issue and comment text, a stored map, other graph databases, call links and predictive context stay out, as the plan's first paragraph and its Explicit Exceptions say. Their owners are the named entries on [#235](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235).

The pass marks, sample sizes, file, time and memory limits, the delivery sentence and the spend stop are agent-selected values that the operator accepted with the plan. They are not operator requirements.

Approval covers creating and labelling #959, committing the filing documents, pushing the filing branch and opening the docs PR. Merging, checkpoint work, service starts, each opening of a sealed question set, acpx, Zed and keyring actions, paid calls, product publication and turning the map on each require separate approval under Plan 12.23.

## Open items

1. **Session export.** The operator's export must cover these three replies and Claude's approval offer. Verify the quotations, and register the shared turn references and archive SHA-256 in the decision index. This is owed with the other exports on [#894](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/894).
2. **Checkpoint dispositions.** Record each verdict and the operator's decision in #959.

ADR-067's open item 2, whether predictive context is its own plan, stays open there. Claude raises it when this plan is done.
