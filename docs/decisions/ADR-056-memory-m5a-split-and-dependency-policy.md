# ADR-056: Memory M5a split and dependency policy

**Status:** Accepted-with-open-items. Effective on the operator-approved merge.

**Date:** 2026-12-04.

**Decider:** The operator.

## Context

M6 closed on 2026-12-02. ADR-053 sets the remaining memory slice order. Design v4 §§1 and 8 leave C3 and C4 to M5a, and §8.1 puts the Initializr probe at its start. [#738](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/738), [ADR-053](ADR-053-memory-slice-order-after-m6.md), [Memory design v4](../superpowers/specs/2026-10-22-plan12-memory-design_v4.md)

## Operator selections

Source for the 2026-12-04 selections is Claude’s M5a operator chat, as relayed in the shared Round 144 `brief.md`. The operator said:

> Please start work on M5a from the memory tracker

**Split.** The operator selected “Two plans (Recommended)”. The selected option read:

> M5a-1 (~9–12d) covers Maven/Spring end to end: the Initializr probe at the start, Gateway POM/BOM/compat routes, the dependency module, the 8 read-only deps.* tools, context-assembly inclusion, Agent DEPS: directives, Chat bounded read-only rounds and /deps. M5a-2 (~8–11d) covers Gradle and uv adapters, the impact increment (C1), grounding flags (#258) and approved resolution/compile checks. Each closes on its own. M5a-1 becomes Plan 12.17; M5a-2 is numbered when picked up.

**C3 question, paraphrased from `brief.md`.** Every project has a platform baseline consisting of its language runtime and its managing framework or BOM. Recommend only stable, supported releases compatible with that baseline. Never change it silently. A baseline change is a separate proposal. Offer prerelease or out-of-support releases only on explicit request. Cite the source and its date. A failed lookup means `unknown`, never “none exists.”

The operator selected “Confirm (Recommended)”. The selected option read:

> The wording above becomes the M5a policy in every ecosystem; Spring Boot is just the first worked instance because Maven comes first.

**C4 question, paraphrased from `brief.md`.** Offer eight read-only tools for inventory, why, conflicts, compatibility, advice, differences, advisories and lookup. Reach them through automatic context assembly, Agent `DEPS:` directives and bounded Chat read-only rounds. Running Maven or Gradle is a proposal requiring operator approval like `WRITE` and `TEST`. Include an optional `/deps` command.

The operator selected “Confirm (Recommended)”. The selected option read:

> All three access paths as described. Chat gains bounded read-only rounds (the deferred 12.1 read-on-request item, limited to read-only tools); Chat still never writes or runs anything.

Discovery v12 §16.14 records the operator’s 2026-10-22 “Ok” for Q30 and Q31 and “accept” for C1. The C4 confirmation settles the remaining Q32 access decision.

## Alternatives considered

| Alternative | Trade-off and disposition |
|---|---|
| “One plan, 12.17” | About 15–20 working days with three or four checkpoints. Fewer filing and review rounds. One blocked part holds closure of the whole slice. Passed over. |
| “Codex proposes” | Leaves room for a different split at hash approval and delays settling both scopes. Passed over. |
| “Spring-only for now” | Narrows the first policy decision but leaves compatibility policy for later adapters unsettled. Passed over. |
| “No Chat rounds” | Reduces the interactive surface and limits Chat to evidence already assembled or obtained explicitly. Passed over. |
| “ACP evidence only” | Gives the smallest interface change and omits automatic and conversational model access. Passed over. |

## Decision and consequences

**Split.** Plan 12.17 delivers M5a-1. M5a-2 is numbered when it is picked up. Each closes independently. They occupy M5a’s place together, with M5a-1 first, then M5a-2, then M5b. M7 and M3 part 3 follow in the order set by ADR-053. M7 dependency integration waits for M5a. **Codex recommendation:** allow a scheduling gap after 12.17. Keep M5a-2 next among memory slices and begin it when its scope and prerequisites are ready. The operator has yet to decide whether pickup must be immediate.

**C3.** Apply discovery v12 §16.5 across ecosystems. Recommend stable, supported releases for the current runtime and managing framework or platform. Never change the baseline silently. Offer a separate proposal for a baseline change, and offer prerelease or out-of-support options only on explicit request. Cite every fact’s source and date. A failed lookup means `unknown`, never “none exists.” Spring Boot is the first worked instance.

**C4.** Adopt discovery v12 §16.15’s eight read-only `deps.*` operations, three access paths and optional `/deps`. Chat uses bounded read-only rounds and cannot write or execute. Build execution and applying changes remain subject to separate approval. The extension of the existing indexed tool rounds is a Plan 12.17 design choice.

This record closes the C3 and C4 confirmations in discovery v12 §§16.14–16.15 and the pending rows at lines 2457–2458. It resolves the corresponding gates in design v4 §§1 and 8, whose bytes need no revision. The filing PR adds row 056 to the decision index. [Decision index](README.md)

The operator decided the split and policies. Plan estimates, sources, mechanisms, releases and other open choices retain their own approval gates. This record does not authorize issue writes, implementation, live calls, spend, push, PR or merge.

## Open items

1. Obtain the original Claude session export. Verify the start-work turn, selection responses and selected option texts verbatim. Check the exact C3 and C4 question wording against the paraphrases above. Register the export’s shared identity and SHA-256 in the decision index and keep the raw export in archival custody.
2. Record the operator’s M5a-2 scheduling disposition. Keep the handover under #235 pending pickup.
