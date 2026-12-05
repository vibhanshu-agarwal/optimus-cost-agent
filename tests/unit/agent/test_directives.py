import pytest

from optimus.agent.directives import AgentDirectiveParseError, parse_agent_plan


def test_parse_agent_plan_accepts_read_write_and_test_directives():
    directives = parse_agent_plan("READ src/example.py\nWRITE src/example.py\ncontent\nTEST pytest tests/unit -q")

    assert directives.read_paths == ("src/example.py",)
    assert directives.write.path == "src/example.py"
    assert directives.tests == (("pytest", "tests/unit", "-q"),)


def test_parse_agent_plan_accepts_bulleted_read_directive():
    directives = parse_agent_plan("- READ example.py\n")

    assert directives.read_paths == ("example.py",)
    assert directives.write is None
    assert directives.tests == ()


def test_parse_agent_plan_accepts_star_bulleted_read_directive():
    directives = parse_agent_plan("* READ example.py\n")

    assert directives.read_paths == ("example.py",)


def test_parse_agent_plan_accepts_markdown_code_fence_wrapper():
    directives = parse_agent_plan("```\nREAD example.py\n```")

    assert directives.read_paths == ("example.py",)


def test_parse_agent_plan_accepts_fenced_plan_with_write_and_test():
    plan = """```markdown
- READ example.py
WRITE calculator.py
def add(a, b):
    return a + b
TEST pytest tests/unit -q
```"""
    directives = parse_agent_plan(plan)

    assert directives.read_paths == ("example.py",)
    assert directives.write is not None
    assert directives.write.path == "calculator.py"
    assert "def add(a, b):" in directives.write.content
    assert directives.tests == (("pytest", "tests/unit", "-q"),)


def test_parse_agent_plan_rejects_second_write_directive():
    plan = "WRITE first.py\ncontent\nWRITE second.py\nmore content\n"
    with pytest.raises(AgentDirectiveParseError, match="multiple WRITE directives are not supported"):
        parse_agent_plan(plan)


def test_parse_agent_plan_rejects_unparseable_text():
    with pytest.raises(AgentDirectiveParseError, match="no valid agent directives"):
        parse_agent_plan("Here is what I would do in prose.")


def test_parse_agent_plan_rejects_unsafe_test_directive():
    with pytest.raises(AgentDirectiveParseError, match="unsafe TEST directive"):
        parse_agent_plan("TEST python -c print(1)")


@pytest.mark.parametrize(
    "plan_text",
    (
        "TEST python -m pytest tests/unit",
        "TEST pytest ../outside -q",
        "TEST pytest tests/unit; rm -rf .",
        "TEST pytest C:/repo/tests",
        "TEST pytest tests/unit && pytest tests/integration",
    ),
)
def test_test_directive_rejects_non_pytest_or_unsafe_tokens(plan_text):
    with pytest.raises(AgentDirectiveParseError, match="unsafe TEST directive"):
        parse_agent_plan(plan_text)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ('"New folder/test_a.py"', ("New folder/test_a.py",)),
        ('-- "New  folder/test_a.py::test_a[param]"', ("--", "New  folder/test_a.py::test_a[param]")),
        ('--rootdir "New folder" tests/test_a.py', ("--rootdir", "New folder", "tests/test_a.py")),
        ('-qc "New folder/pytest.ini"', ("-qc", "New folder/pytest.ini")),
    ],
)
def test_test_directive_reads_a_quoted_spaced_path_as_one_argument(arguments, expected):
    assert parse_agent_plan(f"TEST pytest {arguments}").tests == (("pytest", *expected),)


@pytest.mark.parametrize(
    "arguments",
    [
        '"New folder/test_a.py',
        '"New folder/test_a.py"extra.py',
        '"New folder/test_a.py""Other folder/test_b.py"',
        '"New folder /test_a.py"',
        '"New folder/test_a.py "',
        '"New \tfolder/test_a.py"',
        '-k "one or two""New folder/test_a.py"',
        '"-New folder/test_a.py"',
        '"tests\\..\\New folder\\test_a.py"',
        '"tests/test_a.py"',
    ],
)
def test_test_directive_rejects_malformed_quoted_paths(arguments):
    with pytest.raises(AgentDirectiveParseError, match="unsafe TEST directive"):
        parse_agent_plan(f"TEST pytest {arguments}")


def test_test_directive_preserves_single_quotes_as_literal_characters():
    assert parse_agent_plan("TEST pytest 'New folder/test_a.py'").tests == (("pytest", "'New folder/test_a.py'"),)


def test_test_directive_preserves_a_quoted_non_path_option_value():
    assert parse_agent_plan('TEST pytest -k "feature or smoke" tests/test_a.py').tests == (
        ("pytest", "-k", '"feature or smoke"', "tests/test_a.py"),
    )


def test_legacy_grammar_does_not_read_a_quoted_test_path():
    with pytest.raises(AgentDirectiveParseError, match="unsafe TEST directive"):
        parse_agent_plan('TEST pytest "New folder/test_a.py"', quoted_paths=False)
