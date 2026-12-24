# ADR-064: Expired dependency-audit exceptions give no credit

**Date:** 2026-12-23. **Decider:** the operator. **Status:** Operator decision accepted for Plan 12.20.

## Operator decision

In the [#917 discussion](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/917) on 2026-12-23, the operator wrote:

> Let us go with Option A.

Option A keeps the dependency audit strict on every PR, including documentary changes, and every main push. It targets triage within one working day of detection. The target governs response time. It gives no audit credit.

On the same date, after reviewing [Plan 12.20 revision 3](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919) and its sibling plan, the operator wrote in the #917 delivery discussion:

> Approved, including #918’s concurrent installation decision. Please proceed with #919 followed by #918, using separate worktrees, Claude Opus 5.6 High reviews and the usual CI, merge and cleanup process.

The [shared authorization receipt](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919#issuecomment-7996417739) records the approval. Codex proposed the UTC and reporting mechanism below in revision 3. Delivery authority comes from the operator and remains subject to the approved plan's evidence and review gates.

## Context and trade-offs

The revision 3 baseline's [exception parser](https://github.com/vibhanshu-agarwal/optimus-cost-agent/blob/8b799db/tools/check_dependency_audit.py#L130-L159) aborts before scanning when a record reaches its expiry date. Keeping that behavior forces policy cleanup first, even if the advisory is absent. Removing expiry enforcement would extend temporary risk acceptance. The operator chose to continue the full scan with zero credit for expired records. This preserves the blocking verdict for any unexcepted finding and leaves a visible cleanup warning if the advisory is absent. #917 also considered warning routes for inherited findings. Option A retains the same gate for every route.

## Adopted rule

- Validate the entire policy before classifying exceptions. Malformed records and duplicate normalized keys fail even when they appear stale. Keep matching exact to the normalized package, version and primary advisory ID.
- Expiry takes effect at 00:00 UTC on the recorded date. A record is stale when its expiry is at or before the later of the UTC dates at scan start and at decision. A scan spanning midnight cannot extend approval, and a backward clock cannot restore a record already stale at the start.
- Subtract only active exact matches from the complete verified scan. A stale match still present blocks as an unexcepted advisory. When the complete scan has no unexcepted findings, a well-formed stale record yields a warning and the audit passes. Invalid, incomplete, cancelled or missing audits do not yield a green required gate.
- Emit one warning per stale key after a complete scan, with only package, version and primary advisory ID. In GitHub Actions also emit one fixed annotation with the stale count. Keep the existing scan inputs and ordinary result format. The owner removes the record with the fix and triages any remaining stale warning on the owning issue. There is no automatic renewal.

[#919](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/919) owns implementation, verification and rollback. [#918](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/918) owns independent CI results and installation scheduling. [#910](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/910) owns the Pillow fix and removal of its exception. Any fresh exception requires independent review and explicit operator approval. If a revert restores the pre-scan expiry failure, coordinate remediation or record removal with the owner and record the reversal in a new ADR.
