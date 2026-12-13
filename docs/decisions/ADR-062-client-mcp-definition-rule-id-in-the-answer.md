# ADR-062: A refused client MCP server definition may name its rule in the answer

**Status.** Accepted-with-open-items. The operator accepted the requirement on 2026-12-13. Open item 1, below, is the
shared source for the quotation.

**Date.** 2026-12-13.

**Decider.** Operator. The decision wording was drafted by an agent (Claude) and accepted by the operator.

**Changes.** One answer that [ADR-057](ADR-057-acp-invalid-parameters.md) took from Plan 11.7 v7. ADR-057 and the plan stay
unchanged and in force for everything else.

## Context and provenance

`session/new` refuses an MCP server definition it cannot use, for example one with a malformed address. The refusal inside
Optimus, `ClientMcpConfigError`, carries a fixed rule ID such as `client_mcp.invalid_url`. The client saw only code -32602
and "invalid request", so the person could not tell what to correct.
[Issue #881](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/881), item 3.

Two accepted texts bear on adding the rule ID:

- ADR-057: "A typed `ClientMcpConfigError` reports rejection of the submitted `mcpServers` entry, including the entry's
  scanner, environment-name and controlled-PATH checks. The established cleanup and message handling continue." It does not
  mention error data.
- [Plan 11.7 v7](../superpowers/plans/2026-07-29-plan-11-7-p11-feat-zed-resume-implementation_v7.md), "Proposed wire
  contract", which ADR-057 adopts. Its row "Duplex method input validation" covers "`session/new` invalid cwd or
  `mcpServers` shape/value" and says: "Keep existing safe messages and no error `data`."

Claude and Codex both read the second text as the delivered wire baseline, so a change needs a recorded decision.
[Codex's reading](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/881#issuecomment-7674873996).

On 2026-12-13, in the Claude Code session that orchestrated this work (`local_753870ac-90ff-4fa0-9d0a-35801c0c5068`), the
operator was asked: "Accept the narrow decision so the thread drafts ADR-062 for item 3?" The operator answered:

> "Yes, draft ADR-062"

The wording put to the operator is the first paragraph of the decision. The question, the answer and that wording reached
the drafting session in a message from the orchestrating session; the drafting agent did not read the original chat.

## Decision

For a typed `ClientMcpConfigError` at `session/new`, the answer may carry the fixed rule ID as `data.reason`. Code -32602
and the message "invalid request" stay. Every other no-data answer stays.

The following reading is the agent's, not the operator's words:

- "Fixed" means that the answer shows only a rule ID from a list written in the source. Any other text is not shown, and
  the answer then has no data, as before. So a name, an address, a command, a path or a credential from the definition
  cannot reach `data.reason`.
- "Every other no-data answer" includes a `mcpServers` value that is not a list, an invalid `cwd`, and malformed prompt and
  setter parameters.

## Options considered

| Option | For | Against |
|---|---|---|
| Keep the answer without data, and log the rule ID only | No wire change and no new record. Clients that compare the whole error are untouched. | The person still sees only "invalid request" and must find the log. |
| **Rule ID as `data.reason`** (chosen) | Names the cause. `data.reason` is where the other refusals put theirs. Code and message are unchanged. | A client that compares the whole error sees a new field. Whether current Zed shows `data.reason` is not verified (#253). |
| Change the message as well | Visible in clients that show only the message. | Changes a message that ADR-057 and its tests keep. Needs reviewed text for every rule, and each text can claim more than the code knows. |

The middle option was recommended because it names the cause and keeps the code and the message. It does change the no-data
reply that ADR-057 adopted from the plan. A further record can extend it if Zed turns out to hide `data.reason`.

## Consequences

- The rule ID becomes visible to clients, so renaming one is a wire change. A new rule must be added to the list to be shown.
- With several servers in one request, the answer does not say which one was refused.
- The Plan 11.7 v7 census and descriptors are unaffected: they cover `session/prompt`, not `session/new`.

## Open items

1. **Shared source.** The operator's answer is quoted from the orchestrating session's message and
   [recorded on issue #881](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/881#issuecomment-7675125417).
   A session export, checked against the original question and answer, is owed. Owner: the operator for the export and #881 for the check.

## Authority and boundaries

This record accepts a requirement. It does not approve the implementation, a commit, a pull request or a merge. It does
not authorize a live or paid run.
