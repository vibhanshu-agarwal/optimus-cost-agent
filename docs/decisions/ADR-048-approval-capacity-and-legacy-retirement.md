# ADR-048: Approval records up to 6,400 bytes in at most five parts; legacy approvals are no longer promoted, and revoke removes them

Status: Proposed. Drafted by Claude for [#433](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/433) (residual R1) and [#289](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/289) (Bundle L). The operator's acceptance is recorded before merge. This record partly supersedes [ADR-030](ADR-030-approval-records-in-bounded-keyring-parts.md), which stays frozen. It also closes the compatibility window of the archived [identity design](../superpowers/specs/archive/2026-08-15-p11-fu-18-29-durable-approval-workspace-identity-design.md) §8.1, which is not edited.

## Context

**#289: the record cap.** ADR-030 kept the 1,800-byte policy limit on a serialized approval record and stored a larger record as at most two parts. Records have grown since the Plan 12.2 CP1 measurement. Today a launch binds up to 29 classified variables plus derived values: the resolved provider and its credentials, the model registry, Auto or a test profile, and the accounting, memory-index and memory-store configuration. Approving such a launch fails with `RECORD_TOO_LARGE`.

The Bundle L measurement ran through `resolve_launch_candidate` with fake dependencies and every classified variable set to a synthetic value. The largest successful fixture was 3,935 bytes (one-shot, test profile); durable and one-shot records ranged from 3,872 to 3,935 bytes. Stage C is refused by today's gate for both of its profiles, so it is not a supported configuration. A five-variable local-Gateway launch with memory and accounting configured is about 1,900 bytes, which is already over 1,800 (synthetic fixture). The evidence is in `optimus-handoff\sandbox-review-kit\bundle-l\` (`measure_289_candidate.py` and its output).

**#433 R1: revoke left legacy approvals behind.**
- A legacy (identity v2) durable approval sits at a separate keyring address. Revoke removed it only when an authenticated, migrated v3 record named it in provenance.
- Three sequences therefore left it in place, each with `revoke` reporting success: an unauthenticated v3 entry that was approved again and then revoked; a fresh approve followed by revoke; and revoke alone.
- The next lookup would then promote the legacy record. That needed the legacy record's snapshot to match today's candidate. No genuine legacy record can match, because legacy records predate the model-registry binding, which has been enforced since 2026-10-18. On current builds the defects were therefore a false success message and stale entries that block scoped approvals. A downgrade to an older build could authorize again.

## Decision

- **Cap:** `MAX_APPROVAL_RECORD_BYTES` is 6,400 UTF-8 bytes. A record over it is refused with `RECORD_TOO_LARGE`, which names the bound settings and never their values. 6,400 bytes leaves 63% headroom over the largest successful fixture.
- **Parts:** a record that does not fit one keyring value (2,560 UTF-16-LE bytes) is stored as the fewest even parts, at least two and at most five, under the same authenticated manifest:

  | Record length (characters) | Parts |
  |---|---|
  | 1,281–2,560 | 2 |
  | 2,561–3,840 | 3 |
  | 3,841–5,120 | 4 |
  | 5,121–6,400 | 5 |

  The two-part split is unchanged, so records and scoped receipts written before this change read and verify unchanged. Receipts carry 0 part digests (inline) or 2–5. The manifest fields, the record schema and every HMAC are unchanged. One-shot records use the same publisher.
- **No legacy promotion:** lookup reads only the v3 address. A workspace whose only approval is a legacy one gets `NO_APPROVAL` and is approved again. A record an earlier build already migrated still authorizes, and is still reported and audited as migrated.
- **Revoke:** `optimus-trust revoke` resolves the workspace and deletes, each with a confirming read:
  - the workspace's current legacy address, whatever it holds;
  - the legacy source named in authenticated provenance;
  - then the v3 entry, even when it cannot be authenticated.

  It prints success only when all of them are confirmed absent. Removing the parts those entries named is best-effort: an orphan part authorizes nothing, because it is unreferenced. If the workspace cannot be resolved, it refuses and deletes nothing. A backend read failure is reported as such and is never treated as damage. `REVOCATION_INCOMPLETE` is retired. `inspect` and the scoped presence refusals say that a legacy entry no longer authorizes, and tell the user to revoke it.

## Options considered

The Bundle L design note set out every option with its costs and failure modes, and Codex reviewed it (round 1, posted verbatim on #433).
- **For R1:** (a) revoke deletes the current legacy address; (b) approve deletes it; (c) a tombstone; (d) an operator-run sweep; (e) accept the residual; (f) end promotion. Chosen: (f) plus a narrow (a). Codex recommended the same.
- **For #289:** (a) raise the cap and the part count; (b) a compact encoding; (c) bind a digest in place of the values; (d) keep 1,800. Chosen: (a). (c) was declined because it loses the record as an audit of what was approved, and it would be a second format change.

## Consequences and limits

- **Users:** existing approvals keep working and no one approves again. The exception is a workspace whose only approval is a pre-2026-08-15 legacy one. That approval could not authorize a launch today anyway, and the workspace is now told to approve again.
- **Downgrade:** an older build refuses a record stored in three or more parts, and any record over 1,800 bytes, as `RECORD_CORRUPT`. Its launch fails closed. An older build may also refuse a scoped receipt with more than two part digests, or leave higher-numbered parts behind when it replaces a record. To go back to an older build:
  1. Before switching, use this build to revoke each **durable** approval over 1,800 bytes. Ordinary approvals: `optimus-trust revoke`. Scoped approvals: `optimus-trust scoped-revoke <receipt>`.
  2. An outstanding one-shot approval over 1,800 bytes needs nothing: the older build refuses it and fails closed, and it expires within five minutes.
  3. After switching, approve again under the older build's limit.

  A legacy entry that survived would authorize again on a build from before 2026-10-18; that is why revoke now deletes it.
- **Keyring entries:** a five-part approval uses six keyring entries (five parts and the manifest), each within the Windows per-credential limit. Lock hold time on the fake keyring grew from 0.66 to 0.71 ms per write. Behaviour on the real Windows Credential Manager is not verified: a later live step is proposed in the PR, not run.
- **Revoke's reach:** `optimus-trust revoke` reaches exactly three addresses: this workspace's current durable entry, its current legacy entry, and the legacy source that the current entry names in authenticated provenance, if any. A scoped approval published at the current durable entry is removed too, but its receipt file is left alone. `scoped-revoke <receipt>` instead verifies exact ownership before it deletes. One-shot approvals are not reached (single use, five-minute lifetime). Legacy addresses are deleted first, so a failure while deleting them leaves the current entry in place. Any failure is reported, and nothing is then claimed about what remains: revoke again.
- **Key repair:** an HMAC key entry that cannot be decoded makes every command refuse with `HMAC_KEY_INVALID`, and the refusal says to run `optimus-trust rotate-key`, then approve again. `rotate-key` is the only command that opens the store without decoding the stored key, and only to replace it. Like a normal rotation it does nothing with the old value except overwrite it, under the service lock, now with a read-back. It reads the entry first, so a backend read failure is reported as such and nothing is rotated. Rotation invalidates every approval; a key that does not decode verified nothing anyway. An empty key entry is existing behaviour and unchanged: it reads as absent and a new key is created. That fails closed, because nothing signed under the lost key verifies against the new one. A legacy record at an address the workspace no longer resolves to stays in the keyring; lookup no longer reads legacy addresses, so it is inert.
- **Retired:** ADR-030's "Kept: the 1,800-byte UTF-8 policy limit", its two-part maximum, and its R1 residual statement are superseded. ADR-030's other decisions stand, including locking, typed failures and publication last.

## Decider and provenance

- Mechanism: proposed by Claude in the Bundle L design note; recommended by Codex (CLI review round 1, gpt-6.2-sol high, session `01a223e6-b23c-7fc3-adaf-2c85bcbca30c`, verdict "agree with changes").
- Rulings: relayed by the orchestrator session on 2026-11-29 under the operator's standing rule ("Codex-approved means operator-approved; confirmed, go ahead", 2026-10-03, reaffirmed 2026-10-28). The operator was informed in the orchestrator chat on 2026-11-29.
- Operator acceptance of this record: pending; it is recorded before merge.
