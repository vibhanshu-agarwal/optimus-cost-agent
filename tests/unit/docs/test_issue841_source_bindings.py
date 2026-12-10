"""The #841 LLD successor binds the WEB matrix correction to reviewed sources."""

from __future__ import annotations

import hashlib
import runpy
import sys
from pathlib import Path

import pytest

from tools.doc_paths import doc_path

ROOT = Path(__file__).resolve().parents[3]
BUNDLE = ROOT / "docs/sources/issue841-web-permission-matrix"
FILED = {
    "Optimus-Cost-Agent-LLD-v2.51.pdf": "5e1bd85d3bd37a43b4f99d296a34bc6cb4e33e7cfad6c9b0580689a116be805c",  # pragma: allowlist secret - public artifact digest
    "Optimus-Cost-Agent-LLD-v2.50.pdf": "260ec305a2e7218085f91a42985731ffa7c5280a19bd3cef7a7f07ed0bfa5c75",  # pragma: allowlist secret - public artifact digest
}
SOURCES = {
    "page-updates.json": "2f0b32b8bb91aa4ef9797241726f15e8fb4d7c49c37ffb1c6d718e69d8cf625c",  # pragma: allowlist secret - public artifact digest
    "edits.json": "65daa2431e0aecc6074d4930969361c8b5601909d70a6cce8c13786cb40c4142",  # pragma: allowlist secret - public artifact digest
    "lld-cover.md": "abec8315e401a24f183d28ed11a1c00519fed27b826893b194b3be83dfd369e9",  # pragma: allowlist secret - public artifact digest
    "lld-13-context-integration.md": "dd6d3112a69dffc309be39841dda2a0e685ab3c5dcaf998a53d32d733ebcf794",  # pragma: allowlist secret - public artifact digest
    "lld-14-capability-status.md": "352dc4374cda2bf89f2c61edce9d0ae36d934556553d5c28d8c8b834ae6e4fc1",  # pragma: allowlist secret - public artifact digest
}


def test_filed_pdfs_match_their_recorded_digests() -> None:
    for name, expected in FILED.items():
        assert hashlib.sha256(doc_path(name).read_bytes()).hexdigest() == expected, name


def test_sources_match_the_digests_the_pdf_was_built_from() -> None:
    for name, expected in SOURCES.items():
        raw = (BUNDLE / "sources" / name).read_bytes()
        assert b"\r\n" not in raw, f"source must match the repository LF contract: {name}"
        assert hashlib.sha256(raw).hexdigest() == expected, name


def test_sources_derive_from_issue512_and_the_exact_edit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = BUNDLE / "tools/derive_sources.py"
    monkeypatch.setattr(sys, "argv", [str(tool), str(ROOT), str(tmp_path)])
    runpy.run_path(str(tool), run_name="__main__")
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "lld-13-context-integration.md",
        "lld-14-capability-status.md",
        "page-updates.json",
    ]
