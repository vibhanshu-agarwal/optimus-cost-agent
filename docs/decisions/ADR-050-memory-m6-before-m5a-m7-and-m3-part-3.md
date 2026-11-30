# ADR-050: Schedule memory M6 before M5a, M7 and M3 part 3

**Status:** Accepted-with-open-items. Effective on the operator-approved merge of the docs-only filing PR.

**Date:** 2026-11-30.

**Decider:** The operator. Codex drafted the record for Fable 5.2 and Claude review. Claude files it with Plan 12.16 and tracks the work in a new child issue of [#235](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235).

## Context and evidence

[ADR-031](ADR-031-project-memory-and-evidence.md) line 17 and [memory design v4](../superpowers/specs/2026-10-22-plan12-memory-design_v4.md) line 21 put M6 after M5a and M7. They listed M3 as one entry. Plan 12.11 delivered the relevant Gate and continuity paths. Plan 12.12 delivered backups and import in PR #542. [#491](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/491) holds the remaining M3 work, called M3 part 3. M2’s residuals stay with #235 and do not gate M6.

Discovery v12 §7 line 968 gives M6 the dependencies “M3; evaluation”. Line 966 limits M5a’s downstream gate to “M7’s dependency integration”. Line 967 gives M7 no downstream gate.

**Design analysis.** The delivered M3 paths and evaluation contract satisfy M6’s design dependencies. M3 part 3 interacts with M6 through later encryption, rotation and recovery of the plaintext task archive.

**Paraphrase relayed by the Plan 12.15 session.** The operator wants M6 planned next, ahead of M5a, M7 and M3 part 3. The operator’s reason in their own words remains open.

## Operator selections

These selections came from Claude’s operator chat on 2026-11-30. The shared Round 133 authoring briefs relay the exact words.

| Selection | Shared source |
|---|---|
| “New ADR-050 (Recommended)” | `brief.md`, lines 53–57 |
| “Yes, 12.16 (Recommended)” | `brief.md`, line 58 |
| “Archive in M6, plaintext (Recommended)” | `brief.md`, lines 59–66 |
| “Lean M6, file the rule (Recommended)” | `brief-v2.md`, lines 14–17 |
| “Host-written summary (Recommended)” | `brief-v2.md`, lines 18–21 |
| “No item references (Recommended)” | `brief-v4.md`, lines 10–15 |

The offered sixth option read “A row is the checkpoint plus the host-written summary (files, tests, commit subject), exactly your decision 5. It holds no memory item, so /forget and item purge have nothing there; episodes get their own /memory episodes purge. Removes the cross-store exclusion and deletion machinery; Claude estimates roughly 12 working days. Cost: an episode can't show which memories the task used.”

## Options considered

| Option | Trade-off and disposition |
|---|---|
| New schedule ADR | Preserves the published predecessor and gives the changed schedule one authority. Requires an index update. Selected. |
| Plan-only schedule or edit ADR-031 | The first leaves the decision log with the old order. The second breaks decision-log rule 5. Both rejected. |
| Plaintext archive in M6 | Makes task history browsable now and adds a plaintext copy to manage. Selected. |
| Wait for M3 part 3 or use temporary pointers and digests | Waiting delays recall. Pointers limit plaintext but provide little readback and require another migration. Both rejected. |
| Host-written summary plus checkpoint | Provides readable recall without a model call. Free text needs limits and persistence checks. Selected. Checkpoint facts alone and a model-written summary were rejected. |
| Remove memory item references | Keeps episode purge local to Postgres. Episodes cannot show which memories a task used. Selected. Keeping references and the full cross-store deletion machinery, or deferring the archive, was rejected. |
| Lean M6 and separate admission work | Preserves the current safety rules. Strength will act rarely and ships dormant. Selected. Relaxing admission in M6 or scheduling relaxation first was rejected. [#736](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/736) owns that work. |

## Decision

**Supersedes the delivery-order sentence of ADR-031.** M0a-1 through M0a-3, M0b, M1, delivered M3 parts 1 and 2, and M2 precede M6. M6 precedes M5a, M7, M3 part 3 and M5b. This is a serial scheduling choice. Discovery §7 still governs dependencies. ADR-050 also supersedes spec v4’s order sentence and preserves its published bytes.

The operator has yet to place M3 part 3 relative to the other slices after M6. Claude recommends leaving that choice open. Placing it immediately after M6 shortens plaintext exposure. Placing it later allows other feature work to proceed first and lengthens that exposure. M5a still gates M7’s dependency integration.

The operator selected a plaintext archive in M6, with a checkpoint and bounded host-written summary, and then refined the earlier deletion description. Episodes contain task history without memory items or their IDs and versions. `/forget` and item purge have no archive copy to process. The Plan 12.11 deletion journal gains no episode phase. The plan implements a separate episode purge in Postgres and labels the archive plaintext in `/memory`. Its SQL replay fence, copy omissions and physical-residue disclosure are plan mechanisms. #491 owns later archive encryption, rotation and applicable K5 evidence.

## Consequences and authority

ADR-031’s other effective decisions and spec v4’s other design rules continue. [ADR-042](ADR-042-memory-store-topology-commit-and-recovery.md) and [ADR-045](ADR-045-completes-adr-042-deletion-journal-and-recovery-copy.md) remain **Proposed** in the index and describe delivered Plan 12.11 mechanisms. Those item purge and restore mechanisms and [ADR-044](ADR-044-explicit-user-actions-for-user-memory.md)’s accepted explicit-user-action policy retain their scope. Redis remains the authored-memory record. Postgres stays outside ordinary retrieval.

The operator approves the exact plan and record hashes and the plan decisions before filing. Issue changes, service and client releases, keyring writes, paid calls, activation and implementation delivery retain separate authority.

## Open items

1. Record the operator’s verbatim scheduling reason with date and source.
2. Obtain the Claude session export, verify all six selections and any reason against the original turns, and register its identity and SHA-256 under the next available source identifier. ADR-049 reserves S21 for a different export. Until then the shared Round 133 briefs support attribution. The export is archival provenance.