# deps.dev v3 evaluation (Plan 12.18 Task 8)

For the owner of the "deps.dev adoption decision" entry in [#235](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/235).
Evaluation only: Optimus has no deps.dev route.

**Recommendation (Claude, for the owner to decide): do not adopt deps.dev now.**

- **Dependency graphs are the part Optimus could use, and that endpoint is being retired.** deps.dev documents
  `GetDependencies` as deprecated, stopping on 2027-05-20.
- **A graph can be missing.** When captured, deps.dev had none for `spring-core` 7.0.11 (404), published 33 days earlier. One case does
  not show how common that is.
- **It resolves a generic install, not the project.** For `requests` 2.34.2 it lists newer `idna` and `charset-normalizer` versions
  than this repository's `uv.lock` pins. Neither is wrong, but only the lock describes the project.
- **The rest overlaps with sources Optimus already reads.** Versions come from Central and PyPI, advisories from OSV.

Look again if deps.dev documents a replacement for the graph endpoint.

## What was compared

One released live capture on 2026-12-22: 12 requests, no retries, every reply digest verified. Four packages is a small sample.

| Package | Package and version pages | Dependency graph | Against our evidence |
|---|---|---|---|
| `org.springframework:spring-core` 7.0.11 | yes | none (404) | graph not compared |
| `com.fasterxml.jackson.core:jackson-databind` 2.12.2 | yes | yes | direct dependencies agree with its Central POM |
| `packaging` 26.3 | yes, spelled `26.3.0` | yes | agrees with `uv.lock`; only the spelling differs |
| `requests` 2.34.2 | yes | yes | same direct dependencies; two resolved versions are newer |

Publication dates agree with `uv.lock` for both Python packages; Maven dates were not compared. The advisory ids deps.dev lists
were not checked against OSV.

Details and assumptions: `depsdev-report.json`. Reply digests: `depsdev-capture-manifest.json`. The raw replies are kept outside the
repository.
