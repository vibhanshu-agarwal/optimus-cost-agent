"""Derive #722 sources from the #841 LLD sources and exact edits of one page."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

CARRIED = ("lld-13-context-integration.md", "lld-14-capability-status.md")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    repo = args.repo.resolve()
    predecessor = repo / "docs/sources/issue841-web-permission-matrix/sources"
    bundle = Path(__file__).resolve().parents[1]
    files = {name: (predecessor / name).read_text(encoding="utf-8") for name in CARRIED}
    pages = json.loads((predecessor / "page-updates.json").read_text(encoding="utf-8"))["lld"]
    edits = json.loads((bundle / "sources/edits.json").read_text(encoding="utf-8"))
    for edit in edits:
        if (edit.get("file"), edit.get("document"), edit.get("page")) != ("page-updates.json", "lld", "19"):
            raise ValueError("issue #722 may edit only LLD native baseline page 19")
        if pages["19"].count(edit["old"]) != 1:
            raise ValueError("expected exactly one occurrence of each edit's old text")
        pages["19"] = pages["19"].replace(edit["old"], edit["new"])
    files["page-updates.json"] = json.dumps({"lld": pages}, indent=2, ensure_ascii=False) + "\n"
    for name, text in files.items():
        if text.encode("utf-8") != (bundle / "sources" / name).read_bytes():
            raise ValueError(f"derived source differs from filed source: {name}")
    for name in CARRIED:
        if (bundle / "sources" / name).read_bytes() != (predecessor / name).read_bytes():
            raise ValueError(f"carried source differs from #841 source: {name}")
    args.out.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (args.out / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"Verified and reproduced {len(files)} complete source files; {len(edits)} exact edits")


if __name__ == "__main__":
    main()
