# ADR-071: Plan 12.23 v3 allows one second attempt at the project map's Hadoop timing, and one correction after its first trial

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-29 (the second attempt) and 2026-12-30 (the correction).

**Decider.** The operator.

## Context and evidence

[ADR-070](ADR-070-memory-m7-project-map-plan.md) approved Plan 12.23 ([#959](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/959)). Its checkpoint 1 needs two passes: a free comparison on sealed questions, and a timing of the map on Hadoop. Version 1 says that a miss stops the work.

The timing of 2026-12-29 missed one mark ([scale.json](../../reports/plan12-memory-m7-map/scale.json), attempt `2026-12-29T16:16:47.012908+00:00 56512`, code `ebe1e27`). The slowest of its 15 changes took up to 16.4 seconds to reach the map, and 15 are allowed. Between seven and ten of the 15 were over, depending on which end of the measured range is read. Every other mark was met. The sealed questions stay unopened.

As the plan asks, a second thread parsed other files beside the map all the time. In a separate check without it, the same kind of update took 4.4 to 4.7 seconds.

An earlier run with the same product code took 13.97 seconds at most. Why the later run was slower is not established: neither run recorded the free memory.

Every update lists the project's files and judges each name against the file rules. Claude measured a trial version of that step on Hadoop's 15,499 admitted names, beside a second parsing thread. These are sizing checks, not checkpoint evidence:

| Listing and judging the names | Time |
|---|---|
| Today's code | 6.4 to 6.6 s |
| Each folder's rules worked out once | 5.0 to 5.2 s |
| Also keeping what a rule said of a name, between updates | 2.2 s, once a first update had filled the trial version's table, which had no limit |

The names, their order, the count of unlisted folders and the policy revision were equal on Hadoop and on this project. A whole update was not measured. Claude expects 9 to 12 seconds by arithmetic.

The faster listing was built, reviewed and tried that evening (code `488a4a1`). Its first trial showed every change within 10.52 seconds, but one lookup took 253.4 ms, and 250 ms are allowed. Every other mark was met. The slowest lookup of the three earlier full runs had taken 217.5, 228.1 and 237.0 ms.

Claude then measured the same lookups on Hadoop beside a second parsing thread. While the map is loaded, one automatic collection of cycles by Python's garbage collector can stop them for up to 0.15 seconds. These are sizing checks, not checkpoint evidence:

| 2,000 lookups each | Over 250 ms | Slowest |
|---|---|---|
| As it was | 2, each across a collection | 270 ms |
| Automatic collection held back during a lookup | 0 | 229 ms |

The trial kept no record of collections, so it is not proven that its own slow lookup was one.

Both rows end the clock before the hold-back is undone. The first version Claude built, on 2026-12-30, undid it inside the clock and too late: 3 of 900 lookups went over 250 ms, and 0 of 900 without it. Claude changed the order of the two closing steps before any trial. The ten slowest lookups, 750 times each way while the operator used the computer, then gave 1 over 250 ms (258 ms) with the hold-back and 8 (slowest 438 ms) without. So a trial can still miss.

## Operator selections

The source is Claude's M7 planning chat (Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`). Claude wrote the question and both offered replies. The operator's words, verbatim, with UTC time:

- To “Allow one second attempt with a faster map update, under version 2 of the plan?”, offered with “Allow it” and “Stop here”: “Allow it” (2026-12-29T17:04:07Z)

Claude's message with the question said, among other things:

> - **Not proven yet:** I haven't measured a whole update with it. I expect about 9 to 12 seconds.
> - **Safeguard:** two trial runs must first show every change within 12 seconds, or I stop and come back to you.
> - **If it fails again:** if the second timing misses, breaks off or is invalid, checkpoint 1 ends without a pass.

It then said what the answer covers:

> **What "Allow it" covers**
> - Version 2 of the plan, which adds only the rules for this second attempt and a requirement for enough free memory.
> - The code change, reviews, full Windows test run and timing runs, all kept on this computer.
> - The temporary test database for the live test and practice questions, deleted afterwards.
> - No paid calls or downloads. It should take me about 5 to 7 hours if nothing turns up.
>
> It does not cover opening the 80 questions, pushing, or a PR. I'll ask you about those separately.

After the first trial had stopped the attempt:

- To “Allow the look-up fix and two new trials, under version 3 of the plan?”, offered with “Allow the fix” and “Stop here”: “We need the fix but the computer would be busy during this time. A quiet period will not be possible until the end of the day” (2026-12-30T02:17:49Z)

Claude read this as “Allow the fix”, with the runs that need a quiet computer held until the end of the operator's day, and told the operator so. Claude's message with the question named v3 by its SHA-256, the code change, its reviews, two new trials, the full Windows test run, the final timing and the temporary test database as covered. It also said:

> **If a new trial or the final timing misses, breaks off or is invalid, checkpoint 1 ends without a pass.** I won't ask for another fix.
>
> **Not covered:** opening the 80 questions, pushing, or a PR. I'll ask about those separately.

## Options and trade-offs

| Option | Trade-off and disposition |
|---|---|
| One second attempt with a faster update, the limit unchanged | Goes at the largest measured part that can shrink without changing a result. A whole update was not yet measured, and it is chosen after seeing a miss. Recommended by Claude, Fable 5.2 and Codex. Selected. |
| Repeat the timing on the same code | About half an hour. The two earlier passes had 6 to 7% to spare, so another pass would prove little. Offered as not recommended. Passed over. |
| Raise the limit | No code change. It moves the goal after a miss. Offered as not recommended. Passed over. |
| Stop here | No further work. It gives up the map before the sealed questions show whether it helps. Offered as not recommended. Passed over. |

After the first trial (recommended by Claude and Codex, who also agreed the text of v3):

| Option | Trade-off and disposition |
|---|---|
| Hold automatic collection back during a lookup, then two new trials | Goes at a cause that was measured, the limit unchanged. It is a second change after a miss, and a trial can still fail. Recommended. Selected. |
| Run the trials again as it is | No code change. About one lookup in 1,000 was too slow, and the three runs make about 1,000. Offered as not recommended. Passed over. |
| Less time for a lookup's checks | Simple. It does not stop a pause, and fewer lookups finish their checks. Offered as not recommended. Passed over. |
| Take the map out of the collection for good | Shorter pauses all the time. Cycles among all other objects of that moment would never be freed. Offered as not recommended. Passed over. |
| Raise the limit | No work. It moves the goal after a miss. Offered as not recommended. Passed over. |
| Stop here | No further work. Nobody learns whether the map helps. Offered as not recommended. Passed over. |

## Decision and authority

1. Plan 12.23 v3, SHA-256 `d6911e8ea690a1286b0104cc71a1612caf0b938e8f887b66bbecdbbc319ba7b9`, replaces v2, SHA-256 `5abad7416096c83654d1a0520da3fb8ba6ebce6843fbec2bc4f12f7870c2964b`. v1 and v2 move unchanged to the archive. The marks, the pins, the workload, the timing tool, the scoring, the sealed questions and the implementer stay.
2. The listing of admitted names, `FilePolicy.names()`, gets faster. It must give the same results and read the same ignore files as before. The map is not its only caller: shipped features that list the project's files, such as the memory listing and the dependency commands, use it too. They get the same results, and share a table of at most 131,072 kept answers in the process, an estimated 36 MiB.
3. While `ProjectMap.lookup()` runs, Python's automatic collection of cycles is held back in the whole process. Its limits and the rules for its checks and its page stay. Which rows are checked in time can change. Nothing else in the product changes for the timing.
4. Two trial runs of the corrected code come first. Both must finish, meet every mark and show each of the 15 changes at or below 12.0 seconds at its latest time. A started trial that misses any of this, is invalid or does not finish ends checkpoint 1 as evidence only, without another correction. A trial never counts as the pass.
5. The final timing comes last, on reviewed and frozen code that passed the full Windows suite, the live test and the practice comparison. If it misses, is invalid or does not finish, checkpoint 1 ends as evidence only.
6. The first miss and the stopped trial stay on record. Both are named to the operator with the question whether to open the sealed questions.

The 12.0-second limit, the number of trials, the memory and load limits and the order of the runs are agent-selected values that the operator accepted with the plan. They are not operator requirements.

The approval covers the local work named above. Pushing, opening or merging a PR, opening the sealed questions, checkpoint 2, other services, acpx, Zed and keyring actions, paid calls and turning the map on each require separate approval.

## Open items

1. **Session export.** Extend ADR-070's owed Claude export to 2026-12-30, verify the words quoted here, and register the shared turn reference and archive SHA-256 in the decision index ([#894](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/894)).
2. **Outcome.** The result of the second attempt and the operator's decision on it are recorded in #959.
