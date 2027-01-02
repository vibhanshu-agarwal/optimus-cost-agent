# Plan 11.6 — Local live dependencies operator runbook

> **Authority:** [Plan 11.6](../superpowers/plans/archive/2026-07-29-plan-11-6-p11-5-fu-2-local-startup-consolidation.md).
> This is the **single** living operator sequence for Redis, local Gateway, and local Phoenix.
> Competing README/`docker run` launcher instructions are retired; presence tests reject them.

**Parent:** [Plan 11.5 deferred follow-up `P11.5-FU-2`](../superpowers/plans/2026-07-23-consolidated-deferred-followups-backlog.md)

---

## What this runbook proves

| Path | Credential policy | Dependency lifetime |
|------|-------------------|---------------------|
| **Persistent Gateway terminal** | Keychain / `.env.gateway` via `optimus-trust` | Foreground `run-gateway --with-local-phoenix` owns Gateway + Phoenix for the session |
| **Consumer terminal** | Zero Optimus shell vars required | `optimus-agent --no-auto-start` or external `acpx` against the persistent Gateway |
| **Bounded auto-start smoke** | Zero Optimus shell vars; durable approval required | Named Redis (+ optional Phoenix) persists; Gateway is started by `optimus-agent --check-config --strict` and cleaned up on exit |

No local provider keys. No agent-shell OTLP/Phoenix variables. Gateway-only OTLP when Phoenix is opted in.

---

## 1. Checkout and PATH provenance

Use the checkout that owns the branch under test (primary clone or this worktree). Reinstall the PATH binary from that checkout so `where.exe optimus-agent` / `where.exe optimus-trust` resolve to it:

```powershell
uv tool install . --reinstall
uv tool update-shell
where.exe optimus-agent
where.exe optimus-trust
```

Open a **new** terminal after install. Reject `.venv\Scripts\…` and stale `~\.local\bin` shims.

---

## 2. Zero-Optimus-shell precondition

In every terminal used below, clear inherited Optimus names for the command scope:

```powershell
Get-ChildItem Env:OPTIMUS_* | Remove-Item
```

Confirm none remain:

```powershell
Get-ChildItem Env:OPTIMUS_*
```

**No repo-root `.env` is required** for the agent path once keychain credentials and durable approval exist. Do not export `OTEL_EXPORTER_OTLP_ENDPOINT` into the agent shell.

---

## 3. Keychain credentials

```powershell
optimus-trust setup-credentials
```

Store the OpenRouter provider key and local shared secret in the OS keychain (or keep them in the operator config-root `.env.gateway` / checkout `.env.gateway` as data for `run-gateway` — never `source`d into the interactive shell).

---

## 4. Durable workspace approval

```powershell
optimus-trust --workspace-root . approve --mode durable
```

Authoring requires an interactive TTY. Inspect without secrets:

```powershell
optimus-trust --workspace-root . inspect
```

---

## 5. Bounded session-bound smoke (Redis + Gateway, optional Phoenix)

From a zero-Optimus shell with approval present:

```powershell
optimus-agent --workspace-root . --check-config --strict
```

With local Phoenix for live evidence:

```powershell
optimus-agent --workspace-root . --check-config --strict --with-local-phoenix
```

Expected: exit 0; named containers `optimus-redis` (`redis:8`) and, when opted in, `optimus-phoenix` (`arizephoenix/phoenix:latest`); Gateway auth probe succeeds; no provider key or OTLP endpoint appears in agent output. This path **starts and stops** session-bound Gateway (and does not leave a persistent Gateway for consumers).

---

## 6. Persistent Gateway / Phoenix terminal + consumer terminal

**Terminal A — persistent ceremony (blocks until Ctrl-C):**

```powershell
optimus-trust --workspace-root . run-gateway --with-local-phoenix
```

This foreground process:

- parses checkout `.env.gateway` as untrusted key=value data (never `source`d);
- optionally ensures `optimus-phoenix` and injects `OTEL_EXPORTER_OTLP_ENDPOINT` into the **Gateway child only**;
  at launch (#481) that endpoint is exported only when a local Docker engine holds exactly `127.0.0.1:6006` for a
  running `optimus-phoenix` with the expected image. A healthy answer from anything else refuses with
  `PHOENIX_IDENTITY_UNCONFIRMED`, and Optimus never stops, deletes or changes what is listening. The check runs at
  launch only: if the container later stops and something else takes the port, traces go there until relaunch;
- keeps the Gateway alive until you stop the terminal.

**Terminal B — consumer (zero Optimus shell vars):**

```powershell
optimus-agent --workspace-root . --no-auto-start
```

Or drive the same agent with an independently authored external `acpx` client whose agent command includes `optimus-agent --no-auto-start`. Do not start a second Gateway from Terminal B.

**Sharing a Gateway ([ADR-036](../decisions/ADR-036-local-gateway-attach-identity.md)):** an agent reuses a listening Gateway only if it proves the same configuration: upstream, credentials, model registry, composition, accounting and tool settings. Two workspaces with the same configuration share one. If the initial check fails, the launch opens a diagnostic Agent Panel. Each prompt shows the refusal (`GATEWAY_CONFIGURATION_MISMATCH`, `GATEWAY_KEY_REJECTED` or `GATEWAY_IDENTITY_UNCONFIRMED`) without sending a model request. Coordinate with the listener's owner or approve a separate `OPTIMUS_GATEWAY_URL` for this agent, then relaunch. The refusal is also recorded in the launch workspace's `.optimus/local-gateway.log` when writable. `run-gateway` reads this workspace's `.env.gateway` and an agent reads its operator config root's, so keep tool settings the same in both.

**If a shared Gateway disappears during a running session:** restore a compatible Gateway at the approved URL, then send a new prompt. The agent reauthenticates the listener before new model work. Earlier prompts stay stopped. The borrower leaves the listener and its shutdown with the owner.

**Auto mode (opt-in, Plan 12.4):** when the agent's environment sets `OPTIMUS_AGENT_MODEL=auto` (for example in the IDE's agent server settings), start Terminal A with `run-gateway --with-local-phoenix --auto`, under a durable approval made with that setting in place. An ordinary Gateway refuses an Auto agent's calls (`REGISTRY_HASH_MISMATCH`), and the reverse also holds. See `README.md`, "Auto mode".

---

## 7. Real evidence commands

With Terminal A still alive, from Terminal B (or a third shell) supply only the fixture variables each live tier already documents (`OPTIMUS_REDIS_URL`, one-key Gateway URL/API key, Phoenix query/OTLP values for direct Phoenix tests). Those are regression-fixture inputs, not proof that the agent needs shell variables for normal operation.

```powershell
uv run --frozen pytest tests/integration/agent/test_redis_live_agent.py -m requires_redis -q
uv run --frozen pytest tests/integration/telemetry/test_phoenix_live.py -m requires_phoenix -q
```

The legacy live Gateway harnesses (`test_gateway_live.py` and `test_gateway_live_smoke.py`) were retired by Plan 12.2 R-4 (see #237): they predate route binding, and an enforced Gateway refuses their unbound requests. The ordinary chat path is live-verified through `acpx` by Plan 12.2's D1(b) run (#237). The remaining live agent tiers are the process tier (`tests/e2e/acp/test_spawned_agent_live.py` and `python tools/verify_live_agent.py`, which drive the agent through this project's own ACP client) and the independent-client `acpx` tools, such as the one below; the `e2e` marker selects tests of both kinds. Live AGENT-mode evidence through `acpx` on the enforced registry was established on 2026-10-24 by #387 run 5 (main `f4b804f1`): a plan, its approval and a byte-exact EDIT of a CRLF file; see #387.

**Which acpx (#748 step 6).** Maintained `acpx` tools use the project's pinned acpx, not a global install. The pin is `tests/fixtures/acp_scenarios/package.json` and its lockfile; the #748 scenario suite drives the same install. These tools are the evidence collector, the redaction gate, the Plan 9.96 and Plan 11.5 runners, and Plan 9.9's `--live` check. Install the pin once per worktree:

```powershell
npm ci --ignore-scripts --prefix tests/fixtures/acp_scenarios
```

The ordinary durable route runs `dist/cli.js` on Node.js. It writes the agent's arguments to an exclusive, per-run `.acpxrc.json` in the workspace and removes that file afterward. An existing configuration causes that route to refuse the run.

With an approved one-shot handle ([ADR-072](../decisions/ADR-072-one-shot-launch-handles.md)), the collector and redaction gate accept `--launch-approval-id`. An elevated Plan 9.96 driven session accepts `--diagnostic-grant-id` with its `--launch-session-id`. The redaction and Plan 9.96 parents require durable authorization. These sessions use the pinned `acpx/runtime` with a private pipe and an in-memory session. Use a trusted native Node executable on PATH that works with the runner's clean environment. On Windows, the one-shot route requires a native agent executable and launches the installed Optimus entry point directly for the redaction and Plan 9.96 runners. To upgrade acpx, change the pin and lockfile, run `npm ci`, then rerun the #748 scenario suite, a CLI smoke test and the one-shot runtime tests before merging.

The global install on `PATH` stays at acpx 0.12.0, and nothing maintained uses it. Tools frozen with evidence recorded against it keep resolving it from `PATH`: FU-9, FU-10, Plan 12.10 M1 scale, the Plan 11.24 probe, the Plan 9.87 / 9.88 capture runners and the stage C runbook. Do not upgrade it. If it is lost, `npm install -g acpx@0.12.0` restores the version. Whether that reproduces the file hashes a frozen check pins is unverified.

### Windows upstream ACP conformance baseline (#767)

The #748 scenario suite has an opt-in Windows test for upstream acpx's `acp-core-v1` profile. It runs 14 protocol cases against the real Optimus process and its loopback Gateway. The Gateway's fixture upstream only returns HTTP 500, so the result covers protocol interoperability under provider refusal. No provider account or paid call is needed.

Prepare a dedicated acpx clone. The `v0.23.0` pin uses Node.js 22.13.0 or later and pnpm 11.28.12. Start with a clean checkout and retain the successful dependency install command, version and output with the raw run evidence.

```powershell
$upstream = Join-Path $PWD 'tmp/acpx-conformance'
$patch = (Resolve-Path 'tests/fixtures/acp_scenarios/acpx-v0.23.0-windows-budgets.patch').Path
git clone -c core.autocrlf=false --no-checkout https://github.com/openclaw/acpx.git $upstream
git -C $upstream checkout --detach 24efec9bd23d63bcbe675a35a92cdc1d6c67c51c
git -C $upstream status --short --untracked-files=all
git -C $upstream apply --check $patch
git -C $upstream apply $patch
pnpm --version
pnpm --dir $upstream install --frozen-lockfile --ignore-scripts
```

The approved patch raises the process snapshot budget from 1 to 5 seconds and the adapter cleanup budget from 8 to 30 seconds. It preserves the upstream 10-second startup limit and the process ownership checks. The test verifies the pinned commit, both Git blob IDs, the exact working-tree status and the installed lockfile before and after the run. The regular npm-installed scenario client and this conformance runner have independent installs.

Start from a clean, committed Optimus checkout. Use the worktree's locked `.venv`, a trusted native `node.exe` on `PATH`, the local `optimus-redis` container and one operator-approved plain #748 slot with an empty Redis database and free Gateway and stub ports. The slot's pinned `PATH` must resolve the local Docker CLI. For a stale approval or launcher, regenerate the slot scripts with `.venv/Scripts/python.exe -m tests.support.acp_suite_slot scripts <slot-folder>` and have the operator approve the existing slot from an interactive terminal.

```powershell
$env:TEST_ACPX_CONFORMANCE_CHECKOUT = (Resolve-Path $upstream).Path
$env:TEST_ACP_SUITE_SLOT = '<approved plain slot folder>'
& .venv/Scripts/python.exe -m pytest -o addopts= -q -s tests/e2e/acp/test_acpx_conformance.py::test_acp_core_v1_on_approved_plain_slot
```

The test holds the slot lease through teardown and records one attempt under the slot's `runs/conformance-*` directory. Its summary records the report SHA-256, source identities, containment and Redis cleanup, stub request count, case durations and estimated time to `initialize` arrival. The estimate uses the report start and prior case durations. The upstream runner remains the authority on its startup limit. A passing attempt needs runner exit 0, all 14 unique cases passing, only HTTP 500 stub traffic, both process jobs empty, released ports, an empty slot database, a validated session in the Optimus trace and unchanged source and install provenance. The gate refuses a dirty Optimus checkout before launch.

Keep `report.json`, raw logs and traces in approved private storage. Use the sanitized `summary.json` facts and digests for the repository-visible record. This baseline qualifies the approved Windows patch and the named ACP profile under provider refusal.

External `acpx` cost-observability capture (independent-client tier; a separate consolidated-launcher exercise that opts into Phoenix itself):

```powershell
uv run --frozen python tools/run_plan115_acpx_cost_obs_evidence.py --workspace . --task "Return a one-sentence cost-observability smoke result." --report reports/plan-11-6-local-startup-acpx-evidence.md
```

Stop Terminal A with Ctrl-C only after Gateway / `acpx` / direct-client evidence is collected.

---

## 8. Named containers, health URLs, lifetime distinction

| Dependency | Name | Image | Health / reference |
|------------|------|-------|--------------------|
| Redis | `optimus-redis` | `redis:8` | `redis://127.0.0.1:6379/0` |
| Phoenix | `optimus-phoenix` | `arizephoenix/phoenix:latest` | UI `http://127.0.0.1:6006`, OTLP `http://127.0.0.1:6006/v1/traces`, `/healthz` |
| Gateway | local `optimus_gateway` child | n/a | `http://127.0.0.1:8765` (persistent via Terminal A; session-bound under strict check-config) |

**Persistent `run-gateway` lifetime** keeps Gateway (and Phoenix when opted in) until Ctrl-C.
**Session-bound agent auto-start** starts Redis (+ optional Phoenix) + Gateway for that process and cleans Gateway up on exit. Use Terminal A when live Gateway consumers need a long-lived peer.

If the agent reports `GATEWAY_CHILD_EXITED_EARLY`, open the workspace's `.optimus/local-gateway.log`, correct the startup error,
and restart the agent. Prompts in the diagnostic panel explain the failure without running models or tools. A strict
configuration check prints the reason and exits 2. If a shared listener disappears during an already running session,
restore the compatible listener and send a new prompt. [ADR-063](../decisions/ADR-063-diagnostic-host-after-early-gateway-exit.md)

---

## 9. A Redis already listening must prove it is this setup's (#480)

When a loopback `OPTIMUS_REDIS_URL` is already reachable, on the default port or any other, Optimus reuses it only when
it is the `optimus-redis` container itself: the `run_id` the listener reports (a random value per server start) equals
the one read inside the container with `docker exec optimus-redis redis-cli INFO server`. Both reads are read-only. A
launch with `--no-auto-start`, which starts nothing, checks the same way, and so does a launch that has just started the
container.

Anything else, including a native Redis, a different container, or any listener when Docker is not available, refuses
with `REDIS_IDENTITY_UNCONFIRMED`. The Agent Panel shows the reason on the first prompt, and `--check-config` prints it
and exits 2. `OPTIMUS_REDIS_URL` carries no credentials, so a native Redis has nothing it could prove itself with.

**Optimus never stops, deletes or changes the listener it refused.**

---

## 10. Non-destructive recovery

If you see `REDIS_IDENTITY_UNCONFIRMED` (or a Phoenix port/image conflict):

1. Stop or reconfigure the unrelated service **yourself**, so Optimus can start `optimus-redis` there, then retry; or
2. Set `OPTIMUS_REDIS_URL` to the port `optimus-redis` publishes, re-run durable approval, and retry.

Do not ask Optimus to kill foreign containers.

---

## 11. Restore shell-only test variables

After live pytest / evidence shells:

```powershell
Get-ChildItem Env:OPTIMUS_* | Remove-Item
Get-ChildItem Env:PHOENIX_* | Remove-Item -ErrorAction SilentlyContinue
Get-ChildItem Env:OTEL_* | Remove-Item -ErrorAction SilentlyContinue
```

Restore any renamed `.env` / operator `.env.gateway` backups only if you moved them aside for a zero-env proof.

---

## 12. WSL2 Linux/CI-parity gates

Run Linux/CI-parity gates from a **native WSL clone on the WSL ext4 filesystem**, such as
`~/src/optimus-cost-agent`. Do not use a Windows-created linked worktree under `/mnt/d` for those
gates: its Windows `gitdir: D:/...` pointer cannot be interpreted by native `/usr/bin/git` and
invalidates POSIX Git evidence.

```bash
git clone --branch main --single-branch https://github.com/vibhanshu-agarwal/optimus-cost-agent.git ~/src/optimus-cost-agent
cd ~/src/optimus-cost-agent
git rev-parse HEAD
git rev-parse origin/main
command -v git                 # expected: /usr/bin/git
uv sync --frozen --extra dev   # native clone creates its own .venv
uv run pytest tests/unit -q
```

Do not set `UV_PROJECT_ENVIRONMENT` for the native clone unless a task explicitly needs a different
Linux environment: its local `.venv` is isolated from Windows by construction. The verified
`P11-FU-17` proof used this configuration and passed the full unit suite, including the two
Git-calling pool-hygiene assertions, with unchanged tests.

Reject these alternatives for Linux-parity gates:

- A PATH override to Windows `git.exe` makes the suite pass by changing the Git implementation
  under test, so it is not POSIX/CI-parity evidence and incurs WSL/Windows boundary overhead.
- A WSL-created linked worktree remains on `drvfs` and places mixed-path administrative metadata
  in the shared `.git`, creating a different cross-platform administrative hazard.

If a temporary diagnostic must run from a mounted Windows worktree, it is not Linux-parity proof and
must isolate dependencies explicitly:

```bash
export UV_PROJECT_ENVIRONMENT=/tmp/<task>-venv
uv sync --frozen --extra dev
uv run pytest tests/unit -q
```

This exception protects the Windows `.venv`; return to the native clone for the authoritative gate.

---

## Quick reference

| Goal | Command |
|------|---------|
| Credentials | `optimus-trust setup-credentials` |
| Approve workspace | `optimus-trust --workspace-root . approve --mode durable` |
| Bounded smoke | `optimus-agent --workspace-root . --check-config --strict [--with-local-phoenix]` |
| Persistent Gateway+Phoenix | `optimus-trust --workspace-root . run-gateway --with-local-phoenix` |
| Consumer agent | `optimus-agent --workspace-root . --no-auto-start` |
