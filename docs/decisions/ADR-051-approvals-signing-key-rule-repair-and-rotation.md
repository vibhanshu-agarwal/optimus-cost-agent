# ADR-051: The approvals signing key has one validity rule, rotate-key repairs it, and a rotation takes effect at the next locked operation

Status: Accepted on 2026-11-30 by the operator ("Yes, merge and accept", relayed verbatim by the orchestrator session). Drafted by Claude for [#712](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/712), [#713](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/713) and [#714](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/714) (Bundle M). [ADR-030](ADR-030-approval-records-in-bounded-keyring-parts.md) and [ADR-048](ADR-048-approval-capacity-and-legacy-retirement.md) are not changed and stay frozen.

## Context

The approvals keyring service (`optimus-cost-agent-approvals`) holds one entry, `hmac_integrity_key`. It is the root key for these:
- approval records, grants and scoped receipts;
- Gateway child manifests and Gateway identity proofs;
- client-MCP trust records and their IPC key;
- the memory cursor keys.

Before this record:
- **Three decoders with three rules.** The ordinary store, the existing-only (scoped) store and the Gateway each decoded the key their own way. A value that was not Base64 crashed every ordinary `optimus-trust` command, `rotate-key` included, with an untyped traceback. A wrong-length value, or a `bytes` value, was accepted as the key. A falsy wrong-type value (`0`, `[]`) was silently replaced with a new key. No command could repair a damaged entry.
- **A cached key survived rotation.** A store read the key once, when it was built. A process that built its store before a `rotate-key` went on verifying old records. Inside short commands this was only a race. In a running agent, though, client-MCP trust records approved before the rotation stayed trusted for every later session.
- **Two evidence tools broke the lock.** They opened the service under a workspace lock instead of the per-user one, and they could create the key on a read-only path.

Every writer since the store was added (`0917de4`) has stored the key as `base64.urlsafe_b64encode(32 random bytes)`. No earlier writer exists. An entry that breaks the rule can therefore come only from damage or from another program.

## Decision

- **One validity rule.** A valid key entry is a `str` equal to the URL-safe Base64 encoding of 32 bytes. It is checked in one function: decode, require 32 bytes, re-encode, and require the result to equal the stored text, `optimus_security.launch_manifest.decode_approval_key`, and every reader calls it.
- **Absent and empty.**
  - Ordinary stores create a key for an absent or empty entry (first run, unchanged), and for nothing else. The creation is not confirmed by a read-back: two existing test fixtures model a keyring that accepts writes and keeps nothing, and first-run behaviour is left exactly as it was.
  - Existing-only readers never create one: absent gives `HMAC_KEY_MISSING`, empty gives `HMAC_KEY_INVALID`.
  - The Gateway reports absent or empty as `MANIFEST_KEY_UNAVAILABLE`.
- **Any other value** is refused with a typed, value-free `HMAC_KEY_INVALID`, or `MANIFEST_KEY_INVALID` at the Gateway. The refusal names the repair: run `optimus-trust rotate-key`, then approve again. It never shows the entry's contents, type or length.
- **`rotate-key` is the only command that may replace a key it cannot decode.**
  - It reads the entry under the service lock, so a backend read failure (`APPROVAL_STORE_READ_FAILED`) stops it before any write.
  - It never decodes the old value. It writes the new key and confirms it by a read-back.
  - A read-back that does not match, or that fails, is reported as an unconfirmed write. Normal rotation and repair share this one path, and the store adopts the new key inside the lock.
- **Freshness.** No locked operation of a store whose key came from the keyring verifies or signs with any key other than the one read from the keyring under that same lock.
  - An ordinary store adopts the key it reads, so records signed by the old key fail verification as `INTEGRITY_FAILURE`.
  - An existing-only store refuses a changed key with `HMAC_KEY_CHANGED`, because a scoped flow spans several commands and must not switch keys mid-flow.
  - Publication verifies too: an approval, one-shot, diagnostic grant or scoped publication whose signature does not verify with the key read under the publication lock is refused with `HMAC_KEY_CHANGED` and nothing is written; a scoped receipt is signed inside that lock.
  - A failed or unusable reread fails closed with its typed code (`APPROVAL_STORE_READ_FAILED`, `HMAC_KEY_MISSING`, `HMAC_KEY_INVALID`). It never falls back to the cached key.
  - Stores given an explicit key (tests, the ephemeral client-MCP key) are exempt, by their recorded source.
  - Client-MCP trust lookups, including suspended-session renewal, run under the approvals lock with the key read there.
  - The guarantee holds for the duration of each locked operation.
- **Tools.** Evidence tools open the service on the per-user approval runtime root, and they never create the key on a read path.

## Options considered

- **For the validity rule:** (a) keep each decoder and add cases; (b) one lenient decoder; (c) one canonical round trip. Chosen: (c). Bundle L's attempt at (a) drew three review holds as its cases grew. (b) accepts values that no Optimus writer produces.
- **For empty entries:** create a key for absent only, so an empty entry needs `rotate-key`; or create for absent and empty. Chosen: absent and empty. It keeps first-run behaviour. It also gains nothing in security: the outcome either way is a new key and the old approvals refused.
- **For rotation:** (a) reread under the lock in every locked operation; (b) store a key generation beside the records; (c) accept the stale key and document it. Chosen: (a). (b) costs the same keyring read and adds an entry and a format. (c) leaves client-MCP trust valid in a running agent.

## Consequences and limits

- **Cost:** one extra keyring read per locked operation. That is one or two more per launch, one more per `optimus-trust` command, and one per client-MCP durable lookup.
- **Upgrade:** an install whose entry breaks the rule now gets a typed refusal instead of a crash or silent acceptance. Its path is one `optimus-trust rotate-key`, after which every approval is approved again. Optimus never wrote such an entry, so only damage or a write by another program can cause one. Silent replacement of a wrong-type value ends.
- **Restart residuals:** some processes use the key only to sign or to prove identity, and they keep the old key until they restart. A running Gateway's identity proofs: a new agent refuses to reuse it. Gateway manifests signed by a running agent: a new or restarted Gateway refuses them. The agent's client-MCP IPC key: `optimus-trust mcp review` cannot reach a running agent until it restarts. Memory cursors in a running Gateway keep working until it restarts. `rotate-key` names all four and says: restart running Optimus agents and Gateways.
- **Seen in Zed after a rotation:** a running session goes on, and its active client-MCP leases keep their effect ceiling until they end. A new session with a client-MCP server approved before the rotation is refused ("invalid request"): review the server again (`optimus-trust mcp review`, after restarting the agent). A new launch refuses the old durable approval: approve again.
- **Accepted limit: a short stall of `session/new`.** The client-MCP trust lookup runs on the ACP event loop under the approvals lock. If another process holds the lock, `session/new` waits up to the lock's 2-second wait, then refuses with `LOCK_CONTENTION`. The lock is held for milliseconds, so contention is rare and a short stall is safe. Two attempts to move the lookup off the loop drew Codex findings: the cleanup lane lost cancellation, and the shared executor delayed close work. Moving it is [#730](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/730).
- **Not verified:** the real Windows Credential Manager. Its marker-gated live check was lifted out of this change with Codex's open findings, and it runs only once those findings are closed, under the operator's throwaway-only approval ([#731](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/731)).

## Decider and provenance

- Rulings: the orchestrator session on 2026-11-29 ruled #712's design (option b) and, after Codex's design-note review (round 1, gpt-6.2-sol high, session `01a22784-4be3-7391-98d9-81e77f34e7a4`, "agree with changes"), the freshness invariant and this record, under the operator's standing rule ("Codex-approved means operator-approved").
- Operator acceptance: given on 2026-11-30, "Yes, merge and accept", in answer to the orchestrator's question "Merge #743 and accept ADR-051?" (relayed verbatim by the orchestrator session).
