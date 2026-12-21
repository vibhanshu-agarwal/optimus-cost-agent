"""The dependency metadata policy both the ACP host and the Gateway read (Plan 12.17 Task 2; controls P1, D1, E1).

One module, so the host and the Gateway apply the same switch, destinations, groups, caps and coordinate grammar. Every
field must be set explicitly: an unset, empty, malformed or out-of-set value turns the whole dependency surface off, and
the reason names only the setting, never its value. ``OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS=none`` is the only way to
say "no private groups"; it stays the literal ``none`` in the projection that the launch signs and the identity attests.

Group matching is exact or by dot-descendant, and a private group always wins over a public one. A public group lets a
lookup happen; it proves nothing about publication. The host owns the origin decision (listed group, verified Central
bytes or a direct command); the Gateway repeats only the grammar, the private deny and the endpoint checks. The group
grammar is Task 1's (`context_engine.maven_model`), copied here because this package stays stdlib-only and may not import
it; a parity test pins the copy, so the host and the Gateway refuse the same malformed group.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass

# Copy of context_engine.maven_model's group grammar; tests/unit/security/test_dependency_launch.py pins the parity.
_GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(?:\.[A-Za-z0-9][A-Za-z0-9_-]*)*")
MAX_GROUP_BYTES = 120


class CoordinateRejected(ValueError):
    """A group fails the positive grammar."""


def check_group(value: str) -> str:
    if not isinstance(value, str) or not value.isascii() or len(value) > MAX_GROUP_BYTES or not _GROUP.fullmatch(value):
        raise CoordinateRejected("group outside the coordinate grammar")
    return value


ENABLED = "OPTIMUS_GATEWAY_DEPENDENCY_ENABLED"
ALLOWED_HOSTS = "OPTIMUS_GATEWAY_DEPENDENCY_ALLOWED_HOSTS"
PUBLIC_GROUPS = "OPTIMUS_GATEWAY_DEPENDENCY_PUBLIC_GROUPS"
PRIVATE_GROUPS = "OPTIMUS_GATEWAY_DEPENDENCY_PRIVATE_GROUPS"
ALLOW_DIRECT_COORDINATE = "OPTIMUS_GATEWAY_DEPENDENCY_ALLOW_DIRECT_COORDINATE"
MAX_CALLS_PER_RUN = "OPTIMUS_GATEWAY_DEPENDENCY_MAX_CALLS_PER_RUN"
MAX_SENDS_PER_RUN = "OPTIMUS_GATEWAY_DEPENDENCY_MAX_SENDS_PER_RUN"
POLICY_NAMES = (ALLOW_DIRECT_COORDINATE, ALLOWED_HOSTS, ENABLED, MAX_CALLS_PER_RUN, MAX_SENDS_PER_RUN, PRIVATE_GROUPS, PUBLIC_GROUPS)

# The closed destination set. The configured hosts may name only a subset; nothing else is ever a destination.
CLOSED_HOSTS = frozenset({"repo1.maven.org", "start.spring.io", "api.osv.dev", "spring.io", "docs.spring.io", "pypi.org"})
# The plan's hard ceilings (CP1 caps); the configured values may be lower, never higher.
MAX_CALLS_CEILING = 320
MAX_SENDS_CEILING = 800

MAVEN_ROUTE = "/v1/tools/dependency/maven"
ADVISORY_ROUTE = "/v1/tools/dependency/advisory"
PYPI_ROUTE = "/v1/tools/dependency/pypi"
# Every action name is unique across routes: both sides dispatch and admit by action (Plan 12.18 Task 3, Fable B1).
ROUTE_OPERATIONS: Mapping[str, frozenset[str]] = {
    MAVEN_ROUTE: frozenset({"open", "cancel", "publication", "model", "archive", "spring"}),
    ADVISORY_ROUTE: frozenset({"osv_batch", "osv_query", "osv_batch_pypi"}),
    PYPI_ROUTE: frozenset({"pypi_publication"}),
}
# Python names share the group policy as `pypi.<PEP 503 name>`: listing `pypi` opts PyPI in, `pypi.<name>` denies one name.
# The `pypi` subtree is never a Maven group (Plan 12.18 Task 3, Fable M1 and M2).
PYPI_GROUP = "pypi"
PYPI_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
MAX_PYPI_NAME_BYTES = 64


def pypi_group(name: str) -> str:
    """The policy group of a normalized Python name."""
    return f"{PYPI_GROUP}.{name}"


def reserved_for_pypi(group: str) -> bool:
    """Whether a Maven group falls in the `pypi` subtree, which only Python names may use."""
    return group == PYPI_GROUP or group.startswith(PYPI_GROUP + ".")


def check_pypi_name(value: object) -> str:
    """A PEP 503 normalized name, exactly: nothing is normalized here, so both sides refuse the same input."""
    if not isinstance(value, str) or len(value) > MAX_PYPI_NAME_BYTES or not PYPI_NAME.fullmatch(value):
        raise CoordinateRejected("name outside the normalized PyPI grammar")
    return value


ROUTE_PATHS = frozenset(ROUTE_OPERATIONS)

# The launch gate binds the enabled projection under this name; not an environment variable, like "_memory_store_config".
SECURITY_LITERAL_NAME = "_dependency_policy"
NO_PRIVATE_GROUPS = "none"
OFF_PROJECTION = "off"
_BOOLEANS = {"true": True, "false": False}


def is_closed_route(route: object) -> bool:
    """A typed (route, operation) pair from the closed set, and nothing else."""
    if not isinstance(route, tuple) or len(route) != 2:
        return False
    path, operation = route
    return isinstance(path, str) and isinstance(operation, str) and operation in ROUTE_OPERATIONS.get(path, frozenset())


@dataclass(frozen=True)
class DependencyPolicy:
    hosts: frozenset[str]
    public_groups: tuple[str, ...]
    private_groups: tuple[str, ...]  # empty only when configured as the literal `none`
    allow_direct_coordinate: bool
    max_calls_per_run: int
    max_sends_per_run: int

    def private_denies(self, group: str) -> bool:
        """The deny both sides apply: an ungrammatical group, or one at or under a private group. Private always wins."""
        try:
            check_group(group)
        except CoordinateRejected:
            return True
        return any(_under(group, private) for private in self.private_groups)

    def publicly_listed(self, group: str) -> bool:
        """The host's listed-group origin: under a public group and not denied. It permits a lookup; it proves nothing about
        publication. The Gateway requires it for Python names alone: a verified-Central or direct Maven identity may sit
        outside the list."""
        return not self.private_denies(group) and any(_under(group, public) for public in self.public_groups)

    def projection(self) -> str:
        """The normalized policy as canonical JSON: what the launch signs and the identity attests. No secret is in it."""
        return json.dumps(
            {
                "allow_direct_coordinate": self.allow_direct_coordinate,
                "hosts": sorted(self.hosts),
                "max_calls_per_run": self.max_calls_per_run,
                "max_sends_per_run": self.max_sends_per_run,
                "private_groups": list(self.private_groups) or NO_PRIVATE_GROUPS,
                "public_groups": list(self.public_groups),
                "v": 1,
            },
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class PolicyOff:
    """Why the surface is off: ``unset``, ``disabled`` or ``malformed:<NAME>``. Never carries a configured value."""

    reason: str

    def projection(self) -> str:
        return OFF_PROJECTION


def _under(group: str, parent: str) -> bool:
    return group == parent or group.startswith(parent + ".")


class _Malformed(Exception):
    pass


def _boolean(value: str) -> bool:
    if value not in _BOOLEANS:
        raise _Malformed
    return _BOOLEANS[value]


def _groups(value: str) -> tuple[str, ...]:
    items = value.split(",")
    try:
        groups = tuple(check_group(item) for item in items)
        for group in groups:  # `pypi.<x>` names exactly one normalized Python name, or a mis-cased entry would never match
            if reserved_for_pypi(group) and group != PYPI_GROUP:
                check_pypi_name(group.removeprefix(PYPI_GROUP + "."))
    except CoordinateRejected:
        raise _Malformed from None
    if len(set(groups)) != len(groups):
        raise _Malformed
    return tuple(sorted(groups))


def _hosts(value: str) -> frozenset[str]:
    items = value.split(",")
    if len(set(items)) != len(items) or not set(items) <= CLOSED_HOSTS:
        raise _Malformed
    return frozenset(items)


def _cap(value: str, ceiling: int) -> int:
    if not value.isascii() or not value.isdigit() or value.startswith("0") or len(value) > len(str(ceiling)):
        raise _Malformed
    number = int(value)
    if number > ceiling:
        raise _Malformed
    return number


def parse_policy(environ: Mapping[str, str]) -> DependencyPolicy | PolicyOff:
    """The configured policy, or why the surface is off. Values are compared exactly: no trimming, no case folding."""
    values = {name: environ.get(name, "") for name in POLICY_NAMES}
    if not values[ENABLED]:
        return PolicyOff("unset")
    name = ENABLED
    try:
        if not _boolean(values[ENABLED]):
            return PolicyOff("disabled")
        for name in POLICY_NAMES:
            if not values[name]:
                raise _Malformed
        name = ALLOWED_HOSTS
        hosts = _hosts(values[ALLOWED_HOSTS])
        name = PUBLIC_GROUPS
        public = _groups(values[PUBLIC_GROUPS])
        name = PRIVATE_GROUPS
        private = () if values[PRIVATE_GROUPS] == NO_PRIVATE_GROUPS else _groups(values[PRIVATE_GROUPS])
        name = ALLOW_DIRECT_COORDINATE
        direct = _boolean(values[ALLOW_DIRECT_COORDINATE])
        name = MAX_CALLS_PER_RUN
        calls = _cap(values[MAX_CALLS_PER_RUN], MAX_CALLS_CEILING)
        name = MAX_SENDS_PER_RUN
        sends = _cap(values[MAX_SENDS_PER_RUN], MAX_SENDS_CEILING)
    except _Malformed:
        return PolicyOff(f"malformed:{name}")
    return DependencyPolicy(
        hosts=hosts,
        public_groups=public,
        private_groups=private,
        allow_direct_coordinate=direct,
        max_calls_per_run=calls,
        max_sends_per_run=sends,
    )
