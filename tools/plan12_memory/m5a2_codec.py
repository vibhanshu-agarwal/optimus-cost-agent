"""Plan 12.18 Task 9 (M5a-2): the successor codec, pinned by the successor manifest's `codec` blob.

M5a-1's rules (`m5a_codec.RULES`) stay unchanged as history. The successor starts from them and removes what M5a-1 deferred
to this plan (Fable 5.2 design review, round 158, finding 2): case 8's native comparison is scored, and case 4's warm
timing is scored against the CP3 released-boundary receipt. Case 3 has no rules until Task 8's release-note route defines
its projection, and is held by name so it can never score as an unknown leaf. Gradle, uv and conventions rules land with
the successor contract (Task 9's later slices); until then their leaves trip `unmapped:` and fail.

Slice 2 (Fable 5.2 round 158 review 2): notes are explicit `{subject, kind, profile}` entries, every one scored (#868), in the
product's own kinds (#871); case 1 scores compatibility, Java compatibility, each support line, publication and the
recommendation as separate fields (#867), each word set the product's statuses plus `absent`, and its gate is derived.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any, Final

from tools.plan12_memory import m5a_codec as m5a1
from tools.plan12_memory.m5a_codec import Rule

SCHEMA: Final = "plan12-memory-m5a2.codec.v1"
HELD: Final[Mapping[str, str]] = {"3": "Task 8: the release-note route defines case 3's projection"}

_REPLACED: Final[Mapping[str, Rule]] = {
    "8:$.actual_native_comparison": Rule(
        "scored",
        "labels",
        "case 8's held-out comparison: the input manifests equal the oracle's and independent native observations support"
        " every graph and scope claim (Plan 12.18, Successor evaluator); the unreleased-native unknown control does not",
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


def _own(*codes: str) -> dict[str, tuple[str, ...]]:
    return {code: (code,) for code in codes}


WORDS: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = {
    **m5a1.WORDS,
    "note_kind": _own(*NOTE_KINDS),
    "compatibility": {**m5a1.WORDS["compatibility"], **_own(ABSENT)},  # cloud_compatibility and java_fact statuses
    "support": {**m5a1.WORDS["support"], **_own(ABSENT)},  # support_fact statuses
    "publication": _own("published", "listed", "unpublished", "prerelease", "unknown", ABSENT),  # _publication_fact
    "recommendation": _own("recommended", "not_recommended", "unknown", ABSENT),  # Advice.status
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
        " subtrees below them are absent, the frontier carries an unmanaged_conflict stop, and the winner is unknown until a"
        " pinned native report."
    ),
    "duplicates": (
        "A coordinate appears once; a repeated (source, target) is one edge; duplicate declarations of one key follow"
        " nearest-wins, the first declaration winning (#870 option A)."
    ),
    "omissions": (
        "Excluded dependencies, optional dependencies below the root, test and provided dependencies below the root, and the"
        " subtrees below an unmanaged conflict are absent. An omission is never an edge."
    ),
    "identity": (
        "Maven: group:artifact:version; type and classifier are not part of identity (edges are keyed without them and the first"
        " declaration wins). Gradle: a lock entry is group:artifact:version with the sorted configurations that lock it. uv: the"
        " normalized package name and version for the case's target Python version and platform; a marker fork is one node per"
        " locked version, and an edge carries its extras."
    ),
    "references": (
        "A coordinate reference is a zero-based index into the case's coordinates: the root first, then the others sorted by"
        " their identity string in code-point order."
    ),
    "scope": (
        "Per leaf: case 4's edges[][2] is the declared scope and runtime_scope_on_compile_edges lists the edges declared"
        " compile whose effective scope is runtime; case 5's paths use the effective scope. A declared scope is source-derived only: no native tree"
        " corroborates it."
    ),
    "notes": {
        "kinds": list(NOTE_KINDS),
        "degrades_completeness": dict(DEGRADES_COMPLETENESS),
        "entry": "subject (the declaring POM; limit names the root), kind, profile (the id for a profile kind, else empty)",
        "order": "ascending by subject, kind, profile, with no duplicate entry",
    },
    "completeness": "An answer is complete only with no frontier stop, no conflict and no note.",
    "advisories": (
        "Each queried identity has one OSV outcome: matched, no match, failed, not queried or unsupported identity; an"
        " identity never queried is never a no match."
    ),
    "provenance": "live only if every assertion rests on corpus exchanges, else mechanism.",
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
    for case in ("4", "5", "7", "8")
}

RULES: Final[Mapping[str, Rule]] = {  # M5a-1 has no case 3 rule (a test holds that)
    **{k: r for k, r in m5a1.RULES.items() if ".note_" not in k and k != "1:$.current_support"},
    **_REPLACED,
    **_NOTE_RULES,
    **_CASE1,
    **_LABEL_RULES,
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
