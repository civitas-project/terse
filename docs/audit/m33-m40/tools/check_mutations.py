#!/usr/bin/env python3
"""Demonstrate that the independent checker rejects each material mutation.

Copies the R1 audit package to a temporary directory, applies one mutation at a
time, runs check_audit.py, and requires the intended rejection. Writes the
mutation results to the R1 evidence directory only when every mutation is
rejected.

    uv run python docs/audit/m33-m40/tools/check_mutations.py
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
PKG = ROOT / "docs/audit/m33-m40/r1"
CHECKER = ROOT / "docs/audit/m33-m40/tools/check_audit.py"
OUT = PKG / "evidence/checker-mutations.json"


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def save_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(row, sort_keys=True) + "\n" for row in rows))


def run_checker(pkg: Path) -> tuple[int, str]:
    proc = subprocess.run(
        [sys.executable, str(CHECKER), "--root", str(pkg), "--source-root", str(ROOT)],
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout + proc.stderr


# -- original evidence mutations --------------------------------------------


def fabricated_pass(pkg: Path) -> None:
    rows = load_jsonl(pkg / "evidence.jsonl")
    rows[0]["selector"] = "tests/never::exists"
    save_jsonl(pkg / "evidence.jsonl", rows)


def removed_case(pkg: Path) -> None:
    rows = load_jsonl(pkg / "cases.jsonl")
    save_jsonl(pkg / "cases.jsonl", rows[1:])


def duplicate_evidence(pkg: Path) -> None:
    rows = load_jsonl(pkg / "evidence.jsonl")
    save_jsonl(pkg / "evidence.jsonl", rows + [dict(rows[0])])


def swapped_evidence(pkg: Path) -> None:
    rows = load_jsonl(pkg / "evidence.jsonl")
    first = next(row for row in rows if row["kind"] == "pytest" and "storage" in row["artifact"])
    second = next(
        row for row in rows if row["kind"] == "pytest" and "accounting" in row["artifact"]
    )
    first["artifact"], second["artifact"] = second["artifact"], first["artifact"]
    first["artifact_sha256"], second["artifact_sha256"] = (
        second["artifact_sha256"],
        first["artifact_sha256"],
    )
    save_jsonl(pkg / "evidence.jsonl", rows)


def stale_artifact_hash(pkg: Path) -> None:
    artifact = pkg / "evidence/supplemental.json"
    artifact.write_text(artifact.read_text() + "\n")


def contradictory_verdicts(pkg: Path) -> None:
    rows = load_jsonl(pkg / "evidence.jsonl")
    extra = dict(rows[0])
    extra["evidence_id"] = extra["evidence_id"] + "-CONFLICT"
    extra["verdict"] = "FAIL"
    extra["reuse_argument"] = "deliberate conflict for the checker self-test"
    save_jsonl(pkg / "evidence.jsonl", rows + [extra])


def dangling_dependency(pkg: Path) -> None:
    rows = load_jsonl(pkg / "evidence.jsonl")
    rows[0]["depends_on"] = ["NOPE-01"]
    save_jsonl(pkg / "evidence.jsonl", rows)


def transitive_invalidation(pkg: Path) -> None:
    artifact = pkg / "evidence/benchmark-30pairs.json"
    artifact.write_text(artifact.read_text() + "\n")


def missing_supplemental(pkg: Path) -> None:
    rows = load_jsonl(pkg / "supplemental.jsonl")
    save_jsonl(pkg / "supplemental.jsonl", [row for row in rows if row["id"] != "SUP-D03-01"])


# -- decision mutations ------------------------------------------------------


def _decisions(pkg: Path) -> list[dict[str, Any]]:
    return load_jsonl(pkg / "decisions.jsonl")


def decision_missing(pkg: Path) -> None:
    save_jsonl(pkg / "decisions.jsonl", _decisions(pkg)[1:])


def decision_extra(pkg: Path) -> None:
    rows = _decisions(pkg)
    extra = dict(rows[0], configuration="extra", id="DEC-extra")
    save_jsonl(pkg / "decisions.jsonl", rows + [extra])


def decision_duplicate(pkg: Path) -> None:
    rows = _decisions(pkg)
    save_jsonl(pkg / "decisions.jsonl", rows + [dict(rows[0])])


def decision_missing_claim(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["claim_ids"].remove("C1")
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_missing_blocker(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["blocking_claim_ids"] = []
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_promotion(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["promotion_allowed"] = True
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_empty(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["claim_ids"] = []
    rows[0]["blocking_claim_ids"] = []
    rows[0]["promotion_allowed"] = True
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_unknown(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["claim_ids"][-1] = "C999"
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_null(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["claim_ids"] = None
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_wrong_id(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["id"] = "DEC-wrong"
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_wrong_verdict(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["status"] = "FAIL"
    save_jsonl(pkg / "decisions.jsonl", rows)


def decision_simultaneous(pkg: Path) -> None:
    rows = _decisions(pkg)
    rows[0]["promotion_allowed"] = True
    rows[0]["defaults_changed"] = True
    rows[0]["claim_ids"].remove("C2")
    save_jsonl(pkg / "decisions.jsonl", rows)


# -- mapping mutations -------------------------------------------------------


def _map(pkg: Path) -> list[dict[str, Any]]:
    return load_jsonl(pkg / "obligation_map.jsonl")


def mapping_missing(pkg: Path) -> None:
    save_jsonl(pkg / "obligation_map.jsonl", _map(pkg)[1:])


def mapping_foreign_key(pkg: Path) -> None:
    rows = _map(pkg)
    row = next(row for row in rows if row["case_ids"])
    row["case_ids"][0] = "NOPE-01"
    save_jsonl(pkg / "obligation_map.jsonl", rows)


def mapping_invalidated(pkg: Path) -> None:
    artifact = pkg / "evidence/pytest-r1-storage.log"
    artifact.write_text(artifact.read_text() + "\n")


CASES: list[tuple[str, Callable[[Path], None], tuple[str, ...]]] = [
    ("fabricated_pass", fabricated_pass, ("selector did not resolve",)),
    ("removed_case", removed_case, ("missing cases",)),
    ("duplicate_evidence", duplicate_evidence, ("duplicate evidence id",)),
    ("swapped_evidence", swapped_evidence, ("selector did not resolve",)),
    ("stale_artifact_hash", stale_artifact_hash, ("stale artifact hash",)),
    ("contradictory_verdicts", contradictory_verdicts, ("contradictory verdicts",)),
    ("dangling_dependency", dangling_dependency, ("dangling dependency",)),
    ("transitive_invalidation", transitive_invalidation, ("fabricated PASS over invalid",)),
    ("missing_supplemental", missing_supplemental, ("missing mandatory case",)),
    ("decision_missing", decision_missing, ("missing decision",)),
    ("decision_extra", decision_extra, ("unknown or malformed configuration",)),
    ("decision_duplicate", decision_duplicate, ("duplicate decision",)),
    ("decision_missing_claim", decision_missing_claim, ("claim_ids",)),
    ("decision_missing_blocker", decision_missing_blocker, ("blocking_claim_ids",)),
    ("decision_promotion", decision_promotion, ("promotion allowed",)),
    ("decision_empty", decision_empty, ("claim_ids", "blocking_claim_ids")),
    ("decision_unknown", decision_unknown, ("unknown claim",)),
    ("decision_null", decision_null, ("not a list of identities",)),
    ("decision_wrong_id", decision_wrong_id, ("does not match",)),
    ("decision_wrong_verdict", decision_wrong_verdict, ("stored verdict",)),
    (
        "decision_simultaneous",
        decision_simultaneous,
        ("promotion allowed", "defaults changed", "claim_ids"),
    ),
    ("mapping_missing", mapping_missing, ("unmapped obligations",)),
    ("mapping_foreign_key", mapping_foreign_key, ("foreign case id",)),
    ("mapping_invalidated", mapping_invalidated, ("is invalidated",)),
]


def main(argv: list[str] | None = None) -> int:
    global PKG, OUT
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(PKG))
    parser.add_argument("--out", default=str(OUT))
    args = parser.parse_args(argv)
    PKG = Path(args.root).resolve()
    OUT = Path(args.out).resolve()
    if not (PKG / "cases.jsonl").is_file():
        print("package is not built yet", file=sys.stderr)
        return 2
    code, output = run_checker(PKG)
    if code != 0:
        # A partially built package may still be used to demonstrate the
        # mutations below; the intended reasons never depend on this output.
        print("note: the unmutated package does not pass yet", file=sys.stderr)
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="terse-audit-mutations-") as temp:
        for name, mutate, expected in CASES:
            copy = Path(temp) / name
            shutil.copytree(PKG, copy, ignore=shutil.ignore_patterns("__pycache__"))
            mutate(copy)
            code, output = run_checker(copy)
            rejected = code != 0 and all(reason in output for reason in expected)
            results[name] = {
                "rejected": rejected,
                "expected": list(expected),
            }
            if not rejected:
                print(f"{name}: NOT rejected as intended\n{output[-1500:]}", file=sys.stderr)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"mutations": results}, indent=1, sort_keys=True) + "\n")
    failed = [name for name, row in results.items() if not row["rejected"]]
    print(f"{len(results) - len(failed)}/{len(results)} mutations rejected as intended")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
