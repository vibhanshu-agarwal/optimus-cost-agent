# Contributing to Optimus Cost Agent

Thank you for contributing. This project is designed for **parallel work by multiple
human developers and multiple coding agents**. Follow these rules to avoid branch
collisions, lost work, and accidental commits to the wrong tree.

## Before You Start

1. Read `AGENTS.md` for project standards, safety rules, and agent behavior.
2. Treat `docs/` (HLD, LLD, Test Strategy) as authoritative for design decisions.
3. Confirm tooling from repository files (`pyproject.toml`, CI config when present).
4. Never commit secrets. Local credentials are limited to `OPTIMUS_GATEWAY_URL` and
   `OPTIMUS_API_KEY`.

## Git Worktrees and Branches (Required)

Each contributor—human or agent—works in a **dedicated git worktree** on a **dedicated
branch**. Do not share a worktree across people or agents, and do not stack feature
branches on other feature branches.

### Branch naming

```
<actor>/<id>/<slug>
```

| Segment | Values | Example |
|---------|--------|---------|
| `actor` | `human` or `agent` | `human` |
| `id` | Short lowercase identifier: GitHub username, agent name, or machine slug | `vibhanshu`, `cursor`, `claude` |
| `slug` | Kebab-case task description (3–6 words) | `phase-1-acp-server` |

**Examples**

- `human/vibhanshu/phase-1-acp-server`
- `human/alice/gateway-usage-parser`
- `agent/cursor/cost-persistence-store`
- `agent/claude/mutation-guard-tests`

### Worktree path

Create worktrees as **sibling directories** next to the main clone (never inside the
repository working tree). Name the directory after the contributor id:

```
../optimus-cost-agent-wt-<id>
```

| Contributor | `id` example | Worktree path |
|-------------|--------------|---------------|
| Human developer | GitHub username | `../optimus-cost-agent-wt-vibhanshu` |
| Coding agent | Agent name | `../optimus-cost-agent-wt-cursor` |

**Multiple worktrees** — If you need more than one checkout at a time (e.g. two tasks
in parallel), add a disambiguating suffix:

```
../optimus-cost-agent-wt-<id>-<suffix>
```

Examples: `../optimus-cost-agent-wt-vibhanshu-phase-1`, `../optimus-cost-agent-wt-cursor-2`

Each worktree still uses its own branch (`<actor>/<id>/<slug>`). Do not share a
worktree across people or agents.

### Create a worktree

Always branch from the latest `main`:

```bash
git fetch origin
git switch main
git pull --ff-only origin main

git worktree add -b <actor>/<id>/<slug> \
  ../optimus-cost-agent-wt-<id> \
  main
```

For an additional parallel checkout:

```bash
git worktree add -b <actor>/<id>/<other-slug> \
  ../optimus-cost-agent-wt-<id>-<suffix> \
  main
```

### One branch per task

- **One active branch per task** in a given worktree. If scope changes materially, open a new
  branch (and worktree if you need a parallel checkout).
- **Do not** check out someone else's branch in your primary clone while they are
  actively using its worktree.
- **Remove** worktrees when the branch is merged or abandoned:

```bash
git worktree remove ../optimus-cost-agent-wt-<id>
git branch -d <actor>/<id>/<slug>    # after merge
git worktree prune
```

### Coordinating parallel work

- Announce or document ownership of areas (e.g. in the PR description or issue) when
  multiple branches may touch related modules.
- Rebase or merge `main` into your branch before opening a PR; resolve drift
  intentionally—do not force-push to `main`.
- Agents must ask at task start whether to create a new worktree and branch (see
  `AGENTS.md`).

### Changed-file Python formatting

Install the index-based Ruff formatter hook for commits and automatic merges:

```bash
uv run --frozen --no-sync pre-commit install --hook-type pre-commit --hook-type pre-merge-commit
```

Installing the pre-merge-commit hook also runs all configured hooks without a
stage restriction on automatic merges, including the commit-profile tests.

When a feature branch merges main, the local hook compares the merge index
with the feature branch's current HEAD. Incoming files from main can be
selected and may need formatting before the merge can be committed.

Stage the files you intend to commit, then check those exact staged bytes and
configuration:

```bash
uv run --frozen --no-sync python tools/check_ruff_format.py
```

If Ruff flags files, format the relevant working-tree paths and stage them
again. Use explicit paths with `--force-exclude` to respect protected files:

```bash
uv run --frozen --no-sync ruff format --force-exclude -- <paths>
```

The checker covers changed, surviving tracked `.py` and `.pyi` files under
`src/`, `tests/`, and `tools/`. It honors the effective Git index for partial
commits and leaves existing unstaged edits alone. On pull requests, Guardrails
checks the exact PR head against its merge base using the head's configuration.
The other Guardrails checks use the event checkout.

### Parallel test runs

Follow [Parallel tests and evidence attribution](AGENTS.md#parallel-tests-and-evidence-attribution)
and the [Plan 11.28 governing design](docs/superpowers/specs/2026-10-02-plan-11-28-parallel-local-test-context-design.md).
Use separate worktrees and environments for concurrent coverage-producing commands, with
one coverage writer per worktree, including commit hooks. Preserve the current live-registry
holds; these examples do not release workflow activation or cleanup.

Prepare each worktree's environment before starting measured runs. Native Windows and
WSL/Linux use separate environments; do not sync or replace an environment while its tests run:

```bash
uv sync --frozen --extra dev
```

From that worktree, use its prepared environment without another sync. The canonical product
coverage gate runs the one full default selection, measuring every configured product package,
and decides each floor on that dataset: the Optimus product group, Context Engine and model policy
at 80 % with coverage's own precision-0 comparison (79.5 % compares as 80 %); Evidence Handoff and
the aggregate are reported, not enforced. It also exports the same dataset as coverage JSON:

```bash
uv run --no-sync python tools/check_product_coverage.py --run-full-suite --groups tools/product-coverage-groups.json --report-json tmp/coverage/product-coverage-report.json --coverage-json tmp/coverage/coverage.json
```

Then check that export's full-run validity; it decides no floor and runs no second suite. It
binds the export to the gate's report and to exactly one full default session of this clean
checkout (or the verified `--run-record` you name), and fails closed on unknown packages, missing
rows, stale data or an unidentified or dirty run:

```bash
uv run --no-sync python -m tools.testing.coverage_products validate --coverage-json tmp/coverage/coverage.json --gate-report tmp/coverage/product-coverage-report.json
```

The commit hook (`optimus-check: pytest-coverage`) runs the tests that this commit's staged
changes select, coverage-free, with a bounded broad fallback for configuration and unmapped
changes: `python -m tools.testing.run_profile --profile commit`. Use `--profile quick` for the
working tree against HEAD while developing. Checkpoints run
`python -m tools.testing.run_profile --profile checkpoint --base <recorded SHA>`. CI runs the full
suite with coverage and the product gates.

For a focused run that must not write coverage, for example:

```bash
uv run --no-sync pytest --no-cov tests/unit/tools/test_run_context.py
```

The focused example does not satisfy a required coverage gate. Keep the repository's normal
configuration and marker selection; do not clear `addopts` merely to run a focused subset.

**Keep the full failure text.** Never filter a run's only copy of its output. Pytest prints each
failure's traceback once, so `tail`, `Select-Object -Last` or a search on the live output can drop
the one traceback that explains a failure (#741). Write everything to a kept file, save the exit
status, then read back only the end. Set `LOG` to a new file outside the worktree for each run.

```bash
status=0
uv run --no-sync python -m pytest -q --no-cov -o verbosity_assertions=2 tests/unit/tools/test_run_context.py > "$LOG" 2>&1 || status=$?
tail -n 30 "$LOG"; echo "pytest exit: $status"
```

```powershell
$env:PYTEST_LOG = $LOG
cmd /d /v:off /c 'uv run --no-sync python -m pytest -q --no-cov -o verbosity_assertions=2 tests/unit/tools/test_run_context.py > "%PYTEST_LOG%" 2>&1'
$status = $LASTEXITCODE; Get-Content -LiteralPath $LOG -Tail 30; "pytest exit: $status"
```

`cmd` is there because Windows PowerShell can stop at a program's first error-stream line when
it redirects that stream itself. `verbosity_assertions=2` is needed with `-q`, which otherwise
shortens compared values. Leave `--tb` at its default. Name the log file wherever the result is
reported. The same applies to `tools.testing.run_profile`: its test sessions write failure text only
to the console. Briefs for local test runs carry this command.

Record these identities before and after each reviewed run, alongside its exact command,
platform/environment, exit status, output and run-context records:

```bash
git rev-parse --show-toplevel
git branch --show-current
git rev-parse HEAD
git status --porcelain=v1 --untracked-files=all
```

Keep the measured acceptance checkout unchanged and check the emitted context mode,
protection/native validity and evidence completeness. A passing pytest exit alone is insufficient.
Archive and hash required evidence before temporary run-record retention or authorized cleanup
can remove it. Follow the shared rules for provisional dirty-tree evidence, skips, UNKNOWN
observations and weaker WSL/Linux capabilities.

## Test-Driven Development and Commits

### Agents

- **TDD is required.** Write or update failing tests before production code, then implement until the suite passes.
- **Commit only when tests pass** on your dedicated branch. Do not commit broken or untested changes.
- Use the branch naming convention from the examples above, for example:
  - `agent/cursor/cost-persistence-store`
  - `agent/claude/mutation-guard-tests`

### Humans

- **TDD is preferred** but not mandatory. When skipping TDD, document the rationale in the PR.
- **Commit only when tests pass** on your dedicated branch before pushing or opening a PR.
- Use the branch naming convention from the examples above, for example:
  - `human/vibhanshu/phase-1-acp-server`
  - `human/alice/gateway-usage-parser`

Run the narrowest relevant test set for your change (for example `pytest tests/unit/test_foo.py`).
Use `pytest`, `pytest-asyncio`, and `pytest-cov` as defined in `pyproject.toml` and `AGENTS.md`.

## Development Workflow

1. **Spec first** — For features and architectural changes: requirements, design,
   tasks, then implementation. Pause if HLD, LLD, and Test Strategy conflict.
2. **Plan before code** — Present an implementation plan and get approval before
   mutating the tree (especially for agents in Agent mode).
3. **Small PRs** — Prefer focused changesets that are easy to review and revert.
4. **Tests** — See [Test-Driven Development and Commits](#test-driven-development-and-commits). Maintain at least 80%
   aggregate Python production-code coverage; do not regress safety-critical modules.
5. **No `--no-verify`** — Unless explicitly approved with a documented reason.

## Pull Requests

- Target `main` only from your named `human/*` or `agent/*` branch.
- Include: what changed, why, how to test, and any spec/doc references.
- Ensure CI-relevant tests pass locally for affected areas before requesting review.
- Do not merge your own PR without review when another maintainer is available.

### What CI runs on a pull request

The required `clean-environment-recheck` check in Guardrails passes only when
`dependency-audit`, `static-checks` and every job required by the chosen route
succeed. The audit and static jobs run independently on every pull request,
including documentary pull requests, and every push to `main`.
[ADR-052](docs/decisions/ADR-052-parallel-ci-jobs-and-documentary-route.md) and
[ADR-065](docs/decisions/ADR-065-independent-dependency-audit-and-static-results.md)
record the workflow decisions.

The static job can install project dependencies while the audit is pending or
when it fails. An unexcepted advisory, scanner error or missing audit success
blocks the required check. A static failure also blocks it. Check both job logs
for independent failures and record advisory triage on the owning issue with a
target of one working day from detection.

The `route` job chooses one of two routes with the rules in the base commit's
`tools/ci_route.py`, so a pull request cannot change the rules it is judged by.
Anything the rules do not positively admit, and any classifier error, is the full route.

| Route | When | Test jobs |
|---|---|---|
| Documentary | Every changed file is a document the rules admit: a modified `README.md` or `CONTRIBUTING.md`, one of the other standing documents the rules list, or a Markdown file under `docs/` or `reports/` that no tracked non-Markdown file outside the documentary tests names | `documentary-tests`: the document tests and the `gates` profile |
| Full | Everything else, including any change under `src/`, `tests/`, `tools/` or `.github/` | `product-tests` (two shards, with coverage), `product-coverage` (decides the coverage floors once, on the combined shards) and `tool-tests` (three shards, no coverage) |

A push to `main` always takes the full route.

To run locally what a job runs:

```bash
python tools/ci_route.py tests                          # the documentary route's test arguments
uv run python -m pytest --no-cov -q --profile gates     # the gates profile
uv run python -m pytest --no-cov -q --ci-job=tools-1    # one tool shard
```

## Commit Messages

Use clear, imperative subjects focused on **why**:

```
Add gateway usage parser for billing_units normalization.

Parse provider usage from gateway response fields instead of post-hoc estimates.
```

## Questions

Open an issue or discuss in the PR if design docs are unclear or parallel work might
conflict. When in doubt, branch from `main` in a new worktree rather than sharing
trees.
