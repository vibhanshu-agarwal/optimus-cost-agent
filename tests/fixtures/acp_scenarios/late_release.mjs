// Plan 12.17 Task 6 (A2 by a real wait): when a step's permission may be answered, from Optimus's own debug-trace rows.
// The release is "afterSeconds" past the signed deadline of the turn's one dependency run, and only while the stored plan and
// its evidence are still valid, with a margin. Pure, so tests/unit/tools/test_acp_late_release.py checks it without acpx.
export const MARGIN_MS = 5000;

export function lateWindow(rows, startedMs, afterSeconds) {
  const turn = rows.filter((row) => (row.timestamp ?? 0) >= startedMs);
  const runs = new Set(turn.filter((row) => row.message === "dependency.dispatch").map((row) => row.data?.run_id).filter(Boolean));
  const opened = turn.filter((row) => row.message === "dependency.run_opened" && runs.has(row.data?.run_id));
  const bound = turn.filter((row) => row.message === "dependency.plan_bound");
  if (runs.size !== 1 || opened.length !== 1 || bound.length !== 1) {
    return { error: `UNRUN: expected one dispatched run, its opening and one bound plan; found ${runs.size}, ${opened.length}, ${bound.length}` };
  }
  const { plan_expires_at_ms: planExpiry, evidence_valid_until: evidenceUntil } = bound[0].data;
  const evidenceMs = evidenceUntil === null ? Infinity : Date.parse(evidenceUntil);
  const facts = {
    run_id: [...runs][0],
    deadline_ms: opened[0].data.deadline_ms,
    plan_expires_at_ms: planExpiry,
    evidence_valid_until: evidenceUntil,
  };
  facts.release_ms = facts.deadline_ms + afterSeconds * 1000;
  if (!Number.isFinite(facts.deadline_ms) || Number.isNaN(evidenceMs) || !(facts.release_ms < Math.min(planExpiry, evidenceMs) - MARGIN_MS)) {
    return { ...facts, error: "UNRUN: no window" };
  }
  return facts;
}
