"""Plan 12.17 Task 2, controls P1 and D1: the dependency policy the host and the Gateway both read."""

from __future__ import annotations

import json

import pytest

from optimus_security import dependency_policy as dp

VALID = {
    dp.ENABLED: "true",
    dp.ALLOWED_HOSTS: "repo1.maven.org,api.osv.dev",
    dp.PUBLIC_GROUPS: "org.springframework.boot,org.springframework.cloud",
    dp.PRIVATE_GROUPS: "none",
    dp.ALLOW_DIRECT_COORDINATE: "false",
    dp.MAX_CALLS_PER_RUN: "182",
    dp.MAX_SENDS_PER_RUN: "405",
}


def _with(**changes: str) -> dict[str, str]:
    environ = dict(VALID)
    for name, value in changes.items():
        environ[getattr(dp, name)] = value
    return environ


def test_a_complete_policy_parses_and_none_means_no_private_groups() -> None:
    policy = dp.parse_policy(VALID)
    assert isinstance(policy, dp.DependencyPolicy)
    assert policy.hosts == {"repo1.maven.org", "api.osv.dev"}
    assert policy.private_groups == ()
    assert (policy.max_calls_per_run, policy.max_sends_per_run, policy.allow_direct_coordinate) == (182, 405, False)


def test_the_projection_keeps_the_literal_none_and_is_canonical() -> None:
    policy = dp.parse_policy(VALID)
    assert isinstance(policy, dp.DependencyPolicy)
    projection = policy.projection()
    assert json.loads(projection)["private_groups"] == "none"
    assert projection == json.dumps(json.loads(projection), sort_keys=True, separators=(",", ":"))
    reordered = dp.parse_policy(
        _with(ALLOWED_HOSTS="api.osv.dev,repo1.maven.org", PUBLIC_GROUPS="org.springframework.cloud,org.springframework.boot")
    )
    assert isinstance(reordered, dp.DependencyPolicy) and reordered.projection() == projection


def test_different_private_lists_project_differently() -> None:
    a = dp.parse_policy(VALID)
    b = dp.parse_policy(_with(PRIVATE_GROUPS="com.acme"))
    assert isinstance(a, dp.DependencyPolicy) and isinstance(b, dp.DependencyPolicy)
    assert a.projection() != b.projection()


def test_unset_and_disabled_are_off() -> None:
    assert dp.parse_policy({}) == dp.PolicyOff("unset")
    assert dp.parse_policy(_with(ENABLED="")) == dp.PolicyOff("unset")
    assert dp.parse_policy(_with(ENABLED="false")) == dp.PolicyOff("disabled")
    assert dp.PolicyOff("unset").projection() == dp.OFF_PROJECTION


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("ENABLED", "True"),
        ("ENABLED", "1"),
        ("PRIVATE_GROUPS", ""),  # empty is unset, so the policy is incomplete
        ("PRIVATE_GROUPS", " none"),
        ("PRIVATE_GROUPS", "none,com.acme,com.acme"),
        ("PRIVATE_GROUPS", "com.acme,"),
        ("PUBLIC_GROUPS", ""),
        ("PUBLIC_GROUPS", "org.springframework.boot,org.springframework.boot"),
        ("PUBLIC_GROUPS", "org..springframework"),
        ("PUBLIC_GROUPS", " org.springframework.boot"),
        ("PUBLIC_GROUPS", "org.spring*"),
        ("PUBLIC_GROUPS", "a" * 121),
        ("ALLOWED_HOSTS", "repo1.maven.org.evil.test"),
        ("ALLOWED_HOSTS", "maven.org"),
        ("ALLOWED_HOSTS", "Repo1.maven.org"),
        ("ALLOWED_HOSTS", "repo1.maven.org,repo1.maven.org"),
        ("ALLOWED_HOSTS", ""),
        ("ALLOW_DIRECT_COORDINATE", "yes"),
        ("MAX_CALLS_PER_RUN", "0"),
        ("MAX_CALLS_PER_RUN", "0182"),
        ("MAX_CALLS_PER_RUN", "321"),
        ("MAX_CALLS_PER_RUN", "-1"),
        ("MAX_CALLS_PER_RUN", "١٢"),  # Arabic-Indic digits: isdigit() admits them, the grammar does not
        ("MAX_SENDS_PER_RUN", "801"),
        ("MAX_SENDS_PER_RUN", ""),
    ],
)
def test_any_malformed_or_missing_field_turns_the_surface_off_naming_only_the_setting(name: str, value: str) -> None:
    result = dp.parse_policy(_with(**{name: value}))
    assert result == dp.PolicyOff(f"malformed:{getattr(dp, name)}")
    assert value not in result.reason or value == ""


def test_the_ceilings_are_accepted() -> None:
    policy = dp.parse_policy(_with(MAX_CALLS_PER_RUN="320", MAX_SENDS_PER_RUN="800"))
    assert isinstance(policy, dp.DependencyPolicy)


@pytest.mark.parametrize(
    ("group", "admitted"),
    [
        ("org.springframework.boot", True),
        ("org.springframework.boot.experimental", True),
        ("org.springframework.bootx", False),  # lookalike: not a dot-descendant
        ("org.springframework", False),  # a parent of a public group is not public
        ("com.acme", False),
        ("org.springframework.boot/../x", False),
        ("", False),
    ],
)
def test_public_groups_match_exactly_or_by_dot_descendant(group: str, admitted: bool) -> None:
    policy = dp.parse_policy(VALID)
    assert isinstance(policy, dp.DependencyPolicy)
    assert policy.publicly_listed(group) is admitted


def test_a_private_deny_wins_over_a_public_group() -> None:
    policy = dp.parse_policy(_with(PRIVATE_GROUPS="org.springframework.boot.internal"))
    assert isinstance(policy, dp.DependencyPolicy)
    assert policy.publicly_listed("org.springframework.boot")
    for group in ("org.springframework.boot.internal", "org.springframework.boot.internal.tools"):
        assert policy.private_denies(group) and not policy.publicly_listed(group)


def test_the_gateway_deny_does_not_require_a_listed_group() -> None:
    """A transitive identity outside the public list (verified Central origin, decided by the host) is not denied here."""
    policy = dp.parse_policy(_with(PRIVATE_GROUPS="com.acme"))
    assert isinstance(policy, dp.DependencyPolicy)
    assert not policy.private_denies("com.fasterxml.jackson.core")
    assert not policy.publicly_listed("com.fasterxml.jackson.core")
    assert policy.private_denies("com.acme.billing")
    assert policy.private_denies("com.acme.billing/../x")  # ungrammatical is denied on both sides


def test_the_policy_module_imports_only_the_standard_library() -> None:
    """The import boundary keeps `optimus_security` off the engine, so the group grammar is a stdlib copy of maven_model's
    (8080ce8; test_dependency_launch.py pins the copy equal to the original)."""
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(dp))
    imported = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    imported |= {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    assert {name.split(".")[0] for name in imported if name} == {"__future__", "json", "re", "collections", "dataclasses"}


@pytest.mark.parametrize(
    ("route", "closed"),
    [
        ((dp.MAVEN_ROUTE, "model"), True),
        ((dp.MAVEN_ROUTE, "archive"), True),
        ((dp.ADVISORY_ROUTE, "archive"), False),
        ((dp.ADVISORY_ROUTE, "osv_batch"), True),
        ((dp.MAVEN_ROUTE, "osv_batch"), False),
        (("/v1/tools/package/lookup", "model"), False),
        ((dp.MAVEN_ROUTE,), False),
        ([dp.MAVEN_ROUTE, "model"], False),
        (None, False),
        ((dp.MAVEN_ROUTE, None), False),
    ],
)
def test_only_the_closed_route_operation_pairs_are_routes(route: object, closed: bool) -> None:
    assert dp.is_closed_route(route) is closed
