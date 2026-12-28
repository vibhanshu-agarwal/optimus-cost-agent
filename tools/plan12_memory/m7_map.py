"""Plan 12.23 CP1, the project map's harness: `python -m tools.plan12_memory.m7_map keys --validate-manifest`.

`keys` checks the answer keys and, for their custodian, draws the sealed sets. Whoever builds the map runs it too, so it prints counts and
digests only; what is wrong with a set goes to the file named by `--detail`, which for a sealed set is the custodian's.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Final

from tools.plan12_memory.m7_map_keys import DRAWN, RELATIONS, SCHEMA, check_keys, draw, load_keys, open_project
from tools.plan12_memory.m7_probe import digest

REPOSITORY: Final = Path(__file__).resolve().parents[2]
MANIFEST: Final = Path("reports/plan12-memory-m7-map/manifest.json")


def validate(manifest: Mapping[str, Any], repository: Path) -> tuple[list[str], list[str]]:
    """What may be printed about every set, and what is wrong with it."""
    said: list[str] = []
    wrong: list[str] = []
    for name, entries in manifest["keys"].items():
        for entry in entries:
            path = repository / entry["path"]
            keys = load_keys(path, entry["repo"])
            same = digest(path) == entry["sha256"]
            found = check_keys(keys, open_project(manifest, entry["repo"], repository), practice=name == "practice")
            kinds = Counter(key.kind for key in keys)
            if name in DRAWN:
                found += [f"{kinds[kind]} of {DRAWN[name]} {kind} questions" for kind in RELATIONS if kinds[kind] != DRAWN[name]]
            objections = Counter(what.partition(":")[0] for what in found)
            # The custodian judged these questions sound; the set is sealed, so the objection stays on record instead of being edited away.
            accepted = {key for key, count in entry.get("accepted", {}).items() if objections[key] == count}
            kept = [what for what in found if what.partition(":")[0] not in accepted]
            state = f"digest {'ok' if same else 'DIFFERS'}, {len(kept)} things wrong"
            state += f", {len(found) - len(kept)} accepted by the custodian" if accepted else ""
            said.append(f"{name} {entry['repo']}: {len(keys)} questions, {state}")
            wrong += [] if same else [f"{name} {entry['repo']}: the digest differs"]
            wrong += [f"{name} {entry['repo']}: {what}" for what in kept]
    return said, wrong


def draw_sets(custody: Path) -> list[str]:
    """Writes each project's two sealed sets from what its authors sent, less the struck questions."""
    received = [
        path for repo in ("hadoop", "optimus") for path in (custody / f"{repo}-a.json", custody / f"{repo}-b.json") if path.is_file()
    ]
    keys = [key for path in received for key in load_keys(path, path.stem.rpartition("-")[0])]
    struck = set(json.loads((custody / "struck.json").read_text(encoding="utf-8")))
    if unknown := struck - {key.id for key in keys}:
        raise SystemExit(f"refused: {len(unknown)} struck questions are not in any set")
    snapshots = {path.stem.rpartition("-")[0]: json.loads(path.read_text(encoding="utf-8"))["snapshot"] for path in received}
    cp1, cp3, short = draw(keys, struck)
    said = []
    for name, drawn in (("cp1", cp1), ("cp3", cp3)):
        for repo, snapshot in snapshots.items():
            path = custody / f"{name}-{repo}.json"
            if path.exists():
                raise SystemExit(f"refused: {path.name} is already written, and a sealed set is written once")
            cases = [key.raw for key in drawn if key.repo == repo]
            path.write_text(
                json.dumps({"schema": SCHEMA, "snapshot": snapshot, "cases": cases}, ensure_ascii=False, indent=1) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            said.append(f"{path.name}: {len(cases)} questions, hex:{hashlib.sha256(path.read_bytes()).hexdigest()}")
    return [*said, *(f"SHORT {what}" for what in short)]


def _keys(options: argparse.Namespace) -> int:
    if options.draw is not None:
        print("\n".join(draw_sets(options.draw)))
        return 0
    manifest = json.loads((options.repository / options.manifest).read_text(encoding="utf-8"))
    said, wrong = validate(manifest, options.repository)
    print("\n".join(said))
    if options.detail is not None:
        options.detail.write_text("\n".join(wrong) + "\n", encoding="utf-8", newline="\n")
    return 1 if wrong else 0


def main(arguments: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="m7_map", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    keys = commands.add_parser("keys", help="check the answer keys, or draw the sealed sets")
    what = keys.add_mutually_exclusive_group(required=True)
    what.add_argument("--validate-manifest", action="store_true")
    what.add_argument("--draw", type=Path, metavar="CUSTODY")
    keys.add_argument("--detail", type=Path)
    keys.add_argument("--manifest", type=Path, default=MANIFEST)
    keys.add_argument("--repository", type=Path, default=REPOSITORY)
    keys.set_defaults(run=_keys)
    options = parser.parse_args(arguments)
    return int(options.run(options))


if __name__ == "__main__":
    raise SystemExit(main())
