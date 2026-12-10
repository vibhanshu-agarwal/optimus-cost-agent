# ADR-059: M5a qualification gold is re-sealed, as a recorded deviation from Plan 12.17 v2

**Status.** Accepted by the operator on 2026-12-10. Content review at CP3: Fable 5.2, then Gemini Neon High standing in
for Codex (accept with changes, applied).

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
- The re-seal method: "Re-encode (Recommended)".
- The sealed second gold's digest: "Approve digest (Recommended)".
- Its two departures: "Narrow waiver (Recommended)".

## Decision

1. **Retire the first gold unopened.** The first gold (`hex:1f3de8390caaf954eac5c5b2da9de75cd5e30b6f883f4e13bca56cba34dbee2b`)
   is retired. The evaluator never opens it, its file stays sealed, and its retirement and the two value-free records
   (`pf1`, `dg1`) are committed as `reports/plan12-memory-m5a/gold-preflight-pf1.json` and `gold-diagnosis-dg1.json`.
2. **Codex re-encodes the first gold.** The gold-side author (Codex) reads the first gold and writes a second one at
   `reseal/sealed/gold.json` in the same kit. Every value keeps its meaning; only word and reference leaves may change,
   into the codec's vocabulary and the reference form. The values therefore stay as they were sealed, before any product
   evaluation; only the wording, and the author's judgement in mapping it, come after.
   - **What the brief carries:** the codec pinned by digest (every word set and each leaf's encoding text, including the
     note value form and its join and ordering rule); the reference rule `cases.<id>.coordinates` from
     `index-convention.json`; the case shapes; and the case 3 rule (the first gold's stub stays as it is).
   - **Only misses change:** a leaf already in the codec, or a reference that already resolves, never changes.
   - **What the author may not change:** a key, coordinate, number, digest, order or list length, and no case or field may
     be added or removed. The author may not choose a word just because it is the only one in its set.
   - **Departures:** where no codec word carries a value's meaning, the author keeps the value and records a closed-form
     departure (`no_codec_word`, `no_reference`, `managed_key_unprojectable`) instead of choosing a word.
   - **Mechanical check:** a check proves that the two golds differ only at word and reference leaves. The old-to-new
     word mapping is sealed beside the new gold for audit after the opening.
   - **No product output** is given to the author. A public table of every case 6 managed key's projectability (product
     output from public inputs) is consulted only by the checker. Under re-encoding the managed key cannot change.
   - **Sealing condition:** the author seals when every failing value-free preflight line falls on a leaf with a recorded
     departure. The opening gate still requires every preflight line to pass, so a sealed gold with a
     departure cannot be opened without a new operator decision and a reviewed gate change.
3. **Approve the new digest.** The operator approves the new gold digest in a successor of the case contract. That
   successor changes only `gold_sha256`. Codex run A2 sealed the second gold,
   `hex:e33492c5e49e3ffbe4f0c7d89eef0ed56b408dc889c315ac33800bec8d376083`. The operator approved it, and commit `b7725cd`
   pins it in the contract and the manifest.
4. **The two departures are waived narrowly.** Run A2 recorded `no_codec_word` at `1:$.compatibility` and at
   `6:$.unmanaged.note_subjects{}`. The operator chose Fable 5.2's narrow waiver:
   - **Case 1's compatibility comparison is waived at the opening.** This is a stated reduction of the claim:
     `full_case_gate` and `current_support` stay scored. Issue #867 owns it, including whether the product lacks a word.
   - **Case 6 drops only uncoded note entries.** Only the unmanaged note entries whose gold value misses the codec leave
     both records (`ENTRY_WAIVED_AT_OPENING`). Every other entry, and every subject the product adds, stays scored. The
     verdict carries a flag only. A dropped entry's subject also
     leaves the key comparison, so the product passes whether or not it reports that subject. Issue #868 owns it.
   - **Departures are still checked against run A's waivers.** Run B rechecks them against run A's own waiver set, so
     these later waivers never alter that check.
5. **Disclose it.** `reports/plan12-memory-m5a/final-gates.json` carries the disclosure; `qualification.json` carries
   only the gates, waivers and flags. The disclosure says the second gold re-encodes the first with the codec in hand:
   its wording and the mapping judgement postdate product evaluation and do not test the evaluator independently; its
   values do not postdate it. It lists every departure, `dg1`'s output and the evaluator changes that output triggered,
   and the case 3 ruling, which was informed by one bit from `pf1`. M5a did not qualify (ADR-060).
   Descriptive prose leaves, such as case 1's `note_subject_encoding`, cannot change, may still describe the first
   gold's forms, and are never scored.
6. **Record the plan deviation here and in #836.** The deviation is from Plan 12.17 v2's sealing order: the second gold's
   wording is sealed after the product was evaluated on this corpus in Tasks 4 to 7. No v3 plan is published for this deviation.

## Alternatives and trade-offs

- **Open the first gold as it is.** This keeps the plan's order but spends the gold on four failures that come from how
  the gold was worded, not from the product. M5a could not qualify, and a re-seal would still be needed. Not selected.
- **Hold, and decide later.** This costs nothing now but leaves Task 8 blocked. Not selected.
- **Publish a Plan 12.17 v3 before re-sealing.** This is the strictest custody, but it adds a planning and review round
  for a deviation that this record already bounds. Not selected.
- **Widen the codec to accept the diagnosed forms.** The pre-registered rule forbids this without a public source.
  Fable 5.2 found none, so it would be tuning the evaluator to the gold. Rejected.
- **A fresh derivation from the raw corpus.** This was the first draft of this record. Its values would be independent of
  the first gold, but sealed after product evaluation, so the deviation would cover values too. Not selected in favour of
  re-encoding.
- **The trade-off accepted:** the second gold's wording is no longer blind to the evaluator, and a word mapping is the
  author's judgement. The values are the first gold's, the author sees no product output, a mechanical check bounds the
  change, the mapping is sealed for audit, and the report discloses all of this.

## Authority and boundaries

The operator's selections authorize the re-seal procedure above and this recorded deviation. They do not authorize any of
the following:

- opening the first gold;
- changing the evaluator to fit diagnosed forms;
- a paid call, or Zed or keyring steps;
- approving a gold digest other than the one item 3 names;
- merging.

The new gold digest had its own operator approval (item 3). The re-seal brief was reviewed by Fable 5.2 and then by Gemini Neon
(accept with changes; its changes were applied to the brief and the sealing gate before run A) before Codex ran it.
