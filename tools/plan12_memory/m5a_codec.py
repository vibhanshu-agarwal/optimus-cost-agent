"""Plan 12.17 Task 6 (M5a) scoring codec: one frozen rule for every leaf of every scored case shape (design v4.9 section 2,
section 4's frozen encodings and word sets; v4.12).

The codec is pinned by its blob before the opening. It never selects among encodings: every leaf has exactly one rule, and word
sets are a membership test. Nothing in this module reads the gold; `coverage` compares the rule table with the public case
shapes only.

Leaf paths use `m5a_shape`'s notation from the case root `$`: `.name` for an object field, `[]` for array items, `[i]` for a tuple
position, `{}` for map values and an object's `rest`, `{key}` for a map's keys, `|i` for an `any_of` branch.

Classes:
- `scored`: compared exactly with the product's projection under the rule's encoding;
- `fixed`: a named contract, plan or product constant;
- `provenance`: `live` only if every assertion rests on corpus exchanges, else `mechanism`;
- `input`: a value the evaluator feeds, cross-checked against the product's output;
- `custody`: read from the matched exchange and cross-checked with the pinned corpus or control;
- `reference`: a `cases.<id>.<field>` reference, valid only under section 3's input-identity rule;
- `descriptive`: prose, allowed only where the rule names the gate that enforces the requirement behind the field.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final

CLASSES: Final = frozenset({"scored", "fixed", "provenance", "input", "custody", "reference", "descriptive"})
SCHEMA: Final = "plan12-memory-m5a.codec.v1"


@dataclass(frozen=True)
class Rule:
    cls: str
    gate: str  # the gate a mismatch trips; for `descriptive`, the gate that enforces the requirement behind the prose
    source: str  # where the product (or the contract) supplies the value
    encoding: str = ""  # the frozen form; a word-set domain is named as `words:<domain>`


def _r(cls: str, gate: str, source: str, encoding: str = "") -> Rule:
    return Rule(cls, gate, source, encoding)


# Case 6's unmanaged index leaves are waived at the opening (operator, 2026-12-09; design v4.14 W1, F5): shape-checked and listed,
# never scored against the gold, and applied before any reference is resolved (X3). In rehearsal the mirror's own approved
# convention scores `coordinates_ref`, `prefixes` and the `suffixes_by_version` values (v4.13 C3, v4.14 W2, F4).
WAIVED_AT_OPENING: Final = frozenset(
    {
        "6:$.unmanaged.coordinates_ref",
        "6:$.unmanaged.incoming_path_encoding",
        "6:$.unmanaged.prefixes[][]",
        "6:$.unmanaged.suffixes_by_version{}[][]",
        "4:$.warm_timing",  # Task 8 design v2 Q3: a separate timing gate binds Task 7's receipt; the gold predates it
        "7:$.note_subjects{key}",  # operator, 2026-12-10: "Waive at the opening" (their inputs are not public)
        "7:$.note_subjects{}",
        "8:$.note_subjects{key}",
        "8:$.note_subjects{}",
        # ADR-059, operator 2026-12-10 "Narrow waiver": the re-encoded gold's compatibility has no codec word. A stated
        # reduction of the claim (full_case_gate and current_support stay scored), owned by its own issue.
        "1:$.compatibility",
    }
)
# ADR-059, operator 2026-12-10 "Narrow waiver": an entry of these maps whose gold value misses the codec leaves both records at
# the opening; every other entry, and the product's own extra subjects, stay scored. The verdict carries a flag only.
ENTRY_WAIVED_AT_OPENING: Final = frozenset({"6:$.unmanaged.note_subjects{}"})

_NOTES = _r(
    "scored",
    "notes",
    "ClosureResult.notes and the selected model's notes, by subject: every kind that applies to the subject",
    "words:note_kind; a subject with several kinds: their words sorted and joined by '; '",
)
_NOTE_KEY = _r("scored", "notes", "the note's subject POM identity", "group:artifact:version")
_NOTE_PROSE = _r("descriptive", "notes", "the note gate scores the subjects (v4.9 section 3)")
_INDEX = "a zero-based index into the case's coordinate list"

RULES: Final[Mapping[str, Rule]] = {
    # --- case 1: live-backed mapping; publication support unqualified ----------------------------------------------------------
    "1:$.boot": _r("input", "mapping", "contract selectors.boot, cross-checked with the advice's baseline"),
    "1:$.cloud_train": _r("input", "mapping", "contract selectors.cloud_train, cross-checked with the advice's recommended train"),
    "1:$.java": _r("input", "mapping", "contract selectors.java, cross-checked with the boot parent's java.version"),
    "1:$.cloud_bom": _r("scored", "mapping", "DependencySession.advice: the recommended Cloud BOM", "group:artifact:version"),
    "1:$.config_bom": _r("scored", "mapping", "DependencySession.advice: the Config BOM the train manages", "group:artifact:version"),
    "1:$.config_starter": _r("scored", "mapping", "DependencySession.advice: the managed Config starter", "group:artifact"),
    "1:$.compatibility": _r("scored", "support", "the advice's compatibility classification", "words:compatibility"),
    "1:$.coverage": _r("scored", "completeness", "the advice result's coverage", "words:coverage"),
    "1:$.current_support": _r("scored", "support", "the support snapshot's current-support fact for the baseline", "words:support"),
    "1:$.derivation": _r("descriptive", "mapping", "the scored train, BOM and starter fields carry the derivation"),
    **{
        f"1:$.evidence_sha256.{name}": _r("custody", "custody", "the matched corpus exchange's body digest", "hex:<sha256>")
        for name in (
            "boot_parent",
            "boot_parent_sidecar",
            "cloud_bom",
            "cloud_bom_sidecar",
            "cloud_descriptor",
            "cloud_train_metadata",
            "config_bom",
            "config_bom_sidecar",
            "config_starter",
            "config_starter_sidecar",
            "initializr_capabilities",
            "initializr_dependencies",
        )
    },
    "1:$.full_case_gate": _r(
        "scored", "support", "accepted only with approved official compatibility and current support evidence", "words:case_gate"
    ),
    "1:$.managed_syntax.boot_parent": _r("scored", "mapping", "the rendered boot parent declaration", "group:artifact:version"),
    **{
        f"1:$.managed_syntax.cloud_bom_declaration.{name}": _r(
            "scored", "mapping", f"the rendered BOM import declaration's <{name}>", "the literal element text"
        )
        for name in ("artifactId", "groupId", "scope", "type", "version")
    },
    **{
        f"1:$.managed_syntax.config_starter_declaration.{name}": _r(
            "scored", "mapping", f"the rendered managed starter declaration's <{name}> (versionless)", "the literal element text"
        )
        for name in ("artifactId", "groupId")
    },
    "1:$.managed_syntax.starter_scope": _r("scored", "mapping", "the rendered starter declaration's effective scope", "words:scope"),
    "1:$.managed_syntax{}": _r("descriptive", "mapping", "the named declaration fields carry the managed-syntax obligation"),
    "1:$.note_scope": _NOTE_PROSE,
    "1:$.note_subject_encoding": _NOTE_PROSE,
    "1:$.note_subjects{key}": _NOTE_KEY,
    "1:$.note_subjects{}": _NOTES,
    # --- case 2: classification under supplied coverage -----------------------------------------------------------------------
    # The product never reads the Spring pages or the unknown-capability descriptor: their custody fields are the pinned
    # corpus captures the contract names (sources.spring.captured_endpoints, selectors.unknown_capability_control).
    "2:$.boot_requirements.observed": _r(
        "scored",
        "classification",
        "the bound the advice's java fact cites for the Boot line",
        "Java <min> to <max> | Java <min> or later | unknown",
    ),
    "2:$.boot_requirements.response_sha256": _r("custody", "custody", "the capture of captured_endpoints[1]", "hex:<sha256>"),
    "2:$.cloud_support.http_status": _r("custody", "custody", "the capture of captured_endpoints[0]: its HTTP status"),
    "2:$.cloud_support.location|0": _r("custody", "custody", "the capture of captured_endpoints[0]: its Location header"),
    "2:$.cloud_support.location|1": _r("custody", "custody", "the capture of captured_endpoints[0]: no Location header"),
    "2:$.cloud_support.request_started_utc": _r("custody", "custody", "the capture's start time", "raw UTC string, unchanged"),
    "2:$.cloud_support.request_url": _r("custody", "custody", "the capture of captured_endpoints[0]: its URL"),
    "2:$.cloud_support.response_sha256": _r("custody", "custody", "the capture of captured_endpoints[0]", "hex:<sha256>"),
    "2:$.cloud_support.status": _r(
        "scored",
        "classification",
        "the advice under the control: outage (snapshot unavailable), else stale (a stale cited row), else unsupported (an"
        " incompatible train or an ended line), else supported (both lines supported and the train compatible), else unknown",
        "words:support_status",
    ),
    "2:$.controlled_expectations": _r("descriptive", "classification", "the four support controls score each classification"),
    "2:$.coverage": _r("scored", "completeness", "the advice result's coverage", "words:coverage"),
    "2:$.missing_evidence[]": _r("scored", "classification", "the advice's facts that stay unknown", "the product's fact name, sorted"),
    "2:$.note_subjects{key}": _NOTE_KEY,
    "2:$.note_subjects{}": _NOTES,
    "2:$.supported_alternate": _r(
        "scored",
        "classification",
        "the first official train the advice names for the Boot line, other than the one it maps, when it does not recommend",
        "<train line> | none when recommended | unknown",
    ),
    "2:$.unsupported_pairing": _r(
        "scored",
        "classification",
        "the pairing the advice classifies as unsupported",
        "Boot <line> with Spring Cloud <train line> | none when supported | unknown",
    ),
    "2:$.unknown_capability.establishes": _r("descriptive", "classification", "the status and the product's refusal are scored"),
    "2:$.unknown_capability.response_sha256": _r("custody", "custody", "the capture of the unknown-capability control", "hex:<sha256>"),
    "2:$.unknown_capability.status": _r("custody", "custody", "the capture of the unknown-capability control: its HTTP status"),
    # --- case 4: the admitted runtime graph ------------------------------------------------------------------------------------
    "4:$.root": _r("input", "coordinate", "the selected root, cross-checked with coordinates[0]", "group:artifact:version"),
    "4:$.coordinates[]": _r("scored", "coordinate", "ClosureResult.nodes", "root first, the rest lexicographic"),
    "4:$.coverage": _r("scored", "completeness", "incomplete whenever notes or a frontier exist", "words:coverage"),
    "4:$.edge_count": _r("scored", "counts", "len(ClosureResult.edges)"),
    "4:$.edges[][0]": _r("scored", "edges", "Edge.source", _INDEX),
    "4:$.edges[][1]": _r("scored", "edges", "Edge.target", _INDEX),
    "4:$.edges[][2]": _r("scored", "edges", "Edge.declared_scope (P1)", "words:scope; declared (operator: Freeze declared encoding)"),
    "4:$.encoding": _r("descriptive", "encoding", "the codec's frozen encodings are pinned by its blob"),
    "4:$.evidence": _r("provenance", "provenance", "the model reads' exchanges", "live only if every model is a corpus exchange"),
    "4:$.frontier[]": _r("scored", "frontier", "ClosureResult.frontier", "'<subject>: <word>', words:frontier_reason"),
    "4:$.note_subject_encoding_ref": _NOTE_PROSE,
    "4:$.note_subjects{key}": _NOTE_KEY,
    "4:$.note_subjects{}": _NOTES,
    "4:$.runtime_dependency_count": _r("scored", "counts", "the nodes other than the root"),
    "4:$.runtime_scope_on_compile_edges[]": _r(
        "scored", "edges", "edges declared compile whose effective Edge.scope is runtime, on one occurrence", "[source, target]"
    ),
    "4:$.warm_timing": _r("fixed", "timing", "UNRUN until Task 7's released-boundary receipt is bound"),
    # --- case 5: why paths -----------------------------------------------------------------------------------------------------
    "5:$.coordinates_ref": _r("reference", "reference", "cases.<id>.coordinates, equal to this replay's coordinate list"),
    "5:$.coverage": _r("scored", "completeness", "incomplete whenever notes or a frontier exist", "words:coverage"),
    "5:$.frontier[]": _r("scored", "frontier", "ClosureResult.frontier", "'<subject>: <word>', words:frontier_reason"),
    "5:$.identity_ambiguity_for_target": _r("scored", "paths", "more than one occurrence of the target key"),
    "5:$.note_subjects_ref": _r("reference", "notes", "cases.<id>.note_subjects on the same input identity; prose is descriptive"),
    "5:$.paths.all_for_target[][]": _r("scored", "paths", "every path to every occurrence of the target key", _INDEX),
    "5:$.paths.direct[]": _r("scored", "paths", "the root's direct edge to the target, if any", _INDEX),
    "5:$.paths.multi_hop[]": _r("scored", "paths", "a listed path of more than one edge", _INDEX),
    "5:$.paths.multiple_path_target": _r("scored", "paths", "the lowest occurrence index of the target key", _INDEX),
    "5:$.scope_on_all_listed_paths": _r("scored", "paths", "the listed paths' effective scope (Edge.scope)", "words:scope"),
    # --- case 6: unmanaged version requests and the managed counterpart -------------------------------------------------------
    "6:$.coverage": _r("scored", "completeness", "incomplete whenever the stopped frontier is non-empty, with notes", "words:coverage"),
    "6:$.managed.conflict": _r("scored", "conflict", "a Conflict for the managed key"),
    "6:$.managed.coordinates_ref": _r(
        "reference", "reference", "cases.<id>.coordinates, equal to this replay's own list; anything else trips reference"
    ),
    "6:$.managed.effective_version": _r("scored", "conflict", "the governed version of the managed key"),
    "6:$.managed.frontier[]": _r("scored", "frontier", "the managed replay's frontier", "'<subject>: <word>', words:frontier_reason"),
    "6:$.managed.key": _r("input", "conflict", "the case's managed key, cross-checked with the replay", "group:artifact"),
    "6:$.managed.management_property": _r("scored", "conflict", "the management entry's version property"),
    "6:$.managed.management_source": _r("scored", "conflict", "Declaration.managed_by", "group:artifact:version"),
    "6:$.managed.note_subjects_ref": _r("reference", "notes", "cases.4.note_subjects on the same input identity"),
    "6:$.managed.representative_paths[][]": _r("scored", "paths", "paths to the managed key in the managed replay", _INDEX),
    "6:$.managed.root": _r("input", "coordinate", "the managed replay's root", "group:artifact:version"),
    "6:$.unmanaged.coordinates_ref": _r(
        "reference", "reference", "cases.<id>.coordinates equal to this replay's own list; decoded per v4.13 C3 (waived at the opening)"
    ),
    "6:$.unmanaged.frontier[].candidates[]": _r("scored", "frontier", "the conflict's candidate versions", "group:artifact:version"),
    "6:$.unmanaged.frontier[].expand_candidates": _r("scored", "trace", "whether any candidate was expanded below the stop"),
    "6:$.unmanaged.frontier[].key": _r("scored", "frontier", "the conflict's key", "group:artifact"),
    "6:$.unmanaged.frontier[].reason": _r("scored", "frontier", "the stop's reason", "words:frontier_reason"),
    "6:$.unmanaged.incoming_path_encoding": _r("descriptive", "paths", "the approved index convention's short form (v4.14 F4)"),
    "6:$.unmanaged.key": _r("input", "conflict", "the case's unmanaged key, cross-checked with the replay", "group:artifact"),
    "6:$.unmanaged.missing_required_bodies[]": _r("custody", "custody", "corpus bodies a required read lacked", "the exact URL"),
    "6:$.unmanaged.note_subject_encoding_ref": _NOTE_PROSE,
    "6:$.unmanaged.note_subjects{key}": _NOTE_KEY,
    "6:$.unmanaged.note_subjects{}": _NOTES,
    "6:$.unmanaged.prefixes[][]": _r(
        "scored", "paths", "incoming path prefixes, compared as decoded joined chains by version (v4.13 C3)", _INDEX
    ),
    "6:$.unmanaged.request_basis.root": _r("input", "trace", "bound to the replay root", "group:artifact:version"),
    "6:$.unmanaged.request_basis{}": _r(  # v4.13 R2, C4: no public entry rule was approved; the internal check replaces it
        "descriptive", "trace", "the requester's recorded request: shape-checked and listed, never scored", "group:artifact:version"
    ),
    "6:$.unmanaged.requests_reached_only_below_the_stop[]": _r(
        "scored", "trace", "requests the trace records at discovery below the stop, in any wave, cache hits included"
    ),
    "6:$.unmanaged.root": _r("input", "coordinate", "the unmanaged replay's root", "group:artifact:version"),
    "6:$.unmanaged.scope_on_all_incoming_paths": _r("scored", "paths", "the incoming paths' effective scope", "words:scope"),
    "6:$.unmanaged.suffixes_by_version{key}": _r("scored", "paths", "a requested version of the unmanaged key"),
    "6:$.unmanaged.suffixes_by_version{}[][]": _r(
        "scored", "paths", "path suffixes per version, compared as decoded joined chains by version (v4.13 C3)", _INDEX
    ),
    "6:$.unmanaged.uncaptured_bodies_at_intentional_stop[]": _r("custody", "custody", "the corpus omissions at the stop", "the exact URL"),
    "6:$.unmanaged.versions[]": _r("scored", "conflict", "the conflict's requested versions", "sorted version strings"),
    "6:$.unmanaged.winner": _r("scored", "conflict", "no winner is named for an unmanaged conflict", "words:winner"),
    # --- case 7: advisory response shapes ---------------------------------------------------------------------------------------
    "7:$.coverage": _r("provenance", "provenance", "the advisory exchanges", "live only if every assertion rests on corpus"),
    "7:$.live_observations.batch.empty_slot": _r("custody", "custody", "the matched batch reply's empty slot"),
    "7:$.live_observations.batch.request_started_utc": _r("custody", "custody", "the matched exchange", "raw microsecond UTC string"),
    "7:$.live_observations.batch.response_sha256": _r("custody", "custody", "the matched exchange's body digest", "hex:<sha256>"),
    "7:$.live_observations.batch.slot_statuses[]": _r(
        "scored", "advisories", "AdvisoryOutcome.status per slot, in sent order", "words:slot_status"
    ),
    "7:$.live_observations.citation_template": _r("fixed", "advisories", "the product's canonical OSV citation template"),
    "7:$.live_observations.empty_coordinate": _r("input", "advisories", "the empty singleton's request identity", "group:artifact:version"),
    "7:$.live_observations.empty_coordinate_origin": _r("descriptive", "advisories", "request attribution binds the identity"),
    "7:$.live_observations.empty_singleton.body": _r("custody", "custody", "the matched singleton reply's parsed body"),
    "7:$.live_observations.empty_singleton.request_started_utc": _r("custody", "custody", "the matched exchange", "raw microsecond UTC"),
    "7:$.live_observations.empty_singleton.response_sha256": _r("custody", "custody", "the matched exchange's body digest", "hex:<sha256>"),
    "7:$.live_observations.off_list_reference_example_host": _r(
        "input", "advisories", "a reference host in the reply, cross-checked as absent from the rendered result"
    ),
    "7:$.live_observations.positive_coordinate": _r("input", "advisories", "the positive singleton's identity", "group:artifact:version"),
    "7:$.live_observations.positive_ids_in_response_order[]": _r("scored", "advisories", "the matched slot's IDs, in reply order"),
    "7:$.live_observations.positive_singleton.request_started_utc": _r("custody", "custody", "the matched exchange", "raw microsecond UTC"),
    "7:$.live_observations.positive_singleton.response_sha256": _r(
        "custody", "custody", "the matched exchange's body digest", "hex:<sha256>"
    ),
    "7:$.live_observations.request_attribution": _r("descriptive", "advisories", "exchanges bind by the exact request key"),
    "7:$.note_scope": _NOTE_PROSE,
    "7:$.note_subjects{key}": _NOTE_KEY,
    "7:$.note_subjects{}": _NOTES,
    "7:$.remaining_controls[]": _r("descriptive", "obligations", "the obligation table runs each case 7 control (v4.9 section 5)"),
    # --- case 8: reader labels -------------------------------------------------------------------------------------------------
    "8:$.actual_native_comparison": _r("fixed", "labels", "deferred to M5a-2 (contract synthetic_only_dispositions.8)"),
    "8:$.note_scope": _NOTE_PROSE,
    "8:$.note_subjects{key}": _NOTE_KEY,
    "8:$.note_subjects{}": _NOTES,
    "8:$.static_reader_label": _r("scored", "labels", "the host's label on static evidence (dependency_evidence.STATIC_LABEL)"),
    "8:$.status": _r("fixed", "labels", "the case's contract mode"),
    "8:$.synthetic_native_shaped_reader_label": _r("scored", "labels", "the host's label on the native-shaped reader input"),
}

# Word sets (v4.9 section 4, J4): per domain, each product code maps to the mirror's word (or, with no mirror word, plan or
# product wording, its source named) plus spelling variants only. Membership is by `normalize`; codes are disjoint per domain.
WORDS: Final[Mapping[str, Mapping[str, tuple[str, ...]]]] = {
    "frontier_reason": {
        "unavailable_model": ("unavailable model",),  # graph-b, graph-c
        "unresolved_version_requests": ("unresolved version requests",),  # why-path-b
    },
    "note_kind": {
        "non_explicit_profile": ("non-explicit profile declarations",),  # graph-b, osv-control-b, reader-label-b
        "declares_repositories": ("repository declarations",),  # no mirror word: note_rule "declarations of repositories"
    },
    "coverage": {
        "complete": ("complete",),  # graph-a
        "incomplete": ("incomplete",),  # graph-c
        "incomplete_with_notes": ("incomplete, with notes",),  # graph-b; note_rule.expected_result
    },
    "slot_status": {
        "matched": ("matched",),  # osv-control-a
        "no_match": ("no match",),  # osv-control-a
        "failed": ("failed",),  # osv-control-b
        "not_queried": ("not queried",),  # no mirror word: the product's AdvisoryOutcome status
        "unsupported_identity": ("unsupported identity",),  # no mirror word: the product's AdvisoryOutcome status
    },
    "scope": {"compile": ("compile",), "runtime": ("runtime",)},
    # cases 1 and 2 have no gold-side mirror (case 1 is shape only, operator 2026-12-07): product codes and plan or contract wording
    "compatibility": {  # dependency_evidence Fact statuses
        "compatible": ("compatible",),
        "incompatible": ("incompatible",),
        "unknown": ("unknown",),
    },
    "support": {  # dependency_evidence.support_fact statuses; "UNKNOWN": contract case 1 "Missing support yields unknown"
        "supported": ("supported",),
        "ended": ("ended", "out-of-support"),  # plan, support row: "A known ended window can support an out-of-support finding"
        "unknown": ("UNKNOWN",),
    },
    "support_status": {  # plan case 2 row: an unsupported pairing, a supported alternate, distinct outage and stale cases
        "supported": ("supported",),
        "ended": ("unsupported", "out-of-support"),
        "outage": ("outage",),
        "stale": ("stale",),
        "unknown": ("unknown",),  # plan case 2 row: "Failures yield unknown for missing facts"
    },
    "case_gate": {  # contract case 1: acceptance needs official compatibility and current support; missing support yields unknown
        "accepted": ("accepted",),
        "unknown": ("unknown",),
    },
    "winner": {"unknown": ("unknown",)},  # contract case 6: "unknown winner"
}


# Product frontier reasons with a frozen word (v4.9 section 6). Only the host's own 404 reason is an unavailable model: the corpus
# path's bare status cannot tell a missing model from an outage. Any other reason is unprojected, never guessed.
FRONTIER_CODES: Final[Mapping[str, str]] = {
    "dependency.unknown:http_404": "unavailable_model",
    "unmanaged_conflict": "unresolved_version_requests",
}


def word(domain: str, code: str) -> str:
    """The canonical word the product's projection emits for a code: the set's first word."""
    return WORDS[domain][code][0]


def normalize(word: str) -> str:
    """Spelling variants only: case, `-` and `_` against a space, surrounding and repeated whitespace."""
    return " ".join(re.sub(r"[-_]", " ", word).lower().split())


def code_for(domain: str, word: str) -> str | None:
    """The product code a word belongs to, or None (a word in no set fails its case)."""
    wanted = normalize(word)
    found = [code for code, words in WORDS[domain].items() if wanted in {normalize(w) for w in words}]
    return found[0] if found else None


def leaves(spec: Mapping[str, Any], path: str = "$") -> Iterator[str]:
    """Every leaf path of a shape spec, wildcards explicit, in `m5a_shape`'s notation."""
    if "any_of" in spec:
        for i, branch in enumerate(spec["any_of"]):
            yield from leaves(branch, f"{path}|{i}")
        return
    kind = spec["type"]
    if kind == "object":
        for section in ("required", "optional"):
            for name, sub in spec.get(section, {}).items():
                yield from leaves(sub, f"{path}.{name}")
        if "rest" in spec:
            yield from leaves(spec["rest"], f"{path}{{}}")
    elif kind == "map":
        yield f"{path}{{key}}"
        yield from leaves(spec["values"], f"{path}{{}}")
    elif kind == "array":
        yield from leaves(spec["items"], f"{path}[]")
    elif kind == "tuple":
        for i, sub in enumerate(spec["items"]):
            yield from leaves(sub, f"{path}[{i}]")
    else:
        yield path


def coverage(shapes: Mapping[str, Any]) -> dict[str, list[str]]:
    """The codec against the public case shapes: leaves with no rule, rules with no leaf, rules that break the class contract,
    and the leaves waived at the opening. Rehearsal requires every list but `waived` to be empty (design v4.14 F5)."""
    wanted = {f"{case}:{leaf}" for case, spec in shapes["cases"].items() for leaf in leaves(spec)}
    bad = sorted(
        key
        for key, rule in RULES.items()
        if rule.cls not in CLASSES
        or not rule.gate
        or not rule.source
        or any(domain not in WORDS for domain in re.findall(r"words:(\w+)", rule.encoding))
    )
    return {
        "missing": sorted(wanted - set(RULES)),
        "extra": sorted(set(RULES) - wanted),
        "bad": bad,
        "waived": sorted(WAIVED_AT_OPENING & wanted),
    }


def disjoint() -> list[str]:
    """Words that normalize into two codes of one domain (must be empty)."""
    clashes = []
    for domain, codes in WORDS.items():
        seen: dict[str, str] = {}
        for code, words in codes.items():
            for word in words:
                if (other := seen.setdefault(normalize(word), code)) != code:
                    clashes.append(f"{domain}: {word!r} in {other} and {code}")
    return clashes
