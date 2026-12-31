# ADR-071: Java token package paths and index eligibility reporting

**Status.** Operator accepted the requirement on 2026-12-31. This repository record takes effect on operator-approved merge.

**Decider.** The operator.

## Context and evidence

[ADR-031](ADR-031-project-memory-and-evidence.md) adopted one path-based rule for workspace context and guarded access after #385. The rule treated any path component named `token`, `credentials`, or `secrets` as protected. For [#943](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/943), the [pinned Hadoop metadata check](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/943#issuecomment-8246874486) found 40 denied paths among 2,311 Java and Markdown paths. All 40 were Java files in lowercase `token` packages. There were 32 in `src/main/java` and eight in `src/test/java`. The synthetic baseline showed that the denial applied before reading a body and that the old index status omitted these paths from its denominator.

## Operator decision

The [shared decision record](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/943#issuecomment-8246884623) quotes the Codex delivery thread on 2026-12-31, question `call_f19c0e218d7b4036a65e46e04cf17117`. The question presented to the operator was:

> #943 changes a shared security rule. I verified all 40 Hadoop exclusions are Java files beneath token in src/main/java or src/test/java. Which scope do you approve? The narrow exception would allow those package paths across indexing, context and guarded access, including approved writes. A Java file could still contain hardcoded credentials. All other secret checks, including credentials and secrets folders, would remain. AGENTS.md requires your ruling and a new decision record for that change.

The operator selected:

> Approve narrow Java token exception, eligibility reporting and a new ADR

## Options and trade-offs

| Option | Trade-off and disposition |
|---|---|
| Report the exclusions under the existing policy | Exposes the scope of the omission while leaving the verified Hadoop source inaccessible. The operator chose the Java exception as well. |
| Require a per-project operator allowlist | Supports more languages and project layouts. It introduces a new authority store and revocation rules. The operator chose the narrower Java rule. |
| Exempt any source suffix or only test the leaf name | Covers more packages. It also admits credential-like folders or unrelated files beyond the observed Java case. Excluded from this decision. |
| Exempt lowercase Java `token` package components | Covers the measured layout and restricts the path exception to the approved source trees. Selected. |

## Mechanism and limits

- Workspace file policy and guarded file access use the same matcher. A qualifying workspace-relative Java path has an exact `src/main/java` or `src/test/java` source root, a lowercase `token` package component, conservative ASCII Java identifier spellings in the package, and an identifier-shaped lowercase `.java` filename or `package-info.java`. Ordinary module directory names may precede the source root. Every other protected path component retains its denial.
- Requested and resolved paths must independently pass the applicable checks. Workspace containment, protected and reserved paths, ignore precedence, handle checks and write approval still apply on their existing surfaces. Commands retain the original path rule. The exception handles path eligibility. As in ADR-031, file bodies may hold hardcoded material.
- The index denominator is eligible files. The host can report the count of credential-like path exclusions for a matching completed generation when it measured the walk locally. The measurement continues to describe the same completed publication while a replacement pass starts. An incomplete or unmatched generation's count is unmeasured. Automatic context can report the corresponding count from its completed walk. Reports carry counts without denied path names or bodies. The index coverage wire contract retains its existing fields and meanings.
- The file policy version changes to `file-policy-v2`, so the first use of each workspace branch scope builds a new index once. During that build, normal partial coverage and fallback context rules apply.
- Naming the `token` folder in a prompt or giving a partial reference such as `security/token/Token.java` can stop preparation with `WORKSPACE_REFERENCE_NOT_READABLE`. Guarded `LIST` of the `token` folder is denied. A `LIST` of its eligible parent can show the folder as part of its eligible descendants. A complete eligible workspace-relative Java filename can be read or outlined.
- An approved `WRITE` can create a Java file in an existing package. The folder-creation guard denies creation of a missing `token` directory or a missing subpackage beneath it. A workspace with a `token` ancestor above its root can still have guarded file access refused by the absolute ancestor check, while workspace indexing and automatic context judge workspace-relative paths. [#970](https://github.com/vibhanshu-agarwal/optimus-cost-agent/issues/970) owns the follow-up on directory and partial-reference behavior and the absolute ancestor check.
- The exact matcher, choice of ASCII identifier spellings, generation binding and wording are implementation decisions. The issue owns delivery and review status. The scope approval is separate from review, publication and merge authority.
