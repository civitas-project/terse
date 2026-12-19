"""R1 F04: decisions are recomputed from frozen identities, never trusted."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_checker() -> Any:
    spec = importlib.util.spec_from_file_location(
        "check_audit_r1", REPO / "docs" / "audit" / "m33-m40" / "tools" / "check_audit.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CHECKER = _load_checker()
CLAIMS: dict[str, dict[str, Any]] = {
    f"C{i}": {"id": f"C{i}", "status": "PASS"} for i in range(1, 7)
}
CLAIMS["C7"] = {"id": "C7", "status": "UNPROVEN"}


def _row(configuration: str = "oneshot:legacy") -> dict[str, Any]:
    return {
        "id": f"DEC-{configuration.replace(':', '-')}",
        "configuration": configuration,
        "status": "PASS",
        "claim_ids": [f"C{i}" for i in range(1, 7)],
        "blocking_claim_ids": ["C7"],
        "promotion_allowed": False,
        "defaults_changed": False,
        "reason": "offline claims pass; live readiness blocks promotion",
    }


def _rows() -> list[dict[str, Any]]:
    return [_row(configuration) for configuration in CHECKER.REQUIRED_DECISIONS]


def _problems(rows: list[dict[str, Any]], claims: dict[str, Any] | None = None) -> list[str]:
    with tempfile.TemporaryDirectory() as temp:
        (Path(temp) / "decisions.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
        problems = CHECKER.Problems()
        CHECKER.check_decisions(Path(temp), CLAIMS if claims is None else claims, problems)
        return problems.items


def test_structural_positive_control_is_accepted() -> None:
    assert _problems(_rows()) == []


@pytest.mark.parametrize("configuration", list(CHECKER.REQUIRED_DECISIONS))
def test_each_missing_configuration_is_reported(configuration: str) -> None:
    rows = [row for row in _rows() if row["configuration"] != configuration]
    assert any(f"missing decision {configuration}" in item for item in _problems(rows))


def test_extra_configuration_is_rejected() -> None:
    assert any(
        "unknown or malformed configuration" in item
        for item in _problems(_rows() + [_row("extra")])
    )


def test_duplicate_configuration_is_rejected() -> None:
    assert any(
        "duplicate decision oneshot:legacy" in item
        for item in _problems(_rows() + [_row("oneshot:legacy")])
    )


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (lambda row: row["claim_ids"].remove("C1"), "claim_ids"),
        (lambda row: row["claim_ids"].append("C1"), "claim_ids"),
        (lambda row: row["claim_ids"].append("C999"), "unknown claim"),
        (lambda row: row["blocking_claim_ids"].clear(), "blocking_claim_ids"),
        (lambda row: row.update(promotion_allowed=True), "promotion allowed"),
        (lambda row: row.update(claim_ids=[]), "claim_ids"),
        (lambda row: row.update(claim_ids=None), "not a list of identities"),
        (lambda row: row.update(blocking_claim_ids="C7"), "not a list of identities"),
        (lambda row: row.update(id="DEC-wrong"), "does not match"),
        (lambda row: row.update(status="UNPROVEN"), "stored verdict"),
        (lambda row: row.update(defaults_changed=True), "defaults changed"),
    ],
    ids=[
        "missing-claim",
        "duplicate-claim",
        "unknown-claim",
        "missing-blocker",
        "promotion",
        "empty-claims",
        "null-claims",
        "wrong-blocker-type",
        "wrong-id",
        "wrong-verdict",
        "defaults",
    ],
)
def test_one_identity_mutation_is_rejected(mutation: Any, expected: str) -> None:
    rows = _rows()
    mutation(rows[0])
    found = _problems(rows)
    assert any(expected in item for item in found), found


def test_simultaneous_failures_keep_every_reason() -> None:
    rows = _rows()
    rows[0].update(promotion_allowed=True, defaults_changed=True)
    rows[0]["claim_ids"].remove("C2")
    rows[1]["blocking_claim_ids"] = []
    found = _problems(rows)
    assert any("promotion allowed" in item for item in found)
    assert any("defaults changed" in item for item in found)
    assert any("claim_ids" in item for item in found)
    assert any("blocking_claim_ids" in item for item in found)


def test_promotion_is_refused_when_the_blocker_is_unknown() -> None:
    claims = dict(CLAIMS)
    claims["C7"] = {"id": "C7", "status": "UNPROVEN"}
    rows = _rows()
    rows[0]["promotion_allowed"] = True
    assert any("promotion allowed" in item for item in _problems(rows, claims))


def test_decision_is_recomputed_from_the_claims_not_the_label() -> None:
    rows = _rows()
    rows[0]["status"] = "FAIL"
    assert any("stored verdict FAIL" in item for item in _problems(rows))
    claims = dict(CLAIMS)
    claims["C1"] = {"id": "C1", "status": "UNPROVEN"}
    rows = _rows()
    for row in rows:
        row["status"] = "UNPROVEN"
    assert _problems(rows, claims) == []
