# ADR-073: Plan 12.23 v5 allows one second attempt at the project map's Hadoop timing, and corrections after its first trial and its first long check

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-29 (the second attempt), 2026-12-30 (both corrections) and 2027-01-01 (the opening of the sealed questions).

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

Both rows end the clock before the hold-back is undone. The correction of v3, built on 2026-12-30 (code `25ca878`), undid it as the last step of the lookup, inside the clock. There a collection that had been put off could still start: 3 of 2,400 lookups on all 100 targets went over 250 ms (272, 279 and 295 ms). No trial of that code ran.

An earlier draft of this record compared 750 lookups with the hold-back and 750 without. Claude withdraws both figures. The two ways had taken turns lookup by lookup, so one did collections that the other had put off.

Claude then measured prototypes that undo the hold-back on another thread, after the lookup has returned. In blocks of their own, while the operator used the computer, these are sizing checks too:

| Undone by a waiting thread, 20 ms after the last lookup | Lookups | Over 250 ms | Slowest |
|---|---|---|---|
| The ten slowest targets, without a pause | 500 | 0 | 225 ms |
| All 100 targets, with pauses of 0 to 60 ms | 1,000 | 0 | 222 ms |
| The ten slowest targets, during four map updates | 115 | 0 | 229 ms |

The pause of a collection does not go away; it mostly comes after the answer. In the first row 277 of 500 lookups ran out of time for checking all their rows, in the second 50 of 1,000. Why is not established. The form that was built after these runs is not timed in them. So a trial can still miss.

The first form that was built (code `3827ac9`) had a fault that these studies did not show and a try-out of the long check did, on 2026-12-30. A lookup that began just as the waiting thread undid both had to wait for that thread, or got the put-off collection inside it. The thread now undoes them one after the other, and without the lock that a lookup needs: the usual turns 20 ms after the last lookup, the collection 30 ms after that. It takes that lock afterwards, and gives up its thread turn once just before, so that it seldom loses a turn while it has the lock. That makes such a wait rarer and sets no limit on it: a lookup that waits for the lock cannot end that wait itself. A lookup's time now also runs from its call. Before, it ran from the moment the lookup had its short turns, so one that begins late now has less time left for its checks. Measured with the hold-back alone, without a map, beside a thread that parses, with pauses of 18 to 80 ms:

| Code | Lookups | Took over 5 ms to begin | Slowest to begin | Collections over 20 ms inside one |
|---|---|---|---|---|
| `3827ac9` | 2,450 | 208 | 158 ms | 4 |
| As corrected | 3,450 | 67 | 64 ms | 0 |

Two earlier runs of `3827ac9` are not in the table, because their pauses ended at 45 ms: 286 of 3,000 took over 5 ms, with two such collections inside. Before the last step was added, the turn given up before the lock, the corrected form gave 50 of 3,450 and 37 ms at worst; that step falls later than the slow starts and is not why they differ. What is left falls mostly in the moment when the usual turns come back. This is the same mechanism under the same approved rules, so v4 stayed as it was.

The long check that v4 asks for ran on 2026-12-30 (code `7708c94`) while the operator used the computer, and failed. It made 30,316 lookups, 316 of them beside ten map updates:

| What v4 asks | Found |
|---|---|
| No collection over 20 ms beside a lookup | 2, of 62 and 43 ms. Their lookups took 186 and 163 ms |
| No lookup over 250 ms | 3: 250.9, 253.7 and 275.0 ms, with no such collection beside them |
| Both settings back within 1 second | Met: at most 252 ms after a batch |

In the whole run 326 collections took over 20 ms, the longest 351 ms.

The record fits this course: each of the two lookups began just as the usual turns came back, lost its thread turn before it could say that it ran, and still had none 30 ms later, when the collection came back. It does not prove when the turn was lost or came back. The lookup of 250.9 ms began in the same moment. The other two slow ones fell in the minutes after another worktree's full test suite had begun.

Claude then measured the hold-back alone, without a map, beside a thread that parses, with pauses of 19.9 to 23 ms. These are sizing checks, not checkpoint evidence:

| From the usual turns to the collection | Lookups | Slowest to begin | Collection switched on inside one |
|---|---|---|---|
| 30 ms | 9,779 | 90 ms | 13 |
| 100 ms | 11,067 | 42 ms | 0 |
| 200 ms | 11,421 | 34 ms | 0 |

In the last two rows the collection never came back in the blocks that were measured. In another 2,400 uses with 200 ms, after pauses of 219 to 240 ms, it came back in 1,319 pauses, and none of the 16 collections over 20 ms fell inside a use. Neither shows how the real map behaves.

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

Claude read this as “Allow the fix” for v3, with the runs that need a quiet computer held until the end of the operator's day, and told the operator so. Claude's message with the question named v3 by its SHA-256, the code change, its reviews, two new trials, the full Windows test run, the final timing and the temporary test database as covered. It also said:

> **If a new trial or the final timing misses, breaks off or is invalid, checkpoint 1 ends without a pass.** I won't ask for another fix.
>
> **Not covered:** opening the 80 questions, pushing, or a PR. I'll ask about those separately.

After the studies had shown that v3's correction was not enough:

- To “Do you approve version 4 of the plan?”, offered with “Approve version 4” and “Stop here”: “Approve version 4” (2026-12-30T05:29:53Z)

Claude's message with the question said, among other things:

> 1. **The fix:** Python's memory clean-up is switched back on by a separate thread, 20 ms after the last look-up ends, so it no longer falls inside a look-up. The pause itself doesn't go away; it mostly comes after the answer.
> 2. **A long check before the first trial:** all 30,000 look-ups, plus those during ten map updates, must stay at or under 250 ms. It takes a bit over an hour, and you can keep working meanwhile.

It then said what the approval covers:

> - **Today:** filing version 4 locally, building the fix, both reviews and the long check.
> - **At the end of your day, on your word:** two trials, the full Windows test run, the live test with its temporary database, the practice run and the final timing. That's about 4 hours, plus up to 1½ if the long check has to be repeated on a quiet computer.
>
> **It doesn't cover** opening the 80 questions, pushing or a PR. As before, if a trial or the final timing misses, checkpoint 1 ends without a pass. If the long check fails for good, no trial starts and I come back to you.

After the long check of v4 had failed:

- To “Do you approve version 5 of the plan?”, offered with “Approve version 5” and “End checkpoint 1”: “Approve version 5” (2026-12-30T11:37:41Z)

Claude's message with the question said, among other things:

> **The repair:** the clean-up waits 200 ms instead of 30 before it may resume. In a small test without the real map, none of the 16 long clean-ups fell inside a look-up. Only the new check can prove it, and I can't promise a pass.
>
> **What version 5 changes**
> - All limits stay the same.
> - The clean-up must be seen to resume in at least 1,000 pauses. This was my reading of version 4; now it is a fixed condition.
> - The limit of 1 second for it to resume stays, but with less room: the slowest was 0.25 s and will now be about 0.17 s later.
> - If a long clean-up overlaps a look-up again, I stop repairing this and come back to you.

It then said what the yes covers:

> - **Now:** filing version 5 locally, the repair, both reviews and the new check.
> - **This evening, on your word:** the two trials, the full Windows test run, the live test, the practice run and the final timing.
> - **Not covered:** opening the 80 sealed questions, pushing, or a pull request.

After every run before the opening had passed:

- To “May I open the 80 sealed questions, once, and score them?” (asked 2027-01-01T01:01:12Z), offered with “Open them” and “Not yet”: “Open them” (2027-01-01T05:06:29Z)

Claude's message with the question named the earlier failures, as item 6 of the decision below asks:

> - **29 Dec, timing:** it missed its limit, with a map update taking 16.4 s of 15. It now takes 9.7 s.
> - **29 Dec, first trial:** stopped by one look-up of 253.4 ms against the 250 ms limit.
> - **30 Dec, first long check:** failed, because memory clean-ups ran during look-ups. That was repaired.
> - **30 Dec, second long check:** 94 slow look-ups while the computer was in use. The quiet repeat had none.

It also said that Fable 5.2, as custodian, opens the questions, what counts as a pass, that there is no second try, and that pushing and a PR would be asked separately. An answer of the same words on 2026-12-29 was for a full Windows suite that then failed; nothing was opened on it.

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

After the studies of v3's correction (recommended by Claude and Codex, who also agreed the text of v4; Fable 5.2 agreed with the principle before its last form):

| Option | Trade-off and disposition |
|---|---|
| Undo the hold-back on a waiting thread, and check 30,000 lookups before the first trial | Goes at the measured cause and shows problems before a trial counts. More work, and only about 20 ms to spare. Recommended. Selected. |
| Trials of v3's correction as it is | No further building. The studies showed a real risk of a miss, and a miss ends checkpoint 1. Offered as not recommended. Passed over. |
| Stop here | No further work. Checkpoint 1 ends without a pass. Offered as an alternative. Passed over. |

After the failed long check (recommended by Claude, Fable 5.2 and Codex; Codex also checked the text of v5, Fable 5.2 a draft of it, and the filed text holds what Fable asked for):

| Option | Trade-off and disposition |
|---|---|
| 200 ms instead of 30 before the collection comes back, then one new long check | The smallest change, aimed at the likely cause, every limit kept. The check may still fail. Recommended. Selected. |
| Keep the code and relax the rule | Fastest. It loosens a limit after missing it. Offered as not recommended. Passed over. |
| Another technique for the collection | Might shorten the collections themselves. Untested, and it affects the whole process, so it belongs in checkpoint 2. Offered as not recommended. Passed over. |
| End checkpoint 1 | No more time spent. Nobody learns whether the map helps. Offered as an alternative. Passed over. |

## Decision and authority

1. Plan 12.23 v5, SHA-256 `b1300cb336010e3277dfcfa86d14a75c1cf53f5b75c3cc778d1bc5e4b253522b`, replaces v4, SHA-256 `87bf3acdc927fd2b6e45933033a198651dca28217c60597d7d419f8735608303`. That replaced v3, SHA-256 `d6911e8ea690a1286b0104cc71a1612caf0b938e8f887b66bbecdbbc319ba7b9`, which replaced v2, SHA-256 `5abad7416096c83654d1a0520da3fb8ba6ebce6843fbec2bc4f12f7870c2964b`. v1 to v4 move unchanged to the archive. The marks, the pins, the workload, the timing tool, the scoring, the sealed questions and the implementer stay.
2. The listing of admitted names, `FilePolicy.names()`, gets faster. It must give the same results and read the same ignore files as before. The map is not its only caller: shipped features that list the project's files, such as the memory listing and the dependency commands, use it too. They get the same results, and share a table of at most 131,072 kept answers in the process, an estimated 36 MiB.
3. While `ProjectMap.lookup()` runs, Python's automatic collection of cycles is held back in the whole process. A waiting thread undoes that and the short thread turns of a lookup: it tries to set the turns back no earlier than 20 ms after the last lookup has ended, where no scan keeps them short, and the collection at least 200 ms after that attempt. Lookups that follow each other closely can put this off without end, those within about 220 ms the collection alone, so checkpoint 2 must limit that time before Chat or `/map` can use the map. A lookup's limits and the rules for its checks and its page stay. Which rows are checked in time can change. Nothing else in the product changes for the timing.
4. Before the first new trial, 30,000 lookups and those during ten map updates must all stay at or under 250 ms, with no long collection beside one. v4's check failed. v5 allows one new first run, and one repeat of it on a quiet computer if that first run began outside the start conditions and slow lookups were its only fault. If this check fails for good, no trial starts and the operator decides. If a long collection overlaps a lookup again, the hold-back gets no further correction in this attempt. Two trial runs of the corrected code follow. Both must finish, meet every mark and show each of the 15 changes at or below 12.0 seconds at its latest time. A started trial that misses any of this, is invalid or does not finish ends checkpoint 1 as evidence only, without another correction. A trial never counts as the pass.
5. The final timing comes last, on reviewed and frozen code that passed the full Windows suite, the live test and the practice comparison. If it misses, is invalid or does not finish, checkpoint 1 ends as evidence only.
6. The first miss, the stopped trial and the failed long check stay on record. All three are named to the operator with the question whether to open the sealed questions.

The 12.0-second limit, the 20 ms, the 200 ms between the two steps, the size of the long check, its pauses and the 1,000 of them in which both settings must be seen set back, the number of trials, the memory and load limits and the order of the runs are agent-selected values. The operator accepted them with the plan. They are not operator requirements.

v4 gave neither the time between the two steps nor the number of pauses. Claude chose 30 ms and 1,000 of the 4,614 pauses over 50 ms, before the check that failed; it had 2,295. One reading of Claude's is still in no version of the plan: a lookup that ends in time, but too late to check its own file, is counted in the long check and does not fail it, because no mark is set on that there. Codex accepts it.

The approval covers the local work named above. Pushing, opening or merging a PR, opening the sealed questions, checkpoint 2, other services, acpx, Zed and keyring actions, paid calls and turning the map on each require separate approval.

## Outcome

Every run named above passed in the night to 2027-01-01: the new long check at its one repeat on a quiet computer, both trials, the full Windows suite, the live test, the practice comparison and the final timing. Then the sealed comparison ran once, on `06718ca`, and passed: 122 of 221 needed facts were shown with the map and 46 with today's search, a gain of 30.9 points averaged over the questions, where 5 are asked. The figures are in [free.json](../../reports/plan12-memory-m7-map/free.json) and [scale.json](../../reports/plan12-memory-m7-map/scale.json), the report in #959.

One thing was done otherwise than the message with the question said. Fable 5.2 made the last checks and gave the go, but the process belonged to Claude's session, so that it could not end with Fable's turn. What it printed went to a folder that only Fable reads. The operator was told this at 05:14:32Z, after the run had started at 05:14:14Z and before the questions were opened at 05:19:02Z.

This record was drafted as ADR-071. Another record took that number on main first, so comments in #959 that name ADR-071 for the second timing attempt mean this one.

## Open items

1. **Session export.** Extend ADR-070's owed Claude export to 2026-12-30, verify the words quoted here, and register the shared turn reference and archive SHA-256 in the decision index ([#894](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/894)).
2. **What follows.** Checkpoint 1 passed. Checkpoint 2 is a separate decision of the operator, recorded in #959.
