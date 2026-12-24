"""Plan 12.18 Task 7: the closed form that asks for a native dependency check, `TEST recipe <name> key=value ...`.

A recipe names one host-owned command and a few strict values; it is never a command line. The host builds the arguments, and the
binding it adds before approval says exactly what will run on what."""

from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass
from typing import Final

KEYWORD: Final = "recipe"
MAVEN_TREE: Final = "maven-tree"
GRADLE_RESOLUTION: Final = "gradle-resolution"
COMPILE: Final = "compile"
UV_IMPORT: Final = "uv-import"

SELECTORS: Final = {
    MAVEN_TREE: ("module",),
    GRADLE_RESOLUTION: ("module", "configuration"),
    COMPILE: ("module",),
    UV_IMPORT: ("module", "import"),
}
_SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
_VALUE: Final = {
    "module": re.compile(rf"\.|{_SEGMENT}(?:/{_SEGMENT})*"),
    "configuration": re.compile(r"[A-Za-z_][A-Za-z0-9_]*"),
    "import": re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*"),
}
TREE_PLUGIN: Final = "org.apache.maven.plugins:maven-dependency-plugin:3.11.0"
_BINDING = re.compile(r"[0-9a-f]{64}")
_MAX_VALUE: Final = 200


@dataclass(frozen=True)
class Recipe:
    name: str
    selectors: tuple[tuple[str, str], ...]
    binding: str | None = None

    def __getitem__(self, key: str) -> str:
        return dict(self.selectors)[key]

    @property
    def command(self) -> tuple[str, ...]:
        bound = () if self.binding is None else (f"binding={self.binding}",)
        return (KEYWORD, self.name, *(f"{key}={value}" for key, value in self.selectors), *bound)


def parse_recipe(command: tuple[str, ...]) -> Recipe | None:
    """The recipe a TEST's tokens spell exactly, one spelling each, or None."""
    if len(command) < 2 or command[0] != KEYWORD or (keys := SELECTORS.get(command[1])) is None:
        return None
    binding = None
    tokens = command[2:]
    if len(tokens) == len(keys) + 1 and tokens[-1].startswith("binding="):
        binding, tokens = tokens[-1].removeprefix("binding="), tokens[:-1]
        if not _BINDING.fullmatch(binding):
            return None
    if len(tokens) != len(keys):
        return None
    selectors = []
    for key, token in zip(keys, tokens, strict=True):
        value = token.removeprefix(f"{key}=")
        if value == token or len(value) > _MAX_VALUE or not _VALUE[key].fullmatch(value):
            return None
        if key == "module" and value != "." and ntpath.isreserved(value):  # a device name, or a trailing dot
            return None
        selectors.append((key, value))
    return Recipe(command[1], tuple(selectors), binding)


@dataclass(frozen=True)
class Invocation:
    """Everything one recipe's command line is built from. The guard admits a recipe's command only when it is exactly `argv`, so no
    other text can reach a process this way. `scratch` is the run's own folder: `work` (the copy), `repo` and `home` (Maven's
    repository and Gradle's user home for this run alone), `host` (the host's own files),
    `out`, `tmp` and `cache`."""

    recipe: Recipe
    program: str  # the JDK's java, or uv
    tool: str  # the Maven or Gradle home, or the virtual environment's interpreter
    entry: str  # the launcher JAR; empty for uv
    home: str
    root: str  # the build's root folder in the workspace, "." for the workspace itself
    scratch: str
    repository: bool = True  # False when it is not known where the person's lies: Gradle then finds it itself

    @property
    def cwd(self) -> str:
        if self.recipe.name == UV_IMPORT:
            return f"{self.scratch}/temp"  # nothing of the workspace is importable from here
        return f"{self.scratch}/work" if self.root == "." else f"{self.scratch}/work/{self.root}"

    @property
    def argv(self) -> tuple[str, ...]:
        home = self.home if self.recipe.name == GRADLE_RESOLUTION else f"{self.scratch}/home"  # Maven's is an empty one
        module, java = self.recipe["module"], (self.program, f"-Djava.io.tmpdir={self.scratch}/temp", f"-Duser.home={home}")
        below = module if self.root == "." else (module.removeprefix(self.root).removeprefix("/") or ".")
        folder = self.cwd if below == "." else f"{self.cwd}/{below}"
        maven = (
            *java,
            "-classpath",
            self.entry,
            f"-Dclassworlds.conf={self.tool}/bin/m2.conf",
            f"-Dmaven.home={self.tool}",
            f"-Dmaven.multiModuleProjectDirectory={self.cwd}",
            "org.codehaus.plexus.classworlds.launcher.Launcher",
            "--offline",
            "--batch-mode",
            f"-Dmaven.repo.local={self.scratch}/repo",
            "--settings",
            f"{self.scratch}/host/settings.xml",
            "--toolchains",
            f"{self.scratch}/host/toolchains.xml",
            f"-Dsettings.security={self.scratch}/host/none",  # it can lead to another file, and no password is needed offline
        )
        if self.recipe.name == MAVEN_TREE:
            report = ("-DoutputType=json", f"-DoutputFile={self.scratch}/out/report.json")
            return (*maven, "--debug", "--non-recursive", "--file", f"{folder}/pom.xml", f"{TREE_PLUGIN}:tree", *report)
        if self.recipe.name == COMPILE:
            chosen = () if below == "." else ("--projects", below, "--also-make")
            return (*maven, "--file", f"{self.cwd}/pom.xml", *chosen, "compile")
        if self.recipe.name == GRADLE_RESOLUTION:
            return (
                *java,
                *([f"-Dmaven.repo.local={self.scratch}/repo"] if self.repository else []),
                f"-Doptimus.report={self.scratch}/out/report.json",
                f"-Doptimus.module={folder}",
                f"-Doptimus.configuration={self.recipe['configuration']}",
                "-classpath",
                self.entry,
                "org.gradle.launcher.GradleMain",
                "--offline",
                "--no-daemon",
                "--no-configuration-cache",
                f"-Dorg.gradle.java.home={self.program.rsplit('/', 2)[0]}",  # over whatever a properties file says
                # nor their JVM arguments, which can load code before the host's script is read
                "-Dorg.gradle.jvmargs=-Xmx2g",
                "-Pkotlin.daemon.jvmargs=-Xmx2g",
                # no JDK but this one: any other would not be bound. Gradle before 9 takes these as project properties only
                *(
                    f"-{kind}org.gradle.java.installations.{setting}"
                    for kind in "DP"
                    for setting in ("auto-detect=false", "auto-download=false", "paths=", "fromEnv=")
                ),
                "--project-cache-dir",
                f"{self.scratch}/cache",
                "--init-script",
                f"{self.scratch}/host/report.init.gradle",
                "optimusResolution",
            )
        return (
            self.program,
            "run",
            "--offline",
            "--no-sync",
            "--no-project",
            "--no-config",
            "--no-env-file",
            "--python",
            f"{self.scratch}/host/venv/{'/'.join(self.tool.rsplit('/', 2)[1:])}",  # uv starts it, to learn its version
            self.tool,
            "-S",  # nothing of the environment runs before the host's program
            f"{self.scratch}/host/import_check.py",
            self.recipe["import"],
            f"{self.scratch}/host/lock.json",
            f"{self.scratch}/out/report.json",
        )
