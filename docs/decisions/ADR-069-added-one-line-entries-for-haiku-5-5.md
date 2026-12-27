# ADR-069: Haiku 5.5's context pack gains up to 8,192 tokens of one-line entries

**Status.** Accepted-with-open-items. Effective on the operator-approved merge.

**Date.** 2026-12-27.

**Decider.** The operator.

## Context and evidence

[ADR-049](ADR-049-model-aware-context-budget-for-haiku-5-5.md) gives one registry entry, `anthropic/claude-haiku-5.5`, a pack budget above [ADR-038](ADR-038-context-index-retrieval-tools-and-caching.md)'s 16,384 tokens, and says that changing its target needs a qualification and a new launch approval. [ADR-068](ADR-068-memory-m7-search-successor-plan.md) set the test for one change, Plan 12.22 v2 ([#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940)): keep everything today's search picks and add up to 8,192 tokens of one-line entries, each naming a function, class or file without its code.

It passed every mark. The runs are attempts 4 to 6 of [search.json](../../reports/plan12-memory-m7/search.json):

| Run | Needed items shown | Lost |
|---|---|---|
| 99 known questions | +10.05 points | None |
| 60 sealed questions, opened once by Fable 5.2 | +15.14 points, lower bound +10.28 | None |
| Peak memory, 20 known prompts per project | +3.0 MiB of the 192 allowed | Not measured |

ADR-068 lists what these runs do not show. The main limit: they show more of the needed code in the request, not better answers.

## Operator selection

The source is Claude's M7 planning chat (Claude Code session `22052453-2e58-4a5b-af84-e76ccf4330e2`). Claude wrote the question and the offered replies. The operator's words, verbatim:

- To “Approve ADR-069, the Windows suite exception, and opening the checkpoint 2 PR?”, offered with “Approve all three” and “Rerun Windows first”: “Approve all three” (2026-12-27T15:24:30Z)

Claude sent the draft of this record (SHA-256 `hex:ccbc25cc3e9523471eb926373d948133542be8ac23f74e7d6563e599b23727f3`) with that question. Since then only the status line, this section and the word “Accepted” in the first option have changed.

The delivery check and the live checks that acceptance depends on had passed before the question was asked: attempt 3 of [delivery.json](../../reports/plan12-memory-m7/delivery.json), and the live scenario recorded on [#940](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/940).

This record does not decide the other two parts of the answer. They are the failed native Windows suite, accepted as the known problem in [#608](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/608), and the push and PR. Both are on #940.

## Decision

1. Only `anthropic/claude-haiku-5.5` gets the addition, as `extra_signature_tokens: 8192` beside its existing `input_target_usd: "0.012288"`. Every other model keeps ADR-038's budget, and no other entry may set more than 8,192, the most that was measured.
2. The pack is built as ADR-049 says, then the one-line entries are added. Nothing already picked is dropped or shortened. The whole pack still never passes ADR-049's ceiling, the smaller of 32,768 tokens and a quarter of the model's usable input.
3. The pack's cost target rises from USD 0.012288 to USD 0.017408 at the registry's price. It covers the pack, not the whole request. That is 8,192 tokens at USD 0.625 per million, or USD 0.00512 more, with every token priced as a cache write.
4. If the larger request does not fit the model, the smaller pack from the same preparation is tried once, beside the conversation as it stands. Only if that does not fit either is the conversation history shortened, which can make a paid summary call. So the added entries never cost a conversation a summary. A pack without added entries keeps today's order: the history is shortened first, then the smaller pack is tried.

   The smaller pack is the legacy pack of at most 16,384 tokens, which holds less than today's usual pack. Where today's pack has no legacy version to go back to, it is today's pack itself, without the added entries. That happens when nothing had been added to the legacy pack, or when the files the turn must show whole take more than 16,384 tokens by themselves. The record and `/why` name the pack really sent.

   The larger pack makes this step somewhat more likely, but it stays rare: beside the longest history kept whole, the prompt and the search results together must pass about 52,000 bytes.
5. The budget policy version changes from `m2c-v1` to `m7-v1`. The label is shared, so every model's records and `/why` show the new version, although only Haiku 5.5's budget changes. Records written before the change keep their meaning. In `/why`, one phrase about a later retry now says "that pack's files" instead of "the legacy pack's files".

This record replaces ADR-049's target, policy version and pinned hashes. The rest of ADR-049 stands.

## Cost

The target is a guide, not a cap. A pack at the ceiling costs about USD 0.0205, as under ADR-049.

In the tests the addition averaged about 8,160 tokens by Optimus's own count. At the full allowance it is estimated to cost USD 0.0041 per model request. That is 8,192 tokens at Haiku 5.5's plain input price of USD 0.50 per million. Optimus's count usually runs high, so the real cost should be lower, but the count is not a proven upper bound. The plain price applies because the pack comes after the part of the request that is cached, so it is neither written to the cache nor read from it. Item 3's USD 0.00512 is higher because the target prices every token as a cache write.

Trying the smaller pack sends no extra request, because the choice is made before anything is sent. Shortening the history can still cost a summary call, when the smaller request does not fit either.

Provider retries aside, an Agent turn sends the larger pack once. A Chat turn that searches can send it up to five times, which adds an estimated USD 0.02 across the five requests at the full allowance.

A launch without Auto runs on Haiku 5.5 unless another model is set, so its turns get the addition. Auto gets it only on turns it gives to Haiku 5.5. Auto's `easy` tier tries its cheapest model first, today GPT-6 Luna, whose pack does not change, and turns to Haiku 5.5 once Luna has stopped in that launch. The addition stays on Haiku 5.5: Auto moves a turn to a stronger model only in Agent mode, after planning has got stuck, and the pack goes only with a turn's first planning request.

## Effect on launch approvals

The registry's identity changes, so **every existing launch approval stops matching and must be renewed once**, the operator's own included.

| Composition | Before | After |
|---|---|---|
| Shipped and attached | `hex:25cf0daf93bbaa42bbd3dbefbdf4b9404f3e5944dafc8890bdebf612e9f32740` | `hex:2b96b0f4807870f4777f3fa2bc219d74af824dfcd19fa5f3fb1cff8eab918997` |
| Auto | `hex:1f71fe07526190f60adb50c24d847fa09015f5a99624a252322797b38c80529a` | `hex:05bec5d695ce34b84d5bdbac7666ae04813d94b7b3e250b0cc62b2581759d75d` |

Two test-only profiles move with them: qualification to `hex:50eb41d4cf8fbe5d65560c8d98532abe4d4ab04ed21c24d17ad90fb11b257173` and evaluation to `hex:a029d1a79bfa8ed826f0cb6cb938ab019f19e231a1205740f17e847721a499c1`.

A Gateway that was started before the change refuses requests, at no charge, until it is stopped and started again.

The index does not change and is not rebuilt. Removing the one setting restores the earlier registry identity and pack, which is the way back.

## Options and trade-offs

| Option | Trade-off and disposition |
|---|---|
| Turn it on for Haiku 5.5 | More of the needed code in each request, for an estimated USD 0.0041 more per request at the full allowance. Accepted. |
| Leave it off | No added cost and no renewed approvals. The measured gain is not used, and the project map plan builds on today's search. |
| Turn it on for every model | Only Haiku 5.5 was qualified for shipping. The other profile was tested for harm, not chosen. Not proposed. |
| Raise `input_target_usd` instead | One number instead of two, but it would also change which files today's search picks. That was not tested. Not proposed. |

## Decision and authority

The size, the form of the addition, the order in item 4 and the field name are agent-selected values. They are not operator requirements.

Acceptance covers this budget for Haiku 5.5 and nothing else. It takes effect only on the operator-approved merge of the PR that files it, and only if checkpoint 2's delivery check and live checks pass. Launch approvals, push, PR, merge, Zed checks and paid calls each keep their own release.

## Open items

1. **Session export.** Extend ADR-067's owed Claude export to cover the acceptance, verify the quoted words, and register them in the decision index.
