"""Plan 12.18 Task 5, C1: which workspace files statically use what a dependency change alters."""

from __future__ import annotations

import time
import tracemalloc

import pytest

from context_engine import dependency_impact as di
from context_engine.archive_facts import ArchiveFacts


def facts(
    classes: dict[str, str] | None = None, properties: dict[str, tuple[str, str | None] | None] | None = None, nested: int = 0
) -> ArchiveFacts:
    """``{"org.x.A": "1"}``: a type and what its class file is (equal text: an equal file)."""
    packages: dict[str, dict[str, str]] = {}
    for name, digest in (classes or {}).items():
        package, _, leaf = name.rpartition(".")
        packages.setdefault(package, {})[leaf] = digest
    return ArchiveFacts(packages, properties or {}, "read" if properties is not None else "absent", nested, 0, 0)


def change(
    key: str, old: ArchiveFacts | None, new: ArchiveFacts | None, before: str | None = "1", after: str | None = "2"
) -> di.ArtifactChange:
    return di.ArtifactChange(key, before, after, old, new)


def java(path: str, *imports: str, package: str = "com.acme", module: str = "") -> di.SourceFile:
    return di.read_java(path, module, f"package {package};\n" + "".join(f"import {name};\n" for name in imports) + "class X {}\n")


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
    [
        "/*" * 500_000,
        "import " * 150_000,
        "/* */" * 200_000,
        "import a." + "b." * 300_000 + "C;",
        " . " * 300_000,
        "import a" + " " * 1_000_000 + "b;",
        "import a.b;" * 90_000,
        '"' * 1_000_001,
        '\\"' * 500_000,
        " package a" * 100_000,
        "''" * 800_000,
        "\\" * 1_000_000 + "\\u0041",
        '"""a' * 250_000,
    ],
    ids=[
        "open-comments",
        "imports",
        "comments",
        "long-name",
        "dots",
        "spaces",
        "many",
        "quotes",
        "escapes",
        "packages",
        "literals",
        "backslashes",
        "text-blocks",
    ],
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
    assert "impact: 1 imported type(s) or package(s) in 1 file(s) differ, perhaps not in their API: org.x.Diff [basis" in text
    assert "org.x.Same:" not in text and "java.util.List" not in text
    assert "1 imported type(s) keep the size and checksum of their class file in the compared artifacts" in text


def test_a_nested_static_or_wildcard_import_counts_for_its_outer_type_or_package() -> None:
    lib = change("org.x:lib", facts({"org.x.Outer": "1", "org.x.Keep": "1"}), facts({"org.x.Keep": "1"}))
    for name in ("org.x.Outer.Inner", "org.x.Outer.*", "static org.x.Outer.make", "static org.x.Outer.Inner.make"):
        assert "org.x.Outer: no longer in org.x:lib 2 (in 1); imported by A.java" in rows(lib, sources=(java("A.java", name),)), name
    wild = (java("A.java", "org.x.*"),)
    assert "org.x.*: 1 type(s) no longer in org.x:lib 2, 0 new, 0 with a differing class file; imported by A.java" in rows(
        lib, sources=wild
    )
    same = change("org.x:lib", facts({"org.x.A": "1"}), facts({"org.x.A": "1"}))
    assert "org.x.*" not in rows(same, sources=wild)


def test_a_package_two_artifacts_share_is_resolved_by_type_and_a_shared_type_is_ambiguous() -> None:
    one = change("org.x:one", facts({"org.x.A": "1", "org.x.Both": "1", "org.x.Lost": "1"}), facts({"org.x.Both": "1"}))
    two = change("org.x:two", facts({"org.x.B": "1", "org.x.Both": "1", "org.x.Lost": "1"}), facts({"org.x.B": "1", "org.x.Both": "2"}))
    impact = di.assess((one, two), (java("A.java", "org.x.A", "org.x.B", "org.x.Both", "org.x.Lost"),), ())
    text = "\n".join(di.impact_rows(impact))
    assert "org.x.A: no longer in org.x:one 2 (in 1); imported" in text and "org.x.B " not in text and "org.x.B:" not in text
    lost = "no longer in org.x:one 2 (in 1); no longer in org.x:two 2 (in 1)"
    assert f"org.x.Lost: ambiguous, provided by org.x:one and org.x:two; {lost}; imported by A.java" in text
    assert "differ, perhaps not in their API: org.x.Both (ambiguous)" in text
    (both,) = [use for use in impact.types if use.name == "org.x.Both"]
    assert both.what == "ambiguous, provided by org.x:one and org.x:two; class file differs in org.x:two 1 -> 2"


def test_a_type_that_moved_names_where_it_is_now() -> None:
    old = change("org.x:old", facts({"org.x.A": "1"}), None, after=None)
    new = change("org.x:new", None, facts({"org.x.A": "1"}), before=None)
    text = rows(old, new, sources=(java("A.java", "org.x.A"),))
    assert "org.x.A: no longer in org.x:old (gone from the estimate; in 1), now in org.x:new 2; imported by A.java" in text


def test_a_jar_that_could_not_be_read_never_makes_its_types_removed_or_unchanged() -> None:
    impact = di.assess((change("org.x:lib", facts({"org.x.A": "1"}), None),), (java("A.java", "org.x.A", "org.x.*"),), ())
    assert (impact.types, impact.unchanged, impact.undecided) == ((), 0, 2)
    text = "\n".join(di.impact_rows(impact))
    assert "2 used type(s) or propert(ies) belong to an artifact that was not read or read in part" in text
    assert "for the 0 compared artifact(s)" in text and "1 changed artifact(s) not compared" in text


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
    old = facts(properties={"a.b": ("warning", "a.c"), "z": None})
    new = facts(properties={"a.b": ("warning", "a.c"), "z": ("error", None)})
    impact = di.assess((change("org.x:auto", old, new),), (), (config("a.b=1\nz=1"),))
    assert [(use.name, use.what) for use in impact.properties] == [
        ("z", "deprecated (error)"),  # this change's own first
        ("a.b", "already deprecated (warning), replaced by a.c"),
    ]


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
    assert row.count(".java") == di.MAX_NAMED and f"and {9 - di.MAX_NAMED} more" in row


def test_tests_a_removed_type_reaches_are_listed_before_those_a_differing_one_does() -> None:
    sources = (
        java("src/test/java/A.java", "org.x.Diff"),
        java("src/test/java/B.java", "org.x.Diff", "org.x.Gone"),
        java("src/main/java/com/acme/M.java", "org.x.Gone"),
        java("src/test/java/C.java", "com.acme.M", package="com.other"),
    )
    impact = di.assess((LIB,), sources, ())
    assert [(test.path[-6:], test.why) for test in impact.tests] == [
        ("B.java", "imports org.x.Gone"),
        ("C.java", "imports com.acme.M"),
        ("A.java", "imports org.x.Diff"),
    ]


def test_rows_past_the_limit_are_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(di, "MAX_ROWS", 1)
    sources = (java("A.java", "org.x.Gone"), java("src/test/java/B.java", "org.x.Diff"), java("src/test/java/C.java", "org.x.Diff"))
    impact = di.assess((LIB,), sources, ())
    assert "impact: 1 more use(s) not listed" in "\n".join(di.impact_rows(impact))


def test_a_large_change_keeps_every_kind_of_row_and_its_limits_within_one_answer() -> None:
    """Between two releases most class files differ: they are one row, and the totals come first, so an 8 KiB answer keeps all."""
    old = {f"org.x.pkg{n % 20}.SomeRatherLongTypeName{n}": "1" for n in range(2000)}
    new = {name: "2" for name in list(old)[500:]}
    names = [f"spring.some.module.property-number-{n}" for n in range(300)]
    big = change("org.x:lib", facts(old, dict.fromkeys(names)), facts(new, {}))
    unread = change("org.x:other", None, None)
    kinds = [list(old)[at : at + 300] for at in (0, 500)]
    sources = tuple(
        java(f"src/{kind}/java/com/acme/web/LongFileName{n}.java", *(k[n] for k in kinds)) for kind in ("main", "test") for n in range(300)
    )
    configs = tuple(config("\n".join(f"{name}=1" for name in names), f"src/main/resources/application-p{n}.properties") for n in range(9))
    rows_ = di.impact_rows(di.assess((big, unread), sources, configs))
    assert sum(len(row.encode()) + 1 for row in rows_) < 6.5 * 1024  # an answer holds 8 KiB
    text = "\n".join(rows_)
    assert rows_[0].startswith("impact module .: 609 file(s)") and "1 changed artifact(s) not compared" in rows_[1]
    assert "300 imported type(s) or package(s) in 600 file(s) differ" in text
    assert text.count("no longer in org.x:lib") == text.count("set in ") == text.count("impact test ") == di.MAX_ROWS
    assert f"impact: {300 + 300 + 300 - 3 * di.MAX_ROWS} more use(s) not listed" in text


def test_the_answer_is_the_same_for_any_order_of_its_inputs_and_each_row_has_a_basis() -> None:
    sources = (java("b/B.java", "org.x.Gone", "org.x.Diff"), java("a/A.java", "org.x.Diff"), java("src/test/T.java", "org.x.Diff"))
    configs = (config("app.old-name=1", "b/application.properties"), config("app.wasOk=1", "a/application.properties"))
    one = di.impact_rows(di.assess((LIB, META), sources, configs))
    assert one == di.impact_rows(di.assess((META, LIB), sources[::-1], configs[::-1]))
    assert {row.rpartition("[basis: ")[2] for row in one} == {"published]", "declared]"}
    assert all(row.startswith("impact") for row in one)


def test_nothing_affected_is_said_with_what_was_looked_at() -> None:
    text = rows(LIB, sources=(java("A.java", "java.util.List"),), configs=(config("a=1"),))
    assert "no affected use was found in 2 file(s) for the 1 compared artifact(s)" in text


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


# what Fable's review of 9040cba found


def test_a_parent_key_is_not_a_property_the_file_sets() -> None:
    """Blocker 1: `spring.profiles` was reported for a file that sets only `spring.profiles.active`."""
    old = facts(properties={"spring.profiles": ("warning", "on-profile"), "spring.profiles.active": None, "logging.file": None})
    new = facts(properties={"spring.profiles.active": None, "logging.file": ("error", "logging.file.name"), "logging.file.name": None})
    text = "spring:\n  profiles:\n    active: dev\nlogging: {file: {name: a.log}}\nlist: [{a: 1}, {b: 2}]\nnone:\nempty: {}\nmany: [1, 2]\n"
    found = config(text, "application.yml")
    assert set(found.keys) == {"spring.profiles.active", "logging.file.name", "list.a", "list.b", "none", "empty", "many"}
    assert di.assess((change("org.x:auto", old, new),), (), (found,)).properties == ()


def test_a_key_below_a_published_property_is_said_to_be_below_it() -> None:
    """The metadata read here has no types, so a key under a published name may be a map entry or nothing: never `set`."""
    text = rows(META, configs=(config("app.map.own=1"),))
    assert "impact app.map: deprecated (warning); a key below it set in src/main/resources/application.properties" in text


@pytest.mark.parametrize("state", ["ambiguous", "too_large", "unreadable"])
def test_a_release_whose_metadata_was_not_read_decides_no_property(state: str) -> None:
    whole = facts(properties={"a.b": None})
    blind = ArchiveFacts({}, {}, state, 0, 0, 0)  # type: ignore[arg-type]
    configs = (config("a.b=1"),)
    impact = di.assess((change("org.x:lib", whole, blind),), (), configs)
    assert (impact.properties, impact.undecided) == ((), 1)
    assert di.gaps(change("org.x:lib", whole, blind)) == (f"org.x:lib 2: Spring metadata {state}",)
    assert di.gaps(change("org.x:lib", blind, whole)) == (f"org.x:lib 1: Spring metadata {state}",)
    assert di.gaps(change("org.x:lib", whole, facts())) == ()  # none in the JAR is an answer


def test_a_release_with_classes_that_were_not_read_never_loses_a_type() -> None:
    whole = facts({"org.x.A": "1", "org.x.B": "1"})
    for blind in (ArchiveFacts({"org.x": {"B": "2"}}, {}, "absent", 3, 0, 0), ArchiveFacts({"org.x": {"B": "2"}}, {}, "absent", 0, 40, 0)):
        one = change("org.x:lib", whole, blind)
        impact = di.assess((one,), (java("A.java", "org.x.A", "org.x.B", "org.x.*"),), ())
        assert [use.name for use in impact.types] == ["org.x.B"] and impact.undecided == 2
        assert len(di.gaps(one)) == 1


def test_a_type_that_is_gone_says_an_unread_artifact_may_now_hold_it() -> None:
    gone = change("org.x:old", facts({"org.x.A": "1"}), facts())
    text = rows(gone, change("org.x:new", None, None, before=None), sources=(java("A.java", "org.x.A"),))
    assert "org.x.A: no longer in org.x:old 2 (in 1) (1 changed artifact(s) not read may hold it); imported by A.java" in text


@pytest.mark.parametrize("key", ["[" * 80_000, "a" * 200_000, "a.b" * 60_000], ids=["brackets", "long", "dots"])
def test_a_hostile_configuration_key_is_left_out_in_linear_time(key: str) -> None:
    started = time.perf_counter()
    found = config(f"{key}=1\nok=1", "application.properties")
    di.assess((META,), (), (found,))
    assert time.perf_counter() - started < 2
    assert (found.keys, found.unread) == (("ok",), 1)


def test_imports_past_their_bounds_are_counted() -> None:
    many = di.read_java("A.java", "", "".join(f"import a.C{n};" for n in range(di.MAX_IMPORTS + 5)) + "import " + "b." * 400 + "C;")
    assert (len(many.imports), many.unread) == (di.MAX_IMPORTS, 6)


def test_the_comparison_stops_when_its_check_does() -> None:
    def stop() -> None:
        raise TimeoutError

    with pytest.raises(TimeoutError):
        di.assess((LIB,), (java("A.java", "org.x.Gone"),), (), check=stop)


# what Codex's first review of Task 5 found


@pytest.mark.parametrize(
    "before",
    [
        "@Uses({Gone.class}) ",
        '@Uses(value = "){ // /*", kind = \'"\') ',
        '@A @B(x = {1, 2}, y = @C({"{"}))\n',
        '@Doc(""" a "quoted" { import org.x.Text; """) ',
    ],
)
def test_a_package_annotation_does_not_end_the_header(before: str) -> None:
    found = di.read_java(
        "package-info.java", "", f"{before}package app; import org.x.Gone;\n@I({{X.class}}) class T {{ import org.x.Late; }}"
    )
    assert (found.package, found.imports, found.unread) == ("app", (("org.x.Gone", False),), 0)


def test_a_yaml_alias_is_charged_before_its_children_are_queued() -> None:
    """A wide sequence that holds itself last queued all its children again on every visit."""
    text = "a: &x [" + "1," * 5000 + "*x]"
    tracemalloc.start()
    try:
        assert di.read_config("application.yml", "", text) == "too_large"
        assert tracemalloc.get_traced_memory()[1] < 60 * 1024 * 1024
    finally:
        tracemalloc.stop()


def test_two_spellings_of_one_property_are_one_property() -> None:
    old, new = facts(properties={"spring.fooBar": None}), facts(properties={"spring.foo-bar": None})
    configs = (config("spring.foo-bar=1\nspring.fooBar=1"),)
    assert di.assess((change("org.x:auto", old, new),), (), configs).properties == ()
    deprecated = facts(properties={"spring.foo-bar": ("error", "spring.new")})
    (use,) = di.assess((change("org.x:auto", old, deprecated),), (), configs).properties
    assert (use.name, use.what) == ("spring.foo-bar", "deprecated (error), replaced by spring.new")
    mixed = facts(properties={"spring.foo-bar": None, "spring.fooBar": ("error", "spring.new")})
    (use,) = di.assess((change("org.x:auto", old, mixed),), (), configs).properties
    assert use.what == "listed with metadata that disagrees on its deprecation"
    (use,) = di.assess((change("org.x:auto", mixed, facts(properties={})),), (), configs).properties
    assert use.what == "no longer listed by the compared artifacts"


def test_a_wildcard_import_of_a_package_two_artifacts_share_is_ambiguous() -> None:
    one = change("org.x:one", facts({"org.x.A": "1"}), facts({}))
    two = change("org.x:two", facts({"org.x.B": "1"}), facts({"org.x.B": "1"}))
    text = rows(one, two, sources=(java("A.java", "org.x.*"),))
    assert "org.x.*: ambiguous, provided by org.x:one and org.x:two; 1 type(s) no longer in org.x:one 2" in text


def test_the_projects_files_are_ordered_by_the_listing_alone_and_bound_as_one_set() -> None:
    names = ["pom.xml", "web/pom.xml", "A.java", "web/src/B.java", "web/x/C.java", "web/application.yml", "K.kt", "readme.md"]
    files = di.project_files(names, 2, "web")
    assert files.names == ("web/application.yml", "web/src/B.java", "web/x/C.java", "A.java")
    assert (files.module("web/x/C.java"), files.module("A.java"), files.other, files.unlisted) == ("web", "", 1, 2)
    seen = dict.fromkeys(files.names, "1")
    assert di.project_files(reversed(names), 2, "web").digest(seen) == files.digest(seen)
    changed = [
        di.project_files([*names, "D.java"], 2, "web"),
        di.project_files([*names, "D.kt"], 2, "web"),
        di.project_files(names, 3, "web"),
    ]
    digests = {files.digest(seen), files.digest({**seen, "A.java": "2"}), files.digest({}), *(other.digest(seen) for other in changed)}
    assert len(digests) == 6


# what Codex's second review of Task 5 found


def test_a_long_key_shared_by_aliases_is_refused_before_its_paths_are_built() -> None:
    text = "a: {? &k " + "k" * 20_000 + " : 1, " + ", ".join(["? *k : 1"] * 5000) + "}"
    tracemalloc.start()
    try:
        assert di.read_config("application.yml", "", text) == "too_large"
        assert tracemalloc.get_traced_memory()[1] < 60 * 1024 * 1024
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize(
    "before",
    [
        '@Doc("""\n a \\""" ) { import org.x.Text; ""x \\\\""") ',  # an escaped delimiter, then an escaped backslash
        '@Doc("a\\u0022) ',  # Java reads the escape first: it closes the string
        '@Doc("a\\\\u0022) { ") ',  # an escaped backslash: no escape of a character
    ],
)
def test_a_literal_ends_where_java_ends_it(before: str) -> None:
    found = di.read_java("package-info.java", "", f"{before}package app; import org.x.Gone;")
    assert (found.package, found.imports, found.unread) == ("app", (("org.x.Gone", False),), 0)


def test_a_header_whose_literal_or_comment_never_closes_is_said() -> None:
    for text in ('import a.B; @X("', "import a.B; /* ", 'import a.B; @X("""a"'):
        found = di.read_java("A.java", "", text)
        assert (found.imports, found.unread) == ((("a.B", False),), 1), text
    assert di.read_java("A.java", "", "import a.B; // end").unread == 0


def test_a_type_or_package_a_second_artifact_now_has_too_is_said() -> None:
    core = change("org.x:core", facts({"lib.Foo": "1", "lib.Bar": "1"}), facts({"lib.Foo": "1", "lib.Bar": "1"}))
    two = change("org.x:two", facts({"org.two.T": "1"}), facts({"org.two.T": "1", "lib.Foo": "9"}))
    text = rows(core, two, sources=(java("A.java", "lib.Foo", "lib.*", "lib.Bar"),))
    assert "impact lib.Foo: now also in org.x:two 2; imported by A.java" in text
    assert "impact lib.*: the package is now also in org.x:two 2; imported by A.java" in text
    assert "lib.Bar" not in text and "no affected use" not in text


def test_a_type_that_only_the_new_release_has_may_come_from_a_jar_that_is_not_compared() -> None:
    """The import works today, so an artifact that does not change provides it."""
    two = change("org.x:two", facts({"org.two.T": "1"}), facts({"org.two.T": "1", "lib.Foo": "9"}))
    sources = (java("A.java", "lib.Foo", "lib.*"),)
    assert [(use.name, use.what) for use in di.assess((two,), sources, ()).types] == [
        ("lib.*", "the package is now also in org.x:two 2"),
        ("lib.Foo", "now also in org.x:two 2"),
    ]
    unread = change("org.x:one", None, facts({}))  # what it held before is not known, so it may simply have moved
    impact = di.assess((two, unread), sources, ())
    assert (impact.types, impact.undecided) == ((), 2)


def test_metadata_that_disagrees_with_itself_is_said() -> None:
    mixed = facts(properties={"app.key": ("mixed", None)})
    (use,) = di.assess((change("org.x:auto", facts(properties={"app.key": None}), mixed),), (), (config("app.key=1"),)).properties
    assert use.what == "listed with metadata that disagrees on its deprecation"


def test_a_new_pom_that_takes_over_a_projects_file_changes_what_is_bound() -> None:
    names = ["pom.xml", "a/A.java", "b/B.java"]
    files, moved, unmoved = (di.project_files([*names, *more], 0, "") for more in ([], ["b/pom.xml"], ["c/pom.xml"]))
    seen = dict.fromkeys(files.names, "1")
    assert files.names == moved.names and (files.module("b/B.java"), moved.module("b/B.java")) == ("", "b")
    assert moved.digest(seen) != files.digest(seen) == unmoved.digest(seen)


# what Codex's third review of Task 5 found


def test_a_provider_whose_old_release_was_not_read_is_not_called_new() -> None:
    core = change("org.x:core", facts({"lib.Foo": "1"}), facts({"lib.Foo": "1"}))
    unread, part = change("org.x:auto", None, facts({"lib.Foo": "9"})), change("org.x:auto", facts({}, nested=1), facts({"lib.Foo": "9"}))
    sources = (java("A.java", "lib.Foo", "lib.*"),)
    for auto in (unread, part):
        impact = di.assess((core, auto), sources, ())
        assert (impact.types, impact.undecided) == ((), 2)


def test_a_partial_comparison_never_says_that_nothing_is_affected() -> None:
    moved = change("org.x:lib", facts({"lib.Foo": "1"}), facts({}, nested=1))
    text = rows(moved, sources=(java("A.java", "lib.Foo"),))
    assert "no affected use was found in 1 file(s) for the 1 compared artifact(s)" in text and "is affected" not in text
    assert "1 used type(s) or propert(ies) belong to an artifact that was not read or read in part" in text


def test_a_wildcard_import_counts_the_types_its_package_gains() -> None:
    lib = change("org.x:lib", facts({"lib.Bar": "1"}), facts({"lib.Bar": "1", "lib.Foo": "1"}))
    (use,) = di.assess((lib,), (java("A.java", "lib.*", "another.*"),), ()).types
    assert (use.name, use.what, use.removed) == ("lib.*", "0 type(s) no longer in org.x:lib 2, 1 new, 0 with a differing class file", False)


def test_the_checks_run_while_imports_are_compared() -> None:
    calls: list[int] = []
    sources = tuple(java(f"A{n}.java", "org.x.Gone") for n in range(5))
    di.imported_groups(sources, {"org.x"}, lambda: calls.append(1))
    assert len(calls) == 5
    di.project_files(["A.java", "B.java"], 0, "").digest({}, lambda: calls.append(1))
    assert len(calls) == 7


def test_property_keys_follow_javas_continuations_and_escapes() -> None:
    text = "feature.\\\n   enabled=1\ra\\u002eb=1\r\nc\\ d=1\n# no \\\ne.f 1\ng.h:v \\\n  # not.a.key=1\nlast\\"
    assert config(text).keys == ("feature.enabled", "a.b", "c d", "e.f", "g.h", "last")


@pytest.mark.parametrize(("key", "found"), [("spring.config.import=file:db.properties", True), ("spring.config.name=x", False)])
def test_a_configuration_file_that_imports_others_is_known(key: str, found: bool) -> None:
    assert di.imports_config(config(key)) is found


def test_a_test_beside_a_class_of_another_module_is_not_listed() -> None:
    sources = (
        java("a/src/main/java/com/acme/M.java", "org.x.Gone", module="a"),
        java("a/src/test/java/com/acme/T.java", module="a"),
        java("b/src/test/java/com/acme/U.java", module="b"),
        java("c/src/test/java/com/other/V.java", "com.acme.M", package="com.other", module="c"),
    )
    assert {test.path for test in di.assess((LIB,), sources, (), "a").tests} == {
        "a/src/test/java/com/acme/T.java",
        "c/src/test/java/com/other/V.java",
    }


@pytest.mark.parametrize(
    "text", ["package app; // x\rimport a.B;\r", "package app; // x\\u000dimport a.B;", "package app; // x\r\nimport a.B;"]
)
def test_a_java_line_comment_ends_at_every_line_ending(text: str) -> None:
    found = di.read_java("A.java", "", text)
    assert (found.package, found.imports, found.unread) == ("app", (("a.B", False),), 0)


# what Codex's fourth review of Task 5 found


def test_what_a_partly_read_old_release_may_have_had_is_not_called_new() -> None:
    old, new = facts({"lib.Base": "1", "lib.Gone": "1"}, nested=1), facts({"lib.Base": "1", "lib.Foo": "1"})
    wild = (java("A.java", "lib.*"),)
    (use,) = di.assess((change("org.x:lib", old, new),), wild, ()).types
    assert use.what == "1 type(s) no longer in org.x:lib 2, 1 perhaps new, 0 with a differing class file"
    only = di.assess((change("org.x:lib", facts({"lib.Base": "1"}, nested=1), new),), wild, ())
    assert (only.types, only.undecided) == ((), 1)
    moved = (change("org.x:core", facts({"lib.Foo": "1"}), facts({})), change("org.x:auto", None, facts({"lib.Foo": "9"})))
    (use,) = di.assess(moved, (java("A.java", "lib.Foo"),), ()).types
    assert use.what == (
        "no longer in org.x:core 2 (in 1), now in org.x:auto 2 (perhaps there before too: that release was not read in full)"
    )


def test_a_third_provider_does_not_hide_that_two_already_share_the_type() -> None:
    one, two = (change(f"org.x:{name}", facts({"lib.Foo": "1"}), facts({"lib.Foo": "1"})) for name in ("one", "two"))
    three = change("org.x:three", facts({}), facts({"lib.Foo": "9"}))
    (use,) = di.assess((one, two, three), (java("A.java", "lib.Foo"),), ()).types
    assert (use.what, use.removed) == ("ambiguous, provided by org.x:one and org.x:two; now also in org.x:three 2", True)


# the minors of Codex's fifth review of Task 5


def test_a_wildcard_row_keeps_the_ambiguity_and_every_perhaps() -> None:
    wild = (java("A.java", "lib.*"),)
    one, two = (change(f"org.x:{name}", facts({f"lib.{name}": "1"}), facts({f"lib.{name}": "1"})) for name in ("one", "two"))
    three = change("org.x:three", facts({}), facts({"lib.Foo": "9"}))
    (use,) = di.assess((one, two, three), wild, ()).types
    assert use.what == "ambiguous, provided by org.x:one and org.x:two; the package is now also in org.x:three 2"
    part = change("org.x:part", facts({"lib.Base": "1"}, nested=1), facts({"lib.Base": "1", "lib.Foo": "1"}))
    drops = change("org.x:drops", facts({"lib.Gone": "1", "lib.Kept": "1"}), facts({"lib.Kept": "1"}))
    (use,) = di.assess((part, drops), wild, ()).types
    assert "0 type(s) no longer in org.x:part 2, 1 perhaps new, 0 with" in use.what and "1 type(s) no longer in org.x:drops 2" in use.what
