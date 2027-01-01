# ADR-072: One-shot launch handles in the evidence runners

**Status.** Operator accepted the boundary on 2026-12-31. This repository record takes effect on operator-approved merge.

**Decider.** The operator.

## Context and evidence

The Plan 9.96 trust design uses an internal argument to give the serving agent a one-shot launch approval or a session-bound diagnostic grant. The pinned acpx CLI reads its agent arguments from workspace or user configuration. [#748](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/748) kept one-shot handles out of that path by refusing the affected invocations. [#772](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/772) restores those invocations with a process-only handoff.

The native Windows and Ubuntu feasibility runs used the pinned acpx 0.23.0 runtime and an inert receiver on commit df609984. The receiver observed the handle in its own arguments and its child observed an environment without the handle. Invalid workspace and user configuration had no effect. A forced disconnect reached a second spawn attempt. A lifecycle guard stopped it. The runtime returned a failed terminal status in that case. The red regression run also showed that the redaction parent would attempt to consume a one-shot handle and that Plan 9.96 treated resolved settings as inherited. [Feasibility checkpoint](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/772#issuecomment-8255665119)

## Operator decision

The [shared ruling](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/772#issuecomment-8256056502) records the approved proposal:

> The current Plan 9.96 runner rejects even clean launches because default settings appear in its display list. May we reject inherited classified settings while accepting approved defaults, retain the redaction parent’s durable approval, and use pinned acpx/runtime with a private stdin pipe for one launch? The operator’s runner and intended agent argv may contain the handle. The adapter, files, reports and unrelated processes must keep it out of their command lines and storage.

The operator replied:

> Approved. Record the proposed security boundary in an ADR and open the separate verification issue. Please proceed with #772, followed by #767 and #878, with the usual reviews, CI, merge and cleanup process.

## Options and trade-offs

| Option | Trade-off and disposition |
|---|---|
| Workspace or private client configuration | The pinned CLI loads both workspace and user configuration. A handle written to disk acquires a persistence and sharing surface. |
| Inherited environment | Adds propagation and clearing requirements for launchers, probes, terminals and descendants. |
| Private stdin pipe and pinned runtime | Gives the trusted client a bounded in-memory handoff and lets it launch one explicit agent at the real workspace path. Selected. |

## Mechanism and authority

- The collector and redaction gate pass `--launch-approval-id` only on the one-shot route. The redaction parent authorizes the current durable approval first. The intended agent consumes the one-shot approval using the existing Plan 9.96 gate.
- The elevated driven Plan 9.96 capture requires its durable parent authorization. It passes the grant to the intended agent, which consumes it against the supplied launch-session ID. The capture checks its existing run-scoped elevated logging and external session evidence before promotion. The parent rejects inherited classified settings and accepts resolved display rows from the approved candidate.
- The runner starts the project-pinned client with a private pipe holding only the bounded handle. The client loads the pinned runtime through its explicit path, builds the agent registry in memory, and owns a fresh session and a single turn. An attempted retry or a different executable, argument vector or workspace fails closed. A failed or cancelled turn fails capture. Ordinary durable sessions use the CLI path.
- The operator’s runner and the intended agent entry point carry the handle in their arguments. On Windows the installed console launcher and the interpreter it starts form that entry point. The private pipe keeps the handle out of client arguments and child environments. The collector refuses debug evidence containing the handle before it copies the artifact. The redaction gate and Plan 9.96 streams mask the supplied handle before writing capture files. A timeout, nonzero adapter exit, or interruption stops the one-shot process tree. The boundary assumes a trusted operator checkout, pinned installation and intended agent binary. It is a process handoff within the existing operator account.
- Exact command construction, pipe framing, path validation and terminal checks are implementation choices. The [#973](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/973) verification owns the separate one-shot monotonic-limit question. The [#772](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/772) review owns delivery. Validation for this change uses synthetic handles and an inert receiver.
