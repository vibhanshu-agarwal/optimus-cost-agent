# #831 CI job split — HLD v2.27 and Test Strategy v1.12 successor sources

Sources, tools and validation record for HLD v2.27 and Test Strategy v1.12, which bring the documents up to date with the split of the required Linux check (PR #830; ADR-052, ADR-054, ADR-055). [#831](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/831) owns progress, review and completion; this bundle is not a work register.

## What changes

Checked against main `231563cd9cf81c701bc2c408c0770f95b7336855`:

- **Test Strategy §8A (native baseline page 7).** The coverage dataset is the full suite's locally and the two product shards' combined data in CI; the two CI modes of the gate are listed; the sentences saying CI runs `--run-full-suite` and uploads no JSON report are replaced by a description of the jobs, the route, the aggregate and the uploads.
- **Test Strategy §15.1 and §15.6.** Two sentences that assumed one full-suite dataset.
- **Test Strategy §16.2.** New dated entry: the run times measured for the split, as reported on #785, with their sample sizes and limits.
- **HLD §12 (native baseline page 12).** The code-coverage row describes the split check and points to Test Strategy v1.12.
- **HLD §13 (native baseline page 13).** The Test Strategy pointer moves from v1.10 to v1.12.

The covers are new. All other content is carried from HLD v2.26 and Test Strategy v1.11 unchanged, each with its own pins. HLD keeps 29 pages; the Test Strategy grows from 26 to 27.

**LLD v2.50 has no successor.** No statement in it says CI runs one job or `--run-full-suite`.

## Contents

- `sources/edits.json`: the exact OLD/NEW edits, written by Claude.
- `sources/page-updates.json`: the HLD page sources (from the [#512 bundle](../issue512-answer-settlement/)) and the Test Strategy page sources (from the [#361 bundle](../issue361-search-independent-metadata/)) with those edits applied, keyed by native baseline page (HLD v2.18, Test Strategy v1.7).
- `sources/hld-14-context-engine.md`, `sources/hld-15-capability-status.md`: copied from the #512 bundle unchanged. `sources/test-15-context-evidence.md`, `sources/test-16-capability-status.md`: the #361 chapters with the edits.
- `sources/hld-cover.md`, `sources/test-cover.md`: the covers.
- `tools/derive_sources.py`: each OLD must occur exactly once in its predecessor, and the result must equal the filed sources byte for byte.
- `tools/build_successors.py`: the #512 builder with the Test Strategy added. It reuses the filed renderer of [`../capability-evidence-correction/tools/build_corrections.py`](../capability-evidence-correction/tools/build_corrections.py).
- [`validation-record.md`](validation-record.md): identities, checks and the comparison with main.

As with #576 and #512, no `build-manifest.json` is filed (its digests trip the secret scan): the build writes it to its output folder for the validator. The digests are in `validation-record.md` and checked by `tests/unit/docs/test_issue831_source_bindings.py`.

## Rebuild

```bash
python -X utf8 -I docs/sources/issue831-ci-job-split/tools/derive_sources.py . <derived-dir>
python -X utf8 -I docs/sources/issue831-ci-job-split/tools/build_successors.py . <out-dir>
python -X utf8 -I docs/sources/capability-evidence-correction/tools/validate_corrections.py . <out-dir>
```

The validator exits zero even when a check fails: the result is the `status` field of the `document-validation.json` it writes, which must be `PASS` for both documents.

The build needs Python with ReportLab 5.0.0 and pypdf 6.10.2, and the Windows Arial fonts. These are documentation tools, not project dependencies.
