"""The empirical pilot configuration is reproducible and still unauthorized."""

from __future__ import annotations

import importlib.util
import sys
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / "benchmarks" / "pilot.toml"

_spec = importlib.util.spec_from_file_location(
    "eval_paired_pilot", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def load_config() -> dict:
    with CONFIG.open("rb") as handle:
        return tomllib.load(handle)


def test_pilot_pins_harness_model_and_tasks() -> None:
    config = load_config()
    assert config["harness"]["version_pin"].startswith("v")
    assert config["harness"]["model"]
    known = {task.task_id for task in ev.TASKS}
    assert set(config["design"]["tasks"]) <= known
    assert config["design"]["trials_per_task"] >= 3


def test_pilot_declares_budgets_accounting_and_artifacts() -> None:
    config = load_config()
    assert config["budgets"]["timeout_s"] > 0
    assert config["budgets"]["max_total_tokens"] > 0
    assert config["budgets"]["max_wall_seconds"] > 0
    assert config["accounting"]["require_complete_usage"] is True
    assert config["accounting"]["require_verified_token_semantics"] is True
    assert config["artifacts"]["persist_raw_records"] is True
    assert config["environment"]["isolation"] == "bubblewrap"
    assert config["environment"]["network"] == "shared"


def test_pilot_is_configured_and_not_authorized() -> None:
    config = load_config()
    # Readiness is computed at execution from the actual host; the plan itself
    # is ready but never implicitly authorized.
    assert config["status"] == "ready-not-authorized"
    assert config["scope"] == "pilot"
    assert "TERSE_LIVE_EVAL=1" in config["commands"]["live"]
    assert "--pilot benchmarks/pilot.toml" in config["commands"]["live"]
    assert config["budgets"]["max_total_tokens"] > 0


def test_pilot_live_command_matches_enforced_acceptance() -> None:
    config = load_config()
    live = config["commands"]["live"]
    assert "TERSE_LIVE_EVAL=1" in live
    assert "TERSE_ACCEPT_SHARED_NETWORK=1" in live
    assert "--pilot benchmarks/pilot.toml" in live


def test_pilot_dry_run_command_works(capsys) -> None:  # type: ignore[no-untyped-def]
    assert ev.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert '"ac14": "EXPERIMENTAL"' in out
