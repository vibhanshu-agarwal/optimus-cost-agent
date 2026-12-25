"""Bind the paired #922 PDFs to the accepted predecessor sources and validation evidence."""

from __future__ import annotations

import hashlib
import json
import re
import runpy
import shutil
from pathlib import Path

import pytest

from tools.doc_paths import doc_path

ROOT = Path(__file__).resolve().parents[3]
PREDECESSOR = ROOT / "docs/sources/issue831-ci-job-split/sources"
BUNDLE = ROOT / "docs/sources/issue922-independent-audit"
SOURCES = BUNDLE / "sources"
HLD = "Optimus-Cost-Agent-Architecture-v2.28.pdf"
STRATEGY = "Optimus-Cost-Agent-Test-Strategy-v1.13.pdf"
PREDECESSOR_PDFS = {
    "Optimus-Cost-Agent-Architecture-v2.27.pdf": "b0582e196242100937c456af79ca524a069cd90ee8b282aa5f42bdf010a534b5",  # pragma: allowlist secret - public artifact digest
    "Optimus-Cost-Agent-Test-Strategy-v1.12.pdf": "bcf61616ea72af5f4af66656c2a99d62e4d8e256119a86c0acc9a8a831bfad7c",  # pragma: allowlist secret - public artifact digest
}
SOURCE_NAMES = {
    "edits.json",
    "hld-14-context-engine.md",
    "hld-15-capability-status.md",
    "hld-cover.md",
    "page-updates.json",
    "test-15-context-evidence.md",
    "test-16-capability-status.md",
    "test-cover.md",
}


def _tool(name: str):
    path = BUNDLE / "tools" / name
    assert path.is_file(), f"missing the filed #922 tool: {name}"
    return runpy.run_path(str(path))


def _source(name: str) -> Path:
    path = SOURCES / name
    assert path.is_file(), f"missing the filed #922 source: {name}"
    return path


def test_predecessors_keep_their_original_bytes() -> None:
    for name, expected in PREDECESSOR_PDFS.items():
        assert hashlib.sha256(doc_path(name).read_bytes()).hexdigest() == expected, name


def test_paired_successor_pdfs_and_sources_match_the_filed_record() -> None:
    record = BUNDLE / "validation-record.md"
    assert record.is_file(), "missing the paired PDF validation record"
    text = record.read_text(encoding="utf-8")
    pdf_rows = re.findall(r"^\| `([^/`]+\.pdf)` \| `([0-9a-f]{64})` \| ([1-9]\d*) \| PASS \|$", text, re.MULTILINE)
    assert len(pdf_rows) == 2
    assert {name for name, _, _ in pdf_rows} == {HLD, STRATEGY}
    for name, expected, _pages in pdf_rows:
        assert hashlib.sha256(doc_path(name).read_bytes()).hexdigest() == expected, name

    source_rows = re.findall(r"^\| `sources/([^`]+)` \| `([0-9a-f]{64})` \|$", text, re.MULTILINE)
    assert len(source_rows) == len(SOURCE_NAMES)
    assert {name for name, _ in source_rows} == SOURCE_NAMES
    for name, expected in source_rows:
        source = _source(name).read_bytes()
        assert b"\r\n" not in source, name
        assert hashlib.sha256(source).hexdigest() == expected, name


def test_sources_derive_from_the_pinned_predecessor_and_exact_edits() -> None:
    derive = _tool("derive_sources.py")["derive"]
    output = derive(PREDECESSOR, _source("edits.json"))
    assert output == {name: _source(name).read_bytes() for name in SOURCE_NAMES - {"edits.json"}}


def test_changed_predecessor_source_is_rejected(tmp_path: Path) -> None:
    derive = _tool("derive_sources.py")["derive"]
    changed = tmp_path / "changed"
    shutil.copytree(PREDECESSOR, changed)
    cover = changed / "hld-cover.md"
    cover.write_bytes(cover.read_bytes() + b"\n")
    with pytest.raises(ValueError, match=r"predecessor source hash mismatch: hld-cover\.md"):
        derive(changed, _source("edits.json"))


@pytest.mark.parametrize("old", ["the missing test target", "coverage"])
def test_edit_target_must_occur_once(tmp_path: Path, old: str) -> None:
    derive = _tool("derive_sources.py")["derive"]
    ledger = tmp_path / "edits.json"
    ledger.write_text(
        json.dumps([{"file": "page-updates.json", "document": "test", "page": "7", "old": old, "new": "replacement"}]), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="expected exactly one edit target"):
        derive(PREDECESSOR, ledger)


def test_job_inventory_matches_the_adopted_guardrails_shape() -> None:
    pages = json.loads(_source("page-updates.json").read_bytes())
    inventory = next(line for line in pages["test"]["7"].splitlines() if "The job IDs in " in line)
    names = re.findall(r"`([a-z-]+)`", inventory.split(" are ", 1)[1].split(".", 1)[0])
    assert names == [
        "dependency-audit",
        "static-checks",
        "route",
        "product-tests",
        "product-coverage",
        "tool-tests",
        "documentary-tests",
        "clean-environment-recheck",
    ]


def test_covers_and_governing_pointers_name_the_paired_editions() -> None:
    pages = json.loads(_source("page-updates.json").read_bytes())
    assert "Test Strategy v1.13 §8A governs" in pages["hld"]["12"]
    assert "Coverage policy is authoritative in Test Strategy v1.13 §8A" in pages["hld"]["13"]
    assert "Version 2.28" in _source("hld-cover.md").read_text(encoding="utf-8")
    assert "Version 1.13" in _source("test-cover.md").read_text(encoding="utf-8")


def test_dated_evidence_names_the_five_actual_runs() -> None:
    chapter = _source("test-16-capability-status.md").read_text(encoding="utf-8")
    evidence = chapter.split("## 16.3 Independent dependency audit evidence (2026-12-24)\n", 1)[1]
    assert re.findall(r"https://github\.com/vibhanshu-agarwal/optimus-cost-agent/actions/runs/(\d+)", evidence) == [
        "51548551141",
        "51563846659",
        "51570569017",
        "51579861001",
        "51586511315",
    ]
    assert "malformed input on the hosted full route" in evidence
    assert "The Bash harness exercises audit-result rejection on both routes" in evidence


@pytest.mark.parametrize(
    "status,results,failures",
    [
        ("FAIL", [{"document": "hld", "status": "PASS"}, {"document": "test", "status": "PASS"}], []),
        ("PASS", [{"document": "hld", "status": "PASS"}, {"document": "test", "status": "FAIL"}], []),
        ("PASS", [{"document": "hld", "status": "PASS"}], []),
        ("PASS", [{"document": "hld", "status": "PASS"}, {"document": "hld", "status": "PASS"}], []),
        ("PASS", [{"document": "hld", "status": "PASS"}, {"document": "test", "status": "PASS"}], ["check failed"]),
    ],
)
def test_validator_must_pass_for_each_distinct_document(status: str, results: list[dict[str, str]], failures: list[str]) -> None:
    require_pass = _tool("validate_receipt.py")["require_pass"]
    with pytest.raises(ValueError, match="both documents must pass"):
        require_pass({"status": status, "results": results, "failures": failures})
