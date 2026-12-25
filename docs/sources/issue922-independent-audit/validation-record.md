# #922 paired specification validation

The CI specification text was checked against main `be7f7c3` on 2026-12-24. [Issue #922](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/922) holds review and publication decisions.

## Filed documents

| PDF | SHA-256 | Pages | Validator |
|---|---|---:|---|
| `Optimus-Cost-Agent-Architecture-v2.28.pdf` | `71719f7847fcd3937aa282eef42e2767be04a9693cfecefe9005d963f9d9a506` | 29 | PASS |
| `Optimus-Cost-Agent-Test-Strategy-v1.13.pdf` | `ad994c6f21111e5e2ebc9b8560a06ee80f1a7d71c807e28069e7cf1847308e3b` | 28 | PASS |

| Archived predecessor | SHA-256 |
|---|---|
| `Optimus-Cost-Agent-Architecture-v2.27.pdf` | `b0582e196242100937c456af79ca524a069cd90ee8b282aa5f42bdf010a534b5` |
| `Optimus-Cost-Agent-Test-Strategy-v1.12.pdf` | `bcf61616ea72af5f4af66656c2a99d62e4d8e256119a86c0acc9a8a831bfad7c` |

## Source identities

| Source | SHA-256 |
|---|---|
| `sources/edits.json` | `f0f9c655481a3512523d0a3ca360bb26b9850de3703f8f01cd1b26bf72cf8f17` |
| `sources/hld-14-context-engine.md` | `9f6029e296178f617efa97835c74ecccae04cd68b2a2cab9fb8fdbec1f1a0db4` |
| `sources/hld-15-capability-status.md` | `023aa0619d3d5e3801856a37c804aa692c05be89fe10044c68fcb1fcca1ca7f3` |
| `sources/hld-cover.md` | `6006f3c431bad3bf6eaaa8ab296b19c912e4ad3f8a88d87bc5ef91919bfbd74a` |
| `sources/page-updates.json` | `95d01671a6e08b6c32f18796a8c281e7b3ef097b083d6200d16f47f811c1c967` |
| `sources/test-15-context-evidence.md` | `88591109f153947eca79a9a8e700af1a8febfc2b6c5adbdd6fad80af2116a5b6` |
| `sources/test-16-capability-status.md` | `b791bec881eb2cd142b1cc0dfa7b2fe33c31b502d98701bf69bc379f57ae244d` |
| `sources/test-cover.md` | `4a7a5c5a10d9303423b3e172564218403f7f8d15d410762253647233315510fb` |

## Reproduction and layout

- Python 3.14.4, ReportLab 5.0.0, pypdf 6.10.2 and Windows Arial produced both pairs in separate output directories. The PDFs, manifests and validation JSON were byte-identical across the two builds. Both reproduced the v2.27 and v1.12 predecessors byte for byte before building the successors.
- The derivation verified all seven resulting sources from nine exact edits. The filed validator passed for both documents, including contiguous pages, mapped predecessors, native carried bodies, per-page labels and footers, and its escape-artifact scan.
- HLD old and new cover p. 1, §12 p. 16 and §13 p. 17 map one to one. Test Strategy cover p. 1 and §8A pp. 7–8 map one to one. The closing chapter maps pp. 23–27 to 23–28. §16.2 remains on p. 27 and §16.3 spans pp. 27–28.
- Poppler 25.07.0 rendered all 57 successor pages and 56 predecessor pages. The 26 unchanged HLD page bodies and 19 unchanged Test Strategy page bodies matched predecessor rasters outside the running headers and footers. The two editions in each pair reported the same `Symbol` and `ArialUnicode` display-font warnings. The warnings also occur in the predecessor font inventories.
- The corrected HLD §12 heading and table fit together on p. 16. Extracted PDF text contains the paired version pointers and the five §16.3 run URLs. The sources follow the predecessor convention of printed URL citations.

This record covers source derivation, deterministic PDF bytes, assembly validation and the stated layout and text checks. Test Strategy §16.3 separately reports the published [#918 CI evidence](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/918#issuecomment-8034212162).
