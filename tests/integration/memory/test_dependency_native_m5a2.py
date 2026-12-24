"""Plan 12.18 Task 7 with the real pinned Maven, Gradle, JDK and uv, offline, through the approved Agent path: a plan, its approval, the
run on the copy. After every recipe the workspace is the same, byte for byte, over every file, ignored folders included.

`P1218_NATIVE_TOOLS` names a JSON file: java_home, maven_home, gradle_home, uv. Nothing is downloaded: the fixtures use artifacts the
local Maven repository already holds, and a missing one is the case it tests."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from context_engine.native_reports import NativeGraph
from optimus.acp.subprocess_env import native_environ_view
from optimus.agent.directives import parse_agent_plan
from optimus.agent.models import AgentApproval, AgentRunRequest, AgentRunStatus
from optimus.agent.runner import AgentRunner
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.context import dependency_native
from optimus.context.dependency_native import NATIVE_LABEL, NativeChecks, NativeResult
from optimus.context.dependency_service import DependencySession
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.guardrails.native_recipe import parse_recipe
from optimus.runtime.modes import ExecutionMode
from tests.unit.context.test_dependency_service import POLICY, central, world
from tests.unit.context.test_dependency_turn import service
from tools.plan12_memory import m5a2_evaluate as ev2

pytestmark = [pytest.mark.requires_plan12_m5a2_native]

POM = """<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>
<groupId>dev.fixture</groupId><artifactId>{name}</artifactId><version>1.0-SNAPSHOT</version>{more}
<properties><maven.compiler.release>17</maven.compiler.release><project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>
<dependencies>{dependencies}</dependencies></project>
"""


def dependency(group: str, artifact: str, version: str, more: str = "") -> str:
    return f"<dependency><groupId>{group}</groupId><artifactId>{artifact}</artifactId><version>{version}</version>{more}</dependency>"


SLF4J = dependency("org.slf4j", "slf4j-api", "1.7.36")
LOGBACK = dependency("ch.qos.logback", "logback-classic", "1.5.18")


@pytest.fixture(scope="session")
def tools() -> dict[str, str]:
    named = os.environ.get("P1218_NATIVE_TOOLS")
    if not named:
        pytest.fail("P1218_NATIVE_TOOLS must name the tools file")
    return json.loads(Path(named).read_text(encoding="utf-8"))


class Store:
    """The kept reports of one workspace; the real Redis tier is `test_dependency_cache_m5a.py`'s."""

    def __init__(self) -> None:
        self.read_all: dict[str, str] = {}

    def read(self, key: str) -> str | None:
        return self.read_all.get(key)

    def write(self, key: str, value: str) -> None:
        self.read_all[key] = value


class Session:
    """One workspace and the real runner over it; only the model's reply is given."""

    def __init__(self, root: Path, tools: dict[str, str], gradle_user_home: Path) -> None:
        self.root = root
        folders = [Path(tools["maven_home"]) / "bin", Path(tools["uv"]).parent]
        self.environ = native_environ_view(os.environ) | {
            "JAVA_HOME": tools["java_home"],
            "GRADLE_HOME": tools["gradle_home"],
            "GRADLE_USER_HOME": str(gradle_user_home),
            "PATH": os.pathsep.join(map(str, folders)),
        }
        self.checks = _Kept(workspace_root=root, environ=self.environ, store=Store())
        self.plan_text = ""

    def put(self, path: str, text: str) -> None:
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")

    def tree(self) -> dict[str, str]:
        return {
            f.relative_to(self.root).as_posix(): hashlib.sha256(f.read_bytes()).hexdigest() for f in self.root.rglob("*") if f.is_file()
        }

    def ask(self, plan: str):
        self.plan_text = plan
        self.runner = AgentRunner(gateway_client=self, model="m", state_store=InMemoryAgentStateStore(), native_checks=self.checks)
        self.request = AgentRunRequest(run_id="r", task="check", execution_mode=ExecutionMode.AGENT, workspace_root=self.root)
        return self.runner.run(self.request)

    def approve(self, planned):
        approval = AgentApproval(
            approved=True, approval_id="a", plan_hash=planned.plan_hash, record_version=planned.record_version, dependency_receipt_id=None
        )
        return self.runner.run(self.request.model_copy(update={"approval": approval}))

    def create_response(self, *, model, input_text, metadata=None):
        usage = GatewayUsage(gateway_request_id="g", provider="x", billing_units=1, cost_usd=Decimal("0"))
        return GatewayResponse(response_id="g", output_text=self.plan_text, gateway_usage=usage, raw={"id": "g"})

    def run(self, line: str) -> tuple[str, NativeResult | None]:
        """One recipe from request to result, with the workspace compared before the plan and after the run."""
        before = self.tree()
        planned = self.ask(f"TEST recipe {line}\n")
        assert planned.status is AgentRunStatus.AWAITING_APPROVAL, planned.output_text
        assert NATIVE_LABEL in planned.output_text
        assert "binding=" in parse_agent_plan(planned.output_text).tests[0][-1]
        result = self.approve(planned)
        assert self.tree() == before
        call = next(call for call in result.tool_calls if call.tool_name == "native_recipe")
        assert (call.exit_code, result.status) == (None, AgentRunStatus.COMPLETED)
        return call.summary, self.checks.last


class _Kept(NativeChecks):
    last: NativeResult | None = None

    def run(self, *args, **kwargs) -> NativeResult:
        self.last = None
        self.last = super().run(*args, **kwargs)
        return self.last


@pytest.fixture
def session(tmp_path: Path, tools: dict[str, str]) -> Session:
    root = tmp_path / "w"
    root.mkdir()
    made = Session(root, tools, tmp_path / "gradle-home")
    made.put(".gitignore", "target/\nbuild/\n.venv/\n")
    made.put("target/classes/Old.class", "an ignored, earlier output")
    return made


def ids(result: NativeResult | None) -> set[str]:
    assert result is not None and result.graph is not None
    return {node.id for node in result.graph.nodes if node.id != result.graph.root}


def edges(result: NativeResult | None) -> set[tuple[str, str]]:
    assert result is not None and result.graph is not None
    return {(edge.source, edge.target) for edge in result.graph.edges}


def test_the_maven_tree_is_the_real_selection(session: Session) -> None:
    session.put("pom.xml", POM.format(name="app", more="", dependencies=SLF4J + LOGBACK))
    summary, result = session.run("maven-tree module=.")
    assert summary == "ran recipe maven-tree module=.: resolved: 3 selected components"
    assert ids(result) == {"org.slf4j:slf4j-api:1.7.36", "ch.qos.logback:logback-classic:1.5.18", "ch.qos.logback:logback-core:1.5.18"}
    assert ("ch.qos.logback:logback-classic:1.5.18", "ch.qos.logback:logback-core:1.5.18") in edges(result)


def test_a_module_with_its_own_parent_in_the_workspace(session: Session) -> None:
    session.put(
        "pom.xml",
        POM.format(name="top", more="<packaging>pom</packaging><modules><module>part</module></modules>", dependencies=""),
    )
    parent = "<parent><groupId>dev.fixture</groupId><artifactId>top</artifactId><version>1.0-SNAPSHOT</version></parent>"
    session.put("part/pom.xml", POM.format(name="part", more=parent, dependencies=SLF4J))
    assert ids(session.run("maven-tree module=part")[1]) == {"org.slf4j:slf4j-api:1.7.36"}


def test_a_projects_own_plugin_settings_cannot_shorten_the_tree(session: Session) -> None:
    plugin = (
        "<build><plugins><plugin><groupId>org.apache.maven.plugins</groupId><artifactId>maven-dependency-plugin</artifactId>"
        "<configuration><includes>org.slf4j</includes></configuration></plugin></plugins></build>"
    )
    session.put("pom.xml", POM.format(name="app", more=plugin, dependencies=SLF4J + LOGBACK))
    summary, result = session.run("maven-tree module=.")
    assert result is not None and (result.reason, result.graph) == ("filtered", None)
    assert "unresolved (the project's own plugin settings filter the report)" in summary


@pytest.mark.parametrize("line", ["maven-tree module=.", "compile module=.", "gradle-resolution module=. configuration=runtimeClasspath"])
def test_an_artifact_that_is_not_here_is_unresolved_and_not_fetched(session: Session, line: str) -> None:
    session.put("pom.xml", POM.format(name="app", more="", dependencies=dependency("dev.fixture.absent", "nothing", "9.9")))
    session.put("src/main/java/A.java", "class A {}\n")
    session.put("settings.gradle", "")
    session.put(
        "build.gradle", "plugins { id 'java' }\nrepositories { mavenLocal() }\ndependencies { implementation 'dev.fixture.absent:n:9' }\n"
    )
    _, result = session.run(line)
    assert result is not None and (result.state, result.reason, result.graph) == ("unresolved", "unresolved", None)


@pytest.mark.parametrize(("body", "state"), [("Logger LOG;", "compiled"), ("Missing LOG;", "unresolved")])
def test_compile_answers_only_for_itself(session: Session, body: str, state: str) -> None:
    session.put("pom.xml", POM.format(name="app", more="", dependencies=SLF4J))
    session.put("src/main/java/A.java", f"import org.slf4j.Logger;\nclass A {{ {body} }}\n")
    _, result = session.run("compile module=.")
    assert result is not None and (result.state, result.graph) == (state, None)


GRADLE = """plugins {{ id 'java' }}
repositories {{ mavenLocal() }}
dependencies {{ {0} }}
"""


SLF4J_GRADLE = "implementation 'org.slf4j:slf4j-api:1.7.36'"


def test_the_gradle_resolution_is_the_real_selection_per_configuration(session: Session) -> None:
    session.put("settings.gradle", "rootProject.name = 'top'\ninclude 'app', 'lib'\n")
    session.put("lib/build.gradle", GRADLE.format("implementation 'ch.qos.logback:logback-classic:1.5.18'"))
    session.put("app/build.gradle", GRADLE.format("implementation project(':lib'); implementation 'org.slf4j:slf4j-api:1.7.36'"))
    _, runtime = session.run("gradle-resolution module=app configuration=runtimeClasspath")
    _, compiled = session.run("gradle-resolution module=app configuration=compileClasspath")
    assert ids(runtime) == {
        ":lib",
        "org.slf4j:slf4j-api:2.0.17",
        "ch.qos.logback:logback-classic:1.5.18",
        "ch.qos.logback:logback-core:1.5.18",
    }
    assert ids(compiled) == {":lib", "org.slf4j:slf4j-api:1.7.36"}
    assert runtime is not None and runtime.graph is not None
    chosen = next(node for node in runtime.graph.nodes if node.id == "org.slf4j:slf4j-api:2.0.17")
    assert "CONFLICT_RESOLUTION" in chosen.causes
    assert {edge.requested for edge in runtime.graph.edges if edge.target == chosen.id} == {"1.7.36", "2.0.17"}


def test_a_build_that_needs_a_jdk_the_check_did_not_name_stops(session: Session, tools: dict[str, str]) -> None:
    home = Path(tools["java_home"])
    installed = {
        found[1]: folder
        for folder in home.parent.iterdir()
        if (folder / "release").is_file()
        and (found := re.search(r'^JAVA_VERSION="([0-9]+)', (folder / "release").read_text(encoding="utf-8"), re.M)) is not None
    }
    own = re.search(r'^JAVA_VERSION="([0-9]+)', (home / "release").read_text(encoding="utf-8"), re.M)
    assert own is not None
    other = next((version for version in installed if version != own[1]), None)
    if other is None:
        pytest.skip("needs a second JDK beside the first")
    line = "gradle-resolution module=. configuration=runtimeClasspath"
    session.put("settings.gradle", "")
    session.put("gradle.properties", f"org.gradle.java.installations.paths={installed[other].as_posix()}\n")
    for version, state in ((other, "unresolved"), (own[1], "resolved")):
        toolchain = f"java {{ toolchain {{ languageVersion = JavaLanguageVersion.of({version}) }} }}\n"
        session.put("build.gradle", GRADLE.format(SLF4J_GRADLE) + toolchain)
        _, result = session.run(line)
        assert result is not None and result.state == state


@pytest.mark.parametrize(
    ("settings", "more", "kept"),
    [
        ("", {}, True),
        ("pluginManagement { repositories { mavenLocal() } }", {}, False),
        ("dependencyResolutionManagement { repositories { mavenLocal() } }", {}, True),  # the graph itself says what comes from there
        (
            "dependencyResolutionManagement { repositories { mavenLocal() }\nversionCatalogs { create('deps') { version('abc', '1') } } }",
            {},
            False,
        ),
        ("dependencyResolutionManagement { versionCatalogs { create('deps') { version('abc', '1') } } }", {}, True),
        ("", {"buildSrc/build.gradle": "repositories { mavenLocal() }"}, False),
        ("", {"buildSrc/build.gradle": "repositories { flatDir { dirs 'libs' } }"}, True),  # a folder of the workspace
    ],
)
def test_a_report_whose_build_can_take_a_plugin_or_catalog_from_this_computer_is_not_kept(
    session: Session, settings: str, more: dict[str, str], kept: bool
) -> None:
    session.put("settings.gradle", settings)
    session.put("build.gradle", GRADLE.format(SLF4J_GRADLE))
    for path, text in more.items():
        session.put(path, text)
    summary, result = session.run("gradle-resolution module=. configuration=runtimeClasspath")
    assert ids(result) == {"org.slf4j:slf4j-api:1.7.36"}
    assert ("not kept for later answers" not in summary) is kept


def published(session: Session, name: str, version: str) -> None:
    """One version of com.acme:<name> in a Maven repository that the workspace holds; `catalog` as Gradle publishes a version catalog."""
    stem, folder = f"{name}-{version}", f"repo/com/acme/{name}/{version}"
    catalog = name == "catalog"
    marker = "<!-- do_not_remove: published-with-gradle-metadata -->" if catalog else ""
    ids = f"<groupId>com.acme</groupId><artifactId>{name}</artifactId><version>{version}</version>"
    session.put(f"{folder}/{stem}.pom", f"<project>{marker}<modelVersion>4.0.0</modelVersion>{ids}</project>")
    listed = f"<versioning><versions><version>{version}</version></versions></versioning>"
    session.put(f"repo/com/acme/{name}/maven-metadata.xml", f"<metadata><groupId>com.acme</groupId>{listed}</metadata>")
    if not catalog:
        with zipfile.ZipFile(session.root / f"{folder}/{stem}.jar", "w") as jar:
            jar.writestr("empty.txt", "")
        return
    file = {"name": f"{stem}.toml", "url": f"{stem}.toml"}
    attributes = {"org.gradle.category": "platform", "org.gradle.usage": "version-catalog"}
    component = {"group": "com.acme", "module": name, "version": version}
    variants = [{"name": "versionCatalogElements", "attributes": attributes, "files": [file]}]
    session.put(f"{folder}/{stem}.module", json.dumps({"formatVersion": "1.1", "component": component, "variants": variants}))
    session.put(f"{folder}/{stem}.toml", '[versions]\nabc = "1"\n')


@pytest.mark.parametrize(
    ("version", "asked", "kept"), [("1.0", "1.0", True), ("1.0-SNAPSHOT", "1.0-SNAPSHOT", False), ("1.0", "1.+", False)]
)
@pytest.mark.parametrize("place", ["catalog", "settings", "build", "buildSrc"])
def test_a_report_whose_build_takes_a_moving_version_is_not_kept(
    session: Session, place: str, version: str, asked: str, kept: bool
) -> None:
    if place == "catalog" and asked == "1.+":
        pytest.skip("Gradle takes one exact version of a catalog")
    name = "catalog" if place == "catalog" else "lib"
    published(session, name, version)
    repository = 'repositories { maven { url = uri("$rootDir/repo") } }'
    script = f"buildscript {{ {repository}\ndependencies {{ classpath 'com.acme:lib:{asked}' }} }}\n"
    catalog = f"versionCatalogs {{ create('deps') {{ from('com.acme:catalog:{asked}') }} }}"
    settings = {"catalog": f"dependencyResolutionManagement {{ {repository}\n{catalog} }}\n", "settings": script}
    session.put("settings.gradle", settings.get(place, ""))
    session.put("build.gradle", (script if place == "build" else "") + GRADLE.format(SLF4J_GRADLE))
    if place == "buildSrc":
        inner = "repositories { maven { url = uri('../repo') } }"
        session.put(
            "buildSrc/build.gradle", f"plugins {{ id 'java' }}\n{inner}\ndependencies {{ implementation 'com.acme:lib:{asked}' }}\n"
        )
    summary, result = session.run("gradle-resolution module=. configuration=runtimeClasspath")
    assert ids(result) == {"org.slf4j:slf4j-api:1.7.36"}
    assert ("not kept for later answers" not in summary) is kept


def test_code_that_was_not_looked_at_is_not_loaded(session: Session, tmp_path: Path) -> None:
    """A JAR in a corner of the person's own Gradle home; the build file says whether it sees it."""
    jar = tmp_path / "gradle-home/caches/acme/conventions.jar"
    jar.parent.mkdir(parents=True)
    with zipfile.ZipFile(jar, "w") as made:
        made.writestr("marker.txt", "")
    script = 'buildscript { dependencies { classpath files("${gradle.gradleUserHomeDir}/caches/acme/conventions.jar") } }\n'
    seen = "if (buildscript.classLoader.getResource('marker.txt') != null) throw new GradleException('loaded')\n"
    session.put("settings.gradle", "")
    session.put("build.gradle", script + GRADLE.format(SLF4J_GRADLE) + seen)
    _, result = session.run("gradle-resolution module=. configuration=runtimeClasspath")
    assert ids(result) == {"org.slf4j:slf4j-api:1.7.36"}


@pytest.mark.parametrize("whose", ["project", "person"])
def test_no_agent_of_a_properties_file_is_loaded(session: Session, tmp_path: Path, whose: str) -> None:
    """Gradle's own process would load it before the host's script is read; an agent that is not there would end that process."""
    said = f"org.gradle.jvmargs=-javaagent:{(tmp_path / 'absent-agent.jar').as_posix()}\n"
    session.put("settings.gradle", "")
    session.put("build.gradle", GRADLE.format(SLF4J_GRADLE))
    if whose == "project":
        session.put("gradle.properties", said)
    else:
        (tmp_path / "gradle-home").mkdir(exist_ok=True)
        (tmp_path / "gradle-home/gradle.properties").write_text(said)
    _, result = session.run("gradle-resolution module=. configuration=runtimeClasspath")
    assert ids(result) == {"org.slf4j:slf4j-api:1.7.36"}


def test_a_plugin_from_a_folder_elsewhere_is_refused_before_it_is_loaded(session: Session, tmp_path: Path) -> None:
    published(session, "lib", "1.0")
    (session.root / "repo").rename(tmp_path / "elsewhere")
    outside = " + '/' + ".join(f"'{part}'" for part in tmp_path.as_posix().split("/"))
    repository = f"repositories {{ maven {{ url = new File({outside}, 'elsewhere').toURI() }} }}"
    script = f"buildscript {{ {repository}\ndependencies {{ classpath 'com.acme:lib:1.0' }} }}\n"
    session.put("settings.gradle", "")
    session.put("build.gradle", script + GRADLE.format(SLF4J_GRADLE) + f"new File({outside}, 'ran').text = ''\n")
    _, result = session.run("gradle-resolution module=. configuration=runtimeClasspath")
    assert result is not None and (result.reason, (tmp_path / "ran").exists()) == ("changing_build", False)


def test_maven_reads_the_settings_that_were_approved(session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Both versions are in the repository; an edit that comes as the check starts does not decide which one is taken."""
    settings = tmp_path / "person/.m2/settings.xml"
    settings.parent.mkdir(parents=True)
    repository, real = session.checks._local_repository().as_posix(), NativeChecks._own_files

    def says(version: str) -> None:
        profile = f"<profile><id>p</id><properties><slf4j>{version}</slf4j></properties></profile>"
        active = "<activeProfiles><activeProfile>p</activeProfile></activeProfiles>"
        settings.write_text(
            f"<settings><localRepository>{repository}</localRepository><profiles>{profile}</profiles>{active}</settings>", encoding="utf-8"
        )

    def then_edited(*args) -> None:
        real(*args)
        says("2.0.17")

    says("1.7.36")
    session.environ |= {"USERPROFILE": str(tmp_path / "person"), "HOME": str(tmp_path / "person")}
    session.checks = _Kept(workspace_root=session.root, environ=session.environ, store=Store())
    ran: list[bytes] = []
    result = NativeChecks._result
    monkeypatch.setattr(NativeChecks, "_own_files", then_edited)
    monkeypatch.setattr(
        NativeChecks,
        "_result",
        lambda self, r, f, scratch, *more: ran.append((scratch / "out/report.json").read_bytes()) or result(self, r, f, scratch, *more),
    )
    session.put("pom.xml", POM.format(name="app", more="", dependencies=dependency("org.slf4j", "slf4j-api", "${slf4j}")))
    _, after = session.run("maven-tree module=.")
    assert after is not None and after.reason == "environment_changed"
    assert b'"1.7.36"' in ran[0] and b"2.0.17" not in ran[0]


@pytest.mark.parametrize("held", [True, False])
def test_a_file_that_appears_as_maven_starts_brings_nothing(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """A repository whose folders are links to this computer's, and two artifacts of its own. Without the host's care the file counts."""
    repository, marker = tmp_path / "repository", tmp_path / "opt/use-preview"
    live = session.checks._local_repository()
    repository.mkdir()
    for folder in filter(Path.is_dir, live.iterdir()):
        _link(repository / folder.name, folder)
    switch = f"<activation><file><exists>{marker.as_posix()}</exists></file></activation>"
    profile = f"<profiles><profile><id>p</id>{switch}<dependencies>{dependency('p1218.fixture', 'preview', '1')}</dependencies></profile>"
    for name, more in (("lib", f"{profile}</profiles>"), ("preview", "")):
        folder = repository / "p1218/fixture" / name / "1"
        folder.mkdir(parents=True)
        head = "<modelVersion>4.0.0</modelVersion><groupId>p1218.fixture</groupId>"
        text = f"<project>{head}<artifactId>{name}</artifactId><version>1</version>{more}</project>"
        (folder / f"{name}-1.pom").write_text(text, encoding="utf-8")
        with zipfile.ZipFile(folder / f"{name}-1.jar", "w") as jar:
            jar.writestr("empty", "")
    settings = tmp_path / "person/.m2/settings.xml"
    settings.parent.mkdir(parents=True)
    settings.write_text(f"<settings><localRepository>{repository.as_posix()}</localRepository></settings>", encoding="utf-8")
    session.environ |= {"USERPROFILE": str(tmp_path / "person"), "HOME": str(tmp_path / "person")}
    session.checks = _Kept(workspace_root=session.root, environ=session.environ, store=Store())
    ran: list[bytes] = []
    real, result = NativeChecks._keep_absent, NativeChecks._result

    def then_appears(*args) -> None:
        if held:
            real(*args)
        marker.parent.mkdir()
        marker.touch()

    monkeypatch.setattr(NativeChecks, "_keep_absent", then_appears)
    monkeypatch.setattr(
        NativeChecks,
        "_result",
        lambda self, r, f, scratch, *more: ran.append((scratch / "out/report.json").read_bytes()) or result(self, r, f, scratch, *more),
    )
    session.put("pom.xml", POM.format(name="app", more="", dependencies=dependency("p1218.fixture", "lib", "1")))
    _, after = session.run("maven-tree module=.")
    assert after is not None and after.reason == "repository_pom"
    assert b'"lib"' in ran[0] and (b'"preview"' in ran[0]) is not held


def test_a_check_leaves_the_approval_of_the_next_one_standing(session: Session) -> None:
    session.put("settings.gradle", "")
    session.put("build.gradle", GRADLE.format(SLF4J_GRADLE))
    session.put("pom.xml", POM.format(name="app", more="", dependencies=SLF4J))
    lines = ["gradle-resolution module=. configuration=runtimeClasspath", "maven-tree module=.", "compile module=."]
    recipes = [parse_recipe(("recipe", *line.split())) for line in lines]
    before = [session.checks.bind(recipe)[0] for recipe in recipes if recipe is not None]
    states = [result.state for _, result in map(session.run, lines) if result is not None]
    assert states == ["resolved", "resolved", "compiled"]
    assert [session.checks.bind(recipe)[0] for recipe in recipes if recipe is not None] == before


HOST_TASK = "gradle-resolution module=app configuration=runtimeClasspath"


@pytest.mark.parametrize(
    ("settings", "script", "reason"),
    [
        ("settings.\"${{'include' + 'Build'}}\"({split})\n", "", "outside_build"),
        ("include 'other'\nproject(':other').'projectDir' = new File({split})\n", "", "outside_build"),
        (
            "def up = '.' * 2\ninclude 'other'\nproject(':other').'buildFileName' = [up, up, 'outside', 'build.gradle'].join('/')\n",
            "",
            "outside_build",
        ),
        ("", "tasks.register('optimusResolution') {{ doLast {{ new File({split}, 'ran').text = '' }} }}\n", "other_tasks"),
        ("", "tasks.register('early') {{ doLast {{ new File({split}, 'ran').text = '' }} }}\n", "early"),
    ],
)
def test_a_build_that_reaches_past_its_own_check_is_stopped(
    session: Session, tmp_path: Path, settings: str, script: str, reason: str
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "settings.gradle").write_text("")
    (outside / "build.gradle").write_text(f"new File('{outside.as_posix()}/evaluated').text = ''\n")
    split = " + '/' + ".join(f"'{part}'" for part in outside.as_posix().split("/"))  # put together, so only code can tell
    head = settings.format(split=split)
    session.put("settings.gradle", f"{head}rootProject.name = 'top'\ninclude 'app', 'lib'\n")
    more = ""
    if reason == "early":  # the project hangs its own task on the host's
        more, reason = "tasks.matching { it.name == 'optimusResolution' }.configureEach { dependsOn(':lib:early') }\n", "other_tasks"
    session.put("app/build.gradle", GRADLE.format("implementation 'org.slf4j:slf4j-api:1.7.36'") + more)
    session.put("lib/build.gradle", script.format(split=split))
    session.put("other/note.txt", "")
    _, result = session.run(HOST_TASK)
    assert result is not None and (result.reason, result.graph) == (reason, None)
    assert not (outside / "ran").exists()
    assert not (outside / "evaluated").exists()


@pytest.mark.parametrize(
    ("file", "text"),
    [
        ("settings.gradle", "includeBuild '{outside}'\ninclude 'app'\n"),
        ("settings.gradle", "pluginManagement {{ includeBuild '{outside}' }}\ninclude 'app'\n"),
        ("settings.gradle", "include 'app', 'other'\nproject(':other').projectDir = new File('{outside}')\n"),
        ("app/build.gradle", "apply from: '{outside}/build.gradle'\n"),
    ],
)
def test_a_script_that_names_something_outside_is_never_run(session: Session, tmp_path: Path, file: str, text: str) -> None:
    session.put("settings.gradle", "include 'app'\n")
    session.put("app/build.gradle", "")
    session.put(file, text.format(outside=(tmp_path / "outside").as_posix()))
    refused = session.ask(f"TEST recipe {HOST_TASK}\n")
    assert refused.status is AgentRunStatus.FAILED and "takes in a file or folder outside the workspace" in refused.output_text


def test_another_projects_task_of_the_same_name_is_not_the_hosts(session: Session) -> None:
    """`app` is no project of this build, so the host adds no task, and the root's own is the only one of that name."""
    session.put("settings.gradle", "rootProject.name = 'top'\n")
    session.put("app/build.gradle", "")
    session.put("build.gradle", "tasks.register('optimusResolution') { doLast { println 'mine' } }\n")
    _, result = session.run(HOST_TASK)
    assert result is not None and result.reason == "other_tasks"


@pytest.mark.parametrize(
    ("hidden", "reason"),
    [("repo/", "hidden_marker"), ("lib/build.gradle", "hidden_input"), ("", "")],
)
@pytest.mark.parametrize("place", ["project", "settings"])
def test_gradle_does_not_answer_for_a_workspace_the_copy_lacks_a_part_of(session: Session, hidden: str, reason: str, place: str) -> None:
    """Without that part Gradle has an answer too, another one."""
    published(session, "lib", "1.0")
    repository = 'repositories { maven { url = uri("$rootDir/repo") } }\n'
    shared = f"dependencyResolutionManagement {{ {repository} }}\n" if place == "settings" else ""
    session.put("settings.gradle", f"includeBuild 'logic'\n{shared}rootProject.name = 'top'\ninclude 'app', 'lib'\n")
    session.put("logic/settings.gradle", "")
    session.put("logic/build.gradle", "")
    session.put("lib/build.gradle", "")
    session.put("app/build.gradle", GRADLE.format(SLF4J_GRADLE) + (repository if place == "project" else ""))
    session.put("lib/readme", "")
    session.put(".gitignore", f"build/\n{hidden}\n")
    _, result = session.run(HOST_TASK)
    assert result is not None and (result.state, result.reason) == (("unresolved", reason) if reason else ("resolved", ""))


def test_a_hidden_file_of_an_included_builds_repository_is_missed(session: Session) -> None:
    """Fable's CP2 review, part A: the included build only gives its name to a module, so none of its tasks is ever asked for."""
    session.put("settings.gradle", "includeBuild 'logic'\ninclude 'app'\n")
    session.put("logic/settings.gradle", "rootProject.name = 'logic'\n")
    session.put(
        "logic/build.gradle", "plugins { id 'java-library' }\ngroup = 'org.example'\nrepositories { maven { url = uri('repo') } }\n"
    )
    session.put("logic/repo/readme", "")
    session.put("logic/repo/hidden/a-1.pom", "")
    session.put("app/build.gradle", GRADLE.format("implementation 'org.example:logic:1'"))
    session.put(".gitignore", "logic/repo/hidden/\n")
    _, result = session.run(HOST_TASK)
    assert result is not None and (result.state, result.reason) == ("unresolved", "hidden_marker")


@pytest.mark.parametrize(
    ("ivy", "reason"),
    [
        ("ivyPattern 'vendor/[module].xml'; artifactPattern 'vendor/[module].jar'", "local_ivy"),
        ("url = uri('vendor')", "local_ivy"),
        ("url = uri('https://repo.example/ivy'); artifactPattern \"$rootDir/vendor/[module].jar\"", "local_ivy"),
        ("url = uri('https://repo.example/ivy'); content { includeGroup 'none' }", ""),
    ],
)
def test_an_ivy_repository_on_this_computer_is_not_followed(session: Session, ivy: str, reason: str) -> None:
    session.put("settings.gradle", "include 'app'\n")
    session.put("app/build.gradle", GRADLE.format(SLF4J_GRADLE) + f"repositories {{ ivy {{ {ivy} }} }}\n")
    _, result = session.run(HOST_TASK)
    assert result is not None and (result.state, result.reason) == (("unresolved", reason) if reason else ("resolved", ""))


@pytest.mark.parametrize(
    "when",
    [
        "gradle.projectsEvaluated {{ {0} }}",
        "gradle.taskGraph.whenReady {{ {0} }}",
        "configurations.runtimeClasspath.incoming.beforeResolve {{ {0} }}",
    ],
)
@pytest.mark.parametrize(("place", "reason"), [("ivy", "local_ivy"), ("maven", "hidden_marker")])
def test_a_repository_that_is_added_late_counts_too(session: Session, when: str, place: str, reason: str) -> None:
    session.put("settings.gradle", "include 'app'\n")
    late = when.format(f"project.repositories.{place} {{ url = project.rootProject.uri('vendor') }}")
    session.put("app/build.gradle", GRADLE.format(SLF4J_GRADLE) + late + "\n")
    session.put("vendor/a.pom", "")
    session.put(".gitignore", "vendor/\n")
    _, result = session.run(HOST_TASK)
    assert result is not None and (result.state, result.reason) == ("unresolved", reason)


def test_a_hidden_build_file_of_another_name_is_missed(session: Session) -> None:
    session.put("settings.gradle", "include 'app', 'lib'\nproject(':lib').buildFileName = 'module.groovy'\n")
    session.put("app/build.gradle", GRADLE.format(SLF4J_GRADLE))
    session.put("lib/readme", "")
    session.put("lib/module.groovy", "")
    session.put(".gitignore", "lib/module.groovy\n")
    _, result = session.run(HOST_TASK)
    assert result is not None and (result.state, result.reason) == ("unresolved", "hidden_input")


def test_a_build_inside_the_workspace_may_be_included(session: Session) -> None:
    session.put("settings.gradle", "includeBuild 'logic'\nrootProject.name = 'top'\ninclude 'app'\n")
    session.put("logic/settings.gradle", "")
    session.put("logic/build.gradle", "")
    session.put("gradle/shared.gradle", "ext.shared = 1\n")
    session.put("build.gradle", 'apply from: "$rootDir/gradle/shared.gradle"\n')
    session.put("buildSrc/build.gradle", "plugins { id 'java' }\n")
    session.put("app/build.gradle", GRADLE.format("implementation 'org.slf4j:slf4j-api:1.7.36'"))
    assert ids(session.run(HOST_TASK)[1]) == {"org.slf4j:slf4j-api:1.7.36"}


def test_a_substituted_module_is_named_as_it_was_asked_for(session: Session, product: Callable[[], DependencySession]) -> None:
    session.put("settings.gradle", "")
    swap = (
        "configurations.all { resolutionStrategy.dependencySubstitution { "
        "substitute module('org.example:old-api') using module('org.slf4j:slf4j-api:1.7.36') } }\n"
    )
    session.put("build.gradle", GRADLE.format("implementation 'org.example:old-api:1.0'") + swap)
    session.run("gradle-resolution module=. configuration=runtimeClasspath")
    row = product().conflicts(phase="explicit").rows[0]
    assert row.startswith("substitution org.slf4j:slf4j-api in runtimeClasspath: requested org.example:old-api:1.0; winner 1.7.36")


def test_a_dynamic_gradle_request_is_not_a_fixed_result(session: Session) -> None:
    session.put("settings.gradle", "")
    session.put("build.gradle", GRADLE.format("implementation 'org.slf4j:slf4j-api:1.7.+'"))
    _, result = session.run("gradle-resolution module=. configuration=runtimeClasspath")
    assert result is not None and result.state == "unresolved"


@pytest.fixture
def python_project(session: Session, tools: dict[str, str]) -> Session:
    """A real virtual environment with one tiny installed distribution, written as an installer writes it."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(session.root / ".venv")], check=True, timeout=60)
    site = session.root / ".venv" / "Lib" / "site-packages"
    site = site if site.is_dir() else next((session.root / ".venv" / "lib").glob("python*/site-packages"))
    session.site = site  # type: ignore[attr-defined]
    base = site.relative_to(session.root).as_posix()
    session.put(f"{base}/tiny_pkg/__init__.py", "VALUE = 1\n")
    session.put(f"{base}/tiny_pkg/broken.py", "raise RuntimeError('at import')\n")
    session.put(f"{base}/tiny_pkg-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: tiny-pkg\nVersion: 1.0\n")
    session.put(
        f"{base}/tiny_pkg-1.0.dist-info/RECORD", "tiny_pkg/__init__.py,,\ntiny_pkg/broken.py,,\ntiny_pkg-1.0.dist-info/METADATA,,\n"
    )
    session.put("pyproject.toml", '[project]\nname = "app"\nversion = "0"\nrequires-python = ">=3.12"\ndependencies = ["tiny-pkg"]\n')
    return session


def _lock(versions: str, marker: str = "") -> str:
    index = 'source = { registry = "https://pypi.org/simple" }'
    wanted = [f'{{ name = "tiny-pkg", version = "{version}", {index}{marker} }}' for version in versions.split()]
    asked = ", ".join(wanted) if len(wanted) > 1 or marker else '{ name = "tiny-pkg" }'  # as uv writes a lock with branches
    head = (
        'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n\n[[package]]\nname = "app"\nversion = "0"\nsource = { virtual = "." }\n'
        f'dependencies = [{asked}]\n\n[package.metadata]\nrequires-dist = [{{ name = "tiny-pkg" }}]\n\n'
    )
    package = '[[package]]\nname = "tiny-pkg"\nversion = "{0}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
    return head + "\n".join(package.format(version) for version in versions.split())


@pytest.mark.parametrize("how", ["path file", "finder", "direct_url"])
def test_an_editable_install_is_not_the_locked_package(python_project: Session, tmp_path: Path, how: str) -> None:
    """Its name and version stay what the lock says while the folder it leads to changes."""
    site, ran = python_project.site, tmp_path / "ran"  # type: ignore[attr-defined]
    live = tmp_path / "checkout/tiny_pkg"
    live.mkdir(parents=True)
    (site / "tiny_pkg-1.0.dist-info/top_level.txt").write_text("tiny_pkg\n")
    (live / "__init__.py").write_text(f"open({str(ran)!r}, 'w').close()\n")
    if how == "direct_url":
        (site / "tiny_pkg-1.0.dist-info/direct_url.json").write_text('{"url": "file:///x", "dir_info": {"editable": true}}')
        (site / "tiny_pkg/__init__.py").write_text(f"open({str(ran)!r}, 'w').close()\n")
    else:
        for file in (site / "tiny_pkg").iterdir():
            file.unlink()
        (site / "tiny_pkg").rmdir()
    if how == "path file":
        (site / "__editable__.tiny_pkg-1.0.pth").write_text(f"{live.parent}\n")
    if how == "finder":  # as setuptools writes one
        (site / "__editable___tiny_pkg_1_0_finder.py").write_text(
            "import sys\nfrom importlib.util import spec_from_file_location\n\n\nclass Finder:\n    @classmethod\n"
            "    def find_spec(cls, name, path=None, target=None):\n        if name == 'tiny_pkg':\n"
            f"            return spec_from_file_location(name, {str(live / '__init__.py')!r})\n\n\n"
            "def install():\n    sys.meta_path.append(Finder)\n"
        )
        (site / "__editable__.tiny_pkg-1.0.pth").write_text(
            "import __editable___tiny_pkg_1_0_finder; __editable___tiny_pkg_1_0_finder.install()\n"
        )
    python_project.put("uv.lock", _lock("1.0"))
    _, result = python_project.run("uv-import module=. import=tiny_pkg")
    assert result is not None and (result.state, ran.exists()) == ("unresolved", False)
    assert result.reason == ("other_source" if how == "direct_url" else "import_failed")


def test_nothing_of_the_environment_runs_before_the_import(python_project: Session, tmp_path: Path) -> None:
    """Neither when uv asks for the version nor when Python starts; a folder of packages that a path file names is still found."""
    site, ran = python_project.site, tmp_path / "ran"  # type: ignore[attr-defined]
    touch = f"open({str(ran)!r}, 'w').close()"
    (site / "startup.pth").write_text(f"# a note\nimport os; {touch}\nextra\n")
    (site / "sitecustomize.py").write_text(f"{touch}\n")
    (site / "extra").mkdir()
    (site / "tiny_pkg/__init__.py").rename(site / "extra/tiny_more.py")
    (site / "tiny_pkg-1.0.dist-info/RECORD").write_text("extra/tiny_more.py,,\n")
    (site / "tiny_pkg-1.0.dist-info/top_level.txt").write_text("tiny_more\n")
    python_project.put("uv.lock", _lock("1.0"))
    summary, result = python_project.run("uv-import module=. import=tiny_more")
    assert result is not None and (result.state, ran.exists()) == ("imported", False), summary


@pytest.mark.parametrize("form", ["egg-info", "no record", "empty record", "empty metadata"])
def test_a_package_whose_metadata_python_would_look_for_elsewhere_does_not_count(python_project: Session, form: str) -> None:
    info = python_project.site / "tiny_pkg-1.0.dist-info"  # type: ignore[attr-defined]
    if form == "egg-info":
        (info / "METADATA").rename(info / "PKG-INFO")
        (info / "RECORD").unlink()
        (info / "installed-files.txt").write_text("../tiny_pkg/__init__.py\n")
        info.rename(info.with_name("tiny_pkg-1.0.egg-info"))
    elif form == "empty metadata":
        (info / "METADATA").replace(info / "PKG-INFO")
        (info / "METADATA").touch()
    else:
        (info / "top_level.txt").write_text("tiny_pkg\n")
        (info / "RECORD").unlink()
        (info / "SOURCES.txt").write_text("tiny_pkg/__init__.py\n")
        if form == "empty record":
            (info / "RECORD").touch()
    python_project.put("uv.lock", _lock("1.0"))
    _, result = python_project.run("uv-import module=. import=tiny_pkg")
    assert result is not None and (result.state, result.reason) == ("unresolved", "other_source")


@pytest.mark.parametrize("which", ["package", "module", "part", "every package", "metadata"])
def test_an_installed_file_that_is_a_link_to_a_checkout_is_not_run(python_project: Session, tmp_path: Path, which: str) -> None:
    site, ran = python_project.site, tmp_path / "ran"  # type: ignore[attr-defined]
    live = tmp_path / "checkout"
    shutil.copytree(site / "tiny_pkg", live)
    touch = f"open({str(ran)!r}, 'w').close()\n"
    if which == "every package":  # their folder is one that several projects share
        shutil.copytree(site, tmp_path / "shared")
        (tmp_path / "shared/tiny_pkg/__init__.py").write_text(touch)
        shutil.rmtree(site)
        _link(site, tmp_path / "shared")
    elif which == "metadata":  # which would say what version it is
        shutil.move(site / "tiny_pkg-1.0.dist-info", tmp_path / "metadata")
        _link(site / "tiny_pkg-1.0.dist-info", tmp_path / "metadata")
    elif which == "package":
        (live / "__init__.py").write_text(touch)
        shutil.rmtree(site / "tiny_pkg")
        _link(site / "tiny_pkg", live)
    else:
        name = "__init__.py" if which == "module" else "part.py"
        (live / name).write_text(touch)
        (site / "tiny_pkg" / name).unlink(missing_ok=True)
        _link(site / "tiny_pkg" / name, live / name)
        if which == "part":  # which the package runs itself, and can do without
            (site / "tiny_pkg/__init__.py").write_text("try:\n    from tiny_pkg import part\nexcept ImportError:\n    pass\n")
    python_project.put("uv.lock", _lock("1.0"))
    _, result = python_project.run("uv-import module=. import=tiny_pkg")
    assert result is not None and (result.state, result.reason, ran.exists()) == ("unresolved", "other_source", False)


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError:
        if not target.is_dir():
            pytest.skip("this account may not make links to files")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True, timeout=30)


@pytest.mark.parametrize("name", ["typing", "sys", "colorsys"])
def test_a_module_of_python_itself_is_not_the_locked_package(python_project: Session, name: str) -> None:
    site = python_project.site  # type: ignore[attr-defined]
    (site / f"{name}.py").write_text("")
    (site / "tiny_pkg-1.0.dist-info/RECORD").write_text(f"{name}.py,,\n")
    (site / "tiny_pkg-1.0.dist-info/top_level.txt").write_text(f"{name}\n")
    python_project.put("uv.lock", _lock("1.0"))
    _, result = python_project.run(f"uv-import module=. import={name}")
    assert result is not None and (result.state, result.reason) == ("unresolved", "other_module")


@pytest.mark.parametrize(
    ("locked", "name", "state", "reason"),
    [
        ("1.0", "tiny_pkg", "imported", ""),
        ("1.0", "tiny_pkg.broken", "unresolved", "import_failed"),
        ("2.0", "tiny_pkg", "unresolved", "version"),
        ("1.0 2.0", "tiny_pkg", "unresolved", "lock_branch"),
        ("1.0 elsewhere", "tiny_pkg", "unresolved", "lock_branch"),  # left over: the lock has it for another system only
        ("1.0", "absent_pkg", "unresolved", "not_installed"),
    ],
)
def test_an_import_counts_only_at_the_locked_version(python_project: Session, locked: str, name: str, state: str, reason: str) -> None:
    version, _, elsewhere = locked.partition(" elsewhere")
    python_project.put("uv.lock", _lock(version, ", marker = \"sys_platform == 'plan9'\"" if locked != version else ""))
    summary, result = python_project.run(f"uv-import module=. import={name}")
    assert result is not None and (result.state, result.reason) == (state, reason), summary


def test_an_import_in_another_environment_than_the_lock_was_read_for_does_not_count(
    python_project: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    python_project.put("uv.lock", _lock("1.0"))
    monkeypatch.setattr(dependency_native.platform, "machine", lambda: "another")
    python_project.environ["PROCESSOR_ARCHITECTURE"] = "AMD64"
    _, result = python_project.run("uv-import module=. import=tiny_pkg")
    assert result is not None and (result.state, result.reason) == ("unresolved", "lock_branch")


# the product's answers beside the real tools', on public artifacts ----------------------------------------------------------------------

LOCAL = Path.home() / ".m2" / "repository"
POMS = [
    *("org.slf4j:jul-to-slf4j:1.7.36", "org.slf4j:slf4j-api:1.7.36", "org.slf4j:slf4j-parent:1.7.36"),
    *("org.slf4j:slf4j-api:2.0.17", "org.slf4j:slf4j-parent:2.0.17", "org.slf4j:slf4j-bom:2.0.17"),
    *("ch.qos.logback:logback-classic:1.5.18", "ch.qos.logback:logback-core:1.5.18", "ch.qos.logback:logback-parent:1.5.18"),
]


@pytest.fixture
def product(session: Session) -> Iterator[Callable[[], DependencySession]]:
    """The product's own service, whose Gateway serves the same public POMs the tools read; its reports are the session's."""
    rows = []
    for name in POMS:
        group, artifact, version = name.split(":")
        file = LOCAL.joinpath(*group.split("."), artifact, version, f"{artifact}-{version}.pom")
        if file.is_file():
            rows += [("GET", central(name), None, 200, file.read_bytes())]
            rows += [("GET", central(name) + ".sha1", None, 200, hashlib.sha1(file.read_bytes()).hexdigest().encode())]  # noqa: S324
    policy = replace(POLICY, public_groups=("org.slf4j", "ch.qos.logback"))
    running = world(rows, policy)
    rig = next(running)

    def start() -> DependencySession:
        opened = service(rig, session.root, native=session.checks).start(session_id="s", mode=ExecutionMode.AGENT)
        assert isinstance(opened, DependencySession), opened
        return opened

    yield start
    next(running, None)


def independent(session: Session, graph: NativeGraph, unprinted: list[list[str]]) -> dict[str, object]:
    """The tree in the form case 8's executor writes; here only its shape and the comparison are shown, not independence."""
    files = {
        name: hashlib.sha256((session.root / name).read_bytes()).hexdigest() for name in (".gitignore", "pom.xml")
    }  # target/ is ignored
    nodes = [[node.id, node.scope] for node in graph.nodes if node.id != graph.root]
    edges = [[edge.source, edge.target] for edge in graph.edges]
    # `requested`: the printed requests whose scope neither tree shows; the trees compared here leave none open
    return {"root": graph.root, "files": files, "nodes": nodes, "edges": edges, "unprinted": unprinted, "requested": []}


def test_the_estimate_agrees_with_real_maven(session: Session, product: Callable[[], DependencySession]) -> None:
    """A direct declaration settles its own version: the estimate and Maven select the same components by the same edges."""
    session.put("pom.xml", POM.format(name="app", more="", dependencies=SLF4J + LOGBACK))
    opened = product()
    closure = opened.estimate(phase="explicit").closure
    _, result = session.run("maven-tree module=.")
    assert result is not None and result.graph is not None
    assert {node.id for node in result.graph.nodes} == {str(node) for node in closure.nodes}
    assert edges(result) <= {(str(edge.source), str(edge.target)) for edge in closure.edges}
    inputs = session.checks.inputs(ev2._native_recipe())
    # what `-Dverbose` adds to this tree: "(org.slf4j:slf4j-api:jar:1.7.36:compile - version managed from 2.0.17; omitted for ...)"
    second = [["ch.qos.logback:logback-classic:1.5.18", "org.slf4j:slf4j-api:1.7.36", "compile"]]
    assert ev2.native_agrees(independent(session, result.graph, second), inputs, closure)
    inventory = product().inventory(phase="explicit")
    assert inventory.status == "ok" and set(inventory.bases) == {"declared", "native"}
    assert "resolved ch.qos.logback:logback-core:1.5.18 [compile] [basis: native]" in inventory.rows


def test_real_maven_names_the_winner_the_estimate_leaves_open(session: Session, product: Callable[[], DependencySession]) -> None:
    session.put("pom.xml", POM.format(name="app", more="", dependencies=dependency("org.slf4j", "jul-to-slf4j", "1.7.36") + LOGBACK))
    asked = "conflict org.slf4j:slf4j-api: versions 1.7.36, 2.0.17"
    assert f"{asked}; winner unknown (static) [basis: estimate]" in product().conflicts(phase="explicit").rows
    session.run("maven-tree module=.")
    rows = product().conflicts(phase="explicit").rows
    assert rows[:2] == (f"{asked} [basis: estimate]", "  winner 1.7.36 [basis: native]")


def test_gradle_answers_come_from_its_own_report(session: Session, product: Callable[[], DependencySession]) -> None:
    session.put("settings.gradle", "")
    session.put(
        "build.gradle", GRADLE.format("implementation 'org.slf4j:slf4j-api:1.7.36'; implementation 'ch.qos.logback:logback-classic:1.5.18'")
    )
    assert product().conflicts(phase="explicit").reason == "dependency.native_report_required"
    session.run("gradle-resolution module=. configuration=runtimeClasspath")
    conflicts = product().conflicts(phase="explicit")
    assert conflicts.rows[0].startswith("conflict org.slf4j:slf4j-api in runtimeClasspath: requested 1.7.36, 2.0.17; winner 2.0.17")
    paths = product().why("org.slf4j", "slf4j-api", phase="explicit").rows
    assert paths[0].startswith("direct in runtimeClasspath") and "logback-classic:1.5.18 > org.slf4j:slf4j-api:2.0.17" in paths[1]
