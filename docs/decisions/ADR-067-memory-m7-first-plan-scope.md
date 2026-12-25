# ADR-067: Memory M7's first plan, without a reranker and with Q&A keys deferred

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-25.

**Decider.** The operator.

## Context and evidence

M7 is next in ADR-053's order, because M5b closed after its probe ([ADR-066](ADR-066-memory-m5b-scope-and-conditional-skip.md), [#937](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/937)). [Memory design v4](../superpowers/specs/2026-10-22-plan12-memory-design_v4.md) section 8.1 puts a bounded synthetic graph probe at its start.

In paraphrase from the 2026-12-25 planning chat, the operator confirmed M7's requirements in three packages: a project map with cited answers, better everyday search, and predictive context. The confirmed search package included testing a local reranker. The confirmed first checkpoint included writing the answer keys. Claude and Codex proposed three plans, and the operator started the first.

The two spent M1 evaluation sets hold 74 required items. Search found 24 of them and left them out of the context pack. The reports give counts, not which items were packed, and the packer can skip a higher-ranked item that does not fit. The counts bound the left-out items at 0 to 8 in the first 12 results, 9 to 14 in the first 48, and exactly 23 in the first 150. The plan's 0, 9 and 23 assume each pack filled in rank order, which is unverified. [fresh](../../reports/plan12-memory-m1/retrieval-fresh-held-out.json) · [fresh2](../../reports/plan12-memory-m1/retrieval-fresh2-held-out.json)

Claude timed the shipped embedder on two processor threads as a stand-in and halved it for a model with half the layers. That suggests about 0.6 seconds to rerank 48 short entries and 1.9 seconds for 150. It is a sizing proxy, not a reranker measurement.

## Operator selections

The source is Claude's M7 planning chat, 2026-12-25 (Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`). The operator's words, verbatim:

- On scheduling predictive context (excerpt): “As for if predictive context should be its own plan, we can decide later.”
- On the requirements: “Yes, estimate them”
- On the estimate and the three plans: “Start with plan 1”

The operator then selected three options whose text Claude wrote: “Same as M5b (Recommended)” for the drafting and review roles, “12.22 (Recommended)” for the number, and “New worktree, new branch (Recommended)”.

Claude's message presenting the plan listed, under “What you'd be approving”:

> 1. **Leaving out the reranker**, which you had confirmed. By my estimate, a version fast enough to use could reach at most 9 of the 24 pieces of code that search found but left out. Reaching 23 would take about 2 seconds per turn. I timed a stand-in model, not a real reranker.
> 2. **Writing the Q&A test questions at the start of the map plan**, because what counts as a right answer isn't defined until then.
> 3. **The pass mark:** at least 5 percentage points more of the needed code shown, neither project down by more than 2 points, and nothing out of date shown. By my simulation, a real 10-point gain passes about 88% of the time and no gain about 1%.
> 4. **The cost limits:** at most 0.2 seconds more wait in 19 of 20 turns, and 192 MiB more memory.
> 5. **Claude as implementer**, with Fable and then Codex reviewing at each checkpoint.

The same message gave the plan's SHA-256 and said what the option covers: the GitHub issue under #235, and a docs pull request with the plan and this record. It offered “Approve and file” and “Keep the reranker”. The operator selected “Approve and file”.

**Correction to point 1.** “At most 9 of the 24” rested on the rank-order assumption. The counts allow 9 to 14. Codex found this when reviewing this record, after the approval. Claude tells the operator before asking to merge.

## Options and trade-offs

| Question | Option | Trade-off and disposition |
|---|---|---|
| Reranker | Leave it out of this plan | Saves a model download and about a day. A reranker's real speed and value stay unmeasured. Selected. |
| Reranker | Test it with a longer wait limit | Could reach nearly all the left-out items, at an estimated 2 seconds a turn. Passed over. |
| Q&A answer keys | Write them at the start of the map plan | That plan defines a correct answer and what proves a decision was implemented. Search keys are still written now. Selected. |
| Q&A answer keys | Write them now | Closer to the confirmed wording, but the keys would rest on undefined rules. Passed over. |
| Pack detail and pack size | Measure both now, decide shipping separately | Showing more short entries by default conflicts with [ADR-049](ADR-049-model-aware-context-budget-for-haiku-5-5.md)'s exact legacy selection, and more room costs input tokens. Selected with the plan. |
| Implementer | Claude | Continuity with the indexed-turn work. Codex drafted the plan and reviews each checkpoint after Fable. Selected. |

## Decision and authority

1. M7's first plan is Plan 12.22 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)), approved at SHA-256 `5704eb90e2598bac425ed3b810206baa2340ca6502387621a9fdaad62dc925d0`. Claude implements it.
2. The plan does not test a reranker. This changes a requirement the operator had confirmed. Custody of the idea is the #235 entry M7 search follow-ups.
3. The plan writes search answer keys. The #235 entry M7 map and Q&A owns the deferred Q&A keys. The map plan writes them first, on the same repository snapshots, and checks whether its decision linking needs #491, as ADR-053 notes.
4. Work stops at checkpoint 1 for the operator's decision. A search change ships only if it qualifies and the operator releases it. Changing the default pack's detail or size needs its own decision: a successor for a change to ADR-049's exact legacy selection, and approval of the affected ADR-038 and ADR-049 policies for more room.
5. The later M7 plans take a number when each starts.

The pass mark, wait and memory limits, sample sizes, lookup counts and graph bounds are agent-selected values that the operator accepted with the plan. They are not operator requirements.

The operator authorized filing the issue and the docs PR. Checkpoint 1, the key author and key custodian, the Java source acquisition, containers, any embedding download, the sealed search run, checkpoint 2, acpx, Zed and keyring steps, product publication, paid calls and merges each require separate release.

## Open items

1. **Session export.** Obtain the 2026-12-25 Claude export, verify the quoted message and selections, and register its shared turn reference and archive SHA-256 in the decision index.
2. **Predictive context.** The operator has yet to decide whether it is its own plan. Claude raises it when the map plan is done.
3. **Checkpoint 1 disposition.** Record both verdicts and the operator's decision in #940.
