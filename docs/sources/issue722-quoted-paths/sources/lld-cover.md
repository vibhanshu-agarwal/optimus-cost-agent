# Optimus - Low-Level Design

**Version 2.52 — #722 quoted directive paths, 2026-12-13.**

Predecessor: Optimus-Cost-Agent-LLD-v2.51.pdf; SHA-256 `5e1bd85d3bd37a43b4f99d296a34bc6cb4e33e7cfad6c9b0580689a116be805c`. Retain its bytes unchanged in `docs/archive/`.

**Edition scope.** Only §4B.1 and §4B.3 change (native baseline page 19): the quoted path form of READ, WRITE, EDIT, the ranged READ, the OUTLINE and LIST index lines and TEST arguments; the `PLAN_PATH_UNQUOTED` notice; the EDIT header binding of a quoted header; the current agent and multi-turn planner prompt versions; and the stored-plan `record_version` guard. All other content is carried from v2.51 with its original stated pins.

**Evidence boundary.** The changed statements follow the code at main `7e498718acd9a739123cbbc36269f757664c4702`. They describe what #711 and #721 delivered; no runtime change, live run or paid call is part of this edition. The index tools themselves and `record_version` 4's dependency receipt (Plan 12.17) are not described here.

**Authority.** #722 is the documentation work item. Publication and merge require their own authority.
