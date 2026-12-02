# ADR-053: Schedule M5a, M5b, M7 and M3 part 3 after M6

**Status:** Accepted-with-open-items. Effective on the operator-approved merge.

**Date:** 2026-12-02.

**Decider:** The operator.

## Context and evidence

ADR-050 put M6 ahead of all four slices and left their relative order open, superseding the delivery-order sentences in ADR-031 and memory design v4. Design v4 §8.1 already requires the L2 probe at the start of M5b. [ADR-050](ADR-050-memory-m6-before-m5a-m7-and-m3-part-3.md) · [ADR-031](ADR-031-project-memory-and-evidence.md#decision) · [Memory design v4](../superpowers/specs/2026-10-22-plan12-memory-design_v4.md)

## Operator selections

Claude’s Plan 12.16 operator chat, 2026-12-02, as relayed in the shared Round 141 drafting brief (`brief.md`, facts 1–4). The first quote answered “ADR-050 needs your own reason for putting M6 first, and the session export”.

> Because Encryption is complex, so it will go last as I don't want to spend time on it when other features are pending

[Operator’s reason, relayed on #738](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/738#issuecomment-7342858483)

- On filing and preliminary analysis (excerpt) — “Yes, an ADR is fine and we should file it, but first I would like to assess the next priority - can you do a preliminary analysis of M7 [...]”
- After Claude’s M7a-first recommendation, the operator asked “Can M5a and M5b come before M7?”
- Claude’s approval box asked “Should ADR-052 record M5a, M5b, M7, then encryption?” The operator answered “Yes, that order”. The number became 053 at filing because open PR [#787](https://github.com/vibhanshu-agarwal/optimus-cost-agent/pull/787) already uses 052.

## Options considered

| Option | Trade-off and disposition |
|---|---|
| M7a, M5a, M7b, M7c, M5b, encryption (M7 split into three parts in Claude’s preliminary analysis; the split is not decided) | Claude’s initial recommendation. Starts graph work sooner and postpones dependency intelligence. Passed over. |
| M5a, then M7, then M5b | Brings Q&A forward after dependency intelligence and postpones L2 resolution. Passed over. |
| Encryption immediately after M6 | Shortens plaintext exposure and makes the other slices wait. Passed over. |
| M5a, M5b, M7, then encryption | Gives dependency intelligence and L2 resolution priority over Q&A. Project Q&A waits behind M5b, and plaintext exposure lasts until every other slice is done. Selected. |

## Decision

**M5a (dependency intelligence) → M5b (L2 resolution) → M7 (project knowledge graph and Q&A) → M3 part 3 ([#491](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/491), encryption).** This record completes ADR-050 open item 1 with the verbatim reason above and supersedes only its deferral of the relative order after M6. The decision index records the effect on the frozen predecessor.

## Consequences and authority

ADR-050 sets M6’s place in the schedule. This record sets the order of the four slices after M6. The dependency table in discovery v12 §7 (lines 959–969) still applies. M5a and M5b depend on M1. M7 depends on M1 and M3, with M5a required only for dependency integration. The table identifies decision linking as M7’s dependency on M3. **Design interpretation, not an operator selection.** The delivered M3 parts 1 and 2 appear to satisfy that dependency. The M7 plan will check whether any work from #491 is needed. C3 and C4 stay with M5a (design v4 §§1 and 8).

The M6 episode archive operates in plaintext until #491 delivers archive encryption. The operator’s selection sets the schedule. This record grants no plan number, plan approval, issue change, implementation, publication, merge or paid-call authority. Each keeps its existing authority.

## Open items

1. **Session export (ADR-050 open item 2 stays open).** Obtain the Claude session export or exports, verify the six original selections and the 2026-12-02 turns above, including the approval box and surrounding recommendation, and register each export’s identity and SHA-256 as archival provenance under the next available source identifier.
2. **M5b probe disposition.** Claude recommended running only M5b’s opening probe first and skipping to M7 if the probe shows no clear gain. The approval box covered the order. The conditional skip awaits a separate operator decision.
