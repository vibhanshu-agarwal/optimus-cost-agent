# ADR-059: M5a qualification gold is re-sealed, as a recorded deviation from Plan 12.17 v2

**Status.** Accepted by the operator on 2026-12-10. This draft awaits Codex content review before repository delivery.

**Date.** 2026-12-10.

**Decider.** Operator.

## Context and provenance

Plan 12.17 v2 (#836) qualifies M5a against a gold that Codex derived independently and sealed in Task 1 (kit round 145).
Claude never reads the gold. In Task 8 the evaluator opens it exactly once. The plan says the gold is sealed "before the
fresh corpus enters product evaluation".

Before the opening, a value-free gold-side preflight (`pf1`, on candidate `aec3f5d`) held it with FAIL verdicts. One finer
value-free diagnosis (`dg1`, on `f328494`, pre-registered in `reports/plan12-memory-m5a/gold-diagnosis-rules.md`) then
showed the following. Cases 1, 4, 5 and 6 of the gold use word or reference forms that the evaluator's public codec does
not accept: case 1's compatibility, case gate and note values; case 4's note values; case 6's frontier reason and note
values; and the coordinates references of cases 5 and 6. Cases 2, 7 and 8 were clean. Fable 5.2 ruled that no public
source predating `pf1` states these forms. So under the pre-registered fix rule the evaluator may not be changed to fit
them, and any opening of this gold fails those four cases whatever the product does.

The operator's selections below are verbatim option labels from the Claude Code session
`415aa65e-ae62-47a2-bdba-bad95a82d3b3` (M5a orchestration), 2026-12-10. Each question was put with Fable 5.2's
recommendation:

- Case 3 entry in the gold: "Recorded, not failing (Recommended)".
- The finer diagnosis: "Run it once (Recommended)".
- After the diagnosis: "Re-seal (Recommended)".
- The conflict with the plan's sealing order: "Recorded deviation (Recommended)".

## Decision

1. **Retire the first gold unopened.** The first gold (`hex:1f3de8390caaf954eac5c5b2da9de75cd5e30b6f883f4e13bca56cba34dbee2b`)
   is retired. The evaluator never opens it, its file stays sealed, and its retirement and the two value-free records
   (`pf1`, `dg1`) are kept in the kit and cited in the qualification evidence.
2. **Codex authors and seals a new gold.** Its values are derived independently from the raw corpus, as before. Its
   brief carries the following, and nothing else:
   - **Form and vocabulary:** the codec pinned by digest (every word set and each leaf's encoding text, including the note
     value form and its join and ordering rule); the reference rule `cases.<id>.coordinates` from `index-convention.json`;
     the case shapes; and the case 3 rule (a stub is allowed and never scored).
   - **Case 6's known limit:** a managed key governed by a literal entry cannot be projected. The author still chooses
     the key.
   - **No product output.** The author receives no product output, projection or stand-in record.
   - **Sealing condition:** the author runs the value-free preflight and seals only when every line passes.
3. **Approve the new digest.** The operator approves the new gold digest in a successor of the case contract. That
   successor changes only `gold_sha256`.
4. **Disclose it.** The qualification report states that the second gold was authored with the codec in hand. Its
   wording therefore does not test the evaluator independently, but its values are independent. The report also lists
   `dg1`'s departures and the case 3 ruling, which was informed by one bit from `pf1`.
5. **Record the plan deviation here and in #836.** The deviation is from Plan 12.17 v2's sealing order: the new gold is
   sealed after the product was evaluated on this corpus in Tasks 4 to 7. No v3 plan is published for this deviation.

## Alternatives and trade-offs

- **Open the first gold as it is.** This keeps the plan's order but spends the gold on four failures that come from how
  the gold was worded, not from the product. M5a could not qualify, and a re-seal would still be needed. Not selected.
- **Hold, and decide later.** This costs nothing now but leaves Task 8 blocked. Not selected.
- **Publish a Plan 12.17 v3 before re-sealing.** This is the strictest custody, but it adds a planning and review round
  for a deviation that this record already bounds. Not selected.
- **Widen the codec to accept the diagnosed forms.** The pre-registered rule forbids this without a public source.
  Fable 5.2 found none, so it would be tuning the evaluator to the gold. Rejected.
- **The trade-off accepted:** the second gold's wording is no longer blind to the evaluator. Its values stay independent,
  because the author derives them from the raw corpus without product output, and the report discloses this.

## Authority and boundaries

The operator's selections authorize the re-seal procedure above and this recorded deviation. They do not authorize any of
the following:

- opening the first gold;
- changing the evaluator to fit diagnosed forms;
- a paid call, or Zed or keyring steps;
- approving the new gold digest in advance;
- merging.

The new gold digest needs its own operator approval. The re-seal brief is reviewed by Fable 5.2 and then by Codex (or
Gemini Neon) before Codex runs it.
