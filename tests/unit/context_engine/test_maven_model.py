"""Plan 12.17 control M1: the shared POM projection and the positive coordinate grammar."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from context_engine.maven_model import (
    MAX_POM_BYTES,
    CoordinateRejected,
    PomRejected,
    coordinate,
    parse_coordinate,
    project_pom,
)

_ENGINE = Path(__file__).resolve().parents[3] / "src" / "context_engine"
NS = 'xmlns="http://maven.apache.org/POM/4.0.0"'


def pom(body: str, *, ns: str = NS, declaration: str = '<?xml version="1.0" encoding="UTF-8"?>') -> bytes:
    return f"{declaration}<project {ns}><modelVersion>4.0.0</modelVersion>{body}</project>".encode()


@pytest.mark.parametrize("module", ["maven_model.py", "dependency.py"])
def test_projection_modules_import_only_stdlib_defusedxml_and_each_other(module: str) -> None:
    allowed = set(sys.stdlib_module_names) | {"defusedxml", "context_engine"}
    found = set()
    for node in ast.walk(ast.parse((_ENGINE / module).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            found.add(node.module or "")
    assert {name for name in found if name.split(".")[0] not in allowed} == set()
    assert {name for name in found if name.startswith("context_engine")} <= {"context_engine.maven_model"}


def test_projects_identity_parent_management_dependencies_and_profiles() -> None:
    model = project_pom(
        pom(
            "<parent><groupId>org.example</groupId><artifactId>parent</artifactId><version>1</version><relativePath/></parent>"
            "<artifactId>app</artifactId><packaging>pom</packaging>"
            "<properties><lib.version>2.0</lib.version></properties>"
            "<dependencyManagement><dependencies><dependency><groupId>org.bom</groupId><artifactId>bom</artifactId>"
            "<version>3</version><type>pom</type><scope>import</scope></dependency></dependencies></dependencyManagement>"
            "<dependencies><dependency><groupId>org.lib</groupId><artifactId>lib</artifactId><version>${lib.version}</version>"
            "<optional>true</optional><exclusions><exclusion><groupId>*</groupId><artifactId>*</artifactId></exclusion></exclusions>"
            "</dependency></dependencies>"
            "<modules><module>child</module></modules>"
            "<profiles><profile><id>jdk</id><activation><jdk>17</jdk></activation></profile></profiles>"
            "<build><plugins><plugin><dependencies><dependency><groupId>ignored</groupId><artifactId>x</artifactId>"
            "</dependency></dependencies></plugin></plugins></build>"
        )
    )
    assert (model.group, model.artifact, model.version, model.packaging) == (None, "app", None, "pom")
    assert model.parent is not None and model.parent.relative_path == ""
    assert model.properties == (("lib.version", "2.0"),)
    [managed] = model.dependency_management
    assert (managed.scope, managed.type) == ("import", "pom")
    [dependency] = model.dependencies  # plugin dependencies are outside the projection
    assert (dependency.version, dependency.optional, dependency.exclusions[0].matches(("a", "b"))) == ("${lib.version}", "true", True)
    assert model.modules == ("child",)
    assert model.profiles[0].activation == "conditional"
    assert not model.declares_repositories


def test_plain_namespace_utf8_bom_and_ranges_survive_projection() -> None:
    body = "<groupId>g</groupId><artifactId>a</artifactId><version>1</version><dependencies><dependency><groupId>x</groupId><artifactId>y</artifactId><version>[1.0,2.0)</version></dependency></dependencies><repositories/>"
    model = project_pom(b"\xef\xbb\xbf" + pom(body, ns=""))
    assert model.dependencies[0].version == "[1.0,2.0)"
    assert model.declares_repositories


def test_repositories_flags_split_top_level_profile_and_plugin_declarations() -> None:
    plugins = project_pom(pom("<artifactId>a</artifactId><pluginRepositories><pluginRepository/></pluginRepositories>"))
    assert not plugins.declares_repositories  # plugin repositories resolve plugins only
    profiled = project_pom(
        pom(
            "<artifactId>a</artifactId><profiles>"
            "<profile><id>r</id><repositories><repository/></repositories></profile>"
            "<profile><id>p</id><pluginRepositories><pluginRepository/></pluginRepositories></profile>"
            "<profile><id>off</id><activation><activeByDefault>false</activeByDefault></activation></profile>"
            "</profiles>"
        )
    )
    assert not profiled.declares_repositories
    assert [(p.id, p.declares_repositories, p.activation) for p in profiled.profiles] == [
        ("r", True, "none"),
        ("p", False, "none"),
        ("off", False, "none"),  # activeByDefault false is no activation at all
    ]


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b'<?xml version="1.0"?><!DOCTYPE p [<!ENTITY x "y">]><project><artifactId>&x;</artifactId></project>', "forbidden_xml"),
        (b'<?xml version="1.0"?><!DOCTYPE p SYSTEM "http://example.invalid/x.dtd"><project/>', "forbidden_xml"),
        ("<project><artifactId>a</artifactId></project>".encode("utf-16"), "unsupported_encoding"),
        (
            pom("<artifactId>caf</artifactId>", declaration='<?xml version="1.0" encoding="ISO-8859-1"?>').replace(
                b"caf<", bytes([99, 97, 102, 0xE9, 60])
            ),
            "unsupported_encoding",
        ),
        (pom("<artifactId>a</artifactId>", declaration='<?xml version="1.0" encoding="Shift_JIS"?>'), "unsupported_encoding"),
        (pom("<artifactId>a</artifactId>" + "<x>" * 70 + "</x>" * 70), "too_deep"),
        (pom("<artifactId>a</artifactId><modules>" + "<module>m</module>" * 4097 + "</modules>"), "too_many_entries"),
        (pom("<artifactId>a</artifactId><properties><p>" + "v" * 4097 + "</p></properties>"), "invalid_text"),
        (b"<project><artifactId>caf\xe9</artifactId></project>", "unsupported_encoding"),
        (b'<project xmlns="urn:other"><artifactId>a</artifactId></project>', "unsupported_namespace"),
        (pom('<x:artifactId xmlns:x="urn:other">a</x:artifactId><artifactId>a</artifactId>'), "unsupported_namespace"),
        (b"<settings/>", "not_a_project"),
        (b"<project>", "malformed_xml"),
        (pom("<artifactId>a</artifactId><artifactId>b</artifactId>"), "duplicate_element"),
        (pom("<groupId>org/evil</groupId><artifactId>a</artifactId>"), "invalid_identity"),
        (pom("<groupId>a b</groupId><artifactId>a</artifactId>"), "invalid_identity"),
        (pom("<groupId>g</groupId>"), "missing_identity"),
        (pom("<artifactId>a</artifactId><dependencies><other/></dependencies>"), "unexpected_structure"),
        (b"<project><modelVersion>3.0.0</modelVersion><artifactId>a</artifactId></project>", "unsupported_model_version"),
        (b" " * (MAX_POM_BYTES + 1), "too_large"),
    ],
    ids=[
        "internal-entity",
        "external-dtd",
        "utf16",
        "latin1-declared-non-ascii",
        "other-encoding",
        "too-deep",
        "too-many-entries",
        "long-text",
        "invalid-utf8",
        "foreign-root-namespace",
        "foreign-child-namespace",
        "not-project",
        "malformed",
        "duplicate-element",
        "path-in-group",
        "space-in-group",
        "missing-artifact",
        "foreign-dependency-child",
        "model-version",
        "too-large",
    ],
)
def test_rejects_outside_the_subset_with_a_stable_reason(data: bytes, reason: str) -> None:
    with pytest.raises(PomRejected) as caught:
        project_pom(data)
    assert caught.value.reason == reason


def test_ascii_bytes_declared_latin1_repeated_properties_spaced_ranges_and_relocation() -> None:
    body = (
        "<artifactId>a</artifactId><properties><p>1</p><p>2</p></properties>"
        "<dependencies><dependency><groupId>x</groupId><artifactId>y</artifactId><version>[2.17.1, 3)</version></dependency></dependencies>"
        "<distributionManagement><relocation><groupId>z</groupId></relocation></distributionManagement>"
    )
    model = project_pom(pom(body, declaration='<?xml version="1.0" encoding="ISO-8859-1"?>'))
    assert model.properties == (("p", "2"),)  # Maven keeps the last declaration
    assert model.dependencies[0].version == "[2.17.1, 3)"
    assert model.relocated


@pytest.mark.parametrize(
    "text",
    [
        "org.springframework.boot:spring-boot-starter-web:3.5.0",
        "a:b:1",
        "org.apache.logging.log4j:log4j-core:2.14.1",
        "g_1-x:a.b_c-d:1.0.0-RC1",
    ],
)
def test_grammar_accepts_ordinary_coordinates(text: str) -> None:
    assert str(parse_coordinate(text)) == text


@pytest.mark.parametrize(
    "text",
    [
        "org..x:a:1",
        ".org:a:1",
        "org.:a:1",
        "-org:a:1",
        "org:-a:1",
        "org:a:../1",
        "org:a:1..2",
        "org:a:${v}",
        "org:a:[1,2)",
        "org:a/b:1",
        "org:a..b:1",
        "org:a:1:jar",
        "org:a",
        "orgé:a:1",
        "org:a:1 ",
        "g" * 121 + ":a:1",
        "g:" + "a" * 65 + ":1",
        "g:a:" + "1" * 49,
        ".".join(["g" * 60, "h" * 59]) + ":" + "a" * 64 + ":" + "1" * 48,
    ],
)
def test_grammar_rejects_everything_outside_the_positive_form(text: str) -> None:
    with pytest.raises(CoordinateRejected):
        parse_coordinate(text)


def test_artifact_check_alone_matches_the_whole_coordinate_check() -> None:
    from context_engine.maven_model import check_artifact

    with pytest.raises(CoordinateRejected):
        check_artifact("a..b")


def test_coordinate_total_bound_is_200_bytes() -> None:
    ok = coordinate("g" * 120, "a" * 29, "1" * 48)  # 120 + 1 + 29 + 1 + 48 = 199
    assert len(str(ok)) == 199
    coordinate("g" * 120, "a" * 30, "1" * 48)  # exactly 200
    with pytest.raises(CoordinateRejected):
        coordinate("g" * 120, "a" * 31, "1" * 48)
