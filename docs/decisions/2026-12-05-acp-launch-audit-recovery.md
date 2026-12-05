# ACP launch-audit append and recovery

The operator selected option A for [#849](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/849) on 2026-12-05.

> Implement A: undo only this writer’s proven partial record under lock

The quote comes from the operator's selection in Codex turn `call_d0dfff32130d42d3b94922553cca9ce7`. The [shared issue record](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/849#issuecomment-7442227405) records the rollout and recovery authority. Codex proposed the mechanism and Claude Opus 5.5 High independently reviewed the [exact contract](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/849#issuecomment-7440847379). [Technical review](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/849#issuecomment-7440872643)

## Decision

The authorized workspace already has an initialized `.optimus` directory. The startup audit appends one complete UTF-8 event with its terminating LF before startup. Both ACP launch entry points share the same per-audit sidecar lock. One record is the unit of serialization. The lock covers open, tail verification, byte-counted append, and close. Its two-second contention limit is an engineering choice aligned with the approval-store lock. New files use owner-only POSIX permissions and inherit the authorized workspace ACL on Windows. Existing LF and CRLF records remain readable.

A failed append still stops startup with `AUDIT_APPEND_FAILED`. On a surfaced write error or zero progress, the lock holder may truncate back to its captured starting EOF only after confirming on the same descriptor that the suffix is exactly its own incomplete record prefix. Complete rows are immutable. If the read-back proof or rollback fails, preserve the remaining bytes. Signal-handler aborts propagate and process death releases the OS lock. If a complete LF-terminated row remains after a close failure or death, it records the decision made before startup.

A later writer refuses an incomplete tail with `AUDIT_TAIL_INCOMPLETE`. An otherwise valid JSON object missing the LF is incomplete. Strict evidence readers require complete records and audit offsets on record boundaries. An authorization record alone does not establish startup.

A loop using only append mode could interleave separate writes. Keeping every byte of every failed partial write was considered and would require offline recovery after each torn write. Option A preserves earlier complete rows and allows a later launch to proceed after verified rollback. Store migration and automatic rotation would expand the reader and evidence contract. These findings apply to cooperating updated writers on one stable local filesystem and OS lock domain. Quiesce old writers before using the same workspace. Mixed native Windows and WSL writers on one physical workspace, network filesystems, concurrent replacement, and power-loss durability are outside this decision.

## Operator-authorized offline recovery

Use this procedure only for the affected workspace and only after the operator authorizes it.

1. Quiesce all writers and readers for the workspace and invalidate saved capture offsets. Confirm the protected existing `.optimus` directory and the audit path.
2. Acquire the same persistent sidecar as the writer with `FileLock(runtime_root / "launch-audit.ndjson.lock", create_parent=False, opener=_open_private_append)` and `acquire(wait=2.0)`. Use `optimus_file_lock.FileLock` and the private opener from `optimus.acp.launch_audit`. While holding the lock, move the entire `launch-audit.ndjson` file within the protected directory to a unique name such as `launch-audit.ndjson.incomplete-<UTC>`. Use `Path.rename` on Windows or `mv --no-clobber --` on Linux and verify the original path is now absent and the saved file matches the original bytes and permissions. If the move is refused or skipped, stop and preserve the original.
3. Release the lock in a `finally` block and retain the moved file under the local evidence policy. On the next otherwise authorized launch, let the normal writer create the fresh active audit file. Acquire fresh reader offsets for later evidence.

The authorization for this implementation does not authorize a move of a real audit file, a live E3 run, or a merge. [Evidence and Local Artifact Policy](../governance/evidence-and-local-artifact-policy.md)
