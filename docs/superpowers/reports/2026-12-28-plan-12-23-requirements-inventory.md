# Plan 12.23 requirements inventory

File: docs/superpowers/reports/2026-12-28-plan-12-23-requirements-inventory.md

The PDF text was read and the four SHA-256 hashes computed at the pinned review checkout, `06d5136ee8ee9f04fed5fc4aa7f43cee7ea3ffe1`. Claude inserts this inventory's final SHA-256 in the plan before seeking approval.

| Authority | File under `docs/` | SHA-256 |
|---|---|---|
| A, Architecture v2.28 | `Optimus-Cost-Agent-Architecture-v2.28.pdf` | `71719f7847fcd3937aa282eef42e2767be04a9693cfecefe9005d963f9d9a506` |
| L, LLD v2.52 | `Optimus-Cost-Agent-LLD-v2.52.pdf` | `bdf2f75075cdb1e7c6aa9fbeb46441aa395032a8917ee06e4153e2396f485182` |
| G, Guardrails v1.5 | `Optimus-Cost-Agent-Agent-Execution-Guardrails-and-Workflow-Strategy-v1.5.pdf` | `88f461b6e63c61f4677a80ac67e1f660422406a4bb6ebe8f9c84796ddca6b943` |
| T, Test Strategy v1.13 | `Optimus-Cost-Agent-Test-Strategy-v1.13.pdf` | `ad994c6f21111e5e2ebc9b8560a06ee80f1a7d71c807e28069e7cf1847308e3b` |

LLD page numbers are physical PDF pages. `P` and `M` use the plan's command definitions. Named map tests are planned checks.

| Authority | Applicable statement | Disposition and check |
|---|---|---|
| A §§2, 4 | Bound workspace evidence. Keep raw source out of persistent vector indexes. | In scope → `test_map_boundary`, `test_map_limits`. |
| A §§7–8 | Mode and host policy govern reads and execution. Use local evidence first. | In scope → `test_map_surfaces`, `test_map_boundary`. |
| A §§11, 14.1 | Gateway owns upstream access. CORE keeps the one-key boundary. | In scope → `test_map_boundary`, `M paid --preflight`. |
| A §11A | Retain run/request/tool/accounting attribution and redact secrets. | In scope → `P tests/unit/tools/test_verify_plan996_logging_surfaces.py`, `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`. |
| A §12 | Enforce coverage floors and safety regression checks. | In scope → checkpoint `tools/check_product_coverage.py --run-full-suite` and `tools.testing.coverage_products validate` commands. |
| A §14.1 | Engine is optional and extractable. Host owns policy, canonical state and dispatch. | In scope → `test_map_boundary`, `P tests/unit/acp/test_launch_gate.py`. |
| A §14.2 | Deterministic selection and packing retain protected and required evidence. | In scope → `M compare --sealed --once`, `test_map_answers`. |
| A §14.3 | Outputs are inert. Keep exact host authority and current, bounded file selection. | In scope → `test_map_boundary`, `test_freshness`. |
| A §14.3 | Model/strategy changes cause zero watcher, repository rescan or paid whole-chat audit. | In scope → `test_freshness` checks workspace-triggered refresh independent of model/history switches. |
| A §14.4 | Complete request, framing and one output reserve fit the admitted route on every attempt. | In scope → `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `M paid --preflight`. |
| A §14.5 | Finite work, actual settlement and explicit unknown cost. Evaluation caps are independent of product. | In scope → `test_map_limits`, `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`. |
| A §§14.6–14.9 | Separate approval/test/runtime identities and honor capture and timeout boundaries. | In scope → `test_map_surfaces`, `P tests/unit/acp/test_launch_gate.py`, `M paid --preflight`. Excluded → map adds no Auto routing or recovery. |
| L §4B.1, p.21 | A path that holds a space is named in double quotes, and a quoted path without one is refused. | In scope for RELATED and `/map` → `test_map_surfaces`. |
| L §13.1, p.47 | Canonical history and host projections stay host-owned. Derived views are bounded. | In scope → `test_map_boundary`, `test_map_limits`. |
| L §§13.2–13.3, pp.48–49 | Reject stale or partial publication. Retain capture, final fit and protected state. | In scope → `test_freshness`, `test_map_answers`. Excluded → no maintenance, repack or stored-plan change. |
| L §13.4, pp.49–50 | Trusted registry, endpoint eligibility, final framing/capacity, finish and receipt per physical attempt. | In scope → `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `M paid --preflight`, `M paid --sealed --once`. |
| L §13.4, pp.49–50 | Bound identical resends. Uncertain delivery earns no retry. | In scope → `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `M paid --sealed --once` receipt readback. |
| L §§13.5–13.6, p.50 | Settle exactly once. Keep unknown cost explicit and dollar stops evaluation-only. Preserve finite product bounds. | In scope → `test_map_limits`, `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `M paid --sealed --once`. |
| L §13.7, p.50 | Preserve ACP options and actual dispatch meter semantics. | In scope → `test_map_surfaces`, `P --no-cov -m requires_acpx tests/integration/memory/test_m7_map.py`. |
| L §13.8, p.51 | Bind exact candidate evidence and separate rollout approval. | In scope → `M paid --preflight`, checkpoint manifest/launch binding readback. |
| L §13.15, p.57 | Local report precedent: answer before admission, bound and escape output, create zero turns or model calls, honor cancellation. | In scope for `/map` → `test_map_surfaces` and the acpx check in T7. Excluded → savings cursors and continuation remain savings behavior. |
| G §§2.1–2.5 | Mode and deny precedence, held authority and deterministic checks first. | In scope → `test_map_boundary`, `test_map_surfaces`. |
| G §§3.1–3.2 | Check paths, disclosure and scope before running a tool. Record disposition. | In scope → `test_map_boundary`, `P tests/unit/tools/test_verify_plan996_logging_surfaces.py`. |
| G §§5.1, 14.1 | Treat repo, model and tool content as inert data. | In scope → `test_map_boundary`, `test_map_answers`. |
| G §§14.2–14.3 | Preserve refusal/fallback and capacity. Prevent stale publication and preserve attempts. | In scope → `test_freshness`, `test_map_answers`, `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`. |
| G §14.4 | Keep product free of dollar stops. Cap evaluation and refuse automatic retry for unknown cost. | In scope → `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `M paid --preflight`. |
| G §§14.5–14.6 | Trusted launch, no provider keys in CORE, real dependencies, explicit UNRUN and distinct activation. | In scope → `P tests/unit/acp/test_launch_gate.py`, T4 named Redis check, T7 named acpx/Zed checks and `M paid --preflight`. |
| T §3 | Every claim has an executable check. Live tiers use the named real dependencies. | In scope → `M scale --platform windows --python 3.14 --repeats 5`, T4 named Redis check and T7 named acpx/Zed checks. |
| T §§5–6, 11 | Zero Chat mutation, policy-gated tools, inert output and redacted logs. | In scope → `test_map_surfaces`, `test_map_boundary`, `P tests/unit/tools/test_verify_plan996_logging_surfaces.py`. |
| T §7.1 | Separate environments, constrained egress, returned route identity and valid failure receipts. | In scope → `test_map_boundary`, `M paid --preflight`, `M paid --sealed --once`. Excluded → no new WSL transport or Gateway route. |
| T §§8A, 15.1 | Identify full coverage dataset and exact-source qualification. Preserve failed, skipped and unrun results. | In scope → checkpoint `tools/check_product_coverage.py --run-full-suite` and `tools.testing.coverage_products validate` commands. |
| T §§12–13 | Golden live workflow and one-key Phase 1 release claims. | Deferred → Plan 9.6 release gate. This slice's real ACP/editor evidence uses the T7 named acpx/Zed checks. |
| T §§15.2–15.3 | Verify extractability, inert selection and exact/over-capacity at the actual request boundary. | In scope → `test_map_boundary`, `P tests/unit/tools/test_plan12_memory_m7_map_paid.py`, `M paid --preflight`. |
| T §15.4 | Paid summary qualification and maintenance fixture. | Excluded → scope adds zero summary callbacks or route qualifications. |
| T §15.5 | Isolated launch, real acpx/Redis and actual editor evidence under scoped authority. | In scope → `P --no-cov -m requires_plan12_index_redis tests/integration/memory/test_m7_map.py`, and the same file under `requires_acpx` and `requires_zed` in T7. |
| T §15.6 | Bind hashes, commands, exits and dependencies. Release publication, merge and activation separately. | In scope → `P tests/unit/docs/test_open_work_pool_hygiene.py`, checkpoint manifest readback and `M paid --preflight`. |

The PDFs retain earlier Context Engine baselines. ADR-069 and the pinned source supply shipped search behavior for this comparison. Memory design v4 §§2 and 8 and ADR-067 supply the M7-specific graph and key requirements. Deferred extensions retain the owners named in the plan's Explicit Exceptions.
