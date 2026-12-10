# Plan 12.17 Task 8: gold-side diagnosis, pre-registered

Status: registered 2026-12-10, before the diagnosis runs. It records what was decided and the rules the run and its
follow-up must keep. The run and the fixes are recorded afterwards, in the qualification evidence; this note is not edited
after the run.

## What happened

The gold-side preflight `pf1` ran once on candidate `aec3f5d` (Codex gpt-6.2-sol high, read-only). Its value-free record
held the opening: `keys FAIL`; `words FAIL` on cases 1, 4 and 6; `refs FAIL` on cases 5 and 6; `case 6: managed_key FAIL`.
Cases 2, 7 and 8 passed, every shape passed, and the gold was not opened by the evaluator.

## Operator decisions, 2026-12-10 (verbatim option labels)

- Case 3 entry in the gold: **"Recorded, not failing (Recommended)"**. The contract lists case 3 as deferred to M5a-2, so
  its presence is a recorded flag (`case3_present`). It is never read past its key and never scored. A missing scored case
  or any other extra case still fails. This ruling was made after `pf1` printed `keys FAIL`, so it is informed by that
  one ambiguous bit.
- Diagnosis: **"Run it once (Recommended)"**. This is an extension beyond the round-150 disclosure rule, which accepted
  field names, nesting and JSON types only.

Fable 5.2 recommended both (review of Task 8 code and its pf1 recommendation, 2026-12-10).

## What the diagnosis may print

These are `gold_diagnose.py`'s closed forms; `record_diagnosis.py` refuses any other line:

- `identity codec|shape_checker|head <git id>`, `identity case_shapes|gold <hex digest>`.
- `keys <none|envelope|missing|extra|case3_present>`, one line per flag that holds.
- `case <id>: word <path>`: a word leaf outside its codec set.
- `case <id>: ref <path>`: a reference naming no gold case that holds that field.
- `case <id>: unshaped`, and `case <id>: error <words|refs>`.
- `case 6: managed_key <PASS|not_governed|ambiguous_entry|literal_entry|paths_unprojected|unreadable_key|error>`.

Every `<path>` must be a public codec rule path of that case, with its generic `[]`, `{}`, `[i]` and `|i` markers. The
output never holds a value, an index, a map key or a count.

## The fix rule

A diagnosed item may change the evaluator only when a public source predating `pf1` states the corrected word or
reference form by itself. The sources are the case contract, the case shapes, the released rehearsal twin and the codec's
own text. Each fix cites its source and is reviewed (Fable 5.2, then Codex or Gemini Neon).

Widening a word set or a reference rule until it passes is not a fix. Any item no public source settles stays as a
disclosed gold departure.

## Then

- **One run, no second refinement.** After the fixes, a fresh gold-side preflight on the new head must pass
  `preflight_gate`, which needs the exact passing lines, the run's own gold digest, and a head with the bound paths
  unchanged.
- **Dry run before the opening.** The dry run is repeated on that exact head before the one opening.
- **If departures remain,** the operator chooses between re-sealing and an opening that is expected to fail.

## Disclosure the qualification report carries

> After the gold-side preflight pf1 (aec3f5d) printed FAIL verdicts, the operator approved one finer value-free diagnosis.
> It disclosed, per failing leaf, the public codec path and whether a word or a reference fell outside the evaluator's
> public sets; no value, map key, count or index. The following evaluator changes were triggered by that output and
> justified by the cited public source: <list, each with source>. The following departures were left unfixed: <list>. The
> case 3 rule was changed from FAIL to recorded-only before the diagnosis ran, after pf1 printed `keys FAIL`; that ruling is
> gold-informed by that one bit.

## Scripts (kit round-154-p1217-task8, sha256)

| Script | sha256 |
|---|---|
| gold_diagnose.py | hex:5a0368d832b96c1b0a9af68459318d8796e2349dccbe4a54817bf5ed5570ad0d |
| gold_preflight.py | hex:6f35e9fd2e62dafcddf49cd0e563b76d06a7b7b4c32e677c84c17fb701479ee6 |
| record_diagnosis.py | hex:7007777634bd293f63c7e052168dcc8762304fd8fd9bf6be2d140f65ec5a2f62 |
| record_preflight.py | hex:c98fff38be574ca8dae52f8354f5b43c9415a070a416c1dceab4937fabbfb0db |

After Fable's pre-run check (every failure after the gold read prints only a closed form, and a last-resort catch prints nothing and exits 3), all four were rehearsed on the stand-in gold (never the sealed one), under the minimal interpreter. Each of these was
diagnosed exactly as designed: a word, a reference, a missing case, an extra case, a case 3 entry, a literal managed key
and an ungoverned managed key. A line holding a value, a traceback or an unknown rule path was refused.
