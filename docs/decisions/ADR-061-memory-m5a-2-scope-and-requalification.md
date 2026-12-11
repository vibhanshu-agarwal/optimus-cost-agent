# ADR-061: Memory M5a-2 scope and requalification

**Status.** Accepted-with-open-items. Effective as a repository record on operator-approved merge.

**Date.** 2026-12-11.

**Decider.** The operator.

## Context and evidence

Memory is the operator’s first-priority feature. ADR-053 orders M5a, M5b, M7 and M3 part 3. ADR-056 splits M5a, numbers the second part at pickup and places it before M5b. Its open item 2 leaves the pickup date open. Plan 12.17 v2 delivered M5a-1 through PR #872 at `0b51875` and closed through PR #873 at `0ffd0ca`. [ADR-053](ADR-053-memory-slice-order-after-m6.md) · [ADR-056](ADR-056-memory-m5a-split-and-dependency-policy.md) · [#235 handover](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235#issuecomment-7600960190) · [Closure record](../../reports/plan12-memory-m5a/closure.json)

The one qualification opening was **NOT QUALIFIED** and the gold is spent. ADR-060 attributes the core case 4 discrepancy to the gold’s every-occurrence convention. Real offline Maven corroborated the product on the resolved tree it reported. The one-bit comparison matched the gold using every-occurrence expansion. The user-facing convention remains open under #870. [ADR-059](ADR-059-m5a-gold-re-seal-as-a-recorded-plan-deviation.md) · [ADR-060](ADR-060-m5a-not-qualified-case-4-attributed-to-gold-convention.md) · [#869](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/869) · [#870](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/870)

## Operator selections

Source for the 2026-12-11 turns is Claude’s M5a operator chat, as relayed in the shared Round 155 drafting brief. The original export remains open.

> What is next? Can you start work on the plan for part 2 of M5a?

Claude asked “Should M5a-2 also take on M5a's requalification and its open follow-ups?” The operator answered:

> Yes, fold them in

## Options and trade-offs

**Selected.** Claude’s recommended option read:

> Fold them in (my pick): one new gold qualifies all of M5a, Maven, Gradle and uv together, after one pre-seal pilot and with #870 decided inside the plan. That adds about 3–5 days, to roughly 13–21 in all, and spends one gold instead of two.

This gives the three ecosystems one qualification contract and one opening. Delivery takes longer and depends on the #870 decision and the required evidence releases.

**Passed over.**

> Checklist only: a smaller plan, but M5a stays unqualified, and a second corpus and gold come later.

This would deliver the checklist sooner and require a later qualification cycle. The handover estimates the checklist at 9.5–17 working days before shared verification savings.

**Scheduling gap.** Codex recommended allowing a gap in ADR-056. Claude reads the operator’s pickup turn as choosing immediate planning and reads the lack of objection to the proposed number as acceptance of 12.18. The “before M5b” placement follows ADR-056’s recorded order.

## Decision and authority

Pick up M5a-2 now as Plan 12.18, closing ADR-056 open item 2. Fold in the requalification and named follow-ups. #863 remains standalone and #862 is complete. ADR-056’s selected split includes #258’s bounded grounding work and supersedes that issue’s historical separation from Plan 12 for this scope. M7 and M3 part 3 keep their ADR-053 places. [Plan 12.18](../superpowers/plans/2026-12-11-plan-12-18-memory-m5a-2-dependency-intelligence-implementation.md) · [#258](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/258) · [#863](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/863)

The accepted scope and the approval to execute are separate. Exact document approval, issue writes, implementation, live boundaries, paid calls, gold digest and opening, publication and merge retain their own authority. Index ADR-061 on filing and record its effect on ADR-056 in the mutable decision index.

## Open items

1. **#870.** The operator chooses the nearest resolved view, every supported occurrence, or the nearest view with other paths listed separately in `deps.why`. Plan 12.18 records the choice before fresh corpus and gold work. [#870](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/870)
2. **Session export.** Obtain the 2026-12-11 Claude export, verify both turns, the question, the option texts and the numbering remark, and register the shared source identifier and SHA-256 in the decision index. Keep the raw export in archival custody.
3. **Estimate acceptance.** The operator selected fold-in on the quoted 13–21 working day premise. The revised estimate is 15–24 with nearest occurrence, plus 2–4 for either path-expansion option. Obtain the operator’s acceptance before implementation. Checklist only remains available at the handover estimate, with requalification deferred.