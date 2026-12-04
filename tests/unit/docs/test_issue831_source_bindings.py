"""The #831 HLD v2.27 and Test Strategy v1.12 filing binds its PDFs, sources and predecessors to canonical repository bytes."""

from __future__ import annotations

import hashlib
import runpy
import sys
from pathlib import Path

import pytest

from tools.doc_paths import doc_path

ROOT = Path(__file__).resolve().parents[3]
BUNDLE = ROOT / "docs/sources/issue831-ci-job-split"

# Recorded by the build in validation-record.md; each PDF is the filed tool's output from exactly these sources.
FILED = {
    "Optimus-Cost-Agent-Architecture-v2.27.pdf": "b0582e196242100937c456af79ca524a069cd90ee8b282aa5f42bdf010a534b5",  # pragma: allowlist secret - public artifact digest
    "Optimus-Cost-Agent-Test-Strategy-v1.12.pdf": "bcf61616ea72af5f4af66656c2a99d62e4d8e256119a86c0acc9a8a831bfad7c",  # pragma: allowlist secret - public artifact digest
    "Optimus-Cost-Agent-Architecture-v2.26.pdf": "cb75f9d46613d91dc1fc6501bd651d99779ae2881307f77b44215ea1a5bcd9a6",  # pragma: allowlist secret - public artifact digest
    "Optimus-Cost-Agent-Test-Strategy-v1.11.pdf": "f417e97e966e41d6603e29f19b649cfd2c810ef0aed0bf6f937f85ecbe107616",  # pragma: allowlist secret - public artifact digest
}
SOURCES = {
    "edits.json": "d900da5b6d0ae61041af82cee0f1c6018d3b8d6a30aea182a1824eab3b92471f",  # pragma: allowlist secret - public artifact digest
    "page-updates.json": "d348c5d44b7f0cc0b45203735d3b5dd06d2e6c17ead0ca3294ac8c2f62ec9273",  # pragma: allowlist secret - public artifact digest
    "hld-cover.md": "c3874260a59ffcc9d5d7e076fd2d42571209116e7741b99327fbce81aba9b025",  # pragma: allowlist secret - public artifact digest
    "test-cover.md": "50d97e20957391bdb71d3bcb81c601095476c12f85f350ff8f8636a1c55f6f0d",  # pragma: allowlist secret - public artifact digest
    "hld-14-context-engine.md": "9f6029e296178f617efa97835c74ecccae04cd68b2a2cab9fb8fdbec1f1a0db4",  # pragma: allowlist secret - public artifact digest
    "hld-15-capability-status.md": "023aa0619d3d5e3801856a37c804aa692c05be89fe10044c68fcb1fcca1ca7f3",  # pragma: allowlist secret - public artifact digest
    "test-15-context-evidence.md": "88591109f153947eca79a9a8e700af1a8febfc2b6c5adbdd6fad80af2116a5b6",  # pragma: allowlist secret - public artifact digest
    "test-16-capability-status.md": "6154103d14f7926d88e8c3f1ec0190769ac52455250c9f91c43e8d79e81c5b8e",  # pragma: allowlist secret - public artifact digest
}


def test_filed_pdfs_match_their_recorded_digests() -> None:
    for name, expected in FILED.items():
        assert hashlib.sha256(doc_path(name).read_bytes()).hexdigest() == expected, name


def test_sources_match_the_digests_the_pdfs_were_built_from() -> None:
    for name, expected in SOURCES.items():
        raw = (BUNDLE / "sources" / name).read_bytes()
        assert b"\r\n" not in raw, f"source must match the repository LF contract: {name}"
        assert hashlib.sha256(raw).hexdigest() == expected, name


def test_sources_derive_from_the_predecessors_and_the_exact_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The filed derive tool raises unless every edit matches once and the result equals the filed sources byte for byte.
    # It runs in-process: it only reads and writes files, so it needs no child process.
    tool = BUNDLE / "tools/derive_sources.py"
    monkeypatch.setattr(sys, "argv", [str(tool), str(ROOT), str(tmp_path)])
    runpy.run_path(str(tool), run_name="__main__")
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "hld-14-context-engine.md",
        "hld-15-capability-status.md",
        "page-updates.json",
        "test-15-context-evidence.md",
        "test-16-capability-status.md",
    ]
