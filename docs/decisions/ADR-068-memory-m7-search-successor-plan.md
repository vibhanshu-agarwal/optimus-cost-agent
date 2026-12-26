# ADR-068: Plan 12.22 v2 tests one larger search result, and the sealed questions keep their own release

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-26.

**Decider.** The operator.

## Context and evidence

[ADR-067](ADR-067-memory-m7-first-plan-scope.md) approved Plan 12.22 v1 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)) and left the checkpoint 1 disposition open. v1's graph probe passed. Its screening of seven settings on 99 known questions found none that met the pass mark, so shipped search stayed frozen and the sealed questions stayed unopened ([search.json](../../reports/plan12-memory-m7/search.json), attempt 3).

Two later trials on the same known questions are not recorded attempts and prove nothing. They pointed to one change: keep what today's search picks and add up to 8,192 more tokens, by Optimus's own count, of one-line entries. In the trial it showed 110 of the 231 needed items instead of 91 and lost none. It gained nothing on the 12 Hadoop practice questions.

## Operator selections

The source is Claude's M7 planning chat (Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`), 2026-12-26. Every question and offered reply below was written by Claude. The operator's words, verbatim:

- To “Replace both sealed question sets with freshly written ones?”: “Replace both”
- To “Prepare a successor plan to test the larger search result?”: “Prepare it”
- To “Approve Plan 12.22 v2 (SHA-256 01947771…), its filing, the #940 update and checkpoint 1 work?”, offered with “Approve v2” and “Stop search work”: “Approve v2”

Before the last answer, Claude's message gave the plan's full SHA-256 and said:

> **What approval covers:** this exact plan, filing it in the repository, updating #940, and the work up to the next stop. Push, PR, merge and shipping still need your separate word.
>
> **The sealed run is also separate.** To save a round trip, you can reply "Approve v2 and the sealed run". I would then open the questions only if the known ones pass and Optimus gains at least 10 points there; otherwise I stop and ask.

The operator did not take that offer, so the sealed run is not released.

**Correction made before the approval.** Claude had first called the price at most USD 0.0041 more per turn. It is per model request. The approved plan and the message above it say so: an Agent turn sends the larger pack once, and a Chat turn that searches sends it up to five times.

## Options and trade-offs

| Question | Option | Trade-off and disposition |
|---|---|---|
| After the screening | One successor test of the larger result | Best trial result, 110 of 231, nothing lost. At best an even chance, chosen after seeing results, and about 42% more pack in each request that carries it. Selected. |
| After the screening | Stop search work | No more cost, and the map plan builds on today's search. Passed over. |
| Size of the addition | 8,192 tokens | The only trial size that passed the five-point mark. Selected with the plan. |
| Size of the addition | 2,048 or 4,096 tokens | Cheaper, but +0.9 and +3.2 points on Haiku 5.5 against a mark of five. Passed over. |
| Form of the addition | Today's picks kept, one-line entries added | Cannot drop anything shown today. Selected with the plan. |
| Form of the addition | The same room with a 45% share for one-line entries | As good in the trial, but it reshuffles today's result. Passed over. |
| Sealed questions | Release them after the known questions pass | One more round trip, and the operator sees the known result first. Selected. |
| Sealed questions | Release them in advance, on a condition | Saves the round trip. Offered and not taken. |

## Decision and authority

1. Plan 12.22 v2, SHA-256 `019477715c735e6ae4526171190b2fa84b29037471d8f4320eaa248a63927b3d`, replaces v1, which moves unchanged to the archive. The pass marks, the sealed questions and the implementer do not change.
2. v2 tests one candidate, on both profiles, as the product would really send it. It stays off unless it qualifies. If it does not, it is removed, and shipped search is the map plan's baseline.
3. The sealed questions are opened once, only if the known questions pass, and only on the operator's separate release.
4. A qualified candidate ships only on a further release, for Haiku 5.5 alone, with an accepted successor to [ADR-049](ADR-049-model-aware-context-budget-for-haiku-5-5.md)'s budget and a new launch approval.

The size, the form of the addition, the estimates and the ten-point condition are agent-selected values. They are not operator requirements.

The approval covers filing v2 in the repository, updating #940 and the checkpoint 1 work. Pushing, opening or merging a PR, the sealed run, checkpoint 2, acpx, Zed and keyring steps, and paid calls each require separate release.

## Open items

1. **Session export.** Extend ADR-067's owed Claude export to 2026-12-26, verify the words quoted here, and register the shared turn reference and archive SHA-256 in the decision index.
2. **Checkpoint 1 disposition.** This answers ADR-067's item 3 for the graph probe and for v1's screening. The result of v2's test and the operator's decision on it are recorded in #940.
