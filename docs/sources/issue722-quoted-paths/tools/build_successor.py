"""Build the LLD v2.52 successor from archived LLD v2.41 and the #722 source bundle.

The builder verifies v2.51 by rebuilding it from #841 sources, then applies the #722 page edits. It reuses the filed renderer and validation contract from capability-evidence-correction.

Usage: build_successor.py REPO_ROOT OUT_DIR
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

LABEL = "ISSUE #722 SUCCESSOR"
FOOTER = "#722 quoted directive paths | 2026-12-13"
REPORT_PIN = "7e498718acd9a739123cbbc36269f757664c4702"  # pragma: allowlist secret
PDF_TITLE = "Optimus - Low-Level Design v2.52 - issue 722 quoted directive paths"
PDF_SUBJECT = "Issue #722: §4B states the quoted directive path form at main 7e49871; other content retains its original source pins."
# key: (file prefix, baseline version, predecessor version, new version, title, [appended sources])
DOCS = {
    "lld": ("Optimus-Cost-Agent-LLD", "2.41", "2.51", "2.52", "Low-Level Design", ["lld-13-context-integration.md", "lld-14-capability-status.md"]),
}
PREDECESSOR_SHA = "5e1bd85d3bd37a43b4f99d296a34bc6cb4e33e7cfad6c9b0580689a116be805c"  # pragma: allowlist secret


def predecessor_page_map(key: str, repo: Path) -> tuple[dict[int, tuple[int, int]], tuple[int, int]]:
    """Rebuild the filed v2.51 source to obtain its verified baseline page map."""
    if key != "lld":
        raise ValueError(f"issue #722 builds only LLD, not {key}")
    bundle = SOURCES / "issue841-web-permission-matrix"
    m841 = _load("issue841_build_for_722", bundle / "tools" / "build_successor.py")
    updates = json.loads((bundle / "sources" / "page-updates.json").read_text(encoding="utf-8"))
    m841.bc.register_fonts()
    with tempfile.TemporaryDirectory() as scratch:
        doc = m841.build("lld", repo, bundle, Path(scratch), updates)
    if doc["sha256"] != PREDECESSOR_SHA:
        raise AssertionError("the #841 source rebuild does not reproduce the v2.51 predecessor")
    pages = {item["baseline_page"]: tuple(item["successor_pages"]) for item in doc["mapping"] if item["baseline_page"] is not None}
    sections = [item["successor_pages"] for item in doc["mapping"] if item["baseline_page"] is None]
    return pages, (sections[0][0], sections[-1][1])


def build(key: str, repo: Path, bundle: Path, out: Path, updates: dict) -> dict:
    prefix, baseline_version, predecessor_version, new_version, title, appended = DOCS[key]
    basefile = repo / "docs" / "archive" / f"{prefix}-v{baseline_version}.pdf"
    if bc.sha256(basefile) != bc.BASELINE_SHA[key]:
        raise AssertionError(f"baseline hash mismatch for {basefile}")
    predecessor = repo / "docs" / f"{prefix}-v{predecessor_version}.pdf"
    if not predecessor.exists():
        predecessor = repo / "docs" / "archive" / f"{prefix}-v{predecessor_version}.pdf"
    if bc.sha256(predecessor) != PREDECESSOR_SHA:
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
        "/Title": PDF_TITLE,
        "/Author": "Optimus Cost Agent",
        "/Subject": PDF_SUBJECT,
        "/CreationDate": "D:20261213000000+0530",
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
        "predecessor_sha256": PREDECESSOR_SHA, "baseline": basefile.name, "baseline_sha256": bc.BASELINE_SHA[key],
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
        "inspected_source": f"Issue #722: LLD §4B checked against main {REPORT_PIN}; carried claims retain their own pins",
        "built": "2026-12-13", "label": LABEL, "footer": FOOTER,
        "page_updates_sha256": bc.sha256(bundle / "sources" / "page-updates.json"),
        "edits_sha256": bc.sha256(bundle / "sources" / "edits.json"),
        "documents": documents,
    }
    (out / "build-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="")
    print(json.dumps({k: {"pages": v["pages"], "sha256": v["sha256"]} for k, v in manifest["documents"].items()}, indent=2))


if __name__ == "__main__":
    main()
