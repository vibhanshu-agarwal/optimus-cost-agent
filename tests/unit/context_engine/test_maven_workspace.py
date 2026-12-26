"""Plan 12.17 Task 3, controls M1 and D1: workspace module selection and the selected module's effective inventory."""

from __future__ import annotations

import pytest

from context_engine.dependency import ClosureSession, FrontierStop, ModelUnavailable
from context_engine.maven_model import Coordinate, PomModel, parse_coordinate, project_pom
from context_engine.maven_workspace import WorkspaceUnavailable, normalize_selector, select_module


def dep(gav: str, *, scope: str = "") -> str:
    group, artifact, *version = gav.split(":")
    out = f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId>"
    out += f"<version>{version[0]}</version>" if version and version[0] else ""
    out += f"<scope>{scope}</scope>" if scope else ""
    return out + "</dependency>"


def pom(
    gav: str,
    *,
    parent: str = "",
    relative: str | None = None,
    packaging: str = "",
    modules: str = "",
    managed: str = "",
    deps: str = "",
    props: str = "",
) -> bytes:
    group, artifact, version = gav.split(":")
    body = '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
    if parent:
        pg, pa, pv = parent.split(":")
        rel = "" if relative is None else f"<relativePath>{relative}</relativePath>"
        body += f"<parent><groupId>{pg}</groupId><artifactId>{pa}</artifactId><version>{pv}</version>{rel}</parent>"
    body += (
        (f"<groupId>{group}</groupId>" if group else "")
        + f"<artifactId>{artifact}</artifactId>"
        + (f"<version>{version}</version>" if version else "")
    )
    body += f"<packaging>{packaging}</packaging>" if packaging else ""
    body += f"<properties>{props}</properties>" if props else ""
    body += f"<modules>{modules}</modules>" if modules else ""
    body += f"<dependencyManagement><dependencies>{managed}</dependencies></dependencyManagement>" if managed else ""
    body += f"<dependencies>{deps}</dependencies>" if deps else ""
    return (body + "</project>").encode()


class Files:
    """A workspace reader over in-memory files; ``refused`` maps a path to the reason the host's file policy gives."""

    def __init__(self, files: dict[str, bytes], refused: dict[str, str] | None = None) -> None:
        self.files, self.refused, self.read = files, refused or {}, []

    def __call__(self, path: str) -> bytes:
        self.read.append(path)
        if path in self.refused:
            raise WorkspaceUnavailable(self.refused[path])
        if path not in self.files:
            raise WorkspaceUnavailable("missing")
        return self.files[path]


def gav(text: str) -> Coordinate:
    return parse_coordinate(text)


def test_an_ordinary_root_is_selected_and_its_outside_parent_is_a_repository_parent() -> None:
    files = Files({"pom.xml": pom("com.acme:app:1", parent="org.springframework.boot:spring-boot-starter-parent:4.1.3")})
    selection = select_module(files)
    assert selection.status == "selected" and selection.module is not None
    assert selection.module.identity == gav("com.acme:app:1") and selection.module.selector == ""
    assert selection.parents == () and set(selection.descriptors) == {gav("com.acme:app:1")}
    assert files.read == ["pom.xml"]  # ../pom.xml is outside the workspace: never read


def aggregator() -> dict[str, bytes]:
    return {
        "pom.xml": pom("com.acme:parent:1", packaging="pom", modules="<module>svc-a</module><module>svc-b</module><module>bom</module>"),
        "svc-a/pom.xml": pom(":svc-a:", parent="com.acme:parent:1", deps=dep("com.acme:svc-b:1")),
        "svc-b/pom.xml": pom(":svc-b:", parent="com.acme:parent:1"),
        "bom/pom.xml": pom(":bom:", parent="com.acme:parent:1", packaging="pom"),
    }


def test_an_aggregator_with_several_modules_needs_an_exact_selector() -> None:
    ambiguous = select_module(Files(aggregator()))
    assert ambiguous.status == "ambiguous" and ambiguous.options == ("svc-a", "svc-b")  # the pom-packaged bom is not eligible
    assert ambiguous.module is None and gav("com.acme:svc-a:1") in ambiguous.descriptors
    chosen = select_module(Files(aggregator()), "svc-a/")
    assert chosen.status == "selected" and chosen.module is not None and chosen.module.identity == gav("com.acme:svc-a:1")
    assert chosen.parents == (gav("com.acme:parent:1"),)  # the default ../pom.xml, identity checked
    assert chosen.reactor == {gav("com.acme:svc-b:1"), gav("com.acme:bom:1")}
    for bad in ("../svc-a", "/svc-a", "svc-a/pom.xml", "SVC-A", "svc-c", "C:\\svc-a"):
        refused = select_module(Files(aggregator()), bad)
        assert refused.status == "unavailable" and refused.reason == "selector_not_admitted" and refused.options == ("svc-a", "svc-b")


def test_a_single_eligible_module_is_selected() -> None:
    files = aggregator()
    files["pom.xml"] = pom("com.acme:parent:1", packaging="pom", modules="<module>svc-b</module><module>bom</module>")
    selection = select_module(Files(files))
    assert selection.status == "selected" and selection.module is not None and selection.module.selector == "svc-b"


def test_unusable_modules_get_attributable_reasons() -> None:
    files = {
        "pom.xml": pom(
            "com.acme:parent:1",
            packaging="pom",
            modules=(
                "<module>ok</module><module>secret</module><module>latin</module><module>../outside</module>"
                "<module>gone</module><module>ci/reactor.xml</module><module>unneeded/../dup/reactor.xml</module>"
            ),
        ),
        "ok/pom.xml": pom(":ok:", parent="com.acme:parent:1"),
        "secret/pom.xml": pom(":secret:", parent="com.acme:parent:1"),
        "latin/pom.xml": b'<?xml version="1.0" encoding="ISO-8859-1"?><project><artifactId>caf\xe9</artifactId></project>',
        "ci/reactor.xml": pom("com.acme:ci:${revision}"),
        "dup/reactor.xml": pom("com.acme:ok:1"),
    }
    reader = Files(files, refused={"secret/pom.xml": "denied"})
    selection = select_module(reader)
    assert selection.status == "selected" and selection.module is not None and selection.module.selector == "ok"
    assert dict(selection.stops) == {
        "secret/pom.xml": "denied",
        "latin/pom.xml": "pom_unsupported_encoding",
        "../outside": "denied_path",
        "gone/pom.xml": "missing",
        "ci/reactor.xml": "unresolved_identity",
        "dup/reactor.xml": "duplicate_identity",
    }
    assert reader.read == ["pom.xml", "ok/pom.xml", "secret/pom.xml", "latin/pom.xml", "gone/pom.xml", "ci/reactor.xml", "dup/reactor.xml"]
    assert selection.options == ("ok",)
    assert selection.reactor_directories == ("", "ci", "dup", "gone", "latin", "ok", "secret")


def test_an_unreadable_root_and_an_aggregator_without_modules() -> None:
    assert select_module(Files({}, refused={"pom.xml": "denied"})).reason == "root_denied"
    assert select_module(Files({})).reason == "root_missing"
    empty = select_module(Files({"pom.xml": pom("com.acme:parent:1", packaging="pom")}))
    assert empty.status == "unavailable" and empty.reason == "no_eligible_module"


def test_local_parent_rules_follow_relative_path_and_identity() -> None:
    files = {
        "pom.xml": pom("com.acme:parent:1", packaging="pom", modules="<module>a</module>"),
        "a/pom.xml": pom(":a:", parent="com.acme:parent:1", relative=""),  # explicitly a repository parent
    }
    assert select_module(Files(files)).parents == ()
    files["a/pom.xml"] = pom(":a:", parent="com.acme:parent:2")  # ../pom.xml is another version: repository parent
    assert select_module(Files(files)).parents == ()
    files["a/pom.xml"] = pom(":a:", parent="com.acme:base:1", relative="../base")
    files["base/pom.xml"] = pom("com.acme:base:1", parent="com.acme:parent:1", packaging="pom")
    chain = select_module(Files(files))
    assert chain.parents == (gav("com.acme:base:1"), gav("com.acme:parent:1"))
    refused = select_module(Files(files, refused={"base/pom.xml": "denied"}))
    assert refused.status == "unavailable" and refused.reason == "parent_denied"  # never silently replaced by Central


@pytest.mark.parametrize(
    ("raw", "normal"),
    [("", ""), (".", ""), ("svc", "svc"), ("svc/", "svc"), ("a/./b", "a/b"), ("..", None), ("a/../../b", None), ("svc\x00", None)],
)
def test_selector_normalization(raw: str, normal: str | None) -> None:
    assert normalize_selector(raw) == normal


class Repo:
    def __init__(self, *poms: bytes) -> None:
        self.models: dict[Coordinate, PomModel] = {}
        for data in poms:
            model = project_pom(data)
            group = model.group or (model.parent.group if model.parent else "")
            version = model.version or (model.parent.version if model.parent else "")
            self.models[parse_coordinate(f"{group}:{model.artifact}:{version}")] = model

    def __call__(self, identity: Coordinate) -> PomModel:
        if identity not in self.models:
            raise ModelUnavailable("not_found")
        return self.models[identity]


def test_inventory_shows_management_omissions_overrides_and_every_scope() -> None:
    repo = Repo(
        pom("org.b:bom:3", packaging="pom", managed=dep("org.x:managed:5") + dep("org.x:pinned:5") + dep("org.x:tested:1", scope="test")),
        pom(
            "com.acme:parent:1",
            packaging="pom",
            props="<java.version>21</java.version>",
            managed=dep("org.b:bom:3").replace("</version>", "</version><type>pom</type><scope>import</scope>"),
        ),
        pom(
            "com.acme:app:1",
            parent="com.acme:parent:1",
            deps=dep("org.x:managed")
            + dep("org.x:pinned:6")
            + dep("org.x:tested")
            + dep("org.y:own:2", scope="provided")
            + dep("org.z:bad:${nope}"),
        ),
    )
    inventory = ClosureSession(repo).inventory(gav("com.acme:app:1"))
    assert not isinstance(inventory, FrontierStop)
    assert inventory.parents == (gav("com.acme:parent:1"),) and inventory.boms == (gav("org.b:bom:3"),)
    assert inventory.properties["java.version"] == "21"
    found = {d.artifact: d for d in inventory.declarations}
    assert found["managed"].version == "5" and found["managed"].omits_managed_version and found["managed"].managed_by == "org.b:bom:3"
    assert found["pinned"].version == "6" and found["pinned"].override and found["pinned"].managed_version == "5"
    assert found["tested"].scope == "test" and found["own"].scope == "provided" and not found["own"].override
    assert found["bad"].stop == "unresolved_interpolation"
    missing = ClosureSession(repo).inventory(gav("com.acme:other:1"))
    assert isinstance(missing, FrontierStop) and missing.reason == "not_found"
