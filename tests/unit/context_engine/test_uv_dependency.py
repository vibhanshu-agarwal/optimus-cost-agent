"""Plan 12.18 Task 3: the uv lock projection (bounded, offline, never runs uv)."""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path

import pytest

import context_engine.uv_dependency as uv_module
from context_engine.uv_dependency import (
    UV_LABEL,
    UvGraph,
    UvProject,
    UvRejected,
    open_paths,
    parse_pyproject,
    parse_uv_lock,
    project_lock,
    target_environment,
    uv_conflicts_result,
    uv_diff_result,
    uv_frontier,
    uv_inventory_result,
    uv_status,
    uv_why_result,
    versions_for,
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

[build-system]
requires = ["hatchling"]

[tool.uv.workspace]
members = ["libs/*"]

[[tool.uv.index]]
name = "acme"
url = "https://pypi.acme.example/simple"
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
source = {{ git = "https://github.com/kjd/idna?rev=v3.7#{"a1" * 20}" }}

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
    stdlib = {
        "__future__",
        "dataclasses",
        "functools",
        "ipaddress",
        "math",
        "posixpath",
        "re",
        "tomllib",
        "collections",
        "typing",
        "urllib",
    }
    assert roots <= stdlib | {"packaging", "context_engine"}
    assert not any(isinstance(node, ast.ImportFrom) and node.module == "urllib.request" for node in ast.walk(tree))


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


ROW = '\n[[package]]\nname = "{}"\nversion = "{}"\nsource = {{ registry = "{}" }}\n{}'
DAMAGED = {  # what a bad merge leaves; real uv 0.11.29 reads none of these
    "a row gone": LOCK.replace(b'name = "ruff"\nversion', b'name = "ruff-next"\nversion'),
    "a row twice": LOCK + ROW.format("Ruff", "0.6.0", "https://pypi.org/simple", "").encode(),
    "two versions and an edge with none": LOCK + ROW.format("requests", "1.0", "https://pypi.org/simple", "").encode(),
    "two sources and an edge with none": LOCK + ROW.format("Urllib3", "2.2.2", "https://pypi.acme.example/simple", "").encode(),
    "another version": LOCK.replace(b'{ name = "numpy", version = "2.1.0"', b'{ name = "numpy", version = "2.1.1"'),
    "another source": LOCK.replace(b'    { name = "requests" },\n]', b'    { name = "requests", source = { registry = "https://x.invalid" } },\n]', 1),
    "a package nothing asks for": LOCK + ROW.format("other", "1", "https://pypi.org/simple", 'dependencies = [{ name = "gone" }]').encode(),
}  # fmt: skip


DAMAGED |= {
    "an unnamed extra": LOCK.replace(b'extra = ["binary"]', b'extra = [""]', 1),
    "markers of another type": LOCK.replace(
        b"resolution-markers = [\n    \"python_full_version >= '3.12'\",", b"resolution-markers = [\n    1,", 1
    ),
}


@pytest.mark.parametrize("damage", DAMAGED)
def test_a_lock_whose_edges_do_not_name_one_package_each_is_malformed(damage: str) -> None:
    """Codex CP1 seventh review, 5: wherever the edge is, selected or not, and nothing is guessed."""
    assert DAMAGED[damage] != LOCK
    with pytest.raises(UvRejected, match="lock_malformed"):
        parse_uv_lock(DAMAGED[damage])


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
    absent = uv_why_result(projected, "absent")
    assert absent.status == "partial" and absent.rows == (f"absent is not reached for {projected.target} [basis: lock]",)
    conflicts = uv_conflicts_result(projected)
    assert (
        conflicts.status == "partial"
        and conflicts.rows[0] == "resolver history unknown: uv.lock records only the chosen versions [basis: lock]"
    )
    assert "fork numpy: several versions in the lock for different targets [basis: lock]" in conflicts.rows
    changed = graph(WINDOWS_311)
    diff = uv_diff_result(projected, changed)
    assert "changed numpy 2.1.0 -> 1.26.4 [basis: lock]" in diff.rows and "added colorama==0.4.6 from pypi [basis: lock]" in diff.rows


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
        b'[project]\nname = "app"\nversion = "1"\ndependencies = ["requests >>> 2"]\n',
        b'[project]\nname = "-app-"\n',
        b'[project]\nname = "app"\nversion = "1"\nrequires-python = "=>3.11"\n',
        b'[project]\nname = "app"\nversion = "1"\n[tool.uv.sources]\n"not a name!" = { path = "x" }\n',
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
        (b'specifier = ">=2"', b"specifier = 2"),
        (b'specifier = ">=2"', b'specifier = [">=2"]'),  # `packaging` takes this one
        (b"requires-python = ", b"requires-python = 3.14 # "),
    ],
    ids=["marker", "specifier", "name", "specifier_type", "specifier_list", "range_type"],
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
        parse_pyproject(b'[project]\nname = "app"\nversion = "1"\n[dependency-groups]\n' + chain.encode())
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(f'[project]\nname = "app"\nversion = "1"\ndependencies = ["a; {DEEP_MARKER}"]\n'.encode())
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


# The `requires-dist` forms real uv 0.11.29 wrote for these requirements on 2026-12-12 (`uv lock --offline`; only the folder is shortened).
REV = "13d9836fca7356dba0ad3243cb9b84067d63fe07"  # pragma: allowlist secret - a synthetic commit id
REFERENCES = {
    "file": ("foo @ file:///C:/work/loc/foo", 'directory = "C:/work/loc/foo"'),
    "other_folder": ("foo @ file:///C:/work/old/foo", 'directory = "C:/work/old/foo"'),
    "git": ("foo @ git+file:///C:/work/loc/foo", 'git = "file:///C:/work/loc/foo"'),
    "git_rev": (f"foo @ git+file:///C:/work/loc/foo@{REV}", f'git = "file:///C:/work/loc/foo?rev={REV}"'),
    "url": ("foo @ https://example.invalid/foo-1.0-py3-none-any.whl", 'url = "https://example.invalid/foo-1.0-py3-none-any.whl"'),
    "index": ("foo", ""),
}


def _reference_stale(requirement: str, locked: str, sources: str = "") -> tuple[str, ...]:
    project = f'[project]\nname = "app"\nversion = "1"\ndependencies = ["{requirement}"]\n{sources}'
    lock = (
        'version = 1\n[manifest]\nmembers = ["app", "foo"]\n\n'
        '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n\n[package.metadata]\n'
        'requires-dist = [{ name = "foo"' + (f", {locked}" if locked else "") + " }]\n"
    )
    return project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None).stale


@pytest.mark.parametrize("declared", REFERENCES)
@pytest.mark.parametrize("locked", REFERENCES)
def test_a_direct_reference_is_part_of_a_requirements_identity(declared: str, locked: str) -> None:
    """Codex CP1 review blocker 2: `foo` changed to `foo @ file:///...` (or to another reference) without a relock is stale."""
    stale = _reference_stale(REFERENCES[declared][0], REFERENCES[locked][1])
    assert stale == (() if declared == locked else ("requires_dist_changed",))


def test_a_uv_source_matches_the_reference_uv_locked_for_it() -> None:
    sources = '[tool.uv.sources]\nfoo = { path = "../loc/foo" }\n'
    assert _reference_stale("foo", 'directory = "../loc/foo"', sources) == ()
    assert _reference_stale("foo", "", sources) == ("requires_dist_changed",)  # the source was added without a relock


# What real uv 0.11.29 wrote for these `[tool.uv.sources]` entries and direct references on 2026-12-12 (`uv lock --offline`).
SPELLED = {
    "rev": ('{ git = "https://host.example/o/r", rev = "v1" }', 'git = "https://host.example/o/r?rev=v1"'),
    "tag": (
        '{ git = "https://host.example/o/r", tag = "v2", subdirectory = "sub" }',
        'git = "https://host.example/o/r?subdirectory=sub&tag=v2"',
    ),
    "branch": ('{ git = "https://host.example/o/r.git", branch = "feature/x" }', 'git = "https://host.example/o/r.git?branch=feature%2Fx"'),
    "git": ('{ git = "https://host.example/o/r" }', 'git = "https://host.example/o/r"'),
    "git+": ('{ git = "git+https://host.example/o/r", branch = "b" }', 'git = "https://host.example/o/r?branch=b"'),
    "git+ssh": ('{ git = "git+ssh://git@host.example/o/r", tag = "t" }', 'git = "ssh://git@host.example/o/r?tag=t"'),
    "url": ('{ url = "https://h.example/a.zip" }', 'url = "https://h.example/a.zip"'),
    "url folder": ('{ url = "https://h.example/a.zip", subdirectory = "two" }', 'url = "https://h.example/a.zip", subdirectory = "two"'),
    "index": ('{ index = "acme" }', 'index = "https://pypi.acme.example/simple"'),
    "path": ('{ path = "./y/../../x/", editable = true }', 'editable = "../x"'),
    "path in Windows form": ("{ path = '..\\w\\x' }", 'directory = "../w/x"'),
    "path elsewhere": ('{ path = "../old/x", editable = true }', 'editable = "../old/x"'),
    "path no longer editable": ('{ path = "../x", package = true }', 'directory = "../x"'),
    "path not packaged": ('{ path = "../x", package = false }', 'virtual = "../x"'),
    "archive": ('{ path = "../x.whl" }', 'path = "../x.whl"'),
    "path in full": ('{ path = "/work/x" }', 'directory = "/work/x"'),
    "workspace": ("{ workspace = true }", 'editable = "packages/foo-folder"'),
    "@git": ("foo @ git+https://host.example/o/r@feature/x", 'git = "https://host.example/o/r?rev=feature%2Fx"'),
    "@ssh": ("foo @ git+ssh://git@host.example/o/r", 'git = "ssh://git@host.example/o/r"'),
    "@git folder": ("foo @ git+https://host.example/o/r@v1#subdirectory=one", 'git = "https://host.example/o/r?subdirectory=one&rev=v1"'),
    "@url folder": ("foo @ https://h.example/a.zip#subdirectory=one", 'url = "https://h.example/a.zip", subdirectory = "one"'),
}
if not uv_module._WINDOWS:
    del SPELLED["path in Windows form"]


def test_a_backslash_is_a_letter_of_a_folders_name_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(uv_module, "_WINDOWS", False)
    assert uv_module._source_reference({"path": "..\\x"}, {}, "") is uv_module._CONDITIONAL


@pytest.mark.parametrize("declared", SPELLED)
@pytest.mark.parametrize("locked", SPELLED)
def test_a_changed_source_or_reference_is_stale(declared: str, locked: str) -> None:
    """Fable on the CP1 fixes, 2, 4 and 6: another repository, revision, address or folder is a change; uv's own spelling of
    the same one is not. A workspace member matches any local reference, since its folder need not carry its name."""
    written = SPELLED[declared][0]
    index = '[[tool.uv.index]]\nname = "acme"\nurl = "https://pypi.acme.example/simple"\n'
    requirement, sources = (written, "") if written.startswith("foo") else ("foo", f"{index}[tool.uv.sources]\nfoo = {written}\n")
    same = declared == locked or declared == "workspace" and (locked == "archive" or locked.startswith("path"))
    assert _reference_stale(requirement, SPELLED[locked][1], sources) == (() if same else ("requires_dist_changed",))


@pytest.mark.parametrize(
    ("declared", "locked", "stale"),
    [
        ("", "", False),
        ('override-dependencies = ["requests==1.0"]', "", True),
        ('constraint-dependencies = ["urllib3<2"]', "", True),
        ('build-constraint-dependencies = ["setuptools<80"]', "", True),
        ("", 'overrides = [{ name = "requests", specifier = "==1.0" }]', True),
        ('override-dependencies = ["requests==1.0"]', 'overrides = [{ name = "requests", specifier = "==1.0" }]', False),
        ('constraint-dependencies = ["urllib3<2"]', 'constraints = [{ name = "urllib3", specifier = "<2" }]', False),
        ('constraint-dependencies = ["urllib3<2"]', 'overrides = [{ name = "urllib3", specifier = "<2" }]', True),
        ('build-constraint-dependencies = ["setuptools<80"]', 'build-constraints = [{ name = "setuptools", specifier = "<80" }]', False),
        (
            "override-dependencies = [\"g[z] >=2; python_version < '3.13'\"]",
            'overrides = [{ name = "g", extras = ["z"], marker = "python_full_version < \'3.13\'", specifier = ">=2" }]',
            False,
        ),
    ],
)
def test_an_override_or_constraint_changed_without_a_relock_is_stale(declared: str, locked: str, stale: bool) -> None:
    """Fable on the CP1 fixes, 3; the manifest forms are real uv 0.11.29's."""
    project = f'[project]\nname = "app"\nversion = "1"\n[tool.uv]\n{declared}\n'
    lock = f'version = 1\n[manifest]\n{locked}\n[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n'
    graph_ = project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None)
    assert graph_.stale == (("constraints_changed",) if stale else ())


def test_another_members_changed_requirements_make_the_lock_stale() -> None:
    """Fable on the CP1 fixes, 3: the lock is one answer for the whole workspace, and real uv 0.11.29 records the requirements
    of a local package outside it (`lib`) too."""
    lock = parse_uv_lock(
        b'version = 1\n[manifest]\nmembers = ["app", "core"]\n'
        b'[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { virtual = "core" }\n'
        b'[[package]]\nname = "lib"\nversion = "1"\nsource = { editable = "lib" }\n'
    )
    app, core, lib = (parse_pyproject(f'[project]\nname = "{name}"\nversion = "1"\n'.encode()) for name in ("app", "core", "lib"))
    asks = '[project]\nname = "{}"\nversion = "1"\ndependencies = ["idna"]\n'
    changed = {name: parse_pyproject(asks.format(name).encode()) for name in ("core", "lib")}
    packages = {package.name: package for package in lock.packages}

    def stale(core: UvProject, lib: UvProject) -> tuple[str, ...]:
        beside = ((packages["core"], core), (packages["lib"], lib))
        return project_lock(lock, app, member="app", target=None, workspace=beside).stale

    assert stale(core, lib) == ()
    assert stale(core, changed["lib"]) == stale(changed["core"], lib) == ("requires_dist_changed",)
    renamed = parse_pyproject(b'[project]\nname = "core-next"\nversion = "1"\n')
    assert stale(renamed, lib) == ("members_changed",)  # Codex CP1 re-review, answer 3: the folder keeps its place in the lock


@pytest.mark.parametrize(
    ("says", "named", "kind"),
    [
        ("", False, "virtual"),
        ("", True, "editable"),
        ("[build-system]", False, "editable"),
        ("[tool.uv]\npackage = true", False, "editable"),
        ("[build-system]\n[tool.uv]\npackage = false", True, "virtual"),
    ],
)
def test_a_member_that_uv_would_lock_as_another_kind_is_stale(says: str, named: bool, kind: str) -> None:
    """Fable on the sixth review's fixes, 2: as real uv 0.11.29 locks each one, `directory` only for a member its source calls
    not editable (Codex CP1 seventh review, 2)."""
    source = "[tool.uv.sources]\ncore = { workspace = true }" * named
    app = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{source}'.encode())
    core = parse_pyproject(f'[project]\nname = "core"\nversion = "1"\n{says}'.encode())
    members = '[manifest]\nmembers = ["app", "core"]'
    for locked in ("virtual", "editable", "directory"):
        lock = parse_uv_lock(
            f'version = 1\n{members}\n[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n'
            f'[[package]]\nname = "core"\nversion = "1"\nsource = {{ {locked} = "core" }}\n'.encode()
        )
        stale = project_lock(lock, app, member="app", target=None, workspace=((lock.packages[1], core),)).stale
        assert stale == (("members_changed",) if locked != kind else ()), locked


@pytest.mark.parametrize(
    ("asks", "says", "kind"),
    [
        ("", "", "directory"),
        ("", "[build-system]", "directory"),
        ("", "[tool.uv]\npackage = false", "virtual"),
        (", editable = false", "", "directory"),
        (", editable = false", "[tool.uv]\npackage = false", "virtual"),
        (", package = true", "[tool.uv]\npackage = false", "directory"),
        (", package = false", "[build-system]", "virtual"),
        (", editable = true", "[tool.uv]\npackage = false", "editable"),
    ],
)
def test_a_path_dependency_is_the_kind_its_source_says_and_else_its_own_file(asks: str, says: str, kind: str) -> None:
    """Fable on the seventh review's fixes, 4: as real uv 0.11.29 locks each one."""
    source = f'dependencies = ["core"]\n[tool.uv.sources]\ncore = {{ path = "core"{asks} }}'
    app = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{source}'.encode())
    core = parse_pyproject(f'[project]\nname = "core"\nversion = "1"\n{says}'.encode())
    for locked in ("virtual", "editable", "directory"):
        lock = parse_uv_lock(
            'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "core" }]\n'
            f'[package.metadata]\nrequires-dist = [{{ name = "core", {locked} = "core" }}]\n'
            f'[[package]]\nname = "core"\nversion = "1"\nsource = {{ {locked} = "core" }}\n'.encode()
        )
        stale = project_lock(lock, app, member="app", target=None, workspace=((lock.packages[1], core),)).stale
        assert (stale == ()) == (locked == kind), (locked, stale)
        assert locked != "editable" or kind == locked or "requires_dist_changed" in stale
    elsewhere = parse_uv_lock(
        'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "core" }]\n'
        f'[package.metadata]\nrequires-dist = [{{ name = "core", {kind} = "other" }}]\n'
        f'[[package]]\nname = "core"\nversion = "1"\nsource = {{ {kind} = "other" }}\n'.encode()
    )
    assert "requires_dist_changed" in project_lock(elsewhere, app, member="app", target=None).stale


@pytest.mark.parametrize(
    ("root", "own", "says", "kind"),
    [
        ("", ", package = true", "[tool.uv]\npackage = false", "directory"),
        ("", ", package = false", "", "virtual"),
        ("", ", editable = true", "", "editable"),
        (", package = true", "", "[tool.uv]\npackage = false", "virtual"),
        (", package = false", "", "", "directory"),
        ("", None, "[tool.uv]\npackage = false", "virtual"),
    ],
)
def test_a_member_s_own_path_source_hides_the_root_s(root: str, own: str | None, says: str, kind: str) -> None:
    """Codex CP1 eighth review, 3: as real uv 0.11.29 locks each one for the member that asks, whatever the other source says."""
    top = parse_pyproject(
        f'[project]\nname = "top"\nversion = "1"\n[tool.uv.workspace]\nmembers = ["app"]\n[tool.uv.sources]\ncore = {{ path = "core"{root} }}'.encode()
    )
    source = "" if own is None else f'[tool.uv.sources]\ncore = {{ path = "../core"{own} }}'
    app = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\ndependencies = ["core"]\n{source}'.encode(), folder="app").under(top)
    core = parse_pyproject(f'[project]\nname = "core"\nversion = "1"\n{says}'.encode())
    for locked in ("virtual", "editable", "directory"):
        lock = parse_uv_lock(
            'version = 1\n[manifest]\nmembers = ["app", "top"]\n[[package]]\nname = "top"\nversion = "1"\nsource = { virtual = "." }\n'
            '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "app" }\ndependencies = [{ name = "core" }]\n'
            f'[package.metadata]\nrequires-dist = [{{ name = "core", {locked} = "core" }}]\n'
            f'[[package]]\nname = "core"\nversion = "1"\nsource = {{ {locked} = "core" }}\n'.encode()
        )
        beside = ((lock.packages[1], app), (lock.packages[2], core))
        stale = project_lock(lock, top, member="top", target=None, workspace=beside).stale
        assert stale == (() if locked == kind else ("requires_dist_changed",)), locked


TWICE = {  # one array of a lock: whether real uv 0.11.29 reads it
    '{ name = "a" }, { name = "a" }': False,
    '{ name = "a" }, { name = "a", version = "1", source = { registry = "https://pypi.org/simple" } }': False,
    '{ name = "a", marker = "os_name == \'nt\'" }, { name = "a", marker = "os_name==\'nt\'" }': False,
    '{ name = "a", extra = ["x", "y"] }, { name = "a", extra = ["y", "x"] }': False,
    '{ name = "a" }, { name = "a", marker = "os_name == \'nt\'" }': True,
    '{ name = "a" }, { name = "a", extra = ["x"] }': True,
    '{ name = "a", extra = ["x"] }, { name = "a", extra = ["x", "x"] }': False,
}


@pytest.mark.parametrize("edges", TWICE)
@pytest.mark.parametrize(
    "place", ["dependencies = [{}]", "[package.optional-dependencies]\nx = [{}]", "[package.dev-dependencies]\ng = [{}]"]
)
def test_an_edge_written_twice_is_a_damaged_lock(place: str, edges: str) -> None:
    """Codex CP1 eighth review, 2: what a merge leaves when both sides keep a line."""
    row = '[[package]]\nname = "a"\nversion = "1"\nsource = { registry = "https://pypi.org/simple" }\n'
    lock = f'version = 1\n{row}[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n{place.replace("{}", edges)}\n'
    if TWICE[edges]:
        assert len(parse_uv_lock(lock.encode()).packages) == 2
    else:
        with pytest.raises(UvRejected, match="lock_malformed"):
            parse_uv_lock(lock.encode())


def test_an_edge_s_version_is_not_empty() -> None:
    """Codex CP1 eighth review, 5: uv 0.11.29 reads none, where a version left out is the only row's."""
    with pytest.raises(UvRejected, match="lock_malformed"):
        parse_uv_lock(LOCK.replace(b'{ name = "requests" }', b'{ name = "requests", version = "" }', 1))


@pytest.mark.parametrize("commit", ["", "#", "#0123456", "#" + "z" * 40, "#" + REV + "00", "#old#" + REV])
def test_a_locked_git_source_names_its_commit(commit: str) -> None:
    """Codex CP1 eighth review, 5."""
    lock = 'version = 1\n[[package]]\nname = "g"\nversion = "1"\nsource = {{ git = "https://h.example/g?rev=v1{}" }}\n'
    assert parse_uv_lock(lock.format("#" + REV).encode()).packages[0].source == "git"
    with pytest.raises(UvRejected, match="lock_malformed"):
        parse_uv_lock(lock.format(commit).encode())


ADDRESSES = {  # whether it is one of the ordinary forms, each of which real uv 0.11.29 reads in all four places
    **dict.fromkeys(
        ("https://h", "https://h/x", "http://h:80/x", "https://h:065/x", "https://u:p@h/x", "https://${U}:${P}@h/x", "https://u@v@h/x?a#b"),
        True,
    ),
    **dict.fromkeys(("https://[::1]/x", "https://[::ffff:1.2.3.4]/x", "https://1.2.3.4/x", "https://h_1/x", "https://h.1a/x"), True),
    **dict.fromkeys(
        (
            "https://h.example./x",
            "https://b\u00fccher.example/x",
            "https://xn--bcher-kva.example/x",
            "https://h/a b",
            "https://a{b/x",
            "https://h/a@b",
            "https://h/a:b",
        ),
        True,
    ),
    **dict.fromkeys(("file:///C:/x", "file://localhost/x", "C:/wheels"), True),
    # uv stops at these
    **dict.fromkeys(
        (
            "https://",
            "http:",
            "https://?a",
            "https://:80/x",
            "https://u@/x",
            "https://h:99999/x",
            "https://h:x/y",
            "https://h/a:b@c",
            "https://h/x#a:b@c",
            "https://a\u200db.example/x",
            "https://\u0661a.example/x",  # a letter joiner, and the same in its ASCII form
            "https://xn--ab-m1t.example/x",
        ),
        False,
    ),
    **dict.fromkeys(
        (
            "https://[::1/x",
            "https://[v1.x]/x",
            "https://[]/x",
            "https://[1:2]/x",
            "https://a b/x",
            "https://a<b/x",
            "https://a%zz/x",
            "ftp://",
        ),
        False,
    ),
    **dict.fromkeys(
        ("https://999.1.1.1/x", "https://host.123/x", "https://h.0x1/x", "https://xn--a/x", "file://localhost:8123/x", "x://:22/x"), False
    ),
    **dict.fromkeys(("https://h\\u0001/x", "https://h\\u007f/x"), False),
    # and reads these, which nobody writes
    **dict.fromkeys(("HTTPS://h/x", "https:h", "https://a%61b/x", "file:x", "x://h/x"), False),
}
GIT = {
    **dict.fromkeys(("ssh://git@h/x", "ssh://git@h:22/x", "git://h/x", "git+https://h/x", "git+ssh://git@h/x", "https://h/x", "file:///C:/x"), True),
    **dict.fromkeys(("ssh://git@host.123/x", "ssh://git@999.1.1.1/x", "git+ssh://git@xn--a/x", "git://h.0x1/x", "ssh://git@[::1]/x"), True),
    **dict.fromkeys(("ssh://git@/x", "ssh://:22/x", "ssh://a b/x", "ssh://h:99999/x", "git://git@/x", "git+https://", "git+file://h:22/x"), False),
    **dict.fromkeys(("git+https://host.123/x", "ssh://git@[::1/x", "ssh://git@[v1.x]/x"), False),
}  # fmt: skip


@pytest.mark.parametrize("address", [*ADDRESSES, *(address for address in GIT if address not in ADDRESSES)])
def test_an_address_names_a_host(address: str) -> None:
    """Codex CP1 eighth review, 4, and ninth, 2 and 3: a closed list, and any other form is said, in a source nothing uses too."""
    index = '[[tool.uv.index]]\nname = "x"\nexplicit = true\n'
    places = {
        "conditional_sources": f'[tool.uv.sources]\nspare = {{ url = "{address}" }}',
        "conditional_sources ": f'[tool.uv.sources]\nspare = {{ git = "{address}" }}',
        "resolution_settings": f'{index}url = "https://h.example"\npublish-url = "{address}"',
        "resolution_settings ": f'{index}url = "{address}"',
    }
    for said, tail in places.items():
        unread = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{tail}\n'.encode()).unread
        read = GIT.get(address, ADDRESSES.get(address)) if "git =" in tail else ADDRESSES.get(address, False)
        assert (said.strip() in unread) is not read, tail


@pytest.mark.parametrize("locked", ["virtual", "directory"])
def test_an_override_takes_its_path_source_s_kind_from_the_target_too(locked: str) -> None:
    """Beside Codex CP1 eighth review, 3: as real uv 0.11.29 locks it."""
    app = parse_pyproject(
        b'[project]\nname = "app"\nversion = "1"\n[tool.uv]\noverride-dependencies = ["core"]\n[tool.uv.sources]\ncore = { path = "core" }\n'
    )
    core = parse_pyproject(b'[project]\nname = "core"\nversion = "1"\n[tool.uv]\npackage = false\n')
    lock = parse_uv_lock(
        f'version = 1\n[manifest]\noverrides = [{{ name = "core", {locked} = "core" }}]\n'.encode()
        + b'[[package]]\nname = "app"\nversion = "1"\n'
        b'source = { virtual = "." }\n[[package]]\nname = "core"\nversion = "1"\nsource = { virtual = "core" }\n'
    )
    assert project_lock(lock, app, member="app", target=None, workspace=((lock.packages[1], core),)).stale == (
        () if locked == "virtual" else ("constraints_changed",)
    )


@pytest.mark.parametrize("word", ["override", "constraint"])
@pytest.mark.parametrize("kind", ["directory", "virtual"])
@pytest.mark.parametrize(("says", "unchecked"), [("", ("outside_packages",)), (", package = true", ())])
def test_a_limit_on_a_path_nothing_requires_is_unchecked(word: str, kind: str, says: str, unchecked: tuple[str, ...]) -> None:
    """Beside Codex CP1 eighth review, 3: the lock has no row for it, so the file that would say its kind is not read, and that
    alone is said (Fable on these fixes, 1)."""
    app = parse_pyproject(
        f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n[tool.uv]\n{word}-dependencies = ["core"]\n'
        f'[tool.uv.sources]\ncore = {{ path = "core"{says} }}\n'.encode()
    )
    lock = parse_uv_lock(
        f'version = 1\nrequires-python = ">=3.12"\n[manifest]\n{word}s = [{{ name = "core", {kind} = "core" }}]\n'.encode()
        + b'[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
    )
    graph_ = project_lock(lock, app, member="app", target=None)
    changed = ("constraints_changed",) if says and kind == "virtual" else ()
    assert (graph_.stale, graph_.unchecked) == (changed, unchecked)


@pytest.mark.parametrize("kind", ["virtual", "directory"])
def test_a_path_target_whose_file_is_not_read_is_not_a_change(kind: str) -> None:
    """Fable on these fixes, 1: as the lock says it, and a path the lock does not hold is a change."""
    said = '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["d"]\n[tool.uv.sources]\nd = {{ path = "{}" }}\n'
    lock = parse_uv_lock(
        f'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n'
        f'dependencies = [{{ name = "d" }}]\n[package.metadata]\nrequires-dist = [{{ name = "d", {kind} = "../d" }}]\n'
        f'[[package]]\nname = "d"\nversion = "1"\nsource = {{ {kind} = "../d" }}\n'.encode()
    )
    other = "virtual" if kind == "directory" else "directory"  # what another project asked for (Codex CP1 ninth review, 4)
    mixed = replace(lock, packages=(lock.packages[0], replace(lock.packages[1], source_key=f"{other}=../d")))
    for path, stale in (("../d", ()), ("../e", ("requires_dist_changed",))):
        for held in (lock, mixed):
            assert project_lock(held, parse_pyproject(said.format(path).encode()), member="app", target=None).stale == stale


def test_an_index_in_the_folder_of_an_unread_path_does_not_stand_for_it() -> None:
    """Codex CP1 ninth review, 1: only the project file that was read says its kind."""
    app = parse_pyproject(
        b'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["wheel"]\n[tool.uv]\noverride-dependencies = ["spare"]\n'
        b'[[tool.uv.index]]\nurl = "vendor"\n[tool.uv.sources]\nspare = { path = "vendor" }\n'
    )
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[manifest]\noverrides = [{ name = "spare", directory = "vendor" }]\n[[package]]\nname = "app"\n'
        b'version = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "wheel" }]\n[package.metadata]\nrequires-dist = [{ name = "wheel" }]\n'
        b'[[package]]\nname = "wheel"\nversion = "1"\nsource = { registry = "vendor" }\n'
    )
    graph_ = project_lock(lock, app, member="app", target=None)
    assert (graph_.stale, graph_.unchecked) == ((), ("outside_packages",))


WANTED = {  # where the project asks for it, and where the lock then holds it
    "production": ("dependencies = [{}]\n", "[package.metadata]\nrequires-dist = [{}]\n"),
    "extra": ("[project.optional-dependencies]\nx = [{}]\n", '[package.metadata]\nprovides-extras = ["x"]\nrequires-dist = [{}]\n'),
    "group": ("[dependency-groups]\ng = [{}]\n", "[package.metadata.requires-dev]\ng = [{}]\n"),
    "nothing": ("", ""),
}


@pytest.mark.parametrize("place", WANTED)
def test_a_path_source_the_lock_has_no_package_for_is_unchecked(place: str) -> None:
    """Codex CP1 tenth review, 1: a marker that no admitted Python meets keeps the package out of the lock, so its file is not
    read; real uv 0.11.29 still compares its kind there. A source nothing requires is not in the lock at all."""
    asks, holds = WANTED[place]
    marker = "python_full_version < '3.12' and extra == 'x'" if place == "extra" else "python_full_version < '3.12'"
    app = parse_pyproject(
        f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n{asks}'.format("\"spare; python_version < '3.12'\"").encode()
        + b'[tool.uv.sources]\nspare = { path = "vendor/spare" }\n'
    )
    row = f'{{ name = "spare", marker = "{marker}", virtual = "vendor/spare" }}'
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        + holds.format(row).encode()
    )
    graph_ = project_lock(lock, app, member="app", target=None)
    assert (graph_.stale, graph_.unchecked) == ((), ("outside_packages",) if asks else ())
    assert open_paths(app, (app,)) == ({"vendor/spare"} if asks else set())
    spare = parse_pyproject(b'[project]\nname = "spare"\nversion = "1"\n[tool.uv]\npackage = false\n')  # its file settles the kind
    for kind, changed in (("virtual", ()), ("directory", ("requires_dev_changed" if place == "group" else "requires_dist_changed",))):
        other = parse_uv_lock(
            b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
            + holds.format(row.replace("virtual", kind)).encode()
        )
        graph_ = project_lock(other, app, member="app", target=None, beside={"vendor/spare": spare})
        assert (graph_.stale, graph_.unchecked) == (changed if asks else (), ())
    built = parse_pyproject(b'[project]\nname = "spare"\nversion = "1"\n[build-system]\nbuild-backend = "hatchling.build"\n')
    graph_ = project_lock(lock, app, member="app", target=None, beside={"vendor/spare": built})
    assert (graph_.stale, graph_.unchecked) == ((), ("outside_packages",) if asks else ())
    # uv takes a folder for a package when it cannot read its file (Codex on these follow-ups): only a plain file says it is none
    for says in (
        'managed = "no"',
        "conflicts = 1",
        'sources = { certifi = { url = "x" } }',
        'dev-dependencies = ["foo @ ../x"]',
        "sources = {}",
        "index = []",
    ):
        spare = parse_pyproject(f'[project]\nname = "spare"\nversion = "1"\n[tool.uv]\npackage = false\n{says}\n'.encode())
        graph_ = project_lock(lock, app, member="app", target=None, beside={"vendor/spare": spare})
        assert (graph_.stale, graph_.unchecked) == ((), ("outside_packages",) if asks else ())


def test_an_extra_asked_for_twice_is_one_extra() -> None:
    """Codex CP1 tenth review, 3: real uv 0.11.29 locks `a[X,x]` with both, and one that is written once with one."""
    for asked in ("a[X,x]", "a[x,x]", "a[x]"):
        app = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["{asked}"]\n'.encode())
        for locked in ('["x"]', '["x", "x"]'):
            lock = parse_uv_lock(
                b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
                + f'[package.metadata]\nrequires-dist = [{{ name = "a", extras = {locked} }}]\n'.encode()
            )
            assert project_lock(lock, app, member="app", target=None).stale == ()


def test_a_path_target_without_a_project_table_has_no_version_to_compare() -> None:
    """Fable on these fixes, 2: its build backend holds the name and the version, and that is said."""
    app = parse_pyproject(
        b'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["d"]\n[tool.uv.sources]\nd = { path = "d" }\n'
    )
    d = parse_pyproject(b'[build-system]\nrequires = ["setuptools"]\n', names_only=True, folder="d")
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'dependencies = [{ name = "d" }]\n[package.metadata]\nrequires-dist = [{ name = "d", directory = "d" }]\n'
        b'[[package]]\nname = "d"\nversion = "1.2"\nsource = { directory = "d" }\n'
    )
    graph_ = project_lock(lock, app, member="app", target=None, workspace=((lock.packages[1], d),))
    assert (graph_.stale, graph_.unchecked) == ((), ("dynamic_requirements",))


def test_a_file_address_is_a_directory_whatever_its_own_file_says() -> None:
    """Beside Fable's finding 4: real uv 0.11.29 asks the target's file only for a path source."""
    beside = '[tool.uv.sources]\nother = { path = "other" }\n'
    app = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\ndependencies = ["core @ file:///C:/core"]\n{beside}'.encode())
    core = parse_pyproject(b'[project]\nname = "core"\nversion = "1"\n[tool.uv]\npackage = false\n')
    lock = parse_uv_lock(
        b'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "core" }]\n'
        b'[package.metadata]\nrequires-dist = [{ name = "core", directory = "C:/core" }]\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { directory = "C:/core" }\n'
    )
    assert project_lock(lock, app, member="app", target=None, workspace=((lock.packages[1], core),)).stale == ()


def test_a_byte_order_mark_is_not_part_of_a_file() -> None:
    """Fable on the seventh review's fixes, 1: Windows editors write one, and real uv 0.11.29 reads both files with it."""
    mark = b"\xef\xbb\xbf"
    assert parse_pyproject(mark + PYPROJECT) == parse_pyproject(PYPROJECT)
    assert parse_uv_lock(mark + LOCK).packages == parse_uv_lock(LOCK).packages


def test_an_archive_s_folder_is_part_of_its_source() -> None:
    """Fable on the seventh review's fixes, 6: real uv 0.11.29 reads this form, and refuses a folder that is not text."""
    row = '[[package]]\nname = "foo"\nversion = "1"\nsource = {{ url = "https://h.example/a.zip", subdirectory = {} }}\n'
    one, two = (parse_uv_lock(("version = 1\n" + row.format(folder)).encode()) for folder in ('"one"', '"two"'))
    assert one.packages[0].source == "url" and one.packages[0].source_key != two.packages[0].source_key
    other_order = row.replace("url = ", "subdirectory = {}, url = ").replace(", subdirectory = {} }}", " }}")
    turned = parse_uv_lock(("version = 1\n" + other_order.format('"one"')).encode())
    assert one.unread == turned.unread == ("archive_sources",) and turned.packages[0].source_key == one.packages[0].source_key
    with pytest.raises(UvRejected, match="lock_malformed"):
        parse_uv_lock(("version = 1\n" + row.format("1")).encode())


def test_every_direct_reference_a_project_declares_is_named() -> None:
    """Codex CP1 review blocker 2: wherever uv would read it from, its name is local."""
    project = parse_pyproject(
        b"""[project]
name = "app"
version = "1"
dependencies = ["plain", "one @ file:///x/one"]
[project.optional-dependencies]
x = ["two @ https://example.invalid/two.whl"]
[dependency-groups]
g = ["three @ git+https://example.invalid/three"]
[tool.uv]
dev-dependencies = ["four @ file:///x/four"]
override-dependencies = ["five @ file:///x/five"]
constraint-dependencies = ["six @ file:///x/six", "plain<3"]
[tool.uv.sources]
seven = { path = "../seven" }
"""
    )
    assert project.local_names == {"app", "one", "two", "three", "four", "five", "six", "seven"}


@pytest.mark.parametrize(
    ("declared", "locked", "stale"),
    [
        ("python_full_version == '3.12.2'", "python_full_version == '3.12.3'", True),
        ("python_full_version >= '3.12.2'", "python_full_version > '3.12.2'", True),
        ("python_full_version > '3.12.2'", "python_full_version >= '3.12.3'", False),  # the same final releases
        ("python_version >= '3.12'", "python_full_version >= '3.12'", False),  # uv's own rewrite
        ("python_version == '3.40'", "python_version == '3.41'", True),  # past the sampled minors
        ("python_version <= '3.40'", "python_version < '3.42'", True),  # they differ only on 3.41, which neither names
        ("platform_machine == 'riscv64'", "platform_machine == 'ppc64le'", True),  # names outside the samples
        ("sys_platform == 'cygwin'", "sys_platform == 'freebsd'", True),
        ("platform_machine == 'riscv64'", "platform_machine == 'riscv64'", False),
        ("extra == 'linux' or os_name == 'nt'", "extra == 'posix' or os_name == 'nt'", True),  # no sample selects an extra
        ("platform_machine in 'x86_64'", "platform_machine == 'x86_64'", True),  # Codex CP1 re-review 5: `x86` tells them apart
        ("platform_machine not in 'x86_64'", "platform_machine != 'x86_64'", True),
        ("platform_machine in 'x86_64'", "platform_machine in 'x86_64'", False),
        (
            "platform_machine < 'x86_64'",
            "platform_machine == 'arm64' or platform_machine == 'aarch64' or platform_machine == 'AMD64'",
            True,
        ),
        ("platform_machine >= 'x86_64'", "platform_machine == 'x86_64'", True),  # equal for every sampled name
        ("platform_machine == 'x86_64' or platform_machine != 'x86_64'", "platform_machine == 'x86_64'", True),
        (
            "platform_machine != 'x86_64'",
            "platform_machine == 'AMD64' or platform_machine == 'aarch64' or platform_machine == 'arm64'",
            True,
        ),  # every sampled name, but not every name
        ("platform_system == 'Windows'", "sys_platform == 'win32'", False),  # uv's own rewrite
    ],
)
def test_a_marker_change_the_samples_cannot_show_is_stale(declared: str, locked: str, stale: bool) -> None:
    """Codex CP1 review major 3: two markers are the same only when their equality is shown, not when no sample differs."""
    lock = LOCK.replace(b"sys_platform == 'win32'", locked.encode())
    pyproject = PYPROJECT.replace(b"sys_platform == 'win32'", declared.encode())
    assert graph(pyproject=pyproject, lock=lock).stale == (("requires_dist_changed",) if stale else ())


def test_a_diff_compares_sources_and_every_version_of_a_name() -> None:
    """Codex CP1 review major 5: a package that moves to another index at the same version is a change."""
    moved = LOCK.replace(
        b'name = "urllib3"\nversion = "2.2.2"\nsource = { registry = "https://pypi.org/simple" }',
        b'name = "urllib3"\nversion = "2.2.2"\nsource = { registry = "https://pypi.acme.example/simple" }',
    )
    assert moved != LOCK
    rows = uv_diff_result(graph(), graph(lock=moved)).rows
    assert rows[1:] == ("changed urllib3 2.2.2 from pypi -> 2.2.2 from registry:pypi.acme.example [basis: lock]",)
    assert rows[0].startswith("compare app==0.1.0 for ") and rows[0].endswith(" [basis: lock]")


@pytest.mark.parametrize("says", ["", "[build-system]"])
def test_a_member_its_source_calls_not_editable_is_unchecked_not_changed(says: str) -> None:
    """uv locks it as `directory` then; the source itself is said (Codex CP1 seventh review, 2)."""
    app = parse_pyproject(b'[project]\nname = "app"\nversion = "1"\n[tool.uv.sources]\ncore = { workspace = true, editable = false }')
    core = parse_pyproject(f'[project]\nname = "core"\nversion = "1"\n{says}'.encode())
    lock = parse_uv_lock(
        b'version = 1\n[manifest]\nmembers = ["app", "core"]\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { directory = "core" }\n'
    )
    graph_ = project_lock(lock, app, member="app", target=None, workspace=((lock.packages[1], core),))
    assert graph_.stale == () and "conditional_sources" in graph_.unchecked


@pytest.mark.parametrize(("holder", "kind"), [("app", "virtual"), ("core", "editable"), ("root", "editable")])
def test_a_source_that_names_its_own_project_does_not_have_it_installed(holder: str, kind: str) -> None:
    """Codex CP1 seventh review, 2: uv 0.11.29 asks whether another member takes it from the workspace, wherever that is said."""
    source = "[tool.uv.sources]\napp = { workspace = true }"
    files = {
        name: parse_pyproject(f'[project]\nname = "{name}"\nversion = "1"\n{source if holder == name else ""}'.encode())
        for name in ("root", "app", "core")
    }
    files |= {name: files[name].under(files["root"]) for name in ("app", "core")}  # as the service reads a member
    for locked in ("virtual", "editable"):
        rows = "".join(
            f'[[package]]\nname = "{name}"\nversion = "1"\nsource = {{ {locked if name == "app" else "virtual"} = "{path}" }}\n'
            for name, path in (("root", "."), ("app", "app"), ("core", "core"))
        )
        lock = parse_uv_lock(f'version = 1\n[manifest]\nmembers = ["root", "app", "core"]\n{rows}'.encode())
        beside = tuple((package, files[package.name]) for package in lock.packages[1:])
        stale = project_lock(lock, files["root"], member="root", target=None, workspace=beside).stale
        assert stale == (() if locked == kind else ("members_changed",))


@pytest.mark.parametrize(
    ("members", "stale"), [('["app", "core"]', ()), ('["app"]', ("requires_dist_changed",)), ("[]", ("requires_dist_changed",))]
)
def test_a_workspace_source_names_a_member(members: str, stale: tuple[str, ...]) -> None:
    """Codex CP1 seventh review, 3: the folder was locked as a path dependency, and uv refuses `workspace = true` for it."""
    core = '[[package]]\nname = "core"\nversion = "1"\nsource = { editable = "core" }\n'
    lock = f'[manifest]\nmembers = {members}\n{core}[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n'
    lock += 'dependencies = [{ name = "core" }]\n[package.metadata]\nrequires-dist = [{ name = "core", editable = "core" }]\n'
    project = b'[project]\nname = "app"\nversion = "1"\ndependencies = ["core"]\n[tool.uv.sources]\ncore = { workspace = true }\n'
    assert project_lock(parse_uv_lock(f"version = 1\n{lock}".encode()), parse_pyproject(project), member="app", target=None).stale == stale


def test_direct_is_the_package_the_project_asks_for_not_every_version_of_its_name() -> None:
    """Fable slice 4b review 5: the project asks for urllib3 1.26 and requests brings in 2.2.2; only the first is direct."""
    lock = LOCK.replace(
        b'    { name = "requests" },\n]',
        f'    {{ name = "requests" }},\n    {{ name = "urllib3", version = "1.26.0", source = {PYPI} }},\n]'.encode(),
        1,
    ).replace(
        b'dependencies = [{ name = "urllib3" }, ', f'dependencies = [{{ name = "urllib3", version = "2.2.2", source = {PYPI} }}, '.encode()
    )
    lock += b'\n[[package]]\nname = "urllib3"\nversion = "1.26.0"\nsource = { registry = "https://pypi.org/simple" }\n'
    rows = uv_inventory_result(graph(lock=lock)).rows
    assert "dep urllib3==1.26.0 from pypi (direct) [basis: lock]" in rows
    assert "dep urllib3==2.2.2 from pypi (transitive) [basis: lock]" in rows


def test_a_name_at_one_version_from_two_sources_is_not_a_fork() -> None:
    """Fable slice 4b review 5: the conflicts row says "several versions", so it counts versions, not packages."""
    other = b'\n[[package]]\nname = "requests"\nversion = "2.32.3"\nsource = { registry = "https://pypi.acme.example/simple" }\n'
    lock = (
        LOCK.replace(b'    { name = "requests" },\n]', f'    {{ name = "requests", version = "2.32.3", source = {PYPI} }},\n]'.encode(), 1)
        + other
    )
    projected = graph(lock=lock)
    assert "requests==2.32.3" in names(projected) and projected.forks == ("numpy",)


def test_a_diff_lists_versions_in_version_order() -> None:
    """Fable on the CP1 fixes, 11: 1.9 before 1.10, whatever order the lock holds them in."""
    source = 'source = { registry = "https://pypi.org/simple" }'

    def two(first: str, second: str) -> UvGraph:
        text = 'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = ['
        text += ", ".join(f'{{ name = "x", version = "{version}", {source} }}' for version in (first, second)) + "]\n"
        text += "".join(f'[[package]]\nname = "x"\nversion = "{version}"\n{source}\n' for version in (first, second))
        return project_lock(
            parse_uv_lock(text.encode()), parse_pyproject(b'[project]\nname = "app"\nversion = "1"\n'), member="app", target=None
        )

    assert uv_diff_result(two("1.10", "1.9"), two("1.10", "1.11")).rows[1:] == ("changed x 1.9, 1.10 -> 1.10, 1.11 [basis: lock]",)


@pytest.mark.parametrize("changed", ["marker", "extra", "group"])
def test_a_conditional_source_is_reported_as_unchecked(changed: str) -> None:
    """Codex CP1 re-review 6: uv writes one requirement per condition, so the lock cannot be read as fresh or as stale for that
    name; every other name is still compared."""
    sources = f"""[tool.uv.sources]\nfoo = {{ git = "https://host.example/o/r", {changed} = "x" }}\n"""
    if changed == "marker":
        sources = sources.replace('"x"', "\"sys_platform == 'linux'\"")

    def projected(requirement: str, locked: str) -> UvGraph:
        project = f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["foo", "{requirement}"]\n{sources}'
        lock = (
            'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n[package.metadata]\n'
            f'requires-dist = [{{ name = "bar" }}, {{ name = "foo", {locked} }}]\n'
        )
        return project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None)

    for locked in ('git = "https://host.example/o/r"', 'git = "https://host.example/other"'):
        graph_ = projected("bar", locked)
        assert (graph_.stale, graph_.unchecked, uv_status(graph_)) == ((), ("conditional_sources",), "partial")
        assert "lock not fully checked: conditional_sources; it may be out of date" in uv_frontier(graph_)
    assert projected("bar>1", locked).stale == ("requires_dist_changed",)


def test_a_tag_and_a_branch_of_one_name_are_two_sources() -> None:
    """Codex CP1 re-review 6."""
    sources = '[tool.uv.sources]\nfoo = { git = "https://host.example/o/r", branch = "release" }\n'
    assert _reference_stale("foo", 'git = "https://host.example/o/r?branch=release"', sources) == ()
    assert _reference_stale("foo", 'git = "https://host.example/o/r?tag=release"', sources) == ("requires_dist_changed",)


def test_requirements_kept_outside_the_project_table_are_unchecked() -> None:
    """The class of Codex CP1 re-review 6: a build backend holds them, so nothing here shows whether the lock still fits."""
    project = b'[project]\nname = "app"\nrequires-python = ">=3.12"\ndynamic = ["version", "dependencies"]\n[build-system]\n'
    lock = (
        b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nsource = { editable = "." }\n'
        b'[package.metadata]\nrequires-dist = [{ name = "idna" }]\n'
    )
    graph_ = project_lock(parse_uv_lock(lock), parse_pyproject(project), member="app", target=None)
    assert (graph_.stale, graph_.unchecked) == ((), ("dynamic_requirements",))


def test_requires_python_is_compared_for_the_whole_workspace() -> None:
    """Real uv 0.11.29 locks the versions every member admits."""
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12, <3.14"\n[manifest]\nmembers = ["app", "core"]\n'
        b'[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { virtual = "core" }\n'
    )

    def stale(app: str, core: str) -> tuple[str, ...]:
        named = '[project]\nname = "{}"\nversion = "1"\nrequires-python = "{}"\n'
        one, two = (parse_pyproject(named.format(*pair).encode()) for pair in (("app", app), ("core", core)))
        return project_lock(lock, one, member="app", target=None, workspace=((lock.packages[1], two),)).stale

    assert stale(">=3.12", ">=3.11,<3.14") == ()
    assert stale(">=3.12", ">=3.11") == stale(">=3.13", "<3.14") == ("requires_python_changed",)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (f'git = "https://host.example/o/r#{"a" * 40}"', f'git = "https://host.example/o/r#{"b" * 40}"'),
        (f'git = "https://USERINFO@host.example/o/r#{"a" * 40}"', f'git = "https://host.example/fork/r#{"a" * 40}"'),
        ('registry = "https://host.example/one/simple"', 'registry = "https://host.example/two/simple"'),
        ('url = "https://host.example/a.zip"', 'url = "https://host.example/b.zip"'),
    ],
    ids=["commit", "repository", "registry", "url"],
)
def test_a_diff_shows_a_move_within_one_kind_of_source(before: str, after: str) -> None:
    """Codex CP1 re-review 7: the same version from another repository, commit or index path is a change, shown without the
    address, which can carry a credential."""

    def locked(source: str) -> UvGraph:
        text = 'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "foo" }]\n'
        text += f'[[package]]\nname = "foo"\nversion = "1.0"\nsource = {{ {source.replace("USERINFO", "bot" + ":" + "k3y")} }}\n'
        return project_lock(
            parse_uv_lock(text.encode()), parse_pyproject(b'[project]\nname = "app"\nversion = "1"\n'), member="app", target=None
        )

    result = uv_diff_result(locked(before), locked(after))
    assert result.rows[1:] == ("changed foo 1.0 -> 1.0 (another address or revision of its source) [basis: lock]",)
    assert uv_diff_result(locked(before), locked(before)).rows[1:] == ()
    assert "k3y" not in repr(result)
    pypi = [locked(f'registry = "https://pypi.org/simple{end}"') for end in ("", "/")]
    assert uv_diff_result(*pypi).rows[1:] == ()  # one index, spelled two ways


def _fresh(declared: str, locked: str, tool: str = "", lock_head: str = "") -> UvGraph:
    """One project and its lock: a declared requirement beside the lock's record of it, and each side's settings."""
    project = f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.8"\ndependencies = [{declared}]\n[tool.uv]\n{tool}\n'
    lock = f'version = 1\nrequires-python = ">=3.8"\n{lock_head}\n[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n'
    lock += f"[package.metadata]\nrequires-dist = [{locked}]\n"
    return project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None)


@pytest.mark.parametrize(
    ("declared", "locked"),
    [
        ("python_version < '3.13' and platform_machine == 's390x'", "python_full_version < '3.13' and platform_machine == 's390x'"),
        ("sys_platform == 'cygwin' and platform_machine == 'armv7l'", "platform_machine == 'armv7l' and sys_platform == 'cygwin'"),
        (
            "platform_machine == 'ppc64le' or platform_machine == 'i686' and python_version >= '3.13'",
            "(python_full_version >= '3.13' and platform_machine == 'i686') or platform_machine == 'ppc64le'",
        ),
        ("'win32' == sys_platform and '3.13' > python_version", "python_full_version < '3.13' and sys_platform == 'win32'"),
        (
            "implementation_name == 'graalpy' and python_version < '3.13'",
            "python_full_version < '3.13' and implementation_name == 'graalpy'",
        ),
    ],
)
def test_uvs_spelling_of_an_unchanged_marker_is_fresh(declared: str, locked: str) -> None:
    """Fable on the fixes, 2: each pair is real uv 0.11.29 output, on a platform no fixed sample holds."""
    assert _fresh(f'"foo; {declared}"', f'{{ name = "foo", marker = "{locked}" }}').stale == ()
    for old, new in (("s390x", "s390"), ("cygwin", "ios"), ("i686", "i386"), ("win32", "win64"), ("graalpy", "pyston")):
        if old in declared:
            assert _fresh(f'"foo; {declared}"', f'{{ name = "foo", marker = "{locked.replace(old, new)}" }}').stale == (
                "requires_dist_changed",
            )


@pytest.mark.parametrize(
    ("declared", "locked"),
    [
        ("platform_system == 'FreeBSD'", "platform_system == 'SunOS'"),
        ("python_full_version in '3.12.123'", "python_full_version == '3.12.1' or python_full_version == '3.12.123'"),
    ],
)
def test_a_marker_no_sample_can_settle_is_compared_by_its_text(declared: str, locked: str) -> None:
    assert _fresh(f'"foo; {declared}"', f'{{ name = "foo", marker = "{locked}" }}').stale == ("requires_dist_changed",)
    assert _fresh(f'"foo; {declared}"', f'{{ name = "foo", marker = "{declared}" }}').stale == ()


@pytest.mark.parametrize(("floor", "stale"), [("3.12", ()), ("3.7", ("requires_dist_changed",))])
def test_a_marker_every_admitted_python_meets_is_no_marker(floor: str, stale: tuple[str, ...]) -> None:
    """Real uv 0.11.29 drops it from the lock."""
    project = f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">={floor}"\ndependencies = ["foo; python_version >= \'3.8\'"]\n'
    lock = f'version = 1\nrequires-python = ">={floor}"\n[[package]]\nname = "app"\nversion = "1"\nsource = {{ virtual = "." }}\n'
    lock += '[package.metadata]\nrequires-dist = [{ name = "foo" }]\n'
    assert project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None).stale == stale


@pytest.mark.parametrize("name", ["platform_machine", "sys_platform", "implementation_name"])
def test_no_value_a_marker_names_stands_for_all_the_others(name: str) -> None:
    """Codex CP1 third review 6: `other` was the sample for every value no marker names, so a marker that names it always held."""
    for value in ("other", "other_"):
        assert _fresh(f"\"foo; {name} == '{value}'\"", '{ name = "foo" }').stale == ("requires_dist_changed",)


@pytest.mark.parametrize(
    ("tool", "moved"),
    [
        ("", False),
        ('[[tool.uv.index]]\nname = "corp"\nurl = "https://host.example/simple"\n', False),
        ('[[tool.uv.index]]\nname = "corp"\nurl = "https://host.example/simple"\ndefault = true\n', True),
        ('[tool.uv]\nindex-url = "https://host.example/simple"\n', True),
        ("[tool.uv]\nno-index = true\n", True),
        ('[tool.uv]\nindex-url = "https://host.example/simple"\nextra-index-url = ["https://pypi.org/simple"]\n', False),
        ('[[tool.uv.index]]\nurl = "https://pypi.org/simple"\ndefault = true\nformat = "simple"\n', False),
        ('[[tool.uv.index]]\nurl = "https://pypi.org/simple/"\ndefault = true\n', True),
        ('[[tool.uv.index]]\nname = "p"\nurl = "https://host.example/simple"\n' * 2, True),
        (
            '[[tool.uv.index]]\nurl = "https://host.example/simple"\ndefault = true\n[[tool.uv.index]]\nurl = "https://pypi.org/simple"\n',
            False,
        ),
        (
            '[[tool.uv.index]]\nurl = "https://host.example/simple"\ndefault = true\n'
            '[[tool.uv.index]]\nname = "p"\nurl = "https://pypi.org/simple"\nexplicit = true\n',
            True,
        ),
        # Codex CP1 fourth review, 1: the new default comes first, whatever the older word says
        (
            '[tool.uv]\nindex-url = "https://pypi.org/simple"\n[[tool.uv.index]]\nurl = "https://host.example/simple"\ndefault = true\n',
            True,
        ),
        ('[[tool.uv.index]]\nurl = "https://pypi.org/simple"\ndefault = true\nexplicit = true\n', True),
        ('[[tool.uv.index]]\nurl = "https://host.example/files"\nformat = "flat"\n', True),
    ],
)
def test_a_lock_from_pypi_is_unchecked_once_the_project_no_longer_asks_pypi(tool: str, moved: bool) -> None:
    """Codex CP1 third review, answer 2; `uv lock --check` of real uv 0.11.29 fails the same rows."""
    lock = (
        'version = 1\nrequires-python = ">=3.12"\n'
        '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "foo" }]\n'
        '[package.metadata]\nrequires-dist = [{ name = "foo" }]\n'
        '[[package]]\nname = "foo"\nversion = "1"\nsource = { registry = "https://pypi.org/simple" }\n'
    )
    project = f'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\ndependencies = ["foo"]\n{tool}'
    graph_ = project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None)
    assert (graph_.stale, graph_.unchecked) == ((), ("resolution_settings",) if moved else ())


def test_an_explicit_default_index_is_not_read() -> None:
    """It answers for no plain name, so what uv asks instead depends on an order this reader does not know."""
    index = (
        '[project]\nname = "app"\nversion = "1"\n[[tool.uv.index]]\nname = "corp"\nurl = "https://host.example/simple"\nexplicit = true\n'
    )
    assert parse_pyproject(index.encode()).unread == ()
    assert parse_pyproject(f"{index}default = true\n".encode()).unread == ("resolution_settings",)


def test_a_lock_with_no_pypi_name_is_checked_under_another_index() -> None:
    project = '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n[tool.uv]\nindex-url = "https://host.example/simple"\n'
    lock = b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
    assert project_lock(parse_uv_lock(lock), parse_pyproject(project.encode()), member="app", target=None).unchecked == ()


def test_a_marker_naming_too_many_targets_is_stale_not_slow() -> None:
    names = [f"m{n}" for n in range(400)]
    declared, locked = (" or ".join(f"platform_machine == '{name}'" for name in side) for side in (names, names[::-1]))
    assert _fresh(f'"foo; {declared}"', f'{{ name = "foo", marker = "{locked}" }}').stale == ("requires_dist_changed",)


@pytest.mark.parametrize(
    ("declared", "locked"),
    [
        (">=1.0.0-rc1", ">=1.0.0rc1"),
        (">=v1.0,<2.0.0", ">=1.0,<2.0.0"),
        ("==1.0+Local-1", "==1.0+local.1"),
        ("==1.0-1", "==1.0.post1"),
        ("!=1.2.0,>=01", ">=1,!=1.2.0"),
        ("==v1.0.*", "==1.0.*"),
        ("===not-a-version", "===not-a-version"),
    ],
)
def test_uvs_spelling_of_an_unchanged_version_is_fresh(declared: str, locked: str) -> None:
    """Fable on the fixes, 7, from real uv 0.11.29."""
    assert _fresh(f'"foo{declared}"', f'{{ name = "foo", specifier = "{locked}" }}').stale == ()
    assert _fresh(f'"foo{declared}"', '{ name = "foo", specifier = ">=3" }').stale == ("requires_dist_changed",)


@pytest.mark.parametrize(
    "table", ["tool = 5", "[tool]\nuv = 5", "[tool.uv]\nindex = 5", "[[tool.uv.index]]\nname = 5", "[tool.uv]\nextra-index-url = 5"]
)
def test_a_uv_table_of_another_shape_never_breaks_the_reader(table: str) -> None:
    head, rest = (table + "\n", "") if table.startswith("tool") else ("", table)
    project = parse_pyproject(f'{head}[project]\nname = "app"\nversion = "1"\n{rest}\n'.encode())
    assert project.indexes == {"index https://pypi.org/simple"} and project.unread == ("resolution_settings",) and not project.settings


@pytest.mark.parametrize("pinned", [False, True])
@pytest.mark.parametrize(("address", "moved"), [("https://me@corp.example/simple", False), ("https://new.example/simple", True)])
def test_a_package_of_an_index_the_project_no_longer_names_is_unchecked(address: str, moved: bool, pinned: bool) -> None:
    """Codex CP1 fourth review, 1: a replaced private index, while PyPI is still asked. An explicit one answers for its name only."""
    index = (
        f'[[tool.uv.index]]\nname = "corp"\nurl = "{address}"\n' + 'explicit = true\n[tool.uv.sources]\nfoo = { index = "corp" }' * pinned
    )
    also = '\n[[package]]\nname = "foo"\nversion = "1"\nsource = { registry = "https://corp.example/simple" }'
    locked = '{ name = "foo", index = "https://corp.example/simple" }' if pinned else '{ name = "foo" }'
    graph_ = _fresh('"foo"', locked, index, also)
    assert graph_.unchecked == (("resolution_settings",) if moved else ())
    other = _fresh('"foo"', locked, index, also.replace('"foo"', '"bar"'))
    assert other.unchecked == (("resolution_settings",) if moved or pinned else ())


@pytest.mark.parametrize(
    "tool",
    [
        'find-links = ["./wheels"]', 'index-strategy = "unsafe-best-match"', "no-build = true", "no-binary-package = ['foo']", 'a-new-key = 1',
        "config-settings = { x = '1' }", 'extra-build-dependencies = { foo = ["bar"] }', 'upgrade-package = ["foo"]', 'torch-backend = "cpu"',
        'index = [{ url = "https://h.example", ignore-error-codes = [403] }]',
    ],
)  # fmt: skip
def test_a_uv_key_this_reader_does_not_know_is_said(tool: str) -> None:
    """Codex CP1 fourth review: the keys that are read, or that change nothing in a lock, are listed; every other one is said."""
    assert _fresh("", "", tool).unchecked == ("resolution_settings",)
    assert (
        _fresh(
            "", "", 'required-version = ">=0.1"\ndefault-groups = []\npreview = true\npackage = true\n[tool.uv.pip]\nno-deps = true'
        ).unchecked
        == ()
    )


@pytest.mark.parametrize(
    ("head", "reason"),
    [
        ("new-key = 1", "lock_forms"),
        ("revision = 4", "lock_forms"),
        ("revision = 3", None),
        ("revision = []", "lock_forms"),
        ("revision = true", "lock_forms"),
        ("revision = 3.0", "lock_forms"),
        ("[options]\nnew-key = 1", "lock_forms"),
        ('[manifest]\nrequirements = [{ name = "foo" }]', "lock_forms"),
        ('[[package]]\nname = "foo"\nversion = "1"\nsource = { registry = "https://pypi.org/simple" }\nnew-key = 1', "lock_forms"),
        ('[[package]]\nname = "foo"\nversion = "1"\nsource = { virtual = "foo" }\n[package.metadata]\nnew-key = 1', "lock_forms"),
        ('[[package]]\nname = "foo"\nversion = "1"\nsource = { git = "https://h.example/r?lfs=true#' + REV + '" }', "lock_forms"),
        (
            '[[package]]\nname = "foo"\nversion = "1"\nsource = { git = "https://h.example/r?path=x%2Ffoo.whl#' + REV + '" }',
            "archive_sources",
        ),
        ('[[package]]\nname = "foo"\nversion = "1"\nsource = { path = "foo-1-py3-none-any.whl" }', "archive_sources"),
        ('[[package]]\nname = "foo"\nversion = "1"\nsource = { url = "https://h.example/foo-1-py3-none-any.whl" }', "archive_sources"),
        ('[[package]]\nname = "foo"\nversion = "1"\nsource = { git = "https://h.example/r?subdirectory=x&rev=v1#' + REV + '" }', None),
    ],
)
def test_a_lock_form_this_reader_does_not_compare_is_said(head: str, reason: str | None) -> None:
    """Codex CP1 fourth review, 4: an archive by path can be replaced, and a Git repository can hold several; both Git spellings are
    real uv 0.11.29's."""
    assert _fresh("", "", "", head).unchecked == ((reason,) if reason else ())


REFUSED = [  # a value real uv 0.11.29 stops at, in the workspace root and in a member alike
    "environments = {}", 'environments = "x"', 'environments = [""]', "required-environments = {}", "required-environments = [1]", 'package = "false"',
    "package = 1", 'managed = "true"', "default-groups = {}", 'default-groups = "dev"', "default-groups = [1]", 'default-groups = [""]',
    "dependency-groups = []", "workspace = { excludes = [] }", 'index = [{ url = "https://h.example", explicit = true }]',
    'index = [{ name = "a b", url = "https://h.example" }]', 'index = [{ name = 1, url = "https://h.example" }]', 'index = [{ name = "x", url = "" }]',
    'index = [{ name = "x", url = "https://h.example", explicit = "true" }]', 'index = [{ url = "https://h.example", default = 1 }]',
    'index = [{ name = "x", url = "https://h.example", explicit = true, authenticate = "sometimes" }]',
    'index = [{ name = "x", url = "https://h.example", explicit = true, publish-url = "h" }]',
]  # fmt: skip


@pytest.mark.parametrize("tool", REFUSED)
def test_a_uv_value_of_another_type_is_said(tool: str) -> None:
    """Codex CP1 seventh review, 4, as a class: an edit uv refuses may not pass for a checked lock."""
    assert "resolution_settings" in parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n[tool.uv]\n{tool}\n'.encode()).unread


@pytest.mark.parametrize(
    "tool",
    [
        "environments = []", "environments = \"sys_platform == 'linux'\"", "package = false", "managed = true", 'default-groups = "all"',
        'default-groups = ["dev"]', "workspace = { members = [], exclude = [] }",
        'constraint-dependencies = ["foo @ file:///C:/foo"]', 'workspace = { members = ["plugins/**/src", "a/*"] }',
        'index = [{ name = "x.y-z_1", url = "./wheels", explicit = true, authenticate = "always", publish-url = "https://h.example/up" }]',
    ],
)  # fmt: skip
def test_a_uv_value_uv_reads_is_not_said(tool: str) -> None:
    assert parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n[tool.uv]\n{tool}\n'.encode()).unread == ()


@pytest.mark.parametrize(
    "folders", ['members = ["["]', 'members = ["a"], exclude = ["["]', 'members = ["***"]', 'members = ["a**"]', 'members = ["/"]']
)
def test_a_folder_pattern_uv_may_refuse_is_said(folders: str) -> None:
    said = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n[tool.uv]\nworkspace = {{ {folders} }}\n'.encode()).unread
    assert said == ("workspace_members",)


LOOSE = [  # `packaging` reads each, and real uv 0.11.29 stops at it
    "foo>=1,", "foo===banana", "foo==99999999999999999999", "foo @ ../foo", "foo @ https://h.example/readme.txt", "foo; extras == 'a'",
    "foo-1.0.tar.gz", "foo.zip", "foo-1-py3-none-any.whl",
]  # fmt: skip


@pytest.mark.parametrize("key", ["constraint-dependencies", "override-dependencies", "build-constraint-dependencies"])
@pytest.mark.parametrize("limit", [*LOOSE, "foo", "ruamel.yaml", "foo.zipper", "Foo.x[a] >= 1.0rc1, <2", "foo==1.*"])
def test_a_limit_uv_may_stop_at_is_said_in_a_file_nothing_compares_it_in(key: str, limit: str) -> None:
    """Codex on the checkpoint 2 follow-ups: uv reads its own tables in every local project, and only the workspace root's are compared."""
    text = f'[project]\nname = "core"\nversion = "1"\n[tool.uv]\n{key} = ["{limit}"]\n'
    core, app = parse_pyproject(text.encode()), parse_pyproject(b'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n')
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { directory = "core" }\n'
    )
    beside = next(package for package in lock.packages if package.name == "core")
    graph_ = project_lock(lock, app, member="app", target=None, workspace=((beside, core),))
    assert (graph_.stale, graph_.unchecked) == ((), ("resolution_settings",) if limit in LOOSE else ())


@pytest.mark.parametrize(
    ("tool", "loose"),
    [
        ('dev-dependencies = ["foo===banana"]', True),
        ('dev-dependencies = ["foo>=1"]', False),
        ("environments = [\"sys_platform == 'linux'\"]", True),
        ("required-environments = [\"sys_platform == 'linux'\"]", True),
        ('conflicts = [[{ extra = "a" }, { extra = "b" }]]', True),
        ("environments = []", False),
    ],
)
def test_a_setting_only_the_workspace_root_is_compared_by_is_loose(tool: str, loose: bool) -> None:
    assert parse_pyproject(f'[project]\nname = "core"\nversion = "1"\n[tool.uv]\n{tool}\n'.encode()).loose is loose


def test_a_limit_the_workspace_root_sets_is_compared_whatever_its_form() -> None:
    head = '[manifest]\noverrides = [{ name = "foo", git = "https://h.example/r" }]'
    graph_ = _fresh("", "", 'override-dependencies = ["foo @ git+https://h.example/r"]', head)
    assert (graph_.stale, graph_.unchecked) == ((), ())


@pytest.mark.parametrize(
    "entry",
    [
        'path = "d", editable = "true"', 'path = "d", package = "false"', 'path = "d", editable = true, package = false', "path = 1", 'workspace = "true"',
        'git = "https://h.example/r", rev = 1', 'git = "https://h.example/r", rev = "a", tag = "b"', 'git = "not an address"', 'url = "not an address"',
        'url = "https://h.example/a.zip", subdirectory = 1', 'git = "https://h.example/r", path = "x/foo-1.whl"', 'git = "https://h.example/r", lfs = true',
    ],
)  # fmt: skip
def test_a_source_form_this_reader_does_not_compare_is_said(entry: str) -> None:
    """Also one uv refuses (Codex CP1 seventh review, 4), whether or not a requirement uses it."""
    source = f"[tool.uv.sources]\nfoo = {{ {entry} }}"
    assert parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{source}'.encode()).unread == ("conditional_sources",)
    assert _fresh('"foo"', '{ name = "foo", git = "https://h.example/r" }', source).unchecked == ("conditional_sources",)


def test_a_group_with_its_own_python_range_is_unchecked() -> None:
    """Codex CP1 fourth review, 5: uv adds the range to each of the group's requirements, and to those of a group that includes it."""
    ranged = _fresh("", "", 'dev-dependencies = ["idna"]\n[tool.uv.dependency-groups]\ndev = { requires-python = ">=3.14" }')
    assert (ranged.stale, ranged.unchecked) == ((), ("group_python",))
    assert _fresh("", "", "[tool.uv.dependency-groups]").unchecked == ()


def test_a_python_range_taken_from_the_interpreter_is_unchecked() -> None:
    """Codex CP1 fourth review, 3: no project says one, so uv takes it from `.python-version` or the interpreter it finds."""
    lock = parse_uv_lock(b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n')
    for range_, unchecked in (("", ("interpreter_python",)), ('requires-python = ">=3.12"', ())):
        project = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{range_}\n'.encode())
        graph_ = project_lock(lock, project, member="app", target=None)
        assert (graph_.stale, graph_.unchecked) == ((), unchecked)


@pytest.mark.parametrize(
    ("root", "locked", "stale"),
    [
        ('dev = ["idna"]', 'dev = [{ name = "idna" }]', False),
        ('dev = ["idna>=3"]', 'dev = [{ name = "idna" }]', True),
        ('dev = ["idna"]', "", True),
        ("", 'dev = [{ name = "idna" }]', True),
        ("empty = []", "", False),  # uv leaves it out
    ],
)
def test_the_groups_of_a_root_that_is_no_project_are_compared(root: str, locked: str, stale: bool) -> None:
    """Codex CP1 fourth review, 2; the form is real uv 0.11.29's."""
    lock = f'version = 1\nrequires-python = ">=3.12"\n[manifest]\nmembers = ["app"]\n[manifest.dependency-groups]\n{locked}\n'
    lock += '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "app" }\n'
    project = parse_pyproject(b'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n')
    above = parse_pyproject(f"[dependency-groups]\n{root}\n".encode(), names_only=True)
    graph_ = project_lock(parse_uv_lock(lock.encode()), project, member="app", target=None, settled=above)
    assert (graph_.stale, graph_.unchecked) == (("requires_dev_changed",) if stale else (), ())


@pytest.mark.parametrize(
    ("setting", "unchecked"),
    [
        ('conflicts = [[{ extra = "old" }, { extra = "new" }]]', ("resolution_settings",)),
        ('resolution = "lowest"', ()),
        ("no-index = true", ()),
    ],
)
def test_the_one_setting_uv_reads_in_every_member_is_said(setting: str, unchecked: tuple[str, ...]) -> None:
    """Fable on the fourth review's fixes, 1: `uv lock --check` of real uv 0.11.29 fails for the first alone."""
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[manifest]\nmembers = ["app", "core"]\n'
        b'[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { virtual = "core" }\n'
    )
    named = '[project]\nname = "{}"\nversion = "1"\nrequires-python = ">=3.12"\n'
    app, core = parse_pyproject(named.format("app").encode()), parse_pyproject(f"{named.format('core')}[tool.uv]\n{setting}\n".encode())
    packages = {package.name: package for package in lock.packages}
    for asked, own, other, beside in (("app", app, core, "core"), ("core", core, app, "app")):
        graph_ = project_lock(lock, own, member=asked, target=None, workspace=((packages[beside], other),), settled=app)
        assert (graph_.stale, graph_.unchecked) == ((), unchecked)


def test_what_any_project_file_of_the_workspace_leaves_unread_is_said() -> None:
    """A member's own file counts, and so does a root that is no project and so no package of the lock."""
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[manifest]\nmembers = ["core"]\n'
        b'[[package]]\nname = "core"\nversion = "1"\nsource = { virtual = "core" }\n'
    )
    core, virtual = '[project]\nname = "core"\nversion = "1"\nrequires-python = ">=3.12"\n', '[tool.uv.workspace]\nmembers = ["core"]\n'
    ranged = '[tool.uv.dependency-groups]\ndev = { requires-python = ">=3.13" }\n'
    for member, root, unchecked in (
        (core, virtual, ()),
        (core + ranged, virtual, ("group_python",)),
        (core, virtual + ranged, ("group_python",)),
    ):
        settled = parse_pyproject(root.encode(), names_only=True)
        graph_ = project_lock(lock, parse_pyproject(member.encode()), member="core", target=None, settled=settled)
        assert (graph_.stale, graph_.unchecked) == ((), unchecked)


def test_a_lock_from_before_provides_extras_names_its_extras_in_the_requirements() -> None:
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        b'[package.metadata]\nrequires-dist = [{ name = "idna", marker = "extra == \'x\'", specifier = "<4" }]\n'
    )
    app = '[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n[project.optional-dependencies]\nx = ["idna<4"]\n'
    for extra, stale in (("", ()), ("y = []\n", ("requires_dist_changed",))):
        assert project_lock(lock, parse_pyproject(f"{app}{extra}".encode()), member="app", target=None).stale == stale


@pytest.mark.parametrize(("revision", "stale"), [(0, ()), (1, ("requires_dist_changed",)), (3, ("requires_dist_changed",))])
def test_a_lock_that_names_its_extras_is_compared_by_those_names(revision: int, stale: tuple[str, ...]) -> None:
    """Codex CP1 seventh review, 6: real uv 0.11.29 wants `provides-extras` from the first revision on."""
    extra = '[project.optional-dependencies]\nx = ["foo"]'
    assert _fresh("", '{ name = "foo", marker = "extra == \'x\'" }', extra, f"revision = {revision}").stale == stale


FILES = {
    'sdist = { url = "https://h.example/foo-1.tar.gz", hash = "sha256:00" }': True,
    "sdist = { }": True,
    "sdist = 1": False,
    'wheels = [{ url = "https://h.example/foo-1.0-py3-none-any.whl" }, { filename = "foo-1-py3-none-any.whl" }]': True,
    'wheels = [{ url = "https://h.example/foo-1%2Bcpu-py3-none-any.whl#sha256=00" }, { path = "w/foo-1+cpu-1-py3-none-any.whl" }]': True,
    'wheels = [{ url = "https://h.example/foo-1-py3-none-any.whl?token=a-b/c" }, { path = "w#1/foo-1-py3-none-any.whl" }]': True,
    'wheels = [{ url = "https://h.example/foo-2-py3-none-any.whl" }]': False,
    'wheels = [{ url = "https://h.example/foo-1.tar.gz" }]': False,
    "wheels = [{ url = 1 }]": False,
    "wheels = [1]": False,
    "wheels = { }": False,
}


@pytest.mark.parametrize("files", FILES)
def test_a_package_whose_files_are_another_version_s_is_malformed(files: str) -> None:
    """Beside Codex CP1 seventh review, 5: a merge can leave one version's row with another's wheels, which uv refuses."""
    row = f'[[package]]\nname = "foo"\nversion = "1"\nsource = {PYPI}\n{files}'
    if FILES[files]:
        assert _fresh("", "", "", row).unchecked == ()
    else:
        with pytest.raises(UvRejected, match="lock_malformed"):
            _fresh("", "", "", row)


def test_an_extra_that_asks_for_nothing_is_part_of_the_lock() -> None:
    """`uv lock --check` of real uv 0.11.29 fails once one is added; it names them all in `provides-extras`."""
    empty = "[project.optional-dependencies]\nx = []"
    assert _fresh("", "", empty).stale == ("requires_dist_changed",)
    lock = (
        b'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n[package.metadata]\nprovides-extras = ["x"]\n'
    )
    project = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{empty}\n'.encode())
    assert project_lock(parse_uv_lock(lock), project, member="app", target=None).stale == ()


@pytest.mark.parametrize("setting", ["no-sources = true", 'no-sources-package = ["foo"]', "managed = false"])
def test_a_setting_that_changes_how_sources_are_read_is_said(setting: str) -> None:
    """`uv lock --check` of real uv 0.11.29 fails for each."""
    graph_ = _fresh("", "", setting, "")
    assert (graph_.stale, graph_.unchecked) == ((), ("resolution_settings",))


@pytest.mark.parametrize(
    "table",
    [
        '[tool.uv.sources]\nFoo = [{ index = "a", marker = "sys_platform == \'linux\'" }]\nfoo = { index = "a" }',
        '[project.optional-dependencies]\na-b = ["foo"]\na_b = ["foo"]',
        '[dependency-groups]\na-b = ["foo"]\na_b = ["foo"]',
        "[tool.uv]\nworkspace = []",
        "requires-python = 3.14",
        'requires-python = [">=3.12"]',
        "requires-python = {}",
        "dynamic = {}",
        "dynamic = [1]",
        'dynamic = "version"',
        'dynamic = ["version"]',
        'requires-python = ">=3.12,"',
        'requires-python = "===banana"',
        'requires-python = ">=18446744073709551616"',
        'dependencies = ["foo ()"]',
        '[dependency-groups]\ng = ["foo( )"]',
        '[tool.uv]\noverride-dependencies = ["foo ()"]',
        "[tool]\npoetry = 1",
        "[tool.poetry]\nname = 42",
        '[tool.poetry]\nname = "a b"',
        'optional-dependencies = { "a b" = [] }',
        '[dependency-groups]\n"" = []',
        '[tool.uv]\nexclude-dependencies = ["foo>1"]',
        "[tool.uv]\nexclude-dependencies = [\"foo; python_version < '3'\"]",
    ],
)
def test_a_file_uv_refuses_to_read_is_malformed(table: str) -> None:
    """Codex CP1 sixth review, 1, as a class: real uv 0.11.29 reads none of these, so the last spelling may not win quietly."""
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{table}\n'.encode())


@pytest.mark.parametrize("late", ["", "dynamic = []", 'dynamic = ["readme"]'])
def test_a_named_project_says_where_its_version_is(late: str) -> None:
    """Codex CP1 eighth review, 4: in the file, or with the build backend."""
    assert parse_pyproject(b'[project]\nname = "app"\ndynamic = ["version"]\n').version == ""
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(f'[project]\nname = "app"\n{late}\n'.encode())


def test_a_project_version_is_text() -> None:
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(b'[project]\nname = "app"\nversion = 1\n')


def test_a_number_uv_cannot_hold_is_no_version() -> None:
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(b'[project]\nname = "app"\nversion = "1.18446744073709551616"\n')


@pytest.mark.parametrize(("listed", "dynamic"), [('dependencies = ["foo"]', False), ("", True)])
def test_a_poetry_table_may_hold_the_requirements(listed: str, dynamic: bool) -> None:
    """Codex on the checkpoint 2 follow-ups: uv 0.11.29 then asks the build backend for those `[project]` does not list."""
    project = parse_pyproject(f'[project]\nname = "app"\nversion = "1"\n{listed}\n[tool.poetry]\nname = "app"\n'.encode())
    assert project.dynamic is dynamic


@pytest.mark.parametrize(("windows", "source"), [(True, "local unsaid a/b"), (False, "conditional")])
def test_a_backslash_parts_folders_on_windows_alone(monkeypatch: pytest.MonkeyPatch, windows: bool, source: str) -> None:
    """Codex on the checkpoint 2 follow-ups: elsewhere it is a letter of the folder's name, as uv reads it."""
    monkeypatch.setattr(uv_module, "_WINDOWS", windows)
    text = b'[project]\nname = "app"\nversion = "1"\n[tool.uv.sources]\nfoo = { path = \'a\\b\' }\n'
    assert parse_pyproject(text).sources == {"foo": source}


@pytest.mark.parametrize(
    ("table", "bare"),
    [
        ("", True),
        ("x = [9223372036854775807, -9223372036854775808, 1.5, true]", True),
        ("x = 9223372036854775808", False),
        ("x = [{ y = -9223372036854775809 }]", False),
        ("x = 1e999", False),
        ("x = 2026-01-01", True),
        ("x = " + "[" * 40 + "]" * 40, False),
        ("[tool.ruff]\nline-length = 140", True),
        ("[tool.uv]\npackage = false", True),
        ("[tool.uv]\nmanaged = true", False),
        ("[tool.uv.pip]\nstrict = true", False),
        ("[build-system]", False),
        ("[other]", False),
        ("[dependency-groups]", False),
        ('[tool.poetry]\nname = "app"', False),
        ("[tool.uv]\nsources = {}", False),
        ("[tool.uv]\ndev-dependencies = []", False),
    ],
)
def test_a_file_is_bare_when_uv_can_only_read_it(table: str, bare: bool) -> None:
    """Codex on the checkpoint 2 follow-ups: uv's TOML reader holds 64 bits, and it reads nothing under its own keys here."""
    head = '[project]\nname = "app"\nversion = "1"\n' + ("[tool.other]\n" if table.startswith("x") else "")
    project = parse_pyproject(f"{head}{table}\n".encode())
    assert project.bare is bare
    assert project.unread == (("resolution_settings",) if table.startswith("x") and not bare else ())  # said in any file


@pytest.mark.parametrize(
    ("project", "bare"),
    [
        ('name = "a"\nversion = "1"', True),
        ('name = "My.App_1"\nversion = "1.20.3"\nrequires-python = ">=3.12, <4"\ndescription = "José"\nreadme = "x.md"', True),
        ('name = "a"\nversion = "1"\ndependencies = ["idna", "foo-bar >=1.2,!=1.3", "x==1"]', True),
        ('name = "a"\nversion = "1\\u00a0"', False),  # uv takes ASCII blanks alone, and here no blank passes
        ('name = "a"\nversion = " 1"', False),
        ('name = "a"\nversion = "1\\n"', False),
        ('name = "a"\nversion = "1.0a1"', False),
        ('name = "a"\nversion = "\\u0661"', False),
        ('name = "a"\nversion = "1"\nrequires-python = ">=3.12\\u00a0"', False),
        ('name = "a"\nversion = "1"\nrequires-python = "~=3.12"', False),
        ('name = "a"\nversion = "1"\ndependencies = ["idna\\u00a0>=1"]', False),
        ('name = "a"\nversion = "1"\ndependencies = ["idna[x]"]', False),
        ('name = "a"\nversion = "1"\ndependencies = ["idna; python_version > \'3\'"]', False),
        ('name = "a"\nversion = "1"\ndependencies = ["idna.whl"]', False),
        ('name = "a"\nversion = "1"\noptional-dependencies = {}', False),
        ('name = "a"\nversion = "1"\ndynamic = []', False),
        ('name = "a"\ndynamic = ["version"]', False),
    ],
)
def test_a_bare_file_is_in_one_closed_plain_form(project: str, bare: bool) -> None:
    """Codex on the checkpoint 2 follow-ups: `packaging` reads more spellings than uv does, so only those both surely read count."""
    try:
        found = parse_pyproject(f"[project]\n{project}\n[tool.uv]\npackage = false\n".encode()).bare
    except UvRejected:
        found = False
    assert found is bare


def test_a_file_without_a_project_table_is_never_bare() -> None:
    assert parse_pyproject(b"[tool.uv]\npackage = false\n", names_only=True).bare is False


@pytest.mark.parametrize(("kind", "said"), [("virtual", ("resolution_settings",)), ("directory", ())])
def test_a_locked_folder_that_is_no_package_is_plainly_said_to_be_none(kind: str, said: tuple[str, ...]) -> None:
    """The same in a folder the lock has a package for, outside the workspace: uv would take it for a package there too."""
    lock = parse_uv_lock(
        b'version = 1\nrequires-python = ">=3.12"\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
        + f'[[package]]\nname = "core"\nversion = "1"\nsource = {{ {kind} = "core" }}\n'.encode()
    )
    app = parse_pyproject(b'[project]\nname = "app"\nversion = "1"\nrequires-python = ">=3.12"\n')
    flag = "false" if kind == "virtual" else "true"
    core = parse_pyproject(f'[project]\nname = "core"\nversion = "1"\n[tool.uv]\npackage = {flag}\nsources = {{}}\n'.encode())
    beside = next(package for package in lock.packages if package.name == "core")
    graph_ = project_lock(lock, app, member="app", target=None, workspace=((beside, core),))
    assert (graph_.stale, graph_.unchecked) == ((), said)


def test_an_empty_pair_of_brackets_in_a_marker_or_an_address_is_read() -> None:
    text = (
        b'[project]\nname = "app"\nversion = "1"\ndependencies = ["foo; platform_version == \'()\'", "bar @ https://h.example/()/b.whl"]\n'
    )
    assert len(parse_pyproject(text).dependencies) == 2


@pytest.mark.parametrize("version", ["true", "1.0"])
def test_a_lock_version_is_a_whole_number(version: str) -> None:
    with pytest.raises(UvRejected, match="unsupported_lock_version"):
        parse_uv_lock(f"version = {version}\n".encode())


def _indexed(url: str) -> str:
    return f'[[tool.uv.index]]\nname = "corp"\nurl = "{url}"\nexplicit = true\n[tool.uv.sources]\nfoo = {{ index = "corp" }}'


def test_the_index_a_source_names_is_compared_by_its_address() -> None:
    """`uv lock --check` of real uv 0.11.29 fails once the address behind a source's index changes, by a last slash too; only the
    userinfo does not count (Codex CP1 sixth review, 2)."""
    addresses = ["https://host.example/simple" + end for end in ("", "/", "?p=r", "?p=r/", "/?p=r", "?p=//a@r", "?p=//r")]
    for url in addresses:
        locked = f'{{ name = "foo", index = "{url}" }}'
        for other in (*addresses, url.replace("https://", "https://name@"), "https://other.example/simple"):
            graph_ = _fresh('"foo"', locked, _indexed(other))
            assert graph_.stale == (() if other.replace("name@", "") == url else ("requires_dist_changed",)), (url, other)
    locked = '{ name = "foo", index = "https://host.example/simple" }'
    assert _fresh('"foo"', locked, _indexed("https://host.example/simple")).unchecked == ()
    undefined = _fresh('"foo"', locked, '[tool.uv.sources]\nfoo = { index = "corp" }')
    assert (undefined.stale, undefined.unchecked) == ((), ("conditional_sources",))


def test_a_version_range_on_a_source_is_not_in_the_lock() -> None:
    """Real uv 0.11.29 drops the range of a requirement a source answers, but not of one an index answers."""
    path, index = '[tool.uv.sources]\nfoo = { path = "foo" }', _indexed("https://host.example/simple")
    assert _fresh('"foo>=1"', '{ name = "foo", directory = "foo" }', path).stale == ()
    assert _fresh('"foo>=1"', '{ name = "foo", index = "https://host.example/simple" }', index).stale == ("requires_dist_changed",)


@pytest.mark.parametrize(
    ("tool", "head", "stale", "unchecked"),
    [
        ('exclude-dependencies = ["Foo.Bar"]', '[manifest]\nexcludes = ["foo-bar"]', (), ()),
        ('exclude-dependencies = ["idna"]', "", ("constraints_changed",), ()),
        ('exclude-dependencies = ["foo"]\n[tool.uv.sources]\nfoo = { path = "foo" }', '[manifest]\nexcludes = ["foo"]', (), ()),
        ("", '[manifest]\nexcludes = ["idna"]', ("constraints_changed",), ()),
        ('resolution = "lowest"', '[options]\nresolution-mode = "lowest"', (), ()),
        ('resolution = "lowest"', "", ("settings_changed",), ()),
        (
            'resolution = "highest"\nprerelease = "if-necessary-or-explicit"\nfork-strategy = "requires-python"\nenvironments = []',
            "",
            (),
            (),
        ),
        ("environments = [\"sys_platform == 'linux'\"]", "", ("settings_changed",), ()),
        ("environments = [\"sys_platform == 'linux'\"]", "supported-markers = [\"sys_platform == 'linux'\"]", (), ("resolution_settings",)),
        ('dependency-metadata = [{ name = "foo" }]', '[[manifest.dependency-metadata]]\nname = "foo"', (), ("resolution_settings",)),
        ('dependency-metadata = [{ name = "foo" }]', "", ("settings_changed",), ()),
        # Codex CP1 third review 4: a setting written out counts, uv's default included
        ('resolution = "highest"', '[options]\nresolution-mode = "lowest"', ("settings_changed",), ("resolution_settings",)),
        ('resolution = "highest"', "", (), ()),
        ('resolution = "lowest"', '[options]\nresolution-mode = "lowest-direct"', ("settings_changed",), ("resolution_settings",)),
        # uv writes a date in full, so it is said to be unchecked and nothing is sent
        ('exclude-newer = "2026-01-01"', '[options]\nexclude-newer = "2026-01-01T18:30:00Z"', (), ("resolution_settings",)),
        ('exclude-newer-package = { idna = "2026-01-01" }', "", ("settings_changed",), ()),
        ("exclude-newer-package = {}", "", (), ()),
        ("environments = {}", "", ("settings_changed",), ("resolution_settings",)),  # uv refuses the file
        ("", '[options.exclude-newer-package]\nidna = "2026-01-01T18:30:00Z"', (), ("resolution_settings",)),
        # a setting only the lock shows may come from uv.toml, the user's own settings or the command line
        ("", '[options]\nresolution-mode = "lowest"', (), ("resolution_settings",)),
    ],
)
def test_the_settings_the_lock_was_resolved_under_are_compared(
    tool: str, head: str, stale: tuple[str, ...], unchecked: tuple[str, ...]
) -> None:
    """Fable on the fixes, 4: `uv lock --check` of real uv 0.11.29 calls each change of these stale. One that limits the lock is
    said even when both sides agree: a Windows answer from a Linux-only lock is not checked (Codex CP1 fifth review, 2)."""
    graph_ = _fresh("", "", tool, head)
    assert (graph_.stale, graph_.unchecked) == (stale, unchecked)


def test_a_project_with_another_version_than_its_lock_is_stale() -> None:
    def stale(version: str, locked: str) -> tuple[str, ...]:
        lock = f'version = 1\n[[package]]\nname = "app"\n{locked}\nsource = {{ virtual = "." }}\n'
        project = f'[project]\nname = "app"\n{version}\n'
        return project_lock(parse_uv_lock(lock.encode()), parse_pyproject(project.encode()), member="app", target=None).stale

    assert stale('version = "1.0.0-rc1"', 'version = "1.0.0rc1"') == stale('dynamic = ["version"]', "") == ()
    changed = [('version = "2"', 'version = "1"'), ('version = "2"', ""), ('dynamic = ["version"]', 'version = "1"')]
    assert {stale(*pair) for pair in changed} == {("members_changed",)}  # the last: Codex CP1 fourth review, 6
    with pytest.raises(UvRejected, match="pyproject_malformed"):
        parse_pyproject(b'[project]\nname = "app"\nversion = "not a version"\n')


def test_a_diff_shows_a_move_beside_another_change() -> None:
    """Fable on the fixes, 6."""

    def forked(first: str, second: str) -> UvGraph:
        text = 'version = 1\n[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [\n'
        text += f'{{ name = "foo", version = "1.0", source = {{ git = "{first}#{REV}" }} }}, {{ name = "foo", version = "{second}", source = {{ git = "x#{REV}" }} }}]\n'
        text += f'[[package]]\nname = "foo"\nversion = "1.0"\nsource = {{ git = "{first}#{REV}" }}\n'
        text += f'[[package]]\nname = "foo"\nversion = "{second}"\nsource = {{ git = "x#{REV}" }}\n'
        return project_lock(
            parse_uv_lock(text.encode()), parse_pyproject(b'[project]\nname = "app"\nversion = "1"\n'), member="app", target=None
        )

    moved = "changed foo 1.0, 2.0 -> 1.0, 3.0 (another address or revision of its source) [basis: lock]"
    assert uv_diff_result(forked("a", "2.0"), forked("b", "3.0")).rows[1:] == (moved,)
    assert uv_diff_result(forked("a", "2.0"), forked("a", "3.0")).rows[1:] == ("changed foo 1.0, 2.0 -> 1.0, 3.0 [basis: lock]",)


def test_the_versions_a_lock_can_put_in_one_environment() -> None:
    lock = parse_uv_lock(LOCK)
    old = versions_for(lock, target_environment(python="3.11.4", platform="linux"))
    new = versions_for(lock, target_environment(python="3.12.4", platform="win32"))
    assert (old["numpy"], new["numpy"]) == (["1.26.4"], ["2.1.0"])
    assert "colorama" not in old and new["colorama"] == ["0.4.6"]
    assert {"orjson", "ruff", "pytest", "internal-auth", "psycopg-binary"} <= old.keys()  # any extra and group, and what a member brings


_ROW = '[[package]]\nname = "{}"\nversion = "{}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'


def _here(body: str, head: str = "", python: str = "3.12.4") -> dict[str, list[str]]:
    lock = parse_uv_lock(f"version = 1\nrevision = 3\n{head}\n{body}".encode())
    return versions_for(lock, target_environment(python=python, platform="linux"))


def test_a_folder_the_environment_does_not_take_brings_nothing() -> None:
    app = '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\n'
    app += """dependencies = [{ name = "winonly", marker = "sys_platform == 'win32'" }]\n"""
    folder = '[[package]]\nname = "winonly"\nversion = "1"\nsource = { directory = "../winonly" }\ndependencies = [{ name = "idna" }]\n'
    assert _here(app + folder + _ROW.format("idna", "3.7")) == {}


def test_a_root_that_is_no_project_has_its_groups_too() -> None:
    groups = (
        '[manifest]\n[manifest.dependency-groups]\ndev = [{ name = "ruff" }, { name = "tool", marker = "sys_platform == \'win32\'" }]\n'
    )
    rows = _ROW.format("ruff", "1.0") + _ROW.format("tool", "1.0")
    assert _here(groups + rows) == {"ruff": ["1.0"]}
    assert _here(groups + rows + _ROW.format("ruff", "2.0")) == {}  # the lock does not say which one


def test_a_root_group_takes_the_version_and_the_source_it_asks_for() -> None:
    lock = """[manifest]
[manifest.dependency-groups]
dev = [
    { name = "tool", marker = "python_full_version < '3.12'", specifier = "==1.0" },
    { name = "tool", marker = "python_full_version >= '3.12'", specifier = "==2.0" },
    { name = "mine", marker = "python_full_version < '3.12'", directory = "../mine" },
    { name = "mine", marker = "python_full_version >= '3.12'", specifier = ">=1" },
]
[[package]]
name = "mine"
version = "9"
source = { directory = "../mine" }
dependencies = [{ name = "idna" }]
"""
    lock += "".join(_ROW.format(*row.split()) for row in ("tool 1.0", "tool 2.0", "mine 1.0", "idna 3.7"))
    assert _here(lock, python="3.11.9") == {"tool": ["1.0"], "idna": ["3.7"]}
    assert _here(lock) == {"tool": ["2.0"], "mine": ["1.0"]}


def test_what_an_unsettled_group_may_bring_makes_a_version_unsure() -> None:
    lock = """[manifest]
[manifest.dependency-groups]
dev = [{ name = "tool", specifier = "==1.0" }, { name = "ruff", specifier = "==1.0" }, { name = "helper" }]
"""
    lock += "".join(_ROW.format(*row.split()) for row in ("tool 1.0", "tool 2.0", "ruff 1.0", "helper 1.0"))
    lock += (
        _ROW.format("helper", "2.0")
        + 'dependencies = [{ name = "tool", version = "2.0", source = { registry = "https://pypi.org/simple" } }]\n'
    )
    here = _here(lock)
    assert {name: sorted(found) for name, found in here.items()} == {"tool": ["1.0", "2.0"], "ruff": ["1.0"]}


def test_what_an_undecided_marker_may_bring_makes_a_version_unsure() -> None:
    index = 'source = { registry = "https://pypi.org/simple" }'
    app = '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [\n'
    app += f'{{ name = "tool", version = "1.0", {index} }},\n'
    app += f"""{{ name = "tool", version = "2.0", {index}, marker = "platform_release == '6'" }},\n]\n"""
    here = _here(app + _ROW.format("tool", "1.0") + _ROW.format("tool", "2.0"))
    assert sorted(here["tool"]) == ["1.0", "2.0"]


def test_a_package_that_may_come_from_a_folder_has_no_sure_version() -> None:
    lock = """[manifest]
[manifest.dependency-groups]
one = [{ name = "tool", specifier = "==1.0" }, { name = "ruff", specifier = "==1.0" }]
two = [{ name = "tool", directory = "../tool" }]
[[package]]
name = "tool"
version = "2.0"
source = { directory = "../tool" }
"""
    assert _here(lock + _ROW.format("tool", "1.0") + _ROW.format("ruff", "1.0")) == {"ruff": ["1.0"]}


COMMIT = "0" * 40


@pytest.mark.parametrize(
    ("asked", "taken", "other"),
    [
        ('directory = "../a"', 'directory = "../a"', 'directory = "../b"'),
        ('editable = "../a"', 'editable = "../a"', 'directory = "../a"'),
        ('path = "../a.whl"', 'path = "../a.whl"', 'path = "../b.whl"'),
        ('url = "https://h.example/a.zip"', 'url = "https://h.example/a.zip"', 'url = "https://h.example/b.zip"'),
        (
            'url = "https://h.example/a.zip", subdirectory = "x"',
            'url = "https://h.example/a.zip", subdirectory = "x"',
            'url = "https://h.example/a.zip", subdirectory = "y"',
        ),
        (
            'git = "https://h.example/r?rev=v1"',
            f'git = "https://h.example/r?rev=v1#{COMMIT}"',
            f'git = "https://h.example/r?rev=v2#{COMMIT}"',
        ),
        ('git = "https://h.example/r"', f'git = "https://h.example/r#{COMMIT}"', f'git = "https://h.example/s#{COMMIT}"'),
    ],
)
def test_a_root_group_takes_the_very_source_it_asks_for(asked: str, taken: str, other: str) -> None:
    lock = f'[manifest]\n[manifest.dependency-groups]\ndev = [{{ name = "helper", {asked} }}, {{ name = "ruff", specifier = "==1.0" }}]\n'
    row = '[[package]]\nname = "helper"\nversion = "{}"\nsource = {{ {} }}\ndependencies = [{{ name = "{}" }}]\n'
    lock += row.format("1", taken, "idna") + row.format("2", other, "tool")
    lock += "".join(_ROW.format(*item.split()) for item in ("ruff 1.0", "idna 3.7", "tool 1.0"))
    assert _here(lock) == {"ruff": ["1.0"], "idna": ["3.7"]}
    assert _here(lock.replace(asked, 'directory = "../c"', 1)) == {"ruff": ["1.0"]}  # neither: the rest still counts


@pytest.mark.parametrize(
    ("head", "applies"),
    [
        ('requires-python = ">=3.12"', True),
        ('requires-python = ">=3.13"', False),
        ("supported-markers = [\"sys_platform == 'linux'\", \"sys_platform == 'darwin'\"]", True),
        ("supported-markers = [\"sys_platform == 'win32'\"]", False),
    ],
)
def test_an_environment_the_lock_leaves_out_has_no_versions(head: str, applies: bool) -> None:
    app = '[[package]]\nname = "app"\nversion = "1"\nsource = { virtual = "." }\ndependencies = [{ name = "idna" }]\n'
    assert _here(app + _ROW.format("idna", "3.7"), head) == ({"idna": ["3.7"]} if applies else {})
