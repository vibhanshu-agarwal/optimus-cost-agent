"""Plan 12.18 Task 3: the uv lock projection (bounded, offline, never runs uv)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import context_engine.uv_dependency as uv_module
from context_engine.uv_dependency import (
    UV_LABEL,
    UvRejected,
    parse_pyproject,
    parse_uv_lock,
    project_lock,
    target_environment,
    uv_conflicts_result,
    uv_diff_result,
    uv_inventory_result,
    uv_why_result,
)

PYPI = '{ registry = "https://pypi.org/simple" }'

PYPROJECT = b"""
[project]
name = "App"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["requests>=2", "psycopg[binary]>=3", "colorama; sys_platform == 'win32'", "numpy"]

[project.optional-dependencies]
fast = ["orjson>=3"]

[dependency-groups]
test = ["pytest>=8", {include-group = "lint"}]
lint = ["ruff"]

[tool.uv.workspace]
members = ["libs/*"]
"""

LOCK = f"""
version = 1
revision = 3
requires-python = ">=3.11"
resolution-markers = [
    "python_full_version >= '3.12'",
    "python_full_version < '3.12'",
]

[manifest]
members = ["app", "corelib"]

[[package]]
name = "app"
version = "0.1.0"
source = {{ editable = "." }}
dependencies = [
    {{ name = "colorama", marker = "sys_platform == 'win32'" }},
    {{ name = "corelib" }},
    {{ name = "numpy", version = "1.26.4", source = {PYPI}, marker = "python_full_version < '3.12'" }},
    {{ name = "numpy", version = "2.1.0", source = {PYPI}, marker = "python_full_version >= '3.12'" }},
    {{ name = "psycopg", extra = ["binary"] }},
    {{ name = "requests" }},
]

[package.optional-dependencies]
fast = [
    {{ name = "orjson" }},
]

[package.dev-dependencies]
lint = [
    {{ name = "ruff" }},
]
test = [
    {{ name = "pytest" }},
    {{ name = "ruff" }},
]

[package.metadata]
requires-dist = [
    {{ name = "colorama", marker = "sys_platform == 'win32'" }},
    {{ name = "numpy" }},
    {{ name = "orjson", marker = "extra == 'fast'", specifier = ">=3" }},
    {{ name = "psycopg", extras = ["binary"], specifier = ">=3" }},
    {{ name = "requests", specifier = ">=2" }},
]
provides-extras = ["fast"]

[package.metadata.requires-dev]
lint = [{{ name = "ruff" }}]
test = [
    {{ name = "pytest", specifier = ">=8" }},
    {{ name = "ruff" }},
]

[[package]]
name = "corelib"
version = "0.2.0"
source = {{ editable = "libs/corelib" }}
dependencies = [{{ name = "internal-auth" }}]

[[package]]
name = "internal-auth"
version = "1.0.0"
source = {{ registry = "https://pypi.acme.example/simple" }}

[[package]]
name = "colorama"
version = "0.4.6"
source = {PYPI}

[[package]]
name = "numpy"
version = "1.26.4"
source = {PYPI}
resolution-markers = ["python_full_version < '3.12'"]

[[package]]
name = "numpy"
version = "2.1.0"
source = {PYPI}
resolution-markers = ["python_full_version >= '3.12'"]

[[package]]
name = "psycopg"
version = "3.2.1"
source = {PYPI}
dependencies = [{{ name = "tzdata", marker = "sys_platform == 'win32'" }}]

[package.optional-dependencies]
binary = [{{ name = "psycopg-binary", marker = "implementation_name != 'pypy'" }}]

[[package]]
name = "psycopg-binary"
version = "3.2.1"
source = {PYPI}

[[package]]
name = "tzdata"
version = "2024.1"
source = {PYPI}

[[package]]
name = "requests"
version = "2.32.3"
source = {PYPI}
dependencies = [{{ name = "urllib3" }}, {{ name = "idna" }}]

[[package]]
name = "urllib3"
version = "2.2.2"
source = {PYPI}

[[package]]
name = "idna"
version = "3.7"
source = {{ git = "https://github.com/kjd/idna?rev=v3.7#abc123" }}

[[package]]
name = "orjson"
version = "3.10.0"
source = {PYPI}

[[package]]
name = "pytest"
version = "8.3.0"
source = {PYPI}

[[package]]
name = "ruff"
version = "0.6.0"
source = {PYPI}
""".encode()

LINUX_312 = target_environment(python="3.12.4", platform="linux")
WINDOWS_311 = target_environment(python="3.11.9", platform="win32")


def graph(target=LINUX_312, *, member="app", extras=(), groups=(), lock=LOCK, pyproject=PYPROJECT):
    return project_lock(parse_uv_lock(lock), parse_pyproject(pyproject), member=member, target=target, extras=extras, groups=groups)


def names(projected) -> set[str]:
    return {f"{node.name}=={node.version}" for node in projected.nodes}


def test_the_module_uses_only_the_stdlib_and_packaging() -> None:
    tree = ast.parse(Path(uv_module.__file__).read_text(encoding="utf-8"))
    roots = {node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module}
    roots |= {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    stdlib = {"__future__", "dataclasses", "functools", "re", "tomllib", "collections", "typing"}
    assert roots <= stdlib | {"packaging", "context_engine"}


def test_pyproject_reads_requirements_extras_groups_and_the_workspace() -> None:
    project = parse_pyproject(PYPROJECT)
    assert project.name == "app" and str(project.requires_python) == ">=3.11"
    assert project.extras == ("fast",) and set(project.groups) == {"test", "lint"}
    assert project.workspace_members == ("libs/*",)
    assert {requirement.name for requirement in project.groups["test"]} == {"pytest", "ruff"}  # include-group expanded


def test_the_projection_follows_markers_forks_and_edge_extras_for_the_target() -> None:
    linux = graph()
    assert {"numpy==2.1.0", "psycopg-binary==3.2.1", "requests==2.32.3", "urllib3==2.2.2", "corelib==0.2.0"} <= names(linux)
    assert not {"colorama==0.4.6", "tzdata==2024.1", "numpy==1.26.4"} & names(linux)
    windows = graph(WINDOWS_311)
    assert {"colorama==0.4.6", "tzdata==2024.1", "numpy==1.26.4"} <= names(windows) and "numpy==2.1.0" not in names(windows)
    assert linux.root.name == "app" and linux.frontier == ()  # every edge decided for this target


def test_groups_and_extras_are_followed_only_when_selected() -> None:
    assert "orjson==3.10.0" not in names(graph()) and "pytest==8.3.0" not in names(graph())
    selected = graph(extras=("fast",), groups=("test",))
    assert {"orjson==3.10.0", "pytest==8.3.0", "ruff==0.6.0"} <= names(selected)
    with pytest.raises(UvRejected, match="unknown_extra"):
        graph(extras=("nope",))
    with pytest.raises(UvRejected, match="unknown_group"):
        graph(groups=("nope",))


def test_an_unknown_target_keeps_every_conditional_edge_on_the_frontier() -> None:
    unknown = graph(target=None)
    assert "colorama==0.4.6" not in names(unknown) and not any(name.startswith("numpy") for name in names(unknown))
    assert any("target_unknown" in line and "colorama" in line for line in unknown.frontier)
    assert any("target_unknown" in line and "numpy" in line for line in unknown.frontier)
    assert "requests==2.32.3" in names(unknown)  # an unconditional edge is still followed


def test_an_unversioned_edge_to_a_forked_name_needs_the_target_to_choose() -> None:
    lock = LOCK.replace(
        b'{ name = "numpy", version = "1.26.4", source = { registry = "https://pypi.org/simple" }, marker = "python_full_version < \'3.12\'" },\n'
        b'    { name = "numpy", version = "2.1.0", source = { registry = "https://pypi.org/simple" }, marker = "python_full_version >= \'3.12\'" },',
        b'{ name = "numpy" },',
    )
    assert lock != LOCK
    assert "numpy==2.1.0" in names(graph(lock=lock))  # resolution markers pick one fork
    unknown = graph(target=None, lock=lock)
    assert any("ambiguous_fork" in line and "numpy" in line for line in unknown.frontier)


def test_sources_are_classified_and_only_public_pypi_counts_as_public() -> None:
    projected = graph()
    sources = {node.name: node.source for node in projected.nodes}
    assert sources["requests"] == "pypi" and sources["internal-auth"] == "registry:pypi.acme.example"
    assert sources["idna"] == "git" and sources["corelib"] == "workspace" and projected.root.source == "workspace"
    assert {node.name for node in projected.nodes if node.public} == {
        "numpy", "psycopg", "psycopg-binary", "requests", "urllib3"
    }  # fmt: skip
    assert any("unsupported_source git" in line and "idna" in line for line in uv_inventory_result(projected).frontier)
    assert projected.frontier == () and uv_inventory_result(projected).status == "ok"  # a note hides no edge


def test_a_lock_that_disagrees_with_the_project_is_stale_and_says_so() -> None:
    stale = graph(pyproject=PYPROJECT.replace(b'"requests>=2"', b'"requests>=3"'))
    assert stale.stale == ("requires_dist_changed",)
    assert any("stale" in line for line in uv_inventory_result(stale).frontier)
    newer = graph(pyproject=PYPROJECT.replace(b'requires-python = ">=3.11"', b'requires-python = ">=3.12"'))
    assert "requires_python_changed" in newer.stale
    grouped = graph(pyproject=PYPROJECT.replace(b'lint = ["ruff"]', b'lint = ["ruff>=1"]'))
    assert "requires_dev_changed" in grouped.stale
    assert graph().stale == ()


def test_a_target_outside_requires_python_is_refused() -> None:
    with pytest.raises(UvRejected, match="target_outside_requires_python"):
        graph(target=target_environment(python="3.10.4", platform="linux"))


def test_a_member_is_chosen_explicitly_and_must_be_a_local_package() -> None:
    corelib = graph(member="corelib")
    assert corelib.root.name == "corelib" and names(corelib) == {"internal-auth==1.0.0"}
    with pytest.raises(UvRejected, match="member_not_in_lock"):
        graph(member="requests")  # a registry package is not a workspace member


def test_ambiguous_names_and_sources_are_not_guessed() -> None:
    duplicate = LOCK + b'\n[[package]]\nname = "Urllib3"\nversion = "2.2.2"\nsource = { registry = "https://pypi.acme.example/simple" }\n'
    projected = graph(lock=duplicate)
    assert any("ambiguous_source" in line and "urllib3" in line for line in projected.frontier)
    assert "urllib3==2.2.2" not in names(projected)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"version = 2\n", "unsupported_lock_version"),
        (b"version = 1\n[[package]]\nname = 3\n", "lock_malformed"),
        (b"not toml [", "lock_malformed"),
        (b"version = 1\n" + b"#" * (uv_module.MAX_LOCK_BYTES + 1), "lock_too_large"),
        (b'version = 1\n[[package]]\nname = "a"\nversion = "1"\nsource = { svn = "x" }\n', "lock_malformed"),
        (b'version = 1\n[[package]]\nname = "a"\nversion = "not a version"\nsource = { virtual = "." }\n', "lock_malformed"),
    ],
    ids=["version", "name", "toml", "size", "source", "pep440"],
)
def test_a_lock_outside_the_supported_shape_is_rejected(data: bytes, reason: str) -> None:
    with pytest.raises(UvRejected, match=reason):
        parse_uv_lock(data)


def test_inventory_why_conflicts_and_diff_carry_their_basis() -> None:
    projected = graph()
    inventory = uv_inventory_result(projected)
    assert inventory.labels == (UV_LABEL,) and "declared requires-python >=3.11 [basis: declared]" in inventory.rows
    assert "dep requests==2.32.3 from pypi (direct) [basis: lock]" in inventory.rows
    assert "dep urllib3==2.2.2 from pypi (transitive) [basis: lock]" in inventory.rows
    why = uv_why_result(projected, "URLLIB3")
    assert why.status == "ok" and "app 0.1.0 > requests 2.32.3 > urllib3 2.2.2 [basis: lock]" in why.rows
    assert uv_why_result(projected, "absent").status == "partial"
    conflicts = uv_conflicts_result(projected)
    assert conflicts.status == "partial" and any("resolver history unknown" in line for line in conflicts.rows)
    assert "fork numpy: several versions in the lock for different targets [basis: lock]" in conflicts.rows
    changed = graph(WINDOWS_311)
    diff = uv_diff_result(projected, changed)
    assert "changed numpy 2.1.0 -> 1.26.4 [basis: lock]" in diff.rows and "added colorama==0.4.6 [basis: lock]" in diff.rows


def test_this_repository_s_own_lock_projects_without_a_false_stale_reading() -> None:
    """Real data: extras with markers, groups and 116 packages. On 2026-12-11 the same projection equalled `uv export
    --frozen` with its markers evaluated, for win32/linux 3.14.4 and darwin 3.15.0 (Plan 12.18 Task 3 log)."""
    root = Path(__file__).resolve().parents[3]
    lock, project = parse_uv_lock((root / "uv.lock").read_bytes()), parse_pyproject((root / "pyproject.toml").read_bytes())
    projected = project_lock(
        lock, project, member=project.name, target=LINUX_312.copy() | {"python_full_version": "3.14.4"}, extras=("dev",)
    )
    assert projected.stale == () and projected.frontier == ()
    assert {"packaging", "pytest", "redis"} <= {node.name for node in projected.nodes}


@pytest.mark.parametrize(
    "data",
    [
        b'[project]\nname = "app"\ndependencies = ["requests >>> 2"]\n',
        b'[project]\nname = "-app-"\n',
        b'[project]\nname = "app"\nrequires-python = "=>3.11"\n',
        b'[project]\nname = "app"\n[tool.uv.sources]\n"not a name!" = { path = "x" }\n',
    ],
    ids=["requirement", "name", "requires_python", "source_name"],
)
def test_a_pyproject_packaging_cannot_read_is_refused_by_its_fixed_reason(data: bytes) -> None:
    """#334 sites: packaging's own errors become the fixed `pyproject_malformed`, never a raw exception or a guess."""
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(data)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b"marker = \"sys_platform == 'win32'\"", b'marker = "sys_platform ==="'),
        (b'specifier = ">=2"', b'specifier = ">>>2"'),
        (b'name = "urllib3"', b'name = "-urllib3-"'),
        (b'specifier = ">=2"', b"specifier = 2"),  # not a string: TypeError, which only the inner handler takes
    ],
    ids=["marker", "specifier", "name", "specifier_type"],
)
def test_a_lock_packaging_cannot_read_is_refused_by_its_fixed_reason(old: bytes, new: bytes) -> None:
    assert old in LOCK
    with pytest.raises(UvRejected, match="lock_malformed"):
        parse_uv_lock(LOCK.replace(old, new))


@pytest.mark.parametrize(
    "marker",
    [
        "python_version ~= 'abc'",
        "platform_release == ''",  # Fable CP1 minor 7: the target names no kernel release or OS build, so neither decides
        "platform_version != '10.0.26100'",
    ],
)
def test_a_marker_the_target_cannot_decide_stays_on_the_frontier(marker: str) -> None:
    """#334 site: an undecidable comparison is not followed and not dropped silently: it is a frontier stop."""
    lock = LOCK.replace(b"marker = \"sys_platform == 'win32'\"", f'marker = "{marker}"'.encode(), 1)
    projected = graph(lock=lock)
    assert "colorama==0.4.6" not in names(projected)
    assert any("colorama" in line and marker.split()[0] in line for line in projected.frontier)


DEEP_MARKER = "(" * 1000 + "python_version > '3'" + ")" * 1000


def test_input_nested_past_the_parser_stack_is_refused_by_its_fixed_reason() -> None:
    """Fable CP1 minor 2: a long include-group chain, or a marker nested past packaging's recursive parser, is malformed
    input, never a RecursionError that escapes the service."""
    chain = "".join(f'g{i} = [{{include-group = "g{i + 1}"}}]\n' for i in range(1100)) + 'g1100 = ["ruff"]\n'
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(b'[project]\nname = "app"\n[dependency-groups]\n' + chain.encode())
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(f'[project]\nname = "app"\ndependencies = ["a; {DEEP_MARKER}"]\n'.encode())
    with pytest.raises(UvRejected, match="lock_malformed"):
        parse_uv_lock(LOCK.replace(b"marker = \"sys_platform == 'win32'\"", f'marker = "{DEEP_MARKER}"'.encode(), 1))


# Real `uv lock --offline` output (uv 0.11.29, 2026-12-11) for two probe projects: uv omits the
# metadata of a project with no dependencies and rewrites python_version markers into python_full_version forms.
PROBES = Path(__file__).resolve().parents[2] / "fixtures" / "context_engine" / "uv_lock_probes"


@pytest.mark.parametrize("probe", ["empty", "markers"])
def test_a_lock_uv_wrote_for_the_project_as_it_stands_is_not_stale(probe: str) -> None:
    """Fable CP1 minor 3: uv's own spelling of the same requirements is not a change."""
    project = parse_pyproject((PROBES / f"{probe}.pyproject.toml").read_bytes())
    lock = parse_uv_lock((PROBES / f"{probe}.uv.lock").read_bytes())
    projected = project_lock(lock, project, member="probe", target=target_environment(python="3.12.4", platform="linux"))
    assert projected.stale == ()


def test_a_marker_that_decides_differently_is_still_stale() -> None:
    project = parse_pyproject((PROBES / "markers.pyproject.toml").read_bytes().replace(b"!= '3.13'", b"!= '3.14'"))
    lock = parse_uv_lock((PROBES / "markers.uv.lock").read_bytes())
    projected = project_lock(lock, project, member="probe", target=target_environment(python="3.12.4", platform="linux"))
    assert projected.stale == ("requires_dist_changed",)
