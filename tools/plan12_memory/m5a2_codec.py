"""Plan 12.18 Task 9 (M5a-2): the successor codec, pinned by the successor manifest's `codec` blob.

M5a-1's rules (`m5a_codec.RULES`) stay unchanged as history. The successor starts from them and removes what M5a-1 deferred
to this plan (Fable 5.2 design review, round 158, finding 2): case 8's native comparison is scored, and case 4's warm
timing is scored against the CP3 released-boundary receipt. Gradle, uv and conventions rules land with the successor
contract (Task 9's later slices); until then their leaves trip `unmapped:` and fail.

Task 8: case 3 scores the advice's `release note` rows. Its rules carry their whole meaning in the encodings, as the
support case's do, so no convention section changes and the forms written under the conventions stay bound.

Slice 2 (Fable 5.2 round 158 review 2): notes are explicit `{subject, kind, profile}` entries, every one scored (#868), in the
product's own kinds (#871); case 1 scores compatibility, Java compatibility, each support line, publication and the
recommendation as separate fields (#867), each word set the product's statuses plus `absent`, and its gate is derived.

Slice 4b (Fable 5.2 round 158 review 5): the cases `gradle-inventory` and `uv-inventory`, one module's inventory each, whose
every field an author can read off the build, project and lock files with the conventions below.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

from tools.plan12_memory import m5a_codec as m5a1
from tools.plan12_memory.m5a_codec import Rule

SCHEMA: Final = "plan12-memory-m5a2.codec.v1"
HELD: Final[Mapping[str, str]] = {}  # a case named here is never scored or projected; none is today

_REPLACED: Final[Mapping[str, Rule]] = {
    "8:$.actual_native_comparison": Rule(
        "scored",
        "labels",
        "case 8's held-out comparison: the input manifests equal the oracle's and independent native observations support"
        " every graph and scope claim (Plan 12.18, Successor evaluator); the unreleased-native unknown control does not",
        "`supported`, when every pinned native report agrees; anything else equals nothing",
    ),
    "4:$.warm_timing": Rule("scored", "timing", "the CP3 released-boundary receipt in cp3.json, bound at qualification (Task 11)"),
}

ABSENT: Final = "absent"  # the advice returned before the fact existed (no Boot baseline or no candidate train)
_PROFILE_KINDS: Final = ("profile_inactive", "profile_default", "profile_conditional", "profile_inputs", "profile_repositories")
NOTE_KINDS: Final = (*_PROFILE_KINDS, "repositories", "unresolved_management", "limit")
PROFILE_KINDS: Final = frozenset(_PROFILE_KINDS)
# #871: Maven's docs do not say whether a dependency POM's profiles activate; every kind marks the answer incomplete until
# Task 7's native comparison settles it (Fable review 2, finding 3, accepted in part)
DEGRADES_COMPLETENESS: Final[Mapping[str, bool]] = dict.fromkeys(NOTE_KINDS, True)


# Slice 3 (Fable 5.2 round 158 review 3): the closed basis vocabulary, the operation table and the conventions live here, in the
# pinned codec, and the successor contract must equal them exactly, so no definition can drift from the code that scores it.
BASES: Final = ("declared", "estimate", "lock", "published", "native", "native-only")
KINDS: Final = ("answer", "unknown")
OPERATIONS: Final = ("inventory", "why", "conflicts", "compatibility", "advice", "lookup", "diff", "advisories")
ECOSYSTEMS: Final = ("maven", "gradle", "uv")
_NATIVE_ONLY: Final = [["native-only", "unknown"]]


def _cell(*answers: str, native_only: bool = False) -> list[list[str]]:
    """The plan's answer bases, each also admitted as an unknown (an unknown never overclaims); native-only is only unknown."""
    return [[basis, kind] for basis in answers for kind in KINDS] + (_NATIVE_ONLY if native_only else [])


# The plan's operation table, encoded from the rows each product renderer emits (a test reads them from the source). Encoding
# decisions beyond the plan's words: Maven inventory and diff admit `declared` (their module, parent and BOM rows), uv inventory
# admits `declared` (requires-python), and compatibility, advice and lookup are declared and published in every ecosystem.
_ADVICE: Final = {eco: _cell("declared", "published") for eco in ECOSYSTEMS}
OPERATION_TABLE: Final[Mapping[str, Mapping[str, list[list[str]]]]] = {
    "inventory": {
        "maven": _cell("declared", "estimate"),
        "gradle": _cell("declared", "lock", native_only=True),
        "uv": _cell("declared", "lock"),
    },
    "why": {"maven": _cell("estimate"), "gradle": _cell(native_only=True), "uv": _cell("lock")},
    "conflicts": {"maven": _cell("estimate"), "gradle": _cell(native_only=True), "uv": _cell("lock")},
    "compatibility": _ADVICE,
    "advice": _ADVICE,
    "lookup": _ADVICE,
    "diff": {"maven": _cell("declared", "estimate"), "gradle": _cell(native_only=True), "uv": _cell("lock")},
    "advisories": {"maven": _cell("estimate"), "gradle": _cell("lock", native_only=True), "uv": _cell("lock")},
}


def table_faults(table: Any) -> list[str]:
    """An operation table's breaches of the closed shape: every operation and ecosystem, closed bases and kinds, no `native`
    cell (only a pinned native report upgrades a cell), `native-only` only as an unknown, and no duplicate pair."""
    if not isinstance(table, dict) or set(table) != set(OPERATIONS):
        return ["the table's operations are not the closed set"]
    faults = []
    for operation, row in table.items():
        if not isinstance(row, dict) or set(row) != set(ECOSYSTEMS):
            faults.append(f"{operation}: the ecosystems are not maven, gradle and uv")
            continue
        for ecosystem, cell in row.items():
            pairs = [tuple(pair) for pair in cell] if isinstance(cell, list) and all(isinstance(p, list) for p in cell) else None
            if pairs is None or any(len(p) != 2 or p[0] not in BASES or p[1] not in KINDS for p in pairs):
                faults.append(f"{operation}/{ecosystem}: a pair outside the closed bases and kinds")
                continue
            if any(basis == "native" for basis, _kind in pairs):
                faults.append(f"{operation}/{ecosystem}: a native cell (only a pinned native report upgrades a cell)")
            if ("native-only", "answer") in pairs:
                faults.append(f"{operation}/{ecosystem}: native-only carrying an answer")
            if len(set(pairs)) != len(pairs):
                faults.append(f"{operation}/{ecosystem}: a duplicate pair")
    return faults


# Slice 4b (finding 2): the Gradle scanner's own codes follow its check order, which no author can derive, so a form carries
# one of these classes. A test holds that every code the scanner emits is mapped.
GRADLE_CLASSES: Final[Mapping[str, str]] = {
    "interpolation": "dynamic",
    "dynamic_version": "dynamic",
    "rich_version": "dynamic",
    "conditional_logic": "convention",
    "convention_logic": "convention",
    "declaration_closure": "unsupported",
    "unsupported_syntax": "unsupported",
    "unsupported_notation": "unsupported",
    "build_tooling": "tooling",
    "project_dependency": "project",
    "no_catalog": "catalog",
    "unknown_catalog_alias": "catalog",
    "plugin_not_applied": "plugin",
    "plugin_version_elsewhere": "plugin",
    "nesting_limit": "limit",
    "declaration_limit": "limit",
    "unresolved_limit": "limit",
}


def _own(*codes: str) -> dict[str, tuple[str, ...]]:
    return {code: (code,) for code in codes}


WORDS: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = {
    **m5a1.WORDS,
    "note_kind": _own(*NOTE_KINDS),
    "compatibility": {**m5a1.WORDS["compatibility"], **_own(ABSENT)},  # cloud_compatibility and java_fact statuses
    "support": {**m5a1.WORDS["support"], **_own(ABSENT)},  # support_fact statuses
    "publication": _own("published", "listed", "unpublished", "prerelease", "unknown", ABSENT),  # _publication_fact
    "recommendation": _own("recommended", "not_recommended", "unknown", ABSENT),  # Advice.status
    "note_verdict": _own("deprecated", "unknown"),  # the word after a `release note` row's coordinate
    "gradle_kind": _own("module", "platform", "enforced_platform", "constraint"),  # GradleDeclaration.kind
    "gradle_class": _own(*sorted(set(GRADLE_CLASSES.values()))),
    "graph_answer": _own("unknown"),  # a Gradle graph answer before a pinned native report
    "uv_frontier": _own("target_unknown"),
    "uv_stale": _own(
        "constraints_changed",
        "settings_changed",
        "members_changed",
        "requires_python_changed",
        "requires_dist_changed",
        "requires_dev_changed",
    ),
}


def code_for(domain: str, word: str) -> str | None:
    """The product code a word belongs to in the successor's sets, or None (a word in no set fails its case)."""
    wanted = m5a1.normalize(word)
    found = [code for code, words in WORDS[domain].items() if wanted in {m5a1.normalize(w) for w in words}]
    return found[0] if found else None


def disjoint() -> list[str]:
    """Words that normalize into two codes of one domain (must be empty)."""
    clashes = []
    for domain, codes in WORDS.items():
        seen: dict[str, str] = {}
        for code, words in codes.items():
            for word in words:
                if (other := seen.setdefault(m5a1.normalize(word), code)) != code:
                    clashes.append(f"{domain}: {word!r} in {other} and {code}")
    return clashes


def case1_gate(record: Mapping[str, Any]) -> str:
    """Case 1's gate from its own fields (M5a-1's rule: a recommended, compatible advice with both support lines supported)."""

    def is_(field: str, domain: str, code: str) -> bool:
        value = record.get(field)
        return isinstance(value, str) and code_for(domain, value) == code

    accepted = (
        is_("recommendation", "recommendation", "recommended")
        and is_("compatibility", "compatibility", "compatible")
        and is_("boot_support", "support", "supported")
        and is_("cloud_support", "support", "supported")
    )
    return "accepted" if accepted else "unknown"


CONVENTIONS: Final[Mapping[str, Any]] = {
    "edge_identity": (
        "An edge is (requesting node, target) for each node the walk expands. Every node is expanded once, at its first and"
        " shallowest acceptance, and each of its kept declarations (after management, exclusions and scope) is one edge, so a"
        " target reached from several expanded requesters has one incoming edge from each. A Maven non-verbose tree keeps one"
        " edge per node: in Task 7's native comparison the node sets must be equal and every tree edge must be a product edge;"
        " the product's extra requester edges are expected, not a fault (ADR-060)."
    ),
    "conflicts": (
        "An unmanaged version conflict has no static winner. Every competing version is a node with its incoming edges, the"
        " subtrees below them are absent, the frontier carries its stop (`unresolved version requests`), and the winner is unknown until a"
        " pinned native report."
    ),
    "duplicates": (
        "A coordinate appears once; a repeated (source, target) is one edge; duplicate declarations of one key follow"
        " nearest-wins, the first declaration winning (#870 option A). Inside one POM a repeated key keeps its last declaration. What these"
        " rules leave out is Maven's own: the management of the root, its parents and the BOMs they import gives every declaration"
        " without a version its version, the root's own too, and replaces the version a"
        " transitive dependency asks for, and its scope where the entry gives one, and adds the entry's exclusions; a scope that"
        " neither the declaration nor management gives is compile, and a scope passes down by Maven's table; a node's children are"
        " read under the exclusions gathered along the path of its first acceptance. One thing is not Maven's: no profile is applied"
        " unless the question selects it, whatever its activation; its properties, dependencies and management are left out and only noted."
    ),
    "omissions": (
        "The graph is the root's runtime classpath. Excluded dependencies, test and provided dependencies (the root's own too),"
        " optional dependencies below the root (the root's own are kept), and the subtrees below an unmanaged conflict are absent."
        " An omission is never an edge."
    ),
    "identity": (
        "Maven: group:artifact:version; type and classifier are not part of identity (edges are keyed without them and the first"
        " declaration wins). Gradle: a lock entry is group:artifact:version with the sorted configurations that lock it. uv:"
        " name==version with the normalized name, or `name (dynamic)` for a local package whose lock entry has no version; a name"
        " is a node once per version the target reaches."
    ),
    "references": (
        "A coordinate reference is a zero-based index into the case's coordinates: the root first, then the others sorted by"
        " their identity string in code-point order. Every sorted list of strings is in that order, versions too: 1.10 comes before 1.9."
        " A sorted list of lists is compared place by place, an index as a number and a string in code-point order; one that begins another comes first."
    ),
    "scope": (
        "Per leaf: case 4's edges[][2] is the declared scope and runtime_scope_on_compile_edges lists the edges declared"
        " compile whose effective scope is runtime; case 5's paths use the effective scope. A declared scope is source-derived only: no native tree"
        " corroborates it. Gradle: the configuration, as written. uv: an edge's context (see uv_inventory)."
    ),
    "notes": {
        "kinds": list(NOTE_KINDS),
        "degrades_completeness": dict(DEGRADES_COMPLETENESS),
        "entry": "subject (the declaring POM; limit names the root), kind, profile (the id for a profile kind, else empty)",
        "read": "Every POM the walk expands, one below a conflict included, with its parents and the BOMs they import; each of cases 4 to 8 lists all of them.",
        "meaning": {
            "profile_inactive": "a profile with no activation, or with activeByDefault alone and not true; each profile has exactly one of the first three kinds",
            "profile_default": "a profile whose only activation is activeByDefault, with the value true",
            "profile_conditional": "a profile with any other activation",
            "profile_inputs": "besides, the profile has properties, dependencies or dependencyManagement",
            "profile_repositories": "besides, the profile has repositories",
            "repositories": "the POM has repositories outside any profile (pluginRepositories do not count)",
            "unresolved_management": "the POM manages an entry that uses a property nothing defines",
            "limit": "the walk reached a bound",
        },
        "order": "ascending by subject, kind, profile, with no duplicate entry",
    },
    "completeness": (
        "An answer is complete only with no frontier stop, no conflict and no note. Gradle: never complete, since its graph is"
        " unknown. uv: complete exactly when `frontier` and `stale` are both empty. `coverage` is the word: `incomplete, with notes`"
        " when there is any note (an entry of `notes`, never one of `frontier`, `stale` or `unresolved`), else `incomplete` or `complete` (case 7's `coverage` is its provenance instead, see `provenance`)."
    ),
    "frontier": (
        "Maven, one `<subject>: <word>` per stop, sorted. A conflict gives one entry for its group:artifact, `unresolved version"
        " requests`. A model the walk could not read gives its own group:artifact:version, `unavailable model`, and the node that"
        " needed it is absent."
    ),
    "labels": (
        "The distinct `answer [basis: <basis>]` and `unknown [basis: <basis>]` of the operation's rows, sorted. A row is unknown only"
        " when it says what cannot be known, and a frontier entry is no row. Maven inventory (case 4 too): declared for the module, its parents and its BOMs, estimate for each"
        " dependency the root declares (declared for one whose own entry could not be read). Maven why: estimate. Maven conflicts:"
        " estimate, as an unknown for each conflict's winner and as an answer for its paths, or as an answer alone when there is no"
        " conflict. Maven advisories: estimate, an answer whatever the slot says. Gradle inventory: declared, and as an unknown too"
        " when a declaration's configuration is not one of annotationProcessor, api, compileOnly, compileOnlyApi, developmentOnly,"
        " implementation, runtimeOnly, testAnnotationProcessor, testCompileOnly, testFixturesApi, testFixturesImplementation,"
        " testImplementation and testRuntimeOnly; lock when the module has a lockfile; and always the unknown native-only graph row."
        " uv inventory: lock, and declared for requires-python."
    ),
    "graph_record": (
        "Case 4: edges are [requester, target, declared scope], sorted; runtime_dependency_count is the number of coordinates other"
        " than the root. warm_timing is UNRUN in a form."
    ),
    "path_record": (
        "Case 5: multiple_path_target is the lowest index of the target's group:artifact. all_for_target lists every path from the"
        " root to it that repeats no node, as index lists, sorted. direct is the path of one edge and multi_hop any listed longer"
        " one, each empty when there is none. identity_ambiguity_for_target is true when the target has several versions."
        " scope_on_all_listed_paths is the last edge's effective scope. frontier is the whole graph's, as in case 4."
    ),
    "conflict_record": (
        "Case 6, managed: management_source is the POM that declares the governing entry, management_property the bare name of the"
        " property that entry's version uses, effective_version its value; representative_paths is any non-empty list of real paths from the root"
        " to the key with no repeat; conflict is true when the managed key is itself an unmanaged conflict; frontier is the whole"
        " graph's, as in case 4. managed.notes and unmanaged.notes are both the whole workspace's. Unmanaged: versions are the"
        " requested ones, sorted."
        " prefixes are the distinct paths from the root to each requester of the key, suffixes_by_version the [requester, candidate]"
        " index pairs per version, each list sorted, its indexes compared as numbers. scope_on_all_incoming_paths is the effective scope of the edges into the key."
        " frontier has one entry per stop; a conflict's entry lists its candidates as group:artifact:version, sorted. A model that could not be read"
        " has an entry of its own. The walk is breadth first in declaration"
        " order and reads a node's POM when its turn comes, but not a node whose key is already asked for in two versions by then:"
        " expand_candidates is true when it read any candidate. requests_reached_only_below_the_stop are the identities asked for"
        " only below a candidate, sorted. uncaptured_bodies_at_intentional_stop are the candidates' POM and .sha1 URLs no reply"
        " serves, sorted (https://repo1.maven.org/maven2/<group with / for .>/<artifact>/<version>/<artifact>-<version>.pom, and the"
        " same with .sha1 added); missing_required_bodies are those of a model the walk needed and could not read. request_basis has one"
        " entry for `root` and one for every other requester of the key, by its group:artifact:version: hex:<sha256> of its POM's bytes."
    ),
    "gradle_inventory": {
        "files": "One module's build.gradle or build.gradle.kts, the root's gradle/libs.versions.toml and the module's gradle.lockfile.",
        "source": (
            "`path:line`: the workspace-relative build file and the line of the statement's first non-blank character. Lists that"
            " carry a source are ordered by its path, then its line as a number, then the entry's other fields as written below."
        ),
        "declarations": (
            "Only statements directly in the build file's one top-level `dependencies` block, or in a `constraints` block directly"
            " inside it. Admitted forms, each on one statement (a newline outside parentheses ends a statement): a configuration and"
            " one literal string group:artifact or group:artifact:version; a configuration and group/name/version literals in map"
            " notation; either of these inside platform(...) or enforcedPlatform(...); a `libs.` alias or `libs.bundles.` bundle of the"
            " catalog whose versions are literals (one named by version.ref included) or absent. `via` is the accessor as written (libs.x.y, or libs.bundles.z on each"
            " member), else empty. `kind` is module, platform, enforced_platform or constraint. Ordered by source, coordinate,"
            " configuration."
        ),
        "unresolved": (
            "Every other statement in a dependencies block, one entry per line and class, ordered by source, then class. dynamic: a"
            " version that is interpolated, a range, has a +, starts with `latest.`, or is a rich catalog version (a version.ref that names no catalog version counts as one). convention: an"
            " if/loop/try inside the block (one entry at its own line, its content not listed), and each statement of a dependencies"
            " block nested in any other block (allprojects, subprojects, sourceSets, an if). unsupported: any form no other class here names, a notation"
            " with @ or other than two or three parts, and a declaration that carries a closure (which is also listed as a"
            " declaration; the closure's content is not listed). tooling: each statement of a buildscript block's dependencies."
            " project: project(...). catalog: no catalog, or an alias or bundle it lacks. plugin: the org.springframework.boot plugin"
            " line with no version or with `apply`; its interpolated or dynamic version is dynamic. limit: a bound the reader"
            " reached."
        ),
        "lock": (
            "Each gradle.lockfile entry with its configurations sorted, ordered by coordinate; lock_empty lists the configurations"
            " the file records as empty, sorted."
        ),
        "graph": "why, conflicts and diff are each `unknown`: they need a pinned native resolution report.",
    },
    "uv_inventory": {
        "target": "The case's Python version, sys_platform and machine, and its selected extras and groups, normalized, sorted, with no duplicate.",
        "coordinates": "The root first, then every other package the target reaches from it, in code-point order.",
        "sources": (
            "Aligned with coordinates[1:], from the lock's `source`: `pypi` for registry https://pypi.org/simple;"
            " `registry:<host>` for another registry, without user info or port (`registry:local` when it has no host); `workspace`"
            " for editable, virtual and directory; else the lock's own key (git, url, path)."
        ),
        "direct": "The indices of the packages the root itself asks for, under the selected extras and groups. Another version of the same name is not direct.",
        "edges": (
            "[requester, package, context], sorted, with no duplicate. context is empty for a plain dependency, `extra <name>` for"
            " one listed under an extra of the requester, `group <name>` for one listed under a group of the root. Only edges whose"
            " marker holds for the target. They are read from the lock's package entries alone: a requirement only the project file has"
            " is no edge and no frontier entry (it makes the lock stale)."
        ),
        "frontier": (
            "{from, to, reason} by package name, sorted, with no duplicate; what only such an entry leads to is no coordinate."
            " target_unknown: a marker on platform_release or platform_version, which the target does not state."
        ),
        "stale": (
            "Where the project files and the lock disagree, sorted: requires_python_changed; requires_dist_changed (dependencies and"
            " extras) and requires_dev_changed (dependency groups), each of the project or of another workspace member and"
            " whatever the target selects;"
            " constraints_changed (the workspace root's overrides, constraints and excludes); settings_changed (a resolution"
            " setting of the workspace root that the lock does not record, unless it is uv's default; an index or a source is no such setting, and a changed source changes the requirement that uses it. An index's address is compared by every character but its user info); members_changed (the"
            " workspace's members, or a local package's name or version). A marker counts by what it decides, not how it"
            " is written. What the product cannot compare with the lock (a setting the lock records and the root does not state alike, an"
            " index the lock uses and the root does not define, a conditional source, a dynamic requirement, no requires-python, a key"
            " it does not read) is no word here: such a project has no form answer, and no case holds one."
        ),
    },
    "advisories": (
        "Each queried identity has one OSV outcome: matched, no match, failed, not queried or unsupported identity; an"
        " identity never queried is never a no match. Case 7: one batch asks for every coordinate but the root, sorted by group,"
        " then artifact, then version, and slot_statuses follow it. A slot with a non-empty vulns list is matched; `{}` and an empty"
        " vulns list are no match; any other (an error, or only a page token) is failed. empty_slot is the"
        " parsed result object in empty_coordinate's slot of the batch reply, not the slot's number; request_started_utc is a reply's observed_utc, response_sha256"
        " hex:<sha256> of its body's bytes, body the parsed body, and positive_ids_in_response_order the ids as the single reply lists"
        " them. citation_template is https://osv.dev/vulnerability/<id>. off_list_reference_example_host is a host a reply names and"
        " the product never shows."
    ),
    "provenance": (
        "Case 4's evidence and case 7's coverage: live only if every assertion rests on corpus exchanges, else mechanism (every"
        " synthetic control)."
    ),
    "bases": list(BASES),
    "basis_rule": "native only with a pinned native report; native-only only as an unknown; every row ends in one basis label.",
    "absent": "case 1: a fact the advice never reached (no Boot baseline or no candidate train).",
}

_NOTE_BASES: Final = ("1:$", "2:$", "4:$", "5:$", "6:$.managed", "6:$.unmanaged", "7:$", "8:$")
_NOTE_RULES: Final[Mapping[str, Rule]] = {
    f"{base}.notes[].{leaf}": rule
    for base in _NOTE_BASES
    for leaf, rule in (
        ("subject", Rule("scored", "notes", "the note's declaring POM; `limit` names the root", "group:artifact:version")),
        ("kind", Rule("scored", "notes", "the product note's kind", "words:note_kind")),
        ("profile", Rule("scored", "notes", "the profile id for a profile kind", "the id; empty for a kind that names no profile")),
    )
}
_CASE1: Final[Mapping[str, Rule]] = {
    "1:$.compatibility": Rule("scored", "support", "advice fact `compatibility` (cloud_compatibility)", "words:compatibility"),
    "1:$.java_compatibility": Rule("scored", "support", "advice fact `java` (java_fact)", "words:compatibility"),
    "1:$.boot_support": Rule("scored", "support", "advice fact `boot support` (support_fact)", "words:support"),
    "1:$.cloud_support": Rule("scored", "support", "advice fact `cloud support` (support_fact)", "words:support"),
    "1:$.publication": Rule("scored", "support", "advice fact `publication` (_publication_fact)", "words:publication"),
    "1:$.recommendation": Rule("scored", "support", "Advice.status", "words:recommendation"),
    "1:$.full_case_gate": Rule(
        "scored", "support", "derived by case1_gate from the record's own fields; a gate that disagrees with them fails", "words:case_gate"
    ),
}
# Slice 4 (Fable 5.2 review 4, finding 2): each projected case carries its operation's row bases, so the operation-table gate
# fires on the product's own rows; case 6 gains its leaf with its projection.
_LABEL_RULES: Final[Mapping[str, Rule]] = {
    f"{case}:$.labels[]": Rule(
        "scored",
        "labels",
        "the distinct answer kinds and bases of the operation's rendered rows (inventory, why, advisories, conflicts)",
        "'<answer|unknown|unlabelled> [basis: <basis>]', distinct and sorted; each basis is judged against the case's cell",
    )
    for case in ("4", "5", "6", "7", "8", "gradle-inventory", "uv-inventory")
}


def _rules(case: str, *rows: tuple[str, str, str, str, str]) -> dict[str, Rule]:
    return {f"{case}:$.{leaf}": Rule(cls, gate, source, encoding) for leaf, cls, gate, source, encoding in rows}


# Slice 4b: each field of the two inventories, under the gate its control names (finding 8).
_GRADLE: Final = _rules(
    "gradle-inventory",
    ("module", "input", "custody", "the module the estimate was made for", "its directory, `.` for the root"),
    ("declarations[].configuration", "scored", "declarations", "GradleDeclaration.configuration", "as written"),
    ("declarations[].coordinate", "scored", "declarations", "GradleDeclaration group, artifact, version", "g:a:v, or g:a with no version"),
    ("declarations[].kind", "scored", "declarations", "GradleDeclaration.kind", "words:gradle_kind"),
    ("declarations[].source", "scored", "declarations", "GradleDeclaration.source", "path:line"),
    ("declarations[].via", "scored", "declarations", "GradleDeclaration.via", "the catalog accessor, else empty"),
    ("unresolved[].source", "scored", "frontier", "the rendered `unresolved` stops", "path:line"),
    ("unresolved[].class", "scored", "frontier", "GRADLE_CLASSES of the stop's code", "words:gradle_class"),
    ("lock[].coordinate", "scored", "lock", "LockEntry", "group:artifact:version"),
    ("lock[].configurations[]", "scored", "lock", "LockEntry.configurations", "sorted"),
    ("lock_empty[]", "scored", "lock", "GradleLock.empty", "sorted"),
    *(
        (f"graph.{name}", "scored", "labels", f"the `{name}` result is failed with the native-report reason", "words:graph_answer")
        for name in ("why", "conflicts", "diff")
    ),
    ("coverage", "scored", "completeness", "OperationResult.status", "words:coverage"),
)
_UV: Final = _rules(
    "uv-inventory",
    ("module", "input", "custody", "the project the estimate was made for", "its directory, `.` for the root"),
    *((f"target.{name}", "input", "custody", "the estimate's own target", "the value") for name in ("python", "platform", "machine")),
    *((f"target.{name}[]", "input", "custody", "the projection's own selection", "normalized, sorted") for name in ("extras", "groups")),
    ("root", "scored", "coordinate", "UvGraph.root", "name==version"),
    ("coordinates[]", "scored", "graph", "the rendered `dep` rows, equal to the graph's nodes", "the root, then code-point order"),
    ("sources[]", "scored", "provenance", "the rendered `dep` rows", "aligned with coordinates[1:]"),
    ("direct[]", "scored", "graph", "the rendered `dep` rows", "indices into coordinates, ascending"),
    ("edges[][0]", "scored", "graph", "UvEdge.parent", "an index into coordinates"),
    ("edges[][1]", "scored", "graph", "UvEdge.child", "an index into coordinates"),
    ("edges[][2]", "scored", "graph", "UvEdge.context", "empty, `extra <name>` or `group <name>`"),
    ("frontier[].from", "scored", "frontier", "the rendered stop", "a package name"),
    ("frontier[].to", "scored", "frontier", "the rendered stop", "a package name"),
    ("frontier[].reason", "scored", "frontier", "the rendered stop", "words:uv_frontier"),
    ("stale[]", "scored", "completeness", "the rendered stale readings", "words:uv_stale"),
    ("coverage", "scored", "completeness", "OperationResult.status", "words:coverage"),
)

# Slice 5d: five of case 2's fields, scored on rows the form names. Their encodings carry the whole rule, because the conventions
# have no section on them: a new section would be another convention digest and void the forms written under this one (Task 10).
_SUPPORT: Final[Mapping[str, Rule]] = {
    f"support:$.{leaf}": dataclasses.replace(m5a1.RULES[f"2:$.{leaf}"], encoding=encoding)
    for leaf, encoding in (
        (
            "cloud_support.status",
            "words:support_status, by its codes. The project's Boot line with the Spring Cloud train its Initializr reply maps, a line or train being the first"
            " two parts of a version. `ended` when the train's row does not list the Boot line, or the stated support end of the Boot line or"
            " of the train is before the evaluation date; else `supported` when the row lists it and both ends are stated; else `unknown`."
            " `outage` and `stale` need rows that cannot be read or are too old.",
        ),
        (
            "boot_requirements.observed",
            "Java <min> to <max>, or Java <min> or later when the row states no maximum: from the boot_requirements row of the project's"
            " own Boot line; `unknown` when no row covers that line",
        ),
        (
            "missing_evidence[]",
            "the names of the facts that stay unknown, sorted, out of: `boot support` and `cloud support` (the Boot line's and the train's"
            " stated support end), `java` (whether the project's Java is inside that bound), `compatibility` (the train's row),"
            " `initializr` (its mapping) and `publication` (the mapped version is listed by Central and its POM matches its .sha1)",
        ),
        (
            "supported_alternate",
            "`none` when the mapped train's row lists the Boot line, its support has not ended, the Java is inside its bound and the version"
            " is published; else the first train, in row order, whose row lists the project's Boot line, other than the mapped train;"
            " `unknown` when there is none",
        ),
        (
            "unsupported_pairing",
            "`Boot <line> with Spring Cloud <train>` when the status is the `ended` one; `none` when it is `supported`; else `unknown`",
        ),
    )
}

# Task 8 (the operator chose the source, 2026-12-22): a Boot starter's release note is the description of its own POM.
_CASE3: Final = _rules(
    "3",
    (
        "release_notes[].starter",
        "scored",
        "release_note",
        "the advice's `release note` rows",
        "group:artifact:version. One entry for each org.springframework.boot `spring-boot-starter*` the module declares, at the"
        " version it has there, whose POM was not read or whose description cannot be read or holds `deprecat` in any case; a POM"
        " that says nothing has no entry. Entries are sorted by starter. At most 16 starters are read, and an entry the 8 KiB"
        " answer has no room for is left out from the end.",
    ),
    (
        "release_notes[].verdict",
        "scored",
        "release_note",
        "the row's verdict",
        "words:note_verdict. `deprecated` only when the description says `deprecat` once and ends with `(deprecated in favor of"
        " <artifactId>)`, the POM was observed under 24 hours ago, the artifactId is in the coordinate grammar and is not the"
        " starter, and that artifact's POM at the same version verifies on Central with a readable description, or none, that does not hold `deprecat`; else"
        " `unknown`.",
    ),
    ("release_notes[].replacement", "scored", "release_note", "the proven replacement", "group:artifact:version; empty when unknown"),
    (
        "release_notes[].note_sha256",
        "scored",
        "release_note",
        "the digest the row cites",
        "hex:<sha256> of the starter's POM bytes; empty when unknown",
    ),
    ("release_notes[].basis", "scored", "release_note", "the row's basis label", "`published`"),
    (
        "coverage",
        "scored",
        "completeness",
        "the advice's `release notes` stops",
        "words:coverage. `incomplete` when the answer says that a declared starter's note may be missing or be another version's: a"
        " starter without a readable version, more than 16 starters, an entry left out for room, a Gradle build file with a line that"
        " could not be read, or a Gradle starter whose version no lock entry gives; else `complete`. No entry with `complete` is the"
        " one way to say that the declared starters' POMs say nothing.",
    ),
)

_REQUEST_ROOT: Final = "6:$.unmanaged.request_basis.root"
RULES: Final[Mapping[str, Rule]] = {
    **{k: r for k, r in m5a1.RULES.items() if ".note_" not in k and k != "1:$.current_support"},
    **_REPLACED,
    **_NOTE_RULES,
    **_CASE1,
    **_LABEL_RULES,
    **_CASE3,
    **_GRADLE,
    **_UV,
    **_SUPPORT,
    _REQUEST_ROOT: dataclasses.replace(m5a1.RULES[_REQUEST_ROOT], encoding="hex:<sha256>"),  # M5a-1's rule named another form
}

# Slice 4 (Fable 5.2 review 4, finding 3): the case shapes are derived from the rule paths, so the codec the author receives is
# also the shape; M5a-1's shapes stay pinned history. Every named field is required and an object is closed unless a `{}` rule
# gives it a rest; a leaf is `any` (canonical JSON equality is typed) except the one any_of, whose branches need a type.
_LEAF_TYPES: Final = {"2:$.cloud_support.location|0": "string", "2:$.cloud_support.location|1": "null"}
_TOKEN: Final = re.compile(r"\.\w+|\[\d*\]|\{key\}|\{\}|\|\d+")


def shape_from_paths(case: str, paths: Iterable[str], descriptive: Iterable[str] = ()) -> dict[str, Any]:
    """The shape spec whose leaves (`m5a_codec.leaves`) are exactly `paths`. A named field whose leaves are all `descriptive`
    (the author's own prose, never scored or produced by the product) is optional; every other named field is required."""
    paths, prose = list(paths), set(descriptive)
    tree: dict[str, Any] = {}
    for path in paths:
        tokens = _TOKEN.findall(path[1:])
        if not path.startswith("$") or "".join(tokens) != path[1:]:
            raise ValueError(f"{case}:{path} is not a rule path")
        node = tree
        for token in tokens:
            node = node.setdefault(token, {})

    def build(node: Mapping[str, Any], path: str) -> dict[str, Any]:
        if not node:
            return {"type": _LEAF_TYPES.get(f"{case}:{path}", "any")}
        kinds = {"any_of" if k[0] == "|" else "array" if k == "[]" else "tuple" if k[0] == "[" else "object" for k in node}
        if "{key}" in node:
            kinds = {"map"} if set(node) == {"{key}", "{}"} else {"map", "object"}
        if len(kinds) != 1:
            raise ValueError(f"{case}:{path} gives one node two kinds: {sorted(kinds)}")
        [kind] = kinds
        if kind == "any_of":
            return {"any_of": [build(node[k], f"{path}{k}") for k in sorted(node, key=lambda k: int(k[1:]))]}
        if kind == "array":
            return {"type": "array", "items": build(node["[]"], f"{path}[]")}
        if kind == "tuple":
            order = sorted(node, key=lambda k: int(k[1:-1]))
            if [int(k[1:-1]) for k in order] != list(range(len(order))):
                raise ValueError(f"{case}:{path} has tuple positions with a gap")
            return {"type": "tuple", "items": [build(node[k], f"{path}{k}") for k in order]}
        if kind == "map":
            return {"type": "map", "values": build(node["{}"], f"{path}{{}}")}
        spec: dict[str, Any] = {"type": "object"}
        named = {k[1:]: build(child, f"{path}{k}") for k, child in node.items() if k.startswith(".")}

        def under(field: str) -> list[str]:
            return [q for q in paths if q == field or q.startswith(field) and q[len(field)] in ".[{|"]

        optional = {name for name in named if all(q in prose for q in under(f"{path}.{name}"))}
        if set(named) - optional:
            spec["required"] = {name: sub for name, sub in named.items() if name not in optional}
        if optional:
            spec["optional"] = {name: sub for name, sub in named.items() if name in optional}
        if "{}" in node:
            spec["rest"] = build(node["{}"], f"{path}{{}}")
        return spec

    return build(tree, "$")


SHAPES: Final[Mapping[str, dict[str, Any]]] = {
    case: shape_from_paths(
        case,
        [key.partition(":")[2] for key in RULES if key.partition(":")[0] == case],
        [key.partition(":")[2] for key, rule in RULES.items() if key.partition(":")[0] == case and rule.cls == "descriptive"],
    )
    for case in sorted({key.partition(":")[0] for key in RULES})
}
