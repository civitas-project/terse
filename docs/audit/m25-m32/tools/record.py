#!/usr/bin/env python3
"""Update observed results in obligations.jsonl without touching expectations.

Usage:
    record.py set AUD-D08-01 --status PASS --observed "170 for disjoint" \
        --evidence "tests/test_core_evaluation.py::test_brief_disjoint_and_subset_totals"

Statuses: PASS, FAIL, UNPROVEN, NOT_APPLICABLE.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

PATH = Path(__file__).resolve().parent.parent / "obligations.jsonl"
FROZEN = {
    "id",
    "domain",
    "claim",
    "invariant",
    "boundary",
    "failure_case",
    "precondition",
    "expected",
    "command",
    "dependants",
    "mandatory",
}


def load() -> list[dict[str, object]]:
    return [json.loads(line) for line in PATH.read_text(encoding="utf-8").splitlines() if line]


def save(rows: list[dict[str, object]]) -> None:
    PATH.write_text(
        "\n".join(json.dumps(row, sort_keys=False) for row in rows) + "\n", encoding="utf-8"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    setter = sub.add_parser("set")
    setter.add_argument("ids", nargs="+")
    setter.add_argument(
        "--status", required=True, choices=["PASS", "FAIL", "UNPROVEN", "NOT_APPLICABLE"]
    )
    setter.add_argument("--observed", default=None)
    setter.add_argument("--evidence", default=None)
    args = parser.parse_args()
    rows = load()
    index = {row["id"]: row for row in rows}
    for case_id in args.ids:
        if case_id not in index:
            raise SystemExit(f"unknown obligation {case_id}")
        row = index[case_id]
        if args.status == "PASS" and (args.observed is None or args.evidence is None):
            raise SystemExit(f"{case_id}: PASS needs --observed and --evidence")
        row["status"] = args.status
        if args.observed is not None:
            row["observed"] = args.observed
        if args.evidence is not None:
            row["evidence"] = args.evidence
    save(rows)
    print(f"updated {len(args.ids)} obligations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
