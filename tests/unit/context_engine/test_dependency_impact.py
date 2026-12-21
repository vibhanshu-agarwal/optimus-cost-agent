"""Plan 12.18 Task 5, C1: which workspace files statically use what a dependency change alters."""

from __future__ import annotations

import time

import pytest

from context_engine import dependency_impact as di
from context_engine.archive_facts import ArchiveFacts


def facts(classes: dict[str, str] | None = None, properties: dict[str, tuple[str, str | None] | None] | None = None) -> ArchiveFacts:
    """``{"org.x.A": "1"}``: a type and what its class file is (equal text: an equal file)."""
    packages: dict[str, dict[str, str]] = {}
    for name, digest in (classes or {}).items():
        package, _, leaf = name.rpartition(".")
        packages.setdefault(package, {})[leaf] = digest
    return ArchiveFacts(packages, properties or {}, "read" if properties is not None else "absent", 0, 0, 0)


def change(
    key: str, old: ArchiveFacts | None, new: ArchiveFacts | None, before: str | None = "1", after: str | None = "2"
) -> di.ArtifactChange:
    return di.ArtifactChange(key, before, after, old, new)


def java(path: str, *imports: str, package: str = "com.acme") -> di.SourceFile:
    return di.read_java(path, "", f"package {package};\n" + "".join(f"import {name};\n" for name in imports) + "class X {}\n")


def rows(*changes: di.ArtifactChange, sources: tuple[di.SourceFile, ...] = (), configs: tuple[di.ConfigFile, ...] = ()) -> str:
    return "\n".join(di.impact_rows(di.assess(changes, sources, configs)))


LIB = change(
    "org.x:lib",
    facts({"org.x.Gone": "1", "org.x.Same": "1", "org.x.Diff": "1"}),
    facts({"org.x.Same": "1", "org.x.Diff": "2", "org.x.New": "1"}),
)


# reading a source file


def test_imports_are_read_before_the_first_type_and_never_from_comments() -> None:
    text = (
        "/* import org.x.Commented; */\n// import org.x.Line;\npackage com . acme ;\n"
        "import org.x.A; import static org.x.B.method;\nimport org.x.sub.*;\nimport static org.x.C.*;\n"
        "import /* why */ org.x.D;\nimport module java.base;\n"
        'public class T { String s = "import org.x.Text;"; }\nimport org.x.Late;\n'
    )
    found = di.read_java("src/main/java/com/acme/T.java", "", text)
    assert (found.package, found.type_name, found.test) == ("com.acme", "com.acme.T", False)
    assert found.imports == (("org.x.A", False), ("org.x.B.method", False), ("org.x.sub", True), ("org.x.C", True), ("org.x.D", False))
    assert found.unread == 1  # the module import
    assert di.read_java("a/T.java", "", "class T {}").type_name == "T"


@pytest.mark.parametrize(
    "text",
    ["/*" * 500_000, "import " * 150_000, "/* */" * 200_000, "import a." + "b." * 300_000 + "C;", " . " * 300_000],
    ids=["open-comments", "imports", "comments", "long-name", "dots"],
)
def test_a_hostile_source_file_is_read_in_linear_time(text: str) -> None:
    started = time.perf_counter()
    di.assess((LIB,), (di.read_java("T.java", "", text),), ())
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    ("path", "test"),
    [
        ("src/test/java/A.java", True),
        ("core/src/integrationTest/java/A.java", True),
        ("src/testFixtures/java/A.java", True),
        ("src/main/java/test/A.java", False),
        ("test/A.java", False),
    ],
)
def test_test_membership_follows_the_source_set_folder(path: str, test: bool) -> None:
    assert di.read_java(path, "", "").test is test


# types


def test_a_removed_a_differing_and_an_unaffected_import_are_told_apart() -> None:
    text = rows(LIB, sources=(java("src/main/java/com/acme/A.java", "org.x.Gone", "org.x.Same", "org.x.Diff", "java.util.List"),))
    assert "org.x.Gone: no longer in org.x:lib 2 (in 1); imported by src/main/java/com/acme/A.java" in text
    assert "org.x.Diff: class file differs in org.x:lib 1 -> 2; imported by src/main/java/com/acme/A.java" in text
    assert "org.x.Same:" not in text and "java.util.List" not in text
    assert "1 imported type(s) of the compared artifacts are unchanged" in text


def test_a_nested_static_or_wildcard_import_counts_for_its_outer_type_or_package() -> None:
    lib = change("org.x:lib", facts({"org.x.Outer": "1", "org.x.Keep": "1"}), facts({"org.x.Keep": "1"}))
    for name in ("org.x.Outer.Inner", "org.x.Outer.*", "static org.x.Outer.make", "static org.x.Outer.Inner.make"):
        assert "org.x.Outer: no longer in org.x:lib 2 (in 1); imported by A.java" in rows(lib, sources=(java("A.java", name),)), name
    wild = (java("A.java", "org.x.*"),)
    assert "org.x.*: 1 type(s) no longer in org.x:lib 2, 0 with a differing class file; imported by A.java" in rows(lib, sources=wild)
    same = change("org.x:lib", facts({"org.x.A": "1"}), facts({"org.x.A": "1"}))
    assert "org.x.*" not in rows(same, sources=wild)


def test_a_package_two_artifacts_share_is_resolved_by_type_and_a_shared_type_is_ambiguous() -> None:
    one = change("org.x:one", facts({"org.x.A": "1", "org.x.Both": "1"}), facts({"org.x.Both": "1"}))
    two = change("org.x:two", facts({"org.x.B": "1", "org.x.Both": "1"}), facts({"org.x.B": "1", "org.x.Both": "2"}))
    text = rows(one, two, sources=(java("A.java", "org.x.A", "org.x.B", "org.x.Both"),))
    assert "org.x.A: no longer in org.x:one 2 (in 1); imported" in text and "org.x.B:" not in text
    assert "org.x.Both: ambiguous, provided by org.x:one and org.x:two; class file differs in org.x:two 1 -> 2; imported by A.java" in text


def test_a_type_that_moved_names_where_it_is_now() -> None:
    old = change("org.x:old", facts({"org.x.A": "1"}), None, after=None)
    new = change("org.x:new", None, facts({"org.x.A": "1"}), before=None)
    text = rows(old, new, sources=(java("A.java", "org.x.A"),))
    assert "org.x.A: no longer in org.x:old (removed; in 1), now in org.x:new 2; imported by A.java" in text


def test_a_jar_that_could_not_be_read_never_makes_its_types_removed_or_unchanged() -> None:
    impact = di.assess((change("org.x:lib", facts({"org.x.A": "1"}), None),), (java("A.java", "org.x.A", "org.x.*"),), ())
    assert (impact.types, impact.unchanged, impact.undecided) == ((), 0, 2)
    text = "\n".join(di.impact_rows(impact))
    assert "2 used type(s) or propert(ies) belong to an artifact that was not compared" in text
    assert "affected by the 0 compared artifact(s)" in text and "1 changed artifact(s) not compared" in text


# tests


def test_tests_are_listed_when_they_import_a_changed_type_or_a_class_that_does() -> None:
    sources = (
        java("src/main/java/com/acme/Direct.java", "org.x.Gone"),
        java("src/main/java/com/acme/Far.java", "com.acme.Direct"),
        java("src/test/java/com/acme/DirectTest.java"),
        java("src/test/java/com/other/ImportsTest.java", "com.acme.Direct.Inner", package="com.other"),
        java("src/test/java/com/other/WildTest.java", "com.acme.*", package="com.other"),
        java("src/test/java/com/other/LibTest.java", "org.x.Gone", package="com.other"),
        java("src/test/java/com/other/FreeTest.java", "com.acme.Far", package="com.other"),
    )
    text = rows(LIB, sources=sources)
    assert "test src/test/java/com/other/LibTest.java: imports org.x.Gone" in text
    assert "test src/test/java/com/other/ImportsTest.java: imports com.acme.Direct" in text
    assert "test src/test/java/com/other/WildTest.java: imports com.acme.*, which holds com.acme.Direct" in text
    assert "test src/test/java/com/acme/DirectTest.java: same package as com.acme.Direct" in text
    assert "FreeTest" not in text  # two steps away: beyond what is claimed


# configuration


def config(text: str, path: str = "src/main/resources/application.properties") -> di.ConfigFile:
    found = di.read_config(path, "", text)
    assert isinstance(found, di.ConfigFile), found
    return found


META = change(
    "org.x:auto",
    facts(properties={"app.old-name": None, "app.fine": None, "app.was-ok": None, "app.map": None}),
    facts(
        properties={"app.fine": None, "app.was-ok": ("warning", "app.now-this"), "app.gone": ("error", None), "app.map": ("warning", None)}
    ),
)


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("application.properties", "app.old-name=s3cret-value\napp.wasOk = x\napp.fine=1\n"),
        ("application-dev.yml", "app:\n  old-name: s3cret-value\n  was_ok: x\n  fine: 1\n"),
        ("bootstrap.yaml", "app.old-name: s3cret-value\n---\napp:\n  WAS-OK: [1, 2]\n  fine: ~\n"),
    ],
)
def test_removed_and_deprecated_properties_are_matched_in_relaxed_form_without_their_values(name: str, text: str) -> None:
    out = rows(META, configs=(config(text, name),))
    assert f"app.old-name: no longer listed by the compared artifacts; set in {name}" in out
    assert f"app.was-ok: deprecated (warning), replaced by app.now-this; set in {name}" in out
    assert "app.fine:" not in out and "s3cret" not in out and "app.gone" not in out


def test_a_property_deprecated_before_the_change_is_said_to_be_already_so() -> None:
    held = facts(properties={"a.b": ("warning", "a.c")})
    text = rows(change("org.x:auto", held, held), configs=(config("a.b=1"),))
    assert "impact a.b: already deprecated (warning), replaced by a.c; set in" in text


def test_a_key_below_a_map_property_shows_only_the_published_name() -> None:
    out = rows(META, configs=(config("app.map.com.acme.secret-project=1\napp.map[com.acme.other]=2\n"),))
    assert "app.map: deprecated (warning); set in src/main/resources/application.properties" in out
    assert "acme" not in out


def test_a_property_that_moved_is_not_removed_and_an_unread_jar_is_said_where_it_could_hold_it() -> None:
    old = change("org.x:one", facts(properties={"a.b": None}), facts(properties={}))
    new = change("org.x:two", None, facts(properties={"a.b": None}), before=None)
    configs = (config("a.b=1"),)
    assert "impact a.b:" in rows(old, configs=configs) and "impact a.b:" not in rows(old, new, configs=configs)
    unread = change("org.x:two", None, None, before=None)
    said = "no longer listed by the compared artifacts (1 changed artifact(s) not read may list it); set in"
    assert said in rows(old, unread, configs=configs)
    impact = di.assess((change("org.x:one", facts(properties={"a.b": None}), None),), (), configs)  # its own new JAR was not read
    assert (impact.properties, impact.undecided) == ((), 1)


_ALIASES = "a: &a {b: 1}\n" + "".join(f"{n}: &{n} [{','.join([f'*{p}'] * 8)}]\n" for p, n in zip("acdefg", "cdefgh", strict=True))


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("a: [", "unreadable"),
        ("[" * 5000, "unreadable"),
        ("&a [*a, *a]", "too_large"),
        (_ALIASES, "too_large"),
        ("x" * (di.MAX_CONFIG_CHARS + 1), "too_large"),
        ("a: \x00", "unreadable"),
    ],
    ids=["cut", "deep", "cycle", "aliases", "long", "control"],
)
def test_a_yaml_file_that_cannot_be_read_within_its_bounds_is_a_reason(text: str, reason: str) -> None:
    assert di.read_config("application.yml", "", text) == reason


def test_property_files_follow_javas_line_rules() -> None:
    text = "# a.x=1\n! a.y=1\n  a.one : v\na.two v\na.three=long \\\n  a.hidden=1\na\\:b=1\n=novalue\na.last"
    assert config(text).keys == ("a.one", "a.two", "a.three", "a:b", "a.last")


@pytest.mark.parametrize(
    ("path", "found"),
    [
        ("application.yml", True),
        ("src/main/resources/application-prod.yaml", True),
        ("config/bootstrap.properties", True),
        ("src/main/resources/messages.properties", False),
        ("applications.yml", False),
        ("application.json", False),
    ],
)
def test_only_spring_configuration_files_are_read(path: str, found: bool) -> None:
    assert di.is_config(path) is found


# the answer


def test_a_row_names_a_few_files_and_counts_the_rest() -> None:
    impact = di.assess((LIB,), tuple(java(f"src/main/java/com/acme/C{n}.java", "org.x.Gone") for n in range(9)), ())
    (row,) = [row for row in di.impact_rows(impact) if "org.x.Gone" in row]
    assert row.count(".java") == di.MAX_FILES and f"and {9 - di.MAX_FILES} more" in row
    assert di.named_files(impact) == {f"src/main/java/com/acme/C{n}.java" for n in range(di.MAX_FILES)}


def test_rows_past_the_limit_are_counted_and_not_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(di, "MAX_ROWS", 1)
    sources = (java("A.java", "org.x.Gone"), java("src/test/java/B.java", "org.x.Diff"), java("src/test/java/C.java", "org.x.Diff"))
    impact = di.assess((LIB,), sources, ())
    assert "impact: 1 more use(s) not listed" in "\n".join(di.impact_rows(impact))
    assert di.named_files(impact) == {"A.java", "src/test/java/B.java", "src/test/java/C.java"}  # C is named by the type's own row


def test_the_answer_is_the_same_for_any_order_of_its_inputs_and_each_row_has_a_basis() -> None:
    sources = (java("b/B.java", "org.x.Gone", "org.x.Diff"), java("a/A.java", "org.x.Diff"), java("src/test/T.java", "org.x.Diff"))
    configs = (config("app.old-name=1", "b/application.properties"), config("app.wasOk=1", "a/application.properties"))
    one = di.impact_rows(di.assess((LIB, META), sources, configs))
    assert one == di.impact_rows(di.assess((META, LIB), sources[::-1], configs[::-1]))
    assert {row.rpartition("[basis: ")[2] for row in one} == {"published]", "declared]"}
    assert all(row.startswith("impact") for row in one)


def test_nothing_affected_is_said_with_what_was_looked_at() -> None:
    text = rows(LIB, sources=(java("A.java", "java.util.List"),), configs=(config("a=1"),))
    assert "no import or configured property of 2 file(s) is affected by the 1 compared artifact(s)" in text


def test_the_selected_modules_files_come_first_and_another_modules_are_said_apart() -> None:
    sources = (
        di.read_java("api/src/main/java/A.java", "api", "import org.x.Gone;"),
        di.read_java("web/src/main/java/W.java", "web", "import org.x.Gone;"),
        di.read_java("web/src/test/java/WTest.java", "web", "import org.x.Gone;"),
        di.read_java("free/F.java", "free", ""),
    )
    text = "\n".join(di.impact_rows(di.assess((LIB,), sources, (), "web")))
    assert "imported by web/src/main/java/W.java, web/src/test/java/WTest.java, api/src/main/java/A.java" in text
    assert "impact module web: 2 file(s) use what changes or test it [basis" in text
    assert "impact module api: 1 file(s) use what changes or test it; this module's own dependencies were not estimated" in text
    assert "impact module free" not in text
