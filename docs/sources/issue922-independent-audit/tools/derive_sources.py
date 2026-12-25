"""Derive the #922 sources from the pinned #831 sources and exact edit ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

# Public repository artifact digests from the filed #831 validation record.
PREDECESSOR_SOURCES = {
    "hld-14-context-engine.md": "9f6029e296178f617efa97835c74ecccae04cd68b2a2cab9fb8fdbec1f1a0db4",  # pragma: allowlist secret - public artifact digest
    "hld-15-capability-status.md": "023aa0619d3d5e3801856a37c804aa692c05be89fe10044c68fcb1fcca1ca7f3",  # pragma: allowlist secret - public artifact digest
    "hld-cover.md": "c3874260a59ffcc9d5d7e076fd2d42571209116e7741b99327fbce81aba9b025",  # pragma: allowlist secret - public artifact digest
    "page-updates.json": "d348c5d44b7f0cc0b45203735d3b5dd06d2e6c17ead0ca3294ac8c2f62ec9273",  # pragma: allowlist secret - public artifact digest
    "test-15-context-evidence.md": "88591109f153947eca79a9a8e700af1a8febfc2b6c5adbdd6fad80af2116a5b6",  # pragma: allowlist secret - public artifact digest
    "test-16-capability-status.md": "6154103d14f7926d88e8c3f1ec0190769ac52455250c9f91c43e8d79e81c5b8e",  # pragma: allowlist secret - public artifact digest
    "test-cover.md": "50d97e20957391bdb71d3bcb81c601095476c12f85f350ff8f8636a1c55f6f0d",  # pragma: allowlist secret - public artifact digest
}


def derive(predecessor: Path, ledger: Path) -> dict[str, bytes]:
    sources: dict[str, str] = {}
    for name, digest in PREDECESSOR_SOURCES.items():
        raw = (predecessor / name).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(f"predecessor source hash mismatch: {name}")
        sources[name] = raw.decode("utf-8")

    page_file = "page-updates.json"
    pages = json.loads(sources.pop(page_file))
    changes = json.loads(ledger.read_bytes())
    if not isinstance(changes, list) or not changes:
        raise ValueError("expected a nonempty exact edit ledger")

    seen = set()
    for change in changes:
        name = change["file"]
        old = change["old"]
        new = change["new"]
        if name == page_file:
            document, page = change["document"], change["page"]
            where = f"{document}:{page}"
            source = pages[document][page]
        else:
            where = name
            source = sources[name]
        target = (where, old)
        if not old or source.count(old) != 1 or target in seen:
            raise ValueError(f"expected exactly one edit target in {where}")
        seen.add(target)
        updated = source.replace(old, new, 1)
        if name == page_file:
            pages[document][page] = updated
        else:
            sources[name] = updated

    sources[page_file] = json.dumps(pages, indent=2, ensure_ascii=False)
    return {name: source.encode("utf-8") for name, source in sources.items()}


def verify_sources(predecessor: Path, filed: Path) -> dict[str, bytes]:
    outputs = derive(predecessor, filed / "edits.json")
    for name, expected in outputs.items():
        if (filed / name).read_bytes() != expected:
            raise ValueError(f"filed source differs from exact derivation: {name}")
    return outputs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    predecessor = args.repo / "docs/sources/issue831-ci-job-split/sources"
    filed = Path(__file__).resolve().parents[1] / "sources"
    sources = verify_sources(predecessor, filed)
    args.out.mkdir(parents=True, exist_ok=False)
    for name, source in sources.items():
        (args.out / name).write_bytes(source)
    count = len(json.loads((filed / "edits.json").read_bytes()))
    print(f"Reproduced {len(sources)} exact filed sources from {count} edits")


if __name__ == "__main__":
    main()
