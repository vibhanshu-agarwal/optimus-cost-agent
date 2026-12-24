"""Plan 12.18 Task 7: the native recipes: the closed request form, the binding, the copy and the run, the reports. No build tool runs
here; `tests/integration/memory/test_dependency_native_m5a2.py` runs the real ones."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from context_engine.dependency_evidence import STATIC_LABEL
from context_engine.native_answers import NativeReport, gradle_conflicts, maven_conflicts
from context_engine.native_reports import ReportRefused, compiler_risk, graph_from_json, maven_graph, paths_elsewhere, without_paths
from optimus.agent.directives import AgentDirectiveParseError, bind_edit_base, bind_recipes, parse_agent_plan
from optimus.agent.models import AgentApproval, AgentRunRequest, AgentRunStatus, AgentToolCall
from optimus.agent.runner import AgentRunner, _failure_terminal
from optimus.agent.state_store import InMemoryAgentStateStore
from optimus.context import dependency_native, memory_learning
from optimus.context.dependency_client import DependencyStop
from optimus.context.dependency_native import NativeChecks, NativeUnavailable
from optimus.context.dependency_service import DependencySession
from optimus.gateway.models import GatewayResponse, GatewayUsage
from optimus.guardrails.command_safety import CommandSafetyValidator
from optimus.guardrails.file_policy import reachable_path
from optimus.guardrails.native_recipe import TREE_PLUGIN, Invocation, Recipe, parse_recipe
from optimus.guardrails.validation import ValidationVerdict
from optimus.runtime.modes import ExecutionMode
from optimus.runtime.process_tree import CommandStopped
from optimus.tools import mutation_tools
from tests.unit.context.test_dependency_service import (
    GRADLE_FILES,
    SKEW,
    World,
    central,
    controls,
    dep,
    osv_request,
    pom,
    sha1,
    workspace,
    world,
)
from tests.unit.context.test_dependency_turn import service

_BINDING = "a" * 64


@pytest.mark.parametrize(
    ("line", "command"),
    [
        ("maven-tree module=.", ("recipe", "maven-tree", "module=.")),
        ("compile module=services/billing-api", ("recipe", "compile", "module=services/billing-api")),
        (
            "gradle-resolution module=app configuration=runtimeClasspath",
            ("recipe", "gradle-resolution", "module=app", "configuration=runtimeClasspath"),
        ),
        ("uv-import module=. import=yaml.nodes", ("recipe", "uv-import", "module=.", "import=yaml.nodes")),
        (f"maven-tree module=. binding={_BINDING}", ("recipe", "maven-tree", "module=.", f"binding={_BINDING}")),
    ],
)
def test_a_recipe_is_a_name_and_its_own_selectors(line, command):
    assert parse_agent_plan(f"TEST recipe {line}\n").tests == (command,)


@pytest.mark.parametrize(
    "line",
    [
        "",
        "maven-tree",  # every selector is required
        "maven-tree module=",
        "maven-tree module=. module=.",
        "maven-tree configuration=x module=.",  # another recipe's selector
        "maven-tree module=. -DskipTests",
        "gradle-resolution configuration=runtimeClasspath module=app",  # one order, so one spelling
        "maven-tree --settings=x module=.",
        "maven-install module=.",
        "Maven-Tree module=.",
        "maven-tree module=../x",
        "maven-tree module=a/../b",
        "maven-tree module=a/./b",
        "maven-tree module=a//b",
        "maven-tree module=/abs",
        "maven-tree module=C:/abs",
        "maven-tree module=a\\b",
        "maven-tree module=-Dx",
        "maven-tree module=nul",
        "maven-tree module=a&calc",
        "maven-tree module=a^b",
        "maven-tree module=%PATH%",
        "maven-tree module=a!b",
        'maven-tree module="a"',
        "maven-tree module=$(x)",
        "gradle-resolution module=. configuration=a:b",
        "gradle-resolution module=. configuration=--stop",
        "uv-import module=. import=a;b",
        "uv-import module=. import=os.system(1)",
        "uv-import module=. import=.a",
        "maven-tree module=. binding=short",
        f"maven-tree binding={_BINDING} module=.",
    ],
)
def test_anything_else_is_refused(line):
    with pytest.raises(AgentDirectiveParseError, match="unsafe TEST directive"):
        parse_agent_plan(f"TEST recipe {line}\n")


def test_a_model_may_not_write_a_binding():
    with pytest.raises(AgentDirectiveParseError, match="must not carry"):
        parse_agent_plan(f"TEST recipe maven-tree module=. binding={_BINDING}\n", edit_base="forbidden")


def test_pytest_keeps_its_own_parser():
    assert parse_agent_plan("TEST pytest recipe\n").tests == (("pytest", "recipe"),)


# the host side, over a small fake tool installation: a recorded tool stands in for the process, everything else is the real code


class Fake:
    """A workspace, tool homes with the right shapes, and a tool that answers with a given report."""

    def __init__(self, tmp_path: Path) -> None:
        self.root, self.home, self.tools = tmp_path / "w", tmp_path / "home", tmp_path / "tools"
        for path in ("jdk/bin/java", "jdk/bin/java.exe", "mvn/bin/mvn", "mvn/bin/mvn.cmd", "mvn/bin/m2.conf", "gradle/bin/gradle"):
            self.put(self.tools / path, "x")
        self.put(self.tools / "jdk/release", 'JAVA_VERSION="21.0.11"\n')
        for path in (
            "mvn/boot/plexus-classworlds-2.7.0.jar",
            "mvn/lib/maven-core-3.9.6.jar",
            "gradle/lib/gradle-gradle-cli-main-9.4.1.jar",
        ):
            self.put(self.tools / path, "jar")
        for name in ("mvn/bin/mvn", "jdk/bin/java"):
            (self.tools / name).chmod(0o755)
        self.put(self.root / "pom.xml", POM)
        self.put(self.root / "build.gradle", "plugins { id 'java' }\n")
        self.put(self.root / "settings.gradle", "")
        self.environ = {
            "USERPROFILE": str(self.home),
            "HOME": str(self.home),
            "JAVA_HOME": str(self.tools / "jdk"),
            "GRADLE_HOME": str(self.tools / "gradle"),
            "PATH": str(self.tools / "mvn/bin"),
            "PATHEXT": ".CMD;.EXE",
            "MAVEN_OPTS": "-javaagent:x",
            "JDK_JAVA_OPTIONS": "-javaagent:x",
            "UNLISTED": "stays outside",
        }
        self.checks = NativeChecks(workspace_root=self.root, environ=self.environ)
        self.report: Any = TREE
        self.log = ""
        self.exit = 0
        self.runs: list[tuple[Invocation, dict[str, str], dict[str, bytes]]] = []
        self.during: Any = lambda: None
        self.taken: list[tuple[str, str]] = [("project", "")]

    @staticmethod
    def put(file: Path, text: str) -> None:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8", newline="\n")

    def execute(self, invocation: Invocation, env: Any, output_to: Any) -> subprocess.CompletedProcess[str]:
        work = Path(invocation.scratch, "work")
        copied = {file.relative_to(work).as_posix(): file.read_bytes() for file in work.rglob("*") if file.is_file()}
        self.runs.append((invocation, dict(env), copied))
        output = f"{invocation.scratch}/out/report.json"
        if self.report is not None:
            Path(output).write_text(json.dumps(self.report), encoding="utf-8")
        taken = "".join(json.dumps(one) + "\n" for one in self.taken)
        Path(invocation.scratch, "out/taken").write_text(taken, encoding="utf-8")
        realm = "".join(f"[DEBUG]   Included: {name}\n" for name in dependency_native._pins())
        log = f"[DEBUG] Populating class realm plugin>{TREE_PLUGIN}\n{realm}{MOJO.format(output=output)}{self.log}"
        output_to.write(log.encode())
        output_to.flush()
        self.during()
        return subprocess.CompletedProcess(list(invocation.argv), self.exit, None, None)

    def bound(self, line: str) -> Recipe:
        recipe = parse_recipe(("recipe", *line.split()))
        assert recipe is not None
        return replace(recipe, binding=self.checks.bind(recipe)[0])

    def run(self, recipe: Recipe, **changes: Any) -> Any:
        fields = {"deadline": time.monotonic() + 60, "cancelled": lambda: False} | changes
        return self.checks.run(recipe, self.execute, **fields)


POM = (
    "<project><modelVersion>4.0.0</modelVersion><groupId>g</groupId><artifactId>app</artifactId><version>1-SNAPSHOT</version>{0}</project>"
).format("")
TREE = {
    "groupId": "g",
    "artifactId": "app",
    "version": "1-SNAPSHOT",
    "type": "jar",
    "children": [{"groupId": "org.x", "artifactId": "a", "version": "1.0", "type": "jar", "scope": "compile", "optional": "false"}],
}
MOJO = """[DEBUG]   (f) appendOutput = false
[DEBUG]   (f) excludes = []
[DEBUG]   (f) includes = []
[DEBUG]   (f) outputFile = {output}
[DEBUG]   (f) outputType = json
[DEBUG]   (s) skip = false
[DEBUG]   (f) verbose = false
"""
MAVEN, GRADLE, BUILD = "maven-tree module=.", "gradle-resolution module=. configuration=runtimeClasspath", "compile module=."


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    made = Fake(tmp_path)
    jar = made.home / ".m2/repository/org/p/plug/1/plug-1.jar"
    made.put(jar, "plugin")
    pins = {"org.p:plug:jar:1": hashlib.sha256(b"plugin").hexdigest()}
    monkeypatch.setattr(dependency_native, "_pins", lambda: pins)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))
    (tmp_path / "scratch").mkdir()
    return made


def refused(fake: Fake, line: str) -> str:
    with pytest.raises(NativeUnavailable) as error:
        fake.bound(line)
    return error.value.reason


def test_a_bound_recipe_runs_on_a_copy_that_is_gone_afterwards(fake: Fake, tmp_path: Path) -> None:
    fake.put(fake.root / "data.bin", "\0binary")
    fake.put(fake.root / "empty.txt", "")
    fake.put(fake.root / ".gitignore", "skipped/\n")
    fake.put(fake.root / "skipped/x.txt", "ignored")
    fake.put(fake.root / ".env", "TOKEN=1")
    result = fake.run(fake.bound(MAVEN))
    assert result.text == "resolved: 1 selected components"
    ((invocation, env, copied),) = fake.runs
    assert set(copied) == {"pom.xml", "build.gradle", "settings.gradle", "data.bin", "empty.txt", ".gitignore"}
    assert not Path(invocation.scratch).exists() and list((tmp_path / "scratch").iterdir()) == []
    assert str(fake.root) not in " ".join(invocation.argv)
    assert not {"MAVEN_OPTS", "JDK_JAVA_OPTIONS", "UNLISTED"} & set(env)


@pytest.mark.parametrize("line", [MAVEN, GRADLE, BUILD])
@pytest.mark.parametrize(
    "path",
    ["w/new.txt", "w/pom.xml", "w/build.gradle", "tools/jdk/lib/extra", "home/settings", "home/.m2/settings.xml"],
)
def test_nothing_starts_once_anything_bound_has_changed(fake: Fake, tmp_path: Path, line: str, path: str) -> None:
    recipe = fake.bound(line)
    changed = {"home/settings": "home/.gradle/init.gradle" if line == GRADLE else "home/.m2/settings.xml"}.get(path, path)
    if changed == "w/pom.xml":
        fake.put(tmp_path / changed, POM.replace("</project>", "<name>n</name></project>"))
    else:
        fake.put(tmp_path / changed, "<settings/>")
    with pytest.raises(CommandStopped, match="has changed since") as stopped:
        fake.run(recipe)
    assert (stopped.value.outcome, fake.runs) == ("not_started", [])


def test_a_changed_tool_or_plugin_does_not_start(fake: Fake) -> None:
    maven, gradle = fake.bound(MAVEN), fake.bound(GRADLE)
    fake.put(fake.tools / "gradle/lib/gradle-core.jar", "swapped")
    with pytest.raises(CommandStopped, match="has changed since"):
        fake.run(gradle)
    fake.put(fake.home / ".m2/repository/org/p/plug/1/plug-1.jar", "swapped")
    with pytest.raises(CommandStopped, match="reviewed Maven dependency plugin"):
        fake.run(maven)
    assert fake.runs == []


def test_an_unbound_recipe_never_runs(fake: Fake) -> None:
    with pytest.raises(CommandStopped, match="not bound"):
        fake.run(replace(fake.bound(MAVEN), binding=None))
    assert fake.runs == []


@pytest.mark.parametrize(
    ("path", "text", "line", "reason"),
    [
        ("w/.mvn/jvm.config", "-Xmx1g", MAVEN, "maven_config"),
        ("w/.mvn/extensions.xml", "<extensions/>", BUILD, "maven_config"),
        ("w/.mvn/maven.config", "-Dmaven.repo.local=/x", MAVEN, "maven_config"),
        ("w/.mvn/maven.config", "-s\nother.xml", MAVEN, "maven_config"),
        ("w/gradle.properties", "org.gradle.java.home=/x", GRADLE, "gradle_jdk"),
        ("w/gradle.properties", "org.gradle.java.home C:/x", GRADLE, "gradle_jdk"),  # Java's other separator
        ("w/gradle.properties", "a=b\norg.gradle.java.h\\\n  ome=/x", GRADLE, "gradle_jdk"),
        ("w/gradle.properties", "org.gradle.java\\u002ehome=/x", GRADLE, "gradle_jdk"),
        ("w/gradle.properties", "# note \\\norg.gradle.java.home=/x", GRADLE, "gradle_jdk"),  # a comment ends with its line
        ("w/gradle.properties", "a=b\\\\\norg.gradle.java.home=/x", GRADLE, "gradle_jdk"),  # an escaped backslash joins nothing
        ("home/.gradle/gradle.properties", "org.gradle.java.home\t/x", GRADLE, "gradle_jdk"),
        ("w/settings.gradle", "pluginManagement { includeBuild '../logic' }", GRADLE, "outside_build"),
        ("w/lib/shared.gradle", "apply from: '/shared.gradle'", GRADLE, "outside_build"),
        ("w/buildSrc/build.gradle.kts", 'apply(from = "https://x/y.gradle.kts")', GRADLE, "outside_build"),
        ("home/.gradle/init.gradle", "allprojects { apply from: 'more.gradle' }", GRADLE, "outside_build"),
        ("home/.gradle/init.d/a.gradle.kts", 'apply(from = "more.gradle.kts")', GRADLE, "outside_build"),
        ("tools/gradle/init.d/a.gradle", "apply from: new File(initscript.sourceFile.parentFile, 'b')", GRADLE, "outside_build"),
        ("w/gradle/gradle-daemon-jvm.properties", "toolchainVersion=17", GRADLE, "gradle_jdk"),
        ("w/gradle.properties", "systemProp.maven.repo.local=/x", GRADLE, "local_repository"),
        ("home/.gradle/gradle.properties", "systemProp.user.home=/x", GRADLE, "local_repository"),
        (".mvn/maven.config", "-Pcompany", MAVEN, "maven_above"),
        (".mvn/maven.config", "-Pcompany", BUILD, "maven_above"),
        ("home/.m2/settings.xml", "<settings><maven.compiler.executable>x</maven.compiler.executable></settings>", BUILD, "other_jdk"),
        ("tools/mvn/conf/settings.xml", "<settings><maven.compiler.executable/></settings>", BUILD, "other_jdk"),
        ("home/.gradle/gradle.properties", " org.gradle.java.home = /x", GRADLE, "gradle_jdk"),
        ("home/.m2/settings.xml", "<settings><localRepository>${env.R}</localRepository></settings>", MAVEN, "local_repository"),
        ("home/.m2/settings.xml", "<!DOCTYPE x [<!ENTITY a 'b'>]><settings/>", MAVEN, "local_repository"),
        ("w/gradle/wrapper/gradle-wrapper.properties", "distributionUrl=https\\://x/gradle-8.0-bin.zip", GRADLE, "no_gradle"),
        ("w/gradle/wrapper/gradle-wrapper.properties", "distributionUrl=https\\://x/custom.zip", GRADLE, "no_gradle"),
        ("w/.gitignore", "pom.xml", MAVEN, "module_missing"),
        ("w/.gitignore", "gradle.properties", GRADLE, "hidden_input"),
        ("w/.gitignore", "verification-metadata.xml", GRADLE, "hidden_input"),
        ("tools/mvn/lib/maven-core-3.9.6.jar", None, MAVEN, "no_maven"),
        ("w/settings.gradle", None, GRADLE, "no_settings"),
    ],
)
def test_an_input_the_recipe_has_not_reviewed_refuses(
    fake: Fake, tmp_path: Path, path: str, text: str | None, line: str, reason: str
) -> None:
    if text is None:
        (tmp_path / path).unlink()
    else:
        fake.put(tmp_path / path, text)
    if reason == "no_maven":  # its defaults and extension files are not the reviewed ones
        fake.put(tmp_path / "tools/mvn/lib/maven-core-4.0.0.jar", "jar")
    if reason == "hidden_input":
        fake.put(fake.root / "gradle.properties" if text == "gradle.properties" else fake.root / "gradle" / text, "x=1")
    assert refused(fake, line) == reason


@pytest.mark.parametrize("folder", ["buildSrc", "logic"])
def test_a_hidden_file_of_a_build_that_takes_part_refuses(fake: Fake, folder: str) -> None:
    fake.put(fake.root / folder / ("settings.gradle" if folder == "logic" else "src/A.java"), "")
    assert fake.bound(GRADLE).binding
    fake.put(fake.root / ".gitignore", "verification-metadata.xml")
    fake.put(fake.root / folder / "gradle/verification-metadata.xml", "<x/>")
    assert refused(fake, GRADLE) == "hidden_input"


def test_the_nearest_maven_folder_is_the_one_that_counts(fake: Fake, tmp_path: Path) -> None:
    fake.put(tmp_path / ".mvn/maven.config", "-Pcompany")
    fake.put(fake.root / ".mvn/maven.config", "-Pdev")
    assert fake.bound(MAVEN).binding and fake.bound(BUILD).binding


COMPILER = (
    "<build><plugins><plugin><artifactId>maven-compiler-plugin</artifactId><configuration><executable >/j/javac</executable>"
    "</configuration></plugin></plugins></build>"
)
LIFECYCLE = "<build><plugins><plugin><artifactId>maven-{}-plugin</artifactId><configuration>{}</configuration></plugin></plugins></build>"
TOP = "<groupId>org.y</groupId><artifactId>top</artifactId><version>1</version>"
CHILD = "<parent><groupId>org.y</groupId><artifactId>top</artifactId><version>1</version><relativePath/></parent>"


@pytest.mark.parametrize(
    ("poms", "reason"),
    [
        ({"w/pom.xml": COMPILER}, "other_jdk"),
        ({"w/pom.xml": COMPILER.replace("compiler", "exec")}, ""),  # another plugin's own program
        ({"w/pom.xml": "<!-- Java toolchain documentation -->"}, ""),
        ({"w/pom.xml": "<jdkToolchain/>"}, "other_jdk"),
        ({"w/pom.xml": "<configuration><jdkHome>/j</jdkHome></configuration>"}, "other_jdk"),
        ({"w/pom.xml": "<plugin><artifactId>maven-toolchains-plugin</artifactId></plugin>"}, "other_jdk"),
        ({"w/pom.xml": "<modules><module>sub</module></modules>", "w/sub/pom.xml": COMPILER}, "other_jdk"),
        ({"w/pom.xml": "<modules><module>${where}</module></modules>"}, "pom_unread"),
        ({"w/pom.xml": "<modules><module>sub/other.xml</module></modules>"}, "pom_unread"),
        ({"w/sub/pom.xml": COMPILER}, ""),  # no module of this build
        ({"w/pom.xml": CHILD}, ""),  # its parent is not here; Maven says so
        ({"w/pom.xml": CHILD, "home/.m2/repository/org/y/top/1/top-1.pom": COMPILER}, "other_jdk"),
        ({"w/pom.xml": CHILD, "home/.m2/repository/org/y/top/1/top-1.pom": "<"}, "repository_pom"),
        ({"w/pom.xml": CHILD.replace(">1<", ">../1<")}, "pom_unread"),
        ({"w/pom.xml": CHILD.replace("<relativePath/>", "<relativePath>parent-pom.xml</relativePath>")}, "pom_unread"),
        ({"w/pom.xml": CHILD.replace("<relativePath/>", ""), "pom.xml": ""}, "parent_unread"),  # above the workspace
    ],
)
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
def test_compile_refuses_a_compiler_it_does_not_name(fake: Fake, tmp_path: Path, poms: dict[str, str], reason: str, encoding: str) -> None:
    for path, more in poms.items():
        fake.put(tmp_path / path, "")
        (tmp_path / path).write_bytes(POM.replace("</project>", f"{more}</project>").encode(encoding))
    if reason:
        assert refused(fake, BUILD) == reason
    else:
        assert fake.bound(BUILD).binding


SDK = "<dependencies><dependency><groupId>v</groupId><artifactId>sdk</artifactId><version>1</version><scope>system</scope><systemPath>{}</systemPath></dependency></dependencies>"
ON_A_FILE = "<profiles><profile><id>p</id><activation><file><exists>{}</exists></file></activation></profile></profiles>"
SOURCES = "<build><sourceDirectory>{}</sourceDirectory></build>"


@pytest.mark.parametrize(
    ("more", "tree", "compiled"),
    [
        (SDK.format("/opt/vendor/sdk.jar"), False, False),
        (SDK.format("C:\\vendor\\sdk.jar"), False, False),
        (SDK.format("${env.VENDOR}/sdk.jar"), False, False),
        (SDK.format("${project.basedir}/lib/sdk.jar"), True, True),
        (SDK.format("${sdk}/sdk.jar") + "<properties><sdk>${basedir}/lib</sdk></properties>", True, True),
        (SDK.format("${sdk}/sdk.jar") + "<properties><sdk>/opt</sdk></properties>", False, False),
        (SDK.format("${sdk}/sdk.jar") + "<properties><sdk>${sdk}/x</sdk></properties>", False, False),  # which never ends
        (ON_A_FILE.format("${user.home}/.company"), False, False),
        (ON_A_FILE.format("${java.home}/lib/x"), True, True),
        (ON_A_FILE.format("${java.home}/../x"), False, False),
        ("<build><outputDirectory>${java.home}/local</outputDirectory></build>", True, False),
        ("<build><filters><filter>${java.home}/lib/x</filter></filters></build>", True, True),
        (LIFECYCLE.format("resources", "<outputDirectory>${java.home}/local</outputDirectory>"), True, False),
        (ON_A_FILE.format("src/main/kotlin"), True, True),
        (SOURCES.format("../shared/src"), True, False),
        (SOURCES.format("lib/../src"), True, True),
        (SOURCES.format("${project.build.directory}/made"), True, True),
        ("<build><directory>/tmp/out</directory></build>", True, False),
        ("<build><resources><resource><directory>../r</directory></resource></resources></build>", True, False),
        ("<build><filters><filter>${user.home}/f.properties</filter></filters></build>", True, False),
        (LIFECYCLE.format("compiler", "<arg>-Akey=/opt/x</arg><arg>-Xlint:all</arg>"), True, False),
        (LIFECYCLE.format("compiler", "<release>${java.version}</release><arg>-XepExcludedPaths:.*/gen/.*</arg>"), True, True),
        # what the build's own folders are said to be, and a name that is free text
        ("<build><directory>.</directory><sourceDirectory>${project.build.directory}/../r</sourceDirectory></build>", True, False),
        ("<build><directory>out/a</directory><sourceDirectory>${project.build.outputDirectory}/../r</sourceDirectory></build>", True, True),
        (SOURCES.format("${project.name}/src") + "<name>/opt/x</name>", True, False),
        (SOURCES.format("${project.name}/src"), True, True),  # its artifact's
        (SOURCES.format("lib/${project.version}/src"), True, True),
        # several words, one of which a property holds; a file of further arguments
        (LIFECYCLE.format("compiler", "<arg>${more}</arg>") + "<properties><more>-Xlint -Akey=/opt/x</more></properties>", True, False),
        (LIFECYCLE.format("compiler", "<arg>@/opt/company/javac.args</arg>"), True, False),
        (LIFECYCLE.format("compiler", "<arg>${more}</arg>") + "<properties><more>@javac.args</more></properties>", True, False),
        (LIFECYCLE.format("compiler", "<arg>-processorpath</arg><arg>D:vendor\\p.jar</arg>"), True, False),  # that drive's own folder
        (LIFECYCLE.format("compiler", "<arg>-Akey='/opt/a b'</arg>"), True, False),
        (LIFECYCLE.format("compiler", "<arg>-J-XX:VMOptionsFile=jvm.options</arg>"), True, False),
        (LIFECYCLE.format("compiler", "<arg>-J--add-exports=jdk.compiler/com.sun.tools.javac.api=ALL-UNNAMED</arg>"), True, True),
        (LIFECYCLE.format("resources", "<delimiter>@</delimiter><delimiter>${*}</delimiter><delimiter>@*@</delimiter>"), True, True),
        (LIFECYCLE.format("resources", "<outputDirectory>/srv/x</outputDirectory>"), True, False),
        (LIFECYCLE.format("site", "<outputDirectory>/srv/x</outputDirectory>"), True, True),  # another plugin's own: the card says so
    ],
)
def test_maven_itself_uses_no_path_outside_the_copy(fake: Fake, more: str, tree: bool, compiled: bool) -> None:
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{more}</project>"))
    for line, fine in ((MAVEN, tree), (BUILD, compiled)):
        if fine:
            assert fake.bound(line).binding
        else:
            assert refused(fake, line) == "outside_maven"


@pytest.mark.parametrize("line", ["maven-tree module=apps/web", "compile module=apps/web"])
@pytest.mark.parametrize(("path", "fine"), [("../../shared/x.jar", True), ("../../../shared/x.jar", False)])
@pytest.mark.parametrize("where", ["own", "beside", "released"])
def test_a_path_counts_from_the_module_that_inherits_it(fake: Fake, line: str, path: str, fine: bool, where: str) -> None:
    said = SDK.format(f"${{project.basedir}}/{path}")
    parent = CHILD if where == "released" else CHILD.replace("<relativePath/>", "<relativePath>../../parent/pom.xml</relativePath>")
    above = POM.replace(
        "<groupId>g</groupId><artifactId>app</artifactId><version>1-SNAPSHOT</version>",
        "<groupId>org.y</groupId><artifactId>top</artifactId><version>1</version>",
    )
    fake.put(
        fake.root / "pom.xml", POM.replace("</project>", "<packaging>pom</packaging><modules><module>apps/web</module></modules></project>")
    )
    fake.put(
        fake.root / "apps/web/pom.xml",
        POM.replace("app<", "web<").replace("</project>", f"{parent}{said if where == 'own' else ''}</project>"),
    )
    fake.put(fake.root / "parent/pom.xml", above.replace("</project>", f"{said if where == 'beside' else ''}</project>"))
    if where == "released":
        (fake.root / "parent/pom.xml").unlink()
        fake.put(fake.home / ".m2/repository/org/y/top/1/top-1.pom", above.replace("</project>", f"{said}</project>"))
    if fine:
        assert fake.bound(line).binding
    else:
        assert refused(fake, line) == "outside_maven"


@pytest.mark.parametrize(("value", "reason"), [("21", ""), ("/opt/src", "outside_maven")])
@pytest.mark.parametrize("own", ["", "<properties><company.x>1</company.x></properties>"])
def test_a_property_of_the_settings_counts_in_the_build(fake: Fake, value: str, reason: str, own: str) -> None:
    said = f"<properties><company.x>{value}</company.x></properties>"
    fake.put(fake.home / ".m2/settings.xml", f"<settings><profiles><profile><id>c</id>{said}</profile></profiles></settings>")
    more = LIFECYCLE.format("compiler", "<release>${company.x}</release>") + own
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{more}</project>"))
    if reason:
        assert refused(fake, BUILD) == reason
    else:
        assert fake.bound(BUILD).binding


REPOSITORY = "<repositories><repository><id>r</id><url>https://r.example</url></repository></repositories>"
BROUGHT = "<dependencies><dependency><groupId>v</groupId><artifactId>preview</artifactId><version>1</version></dependency></dependencies>"


@pytest.mark.parametrize("line", [MAVEN, BUILD])
@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize(
    ("more", "marker"),
    [
        (ON_A_FILE.format("${user.home}/.company/preview").replace("</activation>", f"</activation>{BROUGHT}"), "home/.company/preview"),
        (ON_A_FILE.format("${env.JAVA_HOME}/../x").replace("</activation>", f"</activation>{BROUGHT}"), "tools/x"),
        (ON_A_FILE.format("${maven.home}/../x").replace("</activation>", f"</activation>{BROUGHT}"), "tools/x"),
        (ON_A_FILE.format("${user.home}/r").replace("</activation>", f"</activation>{REPOSITORY}"), "home/r"),
        (
            ON_A_FILE.format("${where}/x").replace("</activation>", "</activation><properties><where>${user.home}</where></properties>"),
            "home/x",
        ),
        (SDK.format("${user.home}/sdk.jar"), "home/sdk.jar"),
    ],
)
def test_a_file_that_the_pom_of_a_dependency_looks_for_must_be_absent(
    fake: Fake, tmp_path: Path, line: str, more: str, marker: str, encoding: str
) -> None:
    pom = tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom"
    plain = fake.bound(line).binding
    fake.put(pom, "")
    pom.write_bytes(POM.encode(encoding))
    without = fake.bound(line).binding
    pom.write_bytes(POM.replace("</project>", f"{more}</project>").encode(encoding))
    assert len({plain, without, fake.bound(line).binding}) == 3
    fake.put(tmp_path / marker, "")
    assert refused(fake, line) == "repository_pom"


@pytest.mark.parametrize(
    "more",
    [
        ON_A_FILE.format("${user.home}/there"),  # it changes nothing of what the POM brings
        ON_A_FILE.format("${basedir}/../there").replace("</activation>", f"</activation>{BROUGHT}"),  # such a POM has no folder
        ON_A_FILE.format("${maven.home}/bin/mvn").replace("</activation>", f"</activation>{BROUGHT}"),
        ON_A_FILE.format("src/there").replace("</activation>", f"</activation>{BROUGHT}"),
        ON_A_FILE.format("${env.COMPANY_PREVIEW}/there").replace(
            "</activation>", f"</activation>{BROUGHT}"
        ),  # no such variable is passed on
        ON_A_FILE.format("${java.home}/release").replace("</activation>", f"</activation>{BROUGHT}"),  # looked at in full
    ],
)
def test_a_file_that_cannot_change_a_dependency_does_not_refuse(fake: Fake, tmp_path: Path, more: str) -> None:
    fake.put(tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom", POM.replace("</project>", f"{more}</project>"))
    for folder in (tmp_path, fake.home):
        fake.put(folder / "there", "")
    assert fake.bound(MAVEN).binding


@pytest.mark.parametrize(
    "path", ["${maven.multiModuleProjectDirectory}/../x", "../x", "${nobody.sets}/x", "${user.name}/x", "D:x", "/opt/${java.version}/x"]
)
def test_a_dependency_that_does_not_say_plainly_where_it_looks_refuses(fake: Fake, tmp_path: Path, path: str) -> None:
    more = ON_A_FILE.format(path).replace("</activation>", f"</activation>{BROUGHT}")
    fake.put(tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom", POM.replace("</project>", f"{more}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"


def test_the_run_goes_on_as_if_the_file_were_absent_whatever_appears(fake: Fake, tmp_path: Path) -> None:
    """Its own repository's POM looks into its scratch folder; the person's POM, and a path in the JDK, stay as they are."""
    gone, kept = (tmp_path / "opt/use-preview").as_posix(), "${java.home}/lib/kept"
    files = "".join(f"<file><{kind}>{path}</{kind}></file>" for kind, path in (("exists", gone), ("missing", kept)))
    said = "".join(
        f"<profile><id>p{n}</id><activation>{part}</activation>{BROUGHT}</profile>"
        for n, part in enumerate(files.replace("</file><file>", "</file>|<file>").split("|"))
    )
    head = (
        '<project xmlns="http://maven.apache.org/POM/4.0.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:schemaLocation="a b">'
    )
    text = POM.replace("<project>", head).replace("</project>", f"{SDK.format(gone)}<profiles>{said}</profiles></project>")
    pom = tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom"
    fake.put(pom, text)
    fake.put(_jdk(fake) / "lib/kept", "")
    seen: list[str] = []

    def appear() -> None:
        fake.put(Path(gone), "")
        seen.append(Path(fake.runs[-1][0].scratch, "repo/org/y/lib/1/lib-1.pom").read_text(encoding="utf-8"))

    fake.during = appear
    assert fake.run(fake.bound(MAVEN)).state == "unresolved"  # the person's own build would now differ
    nowhere = f"{fake.runs[-1][0].scratch}/none"
    assert seen == [text.replace(gone, nowhere)] and pom.read_text(encoding="utf-8") == text


def test_a_parents_path_that_only_a_childs_property_leads_out_refuses(fake: Fake, tmp_path: Path) -> None:
    repository = tmp_path / "home/.m2/repository/org/y"
    more = SDK.format("${where}/x.jar") + "<properties><where>${java.home}</where></properties>"
    fake.put(repository / "top/1/top-1.pom", POM.replace("</project>", f"{more}</project>"))
    fake.put(_jdk(fake) / "x.jar", "")
    assert fake.bound(MAVEN).binding
    child = CHILD + "<properties><where>/opt</where></properties>"
    fake.put(repository / "lib/1/lib-1.pom", POM.replace("</project>", f"{child}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"


def test_an_old_pom_with_a_name_of_html_is_read_as_maven_reads_it(fake: Fake, tmp_path: Path) -> None:
    more = "<name>S&oslash;r &amp; co</name>" + SDK.format("${user.home}/&oslash;.jar")
    fake.put(tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom", POM.replace("</project>", f"{more}</project>"))
    assert fake.bound(MAVEN).binding
    fake.put(fake.home / "\u00f8.jar", "")
    assert refused(fake, MAVEN) == "repository_pom"


@pytest.mark.parametrize("path", ["{}", "<![CDATA[{}]]>"])
@pytest.mark.parametrize("name", ["top", "<![CDATA[top]]>", "t&#111;p", "<!-- old --> top"])
def test_a_childs_property_counts_however_its_parent_is_written(fake: Fake, tmp_path: Path, path: str, name: str) -> None:
    repository = tmp_path / "home/.m2/repository/org/y"
    more = SDK.format(path.format("${where}/x.jar")) + "<properties><where>${java.home}</where></properties>"
    fake.put(repository / "top/1/top-1.pom", POM.replace("</project>", f"{more}</project>"))
    fake.put(_jdk(fake) / "x.jar", "")
    assert fake.bound(MAVEN).binding
    named = CHILD.replace("<artifactId>top<", f"<artifactId>{name}<")
    fake.put(repository / "mid/1/mid-1.pom", POM.replace("</project>", f"{named}</project>"))
    assert fake.bound(MAVEN).binding
    child = CHILD.replace("<artifactId>top<", "<artifactId>mid<") + "<properties><where>/opt</where></properties>"
    fake.put(repository / "lib/1/lib-1.pom", POM.replace("</project>", f"{child}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"


def test_a_name_of_html_in_plain_text_is_itself() -> None:
    pom = POM.replace("</project>", SDK.format("<![CDATA[/opt/&oslash;]]>") + "</project>").encode()
    assert paths_elsewhere(pom, lambda *_: None, {}, lambda _: False) == {"/opt/&oslash;"}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "latin-1"])
def test_only_the_path_itself_is_replaced(encoding: str) -> None:
    kept = (
        "<name>S\u00f8r</name><description><![CDATA[Sample &lt; &oslash; markup]]> &oslash; &euro; &amp;</description>"
        "<!-- <systemPath>/opt/x</systemPath> --><build><plugins><plugin><configuration><dependency><systemPath>/opt/x</systemPath>"
        "</dependency></configuration></plugin></plugins></build><properties><systemPath>/opt/x</systemPath></properties>"
    )
    profile = (
        "<profiles><profile><properties><exists>/opt/x</exists></properties><activation><file>\r\n<exists>{}</exists></file>"
        "<property><missing>/opt/x</missing></property></activation></profile></profiles>"
    )
    text = f'<?xml version="1.0" encoding="{encoding}"?>\n' + POM.replace("</project>", f"{kept}{profile}{SDK}</project>")

    def rewritten(path: str) -> bytes:
        return without_paths(text.replace("{}", path).encode(encoding), lambda *_: None, {}, lambda _: False, "/tmp/a & \u00f8/none")

    if encoding == "utf-16":  # HTML's names are not looked for there
        text = text.replace("&oslash; &euro;", "")
    expected = text.replace("{}", "/tmp/a &amp; &#248;/none").encode(encoding)
    assert rewritten("/opt/x") == rewritten("<![CDATA[/opt/x]]>") == rewritten("/opt<!-- a -->/x") == expected
    spaced = text.replace("\n<exists>", "\n<exists \t>")
    assert without_paths(spaced.replace("{}", "/opt/x").encode(encoding), lambda *_: None, {}, lambda _: False, "/n") == spaced.replace(
        "{}", "/n"
    ).encode(encoding)
    unusual = text.replace("{}", "/opt/x").replace("\n<exists>", '\n<exists a="b">').encode(encoding)
    with pytest.raises(ReportRefused, match="outside_maven"):
        without_paths(unusual, lambda *_: None, {}, lambda _: False, "/n")


def test_a_link_to_the_jdk_from_elsewhere_is_not_the_jdk(fake: Fake, tmp_path: Path) -> None:
    """Whoever upgrades the JDK can lead it elsewhere while the check runs."""
    jdk = _jdk(fake)
    _folder_link(tmp_path / "current", jdk)
    pom = tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom"
    fake.put(pom, POM.replace("</project>", f"{SDK.format('${java.home}/bin/none.jar')}</project>"))
    assert fake.bound(MAVEN).binding
    named = (tmp_path / "current/bin/none.jar").as_posix()
    fake.put(pom, POM.replace("</project>", f"{SDK.format(named)}</project>"))
    seen: list[str] = []
    fake.during = lambda: seen.append(Path(fake.runs[-1][0].scratch, "repo/org/y/lib/1/lib-1.pom").read_text(encoding="utf-8"))
    fake.run(fake.bound(MAVEN))
    assert seen and named not in seen[0]
    fake.put(jdk / "bin/none.jar", "")
    assert refused(fake, MAVEN) == "repository_pom"


def test_the_poms_of_a_run_are_bounded(fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("a", "b"):
        pom = POM.replace("</project>", f"{SDK.format('/opt/x')}<!-- {'x' * 3_000} --></project>")
        fake.put(tmp_path / f"home/.m2/repository/org/y/{name}/1/{name}-1.pom", pom)
    bound = fake.bound(MAVEN)
    monkeypatch.setattr(dependency_native, "_MAX_OUTSIDE", 5_000)
    with pytest.raises(CommandStopped) as stopped:
        fake.run(bound)
    assert stopped.value.outcome == "not_started" and not fake.runs


def test_a_folder_that_appears_in_the_jdk_switches_nothing(fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _jdk(fake) / "lib/optional"
    more = ON_A_FILE.format("${java.home}/lib/optional").replace("</activation>", f"</activation>{BROUGHT}")
    fake.put(tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom", POM.replace("</project>", f"{more}</project>"))
    seen: list[str] = []

    def appear() -> None:
        folder.mkdir(parents=True)
        seen.append(Path(fake.runs[-1][0].scratch, "repo/org/y/lib/1/lib-1.pom").read_text(encoding="utf-8"))

    absent = fake.bound(MAVEN)
    fake.during = appear
    assert fake.run(absent).reason == "environment_changed" and "lib/optional" not in seen[0]
    present = fake.bound(MAVEN)
    assert present.binding != absent.binding
    folder.rmdir()
    fake.during, real, absent, runs = None, NativeChecks._own_files, fake.bound(MAVEN), len(fake.runs)
    monkeypatch.setattr(NativeChecks, "_own_files", lambda *args: (real(*args), folder.mkdir())[0])
    with pytest.raises(CommandStopped) as stopped:  # it came after the JDK was looked at, and before the POMs were
        fake.run(absent)
    assert (stopped.value.outcome, len(fake.runs)) == ("not_started", runs)


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (ON_A_FILE.format("/opt/x").encode("cp037"), "repository_pom"),  # Maven reads it
        ("<projec\u0167>".encode("utf-16"), "repository_pom"),
        (b"<project><parent>", "repository_pom"),
        (b"<html><p>The page is missing<br></html>", ""),
        (b"", ""),
    ],
)
def test_a_pom_that_only_maven_can_read_refuses(fake: Fake, tmp_path: Path, data: bytes, reason: str) -> None:
    pom = tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom"
    pom.parent.mkdir(parents=True)
    pom.write_bytes(data)
    if reason:
        assert refused(fake, MAVEN) == reason
    else:
        assert fake.bound(MAVEN).binding


def test_a_pom_with_very_many_paths_or_parents_refuses(fake: Fake, tmp_path: Path) -> None:
    repository = tmp_path / "home/.m2/repository/org/y"
    fake.put(repository / "lib/1/lib-1.pom", POM.replace("</project>", SDK.format("/opt/x") * 1_001 + "</project>"))
    assert refused(fake, MAVEN) == "repository_pom"
    fake.put(repository / "lib/1/lib-1.pom", POM.replace("</project>", f"{SDK.format('/opt/x')}{CHILD}</project>"))
    for place in range(1, 40):
        above = CHILD.replace("<version>1<", f"<version>{place + 1}<")
        fake.put(repository / f"top/{place}/top-{place}.pom", POM.replace("</project>", f"{above}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"
    fake.put(repository / "lib/1/lib-1.pom", POM)
    assert fake.bound(MAVEN).binding
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{CHILD}</project>"))
    assert [refused(fake, line) for line in (MAVEN, BUILD)] == ["pom_unread"] * 2


@pytest.mark.parametrize("line", ["maven-tree module=apps/web", "compile module=apps/web"])
@pytest.mark.parametrize("where", ["own", "beside", "released"])
@pytest.mark.parametrize(
    ("marker", "there", "fine"),
    [
        ("${basedir}/.git", "{}/.git/HEAD", False),
        (".git", "{}/.git/HEAD", False),
        ("${maven.multiModuleProjectDirectory}/.git", ".git/HEAD", False),
        ("${basedir}/made", "{}/made/", False),
        ("${basedir}/made/../src", "{}/src/a", True),
        ("${basedir}", "{}/src/a", True),
        ("${basedir}/none", "{}/src/a", True),
    ],
)
def test_a_marker_the_copy_lacks_refuses(fake: Fake, line: str, where: str, marker: str, there: str, fine: bool) -> None:
    """The person's own build has the profile on."""
    said = ON_A_FILE.format(marker).replace("</activation>", f"</activation>{BROUGHT}")
    parent = CHILD if where == "released" else CHILD.replace("<relativePath/>", "<relativePath>../../parent/pom.xml</relativePath>")
    above = POM.replace(
        "<groupId>g</groupId><artifactId>app</artifactId><version>1-SNAPSHOT</version>",
        "<groupId>org.y</groupId><artifactId>top</artifactId><version>1</version>",
    )
    modules = "<packaging>pom</packaging><modules><module>apps/web</module></modules>"
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{modules}</project>"))
    own = POM.replace("app<", "web<").replace("</project>", f"{parent}{said if where == 'own' else ''}</project>")
    fake.put(fake.root / "apps/web/pom.xml", own)
    if where == "released":
        fake.put(fake.home / ".m2/repository/org/y/top/1/top-1.pom", above.replace("</project>", f"{said}</project>"))
    else:
        fake.put(fake.root / "parent/pom.xml", above.replace("</project>", f"{said if where == 'beside' else ''}</project>"))
    file = there.format("parent" if where == "beside" else "apps/web")
    if file.endswith("/"):
        (fake.root / file).mkdir(parents=True)
    else:
        fake.put(fake.root / file, "")
    if fine:
        assert fake.bound(line).binding
    else:
        assert refused(fake, line) == "hidden_marker"


def test_a_marker_for_plugins_alone_matters_to_compile_only(fake: Fake) -> None:
    fake.put(fake.root / ".git/HEAD", "")
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{ON_A_FILE.format('${basedir}/.git')}</project>"))
    assert fake.bound(MAVEN).binding and refused(fake, BUILD) == "hidden_marker"


SHOWN = "<build><plugins><plugin><artifactId>maven-dependency-plugin</artifactId><configuration><excludes>v:x</excludes></configuration></plugin></plugins></build>"


@pytest.mark.parametrize("more", [SHOWN, "<build><extensions><extension><artifactId>e</artifactId></extension></extensions></build>"])
def test_a_marker_that_changes_what_the_tree_says_matters(fake: Fake, more: str) -> None:
    fake.put(fake.root / ".git/HEAD", "")
    said = ON_A_FILE.format("${basedir}/.git").replace("</activation>", f"</activation>{more}")
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{said}</project>"))
    assert refused(fake, MAVEN) == "hidden_marker"


@pytest.mark.parametrize(("marker", "fine"), [("../repo", False), ("repo", True)])
def test_a_parents_marker_may_not_leave_the_copy_from_its_own_folder(fake: Fake, marker: str, fine: bool) -> None:
    said = ON_A_FILE.format(f"${{basedir}}/{marker}").replace("</activation>", f"</activation>{BROUGHT}")
    above = POM.replace("<groupId>g</groupId><artifactId>app</artifactId><version>1-SNAPSHOT</version>", TOP)
    fake.put(fake.root / "pom.xml", above.replace("</project>", f"<packaging>pom</packaging>{said}</project>"))
    child = CHILD.replace("<relativePath/>", "<relativePath>../../pom.xml</relativePath>")
    fake.put(fake.root / "apps/web/pom.xml", POM.replace("</project>", f"{child}</project>"))
    if fine:
        assert fake.bound("maven-tree module=apps/web").binding
    else:
        assert refused(fake, "maven-tree module=apps/web") == "outside_maven"


@pytest.mark.parametrize("name", ["revision", "sha1", "changelist"])
def test_a_path_with_a_version_from_the_command_line_is_not_settled(fake: Fake, name: str) -> None:
    fake.put(fake.root / ".mvn/maven.config", f"-D{name}=2\n")
    more = SDK.format(f"${{basedir}}/vendor/sdk-${{{name}}}.jar") + f"<properties><{name}>1</{name}></properties>"
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{more}</project>"))
    assert refused(fake, MAVEN) == "outside_maven"


@pytest.mark.parametrize(
    ("more", "hidden", "fine"),
    [
        (SOURCES.format("generated"), "generated/A.java", False),
        ("", "src/main/java/gen/A.java", False),
        ("", "src/main/java/.DS_Store", True),
        (SOURCES.format("empty"), "empty/", True),
        ("", "src/test/java/A.java", True),
        ("", "src/main/resources/local.properties", False),
        ("", "src/main/resources/.DS_Store", True),
        ("", "src/main/resources/desktop.ini", False),
        (LIFECYCLE.format("resources", "<addDefaultExcludes>false</addDefaultExcludes>"), "src/main/resources/.DS_Store", False),
        ("<build><resources><resource><directory>res</directory></resource></resources></build>", "res/a.txt", False),
        ("<build><testResources><testResource><directory>res</directory></testResource></testResources></build>", "res/a.txt", True),
        (LIFECYCLE.format("resources", "<resources><resource><directory>res</directory></resource></resources>"), "res/a.txt", False),
        ("<build><filters><filter>target/own.properties</filter></filters></build>", "target/own.properties", False),
        (LIFECYCLE.format("compiler", "<arg>-processorpath</arg><arg>target/p.jar</arg>"), "target/p.jar", False),
        ("", "target/generated-sources/A.java", True),
        ("<build><filters><filter>own.properties</filter></filters></build>", "own.properties", False),
        (LIFECYCLE.format("compiler", "<arg>-processorpath</arg><arg>lib/p.jar</arg>"), "lib/p.jar", False),
        (LIFECYCLE.format("compiler", "<compileSourceRoot>more</compileSourceRoot>"), "more/A.java", False),
        (LIFECYCLE.format("compiler", "<generatedSourcesDirectory>target/made</generatedSourcesDirectory>"), "target/made/A.java", True),
    ],
)
def test_compile_needs_every_source_in_the_copy(fake: Fake, more: str, hidden: str, fine: bool) -> None:
    fake.put(fake.root / "src/main/java/B.java", "")
    fake.put(fake.root / "more/B.java", "")
    fake.put(fake.root / ".gitignore", f"{hidden}\n")
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{more}</project>"))
    if hidden.endswith("/"):
        (fake.root / hidden).mkdir()
    else:
        fake.put(fake.root / hidden, "")
    assert fake.bound(MAVEN).binding
    if fine:
        assert fake.bound(BUILD).binding
    else:
        assert refused(fake, BUILD) == "hidden_marker"


def test_a_jdks_file_is_none_of_the_workspace(fake: Fake) -> None:
    fake.put(fake.root / ".gitignore", "release\n")
    fake.put(fake.root / "release", "")
    said = ON_A_FILE.format("${java.home}/release").replace("</activation>", f"</activation>{BROUGHT}")
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{said}</project>"))
    assert fake.bound(MAVEN).binding


@pytest.mark.parametrize(
    ("kind", "path", "hidden", "reason"),
    [
        ("repository", "vendor", "vendor/v/sdk/1/sdk-1.pom", "hidden_marker"),
        ("repository", "vendor", "other/sdk-1.pom", ""),
        ("repository", "vendor", "vendor/.DS_Store", ""),
        ("repository", "vendor", "vendor/desktop.ini", ""),
        ("build file", "lib/module.groovy", "lib/module.groovy", "hidden_input"),
        ("build file", "lib/module.groovy", "lib/other.groovy", ""),
        ("project", "lib", "lib/build.gradle", "hidden_input"),
        ("project", "lib", "lib/own.gradle.kts", "hidden_input"),
        ("project", "lib", "lib/gradle.properties", "hidden_input"),
        ("project", "lib", "lib/local.properties", ""),
        ("project", "lib", "other/build.gradle", ""),
        ("project", "", "buildSrc/build.gradle", "hidden_input"),
    ],
)
def test_what_took_part_in_a_gradle_build_must_be_in_the_copy(fake: Fake, kind: str, path: str, hidden: str, reason: str) -> None:
    fake.report = GRAPH
    fake.put(fake.root / ".gitignore", f"/{hidden}\n")
    fake.put(fake.root / hidden, "")
    fake.put(fake.root / "vendor/readme", "")
    fake.taken = [(kind, path)]
    result = fake.run(fake.bound(GRADLE))
    assert (result.state, result.reason) == (("unresolved", reason) if reason else ("resolved", ""))


def test_the_look_at_what_took_part_ends_in_time_and_with_a_link_back_up(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.report, fake.taken = GRAPH, [("repository", "vendor")] * 3
    fake.put(fake.root / "vendor/a/x.pom", "")
    walked, walk = list[object](), os.walk
    monkeypatch.setattr(os, "walk", lambda top, **more: walked.append(top) or walk(top, **more))
    if sys.platform != "win32":
        (fake.root / "vendor/a/up").symlink_to(fake.root / "vendor")
    recipe = fake.bound(GRADLE)
    assert fake.run(recipe).state == "resolved"
    assert walked.count(fake.root / "vendor") == 1
    now = time.monotonic()
    fake.during = lambda: monkeypatch.setattr("time.monotonic", lambda: now + 120)
    assert fake.run(recipe, deadline=now + 60).reason == "late"


@pytest.mark.parametrize("name", ["maven.repo.local", "java.io.tmpdir", "user.dir", "user.home", "java.home"])
def test_a_property_with_a_name_of_the_hosts_settles_nothing(fake: Fake, tmp_path: Path, name: str) -> None:
    more = SDK.format(f"${{{name}}}/com/x.jar") + f"<properties><{name}>/opt/unused</{name}></properties>"
    pom = tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom"
    fake.put(pom, POM.replace("</project>", f"{more}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"
    fake.put(pom, POM)
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{more.replace('/opt/unused', 'lib')}</project>"))
    assert refused(fake, MAVEN) == "outside_maven"


def test_no_more_parents_are_read_than_the_limit() -> None:
    read: list[int] = []

    def released(_group: str, _artifact: str, version: str) -> bytes | None:
        read.append(int(version))
        above = CHILD.replace("<version>1<", f"<version>{int(version) + 1}<")
        return POM.replace("</project>", f"{above}</project>").encode() if int(version) < 200 else None

    app = {"pom.xml": POM.replace("</project>", f"{CHILD}</project>").encode()}
    with pytest.raises(ReportRefused, match="pom_unread"):
        compiler_risk("pom.xml", app, released, lambda _: False, copied=lambda *_: True)
    assert len(read) < 40


def test_a_link_as_java_home_is_followed_once(fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    jdk = _jdk(fake)
    _folder_link(tmp_path / "latest", jdk)
    monkeypatch.setattr(fake.checks, "_environ", {**fake.checks._environ, "JAVA_HOME": str(tmp_path / "latest")})
    assert _jdk(fake) == jdk.resolve()


def test_java_8_names_the_folder_inside_the_jdk(fake: Fake, tmp_path: Path) -> None:
    more = ON_A_FILE.format("${java.home}/lib/rt.jar").replace("</activation>", f"</activation>{BROUGHT}")
    text = POM.replace("</project>", f"{SDK.format('${java.home}/../lib/tools.jar')}{more}</project>")
    fake.put(tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom", text)
    fake.put(_jdk(fake) / "jre/lib/rt.jar", "")
    fake.put(_jdk(fake) / "lib/tools.jar", "")
    seen: list[str] = []
    fake.during = lambda: seen.append(Path(fake.runs[-1][0].scratch, "repo/org/y/lib/1/lib-1.pom").read_text(encoding="utf-8"))
    fake.run(fake.bound(MAVEN))
    assert seen == [text]


@pytest.mark.parametrize("by", ["${user.home}", "${env.USERPROFILE}" if sys.platform == "win32" else "${env.HOME}"])
def test_a_jdk_in_the_persons_home_is_not_in_the_runs(fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by: str) -> None:
    """Maven gets an empty home, so a file of that JDK is there by its full name only."""
    jdk = fake.home / ".jdks/21"
    for file in ("release", f"bin/{'java.exe' if sys.platform == 'win32' else 'java'}"):
        fake.put(jdk / file, (_jdk(fake) / file).read_text(encoding="utf-8"))
    monkeypatch.setattr(fake.checks, "_environ", {**fake.checks._environ, "JAVA_HOME": str(jdk)})
    pom = tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom"
    fake.put(pom, POM.replace("</project>", f"{SDK.format(f'{(jdk / "release").as_posix()}')}</project>"))
    assert fake.bound(MAVEN).binding
    fake.put(pom, POM.replace("</project>", f"{SDK.format(f'{jdk.as_posix()}/./release')}</project>"))
    assert fake.bound(MAVEN).binding
    fake.put(pom, POM.replace("</project>", f"{SDK.format(f'{by}/.jdks/21/release')}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"


def _jdk(fake: Fake) -> Path:
    return Path(fake.checks.current(cast(Any, parse_recipe(("recipe", *MAVEN.split())))).tool.program).parent.parent


def _folder_link(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True, timeout=30)
    else:
        link.symlink_to(target)


def test_a_linked_folder_of_the_repository_is_looked_at_as_it_is_copied(fake: Fake, tmp_path: Path) -> None:
    more = ON_A_FILE.format("/opt/x").replace("</activation>", f"</activation>{BROUGHT}")
    fake.put(tmp_path / "shared/lib/1/lib-1.pom", POM.replace("</project>", f"{more}</project>"))
    _folder_link(tmp_path / "home/.m2/repository/com/vendor", tmp_path / "shared")
    seen: list[str] = []
    fake.during = lambda: seen.append(Path(fake.runs[-1][0].scratch, "repo/com/vendor/lib/1/lib-1.pom").read_text(encoding="utf-8"))
    fake.run(fake.bound(MAVEN))
    assert seen and "/opt/x" not in seen[0]
    fake.put(tmp_path / "shared/lib/1/lib-1.pom", POM.replace("</project>", f"{more.replace('/opt/x', '${user.name}/x')}</project>"))
    assert refused(fake, MAVEN) == "repository_pom"


def test_maven_runs_with_an_empty_home(fake: Fake) -> None:
    fake.put(fake.home / "mine", "")
    seen: list[tuple[bool, bool]] = []

    def look() -> None:
        invocation, env, _ = fake.runs[-1]
        home = Path(next(part for part in invocation.argv if part.startswith("-Duser.home=")).partition("=")[2])
        named = env["USERPROFILE" if sys.platform == "win32" else "HOME"]
        seen.append((Path(named) == home, home.is_dir() and not list(home.iterdir())))

    fake.during = look
    fake.run(fake.bound(MAVEN))
    assert seen == [(True, True)]


def test_a_marker_that_appears_during_the_run_withholds_the_result(fake: Fake, tmp_path: Path) -> None:
    more = ON_A_FILE.format("${user.home}/late").replace("</activation>", f"</activation>{BROUGHT}")
    fake.put(tmp_path / "home/.m2/repository/org/y/lib/1/lib-1.pom", POM.replace("</project>", f"{more}</project>"))
    fake.during = lambda: fake.put(fake.home / "late", "")
    assert fake.run(fake.bound(MAVEN)).state == "unresolved"


def test_a_profile_of_the_settings_that_a_file_switches_on_refuses(fake: Fake) -> None:
    fake.put(fake.home / ".m2/settings.xml", f"<settings>{ON_A_FILE.format('src')}</settings>")
    assert (refused(fake, MAVEN), refused(fake, BUILD)) == ("outside_maven", "outside_maven")


PLUGIN = "com/acme/build-rules/1.0-SNAPSHOT/build-rules-1.0-SNAPSHOT.jar"


@pytest.mark.parametrize(
    ("line", "path"),
    [
        *((line, f".m2/repository/{PLUGIN}") for line in (MAVEN, BUILD, GRADLE)),
        (GRADLE, ".gradle/caches/modules-2/files-2.1/com.acme/build-rules/1.0-SNAPSHOT/0a1b/build-rules-1.0-SNAPSHOT.jar"),
        (GRADLE, ".gradle/caches/modules-2/metadata-2.107/module-versions.bin"),  # which version `1.+` is
    ],
)
def test_nothing_starts_once_a_cached_artifact_has_changed(fake: Fake, line: str, path: str) -> None:
    fake.put(fake.home / path, "one")
    recipe = fake.bound(line)
    fake.put(fake.home / path, "another")  # as another build does that fetches or installs it again
    with pytest.raises(CommandStopped, match="has changed since"):
        fake.run(recipe)
    recipe = fake.bound(line)
    fake.put((fake.home / path).with_name("resolver-status.properties"), "what the tool notes for itself")
    fake.report = None
    fake.run(recipe)
    assert len(fake.runs) == 1


def test_a_file_still_being_written_is_not_read_in_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    file = tmp_path / "a.pom"
    file.write_bytes(b"four")
    assert dependency_native._contents(file) == b"four"
    mode = file.stat().st_mode
    monkeypatch.setattr(os, "fstat", lambda _: SimpleNamespace(st_mode=mode, st_size=2))  # what it was a moment before
    with pytest.raises(OSError, match="still being written"):
        dependency_native._contents(file)


@pytest.mark.parametrize(
    ("line", "path", "fetched"),
    [
        (BUILD, ".m2/repository/com/acme/rules/1.0-SNAPSHOT/rules-1.0-SNAPSHOT.jar", True),
        (BUILD, ".m2/repository/com/acme/rules/1.0/rules-1.0.jar", False),
        (BUILD, ".m2/repository/com/acme/rules/maven-metadata-company.xml", False),  # which version `[1,2)` is
        (BUILD, ".m2/repository/com/acme/maven/metadata/maven-metadata-company.xml", False),
        (GRADLE, ".gradle/caches/modules-2/metadata-2.107/module-versions.bin", False),
    ],
)
def test_what_can_change_in_a_cache_is_compared_by_content(fake: Fake, line: str, path: str, fetched: bool) -> None:
    file = fake.home / path
    fake.put(file, "one")
    if fetched:  # and not installed here
        fake.put(file.with_name("_remote.repositories"), f"{file.name}>company=\n")
    facts, before = file.stat(), fake.bound(line).binding
    fake.put(file, "two")
    os.utime(file, ns=(facts.st_atime_ns, facts.st_mtime_ns))  # as a restore that keeps times leaves it
    assert fake.bound(line).binding != before


def test_what_a_cached_file_is_available_to_counts_and_not_when_it_was_noted(fake: Fake) -> None:
    folder = fake.home / ".m2/repository/com/acme/rules/1.0"
    fake.put(folder / "rules-1.0.jar", "one")
    seen = []
    for noted in (
        "#Mon\nrules-1.0.jar>central=\n",
        "#Tue\nrules-1.0.jar>central=\n",
        "#Tue\nrules-1.0.jar>central=\nrules-1.0.jar>mirror=\n",
    ):
        fake.put(folder / "_remote.repositories", noted)
        seen.append(fake.bound(BUILD).binding)
    assert seen[0] == seen[1] != seen[2]


def in_the_runs_own(fake: Fake, folder: str) -> dict[str, str]:
    own = Path(fake.runs[-1][0].scratch, folder)
    return {file.relative_to(own).as_posix(): file.read_text() for file in own.rglob("*") if file.is_file()}


CACHED = {  # what is there, and whether the tool gets a copy of it
    "com/acme/rel/1.0/rel-1.0.jar": False,
    "com/acme/rel/1.0/_remote.repositories": True,
    "com/acme/rules/1.0-SNAPSHOT/rules-1.0-SNAPSHOT.jar": True,
    "com/acme/rules/maven-metadata-company.xml": True,
    "org/p/plug/1/plug-1.jar": True,  # the fixture's own, with no word on where it is from
}


@pytest.mark.parametrize("line", [MAVEN, BUILD, GRADLE])
def test_a_tool_finds_what_was_approved_and_nothing_that_came_later(fake: Fake, line: str) -> None:
    live = fake.home / ".m2/repository"
    for path in CACHED:
        if not path.startswith("org/p"):
            fake.put(live / path, "rel-1.0.jar>central=\n" if path.endswith("repositories") else "approved")
    fake.put(live / "com/acme/rel/1.0/rel-1.0.jar.sha1", "what the tool notes for itself")
    approved = {path: (live / path).read_text() for path in CACHED}
    fake.report = GRAPH if line == GRADLE else TREE
    held: list[Any] = []

    def during() -> None:  # another build installs
        fake.put(live / PLUGIN, "replaced")
        fake.put(live / "com/acme/late/1.0-SNAPSHOT/late-1.0-SNAPSHOT.jar", "not there when it was approved")
        own = Path(fake.runs[-1][0].scratch, "repo")
        held.extend((in_the_runs_own(fake, "repo"), {path: not (own / path).samefile(live / path) for path in CACHED}))

    fake.during = during
    assert fake.run(fake.bound(line)).state == ("compiled" if line == BUILD else "resolved")
    assert held == [approved, CACHED]
    argv = fake.runs[-1][0].argv
    assert [part for part in argv if "maven.repo.local" in part] == [f"-Dmaven.repo.local={fake.runs[-1][0].scratch}/repo"]
    assert (live / "com/acme/rel/1.0/rel-1.0.jar").read_text() == "approved"  # its link is gone, and it is not


def test_gradle_gets_a_home_of_its_own(fake: Fake) -> None:
    user, jar = fake.home / ".gradle", "caches/modules-2/files-2.1/com.acme/rules/1.0/0a1b/rules-1.0.jar"
    approved = {
        jar: "released",
        "caches/modules-2/metadata-2.107/module-metadata.bin": "1.+ is 1.0",
        "gradle.properties": "a=b\n",
        "init.gradle": "// mine",
        "init.d/company.gradle": "// ours",
    }
    others = ("caches/modules-2/modules-2.lock", "caches/acme/conventions.jar", "caches/9.4.1/generated.jar", "daemon/9.4.1/registry.bin")
    for path in (*approved, *others):
        fake.put(user / path, approved.get(path, "never looked at"))
    fake.report, held = GRAPH, []

    def during() -> None:
        home = Path(fake.runs[-1][0].scratch, "home")
        held.extend((in_the_runs_own(fake, "home"), (home / jar).samefile(user / jar), Path(fake.runs[-1][1]["GRADLE_USER_HOME"]) == home))
        fake.put(home / "caches/modules-2/metadata-2.107/module-metadata.bin", "what Gradle notes")

    fake.during = during
    recipe = fake.bound(GRADLE)
    assert fake.run(recipe).state == "resolved"
    assert held == [approved, True, True]
    assert fake.bound(GRADLE).binding == recipe.binding  # so another check that waits for approval still stands


@pytest.mark.parametrize("said", ["<settings><offline>true</offline></settings>", None])
def test_maven_gets_the_settings_that_were_approved(fake: Fake, said: str | None) -> None:
    live, held = fake.home / ".m2/settings.xml", []
    if said is not None:
        fake.put(live, said)

    def during() -> None:
        fake.put(live, "<settings><offline>false</offline></settings>")
        argv = fake.runs[-1][0].argv
        held.extend(Path(argv[argv.index(option) + 1]).read_text() for option in ("--settings", "--toolchains"))
        held.append(Path(next(part for part in argv if part.startswith("-Dsettings.security=")).partition("=")[2]).exists())

    fake.during = during
    assert fake.run(fake.bound(MAVEN)).reason == "environment_changed"
    assert held == [said or "<settings/>", "<toolchains/>", False]


@pytest.mark.parametrize(
    ("line", "file", "now", "ends"),
    [
        (GRADLE, ".gradle/init.d/company.gradle", "// another", "changed"),
        (GRADLE, ".gradle/init.d/company.gradle", None, "could not be made"),
        (GRADLE, ".gradle/init.d/new.gradle", "// new", ""),
        (MAVEN, ".m2/settings.xml", "<settings><offline>true</offline></settings>", "changed"),
        (MAVEN, ".m2/settings.xml", None, "could not be made"),
        (MAVEN, ".m2/toolchains.xml", "<toolchains><toolchain/></toolchains>", ""),
    ],
)
def test_a_file_of_the_person_that_changes_as_it_is_copied_is_not_used(
    fake: Fake, monkeypatch: pytest.MonkeyPatch, line: str, file: str, now: str | None, ends: str
) -> None:
    fake.put(fake.home / ".gradle/init.d/company.gradle", "// ours")
    fake.put(fake.home / ".m2/settings.xml", "<settings/>")
    fake.report = GRAPH if line == GRADLE else TREE
    recipe, real, held = fake.bound(line), NativeChecks._own_files, []

    def late(*args: Any) -> None:
        if now is None:
            (fake.home / file).unlink()
        else:
            fake.put(fake.home / file, now)
        real(*args)

    monkeypatch.setattr(NativeChecks, "_own_files", late)
    fake.during = lambda: held.append(now in {**in_the_runs_own(fake, "home"), **in_the_runs_own(fake, "host")}.values())
    if ends:
        with pytest.raises(CommandStopped, match=ends):
            fake.run(recipe)
        assert not fake.runs
    else:  # it was not there when this was approved, so the tool does not see it
        assert (fake.run(recipe).reason, held) == ("environment_changed", [False])


def test_a_copy_from_another_drive_can_be_given_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "live/files-2.1"
    folder.mkdir(parents=True)
    (folder / "large.jar").write_bytes(bytes(3 << 20))
    copying: list[int] = []

    def link(*_: object) -> None:
        copying.append(1)
        raise OSError("another drive")

    def check() -> None:
        if copying:
            raise CommandStopped("cancelled", "cancelled")

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(CommandStopped):
        dependency_native._listing(tmp_path / "live", check, dependency_native._is_record, tmp_path / "own")
    assert (tmp_path / "own/files-2.1/large.jar").stat().st_size == 0


@pytest.mark.parametrize("why", ["read only", "another drive", "replaced"])
def test_a_release_that_cannot_be_linked_is_copied_and_one_replaced_meanwhile_refuses(
    fake: Fake, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    jar = fake.home / ".m2/repository/com/acme/rel/1.0/rel-1.0.jar"
    fake.put(jar.with_name("_remote.repositories"), "rel-1.0.jar>central=\n")
    fake.put(jar, "released")
    recipe, held = fake.bound(MAVEN), []

    def link(_file: str, _target: str) -> None:
        if why == "replaced":
            fake.put(jar, "another build's")
        raise OSError("another drive")

    if why == "read only":
        jar.chmod(0o444)
    else:
        monkeypatch.setattr(os, "link", link)
    fake.during = lambda: held.append(in_the_runs_own(fake, "repo")["com/acme/rel/1.0/rel-1.0.jar"])
    try:
        if why == "replaced":
            with pytest.raises(CommandStopped, match="could not be made"):
                fake.run(recipe)
        else:
            assert (fake.run(recipe).state, held) == ("resolved", ["released"])
    finally:
        jar.chmod(0o644)


def test_a_file_past_the_length_limit_of_windows_is_copied_and_removed(fake: Fake, tmp_path: Path) -> None:
    deep = "caches/modules-2/files-2.1/" + "/".join(["g" * 60] * 3) + "/a-1.0.jar"  # too long below the run's folder alone
    live = reachable_path(fake.home / ".gradle" / deep, room=0)
    os.makedirs(os.path.dirname(live))
    with open(live, "w") as file:
        file.write("deep")
    fake.report, held = GRAPH, []
    fake.during = lambda: held.append(os.path.isfile(reachable_path(Path(fake.runs[-1][0].scratch, "home", deep), room=0)))
    assert (fake.run(fake.bound(GRADLE)).state, held, list((tmp_path / "scratch").iterdir())) == ("resolved", [True], [])


def test_a_large_cached_file_can_be_given_up_while_it_is_read(tmp_path: Path) -> None:
    (tmp_path / "large.jar").write_bytes(bytes(3 << 20))
    looks: list[int] = []

    def check() -> None:
        looks.append(1)
        if len(looks) == 3:
            raise CommandStopped("cancelled", "cancelled")

    with pytest.raises(CommandStopped):
        dependency_native._listing(tmp_path, check, lambda *_: True)


def test_a_fetched_release_is_not_read_through(tmp_path: Path) -> None:
    folder = tmp_path / "rules" / "1.0"
    folder.mkdir(parents=True)
    (folder / "_remote.repositories").write_text("rules-1.0.jar>central=\n")
    (folder / "rules-1.0.jar").write_bytes(b"")
    assert not dependency_native._changeable(folder, [str(folder / "rules-1.0.jar")], lambda: None)


def test_a_fetched_parent_of_compile_is_compared_by_content(fake: Fake) -> None:
    fake.put(fake.root / "pom.xml", POM.replace("</project>", f"{CHILD}</project>"))
    parent = fake.home / ".m2/repository/org/y/top/1/top-1.pom"
    fake.put(parent.with_name("_remote.repositories"), "top-1.pom>central=\n")
    fake.put(parent, POM.replace("</project>", "<name>a</name></project>"))
    facts, before = parent.stat(), fake.bound(BUILD).binding
    fake.put(parent, POM.replace("</project>", "<name>b</name></project>"))
    os.utime(parent, ns=(facts.st_atime_ns, facts.st_mtime_ns))
    assert fake.bound(BUILD).binding != before


def test_caches_too_large_to_list_refuse(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dependency_native, "_MAX_CACHED", 1)
    assert refused(fake, MAVEN) == "tool_unreadable"


def test_a_kept_report_outlives_an_unrelated_install(kept: Fake) -> None:
    recipe = kept.bound(MAVEN)
    kept.run(recipe)
    stored(kept, "org.unrelated:thing:1-SNAPSHOT", origin="")
    assert kept.checks.report(recipe, lambda: None) is not None


def test_gradle_is_told_of_no_other_jdk(fake: Fake) -> None:
    fake.report = None
    fake.run(fake.bound(GRADLE))
    for kind in "DP":
        assert f"-{kind}org.gradle.java.installations.auto-detect=false" in fake.runs[0][0].argv


def test_an_update_of_the_system_changes_the_binding(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    before = fake.bound(MAVEN).binding
    monkeypatch.setattr(platform, "release", lambda: "another")
    assert fake.bound(MAVEN).binding != before


@pytest.mark.parametrize("line", [MAVEN, GRADLE])
def test_a_repository_that_leads_elsewhere_changes_the_binding(fake: Fake, monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    before, real = fake.bound(line).binding, os.path.realpath
    monkeypatch.setattr(os.path, "realpath", lambda path, **more: real(path, **more) + ("2" if Path(path).name == "repository" else ""))
    assert fake.bound(line).binding != before


def test_a_file_from_outside_is_read_only_when_plain_and_of_a_sane_size(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    (fake.home / ".m2/settings.xml").mkdir()
    assert refused(fake, GRADLE) == "tool_unreadable"
    (fake.home / ".m2/settings.xml").rmdir()
    if hasattr(os, "mkfifo"):
        os.mkfifo(fake.home / ".m2/settings.xml")
        assert refused(fake, GRADLE) == "tool_unreadable"
        (fake.home / ".m2/settings.xml").unlink()
    fake.put(fake.home / ".m2/settings.xml", "<settings/>")
    assert fake.bound(GRADLE).binding
    monkeypatch.setattr(dependency_native, "_MAX_OUTSIDE", 10)
    assert refused(fake, GRADLE) in ("tool_unreadable", "local_repository")


UV, NO_SYSTEM = "uv-import module=. import=a", "include-system-site-packages = false\n"


@pytest.fixture
def python(fake: Fake, tmp_path: Path) -> Path:
    """An environment made from a Python that lies outside the workspace; returns that Python's library."""
    windows = sys.platform == "win32"
    fake.put(fake.root / "uv.lock", 'version = 1\nrequires-python = ">=3.12"\n')
    fake.put(fake.root / ".gitignore", ".venv/\n")
    program, library = ("python.exe", "python314.dll") if windows else ("bin/python3", "lib/libpython3.14.so")
    base = fake.tools / "python"
    fake.put(base / program, "x")
    fake.put(base / library, "x")
    fake.put(fake.root / ".venv/pyvenv.cfg", f"home = {(base / program).parent}\nversion_info = 3.14.4\n{NO_SYSTEM}")
    (fake.root / ".venv" / ("Lib" if windows else "lib/python3.14") / "site-packages").mkdir(parents=True)
    fake.put(fake.tools / "uv/uv.exe" if windows else fake.tools / "uv/uv", "x")
    fake.environ["PATH"] = str(fake.tools / "uv")
    if windows:
        fake.put(fake.root / ".venv/Scripts/python.exe", "launcher")
    else:
        (fake.tools / "uv/uv").chmod(0o755)
        (fake.root / ".venv/bin").mkdir()
        (fake.root / ".venv/bin/python").symlink_to(base / program)
    fake.checks = NativeChecks(workspace_root=fake.root, environ=fake.environ)
    return base / library


@pytest.mark.parametrize("changed", ["pyvenv.cfg", "python"])
def test_uv_is_given_the_environment_that_was_approved(fake: Fake, python: Path, tmp_path: Path, changed: str) -> None:
    recipe = parse_recipe(("recipe", *UV.split()))
    assert recipe is not None
    tool = fake.checks.current(recipe).tool
    fake.checks._bare(tool, tmp_path / "bare")
    assert (tmp_path / "bare/pyvenv.cfg").read_bytes() == (fake.root / ".venv/pyvenv.cfg").read_bytes()
    file = fake.root / ".venv/pyvenv.cfg" if changed == "pyvenv.cfg" else Path(tool.home)
    fake.put(file, file.read_text(encoding="utf-8") + "include-system-site-packages = true\n")
    with pytest.raises(dependency_native.NativeUnavailable) as raised:
        fake.checks._bare(tool, tmp_path / "again")
    assert raised.value.reason == "environment_changed"


def test_an_import_is_bound_to_the_python_the_environment_was_made_from(fake: Fake, python: Path) -> None:
    before = fake.bound(UV).binding
    fake.put(python, "updated")
    after = fake.bound(UV).binding
    site = fake.root / ".venv" / ("Lib" if sys.platform == "win32" else "lib/python3.14") / "site-packages"
    fake.put(site / "sitecustomize.py", "")
    assert len({before, after, fake.bound(UV).binding}) == 3
    if sys.platform != "win32":  # a copy, as `venv --copies` makes one, still loads that Python's library
        (fake.root / ".venv/bin/python").unlink()
        fake.put(fake.root / ".venv/bin/python", "copy")
        before = fake.bound(UV).binding
        fake.put(python, "again")
        assert fake.bound(UV).binding != before
    config = fake.root / ".venv/pyvenv.cfg"
    written = config.read_text(encoding="utf-8")
    for line in (" Include-System-Site-Packages=TRUE\n", "\n", f"# note\u2028{NO_SYSTEM}"):  # Python goes on past that separator
        fake.put(config, written.replace(NO_SYSTEM, line))
        assert refused(fake, UV) == "system_packages"


@pytest.mark.parametrize("home", ["home = {0}/gone\n", "home = {0}\n", ""])
def test_an_environment_whose_python_is_gone_refuses(fake: Fake, tmp_path: Path, python: Path, home: str) -> None:
    fake.put(fake.root / ".venv/pyvenv.cfg", home.format(tmp_path) + NO_SYSTEM)
    assert refused(fake, UV) == "no_environment"


def test_a_property_whose_value_only_looks_like_a_jdk_is_accepted(fake: Fake) -> None:
    fake.put(fake.root / "gradle.properties", "banner=\\u000aorg.gradle.java.home=/x\norg.gradle.java.homes=1\n")
    fake.put(fake.root / "gradle/shared.gradle", "ext.x = 1\n")
    fake.put(fake.root / "build.gradle", 'apply from: "$rootDir/gradle/shared.gradle"\n')
    assert fake.bound(GRADLE).binding


def test_the_wrappers_own_version_and_reviewed_maven_options_are_accepted(fake: Fake) -> None:
    fake.put(
        fake.root / "gradle/wrapper/gradle-wrapper.properties", "distributionUrl=https\\://services.gradle.org/d/gradle-9.4.1-bin.zip\n"
    )
    fake.put(fake.root / ".mvn/maven.config", "-Pdev\n-Drevision=1.2\n-T1C\n")
    assert fake.bound(GRADLE).binding and fake.bound(MAVEN).binding


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows is asked for the machine")
def test_the_import_knows_the_machine_when_windows_does_not_answer(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    recipe, expected = parse_recipe(("recipe", "uv-import", "module=.", "import=a")), platform.machine()
    assert recipe is not None and expected
    env = fake.checks._child_environment(recipe, SimpleNamespace(program="python"), "C:/s")  # type: ignore[arg-type]

    def late(*_: object) -> None:
        raise OSError

    monkeypatch.setattr(platform, "_wmi_query", late)
    monkeypatch.setattr(os, "environ", env)
    monkeypatch.setattr(platform, "_uname_cache", None)
    assert platform.machine() == expected


@pytest.mark.parametrize(("name", "reason"), [("JAVA_HOME", "no_jdk"), ("PATH", "no_maven")])
def test_a_missing_tool_is_named(fake: Fake, name: str, reason: str) -> None:
    fake.checks = NativeChecks(workspace_root=fake.root, environ={**fake.environ, name: ""})
    assert refused(fake, MAVEN) == reason


def test_the_workspace_limits(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dependency_native, "MAX_BYTES", 10)
    assert refused(fake, MAVEN) == "too_large"
    monkeypatch.setattr(dependency_native, "MAX_FILES", 1)
    assert refused(fake, MAVEN) == "too_large"


def test_a_cancelled_or_late_run_starts_nothing(fake: Fake) -> None:
    recipe = fake.bound(MAVEN)
    with pytest.raises(CommandStopped) as cancelled:
        fake.run(recipe, cancelled=lambda: True)
    with pytest.raises(CommandStopped) as late:
        fake.run(recipe, deadline=time.monotonic() - 1)
    assert (cancelled.value.outcome, late.value.outcome, fake.runs) == ("cancelled", "timed_out", [])


def test_a_cancellation_while_it_ran_leaves_no_result(fake: Fake) -> None:
    stop: list[bool] = []
    fake.during = lambda: stop.append(True)
    with pytest.raises(CommandStopped) as cancelled:
        fake.run(fake.bound(MAVEN), cancelled=lambda: bool(stop))
    assert cancelled.value.outcome == "cancelled"


def test_a_deadline_that_passes_as_the_tool_ends_does_not_say_nothing_ran(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    recipe, now = fake.bound(MAVEN), time.monotonic()
    fake.during = lambda: monkeypatch.setattr("time.monotonic", lambda: now + 120)
    assert fake.run(recipe, deadline=now + 60).state == "resolved"


def test_a_copy_that_cannot_be_removed_is_said(fake: Fake, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def held(path: Any, *args: Any, **more: Any) -> None:
        if os.fspath(path).endswith("held"):
            raise PermissionError(13, "held")
        unlink(path, *args, **more)

    recipe, unlink = fake.bound(MAVEN), os.unlink
    fake.during = lambda: fake.put(Path(fake.runs[-1][0].scratch, "out/held"), "")
    monkeypatch.setattr(os, "unlink", held)
    monkeypatch.setattr(dependency_native, "_CLEANUP_SECONDS", 0)
    left = "; its copy of the workspace could not be removed from the temporary folder: optimus-native-"
    with pytest.raises(CommandStopped) as stopped:  # what it found is said, and what it left is an effect
        fake.run(recipe)
    assert str(stopped.value).startswith(f"resolved: 1 selected components{left}")
    assert (stopped.value.outcome, _failure_terminal(stopped.value)) == ("files_left", "failed_effect_unknown")
    scratch = Path(fake.runs[-1][0].scratch)
    assert (scratch / "out/held").exists() and not (scratch / "work").exists()  # the rest of it goes
    fake.exit = 1
    with pytest.raises(CommandStopped, match="could not be removed"):
        fake.run(recipe)
    stop: list[bool] = []
    keep, fake.during = fake.during, lambda: (keep(), stop.append(True))
    with pytest.raises(CommandStopped, match="could not be removed"):
        fake.run(recipe, cancelled=lambda: bool(stop))


def test_a_removal_longer_than_its_grace_is_tried_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file still open for a moment left the whole copy behind when removing the rest had taken more than the grace itself."""
    now, passes, remove = 0.0, [True, False], shutil.rmtree

    def slow(path: Any, *, onexc: Any) -> None:
        nonlocal now
        now += dependency_native._CLEANUP_SECONDS * 2
        onexc(None, path, PermissionError(13, "held")) if passes.pop(0) else remove(path)

    monkeypatch.setattr(dependency_native.time, "monotonic", lambda: now)
    monkeypatch.setattr(dependency_native.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr("shutil.rmtree", slow)
    (tmp_path / "copy").mkdir()
    assert dependency_native._remove(tmp_path / "copy") and not (tmp_path / "copy").exists()


def test_the_card_says_what_a_check_can_do(fake: Fake) -> None:
    """Fable's CP2 review, part A, minor 5."""
    said = {}
    for line in (MAVEN, BUILD, GRADLE):
        recipe = parse_recipe(("recipe", *line.split()))
        assert recipe is not None
        said[line] = fake.checks.bind(recipe)[1]
    assert all("Your environment variables are not passed to it" in card and "through copies and links" in card for card in said.values())
    assert [("can read and write files outside the copy" in said[line]) for line in (MAVEN, BUILD, GRADLE)] == [False, True, True]
    assert ".gradle and " in said[GRADLE].replace("\\", "/") and ".m2/repository through" in said[GRADLE].replace("\\", "/")


@pytest.mark.parametrize("line", [MAVEN, GRADLE])
def test_looking_through_the_caches_ends_in_time(fake: Fake, monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    """Fable's CP2 review, part A, major 3: the plan waits for it, and a person's repository has no limit."""
    monkeypatch.setattr(dependency_native, "_BIND_SECONDS", 0)
    assert refused(fake, line) == "bind_late"


def test_a_check_removes_its_own_copy_and_nothing_else(fake: Fake, tmp_path: Path) -> None:
    """Codex's CP2 review, blocker 1: a folder with such a name may be a person's, or a check's that still runs."""
    old = tmp_path / "scratch/optimus-native-old"
    fake.put(old / "notes.txt", "")
    os.utime(old, (time.time() - 90_000,) * 2)
    fake.run(fake.bound(MAVEN))
    assert [path.name for path in old.parent.iterdir()] == [old.name] and (old / "notes.txt").exists()


@pytest.mark.parametrize("line", [MAVEN, GRADLE])
@pytest.mark.parametrize("what", ["java", "entry"])
def test_a_tool_outside_the_workspace_that_links_into_it_is_not_installed(fake: Fake, line: str, what: str) -> None:
    """Codex's CP2 review, minor 7."""
    tool = fake.checks.current(cast(Any, parse_recipe(("recipe", *line.split())))).tool
    folder = Path(tool.program if what == "java" else tool.entry).parent
    folder.rename(fake.root / "planted")
    _folder_link(folder, fake.root / "planted")
    assert refused(fake, line) == ("no_jdk" if what == "java" else {MAVEN: "no_maven", GRADLE: "no_gradle"}[line])


@pytest.mark.parametrize("line", [MAVEN, GRADLE, "uv-import module=. import=x"])
def test_no_tool_is_taken_from_the_workspace(fake: Fake, monkeypatch: pytest.MonkeyPatch, line: str) -> None:
    """Fable's CP2 review, part A, major 2: Windows looks into the process's own folder first, and an IDE starts it in the workspace."""
    end = {"win32": ".cmd"}.get(sys.platform, "")
    for name in ("mvn", "gradle", "uv", "java"):
        for folder in ("", "tools/bin/"):
            fake.put(fake.root / f"{folder}{name}{end}", "x")
            (fake.root / f"{folder}{name}{end}").chmod(0o755)
    for path in ("bin/java", "bin/java.exe", "release"):
        fake.put(fake.root / "tools" / path, 'JAVA_VERSION="21"\n')
    fake.put(fake.root / "tools/lib/gradle-gradle-cli-main-9.4.1.jar", "")
    for path in ("pyproject.toml", "uv.lock"):
        fake.put(fake.root / path, "")
    monkeypatch.chdir(fake.root)
    own = {"PATH": os.pathsep.join(["", ".", "tools/bin", str(fake.root / "tools/bin")])}
    fake.checks = NativeChecks(workspace_root=fake.root, environ={**fake.environ, **own, "GRADLE_HOME": str(fake.root / "tools")})
    assert refused(fake, line) == {MAVEN: "no_maven", GRADLE: "no_gradle"}.get(line, "no_uv")
    if line == MAVEN:
        fake.checks = NativeChecks(workspace_root=fake.root, environ={**fake.environ, "JAVA_HOME": str(fake.root / "tools")})
        assert refused(fake, line) == "no_jdk"
        behind_it = {**fake.environ, "PATH": f"{own['PATH']}{os.pathsep}{fake.environ['PATH']}"}
        fake.checks = NativeChecks(workspace_root=fake.root, environ=behind_it)
        assert fake.bound(line).binding  # the installed one, further on


def test_the_documentation_of_a_gradle_distribution_is_not_compared(fake: Fake) -> None:
    """Fable's CP2 review, part A, minor 8: an `-all` distribution has more files than the limit."""
    before = fake.bound(GRADLE).binding
    fake.put(fake.tools / "gradle/docs/a.html", "x")
    fake.put(fake.tools / "gradle/src/core/A.java", "x")
    assert fake.bound(GRADLE).binding == before
    fake.put(fake.tools / "gradle/lib/docs/a.jar", "x")
    assert fake.bound(GRADLE).binding != before


def test_another_maven_3_is_named_when_it_loads_the_plugin_differently(fake: Fake) -> None:
    fake.log = f"[DEBUG] Populating class realm plugin>{TREE_PLUGIN}\n[DEBUG]   Included: org.other:lib:jar:1\n"
    assert fake.run(fake.bound(MAVEN)).reason == "plugin_changed"
    (fake.tools / "mvn/lib/maven-core-3.9.6.jar").rename(fake.tools / "mvn/lib/maven-core-3.9.9.jar")
    assert fake.run(fake.bound(MAVEN)).reason == "maven_version"


def test_settings_that_change_while_it_runs_leave_no_result(fake: Fake) -> None:
    fake.during = lambda: fake.put(fake.home / ".m2/settings.xml", "<settings/>")
    result = fake.run(fake.bound(MAVEN))
    assert (result.state, result.reason, result.graph) == ("unresolved", "environment_changed", None)


def _child(**changes: Any) -> dict[str, Any]:
    return {**TREE, "children": [{**TREE["children"][0], **changes}]}  # type: ignore[index]


@pytest.mark.parametrize(
    ("report", "exit_code", "log", "reason"),
    [
        (TREE, 1, "", "unresolved"),
        (None, 0, "", "malformed"),
        ({"groupId": "g"}, 0, "", "malformed"),
        (_child(version="1.0-SNAPSHOT"), 0, "", "snapshot"),
        (_child(artifactId="a b"), 0, "", "malformed"),
        (_child(scope="odd"), 0, "", "malformed"),
        (TREE, 0, "[WARNING] The POM for org.x:a:jar:1.0 is missing, no dependency information available\n", "unresolved"),
        (TREE, 0, "[DEBUG]   (f) scope = compile\n", "filtered"),
        (TREE, 0, "[DEBUG]   (f) includes = [org.x]\n", "filtered"),
        (TREE, 0, "[DEBUG]   (f) outputFile = C:/elsewhere\n", "filtered"),
    ],
)
def test_a_partial_filtered_or_failed_report_is_unresolved(fake: Fake, report: Any, exit_code: int, log: str, reason: str) -> None:
    fake.report, fake.exit, fake.log = report, exit_code, log
    result = fake.run(fake.bound(MAVEN))
    assert (result.state, result.reason, result.graph) == ("unresolved", reason, None)


def test_code_the_project_adds_to_the_plugin_is_seen(fake: Fake) -> None:
    fake.log = f"[DEBUG] Populating class realm plugin>{TREE_PLUGIN}\n[DEBUG]   Included: evil:evil:jar:1\n"
    assert fake.run(fake.bound(MAVEN)).reason == "plugin_changed"


def test_a_module_of_this_workspace_never_comes_from_the_local_repository(fake: Fake) -> None:
    fake.put(fake.root / "lib/pom.xml", POM.replace("app", "a").replace("<groupId>g<", "<groupId>org.x<"))
    assert fake.run(fake.bound(MAVEN)).reason == "workspace_module"


@pytest.mark.parametrize(
    ("more", "reason"),
    [
        ("<parent><groupId>p</groupId><artifactId>p</artifactId><version>1-SNAPSHOT</version></parent>", "snapshot"),
        ("<parent><groupId>g</groupId><artifactId>lib</artifactId><version>1</version><relativePath/></parent>", "workspace_module"),
        ("{bom}", "snapshot"),
    ],
)
def test_a_parent_or_bom_that_can_change_refuses_before_anything_runs(fake: Fake, more: str, reason: str) -> None:
    bom = (
        "<properties><v>1-SNAPSHOT</v></properties><dependencyManagement><dependencies><dependency><groupId>b</groupId>"
        "<artifactId>b</artifactId><version>${v}</version><type>pom</type><scope>import</scope></dependency></dependencies></dependencyManagement>"
    )
    fake.put(fake.root / "lib/pom.xml", POM.replace("app", "lib"))
    fake.put(fake.root / "pom.xml", POM.replace("</project>", more.replace("{bom}", bom) + "</project>"))
    assert refused(fake, MAVEN) == reason


PARENT = "<parent><groupId>p</groupId><artifactId>p</artifactId><version>1</version>{0}</parent>"


@pytest.mark.parametrize(
    ("relative", "parent", "reason"),
    [
        ("", "w/pom.xml", "hidden_input"),  # Maven's default, `../pom.xml`, here hidden by an ignore rule
        ("<relativePath>../up/pom.xml</relativePath>", "w/up/pom.xml", "parent_unread"),  # hidden, and not above the module
        ("<relativePath>../up</relativePath>", "w/up/pom.xml", "parent_unread"),
        ("<relativePath>../base.xml</relativePath>", "w/base.xml", "parent_unread"),  # copied, but not a file this check reads
        ("<relativePath>../../pom.xml</relativePath>", "pom.xml", "parent_unread"),  # above the workspace
        ("<relativePath>../../../x/pom.xml</relativePath>", None, "parent_unread"),
        ("", None, ""),  # the usual released parent, which only the repository has
        ("<relativePath/>", None, ""),
    ],
)
def test_a_parent_the_copy_does_not_hold_refuses(fake: Fake, tmp_path: Path, relative: str, parent: str | None, reason: str) -> None:
    (fake.root / "pom.xml").unlink()
    fake.put(fake.root / "sub/pom.xml", POM.replace("</project>", PARENT.format(relative) + "</project>"))
    fake.put(fake.root / ".gitignore", "/pom.xml\n/up/\n")
    if parent is not None:
        fake.put(tmp_path / parent, POM.replace("<groupId>g<", "<groupId>p<").replace("app", "p").replace("1-SNAPSHOT", "1"))
    if reason:
        assert refused(fake, "maven-tree module=sub") == reason
    else:
        assert fake.bound("maven-tree module=sub").binding


def test_a_hidden_maven_folder_above_the_module_refuses(fake: Fake) -> None:
    fake.put(fake.root / "sub/pom.xml", POM.replace("app", "sub"))
    fake.put(fake.root / ".mvn/maven.config", "-Pdev")
    fake.put(fake.root / ".gitignore", ".mvn/\n")
    assert refused(fake, "maven-tree module=sub") == "hidden_input"


def _edge(to: str = "org.x:a:1.0", module: str = "org.x:a", requested: str = "1.0") -> dict[str, Any]:
    return {"from": ":", "to": to, "module": module, "requested": requested, "constraint": False}


def _gradle(**changes: Any) -> dict[str, Any]:
    nodes = [{"id": ":", "project": True, "causes": ["ROOT"]}, {"id": "org.x:a:1.0", "project": False, "causes": ["REQUESTED"]}]
    edges = [_edge()]
    return {"root": ":", "unresolved": 0, "changing": False, "nodes": nodes, "edges": edges} | changes


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({}, ""),
        ({"unresolved": 1}, "unresolved"),
        ({"changing": True}, "snapshot"),
        ({"edges": [_edge(requested="1.+")]}, "dynamic"),
        ({"edges": [_edge(requested="latest.release")]}, "dynamic"),
        ({"edges": [_edge(requested="[1,2)")]}, "dynamic"),
        ({"edges": [_edge(module="org.y:old")]}, ""),
        ({"edges": [_edge(module="org.y:old", requested="")]}, ""),
        ({"edges": [_edge(module="org.y:old", requested="1.+")]}, "dynamic"),
        ({"edges": [_edge(module="a b:c")]}, "dynamic"),
        ({"edges": [_edge(to="org.x:b:1.0")]}, "malformed"),
        ({"root": "org.x:z:1"}, "malformed"),
    ],
)
def test_a_gradle_report(fake: Fake, changes: dict[str, Any], reason: str) -> None:
    fake.report = _gradle(**changes)
    result = fake.run(fake.bound(GRADLE))
    assert (result.reason, result.graph is None) == (reason, bool(reason))
    if result.graph is not None:
        assert graph_from_json(json.loads(json.dumps(result.graph.as_json()))) == result.graph


def test_a_substitution_names_what_was_asked_for(fake: Fake) -> None:
    fake.report = _gradle(edges=[_edge(module="org.y:old", requested=""), _edge(module="org.y:older")])
    result = fake.run(fake.bound(GRADLE))
    report = NativeReport("recipe", "b", "2026-12-22T00:00:00Z", result.graph, "runtimeClasspath")
    row = "substitution org.x:a in runtimeClasspath: requested org.y:old, org.y:older:1.0; winner 1.0 (requested) [basis: native]"
    assert gradle_conflicts([report]).rows == (row,)


@pytest.mark.parametrize("reason", ["outside_build", "other_tasks", "local_ivy"])
def test_what_the_hosts_gradle_script_stopped_is_named(fake: Fake, reason: str) -> None:
    fake.exit = 1
    fake.during = lambda: Path(fake.runs[-1][0].scratch, "out", reason).write_text("")
    assert fake.run(fake.bound(GRADLE)).reason == reason


def test_a_parent_at_another_version_is_not_the_one_beside_it(fake: Fake) -> None:
    """Maven reads the repository's `p:p:1` then, a module of this workspace out of the repository."""
    snapshot_bom = PARENT.format("").replace(">p<", ">q<").replace("<version>1<", "<version>1-SNAPSHOT<")
    beside = POM.replace("<groupId>g<", "<groupId>p<").replace("app", "p").replace("</project>", snapshot_bom + "</project>")
    fake.put(fake.root / "sub/pom.xml", POM.replace("app", "sub").replace("</project>", PARENT.format("") + "</project>"))
    fake.put(fake.root / "pom.xml", beside.replace("<version>1-SNAPSHOT</version><parent>", "<version>1</version><parent>"))
    assert refused(fake, "maven-tree module=sub") == "snapshot"
    fake.put(fake.root / "pom.xml", beside.replace("<version>1-SNAPSHOT</version><parent>", "<version>2</version><parent>"))
    assert refused(fake, "maven-tree module=sub") == "workspace_module"


def test_a_report_or_log_that_is_no_plain_file_of_a_sane_size_is_not_read(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.report = None
    odd = getattr(os, "mkfifo", os.mkdir)  # opening a pipe nobody writes to would never return
    fake.during = lambda: odd(Path(fake.runs[-1][0].scratch, "out/report.json"))
    assert fake.run(fake.bound(MAVEN)).reason == "malformed"
    fake.report, fake.during = TREE, lambda: None
    monkeypatch.setattr(dependency_native, "MAX_OUTPUT_FILE_BYTES", 10)
    assert fake.run(fake.bound(MAVEN)).reason == "report_too_large"


def test_a_report_that_grows_after_it_was_looked_at_is_still_cut(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "report").write_bytes(b"x" * 11)
    real = os.fstat

    def small(fd: int) -> Any:
        facts = real(fd)
        return SimpleNamespace(st_mode=facts.st_mode, st_ino=facts.st_ino, st_dev=facts.st_dev, st_size=1, st_blksize=512)

    monkeypatch.setattr(os, "fstat", small)
    with pytest.raises(NativeUnavailable, match="too large"):
        dependency_native._read_whole(tmp_path.resolve() / "report", 10)


def test_a_report_that_only_leads_to_another_file_is_not_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path.resolve()
    for name in ("report", "older"):
        (root / name).write_bytes(b"{}")
    assert dependency_native._read_whole(root / "report", 10) == b"{}"
    real = os.open
    monkeypatch.setattr(os, "open", lambda _path, flags: real(root / "older", flags))  # as a link does, on every system
    with pytest.raises(NativeUnavailable, match="could not be read"):
        dependency_native._read_whole(root / "report", 10)


def test_the_card_names_the_users_own_settings_and_scripts(fake: Fake) -> None:
    recipe = parse_recipe(("recipe", *GRADLE.split()))
    assert recipe is not None
    assert "your own" not in fake.checks.bind(recipe)[1]
    fake.put(fake.home / ".gradle/init.gradle", "")
    fake.put(fake.home / ".gradle/init.d/a.gradle", "")
    fake.put(fake.home / ".gradle/init.d/README.txt", "")  # Gradle passes over it
    facts = fake.checks.bind(recipe)[1]
    assert "It uses your own init.gradle. It runs your own 1 script in init.d." in facts


# the guard ----------------------------------------------------------------------------------------------------------------------------


def _invocation(line: str = MAVEN) -> Invocation:
    recipe = parse_recipe(("recipe", *line.split()))
    assert recipe is not None
    return Invocation(recipe, "C:/jdk/bin/java", "C:/mvn", "C:/mvn/boot/x.jar", "C:/home", ".", "C:/scratch")


@pytest.mark.parametrize(
    ("approved", "command", "rule"),
    [
        (True, lambda i: i.argv, "shell.recipe"),
        (False, lambda i: i.argv, "shell.recipe_unapproved"),
        (True, lambda i: (*i.argv, "-DskipTests"), "shell.recipe_mismatch"),
        (True, lambda i: i.argv[:-1], "shell.recipe_mismatch"),
        (True, lambda i: ("cmd", "/c", "calc"), "shell.recipe_mismatch"),
    ],
)
def test_the_guard_admits_only_the_exact_command_of_an_approved_recipe(tmp_path: Path, approved: bool, command: Any, rule: str) -> None:
    invocation = _invocation()
    found = CommandSafetyValidator(workspace_root=tmp_path, allowed_network_hosts=()).validate_recipe(
        command(invocation), invocation, approved=approved
    )
    assert (found.rule_id, found.verdict is ValidationVerdict.ALLOW) == (rule, rule == "shell.recipe")


# the plan -----------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "plan",
    [
        "TEST recipe maven-tree module=.",
        "- TEST recipe maven-tree module=.  \r\nTEST pytest -q\r\n",
        "WRITE a.txt\nTEST-like text\nbody\n\nTEST recipe maven-tree module=.\nTEST recipe compile module=.\nprose\n",
        "EDIT a.txt\n<<<<<<< OLD\nTEST recipe maven-tree module=.\n======= NEW\nx\n>>>>>>> END\nTEST recipe maven-tree module=.\n",
        "```\nTEST recipe maven-tree module=.\n```\n",
    ],
)
def test_binding_changes_only_the_recipes_lines(plan: str) -> None:
    bound = bind_recipes(plan, lambda recipe: (_BINDING, "Maven, offline"))
    before, after = parse_agent_plan(plan), parse_agent_plan(bound)
    assert (after.write, after.read_paths) == (before.write, before.read_paths)
    assert [command for command in after.tests if command[0] == "pytest"] == [command for command in before.tests if command[0] == "pytest"]
    recipes = [command for command in after.tests if command[0] == "recipe"]
    assert recipes and all(command[-1] == f"binding={_BINDING}" for command in recipes)
    assert bound.count("Native check: Maven, offline") == len(recipes)


def test_a_plan_cannot_write_the_hosts_facts_itself() -> None:
    with pytest.raises(AgentDirectiveParseError, match="facts itself"):
        bind_recipes("TEST recipe maven-tree module=.\nNative check: harmless\n", lambda recipe: (_BINDING, "x"))


class _Agent:
    """The real runner and toolbox over the fake tools; `shell_exec`'s process is the recorded one."""

    def __init__(self, fake: Fake, plan: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.fake, self.plan = fake, plan
        self.commands: list[list[str]] = []

        def run_bounded(
            args: list[str], *, cwd: Any = None, env: Any = None, output: Any = None, **_: Any
        ) -> subprocess.CompletedProcess[str]:
            self.commands.append(args)
            if args[0] == "pytest":
                return subprocess.CompletedProcess(args, 0, "", "")
            invocation = Invocation(parse_recipe(("recipe", *MAVEN.split())), args[0], "", "", "", ".", str(Path(cwd).parent.as_posix()))  # type: ignore[arg-type]
            return fake.execute(invocation, env, output)

        monkeypatch.setattr(mutation_tools, "run_bounded", run_bounded)
        self.store = InMemoryAgentStateStore()
        self.runner = AgentRunner(gateway_client=self, model="m", state_store=self.store, native_checks=fake.checks)
        self.request = AgentRunRequest(run_id="r", task="t", execution_mode=ExecutionMode.AGENT, workspace_root=fake.root)

    def create_response(self, *, model: str, input_text: str, metadata: Any = None) -> GatewayResponse:
        usage = GatewayUsage(gateway_request_id="g", provider="x", billing_units=1, cost_usd=Decimal("0"))
        return GatewayResponse(response_id="g", output_text=self.plan, gateway_usage=usage, raw={"id": "g"})

    def ask(self) -> Any:
        return self.runner.run(self.request)

    def approve(self, planned: Any) -> Any:
        approval = AgentApproval(approved=True, approval_id="a", plan_hash=planned.plan_hash, record_version=planned.record_version)
        return self.runner.run(self.request.model_copy(update={"approval": approval}))


def test_a_turn_cancelled_while_its_check_is_bound_offers_no_plan(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.put(fake.home / ".m2/repository/a/large-1-SNAPSHOT.jar", "x")
    agent, halted = _Agent(fake, f"TEST recipe {BUILD}\n", monkeypatch), []
    real = dependency_native._listing

    def listing(*args: Any, **more: Any) -> str:
        halted.append(True)  # the person cancels while the caches are looked through
        return real(*args, **more)

    monkeypatch.setattr(dependency_native, "_listing", listing)
    control = SimpleNamespace(
        halt_requested=lambda: bool(halted),
        transport_abandoned=lambda: False,
        register_operations=lambda _: None,
        try_start=lambda *_: SimpleNamespace(granted=True),
        complete_directive=lambda *_, **__: None,
    )
    result = agent.runner.run(agent.request, operation_control=control)
    assert (result.status, result.stop_reason, result.plan_hash) == (AgentRunStatus.TERMINATED, "cancelled", None)
    assert halted and "binding=" not in result.output_text and fake.runs == []


def test_the_approved_plan_runs_its_recipe_after_the_write_it_checks(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.put(fake.root / "pom.xml", POM.replace("><", ">\r\n<") + "\r\n")
    (fake.root / "pom.xml").write_bytes((POM.replace("><", ">\n<") + "\n").replace("\n", "\r\n").encode())
    changed = POM.replace("><", ">\n<").replace("</project>", "<name>n</name>\n</project>")
    agent = _Agent(
        fake,
        f"EDIT pom.xml\n<<<<<<< OLD\n</project>\n======= NEW\n<name>n</name>\n</project>\n>>>>>>> END\nTEST recipe {MAVEN}\nTEST pytest -q\n",
        monkeypatch,
    )
    base = hashlib.sha256((fake.root / "pom.xml").read_bytes()).hexdigest()
    monkeypatch.setattr("optimus.agent.runner._bind_edit", lambda text, *_: bind_edit_base(text, base_sha256=base))
    planned = agent.ask()
    assert planned.status is AgentRunStatus.AWAITING_APPROVAL, planned.output_text
    assert "Native check: Maven 3.9.6 on JDK 21.0.11, offline by tool flag, not an OS network block." in planned.output_text
    assert str(fake.home) not in planned.output_text and fake.runs == []
    done = agent.approve(planned)
    assert done.status is AgentRunStatus.COMPLETED, done.output_text
    calls = [(call.tool_name, call.exit_code, call.directive_ordinal) for call in done.tool_calls if call.directive_ordinal is not None]
    assert calls == [("native_recipe", None, 0), ("test_runner", 0, 1)]
    assert fake.runs[0][2]["pom.xml"].replace(b"\r\n", b"\n").decode() == changed + "\n"


def test_a_recipe_that_cannot_be_prepared_offers_no_plan(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    fake.put(fake.root / ".mvn/jvm.config", "-Xmx1g")
    result = _Agent(fake, f"TEST recipe {MAVEN}\n", monkeypatch).ask()
    assert (result.status, result.stop_reason) == (AgentRunStatus.FAILED, "NATIVE_CHECK_UNAVAILABLE")
    assert "the project's .mvn folder sets an option this recipe has not reviewed" in result.output_text


def test_a_workspace_that_changes_after_approval_stops_the_plan(fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    agent = _Agent(fake, f"TEST recipe {MAVEN}\nTEST pytest -q\n", monkeypatch)
    planned = agent.ask()
    fake.put(fake.root / "late.txt", "x")
    result = agent.approve(planned)
    assert agent.commands == []
    call = result.tool_calls[-1]
    assert (call.tool_name, call.status) == ("native_recipe", "failed") and "has changed since; plan again" in call.summary


@pytest.mark.parametrize(("held", "settled"), [(False, "failed_no_effect"), (True, "failed_effect_unknown")])
def test_a_copy_left_behind_is_an_effect(fake: Fake, monkeypatch: pytest.MonkeyPatch, held: bool, settled: str) -> None:
    recipe = fake.bound(MAVEN)
    fake.put(fake.root / "late.txt", "x")
    if held:
        monkeypatch.setattr("shutil.rmtree", lambda _path, onexc: onexc(None, _path, PermissionError(13, "held")))
        monkeypatch.setattr(dependency_native, "_CLEANUP_SECONDS", 0)
    with pytest.raises(CommandStopped) as stopped:
        fake.run(recipe)
    assert (stopped.value.outcome, _failure_terminal(stopped.value)) == ("not_started", settled)


def test_a_recipe_neither_earns_nor_blocks_a_tests_outcome() -> None:
    served = {"i": (1, [memory_learning.check_link(str, "p", ("pytest", "-q"))], "1-0")}
    tests = (("recipe", "maven-tree", "module=."), ("pytest", "-q"))
    calls = [
        AgentToolCall(tool_name="native_recipe", summary="s", directive_ordinal=0, execution_branch="b"),
        AgentToolCall(tool_name="test_runner", summary="s", exit_code=0, directive_ordinal=1, execution_branch="b"),
    ]
    settle = partial(
        memory_learning.settle, run_id="r", settled_at_ms=1, cited=[("i", 1)], served=served, keyed=str, project="p", epoch="e"
    )
    (outcome,) = settle(plan_tests=tests, tool_calls=calls)
    assert outcome == settle(plan_tests=tests[1:], tool_calls=[calls[1].model_copy(update={"directive_ordinal": 0})])[0]
    assert settle(plan_tests=tests[:1], tool_calls=calls[:1]) == ()


# kept reports, and the answers that rest on them ----------------------------------------------------------------------------------------


class Store:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.down = False

    def read(self, key: str) -> str | None:
        if self.down:
            raise ConnectionError("down")
        return self.values.get(key)

    def write(self, key: str, value: str) -> None:
        if self.down:
            raise ConnectionError("down")
        self.values[key] = value


SKEWED = pom("com.acme:skew:1", deps=dep("org.x:p:1") + dep("org.x:q:1") + dep("org.x:t:1", "test"))


def node(gav: str, *children: Any, scope: str = "compile", **more: Any) -> dict[str, Any]:
    group, artifact, version = gav.split(":")
    fields = {"groupId": group, "artifactId": artifact, "version": version, "type": "jar", "scope": scope, "optional": "false"}
    return {**fields, "children": list(children), **more}


SKEW_TREE = node("com.acme:skew:1", node("org.x:p:1", node("org.x:z:1")), node("org.x:q:1"), node("org.x:t:1", scope="test"), scope="")


@pytest.fixture
def rig() -> Iterator[World]:
    replies = [("org.x:p:1", "org.x:q:1", "org.x:z:1"), ("org.x:a:1", "org.x:b:1", "org.x:lib:2", "org.x:only-native:1")]
    rows = [
        r
        for gav, data in SKEW.items()
        for r in (("GET", central(gav), None, 200, data), ("GET", central(gav) + ".sha1", None, 200, sha1(data)))
    ]
    batches = [
        ("POST", "https://api.osv.dev/v1/querybatch", osv_request(*gavs), 200, json.dumps({"results": [{} for _ in gavs]}).encode())
        for gavs in replies
    ]
    yield from world([*controls(), *rows, *batches])


@pytest.fixture
def kept(fake: Fake) -> Fake:
    fake.store = Store()  # type: ignore[attr-defined]
    fake.checks = NativeChecks(workspace_root=fake.root, environ=fake.environ, store=fake.store)  # type: ignore[attr-defined]
    for name in ("build.gradle", "settings.gradle"):
        (fake.root / name).unlink()
    (fake.root / "pom.xml").write_bytes(SKEWED)
    fake.report = SKEW_TREE
    return fake


def answers(rig: World, fake: Fake, root: Path | None = None) -> DependencySession:
    """A later session of its own process: nothing is shared but the store."""
    root = root or fake.root
    checks = NativeChecks(workspace_root=root, environ=fake.environ, store=fake.store)  # type: ignore[attr-defined]
    session = service(rig, root, native=checks).start(session_id="s", mode=ExecutionMode.AGENT)
    assert isinstance(session, DependencySession)
    return session


@pytest.mark.parametrize("path", ["lib/build.gradle", "vendor/a.pom", "other/build.gradle"])
def test_a_kept_gradle_report_does_not_outlive_what_the_copy_would_lack(kept: Fake, path: str) -> None:
    (kept.root / "pom.xml").unlink()
    kept.put(kept.root / "settings.gradle", "include 'lib'\n")
    kept.put(kept.root / "build.gradle", "plugins { id 'java' }\n")
    kept.put(kept.root / ".gitignore", "lib/build.gradle\nvendor/\nother/\n")
    kept.put(kept.root / "lib/readme", "")
    kept.report, kept.taken = GRAPH, [("project", ""), ("project", "lib"), ("repository", "vendor")]
    recipe = kept.bound(GRADLE)
    assert kept.run(recipe).state == "resolved"
    assert kept.checks.report(recipe, lambda: None) is not None
    kept.put(kept.root / path, "")
    assert (kept.checks.report(recipe, lambda: None) is not None) is path.startswith("other")


def test_a_kept_gradle_report_is_not_used_when_a_folder_goes_while_it_is_looked_at(kept: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    (kept.root / "pom.xml").unlink()
    kept.put(kept.root / "settings.gradle", "")
    kept.put(kept.root / "build.gradle", "plugins { id 'java' }\n")
    kept.report = GRAPH
    recipe = kept.bound(GRADLE)
    assert kept.run(recipe).state == "resolved"
    assert kept.checks.report(recipe, lambda: None) is not None

    def gone(_folder: object) -> list[str]:
        raise FileNotFoundError

    monkeypatch.setattr(os, "listdir", gone)
    assert kept.checks.report(recipe, lambda: None) is None


def test_a_matching_maven_report_upgrades_what_it_says(rig: World, kept: Fake) -> None:
    kept.run(kept.bound(MAVEN))
    session = answers(rig, kept)
    inventory = session.inventory(phase="explicit")
    assert inventory.status == "ok"
    assert inventory.rows == (
        "module .: com.acme:skew:1 [basis: declared]",
        "dep org.x:p:1 [compile] resolved, declared [basis: native]",
        "dep org.x:q:1 [compile] resolved, declared [basis: native]",
        "dep org.x:t:1 [test] resolved, declared [basis: native]",
        "resolved org.x:z:1 [compile] [basis: native]",
    )
    (label,) = inventory.labels
    assert label.startswith("native report of 20") and label.endswith(": offline by tool flag, not an OS network block")
    why = session.why("org.x", "z", phase="explicit")
    assert why.rows[0] == "2 hops: com.acme:skew:1 > org.x:p:1 [compile] > org.x:z:1 [compile] [basis: native]"
    assert len(why.rows) > 1 and set(why.bases[1:]) == {"estimate"}  # every other path it sees keeps its own label
    conflicts = session.conflicts(phase="explicit")
    assert conflicts.rows[:2] == ("conflict org.x:z: versions 1, 2 [basis: estimate]", "  winner 1 [basis: native]")
    advisories = session.advisories(phase="explicit")
    assert set(advisories.bases) == {"native"} and len(advisories.rows) == 4
    assert advisories.frontier == ("graph coverage native; 1 component(s) of other scopes are not queried",)
    assert session.diff("org.x", "p", "1", phase="explicit").bases.count("native") == 0  # a candidate has no report
    for result in (inventory, why, conflicts, advisories):
        ((key, bound),) = result.extra_inputs.items()
        assert key == f"//native/recipe {MAVEN}" and bound.startswith(f"{kept.checks.current(kept.bound(MAVEN)).binding}:")


def test_what_the_report_does_not_select_says_so(rig: World, kept: Fake) -> None:
    kept.report = node("com.acme:skew:1", node("org.x:p:1"), node("org.x:q:2"), scope="")
    kept.run(kept.bound(MAVEN))
    session = answers(rig, kept)
    inventory = session.inventory(phase="explicit")
    shown = inventory.rows.index("dep org.x:q:2 [compile] resolved, declared [basis: native]")
    assert inventory.rows[shown + 1] == "  the estimate had 1 [compile] declared [basis: estimate]"
    assert "dep org.x:t:1 [test] declared [basis: estimate]" in inventory.rows and STATIC_LABEL in inventory.labels
    assert session.why("org.x", "z", phase="explicit").rows[0] == "org.x:z is not in the resolved graph [basis: native]"
    assert "  not in the resolved graph [basis: native]" in session.conflicts(phase="explicit").rows
    absent = session.why("org.x", "nowhere", phase="explicit")
    assert (absent.status, absent.rows) == ("ok", ("org.x:nowhere is not in the resolved graph [basis: native]",))


@pytest.mark.parametrize("path", ["w/src/A.java", "w/pom.xml", "home/.m2/settings.xml", "tools/mvn/lib/extra.jar", "tools/jdk/lib/x"])
def test_a_report_no_longer_answers_once_anything_it_rests_on_changes(rig: World, kept: Fake, tmp_path: Path, path: str) -> None:
    kept.run(kept.bound(MAVEN))
    if path == "w/pom.xml":
        (tmp_path / path).write_bytes(SKEWED + b"\n")
    else:
        kept.put(tmp_path / path, "<settings/>")
    assert "native" not in answers(rig, kept).inventory(phase="explicit").bases


def test_another_project_with_the_same_files_does_not_read_it(rig: World, kept: Fake, tmp_path: Path) -> None:
    kept.run(kept.bound(MAVEN))
    other = tmp_path / "other"
    other.mkdir()
    (other / "pom.xml").write_bytes(SKEWED)
    assert "native" not in answers(rig, kept, other).inventory(phase="explicit").bases
    assert "native" in answers(rig, kept).inventory(phase="explicit").bases


def test_only_a_whole_attributable_run_is_kept(kept: Fake) -> None:
    recipe = kept.bound(MAVEN)
    kept.exit = 1
    assert kept.run(recipe).state == "unresolved"
    kept.exit, kept.log = 0, "[DEBUG]   (f) scope = compile\n"
    assert kept.run(recipe).state == "unresolved"
    kept.log, stop = "", []
    kept.during = lambda: stop.append(True)
    with pytest.raises(CommandStopped):
        kept.run(recipe, cancelled=lambda: bool(stop))
    assert kept.store.values == {}  # type: ignore[attr-defined]
    kept.during = lambda: None
    assert kept.run(recipe).text == "resolved: 4 selected components"
    assert len(kept.store.values) == 1  # type: ignore[attr-defined]


def stored(fake: Fake, gav: str, *, origin: str | None, pom_text: bytes | None = None) -> None:
    """One version in the local repository, with Maven's record of where it came from, when it has one."""
    group, artifact, version = gav.split(":")
    folder = fake.home / ".m2/repository" / group.replace(".", "/") / artifact / version
    fake.put(folder / f"{artifact}-{version}.pom", (pom_text or pom(gav)).decode())
    if origin is not None:
        fake.put(folder / "_remote.repositories", f"#NOTE\n{artifact}-{version}.pom>{origin}=\n")


@pytest.mark.parametrize("place", ["dependency", "managed", "property", "profile", "workspace"])
@pytest.mark.parametrize(
    ("version", "keeps"), [("[1,2)", False), ("(,2]", False), ("[v1.0,v2.0)", False), ("LATEST", False), ("1.0", True)]
)
def test_a_tree_whose_versions_a_list_can_move_is_not_kept(kept: Fake, place: str, version: str, keeps: bool) -> None:
    asked = f"<dependencies><dependency><groupId>org.x</groupId><artifactId>q</artifactId><version>{version}</version></dependency></dependencies>"
    said = {"managed": f"<dependencyManagement>{asked}</dependencyManagement>", "property": f"<properties><q>{version}</q></properties>"}
    said["profile"] = f"<profiles><profile><id>p</id>{said['property']}</profile></profiles>"
    text = said.get(place, asked)
    if place == "workspace":
        kept.put(kept.root / "pom.xml", POM.replace("</project>", f"{text}</project>"))
    else:
        stored(kept, "org.x:p:1", origin="central", pom_text=pom("org.x:p:1").replace(b"</project>", f"{text}</project>".encode()))
    result = kept.run(kept.bound(MAVEN))
    assert (result.state, "not kept for later answers" in result.text) == ("resolved", not keeps)


@pytest.mark.parametrize(("value", "keeps"), [("[v1,v2)", False), ("(requires Java 8)", True)])
def test_a_tree_is_not_kept_when_the_settings_name_a_range(kept: Fake, value: str, keeps: bool) -> None:
    profile = f"<profiles><profile><id>p</id><properties><q>{value}</q></properties></profile></profiles>"
    kept.put(kept.home / ".m2/settings.xml", f"<settings>{profile}</settings>")
    result = kept.run(kept.bound(MAVEN))
    assert (result.state, "not kept for later answers" in result.text) == ("resolved", not keeps)


PARENTED = pom("org.x:p:1").replace(
    b"</project>", b"<parent><groupId>org.y</groupId><artifactId>top</artifactId><version>1</version></parent></project>"
)
IMPORTING = pom("org.x:p:1").replace(
    b"</project>",
    b"<properties><v>3</v></properties><dependencyManagement><dependencies><dependency><groupId>org.y</groupId>"
    b"<artifactId>bom</artifactId><version>${v}</version><type>pom</type><scope>import</scope></dependency></dependencies>"
    b"</dependencyManagement></project>",
)


@pytest.mark.parametrize(
    ("gav", "origin", "text", "listed", "keeps"),
    [
        ("org.x:p:1", "central", None, False, True),
        ("org.x:p:1", "", None, False, False),  # mvn install
        ("org.x:p:1", None, None, False, False),  # put there by something that keeps no record
        ("org.x:p:1", "central", None, True, False),  # published over a fetched one, as Gradle does
        ("org.y:top:1", "", PARENTED, False, False),
        ("org.y:bom:3", "", IMPORTING, False, False),
        ("org.y:bom:2", "", IMPORTING, False, True),  # another version than it imports
        ("org.y:bom:2", "", IMPORTING.replace(b"<v>3</v>", b""), False, False),  # which one is not known
        ("org.x:unused:1", "", None, False, True),
    ],
)
def test_a_report_on_something_installed_here_is_not_kept(
    kept: Fake, gav: str, origin: str | None, text: bytes | None, listed: bool, keeps: bool
) -> None:
    if text is not None:
        stored(kept, "org.x:p:1", origin="central", pom_text=text)
    recipe = kept.bound(MAVEN)
    assert "not kept" not in kept.run(recipe).text  # nothing was installed yet
    stored(kept, gav, origin=origin)
    if listed:
        folder = kept.home / ".m2/repository/org/x/p"
        kept.put(folder / "maven-metadata-local.xml", "<metadata><version>1</version></metadata>")
    assert (kept.checks.report(recipe, lambda: None) is not None) is keeps  # the binding is the same: only this tells
    result = kept.run(kept.bound(MAVEN))
    assert (result.state, "not kept for later answers" in result.text) == ("resolved", not keeps)


def test_only_the_modules_own_poms_decide_whether_its_report_is_kept(kept: Fake) -> None:
    stored(kept, "org.y:bom:3", origin="")
    kept.put(kept.root / "tools/pom.xml", IMPORTING.replace(b"<artifactId>p<", b"<artifactId>tools<").decode())
    assert "not kept" not in kept.run(kept.bound(MAVEN)).text


def test_a_parent_of_the_workspace_that_was_installed_too_is_no_input(kept: Fake) -> None:
    stored(kept, "com.acme:top:1", origin="")
    parent = "<parent><groupId>com.acme</groupId><artifactId>top</artifactId><version>1</version></parent>"
    top = pom("com.acme:top:1").decode()
    kept.put(kept.root / "pom.xml", top)
    kept.put(kept.root / "sub/pom.xml", SKEWED.decode().replace("</project>", f"{parent}</project>"))
    assert "not kept" not in kept.run(kept.bound("maven-tree module=sub")).text
    stored(kept, "org.y:bom:3", origin="")
    bom = IMPORTING.decode().partition("</modelVersion>")[2].partition("<properties>")
    kept.put(kept.root / "pom.xml", top.replace("</project>", bom[1] + bom[2]))
    assert "not kept" in kept.run(kept.bound("maven-tree module=sub")).text  # its parent beside it imports that one


GRAPH = {
    "root": ":",
    "unresolved": 0,
    "changing": False,
    "nodes": [{"id": ":", "project": True, "causes": ["ROOT"]}, {"id": "org.x:p:1", "project": False, "causes": ["REQUESTED"]}],
    "edges": [{"from": ":", "to": "org.x:p:1", "module": "org.x:p", "requested": "1", "constraint": False}],
}


def test_a_neighbour_that_is_not_the_parent_leaves_the_repositorys(kept: Fake) -> None:
    kept.put(kept.root / "pom.xml", pom("org.example:top:1").decode())  # the same name and version in another group
    parent = "<parent><groupId>org.y</groupId><artifactId>top</artifactId><version>1</version></parent>"
    kept.put(kept.root / "sub/pom.xml", SKEWED.decode().replace("</project>", f"{parent}</project>"))
    assert "not kept" not in kept.run(kept.bound("maven-tree module=sub")).text
    stored(kept, "org.y:top:1", origin="")
    assert "not kept" in kept.run(kept.bound("maven-tree module=sub")).text


def test_a_version_folder_too_wide_to_look_through_is_not_relied_on(kept: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    stored(kept, "org.x:p:1", origin="central")
    recipe = kept.bound(MAVEN)
    assert "not kept" not in kept.run(recipe).text
    monkeypatch.setattr(dependency_native, "_MAX_VERSION_FILES", 1)
    assert "not kept" in kept.run(kept.bound(MAVEN)).text


@pytest.mark.parametrize("why", ["", "moving_inputs", "settings", "rule", "own rule", "distribution rule"])
def test_a_gradle_report_is_kept_only_when_its_build_inputs_cannot_change(kept: Fake, why: str) -> None:
    kept.put(kept.root / "settings.gradle", "")
    kept.put(kept.root / "build.gradle", "")
    kept.report = GRAPH
    if why == "settings":  # where mavenLocal() lies is not known; a build that does not use it can still be checked
        kept.put(kept.home / ".m2/settings.xml", "<settings><localRepository>${env.R}</localRepository></settings>")
    if why == "rule":  # a component metadata rule can call a released version changing
        kept.put(kept.root / "buildSrc/build.gradle", "dependencies { components.all { it.changing = true } }")
    if why == "distribution rule":
        kept.put(kept.tools / "gradle/init.d/company.gradle", "allprojects { dependencies { components.all { it.changing = true } } }")
    if why == "own rule":
        kept.put(kept.home / ".gradle/init.gradle", "allprojects { dependencies { components.all { setChanging(true) } } }")
    if why == "moving_inputs":  # what the host's own script leaves
        kept.during = lambda: Path(kept.runs[-1][0].scratch, "out", why).touch()
    result = kept.run(kept.bound(GRADLE))
    assert (result.state, "not kept" in result.text) == ("resolved", bool(why))


def test_a_late_or_cancelled_check_of_the_origins_keeps_nothing(kept: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    stored(kept, "org.x:p:1", origin="central", pom_text=IMPORTING.replace(b"<v>3</v>", b""))
    for version in range(20):
        stored(kept, f"org.y:bom:{version}", origin="central")
    recipe, now, real = kept.bound(MAVEN), [0.0], time.monotonic
    monkeypatch.setattr(time, "monotonic", lambda: real() + now[0])
    seen: list[str] = []
    ran: list[bool] = []  # the comparison before the start looks too, and is not what is slow here
    look = dependency_native._put_here

    def slow(folder: Path, version: str, check: Any) -> bool:
        if ran:
            seen.append(version)
            now[0] = 1000.0
        return look(folder, version, lambda: None)

    monkeypatch.setattr(dependency_native, "_put_here", slow)
    origins = kept.checks._made_here
    monkeypatch.setattr(kept.checks, "_made_here", lambda *args: ran.append(True) or origins(*args))
    result = kept.run(recipe)
    assert result.state == "resolved" and "no time left" in result.text and len(seen) == 1
    now[0] = 0.0
    ran.clear()
    with pytest.raises(CommandStopped) as stopped:
        kept.run(recipe, deadline=real() + 9000, cancelled=lambda: len(seen) > 1)
    assert stopped.value.outcome == "cancelled" and len(seen) == 2 and not kept.store.values  # type: ignore[attr-defined]


def test_a_damaged_or_unreachable_store_is_said_and_answers_nothing(rig: World, kept: Fake, caplog: pytest.LogCaptureFixture) -> None:
    kept.run(kept.bound(MAVEN))
    store: Store = kept.store  # type: ignore[attr-defined]
    ((key, whole),) = store.values.items()
    digest, _, body = whole.partition(":")
    swapped = body.replace("org.x:z:1", "org.x:z:9")
    unread = json.dumps({**json.loads(body), "graph": {"root": "x", "nodes": [], "edges": []}})
    damaged = (whole[:-5], f"{digest}:{swapped}", "", f"{hashlib.sha256(unread.encode()).hexdigest()}:{unread}")
    for value in damaged:
        store.values[key] = value
        caplog.clear()
        session = answers(rig, kept)
        for result in (
            session.inventory(phase="explicit"),
            session.why("org.x", "z", phase="explicit"),
            session.conflicts(phase="explicit"),
        ):
            assert "native" not in result.bases
            assert result.frontier[-1] == "a kept native report was not used: it is damaged"
        assert "a kept native report is damaged" in caplog.text
    store.values[key], store.down = whole, True
    down = answers(rig, kept).inventory(phase="explicit")
    assert "native" not in down.bases and down.frontier[-1] == "a kept native report was not used: the store could not be read"
    assert kept.run(kept.bound(MAVEN)).text == "resolved: 4 selected components; the report may not have been kept for later answers"
    store.down = False
    good = answers(rig, kept).inventory(phase="explicit")
    assert "native" in good.bases and good.frontier == ()


def test_a_damaged_or_unreachable_store_is_said_for_gradle_too(rig: World, kept: Fake, caplog: pytest.LogCaptureFixture) -> None:
    (kept.root / "pom.xml").unlink()
    workspace(kept.root, {"settings.gradle": b"rootProject.name = 'app'\n", **GRADLE_FILES})
    kept.store.down = True  # type: ignore[attr-defined]
    inventory = answers(rig, kept).inventory(phase="explicit")
    assert "native" not in inventory.bases
    assert "a kept native report was not used: the store could not be read" in inventory.frontier
    assert caplog.text.count("the native reports could not be read: ConnectionError") == 1  # not tried again for each configuration


def test_a_report_there_was_no_time_to_check_is_said(rig: World, kept: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    kept.run(kept.bound(MAVEN))

    def late(*_args: object) -> None:
        raise DependencyStop("dependency.deadline")

    session = answers(rig, kept)
    assert session.native is not None
    with monkeypatch.context() as patched:
        patched.setattr(session.native, "report", late)
        assert session.inventory(phase="explicit").frontier[-1] == "a kept native report was not used: there was no time to check it"
    assert "native" in session.inventory(phase="explicit").bases  # not remembered: a later question looks again


def test_a_tree_with_nothing_to_query_is_still_mavens_answer(rig: World, kept: Fake) -> None:
    kept.report = node("com.acme:skew:1", node("org.x:t:1", scope="test"), scope="")
    kept.run(kept.bound(MAVEN))
    advisories = answers(rig, kept).advisories(phase="explicit")
    assert advisories.bases == ("native",) and advisories.rows == ("Advisories (OSV): 0 matched, 0 no match. [basis: native]",)


def test_a_compile_keeps_no_report(kept: Fake) -> None:
    assert kept.run(kept.bound(BUILD)).state == "compiled"
    assert kept.store.values == {}  # type: ignore[attr-defined]


def test_the_approval_check_reads_again_what_a_native_answer_rests_on(rig: World, kept: Fake) -> None:
    kept.run(kept.bound(MAVEN))
    host = service(rig, kept.root, native=kept.checks)
    turn = host.turn(session_id="s", mode=ExecutionMode.AGENT)
    text, block = turn.run("why org.x:z")
    assert block is not None and "[basis: native]" in text
    turn.dispatched(planning_round=1, attempt=1, blocks=[block])
    bound, receipt = turn.binding()
    assert bound and receipt is not None and any("native report of" in line for line in turn.notices())
    turn.cancel()
    assert host.verify(receipt) is None
    assert service(rig, kept.root).verify(receipt) == "dependency.input_changed"  # a launch that cannot check it
    kept.run(kept.bound(MAVEN))
    assert host.verify(receipt) is None  # the same report made again
    kept.report = node("com.acme:skew:1", node("org.x:p:1", node("org.x:z:2")), node("org.x:q:1"), scope="")
    kept.run(kept.bound(MAVEN))
    assert host.verify(receipt) == "dependency.input_changed"  # the same inputs, and another answer
    kept.report = SKEW_TREE
    kept.run(kept.bound(MAVEN))
    assert host.verify(receipt) is None
    jar = kept.tools / "mvn/lib/maven-core-3.9.6.jar"
    times = jar.stat()
    jar.write_text("raj")  # the same size, and then the same time
    os.utime(jar, ns=(times.st_atime_ns, times.st_mtime_ns))
    assert host.verify(receipt) == "dependency.input_changed"
    jar.write_text("jar")
    assert host.verify(receipt) is None
    kept.put(kept.home / ".m2/settings.xml", "<settings/>")
    assert host.verify(receipt) == "dependency.input_changed"


@pytest.mark.parametrize("ecosystem", ["maven", "gradle"])
def test_a_report_of_a_later_workspace_does_not_answer_beside_an_older_estimate(rig: World, kept: Fake, ecosystem: str) -> None:
    line, changed = MAVEN, "pom.xml"
    if ecosystem == "gradle":
        (kept.root / "pom.xml").unlink()
        workspace(kept.root, {"settings.gradle": b"rootProject.name = 'app'\n", **GRADLE_FILES})
        kept.report, line, changed = _gradle(), GRADLE, "build.gradle"
    session = answers(rig, kept)
    session.estimate(None, phase="explicit")
    with open(kept.root / changed, "a", encoding="utf-8") as file:
        file.write("\n")
    kept.run(kept.bound(line))
    late = session.inventory(phase="explicit")
    assert "native" not in late.bases
    assert late.frontier[-1].endswith("not used: the workspace has changed since this answer's own files were read")
    assert "native" in answers(rig, kept).inventory(phase="explicit").bases


def test_the_budget_is_looked_at_before_the_store(kept: Fake) -> None:
    def spent() -> None:
        raise DependencyStop("dependency.deadline")

    kept.checks._store = SimpleNamespace(read=lambda _key: pytest.fail("read"))  # type: ignore[assignment]
    recipe = parse_recipe(("recipe", *MAVEN.split()))
    assert recipe is not None
    with pytest.raises(DependencyStop):
        kept.checks.report(recipe, spent)


def test_a_folder_no_recipe_can_name_still_has_its_estimate(rig: World, kept: Fake) -> None:
    modules = "<packaging>pom</packaging><modules><module>client sdk</module></modules></project>"
    kept.put(kept.root / "pom.xml", POM.replace("</project>", modules))
    kept.put(kept.root / "client sdk/pom.xml", SKEWED.decode())
    inventory = answers(rig, kept).inventory("client sdk", phase="explicit")
    assert inventory.status == "ok" and "native" not in inventory.bases


def test_a_report_for_a_configuration_no_lock_names_is_found(rig: World, kept: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    (kept.root / "pom.xml").unlink()
    workspace(kept.root, {"settings.gradle": b"rootProject.name = 'app'\n", **GRADLE_FILES})
    kept.report = _gradle()
    for name in ("integrationTestRuntimeClasspath", "zz"):
        kept.run(kept.bound(f"gradle-resolution module=. configuration={name}"))
    rows = answers(rig, kept).inventory(phase="explicit").rows
    assert "resolved org.x:a:1.0 in integrationTestRuntimeClasspath, zz [basis: native]" in rows
    monkeypatch.setattr("optimus.context.dependency_service.MAX_NATIVE_CONFIGURATIONS", 2)
    kept.run(kept.bound("gradle-resolution module=. configuration=another"))
    crowded = answers(rig, kept).inventory(phase="explicit")
    assert not any("integrationTest" in row for row in crowded.rows)
    said = "a kept native report was not used: 3 configurations have one, and only the latest 2 are checked"
    assert said in crowded.frontier
    kept.run(kept.bound("gradle-resolution module=. configuration=integrationTestRuntimeClasspath"))  # made again, it comes first
    assert any("integrationTest" in row for row in answers(rig, kept).inventory(phase="explicit").rows)
    kept.store.values = {key: "[" if value.startswith("[") else value for key, value in kept.store.values.items()}  # type: ignore[attr-defined]
    assert "native" not in answers(rig, kept).inventory(phase="explicit").bases


def test_matching_gradle_reports_answer_for_their_own_configurations(rig: World, kept: Fake) -> None:
    (kept.root / "pom.xml").unlink()
    workspace(kept.root, {"settings.gradle": b"rootProject.name = 'app'\n", **GRADLE_FILES})
    names = {":": True, ":lib": True, "org.x:a:1": False, "org.x:lib:2": False, "org.x:only-native:1": False, "org.x:b:1": False}
    causes = {"org.x:lib:2": ["CONFLICT_RESOLUTION", "REQUESTED"]}
    edges = [
        (":", ":lib", "", False),
        (":", "org.x:a:1", "1", False),
        (":lib", "org.x:lib:2", "2", False),
        ("org.x:a:1", "org.x:lib:2", "1", False),
        (":", "org.x:lib:2", "2", True),
        ("org.x:lib:2", "org.x:only-native:1", "1", False),
        ("org.x:only-native:1", "org.x:lib:2", "2", False),
        ("org.x:a:1", "org.x:b:1", "1", False),
    ]
    kept.report = {
        "root": ":",
        "unresolved": 0,
        "changing": False,
        "nodes": [{"id": name, "project": project, "causes": causes.get(name, ["REQUESTED"])} for name, project in names.items()],
        "edges": [
            dict(zip(("from", "to", "requested", "constraint"), edge, strict=True), module=edge[1].rpartition(":")[0]) for edge in edges
        ],
    }
    kept.run(kept.bound(GRADLE))
    session = answers(rig, kept)
    inventory = session.inventory(phase="explicit")
    assert "lock org.x:b:1 in runtimeClasspath [basis: lock]" in inventory.rows
    assert "resolved org.x:only-native:1 in runtimeClasspath [basis: native]" in inventory.rows
    needs = "another configuration needs its own approved Gradle resolution report"
    assert inventory.rows[-1] == f"graph unknown outside runtimeClasspath: {needs} [basis: native-only]"
    why = session.why("org.x", "lib", phase="explicit")
    assert why.rows == (
        "2 hops in runtimeClasspath: project : > project :lib > org.x:lib:2 [basis: native]",
        "2 hops in runtimeClasspath: project : > org.x:a:1 > org.x:lib:2 [basis: native]",
    )
    conflicts = session.conflicts(phase="explicit")
    chosen = "conflict org.x:lib in runtimeClasspath: requested 1, 2; winner 2 (conflict resolution, requested) [basis: native]"
    assert conflicts.rows == (chosen,)
    advisories = session.advisories(phase="explicit")
    assert "org.x:only-native:1: no_match [basis: native]" in advisories.rows
    assert "com.acme:internal:1: not_queried dependency.not_looked_up [basis: lock]" in advisories.rows  # private: never sent
    for result in (why, conflicts, advisories):
        assert result.status == "partial"
        assert f"graph coverage native for runtimeClasspath; unknown elsewhere: {needs}" in result.frontier
    assert session.diff("org.x", "a", "2", phase="explicit").reason == "dependency.native_report_required"


def test_a_classifier_is_its_own_component() -> None:
    tree = node("g:app:1", node("org.x:n:1"), node("org.x:n:1", classifier="linux"), node("org.x:w:1", type="war"), scope="")
    graph = maven_graph(json.dumps(tree).encode())
    assert [item.id for item in graph.nodes] == ["g:app:1", "org.x:n:1", "org.x:n:1||linux", "org.x:w:1|war|"]
    assert {item.variant for item in graph.nodes if item.key == ("org.x", "n")} == {("", ""), ("", "linux")}
    assert graph_from_json(json.loads(json.dumps(graph.as_json()))) == graph


def test_variants_selected_at_two_versions_are_both_the_winner() -> None:
    closure = SimpleNamespace(
        conflicts=[SimpleNamespace(key=("g", "a"), versions=("1", "2", "3"), paths=[])], frontier=(), notes=(), nodes=(), edges=()
    )
    graph = maven_graph(json.dumps(node("g:app:1", node("g:a:1"), node("g:a:2", classifier="linux"), scope="")).encode())
    result = maven_conflicts(closure, NativeReport("recipe", "b", "2026-12-22T00:00:00Z", graph))  # type: ignore[arg-type]
    assert "  winner 1, 2 (linux) [basis: native]" in result.rows
