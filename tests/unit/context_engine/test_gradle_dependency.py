"""Plan 12.18 Task 2: the Gradle literal scanner, version catalog, lock projection and the Gradle operation table.

Gradle answers are never a resolved graph: declarations are `declared`, a lock is `lock` by configuration, and every
graph answer (why, conflicts, diff, graph coverage) is `unknown` until a matching approved native report exists.
"""

from __future__ import annotations

import ast
import sys
import time
from pathlib import Path

import pytest

from context_engine.gradle_dependency import (
    MAX_BUILD_BYTES,
    MAX_UNRESOLVED,
    GradleRejected,
    gradle_baseline,
    gradle_inventory_result,
    native_only_result,
    parse_catalog,
    parse_lockfile,
    parse_settings,
    reaches_outside,
    scan_build,
)


def _decls(scan):
    return {(d.configuration, d.group, d.artifact, d.version, d.kind) for d in scan.declarations}


def _reasons(scan):
    return {u.reason for u in scan.unresolved}


GROOVY = b"""
plugins { id 'java' }
dependencies {
    implementation 'org.springframework:spring-core:6.1.4'
    runtimeOnly "org.postgresql:postgresql:42.7.3"
    implementation platform('org.springframework.boot:spring-boot-dependencies:3.2.3')
    testImplementation group: 'org.junit.jupiter', name: 'junit-jupiter', version: '5.10.2'
    compileOnly 'org.projectlombok:lombok'
}
"""

KOTLIN = b"""
plugins { java }
dependencies {
    implementation("org.springframework:spring-core:6.1.4")
    runtimeOnly("org.postgresql:postgresql:42.7.3")
    implementation(platform("org.springframework.boot:spring-boot-dependencies:3.2.3"))
    testImplementation(group = "org.junit.jupiter", name = "junit-jupiter", version = "5.10.2")
    compileOnly("org.projectlombok:lombok")
}
"""

EXPECTED = {
    ("implementation", "org.springframework", "spring-core", "6.1.4", "module"),
    ("runtimeOnly", "org.postgresql", "postgresql", "42.7.3", "module"),
    ("implementation", "org.springframework.boot", "spring-boot-dependencies", "3.2.3", "platform"),
    ("testImplementation", "org.junit.jupiter", "junit-jupiter", "5.10.2", "module"),
    ("compileOnly", "org.projectlombok", "lombok", None, "module"),
}


def test_groovy_and_kotlin_literals_project_identically() -> None:
    groovy = scan_build("build.gradle", GROOVY)
    kotlin = scan_build("build.gradle.kts", KOTLIN)
    assert _decls(groovy) == EXPECTED
    assert _decls(kotlin) == EXPECTED
    assert groovy.unresolved == () and kotlin.unresolved == ()


def test_sources_name_the_file_and_line() -> None:
    scan = scan_build("app/build.gradle", GROOVY)
    sources = {d.artifact: d.source for d in scan.declarations}
    assert sources["spring-core"] == "app/build.gradle:4"
    assert sources["lombok"] == "app/build.gradle:8"


def test_comments_hide_declarations_and_strings_keep_slashes() -> None:
    data = b"""
dependencies {
    // implementation 'com.example:hidden-line:1.0'
    /* implementation 'com.example:hidden-block:1.0'
       implementation 'com.example:hidden-block2:1.0' */
    implementation 'com.example:kept:1.0' // trailing comment
    implementation "com.example:slashes:1.0" /* inline */
}
"""
    scan = scan_build("build.gradle", data)
    assert {d.artifact for d in scan.declarations} == {"kept", "slashes"}
    assert scan.unresolved == ()


@pytest.mark.parametrize(
    ("line", "reason"),
    [
        (b'implementation "org.example:lib:$libVersion"', "interpolation"),
        (b'implementation("org.example:lib:${libs.versions.x.get()}")', "interpolation"),
        (b"implementation 'org.example:lib:1.+'", "dynamic_version"),
        (b"implementation 'org.example:lib:latest.release'", "dynamic_version"),
        (b"implementation 'org.example:lib:[1.0,2.0)'", "dynamic_version"),
        (b"implementation project(':core')", "project_dependency"),
        (b"implementation files('libs/a.jar')", "unsupported_syntax"),
        (b"implementation deps.someLib", "unsupported_syntax"),
        (b"implementation 'org.example:lib:1.0:sources'", "unsupported_notation"),
    ],
)
def test_dynamic_and_unsupported_declarations_are_unresolved(line: bytes, reason: str) -> None:
    scan = scan_build("build.gradle", b"dependencies {\n    " + line + b"\n}\n")
    assert scan.declarations == ()
    assert [(u.source, u.reason) for u in scan.unresolved] == [("build.gradle:2", reason)]


def test_convention_logic_and_build_tooling_are_coverage_limits() -> None:
    data = b"""
buildscript {
    dependencies { classpath 'com.example:plugin:1.0' }
}
dependencies {
    if (useFast) { implementation 'com.example:fast:1.0' }
    implementation('com.example:with-closure:1.0') {
        exclude group: 'commons-logging'
    }
}
"""
    scan = scan_build("build.gradle", data)
    assert {d.artifact for d in scan.declarations} == {"with-closure"}
    assert {"build_tooling", "conditional_logic", "declaration_closure"} <= _reasons(scan)


def test_constraints_are_their_own_kind() -> None:
    data = b"""
dependencies {
    constraints {
        implementation 'com.fasterxml.jackson.core:jackson-databind:2.17.0'
    }
    implementation enforcedPlatform('org.example:bom:1.0')
}
"""
    scan = scan_build("build.gradle", data)
    assert _decls(scan) == {
        ("implementation", "com.fasterxml.jackson.core", "jackson-databind", "2.17.0", "constraint"),
        ("implementation", "org.example", "bom", "1.0", "enforced_platform"),
    }


CATALOG = b"""
[versions]
spring = "6.1.4"
rich = { strictly = "[1.0,2.0)" }

[libraries]
spring-core = { module = "org.springframework:spring-core", version.ref = "spring" }
spring_web = { group = "org.springframework", name = "spring-web", version.ref = "spring" }
postgres = "org.postgresql:postgresql:42.7.3"
lombok = { module = "org.projectlombok:lombok" }
ranged = { module = "org.example:ranged", version.ref = "rich" }
boot-bom = { module = "org.springframework.boot:spring-boot-dependencies", version = "3.2.3" }

[bundles]
spring = ["spring-core", "spring-web"]
"""


def test_catalog_aliases_resolve_to_coordinates() -> None:
    catalog = parse_catalog(CATALOG)
    data = b"""
dependencies {
    implementation(libs.spring.core)
    implementation libs.spring.web
    runtimeOnly(libs.postgres)
    compileOnly libs.lombok
    implementation(platform(libs.boot.bom))
    testImplementation(libs.bundles.spring)
    implementation(libs.ranged)
    implementation(libs.missing.alias)
}
"""
    scan = scan_build("build.gradle.kts", data, catalog)
    assert _decls(scan) == {
        ("implementation", "org.springframework", "spring-core", "6.1.4", "module"),
        ("implementation", "org.springframework", "spring-web", "6.1.4", "module"),
        ("runtimeOnly", "org.postgresql", "postgresql", "42.7.3", "module"),
        ("compileOnly", "org.projectlombok", "lombok", None, "module"),
        ("implementation", "org.springframework.boot", "spring-boot-dependencies", "3.2.3", "platform"),
        ("testImplementation", "org.springframework", "spring-core", "6.1.4", "module"),
        ("testImplementation", "org.springframework", "spring-web", "6.1.4", "module"),
    }
    assert {d.via for d in scan.declarations if d.artifact == "postgresql"} == {"libs.postgres"}
    assert {"rich_version", "unknown_catalog_alias"} <= _reasons(scan)


def test_aliases_without_a_catalog_are_unresolved() -> None:
    scan = scan_build("build.gradle", b"dependencies {\n    implementation libs.spring.core\n}\n")
    assert scan.declarations == ()
    assert _reasons(scan) == {"no_catalog"}


def test_malformed_catalog_is_rejected() -> None:
    with pytest.raises(GradleRejected):
        parse_catalog(b"[libraries\nbroken")


LOCK = b"""# This is a Gradle generated file for dependency locking.
# Manual edits can break the build and are not advised.
# This file is expected to be part of source control.
org.springframework:spring-core:6.1.4=compileClasspath,runtimeClasspath
org.springframework:spring-jcl:6.1.4=compileClasspath,runtimeClasspath
org.postgresql:postgresql:42.7.3=runtimeClasspath
empty=annotationProcessor,testAnnotationProcessor
"""


def test_lockfile_records_versions_by_configuration() -> None:
    lock = parse_lockfile(LOCK)
    assert {(e.group, e.artifact, e.version, e.configurations) for e in lock.entries} == {
        ("org.springframework", "spring-core", "6.1.4", ("compileClasspath", "runtimeClasspath")),
        ("org.springframework", "spring-jcl", "6.1.4", ("compileClasspath", "runtimeClasspath")),
        ("org.postgresql", "postgresql", "42.7.3", ("runtimeClasspath",)),
    }
    assert lock.empty == ("annotationProcessor", "testAnnotationProcessor")


def test_lockfile_with_no_empty_configurations_ends_with_a_bare_empty_line() -> None:
    lock = parse_lockfile(b"org.postgresql:postgresql:42.7.3=runtimeClasspath\nempty=\n")
    assert lock.empty == () and len(lock.entries) == 1


@pytest.mark.parametrize(
    "line",
    [b"not-a-coordinate=compileClasspath", b"g:a:1.0", b"g:a:1.0=", b"g:a:1.0=bad config", b"g:a:${v}=compileClasspath"],
)
def test_malformed_lockfile_lines_are_rejected(line: bytes) -> None:
    with pytest.raises(GradleRejected):
        parse_lockfile(line + b"\n")


def test_lock_only_inventory_is_labelled_lock_and_graph_unknown() -> None:
    result = gradle_inventory_result("app", None, parse_lockfile(LOCK))
    assert result.operation == "inventory"
    assert result.status == "partial"
    lock_rows = [row for row in result.rows if row.startswith("lock ")]
    assert lock_rows and all(row.endswith("[basis: lock]") for row in lock_rows)
    assert "lock org.postgresql:postgresql:42.7.3 in runtimeClasspath [basis: lock]" in result.rows
    assert any(row.startswith("graph unknown") and row.endswith("[basis: native-only]") for row in result.rows)
    assert not any("resolved" in label for label in result.labels)


def test_declared_inventory_keeps_declarations_and_frontier() -> None:
    scan = scan_build("build.gradle", b"dependencies {\n    implementation 'g.x:a:1.0'\n    implementation \"g.x:b:$v\"\n}\n")
    result = gradle_inventory_result("app", scan, None)
    assert "declared module g.x:a:1.0 in implementation at build.gradle:2 [basis: declared]" in result.rows
    assert result.frontier == ("unresolved interpolation at build.gradle:3",)
    assert result.coverage["declarations"] == 1 and result.coverage["unresolved"] == 1


def test_unknown_configuration_scope_is_flagged() -> None:
    scan = scan_build("build.gradle", b"dependencies {\n    myCustomConf 'g.x:a:1.0'\n}\n")
    result = gradle_inventory_result("app", scan, None)
    assert any(row.startswith("declared module g.x:a:1.0 in myCustomConf (scope unknown)") for row in result.rows)


@pytest.mark.parametrize("operation", ["why", "conflicts", "diff"])
def test_native_only_operations_are_unknown_without_a_report(operation: str) -> None:
    result = native_only_result(operation)
    assert result.operation == operation
    assert result.status == "failed"
    assert result.reason == "dependency.native_report_required"
    assert result.rows == () and result.labels == ("unknown: needs a matching approved Gradle resolution report",)


def test_inputs_are_bounded() -> None:
    with pytest.raises(GradleRejected):
        scan_build("build.gradle", b"x" * (MAX_BUILD_BYTES + 1))
    deep = b"dependencies {\n" + b"a {\n" * 80 + b"}\n" * 81
    scan = scan_build("build.gradle", deep)
    assert "nesting_limit" in _reasons(scan)
    # Fable CP1 minor 6: a megabyte of unmodeled statements stays a bounded list that says it stopped
    many = b"dependencies {\n" + b"if (x) { implementation 'a:b:1' }\n" * 30_000 + b"}\n"
    scan = scan_build("build.gradle", many)
    assert len(scan.unresolved) <= MAX_UNRESOLVED and scan.truncated and scan.unresolved[-1].reason == "unresolved_limit"


def test_non_utf8_build_file_is_rejected() -> None:
    with pytest.raises(GradleRejected):
        scan_build("build.gradle", b"dependencies {\n implementation '\xff\xfe'\n}\n")


def test_scanner_imports_only_stdlib_and_the_engine() -> None:
    """The plan adds no grammar wheels: the scanner is stdlib plus the engine's own modules."""
    source = Path(__file__).resolve().parents[3] / "src" / "context_engine" / "gradle_dependency.py"
    found = set()
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module.split(".")[0])
    assert found <= set(sys.stdlib_module_names) | {"context_engine"}, found


GROOVY_BOOT = b"""plugins {
    id 'java'
    id 'org.springframework.boot' version '3.2.3'
}
java {
    toolchain {
        languageVersion = JavaLanguageVersion.of(21)
    }
}
dependencies {
    implementation platform('org.springframework.cloud:spring-cloud-dependencies:2023.0.1')
}
"""
KOTLIN_BOOT = b"""plugins {
    java
    id("org.springframework.boot") version "3.2.3"
}
java {
    toolchain {
        languageVersion.set(JavaLanguageVersion.of(21))
    }
}
dependencies {
    implementation(platform("org.springframework.cloud:spring-cloud-dependencies:2023.0.1"))
}
"""


@pytest.mark.parametrize(("name", "data"), [("build.gradle", GROOVY_BOOT), ("build.gradle.kts", KOTLIN_BOOT)])
def test_the_baseline_reads_the_boot_plugin_toolchain_and_cloud_platform(name: str, data: bytes) -> None:
    base = gradle_baseline(scan_build(name, data))
    assert (base.boot, base.java, base.cloud) == ("3.2.3", 21, "2023.0.1")
    assert base.boot_source == f"plugin org.springframework.boot at {name}:3"
    assert base.java_property == f"java toolchain at {name}:7"


@pytest.mark.parametrize(
    ("line", "java"),
    [
        (b"sourceCompatibility = '17'", 17),
        (b"sourceCompatibility = JavaVersion.VERSION_17", 17),
        (b"java.sourceCompatibility = JavaVersion.VERSION_11", 11),
        (b"sourceCompatibility = 1.8", 8),
    ],
)
def test_source_compatibility_is_a_java_baseline(line: bytes, java: int) -> None:
    base = gradle_baseline(scan_build("build.gradle", line + b"\n"))
    assert base.java == java and base.java_property == "sourceCompatibility at build.gradle:1"


def test_a_boot_platform_is_the_baseline_when_no_plugin_pins_it() -> None:
    data = b"dependencies {\n    implementation platform('org.springframework.boot:spring-boot-dependencies:3.2.3')\n}\n"
    base = gradle_baseline(scan_build("build.gradle", data))
    assert (base.boot, base.boot_source) == ("3.2.3", "platform org.springframework.boot:spring-boot-dependencies:3.2.3 at build.gradle:2")


def test_a_catalog_plugin_alias_pins_boot() -> None:
    catalog = parse_catalog(b'[plugins]\nspring-boot = { id = "org.springframework.boot", version = "3.2.3" }\n')
    base = gradle_baseline(scan_build("build.gradle.kts", b"plugins {\n    alias(libs.plugins.spring.boot)\n}\n", catalog))
    assert (base.boot, base.boot_source) == ("3.2.3", "plugin org.springframework.boot via libs.plugins.spring.boot at build.gradle.kts:2")


@pytest.mark.parametrize(
    "data",
    [
        b"plugins {\n    id 'org.springframework.boot' version \"$bootVersion\"\n}\n",
        b"plugins {\n    id 'org.springframework.boot'\n}\n",
        b"subprojects {\n    java { toolchain { languageVersion = JavaLanguageVersion.of(21) } }\n}\n",
    ],
    ids=["interpolated", "versionless", "convention"],
)
def test_an_unpinned_or_convention_baseline_stays_unknown(data: bytes) -> None:
    base = gradle_baseline(scan_build("build.gradle", data))
    assert (base.boot, base.java) == (None, None)


def test_settings_name_the_root_project_and_literal_includes() -> None:
    settings = parse_settings(b"rootProject.name = 'shop'\ninclude 'core', ':web:api'\ninclude(\"tools\")\n// include 'hidden'\n")
    assert (settings.roots, settings.projects, settings.unknown) == (("shop",), ("core", "web:api", "tools"), None)
    assert settings.names("folder") == ("folder", "shop", "core", "web", "api", "tools")  # `web:api` also creates `web`
    assert parse_settings(b"include 'core'\n").names("checkout") == ("checkout", "core")  # the root defaults to its folder


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"include(*dirs)\n", "dynamic_include"),
        (b'include "$name"\n', "dynamic_include"),
        (b"includeBuild '../lib'\n", "included_build"),
        (b"project(':core').name = 'renamed'\n", "renamed_project"),
        (b"rootProject.name = name\n", "dynamic_root_name"),
        (b"settings.include('extra')\n", "unrecognized_settings_form"),  # Fable CP1 minor 1
        (b"rootProject.setName('other')\n", "unrecognized_settings_form"),
        (b"apply from: 'more-settings.gradle'\n", "unrecognized_settings_form"),
        (b'apply(from = "more.settings.gradle.kts")\n', "unrecognized_settings_form"),
        (b'if (ci) {\n  settings.include("ci-tools")\n}\n', "unrecognized_settings_form"),
        (b"rootProject.children.each {\n  it.buildFileName = 'x.gradle'\n}\n", "unrecognized_settings_form"),
        (b"getRootProject().name = 'q'\n", "unrecognized_settings_form"),  # Fable on the CP1 fixes, 1
        (b"settings.getRootProject().setName('q')\n", "unrecognized_settings_form"),
        (b"include ':a'\nproject(':a').setName('b')\n", "unrecognized_settings_form"),
        (b"include ':a'\nfindProject(':a').name = 'b'\n", "unrecognized_settings_form"),
        (b"include ':a'\nproject(':a').with {\n  name = 'b'\n}\n", "unrecognized_settings_form"),
        (b'include(":a")\nproject(":a").apply { name = "b" }\n', "unrecognized_settings_form"),
        (b"include ':a'\ndef p = project(':a')\np.name = 'b'\n", "unrecognized_settings_form"),
        # Codex CP1 re-review 3: only the statements the parser knows are read
        (b"apply([from: 'names.gradle'])\n", "unrecognized_settings_form"),
        (b"apply plugin: 'com.acme.modules'\n", "unrecognized_settings_form"),
        (b"plugins {\n  id 'com.acme.modules' version '1'\n}\n", "unrecognized_settings_form"),
        (b"plugins {\n  id('com.gradle.develocity') version '4' ; include 'lib'\n}\n", "unrecognized_settings_form"),
        (b"evaluate(new File('names.gradle'))\n", "unrecognized_settings_form"),
        (b"def names = load('names.txt')\n", "unrecognized_settings_form"),
        (b"def names = /'/\ninclude 'lib'\ndef more = /'/\n", "unrecognized_settings_form"),  # a regular expression that hides code
        (b"def x = \"${include('lib')}\"\n", "unrecognized_settings_form"),
        (b"def add() {\n  return 'x'\n}\n", "unrecognized_settings_form"),
        (b"if (add()) {\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  include 'lib'\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  repositories {\n    getSettings().include('lib')\n  }\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  'include'('lib')\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  def x = \"${settings.include('lib')}\"\n}\n", "unrecognized_settings_form"),
        (b"gradle.beforeProject { }\n", "unrecognized_settings_form"),
        (b"include 'a'\n}\n", "unrecognized_settings_form"),
        (b"include 'a'\nif (ci) {\n", "unrecognized_settings_form"),
        # Fable on the fixes, 1: code that reaches the settings by a name in a string, or that a string hides
        (b"def z = getProperty('rootProject').name = 'lib'\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  getProperty('rootProject').name = 'lib'\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  scriptTarget['rootProject'].name = 'lib'\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  properties['rootProject'].setName('lib')\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  def p = properties\n  p.get('rootProject').name = 'lib'\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  x.'rootProject'.name = 'lib'\n}\n", "unrecognized_settings_form"),
        (b'def note = """6" pipe""" + include("lib")\n', "unrecognized_settings_form"),
        (b"def note = '''a' + '''\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  \\u0069nclude 'lib'\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  repositories {\n    addNames 'lib'\n  }\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  addNames<Local>('lib')\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  run file('names.gradle')\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  load names\n}\n", "unrecognized_settings_form"),
        (b"def x = \"${load('names')}\"\n", "unrecognized_settings_form"),
        (b'def x = "${a ? {b} : c}"\n', "unrecognized_settings_form"),
        (b"import static com.acme.Names.file\n", "unrecognized_settings_form"),
        (b"import com.acme.file\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  properties.each {\n    it.value.name = 'lib'\n  }\n}\n", "unrecognized_settings_form"),
        (b"pluginManagement {\n  x['a'].name = 'lib'\n}\n", "unrecognized_settings_form"),
        # Codex CP1 third review 5: a rule or a script dependency can put other code behind a known plugin's id
        (
            b"pluginManagement {\n  resolutionStrategy {\n    eachPlugin {\n      useModule('corp:settings:1')\n    }\n  }\n}\n"
            b"plugins {\n  id 'com.gradle.develocity' version '4'\n}\n",
            "unrecognized_settings_form",
        ),
        (
            b"buildscript {\n  dependencies {\n    classpath 'corp:settings:1'\n  }\n}\nplugins {\n  id 'com.gradle.develocity'\n}\n",
            "unrecognized_settings_form",
        ),
        # the same class, found by attacking the fix: a renamed import, an escape read before the code is, a string this reader
        # would take for a comment or end too early, and a call inside a project's path
        (b"import org.gradle.kotlin.dsl.apply as set\n", "unrecognized_settings_form"),
        (b"// \\u000a include 'lib'\n", "unrecognized_settings_form"),
        (b"def x = '\\u0027 + include(\\u0027lib\\u0027) + \\u0027'\n", "unrecognized_settings_form"),
        (b"def x = $//a/$; include 'lib'\n", "unrecognized_settings_form"),
        (b'def x = "${\'"\'}" + include("lib") + "${\'"\'}"\n', "unrecognized_settings_form"),
        (b'def x = "${\'"\'} \' // " + include("lib")\n', "unrecognized_settings_form"),
        (b"project(\"${include 'lib'}\").projectDir = file('x')\n", "unrecognized_settings_form"),
    ],
)
def test_settings_a_name_cannot_be_read_from_are_unknown(data: bytes, reason: str) -> None:
    assert parse_settings(data).unknown == reason


@pytest.mark.parametrize(
    "data",
    [
        b"if (ci) {\n  rootProject.name = 'shop-ci'\n} else {\n  rootProject.name = 'shop'\n}\n",
        b"rootProject.name = 'shop-ci'\nrootProject.name = 'shop'\n",
    ],
)
def test_every_literal_root_name_is_protected(data: bytes) -> None:
    """Codex CP1 review blocker 1: a conditional settings file keeps every name it may take, and the folder's own name,
    which applies when no assignment runs."""
    assert parse_settings(data).names("folder") == ("folder", "shop-ci", "shop")


@pytest.mark.parametrize("end", ["\n", "\r\n", "\r"])
def test_every_line_ending_ends_a_comment(end: str) -> None:
    """Codex CP1 third review 1: Kotlin and Groovy end a comment at a bare carriage return too."""
    text = f'rootProject.name = "shop"{end}// Modules{end}include("lib"){end}'
    assert parse_settings(text.encode()).names("f") == ("f", "shop", "lib")


def test_a_plugin_module_rule_is_read_when_no_settings_plugin_is_applied() -> None:
    for block in (
        b"pluginManagement { resolutionStrategy { eachPlugin { useModule('corp:x:1') } } }",
        b"buildscript { dependencies { classpath 'x:y:1' } }",
    ):
        assert parse_settings(block + b"\ninclude 'lib'\n").names("f") == ("f", "lib")


def test_an_include_may_run_over_several_lines() -> None:
    assert parse_settings(b"include ':a',\n    // the web one\n    ':b:c'\nrootProject.name = 'shop'\n").names("f") == (
        "f",
        "shop",
        "a",
        "b",
        "c",
    )
    assert parse_settings(b"include ':a',\n").unknown == "dynamic_include"


ORDINARY = {
    "groovy": """import org.gradle.api.initialization.resolve.RepositoriesMode
pluginManagement {
    repositories {
        maven { url 'https://host.example/one' }
        maven {
            name = 'corp'
            url = uri("${System.getenv('CORP') ?: 'https://host.example'}/maven")
            credentials { username = System.getProperty('corp.user'); password = providers.gradleProperty('corp.pass').get() }
            content { includeGroupByRegex 'com\\\\.acme.*'; excludeGroup 'org.other' }
        }
        gradlePluginPortal()
    }
    plugins { id 'org.springframework.boot' version '4.1.3' apply false }
    resolutionStrategy { eachPlugin { if (requested.id.namespace == 'com.acme') { useVersion("${requested.version}") } } }
}
plugins { id 'org.gradle.toolchains.foojay-resolver-convention' version '1.0.0' }
dependencyResolutionManagement {
    repositoriesMode.set(org.gradle.api.initialization.resolve.RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    repositories { mavenCentral() }
    versionCatalogs { create('libs') { from(files('gradle/other.versions.toml')); version('boot', '4.1.3'); library('web', 'org.x', 'web').versionRef('boot') } }
}
toolchainManagement {
    jvm { javaRepositories { repository('foojay') { resolverClass = org.gradle.toolchains.foojay.FoojayToolchainResolver } } }
}
def ci = System.getenv('CI') != null
if (ci) { include 'ci-tools' }
rootProject.name = 'shop'
include 'lib'
""",
    "kotlin": """@file:Suppress("UnstableApiUsage")
pluginManagement {
    repositories { google(); mavenCentral(); maven("https://host.example/maven") { authentication { create<BasicAuthentication>("basic") } } }
    plugins { id("org.springframework.boot") version "4.1.3" apply false }
}
plugins { id("com.gradle.develocity") version "4.0" }
develocity { buildScan { termsOfUseUrl = "https://gradle.com/terms-of-service"; publishing.onlyIf { System.getenv("CI") != null } } }
val ci: String = System.getenv("CI") ?: "no"
val url = "https://host.example/${System.getenv("AREA") ?: 'a'}/x"
enableFeaturePreview("TYPESAFE_PROJECT_ACCESSORS")
rootProject.name = "shop"
if (ci == "yes") { include("ci-tools") }
include(
    "lib",
)
""",
}


@pytest.mark.parametrize("language", ORDINARY)
def test_an_ordinary_settings_file_is_read(language: str) -> None:
    """Fable on the fixes, 3: the closed list must hold what real settings files say, or lookups stop for no reason."""
    settings = parse_settings(ORDINARY[language].encode())
    assert settings.unknown is None and set(settings.names("shop")) == {"shop", "lib", "ci-tools"}


def test_a_project_s_folder_can_be_set_without_stopping_lookups() -> None:
    """The common non-renaming form stays readable: only the folder moves, not the name."""
    data = b"include ':a'\nproject(':a').projectDir = file('modules/a')\nproject(':a').buildFileName = 'a.gradle'\n"
    assert parse_settings(data).unknown is None and parse_settings(data).names("folder") == ("folder", "a")


COMMON_SETTINGS = b"""import java.nio.file.Files
@file:Suppress("UnstableApiUsage")
pluginManagement {
    repositories {
        gradlePluginPortal()
        maven { url = uri("https://plugins.gradle.org/m2/") }
        mavenCentral { content { includeGroupByRegex("com\\\\.acme.*"); includeGroup("org.x") } }
    }
    plugins { id("com.acme.modules") version "1" }
}
plugins {
    id("org.gradle.toolchains.foojay-resolver-convention") version "0.8.0"
    id 'com.gradle.develocity' version '4.0' apply false
}
dependencyResolutionManagement {
    repositoriesMode.set(RepositoriesMode.FAIL_ON_PROJECT_REPOS)
    versionCatalogs { create("libs") { from(files("gradle/libs.versions.toml")) } }
}
enableFeaturePreview("TYPESAFE_PROJECT_ACCESSORS")
def ci = System.getenv('CI') != null
val local: String = "dev"
rootProject.name = "shop"
include("core")
if (ci && System.getenv("X") == 'y') {
    include 'ci-tools'
} else if (!ci) {
    include 'dev-tools'
}
project(':core').projectDir = new File(settingsDir, 'modules/core')
"""


def test_the_usual_settings_statements_stay_readable() -> None:
    """Codex CP1 re-review 3: the closed list covers what ordinary settings files hold, so their names stay known."""
    settings = parse_settings(COMMON_SETTINGS)
    assert settings.unknown is None
    assert settings.names("folder") == ("folder", "shop", "core", "ci-tools", "dev-tools")


def test_a_byte_order_mark_hides_no_statement() -> None:
    """Beside Fable on Codex's seventh review, 1: Gradle 9.5.0 reads one in a Kotlin file, and refuses one in a catalog or a lockfile."""
    mark = b"\xef\xbb\xbf"
    build, settings = b'dependencies {\n    implementation("a.b:c:1")\n}\n', b'rootProject.name = "x"\n'
    assert len(scan_build("build.gradle.kts", build).declarations) == 1
    assert scan_build("build.gradle.kts", mark + build) == scan_build("build.gradle.kts", build)
    assert parse_settings(mark + settings) == parse_settings(settings) and parse_settings(settings).unknown is None
    with pytest.raises(GradleRejected, match="catalog_malformed"):
        parse_catalog(mark + b'[versions]\nlib = "1"\n')
    with pytest.raises(GradleRejected, match="lockfile_malformed"):
        parse_lockfile(mark + b"a.b:c:1=x\nempty=\n")


@pytest.mark.parametrize(
    ("path", "text", "outside"),
    [
        ("build.gradle", "apply plugin: 'java'\nrepositories { mavenCentral(); maven { url 'https://x.example/r' } }", False),
        ("build.gradle", "apply from: 'gradle/a.gradle'", False),
        ("build.gradle", "apply(from: file('gradle/a.gradle'))", False),
        ("build.gradle", 'apply from: "${rootProject.projectDir}/gradle/a.gradle", to: this', False),
        ("app/build.gradle.kts", 'apply(from = rootProject.file("gradle/a.gradle.kts"))', False),
        ("app/build.gradle", "apply from: '../gradle/a.gradle'", False),
        ("build.gradle", "apply { from 'gradle/a.gradle' }", False),
        ("settings.gradle", "includeBuild('logic') { dependencySubstitution { } }", False),
        ("app/settings.gradle", "includeBuild '../logic'", False),
        ("settings.gradle", "project(':a').projectDir = new File(settingsDir, 'x/a')", False),
        ("settings.gradle.kts", 'project(":a").projectDir = rootDir.resolve("x/a")', False),
        ("build.gradle", "tasks.register('c', Copy) { from sourceSets.main.output; from({ x }) }", False),
        ("build.gradle.kts", "tasks.jar.apply { from(configurations.runtimeClasspath.get()) }", False),
        ("build.gradle", 'description = "Configuration to apply from our guide, or includeBuild it"', False),
        ("sub/settings.gradle", "includeBuild(settingsDir.resolve('../logic'))", False),
        ("sub/settings.gradle", "includeFlat 'shared', 'other'", False),
        ("settings.gradle", 'rootProject.children.each { it.buildFileName = "${it.name}.gradle.kts" }', False),
        ("modules/app/build.gradle", "dependencies { implementation files('../lib/a.jar') }", False),
        ("modules/app/build.gradle", 'apply from: "$projectDir/../shared.gradle"', False),
        ("modules/app/build.gradle", "apply from: rootProject.file('../../shared.gradle')", True),
        ("modules/app/build.gradle", "dependencies { implementation files(rootProject.file('../a.jar')) }", True),
        ("modules/app/build.gradle", "rootProject.allprojects { apply from: '../../shared.gradle' }", True),
        ("modules/app/build.gradle", "project(':') { p -> apply from: '../../shared.gradle' }", True),
        ("modules/app/build.gradle", "apply from: 'config/build.gradle'", True),  # whose own `..` would start here
        ("modules/app/build.gradle", "apply from: new File('shared.gradle')", True),
        ("modules/app/build.gradle", "apply from: new File(rootDir.parentFile, 'a.gradle')", True),
        ("build.gradle", "dependencies { implementation files('a.jar', '/x/b.jar') }", True),
        ("build.gradle", "sourceSets.main.java.srcDirs = ['/x/src']", True),
        ("build.gradle", "dependencies { implementation files(new File(rootDir.parentFile, 'a.jar')) }", True),
        ("sub/settings.gradle", "includeBuild(new File(rootProject.projectDir, '../logic'))", True),  # a folder the script may move
        ("settings.gradle", "includeFlat 'shared'", True),
        (
            "nested/build/settings.gradle.kts",
            'x { from(files(project(":shared").projectDir.parentFile.parentFile.resolve("libs.versions.toml"))) }',
            True,
        ),
        ("nested/settings.gradle", "def a = new File(project(':shared').projectDir, '../a.toml')", True),
        ("nested/settings.gradle", "def a = rootProject.projectDir.parentFile", True),
        ("nested/settings.gradle", "project(':a').with { p = projectDir.parentFile }", True),
        ("nested/settings.gradle.kts", 'project(":shared").projectDir = file("../shared")', False),
        ("nested/settings.gradle", "project(':a').projectDir = new File(settingsDir, '../a')", False),
        ("app/build.gradle", "subprojects.each { p -> files(new File(p.projectDir, '../a.jar')) }", True),
        ("app/build.gradle", "def a = other.projectDir.parentFile", True),
        ("app/build.gradle", "def a = [project.projectDir.parentFile, this.projectDir.parentFile, projectDir.parentFile]", False),
        ("settings.gradle.kts", 'x { from(files(File(java.net.URI("FILE:/opt/libs.versions.toml")))) }', True),
        ("build.gradle.kts", 'repositories { flatDir { dirs("\\\\x") } }', True),
        ("build.gradle.kts", 'repositories { flatDir { dirs("\\\\-shared\\\\jars") } }', True),
        ("build.gradle", 'repositories { flatDir { dirs("/ shared/jars") } }', True),
        ("build.gradle", "repositories { flatDir { dirs(/D:shared/) } }", True),
        ("build.gradle", "def a = files({$//opt/shared/a.jar/$})", True),
        ("build.gradle", "def a = b ?: /lib/", True),
        ("build.gradle", "def a = files(\"${'/opt'}/a.jar\")", True),
        ("app/build.gradle", "def a = files(new File('../a.jar'))", True),
        ("app/settings.gradle", "def a = java.nio.file.Path.of('../a.jar')", True),
        ("app/settings.gradle.kts", 'x(layout.settingsDirectory.dir("..").file("a"), layout.settingsDirectory.dir("..").file("b"))', False),
        ("build.gradle", "def a = b.split(/\\/|'/) + (c ==~ /^[0-9]+$/) + \"${d.replace(':', '/')}\" + 4 / 2 / 1", False),
        ("build.gradle", "def a = b.matches('\\\\d+') || b.startsWith('/api')", False),
        ("settings.gradle.kts", 'versionCatalogs { create("x") { from(files("\\u002Fopt/libs.versions.toml")) } }', True),
        ("build.gradle", "def a = files('\\57opt/a.jar')", True),
        ("build.gradle", "def a = files('\\u002e./a.jar')", True),
        ("build.gradle", "def a = files($//opt/a.jar/$)", True),
        ("build.gradle", "def a = files($/../a.jar/$)", True),
        ("build.gradle", "def a = files(/..\\/a.jar/)", True),
        ("build.gradle", "def a = files(/a\\/..\\/..\\/a.jar/)", True),
        ("build.gradle", "def a = files(/C:\\/a.jar/)", True),
        ("build.gradle", 'repositories { flatDir { dirs("lib", "/") } }', True),
        ("build.gradle", "def a = files('C:a.jar', '\\\\\\\\')", True),
        ("build.gradle", "def a = uri('jar:file:/opt/a.jar!/')", True),
        (
            "app/build.gradle.kts",
            'files(layout.projectDirectory.dir("..").file("a.jar"), layout.projectDirectory.dir("..").file("b.jar"))',
            False,
        ),
        ("build.gradle", "def a = b.replace('\\\\', '/') + '/' + c.split('/')[0]; def d = c == '/'; def e = c =~ /x$/", False),
        ("build.gradle", "def a = 'caf\\u00e9' + 'x\\n\\t' + c.replaceAll('(a)', '\\\\1')", False),
        ("settings.gradle.kts", 'versionCatalogs { create("libs") { from(files(listOf("/opt/company/libs.versions.toml"))) } }', True),
        ("build.gradle.kts", 'repositories { flatDir { dirs(setOf("lib", "/opt/lib")) } }', True),
        ("build.gradle", "sourceSets { main { java { srcDirs = [project.file('src'), '/opt/src'] as Set } } }", True),
        ("build.gradle", "def shared = '/opt/shared'", True),
        ("build.gradle", "def shared = '\\\\\\\\server\\\\shared'", True),
        ("build.gradle", "dependencies { implementation files(/\\/opt\\/a.jar/) }", True),
        ("build.gradle.kts", 'val shared = """/opt/shared"""', True),
        ("build.gradle", "def a = x =~ /'/ ? files('/opt/a.jar') : b", True),
        ("modules/app/build.gradle", "def a = layout.projectDirectory.dir('..').dir('..').dir('..').file('a.jar')", True),
        ("modules/app/build.gradle", "def a = new File(projectDir.parentFile.parentFile.parentFile, 'a.jar')", True),
        ("modules/app/build.gradle", "def a = new File(projectDir.parentFile, '../../a.jar')", True),
        ("modules/app/build.gradle", "def a = layout.settingsDirectory.file('../a.jar')", True),
        ("modules/app/build.gradle", "def a = new File(projectDir.parentFile.parentFile, 'a.jar')", False),
        ("modules/app/build.gradle", "def a = files('../a.jar', '../b.jar', '../c.jar')", False),
        ("build.gradle", "description = \"Read the guide from '/docs/setup'.\"", False),
        ("build.gradle", "processResources { exclude '/secret/**', '/x' }\ndef v = 'a'.split('\\\\d+\\\\.')", False),
        ("build.gradle", "def p = ['a', 'b'].join('/')\noutput.parentFile.mkdirs()", False),
        ("sub/settings.gradle", "includeFlat names", True),
        ("sub/settings.gradle", "includeFlat '../../shared'", True),
        ("settings.gradle", "include ':..:shared'", True),
        ("sub/settings.gradle", "project(':a').buildFileName = '../../a.gradle'", True),
        ("sub/settings.gradle", "project(':a').setBuildFileName('gradle/a.gradle')", True),
        ("sub/settings.gradle", "project(':a').buildFileName = chosen", True),
        ("settings.gradle", "sourceControl { gitRepository(uri('https://x.example/r')) { producesModule('a:b') } }", True),
        ("build.gradle", "// it's\napply from: shared // isn't it", True),
        ("build.gradle", "def a = /'/\napply from: shared\ndef b = /'/", True),  # a pattern this reader takes for a string
        ("build.gradle", "// apply from: '/x/a.gradle'\ndef r = 'a/../b'\nif (p.projectDir == q) {}", False),
        ("build.gradle", "apply from: '/x/a.gradle'", True),
        ("build.gradle", "apply from: 'C:/x/a.gradle'", True),
        ("build.gradle", "apply from: '../a.gradle'", True),
        ("app/build.gradle", "apply from: '../../a.gradle'", True),
        ("gradle/a.gradle", "apply from: '../b.gradle'", True),  # it starts from the project that applies it
        ("build.gradle", "apply from: 'https://x.example/a.gradle'", True),
        ("build.gradle", "apply from: shared", True),
        ("build.gradle", "apply from: 'gradle/' + name", True),
        ("build.gradle", 'apply from: "$shared/a.gradle"', True),
        ("build.gradle", 'apply from: "$rootDir/../a.gradle"', True),
        ("build.gradle", "apply {\n  plugin 'java'\n  from shared\n}", True),
        ("build.gradle", "subprojects({ apply from: 'a.gradle'\n apply from: shared })", True),
        ("build.gradle.kts", 'apply(from = uri("file:///x/a.gradle.kts"))', True),
        ("settings.gradle", "includeBuild '../logic'", True),
        ("settings.gradle", "pluginManagement { includeBuild(logic) }", True),
        ("settings.gradle", "project(':a').projectDir = file('../a')", True),
        ("settings.gradle", "project(':a').setProjectDir(new File('/x/a'))", True),
        ("settings.gradle", "libs { from(files('../../libs.versions.toml')) }", True),
        ("build.gradle", "dependencies { implementation files('/x/a.jar') }", True),
        ("build.gradle", "repositories { maven { url 'file:/x/r' } }", True),
        ("settings.gradle.kts", 'libs { from(files(rootProject.getProjectDir().getParentFile().resolve("c.toml"))) }', True),
        ("settings.gradle.kts", 'libs { from(files(rootProject.projectDir.toPath().parent.resolve("c.toml").toFile())) }', True),
        ("settings.gradle", "def f = getRootDir().getParentFile()", True),
        ("settings.gradle", "def f = settingsDir.absoluteFile.toPath().resolveSibling('x')", True),
        ("settings.gradle", "libs { from(files(new File(rootDir, 'a').parentFile.parentFile)) }", True),
        ("settings.gradle", "libs { from(files(shared)) }", True),
        ("settings.gradle", "libs { from shared }", True),
        ("settings.gradle", "libs { from(files('gradle/' + name)) }", True),
        ("settings.gradle", "libs { from(files('../x.toml')) }", True),
        ("settings.gradle", "libs { from(files('gradle/x.toml')) }", False),
        ("settings.gradle", "libs { from( files(new File(rootDir, 'gradle/x.toml')) ) }", False),
        ("settings.gradle", 'libs { from( "com.acme:catalog:1.0") }', False),
        ("buildSrc/settings.gradle.kts", 'libs { from(files("../gradle/libs.versions.toml")) }', False),
        ("buildSrc/settings.gradle.kts", 'libs { from(layout.files("../../x.toml")) }', True),
        ("build.gradle", "def f = file('x').parentFile.parentFile", True),
        ("build.gradle", "def f = buildFile.toPath().parent.parent", True),
        ("app/build.gradle", "def f = projectDir.toPath().parent.parent", True),
        ("app/build.gradle", "def f = getProjectDir().getParentFile()", False),
        ("build.gradle", "file('out/a.txt').parentFile.mkdirs()", False),
        ("build.gradle", "out.get().asFile.parentFile.mkdirs()", False),
    ],
)
def test_what_a_build_script_names_outside_the_workspace(path: str, text: str, outside: bool) -> None:
    assert reaches_outside(path, text.encode()) is outside


def test_a_build_script_too_long_to_read_counts_as_reaching_outside() -> None:
    assert reaches_outside("build.gradle", b"x" * (MAX_BUILD_BYTES + 1))


@pytest.mark.parametrize(
    "piece", ["'a'+", "${", "apply{", "'a", "= /", "a.split(", "'/'+", "projectDir.", "(~ ", "\\\\", "/*", "{'a'", "b.c="]
)
def test_a_long_build_script_is_read_in_time(piece: str) -> None:
    started = time.monotonic()
    reaches_outside("build.gradle", (piece * (200_000 // len(piece))).encode())
    assert time.monotonic() - started < 10


def test_a_persons_own_script_has_no_neighbours_in_the_workspace() -> None:
    assert reaches_outside("init.gradle", b"apply from: 'a.gradle'", copied=False)
    assert not reaches_outside("init.gradle", b"allprojects { apply from: rootProject.file('gradle/a.gradle') }", copied=False)
    assert reaches_outside("init.gradle", b"allprojects { apply from: rootProject.file('../a.gradle') }", copied=False)
    assert not reaches_outside("init.gradle", b'allprojects { apply from: "$rootDir/a.gradle" }', copied=False)
