# M5a qualification: the one post-opening diagnosis (pre-registration)

**Status.** Pre-registered on 2026-12-10, before the run. This file is not edited after the run; results go to a new file.

**Authority.** Operator, 2026-12-10: "Diagnose once (Recommended)", on Fable 5.2's recommendation (tier 1).

## Why

The one qualification opening (`reports/plan12-memory-m5a/qualification.json`, head `4b971de`) failed every scored case. It
is valid evidence that M5a is **not qualified**, and no evidence of why.

- Completeness and notes fail on cases 1, 2, 4, 5 and 6. Cases 7 and 8 fail too, although their preflight lines were clean.
- This points as much to a convention gap between the gold and the evaluator's projection as to product faults.
- The dry runs passed on stand-in golds built from the product's own projection. They prove that the driver is
  self-consistent, not that the projection matches an independent gold.

## What runs, once

1. Claude pickles the product's observations from public inputs at `af2ad64`, without the gold (`obs-1/observed.pkl`).
2. The gold-side reviewer (Codex gpt-6.2-sol high, read-only, a fresh session) runs `qual_diagnose.py` once.
   - It projects every scored case exactly as the opening did, then canonicalizes both sides with the evaluator's codec,
     with the waivers and the case 6 entry rule applied.
   - It lists each differing codec path with a mechanical kind.
3. The reviewer attributes each differing path and gives the #867 and #868 statements, all in closed form.
4. `record_qdiag.py` admits only closed-form lines and writes the record. Any other line refuses the whole message.

**Preconditions, checked by `run_qdiag.sh`:**
- The worktree is clean.
- `src` and `tools/plan12_memory` are unchanged between `af2ad64` (where `obs-1` was made) and the run's head, so the
  pickle and the projection agree.

**Format repair.** If the splitter refuses the first message, the same session gets exactly one format-only repair turn:
- the prompt carries only the splitter's refusal reason;
- the script is not rerun;
- attributions and meanings must not change.

There is no rerun beyond that. A failed or refused run is reported as such, and any further diagnosis needs a new operator
decision.

## Closed forms

- **Kinds:** `missing_in_product`, `missing_in_gold`, `gold_more`, `product_more`, `items_differ`, `order_only`,
  `uncoded_gold`, `uncoded_product`, `format_only`, `type_differs`, `value_differs`, `branch_differs`.
- **Attributions:** each names one tracked worktree file as its support, or `none`.
  - `evaluator_projection`: the evaluator's projection, codec or replay setup (the host path, the clock, corpus coverage),
    not the product's own result.
  - `gold_convention`: a form or convention that no public source defines.
  - `product_behaviour`: the product's own result differs from what the raw corpus supports.
  - `undetermined`.
- **Projection errors:** only an exception class name that `builtins` or the evaluator defines.
- **#867 meaning:** `other_status_word`, `conditional_compatibility`, `partial_or_unverified`,
  `not_a_compatibility_statement`, `undetermined`.
- **#868 meaning:** `other_declaration_kind`, `combined_or_qualified_kinds`, `not_a_note_kind`, `undetermined`.

## What the result decides (Fable 5.2, recorded before the run)

The splitter computes the decision mechanically. Each differing path's gates are the codec gates at or below it.

- **Core gates:** `edges`, `counts`, `advisories`, `classification`, `paths`, `trace`, `mapping`. These carry the dependency
  facts.
  - `completeness`, `notes`, `labels` and `provenance` are not core: they describe declared coverage, notes and labels.
  - A `product_behaviour` attribution on a non-core gate still gets its own follow-up issue.
- **The rule, in order:**
  1. Any projection error means `replay_failed`: the diagnosis did not reproduce the opening, and the operator decides.
  2. Any `product_behaviour` on a core gate means `fix_first`. The product is fixed first, and M5a is not delivered as
     working.
  3. Any `undetermined` on a core gate means `operator_tier2`. Delivery is blocked until the operator decides the tier-2
     values for those paths.
  4. Otherwise, `deliver_not_qualified`. M5a is delivered with the qualification FAIL recorded and the claim "not
     qualified; attribution: evaluation method" (with any non-core product attributions named). A successor
     qualification owns requalification.
- **Values (tier 2)** are released only by an operator decision per item, where tier 1 says `product_behaviour` and a fix
  needs the value.
- **This corpus and gold are spent for qualification.** Every fix from here on is informed by them, so they may serve
  rehearsal only. No later qualification may reuse them.
- **The successor qualification needs:**
  - a fresh corpus and a fresh gold;
  - the codec in the author's hands from the start;
  - a pre-seal pilot on one public mirror case, comparing the author's form with the projection;
  - its own owning issue.
- **Plan 12.17 cannot close** on a Definition-of-Done claim that depends on this qualification.

## Script identities (kit `round-154-p1217-task8`)

- `qual_diagnose.py` `hex:eca900bc0868e8ce31ea107da066857fba9d5a3fcca4fed13362f5ca2bbe5251`
- `record_qdiag.py` `hex:ecb82312202378452d04eabf1b5622e1796fa8d544ca13cbf3a7a8e38652df76`
- `brief-qdiag.md` (before identity substitution) `hex:2a6e5499e51c64e4f6f2a6b3e87d635ada4be73f99b8e010f3f5b59ed4f29bab`
- `run_qdiag.sh` `hex:58f43d5b17a3da9e5a6dc79c56c633c053cd71275463667029d1fc1764ed91b3`
- `obs-1/observed.pkl` `hex:030244d8b049a54c64dc9fe0bd8219b7c634b169181c12ab728a7ea96771a394`
