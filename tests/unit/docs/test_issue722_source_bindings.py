"""The #722 LLD successor binds the quoted directive path edits to reviewed sources."""

from __future__ import annotations

import hashlib
import runpy
import sys
from pathlib import Path

import pytest

from tools.doc_paths import doc_path

ROOT = Path(__file__).resolve().parents[3]
BUNDLE = ROOT / "docs/sources/issue722-quoted-paths"
FILED = {
    "Optimus-Cost-Agent-LLD-v2.52.pdf": "bdf2f75075cdb1e7c6aa9fbeb46441aa395032a8917ee06e4153e2396f485182",  # pragma: allowlist secret - public artifact digest
    "Optimus-Cost-Agent-LLD-v2.51.pdf": "5e1bd85d3bd37a43b4f99d296a34bc6cb4e33e7cfad6c9b0580689a116be805c",  # pragma: allowlist secret - public artifact digest
}
SOURCES = {
    "page-updates.json": "c97966966e19ec038a13a4afd6a10b69ed3103394c8faa16a14e7bd7843397ee",  # pragma: allowlist secret - public artifact digest
    "edits.json": "15c22b44d057004dab62008cd80a9c8cd12443c3cd0943c56068e836063d1085",  # pragma: allowlist secret - public artifact digest
    "lld-cover.md": "17235d5f7e3ba50153ef4c76f6d78d375576318a1e64185439ceb0854a9b0a5a",  # pragma: allowlist secret - public artifact digest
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


def test_sources_derive_from_issue841_and_the_exact_edits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool = BUNDLE / "tools/derive_sources.py"
    monkeypatch.setattr(sys, "argv", [str(tool), str(ROOT), str(tmp_path)])
    runpy.run_path(str(tool), run_name="__main__")
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "lld-13-context-integration.md",
        "lld-14-capability-status.md",
        "page-updates.json",
    ]
