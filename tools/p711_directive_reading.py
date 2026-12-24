"""#711: record how a directive parser reads a corpus of plans, to pin main's reading for the differential test.

Run it once with main's sources first on the path, then once with this branch's:

    python -X utf8 tools/p711_directive_reading.py --src <checkout of origin/main>/src --label main --out main.json
    python -X utf8 tools/p711_directive_reading.py --src src --label branch --out branch.json
    python -X utf8 tools/p711_directive_reading.py --merge main.json branch.json --out tests/fixtures/agent/p711-main-reading.json

The corpus is every plain string literal under tests/ and every fenced block in docs/ Markdown that holds a
directive-looking line (extracted mechanically, never picked; an f-string's pieces are not plans and are left out), the
cases the design and code reviews found, and plans from a seeded generator. Each reading is a repr or an exception's type and
message, so the fixture says exactly what each parser returned.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import random
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # run as a script: make the repository's `tools` importable
    sys.path.insert(0, str(ROOT))

from tools.tracked_repository_files import tracked_repository_files  # noqa: E402

HEX = "0" * 64
_KEYWORD_LINE = re.compile(
    r"(?m)^[ \t]*(?:[-*+][ \t]+)?(?:READ|WRITE|EDIT|OUTLINE|LIST|SYMBOLS|SEARCH|TEST|MCP_LIST|MCP_CALL|OBSERVE:|ANSWER:)"
)
_FENCED_BLOCK = re.compile(r"(?ms)^```[^\n]*\n(.*?)^```")
_MAX_LITERAL = 20_000
_GENERATED = 600

# The review cases (design note sections 3 and 11, Codex note review findings 1 and 2), kept by name.
REVIEW_CASES = {
    "prose-read": "READ the docs first\nREAD a.py\nWRITE a.py\nprint(1)\n",
    "body-read-prose": "WRITE README.md\n# Title\nREAD THIS FIRST\nmore text\n",
    "body-write-prose": "WRITE notes.md\nWRITE the summary here\n",
    "comment-tail-read-only": "READ a.py\nWRITE a.py  # new file\nx = 1\n",
    "comment-tail-alone": "WRITE a.py  # new file\nx = 1\n",
    "body-quoted-read": 'WRITE guide.md\nType this:\nREAD "my notes.md"\nthen run it\n',
    "edit-base": f"EDIT a.py base_sha256={HEX}\n<<<<<<< OLD\nx\n======= NEW\ny\n>>>>>>> END\n",
    "spaced-bare-write": "WRITE New folder (2)/a.py\nx = 1\n",
    "spaced-quoted-write": 'WRITE "New folder (2)/a.py"\nx = 1\n',
    "spaced-quoted-edit": f'EDIT "New folder (2)/a.py" base_sha256={HEX}\n<<<<<<< OLD\nx\n======= NEW\ny\n>>>>>>> END\n',
    "base-named-file": f'EDIT "a.py base_sha256={HEX}"\n<<<<<<< OLD\nx\n======= NEW\ny\n>>>>>>> END\n',
    "codex-f1": (
        'READ observed.py\nx\rREAD "a.py"\n\vWRITE decoy\nEDIT target.py base_sha256='
        + HEX
        + "\r<<<<<<< OLD\rold\r======= NEW\rnew\r>>>>>>> END\n"
    ),
    "codex-f1-spaced": (
        'READ observed.py\nx\rREAD "a b.py"\n\vWRITE decoy\nEDIT target.py base_sha256='
        + HEX
        + "\r<<<<<<< OLD\rold\r======= NEW\rnew\r>>>>>>> END\n"
    ),
    "codex-f2-bullet-crlf": '```\r\nWRITE g.md\r\ntext\r\n\r\n- READ "my notes.md"\r\n```',
    "codex-f2-vt": 'WRITE guide.md\ntext\vREAD "my notes.md"\vEDIT other.py\n',
    "quoted-no-space": 'READ "a.py"\nWRITE b.py\nx\n',
    "leading-blank": 'READ " a.py"\nWRITE b.py\nx\n',
    "ranged-quoted": 'OBSERVE: o\nREAD: "New folder/a.py"#bytes=0:10\n',
    "ranged-bare-spaced": "OBSERVE: o\nREAD: New folder/a.py#bytes=0:10\n",
    "index-quoted": 'OUTLINE "New folder/a.py"\nLIST "New folder"\n',
    "index-quoted-no-space": 'OUTLINE "a.py"\n',
    "index-leading-blank": 'LIST " docs"\n',
    "answer-quoted-read": 'ANSWER: see below\nREAD "a b.md"\n',
    # Codex code review round 1
    "code-r1-f1-nbsp": 'LIST "Team Docs' + chr(0xA0) + '"' + chr(10),  # a trailing no-break space
    "code-r1-f2-mcp-in-body": "WRITE guide.md\nMCP_LIST is explained here\nWRITE the summary here\n",
    "code-r1-f2-after-fence": "```\nREAD a.py\n```\nWRITE the summary here\n",
    "code-r1-f3-doubled": 'WRITE "Team  Notes/a.md"\nx\n',
    "code-r1-f4-read": "READ a.py\nREAD Team Notes.md\n",
    "code-r1-f4-outline": "OUTLINE Team Notes.md\n",
    "code-r1-f5-observe": 'WRITE guide.md\nbody\nREAD "Team Notes.md"\nOBSERVE: notes\n',
    # Codex verification check on Rules A and B
    "verify-item2-bulleted-write-in-crlf-fence": '```\r\nWRITE guide.md\r\nbody\r\n- WRITE "Team Docs/addendum.md"\r\n```',
    "verify-item3-empty-part": 'WRITE guide.md\nbody\n- READ "Team Docs//index.md"\n',
    # Codex re-verification: a quoted root is the bare root's path error (ruled intended: the quoted form is no stricter)
    "reverify-quoted-root": 'READ keep.md\nREAD "/Team Docs/index.md"\n',
}


def corpus() -> dict[str, str]:
    cases = dict(REVIEW_CASES)
    tracked = sorted(tracked_repository_files(ROOT, pathspecs=("tests", "docs")))
    for path in (path for path in tracked if path.suffix == ".py" and path.parts[len(ROOT.parts)] == "tests"):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError, UnicodeDecodeError:
            continue
        pieces = {id(value) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for value in node.values}
        for node in ast.walk(tree):
            if id(node) in pieces:  # a piece of an f-string is no plan (Codex code review round 2, finding 6)
                continue
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) <= _MAX_LITERAL:
                if _KEYWORD_LINE.search(node.value):
                    cases.setdefault(f"literal:{hashlib.sha256(node.value.encode('utf-8', 'surrogatepass')).hexdigest()[:16]}", node.value)
    for path in (path for path in tracked if path.suffix == ".md" and path.parts[len(ROOT.parts)] == "docs"):
        for block in _FENCED_BLOCK.findall(path.read_text(encoding="utf-8", errors="replace")):
            if _KEYWORD_LINE.search(block) and len(block) <= _MAX_LITERAL:
                cases.setdefault(f"doc:{hashlib.sha256(block.encode('utf-8')).hexdigest()[:16]}", block)
    rng = random.Random(711)
    heads = [
        "READ",
        "WRITE",
        "EDIT",
        "TEST",
        "OUTLINE",
        "LIST",
        "SYMBOLS",
        "SEARCH",
        "READ:",
        "OBSERVE:",
        "ANSWER:",
        "- READ",
        "* WRITE",
        "MCP_LIST",
    ]
    paths = [
        "a.py",
        "a b.py",
        '"a b.py"',
        '"a.py"',
        '" a.py"',
        "New folder (2)/a.py",
        '"New folder (2)/a.py"',
        "a.py  # new",
        '"a.py" # x',
        '"a b.py',
        '""',
        "docs/x.md",
        "a\tb.py",
        '"a  b.py"',
        f"a.py base_sha256={HEX}",
        f'"a b.py" base_sha256={HEX}',
        "x#bytes=0:4",
        '"x y"#bytes=0:4',
    ]
    blanks = [" ", "\t", "  ", " \t"]
    bodies = ["x = 1", "", "READ inside body", 'READ "in body.md"', "<<<<<<< OLD", "old", "======= NEW", "new", ">>>>>>> END", "```"]
    ends = ["\n", "\r\n", "\r", "\v", "\x85"]
    for number in range(_GENERATED):
        lines = []
        for _ in range(rng.randint(1, 6)):
            lines.append(rng.choice(heads) + rng.choice(blanks) + rng.choice(paths) if rng.random() < 0.6 else rng.choice(bodies))
        text = "".join(line + rng.choice(ends if rng.random() < 0.2 else ["\n"]) for line in lines)
        cases[f"generated:{number:03d}"] = text
    return cases


_UNBOUND_WRITE = re.compile(
    r"(AgentWriteDirective\(path=(?:'[^']*'|\"[^\"]*\"), content=(?:'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")), base_sha256=None\)"
)


def _outcome(call) -> str:
    try:
        # A model's WRITE has no base (#258), and main's directive has no such field: only a bound one is a reading.
        return _UNBOUND_WRITE.sub(r"\1)", repr(call()))
    except Exception as exc:  # the reading is the exception itself: its type and message
        return f"!{type(exc).__name__}: {getattr(exc, 'code', '')} {exc}"


def reading(text: str, d, p, **plan_options) -> dict[str, str]:
    """How the directives module `d` and planning module `p` read one input; `plan_options` go to parse_agent_plan."""
    out = {
        f"plan:{base}": _outcome(lambda base=base: d.parse_agent_plan(text, edit_base=base, **plan_options))
        for base in ("any", "forbidden", "required")
    }
    out["turn"] = _outcome(lambda: p.parse_planning_turn(text))
    out["turn:index"] = _outcome(lambda: p.parse_planning_turn(text, index_tools=True))
    out["index"] = _outcome(lambda: d.parse_index_tool_reply(text))
    out["lines"] = _outcome(lambda: [d.is_directive_line(line) for line in d.plan_lines(text)])
    out["bind"] = _outcome(lambda: d.bind_edit_base(text, base_sha256="1" * 64))
    return out


def readings_sha256(readings: dict[str, dict[str, str]]) -> str:
    """One digest of a whole corpus reading. It is pinned in the test's code, not in the fixture: a fixture full of digests
    trips the local secret scan, and JSON cannot carry its allowlist pragma."""
    return hashlib.sha256(json.dumps(readings, ensure_ascii=True, sort_keys=True).encode("ascii")).hexdigest()


def read_corpus(src: Path) -> dict[str, dict[str, str]]:
    sys.path.insert(0, str(src))
    from optimus.agent import directives as d
    from optimus.agent import planning_loop as p

    assert Path(d.__file__).resolve().is_relative_to(src.resolve()), d.__file__
    return {name: reading(text, d, p) for name, text in corpus().items()}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", type=Path)
    parser.add_argument("--label")
    parser.add_argument("--merge", nargs=2, type=Path)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.merge:
        main_run, branch_run = (json.loads(path.read_text(encoding="utf-8")) for path in args.merge)
        inputs = corpus()
        merged = {
            "source": "origin/main 5c8f719 src/optimus/agent/directives.py and planning_loop.py, read by tools/p711_directive_reading.py",
            # Every input, and each reading this branch changes in full, main's and the branch's. The unchanged readings
            # are main's whole reading minus these, pinned by `readings_sha256` in the test.
            "cases": {
                name: {
                    "input": inputs[name],
                    "changed": {
                        key: {"main": main_run[name][key], "branch": value}
                        for key, value in branch_run[name].items()
                        if value != main_run[name][key]
                    },
                }
                for name in inputs
            },
        }
        args.out.write_bytes((json.dumps(merged, ensure_ascii=True, indent=1, sort_keys=True) + "\n").encode("ascii"))  # LF on every host
        print(f"main readings_sha256: {readings_sha256({name: main_run[name] for name in inputs})}")
        return 0
    args.out.write_text(json.dumps(read_corpus(args.src), ensure_ascii=True, sort_keys=True), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
