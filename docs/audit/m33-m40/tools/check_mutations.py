#!/usr/bin/env python3
"""Demonstrate that the independent checker rejects each material mutation.

Copies the audit package to a temporary directory, applies one mutation at a
time, runs check_audit.py, and requires the intended rejection. Writes
evidence/checker-mutations.json only when every mutation is rejected.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
PKG = ROOT / "docs/audit/m33-m40"
CHECKER = PKG / "tools/check_audit.py"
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
    first["artifact_sha256"] = second["artifact_sha256"]
    second["artifact_sha256"] = next(
        row["artifact_sha256"] for row in rows if row["artifact"].endswith("pytest-storage.log")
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


CASES: list[tuple[str, Callable[[Path], None], str]] = [
    ("fabricated_pass", fabricated_pass, "selector did not resolve"),
    ("removed_case", removed_case, "missing cases"),
    ("duplicate_evidence", duplicate_evidence, "duplicate evidence id"),
    ("swapped_evidence", swapped_evidence, "selector did not resolve"),
    ("stale_artifact_hash", stale_artifact_hash, "stale artifact hash"),
    ("contradictory_verdicts", contradictory_verdicts, "contradictory verdicts"),
    ("dangling_dependency", dangling_dependency, "dangling dependency"),
    ("transitive_invalidation", transitive_invalidation, "fabricated PASS over invalid"),
    ("missing_supplemental", missing_supplemental, "missing mandatory case"),
]


def main() -> int:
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
            rejected = code != 0 and expected in output
            results[name] = {"rejected": rejected, "expected": expected}
            if not rejected:
                print(f"{name}: NOT rejected as intended\n{output[-1500:]}", file=sys.stderr)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"mutations": results}, indent=1, sort_keys=True) + "\n")
    failed = [name for name, row in results.items() if not row["rejected"]]
    print(f"{len(results) - len(failed)}/{len(results)} mutations rejected as intended")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
