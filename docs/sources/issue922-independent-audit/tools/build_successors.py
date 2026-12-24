"""Build the paired #922 successors using the filed #831 maps and PDF renderer."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from pypdf import PdfReader, PdfWriter

if TYPE_CHECKING:
    from collections.abc import Callable

HERE = Path(__file__).resolve().parent
LABEL = "ISSUE #922 SUCCESSOR"
FOOTER = "#922 independent dependency audit | 2026-12-24"
SOURCE_PIN = "be7f7c3a617d34cbb97e3d3c14ad1b1ecb442b28"  # pragma: allowlist secret - public Git commit
EDITIONS = {
    "hld": ("Architecture (HLD)", "2.28", "HLD sections 12 and 13"),
    "test": ("Test Strategy", "1.13", "Test Strategy sections 8A, 16.2 and 16.3"),
}
# The filed #831 versions, independently pinned in the #831 validation record.
PREDECESSOR_PDFS = {
    "hld": "b0582e196242100937c456af79ca524a069cd90ee8b282aa5f42bdf010a534b5",  # pragma: allowlist secret - public artifact digest
    "test": "bcf61616ea72af5f4af66656c2a99d62e4d8e256119a86c0acc9a8a831bfad7c",  # pragma: allowlist secret - public artifact digest
}


def read_json(path: Path) -> dict:
    return json.loads(path.read_bytes())


def run_document_tool(repo: Path, script: Path, out: Path) -> None:
    subprocess.run([sys.executable, "-X", "utf8", "-I", str(script), str(repo), str(out)], check=True)


def normalized_body(reader: PdfReader, page_number: int) -> str:
    text = reader.pages[page_number - 1].extract_text() or ""
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if (
            line.startswith(("Optimus - ", "Optimus-Cost-Agent - ", "Plan 12 | "))
            or line in {FOOTER, "#831 CI job split | 2026-12-04"}
            or re.fullmatch(r"(Page \d+ of \d+|v\d+\.\d+|\d+ / \d+)", line)
        ):
            continue
        lines.append(line)
    return re.sub(r"\s+", "", "\n".join(lines))


def build_document(
    key: str,
    old: dict,
    old_dir: Path,
    old_sources: Path,
    sources: Path,
    out: Path,
    renderer: dict,
    doc_path: Callable[[str], Path],
) -> dict:
    title, version, sections = EDITIONS[key]
    sha256 = renderer["sha256"]
    paper = renderer["LETTER"]
    rendered_pages = renderer["markdown_pdf"]
    native_pdf = doc_path(old["baseline"])
    if sha256(native_pdf) != old["baseline_sha256"]:
        raise ValueError(f"native baseline hash mismatch for {key}")
    native = PdfReader(native_pdf)

    reproduced = old_dir / old["file"]
    predecessor = doc_path(old["file"])
    if sha256(reproduced) != PREDECESSOR_PDFS[key] or reproduced.read_bytes() != predecessor.read_bytes():
        raise ValueError(f"#831 must reproduce the exact filed predecessor for {key}")
    previous = PdfReader(predecessor)
    previous_pages = read_json(old_sources / "page-updates.json")[key]
    edited_pages = read_json(sources / "page-updates.json")[key]
    if edited_pages.keys() != previous_pages.keys():
        raise ValueError(f"changed native-page source inventory for {key}")

    writer = PdfWriter()
    mapping = []
    predecessor_map = {}
    for item in old["mapping"]:
        start = len(writer.pages) + 1
        baseline_page = item["baseline_page"]
        page_source = None
        if item["action"] == "replace-cover":
            name = f"{key}-cover.md"
            current, prior = (sources / name).read_bytes(), (old_sources / name).read_bytes()
            page_source = current
        elif item["action"] == "new-section":
            name = item["source"]
            current, prior = (sources / name).read_bytes(), (old_sources / name).read_bytes()
            page_source = current
        elif item["action"] == "replace-body":
            name = "page-updates.json"
            current = edited_pages[str(baseline_page)].encode("utf-8")
            prior = previous_pages[str(baseline_page)].encode("utf-8")
            page_source = current
        elif item["action"] == "carry-body":
            writer.add_page(native.pages[baseline_page - 1])
            renderer["remove_controls"](writer.pages[-1])
        else:
            raise ValueError(f"unknown predecessor page action: {item['action']}")

        entry = {**item, "predecessor_pages": item["successor_pages"], "successor_pages": [start, start]}
        if page_source is not None:
            for page in rendered_pages(page_source.decode("utf-8"), paper).pages:
                writer.add_page(page)
            entry.update(
                source=name,
                predecessor_source_sha256=hashlib.sha256(prior).hexdigest(),
                source_sha256=hashlib.sha256(current).hexdigest(),
                body_changed=current != prior,
            )
        else:
            entry["body_changed"] = False
        entry["successor_pages"][1] = len(writer.pages)
        mapping.append(entry)
        first, last = entry["predecessor_pages"]
        for number in range(first, last + 1):
            if str(number) in predecessor_map:
                raise ValueError(f"predecessor page mapped twice for {key}: {number}")
            predecessor_map[str(number)] = entry["successor_pages"]

    if len(predecessor_map) != len(previous.pages) or set(predecessor_map) != {str(n) for n in range(1, len(previous.pages) + 1)}:
        raise ValueError(f"incomplete predecessor mapping for {key}")
    total = len(writer.pages)
    for number, page in enumerate(writer.pages, 1):
        renderer["stamp"](page, title, version, number, total, paper)
    writer.add_metadata(
        {
            "/Title": f"Optimus - {title} v{version} - independent dependency audit",
            "/Author": "Optimus Cost Agent documentation",
            "/Subject": f"Issue #922: {sections} at main be7f7c3. Carried text retains its own pins.",
            "/CreationDate": "D:20261224000000+00'00'",
        }
    )
    target = out / re.sub(r"-v\d+\.\d+\.pdf$", f"-v{version}.pdf", predecessor.name)
    with target.open("wb") as stream:
        writer.write(stream)

    successor = PdfReader(target)
    for entry in mapping:
        if entry["body_changed"]:
            continue
        previous_first, previous_last = entry["predecessor_pages"]
        new_first, new_last = entry["successor_pages"]
        old_pages = range(previous_first, previous_last + 1)
        new_pages = range(new_first, new_last + 1)
        if len(old_pages) != len(new_pages):
            raise ValueError(f"carried page count changed for {key} at predecessor pages {previous_first}-{previous_last}")
        for old_num, new_num in zip(old_pages, new_pages, strict=True):
            if normalized_body(previous, old_num) != normalized_body(successor, new_num):
                raise ValueError(f"carried body drift for {key} at predecessor page {old_num}")

    return {
        "file": target.name,
        "pages": total,
        "sha256": sha256(target),
        "predecessor": predecessor.name,
        "predecessor_sha256": PREDECESSOR_PDFS[key],
        "baseline": native_pdf.name,
        "baseline_sha256": old["baseline_sha256"],
        "mapping": mapping,
        "predecessor_page_map": predecessor_map,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    repo, out = args.repo.resolve(), args.out.resolve()
    sys.path.insert(0, str(repo))
    from tools.doc_paths import doc_path  # The isolated documentation interpreter loads the checkout's helper.

    docs_sources = repo / "docs/sources"
    old_bundle = docs_sources / "issue831-ci-job-split"
    sources = HERE.parent / "sources"
    verify_sources = runpy.run_path(str(HERE / "derive_sources.py"))["verify_sources"]
    require_pass = runpy.run_path(str(HERE / "validate_receipt.py"))["require_pass"]
    verify_sources(old_bundle / "sources", sources)

    out.mkdir(parents=True, exist_ok=False)
    old_dir = out / "rebuilt-831"
    render_tools = docs_sources / "capability-evidence-correction/tools"
    run_document_tool(repo, old_bundle / "tools/build_successors.py", old_dir)
    run_document_tool(repo, render_tools / "validate_corrections.py", old_dir)
    require_pass(read_json(old_dir / "document-validation.json"))
    old_manifest = read_json(old_dir / "build-manifest.json")

    renderer = runpy.run_path(str(render_tools / "build_corrections.py"))
    renderer["stamp"].__globals__.update(LABEL=LABEL, FOOTER=FOOTER)
    renderer["register_fonts"]()
    documents = {
        key: build_document(key, old_manifest["documents"][key], old_dir, old_bundle / "sources", sources, out, renderer, doc_path)
        for key in EDITIONS
    }
    manifest = {
        "inspected_source": f"Issue #922: independent audit at main {SOURCE_PIN}. Carried claims retain their own pins.",
        "built": "2026-12-24",
        "label": LABEL,
        "footer": FOOTER,
        "sources": {path.name: renderer["sha256"](path) for path in sorted(sources.iterdir()) if path.is_file()},
        "documents": documents,
    }
    (out / "build-manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8", newline="\n")
    print(json.dumps({key: {"pages": doc["pages"], "sha256": doc["sha256"]} for key, doc in documents.items()}, indent=2))


if __name__ == "__main__":
    main()
