# ADR-060: M5a is not qualified, and case 4's failure is attributed to the gold's convention

**Status.** Accepted by the operator on 2026-12-10 ("Accept (Recommended)", same session as below). Content review at
CP3: Fable 5.2, then Gemini Neon High standing in for Codex (accept with changes, applied).

**Date.** 2026-12-10.

**Decider.** Operator.

## Context and provenance

Plan 12.17 v2 (#836) qualifies M5a against a sealed gold that is opened once. ADR-059 records the re-sealed gold. The
evidence:

1. **The opening.**
   - `reports/plan12-memory-m5a/qualification.json`, run on `4b971de`.
   - Custody, timing, preflight, the envelope and case 7's controls passed. Every scored case failed at least one gate.
   - The gold is spent.
2. **The one diagnosis.**
   - `qualification-diagnosis.json`, pre-registered in `qualification-diagnosis-rules.md` at `5126935`.
   - Codex attributed all 30 differing paths. Under the pre-registered rule the decision was `fix_first`.
   - The only core trigger was case 4's `edge_count`, `edges[]` and `runtime_scope_on_compile_edges[]`, which Codex
     attributed to product behaviour. In each, the gold has more.
3. **The Maven oracle.**
   - `case4-maven-oracle-tree.txt`. Real Maven 3.9.6 ran offline over the same captured POMs, without the gold.
   - It agrees with the product: the same 40 nodes, all 39 resolved-tree edges, and no runtime-on-compile edge.
   - The only declared edges the product lacks are `spring-boot-web-server` → `spring-boot` and → `spring-web`. Maven
     drops them too: the nearest occurrence of `spring-boot-web-server` comes through
     `spring-boot-starter-tomcat-runtime`, whose declaration excludes `*:*`.
   - Limit: the plugin's verbose mode crashed. That the product's other 32 edges are Maven's omitted duplicates is inferred
     from the declared edges, not printed by Maven.
4. **The one-bit check.**
   - `case4-one-bit-check.json`, pre-registered in `case4-one-bit-check-rules.md` at `240372b`.
   - The prediction was the product's walk with every occurrence expanded along its own path: 73 edges and 21 runtime
     pairs.
   - Codex compared it with the gold in the scorer's own form. Edges, runtime pairs and edge count were all `equal`.

The operator's selections are verbatim option labels from the Claude Code session
`415aa65e-ae62-47a2-bdba-bad95a82d3b3` (M5a orchestration), 2026-12-10, each put with Fable 5.2's recommendation:

- after the opening: "Diagnose once (Recommended)";
- after `fix_first`: "Fix from public corpus (Recommended)";
- after the Maven evidence: "One-bit check (Recommended)".

`case4-one-bit-check-rules.md` pre-registered the consequence of `all_equal`, and this record applies it.

## Decision

1. **Case 4 is attributed to the gold's convention.**
   - Its three core differences come from the gold expanding every occurrence of a node. Maven, and the product, keep
     only the nearest occurrence.
   - The diagnosis record and both pre-registrations stay unchanged. This record supersedes only the case 4
     attribution, and with it the `fix_first` decision. No other attribution is changed.
2. **The delivery claim.** M5a is **not qualified**. The attribution is predominantly the evaluation method: evaluator
   projection and gold conventions. Two narrower items are named alongside, and the first is still open:
   - the non-core note-subject differences attributed to product behaviour (#871), to be re-checked from public sources;
   - the exclusions already recorded in ADR-059 (#867, #868).
3. **The product is not changed** on this evidence. Whether `/deps` should also report every occurrence is a product
   question (#870), not a defect.
4. **Requalification belongs to #869**, with a fresh corpus and gold. Its contract states the edge and scope convention
   explicitly, the gold author holds the codec from the start, and a pre-seal pilot runs on one public mirror case.
   This corpus and gold may serve only as rehearsal material.
5. **Plan 12.17 closes no Definition-of-Done claim** that depends on qualification. Its other evidence stands as recorded.

## Alternatives and trade-offs

- **Keep `fix_first` and change the product to every occurrence.** Rejected. The product would diverge from what Maven
  resolves. #870 keeps the question open as a product decision.
- **Override on the Maven evidence alone.** Not chosen. It rested on an inference about the gold, which the one-bit check
  then tested.
- **Release the case 4 values (tier 2).** Not needed: the one-bit check settled the attribution. Its three `equal` verdicts against a
  public prediction disclose those three gold fields in full; that is acceptable because this gold is spent and its
  corpus is retired (#869).

## Authority and boundaries

- This record decides the case 4 attribution and the M5a delivery claim only.
- It authorizes no product change, paid or live call, merge or new qualification run.
- The successor's design belongs to #869.
