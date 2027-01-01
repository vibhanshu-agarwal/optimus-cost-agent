# Optimus Cost Agent

Local-first Python ACP (Agent Client Protocol) server for building **cost-aware AI agents**. All model and provider access routes through the **local Optimus Gateway** so the agent process resolves zero upstream provider credentials; only the Gateway URL and agent-facing API key are local inputs, while provider credentials stay isolated in the Gateway process.

**Status:** Early initialization (Phase 1). Design docs and project standards are in place; application code is under active development.

**Live work status:** the [hosted table of the repository's GitHub issues](https://vibhanshu-agarwal.github.io/optimus-cost-agent/work-status.html) (no checkout needed). GitHub Issues are the work register and stay authoritative; the page is their live view.

## Conversation floor and turn effects

- Each ACP session keeps its full canonical conversation: up to 1 MiB of storage with the Context
  Engine attached (every ordinary session, below), or up to the 512 KiB floor without it. The first
  time a prompt or a reply takes it past 80%, the agent says once that the thread should move to a new
  one. A full conversation is refused with a readable message, and the turn ends normally.
- A live `usage_update` meter follows every committed turn. It carries the session cost only while
  that cost is fully known.
- Each agent message block ends with a paragraph break, and the model sees past turns in turn order.
- Approved Agent turns record the real effect of their file writes and tests. A cancel during
  approved execution stops any operation that has not started; one already running is not
  interrupted.

The floor's details and limits are in the
[Plan 12.2 Package A delivery record](docs/superpowers/reviews/2026-10-02-plan-12-2-package-a-delivery.md).

## Context compaction

Ordinary Optimus ACP sessions use compaction by default. Older complete turns become an inert summary while
recent turns and protected outcome/approval facts remain exact. The canonical conversation remains intact.
The current default model is `anthropic/claude-haiku-5.5` for both answers and summaries; default selection
prefers an eligible medium model, then an eligible easy model, without changing model tiers.

The supported transport is the default newline-delimited JSON path. Remove `--framed` from the agent
configuration; it now refuses before startup because that transport cannot bind the trusted model registry.
No test profile or Stage C flag is needed for ordinary use. After upgrading, follow
[After upgrading](#after-upgrading) once.

A Gateway from an older installation or another registry can refuse the request before provider dispatch.
Reapprove the intended workspace configuration and restart the matching Gateway; do not bypass binding. A
refused request can cost zero while earlier work in the turn still carries charges.

The shared Haiku route can stop after an unverifiable or refused experimental reply. That stops both later
answers and summaries for the Gateway launch. Inspect the failure before deliberately restarting; there is no
automatic retry-to-green. Existing incurred costs and unknown-cost warnings remain visible. The workspace's
`.optimus/local-gateway.log` has one `model_request` line per model call. Each line records the refusal code
and detail, and for every attempt its Gateway and provider request IDs, any router pipeline stages, and its
failure cause (for example the transport error's class and errno, or why a reply could not be read). It also
records any Stage C ledger write failure, and an unenforced Gateway logs one `model_attempt` line per failed
retry attempt, all sharing the request's Gateway ID. It never records the prompt, the reply, the upstream
error text or a caller's free text: IDs and provider metadata that are not of a recognized form are logged as
`unrecognized`. The workspace's `.optimus/telemetry.jsonl` always gets one `error` event per model call with a
failed attempt (including one that later recovered) or a recorded reason, and per refused prompt and context
fault, with the same bounded facts. With `--debug-trace`, the host trace also records
each attempt's IDs, stages and cause, context-fault subtypes and refusal reasons.

The shipped Haiku admission policy uses an explicitly accepted empirical estimate with `verified: false`; it
is not a universal token-bound proof. Provider metadata identifies the family, not an exact variant/region.
Full-request/output checks and disabled provider fallback remain. Spending is alerts-only; there is no
enforced dollar ceiling. Summary quality evidence applies only to its recorded assessment/fixture scope. The
controlling contract is the [Plan 12.2 ordinary compaction shipping contract](docs/superpowers/specs/2026-10-18-plan-12-2-ordinary-compaction-shipping-contract.md).

## Features (Phase 1)

- **Gateway-only credential runtime** — only `OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY` are required locally; no upstream provider credential is resolved in the agent process
- **Gateway-native usage and cost** — parse billing from gateway responses, not post-hoc estimates
- **Agent and Chat modes** — selectable per session from the ACP client: Agent (the default) plans workspace changes and applies them only after approval; Chat answers read-only questions from workspace context without changing files
- **Structured telemetry** — JSON Lines logging tied by `session_id` / `run_id`
- **Spec-driven development** — HLD, LLD, and Test Strategy in `docs/` are authoritative

### Phase 1 Transport Foundation

The initial runtime foundation implements ACP-style `Content-Length` framing,
JSON-RPC response helpers, duplicate request ID rejection, and a minimal
`optimus.ping` dispatch path. This is the first transport foundation slice for
the authoritative Phase 1 Test Strategy; later hardening adds the continuous
stdio loop, 50-burst fragmented-header simulation, and full release-gate
transport coverage.

### Phase 1 Mode Boundary Foundation

The runtime governance foundation implements execution modes, generation-scope
classification, lifecycle transition validation, AwaitingApproval handling, and
the `assert_mutation_allowed()` primitive. Mutation wrappers for file writes,
shell execution, and shadow patch application call the primitive before any
side effect, and ACP callers receive JSON-RPC code `-32910` when the boundary is
violated.

### Phase 1 Gateway Configuration Foundation

The gateway configuration foundation keeps zero upstream provider credentials in
the agent process: `OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY` are the only local
inputs. `OptimusGatewaySettings`
masks the Optimus API key in safe dumps and representations, rejects local
provider keys, and accepts strict loopback Gateway URLs only. The gateway client
posts model requests to `/v1/responses` using the Responses API `input` shape and
parses the GatewayUsage envelope before returning generated text.

**Rejected POST routes are bounded (P11-FU-6).** For POSTs to unknown routes and to tool routes
without configured dependencies, the Gateway consumes a correctly framed request body of at most
64 KiB within a 2-second total deadline before returning the existing `404 {"error":"not found"}`,
and writes that response under a separate 2-second budget. A complete, validly framed body within
that limit and deadline still receives the real 404. For malformed framing (conflicting or
duplicate `Content-Length`, non-decimal values), `Transfer-Encoding`, any `Expect` header,
oversized declarations, incomplete bodies and body timeouts the server selects `400`/`501`/`417`/
`413`/`400`/`408`, makes one bounded best-effort attempt to write that JSON error, and closes the
connection; receipt of the error body is not guaranteed for an undrained or disconnected peer.
These limits apply only to that rejection path; recognized routes are unchanged and are not
hardened by this change.

### Phase 1 Tool Policy and Evidence Foundation

Tool calls are authorized by `ToolInvocationPolicy` before execution and are
recorded through `ToolRegistry.authorize_and_record_call()` so per-run caps are
enforced atomically. Web search and extract have local defense-in-depth checks
and remote gateway policy enforcement: the local runtime intersects requested
domains with the configured evidence allowlist, validates returned URLs before
they become provenance, sends only authenticated Optimus Gateway requests, keeps
URL provenance per run, and records `GatewayUsage` fields into
`EvidenceLedgerEntry` objects without estimating cost locally. Extracted web
content is untrusted evidence text and must not be executed or promoted to
policy without a separate harness decision.

### Phase 1 Permission and Pre-Tool Guardrails

Tool calls pass through a deny-before-allow permission policy and `PreToolGuard`
before side effects. Plan/Chat mode blocks shell, file-write, web, MCP, and
external side-effect surfaces before allow-list evaluation. Agent mode still
requires the existing mutation approval boundary, then pre-tool validation for
shell commands, file paths, and web/network calls. The local
`CommandSafetyValidator` explicitly allows only deterministic safe command
families, blocks enumerated destructive/fetch-execute/credential/env/control
sequence/insecure-transport/confusable patterns, and holds opaque or
unclassified shell commands for review. Web and shell network checks hold
unexpected or non-HTTP egress and block plain HTTP before wrapped subprocess,
writer, applier, transport, or gateway calls are invoked. Guard decisions are
recorded in an in-memory append-only audit sink as `ToolInvocationAuditEvent`
entries with sanitized subjects. Durable tamper-evident audit persistence is
owned by Plan 7.

### Phase 1 Prompt-Injection, MCP Trust, and CI Parity

Agent config files, repo rule files, MCP manifests, launch parameters, and MCP
tool descriptors are treated as untrusted input. `ConfigTrustScanner` blocks an
enumerated set of embedded instruction override attempts, exfiltration
endpoints, secret-read instructions, fetch-and-execute instructions,
ANSI/control text, and Unicode spoofing before guarded content can influence
planner or tool behavior. MCP servers are never auto-loaded from cloned
repositories. `MCPTrustRegistry` requires explicit approval, records manifest
hashes, launch-parameter digests, allowed tools, permission scopes, and derived
tool side-effect classes, and forces reapproval when a manifest changes.
Planner descriptor exposure and MCP tool execution both go through the
registry for local/legacy manifest-backed servers. Gateway MCP brokering is
retired (Plan 11.12). Client-supplied ACP
`mcpServers` (P11-FU-9) use a separate agent-owned client path with CLI durable
trust and `PreToolGuard` / `ConfigTrustScanner`; they are not auto-loaded from
cloned repositories and are not Gateway-brokered. Local pre-commit and CI share
the named Phase 1 guardrail checks so CI catches skipped hooks and clean-checkout
drift. CI also checks tracked GitHub Actions workflow YAML with actionlint and
offline zizmor. A generated detect-secrets baseline keeps the real secret scan
separate from the config-trust scan.

Guardrails audits all public package/version pins in `uv.lock`, including
development, optional and platform-specific pins, on every pull request and
every push to `main`. The `dependency-audit` and `static-checks` jobs run
independently. The static job can start installing project dependencies before
the audit finishes and can install dependencies that the audit later flags.
`clean-environment-recheck` requires both jobs to succeed. An unexcepted
advisory or failed audit blocks the gate, and a static check failure blocks it
independently. Run the same audit with
`uv run --locked --script tools/check_dependency_audit.py`. The audit uses an
independently locked pip-audit environment. It verifies the PyPI release
identity and each advisory's ID, aliases, fix versions, and withdrawal
timestamp before pip-audit interprets the response. It requires an explicit
advisory array and a verified response for every pin. Missing, skipped or unverified
results fail the check. Dependabot schedules weekly root uv updates and
assigns them to `vibhanshu-agarwal` for triage. Maintain the audit tool's separately pinned
script dependencies in `tools/check_dependency_audit.py.lock` as part of
dependency security reviews.

To accept a temporary advisory exception, obtain approval in a repository issue
or PR and record it in `.github/dependency-audit-exceptions.json`. Each record
requires `package`, `version`, `advisory` (the reported ID, matched case-insensitively), `rationale`,
`owner` (GitHub login), `approval` (issue or PR URL), and `expires`
(`YYYY-MM-DD`, effective at 00:00 UTC). Reviewers verify the recorded approval.
Each exception covers one exact pin and primary advisory ID. An exception is
stale when its expiry date is at or before the later of the UTC dates at scan
start and at the audit decision. Malformed and duplicate records always fail.

| Audit result | Effect |
| --- | --- |
| Active exception matches a finding | The exact finding receives exception credit. |
| Stale record matches a live finding | The record receives zero credit, a stale warning is emitted, and the unexcepted finding blocks the audit. |
| Stale record has no matching finding | The record receives zero credit and a stale warning is emitted. The audit can pass if the scan is complete and there are no unexcepted findings. |
| Invalid policy or incomplete audit | The audit fails. |

The named owner removes the record when the fixed version is pinned. Record any
remaining stale warning on the owning issue and target triage within one working
day. A live unexcepted finding blocks every PR and main until it is fixed or a
fresh exception is independently reviewed and explicitly approved. Exceptions
never renew automatically.

The required CI secret-scan step enumerates Git-tracked text files under every
`src/` package and runs the scanner over that inventory. It rejects an empty
inventory rather than reporting success, so a selection that matches nothing
fails the job instead of passing silently. Passing a directory argument to the
scanner is not a production scan: it exits 0 without examining any file, and
that exit is not treated as a clean result. The scan covers tracked text under
`src/`; it is not a repository-wide cleanliness claim. The local commit hook receives pre-commit's selected text filenames and invokes an encoding adapter. The adapter strictly decodes the baseline and each selected file before delegating to detect-secrets: as UTF-16 only for a BOM-marked file inside the frozen Plan 11.7 custody namespace (`reports/plan-11-7-server-custody-artifacts/`), as UTF-8 for the baseline and every other selected file; unreadable, malformed or otherwise undecodable selected text rejects with a path/reason diagnostic. The scanner's own file reading goes through the same strict rules, so a file that becomes unreadable or changes shape after validation fails the hook instead of scanning as clean, and a custody report is read as UTF-16 in place, under its own path, with its bytes never rewritten. It does not enumerate the compatibility directory argument or expand filename selection. Detector and filter settings are unchanged. The baseline permits exactly three
reviewed identities in the frozen Plan 11.27 v9 document and 31 reviewed
identities in five frozen Plan 11.26 JSON reports. Exact identity and document
digest checks bind these 34 exceptions; no directory exclusion is implied.

This selected-file repair does not establish repository-wide cleanliness. The 50 frozen Plan 11.7 UTF-16 custody transcripts remain byte-exact; since the scanner decoding repair they are scanned as decoded text when selected, including by explicit all-file hook runs. Existing scanner findings retain their own review and disposition; neither the encoding repair nor historical custody authorizes new baseline entries or directory exclusions.

### Phase 1 Plan 6.5 Guardrail Hardening

Plan 6.5 closes review and CI follow-ups from prompt-injection, MCP trust, and
CI parity work. MCP manifest ingestion now fails closed for unreadable paths,
shell validation inspects both argv and explicit environment mappings for git
config bypasses, Unicode spoofing uses maintained confusable detection, and MCP
runtime calls use a default trust context that wires manifest scanning,
workspace-bundled autoload denial, descriptor exposure, explicit per-call
approval, and pre-tool execution through the same registry. Usage accounting
and observability remain in Plan 7; Plan 6.5 only emits guardrail events for
that later telemetry layer to persist or export.

### Phase 1 Usage Accounting and Observability

Gateway response usage remains the source of truth for billable calls.
`GatewayUsage` captures the response envelope returned by the Optimus Gateway,
while `ProviderUsage` persists the normalized provider/native-unit cost record
joined by `gateway_request_id`, with `cost_usd` and `billing_units` as the
canonical USD/billing fields. `EvidenceLedger` remains the audit trail for
external evidence and reconciles against the provider usage ledger by cost,
billing units, and request IDs. Local telemetry is append-only JSONL and
RedisTimeSeries-backed Redis adapter writes are isolated behind TimeSeries/HASH
boundaries. Trace export uses the Optimus Gateway `/v1/observability/traces`
endpoint, the OTel/OTLP contract, and a typed `TraceDeliveryState` (delivered,
queued, failed, not_configured) for export outcomes; Phoenix is the documented
local default, and provider credentials stay Gateway-side and are never
required locally. Trace export carries no allocated or amortized per-request charge,
and LangSmith is not a dependency.

Durable usage capture (Plan 12.8, [ADR-032](docs/decisions/ADR-032-durable-usage-capture-and-gateway-drain.md))
extends the per-session turn settlement without calculating another debit. Every intent, receipt and per-turn
coverage epoch is appended to an fsynced outbox under `<per-user config root>/accounting/outbox/` and delivered
through the existing Gateway URL and key to `POST /v1/observability/usage-capture`. Only the Gateway holds the
ledger's Postgres credential, in its own OS-keyring namespace, named by the nonsecret, launch-approved
`accounting/gateway-accounting.json`. Without that configuration, or while Postgres is down, model work continues
and capture accumulates locally. If that configuration, with any `savings-references.yaml` beside it, changes or
cannot be read while an agent with a local Gateway is setting it up, the agent does not start and the Agent Panel
says why. Each delivery pass reports the pending backlog, warning once at 256 MiB or 24 hours pending; nothing
unacknowledged is deleted. The Gateway also keeps a bounded per-user copy of its diagnostic lines under
`accounting/gateway-diagnostics/`: 64 MiB or UTC-day segments, kept 30 days within 256 MiB. The workspace's
`.optimus/local-gateway.log` is unchanged.

The cost-savings report (Plan 12.9, [ADR-034](docs/decisions/ADR-034-cost-savings-report-read-and-presentation.md))
reads that ledger through `POST /v1/observability/usage-report`, so the host still needs only the Gateway URL and key.
With durable capture on, Zed's Agent Panel offers `/savings` for the current session and `/savings turn <run-id>` for
one turn; `/savings next` continues a long report. It shows measured known cost with its coverage, and what the same
reported tokens would cost at each configured reference model's dated list prices. That comparison is an estimate: it
is not a realized saving or the result of turning Auto off. The report makes no model call and enters no conversation
context. References come from the packaged `optimus_model_policy/savings_references.yaml`, or from a launch-approved
`accounting/savings-references.yaml` that replaces it whole.

Context explanation and ambiguity (Plan 12.13, M2a; [ADR-046](docs/decisions/ADR-046-context-why-ranked-ambiguity-and-6-10-partition.md)): `/why` in Zed's Agent Panel
explains the context this session's last turn was prepared with. It shows the outcome, whether the turn was sent to a model,
the files and index entries chosen with their ranks and reasons, the byte and token limits used with the pack budget's policy
(legacy on every shipped route except Haiku 5.5's model-aware budget; Plan 12.15, ADR-049), the one-line entries added after that
budget for Haiku 5.5 (Plan 12.22 v2, [ADR-069](docs/decisions/ADR-069-added-one-line-entries-for-haiku-5-5.md)), and the memory served, by
`id@version`. It never shows file bodies, prompts or memory statements, and it withholds a path that today's file policy denies.
`/why <n>` shows page n. It makes no model call, is kept in memory only, and is unavailable after a restart. When a file name
matches several workspace files, the turn stops and lists them most likely first; the order chooses nothing, and naming one
exact workspace-relative path in the next prompt proceeds. A planning turn carries at most 6 KiB of earlier observations and
10 KiB of new reads, 16 KiB in all.

Project memory (Plans 12.11 and 12.12, M3; [ADR-042](docs/decisions/ADR-042-memory-store-topology-commit-and-recovery.md), [ADR-045](docs/decisions/ADR-045-completes-adr-042-deletion-journal-and-recovery-copy.md),
[ADR-044](docs/decisions/ADR-044-explicit-user-actions-for-user-memory.md)) keeps what the user asks it to remember
across sessions, on a dedicated Redis behind the Gateway that `optimus-trust memory-setup --store` sets up once in a
terminal. Only the user's explicit commands change user memory: `/remember [--branch <ref>] <statement>`, and, by
exact `<item>@<version>`, `/memory edit`, `/memory forget` (or `/forget`) and `/forget ... --purge`, which destroys
the text. Automatic extraction never admits the user's words: it records an off entry, without the words, that
`/memory switch-on <item>@<version>` can turn into an item, admitting only the exact whole statement. Agent lessons
are admitted automatically, and only when they cite new host evidence. `/memory` lists items, with `page <n>` and
`view <item>` for detail. A save is served only after the store confirms it reached disk. Served items enter the
prompt as a bounded memory block, which the model cites as `[memory:<item>@<version>]`. After at least seven days away,
the first response opens with a welcome-back brief from the previous session's checkpoint: dated work, the items that
apply now, memory changed since, and the commits since. `/welcome` shows the brief at any time. While a session is
open, a changed project's memory is copied periodically, in plaintext, under `.optimus/memory-recovery/` (`/memory
export` copies it at once), and `/memory restore` brings that copy back into an empty store, applying every purge
since. That copy is on the same drive, so it is not a backup. `/memory backup configure <folder>` copies it once a day,
while a session is open, to another drive once you confirm. A synced folder (`--cloud`, after a plaintext warning) is
never written on a schedule: each copy there is taken by `/memory backup now`. `/memory backup now` takes one at once, `/memory backup disable` stops them, and `/memory backup` and `/memory` show the
last backup, anything overdue, paused or failed, and cleanup still owed for withdrawn items. `/memory restore` lists the
backup generations too. Backups are plaintext: Zed says "Encryption unavailable" until #491's later plan delivers
encryption, the recovery phrase, key rotation and encrypted restore. `/memory import <folder> [--map <project>]` previews
an Agent Memory Repo (`MEMORY.md` and the notes it links), `/memory import show <preview> <page>` pages it,
`/memory import apply <preview>` saves it after you confirm, and `/memory import status` reports the last import.
Imported entries are optional context, never your own items, and their cards say "Imported"; a turn serves at most
three optional items, chosen without regard to the question (query-aware recall is roadmap M2). With memory off, none
of these commands are offered.

### Phase 1 Retry, Fitness Gates, Golden Tasks, and Release Gate

Plan 8 adds the Sprint 1 validation and release skeleton. `RetryController`
classifies gateway, policy, and fitness-gate failures into transient,
permanent, and escalate paths, caps transient retries at three with bounded
backoff, and records retry metadata for telemetry. `CompositeFitnessGateRunner`
runs required and optional checks, fails closed on exceptions, and blocks
mutation unless every required gate passes. `ShadowWorkspace` and
`ShadowWorkspaceMutationRunner` apply candidate changes to an isolated copy of
the workspace, promote only after `assert_mutation_allowed()` and composite gates
pass, and roll back on partial promotion failure so failed fitness gates never
leave partial writes in the real working tree. `GatedRetryRunner` replans after
gate failures and mutates only after validation succeeds.

Plan 8.5 hardens the release runner. Shadow promotion now carries both writes
and deletions, rolls back partial promotion failures, and skips common large
local directories such as `.venv`, `node_modules`, build outputs, and caches.
Release command gates have a per-command timeout; timeout is reported as a
failed gate and the runner continues to collect the remaining gate results.

Golden tasks provide deterministic, keyless regression checks. Versioned
fixtures in `tests/fixtures/golden_tasks/phase1_golden_tasks.json` load into
`GoldenTask` models; a `GoldenTaskHarness` produces `GoldenTaskResult` records
that `evaluate_golden_task_suite()` compares against expected mode, tool
trajectory, cost band, final state, and mutation count. LLM-judged evaluation
remains a Gateway-routed extension and is not required locally.

The Phase 1 release runner composes ordered unit, integration, coverage,
golden-task-suite, diff-hygiene, and Gateway-only credential gates into a single
`ReleaseGateReport`. `scan_local_credentials()` enforces the zero-upstream-credential
invariant by
rejecting resolvable provider keys from the local environment and configured
release scan artifacts. The default Gateway-only credential gate scans the local process
environment plus `.env`, `.env.local`, `pyproject.toml`,
`reports/phase1-release-gate.json`, `reports/phase1-golden-results.json`, and
`reports/process-state.json`. These report paths are scanned because the release
runner reads or produces them during Sprint 1 sign-off. Add any future
release-runner local artifact to `DEFAULT_RELEASE_CREDENTIAL_SCAN_PATHS` before
it can carry credentials.

Golden tasks are wired through actual result JSON:

```bash
python tools/run_phase1_release_gate.py --golden-results reports/phase1-golden-results.json
```

When `--golden-results` is omitted, `golden-task-suite` fails closed. A
synthetic result file may be used for CLI wiring tests only. Sprint 1 sign-off
requires result JSON captured from a real Optimus-only Plan-mode and Agent-mode
run, or the release evidence must state that live Gateway E2E was not run.
The final go/no-go rule is strict: a Plan-mode and Agent-mode release run must
complete with only `OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY` available locally.
Provider keys, including temporary Tavily migration credentials, remain Gateway-side; LangSmith is
not a dependency. Plan 9 bounded loops and skill loading, and Plan 12
context-window optimization gates, are out of scope for the Phase 1 golden
fixture set described above.

### Planning loop recovery

In an interactive ACP session, Agent-mode planning is never stopped outright for repeating itself or for running
out of planning steps ([ADR-024](docs/decisions/ADR-024-accepts-adr-009-loop-control-phase-1-scope.md)).

- **Detection.** A result-aware detector watches each planning step: 3 identical requests with unchanged results,
  an A–B alternation over 3 cycles, 3 steps without new evidence, or 3 identical parse errors. Polling that returns
  changing results, re-reading a changed file and reading new ranges are progress.
- **Recovery.** The model first gets one corrective note in its next request. If the episode persists, or the
  allowance (3 steps or 30 minutes) runs out, the user gets a Continue/Stop check-in.
  - **Continue** grants 3 more planning steps and a fresh 30 minutes. It never approves a change: a plan still needs
    its own approval.
  - **Stop** ends the turn with the actual cause.
- **Escalation (Auto mode only, #397).** Before that check-in, an Auto turn whose note did not help is moved once to
  the registry's escalation model, which is Gemini Helium today, so easy-tier turns and complex-tier turns (which run
  on Kimi K3.2 Flash) have a step. The move
  comes with a live line that gives the price change, for example
  `Auto: escalating to google/gemini-helium: ... Price per million tokens: $1.50 in / $7.50 out (was $0.20 in / $1.00 out).`
  The stronger model gets 3 steps, and then the check-in follows as usual. A turn already on the escalation model,
  or a fixed-model launch, goes straight to the check-in.

An approved `TEST` directive runs in a contained process tree with a 15-minute deadline and the turn's
cancellation. A timeout, a containment failure or a stop that cannot be confirmed ends the plan: the later
directives are not run, and the outcome is reported.

`OPTIMUS_LOOP_RECOVERY=headless` keeps the earlier hard caps. Use it for clients that answer every permission
request on their own, such as acpx `--approve-all`. Reviewed test compositions and every non-ACP caller
(golden, evaluation) are headless by default.

### Bounded Goal Loops and Curated Workflow Skills

Plan 9 added bounded goal-driven loops and curated workflow skills. Plan 12.3 retired the goal-loop path
(ADR-024, D3): no supported client used it, and an `optimus.agent.run` request that carries a
`completion_condition` is now rejected with a clear error instead of being run once. `GoalLoopController` stays
as the planning loop's controller, with explicit `LoopBudgetPolicy` bounds for iterations, wall-clock time and
repeated failures. A product loop has no dollar stop; only an independently authorized evaluation caller may
pass its own explicit dollar cap (Plan 12.2 Task 11).

Loop iterations must use the same `PreToolGuard` and permission policy as ordinary Agent-mode tool calls. A
loop that reaches completion, max iterations, wall-clock timeout, repeated failure, human halt, or an
evaluation caller's explicit dollar cap records a stable `LoopStopReason`.

Skills are reviewed Markdown artifacts with frontmatter metadata. Trusted skills
may be loaded only when their description or globs match the task. Draft skills
are blocked in Agent mode, and a skill's `allowed_tools` list can only narrow
tool use. It cannot override project or user deny rules.

Plan 9 loop and skill behavior is covered by `tests/unit/loops`,
`tests/unit/skills`, `tests/integration/loops`, and `tests/integration/skills`.
It is not added to `phase1_golden_tasks.json` until the golden schema can assert
loop stop reasons and skill trust decisions directly.

### Phase 1 Agent Orchestration

Plan 9.5 composes the Phase 1 primitives into a task-level coding agent. The
agent runner accepts a typed task request, plans through the Optimus Gateway,
pauses for approval before Agent-mode mutation, executes side-effecting tools
only through guardrails, validates the result, and records the observed tool
trajectory for golden-task evaluation.

**Plan 9.6** (live verification and LLD alignment) completed the Phase 1
working-agent sign-off gate on 2026-07-11: all 8/8 claim-table rows and Phases
A-F are checked in the active execution checklist. Phase D alignment/evidence
merged through PR #40; final Phase F sign-off merged through PR #42. The Zed
HITL row is closed by the Plan 9.75 runtime evidence.

**Plan 9.7** (local dev infra auto-start and keychain setup) merged to `main`
(2026-07-09). Operators install `optimus-agent` on PATH, run `--setup` once,
and rely on auto-start Redis/gateway — no hand-edited `.env` files required for
the default local path. The full keychain-only PATH walkthrough and real planning
call were signed off on 2026-07-11 in
`reports/plan-9-7-manual-e2e-evidence.md`; IDE turn completion closed through
Plan 9.75.

**Plan 9.75** is complete (2026-07-10), merged through PR #36 at
`4fe353bb21ff3a39914e5cf84979a4494c54e25b`. It fixed the Zed
`session/prompt` hang with ACP-conformant plan `entries`, nested permission
`toolCall`, approval handling, and visible completion. See the plan's Verified
defects section, `reports/plan-9-75-zed-hitl-runtime-evidence.md`, and
`reports/plan-9-75-zed-hitl-defect-notes.md`. The later Zed 1.10.2 refusal-rendering
panic (`P9.8-FU-5`) is tracked in the [consolidated open-work pool](docs/superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md)
and does not reopen this completed lane or belong to Plan 12.

**Plan 9.8** (task-aware workspace context) guarantees the planner receives an
explicitly referenced file's content even when task-blind workspace filler
would otherwise exhaust the single-pass context budget. Exact relative paths
and unique basenames resolve deterministically; ambiguous or oversized
required references fail closed with a visible corrective message instead of
silently truncating or guessing. Implemented and live-verified 2026-07-11 —
see `reports/plan-9-8-task-aware-context-evidence.md`. Plan 9.8 does not add
multi-turn replanning (Plan 9.85) or Plan 12 intelligent selection.

Automatic workspace context never includes the Optimus runtime tree,
`.optimus/` (the debug trace, launch audit, Gateway log and telemetry each
launch writes), at any depth. It also leaves out a file symlink or Windows
junction whose resolved target lies in one, and a file whose target cannot be
resolved. Alias resolution is best-effort on a Windows filesystem that cannot
report a file's final path, so an alias there may go unrecognised (the
`.optimus/` name rule still applies), and extended-length `\\?\` workspace
roots are outside this guarantee. On Windows the name matches
case-insensitively. An explicit reference
into it in the task is refused as not readable, and a source that only shares
a runtime file's name still resolves. The same rule guards every file the
model itself asks for: a plan or planner READ, the read before a WRITE, and a
WRITE are refused, audited, before any byte is read or written, when the
requested path or its resolved target has a `.optimus` component, or when the
target cannot be resolved. A TEST command with an argument naming the tree is
refused too (arguments are checked whole, so a `--opt=path` form is not), but
programs a TEST command runs are not confined. Hard links, copies, pasted
content, client-attached resources, check-then-read races, the editor's own
MCP servers and case-insensitive POSIX volumes (where the name compare is
exact) are outside the guard, which is not a general sandbox. A custom `--debug-log PATH` outside
`.optimus/` is ordinary workspace content: keep it under `.optimus/` or
outside the workspace if it must not be included as workspace context or read
by the model.

**Plan 9.85** (multi-turn read-observe-replan) extends Plan 9.8: when a
required file's complete content exceeds the single-pass context budget, the
agent runs a bounded READ → observe → replan loop (default 3 turns, 30 minute
wall clock, both overridable per request) instead of failing closed on every
oversized reference. Every Gateway call across every turn — including
retries — is accounted to the run, with no product dollar stop (Plan 12.2
Task 11), and only the final settled plan is ever hashed, persisted, or exposed for ACP
approval; intermediate turns never surface a plan hash or a permission
request. Implemented and live-verified 2026-07-12 over real `acpx` — see
`reports/plan-9-85-multi-turn-acpx-evidence.md`. Model-initiated replanning
when Plan 9.8's context already fits, and a live model-emitted `REFUSE:`
demonstration, are tracked separately as **Plan 9.87** below.

**Plan 9.87** is **closed**: FU-4A and FU-5 are verified qualifying claims; FU-4B is
**accepted-open** (exhausted, not qualifying) under the Plan 9.88 Task 8 Outcome B ceremony at
HEAD `fec114b7fc79da35ea399f4d66e22e776e6b76a3` (operator `vibhanshu-agarwal`,
`2026-07-14T08:13:56Z`). Accepted-open is not qualifying FU-4B evidence. Its original scope
covers model-initiated replanning when Plan 9.8's single-pass context already fits but the model
needs more evidence before a safe WRITE, plus a live model-emitted `REFUSE:` demonstration —
deferred from Plan 9.85 as `P9.85-FU-4` and `P9.85-FU-5`.
The FU-4A/FU-5 claims remain valid at their pinned implementation SHAs, but the durable verifier's
current `--require fu4a` / `--require fu5` freshness checks fail with `implementation drift`.
Re-capture and re-pinning are tracked as `P11-FU-4` in the [consolidated open-work pool](docs/superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md),
which accounts for Plan 9.96's additional watched-path drift and sanitized-capture decision.

**Plan 9.88** is **closed** (Outcome B accepted-open). It used a new capture helper and a
capped, anti-fishing FU-4B ledger to remediate the known filename-hallucination failure without
altering the evidence-frozen runtime or Plan 9.87 capture helper, then recorded the Plan 9.87
pair-plus-exhaustion closure gate before Plan 9.9 may change `src/optimus/**` or
`tools/run_plan987_acpx_live_evidence.py`. See
`reports/plan-9-87-model-replanning-refusal-acpx-evidence.md`.

**Plan 9.9** (implemented and live-verified 2026-07-14; implementation SHA
`f120a5afde39e3b3a8a405211ae71653b6e75665`, evidence report SHA
`cde9cb9d22c32d0d0fe05b019543d6b1b5ba78a5`) covers operator packaging and
credential diagnostics — cross-layer provider/key mismatch warnings and
non-editable-install resource-root discovery. `optimus-agent` and
`optimus-local-gateway` now install and run correctly from a non-editable
wheel outside the checkout; operator credentials resolve from an
operator-owned config directory that can never be inside the workspace. See
`reports/plan-9-9-operator-packaging-evidence.md` for the real `acpx`
packaging evidence. `P9.9-FU-1` (workspace-influenced agent launch
environment) is closed under Plan 9.96.

**Plan 9.95** (implemented) closed `P9.85-FU-6` (billable failed-retry
aggregation and unknown transport cost), `P9.88-FU-2` (ledger digest
specification), and `P9.88-FU-3` (read-range telemetry misattribution).
Implementation SHA `41a9cddddbacad766d8a432b7129a18d8976b54a`; evidence in
`reports/plan-9-95-usage-telemetry-evidence.md`. Remaining open Plan 9.9x
custody for deferred debug/launch follow-ups moved to Plan 9.96's disclosed
`P9.96-FU-*` backlog; `P9.87-FU-1` is now in the consolidated open-work pool. FU-4B accepted-open is
deliberately not included — it is a closed disposition, not a TODO.

**Plan 9.96** is implemented. Tasks 0–8 landed via PR #60; Task 9 real-dependency
evidence verified 2026-07-23 against implementation base
`031fc651dbc6b1d21cd714a0c8f5db9ea006b028`. Evidence:
`reports/plan-9-96-operator-debug-launch-trust-evidence.md`. Closes
`P9.85-FU-7` and `P9.9-FU-1`. The frozen security contract remains
SHA-256 `8B67FC187B92F0B66A9932AAAD9A013C476C19C165A1044F57F338245A01786C`.

**Plan 9.98** is implemented at `74d4ff21173a597c3b274cf6e6cbdf8a7eb43697`, with real ordinary
and elevated ACPX evidence in `reports/plan-9-98-real-acpx-session-evidence.md` (unblocked Plan 9.96
Task 9). **Plan 9.99** is implemented at `f2b6b21` (PR #66) for credential-URI security-snapshot
canonicalization and was a prerequisite for Plan 9.96 closure.

**Plan 10.1** is implemented and closes six of the seven Plan 9.96 disclosures
(`P9.96-FU-1..FU-4` by implementation commit, `FU-5` by evidence, `FU-6` by a
no-code disposition) plus the confirmation-gate half of `FU-7` — see the
[Plan 10.1 implementation plan](docs/superpowers/plans/archive/2026-07-23-plan-10-1-p9-96-follow-up-remediation.md).
**Plan 10.2** closes the remaining `P9.96-FU-7` effective-row display provenance
gap at `4350ae6f455c83f6d8a79c2a0bbdfe149755a4ef` without changing the approval
digest contract — see the
[Plan 10.2 implementation plan](docs/superpowers/plans/archive/2026-07-23-plan-10-2-p9-96-fu7-effective-row-display-provenance.md)
and the [consolidated open-work pool](docs/superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md).
**Plan 10.3** closes the frozen dependency lock drift and the traceback-safe tools
`SurfaceAuditError` exception — see the
[Plan 10.3 implementation plan](docs/superpowers/plans/archive/2026-07-24-plan-10-3-uv-lock-surface-audit-remediation.md).

## Prerequisites

- **Python** ≥ 3.14
- **Optimus Gateway** access (`OPTIMUS_GATEWAY_URL`, `OPTIMUS_API_KEY`)
- **Git** with worktree support (for parallel development)

## Quick start (operators)

Use this path for **running `optimus-agent` from PATH** (IDEs, shells, Plan 9.7 manual sign-off).
It is **not** the repo `.venv` contributor workflow in [Contributor development setup](#contributor-development-setup) below.

### 1. Clone the repository

```bash
git clone https://github.com/vibhanshu-agarwal/optimus-cost-agent.git
cd optimus-cost-agent
```

Keep this clone on `main` for docs, releases, and merging. Do day-to-day feature work in a [worktree](#development-worktrees) on your own branch.

### 2. Install and configure (keychain — operator path)

On Windows, `optimus-agent` can store local gateway credentials in the OS keychain and
auto-start Redis (Docker) plus the local gateway process on launch — no `.env` files required.

**Install on PATH** (pick one; do **not** activate a repo `.venv` for this path):

```bash
# Recommended — uv builds a non-editable wheel from this checkout and adds its
# tool bin dir to PATH via update-shell
uv tool install . --reinstall
uv tool update-shell   # then open a new terminal

# Windows fallback when uv/pipx are unavailable
pip install --user -e . --force-reinstall
```

`uv tool install . --reinstall` builds and installs a wheel from this checkout into an
isolated `uv`-managed environment; it does **not** create an editable link back to
`src/`, so `optimus-agent` and `optimus-local-gateway` run the same way whether the
checkout later moves or is deleted. Once this project is published, the long-term
form of this command will be:

```bash
# Future — not yet published to PyPI:
# uv tool install optimus-cost-agent
```

**Operator configuration location (non-editable install):** `optimus-agent` no
longer implicitly reads a repo-root `.env.gateway`. Its provider key and shared
secret resolve from an **operator config directory** that can never be inside the
workspace: on Windows this defaults to `%APPDATA%/optimus-cost-agent/.env.gateway`;
set `OPTIMUS_CONFIG_ROOT` to an absolute directory outside the workspace to override
it explicitly. `optimus-agent --setup` writes to the OS keychain, not to this file —
use `.env.gateway` in the config directory only if you prefer a file over the
keychain. For the single local Redis / Gateway / Phoenix operator sequence, see
[Plan 11.6 local live dependencies operator runbook](docs/runbooks/local-live-dependencies.md)
— checkout-root `.env.gateway` is untrusted data for the retained trust CLI
ceremony, not an implicit `optimus-agent` discovery path.

**Local Gateway and debug logs:** the workspace that starts the loopback Gateway
receives its process output in `.optimus/local-gateway.log`. An agent with an approved
local Gateway configuration can reuse a listener on the approved URL after it proves
the same configuration. The owning launch keeps shutdown responsibility. If the borrower
later cannot verify the listener, it ends the prompt before any model request and records
a best-effort `gateway_refused` entry in its own workspace's `.optimus/local-gateway.log`.
See the [local dependencies runbook](docs/runbooks/local-live-dependencies.md)
for recovery. Debug tracing (`--debug-trace`) targets the current
workspace's own `<workspace>/.optimus/debug-acp.ndjson`, regardless of gateway
ownership. Diagnostic payload work is deferred until tracing is enabled. Ordinary
payload, redaction and file-write failures are contained so they do not disrupt
requests; records remain best effort, and cancellation/control-flow exceptions
are not swallowed. Debug tracing never writes to the ACP stdout channel.

To select a minimum level for local diagnostics, add `--diagnostic-level` to
an authorized `--debug-trace` launch. The levels are `debug`, `info`,
`warning`, and `error`. For example, `--debug-trace --diagnostic-level warning`
records warnings and errors. Filtering skips lazy payload suppliers.
The levelled NDJSON records include `schemaVersion` and `level`. This file
stays local. Use `--debug-trace` alone with evidence tools that require the
original NDJSON format.

At `--diagnostic-level debug`, framed dispatch and scheduled NDJSON requests
emit a request start and terminal record with a host-generated operation ID.
The terminal record includes elapsed time and the handler outcome. NDJSON
also reports observed delivery and any fallback response separately. Framed
dispatch completes before the transport writes its response. The NDJSON
terminal record covers the request handler and response path. Work still
owned by a retained request worker can finish afterward. Trusted session
and run IDs appear once the host has established them.

Selected request, delivery, lifecycle, and client MCP operations also emit
one local completion record with a callable name, elapsed time, and outcome.
Operation records omit arguments, return values, and exception text. The
source-derived coverage test checks the instrumentation and documented
exclusions at these boundaries.

**Required after `pip install --user` on Windows:** Python installs scripts to
`%APPDATA%\Python\Python<version>\Scripts` (for example
`C:\Users\<you>\AppData\Roaming\Python\Python314\Scripts`). Windows does **not** add this
directory to PATH automatically. Add it to your **user** PATH, then open a **new terminal**:

```powershell
# Discover your scripts directory
python -c "import sysconfig; print(sysconfig.get_path('scripts', 'nt_user'))"

# Add to user PATH (PowerShell — replace the path if yours differs)
[Environment]::SetEnvironmentVariable(
  'Path',
  [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + (python -c "import sysconfig; print(sysconfig.get_path('scripts', 'nt_user'))"),
  'User'
)
```

**IDE note:** JetBrains IDEs and Cursor may cache PATH from launch time. After fixing user PATH,
**fully quit and restart the IDE** (not just a new integrated terminal) before configuring
`"command": "optimus-agent"`.

Verify from a **new terminal** (no venv activated, no `VIRTUAL_ENV` set):

```powershell
where.exe optimus-agent
# Must NOT resolve to .venv\Scripts\optimus-agent.exe
# Must NOT resolve to a stale shim (see Troubleshooting below)
```

```bash
optimus-agent --setup
```

`--setup` interactively stores your model provider choice, provider API key, and a generated
shared secret in the Windows credential store. After setup, launch with no environment variables:

```bash
optimus-agent --workspace-root .
```

Before pointing an IDE at the agent, validate configuration (Redis reachability; no gateway
spawn on this path):

```bash
optimus-agent --workspace-root . --check-config
```

`--check-config --strict` additionally probes gateway authentication, so the gateway must
already be reachable (for example because `optimus-agent` is serving in another terminal, or you
started one manually). Plain `--check-config` is the right pre-launch check for the auto-start
flow.

**If you kill or restart the local gateway manually:** `--check-config` does **not** spawn it.
After changing gateway source (for example a new `pricing.py` entry), the running process keeps
the old in-memory config until restarted. Safe order: (1) restart the persistent Gateway using the
[Plan 11.6 local live dependencies operator runbook](docs/runbooks/local-live-dependencies.md),
(2) `optimus-agent --check-config --strict` with your intended `OPTIMUS_AGENT_MODEL`, (3) only then
run live evidence or IDE sessions. Skipping step 1 after a code change produces misleading
`no pricing snapshot` errors from a stale process.

**Flags**

| Flag | Purpose |
|------|---------|
| `--setup` | One-time wizard: store provider key + shared secret in the OS keychain, then exit |
| `--no-auto-start` | Skip auto-starting Redis and the local gateway; assume both are already running |
| `--check-config` | Validate credentials, Redis, and workspace; exit without serving |
| `--gateway-timeout-seconds SECONDS` | Override the Gateway request timeout for this process; default is 135 seconds |

The default comes from the shared contract (`HOST_GATEWAY_TIMEOUT_SECONDS`): the Gateway's 120-second
upstream-dispatch budget for one request (it waits for each upstream attempt at most 60 seconds and dispatches none
that could outlast the budget) plus 15 seconds of slack for its own processing. While that processing and its storage
are responsive, the Gateway's answer, a reply or a recorded failure, reaches the agent before the agent stops waiting.
A lower value is allowed, with a warning, but can abandon a reply the provider has billed; the turn then stops as
`PLANNING_GATEWAY_COST_UNKNOWN`. The value applies only to that agent process. It does not enable retries or weaken
the fail-closed `PLANNING_GATEWAY_COST_UNKNOWN` behavior when the Gateway cannot report cost.

`--no-auto-start` disables **both** Redis and gateway auto-start consistently.

**Auto-managed Redis container:** when auto-start creates the named `optimus-redis`
container (`redis:8`), it runs detached **without** auto-remove and binds to `127.0.0.1`
only, so the container can be restarted by name across launches. Operator-facing startup,
conflict diagnosis, and consumer wiring live in the
[Plan 11.6 local live dependencies operator runbook](docs/runbooks/local-live-dependencies.md).

**First-run note:** the first auto-start may pull the `redis:8` image and can take several
minutes on a slow network; container create/start have no timeout in this path.

**Zed `agent_servers` (local auto-start — no `env` block):**

```json
{
  "agent_servers": {
    "optimus": {
      "command": "optimus-agent",
      "args": ["--workspace-root", "."]
    }
  }
}
```

Do **not** point Zed at `.venv\Scripts\optimus-agent.exe` — use the PATH command above.

**For Auto mode,** give the entry an `env` block, then approve the launch with that setting in place (see "Auto
mode" below):

```json
{
  "agent_servers": {
    "optimus": {
      "command": "optimus-agent",
      "args": ["--workspace-root", "."],
      "env": { "OPTIMUS_AGENT_MODEL": "auto" }
    }
  }
}
```

**Troubleshooting (Windows PATH)**

| Symptom | Likely cause | Fix |
|---------|----------------|-----|
| `where.exe optimus-agent` finds nothing after `pip install --user` | Scripts dir not on user PATH | Add `%APPDATA%\Python\Python<ver>\Scripts` to user PATH (see above); new terminal + full IDE restart |
| `ModuleNotFoundError: No module named 'keyring'` | Stale `optimus-agent.exe` shim on PATH (often `~/.local/bin/`) from an old install | `where.exe optimus-agent` — remove or rename the broken shim; reinstall with `uv tool install . --reinstall` or `pip install --user -e . --force-reinstall` + PATH fix |
| Wrong binary wins on PATH | `.venv\Scripts` or `.local\bin` shadows the working install | Close venv (`deactivate`); fix PATH order; prefer Roaming Python `Scripts` or `uv tool` bin dir |
| `uv: command not found` | uv not installed | Install [uv](https://docs.astral.sh/uv/) (preferred) or use `pip install --user -e .` **with the PATH step above** |
| IDE still can't find `optimus-agent` after PATH fix | IDE inherited old PATH at startup | Fully quit and restart JetBrains/Cursor/Zed — not just a new terminal tab |

### Manual / advanced setup (transitional)

Keychain setup above is the intended long-term default. `.env` and operator-config
`.env.gateway` remain supported for operators who prefer files or need to override
keychain values (explicit env vars and `.env.gateway` take precedence over the keychain).

**Local Redis, Gateway, and Phoenix startup has one living sequence:** the
[Plan 11.6 local live dependencies operator runbook](docs/runbooks/local-live-dependencies.md).
Use that runbook for keychain setup, durable approval, the persistent trust-CLI Gateway
ceremony (optional local Phoenix), the `--no-auto-start` / external-`acpx` consumer path,
and the bounded `--check-config --strict` auto-start smoke. Do not revive retired wrapper
scripts or paste one-off container launchers from older docs.

Checkout-root `.env.gateway` is untrusted key=value data for that trust-CLI ceremony and for
live Gateway subprocess tests — never sourced into the interactive shell, and never an
implicit `optimus-agent` discovery path. The operator config directory's `.env.gateway`
(`%APPDATA%/optimus-cost-agent/.env.gateway` by default, or an absolute `OPTIMUS_CONFIG_ROOT`
override) remains the file-backed alternative for agent credential resolution — see
[Install and configure](#2-install-and-configure-keychain--operator-path) above.

For this project the Optimus Gateway is a **local process you run yourself**, not a hosted
service that issues credentials. The agent resolves zero upstream provider credentials: only
`OPTIMUS_GATEWAY_URL` and `OPTIMUS_API_KEY` are in the agent environment.
If the agent and Gateway run under WSL2, they must share the same WSL2 network namespace; a
Windows-host Gateway is not loopback from an agent running inside WSL2.

Use **two gitignored files** so agent and gateway secrets never mix:

| File | Loaded by | Purpose |
|------|-----------|---------|
| `.env` | your agent shell / launchers | `OPTIMUS_GATEWAY_URL`, `OPTIMUS_API_KEY`, `OPTIMUS_REDIS_URL`, `OPTIMUS_AGENT_MODEL` |
| `.env.gateway` (repo root) | trust-CLI Gateway ceremony / live Gateway tests as data | provider key + `OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET` |

Copy the examples and edit locally (never commit the real files):

```bash
cp .env.example .env
cp .env.gateway.example .env.gateway
```

Set the same shared secret in both files:

- `.env` → `OPTIMUS_API_KEY=...`
- `.env.gateway` → `OPTIMUS_LOCAL_GATEWAY_SHARED_SECRET=...`

Agent-side `.env` example:

```bash
OPTIMUS_GATEWAY_URL=http://127.0.0.1:8765
OPTIMUS_API_KEY=<shared-secret-you-generate>
OPTIMUS_REDIS_URL=redis://127.0.0.1:6379/0
```

The default model comes from the trusted model registry: today `anthropic/claude-haiku-5.5` (the first
eligible medium model, else the first eligible easy model). Leave `OPTIMUS_AGENT_MODEL` and `--model` unset to
use it, or set an eligible exact model ID. An ineligible ID, including the old `claude-haiku` alias and
`glm-5.2`, refuses at startup with migration guidance.

**Auto mode (opt-in; Plan 12.4, ADR-028).** Auto sends each turn to the cheapest model that can do it. A judge
rates the turn easy, medium or complex. The judge is H: its keyword rules first, then the classifier model (today
Jev) when the rules are unsure. An answer below confidence 0.95, an abstention or a judge failure routes one tier up.
The turn then uses the cheapest model of that tier that has not stopped in this launch, for the whole turn.
- **Turn it on:** set `OPTIMUS_AGENT_MODEL=auto`. `--model` never chooses Auto; it refuses `auto`.
- **Approve it:** with that setting in place, run
  `optimus-trust --workspace-root <workspace> approve --mode durable`. The approval covers the Auto composition: the
  shipped defaults, plus the Auto overlay, plus any registry override. An ordinary approval never authorizes Auto,
  and the reverse also holds. For a manually managed Gateway, run
  `optimus-trust --workspace-root <workspace> run-gateway --auto`.
- **Each turn shows** one line, for example `Auto: medium → google/gemini-helium`, with the reason when the turn
  routed up or fell back. The judge's own cost appears as the `classification` stage of the turn's cost.
- **A struggling turn** can be moved once to the escalation model before its loop check-in (see "Planning loop
  recovery" above).
- **Limitations** (ADR-028):
  - H's measured rates (4.7% against the pilot's 5% limits) do not establish population rates below 5%;
  - the previous turn's tier is a barely tested signal (#425);
  - the savings depend on the model list;
  - a challenger round on fresh data (round 2, 2026-10-27) kept H: the DSPy judges were more accurate but sent more
    turns to too cheap a model, and with very long turns H's estimated saving against always choosing the complex
    tier was about 6% (`docs/sources/plan-12-4-auto-round2/`).
- **Turn it off:** unset `OPTIMUS_AGENT_MODEL`, or set an exact model ID.

**OpenRouter is the approved default** (`OPTIMUS_LOCAL_GATEWAY_PROVIDER=openrouter`).
Vercel AI Gateway is a future bounded model-endpoint option pending a modest Python transport
check; it is not the Phase 1 search backend. Direct-provider adapters are a separate retirement
lane. Tavily is temporary current-implementation migration configuration only, pending replacement
acceptance and rollback review.

**Retired legacy live harnesses (Plan 12.2 R-4, see #237):** the live Gateway smoke
(`test_gateway_live_smoke.py`), `tests/integration/gateway/test_gateway_live.py` and the release gate's
`--agent-harness` path predate route binding, and an enforced Gateway refuses their unbound requests. The ordinary
chat path is live-verified through `acpx` by Plan 12.2's D1(b) run (#237). The live tiers below remain:
`tests/e2e/acp/test_spawned_agent_live.py` and `python tools/verify_live_agent.py` drive the agent through this
project's own ACP client (process tier), and the `acpx` evidence tools in `tools/` drive it through an independent
client. The `e2e` marker selects tests of both kinds. Live AGENT-mode evidence through `acpx` on the enforced
registry was established on 2026-10-24 by #387 run 5 (main `f4b804f1`): a plan, its approval and a byte-exact EDIT of
a CRLF file; see #387.

Security: bind stays on loopback (`127.0.0.1` by default). Do not expose this service beyond
localhost without adding real TLS first.

Smoke-test the wire contract before pytest live tiers:

```bash
curl -sS http://127.0.0.1:8765/v1/responses \
  -H "Authorization: Bearer <shared-secret>" \
  -H "Content-Type: application/json" \
  -d '{"model":"anthropic/claude-haiku-5.5","input":"Reply with one short word."}'
```

A Gateway that enforces the shipped registry refuses this unbound request with `400 BINDING_REQUIRED` before any
model call. That still confirms it is up and accepted the shared secret (a wrong secret gets `401`); only the
agent's bound requests reach a model.

## Contributor development setup

Use this section for **pytest, coverage, and code changes** inside a repo checkout. It does
**not** satisfy Plan 9.7 operator manual sign-off or IDE `"command": "optimus-agent"` integration
— see [Quick start (operators)](#quick-start-operators) for PATH install and keychain setup.

### Create a virtual environment

Using `uv` (recommended):

```bash
uv sync --all-extras
# Source the environment if not using `uv run`:
# source .venv/bin/activate  # Linux/macOS
# .venv\Scripts\activate     # Windows
```

Using `pip`:

```bash
python -m venv .venv
source .venv/bin/activate   # Linux/macOS/Git Bash
# .venv\Scripts\activate    # Windows PowerShell
pip install -e ".[dev]"
```

### Run tests

Using `uv`:

```bash
uv run pytest
```

Using `pytest` directly (after activating venv):

```bash
pytest
```

See `pyproject.toml` and `AGENTS.md` for the expected stack: `pytest`, `pytest-asyncio`, `pytest-cov`, and `coverage.py`.

## Run The ACP Agent From An IDE

The Optimus ACP agent is a stdio JSON-RPC server. IDEs such as Zed spawn it as an
`agent_servers` child process, exchange Agent Client Protocol messages over
newline-delimited JSON, and keep `session/prompt` pending while the agent emits
`session/update` notifications and outbound `session/request_permission` requests.

### Install the `optimus-agent` command (recommended: `uv tool install`)

IDEs and shells should never need a project-specific `.venv` path or a
`python -m optimus.acp` invocation tied to one checkout. Install the console script as a
`uv`-managed tool instead — `uv` resolves and runs it from its own isolated environment, so
`optimus-agent` works as a plain command from any directory, with no venv to activate:

```bash
uv tool install . --reinstall
```

This builds a wheel from the checkout and installs it non-editably into an isolated
`uv`-managed environment — the same non-editable-install contract Plan 9.9 established and
live-verified with `tools/verify_plan99_noneditable_install.py` (see
`reports/plan-9-9-operator-packaging-evidence.md`). Source edits under `src/` do **not** take
effect until you rerun this command. After changing source or adding/upgrading a dependency in
`pyproject.toml`, reinstall:

```bash
uv tool install . --reinstall
```

Once this project is published, the long-term form of this command will be
`uv tool install optimus-cost-agent` (not yet available).

If `optimus-agent` isn't found after installing, `uv`'s tool bin directory isn't on `PATH` yet:

```bash
uv tool update-shell
```

To remove it: `uv tool uninstall optimus-cost-agent`.

### Required environment

```bash
export OPTIMUS_GATEWAY_URL=http://127.0.0.1:8765
export OPTIMUS_API_KEY=<local-shared-secret>
export OPTIMUS_REDIS_URL=redis://localhost:6379/0
```

The provider credential stays in `.env.gateway` and is passed only to the local Gateway process;
it is never exported into the agent environment.

Redis stores approved plans for replay.

- plan approval expires after 3600 seconds

If approval arrives after expiry, the runtime returns `PLAN_NOT_FOUND_OR_EXPIRED`
and the IDE must ask the user to re-run planning and approve the new plan.

**Plan-text persistence (governance):** stored plan text includes raw file content from
WRITE bodies. This is a deliberate, bounded exception to the project rule against persisting
unparsed source code: the plan store is short-TTL operational approval state (the 3600-second
expiry is the control), keyed by run and plan hash, never indexed or searched by content, and
exact text is required for replay correctness. The exception does not extend to the context
index's Redis (vector/structural index structures), which holds only signatures, summaries
and relative paths, never raw source code. The M3 memory store (ADR-042, ADR-045) is different: it holds
the statements users asked it to remember and agent lessons, in plaintext, and so does its
recovery copy under `.optimus/memory-recovery/` (same-drive, ignored by Git). So do configured backups, in the folder the
user names (possibly a synced cloud folder, whose history Optimus cannot erase), and imported Agent Memory Repo statements
(Plan 12.12).

### Operator runbook (live verification)

Follow the single living sequence in
[Plan 11.6 local live dependencies operator runbook](docs/runbooks/local-live-dependencies.md)
for Redis, local Gateway, optional Phoenix, durable approval, the persistent trust-CLI ceremony,
and consumer / `acpx` terminals. Summary only:

1. Zero-Optimus shell; keychain credentials; durable workspace approval.
2. Bounded smoke (prefer the PATH binary; module form remains valid with the project venv):

```bash
python -m optimus.acp --workspace-root . --check-config --strict
```

   Add Phoenix only via the runbook's documented flag on the equivalent `optimus-agent` invocation.
3. Persistent Gateway terminal + `--no-auto-start` / external-`acpx` consumer terminal per the
   runbook — not one-off container paste commands.
4. Live tiers, in cost order, then operator sign-off (defaults to
   `reports/.verify-live-agent-workspace`):

```bash
pytest -m requires_redis -v
pytest -m requires_gateway -v
pytest -m e2e -v
python tools/verify_live_agent.py
# Or pass an explicit scratch directory:
# python tools/verify_live_agent.py --workspace-root /tmp/optimus-verify-workspace
```

Keep the provider credential in `.env.gateway`; only the local shared secret belongs in the agent
environment when you use file-backed config.

### Config check

Validate credentials, Redis reachability, and TimeSeries support before the IDE spawns the agent:

```bash
optimus-agent --workspace-root . --check-config
optimus-agent --workspace-root . --check-config --strict
```

`--strict` adds a gateway authentication probe in addition to the default Redis and workspace
checks. `optimus-agent --check-config --strict` sends a real model probe and can incur a charge. It is not
an offline verification command. **`--check-config` never spawns the local gateway** — use plain `--check-config` before
first launch with auto-start; use `--strict` only when a gateway is already up.

If you manually stop the gateway or change gateway code (for example add a model pricing
snapshot), restart the gateway process before `--strict` or live runs — the old process does not
reload `pricing.py` from disk. Order: restart gateway → `--check-config --strict` → live work.

To skip auto-starting Redis and the gateway (manage them yourself), pass `--no-auto-start`.

Equivalent from inside a repo checkout without installing the tool (e.g. during development,
with the project venv active): `python -m optimus.acp --workspace-root . --check-config`.

### Launch commands

```bash
optimus-agent --workspace-root .
```

Module-invocation equivalent from inside a repo checkout:

```bash
python -m optimus.acp --workspace-root .
```

If `OPTIMUS_GATEWAY_URL` or `OPTIMUS_API_KEY` is missing, startup fails with:

```text
Set OPTIMUS_GATEWAY_URL and OPTIMUS_API_KEY before launching the Optimus ACP agent (or run `optimus-agent --setup` to configure the local gateway).
```

See **Quick start → Install and configure** for the local auto-start Zed example (no `env` block).

### After upgrading

1. Review the new workspace configuration and approve it personally using
   `optimus-trust --workspace-root <workspace> approve --mode durable`. The approval includes the trusted
   model registry. Old signatures are not copied or converted. Named test-profile/Stage C launches also need
   their own fresh approval; an ordinary approval cannot authorize them.
2. Remove obsolete `OPTIMUS_AGENT_MODEL`/`--model` settings, including `claude-haiku` and `glm-5.2`, to use
   the default. Alternatively select an eligible exact model ID. An ineligible or unknown configured ID refuses
   with migration guidance.
3. Identify the Gateway owned by this launch/workspace before stopping it. Restart that Gateway under the
   reviewed configuration and appropriate fresh approval. A shared Gateway needs coordination with its owner;
   do not stop an unrelated process merely because it listens on port 8765. For a manually managed Gateway,
   use the same workspace and reviewed launch options for approval and
   `optimus-trust --workspace-root <workspace> run-gateway`. No-auto-start users continue managing their
   Gateway themselves.

### Zed prompt paths with parentheses

If Zed cuts off a prompt containing a path like `New folder (2)/w.py`, send the
request using just `w.py` when that filename is unique in the workspace. For
example, type `In w.py change x to 3`. If several eligible files have that name,
use backslashes in the exact workspace-relative path on Windows. For example,
type `In New folder (2)\w.py change x to 3`.

On Windows with Zed 1.33.0, the forward-slash path, the backslash path, and the
unique filename all reached an external agent intact. The original report did
not record its Zed version.
See [issue #746](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/746).

### Zed plan-approval troubleshooting

Plan 9.75 fixed the historical endless-loading defect on 2026-07-10 and verified Cancel plus
Approve/Completed Plan flows in real Zed. If a current session appears stuck, the agent may still
be waiting on **plan approval** (`session/request_permission`) or planning against the gateway;
check the approval UI, workspace root, preflight, and current debug trace rather than treating the
old ACP-shape defect as open. The completed fix and evidence are in
`docs/superpowers/plans/archive/2026-07-09-plan-9-75-zed-hitl-acp-toolcall-permission.md` and
`reports/plan-9-75-zed-hitl-runtime-evidence.md`. Historical symptom analysis and operational
checks (`always_allow_external_agent_tools`, workspace-root `"."`, preflight, and
`verify_live_agent.py`) remain in the Plan 9.6 Zed section.

### Approval handshake

1. The IDE sends `initialize`, creates a workspace session with `session/new`, and
   submits work through `session/prompt`.
2. While planning runs, `session/prompt` stays pending and the agent emits
   `session/update` notifications (for example plan and tool-call updates).
3. When Agent-mode mutation requires approval, the agent sends
   `session/request_permission` with approval `options`, `_meta` containing the
   retained run/plan identity, and the ACP v1 nested `toolCall` object
   (`toolCallId`, `kind`, `status`, `title`, `locations`). Plan 9.75 completed
   this wire-shape correction so IDEs such as Zed can render the approval UI.
4. The IDE shows the plan and replies with the selected approval `optionId`.
   Optimus generates an internal `approval_id` and binds it to the retained
   `plan_hash` when constructing the approval; it does not require Zed to echo
   either value or any other custom approval metadata.
5. The runtime replays the stored plan from Redis and does not call the Gateway
   again for a new plan.
6. If the user cancels the turn, the IDE sends `session/cancel`; the runtime
   resolves the pending `session/prompt` with `stopReason="cancelled"`.

The framed Content-Length transport (`--framed`) refuses at startup while the trusted
model registry is enforced, because it cannot bind requests to that registry. IDE
integrations use the ndjson Agent Client Protocol flow above.

### ACP error responses

| Request outcome | JSON-RPC error | Message and data |
| --- | --- | --- |
| A known, exposed dispatcher method needs a local dependency that is unavailable | `INTERNAL_ERROR` (`-32603`) | `dependency unavailable` with `data.reason` set to `DEPENDENCY_UNAVAILABLE` |
| A valid prompt, mode change or config change refers to an unavailable session | `RESOURCE_NOT_FOUND` (`-32002`) | `unknown session` with no error data. Absent and inaccessible retained sessions receive the same response. |
| A second prompt arrives while the session is executing a turn or serving a usage report | `TURN_BUSY` (`-32913`) | `a turn is already in progress` with no error data. The first request continues to own its result. |
| `session/new` rejects an `mcpServers` entry with a typed `ClientMcpConfigError` | `INVALID_PARAMS` (`-32602`) | `invalid request`. For a rule on the fixed list, `data.reason` is its ID, for example `client_mcp.invalid_url`; otherwise there is no error data ([ADR-062](docs/decisions/ADR-062-client-mcp-definition-rule-id-in-the-answer.md)) |
| A prompt must renew suspended MCP servers and the renewal is refused | `MCP_REOPEN_REFUSED` (`-32912`) | `data.reason` is `mcp_reopen_refused`. A setup failure on the fixed list also sets `data.cause`, and its message says what to do. |

Unknown and policy-disabled methods use `METHOD_NOT_FOUND`. When a
request handler rejects the envelope, it uses `INVALID_REQUEST`. The argument checks in
[ADR-057](docs/decisions/ADR-057-acp-invalid-parameters.md) use `INVALID_PARAMS`, with no error data
except as the table shows. The prompt handler checks session
availability before checking whether the prompt contains usable text. NDJSON returns
`METHOD_NOT_FOUND` for unsupported requests such as `session/load`, regardless of whether
the supplied session is privately retained. A `session/cancel` notification still cancels
existing work through the notification path. [ADR-047](docs/decisions/ADR-047-acp-error-selection-at-request-boundaries.md)
records the scope and code allocation.

### Verify with real Redis

Unit and default integration tests use in-memory fakes. To prove Redis-backed plan
replay works on your machine, start the named Redis dependency using the
[Plan 11.6 local live dependencies operator runbook](docs/runbooks/local-live-dependencies.md)
(default URL `redis://127.0.0.1:6379/0`, image `redis:8`), then run:

```bash
export OPTIMUS_REDIS_URL=redis://127.0.0.1:6379/0
pytest -m requires_redis tests/integration/agent/test_redis_live_agent.py tests/integration/acp/test_bootstrap_live_redis.py tests/integration/acp/test_server_stream_live_redis.py -v
# Default uses reports/.verify-live-agent-workspace (gitignored scratch dir).
python tools/verify_live_agent.py
```

Without Redis, `requires_redis` tests are deselected by default (`pyproject.toml` addopts). When you
explicitly select a live tier (`pytest -m requires_redis`) and the environment is broken, fixtures
call `pytest.fail()` with the operator action message — silent skips are forbidden.
The smoke script exits non-zero when Redis is unreachable or approval replay fails.
PR CI runs this tier as the last step of the `static-checks` job, against a Redis 8
service container; `tests/integration/acp/test_local_redis_attach_live.py` (it starts its own Docker
containers) stays local-only.

## Development worktrees

Multiple humans and coding agents may work in parallel. Each contributor uses a **dedicated worktree** and **named branch**—see [CONTRIBUTING.md](CONTRIBUTING.md) for full rules.

| Item | Convention | Example |
|------|------------|---------|
| Branch | `<actor>/<id>/<slug>` | `human/vibhanshu/phase-1-acp-server` |
| Worktree directory | `../optimus-cost-agent-wt-<id>` | `../optimus-cost-agent-wt-vibhanshu` |

```bash
git fetch origin
git switch main
git pull --ff-only origin main

git worktree add -b human/vibhanshu/phase-1-acp-server \
  ../optimus-cost-agent-wt-vibhanshu \
  main
```

Need a second checkout? Use a suffixed path such as `../optimus-cost-agent-wt-vibhanshu-phase-2`.

**Commits:** only push from your branch when tests pass (TDD required for agents; preferred for humans).

## Repository layout

```
optimus-cost-agent/
├── AGENTS.md          # Standards and rules for coding agents
├── CONTRIBUTING.md    # Worktrees, branches, TDD, and PR workflow
├── docs/              # Architecture, LLD, Test Strategy (authoritative)
├── pyproject.toml     # Python project metadata
└── LICENSE            # MIT
```

## Documentation

| Document | Purpose |
|----------|---------|
| [docs/README.md](docs/README.md) | Index of every current document; older versions are in each folder's `archive/` |
| [docs/Optimus-Cost-Agent-Architecture-v2.28.pdf](docs/Optimus-Cost-Agent-Architecture-v2.28.pdf) | High-level design. v2.28 summarizes the independent dependency audit and required checks (§§12–13, #922). v2.27 describes the split CI check (§12, #831); v2.26 adds the Agent-mode answer to the Auto recovery escalation (§14.8, #512); cost-savings report and its durable accounting source at `a88fde8`; earlier scoped pins retained; Plans 12.10 to 12.13's memory (M1, M3 including backups and import, M2a `/why` and ranked ambiguity) not yet covered: see ADR-037 to ADR-046 and Plans 12.12 and 12.13 |
| [docs/Optimus-Cost-Agent-LLD-v2.52.pdf](docs/Optimus-Cost-Agent-LLD-v2.52.pdf) | Low-level design; v2.52 (#722) states the quoted form for directive paths that hold a space (§4B.1, §4B.3); v2.51 (#841) corrects only the §4A Plan/Chat WEB permission matrix to match the mode guard (Plan/Chat No; Agent Yes with existing controls); v2.50 (#512) adds the Agent-mode answer form and settlement (§4B.1, §13.11.1, §13.11.3); v2.49 (#576) corrects the EDIT failure lifecycle (§4B.5); usage-report route, ACP commands, accounting ownership and reference/snapshot contracts at `a88fde8`; Plans 12.10 to 12.13's memory (M1, M3 including backups and import, M2a `/why` and ranked ambiguity) not yet covered: see ADR-037 to ADR-046 and Plans 12.12 and 12.13 |
| [docs/Optimus-Cost-Agent-Test-Strategy-v1.13.pdf](docs/Optimus-Cost-Agent-Test-Strategy-v1.13.pdf) | Testing approach. v1.13 records the independent audit and its dated CI evidence (§8A, §16.3, #922). v1.12 describes the split CI check and its measured run times (§8A, §16.2, #831); real Postgres report tier and Plan 12.9's qualified evidence, preserving failed Windows and separately successful Linux PR/main gates |
| [docs/Optimus-Cost-Agent-Agent-Execution-Guardrails-and-Workflow-Strategy-v1.5.pdf](docs/Optimus-Cost-Agent-Agent-Execution-Guardrails-and-Workflow-Strategy-v1.5.pdf) | Execution guardrails |
| [AGENTS.md](AGENTS.md) | Agent behavior, logging, safety, and testing gates |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Human and agent contribution workflow |
| [plan backlog](docs/superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md) | Transitional register of work not yet moved to a GitHub issue (`Moved` rows link their issues; it takes no new work entries); the flat `plans/archive/` holds terminal history |

If HLD, LLD, and Test Strategy conflict, pause and resolve before implementing.

Archived Markdown normally preserves its committed bytes. A relative-link repair is permitted
only when the executable relocation-equivalence test proves that the approved source Git blob,
after exact registered substitutions, equals the new committed blob. Evidence artifacts, seals,
and custody records remain byte-immutable even when their historical paths are stale.

## Contributing

1. Read [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md).
2. Branch from latest `main` into your worktree.
3. Use TDD (required for agents).
4. Open a PR from your `human/*` or `agent/*` branch.

## License

[MIT](LICENSE) — Copyright (c) 2026 vibhanshu-agarwal
