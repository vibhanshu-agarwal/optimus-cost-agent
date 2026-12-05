# ADR-057: ACP invalid parameters use their JSON-RPC error code

**Status.** Accepted by the operator for the offline #765 and Plan 11.7 v7 work. Product behavior
takes effect on authorized delivery.

**Decider.** Operator, 2026-12-05.

## Context and provenance

Optimus used JSON-RPC `INVALID_REQUEST` (`-32600`) for both malformed request envelopes and rejected
method parameters. In the retained upstream acpx v0.23.0 conformance run, `session/prompt` with a
numeric `sessionId` failed because Optimus returned `-32600`. The Plan 11.7 v6 collector also traced
the old first-prompt replies and pinned an exact synthetic descriptor for the old empty-prompt code.
Changing the product requires a matching successor for the collector. [Issue #765](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/765), [Plan 11.7 v6](../superpowers/plans/archive/2026-07-29-plan-11-7-p11-feat-zed-resume-implementation_v6.md).

On 2026-12-05 the operator selected “Adopt v7 and implement” in the Codex chat under question
`call_56ed2f7da8bf4e3ca666d8ed23f86d63`. The decision adopts Plan 11.7 v7 at SHA-256
`260d66ad9780861efbbeb3f936ccec6629fcc1e858e1beeceb8bedf2fc7c1c88` and authorizes offline
tasks V7.1–V7.3. Codex proposed the classification and evidence mechanism. Claude reviewed the
exact revised draft with Opus 5.5 High. [Operator decision](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/765#issuecomment-7430844139), [Plan review](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/765#issuecomment-7430811543), [Adopted Plan 11.7 v7](../superpowers/plans/2026-07-29-plan-11-7-p11-feat-zed-resume-implementation_v7.md).

## Decision

- The existing malformed-envelope checks in the framed dispatcher and duplex adapter return
  `INVALID_REQUEST` (`-32600`).
- Existing validation of method arguments returns `INVALID_PARAMS` (`-32602`) in the cases
  enumerated in the plan. A typed `ClientMcpConfigError` reports rejection of the submitted
  `mcpServers` entry, including the entry's scanner, environment-name and controlled-PATH checks.
  The established cleanup and message handling continue.
- Error selection based on session availability, contention, missing dispatcher dependencies,
  tool policy and runtime faults follows the existing contracts. The shared domain-policy catch
  covers both client-supplied domains and Gateway-returned URLs. It retains its existing mapping
  because that catch cannot attribute the value to the client. [ADR-047](ADR-047-acp-error-selection-at-request-boundaries.md).
- The current Plan 11.7 gate uses a v7 scenario, descriptor fixture, empty approved-run registry and
  invocation schema. `r_invalid_params` replaces `r_invalid_request` in the seven-arm order. Its
  body is `{"code":-32602,"message":"empty prompt"}`. Malformed method parameters and malformed
  envelopes still have separate negative controls. The census checks the two numeric codes against
  the source it gates. Prior trust inputs retain their reviewed bytes and identities.

## Alternatives and boundaries

Keeping the old parameter code would leave the acpx case unresolved. Updating only the product
would fail the source census. Editing the v6 trust inputs in place or accepting either wire code
would break historical verification or weaken exact reply checks. The operator adopted the
combined v7 product and evidence change.

The offline grant preserves the live Zed and upstream acpx profile gates. Issue #240 owns the
current-Zed gate and durable-session implementation. Issue #767 owns approved-slot qualification
and inclusion of the upstream conformance profile. Publication, merge, live E3 and later acceptance
retain their existing authority requirements. [Issue #240](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/240), [Issue #767](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/767).
