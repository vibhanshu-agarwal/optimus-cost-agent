"""Plan 11.30 Task 2: change selection — deterministic mapping, reasons and the bounded broad fallback.

Pure controls over a synthetic repository: every dependency kind the selector must follow is planted
here (imports, packages, relative imports, string imports, `-m` launches, path reads, fixtures,
declared expensive-domain inputs, prose, machine data and configuration).
"""

from __future__ import annotations

import pytest

from tools.testing import test_profiles as profiles

_SOURCES = {
    "src/pkg/__init__.py": "",
    "src/pkg/core.py": "VALUE = 1\n",
    "src/pkg/util.py": "from pkg import core\n",
    "src/pkg/sub/__init__.py": "",
    "src/pkg/sub/leaf.py": "from ..core import VALUE\n",
    "src/pkg/winonly.py": "import sys\nWINDOWS = sys.platform == 'win32'\n",
    "src/pkg/native.py": "import ctypes\n",
    "tools/__init__.py": "",
    "tools/helper.py": "TABLE = 'tests/fixtures/data/table.json'\n",
    "tests/conftest.py": "",
    "tests/unit/test_core.py": "from pkg.util import core\n",
    "tests/unit/test_leaf.py": "import pkg.sub.leaf\n",
    "tests/unit/test_strings.py": "import importlib\nMODULE = importlib.import_module('pkg.core')\n",
    "tests/unit/test_launch.py": "import subprocess, sys\nsubprocess.run([sys.executable, '-m', 'tools.helper'], check=True)\n",
    "tests/unit/test_reads.py": "from pathlib import Path\nROOT = Path(__file__).parents[2]\nTEXT = (ROOT / 'tests' / 'fixtures' / 'other.txt').read_text()\n",
    "tests/unit/test_tool.py": "from tools import helper\n",
    "tests/unit/test_docs.py": "GUIDE = 'docs/guide.md'\n",
    "tests/unit/test_gate.py": "from pathlib import Path\nROOT = Path(__file__).parents[2]\nSOURCES = ROOT / 'src'\n",
    "tests/unit/test_platform.py": "import sys\nfrom pkg import native, winonly\nWINDOWS = sys.platform == 'win32'\n",
    "tests/unit/test_audit.py": "from pkg import core\n",
    "tests/unit/test_sealed.py": "SEALED = 1\n",
    "tests/unit/test_proc.py": "from pkg import util\n",
    "tests/e2e/test_e2e.py": "E2E = 1\n",
}
_DATA = (
    "tests/fixtures/data/table.json", "tests/fixtures/other.txt", "tests/fixtures/sealed/model.json",
    "docs/guide.md", "docs/other.md", "README.md", "pyproject.toml", "reports/r.json", "reports/notes.md", "data/blob.bin",
)
_TRACKED = (*_SOURCES, *_DATA)
_NODES = tuple(f"{path}::test_a" for path in _SOURCES if "/test_" in path) + ("tests/unit/test_core.py::test_b[1]",)
_MANIFEST = '''schema = "test-profiles-v1"
[[rules]]
tier = "audit-current"
paths = ["tests/unit/test_audit.py"]
why = "measures"
[[rules]]
tier = "audit-sealed"
paths = ["tests/unit/test_sealed.py"]
why = "replays"
[[rules]]
tier = "proc"
paths = ["tests/unit/test_proc.py", "tests/unit/test_launch.py"]
why = "spawns"
[[rules]]
tier = "gates"
paths = ["tests/unit/test_docs.py", "tests/unit/test_gate.py"]
why = "guards"
[[rules]]
tier = "e2e-local"
paths = ["tests/e2e/**"]
why = "e2e"
[[tags]]
name = "platform"
paths = ["tests/unit/test_platform.py"]
why = "reads the platform"
[[tags]]
name = "concurrency"
paths = ["tests/unit/test_core.py"]
why = "races"
[selection]
broad_paths = ["pyproject.toml", "tests/conftest.py", "tests/support/**"]
prose_gates = ["tests/unit/test_docs.py"]
platform_paths = []
[[inputs]]
paths = ["tests/fixtures/sealed/**"]
tiers = ["audit-sealed"]
why = "sealed model fixtures"
'''


@pytest.fixture(scope="module")
def manifest() -> profiles.ProfileManifest:
    return profiles.load_manifest(_MANIFEST)


@pytest.fixture(scope="module")
def classification(manifest: profiles.ProfileManifest) -> profiles.Classification:
    return profiles.classify_nodes(_NODES, manifest)


@pytest.fixture(scope="module")
def dependencies(manifest: profiles.ProfileManifest) -> profiles.DependencyMap:
    return profiles.build_dependency_map(_SOURCES, _TRACKED, manifest)


def _select(
    classification: profiles.Classification, dependencies: profiles.DependencyMap, *changes: profiles.Change,
    profile: str = "commit", provisional: tuple[tuple[str, str | None], ...] = (), old_graph: bool = True,
) -> profiles.Selection:
    view = "checkpoint" if profile == "checkpoint" else "commit"
    change_set = profiles.ChangeSet(view=view, changes=changes, provisional=provisional, old_graph=old_graph)
    return profiles.select_tests(change_set, classification, dependencies, profiles.ProfileRequest(profile))


def _m(path: str) -> profiles.Change:
    return profiles.Change("M", path)


def _files(selection: profiles.Selection) -> set[str]:
    return {node.split("::", 1)[0] for node in selection.nodes}


_ALL_GATES = {"tests/unit/test_docs.py", "tests/unit/test_gate.py"}


def test_name_status_output_is_parsed_nul_safely_with_renames_and_deletes() -> None:
    raw = b"M\0src/a.py\0R087\0old name.py\0new\nname.py\0D\0gone\t.py\0A\0docs/\xc3\xa9.md\0C100\0x.py\0y.py\0"
    assert profiles.parse_name_status(raw) == (
        profiles.Change("M", "src/a.py"),
        profiles.Change("R", "new\nname.py", "old name.py"),
        profiles.Change("D", "gone\t.py"),
        profiles.Change("A", "docs/é.md"),
        profiles.Change("C", "y.py", "x.py"),
    )
    with pytest.raises(profiles.SelectionError, match="name-status"):
        profiles.parse_name_status(b"M\0src/a.py\0R087\0only-one.py\0")


def test_modules_are_named_from_their_source_roots(dependencies: profiles.DependencyMap) -> None:
    assert dependencies.module_of["src/pkg/sub/leaf.py"] == "pkg.sub.leaf"
    assert dependencies.module_of["src/pkg/sub/__init__.py"] == "pkg.sub"
    assert dependencies.module_of["tools/helper.py"] == "tools.helper"
    assert dependencies.module_of["tests/unit/test_core.py"] == "tests.unit.test_core"


def test_a_module_change_selects_its_importers_tests_and_each_consumers_tests(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    """Issue 735: a commit runs the tests that import the changed module (by import, relative import or string) and,
    per production consumer, that consumer's tests (test_core and test_proc import util, test_leaf imports leaf)."""
    found = _select(classification, dependencies, _m("src/pkg/core.py"))
    assert _files(found) == {
        "tests/unit/test_strings.py", "tests/unit/test_audit.py", "tests/unit/test_core.py", "tests/unit/test_proc.py",
        "tests/unit/test_leaf.py", *_ALL_GATES,
    }
    assert found.fallback == () and found.label == "selected"
    # G accepted (Plan 11.30 Task 4): a commit keeps the current audit its change reaches, at quick depth.
    assert found.reasons["tests/unit/test_audit.py::test_a"] == "exercises src/pkg/core.py"
    assert found.reasons["tests/unit/test_core.py::test_a"] == "exercises src/pkg/core.py through src/pkg/util.py"
    assert found.reasons["tests/unit/test_leaf.py::test_a"] == "exercises src/pkg/core.py through src/pkg/sub/leaf.py"
    assert found.audit_depth == "quick"
    checkpoint = _select(classification, dependencies, _m("src/pkg/core.py"), profile="checkpoint")
    assert {"tests/unit/test_core.py", "tests/unit/test_leaf.py", "tests/unit/test_proc.py"} <= _files(checkpoint)  # unchanged


def test_a_package_init_change_selects_everything_under_the_package(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    found = _select(classification, dependencies, _m("src/pkg/sub/__init__.py"))
    assert _files(found) - _ALL_GATES == {"tests/unit/test_leaf.py"}


def test_a_renamed_or_deleted_module_selects_the_importers_of_its_old_name(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    renamed = _select(classification, dependencies, profiles.Change("R", "src/pkg/util2.py", "src/pkg/util.py"))
    assert _files(renamed) - _ALL_GATES == {"tests/unit/test_core.py", "tests/unit/test_proc.py"}
    deleted = _select(classification, dependencies, profiles.Change("D", "src/pkg/sub/leaf.py"))
    assert _files(deleted) - _ALL_GATES == {"tests/unit/test_leaf.py"}


def test_data_launch_and_tool_reads_select_their_readers(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    joined = _select(classification, dependencies, _m("tests/fixtures/other.txt"))
    assert _files(joined) - _ALL_GATES == {"tests/unit/test_reads.py"}
    through_tool = _select(classification, dependencies, _m("tests/fixtures/data/table.json"))
    assert _files(through_tool) - _ALL_GATES == {"tests/unit/test_tool.py", "tests/unit/test_launch.py"}
    launched = _select(classification, dependencies, _m("tools/helper.py"))
    assert _files(launched) - _ALL_GATES == {"tests/unit/test_tool.py", "tests/unit/test_launch.py"}
    gate = _select(classification, dependencies, _m("src/pkg/winonly.py"))
    assert "tests/unit/test_gate.py" in _files(gate)


def test_a_declared_input_selects_its_expensive_domain_and_says_why(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    found = _select(classification, dependencies, _m("tests/fixtures/sealed/model.json"))
    assert "tests/unit/test_sealed.py::test_a" in found.nodes
    assert found.domains["audit-sealed"].startswith("included")
    assert found.domains["e2e-local"].startswith("omitted")
    assert found.fallback == ()


@pytest.mark.parametrize("path", ["docs/guide.md", "docs/new-page.md", "README.md", "reports/notes.md", "docs/architecture-new.pdf"])
def test_prose_selects_docs_gates_and_its_readers_and_never_falls_back(
    classification: profiles.Classification, dependencies: profiles.DependencyMap, path: str,
) -> None:
    found = _select(classification, dependencies, profiles.Change("A" if "new" in path else "M", path))
    assert found.fallback == ()
    assert _files(found) == {"tests/unit/test_docs.py"}  # not every gate, no cost tier


@pytest.mark.parametrize("path", ["reports/r.json", "data/blob.bin", "tests/fixtures/new.json", "docs/reviews/new-manifest.json"])
def test_unmapped_machine_data_takes_the_bounded_broad_path(
    classification: profiles.Classification, dependencies: profiles.DependencyMap, path: str,
) -> None:
    found = _select(classification, dependencies, profiles.Change("A" if "new" in path else "M", path))
    assert found.fallback == (f"unmapped: {path}",)


def test_prose_in_a_scanned_folder_selects_the_gates_that_scan_it_and_no_cost_tier_scanner(manifest: profiles.ProfileManifest) -> None:
    """A docs folder that holds code is read whole by its scanners: a prose change there, even a new document,
    runs the gates among them (v4: all known gates that read those documents), never the cost-tier scanners."""
    scan = "from pathlib import Path\nROOT = Path(__file__).parents[2]\nDOCS = ROOT / 'docs'\n"
    sources = {**_SOURCES, "docs/sources/tool.py": "TOOL = 1\n", "tests/unit/test_gate.py": scan, "tests/unit/test_core.py": scan}
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "docs/sources/tool.py"), manifest)
    found = _select(profiles.classify_nodes(_NODES, manifest), dependencies, profiles.Change("A", "docs/new-topic.md"))
    assert found.fallback == ()
    assert _files(found) == {"tests/unit/test_docs.py", "tests/unit/test_gate.py"}
    assert found.reasons["tests/unit/test_gate.py::test_a"] == "prose: gate scans the folder of docs/new-topic.md"


def test_prose_in_a_folder_a_tool_scans_selects_the_gates_that_use_the_tool(manifest: profiles.ProfileManifest) -> None:
    """The scan can sit in a tool (`tools/doc_paths.py` reads every document): the gates importing it read a new
    document too, and are selected; cost-tier tests importing the same tool are not."""
    sources = {
        **_SOURCES, "docs/sources/tool.py": "TOOL = 1\n",
        "tools/scan.py": "from pathlib import Path\nROOT = Path(__file__).parents[1]\nDOCS = ROOT / 'docs'\n",
        "tests/unit/test_gate.py": "from tools import scan\n", "tests/unit/test_core.py": "from tools import scan\n",
    }
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "docs/sources/tool.py", "tools/scan.py"), manifest)
    found = _select(profiles.classify_nodes(_NODES, manifest), dependencies, profiles.Change("A", "docs/new-topic.md"))
    assert found.fallback == ()
    assert _files(found) == {"tests/unit/test_docs.py", "tests/unit/test_gate.py"}
    assert found.reasons["tests/unit/test_gate.py::test_a"] == "prose: gate scans the folder of docs/new-topic.md"


def test_a_source_only_scanned_by_whole_folder_gates_is_still_unmapped(manifest: profiles.ProfileManifest) -> None:
    """`ROOT / "src"` readers run for every src change, but they exercise no behaviour of a module nobody imports."""
    sources = {**_SOURCES, "src/pkg/orphan.py": "ORPHAN = 1\n"}
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "src/pkg/orphan.py"), manifest)
    classification = profiles.classify_nodes(_NODES, manifest)
    found = _select(classification, dependencies, _m("src/pkg/orphan.py"))
    assert found.fallback == ("unmapped: src/pkg/orphan.py",)
    assert "tests/unit/test_gate.py::test_a" in found.nodes


def test_naming_a_folder_of_code_scans_it_and_does_not_depend_on_its_files(manifest: profiles.ProfileManifest) -> None:
    """A runner that names `tests/unit` runs those tests; its own tests do not consume their bytes."""
    sources = {**_SOURCES, "src/pkg/runner.py": "TARGETS = 'tests/unit'\n", "tests/unit/test_runner.py": "from pkg import runner\n"}
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "src/pkg/runner.py", "tests/unit/test_runner.py"), manifest)
    classification = profiles.classify_nodes((*_NODES, "tests/unit/test_runner.py::test_a"), manifest)
    found = _select(classification, dependencies, _m("tests/unit/test_leaf.py"))
    assert _files(found) - _ALL_GATES == {"tests/unit/test_leaf.py"}


def test_a_change_that_reaches_no_test_is_unmapped(manifest: profiles.ProfileManifest) -> None:
    sources = {**_SOURCES, "src/pkg/internal.py": "INTERNAL = 1\n", "src/pkg/user.py": "from pkg import internal\n"}
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "src/pkg/internal.py", "src/pkg/user.py"), manifest)
    found = _select(profiles.classify_nodes(_NODES, manifest), dependencies, _m("src/pkg/internal.py"))
    assert found.fallback == ("unmapped: src/pkg/internal.py",)


def test_a_module_only_a_conftest_imports_is_unmapped_and_one_with_tests_is_dependency_selected(manifest: profiles.ProfileManifest) -> None:
    """Conftest-imported code runs inside every selected session, so it is not broad by itself: with test
    dependents it is selected through them; reached by no test, it is unmapped and takes the broad path."""
    sources = {
        **_SOURCES, "tests/conftest.py": "from tools import harness\nfrom pkg import core\n", "tools/harness.py": "HARNESS = 1\n",
    }
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "tools/harness.py"), manifest)
    classification = profiles.classify_nodes(_NODES, manifest)
    assert _select(classification, dependencies, _m("tools/harness.py")).fallback == ("unmapped: tools/harness.py",)
    assert _select(classification, dependencies, _m("src/pkg/core.py")).fallback == ()


@pytest.mark.parametrize("path", ["pyproject.toml", "tests/conftest.py", "tests/support/helpers.py"])
def test_common_configuration_selects_broad_core_gates_and_platform_but_no_undeclared_expensive_domain(
    classification: profiles.Classification, dependencies: profiles.DependencyMap, path: str,
) -> None:
    found = _select(classification, dependencies, _m(path))
    assert found.fallback == (f"broad: {path}",)
    tiers = {classification.tiers[node] for node in found.nodes}
    assert tiers == {"core", "gates"}
    assert set(profiles.profile_members(classification, "core")) <= set(found.nodes)
    assert "tests/unit/test_platform.py::test_a" in found.nodes and found.platform_triggers
    assert found.obligations == ("wsl-platform: next checkpoint",)
    for domain in ("proc", "audit-sealed", "audit-current", "e2e-local"):
        assert found.domains[domain].startswith("omitted"), found.domains


def test_no_single_change_turns_a_commit_into_the_full_suite(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    for path in _TRACKED:
        found = _select(classification, dependencies, _m(path))
        assert set(found.nodes) < set(_NODES), path
        if "tests/unit/test_audit.py::test_a" in found.nodes:  # only a change that reaches it, and only at quick depth
            assert found.audit_depth == "quick" and not found.reasons["tests/unit/test_audit.py::test_a"].startswith("fallback"), path
        else:
            assert found.audit_depth == "none", path
        if not path.startswith("tests/e2e/"):
            assert "tests/e2e/test_e2e.py::test_a" not in found.nodes, path


def test_a_platform_source_triggers_native_platform_nodes_and_a_wsl_obligation(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    for path in ("src/pkg/winonly.py", "src/pkg/native.py"):
        found = _select(classification, dependencies, _m(path))
        assert "tests/unit/test_platform.py::test_a" in found.nodes, path
        assert found.platform_triggers == (path,)
        assert found.obligations == ("wsl-platform: next checkpoint",)
    quiet = _select(classification, dependencies, _m("src/pkg/core.py"))
    assert quiet.platform_triggers == () and quiet.obligations == ()


def test_after_g_a_commit_runs_only_the_current_audits_its_changes_reach_and_only_at_quick_depth(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    """Plan 11.30 Task 5 (G accepted at Task 4): R5's changed-input quick switch. A commit keeps a current audit only
    when a changed input reaches it (never through broad fallback), and runs it at quick depth; the quick profile has
    none; a checkpoint runs every current audit at full depth."""
    reached = _select(classification, dependencies, _m("src/pkg/core.py"))
    assert "tests/unit/test_audit.py::test_a" in reached.nodes and reached.audit_depth == "quick"
    assert reached.domains["audit-current"].startswith("included: exercises src/pkg/core.py"), reached.domains
    unreached = _select(classification, dependencies, _m("src/pkg/winonly.py"))
    assert "tests/unit/test_audit.py::test_a" not in unreached.nodes and unreached.audit_depth == "none"
    assert unreached.domains["audit-current"].startswith("omitted"), unreached.domains
    broad = _select(classification, dependencies, _m("pyproject.toml"))
    assert "tests/unit/test_audit.py::test_a" not in broad.nodes and broad.audit_depth == "none"
    quick = _select(classification, dependencies, _m("src/pkg/core.py"), profile="quick")
    assert "tests/unit/test_audit.py::test_a" not in quick.nodes and quick.audit_depth == "none"
    assert _select(classification, dependencies, _m("src/pkg/core.py"), profile="checkpoint").audit_depth == "full"


def test_a_checkpoint_adds_all_gates_and_full_depth_current_audits_even_for_prose(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    found = _select(classification, dependencies, _m("docs/guide.md"), profile="checkpoint")
    assert {"tests/unit/test_audit.py::test_a", *(f"{gate}::test_a" for gate in _ALL_GATES)} <= set(found.nodes)
    assert found.audit_depth == "full"
    repeats = _select(classification, dependencies, _m("src/pkg/core.py"), profile="checkpoint")
    assert set(repeats.concurrency) == {"tests/unit/test_core.py::test_a", "tests/unit/test_core.py::test_b[1]"}
    assert _select(classification, dependencies, _m("docs/guide.md"), profile="checkpoint").concurrency == ()


def test_quick_is_change_selected_core_only(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    found = _select(classification, dependencies, _m("src/pkg/core.py"), profile="quick")
    assert _files(found) == {"tests/unit/test_core.py", "tests/unit/test_leaf.py", "tests/unit/test_strings.py"}
    broad = _select(classification, dependencies, _m("pyproject.toml"), profile="quick")
    assert set(broad.nodes) == set(profiles.profile_members(classification, "core"))


def test_an_empty_commit_is_no_commit_input_not_a_pass(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    found = _select(classification, dependencies)
    assert (found.label, found.nodes) == ("no-commit-input", ())


def test_provisional_unstaged_divergence_is_carried_and_selected(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    provisional = (("src/pkg/core.py", "a" * 64),)
    found = _select(classification, dependencies, _m("src/pkg/core.py"), provisional=provisional)
    assert found.provisional == provisional


def test_an_unavailable_old_view_takes_the_broad_path(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    found = _select(classification, dependencies, _m("src/pkg/core.py"), old_graph=False)
    assert found.fallback == ("old view unavailable",)


def test_selection_is_deterministic_and_every_node_has_a_reason(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    changes = (_m("src/pkg/core.py"), _m("tests/fixtures/sealed/model.json"), _m("docs/guide.md"))
    first = _select(classification, dependencies, *changes)
    second = _select(classification, dependencies, *reversed(changes))
    assert first == second
    assert list(first.nodes) == sorted(first.nodes)
    assert set(first.reasons) == set(first.nodes) and all(first.reasons.values())


def test_static_profiles_are_not_change_selected(
    classification: profiles.Classification, dependencies: profiles.DependencyMap,
) -> None:
    with pytest.raises(profiles.SelectionError, match="core"):
        _select(classification, dependencies, _m("src/pkg/core.py"), profile="core")


@pytest.mark.parametrize(
    ("body", "complaint"),
    [
        ('[selection]\nbroad_paths = "x"\n', "broad_paths"),
        ('[selection]\nunknown = []\n', "unknown"),
        ('[[inputs]]\npaths = ["x/**"]\nwhy = "w"\n', "exactly one of"),
        ('[[inputs]]\npaths = ["x/**"]\ntiers = ["fast"]\nwhy = "w"\n', "tier"),
        ('[[inputs]]\npaths = []\ntiers = ["proc"]\nwhy = "w"\n', "empty"),
    ],
)
def test_a_malformed_selection_section_is_refused(body: str, complaint: str) -> None:
    with pytest.raises(profiles.ManifestError, match=complaint):
        profiles.load_manifest('schema = "test-profiles-v1"\n' + body)


def test_relative_imports_resolve_from_the_importing_module_or_package(manifest: profiles.ProfileManifest) -> None:
    sources = {
        **_SOURCES,
        "src/pkg/sub/__init__.py": "from . import leaf\n",  # a package: `.` is the package itself
        "src/pkg/sibling.py": "from . import core\nfrom .sub import leaf\n",  # a module: `.` is its package
    }
    dependencies = profiles.build_dependency_map(sources, (*_TRACKED, "src/pkg/sibling.py"), manifest)
    assert "src/pkg/sub/__init__.py" in dependencies.importers["pkg.sub.leaf"]
    assert "src/pkg/sibling.py" in dependencies.importers["pkg.core"]
    assert "src/pkg/sibling.py" in dependencies.importers["pkg.sub.leaf"]
    assert "src/pkg/sub/leaf.py" in dependencies.importers["pkg.core"]  # `..core` from pkg.sub.leaf


# --- Issue 735 checkpoint 2: a commit runs the tests that exercise its change, not the whole import closure. ---
#
# Import-time breakage of any transitive dependent is caught before selection, by the full collection the runner makes
# (every test module is imported); API breakage by the always-run mypy hooks. Selection keeps the behavioural tests:
# the change's own tests, its readers' tests, its folder scanners (per test function) and the audits that read it.

_X_SOURCES = {
    "src/app/__init__.py": "from .core import VALUE\n",  # re-exports core
    "src/app/core.py": "VALUE = 1\n",
    "src/app/mid.py": "from app.core import VALUE\n",
    "src/app/top.py": "from app.mid import VALUE\n",
    "src/app/lonely.py": "LONELY = 1\n",
    "src/app/user.py": "from app import lonely\n",
    "src/app/other.py": "OTHER = 1\n",
    "tools/__init__.py": "",
    "tools/audit.py": "SOURCE_PATHS = ('src/app/other.py',)\n",
    "tools/catalog.py": "MODULES = ('src/app/core.py', 'src/app/other.py')\n",
    "tests/support/__init__.py": "",
    "tests/support/fake.py": "from app.core import VALUE\n",
    "tests/unit/test_core.py": "from app.core import VALUE\n",
    "tests/unit/test_mid.py": "from app.mid import VALUE\n",
    "tests/unit/test_top.py": "from app.top import VALUE\n",
    "tests/unit/test_package.py": "from app import VALUE\n",
    "tests/unit/test_submodule.py": "from app import other\n",
    "tests/unit/test_fake.py": "from tests.support.fake import VALUE\n",
    "tests/unit/test_user.py": "from app.user import lonely\n",
    "tests/unit/test_audit.py": "from tools import audit\n",
    "tests/unit/test_catalog.py": "from tools import catalog\n",
    "tests/unit/test_scan.py": (
        "import os\nfrom pathlib import Path\nROOT = Path(__file__).parents[2]\nSRC = ROOT / 'src'\n"
        "def _sources():\n    return sorted(SRC.rglob('*.py'))\n"
        "def test_scans():\n    assert _sources()\n"
        "def test_launches():\n    env = {'PYTHONPATH': os.pathsep.join([str(ROOT / 'src')])}\n    assert env\n"
        "def test_plain():\n    assert True\n"
    ),
}
_X_NODES = tuple(f"{path}::test_a" for path in _X_SOURCES if "/test_" in path and path != "tests/unit/test_scan.py") + (
    "tests/unit/test_audit.py::test_reads", "tests/unit/test_scan.py::test_scans", "tests/unit/test_scan.py::test_launches",
    "tests/unit/test_scan.py::test_plain",
)
_X_MANIFEST = '''schema = "test-profiles-v1"
[[rules]]
tier = "audit-current"
nodes = ["tests/unit/test_audit.py::test_reads"]
why = "measures the sources tools/audit.py names"
[[rules]]
tier = "gates"
nodes = ["tests/unit/test_catalog.py::test_a"]
why = "checks the catalog against the real tree"
[selection]
broad_paths = ["tests/support/**"]
prose_gates = []
platform_paths = []
'''


@pytest.fixture(scope="module")
def x_selection():
    manifest = profiles.load_manifest(_X_MANIFEST)
    classification = profiles.classify_nodes(_X_NODES, manifest)
    dependencies = profiles.build_dependency_map(_X_SOURCES, tuple(_X_SOURCES), manifest)

    def select(*paths: str) -> profiles.Selection:
        return _select(classification, dependencies, *(_m(path) for path in paths))

    return select


def test_a_module_change_runs_its_own_tests_and_each_consumers_tests(x_selection) -> None:
    """Codex's ruling (#735): a direct test of the changed file ends nothing on another branch. core has its own test,
    and its consumer mid's tests still run; top consumes mid, which has tests, so top's tests do not."""
    found = x_selection("src/app/core.py")
    files = _files(found) - {"tests/unit/test_catalog.py", "tests/unit/test_scan.py"}
    # own tests, the re-exporting package's and the wrapping helper's tests, and the consumer's tests
    assert files == {"tests/unit/test_core.py", "tests/unit/test_package.py", "tests/unit/test_fake.py", "tests/unit/test_mid.py"}
    assert "tests/unit/test_top.py::test_a" not in found.nodes
    assert found.reasons["tests/unit/test_core.py::test_a"] == "exercises src/app/core.py"
    assert found.reasons["tests/unit/test_mid.py::test_a"] == "exercises src/app/core.py through src/app/mid.py"
    assert found.fallback == ()


def test_a_package_import_of_a_submodule_does_not_see_through_the_package(x_selection) -> None:
    assert "tests/unit/test_submodule.py::test_a" not in x_selection("src/app/core.py").nodes


def test_a_module_without_tests_of_its_own_runs_its_nearest_tests(x_selection) -> None:
    found = x_selection("src/app/lonely.py")
    assert "tests/unit/test_user.py::test_a" in found.nodes
    assert found.reasons["tests/unit/test_user.py::test_a"] == "exercises src/app/lonely.py through src/app/user.py"
    assert found.fallback == ()


def test_an_audit_runs_only_when_a_source_it_reads_changes(x_selection) -> None:
    read = x_selection("src/app/other.py")
    assert "tests/unit/test_audit.py::test_reads" in read.nodes
    assert read.reasons["tests/unit/test_audit.py::test_reads"] == "audit reads src/app/other.py"
    assert read.audit_depth == "quick"
    assert "tests/unit/test_audit.py::test_a" not in read.nodes  # the audit tool's own unit test reads nothing real
    unread = x_selection("src/app/core.py")
    assert "tests/unit/test_audit.py::test_reads" not in unread.nodes and unread.audit_depth == "none"
    assert unread.domains["audit-current"].startswith("omitted")


def test_a_tool_that_names_a_code_file_adds_no_fixture_test(x_selection) -> None:
    """tools/catalog.py lists core.py: its real-tree check is a gate (global); its fixture tests are not exercisers."""
    found = x_selection("src/app/core.py")
    assert found.reasons["tests/unit/test_catalog.py::test_a"] == "commit: global gates for a code or data change"


def test_a_folder_scanner_is_selected_per_test_function_and_a_launch_root_is_not_a_scan(x_selection) -> None:
    found = x_selection("src/app/core.py")
    assert found.reasons["tests/unit/test_scan.py::test_scans"] == "scans the folder of src/app/core.py"
    assert "tests/unit/test_scan.py::test_launches" not in found.nodes  # src only on a child's import path
    assert "tests/unit/test_scan.py::test_plain" not in found.nodes


@pytest.mark.parametrize(
    "body",
    [
        "SRC = Path(__file__).parents[2] / 'src'\nfor _path in SRC.rglob('*.py'):\n    pass\n",  # module-level code reads it
        "import pytest\nSRC = Path(__file__).parents[2] / 'src'\n@pytest.fixture(autouse=True)\ndef _all():\n    return SRC\n",  # an autouse fixture
        "SRC = Path(__file__).parents[2] / 'src'\ndef _unused():\n    return SRC\n",  # nothing a test reaches names it
    ],
)
def test_a_folder_read_no_single_test_owns_selects_the_whole_file(body: str) -> None:
    sources = {**_X_SOURCES, "tests/unit/test_scan.py": f"from pathlib import Path\n{body}def test_scans():\n    assert True\ndef test_plain():\n    assert True\n"}
    manifest = profiles.load_manifest(_X_MANIFEST)
    nodes = ("tests/unit/test_scan.py::test_scans", "tests/unit/test_scan.py::test_plain")
    found = _select(profiles.classify_nodes(nodes, manifest), profiles.build_dependency_map(sources, tuple(sources), manifest), _m("src/app/core.py"))
    assert set(nodes) <= set(found.nodes)


def test_a_module_level_binding_belongs_to_the_tests_that_use_it() -> None:
    sources = {**_X_SOURCES, "tests/unit/test_scan.py": "from pathlib import Path\nFILES = sorted((Path(__file__).parents[2] / 'src').rglob('*.py'))\n"
               "def test_scans():\n    assert FILES\ndef test_plain():\n    assert True\n"}
    manifest = profiles.load_manifest(_X_MANIFEST)
    nodes = ("tests/unit/test_scan.py::test_scans", "tests/unit/test_scan.py::test_plain")
    found = _select(profiles.classify_nodes(nodes, manifest), profiles.build_dependency_map(sources, tuple(sources), manifest), _m("src/app/core.py"))
    assert "tests/unit/test_scan.py::test_scans" in found.nodes and "tests/unit/test_scan.py::test_plain" not in found.nodes


def test_the_full_import_closure_still_decides_whether_a_change_is_mapped(x_selection) -> None:
    """A change reaching tests only transitively is mapped (no broad fallback), and runs its nearest tests."""
    found = x_selection("src/app/top.py")
    assert found.fallback == ()
    assert "tests/unit/test_top.py::test_a" in found.nodes


@pytest.mark.parametrize(
    ("body", "selected"),
    [
        ("def test_scans(tmp_path):\n    assert (tmp_path / 'src').exists() is False\n", False),
        ("def _make(tmp_path):\n    return tmp_path / 'r'\ndef test_scans(tmp_path):\n    repo = _make(tmp_path)\n    (repo / 'src').mkdir()\n", False),
        ("def test_scans(root=Path('.')):\n    assert (root / 'src').exists()\n", True),  # any other root may be the checkout
        ("def test_scans(tmp_path):\n    repo = tmp_path\n    repo = Path(__file__).parents[2]\n    assert (repo / 'src').exists()\n", True),
    ],
)
def test_a_chain_rooted_at_a_temporary_folder_does_not_name_the_checkout(body: str, selected: bool) -> None:
    sources = {**_X_SOURCES, "tests/unit/test_scan.py": f"from pathlib import Path\n{body}"}
    manifest = profiles.load_manifest(_X_MANIFEST)
    nodes = ("tests/unit/test_scan.py::test_scans",)
    found = _select(profiles.classify_nodes(nodes, manifest), profiles.build_dependency_map(sources, tuple(sources), manifest), _m("src/app/core.py"))
    assert (nodes[0] in found.nodes) is selected


# --- Issue 735: the documentary route -- prose readers, the reviewed record family, a narrow collection. ---

_D_SOURCES = {
    "tools/__init__.py": "",
    "tools/docs.py": "INDEX = 'docs/index.md'\n",
    "tests/unit/test_docs.py": "GUIDE = 'docs/guide.md'\n",
    "tests/unit/test_hygiene.py": "HYGIENE = 1\n",
    "tests/unit/test_readme.py": "from pathlib import Path\nROOT = Path(__file__).parents[2]\ndef test_a():\n    assert (ROOT / 'README.md').read_text()\n",
    "tests/unit/test_fixture_readme.py": "def test_a(path):\n    (path / 'README.md').write_text('x')\n    assert 'README.md'\n",
    "tests/unit/test_tool_fixture.py": "from tools import docs\n",
    "tests/unit/test_tool_gate.py": "from tools import docs\n",
    "tests/unit/test_code.py": "CODE = 1\n",
}
_D_TRACKED = (*_D_SOURCES, "README.md", "docs/index.md", "docs/guide.md", "reports/closure.json")
_D_NODES = tuple(f"{path}::test_a" for path in _D_SOURCES if "/test_" in path)
_D_MANIFEST = '''schema = "test-profiles-v1"
[[rules]]
tier = "gates"
paths = ["tests/unit/test_tool_gate.py", "tests/unit/test_code.py"]
why = "guards"
[selection]
broad_paths = []
prose_gates = ["tests/unit/test_docs.py"]
platform_paths = []
[[records]]
path = "reports/closure.json"
schema = "closure.v1"
keys = ["schema", "plan", "state"]
files = ["tests/unit/test_hygiene.py"]
why = "plan references in tracked text"
'''


def _d_select(*changes: profiles.Change, records: tuple = (), nodes: tuple[str, ...] = _D_NODES) -> profiles.Selection:
    manifest = profiles.load_manifest(_D_MANIFEST)
    change_set = profiles.ChangeSet("commit", changes, records=records)
    return profiles.select_tests(change_set, profiles.classify_nodes(nodes, manifest), profiles.build_dependency_map(_D_SOURCES, _D_TRACKED, manifest), profiles.ProfileRequest("commit"))


def test_a_root_document_is_read_only_through_the_checkout_root_and_a_tool_adds_only_its_gates() -> None:
    readme = _d_select(_m("README.md"))
    assert _files(readme) == {"tests/unit/test_docs.py", "tests/unit/test_readme.py"}  # not the fixture's own README.md
    index = _d_select(_m("docs/index.md"))
    assert _files(index) == {"tests/unit/test_docs.py", "tests/unit/test_tool_gate.py"}  # the tool's gate, not its fixture test


@pytest.mark.parametrize(
    ("facts", "documentary"),
    [
        (("closure.v1", ("plan", "schema", "state")), True),
        (("closure.v1", ("plan", "schema")), True),  # a subset of the reviewed keys
        (("closure.v2", ("plan", "schema", "state")), False),  # another schema
        (("closure.v1", ("plan", "schema", "state", "new")), False),  # a new top-level field needs its own disposition
        ((None, ()), False),  # not a JSON object, unreadable or deleted
    ],
)
def test_only_the_reviewed_record_family_takes_the_documentary_route(facts: tuple, documentary: bool) -> None:
    found = _d_select(_m("reports/closure.json"), records=(("reports/closure.json", *facts),))
    if documentary:
        assert _files(found) == {"tests/unit/test_hygiene.py"} and found.fallback == ()
        assert found.reasons["tests/unit/test_hygiene.py::test_a"].startswith("record records[1] (reports/closure.json, closure.v1)")
    else:
        assert found.fallback[0] == "unrecognized record: reports/closure.json" and "tests/unit/test_code.py::test_a" in found.nodes


@pytest.mark.parametrize(
    ("changes", "records"),
    [
        ((_m("README.md"),), ()),
        ((_m("docs/index.md"), profiles.Change("R", "docs/archive/guide.md", "docs/guide.md")), ()),
        ((_m("docs/guide.md"), _m("reports/closure.json")), (("reports/closure.json", "closure.v1", ("plan", "schema")),)),
    ],
)
def test_a_documentary_commit_selects_the_same_nodes_from_its_candidate_files_as_from_the_whole_suite(changes: tuple, records: tuple) -> None:
    manifest = profiles.load_manifest(_D_MANIFEST)
    dependencies = profiles.build_dependency_map(_D_SOURCES, _D_TRACKED, manifest)
    change_set = profiles.ChangeSet("commit", changes, records=records)
    candidates = profiles.documentary_candidates(change_set, dependencies, profiles.ProfileRequest("commit"))
    assert candidates is not None
    narrow = tuple(node for node in _D_NODES if node.split("::", 1)[0] in candidates)
    assert _d_select(*changes, records=records, nodes=narrow).nodes == _d_select(*changes, records=records).nodes


@pytest.mark.parametrize(
    ("changes", "records", "profile"),
    [
        ((_m("README.md"), _m("tests/unit/test_code.py")), (), "commit"),  # mixed
        ((_m("reports/closure.json"),), (("reports/closure.json", "closure.v2", ("schema",)),), "commit"),  # unrecognized
        ((_m("README.md"),), (), "checkpoint"),  # only the commit route
        ((), (), "commit"),  # nothing to select from
    ],
)
def test_any_other_change_set_collects_the_whole_suite(changes: tuple, records: tuple, profile: str) -> None:
    manifest = profiles.load_manifest(_D_MANIFEST)
    dependencies = profiles.build_dependency_map(_D_SOURCES, _D_TRACKED, manifest)
    change_set = profiles.ChangeSet("checkpoint" if profile == "checkpoint" else "commit", changes, records=records)
    assert profiles.documentary_candidates(change_set, dependencies, profiles.ProfileRequest(profile)) is None


@pytest.mark.parametrize(
    ("body", "complaint"),
    [
        ('[[records]]\npath = "r/*.json"\nschema = "s"\nkeys = ["schema"]\nfiles = ["t"]\nwhy = "w"\n', "exactly one file"),
        ('[[records]]\npath = "r.json"\nschema = "s"\nkeys = ["plan"]\nfiles = ["t"]\nwhy = "w"\n', "keys must include schema"),
        ('[[records]]\npath = "r.json"\nschema = "s"\nkeys = ["schema"]\nwhy = "w"\n', "exactly the keys"),
    ],
)
def test_a_malformed_record_declaration_is_refused(body: str, complaint: str) -> None:
    with pytest.raises(profiles.ManifestError, match=complaint):
        profiles.load_manifest('schema = "test-profiles-v1"\n' + body)


def test_the_isolated_rule_names_nodes_and_a_dead_pattern_is_reported() -> None:
    manifest = profiles.load_manifest('schema = "test-profiles-v1"\n[isolated]\nnodes = ["tests/unit/test_core.py::test_a", "tests/unit/test_gone.py::test_a"]\nwhy = "w"\n')
    classification = profiles.classify_nodes(_NODES, manifest)
    assert classification.isolated == frozenset({"tests/unit/test_core.py::test_a"})
    assert "isolated: tests/unit/test_gone.py::test_a" in classification.unmatched
    with pytest.raises(profiles.ManifestError, match="isolated"):
        profiles.load_manifest('schema = "test-profiles-v1"\n[isolated]\nnodes = ["tests/unit/test_core.py"]\nwhy = "w"\n')


def test_a_consumer_without_tests_passes_on_to_its_own_consumers_on_that_branch_only() -> None:
    sources = {**_X_SOURCES, "src/app/mid.py": "from app.core import VALUE\n", "tests/unit/test_mid.py": "MID = 1\n"}  # mid untested
    manifest = profiles.load_manifest(_X_MANIFEST)
    found = _select(profiles.classify_nodes(_X_NODES, manifest), profiles.build_dependency_map(sources, tuple(sources), manifest), _m("src/app/core.py"))
    assert found.reasons["tests/unit/test_top.py::test_a"] == "exercises src/app/core.py through src/app/top.py"
    assert found.reasons["tests/unit/test_core.py::test_a"] == "exercises src/app/core.py"


@pytest.mark.parametrize(
    ("changed", "selected"),
    [("src/app/other.py", True), ("tools/catalog.py", True), ("README.md", False)],
)
def test_a_test_handing_the_checkout_root_to_a_folder_walker_runs_for_changes_in_its_folders(changed: str, selected: bool) -> None:
    """Issue 735 (Fable's review): `launch_functions(_ROOT)` walks src/ and tools/ in a helper; the test file names no
    folder, yet it reads the real checkout and runs for any change under those folders."""
    sources = {
        **_X_SOURCES,
        "tests/support/inventory.py": "DIRECTORIES = ('src', 'tools')\ndef functions(root):\n    return [p for d in DIRECTORIES for p in (root / d).rglob('*.py')]\n",
        "tests/unit/test_inventory.py": "from pathlib import Path\nfrom tests.support.inventory import functions\n_ROOT = Path(__file__).parents[2]\n"
                                        "def test_real():\n    assert functions(_ROOT)\ndef test_fixture(tmp_path):\n    assert not functions(tmp_path)\n",
    }
    manifest = profiles.load_manifest(_X_MANIFEST)
    nodes = (*_X_NODES, "tests/unit/test_inventory.py::test_real", "tests/unit/test_inventory.py::test_fixture")
    tracked = (*sources, "README.md")
    found = _select(profiles.classify_nodes(nodes, manifest), profiles.build_dependency_map(sources, tracked, manifest), _m(changed))
    assert ("tests/unit/test_inventory.py::test_real" in found.nodes) is selected
    assert "tests/unit/test_inventory.py::test_fixture" not in found.nodes or found.reasons["tests/unit/test_inventory.py::test_fixture"] != found.reasons.get("tests/unit/test_inventory.py::test_real")
    if selected:
        assert found.reasons["tests/unit/test_inventory.py::test_real"].startswith("inspects ")
