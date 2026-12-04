"""Build HLD v2.27 and Test Strategy v1.12 from the archived native baselines and this bundle's sources.

The #512 bundle's builder (``issue512-answer-settlement/tools/build_successor.py``) with the Test Strategy added as the
#361 bundle's had it. It reuses the filed renderer of ``capability-evidence-correction/tools/build_corrections.py`` and
writes a manifest of the same shape, so the filed ``validate_corrections.py`` checks both editions unchanged.

Predecessor page maps: Test Strategy v1.11's comes from the filed #361 build manifest. #512 filed no manifest, so HLD
v2.26's comes from rebuilding it with #512's own filed builder, which must reproduce the filed v2.26 byte for byte.

Usage: build_successors.py REPO_ROOT OUT_DIR
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import tempfile
from pathlib import Path

from pypdf import PdfReader, PdfWriter

HERE = Path(__file__).resolve().parent
SOURCES = HERE.parents[1]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bc = _load("build_corrections", SOURCES / "capability-evidence-correction" / "tools" / "build_corrections.py")

LABEL = "ISSUE #831 SUCCESSOR"
FOOTER = "#831 CI job split | 2026-12-04"
REPORT_PIN = "231563cd9cf81c701bc2c408c0770f95b7336855"  # pragma: allowlist secret
PDF_TITLE = {
    "hld": "Optimus - Architecture (HLD) v2.27 - issue 831 CI job split",
    "test": "Optimus - Test Strategy v1.12 - issue 831 CI job split",
}
PDF_SUBJECT = {
    "hld": "Issue #831: the code-coverage row of section 12 at main 231563c; all carried text keeps its original source pins.",
    "test": "Issue #831: sections 8A, 15.1, 15.6 and 16.2 at main 231563c; all carried text keeps its original source pins.",
}
# key: (file prefix, baseline version, predecessor version, new version, title, [appended sources])
DOCS = {
    "hld": ("Optimus-Cost-Agent-Architecture", "2.18", "2.26", "2.27", "Architecture (HLD)", ["hld-14-context-engine.md", "hld-15-capability-status.md"]),
    "test": ("Optimus-Cost-Agent-Test-Strategy", "1.7", "1.11", "1.12", "Test Strategy", ["test-15-context-evidence.md", "test-16-capability-status.md"]),
}
PREDECESSOR_SHA = {
    "hld": "cb75f9d46613d91dc1fc6501bd651d99779ae2881307f77b44215ea1a5bcd9a6",  # pragma: allowlist secret
    "test": "f417e97e966e41d6603e29f19b649cfd2c810ef0aed0bf6f937f85ecbe107616",  # pragma: allowlist secret
}


def _page_map(mapping: list[dict]) -> tuple[dict[int, tuple[int, int]], tuple[int, int]]:
    pages = {m["baseline_page"]: tuple(m["successor_pages"]) for m in mapping if m["baseline_page"] is not None}
    sections = [m["successor_pages"] for m in mapping if m["baseline_page"] is None]
    return pages, (sections[0][0], sections[-1][1])


def predecessor_page_map(key: str, repo: Path) -> tuple[dict[int, tuple[int, int]], tuple[int, int]]:
    """Baseline page -> predecessor page range, and the predecessor's appended-chapter range."""
    if key == "test":
        doc = json.loads((SOURCES / "issue361-search-independent-metadata" / "build-manifest.json").read_text(encoding="utf-8"))["documents"][key]
    else:
        bundle = SOURCES / "issue512-answer-settlement"
        m512 = _load("build_successor_512", bundle / "tools" / "build_successor.py")
        updates = json.loads((bundle / "sources" / "page-updates.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as scratch:
            doc = m512.build(key, repo, bundle, Path(scratch), updates)
    if doc["sha256"] != PREDECESSOR_SHA[key]:
        raise AssertionError(f"the predecessor page map does not describe the filed {key} predecessor")
    return _page_map(doc["mapping"])


def build(key: str, repo: Path, bundle: Path, out: Path, updates: dict) -> dict:
    prefix, baseline_version, predecessor_version, new_version, title, appended = DOCS[key]
    basefile = repo / "docs" / "archive" / f"{prefix}-v{baseline_version}.pdf"
    if bc.sha256(basefile) != bc.BASELINE_SHA[key]:
        raise AssertionError(f"baseline hash mismatch for {basefile}")
    predecessor = repo / "docs" / f"{prefix}-v{predecessor_version}.pdf"
    if not predecessor.exists():
        predecessor = repo / "docs" / "archive" / f"{prefix}-v{predecessor_version}.pdf"
    if bc.sha256(predecessor) != PREDECESSOR_SHA[key]:
        raise AssertionError(f"predecessor hash mismatch for {predecessor}")
    base_to_pred, (a, b) = predecessor_page_map(key, repo)
    bc.LABEL, bc.FOOTER = LABEL, FOOTER  # read by bc.stamp
    bc.register_fonts()
    edits = updates[key]
    reader = PdfReader(basefile)
    writer = PdfWriter()
    mapping = []
    cover = (bundle / "sources" / f"{key}-cover.md").read_text(encoding="utf-8")
    for p in bc.markdown_pdf(cover, bc.LETTER).pages:
        writer.add_page(p)
    mapping.append({"baseline_page": 1, "action": "replace-cover", "successor_pages": [1, len(writer.pages)]})
    for i, page in enumerate(reader.pages, start=1):
        if i == 1:
            continue
        start = len(writer.pages) + 1
        if str(i) in edits:
            for replacement_page in bc.markdown_pdf(edits[str(i)], bc.LETTER).pages:
                writer.add_page(replacement_page)
            action = "replace-body"
        else:
            writer.add_page(page)
            bc.remove_controls(writer.pages[-1])
            action = "carry-body"
        mapping.append({"baseline_page": i, "action": action, "successor_pages": [start, len(writer.pages)]})
    for source in appended:
        start = len(writer.pages) + 1
        for p in bc.markdown_pdf((bundle / "sources" / source).read_text(encoding="utf-8"), bc.LETTER).pages:
            writer.add_page(p)
        mapping.append({"baseline_page": None, "action": "new-section", "source": source, "successor_pages": [start, len(writer.pages)]})
    total = len(writer.pages)
    for n, p in enumerate(writer.pages, start=1):
        bc.stamp(p, title, new_version, n, total, bc.LETTER)
    writer.add_metadata({
        "/Title": PDF_TITLE[key],
        "/Author": "Claude - successor document",
        "/Subject": PDF_SUBJECT[key],
        "/CreationDate": "D:20261204000000+0530",
    })
    target = out / f"{prefix}-v{new_version}.pdf"
    with target.open("wb") as f:
        writer.write(f)
    pred_map = {}
    for base_page, (pa, pb) in base_to_pred.items():
        new_range = next(m["successor_pages"] for m in mapping if m["baseline_page"] == base_page)
        for pp in range(pa, pb + 1):
            pred_map[str(pp)] = new_range
    sections = [m["successor_pages"] for m in mapping if m["baseline_page"] is None]
    pred_map[f"{a}-{b}"] = [sections[0][0], sections[-1][1]]
    return {
        "file": target.name, "pages": total, "sha256": bc.sha256(target), "predecessor": predecessor.name,
        "predecessor_sha256": PREDECESSOR_SHA[key], "baseline": basefile.name, "baseline_sha256": bc.BASELINE_SHA[key],
        "mapping": mapping, "predecessor_page_map": pred_map,
        "cover_source_sha256": bc.sha256(bundle / "sources" / f"{key}-cover.md"),
        "appended_sources": {s: hashlib.sha256((bundle / "sources" / s).read_bytes()).hexdigest() for s in appended},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo")
    ap.add_argument("out")
    args = ap.parse_args()
    repo = Path(args.repo).resolve()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    bundle = HERE.parent
    updates = json.loads((bundle / "sources" / "page-updates.json").read_text(encoding="utf-8"))
    documents = {key: build(key, repo, bundle, out, updates) for key in DOCS}
    manifest = {
        "inspected_source": f"Issue #831: the coverage and CI statements of HLD sections 12-13 and Test Strategy sections 8A, 15 and 16.2 checked against main {REPORT_PIN}; carried claims retain their own pins",
        "built": "2026-12-04", "label": LABEL, "footer": FOOTER,
        "page_updates_sha256": bc.sha256(bundle / "sources" / "page-updates.json"),
        "edits_sha256": bc.sha256(bundle / "sources" / "edits.json"),
        "documents": documents,
    }
    (out / "build-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="")
    print(json.dumps({k: {"pages": v["pages"], "sha256": v["sha256"]} for k, v in manifest["documents"].items()}, indent=2))


if __name__ == "__main__":
    main()
