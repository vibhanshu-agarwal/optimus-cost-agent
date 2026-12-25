"""Require explicit PASS results from the filed PDF validator."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def require_pass(receipt: dict) -> dict:
    results = receipt.get("results")
    if (
        receipt.get("status") != "PASS"
        or receipt.get("failures") != []
        or not isinstance(results, list)
        or len(results) != 2
        or not all(isinstance(row, dict) and row.get("status") == "PASS" for row in results)
        or {row.get("document") for row in results} != {"hld", "test"}
    ):
        raise ValueError("both documents must pass PDF validation")
    return {row["document"]: row for row in results}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    results = require_pass(json.loads(args.receipt.read_bytes()))
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
