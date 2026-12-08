# #841 LLD v2.51 successor sources

This source bundle builds the LLD v2.51 successor for [#841](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/841). The issue owns the work and completion.

## Scope

Only the WEB search/extract row in the §4A mode-specific permission matrix changes, on physical page 18 (native baseline page 16). Plan/Chat is denied; Agent remains subject to its existing artifact, approval, policy and provenance controls. The current runtime guard, HLD v2.27 and Plan 12.17 `PUBLIC_METADATA` surface are unchanged. The separate #733 LLD Test Strategy pointer finding remains outside this issue.

The operator selected “Keep the runtime guard and correct the LLD” on 2026-12-07 in Codex chat `01a24cc1-fead-7b01-a018-38f720db9913`. See [ADR-058](../../decisions/ADR-058-plan-chat-web-permission-matrix.md). Review and publication authority remain separate.

## Contents and reproducibility

- `sources/edits.json`: one exact row edit against #512's LLD source at native baseline page 16.
- `sources/page-updates.json`: complete baseline-keyed LLD sources with the approved row correction.
- `sources/lld-cover.md`: the v2.51 cover and evidence boundary.
- `sources/lld-13-context-integration.md` and `sources/lld-14-capability-status.md`: carried byte-for-byte from #512.
- `tools/derive_sources.py`: derives the page map and carried chapters from #512 sources; the exact edit must match once.
- `tools/build_successor.py`: rebuilds and verifies v2.50 from #512 sources, then builds v2.51 from archived native LLD v2.41 with the shared renderer.
- `validation-record.md`: artifact identities, page checks, rendered review and validation results.

Use Python 3.14, ReportLab 5.0.0, pypdf 6.10.2, Windows Arial fonts and Poppler for extraction and page rendering. From the repository root:

```powershell
uv run --no-sync python -X utf8 -I docs/sources/issue841-web-permission-matrix/tools/derive_sources.py . <derived-dir>
uv run --no-sync python -X utf8 -I docs/sources/issue841-web-permission-matrix/tools/build_successor.py . <out-dir>
uv run --no-sync python -X utf8 -I docs/sources/capability-evidence-correction/tools/validate_corrections.py . <out-dir>
```

The validator's JSON `status` must be `PASS`; its exit code alone is not the result. No runtime code, live provider call or service is involved.
