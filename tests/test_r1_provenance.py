"""R1 F03: provenance is bound to an independent trusted context."""

from __future__ import annotations

import importlib.util
import inspect
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
HISTORICAL = "8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38"


def _load(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load("worker_paired_r1_provenance", REPO / "benchmarks" / "worker_paired.py")
FIXTURE = _load("qualification_r1_fixture", REPO / "tests" / "test_benchmark_qualification.py")


def _report() -> dict[str, Any]:
    return FIXTURE._report()


def _legacy_report() -> dict[str, Any]:
    """Schema-2 shape: historical replay only ever concerns legacy reports."""
    report = FIXTURE._report()
    report["kind"] = "worker-paired-benchmark"
    report["schema_version"] = BENCH.QUALIFICATION_SCHEMA_VERSION
    for key in ("mode", "blocks", "cells", "alpha_ledger", "budget"):
        report.pop(key, None)
    return report


def _reasons(report: dict[str, Any]) -> list[str]:
    return BENCH.qualification(report)["reasons"]


def test_clean_report_is_fresh_for_this_checkout() -> None:
    assert _reasons(_report()) == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("terse_head", HISTORICAL),
        ("diff_digest", "f" * 64),
        ("python", "bogus"),
        ("uv", "0.0.0"),
        ("bun", "0.0.0"),
        ("host", "Elsewhere-x86_64"),
        ("cpu", "made-up"),
        ("seed", -1),
        ("oracle", "worker-paired-oracle-v1"),
    ],
    ids=[
        "revision",
        "digest",
        "python",
        "uv",
        "bun",
        "host",
        "cpu",
        "seed",
        "oracle",
    ],
)
def test_one_field_relabel_is_rejected(field: str, value: Any) -> None:
    report = _report()
    assert report["versions"][field] != value
    report["versions"][field] = value
    found = _reasons(report)
    assert any(field in reason and "trusted context" in reason for reason in found), found


def test_missing_field_is_rejected() -> None:
    report = _report()
    del report["versions"]["python"]
    assert any("versions missing python" in reason for reason in _reasons(report))


def test_unexpected_field_is_rejected() -> None:
    report = _report()
    report["versions"]["relabelled_from"] = "somewhere else"
    assert any("versions has unexpected" in reason for reason in _reasons(report))


def test_wrongly_typed_field_is_rejected() -> None:
    report = _report()
    report["versions"]["seed"] = str(report["versions"]["seed"])
    assert any("seed" in reason and "trusted context" in reason for reason in _reasons(report))


def test_qualification_has_no_optional_digest_bypass() -> None:
    parameters = inspect.signature(BENCH.qualification).parameters
    assert "expected_digest" in parameters
    report = _report()
    report["versions"]["terse_head"] = HISTORICAL
    assert BENCH.qualification(report, expected_digest=report["versions"]["diff_digest"])["reasons"]
    # `policy` is an independently sourced input, never read from the report:
    # omitting it can only produce UNPROVEN, never a performance PASS.
    assert parameters["policy"].default is None
    assert BENCH._sequential_performance({}, None)["status"] == "UNPROVEN"
    assert all(
        parameter.default is inspect.Parameter.empty
        for name, parameter in parameters.items()
        if name not in ("quick", "expected_digest", "policy")
    )


def test_untracked_source_content_is_part_of_the_identity(tmp_path: Path, monkeypatch: Any) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "base"],
        cwd=repo,
        check=True,
    )
    monkeypatch.setattr(BENCH, "REPO", repo)
    untracked = repo / "tests" / "new_test.py"
    untracked.parent.mkdir()
    untracked.write_text("def test_x():\n    pass\n")
    first = BENCH._tree_identity()
    untracked.write_text("def test_x():\n    assert True\n")
    second = BENCH._tree_identity()
    assert first is not None and second is not None
    assert first[0] == second[0]
    assert first[1] != second[1]


def test_historical_replay_is_separate_from_fresh_qualification() -> None:
    report = _legacy_report()
    manifest = dict(report["versions"])
    manifest.update(
        fixture_id="m25-m32-frozen-001",
        terse_head=HISTORICAL,
        diff_digest="a" * 64,
    )
    report["versions"].update(terse_head=HISTORICAL, diff_digest="a" * 64)

    assert any("trusted context" in reason for reason in _reasons(report))
    replay = BENCH.replay_qualification(report, manifest)
    assert replay["configurations"]["combined"]["status"] == "qualified"
    assert "historical replay" in replay["scope"]
    assert "not a qualification of the current checkout" in replay["scope"]


def test_historical_replay_requires_a_fixture_identity() -> None:
    report = _legacy_report()
    refused = BENCH.replay_qualification(report, dict(report["versions"]))
    assert refused["configurations"] == {}
    assert any("fixture_id" in reason for reason in refused["reasons"])
