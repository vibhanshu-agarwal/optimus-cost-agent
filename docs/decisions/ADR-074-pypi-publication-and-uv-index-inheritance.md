# ADR-074: PyPI publication lookup and uv workspace index inheritance

**Status.** Accepted by the operator. Effective as a repository record on operator-approved merge.

**Date.** 2027-01-02.

**Decider.** The operator.

## Context

Plan 12.18 Task 3 used PyPI's project JSON endpoint with a 1 MiB response cap. The measurements recorded in #878 show that several common packages exceeded that cap on both the project JSON and Simple API endpoints. The December 2026 measurements included a 13.4 MB project JSON response for `pydantic-core`. Each refused page returned `publication unknown` and produced no cached observation. Separately, uv 0.11.29 accepts a workspace member referring to a named index defined at the workspace root. Optimus treated that use as unresolved and withheld public lookups for the lock. [Plan 12.18](../superpowers/plans/archive/2026-12-11-plan-12-18-memory-m5a-2-dependency-intelligence-implementation.md) · [Issue #878](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878) · [Member-index finding](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878#issuecomment-7652663899)

## Operator decisions

The operator chose the following responses on 2027-01-02. [Decision record](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878#issuecomment-8304712636)

- The cap and timing decision was “16 MiB, keep 3 seconds and existing retry rules”
- For verified member inheritance and nested provenance, the operator decided “Yes, implement index inheritance and defer nested lookup (2d)”
- For the five other work items, the operator directed “Create and label the relevant follow-ups”
- The operator authorized the fixed public verification with “Approve one public qualification lookup”

## Mechanism and trade-offs

- The Gateway may read up to 16 MiB only for the fixed GET request to `https://pypi.org/pypi/<normalized-name>/json`. It retains the three-second attempt deadline and existing retry policy. Only the validated, bounded version-state summary enters the response or the distinct summary cache. A cache hit retains its original observation time, and a refused or incomplete observation stays unknown. Old raw cache entries expire on their original schedule.
- A verified uv workspace member may resolve an unconditional reference to a named index from the workspace root when the member has no definition for it. An unresolved name, a conflicting address, or an unsupported source keeps the refusal. The existing private and local-name exclusions still apply, and a dependency taken from a custom index gains no PyPI provenance. PyPI publication lookup continues to use the root lock.
- Keeping 1 MiB would retain incomplete answers for the measured projects. A 32 MiB cap and a ten-second attempt would admit larger and slower responses and would require broader resource authority. A per-version endpoint can answer whether one version is yanked. It cannot supply the full publication list. The operator selected 16 MiB with the existing deadline. On a slow link, publication may still be unknown after up to three attempts that each read a large body. [Review](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878#issuecomment-8304579445) · [Assessment](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878#issuecomment-8304696407)

## Deferred scope

| Work | Owner |
| --- | --- |
| Explicit selection for a nested Python lock | [#984](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/984) |
| Direct-address sources and archive subdirectories | [#985](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/985) |
| uv resolution settings that are not compared | [#986](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/986) |
| Explicit selection of a declared empty extra | [#987](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/987) |
| Lock artifact hashes | [#988](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/988) |

## Evidence and authority

Verify the size and timing boundaries, incomplete or malformed responses, cache projection, and private-name refusal locally. Compare the accepted member form and refusal controls against native uv. The separately approved source check is one zero-paid guarded project JSON request for public `pydantic-core`, with a one-send limit and no workspace data or credentials sent. A timeout is a failed verification. [#878](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/878) owns the evidence and delivery gates.
