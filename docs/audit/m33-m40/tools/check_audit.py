#!/usr/bin/env python3
"""Independent checker for the M33-M40 audit package.

It does not import the package builder. It verifies:
- the 105 historical obligations keep their identity and order, with only the
  two frozen dependant repairs;
- supplemental cases exist, have a real parent and a nonempty oracle;
- every expected case exists exactly once with a parent and all required fields;
- every case has exactly one primary evidence record (extra records need a
  recorded reuse argument) whose artifact hash and selector resolve;
- evidence is bound to one candidate/oracle/configuration and invalidated
  transitively when a dependency or provenance changes;
- claims and decisions cannot be PASS while their evidence is FAIL, UNPROVEN,
  STALE or INVALID; the four configuration decisions are present and defaults
  are never changed.

Usage:
    python docs/audit/m33-m40/tools/check_audit.py [--root .] [--source-root .]
        [--candidate-digest D] [--oracle O] [--configuration C]
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any

EXPECTED_OBLIGATIONS = 105
REPAIRED = {"AUD-D01-06": ["AUD-D03-01"], "AUD-D02-04": ["AUD-D03-01"]}
MANDATORY_SUPPLEMENTAL = ("SUP-D03-01", "SUP-D03-02")
PERFORMANCE_CASES = tuple(f"AUD-D14-{index:02d}" for index in range(1, 7))
REQUIRED_DECISIONS = (
    "oneshot:legacy",
    "oneshot:adaptive",
    "worker:legacy",
    "worker:adaptive",
)
REQUIRED_CLAIM_IDS = ("C1", "C2", "C3", "C4", "C5", "C6")
REQUIRED_BLOCKER_IDS = ("C7",)
# Domains reopened by this assignment (or preserved with mandatory regression
# coverage): an obligation there cannot be excluded by disposition.
REOPENED_DOMAINS = frozenset({"D01", "D02", "D03", "D05", "D07", "D08", "D09", "D10", "D14"})
ALLOWED_DISPOSITIONS = frozenset({"unchanged-outside-r1-scope", "unproven-live"})
CASE_FIELDS = (
    "parent",
    "precondition",
    "invariant",
    "forbidden_outcome",
    "smallest_example",
    "oracle",
    "method",
    "configuration",
    "expected_result",
)
EVIDENCE_FIELDS = (
    "evidence_id",
    "case_id",
    "kind",
    "command",
    "run_id",
    "environment",
    "candidate_tree",
    "input_checksum",
    "actual_result",
    "verdict",
    "reason",
    "valid_for",
)
DIGEST_SCOPE = (
    "src",
    "benchmarks",
    "tests",
    "docs/audit/m33-m40/tools",
)
DIGEST_FILES = (
    "docs/audit/m33-m40/obligations.jsonl",
    "docs/audit/m33-m40/supplemental.jsonl",
)


class Problems:
    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, code: str, message: str) -> None:
        self.items.append(f"{code}: {message}")


def rows(path: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_tree_digest(root: Path) -> str:
    h = hashlib.sha256()
    paths: list[Path] = []
    for entry in DIGEST_SCOPE:
        base = root / entry
        if base.is_dir():
            paths.extend(
                p
                for p in base.rglob("*")
                if p.is_file()
                and "__pycache__" not in p.parts
                and ".pytest_cache" not in p.parts
                and ".venv" not in p.parts
            )
        elif base.is_file():
            paths.append(base)
    for entry in DIGEST_FILES:
        path = root / entry
        if path.is_file():
            paths.append(path)
    for path in sorted(set(paths), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode())
        h.update(b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def resolve(data: Any, selector: str) -> Any:
    value = data
    for part in selector.split("."):
        value = value[int(part)] if isinstance(value, list) else value[part]
    return value


def compare(value: Any, spec: dict[str, Any], artifact: Any) -> tuple[bool, Any]:
    op = spec.get("op", "eq")
    other = resolve(artifact, spec["other"]) if "other" in spec else None
    expected = spec.get("value")
    if op == "eq":
        return value == expected, expected
    if op == "lt_other":
        return value < other * spec.get("factor", 1.0), other * spec.get("factor", 1.0)
    if op == "le_other":
        return value <= other * spec.get("factor", 1.0), other * spec.get("factor", 1.0)
    if op == "le_add":
        return value <= other + spec.get("add", 0.0), other + spec.get("add", 0.0)
    if not all(
        isinstance(item, (int, float)) and not isinstance(item, bool) for item in (value, expected)
    ):
        return False, expected
    return {
        "le": value <= expected,
        "lt": value < expected,
        "ge": value >= expected,
        "gt": value > expected,
    }.get(op, False), expected


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def check_obligations(pkg: Path, repo: Path, problems: Problems) -> set[str]:
    historical = rows(repo / "docs/audit/m25-m32/obligations.jsonl")
    current = rows(pkg / "obligations.jsonl")
    ids = [row.get("id") for row in current]
    if len(current) != EXPECTED_OBLIGATIONS:
        problems.add("obligations", f"expected {EXPECTED_OBLIGATIONS} rows, found {len(current)}")
    if len(set(ids)) != len(ids):
        problems.add("obligations", "duplicate obligation id")
    if ids != [row["id"] for row in historical]:
        problems.add("obligations", "identity or order differs from the historical manifest")
    known = {row["id"] for row in historical}
    for old, new in zip(historical, current, strict=False):
        if old["id"] != new.get("id"):
            continue
        repaired = REPAIRED.get(old["id"])
        expected = dict(old, dependants=repaired) if repaired else old
        if json.dumps(old, sort_keys=True) != json.dumps(new, sort_keys=True) and json.dumps(
            expected, sort_keys=True
        ) != json.dumps(new, sort_keys=True):
            problems.add("obligations", f"scope changed for {old['id']}")
    for row in current:
        if not row.get("mandatory"):
            problems.add("obligations", f"{row.get('id')}: mandatory scope is empty")
        for field in ("claim", "invariant", "precondition", "expected", "boundary", "failure_case"):
            if _empty(row.get(field)):
                problems.add("obligations", f"{row.get('id')}: empty {field}")
        for dependant in row.get("dependants", []):
            if dependant not in known:
                problems.add("obligations", f"{row['id']}: dangling edge {dependant}")
            if dependant == row["id"]:
                problems.add("obligations", f"{row['id']}: self edge")
    return known


def check_supplemental(pkg: Path, obligation_ids: set[str], problems: Problems) -> set[str]:
    data = rows(pkg / "supplemental.jsonl")
    ids = [row.get("id") for row in data]
    if len(set(ids)) != len(ids):
        problems.add("supplemental", "duplicate supplemental id")
    for mandatory in MANDATORY_SUPPLEMENTAL:
        if mandatory not in ids:
            problems.add("supplemental", f"missing mandatory case {mandatory}")
    for row in data:
        if row.get("parent") not in obligation_ids:
            problems.add("supplemental", f"{row.get('id')}: dangling parent {row.get('parent')}")
        for field in ("title", "invariant", "oracle", "method", "expected"):
            if _empty(row.get(field)):
                problems.add("supplemental", f"{row.get('id')}: empty {field}")
        if not row.get("mandatory"):
            problems.add("supplemental", f"{row.get('id')}: not marked mandatory")
    return set(ids)


def check_cases(
    pkg: Path,
    supplemental_ids: set[str],
    inventory_ids: set[str],
    problems: Problems,
) -> set[str]:
    data = rows(pkg / "cases.jsonl")
    ids = [row.get("id") for row in data]
    expected = inventory_ids | supplemental_ids | set(PERFORMANCE_CASES)
    if len(set(ids)) != len(ids):
        problems.add("cases", "duplicate case id")
    missing = sorted(expected - set(ids))
    extra = sorted(set(ids) - expected)
    if missing:
        problems.add("cases", f"missing cases {', '.join(missing)}")
    if extra:
        problems.add("cases", f"unexpected cases {', '.join(extra)}")
    known = set(ids)
    for row in data:
        parent = row.get("parent")
        if parent is not None and parent not in known:
            problems.add("cases", f"{row.get('id')}: dangling parent {parent}")
        for field in CASE_FIELDS:
            if field == "parent":
                continue
            if _empty(row.get(field)):
                problems.add("cases", f"{row.get('id')}: empty {field}")
    return known


def check_evidence(
    pkg: Path,
    case_ids: set[str],
    provenance: dict[str, Any],
    overrides: dict[str, Any],
    problems: Problems,
) -> dict[str, list[dict[str, Any]]]:
    data = rows(pkg / "evidence.jsonl")
    ids = [row.get("evidence_id") for row in data]
    if len(set(ids)) != len(ids):
        problems.add("evidence", "duplicate evidence id")
    by_case: dict[str, list[dict[str, Any]]] = {}
    for row in data:
        by_case.setdefault(str(row.get("case_id")), []).append(row)
    for case_id in sorted(case_ids):
        records = by_case.get(case_id, [])
        if not records:
            problems.add("evidence", f"{case_id}: no evidence record")
            continue
        for extra in records[1:]:
            if _empty(extra.get("reuse_argument")):
                problems.add("evidence", f"{case_id}: reused evidence without an argument")
    for row in data:
        label = row.get("evidence_id", "?")
        if row.get("case_id") not in case_ids:
            problems.add("evidence", f"{label}: unknown case {row.get('case_id')}")
        for field in EVIDENCE_FIELDS:
            if _empty(row.get(field)):
                problems.add("evidence", f"{label}: missing {field}")
        valid_for = row.get("valid_for") or {}
        for key, current in (
            ("candidate", provenance.get("candidate_tree_digest")),
            ("oracle", provenance.get("oracle")),
            ("configuration", provenance.get("configuration")),
        ):
            effective = overrides.get(key, current)
            if valid_for.get(key) != effective:
                row["_computed_status"] = "STALE"
                problems.add("evidence", f"{label}: stale {key} provenance")
        artifact = row.get("artifact")
        if artifact is None:
            if row.get("verdict") != "UNPROVEN":
                problems.add("evidence", f"{label}: no artifact for a {row.get('verdict')} verdict")
            continue
        path = pkg / artifact
        if not path.is_file():
            row["_computed_status"] = "INVALID"
            problems.add("evidence", f"{label}: artifact missing {artifact}")
            continue
        actual = digest(path)
        if actual != row.get("artifact_sha256"):
            row["_computed_status"] = "STALE"
            problems.add("evidence", f"{label}: stale artifact hash for {artifact}")
            continue
        resolved, reason = resolve_selector(row, path, problems)
        if not resolved:
            row["_computed_status"] = "INVALID"
            problems.add("evidence", f"{label}: selector did not resolve ({reason})")
            continue
        row.setdefault("_computed_status", "VALID")
        if row.get("status") and row["status"] != row["_computed_status"]:
            problems.add(
                "evidence",
                f"{label}: stored status {row['status']} but computed {row['_computed_status']}",
            )
    for case_id, records in by_case.items():
        verdicts = {row.get("verdict") for row in records}
        if len(verdicts) > 1:
            problems.add("evidence", f"{case_id}: contradictory verdicts {sorted(verdicts)}")
    return by_case


def resolve_selector(row: dict[str, Any], path: Path, problems: Problems) -> tuple[bool, str]:
    kind = row.get("kind")
    selector = str(row.get("selector") or "")
    if kind == "pytest":
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith(selector + " ") and "PASSED" in line:
                return True, ""
        return False, "no PASSED line for the node id"
    if kind == "audit-row":
        for entry in rows(path):
            if entry.get("id") == selector:
                return entry.get("status") == "PASS", f"status {entry.get('status')}"
        return False, "audit row absent"
    if kind == "proof":
        artifact = json.loads(path.read_text(encoding="utf-8"))
        section = resolve(artifact, selector)
        for key, expected in (row.get("expect") or {}).items():
            if section.get(key) != expected:
                return False, f"{key}={section.get(key)!r} expected {expected!r}"
        return True, ""
    if kind == "json-compare":
        artifact = json.loads(path.read_text(encoding="utf-8"))
        observed = resolve(artifact, selector)
        ok, bound = compare(observed, row.get("compare") or {}, artifact)
        if row.get("observed_value") != observed:
            problems.add(
                "evidence", f"{row.get('evidence_id')}: observed_value is not the artifact value"
            )
        return ok, f"observed {observed!r} bound {bound!r}"
    if kind == "text":
        return selector in path.read_text(encoding="utf-8", errors="replace"), "substring absent"
    if kind == "command":
        for entry in rows(path):
            if entry.get("id") == selector:
                return entry.get("exit") == 0, f"exit {entry.get('exit')}"
        return False, "command id absent"
    return False, f"unknown kind {kind}"


def propagate_dependencies(
    by_case: dict[str, list[dict[str, Any]]], problems: Problems
) -> dict[str, str]:
    graph: dict[str, list[str]] = {}
    for case_id, records in by_case.items():
        graph[case_id] = [dep for row in records for dep in (row.get("depends_on") or [])]
        for dep in graph[case_id]:
            if dep not in by_case:
                problems.add("dependencies", f"{case_id}: dangling dependency {dep}")
    visiting: set[str] = set()
    final: dict[str, str] = {}

    def visit(node: str) -> str:
        if node in final:
            return final[node]
        if node in visiting:
            problems.add("dependencies", f"cycle through {node}")
            return "INVALID"
        visiting.add(node)
        own = "VALID"
        for row in by_case.get(node, []):
            if row.get("_computed_status") != "VALID":
                own = "INVALID"
        for dep in graph.get(node, []):
            if dep in by_case and visit(dep) != "VALID":
                own = "INVALID"
        visiting.discard(node)
        final[node] = own
        return own

    for node in sorted(graph):
        visit(node)
    return final


def check_claims(
    pkg: Path,
    by_case: dict[str, list[dict[str, Any]]],
    final: dict[str, str],
    problems: Problems,
) -> dict[str, dict[str, Any]]:
    data = rows(pkg / "claims.jsonl")
    claims = {row.get("id"): row for row in data}
    if len(claims) != len(data):
        problems.add("claims", "duplicate claim id")
    for row in data:
        label = row.get("id")
        cases = row.get("case_ids") or []
        if not cases and row.get("status") != "UNPROVEN":
            problems.add("claims", f"{label}: empty scope for {row.get('status')}")
        for case_id in cases:
            if case_id not in by_case:
                problems.add("claims", f"{label}: unknown case {case_id}")
                continue
            if final.get(case_id) != "VALID" and row.get("status") == "PASS":
                problems.add("claims", f"{label}: fabricated PASS over invalid {case_id}")
        evidence_ids = {r.get("evidence_id") for c in cases for r in by_case.get(c, [])}
        declared = set(row.get("evidence_ids") or [])
        if declared != evidence_ids:
            problems.add("claims", f"{label}: evidence ids do not match its cases")
        if row.get("status") not in ("PASS", "FAIL", "UNPROVEN"):
            problems.add("claims", f"{label}: invalid status {row.get('status')!r}")
        if row.get("status") == "UNPROVEN" and _empty(row.get("reason")):
            problems.add("claims", f"{label}: UNPROVEN without a reason")
    return claims


def check_decisions(pkg: Path, claims: dict[str, dict[str, Any]], problems: Problems) -> None:
    data = rows(pkg / "decisions.jsonl")
    seen: dict[str, int] = {}
    for row in data:
        if not isinstance(row, dict):
            problems.add("decisions", "decision row is not an object")
            continue
        configuration = row.get("configuration")
        if not isinstance(configuration, str) or configuration not in REQUIRED_DECISIONS:
            problems.add("decisions", f"unknown or malformed configuration {configuration!r}")
            continue
        seen[configuration] = seen.get(configuration, 0) + 1
    for required in REQUIRED_DECISIONS:
        count = seen.get(required, 0)
        if count == 0:
            problems.add("decisions", f"missing decision {required}")
        elif count > 1:
            problems.add("decisions", f"duplicate decision {required}")
    for row in data:
        if not isinstance(row, dict):
            continue
        label = row.get("configuration")
        if not isinstance(label, str) or label not in REQUIRED_DECISIONS:
            continue
        if row.get("defaults_changed") is not False:
            problems.add("decisions", f"{label}: defaults changed")
        if row.get("id") != f"DEC-{label.replace(':', '-')}":
            problems.add("decisions", f"{label}: decision id {row.get('id')!r} does not match")
        status = row.get("status")
        if status not in ("PASS", "FAIL", "UNPROVEN"):
            problems.add("decisions", f"{label}: invalid status {status!r}")
        raw_claims = row.get("claim_ids")
        raw_blockers = row.get("blocking_claim_ids")
        if not _identities(raw_claims):
            problems.add("decisions", f"{label}: claim_ids is not a list of identities")
            continue
        if not _identities(raw_blockers):
            problems.add("decisions", f"{label}: blocking_claim_ids is not a list of identities")
            continue
        if sorted(raw_claims) != list(REQUIRED_CLAIM_IDS):
            problems.add(
                "decisions",
                f"{label}: claim_ids {raw_claims!r} are not exactly {list(REQUIRED_CLAIM_IDS)!r}",
            )
        if sorted(raw_blockers) != list(REQUIRED_BLOCKER_IDS):
            problems.add(
                "decisions",
                f"{label}: blocking_claim_ids {raw_blockers!r} are not exactly "
                f"{list(REQUIRED_BLOCKER_IDS)!r}",
            )
        referenced = [claims.get(cid) for cid in raw_claims]
        blocking = [claims.get(cid) for cid in raw_blockers]
        if any(claim is None for claim in referenced + blocking):
            problems.add("decisions", f"{label}: unknown claim")
            continue
        computed = _claim_verdict([claim for claim in referenced if claim is not None])
        if status != computed:
            problems.add(
                "decisions", f"{label}: stored verdict {status} but claims compute {computed}"
            )
        promotion = row.get("promotion_allowed")
        if not isinstance(promotion, bool):
            problems.add("decisions", f"{label}: promotion_allowed is not a boolean")
        elif promotion and (
            sorted(raw_claims) != list(REQUIRED_CLAIM_IDS)
            or sorted(raw_blockers) != list(REQUIRED_BLOCKER_IDS)
            or any(claim.get("status") != "PASS" for claim in referenced + blocking)
        ):
            problems.add(
                "decisions", f"{label}: promotion allowed without complete passing evidence"
            )
        if status == "UNPROVEN" and _empty(row.get("reason")):
            problems.add("decisions", f"{label}: UNPROVEN without a reason")


def _identities(value: Any) -> bool:
    return (
        isinstance(value, list)
        and all(isinstance(item, str) and bool(item.strip()) for item in value)
        and len(set(value)) == len(value)
    )


def _claim_verdict(claims: list[dict[str, Any]]) -> str:
    statuses = [claim.get("status") for claim in claims]
    if statuses and all(status == "PASS" for status in statuses):
        return "PASS"
    if any(status == "FAIL" for status in statuses):
        return "FAIL"
    return "UNPROVEN"


def check_obligation_map(
    pkg: Path,
    obligation_ids: set[str],
    by_case: dict[str, list[dict[str, Any]]],
    final: dict[str, str],
    problems: Problems,
) -> None:
    path = pkg / "obligation_map.jsonl"
    if not path.is_file():
        problems.add("mapping", "obligation_map.jsonl is missing")
        return
    data = rows(path)
    ids = [row.get("obligation_id") for row in data]
    if len(set(ids)) != len(ids):
        problems.add("mapping", "duplicate obligation mapping")
    missing = sorted(obligation_ids - set(ids))
    extra = sorted(set(ids) - obligation_ids)
    if missing:
        problems.add("mapping", f"unmapped obligations {', '.join(missing)}")
    if extra:
        problems.add("mapping", f"unknown obligations {', '.join(extra)}")
    for row in data:
        label = row.get("obligation_id")
        if label not in obligation_ids:
            continue
        case_ids = row.get("case_ids")
        evidence_ids = row.get("evidence_ids")
        disposition = row.get("disposition")
        if case_ids is None or case_ids == []:
            if disposition not in ALLOWED_DISPOSITIONS:
                problems.add("mapping", f"{label}: unauthorized exclusion {disposition!r}")
            elif _empty(row.get("justification")):
                problems.add("mapping", f"{label}: exclusion without justification")
            elif label.split("-")[1] in REOPENED_DOMAINS:
                problems.add("mapping", f"{label}: excluded in a reopened domain")
            if evidence_ids:
                problems.add("mapping", f"{label}: evidence without case ids")
            continue
        if not isinstance(case_ids, list) or not all(
            isinstance(case, str) and case.strip() for case in case_ids
        ):
            problems.add("mapping", f"{label}: malformed case ids")
            continue
        if disposition is not None:
            problems.add("mapping", f"{label}: both a mapping and a disposition")
        for case_id in case_ids:
            if case_id not in by_case:
                problems.add("mapping", f"{label}: foreign case id {case_id}")
            elif final.get(case_id) != "VALID":
                problems.add("mapping", f"{label}: case {case_id} is invalidated")
        expected = {
            record.get("evidence_id") for case_id in case_ids for record in by_case.get(case_id, [])
        }
        if not isinstance(evidence_ids, list) or set(evidence_ids) != expected:
            problems.add("mapping", f"{label}: evidence ids are not the mapped cases' evidence")
        if len(case_ids) > 1 and _empty(row.get("explanation")):
            problems.add("mapping", f"{label}: many-to-many mapping without an explanation")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".")
    parser.add_argument("--source-root", default=None)
    parser.add_argument("--candidate-digest")
    parser.add_argument("--oracle")
    parser.add_argument("--configuration")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    pkg = Path(args.root).resolve()
    repo = Path(args.source_root).resolve() if args.source_root else pkg
    problems = Problems()
    if not (repo / "docs/audit/m25-m32/obligations.jsonl").is_file():
        repo = Path(__file__).resolve().parents[4]
    provenance = json.loads((pkg / "provenance.json").read_text(encoding="utf-8"))
    recomputed = source_tree_digest(repo)
    if recomputed != provenance.get("candidate_tree_digest"):
        problems.add("provenance", "candidate source tree digest is stale")
    overrides = {
        key: value
        for key, value in (
            ("candidate", args.candidate_digest),
            ("oracle", args.oracle),
            ("configuration", args.configuration),
        )
        if value is not None
    }
    obligation_ids = check_obligations(pkg, repo, problems)
    supplemental_ids = check_supplemental(pkg, obligation_ids, problems)
    inventory = json.loads((pkg / "inventory.json").read_text(encoding="utf-8"))
    inventory_ids = {case["id"] for case in inventory["cases"]}
    frozen = (pkg / "inventory.sha256").read_text(encoding="utf-8").split()[0]
    if digest(pkg / "inventory.json") != frozen:
        problems.add("inventory", "frozen inventory hash no longer matches")
    case_ids = check_cases(pkg, supplemental_ids, inventory_ids, problems)
    by_case = check_evidence(pkg, case_ids, provenance, overrides, problems)
    final = propagate_dependencies(by_case, problems)
    claims = check_claims(pkg, by_case, final, problems)
    check_decisions(pkg, claims, problems)
    check_obligation_map(pkg, obligation_ids, by_case, final, problems)
    result = {
        "ok": not problems.items,
        "problems": problems.items,
        "obligations": len(obligation_ids),
        "cases": len(case_ids),
        "evidence": sum(len(v) for v in by_case.values()),
        "candidate_tree_digest": provenance.get("candidate_tree_digest"),
    }
    print(json.dumps(result, indent=1, sort_keys=True) if args.json else _format(result))
    return 0 if not problems.items else 1


def _format(result: dict[str, Any]) -> str:
    if result["ok"]:
        return (
            f"audit package OK: {result['obligations']} obligations, "
            f"{result['cases']} cases, {result['evidence']} evidence records"
        )
    return "audit package REJECTED:\n" + "\n".join(f"- {item}" for item in result["problems"])


if __name__ == "__main__":
    raise SystemExit(main())
