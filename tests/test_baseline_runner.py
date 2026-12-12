"""Offline baseline/ablation runner: estimates labeled, no savings claim."""

import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("run_offline", REPO / "benchmarks" / "run_offline.py")
assert spec and spec.loader
run_offline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run_offline)


def test_offline_runner_oracles_and_honest_labels(tmp_path) -> None:
    report = run_offline.run_offline_evaluation(tmp_path / "fixture")
    assert report["token_evidence"] == "estimated-not-measured"
    assert "not task-level token savings" in report["conclusion"]
    assert report["tasks"]
    for task in report["tasks"]:
        assert task["oracle_pass"] is True, task
        assert task["estimated_tokens_terse"]["provenance"] == "estimated"
        assert task["terse_bytes"] > 0


def test_offline_runner_main_exit_zero(tmp_path) -> None:
    out = tmp_path / "report.json"
    assert run_offline.main(["--output", str(out)]) == 0
    assert out.exists()
