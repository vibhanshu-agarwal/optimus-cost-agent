# ADR-058: Plan/Chat WEB permission matrix follows the mode guard

**Status.** Accepted for the #841 documentation correction; Codex and Claude content review complete, and Claude's review is posted on #841. Local commit, push and draft PR are authorized.

**Date.** 2026-12-07.

**Decider.** Operator.

## Context and provenance

LLD v2.50 p. 18 says policy-gated web search/extract is permitted in Plan/Chat and Agent, subject to `ToolInvocationPolicy` and provenance. At main `b0405abfa98ea42cec6d6fa758596f985cc32213`, `src/optimus/guardrails/permissions.py::_mode_decision` denies `ToolSurface.WEB` in Plan and Chat with `mode.plan_chat.no_side_effects` before the approved-web allow rule. Plan 12.17 (#836), which is in progress, records this divergence in Task 1 and keeps the current WEB restriction. Separately, it proposes a new `PUBLIC_METADATA` permission for dependency metadata: allow it in Chat and Agent and deny it in Plan. That proposed surface is separate from and outside this WEB decision.

HLD v2.27 §7 describes Plan/Chat as advisory-only. Its read-only web-evidence row does not specify that WEB is allowed in those modes. This record leaves the HLD unchanged.

On 2026-12-07, in Codex chat `01a24cc1-fead-7b01-a018-38f720db9913`, the operator selected:

> “Keep the runtime guard and correct the LLD”

The operator's selection resolves the alternatives recorded in [#841](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/841). Codex authored this draft from that selection. Codex review is complete. Claude Opus 5.5 High CLI review is complete (session `c3036e07-fb51-4001-aa7b-ec4ac6def75f`); its accepted decision and wording clarifications are posted in [the #841 review comment](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/841#issuecomment-7487516921). The operator separately authorized local commit, push and a draft PR.

## Decision

- Keep the current mode guard: WEB remains denied in Plan and Chat.
- Correct the LLD matrix so policy-gated web search/extract is `No` for Plan/Chat and `Yes` for Agent. Agent continues to require its current artifact, approval and tool-specific controls; `ToolInvocationPolicy` and provenance remain applicable.
- Keep HLD v2.27 unchanged. Keep Plan 12.17's proposed `PUBLIC_METADATA` surface outside this WEB decision; the plan proposes allowance in Chat and Agent and denial in Plan; this ADR does not decide that surface.
- Keep #733's pending LLD §11A Test Strategy pointer correction outside #841.

## Alternatives and trade-offs

Widening the guard to permit WEB in Chat would change runtime and security behavior, and was not selected. Keeping the LLD's `Yes` entry would leave the design matrix inconsistent with the mode guard. Correcting the LLD makes the design reflect the current enforcement while preserving the existing mode boundary.

## Authority and boundaries

The operator's selection authorizes the #841 LLD documentation correction. It does not authorize a runtime-policy change, an HLD revision, an edit to #733's other LLD scope, external issue updates, publication, push, PR creation or merge. The source document and this decision record have completed the Codex and Claude content review prescribed by AGENTS.md. The review is posted in [the #841 issue comment](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/841#issuecomment-7487516921). The operator separately authorized local commit, push and a draft PR; this record does not authorize merge.
