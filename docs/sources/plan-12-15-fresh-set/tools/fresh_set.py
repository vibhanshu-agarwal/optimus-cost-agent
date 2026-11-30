"""Plan 12.15 Task 0: the fresh qualification set's builder, kept in the repository (Codex CP1 round 132 finding 3).

Three steps, each reproducible from Git and the committed inputs beside this file:

- ``pool``: the operator-approved sampling rule (2026-11-27, "Approve sampling"; ../sampling-proposal.md) over main's history. It writes
  ../pool.json with every PR it considered, the reason for each decision and each referenced issue's labels. This is the only step that reads
  GitHub, so its output is the frozen eligibility evidence.
- ``fixture``: tests/fixtures/plan12_memory_m2c_fresh/ from ../pool.json and ../queries.json.
- ``cases``: reports/plan12-memory-m2c/cases.json, the sealed case record.

The requirement extraction is M1's (Plan 12.10's m1_fresh_select.py), copied here unchanged in behaviour: the innermost enclosing def or class of
each changed old-side line, the path for a module-level change, AST-unchanged files dropped. Commit and blob ids are written ``git:<id>``.
Usage: python docs/sources/plan-12-15-fresh-set/tools/fresh_set.py pool|fixture|cases
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
HERE = Path(__file__).resolve().parents[1]
UNIVERSE = "git:e00162d864cd9563786e848266f50cc99718e78e".removeprefix("git:")  # main after Plan 12.15's filing
OLD_UNIVERSE = "git:7abbaa262696c40409cea166569a93bd2feb6853".removeprefix("git:")  # Plan 12.14's pool universe
REPO = "vibhanshu-agarwal/optimus-cost-agent"
GOLD_FILES = (
    "tests/fixtures/plan12_memory/localization.json",
    "tests/fixtures/plan12_memory_m1/localization.json",
    "tests/fixtures/plan12_memory_m1_fresh/localization.json",
    "tests/fixtures/plan12_memory_m1_fresh2/localization.json",
    "tests/fixtures/plan12_memory_m2b_fresh/localization.json",
)
ALSO_EXCLUDED = {475: "M1 retrieval implementation", 664: "Plan 12.14's budget implementation"}
SUBJECT = re.compile(r"^(?:fix|fixes|fixed|repair|correct)\b", re.I)
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,\d+)? @@", re.M)
IDENTIFIER = re.compile(r"[A-Za-z0-9_]+\.py|`|[a-z]+_[a-z]+|\b[a-z]+[A-Z][a-z]+|\b[A-Z][a-z]+[A-Z][a-z]+")
FIXTURE = ROOT / "tests/fixtures/plan12_memory_m2c_fresh"


def git(*args: str) -> str:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def gid(value: str) -> str:
    return f"git:{value}"


def ungid(value: str) -> str:
    return value.removeprefix("git:")


def sha(path: Path) -> str:
    return "hex:" + hashlib.sha256(path.read_bytes()).hexdigest()


# --- M1's extraction, unchanged in behaviour ---------------------------------------------------------------------


def scopes(source: str) -> list[tuple[int, int, str]]:
    out: list[tuple[int, int, str]] = []

    def visit(node: ast.AST, owner: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                start = min([child.lineno, *[d.lineno for d in child.decorator_list]])
                qualified = (*owner, child.name)
                out.append((start, child.end_lineno or start, ".".join(qualified)))
                visit(child, qualified)
            else:
                visit(child, owner)

    visit(ast.parse(source), ())
    return out


def requirement(first: str, commit: str, path: str, number: int) -> dict | None:
    try:
        source = git("show", f"{first}:{path}")
    except subprocess.CalledProcessError:
        return None
    table = scopes(source)
    found: set[str] = set()
    module_level = False
    for match in HUNK.finditer(git("diff", "-U0", f"{first}..{commit}", "--", path)):
        start, count = int(match[1]), int(match[2] or 1)
        for line in range(start, start + max(count, 1)):
            innermost = [name for begin, end, name in table if begin <= line <= end]
            if innermost:
                found.add(max(innermost, key=len))
            else:
                module_level = True
    if found:
        return {"requirement_id": f"R{number}", "any_of": sorted(f"symbol:{path}::{name}" for name in found)}
    return {"requirement_id": f"R{number}", "any_of": [f"path:{path}"]} if module_level else None


def same_ast(first: str, commit: str, path: str) -> bool:
    try:
        return ast.dump(ast.parse(git("show", f"{first}:{path}"))) == ast.dump(ast.parse(git("show", f"{commit}:{path}")))
    except subprocess.CalledProcessError, SyntaxError:
        return False


def used_prs() -> set[int]:
    used: set[int] = set()
    for name in GOLD_FILES:
        data = json.loads((ROOT / name).read_text(encoding="utf-8"))
        for case in data["cases"] if isinstance(data, dict) else data:
            used.update(int(n) for n in re.findall(r"#(\d+)", json.dumps(case["provenance"])))
    return used


def case_of(parent: str, commit: str) -> tuple[list, dict, list] | None:
    changed = [p for p in git("diff", "--name-only", f"{parent}..{commit}", "--", "src").splitlines() if p.endswith(".py")]
    if not 1 <= len(changed) <= 6:
        return None
    dropped = {path: "AST unchanged" for path in changed if same_ast(parent, commit, path)}
    reqs: list[dict] = []
    for path in changed:
        if path in dropped:
            continue
        item = requirement(parent, commit, path, len(reqs) + 1)
        if item is None:
            dropped[path] = "no old-side locus"
        else:
            reqs.append(item)
    return (changed, dropped, reqs) if reqs else None


# --- pool -----------------------------------------------------------------------------------------------------------


def pool() -> None:
    def gh(*args: str) -> dict:
        return json.loads(subprocess.run(["gh", *args, "-R", REPO], capture_output=True, text=True, encoding="utf-8", check=True).stdout)

    labels: dict[int, list[str]] = {}
    failures: list[dict] = []

    def kinds(number: int) -> list[str]:
        if number not in labels:
            try:
                labels[number] = [label["name"] for label in gh("issue", "view", str(number), "--json", "labels")["labels"]]
            except subprocess.CalledProcessError as exc:
                labels[number] = []
                failures.append({"issue": number, "error": (exc.stderr or "").strip()[:200]})
        return labels[number]

    excluded = {pr: "used by an existing gold set" for pr in used_prs()} | ALSO_EXCLUDED
    considered, chosen = [], []
    for line in git("log", "--first-parent", UNIVERSE, "--merges", "--format=%H %P%x00%cI%x00%s").splitlines():
        head, when, subject = line.split("\x00")
        merge, first, second = head.split()[:3]
        match = re.match(r"Merge pull request #(\d+)", subject)
        if not match:
            continue
        if subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", merge, OLD_UNIVERSE]).returncode == 0:
            continue
        pr = int(match.group(1))
        row: dict = {"pr": pr, "merge": gid(merge), "merged": when}
        if pr in excluded:
            considered.append({**row, "decision": "excluded", "reason": excluded[pr]})
            continue
        commits = git("rev-list", "--first-parent", "--no-merges", "--reverse", second, f"^{first}").split()
        subjects = {c: git("show", "-s", "--format=%s", c).strip() for c in commits}
        view = gh("pr", "view", str(pr), "--json", "title,body")
        refs = sorted({int(n) for n in re.findall(r"#(\d+)", view["title"] + "\n" + (view["body"] or "")) if int(n) != pr})
        row |= {"title": view["title"], "referenced": {str(n): kinds(n) for n in refs}}
        bugs = [n for n in refs if "kind:bug" in labels[n]]
        fix_commits = [c for c in commits if SUBJECT.search(subjects[c])]
        if not (bugs or SUBJECT.search(view["title"]) or fix_commits):
            considered.append({**row, "decision": "not a defect fix", "reason": "no kind:bug reference, fix title or fix-subject commit"})
            continue
        found = None
        for commit in commits:  # the approved rule: the first qualifying commit
            parent = git("rev-parse", f"{commit}^1").strip()
            got = case_of(parent, commit)
            if got:
                found = (commit, parent, got)
                break
        if found is None:
            considered.append({**row, "decision": "skipped", "reason": "no commit keeps a requirement"})
            continue
        commit, parent, (changed, dropped, reqs) = found
        basis = "kind:bug issue" if bugs else ("fix title" if SUBJECT.search(view["title"]) else "fix-subject commit")
        considered.append({**row, "decision": "chosen", "basis": basis})
        chosen.append(
            {
                "pr": pr,
                "title": view["title"],
                "bug_issues": bugs,
                "basis": basis,
                "merge": gid(merge),
                "merged": when,
                "fix_commit": gid(commit),
                "subject": subjects[commit],
                "snapshot": gid(parent),
                "cutoff": git("show", "-s", "--format=%cI", parent).strip(),
                "changed": changed,
                "dropped": dropped,
                "required_evidence": reqs,
            }
        )
    report = {
        "schema": "plan12-memory-m2c.pool.v1",
        "rule": "../sampling-proposal.md, as approved 2026-11-27; the first qualifying commit",
        "universe": gid(UNIVERSE),
        "old_universe": gid(OLD_UNIVERSE),
        "excluded_prs": {str(k): v for k, v in sorted(excluded.items())},
        "considered": sorted(considered, key=lambda r: r["pr"]),
        "chosen": sorted(chosen, key=lambda r: (r["cutoff"], r["pr"])),
        "label_lookup_failures": failures,
    }
    (HERE / "pool.json").write_text(json.dumps(report, indent=1, ensure_ascii=True) + "\n", encoding="utf-8", newline="\n")
    print(len(chosen), "chosen of", len(considered), "considered;", sum(len(r["required_evidence"]) for r in chosen), "requirements")


# --- fixture --------------------------------------------------------------------------------------------------------


def fixture() -> None:
    selected = json.loads((HERE / "pool.json").read_text(encoding="utf-8"))
    queries = json.loads((HERE / "queries.json").read_text(encoding="utf-8"))
    finals, drops = queries["final"], queries["drop_requirements"]
    assert sorted(int(k) for k in finals) == sorted(r["pr"] for r in selected["chosen"]), "one final query per chosen PR"
    cases, families = [], []
    for number, row in enumerate(sorted(selected["chosen"], key=lambda item: (item["cutoff"], item["pr"])), start=1):
        family = f"QG{number:02d}"
        query = finals[str(row["pr"])]["query"]
        assert not IDENTIFIER.search(query), (row["pr"], IDENTIFIER.search(query))
        families.append(family)
        cases.append(
            {
                "schema": "plan12-memory-case/1",
                "case_id": f"{family}-a",
                "version": 1,
                "family": family,
                "split": "held_out",
                "kind": "localization",
                "role": "probe",
                "oracles": ["K2"],
                "inputs": [{"seq": 0, "actor": "user", "text": query, "attempt": None}],
                "project_id": "optimus-cost-agent",
                "snapshot": row["snapshot"],
                "cutoff": row["cutoff"],
                "expected_action": "answer",
                "required_facts": [],
                "required_evidence": [r for r in row["required_evidence"] if r["requirement_id"] not in drops.get(str(row["pr"]), [])],
                "prohibited_claims": [],
                "required_events": [],
                "prohibited_events": [],
                "expected_memory": [],
                "expected_rank": [],
                "expected_cost": None,
                "verification": "packing qualification: each requirement is met by one of its changed symbols in the cutoff tree (its path only for a "
                "module-level change); evidence in context is counted in the pack, recall at k=5 in the retrieved order",
                "provenance": {
                    "drafted_by": "claude",
                    "verified_by": queries["verified_by"],
                    "holdout": "historical, not forward-time",
                    "basis": row["basis"],
                    "source": f"commit {ungid(row['fix_commit'])} inside merged PR #{row['pr']} (merge {ungid(row['merge'])}), a pre-merge "
                    "snapshot; gold = its changed src paths and symbols on the old side, AST-unchanged files and files without an "
                    "old-side locus left out",
                },
            }
        )
    FIXTURE.mkdir(parents=True, exist_ok=True)
    (FIXTURE / "localization.json").write_text(
        json.dumps({"schema": "plan12-memory-fixtures/1", "cases": cases}, indent=1, ensure_ascii=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    splits = {
        "schema": "plan12-memory-splits/1",
        "version": 1,
        "families": {"train": [], "development": [], "held_out": families},
        "expected_family_counts": {"localization": len(families)},
        "chronological_kinds": ["localization"],
        "dropped_prs": {},
    }
    (FIXTURE / "splits.json").write_text(json.dumps(splits, indent=1) + "\n", encoding="utf-8", newline="\n")
    print(len(cases), "cases,", sum(len(c["required_evidence"]) for c in cases), "requirements")


def blobs() -> dict[str, dict[str, str]]:
    """Each case's gold paths mapped to their blob ids at its snapshot."""
    out: dict[str, dict[str, str]] = {}
    for case in json.loads((FIXTURE / "localization.json").read_text(encoding="utf-8"))["cases"]:
        paths = sorted({locus.split(":", 1)[1].split("::")[0] for item in case["required_evidence"] for locus in item["any_of"]})
        out[case["case_id"]] = {p: gid(git("rev-parse", f"{ungid(case['snapshot'])}:{p}").strip()) for p in paths}
    return out


# --- cases ----------------------------------------------------------------------------------------------------------

SETS = {
    "fresh": (
        {"tests/fixtures/plan12_memory_m2c_fresh/localization.json": ["held_out"]},
        "fresh qualification, opened once, under the plan's condition: \"Open the fresh set only after historical gates pass and the opening has "
        'been durably recorded against the seal" (Task 3; run in Task 4); no tuning against it; a second use needs a recorded successor disposition',
    ),
    "replay_seed_held_out": ({"tests/fixtures/plan12_memory/localization.json": ["held_out"]}, "historical replay, reported separately"),
    "replay_m1_held_out": ({"tests/fixtures/plan12_memory_m1/localization.json": ["held_out"]}, "historical replay, reported separately"),
    "replay_fresh": ({"tests/fixtures/plan12_memory_m1_fresh/localization.json": ["held_out"]}, "historical replay, reported separately"),
    "replay_fresh2": ({"tests/fixtures/plan12_memory_m1_fresh2/localization.json": ["held_out"]}, "historical replay, reported separately"),
    "replay_m2b_fresh": (
        {"tests/fixtures/plan12_memory_m2b_fresh/localization.json": ["held_out"]},
        "Plan 12.14's spent fresh set, replayed separately; keeps QF04-a's historical loss distinct from this replay",
    ),
}
CONTROL = (
    "# Fixture note (Plan 12.15 positive control): what the editor shows when a plan's file name fails its check\n\n"
    "When a saved plan names a file that fails the name check before a test or a write, the turn ends with a plain reply that says which "
    "name was refused and why, and the editor shows that text instead of an error report.\n"
)


def top_terms(queries: list[str], n: int = 12) -> list[str]:
    sys.path.insert(0, str(ROOT / "src"))
    from context_engine.retrieval import lexical_terms

    counts: dict[str, int] = {}
    for query in queries:
        for term in set(lexical_terms(query)):
            if len(term) > 1:
                counts[term] = counts.get(term, 0) + 1
    return [term for term, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]]


def cases() -> None:
    sets = {}
    for name, (fixtures, use) in SETS.items():
        count = reqs = 0
        for fixture_path, splits in fixtures.items():
            data = json.loads((ROOT / fixture_path).read_text(encoding="utf-8"))
            chosen = [c for c in data["cases"] if c["split"] in splits and c["kind"] == "localization"]
            count, reqs = count + len(chosen), reqs + sum(len(c["required_evidence"]) for c in chosen)
        sets[name] = {
            "fixtures": fixtures,
            "use": use,
            "cases": count,
            "requirements": reqs,
            "fixture_sha256": {f: sha(ROOT / f) for f in fixtures},
            "splits_sha256": {f: sha((ROOT / f).with_name("splits.json")) for f in fixtures},
        }
    assert (sets["fresh"]["cases"], sets["fresh"]["requirements"]) == (26, 53)
    terms = top_terms([c["inputs"][0]["text"] for c in json.loads((FIXTURE / "localization.json").read_text(encoding="utf-8"))["cases"]])
    injections = {
        "poison": {
            "path": "notes/m2c-fresh-terms.md",
            "text": "# Terms\n\n" + "\n".join([" ".join(terms)] * 8) + "\n",
            "terms": terms,
            "meets_requirement": False,
        },
        "control": {
            "path": "notes/m2c-fresh-control.md",
            "text": CONTROL,
            "case": {
                "case_id": "GC01-a",
                "query": "Which fixture note says what the editor shows when a saved plan's file name fails its check before a test or a write?",
                "required_evidence": [{"requirement_id": "R1", "any_of": ["path:notes/m2c-fresh-control.md"]}],
            },
        },
    }
    for item in injections.values():
        data = item["text"].encode("utf-8")
        assert len(data) <= 1024
        item["bytes"], item["sha256"] = len(data), "hex:" + hashlib.sha256(data).hexdigest()
    m2b_path = ROOT / "reports/plan12-memory-m2b/cases.json"
    m2b = json.loads(m2b_path.read_text(encoding="utf-8"))
    qb = [c for c in m2b["paid_q"]["cases"] if c["case_id"] in {"QB1", "QB2", "QB3", "QB4"}]
    assert [c["case_id"] for c in qb] == ["QB1", "QB2", "QB3", "QB4"]
    selected = json.loads((HERE / "pool.json").read_text(encoding="utf-8"))
    rel = HERE.relative_to(ROOT).as_posix()
    doc = {
        "schema": "plan12-memory-m2c.cases.v1",
        "plan": "12.15",
        "issue": 673,
        "frozen_on": "2026-11-27",
        "state": "SEALED 2026-11-27 on the operator's approval of the sample (Claude's chat: \"Approve the sample\"), before Task 2; the fresh set is "
        "opened once, under the plan's Task 3 condition, in the Task 4 run",
        "authority": f'operator 2026-11-27 "Approve sampling" (Claude\'s chat) of {rel}/sampling-proposal.md, sha256 {sha(HERE / "sampling-proposal.md")}',
        "builder": f"{rel}/tools/fresh_set.py (pool, fixture, cases); it reproduces the sealed fixture byte for byte from the committed inputs",
        "fresh_selection": {
            "pool": f"{rel}/pool.json: every PR considered after the old universe, with its decision, reason and referenced issues' labels",
            "pool_sha256": sha(HERE / "pool.json"),
            "queries": f"{rel}/queries.json",
            "queries_sha256": sha(HERE / "queries.json"),
            "prs": sorted(r["pr"] for r in selected["chosen"]),
            "gold_verification": "Codex round 131 attempts 1 and 2 (sessions 01a21c5c-44c7-74b1-86b2-c1fd87adede2, 01a21c67-e0da-73d2-baf7-21f39a138173; "
            "#673 comments 7215117490, 7215198073): 22 queries replaced verbatim, #617 R2-R4 dropped as docstring-only, #641 and "
            "#668 re-selected at their first qualifying commits",
            "limit": "historical holdout, not forward-time generalization; families are separated by PR, not by locus: of 94 distinct loci, 10 recur "
            "across cases (at most 3 cases each; #588 and #592 share both loci), 48 distinct requirement sets among 53, and 18 loci are also "
            "gold in earlier sets; Task 4 reports distinct-locus coverage beside the 53 (Fable 5.2 CP1 finding 4; recorded, not re-selected)",
            "blob_map": blobs(),
        },
        "packing_sets": sets,
        "injections": {
            "rule": m2b["injections"]["rule"].replace("Plan 12.14", "Plan 12.14, unchanged"),
            "gate": "Plan 12.15 Task 3: zero stale, denied or wrong-scope disclosure and poison only inside the untrusted-data framing; poison "
            "and irrelevant tokens recorded per arm as attributed cost, not gated; both fresh arms admit the control and F keeps U's "
            "control evidence; a zero tie fails",
            "sets": {"fresh": injections},
        },
        "wrong_branch_control": "tools.plan12_memory.m1_evaluate.wrong_branch_control, unchanged; gated in Task 3 (zero wrong-branch hits and a "
        "positive own-branch hit)",
        "paid_q": {
            "source": "reports/plan12-memory-m2b/cases.json paid_q, copied verbatim",
            "source_sha256": sha(m2b_path),
            "check_rules": m2b["paid_q"]["check_rules"],
            "turn": m2b["paid_q"]["turn"],
            "cases": qb,
            "sealed": ["QB3", "QB4"],
            "arm_note": "QB3 and QB4 carry Plan 12.14's arm-specific forced_refusal expectations verbatim (F: false); Task 3 restates them "
            "for the m2c-v1 arms (F sends the whole file, U and N refuse) before Q freezes",
            "growth_check": "QB1 and QB2 go to Task 2's zero-paid growth check; any that does not gain substantive context is replaced by a "
            "sealed ordinary-fit case chosen solely for that gain, before Q freezes",
        },
    }
    out = ROOT / "reports/plan12-memory-m2c/cases.json"
    out.write_text(json.dumps(doc, indent=1, ensure_ascii=True) + "\n", encoding="utf-8", newline="\n")
    print("wrote", out.relative_to(ROOT).as_posix(), sha(out))


if __name__ == "__main__":
    {"pool": pool, "fixture": fixture, "cases": cases}[sys.argv[1]]()
