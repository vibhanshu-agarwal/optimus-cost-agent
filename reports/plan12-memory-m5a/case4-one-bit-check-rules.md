# M5a case 4: the one-bit check of the every-occurrence hypothesis (pre-registration)

**Status.** Pre-registered on 2026-12-10, before the run. This file is not edited after the run; results go to a new file.

**Authority.** Operator, 2026-12-10: "One-bit check (Recommended)", on Fable 5.2's recommendation.

## Why

The one diagnosis (`qualification-diagnosis.json`, decision `fix_first`) attributed case 4's `edge_count`, `edges[]` and
`runtime_scope_on_compile_edges[]` differences (the gold has more) to product behaviour. Public evidence contradicts that
attribution. It was gathered without the gold.

- **The Maven oracle.** Real Maven 3.9.6 ran offline over the same 251 captured POMs and the fixture POM.
  - Tool: `maven-dependency-plugin:3.2.0:tree`, with empty placeholder jars. Output: `case4-maven-oracle-tree.txt`.
  - Maven gives the same 40 nodes as the product.
  - All 39 of Maven's resolved-tree edges are in the product's 71.
  - Every Maven node has scope compile, so Maven has no runtime-on-compile edges.
- **Limit.** The plugin's verbose mode crashed (3.2.0), and 3.6.1's dependencies are not cached offline. So "the product's
  other 32 edges are Maven's omitted duplicates" is inferred from the declared edges, not printed by Maven.
- **The one structural difference.**
  - `spring-boot-starter-tomcat-runtime` declares `spring-boot-web-server` with exclusion `*:*`.
    `spring-boot-tomcat` declares it without exclusions, at the same depth.
  - Maven's tie-break picks the excluded path, and Maven's tree shows `spring-boot-web-server` without children. So
    does the product.
- **Hypothesis.** The gold expands every occurrence of a node along its own path. The codec's rule text, "on one
  occurrence", points the same way.

## Prediction (committed before the run)

`case4-every-occurrence-prediction.json` (`hex:8245a8302531dbe57411772484bc118286cee5193b4c546dbec01e0a99a982e1`)
holds the product's case 4 record with three fields replaced under the every-occurrence rule (its text is in the file):

- 73 edges: the product's 71 plus `spring-boot-web-server` → `spring-boot` and → `spring-web`;
- 21 runtime-on-compile pairs, all below `spring-boot-http-converter`'s runtime occurrence through `spring-boot-webmvc`;
- edge count 73.

The rule's walk stays inside the admitted node set; the last wave met 15 model stops outside it.

## The check, once

- `oc_check.py` compares the gold's three fields with the prediction in the scorer's canonical, index-resolved form.
- Codex (gpt-6.2-sol high, read-only, a fresh session) runs it once.
- It prints only `edges`, `runtime_pairs` and `edge_count`, each `equal` or `not_equal`.
- `record_oc.py` accepts only those closed forms. There is no rerun.

## What the result decides

- **All three `equal`:**
  - A new ADR corrects case 4's attribution to gold convention. The frozen pre-registration and the diagnosis record stay
    unchanged.
  - Delivery follows the "not qualified; attribution: evaluation method" branch.
  - The successor qualification's contract defines the edge and scope convention explicitly (resolved tree or every
    occurrence).
  - An issue asks whether the product should report runtime scope on any path. That is a product question, not a defect.
  - The product is not changed.
- **Any `not_equal`, or a `check_error`:** `fix_first` stands, and the operator decides on tier-2 values for the
  differing field.

## Identities (kit `round-154-p1217-task8`)

- `oc_check.py` `hex:313f5271b0847b51852adfa9f57bfba78f685ba1210e8b8a76bc7ba8c0777216`
- `record_oc.py` `hex:8e9f1c3704320de20dd86e24c76a08718c183ff9a908ee21119d75fd4adbff24`
- `brief-oc.md` (before substitution) `hex:a761a80e555b39d23cfa29114f9af9f2733afc5ff198ad566978cb6ff9ee5f40`
- `run_oc.sh` `hex:5cb8a8304ecf0c8e40084f3c18e8d4cb553f73ec74947e11d63b3dadca13da66`
- `oc_predict.py` `hex:5fea891d40fa2468b227b3a0e10a69d54b14d71a03416fa660d8d7ba8f07b8c8`
- `oracle-1/mvn-320c.log` `hex:d97ec383632ff241d436aa5a0c9c7d9e6f3d6af04bc466c8b2a71036d558392a`
