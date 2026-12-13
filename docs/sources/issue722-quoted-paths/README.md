# #722 LLD v2.52 successor sources

This source bundle builds the LLD v2.52 successor for [#722](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/722). The issue owns the work and completion.

## Scope

Only §4B.1 and §4B.3 change (native baseline page 19): the double-quoted form of a directive path that holds a space, the `PLAN_PATH_UNQUOTED` notice, the EDIT header binding of a quoted header, the current agent and multi-turn planner prompt versions, and the stored-plan `record_version` guard. They describe what #711 (PR #719) and #721 delivered, checked against main `7e49871`. No runtime code changes, and HLD v2.27 is unchanged.

Where the code differs from #722's text, the edition follows the code: new plan records are `record_version` 4 (Plan 12.17), with 3 as the quoted-path threshold, and a TEST directive can name a spaced test path (#721).

## Contents and reproducibility

- `sources/edits.json`: four exact edits against #841's LLD source at native baseline page 19.
- `sources/page-updates.json`: complete baseline-keyed LLD sources with those edits applied.
- `sources/lld-cover.md`: the v2.52 cover and evidence boundary.
- `sources/lld-13-context-integration.md` and `sources/lld-14-capability-status.md`: carried byte for byte from #841.
- `tools/derive_sources.py`: derives the page map and carried chapters from #841's sources; each edit must match once.
- `tools/build_successor.py`: rebuilds and verifies v2.51 from #841's sources, then builds v2.52 from archived native LLD v2.41 with the shared renderer.
- `validation-record.md`: artifact identities and checks.

Use Python 3.14, ReportLab 5.0.0, pypdf 6.10.2 and the Windows Arial fonts; Poppler for extraction and page images. From the repository root:

```powershell
uv run --no-project --with reportlab==5.0.0 --with pypdf==6.10.2 python -X utf8 -I docs/sources/issue722-quoted-paths/tools/derive_sources.py . <derived-dir>
uv run --no-project --with reportlab==5.0.0 --with pypdf==6.10.2 python -X utf8 -I docs/sources/issue722-quoted-paths/tools/build_successor.py . <out-dir>
uv run --no-project --with reportlab==5.0.0 --with pypdf==6.10.2 python -X utf8 -I docs/sources/capability-evidence-correction/tools/validate_corrections.py . <out-dir>
```

The validator's JSON `status` must be `PASS`; its exit code alone is not the result.
