# #841 LLD v2.51 validation

This dated evidence record is not the work register: [#841](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/841) owns review and completion. Built 2026-12-07 on Windows from main `b0405abfa98ea42cec6d6fa758596f985cc32213`.

## Identities

| Item | SHA-256 |
|---|---|
| `docs/Optimus-Cost-Agent-LLD-v2.51.pdf` (64 pages) | `5e1bd85d3bd37a43b4f99d296a34bc6cb4e33e7cfad6c9b0580689a116be805c` |
| Predecessor `Optimus-Cost-Agent-LLD-v2.50.pdf` (64 pages; moved to `docs/archive/` byte-for-byte) | `260ec305a2e7218085f91a42985731ffa7c5280a19bd3cef7a7f07ed0bfa5c75` |
| `sources/page-updates.json` | `2f0b32b8bb91aa4ef9797241726f15e8fb4d7c49c37ffb1c6d718e69d8cf625c` |
| `sources/edits.json` | `65daa2431e0aecc6074d4930969361c8b5601909d70a6cce8c13786cb40c4142` |
| `sources/lld-cover.md` | `abec8315e401a24f183d28ed11a1c00519fed27b826893b194b3be83dfd369e9` |
| `sources/lld-13-context-integration.md` (equal to #512) | `dd6d3112a69dffc309be39841dda2a0e685ab3c5dcaf998a53d32d733ebcf794` |
| `sources/lld-14-capability-status.md` (equal to #512) | `352dc4374cda2bf89f2c61edce9d0ae36d934556553d5c28d8c8b834ae6e4fc1` |

Toolchain: Python 3.14.10, ReportLab 5.0.0, pypdf 6.10.2, Windows Arial fonts, Poppler `pdftotext` 25.07.0 and `pdftoppm` 26.11.0.

## Checks

| Check | Result |
|---|---|
| `derive_sources.py` | PASS; reproduced three complete sources with exactly one edit |
| `build_successor.py`, separate output folders | PASS; both builds produced SHA-256 `5e1bd85d…` |
| `validate_corrections.py` JSON `status` | PASS; 64 pages, all 64 predecessor pages mapped, 17 carried native pages equal baseline, all baseline pages once, no escape artifacts |
| Physical page 18 text extraction | PASS; Plan/Chat `No`, Agent `Yes`, enforcement names mode guard and Agent policy/provenance |
| Physical page 18 and adjacent page 19 visual inspection | PASS at 120 dpi; table fits, no clipping or overprinting. Poppler reported unavailable display fonts for Symbol and ArialUnicode; rendered pages remained legible. |
| Other page content comparison with v2.50 | PASS; compared 62 pages (excluding cover and changed page 18); no unexpected body differences after removing version headers and footers |
| PDF metadata | PASS; title is `Optimus - Low-Level Design v2.51 - issue 841 Plan/Chat WEB permission matrix`; author `Optimus Cost Agent`; date `2026-12-07`; subject pins the correction to main `b0405ab` |
| Source/PDF binding test | PASS; `pytest tests/unit/docs/test_issue841_source_bindings.py tests/unit/docs/test_docs_index.py -q` on Windows/Python 3.14.10, branch `agent/codex/issue-841-web-permission-matrix`, HEAD `b0405abfa98ea42cec6d6fa758596f985cc32213`; active guarded runs `20261207T034526-60196-72bdc0`, `20261207T034700-32572-48ee35`, `20261207T035400-32092-fb4508` and `20261207T160903-53360-03468d`, each 10 passed. The latest run followed the final review-posting and status edits. The preceding run `20261207T034445-52656-67a9d0` had 9 passed/1 failed because ADR-058 was absent from top-level `docs/README.md`; its row was added, and the final run passed after correcting the copied row UTF-8 text.
| Docs index test | PASS in the same focused run; current-document inventory passed with only the approved staged issue #841 files visible to `git ls-files`.
| Ruff | PASS; `uv run --no-sync --python .venv/Scripts/python.exe ruff check .` on Windows/Python 3.14.10 with Ruff 0.15.20; all checks passed.
| Documentary route | PASS; `python -m pytest --no-cov -q tests/unit/docs tests/unit/guardrails/test_ci_parity.py tests/unit/tools/test_doc_paths.py tests/unit/tools/test_github_work_tracking.py tests/unit/tools/test_plan115_docs.py tests/unit/tools/test_plan116_local_startup_docs.py tests/unit/tools/test_run_plan117_custody_feasibility.py tests/unit/tools/test_verify_masterplan_impact.py tests/integration/release/test_phase1_release_gate_cli.py`; active guarded runs `20261207T155021-62620-088056` and `20261207T160526-45820-90f933`, each 802 passed, 2 skipped (154.86s and 151.66s); the latter followed final status edits.
| Gates profile, first attempt | FAIL; run `20261207T155308-23012-7c50f5`: 363 passed, 2 skipped, 2 failed, 1 setup error. The failures were `test_test_profiles.py` expectations for `tests/unit/context_engine/test_code_index.py` in the profile tier manifest; the setup error reported an unprovisioned ast-grep environment. The environment lacked all-extras `tree-sitter` and the isolated hook environment.
| Gates profile, after prerequisites | PASS; `python -m pytest --no-cov -q --profile gates`; active guarded run `20261207T160020-29528-53cf27`, 366 passed, 1 skipped, 19139 deselected in 188.46s.
| ast-grep environment | PASS; `python -m pre_commit run optimus-ast-grep --all-files` with `PRE_COMMIT_HOME` under the ignored worktree `.venv`; hook provisioned and passed.
| Normal pre-commit commit attempt | BLOCKED by `check-added-large-files`: v2.51 PDF is 15393 KB and exceeds the default 500 KB limit. Trailing whitespace, Ruff, Ruff-format, Bandit, ast-grep, config trust scan, both secret scans, mypy, mypy-audit and commit pytest-coverage passed; YAML/TOML skipped with no applicable files. Git created no commit.
| One-commit size-hook exception | Operator approved  Approve this one-hook exception  on 2026-12-08 (Asia/Calcutta) for this reviewed #841 commit only. The commit invocation sets process-local `SKIP=check-added-large-files`; no project hook policy is changed.

## Comparison with main

The only semantic edit is on native baseline page 16, physical page 18. The `Policy-gated web search / extract` row changes Plan/Chat from `Yes` to `No`, preserves Agent as `Yes`, and identifies the mode guard for Plan/Chat. All other source pages are carried from #512. HLD v2.27 and runtime permission code are unchanged. Plan 12.17 separately proposes `PUBLIC_METADATA` allowance in Chat and Agent and denial in Plan; that proposal remains outside #841. The LLD §11A Test Strategy v1.10 pointer remains a separate pending correction recorded on #733.

ADR-058 records the operator's exact selection; Codex and Claude content review is complete. Claude's review is posted at [#841 comment](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/841#issuecomment-7487516921); local commit, push and draft PR are separately authorized. No runtime test, live provider call or service was involved.
