# ADR-049: One registry entry, Haiku 5.5, packs toward a cost target above ADR-038's 16,384-token budget, never below it

Status: Accepted-with-open-items. The operator adopted the qualified entry on 2026-11-29 (see Decider and provenance); open item 1 is
the session export for the quoted words. Drafted by Claude for Plan 12.15 ([#673](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/673)),
the successor to [#243](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/243). This record qualifies
[ADR-038](ADR-038-context-index-retrieval-tools-and-caching.md)'s pack budget for one registry entry; ADR-038 stays frozen and keeps
governing every other entry.

## Context

ADR-038 fixes the context pack's budget at the smaller of a quarter of the route's usable input and 16,384 tokens, for every route.
#243 asks that "Budget changes are model-aware, cost-attributed, injection-safe, measured against the null baseline, and never silently
omit required evidence." (issue text, quoted in the Plan 12.15 file.) Plan 12.14 (M2b) tried a model-aware budget and its D3 was
rolled back; Plan 12.15 is the successor the operator chose on 2026-11-27: "Let us go with the successor plan in that case".

The plan (`docs/superpowers/plans/2026-11-27-plan-12-15-model-aware-budgets-implementation.md`) let one configured entry add context
when its price and capacity allow, proved on fresh cases that the larger pack keeps the legacy pack's evidence, measured answers,
citations and cost against the no-index baseline in a paid base Q, and left adoption or a return to the legacy defaults to the
operator.

## Decision

**Operator decision (verbatim, 2026-11-29, Claude chat for Plan 12.15):** "Adopt it". It adopts the exact qualified default and the
reviewed pins below (`reports/plan12-memory-m2c/adoption.json`).

**Mechanism (designed by Claude and Codex; the operator approved the plan that specifies it, v4, on 2026-11-27: "Approve hash +
decisions"; values are agent-selected unless stated):**

- Only the registry entry `anthropic/claude-haiku-5.5` carries `context_budget.input_target_usd: "0.012288"`
  (`src/optimus_model_policy/defaults.yaml`). Every other entry has none and keeps ADR-038's legacy budget unchanged.
- For that entry, wherever Optimus prepares a request for it, including Auto's attachment for it, the pack uses policy `m2c-v1`
  (`src/optimus/context/context_budget.py`):
  - a hard ceiling C = min(floor(0.25 × usable input), 32,768) tokens;
  - a soft target T = floor(1,000,000 × input_target_usd ÷ effective input price), with the cache-write multiplier applied; at the
    registry's price this is 19,660 tokens;
  - the legacy budget L = min(floor(0.25 × usable input), 16,384) as a floor: the pack never goes below it, and when the required text
    fits L it keeps the exact legacy selection and only adds to it;
  - the pack's budget is min(C, max(V + min(1,024, C − V), T)), where V is the required text measured during preparation, so
    required evidence can take the pack past T up to C (G2's QB3 and QB4 budgets were 19,823 and 22,077; the Zed check showed
    24,061).
- If the grown request does not fit the route (an escalation can shrink it), the legacy pack from the same preparation is tried once
  before refusing, and lineage and `/why` record the pack that was sent.
- The tested compositions: the shipped and attached registry hash
  `hex:25cf0daf93bbaa42bbd3dbefbdf4b9404f3e5944dafc8890bdebf612e9f32740` (`HAIKU_ATTACHED_HASH`, `SHIPPED_DEFAULTS_HASH` in
  `src/optimus_model_policy/experimental.py`) and the Auto composition
  `hex:1f71fe07526190f60adb50c24d847fa09015f5a99624a252322797b38c80529a`. They are enforced in three different ways:
  - an ordinary launch composes the registry and binds its approval to the composed hash, so a changed composition needs a new
    approval (`src/optimus_model_policy/binding.py`);
  - the attached test profile refuses at runtime a composition whose hash is not its pin, with `TEST_PROFILE_HASH_MISMATCH`
    (`src/optimus_model_policy/test_profiles.py`);
  - the shipped constant and the Auto hash are checked by tests (`tests/unit/acp/test_auto_launch_composition.py`;
    `reports/plan12-memory-m2c/policy-checks.json`).

## Options considered

| Option | For | Against |
|---|---|---|
| **A. Adopt the qualified entry (chosen)** | Deterministic qualification passed all 36 gates on fresh cases; G2 showed F sends the whole file where U and N refuse on both overflow cases; base Q settled six of six and reconciled; QB2's F and U both passed the screen with supported claims | Only two of six base-Q rows passed the screen; the QB1 arms fail on the scorer's negation rule (#705); evidence covers one entry |
| B. Restore the legacy defaults | ADR-038 unchanged everywhere; no new policy to maintain | Gives up the measured capacity gain on large required files, which #243 asks for |
| C. Run the optional paid Q (QB3, QB4) before deciding | Paid F answers on the overflow cases | G2 already proves the capacity difference at zero provider cost; another release and spend |

The operator chose A without C; optional Q is `UNRUN`.

## Evidence

Facts, by file (all under `reports/plan12-memory-m2c/`):

- `qualification-index.json`: run 5 passed all 36 gates and opened the fresh set once.
- `gate-g2.json`: smoke, budget gates, an over-ceiling probe, and a rehearsal of 12 rows with 8 sends and 4 refusals, at zero paid cost.
- `q-results-index.json`: release `p1215-base-q-2026-11-29`, six of six settled and reconciled, USD 0.007141765 against a USD 0.55296
  worst case.
- `q-score.json`, `support-audit.json`: base Q completed and reconciled, two of six screen PASS (QB2 F and U, both reviewers
  supported); QB2 N and all QB1 arms screen FAIL.
- `q-cost-comparison.json`: the per-case token, cache and cost comparison.
- `zed-ui.json`: every `/why` case in real Zed.

Interpretation (Claude's, unaudited): the QB1 answers state both facts correctly and fail the frozen screen only on its negation rule;
#705 owns that scorer flaw.

## Consequences and limits

- T is a target, not a cost bound: a pack at C costs about USD 0.0205 at the registry's price, above the USD 0.012288 target,
  when required evidence needs it.
- Billed spend per prepared request is below the target at ordinary sizes: OpenRouter bills Haiku 5.5 in tiers, and the registry
  and the sealed tariff use the upper tier (#706).
- Changing the target, the price or the entry list changes request bytes and needs its own qualification; launch approval rebinds to
  the new composed hash, and the pinned tests fail until the pins are reviewed again.
- The record does not commission work on other entries, and does not authorize implementation, publication, merge or paid calls.

## Decider and provenance

- Decider: the operator (adoption, 2026-11-29: "Adopt it"; the successor plan, 2026-11-27: "Let us go with the successor plan in
  that case"; the plan number, 2026-11-27: "Yes, 12.15 is fine"; the plan, v4, 2026-11-27: "Approve hash + decisions"). This
  record's acceptance takes effect on the operator-approved merge of the PR that files it.
- Mechanism: Claude and Codex through Plan 12.15, reviewed by Fable 5.2 and Codex CLI on #673; drafted by Claude.
- Source of the quoted words: operator messages in the Claude Code session for Plan 12.15, also recorded in `adoption.json`,
  `closure.json` and #673.

## Open items

1. The session export for the quotes above, to be filed as source S21 in `docs/decisions/README.md` (none is filed yet), produced
   by the operator through the app's session Export and checked as S20 was. Until it is filed, the quotes rest on `adoption.json`,
   the plan file and #673.
