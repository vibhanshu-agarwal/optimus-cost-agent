# Plan 12.21 CP1: registered scoring rules

Fixed on 2026-12-25, before any resolver code. The plan sets the gates and thresholds. This file fixes what the plan left to Task 1, and
`tools/plan12_memory/m5b_score.py` is the same thing as code. The [manifest](manifest.json) pins both, with the corpora, tools, oracle
output, seed, sample and latency queries. A change after this commit is an amendment to report, never a silent edit.

## Targets

- A target is `path::Owner.name`, and its owners are classes only. A definition inside a function is not a target.
- Declarations with one path, owner and name are one target: overloads, a property and its setter, and conditional redefinitions.
- **Python frame:** functions, classes and methods. **Java frame:** classes, interfaces, enums, records, annotation types and methods.
- A Java constructor is not a target. `new Foo()` is a use of the type `Foo`, and a constructor's own name is a definition of that type.
- Fields, enum constants, type parameters, and local and anonymous classes are not targets.
- The frame keeps declarations with at least one oracle-bound use that is not in an import statement. The draw is
  `random.Random("1221:<label>").sample(sorted(frame), n)`, with labels `python:targets`, `java:targets`, `optimus:queries` and
  `hadoop:queries`. Latency queries come from every definition in the tree, used or not.

## Occurrences

- An occurrence is a name token that an independent tokenizer lists at a line and column. Comments and string text have none. Names inside
  f-string braces do. A quoted annotation is a string.
- The oracles bind an occurrence to declarations, or to something else, such as a parameter, a field, a keyword argument or a library.
- An occurrence with no oracle row is **unscored**. The unscored rate is taken over the distinct occurrences of the sampled targets' names,
  without the sampled targets' own definition tokens. A site that serves two targets counts once.
- A receiver whose type is a union binds to each class's declaration and is a use of each. `None` is ignored. One unknown part leaves the
  occurrence unscored.
- A Java static import binds to every accessible member of that name.
- A renamed alias is a use of what it names.

## REFS replies

- Order: heading and totals, then `resolved`, `ambiguous` and `unresolved` rows. Within `resolved`, import statements come last. Otherwise
  rows go by path and line.
- A row is `path:line status basis[; detail]`. It has no excerpt.
- Only `resolved` rows count for precision. A masked basis turns its `resolved` rows `ambiguous` before gates (b) and (c).
- **Supertype guard.** These sites are `ambiguous` when a type in the chain is unread, or when a readable supertype could supply the binding:
  - Java: own-class members, unqualified names, `Type.member`, declared-type receivers, and simple type names inside any type with such a
    chain. Interfaces are supertypes. The implicit supertypes of enums and records are unread. Only proven `java.lang.Object` is exempt.
  - Python: `self`, `cls`, declared-type and class-qualified receivers. Bare names are not affected. Only `object` is exempt.
- **Basis.** `import`: a name bound by an explicit import. `lexical`: a name bound by its file, scope or package, and a member reached
  through a module or type name. `own-class`: a member reached from inside its class. `declared-type`: a member reached through a value.

## Scores

- **(a)** Each resolved occurrence that is not an import statement is right when the oracle binds that exact occurrence to the target.
  Unscored occurrences are counted apart. Import statements are reported apart.
- **(b)** Resolved uses over all oracle-bound non-import uses of the 200 targets, by occurrence. A use REFS did not report is a miss.
- **(c)** Rendered lines, once per target, path and line.
  - Hit: the line has a bound use of the target, imports included.
  - Excluded for SEARCH: no code token equals the name, or the line has the target's own definition.
  - Unscored: a token of that name on the line is unscored and there is no hit.
  - False: anything else. REFS claims a binding, so a resolved line is never excluded.
  - Rendered recall is over distinct lines with a bound non-import use, for both tools.
  - With no scored line, precision does not exist. REFS then fails, and SEARCH is judged on recall.
  - The second SEARCH arm lifts only the 20-row cap. Its 8 KiB, 2 s and 64 MiB limits stay.
- **(d)** Each registered Optimus query runs in a fresh process and again in that process. A run is met when the scan finished with no
  limit reached, within 5 s after the listing. p95 is nearest-rank. Runs are serial.
- Uses are broken down as `type`, `static call`, `own-class`, `typed receiver` and `other`, from the oracle's own form.

## Verdict

- A language is `INCONCLUSIVE` with a frame under 200 or over 10% unscored. The probe is `INCONCLUSIVE` with a missing or invalid arm, a
  failed control or an audit that finds an oracle unsound. This comes before any miss.
- `CLEAR GAIN` needs every gate in both languages, and gate (d). Anything else valid is `NO CLEAR GAIN`.
- The mask is chosen and scored on the same sample, so the surviving bases' precision is optimistic. The report says so.
- CP2 keeps this mask, and fails if a shipped basis falls below gate (a).

## Audit

- A disagreement is a resolved occurrence the oracle binds elsewhere, or an oracle-bound use REFS reported as bound elsewhere. An abstention
  is not one.
- Per language: 20 agreements drawn with label `<language>:agreements`, and all disagreements up to 30, drawn with label
  `<language>:disagreements` above that. Rows are sorted by target, path, line and column before the draw.
