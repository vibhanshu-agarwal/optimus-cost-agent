# #722 LLD v2.52 validation

This dated evidence record is not the work register: [#722](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/722) owns review and completion. Built 2026-12-13 on Windows from main `7e498718acd9a739123cbbc36269f757664c4702`.

## Identities

| Item | SHA-256 |
|---|---|
| `docs/Optimus-Cost-Agent-LLD-v2.52.pdf` (65 pages) | `bdf2f75075cdb1e7c6aa9fbeb46441aa395032a8917ee06e4153e2396f485182` |
| Predecessor `Optimus-Cost-Agent-LLD-v2.51.pdf` (64 pages; moved to `docs/archive/` byte for byte) | `5e1bd85d3bd37a43b4f99d296a34bc6cb4e33e7cfad6c9b0580689a116be805c` |
| `sources/page-updates.json` | `c97966966e19ec038a13a4afd6a10b69ed3103394c8faa16a14e7bd7843397ee` |
| `sources/edits.json` | `15c22b44d057004dab62008cd80a9c8cd12443c3cd0943c56068e836063d1085` |
| `sources/lld-cover.md` | `17235d5f7e3ba50153ef4c76f6d78d375576318a1e64185439ceb0854a9b0a5a` |
| `sources/lld-13-context-integration.md` | `dd6d3112a69dffc309be39841dda2a0e685ab3c5dcaf998a53d32d733ebcf794` |
| `sources/lld-14-capability-status.md` | `352dc4374cda2bf89f2c61edce9d0ae36d934556553d5c28d8c8b834ae6e4fc1` |

## Checks

| Check | Result |
|---|---|
| `derive_sources.py` | PASS; reproduced three complete sources with four exact edits |
| `build_successor.py`, two output folders | PASS; same PDF bytes both times, after rebuilding v2.51 byte for byte |
| `validate_corrections.py` JSON `status` | PASS |
| Page text comparison with v2.51, headers and footers removed | Body differences only from physical page 21 to page 25 (§4B and the reflow of its pages); 59 other body pages are equal |
| Physical pages 21 to 23 rendered at 70 dpi and read | No clipping or overprinting. The added text moved later §4B lines by one page, so the edition has 65 pages, not 64. Poppler reported unavailable display fonts for Symbol and ArialUnicode; the pages stayed legible. |
| Codex CLI review (gpt-6.2-sol, high; posted on #722) | REJECT with three Medium and one Low on the first staged text. The Medium findings (the notice's triggers, the TEST quoting cases, the replay condition) were fixed and the edition rebuilt and rechecked; the Low is answered on the issue. The fixed text was not re-reviewed. |

The toolchain is Python 3.14, ReportLab 5.0.0, pypdf 6.10.2 and Windows Arial fonts. No runtime test, live run, paid call or service is part of this record. Existing line citations on page 19 keep their original pins; the new statements cite `7e49871`.
