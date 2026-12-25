# ADR-066: Memory M5b scope, implementer and the conditional skip to M7

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-25.

**Decider.** The operator.

## Context and evidence

ADR-053 orders M5a, M5b, M7 and M3 part 3. Its open item 2 left one question to a separate operator decision: whether to skip the rest of M5b when its opening probe shows no clear gain. M5a closed with Plan 12.18 (PR #933 at `2b224ef`, PR #935 at `728858d`), so M5b is next. [ADR-053](ADR-053-memory-slice-order-after-m6.md) · [#235 handover](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235#issuecomment-8044616404)

Plan 12.21 time-boxes the opening probe at three working days. The probe scores a new `REFS` lookup ("who uses this symbol?") against quoted `SEARCH`, using mypy and the JDK compiler as oracles. Its verdict is `CLEAR GAIN`, `NO CLEAR GAIN` or `INCONCLUSIVE`, and work stops there for the operator. [Plan 12.21](../superpowers/plans/2026-12-25-plan-12-21-memory-m5b-resolved-references-implementation.md)

## Operator selections

The source is Claude's M5b operator chat, 2026-12-25 (Claude Code session `3f2df919-e57f-4889-ad66-7cab7ee33caf`). Claude's closing message listed four decisions. The third read:

> **If the probe shows no clear gain:** I recommend skipping to M7. The alternative is to keep M5b open for a new plan.

The message said that "Approve and file" accepts all four recommendations. The operator selected Claude's "Approve and file" option. Its label and description are reproduced verbatim below.

> Approve and file
> Approve hash, 12.21, Claude implements, skip rule; file issue and docs PR, no merge

## Options and trade-offs

| Question | Option | Trade-off and disposition |
|---|---|---|
| No clear gain | Close M5b after the probe and go to M7 | Limits the spend to the probe. Resolved references wait for a later plan. Selected as the policy for a valid miss, subject to the CP1 decision. |
| No clear gain | Keep M5b open for a successor plan | Allows a second method and delays M7. Remains available at CP1 through a separately approved successor. |
| Implementer | Claude | Continuity with the indexed tools and M5a's Java work. Selected. |
| Implementer | Codex | Codex drafted the plan. Assigning implementation to Codex would require a different checkpoint reviewer under AGENTS.md. Passed over. |
| Checkpoints | Two, one per stage | Matches the probe's stop. Departs from the three or four in [AGENTS.md](../../AGENTS.md) for this plan only. Selected with the plan. |
| External Java types | Leave out | Library targets can remain unresolved, and unread library supertypes can make source uses ambiguous. The probe measures the resulting losses. Selected with the plan. |
| External Java types | Read class-file signatures | Better coverage for more work and more inputs. Not recommended for this slice. It stays available in #235. |

## Decision and authority

1. M5b is Plan 12.21, approved at SHA-256 `954df2a0e92a382c598758bfa1c4415567c49a5ffe8d16e7e6720372400d6730`. Claude implements it.
2. At CP1, record the verdict and evidence digest in the plan issue and await the operator's disposition.
   - On `CLEAR GAIN`, recommend CP2 and await its release.
   - On `NO CLEAR GAIN`, a valid miss, recommend probe-only closure and M7 under the approved skip policy.
   - On `INCONCLUSIVE`, a required arm is missing or invalid. The plan allows recommending the same closure, and the operator decides whether to adopt it.

   Applying the approved skip specifically to a valid miss is Claude's interpretation of the selection.
3. If the operator confirms closure, leave CP2 unchecked and record M7 as next. Claude holds custody of the remainder in #235 until a successor is assigned.

This answers ADR-053 open item 2 and leaves its order unchanged. The actual disposition is recorded in the plan issue.

The plan's pass marks, sample sizes and the 5-second limit are agent-selected values that the operator accepted with the plan. They are not operator requirements.

The operator authorized filing the issue and docs PR. CP1 execution, CP2, service use, downloads, paid calls, product publication and merge each require separate release.

## Open items

1. **Session export.** Obtain the 2026-12-25 Claude export, verify the quoted message and the selection, and register its shared turn reference and archive SHA-256 in the decision index.
2. **Probe disposition.** Record the verdict and the operator's decision in the plan's issue before the build stage or closure.
