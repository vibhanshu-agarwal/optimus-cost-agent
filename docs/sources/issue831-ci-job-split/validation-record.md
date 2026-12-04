# #831 HLD v2.27 and Test Strategy v1.12 validation

This is a dated evidence record, not the work register: [#831](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/831) owns review and completion. Built 2026-12-04 on Windows from main `231563cd9cf81c701bc2c408c0770f95b7336855`.

## Identities

| Item | SHA-256 |
|---|---|
| `docs/Optimus-Cost-Agent-Architecture-v2.27.pdf` (29 pages) | `b0582e196242100937c456af79ca524a069cd90ee8b282aa5f42bdf010a534b5` |
| `docs/Optimus-Cost-Agent-Test-Strategy-v1.12.pdf` (27 pages) | `bcf61616ea72af5f4af66656c2a99d62e4d8e256119a86c0acc9a8a831bfad7c` |
| Predecessor `Optimus-Cost-Agent-Architecture-v2.26.pdf` (moved to `docs/archive/` unchanged) | `cb75f9d46613d91dc1fc6501bd651d99779ae2881307f77b44215ea1a5bcd9a6` |
| Predecessor `Optimus-Cost-Agent-Test-Strategy-v1.11.pdf` (moved to `docs/archive/` unchanged) | `f417e97e966e41d6603e29f19b649cfd2c810ef0aed0bf6f937f85ecbe107616` |
| `sources/edits.json` | `d900da5b6d0ae61041af82cee0f1c6018d3b8d6a30aea182a1824eab3b92471f` |
| `sources/page-updates.json` | `d348c5d44b7f0cc0b45203735d3b5dd06d2e6c17ead0ca3294ac8c2f62ec9273` |
| `sources/hld-cover.md` | `c3874260a59ffcc9d5d7e076fd2d42571209116e7741b99327fbce81aba9b025` |
| `sources/test-cover.md` | `50d97e20957391bdb71d3bcb81c601095476c12f85f350ff8f8636a1c55f6f0d` |
| `sources/hld-14-context-engine.md` (equal to #512's) | `9f6029e296178f617efa97835c74ecccae04cd68b2a2cab9fb8fdbec1f1a0db4` |
| `sources/hld-15-capability-status.md` (equal to #512's) | `023aa0619d3d5e3801856a37c804aa692c05be89fe10044c68fcb1fcca1ca7f3` |
| `sources/test-15-context-evidence.md` (edited) | `88591109f153947eca79a9a8e700af1a8febfc2b6c5adbdd6fad80af2116a5b6` |
| `sources/test-16-capability-status.md` (edited) | `6154103d14f7926d88e8c3f1ec0190769ac52455250c9f91c43e8d79e81c5b8e` |

Toolchain: Python 3.14.4, ReportLab 5.0.0, pypdf 6.10.2, Windows Arial fonts; Poppler for text extraction and page images.

## Checks

| Check | Result |
|---|---|
| Predecessors reproduced first, with their own filed tools | #512 `derive_sources.py` and `build_successor.py`: HLD v2.26 rebuilt byte for byte (`cb75f9d4…`). #361 `derive_sources.py` and `build_successors.py`: Test Strategy v1.11 rebuilt byte for byte (`f417e97e…`). |
| `derive_sources.py` (this bundle) | 5 sources and 12 exact edits verified against the filed sources |
| `build_successors.py`, run twice into separate folders | Same PDF bytes both times |
| Filed `validate_corrections.py` | `document-validation.json` status PASS for both documents, no failures |
| Word diff of each successor against its predecessor, page headers and footers removed | Only the covers and the listed edits differ |
| Rendered pages read | HLD pages 1, 16 and 17; Test Strategy pages 1, 7, 8, 17, 19, 26 and 27. No clipping, overprinting or broken table. |

## Comparison with main

| # | Statement | What the documents said | What main does | Verdict |
|---|---|---|---|---|
| 1 | CI's coverage command | HLD §12 and Test Strategy §8A: `--run-full-suite`, then `coverage_products validate` | Two shards run `--run-product-suite product-N` and validate their own run; `product-coverage` runs `--combine-product` (`.github/workflows/guardrails.yml`) | Stale, corrected |
| 2 | Coverage dataset | Test Strategy §8A, §15.1, §15.6: one full-suite dataset | In CI, the product shards' combined dataset (ADR-055; `tools/check_product_coverage.py`) | Stale for CI, corrected |
| 3 | JSON report upload | Test Strategy §8A: not implemented | The combined report and coverage JSON are uploaded | Stale, corrected |
| 4 | §8B tool table, "Implemented; CI-enforced (§8A)" | As quoted | Still true | Unchanged |
| 5 | HLD capability table, "CI-enforced (`guardrails.yml`); measured at cf9bb9d" | As quoted | Still true | Unchanged |
| 6 | Dated rows naming `--run-full-suite` or a past `clean-environment-recheck` job | History at their own pins | Not applicable | Unchanged |
| 7 | LLD v2.50 | No statement of what CI runs | — | No successor |
| 8 | Guardrails and Workflow v1.5 §6.2 | CI re-runs the pre-commit checks; concurrency cancels stale runs | Names no job shape. Pushes to main are not cancelled (ADR-052 Decision 2), and a documents-only pull request runs a subset of the tests | Not about the single job; not changed here |

## Targeted tests

Windows, 2026-12-04, on this bundle's uncommitted tree over `231563cd`, with the successor PDFs in place; development evidence, not an exact-commit acceptance run.

| Run | Result |
|---|---|
| `tests/unit/docs`, `test_doc_paths.py`, `test_github_work_tracking.py`, `test_plan115_docs.py`, `test_plan116_local_startup_docs.py` | 503 passed, 1 skipped; exit 0 |
| `test_ci_parity.py`, `test_verify_masterplan_impact.py`, `test_run_plan117_custody_feasibility.py`, `test_phase1_release_gate_cli.py` | 288 passed, 1 skipped; exit 0 |
| `--profile gates` | 366 passed, 1 skipped; exit 0 |
| `ruff check .`; `tools/check_ruff_format.py` (index mode) | Passed |

No full suite, CI run or live run is part of this record.
