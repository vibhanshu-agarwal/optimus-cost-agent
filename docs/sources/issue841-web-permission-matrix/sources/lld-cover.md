# Optimus - Low-Level Design

**Version 2.51 — #841 Plan/Chat WEB permission matrix, 2026-12-07.**

Predecessor: Optimus-Cost-Agent-LLD-v2.50.pdf; SHA-256 `260ec305a2e7218085f91a42985731ffa7c5280a19bd3cef7a7f07ed0bfa5c75`. Retain its bytes unchanged in `docs/archive/`.

**Edition scope.** Only the §4A mode-specific permission matrix changes, on physical page 18 (native baseline page 16). Policy-gated web search/extract is denied in Plan/Chat and permitted in Agent subject to its existing policy and provenance controls. All other content is carried from v2.50 with its original stated pins.

**Evidence boundary.** The matrix correction follows the mode guard at main `b0405abfa98ea42cec6d6fa758596f985cc32213`. HLD v2.27 and runtime behavior are unchanged. `PUBLIC_METADATA` remains a separate permission surface under Plan 12.17. The pending LLD §11A Test Strategy pointer correction recorded on #733 is outside this edition.

**Authority.** The operator selected “Keep the runtime guard and correct the LLD” on 2026-12-07 in Codex chat `01a24cc1-fead-7b01-a018-38f720db9913`. This edition implements that #841 documentation disposition. Publication and merge require their own authority.
