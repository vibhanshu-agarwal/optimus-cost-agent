# ADR-063 — Diagnostic host after an early local Gateway exit

**Status.** The operator accepted the behavior on 2026-12-22. This draft records the accepted requirement and the
agent's implementation interpretation. Technical review and delivery are tracked in [#726](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/726).

**Decider.** Operator.

## Context

An ordinary auto-start launch could continue into the normal ACP host after its local Gateway child exited before
readiness. The child log retained the startup evidence, while the normal Agent Panel gave no startup explanation.
[ADR-036](ADR-036-local-gateway-attach-identity.md) already defines a diagnostic-only ACP host for refused Gateway attachment.

## Operator decision

The coordination chat offered Option A, “Diagnostic-only mode (recommended)”:

> Keep the Agent panel accessible, explain the failure and recovery steps, and prevent model or tool execution until restarted.

On 2026-12-22 UTC the operator answered:

> Approved. Please go ahead with Option A for #726 and follow the same Claude review, green-CI merge and cleanup process. Keep the tracker current.

[Shared record of the approval](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/726#issuecomment-7959506199).

## Implementation interpretation

When an ordinary auto-start launch's own Gateway child exits before readiness and no compatible listener is available,
use ADR-036's diagnostic-only ACP host. The fixed refusal is `GATEWAY_CHILD_EXITED_EARLY`. Each prompt shows the reason
and recovery steps, then ends with `end_turn`. The operator checks the workspace's `.optimus/local-gateway.log`, corrects
the startup error, and restarts the agent. The response contains no child output or supplied values. Strict configuration
checks print the reason and exit 2 before the model probe.

The existing identity check still governs concurrent listeners. A compatible listener may be reused. An incompatible
listener keeps its specific refusal, as does a known accounting failure. Test-profile launches still require their own
profiled child. The decision does not change recovery from a listener failure during an already running session.

## Alternatives and consequences

| Approach | Trade-off |
| --- | --- |
| Diagnostic-only host | The panel remains accessible without opening the normal execution paths. Recovery requires a restart. |
| Continue with the normal host | Preserves the old startup outcome and can leave the operator to discover the startup failure later. |
| Exit the ACP process immediately | Prevents execution and leaves the operator dependent on terminal or editor logs for the explanation. |

The stable refusal and recovery steps use the existing ACP diagnostic path. Issue #726 carries the implementation
evidence and delivery state. Review, commit, publication, merge and cleanup follow their respective gates.
