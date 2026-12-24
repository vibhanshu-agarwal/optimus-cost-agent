"""Plan 12.17 Task 3, controls M1 (C3) and O1: the static policy, advisory coverage, the operations and rendering."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from importlib import resources

import pytest

from context_engine.dependency import ClosureResult, Conflict, Declaration, Edge, FrontierStop, Inventory
from context_engine.dependency_evidence import (
    FALLBACK_LABEL,
    STATIC_LABEL,
    Advice,
    AdvisoryCoverage,
    Baseline,
    Citation,
    EvidenceInvalid,
    Fact,
    Observed,
    Publication,
    advise_cloud,
    advisories_result,
    central_citation,
    cloud_compatibility,
    conflicts_result,
    diff_result,
    facts_result,
    inventory_result,
    java_fact,
    java_release,
    load_support,
    lookup_result,
    outcome_from_slot,
    parse_capabilities,
    render,
    stability,
    support_fact,
    why_result,
)
from context_engine.maven_model import Coordinate, parse_coordinate

TODAY = date(2026, 12, 5)  # the case contract's evaluation date


def snapshot(*rows: dict) -> bytes:
    return json.dumps({"schema": "optimus.dependency.spring_support/1", "rows": list(rows)}).encode("ascii")


def row(kind: str, subject: str, **extra: object) -> dict:
    scope = {"train": subject, "codename": None} if kind == "cloud_train" else {"boot": subject}
    return {
        "id": f"{kind}-{subject}",
        "kind": kind,
        "scope": scope,
        "support_end": extra.pop("support_end", None),
        "source": "https://api.spring.io/projects/spring-cloud/generations",
        "observed_utc": extra.pop("observed_utc", "2026-12-04T10:00:00Z"),
        "digest": "sha256:" + "a" * 64,
        **extra,
    }


ROWS = load_support(
    snapshot(
        row("boot_support", "4.1", support_end="2027-07-31"),
        row("boot_support", "3.4", support_end="2025-12-31"),
        row("boot_support", "3.5", support_end="2026-06-30"),
        row("boot_requirements", "4.1", java_min=17, java_max=27),
        row("boot_requirements", "3.5", java_min=17, java_max=25, observed_utc="2026-10-01T00:00:00Z"),
        row("cloud_train", "2025.1", boot_generations=["4.0", "4.1"], support_end="2027-07-31"),
        row("cloud_train", "2025.0", boot_generations=["3.5"], support_end="2026-06-30"),
    )
)


def test_the_packaged_snapshot_loads_strictly() -> None:
    packaged = load_support(resources.files("optimus_gateway").joinpath("dependency_sources/spring_support.json").read_bytes())
    kinds = {r.kind for r in packaged}
    assert kinds == {"boot_support", "boot_requirements", "cloud_train"}
    assert any(r.kind == "cloud_train" and r.subject == "2025.1" and "4.1" in r.boot_generations for r in packaged)
    for bad in (
        b"not json",
        json.dumps({"schema": "other", "rows": []}).encode(),
        snapshot(row("boot_support", "4.1.3")),  # a scope is major.minor
        snapshot(row("boot_support", "4.1", support_end="soon")),
        snapshot({**row("boot_support", "4.1"), "source": "https://example.com/x"}),  # not an official host
        snapshot(row("boot_requirements", "4.1")),  # no java bounds
        snapshot(row("boot_support", "4.1"), row("boot_support", "4.1")),
        snapshot({**row("boot_support", "4.1"), "observed_utc": "yesterday"}),
    ):
        with pytest.raises(EvidenceInvalid):
            load_support(bad)


@pytest.mark.parametrize(
    ("version", "kind"),
    [
        ("2025.1.5", "stable"),
        ("4.1.3", "stable"),
        ("5.3.0.RELEASE", "stable"),
        ("2.0.1.Final", "stable"),
        ("2020.0.0-SR1", "stable"),
        ("4.2.1-SNAPSHOT", "prerelease"),
        ("2026.0.0-RC1", "prerelease"),
        ("4.2.0-M2", "prerelease"),
        ("1.0.0-beta3", "prerelease"),
        ("1.0-foo", "unknown"),
        ("Hoxton.SR12", "unknown"),
    ],
)
def test_stable_subset(version: str, kind: str) -> None:
    assert stability(version) == kind


def test_java_release_forms() -> None:
    assert (java_release("17"), java_release("1.8"), java_release("${java}"), java_release(None)) == (17, 8, None, None)


def test_support_honors_a_stated_end_and_expires_an_undated_row() -> None:
    assert support_fact(ROWS, "boot_support", "4.1.3", TODAY).status == "supported"
    ended = support_fact(ROWS, "boot_support", "3.4.9", TODAY)
    assert ended.status == "ended" and "2025-12-31" in ended.detail and ended.citations
    assert support_fact(ROWS, "boot_support", "2.7.18", TODAY).status == "unknown"  # no row: unknown, not "none"
    undated = load_support(snapshot(row("cloud_train", "2025.1", boot_generations=["4.1"])))
    assert support_fact(undated, "cloud_train", "2025.1.5", TODAY).status == "unknown"
    # a stale requirements row keeps its old observation date and supports no current positive
    stale = java_fact(ROWS, "3.5.4", 21, TODAY)
    assert stale.status == "unknown" and stale.citations[0].stale and stale.citations[0].observed_utc == "2026-10-01T00:00:00Z"


def test_java_and_cloud_compatibility_need_official_coverage_for_a_negative() -> None:
    assert java_fact(ROWS, "4.1.3", 21, TODAY).status == "compatible"
    assert java_fact(ROWS, "4.1.3", 11, TODAY).status == "incompatible"
    assert java_fact(ROWS, "4.1.3", None, TODAY).status == "unknown"
    assert cloud_compatibility(ROWS, "2025.1.5", "4.1.3", TODAY).status == "compatible"
    negative = cloud_compatibility(ROWS, "2025.1.5", "3.5.4", TODAY)
    assert negative.status == "incompatible" and negative.citations  # the covering row is cited
    assert cloud_compatibility(ROWS, "2024.0.3", "3.4.1", TODAY).status == "unknown"  # no row covers 2024.0


def initializr(boot: str, cloud: str | None = "2025.1.5") -> Observed:
    boms = (
        {"spring-cloud": {"groupId": "org.springframework.cloud", "artifactId": "spring-cloud-dependencies", "version": cloud}}
        if cloud
        else {}
    )
    body = {
        "bootVersion": boot,
        "dependencies": {
            "web": {"groupId": "org.springframework.boot", "artifactId": "spring-boot-starter-webmvc", "scope": "compile"},
            "cloud-config-client": {
                "groupId": "org.springframework.cloud",
                "artifactId": "spring-cloud-starter-config",
                "scope": "compile",
                "bom": "spring-cloud",
            },
        },
        "boms": boms,
        "repositories": {},
    }
    return Observed("observed", "2026-12-04T18:56:24Z", json.dumps(body).encode())


def metadata(group: str, artifact: str, *versions: str) -> bytes:
    listed = "".join(f"<version>{v}</version>" for v in versions)
    return f"<metadata><groupId>{group}</groupId><artifactId>{artifact}</artifactId><versioning><versions>{listed}</versions></versioning></metadata>".encode()


CLOUD_VERSIONS = ("2025.0.4", "2025.1.4", "2025.1.5", "2026.0.0-RC1")


def publication(*verified: str, stale: bool = False) -> Publication:
    listing = Observed(
        "observed", "2026-12-04T18:57:00Z", metadata("org.springframework.cloud", "spring-cloud-dependencies", *CLOUD_VERSIONS), stale=stale
    )
    return Publication(
        listing,
        {
            v: central_citation(parse_coordinate(f"org.springframework.cloud:spring-cloud-dependencies:{v}"), "2026-12-04T18:57:01Z")
            for v in verified
        },
    )


BASE = Baseline(21, "java.version", "4.1.3", "org.springframework.boot:spring-boot-starter-parent:4.1.3", None)


def advice(**changes: object):  # type: ignore[no-untyped-def]
    arguments = {
        "starters": ("cloud-config-client", "web", "made-up"),
        "initializr": initializr("4.1.3"),
        "publication": publication("2025.1.5"),
        "rows": ROWS,
        "today": TODAY,
    }
    arguments.update(changes)
    base = arguments.pop("base", BASE)
    return advise_cloud(base, **arguments)  # type: ignore[arg-type]


def test_case_1_recommends_the_mapped_train_with_a_managed_starter_and_keeps_the_baseline() -> None:
    result = advice()
    assert result.status == "recommended" and str(result.candidate) == "org.springframework.cloud:spring-cloud-dependencies:2025.1.5"
    assert result.baseline.boot == "4.1.3" and STATIC_LABEL in result.labels
    assert result.declarations[0].count("<scope>import</scope>") == 1
    assert result.declarations[1:] == (
        "<dependency><groupId>org.springframework.cloud</groupId><artifactId>spring-cloud-starter-config</artifactId></dependency>",
    )  # managed version omitted; the webmvc starter is not this BOM's, and an unknown id invents nothing
    facts = dict(result.facts)
    assert facts["publication"].status == "published" and facts["cloud support"].status == "supported"
    rendered = render(facts_result("advice", result), 8192)
    assert "Initializr: https://start.spring.io/dependencies?bootVersion=4.1.3 (observed 2026-12-04T18:56:24Z)" in rendered
    assert "official snapshot:" in rendered and "Central:" in rendered and "resolved build" in rendered


def test_case_2_an_unsupported_pairing_is_not_recommended_and_names_the_official_alternate() -> None:
    old = Baseline(17, "java.version", "3.5.4", "org.springframework.boot:spring-boot-starter-parent:3.5.4", None)
    result = advice(base=old, initializr=initializr("3.5.4"))  # an Initializr map that disagrees with the official rows
    assert result.status == "not_recommended" and result.declarations == ()
    facts = dict(result.facts)
    assert facts["compatibility"].status == "incompatible" and facts["disagreement"].status == "disagreement"
    assert result.alternates == ("2025.0",)


def test_outage_leaves_unknown_and_an_official_fallback_is_labelled() -> None:
    down = Observed("unknown", reason="http_503")
    assert advice(initializr=down, publication=None).status == "unknown"
    fallback = advice(initializr=down, publication=publication("2025.1.5", "2025.1.4"))
    assert fallback.status == "recommended" and FALLBACK_LABEL in fallback.labels
    assert fallback.candidate is not None and fallback.candidate.version == "2025.1.5"  # newest stable verified in the train
    assert fallback.declarations[1:] == ()  # no Initializr map: no starter coordinates are invented
    older = advice(initializr=down, publication=publication("2025.1.4"))
    assert older.candidate is not None and older.candidate.version == "2025.1.4"  # a newer listed-only version is skipped


def test_publication_unknown_and_stale_never_become_none() -> None:
    unknown = advice(publication=Publication(Observed("unknown", reason="http_500")))
    assert unknown.status == "unknown" and dict(unknown.facts)["publication"].status == "unknown"
    listed_only = advice(publication=publication())
    assert listed_only.status == "unknown" and dict(listed_only.facts)["publication"].status == "listed"
    missing = advice(initializr=initializr("4.1.3", "2025.1.9"), publication=publication("2025.1.5", stale=True))
    assert dict(missing.facts)["publication"].status == "unknown"  # not listed in a stale list is not "unpublished"


def test_prerelease_and_out_of_support_only_on_explicit_request() -> None:
    rc = initializr("4.1.3", "2026.0.0-RC1")
    assert advice(initializr=rc, publication=publication("2026.0.0-RC1")).status == "not_recommended"
    explicit = advice(initializr=rc, publication=publication("2026.0.0-RC1"), allow_prerelease=True)
    assert dict(explicit.facts)["publication"].status == "published"
    ended_rows = load_support(
        snapshot(
            row("cloud_train", "2025.1", boot_generations=["4.1"], support_end="2026-01-31"),
            row("boot_requirements", "4.1", java_min=17, java_max=27),
        )
    )
    assert advice(rows=ended_rows).status == "not_recommended"
    assert advice(rows=ended_rows, allow_unsupported=True).status == "recommended"


def test_an_alternate_baseline_is_a_labelled_separate_proposal() -> None:
    alternate = Baseline(21, None, "4.1.3", None, None, alternate=True)
    result = advice(base=alternate)
    assert any("separate proposal" in label for label in result.labels)
    no_boot = advice(base=Baseline(21, None, None, None, None))
    assert no_boot.status == "unknown" and no_boot.candidate is None


def test_capabilities_list_offered_boot_versions() -> None:
    body = json.dumps({"bootVersion": {"values": [{"id": "4.2.1-SNAPSHOT"}, {"id": "4.1.3"}, {"id": "../x"}]}}).encode()
    assert parse_capabilities(body) == ("4.2.1-SNAPSHOT", "4.1.3")
    with pytest.raises(EvidenceInvalid):
        parse_capabilities(b"[]")


def test_cloud_advice_needs_the_java_baseline_and_current_evidence() -> None:
    """Codex CP2 5: a Java release outside the Boot line's range is never recommended, an unknown one is not recommended
    either, a stale train row decides no compatibility, and stale Initializr data never picks the train."""
    java_11 = advice(base=Baseline(11, "java.version", "4.1.3", BASE.boot_source, None))
    assert java_11.status == "not_recommended" and dict(java_11.facts)["java"].status == "incompatible"
    no_java = advice(base=Baseline(None, None, "4.1.3", BASE.boot_source, None))
    assert no_java.status == "unknown" and dict(no_java.facts)["java"].status == "unknown"
    stale_train = load_support(
        snapshot(
            row("boot_requirements", "4.1", java_min=17, java_max=27),
            row("cloud_train", "2025.1", boot_generations=["4.1"], observed_utc="2026-09-01T00:00:00Z"),  # undated, past 30 days
        )
    )
    old = advice(rows=stale_train)
    assert dict(old.facts)["compatibility"].status == "unknown" and old.status == "unknown"
    assert old.alternates == ()  # a stale row is no current official train
    stale_map = replace(initializr("4.1.3"), stale=True)
    fallback = advice(initializr=stale_map, publication=publication("2025.1.5", "2025.1.4"))
    assert dict(fallback.facts)["initializr"].status == "unknown" and FALLBACK_LABEL in fallback.labels
    assert fallback.status == "recommended" and fallback.candidate is not None and fallback.candidate.version == "2025.1.5"
    assert advice(initializr=stale_map, publication=publication("2025.1.5", stale=True)).candidate is None  # no current source
    # Codex CP2 re-review 5: a current Initializr map with a stale or undated Central list makes no current publication claim
    stale_list = advice(publication=publication("2025.1.5", stale=True))
    undated = publication("2025.1.5")
    undated_list = advice(publication=replace(undated, versions=replace(undated.versions, observed_utc=None)))
    for result in (stale_list, undated_list):
        assert dict(result.facts)["publication"].status == "unknown" and result.status == "unknown", result.facts
    # CP2 Fable review of 4a3a9bb, 4: an unlisted version on an undated list is unknown, never unpublished
    unlisted = Observed("observed", None, metadata("org.springframework.cloud", "spring-cloud-dependencies", "2025.1.4"))
    gap = advice(publication=Publication(unlisted, {}))
    assert dict(gap.facts)["publication"].status == "unknown" and gap.status == "unknown", gap.facts
    # CP2 Fable review of 4a3a9bb, 6: an undated Initializr answer or Central list is not current either
    assert dict(advice(initializr=replace(initializr("4.1.3"), observed_utc=None)).facts)["initializr"].status == "unknown"
    listed = Observed("observed", None, metadata("org.x", "lib", "2", "1"))
    assert lookup_result(("org.x", "lib"), listed, allow_prerelease=False).status == "partial"


def test_a_current_support_claim_expires_at_its_stated_end() -> None:
    supported = support_fact(ROWS, "cloud_train", "2025.1.5", TODAY)  # 2025.1 support ends 2027-07-31
    assert supported.status == "supported" and supported.citations[0].expires_utc == "2027-08-01T00:00:00Z"
    assert support_fact(ROWS, "boot_support", "3.4.1", TODAY).citations[0].expires_utc is None  # an ended claim states no expiry


# --- O1 ---------------------------------------------------------------------------------------------------------------


def test_slots_map_to_attributable_outcomes() -> None:
    at = "2026-12-04T18:58:00Z"
    matched = outcome_from_slot(
        "a:b:1", {"ids": ["GHSA-x"], "vulns_present": True, "continuation": False}, observed_utc=at, empty_qualified=True
    )
    assert matched.status == "matched" and matched.citations == ("https://osv.dev/vulnerability/GHSA-x",)
    paged = outcome_from_slot(
        "a:b:1", {"ids": ["GHSA-x"], "vulns_present": True, "continuation": True}, observed_utc=at, empty_qualified=True
    )
    assert paged.status == "matched" and paged.incomplete
    token_only = outcome_from_slot(
        "a:b:1", {"ids": [], "vulns_present": False, "continuation": True}, observed_utc=at, empty_qualified=True
    )
    assert token_only.status == "failed" and token_only.reason == "continuation_only"
    empty = {"ids": [], "vulns_present": False, "continuation": False}
    assert outcome_from_slot("a:b:1", empty, observed_utc=at, empty_qualified=True).status == "no_match"
    assert outcome_from_slot("a:b:1", empty, observed_utc=at, empty_qualified=False).reason == "empty_shape_unqualified"
    assert outcome_from_slot("a:b:1", {"invalid": True}, observed_utc=at, empty_qualified=True).status == "failed"
    assert outcome_from_slot("a:b:1", {"ids": ["bad id"]}, observed_utc=at, empty_qualified=True).reason == "invalid_id"


def test_one_source_cited_twice_keeps_its_earliest_stated_end() -> None:
    """CP2 Fable 3: two facts citing the same snapshot row time are one citation, valid only until the earlier claim ends."""
    later = Citation("official snapshot", "https://spring.io/projects", "2026-12-06T00:00:00Z", expires_utc="2027-08-01T00:00:00Z")
    sooner = replace(later, expires_utc="2027-01-01T00:00:00Z")
    facts = (("boot", Fact("supported", "x", (later,))), ("cloud", Fact("supported", "y", (sooner,))))
    result = facts_result("compatibility", Advice("unknown", BASE, None, facts, (), ()))
    assert result.citations == (sooner,)


def test_a_stale_or_undated_answer_is_never_current_coverage() -> None:
    """Codex CP2 6: a match from a stale replay stays a match, marked stale and cited stale; a stale or undated no-match is
    not coverage at all; either leaves the notice INCOMPLETE."""
    at = "2026-12-04T18:58:00Z"
    hit = {"ids": ["GHSA-x"], "vulns_present": True, "continuation": False}
    empty = {"ids": [], "vulns_present": False, "continuation": False}
    stale_hit = outcome_from_slot("a:b:1", hit, observed_utc=at, empty_qualified=True, stale=True)
    assert stale_hit.status == "matched" and stale_hit.stale
    assert outcome_from_slot("a:b:1", empty, observed_utc=at, empty_qualified=True, stale=True).reason == "stale_answer"
    assert outcome_from_slot("a:b:1", empty, observed_utc=None, empty_qualified=True).reason == "undated_answer"
    coverage = AdvisoryCoverage((stale_hit,))
    assert not coverage.complete and coverage.counts()["stale"] == 1
    assert (
        coverage.notice()
        == "Advisories (OSV): 1 matched, 0 no match; INCOMPLETE: 0 not covered, 0 with more pages not read, 1 matched only in a stale answer."
    )
    result = advisories_result(coverage)
    assert result.status == "partial" and result.citations and all(citation.stale for citation in result.citations)
    # Codex CP2 re-review 6: the observation time is checked before either kind of slot is classified
    undated_hit = outcome_from_slot("a:b:1", hit, observed_utc=None, empty_qualified=True)
    assert undated_hit.status == "matched" and undated_hit.undated
    assert outcome_from_slot("a:b:1", empty, observed_utc="yesterday", empty_qualified=True).reason == "undated_answer"
    assert outcome_from_slot("a:b:1", hit, observed_utc="yesterday", empty_qualified=True).undated
    undated_coverage = AdvisoryCoverage((undated_hit,))
    assert not undated_coverage.complete and undated_coverage.notice().endswith("1 matched only in an undated answer.")


def test_coverage_counts_and_the_fixed_notice() -> None:
    at = "2026-12-04T18:58:00Z"
    coverage = AdvisoryCoverage(
        (
            outcome_from_slot("a:b:1", {"ids": ["GHSA-x"], "continuation": False}, observed_utc=at, empty_qualified=True),
            outcome_from_slot("c:d:1", {"ids": [], "vulns_present": True}, observed_utc=at, empty_qualified=True),
            outcome_from_slot("e:f:1", {"invalid": True}, observed_utc=at, empty_qualified=True),
        )
    )
    from context_engine.dependency_evidence import AdvisoryOutcome

    coverage = AdvisoryCoverage((*coverage.outcomes, AdvisoryOutcome("com.acme:private:1", "not_queried", reason="private")))
    assert coverage.counts() == {
        "matched": 1,
        "no_match": 1,
        "unsupported_identity": 0,
        "failed": 1,
        "not_queried": 1,
        "incomplete": 0,
        "stale": 0,
        "undated": 0,
    }
    assert not coverage.complete and "INCOMPLETE: 2 not covered" in coverage.notice()
    result = advisories_result(coverage)
    assert (
        result.status == "partial" and result.rows[0] == coverage.notice() + " [basis: estimate]" and result.citations[0].observed_utc == at
    )
    complete = AdvisoryCoverage(coverage.outcomes[:2])
    assert complete.complete and "INCOMPLETE" not in complete.notice()


# --- operations and rendering -----------------------------------------------------------------------------------------


def c(text: str) -> Coordinate:
    return parse_coordinate(text)


def edge(source: str, target: str, scope: str = "compile") -> Edge:
    return Edge(c(source), c(target), scope, "jar", "", c(target).version, scope)


def closure(frontier: tuple[FrontierStop, ...] = (), conflicts: tuple[Conflict, ...] = ()) -> ClosureResult:
    edges = (edge("r:app:1", "x:a:1"), edge("r:app:1", "x:b:1", "runtime"), edge("x:a:1", "x:lib:2"), edge("x:b:1", "x:lib:2", "runtime"))
    nodes = (c("r:app:1"), c("x:a:1"), c("x:b:1"), c("x:lib:2"))
    return ClosureResult((c("r:app:1"),), nodes, edges, conflicts, frontier, (), ())


def test_why_reports_direct_multi_hop_and_multiple_paths() -> None:
    direct = why_result(closure(), "x", "a")
    assert direct.status == "ok" and direct.rows == ("direct: r:app:1 > x:a:1 [compile] [basis: estimate]",)
    multi = why_result(closure(), "x", "lib")
    assert multi.rows[:2] == (
        "2 hops: r:app:1 > x:a:1 [compile] > x:lib:2 [compile] [basis: estimate]",
        "2 hops: r:app:1 > x:b:1 [runtime] > x:lib:2 [runtime] [basis: estimate]",
    )
    assert "more than one path" in multi.rows[-1]
    stopped = closure(frontier=(FrontierStop("not_found", "y:gone:1", ("r:app:1",)),))
    absent = why_result(stopped, "y", "gone")
    assert absent.status == "partial" and absent.reason == "below_frontier" and absent.frontier
    assert why_result(closure(), "y", "nope").status == "failed"


def test_conflicts_keep_paths_and_an_unknown_winner() -> None:
    conflict = Conflict(("x", "lib"), ("2", "3"), (("r:app:1", "x:a:1", "x:lib:2"), ("r:app:1", "x:b:1", "x:lib:3")))
    stop = FrontierStop("unmanaged_conflict", "x:lib:3", ())
    result = conflicts_result(closure(frontier=(stop,), conflicts=(conflict,)))
    assert result.status == "partial" and "winner unknown (static)" in result.rows[0] and len(result.rows) == 3
    assert conflicts_result(closure()).rows == ("no unmanaged version conflict in the estimate [basis: estimate]",)


def test_diff_marks_changes_and_carries_both_frontiers() -> None:
    base = closure()
    candidate = ClosureResult(
        base.roots, (*base.nodes[:3], c("x:lib:3"), c("x:new:1")), base.edges, (), (FrontierStop("not_found", "x:deep:1", ()),), (), ()
    )
    result = diff_result(base, candidate, "set x:lib to 3")
    assert result.rows == (
        "change: set x:lib to 3 [basis: declared]",
        "changed x:lib: 2 -> 3 [basis: estimate]",
        "added x:new:1 [basis: estimate]",
    )
    assert result.status == "partial" and result.frontier == ("candidate stop not_found: x:deep:1",)


def test_only_the_baseline_of_an_advice_is_declared() -> None:
    """The verdict, each fact, each declaration and the alternates rest on published evidence, row by row."""
    good = facts_result("advice", advice())
    assert good.bases == ("declared", *["published"] * (len(good.rows) - 1)) and any(row.startswith("declare: ") for row in good.rows)
    poor = facts_result("advice", replace(advice(), status="not_recommended", alternates=("2026.0",)))
    assert poor.rows[-1] == "official trains for Boot 4.1: 2026.0 [basis: published]"
    bare = facts_result("advice", replace(advice(), facts=(("baseline", Fact("unknown", "no Boot")), ("java", Fact("supported", "x")))))
    assert bare.rows[2:4] == ("baseline: unknown: no Boot [basis: declared]", "java: supported: x [basis: published]")


def test_every_graph_row_carries_its_own_basis() -> None:
    """Codex's review of the sealed key's design: the evaluation scores the set of labels, so one row with another row's basis hides."""
    plain = Declaration("x", "a", "jar", "", "compile", False, "1", "1", None, None)
    inventory = Inventory(
        c("x:app:1"), (c("x:parent:1"),), (c("x:bom:1"),), (plain, replace(plain, artifact="b", stop="missing")), 0, {}, ()
    )
    assert inventory_result(inventory, "").rows == (
        "module .: x:app:1 [basis: declared]",
        "parent x:parent:1 [basis: declared]",
        "bom x:bom:1 [basis: declared]",
        "dep x:a:1 [compile] declared [basis: estimate]",
        "dep x:b [compile] unread (missing) [basis: declared]",
    )
    conflict = Conflict(("x", "lib"), ("1", "2"), (("x:app:1", "x:a:1", "x:lib:1"),))
    assert why_result(closure(conflicts=(conflict,)), "x", "lib").rows[-2:] == (
        "conflict path: x:app:1 > x:a:1 > x:lib:1 [basis: estimate]",
        "x:lib is requested along more than one path [basis: estimate]",
    )
    head, path = "conflict x:lib: versions 1, 2", "  path x:app:1 > x:a:1 > x:lib:1 [basis: estimate]"
    assert conflicts_result(closure(conflicts=(conflict,))).rows == (f"{head}; winner unknown (static) [basis: estimate]", path)
    assert conflicts_result(closure(conflicts=(conflict,)), {("x", "lib"): "2"}).rows == (
        f"{head} [basis: estimate]",
        "  winner 2 [basis: native]",
        path,
    )
    less = replace(closure(), nodes=closure().nodes[:3])
    assert diff_result(closure(), less, "drop x:lib").rows[1:] == ("removed x:lib:2 [basis: estimate]",)


def test_lookup_offers_stable_by_default_and_unknown_on_failure() -> None:
    observed = Observed(
        "observed", "2026-12-04T18:57:00Z", metadata("org.springframework.cloud", "spring-cloud-dependencies", *CLOUD_VERSIONS)
    )
    result = lookup_result(("org.springframework.cloud", "spring-cloud-dependencies"), observed)
    assert result.rows[0] == "org.springframework.cloud:spring-cloud-dependencies: latest stable 2025.1.5 [basis: published]"
    assert "version 2026.0.0-RC1 (prerelease) [basis: published]" not in result.rows
    assert (
        "version 2026.0.0-RC1 (prerelease) [basis: published]"
        in lookup_result(("org.springframework.cloud", "spring-cloud-dependencies"), observed, allow_prerelease=True).rows
    )
    down = lookup_result(("a", "b"), Observed("unknown", reason="http_503"))
    assert down.status == "failed" and "unknown" in (down.reason or "")
    wrong = lookup_result(("a", "b"), observed)
    assert wrong.status == "failed" and "publication_identity" in (wrong.reason or "")


def test_render_keeps_whole_rows_and_says_what_it_cut() -> None:
    from context_engine.dependency_evidence import OperationResult

    result = OperationResult(
        "inventory", "ok", tuple(f"dep org.x:lib{i}:1.0 [compile] declared" for i in range(200)), frontier=("note limit",)
    )
    for budget in (512, 1024, 8192):
        text = render(result, budget)
        assert len(text.encode()) <= budget
        assert all(line.startswith(("deps.", "label:", "dep org.x:lib", "shown ", "frontier:", "note ")) for line in text.splitlines())
    cut = render(result, 1024)
    assert "shown " in cut and " of 200 rows" in cut
    assert "of 200 rows" not in render(OperationResult("inventory", "ok", result.rows[:3]), 8192)
    assert render(result, 40).startswith("deps.inventory: ok")


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"versions": {"not a version": "available"}}', b'{"versions": []}'])
def test_a_pypi_summary_that_cannot_be_read_is_unknown_never_unpublished(body: bytes) -> None:
    """#334 site: a malformed Gateway summary says "publication unknown", never that nothing is published."""
    from context_engine.dependency_evidence import Observed, pypi_lookup_result

    result = pypi_lookup_result("idna", Observed(status="observed", observed_utc="2026-12-11T00:00:00Z", body=body))
    assert result.status == "failed" and result.reason == "publication unknown (pypi_summary_malformed)"
