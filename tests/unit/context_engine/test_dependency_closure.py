"""Plan 12.17 control M1: the static effective model and the runtime-closure walk over an injected exact-model reader."""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Callable

import pytest

from context_engine.dependency import ModelUnavailable, walk_maven_closure
from context_engine.maven_model import Coordinate, PomModel, parse_coordinate, project_pom


def dep(gav: str, *, scope: str = "", optional: bool = False, excl: str = "", kind: str = "") -> str:
    group, artifact, *version = gav.split(":")
    out = f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
    out += f"<version>{version[0]}</version>" if version and version[0] else ""
    out += f"<type>{kind}</type>" if kind else ""
    out += f"<scope>{scope}</scope>" if scope else ""
    out += "<optional>true</optional>" if optional else ""
    if excl:
        eg, ea = excl.split(":")
        out += f"<exclusions><exclusion><groupId>{eg}</groupId><artifactId>{ea}</artifactId></exclusion></exclusions>"
    return out + "</dependency>"


def pom(gav: str, *, parent: str = "", props: str = "", managed: str = "", deps: str = "", extra: str = "") -> bytes:
    group, artifact, version = gav.split(":")
    body = '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
    if parent:
        pg, pa, pv = parent.split(":")
        body += f"<parent><groupId>{pg}</groupId><artifactId>{pa}</artifactId><version>{pv}</version></parent>"
    body += f"<groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version>"
    body += f"<properties>{props}</properties>" if props else ""
    body += f"<dependencyManagement><dependencies>{managed}</dependencies></dependencyManagement>" if managed else ""
    body += f"<dependencies>{deps}</dependencies>" if deps else ""
    return (body + extra + "</project>").encode()


class Repo:
    """An exact-model reader over in-memory POM bytes; records every identity asked for."""

    def __init__(self, *poms: bytes) -> None:
        self.models: dict[Coordinate, PomModel] = {}
        for data in poms:
            model = project_pom(data)
            group = model.group or (model.parent.group if model.parent else "")
            version = model.version or (model.parent.version if model.parent else "")
            self.models[parse_coordinate(f"{group}:{model.artifact}:{version}")] = model
        self.asked: list[Coordinate] = []

    def __call__(self, identity: Coordinate) -> PomModel:
        self.asked.append(identity)
        if identity not in self.models:
            raise ModelUnavailable("not_found")
        return self.models[identity]


def walk(repo: Repo, *roots: str):  # type: ignore[no-untyped-def]
    return walk_maven_closure(tuple(parse_coordinate(root) for root in roots), repo)


def gavs(result) -> set[str]:  # type: ignore[no-untyped-def]
    return {str(node) for node in result.nodes}


def test_parent_properties_and_management_reach_the_child() -> None:
    repo = Repo(
        pom("org.p:parent:1", props="<lib.version>2.0</lib.version>", managed=dep("org.m:managed:5")),
        pom("org.app:app:1", parent="org.p:parent:1", deps=dep("org.l:lib:${lib.version}") + dep("org.m:managed")),
        pom("org.l:lib:2.0"),
        pom("org.m:managed:5"),
    )
    result = walk(repo, "org.app:app:1")
    assert gavs(result) == {"org.app:app:1", "org.l:lib:2.0", "org.m:managed:5"}
    assert result.complete
    assert [str(identity) for identity in repo.asked][:2] == ["org.app:app:1", "org.p:parent:1"]


def test_explicit_management_beats_imports_and_the_first_import_wins() -> None:
    repo = Repo(
        pom("org.b:first:1", managed=dep("org.x:x:1") + dep("org.y:y:1")),
        pom("org.b:second:1", managed=dep("org.x:x:2") + dep("org.y:y:2") + dep("org.z:z:2")),
        pom(
            "org.app:app:1",
            managed=dep("org.b:first:1", scope="import", kind="pom") + dep("org.b:second:1", scope="import", kind="pom") + dep("org.y:y:9"),
            deps=dep("org.x:x") + dep("org.y:y") + dep("org.z:z"),
        ),
        pom("org.x:x:1"),
        pom("org.y:y:9"),
        pom("org.z:z:2"),
    )
    assert gavs(walk(repo, "org.app:app:1")) == {"org.app:app:1", "org.x:x:1", "org.y:y:9", "org.z:z:2"}


def test_root_management_governs_transitive_versions_and_scope_rules_apply() -> None:
    repo = Repo(
        pom(
            "org.app:app:1",
            managed=dep("org.t:t:3") + dep("org.blocked:blocked:1", scope="provided"),
            deps=dep("org.a:a:1") + dep("org.test:junit:1", scope="test") + dep("org.p:prov:1", scope="provided"),
        ),
        pom(
            "org.a:a:1",
            deps=dep("org.t:t:1") + dep("org.r:r:1", scope="runtime") + dep("org.o:o:1", optional=True) + dep("org.blocked:blocked:1"),
        ),
        pom("org.t:t:3"),
        pom("org.r:r:1", deps=dep("org.c:c:1")),
        pom("org.c:c:1"),
    )
    result = walk(repo, "org.app:app:1")
    assert gavs(result) == {"org.app:app:1", "org.a:a:1", "org.t:t:3", "org.r:r:1", "org.c:c:1"}
    scopes = {str(edge.target): edge.scope for edge in result.edges}
    assert scopes["org.r:r:1"] == "runtime" and scopes["org.c:c:1"] == "runtime"
    assert next(edge for edge in result.edges if str(edge.target) == "org.t:t:3").declared_version == "1"
    assert result.complete


@pytest.mark.parametrize("scope", ["test", "provided"])
@pytest.mark.parametrize("scope_from_local_management", [False, True], ids=["explicit", "local-management"])
def test_root_management_does_not_admit_a_non_runtime_transitive_request(scope: str, scope_from_local_management: bool) -> None:
    local_management = dep("org.x:x:1", scope=scope) if scope_from_local_management else ""
    request = dep("org.x:x:1") if scope_from_local_management else dep("org.x:x:1", scope=scope)
    repo = Repo(
        pom("org.app:app:1", managed=dep("org.x:x:1", scope="compile"), deps=dep("org.a:a:1")),
        pom("org.a:a:1", managed=local_management, deps=request),
        pom("org.x:x:1"),
    )

    result = walk(repo, "org.app:app:1")

    assert gavs(result) == {"org.app:app:1", "org.a:a:1"}
    assert _scopes(result) == {"app->a": ("compile", "compile")}
    assert parse_coordinate("org.x:x:1") not in repo.asked
    assert result.complete


@pytest.mark.parametrize("scope", ["test", "provided"])
def test_root_direct_dependency_preserves_a_non_runtime_transitive_request_edge(scope: str) -> None:
    repo = Repo(
        pom(
            "org.app:app:1",
            managed=dep("org.x:x:1", scope="runtime"),
            deps=dep("org.a:a:1") + dep("org.x:x:1", scope="compile"),
        ),
        pom("org.a:a:1", deps=dep("org.x:x:1", scope=scope)),
        pom("org.x:x:1"),
    )

    result = walk(repo, "org.app:app:1")

    assert _scopes(result) == {
        "app->a": ("compile", "compile"),
        "app->x": ("compile", "runtime"),
        "a->x": ("compile", "runtime"),
    }
    assert result.complete


def test_a_system_path_on_a_filtered_scope_keeps_its_frontier_stop() -> None:
    request = dep("org.x:x:1", scope="test").replace("</dependency>", "<systemPath>/x.jar</systemPath></dependency>")
    repo = Repo(
        pom("org.app:app:1", managed=dep("org.x:x:1", scope="compile"), deps=dep("org.a:a:1")),
        pom("org.a:a:1", deps=request),
    )

    result = walk(repo, "org.app:app:1")

    assert gavs(result) == {"org.app:app:1", "org.a:a:1"}
    assert [(stop.reason, stop.subject) for stop in result.frontier] == [("system_scope", "org.x:x")]


def test_a_name_that_never_resolves_is_no_open_end_where_the_entry_is_never_in_the_graph() -> None:
    """Netty's published POMs: a classifier of the build machine on optional and test entries. Maven leaves both out, whatever their name."""

    def native(artifact: str, inner: str) -> str:
        return (
            f"<dependency><groupId>org.n</groupId><artifactId>{artifact}</artifactId><version>1</version>"
            f"<classifier>${{os.detected}}</classifier>{inner}</dependency>"
        )

    never = [native("tls", "<optional>true</optional>"), *(native("tls", f"<scope>{scope}</scope>") for scope in ("test", "provided"))]
    for entry in never:
        repo = Repo(pom("org.app:app:1", deps=dep("org.a:a:1")), pom("org.a:a:1", deps=entry))
        result = walk(repo, "org.app:app:1")
        assert (gavs(result), result.frontier) == ({"org.app:app:1", "org.a:a:1"}, ()), entry
    for inner in ("", "<scope>runtime</scope>", "<optional>false</optional>"):  # it may be in the graph, and its name is not known
        repo = Repo(pom("org.app:app:1", deps=dep("org.a:a:1")), pom("org.a:a:1", deps=native("tls", inner)))
        assert [stop.reason for stop in walk(repo, "org.app:app:1").frontier] == ["unresolved_interpolation"]
    tested = pom("org.a:a:1", managed=native("tls", "<scope>test</scope>"), deps=native("tls", ""))  # the scope is not on the entry itself
    assert [stop.reason for stop in walk(Repo(pom("org.app:app:1", deps=dep("org.a:a:1")), tested), "org.app:app:1").frontier]
    assert walk(Repo(pom("org.app:app:1", deps=native("tls", "<scope>test</scope>"))), "org.app:app:1").frontier == ()
    # Maven refuses a model that holds one of these, whatever the entry's scope
    for entry in (dep("org.n:${undefined}:1", optional=True), native("tls", "<scope>test</scope><systemPath>/tls.jar</systemPath>")):
        repo = Repo(pom("org.app:app:1", deps=dep("org.a:a:1")), pom("org.a:a:1", deps=entry))
        assert [stop.reason for stop in walk(repo, "org.app:app:1").frontier] == ["unresolved_interpolation"]
    own = Repo(pom("org.app:app:1", deps=native("tls", "<optional>true</optional>")))  # the project's own optional entry is in its graph
    assert [stop.reason for stop in walk(own, "org.app:app:1").frontier] == ["unresolved_interpolation"]


def test_direct_optional_is_kept_and_exclusions_propagate_down_the_path() -> None:
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.o:o:1", optional=True) + dep("org.a:a:1", excl="org.gone:*")),
        pom("org.o:o:1"),
        pom("org.a:a:1", deps=dep("org.b:b:1")),
        pom("org.b:b:1", deps=dep("org.gone:g:1")),
    )
    assert gavs(walk(repo, "org.app:app:1")) == {"org.app:app:1", "org.o:o:1", "org.a:a:1", "org.b:b:1"}


def test_unmanaged_conflict_keeps_both_paths_stops_below_and_is_incomplete() -> None:
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1") + dep("org.b:b:1")),
        pom("org.a:a:1", deps=dep("org.c:c:1")),
        pom("org.b:b:1", deps=dep("org.c:c:2")),
        pom("org.c:c:1", deps=dep("org.below:x:1")),
        pom("org.c:c:2"),
        pom("org.below:x:1", deps=dep("org.deeper:y:1") + dep("org.deeper:y:2")),
        pom("org.deeper:y:1"),
        pom("org.deeper:y:2"),
    )
    result = walk(repo, "org.app:app:1")
    [conflict] = result.conflicts  # the conflict found below the first one does not count
    assert conflict.key == ("org.c", "c") and conflict.versions == ("1", "2")
    assert {path[1] for path in conflict.paths} == {"org.a:a:1", "org.b:b:1"}
    assert "org.below:x:1" not in gavs(result) and {"org.c:c:1", "org.c:c:2"} <= gavs(result)
    assert {stop.reason for stop in result.frontier} == {"unmanaged_conflict"}
    assert not result.complete


def test_a_conflict_found_after_its_first_version_expanded_prunes_that_subtree() -> None:
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1") + dep("org.b:b:1")),
        pom("org.a:a:1", deps=dep("org.c:c:1")),
        pom("org.b:b:1", deps=dep("org.d:d:1")),
        pom("org.d:d:1", deps=dep("org.c:c:2")),  # c:2 is requested only after c:1 has expanded
        pom("org.c:c:1", deps=dep("org.below:x:1")),
        pom("org.c:c:2"),
        pom("org.below:x:1"),
    )
    result = walk(repo, "org.app:app:1")
    [conflict] = result.conflicts
    assert conflict.key == ("org.c", "c")
    assert "org.below:x:1" not in gavs(result) and "org.below:x:1" in {str(identity) for identity in result.pruned}
    assert all("org.below" not in str(edge.target) for edge in result.edges)


def test_an_identity_skipped_online_that_is_no_accepted_conflict_stops_as_uncertain_precedence() -> None:
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1") + dep("org.b:b:1") + dep("org.e:e:1")),
        pom("org.a:a:1", deps=dep("org.c:c:1")),
        pom("org.b:b:1", deps=dep("org.d:d:1")),
        pom("org.d:d:1", deps=dep("org.c:c:2")),  # c:2 arrives after c:1 expanded and requested k:2
        pom("org.e:e:1", deps=dep("org.f:f:1")),
        pom("org.c:c:1", deps=dep("org.k:k:2")),  # k:2 only below the conflict
        pom("org.c:c:2"),
        pom("org.f:f:1", deps=dep("org.k:k:1")),  # k:1 by an independent path
        pom("org.k:k:1", deps=dep("org.leaf:leaf:1")),
        pom("org.k:k:2"),
        pom("org.leaf:leaf:1"),
    )
    result = walk(repo, "org.app:app:1")
    assert [conflict.key for conflict in result.conflicts] == [("org.c", "c")]
    assert ("uncertain_precedence", "org.k:k:1") in {(stop.reason, stop.subject) for stop in result.frontier}
    assert not result.complete


def _kept_through_another_parent(*, second: bool) -> Repo:
    """#866: p is first reached below the accepted conflict on c, and kept through x -> y (and a longer m -> n -> o route)."""
    extra = dep("org.s:s:1") if second else ""
    return Repo(
        pom(
            "org.app:app:1",
            deps=dep("org.b:b:1") + dep("org.a:a:1") + dep("org.x:x:1") + dep("org.r:r:1") + dep("org.m:m:1") + extra,
        ),
        pom("org.b:b:1", deps=dep("org.c:c:1")),
        pom("org.a:a:1", deps=dep("org.d:d:1")),
        pom("org.d:d:1", deps=dep("org.c:c:2")),  # c:2 is requested after c:1 expanded
        pom("org.c:c:1", deps=dep("org.p:p:1")),  # p is first reached below c:1
        pom("org.c:c:2"),
        pom("org.x:x:1", deps=dep("org.y:y:1")),
        pom("org.y:y:1", deps=dep("org.p:p:1")),  # p is also kept through x -> y
        pom("org.m:m:1", deps=dep("org.n:n:1")),
        pom("org.n:n:1", deps=dep("org.o:o:1")),
        pom("org.o:o:1", deps=dep("org.p:p:1")),  # and through a longer route
        pom("org.p:p:1", deps=dep("org.k:k:1")),
        pom("org.r:r:1", deps=dep("org.k:k:2")),
        pom("org.s:s:1", deps=dep("org.k:k:1")),
        pom("org.k:k:1"),
        pom("org.k:k:2"),
    )


def test_a_requester_first_reached_below_a_conflict_but_kept_through_another_parent_still_asks() -> None:
    """#866 / #864 item 1: liveness is reachability over the walk's edges without crossing an earlier accepted conflict, not
    the requester's first path; the witness is the shortest such path, and the conflict's last hops are the graph's edges."""
    result = walk(_kept_through_another_parent(second=True), "org.app:app:1")
    assert [conflict.key for conflict in result.conflicts] == [("org.c", "c"), ("org.k", "k")]
    k = result.conflicts[1]
    assert k.paths == (
        ("org.app:app:1", "org.s:s:1", "org.k:k:1"),
        ("org.app:app:1", "org.x:x:1", "org.y:y:1", "org.p:p:1", "org.k:k:1"),
        ("org.app:app:1", "org.r:r:1", "org.k:k:2"),
    )
    into_k = {(str(e.source), str(e.target)) for e in result.edges if e.target.key == ("org.k", "k")}
    assert {(path[-2], path[-1]) for path in k.paths} == into_k
    assert walk(_kept_through_another_parent(second=True), "org.app:app:1").conflicts == result.conflicts  # deterministic


def test_without_a_second_requester_the_kept_requester_alone_makes_the_conflict() -> None:
    """#866: before the fix k was no conflict and one version stopped as uncertain_precedence."""
    result = walk(_kept_through_another_parent(second=False), "org.app:app:1")
    assert [conflict.key for conflict in result.conflicts] == [("org.c", "c"), ("org.k", "k")]
    reasons = {(stop.reason, stop.subject) for stop in result.frontier}
    assert ("unmanaged_conflict", "org.k:k:1") in reasons and not any(r == "uncertain_precedence" for r, _ in reasons)


def test_a_governor_for_another_classifier_resolves_nothing() -> None:
    repo = Repo(
        pom(
            "org.app:app:1",
            managed="<dependency><groupId>org.c</groupId><artifactId>c</artifactId><version>3</version>"
            "<classifier>tests</classifier></dependency>",
            deps=dep("org.a:a:1") + dep("org.b:b:1"),
        ),
        pom("org.a:a:1", deps=dep("org.c:c:1")),
        pom("org.b:b:1", deps=dep("org.c:c:2")),
        pom("org.c:c:1"),
        pom("org.c:c:2"),
    )
    assert [conflict.key for conflict in walk(repo, "org.app:app:1").conflicts] == [("org.c", "c")]


def test_a_governed_classifier_artifact_does_not_conflict_with_the_plain_artifact() -> None:
    tests_c = "<dependency><groupId>org.c</groupId><artifactId>c</artifactId><classifier>tests</classifier></dependency>"
    repo = Repo(
        pom(
            "org.app:app:1",
            managed=tests_c.replace("</artifactId>", "</artifactId><version>3</version>"),
            deps=dep("org.a:a:1") + dep("org.b:b:1"),
        ),
        pom("org.a:a:1", deps=tests_c.replace("</artifactId>", "</artifactId><version>9</version>")),
        pom("org.b:b:1", deps=dep("org.c:c:1")),
        pom("org.c:c:1"),
        pom("org.c:c:3"),
    )
    result = walk(repo, "org.app:app:1")
    assert result.conflicts == ()  # Maven mediates by group, artifact, type and classifier: these are two artifacts
    assert {"org.c:c:1", "org.c:c:3"} <= gavs(result)


def test_a_managed_or_direct_disagreement_is_not_a_conflict() -> None:
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1") + dep("org.c:c:3")),
        pom("org.a:a:1", deps=dep("org.c:c:1")),
        pom("org.c:c:3"),
        pom("org.c:c:1", deps=dep("org.below:b:1")),
        pom("org.below:b:1"),
    )
    result = walk(repo, "org.app:app:1")
    assert result.conflicts == () and result.complete
    # Nearest wins for a direct declaration: the losing request and everything only below it are off the classpath.
    assert gavs(result) == {"org.app:app:1", "org.a:a:1", "org.c:c:3"}
    assert {(str(e.source), str(e.target), e.declared_version) for e in result.edges} >= {("org.a:a:1", "org.c:c:3", "1")}


def test_a_versionless_management_entry_resolves_nothing() -> None:
    repo = Repo(
        pom(
            "org.app:app:1",
            managed="<dependency><groupId>org.c</groupId><artifactId>c</artifactId><scope>runtime</scope></dependency>",
            deps=dep("org.a:a:1") + dep("org.b:b:1"),
        ),
        pom("org.a:a:1", deps=dep("org.c:c:1")),
        pom("org.b:b:1", deps=dep("org.c:c:2")),
        pom("org.c:c:1"),
        pom("org.c:c:2"),
    )
    assert [conflict.key for conflict in walk(repo, "org.app:app:1").conflicts] == [("org.c", "c")]


def test_root_management_exclusions_apply_to_transitive_edges() -> None:
    managed = "<dependency><groupId>org.b</groupId><artifactId>b</artifactId><version>1</version><exclusions><exclusion><groupId>org.g</groupId><artifactId>g</artifactId></exclusion></exclusions></dependency>"
    repo = Repo(
        pom("org.app:app:1", managed=managed, deps=dep("org.a:a:1")),
        pom("org.a:a:1", deps=dep("org.b:b:1")),
        pom("org.b:b:1", deps=dep("org.g:g:1")),
        pom("org.g:g:1"),
    )
    assert "org.g:g:1" not in gavs(walk(repo, "org.app:app:1"))


def test_each_identity_expands_once_at_its_nearest_path_with_that_paths_exclusions() -> None:
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.x:x:1", excl="org.y:y") + dep("org.d:d:1")),
        pom("org.d:d:1", deps=dep("org.x:x:1")),
        pom("org.x:x:1", deps=dep("org.y:y:1")),
        pom("org.y:y:1"),
    )
    result = walk(repo, "org.app:app:1")
    assert "org.y:y:1" not in gavs(result)
    assert len([edge for edge in result.edges if str(edge.target) == "org.x:x:1"]) == 2  # both justified incoming edges stay


def test_scope_exclusions_and_children_follow_the_nearest_occurrence_only() -> None:
    """#870 option A (operator, 2026-12-11): Maven's nearest-wins, which offline Maven 3.9.6 matched on M5a case 4. A farther
    compile occurrence neither widens the nearest runtime occurrence's edges nor restores what its `*:*` exclusion removed."""
    repo = Repo(
        pom(
            "org.app:app:1",
            deps=dep("org.h:h:1", scope="runtime") + dep("org.w:w:1", excl="*:*") + dep("org.g:g:1") + dep("org.v:v:1"),
        ),
        pom("org.g:g:1", deps=dep("org.h:h:1")),  # a farther compile occurrence of h
        pom("org.v:v:1", deps=dep("org.w:w:1")),  # a farther occurrence of w without the exclusion
        pom("org.h:h:1", deps=dep("org.c:c:1")),
        pom("org.w:w:1", deps=dep("org.s:s:1")),
        pom("org.c:c:1"),
        pom("org.s:s:1"),
    )
    result = walk(repo, "org.app:app:1")
    from_h = [edge for edge in result.edges if str(edge.source) == "org.h:h:1"]
    assert [(str(edge.target), edge.scope) for edge in from_h] == [("org.c:c:1", "runtime")]  # expanded once, at runtime
    assert not any(str(edge.source) == "org.w:w:1" for edge in result.edges) and "org.s:s:1" not in gavs(result)
    assert {str(edge.source) for edge in result.edges if str(edge.target) == "org.w:w:1"} == {"org.app:app:1", "org.v:v:1"}


def test_last_declaration_wins_within_one_model() -> None:
    repo = Repo(pom("org.app:app:1", deps=dep("org.c:c:1") + dep("org.c:c:2")), pom("org.c:c:2"))
    assert gavs(walk(repo, "org.app:app:1")) == {"org.app:app:1", "org.c:c:2"}


def test_explicit_profiles_apply_to_the_root_build_only() -> None:
    profile = "<profiles><profile><id>extra</id><dependencies>" + dep("org.p:p:1") + "</dependencies></profile></profiles>"
    repo = Repo(pom("org.app:app:1", deps=dep("org.a:a:1"), extra=profile), pom("org.a:a:1", extra=profile), pom("org.p:p:1"))
    result = walk_maven_closure((parse_coordinate("org.app:app:1"),), repo, active_profiles=frozenset({"extra"}))
    assert {(str(e.source), str(e.target)) for e in result.edges} == {("org.app:app:1", "org.a:a:1"), ("org.app:app:1", "org.p:p:1")}
    assert walk(repo, "org.app:app:1").edges[0].target == parse_coordinate("org.a:a:1")


def test_limits_stop_with_their_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from context_engine import dependency

    chain = [pom(f"org.n:n{i}:1", deps=dep(f"org.n:n{i + 1}:1")) for i in range(6)] + [pom("org.n:n6:1")]
    monkeypatch.setattr(dependency, "MAX_DEPTH", 3)
    assert {stop.reason for stop in walk(Repo(*chain), "org.n:n0:1").frontier} == {"depth_limit"}
    monkeypatch.setattr(dependency, "MAX_DEPTH", 24)
    monkeypatch.setattr(dependency, "MAX_NODES", 3)
    assert {stop.reason for stop in walk(Repo(*chain), "org.n:n0:1").frontier} == {"size_limit"}
    monkeypatch.setattr(dependency, "MAX_NODES", 512)
    monkeypatch.setattr(dependency, "MAX_EDGES", 2)
    assert {stop.reason for stop in walk(Repo(*chain), "org.n:n0:1").frontier} == {"size_limit"}
    monkeypatch.setattr(dependency, "MAX_PARENT_DEPTH", 2)
    parents = Repo(pom("org.q:q0:1", parent="org.q:q1:1"), pom("org.q:q1:1", parent="org.q:q2:1"), pom("org.q:q2:1"))
    assert [stop.reason for stop in walk(parents, "org.q:q0:1").frontier] == ["parent_depth"]


@pytest.mark.parametrize(
    ("deps", "reason"),
    [
        (dep("org.x:x:${undefined}"), "unresolved_interpolation"),
        (dep("org.x:x:[1,2)"), "version_range"),
        (dep("org.x:x:1", scope="system"), "system_scope"),
        (dep("org.x:x"), "missing_version"),
        (dep("org.x:x:1", kind="war"), "unsupported_type"),
        (dep("org.x:x:1"), "not_found"),
        (dep("org.x:x:LATEST"), "dynamic_version"),
        (dep("org.x:x:1.0-SNAPSHOT"), "dynamic_version"),
        (dep("org.moved:m:1"), "relocated"),
    ],
)
def test_frontier_stops_carry_their_reason_and_path(deps: str, reason: str) -> None:
    moved = pom(
        "org.moved:m:1", extra="<distributionManagement><relocation><groupId>org.new</groupId></relocation></distributionManagement>"
    )
    repo = Repo(pom("org.app:app:1", deps=deps + dep("org.ok:ok:1")), pom("org.ok:ok:1"), moved)
    result = walk(repo, "org.app:app:1")
    assert "org.ok:ok:1" in gavs(result)  # only the affected frontier stops
    assert [stop.reason for stop in result.frontier] == [reason]
    assert not result.complete


def test_parent_and_import_cycles_and_identity_mismatch_stop() -> None:
    cycle = Repo(pom("org.a:a:1", parent="org.b:b:1"), pom("org.b:b:1", parent="org.a:a:1"))
    assert [stop.reason for stop in walk(cycle, "org.a:a:1").frontier] == ["parent_cycle"]
    imports = Repo(pom("org.a:a:1", managed=dep("org.a:a:1", scope="import", kind="pom")))
    assert [stop.reason for stop in walk(imports, "org.a:a:1").frontier] == ["import_cycle"]
    liar = Repo(pom("org.real:a:1"))
    liar.models[parse_coordinate("org.asked:a:1")] = liar.models.pop(parse_coordinate("org.real:a:1"))
    assert [stop.reason for stop in walk(liar, "org.asked:a:1").frontier] == ["identity_mismatch"]


def test_each_unselected_profile_and_declared_repository_is_a_note_of_its_kind() -> None:
    profile = (
        "<profiles><profile><id>os</id><activation><os><family>unix</family></os></activation><dependencies>"
        + dep("org.n:n:1")
        + "</dependencies></profile></profiles>"
    )
    repo = Repo(pom("org.app:app:1", extra=profile), pom("org.r:r:1", extra="<repositories/>"))
    app = walk(repo, "org.app:app:1")
    assert app.notes == ("profile_conditional:org.app:app:1:os", "profile_inputs:org.app:app:1:os")
    assert not app.complete
    assert walk(repo, "org.r:r:1").notes == ("repositories:org.r:r:1",)
    # the case contract's note rule (Task 6 rehearsal): a profile that is never activated and changes nothing is still noted
    inert = Repo(pom("org.i:i:1", extra="<profiles><profile><id>release</id></profile></profiles>"))
    assert walk(inert, "org.i:i:1").notes == ("profile_inactive:org.i:i:1:release",)
    assert not walk(inert, "org.i:i:1").complete  # every kind still marks the answer incomplete until Task 7's native check


def test_repositories_inside_a_profile_are_noted_and_plugin_repositories_are_not() -> None:
    # #871: the Spring Cloud BOMs declare their repositories only inside a profile; the ee4j parents inside default ones
    cloud = "<profiles><profile><id>spring</id><repositories><repository><id>s</id><url>https://repo.spring.io/milestone</url></repository></repositories></profile></profiles>"
    default = "<profiles><profile><id>staging</id><activation><activeByDefault>true</activeByDefault></activation><repositories/></profile></profiles>"
    plugins_only = "<pluginRepositories><pluginRepository><id>p</id><url>https://p.example</url></pluginRepository></pluginRepositories>"
    repo = Repo(pom("org.c:c:1", extra=cloud), pom("org.e:e:1", extra=default), pom("org.p:p:1", extra=plugins_only))
    assert walk(repo, "org.c:c:1").notes == ("profile_inactive:org.c:c:1:spring", "profile_repositories:org.c:c:1:spring")
    assert walk(repo, "org.e:e:1").notes == ("profile_default:org.e:e:1:staging", "profile_repositories:org.e:e:1:staging")
    # Maven's POM reference: pluginRepositories are where Maven finds plugins, never project dependencies
    assert walk(repo, "org.p:p:1").notes == ()
    assert walk(repo, "org.p:p:1").complete


def test_every_identity_read_comes_from_a_root_parent_import_or_edge() -> None:
    repo = Repo(
        pom("org.p:p:1", managed=dep("org.bom:bom:1", scope="import", kind="pom")),
        pom("org.bom:bom:1", managed=dep("org.x:x:7")),
        pom("org.app:app:1", parent="org.p:p:1", deps=dep("org.x:x")),
        pom("org.x:x:7"),
        pom("org.never:read:1"),
    )
    result = walk(repo, "org.app:app:1")
    assert [str(identity) for identity in result.models_read] == ["org.app:app:1", "org.p:p:1", "org.bom:bom:1", "org.x:x:7"]


def _scopes(result) -> dict[str, tuple[str, str | None]]:  # type: ignore[no-untyped-def]
    return {f"{edge.source.artifact}->{edge.target.artifact}": (edge.scope, edge.declared_scope) for edge in result.edges}


def test_declared_scope_takes_root_management_but_never_a_root_direct_declaration() -> None:
    """Plan 12.17 Task 6 P1: an edge's declared scope is root management, else its own declaration, else its own management,
    else compile; a root direct declaration changes only the effective scope (`Edge.scope`)."""
    repo = Repo(
        pom(
            "org.app:app:1",
            managed=dep("org.m:m:1", scope="runtime") + dep("org.d:d:1", scope="compile"),
            deps=dep("org.a:a:1") + dep("org.b:b:1", scope="runtime") + dep("org.c:c:1", scope="runtime") + dep("org.p:p:1"),
        ),
        pom(
            "org.a:a:1",
            managed=dep("org.u:u:1", scope="runtime") + dep("org.d:d:1", scope="test"),
            deps=dep("org.m:m:1")
            + dep("org.d:d:1", scope="runtime")
            + dep("org.c:c:1")
            + dep("org.p:p:1", scope="provided")
            + dep("org.u:u:1")
            + dep("org.s:s:1"),
        ),
        pom("org.b:b:1", deps=dep("org.s:s:1")),
        pom("org.s:s:1", deps=dep("org.t:t:1")),
        *(pom(f"org.{n}:{n}:1") for n in "mdcput"),
    )
    scopes = _scopes(walk(repo, "org.app:app:1"))
    assert scopes["a->m"] == ("runtime", "runtime")  # root management sets both
    assert scopes["a->d"] == ("compile", "compile")  # explicit runtime is eligible even though local management says test
    assert scopes["a->c"] == ("runtime", "compile")  # H3: compile-declared, made runtime by a root direct declaration
    assert scopes["a->p"] == ("compile", "provided")  # Codex v4.9 1: a provided edge kept by a root direct declaration
    assert scopes["a->u"] == ("runtime", "runtime")  # the declaring model's own management sets both
    # H3: s is expanded at compile (under a) before b reaches it at runtime; its edge keeps its own declaration
    assert scopes["s->t"] == ("compile", "compile")
    assert scopes["app->b"] == ("runtime", "runtime") and scopes["app->a"] == ("compile", "compile")


def test_a_runtime_declared_edge_governed_to_compile_keeps_its_declared_runtime() -> None:
    """Fable N2: the declared encoder emits `runtime` for an edge a root direct declaration governs to compile."""
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1") + dep("org.x:x:1", scope="compile")),
        pom("org.a:a:1", deps=dep("org.x:x:1", scope="runtime")),
        pom("org.x:x:1"),
    )
    assert _scopes(walk(repo, "org.app:app:1"))["a->x"] == ("compile", "runtime")


def test_root_management_comes_first_in_declared_scope_on_root_and_transitive_edges_alike() -> None:
    """Codex v4.11 2: the root declares x `compile` and manages it `runtime`; a transitive declaration of x names no scope.
    Both edges are declared `runtime` (root management first) and effective `compile` (the direct declaration governs)."""
    repo = Repo(
        pom("org.app:app:1", managed=dep("org.x:x:1", scope="runtime"), deps=dep("org.a:a:1") + dep("org.x:x:1", scope="compile")),
        pom("org.a:a:1", deps=dep("org.x:x:1")),
        pom("org.x:x:1"),
    )
    scopes = _scopes(walk(repo, "org.app:app:1"))
    assert scopes["app->x"] == ("compile", "runtime") and scopes["a->x"] == ("compile", "runtime")


def _requester_under_a_later_conflict() -> Repo:
    """Fable CP1 Major 1: q is accepted first (a tie with w, broken by key), through w:1; w is accepted next, so w:1 is never
    expanded. A root declaration would govern q, so q:1 comes in through a."""
    return Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1") + dep("org.c:c:1") + dep("org.d:d:1")),
        pom("org.a:a:1", deps=dep("org.q:q:1")),
        pom("org.c:c:1", deps=dep("org.w:w:1")),
        pom("org.w:w:1", deps=dep("org.q:q:2")),
        pom("org.d:d:1", deps=dep("org.f:f:1")),
        pom("org.f:f:1", deps=dep("org.g:g:1")),
        pom("org.g:g:1", deps=dep("org.w:w:2")),
        pom("org.q:q:1"),
        pom("org.q:q:2"),
        pom("org.w:w:2"),
    )


def _requester_of_its_own_key() -> Repo:
    """Fable CP1 Major 1: q:1 asks for q:2, so accepting q would block its own requester."""
    return Repo(
        pom("org.app:app:1", deps=dep("org.a:a:1")),
        pom("org.a:a:1", deps=dep("org.q:q:1")),
        pom("org.q:q:1", deps=dep("org.q:q:2")),
        pom("org.q:q:2"),
    )


@pytest.mark.parametrize(
    ("repo", "keys"),
    [(_requester_under_a_later_conflict, [("org.w", "w")]), (_requester_of_its_own_key, [])],
    ids=["later_conflict", "own_key"],
)
def test_every_accepted_conflict_holds_in_the_kept_graph(repo: Callable[[], Repo], keys: list[tuple[str, str]]) -> None:
    """A conflict is kept only if two of its versions are still requested over kept edges once every accepted conflict's
    subtree is pruned; each listed path runs over kept edges only (the case 6 C4 check)."""
    result = walk(repo(), "org.app:app:1")
    assert [conflict.key for conflict in result.conflicts] == keys
    kept = {(str(e.source), str(e.target)) for e in result.edges}
    for conflict in result.conflicts:
        assert len(conflict.versions) > 1
        for path in conflict.paths:
            assert all(hop in kept for hop in zip(path, path[1:], strict=False)), path


def test_a_conflict_suppressed_by_a_cut_that_later_goes_is_reconsidered() -> None:
    """Codex CP1 review major 2: a's second request is below b:1. b looks conflicted, so a's is cut; then c's conflict cuts
    b's second request, b is expanded again, and a's conflict is back in the kept graph."""
    repo = Repo(
        pom("org.app:app:1", deps="".join(dep(f"org.p:{name}:1") for name in ("pa", "pb", "pc", "pe"))),
        pom("org.p:pa:1", deps=dep("org.a:a:1")),
        pom("org.p:pb:1", deps=dep("org.b:b:1")),
        pom("org.b:b:1", deps=dep("org.a:a:2")),
        pom("org.p:pc:1", deps=dep("org.p:pd:1")),
        pom("org.p:pd:1", deps=dep("org.c:c:1")),
        pom("org.c:c:1", deps=dep("org.b:b:2")),
        pom("org.p:pe:1", deps=dep("org.p:pf:1")),
        pom("org.p:pf:1", deps=dep("org.p:pg:1")),
        pom("org.p:pg:1", deps=dep("org.c:c:2")),
        *(pom(f"org.{name}:{name}:{version}") for name, version in (("a", 1), ("a", 2), ("b", 2), ("c", 2))),
    )
    result = walk(repo, "org.app:app:1")
    assert [conflict.key for conflict in result.conflicts] == [("org.a", "a"), ("org.c", "c")]


def _requested(result, root: str) -> dict[tuple[str, str], set[str]]:  # type: ignore[no-untyped-def]
    """Each key's versions requested in the kept graph from a requester the walk may expand."""
    cut = {conflict.key for conflict in result.conflicts}
    reached, pending, found = {root}, deque([root]), {}
    while pending:
        node = pending.popleft()
        for edge in result.edges:
            if str(edge.source) == node and (node == root or edge.source.key not in cut):
                found.setdefault(edge.target.key, set()).add(edge.target.version)
                if str(edge.target) not in reached:
                    reached.add(str(edge.target))
                    pending.append(str(edge.target))
    return found


@pytest.mark.parametrize("seed", range(150))
def test_no_disagreement_in_the_kept_graph_is_silent(seed: int) -> None:
    """Codex CP1 review major 2, as a property over random graphs: every reported conflict holds once every reported conflict
    is cut, and a disagreement still visible there that no consistent cut can report is stated as uncertain precedence."""
    rng = random.Random(seed)
    keys = [f"org.k{i}:k{i}" for i in range(7)]
    models = [pom("org.app:app:1", deps="".join(dep(f"org.r{i}:r{i}:1") for i in range(4)))]
    models += [pom(f"org.r{i}:r{i}:1", deps=dep(f"{rng.choice(keys)}:{rng.randint(1, 2)}")) for i in range(4)]
    for key in keys:
        for version in (1, 2):
            below = rng.sample(keys, rng.randint(0, 2))
            models.append(pom(f"{key}:{version}", deps="".join(dep(f"{k}:{rng.randint(1, 2)}") for k in below)))
    result = walk(Repo(*models), "org.app:app:1")
    requested = _requested(result, "org.app:app:1")
    for conflict in result.conflicts:
        assert len(requested.get(conflict.key, ())) > 1, conflict.key
    stated = {stop.subject.rsplit(":", 1)[0] for stop in result.frontier if stop.reason == "uncertain_precedence"}
    silent = {key for key, versions in requested.items() if len(versions) > 1} - {conflict.key for conflict in result.conflicts}
    assert {":".join(key) for key in silent} <= stated


def test_a_key_that_holds_up_its_own_disagreement_does_not_suppress_another() -> None:
    """k's second request is below k:1, so k can never be cut and reported; j's, also below k:1, is then kept and must be."""
    repo = Repo(
        pom("org.app:app:1", deps=dep("org.p:pa:1") + dep("org.p:pb:1")),
        pom("org.p:pa:1", deps=dep("org.k:k:1")),
        pom("org.k:k:1", deps=dep("org.k:k:2") + dep("org.j:j:1")),
        pom("org.p:pb:1", deps=dep("org.p:pc:1")),
        pom("org.p:pc:1", deps=dep("org.p:pd:1")),
        pom("org.p:pd:1", deps=dep("org.j:j:2")),
        *(pom(gav) for gav in ("org.k:k:2", "org.j:j:1", "org.j:j:2")),
    )
    result = walk(repo, "org.app:app:1")
    assert [conflict.key for conflict in result.conflicts] == [("org.j", "j")]
    assert ("uncertain_precedence", "org.k:k:2") in {(stop.reason, stop.subject) for stop in result.frontier}


def test_the_conflict_pass_is_bounded_and_states_what_it_left() -> None:
    """Fable on the CP1 fixes, 5: pairs of keys that suppress each other are settled one at a time, each round a pass over the
    graph. Past the bound the rest are stated as uncertain, never dropped."""
    pairs = 20
    models = [pom("org.app:app:1", deps="".join(dep(f"org.a:a{i}:1") + dep(f"org.b:b{i}:1") for i in range(pairs)))]
    for i in range(pairs):  # x's second request is below y:1, and y's is below x:1
        asks = {f"org.a:a{i}:1": f"org.x:x{i}:1", f"org.x:x{i}:1": f"org.p:p{i}:1", f"org.p:p{i}:1": f"org.y:y{i}:2"}
        asks |= {f"org.b:b{i}:1": f"org.y:y{i}:1", f"org.y:y{i}:1": f"org.q:q{i}:1", f"org.q:q{i}:1": f"org.x:x{i}:2"}
        models += [pom(gav, deps=dep(asked)) for gav, asked in asks.items()]
        models += [pom(f"org.x:x{i}:2"), pom(f"org.y:y{i}:2")]
    result = walk(Repo(*models), "org.app:app:1")
    settled = {conflict.key[1][1:] for conflict in result.conflicts}
    assert 0 < len(result.conflicts) == len(settled) < pairs
    stated = {stop.subject.split(":")[1][1:] for stop in result.frontier if stop.reason == "uncertain_precedence"}
    assert settled | stated == {str(i) for i in range(pairs)}
